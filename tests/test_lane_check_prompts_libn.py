"""A brief that is named in a prompt or a run script is found (kittrial-libn S4).

Such a file gives the agent the same old task at every restart. The host is the made-up one of
``test_lane_check_findings_libn``: temporary folders, made-up accounts, and no tmux at all.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane_private_tmux_libn as private  # noqa: E402
import test_lane_check_findings_libn as findings  # noqa: E402

lane_io, NO_IO = private.load('lane_io')
lane_register, NO_REGISTER = private.load('lane_register')
lane_check, NO_CHECK = private.load('lane_check')

OWNER = findings.OWNER
setUpModule = private.guard_on
tearDownModule = private.guard_off

# The two tables of the plan (probe M).
NAMES_ONE = r"""
Read TASK-review-588.md and follow it
in/TASK-plan-klibn.md
see BRIEF-k637r19.
/data/scratch/agyargon/k637/in/BRIEF.md
cat ~/work/brief.txt
"$HOME/work/task.md"
claude -p 'do TASK-757'
BRIEF-650.4-r7
Your task: /srv/x/in/TASK_588.md
follow TASK-plan-klibn
claude -p "$(cat prompts/brief-k1.md)"
cat in/task-588.md
Read brief-k637r19.md
Read ${WORK}/brief.md
Read "$ITEM/BRIEF.md"
<li>TASK-review-588.md<br>
cat ../in/task_588.txt
cat ./BRIEF.md
do task-757 next
Read ${WORK}/in/TASK-588.md.
cat $1/task.md
""".strip().splitlines()
NAMES_NONE = r"""
Read the TASK-*.md file the coordinator names
TASK-<item>.md
TASK-$ITEM.md
BRIEF-${1}
your role: take one task at a time
wait for a brief
MULTITASK-5
task-wait --task TAG
/usr/local/share/orchestra/prompts/opusrev.role.txt
<item>/in/TASK-<item>.md
/data/<item>/in/BRIEF*.md
kit.py task-wait --task TAG
work is task-based
--task-id 5
one task/brief at a time
GET /v1/tasks?state=open
/usr/share/briefcase
${ITEM}/TASK-${ITEM}.md
in/task-<n>.md
in/brief-*.md
$DIR/BRIEF-$1
prompts/tasks/
cat in/task-$N.md
TASK-<item>.md<br>
brief-to-the-point
""".strip().splitlines()


class PatternTests(findings.register.Loaded):
    def setUp(self):
        super().setUp()
        self.has(lane_register, 'briefs')

    def names(self, line):
        return [name for _, name in lane_register.briefs(line.encode('utf-8'))]

    def test_every_line_of_the_table_that_names_one_is_found(self):
        self.assertEqual(21, len(NAMES_ONE))
        for line in NAMES_ONE:
            with self.subTest(line=line):
                self.assertEqual(1, len(self.names(line)), self.names(line))

    def test_ordinary_words_are_not_stale_prompt(self):
        self.assertEqual(25, len(NAMES_NONE))
        for line in NAMES_NONE:
            with self.subTest(line=line):
                self.assertEqual([], self.names(line))

    def test_a_relative_path_to_a_brief_is_stale_prompt(self):
        for line, name in (('cat ./BRIEF.md', './BRIEF.md'), ('cat ../in/task_588.txt', '../in/task_588.txt'),
                           ('see in/brief.md', 'in/brief.md')):
            self.assertEqual([name], self.names(line))

    def test_a_lowercase_task_or_brief_name_is_stale_prompt(self):
        for line, name in (('do task-757 next', 'task-757'), ('Read brief-k637r19.md', 'brief-k637r19.md'),
                           ('task-plan.txt', 'task-plan.txt'), ('Task-588', 'Task-588')):
            self.assertEqual([name], self.names(line))

    def test_a_path_behind_any_variable_is_stale_prompt(self):
        for line, name in (('Read ${WORK}/brief.md', '${WORK}/brief.md'), ('"$ITEM/BRIEF.md"', '$ITEM/BRIEF.md'),
                           ('cat $1/task.md', '$1/task.md'), ('$HOME/work/task', '$HOME/work/task')):
            self.assertEqual([name], self.names(line))

    def test_a_name_before_an_html_tag_is_stale_prompt(self):
        for line, name in (('<li>TASK-review-588.md<br>', 'TASK-review-588.md'), ('brief-k1.txt<br>', 'brief-k1.txt'),
                           ('/data/in/BRIEF.md</p>', '/data/in/BRIEF.md')):
            self.assertEqual([name], self.names(line))

    def test_the_line_number_and_each_place_are_told(self):
        text = b'role\r\n\r\nTASK-1 and BRIEF-2.md, /x/in/TASK-3.md.\r\n\xff\xfe BRIEF-4\xe9\n'
        self.assertEqual([(3, 'TASK-1'), (3, 'BRIEF-2.md'), (3, '/x/in/TASK-3.md'), (4, 'BRIEF-4')], lane_register.briefs(text))
        self.assertEqual([], lane_register.briefs(b''))

    def test_a_long_line_is_searched_whole_and_a_cut_makes_no_name(self):
        for fill in ('x', ' ', '/x', 'x '):
            for place in list(range(1480, 1600, 23)) + list(range(2020, 2056, 3)) + list(range(3560, 3600, 11)):
                before = (fill * place)[:place - 1] + ' '
                for text, count in (('/data/x/in/BRIEF.md', 1), ('TASK-review-588.md', 1), ('BRIEF-k1', 1), ('task-588.md', 1),
                                    ('TASK-588*', 0), ('MULTITASK-5', 0), ('<i>/in/BRIEF.md', 0), ('TASK-5<item>', 0), ('/v/tasks', 0)):
                    for after in ('', ' ' + 'y' * 3000):
                        found = self.names(before + text + after)
                        self.assertEqual([text] * count, found, (fill, place, text, len(after)))

    def test_a_hostile_line_does_not_hold_the_check(self):
        answer = private.in_child('test_lane_check_prompts_libn', 'hostile', 60)
        self.assertEqual([0, 0, 0], answer)


def hostile():
    """How many names 64 KiB of near misses hold. Whole, such a line would take minutes."""
    return [len(lane_register.briefs(text * (65536 // len(text)))) for text in (b'/a', b'a/', b'/task-a')]


class Prompts(findings.Host):
    def setUp(self):
        super().setUp()
        self.has(lane_check, 'scan')
        self.has(lane_io, 'list_folder')

    def scan(self, rows='', **options):
        """What the scan says, of a check whose lanes are not expected: (word, user, session, path, what)."""
        found = self.check(rows or 'lane1 orc-lane1 boot=no\n', **options)
        return [(one.word, one.user, one.session, one.path, one.reason or one.evidence['match']) for one in found
                if one.word == 'STALE-PROMPT' or one.word == 'CANNOT-CHECK']

    def role(self, content, mode=0o644):
        """A whole row whose role file has this content; the row and the path."""
        row = self.row('lane1', 'orc-lane1')
        return row, self.file('scripts/prompts/lane1.role.txt', content, mode)


class FileTests(Prompts):
    def test_a_prompt_that_names_a_task_file_is_stale_prompt(self):
        """L6. Path, line and name are told, and nothing else of the file."""
        self.running('lane1', 'orc-lane1')
        row, path = self.role('You are SECRETWORD.\nRead TASK-review-588.md OTHERWORD.\nThen BRIEF-2 and BRIEF-3.\n')
        found = self.check(row)
        self.assertEqual([('STALE-PROMPT', 'lane1', 'orc-lane1')], self.told(found))
        self.assertEqual((path, {'line': 2, 'match': 'TASK-review-588.md', 'matches': 3}), (found[0].path, found[0].evidence))
        self.assertEqual(['box lane1 orc-lane1 %s: line 2 names TASK-review-588.md (3 such places)' % path], self.said('STALE-PROMPT'))
        self.assertEqual(1, self.code)
        self.assertEqual('checked 1 rows and 1 users on box: 0 missing, 0 extra, 0 stale, 0 without launcher, 1 stale prompts, '
                         '0 not checked', self.lines[-1])
        text = '\n'.join(self.lines) + repr([vars(one) for one in found])
        self.assertNotIn('SECRETWORD', text)
        self.assertNotIn('OTHERWORD', text)

    def test_a_role_without_a_brief_is_nothing(self):
        self.running('lane1', 'orc-lane1')
        self.assertEqual([], self.check(self.role('Take one task at a time. Read the TASK-<item>.md you are sent.\n')[0]))
        self.assertEqual(0, self.code)

    def test_launcher_and_run_script_are_read_too(self):
        row = self.row('lane1', 'orc-lane1')
        run = self.file('scripts/run-lane1.sh', '#!/bin/sh\ncodex "$(cat /srv/in/BRIEF.md)"\n')
        launcher = self.file(os.path.relpath(self.launch, self.base) + '/orc-lane1.sh', '#!/bin/sh\ncodex TASK-1\n', 0o700)
        self.assertEqual([('STALE-PROMPT', 'lane1', 'orc-lane1', launcher, 'TASK-1'),
                          ('STALE-PROMPT', 'lane1', 'orc-lane1', run, '/srv/in/BRIEF.md')], self.scan(row))

    def test_a_run_script_no_row_names_is_scanned(self):
        """That is how run-opusrev.sh is found today, before any row has ``run=``. Other files are not opened."""
        run = self.file('scripts/run-opusrev.sh', 'claude -p TASK-588\n')
        role = self.file('scripts/prompts/notes', 'BRIEF-7\n')
        for name in ('scripts/run-x.txt', 'scripts/other.sh', 'scripts/deep/run-y.sh', 'other/run-z.sh'):
            self.file(name, 'TASK-1\n')
        self.assertEqual({('STALE-PROMPT', None, None, role, 'BRIEF-7'), ('STALE-PROMPT', None, None, run, 'TASK-588')},
                         set(self.scan()))
        self.assertIn('box %s: line 1 names TASK-588' % run, self.said('STALE-PROMPT'))

    def test_a_file_counts_once(self):
        row, path = self.role('TASK-1\n')
        row += self.row('lane1', 'orc-second').replace(' boot=yes', ' boot=no')
        self.role('TASK-1\n')
        self.assertEqual([('STALE-PROMPT', 'lane1', 'orc-lane1', path, 'TASK-1')], self.scan(row))

    def test_every_script_root_is_scanned(self):
        other = self.folder('second')
        self.folder('second/prompts')
        path = self.file('second/run-a.sh', 'TASK-1\n')
        found = self.check('lane1 orc-lane1 boot=no\n', '--script-root', other)
        self.assertEqual([path], [one.path for one in found if one.word == 'STALE-PROMPT'])

    def test_a_long_name_is_cut_to_80_characters(self):
        name = '/data/' + 'x' * 90 + '/BRIEF.md'
        found = self.check(self.role('see ' + name + '\n')[0])
        match = self.one(found, 'STALE-PROMPT').evidence['match']
        self.assertEqual((80, name[:71]), (len(match), match[:71]))

    def test_an_odd_file_name_is_one_clean_line(self):
        self.file('scripts/prompts/a\n\x1b[2JMISSING "b', 'TASK-1\n')
        self.check('lane1 orc-lane1 boot=no\n')
        self.assertEqual(1, len(self.said('STALE-PROMPT')))
        for line in self.lines:
            self.assertRegex(line, r'\A[ -~]+\Z')
        self.assertEqual(3, len(self.lines))                   # with NO-LAUNCHER and the summary


class RefusedTests(Prompts):
    """What could not be read whole is said, with its reason, and never taken for clean."""

    def in_child(self, name):
        """The scan of one lane whose role file is ``name``, in a child with a limit."""
        return private.in_child('test_lane_check_prompts_libn', 'scan_here', 20, self.base, os.path.join(self.base, name))

    def test_a_fifo_role_file_is_cannot_check(self):
        path = self.scripts + '/prompts/fifo'
        os.mkfifo(path, 0o644)
        self.assertEqual([['CANNOT-CHECK', 'lane1', path, 'not-regular']], self.in_child('scripts/prompts/fifo'))

    def test_a_fifo_role_file_does_not_hold_the_check(self):
        os.mkfifo(self.scripts + '/prompts/fifo', 0o644)
        self.assertNotEqual('hung', self.in_child('scripts/prompts/fifo'))

    def test_a_run_script_that_is_a_link_is_cannot_check(self):
        self.file('elsewhere/brief', 'TASK-1\n')
        os.symlink('../elsewhere/brief', self.scripts + '/run-link.sh')
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts + '/run-link.sh', 'symlink')], self.scan())
        self.assertEqual(['box %s/run-link.sh: symlink' % self.scripts], self.said('CANNOT-CHECK'))
        self.assertEqual(1, self.code)

    def test_a_script_of_a_row_that_is_no_plain_file_is_said_with_its_lane(self):
        """C-LIBN-S12-03: what the register let pass is judged again when it is opened."""
        row, path = self.row('lane1', 'orc-lane1'), self.scripts + '/run-lane1.sh'
        for make, reason in ((lambda: os.symlink('/bin/true', path), 'symlink'), (lambda: os.mkdir(path), 'not-regular')):
            os.unlink(path)
            make()
            self.assertEqual([('CANNOT-CHECK', 'lane1', 'orc-lane1', path, reason)], self.scan(row))

    def test_a_script_root_that_is_a_link_is_symlink_and_another_root_is_scanned(self):
        os.symlink('elsewhere', self.base + '/linked')
        self.folder('elsewhere/prompts')
        path = self.file('scripts/run-a.sh', 'TASK-1\n')
        found = self.check('lane1 orc-lane1 boot=no\n', '--script-root', self.base + '/linked')
        self.assertEqual((path, self.base + '/linked'), (self.one(found, 'STALE-PROMPT').path, self.one(found, 'CANNOT-CHECK').path))
        self.assertEqual('symlink', self.one(found, 'CANNOT-CHECK').reason)

    def test_a_file_over_the_cap_is_cannot_check_not_clean(self):
        row, path = self.role('x\n' * (lane_io.LIMIT // 2) + 'TASK-1')
        self.assertEqual([('CANNOT-CHECK', 'lane1', 'orc-lane1', path, 'file-too-large')], self.scan(row))
        row, path = self.role(('TASK-1\n' + 'x' * lane_io.LIMIT)[:lane_io.LIMIT])
        self.assertEqual([('STALE-PROMPT', 'lane1', 'orc-lane1', path, 'TASK-1')], self.scan(row))

    @unittest.skipIf(private.POSIX and os.geteuid() == 0, 'root may read everything')
    def test_a_file_that_may_not_be_read_is_cannot_check(self):
        row, path = self.role('TASK-1\n', 0o000)
        self.assertEqual([('CANNOT-CHECK', 'lane1', 'orc-lane1', path, 'no-permission')], self.scan(row))

    def test_a_folder_in_prompts_is_not_looked_into_and_said(self):
        self.file('scripts/prompts/old/x', 'TASK-1\n')
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts + '/prompts/old', 'not-regular')], self.scan())

    def test_a_script_root_its_group_can_write_is_cannot_check_unsafe_folder(self):
        """Nothing below it is opened, and it is said once."""
        self.file('scripts/run-a.sh', 'TASK-1\n')
        os.chmod(self.scripts, 0o775)
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts, 'unsafe-folder')], self.scan())
        self.assertEqual(['box %s: unsafe-folder' % self.scripts], self.said('CANNOT-CHECK'))
        self.assertEqual(1, self.code)
        os.chmod(self.scripts, 0o755)
        os.chmod(self.scripts + '/prompts', 0o777)
        self.assertEqual({('CANNOT-CHECK', None, None, self.scripts + '/prompts', 'unsafe-folder'),
                          ('STALE-PROMPT', None, None, self.scripts + '/run-a.sh', 'TASK-1')}, set(self.scan()))

    def test_a_script_root_of_somebody_else_is_unsafe_and_one_of_root_is_not(self):
        self.owners[self.scripts] = 1777
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts, 'unsafe-folder')], self.scan())
        self.owners[self.scripts] = 0
        self.assertEqual([], self.scan())

    def test_a_script_root_that_does_not_exist_is_never_an_empty_result(self):
        os.rmdir(self.scripts + '/prompts')
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts + '/prompts', 'parent-missing')], self.scan())
        os.rmdir(self.scripts)
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts, 'parent-missing')], self.scan())

    def test_a_folder_with_too_many_names_is_not_judged_by_some_of_them(self):
        for number in range(500):
            self.file('scripts/prompts/%03d' % number, '')
        self.assertEqual([], self.scan())
        self.file('scripts/prompts/a', 'TASK-1\n')
        self.assertEqual([('CANNOT-CHECK', None, None, self.scripts + '/prompts', 'too-many-entries')], self.scan())

    def test_an_absent_launcher_is_only_no_launcher(self):
        found = self.check(self.row('lane1', 'orc-lane1', made=False))
        self.assertEqual({'MISSING', 'NO-LAUNCHER'}, {one.word for one in found})

    def test_a_launcher_that_is_a_link_is_unsafe_and_not_read(self):
        path = os.path.join(self.launch, 'orc-lane1.sh')
        os.symlink('/etc/hostname', path)
        found = self.check(self.row('lane1', 'orc-lane1', made=False))
        self.assertEqual('unsafe', self.one(found, 'NO-LAUNCHER').evidence['state'])
        self.assertEqual(('symlink', path), (self.one(found, 'CANNOT-CHECK').reason, self.one(found, 'CANNOT-CHECK').path))

    def test_an_unsafe_launcher_folder_is_said_once(self):
        rows = self.row('lane1', 'orc-a') + self.row('lane1', 'orc-b')
        os.chmod(self.launch, 0o775)
        found = self.check(rows)
        self.assertEqual((self.launch, None), (self.one(found, 'CANNOT-CHECK').path, self.one(found, 'CANNOT-CHECK').user))
        self.assertEqual(['unsafe'] * 2, [one.evidence['state'] for one in found if one.word == 'NO-LAUNCHER'])

    def test_a_file_that_went_away_is_said(self):
        row = lane_register.Row(1, 'lane1', 'orc-lane1', 1501, '/home/lane1')
        row.role = self.scripts + '/prompts/gone'
        found = list(lane_check.scan([row], OWNER, (self.scripts,), self.base, self.owner_of))
        self.assertEqual([('CANNOT-CHECK', 'io-error', 'io-error (ENOENT)')], [(one.word, one.reason, one.text) for one in found])

    def test_no_file_is_left_open(self):
        rows = self.role('TASK-1\n')[0]
        before = sorted(os.listdir('/proc/self/fd'))
        for mode in (0o755, 0o775):
            os.chmod(self.scripts, mode)
            self.scan(rows)
        self.assertEqual(before, sorted(os.listdir('/proc/self/fd')))


def scan_here(base, role):
    """Run in a child by the FIFO tests."""
    row = lane_register.Row(1, 'lane1', 'orc-lane1', 1501, '/home/lane1')
    row.role = role
    return [[one.word, one.user, one.path, one.reason]
            for one in lane_check.scan([row], os.getuid(), (base + '/scripts',), start=base)]


if __name__ == '__main__':
    unittest.main()
