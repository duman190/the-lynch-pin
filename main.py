import os
# Before anything imports scipy: its OpenBLAS otherwise starts a thread per core for the edge backtest's tiny KDE
# solves (13x the CPU, twice the time, same numbers). ui/workers.py does this for the portal; a value set by hand wins.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
import argparse
import math
import pandas as pd
import re
import shutil
import sys
import time
from datetime import date
from engine import scan_health
from engine.growth_estimator import is_stand_in
from engine.lynch_pin_core import LynchPinEngine, MODEL_VERSION
from engine.income_statement_grader import print_grader_table, grade_ticker
from engine.balance_sheet_grader import print_grader_table as print_bs_table, grade_ticker as grade_bs_ticker
from engine.ai_research import LynchPinResearcher
from engine.price_high import SELL_OFF, drops_from_high, index_drop
from engine.technical_timing import analyze as analyze_technicals, backtest_edge
from engine.statements import trailing_fcf
from engine.portfolio import parse_portfolio_file, compute_weights, weighted_metrics, format_weighted_summary
from graphics.visualizer import LynchPinVisualizer
from social.x_publisher import XPublisher, strip_cashtags
from social.threads_publisher import MAX_CHARS as THREADS_MAX, ThreadsPublisher
from social.scan_archive import (SCAN_DIR, add_since_line, ai_ticker_narrative, last_picks, save_scan, scan_kind,
                                 since_line, split_ai_overviews)

IDX_MAP = {
    "mag7": "MAGS", "mags": "MAGS",
    "nasdaq": "QQQ", "qqq": "QQQ",
    "schd": "SCHD", "smh": "SMH", "igv": "IGV",
}

IDX_DISPLAY = {
    "MAGS": "Magnificent 7",
    "QQQ": "Nasdaq 100",
    "SCHD": "Dow Jones Dividend 100",
    "SMH": "Semiconductor sector",
    "IGV": "Software sector",
    "SPY": "S&P 500",
}


def _resolve_idx_name(args):
    """Benchmark index symbol for the current run (SPY for weekly/portfolio)."""
    if args.weekly or getattr(args, 'portfolio', None):
        return "SPY"
    src_stem = os.path.basename(args.src).lower().replace('.txt', '')
    return next((v for k, v in IDX_MAP.items() if k in src_stem), "SPY")


def _extract_price(info):
    """Current share price from a yfinance info dict (None if unavailable)."""
    for key in ('currentPrice', 'regularMarketPrice', 'previousClose'):
        v = info.get(key) if info else None
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def _pick_numbers(df, prices):
    """{ticker: the numbers a later scan compares with (scan_archive.since_line)}; what is missing is left out."""
    out = {}
    for r in df.to_dict('records'):
        sym = r['Ticker'].replace('*', '')
        nums = {"price": prices.get(sym), "peg": r.get('PEG'), "dev": r.get('Dev_SD'),
                "base_roi": str(r.get('Base')).rstrip('%'), "growth": str(r.get('5YGrowth')).rstrip('%')}
        out[sym] = {}
        for k, v in nums.items():
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(v):
                out[sym][k] = round(v, 4)
    return out


def _since_lines(picks, engines, root=SCAN_DIR):
    """{ticker: "🔁 Since Dec 14: ..."} for the picks an earlier scan posted in the last 7 days."""
    lines = {}
    try:
        before = last_picks(root)
        for sym, pick in picks.items():
            prev = before.get(sym)
            if not prev:
                continue
            splits = engines[sym]._get_splits() if sym in engines else None
            split = splits is not None and len(splits) > 0 and splits.index[-1].date() >= prev["date"]
            lines[sym] = since_line(pick, prev, MODEL_VERSION, split)
    except Exception as e:  # a nicety: never lose the thread over it
        print(f"  ⚠️ No 'since last time' lines ({type(e).__name__}: {e})")
    return {s: line for s, line in lines.items() if line}


NUM_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


def _pick_emoji(i):
    return NUM_EMOJIS[i] if i < len(NUM_EMOJIS) else f"{i + 1}."


def _pick_line(i, row, drop=None):
    """A pick's line in the main X post; ``drop`` is its % below the all-time high (None: not known)."""
    high = "" if drop is None else ", at ATH" if round(drop) == 0 else f", {round(drop)}% from ATH"
    return (f"{_pick_emoji(i)} {row['Ticker'].replace('*', '')}: PEG {row['PEG']:.1f} ({row['Dev_SD']:.1f}SD{high})"
            f"| 🎯ROI:{row['Base']}\n")


def _bare(df):
    """The frame's tickers without the risk flag."""
    return df['Ticker'].str.replace('*', '', regex=False)


