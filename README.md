# The Lynch Pin

A Peter Lynch-inspired **GARP (Growth at a Reasonable Price)** stock screener and Quant Portal that calculates forward PEG ratios, historical valuation statistics, cycle-aware 5-year DCF/ROI projections, income statement & balance sheet grades, technical timing, and optional AI narratives — with dark-mode charts and automated X / Threads publishing.

## Project Structure

```
.
├── database/              # Ticker lists (one symbol per line: mag7, nasdaq_100, smh, igv, schd, sp500)
├── engine/
│   ├── lynch_pin_core.py           # Core GARP engine (NTM PEG, reconstructed 5Y PEG history, ROI)
│   ├── cyclical_roi.py             # Continuous 4-lever cyclical ROI normalization & regime classifier
│   ├── product_market.py           # Product markets (memory, analog chips) that stand in for a short history
│   ├── growth_estimator.py         # Multi-source 5Y EPS growth (Yahoo + FMP + fundamental/FY1 caps)
│   ├── statements.py               # Yahoo statement rows by every name Yahoo has used (revenue, EBITDA…)
│   ├── income_statement_grader.py  # Quant income statement waterfall grader (A++ → D)
│   ├── balance_sheet_grader.py     # Synthetic credit rating (Damodaran methodology, AAA → D)
│   ├── technical_timing.py         # Trend, momentum, accumulation zone & 6M directional edge
│   ├── portfolio.py                # Holdings parser, market-value weights & weighted roll-ups
│   ├── scan_health.py              # Yahoo 429 counter, per-ticker outcomes & post-safety gate
│   └── ai_research.py              # 5-tier AI batch narrative generation
├── graphics/
│   ├── visualizer.py               # Dark-mode valuation, benchmark & portfolio X-ray charts
│   └── market_valuation.py         # S&P 500 Shiller PE & forward PEG charts
├── social/
│   ├── x_publisher.py              # Threaded X (Twitter) publisher with partial-thread resume
│   └── threads_publisher.py        # Threaded Threads (Meta) publisher
├── ui/                             # Quant Portal web server, interactive DCF, Trading View & native Rust charts
├── experimental/                   # Quant trading research (order flow, IV surface, backtesting)
├── main.py                         # CLI entry point
└── run_lynch.sh                    # Automated daily scheduler (cron/launchd)
```

## Usage

```bash
python main.py --src database/mag7.txt --top 5 --excl-bad --research --plot --post
python main.py --portfolio my_holdings.txt --research --plot --post
python main.py --src database/smh.txt --top 8 --excl-bad --post --post_threads --dry-run   # everything except posting
```

