"""Quick Overview (ui/quick.py): the rule-based stand-in for the AI overview with --no-ai, and ↻ Refresh off."""
import copy
import re
import time

import pytest

from ui import quick
from ui.analysis import TickerAnalyzer
from ui.config import Settings
from ui.jobs import DayStore, JobManager
from ui.tests import fakes

KO_INFO = {"longName": "The Coca-Cola Company", "fullTimeEmployees": 65900, "city": "Atlanta", "state": "GA",
           "country": "United States", "website": "https://www.coca-colacompany.com", "beta": 0.342,
           "dividendYield": 2.46, "payoutRatio": 0.6246, "shortPercentOfFloat": 0.0095,
           "freeCashflow": 5218749952, "operatingMargins": 0.34873, "profitMargins": 0.28558,
           "recommendationKey": "buy", "targetMeanPrice": 94.65, "numberOfAnalystOpinions": 23,
           "longBusinessSummary": "The Coca-Cola Company, a beverage company, manufactures and sells various "
                                  "nonalcoholic beverages worldwide. It offers sparkling soft drinks. The company "
                                  "was founded in 1886 and is headquartered in Atlanta, Georgia."}


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    return s


@pytest.fixture(scope="module")
def msft(tmp_path_factory):
    s = Settings()
    s.cache_dir = str(tmp_path_factory.mktemp("quick") / "cache")
    info = dict(fakes.MSFT_INFO, **{k: v for k, v in KO_INFO.items() if k != "longName"})  # MSFT + a full profile
    info["targetMeanPrice"] = 500.0
    eng = type("E", (fakes.FakeEngine,), {"infos": {"MSFT": info}})
    return TickerAnalyzer(s, backends=fakes.backends(engine=eng)).run("MSFT")


def texts(d):
    return [f["text"] for f in quick.quick_overview(d)["stomach_test"]]


# ── analysis output ─────────────────────────────────────────────────────────
def test_analysis_carries_profile_and_quick_overview(msft):
    assert msft["profile"]["employees"] == 65900 and msft["profile"]["dividend_yield"] == 2.46
    q = msft["quick"]
    assert set(q) >= {"overview", "reverse_dcf", "dcf_verdict", "stomach_test", "rules"}
    ov = q["overview"]
    assert ov.startswith("Microsoft Corporation (MSFT) — Technology · Software—Infrastructure")
    assert "Atlanta, GA, United States" in ov and "~65,900 employees" in ov and "$3.2T market cap" in ov
    assert "It offers sparkling soft drinks." in ov and "founded in 1886" not in ov  # first two sentences
    assert "operating margin 34.9%" in ov.lower() and "dividend yield 2.46% (payout 62% of earnings)" in ov
    assert "Analysts (23): buy, mean target 500.00 (+16% vs today)" in ov
    assert "Snapshot: PEG 1.68 vs a 5Y mean of 1.72 (-0.19 SD), income grade A+, credit AAA" in ov


def test_reverse_dcf_matches_the_research_prompts_base_roi_math(msft):
    from engine.ai_research import LynchPinResearcher
    prompt = LynchPinResearcher.build_prompt([fakes.MSFT_ROW])
    implied = re.search(r"re-rates to (\d+)x at maturity", prompt).group(1)
    dcf = msft["quick"]["reverse_dcf"]
    m = re.match(r"13\.5% base ROI requires EPS to compound at 13\.0%/yr for the next 5 years and the stock to "
                 r"re-rate from a forward PE of 21\.8x today to a terminal forward PE of ([\d.]+)x\.", dcf)
    assert m and round(float(m.group(1))) == int(implied)  # 1.72 terminal PEG × 13% = 22.4x
    assert "Latest quarter vs a year ago: revenue +18%." in dcf and msft["quick"]["dcf_verdict"] == "realistic"


