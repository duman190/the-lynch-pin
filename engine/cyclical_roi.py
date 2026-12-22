"""Unified 4-lever ROI model combining PEG compounding with continuous cyclical normalization.

Every stock's 5-year Bear / Base / Bull projection is expressed in the same 4 levers that
``ui/dcf.py`` and ``ui/static/dcf.js`` expose as editable cells:

    EPS_5 = EPS_0 * ((1 + g_rev)^5 * (m_5 / m_0)) / (1 + s_shares)^5
    PT_5  = PE_5 * EPS_5
    ROI   = (PT_5 / Price_0)^(1/5) - 1 + DivYield

A smooth cycle weight ``w_cyc = cyclicality * stretch`` in ``[0, 1]`` blends each lever between:
* the PEG compounder anchor (``w_cyc = 0`` — identical to the classic engine for steady compounders), and
* the Mid-Cycle anchor (``w_cyc = 1`` — reverts revenue toward its 10Y secular trendline, reverts net
  margin partway toward its 10Y median, converts Years 1-5 excess FCF into an explicit annual share-count
  buyback rate capped at [-10%, +2%]/yr, and applies an inverse-margin mid-cycle exit P/E).

Guardrails (``w_cyc = 0``):
* Financials & Real Estate sectors (bank / insurer / REIT cash flows are not industrial FCF/margins).
* Fewer than 6 overlapping fiscal years (young IPOs, foreign 20-F ADRs without US-GAAP history): labelled
  ``short_history``, unless ``product_market`` lists the company with others that sell the same product (SNDK: memory
  chips). Their cycle then stands in for its own.
* Margin drops are measured ONLY on Operating Margin AFTER a profitable peak (so one-off GAAP tax hits
  like MSFT FY2018 TCJA and young IPOs scaling out of early losses like PLTR are never misclassified).

Zero extra HTTP calls: reads only the SEC ``companyfacts`` JSON and Yahoo quote/statements already in RAM (except for
the few companies that need their product market: one SEC download per other member, kept for a day).
"""
import math
import time

import numpy as np
import pandas as pd

from engine.statements import CAPEX_TAGS, OCF_TAGS, REVENUE, annual_shares, row, trailing_fcf

YEARS = 5
MIN_YEARS = 6  # fiscal years of history that a cycle can be read from
SCENARIOS = ("bear", "base", "bull")
WEIGHTS = {"bear": 0.25, "base": 0.50, "bull": 0.25}
DESIRED_HURDLE = 9.0
SHARES_CLAMP = 6.0
CONVERSION_BOUNDS = (0.3, 1.3)
EXCLUDED_SECTORS = frozenset({"Financial Services", "Real Estate"})

# 'Revenues' first: where both are tagged (agribusiness, equipment rental, autos, utilities, fintech),
# 'Revenues' is total GAAP revenue and ASC 606 contract revenue is only a subset (CHTR, ADM, BG, URI, GM).
_REV_TAGS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "RegulatedAndUnregulatedOperatingRevenue",
)
_OI_TAGS = (
    "OperatingIncomeLoss",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
)
_NI_TAGS = ("NetIncomeLoss", "ProfitLoss",
            "NetIncomeLossAvailableToCommonStockholdersBasic")  # the only one BKNG and PAYX file in some years


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def _fin(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _solve_growth(k, g_base):
    """Positive EPS growth rate g (fraction) whose exit price at the base case's PEG is k * base."""
    if g_base <= 0 or k <= 0:
        return max(0.01, g_base)
    f = lambda g: (g / g_base) * ((1 + g) / (1 + g_base)) ** YEARS - k  # noqa: E731
    lo, hi = 0.0, max(1.0, 4 * g_base + 1)
    while f(hi) < 0:
        hi *= 2
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) < 0 else (lo, mid)
    return (lo + hi) / 2


def sec_annual_series(gaap, tags, years=10, positive_only=False):
    """Merge latest-filed 10-K annual USD series across alias tags (priority order) for last N fiscal years."""
    if not isinstance(gaap, dict):
        return {}
    by_year = {}  # yr -> (priority, filed, val)
    for prio, tag in enumerate(tags):
        units = (gaap.get(tag) or {}).get("units") or {}
        entries = units.get("USD") or []
        for e in entries:
            if e.get("form") not in ("10-K", "10-K/A") or not e.get("start") or not e.get("end") or not e.get("filed"):
                continue
            try:
                end = pd.Timestamp(e["end"])
                days = (end - pd.Timestamp(e["start"])).days
            except Exception:
                continue
            if 335 <= days <= 390 and e.get("val") is not None:
                val = _fin(e["val"])
                if val is None or (positive_only and val <= 0):
                    continue
                yr = end.year
                prev = by_year.get(yr)
                if prev is None or prio < prev[0] or (prio == prev[0] and e["filed"] > prev[1]):
                    by_year[yr] = (prio, e["filed"], val)
    yrs = sorted(by_year)[-years:]
    return {y: by_year[y][2] for y in yrs}


