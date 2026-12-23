"""Exact tmux targets in the reference nudge supervisor (kittrial-5bb.755).

tmux matches a bare session name by PREFIX: with only ``a2`` running, ``-t a`` reaches ``a2``. The supervisor
therefore accepts only an exact target (``=SESSION:``, ``=SESSION:W.P`` or a ``%N`` pane id), refuses any other
at config load with a sentence that never holds the token, and says a terminal exists only when tmux printed a
pane id for it (tmux 3.2a answers ``display-message -p -t =gone:`` with rc 0 and no output).
"""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tools' / 'nudge'))

import supervisor

TOKEN = 'tok-secret-7f3a9c1e5b'
LANE = 'usr_0123456789abcdef'
GOOD = ('=a:', '=a:0.1', '=orc-x_2:3.0', '%12')
BAD = ('a', 'a2', '=a', 'a:', '=a:1', '=a:x.y', '=a:0.', '%', '%1x', '', ' =a:', '=a:\n', '=:', TOKEN)


def rule():
    """The module's exact-target pattern, or None where the module has none (the unchanged base)."""
    return getattr(supervisor, 'EXACT_TARGET', None)


def config(target):
    return {'server': 'https://x.invalid', 'token': TOKEN,
            'lanes': {LANE: {'target': target, 'harness': 'copilot', 'prompt': r'^> $', 'start_command': ['copilot']}}}


@unittest.skipUnless(os.name == 'posix', 'the config is checked on POSIX only')
class ConfigTargetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'nudge.json'

    def write(self, target):
        self.path.write_text(json.dumps(config(target)), encoding='utf-8')
        os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)

    def start(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = supervisor.main(['--config', str(self.path), '--once'])
        return code, out.getvalue() + err.getvalue()

    def test_u1_an_exact_target_is_accepted(self):
        self.assertIsNotNone(rule(), 'the supervisor has no exact-target rule')
        for target in GOOD:
            with self.subTest(target=target):
                self.assertIsNotNone(rule().fullmatch(target))
                self.write(target)
                self.assertEqual(target, supervisor.load_config(str(self.path))['lanes'][LANE]['target'])
                self.assertEqual(target, supervisor.TmuxTerminal(target).target)

    def test_u2_any_other_target_is_refused_at_load_without_the_token_and_main_returns_2(self):
        for target in BAD:
            with self.subTest(target=target):
                if rule() is not None:
                    self.assertIsNone(rule().fullmatch(target))
                self.write(target)
                with self.assertRaises(supervisor.Refused) as refused:
                    supervisor.load_config(str(self.path))
                sentence = str(refused.exception)
                self.assertIn('exact', sentence)
                self.assertIn('=SESSION:', sentence)
                self.assertNotIn(TOKEN, sentence)
                code, shown = self.start()
                self.assertEqual(2, code)
                self.assertIn('refused to start', shown)
                self.assertIn('exact', shown)
                self.assertNotIn(TOKEN, shown)


class AdapterTargetTests(unittest.TestCase):
    def test_u3_the_adapter_refuses_a_target_that_is_not_exact(self):
        for target in BAD:
            with self.subTest(target=target):
                with self.assertRaises(ValueError) as refused:
                    supervisor.TmuxTerminal(target)
                self.assertNotIn(TOKEN, str(refused.exception))
                self.assertIn('exact', str(refused.exception))

    def test_u4_a_terminal_exists_only_when_tmux_printed_a_pane_id(self):
        for answer, exists in (((0, ''), False), ((0, '\n'), False), ((0, '%3\n'), True), ((1, '%3\n'), False),
                               ((1, ''), False), ((0, 'a2\n'), False), ((0, '%3 %4\n'), False)):
            with self.subTest(answer=answer):
                terminal = supervisor.TmuxTerminal('=a:')
                terminal._run = lambda *args, answer=answer: answer
                self.assertEqual(exists, terminal.exists())


@unittest.skipUnless(shutil.which('tmux'), 'tmux is not installed')
class PrivateServerTests(unittest.TestCase):
    """R1: a private tmux server (its own -L socket name, TMUX_TMPDIR in a temporary directory)."""

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix='nudge-target-')
        self.addCleanup(shutil.rmtree, self.base, True)
        self.env = dict(os.environ, TMUX_TMPDIR=self.base)
        self.env.pop('TMUX', None)
        # The adapter takes one executable: a wrapper that pins the private server.
        self.wrapper = os.path.join(self.base, 'tmux-private')
        with open(self.wrapper, 'w', encoding='utf-8') as handle:
            handle.write('#!/bin/sh\nTMUX_TMPDIR=%s; export TMUX_TMPDIR; unset TMUX\nexec %s -L k755r1 "$@"\n'
                         % (self.base, shutil.which('tmux')))
        os.chmod(self.wrapper, 0o700)
        self.addCleanup(self.tmux, 'kill-server')

    def tmux(self, *args):
        done = subprocess.run([self.wrapper] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=self.env, timeout=15)
        return done.returncode, done.stdout.decode('utf-8', 'replace')

    def shown(self, session):
        return self.tmux('capture-pane', '-p', '-t', '=%s:' % session)[1]

    def test_r1_an_exact_target_reaches_only_its_session_and_nothing_once_it_is_gone(self):
        for session in ('a', 'a2'):
            self.assertEqual(0, self.tmux('new-session', '-d', '-s', session, '-x', '120', '-y', '20', 'cat')[0])
        time.sleep(0.3)
        self.tmux('send-keys', '-t', '=a2:', '-l', 'MARK-A2')
        self.tmux('send-keys', '-t', '=a2:', 'Enter')
        time.sleep(0.3)
        before = self.shown('a2')
        self.assertIn('MARK-A2', before)

        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        self.assertTrue(terminal.exists())
        self.assertTrue(terminal.type_line('hello-a'))
        time.sleep(0.3)
        self.assertIn('hello-a', terminal.screen())
        self.assertNotIn('MARK-A2', terminal.screen())
        self.assertEqual(before, self.shown('a2'))

        self.assertEqual(0, self.tmux('kill-session', '-t', '=a')[0])
        self.assertEqual(1, self.tmux('has-session', '-t', '=a')[0])
        self.assertFalse(terminal.exists())
        self.assertFalse(terminal.type_line('after-kill'))
        self.assertIsNone(terminal.foreground())
        time.sleep(0.3)
        self.assertEqual(before, self.shown('a2'))
        self.assertEqual(0, self.tmux('has-session', '-t', '=a2')[0])


if __name__ == '__main__':
    unittest.main()
