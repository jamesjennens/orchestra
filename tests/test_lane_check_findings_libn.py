"""What the lane check finds, what it prints, and what it would send first (kittrial-libn S3).

The whole path runs, from the register to the printed list, over a temporary host: made-up accounts and
/proc, a script in place of sudo that gives the answers a test wrote down, and no tmux at all. Only the
tests of ``PrivateServerTests`` use the real tmux, through the wrapper of ``lane_private_tmux_libn``.
"""
import ast
import hashlib
import inspect
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane_private_tmux_libn as private  # noqa: E402
import test_lane_check_look_libn as looking  # noqa: E402
import test_lane_register_libn as register  # noqa: E402

lane_io, NO_IO = private.load('lane_io')
lane_register, NO_REGISTER = private.load('lane_register')
lane_check, NO_CHECK = private.load('lane_check')

KIT = private.KIT
OWNER, LANE1, LANE2, PERSON = register.OWNER, 1501, 1502, 1777       # PERSON is in no register
NOT_THERE = (1, '', 'no server running on /tmp/tmux-1/default\n')
WHOLE = 'test_no_tmux_call_of_the_module_goes_out_without_a_private_server'

setUpModule = private.guard_on
tearDownModule = private.guard_off


@unittest.skipUnless(private.LINUX, 'needs /proc and a POSIX shell')
class Host(register.Tree, looking.Look):
    """A made-up host. ``check`` runs the program's own ``main`` and keeps what it printed."""

    def setUp(self):
        super().setUp()
        self.assertIsNotNone(lane_check, NO_CHECK)
        self.has(lane_check, 'main', 'check', 'to_send', 'Finding')
        self.has(lane_register, 'launcher_text')
        self.accounts.entries['person'] = (PERSON, '/home/person')
        self.folder('scripts/prompts')
        self.fakes = self.scratch()
        self.sudo = self.script(self.fakes, 'fake-sudo', "printf '%%s\\n' \"$*\" >> '%s/sudo-calls'\nexec '%s/answer' \"$3\"\n"
                                % (self.fakes, self.fakes))
        self.script(self.fakes, 'answer', 'cd "%s/said" || exit 9\ncat "$1.err" >&2\ncat "$1.out"\nexit "$(cat "$1.code")"\n' % self.fakes)
        self.own = self.script(self.fakes, 'own-lanes', "exec '%s/answer' owner\n" % self.fakes)
        os.mkdir(self.fakes + '/said')
        for user in ('lane1', 'lane2', 'owner'):
            self.answer(user, *NOT_THERE)
        self.table = []
        self.pid = 100

    def answer(self, user, code, out='', err=''):
        for name, content in (('code', str(code)), ('out', out), ('err', err)):
            Path(self.fakes, 'said', user + '.' + name).write_text(content, encoding='utf-8')

    def running(self, user, *sessions, agent='codex', age=500):
        """These sessions run under ``user``, each with one pane that is ``agent``."""
        uid, lines = self.accounts.by_name(user)[0], ''
        for name in sessions:
            self.pid += 1
            self.table.append(dict(pid=self.pid, owner=uid, comm=agent, words=[agent], age=age))
            lines += '5 %d 0 %s\n' % (self.pid, name)
        self.answer(user, 0, lines)
        self.server(uid)

    def server(self, uid, **more):
        self.pid += 1
        self.table.append(dict(dict(pid=self.pid, owner=uid, comm='tmux: server', words=['tmux']), **more))

    def row(self, user, session, more='', made=True, bypass='no', agent='codex'):
        """A whole row with its files; ``made`` writes the launcher that belongs to it."""
        launcher = os.path.join(self.launch, session + '.sh')
        if made:
            self.file(os.path.relpath(launcher, self.base), self.text(user, session), 0o700)
        return '%s %s host=box boot=yes bypass=%s agent=%s launcher=%s run=%s role=%s %s\n' % (
            user, session, bypass, agent, launcher, self.file('scripts/run-%s.sh' % user, '#!/bin/sh\n'),
            self.file('scripts/prompts/%s.role.txt' % user, 'You are a lane.\n'), more)

    def text(self, user, session):
        return lane_register.launcher_text(self.home, user, session, (self.scripts,))

    def check(self, rows, *arguments, processes=None, **options):
        """The findings; the exit code and the printed lines are kept in ``self``."""
        Path(self.register).write_text(rows, encoding='utf-8')
        os.chmod(self.register, 0o644)
        before, found = lane_check.check, []

        def keep(*positions, **names):
            found.append(before(*positions, **names))
            return found[-1]

        out = io.StringIO()
        given = dict(out=out, me=OWNER, host='box', accounts=self.accounts, login_defs=self.login_defs, start=self.base,
                     owner_of=self.owner_of, sudo=self.sudo, tmux=self.own, processes=processes or self.made_up(self.table)[0])
        given.update(options)
        with looking.mock.patch.object(lane_check, 'check', keep):
            self.code = lane_check.main(['--register', self.register, '--script-root', self.scripts] + list(arguments), **given)
        self.lines = out.getvalue().splitlines()
        return found[0].findings if found else None

    def told(self, findings, *words):
        """(word, user, session) of the findings, or of those with one of ``words``."""
        return [(one.word, one.user, one.session) for one in findings if not words or one.word in words]

    def said(self, word):
        """The printed lines of one kind, without their first column."""
        return [line[len(word):].strip() for line in self.lines if line.split()[0] == word]

    def one(self, findings, word):
        chosen = [one for one in findings if one.word == word]
        self.assertEqual(1, len(chosen), self.told(findings))
        return chosen[0]


