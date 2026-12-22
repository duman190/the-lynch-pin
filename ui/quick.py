"""Quick Overview: the AI overview's three sections built from the quant data by fixed rules.

Shown instead of the AI overview when the portal runs with ``--no-ai``. Nothing here reasons: every
sentence is a number from the analysis (Yahoo's profile, the engine's stats, grades and technicals)
or a threshold check, so the same data always gives the same text.

* Overview: who the company is (name, sector, HQ, size, Yahoo's business summary, margins, dividend,
  analyst consensus) and a one-line valuation snapshot.
* Reverse DCF: the base ROI's arithmetic, the same "Base ROI math" the AI prompt and the daily scan's
  research prompt cite (engine._scenario_pegs + _growth_decay + _avg_eps_growth): X% base ROI requires
  EPS to compound at Y%/yr for 5 years (from 20% growth, the average of a path fading to the terminal
  growth) and the forward PE to move from Z to the implied terminal PE.
* Stomach test: rule-based red flags (``RULES``), most serious first.
"""
import re

# Thresholds for the stomach-test flags. "high" = a reason the stock can lag for years; "watch" = worth
# knowing before buying.
RULES = {
    "ttm_pe": 50.0,        # trailing PE above this: priced for perfection
    "fwd_pe": 40.0,        # forward PE above this
    "growth": 40.0,        # 5Y EPS growth assumption above this (%/yr): hard to sustain for 5 years
    "trend_gap": 8.0,      # forecast this many points off the trailing EPS trend, and...
    "trend_slow": 0.6,     # ...at most this × the trend: a sharp slowdown, a possible thesis break
    "trend_fast": 1.5,     # ...at least this × the trend (or the trend falling): a re-acceleration, a stretch
    "peg": 2.5,            # the engine's own expensive-for-its-growth flag
    "dev_sd": 1.0,         # PEG this many SDs above its 5Y mean: mean reversion works against it
    "base_roi": 9.0,       # base ROI below this (%/yr): the engine's risk flag, ~a market return
    "beta": 1.5,           # swings more than the market
    "short_float": 0.10,   # short interest above 10% of the float
    "payout": 1.0,         # dividend payout above 100% of earnings
    "small_cap": 2e9,      # market cap below $2B
    "rsi": 70.0,           # overbought
    "edge": 60.0,          # 6M bear-signal accuracy above this
    "int_cov": 3.0,        # interest coverage below this
    "nd_ebitda": 3.0,      # net debt / EBITDA above this
    "credit_min": "A",     # synthetic credit rating below this: balance-sheet risk (junk: high)
    "income_min": "A",     # income grade below this: income statement subpar (C/D: high)
}
# Best first: engine/balance_sheet_grader.py (Damodaran synthetic ratings), engine/income_statement_grader.py
CREDIT_SCALE = ("AAA", "AA+", "AA", "AA-", "A+", "A", "A-", "BBB+", "BBB", "BBB-", "BB+", "BB", "BB-", "B+", "B", "B-",
                "CCC+", "CCC", "CCC-", "CC", "C", "D")
INCOME_SCALE = ("A++", "A+", "A", "B+", "B", "B-", "C", "D")
_JUNK = CREDIT_SCALE[CREDIT_SCALE.index("BB+"):]
_WEAK_GRADES = ("C", "D")


def _below(grade, floor, scale):
    """True when ``grade`` ranks below ``floor`` on ``scale`` (unknown grades, e.g. NR, are never flagged)."""
    return grade in scale and scale.index(grade) > scale.index(floor)


def _num(v):
    return v if isinstance(v, (int, float)) and v == v else None


def _money(v, currency="USD"):
    v = _num(v)
    if v is None:
        return None
    sign = "$" if currency in (None, "USD") else ""
    neg, v = ("-" if v < 0 else ""), abs(v)
    for div, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if v >= div:
            return f"{neg}{sign}{v / div:.1f}{unit}" + ("" if sign else f" {currency}")
    return f"{neg}{sign}{v:,.0f}" + ("" if sign else f" {currency}")


def _first_sentences(text, n=2, limit=420):
    """First ``n`` sentences of Yahoo's business summary (it can run to 2,000 characters)."""
    if not text:
        return None
    parts = re.split(r"(?<=[a-z0-9\)])\.\s+(?=[A-Z])", text.strip())
    out = ". ".join(parts[:n]).strip()
    if not out.endswith("."):
        out += "."
    return out if len(out) <= limit else out[:limit].rsplit(" ", 1)[0] + "…"


