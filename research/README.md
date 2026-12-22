# Does the scan's ranking signal predict returns?

**No reliable signal found.** Ranked by PEG deviation, cheap names did no better than their list over the next 3 or 12 months, in 2013-2026, on any list in both halves of the period. Run on 21 Dec 2026 with `MODEL_VERSION` 3.

```bash
venv/bin/python research/fetch.py                  # once, 3-5 minutes: prices and SEC filings, to ~/.cache/lynchpin-research
venv/bin/python research/signal_study.py --build   # about 30 seconds
venv/bin/python research/signal_study.py --live    # today's real engine against the rebuilt signal
venv/bin/python research/signal_study.py --sorts   # top 8 sorted by projected ROI instead of deviation
```

## Method

- **At every month end since 2013** the engine's own formulas run on what was known that day: prices up to it, SEC figures filed before it (restatements only once filed), splits from their exact dates. 528 companies, 60,847 company-months.
- **Growth estimates** are the one input with no free history. Three stand-ins known at the time replace them: 3-year revenue growth, the mean of 3-year revenue and EPS growth, and 12% for everyone.
- **Forward EPS is not missing:** it scales today's PEG and the whole rebuilt history alike, so it cancels out of the deviation.
- **Ranges** in brackets are 5th-95th percentiles from resampling whole years, because neighbouring months share most of their return window. 12-month results rest on about 13 separate periods.
- **Two halves:** a rule counts only if it holds before and after July 2019.

## Is the rebuilt signal the real one?

Against the live engine on 21 Dec 2026 (70 Nasdaq 100 and chip names):

| Growth used | Rank correlation with the live deviation | Of the 20 cheapest, in common |
|---|---|---|
| The engine's own estimate | 0.98 | 18 |
| 12% for everyone (main version) | 0.79 | 14 |
| Revenue and EPS growth | 0.68 | 13 |
| Revenue growth | 0.59 | 11 |

The rebuild is right; the stand-in is close, not the same. The main version was chosen for this table, not for its returns.

## Results

**Deviation.** Rank correlation of cheapness with the return after it (0 = none; a control that peeks at next year's EPS growth scores +0.18 [+0.16, +0.20], so the test can find a signal):

| | S&P 500 members | All names |
|---|---|---|
| 3 months | -0.00 [-0.03, +0.02] | -0.01 [-0.04, +0.02] |
| 12 months | -0.01 [-0.06, +0.04] | -0.02 [-0.07, +0.02] |

**The scan's rule**, top 8 by deviation after its PEG and ROI filters, 12 months, points above the list's average:

| List | All years | Before July 2019 | After |
|---|---|---|---|
| Chips (smh) | -4.1 [-8.8, +1.8] | -3.1 | -4.9 |
| Software (igv) | +0.5 [-2.9, +3.9] | -3.7 | +4.5 |
| Nasdaq 100 | -2.3 [-5.8, +1.2] | +0.6 | -5.1 |
| Dividend (schd) | +0.7 [-2.0, +3.5] | -2.4 | +3.8 |
| FinTwit | -4.5 [-7.3, -1.5] | -6.4 | -2.6 |
| S&P 500 members | -0.3 [-4.5, +4.2] | -2.8 | +2.2 |

**Other signals tried** (best fifth, 12 months): PEG, base ROI and earnings yield did no better than average before July 2019 (mostly worse) and better after, so none passes. Past-year winners and losers among S&P 500 members: ranges that include zero. Cheap *and* rising did worse than cheap and falling, not better.

**Sorting by projected ROI instead** (same filter, top 8, 12 months, six lists x three growth stand-ins = 18 cases). Against the list's average, ROI was reliably ahead in 1 case and reliably behind in 4. Against the deviation sort it was ahead in 7 of 18 before July 2019 and 14 of 18 after, so it does not pass either.

**Base ROI against the 5 years that followed** (revenue-growth stand-in; projections leave out dividends, actual returns include them):

| Projected, %/yr | Median actual, %/yr | Reached the projection |
|---|---|---|
| 10-15 | 12.7 | 51% |
| 15-20 | 11.8 | 31% |
| 20-30 | 12.6 | 18% |
| over 30 | 15.1 | 7% |

Any stock in the data, whatever its projection, made 20%/yr or more 24% of the time and 30% or more 8% of the time: a high projection did not improve the odds.

The rebuilt ROI is a rougher copy than the deviation: 0.44 rank correlation with the live one, because the ROI depends far more on the growth estimate. The other two stand-ins say the same, though: projections over 30% were reached 5% and 4% of the time.

## Limits

- **Not the live signal itself.** Analysts' estimates could add something these stand-ins miss. A strong effect would still have shown; a small one cannot be ruled out.
- **Survivors only.** The lists are today's. Companies that failed or were bought are missing, which flatters beaten-down names; later winners are in the lists before they had won, which flatters expensive ones. S&P 500 members count only from the day they joined, which removes the second bias, not the first. Actual 5-year returns are too high for the same reason.
- **5-year results** rest on about 2 separate periods, both mostly rising markets.
- **Left out:** the income and credit grade filters, the cyclical model, foreign filers without 10-Qs, companies with trailing losses, trading costs.
- **Many comparisons:** about 1 in 10 ranges would miss zero by chance alone. A lone marked result is not a finding.

## Recommendation

Keep ranking by deviation if it makes good threads, but do not present it as an edge. No other signal tested here is reliable enough to replace it. The one change the data supports is to stop leading with the 5-year ROI as if it were a forecast.