class MissingTests(Host):
    def test_an_expected_lane_without_a_session_is_missing_with_host_and_session(self):
        """L1. In one check, whether the user has no server at all or only other sessions."""
        rows = self.row('lane1', 'orc-lane1', bypass='yes') + self.row('lane2', 'orc-lane2')
        self.running('lane2', 'orc-lane2')
        found = self.check(rows)
        self.assertEqual([('MISSING', 'lane1', 'orc-lane1')], self.told(found))
        self.assertEqual({'bypass': 'yes', 'launcher': 'ok', 'other_server': False}, found[0].evidence)
        self.assertEqual(['box lane1 orc-lane1: expected after boot, no such session'], self.said('MISSING'))
        self.assertEqual(1, self.code)
        self.running('lane1', 'orc-lane1-old')
        self.assertIn(('MISSING', 'lane1', 'orc-lane1'), self.told(self.check(rows)))

    def test_a_row_in_the_old_form_is_expected_and_one_with_boot_no_is_quiet(self):
        found = self.check('lane1 orc-old a note\nlane1 orc-quiet boot=no\nlane2 orc-odd boot=perhaps\n')
        self.assertEqual([('MISSING', 'lane1', 'orc-old'), ('MISSING', 'lane2', 'orc-odd')], self.told(found, 'MISSING'))
        self.assertEqual({'bypass': 'unknown', 'launcher': 'none', 'other_server': False}, found[0].evidence)

    def test_orc_codex_running_does_not_hide_orc_codexpc(self):
        """A prefix pair of names, both ways round."""
        rows = self.row('lane1', 'orc-codex') + self.row('lane1', 'orc-codexpc')
        for up, gone in (('orc-codex', 'orc-codexpc'), ('orc-codexpc', 'orc-codex')):
            self.table = []
            self.running('lane1', up)
            self.assertEqual([('MISSING', 'lane1', gone)], self.told(self.check(rows)))

    def test_a_refused_sudo_is_cannot_check_never_missing(self):
        rows = self.row('lane1', 'orc-lane1') + self.row('lane2', 'orc-lane2')
        for said, reason in (((1, '', 'sudo: a password is required\n'), 'route-failed'), ((137, ''), 'call-timeout'),
                             ((0, 'nonsense\n'), 'bad-output')):
            with self.subTest(reason=reason):
                self.answer('lane1', *said)
                found = self.check(rows)
                self.assertEqual([('MISSING', 'lane2', 'orc-lane2'), ('CANNOT-CHECK', 'lane1', None)], self.told(found))
                self.assertEqual(reason, found[1].reason)
                self.assertEqual(['box lane1: ' + reason], self.said('CANNOT-CHECK'))

    def test_a_server_on_another_socket_is_said(self):
        self.server(LANE1)
        found = self.check(self.row('lane1', 'orc-lane1'))
        self.assertEqual([('MISSING', 'lane1', 'orc-lane1')], self.told(found))
        self.assertIs(True, found[0].evidence['other_server'])
        self.assertIn('tmux server', self.said('MISSING')[0])

    def test_the_same_name_under_another_user_does_not_count(self):
        self.running('lane2', 'orc-lane1')
        found = self.check(self.row('lane1', 'orc-lane1') + self.row('lane2', 'orc-lane2'))
        self.assertEqual([('MISSING', 'lane1', 'orc-lane1'), ('MISSING', 'lane2', 'orc-lane2')], self.told(found, 'MISSING'))
        self.assertEqual([('EXTRA', 'lane2', 'orc-lane1')], self.told(found, 'EXTRA'))

    def test_the_owners_own_lane_is_asked_without_sudo(self):
        self.running('owner', 'orc-own')
        self.assertEqual([], self.told(self.check(self.row('owner', 'orc-own'))))
        self.assertEqual([], self.sudo_calls(self.fakes))