def _items(d):
    inc = d.get("income") or {}
    return {i["label"]: i for i in inc.get("items") or []}


def _overview(d):
    p = d.get("profile") or {}
    sym, name = d.get("ticker"), d.get("name") or d.get("ticker")
    where = ", ".join(x for x in (p.get("city"), p.get("state"), p.get("country")) if x)
    what = " · ".join(x for x in (d.get("sector"), d.get("industry")) if x)
    first = f"{name} ({sym})"
    if what:
        first += f" — {what}"
    facts = []
    if where:
        facts.append(f"headquartered in {where}")
    if _num(p.get("employees")):
        facts.append(f"~{p['employees']:,} employees")
    mc = _money(d.get("market_cap"), d.get("currency"))
    if mc:
        facts.append(f"{mc} market cap")
    out = [first + (f": {', '.join(facts)}." if facts else ".")]
    summary = _first_sentences(p.get("summary"))
    if summary:
        out.append(summary)
    money_bits = []
    if _num(p.get("operating_margin")) is not None:
        money_bits.append(f"operating margin {p['operating_margin'] * 100:.1f}%")
    if _num(p.get("profit_margin")) is not None:
        money_bits.append(f"net margin {p['profit_margin'] * 100:.1f}%")
    if _num(p.get("dividend_yield")):
        div = f"dividend yield {p['dividend_yield']:.2f}%"
        if _num(p.get("payout_ratio")):
            div += f" (payout {p['payout_ratio'] * 100:.0f}% of earnings)"
        money_bits.append(div)
    if money_bits:
        out.append(money_bits[0][0].upper() + "; ".join(money_bits)[1:] + ".")
    rec, target, n = p.get("recommendation"), _num(p.get("target_mean")), _num(p.get("analysts"))
    price = _num(d.get("price"))
    if rec and n:
        line = f"Analysts ({int(n)}): {rec.replace('_', ' ')}"
        if target and price:
            line += f", mean target {target:,.2f} ({(target / price - 1) * 100:+.0f}% vs today)"
        out.append(line + ".")
    st = d.get("stats") or {}
    snap = []
    if _num(st.get("PEG")) is not None and _num(st.get("Mean")) is not None:
        peg = f"PEG {st['PEG']:.2f} vs a 5Y mean of {st['Mean']:.2f}"
        if st.get("history") == "ok" and _num(st.get("Dev_SD")) is not None:
            peg += f" ({st['Dev_SD']:+.2f} SD)"
        snap.append(peg)
    if (d.get("income") or {}).get("grade"):
        snap.append(f"income grade {d['income']['grade']}")
    if (d.get("credit") or {}).get("rating"):
        snap.append(f"credit {d['credit']['rating']}")
    if (d.get("technicals") or {}).get("signal"):
        snap.append(f"technicals {d['technicals']['signal']}")
    if snap:
        out.append("Snapshot: " + ", ".join(snap) + ".")
    return " ".join(out)


def implied_terminal_pe(st):
    """(growth %, terminal forward PE) behind the base ROI — the engine's scenario math, or None."""
    from engine.lynch_pin_core import _growth_decay, _scenario_pegs  # noqa: F401 (_growth_decay below)
    g, peg, mean, dev = (_num(st.get(k)) for k in ("growth_pct", "PEG", "Mean", "Dev_SD"))
    if not g or g <= 0 or peg is None or mean is None:
        return None
    std = abs(peg - mean) / abs(dev) if dev else 0.0
    _, base_peg, _ = _scenario_pegs(g, mean, peg, std)
    return g, base_peg * g ** _growth_decay(g)


def trend_vs_forecast(growth, trend):
    """The 5Y EPS growth forecast against the trailing EPS trend (both %/yr): "turnaround" (EPS has been
    falling), "re-acceleration", "faster", "in line", "slower" (the base effect: a bigger base grows slower) or
    "sharp slowdown"; None without both. The trend (slope ÷ mean |EPS|, engine) understates fast compounding,
    so a forecast at or below it is one the company has already delivered."""
    if growth is None or trend is None:
        return None
    r, gap = RULES, growth - trend
    if gap >= r["trend_gap"] and (trend <= 0 or growth >= r["trend_fast"] * trend):
        return "turnaround" if trend < 0 else "re-acceleration"
    if -gap >= r["trend_gap"] and growth <= r["trend_slow"] * trend:
        return "sharp slowdown"
    return "in line" if abs(gap) < 2 else "faster" if gap > 0 else "slower"