def _rank_picks(df, drops, universe=None):
    """The scan's order, best first: the lowest PEG deviation. When the scan's index is in a correction ``drops``
    ({ticker: % below its all-time high}) is given, and the score is half the rank by deviation, half the rank by
    drop. Ranks, not the values, so one extreme drop cannot carry a stock; a stock without a drop counts as average.

    ``universe`` (the full filtered frame before ``--top N``): when re-ranking top picks after FMP enrichment,
    percentile ranks stay anchored to the full universe (with the enriched rows' updated ``Dev_SD`` substituted in)
    so unchanged picks keep their exact order and enriched moves are judged against the whole list."""
    if not drops or df.empty:
        return df.sort_values(by='Dev_SD', ascending=True, kind='mergesort')
    bare = _bare(df)
    if universe is None:
        dev_rank = df['Dev_SD'].rank(pct=True)
        drop_rank = bare.map(drops).rank(pct=True).fillna(0.5)
    else:
        ref = universe.assign(_sym=_bare(universe)).drop_duplicates(subset='_sym', keep='first')
        updated = dict(zip(bare, df['Dev_SD']))
        ref_dev = ref['_sym'].map(updated).fillna(ref['Dev_SD'])
        dev_map = dict(zip(ref['_sym'], ref_dev.rank(pct=True)))
        drop_map = dict(zip(ref['_sym'], ref['_sym'].map(drops).rank(pct=True).fillna(0.5)))
        dev_rank = bare.map(dev_map).fillna(df['Dev_SD'].rank(pct=True))
        drop_rank = bare.map(drop_map).fillna(0.5)
    score = 0.5 * dev_rank + 0.5 * drop_rank
    return df.assign(_score=score).sort_values(by=['_score', 'Dev_SD'], kind='mergesort').drop(columns='_score')


def _sell_off_drops(df, idx_name, prices):
    """``(the index's drop, {symbol: drop})`` when the scan's own index is in a correction; ``(None, {})`` when it
    is not, when ``df`` is empty, or when Yahoo does not have the highs of nearly all the stocks."""
    if df.empty:
        return None, {}
    drop = index_drop(idx_name)
    if drop is None:
        return None, {}
    where = f"{idx_name} closed {abs(drop):.1f}% below its high"
    if drop > SELL_OFF:
        print(f"\n📈 {where}, no correction: ranking by PEG deviation")
        return None, {}
    drops = drops_from_high([*_bare(df), idx_name], prices)
    known = sum(s in drops for s in _bare(df))
    if known < 0.8 * len(df):
        print(f"\n⚠️ {where}, but only {known} of {len(df)} all-time highs: ranking by PEG deviation")
        return None, {}
    print(f"\n📉 {where}, correction mode: ranking half by PEG deviation, half by drop from the all-time high")
    return drops.get(idx_name, drop), drops  # the number in the first chart


def _threads_main(title, sentiment, df, drops, sell_off=None, idx_name="SPY"):
    """The main Threads post: one short row per pick. Threads cuts a post at THREADS_MAX characters, which used
    to cost the last picks, so the 🤖 line is shortened instead (or left out when little of it would stay)."""
    picks = "" if sell_off is None else (f"📉 Correction mode ({idx_name} -{abs(sell_off):.0f}%): "
                                         "ranked half by PEG SD, half by drop\n\n")
    picks += f"Top {len(df)} GARP deals: PEG | {'from ATH | ' if drops else ''}🎯ROI\n\n"
    for i, r in enumerate(df.to_dict('records')):
        drop = drops.get(r['Ticker'].replace('*', ''))
        high = "" if not drops else "n/a | " if drop is None else f"{round(drop)}% | "
        picks += f"{_pick_emoji(i)} {r['Ticker'].replace('*', '')}: {r['PEG']:.1f} | {high}🎯{r['Base']}\n"
    picks = picks.rstrip()
    frame = f"{title}🤖: \n\n{picks}"
    room = THREADS_MAX - len(frame)
    if len(sentiment) > room:
        sentiment = sentiment[:room - 1].rsplit(' ', 1)[0].rstrip(' ,;:.') + "…" if room >= 40 else ""
    return f"{title}🤖: {sentiment}\n\n{picks}" if sentiment else title + picks


def _sort_positions(df, weights):
    """Sorts the result frame by portfolio weight, descending."""
    df = df.copy()
    df['Weight'] = df['Ticker'].str.replace('*', '', regex=False).map(weights).fillna(0.0)
    return df.sort_values(by='Weight', ascending=False)


def _extract_portfolio_narrative(bulk_text):
    """Splits the AI's portfolio-level 'PORTFOLIO:' Bull/Bear block from the per-ticker text.

    Returns ``(portfolio_narrative, remaining_text)``; narrative is '' when absent.
    Cashtags are stripped from the narrative (X allows one per post and the
    header already uses none).
    """
    m = re.search(r'^PORTFOLIO:?\s*\n(.*?)(?=\n\$[A-Z]|\Z)', bulk_text, re.DOTALL | re.MULTILINE)
    if not m:
        return "", bulk_text
    narrative = re.sub(r'\$([A-Z]+)', r'\1', m.group(1).strip())
    remaining = (bulk_text[:m.start()] + bulk_text[m.end():]).strip()
    return narrative, remaining


