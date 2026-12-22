"""The DCF model (ui/dcf.py): the prefilled scenarios reproduce the engine's three ROIs, bear / bull growth is
reverse-engineered at the base case's PEG, the history comes from Yahoo's statements with the SEC filling the gaps,
and the pipeline carries it without ever failing over it. Offline: fake statements, no Yahoo."""
import datetime as dt

import pandas as pd
import pytest

from engine.lynch_pin_core import _eps_multiple, _growth_decay, _scenario_pegs
from ui import dcf
from ui.analysis import TickerAnalyzer
from ui.config import Settings
from ui.tests import fakes


def projection(price=100.0, eps=5.0, growth=15.0, mean=1.6, curr=1.3, sd=0.3, div=0.0):
    """What LynchPinEngine.get_ticker_stats stores in ``engine.projection`` (its own maths, step by step)."""
    proj_eps = eps * _eps_multiple(growth)
    tg = growth ** _growth_decay(growth)
    pegs = dict(zip(("bull", "base", "bear"), _scenario_pegs(growth, mean, curr, sd)))
    roi = {k: (((p * tg * proj_eps / price) ** 0.2) - 1) * 100 + div for k, p in pegs.items()}
    return {"price": price, "growth_pct": growth, "base_eps": eps, "eps_multiple": _eps_multiple(growth),
            "terminal_growth": tg, "pegs": pegs, "roi": roi, "div_yield": div}


def anchors(proj, m=0.25, fcfm0=0.2):
    return {"price": proj["price"], "eps": proj["base_eps"], "rev": 1e10, "m": m, "fcfm0": fcfm0,
            "div": proj["div_yield"]}


CASES = {
    "below its mean": dict(),
    "above its mean": dict(curr=2.4, mean=1.6, sd=0.5),
    "hypergrowth (faded path)": dict(growth=55.0, curr=0.6, mean=0.9, sd=0.4),
    "dividend payer": dict(growth=7.0, curr=2.0, mean=2.3, sd=0.4, div=3.1),
}


def test_prefill_reproduces_roi_and_reverse_engineers_bear_bull():
    for label, kw in CASES.items():
        proj = projection(**kw)
        a = anchors(proj)
        sc = dcf._scenarios(proj, a, {"shares": -1.5, "conversion": 0.8})
        for name in dcf.SCENARIOS:
            r = dcf.project(a, sc[name])
            assert r["ret_pe"] == pytest.approx(proj["roi"][name], abs=1e-9), (label, name)
            assert r["ret_fcf"] == pytest.approx(proj["roi"][name], abs=1e-9), (label, name)  # P/FCF prefilled to agree
        assert sc["base"]["eps_growth"] == pytest.approx((proj["eps_multiple"] ** 0.2 - 1) * 100)
        assert sc["base"]["pe"] == pytest.approx(proj["pegs"]["base"] * proj["terminal_growth"])

        sc0 = dcf._scenarios(proj, a, {"shares": 0.0})
        b = sc0["base"]
        for name in ("bear", "bull"):
            s = sc0[name]
            assert s["pe"] / s["eps_growth"] == pytest.approx(b["pe"] / b["eps_growth"])  # same PEG as base
            assert s["net_margin"] == pytest.approx(b["net_margin"])
            assert s["shares"] == b["shares"] and s["fcf_margin"] == b["fcf_margin"]
        assert sc0["bear"]["eps_growth"] <= b["eps_growth"] <= sc0["bull"]["eps_growth"]
        assert sc0["bear"]["rev_growth"] <= b["rev_growth"] <= sc0["bull"]["rev_growth"]


def test_base_case_holds_the_ntm_margin_and_buybacks_lift_eps():
    proj = projection()
    a = anchors(proj, m=0.3)
    sc = dcf._scenarios(proj, a, {"shares": -2.0})["base"]
    assert sc["net_margin"] == pytest.approx(30.0)
    assert (1 + sc["rev_growth"] / 100) == pytest.approx((1 + sc["eps_growth"] / 100) * 0.98)
    assert sc["shares"] == -2.0
    huge = dcf._scenarios(proj, a, {"shares": -25.0})["base"]
    assert huge["shares"] == -dcf.SHARES_CLAMP


def test_margin_link_and_exit_values():
    proj = projection()
    a = anchors(proj, m=0.2)
    sc = {"rev_growth": 10.0, "eps_growth": 14.0, "shares": -1.0, "fcf_margin": 18.0, "pe": 20.0, "pfcf": 25.0,
          "desired": 9.0}
    m = dcf.margin_of(a, sc)
    r = dcf.project(a, sc)
    assert r["net_margin"] == pytest.approx(m)  # the margin the table shows is the one the projection reaches
    assert r["eps"][-1] == pytest.approx(5.0 * 1.14 ** 5)
    assert r["revenue"][-1] == pytest.approx(1e10 * 1.10 ** 5)
    assert r["fcf"][-1] == pytest.approx(r["revenue"][-1] * 0.18)  # the exit year reaches the FCF margin
    assert r["pt_pe"] == pytest.approx(20.0 * 5.0 * 1.14 ** 5)
    assert r["fv_pe"] == pytest.approx(r["pt_pe"] / 1.09 ** 5)
    assert r["ret_pe"] == pytest.approx(((r["pt_pe"] / 100.0) ** 0.2 - 1) * 100)


