"""The lane register and the one way to open a file (kittrial-libn S1; tools/lanecheck).

The trees are temporary. The walk down to a file starts at the test's own folder, because the system's
temporary folder is writable by everybody; one test asserts that the programs start at ``/``. Who owns a
file is handed in as a function where a test needs an owner this account cannot make.
"""
import ast
import inspect
import os
import py_compile
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane_private_tmux_libn as private  # noqa: E402

lane_io, NO_IO = private.load('lane_io')
lane_register, NO_REGISTER = private.load('lane_register')

KIT = private.KIT
FILES = ('lane_io.py', 'lane_register.py')
POSIX_ONLY = {'fcntl', 'pwd', 'grp', 'pty', 'tty', 'termios', 'resource', 'syslog', 'crypt', 'posix'}
OWNER = 4242                    # the register's owner in most tests; ``owner_of`` says who owns the files
WHY_POSIX = 'needs O_NOFOLLOW, dir_fd and POSIX modes'

setUpModule = private.guard_on
tearDownModule = private.guard_off


class Accounts:
    """A made-up account database: name -> (uid, home)."""

    def __init__(self, entries):
        self.entries = entries

    def by_name(self, name):
        return self.entries.get(name)

    def by_uid(self, uid):
        for name, (number, home) in self.entries.items():
            if number == uid:
                return name, home
        return None