def _ticker_briefs(df, engines, grader_data, bs_data, tech_data, edge_data):
    """Each ticker's data block for the AI prompt, the same one the portal's AI overview reads
    (ui.llm.scan_brief): business description, analysts' price target, margins, reverse-DCF verdict,
    red flags... A ticker whose brief fails falls back to the raw metrics in the prompt."""
    from ui.llm import scan_brief
    briefs = {}
    for row in df.to_dict('records'):
        sym = row['Ticker'].replace('*', '')
        try:
            eng = engines.get(sym)
            info = getattr(eng, 'info', None)
            briefs[sym] = scan_brief(row, info, grader_data.get(sym), bs_data.get(sym),
                                     tech_data.get(sym), edge_data.get(sym),
                                     fcf=trailing_fcf(getattr(eng, 'ticker', None),
                                                      currency=(info or {}).get('financialCurrency')))
        except Exception as e:  # never lose the thread over the richer prompt
            print(f"  ⚠️ {sym}: no AI brief ({type(e).__name__}: {e}); using the raw metrics")
    return briefs


def _grok_portfolio_question(n_positions):
    """Closing X post: asks Grok for an opinion on the whole portfolio.

    Two lenses on purpose: the thread (quant numbers, weights) and a live
    search of X for FinTwit sentiment on the same tickers — otherwise Grok
    just paraphrases the metrics already in the thread."""
    return (f"@grok Read every post in this thread (portfolio X-ray + {n_positions} positions, "
            f"listed in descending weight), then search recent X posts about each of these tickers.\n\n"
            f"1️⃣ On the numbers in the thread: is this a well-built GARP portfolio? "
            f"Which position is the BEST and which is the WORST right now, and why?\n"
            f"2️⃣ On FinTwit sentiment alone (ignore the numbers above): which of these positions "
            f"does FinTwit love most and hate most right now, and why?\n"
            f"3️⃣ Where do the quant view and the crowd disagree, and what single change would you make?\n\n"
            "⚠️ DISCLAIMER: Quant scans, not financial advice. Math can be mistaken. "
            "Investing involves risk. Always DYOR. 🫶")


