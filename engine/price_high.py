"""How far a stock is below its all-time high, for the scan posts and their first chart, and whether a scan's
index is in a correction, when the scan also ranks by that drop."""
import math

import yfinance as yf

from engine.lynch_pin_core import GLOBAL_SESSION

SELL_OFF = -10.0  # an index this far (%) below its high, or further, triggers correction mode


def index_drop(symbol):
    """% the index ETF last closed below its highest total-return close (dividends and splits adjusted), 0 or
    negative; None when Yahoo has no answer. Total-return closes prevent high-dividend ETFs (SCHD) from falsely
    triggering correction mode on dividend payouts while flat, and whenever total-return close is <= -10%, raw
    price vs intraday ATH is guaranteed to be <= -10% as well."""
    for _ in range(2):
        try:
            close = yf.download(symbol, period="max", interval="1d", auto_adjust=True, progress=False,
                                session=GLOBAL_SESSION)["Close"]
            close = (close.iloc[:, 0] if hasattr(close, "columns") else close).dropna()
            high = float(close.max())
            last = float(close.iloc[-1])
            if math.isfinite(high) and high > 0 and math.isfinite(last) and last > 0:
                return (last / high - 1) * 100
        except Exception as e:  # without an answer the scan ranks as in any normal market
            print(f"  ⚠️ No {symbol} history ({type(e).__name__}: {e})")
    return None


def drops_from_high(symbols, prices=None):
    """{symbol: % below its all-time high, 0 or negative}; a symbol without data is left out.

    The high is the highest daily high Yahoo has, adjusted for splits but not for dividends: the one a price
    chart shows. ``prices`` are the prices the scan valued the stocks at; without one, the last close counts."""
    out, left = {}, list(dict.fromkeys(symbols))
    for _ in range(2):  # a second try for what Yahoo did not send the first time
        if not left:
            break
        try:
            data = yf.download(left, period="max", interval="1d", auto_adjust=False, progress=False,
                               threads=4, group_by="ticker", session=GLOBAL_SESSION)
        except Exception as e:  # a nicety: never lose the thread over it
            print(f"  ⚠️ No all-time highs ({type(e).__name__}: {e})")
            continue
        for s in left:
            try:
                high, last = float(data[s]["High"].max()), float(data[s]["Close"].dropna().iloc[-1])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            cand = (prices or {}).get(s)
            price = float(cand) if isinstance(cand, (int, float)) and math.isfinite(cand) and cand > 0 else last
            if not (math.isfinite(price) and price > 0 and math.isfinite(high) and high > 0):
                continue
            high = max(high, price)  # today's price can be the new high
            out[s] = (price / high - 1) * 100
        left = [s for s in left if s not in out]
    return out
