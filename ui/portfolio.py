"""Portfolio Analyzer: main.py's ``--portfolio`` X-ray for a list of positions typed into the portal.

Each position is analysed like a ticker search (ui/jobs.py): today's cached analysis when there is one, else a queued
lookup, so a portfolio of names already looked up today is answered at once. When every position is final the
positions are rolled up exactly as the scan does (engine/portfolio.py's market-value weights and weighted metrics),
the weight donut is drawn (natively, ui/fastchart.py, like the per-ticker chart) and the AI overview is the X-ray's
portfolio verdict (engine/ai_research.py's ``build_portfolio_prompt``, fed the same per-ticker briefs as the scan).

Positions arrive either as weights in % (summing to 100) or as amounts: dollars or a number of shares per position
(shares are valued at the analysis's price). Only weights leave this module — never a dollar amount — and results
are kept for the day under a key derived from the weights alone.
"""
import collections
import datetime as _dt
import hashlib
import json
import math
import os
import re
import sys
import threading
import time

from engine.portfolio import format_weighted_summary, weighted_metrics

MAX_POSITIONS = 25
PCT_TOLERANCE = 0.5  # % weights must add up to 100 ± this
KEY_RE = re.compile(r"^[0-9a-f]{16}$")
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_AMOUNT_RE = re.compile(r"^(\$)?(\d{1,12}(?:\.\d{1,6})?)(sh)?$")
FINAL = ("done", "nodata", "error")
MAX_RESULTS = 200  # portfolios kept per day (LRU)
RETRY_GAP = 3  # s before a verdict that failed or found no model free may be asked for again
LOCAL_AI_SLOTS = 1  # portfolio verdicts on the local model at once (the next ones go to Gemini, then Quick)


class PortfolioError(ValueError):
    """Bad input: the message is shown to the user."""


def parse_positions(spec, mode):
    """``"MSFT:42,AAPL:58"`` (mode ``pct``) or ``"MSFT:$5000,AAPL:12sh"`` (mode ``amt``) →
    ``OrderedDict[ticker -> (kind, value)]`` with kind ``pct`` | ``usd`` | ``sh``. A repeated ticker is summed
    (it must use the same unit). Raises PortfolioError with a message for the page."""
    if mode not in ("pct", "amt"):
        raise PortfolioError("mode must be pct or amt")
    items = [p for p in (spec or "").split(",") if p.strip()]
    if not items:
        raise PortfolioError("add at least one position")
    out = collections.OrderedDict()
    for item in items:
        sym, sep, raw = item.strip().partition(":")
        sym, raw = sym.strip().upper(), raw.strip().lower()
        if not sep or not _TICKER_RE.match(sym):
            raise PortfolioError(f"invalid ticker {sym or item.strip()!r}")
        m = _AMOUNT_RE.match(raw.rstrip("%"))
        if not m:
            raise PortfolioError(f"{sym}: invalid amount {raw!r}")
        dollar, value, shares = m.group(1), float(m.group(2)), m.group(3)
        if mode == "pct":
            if dollar or shares:
                raise PortfolioError(f"{sym}: enter a % weight")
            kind = "pct"
        else:
            if bool(dollar) == bool(shares):
                raise PortfolioError(f"{sym}: enter dollars ($) or shares (sh)")
            kind = "usd" if dollar else "sh"
        if not (value > 0 and math.isfinite(value)):
            raise PortfolioError(f"{sym}: the amount must be positive")
        if sym in out:
            if out[sym][0] != kind:
                raise PortfolioError(f"{sym} is listed twice with different units")
            value += out[sym][1]
        out[sym] = (kind, value)
    if len(out) > MAX_POSITIONS:
        raise PortfolioError(f"at most {MAX_POSITIONS} positions")
    if mode == "pct":
        total = sum(v for _, v in out.values())
        if abs(total - 100.0) > PCT_TOLERANCE:
            raise PortfolioError(f"weights add up to {total:g}%, not 100%")
    return out


