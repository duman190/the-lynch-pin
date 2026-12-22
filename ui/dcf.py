"""DCF model ("DCF model" under View chart): the engine's bear / base / bull 5-year cases as editable assumptions
next to five years of reported history, and the projection the page recomputes on every edit (ui/static/dcf.js).

``build(engine, data)`` runs in the grades stage (ui/analysis.py) and returns ``data["dcf"]``: the anchors, the
history, the historical column and the three prefilled scenarios. Nothing here runs per edit: the projection is a few
hundred floating-point operations, so the page computes it itself (``project`` below is its twin, for the prefill
check and the tests).

The model, one scenario (t = 1 is the next twelve months, NTM; t = 6 is the NTM at the end of year 5):

    EPS_t      = EPS_ntm × (1 + g_eps)^(t−1)          EPS_ntm: the engine's NTM consensus EPS, its projection base
    Revenue_t  = Rev_ntm × (1 + g_rev)^(t−1)          Rev_ntm: the NTM consensus revenue (the EPS's blend of years)
    NI_t       = NI_ntm × (EPS_t / EPS_ntm) × (1 + s)^(t−1)      s: the share count's change a year
    net margin at exit = m_ntm × ((1 + g_eps)(1 + s) / (1 + g_rev))^5      the link between the first rows: editing
        revenue growth or the share count holds the margin (EPS follows), editing the margin moves EPS growth
    FCF_t      = Revenue_t × FCF margin, moving in a straight line from today's (TTM) to the exit's
    exit price = exit P/E × EPS_6  (and exit P/FCF × FCF per share_6), at the end of year 5
    return/yr  = (exit price / price)^(1/5) − 1 + dividend yield
    buy below  = exit price / (1 + desired return − dividend yield)^5

With EPS growth at the engine's average rate (``_avg_eps_growth``: its faded 5-year path as one constant rate) and
the exit P/E at the engine's terminal forward PE (scenario PEG × decayed growth), the return is the engine's ROI
exactly. The engine's bear and bull cases change only the exit PEG, so they have no growth of their own: here the
same return is split into the EPS growth and exit P/E that would deliver it at the base case's PEG (a stock growing
slower earns a proportionally lower multiple), and revenue growth follows at the base case's margin and share count.

Per-share figures are in the quote's currency (the engine's EPS, the price); totals (revenue, net income, cash flow)
in the statements' — the model links them by ratios only, so an ADR or a foreign filer needs no exchange rate. The
reported EPS history is dropped when the two currencies differ.
"""
import datetime as _dt
import math
import time

from ui.quick import RULES

YEARS = 5
DESIRED = RULES["base_roi"]   # %/yr: the ~9% hurdle (an index fund's return) the Quick overview judges the base case by
MAX_FY = 5                    # fiscal years of history (Yahoo lists 4; the SEC's 10-Ks fill the fifth)
SHARES_CLAMP = 6.0            # the prefilled share-count change, %/yr, at most this either way
CONVERSION = (0.25, 3.0)      # FCF / net income the FCF margin is prefilled with, clamped
MATCH_DAYS = 20               # a Yahoo and an SEC fiscal year are the same year within this many days
SCENARIOS = ("bear", "base", "bull")
FIELDS = ("rev_growth", "eps_growth", "net_margin", "fcf_margin", "shares", "pe", "pfcf", "desired")

