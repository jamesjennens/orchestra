"""The foreground inbox watch wakes on a completed append, including after rotation."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path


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
