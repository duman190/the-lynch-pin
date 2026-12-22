"""Multi-source 5Y EPS growth estimator.

Fast mode (default): Yahoo PEG + fundamental cap only.
Enriched mode (enrich=True): adds FMP analyst estimates for top picks.

Env vars (optional — graceful degradation if missing):
  FMP_API_KEY
"""

import os
import time
import pandas as pd
from engine.http_session import browser_session
from engine.statements import REVENUE, annual_shares, row

_SESSION = browser_session(timeout=15, verify=True)

FMP_KEY = os.environ.get("FMP_API_KEY")

# Optional quota gate: called with the symbol before every FMP request (a retry included). A falsy answer skips
# the request; otherwise it returns ``done(answered)``, called once the request is over with whether FMP answered
# at all: FMP counts the requests it answers, errors included (a 402 for a symbol outside the plan counts), so
# only a request that got no answer from FMP (network error, timeout, a 5xx server failure) is handed back. None (main.py) = no gate. The
# web portal installs one that caps its own requests so the daily scans keep their share (ui/fmp_budget.py).
FMP_GATE = None


def _yahoo_5y_growth(info, fwd_pe):
    """Yahoo PEG-derived 5Y analyst consensus growth."""
    peg = info.get('pegRatio')
    if peg and peg > 0 and fwd_pe and fwd_pe > 0:
        g = fwd_pe / peg
        if 3 < g < 150:
            return g
    return None


def _fmp_request(symbol):
    """One analyst-estimates request → (HTTP status, JSON); (None, None) on a network or decoding error, and
    ("gated", None) when the quota gate (if any) has no room, in which case nothing is sent."""
    done = None
    if FMP_GATE is not None:
        done = FMP_GATE(symbol)
        if not done:
            return "gated", None
    answered = False
    try:
        url = (f"https://financialmodelingprep.com/stable/analyst-estimates"
               f"?symbol={symbol}&period=annual&apikey={FMP_KEY}")
        resp = _SESSION.get(url)
        answered = resp.status_code < 500  # FMP answered (4xx included: it counts them); a 5xx = unavailable
        if resp.status_code == 429:
            return 429, None
        return resp.status_code, resp.json()
    except Exception:
        return None, None
    finally:
        if callable(done):
            done(answered)


def _fmp_eps_estimates(symbol):
    """FMP's annual analyst EPS estimates as a date-sorted ``[(date, eps)]`` (positive EPS only), or None.
    Retries once after 60s on rate limit, gives up on second failure."""
    if not FMP_KEY:
        return None
    for attempt in range(2):
        status, data = _fmp_request(symbol)
        if status == "gated":
            return None  # over the caller's quota: no request, so FMP counts nothing
        if status == 429:
            if attempt == 0:
                print(f"  ⏳ FMP rate limit — waiting 60s...")
                time.sleep(60)
                continue
            return None
        try:
            if not data or not isinstance(data, list) or len(data) < 2:
                return None

            eps_estimates = []
            for entry in data:
                eps = entry.get('epsAvg')
                date = entry.get('date', '')
                if eps and eps > 0 and date:
                    eps_estimates.append((date, eps))

            eps_estimates.sort(key=lambda x: x[0])
            return eps_estimates if len(eps_estimates) >= 2 else None
        except Exception:
            return None
    return None


def _cagr(start, end):
    """CAGR in % between two ``(date, eps)`` estimates, or None when they span under 2 years."""
    n_years = int(end[0][:4]) - int(start[0][:4])
    if n_years < 2 or start[1] <= 0:
        return None
    return ((end[1] / start[1]) ** (1 / n_years) - 1) * 100


def _fmp_outyear_growth(eps_estimates, today=None):
    """Analysts' EPS CAGR from next fiscal year, the year forward (NTM) EPS mostly covers and the ROI projection
    starts from, to their last estimate year (META, Oct 2026: 2027 -> 2030), or None. The first estimate dated
    after today is this fiscal year."""
    today = today or time.strftime('%Y-%m-%d')
    future = [e for e in eps_estimates if e[0][:10] > today]
    if len(future) < 2:
        return None
    return _cagr(future[1], eps_estimates[-1])


def _fmp_growth(symbol):
    """``(5Y EPS CAGR, out-year CAGR)`` from one FMP request (see ``_fmp_outyear_growth``); None where missing.
    The 5Y CAGR runs from five years before the last estimate year to it, if within 3-150%."""
    eps_estimates = _fmp_eps_estimates(symbol)
    if not eps_estimates:
        return None, None
    try:
        start = eps_estimates[-6] if len(eps_estimates) >= 6 else eps_estimates[0]
        end = eps_estimates[-1]
        cagr = _cagr(start, end) if end[1] > start[1] else None
        return (cagr if cagr is not None and 3 < cagr < 150 else None), _fmp_outyear_growth(eps_estimates)
    except (TypeError, ValueError):  # a malformed date
        return None, None


