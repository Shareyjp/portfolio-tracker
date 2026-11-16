from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import performance
import record_store
import transaction_ledger as ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'portfolio.json'
        self.path.write_text(json.dumps({'cash': 1000, 'positions': [], 'off_positions': []}))
        ledger.initialize(self.path, '2026-01-01', opening_value=1000, apply=True)

    def event(self, identity, kind, **kw):
        return {'id': identity, 'date': '2026-02-01', 'source': 'test', 'kind': kind, **kw}

    def test_preview_is_read_only_and_confirmation_is_atomic_and_idempotent(self):
        event = self.event('b1', 'buy', symbol='SH512890', shares='100', price='2', fee='1')
        before = self.path.read_bytes()
        result, preview, version = ledger.import_events(self.path, [event])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(preview['cash'], '799.00')
        ledger.import_events(self.path, [event], apply=True, expected_sha256=version)
        applied = self.path.read_bytes()
        ledger.import_events(self.path, [event], apply=True)
        self.assertEqual(self.path.read_bytes(), applied)
        self.assertEqual(ledger.read_json(self.path)['positions'][0]['cost'], '2.01')
        self.assertTrue(any(p.read_bytes() == before for p in (self.root / 'backups').rglob('portfolio.json')))

    def test_same_external_id_with_changed_details_is_rejected(self):
        event = self.event('d1', 'deposit', amount='100')
        ledger.import_events(self.path, [event], apply=True)
        with self.assertRaisesRegex(ValueError, '内容不同'):
            ledger.import_events(self.path, [{**event, 'amount': '200'}], apply=True)

    def test_stale_preview_and_external_configuration_changes_are_preserved(self):
        event = self.event('d1', 'deposit', amount='100')
        _, _, version = ledger.import_events(self.path, [event])
        raw = ledger.read_json(self.path)
        raw['cash'] = 777
        self.path.write_text(json.dumps(raw))
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '预览后'):
            ledger.import_events(self.path, [event], apply=True, expected_sha256=version)
        with self.assertRaisesRegex(ValueError, '流水以外'):
            ledger.import_events(self.path, [event], apply=True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_edit_during_backup_is_not_overwritten(self):
        original = record_store.backup_file
        def edit(path, reason):
            result = original(path, reason)
            raw = ledger.read_json(path)
            raw['cash'] = 888
            path.write_text(json.dumps(raw))
            return result
        with patch.object(record_store, 'backup_file', side_effect=edit), self.assertRaisesRegex(ValueError, '备份期间'):
            ledger.import_events(self.path, [self.event('d1', 'deposit', amount=100)], apply=True)
        self.assertEqual(ledger.read_json(self.path)['cash'], 888)

    def test_dividend_sale_fees_and_external_funding_cash_flows(self):
        events = [self.event('b1', 'buy', symbol='SH512890', shares=100, price=2, fee=1),
                  self.event('d1', 'cash_dividend', symbol='SH512890', amount=10),
                  self.event('s1', 'sell', symbol='SH512890', shares=50, price=3, fee=1),
                  self.event('b2', 'buy', symbol='OF002834', shares=10, price=2, funding='external')]
        ledger.import_events(self.path, events, apply=True)
        report = performance.ledger_report(self.path, '2026-11-16', '1200')
        self.assertEqual(report['账面已实现收益'], Decimal('48.50'))
        self.assertEqual(report['累计分红_税费前_含再投'], Decimal('10'))
        self.assertEqual(report['累计费用'], Decimal('2'))
        self.assertEqual(report['期间净投入'], Decimal('20'))
        self.assertEqual(report['期间含分红投资收益'], Decimal('180'))

    def test_cash_dividend_is_not_counted_twice_in_total_return(self):
        ledger.import_events(self.path, [self.event('d1', 'cash_dividend', symbol='SH512890', amount=10)], apply=True)
        report = performance.ledger_report(self.path, '2026-11-16', '1010')
        self.assertEqual(report['期间含分红投资收益'], Decimal('10'))

    def test_reinvestment_and_split_preserve_cash_and_cost_basis(self):
        ledger.import_events(self.path, [self.event('r1', 'reinvest_dividend', symbol='OF002834', amount=100, shares=50, price=2),
            self.event('sp1', 'split', symbol='OF002834', ratio=2)], apply=True)
        raw = ledger.read_json(self.path)
        self.assertEqual(Decimal(raw['cash']), Decimal('1000'))
        self.assertEqual(Decimal(raw['off_positions'][0]['shares']), Decimal('100'))
        self.assertEqual(Decimal(raw['off_positions'][0]['cost']), Decimal('1'))

    def test_void_preserves_original_and_replays_corrected_balances(self):
        ledger.import_events(self.path, [self.event('d1', 'deposit', amount=100)], apply=True)
        ledger.import_events(self.path, [self.event('v1', 'void', target='test:d1', reason='重复记账')], apply=True)
        raw = ledger.read_json(self.path)
        self.assertEqual(len(raw['_ledger']['events']), 2)
        self.assertEqual(Decimal(raw['cash']), Decimal('1000'))

    def test_impossible_sale_rejects_entire_batch(self):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '超过'):
            ledger.import_events(self.path, [self.event('d1', 'deposit', amount=100), self.event('s1', 'sell', symbol='SH512890', shares=1, price=2)], apply=True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_opening_value_or_adjustment_blocks_complete_return(self):
        raw = ledger.read_json(self.path)
        raw['_ledger']['opening']['market_value'] = None
        self.path.write_text(json.dumps(raw))
        self.assertIsNone(performance.ledger_report(self.path, '2026-11-16', 1200)['期间含分红投资收益'])
        ledger.import_events(self.path, [self.event('a1', 'cash_adjustment', amount=1100, reason='余额核对，来源未知')], apply=True)
        self.assertIsNone(performance.ledger_report(self.path, '2026-11-16', 1200)['年化资金收益率_XIRR'])

    def test_xirr_known_solution_and_ambiguous_cash_flows(self):
        rate, error = performance.xirr([('2025-01-01', -1000), ('2026-01-01', 1100)])
        self.assertIsNone(error)
        self.assertAlmostEqual(rate, .1)
        rate, error = performance.xirr([('2025-01-01', -100), ('2025-06-01', 300), ('2026-01-01', -200)])
        self.assertIsNone(rate)
        self.assertIn('多个', error)

    def test_csv_mapping_and_amount_consistency(self):
        path = self.root / 'broker.csv'
        path.write_text('编号,日期,类型,金额,来源\na,2026-02-01,deposit,100,test\n')
        rows = ledger.read_csv(path, {'编号': 'id', '日期': 'date', '类型': 'kind', '金额': 'amount', '来源': 'source'})
        ledger.import_events(self.path, rows, apply=True)
        self.assertEqual(Decimal(ledger.read_json(self.path)['cash']), Decimal('1100'))
        with self.assertRaisesRegex(ValueError, '不符'):
            ledger.normalize_event(self.event('b1', 'buy', symbol='SH512890', shares=100, price=2, amount=999))

    def test_stored_duplicates_and_ignored_fields_are_rejected(self):
        event = self.event('d1', 'deposit', amount=100)
        ledger.import_events(self.path, [event], apply=True)
        raw = ledger.read_json(self.path)
        raw['_ledger']['events'].append(dict(raw['_ledger']['events'][0]))
        with self.assertRaisesRegex(ValueError, '重复标识'):
            ledger.verify_materialized(raw)
        for event in (self.event('s', 'split', symbol='OF002834', ratio=2, amount=10),
                      self.event('d', 'deposit', amount=10, funding='external'),
                      self.event('r', 'reinvest_dividend', symbol='OF002834', shares=1, amount=1, fee=2)):
            with self.subTest(event=event), self.assertRaises(ValueError):
                ledger.normalize_event(event)

    def test_zero_balance_adjustment_and_fee_bearing_reinvestment(self):
        ledger.import_events(self.path, [self.event('a', 'cash_adjustment', amount=0, reason='账户余额核对')], apply=True)
        ledger.import_events(self.path, [self.event('r', 'reinvest_dividend', symbol='OF002834', shares=49, price=2, amount=100, fee=2)], apply=True)
        raw = ledger.read_json(self.path)
        self.assertEqual(Decimal(raw['cash']), 0)
        self.assertEqual(Decimal(raw['off_positions'][0]['cost']) * 49, Decimal('100'))
        ledger.import_events(self.path, [self.event('a2', 'adjustment', symbol='OF002834', shares=0, reason='份额核对')], apply=True)
        self.assertEqual(Decimal(ledger.read_json(self.path)['off_positions'][0]['shares']), 0)

    def test_atomic_write_failure_keeps_both_ledger_and_balances_unchanged(self):
        before = self.path.read_bytes()
        with patch.object(record_store, 'atomic_write', side_effect=OSError('disk full')), self.assertRaises(OSError):
            ledger.import_events(self.path, [self.event('d', 'deposit', amount=100)], apply=True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_automatic_return_requires_matched_cash_shares_and_confirmed_quotes(self):
        ledger.import_events(self.path, [self.event('b', 'buy', symbol='SH512890', shares=100, price=2),
            self.event('r', 'reinvest_dividend', symbol='OF002834', shares=5, price=2)], apply=True)
        path = self.root / 'data/daily.jsonl'
        record = {'trade_date': '2026-11-13', 'cash': 800, 'total_value': 1100,
                  'rows': [{'symbol': 'SH512890', 'shares': 100, 'price': 3, 'quote_time': '2026-11-13T15:00:00+08:00'}],
                  'off_rows': [{'symbol': 'OF002834', 'shares': 5, 'price': 2, 'nav_date': '2026-11-13', 'price_source': 'nav_history'}]}
        record_store.append_record(path, record)
        self.assertEqual(performance.ledger_report(self.path)['期间含分红投资收益'], Decimal('110'))
        for field, value in [('cash', 801), ('quote_time', '2026-11-12T15:00:00+08:00'), ('nav_date', '2026-11-12'), ('shares', 6)]:
            import copy
            bad = copy.deepcopy(record)
            if field == 'cash':
                bad[field] = value
            elif field == 'quote_time':
                bad['rows'][0][field] = value
            else:
                bad['off_rows'][0][field] = value
            record_store.append_record(path, bad, force=True)
            with self.subTest(field=field):
                self.assertIsNone(performance.ledger_report(self.path)['期间含分红投资收益'])


if __name__ == '__main__':
    unittest.main()