| Flag | Description |
|---|---|
| `--src` | Path to ticker file (default: `database/mag7.txt`) |
| `--top N` | Limit output to top N stocks by PEG deviation (when the scan's index ETF closed 10%+ below its high: half by PEG deviation, half by drop from the all-time high); runs full deep analysis (FMP, grades, technicals, edge) |
| `--excl-bad` | Exclude risk-flagged (`*`) tickers, income grade < B, and credit rating < BBB |
| `--portfolio FILE` | Analyze every holding in `FILE` (`TICKER, SHARES` per line) and roll up weighted metrics (incompatible with `--top`, `--excl-bad`, `--weekly`) |
| `--research` | Generate AI narratives per ticker |
| `--plot` | Output dark-mode charts to `tmp/` |
| `--post` / `--post_threads` | Publish full analysis thread to X / Threads |
| `--dry-run` | Run everything (AI included) and print threads without posting, archiving, or pushing images |
| `--force-post` | Post even when Yahoo throttling left the scan incomplete |

## Scan Health

`engine/scan_health.py` tracks Yahoo rate-limit (429) errors and classifies every ticker (`analysed`, `no GARP data`, `no quote`, or `throttled` — retried at 60 s / 180 s, stopping after 3 consecutive failures). A 429 during later deep-analysis stages marks a pick **degraded**.

With `--post` / `--post_threads`, a run refuses to post (exit `2`) if >10% of tickers were throttled, >50% had no quote, or any top pick is degraded (`--force-post` overrides). **Exit codes:** `0` done, `1` no data / bad input, `2` incomplete scan, `3` posting failed. Partial X threads save state to `tmp/x_thread_resume.json` and can be finished via `python -m social.x_publisher --resume`.

## Environment Variables & AI Fallback Chain

| Variable | Required For |
|---|---|
| `FMP_API_KEY` | Multi-source 5Y growth enrichment ([financialmodelingprep.com](https://site.financialmodelingprep.com/register)) |
| `GEMINI_PAID_API_KEY` | Tier 1 paid/credit-backed Gemini key on a **separate** billing-linked GCP project (keeps `GEMINI_API_KEY` on free tier) |
| `GEMINI_PAID_MODEL` / `GEMINI_PAID_THINKING_LEVEL` | Optional Tier 1 overrides (defaults: `gemini-4-neon`, `MEDIUM`) |
| `GEMINI_API_KEY` | Tiers 2–3 free-tier Gemini (`--research` / `--post` and web portal) |
| `OPENROUTER_API_KEY` | Tier 4 free fallback ([openrouter.ai/keys](https://openrouter.ai/keys)) |
| `META_API_KEY` (or `MODEL_API_KEY`) | Tier 5 paid last-resort fallback ([dev.meta.ai](https://dev.meta.ai)) |
| `X_API_KEY`, `X_API_SECRET`, `X_ACCESS_TOKEN`, `X_ACCESS_SECRET` | `--post` |
| `THREADS_ACCESS_TOKEN`, `THREADS_USER_ID`, `GITHUB_IMAGE_PATH` | `--post_threads` |

Narrative generation walks a **5-tier fallback chain** (3 attempts per tier; each tier joins only if its key is set):

1. **Paid Gemini** (`gemini-4-neon`, `GEMINI_PAID_API_KEY`)
2. **Free Gemini** (`gemini-3.6-flash`, `GEMINI_API_KEY`)
3. **Free Gemini Lite** (`gemini-flash-lite-latest`, `GEMINI_API_KEY`)
4. **OpenRouter Free Router** (`openrouter/free`, `OPENROUTER_API_KEY`) — streamed with reasoning deltas stripped; non-account errors re-roll another free model
5. **Meta Muse Spark 1.3 Contributor** (`muse-spark-1.3-contributor`, `META_API_KEY`) — low-cost paid safety net (~$0.0025 per 8-ticker batch; public market data only)

Transient errors (429/503) back off exponentially (30 s → 60 s, cap 120 s); billing, spend-cap, and daily-quota errors skip immediately to the next tier. All replies are normalized (`normalize_narrative`) and validated (`narrative_gaps`: non-empty `SENTIMENT:` plus every `$TICKER` block) before use.

## Posted Threads

Each thread is a header post, one reply per pick and a footer. `--dry-run` prints all of it and posts nothing.

- **Since last time** (`social/scan_archive.py`): a pick that another scan posted in the last 7 days gets a line such as `🔁 Since Dec 14: price +3.2%, PEG deviation -1.6SD → -1.2SD, base ROI still 28.9%`. The numbers come from `scans/<kind>/scan.json`, which must stay on the machine that runs the scans. Picks made by different model versions (`MODEL_VERSION` in `engine/lynch_pin_core.py`) compare on price only, so a formula change never reads as a market move: raise it with any change that moves the numbers.

## Portfolio Mode

`--portfolio FILE` runs a full portfolio X-ray from a `TICKER, SHARES` file (duplicate lots are summed; `#` comments ignored). Every position gets full deep analysis and is rolled up by market-value weight (`shares × price / total`; dollar values are never printed or plotted):

| Portfolio Metric | Aggregation |
|---|---|
| **PE, Fwd PE, 2Y Fwd PE** | Harmonic weighted mean `1 / Σ(wᵢ / PEᵢ)` (unprofitable names excluded, weights renormalized) |
| **PEG, Mean, SD, Dev(SD), 5Y Growth, ROIs** | Arithmetic weighted mean `Σ(wᵢ × xᵢ)` |
| **Median PEG** | Weight-aware median (cumulative weight reaches 50%) |
| **Income Grade / Credit Rating** | Ordinal letter score → weighted mean → nearest grade |

`--plot` outputs `tmp/portfolio_allocation.png` (weight donut, center weighted PEG + SD badge, weighted stats box, and QQQ / S&P 500 5Y CAGR comparison) alongside per-position charts. `--post` publishes a *Weekly Portfolio Update* main post, per-position replies sorted by weight, and a closing `@grok` review prompt.

## Valuation Framework

### 1. 5Y EPS Growth & Trailing EPS Trend

Forward 5Y EPS growth (`engine/growth_estimator.py`) blends consensus sources and guards against unsustainable or trough-rebound estimates:

| Source | Signal | When Used |
|---|---|---|
| **Yahoo PEG** | `Forward PE / PEG Ratio` | Always |
| **FMP Analyst Estimates** | 5Y forward EPS CAGR | `--top` / enriched mode (`FMP_API_KEY`) |
| **Fundamental Cap** | 3Y trailing Revenue CAGR + Margin Expansion + Buybacks | If avg > 1.5× cap → `0.6 × avg + 0.4 × cap` |
| **Short-term stand-in** | Compounded `0y` / `+1y` consensus EPS growth; above 10% it is held to next year's revenue growth (never below 10%) | No usable 5Y estimate: no Yahoo PEG, or one implying under 3% or over 150% a year. Labelled in the scan table and the portal |
| **Next-Year Cap (`fy1_cap`)** | Yahoo `+1y` consensus EPS growth (or FMP out-year / `+1y` revenue trend when next year is a one-off dip) | Caps 5Y rate after a rebound year (`0y > 1.5× 5Y`) or when `5Y ≥ 20%` |

Next to **5Y Growth (fwd)**, charts and the portal show **5Y Trend (trl)** — Barra's OLS slope of the last 5 annual diluted EPS values (SEC 10-K split-adjusted + TTM) divided by mean `|EPS|`. Unlike a CAGR, it handles loss years and sign changes cleanly. Reverse-DCF commentary weighs the forward forecast against this trailing trend to flag re-accelerations, turnarounds, or sharp slowdowns.

### 2. Historical Forward PEG Reconstruction

To avoid trailing-EPS distortions from one-off gains or low-base inflections, `engine/lynch_pin_core.py` reconstructs monthly 5-year **forward PEG** ("Method B2"):

| Component | Formula |
|---|---|
| **Forward EPS proxy** | `fwd_eps_now × √(rev(t)/rev(now) × eps(t)/eps(now))` |
| **Blended growth** | `max((k × realized_rev_CAGR + (5 − k) × proj_5Y) / 5, 4%)` |
| **PEG(t)** | `(price(t) / fwd_eps_proxy(t)) / blended_growth(t)` |

Forward EPS is **NTM consensus** (weighted blend of Yahoo's `0y` and `+1y` fiscal-year estimates), putting every company on the same 12-month horizon. Historical TTM revenue and EPS come from SEC EDGAR `companyfacts` (with Yahoo / PE-volatility fallbacks when unavailable): each sum covers 4 consecutive quarters, with fiscal Q4 taken as the 10-K's year less its first 9 months, and revenue follows the XBRL tag the company files today.

### 3. 5Y ROI Projections & Cyclical DCF Normalization

The engine projects 5-year annualized total returns (**Bull / Base / Bear**, plus **25/50/25 expected-wealth weighted return**) from NTM forward EPS and **automatically adapts between compounders and cyclicals** with zero extra HTTP calls.

#### A. Compounder / GARP Baseline (PEG Terminal Multiple)
For steady compounders (`w_cyc = 0`), EPS compounds over 5 years along a **linearly fading growth path** from today's estimate to a decayed terminal growth (`growth ^ decay`: `1.0` for `<20%`, `0.95` for `20–30%`, `0.90` for `30–50%`, `0.85` for `50%+`).

- **Terminal PEG:**
  - Mature (`<20%`): `min(2.5, 28 / growth, mean_peg)` (28× terminal PE cap, continuous across 20%)
  - High-growth (`≥20%`): `min(mean_peg, max(0.8, 1.5 − 0.5 × (growth/30 − 1)))`
- **Scenarios:**
  - When `curr_peg ≤ mean_peg`: Base = `terminal_peg`, Bull = `terminal_peg + 0.5σ`, Bear = `min(curr_peg, max(terminal_peg − 0.5σ, 0.5 × terminal_peg))`
  - When `curr_peg > mean_peg`: the premium over the mean fades — Base keeps half of it (`mean_peg + 0.5 × (curr_peg − mean_peg)`, capped like the terminal PEG), Bull is the higher of today's PEG (capped) and `base + 0.5σ`, Bear keeps a quarter. The two cases meet at the mean, and no scenario's return rises with the price
- **Total Return:** `ROI = ((terminal_peg × terminal_growth × projected_EPS) / price)^(1/5) − 1 + dividend_yield` (forward cash dividend yield from Yahoo, scaled down if payout >100%; index floors use dividend-adjusted ETF returns like `SPY`).

#### B. Continuous 4-Lever Cyclical Normalization (`engine/cyclical_roi.py`)
Pure PEG fails on peak/trough cyclicals (e.g., semiconductor memory or steel at cycle peaks trade at 4× forward P/E on unsustainable 60%+ peak margins, so PEG either extrapolates boom margins forever or locks them at a 3× exit P/E). Instead, the engine computes a continuous cycle weight `w_cyc = cyclicality × stretch ∈ [0, 1]` from 10 years of SEC 10-K / Yahoo financials:

- **`cyclicality`** requires real historical demand contractions: businesses with **0 revenue contractions** (>3%) over 10 years stay `COMPOUNDER` (`w_cyc = 0`), so capex cycles (`AMZN`, `META`), M&A amortization (`AVGO`, `SNPS`), or SaaS margin ramps (`CRM`, `NOW`, `NFLX`) are never misclassified as cyclicals. A single revenue contraction (e.g., 2020 COVID shock on `DIS`/`SBUX`) stays `COMPOUNDER` unless paired with a severe historical operating-margin bust (`≥45%` relative drop) AND a massive structural revenue/margin surge (`≥1.8×` 10Y trend), which triggers a moderate **Inflection** blend (`NVDA`, `AMD`). Only companies with **2+ revenue contractions** in 10 years plus meaningful operating-margin drawdowns classify as **Cyclical** or **Semi-cyclical** (`MU`, `NUE`, `CVX`, `MCHP`, `TXN`, `CAT`, `DE`).
- **`stretch`** measures how far NTM net margin sits from its 10Y median and how far NTM revenue sits from its 10Y log-linear secular trend.
- **Guardrails (`w_cyc = 0.0`, pure PEG unchanged):** compounders (`AMZN`, `CRM`, `META`, `MSFT`, `AAPL`, `COST`), `Financial Services` / `Real Estate`, young IPOs scaling from early startup losses (`PLTR`), and tickers with `<6` fiscal years of history, which are labelled `SHORT HISTORY` (`ASML`, `TSM`, `ARM`) because that says nothing about their cycle. Only true `CYCLICAL` peak stocks trigger cycle-peak / supply-glut warnings; `INFLECTION` and `COMPOUNDER` prompts focus on moat, execution, margin durability, and cash-flow risks instead.
- **Product markets (`engine/product_market.py`):** a company with `<6` fiscal years that sells into a listed cyclical market borrows that market's cycle: `SNDK` and `SKHY` from memory (`MU`, `WDC`, `STX`), `STM` from analog chips (`TXN`, `ADI`, `NXPI`, `MCHP`, `ON`). Cyclicality, normal margin and trend growth are medians over the others; its normal revenue is the median of its own years, each divided by how far the market stood from trend that year. A history of its own always wins. With their long history hidden, the 8 chip companies above all got the right class and a base ROI 6 points from the full-history one on average (14 as a compounder). Oil and gas producers did no better than as compounders (16 points against 15), so they are not listed.

When `w_cyc > 0`, Bear / Base / Bull scenarios smoothly blend `(1 − w_cyc) × PEG + w_cyc × Mid-Cycle` across four levers:

| Lever | What It Models |
|---|---|
| **1. Revenue reversion** | Bear reverts toward the 10Y secular trendline; Base holds an intermediate path; Bull holds peak demand (capped so extreme peaks don't compound boom revenue another +10%/yr). |
| **2. Margin normalization** | Net margin reverts partway (Base) or mostly (Bear) toward the 10Y median, with FCF margin anchored to historical FCF/NI conversion. |
| **3. Endogenous buybacks** | 5Y cumulative free cash flow (starting from the last four quarters' cash flow statements) minus dividends funds share repurchases (55% FCF allocation, capped at `−10%/yr`), lifting EPS even when top-line revenue normalizes. |
| **4. Inverse-margin exit P/E** | Applies cyclical P/E inversion: peak-margin Bull cases receive a **lower** exit P/E than normalized Base cases, while trough-margin earnings re-rate higher. |

- **Regime labels:** Valuation charts and portal cards show the detected regime directly in the header — e.g. `MSFT VALUATION (COMPOUNDER)`, `MU VALUATION (CYCLICAL)`, `NVDA VALUATION (INFLECTION)`, `CAT VALUATION (SEMI-CYCLICAL)`, `JPM VALUATION (FINANCIAL)`, `ASML VALUATION (SHORT HISTORY)` — and cyclical/inflection tickers with `w_cyc ≥ 0.25` get a phase badge (`Cyclical · Peak` / `Trough`) and cycle-aware Reverse DCF explanations in both `main.py` daily reviews and the portal.
- **Probability-weighted 5Y return:** Computed from expected 5-year terminal price (`0.25 × Bear + 0.50 × Base + 0.25 × Bull`), matching how investors weigh skewed cyclical outcomes.

#### C. Interactive Portal DCF Model (`ui/dcf.py` + `ui/static/dcf.js`)
Clicking **DCF model** on any ticker opens the live 5-year Bear / Base / Bull table alongside 5Y historical figures and multi-year Revenue / EPS / FCF charts:
- **Exact engine parity:** Prefilled scenarios reproduce the engine's Bear / Base / Bull ROIs identically (`0.00` drift). Every cell edit recalculates returns, 5Y price targets, buy-below prices (9% hurdle), and charts client-side in real time.
- **Presets (`Blended` / `Mid-Cycle` / `PEG`):** Shown on cyclical/inflection tickers to compare normalized vs. pure-PEG assumptions in one click.
- **Live Weighted bar (`25 / 50 / 25`):** Displays probability-weighted Return/yr (P/E & P/FCF), 5Y Price, and Buy Below price on every edit.
- **Paste JSON / Copy current:** Paste scenario JSON (e.g., from Section 6 of the portal's Deep Dive Prompt or any AI chat, including custom `weights`) directly into the model, or copy the current table as JSON.

## Fundamental & Technical Modules

- **Income Statement Grading (`engine/income_statement_grader.py`)** — Waterfall YoY comparison of Revenue, COGS, OpEx, Operating Income, and EPS against revenue growth → letter grade (`A++` to `D`).
- **Balance Sheet Credit Rating (`engine/balance_sheet_grader.py`)** — Synthetic S&P-style rating (`AAA` → `D`) from [Damodaran's interest coverage table](https://pages.stern.nyu.edu/~adamodar/New_Home_Page/valquestions/syntrating.htm) (`IntCov`), notched ±1–2 grades by `ND/EBITDA`, `Cash/Debt`, and `Svc/FCF%` (no free cash flow to pay interest from costs two). Coverage uses only quarters that report both operating income and interest; a company with net debt but no reported interest is charged 5% of it.
- **Technical Timing (`engine/technical_timing.py`)** — 1Y daily price trend (`BULLISH` / `NEUTRAL` / `BEARISH` / `ACCUMULATION`), 14-period `RSI`, `% vs SMA200`, `ATR Compression`, and `Accumulation Zone` (`SMA200 ± 1 ATR`).
- **6M Directional Edge (`engine/technical_timing.py`)** — 180-day backtest combining order-flow intensity, IV-derived expected moves, trend regime, and relative strength: `BULL` (>60% acc) favors cash-secured puts on dips; `BEAR` (>60% acc) favors covered calls on bounces.

## Web Portal & Local AI Overview

`python -m ui.server` serves the dark-mode Quant Portal for live ticker and portfolio lookups, interactive DCF modeling, Trading View candlestick charts, weekly track records, Deep Dive research prompts, and streamed local AI overviews (via Splash / `inference-switchboard` or LM Studio). With `--lan` / `--public` it also exposes a private LAN/Tailscale stats dashboard on port 190. See [ui/README.md](ui/README.md) for server flags, native Rust chart renderer details, and local AI tuning benchmarks.

## Testing

```bash
python -m pytest test_unit.py -q                           # Core engine, cyclical ROI, charts, publishers, CLI
python -m pytest ui/tests -q                               # Web portal, DCF model, native chart parity, benchmarks
cargo test --manifest-path ui/native/Cargo.toml --quiet    # Native Rust chart & indicator library
```

## Dependencies

- `yfinance`, `curl_cffi` — market data
- `pandas`, `numpy`, `scipy` — analysis
- `matplotlib`, `Pillow` — charting & previews (plus optional Rust toolchain for `ui/native`)
- `google-genai`, `requests` — Gemini, OpenRouter, Meta AI & Threads APIs
- `tweepy` — X API
- `pytest` — testing

## License

MIT — see [LICENSE](LICENSE).