_REV = ("Total Revenue", "Operating Revenue")
_NI = ("Net Income Common Stockholders", "Net Income")
_SEC_NI = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss")
_SEC_OCF = ("NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
_SEC_CAPEX = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets")


def _fin(v):
    """A finite float, or None."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clamp(v, lo, hi):
    return min(max(v, lo), hi)


# ── statements ──────────────────────────────────────────────────────────────────────────────────────────────────
def _frame(ticker, attr):
    """A yfinance statement (the Ticker keeps the ones the engine and graders already read), or None."""
    try:
        return getattr(ticker, attr)
    except Exception:
        return None


def _rows(df, *names):
    """{period end: value} of the first row of ``names`` the statement has (NaNs dropped)."""
    import pandas as pd
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}
    for name in names:
        if name not in df.index:
            continue
        s = df.loc[name]
        if isinstance(s, pd.DataFrame):
            s = s.iloc[0]
        out = {pd.Timestamp(d).normalize(): f for d, v in s.items() if (f := _fin(v)) is not None}
        if out:
            return out
    return {}


def _near(series, when, days=MATCH_DAYS):
    """The value of ``series`` (a {date: value}) at the date within ``days`` of ``when``, or None."""
    best = min(series, key=lambda d: abs((d - when).days), default=None)
    return series[best] if best is not None and abs((best - when).days) <= days else None


def _sec_annual(gaap, tags, units=("USD",), positive_only=False):
    """{fiscal year end: value} from the 10-K facts of ``tags`` (first tag wins per year: companies switch revenue
    tags over the years), the latest filing per year (a 10-K restates the years it shows)."""
    import pandas as pd
    out = {}
    for tag in tags:
        unit = (gaap.get(tag) or {}).get("units") or {}
        entries = next((unit[u] for u in units if u in unit), [])
        seen = {}
        for e in entries:
            if e.get("form") not in ("10-K", "10-K/A") or not e.get("start") or not e.get("end") or not e.get("filed"):
                continue
            end, start = pd.Timestamp(e["end"]), pd.Timestamp(e["start"])
            if 340 <= (end - start).days <= 385 and (end not in seen or e["filed"] > seen[end][1]):
                if (v := _fin(e.get("val"))) is not None and (not positive_only or v > 0):
                    seen[end] = (v, e["filed"])
        for end, (v, _) in seen.items():
            if _near(out, end) is None:
                out[end] = v
    return out


def _ttm(q):
    """(end, sum of the last 4 quarters) of a quarterly {date: value}, when they are 4 consecutive quarters."""
    last4 = sorted(q.items())[-4:]
    if len(last4) == 4 and (last4[-1][0] - last4[0][0]).days <= 300:
        return last4[-1][0], sum(v for _, v in last4)
    return None


def _history(engine, info, same_currency):
    """Reported fiscal years (oldest first, at most ``MAX_FY``) and the TTM, each
    {label, end, revenue, net_income, eps, shares, ocf, fcf} (values may be None)."""
    t = engine.ticker
    inc, cf = _frame(t, "income_stmt"), _frame(t, "cashflow")
    qinc, qcf = _frame(t, "quarterly_income_stmt"), _frame(t, "quarterly_cashflow")
    rev, ni = _rows(inc, *_REV), _rows(inc, *_NI)
    eps, sh = _rows(inc, "Diluted EPS"), _rows(inc, "Diluted Average Shares")
    ocf, fcf, capex = _rows(cf, "Operating Cash Flow"), _rows(cf, "Free Cash Flow"), _rows(cf, "Capital Expenditure")

    # The SEC's 10-K facts (the download the PEG history made; US filers) fill the years Yahoo lacks, when the two
    # agree on the revenue of every year both have, and give the EPS when Yahoo's statements carry none
    gaap = (((getattr(engine, "_companyfacts_cache", None) or {}).get("facts") or {}).get("us-gaap")) or {}
    if gaap:
        from engine.lynch_pin_core import _SEC_REV_TAGS
        sec_rev = _sec_annual(gaap, _SEC_REV_TAGS, positive_only=True)
        both = [(y, s) for s, y in ((sec_rev[d], _near(rev, d)) for d in sec_rev) if y is not None]
        if both and all(abs(s - y) <= 0.03 * abs(y) for y, s in both):
            sec = {"ni": _sec_annual(gaap, _SEC_NI), "ocf": _sec_annual(gaap, _SEC_OCF),
                   "capex": _sec_annual(gaap, _SEC_CAPEX)}
            for d, v in sec_rev.items():
                if _near(rev, d) is None:
                    rev[d] = v
                    for key, src, sign in (("ni", ni, 1), ("ocf", ocf, 1), ("capex", capex, -1)):
                        if (x := _near(sec[key], d)) is not None and _near(src, d) is None:
                            src[d] = sign * x
        try:
            sec_eps = engine._sec_annual_eps()  # split-adjusted
        except Exception:
            sec_eps = {}
        for d, v in sec_eps.items():
            if _near(eps, d) is None and (f := _fin(v)) is not None:
                eps[d] = f

    def point(label, end, r, n, e, s, o, f):
        if s is None and n is not None and e:  # diluted shares implied by the EPS (Yahoo often lists none)
            s = n / e if n / e > 0 else None
        if not same_currency:
            e = s = None
        return {"label": label, "end": end.date().isoformat(), "revenue": r, "net_income": n, "eps": e,
                "shares": s, "ocf": o, "fcf": f}

    points = []
    for end in sorted(rev)[-MAX_FY:]:
        o, f, c = _near(ocf, end), _near(fcf, end), _near(capex, end)
        if f is None and o is not None and c is not None:
            f = o + c  # capex is negative in Yahoo's cash flow statement
        points.append(point(f"FY{end.year}", end, rev[end], _near(ni, end), _near(eps, end), _near(sh, end), o, f))

    q = {k: _ttm(_rows(df, *names)) for k, df, names in (
        ("rev", qinc, _REV), ("ni", qinc, _NI), ("eps", qinc, ("Diluted EPS",)),
        ("ocf", qcf, ("Operating Cash Flow",)), ("fcf", qcf, ("Free Cash Flow",)), ("capex", qcf, ("Capital Expenditure",)))}
    if q["rev"] and (not points or (q["rev"][0] - _dt.datetime.fromisoformat(points[-1]["end"])).days > 45):
        end = q["rev"][0]
        val = {k: (v[1] if v and abs((v[0] - end).days) <= MATCH_DAYS else None) for k, v in q.items()}
        if val["fcf"] is None and val["ocf"] is not None and val["capex"] is not None:
            val["fcf"] = val["ocf"] + val["capex"]
        if val["fcf"] is None:
            from engine.statements import trailing_fcf
            fin_currency = info.get("financialCurrency") or info.get("currency")
            val["fcf"] = trailing_fcf(t, newest=False, currency=fin_currency, as_of=end)
        # Per share: the quarters' own figures, else today's share count. Not Yahoo's trailingEps: it can be a
        # quarter newer than the quarterly statements (NVDA, Nov 2026: 9.56 against the statements' 7.9)
        qsh = _rows(qinc, "Diluted Average Shares")
        s = qsh[max(qsh)] if qsh else (_fin(info.get("sharesOutstanding")) or _fin(info.get("impliedSharesOutstanding")))
        e = val["eps"]
        if e is None and val["ni"] is not None and s:
            e = val["ni"] / s
        points.append(point("TTM", end, val["rev"], val["ni"], e, s, val["ocf"], val["fcf"]))
    return points


# ── the historical column ───────────────────────────────────────────────────────────────────────────────────────
def _cagr(a, b, years):
    return ((b / a) ** (1 / years) - 1) * 100 if a and b and a > 0 and b > 0 and years >= 0.75 else None


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _hist(points, engine, stats, info, same_currency):
    """The "5Y" column: growth from the year closest to 5 years before the latest figure, average margins, the
    median trailing P/E of the PEG history's 5 years and the median P/FCF at the fiscal year ends."""
    import pandas as pd
    out = {"from": None, "to": None, "years": None}
    if not points:
        return out
    ends = [pd.Timestamp(p["end"]) for p in points]
    last = len(points) - 1
    target = ends[last] - pd.DateOffset(years=YEARS)
    first = min(range(last + 1), key=lambda i: abs((ends[i] - target).days))
    years = (ends[last] - ends[first]).days / 365.25
    win = points[first:]
    out.update({"from": points[first]["label"], "to": points[last]["label"], "years": round(years, 2)})
    out["rev_growth"] = _cagr(points[first]["revenue"], points[last]["revenue"], years)
    out["shares"] = _cagr(points[first]["shares"], points[last]["shares"], years)
    out["net_margin"] = _mean([p["net_income"] / p["revenue"] * 100 for p in win
                               if p["net_income"] is not None and p["revenue"]])
    out["fcf_margin"] = _mean([p["fcf"] / p["revenue"] * 100 for p in win if p["fcf"] is not None and p["revenue"]])
    pairs = [(p["fcf"], p["net_income"]) for p in win if p["fcf"] is not None and p["net_income"] is not None]
    ni_sum = sum(n for _, n in pairs)
    out["conversion"] = sum(f for f, _ in pairs) / ni_sum if pairs and ni_sum > 0 else None

    # EPS: the engine's trailing trend (the Valuation card's "5Y Trend"), else the same regression over these years
    trend, trend_years = _fin((stats or {}).get("trend_pct")), (stats or {}).get("trend_years")
    if trend is None:
        try:
            from engine.lynch_pin_core import _eps_trend
            r = _eps_trend([(p["end"], p["eps"]) for p in points[-YEARS:] if p["eps"] is not None])
        except Exception:
            r = None
        if r:
            trend, trend_years = r
    out["eps_growth"], out["eps_years"] = trend, trend_years

    pe = getattr(engine, "_pe_history", None)
    out["pe"] = _fin(pe.tail(12 * YEARS).median()) if pe is not None and len(pe) else _fin(info.get("trailingPE"))
    close = getattr(engine, "_monthly_close", None)
    pfcf = []
    if close is not None and len(close) and same_currency:
        for p in win:
            if p["fcf"] and p["fcf"] > 0 and p["shares"]:
                period = pd.Timestamp(p["end"]).to_period("M")
                px = _fin(close.get(period)) if period in close.index else None
                if px:
                    pfcf.append(px * p["shares"] / p["fcf"])
    out["pfcf"] = float(pd.Series(pfcf).median()) if pfcf else None
    out["price_cagr"] = None
    if close is not None and len(close) >= 13:
        span = (close.index[-1] - close.index[0]).n / 12
        out["price_cagr"] = _cagr(_fin(close.iloc[0]), _fin(close.iloc[-1]), span)
    return out


# ── anchors ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _ntm_revenue(ticker, info, fin_currency, now=None):
    """NTM consensus revenue: this fiscal year's and next year's estimates weighted by the share of the coming 12
    months each covers (the engine's NTM EPS blend, engine.lynch_pin_core._ntm_eps), or None."""
    try:
        re_ = ticker.revenue_estimate
        if re_ is None or "avg" not in re_.columns or "+1y" not in re_.index or "0y" not in re_.index:
            return None
        cur = re_["currency"].iloc[0] if "currency" in re_.columns else None
        if cur and fin_currency and cur != fin_currency:
            return None
        r0, r1 = _fin(re_.loc["0y", "avg"]), _fin(re_.loc["+1y", "avg"])
        fy_end = info.get("nextFiscalYearEnd")
        if not r0 or not r1 or r0 <= 0 or r1 <= 0 or not fy_end:
            return None
        w = _clamp((fy_end - (now or time.time())) / (365.25 * 86400), 0.0, 1.0)
        return w * r0 + (1 - w) * r1
    except Exception:
        return None


# ── the model (dcf.js computes the same) ────────────────────────────────────────────────────────────────────────
def margin_of(a, sc):
    """Net margin at exit (%) implied by the growth rows (the link in the module docstring)."""
    g_rev, g_eps, s = sc["rev_growth"] / 100, sc["eps_growth"] / 100, sc["shares"] / 100
    return a["m"] * ((1 + g_eps) * (1 + s) / (1 + g_rev)) ** YEARS * 100


def project(a, sc):
    """One scenario's projection: the yearly series (t = 1..6) and the returns. ``a``: the anchors, ``sc``: the
    inputs in % and ×."""
    g_rev, g_eps, s = sc["rev_growth"] / 100, sc["eps_growth"] / 100, sc["shares"] / 100
    f_exit = sc["fcf_margin"] / 100
    f0 = a["fcfm0"] if a.get("fcfm0") is not None else f_exit
    n = YEARS + 1
    eps = [a["eps"] * (1 + g_eps) ** t for t in range(n)]
    rev = [a["rev"] * (1 + g_rev) ** t for t in range(n)]
    ni = [a["m"] * a["rev"] * (1 + g_eps) ** t * (1 + s) ** t for t in range(n)]
    fcf = [rev[t] * (f0 + (f_exit - f0) * (t + 1) / n) for t in range(n)]
    m6 = ni[-1] / rev[-1]
    fcfps = eps[-1] * f_exit / m6 if m6 > 0 else None
    pt_pe = sc["pe"] * eps[-1]
    pt_fcf = sc["pfcf"] * fcfps if fcfps is not None else None
    price, div = a["price"], a["div"]

    def ret(pt):
        return ((pt / price) ** (1 / YEARS) - 1) * 100 + div if pt and pt > 0 else -100.0

    disc = 1 + (sc["desired"] - div) / 100

    def fv(pt):
        return pt / disc ** YEARS if pt and pt > 0 and disc > 0 else None

    return {"eps": eps, "revenue": rev, "net_income": ni, "fcf": fcf, "net_margin": m6 * 100,
            "ret_pe": ret(pt_pe), "ret_fcf": ret(pt_fcf), "pt_pe": pt_pe, "pt_fcf": pt_fcf,
            "fv_pe": fv(pt_pe), "fv_fcf": fv(pt_fcf)}


def _solve_growth(k, g_base):
    """The EPS growth g (fraction) whose exit price at the base case's PEG is ``k`` × the base case's:
    (g / g_base) × ((1 + g) / (1 + g_base))^5 = k. The left side rises from 0 without bound, so one root."""
    f = lambda g: (g / g_base) * ((1 + g) / (1 + g_base)) ** YEARS - k  # noqa: E731
    lo, hi = 0.0, max(1.0, 4 * g_base + 1)
    while f(hi) < 0:
        hi *= 2
    for _ in range(200):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) < 0 else (lo, mid)
    return (lo + hi) / 2


