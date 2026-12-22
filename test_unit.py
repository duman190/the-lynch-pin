"""Unit tests for The Lynch Pin project."""
import unittest
from unittest.mock import patch, MagicMock, PropertyMock
import pandas as pd
import numpy as np
import os


# ─── engine/income_statement_grader.py ───

class TestIncomeStatementGrader(unittest.TestCase):

    def test_yoy_growth(self):
        from engine.income_statement_grader import _yoy_growth
        self.assertAlmostEqual(_yoy_growth(120, 100), 0.2)
        self.assertAlmostEqual(_yoy_growth(80, 100), -0.2)
        self.assertIsNone(_yoy_growth(100, 0))
        self.assertIsNone(_yoy_growth(100, None))

    def test_grade_item(self):
        from engine.income_statement_grader import _grade_item
        self.assertEqual(_grade_item('Revenue', 0.10, 0.10), '🟢')
        self.assertEqual(_grade_item('Revenue', 0.01, 0.01), '🔴')
        self.assertEqual(_grade_item('COGS', 0.05, 0.10), '🟢')
        self.assertEqual(_grade_item('COGS', 0.20, 0.10), '🔴')
        # R&D at 1.5x revenue growth = blue (lenient)
        self.assertEqual(_grade_item('R&D', 0.15, 0.10), '🔵')
        self.assertEqual(_grade_item('OpIncome', 0.30, 0.10), '🟢')
        self.assertEqual(_grade_item('EPS', -0.05, 0.10), '🔴')

    def test_assign_grade(self):
        from engine.income_statement_grader import _assign_grade
        self.assertIn(_assign_grade(['🟢'] * 9, {'Revenue': 0.2, 'OpIncome': 0.4, 'EPS': 0.5, 'NetIncome': 0.4}),
                      ('A++', 'A+'))
        self.assertIn(_assign_grade(['🔴'] + ['🟢'] * 8, {'Revenue': -0.05, 'OpIncome': 0.1, 'EPS': 0.1}), ('C', 'D'))
        self.assertEqual(_assign_grade(['⚪'] * 9, {}), 'N/A')

    @staticmethod
    def _qinc(stub=True):
        """Quarterly statement, newest first. With ``stub`` the newest quarter carries
        EPS only, as Yahoo lists a just-reported quarter."""
        cols = pd.to_datetime(['2026-09-30', '2026-06-30', '2026-03-31', '2025-12-31',
                               '2025-09-30', '2025-06-30'])
        rev = [np.nan if stub else 130.0, 120.0, 115.0, 110.0, 105.0, 100.0]
        op = [np.nan if stub else 39.0, 36.0, 30.0, 28.0, 25.0, 24.0]
        eps = [1.6, 1.5, 1.3, 1.2, 1.1, 1.0]
        return pd.DataFrame([rev, op, eps], columns=cols,
                            index=['Total Revenue', 'Operating Income', 'Diluted EPS'])

    @staticmethod
    def _gaap():
        """SEC companyfacts us-gaap: the Sep'26 10-Q with its year-ago comparatives and
        the 9-month YTD values that must be ignored. No GrossProfit tag."""
        def fact(start, end, val):
            return {'start': start, 'end': end, 'val': val, 'form': '10-Q', 'filed': '2026-10-30'}

        def tag(cur, prev, ytd, unit='USD'):
            return {'units': {unit: [fact('2026-07-01', '2026-09-30', cur),
                                     fact('2025-07-01', '2025-09-30', prev),
                                     fact('2026-01-01', '2026-09-30', ytd)]}}
        return {'RevenueFromContractWithCustomerExcludingAssessedTax': tag(140.0, 105.0, 400.0),
                'CostOfGoodsAndServicesSold': tag(40.0, 35.0, 110.0),
                'OperatingIncomeLoss': tag(42.0, 25.0, 110.0),
                'NetIncomeLoss': tag(-5.0, 10.0, 20.0),
                'EarningsPerShareDiluted': tag(1.6, 1.1, 4.4, unit='USD/shares')}

    def test_yahoo_growths(self):
        from engine.income_statement_grader import _yahoo_growths
        quarter, growths = _yahoo_growths(self._qinc())
        self.assertEqual(quarter, pd.Timestamp('2026-06-30'))  # vs 2025-06-30, by date
        self.assertAlmostEqual(growths['Revenue'], 0.20)
        self.assertAlmostEqual(growths['OpIncome'], 0.50)
        self.assertIsNone(_yahoo_growths(self._qinc().iloc[:, :5]))  # no full quarter has a year-ago comparative

    def test_yahoo_growths_under_the_new_revenue_name(self):
        from engine.income_statement_grader import _yahoo_growths
        renamed = self._qinc().rename(index={'Total Revenue': 'Operating Revenue'})
        self.assertEqual(_yahoo_growths(renamed), _yahoo_growths(self._qinc()))

    def test_sec_quarters_keeps_losses_drops_ytd(self):
        from engine.income_statement_grader import _sec_quarters
        q = _sec_quarters(self._gaap(), 'NetIncomeLoss')
        self.assertEqual(q, {pd.Timestamp('2026-09-30'): -5.0, pd.Timestamp('2025-09-30'): 10.0})

    def test_grade_ticker_sec_stub_and_validation(self):
        from engine import income_statement_grader as isg
        t = MagicMock(quarterly_income_stmt=self._qinc())
        with patch.object(isg, '_sec_facts', return_value=self._gaap()):
            g = isg.grade_ticker(t)
        self.assertEqual((g['quarter'], g['source']), ('2026-09-30', 'SEC'))
        items = {label: growth for label, growth, _ in g['items']}
        self.assertAlmostEqual(items['Revenue'], 1 / 3)
        self.assertAlmostEqual(items['Gross'], 100 / 70 - 1)  # Revenue - COGS
        self.assertAlmostEqual(items['NetIncome'], -1.5)
        self.assertIsNone(items['R&D'])
        # Rejects SEC when prior-year revenue disagrees sharply with Yahoo
        qinc = self._qinc()
        qinc.loc['Total Revenue', pd.Timestamp('2025-09-30')] = 50.0  # SEC says 105
        t_bad = MagicMock(quarterly_income_stmt=qinc)
        with patch.object(isg, '_sec_facts', return_value=self._gaap()):
            g_bad = isg.grade_ticker(t_bad)
        self.assertEqual((g_bad['quarter'], g_bad['source']), ('2026-06-30', 'Yahoo'))

    def test_sec_facts_reuses_the_engines_download(self):
        from types import SimpleNamespace
        from engine import income_statement_grader as isg
        from engine import lynch_pin_core as core
        engine = core.LynchPinEngine.__new__(core.LynchPinEngine)
        engine.ticker = SimpleNamespace(ticker='AMZN')
        resp = MagicMock()
        resp.json.return_value = {'facts': {'us-gaap': self._gaap()}}
        with patch.object(core, '_SEC_SESSION') as sec, patch.object(core.time, 'sleep'), \
                patch.object(core.LynchPinEngine, '_get_cik', return_value='0001018724'):
            sec.get.return_value = resp
            engine._get_companyfacts('0001018724')  # the stats stage's EPS / revenue history
            self.assertEqual(isg._sec_facts(engine.ticker), self._gaap())
        self.assertEqual(sec.get.call_count, 1)

    def test_grade_ticker_yahoo_and_sec_eps_fill(self):
        """Keeps Yahoo when SEC has nothing newer, and fills EPS growth from SEC when Yahoo drops EPS rows."""
        from engine import income_statement_grader as isg
        t = MagicMock(quarterly_income_stmt=self._qinc(stub=False))
        with patch.object(isg, '_sec_facts', return_value=self._gaap()) as sec:
            g = isg.grade_ticker(t)
        sec.assert_called_once()
        self.assertEqual((g['quarter'], g['source']), ('2026-09-30', 'Yahoo'))
        items = {label: growth for label, growth, _ in g['items']}
        self.assertAlmostEqual(items['Revenue'], 130 / 105 - 1)  # Yahoo's, not SEC's 140
        # Yahoo statements without EPS row take EPS growth from SEC (None when not an SEC filer)
        t_no_eps = MagicMock(quarterly_income_stmt=self._qinc(stub=False).drop('Diluted EPS'))
        with patch.object(isg, '_sec_facts', return_value=self._gaap()):
            g2 = isg.grade_ticker(t_no_eps)
        self.assertEqual((g2['quarter'], g2['source']), ('2026-09-30', 'Yahoo'))
        self.assertAlmostEqual({k: v for k, v, _ in g2['items']}['EPS'], 1.6 / 1.1 - 1)
        with patch.object(isg, '_sec_facts', return_value={}):
            self.assertIsNone({k: v for k, v, _ in isg.grade_ticker(t_no_eps)['items']}['EPS'])

    def test_sec_eps_quarters_derive_the_fiscal_q4(self):
        """A 10-K reports Q4 only inside its year: the year's EPS less the 9 months to Q3 (AAPL's September)."""
        from engine.income_statement_grader import _sec_eps_quarters

        def fact(form, start, end, val, filed='2026-11-03'):
            return {'form': form, 'start': start, 'end': end, 'val': val, 'filed': filed}
        gaap = {'EarningsPerShareDiluted': {'units': {'USD/shares': [
            fact('10-Q', '2026-03-29', '2026-06-27', 2.02), fact('10-Q', '2025-09-28', '2026-06-27', 6.88),
            fact('10-K', '2025-09-28', '2026-09-26', 8.98),
            fact('10-K', '2024-09-29', '2025-09-27', 7.46), fact('10-Q', '2024-09-29', '2025-06-28', 5.62)]}}}
        q = _sec_eps_quarters(gaap)
        self.assertAlmostEqual(q[pd.Timestamp('2026-09-26')], 2.10)
        self.assertAlmostEqual(q[pd.Timestamp('2025-09-27')], 1.84)
        self.assertEqual(q[pd.Timestamp('2026-06-27')], 2.02)  # a 10-Q quarter as filed
        self.assertEqual(len(q), 3)


# ─── engine/balance_sheet_grader.py ───

class TestBalanceSheetGrader(unittest.TestCase):

    def test_coverage_to_score(self):
        from engine.balance_sheet_grader import _coverage_to_score
        self.assertEqual(_coverage_to_score(10.0), 20)  # AAA
        self.assertEqual(_coverage_to_score(2.0), 12)   # BBB
        self.assertEqual(_coverage_to_score(-5.0), 0)   # D

    def test_notch_adjust(self):
        from engine.balance_sheet_grader import _notch_adjust
        # Net cash boosts (+2 + 1 + 1 = +4), heavy debt penalizes, and results stay clamped to [0, 20]
        self.assertEqual(_notch_adjust(15, net_debt_ebitda=-0.5, cash_debt_ratio=1.5, debt_fcf_pct=5), 19)
        self.assertLess(_notch_adjust(15, net_debt_ebitda=5.0, cash_debt_ratio=0.05, debt_fcf_pct=90), 15)
        self.assertEqual(_notch_adjust(20, net_debt_ebitda=-1.0, cash_debt_ratio=2.0, debt_fcf_pct=5), 20)
        self.assertEqual(_notch_adjust(0, net_debt_ebitda=6.0, cash_debt_ratio=0.01, debt_fcf_pct=100), 0)
        # Interest / free cash flow: over 80% costs two notches, over 50% one, no free cash flow at all two
        fcf = lambda pct: _notch_adjust(15, net_debt_ebitda=None, cash_debt_ratio=None, debt_fcf_pct=pct)
        self.assertEqual([fcf(p) for p in (10, 30, 60, 95, float('inf'))], [16, 15, 14, 13, 13])

    _Q = pd.to_datetime(['2026-09-30', '2026-06-30', '2026-03-31', '2025-12-31'])

    def _grade(self, op=(100,) * 4, interest=None, debt=None, fcf=(80,) * 4, cash=100.0, stub=False, liquid=None):
        from engine.balance_sheet_grader import grade_ticker
        nan = float('nan')
        inc = {'Operating Income': op, 'Normalized EBITDA': (125,) * 4}
        if interest:
            inc['Interest Expense'] = interest
        bs = {'Total Assets': (5000.0,) * 4, 'Cash And Cash Equivalents': (cash,) * 4}
        if debt is not None:
            bs['Total Debt'] = (debt,) * 4
        if liquid is not None:
            bs['Cash Cash Equivalents And Short Term Investments'] = (liquid,) * 4
        frame = lambda rows: pd.DataFrame(rows, index=self._Q, dtype=float).T
        bs = frame(bs)
        if stub:   # a just-reported quarter: listed with nothing but its share count
            bs.insert(0, pd.Timestamp('2026-12-31'), nan)
        return grade_ticker(MagicMock(quarterly_income_stmt=frame(inc), quarterly_balance_sheet=bs,
                                      quarterly_cashflow=frame({'Free Cash Flow': fcf})))

    def test_credit_missing_interest_is_not_no_debt(self):
        g = self._grade(debt=4100.0)     # 5% of 4000 net debt = 200 a year against 400 of operating income: 2x
        self.assertEqual((g['interest'], dict(g['metrics'])['IntCov']), ('estimated', None))
        self.assertNotIn(g['rating'], ('AAA', 'AA', 'A+', 'A'))
        self.assertEqual(self._grade(debt=4100.0, stub=True)['rating'], g['rating'])
        for debt in (None, 50.0):        # no debt, or less than the cash
            none = self._grade(debt=debt)
            self.assertEqual((none['rating'], none['interest']), ('AAA', 'none'))
        # Indebted loss-maker with no reported interest gets rated distressed (never bypasses --excl-bad)
        distressed = self._grade(op=(-10,) * 4, debt=4100.0, fcf=(-10,) * 4)
        self.assertEqual((distressed['rating'], distressed['interest']), ('D', 'estimated'))
        # Debt-free / net-cash loss-maker with no reported interest stays unrated (not AAA)
        self.assertIsNone(self._grade(op=(-10,) * 4, debt=50.0))
        self.assertIsNone(self._grade(op=(-10,) * 4, debt=None))
        # Short-term investments count as cash there (VRNS), but only when they cover the debt
        self.assertIsNone(self._grade(op=(-10,) * 4, debt=500.0, liquid=600.0))
        self.assertEqual(self._grade(op=(-10,) * 4, debt=500.0, fcf=(-10,) * 4, liquid=400.0)['rating'], 'D')

    def test_credit_matches_quarters_and_reads_the_new_ebitda_row(self):
        nan = float('nan')
        g = self._grade(interest=(20, 20, nan, nan), debt=1100.0)  # 2 of 4 quarters listed: 5x, not 400 / 40 = 10x
        m = dict(g['metrics'])
        self.assertAlmostEqual(m['IntCov'], 5.0)
        self.assertAlmostEqual(m['ND/EBITDA'], 2.0)
        self.assertAlmostEqual(m['Svc/FCF%'], 25.0)

    def test_credit_no_free_cash_flow_costs_notches(self):
        from engine.balance_sheet_grader import _SCORE_TO_RATING
        rank = {r: n for n, r in _SCORE_TO_RATING.items()}
        good, burning = (self._grade(interest=(30,) * 4, debt=1100.0, fcf=(f,) * 4) for f in (80, -80))
        self.assertLess(rank[burning['rating']], rank[good['rating']])
        self.assertIsNone(dict(burning['metrics'])['Svc/FCF%'])
        zero = self._grade(interest=(30,) * 4, debt=1100.0, fcf=(0,) * 4)
        self.assertEqual(zero['rating'], burning['rating'])
        self.assertIsNone(dict(zero['metrics'])['Svc/FCF%'])

    def test_credit_stub_column_and_column_order_keep_all_four_quarters(self):
        """A just-reported stub NaN column on inc/bs/cf must not drop the 4th quarter (or break seasonality),
        and ascending/unsorted columns must produce the exact same rating and metrics."""
        from engine.balance_sheet_grader import grade_ticker
        nan = float('nan')
        qs = pd.to_datetime(['2026-12-31', '2026-09-30', '2026-06-30', '2026-03-31', '2025-12-31'])
        inc = pd.DataFrame({
            'Operating Income': [nan, 100, 100, 100, 400],
            'Interest Expense': [nan, 25, 25, 25, 25],
            'Normalized EBITDA': [nan, 120, 120, 120, 420],
        }, index=qs, dtype=float).T
        bs = pd.DataFrame({
            'Total Assets': [nan, 5000, 5000, 5000, 5000],
            'Total Debt': [nan, 2000, 2000, 2000, 2000],
            'Cash And Cash Equivalents': [nan, 200, 200, 200, 200],
        }, index=qs, dtype=float).T
        cf = pd.DataFrame({'Free Cash Flow': [nan, 50, 50, 50, 350]}, index=qs, dtype=float).T
        clean = grade_ticker(MagicMock(quarterly_income_stmt=inc.iloc[:, 1:], quarterly_balance_sheet=bs.iloc[:, 1:],
                                       quarterly_cashflow=cf.iloc[:, 1:], cashflow=pd.DataFrame()))
        stubbed = grade_ticker(MagicMock(quarterly_income_stmt=inc, quarterly_balance_sheet=bs,
                                         quarterly_cashflow=cf, cashflow=pd.DataFrame()))
        reversed_cols = grade_ticker(MagicMock(quarterly_income_stmt=inc.iloc[:, ::-1],
                                               quarterly_balance_sheet=bs.iloc[:, ::-1],
                                               quarterly_cashflow=cf.iloc[:, ::-1], cashflow=pd.DataFrame()))
        self.assertEqual(stubbed, clean)
        self.assertEqual(reversed_cols, clean)
        m = dict(stubbed['metrics'])
        self.assertAlmostEqual(m['IntCov'], 7.0)
        self.assertAlmostEqual(m['ND/EBITDA'], 1800 / 780)
        self.assertAlmostEqual(m['Svc/FCF%'], 20.0)

    def test_credit_uses_ocf_capex_sec_fcf_and_coalesces_partial_aliases(self):
        """Missing 'Free Cash Flow' falls back to OCF + CapEx / SEC FCF, and partial old EBITDA/Interest rows
        coalesce with their fallback names instead of shadowing newer quarters."""
        from engine.balance_sheet_grader import grade_ticker
        nan = float('nan')
        inc = pd.DataFrame({
            'Operating Income': [100, 100, 100, 100],
            'Interest Expense': [nan, nan, 25, 25],
            'Interest Expense Non Operating': [25, 25, 25, 25],
            'EBITDA': [nan, nan, 125, 125],
            'Normalized EBITDA': [125, 125, 125, 125],
        }, index=self._Q, dtype=float).T
        bs = pd.DataFrame({
            'Total Assets': [5000] * 4, 'Total Debt': [1100] * 4, 'Cash And Cash Equivalents': [100] * 4,
        }, index=self._Q, dtype=float).T
        # OCF + CapEx without a 'Free Cash Flow' row
        cf = pd.DataFrame({
            'Operating Cash Flow': [150] * 4, 'Capital Expenditure': [-50] * 4,
        }, index=self._Q, dtype=float).T
        g = grade_ticker(MagicMock(quarterly_income_stmt=inc, quarterly_balance_sheet=bs,
                                   quarterly_cashflow=cf, cashflow=pd.DataFrame()))
        m = dict(g['metrics'])
        self.assertAlmostEqual(m['IntCov'], 4.0)
        self.assertAlmostEqual(m['ND/EBITDA'], 2.0)
        self.assertAlmostEqual(m['Svc/FCF%'], 25.0)
        # Missing middle Yahoo quarter (AMZN-like): SEC trailing FCF steps in
        cf_gap = pd.DataFrame({'Free Cash Flow': [-35, nan, -18, 15]}, index=self._Q, dtype=float).T
        t = MagicMock(quarterly_income_stmt=inc, quarterly_balance_sheet=bs,
                      quarterly_cashflow=cf_gap, cashflow=pd.DataFrame())
        t._lynch_sec_gaap = {
            'NetCashProvidedByUsedInOperatingActivities': {'units': {'USD': [
                {'start': '2025-10-01', 'end': '2026-09-30', 'val': 150.0, 'filed': '2026-10-30', 'form': '10-Q'}]}},
            'PaymentsToAcquirePropertyPlantAndEquipment': {'units': {'USD': [
                {'start': '2025-10-01', 'end': '2026-09-30', 'val': 200.0, 'filed': '2026-10-30', 'form': '10-Q'}]}},
        }
        g_sec = grade_ticker(t)
        self.assertIsNone(dict(g_sec['metrics'])['Svc/FCF%'])  # negative SEC FCF (-50) penalized, hidden
        from engine.balance_sheet_grader import _SCORE_TO_RATING
        rank = {r: n for n, r in _SCORE_TO_RATING.items()}
        self.assertLess(rank[g_sec['rating']], rank[g['rating']])

    def test_credit_negative_ebitda_with_net_debt_costs_two_notches(self):
        from engine.balance_sheet_grader import _SCORE_TO_RATING, grade_ticker
        rank = {r: n for n, r in _SCORE_TO_RATING.items()}
        inc_pos = pd.DataFrame({'Operating Income': [100] * 4, 'Interest Expense': [25] * 4,
                                'Normalized EBITDA': [125] * 4}, index=self._Q, dtype=float).T
        inc_neg = pd.DataFrame({'Operating Income': [100] * 4, 'Interest Expense': [25] * 4,
                                'Normalized EBITDA': [-50] * 4}, index=self._Q, dtype=float).T
        bs = pd.DataFrame({'Total Assets': [5000] * 4, 'Total Debt': [1100] * 4,
                           'Cash And Cash Equivalents': [100] * 4}, index=self._Q, dtype=float).T
        cf = pd.DataFrame({'Free Cash Flow': [80] * 4}, index=self._Q, dtype=float).T
        pos = grade_ticker(MagicMock(quarterly_income_stmt=inc_pos, quarterly_balance_sheet=bs,
                                     quarterly_cashflow=cf, cashflow=pd.DataFrame()))
        neg = grade_ticker(MagicMock(quarterly_income_stmt=inc_neg, quarterly_balance_sheet=bs,
                                     quarterly_cashflow=cf, cashflow=pd.DataFrame()))
        self.assertEqual(rank[neg['rating']], rank[pos['rating']] - 2)
        self.assertIsNone(dict(neg['metrics'])['ND/EBITDA'])  # inf never exposed in metrics
        # Net-cash with negative EBITDA gets no EBITDA bonus and no penalty
        bs_cash = pd.DataFrame({'Total Assets': [5000] * 4, 'Total Debt': [100] * 4,
                                'Cash And Cash Equivalents': [500] * 4}, index=self._Q, dtype=float).T
        neg_cash = grade_ticker(MagicMock(quarterly_income_stmt=inc_neg, quarterly_balance_sheet=bs_cash,
                                          quarterly_cashflow=cf, cashflow=pd.DataFrame()))
        self.assertIsNone(dict(neg_cash['metrics'])['ND/EBITDA'])
        self.assertGreater(rank[neg_cash['rating']], rank[neg['rating']])


# ─── engine/ai_research.py ───

class TestAIResearch(unittest.TestCase):

    def test_format_grader_and_balance_sheet(self):
        from engine.ai_research import LynchPinResearcher
        out = LynchPinResearcher._format_grader({'grade': 'A+', 'items': [('Revenue', 0.20, '🟢'), ('COGS', 0.10, '🟢')]})
        self.assertIn('Income Grade: A+', out)
        self.assertIn('Revenue: +20%', out)
        self.assertEqual(LynchPinResearcher._format_grader(None), "Income Statement: N/A")
        bs = LynchPinResearcher._format_balance_sheet({'rating': 'AAA', 'metrics': [('IntCov', 50.0), ('ND/EBITDA', -0.5)]})
        self.assertIn('Credit Rating: AAA', bs)
        self.assertIn('IntCov: 50.0', bs)
        self.assertEqual(LynchPinResearcher._format_balance_sheet(None), "Balance Sheet: N/A")

    def test_format_technicals_and_edge(self):
        from engine.ai_research import LynchPinResearcher
        base = {'signal': 'BULLISH', 'trend': 'BULLISH', 'price_vs_sma200': 5.0, 'rsi': 55, 'atr_compression': 0.95}
        out = LynchPinResearcher._format_technicals(dict(base, accumulation_zone=(400.0, 450.0)))
        self.assertIn('BULLISH', out)
        self.assertIn('$400-$450', out)
        self.assertNotIn('Accumulation Zone', LynchPinResearcher._format_technicals(
            dict(base, accumulation_zone=(float('nan'), float('nan')))))
        self.assertNotIn('Accumulation Zone', LynchPinResearcher._format_technicals(
            {'signal': 'BEARISH', 'trend': 'BEARISH', 'price_vs_sma200': -10.0, 'rsi': 35, 'atr_compression': 1.1}))
        self.assertEqual(LynchPinResearcher._format_technicals(None), "Technicals: N/A")
        bull = LynchPinResearcher._format_edge({'bull_acc': 73.0, 'bull_pnl': 4.0, 'bull_n': 22,
                                                'bear_acc': 47.0, 'bear_pnl': 0.4, 'bear_n': 68, 'best_edge': 'BULL'})
        for needle in ('BULL', '73%', '+4.0%', '22 signals'):
            self.assertIn(needle, bull)
        bear = LynchPinResearcher._format_edge({'bull_acc': 38.0, 'bull_pnl': -0.7, 'bull_n': 37,
                                                'bear_acc': 67.0, 'bear_pnl': 3.5, 'bear_n': 30, 'best_edge': 'BEAR'})
        for needle in ('BEAR', '67%', '+3.5%'):
            self.assertIn(needle, bear)
        self.assertEqual(LynchPinResearcher._format_edge(None), "6M Directional Edge: N/A")

    def test_build_prompt_layout_and_edge_data(self):
        from engine.ai_research import LynchPinResearcher
        msft = [{'Ticker': 'MSFT', 'PE': 24.0, 'FwdPE': 21.0, '2YFwd': 18.0, '5YGrowth': '17.5%', 'PEG': 1.18,
                 'Mean': 1.81, 'Dev_SD': -2.28, 'Bull': '30.0%', 'Base': '28.0%', 'Bear': '17.5%'}]
        edge = {'MSFT': {'bull_acc': 73.0, 'bull_pnl': 4.0, 'bull_n': 22,
                         'bear_acc': 47.0, 'bear_pnl': 0.4, 'bear_n': 68, 'best_edge': 'BULL'}}
        p_edge = LynchPinResearcher.build_prompt(msft, edge_data=edge)
        for needle in ('6M Directional Edge: BULL', '73%', 'cash-secured puts'):
            self.assertIn(needle, p_edge)
        aapl = [{'Ticker': 'AAPL', 'PE': 25.0, 'FwdPE': 20.0, '2YFwd': 18.0, '5YGrowth': '15.0%', 'PEG': 1.33,
                 'Mean': 1.5, 'Dev_SD': -0.5, 'Bull': '20.0%', 'Base': '15.0%', 'Bear': '8.0%'}]
        p = LynchPinResearcher.build_prompt(aapl, idx_name="QQQ", edge_data=None)
        self.assertNotIn('6M Directional Edge: BULL', p)
        self.assertNotIn('6M Directional Edge: BEAR', p)
        self.assertNotIn('\n$TICKER:', p)  # header placeholder must not be copy-able literally
        for needle in ('AAPL', '$QQQ', 'Peter Lynch', '$<cashtag>:', '"$AAPL:"'):
            self.assertIn(needle, p)

    def test_build_prompt_terminal_peg_and_base_math(self):
        from engine.ai_research import LynchPinResearcher
        # Mean PEG 3.0, growth 20% -> terminal_peg capped at 1.67; mean 1.0 -> uses lower mean 1.00
        row = {'Ticker': 'TEST', 'PE': 30.0, 'FwdPE': 25.0, '2YFwd': 20.0, '5YGrowth': '20.0%', 'PEG': 1.5,
               'Mean': 3.0, 'Dev_SD': -1.0, 'Bull': '25.0%', 'Base': '18.0%', 'Bear': '10.0%'}
        self.assertIn('terminal PEG 1.67', LynchPinResearcher.build_prompt([row]))
        self.assertIn('terminal PEG 1.00', LynchPinResearcher.build_prompt([dict(row, PEG=0.8, Mean=1.0)]))
        # Above-mean scenario (MU-like): base PEG keeps half the premium over the 0.09 mean
        mu = [{'Ticker': 'MU*', 'PE': 22.0, 'FwdPE': 6.2, '2YFwd': 4.9, '5YGrowth': '28.7%', 'PEG': 0.22,
               'Mean': 0.09, 'Dev_SD': 2.24, 'Bull': '24.9%', 'Base': '21.4%', 'Bear': '17.5%'}]
        p_mu = LynchPinResearcher.build_prompt(mu)
        self.assertIn('terminal PEG 0.15', p_mu)
        self.assertNotIn('terminal PEG 0.09', p_mu)
        self.assertIn('= 4x implied PE', p_mu)

    def test_build_prompt_dividend_and_faded_growth(self):
        from engine.ai_research import LynchPinResearcher
        from engine.lynch_pin_core import _avg_eps_growth
        high = {'Ticker': 'HIGH', 'PE': 40.0, 'FwdPE': 25.0, '2YFwd': 18.0, '5YGrowth': '45.0%', 'PEG': 0.56,
                'Mean': 0.9, 'Dev_SD': -1.0, 'Bull': '40.0%', 'Base': '35.0%', 'Bear': '20.0%'}
        self.assertIn(f"EPS compounds at {_avg_eps_growth(45.0):.1f}%/yr for 5 years (growth fading from 45.0% to "
                      f"{45.0 ** 0.9:.1f}%)", LynchPinResearcher.build_prompt([high]))
        self.assertIn("EPS compounds at 13.0%/yr for 5 years,",
                      LynchPinResearcher.build_prompt([dict(high, Ticker='MATURE', **{'5YGrowth': '13.0%'})]))
        pep = dict(high, Ticker='PEP', **{'5YGrowth': '5.5%', 'PEG': 2.52, 'Mean': 3.92, 'DivYield': '4.8%'})
        self.assertIn("The ROIs include its 4.8% dividend yield", LynchPinResearcher.build_prompt([pep]))
        for div in ('0.0%', None):
            self.assertNotIn("dividend yield", LynchPinResearcher.build_prompt([dict(pep, DivYield=div)]))

    @patch('engine.ai_research.genai')
    def test_get_fintwit_trending_parses_tickers(self, mock_genai):
        from engine.ai_research import LynchPinResearcher
        mock_client = MagicMock()
        mock_genai.Client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.text = "AAPL\nMSFT\nNVDA\nGOOGL\nAMZN"
        mock_client.models.generate_content.return_value = mock_response

        researcher = LynchPinResearcher()
        researcher.client = mock_client
        tickers = researcher.get_fintwit_trending()
        self.assertIn('AAPL', tickers)
        self.assertIn('NVDA', tickers)
        self.assertEqual(len(tickers), 5)

    # ── normalize_narrative: coerce sloppy free-model output into main.py's layout ──

    def _main_py_parse(self, text, tickers):
        """Mirrors main.py's sentiment + per-ticker regexes."""
        import re
        sent = re.search(r'SENTIMENT:\s*(.+)', text)
        sentiment = sent.group(1).strip() if sent else ""
        bulk = text[sent.end():].strip() if sent else text
        found = {}
        for t in tickers:
            m = re.search(rf"^\${re.escape(t)}\b:?\s*\n?(.*?)(?=\n\$[A-Z]|\Z)", bulk, re.DOTALL | re.MULTILINE)
            if m:
                found[t] = m.group(1).strip()
        return sentiment, found

    def test_normalize_headers_and_sentiment(self):
        """Reproduces literal '$TICKER: ARM' templates, bare/markdown headers, and prose stopword tickers."""
        from engine.ai_research import LynchPinResearcher
        raw = ("Market sentiment for SMH is mixed but leaning bullish on AI-driven tech.\n\n"
               "$TICKER: ARM\n🤖: ARM trades at a premium.\n📊 Reverse DCF: math.\n🧪 Stomach Test: risk.\n\n"
               "$TICKER: NVDA\n🤖: NVDA leads.\n")
        out = LynchPinResearcher.normalize_narrative(raw, ["ARM", "NVDA"])
        sentiment, found = self._main_py_parse(out, ["ARM", "NVDA"])
        self.assertEqual(sentiment, "Market sentiment for SMH is mixed but leaning bullish on AI-driven tech.")
        self.assertTrue(found["ARM"].startswith("🤖: ARM trades at a premium."))
        self.assertIn("🧪 Stomach Test: risk.", found["ARM"])
        self.assertEqual(found["NVDA"], "🤖: NVDA leads.")

        raw2 = ("SENTIMENT: fine.\n\nASML:\n🤖: a\n\n**TICKER: TSM**\n🤖: b\n\n**$ADI**\n🤖: c\n\n"
                "Ticker - NXPI\n🤖: d\n")
        _, found2 = self._main_py_parse(LynchPinResearcher.normalize_narrative(raw2, ["ASML*", "TSM", "ADI", "NXPI"]),
                                        ["ASML", "TSM", "ADI", "NXPI"])
        self.assertEqual(found2, {"ASML": "🤖: a", "TSM": "🤖: b", "ADI": "🤖: c", "NXPI": "🤖: d"})

        # 'ON' inside prose stays untouched; whole-line 'ON' becomes header
        raw3 = "SENTIMENT: s.\n\n$AAPL:\n🤖: Keep an eye ON this one.\nON\n🤖: ON Semi narrative.\n"
        out3 = LynchPinResearcher.normalize_narrative(raw3, ["AAPL", "ON"])
        self.assertIn("Keep an eye ON this one.", out3)
        _, found3 = self._main_py_parse(out3, ["AAPL", "ON"])
        self.assertEqual(found3, {"AAPL": "🤖: Keep an eye ON this one.", "ON": "🤖: ON Semi narrative."})

    def test_normalize_passthrough_and_guards(self):
        from engine.ai_research import LynchPinResearcher
        good = ("SENTIMENT: $SMH is riding high.\n\n$ARM:\n🤖: x\n📊 Reverse DCF: y\n🧪 Stomach Test: z\n\n"
                "$NVDA:\n🤖: q\n")
        self.assertEqual(LynchPinResearcher.normalize_narrative(good, ["ARM", "NVDA"]), good)
        self.assertEqual(LynchPinResearcher.normalize_narrative("AI Research Error: boom", ["ARM"]),
                         "AI Research Error: boom")
        self.assertEqual(LynchPinResearcher.normalize_narrative("", ["ARM"]), "")
        # Safety-classifier verdict without ticker blocks must not be promoted to SENTIMENT
        self.assertEqual(LynchPinResearcher.normalize_narrative("User Safety: safe", ["ARM"]), "User Safety: safe")

    def test_normalize_brackets_and_portfolio_preamble(self):
        from engine.ai_research import LynchPinResearcher
        pf = "Well built but concentrated.\n\nPORTFOLIO:\n🐂 Bull: good.\n\n🐻 Bear: bad.\n\n$TICKER: AAPL\n🤖: a\n"
        out_pf = LynchPinResearcher.normalize_narrative(pf, ["AAPL"])
        self.assertTrue(out_pf.startswith("SENTIMENT: Well built but concentrated."))
        self.assertIn("\nPORTFOLIO:\n🐂 Bull: good.", out_pf)

        raw = ("SENTIMENT: ok.\n\n$ARM:\n"
               "🤖: [Overview: ARM's EPS surges 108% but trades at 86.7x FwdPE; B-grade income hints cost risk.]\n"
               "📊 Reverse DCF: [Arm's ecosystem leadership needs a 12.3% base ROI, forcing EPS to compound\n"
               "at 34.8%/yr for 5 years [see dataset].]\n"
               "🧪 Stomach Test: [AAA credit and Cash/Debt 6.6x cushion the balance sheet.]\n\n"
               "$NVDA:\n🤖: plain text with [an aside] stays.\n📊 Reverse DCF: [unclosed bracket\n\n"
               "🧪 Stomach Test: [closed.]\n")
        out = LynchPinResearcher.normalize_narrative(raw, ["ARM", "NVDA"])
        self.assertIn("🤖: ARM's EPS surges 108% but trades at 86.7x FwdPE; B-grade income hints cost risk.\n", out)
        self.assertIn("📊 Reverse DCF: Arm's ecosystem leadership needs a 12.3% base ROI, forcing EPS to compound\n"
                      "at 34.8%/yr for 5 years [see dataset].\n", out)
        self.assertIn("🧪 Stomach Test: AAA credit and Cash/Debt 6.6x cushion the balance sheet.\n", out)
        self.assertIn("🤖: plain text with [an aside] stays.", out)
        self.assertIn("📊 Reverse DCF: [unclosed bracket\n\n🧪 Stomach Test: closed.\n", out)
        self.assertNotIn("Overview:", out)