class Loaded(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(lane_io, NO_IO)
        self.assertIsNotNone(lane_register, NO_REGISTER)

    def has(self, module, *names):
        for name in names:
            self.assertTrue(hasattr(module, name), '%s has no %s' % (module.__name__, name))


@unittest.skipUnless(private.POSIX, WHY_POSIX)
class Tree(Loaded):
    """A temporary host: a home, a launcher folder and a script root, all with modes that pass."""

    def setUp(self):
        super().setUp()
        self.has(lane_io, 'read_file', 'look', 'Refused', 'LIMIT')
        self.has(lane_register, 'load', 'uid_min', 'Unreadable')
        self.base = os.path.realpath(tempfile.mkdtemp(prefix='libn-'))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = self.folder('home/owner')
        self.launch = self.folder('home/owner/.orchestra/lanes/launch')
        self.scripts = self.folder('scripts')
        self.register = os.path.join(self.home, 'lane-register.txt')
        self.login_defs = self.file('etc/login.defs', 'MAIL_DIR /var/mail\nUID_MIN\t\t 1000\nUID_MAX 60000\n')
        self.accounts = Accounts({
            'root': (0, '/root'), 'toor': (0, '/root'), 'daemon': (1, '/'), 'lane1': (1501, '/home/lane1'),
            'lane2': (1502, '/home/lane2'), 'late': (999, '/home/late'), 'owner': (OWNER, self.home)})
        self.owners = {}                  # path -> uid; what is not named belongs to OWNER

    def folder(self, name, mode=0o755):
        path = self.base
        for part in name.split('/'):
            path = os.path.join(path, part)
            if not os.path.isdir(path):
                os.mkdir(path)
                os.chmod(path, 0o755)
        os.chmod(path, mode)
        return path

    def file(self, name, content='', mode=0o644):
        path = os.path.join(self.base, name)
        self.folder(os.path.dirname(name)) if not os.path.isdir(os.path.dirname(path)) else None
        with open(path, 'wb') as handle:
            handle.write(content if isinstance(content, bytes) else content.encode('utf-8'))
        os.chmod(path, mode)
        return path

    def owner_of(self, path, info):
        return self.owners.get(path, OWNER)

    def load(self, content, mode=0o644, **options):
        with open(self.register, 'wb') as handle:
            handle.write(content if isinstance(content, bytes) else content.encode('utf-8'))
        os.chmod(self.register, mode)
        given = dict(owner=OWNER, host='box', accounts=self.accounts, script_roots=(self.scripts,),
                     login_defs=self.login_defs, start=self.base, owner_of=self.owner_of)
        given.update(options)
        return lane_register.load(self.register, **given)

    def words(self, register):
        return [(problem.line, problem.word) for problem in register.problems]

    def refused(self, *arguments, **options):
        """The reason of the refusal, or what was read."""
        options.setdefault('start', self.base)
        options.setdefault('owner_of', self.owner_of)
        try:
            return lane_io.read_file(*arguments, **options)
        except lane_io.Refused as error:
            return error.reason


class RowTests(Tree):
    def test_todays_rows_work_unchanged(self):
        found = self.load('lane1 orc-lane1 reviews, since 12-01\nlane2 orc-lane2\n\n  \nlane1 orc-second\n')
        self.assertEqual([('lane1', 'orc-lane1', 1, 1501), ('lane2', 'orc-lane2', 2, 1502), ('lane1', 'orc-second', 5, 1501)],
                         [(row.user, row.session, row.line, row.uid) for row in found.rows])
        self.assertEqual([], found.problems)
        row = found.rows[0]
        self.assertEqual((None, None, None, None, None, None, None), (row.host, row.boot, row.bypass, row.agent,
                                                                      row.launcher, row.run, row.role))
        self.assertTrue(row.expected)                      # an absent boot= never makes a lane be missed
        self.assertEqual('unknown', row.bypass_word)
        self.assertEqual(60, row.gap)

    def test_every_key_is_read(self):
        run, role = self.file('scripts/run-lane1.sh', 'x'), self.file('scripts/prompts/lane1.role.txt', 'x')
        launcher = os.path.join(self.launch, 'orc-lane1.sh')
        found = self.load('lane1 orc-lane1 host=box boot=no bypass=yes agent=codex,node launcher=%s run=%s role=%s gap=90 '
                          'a free note\n' % (launcher, run, role))
        self.assertEqual([], found.problems)
        row = found.rows[0]
        self.assertEqual(('box', 'no', 'yes', ('codex', 'node'), launcher, run, role, 90),
                         (row.host, row.boot, row.bypass, row.agent, row.launcher, row.run, row.role, row.gap))
        self.assertFalse(row.expected)
        self.assertEqual(('none',), self.load('lane1 orc-lane1 agent=none\n').rows[0].agent)

    def test_the_note_begins_at_the_first_word_that_is_no_key(self):
        found = self.load('lane1 orc-lane1 boot=yes works on x=1 and boot=no\n')
        self.assertEqual((True, []), (found.rows[0].expected, found.problems))

    def test_the_first_two_fields_are_what_a_plain_reader_takes(self):
        """The marker watcher's reader takes ``user session [note]``: a new row reads the same there."""
        text = 'lane1 orc-lane1 host=box boot=yes a note\n  lane2\torc-lane2\tgap=5\n'
        found = self.load(text)
        self.assertEqual([line.split()[:2] for line in text.splitlines()], [[row.user, row.session] for row in found.rows])

    def test_a_bad_line_is_named_and_never_acted_on(self):
        for line in ('lane1', 'Lane1 orc-x', '#0 orc-x', '# a comment', 'lane1 orc.x', 'lane1 orc:x', 'lane1 -x',
                     'lane1 =orc-x', 'lane1 ' + 'x' * 65, 'x' * 33 + ' orc-x', 'lane1 orc-\u00e9', 'lane1 orc-x\x00', '-u orc-x'):
            with self.subTest(line=line):
                found = self.load('lane2 orc-lane2\n' + line + '\n')
                self.assertEqual([(2, 'bad-line')], self.words(found))
                self.assertEqual(['orc-lane2'], [row.session for row in found.rows])
        found = self.load(b'lane1 orc-\xff\xfe\nlane2 orc-lane2 caf\xe9\n')
        self.assertEqual(([(1, 'bad-line')], ['orc-lane2']), (self.words(found), [row.session for row in found.rows]))
        # What could be read is said, what could not is left out: nothing unclean is ever passed on.
        problem = self.load('lane1 orc:x\n').problems[0]
        self.assertEqual(('lane1', None), (problem.user, problem.session))

    def test_an_unknown_account_is_named_and_never_acted_on(self):
        found = self.load('nobodyhere orc-x\nlane1 orc-lane1\n')
        self.assertEqual([(1, 'no-such-user')], self.words(found))
        self.assertEqual(('nobodyhere', 'orc-x'), (found.problems[0].user, found.problems[0].session))
        self.assertEqual(['orc-lane1'], [row.session for row in found.rows])

    def test_a_root_row_is_refused_and_never_acted_on(self):
        nothing = self.file('etc/zero.defs', 'UID_MIN 0\n')
        for login_defs in (self.login_defs, nothing):          # whatever login.defs says
            found = self.load('root orc-root\ntoor orc-toor\nlane1 orc-lane1\n', login_defs=login_defs)
            self.assertEqual([(1, 'root-user'), (2, 'root-user')], self.words(found))
            self.assertEqual(['orc-lane1'], [row.session for row in found.rows])

    def test_a_system_account_row_is_refused_and_never_acted_on(self):
        found = self.load('daemon orc-d\nlate orc-late\nlane1 orc-lane1\n')
        self.assertEqual([(1, 'system-user'), (2, 'system-user')], self.words(found))
        self.assertEqual(['orc-lane1'], [row.session for row in found.rows])

    def test_uid_min_comes_from_login_defs_and_is_1000_without_it(self):
        def least(content):
            return lane_register.uid_min(self.file('etc/other.defs', content), OWNER, start=self.base, owner_of=self.owner_of)
        self.assertEqual(500, least('# UID_MIN 7\nUID_MIN 500\nSYS_UID_MIN 101\n'))
        self.assertEqual(2000, least('UID_MIN 500\n UID_MIN\t2000 \n'))
        for content in ('', 'UID_MIN\n', 'UID_MIN many\n', '#UID_MIN 5\n', b'\xff\xfe\n'):
            self.assertEqual(1000, least(content), content)
        self.assertEqual(1000, lane_register.uid_min(os.path.join(self.base, 'etc', 'absent'), OWNER, start=self.base,
                                                     owner_of=self.owner_of))
        self.assertEqual(['orc-late'], [row.session for row in self.load(
            'late orc-late\n', login_defs=self.file('etc/low.defs', 'UID_MIN 500\n')).rows])
        self.assertEqual([(1, 'system-user')], self.words(self.load(
            'lane1 orc-lane1\n', login_defs=self.file('etc/high.defs', 'UID_MIN 5000\n'))))

    def test_a_login_defs_that_others_can_change_is_as_good_as_none(self):
        """A-LIBN-S12-01. The file itself is judged, not only the folders above it."""
        path = self.file('etc/other.defs', 'UID_MIN 500\n')

        def least():
            return lane_register.uid_min(path, OWNER, start=self.base, owner_of=self.owner_of)
        for owner, mode, number in ((0, 0o644, 500), (OWNER, 0o644, 500), (0, 0o664, 1000), (0, 0o646, 1000), (0, 0o666, 1000),
                                    (1501, 0o644, 1000), (OWNER, 0o664, 1000)):
            with self.subTest(owner=owner, mode=oct(mode)):
                self.owners[path] = owner
                os.chmod(path, mode)
                self.assertEqual(number, least())

    def test_a_row_for_another_host_is_named_and_never_acted_on(self):
        found = self.load('nobodyhere orc-x host=other\nlane1 orc-lane1 host=box\nlane1 orc-lane1 host=other\n')
        self.assertEqual([(1, 'other-host'), (3, 'other-host')], self.words(found))
        self.assertEqual([2], [row.line for row in found.rows])

    def test_the_first_of_two_equal_rows_counts(self):
        found = self.load('lane1 orc-lane1 boot=no\nlane2 orc-lane1\nlane1 orc-lane1 boot=yes gap=x\n')
        self.assertEqual([(3, 'duplicate-row')], self.words(found))
        self.assertEqual([(1, False), (2, True)], [(row.line, row.expected) for row in found.rows])

    def test_a_bad_value_counts_as_absent_and_the_lane_stays(self):
        for field, name, absent in (('boot=maybe', 'boot', None), ('bypass=', 'bypass', None), ('gap=-1', 'gap', 60),
                                    ('gap=3601', 'gap', 60), ('gap=1.5', 'gap', 60), ('agent=', 'agent', None),
                                    ('agent=a,,b', 'agent', None), ('agent=none,codex', 'agent', None),
                                    ('agent=/bin/x', 'agent', None), ('gap=\u0663', 'gap', 60)):
            with self.subTest(field=field):
                found = self.load('lane1 orc-lane1 ' + field + '\n')
                self.assertEqual([(1, 'bad-value')], self.words(found))
                self.assertEqual(name, found.problems[0].field)
                self.assertEqual(absent, getattr(found.rows[0], name))
        found = self.load('lane1 orc-lane1 boot=no boot=yes\n')        # said twice: neither is believed
        self.assertEqual(([(1, 'bad-value')], None), (self.words(found), found.rows[0].boot))
        self.assertEqual((0, 3600), (self.load('lane1 orc-lane1 gap=0\n').rows[0].gap,
                                     self.load('lane1 orc-lane1 gap=3600\n').rows[0].gap))

    def test_an_unknown_key_is_named_and_the_lane_stays(self):
        found = self.load('lane1 orc-lane1 lancher=/x gap=5\n')
        self.assertEqual(([(1, 'unknown-key')], 5), (self.words(found), found.rows[0].gap))

    def test_several_problems_of_one_row_are_all_named(self):
        found = self.load('lane1 orc-lane1 colour=red boot=x run=/etc/passwd\n')
        self.assertEqual([(1, 'bad-value'), (1, 'outside-folder'), (1, 'unknown-key')], sorted(self.words(found)))
        self.assertEqual(1, len(found.rows))


class PlaceTests(Tree):
    def test_a_launcher_path_outside_its_folder_is_refused_and_nothing_is_written(self):
        good = os.path.join(self.launch, 'orc-lane1.sh')
        self.assertEqual((good, []), (self.load('lane1 orc-lane1 launcher=%s\n' % good).rows[0].launcher,
                                      self.load('lane1 orc-lane1 launcher=%s\n' % good).problems))
        before = sorted(str(path) for path in Path(self.base).rglob('*'))
        for path in ('/etc/cron.d/x.sh', self.launch + '/../x.sh', self.launch + '/sub/x.sh', self.launch + '//x.sh',
                     self.launch + '/./x.sh', self.launch + '/x', self.launch + '/.sh', self.launch + '/x.sh/', self.launch,
                     self.launch + '/a.b.sh', self.launch + '/' + 'x' * 65 + '.sh', self.launch + '-old/x.sh', 'x.sh'):
            with self.subTest(path=path):
                found = self.load('lane1 orc-lane1 launcher=%s\n' % path)
                self.assertEqual([(1, 'outside-folder')], self.words(found))
                self.assertEqual('launcher', found.problems[0].field)
                self.assertIsNone(found.rows[0].launcher)
        self.assertEqual(before, sorted(str(path) for path in Path(self.base).rglob('*')))

    def test_a_script_root_that_is_empty_or_the_root_folder_holds_nothing(self):
        """A-LIBN-S12-03. Such a root would let a row name any file of the host."""
        path = self.file('elsewhere/run.sh', 'x')
        good = self.file('scripts/run.sh', 'x')
        for root in ('', '/', '//', 'rel/dir', self.scripts + '/../elsewhere', self.scripts + '//'):
            with self.subTest(root=root):
                found = self.load('lane1 orc-lane1 run=%s\n' % path, script_roots=(root,))
                self.assertEqual(([(1, 'outside-folder')], None), (self.words(found), found.rows[0].run))
                found = self.load('lane1 orc-lane1 run=%s\n' % good, script_roots=(root, self.scripts))
                self.assertEqual(([], good), (found.problems, found.rows[0].run))

    def test_a_run_or_role_beside_a_script_root_is_refused(self):
        self.file('scripts-old/run.sh', 'x')
        self.file('scripts/deep/er/run.sh', 'x')
        found = self.load('lane1 orc-lane1 run=%s/deep/er/run.sh\n' % self.scripts)
        self.assertEqual(([], self.scripts + '/deep/er/run.sh'), (found.problems, found.rows[0].run))
        for key in ('run', 'role'):
            for path in (self.scripts + '-old/run.sh', self.scripts, self.scripts + '/', self.scripts + '/../scripts/x',
                         self.scripts + '/deep//er/run.sh', 'deep/er/run.sh', '/etc/passwd'):
                with self.subTest(key=key, path=path):
                    found = self.load('lane1 orc-lane1 %s=%s\n' % (key, path))
                    self.assertEqual([(1, 'outside-folder')], self.words(found))
                    self.assertIsNone(getattr(found.rows[0], key))

    def test_a_script_below_a_folder_that_others_can_write_is_refused(self):
        run = self.file('scripts/lane/run.sh', 'x')
        line = 'lane1 orc-lane1 run=%s\n' % run
        self.assertEqual([], self.load(line).problems)
        for folder, mode in ((self.scripts, 0o775), (self.scripts, 0o757), (self.scripts + '/lane', 0o775),
                             (self.scripts + '/lane', 0o1777)):
            with self.subTest(folder=folder, mode=oct(mode)):
                os.chmod(folder, mode)
                found = self.load(line)
                os.chmod(folder, 0o755)
                self.assertEqual([(1, 'unsafe-folder')], self.words(found))
                self.assertIsNone(found.rows[0].run)
        self.owners[self.scripts + '/lane'] = 1501             # a folder of somebody else
        self.assertEqual([(1, 'unsafe-folder')], self.words(self.load(line)))

    def test_a_script_behind_a_linked_folder_is_refused(self):
        self.file('scripts/real/run.sh', 'x')
        os.symlink('real', self.scripts + '/linked')
        found = self.load('lane1 orc-lane1 run=%s/linked/run.sh\n' % self.scripts)
        self.assertEqual(([(1, 'unsafe-folder')], None), (self.words(found), found.rows[0].run))

    def test_a_script_that_is_not_there_is_named(self):
        for path in ('/absent.sh', '/absent/run.sh'):
            found = self.load('lane1 orc-lane1 role=%s\n' % (self.scripts + path))
            self.assertEqual(([(1, 'no-such-file')], None), (self.words(found), found.rows[0].role))

    def test_a_script_root_of_root_and_one_of_the_owner_are_both_accepted(self):
        """The two layouts of today: a root of uid 0, and one that belongs to the register's owner."""
        roots = self.scripts, self.folder('owners')
        self.file('owners/run.sh', 'x')
        self.file('scripts/run.sh', 'x')
        for path in (self.scripts, self.scripts + '/run.sh'):
            self.owners[path] = 0
        try:
            found = self.load('lane1 orc-lane1 run=%s/run.sh\nlane2 orc-lane2 run=%s/run.sh\n' % roots, script_roots=roots)
        except lane_register.Unreadable as error:              # its folders belong to the owner as well
            self.fail(str(error))
        self.assertEqual([], self.words(found))
        self.assertEqual([root + '/run.sh' for root in roots], [row.run for row in found.rows])
        os.chmod(roots[1], 0o775)                              # and one its group can write is neither
        self.assertEqual([(2, 'unsafe-folder')], self.words(self.load(
            'lane1 orc-lane1 run=%s/run.sh\nlane2 orc-lane2 run=%s/run.sh\n' % roots, script_roots=roots)))

    def test_a_script_root_replaces_the_usual_one(self):
        self.assertEqual(('/usr/local/share/orchestra',), lane_register.SCRIPT_ROOTS)
        found = self.load('lane1 orc-lane1 run=/usr/local/share/orchestra/run.sh\n')
        self.assertEqual([(1, 'outside-folder')], self.words(found))


class WholeFileTests(Tree):
    def unreadable(self, *arguments, **options):
        try:
            self.load(*arguments, **options)
        except lane_register.Unreadable as error:
            return error.reason
        return 'was read'

    def test_a_register_others_can_write_is_refused_and_one_they_can_read_is_not(self):
        for mode in (0o600, 0o640, 0o644, 0o444):
            self.assertEqual(1, len(self.load('lane1 orc-lane1\n', mode=mode).rows))
            os.chmod(self.register, 0o600)
        for mode in (0o660, 0o664, 0o602, 0o646):
            with self.subTest(mode=oct(mode)):
                self.assertEqual('unsafe-file', self.unreadable('lane1 orc-lane1\n', mode=mode))

    def test_a_register_of_somebody_else_is_refused(self):
        for uid in (0, 1501):                                  # the owner's own file: not even one of root
            self.owners[self.register] = uid
            self.assertEqual('unsafe-file', self.unreadable('lane1 orc-lane1\n'))

    def test_a_register_below_a_folder_others_can_write_is_refused(self):
        os.chmod(self.home, 0o775)
        self.assertEqual('unsafe-folder', self.unreadable('lane1 orc-lane1\n'))

    def test_a_register_that_is_a_link_or_absent_is_refused(self):
        self.load('lane1 orc-lane1\n')
        os.rename(self.register, self.register + '.real')
        given = dict(owner=OWNER, host='box', accounts=self.accounts, login_defs=self.login_defs, start=self.base,
                     owner_of=self.owner_of)
        for reason in ('no-such-file', 'symlink'):
            with self.assertRaises(lane_register.Unreadable) as refused:
                lane_register.load(self.register, **given)
            self.assertEqual(reason, refused.exception.reason)
            if reason == 'no-such-file':
                os.symlink(self.register + '.real', self.register)
        os.unlink(self.register)

    def test_a_register_over_a_limit_is_never_cut_short(self):
        rows = ''.join('lane1 orc-%d\n' % number for number in range(200))
        self.assertEqual(200, len(self.load(rows + '\n\n').rows))              # blank lines do not count
        self.assertEqual('too-many-rows', self.unreadable(rows + 'lane1 orc-200\n'))
        filler = 'lane1 orc-lane1 '
        self.assertEqual(256 * 1024, lane_io.LIMIT)
        self.assertEqual(1, len(self.load(filler + 'x' * (lane_io.LIMIT - len(filler))).rows))
        self.assertEqual('file-too-large', self.unreadable(filler + 'x' * (lane_io.LIMIT - len(filler) + 1)))

    def test_the_register_is_in_the_home_the_account_database_gives(self):
        self.assertEqual(self.home + '/lane-register.txt', lane_register.register_path(OWNER, self.accounts))
        with self.assertRaises(lane_register.Unreadable):
            lane_register.register_path(777, self.accounts)


class OpenTests(Tree):
    """``read_file``, the one way to open a file."""

    def test_a_plain_file_is_read(self):
        self.assertEqual(b'text\xff', self.refused(self.file('scripts/a', b'text\xff'), OWNER))
        self.assertEqual(b'', self.refused(self.file('scripts/empty'), OWNER))

    def test_each_thing_that_is_no_plain_file_has_its_reason(self):
        path = self.file('scripts/real/a', 'x')
        os.symlink(path, self.scripts + '/link')
        os.symlink('real', self.scripts + '/linked')
        self.assertEqual('symlink', self.refused(self.scripts + '/link', OWNER))
        self.assertEqual('symlink', self.refused(self.scripts + '/linked/a', OWNER))
        self.assertEqual('not-regular', self.refused(self.scripts + '/real', OWNER))
        self.assertEqual('not-directory', self.refused(path + '/below', OWNER))
        self.assertEqual('no-such-file', self.refused(self.scripts + '/absent', OWNER))
        self.assertEqual('parent-missing', self.refused(self.scripts + '/absent/a', OWNER))
        self.assertEqual('bad-name', self.refused(self.scripts + '/../scripts/real/a', OWNER))
        self.assertEqual('bad-name', self.refused(self.scripts + '/nul\x00', OWNER))
        self.assertEqual('bad-name', self.refused('/etc/passwd', OWNER))             # not below the start

    def test_a_socket_is_not_regular(self):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        here = os.open(self.scripts, os.O_RDONLY)
        self.addCleanup(os.close, here)
        try:
            listener.bind(self.scripts + '/s')
        except OSError as error:
            self.skipTest('no socket can be made here: %s' % error)
        self.assertEqual('not-regular', self.refused(self.scripts + '/s', OWNER))

    def test_a_fifo_is_refused_at_once(self):
        """In a child with a limit: without O_NONBLOCK the open would wait for a writer for ever."""
        os.mkfifo(self.scripts + '/fifo', 0o644)
        self.assertEqual('not-regular', private.in_child('test_lane_register_libn', 'read_here', 20, self.base,
                                                         self.scripts + '/fifo'))

    def test_a_fifo_is_not_an_empty_file(self):
        os.mkfifo(self.scripts + '/fifo', 0o644)
        writer = os.open(self.scripts + '/fifo', os.O_RDWR)     # so that the open cannot wait, whatever its flags
        self.addCleanup(os.close, writer)
        os.write(writer, b'looks like text')
        self.assertEqual('not-regular', private.in_child('test_lane_register_libn', 'read_here', 20, self.base,
                                                         self.scripts + '/fifo'))

    def test_a_large_file_is_never_judged_by_its_first_part(self):
        path = self.file('scripts/large', b'x' * (lane_io.LIMIT + 1))
        self.assertEqual('file-too-large', self.refused(path, OWNER))
        self.assertEqual(lane_io.LIMIT, len(self.refused(self.file('scripts/just', b'x' * lane_io.LIMIT), OWNER)))

    @unittest.skipIf(private.POSIX and os.geteuid() == 0, 'root may read everything')
    def test_no_right_to_read_is_said_as_that(self):
        self.assertEqual('no-permission', self.refused(self.file('scripts/shut', 'x', 0o000), OWNER))
        self.file('scripts/dark/a', 'x')
        os.chmod(self.scripts + '/dark', 0o000)
        self.addCleanup(os.chmod, self.scripts + '/dark', 0o755)
        self.assertEqual('no-permission', self.refused(self.scripts + '/dark/a', OWNER))

    def test_every_folder_from_the_start_down_is_judged(self):
        path = self.file('scripts/lane/a', 'x')
        for folder in (self.base, self.scripts, self.scripts + '/lane'):
            with self.subTest(folder=folder):
                self.owners[folder] = 777
                self.assertEqual('unsafe-folder', self.refused(path, OWNER))
                self.owners[folder] = 0
                self.assertEqual(b'x', self.refused(path, OWNER))
                del self.owners[folder]
                was = os.stat(folder).st_mode & 0o7777
                os.chmod(folder, 0o775)
                self.assertEqual('unsafe-folder', self.refused(path, OWNER))
                os.chmod(folder, was)

    def test_the_real_owner_of_a_file_is_used_when_no_function_is_given(self):
        path = self.file('scripts/a', 'x')
        self.assertEqual(b'x', lane_io.read_file(path, os.getuid(), start=self.base))
        if os.getuid() != 0:
            with self.assertRaises(lane_io.Refused) as refused:
                lane_io.read_file(path, os.getuid() + 1, start=self.base)
            self.assertEqual('unsafe-folder', refused.exception.reason)

    def test_no_file_is_left_open(self):
        path = self.file('scripts/lane/a', 'x')
        before = sorted(os.listdir('/dev/fd')) if os.path.isdir('/dev/fd') else []
        for target in (path, path + '/x', self.scripts + '/absent', self.scripts + '/absent/x', self.scripts):
            for _ in range(5):
                self.refused(target, OWNER)
        self.assertEqual(before, sorted(os.listdir('/dev/fd')) if before else [])


def read_here(base, path):
    """Run in a child by the FIFO tests."""
    try:
        return lane_io.read_file(path, os.getuid(), start=base).decode('ascii')
    except lane_io.Refused as error:
        return error.reason


class SourceTests(Loaded):
    def test_the_programs_start_at_the_root_folder(self):
        self.has(lane_io, 'read_file', 'look')
        self.has(lane_register, 'load', 'uid_min')
        for function in (lane_io.read_file, lane_io.look, lane_register.load, lane_register.uid_min):
            self.assertEqual('/', inspect.signature(function).parameters['start'].default, function.__name__)

    def test_the_example_is_a_register_with_placeholders_only(self):
        path = private.FOLDER / 'lane-register.example'
        self.assertTrue(path.exists())
        text = path.read_text(encoding='utf-8')
        self.assertNotIn('#', text)                            # a register has no comment lines
        for line in text.splitlines():
            user, session = line.split()[:2]
            self.assertRegex(user, r'\Alane[0-9]+\Z')
            self.assertRegex(session, r'\Aorc-lane[0-9]+\Z')
            for word in line.split()[2:]:
                key, equals, value = word.partition('=')
                if equals and key in ('launcher', 'run', 'role'):
                    self.assertTrue(value.startswith(('/home/OWNER/', '/usr/local/share/orchestra/')), value)
                if key == 'host':
                    self.assertEqual('HOST', value)

    @unittest.skipUnless(private.POSIX, WHY_POSIX)
    def test_the_example_reads_without_a_problem(self):
        base = os.path.realpath(tempfile.mkdtemp(prefix='libn-'))
        self.addCleanup(shutil.rmtree, base, True)
        text = (private.FOLDER / 'lane-register.example').read_text(encoding='utf-8')
        text = text.replace('/home/OWNER', base + '/OWNER').replace('/usr/local/share/orchestra', base + '/scripts')
        old = os.umask(0o022)
        try:
            os.makedirs(base + '/OWNER')
            os.makedirs(base + '/scripts/prompts')
            for word in text.split():
                if word.startswith(('run=', 'role=')):
                    Path(word.partition('=')[2]).write_text('x', encoding='utf-8')
            Path(base, 'OWNER', 'lane-register.txt').write_text(text, encoding='utf-8')
        finally:
            os.umask(old)
        entries = {'lane%d' % number: (2000 + number, '/home/lane%d' % number) for number in range(1, 9)}
        entries['OWNER'] = (os.getuid(), base + '/OWNER')
        found = lane_register.load(base + '/OWNER/lane-register.txt', os.getuid(), 'HOST', accounts=Accounts(entries),
                                   script_roots=(base + '/scripts',), start=base)
        self.assertEqual([], [(problem.line, problem.word, problem.field) for problem in found.problems])
        self.assertEqual(len(text.splitlines()), len(found.rows))


class PortableTests(unittest.TestCase):
    """The kit's suite runs on Windows, and these files are read by whatever ``python3`` a host has."""

    MINE = tuple('tools/lanecheck/' + name for name in FILES) + ('tests/test_lane_register_libn.py',
                                                                 'tests/lane_private_tmux_libn.py')

    def tree(self, name):
        path = KIT / name
        self.assertTrue(path.exists(), name + ' does not exist')
        return ast.parse(path.read_text(encoding='utf-8'), feature_version=(3, 6))

    def test_no_module_level_import_is_posix_only(self):
        for name in self.MINE:
            for node in self.tree(name).body:
                modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) else []
                with self.subTest(file=name):
                    self.assertFalse({module.split('.')[0] for module in modules} & POSIX_ONLY, (name, modules))

    def test_the_files_import_where_the_posix_modules_are_missing(self):
        code = ('import sys\n'
                'for name in ("fcntl", "pwd", "grp", "pty", "termios", "resource"):\n    sys.modules[name] = None\n'
                'sys.path[:0] = sys.argv[1:3]\n'
                'import lane_io, lane_register, test_lane_register_libn\nprint("imported")\n')
        done = subprocess.run([sys.executable, '-c', code, str(private.FOLDER), str(KIT / 'tests')], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(b'imported', done.stdout.strip(), done.stderr.decode('utf-8', 'replace')[-600:])

    def test_the_files_compile_without_a_deprecation_warning(self):
        folder = tempfile.mkdtemp(prefix='libn-')
        self.addCleanup(shutil.rmtree, folder, True)
        for name in self.MINE:
            self.assertTrue((KIT / name).exists(), name + ' does not exist')
            with warnings.catch_warnings():
                warnings.simplefilter('error', DeprecationWarning)
                py_compile.compile(str(KIT / name), cfile=os.path.join(folder, 'x.pyc'), doraise=True)

    def test_the_libraries_are_no_programs(self):
        for name in FILES:
            tree = self.tree('tools/lanecheck/' + name)
            self.assertFalse([node for node in tree.body if isinstance(node, ast.If) and '__main__' in ast.unparse(node.test)])


if __name__ == '__main__':
    unittest.main()