def _sec_annual_revenue(gaap, years=10):
    """``sec_annual_series`` for revenue: the tags that run to the newest year first (``_REV_TAGS`` order on a tie),
    the others only for the years those lack. A tag that stopped earlier can hold something else: GIS filed about
    2B a year as 'Revenues' until 2024, next to 18-20B of sales under the contract tag it still uses."""
    last = {t: max(sec_annual_series(gaap, (t,), years, positive_only=True), default=0) for t in _REV_TAGS}
    return sec_annual_series(gaap, sorted(_REV_TAGS, key=lambda t: -last[t]), years, positive_only=True)


def _ntm_revenue(ticker, info, fin_currency, now=None):
    """NTM consensus revenue (0y / +1y blend matching _ntm_eps), or None when unavailable."""
    try:
        re_ = getattr(ticker, "revenue_estimate", None)
        if not isinstance(re_, pd.DataFrame) or "avg" not in re_.columns or "+1y" not in re_.index or "0y" not in re_.index:
            return None
        cur = re_["currency"].iloc[0] if "currency" in re_.columns else None
        if cur and fin_currency and cur != fin_currency:
            return None
        r0, r1 = _fin(re_.loc["0y", "avg"]), _fin(re_.loc["+1y", "avg"])
        fy_end = (info or {}).get("nextFiscalYearEnd")
        if not r0 or not r1 or r0 <= 0 or r1 <= 0 or not fy_end:
            return None
        w = _clamp((float(fy_end) - (now or time.time())) / (365.25 * 86400), 0.0, 1.0)
        return w * r0 + (1 - w) * r1
    except Exception:
        return None


def _estimate_anchors(engine, peg_proj):
    """Estimate {rev, m (NTM), shares_hist (%/yr), ttm_rev} using only already-fetched quote/statements/SEC."""
    info = getattr(engine, "info", None) or {}
    ticker = getattr(engine, "ticker", None)
    currency = info.get("currency") or "USD"
    fin_currency = info.get("financialCurrency") or currency
    same = fin_currency == currency

    # Trailing 12M revenue & net income from already-fetched quarterly/annual income_stmt or quote
    ttm_rev = ttm_ni = ttm_rev_end = None
    shares_hist = 0.0
    qinc = getattr(ticker, "quarterly_income_stmt", None) if ticker is not None else None
    inc = getattr(ticker, "income_stmt", None) if ticker is not None else None
    if isinstance(qinc, pd.DataFrame) and not qinc.empty:
        cols = sorted(qinc.columns, reverse=True)[:4]
        if len(cols) == 4:
            revenue = row(qinc, *REVENUE)
            if revenue is not None:
                vals = [_fin(revenue[c]) for c in cols]
                if all(v is not None for v in vals):
                    ttm_rev = sum(vals)
                    ttm_rev_end = pd.Timestamp(cols[0])
            if "Net Income" in qinc.index:
                vals = [_fin(qinc.loc["Net Income", c]) for c in cols]
                if all(v is not None for v in vals):
                    ttm_ni = sum(vals)
    if (not ttm_rev or ttm_rev <= 0) and isinstance(inc, pd.DataFrame) and not inc.empty:
        col = max(inc.columns)
        revenue = row(inc, *REVENUE)
        if revenue is not None:
            ttm_rev = _fin(revenue[col])
            if ttm_rev and ttm_rev > 0:
                ttm_rev_end = pd.Timestamp(col)
        if "Net Income" in inc.index:
            ttm_ni = _fin(inc.loc["Net Income", col])
    if not ttm_rev or ttm_rev <= 0:
        ttm_rev = _fin(info.get("totalRevenue"))
        ttm_rev_end = None

    # Historical share-count CAGR from already-fetched annual income_stmt, falling back to SEC 10-K shares
    s_row = None
    if isinstance(inc, pd.DataFrame) and "Diluted Average Shares" in inc.index:
        s = inc.loc["Diluted Average Shares"].dropna().sort_index()
        if len(s) >= 2:
            s_row = s
    if s_row is None and ticker is not None:
        s_row = annual_shares(ticker, years=5, splits=getattr(engine, "_splits_cache", None))
    if s_row is not None and len(s_row) >= 2:
        s0, s1 = _fin(s_row.iloc[0]), _fin(s_row.iloc[-1])
        yrs = (pd.Timestamp(s_row.index[-1]) - pd.Timestamp(s_row.index[0])).days / 365.25
        if s0 and s1 and s0 > 0 and s1 > 0 and yrs >= 0.9:
            shares_hist = _clamp(((s1 / s0) ** (1.0 / yrs) - 1.0) * 100.0, -SHARES_CLAMP, SHARES_CLAMP)

    ntm_rev = _ntm_revenue(ticker, info, fin_currency)
    if ntm_rev is None or ntm_rev <= 0:
        if not ttm_rev or ttm_rev <= 0:
            return None
        rg = _fin(info.get("revenueGrowth"))
        ntm_rev = ttm_rev * (1.0 + _clamp(rg, -0.3, 0.6)) if rg is not None else ttm_rev

    eps1 = _fin(peg_proj.get("base_eps"))
    te = _fin(info.get("trailingEps"))
    shares_now = _fin(info.get("sharesOutstanding"))
    if (not shares_now or shares_now <= 0) and _fin(info.get("marketCap")) and _fin(peg_proj.get("price")):
        shares_now = float(info["marketCap"]) / float(peg_proj["price"])

    m1 = None
    if same and eps1 and eps1 > 0 and shares_now and shares_now > 0:
        m1 = eps1 * shares_now / ntm_rev
    elif ttm_ni and ttm_ni > 0 and eps1 and eps1 > 0 and te and te > 0:
        m1 = ttm_ni * (eps1 / te) / ntm_rev
    if m1 is None or not (0 < m1 < 1):
        if ttm_ni and ttm_ni > 0 and ttm_rev and ttm_rev > 0:
            tm = ttm_ni / ttm_rev
            m1 = tm if 0 < tm < 1 else None
    if m1 is None:
        pm = _fin(info.get("profitMargins"))
        m1 = pm if pm and 0 < pm < 1 else None
    if m1 is None:
        return None

    return {"rev": float(ntm_rev), "m": float(m1), "shares_hist": float(shares_hist),
            "ttm_rev": ttm_rev, "ttm_rev_end": ttm_rev_end}


