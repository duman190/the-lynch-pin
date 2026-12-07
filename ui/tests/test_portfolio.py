"""Portfolio Analyzer (ui/portfolio.py, /api/portfolio): positions in % or $ / shares, today's ticker analyses rolled up
like main.py --portfolio, the weight donut (native, like the per-ticker chart) and the X-ray's AI verdict."""
import http.client
import json
import os
import threading
import time

import numpy as np
import pytest
from PIL import Image

from engine.ai_research import PORTFOLIO_VERDICT_TASK, LynchPinResearcher
from engine.portfolio import weighted_metrics
from ui import fastchart
from ui.analysis import TickerAnalyzer
from ui.config import Settings
from ui.jobs import DayStore, JobManager
from ui.portfolio import (PortfolioAnalyzer, PortfolioError, market_weights, parse_positions, parse_verdict,
                          portfolio_key)
from ui.server import PortalApp, PortalServer, make_handler
from ui.tests import fakes

native = pytest.mark.skipif(not fastchart.donut_available(), reason="native renderer not built (ui/native)")

ROWS = {"MSFT": fakes.MSFT_ROW,
        "AAPL": dict(fakes.MSFT_ROW, Ticker="AAPL", PE=33.0, FwdPE=29.0, PEG=2.2, Mean=1.9, Dev_SD=0.6, Base="9.0%"),
        "KO": dict(fakes.MSFT_ROW, Ticker="KO", PE=24.0, FwdPE=21.0, PEG=3.1, Mean=2.8, Dev_SD=0.3, Base="7.5%")}
INFOS = {"MSFT": fakes.MSFT_INFO, "AAPL": dict(fakes.MSFT_INFO, currentPrice=200.0, longName="Apple Inc."),
         "KO": dict(fakes.MSFT_INFO, currentPrice=50.0, longName="Coca-Cola"),
         "SPY": dict(fakes.MSFT_INFO, currentPrice=500.0, forwardPE=None, longName="SPDR S&P 500")}
BENCH = [("QQQ (5.0Y)", 17.8), ("S&P 500 (5.0Y)", 14.1)]


class Engine(fakes.FakeEngine):
    infos, rows = INFOS, ROWS


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    return s


@pytest.fixture
def jm(settings):
    jm = JobManager(settings, analyzer=TickerAnalyzer(settings, backends=fakes.backends(engine=Engine)),
                    store=DayStore(), deadline=30)
    yield jm
    jm.shutdown()


def run(pf, positions, timeout=10):
    snap = pf.analyze(positions)
    t0 = time.time()
    while snap["status"] == "running":
        assert time.time() - t0 < timeout, snap
        time.sleep(0.02)
        snap = pf.analyze(positions, poll=True)
    return snap


# ── input ───────────────────────────────────────────────────────────────────
def test_parse_percent_weights():
    p = parse_positions("msft:60, AAPL:40", "pct")
    assert list(p.items()) == [("MSFT", ("pct", 60.0)), ("AAPL", ("pct", 40.0))]
    assert parse_positions("MSFT:33.3,AAPL:33.3,KO:33.4", "pct")["KO"] == ("pct", 33.4)


@pytest.mark.parametrize("spec,mode,msg", [
    ("MSFT:60,AAPL:30", "pct", "add up to 90%"),
    ("", "pct", "at least one"),
    ("1BAD:100", "pct", "invalid ticker"),
    ("MSFT:abc", "pct", "invalid amount"),
    ("MSFT:$100", "pct", "% weight"),
    ("MSFT:100", "amt", "dollars ($) or shares"),
    ("MSFT:$0", "amt", "positive"),
    ("MSFT:$100,MSFT:2sh", "amt", "different units"),
    (",".join(f"T{i}:$1" for i in range(26)), "amt", "at most 25"),
    ("MSFT:100", "weird", "mode"),
])
def test_parse_rejects(spec, mode, msg):
    with pytest.raises(PortfolioError, match=msg.replace("(", r"\(").replace(")", r"\)").replace("$", r"\$")):
        parse_positions(spec, mode)


