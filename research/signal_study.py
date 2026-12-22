"""Has the signal that ranks the daily scans predicted returns? Method, results and limits: research/README.md.

    venv/bin/python research/fetch.py          # once
    venv/bin/python research/signal_study.py    # under a minute; --build recomputes the signals
    venv/bin/python research/signal_study.py --live   # how close the rebuilt signal is to today's real one

At every month end since 2013 the engine's own formulas (Method B2, _scenario_pegs) are run on what was known that
day: prices up to it and SEC figures *filed* before it. Only the analysts' 5Y growth estimate has no free history;
three stand-ins known at the time take its place (GROWTH)."""
import concurrent.futures as cf
import gzip
import json
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "research"))
from fetch import CACHE, LISTS, members  # noqa: E402

FIRST, HALF = "2013-01", "2019-07"       # rules are picked on the months before HALF, checked on those after
HORIZONS = (1, 3, 6, 12)
GROWTH = ("rev", "eps", "flat")          # 3Y revenue growth; the mean of 3Y revenue and EPS growth; 12% for all
MAIN = "flat"                            # its deviations are the closest to the live engine's (--live), not the best earner
MIN_G, MAX_G = 4.0, 40.0
PANEL = os.path.join(CACHE, "panel.pkl")


def _cagr(series, years=3):
    """Growth (%/yr) of a TTM series over about ``years`` up to its last point, or None."""
    end = series.index[-1]
    past = series[series.index <= end - pd.Timedelta(int(365.25 * years) - 45, unit="D")]
    if not len(past) or past.iloc[-1] <= 0 or series.iloc[-1] <= 0:
        return None
    n = (end - past.index[-1]).days / 365.25
    return ((series.iloc[-1] / past.iloc[-1]) ** (1 / n) - 1) * 100 if n < years + 1 else None


def signals(close, months, now, eps, rev, g):
    """(PEG, deviation in SD, base ROI %) at month ``now``: LynchPinEngine._reconstruct_peg_series and the ROI part
    of get_ticker_stats, on arrays. ``close``/``months``: up to 60 month-end prices ending now; ``eps``/``rev``:
    (month numbers, TTM values) as filed by now. Forward EPS is TTM EPS grown a year; it cancels out of the deviation."""
    from engine.lynch_pin_core import _eps_multiple, _growth_decay, _scenario_pegs
    ie, ir = np.searchsorted(eps[0], months, "right") - 1, np.searchsorted(rev[0], months, "right") - 1
    ok = (ie >= 0) & (ir >= 0)
    c, m, e, r = close[ok], months[ok], eps[1][ie[ok]], rev[1][ir[ok]]
    pe = c / e
    band = (pe > 3) & (pe < 300)
    c, m, e, r = c[band], m[band], e[band], r[band]
    if len(c) < 24:
        return None
    eps_now, rev_now, price = eps[1][-1], rev[1][-1], close[-1]
    k = (now - m) / 12.0
    realized = np.where(k > 0.2, ((rev_now / r) ** (1 / np.maximum(k, 0.5)) - 1) * 100, g)
    blended = np.maximum((k * realized + (5 - k) * g) / 5, 4.0)
    fwd = eps_now * (1 + g / 100)
    pegs = c / (fwd * np.sqrt(r / rev_now * e / eps_now)) / blended
    mean, sd, peg = pegs.mean(), max(pegs.std(ddof=1), 0.01), price / fwd / g
    base = _scenario_pegs(g, mean, peg, sd)[1]
    roi = ((base * g ** _growth_decay(g) * fwd * _eps_multiple(g) / price) ** 0.2 - 1) * 100
    return peg, (peg - mean) / sd, roi