def _fcf_margin_now(engine, ttm_rev, ttm_rev_end=None):
    """Trailing free cash flow / revenue from the company's statements, None without them (the 10Y median then
    stands in). May read one more statement from Yahoo, so it is only asked for cyclicals."""
    if not ttm_rev or ttm_rev <= 0:
        return None
    await_prefetch = getattr(engine, "_await_prefetch", None)
    if callable(await_prefetch):  # the portal is already fetching it: don't ask twice
        await_prefetch(("quarterly_cashflow",))
    info = getattr(engine, "info", None) or {}
    fin_currency = info.get("financialCurrency") or info.get("currency")
    fcf = trailing_fcf(getattr(engine, "ticker", None), newest=False, currency=fin_currency, as_of=ttm_rev_end)
    return fcf / ttm_rev if fcf is not None else None


def _stretch(ntm_margin, m_med, rev_vs_trend):
    """0-1: how far next year's margin and revenue are from normal."""
    m_stretch = abs(ntm_margin - m_med) / max(0.04, 0.35 * max(0.05, abs(m_med)))
    r_stretch = abs(math.log(max(0.1, rev_vs_trend))) / 0.45
    return _clamp(max(m_stretch, r_stretch), 0.0, 1.0)


def _phase(ntm_margin, m_med, rev_vs_trend):
    return ("peak" if (ntm_margin > m_med + 0.03 or rev_vs_trend > 1.25)
            else "trough" if (ntm_margin < m_med - 0.03 or rev_vs_trend < 0.85)
            else "mid")


def _market_profile(market, revs, ntm_rev, ntm_margin, n_yrs):
    """The cycle profile of a company too young for its own, from its product market (``product_market.market_cycle``),
    or None when that market is not cyclical or the company sits at its normal level.

    Its normal revenue is the median of its own years, each divided by how far the market stood from trend that year
    and grown at the market's rate to now (SNDK: 6-7B in the 2023-24 glut and 20B in the boom both say about 10B)."""
    index, g = market["index"], market["sec_rev_g"]
    level = [v / index[y] * (1.0 + g) ** (max(revs) + 1 - y) for y, v in revs.items() if v > 0 and index.get(y)]
    if not level:
        return None
    trend = float(np.median(level))
    m_med, cyclicality, over = market["m_10y"], market["cyclicality"], ntm_rev / trend
    stretch = _stretch(ntm_margin, m_med, over)
    w_cyc = round(_clamp(cyclicality * stretch, 0.0, 1.0), 2)
    if cyclicality < 0.25 or w_cyc < 0.10:
        return None
    return {
        "w_cyc": w_cyc,
        "cyclicality": round(cyclicality, 2),
        "stretch": round(stretch, 2),
        "regime": "cyclical" if cyclicality >= 0.50 else "semi_cyclical",
        "phase": _phase(ntm_margin, m_med, over),
        "n_yrs": n_yrs,
        "m_10y": round(m_med, 4),
        "m_ntm": round(ntm_margin, 4),
        "rev_vs_trend": round(over, 2),
        "sec_rev_g": round(g, 4),
        "rev_trend_now": trend,
        "fcf_med": round(market["fcf_med"], 4) if market["fcf_med"] is not None else None,
        "rel_op_drop": None,
        "market": market["name"],
        "market_peers": market["peers"],
    }