def test_amounts_dollars_and_shares():
    p = parse_positions("MSFT:$4300,AAPL:10sh,MSFT:$4300", "amt")
    assert p["MSFT"] == ("usd", 8600.0) and p["AAPL"] == ("sh", 10.0)
    w, unvalued = market_weights(p, {"AAPL": 200.0})
    assert list(w) == ["MSFT", "AAPL"] and w["MSFT"] == pytest.approx(8600 / 10600)
    assert not unvalued
    w, unvalued = market_weights(p, {})
    assert list(w) == ["MSFT"] and unvalued == {"AAPL": "no price to value the shares"}


def test_key_depends_on_weights_only():
    import datetime as dt
    day = dt.date(2026, 11, 15)
    a, _ = market_weights(parse_positions("MSFT:$6000,AAPL:$4000", "amt"), {})
    b, _ = market_weights(parse_positions("AAPL:40,MSFT:60", "pct"), {})
    assert portfolio_key(a, day) == portfolio_key(b, day)
    assert portfolio_key(a, day) != portfolio_key(a, dt.date(2026, 11, 16))


def test_parse_verdict():
    text = ("SENTIMENT: Priced for GARP, heavy in $MSFT — watch the cloud capex.\n\nPORTFOLIO:\n"
            "🐂 Bull: MSFT compounds at 13%.\nIt keeps going.\n\n🐻 Bear: Concentration risk.")
    v = parse_verdict(text)
    assert v["verdict"] == "Priced for GARP, heavy in MSFT — watch the cloud capex."
    assert v["bull"] == "MSFT compounds at 13%.\nIt keeps going." and v["bear"] == "Concentration risk."
    assert parse_verdict("SENTIMENT: halfway") == {"verdict": "halfway", "bull": None, "bear": None}


def test_portfolio_prompt_is_the_xrays_verdict():
    rows = [dict(ROWS["MSFT"], Weight=0.6), dict(ROWS["AAPL"], Weight=0.4)]
    p = LynchPinResearcher.build_portfolio_prompt(rows, "  Weighted PE: 30.0", ticker_briefs={"AAPL": "AAPL brief"})
    assert PORTFOLIO_VERDICT_TASK in p and "  Weighted PE: 30.0" in p
    assert "- MSFT [60.0% of portfolio]: PE 28.7" in p and "- AAPL [40.0% of portfolio]:\nAAPL brief" in p
    assert "SECTION 2" not in p  # no per-ticker posts: each position has its own AI overview
    assert "weighted 5Y growth forecast (fwd) against the weighted 5Y EPS trend (trl)" in p  # as the ticker's
    assert "(trailing 5Y EPS trend 20.0%/yr)" in p  # each position's trend, as in the scan's dataset
    # the scan's thread asks for the same Section 1
    assert PORTFOLIO_VERDICT_TASK in LynchPinResearcher.build_prompt(rows, portfolio_summary="x")


# ── roll-up ─────────────────────────────────────────────────────────────────
def fake_plot(calls):
    def plot(weights, wm, bench, out_dir, filename):
        calls.append((dict(weights), wm, bench))
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, filename)
        Image.new("RGB", (40, 20), "#121212").save(path)
        return path, None
    return plot


def test_rollup_matches_engine_and_uses_the_cache(settings, jm):
    calls = []
    pf = PortfolioAnalyzer(settings, jm, benchmarks=lambda: BENCH, plot=fake_plot(calls))
    r = run(pf, parse_positions("MSFT:$4300,AAPL:20sh,KO:$1700", "amt"))
    assert r["status"] == "done" and len(r["key"]) == 16
    w = {"MSFT": 4300 / 10000, "AAPL": 4000 / 10000, "KO": 1700 / 10000}
    assert [p["ticker"] for p in r["positions"]] == ["MSFT", "AAPL", "KO"]
    assert [p["weight"] for p in r["positions"]] == pytest.approx(list(w.values()))
    rows = [dict(ROWS[s], Weight=w[s]) for s in w]
    expect = weighted_metrics(rows, w, {s: fakes.INCOME for s in w}, {s: fakes.CREDIT for s in w})
    for k in ("PE", "FwdPE", "PEG", "Dev_SD", "Growth", "Trend", "Base", "Bull", "Bear"):
        assert r["metrics"][k] == pytest.approx(expect[k]), k
    assert r["metrics"]["IncomeGrade"] == "A+" and r["metrics"]["CreditRating"] == "AAA"
    assert r["metrics"]["Trend"] == pytest.approx(20.0)  # every fake row's trailing 5Y EPS trend
    assert calls[0][0] == pytest.approx(w) and calls[0][2] == BENCH
    assert r["chart"]["url"].startswith(f"/portfolio/{r['key']}.png?v=")
    assert pf.plot_path(r["key"]) and pf.plot_path("../../etc") is None
    assert "$" not in json.dumps(r)  # no dollar amounts leave the analyzer
    # a second look at the same weights: no new analyses, no new chart
    n = len(Engine.calls)
    again = run(pf, parse_positions("MSFT:43,AAPL:40,KO:17", "pct"))
    assert again["key"] == r["key"] and len(Engine.calls) == n and len(calls) == 1