def test_dcf_verdicts_and_trend_rules(msft):
    for growth, peg, mean, verdict, phrase in [
        ("13.0%", 1.68, 1.72, "realistic", "roughly holds"),
        ("20.0%", 1.5, 1.6, "achievable", "expansion"),
        ("45.0%", 0.9, 1.2, "stretch", "expansion"),
        ("6.2%", 3.91, 4.42, "realistic", "earnings growth has to outrun the de-rating"),  # KO, 2 Oct 2026
    ]:
        d = copy.deepcopy(msft)
        d["stats"].update(growth_pct=float(growth[:-1]), PEG=peg, Mean=mean, Dev_SD=-1.0)
        q = quick.quick_overview(d)
        assert q["dcf_verdict"] == verdict and phrase in q["reverse_dcf"]
        assert f"Assumptions: {'a ' if verdict == 'stretch' else ''}{verdict}" in q["reverse_dcf"]
        assert ("trails the ~9%/yr hurdle" in q["reverse_dcf"]) == (d["stats"]["Base"] < 9)

    for growth, trend, view in [
        (46.7, 60.4, "slower"),            # NVDA: a bigger base grows slower
        (44.5, 49.0, "slower"),            # AMD
        (14.4, 15.5, "in line"),
        (25.0, 20.0, "faster"),
        (25.0, 10.0, "re-acceleration"),   # 15 points and 2.5x past the trend
        (52.8, -52.8, "turnaround"),       # INTC: EPS has been falling
        (5.0, -2.0, "faster"),             # a small step up from a flat trend is no turnaround
        (7.8, 20.4, "sharp slowdown"),     # PYPL
        (46.3, 76.8, "slower"),            # PLTR: 0.60x the trend, from a near-zero base
        (4.0, 8.0, "slower"),              # half the trend, but only 4 points
        (13.0, None, None),
    ]:
        assert quick.trend_vs_forecast(growth, trend) == view

    for growth, peg, mean, trend, verdict, why in [
        # 45% growth, the multiple holding: "a stretch" unless the EPS trend already delivers it
        ("45.0%", 0.7, 0.7, 50.0, "achievable", "its EPS trend already delivers it"),
        ("45.0%", 0.7, 0.7, 40.0, "stretch", "sustained high growth its EPS trend has not shown"),
        ("45.0%", 0.9, 1.2, -10.0, "stretch", "EPS has been falling, so it has to turn around"),
        ("20.0%", 1.5, 1.6, 8.0, "stretch", "growth has to re-accelerate well past its EPS trend"),
        ("13.0%", 1.68, 1.72, 30.0, "realistic", "moderate growth"),  # a sharp slowdown: a red flag, not a stretch
    ]:
        d = copy.deepcopy(msft)
        d["stats"].update(growth_pct=float(growth[:-1]), PEG=peg, Mean=mean, Dev_SD=-1.0, trend_pct=trend, trend_years=5)
        q = quick.quick_overview(d)
        assert q["dcf_verdict"] == verdict and why in q["dcf_why"]
        assert f"Assumptions: {'a ' if verdict == 'stretch' else ''}{verdict} — {q['dcf_why']}." in q["reverse_dcf"]
        assert f"EPS trended {trend:+.1f}%/yr over the last 5 years, so the {growth[:-1]}%/yr forecast is" in q["reverse_dcf"]
        slowdown = [f for f in q["stomach_test"] if "sharp slowdown" in f["text"]]
        assert bool(slowdown) == (trend == 30.0)
        if slowdown:
            assert slowdown[0] == {"level": "high", "text": "Growth forecast 13.0%/yr is a sharp slowdown from its "
                                   "+30.0%/yr EPS trend over the last 5 years: a possible thesis break."}


