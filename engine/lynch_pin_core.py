import concurrent.futures
import json
import os
import threading
import time
import warnings
from datetime import date

import numpy as np
import pandas as pd
import yfinance as yf
from engine.http_session import browser_session

# Silence internal warnings for cleaner logs
warnings.filterwarnings("ignore", category=UserWarning, module='urllib3')
warnings.filterwarnings("ignore", category=FutureWarning)

def get_robust_session():
    """
    Creates a curl_cffi session required by yfinance for browser impersonation.
    Includes built-in retry strategy and timeout for Dark Wake resilience.
    """
    # yfinance strictly requires curl_cffi to bypass Yahoo's anti-bot measures.
    # 'impersonate="chrome"' makes the request look like a standard browser.
    # Replies are never decompressed in libcurl (engine/http_session.py: the Brotli CVE-2026-111497).
    session = browser_session(
        impersonate="chrome",
        timeout=30,      # Give Yahoo 30s before timing out
        verify=True
    )
    return session

# Global session reused for all tickers to keep the TCP/SSL connection alive
GLOBAL_SESSION = get_robust_session()

# SEC EDGAR config
_SEC_HEADERS = {'User-Agent': 'LynchPin/1.0 (contact@example.com)'}
_SEC_SESSION = browser_session(timeout=15, verify=True)
_CIK_MAP = None  # Lazy-loaded ticker->CIK map
_CIK_MAP_LOADED = False
_CIK_LOCK = threading.Lock()
_SEC_RATE_LOCK = threading.Lock()
_LAST_SEC_REQ = 0.0

# Persistent I/O pool: curl_cffi keeps a thread-local Curl handle per thread, so reusing a small
# fixed pool keeps warm HTTP/2 TLS connections to Yahoo across lookups instead of handshaking per ticker.
_IO_POOL = None
_IO_POOL_LOCK = threading.Lock()


def _get_io_pool():
    global _IO_POOL
    if _IO_POOL is None:
        with _IO_POOL_LOCK:
            if _IO_POOL is None:
                _IO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="lynch-io")
    return _IO_POOL


def _sec_wait(min_gap=0.12):
    """Enforce SEC EDGAR's <=10 req/s fair-access limit without sleeping when already idle."""
    global _LAST_SEC_REQ
    with _SEC_RATE_LOCK:
        now = time.monotonic()
        wait = min_gap - (now - _LAST_SEC_REQ)
        if wait > 0:
            time.sleep(wait)
        _LAST_SEC_REQ = time.monotonic()


def seed_cik_map(path):
    """Pre-load the ticker->CIK map from a local sec_tickers.json cache (list or SEC dict format)
    so the first lookup skips downloading company_tickers.json (~650ms)."""
    global _CIK_MAP, _CIK_MAP_LOADED
    if _CIK_MAP_LOADED or not path or not os.path.isfile(path):
        return len(_CIK_MAP) if _CIK_MAP else 0
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        rows = raw.values() if isinstance(raw, dict) else raw if isinstance(raw, list) else ()
        mapping = {
            str(r["ticker"]).upper(): str(r["cik_str"]).zfill(10)
            for r in rows if isinstance(r, dict) and r.get("ticker") and r.get("cik_str") is not None
        }
        if not mapping:
            return 0
        with _CIK_LOCK:
            if not _CIK_MAP_LOADED:
                _CIK_MAP = mapping
                _CIK_MAP_LOADED = True
        return len(_CIK_MAP)
    except Exception:
        return 0


def _is_real_yf_ticker(ticker):
    """True for a live yfinance.Ticker (never MagicMock or offline test fakes)."""
    try:
        from yfinance.data import YfData
        return isinstance(ticker, yf.Ticker) and isinstance(getattr(ticker, "_data", None), YfData)
    except Exception:
        return False

# Raise it with any change that moves PEG, deviation, growth or ROI for the same market data: scans keep it with
# their picks, and numbers from two versions are never compared (social.scan_archive.since_line). 2 = Dec 2026:
# fiscal Q4s in the SEC sums, short-term growth held, scenarios that never rise with the price. 4 = Dec 2026:
# SEC total-revenue priority, Q4 drift & overlapping-quarter dedup, spin-off split consistency. 5 = Dec 2026: the
# cycle's yearly revenue from the tag still in use, stand-in growth of 3% or less kept. 6 = Dec 2026: a young company
# in a cyclical product market (SNDK) is normalized with that market's cycle (engine/product_market.py)
MODEL_VERSION = 6

# XBRL tags/units for quarterly series extraction (in priority order). 'Revenues' first (matching
# income_statement_grader): where both are tagged (lenders, insurers, REITs, agribusiness, leasing, fintech),
# 'Revenues' is total GAAP revenue and the ASC 606 contract tag is only a subset.
_SEC_EPS_TAGS = ['EarningsPerShareDiluted']
_SEC_EPS_UNITS = ['USD/shares', 'EUR/shares', 'GBP/shares', 'JPY/shares']
_SEC_REV_TAGS = ['Revenues', 'RevenueFromContractWithCustomerExcludingAssessedTax',
                 'SalesRevenueNet', 'RevenueFromContractWithCustomerIncludingAssessedTax']
_SEC_REV_UNITS = ['USD']
_SEC_FORMS = frozenset(('10-Q', '10-K', '10-Q/A', '10-K/A'))
_SEC_ANNUAL_FORMS = frozenset(('10-K', '10-K/A'))


def _real_splits(splits):
    """Splits that restate per-share filings; smaller ratios in (1/1.5, 1.5) are spin-offs Yahoo lists as splits."""
    if splits is None or (hasattr(splits, 'empty') and splits.empty):
        return []
    return [(d, r) for d, r in splits.items() if r >= 1.5 or r <= 1 / 1.5]


def _ttm_windows(quarters):
    """Trailing-12-month sums of a quarterly series (by quarter end), for 4 consecutive quarters only: with one
    missing, 4 rows span 15 months and the sum is not a year's (every window of a series without fiscal Q4s)."""
    q = quarters.dropna().sort_index()
    ttm = q.rolling(4).sum()
    ends = q.index.to_series()
    return ttm[(ends - ends.shift(3)).dt.days.between(240, 300)]


def _growth_decay(growth_pct):
    """Step-function decay: higher growth → more aggressive deceleration assumption."""
    if growth_pct < 20:
        return 1.0
    if growth_pct < 30:
        return 0.95
    if growth_pct < 50:
        return 0.90
    return 0.85


# A yield above this is a data error (a stale dividend on a collapsed price, a special payout), not income
_MAX_DIVIDEND_YIELD = 0.25


