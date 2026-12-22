import pandas as pd

from engine.statements import CASH, DEBT, EBITDA, INTEREST, _fcf, row, trailing_fcf

# Damodaran's interest coverage ratio -> synthetic rating lookup
# Source: Damodaran Online (NYU Stern) - updated thresholds for large-cap firms
# Format: (min_coverage, rating, numeric_score)
_COVERAGE_TABLE = [
    (8.50, 'AAA', 20),
    (6.50, 'AA+', 19),
    (5.50, 'AA',  18),
    (4.25, 'AA-', 17),
    (3.75, 'A+',  16),
    (3.00, 'A',   15),
    (2.50, 'A-',  14),
    (2.25, 'BBB+', 13),
    (2.00, 'BBB', 12),
    (1.75, 'BBB-', 11),
    (1.50, 'BB+', 10),
    (1.25, 'BB',   9),
    (1.00, 'BB-',  8),
    (0.80, 'B+',   7),
    (0.65, 'B',    6),
    (0.50, 'B-',   5),
    (0.35, 'CCC+', 4),
    (0.20, 'CCC',  3),
    (0.10, 'CCC-', 2),
    (0.00, 'CC',   1),
    (-999, 'D',    0),
]

# Numeric score -> rating string (for final output after adjustments)
_SCORE_TO_RATING = {s: r for (_, r, s) in _COVERAGE_TABLE}


# Interest rate assumed on the net debt of a company that reports no interest expense (AAPL and TROW fold it into
# other income): around an investment-grade coupon, so a large debt still counts against the rating. Debt that
# cash covers is left out: it could be paid off tomorrow, and is often a 0% convertible (LIF)
_ASSUMED_RATE = 0.05


def _coverage_to_score(coverage):
    """Maps interest coverage ratio to numeric score via Damodaran table."""
    for min_cov, _, score in _COVERAGE_TABLE:
        if coverage >= min_cov:
            return score
    return 0


def _notch_adjust(base_score, net_debt_ebitda, cash_debt_ratio, debt_fcf_pct):
    """Adjusts base rating ±1-2 notches based on leverage/liquidity metrics."""
    adj = 0

    # Net Debt / EBITDA adjustment
    if net_debt_ebitda is not None:
        if net_debt_ebitda < 0:       # net cash position
            adj += 2
        elif net_debt_ebitda < 1.0:
            adj += 1
        elif net_debt_ebitda > 4.0:
            adj -= 2
        elif net_debt_ebitda > 3.0:
            adj -= 1

    # Cash / Total Debt adjustment
    if cash_debt_ratio is not None:
        if cash_debt_ratio > 1.0:     # more cash than debt
            adj += 1
        elif cash_debt_ratio < 0.1:
            adj -= 1

    # Debt service as % of FCF adjustment
    if debt_fcf_pct is not None:
        if debt_fcf_pct < 15:
            adj += 1
        elif debt_fcf_pct > 80:       # infinite when there is no free cash flow to pay it from
            adj -= 2
        elif debt_fcf_pct > 50:
            adj -= 1

    return max(0, min(20, base_score + adj))


