"""kittrial-5bb.592 r5: running the direct read's batch (V3, PM a and f).

- The password goes only through DOLT_CLI_PASSWORD in the environment, as admin.sql does: never on argv (checked as
  `ps` would see it, through the child's own /proc/self/cmdline), never in the SQL, never in an error.
- The SQL goes on stdin.
- A failed read raises one fixed sentence; dolt's stderr (which can name a DSN or the password) never reaches it.
- The port must be digits; anything else is refused before a process starts.
A fake `dolt` under the root's bin/ stands in for the real one; it records what it saw.
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402

PASSWORD = 'synthetic-Dolt-pass-7f3a'
ANSWER = '{}\n\n{"rows": [{"j":[{"t":"2026-12-03 16:21:32.147162"}],"q":"_/clock"}]}\n'


@unittest.skipUnless(os.name == 'posix' and Path('/proc/self/cmdline').exists(),
                     'the fake dolt is a POSIX script that reads /proc (r6, Neon CI); the direct read is Linux-only')
class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'bin').mkdir()
        (self.root / 'deployment.private.json').write_text(json.dumps({'password': PASSWORD, 'port': '3307', 'unit': 'none'}))
        self.seen = self.root / 'seen.json'

    def fake_dolt(self, answer=ANSWER, code=0, stderr=''):
        script = self.root / 'bin' / 'dolt'
        script.write_text(
            '#!%s\n' % sys.executable +
            'import json, os, sys\n'
            'cmdline = open("/proc/self/cmdline", "rb").read().split(b"\\0")\n'
            'sql = sys.stdin.read()\n'
            'json.dump({"cmdline": [c.decode() for c in cmdline if c], "argv": sys.argv[1:], "sql": sql,\n'
            '           "env_password": os.environ.get("DOLT_CLI_PASSWORD"),\n'
            '           "env_carrying_password": sorted(k for k, v in os.environ.items() if v and %r in v)},\n'
            '          open(%r, "w"))\n' % (PASSWORD, str(self.seen)) +
            'sys.stdout.write(%r)\n' % answer +
            'sys.stderr.write(%r)\n' % stderr +
            'sys.exit(%d)\n' % code)
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def test_the_password_is_only_in_the_environment_and_the_sql_on_stdin(self):
        self.fake_dolt()
        answer = direct.run_batch(self.root, 'START TRANSACTION READ ONLY;\nSELECT 1;\nCOMMIT;\n')
        self.assertEqual({'_/clock': [{'t': '2026-12-03 16:21:32.147162'}]}, answer)
        seen = json.loads(self.seen.read_text())
        self.assertEqual(PASSWORD, seen['env_password'])
        for where in ('cmdline', 'argv'):
            with self.subTest(where=where):
                self.assertFalse([part for part in seen[where] if PASSWORD in part], seen[where])
        self.assertEqual(['--host', '127.0.0.1', '--port', '3307', '--no-tls', '--user', 'root', 'sql',
                          '--result-format', 'json'], seen['argv'])
        self.assertIn('START TRANSACTION READ ONLY;', seen['sql'])
        self.assertNotIn(PASSWORD, seen['sql'])

    def test_a_failed_read_says_one_fixed_sentence(self):
        leak = 'Error 1045: access denied for root:%s@tcp(127.0.0.1:3307)/big' % PASSWORD
        self.fake_dolt(answer='', code=1, stderr=leak)
        with self.assertRaises(direct.DirectReadFailed) as failed:
            direct.run_batch(self.root, 'SELECT 1;')
        for text in (str(failed.exception), repr(failed.exception)):
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn('tcp(', text)
        self.assertEqual('The direct read failed', str(failed.exception))
        self.assertIsNone(failed.exception.__cause__)
        self.assertTrue(failed.exception.__suppress_context__)

    def test_an_answer_that_is_not_tagged_rows_is_a_failed_read(self):
        self.fake_dolt(answer='{"rows": [{"x": 1}]}\n')
        with self.assertRaises(direct.DirectReadFailed):
            direct.run_batch(self.root, 'SELECT 1;')

    def test_a_port_that_is_not_digits_is_refused_before_a_process_starts(self):
        self.fake_dolt()
        (self.root / 'deployment.private.json').write_text(json.dumps({'password': PASSWORD, 'port': '3307 --x', 'unit': 'none'}))
        with self.assertRaises(direct.DirectReadFailed):
            direct.run_batch(self.root, 'SELECT 1;')
        self.assertFalse(self.seen.exists())


    def test_only_dolt_cli_password_carries_the_password(self):
        # r7 (codexrev 7): admin.environment also gives the password to BEADS_DOLT_PASSWORD; the direct dolt client
        # gets it ONLY as DOLT_CLI_PASSWORD.
        self.fake_dolt()
        direct.run_batch(self.root, 'START TRANSACTION READ ONLY;\nSELECT 1;\nCOMMIT;\n')
        seen = json.loads(self.seen.read_text())
        self.assertEqual(['DOLT_CLI_PASSWORD'], seen['env_carrying_password'])

if __name__ == '__main__':
    unittest.main()