# ─── engine/ai_research.py — 3-tier fallback chain ───

class TestAIFallbackChain(unittest.TestCase):
    """best Gemini → backup Gemini → OpenRouter free router, ATTEMPTS_PER_TIER tries each.

    Attempt counts are read from ``LynchPinResearcher.ATTEMPTS_PER_TIER`` so the tests track
    the engine when it is tuned.
    """

    @property
    def n(self):
        from engine.ai_research import LynchPinResearcher
        return LynchPinResearcher.ATTEMPTS_PER_TIER

    def _make(self, mock_genai, openrouter_key="or-test-key", meta_key=None):
        from engine.ai_research import LynchPinResearcher
        mock_client = MagicMock()
        mock_genai.Client.return_value = mock_client
        env = {"GEMINI_API_KEY": "g-key"}
        if openrouter_key:
            env["OPENROUTER_API_KEY"] = openrouter_key
        if meta_key:
            env["META_API_KEY"] = meta_key
        with patch.dict(os.environ, env, clear=True):
            researcher = LynchPinResearcher()
        researcher.client = mock_client
        return researcher, mock_client

    @staticmethod
    def _meta_response(text=None, status=200, error=None, reasoning=True, output_text_field=False):
        """Mock a non-streaming Meta Responses API reply (OpenAI Responses item layout)."""
        r = MagicMock()
        r.status_code = status
        r.text = "body"
        if error is not None:
            r.json.return_value = {"error": error}
            return r
        output = []
        if reasoning:
            output.append({"type": "reasoning", "id": "rs_1", "summary": []})
        if text is not None:
            output.append({"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": text, "annotations": []}]})
        body = {"id": "resp_1", "model": "muse-spark-1.3-contributor", "status": "completed", "output": output,
                "usage": {"input_tokens": 2500, "output_tokens": 3100}}
        if output_text_field:
            body["output_text"] = text
        r.json.return_value = body
        return r

    @staticmethod
    def _gemini_response(text):
        r = MagicMock()
        r.text = text
        return r

    @staticmethod
    def _openrouter_response(content=None, status=200, error=None):
        """Mock a streaming OpenRouter response (SSE lines, as in the curl quick-start)."""
        import json
        r = MagicMock()
        r.status_code = status
        r.text = "body"
        model = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"

        def chunk(delta, finish=None):
            return "data: " + json.dumps({
                "id": "gen-1", "object": "chat.completion.chunk", "model": model, "provider": "Nvidia",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            })

        if error is not None:
            lines = ["data: " + json.dumps({"error": error}), "", "data: [DONE]"]
        else:
            words = content.split(" ") if content else []
            lines = [
                # reasoning-only deltas first — must NOT end up in the returned text
                chunk({"content": "", "role": "assistant", "reasoning": "We"}),
                "",
                chunk({"content": "", "role": "assistant", "reasoning": " need to greet."}),
                "",
            ]
            for i, w in enumerate(words):
                lines += [chunk({"content": (" " if i else "") + w, "role": "assistant"}), ""]
            lines += [chunk({"content": "", "role": "assistant", "reasoning": None}, finish="stop"), "", "data: [DONE]"]
        r.iter_lines.return_value = iter(lines)
        return r

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_best_model_succeeds_first_try_and_alias(self, mock_genai, mock_post, mock_sleep):
        researcher, client = self._make(mock_genai)
        client.models.generate_content.return_value = self._gemini_response("ok")
        self.assertEqual(researcher._call_ai("p"), "ok")
        self.assertEqual(researcher._call_gemini("p"), "ok")
        self.assertEqual(client.models.generate_content.call_count, 2)
        self.assertEqual(client.models.generate_content.call_args.kwargs['model'], researcher.best_model)
        mock_post.assert_not_called()
        mock_sleep.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_best_busy_every_attempt_then_backup_without_trailing_sleep(self, mock_genai, mock_post, mock_sleep):
        """After BEST exhausts its attempts, it switches straight to BACKUP with no extra sleep after the last try."""
        researcher, client = self._make(mock_genai)
        busy = [Exception("503 UNAVAILABLE"), Exception("429 RESOURCE_EXHAUSTED")]
        client.models.generate_content.side_effect = \
            [busy[i % 2] for i in range(self.n)] + [self._gemini_response("backup ok")]
        self.assertEqual(researcher._call_ai("p"), "backup ok")
        models = [c.kwargs['model'] for c in client.models.generate_content.call_args_list]
        self.assertEqual(models, [researcher.best_model] * self.n + [researcher.backup_model])
        waits = [c.args[0] for c in mock_sleep.call_args_list]
        self.assertEqual(len(waits), self.n - 1)
        if self.n == 3:
            self.assertNotIn(researcher.MAX_DELAY, waits)
        mock_post.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_gemini_exhausted_falls_back_to_openrouter(self, mock_genai, mock_post, mock_sleep):
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        mock_post.return_value = self._openrouter_response("openrouter ok")

        self.assertEqual(researcher._call_ai("hello", delay=0), "openrouter ok")
        self.assertEqual(client.models.generate_content.call_count, 2 * self.n)  # best + backup
        self.assertEqual(mock_post.call_count, 1)
        kwargs = mock_post.call_args.kwargs
        self.assertEqual(mock_post.call_args.args[0], "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(kwargs['json']['model'], "openrouter/free")
        self.assertTrue(kwargs['json']['stream'])
        self.assertTrue(kwargs['stream'])
        self.assertEqual(kwargs['json']['messages'], [{"role": "user", "content": "hello"}])
        self.assertEqual(kwargs['headers']['Authorization'], "Bearer or-test-key")
        self.assertEqual(mock_sleep.call_count, 2 * (self.n - 1))  # between attempts only, never before a tier switch

    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_openrouter_stream_parsing(self, mock_genai, mock_post):
        researcher, _ = self._make(mock_genai)
        mock_post.return_value = self._openrouter_response("Hello! How can I assist you today?")
        text = researcher._call_openrouter_model("openrouter/free", "Hello")
        self.assertEqual(text, "Hello! How can I assist you today?")
        self.assertNotIn("need to greet", text)
        mock_post.return_value = self._openrouter_response("")  # reasoning only, no answer
        with self.assertRaises(RuntimeError):
            researcher._call_openrouter_model("openrouter/free", "Hello")

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_all_tiers_exhausted_returns_error(self, mock_genai, mock_post, mock_sleep):
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        mock_post.return_value = self._openrouter_response(status=429)

        result = researcher._call_ai("p", delay=0)
        self.assertTrue(result.startswith("AI Research Error:"))
        self.assertIn("OpenRouter HTTP 429", result)
        self.assertEqual(client.models.generate_content.call_count, 2 * self.n)
        self.assertEqual(mock_post.call_count, self.n)
        self.assertEqual(mock_sleep.call_count, 3 * (self.n - 1))  # 3 tiers × gaps between attempts

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_openrouter_200_with_error_envelope_is_retried(self, mock_genai, mock_post, mock_sleep):
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        mock_post.side_effect = [
            self._openrouter_response(error={"code": 429, "message": "Rate limited"}),
            self._openrouter_response("second try ok"),
        ]
        self.assertEqual(researcher._call_ai("p", delay=0), "second try ok")
        self.assertEqual(mock_post.call_count, 2)

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_tier_selection_by_available_keys(self, mock_genai, mock_post, mock_sleep):
        from engine.ai_research import LynchPinResearcher
        # Gemini only (no OpenRouter key)
        researcher, client = self._make(mock_genai, openrouter_key=None)
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        self.assertTrue(researcher._call_ai("p", delay=0).startswith("AI Research Error:"))
        self.assertEqual(client.models.generate_content.call_count, 2 * self.n)
        mock_post.assert_not_called()
        self.assertEqual(mock_sleep.call_count, 2 * (self.n - 1))
        self.assertEqual([t[0] for t in researcher._tiers()], ["BEST", "BACKUP"])
        # OpenRouter only (no Gemini key)
        mock_genai.Client.reset_mock()
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "or-test-key"}, clear=True):
            or_only = LynchPinResearcher()
        mock_genai.Client.assert_not_called()
        self.assertIsNone(or_only.client)
        self.assertEqual([t[0] for t in or_only._tiers()], ["OPENROUTER"])
        mock_post.return_value = self._openrouter_response("openrouter ok")
        self.assertEqual(or_only._call_ai("p", delay=0), "openrouter ok")
        # No keys at all
        with patch.dict(os.environ, {}, clear=True):
            empty = LynchPinResearcher()
        self.assertEqual(empty._tiers(), [])
        self.assertTrue(empty._call_ai("p").startswith("AI Research Error:"))

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_non_transient_error_switches_tier_immediately(self, mock_genai, mock_post, mock_sleep):
        researcher, client = self._make(mock_genai, openrouter_key=None)
        client.models.generate_content.side_effect = [
            Exception("404 model not found"), self._gemini_response("backup ok")
        ]
        self.assertEqual(researcher._call_ai("p", delay=0), "backup ok")
        models = [c.kwargs['model'] for c in client.models.generate_content.call_args_list]
        self.assertEqual(models, [researcher.best_model, researcher.backup_model])
        mock_sleep.assert_not_called()
        # Both Gemini tiers failing with 404 each try once (no re-roll)
        client.models.generate_content.reset_mock()
        client.models.generate_content.side_effect = Exception("404 model not found")
        researcher._call_ai("p")
        self.assertEqual(client.models.generate_content.call_count, 2)

    # ── reply validation: garbage replies burn an attempt and are retried without sleeping ──

    GOOD = "SENTIMENT: fine.\n\n$ARM:\n🤖: a\n\n$NVDA:\n🤖: b\n"

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_unusable_reply_is_retried_immediately_on_same_tier(self, mock_genai, mock_post, mock_sleep):
        """Reproduces openrouter/free routing to a safety classifier: 'User Safety: safe'."""
        from engine.ai_research import LynchPinResearcher
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = [
            self._gemini_response("User Safety: safe"), self._gemini_response(self.GOOD)
        ]
        tickers = ["ARM", "NVDA"]
        check = lambda t: LynchPinResearcher.narrative_gaps(LynchPinResearcher.normalize_narrative(t, tickers), tickers)
        self.assertEqual(researcher._call_ai("p", delay=0, check=check), self.GOOD)
        models = [c.kwargs['model'] for c in client.models.generate_content.call_args_list]
        self.assertEqual(models, [researcher.best_model, researcher.best_model])  # same tier, 2nd attempt
        mock_sleep.assert_not_called()  # not a capacity problem → no 30s pause
        mock_post.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_partial_coverage_wins_fallback(self, mock_genai, mock_post, mock_sleep):
        """When every reply is rejected by check, the reply with highest ticker coverage beats longer garbage."""
        researcher, client = self._make(mock_genai, openrouter_key=None)
        partial = "SENTIMENT: ok.\n\n$AAPL:\n🤖: a\n"  # MSFT missing → rejected, coverage 1
        garbage = "User Safety: safe. " * 20             # longer, coverage 0
        replies = [garbage] * (2 * self.n)
        replies[self.n] = partial  # first BACKUP attempt is the least-bad one
        client.models.generate_content.side_effect = [self._gemini_response(r) for r in replies]
        check, score = self._gaps_and_score(["AAPL", "MSFT"])
        self.assertEqual(researcher._call_ai("p", delay=0, check=check, score=score), partial)
        self.assertEqual(client.models.generate_content.call_count, 2 * self.n)
        mock_sleep.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_zero_coverage_fallback_and_unchecked_calls(self, mock_genai, mock_post, mock_sleep):
        """Zero-coverage safety text never wins the fallback, while calls without check pass through unchanged."""
        researcher, client = self._make(mock_genai, openrouter_key=None)
        client.models.generate_content.return_value = self._gemini_response("User Safety: safe")
        self.assertEqual(researcher._call_ai("p", delay=0), "User Safety: safe")
        self.assertEqual(client.models.generate_content.call_count, 1)
        check, score = self._gaps_and_score(["AAPL", "MSFT"])
        out = researcher._call_ai("p", delay=0, check=check, score=score)
        self.assertTrue(out.startswith("AI Research Error:"), out)
        self.assertIn("every AI reply was unusable", out)

    def test_narrative_gaps_and_coverage(self):
        from engine.ai_research import LynchPinResearcher as R
        t = ["ARM", "NVDA*"]
        self.assertIsNone(R.narrative_gaps(self.GOOD, t))
        self.assertEqual(R.narrative_gaps("", t), "empty reply")
        self.assertEqual(R.narrative_gaps("AI Research Error: x", t), "empty reply")
        self.assertEqual(R.narrative_gaps("User Safety: safe", t),
                         "no SENTIMENT line; 0/2 ticker blocks (missing: ARM, NVDA)")
        self.assertEqual(R.narrative_gaps("SENTIMENT: s.\n\n$ARM:\n🤖: a\n\n$NVDA:\n", t),
                         "1/2 ticker blocks (missing: NVDA)")
        self.assertEqual(R.narrative_gaps("SENTIMENT:\n\n$ARM:\n🤖: a\n\n$NVDA:\n🤖: b\n", t), "no SENTIMENT line")
        self.assertIsNone(R.narrative_gaps("SENTIMENT: s.\n\n$ARM:\n🤖: a\n", t, min_ticker_ratio=0.5))
        self.assertEqual(R.narrative_coverage("User Safety: safe", t), 0)
        self.assertEqual(R.narrative_coverage("", t), 0)
        self.assertEqual(R.narrative_coverage("AI Research Error: x", t), 0)
        self.assertEqual(R.narrative_coverage("SENTIMENT: s.\n\n$ARM:\n🤖: a\n\n$NVDA:\n", t), 1)
        self.assertEqual(R.narrative_coverage(self.GOOD, t), 2)

    @patch('engine.ai_research.genai')
    def test_get_batch_narrative_retries_garbage_then_normalizes(self, mock_genai):
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = [
            self._gemini_response("User Safety: safe"),
            self._gemini_response("Bullish week.\n\n$TICKER: AAPL\n🤖: a\n"),
        ]
        data = [{'Ticker': 'AAPL', 'PE': 25.0, 'FwdPE': 20.0, '2YFwd': 18.0, '5YGrowth': '10.0%',
                 'PEG': 2.0, 'Mean': 2.5, 'Dev_SD': -1.0, 'Bull': '1%', 'Base': '1%', 'Bear': '1%'}]
        with patch('engine.ai_research.time.sleep') as mock_sleep:
            out = researcher.get_batch_narrative(data)
            mock_sleep.assert_not_called()
        self.assertEqual(out, "SENTIMENT: Bullish week.\n\n$AAPL:\n🤖: a\n")
        self.assertEqual(client.models.generate_content.call_count, 2)

    # ── 2026-09-20 run: exponential backoff, router re-roll, zero-coverage fallback ──

    ROW = {'Ticker': 'AAPL', 'PE': 25.0, 'FwdPE': 20.0, '2YFwd': 18.0, '5YGrowth': '10.0%',
           'PEG': 2.0, 'Mean': 2.5, 'Dev_SD': -1.0, 'Bull': '1%', 'Base': '1%', 'Bear': '1%'}

    def _gaps_and_score(self, tickers):
        from engine.ai_research import LynchPinResearcher as R
        norm = lambda t: R.normalize_narrative(t, tickers)
        return (lambda t: R.narrative_gaps(norm(t), tickers)), (lambda t: R.narrative_coverage(norm(t), tickers))

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_busy_retries_use_exponential_backoff_capped_at_max_delay(self, mock_genai, mock_post, mock_sleep):
        """Within a tier waits double (30s, 60s, capped at MAX_DELAY) and reset on the next tier."""
        researcher, client = self._make(mock_genai, openrouter_key=None)
        self.assertEqual([researcher._backoff(30, i) for i in range(5)], [30, 60, 120, 120, 120])
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        researcher._call_ai("p")  # default delay=30
        waits = [c.args[0] for c in mock_sleep.call_args_list]
        gaps = [min(30 * 2 ** i, researcher.MAX_DELAY) for i in range(self.n - 1)]
        self.assertEqual(waits, gaps * 2)
        if self.n == 3:
            self.assertEqual(waits, [30, 60, 30, 60])

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_transient_error_does_not_poison_a_later_success(self, mock_genai, mock_post, mock_sleep):
        """Regression guard: a 503 on attempt 1 must not cause the successful attempt 2 to be
        classified as 'busy' (the transient check must only run inside the except path)."""
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = [Exception("503 UNAVAILABLE"), self._gemini_response("ok")]
        self.assertEqual(researcher._call_ai("p", delay=0), "ok")
        self.assertEqual(client.models.generate_content.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)
        mock_post.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_openrouter_fatal_error_switches_tier_instead_of_rerolling(self, mock_genai, mock_post, mock_sleep):
        """A 401 is account-level: drawing a different model cannot fix it, so don't burn the tier's attempts."""
        researcher, client = self._make(mock_genai, meta_key="k")
        client.models.generate_content.side_effect = Exception("404 model not found")
        mock_post.side_effect = [
            self._openrouter_response(status=401),                          # → switch tier, no re-roll
            self._meta_response("SENTIMENT: ok.\n\n$AAPL:\n🤖: a\n"),        # Meta answers
        ]
        out = researcher._call_ai("p")
        self.assertEqual(out.strip(), "SENTIMENT: ok.\n\n$AAPL:\n🤖: a")
        urls = [c.args[0] for c in mock_post.call_args_list]
        self.assertEqual(urls, ["https://openrouter.ai/api/v1/chat/completions", "https://api.meta.ai/v1/responses"])
        mock_sleep.assert_not_called()

    def test_fatal_and_transient_error_classification(self):
        from engine.ai_research import _is_fatal, _is_transient
        for msg in (
            "OpenRouter HTTP 401: {\"error\":{\"message\":\"No auth credentials found\"}}",
            "OpenRouter HTTP 402: insufficient credits",
            "Meta HTTP 403: Forbidden",
            "Meta error invalid_api_key: bad key",
            "429 RESOURCE_EXHAUSTED: Your project has exceeded its monthly spending cap",
            "429 RESOURCE_EXHAUSTED: Your prepayment credits are depleted",
            "403 PERMISSION_DENIED: BILLING_DISABLED",
            "400 INVALID_ARGUMENT: API key not valid. Please pass a valid API key.",
            "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel-FreeTier",
        ):
            self.assertTrue(_is_fatal(msg), msg)
            self.assertFalse(_is_transient(msg), msg)
        self.assertFalse(_is_fatal("OpenRouter returned empty content (model: x)"))
        for msg in ("429 RESOURCE_EXHAUSTED", "429 RESOURCE_EXHAUSTED: GenerateRequestsPerMinute",
                    "503 UNAVAILABLE", "OpenRouter HTTP 429: slow down"):
            self.assertFalse(_is_fatal(msg), msg)
            self.assertTrue(_is_transient(msg), msg)

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_openrouter_non_transient_error_rerolls_instead_of_switching_tier(self, mock_genai, mock_post, mock_sleep):
        """Sept 20: 'OpenRouter returned empty content (liquid/lfm-2.5-2.6b)' abandoned the tier with an
        attempt unused. On the random router a bad draw must just be re-rolled."""
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = Exception("404 model not found")  # skip both Gemini tiers fast
        bad = [self._openrouter_response("User Safety: safe"),   # safety classifier → rejected by check
               self._openrouter_response("")]                     # empty content → RuntimeError (non-transient)
        mock_post.side_effect = [bad[i % 2] for i in range(self.n - 1)] + \
            [self._openrouter_response("SENTIMENT: ok.\n\n$AAPL:\n🤖: a\n")]  # last attempt: good
        check, score = self._gaps_and_score(["AAPL"])
        out = researcher._call_ai("p", check=check, score=score)
        self.assertEqual(out.strip(), "SENTIMENT: ok.\n\n$AAPL:\n🤖: a")
        self.assertEqual(mock_post.call_count, self.n)  # every OpenRouter attempt was used, tier not abandoned
        mock_sleep.assert_not_called()               # none of those failures is a capacity problem

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_get_batch_narrative_sept20_scenario_ends_in_error_not_safety_text(self, mock_genai, mock_post, mock_sleep):
        """Full replay: Gemini 503 ×6, OpenRouter → safety classifier, empty content, safety classifier."""
        researcher, client = self._make(mock_genai)
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        bad = [self._openrouter_response("User Safety: safe"), self._openrouter_response("")]
        mock_post.side_effect = [bad[i % 2] for i in range(self.n)]  # safety, empty, safety, ...
        out = researcher.get_batch_narrative([self.ROW])
        self.assertTrue(out.startswith("AI Research Error:"), out)
        self.assertNotIn("User Safety", out)
        self.assertEqual(client.models.generate_content.call_count, 2 * self.n)
        self.assertEqual(mock_post.call_count, self.n)  # the tier was NOT abandoned after the empty reply
        waits = [c.args[0] for c in mock_sleep.call_args_list]
        self.assertEqual(waits, [30, 60] * 2 if self.n == 3 else waits)
        self.assertEqual(len(waits), 2 * (self.n - 1))

    # ── Tier 4: Meta Muse Spark 1.3 Contributor (paid) — used only after Gemini ×2 and OpenRouter fail ──

    @patch('engine.ai_research.genai')
    def test_meta_tier_joins_last_only_with_key(self, mock_genai):
        researcher, _ = self._make(mock_genai)
        self.assertEqual([t[0] for t in researcher._tiers()], ["BEST", "BACKUP", "OPENROUTER"])
        researcher, _ = self._make(mock_genai, meta_key="meta-test-key")
        tiers = researcher._tiers()
        self.assertEqual([t[0] for t in tiers], ["BEST", "BACKUP", "OPENROUTER", "META (paid)"])
        self.assertEqual(tiers[-1][1], "muse-spark-1.3-contributor")
        self.assertFalse(tiers[-1][3])  # single fixed model → no re-roll semantics
        # dev.meta.ai quick-start uses MODEL_API_KEY — accepted as an alias
        with patch.dict(os.environ, {"MODEL_API_KEY": "alias-key"}, clear=True):
            from engine.ai_research import LynchPinResearcher
            self.assertEqual(LynchPinResearcher().meta_api_key, "alias-key")

    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_meta_call_parsing_and_errors(self, mock_genai, mock_post):
        researcher, _ = self._make(mock_genai, meta_key="meta-test-key")
        mock_post.return_value = self._meta_response("SENTIMENT: ok.\n\n$AAPL:\n🤖: a\n")
        self.assertEqual(researcher._call_meta_model("muse-spark-1.3-contributor", "hello"),
                         "SENTIMENT: ok.\n\n$AAPL:\n🤖: a")
        self.assertEqual(mock_post.call_args.args[0], "https://api.meta.ai/v1/responses")
        kw = mock_post.call_args.kwargs
        self.assertEqual(kw['headers']['Authorization'], "Bearer meta-test-key")
        self.assertEqual(kw['json']['model'], "muse-spark-1.3-contributor")
        self.assertFalse(kw['json']['stream'])
        self.assertEqual(kw['json']['input'],
                         [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}])
        # Prefers output_text field; reasoning-only / HTTP / envelope errors raise
        mock_post.return_value = self._meta_response("via field", output_text_field=True)
        self.assertEqual(researcher._call_meta_model("m", "p"), "via field")
        mock_post.return_value = self._meta_response(None)
        with self.assertRaisesRegex(RuntimeError, "Meta returned empty content"):
            researcher._call_meta_model("m", "p")
        mock_post.return_value = self._meta_response(status=429)
        with self.assertRaisesRegex(RuntimeError, "Meta HTTP 429"):
            researcher._call_meta_model("m", "p")
        mock_post.return_value = self._meta_response(error={"code": "invalid_api_key", "message": "bad key"})
        with self.assertRaisesRegex(RuntimeError, "Meta error invalid_api_key: bad key"):
            researcher._call_meta_model("m", "p")

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_meta_fallback_ordering(self, mock_genai, mock_post, mock_sleep):
        """Paid Meta tier is skipped when OpenRouter answers, and reached only after Gemini and OpenRouter exhaust."""
        researcher, client = self._make(mock_genai, meta_key="k")
        client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        good = "SENTIMENT: ok.\n\n$AAPL:\n🤖: a\n"
        # Free OpenRouter succeeds → Meta never called
        mock_post.return_value = self._openrouter_response(good)
        researcher.get_batch_narrative([self.ROW])
        self.assertEqual([c.args[0] for c in mock_post.call_args_list],
                         ["https://openrouter.ai/api/v1/chat/completions"])
        # OpenRouter returns garbage ×n → Meta answers on call n+1
        client.models.generate_content.reset_mock()
        mock_post.reset_mock()
        mock_post.side_effect = [self._openrouter_response("User Safety: safe")] * self.n + [self._meta_response(good)]
        out = researcher.get_batch_narrative([self.ROW])
        self.assertEqual(out.strip(), good.strip())
        self.assertEqual(client.models.generate_content.call_count, 2 * self.n)
        self.assertEqual(mock_post.call_count, self.n + 1)
        self.assertEqual(mock_post.call_args.args[0], "https://api.meta.ai/v1/responses")

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.requests.post')
    @patch('engine.ai_research.genai')
    def test_meta_rate_limit_uses_backoff_then_gives_up(self, mock_genai, mock_post, mock_sleep):
        """Meta is 'rate-limited by tokens' → 429 is transient: retried with 30/60/120 backoff on the same tier."""
        researcher, client = self._make(mock_genai, openrouter_key=None, meta_key="k")
        client.models.generate_content.side_effect = Exception("404 model not found")  # both Gemini tiers skip
        mock_post.return_value = self._meta_response(status=429)
        out = researcher._call_ai("p")
        self.assertTrue(out.startswith("AI Research Error: Meta HTTP 429"))
        self.assertEqual(mock_post.call_count, self.n)
        waits = [c.args[0] for c in mock_sleep.call_args_list]
        self.assertEqual(waits, [min(30 * 2 ** i, researcher.MAX_DELAY) for i in range(self.n - 1)])

    # ── Tier 1 (optional): Paid Gemini (separate billing-linked key, e.g. Google AI Pro credits) ──

    @patch('engine.ai_research.genai')
    def test_paid_gemini_tier_joins_first_only_with_key(self, mock_genai):
        from engine.ai_research import LynchPinResearcher, GEMINI_PAID_MODEL
        paid_client, free_client = MagicMock(), MagicMock()
        mock_genai.Client.side_effect = [paid_client, free_client]
        env = {"GEMINI_PAID_API_KEY": "paid-key", "GEMINI_API_KEY": "free-key",
               "OPENROUTER_API_KEY": "or-key", "META_API_KEY": "meta-key"}
        with patch.dict(os.environ, env, clear=True):
            researcher = LynchPinResearcher()
        self.assertEqual(mock_genai.Client.call_args_list[0].kwargs, {"api_key": "paid-key"})
        self.assertEqual(mock_genai.Client.call_args_list[1].kwargs, {"api_key": "free-key"})
        self.assertIs(researcher.paid_client, paid_client)
        self.assertIs(researcher.client, free_client)
        tiers = researcher._tiers()
        self.assertEqual([t[0] for t in tiers],
                         ["GEMINI (paid)", "BEST", "BACKUP", "OPENROUTER", "META (paid)"])
        self.assertEqual(tiers[0][1], GEMINI_PAID_MODEL)
        self.assertEqual(tiers[0][1], "gemini-4-neon")
        self.assertEqual(tiers[1][1], "gemini-3.6-flash")
        self.assertEqual(tiers[2][1], "gemini-flash-lite-latest")

        # Model override via GEMINI_PAID_MODEL
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "paid-key", "GEMINI_PAID_MODEL": "gemini-4-carbon"},
                        clear=True):
            mock_genai.Client.side_effect = None
            mock_genai.Client.return_value = paid_client
            r2 = LynchPinResearcher()
        self.assertEqual(r2._tiers()[0][1], "gemini-4-carbon")
        self.assertEqual([t[0] for t in r2._tiers()], ["GEMINI (paid)"])  # works even without free key

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.genai')
    def test_paid_gemini_succeeds_without_touching_free_tier(self, mock_genai, mock_sleep):
        from engine.ai_research import LynchPinResearcher
        paid_client, free_client = MagicMock(), MagicMock()
        paid_client.models.generate_content.return_value = self._gemini_response("neon ok")
        mock_genai.Client.side_effect = [paid_client, free_client]
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "paid-key", "GEMINI_API_KEY": "free-key"}, clear=True):
            researcher = LynchPinResearcher()
        self.assertEqual(researcher._call_ai("p"), "neon ok")
        self.assertEqual(paid_client.models.generate_content.call_count, 1)
        self.assertEqual(paid_client.models.generate_content.call_args.kwargs["model"], "gemini-4-neon")
        free_client.models.generate_content.assert_not_called()
        mock_sleep.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.genai')
    def test_paid_gemini_spend_cap_or_depleted_credits_falls_back_immediately_to_free(self, mock_genai, mock_sleep):
        """AI Studio spend-cap / prepay depletion arrives as HTTP 429 RESOURCE_EXHAUSTED — must NOT sleep
        90s retrying 3x; must drop straight to free gemini-3.6-flash → gemini-flash-lite-latest."""
        from engine.ai_research import LynchPinResearcher
        billing_errors = [
            "429 RESOURCE_EXHAUSTED. {'error': {'message': 'Your project has exceeded its monthly spending cap.'}}",
            "429 RESOURCE_EXHAUSTED. {'error': {'message': 'Your prepayment credits are depleted.'}}",
            "403 PERMISSION_DENIED. BILLING_DISABLED for project",
            "429 RESOURCE_EXHAUSTED. GenerateRequestsPerDayPerProjectPerModel-FreeTier exceeded",
        ]
        for err_msg in billing_errors:
            mock_sleep.reset_mock()
            paid_client, free_client = MagicMock(), MagicMock()
            paid_client.models.generate_content.side_effect = Exception(err_msg)
            free_client.models.generate_content.side_effect = [
                Exception("404 temp"),  # skip BEST to prove BACKUP is also reachable
                self._gemini_response("free backup ok"),
            ]
            mock_genai.Client.side_effect = [paid_client, free_client]
            with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "paid-key", "GEMINI_API_KEY": "free-key"}, clear=True):
                researcher = LynchPinResearcher()
            self.assertEqual(researcher._call_ai("p"), "free backup ok", err_msg)
            self.assertEqual(paid_client.models.generate_content.call_count, 1, err_msg)
            free_models = [c.kwargs["model"] for c in free_client.models.generate_content.call_args_list]
            self.assertEqual(free_models, ["gemini-3.6-flash", "gemini-flash-lite-latest"], err_msg)
            mock_sleep.assert_not_called()

    @patch('engine.ai_research.time.sleep')
    @patch('engine.ai_research.genai')
    def test_paid_gemini_transient_503_retries_then_falls_back_to_free_36_then_lite(self, mock_genai, mock_sleep):
        from engine.ai_research import LynchPinResearcher
        paid_client, free_client = MagicMock(), MagicMock()
        paid_client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
        free_client.models.generate_content.return_value = self._gemini_response("free 3.6 ok")
        mock_genai.Client.side_effect = [paid_client, free_client]
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "paid-key", "GEMINI_API_KEY": "free-key"}, clear=True):
            researcher = LynchPinResearcher()
        self.assertEqual(researcher._call_ai("p"), "free 3.6 ok")
        self.assertEqual(paid_client.models.generate_content.call_count, self.n)
        self.assertEqual(free_client.models.generate_content.call_count, 1)
        self.assertEqual(free_client.models.generate_content.call_args.kwargs["model"], "gemini-3.6-flash")
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [30, 60] if self.n == 3 else [30] * (self.n - 1))

    @patch('engine.ai_research.genai')
    def test_gemini_usage_logging_and_empty_text_error(self, mock_genai):
        import io
        from contextlib import redirect_stdout
        from engine.ai_research import LynchPinResearcher
        paid_client = MagicMock()
        resp = MagicMock()
        resp.text = "neon reply"
        resp.usage_metadata = MagicMock(prompt_token_count=3800, candidates_token_count=2400, thoughts_token_count=4100)
        paid_client.models.generate_content.return_value = resp
        mock_genai.Client.return_value = paid_client
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "paid-key"}, clear=True):
            researcher = LynchPinResearcher()
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(researcher._call_ai("p"), "neon reply")
        self.assertIn("Gemini (paid) gemini-4-neon: 3800 in / 2400 (+4100 thinking) out tokens", buf.getvalue())

        # Empty / None text raises instead of passing None downstream
        empty = MagicMock()
        empty.text = None
        paid_client.models.generate_content.return_value = empty
        out = researcher._call_ai("p")
        self.assertTrue(out.startswith("AI Research Error: Gemini (paid) returned empty content"))

    @patch('engine.ai_research.genai')
    def test_paid_thinking_level_uses_sdk_or_extra_body(self, mock_genai):
        from engine.ai_research import LynchPinResearcher, GEMINI_PAID_THINKING_LEVEL
        paid_client = MagicMock()
        paid_client.models.generate_content.return_value = self._gemini_response("ok")
        mock_genai.Client.return_value = paid_client

        # SDK with thinking_level field (google-genai 2.x)
        class FakeThinkingConfig:
            model_fields = {"include_thoughts": None, "thinking_budget": None, "thinking_level": None}
            def __init__(self, thinking_level=None):
                if thinking_level == "XHIGH":
                    raise ValueError("not in enum")
                self.thinking_level = thinking_level

        class FakeHttpOptions:
            model_fields = {"extra_body": None}
            def __init__(self, extra_body=None):
                self.extra_body = extra_body

        class FakeGenConfig:
            def __init__(self, thinking_config=None, http_options=None):
                self.thinking_config = thinking_config
                self.http_options = http_options

        mock_genai.types.ThinkingConfig = FakeThinkingConfig
        mock_genai.types.HttpOptions = FakeHttpOptions
        mock_genai.types.GenerateContentConfig = FakeGenConfig

        # Unset env defaults to MEDIUM
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "k"}, clear=True):
            r = LynchPinResearcher()
        self.assertEqual(r.paid_thinking_level, GEMINI_PAID_THINKING_LEVEL)
        self.assertEqual(r.paid_thinking_level, "MEDIUM")
        self.assertEqual(r._call_ai("p"), "ok")
        cfg = paid_client.models.generate_content.call_args.kwargs.get("config")
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg.thinking_config.thinking_level, "MEDIUM")

        # Level rejected by SDK enum (e.g. XHIGH on 2.29) falls back cleanly to HttpOptions.extra_body
        paid_client.models.generate_content.reset_mock()
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "k", "GEMINI_PAID_THINKING_LEVEL": "xhigh"}, clear=True):
            r_xh = LynchPinResearcher()
        self.assertEqual(r_xh._call_ai("p"), "ok")
        cfg_xh = paid_client.models.generate_content.call_args.kwargs.get("config")
        self.assertEqual(cfg_xh.http_options.extra_body,
                         {"generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}}})

        # Older SDK without thinking_level field (google-genai 1.47.0): uses HttpOptions.extra_body
        class OldThinkingConfig:
            model_fields = {"include_thoughts": None, "thinking_budget": None}

        mock_genai.types.ThinkingConfig = OldThinkingConfig
        paid_client.models.generate_content.reset_mock()
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "k"}, clear=True):
            r_old = LynchPinResearcher()
        self.assertEqual(r_old._call_ai("p"), "ok")
        cfg_old = paid_client.models.generate_content.call_args.kwargs.get("config")
        self.assertEqual(cfg_old.http_options.extra_body,
                         {"generationConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}}})

        # Explicit DEFAULT / empty omits config entirely
        paid_client.models.generate_content.reset_mock()
        with patch.dict(os.environ, {"GEMINI_PAID_API_KEY": "k", "GEMINI_PAID_THINKING_LEVEL": "default"}, clear=True):
            r_def = LynchPinResearcher()
        self.assertIsNone(r_def.paid_thinking_level)
        self.assertEqual(r_def._call_ai("p"), "ok")
        self.assertNotIn("config", paid_client.models.generate_content.call_args.kwargs)

    def test_extract_gemini_text_skips_thoughts_and_avoids_response_text_warning(self):
        from types import SimpleNamespace
        from engine.ai_research import LynchPinResearcher

        class NoTextPropResponse:
            def __init__(self, parts):
                self.candidates = [SimpleNamespace(content=SimpleNamespace(parts=parts))]

            @property
            def text(self):
                raise AssertionError("response.text should not be accessed when candidates.parts exist")

        resp = NoTextPropResponse([
            SimpleNamespace(text="internal reasoning", thought=True),
            SimpleNamespace(text=None, thought=None, thought_signature=b"sig"),
            SimpleNamespace(text="SENTIMENT: ok.\n\n", thought=False),
            SimpleNamespace(text="$AAPL:\n🤖: solid.", thought=None),
        ])
        self.assertEqual(LynchPinResearcher._extract_gemini_text(resp), "SENTIMENT: ok.\n\n$AAPL:\n🤖: solid.")


# ─── social/threads_publisher.py ───

class TestThreadsPublisher(unittest.TestCase):

    def _pub(self):
        from social.threads_publisher import ThreadsPublisher
        pub = ThreadsPublisher.__new__(ThreadsPublisher)
        pub.access_token = "test_token"
        pub.user_id = "123"
        pub.base_url = "https://graph.threads.net/v1.0/123"
        return pub

    def test_truncate(self):
        pub = self._pub()
        self.assertEqual(pub._truncate("Hello"), "Hello")
        exact = "a" * 499
        self.assertEqual(pub._truncate(exact), exact)
        res600 = pub._truncate("a" * 600)
        self.assertEqual(len(res600), 499)
        self.assertTrue(res600.endswith("..."))
        self.assertEqual(pub._truncate("a" * 500), "a" * 496 + "...")

    @patch('social.threads_publisher.requests.post')
    def test_create_container_and_publish(self, mock_post):
        pub = self._pub()
        mock_post.return_value.json.return_value = {"id": "12345"}
        self.assertEqual(pub._create_container("Hello world"), "12345")
        self.assertEqual(mock_post.call_args[1]['params']['media_type'], 'TEXT')

        mock_post.return_value.json.return_value = {"id": "67890"}
        self.assertEqual(pub._create_container("Hello", image_url="https://example.com/img.png"), "67890")
        params = mock_post.call_args[1]['params']
        self.assertEqual(params['media_type'], 'IMAGE')
        self.assertEqual(params['image_url'], 'https://example.com/img.png')

        mock_post.return_value.json.return_value = {"id": "99999"}
        pub._create_container("Reply text", reply_to="parent_id_123", topic_tag="NVDA")
        params = mock_post.call_args[1]['params']
        self.assertEqual(params['reply_to_id'], 'parent_id_123')
        self.assertEqual(params['topic_tag'], 'NVDA')

        mock_post.return_value.json.return_value = {"id": "published_123"}
        self.assertEqual(pub._publish("container_id"), "published_123")

        mock_post.return_value.json.return_value = {"error": {"message": "Bad request"}}
        with self.assertRaises(Exception) as ctx:
            pub._create_container("fail")
        self.assertIn("Container creation failed", str(ctx.exception))


# ─── social/x_publisher.py ───

class TestXPublisher(unittest.TestCase):

    @patch('social.x_publisher.time.sleep')
    @patch('social.x_publisher.tweepy.API')
    @patch('social.x_publisher.tweepy.OAuth1UserHandler')
    @patch('social.x_publisher.tweepy.Client')
    def test_safe_create_tweet_and_media_upload(self, mock_client_cls, mock_auth, mock_api, mock_sleep):
        from social.x_publisher import XPublisher
        pub = XPublisher()
        self.assertIsNone(pub._upload_media("/nonexistent/path.png"))

        # Success on first try
        mock_response = MagicMock()
        mock_response.data = {'id': '123456'}
        pub.client.create_tweet = MagicMock(return_value=mock_response)
        self.assertEqual(pub._safe_create_tweet(text="test tweet").data['id'], '123456')
        mock_sleep.assert_not_called()

        # Retries 3 times with 5s, 10s, 15s backoff on transient 403
        pub.client.create_tweet = MagicMock(side_effect=Exception("403 Forbidden"))
        with self.assertRaises(Exception) as ctx:
            pub._safe_create_tweet(text="test")
        self.assertIn("Failed to post tweet after 3 attempts", str(ctx.exception))
        self.assertEqual(pub.client.create_tweet.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [5, 10, 15])

        # Cashtag rule violation fails immediately with no retry
        mock_sleep.reset_mock()
        pub.client.create_tweet = MagicMock(side_effect=Exception(
            "403 Forbidden\nPosts are limited to a maximum of one cashtag ($SYMBOL)."))
        with self.assertRaises(Exception):
            pub._safe_create_tweet(text="$A $B")
        self.assertEqual(pub.client.create_tweet.call_count, 1)
        mock_sleep.assert_not_called()

    def test_post_thread_sends_at_most_one_cashtag_per_post(self):
        from social.x_publisher import XPublisher, CASHTAG_RE
        with patch('social.x_publisher.tweepy.Client'), patch('social.x_publisher.tweepy.API'), \
                patch('social.x_publisher.tweepy.OAuth1UserHandler'), patch('social.x_publisher.time.sleep'):
            pub = XPublisher()
            resp = MagicMock(); resp.data = {'id': '1'}
            pub.client.create_tweet = MagicMock(return_value=resp)
            pub._upload_media = MagicMock(return_value=None)
            pub.post_thread("MARKET CLOSE: $SMH", [
                {"ticker": "BL", "text": "$BL\n\n🤖: $BL automates accounting. Target $38.10.", "image": "x.png"},
                {"ticker": "SKHY", "text": "$SKHY\n\n$SKHY:\n🤖: memory.", "image": "y.png"},
            ], "x.png", "@grok about the $SMH tickers")
            texts = [c.kwargs['text'] for c in pub.client.create_tweet.call_args_list]
            self.assertEqual(len(texts), 4)
            for t in texts:
                self.assertLessEqual(len(CASHTAG_RE.findall(t)), 1, t)
            self.assertIn("🤖: BL automates accounting. Target $38.10.", texts[1])
            self.assertTrue(texts[2].startswith("$SKHY\n\nSKHY:"))


class TestXThreadResume(unittest.TestCase):
    """A thread that dies part-way is saved so the same thread can be finished, not posted twice."""

    def _pub(self):
        from social.x_publisher import XPublisher
        with patch('social.x_publisher.tweepy.Client'), patch('social.x_publisher.tweepy.API'), \
                patch('social.x_publisher.tweepy.OAuth1UserHandler'):
            pub = XPublisher()
        pub._upload_media = MagicMock(return_value=None)
        return pub

    def test_failure_saves_the_rest_and_resume_finishes_it(self):
        import tempfile, json as _json
        path = os.path.join(tempfile.mkdtemp(), "resume.json")
        pub = self._pub()
        ids = iter(["100", "101"])

        def create(**kw):
            if kw["text"].startswith("$MU"):
                raise RuntimeError("503 Service Unavailable")
            r = MagicMock(); r.data = {"id": next(ids)}
            return r
        pub.client.create_tweet = MagicMock(side_effect=create)
        subs = [{"ticker": "NVDA", "text": "$NVDA\n\nok", "image": "n.png"},
                {"ticker": "MU", "text": "$MU\n\nfails", "image": "m.png"}]
        with patch('social.x_publisher.time.sleep'), patch('builtins.print'):
            self.assertFalse(pub.post_thread("MARKET CLOSE: $SMH", subs, "b.png", "footer", resume_path=path))
        with open(path) as f:
            state = _json.load(f)
        self.assertEqual(state["last_id"], "101")  # the NVDA reply is the last post live
        self.assertEqual([p.get("ticker") for p in state["posts"]], ["MU", None])
        self.assertTrue(state["posts"][1]["footer"])

        pub.client.create_tweet = MagicMock(side_effect=lambda **kw: MagicMock(data={"id": "200"}))
        with patch('social.x_publisher.time.sleep'), patch('builtins.print'):
            self.assertTrue(pub.resume(path))
        replies = [c.kwargs.get("in_reply_to_tweet_id") for c in pub.client.create_tweet.call_args_list]
        self.assertEqual(replies, ["101", "200"])  # MU under NVDA, then the footer under MU
        self.assertFalse(os.path.exists(path))

    def test_failure_before_anything_is_live_saves_nothing(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "resume.json")
        pub = self._pub()
        pub.client.create_tweet = MagicMock(side_effect=RuntimeError("403"))
        with patch('social.x_publisher.time.sleep'), patch('builtins.print'):
            self.assertFalse(pub.post_thread("hdr", [], "b.png", "footer", resume_path=path))
        self.assertFalse(os.path.exists(path))  # no thread exists: a re-run posts it whole


class TestScanHealth(unittest.TestCase):
    """main.py must tell Yahoo throttling apart from tickers without GARP data."""

    def _run(self, plan):
        """plan: ticker -> list of (throttled, stats) per attempt."""
        from engine import scan_health as sh
        attempts = {k: list(v) for k, v in plan.items()}

        def run(sym):
            throttled, stats = attempts[sym].pop(0)
            if throttled:
                sh.note_rate_limit()
            eng = MagicMock(); eng.info = {} if stats == "noquote" else {"currentPrice": 10}
            return eng, (stats if isinstance(stats, dict) else None)
        return run

    def test_outcomes_retry_and_abort(self):
        from engine import scan_health as sh
        waits = []
        h = sh.ScanHealth(5, sleep=waits.append, backoffs=(60, 180))
        run = self._run({"OK": [(False, {"PEG": 1})], "NOGARP": [(False, None)], "GONE": [(False, "noquote")],
                         "FLAKY": [(True, None), (False, {"PEG": 2})],
                         "DEAD": [(True, None), (True, {"PEG": 9}), (True, {"PEG": 9})]})
        with patch('builtins.print'):
            out = {s: h.analyse(s, run)[2] for s in ("OK", "NOGARP", "GONE", "FLAKY", "DEAD")}
        self.assertEqual(out, {"OK": "ok", "NOGARP": "nodata", "GONE": "no_quote", "FLAKY": "ok", "DEAD": "throttled"})
        self.assertEqual(waits, [60, 60, 180])  # FLAKY once, DEAD twice
        with patch('builtins.print'):
            _, stats, outcome = h.analyse("DEAD2", self._run({"DEAD2": [(True, {"PEG": 1})] * 3}))
        self.assertEqual((stats, outcome), (None, "throttled"))  # a throttled result is never ranked
        self.assertFalse(h.aborted)

    def test_aborts_after_repeated_throttling(self):
        from engine import scan_health as sh
        h = sh.ScanHealth(10, sleep=lambda s: None, backoffs=())
        run = self._run({s: [(True, None)] for s in "ABC"})
        with patch('builtins.print'):
            for s in "ABC":
                h.analyse(s, run)
        self.assertTrue(h.aborted)
        h.skip_rest(list("DEFG"))
        self.assertEqual(h.count("throttled"), 7)
        self.assertIn("7/10 tickers lost to Yahoo throttling", h.problems()[0])

    def test_problems_thresholds_and_degraded_picks(self):
        from engine import scan_health as sh
        h = sh.ScanHealth(20)
        h.outcomes = {f"T{i}": "ok" for i in range(17)}
        h.outcomes.update({"X1": "throttled", "X2": "throttled", "Q": "no_quote"})
        self.assertEqual(h.problems(), [])  # 2/20 = 10% is tolerated, a delisted symbol is normal
        h.outcomes["T0"] = "throttled"
        self.assertEqual(len(h.problems()), 1)
        h = sh.ScanHealth(4)
        h.outcomes = {"A": "no_quote", "B": "no_quote", "C": "no_quote", "D": "ok"}
        self.assertIn("without a quote", h.problems()[0])
        h = sh.ScanHealth(1)
        h.outcomes = {"NVDA": "ok"}
        with h.watch("NVDA", "grades/technicals"):
            sh.note_rate_limit()
        with h.watch("NVDA", "edge"):
            pass
        self.assertEqual(h.degraded, ["NVDA grades/technicals"])
        self.assertIn("degraded", h.problems()[0])
        self.assertIn("1/1 tickers analysed", h.summary())

    def test_counts_yfinance_rate_limit_errors(self):
        from engine import scan_health as sh
        from yfinance.exceptions import YFRateLimitError
        sh.install()
        before = sh.rate_limit_events()
        YFRateLimitError()
        self.assertEqual(sh.rate_limit_events(), before + 1)


class TestSinceLastTime(unittest.TestCase):

    def test_archive_round_trip_takes_the_newest_scan_of_the_week(self):
        import tempfile
        from datetime import date
        from social.scan_archive import last_picks, save_scan
        root = tempfile.mkdtemp()
        save = lambda kind, day, model=2, **p: save_scan(root, kind, [{"text": "x"}], day=day, model=model,
                                                         picks={k: {"price": v} for k, v in p.items()})
        save("smh", "2026-12-17", NVDA=100.0, MU=50.0)
        save("mags", "2026-12-21", NVDA=110.0)
        save("igv", "2026-12-11", FICO=900.0)           # 13 days old
        save("qqq", "2026-12-24", ROST=140.0)           # today: this scan's own re-run
        save("portfolio", "2026-12-20", PLTR=20.0)      # holdings, not picks
        save_scan(root, "schd", [{"text": "archived before the numbers were kept"}], day="2026-12-23")
        os.makedirs(os.path.join(root, "fintwit"))
        with open(os.path.join(root, "fintwit", "scan.json"), "w") as f:
            f.write("{half a file")
        got = last_picks(root, day="2026-12-24")
        self.assertEqual(sorted(got), ["MU", "NVDA"])
        self.assertEqual(got["NVDA"], {"price": 110.0, "date": date(2026, 12, 21), "model": 2})
        self.assertEqual(got["MU"]["date"], date(2026, 12, 17))   # exactly 7 days: last week's same scan
        self.assertEqual(last_picks(os.path.join(root, "nope")), {})

    def test_since_line(self):
        from datetime import date
        from social.scan_archive import since_line
        before = {"price": 100.0, "dev": -1.62, "base_roi": 28.9, "date": date(2026, 12, 4), "model": 2}
        now = {"price": 103.21, "dev": -1.2, "base_roi": 28.91}
        self.assertEqual(since_line(now, before, 2),
                         "🔁 Since Dec 4: price +3.2%, PEG deviation -1.6SD → -1.2SD, base ROI still 28.9%")
        self.assertEqual(since_line(now, before, 3), "🔁 Since Dec 4: price +3.2%")     # the formula changed
        self.assertNotIn("price", since_line(now, before, 2, split=True))
        self.assertIsNone(since_line(now, before, 3, split=True))
        self.assertIsNone(since_line(now, None, 2))
        self.assertEqual(since_line({"price": 99.99}, before, 2), "🔁 Since Dec 4: price +0.0%")  # never "-0.0%"

    def test_line_sits_above_the_reverse_dcf(self):
        from social.scan_archive import add_since_line
        self.assertEqual(add_since_line("🤖: Moat.\n\n📊 Reverse 5Y DCF: math 📊", "🔁 L"),
                         "🤖: Moat.\n\n🔁 L\n\n📊 Reverse 5Y DCF: math 📊")
        self.assertEqual(add_since_line("🤖: Moat.", "🔁 L"), "🤖: Moat.\n\n🔁 L")
        self.assertEqual(add_since_line("🤖: Moat.", None), "🤖: Moat.")

    def test_main_reads_its_rows_and_skips_the_price_across_a_split(self):
        import main as m
        from datetime import date
        df = pd.DataFrame([{'Ticker': 'NVDA*', 'PEG': 0.21, 'Dev_SD': -2.0, 'Base': '40.5%', '5YGrowth': '56.7%'},
                           {'Ticker': 'NEW', 'PEG': float('nan'), 'Dev_SD': None, 'Base': 'N/A', '5YGrowth': '9.0%'}])
        picks = m._pick_numbers(df, {'NVDA': 18.0})
        self.assertEqual(picks, {'NVDA': {"price": 18.0, "peg": 0.21, "dev": -2.0, "base_roi": 40.5, "growth": 56.7},
                                 'NEW': {"growth": 9.0}})
        before = {'NVDA': {"price": 180.0, "dev": -1.8, "base_roi": 40.5, "date": date(2026, 12, 14),
                           "model": m.MODEL_VERSION}}
        eng = MagicMock()
        for day, priced in (('2026-12-16', False), ('2024-06-10', True)):
            eng._get_splits.return_value = pd.Series({pd.Timestamp(day): 10.0})
            with patch.object(m, 'last_picks', return_value=before):
                lines = m._since_lines(picks, {'NVDA': eng})
            self.assertEqual(list(lines), ['NVDA'])
            self.assertEqual('price' in lines['NVDA'], priced)
        with patch.object(m, 'last_picks', side_effect=RuntimeError("disk")), patch('builtins.print'):
            self.assertEqual(m._since_lines(picks, {}), {})      # never costs the thread


class TestDropFromHigh(unittest.TestCase):
    """The drop from the all-time high in the main posts and the first chart."""

    ROWS = [{'Ticker': t, 'PEG': 0.91, 'Dev_SD': -2.31, 'Base': '36.6%'}
            for t in ('INTU', 'MCHP*', 'NVDA', 'GOOGL', 'WDAY', 'ALNY', 'ROST', 'ORLY')]

    @staticmethod
    def _prices(**closes):
        """What yf.download(group_by="ticker") returns: each symbol's highs are its closes + 10."""
        days = pd.date_range('2026-01-01', periods=3)
        return pd.concat({s: pd.DataFrame({'High': [c + 10 for c in v], 'Close': v}, index=days, dtype=float)
                          for s, v in closes.items()}, axis=1)

    @patch('engine.price_high.yf.download')
    def test_drops_from_high(self, download):
        from engine.lynch_pin_core import GLOBAL_SESSION
        from engine.price_high import drops_from_high
        download.return_value = self._prices(INTU=[90, 40, 60], QQQ=[90, 80, 75])
        drops = drops_from_high(['INTU', 'QQQ', 'INTU'], {'INTU': 50.0})
        self.assertAlmostEqual(drops['INTU'], -50)   # at the scan's own price
        self.assertAlmostEqual(drops['QQQ'], -25)    # at the last close
        self.assertEqual(download.call_count, 1)
        self.assertEqual(download.call_args.args[0], ['INTU', 'QQQ'])
        self.assertFalse(download.call_args.kwargs['auto_adjust'])  # a chart's high, dividends not added back
        self.assertIs(download.call_args.kwargs['session'], GLOBAL_SESSION)
        self.assertEqual(drops_from_high(['INTU'], {'INTU': 120.0}), {'INTU': 0.0})  # a new high today
        # Non-finite or non-positive scan prices fall back to last close instead of leaking NaN into drops
        self.assertAlmostEqual(drops_from_high(['INTU'], {'INTU': float('nan')})['INTU'], -40)
        self.assertAlmostEqual(drops_from_high(['INTU'], {'INTU': 0.0})['INTU'], -40)

    @patch('engine.price_high.yf.download')
    def test_missing_symbols_get_a_second_try_and_never_raise(self, download):
        from engine.price_high import drops_from_high
        nan = float('nan')
        download.side_effect = [self._prices(INTU=[90, 40, 50], NVDA=[nan] * 3), self._prices(NVDA=[90, 80, 80])]
        drops = drops_from_high(['INTU', 'NVDA'])
        self.assertEqual({s: round(d) for s, d in drops.items()}, {'INTU': -50, 'NVDA': -20})
        self.assertEqual(download.call_args.args[0], ['NVDA'])
        download.side_effect = RuntimeError("offline")
        with patch('builtins.print'):
            self.assertEqual(drops_from_high(['INTU']), {})

    def test_x_line(self):
        import main as m
        self.assertEqual(m._pick_line(0, self.ROWS[0], -66.02), "1️⃣ INTU: PEG 0.9 (-2.3SD, -66% from ATH)| 🎯ROI:36.6%\n")
        self.assertEqual(m._pick_line(1, self.ROWS[1], -0.3), "2️⃣ MCHP: PEG 0.9 (-2.3SD, at ATH)| 🎯ROI:36.6%\n")
        self.assertEqual(m._pick_line(10, self.ROWS[0]), "11. INTU: PEG 0.9 (-2.3SD)| 🎯ROI:36.6%\n")

    def test_threads_main_keeps_every_pick(self):
        import main as m
        df = pd.DataFrame(self.ROWS)
        drops = {r['Ticker'].strip('*'): -66.02 for r in self.ROWS if r['Ticker'] != 'ORLY'}
        title = "🚨 MARKET CLOSE: QQQ LynchPin Detector\n\n"
        text = m._threads_main(title, "Cheap.", df, drops)
        self.assertTrue(text.startswith(title + "🤖: Cheap.\n\nTop 8 GARP deals: PEG | from ATH | 🎯ROI\n\n"
                                                "1️⃣ INTU: 0.9 | -66% | 🎯36.6%\n2️⃣ MCHP: 0.9 | -66% | 🎯36.6%\n"))
        self.assertTrue(text.endswith("8️⃣ ORLY: 0.9 | n/a | 🎯36.6%"))
        for length in range(0, 700, 7):  # whatever the AI writes, only its own line gives way
            words = ("deep value " * 70)[:length].strip()
            text = m._threads_main(title, words, df, drops)
            self.assertLessEqual(len(text), m.THREADS_MAX)
            self.assertEqual(text.count("🎯36.6%"), 8)
            self.assertEqual("…" in text, f"🤖: {words}\n" not in text and bool(words))
        text = m._threads_main("x" * 230, "deep value " * 20, df, drops)  # no room left for a useful line
        self.assertNotIn("🤖", text)
        self.assertEqual(text.count("🎯36.6%"), 8)
        text = m._threads_main(title, "", df, {})  # no highs at all: no empty column
        self.assertIn("Top 8 GARP deals: PEG | 🎯ROI\n\n1️⃣ INTU: 0.9 | 🎯36.6%\n", text)
        self.assertNotIn("🤖", text)

    def test_chart_draws_both_bars_and_badges(self):
        import tempfile
        import matplotlib.pyplot as plt
        from graphics.visualizer import LynchPinVisualizer
        viz = LynchPinVisualizer(output_dir=tempfile.mkdtemp())
        rows = pd.DataFrame([dict(self.ROWS[0]), dict(self.ROWS[1], Base='-4.0%', Dev_SD=0.42), dict(self.ROWS[2])])

        def draw(drops, sell_off=None):
            with patch.object(viz, '_get_benchmark_data', return_value=("S&P 500 (5.0Y)", 12.2)), \
                    patch.object(plt, 'close'):
                self.assertGreater(
                    os.path.getsize(viz.plot_comparative_benchmark(rows, "spy", drops, sell_off=sell_off)), 10_000)
            fig = plt.gcf()
            ax = fig.axes[0]
            texts = [t.get_text() for t in ax.texts + fig.texts]
            filled = [b for b in ax.patches if b.get_facecolor()[3] > 0]  # the rest are the halos around them
            bars = [(round(b.get_y()), round(b.get_height())) for b in filled]
            self.assertEqual(len(ax.patches) - len(filled), 2 * len(filled))
            # Every bar is lit over its last 30%, brightest at its end: the top of an ROI bar, the bottom of a drop
            self.assertEqual(len(ax.images), len(filled))
            for bar, light in zip(filled, ax.images):
                (y0, y1), alpha = light.get_extent()[2:], light.get_array()[:, 0, 3]
                up = bar.get_y() >= 0
                self.assertAlmostEqual(y1 if up else y0, bar.get_y() + (bar.get_height() if up else 0), places=6)
                self.assertAlmostEqual(y1 - y0, 0.3 * bar.get_height(), places=6)
                self.assertEqual(int(alpha.argmax()), len(alpha) - 1 if up else 0)
                self.assertIsNotNone(light.get_clip_path())
            ylim = ax.get_ylim()
            badge_ys = [t.get_position()[1] for t in ax.texts if t.get_text().endswith(('SD', '0.91'))]
            plt.close(fig)
            return texts, bars, ylim, badge_ys

        texts, bars, _, _ = draw({'SPY': -6.4, 'INTU': -66.02, 'MCHP': -39.0})  # NVDA: no high known
        for t in ('12.2%', '-6%', '36.6%', '-66%', '-4.0%', '-39%', 'PEG 0.91', '-2.3 SD', '+0.4 SD',
                  'PROJECTED 5Y ROI vs DROP FROM ALL-TIME HIGH'):
            self.assertIn(t, texts)
        self.assertNotIn('CORRECTION MODE', texts)
        self.assertEqual(texts.count('-2.3 SD'), 1)
        self.assertEqual(bars, [(0, 12), (-6, 6), (0, 37), (-66, 66), (-39, 39), (0, 37)])  # MCHP: no ROI bar below 0
        # Correction mode adds the badge to the title row and the ranking note to the footer
        texts, _, _, _ = draw({'SPY': -14.0, 'INTU': -66.02, 'MCHP': -39.0}, sell_off=-14.0)
        self.assertIn('CORRECTION MODE', texts)
        self.assertIn('Correction mode: ranked 50/50 by PEG SD and drop from ATH', texts)
        # Near-ATH short bars: outside SD badges stay comfortably inside the plot's y limits (no clipping)
        _, _, (y_bot, y_top), badge_ys = draw({'SPY': -1.0, 'INTU': -2.0, 'MCHP': -1.5, 'NVDA': -1.0})
        for y in badge_ys:
            self.assertGreater(y, y_bot)
            self.assertLess(y, y_top)
        texts, bars, _, _ = draw({})  # Yahoo sent no highs: the ROI bars alone, under the old title
        self.assertIn('5Y INDEX RETURN vs PROJECTED 5Y BASE CASE ROI', texts)
        self.assertEqual(bars, [(0, 12), (0, 37), (0, 37)])


class TestSellOffRanking(unittest.TestCase):
    """The scan's index 10%+ below its high: picks are ranked half by PEG deviation, half by drop from the high."""

    DF = pd.DataFrame({'Ticker': ['XEL', 'INTU', 'ADBE*', 'NVDA', 'COST'], 'Dev_SD': [-2.2, -2.3, -1.8, -2.0, 1.0],
                       'PEG': 1.0, 'Base': '20.0%'})
    DROPS = {'XEL': -4.0, 'INTU': -64.0, 'ADBE': -70.0, 'NVDA': -38.0, 'COST': -15.0}

    def _order(self, drops, df=None, universe=None):
        import main as m
        return list(m._rank_picks(self.DF if df is None else df, drops, universe=universe)['Ticker'])

    def test_ranks(self):
        self.assertEqual(self._order({}), ['INTU', 'XEL', 'NVDA', 'ADBE*', 'COST'])           # deviation alone
        # ranks (deviation, drop): INTU 1+2, ADBE 4+1, NVDA 3+3, XEL 2+5, COST 5+4
        self.assertEqual(self._order(self.DROPS), ['INTU', 'ADBE*', 'NVDA', 'XEL', 'COST'])
        self.assertEqual(self._order(dict(self.DROPS, ADBE=-99.9)), self._order(self.DROPS))  # ranks, not sizes
        import main as m
        self.assertEqual(list(m._rank_picks(self.DF, self.DROPS).columns), list(self.DF.columns))
        some = {k: v for k, v in self.DROPS.items() if k != 'INTU'}                           # INTU: 1/5 and a half
        self.assertEqual(self._order(some)[:2], ['INTU', 'ADBE*'])

    def test_reranking_top_slice_preserves_full_universe_order(self):
        """Re-ranking top N after FMP enrichment must anchor ranks to the full universe (not just the N picks)."""
        import main as m
        # Construct a 10-stock universe (non-contiguous index, like after --excl-bad) where A beats B in the
        # full universe, but subset-only ranking on the top 3 would flip them!
        # Full-universe dev ranks:  A=4/10, B=1/10, C=2/10, ...
        # Full-universe drop ranks: A=1/10, B=5/10, C=6/10, ...
        # Full-universe scores:     A=0.25, B=0.30, C=0.40  -> top 3: A, B, C
        # Subset-only on [A, B, C]: A dev=3/3 drop=1/3 -> 0.67; B dev=1/3 drop=2/3 -> 0.50 (WRONG FLIP!)
        syms = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J']
        full = pd.DataFrame({
            'Ticker': syms,
            'Dev_SD': [-1.5, -2.5, -2.0, -1.8, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5],
            'PEG': 1.0, 'Base': '20.0%',
        }, index=[10, 20, 30, 40, 50, 60, 70, 80, 90, 100])
        drops = {'A': -70.0, 'B': -30.0, 'C': -25.0, 'D': -5.0, 'E': -8.0,
                 'F': -60.0, 'G': -50.0, 'H': -40.0, 'I': -20.0, 'J': -10.0}
        ranked = m._rank_picks(full, drops)
        top3 = ranked.head(3).reset_index(drop=True)
        self.assertEqual(list(top3['Ticker']), ['A', 'B', 'C'])
        # Confirm subset-only ranking WOULD have scrambled them, while universe-anchored keeps exact order
        self.assertEqual(list(m._rank_picks(top3, drops)['Ticker']), ['B', 'A', 'C'])
        self.assertEqual(list(m._rank_picks(top3, drops, universe=ranked)['Ticker']), ['A', 'B', 'C'])
        # When FMP enrichment worsens A's Dev_SD (and adds a * flag), A moves down against the full universe
        enriched = top3.copy()
        enriched.loc[0, 'Ticker'] = 'A*'
        enriched.loc[0, 'Dev_SD'] = 0.8
        self.assertEqual(list(m._rank_picks(enriched, drops, universe=ranked)['Ticker']), ['B', 'C', 'A*'])

    def _sell_off(self, index, drops, df=None):
        import main as m
        with patch.object(m, 'index_drop', return_value=index) as i, patch('builtins.print') as p, \
                patch.object(m, 'drops_from_high', return_value=drops) as d:
            out = m._sell_off_drops(self.DF if df is None else df, 'QQQ', {'INTU': 1.0})
        if df is None or not df.empty:
            i.assert_called_once_with('QQQ')
        else:
            i.assert_not_called()
        return out, d, " ".join(str(c.args[0]) for c in p.call_args_list)

    def test_switch(self):
        out, d, _ = self._sell_off(-15.0, self.DROPS, df=self.DF.iloc[0:0])
        self.assertEqual(out, (None, {}))
        d.assert_not_called()
        for index in (-6.1, -9.99, 0.0, None):  # None: Yahoo did not answer
            out, d, _ = self._sell_off(index, self.DROPS)
            self.assertEqual(out, (None, {}))
            d.assert_not_called()
        for index in (-10.0, -19.0):
            drops = dict(self.DROPS, QQQ=index - 0.4)  # from the intraday high, as in the chart
            out, d, log = self._sell_off(index, drops)
            self.assertEqual(out, (index - 0.4, drops))
            self.assertEqual(d.call_args.args[0], ['XEL', 'INTU', 'ADBE', 'NVDA', 'COST', 'QQQ'])
            self.assertIn("correction mode", log)
        self.assertEqual(self._sell_off(-12.0, self.DROPS)[0], (-12.0, self.DROPS))  # no high for the index itself
        out, _, log = self._sell_off(-19.0, {'XEL': -4.0, 'INTU': -64.0, 'ADBE': -70.0, 'QQQ': -19.4})
        self.assertEqual(out, (None, {}))
        self.assertIn("only 3 of 5", log)

    def test_each_scan_uses_its_own_index(self):
        import argparse
        import main as m
        for src, weekly, idx in (("database/nasdaq_100.txt", False, "QQQ"), ("database/smh.txt", False, "SMH"),
                                 ("database/igv.txt", False, "IGV"), ("database/schd.txt", False, "SCHD"),
                                 ("database/mag7.txt", False, "MAGS"), ("database/fintwit_100.txt", True, "SPY")):
            self.assertEqual(m._resolve_idx_name(argparse.Namespace(src=src, weekly=weekly, portfolio=None)), idx)

    @patch('engine.price_high.yf.download')
    def test_index_drop_uses_closes(self, download):
        from engine.lynch_pin_core import GLOBAL_SESSION
        from engine.price_high import index_drop
        days = pd.date_range('2026-01-01', periods=3)
        frame = pd.DataFrame({('High', 'SMH'): [500.0, 90, 90], ('Close', 'SMH'): [100.0, 80, 88]}, index=days)
        download.return_value = frame
        self.assertAlmostEqual(index_drop('SMH'), -12)
        self.assertEqual(download.call_args.args[0], "SMH")
        self.assertTrue(download.call_args.kwargs['auto_adjust'])
        self.assertIs(download.call_args.kwargs['session'], GLOBAL_SESSION)
        download.side_effect = [RuntimeError("busy"), frame]
        with patch('builtins.print'):
            self.assertAlmostEqual(index_drop('SMH'), -12)
            download.side_effect = RuntimeError("offline")
            self.assertIsNone(index_drop('SMH'))

    def _scan(self, index, extra_argv=(), fmp_key=None, enrich_override=None):
        """A dry run over five stocks; returns X post, Threads post, chart drops, and chart sell_off kwarg."""
        import sys, tempfile
        import main as m
        src = os.path.join(tempfile.mkdtemp(), "nasdaq_100.txt")
        with open(src, "w") as f:
            f.write("\n".join(self.DROPS))
        rows = {t.strip('*'): dict(TestMainRefusesPartialScans.ROW, Ticker=t.strip('*'), Dev_SD=d)
                for t, d in zip(self.DF['Ticker'], self.DF['Dev_SD'])}

        class FakeEngine:
            def __init__(self, sym):
                self.sym, self.info, self.ticker = sym, {"currentPrice": 10.0}, MagicMock()

            def get_ticker_stats(self, enrich=False):
                r = dict(rows[self.sym])
                if enrich and enrich_override and self.sym in enrich_override:
                    r.update(enrich_override[self.sym])
                return r

        env = {"FMP_API_KEY": fmp_key} if fmp_key else {}
        with patch.dict(os.environ, env, clear=False), \
                patch.object(sys, 'argv', ['main.py', '--src', src, '--post', '--post_threads', '--dry-run', *extra_argv]), \
                patch.object(m, 'LynchPinEngine', FakeEngine), patch.object(m, 'index_drop', return_value=index), \
                patch.object(m, 'drops_from_high', side_effect=lambda s, p=None: {
                    k: dict(self.DROPS, QQQ=-12.0)[k] for k in s}), \
                patch.object(m, 'grade_ticker', return_value=None), patch.object(m, 'grade_bs_ticker', return_value=None), \
                patch.object(m, 'analyze_technicals', return_value=None), patch.object(m, 'backtest_edge', return_value=None), \
                patch.object(m, 'LynchPinVisualizer') as viz, patch.object(m, 'LynchPinResearcher') as r, \
                patch.object(m, 'XPublisher') as x, patch.object(m, 'ThreadsPublisher') as t, patch('builtins.print'):
            if not fmp_key:
                os.environ.pop("FMP_API_KEY", None)
            r.return_value.get_batch_narrative.return_value = "SENTIMENT: calm"
            self.assertEqual(m.main(), 0)
        call = viz.return_value.plot_comparative_benchmark.call_args
        return (x.preview.call_args.args[0], t.preview.call_args.args[0], call.args[2], call.kwargs.get('sell_off'))

    def test_posts_say_when_it_is_on(self):
        import re

        def order(text):
            return re.findall(r"(?:XEL|INTU|ADBE|NVDA|COST)(?=:)", text)
        x, threads, drops, sell_off = self._scan(-12.4)
        self.assertIn("📉 Correction mode: QQQ is 12% below its high", x)
        self.assertIn("📉 Correction mode (QQQ -12%): ranked half by PEG SD, half by drop\n\nTop 5", threads)
        self.assertEqual(order(x), ['INTU', 'ADBE', 'NVDA', 'XEL', 'COST'])
        self.assertEqual(order(threads), order(x))
        self.assertEqual(drops, dict(self.DROPS, QQQ=-12.0))
        self.assertEqual(sell_off, -12.0)
        # End-to-end --top 3 with FMP enrichment: unchanged Dev_SD keeps full-universe order (ADBE stays #2 over NVDA)
        x, _, _, sell_off = self._scan(-12.4, extra_argv=('--top', '3'), fmp_key='test-key')
        self.assertEqual(order(x), ['INTU', 'ADBE', 'NVDA'])
        self.assertEqual(sell_off, -12.0)
        # Normal mode: no correction banner, and the chart has the ROI bars alone (no drops)
        x, threads, drops, sell_off = self._scan(-6.1)
        self.assertNotIn("📉", x + threads)
        self.assertEqual(order(x), ['INTU', 'XEL', 'NVDA', 'ADBE', 'COST'])
        self.assertEqual(order(threads), order(x))
        self.assertEqual((drops, sell_off), ({}, None))


class TestMainRefusesPartialScans(unittest.TestCase):
    """A scan Yahoo throttled is not posted (exit 2), unless --force-post; --dry-run never posts."""

    ROW = {'PE': 20.0, 'FwdPE': 18.0, '2YFwd': 16.0, '5YGrowth': '15.0%', 'PEG': 1.2, 'Mean': 1.5,
           'Dev_SD': -0.5, 'Bull': '20%', 'Base': '15%', 'Bear': '8%'}

    def _main(self, argv, throttled):
        import sys, tempfile
        import main as m
        from engine import scan_health as sh
        src = os.path.join(tempfile.mkdtemp(), "list.txt")
        tickers = [f"T{i}" for i in range(10)]
        with open(src, "w") as f:
            f.write("\n".join(tickers))

        class FakeEngine:
            def __init__(self, sym):
                self.sym, self.info, self.ticker = sym, {"currentPrice": 10.0}, MagicMock()

            def get_ticker_stats(self, enrich=False):
                if self.sym in throttled:
                    sh.note_rate_limit()
                    return None
                return dict(TestMainRefusesPartialScans.ROW, Ticker=self.sym)

        x = MagicMock()
        with patch.object(sys, 'argv', ['main.py', '--src', src] + argv), \
                patch.object(m, 'LynchPinEngine', FakeEngine), \
                patch.object(m, 'drops_from_high', return_value={}), \
                patch.object(m, 'index_drop', return_value=-6.1), \
                patch.object(m, 'XPublisher', x), patch.object(m, 'ThreadsPublisher'), \
                patch.object(m, 'LynchPinResearcher') as r, \
                patch.object(sh, 'BACKOFFS', ()), patch('builtins.print') as p:
            r.return_value.get_batch_narrative.return_value = "SENTIMENT: calm"
            code = m.main()
        return code, x, "\n".join(str(c.args[0]) for c in p.call_args_list if c.args)

    def test_throttled_scan_is_not_posted(self):
        code, x, out = self._main(['--post'], throttled={"T1", "T2"})
        self.assertEqual(code, 2)
        x.assert_not_called()
        self.assertIn("8/10 tickers analysed", out)
        self.assertIn("2 lost to Yahoo throttling", out)
        self.assertIn("Not posting", out)

    def test_no_data_at_all_exits_1(self):
        code, x, out = self._main(['--post'], throttled={f"T{i}" for i in range(10)})
        self.assertEqual(code, 1)
        x.assert_not_called()


class TestCashtags(unittest.TestCase):

    def test_strip_and_limit_cashtags(self):
        from social.x_publisher import strip_cashtags, limit_cashtags
        self.assertEqual(strip_cashtags("$BL target $38.10, up $5 vs $ON"), "BL target $38.10, up $5 vs ON")
        self.assertEqual(limit_cashtags("$NVDA beats $AMD and $NVDA at $100"), "$NVDA beats AMD and NVDA at $100")

    def test_ai_ticker_narrative_headers(self):
        from social.scan_archive import ai_ticker_narrative
        bulk = "$NVDA:\n🤖: gpus.\n\n$SKHY:\n$SKHY:\n🤖: memory.\n\n$NXPI:\n🤖: auto."
        self.assertEqual(ai_ticker_narrative(bulk, "SKHY"), "🤖: memory.")
        self.assertEqual(ai_ticker_narrative(bulk, "NVDA"), "🤖: gpus.")
        self.assertEqual(ai_ticker_narrative(bulk, "NXPI"), "🤖: auto.")
        self.assertIsNone(ai_ticker_narrative(bulk, "ON"))
        self.assertEqual(ai_ticker_narrative("$ON: 🤖: power chips.", "ON"), "🤖: power chips.")

# ─── engine/growth_estimator.py ───

class TestGrowthEstimator(unittest.TestCase):

    @staticmethod
    def _statements(revs, nis, shares, share_dates=None):
        dates = pd.to_datetime(['2022-01-01', '2023-01-01', '2024-01-01'])
        inc = pd.DataFrame({'Total Revenue': pd.Series(revs, index=dates),
                            'Net Income': pd.Series(nis, index=dates)}).T
        inc.columns = dates
        s_dates = pd.to_datetime(share_dates or ['2022-01-01', '2023-01-01', '2024-01-01'])
        bs = pd.DataFrame({'Ordinary Shares Number': pd.Series(shares, index=s_dates)}).T
        bs.columns = s_dates
        t = MagicMock()
        t.income_stmt, t.balance_sheet = inc, bs
        return t

    def test_yahoo_5y_growth(self):
        from engine.growth_estimator import _yahoo_5y_growth
        self.assertAlmostEqual(_yahoo_5y_growth({'pegRatio': 1.5, 'forwardPE': 30.0}, 30.0), 20.0)
        self.assertIsNone(_yahoo_5y_growth({'pegRatio': 0, 'forwardPE': 30.0}, 30.0))
        self.assertIsNone(_yahoo_5y_growth({'pegRatio': None, 'forwardPE': 30.0}, 30.0))
        self.assertIsNone(_yahoo_5y_growth({'pegRatio': 0.1, 'forwardPE': 30.0}, 30.0))  # 300 > 150 cap

    def test_fundamental_cap(self):
        from engine.growth_estimator import _fundamental_cap
        cap = _fundamental_cap(self._statements([100, 120, 144], [10, 13, 17], [1000, 1000],
                                                ['2022-01-01', '2024-01-01']))
        self.assertIsNotNone(cap)
        self.assertGreater(cap, 15)  # ~20% rev CAGR + margin expansion
        cap_bb = _fundamental_cap(self._statements([100, 110, 121], [10, 11, 12.1], [1000, 950, 902]))
        self.assertIsNotNone(cap_bb)
        self.assertGreater(cap_bb, 12)  # ~10% rev + ~5% buyback
        empty = MagicMock(income_stmt=pd.DataFrame(), balance_sheet=pd.DataFrame())
        self.assertIsNone(_fundamental_cap(empty))

    @patch('engine.growth_estimator._SESSION')
    def test_fmp_growth_and_rate_limits(self, mock_session):
        import engine.growth_estimator as ge
        original_key = ge.FMP_KEY
        try:
            # No API key
            ge.FMP_KEY = None
            self.assertIsNone(ge._fmp_5y_growth('AAPL'))
            ge.FMP_KEY = 'test_key'
            # Success: 5Y CAGR from 8.0 -> 20.0 ≈ 20.1%
            ok = MagicMock(status_code=200)
            ok.json.return_value = [
                {'date': '2030-01-01', 'epsAvg': 20.0, 'numAnalystsEps': 10},
                {'date': '2029-01-01', 'epsAvg': 17.0, 'numAnalystsEps': 12},
                {'date': '2028-01-01', 'epsAvg': 14.0, 'numAnalystsEps': 15},
                {'date': '2027-01-01', 'epsAvg': 11.5, 'numAnalystsEps': 20},
                {'date': '2026-01-01', 'epsAvg': 9.5, 'numAnalystsEps': 22},
                {'date': '2025-01-01', 'epsAvg': 8.0, 'numAnalystsEps': 25},
            ]
            mock_session.get.return_value = ok
            self.assertAlmostEqual(ge._fmp_5y_growth('TEST'), 20.1, places=0)
            # Single request returns both 5Y and outyear rates
            mock_session.get.reset_mock()
            ok.json.return_value = [{'date': f'{y}-12-31', 'epsAvg': e} for y, e in
                                    [(2025, 22.92), (2026, 31.12), (2027, 34.01), (2028, 39.36), (2029, 49.27), (2030, 54.84)]]
            with patch('engine.growth_estimator.time.strftime', return_value='2026-10-08'):
                five, out = ge._fmp_growth('META')
            self.assertAlmostEqual(five, 19.1, places=1)
            self.assertAlmostEqual(out, 17.3, places=1)
            self.assertEqual(mock_session.get.call_count, 1)
            # Rate limited once then succeeds, and double 429 gives up
            r429 = MagicMock(status_code=429)
            r_ok = MagicMock(status_code=200)
            r_ok.json.return_value = [{'date': '2030-01-01', 'epsAvg': 15.0, 'numAnalystsEps': 10},
                                      {'date': '2025-01-01', 'epsAvg': 10.0, 'numAnalystsEps': 20}]
            mock_session.get.side_effect = [r429, r_ok]
            with patch('engine.growth_estimator.time.sleep'):
                self.assertAlmostEqual(ge._fmp_5y_growth('TEST'), 8.4, places=0)
            mock_session.get.side_effect = None
            mock_session.get.return_value = r429
            with patch('engine.growth_estimator.time.sleep'):
                self.assertIsNone(ge._fmp_5y_growth('TEST'))
        finally:
            ge.FMP_KEY = original_key

    def test_estimate_growth_and_fallbacks(self):
        from engine.growth_estimator import estimate_growth
        empty = MagicMock(income_stmt=pd.DataFrame(), balance_sheet=pd.DataFrame(), earnings_estimate=None)
        g, sources = estimate_growth('TEST', {'pegRatio': 2.0, 'forwardPE': 30.0}, empty, 30.0, enrich=False)
        self.assertAlmostEqual(g, 15.0)
        self.assertEqual(sources, ['yahoo_peg'])
        g, sources = estimate_growth('TEST', {'pegRatio': None, 'forwardPE': 30.0, 'earningsGrowth': 0.20},
                                     empty, 30.0, enrich=False)
        self.assertAlmostEqual(g, 20.0)
        self.assertEqual(sources, ['fallback_eg'])
        g, sources = estimate_growth('TEST', {'pegRatio': None, 'forwardPE': None}, empty, None, enrich=False)
        self.assertEqual((g, sources), (0, []))

    def test_estimate_growth_fundamental_cap_haircut(self):
        from engine.growth_estimator import estimate_growth
        # Yahoo says 30%, cap ~5% -> haircut between 5 and 30
        low_cap = self._statements([100, 105, 110], [10, 10.5, 11], [1000, 1000], ['2022-01-01', '2024-01-01'])
        g, _ = estimate_growth('TEST', {'pegRatio': 1.0, 'forwardPE': 30.0}, low_cap, 30.0, enrich=False)
        self.assertTrue(5.0 < g < 30.0)
        # Yahoo says 15%, cap ~20% -> 15 < 20*1.5 -> no haircut
        high_cap = self._statements([100, 120, 144], [10, 12, 14.4], [1000, 1000], ['2022-01-01', '2024-01-01'])
        g2, _ = estimate_growth('TEST', {'pegRatio': 2.0, 'forwardPE': 30.0}, high_cap, 30.0, enrich=False)
        self.assertAlmostEqual(g2, 15.0)

    @staticmethod
    def _ee(g0, g1):
        return pd.DataFrame({'avg': [1.0, 1.0], 'growth': [g0, g1]}, index=['0y', '+1y'])

    def test_cap_at_next_year(self):
        from engine.growth_estimator import _cap_at_next_year
        t = MagicMock()
        t.earnings_estimate = self._ee(1.223, 0.257)   # MCHP: +122% this year (rebound), +26% next
        self.assertEqual(_cap_at_next_year(69.8, t), (25.7, True))
        t.earnings_estimate = self._ee(0.372, 0.266)   # HUBS: 20%+ growth above next year's rate
        self.assertEqual(_cap_at_next_year(40.1, t), (26.6, True))
        t.earnings_estimate = self._ee(0.209, 0.126)   # ADSK: mature (<20%), no rebound → untouched
        self.assertEqual(_cap_at_next_year(18.0, t), (18.0, False))
        t.earnings_estimate = self._ee(0.952, 0.709)   # NVDA: next year runs faster → untouched
        self.assertEqual(_cap_at_next_year(46.4, t), (46.4, False))
        t.earnings_estimate = self._ee(0.5, 0.02)      # next year flat: too thin to cap with
        self.assertEqual(_cap_at_next_year(40.0, t), (40.0, False))
        t.earnings_estimate = self._ee(0.5, float('nan'))
        self.assertEqual(_cap_at_next_year(40.0, t), (40.0, False))
        t.earnings_estimate = None                     # no estimates (or a MagicMock): untouched
        self.assertEqual(_cap_at_next_year(40.0, t), (40.0, False))
        self.assertEqual(_cap_at_next_year(40.0, MagicMock()), (40.0, False))

    def test_cap_at_next_year_uses_the_trend_when_next_year_is_a_dip(self):
        from engine.growth_estimator import _cap_at_next_year
        t = MagicMock()
        t.earnings_estimate = self._ee(0.322, 0.098)   # META: tax-charge rebound this year, AI depreciation next
        t.revenue_estimate = self._ee(0.265, 0.206)
        r = lambda res: (round(res[0], 1), res[1])
        self.assertEqual(r(_cap_at_next_year(21.3, t)), (20.6, True))         # Yahoo only: revenue growth
        self.assertEqual(r(_cap_at_next_year(20.2, t, 17.3)), (17.3, True))   # FMP: growth after next year
        self.assertEqual(r(_cap_at_next_year(20.2, t, 30.0)), (20.2, True))   # never above the uncapped rate
        self.assertEqual(r(_cap_at_next_year(20.2, t, 5.0)), (9.8, True))     # never below next year's EPS growth
        t.revenue_estimate = self._ee(0.357, 0.162)    # MCHP: EPS outgrows revenue (rebound) → next year's EPS
        t.earnings_estimate = self._ee(1.223, 0.257)
        self.assertEqual(r(_cap_at_next_year(69.8, t)), (25.7, True))
        t.revenue_estimate = None
        self.assertEqual(r(_cap_at_next_year(69.8, t)), (25.7, True))

    def test_fmp_outyear_growth(self):
        from engine.growth_estimator import _fmp_outyear_growth
        est = [('2025-12-31', 22.92), ('2026-12-31', 31.12), ('2027-12-31', 34.01), ('2028-12-31', 39.36),
               ('2029-12-31', 49.27), ('2030-12-31', 54.84)]          # META, FMP Oct 2026
        self.assertAlmostEqual(_fmp_outyear_growth(est, today='2026-10-08'), 17.3, places=1)  # 2027 → 2030
        self.assertAlmostEqual(_fmp_outyear_growth(est, today='2027-03-01'), 18.0, places=1)  # 2028 → 2030
        self.assertIsNone(_fmp_outyear_growth(est, today='2028-03-01'))   # 2029 → 2030: under 2 years
        mchp = [('2026-03-31', 1.64), ('2027-03-31', 3.65), ('2028-03-31', 4.58), ('2030-03-31', 6.0)]
        self.assertAlmostEqual(_fmp_outyear_growth(mchp, today='2026-10-08'), 14.5, places=1)  # FY2028 → FY2030

    def test_estimate_growth_caps_at_next_year_on_both_paths(self):
        from engine.growth_estimator import estimate_growth
        ticker = MagicMock(income_stmt=pd.DataFrame(), balance_sheet=pd.DataFrame())
        ticker.earnings_estimate = self._ee(1.223, 0.257)
        g, sources = estimate_growth('MCHP', {'pegRatio': 0.24, 'forwardPE': 16.8}, ticker, 16.8, enrich=False)
        self.assertAlmostEqual(g, 25.7)
        self.assertEqual(sources, ['yahoo_peg', 'fy1_cap'])
        ticker.earnings_estimate = self._ee(0.887, 0.206)
        g, sources = estimate_growth('WK', {'pegRatio': None, 'forwardPE': 17.7}, ticker, 17.7, enrich=False)
        self.assertAlmostEqual(g, 20.6)
        self.assertEqual(sources, ['fallback_2y', 'fy1_cap'])


    def test_stand_in_growth_is_held_to_what_can_last(self):
        from engine.growth_estimator import estimate_growth, is_stand_in
        t = MagicMock(income_stmt=pd.DataFrame(), balance_sheet=pd.DataFrame())
        t.earnings_estimate = self._ee(0.662, 0.280)    # TXN, Dec 2026: Yahoo's PEG of 50.64 implies 0.5%/yr
        t.revenue_estimate = self._ee(0.268, 0.177)
        info = {'pegRatio': 50.64, 'forwardPE': 25.4}
        g, sources = estimate_growth('TXN', info, t, 25.4, enrich=False)
        self.assertAlmostEqual(g, 17.7)                 # next year's revenue growth, not the 28% EPS rebound
        self.assertEqual(sources, ['fallback_2y', 'fy1_cap'])
        self.assertTrue(is_stand_in(sources))
        self.assertFalse(is_stand_in(['yahoo_peg', 'fy1_cap']) or is_stand_in(None))
        t.revenue_estimate = self._ee(0.10, -0.02)      # flat sales hold it to 10%, no lower
        self.assertAlmostEqual(estimate_growth('X', info, t, 25.4, enrich=False)[0], 10.0)
        t.earnings_estimate = self._ee(0.60, 0.043)     # DLB-like: a lower next-year cap still wins
        self.assertAlmostEqual(estimate_growth('X', info, t, 25.4, enrich=False)[0], 4.3)
        t.earnings_estimate = self._ee(0.06, 0.08)      # ABT-like: a steady rate is no rebound, taken as it is
        self.assertAlmostEqual(estimate_growth('X', info, t, 25.4, enrich=False)[0], 7.0, places=1)

    def test_stand_in_rebound_without_revenue_estimate_and_fallback_floor(self):
        from engine.growth_estimator import MAX_STAND_IN_GROWTH, estimate_growth
        # Missing revenue_estimate: falls back to quote revenueGrowth (8% -> held to STEADY_GROWTH 10%, not 80%)
        t = MagicMock(income_stmt=pd.DataFrame(), balance_sheet=pd.DataFrame(),
                      earnings_estimate=None, revenue_estimate=None)
        g, src = estimate_growth('RBD', {'pegRatio': None, 'earningsGrowth': 0.80, 'revenueGrowth': 0.08},
                                 t, 20.0, enrich=False)
        self.assertAlmostEqual(g, 10.0)
        self.assertEqual(src, ['fallback_eg'])
        # Missing both revenue_estimate and revenueGrowth: capped at MAX_STAND_IN_GROWTH (25%)
        g2, _ = estimate_growth('RBD', {'pegRatio': None, 'earningsGrowth': 0.90}, t, 20.0, enrich=False)
        self.assertAlmostEqual(g2, MAX_STAND_IN_GROWTH)
        # Fallback blended below 3% by the fundamental cap is kept (HD, 22 Dec 2026: 2.5%), so the stock stays valued
        slow = self._statements([100, 101, 102], [10, 10.1, 10.2], [1000, 1000, 1000])
        slow.earnings_estimate = slow.revenue_estimate = None
        g3, _ = estimate_growth('SLOW', {'pegRatio': None, 'earningsGrowth': 0.035}, slow, 20.0, enrich=False)
        self.assertTrue(1.8 < g3 < 3, g3)

    def test_fundamental_cap_sec_shares_fallback_and_cyclical_shares(self):
        from engine.cyclical_roi import _estimate_anchors
        from engine.growth_estimator import _fundamental_cap
        from engine.statements import annual_shares
        # Yahoo balance_sheet has no Ordinary Shares Number; SEC has diluted shares across a 10:1 split + 1.323 spin-off
        t = self._statements([100, 110, 121], [10, 11, 12.1], [1000, 1000, 1000])
        t.balance_sheet = pd.DataFrame()
        t._lynch_sec_gaap = {
            "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [
                {"form": "10-K", "start": "2022-01-01", "end": "2022-12-31", "filed": "2023-02-15", "val": 100.0},
                {"form": "10-K", "start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-15", "val": 950.0},
                {"form": "10-K", "start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-15", "val": 902.5},
            ]}}
        }
        t._lynch_splits = pd.Series([10.0, 1.323], index=pd.DatetimeIndex(['2023-06-10', '2024-09-01']))
        s = annual_shares(t, years=4)
        self.assertAlmostEqual(s.iloc[0], 1000.0)  # 100 * 10 (spin-off 1.323 ignored)
        self.assertAlmostEqual(s.iloc[-1], 902.5)
        cap_sec = _fundamental_cap(t)
        self.assertIsNotNone(cap_sec)
        self.assertGreater(cap_sec, 14.0)  # ~10% rev CAGR + ~5% SEC buyback rate
        # Cyclical anchor also recovers shares_hist (~ -5%/yr) when Yahoo income_stmt lacks Diluted Average Shares
        t.quarterly_income_stmt = pd.DataFrame()
        t.revenue_estimate = None
        eng = MagicMock(info={"currency": "USD", "financialCurrency": "USD", "sharesOutstanding": 900.0,
                              "profitMargins": 0.1}, ticker=t, _splits_cache=t._lynch_splits)
        anc = _estimate_anchors(eng, {"base_eps": 0.012, "price": 1.0})
        self.assertAlmostEqual(anc["shares_hist"], -5.0, places=0)
        # Fallback to instant CommonStockSharesOutstanding when diluted shares tag is absent
        t2 = MagicMock(_lynch_sec_gaap={"CommonStockSharesOutstanding": {"units": {"shares": [
            {"form": "10-K", "end": "2023-12-31", "filed": "2024-02-15", "val": 500.0},
            {"form": "10-K", "end": "2024-12-31", "filed": "2025-02-15", "val": 475.0},
        ]}}}, _lynch_splits=None)
        s2 = annual_shares(t2, years=4)
        self.assertEqual(list(s2.values), [500.0, 475.0])

    def test_fundamental_cap_under_yahoos_new_revenue_name(self):
        from engine.growth_estimator import _fundamental_cap
        t = self._statements([100, 120, 144], [10, 13, 17], [1000, 1000], ['2022-01-01', '2024-01-01'])
        before = _fundamental_cap(t)
        t.income_stmt = t.income_stmt.rename(index={'Total Revenue': 'Operating Revenue'})
        self.assertAlmostEqual(_fundamental_cap(t), before)