def compute_cycle_profile(facts_gaap, info, ntm_rev, ntm_margin, ticker=None, symbol=None):
    """Compute continuous ``w_cyc = cyclicality * stretch`` in [0, 1] + 10Y trend/margin anchors. ``symbol``: with too
    little history of its own, the company is read from its product market, if it has one."""
    sector = (info or {}).get("sector") or ""
    if sector in EXCLUDED_SECTORS:
        reg = "financial" if sector == "Financial Services" else "real_estate"
        return {"w_cyc": 0.0, "cyclicality": 0.0, "stretch": 0.0, "regime": reg,
                "phase": "", "excluded": sector, "n_yrs": 0}

    revs = _sec_annual_revenue(facts_gaap)
    nis = sec_annual_series(facts_gaap, _NI_TAGS, 10)
    ois = sec_annual_series(facts_gaap, _OI_TAGS, 10)
    ocfs = sec_annual_series(facts_gaap, OCF_TAGS, 10)
    capexs = sec_annual_series(facts_gaap, CAPEX_TAGS, 10)

    # Supplement missing years from already-fetched Yahoo annual income_stmt (never triggers new HTTP if cached)
    if ticker is not None:
        inc = getattr(ticker, "income_stmt", None)
        if isinstance(inc, pd.DataFrame) and not inc.empty:
            for col in inc.columns:
                yr = pd.Timestamp(col).year
                for rk in ("Total Revenue", "Operating Revenue"):
                    if yr not in revs and rk in inc.index and pd.notna(inc.loc[rk, col]):
                        revs[yr] = float(inc.loc[rk, col])
                        break
                for nk in ("Net Income", "Net Income Common Stockholders", "Net Income Including Noncontrolling Interests"):
                    if yr not in nis and nk in inc.index and pd.notna(inc.loc[nk, col]):
                        nis[yr] = float(inc.loc[nk, col])
                        break
                for ok in ("Operating Income", "EBIT", "Pretax Income"):
                    if yr not in ois and ok in inc.index and pd.notna(inc.loc[ok, col]):
                        ois[yr] = float(inc.loc[ok, col])
                        break

    common_yrs = sorted(y for y in (set(revs) & set(nis)) if revs[y] > 0)
    n_yrs = len(common_yrs)
    usable = bool(ntm_rev and ntm_rev > 0 and ntm_margin and ntm_margin > 0)
    if n_yrs < MIN_YEARS and usable and symbol:
        from engine.product_market import market_cycle
        market = market_cycle(symbol)
        profile = _market_profile(market, revs, ntm_rev, ntm_margin, n_yrs) if market and revs else None
        if profile:
            return profile
    if n_yrs < MIN_YEARS or not usable:
        return {"w_cyc": 0.0, "cyclicality": 0.0, "stretch": 0.0,
                "regime": "short_history" if n_yrs < MIN_YEARS else "compounder", "phase": "", "n_yrs": n_yrs}

    margins = [nis[y] / revs[y] for y in common_yrs]
    oi_yrs = sorted(y for y in (set(revs) & set(ois)) if revs[y] > 0)
    op_margins = [ois[y] / revs[y] for y in oi_yrs]
    fcf_yrs = sorted(y for y in (set(revs) & set(ocfs)) if revs[y] > 0)
    fcf_margins = [(ocfs[y] - abs(capexs.get(y, 0.0))) / revs[y] for y in fcf_yrs]

    rev_yrs = sorted(y for y in revs if revs[y] > 0)
    rev_yoy = [revs[rev_yrs[i]] / revs[rev_yrs[i - 1]] - 1.0 for i in range(1, len(rev_yrs))]

    # 10Y log-linear secular revenue trendline projected to NTM (~last_fy + 1)
    xs = np.array([y - rev_yrs[0] for y in rev_yrs], dtype=float)
    ys = np.log(np.array([revs[y] for y in rev_yrs], dtype=float))
    slope, intercept = np.polyfit(xs, ys, 1)
    sec_rev_g = float(math.exp(slope) - 1.0)
    rev_trend_now = float(math.exp(intercept + slope * (rev_yrs[-1] - rev_yrs[0] + 1.0)))

    # Relative peak-to-trough OPERATING margin drop AFTER a profitable peak (>3% margin)
    drop_series = op_margins if len(op_margins) >= 6 else margins
    med_drop_base = max(0.05, float(np.median([m for m in drop_series if m > 0] or [0.05])))
    max_op_drop = 0.0
    run_peak = -999.0
    for m in drop_series:
        if m > run_peak:
            run_peak = m
        elif run_peak > 0.03:
            max_op_drop = max(max_op_drop, run_peak - m)
    rel_op_drop = max_op_drop / med_drop_base

    m_med = float(np.median(margins))
    neg_rev_n = sum(1 for g in rev_yoy if g < -0.03)
    neg_rev_frac = neg_rev_n / max(1, len(rev_yoy))

    # Post-profitability losses only (ignores pre-profit startup ramp-up on young IPOs)
    seen_profit = False
    cycle_losses = 0
    for m in margins:
        if m > 0.02:
            seen_profit = True
        elif seen_profit and m < 0:
            cycle_losses += 1

    drop_comp = _clamp((rel_op_drop - 0.16) / 0.45, 0.0, 1.0)
    rev_comp = _clamp((neg_rev_frac - 0.12) / 0.25, 0.0, 1.0)
    loss_comp = _clamp(cycle_losses / 1.5, 0.0, 1.0)

    rev_vs_trend = ntm_rev / rev_trend_now if rev_trend_now > 0 else 1.0
    stretch = _stretch(ntm_margin, m_med, rev_vs_trend)

    # Sustained structural margin plateau (3+ straight years at a higher stable plateau, 0 cycle losses)
    sustained_shift = False
    if len(margins) >= 6 and cycle_losses == 0 and neg_rev_n <= 1:
        recent3, older = margins[-3:], margins[:-3]
        if min(recent3) > float(np.median(older)) * 1.4 and (max(recent3) - min(recent3)) < 0.12:
            sustained_shift = True

    # Demand cyclicality gate: a business with 0 revenue contractions in 10 years is a secular compounder
    # (margin dips were voluntary capex/investment cycles like AMZN/META, M&A like AVGO/SNPS, or SaaS scaling like CRM/NOW).
    # Exactly 1 revenue drop (often a single macro/COVID shock like DIS/SBUX/UBER) never makes a company cyclical —
    # it can only trigger a moderate Inflection blend when paired with a severe historical op-margin bust AND a
    # massive structural revenue/margin surge (e.g., NVDA, AMD).
    if neg_rev_n == 0:
        cyclicality = 0.0
        regime = "compounder"
    elif neg_rev_n == 1:
        if rel_op_drop >= 0.45 and rev_vs_trend >= 1.80 and ntm_margin > m_med + 0.05:
            cyclicality = round(min(0.50, 0.55 * drop_comp) * 0.80, 2)
            regime = "inflection"
        else:
            cyclicality = 0.0
            regime = "compounder"
    else:
        # 2+ distinct revenue contractions in 10 years: proven repeating demand cycle
        cyclicality = _clamp(0.50 * drop_comp + 0.35 * rev_comp + 0.15 * loss_comp, 0.0, 1.0)
        if sustained_shift:
            cyclicality *= 0.80  # dampen only — never invent cyclicality
        regime = (
            "inflection" if (sustained_shift and cyclicality >= 0.25)
            else "cyclical" if cyclicality >= 0.50
            else "semi_cyclical" if cyclicality >= 0.25
            else "compounder"
        )

    w_cyc = round(_clamp(cyclicality * stretch, 0.0, 1.0), 2)
    if w_cyc < 0.10 or regime == "compounder":
        w_cyc = 0.0

    if w_cyc == 0.0:
        phase = ""
    elif regime == "inflection":
        phase = "elevated" if (ntm_margin > m_med + 0.03 or rev_vs_trend > 1.25) else "mid"
    else:
        phase = _phase(ntm_margin, m_med, rev_vs_trend)

    return {
        "w_cyc": w_cyc,
        "cyclicality": round(cyclicality, 2),
        "stretch": round(stretch, 2),
        "regime": regime,
        "phase": phase,
        "n_yrs": n_yrs,
        "m_10y": round(m_med, 4),
        "m_ntm": round(ntm_margin, 4),
        "rev_vs_trend": round(rev_vs_trend, 2),
        "sec_rev_g": round(sec_rev_g, 4),
        "rev_trend_now": rev_trend_now,
        "fcf_med": round(float(np.median(fcf_margins)), 4) if fcf_margins else None,
        "rel_op_drop": round(rel_op_drop, 2),
    }


