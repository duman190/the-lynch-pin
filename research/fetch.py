"""Downloads what signal_test.py needs, once, to ~/.cache/lynchpin-research (or $LYNCH_RESEARCH_CACHE), outside the
repo: monthly prices since 2008 and each company's EPS / revenue facts from the SEC with their filing dates.

    venv/bin/python research/fetch.py          # about 3-5 minutes the first time; a rerun gets only what is missing

At most 4 requests at a time: Yahoo and the SEC both answer 401 / 429 to anything pushier."""
import concurrent.futures as cf
import gzip
import json
import os
import sys
import time

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
CACHE = os.environ.get("LYNCH_RESEARCH_CACHE") or os.path.expanduser("~/.cache/lynchpin-research")
LISTS = {"smh": "SMH", "igv": "IGV", "nasdaq_100": "QQQ", "schd": "SCHD", "fintwit_100": "SPY", "sp500": "SPY"}
START = "2008-01-01"


def members(name):
    with open(os.path.join(ROOT, "database", f"{name}.txt")) as f:
        rows = [ln.split(",")[0].strip().upper().replace(".", "-") for ln in f]
    return list(dict.fromkeys(s for s in rows if s and not s.startswith("#")))


def fetch_prices(symbols):
    import yfinance as yf
    path = os.path.join(CACHE, "prices.pkl")
    have = pd.read_pickle(path) if os.path.exists(path) else {}
    todo = [s for s in symbols if s not in have]
    for i in range(0, len(todo), 60):
        part = todo[i:i + 60]
        df = yf.download(part, start=START, interval="1mo", auto_adjust=False, actions=True, progress=False,
                         threads=4, group_by="ticker")
        for s in part:
            if s in df.columns.get_level_values(0):
                d = df[s].reindex(columns=["Close", "Adj Close", "Stock Splits"]).dropna(subset=["Close"])
                if len(d) > 12:
                    d.index = d.index.tz_localize(None) if d.index.tz is not None else d.index
                    have[s] = d
        pd.to_pickle(have, path)
        print(f"  prices {len(have)}/{len(symbols)}", flush=True)
        time.sleep(1)


def fetch_facts(symbols):
    from engine.lynch_pin_core import _SEC_EPS_TAGS, _SEC_REV_TAGS, LynchPinEngine
    folder = os.path.join(CACHE, "facts")
    os.makedirs(folder, exist_ok=True)

    def one(sym):
        path = os.path.join(folder, f"{sym}.json.gz")
        if os.path.exists(path):
            return "kept"
        cik = LynchPinEngine._get_cik(sym)
        if not cik:
            return "no CIK"
        for wait in (0, 5, 20):
            time.sleep(wait)
            try:
                gaap = (LynchPinEngine._fetch_companyfacts_raw(cik).get("facts") or {}).get("us-gaap") or {}
                break
            except Exception:
                continue
        else:
            return "failed"
        keep = ("start", "end", "val", "filed", "form")
        slim = {t: {"units": {u: [{k: e.get(k) for k in keep} for e in es if e.get("form") in ("10-Q", "10-K")]
                              for u, es in gaap[t]["units"].items()}} for t in _SEC_EPS_TAGS + _SEC_REV_TAGS if t in gaap}
        with gzip.open(path, "wt") as f:
            json.dump(slim, f)
        return "new" if slim else "no us-gaap facts"

    LynchPinEngine._get_cik("MSFT")  # loads the ticker map once, before the threads
    tally = {}
    with cf.ThreadPoolExecutor(4) as ex:
        for n, r in enumerate(ex.map(one, symbols), 1):
            tally[r] = tally.get(r, 0) + 1
            if n % 100 == 0:
                print(f"  facts {n}/{len(symbols)} {tally}", flush=True)
    print("  facts", tally)


def fetch_splits():
    """Exact split dates for the names that had any: monthly prices only give the month, and a filing made a week
    before a split must be adjusted for it, one made a week after must not."""
    from types import SimpleNamespace

    import yfinance as yf
    from engine.lynch_pin_core import GLOBAL_SESSION, LynchPinEngine
    path = os.path.join(CACHE, "splits.pkl")
    have = pd.read_pickle(path) if os.path.exists(path) else {}
    prices = pd.read_pickle(os.path.join(CACHE, "prices.pkl"))
    todo = [s for s, d in prices.items() if (d["Stock Splits"].fillna(0) != 0).any() and s not in have]

    def one(sym):
        return sym, LynchPinEngine._get_splits(SimpleNamespace(ticker=yf.Ticker(sym, session=GLOBAL_SESSION)))
    with cf.ThreadPoolExecutor(4) as ex:
        have.update((s, r) for s, r in ex.map(one, todo) if len(r))
    pd.to_pickle(have, path)
    print(f"  splits {len(have)}, asked {len(todo)}")


def fetch_joined():
    """When each S&P 500 company joined, from Wikipedia: a name counts for the index only from that day on."""
    import io

    import requests
    path = os.path.join(CACHE, "sp500_joined.json")
    if os.path.exists(path):
        return
    html = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", timeout=30,
                        headers={"User-Agent": "Mozilla/5.0 (research script)"}).text
    t = pd.read_html(io.StringIO(html))[0]
    joined = {str(s).replace(".", "-"): str(d)[:10] for s, d in zip(t["Symbol"], t["Date added"])}
    with open(path, "w") as f:
        json.dump(joined, f)
    print(f"  S&P 500 joining dates {len(joined)}")


if __name__ == "__main__":
    os.makedirs(CACHE, exist_ok=True)
    names = list(dict.fromkeys(s for lst in LISTS for s in members(lst)))
    print(len(names), "names ->", CACHE, flush=True)
    with cf.ThreadPoolExecutor(2) as both:
        jobs = [both.submit(fetch_prices, names + sorted(set(LISTS.values()))), both.submit(fetch_facts, names)]
        for j in jobs:
            j.result()
    fetch_splits()
    fetch_joined()
