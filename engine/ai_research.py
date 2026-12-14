import math
import json
import re
import time
import os
import requests
from google import genai


# Paid Tier 1 Gemini (separate billing-linked GCP project, e.g. Google AI Pro $10/mo Developer
# Program credits). Kept on its own key so the unbilled GEMINI_API_KEY project stays 100% Free Tier
# for both the fallback tiers below and the web portal (ui/gemini.py). Override via GEMINI_PAID_MODEL.
# Default thinking level is MEDIUM (Neon defaults to HIGH, which spent ~10.5K thinking tokens on a
# 4-ticker batch); override via GEMINI_PAID_THINKING_LEVEL (LOW/MEDIUM/HIGH/XHIGH, or DEFAULT).
GEMINI_PAID_MODEL = "gemini-4-neon"
GEMINI_PAID_THINKING_LEVEL = "MEDIUM"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# OpenRouter "Free Models Router" (https://openrouter.ai/openrouter/free):
# "The simplest way to get free inference. openrouter/free is a router that selects free
# models at random from the models available on OpenRouter. The router smartly filters for
# models that support features needed for your request such as image understanding, tool
# calling, structured outputs and more." Zero cost per token, 200K-token context window,
# text + image in / text out.
OPENROUTER_FREE_MODEL = "openrouter/free"

# Meta AI developer API (https://dev.meta.ai) — OpenAI Responses-style endpoint. Paid last resort:
# "Muse Spark 1.3 Contributor" is the same model as Muse Spark 1.3 at up to 95% off ($0.10/M in,
# $0.20/M out) in exchange for inputs/outputs being used to train Meta's models; 1M context,
# rate-limited by tokens. Measured: an 8-ticker batch is ~3.7K tokens in / ~10.7K out (output includes
# billed reasoning tokens) ≈ $0.0025; a 16-position portfolio roughly double that.
META_URL = "https://api.meta.ai/v1/responses"
META_MODEL = "muse-spark-1.3-contributor"

# Error signatures that mean "the model is busy / rate limited" → worth retrying the same tier.
_TRANSIENT_MARKERS = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "502", "504", "overloaded")


# Section 1 of a portfolio X-ray prompt: the verdict plus a portfolio-level bull and bear thesis. The scan thread
# (main.py --portfolio) and the portal's Portfolio Analyzer (ui/portfolio.py) ask for it the same way.
PORTFOLIO_VERDICT_TASK = (
    "SECTION 1 — PORTFOLIO VERDICT:\n"
    "First a one-line verdict (100-150 characters) on this PORTFOLIO as a whole: is it priced "
    "for GARP, how concentrated/quality is it, and what is the single biggest thing the holder "
    "should watch? Then a portfolio-level bull and bear thesis, each 3-5 sentences (roughly "
    "500-700 characters), weighing positions by their weight — the top holdings drive the verdict. "
    "Cover concentration, sector overlap, the weighted PEG vs its historical mean, weighted base ROI "
    "vs what an index would give, and the weighted Income Grade / Credit Rating. Weigh the weighted "
    "5Y growth forecast (fwd) against the weighted 5Y EPS trend (trl): a forecast below the trend is "
    "backed by history (a bigger base grows slower), one well above it needs a re-acceleration across "
    "the top holdings (a stretch), and a sharp slowdown from it is a possible thesis break. Name tickers where "
    "it helps, but do NOT prefix them with $ inside these paragraphs.\n\n"
    "Use EXACTLY this layout for Section 1:\n\n"
    "SENTIMENT: [your one-line verdict here]\n\n"
    "PORTFOLIO:\n"
    "🐂 Bull: [portfolio bull thesis]\n\n"
    "🐻 Bear: [portfolio bear thesis]"
)


def _is_transient(error_msg):
    if _is_fatal(error_msg):
        return False
    return any(marker in error_msg for marker in _TRANSIENT_MARKERS)


# Error signatures that are account-, billing-, or daily-cap-level (bad key, no credits, spend cap
# hit, prepay depleted, billing disabled, daily quota exhausted) → retrying with 30s/60s backoff or
# re-rolling a random router cannot help; skip straight to the next tier. Checked before
# _is_transient because Google AI Studio returns spend-cap and prepay depletion as HTTP 429
# RESOURCE_EXHAUSTED. Matched case-insensitively.
_FATAL_MARKERS = (
    "401", "402", "403", "unauthorized", "invalid_api_key", "api_key_invalid", "api key not valid",
    "no auth credentials", "insufficient credits", "credits are depleted", "prepayment",
    "spending cap", "spend cap", "billing_disabled", "billing account", "perday",
)


def _is_fatal(error_msg):
    low = (error_msg or "").lower()
    return any(marker in low for marker in _FATAL_MARKERS)


