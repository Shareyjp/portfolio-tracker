from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from rich.console import Console
import auto_invest
import pt
import record_store
import transaction_ledger


class AutoInvestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'portfolio.json'
        self.raw = {'cash': 500, 'positions': [], 'off_positions': [
            {'code': '002834', 'shares': 100, 'cost': 1, 'daily_add': 100}]}
        self.path.write_text(json.dumps(self.raw))
        self.stamp = '2026-11-17T16:00:00+08:00'

    def item(self):
        return json.loads(self.path.read_text())['off_positions'][0]

    def add(self, day='2026-11-16', price=1, **quote):
        return pt.apply_off_auto_adds(self.path, {'OF002834': {'price': price, **quote}}, day)

    def reconcile(self, rows):
        return auto_invest.reconcile_confirmed(self.path, {'OF002834': rows}, self.stamp)

    def test_multiple_pending_days_correct_without_changing_total_cost_or_cash(self):
        self.add('2026-11-13')
        self.add('2026-11-16', price=2)
        corrected, waiting, error = self.reconcile([('2026-11-13', 2), ('2026-11-16', 4)])
        self.assertIsNone(error)
        self.assertEqual((len(corrected), waiting), (2, []))
        item = self.item()
        self.assertEqual(item['shares'], 175)
        self.assertAlmostEqual(item['shares'] * item['cost'], 300, places=5)
        self.assertEqual(json.loads(self.path.read_text())['cash'], 500)
        self.assertEqual([e['estimate_shares'] for e in item['_auto_add_history']], [100, 50])
        self.assertEqual([e['share_correction'] for e in item['_auto_add_history']], [-50, -25])
        original = self.path.read_bytes()
        self.reconcile([('2026-11-13', 2), ('2026-11-16', 4)])
        self.assertEqual(self.path.read_bytes(), original)

    def test_published_nav_can_be_applied_immediately_but_preclose_cannot_confirm(self):
        self.add(price=2, price_source='nav_f10', jzrq='2026-11-16')
        self.assertEqual(self.item()['_auto_add_history'][0]['status'], 'confirmed')
        self.add('2026-11-17', price=None, preclose=2, price_source='nav_f10', jzrq='2026-11-17')
        self.assertEqual(self.item()['_auto_add_history'][1]['status'], 'pending')

    def test_legacy_last_date_is_not_added_twice_or_reconstructed(self):
        self.raw['off_positions'][0]['_last_auto_add_trade_date'] = '2026-11-16'
        self.path.write_text(json.dumps(self.raw))
        before = self.path.read_bytes()
        self.assertEqual(self.add()[0], [])
        self.assertEqual(self.add('2026-11-13')[0], [])
        self.assertEqual(auto_invest.pending_codes(self.path), [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_manual_balance_change_blocks_share_correction_and_new_estimates(self):
        self.add()
        raw = json.loads(self.path.read_text())
        raw['off_positions'][0]['shares'] = 123
        self.path.write_text(json.dumps(raw))
        before = self.path.read_bytes()
        self.assertIn('手动修改', self.reconcile([('2026-11-16', 2)])[1][0])
        self.assertIn('手动修改', self.add('2026-11-17')[1][0])
        self.assertEqual(self.path.read_bytes(), before)

    def test_no_estimate_with_invalid_price_and_unknown_cost_stays_unknown(self):
        before = self.path.read_bytes()
        for price in (None, 0, float('nan'), -1):
            self.assertEqual(self.add(price=price)[0], [])
        self.assertEqual(self.path.read_bytes(), before)
        self.raw['off_positions'][0]['cost'] = None
        self.path.write_text(json.dumps(self.raw))
        self.add()
        self.reconcile([('2026-11-16', 2)])
        self.assertIsNone(self.item()['cost'])

    def test_real_ledger_accounts_skip_estimates_and_correction(self):
        transaction_ledger.initialize(self.path, '2026-01-01', apply=True)
        before = self.path.read_bytes()
        done, warnings, error = self.add()
        self.assertIsNone(error)
        self.assertEqual(done, [])
        self.assertIn('真实账本', warnings[0])
        self.reconcile([('2026-11-16', 2)])
        self.assertEqual(self.path.read_bytes(), before)

    def test_failures_and_concurrent_edits_preserve_account(self):
        self.add()
        before = self.path.read_bytes()
        with patch.object(record_store, 'atomic_write', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.reconcile([('2026-11-16', 2)])
        self.assertEqual(self.path.read_bytes(), before)
        backup = record_store.backup_file
        def edit(path, reason):
            result = backup(path, reason)
            raw = json.loads(path.read_text())
            raw['cash'] = 777
            path.write_text(json.dumps(raw))
            return result
        with patch.object(record_store, 'backup_file', side_effect=edit):
            with self.assertRaisesRegex(ValueError, '备份期间'):
                self.reconcile([('2026-11-16', 2)])
        self.assertEqual(json.loads(self.path.read_text())['cash'], 777)

    def test_schedule_weekly_skip_and_no_double_counting(self):
        self.raw['off_positions'][0].update(weekly_add=50, weekly_day='mon',
            skip_auto_add_trade_dates=['2026-11-17'])
        self.path.write_text(json.dumps(self.raw))
        self.add()
        self.assertEqual(self.item()['_auto_add_history'][0]['amount'], 150)
        self.assertEqual(self.add('2026-11-17')[0], [])
        self.assertEqual(self.add()[0], [])

    def test_terminal_quote_reconciles_pending_without_creating_todays_addition(self):
        self.add()
        args = pt.build_parser().parse_args(['watch', '--once', '--no-log', '--config', str(self.path)])
        with patch.object(pt, '_fetch_off_nav_history', return_value=([('2026-11-16', 2)], None)), \
                patch.object(pt, 'fetch_quotes', return_value=({}, None)), \
                patch.object(pt, 'fetch_off_quotes', return_value=({'OF002834': {'price': 2}}, None)), \
                patch.object(pt, '_compute_off_mas', return_value=({}, [])), \
                patch.object(pt, 'attach_ma60_references'), \
                patch.object(pt, 'console', Console(file=io.StringIO())):
            self.assertEqual(pt.cmd_watch(args), 0)
        self.assertEqual(self.item()['shares'], 150)
        self.assertEqual(len(self.item()['_auto_add_history']), 1)

    def test_second_close_reconciles_yesterday_before_adding_today(self):
        self.add('2026-11-16')
        args = pt.build_parser().parse_args(['close', '--config', str(self.path),
            '--out', str(self.root / 'daily.jsonl'), '--no-ma', '--quiet'])
        now = datetime(2026, 11, 17, 16, tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch.object(pt, '_now_cn', return_value=now), \
                patch.object(pt.market_calendar, 'latest_completed_day', return_value='2026-11-17'), \
                patch.object(pt, '_fetch_off_nav_history', return_value=([('2026-11-16', 2)], None)), \
                patch.object(pt, 'fetch_quotes', return_value=({}, None)), \
                patch.object(pt, 'fetch_off_quotes', return_value=({'OF002834': {'price': 2}}, None)), \
                patch.object(pt, '_compute_off_mas', return_value=({}, [])):
            self.assertEqual(pt.cmd_close(args), 0)
            self.assertEqual(pt.cmd_close(args), 0)
        self.assertEqual(self.item()['shares'], 200)
        self.assertEqual([e['status'] for e in self.item()['_auto_add_history']], ['confirmed', 'pending'])

    def test_morning_close_corrects_old_estimate_without_creating_new_close_or_addition(self):
        self.add('2026-11-16')
        output = self.root / 'daily.jsonl'
        args = pt.build_parser().parse_args(['close', '--config', str(self.path),
            '--out', str(output), '--no-ma', '--quiet'])
        now = datetime(2026, 11, 17, 10, tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch.object(pt, '_now_cn', return_value=now), \
                patch.object(pt, '_fetch_off_nav_history', return_value=([('2026-11-16', 2)], None)):
            self.assertEqual(pt.cmd_close(args), 0)
        self.assertEqual(self.item()['shares'], 150)
        self.assertEqual(len(self.item()['_auto_add_history']), 1)
        self.assertFalse(output.exists())

    def test_skip_new_additions_does_not_disable_existing_nav_correction(self):
        self.add('2026-11-16')
        args = pt.build_parser().parse_args(['close', '--config', str(self.path),
            '--out', str(self.root / 'daily.jsonl'), '--no-ma', '--quiet', '--no-apply-off-add'])
        now = datetime(2026, 11, 17, 16, tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch.object(pt, '_now_cn', return_value=now), \
                patch.object(pt.market_calendar, 'latest_completed_day', return_value='2026-11-17'), \
                patch.object(pt, '_fetch_off_nav_history', return_value=([('2026-11-16', 2)], None)), \
                patch.object(pt, 'fetch_quotes', return_value=({}, None)), \
                patch.object(pt, 'fetch_off_quotes', return_value=({'OF002834': {'price': 2}}, None)), \
                patch.object(pt, '_compute_off_mas', return_value=({}, [])):
            self.assertEqual(pt.cmd_close(args), 0)
        self.assertEqual(self.item()['shares'], 150)
        self.assertEqual(len(self.item()['_auto_add_history']), 1)

    def test_new_estimate_rejects_account_change_since_price_fetch(self):
        before = self.path.read_bytes()
        self.raw['cash'] = 777
        self.path.write_text(json.dumps(self.raw))
        done, warnings, error = pt.apply_off_auto_adds(self.path,
            {'OF002834': {'price': 1}}, '2026-11-16', expected_bytes=before)
        self.assertEqual(done, [])
        self.assertIn('发生变化', error)
        self.assertEqual(self.item()['shares'], 100)
        self.assertEqual(json.loads(self.path.read_text())['cash'], 777)


if __name__ == '__main__':
    unittest.main()
