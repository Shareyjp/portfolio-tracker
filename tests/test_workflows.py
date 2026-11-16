"""Offline public CLI workflow with synthetic examples and isolated accounts."""
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WorkflowTests(unittest.TestCase):
    def test_confirmed_ledger_and_valuation_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            config = temp / 'account.json'
            shutil.copyfile(ROOT / 'examples/demo-account.json', config)

            def run(group, *args, code=0):
                result = subprocess.run([sys.executable, str(ROOT / 'pt.py'), group, '--config', str(config), *args],
                                        cwd=temp, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                return json.loads(result.stdout) if code == 0 else result.stdout

            original = config.read_bytes()
            preview = run('ledger', 'init', '--date', '2025-01-01', '--opening-value', '1000')
            self.assertEqual(config.read_bytes(), original)
            run('ledger', 'init', '--date', '2025-01-01', '--opening-value', '1000', '--apply', '--expected-sha256', preview['预览账户校验值'])
            initialized = config.read_bytes()
            run('ledger', 'import', str(ROOT / 'examples/transactions.csv'))
            self.assertEqual(config.read_bytes(), initialized)
            run('ledger', 'import', str(ROOT / 'examples/transactions.csv'), '--apply')
            applied = config.read_bytes()
            run('ledger', 'import', str(ROOT / 'examples/transactions.csv'), '--apply')
            self.assertEqual(config.read_bytes(), applied)
            raw = json.loads(applied)
            self.assertEqual(Decimal(raw['cash']), Decimal('1058'))
            report = run('ledger', 'report', '--as-of', '2025-12-31', '--value', '1168')
            self.assertEqual(Decimal(report['期间含分红投资收益']), Decimal('68'))
            self.assertEqual(Decimal(report['账面已实现收益']), Decimal('48.5'))
            self.assertEqual(Decimal(report['累计分红_税费前_含再投']), Decimal('20'))
            self.assertIsInstance(report['年化资金收益率_XIRR'], float)
            export = temp / 'export.csv'
            run('ledger', 'export', '--out', str(export))
            run('ledger', 'import', str(export), '--apply')
            self.assertEqual(config.read_bytes(), applied)
            self.assertIn('拒绝覆盖', run('ledger', 'export', '--out', str(config), code=2))
            self.assertEqual(run('ledger', 'reconcile', str(config))['差异'], [])

            run('valuation', 'import', str(ROOT / 'examples/valuation.csv'), '--apply')
            run('valuation', 'holdings-import', str(ROOT / 'examples/holdings.csv'), '--apply')
            valuation = run('valuation', 'report', '--as-of', '2025-12-31')
            self.assertEqual(Decimal(valuation['参考标的'][0]['同日收盘溢折价%']), Decimal('1'))
            self.assertEqual(Decimal(valuation['成分重合'][0]['重合权重下限%']), Decimal('10'))
            self.assertIsNone(valuation['参考标的'][0]['指数估值']['pe_ttm']['percentile'])
            self.assertTrue((temp / 'data/accounts/demo/valuation.jsonl').is_file())
            self.assertFalse((temp / 'data/valuation.jsonl').exists())
            self.assertEqual(config.read_bytes(), applied)


if __name__ == '__main__':
    unittest.main()
