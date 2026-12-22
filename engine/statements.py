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


def row(df, *names):
    """The first of ``names`` that ``df`` lists with at least one value, as a Series (NaN kept), else None."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None
    for name in names:
        if name in df.index:
            r = df.loc[name]
            if isinstance(r, pd.DataFrame):  # a row listed twice
                r = r.iloc[0]
            if r.notna().any():
                return r
    return None


def _fcf(df):
    """Free cash flow by period, newest first, periods without it left out. Where Yahoo lists none: operating cash
    flow plus capital expenditure, which its statements show as a negative number."""
    fcf, ocf, capex = row(df, 'Free Cash Flow'), row(df, 'Operating Cash Flow'), row(df, 'Capital Expenditure')
    if ocf is not None and capex is not None:
        fcf = ocf + capex if fcf is None else fcf.fillna(ocf + capex)
    return pd.Series(dtype=float) if fcf is None else fcf.dropna().astype(float).sort_index(ascending=False)


def _sec_year(gaap, tags):
    """(period end, 12-month total) as of the newest filing under any of these XBRL tags, or None. A 10-Q gives cash
    flows from the start of the fiscal year, so: last fiscal year + this year so far - the same months a year ago."""
    best = None
    for tag in tags:
        entries = (((gaap.get(tag) or {}).get('units') or {}).get('USD')) or []
        periods = {}
        for e in sorted(entries, key=lambda e: e.get('filed') or ''):  # the latest filing wins (restatements)
            if e.get('start') and e.get('end') and e.get('val') is not None:
                periods[pd.Timestamp(e['start']), pd.Timestamp(e['end'])] = float(e['val'])
        if not periods:
            continue
        end = max(e for _, e in periods)
        start = min(s for s, e in periods if e == end)
        total, days = periods[start, end], (end - start).days
        if not 350 <= days <= 380:
            year = next((k for k in periods if 350 <= (k[1] - k[0]).days <= 380 and 0 <= (start - k[1]).days <= 5), None)
            before = next((k for k in periods if year and abs((k[0] - year[0]).days) <= 5
                           and abs((k[1] - k[0]).days - days) <= 10), None)
            if before is None:
                continue
            total += periods[year] - periods[before]
        if best is None or end > best[0]:
            best = (end, total)
    return best


def trailing_fcf(ticker, newest=True):
    """Free cash flow of the last 12 months, in the currency the company reports in: from Yahoo's 4 newest quarters,
    or from the SEC filings the engine left on the Ticker when those are a quarter ahead (NVDA for weeks after it
    reports) or Yahoo lacks a quarter (AMZN's June 2026). With neither, the last fiscal year if nothing newer is
    reported; else None. ``newest=False``: Yahoo's quarters even when the SEC is ahead, to set against its revenue.

    Not the quote's 'freeCashflow': that is an estimate of Yahoo's own, far from the statements for some of the
    largest companies (21 Dec 2026: MSFT 3.0B against 60.0B, GOOGL -1.2B against 19.7B)."""
    try:
        margin = timedelta(days=10)
        quarters = _fcf(getattr(ticker, 'quarterly_cashflow', None))
        # 4 quarter ends in a row span about 273 days: more means one is missing in between
        whole = len(quarters) >= 4 and (quarters.index[0] - quarters.index[3]).days <= 300
        sec, gaap = None, getattr(ticker, '_lynch_sec_gaap', None)
        if isinstance(gaap, dict) and (newest or not whole):
            ocf, capex = _sec_year(gaap, OCF_TAGS), _sec_year(gaap, CAPEX_TAGS)
            if ocf and capex and abs((ocf[0] - capex[0]).days) <= 5:
                sec = (ocf[0], ocf[1] - capex[1])
        if whole and not (sec and sec[0] > quarters.index[0] + margin):
            return float(quarters.iloc[:4].sum())
        years = _fcf(getattr(ticker, 'cashflow', None)) if not whole else quarters
        ends = [f.index[0] for f in (quarters, years) if len(f)]
        if not ends:
            return None
        current = max(ends) - margin  # an older figure would hide what the newest quarter says
        if sec and sec[0] >= current:
            return sec[1]
        return float(years.iloc[0]) if len(years) and years.index[0] >= current else None
    except Exception:  # Yahoo unreachable, or a statement in a shape never seen: no figure beats a wrong one
        return None