def _dividend_yield(info, price):
    """Cash dividend yield (fraction) added to every ROI scenario: the ROI is otherwise price return only
    (EPS growth x multiple), which shortchanges dividend payers, whose EPS grows slower because earnings
    are paid out. Forward annual dividend / price (unit-free), else Yahoo's trailing yield (a fraction).
    A payout above 100% of earnings can't last: only the covered share counts (yield / payout). Buybacks
    are not added: they already lift EPS growth through the share count."""
    rate = info.get('dividendRate')
    if rate and rate > 0 and price and price > 0:
        y = rate / price
    else:
        y = info.get('trailingAnnualDividendYield') or 0.0
    try:
        y = float(y)
    except (TypeError, ValueError):
        return 0.0
    if not 0 < y <= _MAX_DIVIDEND_YIELD:
        return 0.0
    payout = info.get('payoutRatio')
    if isinstance(payout, (int, float)) and payout > 1:
        y /= payout
    return y


def _eps_path(growth_pct):
    """Year-by-year EPS growth (%) over the 5-year projection: fades linearly from today's 5Y estimate in
    year 1 to the decayed terminal growth in year 5, the growth the terminal multiple is priced on. Below
    20% (no decay) it stays flat. Compounding the full estimate for 5 years while pricing the terminal
    multiple on decayed growth overstated hypergrowth names (ALAB at 86% → 22.5x EPS in 5 years)."""
    terminal = growth_pct ** _growth_decay(growth_pct) if growth_pct > 0 else growth_pct
    return [growth_pct + (terminal - growth_pct) * (t - 1) / 4 for t in range(1, 6)]


def _eps_multiple(growth_pct):
    """EPS in 5 years over forward EPS along the faded path (``_eps_path``)."""
    m = 1.0
    for g in _eps_path(growth_pct):
        m *= 1 + g / 100
    return m


def _ntm_eps(info, ticker_obj, now=None):
    """Next-twelve-months consensus EPS: this fiscal year's and next fiscal year's estimates weighted by the
    share of the coming 12 months each covers. Yahoo's ``forwardEps`` is next fiscal year's, 12 to 24 months
    out depending on the fiscal calendar (NVDA, Oct 2026: the year ending Jan 2028, 13.5x vs ~15x NTM; MSFT:
    June 2028, 22x vs 25x; Yahoo's site shows Morningstar's ~25x for NVDA). NTM puts every name the same
    distance ahead, so FwdPE, PEG and the absolute terminal caps compare alike.

    Anchored on ``forwardEps``: the estimates only give this year / next year (``epsCurrentYear`` / the
    ``+1y`` estimate). They are in the filer's currency while ``forwardEps`` is in the quote's (ASML: EUR vs
    USD, PDD: CNY), and the ``0y`` estimate can carry one-time GAAP gains (GOOGL, Oct 2026: 20.6 vs 13.1 in
    ``epsCurrentYear``), so ``0y`` is the fallback only. ``forwardEps`` when an input is missing or the
    blend is not positive."""
    fwd_eps = info.get('forwardEps')
    if not fwd_eps or fwd_eps <= 0:
        return fwd_eps
    try:
        ee = ticker_obj.earnings_estimate
        fy_end = info.get('nextFiscalYearEnd')  # end of the current fiscal year (``0y``)
        if not isinstance(ee, pd.DataFrame) or 'avg' not in ee.columns or '+1y' not in ee.index or not fy_end:
            return fwd_eps
        e1 = float(ee.loc['+1y', 'avg'])
        e0 = info.get('epsCurrentYear')
        if e0 is None and '0y' in ee.index:
            e0 = ee.loc['0y', 'avg']
        e0 = float(e0)
        if not (np.isfinite(e0) and np.isfinite(e1)) or e1 <= 0:
            return fwd_eps
        w = min(max((fy_end - (now or time.time())) / (365.25 * 86400), 0.0), 1.0)
        ntm = fwd_eps * (w * e0 / e1 + 1 - w)
        return ntm if ntm > 0 else fwd_eps
    except Exception:
        return fwd_eps


def _avg_eps_growth(growth_pct):
    """The constant yearly rate (%) that compounds to the same 5-year EPS as the faded path: what the
    "Base ROI math" lines quote. Equal to the estimate below 20% growth."""
    return (_eps_multiple(growth_pct) ** 0.2 - 1) * 100


# Ceiling on the terminal (year-5 forward) PE for mature (<20% growth)
# names. Their terminal growth is undecayed, so PE = PEG × growth; a stock
# whose reconstructed history is inflated by depressed earnings years
# (AMZN's capex build-out, ISRG, NTNX) would otherwise be assigned a
# 40–50x maturity multiple. 28x is where the high-growth formula lands at
# exactly 20% growth (1.67 PEG × 17.2% decayed growth), so the cap makes
# the terminal PE continuous across the regime boundary, and sits at the
# ~90th percentile of terminal PEs across Nasdaq 100 + IGV + SMH + SCHD.
_MATURE_TERMINAL_PE_CAP = 28.0


def _terminal_peg(growth_pct, mean_peg):
    """Terminal PEG for ROI projection.
    Mature companies (<20% growth): use min(2.5, mean_peg), further capped
    so the implied terminal PE (PEG × growth) never exceeds
    _MATURE_TERMINAL_PE_CAP.
    High-growth companies: reversed formula that penalizes extreme growth."""
    if growth_pct < 20:
        pe_cap_peg = _MATURE_TERMINAL_PE_CAP / growth_pct if growth_pct > 0 else 2.5
        return min(2.5, pe_cap_peg, mean_peg)
    return min(mean_peg, max(0.8, 1.5 - 0.5 * (growth_pct / 30 - 1)))


def _scenario_pegs(growth_pct, mean_peg, curr_peg, std_peg):
    """Terminal PEG for the Bull / Base / Bear ROI scenarios.

    Below-or-at its historical mean (the classic GARP setup): base is the
    terminal PEG (mean, capped for growth regime), bull adds half an SD
    (at most +50% over base), bear takes half an SD off (at most halving
    base) and never sits above today's PEG, so bull ≥ base ≥ bear always
    holds. (The old absolute 0.5 floor put bear above base whenever the mean
    PEG was under 0.5, NVDA, and above today's PEG when that was under 0.5,
    i.e. a bear case that re-rates the stock upward.)

    Above its historical mean: the market is already paying more than the
    stock's own history — either a re-rating or a broken history (e.g. a
    cyclical whose trough EPS collapsed the reconstructed mean, MU). Neither
    full mean reversion nor today's multiple is a fair base, so the premium
    over the mean fades: base keeps half (capped for the growth regime),
    bull keeps the capped current PEG or base + half an SD (at most +50%
    over base, keeping bull continuous at the mean and above base), and bear
    keeps half of base's premium over the capped mean.

    No scenario's return rises with the PEG, so a dearer stock never projects
    a higher one than a cheaper one with the same growth and history. (Base
    used to be today's PEG less half an SD: at 12% growth and a 1.5 ± 0.4
    history, the base ROI was 8.9% at a 1.51 PEG and 10.0% at 2.30.)

    Returns ``(bull_peg, base_peg, bear_peg)``.
    """
    at_mean = _terminal_peg(growth_pct, mean_peg)
    low = max(at_mean - 0.5 * std_peg, 0.5 * at_mean)
    if curr_peg > mean_peg:
        base = _terminal_peg(growth_pct, mean_peg + 0.5 * (curr_peg - mean_peg))
        bull = max(_terminal_peg(growth_pct, curr_peg), base + min(0.5 * std_peg, 0.5 * base))
        return bull, base, low + 0.5 * (base - at_mean)
    return at_mean + min(0.5 * std_peg, 0.5 * at_mean), at_mean, min(curr_peg, low)


