# The Lynch Pin

A Peter Lynch-inspired **GARP (Growth at a Reasonable Price)** stock screener that calculates PEG ratios, historical valuation statistics, 5-year ROI projections and income statement grading — with optional AI narratives (Gemini), dark-mode charts, and automated X (Twitter) thread publishing.

## Project Structure

```
.
├── database/              # Ticker lists (one symbol per line)
│   ├── igv.txt            # iShares Expanded Tech-Software ETF
│   ├── mag7.txt           # Magnificent 7
│   ├── nasdaq_100.txt     # Nasdaq 100
│   ├── schd.txt           # Schwab US Dividend Equity ETF
│   ├── smh.txt            # VanEck Semiconductor ETF
│   └── sp500.txt          # S&P 500, one ticker per company (the portal's forward PEG sweep)
├── engine/
│   ├── lynch_pin_core.py           # Core GARP engine (PEG, SD, ROI projections)
│   ├── growth_estimator.py         # Multi-source 5Y EPS growth (Yahoo + FMP + fundamental cap)
│   ├── income_statement_grader.py  # Quant income statement waterfall grader
│   ├── balance_sheet_grader.py     # Synthetic credit rating (Damodaran methodology)
│   ├── technical_timing.py         # Technical trend, momentum, accumulation & 6M directional edge
│   ├── portfolio.py                # Holdings parser, market-value weights & weighted roll-ups
│   ├── scan_health.py              # Yahoo 429 counter, per-ticker outcomes, "is this scan fit to post?"
│   └── ai_research.py              # Gemini AI batch narrative generation
├── experimental/          # Quant trading research (order flow, IV surface, backtesting)
├── graphics/
│   ├── visualizer.py      # Dark-mode benchmark, distribution & portfolio X-ray charts
│   └── market_valuation.py # The portal's S&P 500 Shiller PE & forward PEG charts
├── social/
│   ├── x_publisher.py     # Threaded X (Twitter) publisher
│   └── threads_publisher.py # Threaded Threads (Meta) publisher
├── main.py                # CLI entry point
├── run_lynch.sh           # Automated daily scheduler (cron/launchd)
├── LICENSE                # MIT
└── .gitignore
```

## Usage

```bash
python main.py --src database/mag7.txt --top 5 --excl-bad --research --plot --post
python main.py --portfolio my_holdings.txt --research --plot --post
python main.py --src database/smh.txt --top 8 --excl-bad --post --post_threads --dry-run   # everything but posting
```

| Flag | Description |
|---|---|
| `--src` | Path to ticker file (default: `database/mag7.txt`) |
| `--top N` | Limit output to top N stocks by valuation deviation; also runs income statement grading |
| `--excl-bad` | Exclude risk-flagged (`*`) tickers, income grade < B, and credit rating < BBB |
| `--portfolio FILE` | Portfolio mode: analyze every holding in `FILE` (`TICKER, SHARES` per line) and roll up weighted metrics. Not compatible with `--top`, `--excl-bad`, `--weekly` |
| `--research` | Generate Gemini AI narratives per ticker |
| `--plot` | Output dark-mode charts to `tmp/` |
| `--post` | Publish full analysis thread to X |
| `--post_threads` | Publish full analysis thread to Threads |
| `--dry-run` | Run everything (AI included) and print the X / Threads threads, but post nothing, archive nothing and push no images |
| `--force-post` | Post even when Yahoo throttling left the scan incomplete (see *Scan health* below) |

## Scan health

The engine swallows Yahoo's errors (a ticker it can't analyse simply has no row), so a run Yahoo throttled used to look like a run where most tickers had no forward earnings: a shorter table, exit 0, and a "top 8" posted from whatever survived. `engine/scan_health.py` counts every rate-limit error yfinance raises and classifies each ticker:

| Outcome | Meaning | What happens |
|---|---|---|
| analysed | GARP row computed | ranked |
| no GARP data | quote fine, no forward earnings or growth | left out, as before |
| no quote | Yahoo returned nothing, without a 429 (an unknown or delisted symbol) | left out |
| throttled | a 429 during its analysis | retried after 60 s, then 180 s; still throttled → left out (its numbers may rest on fallbacks); 3 in a row → the scan stops asking Yahoo |

A 429 during a top pick's later stages (the `--excl-bad` quality gate, FMP enrichment, grades, technicals, the edge backtest) marks the pick **degraded**: a missing grade passes the quality gate, so a throttled pick may not belong in the list.

Every run prints a coverage line, e.g. `📋 Coverage: 97/100 tickers analysed (91 with GARP data, 6 without) · 2 lost to Yahoo throttling · 1 without a quote (CTRA) · 5 Yahoo 429s`. With `--post` / `--post_threads` the run is **not posted** (exit 2) when more than 10% of the tickers were lost to throttling, more than half had no quote (an outage), or any top pick is degraded; `--force-post` posts anyway, `--dry-run` only warns.