def _align_scenarios(raw_scenarios, a, hist):
    """Align precomputed engine scenarios (from cyclical_roi) to DCF anchors so net_margin == margin_of(a, sc)
    and project(a, sc)['ret_pe'] reproduces the engine's ROI identically."""
    conv = hist.get("conversion")
    if conv is None and hist.get("fcf_margin") and hist.get("net_margin") and hist["net_margin"] > 0:
        conv = hist["fcf_margin"] / hist["net_margin"]
    conv = _clamp(conv, *CONVERSION) if conv is not None else 1.0
    out = {}
    for name in SCENARIOS:
        s0 = raw_scenarios[name]
        sc = {
            "rev_growth": float(s0["rev_growth"]),
            "eps_growth": float(s0["eps_growth"]),
            "shares": float(s0["shares"]),
            "pe": float(s0["pe"]),
            "desired": float(s0.get("desired", DESIRED)),
        }
        m_exit = margin_of(a, sc)
        sc["net_margin"] = m_exit
        # Keep the scenario's FCF conversion ratio consistent with exit margin so P/FCF agrees with P/E
        orig_m = float(s0.get("net_margin") or m_exit or 1.0)
        orig_f = float(s0.get("fcf_margin") or (orig_m * conv))
        ratio = _clamp(orig_f / orig_m, *CONVERSION) if orig_m > 0 else conv
        sc["fcf_margin"] = m_exit * ratio
        sc["pfcf"] = sc["pe"] / ratio if ratio > 0 else sc["pe"]
        out[name] = sc
    return out