def test_solve_growth_has_one_root_for_any_ratio():
    for g in (0.02, 0.15, 0.6):
        for k in (0.1, 0.5, 1.0, 1.7, 6.0):
            x = dcf._solve_growth(k, g)
            assert x > 0
            assert (x / g) * ((1 + x) / (1 + g)) ** 5 == pytest.approx(k, rel=1e-9)


# ── build(): statements → data["dcf"] ────────────────────────────────────────────────────────────────────────────
def ts(s):
    return pd.Timestamp(s)


FY = [ts("2023-06-30"), ts("2024-06-30"), ts("2025-06-30"), ts("2026-06-30")]
Q = [ts("2025-09-30"), ts("2025-12-31"), ts("2026-03-31"), ts("2026-06-30"), ts("2026-09-30")]


def frame(rows):
    """yfinance's layout: one row per line item, one column per period, newest first."""
    cols = sorted({d for vals in rows.values() for d in vals}, reverse=True)
    return pd.DataFrame({c: {k: v.get(c) for k, v in rows.items()} for c in cols}, dtype=float)


class FakeTicker:
    def __init__(self, eps_rows=True):
        rev = dict(zip(FY, (200e9, 240e9, 280e9, 330e9)))
        ni = dict(zip(FY, (70e9, 88e9, 100e9, 130e9)))
        inc = {"Total Revenue": rev, "Net Income": ni}
        if eps_rows:
            inc["Diluted EPS"] = dict(zip(FY, (9.4, 11.8, 13.5, 17.6)))
        self.income_stmt = frame(inc)
        self.cashflow = frame({"Operating Cash Flow": dict(zip(FY, (90e9, 118e9, 136e9, 180e9))),
                               "Free Cash Flow": dict(zip(FY, (60e9, 74e9, 72e9, 66e9)))})
        self.quarterly_income_stmt = frame({"Total Revenue": dict(zip(Q, (78e9, 81e9, 83e9, 90e9, 92e9))),
                                            "Net Income": dict(zip(Q, (30e9, 32e9, 33e9, 35e9, 36e9)))})
        self.quarterly_cashflow = frame({"Operating Cash Flow": dict(zip(Q, (40e9, 45e9, 48e9, 50e9, 52e9))),
                                         "Free Cash Flow": dict(zip(Q, (15e9, 16e9, 17e9, 18e9, 19e9)))})
        self.revenue_estimate = pd.DataFrame({"avg": [400e9, 480e9], "currency": ["USD", "USD"]}, index=["0y", "+1y"])


def sec_facts():
    def entry(end, val):
        e = dt.date.fromisoformat(end)
        return {"form": "10-K", "start": (e - dt.timedelta(days=364)).isoformat(), "end": end,
                "filed": (e + dt.timedelta(days=40)).isoformat(), "val": val}
    gaap = {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            entry("2022-06-30", 190e9), entry("2023-06-30", 200e9)]}},  # agrees with Yahoo's FY2023
        "NetIncomeLoss": {"units": {"USD": [entry("2022-06-30", 72e9)]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [entry("2022-06-30", 88e9)]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [entry("2022-06-30", 24e9)]}},
    }
    return {"facts": {"us-gaap": gaap}}


class FakeEngine:
    def __init__(self, info=None, eps_rows=True, sec=True, proj=None):
        self.ticker = FakeTicker(eps_rows)
        self.info = {"currency": "USD", "financialCurrency": "USD", "trailingEps": 19.0, "sharesOutstanding": 7.4e9,
                     "nextFiscalYearEnd": 4102444800.0, **(info or {})}  # far away: the NTM is this fiscal year
        self.projection = proj or projection(price=475.0, eps=21.8, growth=12.8, mean=1.84, curr=1.71, sd=0.24, div=0.8)
        if sec:
            self._companyfacts_cache = sec_facts()
        months = pd.period_range("2021-12", "2026-12", freq="M")
        self._monthly_close = pd.Series([200.0 + 4.6 * i for i in range(len(months))], index=months)
        self._pe_history = pd.Series([30.0] * 30 + [26.0] * 31, index=months)

    def _sec_annual_eps(self):
        return {ts("2022-06-30"): 9.6, ts("2023-06-30"): 9.4}