def _fmp_5y_growth(symbol):
    """5Y EPS CAGR from Financial Modeling Prep analyst estimates."""
    return _fmp_growth(symbol)[0]


def _fundamental_cap(ticker_obj):
    """Fundamental growth ceiling: Revenue CAGR + margin expansion + buybacks."""
    try:
        inc = ticker_obj.income_stmt
        bs = ticker_obj.balance_sheet
        rev = row(inc, *REVENUE)
        if rev is None:
            return None

        rev = rev.dropna().sort_index()
        if len(rev) < 3:
            return None

        rev_cagr = (rev.iloc[-1] / rev.iloc[0]) ** (1 / (len(rev) - 1)) - 1

        margin_delta = 0.0
        if 'Net Income' in inc.index:
            ni = inc.loc['Net Income'].dropna().sort_index()
            if len(ni) >= 3 and rev.iloc[0] > 0 and rev.iloc[-1] > 0:
                m_old = ni.iloc[0] / rev.iloc[0]
                m_new = ni.iloc[-1] / rev.iloc[-1]
                margin_delta = (m_new - m_old) / (len(ni) - 1)

        buyback_rate = 0.0
        shares = None
        if isinstance(bs, pd.DataFrame) and 'Ordinary Shares Number' in bs.index:
            s = bs.loc['Ordinary Shares Number'].dropna().sort_index()
            if len(s) >= 2:
                shares = s
        if shares is None:
            shares = annual_shares(ticker_obj, years=4)
        if shares is not None and len(shares) >= 2 and shares.iloc[0] > 0 and shares.iloc[-1] > 0:
            yrs = len(shares) - 1
            if isinstance(shares.index, pd.DatetimeIndex):
                span = (shares.index[-1] - shares.index[0]).days / 365.25
                if span >= 0.9:
                    yrs = span
            share_change = (shares.iloc[-1] / shares.iloc[0]) ** (1 / yrs) - 1
            buyback_rate = min(max(-share_change, 0), 0.15)

        cap = (rev_cagr + margin_delta + buyback_rate) * 100
        return cap if cap > 0 else None
    except Exception:
        return None


def _fallback_growth(info, ticker_obj, fwd_pe):
    """Last-resort: short-term metrics when no 5Y source is available."""
    try:
        ee = ticker_obj.earnings_estimate
        if ee is not None and '0y' in ee.index and '+1y' in ee.index:
            g0 = ee.loc['0y', 'growth']
            g1 = ee.loc['+1y', 'growth']
            if pd.notna(g0) and pd.notna(g1):
                compound = (1 + g0) * (1 + g1)
                if compound > 0:
                    cagr = (compound ** 0.5 - 1) * 100
                    if 3 < cagr < 150:
                        return cagr, 'fallback_2y'
    except Exception:
        pass

    eg = info.get('earningsGrowth')
    if eg and 0.03 < eg < 1.5:
        return eg * 100, 'fallback_eg'

    rg = info.get('revenueGrowth')
    if rg and 0.03 < rg < 1.5:
        return rg * 100, 'fallback_rg'

    fwd_eps = info.get('forwardEps')
    eps = info.get('trailingEps')
    if fwd_eps and eps and eps > 0.5:
        g = ((fwd_eps / eps) - 1) * 100
        if 3 < g < 150:
            return g, 'fallback_eps_delta'

    return 0, None


STEADY_GROWTH = 10.0        # %/yr: a short-term rate up to this is taken as it is, see _hold_short_term
MAX_STAND_IN_GROWTH = 25.0  # %/yr: ceiling when no revenue growth is available to anchor a short-term rebound


def _hold_short_term(growth, ticker_obj, info=None):
    """The growth to use when no 5Y source is available, or when Yahoo's PEG implies a rate outside 3-150%
    (Dec 2026: AMD 2.0%, TXN 0.5%, too low to be a consensus: FMP's analysts had AMD near 40%).

    ``growth`` is then a 1-2 year rate (``_fallback_growth``, after both caps): fine up to STEADY_GROWTH, above it
    often a rebound (TXN: +66% this year, +28% next) that forward EPS already holds, so it is held to next fiscal
    year's revenue growth (falling back to quote ``revenueGrowth``, or ``MAX_STAND_IN_GROWTH`` when neither exists).
    It stays a rough figure (against the 5Y estimate of 65 companies that have both, it is typically off by a factor
    of 1.5), so the scan and the portal label it (``is_stand_in``)."""
    revenue = _fy_growth(ticker_obj, 'revenue_estimate')[1]
    if revenue is None and isinstance(info, dict):
        rg = info.get('revenueGrowth')
        if isinstance(rg, (int, float)) and pd.notna(rg):
            revenue = float(rg) * 100
    if revenue is None:
        return min(growth, MAX_STAND_IN_GROWTH)
    return min(growth, max(revenue, STEADY_GROWTH))


def is_stand_in(sources):
    """True when ``estimate_growth``'s ``sources`` say its rate is a short-term stand-in, not a 5Y estimate."""
    return any(str(s).startswith('fallback') for s in sources or [])


