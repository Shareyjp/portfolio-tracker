from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from rich.console import Console
import account_config
import backfill_market
import market_calendar
import pt
import record_store
import record_tools


class AccountSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.raw = {'cash': 1000, 'positions': [{'exchange': 'SH', 'code': '512890', 'shares': 1000, 'cost': 1}]}
        self.path = self.root / 'portfolio.json'
        self.path.write_text(json.dumps(self.raw))
        self.now = datetime(2026, 11, 16, 16, tzinfo=ZoneInfo('Asia/Shanghai'))

    def test_missing_quotes_never_become_zero_assets_or_fake_weights(self):
        cfg = account_config.validate_config(self.raw)
        complete = pt.compute_snapshot(cfg, {'SH512890': {'price': 2}})
        self.assertEqual(complete['total_value'], 3000)
        for invalid in (None, 0, -1, float('nan'), float('inf')):
            with self.subTest(invalid=invalid):
                missing = pt.compute_snapshot(cfg, {'SH512890': {'price': invalid}})
                self.assertIsNone(missing['total_value'])
                self.assertEqual(missing['known_total_value'], 1000)
                self.assertIsNone(missing['rows'][0]['weight'])
                self.assertIsNone(missing['rows'][0]['position_value'])
                Console(file=io.StringIO()).print(pt.render_table(missing))
        cfg.off_positions.append(pt.OffPosition('002834', 100))
        pt.attach_off_snapshot(missing, cfg, {})
        self.assertIsNone(missing['off_total_value'])

    def test_partial_source_is_reported_and_partial_pnl_is_not_total_pnl(self):
        positions = [pt.Position('SH', '512890', 1000, 1), pt.Position('SH', '515180', 1000, 1)]
        quotes = {'SH512890': {'price': 2, 'preclose': 1.9}}
        with patch.object(pt, 'fetch_quotes_eastmoney', return_value=quotes), patch.object(pt, 'fetch_quotes_tencent', return_value={}):
            result, error = pt.fetch_quotes(positions, 'auto')
        self.assertIn('SH515180', error)
        snapshot = pt.compute_snapshot(pt.PortfolioConfig(1000, positions, []), result)
        self.assertIsNone(snapshot['total_pnl'])
        self.assertIsNone(snapshot['day_pnl'])

    def test_invalid_configuration_and_duplicate_holdings_are_rejected(self):
        for field, invalid in [('cash', 'nan'), ('cash', -1), ('cash', True)]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                account_config.validate_config({**self.raw, field: invalid})
        with self.assertRaisesRegex(ValueError, '重复'):
            account_config.validate_config({**self.raw, 'positions': self.raw['positions'] * 2})
        self.assertEqual(account_config.validate_config({'cash': 1000}).cash, 1000)

    def test_calendar_uses_observed_sessions_and_never_guesses_holidays(self):
        now = self.now.replace(month=10, day=1)
        path = self.root / 'calendar.json'
        day = market_calendar.latest_completed_day(now, cache_path=path, fetcher=lambda: ([('2026-09-30', 1)], None))
        self.assertEqual(day, '2026-09-30')
        with self.assertRaisesRegex(ValueError, '无法确认'):
            market_calendar.latest_completed_day(now, cache_path=path, fetcher=lambda: ([], 'offline'))

    def close(self, quote, *, day='2026-11-16', now=None):
        output = self.root / 'daily.jsonl'
        args = pt.build_parser().parse_args(['close', '--config', str(self.path), '--out', str(output), '--no-ma', '--quiet'])
        with patch.object(pt, '_now_cn', return_value=now or self.now), patch.object(market_calendar, 'latest_completed_day', return_value=day), patch.object(pt, 'fetch_quotes', return_value=(quote, None)):
            return pt.cmd_close(args), output

    def test_missing_or_stale_quotes_block_close_and_leave_account_intact(self):
        original = self.path.read_bytes()
        for quote in ({}, {'SH512890': {'price': 2}}, {'SH512890': {'price': 2, 'quote_time': '2026-11-13T15:00:00+08:00'}}):
            code, output = self.close(quote)
            self.assertEqual(code, 2)
            self.assertFalse(output.exists())
        self.assertEqual(self.path.read_bytes(), original)

    def test_holiday_close_never_writes_friday_quotes_as_holiday_account(self):
        code, output = self.close({'SH512890': {'price': 2}}, day='2026-09-30', now=self.now.replace(month=10, day=1))
        self.assertEqual(code, 0)
        self.assertFalse(output.exists())

    def test_close_estimates_fund_purchase_once_and_preserves_pending_correction(self):
        self.raw['off_positions'] = [{'code': '002834', 'shares': 100, 'cost': 1, 'daily_add': 100}]
        self.path.write_text(json.dumps(self.raw))
        with patch.object(pt, 'fetch_off_quotes', return_value=({'OF002834': {'price': 1, 'price_source': 'estimate'}}, None)), patch.object(pt, '_compute_off_mas', return_value=({}, [])), patch.object(pt, '_fetch_off_nav_history', return_value=([], 'offline')):
            for _ in range(2):
                code, output = self.close({'SH512890': {'price': 2, 'quote_time': '2026-11-16T15:00:00+08:00'}})
                self.assertEqual(code, 0)
        updated = json.loads(self.path.read_text())['off_positions'][0]
        self.assertEqual(updated['shares'], 200)
        self.assertEqual(updated['_auto_add_history'][0]['status'], 'pending')
        self.assertEqual(len(record_store.read_entries(output)[0]), 1)

    def test_backfill_finds_interior_gap(self):
        path = self.root / 'daily.jsonl'
        for day in ('2026-11-12', '2026-11-16'):
            record_store.append_record(path, {'trade_date': day, 'rows': []})
        from test_backfill_market import history_through
        hist = history_through('2026-11-16')
        with patch('sys.argv', ['backfill_market.py', '--config', str(self.path), '--file', str(path)]), patch.object(pt, '_now_cn', return_value=self.now), patch.object(backfill_market, 'fetch_history', return_value=(hist, 'test')):
            self.assertEqual(backfill_market.main(), 0)
        self.assertEqual([r['trade_date'] for r in record_store.load_records(path)], ['2026-11-12', '2026-11-13', '2026-11-16'])

    def test_accounts_cannot_share_a_log(self):
        path = self.root / 'daily.jsonl'
        record_store.append_record(path, {'trade_date': '2026-11-16', 'rows': [], 'account_id': 'a'})
        with self.assertRaisesRegex(ValueError, '其他账户'):
            record_store.append_record(path, {'trade_date': '2026-11-16', 'rows': [], 'account_id': 'b'}, force=True)
        self.assertEqual(str(account_config.data_path('data/daily.jsonl', 'b')), 'data/accounts/b/daily.jsonl')

    def test_tencent_preserves_quote_date_and_normalizes_turnover(self):
        fields = [''] * 40
        for i, value in {1: '示例', 3: '2', 4: '1.9', 6: '100', 30: '20261116150000', 31: '0.1', 32: '5.26', 37: '1.2'}.items():
            fields[i] = value
        response = Mock(text='v_sh512890="' + '~'.join(fields) + '";')
        with patch.object(pt.requests, 'get', return_value=response):
            quote = pt.fetch_quotes_tencent([pt.Position('SH', '512890', 1)])['SH512890']
        self.assertEqual(quote['amount'], 12000)
        self.assertEqual(quote['quote_time'], '2026-11-16T15:00:00+08:00')

    def test_close_rejects_intraday_and_concurrent_account_edit(self):
        quote = {'SH512890': {'price': 2, 'quote_time': '2026-11-16T11:30:00+08:00'}}
        code, output = self.close(quote)
        self.assertEqual(code, 2)
        self.assertFalse(output.exists())
        quote['SH512890']['quote_time'] = '2026-11-16T15:00:00+08:00'
        args = pt.build_parser().parse_args(['close', '--config', str(self.path), '--out', str(output), '--no-ma', '--quiet'])
        def fetch(*a, **kw):
            self.path.write_text(json.dumps({**self.raw, 'cash': 123}))
            return quote, None
        with patch.object(pt, '_now_cn', return_value=self.now), patch.object(market_calendar, 'latest_completed_day', return_value='2026-11-16'), patch.object(pt, 'fetch_quotes', side_effect=fetch):
            self.assertEqual(pt.cmd_close(args), 2)
        self.assertFalse(output.exists())
        self.assertEqual(json.loads(self.path.read_text())['cash'], 123)

    def test_named_account_cash_override_and_report_share_config_relative_path(self):
        self.raw['account_id'] = 'demo'
        self.path.write_text(json.dumps(self.raw))
        args = pt.build_parser().parse_args(['close', '--config', str(self.path), '--cash', '500', '--no-ma', '--quiet'])
        quote = {'SH512890': {'price': 2, 'quote_time': '2026-11-16T15:00:00+08:00'}}
        with patch.object(pt, '_now_cn', return_value=self.now), patch.object(market_calendar, 'latest_completed_day', return_value='2026-11-16'), patch.object(pt, 'fetch_quotes', return_value=(quote, None)):
            self.assertEqual(pt.cmd_close(args), 0)
        path = self.root / 'data/accounts/demo/daily.jsonl'
        record = record_store.load_records(path)[0]
        self.assertEqual((record['account_id'], record['cash']), ('demo', 500))
        self.assertFalse((self.root / 'data/daily.jsonl').exists())
        self.assertEqual(record_tools.report(Path(__file__).resolve().parents[1], self.path), 0)
        audit = json.loads((self.root / 'reports/demo/audit.json').read_text())
        self.assertEqual(audit['raw_records'], 1)
        args.cash = float('nan')
        self.assertEqual(pt.cmd_close(args), 2)

    def test_confirmed_nav_revision_uses_original_historical_shares(self):
        record = {'trade_date': '2026-11-13', 'ts': '2026-11-13T16:00:00+08:00',
                  'cash': 1000, 'total_value': 1000, 'rows': [],
                  'off_rows': [{'symbol': 'OF002834', 'shares': 10, 'cost': 1, 'price': 1.5,
                                'price_source': 'estimate', 'estimate_time': 'old', 'position_value': 15}],
                  'missing_nav_symbols': ['OF002834']}
        path = self.root / 'daily.jsonl'
        record_store.append_record(path, record)
        before = path.read_bytes()
        histories = {'OF002834': [('2026-11-12', 1.9), ('2026-11-13', 2)]}
        updates = backfill_market.repair_account_nav([record], histories, self.now.isoformat())
        backfill_market.write_records(path, before, [], updates)
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertEqual(len(record_store.read_entries(path)[0]), 2)
        updated = record_store.load_records(path)[0]
        self.assertEqual(updated['off_rows'][0]['shares'], 10)
        self.assertEqual(updated['off_total_value'], 20)
        self.assertEqual(updated['off_rows'][0]['price_source'], 'nav_history')
        self.assertIsNone(updated['off_rows'][0]['estimate_time'])
        self.assertEqual(updated['missing_nav_symbols'], [])
        self.assertEqual(backfill_market.repair_account_nav([updated], histories, self.now.isoformat()), {})


if __name__ == '__main__':
    unittest.main()