# "...so the 46.7%/yr forecast is <read>" (the Quick Overview), "...: the 46.7%/yr growth forecast is <read>" (AI)
TREND_READS = {"turnaround": "a turnaround, as EPS has been falling", "re-acceleration": "a re-acceleration well "
               "past it", "faster": "a bit faster than it", "in line": "in line with it", "slower": "below it, as "
               "expected from a bigger base", "sharp slowdown": "a sharp slowdown, a possible thesis break"}
VERDICT_WORDS = {"realistic": "realistic", "achievable": "achievable", "stretch": "a stretch"}


def _trend_years(years):
    return f"the last {years} years" if years and years > 1 else "the last year"


def _reverse_dcf(d):
    """(the reverse-DCF text, its verdict, the verdict's reason), or Nones."""
    st = d.get("stats") or {}
    base, fwd = _num(st.get("Base")), _num(st.get("FwdPE"))
    cyc = st.get("cycle")
    if base is not None and fwd and isinstance(cyc, dict) and (cyc.get("w_cyc") or 0) >= 0.25 and cyc.get("base_sc"):
        from engine.cyclical_roi import describe_cyclical_base_math
        div = _num(st.get("div_yield")) or 0.0
        bs = cyc["base_sc"]
        out = [describe_cyclical_base_math(base, fwd, div, cyc, bs)]
        change = (bs["pe"] / fwd - 1) * 100
        bear = _num(st.get("Bear"))
        is_cyc = cyc.get("regime") == "cyclical"
        has_buybacks = (bs.get("shares") or 0) <= -0.5
        if bear is not None and bear < -5.0:
            verdict = "stretch"
            why = ("cyclical downside in a glut (negative bear case) — size for drawdowns" if is_cyc
                   else "meaningful downside if elevated margins compress (negative bear case)")
        elif change > 60 and bs["eps_growth"] < -5:
            verdict = "achievable"
            why = ("depends on multiple expanding as peak earnings normalize" if is_cyc
                   else "depends on multiple holding as elevated margins normalize")
        elif base >= RULES["base_roi"]:
            verdict = "achievable"
            why = ("normalized margins and FCF buybacks carry the return" if has_buybacks
                   else "normalized margins carry the return")
        else:
            verdict = "stretch"
            why = ("mid-cycle normalization leaves limited upside from today's price" if is_cyc
                   else "partial margin normalization leaves limited upside from today's price")
        out.append(f"Assumptions: {VERDICT_WORDS[verdict]} — {why}.")
        if base < RULES["base_roi"]:
            out.append(f"Even if they hold, the base return trails the ~{RULES['base_roi']:.0f}%/yr hurdle.")
        return " ".join(out), verdict, why
    math = implied_terminal_pe(st) if base is not None and fwd else None
    if math is None:
        return None, None, None
    from engine.lynch_pin_core import _avg_eps_growth, _growth_decay
    g5, term = math
    g = _avg_eps_growth(g5)  # from 20% growth the engine fades EPS growth to the terminal growth
    change = (term / fwd - 1) * 100
    per_year = ((term / fwd) ** 0.2 - 1) * 100  # the multiple's contribution, %/yr over the 5 years
    fade = (f" (growth fading from {g5:.1f}% to {g5 ** _growth_decay(g5):.1f}%)"
            if _growth_decay(g5) < 1 else "")
    div = _num(st.get("div_yield")) or 0.0  # included in the base ROI: total return = price + dividends
    lead = (f"{base:.1f}% base ROI = {div:.1f}% dividend yield + {base - div:.1f}%/yr from the share price, which "
            if div >= 0.05 else f"{base:.1f}% base ROI ")
    out = [f"{lead}requires EPS to compound at {g:.1f}%/yr for the next 5 years{fade} and the "
           f"stock to re-rate from a forward PE of {fwd:.1f}x today to a terminal forward PE of {term:.1f}x."]
    if change > 5:
        out.append(f"That is {change:.0f}% multiple expansion ({per_year:+.1f}%/yr) on top of the earnings growth: "
                   f"the market has to pay more for each dollar of earnings in 5 years than it does today.")
    elif change < -5:
        out.append(f"The multiple compresses {-change:.0f}% ({per_year:+.1f}%/yr), so earnings growth has to outrun "
                   f"the de-rating: roughly {g:+.1f}%/yr from EPS and {per_year:+.1f}%/yr from the multiple.")
    else:
        out.append("The multiple roughly holds, so the return is the earnings growth itself.")
    items = _items(d)
    rev, eps = (_num((items.get(k) or {}).get("growth")) for k in ("Revenue", "EPS"))
    if rev is not None or eps is not None:
        bits = [f"{lab} {v * 100:+.0f}%" for lab, v in (("revenue", rev), ("EPS", eps)) if v is not None]
        out.append(f"Latest quarter vs a year ago: {' and '.join(bits)}.")
    trend = _num(st.get("trend_pct"))
    view = trend_vs_forecast(g5, trend)
    if view:
        out.append(f"EPS trended {trend:+.1f}%/yr over {_trend_years(st.get('trend_years'))}, so the {g5:.1f}%/yr "
                   f"forecast is {TREND_READS[view]}.")
    backed = view in ("in line", "slower", "sharp slowdown")  # high growth the company has already delivered
    if view in ("turnaround", "re-acceleration"):
        verdict, why = "stretch", ("EPS has been falling, so it has to turn around" if view == "turnaround"
                                   else "growth has to re-accelerate well past its EPS trend")
    elif change > 30 or (g > 30 and not backed):
        rerate, grow = change > 30, g > 30 and not backed
        verdict, why = "stretch", ("sustained high growth and a much richer multiple" if rerate and grow else
                                   "the stock has to re-rate to a much richer multiple" if rerate else
                                   "sustained high growth" + (" its EPS trend has not shown" if view else ""))
    elif g <= 15 and change <= 5:
        verdict, why = "realistic", "moderate growth without needing a richer multiple"
    else:
        verdict, why = "achievable", ("the growth has to hold up, but its EPS trend already delivers it" if g > 30
                                      else "the growth has to hold up, but nothing heroic")
    out.append(f"Assumptions: {VERDICT_WORDS[verdict]} — {why}.")
    if base < RULES["base_roi"]:
        out.append(f"Even if they hold, the base return trails the ~{RULES['base_roi']:.0f}%/yr hurdle.")
    return " ".join(out), verdict, why