def _peg_scenarios(peg_proj, ntm_margin, shares_hist_pct, conv):
    """Build the pure PEG reverse-engineered Bear/Base/Bull DCF scenarios (exact match to ui/dcf.py)."""
    g_base = peg_proj["eps_multiple"] ** (1.0 / YEARS) - 1.0
    pe_base = peg_proj["pegs"]["base"] * peg_proj["terminal_growth"]
    s = _clamp(shares_hist_pct, -SHARES_CLAMP, SHARES_CLAMP) / 100.0
    out = {}
    for name in SCENARIOS:
        k = peg_proj["pegs"][name] / peg_proj["pegs"]["base"]
        g = g_base if name == "base" else _solve_growth(k, g_base)
        pe = pe_base * g / g_base if g_base > 0 else pe_base
        rev_g = (1.0 + g) * (1.0 + s) - 1.0
        out[name] = {
            "rev_growth": rev_g * 100.0,
            "eps_growth": g * 100.0,
            "net_margin": ntm_margin * 100.0,
            "fcf_margin": ntm_margin * conv * 100.0,
            "shares": s * 100.0,
            "pe": pe,
            "pfcf": pe / conv,
            "desired": DESIRED_HURDLE,
        }
    return out


def _midcycle_scenarios(cycle, ntm_rev, ntm_margin, fcfm0, conv, hist_pe, market_cap, div_yield_pct, shares_hist_pct):
    """Build pure Mid-Cycle normalization + FCF-buyback Bear/Base/Bull scenarios."""
    m_med = max(0.04, float(cycle["m_10y"]))
    sec_g = _clamp(float(cycle.get("sec_rev_g") or 0.06), 0.01, 0.20)
    rev_trend_now = float(cycle.get("rev_trend_now") or ntm_rev)
    rev_trend_5 = rev_trend_now * ((1.0 + sec_g) ** YEARS)
    rev_over = float(cycle.get("rev_vs_trend") or 1.0)
    rev_hold_5 = max(ntm_rev, rev_trend_5) if rev_over > 1.50 else ntm_rev * ((1.0 + min(sec_g, 0.07)) ** YEARS)

    mid_pe = _clamp(float(hist_pe or 15.0), 11.0, 22.0)
    excess_m = ntm_margin - m_med
    extreme_peak = (excess_m > 0.12) or (rev_over > 1.50)

    if extreme_peak:
        # (w_rev_keep, w_margin_keep, pe_mult, fcf_alpha) — inverse P/E compression on peakish Bull margin
        specs = {
            "bear": (0.15, 0.25, 0.85, 0.50),
            "base": (0.45, 0.45, 1.00, 0.70),
            "bull": (0.75, 0.75, 0.82, 0.80),
        }
    elif excess_m > 0.025:
        specs = {
            "bear": (0.15, 0.00, 0.85, 0.55),
            "base": (0.50, 0.45, 1.00, 0.70),
            "bull": (0.85, 0.85, 1.05, 0.80),
        }
    else:
        specs = {
            "bear": (0.20, 0.00, 0.85, 0.55),
            "base": (0.60, 0.65, 1.00, 0.70),
            "bull": (0.90, 1.00, 1.12, 0.80),
        }

    div_frac = (div_yield_pct or 0.0) / 100.0
    fcf_start_base = fcfm0 if fcfm0 is not None else (cycle.get("fcf_med") or ntm_margin * conv)
    out = {}
    for name in SCENARIOS:
        w_rev, w_m, pe_mult, alpha = specs[name]
        if extreme_peak or rev_over > 1.15:
            rev_5 = rev_trend_5 + w_rev * (rev_hold_5 - rev_trend_5)
            if name == "bear" and cycle["cyclicality"] >= 0.75:
                rev_5 = min(rev_5, rev_trend_5 * 0.95)
        else:
            adj_g = sec_g + (-0.03 if name == "bear" else 0.0 if name == "base" else 0.03)
            rev_5 = max(rev_trend_5 * (0.85 if name == "bear" else 1.0), ntm_rev * ((1.0 + adj_g) ** YEARS))
        g_rev_pct = ((rev_5 / ntm_rev) ** (1.0 / YEARS) - 1.0) * 100.0 if (ntm_rev > 0 and rev_5 > 0) else 0.0

        if excess_m > 0:
            m_cyc = m_med + w_m * excess_m
            if name == "bear" and cycle["cyclicality"] >= 0.75 and not extreme_peak:
                m_cyc = m_med * 0.80
        else:
            m_cyc = (min(ntm_margin, m_med * 0.80) if name == "bear"
                     else max(ntm_margin, m_med) if name == "base"
                     else max(ntm_margin * 1.15, m_med * 1.15))
        m_cyc = _clamp(m_cyc, 0.02, 0.65)
        m_cyc_pct = m_cyc * 100.0

        # Endogenous FCF-funded share buyback rate (converted into explicit Share count %/yr in [-10%, +2%])
        # Respect actual current cash burn (fcfm0 < 0) rather than fabricating buybacks from historical median FCF.
        revs_path = [ntm_rev * ((1.0 + g_rev_pct / 100.0) ** t) for t in range(YEARS)]
        if fcfm0 is not None:
            fcf_m_start = _clamp(fcfm0, -0.20, ntm_margin * 0.85)
        else:
            fcf_m_start = _clamp(max(fcf_start_base, m_med * conv), 0.0, ntm_margin * 0.85)
        fcf_m_exit = max(0.0, m_cyc * conv)
        cum_fcf = sum(revs_path[t] * (fcf_m_start + (fcf_m_exit - fcf_m_start) * (t / YEARS)) for t in range(YEARS))
        excess_fcf = max(0.0, cum_fcf - (market_cap or 0.0) * div_frac * YEARS)
        if market_cap and market_cap > 0 and excess_fcf > 0:
            buyback_frac = min(0.41, (alpha * excess_fcf) / (1.20 * market_cap))
            s_pct = _clamp(((1.0 - buyback_frac) ** (1.0 / YEARS) - 1.0) * 100.0, -10.0, 2.0)
        else:
            s_pct = _clamp(shares_hist_pct, -SHARES_CLAMP, SHARES_CLAMP)

        pe = _clamp(mid_pe * pe_mult, 10.0, 24.0)
        eps_mult = ((1.0 + g_rev_pct / 100.0) ** YEARS) * (m_cyc / ntm_margin) / ((1.0 + s_pct / 100.0) ** YEARS)
        g_eps_pct = (eps_mult ** (1.0 / YEARS) - 1.0) * 100.0 if eps_mult > 0 else -90.0
        out[name] = {
            "rev_growth": g_rev_pct,
            "eps_growth": g_eps_pct,
            "net_margin": m_cyc_pct,
            "fcf_margin": fcf_m_exit * 100.0,
            "shares": s_pct,
            "pe": pe,
            "pfcf": pe / conv,
            "desired": DESIRED_HURDLE,
        }
    return out