class StaleTests(Host):
    def test_a_session_whose_agent_is_gone_is_stale(self):
        """L4. The session is there, only an old shell is in it."""
        self.running('lane1', 'orc-lane1', agent='bash')
        found = self.check(self.row('lane1', 'orc-lane1'))
        self.assertEqual([('STALE', 'lane1', 'orc-lane1')], self.told(found))
        self.assertEqual({'agent': 'codex', 'panes': 1, 'youngest_s': 500}, found[0].evidence)
        self.assertTrue(self.said('STALE')[0].startswith('box lane1 orc-lane1: '), self.lines)
        self.assertEqual(1, self.code)

    def test_the_row_says_which_agent_and_how_long_it_may_be_away(self):
        self.running('lane1', 'orc-lane1', agent='bash', age=100)
        self.assertEqual([], self.told(self.check(self.row('lane1', 'orc-lane1', 'gap=120'))))
        self.assertEqual(['STALE'], [one.word for one in self.check(self.row('lane1', 'orc-lane1'))])
        self.assertEqual([], self.told(self.check(self.row('lane1', 'orc-lane1', agent='none'))))
        found = self.check('lane1 orc-lane1\n')
        self.assertEqual('not-named', self.one(found, 'STALE').evidence['agent'])

    def test_a_lane_that_is_not_expected_is_still_judged_when_it_is_there(self):
        self.running('lane1', 'orc-lane1', agent='bash')
        self.assertEqual([('STALE', 'lane1', 'orc-lane1')], self.told(self.check('lane1 orc-lane1 boot=no\n'), 'MISSING', 'STALE'))

    def test_a_pane_without_a_process_has_no_age(self):
        self.answer('lane1', 0, '5 999 0 orc-lane1\n5 998 1 orc-lane1\n')
        found = self.check(self.row('lane1', 'orc-lane1'))
        self.assertEqual({'agent': 'codex', 'panes': 2}, self.one(found, 'STALE').evidence)

    def test_the_processes_are_those_of_the_time_of_the_answer(self):
        """A later user's server may hang for seconds. A session that ends meanwhile is not a stale one."""
        rows = self.row('lane1', 'orc-lane1') + self.row('lane2', 'orc-lane2')
        self.running('lane1', 'orc-lane1')
        self.running('lane2', 'orc-lane2')
        processes, folder = self.made_up(self.table)
        real = lane_io.call

        def call(words):
            if 'lane2' in words:                               # the pane of lane1 goes while lane2 is asked
                shutil.rmtree(os.path.join(folder, str(self.table[0]['pid'])), True)
            return real(words)

        self.assertEqual([], self.told(self.check(rows, processes=processes, call=call)))


class LauncherTests(Host):
    def test_a_row_without_a_launcher_is_reported_not_skipped(self):
        """L5."""
        self.running('lane1', 'orc-lane1')
        found = self.check('lane1 orc-lane1\nlane2 orc-lane2 boot=no\n')
        self.assertEqual([('NO-LAUNCHER', 'lane1', 'orc-lane1'), ('NO-LAUNCHER', 'lane2', 'orc-lane2')], self.told(found))
        self.assertEqual([{'state': 'none'}] * 2, [one.evidence for one in found])
        self.assertEqual(['box lane1 orc-lane1: none', 'box lane2 orc-lane2: none'], self.said('NO-LAUNCHER'))
        self.assertEqual(1, self.code)

    def test_a_running_lane_without_a_launcher_is_listed_before_a_reboot(self):
        """L7. A healthy, running lane: nothing but its missing launcher is wrong."""
        self.running('lane1', 'orc-lane1')
        self.assertEqual([('NO-LAUNCHER', 'lane1', 'orc-lane1')], self.told(self.check(self.row('lane1', 'orc-lane1', made=False))))

    def state(self, rows=None):
        found = self.check(rows or self.row('lane1', 'orc-lane1', made=False))
        chosen = [one.evidence['state'] for one in found if one.word == 'NO-LAUNCHER']
        self.assertLessEqual(len(chosen), 1)
        self.assertEqual(chosen[0] if chosen else 'ok', self.one(found, 'MISSING').evidence['launcher'])
        return chosen[0] if chosen else 'ok'

    def test_each_state_of_a_launcher(self):
        path, good = os.path.join(self.launch, 'orc-lane1.sh'), self.text('lane1', 'orc-lane1')
        name = os.path.relpath(path, self.base)
        self.assertEqual('missing-file', self.state())
        self.file(name, good, 0o700)
        self.assertEqual('ok', self.state())
        for content in ('#!/bin/sh\nexec codex\n', good + '\n', good.replace('orc-lane1', 'orc-lane2'), '', 'x' * (lane_io.LIMIT + 1)):
            self.file(name, content, 0o700)
            self.assertEqual('not-generated', self.state(), content[:40])
        self.file(name, good, 0o720)
        self.assertEqual('unsafe', self.state())
        self.file(name, good, 0o700)
        self.owners[path] = LANE1
        self.assertEqual('unsafe', self.state())
        self.owners.clear()
        os.rename(path, path + '.real')
        os.symlink(path + '.real', path)
        self.assertEqual('unsafe', self.state())
        os.unlink(path)
        os.mkdir(path)
        self.assertEqual('unsafe', self.state())
        os.rmdir(path)
        os.mkfifo(path)
        self.assertEqual('unsafe', self.state())

    def test_a_launcher_outside_its_folder_is_named_and_not_opened(self):
        path = self.file('elsewhere/orc-lane1.sh', self.text('lane1', 'orc-lane1'), 0o700)
        self.assertEqual('outside-folder', self.state('lane1 orc-lane1 launcher=%s\n' % path))
        self.assertIsNone(self.one(self.check('lane1 orc-lane1 launcher=%s\n' % path), 'NO-LAUNCHER').path)

    def test_a_launcher_whose_row_would_be_refused_is_not_generated(self):
        """``make`` writes nothing for such a row, and ``start`` refuses it."""
        whole = self.row('lane1', 'orc-lane1')
        self.assertEqual('ok', self.state(whole))
        for field in ('host', 'boot', 'bypass', 'agent', 'run', 'role'):
            with self.subTest(field=field):
                self.assertEqual('not-generated', self.state(re.sub(r' %s=\S+' % field, '', whole)))
        self.assertEqual('not-generated', self.state(whole.rstrip() + ' colour=red\n'))
        self.assertEqual('not-generated', self.state(whole + 'lane1 orc-lane1\n'))                 # it is there twice
        self.assertEqual('ok', self.state(whole + 'lane1 orc-lane1 host=other\n'))

    def test_the_text_of_a_launcher_is_exactly_this(self):
        self.assertEqual(
            '#!/bin/sh\n'
            '# Made by lane_launcher.py from the register row of orc-x. Do not edit it: change the row and make it again.\n'
            "[ \"$#\" -eq 0 ] || { echo 'this launcher takes no arguments' >&2; exit 2; }\n"
            'exec /usr/bin/python3 -I /home/me/.orchestra/lanes/lane_launcher.py start --script-root /usr/local/share/orchestra '
            '--user lane1 --session orc-x\n',
            lane_register.launcher_text('/home/me', 'lane1', 'orc-x', ('/usr/local/share/orchestra',)))
        two = lane_register.launcher_text('/home/me', 'lane1', 'orc-x', ('/a', '/b; c'))
        self.assertIn(" start --script-root /a --script-root '/b; c' --user", two)