def _flags(d):
    r = RULES
    st, p = d.get("stats") or {}, d.get("profile") or {}
    flags = []

    def add(level, text):
        flags.append({"level": level, "text": text})

    pe, fwd, g = _num(st.get("PE")), _num(st.get("FwdPE")), _num(st.get("growth_pct"))
    peg, dev, base, bear = (_num(st.get(k)) for k in ("PEG", "Dev_SD", "Base", "Bear"))
    if st:
        if not pe or pe <= 0:
            add("high", "No trailing earnings: the last 12 months were loss-making, so the valuation rests on forecasts.")
        elif pe > r["ttm_pe"]:
            add("high", f"Trailing PE {pe:.1f}x (above {r['ttm_pe']:.0f}x): priced for perfection; a miss hurts.")
        if fwd and fwd > r["fwd_pe"]:
            add("high", f"Forward PE {fwd:.1f}x (above {r['fwd_pe']:.0f}x): even next year's earnings look expensive.")
        if g and g > r["growth"]:
            add("high", f"Growth assumption {g:.1f}%/yr for 5 years (above {r['growth']:.0f}%): few companies sustain "
                        f"it; the ROI collapses if growth halves.")
        trend = _num(st.get("trend_pct"))
        if trend_vs_forecast(g, trend) == "sharp slowdown":
            add("high", f"Growth forecast {g:.1f}%/yr is a sharp slowdown from its {trend:+.1f}%/yr EPS trend over "
                        f"{_trend_years(st.get('trend_years'))}: a possible thesis break.")
        if peg and peg >= r["peg"]:
            add("high", f"PEG {peg:.2f} (≥ {r['peg']}): expensive even after paying for the growth.")
        if st.get("history") != "ok":
            add("watch", "5Y PEG history unavailable: the SD and mean-reversion maths are placeholders today.")
        elif dev is not None and dev > r["dev_sd"]:
            add("high", f"PEG {dev:+.2f} SD above its own 5Y mean: mean reversion works against the multiple.")
        if base is not None and base < r["base_roi"]:
            add("high", f"Base ROI {base:.1f}%/yr is below the ~{r['base_roi']:.0f}% hurdle: an index fund may do as well.")
        if bear is not None and bear < 0:
            add("high", f"Bear case loses money: {bear:.1f}%/yr over 5 years.")
        cyc = st.get("cycle")
        if isinstance(cyc, dict) and (cyc.get("w_cyc") or 0) >= 0.40:
            from engine.cyclical_roi import normal_margin_label
            m10, mntm = (cyc.get("m_10y") or 0) * 100, (cyc.get("m_ntm") or 0) * 100
            if cyc.get("regime") == "cyclical" and cyc.get("phase") == "peak":
                add("watch", f"Cycle peak (NTM margin {mntm:.0f}% vs {m10:.0f}% {normal_margin_label(cyc)}): "
                             f"ROIs are mid-cycle normalized; size for cyclical drawdowns.")
            elif cyc.get("regime") == "inflection" and mntm > m10 + 5.0:
                add("watch", f"Elevated margins ({mntm:.0f}% NTM vs {m10:.0f}% 10Y median): "
                             f"ROI blends partial normalization in case competition compresses margins.")
    inc, items = d.get("income") or {}, _items(d)
    rev = _num((items.get("Revenue") or {}).get("growth"))
    if rev is not None and rev < 0:
        add("high", f"Revenue is shrinking: {rev * 100:+.0f}% vs the same quarter last year.")
    if inc.get("grade") in _WEAK_GRADES:
        add("high", f"Income grade {inc['grade']}: the income statement is not converting growth into profit.")
    elif _below(inc.get("grade"), r["income_min"], INCOME_SCALE):
        add("watch", f"Income grade {inc['grade']} (below {r['income_min']}): the income statement is subpar; "
                     f"operating income and EPS are not outgrowing revenue cleanly.")
    reds = [i["label"] for i in items.values() if i.get("signal") == "bad" and i["label"] != "Revenue"]
    if reds:
        add("watch", f"Costs running ahead of revenue: {', '.join(reds)}.")
    cr = d.get("credit") or {}
    metrics = {m["label"]: _num(m.get("value")) for m in cr.get("metrics") or []}
    if cr.get("rating") in _JUNK:
        add("high", f"Credit rating {cr['rating']} (junk): debt can squeeze equity holders in a downturn.")
    elif _below(cr.get("rating"), r["credit_min"], CREDIT_SCALE):
        add("watch", f"Credit rating {cr['rating']} (below {r['credit_min']}): balance-sheet risk; debt service "
                     f"leaves less room in a downturn.")
    if metrics.get("IntCov") is not None and metrics["IntCov"] < r["int_cov"]:
        add("watch", f"Interest coverage {metrics['IntCov']:.1f}x (below {r['int_cov']:.0f}x).")
    if metrics.get("ND/EBITDA") is not None and metrics["ND/EBITDA"] > r["nd_ebitda"]:
        add("watch", f"Net debt {metrics['ND/EBITDA']:.1f}x EBITDA (above {r['nd_ebitda']:.0f}x).")
    if _num(p.get("free_cashflow")) is not None and p["free_cashflow"] < 0:
        cur = p.get("fcf_currency") or d.get("currency")
        add("high", f"Negative free cash flow ({_money(p['free_cashflow'], cur)}): growth is funded, "
                    f"not earned.")
    if _num(p.get("payout_ratio")) and p["payout_ratio"] > r["payout"]:
        add("watch", f"Dividend payout {p['payout_ratio'] * 100:.0f}% of earnings: the dividend is not covered.")
    t = d.get("technicals") or {}
    vs200 = _num(t.get("price_vs_sma200"))
    if vs200 is not None and vs200 < 0:
        add("watch", f"Price {vs200:+.1f}% vs its 200-day average (trend {t.get('trend') or '—'}): "
                     f"catching a falling knife.")
    elif t.get("trend") == "BEARISH":
        add("watch", "Trend BEARISH: catching a falling knife.")
    if _num(t.get("rsi")) and t["rsi"] >= r["rsi"]:
        add("watch", f"RSI {t['rsi']:.0f}: overbought in the short term.")
    e = d.get("edge") or {}
    if e.get("best_edge") == "BEAR" and _num(e.get("bear_acc")) and e["bear_acc"] >= r["edge"]:
        add("watch", f"6M edge favours bears: {e['bear_acc']:.0f}% of bearish signals were right.")
    if _num(p.get("beta")) and p["beta"] > r["beta"]:
        add("watch", f"Beta {p['beta']:.2f}: swings {p['beta']:.1f}× as much as the market.")
    if _num(p.get("short_float")) and p["short_float"] > r["short_float"]:
        add("watch", f"Short interest {p['short_float'] * 100:.1f}% of the float: many investors are betting against it.")
    mc = _num(d.get("market_cap"))
    if mc and mc < r["small_cap"]:
        add("watch", f"Small cap ({_money(mc, d.get('currency'))}): thinner coverage, wider swings.")
    target, price = _num(p.get("target_mean")), _num(d.get("price"))
    if target and price and target < price:
        add("watch", f"Analysts' mean target ({target:,.2f}) is below today's price ({price:,.2f}).")
    flags.sort(key=lambda f: f["level"] != "high")  # stable: rule order within each level
    return flags