def grade_ticker(ticker_obj):
    """Assigns synthetic credit rating to a ticker based on balance sheet health.

    Uses Damodaran's interest coverage methodology as primary driver,
    adjusted by Net Debt/EBITDA, Cash/Debt ratio, and debt service/FCF.

    Args:
        ticker_obj: yfinance Ticker object (with session)

    Returns:
        dict with 'rating', 'metrics' and 'interest' ('reported', 'estimated' or 'none': what the coverage
        rests on), or None if insufficient data
    """
    try:
        bs = ticker_obj.quarterly_balance_sheet
        inc = ticker_obj.quarterly_income_stmt
        cf = ticker_obj.quarterly_cashflow

        if bs is None or bs.empty or inc is None or inc.empty:
            return None

        # The newest quarter with a full balance sheet (columns sorted newest-first): Yahoo lists a just-reported
        # one with only its share count for days to weeks, and a debt missing there is not "no debt"
        bs_cols = sorted(bs.columns, reverse=True)
        assets = row(bs, 'Total Assets')
        newest = next((c for c in bs_cols if assets is None or pd.notna(assets[c])), bs_cols[0])

        def _latest(*names):
            for n in names:
                r = row(bs, n)
                if r is not None and pd.notna(r[newest]):
                    return float(r[newest])
            return None

        def _recent(series):
            """Up to 4 non-NaN quarters within a trailing year of the newest reported quarter (drops leading
            stub-NaN columns without losing the 4th quarter, and never pulls a 5th quarter from >12 months ago)."""
            if series is None:
                return pd.Series(dtype=float)
            s = series.dropna().astype(float)
            if s.empty:
                return s
            s = s.sort_index(ascending=False)
            if isinstance(s.index, pd.DatetimeIndex):
                s = s[s.index >= s.index[0] - pd.Timedelta(days=300)]
            return s.head(4)

        def _coalesce(df, *names):
            """Combines alias rows newest-first, filling NaNs in preferred names from fallback names."""
            if not isinstance(df, pd.DataFrame) or df.empty:
                return None
            out = None
            for n in names:
                r = row(df, n)
                if r is not None:
                    out = r if out is None else out.combine_first(r)
            return out

        def _quarters(df, *names):
            """The row's values in the trailing 12 months (up to 4 newest non-NaN quarters)."""
            return _recent(_coalesce(df, *names))

        def _yearly(vals):
            """A year's flow from the 2-4 quarters reported, else None."""
            return float(vals.mean() * 4) if len(vals) >= 2 else None

        total_debt, cash = _latest(*DEBT), _latest(*CASH)

        op_income = _quarters(inc, 'Operating Income')
        if len(op_income) < 2:
            return None
        ebitda = _yearly(_quarters(inc, *EBITDA))
        # Prefer statement TTM FCF (handles OCF + CapEx, stub columns, SEC fallback for missing Yahoo quarters,
        # and annual fallback); fall back to annualizing 2-3 recent quarters when no full 12M series exists.
        fcf = trailing_fcf(ticker_obj, newest=False)
        if fcf is None and cf is not None and not cf.empty:
            fcf = _yearly(_recent(_fcf(cf)))

        # Interest: as reported, over the quarters that have both it and operating income (Yahoo can list it for
        # 2 of 4: CRM). Not reported: assumed on net debt (including for loss-makers, so indebted cash burners
        # get rated D instead of bypassing --excl-bad), never read as "no debt to service"
        interest = _quarters(inc, *INTEREST).abs()
        both = op_income.index.intersection(interest.index[interest > 0])
        if len(both) >= 2:
            basis, yearly_interest = 'reported', _yearly(interest[both])
            coverage = float(op_income[both].sum() / interest[both].sum())
        elif (total_debt or 0) > (cash or 0):
            basis, yearly_interest = 'estimated', (total_debt - (cash or 0)) * _ASSUMED_RATE
            coverage = _yearly(op_income) / yearly_interest
        elif op_income.sum() <= 0:
            return None  # losses with no net debt and no reported interest: nothing to rate (not AAA)
        else:
            basis, yearly_interest, coverage = 'none', None, 999.0  # no debt, or cash to pay it off = AAA

        # Secondary metrics
        net_debt_ebitda = None
        if total_debt is not None and cash is not None and ebitda is not None:
            net_debt = total_debt - cash
            if ebitda > 0:
                net_debt_ebitda = net_debt / ebitda
            elif net_debt > 0:  # positive net debt with zero/negative EBITDA costs two notches (not 0)
                net_debt_ebitda = float('inf')

        cash_debt_ratio = None
        if cash is not None and total_debt and total_debt > 0:
            cash_debt_ratio = cash / total_debt

        debt_fcf_pct = None
        if yearly_interest and fcf is not None:
            debt_fcf_pct = yearly_interest / fcf * 100 if fcf > 0 else float('inf')

        # Score and adjust
        base_score = _coverage_to_score(coverage)
        final_score = _notch_adjust(base_score, net_debt_ebitda, cash_debt_ratio, debt_fcf_pct)
        rating = _SCORE_TO_RATING.get(final_score, 'NR')

        reported = basis == 'reported'  # an assumed interest counts in the rating; its ratios are not shown
        return {
            'rating': rating,
            'interest': basis,
            'metrics': [
                ('IntCov', coverage if reported else None),
                ('ND/EBITDA', net_debt_ebitda if net_debt_ebitda != float('inf') else None),
                ('Cash/Debt', cash_debt_ratio),
                ('Svc/FCF%', debt_fcf_pct if reported and debt_fcf_pct != float('inf') else None),
            ]
        }
    except Exception:
        return None


def print_grader_table(tickers_data, engine_map):
    """Prints a compact balance sheet credit rating table.

    Args:
        tickers_data: list of result dicts from get_ticker_stats()
        engine_map: dict of symbol -> LynchPinEngine instances
    """
    results = {}
    for row in tickers_data:
        sym = row['Ticker'].replace('*', '')
        if sym not in engine_map:
            continue
        grade = grade_ticker(engine_map[sym].ticker)
        if grade:
            results[sym] = grade

    if not results:
        return

    col_w = 10
    lbl_w = 12

    print(f"\n{'':>{lbl_w}}", end='')
    for sym in results:
        print(f" | {sym:^{col_w}}", end='')
    print(f"\n{'':>{lbl_w}}" + "-" * (len(results) * (col_w + 3) + 1))

    # Rating row
    print(f"{'Rating':>{lbl_w}}", end='')
    for sym, g in results.items():
        print(f" | {g['rating']:^{col_w}}", end='')
    print()

    # Metric rows
    for i, (label, _) in enumerate([('IntCov', None), ('ND/EBITDA', None),
                                     ('Cash/Debt', None), ('Svc/FCF%', None)]):
        print(f"{label:>{lbl_w}}", end='')
        for sym, g in results.items():
            _, val = g['metrics'][i]
            if val is not None:
                cell = f"{val:.1f}" if abs(val) < 100 else f"{val:.0f}"
                print(f" | {cell:^{col_w}}", end='')
            else:
                print(f" | {'N/A':^{col_w}}", end='')
        print()

    print()
