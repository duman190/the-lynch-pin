"""Rows of Yahoo's financial statements, under every name Yahoo has listed them.

On 2026-12-08 Yahoo's statements stopped listing 'Total Revenue' and 'EBITDA' (the EPS and share-count rows went
too). Code that asked for the one name found nothing and went on without it: the fundamental growth cap and the
net debt / EBITDA notch switched off for every ticker, with no error. Ask for a row here, by all its names.
"""
from datetime import timedelta

import pandas as pd

REVENUE = ('Total Revenue', 'Operating Revenue')
EBITDA = ('EBITDA', 'Normalized EBITDA')
INTEREST = ('Interest Expense', 'Interest Expense Non Operating')
CASH = ('Cash And Cash Equivalents', 'Cash Cash Equivalents And Short Term Investments')
DEBT = ('Total Debt', 'Long Term Debt', 'Long Term Debt And Capital Lease Obligation')
# The same flows in the SEC filings (XBRL us-gaap; capex is a positive number there)
OCF_TAGS = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
CAPEX_TAGS = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
)
SHARES_TAGS = (
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "CommonStockSharesOutstanding",
)


_SEC_FORMS = frozenset(("10-Q", "10-K", "10-Q/A", "10-K/A"))
_SEC_ANNUAL_FORMS = frozenset(("10-K", "10-K/A"))