def _scenario_roi(sc, price, base_eps, ntm_margin, div_yield_pct):
    """Exact 5-year annualized total return (%) from a 4-lever scenario (identical to ui/dcf.project)."""
    eps_mult = ((1.0 + sc["rev_growth"] / 100.0) ** YEARS) * ((sc["net_margin"] / 100.0) / ntm_margin) / (
        (1.0 + sc["shares"] / 100.0) ** YEARS)
    pt = sc["pe"] * base_eps * eps_mult
    return ((pt / price) ** (1.0 / YEARS) - 1.0) * 100.0 + (div_yield_pct or 0.0) if pt > 0 else -100.0


def weighted_roi(rois, div_yield_pct=0.0, weights=WEIGHTS):
    """Expected 5-year terminal-wealth CAGR across Bear/Base/Bull (matches probability-weighted 5Y price)."""
    div = div_yield_pct or 0.0
    total_w = sum(weights[k] for k in SCENARIOS if weights.get(k, 0) > 0)
    if total_w <= 0:
        return rois.get("base", 0.0)
    exp_mult = 0.0
    for k in SCENARIOS:
        w = weights.get(k, 0.0) / total_w
        if w <= 0:
            continue
        px_g = max(0.0, 1.0 + (rois[k] - div) / 100.0)
        exp_mult += w * (px_g ** YEARS)
    return ((exp_mult ** (1.0 / YEARS)) - 1.0) * 100.0 + div if exp_mult > 0 else -100.0


