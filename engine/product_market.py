"""Product markets whose companies go through one cycle together, for a company too young to show its own.

SNDK (spun off in 2025) has 4 fiscal years, under the 6 that ``cyclical_roi`` needs, and used to pass for a compounder
at the peak of the memory boom. MU, WDC and STX sell into the same market and have the history, so their normal margin,
growth and cycle stand in for it. The lists go by product: Yahoo's industry puts SNDK with DELL and HPQ, and guessing
from it was hardly better than calling everything a compounder (Dec 2026: right for 73-75% of 338 companies, against
71%).

A market is listed only where the others recover a member's own answer. With their long history hidden, all 8 long-listed
chip companies here got the right class, and a base ROI 6 points from the full-history one on average (14 as a
compounder). Oil and gas producers did not (16 points against 15: oil and gas are two products), so they are left out.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MARKETS = {
    "memory": ("MU", "WDC", "STX", "SNDK", "SKHY"),
    "analog chip": ("TXN", "ADI", "NXPI", "MCHP", "ON", "STM"),
}
MIN_PEERS = 2
_TTL = 24 * 3600  # seconds a company's cycle is kept: its yearly figures change once a year
_CACHE, _LOCK = {}, threading.Lock()


def market_of(symbol):
    """The product market that lists ``symbol``, or None."""
    return next((name for name, members in MARKETS.items() if symbol in members), None)


def _own_cycle(symbol):
    """One company's cycle from its own SEC filings, or None without 6 fiscal years there. ``index`` is its revenue
    in each year as a multiple of its trend."""
    from engine.cyclical_roi import MIN_YEARS, _sec_annual_revenue, compute_cycle_profile
    from engine.lynch_pin_core import LynchPinEngine
    with _LOCK:
        hit = _CACHE.get(symbol)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    for attempt in range(2):
        try:
            gaap = LynchPinEngine._fetch_companyfacts_raw(LynchPinEngine._get_cik(symbol))["facts"].get("us-gaap") or {}
            break
        except Exception:
            if attempt:
                return None  # not kept, so the next stock asks again
    out, revs = None, _sec_annual_revenue(gaap)
    if len(revs) >= MIN_YEARS:
        # Only its history is read here: the revenue and margin given are for the part that is not
        own = compute_cycle_profile(gaap, {}, revs[max(revs)], 0.1)
        if own["n_yrs"] >= MIN_YEARS:
            years = sorted(revs)
            slope, start = np.polyfit([y - years[0] for y in years], np.log([revs[y] for y in years]), 1)
            out = {k: own[k] for k in ("cyclicality", "m_10y", "sec_rev_g", "fcf_med")}
            out["index"] = {y: revs[y] / float(np.exp(start + slope * (y - years[0]))) for y in years}
    with _LOCK:
        _CACHE[symbol] = (time.time(), out)
    return out


def market_cycle(symbol):
    """The cycle of ``symbol``'s product market, as medians over its other members, or None when no market lists it or
    fewer than MIN_PEERS of them have a history. Costs one SEC download per member, once a day."""
    name = market_of(symbol)
    if name is None:
        return None
    others = [s for s in MARKETS[name] if s != symbol]
    with ThreadPoolExecutor(3) as pool:
        found = {s: own for s, own in zip(others, pool.map(_own_cycle, others)) if own}
    if len(found) < MIN_PEERS:
        return None

    def median(values):
        values = [v for v in values if v is not None]
        return float(np.median(values)) if values else None

    out = {k: median(own[k] for own in found.values()) for k in ("cyclicality", "m_10y", "sec_rev_g", "fcf_med")}
    years = {y for own in found.values() for y in own["index"]}
    out["index"] = {y: median(own["index"].get(y) for own in found.values()) for y in years}
    return {**out, "name": name, "peers": sorted(found)}