def market_weights(positions, prices):
    """Market-value weights (fractions, largest first) and the positions that could not be valued (shares of a
    ticker without a price) as ``{ticker: reason}``."""
    values, unvalued = {}, {}
    for sym, (kind, v) in positions.items():
        if kind == "sh":
            px = prices.get(sym)
            if not isinstance(px, (int, float)) or not math.isfinite(px) or px <= 0:
                unvalued[sym] = "no price to value the shares"
                continue
            v = v * float(px)
        values[sym] = v
    total = sum(values.values())
    if total <= 0:
        return collections.OrderedDict(), unvalued
    weights = collections.OrderedDict(sorted(((s, v / total) for s, v in values.items()), key=lambda kv: -kv[1]))
    return weights, unvalued


def portfolio_key(weights, day):
    """A day's id for a portfolio: its weights (rounded) only, never the amounts typed in."""
    blob = json.dumps([day.isoformat(), sorted((s, round(w, 6)) for s, w in weights.items())])
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


_SENTIMENT_RE = re.compile(r"(?:^|\n)\W*SENTIMENT\W*:?\s*(.+)", re.IGNORECASE)
_BULL_RE = re.compile(r"(?:^|\n)[^\w\n]*Bull\W*:\s*(.+?)(?=\n[^\w\n]*Bear\W*:|\Z)", re.IGNORECASE | re.DOTALL)
_BEAR_RE = re.compile(r"(?:^|\n)[^\w\n]*Bear\W*:\s*(.+)", re.IGNORECASE | re.DOTALL)


def parse_verdict(text):
    """The X-ray's Section 1 → ``{verdict, bull, bear}`` (missing parts are None). Cashtags lose their ``$``, as in
    main.py's thread."""
    def clean(v):
        if not v:
            return None
        v = re.sub(r"\$([A-Z]{1,6})\b", r"\1", v.strip())
        v = re.sub(r"\n\s*PORTFOLIO:?\s*$", "", v).strip()
        return re.sub(r"[*_#`]+", "", v).strip() or None

    m = _SENTIMENT_RE.search(text or "")
    verdict = m.group(1).split("\n")[0] if m else None
    b = _BULL_RE.search(text or "")
    r = _BEAR_RE.search(text or "")
    return {"verdict": clean(verdict), "bull": clean(b.group(1)) if b else None, "bear": clean(r.group(1)) if r else None}


def _num(v):
    return v if isinstance(v, (int, float)) and math.isfinite(v) else None


def _benchmarks():
    """QQQ and the S&P 500's 5Y total-return CAGRs (the donut's "5Y Index Return vs Base" box), via yfinance."""
    import matplotlib
    matplotlib.use("Agg")
    from graphics.visualizer import LynchPinVisualizer
    viz = LynchPinVisualizer.__new__(LynchPinVisualizer)
    out = []
    for src in ("qqq", "spy"):
        try:
            label, cagr = viz._get_benchmark_data(src)
            if isinstance(cagr, (int, float)) and math.isfinite(cagr):
                out.append((label, float(cagr)))
        except Exception as e:  # noqa: BLE001 — the box just lists fewer indexes
            print(f"⚠️  portfolio benchmark {src}: {type(e).__name__}: {e}")
    return out