class ExtraTests(Host):
    def test_an_extra_session_of_a_listed_user_has_state_no_row(self):
        self.running('lane1', 'orc-lane1', 'scratch')
        found = self.check(self.row('lane1', 'orc-lane1'))
        self.assertEqual([('NO-LAUNCHER', 'lane1', 'scratch'), ('EXTRA', 'lane1', 'scratch')], self.told(found))
        self.assertEqual({'state': 'no-row', 'launcher': 'none'}, self.one(found, 'EXTRA').evidence)
        self.assertEqual(['box lane1 "scratch": a session with no row'], self.said('EXTRA'))
        self.assertEqual(['box lane1 "scratch": none'], self.said('NO-LAUNCHER'))
        self.assertEqual(1, self.code)

    def test_a_name_from_a_server_cannot_look_like_a_finding(self):
        self.running('lane1', 'MISSING box lane2 orc-lane2: x', 'q"\x1b[2J')
        found = self.check('lane2 orc-lane2 boot=no\nlane1 orc-lane1 boot=no\n')
        self.assertEqual([], self.told(found, 'MISSING'))
        self.assertIn('box lane1 "MISSING box lane2 orc-lane2: x": a session with no row', self.said('EXTRA'))
        for line in self.lines:
            self.assertRegex(line, r'\A[ -~]+\Z')
            self.assertIn(line.count('"'), (0, 2))

    def test_a_tmux_server_of_an_unlisted_user_is_named_as_that_and_not_called(self):
        """Root, a system account, a person, an account without a name, and one whose only row is bad."""
        for uid in (0, 1, PERSON, 4711, LANE2):
            self.server(uid)
        self.server(PERSON)                                    # a second one is no second finding
        self.server(999, state='Z')
        self.table.append(dict(pid=90, owner=999, comm='tmux: client', words=['tmux']))
        self.running('lane1', 'orc-lane1')
        found = self.check(self.row('lane1', 'orc-lane1') + 'lane2 orc-lane2 host=other\n')
        self.assertEqual({'root', 'daemon', 'person', 'uid-4711', 'lane2'}, {one.user for one in found if one.word == 'EXTRA'})
        self.assertEqual(5, len(self.told(found, 'EXTRA')))
        self.assertEqual({None}, {one.session for one in found if one.word == 'EXTRA'})
        self.assertEqual([{'state': 'user-not-in-register'}] * 5, [one.evidence for one in found if one.word == 'EXTRA'])
        self.assertEqual([], self.told(found, 'NO-LAUNCHER', 'STALE', 'MISSING'))
        self.assertIn('box: root has a tmux server and is not in the register; its sessions were not looked at', self.said('EXTRA'))
        self.assertEqual(1, len(self.sudo_calls(self.fakes)))
        self.assertIn('-u lane1 ', self.sudo_calls(self.fakes)[0])

    # What S6 will send, and in which order.

    def many(self, count, *names):
        self.running('lane1', 'orc-lane1', *(['s%02d' % number for number in range(count)] + list(names)), agent='bash')
        return self.check(self.row('lane1', 'orc-lane1'))

    def extra(self, findings):
        return [one for one in lane_check.to_send(findings) if one.word == 'EXTRA']

    def test_twenty_extra_sessions_and_a_stale_lane_give_the_stale_event_and_at_most_four_extra(self):
        found = self.many(20)
        sent = lane_check.to_send(found)
        self.assertEqual([('STALE', 'lane1', 'orc-lane1')], self.told(sent)[:1])
        self.assertEqual(['EXTRA'] * 4, [one.word for one in sent[1:]])
        self.assertEqual(['s00', 's01', 's02', None], [one.session for one in sent[1:]])
        self.assertEqual(('more-extra', 17), (sent[-1].evidence['state'], sent[-1].evidence['count']))
        self.assertEqual(20, len(self.said('EXTRA')))          # the printed list is always whole
        self.assertEqual(20, len(self.said('NO-LAUNCHER')))

    def test_up_to_four_extra_sessions_are_all_named(self):
        self.assertEqual(['s00', 's01', 's02', 's03'], [one.session for one in self.extra(self.many(4))])
        self.table = []
        self.assertEqual(['s00', 's01', 's02', None], [one.session for one in self.extra(self.many(5))])

    def test_the_limit_is_for_each_user(self):
        names = ['s%d' % number for number in range(6)]
        self.running('lane1', *names)
        self.running('lane2', *names)
        self.server(PERSON)
        sent = self.extra(self.check('lane1 orc-lane1 boot=no\nlane2 orc-lane2 boot=no\n'))
        self.assertEqual([4, 4, 1], [sum(one.user == user for one in sent) for user in ('lane1', 'lane2', 'person')])

    def test_everything_about_registered_rows_is_sent_before_any_extra(self):
        self.running('lane1', 'orc-lane1', 'scratch', agent='bash')
        self.answer('lane2', 3)
        found = self.check(self.row('lane1', 'orc-lane1') + 'lane1 orc-gone\nlane2 orc-lane2\nlane1 orc:bad\n')
        self.assertEqual(['MISSING', 'STALE', 'NO-LAUNCHER', 'NO-LAUNCHER', 'CANNOT-CHECK', 'CANNOT-CHECK', 'EXTRA'],
                         [one.word for one in lane_check.to_send(found)])

    def test_an_unregistered_orc_lane_is_named_before_scratch_sessions(self):
        found = self.many(8, 'orc-zz', 'a-scratch', 'orc-new')
        self.assertEqual(['orc-new', 'orc-zz', 'a-scratch', None], [one.session for one in self.extra(found)])
        self.assertTrue(self.said('EXTRA')[0].startswith('box lane1 "orc-new"'), self.lines)

    def test_an_extra_session_is_one_event_with_launcher_none(self):
        self.running('lane1', 'orc-lane1', 'scratch')
        sent = lane_check.to_send(self.check(self.row('lane1', 'orc-lane1')))
        self.assertEqual([('EXTRA', 'lane1', 'scratch')], self.told(sent))
        self.assertEqual('none', sent[0].evidence['launcher'])

    def test_a_new_session_among_the_unnamed_is_a_new_event(self):
        def last():
            return self.extra(self.many(6))[-1].evidence
        one = last()
        rest = ''.join('s%02d\n' % number for number in (3, 4, 5))
        self.assertEqual({'state': 'more-extra', 'count': 3,
                          'subkey': 'more-extra:' + hashlib.sha256(rest.encode('ascii')).hexdigest()[:16]}, one)
        self.table = []
        self.assertEqual(one, last())                          # the same again is the same event
        self.table = []
        other = self.extra(self.many(5, 's99'))[-1].evidence   # as many as before, one of them new
        self.assertEqual(one['count'], other['count'])
        self.assertNotEqual(one['subkey'], other['subkey'])

    # A-LIBN-S12-02: two sessions of one user can look the same. This one's real name is what the other is cleaned to.
    DIRTY = 'odd\x01'
    LITERAL = 'odd?~' + hashlib.sha256(DIRTY.encode('ascii')).hexdigest()[:8]

    def test_two_sessions_that_look_the_same_are_two_and_change_the_more_extra_subkey(self):
        self.assertEqual(self.LITERAL, lane_check.clean(self.DIRTY.encode('ascii')))
        self.running('lane1', 'orc-lane1', self.DIRTY, self.LITERAL)
        found = self.check(self.row('lane1', 'orc-lane1'))
        self.assertEqual([('EXTRA', 'lane1', self.LITERAL)] * 2, self.told(found, 'EXTRA'))
        self.assertEqual({self.DIRTY.encode('ascii'), self.LITERAL.encode('ascii')},
                         {one.name for one in found if one.word == 'EXTRA'})
        last = []
        for name in (self.DIRTY, self.LITERAL):                # among the unnamed: "o" comes after "a"
            self.table = []
            self.running('lane1', 'orc-lane1', 'a1', 'a2', 'a3', 'a4', name)
            last.append(self.extra(self.check(self.row('lane1', 'orc-lane1')))[-1].evidence)
            self.assertEqual('more-extra:' + hashlib.sha256(b'a4\n' + name.encode('ascii') + b'\n').hexdigest()[:16],
                             last[-1]['subkey'])
        self.assertEqual(last[0]['count'], last[1]['count'])
        self.assertNotEqual(last[0]['subkey'], last[1]['subkey'])

    def test_a_session_and_its_look_alike_are_two_events(self):
        self.running('lane1', 'orc-lane1', self.DIRTY, self.LITERAL, 'plain')
        sent = lane_check.to_send(self.check(self.row('lane1', 'orc-lane1')))
        self.assertEqual(3, len({(one.session, one.evidence.get('subkey')) for one in sent}), self.told(sent))
        keys = {one.name: one.evidence.get('subkey') for one in sent}
        self.assertEqual({self.DIRTY.encode('ascii'): 'extra:' + hashlib.sha256(self.DIRTY.encode('ascii')).hexdigest()[:16],
                          self.LITERAL.encode('ascii'): None, b'plain': None}, keys)
        self.assertEqual({'EXTRA'}, {one.word for one in sent})