def test_reverse_dcf_without_trend_faded_growth_and_dividend(msft):
    from engine.lynch_pin_core import _avg_eps_growth
    d = copy.deepcopy(msft)
    for k in ("trend_pct", "trend_years"):
        d["stats"].pop(k, None)
    q = quick.quick_overview(d)
    assert "EPS trended" not in q["reverse_dcf"] and q["dcf_verdict"] == "realistic"

    d2 = copy.deepcopy(msft)
    d2["stats"].update(growth_pct=45.0, PEG=0.9, Mean=1.2, Dev_SD=-1.0)
    dcf = quick.quick_overview(d2)["reverse_dcf"]
    assert (f"requires EPS to compound at {_avg_eps_growth(45.0):.1f}%/yr for the next 5 years (growth fading from "
            f"45.0% to {45.0 ** 0.9:.1f}%) and the stock to re-rate") in dcf

    d3 = copy.deepcopy(msft)
    d3["stats"]["div_yield"] = 2.5  # included in the base ROI by the engine
    base = d3["stats"]["Base"]
    dcf = quick.quick_overview(d3)["reverse_dcf"]
    assert dcf.startswith(f"{base:.1f}% base ROI = 2.5% dividend yield + {base - 2.5:.1f}%/yr from the share price, "
                          f"which requires EPS to compound at 13.0%/yr for the next 5 years")


def test_nodata_has_an_overview_but_no_dcf(settings):
    eng = type("E", (fakes.FakeEngine,), {"infos": {"SPY": {"quoteType": "ETF", "regularMarketPrice": 500.0,
                                                            "longName": "SPDR S&P 500 ETF Trust"}}, "rows": {}})
    r = TickerAnalyzer(settings, backends=fakes.backends(engine=eng)).run("SPY")
    assert r["status"] == "nodata" and r["quick"]["overview"].startswith("SPDR S&P 500 ETF Trust (SPY)")
    assert r["quick"]["reverse_dcf"] is None


# ── stomach-test rules ──────────────────────────────────────────────────────
def test_clean_compounder_has_only_minor_flags(msft):
    assert texts(msft) == ["Costs running ahead of revenue: G&A."]


def test_valuation_rules_and_their_thresholds(msft):
    d = copy.deepcopy(msft)
    d["stats"].update(PE=51.0, FwdPE=41.0, growth_pct=41.0, PEG=2.6, Dev_SD=1.2, Base=8.5, Bear=-2.0)
    t = texts(d)
    for needle in ("Trailing PE 51.0x (above 50x)", "Forward PE 41.0x (above 40x)", "Growth assumption 41.0%/yr",
                   "PEG 2.60 (≥ 2.5)", "PEG +1.20 SD above its own 5Y mean", "Base ROI 8.5%/yr",
                   "Bear case loses money: -2.0%/yr"):
        assert any(needle in x for x in t), needle
    d["stats"].update(PE=50.0, FwdPE=40.0, growth_pct=40.0, PEG=2.4, Dev_SD=1.0, Base=9.0, Bear=0.0)
    assert texts(d) == ["Costs running ahead of revenue: G&A."]  # thresholds are exclusive


def test_balance_sheet_income_technical_and_market_rules(msft):
    d = copy.deepcopy(msft)
    d["stats"]["PE"] = 0
    d["stats"]["history"] = "unavailable"
    d["income"] = {"grade": "D", "items": [{"label": "Revenue", "growth": -0.05, "signal": "bad"},
                                           {"label": "COGS", "growth": 0.02, "signal": "bad"}]}
    d["credit"] = {"rating": "BB", "metrics": [{"label": "IntCov", "value": 1.2}, {"label": "ND/EBITDA", "value": 4.1}]}
    d["technicals"] = dict(d["technicals"], trend="BEARISH", price_vs_sma200=-12.3, rsi=72)
    d["edge"] = dict(d["edge"], best_edge="BEAR", bear_acc=64.0)
    d["profile"].update(free_cashflow=-2e9, payout_ratio=1.3, beta=1.8, short_float=0.15, target_mean=400.0)
    d["market_cap"] = 1.5e9
    flags = quick.quick_overview(d)["stomach_test"]
    t = [f["text"] for f in flags]
    for needle in ("No trailing earnings", "PEG history unavailable", "Revenue is shrinking: -5%", "Income grade D",
                   "Costs running ahead of revenue: COGS", "Credit rating BB (junk)", "Interest coverage 1.2x",
                   "Net debt 4.1x EBITDA", "Negative free cash flow (-$2.0B)", "payout 130%",
                   "Price -12.3% vs its 200-day average", "RSI 72", "6M edge favours bears: 64%", "Beta 1.80",
                   "Short interest 15.0%", "Small cap ($1.5B)", "mean target (400.00) is below today's price"):
        assert any(needle.lower() in x.lower() for x in t), needle
    levels = [f["level"] for f in flags]
    assert levels == sorted(levels, key=lambda lv: lv != "high")  # serious ones first