def quick_overview(d):
    """The Quick Overview for an analysis result ``d`` (status done or nodata)."""
    dcf, verdict, why = _reverse_dcf(d)
    return {"overview": _overview(d), "reverse_dcf": dcf, "dcf_verdict": verdict, "dcf_why": why,
            "stomach_test": _flags(d), "rules": dict(RULES)}


def profile_from_info(info, fcf=None):
    """The company facts the Quick Overview uses, from the quote Yahoo already returned (no extra call).
    ``fcf``: free cash flow from the statements (engine.statements.trailing_fcf). The quote's own is not used."""
    keys = {"summary": "longBusinessSummary", "employees": "fullTimeEmployees", "city": "city", "state": "state",
            "country": "country", "website": "website", "beta": "beta",
            "dividend_yield": "dividendYield",  # already in percent (2.46 = 2.46%); the margins are fractions
            "payout_ratio": "payoutRatio", "short_float": "shortPercentOfFloat",
            "operating_margin": "operatingMargins", "profit_margin": "profitMargins",
            "recommendation": "recommendationKey", "target_mean": "targetMeanPrice",
            "analysts": "numberOfAnalystOpinions"}
    out = {}
    for k, src in keys.items():
        v = info.get(src)
        if isinstance(v, str):
            v = v.strip() or None
        elif not (isinstance(v, (int, float)) and v == v and not isinstance(v, bool)):
            v = None
        if v is not None:
            out[k] = v
    if _num(fcf) is not None:
        out["free_cashflow"] = _num(fcf)
        if info.get("financialCurrency"):  # not always the share price's: an ADR reports at home
            out["fcf_currency"] = info["financialCurrency"]
    return out