def data_for(**stats):
    return {"ticker": "MSFT", "currency": "USD", "stats": {"trend_pct": 20.0, "trend_years": 5, **stats}}


def test_build_history_sec_fill_and_prefill():
    e = FakeEngine()
    d = dcf.build(e, data_for(), today=dt.date(2026, 12, 1))
    labels = [p["label"] for p in d["history"]]
    assert labels == ["FY2022", "FY2023", "FY2024", "FY2025", "FY2026", "TTM"]  # SEC's FY2022 + Yahoo's 4 + TTM
    fy22, ttm = d["history"][0], d["history"][-1]
    assert fy22["revenue"] == 190e9 and fy22["net_income"] == 72e9 and fy22["fcf"] == 88e9 - 24e9
    assert fy22["eps"] == 9.6 and fy22["shares"] == round(72e9 / 9.6)  # diluted shares implied by the EPS
    assert ttm["end"] == "2026-09-30" and ttm["revenue"] == (81 + 83 + 90 + 92) * 1e9
    assert ttm["eps"] == pytest.approx((32 + 33 + 35 + 36) * 1e9 / 7.4e9, rel=1e-6)  # today's shares, not trailingEps
    h = d["hist"]
    assert h["from"] == "FY2022" and h["to"] == "TTM"
    years = (ts("2026-09-30") - ts("2022-06-30")).days / 365.25
    assert h["years"] == round(years, 2)
    assert h["rev_growth"] == pytest.approx(((346e9 / 190e9) ** (1 / years) - 1) * 100, rel=1e-6)
    assert h["eps_growth"] == 20.0 and h["eps_years"] == 5  # the engine's trailing trend
    assert h["pe"] == 26.0  # median of the last 5 years of trailing P/E
    assert h["pfcf"] > 0 and h["price_cagr"] > 0
    assert d["labels"] == ["2027E", "2028E", "2029E", "2030E", "2031E", "2032E"]
    a = d["anchors"]
    assert a["rev_source"] == "consensus" and a["rev"] == 400e9  # NTM = this fiscal year when it ends far away
    assert a["m"] == pytest.approx(21.8 * 7.4e9 / 400e9, rel=1e-4)
    for name in dcf.SCENARIOS:  # the page shows these returns before any edit: the engine's ROIs
        assert dcf.project(a, d["scenarios"][name])["ret_pe"] == pytest.approx(e.projection["roi"][name], abs=1e-3)


def test_build_without_sec_or_yahoo_eps_still_models():
    e = FakeEngine(eps_rows=False, sec=False)
    d = dcf.build(e, data_for(trend_pct=None, trend_years=None))
    assert [p["label"] for p in d["history"]][0] == "FY2023"  # Yahoo's 4 years, nothing to fill them from
    assert all(p["eps"] is None for p in d["history"][:-1]) and d["history"][-1]["eps"] is not None
    assert d["hist"]["eps_growth"] is None  # no EPS history: no trend
    assert d["scenarios"]["base"]["eps_growth"] > 0


def test_build_foreign_filer_drops_per_share_history():
    e = FakeEngine(info={"financialCurrency": "EUR"})
    e.ticker.revenue_estimate["currency"] = "EUR"
    d = dcf.build(e, data_for())
    assert d["fin_currency"] == "EUR" and d["currency"] == "USD"
    assert all(p["eps"] is None and p["shares"] is None for p in d["history"])
    assert d["hist"]["pfcf"] is None and d["hist"]["shares"] is None
    # the margin is anchored by ratios: NTM / TTM EPS (both in dollars) on the TTM net income (in euros)
    ttm_ni = (32 + 33 + 35 + 36) * 1e9
    assert d["anchors"]["m"] == pytest.approx(ttm_ni * 21.8 / 19.0 / 400e9, rel=1e-4)


def test_build_falls_back_to_trailing_revenue_without_a_consensus():
    e = FakeEngine(info={"revenueGrowth": 0.1})
    e.ticker.revenue_estimate = pd.DataFrame()
    d = dcf.build(e, data_for())
    assert d["anchors"]["rev_source"] == "trailing"
    assert d["anchors"]["rev"] == pytest.approx(346e9 * 1.1, rel=1e-6)


def test_build_needs_a_projection_and_revenue():
    e = FakeEngine()
    e.projection = None
    assert dcf.build(e, data_for()) is None
    e = FakeEngine()
    e.ticker.income_stmt = pd.DataFrame()
    e.ticker.quarterly_income_stmt = pd.DataFrame()
    e._companyfacts_cache = None
    assert dcf.build(e, data_for()) is None


# ── the pipeline ─────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    return s