def test_credit_and_income_grade_below_A_rules(msft):
    for rating, level in [("AAA", None), ("A", None), ("A-", "watch"), ("BBB", "watch"),
                          ("BB+", "high"), ("D", "high"), ("NR", None)]:
        d = copy.deepcopy(msft)
        d["credit"]["rating"] = rating
        hits = [f for f in quick.quick_overview(d)["stomach_test"] if f["text"].startswith(f"Credit rating {rating} ")]
        assert [f["level"] for f in hits] == ([level] if level else []), rating
        if level == "watch":
            assert "(below A): balance-sheet risk" in hits[0]["text"]
    for grade, level in [("A++", None), ("A", None), ("B+", "watch"), ("B-", "watch"),
                         ("C", "high"), ("D", "high")]:
        d = copy.deepcopy(msft)
        d["income"]["grade"] = grade
        hits = [f for f in quick.quick_overview(d)["stomach_test"] if f["text"].startswith(f"Income grade {grade}")]
        assert [f["level"] for f in hits] == ([level] if level else []), grade
        if level == "watch":
            assert "(below A): the income statement is subpar" in hits[0]["text"]


def test_profile_keeps_only_usable_values():
    p = quick.profile_from_info(dict(KO_INFO, beta=float("nan"), website="  ", state=None, numberOfAnalystOpinions=True))
    assert "beta" not in p and "website" not in p and "state" not in p and "analysts" not in p
    assert p["summary"].startswith("The Coca-Cola Company") and p["payout_ratio"] == 0.6246


def test_cyclical_quick_overview_and_scan_brief(msft):
    from ui.llm import portal_data
    d = copy.deepcopy(msft)
    d["ticker"] = "MU"
    d["stats"].update(
        FwdPE=8.5, Base=21.6, Bear=-4.0, Bull=33.3,
        cycle={
            "regime": "cyclical", "phase": "peak", "w_cyc": 0.91, "m_10y": 0.14, "m_ntm": 0.64,
            "rev_vs_trend": 5.3,
            "base_sc": {"rev_growth": -6.6, "eps_growth": -8.0, "net_margin": 39.2, "shares": -6.4, "pe": 15.7},
        },
    )
    q = quick.quick_overview(d)
    d["quick"] = q
    assert "Cyclical · Peak normalized model" in q["reverse_dcf"]
    assert "share buybacks" in q["reverse_dcf"]
    peak_flags = [f for f in q["stomach_test"] if f["text"].startswith("Cycle peak")]
    assert len(peak_flags) == 1 and peak_flags[0]["level"] == "watch"
    brief = portal_data(d)
    assert "Reverse DCF: Cyclical · Peak normalized model" in brief
    assert "Cycle peak (NTM margin 64% vs 14% 10Y median)" in brief

    # A young company read from its product market (SNDK): the median is the market's, not "10Y"
    d["stats"]["cycle"]["market"] = "memory"
    d["quick"] = quick.quick_overview(d)
    brief = portal_data(d)
    assert "Cycle peak (NTM margin 64% vs 14% memory market median)" in brief
    assert "10Y median" not in brief and "rev 5.3x its normal level" in brief

    # Margin-inflection stock (NVDA-like): NO "Cycle peak" warning; framed as margin durability instead
    d_inf = copy.deepcopy(msft)
    d_inf["ticker"] = "NVDA"
    d_inf["stats"].update(
        FwdPE=10.0, Base=40.0, Bear=20.0, Bull=46.0,
        cycle={
            "regime": "inflection", "phase": "elevated", "w_cyc": 0.40, "m_10y": 0.33, "m_ntm": 0.55,
            "rev_vs_trend": 3.5,
            "base_sc": {"rev_growth": 23.0, "eps_growth": 23.0, "net_margin": 50.0, "shares": -1.7, "pe": 16.4},
        },
    )
    q_inf = quick.quick_overview(d_inf)
    d_inf["quick"] = q_inf
    assert "Margin-inflection model" in q_inf["reverse_dcf"]
    assert "cycle" not in q_inf["reverse_dcf"].lower()
    assert not any("cycle peak" in f["text"].lower() for f in q_inf["stomach_test"])
    assert any(f["text"].startswith("Elevated margins (55% NTM vs 33% 10Y median)") for f in q_inf["stomach_test"])
    brief_inf = portal_data(d_inf)
    assert "Cycle peak" not in brief_inf
    assert "Elevated margins (55% NTM vs 33% 10Y median)" in brief_inf