# Floor (in %) for the blended growth denominator in historical PEG
# reconstruction. Prevents division blow-ups for companies whose realized
# revenue CAGR is near zero or negative (mature/shrinking dividend names).
_MIN_BLENDED_GROWTH = 4.0


def _blended_growth(k_years, realized_g, projected_g):
    """Growth rate an investor k years ago would have used for a 5Y view:
    k years that have since actually happened (realized revenue CAGR from
    t to now) blended with (5-k) years still in the future (today's 5Y
    projection). Floored at _MIN_BLENDED_GROWTH to keep the PEG
    denominator sane for shrinking businesses."""
    k = min(max(k_years, 0.0), 5.0)
    blended = (k * realized_g + (5.0 - k) * projected_g) / 5.0
    return max(blended, _MIN_BLENDED_GROWTH)


# Trailing EPS trend: annual EPS values regressed (Barra's historical earnings growth: 5 fiscal years)
_TREND_POINTS = 5
_QUARTER_DAYS = 365.25 / 4


def _eps_trend(points, period_quarters=4):
    """``(trend %/yr, years)`` from ``[(period end, EPS), ...]``: the OLS slope of EPS on time (years) ÷ the
    mean |EPS| (Barra's historical earnings growth). Every point counts, so one bad year moves it less than
    it moves a CAGR's endpoints, and a loss year or a sign change needs no special case (a CAGR has none).
    ``years`` is the EPS history it covers, from the first period's start to the last one's end, in
    quarters rounded up to whole years (3 quarters → 1Y, 5 → 2Y), at most 5. ``period_quarters``: the
    length of each period, 4 for annual EPS, 1 for single quarters (the slope ÷ mean is scale-free, so
    quarters need no annualizing). None under 2 points or when the mean |EPS| is 0."""
    pts = sorted((pd.Timestamp(d), float(v)) for d, v in points if v is not None and np.isfinite(v))
    if len(pts) < 2:
        return None
    t0 = pts[0][0]
    x = np.array([(d - t0).days / 365.25 for d, _ in pts])
    y = np.array([v for _, v in pts])
    scale = np.abs(y).mean()
    dx = x - x.mean()
    if not (dx ** 2).sum() > 0 or not scale > 0:
        return None
    slope = (dx * (y - y.mean())).sum() / (dx ** 2).sum()
    quarters = round((pts[-1][0] - t0).days / _QUARTER_DAYS) + period_quarters
    years = int(min(_TREND_POINTS, max(1, np.ceil(quarters / 4))))
    return float(slope / scale * 100), years


def _trend_str(pct):
    """'9.8%'; whole percent from ±100% ('-121%'), which only a short history reaches (5 annual values cap
    it near ±100%), so it fits the chart's stats box."""
    return f"{round(pct, 1)}%" if abs(pct) < 99.95 else f"{round(pct)}%"


def _fwd_eps_proxy(fwd_eps, rev_ratio, eps_ratio):
    """Reconstructed historical forward EPS ("Method B2").
    Walks today's forward EPS consensus back in time by the geometric mean
    of the TTM revenue ratio (business scale at t — immune to one-time
    gains and low-base EPS effects) and the TTM EPS ratio (margin and
    share-count trajectory). The square root halves the log-impact of
    one-time items embedded in trailing EPS."""
    return fwd_eps * np.sqrt(max(rev_ratio, 1e-9) * max(eps_ratio, 1e-9))