def build_one(args):
    """All month ends of one company: [{month, sym, signals, later returns}]."""
    (sym, px, splits), g_live = args[:3], args[3] if len(args) > 3 else None   # g_live: today's estimate (check_live)
    from engine.lynch_pin_core import _SEC_EPS_TAGS, _SEC_EPS_UNITS, _SEC_REV_TAGS, _SEC_REV_UNITS, LynchPinEngine, _ttm_windows
    path = os.path.join(CACHE, "facts", f"{sym}.json.gz")
    if px is None or not os.path.exists(path):
        return []
    with gzip.open(path, "rt") as f:
        facts = json.load(f)
    rows = [(e["filed"], t, u, e) for t, d in facts.items() for u, es in d["units"].items() for e in es if e["filed"]]
    if not rows:
        return []
    px = px[~px.index.to_period("M").duplicated(keep="last")]
    per = px.index.to_period("M")
    num, close, total = np.array([p.year * 12 + p.month for p in per]), px["Close"].values, px["Adj Close"].values
    later = {n: v for n, v in zip(num, total)}
    out, seen, state = [], None, None
    for i, p in enumerate(per):
        if str(p) < FIRST or i < 24:
            continue
        cut = (p.end_time - pd.Timedelta(1, unit="D")).date().isoformat()   # filed before the last day of the month
        known = sum(1 for r in rows if r[0] < cut)
        if known != seen:
            seen, asof = known, {}
            for filed, t, u, e in rows:
                if filed < cut:
                    asof.setdefault(t, {"units": {}})["units"].setdefault(u, []).append(e)
            q = LynchPinEngine._parse_sec_quarterly
            eps = _ttm_windows(q(asof, _SEC_EPS_TAGS, _SEC_EPS_UNITS, splits=splits))
            rev = _ttm_windows(q(asof, _SEC_REV_TAGS, _SEC_REV_UNITS))
            state = None
            if len(eps) >= 4 and len(rev) >= 4 and eps.iloc[-1] > 0 and rev.iloc[-1] > 0:
                gr, ge = _cagr(rev), _cagr(eps)
                if gr is not None:
                    pos = eps[eps > 0]
                    arr = [(np.array([d.year * 12 + d.month for d in s.index]), s.values.astype(float))
                           for s in (pos, rev[rev > 0])]
                    clip = lambda g: float(min(max(g, MIN_G), MAX_G))  # noqa: E731
                    state = (eps.index[-1], arr, {"rev": clip(gr), "eps": clip(gr if ge is None else (gr + ge) / 2), "flat": 12.0},
                             float(eps.iloc[-1]))
        if state is None or (p.end_time - state[0]).days > 200:   # losses, or no current filing
            continue
        last, (eps_a, rev_a), growth, eps_now = state
        lo = np.searchsorted(num, num[i] - 59)
        row = {"month": str(p), "sym": sym, "ep": eps_now / close[i], "eps": eps_now}
        if g_live and i == len(per) - 1:
            s = signals(close[lo:i + 1], num[lo:i + 1], num[i], eps_a, rev_a, g_live)
            row["dev_live"] = s[1] if s else np.nan
        for g in GROWTH:
            s = signals(close[lo:i + 1], num[lo:i + 1], num[i], eps_a, rev_a, growth[g])
            if s is None:
                break
            row[f"peg_{g}"], row[f"dev_{g}"], row[f"roi_{g}"] = s
        else:
            row["mom"] = close[i] / close[i - 12] - 1
            for h in HORIZONS:
                v = later.get(num[i] + h)
                row[f"r{h}"] = (v / total[i] - 1) * 100 if v and total[i] > 0 else np.nan
            v = later.get(num[i] + 60)
            row["r60"] = ((v / total[i]) ** 0.2 - 1) * 100 if v and total[i] > 0 else np.nan   # %/yr
            out.append(row)
    return out


def build():
    prices, splits = pd.read_pickle(os.path.join(CACHE, "prices.pkl")), pd.read_pickle(os.path.join(CACHE, "splits.pkl"))
    names = list(dict.fromkeys(s for lst in LISTS for s in members(lst)))
    with cf.ProcessPoolExecutor(max(2, min(6, (os.cpu_count() or 4) - 2))) as ex:
        rows = [r for part in ex.map(build_one, [(s, prices.get(s), splits.get(s)) for s in names], chunksize=8) for r in part]
    panel = pd.DataFrame(rows)
    panel.to_pickle(PANEL)
    return panel