class RowTests(Host):
    def test_a_row_for_another_host_is_reported_and_never_missing(self):
        found = self.check('lane1 orc-lane1 host=other\nlane2 orc-lane2 host=box\n')
        self.assertEqual([('MISSING', 'lane2', 'orc-lane2')], self.told(found, 'MISSING'))
        self.assertEqual([('CANNOT-CHECK', 'lane1', 'orc-lane1')], self.told(found, 'CANNOT-CHECK'))
        self.assertEqual(['box lane-register.txt line 1: other-host (lane1 orc-lane1, host)'], self.said('CANNOT-CHECK'))
        self.assertEqual(1, len(self.sudo_calls(self.fakes)))
        self.assertEqual([], self.told(found, 'NO-LAUNCHER')[1:])

    def test_a_bad_row_is_named_and_its_lane_is_still_checked(self):
        found = self.check('lane1 orc-lane1 boot=perhaps lancher=/x\nroot orc-root\nlane1 orc.x\n')
        self.assertEqual([('MISSING', 'lane1', 'orc-lane1')], self.told(found, 'MISSING'))
        self.assertEqual({'register-row'}, {one.reason for one in found if one.word == 'CANNOT-CHECK'})
        self.assertEqual({self.register}, {one.path for one in found if one.word == 'CANNOT-CHECK'})
        self.assertEqual([(1, 'bad-value'), (1, 'unknown-key'), (2, 'root-user'), (3, 'bad-line')],
                         sorted(one.row_problem for one in found if one.word == 'CANNOT-CHECK'))
        said = self.said('CANNOT-CHECK')
        self.assertIn('box lane-register.txt line 1: bad-value (lane1 orc-lane1, boot)', said)
        self.assertIn('box lane-register.txt line 2: root-user (root orc-root)', said)
        self.assertIn('box lane-register.txt line 3: bad-line (lane1)', said)

    def test_a_refused_row_never_reaches_the_call(self):
        """C-LIBN-S12-04. Through the program's own entry point: only rows that may be acted on are asked for."""
        calls = []

        def call(words):
            calls.append(words)
            return lane_io.Answer(None, 1, b'', NOT_THERE[2].encode('ascii'))

        found = self.check('root orc-a\ntoor orc-b\ndaemon orc-c\nlate orc-d\nnobodyhere orc-e\n#0 orc-f\n-u orc-g\n'
                           'lane2 orc-h host=other\nlane1 orc:i\nlane1 orc-lane1\n', call=call)
        self.assertEqual([lane_check.look_words('lane1', sudo=self.sudo, tmux=self.own)], calls)
        self.assertEqual(['root-user', 'root-user', 'system-user', 'system-user', 'no-such-user', 'bad-line', 'bad-line',
                          'other-host', 'bad-line'], [one.row_problem[1] for one in found if one.row_problem])
        self.assertEqual([], self.told(found, 'EXTRA'))

    def reasons(self, findings):
        return [(one.user, one.session, one.reason, one.path) for one in findings if one.row_problem]

    def test_a_script_root_with_a_link_on_the_way_is_symlink_for_its_rows_and_the_rest_is_checked(self):
        self.file('real/deep/run-x.sh', 'x')
        os.symlink('real', self.base + '/linked')
        root = self.base + '/linked/deep'
        found = self.check('lane1 orc-linked run=%s/run-x.sh\n' % root + self.row('lane2', 'orc-lane2'), '--script-root', root)
        self.assertEqual([('lane1', 'orc-linked', 'symlink', root + '/run-x.sh')], self.reasons(found))
        self.assertIn('box lane-register.txt line 1: symlink (lane1 orc-linked, run)', self.said('CANNOT-CHECK'))
        self.assertEqual([('MISSING', 'lane1', 'orc-linked'), ('MISSING', 'lane2', 'orc-lane2')], self.told(found, 'MISSING'))
        self.assertEqual(1, self.code)

    def test_an_absent_or_unsafe_script_root_is_said_as_that_for_its_rows(self):
        """C-LIBN-S12-03: an absent root is not an absent script."""
        rows = 'lane1 orc-lane1 run=%s/run-x.sh\n'
        gone, open_to_all = self.base + '/gone', self.folder('open', 0o775)
        self.file('open/run-x.sh', 'x')
        for root, reason in ((gone, 'parent-missing'), (open_to_all, 'unsafe-folder')):
            found = self.check(rows % root, '--script-root', root)
            self.assertEqual([('lane1', 'orc-lane1', reason, root + '/run-x.sh')], self.reasons(found))
        found = self.check(rows % self.scripts)                # the root is there, the script is not
        self.assertEqual([('lane1', 'orc-lane1', 'register-row', self.register)], self.reasons(found))
        self.assertIn('box lane-register.txt line 1: no-such-file (lane1 orc-lane1, run)', self.said('CANNOT-CHECK'))

    def test_a_script_that_is_no_plain_file_is_known_and_its_launcher_is_not_good(self):
        """C-LIBN-S12-03. ``start`` would refuse such a row."""
        row, path = self.row('lane1', 'orc-lane1'), self.scripts + '/run-lane1.sh'
        self.assertEqual(('ok', {}), self.unfit(row))
        for make, reason in ((lambda: os.symlink('/bin/true', path), 'symlink'), (lambda: os.mkfifo(path), 'not-regular'),
                             (lambda: os.mkdir(path), 'not-regular')):
            os.unlink(path)
            make()
            self.assertEqual(('not-generated', {'run': reason}), self.unfit(row))

    def unfit(self, rows):
        launcher = self.one(self.check(rows), 'MISSING').evidence['launcher']
        return launcher, self.load(rows).rows[0].unfit

    def test_a_register_that_cannot_be_read_is_exit_2(self):
        for content, mode, reason in (('lane1 orc-lane1\n', 0o666, 'unsafe-file'), ('lane1 orc-lane1\n' * 201, 0o644, 'too-many-rows')):
            Path(self.register).write_text(content, encoding='utf-8')
            os.chmod(self.register, mode)
            out = io.StringIO()
            code = lane_check.main(['--register', self.register, '--script-root', self.scripts], out=out, me=OWNER, host='box',
                                   accounts=self.accounts, login_defs=self.login_defs, start=self.base, owner_of=self.owner_of,
                                   sudo=self.sudo, tmux=self.own, processes=self.made_up()[0])
            self.assertEqual((2, 'CANNOT-CHECK  box %s: register-unreadable (%s)\n' % (self.register, reason)), (code, out.getvalue()))
        self.assertEqual([], self.sudo_calls(self.fakes))