def row(df, *names):
    """Coalesces ``names`` in ``df`` in priority order (first non-NaN value per column, preserving column order),
    as a Series (NaN kept where no alias has a value), else None when none of ``names`` has any value."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None
    out = None
    for name in names:
        if name in df.index:
            r = df.loc[name]
            if isinstance(r, pd.DataFrame):  # a row listed twice
                r = r.iloc[0]
            if r.notna().any():
                out = r if out is None else out.fillna(r)
    return out


def _fcf(df):
    """Free cash flow by period, newest first, periods without it left out. Where Yahoo lists none: operating cash
    flow plus capital expenditure, which its statements show as a negative number."""
    fcf, ocf, capex = row(df, 'Free Cash Flow'), row(df, 'Operating Cash Flow'), row(df, 'Capital Expenditure')
    if ocf is not None and capex is not None:
        fcf = ocf + capex if fcf is None else fcf.fillna(ocf + capex)
    return pd.Series(dtype=float) if fcf is None else fcf.dropna().astype(float).sort_index(ascending=False)


def _stmt(ticker, attr):
    """Reads a statement attribute off ``ticker`` safely (returns None on Yahoo 429/errors)."""
    try:
        return getattr(ticker, attr, None)
    except Exception:
        return None


def _sec_year(gaap, tags, currency='USD'):
    """(period end, 12-month total) as of the newest 10-Q/10-K filing under any of these XBRL tags in
    ``currency``, or None. A 10-Q gives cash flows from the start of the fiscal year, so: last fiscal year
    + this year so far - the same months a year ago."""
    best = None
    for tag in tags:
        entries = (((gaap.get(tag) or {}).get('units') or {}).get(currency)) or []
        periods = {}
        for e in sorted(entries, key=lambda e: e.get('filed') or ''):  # the latest filing wins (restatements)
            if (e.get('form') in _SEC_FORMS and e.get('start') and e.get('end')
                    and e.get('val') is not None):
                start, end = pd.Timestamp(e['start']), pd.Timestamp(e['end'])
                if 0 < (end - start).days <= 385:  # ignore multi-year cumulative spans (2Y/3Y)
                    periods[start, end] = float(e['val'])
        if not periods:
            continue
        end = max(e for _, e in periods)
        start = min(s for s, e in periods if e == end)
        total, days = periods[start, end], (end - start).days
        if not 340 <= days <= 385:
            year = next((k for k in periods if 340 <= (k[1] - k[0]).days <= 385
                         and 0 <= (start - k[1]).days <= 5), None)
            before = next((k for k in periods if year and abs((k[0] - year[0]).days) <= 5
                           and abs((k[1] - k[0]).days - days) <= 10), None)
            if before is None:
                continue
            total += periods[year] - periods[before]
        if best is None or end > best[0]:
            best = (end, total)
    return best


def trailing_fcf(ticker, newest=True, currency=None, as_of=None):
    """Free cash flow of the last 12 months, in the currency the company reports in: from Yahoo's 4 newest quarters,
    or from the SEC filings the engine left on the Ticker when those are a quarter ahead (NVDA for weeks after it
    reports), Yahoo lacks a quarter (AMZN's June 2026), or Yahoo's cash flow statements are unavailable. With
    neither, the last fiscal year if nothing newer is reported; else None. ``newest=False``: Yahoo's quarters even
    when the SEC is ahead, to set against its revenue. ``currency``: SEC unit currency to match the company's
    reporting currency (defaults to ``'USD'``). ``as_of``: when set, requires the 12-month period end to match
    within 20 days (prevents dividing mismatched periods in the cyclical model).

    Not the quote's 'freeCashflow': that is an estimate of Yahoo's own, far from the statements for some of the
    largest companies (21 Dec 2026: MSFT 3.0B against 60.0B, GOOGL -1.2B against 19.7B)."""
    try:
        margin = timedelta(days=10)
        match_tol = timedelta(days=20)
        target = pd.Timestamp(as_of) if as_of is not None else None
        if target is not None and target.tzinfo is not None:
            target = target.tz_localize(None)
        quarters = _fcf(_stmt(ticker, 'quarterly_cashflow'))
        if target is not None and len(quarters):
            quarters = quarters[quarters.index <= target + match_tol]
        # 4 quarter ends in a row span about 273 days: more means one is missing in between
        whole = len(quarters) >= 4 and (quarters.index[0] - quarters.index[3]).days <= 300
        if target is not None and whole and abs((quarters.index[0] - target).days) > match_tol.days:
            whole = False
        sec, gaap = None, _stmt(ticker, '_lynch_sec_gaap')
        if isinstance(gaap, dict) and (newest or not whole):
            sec_cur = currency if isinstance(currency, str) and currency else None
            if sec_cur is None:
                fin_cur = _stmt(ticker, '_lynch_fin_currency')
                sec_cur = fin_cur if isinstance(fin_cur, str) and fin_cur else 'USD'
            ocf, capex = _sec_year(gaap, OCF_TAGS, sec_cur), _sec_year(gaap, CAPEX_TAGS, sec_cur)
            if ocf and capex and abs((ocf[0] - capex[0]).days) <= 5:
                if target is None or abs((ocf[0] - target).days) <= match_tol.days:
                    sec = (ocf[0], ocf[1] - capex[1])
        if whole and not (sec and sec[0] > quarters.index[0] + margin):
            return float(quarters.iloc[:4].sum())
        years = _fcf(_stmt(ticker, 'cashflow')) if not whole else quarters
        if target is not None and len(years):
            years = years[abs(years.index - target) <= match_tol]
        ends = [f.index[0] for f in (quarters, years) if len(f)]
        if not ends:
            return sec[1] if sec else None
        current = max(ends) - margin  # an older figure would hide what the newest quarter says
        if sec and sec[0] >= current:
            return sec[1]
        if target is not None:
            return float(years.iloc[0]) if len(years) else None
        return float(years.iloc[0]) if len(years) and years.index[0] >= current else None
    except Exception:  # Yahoo unreachable, or a statement in a shape never seen: no figure beats a wrong one
        return None


def annual_shares(ticker, years=5, splits=None):
    """Split-adjusted annual share count Series (oldest first, last ``years`` fiscal years) from SEC 10-K/10-K/A
    filings left on ``ticker._lynch_sec_gaap``, or None when fewer than 2 fiscal years exist.

    Used when Yahoo omits 'Diluted Average Shares' / 'Ordinary Shares Number' (dropped Dec 2026). Pre-split
    filings are multiplied by real splits (r >= 1.5 or r <= 1/1.5; spin-offs excluded) strictly after the filing
    date, putting all years on today's share basis without firing any network request."""
    try:
        gaap = _stmt(ticker, '_lynch_sec_gaap')
        if not isinstance(gaap, dict):
            return None
        sp = splits if isinstance(splits, pd.Series) else _stmt(ticker, '_lynch_splits')
        real = ([(d, r) for d, r in sp.items() if r >= 1.5 or r <= 1 / 1.5]
                if isinstance(sp, pd.Series) and not sp.empty else [])

        def _adjust(seen):
            out = {}
            for end, (val, filed) in sorted(seen.items())[-years:]:
                f, ft = 1.0, pd.Timestamp(filed)
                for d, r in real:
                    if d > ft:
                        f *= r
                out[end] = val * f
            return pd.Series(out, dtype=float).sort_index() if len(out) >= 2 else None

        # Primary: fiscal-year diluted weighted-average shares (duration 335-390d)
        entries = (((gaap.get(SHARES_TAGS[0]) or {}).get('units') or {}).get('shares')) or []
        seen = {}
        for e in entries:
            if (e.get('form') not in _SEC_ANNUAL_FORMS or not e.get('start') or not e.get('end')
                    or not e.get('filed') or e.get('val') is None):
                continue
            val = float(e['val'])
            if val <= 0:
                continue
            start, end = pd.Timestamp(e['start']), pd.Timestamp(e['end'])
            if 335 <= (end - start).days <= 390:
                if end not in seen or e['filed'] > seen[end][1]:
                    seen[end] = (val, e['filed'])
        res = _adjust(seen)
        if res is not None:
            return res

        # Fallback: balance-sheet shares outstanding (instant fact, latest filing per calendar year)
        entries = (((gaap.get(SHARES_TAGS[1]) or {}).get('units') or {}).get('shares')) or []
        by_yr = {}  # yr -> (end, val, filed)
        for e in entries:
            if e.get('form') not in _SEC_ANNUAL_FORMS or not e.get('end') or not e.get('filed') or e.get('val') is None:
                continue
            val = float(e['val'])
            if val <= 0:
                continue
            end = pd.Timestamp(e['end'])
            prev = by_yr.get(end.year)
            if prev is None or e['filed'] > prev[2]:
                by_yr[end.year] = (end, val, e['filed'])
        return _adjust({end: (val, filed) for end, val, filed in by_yr.values()})
    except Exception:
        return None