def test_pipeline_attaches_dcf_and_survives_failure(settings):
    seen = []

    def fake_dcf(engine, data):
        seen.append((engine.symbol, "stats" in data))
        return {"v": 1}

    r = TickerAnalyzer(settings, backends=fakes.backends(dcf=fake_dcf)).run("MSFT")
    assert r["status"] == "done" and r["dcf"] == {"v": 1} and seen == [("MSFT", True)]

    def boom(engine, data):
        raise ValueError("bad statements")

    r2 = TickerAnalyzer(settings, backends=fakes.backends(dcf=boom)).run("MSFT")
    assert r2["status"] == "done" and r2["stages"]["grades"] == "done" and r2["dcf"] is None


def test_build_with_cyclical_projection_exports_presets_and_reproduces_roi():
    base_proj = projection(price=700.0, eps=80.0, growth=28.0, mean=0.5, curr=0.35, sd=0.15, div=0.0)
    blended = {
        "bear": {"rev_growth": -18.0, "eps_growth": -25.0, "net_margin": 20.0, "fcf_margin": 12.0, "shares": -4.0, "pe": 13.0, "pfcf": 20.0, "desired": 9.0},
        "base": {"rev_growth": -6.0, "eps_growth": -8.0, "net_margin": 38.0, "fcf_margin": 24.0, "shares": -6.5, "pe": 15.5, "pfcf": 22.0, "desired": 9.0},
        "bull": {"rev_growth": 0.0, "eps_growth": 3.0, "net_margin": 52.0, "fcf_margin": 36.0, "shares": -7.5, "pe": 13.0, "pfcf": 18.0, "desired": 9.0},
    }
    roi = {
        k: (((sc["pe"] * 80.0 * (1 + sc["eps_growth"] / 100) ** 5 / 700.0) ** 0.2) - 1) * 100
        for k, sc in blended.items()
    }
    cyc_proj = dict(
        base_proj,
        roi=roi,
        peg_roi=dict(base_proj["roi"]),
        cycle={"regime": "cyclical", "phase": "peak", "w_cyc": 0.91, "m_10y": 0.14, "m_ntm": 0.60, "rev_vs_trend": 4.2},
        scenarios=blended,
        presets={"blended": blended, "midcycle": blended, "peg": blended},
    )
    e = FakeEngine(info={"sharesOutstanding": 1.13e9, "trailingEps": 70.0}, proj=cyc_proj)
    e.ticker.revenue_estimate = pd.DataFrame({"avg": [150e9, 165e9], "currency": ["USD", "USD"]}, index=["0y", "+1y"])
    d = dcf.build(e, data_for(), today=dt.date(2026, 12, 1))
    assert d["weights"] == {"bear": 25, "base": 50, "bull": 25}
    assert d["cycle"]["regime"] == "cyclical" and d["cycle"]["phase"] == "peak"
    assert set(d["presets"]) == {"blended", "midcycle", "peg"}
    assert "peg_roi" in d["engine"]
    for name in dcf.SCENARIOS:
        r = dcf.project(d["anchors"], d["scenarios"][name])
        assert r["ret_pe"] == pytest.approx(roi[name], abs=1e-3)
        assert r["net_margin"] == pytest.approx(d["scenarios"][name]["net_margin"], abs=1e-4)


def test_build_recovers_ttm_fcf_from_sec_when_yahoo_quarter_missing():
    e = FakeEngine()
    # Drop one quarter of Yahoo's quarterly cashflow (AMZN June 2026 gap): _ttm() returns None
    e.ticker.quarterly_cashflow = e.ticker.quarterly_cashflow.drop(columns=[ts("2026-06-30")])
    # Attach SEC 10-Q/10-K cash flows ending 2026-09-30 (FY26 10-K + Q1 FY27 - Q1 FY26 -> 120B - 30B = 90B)
    e.ticker._lynch_sec_gaap = {
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
            {"form": "10-K", "start": "2025-07-01", "end": "2026-06-30", "filed": "2026-07-30", "val": 115e9},
            {"form": "10-Q", "start": "2025-07-01", "end": "2025-09-30", "filed": "2025-10-30", "val": 25e9},
            {"form": "10-Q", "start": "2026-07-01", "end": "2026-09-30", "filed": "2026-10-30", "val": 30e9},
        ]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
            {"form": "10-K", "start": "2025-07-01", "end": "2026-06-30", "filed": "2026-07-30", "val": 28e9},
            {"form": "10-Q", "start": "2025-07-01", "end": "2025-09-30", "filed": "2025-10-30", "val": 6e9},
            {"form": "10-Q", "start": "2026-07-01", "end": "2026-09-30", "filed": "2026-10-30", "val": 8e9},
        ]}},
    }
    d = dcf.build(e, data_for(), today=dt.date(2026, 12, 1))
    ttm = d["history"][-1]
    assert ttm["label"] == "TTM" and ttm["fcf"] == 90e9
    assert d["anchors"]["fcfm0"] == pytest.approx(90e9 / ttm["revenue"], abs=1e-6)