class HiddenTests(Host):
    def test_hidden_processes_are_one_line_for_the_host(self):
        """No call as another user, nothing said of their sessions; what needs no sudo is still checked."""
        rows = self.row('lane1', 'orc-lane1') + 'lane2 orc-lane2\n' + self.row('owner', 'orc-own') + 'lane1 orc:bad\n'
        self.table = [dict(pid=70, owner=PERSON, comm='tmux: server', words=['tmux'])]
        found = self.check(rows, processes=self.made_up(self.table, first=False)[0])
        self.assertEqual([('MISSING', 'owner', 'orc-own'), ('NO-LAUNCHER', 'lane2', 'orc-lane2'), ('CANNOT-CHECK', None, None),
                          ('CANNOT-CHECK', 'lane1', None)], sorted(self.told(found), key=lambda one: (
                              ['MISSING', 'EXTRA', 'NO-LAUNCHER', 'CANNOT-CHECK'].index(one[0]), str(one[1]))))
        self.assertIn('box: proc-hidden', self.said('CANNOT-CHECK'))
        self.assertEqual([], self.sudo_calls(self.fakes))


class PrintTests(Host):
    def test_the_reboot_of_12_22(self):
        """The day replayed, without its launcher step: orc-codexpc was hand-made and nobody noticed for 35 hours."""
        rows = self.row('lane1', 'orc-codex') + self.row('lane2', 'orc-codexpc', bypass='yes', made=False)
        self.running('lane1', 'orc-codex')
        self.running('lane2', 'orc-codexpc')
        found = self.check(rows)
        self.assertEqual([('NO-LAUNCHER', 'lane2', 'orc-codexpc')], self.told(found))              # before the boot
        self.table = []
        self.running('lane1', 'orc-codex')
        self.answer('lane2', *NOT_THERE)
        found = self.check(rows)
        self.assertEqual([('MISSING', 'lane2', 'orc-codexpc'), ('NO-LAUNCHER', 'lane2', 'orc-codexpc')], self.told(found))
        self.assertEqual({'bypass': 'yes', 'launcher': 'missing-file', 'other_server': False}, found[0].evidence)
        self.assertEqual(1, self.code)

    def test_nothing_found_is_exit_0_and_one_line(self):
        self.running('lane1', 'orc-lane1')
        self.assertEqual([], self.check(self.row('lane1', 'orc-lane1')))
        self.assertEqual((0, 1), (self.code, len(self.lines)), self.lines)
        self.assertTrue(self.lines[0].startswith('checked 1 rows and 1 users on box: 0 missing, 0 extra, 0 stale, '), self.lines)

    def test_something_not_checked_alone_is_exit_1(self):
        self.answer('lane1', 1, '', 'sudo: no\n')
        self.assertEqual(['CANNOT-CHECK'], [one.word for one in self.check(self.row('lane1', 'orc-lane1'))])
        self.assertEqual(1, self.code)

    def test_the_worst_comes_first_and_the_summary_last(self):
        self.running('lane1', 'orc-lane1', 'scratch', agent='bash')
        found = self.check(self.row('lane1', 'orc-lane1') + 'lane2 orc-lane2\nlane1 orc:bad\n')
        self.assertEqual(['MISSING', 'STALE', 'NO-LAUNCHER', 'NO-LAUNCHER', 'EXTRA', 'CANNOT-CHECK', 'checked'],
                         [line.split()[0] for line in self.lines])
        self.assertEqual(len(found) + 1, len(self.lines))
        for part in ('checked 2 rows and 2 users on box: ', '1 missing, 1 extra, 1 stale, 2 without launcher, ', ', 1 not checked'):
            self.assertIn(part, self.lines[-1])
        self.assertEqual({14}, {re.match(r'\S+ +', line).end() for line in self.lines[:-1]})       # one column


