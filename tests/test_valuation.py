from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

import valuation


class ValuationTests(unittest.TestCase):
    def row(self, **kw):
        return valuation.normalize_observation({'entity_type': 'index', 'entity_id': 'TEST_INDEX',
            'as_of': '2026-11-16', 'metric': 'pe_ttm', 'value': '10', 'source': 'test-fixture',
            'basis': 'aggregate_ttm', 'frequency': 'daily', 'currency': 'CNY', **kw})

    def test_percentile_uses_same_source_basis_window_and_no_future_data(self):
        rows = [self.row(as_of=(date(2026, 11, 16) - timedelta(days=i)).isoformat(), value=str(10-i/10)) for i in range(60)]
        rows += [self.row(as_of='2026-10-01', source='other', value='999'), self.row(as_of='2026-09-01', basis='static', value='999')]
        result = valuation.metric_summary(rows, 'index', 'TEST_INDEX', 'pe_ttm', '2026-11-16')
        self.assertEqual(result['samples'], 60)
        self.assertAlmostEqual(result['percentile'], 59.5/60*100)
        earlier = valuation.metric_summary(rows, 'index', 'TEST_INDEX', 'pe_ttm', '2026-10-20', minimum=60)
        self.assertIsNone(earlier['percentile'])

    def test_negative_pe_missing_samples_and_wrong_metric_are_not_buy_signals(self):
        result = valuation.metric_summary([self.row(value='-3')], 'index', 'TEST_INDEX', 'pe_ttm', '2026-11-16')
        self.assertIsNone(result['percentile'])
        self.assertIn('亏损', result['status'])
        with self.assertRaisesRegex(ValueError, '主体类型'):
            self.row(entity_type='etf', entity_id='SH512890', metric='index_dividend_yield')
        with self.assertRaisesRegex(ValueError, '来源'):
            self.row(source='')

    def test_import_is_idempotent_and_corrections_preserve_source_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'valuation.jsonl'
            first = self.row()
            valuation.append_observations(path, [first])
            self.assertFalse(path.exists())
            valuation.append_observations(path, [first], apply=True)
            original = path.read_bytes()
            self.assertEqual(valuation.append_observations(path, [first], apply=True)['新增或修订'], 0)
            valuation.append_observations(path, [self.row(value='11')], apply=True)
            valuation.append_observations(path, [first], apply=True)
            self.assertTrue(path.read_bytes().startswith(original))
            self.assertEqual(len(valuation.load_lines(path)), 3)

    def test_premium_requires_same_day_closing_price_and_nav(self):
        config = {'cash': 0, 'positions': [{'exchange': 'SH', 'code': '512890', 'shares': 0, 'index_id': 'TEST_INDEX'}]}
        def quote(metric, value, **kw):
            return self.row(entity_type='etf', entity_id='SH512890', metric=metric, value=value, **kw)
        price = quote('price', '2.02', basis='close')
        nav = quote('unit_nav', '2', basis='unit_nav', as_of='2026-11-13')
        result = valuation.build_report(config, [price, nav], [], '2026-11-16')
        self.assertIsNone(result['参考标的'][0]['同日收盘溢折价%'])
        nav['as_of'] = '2026-11-16'
        result = valuation.build_report(config, [price, nav], [], '2026-11-16')
        self.assertEqual(result['参考标的'][0]['同日收盘溢折价%'], Decimal('1'))

    def test_partial_holdings_disclose_coverage_and_report_overlap_lower_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'holdings.jsonl'
            rows = [{'etf': etf, 'as_of': '2026-09-30', 'kind': 'holding', 'holding_id': 'TEST_STOCK',
                     'weight_pct': weight, 'source': 'quarterly-fixture'} for etf, weight in [('SH512890', '10'), ('SH515180', '20')]]
            valuation.import_holdings(path, rows, apply=True)
            result = valuation.overlap_report(valuation.load_lines(path), {'SH512890', 'SH515180'}, '2026-11-16')
            self.assertEqual(result['成分重合'][0]['重合权重下限%'], Decimal('10'))
            self.assertEqual(result['成分重合'][0]['披露覆盖率%'], ['10', '20'])
            with self.assertRaisesRegex(ValueError, '重复'):
                valuation.import_holdings(path, rows + [rows[0]], apply=True)

    def test_reference_group_is_configurable_without_changing_source(self):
        config = {'cash': 0, 'positions': [{'exchange': 'SH', 'code': '512890', 'shares': 0, 'reference': False},
                    {'exchange': 'SH', 'code': '510300', 'shares': 0, 'reference': True, 'index_id': 'TEST_INDEX'}]}
        result = valuation.build_report(config, [self.row()], [], '2026-11-16')
        self.assertEqual([r['ETF'] for r in result['参考标的']], ['SH510300'])

    def test_monthly_samples_and_bid_ask_timestamps_are_not_mixed(self):
        rows = [self.row(as_of=day, frequency='monthly') for day in ('2026-10-01', '2026-10-31', '2026-11-16')]
        result = valuation.metric_summary(rows, 'index', 'TEST_INDEX', 'pe_ttm', '2026-11-16', minimum=3)
        self.assertEqual(result['samples'], 2)
        self.assertIsNone(result['percentile'])
        config = {'positions': [{'exchange': 'SH', 'code': '512890', 'shares': 0}]}
        quotes = [self.row(entity_type='etf', entity_id='SH512890', metric=metric, value=value, basis='intraday', observed_at=stamp)
                  for metric, value, stamp in [('bid', '2', '2026-11-16T10:00:00+08:00'), ('ask', '2.01', '2026-11-16T10:00:01+08:00')]]
        result = valuation.build_report(config, quotes, [], '2026-11-16')
        self.assertIsNone(result['参考标的'][0]['同一时点买卖价差%'])


if __name__ == '__main__':
    unittest.main()