def apply_cyclical_adjustment(engine, peg_proj):
    """Return an updated projection dict with continuous cyclical blending when ``w_cyc > 0``.

    For compounders, banks/REITs, or tickers without 6+ years of annual history (and no product market to stand in),
    returns ``peg_proj`` with ``cycle`` metadata (``w_cyc = 0.0``) and untouched PEG ROIs.
    """
    info = getattr(engine, "info", None) or {}
    facts = getattr(engine, "_companyfacts_cache", None)
    gaap = (facts.get("facts") or {}).get("us-gaap") if isinstance(facts, dict) else None
    anchors = _estimate_anchors(engine, peg_proj)
    if not anchors:
        out = dict(peg_proj)
        out["weighted_roi"] = weighted_roi(peg_proj["roi"], peg_proj.get("div_yield"))
        return out

    cycle = compute_cycle_profile(gaap, info, anchors["rev"], anchors["m"], ticker=getattr(engine, "ticker", None),
                                  symbol=getattr(engine, "symbol", None))
    w = cycle["w_cyc"]
    if w <= 0.0:
        out = dict(peg_proj)
        out["cycle"] = cycle
        out["weighted_roi"] = weighted_roi(peg_proj["roi"], peg_proj.get("div_yield"))
        return out

    m_med = max(0.04, float(cycle["m_10y"]))
    conv = _clamp((cycle["fcf_med"] / m_med) if (cycle.get("fcf_med") is not None and m_med > 0.03) else 0.75,
                  *CONVERSION_BOUNDS)
    pe_hist = getattr(engine, "_pe_history", None)
    hist_pe = float(pe_hist.median()) if (isinstance(pe_hist, pd.Series) and not pe_hist.empty) else None
    market_cap = _fin(info.get("marketCap"))
    if not market_cap or market_cap <= 0:
        sh = _fin(info.get("sharesOutstanding"))
        market_cap = sh * peg_proj["price"] if sh and sh > 0 else None

    peg_sc = _peg_scenarios(peg_proj, anchors["m"], anchors["shares_hist"], conv)
    mid_sc = _midcycle_scenarios(cycle, anchors["rev"], anchors["m"],
                                 _fcf_margin_now(engine, anchors["ttm_rev"], anchors.get("ttm_rev_end")), conv,
                                 hist_pe, market_cap, peg_proj["div_yield"], anchors["shares_hist"])

    blended = {}
    new_roi = {}
    for name in SCENARIOS:
        p, m = peg_sc[name], mid_sc[name]
        g_rev = (1.0 - w) * p["rev_growth"] + w * m["rev_growth"]
        net_m = (1.0 - w) * p["net_margin"] + w * m["net_margin"]
        fcf_m = (1.0 - w) * p["fcf_margin"] + w * m["fcf_margin"]
        sh = (1.0 - w) * p["shares"] + w * m["shares"]
        pe = (1.0 - w) * p["pe"] + w * m["pe"]
        eps_mult = ((1.0 + g_rev / 100.0) ** YEARS) * ((net_m / 100.0) / anchors["m"]) / ((1.0 + sh / 100.0) ** YEARS)
        g_eps = (eps_mult ** (1.0 / YEARS) - 1.0) * 100.0 if eps_mult > 0 else -90.0
        sc = {
            "rev_growth": g_rev,
            "eps_growth": g_eps,
            "net_margin": net_m,
            "fcf_margin": fcf_m,
            "shares": sh,
            "pe": pe,
            "pfcf": pe * (net_m / fcf_m) if fcf_m > 0 else pe / conv,
            "desired": DESIRED_HURDLE,
        }
        blended[name] = sc
        new_roi[name] = _scenario_roi(sc, peg_proj["price"], peg_proj["base_eps"], anchors["m"], peg_proj["div_yield"])

    out = dict(peg_proj)
    out["peg_roi"] = dict(peg_proj["roi"])
    out["roi"] = new_roi
    out["weighted_roi"] = weighted_roi(new_roi, peg_proj.get("div_yield"))
    out["cycle"] = cycle
    out["scenarios"] = blended
    out["presets"] = {"blended": blended, "midcycle": mid_sc, "peg": peg_sc}
    out["cycle_anchors"] = {"rev": anchors["rev"], "m": anchors["m"]}
    return out