class CommandTests(Host):
    def refusal(self, *arguments):
        done = subprocess.run([sys.executable, '-I', str(private.FOLDER / 'lane_check.py')] + list(arguments),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertNotIn(b'Traceback', done.stderr)
        return done.returncode, done.stdout, done.stderr.decode('utf-8')

    def test_a_command_line_it_does_not_know_is_exit_2(self):
        roots = ('', '/', '//', 'rel/dir', '/a/../b', '/a/', '/a//b')
        for arguments in [(), ('--reg', '/x'), ('--register',), ('--register', '/x', 'more')] + [
                ('--register', '/x', '--script-root', '/usr', '--script-root', root) for root in roots]:
            with self.subTest(arguments=arguments):
                code, out, err = self.refusal(*arguments)
                self.assertEqual((2, b''), (code, out))
                self.assertIn('Nothing was checked.', err)

    def test_the_real_command_line_refuses_an_absent_register(self):
        """The one run through the real defaults: it ends at the register, before any sudo or tmux."""
        code, out, err = self.refusal('--register', self.base + '/absent.txt')
        self.assertEqual(2, code)
        self.assertRegex(out.decode('ascii'), r'\ACANNOT-CHECK  \S+ /\S+/absent\.txt: register-unreadable \([a-z-]+\)\n\Z')
        self.assertIn('Nothing was checked.', err)

    def test_a_copy_without_its_library_says_so(self):
        folder = self.scratch()
        for name in ('lane_check.py', 'lane_io.py'):
            shutil.copy(str(private.FOLDER / name), folder)
        done = subprocess.run([sys.executable, '-I', folder + '/lane_check.py', '--register', '/x'], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        self.assertEqual((2, b''), (done.returncode, done.stdout))
        self.assertIn(b'lane_register.py', done.stderr)
        self.assertNotIn(b'Traceback', done.stderr)

    def test_the_command_line_starts_at_the_root_folder_and_uses_the_real_programs(self):
        names = inspect.signature(lane_check.check).parameters
        self.assertEqual(('/', '/usr/bin/sudo', '/usr/bin/timeout', '/usr/bin/tmux', '/etc/login.defs'),
                         tuple(names[name].default for name in ('start', 'sudo', 'timeout', 'tmux'))
                         + (lane_register.LOGIN_DEFS,))
        self.assertIsNone(names['login_defs'].default)
        self.assertEqual(('/usr/local/share/orchestra',), lane_register.SCRIPT_ROOTS)
        tree = ast.parse((private.FOLDER / 'lane_check.py').read_text(encoding='utf-8'))
        calls = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func) == 'main']
        self.assertEqual(['main()'], calls)