def main():
    parser = argparse.ArgumentParser(description="Lynch Pin v6.0 - GARP Analysis with AI")
    parser.add_argument("--src", type=str, default="database/mag7.txt", help="Ticker file")
    parser.add_argument("--top", type=int, default=None, help="Number of stocks to analyze")
    parser.add_argument("--excl-bad", action="store_true", help="Exclude * tickers")
    parser.add_argument("--research", action="store_true", help="Enable Gemini AI research")
    parser.add_argument("--plot", action="store_true", help="Generate N+1 charts in tmp/")
    parser.add_argument("--post", action="store_true", help="Publish full thread to X")
    parser.add_argument("--post_threads", action="store_true", help="Publish full thread to Threads")
    parser.add_argument("--weekly", action="store_true", help="Weekly scan: AI-sourced FinTwit trending tickers")
    parser.add_argument("--portfolio", type=str, default=None,
                        help="Holdings file ('TICKER, SHARES' per line; repeats are summed). "
                             "Analyzes every position and rolls up weighted metrics. "
                             "Not compatible with --top / --excl-bad / --weekly.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run everything (AI included) and print the X / Threads threads, but post nothing, "
                             "archive nothing and push no images")
    parser.add_argument("--force-post", action="store_true",
                        help="Post even when Yahoo throttling left the scan incomplete (see the coverage line)")

    args = parser.parse_args()

    if args.portfolio and (args.top or args.excl_bad or args.weekly):
        print("❌ Error: --portfolio cannot be combined with --top, --excl-bad or --weekly "
              "(every position is analyzed, nothing is filtered).")
        return 1

    positions = None   # ticker -> shares (portfolio mode only)
    weights = {}       # ticker -> market-value weight (portfolio mode only)
    deep = bool(args.top) or bool(args.portfolio)  # full grading/technicals per ticker

    # 1. Load Source
    if args.portfolio:
        try:
            positions = parse_portfolio_file(args.portfolio)
        except (FileNotFoundError, ValueError) as e:
            print(f"❌ Error reading portfolio: {e}")
            return 1
        tickers = list(positions.keys())
        print(f"💼 PORTFOLIO MODE: {len(tickers)} unique positions loaded from {args.portfolio}")
    elif args.weekly:
        print("🔥 WEEKLY SCAN: Fetching top 💯 FinTwit trending tickers...")
        researcher_init = LynchPinResearcher()
        tickers = researcher_init.get_fintwit_trending()
        if not tickers:
            print("⚠️ AI returned no tickers, falling back to database/fintwit_100.txt")
            with open("database/fintwit_100.txt", 'r') as f:
                tickers = [line.strip() for line in f if line.strip()]
        print(f"   Got {len(tickers)} tickers")
    else:
        if not os.path.exists(args.src):
            print(f"❌ Error: {args.src} not found.")
            return 1
        with open(args.src, 'r') as f:
            tickers = [line.strip() for line in f if line.strip()]

    # 2. Analyze
    all_data = []
    engines = {}
    prices = {}
    src_label = ('FinTwit AI (weekly)' if args.weekly else args.portfolio if args.portfolio else args.src)
    print(f"📡 Processing Source: {src_label}")

    # Yahoo's 429s are counted, so a throttled ticker is retried and never mistaken for one without GARP data
    scan_health.install()
    health = scan_health.ScanHealth(len(tickers))

    def _analyse(sym):
        eng = LynchPinEngine(sym)
        return eng, eng.get_ticker_stats()

    for i, s in enumerate(tickers):
        if health.aborted:
            print(f"  🛑 Yahoo throttled {scan_health.MAX_THROTTLED_IN_A_ROW} tickers in a row: "
                  f"skipping the remaining {len(tickers) - i}")
            health.skip_rest(tickers[i:])
            break
        engine, res, outcome = health.analyse(s, _analyse)
        px = _extract_price(engine.info)
        if px is not None:
            prices[s] = px
        if res:
            all_data.append(res)
            engines[s] = engine
        elif args.portfolio:
            why = ("Yahoo throttled it" if outcome == "throttled" else "no quote" if outcome == "no_quote"
                   else "no GARP data (negative/absent forward PE or growth)")
            print(f"  ⚠️ {s}: {why} — kept in weights, excluded from metrics")

    if not all_data:
        print(health.summary())
        print("⚠️ No data processed.")
        return 1

    df = pd.DataFrame(all_data)

    if args.portfolio:
        weights = compute_weights(positions, prices)
        unpriced = [t for t in positions if t not in weights]
        if unpriced:
            print(f"  ⚠️ No price for {', '.join(unpriced)} — dropped from weights")
        if not weights:
            print("⚠️ Could not price any position.")
            return 1

    # Pre-filter: grade all tickers for --excl-bad quality gate
    if args.excl_bad:
        df = df[~df['Ticker'].str.endswith('*')]
        _BAD_GRADES = {'B-', 'C', 'D'}
        _BAD_RATINGS = {'BB+', 'BB', 'BB-', 'B+', 'B', 'B-', 'CCC+', 'CCC', 'CCC-', 'CC', 'D', 'NR'}
        exclude = set()
        gate_throttled = set()  # a missing grade passes the gate: a throttled one may hide a bad grade
        for _, row in df.iterrows():
            sym = row['Ticker'].replace('*', '')
            if sym not in engines:
                continue
            before = scan_health.rate_limit_events()
            ig = grade_ticker(engines[sym].ticker)
            if ig and ig['grade'] in _BAD_GRADES:
                exclude.add(row['Ticker'])
            bg = grade_bs_ticker(engines[sym].ticker)
            if bg and bg['rating'] in _BAD_RATINGS:
                exclude.add(row['Ticker'])
            if scan_health.rate_limit_events() > before:
                gate_throttled.add(sym)
        if exclude:
            df = df[~df['Ticker'].isin(exclude)]

    sell_off, drops = None, {}  # the index's drop in a correction; each symbol's % below its all-time high
    ranked_universe = None
    if args.portfolio:
        df = _sort_positions(df, weights)
    else:
        sell_off, drops = _sell_off_drops(df, _resolve_idx_name(args), prices)
        df = _rank_picks(df, drops)
        ranked_universe = df
    if args.top:
        df = df.head(args.top)
    if args.excl_bad:
        health.degraded += [f"{t} quality gate" for t in df['Ticker'].str.replace('*', '', regex=False)
                            if t in gate_throttled]

    # 3. Quantitative Terminal Output (Yahoo-only growth)
    wcol = f"{'Weight':<6} | " if args.portfolio else ""
    header = (f"{wcol}{'Ticker':<9} | {'PE':<6} | {'FwdPE':<7} | {'2YFwd':<7} | "
              f"{'5YGrowth':<8} | {'PEG':<6} | {'Mean':<6} | {'Dev(SD)':<7} | "
              f"{'Bull':>8} | {'Base':>8} | {'Bear':>8}")

    def _print_table(frame):
        print("\n" + header + "\n" + "-" * len(header))
        for _, r in frame.iterrows():
            w = f"{r['Weight'] * 100:>5.1f}% | " if args.portfolio else ""
            print(f"{w}{r['Ticker']:<9} | {r['PE']:>6.1f} | {r['FwdPE']:>7.1f} | "
                  f"{r['2YFwd']:>7.1f} | {r['5YGrowth']:>8} | {r['PEG']:>6.2f} | "
                  f"{r['Mean']:>6.2f} | {r['Dev_SD']:>7.2f} | {r['Bull']:>8} | "
                  f"{r['Base']:>8} | {r['Bear']:>8}")
        syms = [t.replace('*', '') for t in frame['Ticker']]
        stand_in = [s for s in syms if s in engines and is_stand_in(getattr(engines[s], '_growth_sources', None))]
        if stand_in:
            print(f"  ≈ No usable 5Y growth estimate, short-term figures used: {', '.join(stand_in)}")

    _print_table(df)

    # 3b. Enrich top picks / portfolio positions with multi-source growth (FMP)
    if deep and os.environ.get('FMP_API_KEY'):
        print(f"\n\n🔬 Enriching {len(df)} {'positions' if args.portfolio else 'top picks'} with FMP analyst estimates...")
        enriched_data = []
        for _, row in df.iterrows():
            sym = row['Ticker'].replace('*', '')
            if sym in engines:
                with health.watch(sym, "enrichment"):
                    res = engines[sym].get_ticker_stats(enrich=True)
                if res:
                    enriched_data.append(res)
                else:
                    enriched_data.append(row.to_dict())
            else:
                enriched_data.append(row.to_dict())
        df = pd.DataFrame(enriched_data)
        if args.portfolio:
            df = _sort_positions(df, weights)
        else:
            df = _rank_picks(df, drops, universe=ranked_universe)

        # Reprint with enriched data
        _print_table(df)

    # 3c. Income Statement & Balance Sheet Grading + Technicals (for top picks / all positions)
    grader_data = {}
    bs_data = {}
    tech_data = {}
    edge_data = {}
    portfolio_metrics = None
    portfolio_summary = ""
    excluded_note = ""
    if deep:
        for _, row in df.iterrows():
            sym = row['Ticker'].replace('*', '')
            if sym in engines:
                with health.watch(sym, "grades/technicals"):
                    g = grade_ticker(engines[sym].ticker)
                    b = grade_bs_ticker(engines[sym].ticker)
                    t = analyze_technicals(engines[sym].ticker)
                if g:
                    grader_data[sym] = g
                if b:
                    bs_data[sym] = b
                if t:
                    tech_data[sym] = t
        print_grader_table(df.to_dict('records'), engines)
        print_bs_table(df.to_dict('records'), engines)

        # 3d. Technical Timing + 6M Directional Edge
        idx_name = _resolve_idx_name(args)

        print(f"\n\n📉 TECHNICAL TIMING + 6M DIRECTIONAL EDGE")
        print(f"{'─' * 100}")
        print(f"  {'Ticker':<6} {'Signal':<12} {'RSI':>4} {'SMA200':>7} {'ATR':>5} {'Accum Zone':>12} "
              f"{'Bull Acc':>9} {'Bull P&L':>9} {'Bear Acc':>9} {'Bear P&L':>9} {'Edge':>6}")
        print(f"{'─' * 100}")

        for _, row in df.iterrows():
            sym = row['Ticker'].replace('*', '')
            t = tech_data.get(sym)
            print(f"\r  Running 6M backtest for {sym}...", end="", flush=True)
            with health.watch(sym, "edge"):
                e = backtest_edge(sym, idx_name, days=180)
            if e:
                edge_data[sym] = e
            sig = t['signal'] if t else '—'
            rsi = f"{int(t['rsi'])}" if t else '—'
            sma = f"{t['price_vs_sma200']:+.0f}%" if t else '—'
            atr = f"{t['atr_compression']:.2f}" if t else '—'
            zone = t.get('accumulation_zone') if t else None
            zone_str = f"${int(zone[0])}-${int(zone[1])}" if zone else '—'
            if e:
                print(f"\r  {sym:<6} {sig:<12} {rsi:>4} {sma:>7} {atr:>5} {zone_str:>12} "
                      f"{e['bull_acc']:>6.0f}%({e['bull_n']:>2d}) {e['bull_pnl']:>+7.2f}% "
                      f"{e['bear_acc']:>6.0f}%({e['bear_n']:>2d}) {e['bear_pnl']:>+7.2f}% "
                      f"{e['best_edge']:>6}")
            else:
                print(f"\r  {sym:<6} {sig:<12} {rsi:>4} {sma:>7} {atr:>5} {zone_str:>12} "
                      f"{'—':>9} {'—':>9} {'—':>9} {'—':>9} {'—':>6}")

        print(f"{'─' * 100}")
        print(f"  💡 BULL edge → sell cash-secured puts on dips | BEAR edge → sell covered calls on bounces")

    # 3e. Portfolio roll-up: weighted valuation, growth, ROI and quality
    if args.portfolio:
        portfolio_metrics = weighted_metrics(df.to_dict('records'), weights, grader_data, bs_data)
        portfolio_summary = format_weighted_summary(portfolio_metrics)
        covered = set(df['Ticker'].str.replace('*', '', regex=False))
        excluded = [(t, w) for t, w in weights.items() if t not in covered]
        if excluded:
            portfolio_summary += ("\n  Excluded (no GARP data — negative/absent forward PE or growth): "
                                  + ", ".join(f"{t} ({w * 100:.1f}%)" for t, w in excluded))
            # Positions that stay in the weights/pie but get no reply of their own
            excluded_note = " (" + ", ".join(f"{t} {w * 100:.0f}%" for t, w in excluded) + \
                            ": no forward earnings, weight only)"
        print(f"\n\n💼 PORTFOLIO WEIGHTED METRICS (weights = shares × price / total value)")
        print(f"{'─' * 100}")
        print(portfolio_summary)
        print(f"{'─' * 100}")

    # Coverage: how much of the list was really analysed, and whether that is enough to publish
    print("\n" + health.summary())
    publish = args.post or args.post_threads
    problems = health.problems()
    if problems:
        print("⚠️ Incomplete scan:\n" + "\n".join(f"   - {p}" for p in problems))
        if publish and not (args.dry_run or args.force_post):
            print("🛑 Not posting: a thread built from a partial scan would rank whatever survived. "
                  "Re-run later, or pass --force-post to post anyway.")
            return 2

    # 4. AI Narrative (Batch) & Visuals
    researcher = LynchPinResearcher() if args.research or publish else None
    failures = []  # platforms whose thread did not go out
    bulk_ai_text = ""
    sentiment_text = ""
    portfolio_narrative = ""

    if researcher:
        print("\n🧠 GENERATING AI NARRATIVE...")
        idx_name = _resolve_idx_name(args)

        raw_ai = researcher.get_batch_narrative(df.to_dict('records'), grader_data, idx_name, bs_data,
                                                tech_data, edge_data,
                                                portfolio_summary=portfolio_summary or None,
                                                ticker_briefs=_ticker_briefs(df, engines, grader_data, bs_data,
                                                                             tech_data, edge_data))

        # Parse sentiment from response
        sent_match = re.search(r'SENTIMENT:\s*(.+)', raw_ai)
        if sent_match:
            sentiment_text = sent_match.group(1).strip()
            # Strip leading "SENTIMENT:" if AI doubled it, and remove cashtags
            sentiment_text = re.sub(r'^SENTIMENT:\s*', '', sentiment_text)
            sentiment_text = re.sub(r'\$([A-Z]+)', r'\1', sentiment_text)
            # Remove sentiment line from bulk text
            bulk_ai_text = raw_ai[sent_match.end():].strip()
        else:
            bulk_ai_text = raw_ai
        # Strip section headers AI sometimes includes
        bulk_ai_text = re.sub(r'SECTION \d+[^\n]*\n*', '', bulk_ai_text)

        portfolio_narrative = ""
        if args.portfolio:
            portfolio_narrative, bulk_ai_text = _extract_portfolio_narrative(bulk_ai_text)

        print(f"📰 Sentiment: {sentiment_text}")
        if portfolio_narrative:
            print("-" * 30 + "\n" + portfolio_narrative)
        print("-" * 30 + "\n" + bulk_ai_text + "\n" + "-" * 30)

    if args.plot or args.post or args.post_threads:
        print(f"\n📊 GENERATING DARK-MODE VISUALS IN tmp/...")
        viz = LynchPinVisualizer(output_dir="tmp")
        if not args.portfolio:
            drops = {**drops, **drops_from_high([s for s in (*_bare(df), _resolve_idx_name(args))
                                                 if s not in drops], prices)}
        if args.portfolio:
            # Weight donut + weighted stats replaces the index benchmark bar chart
            comparison_img = viz.plot_portfolio(weights, portfolio_metrics)
        else:
            # The drops are part of the chart only in correction mode, where they are half of the ranking
            comparison_img = viz.plot_comparative_benchmark(df, "spy" if args.weekly else args.src,
                                                            drops if sell_off is not None else {}, sell_off=sell_off)

        for _, row in df.iterrows():
            sym = row['Ticker'].replace('*', '')
            viz.plot_ticker_distribution(row, grader_data.get(sym), bs_data.get(sym), tech_data.get(sym), edge_data.get(sym))

    # 5. X (Twitter) thread: built for every published scan, archived for the portal's
    #    "Latest scans" widget, then posted with --post
    if args.post or args.post_threads:
        print("\n🐦 PREPARING X THREAD...")

        idx_name = _resolve_idx_name(args)

        # Main tweet with sentiment + all tickers
        idx_display = IDX_DISPLAY.get(idx_name, idx_name)
        if args.portfolio:
            main_tweet = f"💼 WEEKLY PORTFOLIO UPDATE: #LynchPin X-Ray\n\n"
        elif args.weekly:
            main_tweet = f"🔥 WEEKLY SPECIAL: Top deals among 💯 most discussed stocks on #FinTwit this week..👀\n\n#LynchPin Detector\n\n"
        else:
            main_tweet = f"🚨 MARKET CLOSE: ${idx_name} #LynchPin Detector\n\n"
        if sentiment_text:
            # Strip cashtags from AI sentiment to avoid X's one-cashtag limit
            sent_clean = sentiment_text.replace(f'${idx_name}', idx_display).replace('$', '')
            main_tweet += f"🤖: {sent_clean}\n\n"
        if args.portfolio:
            # Weights live in the pie chart; the post carries the AI's portfolio-level thesis
            main_tweet += (portfolio_narrative or "Portfolio bull/bear thesis unavailable.") + \
                          f"\n\n👇 {len(weights)} positions, largest first{excluded_note}:"
        else:
            if sell_off is not None:
                main_tweet += (f"📉 Correction mode: {idx_name} is {abs(sell_off):.0f}% below its high, so these are "
                               "ranked half by PEG deviation, half by drop from ATH.\n\n")
            main_tweet += f"Top {len(df)} GARP deals + ROI Projections:\n\n"

        ticker_sub_tweets = []
        picks = _pick_numbers(df, prices)
        since = {} if args.portfolio else _since_lines(picks, engines)  # read before this scan is archived

        for i, (_, r) in enumerate(df.iterrows()):
            clean_t = r['Ticker'].replace('*', '')
            if not args.portfolio:
                main_tweet += _pick_line(i, r, drops.get(clean_t))

            # Extract full AI narrative for this ticker. X rejects a post with more than one
            # cashtag (403, even the same one twice), so the narrative's own cashtags are
            # stripped: the "$TICKER" header line below is the reply's only one.
            raw_narrative = strip_cashtags(ai_ticker_narrative(bulk_ai_text, clean_t)
                                           or "Valuation disconnect detected via quantitative analysis.")
            # Update section labels for tweet
            raw_narrative = raw_narrative.replace('📊 Reverse DCF:', '📊 Reverse 5Y DCF:')
            raw_narrative = raw_narrative.replace('🧪 Stomach Test:', '🐻 "Stomach Test" (why it can underperform in the next 5 years):')
            raw_narrative = raw_narrative.replace('🧪', '🐻')  # a bare "🧪:" label (no "Stomach Test") too
            raw_narrative = add_since_line(raw_narrative, since.get(clean_t))

            formatted_reply = f"${clean_t}\n\n{raw_narrative}"
            if args.portfolio:
                formatted_reply = f"${clean_t} — {r['Weight'] * 100:.1f}% of portfolio\n\n{raw_narrative}"

            ticker_sub_tweets.append({
                "ticker": clean_t,
                "text": formatted_reply,
                "image": f"tmp/{clean_t}_valuation.png"
            })

        # Footer with @grok callout
        if args.portfolio:
            disclaimer = _grok_portfolio_question(len(weights))
        else:
            if args.weekly:
                universe_label = "💯 most discussed stocks on FinTwit this week"
                grok_ref = "#FinTwit"
            else:
                universe_label = idx_display
                grok_ref = f"${idx_name}"
            disclaimer = (f"In this market, you'll miss the best compounders waiting for a perfect 1.0 PEG."
                          f" Which of these {universe_label} anomalies are the hardest for your stomach? 👇\n\n"
                          f"@grok Search recent X posts about the {grok_ref} tickers in this thread. "
                          f"Based on FinTwit sentiment alone (not the numbers above), which one does "
                          f"FinTwit love most and hate most right now, and why?\n\n"
                          "⚠️ DISCLAIMER: Quant scans, not financial advice. Math can be mistaken. "
                          "Investing involves risk. Always DYOR. 🫶")

        # Archived in scans/<kind>/, one folder per scan kind, so Monday's GOOGL chart (mags/) survives
        # Saturday's (fintwit/). Not images/: that folder is the Threads upload area, cleared every run.
        # The run's raw AI overview goes next to the posts (X truncates long replies; this does not).
        kind = scan_kind(idx_name, args.src, args.weekly, bool(args.portfolio))
        bench_name = "portfolio_allocation.png" if args.portfolio else f"{idx_name.lower()}_benchmark.png"
        ai_overview = {"sentiment": sentiment_text,
                       "tickers": split_ai_overviews(bulk_ai_text, [sub["ticker"] for sub in ticker_sub_tweets])}
        if portfolio_narrative:
            ai_overview["portfolio"] = portfolio_narrative
        if args.dry_run:
            print("🗂️  Dry run: scan not archived")
        else:
            try:
                archived = save_scan(SCAN_DIR, kind,
                                     [{"text": main_tweet, "image": comparison_img, "name": bench_name}]
                                     + [dict(sub) for sub in ticker_sub_tweets] + [{"text": disclaimer}],
                                     ai=ai_overview, picks=picks, model=MODEL_VERSION)
                print(f"🗂️  Scan archived in {archived}/")
            except (OSError, ValueError) as e:  # the portal's archive must never block posting
                print(f"  ⚠️ Could not archive the scan: {e}")

        if args.post and args.dry_run:
            XPublisher.preview(main_tweet, ticker_sub_tweets, comparison_img, disclaimer)
            print("🧪 Dry run: nothing posted to X")
        elif args.post:
            if not XPublisher().post_thread(
                main_tweet=main_tweet,
                sub_tweets=ticker_sub_tweets,
                comparison_img=comparison_img,
                disclaimer=disclaimer
            ):
                failures.append("X")

    # 6. Threads Posting Support
    if args.post_threads:
        print("\n🧵 PREPARING THREADS POST...")
        threads_client = None if args.dry_run else ThreadsPublisher()

        idx_name = _resolve_idx_name(args)

        idx_display = IDX_DISPLAY.get(idx_name, idx_name)

        # Topic tag: ticker for daily, FinTwit for weekly, Portfolio for holdings
        topic_tag = "Portfolio" if args.portfolio else "FinTwit" if args.weekly else idx_name

        # Copy images to images/, remove old and push to GitHub for public URLs (not in a dry run)
        img_dir = "images"
        if not args.dry_run:
            os.makedirs(img_dir, exist_ok=True)
            os.system(f"rm -f {img_dir}/*")

        if args.portfolio:
            bench_src = "tmp/portfolio_allocation.png"
            bench_name = "portfolio_allocation.png"
        else:
            bench_src = "tmp/benchmark_comparison.png"
            bench_name = f"{idx_name.lower()}_benchmark.png"
        if not args.dry_run:
            bench_dest = f"{img_dir}/{bench_name}"
            if os.path.exists(bench_src):
                shutil.copy2(bench_src, bench_dest)

            for _, r in df.iterrows():
                sym = r['Ticker'].replace('*', '')
                src_img = f"tmp/{sym}_valuation.png"
                if os.path.exists(src_img):
                    shutil.copy2(src_img, f"{img_dir}/{sym}_valuation.png")

            # Git commit and push images
            print("  [git] Pushing images to GitHub...")
            commit_msg = f"{idx_name}: update chart images on {date.today()} scan"
            os.system(f'cd {os.getcwd()} && git add -A {img_dir}/ && git commit -s -m "{commit_msg}" --quiet && git push --quiet')
            time.sleep(5)  # Give GitHub CDN a moment to propagate

        GITHUB_RAW = os.environ.get("GITHUB_IMAGE_PATH", "https://raw.githubusercontent.com/duman190/the-lynch-pin/main/images")

        # Main post (no cashtags)
        if args.portfolio:
            threads_main = f"💼 WEEKLY PORTFOLIO UPDATE: LynchPin X-Ray\n\n"
        elif args.weekly:
            threads_main = f"🔥 WEEKLY SPECIAL: Top deals among 💯 most discussed stocks on FinTwit this week..👀\n\nLynchPin Detector\n\n"
        else:
            threads_main = f"🚨 MARKET CLOSE: {idx_name} LynchPin Detector\n\n"
        sent_clean = sentiment_text.replace(f'${idx_name}', idx_display).replace('$', '')
        if args.portfolio:
            if sent_clean:
                threads_main += f"🤖: {sent_clean}\n\n"
            threads_main += (portfolio_narrative or "Portfolio bull/bear thesis unavailable.") + \
                            f"\n\n👇 {len(weights)} positions, largest first{excluded_note}:"
        else:
            threads_main = _threads_main(threads_main, sent_clean, df, drops, sell_off, idx_name)

        threads_sub = []

        for _, r in df.iterrows():
            clean_t = r['Ticker'].replace('*', '')
            raw_narrative = (ai_ticker_narrative(bulk_ai_text, clean_t)
                             or "Valuation disconnect detected via quantitative analysis.")
            raw_narrative = raw_narrative.replace('📊 Reverse DCF:', '\n📊:')
            raw_narrative = raw_narrative.replace('🧪 Stomach Test:', '\n🐻 "Stomach Test" (why it can underperform in the next 5 years):')
            raw_narrative = raw_narrative.replace('🧪', '🐻')  # a bare "🧪:" label (no "Stomach Test") too
            # Remove cashtags
            formatted_reply = add_since_line(re.sub(r'\$([A-Z]+)', r'\1', raw_narrative), since.get(clean_t))
            if args.portfolio:
                formatted_reply = f"{clean_t} — {r['Weight'] * 100:.1f}% of portfolio\n\n{formatted_reply}"

            threads_sub.append({
                "ticker": clean_t,
                "text": formatted_reply,
                "topic_tag": clean_t,
                "image_url": f"{GITHUB_RAW}/{clean_t}_valuation.png",
            })

        # Footer (no @grok sentence)
        if args.portfolio:
            threads_disclaimer = (
                f"That's the whole book, {len(weights)} positions in descending weight. "
                f"Which one would you trim first, and which would you add to? 👇\n\n"
                "⚠️ DISCLAIMER: Quant scans, not financial advice. Math can be mistaken. "
                "Investing involves risk. Always DYOR. 🫶"
            )
        else:
            if args.weekly:
                universe_label = "💯 most discussed stocks on FinTwit this week"
            else:
                universe_label = idx_display
            threads_disclaimer = (
                f"In this market, you'll miss the best compounders waiting for a perfect 1.0 PEG."
                f" Which of these {universe_label} anomalies are the hardest for your stomach? 👇\n\n"
                "⚠️ DISCLAIMER: Quant scans, not financial advice. Math can be mistaken. "
                "Investing involves risk. Always DYOR. 🫶"
            )

        if args.dry_run:
            ThreadsPublisher.preview(threads_main, threads_sub, threads_disclaimer, topic_tag)
            print("🧪 Dry run: nothing posted to Threads")
        elif not threads_client.post_thread(
            main_tweet=threads_main,
            sub_tweets=threads_sub,
            comparison_img_url=f"{GITHUB_RAW}/{bench_name}",
            disclaimer=threads_disclaimer,
            topic_tag=topic_tag,
        ):
            failures.append("Threads")

    if failures:
        print(f"\n❌ Posting failed on {' and '.join(failures)} (see above).")
        return 3
    print(f"\n✨ Done. Assets available in tmp/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