**Exit status** (logged by `run_lynch.sh`): `0` done, `1` no data or bad input, `2` not posted (incomplete scan), `3` posting failed. An X thread that fails part-way saves the posts not yet live, with the id of the last live one, to `tmp/x_thread_resume.json`; `python -m social.x_publisher --resume` finishes that same thread (before the next scan overwrites `tmp/`'s charts) instead of a re-run posting a second one.

## Environment Variables

| Variable | Required For |
|---|---|
| `FMP_API_KEY` | Multi-source growth enrichment (free: [financialmodelingprep.com](https://site.financialmodelingprep.com/register)) |
| `GEMINI_PAID_API_KEY` | Optional Tier 1 paid/credit-backed Gemini key on a **separate** billing-linked GCP project (e.g. Google AI Pro $10/mo Cloud credits); keep separate from `GEMINI_API_KEY` so the free backup and web portal stay free |
| `GEMINI_PAID_MODEL` | Optional Tier 1 model override (default: `gemini-4-neon`) |
| `GEMINI_PAID_THINKING_LEVEL` | Optional Tier 1 thinking level (default: `MEDIUM`; accepts `LOW`, `MEDIUM`, `HIGH`, `XHIGH`, or `DEFAULT` to omit) |
| `GEMINI_API_KEY` | Free-tier Gemini key (`--research` / `--post`, and free backup when `GEMINI_PAID_API_KEY` is set) |
| `OPENROUTER_API_KEY` | Optional 4th AI fallback tier (free: [openrouter.ai](https://openrouter.ai/keys)) |
| `META_API_KEY` (or `MODEL_API_KEY`) | Optional 5th, paid, last-resort AI tier ([dev.meta.ai](https://dev.meta.ai) pay-as-you-go key) |
| `X_API_KEY` | `--post` |
| `X_API_SECRET` | `--post` |
| `X_ACCESS_TOKEN` | `--post` |
| `X_ACCESS_SECRET` | `--post` |
| `THREADS_ACCESS_TOKEN` | `--post_threads` |
| `THREADS_USER_ID` | `--post_threads` |
| `GITHUB_IMAGE_PATH` | `--post_threads` (default: `https://raw.githubusercontent.com/duman190/the-lynch-pin/main/images`) |

## AI Fallback Chain

Narrative generation (`--research` / `--post`) walks a 5-layer fallback, 3 attempts per layer (`ATTEMPTS_PER_TIER`), so a busy, rate-limited, or credit-exhausted model never kills a scheduled run:

| Tier | Model | Key | Attempts |
|---|---|---|---|
| 1 | Paid / credit-backed Gemini (`gemini-4-neon`, override via `GEMINI_PAID_MODEL`) | `GEMINI_PAID_API_KEY` | 3 |
| 2 | Best Gemini free model (`gemini-3.6-flash`) | `GEMINI_API_KEY` | 3 |
| 3 | Backup Gemini free model (`gemini-flash-lite-latest`) | `GEMINI_API_KEY` | 3 |
| 4 | OpenRouter [Free Models Router](https://openrouter.ai/openrouter/free) (`openrouter/free`) | `OPENROUTER_API_KEY` | 3 |
| 5 | Meta [Muse Spark 1.3 Contributor](https://dev.meta.ai) (`muse-spark-1.3-contributor`, **paid**) | `META_API_KEY` | 3 |

Tier 1 uses a **separate** billing-linked GCP project (e.g. funded by Google AI Pro's $10/month Google Developer Program Cloud credits) so the unbilled `GEMINI_API_KEY` project stays permanently on the free tier for Tiers 2–3 and the web portal (`ui/gemini.py`). Each Gemini call logs input, output, and thinking token counts (`usage_metadata`) so credit burn is visible in `logs/run_YYYYMMDD.log`.

Transient errors (503 / 429 / `UNAVAILABLE` / `RESOURCE_EXHAUSTED`) are retried on the same tier with exponential backoff between attempts — 30s, then 60s (doubling, capped at `MAX_DELAY` = 120s) — so the three attempts span 1.5 minutes rather than sitting inside one congestion window; there is no pause after a tier's final attempt, since the next call goes to a different model anyway. Billing, spend-cap, prepay-depletion, and daily-quota errors (e.g. `429 RESOURCE_EXHAUSTED` with *"exceeded its monthly spending cap"*, *"prepayment credits are depleted"*, `BILLING_DISABLED`, or `PerDay`) are classified as fatal and skip straight to the next tier with zero sleep — so when Tier 1 runs out of credits, the run drops immediately to Free Tier `gemini-3.6-flash` → `gemini-flash-lite-latest`. Any other error also skips straight to the next tier. The OpenRouter tier is the exception: `openrouter/free` is a random router, so a non-transient error from one draw (e.g. a model returning empty content) says nothing about the next, and the tier is simply re-rolled instead of abandoned — unless the error is account-level (401 / 402 / 403, bad key or no credits), which no other model can fix. Each tier joins the chain only when its API key is set.

Tier 5 is the paid safety net and is reached only after the Gemini tiers and the free router have failed or produced unusable replies. *Muse Spark 1.3 Contributor* is the same model as Muse Spark 1.3 at up to 95% off ($0.10 / M input tokens, $0.20 / M output) in exchange for Meta using the inputs and outputs to train its models — so nothing sensitive goes into the prompt (it only ever contains public market data). A measured 8-ticker batch was 3.7K tokens in and 10.7K out (the output count includes billed reasoning tokens), i.e. about a quarter of a cent; a 16-position portfolio is roughly double. The tier is rate-limited by tokens; a 429 is treated as transient and retried with the same backoff. The call is a non-streaming POST to Meta's OpenAI-Responses-style endpoint (`https://api.meta.ai/v1/responses`), and only `output_text` parts of `message` items are read — `reasoning` items are discarded. Token usage is logged per call.

The small models the free router can land on sometimes copy the response template literally (`$TICKER: ARM` instead of `$ARM:`), use bare `ARM:` / markdown-bold headers, or drop the `SENTIMENT:` label. `LynchPinResearcher.normalize_narrative` rewrites those into the exact layout `main.py` parses, so a Tier 3 run still yields per-ticker replies instead of the generic placeholder. Well-formed Gemini output passes through unchanged.

The router can also hand the prompt to a model that is simply not up to it — a safety classifier answering `User Safety: safe`, a model that truncates or skips half the names. Every reply is therefore validated with `LynchPinResearcher.narrative_gaps` (a non-empty `SENTIMENT:` line plus a `$TICKER` block containing the 🤖 overview for every ticker). An unusable reply burns the attempt and is retried immediately — no backoff, since it is not a capacity problem, and on the free router the retry lands on a different model. If every attempt is rejected, the rejected reply covering the most tickers (`narrative_coverage`) is used — but only if it covers at least one; a reply with no ticker blocks at all is never posted, and the run falls through to the generic placeholders instead.

`openrouter/free` is OpenRouter's router that "selects free models at random from the models available on OpenRouter", smartly filtering for models that support the features the request needs. It costs nothing per token and has a 200K-token context window, so the full batch prompt fits comfortably. The request is streamed (`stream: true`) and only `delta.content` is collected — the `reasoning` deltas emitted by thinking models are discarded — and the model the router actually picked is logged.

## Portfolio Mode

`--portfolio FILE` turns the screener into a portfolio X-ray. The holdings file lists one position per line as `TICKER, SHARES` (comma, semicolon, tab or space separated; `#` comments and blank lines are ignored). A ticker may appear multiple times (e.g. separate lots) — repeats are de-duplicated and their share counts summed:

```
# my_holdings.txt
AAPL, 10
MSFT, 5
AAPL, 5      # second lot → AAPL = 15 shares
NVDA, 20
```

Every position gets the full deep analysis (PEG statistics, ROI projections, income grade, credit rating, technicals, 6M edge — the same treatment `--top` picks receive), then everything is rolled up by **market-value weight**:

```
weight_i = shares_i × current_price_i / Σ(shares × price)
```

Only weights are ever printed or plotted — never dollar values.

| Portfolio metric | Aggregation | Notes |
|---|---|---|
| **PE, Fwd PE, 2Y Fwd PE** | Harmonic weighted mean `1 / Σ(wᵢ / PEᵢ)` | Equals total value / total earnings (how index providers compute a fund's P/E). Unprofitable names (PE ≤ 0) are excluded and weights renormalised. |
| **PEG, Mean PEG, PEG SD, Dev(SD), 5Y Growth, Bull/Base/Bear ROI** | Arithmetic weighted mean `Σ(wᵢ × xᵢ)` | Per-position PEG SD is recovered from `\|PEG − Mean\| / \|Dev_SD\|`. |
| **Median PEG** | Weight-aware median | Smallest PEG whose cumulative weight reaches 50%. |
| **Income Grade, Credit Rating** | Letter → ordinal score → weighted mean → nearest letter | `A++…D` and `AAA…D` scales; `N/A`/`NR` positions are skipped. |

Positions whose GARP metrics cannot be computed (negative forward PE, no growth estimate) stay in the weight donut but are excluded from the roll-up; the summary reports the **coverage** (share of portfolio weight with valuation data).

**Output differences vs. a normal scan:**

- Terminal table gains a `Weight` column and is sorted by weight descending; a weighted summary block follows the grading/technicals tables.
- `--plot` produces `tmp/portfolio_allocation.png` instead of the index benchmark bar chart: a weight donut (small positions folded into *Other*), the weighted PEG and its deviation in the centre, a stats box mirroring the per-ticker chart (`Portfolio:` instead of `Ticker:`, plus median PEG, no technicals), weighted income grade / credit rating, and **QQQ + S&P 500 5Y CAGR** next to the portfolio's weighted base ROI. Per-position `TICKER_valuation.png` charts are still generated.
- `--post` publishes: a *Weekly Portfolio Update* main post carrying the X-ray chart, the AI's one-line portfolio verdict and a portfolio-level 🐂 Bull / 🐻 Bear thesis (weights live in the chart, so no position list); one reply per position in **descending weight order** (identical format to the daily scan, prefixed with `x% of portfolio`); and a closing post asking **@grok** whether the portfolio is well built and which positions are the best and worst.
- Positions without GARP data (e.g. no forward earnings) keep their weight in the pie and in the position count, and are named in the main post as *weight only*; they simply get no reply of their own.
- The Gemini prompt receives the weighted summary (including positions excluded for lack of GARP data) and each position's weight; it returns the portfolio verdict + Bull/Bear block in place of the sector sentiment. The per-ticker section of the prompt is unchanged from the index scan.

## 5Y EPS Growth Estimation

The growth estimate is the keystone of the entire PEG valuation framework. A single-source projection can be stale or driven by outlier analysts. The engine uses a multi-source consensus approach:

**Fast mode** (all tickers): Yahoo PEG-derived 5Y analyst consensus + fundamental cap validation.

**Enriched mode** (`--top N` with `FMP_API_KEY` set): adds Financial Modeling Prep 5Y forward EPS CAGR, then simple-averages all sources.

| Source | What it provides | When used |
|---|---|---|
| **Yahoo PEG** | `Forward PE / PEG Ratio` = implied 5Y EPS growth | Always |
| **FMP Analyst Estimates** | 5Y forward EPS CAGR from analyst consensus | Enrichment only |
| **Fundamental Cap** | Revenue CAGR + Margin Expansion + Buyback Rate (3Y trailing) | Ceiling validation |
| **Next-year consensus** | Yahoo's fiscal-year EPS estimates (`0y` this year, `+1y` next year) | Ceiling after a rebound year or from 20% growth |

**Blend logic:**
1. Simple average across all available 5Y sources
2. If the average exceeds 1.5× the fundamental cap → haircut: `avg × 0.6 + cap × 0.4`
3. Fallbacks (2Y analyst CAGR, trailing earnings growth) only used when no 5Y source is available
4. **Next-year cap:** if the result exceeds next fiscal year's consensus EPS growth (`+1y`, above 3%) and either this year's growth is a rebound (`0y` > 1.5× the 5Y rate) or the 5Y rate is 20%+, it is capped at next year's growth (source tag `fy1_cap`). Below 20% with no rebound, single-year estimates are too noisy to cap with. When next year is a dip rather than the trend, the cap is the higher trend rate instead (see *Next year as a dip* below), never above the uncapped rate.

This prevents fantasy projections (e.g., TSLA 40% growth with 1% fundamental support) from making expensive stocks appear cheap, while trusting analyst consensus when it aligns with demonstrated performance.

**Why the next-year cap.** Both 5Y sources are measured from today's earnings: Yahoo's growth is reverse-engineered from its PEG (`forward PE / PEG`) and FMP's is the CAGR of its estimate series. After a trough they include this year's rebound (MCHP, Oct 2026: +122% this year, +26% next, "5Y" 70%; Yahoo's PEG for ON implied 96%). The ROI projection starts from forward EPS (NTM, which leans on next fiscal year's estimate) and already holds that rebound, so compounding the 5Y rate on top counted it twice, and the low PEG it produced also pushed such names to the top of the screen. The 2Y fallback has the same problem (WK: 2Y CAGR lifted by +89% this year). For 20%+ growth a 5Y rate above next year's means growth accelerating for 5 years, which rarely happens (ALNY 63% vs +41% next year, HUBS 40% vs +27%). Because the cap changes the growth itself, PEG, the reconstructed PEG history, Dev(SD) and the ranking all use the capped rate. It costs one extra Yahoo request per ticker (the earnings estimates; already fetched for the 2Y fallback).

**Next year as a dip.** Capping at next year's EPS growth assumes next year is the trend. When it is a dip instead, one slow year was compounded for all five (META, Oct 2026: FY2025 EPS was cut by a one-off ~$16B tax charge, so this year reads +32%, while next year is only +10% because of AI depreciation, giving a capped 9.8%, PEG 2.14 and a 7.4% base ROI under the risk flag). The cap is therefore the higher of next year's EPS growth and a trend rate, never above the uncapped rate:

- **With FMP estimates:** analysts' EPS CAGR from next fiscal year (the year forward EPS covers and the projection starts from) to their last estimate year. For META that is 2027 → 2030 = 17.3% (2028 +16%, 2029 +25%), giving PEG 1.21 and a 14.8% base ROI. The same FMP request feeds the 5Y source.
- **Yahoo only:** next year's revenue growth. EPS growing slower than revenue is a margin squeeze rather than a slowdown. META: revenue +20.6% next year → 20.6%, PEG 1.02, 13.1% base ROI.
- **Why the 5Y rate is not simply rebased past the rebound:** for MCHP and ON, Yahoo's figure is not a real five-year CAGR, so rebasing it implies 60–146%/yr after next year.

Rebounds are unaffected, because their EPS outgrows revenue (MCHP: EPS +26% vs revenue +16% next year; ON: +41% vs +13%). Across Nasdaq 100 + SMH + IGV + SCHD (273 tickers, Yahoo only), 11 of the 56 capped names move, all with next-year EPS growth below revenue growth: META 9.8% → 20.6%, AVPT 10.0% → 20.4%, NFLX 6.1% → 11.2%, PLTR 44.7% → 49.7%, DDOG 17.7% → 22.5%, and small moves for THFF, FTNT, AAPL, ADM, PFG and MPWR. It costs one more Yahoo request per capped ticker (the revenue estimates).

## Trailing EPS Trend

Next to the forward estimate, the charts and the portal show what reported EPS has actually done: **5Y Growth (fwd)** is the analysts' estimate above (the growth in the PEG), **5Y Trend (trl)** the trailing trend. It is Barra's historical earnings growth: the OLS slope of the last 5 annual EPS values on time (years), divided by their mean absolute EPS, in %/yr.

| | |
|---|---|
| **Annual EPS values** | Diluted EPS of the last 4 fiscal years plus the trailing 12 months to the latest quarter, when one was reported after the last fiscal year; otherwise the last 5 fiscal years. Each sits at its period end, so the regression runs on real time. |
| **Why not a CAGR** | Every year counts, so one bad year moves the trend less than it moves a CAGR's endpoints, and a loss year or a sign change needs no special case (a CAGR is undefined there). With 5 annual values the result stays near ±100%/yr at most. |
| **Data** | No extra requests: Yahoo's annual and quarterly statements the PEG history already reads (split-adjusted, signed), and the SEC download it already makes. Yahoo lists 4 fiscal years; SEC 10-K values fill the years it lacks, divided by the splits since they were filed (NVDA FY2022: 3.85 → 0.385), and only when SEC and Yahoo agree on every year both have (a pre-IPO per-share figure is on the old share count: CAVA 2022, -44.41 vs Yahoo's -0.61). |
| **Since Dec 2026** | Yahoo's statements no longer carry any EPS or share-count rows (on every yfinance version; its fundamentals API returns them empty). The trend then reads the SEC 10-K years as filed, split-adjusted, plus the Yahoo quote's trailing EPS at its latest quarter for the TTM (it matched the 4 quarters' sum: MSFT 19.16, PYPL 5.24). The same values stand in for Yahoo's 4 years in the PEG history, and the income grade takes its EPS line from the SEC 10-Qs (a fiscal Q4 is the 10-K's year less the 9 months to Q3) and asks SEC for a quarter newer than Yahoo's every time. Companies that file no 10-K (TSM) show no trend. |
| **Shorter histories** | The label carries the years of EPS behind the trend: the quarters from the first period's start to the last one's end, rounded up to whole years (3 quarters → 1Y, 5 → 2Y, at most 5Y). Under 2 annual values the single quarters are regressed instead. |

Examples (Nov 2026, fwd vs trl): AAPL 8.8% vs 9.8%, MSFT 14.4% vs 20.0%, COST 7.8% vs 11.6%, NVDA 51.9% vs 60.4%, INTC 21.1% vs -52.8% (losses in 2024-26), PLTR 46.3% vs 76.8% (losses to profits), FIG 7.3% vs -76.7% over 4Y. The line is left out for rows from before it and when there is no EPS history.

The reverse DCF weighs the forward estimate against the trend (`ui/quick.py`, `trend_vs_forecast`; the portal's Quick Overview, its AI overview and the daily scan's thread):
- **Below the trend** (NVDA, AMD) is history backing it: a bigger base grows slower. Growth above 30%/yr is then "achievable", not "a stretch".
- **Well above it** (8+ points and 1.5× the trend) needs a re-acceleration, and a falling trend (INTC, TSLA) a turnaround. Either makes the assumptions "a stretch".
- **A sharp slowdown** (8+ points under it, at most 0.6× the trend: PYPL 7.8% vs 20.4%) is a high red flag, a possible thesis break. A one-off gain in the trailing 12 months can trip it too (GOOGL, 18.4% vs 36.4%).

The chart's stats box is 24 characters wide for the `(fwd)` label, and shows the bull and bear ROIs on one line in whole percent (`- Bull/Bear ROI %: 47/29`, under Base ROI, like the 6M edge's line), so it is no taller than before.

## Historical Forward PEG Reconstruction

Historical PEG statistics (Mean, SD, deviation) compare today's PEG against where the stock has traded over 5 years. Free data sources only provide historical *trailing* EPS, which is contaminated by one-time gains (e.g., investment mark-ups) and low-base explosions (recently profitable companies show absurd trailing PEs). Naively dividing historical trailing PE by today's growth estimate inflates the historical mean and makes such stocks look falsely cheap (e.g., PLTR's mean PEG computed that way is ~6 vs ~1.8 in reality).

Instead, the engine **reconstructs the historical forward PEG** each month over 5 years ("Method B2"):

| Component | Formula | Rationale |
|---|---|---|
| **Forward EPS proxy** | `fwd_eps_now × √(rev(t)/rev(now) × eps(t)/eps(now))` | Walks today's forward consensus back in time. Revenue ratio = business scale (immune to one-time gains); EPS ratio = margin/share-count trajectory. The geometric mean halves the impact of one-time items in trailing EPS. |
| **Blended growth** | `max((k × realized_rev_CAGR + (5−k) × proj_5Y) / 5, 4%)` | k years back, an investor's 5Y view covered k years that have since happened (realized revenue CAGR, clean data) plus (5−k) years still ahead (today's projection). |
| **PEG(t)** | `(price(t) / fwd_eps_proxy(t)) / blended_growth(t)` | Historical forward PEG as the market would have seen it. |

The **4% growth floor** prevents denominator blow-ups for mature/shrinking businesses whose realized revenue CAGR is near zero or negative (e.g., dividend names in SCHD).

TTM revenue comes from SEC EDGAR quarterly filings (same companyfacts download as quarterly EPS, most-recently-filed value per period). When revenue data is unavailable (some banks, missing CIK), the engine falls back to the legacy trailing-PE-based series, then to PE volatility. Both are put on the forward basis (trailing PE × today's trailing/forward EPS, i.e. B2 without the revenue term; PE volatility on forward EPS), the basis of today's PEG and of the terminal multiple, which prices forward EPS 5 years out (forward EPS × 5 years of growth). A trailing history there made growers look cheap against their own past (ASML, Oct 2026: forward PEG 1.03 vs a trailing mean of 1.76) and counted a year of growth twice in the ROI.

Validated against ~200 tickers (Nasdaq 100 + SCHD): the reconstructed forward EPS proxy lands within ±26% median error of the EPS actually realized 12 months later, and corrects 3–8× mean-PEG distortions for names with distorted trailing EPS history (PLTR, AMD, WDAY, MRK, PANW, AXON) while leaving stable compounders (PEP, KO) unchanged.

## Balance Sheet Credit Rating

Assigns a synthetic S&P-style credit rating (AAA → D) using [Damodaran's interest coverage methodology](https://pages.stern.nyu.edu/~adamodar/New_Home_Page/valquestions/syntrating.htm), adjusted by leverage and liquidity metrics.

| Metric | Formula | Interpretation |
|---|---|---|
| **IntCov** | Operating Income / Interest Expense (TTM) | How many times over a company can pay its interest. Higher = safer. |
| **ND/EBITDA** | (Total Debt − Cash) / EBITDA (TTM) | Years to repay net debt from earnings. Negative = net cash position. |
| **Cash/Debt** | Cash & Equivalents / Total Debt | Liquidity buffer. >1 means more cash than debt on hand. |
| **Svc/FCF%** | Interest Expense / Free Cash Flow × 100 (TTM) | What % of free cash flow is consumed by debt service. Lower = better. |

The primary rating is derived from the interest coverage ratio (Damodaran's published lookup table), then adjusted ±1-2 notches based on the secondary metrics. The AI narrative incorporates the credit rating when assessing risk.

## Technical Timing

Computes trend, momentum, and accumulation signals from 1-year daily price history to identify favorable entry points for top picks.

| Signal | Condition | Interpretation |
|---|---|---|
| **BULLISH** | Price > EMA50 > SMA200 | Strong uptrend, momentum confirmed. |
| **NEUTRAL** | Price > SMA200 but EMA50 < SMA200 | Above long-term support but trend not fully confirmed. |
| **BEARISH** | Price < SMA200 | Below long-term support, caution warranted. |
| **ACCUMULATION** | Non-bearish + (RSI < 45 or near SMA200) + ATR compression | Low-volatility consolidation near support — ideal entry window. |

| Metric | Formula | Interpretation |
|---|---|---|
| **RSI** | 14-period Relative Strength Index | Momentum oscillator (30=oversold, 70=overbought). |
| **SMA200** | Price vs 200-day Simple Moving Average (%) | Distance from long-term trend. Positive = above support. |
| **ATR Compression** | Current ATR / 3-month average ATR | <1 = volatility contracting (coiling for a move). |
| **Accumulation Zone** | SMA200 ± 1 ATR | Price band around long-term support — natural entry range. |

The accumulation zone and signal are displayed on per-ticker charts and fed to the AI narrative for entry timing context.

## 6M Directional Edge

Runs a 180-day backtest per ticker using order flow intensity, IV-derived expected moves, trend/regime detection, and relative strength scoring to determine which direction (bull or bear) has a statistical edge.

```
📉 TECHNICAL TIMING + 6M DIRECTIONAL EDGE
────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ticker Signal        RSI  SMA200   ATR   Accum Zone  Bull Acc  Bull P&L  Bear Acc  Bear P&L   Edge
────────────────────────────────────────────────────────────────────────────────────────────────────────
  MSFT   BEARISH        60     -8%  0.96    $422-$445    73%(22)   +4.02%    47%(68)   +0.44%   BULL
  META   BEARISH        48     -7%  1.27    $610-$662    38%(37)   -0.68%    53%(70)   -0.54%   BEAR
  KLAC   NEUTRAL        33    +17%  1.03    $170-$195    63%(92)   +2.52%    67%(30)   +3.57%   BEAR
  MU     NEUTRAL        39    +60%  1.06     $85-$100    66%(108)  +4.46%    47%(32)   -4.22%   BULL
────────────────────────────────────────────────────────────────────────────────────────────────────────
  💡 BULL edge → sell cash-secured puts on dips | BEAR edge → sell covered calls on bounces
```

**Options income application:**

| Edge Direction | Strategy | Rationale |
|---|---|---|
| **BULL** (>60% acc) | Sell cash-secured puts on dips | Stock statistically moves up — put expires worthless or you get assigned at a great entry |
| **BEAR** (>60% acc) | Sell covered calls on bounces | Stock statistically moves down — call expires worthless, you collect premium on existing long position |
| **Neither** (<55%) | No options income | Low-conviction — edge is not reliable enough to sell premium against |

The directional edge is incorporated into the AI narrative, displayed on per-ticker charts, and printed in the technical timing table for `--top` picks.

## 5Y ROI Projections

Projects annualized 5-year returns under three scenarios (Bull, Base, Bear) using a **terminal multiple framework** that accounts for growth deceleration, both in the 5 years of EPS growth and in the terminal multiple.

**Terminal Growth Decay** — higher current growth rates receive more aggressive deceleration assumptions:

| Current Growth | Decay Exponent | Example: 40% → Terminal |
|---|---|---|
| < 20% | 1.0 (no decay) | 15% → 15% |
| 20–30% | 0.95 | 25% → 21.3% |
| 30–50% | 0.90 | 40% → 27.7% |
| 50%+ | 0.85 | 60% → 32.5% |

**EPS path** — EPS grows from forward EPS for 5 years, with the yearly growth **fading linearly** from today's estimate (year 1) to the decayed terminal growth above (year 5), the growth the terminal multiple is priced on. Below 20% nothing fades. Compounding the full estimate for 5 years while pricing the multiple on decayed growth was internally inconsistent and overstated hypergrowth names (ALAB at 86%: 22.5× EPS in 5 years flat, ~12× faded; 45% growth compounds like ~37.8%/yr). The "Base ROI math" lines (AI prompt, Quick Overview) quote this equivalent yearly rate and the fade.

**Terminal PEG** — the multiple assigned at maturity:

| Growth Regime | Terminal PEG Formula |
|---|---|
| Mature (< 20%) | `min(2.5, 28 / growth, mean_peg)` — i.e. mean PEG capped at 2.5 **and** at a 28x terminal PE |
| High-growth (20%+) | `min(mean_peg, max(0.8, 1.5 - 0.5 × (growth/30 - 1)))` |

The **28x mature terminal PE cap** exists because mature names get no growth decay, so terminal PE = PEG × growth, and a stock whose reconstructed PEG history is inflated by years of depressed earnings (AMZN's capex build-out: mean PEG 2.9 → 40x; ISRG, NTNX, WSO: 45–48x) would otherwise be assigned a maturity multiple far above peers with the same growth (MSFT 22x, GOOG 28x). 28x is where the high-growth formula lands at exactly 20% growth (1.67 PEG × 17.2% decayed growth ≈ 28.7x), so the terminal PE is now continuous across the regime boundary, and it sits at roughly the 90th percentile of terminal PEs across Nasdaq 100 + IGV + SMH + SCHD. The cap only binds when `growth > 11.2%` (below that `28 / growth > 2.5`), so low-growth compounders whose PEG is structurally high (AAPL, COST, KO) are unaffected, and names whose own history already implies < 28x (MSFT, GOOG) are unchanged. In a 267-ticker scan it re-rated 32 names, all mature stocks previously assigned 30–50x.

**ROI Scenarios:**

| Scenario | PEG Used (current PEG ≤ historical mean) | Interpretation |
|---|---|---|
| **Bull** | `terminal_peg + 0.5 × SD` | Market re-rates above mean — multiple expansion. |
| **Base** | `terminal_peg` | Mean reversion — fair value at maturity. |
| **Bear** | `min(curr_peg, max(terminal_peg - 0.5 × SD, 0.5 × terminal_peg))` | No re-rating or compression — market stays skeptical. |

The bear case never sits above the base case or above today's PEG, so `Bull ≥ Base ≥ Bear` always holds. It used to be floored at an absolute 0.5 PEG, which put bear above base whenever the historical mean PEG was under 0.5 (NVDA, Oct 2026: base 44.2%, bear 48.2%) and assumed an upward re-rating even in the bear case whenever today's PEG was under 0.5 (ALNY, HUBS, MCHP, WK). The floor is now proportional (at most halving the base PEG), like the above-mean branch below.

When the stock already trades **above** its historical mean PEG, mean reversion would assume a *de-rating* — and for names whose reconstructed history is distorted (e.g. a memory cyclical whose trough EPS drags the 5Y mean PEG toward zero, MU) it produces absurd terminal multiples. In that case the scenarios anchor on **today's multiple holding** instead (the growth-regime cap on the terminal PEG still applies):

| Scenario | PEG Used (current PEG > historical mean) | Interpretation |
|---|---|---|
| **Bull** | `min(curr_peg, cap)` | Today's multiple holds through maturity. |
| **Base** | `bull − 0.5 × SD` (≥ 50% of bull) | Mild compression from today's level. |
| **Bear** | `bull − 1.0 × SD` (≥ 25% of bull) | Meaningful compression — market cools on the story. |

The AI prompt's "Base ROI math" line uses the same scenario logic, so the implied terminal PE it cites always matches the Base ROI shown.

**Final formula:** `ROI = ((terminal_peg × terminal_growth × projected_EPS) / current_price) ^ (1/5) - 1 + dividend_yield`, with `projected_EPS = forward_EPS × Π(1 + gₜ)` over the faded path `g₁ … g₅`.

**Dividend yield** — the EPS × multiple projection is a price return only, so a dividend payer's total return was understated by its yield (a 10% price return plus a 2% yield is a 12% total return). The cash dividend yield is therefore added to all three scenarios equally, so it lifts Bull, Base and Bear by the same amount and never changes their order. Notes:

- The yield is the forward `dividendRate / price` from Yahoo, falling back to `trailingAnnualDividendYield`.
- Buybacks are not added: they shrink the share count and so are already in EPS growth.
- When the payout ratio is above 100%, the yield is scaled down by it (`yield / payout`), since that part of the dividend isn't covered by earnings and is unlikely to last.
- A yield above 25% is treated as a data error and ignored.
- Every ROI consumer sees the total: the 9% base ROI risk flag (`--excl-bad`), the ranking tables, charts, the AI prompt and the portal.
- The index bar it is compared against (the benchmark chart's "index floor", the portfolio chart's QQQ / S&P 500) is a total return too: the benchmark ETF's 5Y CAGR from dividend-adjusted closes. The S&P 500 is SPY, not `^GSPC`, a price-only index (Oct 2026: 13.7% vs 12.2%).
- The yield is reported as `DivYield` and shown as its own line in the chart's stats box when non-zero. The portal labels the projection "incl. X% dividend", and the Quick Overview / AI "Base ROI math" lines split the base ROI into dividend yield + price return.

Effect (Oct 2026), base ROI before → after: PEP 14.0% → 18.8% (4.8% yield), PAYX 13.9% → 18.6% (4.7%), MDLZ 26.5% → 30.0% (3.5%), KO −2.9% → −0.4% (2.5%), TXN 19.5% → 21.6% (2.1%), ADI 23.4% → 24.5%, MSFT 13.4% → 14.1%, AVGO 18.2% → 18.9%, NVDA 32.3% → 32.7%.

**Effect (Oct 2026, `--top 8 --excl-bad` on Nasdaq 100 + SMH + IGV, 22 tickers, base ROI before → after):** MCHP 82% → 35%, ALNY 80% → 55%, HUBS 72% → 52%, ALAB 68% → 28%, WK 62% → 32%, NXPI 50% → 40%, ADI 36% → 24%, TXN 31% → 20%, NVDA 44% → 37% (bear 48% → 29%); names growing under 20% without a rebound (ADSK, INTU, MDLZ, PAYX, PEP, TRI, DSGX, QTWO) are unchanged. Base ROIs still above 50% (HUBS, ALNY, ON) come from a deep discount to the stock's own historical multiple plus 27–41% next-year growth, i.e. the mean-reversion thesis rather than a data artifact.

**EPS Base Selection** — the projection base uses forward EPS to reflect the market's current pricing of near-term earnings trajectory (e.g., AMD's AI shift). Falls back to trailing EPS only when forward EPS is unavailable or negative (temporary headwinds).

**Forward EPS = NTM.** Forward EPS (and so FwdPE, PEG, the reconstructed PEG history and the projection base) is next-twelve-months consensus: this fiscal year's and next fiscal year's estimates (Yahoo's `0y` / `+1y`) weighted by the share of the coming 12 months each covers. Yahoo's own `forwardEps` is next fiscal year's, 12 to 24 months out depending on the fiscal calendar: NVDA in Oct 2026 = the year ending Jan 2028, 13.5x, vs ~15x NTM (Yahoo's website shows Morningstar's ~25x, roughly this fiscal year). NTM puts every name the same distance ahead, so FwdPE and PEG compare alike, and so do the absolute terminal caps (the 28x mature PE, the high-growth PEG ceiling). Elsewhere the base cancels out: the PEG history is scaled from the same forward EPS, so the ROI does not depend on it (NVDA: 42.8% base on FY+1, NTM or this year). The 5Y growth is still Yahoo's `forwardPE / PEG`, the PE its PEG is paired with. The price in 5 years is the terminal forward PE × forward EPS then, i.e. 5 years of growth on today's forward EPS (`^5`, not `^4`: a forward multiple on year-5 EPS would drop a year).

This prevents hypergrowth companies (LYFT, CELH) from producing fantasy ROIs by capping terminal PE at realistic levels (~32–39x), while leaving mature compounders (MSFT, PEP) unchanged.

## Web Portal & Local AI Overview

`python -m ui.server` serves a dark-mode web UI for single-ticker lookups, with an optional AI overview streamed from Splash (via `inference-switchboard`) or a local LM Studio server. With `--lan` or `--public` it also serves a stats page on port 190, for LAN / Tailscale clients only (requests per minute, lookup latency, rejections, caching, popular tickers, AI speed over a rolling 30 days; DAU and MAU over a rolling year). See [ui/README.md](ui/README.md). Its **AI inference queue** and **Local AI tuning** sections have the M6 Mac mini benchmarks and the settings to use on new hardware:
- prefill vs decode speed for Qwen4-35B-A3B, dense 27B, Inkling-2-Mini and Flash-Next on Splash
- the prefix-cache behaviour and priming
- the prompt rules
- the model comparison and low-watermark sizing (`--llm-parallel 4`, `--llm-reasoning low`, `--llm-rpm 12` default for Qwen4-35B-A3B; `40` with `reasoning=off` / `20` for 27B)

`python ui/tests/llm_bench.py --llm-url http://HOST:1234 --llm-model MODEL --conc 1,2,4` re-runs the benchmark.

## Testing

```bash
python -m pytest test_unit.py -v
```

Unit tests covering all modules:

| Module | Coverage |
|---|---|
| `engine/lynch_pin_core.py` | Growth derivation, PEG statistics, PE volatility fallback |
| `engine/growth_estimator.py` | Yahoo/FMP blend, fundamental cap, fallback logic, rate limiting |
| `engine/income_statement_grader.py` | YoY growth, item grading, letter grade assignment |
| `engine/balance_sheet_grader.py` | Coverage-to-score mapping, notch adjustments |
| `engine/technical_timing.py` | Trend detection, RSI, ATR compression, accumulation zone, signal labels, 6M directional edge |
| `engine/ai_research.py` | Prompt building (index & portfolio modes), format helpers, ticker parsing, 5-tier AI fallback chain (paid Gemini → free Gemini best → free Gemini backup → OpenRouter free → Meta paid) |
| `engine/portfolio.py` | Holdings parsing (dedupe/sum, malformed lines), market-value weights, harmonic/arithmetic roll-ups, weighted median, weighted grades |
| `graphics/visualizer.py` | Benchmark resolution, output directory creation, portfolio X-ray plot, slice grouping |
| `social/x_publisher.py` | Media upload, retry logic, tweet creation |
| `social/threads_publisher.py` | Truncation, container creation, threading, topic tags |
| `main.py` | Sentiment parsing, ticker regex, cashtag removal, IDX mapping, portfolio helpers (price extraction, weight sort, flag exclusivity, Grok closer) |

## Dependencies

- `yfinance`, `curl_cffi` — market data
- `pandas`, `numpy`, `scipy` — analysis
- `matplotlib` — charting
- `google-genai` — Gemini AI
- `tweepy` — X API
- `requests` — Threads API (Meta Graph API), OpenRouter API
- `pytest` — testing

## License

MIT — see [LICENSE](LICENSE).