@unittest.skipUnless(private.HAVE_TMUX, 'tmux is not installed')
class PrivateServerTests(Host):
    """The whole check against the real tmux, on a private server only, with this account as the lane."""

    def setUp(self):
        super().setUp()
        self.tmux = private.PrivateTmux(self.fakes)
        self.addCleanup(self.tmux.stop)
        self.sudo = self.fake_sudo(self.fakes)
        self.accounts.entries['lane1'] = (os.getuid(), '/home/lane1')
        self.assertNotEqual(OWNER, os.getuid())

    def test_the_check_changes_nothing_on_a_private_server_and_runs_no_launcher(self):
        """L2. One lane runs, one is missing and has a launcher that would leave a file behind."""
        code, _, err = self.tmux.run('new-session', '-d', '-s', 'orc-lane1', '-x', '80', '-y', '20', '--', '/bin/sleep', '60')
        self.assertEqual(0, code, err)
        ran = os.path.join(self.fakes, 'launcher-ran')
        rows = self.row('lane1', 'orc-lane1', agent='sleep') + self.row('lane1', 'orc-gone', made=False)
        self.file(os.path.relpath(self.launch, self.base) + '/orc-gone.sh', "#!/bin/sh\ntouch '%s'\n" % ran, 0o700)
        shown = ('list-panes', '-a', '-F', '#{session_name} #{session_created} #{session_activity} #{session_attached} '
                 '#{pane_pid} #{pane_dead} #{history_size} #{window_activity}')
        before = self.tmux.run(*shown)
        options = dict(tmux=self.tmux.path, login_defs=self.file('etc/one.defs', 'UID_MIN 1\n'), processes=lane_check.Processes())
        Path(self.register).write_text(rows, encoding='utf-8')

        def files():
            return {(str(path), path.lstat().st_mtime_ns) for path in Path(self.base).rglob('*') if str(path) != self.register}

        there = files()
        calls = len(self.tmux.calls())
        found = self.check(rows, **options)
        used = self.tmux.calls()[calls:]
        self.assertEqual([('MISSING', 'lane1', 'orc-gone'), ('NO-LAUNCHER', 'lane1', 'orc-gone')],
                         [one for one in self.told(found) if one[1] == 'lane1'])
        self.assertEqual(before, self.tmux.run(*shown))
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(['-N list-panes -a -F ' + lane_check.PANES], used)
        self.assertEqual(1, len(self.sudo_calls(self.fakes)))
        self.assertEqual(there, files())


@unittest.skipUnless(private.HAVE_TMUX, 'tmux is not installed')
class WholeModuleTests(unittest.TestCase):
    def test_no_tmux_call_of_the_module_goes_out_without_a_private_server(self):
        folder = tempfile.mkdtemp(prefix='libn-')
        self.addCleanup(shutil.rmtree, folder, True)
        report = private.run_module_guarded(__file__, folder)
        self.assertGreater(report['ran'], 30, report['said'])
        self.assertEqual([], report['stopped'])
        self.assertEqual([], report['bad'], report['said'])
        self.assertGreater(len(report['wrapped']), 0)
        for line in report['wrapped']:
            self.assertRegex(line, r'\Aexec /usr/bin/tmux -f /dev/null -L [a-z]+ "\$@"\Z')


if __name__ == '__main__':
    if private.CHILD_FLAG in sys.argv:
        private.child_main(sys.modules['__main__'], WHOLE)
    else:
        unittest.main()