# ─── engine/lynch_pin_core.py ───

class TestLynchPinCore(unittest.TestCase):

    def test_growth_decay(self):
        from engine.lynch_pin_core import _growth_decay
        for g, expected in ((10, 1.0), (19.9, 1.0), (20, 0.95), (29, 0.95),
                            (30, 0.90), (49, 0.90), (50, 0.85), (75, 0.85)):
            self.assertEqual(_growth_decay(g), expected, g)

    def test_terminal_peg_regimes_and_continuity(self):
        from engine.lynch_pin_core import _terminal_peg, _growth_decay, _MATURE_TERMINAL_PE_CAP
        # Mature: uses lower mean, 2.5 PEG cap for low growth, and 28x terminal PE cap for 11.2%–20% growth
        self.assertAlmostEqual(_terminal_peg(15, 1.3), 1.3)
        self.assertAlmostEqual(_terminal_peg(12.9, 1.73), 1.73)
        self.assertAlmostEqual(_terminal_peg(17.0, 1.54), 1.54)
        self.assertAlmostEqual(_terminal_peg(10, 3.0), 2.5)
        self.assertAlmostEqual(_terminal_peg(9.7, 3.49), 2.5)
        self.assertAlmostEqual(_terminal_peg(6.1, 4.38), 2.5)
        peg_16 = _terminal_peg(16.0, 2.9)
        self.assertAlmostEqual(peg_16, _MATURE_TERMINAL_PE_CAP / 16.0)
        self.assertAlmostEqual(peg_16 * 16.0, 28.0)
        self.assertAlmostEqual(_terminal_peg(18.0, 2.96), 28.0 / 18.0)
        # Continuous across the 20% boundary
        below = _terminal_peg(19.99, 5.0) * 19.99 ** _growth_decay(19.99)
        above = _terminal_peg(20.0, 5.0) * 20.0 ** _growth_decay(20.0)
        self.assertAlmostEqual(below, 28.0, places=1)
        self.assertLess(abs(above - below), 1.0)
        # High growth: declining cap, 0.8 floor, or lower historical mean
        self.assertAlmostEqual(_terminal_peg(60, 2.0), 1.0)
        self.assertAlmostEqual(_terminal_peg(90, 2.0), 0.8)
        self.assertAlmostEqual(_terminal_peg(25, 1.2), 1.2)

    def test_scenario_pegs_below_mean(self):
        from engine.lynch_pin_core import _scenario_pegs
        # GOOG-like: mean reversion, bear capped at current
        bull, base, bear = _scenario_pegs(18.0, 1.51, 1.20, 0.295)
        self.assertAlmostEqual(base, 1.51)
        self.assertAlmostEqual(bull, 1.51 + 0.5 * 0.295)
        self.assertAlmostEqual(bear, 1.20)
        self.assertTrue(bull > base > bear)
        # AMZN-like: mature PE cap applies to base
        bull, base, bear = _scenario_pegs(16.0, 2.90, 1.48, 1.07)
        self.assertAlmostEqual(base, 28.0 / 16.0)
        self.assertAlmostEqual(bull, base + 0.5 * 1.07)
        self.assertAlmostEqual(bear, base - 0.5 * 1.07)
        # Low-mean & huge-SD edge cases: bear never exceeds base or today's PEG, proportional 0.5 floor
        bull, base, bear = _scenario_pegs(46.4, 0.44, 0.32, 0.17)
        self.assertAlmostEqual(base, 0.44)
        self.assertTrue(bull > base >= bear and bear <= 0.32)
        bull, base, bear = _scenario_pegs(69.8, 0.64, 0.24, 0.71)
        self.assertAlmostEqual(bear, 0.24)
        _, _, bear = _scenario_pegs(25.0, 1.4, 1.2, 3.0)
        self.assertAlmostEqual(bear, 0.7)

    def test_scenario_pegs_above_mean(self):
        from engine.lynch_pin_core import _scenario_pegs, _terminal_peg
        # MU-like: the premium over the mean fades. Bull keeps it all (or half an SD over base), base half
        std = abs(0.22 - 0.09) / 2.24
        bull, base, bear = _scenario_pegs(28.7, 0.09, 0.22, std)
        self.assertAlmostEqual(bull, 0.22)
        self.assertAlmostEqual(base, 0.155)
        self.assertAlmostEqual(bear, (0.09 - 0.5 * std) + 0.25 * 0.13)
        # VRNS-like (mature PE cap) & PLTR-like (high-growth cap)
        bull, base, bear = _scenario_pegs(15.5, 7.0, 7.38, 1.48)
        self.assertAlmostEqual(base, 28.0 / 15.5)
        self.assertTrue(bull > base > bear > 0)
        bull, base, bear = _scenario_pegs(44.7, 1.46, 1.61, 0.44)
        self.assertAlmostEqual(base, _terminal_peg(44.7, 1.61))
        self.assertTrue(bull > base > bear > 0)
        # Huge SD: bear stays above 0 and bull SD bump is capped symmetrically at +50% over base
        bull, base, bear = _scenario_pegs(15, 1.0, 1.2, 5.0)
        self.assertAlmostEqual(base, 1.1)
        self.assertAlmostEqual(bear, 0.55)
        self.assertAlmostEqual(bull, 1.65)
        bull_b, base_b, bear_b = _scenario_pegs(15, 1.0, 0.8, 5.0)
        self.assertAlmostEqual(base_b, 1.0)
        self.assertAlmostEqual(bull_b, 1.5)
        self.assertAlmostEqual(bear_b, 0.5)

    def test_scenario_return_never_rises_with_the_price(self):
        from engine.lynch_pin_core import _scenario_pegs
        for growth in (5.0, 12.0, 15.0, 19.9, 25.0, 45.0, 80.0):
            for mean, std in ((1.5, 0.4), (0.09, 0.06), (0.4, 0.5), (3.0, 1.0)):
                last = None
                for peg in np.arange(0.02, 3 * mean + 1, 0.005):
                    pegs = _scenario_pegs(growth, mean, peg, std)
                    self.assertTrue(pegs[0] >= pegs[1] >= pegs[2] > 0, (growth, mean, std, peg, pegs))
                    multiples = [p / peg for p in pegs]  # exit PEG / today's PEG: what the return moves with
                    if last:
                        for now, before in zip(multiples, last):
                            self.assertLessEqual(now, before + 1e-9, (growth, mean, std, peg))
                            self.assertLess(before - now, before * 0.3 + 1e-9)  # and no jump at the mean
                    last = multiples

    def test_dividend_yield(self):
        from engine.lynch_pin_core import _dividend_yield
        self.assertAlmostEqual(_dividend_yield({'dividendRate': 5.92, 'payoutRatio': 0.75}, 123.73), 5.92 / 123.73)  # PEP
        self.assertAlmostEqual(_dividend_yield({'trailingAnnualDividendYield': 0.024}, 85.0), 0.024)  # no forward rate
        self.assertAlmostEqual(_dividend_yield({'dividendRate': 2.0, 'payoutRatio': 1.6}, 20.0), 0.1 / 1.6)  # uncovered
        self.assertEqual(_dividend_yield({'dividendRate': 9.0}, 20.0), 0.0)  # 45%: a data error, not income
        self.assertEqual(_dividend_yield({'dividendRate': None, 'trailingAnnualDividendYield': 0.0}, 382.0), 0.0)
        self.assertEqual(_dividend_yield({}, 100.0), 0.0)
        self.assertEqual(_dividend_yield({'trailingAnnualDividendYield': 'n/a'}, 100.0), 0.0)
        self.assertEqual(_dividend_yield({'dividendRate': 1.0}, None), 0.0)

    def test_roi_scenarios_include_the_dividend_yield(self):
        from engine.lynch_pin_core import LynchPinEngine
        e = LynchPinEngine.__new__(LynchPinEngine)  # no network: inputs set by hand
        e.symbol = 'DIV'
        e.info = {'currentPrice': 100.0, 'forwardPE': 15.0, 'forwardEps': 100 / 15, 'trailingEps': 6.0,
                  'trailingPE': 16.7}
        e._get_growth = lambda *a, **k: 10.0
        e.calculate_peg_statistics = lambda peg, g: (1.8, 0.3, -1.0)
        plain = e.get_ticker_stats()
        e.info = dict(e.info, dividendRate=3.0, payoutRatio=0.5)
        paying = e.get_ticker_stats()
        for k in ('Bull', 'Base', 'Bear'):  # the same 3% on all three scenarios
            self.assertAlmostEqual(float(paying[k][:-1]) - float(plain[k][:-1]), 3.0, delta=0.11)
        self.assertEqual((plain['DivYield'], paying['DivYield']), ('0.0%', '3.0%'))
        from graphics.visualizer import _div_pct
        self.assertEqual((_div_pct(paying), _div_pct(plain), _div_pct({'Ticker': 'OLD'})), (3.0, 0.0, 0.0))

    def test_eps_path_fades_only_from_20_percent_growth(self):
        from engine.lynch_pin_core import _eps_path, _eps_multiple, _avg_eps_growth, _growth_decay
        self.assertEqual(_eps_path(15.0), [15.0] * 5)
        self.assertAlmostEqual(_eps_multiple(15.0), 1.15 ** 5)
        self.assertAlmostEqual(_avg_eps_growth(12.0), 12.0)
        path = _eps_path(45.0)
        self.assertAlmostEqual(path[0], 45.0)
        self.assertAlmostEqual(path[-1], 45.0 ** _growth_decay(45.0))
        self.assertTrue(all(a > b for a, b in zip(path, path[1:])))
        self.assertLess(_eps_multiple(45.0), 1.45 ** 5)
        self.assertTrue(30.7 < _avg_eps_growth(45.0) < 45.0)
        self.assertLess(_eps_multiple(86.4), 0.6 * 1.864 ** 5)

    def test_sec_wait_and_seed_cik_map(self):
        import json, tempfile
        from engine import lynch_pin_core as core
        # Monotonic rate limiter: no sleep when idle, sleeps remaining gap when called rapidly
        sleeps = []
        clock = [100.0]
        def fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt
        orig_last = core._LAST_SEC_REQ
        try:
            core._LAST_SEC_REQ = 0.0
            with patch.object(core.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(core.time, 'sleep', side_effect=fake_sleep):
                core._sec_wait(0.12)
                self.assertEqual(sleeps, [])  # idle: 0ms sleep
                clock[0] += 0.02
                core._sec_wait(0.12)
                self.assertEqual(len(sleeps), 1)
                self.assertAlmostEqual(sleeps[0], 0.10, places=3)
        finally:
            core._LAST_SEC_REQ = orig_last

        # seed_cik_map loads both list (ui/names.py) and SEC dict formats without hitting the network
        orig_map, orig_loaded = core._CIK_MAP, core._CIK_MAP_LOADED
        try:
            for payload in (
                [{"ticker": "msft", "cik_str": 789019, "title": "MICROSOFT CORP"}],
                {"0": {"ticker": "AAPL", "cik_str": 320193, "title": "Apple Inc."}},
            ):
                core._CIK_MAP, core._CIK_MAP_LOADED = None, False
                with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
                    json.dump(payload, tf)
                    path = tf.name
                try:
                    n = core.seed_cik_map(path)
                    self.assertEqual(n, 1)
                    self.assertTrue(core._CIK_MAP_LOADED)
                    expected = ("MSFT", "0000789019") if isinstance(payload, list) else ("AAPL", "0000320193")
                    self.assertEqual(core.LynchPinEngine._get_cik(expected[0]), expected[1])
                finally:
                    os.unlink(path)
        finally:
            core._CIK_MAP, core._CIK_MAP_LOADED = orig_map, orig_loaded

    def test_get_splits_fast_chart_endpoint_and_fallback(self):
        from types import SimpleNamespace
        from engine import lynch_pin_core as core
        # Fast chart path parses events.splits with timezone normalization
        e = core.LynchPinEngine.__new__(core.LynchPinEngine)
        e.symbol = 'AAPL'
        resp = MagicMock()
        resp.json.return_value = {
            "chart": {"result": [{
                "meta": {"exchangeTimezoneName": "America/New_York"},
                "events": {"splits": {
                    "1598880600": {"date": 1598880600, "numerator": 4, "denominator": 1},
                    "1402320600": {"date": 1402320600, "numerator": 7, "denominator": 1},
                }},
            }]}
        }
        fake_data = MagicMock()
        fake_data.cache_get.return_value = resp
        e.ticker = SimpleNamespace(ticker='AAPL', _data=fake_data)
        with patch.object(core, '_is_real_yf_ticker', return_value=True):
            s = e._get_splits()
        self.assertEqual(list(s.values), [7.0, 4.0])
        self.assertEqual([d.strftime('%Y-%m-%d') for d in s.index], ['2014-06-09', '2020-08-31'])
        self.assertIsNone(s.index.tz)
        # Cached on instance: second call doesn't re-hit Yahoo
        self.assertEqual(len(e._get_splits()), 2)
        self.assertEqual(fake_data.cache_get.call_count, 1)

        # Fallback path for fake/mock tickers reads .splits directly
        e2 = core.LynchPinEngine.__new__(core.LynchPinEngine)
        e2.symbol = 'NVDA'
        idx = pd.DatetimeIndex(['2024-06-10'], tz='America/New_York')
        e2.ticker = SimpleNamespace(splits=pd.Series([10.0], index=idx))
        s2 = e2._get_splits()
        self.assertEqual(list(s2.values), [10.0])
        self.assertIsNone(s2.index.tz)

    @patch('engine.lynch_pin_core.yf.Ticker')
    def test_get_growth(self, mock_ticker):
        from engine.lynch_pin_core import LynchPinEngine
        engine = LynchPinEngine.__new__(LynchPinEngine)
        engine.symbol, engine.ticker = 'TEST', mock_ticker.return_value
        engine.info = mock_ticker.return_value.info = {'pegRatio': 1.5, 'forwardPE': 30.0, 'currentPrice': 100}
        self.assertAlmostEqual(engine._get_growth(30.0, 5.0, 4.0), 20.0)
        mock_ticker.return_value.earnings_estimate = None
        engine.info = mock_ticker.return_value.info = {'pegRatio': None, 'earningsGrowth': 0.25}
        self.assertAlmostEqual(engine._get_growth(20.0, 5.0, 4.0), 25.0)

    def test_pe_volatility_fallback(self):
        from engine.lynch_pin_core import LynchPinEngine
        engine = LynchPinEngine.__new__(LynchPinEngine)
        engine.symbol, engine.ticker = 'TEST', MagicMock()
        engine.info = {'trailingEps': 5.0}
        engine.ticker.history.return_value = pd.DataFrame()
        mean, std, dev = engine._pe_volatility_fallback(1.5, 20.0)
        self.assertEqual((mean, dev), (1.5, 0.0))
        self.assertAlmostEqual(std, 0.3)
        # Uses forward EPS when positive, trailing EPS otherwise
        engine.ticker.history.return_value = pd.DataFrame(
            {'Close': [100.0] * 100}, index=pd.date_range('2026-01-01', periods=100))
        engine.info = {'trailingEps': 4.0, 'forwardEps': 5.0}
        self.assertAlmostEqual(engine._pe_volatility_fallback(1.0, 10.0)[0], 2.0)
        engine.info = {'trailingEps': 4.0, 'forwardEps': -1.0}
        self.assertAlmostEqual(engine._pe_volatility_fallback(1.0, 10.0)[0], 2.5)

    def test_ntm_eps(self):
        """NTM EPS blends this/next FY anchored on forwardEps, preferring epsCurrentYear and falling back cleanly."""
        from engine.lynch_pin_core import _ntm_eps
        t = MagicMock()
        t.earnings_estimate = pd.DataFrame({'avg': [9.31, 15.91]}, index=['0y', '+1y'])
        fy_end = 1800835200  # 2027-01-25
        info = {'forwardEps': 15.91, 'epsCurrentYear': 9.31, 'nextFiscalYearEnd': fy_end}
        quarter = 0.25 * 365.25 * 86400
        self.assertAlmostEqual(_ntm_eps(info, t, now=fy_end - quarter), 0.25 * 9.31 + 0.75 * 15.91)
        self.assertAlmostEqual(_ntm_eps(info, t, now=fy_end + quarter), 15.91)
        self.assertAlmostEqual(_ntm_eps(info, t, now=fy_end - 2 * 365.25 * 86400), 9.31)
        # Currency anchoring (ASML EUR estimates vs USD forwardEps) and epsCurrentYear preference (GOOGL)
        fy2 = 1798588800
        half = 0.5 * 365.25 * 86400
        t.earnings_estimate = pd.DataFrame({'avg': [40.82, 55.54]}, index=['0y', '+1y'])
        asml = {'forwardEps': 62.61, 'epsCurrentYear': 40.82, 'nextFiscalYearEnd': fy2}
        self.assertAlmostEqual(_ntm_eps(asml, t, now=fy2 - half), 62.61 * (0.5 * 40.82 / 55.54 + 0.5))
        t.earnings_estimate = pd.DataFrame({'avg': [20.59, 15.06]}, index=['0y', '+1y'])
        googl = {'forwardEps': 15.06, 'epsCurrentYear': 13.14, 'nextFiscalYearEnd': fy2}
        self.assertAlmostEqual(_ntm_eps(googl, t, now=fy2 - half), 0.5 * 13.14 + 0.5 * 15.06)
        del googl['epsCurrentYear']
        self.assertAlmostEqual(_ntm_eps(googl, t, now=fy2 - half), 0.5 * 20.59 + 0.5 * 15.06)
        # Fallbacks: missing estimates/ticker/fy_end or non-positive blended NTM
        fb = {'forwardEps': 5.0, 'nextFiscalYearEnd': fy_end}
        t.earnings_estimate = None
        self.assertEqual(_ntm_eps(fb, t), 5.0)
        self.assertEqual(_ntm_eps(fb, None), 5.0)
        t.earnings_estimate = pd.DataFrame({'avg': [-30.0, 4.0]}, index=['0y', '+1y'])
        self.assertEqual(_ntm_eps(fb, t, now=fy_end - 86400 * 360), 5.0)
        t.earnings_estimate = pd.DataFrame({'avg': [2.0, 3.0]}, index=['0y', '+1y'])
        self.assertEqual(_ntm_eps({'forwardEps': 5.0}, t), 5.0)


# ─── engine/lynch_pin_core.py — historical forward PEG reconstruction (B2) ───

class TestHistoricalPegReconstruction(unittest.TestCase):

    def test_blended_growth_and_fwd_eps_proxy(self):
        from engine.lynch_pin_core import _blended_growth, _MIN_BLENDED_GROWTH, _fwd_eps_proxy
        self.assertAlmostEqual(_blended_growth(0.0, 50.0, 20.0), 20.0)
        self.assertAlmostEqual(_blended_growth(5.0, 12.0, 20.0), 12.0)
        self.assertAlmostEqual(_blended_growth(2.5, 10.0, 20.0), 15.0)
        self.assertAlmostEqual(_blended_growth(5.0, -2.0, 3.0), _MIN_BLENDED_GROWTH)
        self.assertAlmostEqual(_blended_growth(7.0, 10.0, 20.0), 10.0)
        self.assertAlmostEqual(_fwd_eps_proxy(10.0, 0.5, 0.5), 5.0)
        self.assertAlmostEqual(_fwd_eps_proxy(10.0, 0.8, 0.2), 4.0)
        self.assertGreater(_fwd_eps_proxy(10.0, 0.0, 0.5), 0.0)

    def test_parse_sec_quarterly(self):
        from engine.lynch_pin_core import LynchPinEngine
        facts = {
            'Revenues': {'units': {'USD': [
                {'form': '10-K', 'start': '2023-01-01', 'end': '2023-12-31', 'filed': '2024-02-01', 'val': 400.0},
                {'form': '10-Q', 'start': '2023-07-01', 'end': '2023-09-30', 'filed': '2023-10-25', 'val': 100.0},
                {'form': '10-Q', 'start': '2023-07-01', 'end': '2023-09-30', 'filed': '2024-10-25', 'val': 105.0},
                {'form': '10-Q', 'start': '2023-04-01', 'end': '2023-06-30', 'filed': '2023-07-25', 'val': 95.0},
            ]}}}
        s = LynchPinEngine._parse_sec_quarterly(facts, ['Revenues'], ['USD'])
        self.assertEqual(len(s), 2)  # the year has no 9 months to take off: no Q4
        self.assertAlmostEqual(s['2023-09-30'], 105.0)
        self.assertAlmostEqual(s['2023-06-30'], 95.0)
        # Tag priority and missing tags
        prio = {
            'RevenueFromContractWithCustomerExcludingAssessedTax': {'units': {'USD': [
                {'form': '10-Q', 'start': '2023-07-01', 'end': '2023-09-30', 'filed': '2023-10-25', 'val': 100.0}]}},
            'Revenues': {'units': {'USD': [
                {'form': '10-Q', 'start': '2023-07-01', 'end': '2023-09-30', 'filed': '2023-10-25', 'val': 999.0}]}},
        }
        self.assertAlmostEqual(LynchPinEngine._parse_sec_quarterly(
            prio, ['RevenueFromContractWithCustomerExcludingAssessedTax', 'Revenues'], ['USD'])['2023-09-30'], 100.0)
        self.assertEqual(len(LynchPinEngine._parse_sec_quarterly({}, ['Revenues'], ['USD'])), 0)

    @staticmethod
    def _fact(start, end, val, filed, form='10-Q'):
        return {'form': form, 'start': start, 'end': end, 'filed': filed, 'val': val}

    def _year(self, y, q, scale=1.0, filed_year=None):
        """A calendar fiscal year as filed: three 10-Q quarters, the 9 months, the 10-K year (no Q4 of its own)."""
        fy, f = filed_year or y, self._fact
        return [f(f'{y}-01-01', f'{y}-03-31', q[0] * scale, f'{y}-04-25'),
                f(f'{y}-04-01', f'{y}-06-30', q[1] * scale, f'{y}-07-25'),
                f(f'{y}-07-01', f'{y}-09-30', q[2] * scale, f'{y}-10-25'),
                f(f'{y}-01-01', f'{y}-09-30', sum(q[:3]) * scale, f'{y}-10-25'),
                f(f'{y}-01-01', f'{y}-12-31', sum(q), f'{fy + 1}-02-01', '10-K')]

    def test_sec_fiscal_q4_and_12_month_windows(self):
        from engine.lynch_pin_core import LynchPinEngine, _ttm_windows
        entries = self._year(2022, [10, 11, 12, 20]) + self._year(2023, [13, 14, -5, 25])
        q = LynchPinEngine._parse_sec_quarterly({'Revenues': {'units': {'USD': entries}}}, ['Revenues'], ['USD'])
        self.assertAlmostEqual(q['2022-12-31'], 20.0)       # year - 9 months
        self.assertAlmostEqual(q['2023-09-30'], -5.0)       # a loss stays in the sum
        ttm = LynchPinEngine._sec_ttm(q)
        self.assertEqual(list(ttm.index.strftime('%Y-%m-%d')),
                         ['2022-12-31', '2023-03-31', '2023-06-30', '2023-09-30', '2023-12-31'])
        self.assertAlmostEqual(ttm['2022-12-31'], 53.0)
        self.assertAlmostEqual(ttm['2023-12-31'], 47.0)
        # A missing quarter leaves no 12-month sum over it
        gap = q.drop(pd.Timestamp('2023-03-31'))
        self.assertEqual(list(_ttm_windows(gap).index), [pd.Timestamp('2022-12-31')])
        self.assertIsNone(LynchPinEngine._sec_ttm(gap))

    def test_sec_eps_split_between_the_10q_and_the_10k(self):
        from engine.lynch_pin_core import LynchPinEngine
        # 10:1 split in December 2023: the 10-Qs are on the old share count, the 10-K on the new one
        entries = self._year(2023, [0.10, 0.11, 0.12, 0.17], scale=10)
        splits = pd.Series({pd.Timestamp('2023-12-10'): 10.0, pd.Timestamp('2024-03-01'): 1.25})  # 1.25: a spin-off
        q = LynchPinEngine._sec_tag_quarters({'units': {'USD/shares': entries}}, ['USD/shares'], splits)
        self.assertEqual([round(v, 4) for v in q], [0.10, 0.11, 0.12, 0.17])

    def test_sec_revenue_uses_the_tag_that_is_still_filed(self):
        from engine.lynch_pin_core import LynchPinEngine
        parse = lambda **tags: LynchPinEngine._parse_sec_quarterly(
            {t: {'units': {'USD': e}} for t, e in tags.items()}, ['Contract', 'Total'], ['USD'])
        y22, y23, y24 = (self._year(y, [10, 11, 12, 20]) for y in (2022, 2023, 2024))
        # NVDA-like: the first tag stopped; its older quarters are kept where both tags agree
        q = parse(Contract=y22 + y23, Total=y23 + y24)
        self.assertEqual((str(q.index[0].date()), str(q.index[-1].date()), len(q)), ('2022-03-31', '2024-12-31', 12))
        # The old tag measured something else: not mixed in
        q = parse(Contract=y22 + self._year(2023, [5, 5, 5, 5]), Total=y23 + y24)
        self.assertEqual((str(q.index[0].date()), len(q)), ('2023-03-31', 8))

    def test_sec_rev_priority_and_empty_or_sparse_primary_fallthrough(self):
        from engine.lynch_pin_core import LynchPinEngine, _SEC_REV_TAGS
        from engine.cyclical_roi import _REV_TAGS, _sec_annual_revenue, sec_annual_series
        self.assertEqual(_SEC_REV_TAGS[0], 'Revenues')
        self.assertEqual(_REV_TAGS[0], 'Revenues')
        # When both tags have complete TTM ending on the same date, 'Revenues' wins over partial ASC-606 contract rev
        gaap = {
            'Revenues': {'units': {'USD': self._year(2024, [100, 100, 100, 100]) + self._year(2025, [110, 110, 110, 110])}},
            'RevenueFromContractWithCustomerExcludingAssessedTax': {
                'units': {'USD': self._year(2024, [20, 20, 20, 20]) + self._year(2025, [25, 25, 25, 25])}},
        }
        q = LynchPinEngine._parse_sec_quarterly(gaap, _SEC_REV_TAGS, ['USD'])
        self.assertAlmostEqual(q['2025-12-31'], 110.0)
        self.assertAlmostEqual(sec_annual_series(gaap, _REV_TAGS, positive_only=True)[2025], 440.0)
        # All-zero 'Revenues' (FLS-like) falls through to contract revenue in both quarterly and cyclical annual parsers
        zero_gaap = {
            'Revenues': {'units': {'USD': self._year(2024, [0, 0, 0, 0]) + self._year(2025, [0, 0, 0, 0])}},
            'RevenueFromContractWithCustomerExcludingAssessedTax': gaap['RevenueFromContractWithCustomerExcludingAssessedTax'],
        }
        self.assertAlmostEqual(LynchPinEngine._parse_sec_quarterly(zero_gaap, _SEC_REV_TAGS, ['USD'])['2025-12-31'], 25.0)
        self.assertAlmostEqual(sec_annual_series(zero_gaap, _REV_TAGS, positive_only=True)[2025], 100.0)
        # A 'Revenues' tag that stopped earlier and held a part of the business (GIS-like) only fills missing years
        part = {
            'Revenues': {'units': {'USD': self._year(2022, [3] * 4) + self._year(2023, [3] * 4) + self._year(2024, [3] * 4)}},
            'RevenueFromContractWithCustomerExcludingAssessedTax': {
                'units': {'USD': self._year(2023, [30] * 4) + self._year(2024, [31] * 4) + self._year(2025, [32] * 4)}},
        }
        self.assertEqual(_sec_annual_revenue(part), {2022: 12, 2023: 120, 2024: 124, 2025: 128})
        self.assertAlmostEqual(_sec_annual_revenue(gaap)[2025], 440.0)  # both run to 2025: 'Revenues' wins
        # Sparse 'Revenues' lacking consecutive quarters for TTM (NTAP-like) yields to complete contract revenue
        f = self._fact
        sparse_gaap = {
            'Revenues': {'units': {'USD': [f('2025-07-01', '2025-09-30', 50, '2025-11-01'),
                                           f('2025-10-01', '2025-12-31', 55, '2026-02-01')]}},
            'RevenueFromContractWithCustomerExcludingAssessedTax': gaap['RevenueFromContractWithCustomerExcludingAssessedTax'],
        }
        self.assertAlmostEqual(LynchPinEngine._parse_sec_quarterly(sparse_gaap, _SEC_REV_TAGS, ['USD'])['2025-12-31'], 25.0)

    def test_sec_q4_start_drift_overlapping_dedup_and_ttm_epsilon(self):
        from engine.lynch_pin_core import LynchPinEngine, _ttm_windows
        f = self._fact
        # 1-day start drift between 10-K (2022-12-31) and restated 9M (2022-12-30 vs 2023-01-01): latest 9M wins
        drift = [
            f('2023-01-01', '2023-03-31', 10, '2023-05-01'),
            f('2023-04-01', '2023-06-30', 11, '2023-08-01'),
            f('2023-07-01', '2023-09-30', 12, '2023-11-01'),
            f('2023-01-01', '2023-09-30', 33, '2023-11-01'),
            f('2022-12-30', '2023-09-30', 34, '2024-11-01'),  # restated comparative 9M (newer filed)
            f('2022-12-31', '2023-12-31', 50, '2024-02-15', '10-K'),
        ]
        q_drift = LynchPinEngine._sec_tag_quarters({'units': {'USD': drift}}, ['USD'])
        self.assertAlmostEqual(q_drift['2023-12-31'], 16.0)  # 50 - 34

        # Within-tag 52/53-week calendar drift (3d apart, ATI/CIEN-like) & FYE shift (31d apart, FERG-like):
        # latest filing wins so consecutive quarters stay clean for _ttm_windows
        overlap = [
            f('2022-01-01', '2022-03-31', 100, '2022-05-01'),
            f('2022-01-03', '2022-04-03', 100, '2024-02-20', '10-K'),  # 3d later calendar date, newer filing
            f('2022-04-01', '2022-06-30', 110, '2022-08-01'),
            f('2022-04-04', '2022-07-03', 110, '2024-02-20', '10-K'),
            f('2022-07-04', '2022-10-02', 120, '2024-02-20', '10-K'),
            f('2022-10-03', '2023-01-01', 130, '2024-02-20', '10-K'),
            f('2022-08-01', '2022-10-31', 999, '2022-12-01'),  # 29d from 2022-10-02, older filing -> dropped
        ]
        q_ov = LynchPinEngine._sec_tag_quarters({'units': {'USD': overlap}}, ['USD'])
        self.assertEqual([str(d.date()) for d in q_ov.index], ['2022-04-03', '2022-07-03', '2022-10-02', '2023-01-01'])
        self.assertAlmostEqual(_ttm_windows(q_ov).iloc[0], 460.0)

        # Cross-tag splice skips near-duplicate quarter dates within 45d
        splice_gaap = {
            'Revenues': {'units': {'USD': self._year(2023, [10, 11, 12, 13]) + self._year(2024, [14, 15, 16, 17])}},
            'SalesRevenueNet': {'units': {'USD': self._year(2022, [8, 9, 10, 11]) + self._year(2023, [10, 11, 12, 13])
                                          + [f('2023-01-02', '2023-04-02', 10, '2023-05-05')]}},
        }
        q_sp = LynchPinEngine._parse_sec_quarterly(splice_gaap, ['Revenues', 'SalesRevenueNet'], ['USD'])
        self.assertTrue((q_sp.index.to_series().diff().dt.days.dropna() >= 45).all())

        # _sec_ttm rejects IEEE-754 float zero residuals (e.g. 0.1 + 0.2 - 0.3 = 5.55e-17) while keeping valid EPS
        dates = pd.date_range('2022-03-31', periods=8, freq='QE')
        eps_q = pd.Series([0.1, 0.2, -0.3, 0.0, 0.1, 0.2, -0.3, 0.01], index=dates)
        self.assertIsNone(LynchPinEngine._sec_ttm(eps_q))  # only 1 valid positive TTM (0.01), residuals filtered out
        eps_ok = pd.Series([0.01] * 7, index=pd.date_range('2022-03-31', periods=7, freq='QE'))
        self.assertEqual(len(LynchPinEngine._sec_ttm(eps_ok)), 4)

    def _make_engine(self, fwd_eps=5.0, revenue=None):
        """Engine with constant price=100, TTM EPS=4, optional TTM revenue."""
        from engine.lynch_pin_core import LynchPinEngine
        engine = LynchPinEngine.__new__(LynchPinEngine)
        engine.symbol = 'TEST'
        engine.info = {'forwardEps': fwd_eps}
        engine.ticker = MagicMock()
        dates = pd.date_range('2021-01-31', periods=60, freq='MS', tz='UTC')
        engine.ticker.history.return_value = pd.DataFrame(
            {'Close': [100.0] * 60}, index=dates)
        eps_dates = pd.date_range('2020-03-31', periods=24, freq='3MS')
        engine._build_ttm_eps_from_sec = lambda: pd.Series(4.0, index=eps_dates)
        engine._build_ttm_eps_from_yfinance = lambda: None
        engine._build_ttm_revenue_from_sec = lambda: revenue
        return engine

    def test_peg_statistics_b2_and_fallbacks(self):
        from engine.lynch_pin_core import _MIN_BLENDED_GROWTH
        eps_dates = pd.date_range('2020-03-31', periods=24, freq='3MS')
        rev = pd.Series(1000.0, index=eps_dates)
        # B2 constant series: PEG(t) = 100 / 5 / 4 = 5.0
        mean, std, dev = self._make_engine(fwd_eps=5.0, revenue=rev).calculate_peg_statistics(1.0, _MIN_BLENDED_GROWTH)
        self.assertAlmostEqual(mean, 5.0, places=6)
        self.assertAlmostEqual(std, 0.01)
        self.assertAlmostEqual(dev, (1.0 - 5.0) / 0.01, places=3)
        # Missing SEC revenue: legacy trailing-PE series moved to forward basis -> 5.0
        mean, std, _ = self._make_engine(fwd_eps=5.0, revenue=None).calculate_peg_statistics(1.0, 4.0)
        self.assertAlmostEqual(mean, 5.0, places=6)
        self.assertAlmostEqual(std, 0.01)
        # Negative forward EPS: legacy trailing-PE path -> 100 / 4 / 4 = 6.25
        mean, _, _ = self._make_engine(fwd_eps=-1.0, revenue=rev).calculate_peg_statistics(1.0, 4.0)
        self.assertAlmostEqual(mean, 6.25, places=6)


# ─── engine/lynch_pin_core.py — trailing EPS trend (Barra's historical earnings growth) ───

def _eps_frame(values):
    """Yahoo-style statement: one 'Diluted EPS' row, {period end: EPS} columns."""
    return pd.DataFrame({pd.Timestamp(d): [v] for d, v in values.items()}, index=['Diluted EPS'])


class TestEpsTrend(unittest.TestCase):

    def _years(self, values):
        """[(Dec 31 of 2021, 2022, ...), EPS] for ``values``."""
        return [(pd.Timestamp(f'{2021 + i}-12-31'), v) for i, v in enumerate(values)]

    def test_eps_trend_math_and_edge_cases(self):
        from engine.lynch_pin_core import _eps_trend
        pct, years = _eps_trend(self._years([1, 2, 3, 4, 5]))
        self.assertAlmostEqual(pct, 100 / 3, delta=0.1)
        self.assertEqual(years, 5)
        # Sign changes (losses to profits and vice versa) & trough endpoint damping
        self.assertAlmostEqual(_eps_trend(self._years([-2, -1, 0, 1, 2]))[0], 100 / 1.2, delta=0.1)
        self.assertLess(_eps_trend(self._years([2, 1, 0, -1, -2]))[0], 0)
        self.assertAlmostEqual(_eps_trend(self._years([0.1, 1.0, 1.1, 1.2, 1.3]))[0], 0.26 / 0.94 * 100, delta=0.1)
        # Degenerate inputs -> None
        for pts in ([], self._years([1.0]), self._years([0.0, 0.0, 0.0]), [(pd.Timestamp('2025-12-31'), 1.0)] * 2):
            self.assertIsNone(_eps_trend(pts))

    def test_trend_years_and_formatting(self):
        from engine.lynch_pin_core import _eps_trend, _trend_str
        q = lambda n: [(pd.Timestamp('2025-03-31') + pd.DateOffset(months=3 * i), i + 1) for i in range(n)]
        self.assertEqual(_eps_trend(q(3), period_quarters=1)[1], 1)
        self.assertEqual(_eps_trend(q(5), period_quarters=1)[1], 2)
        self.assertEqual(_eps_trend([(pd.Timestamp('2025-12-31'), 1.0), (pd.Timestamp('2026-03-31'), 1.2)])[1], 2)
        self.assertEqual(_eps_trend(self._years([1, 2, 3, 4]))[1], 4)
        self.assertEqual(_eps_trend(self._years([1, 2, 3, 4, 5, 6]))[1], 5)
        self.assertEqual((_trend_str(9.84), _trend_str(-52.81), _trend_str(-120.6)), ('9.8%', '-52.8%', '-121%'))

    # _annual_eps_points: Yahoo's statements + the engine's SEC download

    def _engine(self, annual, quarterly, sec=None, splits=None):
        import datetime as _dt
        from engine.lynch_pin_core import LynchPinEngine
        engine = LynchPinEngine.__new__(LynchPinEngine)
        engine.symbol = 'TEST'
        engine.ticker = MagicMock()
        engine.ticker.income_stmt = _eps_frame(annual)
        engine.ticker.quarterly_income_stmt = _eps_frame(quarterly)
        engine.ticker.splits = splits if splits is not None else pd.Series(dtype=float)
        if sec is not None:
            entries = [{'form': '10-K', 'start': (_dt.date.fromisoformat(end) - _dt.timedelta(days=364)).isoformat(),
                        'end': end, 'val': val, 'filed': filed} for end, val, filed in sec]
            engine._companyfacts_cache = {'facts': {'us-gaap': {'EarningsPerShareDiluted': {
                'units': {'USD/shares': entries}}}}}
        return engine

    FY = {'2022-12-31': 2.0, '2023-12-31': 3.0, '2024-12-31': 4.0, '2025-12-31': 5.0}

    def test_annual_eps_points_yahoo_and_sec_fill(self):
        from engine.lynch_pin_core import _eps_trend
        # 4 fiscal years + TTM -> 5 points without SEC
        q = {'2025-06-30': 1.2, '2025-09-30': 1.3, '2025-12-31': 1.4, '2026-03-31': 1.5, '2026-06-30': 1.6}
        engine = self._engine(self.FY, q)
        engine._sec_annual_eps = MagicMock()
        pts, period = engine._annual_eps_points()
        self.assertEqual(period, 4)
        self.assertEqual([str(d.date()) for d, _ in pts], list(self.FY) + ['2026-06-30'])
        self.assertAlmostEqual(pts[-1][1], 5.8)
        engine._sec_annual_eps.assert_not_called()

        # TTM coincides with FY25 -> SEC fills 5th year (split-adjusted for 10:1 split)
        q_fy = {'2025-03-31': 1.1, '2025-06-30': 1.2, '2025-09-30': 1.3, '2025-12-31': 1.4}
        splits = pd.Series([10.0], index=pd.DatetimeIndex(['2023-06-10'], tz='America/New_York'))
        sec = [('2021-12-26', 10.0, '2022-02-15'), ('2022-12-25', 2.0, '2025-02-14'), ('2023-12-31', 3.0, '2025-02-14')]
        pts, period = self._engine(self.FY, q_fy, sec, splits)._annual_eps_points()
        self.assertEqual((len(pts), str(pts[0][0].date()), _eps_trend(pts, period)[1]), (5, '2021-12-26', 5))
        self.assertAlmostEqual(pts[0][1], 1.0)

        # Pre-IPO SEC years disagreeing with Yahoo are skipped
        bad_sec = [('2021-12-26', -51.06, '2024-02-27'), ('2022-12-25', -44.41, '2025-02-26')]
        pts_bad, _ = self._engine(self.FY, q_fy, bad_sec)._annual_eps_points()
        self.assertEqual([str(d.date()) for d, _ in pts_bad], list(self.FY))

    def _no_eps(self, sec, splits=None, info=None):
        """Yahoo's statements since Dec 2026: no EPS (or share) rows at all."""
        engine = self._engine({}, {}, sec, splits)
        engine.ticker.income_stmt = engine.ticker.quarterly_income_stmt = pd.DataFrame(
            {pd.Timestamp('2025-12-31'): [100.0]}, index=['Total Revenue'])
        engine.info = info or {}
        return engine

    SEC_YEARS = [('2021-12-31', 10.0, '2022-02-15'), ('2022-12-31', 2.0, '2025-02-14'),
                 ('2023-12-31', 3.0, '2025-02-14'), ('2024-12-31', 4.0, '2025-02-14'), ('2025-12-31', 5.0, '2026-02-14')]
    SPLIT = pd.Series([10.0], index=pd.DatetimeIndex(['2023-06-10'], tz='America/New_York'))
    QUOTE = {'trailingEps': 5.8, 'mostRecentQuarter': int(pd.Timestamp('2026-06-30').timestamp())}

    def test_sec_fallback_when_yahoo_lists_no_eps(self):
        expected = [('2022-12-31', 2.0), ('2023-12-31', 3.0), ('2024-12-31', 4.0), ('2025-12-31', 5.0),
                    ('2026-06-30', 5.8)]
        pts, period = self._no_eps(self.SEC_YEARS, self.SPLIT, self.QUOTE)._annual_eps_points()
        self.assertEqual(period, 4)
        self.assertEqual([(str(d.date()), round(v, 2)) for d, v in pts], expected)
        ttm = self._no_eps(self.SEC_YEARS, self.SPLIT, self.QUOTE)._build_ttm_eps_from_yfinance()
        self.assertEqual([(str(d.date()), v) for d, v in ttm.items()], expected)
        pts_no_q, _ = self._no_eps(self.SEC_YEARS, self.SPLIT)._annual_eps_points()
        self.assertEqual([round(v, 2) for _, v in pts_no_q], [1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertIsNone(self._no_eps(None, info=self.QUOTE)._trailing_eps_trend())
        # Spin-off splits in (1/1.5, 1.5) (e.g. WDC 1.323) must not divide pre-spinoff annual EPS (matches _sec_tag_quarters)
        spinoff = pd.Series([10.0, 1.323], index=pd.DatetimeIndex(['2023-06-10', '2025-02-24']))
        ann = self._no_eps(self.SEC_YEARS, spinoff)._sec_annual_eps()
        self.assertAlmostEqual(ann[pd.Timestamp('2021-12-31')], 1.0)  # divided by 10.0, NOT 13.23
        self.assertAlmostEqual(ann[pd.Timestamp('2024-12-31')], 4.0)  # untouched by 1.323 spin-off

    def test_young_listing_and_missing_data(self):
        from engine.lynch_pin_core import LynchPinEngine
        q = {'2026-01-31': 0.2, '2026-04-30': 0.3, '2026-07-31': 0.4}
        engine = self._engine({}, q)
        pts, period = engine._annual_eps_points()
        self.assertEqual((len(pts), period), (3, 1))
        self.assertEqual(engine._trailing_eps_trend()[1], 1)
        bare = LynchPinEngine.__new__(LynchPinEngine)
        bare.ticker = MagicMock()
        self.assertIsNone(bare._trailing_eps_trend())


# ─── graphics/visualizer.py ───

class TestVisualizer(unittest.TestCase):

    @patch('graphics.visualizer.yf.download')
    def test_benchmark_data_and_output_dir(self, mock_download):
        from graphics.visualizer import LynchPinVisualizer
        import tempfile
        test_dir = os.path.join(tempfile.gettempdir(), "test_lynch_viz")
        if os.path.exists(test_dir):
            os.rmdir(test_dir)
        viz = LynchPinVisualizer(output_dir=test_dir)
        self.assertTrue(os.path.exists(test_dir))
        os.rmdir(test_dir)

        dates = pd.date_range('2021-01-01', periods=60, freq='MS')
        mock_download.return_value = pd.DataFrame({'Close': pd.Series(np.linspace(100, 200, len(dates)), index=dates)})
        label, cagr = viz._get_benchmark_data("database/smh.txt")
        self.assertIn("SMH", label)
        self.assertGreater(cagr, 0)

        # Empty download falls back to S&P 500 = 10%, using SPY (dividend-adjusted total return)
        mock_download.reset_mock()
        mock_download.return_value = pd.DataFrame()
        self.assertEqual(viz._get_benchmark_data("database/unknown.txt"), ("S&P 500", 10))
        mock_download.reset_mock()
        viz._get_benchmark_data("database/fintwit_100.txt")
        self.assertEqual([c.args[0] for c in mock_download.call_args_list], ["SPY"])
        self.assertTrue(all(c.kwargs.get('auto_adjust') for c in mock_download.call_args_list))
        mock_download.reset_mock()
        viz._get_benchmark_data("database/schd.txt")
        self.assertEqual([c.args[0] for c in mock_download.call_args_list], ["SCHD", "SPY"])

    def test_plot_ticker_distribution_with_edge(self):
        from graphics.visualizer import LynchPinVisualizer
        import tempfile
        viz = LynchPinVisualizer(output_dir=tempfile.gettempdir())
        row = {'Ticker': 'TEST', 'PE': 20.0, 'FwdPE': 18.0, '2YFwd': 16.0,
               '5YGrowth': '15%', 'PEG': 1.2, 'Mean': 1.8, 'Dev_SD': -1.5,
               'Bull': '+18%', 'Base': '+12%', 'Bear': '+5%'}
        edge = {'bull_acc': 63.0, 'bull_pnl': 2.5, 'bull_n': 92,
                'bear_acc': 67.0, 'bear_pnl': 3.6, 'bear_n': 30, 'best_edge': 'BEAR'}
        path = viz.plot_ticker_distribution(row, None, None, None, edge)
        self.assertTrue(os.path.exists(path))
        os.remove(path)

    def test_stat_box_sections_are_half_a_line_apart(self):
        """A stat box's blank line is SECTION_GAP of a line (one text per section) and its frame hugs them by
        BOX_PAD of the font size."""
        import matplotlib.pyplot as plt
        from graphics import visualizer as v
        fig, ax = plt.subplots()
        props = dict(fontsize=16, family='monospace', fontweight='bold')
        texts = v._boxed_text(ax, 0.02, 0.9, "a\nb\n\nc\nd", 'left', {}, **props)
        right = v._boxed_text(ax, 0.98, 0.9, "a\nb\n\nc\nd", 'right', {}, **props)
        fig.canvas.draw()
        r = fig.canvas.get_renderer()
        height = lambda s: ax.text(0, 0, s, **props).get_window_extent(r).height
        pitch = height("a\nb\nc") - height("a\nb")
        for ts in (texts, right):
            self.assertEqual([t.get_text() for t in ts], ["a\nb", "c\nd"])
            top, bottom = (t.get_window_extent(r) for t in ts)
            # as tall as the text with its blank line SECTION_GAP of a line, on matplotlib 3.9 and 3.11 alike
            self.assertAlmostEqual(top.y1 - bottom.y0, height("a\nb\nc\nd") + v.SECTION_GAP * pitch, delta=1)
        self.assertAlmostEqual(texts[1].get_window_extent(r).x0, texts[0].get_window_extent(r).x0, delta=0.5)
        self.assertAlmostEqual(right[1].get_window_extent(r).x1, right[0].get_window_extent(r).x1, delta=0.5)
        frame = next(a for a in ax.patches if isinstance(a, v._SectionsFrame) and a.texts is texts)
        pad = v.BOX_PAD * r.points_to_pixels(16)
        fb, union = frame.get_window_extent(r), v.Bbox.union([t.get_window_extent(r) for t in texts])
        self.assertAlmostEqual(fb.x0, union.x0 - pad, delta=1)
        self.assertAlmostEqual(fb.y1, union.y1 + pad, delta=1)
        plt.close(fig)


# ─── engine/technical_timing.py ───

class TestTechnicalTiming(unittest.TestCase):

    def _make_ticker(self, prices, n=250):
        """Create a mock ticker with synthetic price history."""
        dates = pd.date_range(end='2024-07-18', periods=n, freq='B')
        close = pd.Series(prices, index=dates)
        hist = pd.DataFrame({'Close': close, 'High': close * 1.01, 'Low': close * 0.99})
        ticker = MagicMock()
        ticker.history.return_value = hist
        return ticker

    def test_analyze_trends_and_indicators(self):
        from engine.technical_timing import analyze
        # Rising prices -> BULLISH trend, valid signal/RSI/ATR compression/accumulation zone
        bull = analyze(self._make_ticker(np.linspace(100, 200, 250)))
        self.assertIsNotNone(bull)
        self.assertEqual(bull['trend'], 'BULLISH')
        self.assertGreater(bull['price_vs_sma200'], 0)
        self.assertIn(bull['signal'], ('BULLISH', 'BEARISH', 'NEUTRAL', 'ACCUMULATION'))
        self.assertGreater(bull['atr_compression'], 0)
        self.assertEqual(len(bull['accumulation_zone']), 2)
        self.assertLess(bull['accumulation_zone'][0], bull['accumulation_zone'][1])
        # Falling prices -> BEARISH trend
        bear = analyze(self._make_ticker(np.linspace(200, 100, 250)))
        self.assertEqual(bear['trend'], 'BEARISH')
        self.assertLess(bear['price_vs_sma200'], 0)
        # Noisy prices -> RSI stays in [0, 100]
        np.random.seed(42)
        noisy = analyze(self._make_ticker(np.linspace(100, 150, 250) + np.random.randn(250) * 2))
        self.assertTrue(0 <= noisy['rsi'] <= 100)

    def test_analyze_invalid_and_error_inputs(self):
        from engine.technical_timing import analyze
        short = MagicMock()
        short.history.return_value = pd.DataFrame({'Close': [100] * 50, 'High': [101] * 50, 'Low': [99] * 50})
        self.assertIsNone(analyze(short))
        empty = MagicMock()
        empty.history.return_value = pd.DataFrame()
        self.assertIsNone(analyze(empty))
        err = MagicMock()
        err.history.side_effect = Exception("API error")
        self.assertIsNone(analyze(err))

    @patch('engine.technical_timing.backtest')
    def test_backtest_edge(self, mock_bt):
        from engine.technical_timing import backtest_edge
        mock_bt.return_value = {'breakdown': {
            'BULLISH': {'accuracy': 70.0, 'avg_dir_pnl': 3.5, 'count': 50},
            'BEARISH': {'accuracy': 45.0, 'avg_dir_pnl': -1.2, 'count': 30},
        }}
        res = backtest_edge('TEST', 'QQQ', days=180)
        self.assertEqual((res['best_edge'], res['bull_acc'], res['bear_acc'], res['bull_n']), ('BULL', 70.0, 45.0, 50))
        mock_bt.return_value = {'breakdown': {
            'BULLISH': {'accuracy': 40.0, 'avg_dir_pnl': -0.5, 'count': 20},
            'BEARISH': {'accuracy': 67.0, 'avg_dir_pnl': 3.0, 'count': 60},
        }}
        res = backtest_edge('TEST', 'SMH', days=180)
        self.assertEqual((res['best_edge'], res['bear_pnl']), ('BEAR', 3.0))
        mock_bt.return_value = {'breakdown': {
            'BULLISH': {'accuracy': 55.0, 'avg_dir_pnl': 1.0, 'count': 40},
            'BEARISH': {'accuracy': 55.0, 'avg_dir_pnl': 1.0, 'count': 40},
        }}
        self.assertEqual(backtest_edge('TEST', 'QQQ')['best_edge'], '\u2014')
        mock_bt.return_value = {'breakdown': {'BULLISH': {'accuracy': 60.0, 'avg_dir_pnl': 2.0, 'count': 80}}}
        res = backtest_edge('TEST', 'QQQ')
        self.assertEqual((res['best_edge'], res['bear_acc']), ('BULL', 0))
        mock_bt.return_value = {'error': 'Insufficient data'}
        self.assertIsNone(backtest_edge('TEST', 'QQQ'))
        mock_bt.side_effect = Exception("Network error")
        self.assertIsNone(backtest_edge('TEST', 'QQQ'))

    def test_backtest_scans_see_only_their_own_past(self):
        """backtest() works its trailing series out once: each day must score as if the history ended that day."""
        from experimental.back_test import _bars_by_day, _run_single_scan, _scan_series
        rng = np.random.default_rng(7)

        def history(n, start):
            close = start * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
            return pd.DataFrame({'Open': close, 'High': close * 1.01, 'Low': close * 0.99, 'Close': close,
                                 'Volume': rng.integers(1e5, 1e6, n)},
                                index=pd.date_range(end='2026-12-18', periods=n, freq='B'))
        stock, index = history(260, 100.0), history(260, 400.0)
        index = index.drop(index.index[[30, 120, 200]])      # days only the stock has
        stock.iloc[[90, 210], stock.columns.get_loc('Close')] = np.nan
        times = [d + pd.Timedelta(minutes=570 + 5 * k) for d in stock.index[-20:] for k in range(12)]
        bars = history(len(times), 100.0).set_index(pd.DatetimeIndex(times))
        series, days = _scan_series(stock, index), _bars_by_day(bars)
        self.assertEqual((len(days), len(days[stock.index[-1].date()])), (20, 12))
        biases = set()
        for i in range(60, len(stock)):
            once = _run_single_scan(stock, index, i, day_bars=days, series=series)
            past = _run_single_scan(stock.iloc[:i + 1], index[index.index <= stock.index[i]], i, day_bars=days)
            self.assertEqual(repr(once), repr(past))
            biases.add(once['bias'])
        self.assertGreater(len(biases), 1)


class TestSimulator(unittest.TestCase):
    """Tests for experimental/simulator.py: ATR stops, chandelier trail,
    regime gate, cooldown, ranking, sizing, slippage and time stop."""

    @classmethod
    def setUpClass(cls):
        from experimental import simulator
        cls.sim = simulator

    def _setup(self, sym, score, dte=None, trend=0.0):
        return {"symbol": sym, "index": "QQQ", "direction": "bull",
                "price": 100.0, "atr": 2.0, "score": score,
                "days_to_earnings": dte, "trend_strength": trend}

    def test_rank_setups_and_score_band(self):
        # Earnings in hold window first, score 3-4 over 5, trend strength tiebreak
        self.assertEqual(self.sim._rank_setups([
            self._setup("FAR", 4, dte=90), self._setup("SOON", 3, dte=10), self._setup("NONE", 4, dte=None)
        ])[0]["symbol"], "SOON")
        self.assertEqual(self.sim._rank_setups([
            self._setup("FIVE", 5), self._setup("THREE", 3), self._setup("FOUR", 4)
        ])[-1]["symbol"], "FIVE")
        self.assertEqual([s["symbol"] for s in self.sim._rank_setups([
            self._setup("WEAK", 4, trend=0.5), self._setup("STRONG", 4, trend=2.5)
        ])], ["STRONG", "WEAK"])
        self.assertEqual((self.sim.MIN_SCORE, self.sim.MAX_SCORE), (3, 5))

    def _bars(self, n=30, close=100.0, rng=2.0):
        idx = pd.bdate_range("2026-01-01", periods=n)
        return pd.DataFrame({"Open": close, "High": close + rng / 2,
                             "Low": close - rng / 2, "Close": close,
                             "Volume": 1000}, index=idx)

    def test_atr_and_initial_stop(self):
        self.assertAlmostEqual(self.sim._atr(self._bars()), 2.0)
        self.assertIsNone(self.sim._atr(self._bars(n=5)))
        self.assertIsNone(self.sim._atr(None))
        self.assertGreaterEqual(self.sim.STOP_ATR, 2.0)
        self.assertGreater(self.sim.TRAIL_ATR, self.sim.STOP_ATR)
        self.assertAlmostEqual(self.sim._initial_stop("bull", 100.0, 3.0), 100.0 - self.sim.STOP_ATR * 3.0)
        self.assertAlmostEqual(self.sim._initial_stop("bear", 100.0, 3.0), 100.0 + self.sim.STOP_ATR * 3.0)

    def test_regime_and_entry_gates(self):
        self.assertTrue(self.sim.LONG_ONLY)
        self.assertTrue(self.sim._direction_allowed("bull", "UP"))
        self.assertFalse(self.sim._direction_allowed("bull", "DOWN"))
        self.assertFalse(self.sim._direction_allowed("bear", "DOWN"))
        self.assertFalse(self.sim._direction_allowed("bull", None))
        self.assertFalse(self.sim._direction_allowed("bear", None))
        with patch.object(self.sim, "LONG_ONLY", False):
            self.assertTrue(self.sim._direction_allowed("bear", "DOWN"))
            self.assertFalse(self.sim._direction_allowed("bear", "UP"))
        # ATR% floor
        self.assertFalse(self.sim._atr_pct_ok(0.22, 103.50))
        self.assertTrue(self.sim._atr_pct_ok(3.0, 135.0))
        self.assertFalse(self.sim._atr_pct_ok(None, 100.0))
        self.assertFalse(self.sim._atr_pct_ok(1.0, 0.0))
        self.assertTrue(self.sim._atr_pct_ok(self.sim.MIN_ATR_PCT, 100.0))
        # Momentum gate
        bars = self._bars(n=40, close=100.0)
        self.assertTrue(self.sim._momentum_ok("bull", 101.0, bars))
        self.assertFalse(self.sim._momentum_ok("bull", 99.0, bars))
        self.assertTrue(self.sim._momentum_ok("bear", 99.0, bars))
        self.assertFalse(self.sim._momentum_ok("bear", 101.0, bars))
        self.assertTrue(self.sim._momentum_ok("bull", 50.0, self._bars(n=5)))
        self.assertTrue(self.sim._momentum_ok("bull", 50.0, None))
        # Index regime cache and bar derivation
        with patch.object(self.sim, "_completed_daily_bars") as m:
            self.assertEqual(self.sim._index_regime("QQQ", {"QQQ": "DOWN"}), "DOWN")
            m.assert_not_called()
        n = self.sim.REGIME_SMA + 5
        idx = pd.bdate_range("2026-01-01", periods=n)
        for df, exp in ((pd.DataFrame({"Close": np.linspace(90, 110, n)}, index=idx), "UP"),
                        (pd.DataFrame({"Close": np.linspace(110, 90, n)}, index=idx), "DOWN"),
                        (None, None)):
            with patch.object(self.sim, "_completed_daily_bars", return_value=df):
                self.assertEqual(self.sim._index_regime("QQQ", {}), exp)

    # ── Mark-to-market ────────────────────────────────────────────────────

    def test_unrealized_and_equity(self):
        long_pos = self._pos()                                   # $1000 @ 100
        long_pos["last_price"] = 110.0                           # +10% → +$100
        short_pos = self._pos(direction="bear", entry=50.0, stop=53.0)
        short_pos["last_price"] = 55.0                           # -10% → -$100
        unmarked = self._pos()                                   # carried at cost
        self.assertAlmostEqual(self.sim._unrealized(long_pos), 100.0)
        self.assertAlmostEqual(self.sim._unrealized(short_pos), -100.0)
        self.assertAlmostEqual(self.sim._unrealized(unmarked), 0.0)
        self.assertAlmostEqual(self.sim._unrealized(long_pos, 90.0), -100.0)
        state = {"balance": 500.0, "positions": [long_pos, short_pos, unmarked]}
        self.assertAlmostEqual(self.sim._equity(state, mark_to_market=False), 3500.0)
        self.assertAlmostEqual(self.sim._equity(state), 3500.0)  # +100 -100 +0

    def test_check_positions_records_last_price(self):
        from datetime import datetime
        st = {"positions": [self._pos()], "history": [], "balance": 0.0}
        st["positions"][0]["opened_at"] = datetime.now().isoformat()
        with patch.object(self.sim, "_get_price", return_value=103.0), \
             patch.object(self.sim, "_save_state"), patch.object(self.sim, "_log"):
            self.assertEqual(self.sim.check_positions(st), 0)
        self.assertEqual(st["positions"][0]["last_price"], 103.0)
        self.assertAlmostEqual(self.sim._unrealized(st["positions"][0]), 30.0)

    # ── Chandelier trail ──────────────────────────────────────────────────

    def _pos(self, direction="bull", entry=100.0, stop=94.0):
        return {"symbol": "X", "direction": direction, "entry_price": entry,
                "stop": stop, "initial_stop": stop, "initial_risk": abs(entry - stop),
                "size": 1000.0, "shares": 10.0, "opened_at": "2026-01-05T08:00:00"}

    def test_ratchet_trail(self):
        pos = self._pos()  # stop 94 -> 110 - 9 = 101
        self.assertTrue(self.sim._ratchet_trail(pos, 110.0, 3.0))
        self.assertEqual(pos["stop"], 101.0)
        # Never loosens, ignores bad ATR
        tight = self._pos(stop=105.0)
        self.assertFalse(self.sim._ratchet_trail(tight, 110.0, 3.0))
        self.assertEqual(tight["stop"], 105.0)
        self.assertFalse(self.sim._ratchet_trail(tight, 110.0, None))
        self.assertFalse(self.sim._ratchet_trail(tight, 110.0, 0.0))
        # Short ratchets down and never loosens
        short = self._pos(direction="bear", entry=100.0, stop=106.0)
        self.assertTrue(self.sim._ratchet_trail(short, 90.0, 3.0))
        self.assertEqual(short["stop"], 99.0)
        self.assertFalse(self.sim._ratchet_trail(short, 95.0, 3.0))

    def test_update_trailing_stops_uses_completed_bars_since_entry(self):
        """Best close is taken from bars on/after the entry date only, and the
        ratchet runs at most once per day per position."""
        idx = pd.bdate_range("2026-01-01", periods=30)
        closes = np.full(30, 100.0)
        closes[idx.get_indexer([pd.Timestamp("2026-01-20")])[0]] = 120.0  # spike after entry
        closes[0] = 150.0  # spike BEFORE entry must be ignored
        bars = pd.DataFrame({"Open": closes, "High": closes + 1, "Low": closes - 1,
                             "Close": closes, "Volume": 1}, index=idx)
        state = {"positions": [self._pos()], "history": [], "balance": 0}
        with patch.object(self.sim, "_completed_daily_bars", return_value=bars), \
             patch.object(self.sim, "_save_state"), patch.object(self.sim, "_log"):
            moved = self.sim._update_trailing_stops(state, "2026-02-13")
            self.assertEqual(moved, 1)
            atr = self.sim._atr(bars)
            self.assertAlmostEqual(state["positions"][0]["stop"],
                                   round(120.0 - self.sim.TRAIL_ATR * atr, 2))
            self.assertEqual(state["positions"][0]["trail_date"], "2026-02-13")
            # second call same day is a no-op
            self.assertEqual(self.sim._update_trailing_stops(state, "2026-02-13"), 0)

    def test_cooldown(self):
        from datetime import datetime, timedelta
        now = datetime(2026, 3, 10, 8, 0)
        recent = [{"symbol": "X", "close_reason": "STOP", "closed_at": (now - timedelta(days=3)).isoformat()}]
        self.assertTrue(self.sim._in_cooldown("X", recent, now))
        self.assertFalse(self.sim._in_cooldown("Y", recent, now))
        old = [{"symbol": "X", "close_reason": "STOP",
                "closed_at": (now - timedelta(days=self.sim.COOLDOWN_DAYS + 1)).isoformat()}]
        trail = [{"symbol": "X", "close_reason": "TRAIL", "closed_at": (now - timedelta(days=1)).isoformat()}]
        self.assertFalse(self.sim._in_cooldown("X", old, now))
        self.assertFalse(self.sim._in_cooldown("X", trail, now))

    # ── check_positions ───────────────────────────────────────────────────

    def test_check_positions_stop_vs_trail_reason(self):
        """Exit at the untouched initial stop → STOP; at a ratcheted stop → TRAIL,
        and the R-multiple is measured against the initial risk."""
        st = {"positions": [self._pos(), self._pos()], "history": [], "balance": 0.0}
        st["positions"][0]["symbol"] = "A"
        st["positions"][1]["symbol"] = "B"; st["positions"][1]["stop"] = 108.0
        prices = {"A": 93.0, "B": 107.0}
        with patch.object(self.sim, "_get_price", side_effect=lambda s: prices[s]), \
             patch.object(self.sim, "_save_state"), patch.object(self.sim, "_log"):
            closed = self.sim.check_positions(st)
        self.assertEqual(closed, 2)
        by = {t["symbol"]: t for t in st["history"]}
        self.assertEqual(by["A"]["close_reason"], "STOP")
        self.assertEqual(by["B"]["close_reason"], "TRAIL")
        self.assertLess(by["A"]["r_multiple"], 0)
        self.assertGreater(by["B"]["r_multiple"], 1.0)

    def test_check_positions_no_target_exit(self):
        """A big favourable move alone does not close the trade (no fixed target)."""
        from datetime import datetime
        st = {"positions": [self._pos()], "history": [], "balance": 0.0}
        st["positions"][0]["target"] = 105.0
        st["positions"][0]["opened_at"] = datetime.now().isoformat()  # not time-stopped
        with patch.object(self.sim, "_get_price", return_value=130.0), \
             patch.object(self.sim, "_save_state"), patch.object(self.sim, "_log"):
            self.assertEqual(self.sim.check_positions(st), 0)
        self.assertEqual(len(st["positions"]), 1)

    def test_slip_position_size_and_time_stop(self):
        from datetime import datetime
        # Slippage: always worse than quote, with expected magnitude
        q = 100.0
        self.assertAlmostEqual(self.sim._slip(q, "bull", "entry"), q * (1 + self.sim.SLIPPAGE_BPS / 10000.0))
        self.assertLess(self.sim._slip(q, "bull", "exit"), q)
        self.assertLess(self.sim._slip(q, "bear", "entry"), q)
        self.assertGreater(self.sim._slip(q, "bear", "exit"), q)
        # Risk-based sizing, notional cap, cash cap & degenerates
        self.assertLessEqual(self.sim.MAX_POSITIONS * self.sim.MAX_NOTIONAL_PCT, 1.0 + 1e-9)
        equity, cash = 10000.0, 10000.0
        tight = self.sim._position_size(equity, cash, 100.0, 94.0)   # 6% stop
        wide = self.sim._position_size(equity, cash, 100.0, 92.0)    # 8% stop
        self.assertAlmostEqual(tight * 0.06, wide * 0.08, places=2)
        self.assertAlmostEqual(tight * 0.06, equity * self.sim.RISK_PCT, places=2)
        capped = self.sim._position_size(equity, cash, 100.0, 96.0)  # 4% stop hits notional cap
        self.assertAlmostEqual(capped, equity * self.sim.MAX_NOTIONAL_PCT, places=2)
        self.assertLess(capped * 0.04, equity * self.sim.RISK_PCT)
        self.assertLessEqual(self.sim._position_size(equity, cash, 100.0, 99.9), equity * self.sim.MAX_NOTIONAL_PCT)
        self.assertLessEqual(self.sim._position_size(equity, 500.0, 100.0, 98.0), 500.0)
        self.assertEqual(self.sim._position_size(equity, cash, 100.0, 100.0), 0.0)
        self.assertEqual(self.sim._position_size(equity, cash, 0.0, 98.0), 0.0)
        # Time stop trading days (skips weekends, same day = 0)
        self.assertEqual(self.sim._trading_days_held("2026-08-10T07:45:00", now=datetime(2026, 8, 10, 12, 0)), 0)
        self.assertEqual(self.sim._trading_days_held("2026-08-07T07:45:00", now=datetime(2026, 8, 10, 8, 0)), 1)
        held20 = self.sim._trading_days_held("2026-08-07T07:45:00", now=datetime(2026, 9, 4, 8, 0))
        self.assertEqual(held20, 20)
        self.assertGreaterEqual(held20, self.sim.MAX_HOLD_DAYS)


# ─── engine/portfolio.py ───

class TestPortfolio(unittest.TestCase):
    """Portfolio file parsing, weighting, weighted roll-ups and the X-ray plot."""

    ROWS = [
        {'Ticker': 'AAPL*', 'PE': 30.0, 'FwdPE': 25.0, '2YFwd': 22.0, '5YGrowth': '10%',
         'PEG': 2.5, 'Mean': 2.0, 'Dev_SD': 1.0, 'Bull': '12%', 'Base': '8%', 'Bear': '2%'},
        {'Ticker': 'MSFT', 'PE': 35.0, 'FwdPE': 30.0, '2YFwd': 26.0, '5YGrowth': '15%',
         'PEG': 2.0, 'Mean': 2.2, 'Dev_SD': -0.5, 'Bull': '18%', 'Base': '12%', 'Bear': '6%'},
        {'Ticker': 'NVDA', 'PE': 50.0, 'FwdPE': 30.0, '2YFwd': 22.0, '5YGrowth': '40%',
         'PEG': 0.75, 'Mean': 1.2, 'Dev_SD': -1.5, 'Bull': '30%', 'Base': '20%', 'Bear': '10%'},
    ]

    def _write(self, content):
        import tempfile
        f = tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False)
        f.write(content)
        f.close()
        self.addCleanup(os.remove, f.name)
        return f.name

    def test_parse_portfolio_file(self):
        from engine.portfolio import parse_portfolio_file
        pos = parse_portfolio_file(self._write("# holdings\nAAPL, 10\nmsft 5\nAAPL, 5\nNVDA;20\nGOOGL\t3\n\n"))
        self.assertEqual(list(pos.keys()), ['AAPL', 'MSFT', 'NVDA', 'GOOGL'])
        self.assertEqual((pos['AAPL'], pos['MSFT'], pos['GOOGL']), (15.0, 5.0, 3.0))
        pos2 = parse_portfolio_file(self._write("VTI, 1,250.5\nBRK.B, 2\n"))
        self.assertEqual(pos2['VTI'], 1250.5)
        self.assertIn('BRK.B', pos2)
        for bad in ("AAPL, 10\nthis is not a position\n", "AAPL, 0\n", "# only comments\n"):
            with self.assertRaises(ValueError):
                parse_portfolio_file(self._write(bad))
        with self.assertRaises(FileNotFoundError):
            parse_portfolio_file('/nonexistent/portfolio.txt')

    def test_compute_weights_by_market_value_desc(self):
        from engine.portfolio import compute_weights
        pos = {'AAPL': 15, 'MSFT': 5, 'NVDA': 20, 'GOOGL': 3, 'NOPX': 100}
        w = compute_weights(pos, {'AAPL': 200, 'MSFT': 420, 'NVDA': 120, 'GOOGL': 170, 'NOPX': None})
        # 3000, 2100, 2400, 510 -> total 8010; unpriced NOPX dropped
        self.assertEqual(list(w.keys()), ['AAPL', 'NVDA', 'MSFT', 'GOOGL'])
        self.assertAlmostEqual(sum(w.values()), 1.0)
        self.assertAlmostEqual(w['AAPL'], 3000 / 8010)
        self.assertNotIn('NOPX', w)
        self.assertEqual(compute_weights({'X': 1}, {}), {})

    def test_weighted_metrics_arithmetic_and_harmonic(self):
        from engine.portfolio import weighted_metrics
        w = {'AAPL': 0.5, 'MSFT': 0.25, 'NVDA': 0.25}
        wm = weighted_metrics(self.ROWS, w)
        self.assertAlmostEqual(wm['PEG'], 0.5 * 2.5 + 0.25 * 2.0 + 0.25 * 0.75)
        self.assertAlmostEqual(wm['Growth'], 0.5 * 10 + 0.25 * 15 + 0.25 * 40)
        self.assertAlmostEqual(wm['Base'], 0.5 * 8 + 0.25 * 12 + 0.25 * 20)
        self.assertAlmostEqual(wm['Dev_SD'], 0.5 * 1.0 + 0.25 * -0.5 + 0.25 * -1.5)
        self.assertAlmostEqual(wm['PE'], 1 / (0.5 / 30 + 0.25 / 35 + 0.25 / 50))
        self.assertAlmostEqual(wm['FwdPE'], 1 / (0.5 / 25 + 0.25 / 30 + 0.25 / 30))
        self.assertAlmostEqual(wm['Std'], 0.5 * 0.5 + 0.25 * 0.4 + 0.25 * 0.3)
        self.assertEqual((wm['MedianPEG'], wm['Positions']), (2.0, 3))
        self.assertAlmostEqual(wm['Coverage'], 1.0)

    def test_weighted_trend_is_trailing_and_skips_missing(self):
        from engine.portfolio import format_weighted_summary, weighted_metrics
        rows = [dict(self.ROWS[0], Trend='8.0%', TrendYears=5), dict(self.ROWS[1], Trend='20.0%', TrendYears=3),
                dict(self.ROWS[2], Trend='N/A', TrendYears=None)]
        wm = weighted_metrics(rows, {'AAPL': 0.5, 'MSFT': 0.25, 'NVDA': 0.25})
        self.assertAlmostEqual(wm['Trend'], (0.5 * 8 + 0.25 * 20) / 0.75)
        self.assertAlmostEqual(wm['Growth'], 0.5 * 10 + 0.25 * 15 + 0.25 * 40)
        text = format_weighted_summary(wm)
        self.assertIn('Weighted 5Y Growth: 18.8% (fwd)', text)
        self.assertIn('Weighted 5Y Trend:  12.0% (trl)', text)
        self.assertIsNone(weighted_metrics(self.ROWS, {'AAPL': 1.0})['Trend'])
        self.assertIn('Weighted 5Y Trend:  N/A% (trl)', format_weighted_summary(weighted_metrics(self.ROWS, {'AAPL': 1.0})))

    def test_weighted_metrics_edge_cases_and_empty(self):
        from engine.portfolio import weighted_metrics, format_weighted_summary
        rows = [dict(self.ROWS[0], PE=0), dict(self.ROWS[1])]
        wm = weighted_metrics(rows, {'AAPL': 0.5, 'MSFT': 0.3, 'GOOGL': 0.2})
        self.assertAlmostEqual(wm['PE'], 35.0)
        self.assertAlmostEqual(wm['Coverage'], 0.8)
        self.assertEqual((wm['Positions'], wm['TotalPositions']), (2, 3))
        self.assertIn('2 of 3 positions have GARP data', format_weighted_summary(wm))
        empty = weighted_metrics([], {})
        self.assertIsNone(empty['PEG'])
        self.assertEqual((empty['IncomeGrade'], empty['CreditRating']), ('N/A', 'NR'))
        summary = format_weighted_summary(empty)
        self.assertIn('N/A', summary)
        self.assertIn('Weighted PEG', summary)

    def test_weighted_grades(self):
        from engine.portfolio import weighted_income_grade, weighted_credit_rating
        w = {'A': 0.5, 'B': 0.5}
        grade, _ = weighted_income_grade(w, {'A': {'grade': 'A++'}, 'B': {'grade': 'B'}})
        self.assertEqual(grade, 'A')  # (8 + 4) / 2 = 6 -> A
        rating, rscore = weighted_credit_rating(w, {'A': {'rating': 'AAA'}, 'B': {'rating': 'BBB'}})
        self.assertEqual((rating, rscore), ('A+', 16))
        self.assertEqual(weighted_income_grade(w, {'A': {'grade': 'N/A'}})[0], 'N/A')

    def test_plot_portfolio_creates_image_without_network(self):
        from graphics.visualizer import LynchPinVisualizer
        from engine.portfolio import weighted_metrics
        import tempfile
        viz = LynchPinVisualizer(output_dir=tempfile.gettempdir())
        w = {'AAPL': 0.5, 'MSFT': 0.25, 'NVDA': 0.25}
        wm = weighted_metrics(self.ROWS, w, {'AAPL': {'grade': 'A'}}, {'AAPL': {'rating': 'AAA'}})
        with patch('graphics.visualizer.yf.download') as dl:
            path = viz.plot_portfolio(w, wm, benchmark_returns=[('QQQ (5.0Y)', 17.0), ('S&P 500 (5.0Y)', 13.0)])
            dl.assert_not_called()
        self.assertTrue(os.path.exists(path))
        self.assertTrue(path.endswith('portfolio_allocation.png'))
        os.remove(path)

    def test_pie_slices_group_small_positions(self):
        from graphics.visualizer import LynchPinVisualizer
        import tempfile
        viz = LynchPinVisualizer(output_dir=tempfile.gettempdir())
        w = {'NVDA': 0.5, 'MSFT': 0.3, 'AAPL': 0.1, 'TSM': 0.03, 'AMD': 0.02,
             'PLTR': 0.02, 'KO': 0.02, 'PEP': 0.01}
        slices = viz._pie_slices(w)
        self.assertEqual([t for t, _ in slices], ['NVDA', 'MSFT', 'AAPL', 'Other (5)'])
        self.assertAlmostEqual(dict(slices)['Other (5)'], 0.10)
        self.assertAlmostEqual(sum(v for _, v in slices), 1.0)
        self.assertEqual([t for t, _ in viz._pie_slices({'A': 0.98, 'B': 0.02})], ['A', 'B'])
        self.assertEqual(len(viz._pie_slices({'A': 0.6, 'B': 0.4})), 2)


# ─── main.py portfolio helpers ───

class TestMainPortfolioHelpers(unittest.TestCase):

    def test_portfolio_cli_helpers(self):
        import argparse
        from main import _extract_price, _sort_positions, _resolve_idx_name
        self.assertEqual(_extract_price({'currentPrice': 101.5, 'regularMarketPrice': 99}), 101.5)
        self.assertEqual(_extract_price({'regularMarketPrice': 99}), 99.0)
        self.assertEqual(_extract_price({'currentPrice': 0, 'previousClose': 50}), 50.0)
        self.assertIsNone(_extract_price({}))
        self.assertIsNone(_extract_price(None))
        df = pd.DataFrame([{'Ticker': 'AAPL*', 'PEG': 2.5}, {'Ticker': 'NVDA', 'PEG': 0.7}, {'Ticker': 'ZZZ', 'PEG': 1.0}])
        out = _sort_positions(df, {'AAPL': 0.3, 'NVDA': 0.6})
        self.assertEqual((list(out['Ticker']), out['Weight'].tolist()), (['NVDA', 'AAPL*', 'ZZZ'], [0.6, 0.3, 0.0]))
        self.assertEqual(_resolve_idx_name(argparse.Namespace(weekly=False, portfolio='pf.txt', src='database/smh.txt')), 'SPY')
        self.assertEqual(_resolve_idx_name(argparse.Namespace(weekly=False, portfolio=None, src='database/smh.txt')), 'SMH')
        self.assertEqual(_resolve_idx_name(argparse.Namespace(weekly=True, portfolio=None, src='database/smh.txt')), 'SPY')

    def test_grok_portfolio_question(self):
        from main import _grok_portfolio_question
        q = _grok_portfolio_question(7)
        self.assertIn('@grok', q)
        self.assertIn('BEST', q)
        self.assertIn('WORST', q)
        self.assertIn('7 positions', q)
        self.assertIn('DISCLAIMER', q)
        # Asks for FinTwit sentiment via X search, not just the thread's numbers
        self.assertIn('search recent X posts', q)
        self.assertIn('FinTwit sentiment alone', q)
        self.assertIn('love most and hate most', q)
        self.assertLess(len(q), 4000)

    def test_portfolio_flag_rejects_top_and_excl_bad(self):
        import sys
        from unittest.mock import patch as _patch
        import main as m
        with _patch.object(sys, 'argv', ['main.py', '--portfolio', 'x.txt', '--top', '3']), \
             _patch('builtins.print') as p:
            m.main()
        self.assertTrue(any('cannot be combined' in str(c) for c in p.call_args_list))

    def test_extract_portfolio_narrative(self):
        from main import _extract_portfolio_narrative
        bulk = ("PORTFOLIO:\n🐂 Bull: Three AAA names and $NVDA carry it.\n\n🐻 Bear: $AAPL is 37%.\n\n"
                "$AAPL:\n🤖: AAPL overview.\n📊 Reverse DCF: math.\n\n$NVDA:\n🤖: NVDA overview.")
        narrative, rest = _extract_portfolio_narrative(bulk)
        self.assertTrue(narrative.startswith('🐂 Bull:'))
        self.assertIn('🐻 Bear: AAPL is 37%.', narrative)   # cashtags stripped
        self.assertNotIn('$', narrative)
        self.assertNotIn('PORTFOLIO:', rest)
        self.assertTrue(rest.startswith('$AAPL:'))
        # Per-ticker regex still finds each block in the remaining text
        import re
        m = re.search(r"^\$NVDA\b:?\s*\n?(.*?)(?=\n\$[A-Z]|\Z)", rest, re.DOTALL | re.MULTILINE)
        self.assertIn('NVDA overview', m.group(1))
        # Absent block → empty narrative, text untouched
        self.assertEqual(_extract_portfolio_narrative("$AAPL:\nx"), ("", "$AAPL:\nx"))

    def test_build_prompt_uses_ticker_briefs_in_portal_layout(self):
        """A ticker with a brief (the portal's data block) is described by it alone, and the sections
        follow the portal's AI overview: company + analysts' target in 🤖, the math first in 📊."""
        from engine.ai_research import LynchPinResearcher
        rows = [{'Ticker': 'AMZN'}, {'Ticker': 'MSFT', 'PE': 25.0, 'FwdPE': 20.0, '2YFwd': 18.0, '5YGrowth': '15.0%',
                                     'PEG': 1.33, 'Mean': 1.5, 'Dev_SD': -0.5, 'Bull': '20%', 'Base': '15%', 'Bear': '8%'}]
        brief = ("$AMZN Amazon.com, Inc., Internet Retail, $2.7T cap\n"
                 "Analysts' target $330.59 (32% upside). Consensus: strong buy.")
        p = LynchPinResearcher.build_prompt(rows, idx_name='MAGS', ticker_briefs={'AMZN': brief})
        self.assertIn("- AMZN:\n" + brief, p)
        self.assertIn('- MSFT: PE 25.0', p)                  # no brief → raw metrics as before
        self.assertIn('STRICT MAX 250 characters', p)
        self.assertIn('Start with what the company does and its moat', p)
        self.assertIn('"Analysts\' target $X (Y% upside)" (or "downside"). Never add today\'s price.', p)
        self.assertIn('never write it as a label ("Assumptions: achievable", "Verdict: ...")', p)
        self.assertIn('📊 Reverse DCF: [Only the math, and start with it: "X% base ROI requires EPS', p)
        self.assertIn('Do not describe the company here; that belongs in 🤖.', " ".join(p.split()))
        # 📊 weighs the forecast against the trailing EPS trend; the brief's verdict and reason stand
        flat = " ".join(p.split())
        self.assertIn('Weigh the growth forecast against the trailing EPS trend: a forecast below the trend is '
                      'backed by history (a bigger base grows slower), one well above it needs a re-acceleration '
                      '(a stretch), and a sharp slowdown from it is a possible thesis break.', flat)
        self.assertIn("gives the verdict on the assumptions and its reason, keep both", flat)
        self.assertIn('(a possible thesis break first)', flat)

    def test_build_prompt_raw_metrics_carry_the_eps_trend(self):
        from engine.ai_research import LynchPinResearcher
        row = {'Ticker': 'MSFT', 'PE': 25.0, 'FwdPE': 20.0, '2YFwd': 18.0, '5YGrowth': '15.0%', 'Trend': '20.0%',
               'TrendYears': 5, 'PEG': 1.33, 'Mean': 1.5, 'Dev_SD': -0.5, 'Bull': '20%', 'Base': '15%', 'Bear': '8%'}
        p = LynchPinResearcher.build_prompt([row])
        self.assertIn('Growth 15.0% (trailing 5Y EPS trend 20.0%/yr), PEG 1.33', p)
        bare = {k: v for k, v in row.items() if k not in ('Trend', 'TrendYears')}  # a row from before the trend
        self.assertIn('Growth 15.0%, PEG 1.33', LynchPinResearcher.build_prompt([bare]))

    def test_build_prompt_portfolio_mode(self):
        from engine.ai_research import LynchPinResearcher
        rows = [{'Ticker': 'AAPL', 'PE': 30, 'FwdPE': 25, '2YFwd': 22, '5YGrowth': '10%', 'PEG': 2.5,
                 'Mean': 2.0, 'Dev_SD': 1.0, 'Bull': '12%', 'Base': '8%', 'Bear': '2%'}]
        p = LynchPinResearcher.build_prompt(rows, portfolio_summary="  Weighted PEG: 1.7")
        self.assertIn('PORTFOLIO', p)
        self.assertIn('Weighted PEG: 1.7', p)
        self.assertNotIn('INDEX: $', p)
        self.assertIn('SENTIMENT:', p)
        self.assertIn('PORTFOLIO:\n🐂 Bull:', p)          # portfolio-level bull/bear requested
        self.assertIn('📊 Reverse DCF', p)                  # per-position format = daily scan format
        self.assertIn('🧪 Stomach Test', p)
        p2 = LynchPinResearcher.build_prompt(rows, idx_name='QQQ')
        self.assertIn('INDEX: $QQQ', p2)
        self.assertNotIn('PORTFOLIO', p2)


# ─── engine/cyclical_roi.py ───

class TestTrailingFreeCashFlow(unittest.TestCase):
    """The figure the AI text, the red flags and the cyclical model use: the statements', never the quote's."""

    from types import SimpleNamespace
    Q = pd.to_datetime(['2026-09-30', '2026-06-30', '2026-03-31', '2025-12-31', '2025-09-30'])

    def _ticker(self, quarterly=None, annual=None, cols=None):
        q = pd.DataFrame(quarterly, index=cols if cols is not None else self.Q).T if quarterly else pd.DataFrame()
        a = pd.DataFrame(annual, index=pd.to_datetime(['2025-12-31', '2024-12-31'])).T if annual else pd.DataFrame()
        return self.SimpleNamespace(quarterly_cashflow=q, cashflow=a)

    def test_sums_the_four_newest_quarters(self):
        from engine.statements import trailing_fcf
        googl = {'Free Cash Flow': [-9.1, -5.9, 10.1, 24.6, 24.5]}
        self.assertAlmostEqual(trailing_fcf(self._ticker(googl)), 19.7)
        shuffled = self._ticker(googl)
        shuffled.quarterly_cashflow = shuffled.quarterly_cashflow.iloc[:, [3, 0, 4, 2, 1]]
        self.assertAlmostEqual(trailing_fcf(shuffled), 19.7)

    def test_a_missing_value_comes_from_operating_cash_flow_less_capex(self):
        from engine.statements import trailing_fcf
        nan = float('nan')
        parts = {'Operating Cash Flow': [40, 40, 40, 40, 40], 'Capital Expenditure': [-10, -10, -10, -10, -10]}
        self.assertEqual(trailing_fcf(self._ticker(parts)), 120)
        self.assertEqual(trailing_fcf(self._ticker(dict(parts, **{'Free Cash Flow': [25, nan, 25, 25, 25]}))), 105)

    @staticmethod
    def _sec(flows):
        """{tag: [(start, end, val)]} as companyfacts lists them."""
        return {tag: {"units": {"USD": [{"start": s, "end": e, "val": v, "filed": e, "form": "10-Q"} for s, e, v in r]}}
                for tag, r in flows.items()}

    def test_a_missing_quarter_is_read_from_the_sec_filings(self):
        from engine.statements import trailing_fcf
        amzn = [-34.8, float('nan'), -18.2, 14.9, 0.4]  # Yahoo has no June quarter
        ytd = lambda now, year, before: [("2026-01-01", "2026-09-30", now), ("2026-07-01", "2026-09-30", 1),
                                         ("2025-01-01", "2025-12-31", year), ("2025-01-01", "2025-09-30", before)]
        t = self._ticker({'Free Cash Flow': amzn}, {'Free Cash Flow': [7.7, 32.9]})
        self.assertIsNone(trailing_fcf(t))   # last year's +7.7 would hide this year's burn
        t._lynch_sec_gaap = self._sec({
            "NetCashProvidedByUsedInOperatingActivities": ytd(113.8, 139.5, 85.1),
            "PaymentsToAcquirePropertyPlantAndEquipment": [("2016-01-01", "2016-12-31", 6.7)],  # a tag no longer filed
            "PaymentsToAcquireProductiveAssets": ytd(175.7, 131.8, 92.3)})
        self.assertAlmostEqual(trailing_fcf(t), 168.2 - 215.2)
        # a company that files the 12 months themselves
        year = lambda v: [("2025-10-01", "2026-09-30", v), ("2026-01-01", "2026-09-30", 1)]
        t._lynch_sec_gaap = self._sec({"NetCashProvidedByUsedInOperatingActivities": year(168.3),
                                       "PaymentsToAcquireProductiveAssets": year(215.2)})
        self.assertAlmostEqual(trailing_fcf(t), 168.3 - 215.2)
        # filings that end before Yahoo's newest quarter, or a year that cannot be put together: no figure
        old = [("2025-01-01", "2025-12-31", 10)]
        for flows in (old, [("2026-01-01", "2026-09-30", 5)]):
            t._lynch_sec_gaap = self._sec({"NetCashProvidedByUsedInOperatingActivities": flows,
                                           "PaymentsToAcquireProductiveAssets": flows})
            self.assertIsNone(trailing_fcf(t))

    def test_the_filings_win_only_while_yahoo_is_a_quarter_behind(self):
        from engine.cyclical_roi import _fcf_margin_now
        from engine.statements import trailing_fcf
        for end, want in (("2026-12-27", 150.0), ("2026-09-27", 80.0)):
            t = self._ticker({'Free Cash Flow': [20.0] * 5})
            t._lynch_sec_gaap = self._sec({"NetCashProvidedByUsedInOperatingActivities": [("2025-12-29", end, 170.0)],
                                           "PaymentsToAcquireProductiveAssets": [("2025-12-29", end, 20.0)]})
            self.assertEqual(trailing_fcf(t), want)
            # the cyclical model divides by Yahoo's revenue, so it keeps Yahoo's quarters
            self.assertAlmostEqual(_fcf_margin_now(self.SimpleNamespace(ticker=t), 400.0), 0.2)

    def test_the_fiscal_year_only_when_nothing_newer_is_reported(self):
        from engine.statements import trailing_fcf
        year = {'Free Cash Flow': [73.3, 72.8]}
        self.assertEqual(trailing_fcf(self._ticker(None, year)), 73.3)
        self.assertEqual(trailing_fcf(self._ticker({'Free Cash Flow': [1, 1]}, year, cols=self.Q[3:])), 73.3)
        self.assertIsNone(trailing_fcf(self._ticker({'Free Cash Flow': [1, 1]}, year, cols=self.Q[:2])))
        # a just-reported quarter with no cash flow yet: the 4 before it
        self.assertEqual(trailing_fcf(self._ticker({'Free Cash Flow': [float('nan'), 1, 1, 1, 1]}, year)), 4)

    def test_no_statements_no_figure(self):
        from engine.statements import trailing_fcf

        class Throttled:
            @property
            def quarterly_cashflow(self):
                raise RuntimeError("429")
        for t in (None, MagicMock(), Throttled(), self._ticker(), self._ticker({'Net Income': [1] * 5})):
            self.assertIsNone(trailing_fcf(t))

    def test_the_cyclical_model_ignores_the_quotes_figure(self):
        from engine.cyclical_roi import _fcf_margin_now
        t = self._ticker({'Free Cash Flow': [20.0] * 5})
        eng = self.SimpleNamespace(info={"freeCashflow": -500.0}, ticker=t, _await_prefetch=MagicMock())
        self.assertAlmostEqual(_fcf_margin_now(eng, 400.0), 0.2)
        eng._await_prefetch.assert_called_once_with(("quarterly_cashflow",))
        self.assertIsNone(_fcf_margin_now(eng, None))
        self.assertIsNone(_fcf_margin_now(self.SimpleNamespace(info=eng.info, ticker=self._ticker()), 400.0))

    def test_row_coalesces_partial_aliases_preserving_column_order(self):
        from engine.statements import REVENUE, row
        nan = float('nan')
        df = pd.DataFrame({
            'Total Revenue': [nan, nan, 100.0, 95.0],
            'Operating Revenue': [120.0, 110.0, 99.0, 94.0],
        }, index=self.Q[:4], dtype=float).T
        r = row(df, *REVENUE)
        self.assertEqual(list(r.index), list(self.Q[:4]))          # descending column order preserved
        self.assertEqual(list(r.values), [120.0, 110.0, 100.0, 95.0])  # preferred wins where non-NaN, fallback fills NaNs

    def test_sec_fcf_works_when_yahoo_is_empty_or_throttled(self):
        from engine.statements import trailing_fcf
        sec = self._sec({"NetCashProvidedByUsedInOperatingActivities": [("2025-10-01", "2026-09-30", 170.0)],
                         "PaymentsToAcquirePropertyPlantAndEquipment": [("2025-10-01", "2026-09-30", 50.0)]})
        empty = self._ticker()
        empty._lynch_sec_gaap = sec
        self.assertAlmostEqual(trailing_fcf(empty), 120.0)

        class ThrottledWithSec:
            _lynch_sec_gaap = sec

            @property
            def quarterly_cashflow(self):
                raise RuntimeError("429")

            @property
            def cashflow(self):
                raise RuntimeError("429")

        self.assertAlmostEqual(trailing_fcf(ThrottledWithSec()), 120.0)

    def test_sec_year_filters_forms_and_ignores_multiyear_spans(self):
        from engine.statements import CAPEX_TAGS, OCF_TAGS, _sec_year
        gaap = {
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
                {"start": "2024-10-01", "end": "2026-09-30", "val": 999.0, "filed": "2026-11-01", "form": "10-K"},  # 2Y span
                {"start": "2025-10-01", "end": "2026-09-30", "val": 500.0, "filed": "2026-11-02", "form": "8-K"},   # non-10Q/K
                {"start": "2025-10-01", "end": "2026-09-30", "val": 170.0, "filed": "2026-11-01", "form": "10-K"},
            ]}},
            "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
                {"start": "2025-10-01", "end": "2026-09-30", "val": 50.0, "filed": "2026-11-01", "form": "10-K/A"},
            ]}},
        }
        self.assertEqual(_sec_year(gaap, OCF_TAGS)[1], 170.0)
        self.assertEqual(_sec_year(gaap, CAPEX_TAGS)[1], 50.0)

    def test_sec_fcf_respects_reporting_currency(self):
        from engine.statements import trailing_fcf
        t = self._ticker()
        t._lynch_sec_gaap = self._sec({
            "NetCashProvidedByUsedInOperatingActivities": [("2025-10-01", "2026-09-30", 170.0)],
            "PaymentsToAcquirePropertyPlantAndEquipment": [("2025-10-01", "2026-09-30", 50.0)],
        })
        self.assertAlmostEqual(trailing_fcf(t, currency="USD"), 120.0)
        self.assertIsNone(trailing_fcf(t, currency="CAD"))  # never return USD figures as CAD
        # Ticker-attached reporting currency (e.g. from LynchPinEngine, used by balance_sheet_grader) also guards SEC units
        t._lynch_fin_currency = "CAD"
        self.assertIsNone(trailing_fcf(t))
        # If SEC has CAD units, matching currency returns them
        t._lynch_sec_gaap = {k: {"units": {"CAD": v["units"]["USD"]}} for k, v in t._lynch_sec_gaap.items()}
        self.assertAlmostEqual(trailing_fcf(t), 120.0)
        self.assertAlmostEqual(trailing_fcf(t, currency="CAD"), 120.0)

    def test_cyclical_fcf_margin_requires_matching_period(self):
        from engine.cyclical_roi import _fcf_margin_now
        from engine.statements import trailing_fcf
        # Yahoo has 5 quarters (2026-09-30 down to 2025-09-30); as_of=2026-06-30 sums the 4 ending 2026-06-30
        t = self._ticker({'Free Cash Flow': [100.0, 20.0, 20.0, 20.0, 20.0]})
        self.assertAlmostEqual(trailing_fcf(t, newest=False, as_of=pd.Timestamp('2026-06-30')), 80.0)
        # Missing June quarter on Yahoo + SEC already a quarter ahead (2026-12-31) vs revenue on 2026-09-30 -> None
        gap = self._ticker({'Free Cash Flow': [-35.0, float('nan'), -18.0, 15.0, 1.0]},
                           {'Free Cash Flow': [50.0, 40.0]})
        gap._lynch_sec_gaap = self._sec({
            "NetCashProvidedByUsedInOperatingActivities": [("2025-12-29", "2026-12-27", 170.0)],
            "PaymentsToAcquireProductiveAssets": [("2025-12-29", "2026-12-27", 20.0)],
        })
        eng = self.SimpleNamespace(info={"financialCurrency": "USD"}, ticker=gap)
        self.assertIsNone(_fcf_margin_now(eng, 400.0, pd.Timestamp('2026-09-30')))
        # When SEC ends on 2026-09-30 (matching revenue), it IS accepted
        gap._lynch_sec_gaap = self._sec({
            "NetCashProvidedByUsedInOperatingActivities": [("2025-10-01", "2026-09-30", 170.0)],
            "PaymentsToAcquireProductiveAssets": [("2025-10-01", "2026-09-30", 50.0)],
        })
        self.assertAlmostEqual(_fcf_margin_now(eng, 400.0, pd.Timestamp('2026-09-30')), 0.3)


