"""Rows of Yahoo's financial statements, under every name Yahoo has listed them.

On 2026-12-08 Yahoo's statements stopped listing 'Total Revenue' and 'EBITDA' (the EPS and share-count rows went
too). Code that asked for the one name found nothing and went on without it: the fundamental growth cap and the
net debt / EBITDA notch switched off for every ticker, with no error. Ask for a row here, by all its names.
"""
import pandas as pd

REVENUE = ('Total Revenue', 'Operating Revenue')
EBITDA = ('EBITDA', 'Normalized EBITDA')
INTEREST = ('Interest Expense', 'Interest Expense Non Operating')
CASH = ('Cash And Cash Equivalents', 'Cash Cash Equivalents And Short Term Investments')
DEBT = ('Total Debt', 'Long Term Debt', 'Long Term Debt And Capital Lease Obligation')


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
