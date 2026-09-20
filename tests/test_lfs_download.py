import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from price_history import clone_or_update_price_repo, PriceDataUnavailable

POINTER = 'version https://git-lfs.github.com/spec/v1\noid sha256:' + 'a' * 64 + '\nsize 30\n'
CSV = 'time,close\n2026-08-13,100\n'


class LfsDownloadTests(unittest.TestCase):
    def fixture(self, folder):
        root = Path(folder)
        (root / '.git').mkdir()
        for relative in ('data/stock/adjusted/ACLBSL_adjusted.csv', 'data/index/adjusted/NEPSE_adjusted.csv'):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(POINTER)
        return root

    def test_hydrates_and_overrides_fetch_filters(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.fixture(folder)
            def run(command, **kwargs):
                if 'lfs' in command and 'pull' in command:
                    for path in root.glob('data/*/adjusted/*.csv'):
                        path.write_text(CSV)
                return subprocess.CompletedProcess(command, 0)
            with patch('price_history.subprocess.run', side_effect=run) as calls:
                clone_or_update_price_repo(root)
            fetch = [call for call in calls.call_args_list if 'lfs' in call.args[0] and 'pull' in call.args[0]][0]
            self.assertIn('--include=data/stock/adjusted/*.csv,data/index/adjusted/*.csv', fetch.args[0])
            self.assertIn('--exclude=', fetch.args[0])
            self.assertNotIn('GIT_ATTR_SOURCE', fetch.kwargs['env'])

    def test_success_exit_with_pointers_retries_local_attributes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.fixture(folder)
            def run(command, **kwargs):
                attrs = root / '.git/info/attributes'
                if 'lfs' in command and 'pull' in command and attrs.exists():
                    for path in root.glob('data/*/adjusted/*.csv'):
                        path.write_text(CSV)
                return subprocess.CompletedProcess(command, 0)
            with patch('price_history.subprocess.run', side_effect=run):
                clone_or_update_price_repo(root)
            self.assertIn('ACLBSL_adjusted.csv filter=lfs', (root / '.git/info/attributes').read_text())

    def test_pointers_remaining_cannot_report_success(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.fixture(folder)
            with patch('price_history.subprocess.run', return_value=subprocess.CompletedProcess([], 0)):
                with self.assertRaisesRegex(PriceDataUnavailable, '2 LFS pointer files remain'):
                    clone_or_update_price_repo(root)

    def test_fetch_failure_is_not_swallowed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.fixture(folder)
            def run(command, **kwargs):
                if 'lfs' in command:
                    raise subprocess.CalledProcessError(2, command)
                return subprocess.CompletedProcess(command, 0)
            with patch('price_history.subprocess.run', side_effect=run):
                with self.assertRaisesRegex(PriceDataUnavailable, 'download/checkout failed'):
                    clone_or_update_price_repo(root)

    def test_clone_never_inherits_attr_source_or_sparse_options(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'new-clone'
            def run(command, **kwargs):
                self.assertNotIn('GIT_ATTR_SOURCE', kwargs['env'])
                if 'clone' in command:
                    self.assertNotIn('--sparse', command)
                    self.assertNotIn('--filter=blob:none', command)
                    root.mkdir()
                    self.fixture(root)
                if 'lfs' in command and 'pull' in command:
                    for path in root.glob('data/*/adjusted/*.csv'):
                        path.write_text(CSV)
                return subprocess.CompletedProcess(command, 0)
            with patch.dict(os.environ, {'GIT_ATTR_SOURCE': 'HEAD'}), patch('price_history.subprocess.run', side_effect=run):
                clone_or_update_price_repo(root)


if __name__ == '__main__':
    unittest.main()