def _scenarios(proj, a, hist):
    """The three prefilled scenarios (inputs in % and ×)."""
    if proj.get("scenarios"):
        return _align_scenarios(proj["scenarios"], a, hist)
    g_base = proj["eps_multiple"] ** (1 / YEARS) - 1          # the engine's faded path as one constant rate
    pe_base = proj["pegs"]["base"] * proj["terminal_growth"]  # the engine's terminal forward PE
    s = _clamp(hist["shares"], -SHARES_CLAMP, SHARES_CLAMP) / 100 if hist.get("shares") is not None else 0.0
    conv = hist.get("conversion")
    if conv is None and hist.get("fcf_margin") and hist.get("net_margin") and hist["net_margin"] > 0:
        conv = hist["fcf_margin"] / hist["net_margin"]
    conv = _clamp(conv, *CONVERSION) if conv is not None else 1.0
    out = {}
    for name in SCENARIOS:
        k = proj["pegs"][name] / proj["pegs"]["base"]
        g = g_base if name == "base" else _solve_growth(k, g_base)
        pe = pe_base * g / g_base
        rev_g = (1 + g) * (1 + s) - 1  # the NTM net margin holds: revenue grows with net income
        sc = {"rev_growth": rev_g * 100, "eps_growth": g * 100, "shares": s * 100,
              "fcf_margin": a["m"] * conv * 100, "pe": pe, "pfcf": pe / conv, "desired": DESIRED}
        sc["net_margin"] = margin_of(a, sc)
        out[name] = sc
    return out