# ── ↻ Refresh off ───────────────────────────────────────────────────────────
def test_refresh_off_keeps_serving_the_cached_analysis(settings):
    jm = JobManager(settings, analyzer=TickerAnalyzer(settings, backends=fakes.backends()), store=DayStore(),
                    allow_refresh=False)
    try:
        jm.request("MSFT")
        for _ in range(500):
            if jm.request("MSFT", poll=True)["status"] == "done":
                break
            time.sleep(0.01)
        runs = fakes.FakeEngine.calls.count("MSFT")
        jm._recent.clear()
        snap = jm.request("MSFT", refresh=True)
        assert snap["cached"] is True and snap["status"] == "done"
        assert fakes.FakeEngine.calls.count("MSFT") == runs  # no re-analysis
    finally:
        jm.shutdown()


def test_health_and_public_refresh_flags(tmp_path):
    """--no-ai disables refresh; --public with AI allows refresh once a day per visitor, gated on FMP when enriched."""
    from ui.server import build_app, parse_args
    for no_ai in (True, False):
        s, a = parse_args((["--no-ai"] if no_ai else []) + ["--workers", "1", "--llm-url", "http://127.0.0.1:1"])
        s.cache_dir = str(tmp_path / f"cache_{no_ai}")
        app = build_app(s, with_ai=not a.no_ai)
        try:
            f = app.health()["features"]
            assert f["ai"] is (not no_ai) and f["refresh"] is (not no_ai) and app.jobs.allow_refresh is (not no_ai)
        finally:
            app.jobs.shutdown()
    for enrich in ("on", "off"):
        s, a = parse_args(["--public", "--workers", "1", "--llm-url", "http://127.0.0.1:1", "--enrich", enrich])
        s.cache_dir = str(tmp_path / f"pub_{enrich}")
        app = build_app(s, with_ai=not a.no_ai)
        try:
            assert app.llm is not None and app.health()["features"]["refresh"] is True
            assert app.jobs.allow_refresh is True and app.jobs.refresh_once_per_client is True
            assert (app.jobs.fmp_budget.limit == 240) if enrich == "on" else (app.jobs.fmp_budget is None)
        finally:
            app.jobs.shutdown()