_REGIME_LABELS = {
    "compounder": "COMPOUNDER",
    "cyclical": "CYCLICAL",
    "inflection": "INFLECTION",
    "semi_cyclical": "SEMI-CYCLICAL",
    "financial": "FINANCIAL",
    "real_estate": "REAL ESTATE",
    "short_history": "SHORT HISTORY",
}


def format_regime(cycle):
    """Uppercase regime tag for valuation chart titles (e.g. 'COMPOUNDER', 'CYCLICAL', 'INFLECTION')."""
    if not isinstance(cycle, dict):
        return "COMPOUNDER"
    return _REGIME_LABELS.get(cycle.get("regime"), "COMPOUNDER")


def normal_margin_label(cycle):
    """What ``m_10y`` is the median of: the company's 10 years, or its product market's ('memory market median')."""
    return f"{cycle['market']} market median" if cycle.get("market") else "10Y median"


def format_cycle_badge(cycle):
    """Short human label like 'Cyclical · Peak' or 'Inflection · Elevated', or None for compounders."""
    if not isinstance(cycle, dict) or (cycle.get("w_cyc") or 0) < 0.25:
        return None
    regime = cycle.get("regime")
    reg = {"cyclical": "Cyclical", "inflection": "Inflection", "semi_cyclical": "Semi-cyclical"}.get(
        regime, "Cyclical")
    if regime == "inflection":
        ph = {"elevated": "Elevated", "peak": "Elevated", "mid": "Mid"}.get(cycle.get("phase"), "")
    else:
        ph = {"peak": "Peak", "trough": "Trough", "mid": "Mid-cycle"}.get(cycle.get("phase"), "")
    return f"{reg} · {ph}" if ph else reg


def describe_cyclical_base_math(base_roi, fwd_pe, div_yield, cycle, base_sc):
    """Plain-English Base ROI math line shared by main.py AI prompts, ui/quick.py, and ui/llm.py."""
    regime = cycle.get("regime")
    badge = format_cycle_badge(cycle) or "Mid-cycle"
    m10 = (cycle.get("m_10y") or 0) * 100.0
    mntm = (cycle.get("m_ntm") or 0) * 100.0
    rv = cycle.get("rev_vs_trend")
    normal = normal_margin_label(cycle)
    rev_note = (f", rev {rv:.1f}x {'its normal level' if cycle.get('market') else '10Y trend'}"
                if rv and abs(rv - 1.0) >= 0.25 else "")
    div = div_yield or 0.0
    lead = (f"{base_roi:.1f}% base ROI ({div:.1f}% dividend + {base_roi - div:.1f}%/yr price)"
            if div >= 0.05 else f"{base_roi:.1f}% base ROI")
    sh = base_sc["shares"]
    sh_txt = f"FCF-funded {sh:+.1f}%/yr share buybacks" if sh <= -0.5 else f"{sh:+.1f}%/yr share count"
    w_pct = int(round(cycle["w_cyc"] * 100))
    if regime == "inflection":
        # Non-cyclical framing: avoid 'cycle' / 'peak' words so downstream AI focuses on margin durability
        head = f"Margin-inflection model (NTM margin {mntm:.0f}% vs {m10:.0f}% {normal}{rev_note}; {w_pct}% normalization blend)"
    elif regime == "semi_cyclical":
        head = f"{badge} normalized model (NTM margin {mntm:.0f}% vs {m10:.0f}% {normal}{rev_note}; {w_pct}% normalization blend)"
    else:
        head = f"{badge} normalized model (NTM margin {mntm:.0f}% vs {m10:.0f}% {normal}{rev_note}; cycle weight {w_pct}%)"
    return (
        f"{head}: {lead} assumes revenue {base_sc['rev_growth']:+.1f}%/yr, "
        f"net margin normalizing to {base_sc['net_margin']:.1f}%, {sh_txt} "
        f"(EPS {base_sc['eps_growth']:+.1f}%/yr), and forward PE moving from {fwd_pe:.1f}x to {base_sc['pe']:.1f}x."
    )