def block_range(x, block=12, draws=4000, seed=7):
    """5th and 95th percentile of the mean of a monthly series, resampling whole years: neighbouring months share most
    of their return window, so they are not separate evidence."""
    x = np.asarray(x, float)
    if len(x) < 2 * block:
        return np.nan, np.nan
    rng, n = np.random.default_rng(seed), int(np.ceil(len(x) / block))
    start = rng.integers(0, len(x), (draws, n))
    idx = (start[:, :, None] + np.arange(block)) % len(x)
    return tuple(np.percentile(x[idx].reshape(draws, -1)[:, :len(x)].mean(axis=1), [5, 95]))


def etf_returns():
    prices, out = pd.read_pickle(os.path.join(CACHE, "prices.pkl")), {}
    for etf in set(LISTS.values()):
        d = prices[etf]
        d = d[~d.index.to_period("M").duplicated(keep="last")]
        s = pd.Series(d["Adj Close"].values, index=d.index.to_period("M"))
        s = s.reindex(pd.period_range(s.index[0], s.index[-1], freq="M"))
        for h in HORIZONS:
            r = (s.shift(-h) / s - 1) * 100
            out[etf, h] = {str(k): v for k, v in r.items()}
    return out


def by_month(panel, names, h, pick, joined=None):
    """Monthly series: mean return of the names ``pick(group)`` returns less the mean of the whole list."""
    out = {}
    for month, g in panel[panel.sym.isin(names)].dropna(subset=[f"r{h}"]).groupby("month"):
        if joined is not None:
            g = g[[joined.get(s, "9999") <= month + "-28" for s in g.sym]]
        if len(g) < 10:
            continue
        v = pick(g)
        if v is not None:
            out[month] = v
    return pd.Series(out, dtype=float)


def ic(col, h, sign=-1):
    return lambda g: sign * g[col].rank().corr(g[f"r{h}"].rank())


def excess(col, h, n=8, frac=None, below=None, asc=True, risk=True, base=None):
    def pick(g):
        s = g
        if risk and col.startswith("dev"):   # the scan's own filter (get_ticker_stats: risk)
            v = col.split("_")[1]
            s = s[(s[f"peg_{v}"] < 2.5) & (s[f"roi_{v}"] >= 9.0)]
        if below is not None:
            s = s[s[col] <= below]
        s = s.sort_values(col, ascending=asc).head(int(np.ceil(len(g) * frac)) if frac else n)
        if len(s) < 3:
            return None
        ref = g[f"r{h}"].mean() if base is None else base.get(g.month.iloc[0], np.nan)
        return s[f"r{h}"].mean() - ref
    return pick


def line(x, unit=""):
    x = x.dropna()
    if len(x) < 24:
        return f"{'too few months':>44}"
    lo, hi = block_range(x.values)
    mark = "*" if lo > 0 or hi < 0 else " "
    return f"{x.mean():+7.2f}{unit} [{lo:+6.2f},{hi:+6.2f}]{mark} {100 * (x > 0).mean():3.0f}% of {len(x):3d} mo"