def test_portfolio_overview_reads_the_weighted_metrics():
    """The Portfolio Analyzer's Quick verdict (no model free): the X-ray's weighted metrics by fixed rules."""
    from ui.quick import portfolio_overview
    good = portfolio_overview({"PEG": 1.3, "Growth": 14.2, "Trend": 16.0, "Bull": 18.0, "Base": 11.3, "Bear": 2.1,
                               "Dev_SD": -0.4, "IncomeGrade": "A+", "CreditRating": "AA", "Coverage": 1.0},
                              {"MSFT": 0.2, "AAPL": 0.2, "KO": 0.2, "V": 0.2, "COST": 0.2})
    assert good["verdict"].startswith("Fairly priced for its growth: a weighted PEG of 1.30 on 14.2%/yr")
    assert "base case of 11.3%/yr over 5 years (bull 18.0%, bear 2.1%)" in good["verdict"]
    assert "clears the ~9% hurdle" in good["bull"] and "0.40 SD below" in good["bull"] and "in line" in good["bull"]
    assert "income grade A+" in good["bull"] and "credit rating AA" in good["bull"]
    assert good["bear"] == "Nothing stands out on the downside by these rules."

    bad = portfolio_overview({"PEG": 2.8, "Growth": 45.0, "Trend": 10.0, "Bull": 12.0, "Base": 6.0, "Bear": -4.0,
                              "Dev_SD": 1.4, "IncomeGrade": "C", "CreditRating": "BB", "Coverage": 0.6},
                             {"NVDA": 0.7, "AMD": 0.3})
    assert bad["verdict"].startswith("Expensive for its growth: a weighted PEG of 2.80")
    assert bad["bull"] == "Nothing stands out on the upside by these rules."
    for text in ("below the ~9% hurdle", "bear case loses money", "1.40 SD above", "hard to sustain",
                 "re-acceleration", "income grade C", "BB (junk)", "NVDA is 70%", "Only 60% of the portfolio's weight"):
        assert text in bad["bear"], text

    few = portfolio_overview({"PEG": None, "Coverage": 1.0}, {"MSFT": 0.25, "AAPL": 0.25, "KO": 0.25, "V": 0.25})
    assert few["verdict"] == "Not enough valuation data to price this portfolio." and "Only 4 positions" in few["bear"]


def test_free_cash_flow_comes_from_the_statements_in_their_currency(msft):
    """Yahoo's own quote figure said MSFT made $3.0B and GOOGL -$1.2B (Dec 2026): 60.0B and 19.7B in the statements."""
    from ui.llm import portal_data
    assert "free_cashflow" not in quick.profile_from_info(KO_INFO)  # KO_INFO has the quote's figure
    assert "free_cashflow" not in quick.profile_from_info(KO_INFO, float("nan"))
    d = copy.deepcopy(msft)
    d.pop("quick", None)
    d["profile"] = quick.profile_from_info(dict(KO_INFO, financialCurrency="KRW"), -2.5e12)
    assert "FCF -2.5T KRW" in portal_data(d)  # an ADR: priced in dollars, reports in won
    assert any("Negative free cash flow (-2.5T KRW)" in f["text"] for f in quick.quick_overview(d)["stomach_test"])
    d["profile"] = quick.profile_from_info(dict(KO_INFO, financialCurrency="USD"), 60e9)
    assert "FCF $60.0B" in portal_data(d)


def test_analysis_reads_free_cash_flow_off_the_statements(settings):
    import pandas as pd
    from ui.tests import fakes

    class Engine(fakes.FakeEngine):
        def __init__(self, sym):
            super().__init__(sym)
            self.info = dict(fakes.MSFT_INFO, freeCashflow=3.0e9, financialCurrency="USD")
            q = pd.to_datetime(["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"])
            self.ticker = type("T", (), {"quarterly_cashflow": pd.DataFrame({"Free Cash Flow": [15e9] * 4}, index=q).T})()

    d = TickerAnalyzer(settings, backends=fakes.backends(engine=Engine)).run("MSFT")
    assert d["profile"]["free_cashflow"] == 60e9