class LynchPinResearcher:
    ATTEMPTS_PER_TIER = 3
    MAX_DELAY = 120  # seconds; cap for exponential backoff between busy retries

    def __init__(self):
        paid_gemini_key = (os.environ.get("GEMINI_PAID_API_KEY") or "").strip()
        # Separate billing-linked project (e.g. Google AI Pro $10/mo Cloud credits) — skips cleanly when unset
        self.paid_client = genai.Client(api_key=paid_gemini_key) if paid_gemini_key else None
        self.paid_model = (os.environ.get("GEMINI_PAID_MODEL") or "").strip() or GEMINI_PAID_MODEL
        raw_level = os.environ.get("GEMINI_PAID_THINKING_LEVEL")
        if raw_level is None:
            self.paid_thinking_level = GEMINI_PAID_THINKING_LEVEL
        else:
            lv = raw_level.strip().upper()
            self.paid_thinking_level = None if lv in ("", "DEFAULT", "AUTO", "NONE") else lv
        self._warned_thinking_sdk = False

        gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
        # Free-tier Gemini tiers are skipped when no key is set
        self.client = genai.Client(api_key=gemini_key) if gemini_key else None
        # 3.8/3.7 Flash are nearly always 503 on the free tier; 3.6 Flash answers most often of the
        # full Flash models. Flash-Lite is served from a separate, far less congested pool, so it
        # rarely shares the primary's busy window. The -latest alias follows the newest Lite
        # release (gemini-3.5-flash-lite as of 2026-10-07).
        self.best_model = "gemini-3.6-flash"
        self.backup_model = "gemini-flash-lite-latest"
        self.openrouter_model = OPENROUTER_FREE_MODEL
        self.openrouter_api_key = os.environ.get("OPENROUTER_API_KEY")
        # Paid last resort; dev.meta.ai's quick-start names the variable MODEL_API_KEY, accept both
        self.meta_model = META_MODEL
        self.meta_api_key = os.environ.get("META_API_KEY") or os.environ.get("MODEL_API_KEY")
        if not self.paid_client and not self.client and not self.openrouter_api_key and not self.meta_api_key:
            print("⚠️  None of GEMINI_PAID_API_KEY / GEMINI_API_KEY / OPENROUTER_API_KEY / META_API_KEY is set "
                  "— AI research will be unavailable.")

    # ── provider adapters ────────────────────────────────────────────────────────
    def _thinking_config(self, level):
        """Builds a GenerateContentConfig carrying ``thinkingLevel``.

        Uses ``ThinkingConfig(thinking_level=...)`` on google-genai 2.x; falls back to
        ``HttpOptions(extra_body=...)`` on google-genai 1.x (or for levels not yet in the SDK's
        ``ThinkingLevel`` enum, such as ``XHIGH``).
        """
        types = getattr(genai, "types", None)
        thinking_cls = getattr(types, "ThinkingConfig", None)
        thinking_enum = getattr(types, "ThinkingLevel", None)
        cfg_cls = getattr(types, "GenerateContentConfig", None)
        http_cls = getattr(types, "HttpOptions", None)
        thinking_fields = getattr(thinking_cls, "model_fields", None) or {}
        enum_members = thinking_enum.__members__ if isinstance(thinking_enum, type) and hasattr(thinking_enum, "__members__") else None
        if (thinking_cls and cfg_cls and "thinking_level" in thinking_fields
                and (enum_members is None or level in enum_members)):
            try:
                return cfg_cls(thinking_config=thinking_cls(thinking_level=level))
            except Exception:  # fall through to extra_body
                pass
        http_fields = getattr(http_cls, "model_fields", None) or {}
        if http_cls and cfg_cls and "extra_body" in http_fields:
            return cfg_cls(http_options=http_cls(
                extra_body={"generationConfig": {"thinkingConfig": {"thinkingLevel": level}}}
            ))
        if not self._warned_thinking_sdk:
            self._warned_thinking_sdk = True
            print(f"⚠️  Installed google-genai SDK does not support thinking_level={level!r}; "
                  "using the model default (upgrade google-genai to enable it).")
        return None

    @staticmethod
    def _extract_gemini_text(response):
        """Concatenates non-thought text parts directly from candidates[0].content.parts so Gemini 4's
        ``thought_signature`` part does not trigger the SDK's noisy ``response.text`` warning."""
        candidates = getattr(response, "candidates", None)
        if isinstance(candidates, (list, tuple)) and candidates:
            content = getattr(candidates[0], "content", None)
            parts = getattr(content, "parts", None)
            if isinstance(parts, (list, tuple)):
                texts = [
                    p.text for p in parts
                    if isinstance(getattr(p, "text", None), str)
                    and not (isinstance(getattr(p, "thought", None), bool) and p.thought)
                ]
                return "".join(texts) if texts else None
        return getattr(response, "text", None)

    def _call_gemini_client(self, client, model, prompt, tier_label="Gemini", thinking_level=None):
        kwargs = {"model": model, "contents": prompt}
        if thinking_level:
            cfg = self._thinking_config(thinking_level)
            if cfg is not None:
                kwargs["config"] = cfg
        response = client.models.generate_content(**kwargs)
        text = self._extract_gemini_text(response)
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError(f"{tier_label} returned empty content ({model})")
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            p_tok = getattr(usage, "prompt_token_count", None)
            c_tok = getattr(usage, "candidates_token_count", None)
            t_tok = getattr(usage, "thoughts_token_count", None)
            is_int = lambda v: isinstance(v, int) and not isinstance(v, bool)
            if any(is_int(v) for v in (p_tok, c_tok, t_tok)):
                think = f" (+{t_tok} thinking)" if is_int(t_tok) and t_tok > 0 else ""
                print(f"ℹ️  {tier_label} {model}: {p_tok if is_int(p_tok) else '?'} in / "
                      f"{c_tok if is_int(c_tok) else '?'}{think} out tokens")
        return text

    def _call_paid_gemini_model(self, model, prompt):
        return self._call_gemini_client(self.paid_client, model, prompt,
                                        tier_label="Gemini (paid)", thinking_level=self.paid_thinking_level)

    def _call_gemini_model(self, model, prompt):
        return self._call_gemini_client(self.client, model, prompt, tier_label="Gemini")

    def _call_meta_model(self, model, prompt):
        """Non-streaming call to Meta's Responses API; returns the concatenated output text.

        Response shape (OpenAI Responses convention): ``output`` is a list of items; the
        assistant text lives in items of ``type == "message"`` as ``content[].text`` parts of
        ``type == "output_text"``. ``reasoning`` items and any other part types are ignored.
        Some servers also expose a convenience ``output_text`` string — used when present.
        """
        resp = requests.post(
            META_URL,
            headers={"Authorization": f"Bearer {self.meta_api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
                "stream": False,
            },
            # Non-streaming + reasoning model: ~100s for 8 tickers, ~200s for a 16-position portfolio
            timeout=(30, 600),
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Meta HTTP {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        if body.get("error"):
            err = body["error"]
            raise RuntimeError(f"Meta error {err.get('code', '') if isinstance(err, dict) else ''}: "
                               f"{err.get('message', err) if isinstance(err, dict) else err}")
        text = body.get("output_text")
        if not isinstance(text, str) or not text.strip():
            parts = []
            for item in body.get("output") or []:
                if item.get("type") != "message":
                    continue
                for part in item.get("content") or []:
                    if part.get("type") == "output_text" and part.get("text"):
                        parts.append(part["text"])
            text = "".join(parts)
        text = text.strip()
        if not text:
            raise RuntimeError(f"Meta returned empty content (status: {body.get('status')})")
        usage = body.get("usage") or {}
        if usage:
            print(f"ℹ️  Meta {model}: {usage.get('input_tokens', '?')} in / {usage.get('output_tokens', '?')} out tokens")
        return text

    def _call_openrouter_model(self, model, prompt):
        """OpenAI-compatible streaming chat completion against OpenRouter.

        Streams SSE chunks and concatenates ``choices[0].delta.content``. Reasoning
        models served by the router also emit ``delta.reasoning`` — that is ignored,
        only the final answer text is returned.
        """
        resp = requests.post(
            OPENROUTER_URL,
            headers={
                "Authorization": f"Bearer {self.openrouter_api_key}",
                "Content-Type": "application/json",
                # Optional attribution headers recommended by OpenRouter
                "HTTP-Referer": "https://github.com/duman190/the-lynch-pin",
                "X-Title": "The Lynch Pin",
            },
            json={"model": model, "stream": True, "messages": [{"role": "user", "content": prompt}]},
            stream=True,
            timeout=(30, 300),
        )
        if resp.status_code != 200:
            raise RuntimeError(f"OpenRouter HTTP {resp.status_code}: {resp.text[:300]}")

        parts = []
        served_by = None
        resp.encoding = "utf-8"  # SSE has no charset header → requests would default to ISO-8859-1 (mojibake on emoji)
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line or not raw_line.startswith("data:"):
                continue  # keep-alive comments / blank separators
            payload = raw_line[len("data:"):].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except ValueError:
                continue
            # OpenRouter may send an error envelope mid-stream (e.g. upstream provider 429/503)
            if "error" in chunk:
                err = chunk["error"]
                code = err.get("code", "") if isinstance(err, dict) else ""
                msg = err.get("message", err) if isinstance(err, dict) else err
                raise RuntimeError(f"OpenRouter error {code}: {msg}")
            served_by = served_by or chunk.get("model")
            for choice in chunk.get("choices") or []:
                content = (choice.get("delta") or {}).get("content")
                if content:
                    parts.append(content)

        text = "".join(parts).strip()
        if not text:
            raise RuntimeError(f"OpenRouter returned empty content (model: {served_by})")
        print(f"ℹ️  OpenRouter routed to {served_by}")
        return text

    # ── fallback chain ───────────────────────────────────────────────────────────
    def _tiers(self):
        """Ordered (label, model, caller, reroll) tiers. A tier only joins when its API key is set.

        ``reroll`` marks a tier whose model is a random router: every call may land on a
        different model, so a non-transient error from one draw says nothing about the next
        and the tier is retried instead of abandoned.
        """
        tiers = []
        if self.paid_client:
            tiers.append(("GEMINI (paid)", self.paid_model, self._call_paid_gemini_model, False))
        if self.client:
            tiers += [
                ("BEST", self.best_model, self._call_gemini_model, False),
                ("BACKUP", self.backup_model, self._call_gemini_model, False),
            ]
        if self.openrouter_api_key:
            tiers.append(("OPENROUTER", self.openrouter_model, self._call_openrouter_model, True))
        if self.meta_api_key:
            tiers.append(("META (paid)", self.meta_model, self._call_meta_model, False))
        return tiers

    def _backoff(self, delay, i):
        """Exponential backoff for the i-th (0-based) retry within a tier: delay, 2×, 4×… capped."""
        return min(delay * (2 ** i), self.MAX_DELAY)

    def _call_ai(self, prompt, delay=30, check=None, score=None):
        """5-layer fallback: paid Gemini → free best Gemini → free backup Gemini → OpenRouter free → Meta Muse (paid).

        Each tier gets ``ATTEMPTS_PER_TIER`` tries. Transient errors (503/429/...) are
        retried on the same tier with exponential backoff between attempts (``delay``, 2×, 4×…
        capped at ``MAX_DELAY`` seconds); no sleep follows a tier's final attempt, since the
        next call goes to a different model. Billing / spend-cap / credit-depletion / daily-quota
        errors (even when wrapped as HTTP 429 RESOURCE_EXHAUSTED) are classified as fatal and skip
        straight to the next tier with no sleep. Any other error also skips straight to the next
        tier — except on a ``reroll`` tier (the OpenRouter random router), where the next draw is a
        different model, so the tier is retried immediately unless the error is account-level
        (401/402/403 — a different model cannot fix a bad key).

        ``check(text)`` optionally validates a reply: it returns ``None`` when the reply is
        usable, else a short reason. A rejected reply burns the attempt and is retried
        immediately (no sleep — it is not a capacity problem). If every attempt is rejected,
        the rejected reply with the highest ``score(text)`` (default: length) is returned —
        but only if that score is positive, so a reply with nothing usable in it (e.g. a
        safety classifier's ``User Safety: safe``) is never used. Otherwise returns an
        ``AI Research Error: ...`` string.
        """
        tiers = self._tiers()
        total = self.ATTEMPTS_PER_TIER * len(tiers)
        last_error = "no AI tier available"
        best_rejected = None  # (score, text) of the most complete rejected reply
        for tier_idx, (tier_label, model, call, reroll) in enumerate(tiers):
            for i in range(self.ATTEMPTS_PER_TIER):
                attempt = tier_idx * self.ATTEMPTS_PER_TIER + i + 1
                try:
                    text = call(model, prompt)
                except Exception as e:
                    err = str(e)
                    last_error = err
                    last_in_tier = i == self.ATTEMPTS_PER_TIER - 1
                    if _is_transient(err):
                        if last_in_tier:
                            # Nothing to wait for: the next call goes to a different model / provider
                            print(f"⚠️  {tier_label} AI Busy ({model}): {err[:160]} — tier exhausted. "
                                  f"(Attempt {attempt}/{total})")
                            continue
                        wait = self._backoff(delay, i)
                        print(f"⚠️  {tier_label} AI Busy ({model}): {err[:160]} "
                              f"— retrying in {wait}s... (Attempt {attempt}/{total})")
                        time.sleep(wait)
                        continue
                    if reroll and not _is_fatal(err):
                        print(f"⚠️  {tier_label} AI Error ({model}): {err[:120]} "
                              f"— re-rolling... (Attempt {attempt}/{total})")
                        continue
                    print(f"⚠️  {tier_label} AI Error ({model}): {err[:120]} — switching tier.")
                    break
                reason = check(text) if check else None
                if reason is None:
                    return text
                s = score(text) if score else len(text)
                if best_rejected is None or s > best_rejected[0]:
                    best_rejected = (s, text)
                print(f"⚠️  {tier_label} AI reply unusable ({model}): {reason} "
                      f"— retrying... (Attempt {attempt}/{total})")
        if best_rejected is not None and best_rejected[0] > 0:
            print("⚠️  No fully usable AI reply; using the most complete one.")
            return best_rejected[1]
        if best_rejected is not None:
            last_error = "every AI reply was unusable"
        return f"AI Research Error: {last_error}"

    # Backwards-compatible alias
    _call_gemini = _call_ai

    @staticmethod
    def _format_grader(grade_result):
        """Formats income statement grade into a compact string for the prompt."""
        if not grade_result:
            return "Income Statement: N/A"
        lines = [f"Income Grade: {grade_result['grade']}"]
        for label, growth, sig in grade_result['items']:
            if growth is not None:
                emoji = sig.replace('🟢', 'GREEN').replace('🔵', 'BLUE').replace('🔴', 'RED').replace('⚪', 'N/A')
                lines.append(f"  {label}: {growth*100:+.0f}% [{emoji}]")
        return "\n".join(lines)

    @staticmethod
    def _format_balance_sheet(bs_result):
        """Formats balance sheet credit rating into a compact string for the prompt."""
        if not bs_result:
            return "Balance Sheet: N/A"
        lines = [f"Credit Rating: {bs_result['rating']} (Synthetic — Damodaran methodology)"]
        for label, val in bs_result['metrics']:
            if val is not None:
                lines.append(f"  {label}: {val:.1f}")
        return "\n".join(lines)

    @staticmethod
    def _format_technicals(tech_result):
        """Formats technical timing data into a compact string for the prompt."""
        if not tech_result:
            return "Technicals: N/A"
        line = (
            f"Technicals: {tech_result['signal']} | "
            f"Trend: {tech_result['trend']} (Price {tech_result['price_vs_sma200']:+.1f}% from SMA200) | "
            f"RSI: {tech_result['rsi']:.0f} | "
            f"ATR Compression: {tech_result['atr_compression']:.2f}"
        )
        zone = tech_result.get('accumulation_zone')
        if zone and len(zone) >= 2:
            if not (math.isnan(zone[0]) or math.isnan(zone[1])):
                line += f" | Accumulation Zone: ${int(zone[0])}-${int(zone[1])}"
        return line

    @staticmethod
    def _format_edge(edge_result):
        """Formats 6M directional edge data into a compact string for the prompt."""
        if not edge_result:
            return "6M Directional Edge: N/A"
        return (
            f"6M Directional Edge: {edge_result['best_edge']} | "
            f"Bull: {edge_result['bull_acc']:.0f}% acc, {edge_result['bull_pnl']:+.1f}% avg P&L ({edge_result['bull_n']} signals) | "
            f"Bear: {edge_result['bear_acc']:.0f}% acc, {edge_result['bear_pnl']:+.1f}% avg P&L ({edge_result['bear_n']} signals)"
        )

    @staticmethod
    def build_dataset(tickers_data, grader_data=None, bs_data=None, tech_data=None, edge_data=None, ticker_briefs=None):
        """The prompt's DATASET: one block per ticker (weight-tagged in a portfolio), its digested brief when
        ``ticker_briefs`` has one, else the raw metrics with the Base ROI math, grades, technicals and edge."""
        from engine.lynch_pin_core import _avg_eps_growth, _growth_decay, _scenario_pegs
        context_lines = []
        for d in tickers_data:
            ticker = d['Ticker'].replace('*', '')
            weight = d.get('Weight')
            w_tag = f" [{float(weight) * 100:.1f}% of portfolio]" if weight is not None else ""
            brief = (ticker_briefs or {}).get(ticker)
            if brief:  # the portal's digested data: no raw metrics needed
                context_lines.append(f"- {d['Ticker']}{w_tag}:\n{brief}")
                continue
            try:
                growth_val = float(d['5YGrowth'].replace('%', ''))
                mean_peg_val = float(d['Mean'])
                curr_peg_val = float(d['PEG'])
                dev_val = float(d['Dev_SD'])
                std_val = abs(curr_peg_val - mean_peg_val) / abs(dev_val) if dev_val else 0.0
                decay = _growth_decay(growth_val)
                terminal_growth = growth_val ** decay
                # Same scenario logic as the engine, so the "Base ROI math" matches the Base ROI shown
                _, t_peg, _ = _scenario_pegs(growth_val, mean_peg_val, curr_peg_val, std_val)
                implied_pe = t_peg * terminal_growth
                avg_growth = _avg_eps_growth(growth_val)  # EPS growth fades to the terminal growth (≥20%)
            except (ValueError, TypeError, ZeroDivisionError):
                growth_val, t_peg, terminal_growth, implied_pe, decay = 0, 0, 0, 0, 1.0
                avg_growth = 0
            eps_path = (f"EPS compounds at {avg_growth:.1f}%/yr for 5 years (growth fading from "
                        f"{d['5YGrowth']} to {terminal_growth:.1f}%)" if decay < 1
                        else f"EPS compounds at {d['5YGrowth']}/yr for 5 years")
            cyc = d.get('Cycle')
            div = str(d.get('DivYield') or '0%')
            div_num = float(div.rstrip('%')) if div.rstrip('%').replace('.', '', 1).isdigit() else 0.0
            if isinstance(cyc, dict) and (cyc.get('w_cyc') or 0) >= 0.25 and cyc.get('base_sc'):
                from engine.cyclical_roi import describe_cyclical_base_math
                base_val = float(str(d['Base']).replace('%', ''))
                base_math = describe_cyclical_base_math(base_val, float(d['FwdPE']), div_num, cyc, cyc['base_sc'])
            else:
                base_math = (
                    f"{eps_path}, terminal growth decays to {terminal_growth:.1f}% (decay {decay}), "
                    f"terminal PEG {t_peg:.2f} × {terminal_growth:.1f}% = {implied_pe:.0f}x implied PE. "
                    f"Current FwdPE is {d['FwdPE']}x → re-rates to {implied_pe:.0f}x at maturity."
                )
            line = (
                f"- {d['Ticker']}{w_tag}: PE {d['PE']}, FwdPE {d['FwdPE']}, 2YFwd {d['2YFwd']}, "
                f"Growth {d['5YGrowth']}"
                + (f" (trailing {d['TrendYears']}Y EPS trend {d['Trend']}/yr)" if d.get('TrendYears') else "")
                + f", PEG {d['PEG']} (Hist Mean: {d['Mean']}, Dev: {d['Dev_SD']} SD). "
                f"ROI Projections: Bull {d['Bull']}, Base {d['Base']}, Bear {d['Bear']}. "
                f"Base ROI math: {base_math}"
            )
            if div_num >= 0.05 and not (isinstance(cyc, dict) and (cyc.get('w_cyc') or 0) >= 0.25):
                line += f" The ROIs include its {div} dividend yield (total return = price return + dividends)."
            if grader_data and ticker in grader_data:
                line += "\n" + LynchPinResearcher._format_grader(grader_data[ticker])
            if bs_data and ticker in bs_data:
                line += "\n" + LynchPinResearcher._format_balance_sheet(bs_data[ticker])
            if tech_data and ticker in tech_data:
                line += "\n" + LynchPinResearcher._format_technicals(tech_data[ticker])
            if edge_data and ticker in edge_data:
                line += "\n" + LynchPinResearcher._format_edge(edge_data[ticker])
            context_lines.append(line)

        return "\n\n".join(context_lines)

    @staticmethod
    def build_prompt(tickers_data, grader_data=None, idx_name="SPY", bs_data=None, tech_data=None, edge_data=None,
                     portfolio_summary=None, ticker_briefs=None):
        """Builds single combined prompt for sentiment + per-ticker narratives.

        When ``portfolio_summary`` (a pre-formatted weighted-metrics block) is
        given, the dataset is treated as a holder's portfolio: the SENTIMENT
        line becomes a one-line verdict on the portfolio as a whole and each
        ticker is analysed as an existing position.

        ``ticker_briefs`` maps a ticker to its pre-digested data block (main.py builds it with
        ui.llm.scan_brief, the portal's AI-overview data): what the company does, market cap, margins,
        the analysts' price target, the reverse-DCF sentence with its verdict, grades, technicals, the
        6M edge and the Quick Overview's red flags. A ticker with a brief is described by it alone;
        others fall back to the raw metrics below.
        """
        context = LynchPinResearcher.build_dataset(tickers_data, grader_data, bs_data, tech_data, edge_data,
                                                   ticker_briefs)

        # Same three sections as the portal's AI overview (ui/llm.py PORTAL_SYSTEM): the company and the
        # analysts' target in 🤖, the reverse-DCF math first in 📊, the red flags in 🧪. The thread adds the
        # tweet-length limits, the cashtag headers and the options-income rules.
        daily_ticker_task = """SECTION 2 — PER-TICKER ANALYSIS:
For EACH ticker provide three labeled paragraphs. Start each block with a header line that is
ONLY the cashtag of that ticker followed by a colon — e.g. "$AAPL:" for AAPL. Never write the
literal word TICKER in the header.

$<cashtag>:
🤖: [Overview: STRICT MAX 250 characters. This is the tweet preview before "show more".
2-3 SHORT sentences. Start with what the company does and its moat (from its business description
when given, in your own words), then conviction vs risk from the valuation and Income Grade.
If waterfall accelerating (A/A+) = "sleep well" compounder.
If costs bloating (RED) = flag what could go wrong.
If PEG low but grade poor = trap vs opportunity.
End with the analysts' average price target in this short form, numbers as given:
"Analysts' target $X (Y% upside)" (or "downside"). Never add today's price.]

📊 Reverse DCF: [Only the math, and start with it: "X% base ROI requires EPS to compound at Y%/yr
for 5 years, re-rating from current Mx FwdPE to Nx implied PE at maturity." CITE ALL NUMBERS from
the "Reverse DCF" or "Base ROI math" line of the ticker. Do NOT mention decay exponents,
terminal PEG formulas, or intermediate calculation steps — just state the final implied PE.
Then what this demands operationally — specific revenue growth, margin targets, market share
gains needed. End with your verdict as one natural sentence in your own words: are these
assumptions realistic, achievable, or a stretch given the current trajectory, and why (what has
to go right)? Weigh the growth forecast against the trailing EPS trend: a forecast below the
trend is backed by history (a bigger base grows slower), one well above it needs a
re-acceleration (a stretch), and a sharp slowdown from it is a possible thesis break.
When the ticker's data gives the verdict on the assumptions and its reason, keep both, but
never write it as a label ("Assumptions: achievable", "Verdict: ..."). Do not describe the
company here; that belongs in 🤖. Use numbers freely, don't be vague.]

🧪 Stomach Test: [The specific bear case: why it could lag the market for 5 years, built on the
ticker's red flags when they are listed (a possible thesis break first), with numbers.
What keeps you up at night?
Be specific — real risks, not generic disclaimers. Be concise but thorough.
Only frame risks around a cycle peak or supply glut when the ticker's data explicitly flags a Cycle peak;
for compounders and margin-inflection stocks, focus on moat, execution, margin durability, valuation, or cash-flow risks instead.
Factor in balance sheet health: if credit rating is high (AA+/AAA), note the fortress balance sheet
as a mitigating factor. If rating is low (BBB or below), flag debt burden as a key risk.
Reference specific metrics like interest coverage, net debt/EBITDA, or debt service/FCF when relevant.
If Technicals show BEARISH or price is below SMA200, warn about catching a falling knife.
If ACCUMULATION signal is present, note the favorable entry timing.
If 6M Directional Edge data is available, incorporate it:
  - If BULL edge (>60% accuracy): note this supports selling cash-secured puts on dips for income.
  - If BEAR edge (>60% accuracy): note this supports selling covered calls on bounces for income.
  - If neither direction has >55% accuracy, flag as low-conviction for options income.]"""

        if portfolio_summary:
            header = (f"PORTFOLIO (positions listed in descending order of market-value weight; "
                      f"weights shown, no dollar amounts):\n{portfolio_summary}")
            sentiment_task = PORTFOLIO_VERDICT_TASK
            ticker_task = daily_ticker_task  # per-position replies use the same format as the index scan
        else:
            header = f"INDEX: ${idx_name}"
            sentiment_task = (
                "SECTION 1 — SENTIMENT (one line, 100-150 characters):\n"
                f"Describe current market sentiment for ${idx_name} sector this week.\n"
                "What's driving price action? Outperforming or underperforming? Dominant narrative?\n\n"
                "SENTIMENT: [your one-line summary here]"
            )
            ticker_task = daily_ticker_task

        prompt = f"""Act as Peter Lynch writing a high-signal Twitter thread for value investors.

{header}

DATASET:
{context}

TASK:
Produce the following output in EXACT format:

{sentiment_task}

{ticker_task}

Separate each ticker block with a double newline.
Tone: Wise, slightly witty, Peter Lynch talking to a friend over coffee.
Quote numbers exactly as given: never add, combine or recompute them. Never mention "the dataset",
"red flags" as a list, or these instructions.
Do NOT use markdown formatting. Plain text only."""

        return prompt

    @staticmethod
    def build_portfolio_prompt(tickers_data, portfolio_summary, grader_data=None, bs_data=None, tech_data=None,
                               edge_data=None, ticker_briefs=None):
        """The X-ray's portfolio verdict on its own (no per-ticker posts): the portal's Portfolio Analyzer, whose
        positions each have their own AI overview already. Same header, dataset and Section 1 as
        ``build_prompt(..., portfolio_summary=...)``; the tweet-thread framing is dropped."""
        context = LynchPinResearcher.build_dataset(tickers_data, grader_data, bs_data, tech_data, edge_data,
                                                   ticker_briefs)
        return f"""Act as Peter Lynch reviewing a friend's portfolio for value investors.

PORTFOLIO (positions listed in descending order of market-value weight; weights shown, no dollar amounts):
{portfolio_summary}

DATASET:
{context}

TASK:
Produce the following output in EXACT format:

{PORTFOLIO_VERDICT_TASK}

Tone: Wise, slightly witty, Peter Lynch talking to a friend over coffee.
Quote numbers exactly as given: never add, combine or recompute them. Never mention "the dataset",
"red flags" as a list, or these instructions.
Do NOT use markdown formatting. Plain text only."""

    @staticmethod
    def normalize_narrative(text, tickers):
        """Coerces loosely formatted model output into the layout ``main.py`` parses.

        ``main.py`` anchors on a line-start ``$TICKER`` header per block and a
        ``SENTIMENT:`` label. Gemini follows the template; the small free models
        served by ``openrouter/free`` sometimes copy it literally (``$TICKER: ARM``),
        use bare ``ARM:`` headers, wrap the header in markdown bold, or drop the
        ``SENTIMENT:`` label entirely. Each of those is rewritten here so a fallback
        run still produces per-ticker replies instead of the generic placeholder.
        """
        if not text or text.startswith("AI Research Error"):
            return text
        syms = sorted({t.replace('*', '') for t in tickers if t}, key=len, reverse=True)
        if syms:
            alt = "|".join(re.escape(s) for s in syms)
            # "$TICKER: ARM" / "TICKER: ARM" / "Ticker - ARM" / "**$TICKER: ARM**"  →  "$ARM:"
            text = re.sub(rf"^[ \t*#]*\$?TICKER[ \t]*[:\-—]?[ \t]*\$?({alt})\b[ \t*:]*$",
                          r"$\1:", text, flags=re.MULTILINE | re.IGNORECASE)
            # bare "ARM:" / "ARM" / "**$ARM**" header line (case-sensitive: ON must not match prose)
            text = re.sub(rf"^[ \t*#]*\$?({alt})[ \t*:]*$", r"$\1:", text, flags=re.MULTILINE)
        # Template brackets copied literally: "🤖: [Overview: text]" / "📊 Reverse DCF: [text]" → drop the
        # brackets and the placeholder label. Content may wrap lines but never crosses a blank line,
        # a ticker header or another section label (so an unclosed bracket can't swallow the next section).
        text = re.sub(
            r"^(🤖:|📊 Reverse DCF:|🧪 Stomach Test:)[ \t]*\[(?:Overview:[ \t]*)?"
            r"((?:[^\n]|\n(?![\n$🤖📊🧪]))*?)\][ \t]*$",
            r"\1 \2", text, flags=re.MULTILINE,
        )
        if not re.search(r"SENTIMENT:", text):
            # Label the first prose line before the first ticker block as the sentiment.
            # Only when ticker blocks exist — a reply with none is garbage (e.g. a safety
            # classifier answering "User Safety: safe") and must not become the headline.
            first_hdr = re.search(r"^\$[A-Z]", text, re.MULTILINE)
            if first_hdr:
                for line in text[:first_hdr.start()].splitlines():
                    s = line.strip()
                    if s and not re.match(r"^(PORTFOLIO|SECTION|INDEX|🐂|🐻)", s):
                        text = text.replace(line, f"SENTIMENT: {s}", 1)
                        break
        return text

    @staticmethod
    def _covered_tickers(text, tickers):
        """Tickers that have a ``$TICKER`` block containing the 🤖 overview in (normalized) ``text``."""
        covered = []
        for s in (t.replace('*', '') for t in tickers if t):
            m = re.search(rf"^\${re.escape(s)}\b:?[ \t]*\n?(.*?)(?=\n\$[A-Z]|\Z)", text, re.DOTALL | re.MULTILINE)
            if m and "🤖" in m.group(1):
                covered.append(s)
        return covered

    @staticmethod
    def narrative_coverage(text, tickers):
        """Number of tickers with a usable block — the score ``_call_ai`` ranks rejected replies by.

        Zero for a reply with no ticker blocks at all (safety-classifier verdicts, empty
        text), so such a reply is never chosen as the "most complete" fallback.
        """
        if not text or text.startswith("AI Research Error"):
            return 0
        return len(LynchPinResearcher._covered_tickers(text, tickers))

    @staticmethod
    def narrative_gaps(text, tickers, min_ticker_ratio=1.0):
        """Returns ``None`` if ``text`` is a usable batch narrative, else a short reason.

        A usable reply has a ``SENTIMENT:`` line and, for at least ``min_ticker_ratio`` of
        the tickers, a ``$TICKER`` block that contains the 🤖 overview. Anything else —
        a safety-classifier verdict, a truncated reply, a model that skipped half the
        names — is rejected so ``_call_ai`` can spend another attempt instead of letting
        ``main.py`` post placeholders. Expects normalized text.
        """
        if not text or text.startswith("AI Research Error"):
            return "empty reply"
        syms = [t.replace('*', '') for t in tickers if t]
        covered_set = set(LynchPinResearcher._covered_tickers(text, syms))
        missing = [s for s in syms if s not in covered_set]
        reasons = []
        if not re.search(r"^SENTIMENT:[ \t]*\S", text, re.MULTILINE):
            reasons.append("no SENTIMENT line")
        covered = len(syms) - len(missing)
        if syms and covered < math.ceil(min_ticker_ratio * len(syms)):
            reasons.append(f"{covered}/{len(syms)} ticker blocks (missing: {', '.join(missing)})")
        return "; ".join(reasons) or None

    def get_batch_narrative(self, tickers_data, grader_data=None, idx_name="SPY", bs_data=None, tech_data=None,
                            edge_data=None, portfolio_summary=None, ticker_briefs=None):
        """Single API call: returns sentiment + all per-ticker narratives.

        Replies that fail ``narrative_gaps`` after normalization are treated as failed
        attempts by ``_call_ai`` and retried.
        """
        prompt = self.build_prompt(tickers_data, grader_data, idx_name, bs_data, tech_data, edge_data,
                                   portfolio_summary=portfolio_summary, ticker_briefs=ticker_briefs)
        tickers = [d['Ticker'] for d in tickers_data]
        norm = lambda t: self.normalize_narrative(t, tickers)
        raw = self._call_ai(prompt,
                            check=lambda t: self.narrative_gaps(norm(t), tickers),
                            score=lambda t: self.narrative_coverage(norm(t), tickers))
        return self.normalize_narrative(raw, tickers)

    def get_fintwit_trending(self):
        """Fetches top 100 most discussed stocks on FinTwit this week via Gemini."""
        prompt = (
            'Print EXACTLY a single column (no line numbers, no repetitive tickers) of 100 of the '
            'most frequently discussed, trending, and highly active stocks of companies commonly '
            'discussed on "FinTwit" (Financial X.com) THIS WEEK (no ETF / index funds or other assets)'
        )
        raw = self._call_ai(prompt)
        if not raw or "Error" in raw:
            return []
        # Parse tickers: handle comma/space/tab separated or one-per-line, strip numbering
        tokens = re.split(r'[,\s]+', raw.strip())
        seen = set()
        tickers = []
        for t in tokens:
            t = re.sub(r'^\d+[.)\-:]?', '', t).strip().upper()
            if t.isalpha() and 1 <= len(t) <= 5 and t not in seen:
                seen.add(t)
                tickers.append(t)
        return tickers[:100]