def test_positions_without_garp_data_are_listed_not_weighted(settings, jm):
    pf = PortfolioAnalyzer(settings, jm, benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:80,SPY:20", "pct"))
    assert r["status"] == "done"
    spy = next(p for p in r["positions"] if p["ticker"] == "SPY")
    assert spy["garp"] is False and spy["weight"] == pytest.approx(0.2) and spy["reason"] == "negative or absent forward earnings"
    assert r["metrics"]["Coverage"] == pytest.approx(0.8) and r["metrics"]["Positions"] == 1
    assert "Excluded" in r["summary"] and "SPY (20.0%)" in r["summary"]
    none = run(pf, parse_positions("SPY:100", "pct"))
    assert none["status"] == "nodata" and none["positions"][0]["ticker"] == "SPY"


class FakeLLM:
    def __init__(self, reply="SENTIMENT: Fairly priced.\n\nPORTFOLIO:\n🐂 Bull: Quality.\n\n🐻 Bear: Concentration."):
        self.reply, self.prompts = reply, []

    def status(self, **kw):
        return {"available": True, "model": "fake"}

    def generate(self, prompt, max_tokens=None, on_delta=None, cancelled=None, on_rewind=None):
        self.prompts.append(prompt)
        for chunk in (self.reply[:10], self.reply[10:]):
            on_delta(None, chunk, {"ttft_s": 0.2, "tokens": 3})
        return self.reply, {"model": "fake-model", "reasoning": "off",
                            "metrics": {"ttft_s": 0.25, "tok_s": 42.0, "tokens": 30, "elapsed_s": 1.0}}


def wait_ai(pf, key, timeout=5):
    t0 = time.time()
    while True:
        ai = pf.request_ai(key)
        if ai["status"] in ("done", "error", "unavailable"):
            return ai
        assert time.time() - t0 < timeout, ai
        time.sleep(0.02)


def test_ai_verdict(settings, jm):
    llm = FakeLLM()
    pf = PortfolioAnalyzer(settings, jm, llm=llm, benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:60,AAPL:40", "pct"))
    assert r["ai"] is True
    ai = wait_ai(pf, r["key"])
    assert ai["status"] == "done" and ai["model"] == "fake-model"
    assert (ai["verdict"], ai["bull"], ai["bear"]) == ("Fairly priced.", "Quality.", "Concentration.")
    m = ai["metrics"]  # the ticker overview's metrics bar; TTFT and Time count from the request
    assert m["tok_s"] == 42.0 and m["tokens"] == 30 and ai["reasoning"] == "off" and ai["phase"] is None
    assert m["ttft_s"] >= 0.25 and m["elapsed_s"] >= 1.0 and m["elapsed_s"] - m["ttft_s"] == pytest.approx(0.75)
    assert len(llm.prompts) == 1 and PORTFOLIO_VERDICT_TASK in llm.prompts[0]
    assert "[60.0% of portfolio]" in llm.prompts[0] and "Microsoft Corporation" in llm.prompts[0]  # portal briefs
    assert wait_ai(pf, r["key"])["status"] == "done" and len(llm.prompts) == 1  # one overview per portfolio
    assert pf.request_ai("0123456789abcdef")["need_analysis"] is True


def test_ai_metrics_while_running(settings, jm):
    gate = threading.Event()

    class Slow(FakeLLM):
        def generate(self, prompt, max_tokens=None, on_delta=None, cancelled=None, on_rewind=None):
            on_delta("hmm", None, {"reasoning_tokens": 5})
            gate.wait(5)
            return super().generate(prompt, max_tokens, on_delta, cancelled, on_rewind)
    pf = PortfolioAnalyzer(settings, jm, llm=Slow(), benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:100", "pct"))
    t0 = time.time()
    ai = pf.request_ai(r["key"])
    while ai.get("phase") != "thinking":
        assert time.time() - t0 < 5, ai
        time.sleep(0.02)
        ai = pf.request_ai(r["key"])
    assert ai["status"] == "running" and ai["metrics"]["reasoning_tokens"] == 5
    assert ai["metrics"]["elapsed_s"] >= 0  # the Time pill ticks before the first token
    gate.set()
    assert wait_ai(pf, r["key"])["status"] == "done"


def test_ai_thinks_until_the_verdict_starts(settings, jm):
    """Blank tokens and a prefilled <think> (its text arrives as content, then is taken back) are still thinking, and
    the reasoning never reaches the page."""
    phases, views = [], []

    class Thinker(FakeLLM):
        def generate(self, prompt, max_tokens=None, on_delta=None, cancelled=None, on_rewind=None):
            def look():
                views.append(pf.request_ai(r["key"]))
                phases.append(views[-1]["phase"])
            for reasoning, content in (("secret plan", "\n"), ("more of it", ""), (None, "leaked")):
                on_delta(reasoning, content, {})
                look()
            on_rewind("leaked")
            look()
            out = super().generate(prompt, max_tokens, on_delta, cancelled, on_rewind)
            look()
            return out
    pf = PortfolioAnalyzer(settings, jm, llm=Thinker(), benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:100", "pct"))
    ai = wait_ai(pf, r["key"])
    assert ai["status"] == "done" and ai["verdict"] == "Fairly priced."
    assert phases == ["thinking", "thinking", "writing", "thinking", "writing"]
    assert views[3]["text"] == "" and "secret plan" not in json.dumps(views + [ai])


class Budget:
    """ui.gemini.GeminiBudget's face to the inference queue: ``rpm`` requests, then none."""
    def __init__(self, rpm):
        self.rpm, self.used = rpm, 0

    def try_acquire(self, symbol):
        if self.used >= self.rpm:
            return False
        self.used += 1
        return True

    def retry_after(self):
        return 42

    def status(self):
        return {"rpm": self.rpm, "used": self.used}


def gated(gate):
    class Slow(FakeLLM):
        def generate(self, prompt, *a, **kw):
            gate.wait(5)
            return super().generate(prompt, *a, **kw)
    return Slow()


def test_ai_joins_the_ticker_inference_queue(settings, jm, monkeypatch):
    """A verdict is admitted like a ticker overview: one at a time on the local model, the next ones on Gemini within
    its quota, then the rule-based Quick verdict with retry_after. Nothing caps the visitors in all; a visitor may
    have one verdict queued or being written (each weighting is its own key)."""
    from ui import portfolio
    gate = threading.Event()
    llm, gemini = gated(gate), gated(gate)
    monkeypatch.setattr(jm.inference, "budget", Budget(2))
    pf = PortfolioAnalyzer(settings, jm, llm=llm, gemini=gemini, benchmarks=lambda: BENCH, plot=fake_plot([]))
    keys = [run(pf, parse_positions(f"MSFT:{w},AAPL:{100 - w}", "pct"))["key"] for w in (60, 50, 40, 30)]
    first = pf.request_ai(keys[0], client="203.0.113.1")
    assert first["status"] in ("queued", "running") and first["backend"] == "local"
    busy = pf.request_ai(keys[1], client="203.0.113.1")
    assert busy["status"] == "busy" and busy["reason"] == "visitor_busy" and busy["retry_after"] > 0
    assert pf.request_ai(keys[0], client="203.0.113.1")["status"] in ("queued", "running")  # its own: progress
    assert pf.request_ai(keys[1], client="203.0.113.2")["backend"] == "gemini"  # the local model is writing one
    assert pf.request_ai(keys[2], client="203.0.113.3")["backend"] == "gemini"
    assert jm.inference._outside == {"local": 1, "gemini": 2}  # the ticker overviews see the local backlog
    quick = pf.request_ai(keys[3], client="203.0.113.4")  # Gemini's minute is used up too
    assert quick["status"] == "unavailable" and quick["fallback"] == "quick" and quick["reason"] == "busy"
    assert quick["retry_after"] >= portfolio.RETRY_GAP and "weighted PEG" in quick["quick"]["verdict"]
    assert quick["quick"]["bull"] and quick["quick"]["bear"]
    assert jm.inference.counts == {"local": 1, "gemini": 2, "paused": 1}
    gate.set()
    for k in keys[:3]:
        ai = wait_ai(pf, k)
        assert ai["status"] == "done" and "fallback" not in ai
    t0 = time.time()
    while pf._ai_pending:
        assert time.time() - t0 < 5
        time.sleep(0.02)
    assert jm.inference._outside == {"local": 0, "gemini": 0}
    assert len(llm.prompts) == 1 and len(gemini.prompts) == 2
    monkeypatch.setattr(portfolio, "RETRY_GAP", 0)  # ↻ Retry AI once the countdown is over: the local model is free
    assert pf.request_ai(keys[3], client="203.0.113.4")["backend"] == "local"
    assert wait_ai(pf, keys[3])["status"] == "done" and len(llm.prompts) == 2


def test_ai_backlog_counts_for_the_tickers(settings, jm):
    """A portfolio verdict on the local model takes one of the ticker overviews' places, and a failed one leaves the
    Quick verdict with ↻ Retry AI."""
    from ui.inference_queue import InferenceQueue
    q = InferenceQueue(2)
    assert q.admit("PORTFOLIO", True, 0, outside_slots=1) == ("local", 0)
    assert q.admit("PORTFOLIO", True, 0, outside_slots=1)[0] is None  # one verdict at a time on the local model
    assert q.admit("MSFT", True, 1)[0] is None  # 1 ticker + 1 verdict pending = the low watermark
    q.finished("local")
    assert q.admit("MSFT", True, 1) == ("local", 0)

    class Broken(FakeLLM):
        def generate(self, prompt, *a, **kw):
            raise RuntimeError("boom")
    pf = PortfolioAnalyzer(settings, jm, llm=Broken(), benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:60,AAPL:40", "pct"))
    ai = wait_ai(pf, r["key"])
    assert ai["status"] == "error" and ai["fallback"] == "quick" and ai["quick"]["verdict"]
    assert 0 < ai["retry_after"] <= 3 and jm.inference._outside["local"] == 0


def test_portfolio_deep_dive(settings, jm):
    pf = PortfolioAnalyzer(settings, jm, llm=FakeLLM(), benchmarks=lambda: BENCH, plot=fake_plot([]))
    assert pf.deep_dive("0123456789abcdef") is None
    r = run(pf, parse_positions("MSFT:60,AAPL:40", "pct"))
    dd = pf.deep_dive(r["key"])
    assert dd["ai"] in ("pending", "included") and dd["words"] > 500
    wait_ai(pf, r["key"])
    dd = pf.deep_dive(r["key"])
    text = dd["prompt"]
    assert dd["ai"] == "included" and dd["words"] == len(text.split())
    assert text.startswith("You are a senior portfolio manager") and "2 positions ($MSFT 60.0%, $AAPL 40.0%)" in text
    assert "beat the S&P 500" in text and "## Report format" in text and "Position calls" in text
    assert "Weighted metrics:" in text and "Weighted PEG" in text  # the X-ray's summary
    assert text.index("POSITION 1: $MSFT · 60.0%") < text.index("POSITION 2: $AAPL · 40.0%")
    assert text.count("Microsoft Corporation") >= 1 and "Verdict: Fairly priced." in text  # data blocks, local verdict
    assert "=== NOTES ON THE DATA ===" in text and "harmonic weighted means" in text
    off = PortfolioAnalyzer(settings, jm, benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(off, parse_positions("MSFT:100", "pct"))
    assert off.deep_dive(r["key"])["ai"] == "disabled" and "AI overview is disabled" in off.deep_dive(r["key"])["prompt"]


def test_ai_off_and_unavailable(settings, jm):
    pf = PortfolioAnalyzer(settings, jm, benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:100", "pct"))
    assert r["ai"] is False and pf.request_ai(r["key"])["status"] == "unavailable"

    class Down(FakeLLM):
        def status(self, **kw):
            return {"available": False}
    pf = PortfolioAnalyzer(settings, jm, llm=Down(), benchmarks=lambda: BENCH, plot=fake_plot([]))
    r = run(pf, parse_positions("MSFT:100", "pct"))
    ai = wait_ai(pf, r["key"])  # no model up: the Quick verdict
    assert ai["status"] == "unavailable" and ai["reason"] == "offline" and ai["fallback"] == "quick"
    assert ai["quick"]["verdict"] and ai["retry_after"] > 0


# ── HTTP ────────────────────────────────────────────────────────────────────
@pytest.fixture
def api(settings, jm):
    pf = PortfolioAnalyzer(settings, jm, llm=FakeLLM(), benchmarks=lambda: BENCH, plot=fake_plot([]))
    httpd = PortalServer(("127.0.0.1", 0), make_handler(PortalApp(settings, jobs=jm, portfolio=pf)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def get(httpd, path):
    c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    c.request("GET", path)
    r = c.getresponse()
    body = r.read()
    c.close()
    return r, json.loads(body) if r.getheader("Content-Type", "").startswith("application/json") else body


def test_api_end_to_end(api, capsys):
    r, snap = get(api, "/api/portfolio?m=amt&p=MSFT:%244300,AAPL:20sh")
    assert r.status == 200
    t0 = time.time()
    while snap["status"] == "running":
        assert time.time() - t0 < 10
        time.sleep(0.05)
        r, snap = get(api, "/api/portfolio?m=amt&p=MSFT:%244300,AAPL:20sh&poll=1")
    assert snap["status"] == "done", snap
    r, png = get(api, snap["chart"]["url"])
    assert r.status == 200 and r.getheader("Content-Type") == "image/png"
    r, jpg = get(api, snap["chart"]["preview"])
    assert r.status == 200 and r.getheader("Content-Type") == "image/jpeg"
    t0 = time.time()
    while True:
        r, ai = get(api, f"/api/portfolio/ai?k={snap['key']}")
        if ai["status"] == "done":
            break
        assert time.time() - t0 < 5, ai
        time.sleep(0.05)
    assert ai["verdict"] == "Fairly priced." and ai["metrics"]["tok_s"] == 42.0
    r, dd = get(api, f"/api/portfolio/deepdive?k={snap['key']}")
    assert r.status == 200 and dd["ai"] == "included" and "$MSFT" in dd["prompt"]
    r, page = get(api, "/?pf=MSFT:$4300,AAPL:20sh&m=amt")  # the portfolio page: the same HTML as home
    assert r.status == 200 and b'id="portfolio-page"' in page and b'id="pf-switch"' in page
    log = capsys.readouterr().err
    assert "/api/portfolio?…" in log and "/api/portfolio/deepdive?…" in log and "GET /?… " in log
    assert "4300" not in log  # amounts never reach the access log


def test_api_visitor_busy_ai_is_a_429_with_retry_after(settings, jm):
    """--public: a visitor's second portfolio verdict waits for their first (the page asks again after Retry-After)."""
    settings.public = True
    gate = threading.Event()
    pf = PortfolioAnalyzer(settings, jm, llm=gated(gate), benchmarks=lambda: BENCH, plot=fake_plot([]))
    keys = [run(pf, parse_positions(spec, "pct"))["key"] for spec in ("MSFT:60,AAPL:40", "MSFT:50,AAPL:50")]
    httpd = PortalServer(("127.0.0.1", 0), make_handler(PortalApp(settings, jobs=jm, portfolio=pf)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def ask(key, ip):
        c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        c.request("GET", f"/api/portfolio/ai?k={key}", headers={"Host": "lynch.example.com", "CF-Connecting-IP": ip})
        r = c.getresponse()
        body = json.loads(r.read())
        c.close()
        return r, body
    try:
        r, body = ask(keys[0], "203.0.113.5")
        assert r.status == 200 and body["status"] in ("queued", "running")
        r, body = ask(keys[1], "203.0.113.5")
        assert r.status == 429 and r.getheader("Retry-After") == "10" and body["reason"] == "visitor_busy"
        r, body = ask(keys[1], "198.51.100.7")  # another visitor: no cap in all (here the Quick verdict: no Gemini)
        assert r.status == 200 and body["status"] == "unavailable" and body["fallback"] == "quick"
    finally:
        gate.set()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("path,status", [
    ("/api/portfolio?m=pct&p=MSFT:50", 400), ("/api/portfolio?m=amt&p=MSFT:1", 400),
    ("/api/portfolio/ai?k=nothex", 400), ("/api/portfolio/deepdive?k=nothex", 400),
    ("/api/portfolio/deepdive?k=0123456789abcdef", 404),
    ("/portfolio/0123456789abcdef.png", 404), ("/portfolio/../x.png", 404),
])
def test_api_rejects(api, path, status):
    r, body = get(api, path)
    assert r.status == status


def test_api_without_search(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path)
    httpd = PortalServer(("127.0.0.1", 0), make_handler(PortalApp(s)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert get(httpd, "/api/portfolio?m=pct&p=MSFT:100")[0].status == 404
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── the donut ───────────────────────────────────────────────────────────────
WEIGHTS = {"MSFT": 0.42, "AAPL": 0.25, "NVDA": 0.15, "GOOGL": 0.10, "KO": 0.03, "PEP": 0.025, "T": 0.025}
WM = {"PE": 28.1, "FwdPE": 24.3, "2YFwd": 21.0, "PEG": 1.42, "MedianPEG": 1.38, "Dev_SD": 0.35, "Growth": 15.2, "Trend": 18.3,
      "Bull": 18.0, "Base": 12.4, "Bear": 4.2, "IncomeGrade": "A", "CreditRating": "AA"}


def test_donut_text_is_the_visualizers():
    from graphics.visualizer import LynchPinVisualizer
    viz = LynchPinVisualizer.__new__(LynchPinVisualizer)
    d = fastchart.donut_text(WEIGHTS, WM, BENCH)
    t = viz.portfolio_text(WEIGHTS, WM, BENCH)
    assert (d["title"], d["peg"], d["badge"], d["stats_box"], d["quality_box"]) == \
        (t["title"], t["peg"], t["badge"], t["stats_box"], t["quality_box"])
    assert [s["text"] for s in d["slices"]] == ["MSFT\n42.0%", "AAPL\n25.0%", "NVDA\n15.0%", "GOOGL\n10.0%",
                                                "Other (3)\n8.0%"]
    assert d["badge_red"] is True and not any(s["small"] for s in d["slices"])
    assert "- W. 5Y Growth:   15.2%\n- W. 5Y Trend:    18.3%\n" in d["stats_box"]  # fwd and trailing, as a ticker's
    assert {len(line) for line in d["stats_box"].split("\n")} == {23}
    lone = fastchart.donut_text({"MSFT": 0.98, "KO": 0.02}, dict(WM, Dev_SD=-0.4), BENCH)
    assert lone["slices"][1] == {"weight": 0.02, "text": "KO 2.0%", "small": True} and lone["badge_red"] is False


@native
@pytest.mark.parametrize("weights,wm", [(WEIGHTS, WM), ({"MSFT": 0.98, "KO": 0.02}, dict(WM, Dev_SD=-0.4)),
                                        ({"MSFT": 1.0}, dict(WM, Dev_SD=None, PEG=None))])
def test_native_donut_matches_matplotlib(tmp_path, weights, wm):
    from graphics.visualizer import LynchPinVisualizer
    ours, timings = fastchart.plot_portfolio(weights, wm, BENCH, str(tmp_path / "native"), "p.png")
    assert timings is not None and timings["png_bytes"] > 0  # drawn natively, not by the matplotlib fallback
    theirs = LynchPinVisualizer(output_dir=str(tmp_path / "mpl")).plot_portfolio(weights, wm, BENCH, filename="p.png")
    a, b = Image.open(ours).convert("RGB"), Image.open(theirs).convert("RGB")
    assert a.size[1] == b.size[1] == 2100 and abs(a.size[0] - b.size[0]) <= 6, (a.size, b.size)
    w = min(a.size[0], b.size[0])
    diff = np.abs(np.asarray(a, dtype=np.int16)[:, :w] - np.asarray(b, dtype=np.int16)[:, :w]).max(axis=2)
    assert diff.mean() < 3.0, diff.mean()  # same layout: anti-aliasing and sub-pixel placement differ
    assert (diff > 96).mean() < 0.01
    from ui import imaging
    preview = imaging.jpeg_preview(ours, imaging.plot_preview_dir(ours), imaging.PLOT_PREVIEW_WIDTH)
    with Image.open(preview) as im:
        assert im.size[0] == imaging.PLOT_PREVIEW_WIDTH


def test_donut_falls_back_to_matplotlib(tmp_path, monkeypatch):
    def broken(spec):
        raise fastchart.NativeChartError("boom")
    monkeypatch.setattr(fastchart, "render", broken)
    path, timings = fastchart.plot_portfolio(WEIGHTS, WM, BENCH, str(tmp_path), "p.png")
    assert timings is None
    with Image.open(path) as im:
        assert im.size[1] == 2100
