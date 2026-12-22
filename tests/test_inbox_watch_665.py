"""The foreground inbox watch wakes on a completed append, including after rotation."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from fixture_posix_665 import LINUX_WATCH


@unittest.skipUnless(LINUX_WATCH, 'private inbox watcher requires Linux and POSIX filesystem support')
class WatchContract(unittest.TestCase):
    def test_watch_wakes_on_a_completed_append(self):
        spec = importlib.util.find_spec('inbox_watch')
        self.assertIsNotNone(spec, 'inbox watcher is missing')
        import inbox_watch
        with tempfile.TemporaryDirectory() as root:
            watcher = inbox_watch.Watch(Path(root))
            try:
                path = Path(root) / 'inbox'
                with path.open('a') as handle:
                    handle.write('p-1 2700\n')
                self.assertTrue(watcher.wait(2))
                os.rename(path, Path(root) / 'inbox.1')
                with path.open('a') as handle:
                    handle.write('p-2 2800\n')
                self.assertTrue(watcher.wait(2))
            finally:
                watcher.close()


class WatchPlatformContracts(unittest.TestCase):
    def test_missing_directory_flag_is_a_clear_refusal(self):
        import subprocess
        import sys
        source = '''
import os
import inbox_watch
if hasattr(os, 'O_DIRECTORY'):
    del os.O_DIRECTORY
try:
    inbox_watch.Watch('.')
except ValueError as error:
    if 'requires' in str(error):
        raise SystemExit(0)
raise SystemExit(1)
'''
        run = subprocess.run([sys.executable, '-c', source], capture_output=True, text=True, timeout=30)
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