# ── entry point ─────────────────────────────────────────────────────────────────────────────────────────────────
def _clean(v, nd=6):
    if isinstance(v, dict):
        return {k: _clean(x, nd) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x, nd) for x in v]
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    f = _fin(v)
    if f is None:
        return None
    return round(f) if abs(f) >= 1e6 else round(f, nd)


def build(engine, data, today=None):
    """``data["dcf"]`` for an analysed ticker (``engine``: the stats stage's LynchPinEngine), or None when the
    engine made no projection or the company has no revenue or positive margin to anchor the model on."""
    proj = getattr(engine, "projection", None)
    info = getattr(engine, "info", None) or {}
    if not proj or not proj.get("base_eps") or proj["base_eps"] <= 0 or not proj.get("price"):
        return None
    currency = info.get("currency") or data.get("currency") or "USD"
    fin_currency = info.get("financialCurrency") or currency
    same = fin_currency == currency
    points = _history(engine, info, same)
    ttm = points[-1] if points else {}
    if not ttm.get("revenue") or ttm["revenue"] <= 0:
        return None
    te = _fin(info.get("trailingEps"))
    if same and ttm.get("eps") and te and te > 0 and not 0.5 < ttm["eps"] / te < 2:
        same = False  # the statements' shares are not the quote's (an ADR's ratio): no per-share history
        for p in points:
            p["eps"] = p["shares"] = None
    hist = _hist(points, engine, data.get("stats"), info, same)

    rev1 = _ntm_revenue(engine.ticker, info, fin_currency)
    rev_source = "consensus"
    if rev1 is None:
        g = _fin(info.get("revenueGrowth"))
        rev1, rev_source = ttm["revenue"] * (1 + _clamp(g, -0.3, 0.6) if g is not None else 1), "trailing"
    eps1 = proj["base_eps"]
    m1 = None
    if same and ttm.get("shares"):
        m1 = eps1 * ttm["shares"] / rev1
    elif ttm.get("net_income") and ttm["net_income"] > 0 and (te := _fin(info.get("trailingEps"))) and te > 0:
        m1 = ttm["net_income"] * eps1 / te / rev1  # NTM over TTM EPS, both in the quote's currency
    if m1 is None or not 0 < m1 < 1:
        tm = ttm["net_income"] / ttm["revenue"] if ttm.get("net_income") else None
        m1 = tm if tm and 0 < tm < 1 else None
    if m1 is None:
        return None
    fcfm0 = ttm["fcf"] / ttm["revenue"] if ttm.get("fcf") is not None else (
        hist["fcf_margin"] / 100 if hist.get("fcf_margin") is not None else None)
    anchors = {"price": proj["price"], "eps": eps1, "rev": rev1, "m": m1, "fcfm0": fcfm0,
               "div": proj.get("div_yield") or 0.0, "rev_source": rev_source}
    scenarios = _scenarios(proj, anchors, hist)

    check = max(abs(project(anchors, scenarios[n])["ret_pe"] - proj["roi"][n]) for n in SCENARIOS)
    if check > 0.05:  # the prefill must reproduce the engine's three ROIs
        print(f"⚠️  {data.get('ticker')} DCF prefill is {check:.2f} points off the engine's ROI")
    day = today or _dt.date.today()
    out = {
        "v": 1, "asof": day.isoformat(), "currency": currency, "fin_currency": fin_currency,
        "years": YEARS, "labels": [f"{day.year + t}E" for t in range(1, YEARS + 2)],
        "anchors": anchors, "history": points, "hist": hist, "scenarios": scenarios,
        "engine": {"roi": proj["roi"], "growth": proj["growth_pct"], "pegs": proj["pegs"],
                   "terminal_growth": proj["terminal_growth"]},
        "weights": {"bear": 25, "base": 50, "bull": 25},
        "desired": DESIRED,
    }
    cyc = proj.get("cycle")
    if isinstance(cyc, dict) and (cyc.get("w_cyc") or 0) > 0:
        out["cycle"] = {k: cyc[k] for k in ("regime", "phase", "w_cyc", "m_10y", "m_ntm", "rev_vs_trend", "market") if k in cyc}
        if proj.get("presets"):
            out["presets"] = {
                pname: _align_scenarios(psc, anchors, hist)
                for pname, psc in proj["presets"].items() if psc
            }
            if proj.get("peg_roi"):
                out["engine"]["peg_roi"] = proj["peg_roi"]
    return _clean(out)