class TestCyclicalROI(unittest.TestCase):

    @staticmethod
    def _make_gaap(years, revs, nis, ois, ocfs=None, capexs=None):
        def entries(vals):
            return [
                {"form": "10-K", "start": f"{y}-01-01", "end": f"{y}-12-31",
                 "filed": f"{y + 1}-02-15", "val": v}
                for y, v in zip(years, vals)
            ]
        gaap = {
            "Revenues": {"units": {"USD": entries(revs)}},
            "NetIncomeLoss": {"units": {"USD": entries(nis)}},
            "OperatingIncomeLoss": {"units": {"USD": entries(ois)}},
        }
        if ocfs is not None:
            gaap["NetCashProvidedByUsedInOperatingActivities"] = {"units": {"USD": entries(ocfs)}}
        if capexs is not None:
            gaap["PaymentsToAcquirePropertyPlantAndEquipment"] = {"units": {"USD": entries(capexs)}}
        return gaap

    @staticmethod
    def _peg_proj(price=700.0, eps=80.0, growth=28.0, mean=0.5, curr=0.35, sd=0.15, div=0.0):
        from engine.lynch_pin_core import _eps_multiple, _growth_decay, _scenario_pegs
        em = _eps_multiple(growth)
        tg = growth ** _growth_decay(growth)
        pegs = dict(zip(("bull", "base", "bear"), _scenario_pegs(growth, mean, curr, sd)))
        roi = {k: (((p * tg * eps * em / price) ** 0.2) - 1) * 100 + div for k, p in pegs.items()}
        return {"price": price, "growth_pct": growth, "base_eps": eps, "eps_multiple": em,
                "terminal_growth": tg, "pegs": pegs, "roi": roi, "div_yield": div}

    def test_compounder_and_guardrails_stay_pure_peg(self):
        from engine.cyclical_roi import compute_cycle_profile, format_cycle_badge, format_regime
        yrs = list(range(2016, 2026))
        # Steady compounder (MSFT-like): consistent ~35-42% op margin, rising revenue
        revs = [100e9 * (1.13 ** i) for i in range(10)]
        ois = [r * (0.36 + 0.008 * i) for i, r in enumerate(revs)]
        nis = [r * (0.30 + 0.006 * i) for i, r in enumerate(revs)]
        gaap = self._make_gaap(yrs, revs, nis, ois)
        c = compute_cycle_profile(gaap, {"sector": "Technology"}, revs[-1] * 1.13, 0.36)
        self.assertEqual(c["n_yrs"], 10)
        self.assertEqual(c["w_cyc"], 0.0)
        self.assertEqual(c["regime"], "compounder")
        self.assertIsNone(format_cycle_badge(c))

        # Cyclical history but Financial Services / Real Estate → excluded
        cyc_revs = [20e9, 30e9, 23e9, 21e9, 28e9, 31e9, 16e9, 25e9, 37e9, 50e9]
        cyc_ois = [6e9, 15e9, 7e9, 3e9, 6e9, 9e9, -5e9, 2e9, 10e9, 20e9]
        cyc_nis = [5e9, 14e9, 6e9, 2.5e9, 5.5e9, 8e9, -5.8e9, 1e9, 8.5e9, 17e9]
        cyc_gaap = self._make_gaap(yrs, cyc_revs, cyc_nis, cyc_ois)
        for sec, exp_reg in (("Financial Services", "financial"), ("Real Estate", "real_estate")):
            c_sec = compute_cycle_profile(cyc_gaap, {"sector": sec}, 140e9, 0.60)
            self.assertEqual((c_sec["w_cyc"], c_sec["regime"]), (0.0, exp_reg))

        # Short history (<6Y) → excluded, and labelled as that rather than as a compounder
        short_gaap = self._make_gaap(yrs[-4:], cyc_revs[-4:], cyc_nis[-4:], cyc_ois[-4:])
        for sym in (None, "ARM"):  # ARM: no product market lists it
            c_short = compute_cycle_profile(short_gaap, {"sector": "Technology"}, 140e9, 0.60, symbol=sym)
            self.assertEqual((c_short["w_cyc"], c_short["regime"], c_short["n_yrs"]), (0.0, "short_history", 4))
        self.assertEqual(format_regime(c_short), "SHORT HISTORY")
        self.assertIsNone(format_cycle_badge(c_short))
        # 10 years but no usable forecast says nothing about its history
        self.assertEqual(compute_cycle_profile(gaap, {"sector": "Technology"}, None, None)["regime"], "compounder")

        # Young IPO scaling from early startup losses (PLTR-like: never collapsed after turning profitable)
        ipo_yrs = list(range(2020, 2026))
        ipo_revs = [1.1e9, 1.5e9, 1.9e9, 2.2e9, 2.9e9, 4.0e9]
        ipo_ois = [-1.2e9, -0.4e9, -0.16e9, 0.12e9, 0.31e9, 0.90e9]
        ipo_nis = [-1.1e9, -0.5e9, -0.37e9, 0.21e9, 0.46e9, 1.10e9]
        ipo_gaap = self._make_gaap(ipo_yrs, ipo_revs, ipo_nis, ipo_ois)
        c_ipo = compute_cycle_profile(ipo_gaap, {"sector": "Technology"}, 5.8e9, 0.35)
        self.assertEqual(c_ipo["n_yrs"], 6)
        self.assertEqual(c_ipo["w_cyc"], 0.0)

        # Uninterrupted revenue growth + capex/mark-to-market dip (AMZN-like: 0 rev drops, 1 GAAP loss, big op drop)
        amzn_revs = [136e9, 178e9, 233e9, 281e9, 386e9, 470e9, 514e9, 575e9, 638e9, 710e9]
        amzn_ois = [4.2e9, 4.1e9, 12.4e9, 14.5e9, 22.9e9, 24.9e9, 12.2e9, 37.0e9, 68.6e9, 85.0e9]
        amzn_nis = [2.4e9, 3.0e9, 10.1e9, 11.6e9, 21.3e9, 33.4e9, -2.7e9, 30.4e9, 59.2e9, 75.0e9]
        c_amzn = compute_cycle_profile(self._make_gaap(yrs, amzn_revs, amzn_nis, amzn_ois),
                                       {"sector": "Consumer Cyclical"}, 790e9, 0.12)
        self.assertEqual((c_amzn["w_cyc"], c_amzn["regime"]), (0.0, "compounder"))

        # SaaS scaling from low to high margins (CRM/NOW-like: 0 rev drops, steady sustained margin ramp)
        crm_revs = [8.4e9, 10.5e9, 13.3e9, 17.1e9, 21.3e9, 26.5e9, 31.4e9, 34.9e9, 37.9e9, 41.5e9]
        crm_ois = [0.1e9, 0.5e9, 0.5e9, 0.3e9, 0.5e9, 0.5e9, 1.0e9, 5.0e9, 7.2e9, 9.5e9]
        crm_nis = [0.3e9, 0.4e9, 1.1e9, 0.1e9, 4.1e9, 1.4e9, 0.2e9, 4.1e9, 6.2e9, 8.8e9]
        c_crm = compute_cycle_profile(self._make_gaap(yrs, crm_revs, crm_nis, crm_ois),
                                      {"sector": "Technology"}, 46e9, 0.26)
        self.assertEqual((c_crm["w_cyc"], c_crm["regime"]), (0.0, "compounder"))

        # Single COVID-like revenue shock without a revenue boom (DIS/SBUX-like: 1 rev drop, rev_vs_trend ~ 1.0)
        dis_revs = [55e9, 55e9, 59e9, 70e9, 65e9, 67e9, 83e9, 89e9, 91e9, 95e9]
        dis_ois = [14e9, 14e9, 15e9, 12e9, 3.8e9, 3.7e9, 6.8e9, 9.0e9, 11.5e9, 13.0e9]
        dis_nis = [9.4e9, 9.0e9, 12.6e9, 11.1e9, -2.9e9, 2.0e9, 3.1e9, 2.4e9, 5.0e9, 9.0e9]
        c_dis = compute_cycle_profile(self._make_gaap(yrs, dis_revs, dis_nis, dis_ois),
                                      {"sector": "Communication Services"}, 98e9, 0.12)
        self.assertEqual((c_dis["w_cyc"], c_dis["regime"]), (0.0, "compounder"))

        # Structural inflection (NVDA-like: 1 rev drop, severe op-margin bust, AND >1.8x rev boom + high margin)
        nvda_revs = [6.9e9, 9.7e9, 11.7e9, 10.9e9, 16.7e9, 26.9e9, 27.0e9, 60.9e9, 130e9, 210e9]
        nvda_ois = [1.9e9, 3.2e9, 3.8e9, 2.8e9, 4.5e9, 10.0e9, 4.2e9, 33.0e9, 81.5e9, 135e9]
        nvda_nis = [1.7e9, 3.0e9, 4.1e9, 2.8e9, 4.3e9, 9.8e9, 4.4e9, 29.8e9, 72.9e9, 115e9]
        c_nvda = compute_cycle_profile(self._make_gaap(yrs, nvda_revs, nvda_nis, nvda_ois),
                                       {"sector": "Technology"}, 420e9, 0.55)
        self.assertEqual((c_nvda["regime"], c_nvda["phase"]), ("inflection", "elevated"))
        self.assertGreaterEqual(c_nvda["w_cyc"], 0.35)

    def test_peak_and_trough_cyclical_normalization_and_endogenous_buybacks(self):
        from types import SimpleNamespace
        from engine.cyclical_roi import (
            apply_cyclical_adjustment, compute_cycle_profile,
            describe_cyclical_base_math, format_cycle_badge, weighted_roi,
        )
        yrs = list(range(2016, 2026))
        revs = [20e9, 30e9, 23e9, 21e9, 28e9, 31e9, 16e9, 25e9, 37e9, 50e9]
        ois = [6e9, 15e9, 7e9, 3e9, 6e9, 9e9, -5e9, 2e9, 10e9, 20e9]
        nis = [5e9, 14e9, 6e9, 2.5e9, 5.5e9, 8e9, -5.8e9, 1e9, 8.5e9, 17e9]
        ocfs = [8e9, 17e9, 11e9, 8e9, 12e9, 15e9, 2e9, 9e9, 17e9, 28e9]
        capexs = [5e9, 9e9, 9e9, 8e9, 10e9, 12e9, 7e9, 8e9, 13e9, 16e9]
        gaap = self._make_gaap(yrs, revs, nis, ois, ocfs, capexs)

        # Peak boom (MU-like): NTM rev 150B (~4x trend), NTM margin 60% vs ~19% 10Y median
        eng = SimpleNamespace(
            info={"sector": "Technology", "sharesOutstanding": 1.13e9, "marketCap": 800e9,
                  "nextFiscalYearEnd": 4102444800.0},
            _companyfacts_cache={"facts": {"us-gaap": gaap}},
            _pe_history=pd.Series([12.0, 14.0, 16.0, 18.0, 15.0]),
            ticker=SimpleNamespace(
                revenue_estimate=pd.DataFrame({"avg": [150e9, 165e9]}, index=["0y", "+1y"]),
                income_stmt=pd.DataFrame(), cashflow=pd.DataFrame(),
                quarterly_income_stmt=pd.DataFrame(), quarterly_cashflow=pd.DataFrame(),
            ),
        )
        peg = self._peg_proj(price=700.0, eps=80.0, growth=28.0)
        res = apply_cyclical_adjustment(eng, peg)
        cyc = res["cycle"]
        self.assertGreater(cyc["w_cyc"], 0.75)
        self.assertEqual((cyc["regime"], cyc["phase"]), ("cyclical", "peak"))
        self.assertEqual(format_cycle_badge(cyc), "Cyclical · Peak")
        self.assertEqual(set(res["presets"]), {"blended", "midcycle", "peg"})
        sc = res["scenarios"]
        self.assertLess(sc["bear"]["rev_growth"], 0)
        self.assertLess(sc["bear"]["eps_growth"], 0)
        self.assertTrue(-10.0 <= sc["base"]["shares"] < 0.0)  # FCF-funded buybacks capped at -10%/yr
        self.assertLess(sc["bull"]["pe"], sc["base"]["pe"])   # inverse-margin P/E at peak
        self.assertAlmostEqual(res["weighted_roi"], weighted_roi(res["roi"], 0.0), places=6)
        txt = describe_cyclical_base_math(res["roi"]["base"], 700.0 / 80.0, 0.0, cyc, sc["base"])
        self.assertIn("Cyclical · Peak normalized model", txt)
        self.assertIn("share buybacks", txt)

        # Trough phase: low revenue & compressed margin → phase == 'trough' and margins recover upward
        c_trough = compute_cycle_profile(gaap, {"sector": "Technology"}, 18e9, 0.04)
        self.assertEqual(c_trough["phase"], "trough")
        self.assertGreater(c_trough["w_cyc"], 0.5)

    def _memory_market(self):
        """Fake SEC filings for the memory market: MU, WDC and STX with 10 years, SNDK with its last 4."""
        yrs = list(range(2016, 2026))
        shape = [0.8, 1.2, 1.1, 0.8, 0.9, 1.1, 1.2, 0.6, 0.8, 1.5]
        margin = [0.05, 0.25, 0.20, 0.03, 0.10, 0.18, 0.12, -0.20, 0.04, 0.30]
        facts = {}
        for sym, size, n in (("MU", 30e9, 10), ("WDC", 15e9, 10), ("STX", 10e9, 10), ("SNDK", 8e9, 4)):
            revs = [size * k for k in shape][-n:]
            nis = [r * m for r, m in zip(revs, margin[-n:])]
            facts[sym] = self._make_gaap(yrs[-n:], revs, nis, [v * 1.2 for v in nis], [v * 1.3 for v in nis],
                                         [r * 0.05 for r in revs])
        return facts

    def test_young_company_borrows_its_product_markets_cycle(self):
        from engine import product_market
        from engine.cyclical_roi import (compute_cycle_profile, describe_cyclical_base_math, format_cycle_badge,
                                         format_regime)
        from engine.lynch_pin_core import LynchPinEngine
        facts, asked = self._memory_market(), []

        def fetch(cik):
            asked.append(cik)
            if cik not in facts:
                raise ValueError("no filings")
            return {"facts": {"us-gaap": facts[cik]}}

        tech = {"sector": "Technology"}
        with patch.object(LynchPinEngine, "_get_cik", staticmethod(lambda s: s)), \
                patch.object(LynchPinEngine, "_fetch_companyfacts_raw", staticmethod(fetch)), \
                patch.dict(product_market._CACHE, clear=True):
            c = compute_cycle_profile(facts["SNDK"], tech, 40e9, 0.60, symbol="SNDK")
            self.assertEqual((c["regime"], c["phase"], c["n_yrs"]), ("cyclical", "peak", 4))
            self.assertEqual((c["market"], c["market_peers"]), ("memory", ["MU", "STX", "WDC"]))
            self.assertGreater(c["w_cyc"], 0.5)
            # Normal revenue: about its size (8B), not the average of a glut and a boom
            self.assertAlmostEqual(c["rev_trend_now"] / 8e9, 1.0, delta=0.15)
            self.assertAlmostEqual(c["rev_vs_trend"], 40e9 / c["rev_trend_now"], places=1)
            self.assertLess(c["m_10y"], 0.15)
            self.assertEqual((format_regime(c), format_cycle_badge(c)), ("CYCLICAL", "Cyclical · Peak"))
            txt = describe_cyclical_base_math(20.0, 3.0, 0.0, c,
                                              {"rev_growth": -7, "eps_growth": -8, "net_margin": 39, "shares": -6, "pe": 14})
            self.assertIn("memory market median", txt)
            self.assertIn("its normal level", txt)
            self.assertNotIn("10Y", txt)

            # The others are downloaded once a day, and SKHY (no US filings) is asked again
            asked.clear()
            compute_cycle_profile(facts["SNDK"], tech, 40e9, 0.60, symbol="SNDK")
            self.assertEqual(set(asked), {"SKHY"})

            # A long history of its own always wins, without a download
            asked.clear()
            own = compute_cycle_profile(facts["MU"], tech, 150e9, 0.60, symbol="MU")
            self.assertEqual((own["regime"], own["n_yrs"], "market" in own, asked), ("cyclical", 10, False, []))

            # At its normal level there is nothing to normalize
            level = compute_cycle_profile(facts["SNDK"], tech, c["rev_trend_now"], c["m_10y"], symbol="SNDK")
            self.assertEqual((level["regime"], level["w_cyc"]), ("short_history", 0.0))

        # SEC unreachable: under MIN_PEERS histories, so no market and no crash
        with patch.object(LynchPinEngine, "_get_cik", staticmethod(lambda s: s)), \
                patch.object(LynchPinEngine, "_fetch_companyfacts_raw", side_effect=OSError("down")), \
                patch.dict(product_market._CACHE, clear=True):
            self.assertIsNone(product_market.market_cycle("SNDK"))
            c = compute_cycle_profile(facts["SNDK"], tech, 40e9, 0.60, symbol="SNDK")
            self.assertEqual((c["regime"], c["w_cyc"]), ("short_history", 0.0))
        self.assertIsNone(product_market.market_cycle("MSFT"))

    def test_net_income_gap_filled_from_the_common_stock_tag(self):
        # BKNG files no NetIncomeLoss after 2015, PAYX none for 2016-21
        from engine.cyclical_roi import compute_cycle_profile
        yrs = list(range(2016, 2026))
        revs = [10e9 * 1.1 ** i for i in range(10)]
        nis = [r * 0.25 for r in revs]
        gaap = self._make_gaap(yrs, revs, nis, [r * 0.33 for r in revs])
        gaap["NetIncomeLossAvailableToCommonStockholdersBasic"] = gaap.pop("NetIncomeLoss")
        c = compute_cycle_profile(gaap, {"sector": "Consumer Cyclical"}, revs[-1] * 1.1, 0.26)
        self.assertEqual((c["n_yrs"], c["regime"]), (10, "compounder"))

    def test_ai_research_build_dataset_uses_cyclical_base_math(self):
        from engine.ai_research import LynchPinResearcher
        row = {
            "Ticker": "MU", "PE": 18.0, "FwdPE": 8.5, "2YFwd": 7.0, "5YGrowth": "28.0%",
            "PEG": 0.30, "Mean": 0.25, "Dev_SD": 0.5, "Bull": "32.0%", "Base": "21.0%", "Bear": "-4.0%",
            "Cycle": {
                "regime": "cyclical", "phase": "peak", "w_cyc": 0.91, "m_10y": 0.14, "m_ntm": 0.64,
                "rev_vs_trend": 5.3,
                "base_sc": {"rev_growth": -6.6, "eps_growth": -8.0, "net_margin": 39.0, "shares": -6.4, "pe": 15.7},
            },
        }
        ds = LynchPinResearcher.build_dataset([row])
        self.assertIn("Cyclical · Peak normalized model", ds)
        self.assertIn("net margin normalizing to 39.0%", ds)
        self.assertNotIn("compounds at 28.0%", ds)


if __name__ == '__main__':
    unittest.main()