def report(panel):
    with open(os.path.join(CACHE, "sp500_joined.json")) as f:
        joined = json.load(f)
    etf, names = etf_returns(), {k: members(k) for k in LISTS}
    everyone = sorted(set(sum(names.values(), [])))
    groups = [(k, names[k], joined if k == "sp500" else None) for k in LISTS] + [("all names", everyone, None)]
    print(f"{len(panel):,} company-months, {panel.sym.nunique()} companies, {panel.month.min()} to {panel.month.max()}")
    print("[5%, 95%] from resampling whole years; * = the range leaves out zero\n")
    halves = (("all", "0000", "9999"), ("first half", "0000", HALF), ("second half", HALF, "9999"))
    cut = lambda s, a, b: s[(s.index >= a) & (s.index < b)]  # noqa: E731
    print("== Rank correlation of cheapness (low deviation) with the return after it")
    for h in (3, 12):
        for g in GROWTH:
            print(f"  {h:2d} mo, growth={g:4}  " + "  ".join(f"{n}: {line(by_month(panel, m, h, ic(f'dev_{g}', h), j))}"
                                                            for n, m, j in groups if n in ("sp500", "all names")))
    peek = {(m, y): e for m, y, e in zip(panel.month, panel.sym, panel.eps)}
    ahead = [peek.get((str(pd.Period(m) + 12), y), np.nan) / e - 1 for m, y, e in zip(panel.month, panel.sym, panel.eps)]
    cheat = panel.assign(ahead=ahead).dropna(subset=["ahead"])
    print(f"  can the test find a signal? Next year's EPS growth, which nobody knew: 12 mo, all names {line(by_month(cheat, everyone, 12, ic('ahead', 12, sign=1)))}")
    for h in (3, 12):
        print(f"\n== Top 8 by deviation, the scan's rule: return over {h} months less the list's average (points)")
        for n, m, j in groups:
            s = by_month(panel, m, h, excess(f"dev_{MAIN}", h), j)
            print(f"  {n:11}" + " | ".join(f"{line(cut(s, a, b))}" for _, a, b in halves))
        print("   ... less the matching ETF")
        for n, m, j in groups[:-1]:
            print(f"  {n:11}" + " | ".join(line(cut(by_month(panel, m, h, excess(f"dev_{MAIN}", h, base=etf[LISTS[n], h]), j), a, b)) for _, a, b in halves))
    print("\n== Which signal? Cheapest / best fifth less the list's average, 12 months, S&P 500 members | all names")
    tests = (("deviation", f"dev_{MAIN}", True), ("PEG", "peg_rev", True), ("base ROI", "roi_rev", False),
             ("earnings yield", "ep", False), ("12-mo loser", "mom", True), ("12-mo winner", "mom", False))
    for label, col, asc in tests:
        print(f"  {label:15}" + " | ".join(" ".join(line(cut(by_month(panel, m, 12, excess(col, 12, frac=.2, asc=asc, risk=False), j), a, b))
                                                     for _, a, b in halves) for n, m, j in groups if n in ("sp500", "all names")))
    print("\n== How cheap? Mean 12-month return less the list's average, by deviation, all names")
    p = panel.dropna(subset=["r12"]).copy()
    p["x"] = p.r12 - p.groupby("month").r12.transform("mean")
    dev = f"dev_{MAIN}"
    bins = pd.cut(p[dev], [-99, -2, -1.5, -1, -.5, 0, .5, 1, 99])
    for b, g in p.groupby(bins, observed=True):
        s = g.groupby("month").x.mean()
        print(f"  {str(b):14} {len(g):6,} " + " | ".join(line(cut(s, a, b2)) for _, a, b2 in halves))
    print("\n== Cheap (deviation -1 or lower) and rising or falling over the past year: 12 months less the list's average, all names")
    for label, side in (("rising", p[(p[dev] <= -1) & (p.mom > 0)]), ("falling", p[(p[dev] <= -1) & (p.mom <= 0)])):
        s = side.groupby("month").x.agg(["mean", "size"])
        s = s[s["size"] >= 3]["mean"]
        print(f"  {label:8} {len(side):6,} " + " | ".join(line(cut(s, a, b)) for _, a, b in halves))
    print("\n== The base ROI (no dividends) against the 5 years that followed (%/yr, dividends included), all names")
    p = panel.dropna(subset=["r60"])
    for b, g in p.groupby(pd.cut(p.roi_rev, [-99, 0, 5, 10, 15, 20, 30, 99]), observed=True):
        print(f"  projected {str(b):14} {len(g):6,}  median projected {g.roi_rev.median():+6.1f}  median actual {g.r60.median():+6.1f}"
              f"  reached the projection {100 * (g.r60 >= g.roi_rev).mean():3.0f}%")
    print("  any stock, whatever the projection: " + ", ".join(f"{x}%/yr or more {100 * (p.r60 >= x).mean():.0f}%" for x in (10, 15, 20, 25, 30, 40)))
    s = by_month(panel, everyone, 60, ic("roi_rev", 60, sign=1))
    print(f"  rank correlation of projected with actual, by month: mean {s.mean():+.2f}, {len(s)} months (about {len(s) / 60:.0f} separate 5-year periods)")