class PortfolioAnalyzer:
    """Rolls today's ticker analyses (``jobs``, a ui.jobs.JobManager) up into portfolio X-rays.

    ``llm`` / ``gemini``: the AI overview's backends; None = off. Each verdict is admitted by the ticker overviews'
    inference queue (``jobs.inference``, ui/inference_queue.py): the local model up to its rate, then Gemini within its
    quota, else the rule-based Quick verdict (ui/quick.py) with ↻ Retry AI.
    ``benchmarks()`` → ``[(label, cagr %), ...]`` for the donut, fetched once a day.
    ``plot`` draws the donut: ``plot(weights, wm, benchmark_returns, out_dir, filename) → (path, timings)``."""

    def __init__(self, settings, jobs, llm=None, gemini=None, benchmarks=None, plot=None, today=_dt.date.today,
                 clock=time.monotonic, backtester=None):
        self.settings, self.jobs, self.llm, self.gemini = settings, jobs, llm, gemini
        self._benchmarks_fn = benchmarks or _benchmarks
        if plot is None:
            from ui.fastchart import plot_portfolio as plot
        self._plot = plot
        self._today, self._clock = today, clock
        self._lock = threading.Lock()
        self._day = None
        self._results = collections.OrderedDict()  # key → {"result", "ai", "prompt"}
        self._bench = None
        self._bench_lock = threading.Lock()
        self._ai_pending = collections.Counter()  # visitor (None off --public) → their overviews queued or running
        self._backtester = backtester  # ui.backtest.Backtester, made on the first "5Y backtest"

    @property
    def ai_enabled(self):
        return self.llm is not None or self.gemini is not None

    def _roll(self):
        """Lock held: a new day starts with no portfolios (the ticker cache resets at midnight too)."""
        day = self._today()
        if day != self._day:
            self._day, self._results = day, collections.OrderedDict()
        return day

    def chart_dir(self, day=None):
        return os.path.join(self.settings.cache_dir, "portfolio", (day or self._today()).isoformat())

    # ── analysis ─────────────────────────────────────────────────────────────
    def analyze(self, positions, poll=False, client=None):
        """Snapshot of the portfolio ``positions`` (parse_positions' output): ``running`` while any position is still
        being analysed (with each position's progress), else the X-ray (``done``) or why there is none."""
        snaps = {}
        for sym in positions:
            snap = self.jobs.request(sym, poll=poll, client=client)
            if snap.get("status") == "expired":  # the lookup a poll belonged to is gone: look it up again
                snap = self.jobs.request(sym, client=client)
            snaps[sym] = snap
        pending = [s for s, snap in snaps.items() if snap.get("status") not in FINAL]
        if pending:
            rows = []
            for sym, snap in snaps.items():
                rows.append({"ticker": sym, "status": snap.get("status"), "stage": snap.get("stage"),
                             "queue_position": snap.get("queue_position"), "note": snap.get("note") or
                             (snap.get("error") if snap.get("status") == "busy" else None)})
            retry = max([snaps[s].get("retry_after") or 0 for s in pending] + [0])
            return {"status": "running", "positions": rows, "done": len(snaps) - len(pending), "total": len(snaps),
                    "retry_after": retry or None}
        return self._result(positions, snaps)

    def _result(self, positions, snaps):
        entries = {sym: self._entry(sym) for sym in positions}
        prices = {sym: _num((e or {}).get("price")) for sym, e in entries.items()}
        weights, unvalued = market_weights(positions, prices)
        if not weights:
            return {"status": "error", "error": "none of the positions could be valued"}
        day = self._today()
        key = portfolio_key(weights, day)
        with self._lock:
            self._roll()
            kept = self._results.get(key)
            if kept is not None:
                self._results.move_to_end(key)
                return kept["result"]

        rows, grader, credit, briefs, excluded = [], {}, {}, {}, {}
        for sym in weights:
            e = entries.get(sym) or {}
            inputs = e.get("_ai_inputs") or {}
            if e.get("status") == "done" and inputs.get("row"):
                rows.append(dict(inputs["row"], Weight=weights[sym]))
                if inputs.get("g"):
                    grader[sym] = inputs["g"]
                if inputs.get("b"):
                    credit[sym] = inputs["b"]
                try:
                    from ui.llm import portal_data
                    briefs[sym] = portal_data(e)
                except Exception as ex:  # noqa: BLE001 — the prompt falls back to the raw metrics
                    print(f"⚠️  portfolio brief {sym}: {type(ex).__name__}: {ex}")
            else:
                excluded[sym] = (e.get("reason") or snaps.get(sym, {}).get("error")
                                 or "no GARP data").replace("no GARP data (", "").rstrip(")") or "no GARP data"
        if not rows:
            return {"status": "nodata", "error": "none of the positions has GARP valuation data",
                    "positions": self._positions(weights, entries, excluded, unvalued)}

        wm = weighted_metrics(rows, weights, grader, credit)
        summary = format_weighted_summary(wm)
        if excluded:
            summary += ("\n  Excluded (no GARP data — negative/absent forward PE or growth): "
                        + ", ".join(f"{s} ({weights[s] * 100:.1f}%)" for s in excluded))

        chart = None
        try:
            path, _ = self._plot(dict(weights), wm, self.benchmarks(), self.chart_dir(day), f"{key}.png")
            if path and os.path.exists(path):
                v = int(os.path.getmtime(path))
                chart = {"url": f"/portfolio/{key}.png?v={v}", "preview": f"/portfolio/{key}.jpg?v={v}"}
        except Exception as ex:  # noqa: BLE001 — the numbers stand without the picture
            print(f"⚠️  portfolio chart: {type(ex).__name__}: {ex}")

        result = {
            "status": "done", "key": key, "day": day.isoformat(),
            "positions": self._positions(weights, entries, excluded, unvalued),
            "metrics": {k: (_num(v) if not isinstance(v, str) else v) for k, v in wm.items()},
            "summary": summary, "chart": chart, "ai": self.ai_enabled,
        }
        from engine.ai_research import LynchPinResearcher
        prompt = LynchPinResearcher.build_portfolio_prompt(rows, summary, grader, credit, ticker_briefs=briefs)
        with self._lock:
            if self._roll() == day:
                self._results[key] = {"result": result, "prompt": prompt, "ai": None, "weights": dict(weights),
                                      "entries": entries, "summary": summary, "quick": self._quick(wm, weights)}
                while len(self._results) > MAX_RESULTS:
                    self._results.popitem(last=False)
        return result

    def _entry(self, sym):
        entry = getattr(self.jobs, "entry", None)
        return entry(sym) if entry else self.jobs.lookup(sym)

    @staticmethod
    def _positions(weights, entries, excluded, unvalued):
        out = []
        for sym in list(weights) + list(unvalued):
            e = entries.get(sym) or {}
            st = e.get("stats") or {}
            out.append({
                "ticker": sym, "name": e.get("name") or sym, "weight": weights.get(sym),
                "status": e.get("status") or "error",
                "garp": sym in weights and sym not in excluded,
                "reason": excluded.get(sym) or unvalued.get(sym),
                "peg": _num(st.get("PEG")), "dev_sd": _num(st.get("Dev_SD")), "fwd_pe": _num(st.get("FwdPE")),
                "growth": _num(st.get("growth_pct")), "base": _num(st.get("Base")),
                "income": (e.get("income") or {}).get("grade"), "credit": (e.get("credit") or {}).get("rating"),
            })
        return out

    def benchmarks(self):
        day = self._today()
        with self._bench_lock:
            if self._bench is None or self._bench[0] != day:
                self._bench = (day, self._benchmarks_fn())
            return self._bench[1]

    def plot_path(self, key, preview=False):
        if not KEY_RE.match(key or ""):
            return None
        path = os.path.join(self.chart_dir(), f"{key}.png")
        if not os.path.exists(path):
            return None
        if preview:
            from ui.imaging import PLOT_PREVIEW_WIDTH, jpeg_preview, plot_preview_dir
            return jpeg_preview(path, plot_preview_dir(path), PLOT_PREVIEW_WIDTH)
        return path

    def backtest(self, key):
        """The 5Y backtest of today's X-ray ``key`` (ui/backtest.py): ``running`` while it is built, then the weekly
        values of the portfolio and the benchmark ETFs with the risk / return table; None without such an X-ray."""
        with self._lock:
            self._roll()
            kept = self._results.get(key)
            if kept is None:
                return None
            if self._backtester is None:
                from ui.backtest import Backtester
                self._backtester = Backtester(today=self._today, clock=self._clock, cache_dir=self.settings.cache_dir)
            bt = self._backtester
        return bt.request(key, kept["weights"])

    def deep_dive(self, key):
        """The Portfolio Deep Dive Prompt of today's X-ray ``key`` (ui/deepdive.py), with the AI verdict once it is
        written; None when there is no such X-ray today."""
        from ui.deepdive import build_portfolio_deep_dive
        with self._lock:
            self._roll()
            kept = self._results.get(key)
            if kept is None:
                return None
            ai = kept["ai"]
            view = self._ai_view(ai) if ai is not None else None
        if not self.ai_enabled:
            state = "disabled"
        elif view is not None and view["status"] == "done":
            state = "included"
        elif view is None or view["status"] in ("queued", "running"):  # None: the page asks for it next
            state = "pending"
        else:
            state = "unavailable"
        text = build_portfolio_deep_dive(kept["result"], kept["weights"], kept["entries"], kept["summary"],
                                         ai=view if state == "included" else None, ai_state=state)
        return {"prompt": text, "words": len(text.split()), "ai": state}

    # ── AI overview ──────────────────────────────────────────────────────────
    def request_ai(self, key, client=None):
        """The portfolio verdict of today's X-ray ``key``: admits it on the first request (the inference queue: local,
        Gemini or none), then reports progress (``queued`` | ``running`` with the text so far) until it is ``done`` |
        ``error`` | ``unavailable``. Without a verdict (no model free, or it failed) the view carries the Quick verdict
        (``fallback: quick``) and ``retry_after``. ``busy`` (``reason``, ``retry_after``) while this visitor
        (``client``) has another portfolio's verdict queued or being written."""
        if not self.ai_enabled:
            return {"status": "unavailable", "error": "AI overview disabled"}
        with self._lock:
            kept, out = self._ai_start(key, client)
            if out is not None:
                return out
        # the local model's status: a network probe (cached 15 s) — outside the lock, as the ticker overviews do
        local_ok = self._local_ok()
        local_pending = self.jobs.local_pending()
        with self._lock:
            kept, out = self._ai_start(key, client)  # another request may have started it while the probe ran
            if out is not None:
                return out
            now = self._clock()
            route, wait = self.jobs.inference.admit("PORTFOLIO", local_ok, local_pending, outside_slots=LOCAL_AI_SLOTS)
            if route is None:
                offline = not local_ok and self.gemini is None
                kept["ai"] = {"status": "unavailable", "reason": "offline" if offline else "busy", "text": "",
                              "error": "local model unavailable" if offline else "AI overviews are at capacity right now",
                              "retry_at": now + wait, "finished": now}
                self._stat("quick", kept["ai"]["reason"])
            else:
                kept["ai"] = {"status": "queued", "text": "", "started": now, "backend": route}
                self._ai_pending[client] += 1
                threading.Thread(target=self._run_ai, args=(kept, client, route), name=f"portfolio-ai-{key}",
                                 daemon=True).start()
            return self._ai_view(kept["ai"], kept)

    def _ai_start(self, key, client):
        """Lock held → ``(kept, None)`` when a new verdict may be admitted for ``key``, else ``(kept, view)``."""
        self._roll()
        kept = self._results.get(key)
        if kept is None:
            return None, {"status": "error", "need_analysis": True,
                          "error": "no portfolio analysis for this key today — analyze it again"}
        ai = kept["ai"]
        if not (ai is None or (ai["status"] in ("error", "unavailable") and ai.get("retry", True)
                               and self._clock() - ai.get("finished", 0) >= RETRY_GAP)):
            return kept, self._ai_view(ai, kept)
        # Each weighting is its own key: without this one visitor could start a model run for every portfolio
        # they make up (the inference queue then gives the visitors after them the Quick verdict)
        if client is not None and self._ai_pending[client]:
            return kept, {"status": "busy", "reason": "visitor_busy", "retry_after": 10,
                          "error": "one portfolio AI overview at a time per visitor"}
        return kept, None

    def _local_ok(self):
        if self.llm is None:
            return False
        try:
            return bool(self.llm.status().get("available"))
        except Exception:  # noqa: BLE001 — counts as down: Gemini, else the Quick verdict
            return False

    @staticmethod
    def _quick(wm, weights):
        try:
            from ui.quick import portfolio_overview
            return portfolio_overview(wm, weights)
        except Exception as ex:  # noqa: BLE001 — the page shows the error line instead
            print(f"⚠️  quick portfolio verdict: {type(ex).__name__}: {ex}")
            return None

    def _stat(self, route, reason):
        """Where the visitor's verdict came from, on the stats page's AI routes (with the ticker overviews)."""
        stats = getattr(self.jobs, "stats", None)
        if stats is not None:
            stats.ai_route("PORTFOLIO", route, reason)

    def _ai_view(self, ai, kept=None):
        """What the page shows: status and phase, the verdict so far and the generation metrics (TTFT, tok/s,
        tokens, thinking, total time — the ticker overview's metrics bar); without a verdict, the Quick one."""
        out = {k: ai.get(k) for k in ("status", "error", "model", "backend", "phase", "reasoning", "reason")}
        text = ai.get("text") or ""
        out["text"] = text
        out.update(parse_verdict(text))
        metrics = dict(ai.get("metrics") or {})
        if ai["status"] in ("queued", "running") and ai.get("started") is not None:
            # the clock runs from the request (queue wait and prompt processing included), like the ticker's
            metrics["elapsed_s"] = round(self._clock() - ai["started"], 1)
        out["metrics"] = metrics
        if ai["status"] in ("error", "unavailable"):
            ready = max(ai.get("retry_at", 0), ai.get("finished", 0) + RETRY_GAP)
            out["retry_after"] = max(0, math.ceil(ready - self._clock()))
            if kept is not None and kept.get("quick"):
                out.update(fallback="quick", quick=kept["quick"])
        return out

    def _run_ai(self, kept, client, route):
        try:
            self._write_ai(kept, route)
        except Exception as e:  # noqa: BLE001 — never leave the verdict queued
            print(f"⚠️  portfolio AI ({route}): {type(e).__name__}", file=sys.stderr)
            kept["ai"].update(status="error", error="the AI overview failed", finished=self._clock(), phase=None)
        finally:
            self.jobs.inference.finished(route)
            with self._lock:
                self._ai_pending[client] -= 1
                if self._ai_pending[client] <= 0:
                    del self._ai_pending[client]
            status = kept["ai"]["status"]
            self._stat(route if status == "done" else "quick", status)

    def _write_ai(self, kept, route):
        ai = kept["ai"]
        client = self.llm if route == "local" else self.gemini
        ai.update(status="running", phase="connecting")
        parts = []
        waited = self._clock() - ai["started"]

        def timed(m):
            m = dict(m or {})
            for k in ("ttft_s", "elapsed_s"):  # from the request, as the page's clock runs
                if isinstance(m.get(k), (int, float)):
                    m[k] = round(m[k] + waited, 2 if k == "ttft_s" else 1)
            return m

        def on_delta(reasoning, content, metrics):
            ai["metrics"] = timed(metrics)
            if content:
                parts.append(content)
                ai["text"] = "".join(parts)
            if ai["text"].strip():  # (blank tokens around the reasoning are not the verdict yet)
                ai["phase"] = "writing"
            elif reasoning:
                ai["phase"] = "thinking"

        def on_rewind(_moved):  # the text so far was reasoning (prefilled <think>)
            parts.clear()
            ai.update(text="", phase="thinking")

        try:
            text, meta = client.generate(kept["prompt"], on_delta=on_delta, on_rewind=on_rewind)
        except Exception as e:  # noqa: BLE001 — shown on the page with the Quick verdict; a retry may work
            from ui.llm import LLMError, public_error
            print(f"⚠️  portfolio AI ({route}): {e if isinstance(e, LLMError) else type(e).__name__}", file=sys.stderr)
            ai.update(status="error", error=public_error(e), finished=self._clock(), phase=None)
            return
        from ui.llm import strip_thinking
        ai["text"] = strip_thinking(text)
        parsed = parse_verdict(ai["text"])
        ok = bool(parsed["verdict"] or parsed["bull"] or parsed["bear"])
        ai.update(status="done" if ok else "error", model=meta.get("model"), finished=self._clock(),
                  error=None if ok else "the model returned no verdict", phase=None,
                  metrics=timed(meta.get("metrics")), reasoning=meta.get("reasoning"))