# ── Quick portfolio verdict ─────────────────────────────────────────────────
# The Portfolio Analyzer's stand-in for its AI verdict (no model free, or it failed): the verdict's three parts from
# the X-ray's weighted metrics, by the ticker rules above plus these.
PORTFOLIO_RULES = {
    "peg_cheap": 1.0,      # weighted PEG at or below this: cheap for its growth
    "peg_fair": 1.5,       # ...at or below this: fairly priced (above, up to RULES["peg"]: fully priced)
    "top_weight": 0.25,    # one position above this share of the portfolio: concentrated
    "min_positions": 5,    # fewer positions than this: concentrated
    "coverage": 0.8,       # less of the weight than this with GARP data: the numbers leave part of it out
}


def portfolio_overview(m, weights=None):
    """The Quick portfolio verdict → ``{"verdict", "bull", "bear"}`` (the AI verdict's parts, as parse_verdict gives
    them) from ``m``, engine/portfolio.py's weighted metrics, and ``weights`` (ticker → share of the portfolio)."""
    r, pr = RULES, PORTFOLIO_RULES
    peg, dev, g, trend = (_num(m.get(k)) for k in ("PEG", "Dev_SD", "Growth", "Trend"))
    bull_roi, base, bear_roi = (_num(m.get(k)) for k in ("Bull", "Base", "Bear"))
    grade, rating = m.get("IncomeGrade"), m.get("CreditRating")
    bull, bear = [], []

    if peg is None:
        verdict = "Not enough valuation data to price this portfolio"
    elif peg <= pr["peg_cheap"]:
        verdict = f"Cheap for its growth: a weighted PEG of {peg:.2f}"
    elif peg <= pr["peg_fair"]:
        verdict = f"Fairly priced for its growth: a weighted PEG of {peg:.2f}"
    elif peg < r["peg"]:
        verdict = f"Fully priced: a weighted PEG of {peg:.2f}"
    else:
        verdict = f"Expensive for its growth: a weighted PEG of {peg:.2f}"
    if peg is not None and g is not None:
        verdict += f" on {g:.1f}%/yr expected EPS growth"
    if base is not None:
        verdict += f", with a base case of {base:.1f}%/yr over 5 years"
        if bull_roi is not None and bear_roi is not None:
            verdict += f" (bull {bull_roi:.1f}%, bear {bear_roi:.1f}%)"
    verdict += "."

    if base is not None:
        if base >= r["base_roi"]:
            bull.append(f"The base case, {base:.1f}%/yr, clears the ~{r['base_roi']:.0f}% hurdle of an index fund.")
        else:
            bear.append(f"The base case, {base:.1f}%/yr, is below the ~{r['base_roi']:.0f}% hurdle: an index fund may "
                        f"do as well.")
    if bear_roi is not None:
        if bear_roi >= 0:
            bull.append(f"Even the bear case makes money: {bear_roi:.1f}%/yr.")
        else:
            bear.append(f"The bear case loses money: {bear_roi:.1f}%/yr over 5 years.")
    if peg is not None:
        if peg <= pr["peg_fair"]:
            bull.append(f"A weighted PEG of {peg:.2f} pays a fair price for the growth.")
        elif peg >= r["peg"]:
            bear.append(f"A weighted PEG of {peg:.2f} (≥ {r['peg']}) is expensive even after paying for the growth.")
    if dev is not None:
        if dev < 0:
            bull.append(f"PEGs sit {-dev:.2f} SD below the positions' own 5Y means: mean reversion works for the "
                        f"multiples.")
        elif dev > r["dev_sd"]:
            bear.append(f"PEGs sit {dev:.2f} SD above the positions' own 5Y means: mean reversion works against "
                        f"the multiples.")
    if g is not None and g > r["growth"]:
        bear.append(f"Expected growth of {g:.1f}%/yr for 5 years (above {r['growth']:.0f}%) is hard to sustain.")
    read = trend_vs_forecast(g, trend)
    if read in ("in line", "slower", "sharp slowdown", "re-acceleration", "turnaround"):
        (bull if read in ("in line", "slower") else bear).append(
            f"The weighted EPS trend is {trend:+.1f}%/yr, so the {g:.1f}%/yr growth forecast is {TREND_READS[read]}.")
    if grade in INCOME_SCALE:
        if grade in _WEAK_GRADES:
            bear.append(f"Weighted income grade {grade}: the holdings are not converting growth into profit.")
        elif _below(grade, r["income_min"], INCOME_SCALE):
            bear.append(f"Weighted income grade {grade} (below {r['income_min']}): the income statements are subpar.")
        else:
            bull.append(f"Weighted income grade {grade}: the income statements turn growth into profit.")
    if rating in CREDIT_SCALE:
        if rating in _JUNK:
            bear.append(f"Weighted credit rating {rating} (junk): debt can squeeze the equity in a downturn.")
        elif _below(rating, r["credit_min"], CREDIT_SCALE):
            bear.append(f"Weighted credit rating {rating} (below {r['credit_min']}): balance-sheet risk.")
        else:
            bull.append(f"Weighted credit rating {rating}: strong balance sheets.")
    w = {t: _num(v) for t, v in (weights or {}).items() if _num(v)}
    if w:
        top = max(w, key=w.get)
        if w[top] > pr["top_weight"]:
            bear.append(f"Concentrated: {top} is {w[top] * 100:.0f}% of the portfolio, so its results drive the whole.")
        elif len(w) < pr["min_positions"]:
            bear.append(f"Only {len(w)} positions: one miss moves the whole portfolio.")
    cov = _num(m.get("Coverage"))
    if cov is not None and cov < pr["coverage"]:
        bear.append(f"Only {cov * 100:.0f}% of the portfolio's weight has GARP data: these numbers leave the rest out.")
    return {"verdict": verdict,
            "bull": " ".join(bull) or "Nothing stands out on the upside by these rules.",
            "bear": " ".join(bear) or "Nothing stands out on the downside by these rules."}
