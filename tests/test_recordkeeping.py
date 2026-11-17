import contextlib
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import backfill_market
import check_close_log
import pt
import record_store as store
import record_tools


class RecordkeepingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'data/daily.jsonl'
        self.path.parent.mkdir()
        self.record = {
            'trade_date': '2026-11-04', 'ts': '2026-11-04T15:10:00+08:00',
            'cash': 500, 'total_value': 1500,
            'rows': [{'symbol': 'SZ159928', 'name': '消费', 'shares': 1000,
                      'price': 1.0, 'preclose': 0.99, 'day_pnl': 10}],
        }

    def write_records(self, *records):
        self.path.write_text(''.join(store.encode_record(r, self.path) + '\n' for r in records))

    def test_latest_account_revision_wins_even_with_fewer_ma_fields(self):
        old = {**self.record, 'rows': [{**self.record['rows'][0], 'ma5': 1, 'ma30': 1}]}
        corrected = {**self.record, 'ts': '2026-11-04T16:00:00+08:00', 'cash': 600}
        market = {**old, 'market_data_only': True, 'ts': '2026-11-05T08:00:00+08:00'}
        self.write_records(old, corrected, market)
        self.assertEqual(store.load_records(self.path), [corrected])
        self.assertEqual(len(store.read_entries(self.path)[0]), 3)

    def test_tied_timestamp_uses_last_append_and_keeps_original_date(self):
        weekend = {**self.record, 'trade_date': '2026-11-01'}
        corrected = {**weekend, 'cash': 900}
        self.write_records(weekend, corrected)
        self.assertEqual(store.load_records(self.path), [corrected])

    def test_legacy_and_jsonl_roundtrip_and_append_without_final_newline(self):
        legacy = store.encode_record(self.record)
        self.assertTrue(legacy.startswith('PTD1:'))
        self.assertEqual(store.decode_record(legacy), self.record)
        self.path.write_text(store.encode_record(self.record, self.path))
        next_day = {**self.record, 'trade_date': '2026-11-05'}
        self.assertTrue(store.append_record(self.path, next_day))
        self.assertEqual([json.loads(line) for line in self.path.read_text().splitlines()],
                         [self.record, next_day])
        self.assertFalse(store.append_record(self.path, next_day))

    def test_corrupt_lines_are_visible_and_block_writes(self):
        self.write_records(self.record)
        self.path.write_text(self.path.read_text() + 'corrupted\n')
        original = self.path.read_bytes()
        with self.assertWarnsRegex(RuntimeWarning, ':2:'):
            self.assertEqual(store.load_records(self.path), [self.record])
        with self.assertRaisesRegex(ValueError, '先修复'):
            store.append_record(self.path, self.record, force=True)
        self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaisesRegex(ValueError, '先修复'):
            backfill_market.write_records(self.path, original, [self.record])
        self.assertEqual(self.path.read_bytes(), original)

    def test_migration_is_lossless_idempotent_and_keeps_legacy_alias_working(self):
        old = self.root / 'data/.pt_daily.dat'
        revision = {**self.record, 'cash': 700}
        original = (store.encode_record(self.record) + '\n' + store.encode_record(revision)).encode()
        old.write_bytes(original)
        backup = self.root / 'portfolio.json.bak_before_test'
        backup.write_bytes(b'original backup\n')
        with contextlib.redirect_stdout(io.StringIO()):
            record_tools.organize(self.root)
            self.assertFalse(self.path.exists())
            record_tools.organize(self.root, apply=True)
            first = self.path.read_bytes()
            record_tools.organize(self.root, apply=True)
        self.assertEqual(self.path.read_bytes(), first)
        self.assertTrue(old.is_symlink())
        self.assertEqual([r for _, r in store.read_entries(self.path)[0]], [self.record, revision])
        self.assertEqual(list((self.root / 'backups').rglob('.pt_daily.dat'))[0].read_bytes(), original)
        archive = self.root / 'backups/legacy/portfolio.json.bak_before_test'
        self.assertEqual(archive.read_bytes(), b'original backup\n')
        manifest = json.loads((self.root / 'backups/legacy/manifest.json').read_text())
        self.assertEqual(len(manifest), 1)
        self.assertEqual(record_tools.digest(archive.read_bytes()), manifest[0]['sha256'])
        next_day = {**self.record, 'trade_date': '2026-11-05'}
        store.append_record(old, next_day)
        self.assertEqual(json.loads(self.path.read_text().splitlines()[-1]), next_day)
        # Backfill through the old filename must replace the target, not the link.
        backfill_market.write_records(old, self.path.read_bytes(), [{**next_day, 'trade_date': '2026-11-06'}])
        self.assertTrue(old.is_symlink())
        self.assertTrue(self.path.read_text().splitlines()[-1].startswith('{'))

    def test_migration_refuses_different_existing_target_before_moving_backups(self):
        old = self.root / 'data/.pt_daily.dat'
        old.write_text(store.encode_record(self.record))
        self.path.write_text('different')
        backup = self.root / 'portfolio.json.bak'
        backup.write_text('saved')
        with self.assertRaisesRegex(ValueError, '内容不同'):
            record_tools.organize(self.root, apply=True)
        self.assertEqual(self.path.read_text(), 'different')
        self.assertTrue(backup.exists())
        self.assertFalse(old.is_symlink())

    def run_check(self):
        output = io.StringIO()
        with patch('sys.argv', ['check_close_log.py', '--file', str(self.path)]), \
                patch.object(check_close_log, '_expected_trade_date', return_value=('2026-11-04', None)), \
                contextlib.redirect_stdout(output):
            self.assertEqual(check_close_log.main(), 0)
        return output.getvalue()

    def test_market_only_and_corrupt_file_never_report_close_ok(self):
        self.write_records({**self.record, 'market_data_only': True, 'cash': None, 'total_value': None})
        self.assertNotIn('[CLOSE OK]', self.run_check())
        self.assertIn('缺少历史账户快照', self.run_check())
        self.write_records(self.record)
        self.assertIn('[CLOSE OK]', self.run_check())
        self.path.write_text(self.path.read_text() + 'broken\n')
        self.assertNotIn('[CLOSE OK]', self.run_check())

    def test_missing_previous_close_is_unknown_instead_of_zero_pnl(self):
        cfg = pt.PortfolioConfig(cash=500, positions=[pt.Position('SZ', '159928', 1000)], off_positions=[])
        snapshot = pt.compute_snapshot(cfg, {'SZ159928': {'price': 1}})
        self.assertIsNone(snapshot['day_pnl'])
        self.assertIsNone(snapshot['dpnl_total'])
        self.assertEqual(snapshot['day_pnl_count'], 0)
        old = {**self.record, 'day_pnl': 0, 'rows': [{**self.record['rows'][0], 'day_pnl': None}]}
        summary = record_tools.daily_summary(old, 1)
        self.assertIsNone(summary['holding_day_pnl_estimate'])
        self.assertIn('0/1', summary['issues'])
        self.assertEqual(old['day_pnl'], 0)

    def test_reports_do_not_modify_source_and_disclose_market_missing_values(self):
        market = {**self.record, 'trade_date': '2026-11-03', 'market_data_only': True,
                  'cash': None, 'total_value': None, 'rows': []}
        self.write_records(market, self.record)
        config = self.root / 'portfolio.json'
        config.write_text(json.dumps({'cash': 500, 'positions': [], 'off_positions': []}))
        original, cfg = self.path.read_bytes(), config.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(record_tools.report(self.root), 0)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(config.read_bytes(), cfg)
        metadata = json.loads((self.root / 'reports/audit.json').read_text())
        self.assertEqual(metadata['market_only_dates'], ['2026-11-03'])
        self.assertIn('不是实时行情', (self.root / 'reports/overview.md').read_text())

    def test_first_report_has_no_invented_history_or_optional_broken_links(self):
        config = self.root / 'portfolio.json'
        config.write_text(json.dumps({'cash': 500, 'positions': [], 'off_positions': []}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(record_tools.report(self.root), 0)
        self.assertFalse(self.path.exists())
        metadata = json.loads((self.root / 'reports/audit.json').read_text())
        self.assertEqual(metadata['raw_records'], 0)
        self.assertIsNone(metadata['source_sha256'])
        overview = (self.root / 'reports/overview.md').read_text()
        self.assertIn('最新已记录日期：无', overview)
        self.assertNotIn('../TRADING_PLAN.md', overview)
        self.assertNotIn('../journal/README.md', overview)

    def test_legacy_file_blocks_new_log_until_migrated(self):
        legacy = self.path.with_name('.pt_daily.dat')
        original = store.encode_record(self.record)
        legacy.write_text(original)
        with self.assertRaisesRegex(ValueError, '先运行.*迁移'):
            store.append_record(self.path, self.record)
        self.assertFalse(self.path.exists())
        self.assertEqual(legacy.read_text(), original)

    def test_report_respects_selected_configuration(self):
        chosen = self.root / 'chosen.json'
        chosen.write_text(json.dumps({'cash': 321, 'positions': [], 'off_positions': []}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(record_tools.report(self.root, 'chosen.json'), 0)
        self.assertIn('321.00', (self.root / 'reports/overview.md').read_text())
        self.assertFalse((self.root / 'portfolio.json').exists())

    def test_auto_add_estimate_creates_recoverable_pending_entry_and_remains_idempotent(self):
        config = self.root / 'portfolio.json'
        config.write_text(json.dumps({'cash': 500, 'positions': [], 'off_positions': [
            {'code': '002834', 'shares': 100, 'cost': 1, 'daily_add': 100}]}))
        original = config.read_bytes()
        quotes = {'OF002834': {'price': 2, 'price_source': 'estimate', 'jzrq': '2026-11-03'}}
        done, warns, error = pt.apply_off_auto_adds(config, quotes, '2026-11-04')
        self.assertIsNone(error)
        self.assertEqual(len(done), 1)
        updated = json.loads(config.read_text())['off_positions'][0]
        self.assertEqual(updated['shares'], 150)
        self.assertEqual(updated['_auto_add_history'][0]['status'], 'pending')
        files = list((self.root / 'backups').rglob('portfolio.json'))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), original)
        self.assertEqual(pt.apply_off_auto_adds(config, quotes, '2026-11-04')[0], [])
        self.assertEqual(len(list((self.root / 'backups').rglob('portfolio.json'))), 1)

    def test_pending_auto_add_is_corrected_once_from_exact_date_nav(self):
        config = self.root / 'portfolio.json'
        config.write_text(json.dumps({'cash': 500, 'positions': [], 'off_positions': [
            {'code': '002834', 'shares': 100, 'cost': 1, 'daily_add': 100}]}))
        pt.apply_off_auto_adds(config, {'OF002834': {'price': 1, 'price_source': 'estimate'}}, '2026-11-04')
        with patch.object(pt, '_fetch_off_nav_history', return_value=([('2026-11-04', 2)], None)):
            corrected, waiting, error = pt.correct_pending_off_auto_adds(config)
        self.assertIsNone(error)
        self.assertEqual(len(corrected), 1)
        self.assertEqual(waiting, [])
        updated = json.loads(config.read_text())['off_positions'][0]
        self.assertEqual(updated['shares'], 150)
        self.assertAlmostEqual(updated['cost'], 200 / 150)
        entry = updated['_auto_add_history'][0]
        self.assertEqual((entry['status'], entry['confirmed_nav'], entry['confirmed_shares']),
                         ('confirmed', 2, 50))
        before_repeat = config.read_bytes()
        with patch.object(pt, '_fetch_off_nav_history') as fetch:
            self.assertEqual(pt.correct_pending_off_auto_adds(config), ([], [], None))
            fetch.assert_not_called()
        self.assertEqual(config.read_bytes(), before_repeat)

    def test_auto_add_waits_when_exact_nav_date_is_not_published(self):
        config = self.root / 'portfolio.json'
        config.write_text(json.dumps({'cash': 500, 'positions': [], 'off_positions': [
            {'code': '002834', 'shares': 100, 'cost': 1, 'daily_add': 100}]}))
        pt.apply_off_auto_adds(config, {'OF002834': {'price': 1, 'price_source': 'estimate'}}, '2026-11-04')
        before = config.read_bytes()
        with patch.object(pt, '_fetch_off_nav_history', return_value=([('2026-11-03', 2)], None)):
            corrected, waiting, error = pt.correct_pending_off_auto_adds(config)
        self.assertIsNone(error)
        self.assertEqual(corrected, [])
        self.assertIn('确认净值尚未发布', waiting[0])
        self.assertEqual(config.read_bytes(), before)

    def run_close(self, *extra):
        config = self.root / 'portfolio.json'
        config.write_text(json.dumps({'cash': 500, 'positions': [
            {'exchange': 'SZ', 'code': '159928', 'shares': 1000, 'cost': 1}]}))
        args = pt.build_parser().parse_args(['close', '--config', str(config),
                                           '--out', str(self.path), '--quiet',
                                           '--no-apply-off-add', *extra])
        now = datetime(2026, 11, 4, 16, tzinfo=timezone(timedelta(hours=8)))
        with patch.object(pt, '_now_cn', return_value=now), \
                patch.object(pt.market_calendar, 'latest_completed_day', return_value='2026-11-04'), \
                patch.object(pt, 'fetch_quotes', return_value=(
                    {'SZ159928': {'price': 3, 'preclose': 2, 'quote_time': '2026-11-04T15:00:00+08:00'}}, None)), \
                patch.object(pt, 'fetch_kline', side_effect=AssertionError('unexpected network')):
            self.assertEqual(pt.cmd_close(args), 0)

    def test_repeated_close_does_not_double_count_today_in_ma(self):
        previous, day = [], date(2026, 11, 3)
        while len(previous) < 30:
            if day.weekday() < 5:
                previous.append({**self.record, 'trade_date': day.isoformat(),
                                 'rows': [{**self.record['rows'][0], 'price': 2}]})
            day -= timedelta(days=1)
        self.write_records(*reversed(previous), self.record)
        self.run_close('--force')
        self.run_close('--force')
        latest = store.load_records(self.path)[-1]
        self.assertAlmostEqual(latest['rows'][0]['ma5'], 2.2)
        self.assertAlmostEqual(latest['rows'][0]['ma30'], 61 / 30)
        self.assertEqual(len(store.read_entries(self.path)[0]), 33)

    def test_actual_close_can_supersede_market_only_without_force(self):
        self.write_records({**self.record, 'market_data_only': True, 'cash': None,
                            'total_value': None})
        self.run_close('--no-ma')
        latest = store.load_records(self.path)[-1]
        self.assertIsNot(latest.get('market_data_only'), True)
        self.assertEqual(latest['cash'], 500)
        self.assertEqual(len(store.read_entries(self.path)[0]), 2)


if __name__ == '__main__':
    unittest.main()
