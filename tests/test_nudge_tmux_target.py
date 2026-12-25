"""Exact tmux targets in the reference nudge supervisor (kittrial-5bb.755).

The supervisor accepts two targets, ``=SESSION:`` (SESSION is 1 to 64 of ``A-Z a-z 0-9 _ -``) and a ``%N`` pane
id, and refuses any other at config load and at construction with a fixed sentence that holds no operator text.
Every adapter call first asks tmux whose pane the target is, checks the answer against the target, and then acts
by that pane id only. One request finds its pane once and keeps it: a target that names a session is not looked up
again, so another pane that becomes the active one is never typed to (R755-08). On tmux 3.2a a lookup that misses can still answer rc 0 with nothing, or with another pane.
"""
import contextlib
import io
import json
import os
import shlex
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

import nudge_messages
import supervisor

TOKEN = 'tok-secret-7f3a9c1e5b'
LANE = 'usr_0123456789abcdef'
#: The lookup: session, pane, and which server answered (R755-13). The fakes answer as server pid 100, started at 200.
RESOLVE = '#{session_name} #{pane_id} #{pid} #{start_time}'
GOOD = ('=a:', '=orc-x_2:', '=-:', '=0:', '=' + 'A' * 64 + ':', '%0', '%12')
BAD = ('a', 'a2', '=a', 'a:', '=a:1', '=a:x.y', '=a:0.', '%', '%1x', '', ' =a:', '=a:\n', '=:', TOKEN,
       # S1: a window and pane by number is no longer a form.
       '=a:0.1', '=a2:1.0', '=orc-x_2:3.0', '%1.0', '%\u0661',
       # S2 (R755-02): a name tmux can read as an id, and any sigil.
       '=$0:', '=@1:', '=%1:', '=a$:', '=a@b:', '=a%:', '$0', '@1',
       # S2 (R755-04): edge and inner whitespace, DEL, NEL, NBSP, other controls, surrogates; then other text.
       '= a:', '=a :', '= :', '=a b:', '=\ta:', '=a\n:', '=a\x7f:', '=\x7f:', '=a\x85:', '=\x85a:', '=\xa0a:', '=a\xa0:',
       '=a\x00:', '=a\x1b:', '=a\x9f:', '=\ud800:', '=a\udfff:', '=\xe9:', '=\u0661:', '=a*:', '=a=:', '=a.b:',
       '=' + 'A' * 65 + ':')


def setting(target, **more):
    return dict({'target': target, 'harness': 'copilot', 'prompt': r'^> $', 'start_command': ['copilot']}, **more)


def config(*targets):
    lanes = {LANE if number == 0 else 'lane-key-%d' % number: setting(target) for number, target in enumerate(targets)}
    return {'server': 'https://x.invalid', 'token': TOKEN, 'lanes': lanes}


def wait_for(ready, seconds=10):
    deadline = time.monotonic() + seconds
    while not ready():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


