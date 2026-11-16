import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class LauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='portfolio launcher ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ['ensure_venv.sh', 'launcher_common.sh', 'log_close.sh', 'portfolio.example.json']:
            shutil.copy2(ROOT / name, self.root / name)
        self.env = dict(os.environ)
        for key in ['CONFIG', 'PROJECT_PYTHON']:
            self.env.pop(key, None)

    def run_shell(self, command, shell='bash', **extra):
        return subprocess.run([shell, '-c', command], cwd=self.root,
                              env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=60)

    def test_existing_supported_venv_is_reused_in_each_available_shell(self):
        (self.root / '.venv/bin').mkdir(parents=True)
        (self.root / '.venv/bin/python').symlink_to(sys.executable)
        for shell in ['sh', 'bash', 'zsh']:
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                result = self.run_shell('. ./ensure_venv.sh; ensure_project_venv .venv',
                                        shell=shell, PROJECT_PYTHON='/nonexistent/python')
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertFalse(list(self.root.glob('.venv.broken-*')))

    def test_broken_venv_is_preserved_and_python_path_can_contain_spaces(self):
        (self.root / '.venv').mkdir()
        (self.root / '.venv/keep.txt').write_text('old environment')
        python = self.root / 'python with spaces'
        python.symlink_to(sys.executable)
        result = self.run_shell('. ./ensure_venv.sh; ensure_project_venv .venv',
                                PROJECT_PYTHON=str(python))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        backups = list(self.root.glob('.venv.broken-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / 'keep.txt').read_text(), 'old environment')
        check = subprocess.run([str(self.root / '.venv/bin/python'), '-c',
                                'import sys; assert sys.version_info >= (3, 12)'],
                               capture_output=True, text=True, timeout=10)
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_invalid_explicit_python_does_not_move_old_environment(self):
        (self.root / '.venv').mkdir()
        result = self.run_shell('. ./ensure_venv.sh; ensure_project_venv .venv',
                                PROJECT_PYTHON='/nonexistent/python')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / '.venv').is_dir())
        self.assertFalse(list(self.root.glob('.venv.broken-*')))

    def test_missing_explicit_configuration_does_not_fall_back_to_example(self):
        result = self.run_shell('. ./launcher_common.sh; select_project_config preview',
                                CONFIG='missing-account.json')
        self.assertEqual(result.returncode, 2)
        self.assertIn('missing-account.json', result.stdout)

    def test_cli_configuration_overrides_environment_with_space_in_path(self):
        config = self.root / 'chosen account.json'
        config.write_text('{}')
        result = self.run_shell(
            '. ./launcher_common.sh; select_project_config account --config "chosen account.json"; '
            'test "$CONFIG" = "chosen account.json"', CONFIG='missing.json')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_close_launcher_requires_account_before_creating_environment(self):
        result = self.run_shell('bash log_close.sh')
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / '.venv').exists())
        self.assertFalse((self.root / 'data').exists())

    def test_example_preview_has_no_automatic_contributions(self):
        result = self.run_shell('. ./launcher_common.sh; select_project_config preview')
        self.assertEqual(result.returncode, 0, result.stderr)
        cfg = json.loads((self.root / 'portfolio.example.json').read_text())
        self.assertTrue(all(p.get('shares', 0) == 0 for p in cfg['positions'] + cfg['off_positions']))
        self.assertTrue(all(not p.get(key) for p in cfg['off_positions']
                            for key in ['daily_add', 'weekly_add']))


if __name__ == '__main__':
    unittest.main()