# Next-year cap (see _cap_at_next_year): a fiscal year whose consensus growth runs above REBOUND_RATIO x the
# 5Y rate is a rebound from depressed earnings; at HIGH_GROWTH and above a 5Y rate above next year's is
# implausible (growth decays, it rarely accelerates). Single-year estimates are too noisy to cap below that.
REBOUND_RATIO = 1.5
HIGH_GROWTH = 20.0


def _fy_growth(ticker_obj, table='earnings_estimate'):
    """(this fiscal year's, next fiscal year's) consensus EPS growth in %, from Yahoo's earnings estimates
    (``0y`` / ``+1y``), or revenue growth with ``table='revenue_estimate'``; None where missing."""
    try:
        ee = getattr(ticker_obj, table)
        if not isinstance(ee, pd.DataFrame) or 'growth' not in ee.columns:
            return None, None

        def pick(period):
            if period not in ee.index:
                return None
            v = ee.loc[period, 'growth']
            return float(v) * 100 if pd.notna(v) else None
        return pick('0y'), pick('+1y')
    except Exception:
        return None, None


def _cap_at_next_year(growth, ticker_obj, fmp_outyears=None):
    """Cap the 5Y growth when it exceeds next fiscal year's consensus EPS growth and either this year is a
    rebound (this year's growth > REBOUND_RATIO x the 5Y rate) or growth is HIGH_GROWTH+.

    The 5Y rate is reverse-engineered from Yahoo's PEG (forward PE / PEG) or FMP's 5Y estimate CAGR, both
    measured from today's earnings: after a trough they include this year's rebound (MCHP: +122% this year,
    +26% next, 70% "5Y"). The projection starts from forward EPS (NTM, mostly next fiscal year), which already holds
    the rebound, so compounding the 5Y rate on top counted it twice.

    The cap is next year's EPS growth unless that year is a dip rather than the trend: with FMP estimates,
    analysts' growth after next year (``fmp_outyears``) when higher; without, next year's revenue growth when
    higher (EPS growing slower than revenue is a margin squeeze, e.g. META's AI depreciation: EPS +10%, revenue
    +21%). Never above the uncapped rate. Returns ``(growth, capped)``."""
    g0, g1 = _fy_growth(ticker_obj)
    if g1 is None or g1 <= 3 or growth <= g1:
        return growth, False
    rebound = g0 is not None and g0 > REBOUND_RATIO * growth
    if not (rebound or growth >= HIGH_GROWTH):
        return growth, False
    if fmp_outyears is not None:
        trend = fmp_outyears
    else:
        trend = _fy_growth(ticker_obj, 'revenue_estimate')[1]
    return min(growth, max(g1, trend or 0)), True


def estimate_growth(symbol, info, ticker_obj, fwd_pe, enrich=False):
    """Blends 5Y growth sources into a single robust estimate.

    Args:
        enrich: If True, calls FMP API (use for top picks only).

    Returns:
        (growth_pct, sources_used) — growth in %, list of source labels.
    """
    five_year_sources = []

    # Source 1: Yahoo PEG-derived 5Y consensus (always available)
    yahoo_g = _yahoo_5y_growth(info, fwd_pe)
    if yahoo_g:
        five_year_sources.append(('yahoo_peg', yahoo_g))

    # Source 2: FMP 5Y forward EPS CAGR (only when enriching)
    fmp_outyears = None
    if enrich:
        fmp_g, fmp_outyears = _fmp_growth(symbol)
        if fmp_g:
            five_year_sources.append(('fmp', fmp_g))

    # Simple average across all 5Y sources, then cap-check
    if five_year_sources:
        avg = sum(g for _, g in five_year_sources) / len(five_year_sources)

        # Only haircut if projection > 1.5x historical run rate
        fund_cap = _fundamental_cap(ticker_obj)
        if fund_cap and avg > fund_cap * 1.5:
            avg = avg * 0.6 + fund_cap * 0.4

        sources = [s for s, _ in five_year_sources]
        avg, capped = _cap_at_next_year(avg, ticker_obj, fmp_outyears)
        if capped:
            sources.append('fy1_cap')
        return (avg if avg > 3 else 0), sources

    # No 5Y sources — use fallbacks with cap validation
    fallback_g, fallback_src = _fallback_growth(info, ticker_obj, fwd_pe)
    if fallback_g > 0:
        fund_cap = _fundamental_cap(ticker_obj)
        if fund_cap and fallback_g > fund_cap * 1.5:
            fallback_g = fallback_g * 0.6 + fund_cap * 0.4
        fallback_g, capped = _cap_at_next_year(fallback_g, ticker_obj, fmp_outyears)
        fallback_g = _hold_short_term(fallback_g, ticker_obj, info)
        # Not dropped at 3% or less, as a 5Y rate is: the cap's blend can only take it to 1.8-3% (HD: 2.5%), and
        # without a rate the stock has no valuation at all
        return fallback_g, [fallback_src] + (['fy1_cap'] if capped else [])

    return 0, []