@unittest.skipUnless(os.name == 'posix', 'the config is checked on POSIX only')
class ConfigTargetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'nudge.json'

    def write(self, value):
        self.path.write_text(json.dumps(value), encoding='utf-8')
        os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)

    def start(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = supervisor.main(['--config', str(self.path), '--once'])
            except Exception as error:
                self.fail('main raised %s, it did not refuse' % type(error).__name__)
        return code, out.getvalue() + err.getvalue()

    def refusal(self):
        """The sentence load_config refuses with; any other result, or any other exception, is a failure."""
        try:
            supervisor.load_config(str(self.path))
        except supervisor.Refused as refused:
            return str(refused)
        except Exception as error:
            self.fail('load_config raised %s, not Refused' % type(error).__name__)
        self.fail('load_config accepted the config')

    def test_u1_an_exact_target_is_accepted(self):
        for target in GOOD:
            with self.subTest(target=target):
                self.write(config(target))
                self.assertEqual(target, supervisor.load_config(str(self.path))['lanes'][LANE]['target'])
                self.assertEqual(target, supervisor.TmuxTerminal(target).target)

    def test_u2_any_other_target_is_refused_at_load_with_the_fixed_sentence_and_main_returns_2(self):
        for target in BAD:
            with self.subTest(target=ascii(target)):
                self.write(config(target))
                sentence = self.refusal()
                self.assertEqual('lane 1: ' + supervisor.TARGET_RULE, sentence)
                self.assertEqual((2, 'nudge supervisor: refused to start: %s\n' % sentence), self.start())

    def test_u5_the_rule_sentence_names_the_two_forms_and_no_other(self):
        self.assertIn('=SESSION:', supervisor.TARGET_RULE)
        self.assertIn('%N', supervisor.TARGET_RULE)
        self.assertNotIn('W.P', supervisor.TARGET_RULE)

    def test_u6_a_refusal_names_the_lane_by_position_and_never_repeats_operator_text(self):
        # One string is the lane key, the target, the harness, the prompt and the token (R755-05).
        text = 'zq-collision-51d0'
        for label, broken in (('the target', setting(text)), ('the shape', {'target': text}),
                              ('no setting', text),
                              ('an empty prompt', setting('=a:', harness=text, prompt=' ')),
                              ('a prompt that is no pattern', setting('=a:', prompt='(' + text))):
            for position in (1, 3):
                with self.subTest(label=label, position=position):
                    lanes = {'key-%d' % number: setting('=a:') for number in range(1, position)}
                    lanes[text] = broken
                    self.write({'server': 'https://x.invalid', 'token': text, 'lanes': lanes})
                    code, shown = self.start()
                    self.assertEqual(2, code)
                    self.assertIn('refused to start', shown)
                    self.assertNotIn(text, shown)
                    self.assertNotIn('key-', shown)
                    if label != 'a prompt that is no pattern':
                        self.assertIn('lane %d' % position, self.refusal())
                        self.assertNotIn(text, self.refusal())


    def refused_command(self, command):
        lanes = {'key-1': setting('=a:'), 'key-2': setting('=a:', start_command=command)}
        self.write({'server': 'https://x.invalid', 'token': TOKEN, 'lanes': lanes})
        sentence = self.refusal()
        self.assertEqual('lane 2: ' + supervisor.COMMAND_RULE, sentence)
        self.assertEqual((2, 'nudge supervisor: refused to start: %s\n' % sentence), self.start())

    def test_u9_a_start_command_that_is_not_a_list_of_strings_is_refused_at_load(self):
        # R755-11: such a command raised in the middle of a claimed request, which was then never answered.
        for command in (42, 0, True, False, None, '', 'copilot --resume', {}, {'copilot': 1}, [], [42], [None],
                        ['copilot', 7], [['copilot']], ['zq-operator-text', {}]):
            with self.subTest(command=command):
                self.refused_command(command)

    def test_u9_a_start_command_no_process_can_be_given_is_refused_at_load(self):
        for command in (['copilot', 'a\0b'], ['\ud800']):
            with self.subTest(command=ascii(command)):
                self.refused_command(command)

    def test_u10_a_start_command_word_that_is_not_strict_utf8_is_refused_at_load(self):
        # C-R755-21: os.fsencode accepts a surrogate-escaped byte on Linux, but such a word reaches tmux's command
        # language as text that is not UTF-8, and tmux 3.2a then stopped answering. It is refused at load instead.
        marker = 'zq-operator-51d0'
        for command in (['copilot', os.fsdecode(b'ab\xff')], [os.fsdecode(b'ab\xff')],
                        ['copilot', '--resume', marker + os.fsdecode(b'\xff')], ['copilot', marker + '\udc80'],
                        [marker + '\udcfe', 'x']):
            with self.subTest(command=ascii(command)):
                self.refused_command(command)
                code, shown = self.start()
                self.assertNotIn(marker, shown)

    def test_u10_a_start_command_whose_program_starts_with_a_dash_is_refused_at_load(self):
        # C-R755-20: respawn-pane would read the program as one of its own options.
        for command in (['-x'], ['--resume'], ['-'], ['-zq-operator-text', 'a'], ['--', 'copilot']):
            with self.subTest(command=command):
                lanes = {'key-1': setting('=a:'), 'key-2': setting('=a:', start_command=command)}
                self.write({'server': 'https://x.invalid', 'token': TOKEN, 'lanes': lanes})
                sentence = self.refusal()
                self.assertIn('give the program as a path', sentence)
                self.assertEqual('lane 2: ' + supervisor.PROGRAM_RULE, sentence)
                self.assertNotIn('zq-operator', sentence)
                self.assertEqual((2, 'nudge supervisor: refused to start: %s\n' % sentence), self.start())

    def test_u10_a_dash_after_the_program_or_a_program_given_as_a_path_loads(self):
        for command in (['./-x'], ['/usr/local/bin/-x', '-y'], ['copilot', '-x', '--', '-']):
            with self.subTest(command=command):
                lanes = {'key-1': setting('=a:', start_command=command)}
                self.write({'server': 'https://x.invalid', 'token': TOKEN, 'lanes': lanes})
                self.assertEqual(lanes, supervisor.load_config(str(self.path))['lanes'])

    def test_u9_a_lane_with_a_list_of_strings_or_with_no_start_command_loads(self):
        lanes = {'key-1': setting('=a:', start_command=['copilot', '--resume', "it's \xe9", '']), 'key-2': setting('=a:')}
        del lanes['key-2']['start_command']
        self.write({'server': 'https://x.invalid', 'token': TOKEN, 'lanes': lanes})
        self.assertEqual(lanes, supervisor.load_config(str(self.path))['lanes'])


class AdapterTargetTests(unittest.TestCase):
    def test_u3_the_adapter_refuses_a_target_that_is_not_exact(self):
        for target in BAD:
            with self.subTest(target=ascii(target)):
                try:
                    supervisor.TmuxTerminal(target)
                except Exception as error:
                    self.assertEqual((ValueError, supervisor.TARGET_RULE), (type(error), str(error)))
                else:
                    self.fail('the adapter accepted the target')

    def test_u4_a_terminal_exists_only_when_tmux_answers_with_the_target_itself(self):
        for target, answer, exists in (
                ('=a:', (0, 'a %3 100 200\n'), True), ('=a:', (1, 'a %3 100 200\n'), False), ('=a:', (0, ''), False),
                ('=a:', (0, ' \n'), False), ('=a:', (0, '%3 100 200\n'), False), ('=a:', (0, 'a2 %3 100 200\n'), False),
                ('=a:', (0, 'A %3 100 200\n'), False), ('=a:', (0, 'a  100 200\n'), False), ('=a:', (0, 'a 3 100 200\n'), False),
                ('=a:', (0, 'a %3 %4 100 200\n'), False), ('=a:', (0, 'a %3 100 200\na %4 100 200\n'), False),
                ('=a:', (0, ' a %3 100 200\n'), False),
                ('%3', (0, 'any name %3 100 200\n'), True), ('%3', (1, 'a %3 100 200\n'), False),
                ('%3', (0, 'a %4 100 200\n'), False), ('%3', (0, 'a %33 100 200\n'), False),
                ('%3', (0, 'x %3 %4 100 200\n'), False), ('%3', (0, ' \n'), False), ('%3', (0, ''), False),
                # R755-13: an answer that does not say which server it came from is no answer.
                ('=a:', (0, 'a %3\n'), False), ('%3', (0, 'a %3\n'), False), ('%3', (0, 'a %3 100\n'), False),
                ('%3', (0, 'a %3 x 200\n'), False)):
            with self.subTest(target=target, answer=answer):
                terminal = supervisor.TmuxTerminal(target)
                terminal._run = lambda *args, answer=answer: answer
                self.assertEqual(exists, terminal.exists())

    CALLS = (('foreground', (), None), ('screen', (), ''), ('blocked', (), True), ('type_line', ('hi',), False),
             ('restart', (['cat'],), False))

    def test_u7_every_call_resolves_first_and_then_acts_by_the_pane_id_only(self):
        for name, args, _ in self.CALLS:
            with self.subTest(call=name):
                terminal, calls = supervisor.TmuxTerminal('=a:'), []
                terminal._run = lambda *sent: calls.append(sent) or (0, 'a %3 100 200\n')
                getattr(terminal, name)(*args)
                self.assertEqual(('display-message', '-p', '-t', '=a:', RESOLVE), calls[0])
                self.assertEqual(2, len(calls))
                self.assertEqual('%3', calls[1][calls[1].index('-t') + 1])
                self.assertNotIn('=a:', ' '.join(calls[1]))

    def test_u8_an_answer_that_is_not_the_target_acts_on_nothing(self):
        for target, answer in (('=a:', (0, ' \n')), ('=a:', (0, 'a2 %3 100 200\n')), ('=a:', (1, '')),
                               ('%3', (0, 'a %4 100 200\n'))):
            for name, args, nothing in self.CALLS:
                with self.subTest(target=target, answer=answer, call=name):
                    terminal, calls = supervisor.TmuxTerminal(target), []
                    terminal._run = lambda *sent, answer=answer: calls.append(sent) or answer
                    self.assertEqual(nothing, getattr(terminal, name)(*args))
                    self.assertEqual([('display-message', '-p', '-t', target, RESOLVE)], calls)


class FakeApi:
    def __init__(self, message):
        self.message, self.answers = message, []

    def heartbeat(self, lanes):
        pass

    def pending(self):
        return [{'id': 'nudge-' + '0' * 24, 'lane': LANE, 'message': self.message,
                 'message_set': nudge_messages.MESSAGE_SET}]

    def claim(self, nudge_id):
        return {'claimed': True}

    def outcome(self, nudge_id, outcome, detail=None):
        self.answers.append((outcome, detail))


def request(terminal, message, **lane):
    """One request through the real Supervisor, on a clock that does not wait: the outcomes, the lanes that count
    as typed to (the coalescing stamps), and how many times it waited."""
    now, waits = [1000.0], []
    api, one = FakeApi(message), {'server': 'https://x.invalid', 'token': TOKEN, 'lanes': {LANE: setting('=a:', **lane)}}

    def sleep(seconds):
        waits.append(seconds)
        now[0] += 20
    carrier = supervisor.Supervisor(api, one, {LANE: terminal}, clock=lambda: now[0], sleep=sleep, log=lambda line: None)
    carrier.poll()
    return api.answers, sorted(carrier.typed), len(waits)


def carried(terminal, message, **lane):
    return request(terminal, message, **lane)[0]


class OutcomeTests(unittest.TestCase):
    """C1: no session is ``failed no-session`` on both paths, also when it goes away between two looks."""

    class Fake(supervisor.Terminal):
        def __init__(self, present, screen='> ', typed=True, restarts=None):
            self.present, self.shown, self.takes, self.restarts = list(present), screen, typed, restarts
            self.restarted = 0

        def exists(self):
            return self.present.pop(0) if len(self.present) > 1 else self.present[0]

        def foreground(self):
            return 'copilot'

        def screen(self):
            return self.shown

        def type_line(self, text):
            return self.takes

        def restart(self, command):
            self.restarted += 1
            return self.restarts

    def test_c1_a_restart_with_no_session_is_no_session_and_restarts_nothing(self):
        terminal = self.Fake([False])
        self.assertEqual([('failed', 'no-session')], carried(terminal, 'restart'))
        self.assertEqual(0, terminal.restarted)

    def test_c1_a_restart_that_found_no_session_when_it_acted_is_no_session(self):
        self.assertEqual([('failed', 'no-session')], carried(self.Fake([True, False], restarts=False), 'restart'))

    def test_c2_a_restart_the_terminal_declined_while_it_is_still_there_is_start_failed_at_once(self):
        # R755-09: nothing was started, so there is no prompt to wait for and nothing to type to.
        self.assertEqual(([('failed', 'start-failed')], [], 0), request(self.Fake([True], restarts=False), 'restart'))

    def test_c2_a_session_that_goes_away_while_a_restart_waits_for_the_prompt_is_no_session(self):
        # R755-08: gone at any step is no-session. Still there without its prompt stays start-failed.
        self.assertEqual([('failed', 'no-session')], carried(self.Fake([True, True, False], screen=''), 'restart'))
        self.assertEqual([('failed', 'start-failed')], carried(self.Fake([True], screen=''), 'restart'))

    def test_c1_a_session_that_goes_away_after_the_first_look_is_no_session(self):
        for label, terminal in (('before the prompt check', self.Fake([True, False], screen='')),
                                ('before the typing', self.Fake([True, False], typed=False))):
            with self.subTest(label=label):
                self.assertEqual([('failed', 'no-session')], carried(terminal, 'resume'))


    def test_c3_the_five_minutes_count_from_the_typing_not_from_the_request(self):
        # R755-17: the restart waits three seconds of the fake clock (20 s each) before its prompt appears.
        class Slow(self.Fake):
            def __init__(self):
                super().__init__([True], restarts=True)
                self.screens = ['', '', '', '> ']

            def screen(self):
                return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        now, terminal = [1000.0], Slow()
        api = FakeApi('restart')
        one = {'server': 'https://x.invalid', 'token': TOKEN, 'lanes': {LANE: setting('=a:')}}

        def sleep(seconds):
            now[0] += 20
        carrier = supervisor.Supervisor(api, one, {LANE: terminal}, clock=lambda: now[0], sleep=sleep,
                                        log=lambda line: None)
        carrier.poll()
        self.assertEqual([('restarted', None)], api.answers)
        self.assertEqual({LANE: 1060.0}, carrier.typed)
        # 359 s after the request came, 299 s after the typing: still within the five minutes.
        now[0] = 1060.0 + 299
        api.message, api.answers = 'resume', []
        carrier.poll()
        self.assertEqual([('coalesced', None)], api.answers)
        self.assertEqual(1, terminal.restarted)


def private_tmux(path, base, executable):
    """Write a wrapper that runs ``executable`` on a private server only: the adapter takes one executable."""
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('#!/bin/sh\nTMUX_TMPDIR=%s; export TMUX_TMPDIR; unset TMUX\nexec %s -f /dev/null -L k755r2 "$@"\n'
                     % (shlex.quote(base), shlex.quote(executable)))
    os.chmod(path, 0o700)


@unittest.skipUnless(shutil.which('tmux'), 'tmux is not installed')
class PrivateServerTests(unittest.TestCase):
    """A private tmux server (its own -L socket name, TMUX_TMPDIR in a temporary directory)."""

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix='nudge-target-')
        self.addCleanup(shutil.rmtree, self.base, True)
        self.wrapper = os.path.join(self.base, 'tmux-private')
        private_tmux(self.wrapper, self.base, shutil.which('tmux'))
        self.addCleanup(self.tmux, 'kill-server')

    def tmux(self, *args):
        done = subprocess.run([self.wrapper] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        return done.returncode, done.stdout.decode('utf-8', 'replace')

    def must(self, *args):
        code, out = self.tmux(*args)
        self.assertEqual(0, code, args)
        return out.strip()

    def start(self, *command):
        """Run a tmux command that starts one pane running ``cat``; its pane id, once ``cat`` is in front."""
        pane = self.must(*command, '-P', '-F', '#{pane_id}', 'cat')
        self.assertTrue(wait_for(lambda: self.must('display-message', '-p', '-t', pane, '#{pane_current_command}') == 'cat'))
        return pane

    def session(self, name):
        return self.start('new-session', '-d', '-s', name, '-x', '120', '-y', '20')

    def mark(self, pane, text):
        self.must('send-keys', '-t', pane, '-l', text)
        self.must('send-keys', '-t', pane, 'Enter')
        self.assertTrue(wait_for(lambda: self.shown(pane).count(text) == 2), 'the pane never showed its marker')

    def shown(self, pane):
        return self.must('capture-pane', '-p', '-t', pane)

    def terminal(self, target):
        """An adapter on ``target`` even where both guards refuse it: what is tested here is the lookup itself."""
        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        terminal.target = target
        return terminal

    def panes(self):
        return self.must('list-panes', '-a', '-F', '#{session_name} #{window_index} #{pane_id} #{pane_pid}')

    def assert_no_session(self, target, panes):
        """Neither request reaches any pane, and each is answered ``failed no-session``."""
        before = {pane: self.shown(pane) for pane in panes}
        listed = self.panes()
        for message in ('resume', 'restart'):
            with self.subTest(target=target, message=message):
                answers = carried(self.terminal(target), message, harness='cat', prompt='.*', start_command=['cat'])
                time.sleep(0.2)
                self.assertEqual([('failed', 'no-session')], answers)
                self.assertEqual(before, {pane: self.shown(pane) for pane in panes})
                self.assertEqual(listed, self.panes())
        with self.subTest(target=target, call='exists and type_line'):
            self.assertFalse(self.terminal(target).exists())
            self.assertFalse(self.terminal(target).type_line('direct'))
            time.sleep(0.2)
            self.assertEqual(before, {pane: self.shown(pane) for pane in panes})

    def test_r1_an_exact_target_reaches_only_its_session_and_nothing_once_it_is_gone(self):
        first, second = self.session('a'), self.session('a2')
        self.mark(second, 'MARK-A2')
        before = self.shown(second)
        for target, text in (('=a:', 'by-name'), (first, 'by-pane')):
            terminal = supervisor.TmuxTerminal(target, tmux=self.wrapper)
            self.assertTrue(terminal.exists())
            self.assertEqual('cat', terminal.foreground())
            self.assertTrue(terminal.type_line(text))
            self.assertTrue(wait_for(lambda: text in terminal.screen()))
            self.assertNotIn('MARK-A2', terminal.screen())
        self.assertEqual([('restarted', None)], carried(self.terminal('=a:'), 'restart', harness='cat', prompt='.*',
                                                        start_command=['sh', '-c', 'echo ready; exec cat']))
        self.assertEqual(before, self.shown(second))
        self.must('kill-session', '-t', '=a')
        for target in ('=a:', first):
            self.assert_no_session(target, [second])

    def test_r2_a_missing_window_or_pane_types_nothing_and_is_no_session(self):
        # R755-01 and R755-03: with no window 1, "1" finds the window NAMED 123long; a missing one finds the active one.
        old = self.session('a2')
        pane = self.start('new-window', '-d', '-t', '=a2:5', '-n', '123long')
        self.must('kill-pane', '-t', old)
        self.mark(pane, 'MARK-5')
        for target in ('=a2:1.0', '=a2:5.9', '=a2:8.0', '%999'):
            self.assert_no_session(target, [pane])

    def test_r3_a_session_named_like_an_id_does_not_reach_the_session_with_that_id(self):
        # R755-02: a2 is the first session, so its id is $0; the second one is literally NAMED $0.
        first, second = self.session('a2'), self.session('$0')
        self.assertEqual('$0', self.must('display-message', '-p', '-t', first, '#{session_id}'))
        self.assertEqual('$0', self.must('display-message', '-p', '-t', second, '#{session_name}'))
        self.mark(first, 'MARK-A2')
        self.mark(second, 'MARK-ID')
        self.assert_no_session('=$0:', [first, second])

    def test_r4_a_session_replaced_after_the_lookup_is_not_typed_to(self):
        self.session('a')
        self.session('a2')
        terminal, run, fresh = supervisor.TmuxTerminal('=a:', tmux=self.wrapper), None, []
        run = terminal._run

        def swap(*args):
            answer = run(*args)
            if not fresh:
                self.must('kill-session', '-t', '=a')
                fresh.append(self.session('a'))
            return answer
        terminal._run = swap
        self.assertFalse(terminal.type_line('for-the-old-one'))
        time.sleep(0.2)
        self.assertNotIn('for-the-old-one', self.shown(fresh[0]))

    CAT = {'harness': 'cat', 'prompt': '.*', 'start_command': ['sh', '-c', 'echo ready; exec cat']}

    def hooked(self, target, command, action, before=False):
        """An adapter on ``target`` that runs ``action`` once, next to the first tmux ``command`` it sends."""
        terminal, sent, done = supervisor.TmuxTerminal(target, tmux=self.wrapper), [], []
        run = terminal._run

        def hook(*args):
            sent.append(args)
            now = args[0] == command and not done
            if now:
                done.append(True)
                if before:
                    action()
            answer = run(*args)
            if now and not before:
                action()
            return answer
        terminal._run = hook
        self.addCleanup(lambda: self.assertTrue(done, 'the hook never ran'))
        return terminal, sent

    def pid(self, pane):
        return self.must('display-message', '-p', '-t', pane, '#{pane_pid}')

    def fresh(self, name):
        """A new session ``name``, whatever an earlier case left; session ``keep`` holds the server up."""
        if self.tmux('has-session', '-t', '=keep')[0] != 0:
            self.session('keep')
        self.tmux('kill-session', '-t', '=' + name)
        return self.session(name)

    def two_panes(self, where):
        """Session ``a`` with its checked pane active and marked, and another marked pane in ``where``."""
        checked = self.fresh('a')
        other = self.start(where, '-d', '-t', checked if where == 'split-window' else '=a:')
        self.mark(checked, 'MARK-CHECKED')
        self.mark(other, 'MARK-OTHER')
        return checked, other

    def activate(self, pane):
        self.must('select-window', '-t', pane)
        self.must('select-pane', '-t', pane)
        self.assertEqual(pane, self.must('display-message', '-p', '-t', '=a:', '#{pane_id}'))

    def test_r6_another_pane_made_active_after_the_prompt_check_is_not_typed_to(self):
        # R755-08. The pane that passed the check is still there at its prompt, so it is the one that gets the text.
        for where in ('new-window', 'split-window'):
            with self.subTest(where=where):
                checked, other = self.two_panes(where)
                before = self.shown(other)
                terminal, sent = self.hooked('=a:', 'capture-pane', lambda: self.activate(other))
                answers = carried(terminal, 'resume', **self.CAT)
                text = nudge_messages.TEXTS['resume']
                # Each pane is joined to one line: the text is longer than the pane is wide.
                self.assertTrue(wait_for(lambda: any(text in self.shown(pane).replace('\n', '') for pane in (checked, other))))
                time.sleep(0.2)
                self.assertEqual(before, self.shown(other))
                self.assertIn(text, self.shown(checked).replace('\n', ''))
                self.assertEqual([('delivered', None)], answers)

    def test_r6_when_the_checked_pane_goes_away_the_pane_that_becomes_active_is_not_typed_to(self):
        for where in ('new-window', 'split-window'):
            for message, command in (('resume', 'capture-pane'), ('resume', 'if-shell'), ('restart', 'capture-pane')):
                with self.subTest(where=where, message=message, command=command):
                    checked, other = self.two_panes(where)
                    before, pid = self.shown(other), self.pid(other)
                    terminal, sent = self.hooked('=a:', command, lambda: self.must('kill-pane', '-t', checked),
                                                 before=command == 'if-shell')
                    result = request(terminal, message, **self.CAT)
                    time.sleep(0.2)
                    self.assertEqual(other, self.must('display-message', '-p', '-t', '=a:', '#{pane_id}'))
                    self.assertEqual((before, pid), (self.shown(other), self.pid(other)))
                    self.assertEqual(([('failed', 'no-session')], []), result[:2])

    def test_r6_a_restart_respawns_waits_for_and_types_to_the_pane_it_found_first(self):
        checked, other = self.two_panes('new-window')
        before, pid, old = self.shown(other), self.pid(other), self.pid(checked)
        terminal, sent = self.hooked('=a:', 'display-message', lambda: self.activate(other))
        answers = carried(terminal, 'restart', **self.CAT)
        time.sleep(0.2)
        self.assertEqual((before, pid), (self.shown(other), self.pid(other)))
        self.assertNotEqual(old, self.pid(checked))
        self.assertEqual([('restarted', None)], answers)

    def test_r6_one_request_looks_its_target_up_once(self):
        pane = self.session('a')
        self.mark(pane, 'MARK')
        for message in ('resume', 'restart'):
            with self.subTest(message=message):
                terminal, sent = self.hooked('=a:', 'display-message', lambda: None)
                carried(terminal, message, **self.CAT)
                targets = [args[args.index('-t') + 1] for args in sent]
                self.assertEqual(['=a:'] + [pane] * (len(targets) - 1), targets)

    def test_r7_a_pane_removed_just_before_the_respawn_is_no_session(self):
        # R755-09: tmux refuses the respawn, nothing was started, so nothing is waited for.
        for by_name in (True, False):
            with self.subTest(by_name=by_name):
                keep, pane = self.fresh('a2'), self.fresh('a')
                before = self.shown(keep)
                # The respawn is the branch of the if-shell that checks the server (R755-13).
                terminal, sent = self.hooked('=a:' if by_name else pane, 'if-shell',
                                             lambda: self.must('kill-pane', '-t', pane), before=True)
                self.assertEqual(([('failed', 'no-session')], [], 0), request(terminal, 'restart', **self.CAT))
                self.assertEqual(before, self.shown(keep))

    def test_r7_a_respawn_tmux_refuses_on_a_pane_that_is_there_is_start_failed(self):
        # The harness that was there is still at its prompt: it must not be taken for a restarted one.
        pane = self.session('a')
        self.mark(pane, 'MARK')
        before, pid = self.shown(pane), self.pid(pane)
        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        run = terminal._run
        # The respawn is the branch of an if-shell on the server check (R755-13): tmux answers that command rc 1.
        terminal._run = lambda *args: (1, '') if 'respawn-pane' in ' '.join(args) else run(*args)
        self.assertEqual(([('failed', 'start-failed')], [], 0), request(terminal, 'restart', **self.CAT))
        time.sleep(0.2)
        self.assertEqual((before, pid), (self.shown(pane), self.pid(pane)))

    def input_off(self, pane):
        self.must('select-pane', '-d', '-t', pane)
        self.assertEqual('1 0 0', self.must('display-message', '-p', '-t', pane,
                                            '#{pane_input_off} #{pane_in_mode} #{pane_dead}'))

    def test_r8_a_pane_with_its_input_off_is_blocked_and_nothing_counts_as_typed(self):
        # R755-10: tmux drops the keys of such a pane and still answers rc 0.
        pane = self.session('a')
        self.mark(pane, 'MARK')
        before = self.shown(pane)
        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        self.assertFalse(terminal.blocked())
        self.input_off(pane)
        self.assertTrue(terminal.blocked())
        self.assertFalse(terminal.type_line('direct'))
        self.assertEqual(([('failed', 'not-at-prompt')], []), request(terminal, 'resume', **self.CAT)[:2])
        time.sleep(0.2)
        self.assertEqual(before, self.shown(pane))
        self.must('select-pane', '-e', '-t', pane)
        self.assertEqual(([('delivered', None)], [LANE]), request(terminal, 'resume', **self.CAT)[:2])

    def test_r8_input_turned_off_after_the_prompt_check_is_not_delivered(self):
        # Only the condition of the typing command itself can see this one.
        pane = self.session('a')
        self.mark(pane, 'MARK')
        before = self.shown(pane)
        terminal, sent = self.hooked('=a:', 'capture-pane', lambda: self.input_off(pane))
        self.assertEqual(([('failed', 'not-at-prompt')], []), request(terminal, 'resume', **self.CAT)[:2])
        time.sleep(0.2)
        self.assertEqual(before, self.shown(pane))

    def synchronized(self, pane, on):
        self.must('set-window-option', '-t', pane, 'synchronize-panes', 'on' if on else 'off')
        self.assertEqual('1' if on else '0', self.must('display-message', '-p', '-t', pane, '#{pane_synchronized}'))

    def test_r9_a_pane_in_a_window_with_synchronize_panes_on_is_blocked_and_no_pane_gets_the_text(self):
        # R755-12: with the option on, send-keys to the held %N also types into every other pane of the window.
        pane, other = self.two_panes('split-window')  # one window, two panes
        before = (self.shown(pane), self.shown(other))
        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        self.assertFalse(terminal.blocked())
        self.synchronized(pane, True)
        self.assertTrue(terminal.blocked())
        self.assertFalse(terminal.type_line('direct'))
        self.assertEqual(([('failed', 'not-at-prompt')], []), request(terminal, 'resume', **self.CAT)[:2])
        time.sleep(0.2)
        self.assertEqual(before, (self.shown(pane), self.shown(other)))
        self.synchronized(pane, False)
        self.assertEqual(([('delivered', None)], [LANE]), request(terminal, 'resume', **self.CAT)[:2])
        self.assertTrue(wait_for(lambda: self.shown(pane) != before[0]), 'the held pane never got the text')
        time.sleep(0.2)
        self.assertEqual(before[1], self.shown(other))

    def test_r9_synchronize_panes_turned_on_after_the_prompt_check_is_not_delivered(self):
        # Only the condition of the typing command itself can see this one.
        pane, other = self.two_panes('split-window')  # one window, two panes
        before = (self.shown(pane), self.shown(other))
        terminal, sent = self.hooked('=a:', 'capture-pane', lambda: self.synchronized(pane, True))
        self.assertEqual(([('failed', 'not-at-prompt')], []), request(terminal, 'resume', **self.CAT)[:2])
        self.assertIn('if-shell', [args[0] for args in sent])  # it was the typing command that refused
        time.sleep(0.2)
        self.assertEqual(before, (self.shown(pane), self.shown(other)))

    def server(self):
        return tuple(self.must('display-message', '-p', '-t', '=a:', '#{pid} #{start_time}').split())

    def replace_server(self, found):
        """Stop the server and start another one on the same socket with a session ``a`` whose pane is %0 again."""
        old = self.server()
        self.must('kill-server')
        self.assertTrue(wait_for(lambda: self.tmux('has-session')[0] != 0), 'the old server is still there')
        pane = self.session('a')
        self.mark(pane, 'MARK-NEW')
        self.assertEqual('%0', pane)
        self.assertNotEqual(old[0], self.server()[0])
        found.append((pane, self.shown(pane), self.pid(pane)))

    def test_r10_a_pane_held_on_one_server_is_not_typed_to_or_respawned_on_its_replacement(self):
        # R755-13: two lives of the server on the same -L socket, each with its %0. The replacement comes just
        # before the one command that acts, after every earlier check passed on the first server.
        for message in ('resume', 'restart'):
            with self.subTest(message=message):
                first = self.session('a')
                self.assertEqual('%0', first)
                self.mark(first, 'MARK-OLD')
                found = []
                terminal, sent = self.hooked('=a:', 'if-shell', lambda: self.replace_server(found), before=True)
                result = request(terminal, message, **self.CAT)
                time.sleep(0.2)
                pane, before, pid = found[0]
                self.assertEqual((before, pid), (self.shown(pane), self.pid(pane)))
                self.assertEqual(([('failed', 'no-session')], [], 0), result)
                acting = [args for args in sent if args[0] == 'if-shell']
                self.assertEqual(1, len(acting))
                self.assertIn('respawn-pane' if message == 'restart' else 'send-keys', ' '.join(acting[0]))
                self.tmux('kill-server')

    def test_r10_a_held_pane_on_a_replaced_server_is_gone_for_every_look(self):
        # R755-13: the answers of display-message and capture-pane name their server; another one counts as gone.
        self.assertEqual('%0', self.session('a'))
        held, found = supervisor.TmuxTerminal('=a:', tmux=self.wrapper).held(), []
        self.replace_server(found)
        pane, before, pid = found[0]
        self.assertEqual((False, None, '', True, False, False),
                         (held.exists(), held.foreground(), held.screen(), held.blocked(), held.type_line('direct'),
                          held.restart(['cat'])))
        time.sleep(0.2)
        self.assertEqual((before, pid), (self.shown(pane), self.pid(pane)))
        for look, nothing in (('screen', ''), ('foreground', None)):
            with self.subTest(look=look):
                # The replacement after the lookup, just before the command that reads the pane.
                terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
                run, again = terminal._run, []

                def hook(*args):
                    if not again and ('capture-pane' in args or '#{pane_current_command}' in args[-1]):
                        self.replace_server(again)
                    return run(*args)
                terminal._run = hook
                self.assertEqual(nothing, getattr(terminal, look)())
                self.assertTrue(again, 'the hook never ran')

    def test_r11_a_text_that_starts_with_a_dash_is_typed_as_it_is(self):
        # Addendum 2: "--" ends send-keys' options, so "-n x" and "--" are text, not options.
        pane = self.session('a')
        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        for text in ('-n x', '--'):
            with self.subTest(text=text):
                self.assertTrue(terminal.type_line(text))
                self.assertTrue(wait_for(lambda: self.shown(pane).splitlines().count(text) == 2), self.shown(pane))

    def test_r10_a_restart_command_reaches_the_shell_as_its_own_words(self):
        # The respawn now goes through tmux's command language inside the if-shell: nothing in it may be read.
        pane = self.session('a')
        tricky = 'it\'s a;b#c~$d\\e "q" {x}'
        terminal = supervisor.TmuxTerminal('=a:', tmux=self.wrapper)
        self.assertTrue(terminal.restart(['sh', '-c', 'printf "<%s>\\n" "$1"; exec cat', 'sh', tricky]))
        self.assertTrue(wait_for(lambda: '<%s>' % tricky in self.shown(pane)), self.shown(pane))

    def test_r5_the_private_wrapper_works_under_a_directory_with_a_space(self):
        # R755-07: the socket directory and the executable both hold a space and a quote.
        base = os.path.join(self.base, "it's a dir")
        os.mkdir(base)
        executable = os.path.join(base, 'my tmux')
        os.symlink(shutil.which('tmux'), executable)
        self.wrapper = os.path.join(base, 'tmux-private')
        private_tmux(self.wrapper, base, executable)
        self.addCleanup(self.tmux, 'kill-server')
        self.assertEqual(0, self.tmux('new-session', '-d', '-s', 'a', 'cat')[0])
        self.assertTrue(supervisor.TmuxTerminal('=a:', tmux=self.wrapper).exists())
        self.assertTrue(os.path.exists(os.path.join(base, 'tmux-%d' % os.getuid(), 'k755r2')))


if __name__ == '__main__':
    unittest.main()