class LynchPinEngine:
    def __init__(self, symbol):
        self.symbol = symbol
        # Pass the robust curl_cffi session directly to yfinance
        self.ticker = yf.Ticker(symbol, session=GLOBAL_SESSION)
        self._prefetch_sec_fut = None
        self._splits_cache = None
        self._hist_5y_1mo = None
        self._prefetch_futs = None

        real_yf = _is_real_yf_ticker(self.ticker)
        # If the CIK map is already loaded, start fetching SEC companyfacts (separate host) in parallel
        # with Yahoo's .info. ETFs and unknown symbols are absent from _CIK_MAP so cost 0 extra calls.
        if real_yf and _CIK_MAP_LOADED:
            cik = (_CIK_MAP or {}).get(symbol.upper())
            if cik:
                self._prefetch_sec_fut = _get_io_pool().submit(self._fetch_companyfacts_raw, cik)

        # Primary data fetch - wrapped in try/except for network stability
        try:
            self.info = self._fetch_info_fast() if real_yf else self.ticker.info
        except Exception:
            self.info = {}

        # Seed yfinance's exchange timezone from .info so the first .history() on a brand-new ticker
        # skips its extra v8/finance/chart?range=1d timezone probe (~100ms).
        if isinstance(self.info, dict):
            if real_yf:
                tz = self.info.get("exchangeTimezoneName")
                if tz and getattr(self.ticker, "_tz", None) is None:
                    self.ticker._tz = tz
            fin_cur = self.info.get("financialCurrency") or self.info.get("currency")
            if isinstance(fin_cur, str) and fin_cur:
                try:
                    self.ticker._lynch_fin_currency = fin_cur
                except Exception:
                    pass

    def _fetch_info_fast(self):
        """Fetch ticker.info with quoteSummary + v7/quote in parallel and skip the unused
        trailingPegRatio timeseries request (~155ms faster, 1 fewer Yahoo call)."""
        from yfinance.scrapers.quote import Quote
        q = getattr(self.ticker, "_quote", None)
        if not (isinstance(q, Quote) and hasattr(q, "_fetch") and hasattr(q, "_fetch_additional_info")):
            return self.ticker.info
        if getattr(q, "_info", None) is not None:
            return q._info
        data = getattr(q, "_data", None)
        if data is not None and getattr(data, "_crumb", None) is None and hasattr(data, "_get_cookie_and_crumb"):
            try:
                data._get_cookie_and_crumb()
            except Exception:
                pass
        pool = _get_io_pool()
        modules = ['financialData', 'quoteType', 'defaultKeyStatistics', 'assetProfile', 'summaryDetail']
        f_summary = pool.submit(q._fetch, modules)
        f_quote = pool.submit(q._fetch_additional_info)
        res_summary = f_summary.result()
        res_quote = f_quote.result()
        orig_fetch, orig_add = q._fetch, q._fetch_additional_info
        try:
            q._fetch = lambda modules=None: res_summary
            q._fetch_additional_info = lambda: res_quote
            q._already_fetched_complementary = True
            q._fetch_info()
            info = q._info if isinstance(q._info, dict) else {}
            if not info and isinstance(res_quote, dict) and "quoteResponse" in res_quote:
                # Yahoo answered cleanly with no quote (unknown symbol, not an outage): match stock yfinance's sentinel.
                q._info = info = {"trailingPegRatio": None}
            return info
        finally:
            q._fetch, q._fetch_additional_info = orig_fetch, orig_add

    def _fwd_eps(self):
        """Forward EPS the engine works on: NTM consensus (``_ntm_eps``), computed once per engine."""
        cache = getattr(self, '_fwd_eps_cache', None)
        if cache is None or cache[0] is not self.info:
            cache = self._fwd_eps_cache = (self.info, _ntm_eps(self.info, getattr(self, 'ticker', None)))
        return cache[1]

    def _get_growth(self, fwd_pe, fwd_eps, eps, enrich=False):
        """Multi-source 5Y EPS growth estimate via growth_estimator module."""
        from engine.growth_estimator import estimate_growth
        growth_pct, sources = estimate_growth(self.symbol, self.info, self.ticker, fwd_pe, enrich=enrich)
        self._growth_sources = sources
        return growth_pct

    @staticmethod
    def _get_cik(ticker):
        """Resolves ticker to SEC CIK via official SEC ticker map."""
        global _CIK_MAP, _CIK_MAP_LOADED
        if not _CIK_MAP_LOADED:
            with _CIK_LOCK:
                if not _CIK_MAP_LOADED:
                    try:
                        _sec_wait()
                        resp = _SEC_SESSION.get('https://www.sec.gov/files/company_tickers.json',
                                                headers=_SEC_HEADERS)
                        data = resp.json()
                        _CIK_MAP = {v['ticker'].upper(): str(v['cik_str']).zfill(10) for v in data.values()}
                        _CIK_MAP_LOADED = True
                    except Exception:
                        _CIK_MAP = {}
        return (_CIK_MAP or {}).get(ticker.upper())

    @staticmethod
    def _fetch_companyfacts_raw(cik):
        _sec_wait()
        resp = _SEC_SESSION.get(f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json',
                                headers=_SEC_HEADERS)
        return resp.json()

    def _get_companyfacts(self, cik):
        """Fetches the SEC companyfacts JSON for a CIK, cached per instance
        so EPS and revenue extraction share a single download. Its us-gaap
        facts are left on the Ticker, where the income grader, which gets
        only the Ticker, finds them instead of downloading them again."""
        if getattr(self, '_companyfacts_cache', None) is None:
            fut = getattr(self, '_prefetch_sec_fut', None)
            self._prefetch_sec_fut = None
            if fut is not None:
                self._companyfacts_cache = fut.result()
            else:
                self._companyfacts_cache = self._fetch_companyfacts_raw(cik)
            try:
                self.ticker._lynch_sec_gaap = self._companyfacts_cache['facts']['us-gaap']
            except (KeyError, TypeError, AttributeError):
                pass
        return self._companyfacts_cache

    def finish_sec_prefetch(self):
        """Attach any in-flight SEC companyfacts prefetch to self.ticker so downstream graders reuse it."""
        fut = getattr(self, '_prefetch_sec_fut', None)
        if fut is None:
            return
        self._prefetch_sec_fut = None
        try:
            self._companyfacts_cache = fut.result()
            self.ticker._lynch_sec_gaap = self._companyfacts_cache['facts']['us-gaap']
        except Exception:
            pass

    def _get_splits(self):
        """Return tz-naive normalized stock splits Series.

        For a live yfinance Ticker, queries Yahoo's chart endpoint at interval=3mo (returns the full
        events.splits table in ~85ms instead of downloading 45 years of daily OHLCV bars in ~350-420ms).
        Falls back to self.ticker.splits for stubs/fakes or on error."""
        cached = getattr(self, '_splits_cache', None)
        if cached is not None:
            return cached
        ticker = getattr(self, 'ticker', None)
        if _is_real_yf_ticker(ticker):
            try:
                url = f"https://query2.finance.yahoo.com/v8/finance/chart/{ticker.ticker}"
                resp = ticker._data.cache_get(url=url, params={"range": "max", "interval": "3mo", "events": "split"})
                data = resp.json()
                res = (data.get("chart") or {}).get("result") or []
                raw_splits = (res[0].get("events") or {}).get("splits") or {} if res else {}
                tz = res[0].get("meta", {}).get("exchangeTimezoneName") if res else None
                parsed = {}
                for v in raw_splits.values():
                    denom = float(v.get("denominator") or 0)
                    if denom <= 0:
                        continue
                    ts = pd.Timestamp(int(v["date"]), unit="s", tz="UTC")
                    if tz:
                        ts = ts.tz_convert(tz)
                    parsed[ts.tz_localize(None).normalize()] = float(v["numerator"]) / denom
                s = pd.Series(parsed, dtype=float).sort_index()
                self._splits_cache = s[s > 0]
                try:
                    self.ticker._lynch_splits = self._splits_cache
                except Exception:
                    pass
                return self._splits_cache
            except Exception:
                pass
        try:
            splits = getattr(self, 'ticker', None)
            splits = splits.splits if splits is not None else None
            if splits is None or splits.empty:
                s = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
            else:
                s = splits[splits > 0].copy()
                if getattr(s.index, 'tz', None) is not None:
                    s.index = s.index.tz_localize(None)
            self._splits_cache = s
            try:
                self.ticker._lynch_splits = s
            except Exception:
                pass
            return s
        except Exception:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([]))

    def _load_hist_5y(self):
        if getattr(self, '_hist_5y_1mo', None) is None:
            self._hist_5y_1mo = self.ticker.history(period="5y", interval="1mo")
        return self._hist_5y_1mo

    def prefetch_stats(self, extra_tasks=None):
        """Start independent Yahoo/SEC fetches for get_ticker_stats() (and optional caller tasks)
        concurrently on the shared I/O pool. Safe no-op for fake/mock tickers."""
        t = getattr(self, 'ticker', None)
        if not _is_real_yf_ticker(t):
            return {}
        if getattr(self, '_prefetch_futs', None) is not None:
            return self._prefetch_futs
        pool = _get_io_pool()
        # Pre-initialize PriceHistory on main thread before any worker calls .history()
        t._lazy_load_price_history()
        futs = {
            "income_stmt": pool.submit(lambda: t.income_stmt),
            "balance_sheet": pool.submit(lambda: t.balance_sheet),
            "quarterly_income_stmt": pool.submit(lambda: t.quarterly_income_stmt),
            "earnings_estimate": pool.submit(lambda: t.earnings_estimate),
            "revenue_estimate": pool.submit(lambda: t.revenue_estimate),
            "splits": pool.submit(self._get_splits),
            "hist_5y": pool.submit(self._load_hist_5y),
        }
        if getattr(self, '_prefetch_sec_fut', None) is None and getattr(self, '_companyfacts_cache', None) is None:
            def _fetch_sec():
                cik = self._get_cik(self.symbol)
                return self._fetch_companyfacts_raw(cik) if cik else None
            self._prefetch_sec_fut = pool.submit(_fetch_sec)
        if extra_tasks:
            for name, fn in extra_tasks.items():
                futs[name] = pool.submit(fn)
        self._prefetch_futs = futs
        return futs

    def _await_prefetch(self, names):
        futs = getattr(self, '_prefetch_futs', None)
        if not futs:
            return
        for name in names:
            fut = futs.pop(name, None)
            if fut is not None:
                try:
                    fut.result()
                except Exception:
                    pass

    @staticmethod
    def _sec_tag_quarters(tag_facts, unit_keys, splits=None):
        """One XBRL tag's single-quarter values from 10-Q/10-K filings, signed, by quarter end. The latest
        filing wins per period (restatements), including across overlapping calendar shifts (<55 days apart).

        A 10-K reports the fiscal Q4 only inside its year, so each missing Q4 is the year less the 9 months to
        Q3 (allowing up to 5 days of start-date drift). ``splits`` (per-share tags): each value is divided by the
        real splits since it was filed, which puts a year and its 9 months on one share count even when only one
        of them was restated."""
        units = tag_facts.get('units') or {}
        entries = next((units[u] for u in unit_keys if u in units), None)
        if entries is None:
            entries = next(iter(units.values()), [])

        real = _real_splits(splits)
        factors = {}  # filing date -> product of the splits after it

        def adjusted(val, filed):
            if filed not in factors:
                f = 1.0
                for d, r in real:
                    if d > pd.Timestamp(filed):
                        f *= r
                factors[filed] = f
            return val / factors[filed]

        quarters, years, nine = {}, {}, {}  # end -> (val, filed) / end -> (start, val, filed) / (start, end) -> (val, filed)
        for e in entries:
            if e.get('form') not in _SEC_FORMS or not e.get('start') or not e.get('end') or not e.get('filed') \
                    or e.get('val') is None:
                continue
            start, end = date.fromisoformat(e['start']), date.fromisoformat(e['end'])
            days = (end - start).days
            if 80 <= days < 120:
                if end not in quarters or e['filed'] > quarters[end][1]:
                    quarters[end] = (e['val'], e['filed'])
            elif 340 <= days <= 385:
                if end not in years or e['filed'] > years[end][2]:
                    years[end] = (start, e['val'], e['filed'])
            elif 250 <= days <= 290:
                key = (start, end)
                if key not in nine or e['filed'] > nine[key][1]:
                    nine[key] = (e['val'], e['filed'])

        # Deduplicate overlapping single quarters (<55 days apart from 52/53-week calendar drift or a
        # fiscal-year-end change): the latest filing wins so 4Q TTM windows never double-count a quarter.
        kept = {}
        for end, (val, filed) in sorted(quarters.items(), key=lambda kv: (kv[1][1], kv[0]), reverse=True):
            if any(abs((end - k).days) < 55 for k in kept):
                continue
            kept[end] = (val, filed)

        out = {end: adjusted(val, filed) for end, (val, filed) in kept.items()}
        for end, (start, val, filed) in sorted(years.items(), key=lambda kv: (kv[1][2], kv[0]), reverse=True):
            if any(abs((end - k).days) < 55 for k in out):
                continue
            cands = [n for (s, e), n in nine.items()
                     if abs((s - start).days) <= 5 and 60 <= (end - e).days <= 120]
            if cands:
                ytd = max(cands, key=lambda n: n[1])  # latest filing wins on restated 9M start drift
                out[end] = adjusted(val, filed) - adjusted(*ytd)
        s = pd.Series(out, dtype=float)
        s.index = pd.to_datetime(s.index)
        return s.sort_index()

    @classmethod
    def _parse_sec_quarterly(cls, facts_gaap, tags, unit_keys, splits=None):
        """Single-quarter series from SEC XBRL us-gaap facts (``_sec_tag_quarters``), signed, by quarter end.

        The tag whose valid TTM series runs to the latest quarter is used (ignoring all-zero tags, and using
        ``tags`` priority on a tie): a company that changed tags leaves the old one behind (NVDA's contract
        revenue ends in January 2020), while sparse/partial newer tags without consecutive quarters lose to
        complete ones (NTAP). Older quarters it lacks come from other tags that agree on the overlap, skipping
        near-duplicate dates within 45 days."""
        found = [q for q in (cls._sec_tag_quarters(facts_gaap[t], unit_keys, splits)
                             for t in tags if t in facts_gaap) if len(q) and q.abs().max() > 1e-4]
        if not found:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([]))

        def _rank(q):
            ttm = _ttm_windows(q)
            ttm = ttm[ttm > 1e-4]
            return (ttm.index[-1] if len(ttm) else pd.Timestamp.min, q.index[-1])

        main = max(found, key=_rank)
        out = main
        for q in found:
            if q is main:
                continue
            both = out.index.intersection(q.index)
            if len(both) and ((q[both] - out[both]).abs() / out[both].abs().replace(0, np.nan)).median() <= 0.02:
                add = q[[all(abs((d - o).days) >= 45 for o in out.index) for d in q.index]]
                if len(add):
                    out = pd.concat([out, add]).sort_index()
        return out

    @staticmethod
    def _sec_ttm(quarters):
        """Positive trailing-12-month sums of a quarterly series, or None under 4 of them."""
        ttm = _ttm_windows(quarters)
        ttm = ttm[ttm > 1e-4]  # filter IEEE-754 near-zero cancellation residuals (~1e-17)
        return ttm if len(ttm) >= 4 else None

    def _build_ttm_eps_from_sec(self):
        """Dense split-adjusted TTM diluted EPS series from SEC EDGAR filings, or None."""
        cik = self._get_cik(self.symbol)
        if not cik:
            return None
        facts = self._get_companyfacts(cik)
        if not facts:
            return None
        return self._sec_ttm(self._parse_sec_quarterly(facts['facts']['us-gaap'], _SEC_EPS_TAGS, _SEC_EPS_UNITS,
                                                       splits=self._get_splits()))

    def _build_ttm_revenue_from_sec(self):
        """Builds TTM revenue series from SEC EDGAR quarterly data.
        Revenue is the clean scale signal for historical forward-EPS
        reconstruction: no one-time gains, no low-base EPS explosions."""
        cik = self._get_cik(self.symbol)
        if not cik:
            return None
        facts = self._get_companyfacts(cik)
        return self._sec_ttm(self._parse_sec_quarterly(facts['facts']['us-gaap'], _SEC_REV_TAGS, _SEC_REV_UNITS))

    def _build_ttm_eps_from_yfinance(self):
        """Builds TTM EPS from yfinance annual + quarterly income statements."""
        eps_points = {}
        inc = self.ticker.income_stmt
        qinc = self.ticker.quarterly_income_stmt

        # Annual EPS = direct TTM values (always split-adjusted)
        if inc is not None and 'Diluted EPS' in inc.index:
            for dt, val in inc.loc['Diluted EPS'].dropna().items():
                eps_points[dt] = val

        # Quarterly rolling 4Q sum = TTM between annual dates
        if qinc is not None and 'Diluted EPS' in qinc.index:
            qeps = qinc.loc['Diluted EPS'].sort_index().dropna()
            if len(qeps) >= 4:
                for dt, val in _ttm_windows(qeps).items():
                    if dt not in eps_points:  # don't overwrite annual
                        eps_points[dt] = val

        if not eps_points:  # Yahoo lists no EPS any more (Dec 2026): its 4 years from SEC 10-Ks, the quote's TTM
            eps_points = dict(sorted(self._sec_annual_eps().items())[-4:])
            ttm = self._quote_ttm_eps()
            if ttm is not None and (not eps_points or ttm[0] > max(eps_points)):
                eps_points[ttm[0]] = ttm[1]

        if len(eps_points) < 2:
            return None

        ttm = pd.Series(eps_points).sort_index()
        ttm = ttm[~ttm.index.duplicated(keep='first')]
        return ttm

    def _pe_volatility_fallback(self, curr_peg, growth_pct):
        """Fallback: uses 12M PE volatility as proxy for PEG std. The PE is on forward EPS, the basis of
        today's PEG and of the ROI projection (trailing only when forward is missing, as for ``base_eps``)."""
        try:
            hist = self.ticker.history(period="1y", interval="1d")
            if hist.empty or len(hist) < 60:
                return (curr_peg, curr_peg * 0.2, 0.0)
            fwd_eps = self._fwd_eps()
            eps = fwd_eps if fwd_eps and fwd_eps > 0 else self.info.get('trailingEps')
            if not eps or eps <= 0:
                return (curr_peg, curr_peg * 0.2, 0.0)
            close = hist['Close'].dropna()
            pe_series = close / eps
            pe_series = pe_series[(pe_series > 3) & (pe_series < 300)].dropna()
            if len(pe_series) < 60:
                return (curr_peg, curr_peg * 0.2, 0.0)
            peg_series = pe_series / growth_pct
            mean_peg = float(peg_series.mean())
            std_peg = max(float(peg_series.std()), 0.01)
            dev_sd = (curr_peg - mean_peg) / std_peg
            return mean_peg, std_peg, dev_sd
        except Exception:
            return (curr_peg, curr_peg * 0.2, 0.0)

    def _reconstruct_peg_series(self, close, ttm_m, pe, growth_pct):
        """Reconstructed historical forward PEG series ("Method B2").

        For each month t (k years back):
          fwd_eps_proxy(t) = fwd_eps_now * sqrt(rev(t)/rev(now) * eps(t)/eps(now))
          blended_g(t)     = max((k*realized_rev_CAGR + (5-k)*proj_growth)/5, floor)
          PEG(t)           = (price(t) / fwd_eps_proxy(t)) / blended_g(t)

        Avoids the two failure modes of trailing-PE-based history:
        one-time gains in trailing EPS and low-base EPS explosions.
        Returns None when SEC revenue is unavailable (caller falls back)."""
        fwd_eps = self._fwd_eps()
        if not fwd_eps or fwd_eps <= 0:
            return None

        try:
            ttm_rev = self._build_ttm_revenue_from_sec()
        except Exception:
            return None
        if ttm_rev is None:
            return None

        rev_m = ttm_rev.copy()
        rev_m.index = pd.to_datetime(rev_m.index).to_period('M')
        rev_m = rev_m.groupby(level=0).last()
        rev_now = rev_m.iloc[-1]  # latest filed TTM revenue
        rev_m = rev_m.reindex(close.index, method='ffill')

        eps_now = ttm_m.dropna().iloc[-1]
        if eps_now <= 0 or pd.isna(rev_now) or rev_now <= 0:
            return None

        now_p = close.index[-1]
        pegs = {}
        for p in pe.index:  # already price/EPS-aligned and PE-sanity-banded
            rv = rev_m.get(p)
            if rv is None or pd.isna(rv) or rv <= 0:
                continue
            k = (now_p - p).n / 12.0
            if k > 0.2:
                realized = ((rev_now / rv) ** (1.0 / max(k, 0.5)) - 1) * 100
            else:
                realized = growth_pct
            blended_g = _blended_growth(k, realized, growth_pct)
            proxy = _fwd_eps_proxy(fwd_eps, rv / rev_now, ttm_m[p] / eps_now)
            if proxy > 0:
                pegs[p] = (close[p] / proxy) / blended_g

        if len(pegs) < 12:
            return None
        return pd.Series(pegs)

    def _legacy_peg_series(self, pe_raw, ttm_m, growth_pct):
        """Trailing-PE PEG history moved to the forward basis by today's trailing/forward EPS ratio (B2
        without the revenue term), or None under 12 months. A trailing mean against today's forward PEG made
        growers look cheap (ASML: 1.03 vs 1.76), and as the terminal multiple on forward EPS 5 years out it
        counted a year of growth twice. The ratio also cancels the currency of foreign filers' statement
        EPS (PDD: CNY under a USD price), so the PE band runs after it. Trailing basis only when forward EPS
        is missing (the projection then starts from trailing EPS too)."""
        fwd_eps = self._fwd_eps()
        eps_now = ttm_m.dropna().iloc[-1]
        pe = pe_raw * (eps_now / fwd_eps) if fwd_eps and fwd_eps > 0 and eps_now > 0 else pe_raw
        pe = pe[(pe > 3) & (pe < 300)].dropna()
        return pe / growth_pct if len(pe) >= 12 else None

    def _sec_annual_eps(self):
        """{fiscal year end: diluted EPS} from the 10-K facts of the SEC download the PEG history made ({} when
        it made none): the latest filing wins per year, divided by the real splits since it was filed (a 10-K
        restates the years it reports; older years stay as filed: NVDA's FY2022 3.85 → 0.385; spin-off ratios
        in (0.667, 1.5) are ignored to match ``_sec_tag_quarters``)."""
        facts = getattr(self, '_companyfacts_cache', None)
        try:
            units = facts['facts']['us-gaap']['EarningsPerShareDiluted']['units']
        except (KeyError, TypeError):
            return {}
        entries = next((units[u] for u in _SEC_EPS_UNITS if u in units), [])
        seen = {}  # year end -> (val, filed)
        for e in entries:
            if e.get('form') not in _SEC_ANNUAL_FORMS or not e.get('start') or not e.get('end') \
                    or not e.get('filed') or e.get('val') is None:
                continue
            end = pd.Timestamp(e['end'])
            if 340 <= (end - pd.Timestamp(e['start'])).days <= 385:
                if end not in seen or e['filed'] > seen[end][1]:
                    seen[end] = (e['val'], e['filed'])
        real = _real_splits(self._get_splits()) if seen else []
        out = {}
        for end, (val, filed) in seen.items():
            f, filed_ts = 1.0, pd.Timestamp(filed)
            for d, r in real:
                if d > filed_ts:
                    f *= r
            out[end] = val / f
        return out

    def _quote_ttm_eps(self):
        """(latest quarter end, trailing 12-month EPS) from the Yahoo quote the engine already holds, or None."""
        eps, mrq = (self.info or {}).get('trailingEps'), (self.info or {}).get('mostRecentQuarter')
        if not isinstance(eps, (int, float)) or not np.isfinite(eps) or not isinstance(mrq, (int, float)):
            return None
        return pd.Timestamp(int(mrq), unit='s').normalize(), float(eps)

    def _annual_eps_points(self):
        """``(points, period_quarters)`` for ``_eps_trend``: signed 12-month diluted EPS, the last 4 fiscal
        years plus the TTM to the latest quarter when one was reported after the last fiscal year, else the
        last 5 fiscal years; under 2 such values (a listing about a year old), the single quarters.

        Yahoo's statements (split-adjusted), with SEC 10-K years filling the years Yahoo lacks (it lists 4)
        when the two agree on every year both have: a pre-IPO per-share figure is on the old share count
        (CAVA 2022: -44.41 vs Yahoo's -0.61). Nothing is downloaded for it: yfinance keeps the statements
        the PEG history read on the Ticker (the income grader reads the quarterly one too), and the SEC
        facts are the engine's download."""
        inc, qinc = self.ticker.income_stmt, self.ticker.quarterly_income_stmt
        fy = {}
        if isinstance(inc, pd.DataFrame) and 'Diluted EPS' in inc.index:
            fy = {pd.Timestamp(d): float(v) for d, v in inc.loc['Diluted EPS'].dropna().items()}
        q = pd.Series(dtype=float)
        if isinstance(qinc, pd.DataFrame) and 'Diluted EPS' in qinc.index:
            q = qinc.loc['Diluted EPS'].dropna().astype(float)
            q.index = pd.to_datetime(q.index)
            q = q.sort_index()
        last4 = q.tail(4)
        ttm = ((last4.index[-1], float(last4.sum()))
               if len(last4) == 4 and (last4.index[-1] - last4.index[0]).days <= 300 else None)
        sec_only = not fy and q.empty
        if sec_only:
            # Yahoo's statements lost every EPS and share row (Dec 2026, on every yfinance version): the SEC
            # 10-K years as filed (split-adjusted), and the quote's trailing EPS at its latest quarter, which
            # matched the 4 quarters' sum (MSFT 19.16, PYPL 5.24)
            fy = self._sec_annual_eps()
            ttm = self._quote_ttm_eps()

        def pick(years):
            pts = sorted(years.items())
            if ttm is not None and (not pts or (ttm[0] - pts[-1][0]).days > 45):
                return pts[-(_TREND_POINTS - 1):] + [ttm]
            return pts[-_TREND_POINTS:]

        pts = pick(fy)
        if len(pts) < _TREND_POINTS and fy and not sec_only:
            sec = self._sec_annual_eps()
            match = {s: min(fy, key=lambda d: abs((d - s).days)) for s in sec}
            match = {s: d for s, d in match.items() if abs((d - s).days) <= 20}
            if match and all(abs(sec[s] - fy[d]) <= max(0.015, 0.05 * abs(fy[d])) for s, d in match.items()):
                pts = pick({**fy, **{s: v for s, v in sec.items() if s not in match}})
        if len(pts) >= 2:
            return pts, 4
        return list(q.items()), 1

    def _trailing_eps_trend(self):
        """``(trend %/yr, years)`` of the reported EPS (``_eps_trend`` of ``_annual_eps_points``), or None."""
        try:
            return _eps_trend(*self._annual_eps_points())
        except Exception:
            return None

    def calculate_peg_statistics(self, curr_peg, growth_pct):
        """Calculates Mean PEG and SD based on 5Y history.

        Primary: reconstructed forward PEG series (Method B2) — discounts
        today's forward EPS back in time via revenue/EPS geometric blend
        and uses a realized+projected blended growth denominator.
        Fallbacks: trailing-PE-based series (legacy), then PE volatility."""

        try:
            hist = getattr(self, '_hist_5y_1mo', None)
            if hist is None:
                hist = self.ticker.history(period="5y", interval="1mo")
            if hist.empty or len(hist) < 12:
                return self._pe_volatility_fallback(curr_peg, growth_pct)

            # Build TTM EPS from SEC EDGAR + yfinance combined
            ttm_sec = None
            try:
                ttm_sec = self._build_ttm_eps_from_sec()
            except Exception:
                pass
            ttm_yf = self._build_ttm_eps_from_yfinance()

            # Merge: yfinance is always split-adjusted (anchor), SEC adds density
            # On overlap, prefer yfinance to avoid split issues
            price_start = hist.index[0].tz_localize(None)
            if ttm_sec is not None and ttm_yf is not None:
                ttm_sec = ttm_sec[ttm_sec.index >= price_start - pd.DateOffset(years=1)]
                combined = pd.concat([ttm_yf, ttm_sec])  # yfinance first = preferred on dupes
                combined = combined[~combined.index.duplicated(keep='first')]
                ttm_eps = combined.sort_index()
            elif ttm_sec is not None:
                ttm_eps = ttm_sec[ttm_sec.index >= price_start - pd.DateOffset(years=1)]
            elif ttm_yf is not None:
                ttm_eps = ttm_yf
            else:
                return self._pe_volatility_fallback(curr_peg, growth_pct)

            if len(ttm_eps) < 2: return self._pe_volatility_fallback(curr_peg, growth_pct)

            close = hist['Close'].copy()
            close.index = close.index.tz_localize(None).to_period('M')
            close = close.groupby(level=0).last()

            ttm_eps.index = pd.to_datetime(ttm_eps.index).to_period('M')
            ttm_eps = ttm_eps.groupby(level=0).last()

            ttm_m = ttm_eps.reindex(close.index, method='ffill').dropna()
            common = ttm_m.index.intersection(close.index)

            if len(common) < 12: return self._pe_volatility_fallback(curr_peg, growth_pct)

            pe_raw = close[common] / ttm_m[common]
            pe = pe_raw[(pe_raw > 3) & (pe_raw < 300)].dropna()
            # Kept for the portal's DCF model (ui/dcf.py): the 5Y trailing P/E and month-end prices
            self._pe_history, self._monthly_close = pe, close

            # Primary: reconstructed forward PEG (B2); fallback: legacy
            # trailing-PE scaling when SEC revenue is unavailable
            peg_series = self._reconstruct_peg_series(close, ttm_m, pe, growth_pct) if len(pe) >= 12 else None
            if peg_series is None:
                peg_series = self._legacy_peg_series(pe_raw, ttm_m, growth_pct)
            if peg_series is None: return self._pe_volatility_fallback(curr_peg, growth_pct)

            mean_peg = float(peg_series.mean())
            std_peg = max(float(peg_series.std()), 0.01)
            dev_sd = (curr_peg - mean_peg) / std_peg
            return mean_peg, std_peg, dev_sd

        except Exception:
            return self._pe_volatility_fallback(curr_peg, growth_pct)

    def get_ticker_stats(self, enrich=False):
        """Main orchestration method for a single symbol.
        Args:
            enrich: If True, uses FMP + Alpha Vantage for growth (top picks only).
        """
        try:
            if not self.info: return None 
            
            curr_price = self.info.get('currentPrice')
            yahoo_fwd_pe = self.info.get('forwardPE')
            eps = self.info.get('trailingEps')
            curr_pe = self.info.get('trailingPE')

            if not curr_price or not yahoo_fwd_pe or yahoo_fwd_pe <= 0:
                return None

            # Start all independent Yahoo/SEC fetches for stats in parallel (no-op if caller already started them
            # or on fake/mock tickers). Wait for each group right before it is read.
            self.prefetch_stats()
            self._await_prefetch(("income_stmt", "balance_sheet", "earnings_estimate", "revenue_estimate", "splits"))
            self.finish_sec_prefetch()

            # Yahoo's PEG is paired with its own forward PE (next fiscal year): growth = forwardPE / PEG
            growth_pct = self._get_growth(yahoo_fwd_pe, self.info.get('forwardEps'), eps, enrich=enrich)
            if growth_pct <= 0: return None

            # NTM forward EPS (_ntm_eps) for the PE, the PEG history and the projection base
            fwd_eps = self._fwd_eps()
            fwd_pe = curr_price / fwd_eps if fwd_eps and fwd_eps > 0 else yahoo_fwd_pe

            curr_peg = fwd_pe / growth_pct
            self._await_prefetch(("hist_5y", "quarterly_income_stmt"))
            mean_peg, std_peg, dev_sd = self.calculate_peg_statistics(curr_peg, growth_pct)
            trend = self._trailing_eps_trend()  # after the PEG history: reads the statements it fetched

            pe_2y = (curr_price / (fwd_eps * (1 + growth_pct / 100))
                     if fwd_eps and fwd_eps > 0 else fwd_pe)

            # Use forward EPS as projection base — reflects market's pricing
            # of near-term earnings (e.g., AMD's AI shift). Fall back to trailing
            # only when forward is unavailable or negative (temporary headwinds).
            base_eps = fwd_eps if fwd_eps and fwd_eps > 0 else eps
            if not base_eps or base_eps <= 0: return None
                
            # 5 years of EPS growth fading from the estimate to the decayed terminal growth (_eps_path)
            proj_eps = base_eps * _eps_multiple(growth_pct)

            # Terminal growth decay: higher growth → more skepticism
            decay = _growth_decay(growth_pct)
            terminal_growth = growth_pct ** decay

            def roi(target_peg):
                pt = target_peg * terminal_growth * proj_eps
                return ((pt / curr_price) ** 0.2) - 1 if pt > 0 else -1

            # ROI scenarios: mean-reversion below the mean, "multiple holds" above it; the cash dividend
            # yield is added to all three (total return = price return + dividends)
            bull_peg, base_peg, bear_peg = _scenario_pegs(growth_pct, mean_peg, curr_peg, std_peg)
            div_yield = _dividend_yield(self.info, curr_price) * 100
            base_roi = roi(base_peg) * 100 + div_yield
            bull_roi = roi(bull_peg) * 100 + div_yield
            bear_roi = roi(bear_peg) * 100 + div_yield
            # The exact (unrounded) inputs behind the three ROIs, for the portal's DCF model (ui/dcf.py)
            peg_proj = {
                "price": curr_price, "growth_pct": growth_pct, "base_eps": base_eps,
                "eps_multiple": _eps_multiple(growth_pct), "terminal_growth": terminal_growth,
                "pegs": {"bear": bear_peg, "base": base_peg, "bull": bull_peg},
                "roi": {"bear": bear_roi, "base": base_roi, "bull": bull_roi}, "div_yield": div_yield,
            }
            # Smooth continuous cyclical adjustment (w_cyc = 0 for compounders/banks/IPOs -> unchanged PEG)
            from engine.cyclical_roi import apply_cyclical_adjustment
            self.projection = apply_cyclical_adjustment(self, peg_proj)
            bull_roi = self.projection["roi"]["bull"]
            base_roi = self.projection["roi"]["base"]
            bear_roi = self.projection["roi"]["bear"]
            risk = growth_pct > 99 or curr_peg >= 2.5 or dev_sd == 0.0 or not curr_pe or curr_pe <= 0 or base_roi < 9.0

            row = {
                "Ticker": f"{self.symbol}*" if risk else self.symbol,
                "PE": round(curr_pe, 1) if curr_pe else 0,
                "FwdPE": round(fwd_pe, 1),
                "2YFwd": round(pe_2y, 1),
                "5YGrowth": f"{round(growth_pct, 1)}%",  # forward: analysts' estimate
                "Trend": _trend_str(trend[0]) if trend else "N/A",  # trailing: reported EPS
                "TrendYears": trend[1] if trend else None,  # years of EPS behind "Trend" (≤ 5)
                "PEG": round(curr_peg, 2),
                "Mean": round(mean_peg, 2),
                "Dev_SD": round(dev_sd, 2),
                "Bull": f"{round(bull_roi, 1)}%",
                "Base": f"{round(base_roi, 1)}%",
                "Bear": f"{round(bear_roi, 1)}%",
                "DivYield": f"{round(div_yield, 1)}%",  # included in Bull / Base / Bear
            }
            cyc = self.projection.get("cycle")
            if isinstance(cyc, dict) and cyc.get("regime"):
                base_sc = (self.projection.get("scenarios") or {}).get("base") if (cyc.get("w_cyc") or 0) > 0 else None
                row["Cycle"] = {
                    "regime": cyc["regime"], "phase": cyc.get("phase") or "", "w_cyc": cyc.get("w_cyc") or 0.0,
                    "m_10y": cyc.get("m_10y"), "m_ntm": cyc.get("m_ntm"),
                    "rev_vs_trend": cyc.get("rev_vs_trend"),
                    **({"market": cyc["market"]} if cyc.get("market") else {}),  # whose cycle it is, if not its own
                    "base_sc": {k: round(base_sc[k], 2) for k in ("rev_growth", "eps_growth", "net_margin", "shares", "pe")}
                    if base_sc else None,
                }
            return row
        except Exception:
            return None