def compare_sorts(panel):
    """The scan's filter, then the top 8 by projected ROI against the top 8 by deviation, on the same months."""
    with open(os.path.join(CACHE, "sp500_joined.json")) as f:
        joined = json.load(f)
    names = {k: members(k) for k in LISTS}
    groups = [(k, names[k], joined if k == "sp500" else None) for k in LISTS] + [("all names", sorted(set(sum(names.values(), []))), None)]
    halves = (("0000", "9999"), ("0000", HALF), (HALF, "9999"))

    def top(col, g_, h, asc):
        def pick(g):
            s = g[(g[f"peg_{g_}"] < 2.5) & (g[f"roi_{g_}"] >= 9.0)].sort_values(f"{col}_{g_}", ascending=asc).head(8)
            return None if len(s) < 3 else s[f"r{h}"].mean() - g[f"r{h}"].mean()
        return pick
    for h in (3, 12, 60):
        for g_ in GROWTH:
            print(f"\n== {h} months{' (%/yr)' if h == 60 else ''}, growth={g_}: top 8 by ROI less the list | less the top 8 by deviation (all, first half, second half)")
            for n, m, j in groups:
                roi, dev = by_month(panel, m, h, top("roi", g_, h, False), j), by_month(panel, m, h, top("dev", g_, h, True), j)
                gap = (roi - dev).dropna()
                print(f"  {n:11}{line(roi)}  worst {roi.min():+.0f} | " + " ".join(line(gap[(gap.index >= a) & (gap.index < b)]) for a, b in halves))


def check_live(lists=("nasdaq_100", "smh")):
    """Runs today's real engine on two lists and compares its deviation with the rebuilt one, first with the engine's
    own growth estimate (is the rebuild right?), then with the stand-ins (how close does the test get?)."""
    path = os.path.join(CACHE, "live.pkl")
    if os.path.exists(path):
        live = pd.read_pickle(path)
    else:
        from engine.lynch_pin_core import LynchPinEngine

        def one(sym):
            try:
                r = LynchPinEngine(sym).get_ticker_stats()
                return r and {"sym": sym, "dev": r["Dev_SD"], "peg": r["PEG"], "g": float(r["5YGrowth"].rstrip("%")),
                              "roi": float(r["Base"].rstrip("%")), "flag": r["Ticker"].endswith("*")}
            except Exception:
                return None
        with cf.ThreadPoolExecutor(4) as ex:
            live = pd.DataFrame([r for r in ex.map(one, sorted(set(sum((members(x) for x in lists), [])))) if r])
        live.to_pickle(path)
    prices, splits = pd.read_pickle(os.path.join(CACHE, "prices.pkl")), pd.read_pickle(os.path.join(CACHE, "splits.pkl"))
    rows = []
    for r in live.to_dict("records"):
        last = build_one((r["sym"], prices.get(r["sym"]), splits.get(r["sym"]), r["g"]))
        if last:
            rows.append(dict(r, **last[-1]))
    d = pd.DataFrame(rows)
    d = d[d.month == d.month.max()]
    print(f"{len(live)} live names, {len(d)} also rebuilt; live deviation: median {live.dev.median():+.2f}, {100 * (live.dev > 1).mean():.0f}% above +1")
    for col in ("dev_live",) + tuple(f"dev_{g}" for g in GROWTH):
        both = d.dropna(subset=[col])
        top = lambda c: set(both.nsmallest(20, c).sym)  # noqa: E731
        print(f"  {col:9} rank correlation {both.dev.rank().corr(both[col].rank()):+.2f}, median gap {(both[col] - both.dev).abs().median():.2f} SD, "
              f"{len(top('dev') & top(col))} of the 20 cheapest in common, median {both[col].median():+.2f}")
    return d


if __name__ == "__main__":
    if "--sorts" in sys.argv:
        compare_sorts(pd.read_pickle(PANEL))
        sys.exit()
    if "--live" in sys.argv:
        check_live()
        sys.exit()
    report(build() if "--build" in sys.argv or not os.path.exists(PANEL) else pd.read_pickle(PANEL))
