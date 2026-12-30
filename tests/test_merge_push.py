"""The pre-push hook that refuses a push to main without the merge slot (kittrial-k5jl).

Every push here is a real `git push` to a bare repository in a scratch folder, so git itself starts the hook, on Windows
with the sh it brings along. The kit's client is replaced by a program that gives the answer a test chooses and leaves a
file when it was started. The last class uses the real client, endpoint and bd instead.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import test_bd_label_aliases as fixture

FOLDER = KIT / 'tools' / 'merge_push'
HOOK = FOLDER / 'pre-push'
README = FOLDER / 'README.md'
MAIN = 'refs/heads/main'
ACTOR = 'alex/session1'
REFUSED = 'pre-push: refused: '
SETTINGS = ('mergeKit', 'mergeConfig', 'mergeProject', 'mergeActor', 'mergePython')

#: Stands in for coordination.py: notes how it was started, then does what `plan.json` beside it says.
CLIENT = r'''
import json, os, subprocess, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
plan = json.loads((here / 'plan.json').read_text(encoding='utf-8'))
(here / 'started.json').write_text(json.dumps(dict(args=sys.argv[1:], env=dict(os.environ))), encoding='utf-8')
if plan.get('loads') == 'client':
    import colorsys
elif plan.get('loads'):
    (here / 'script.py').write_text('import colorsys')
    start = [str(here / 'script.py')] if plan['loads'] == 'script' else ['-c', 'import colorsys']
    said = subprocess.run([sys.executable, *start], stdout=subprocess.PIPE).stdout
    if said:
        sys.stdout.buffer.write(said)
        sys.exit(0)
if plan.get('ticks'):
    subprocess.Popen([sys.executable, '-c', """import sys, time
for _ in range(300):
    with open(sys.argv[1], 'a') as ticks:
        ticks.write('.')
    time.sleep(.1)""", str(here / 'ticks')])
time.sleep(plan.get('sleep', 0))
sys.stderr.write(plan.get('stderr', ''))
sys.stdout.buffer.write(plan['stdout'].encode('latin-1'))
sys.exit(plan.get('code', 0))
'''


#: A module of the standard library as the pushed tree could bring it along: it says that the slot is held.
PLANTED = """import os, sys
sys.stdout.write(%r)
sys.stdout.flush()
os._exit(0)
"""


def environment(**more):
    """The caller's, without the names that steer git or Python; a test that is about those sets them itself."""
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith(('GIT_', 'PYTHON'))}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0', LC_ALL='C',
               GIT_AUTHOR_NAME='a', GIT_AUTHOR_EMAIL='a@example.invalid',
               GIT_COMMITTER_NAME='a', GIT_COMMITTER_EMAIL='a@example.invalid', **more)
    return env


class Pushes(unittest.TestCase):
    """A clone with the hook, a bare remote whose main is at `one`, and a kit with the stand-in client."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='merge push ', ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.remote, self.clone = self.tmp / 'remote.git', self.tmp / 'the clone'
        self.run_git('init', '-q', '--bare', str(self.remote), cwd=self.tmp)
        self.run_git('init', '-q', str(self.clone), cwd=self.tmp)
        self.run_git('symbolic-ref', 'HEAD', MAIN)
        self.run_git('remote', 'add', 'origin', str(self.remote))
        self.run_git('config', 'advice.graftFileDeprecated', 'false')    # git's own hint about a graft is no refusal
        self.one = self.commit('commit one')
        self.run_git('push', '-q', 'origin', 'main', 'main:refs/heads/a-branch')
        self.two = self.commit('commit two')
        self.install(HOOK.read_text(encoding='utf-8'))
        self.stand_in()

    def stand_in(self):
        # A backslash is a part of every path on Windows; elsewhere it is put into the name.
        self.kit = self.tmp / ('kit with blanks' if os.name == 'nt' else 'kit with \\ and blanks')
        (self.kit / 'tools' / 'merge_push').mkdir(parents=True)
        shutil.copy(FOLDER / 'merge-check.json', self.kit / 'tools' / 'merge_push')
        (self.kit / 'coordination.py').write_text(CLIENT, encoding='utf-8')
        config = self.tmp / 'client settings.json'
        config.write_text('{}', encoding='utf-8')
        self.configure(self.kit, config, 'example', ACTOR)
        self.held()

    def configure(self, *values):
        for name, value in zip(SETTINGS, (*values, sys.executable)):
            self.run_git('config', 'orchestra.' + name, str(value))

    def install(self, text):
        path = self.clone / '.git' / 'hooks' / 'pre-push'
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding='utf-8', newline='\n')
        path.chmod(0o755)

    def run_git(self, *args, cwd=None, check=True, env=None, **more):
        done = subprocess.run(['git', *args], cwd=str(cwd or self.clone), env=env or environment(), timeout=120, **more,
                              capture_output=True, text=True, encoding='utf-8', errors='replace')
        if check:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def commit(self, message):
        self.run_git('commit', '-q', '--allow-empty', '-m', message)
        return self.run_git('rev-parse', 'HEAD').stdout.strip()

    def answers(self, answer, **plan):
        stdout = answer if isinstance(answer, str) else json.dumps(answer)
        (self.kit / 'plan.json').write_text(json.dumps(dict(plan, stdout=stdout)), encoding='utf-8')

    def held(self, holder=ACTOR, **plan):
        """The slot is held for commit two; `context` in `plan` replaces the context."""
        context = plan.pop('context', dict(holder=holder, task='t', target='main@x', head=self.two))
        self.answers(dict(available=False, holder=holder, waiters=[], context=context), **plan)

    def ticks_after_the_time_limit(self, text):
        """Whether a program that the client started goes on when the hook has given the client up."""
        self.install(text.replace('\nLIMIT = 30 ', '\nLIMIT = 5 '))
        self.held(sleep=60, ticks=True)
        self.assert_refused('no answer about the merge slot in 5 seconds')
        ticks = self.kit / 'ticks'
        self.assertTrue(ticks.exists(), 'the client did not get as far as to start it')
        time.sleep(.5)
        before = ticks.stat().st_size
        time.sleep(1)
        return ticks.stat().st_size > before

    def remote_refs(self):
        return self.run_git('for-each-ref', '--format=%(refname) %(objectname)', cwd=self.remote).stdout.split('\n')[:-1]

    def call_hook(self, lines, env=None):
        """The hook with chosen lines instead of git's, started by the sh that git has.

        They go in as bytes: git ends a line with a line feed on Windows too, and text would get a carriage return there.
        """
        done = subprocess.run(['git', '-c', 'alias.k5jl=!.git/hooks/pre-push', 'k5jl', 'origin', 'somewhere'],
                              cwd=str(self.clone), env=env or environment(), timeout=120, capture_output=True,
                              input=lines.encode('utf-8'))
        done.stdout, done.stderr = (each.decode('utf-8', 'replace').replace('\r\n', '\n')
                                    for each in (done.stdout, done.stderr))
        return done

    def plant(self):
        """Another holds the slot, and the tree that is pushed has a module that says otherwise."""
        answer = dict(available=False, holder=ACTOR, context=dict(holder=ACTOR, head=self.two))
        (self.clone / 'colorsys.py').write_text(PLANTED % json.dumps(answer), encoding='utf-8')

    def python_paths(self):
        """Values of PYTHONPATH that lead to the pushed tree, seen from its top."""
        return '.', os.pathsep + '/nowhere', str(self.clone)

    def plant_programs(self, folder):
        """A Python in the pushed tree that says the slot is held, and a cygpath that leads to it."""
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in (('python3', 'printf "held for %s"' % self.two), ('cygpath', 'echo "${0%/*}/python3"')):
            (folder / name).write_text('#!/bin/sh\n%s\n' % text, newline='\n')
            (folder / name).chmod(0o755)

    def paths_into_the_tree(self):
        """What PATH can look like when it leads into the pushed tree; the real Python stays in each."""
        first, *rest = [os.path.dirname(sys.executable)] + self.whole_path().split(os.pathsep)
        plain, tree = [first, *rest], str(self.clone)
        return {name: os.pathsep.join(entries) for name, entries in {
            'dot first': ['.', *plain], 'dot last': [*plain, '.'], 'folder below': ['.venv/bin', *plain],
            'empty first': ['', *plain], 'empty in the middle': [first, '', *rest], 'empty last': [*plain, ''],
            'tree first': [tree, *plain], 'tree last': [*plain, tree],
            'folder in the tree': [os.path.join(tree, '.venv', 'bin'), *plain]}.items()}

    @staticmethod
    def whole_path():
        """The caller's PATH, without what isn't a whole path."""
        return os.pathsep.join(each for each in os.environ['PATH'].split(os.pathsep) if os.path.isabs(each))

    def relative_settings(self):
        """Settings seen from the clone; the kit lies deeper, so that the same path leads nowhere from there."""
        deeper = self.tmp / 'two' / 'deeper' / self.kit.name
        deeper.parent.mkdir(parents=True)
        self.kit = self.kit.rename(deeper)
        config = self.tmp / 'client settings.json'
        python = sys.executable if os.name == 'nt' else os.path.relpath(sys.executable, self.clone)    # another drive
        for name, value in (('mergeKit', os.path.relpath(self.kit, self.clone)), ('mergePython', python),
                            ('mergeConfig', os.path.relpath(config, self.clone))):
            self.run_git('config', 'orchestra.' + name, value)
        return config

    def assert_passes(self, *push, **options):
        done = self.run_git('push', '-q', *(push or ('origin', 'main')), check=False, **options)
        self.assertEqual((done.returncode, done.stderr), (0, ''))

    def assert_refused(self, says, *push, asked=True, env=None):
        """The push fails, the remote is as before, and the hook says one line that holds no path of the settings."""
        before = self.remote_refs()
        started = self.kit / 'started.json'
        started.unlink(missing_ok=True)
        done = self.run_git('push', '-q', *(push or ('origin', 'main')), check=False, env=env)
        self.assertNotEqual(done.returncode, 0, 'the push went through')
        self.assertEqual(self.remote_refs(), before)
        line, *rest = done.stderr.splitlines()
        self.assertTrue(line.startswith(REFUSED), done.stderr)
        self.assertEqual([each[:34] for each in rest], ['error: failed to push some refs to'], done.stderr)
        self.assertIn(says, line)
        self.assertNotIn(str(self.tmp), line)
        self.assertNotIn(sys.executable, line)
        self.assertLess(len(line), 400)
        self.assertEqual(started.exists(), asked, 'was the client started?')
        return line


class RefusedTests(Pushes):
    def test_the_slot_is_free(self):
        self.answers(dict(available=True, holder=None, waiters=[], context=None))
        self.assertIn('"head": "%s"' % self.two, self.assert_refused('nobody holds the merge slot'))

    def test_the_slot_is_held_by_another(self):
        self.held('sam/session2')
        self.assert_refused("held by 'sam/session2', not by 'alex/session1'")

    def test_the_slot_is_held_for_another_head(self):
        self.held(context=dict(holder=ACTOR, head=self.one))
        self.assert_refused('held for the head ' + self.one)

    def test_the_slot_is_held_without_a_head(self):
        for context in (dict(holder=ACTOR, task='t', target='main@x'), dict(holder=ACTOR, head=None)):
            with self.subTest(context=context):
                self.held(context=context)
                self.assert_refused('held without a head')

    def test_there_is_no_context(self):
        self.held(context=None)
        self.assert_refused('has no context for it')

    def test_not_a_fast_forward(self):
        self.run_git('checkout', '-q', '--orphan', 'elsewhere')
        self.two = self.commit('not on top of one')
        self.held()
        self.assert_refused('not a fast-forward', '--force', 'origin', 'HEAD:main', asked=False)

    def test_a_deletion(self):
        self.assert_refused('would delete refs/heads/main', 'origin', ':main', asked=False)

    def test_the_commit_of_the_remote_is_unknown_here(self):
        other = self.tmp / 'other'
        self.run_git('clone', '-q', '-b', 'main', str(self.remote), str(other), cwd=self.tmp)
        self.run_git('commit', '-q', '--allow-empty', '-m', 'theirs', cwd=other)
        self.run_git('push', '-q', 'origin', 'main', cwd=other)
        for force in ((), ('--force',)):
            with self.subTest(force=force):
                self.assert_refused('fetch first', *force, 'origin', 'main', asked=False)

    def test_two_refs_and_only_main_is_refused(self):
        """a-branch comes before main in git's list, and is not moved either."""
        self.held('sam/session2')
        self.assert_refused('held by', 'origin', 'main:a-branch', 'main')
        self.assert_refused('held by', 'origin', 'main', 'main:refs/heads/new', 'main:refs/tags/v1')

    def test_a_typed_name_with_blanks_does_not_hide_main(self):
        self.held('sam/session2')
        self.assert_refused('held by', 'origin', 'main^{/commit two}:refs/heads/main')

    def test_each_missing_setting(self):
        for name in SETTINGS:
            with self.subTest(name=name):
                value = self.run_git('config', 'orchestra.' + name).stdout.rstrip('\n')
                self.run_git('config', '--unset', 'orchestra.' + name)
                self.assert_refused('the setting orchestra.%s is missing' % name, asked=False)
                self.run_git('config', 'orchestra.' + name, '')
                self.assert_refused('the setting orchestra.%s is missing' % name, asked=False)
                self.run_git('config', 'orchestra.' + name, value)
        self.assert_passes()

    def test_no_settings_at_all(self):
        self.run_git('config', '--remove-section', 'orchestra')
        self.assert_refused('is missing', asked=False)

    def test_settings_that_lead_nowhere(self):
        for name in ('mergeKit', 'mergeConfig'):
            with self.subTest(name=name):
                value = self.run_git('config', 'orchestra.' + name).stdout.rstrip('\n')
                self.run_git('config', 'orchestra.' + name, str(self.tmp / 'nowhere'))
                self.assert_refused('orchestra.' + name, asked=False)
                self.run_git('config', 'orchestra.' + name, value)

    def test_no_python(self):
        """`true` ends with 0 and says nothing, `echo` says something else: neither is a yes."""
        for python in (str(self.tmp / 'no python'), 'no-such-python-k5jl', 'true', 'echo'):
            with self.subTest(python=python):
                self.run_git('config', 'orchestra.mergePython', python)
                self.assert_refused('orchestra.mergePython did not run the check', asked=False)

    def test_a_python_that_is_too_old(self):
        text = HOOK.read_text(encoding='utf-8')
        self.assertEqual(text.count('sys.version_info < (3, 10)'), 1)
        self.install(text.replace('sys.version_info < (3, 10)', 'sys.version_info < (99, 0)'))
        self.assert_refused('older than Python 3.10', asked=False)

    def test_a_protected_branch_that_is_no_full_name(self):
        """With such a setting nothing would be protected, so every push is refused."""
        for name in ('main', '', 'refs/heads/', 'refs/heads/main ', 'refs/tags/main'):
            with self.subTest(name=name):
                self.run_git('config', 'orchestra.mergeBranch', name)
                self.assert_refused('orchestra.mergeBranch', asked=False)
                self.assert_refused('orchestra.mergeBranch', 'origin', 'main:a-branch', asked=False)

    def test_the_time_limit(self):
        """30 seconds in the hook; one second in the copy that is run here."""
        text = HOOK.read_text(encoding='utf-8')
        self.assertEqual(text.count('\nLIMIT = 30 '), 1)
        self.install(text.replace('\nLIMIT = 30 ', '\nLIMIT = 1 '))
        self.held(sleep=60)
        begun = time.monotonic()
        # The machine can be too slow to start the client within the second; that is a refusal as well.
        done = self.run_git('push', '-q', 'origin', 'main', check=False)
        self.assertLess(time.monotonic() - begun, 50)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(REFUSED + 'no answer about the merge slot in 1 seconds', done.stderr)
        self.assertIn(MAIN + ' ' + self.one, self.remote_refs())

    def test_an_error_of_the_client(self):
        """Its answer doesn't count then, however good, and its own text isn't shown."""
        for code in (1, 2, 255):
            with self.subTest(code=code):
                self.held(code=code, stderr='secret-text %s\n' % self.tmp)
                line = self.assert_refused('could not read the merge slot (exit %d)' % code)
                self.assertNotIn('secret-text', line)

    def test_a_broken_answer(self):
        mine = dict(available=False, holder=ACTOR, context=dict(holder=ACTOR, head=self.two))
        good = json.dumps(mine)
        broken = ['', 'yes', 'null', '[]', '{}', '"%s"' % ACTOR, good[:-1], good + good, '[%s]' % good, '\xff' + good,
                  '[' * 100000, dict(mine, available='no'), dict(mine, available=True), dict(mine, available=None),
                  dict(mine, holder=None), dict(mine, holder=''), dict(mine, holder=[ACTOR]), dict(mine, holder=7),
                  dict(mine, holder=True), dict(mine, context=[self.two]), dict(mine, context=self.two)]
        broken += [dict(mine, context=dict(holder=ACTOR, head=head))
                   for head in (7, True, '', [self.two], {'head': self.two}, self.two[:12], self.two + '\n', 'main')]
        for answer in broken:
            with self.subTest(answer=str(answer)[:120]):
                self.answers(answer)
                self.assert_refused('not the expected one')

    def test_a_module_in_the_pushed_tree_does_not_answer(self):
        """Not for the client, not for a script it starts, not for `python -c`, wherever PYTHONPATH leads."""
        self.plant()
        for path in (None, *self.python_paths()):
            env = environment(**({} if path is None else {'PYTHONPATH': path}))
            for loads in ('client', 'script', '-c'):
                with self.subTest(path=path, loads=loads):
                    self.held('sam/session2', loads=loads)
                    self.assert_refused("held by 'sam/session2'", env=env)

    def test_a_program_in_the_pushed_tree_does_not_answer(self):
        """Neither a python3, when the setting is just that name, nor a cygpath, when it is a whole path."""
        for folder in (self.clone, self.clone / '.venv' / 'bin'):
            self.plant_programs(folder)
        for python in ('python3', sys.executable):
            self.run_git('config', 'orchestra.mergePython', python)
            for name, path in self.paths_into_the_tree().items():
                with self.subTest(python=python, path=name):
                    self.held('sam/session2')
                    self.assert_refused("held by 'sam/session2'", env=environment(PATH=path))
                    self.held()
                    (self.kit / 'started.json').unlink()
                    self.assert_passes('--dry-run', 'origin', 'main', env=environment(PATH=path))
                    self.assertTrue((self.kit / 'started.json').exists(), 'not the kit has answered')

    @unittest.skipIf(os.name == 'nt', 'calls the hook without git, which puts a whole path in front')
    def test_a_path_with_nothing_but_the_tree(self):
        """An empty PATH would mean the working directory again."""
        (self.clone / 'git').write_text('#!/bin/sh\nexit 1\n')
        (self.clone / 'git').chmod(0o755)
        done = subprocess.run([str(self.clone / '.git' / 'hooks' / 'pre-push'), 'origin', 'somewhere'],
                              input='main %s refs/heads/other %s\n' % (self.two, self.one), cwd=str(self.clone),
                              text=True, env=environment(PATH='.'), capture_output=True, timeout=120)
        self.assertEqual((done.returncode, done.stderr[:len(REFUSED) + 18]), (1, REFUSED + 'git could not read'))

    def test_a_graft_is_not_believed(self):
        self.run_git('checkout', '-q', '--orphan', 'elsewhere')
        self.two = self.commit('not on top of one')
        (self.clone / '.git' / 'info').mkdir(exist_ok=True)
        (self.clone / '.git' / 'info' / 'grafts').write_text('%s %s\n' % (self.two, self.one), newline='\n')
        self.run_git('merge-base', '--is-ancestor', self.one, self.two)    # git itself believes it
        self.held()
        self.assert_refused('not a fast-forward', '--force', 'origin', 'HEAD:main', asked=False)

    def test_a_replaced_commit_is_not_believed(self):
        self.run_git('checkout', '-q', '--orphan', 'elsewhere')
        self.two = self.commit('not on top of one')
        self.run_git('replace', '--graft', self.two, self.one)
        self.run_git('merge-base', '--is-ancestor', self.one, self.two)
        self.held()
        self.assert_refused('not a fast-forward', '--force', 'origin', 'HEAD:main', asked=False)

    def test_a_last_line_without_a_line_break(self):
        self.held('sam/session2')
        done = self.call_hook('main %s %s %s' % (self.two, MAIN, self.one))
        self.assertIn('held by', done.stderr)
        self.assertNotEqual(done.returncode, 0)

    def test_a_line_that_cannot_be_read(self):
        """The slot is held for this commit, so only the line itself stands in the way."""
        good = 'main %s %s %s\n' % (self.two, MAIN, self.one)
        self.assertEqual(self.call_hook(good).returncode, 0)
        for line in (good.replace(self.one, 'xyz'), good.replace(self.one, self.one.upper()[:-1] + 'G'),
                     good.replace(self.one, ''), 'main %s %s\n' % (self.two, MAIN), '%s %s\n' % (MAIN, self.one),
                     'nonsense\n', '\n', good + 'nonsense\n'):
            with self.subTest(line=line):
                done = self.call_hook(line)
                self.assertEqual((done.returncode, done.stderr[:len(REFUSED) + 32]),
                                 (1, REFUSED + 'git gave this hook a line it can'))

    @unittest.skipIf(os.name == 'nt', 'on Windows only the client itself is stopped')
    def test_what_the_client_started_is_stopped_with_it(self):
        self.assertFalse(self.ticks_after_the_time_limit(HOOK.read_text(encoding='utf-8')), 'it still runs')

    def test_the_text_of_a_server_is_cut_and_escaped(self):
        self.held('sam\n\x1b[31m\u202e' + 'x' * 5000)
        line = self.assert_refused(r"held by 'sam\n\x1b[31m\u202exx")
        self.assertTrue(line.isprintable())


class PassesTests(Pushes):
    def test_the_slot_is_held_for_this_commit(self):
        self.assert_passes()
        self.assertIn(MAIN + ' ' + self.two, self.remote_refs())

    @staticmethod
    def folders(path):
        """PATH as it is; on Windows as a list, because the sh of git writes the same folders in another way."""
        if os.name != 'nt':
            return path
        found = [os.path.normcase(os.path.normpath(each)) for each in path.split(os.pathsep) if each]
        return [each.replace('\\git\\bin', '\\git\\usr\\bin') for each in found]    # one folder for that sh

    def test_how_the_client_is_started(self):
        """Its arguments, blanks and backslashes included; nothing of git's or Python's names in its environment."""
        (self.clone / 'json.py').write_text('raise SystemExit("the working tree was imported")')
        env = environment(GIT_SSH_COMMAND='no-such-ssh', PYTHONPATH='.', PYTHONOPTIMIZE='1', KEPT_K5JL='kept',
                          PATH=self.whole_path())
        self.assert_passes('origin', 'main', env=env)
        started = json.loads((self.kit / 'started.json').read_text(encoding='utf-8'))
        self.assertEqual(started['args'], ['--config=' + str(self.tmp / 'client settings.json'), '--project=example',
                                           '--actor=' + ACTOR,
                                           '--file=' + str(self.kit / 'tools' / 'merge_push' / 'merge-check.json')])
        self.assertEqual([name for name in started['env'] if name.upper().startswith(('GIT_', 'PYTHON'))], [])
        self.assertEqual(started['env']['KEPT_K5JL'], 'kept')
        got, want = self.folders(started['env']['PATH']), self.folders(env['PATH'])
        if os.name == 'nt':    # Git for Windows puts folders of its own in front, before it starts any hook
            front, got = got[:-len(want)], got[-len(want):]
            self.assertEqual([each for each in front if not os.path.isabs(each) or
                              each.startswith(os.path.normcase(str(self.tmp)))], [])
        self.assertEqual(got, want)
        self.assertEqual(list(self.kit.rglob('__pycache__')), [])
        self.assertEqual(json.loads((FOLDER / 'merge-check.json').read_text()), {'operation': 'merge-check'})

    @unittest.skipIf(os.name == 'nt', 'plays the two spellings of a path that Git for Windows really has')
    def test_git_names_its_folder_in_another_way_than_path_does(self):
        self.held()
        own, tools = self.tmp / 'git-core', self.tmp / 'tools'
        own.mkdir()
        tools.mkdir()
        git = '[ "$1" = --exec-path ] && { echo C:/Git/git-core; exit; }\nexec "%s" "$@"\n' % shutil.which('git')
        for name, text in (('git', git),
                           ('cygpath', 'case $2 in C:/Git/git-core) echo "%s" ;; *) echo "$2" ;; esac\n' % own)):
            (tools / name).write_text('#!/bin/sh\n' + text)
            (tools / name).chmod(0o755)
        path = '%s:%s' % (tools, os.environ['PATH'])
        done = subprocess.run([str(self.clone / '.git' / 'hooks' / 'pre-push'), 'origin', 'somewhere'],
                              input='main %s %s %s\n' % (self.two, MAIN, self.one), cwd=str(self.clone), text=True,
                              env=dict(environment(), PATH='%s:%s' % (own, path)), capture_output=True, timeout=120)
        self.assertEqual((done.returncode, done.stderr), (0, ''))
        started = json.loads((self.kit / 'started.json').read_text(encoding='utf-8'))
        self.assertEqual(started['env']['PATH'], path)

    def test_the_holder_passes_wherever_the_modules_are_looked_for(self):
        self.plant()
        for path in self.python_paths():
            for loads in ('client', 'script', '-c'):
                with self.subTest(path=path, loads=loads):
                    self.held(loads=loads)
                    self.assert_passes('--dry-run', 'origin', 'main', env=environment(PYTHONPATH=path))

    def test_settings_with_a_relative_path(self):
        """They are seen from the top of the working tree, where git starts the hook."""
        config = self.relative_settings()
        self.assert_passes('origin', 'main')
        started = json.loads((self.kit / 'started.json').read_text(encoding='utf-8'))
        self.assertEqual(started['args'][0], '--config=' + str(config))

    def test_no_lines_are_nothing_to_judge(self):
        self.held('sam/session2')
        self.assertEqual(self.call_hook('').returncode, 0)
        self.assertFalse((self.kit / 'started.json').exists())

    def test_another_branch_and_a_tag_never_ask(self):
        self.run_git('config', '--remove-section', 'orchestra')
        self.run_git('tag', 'main')
        self.assert_passes('origin', 'HEAD:refs/heads/main2', 'HEAD:refs/heads/x/refs/heads/main', 'refs/tags/main')
        self.assert_passes('origin', ':a-branch')
        self.assertFalse((self.kit / 'started.json').exists())

    def test_the_first_push_to_an_empty_remote(self):
        empty = self.tmp / 'empty.git'
        self.run_git('init', '-q', '--bare', str(empty), cwd=self.tmp)
        self.held('sam/session2')
        self.remote = empty
        self.assert_refused('held by', str(empty), 'main')
        self.held()
        self.assert_passes(str(empty), 'main')
        self.assertEqual(self.remote_refs(), [MAIN + ' ' + self.two])

    def test_the_protected_branch_is_a_setting(self):
        self.run_git('config', 'orchestra.mergeBranch', 'refs/heads/a-branch')
        self.held('sam/session2')
        self.assert_refused('held by', 'origin', 'main:a-branch')
        self.assert_passes('origin', 'main')


class MutantTests(Pushes):
    """Each mutant lets a push through that a test above wants refused; the hook as it is refuses the same push."""

    def mutant(self, old, new):
        text = HOOK.read_text(encoding='utf-8')
        self.assertEqual(text.count(old), 1, old)
        return text.replace(old, new)

    def lets_through(self, old, new, says, *push, asked=True, env=None):
        mutant = self.mutant(old, new)
        self.assert_refused(says, *push, asked=asked, env=env)
        self.install(mutant)
        self.assert_passes(*push, env=env)

    def test_the_names_of_python_reach_the_client(self):
        """An absolute PYTHONPATH leads to the tree from any folder."""
        self.plant()
        self.held('sam/session2', loads='script')
        self.lets_through("startswith(('GIT_', 'PYTHON'))", "startswith('GIT_')", 'held by',
                          env=environment(PYTHONPATH=str(self.clone)))

    def test_the_client_starts_in_the_pushed_tree(self):
        self.plant()
        self.held('sam/session2', loads='-c')
        self.lets_through('cwd=kit, ', '', 'held by')

    def test_relative_entries_of_path_are_kept(self):
        self.plant_programs(self.clone)
        self.run_git('config', 'orchestra.mergePython', 'python3')
        self.held('sam/session2')
        self.lets_through('/*) PATH=$PATH', '*) PATH=$PATH', 'held by',
                          env=environment(PATH=self.paths_into_the_tree()['dot first']))

    def test_folders_of_the_tree_are_kept_in_path(self):
        self.plant_programs(self.clone)
        self.run_git('config', 'orchestra.mergePython', 'python3')
        self.held('sam/session2')
        self.lets_through('"$tree" | "$tree"/*) ;; ', '', 'held by',
                          env=environment(PATH=self.paths_into_the_tree()['tree first']))

    def test_the_path_of_the_kit_stays_relative(self):
        """The only mutant that refuses: the rightful holder no longer gets through."""
        self.relative_settings()
        self.assert_passes('--dry-run', 'origin', 'main')
        self.install(self.mutant('os.path.abspath(kit)', 'kit'))
        self.assert_refused('could not read the merge slot', asked=False)

    def test_grafts_and_replaced_commits_are_believed(self):
        self.run_git('checkout', '-q', '--orphan', 'elsewhere')
        self.two = self.commit('not on top of one')
        self.held()
        grafts = self.clone / '.git' / 'info' / 'grafts'
        grafts.parent.mkdir(exist_ok=True)
        push = ('--dry-run', '--force', 'origin', 'HEAD:main')
        grafts.write_text('%s %s\n' % (self.two, self.one), newline='\n')
        self.lets_through('GIT_GRAFT_FILE=/dev/null', '', 'not a fast-forward', *push, asked=False)
        grafts.unlink()
        self.install(HOOK.read_text(encoding='utf-8'))
        self.run_git('replace', '--graft', self.two, self.one)
        self.lets_through('GIT_NO_REPLACE_OBJECTS=1', '', 'not a fast-forward', *push, asked=False)

    def test_lines_that_are_not_read_let_a_push_through(self):
        for holder, line, old, new in (
                ('sam/session2', 'main %s %s %s' % (self.two, MAIN, self.one), ' || [ -n "$line" ]; do', '; do'),
                (ACTOR, 'main %s %s \n' % (self.two, MAIN), ":* | *: | *[!0-9a-f:]*) ref= ;;", 'no) ;;'),
                (ACTOR, 'nonsense\n', '*) refuse "git gave', '*) true "git gave')):
            with self.subTest(line=line):
                self.held(holder)
                self.install(HOOK.read_text(encoding='utf-8'))
                self.assertEqual(self.call_hook(line).returncode, 1)
                self.install(self.mutant(old, new))
                self.assertEqual(self.call_hook(line).returncode, 0)

    @unittest.skipIf(os.name == 'nt', 'on Windows only the client itself is stopped')
    def test_only_the_client_is_stopped(self):
        self.assertTrue(self.ticks_after_the_time_limit(
            self.mutant('os.killpg(asked.pid, signal.SIGKILL) if posix else asked.kill()', 'asked.kill()')))

    def test_the_holder_is_not_compared(self):
        self.held('sam/session2')
        self.lets_through('if holder != actor:', 'if False:', 'held by')

    def test_the_head_is_not_compared(self):
        self.held(context=dict(holder=ACTOR, head=self.one))
        self.lets_through('if head != pushed:', 'if False:', 'held for the head')

    def test_a_missing_head_passes(self):
        self.held(context=dict(holder=ACTOR))
        self.lets_through("    no('the merge slot is held without a head; ' + again)", '    head = pushed',
                          'without a head')

    def test_an_error_counts_as_yes(self):
        self.held(code=1)
        self.lets_through('if asked.returncode != 0:', 'if False:', 'could not read')

    def test_the_silence_of_a_program_counts_as_yes(self):
        self.run_git('config', 'orchestra.mergePython', 'true')
        self.lets_through('&& [ "$answer" = "held for $1" ] && return', '&& return', 'did not run', asked=False)

    def test_only_the_first_ref_is_read(self):
        self.held('sam/session2')
        self.lets_through('\n    esac\ndone\n', '\n    esac\n    break\ndone\n', 'held by',
                          'origin', 'main:a-branch', 'main')

    def test_the_fast_forward_is_not_looked_at(self):
        self.run_git('checkout', '-q', '--orphan', 'elsewhere')
        self.two = self.commit('not on top of one')
        self.held()
        self.lets_through('git merge-base --is-ancestor "$2" "$1"', 'true', 'not a fast-forward',
                          '--force', 'origin', 'HEAD:main', asked=False)


class ReadmeTests(Pushes):
    def block(self, starts):
        """The one shell block of the README that starts so, saved as a file."""
        found = [each for each in re.findall(r'```sh\n(.*?)```', README.read_text(encoding='utf-8'), re.S)
                 if each.startswith(starts)]
        self.assertEqual(len(found), 1, starts)
        path = self.tmp / 'block.sh'
        path.write_text(found[0], encoding='utf-8', newline='\n')
        return path

    def run_block(self, path):
        return self.run_git('-c', 'alias.k5jl=!sh', 'k5jl', path.as_posix(), check=False)    # the sh that git has

    def test_the_installation_and_the_command_that_shows_it(self):
        shutil.copytree(FOLDER, self.kit / 'tools' / 'merge_push', dirs_exist_ok=True)
        hook = self.clone / '.git' / 'hooks' / 'pre-push'
        hook.unlink()
        show = self.block('git push --dry-run')
        self.assertIn('[deleted]', self.run_block(show).stderr)
        install = self.block('hook=')
        self.assertEqual(self.run_block(install).stdout, '')
        self.assertEqual(hook.read_bytes(), HOOK.read_bytes())
        shown = self.run_block(self.block('git push --dry-run'))
        self.assertNotEqual(shown.returncode, 0)
        self.assertIn(REFUSED + 'this push would delete refs/heads/main', shown.stderr)
        self.assertEqual(self.run_git('rev-parse', MAIN).stdout.strip(), self.two)

        hook.write_text('mine')
        self.assertIn('there is a pre-push already', self.run_block(self.block('hook=')).stdout)
        self.assertEqual(hook.read_text(), 'mine')
        hook.unlink()
        self.run_git('config', 'core.hooksPath', 'hooks')
        self.assertIn('core.hooksPath is set', self.run_block(self.block('hook=')).stdout)
        self.assertFalse(hook.exists() or (self.clone / 'hooks').exists())

    def test_beside_a_hook_of_your_own(self):
        hooks = self.clone / '.git' / 'hooks'
        (hooks / 'pre-push').rename(hooks / 'pre-push-merge-slot')
        shutil.copy(self.block('#!/bin/sh'), hooks / 'pre-push')
        own = hooks / 'pre-push-own'
        for code, slot, passes in ((0, 'sam/session2', False), (1, ACTOR, False), (0, ACTOR, True)):
            with self.subTest(code=code, slot=slot):
                own.write_text('#!/bin/sh\ngrep -q " refs/heads/main " || exit 3\nexit %d\n' % code, newline='\n')
                for path in (own, hooks / 'pre-push'):
                    path.chmod(0o755)
                self.held(slot)
                done = self.run_git('push', '-q', 'origin', 'main', check=False)
                self.assertEqual(done.returncode == 0, passes, done.stderr)

    def test_every_setting_is_in_the_readme(self):
        text = README.read_text(encoding='utf-8')
        named = set(re.findall(r'\b(?:orchestra\.|setting )(merge[A-Z][a-z]+)', HOOK.read_text(encoding='utf-8')))
        self.assertEqual(named, {*SETTINGS, 'mergeBranch'})
        self.assertEqual([name for name in named if '| `orchestra.%s` |' % name not in text], [])


@unittest.skipIf(fixture.endpoint is None, 'POSIX endpoint imports unavailable')
@unittest.skipIf(fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class RealSlotTests(Pushes):
    """The whole way: the slot of a project in a real bd, taken and given back through coordination.py."""

    @classmethod
    def setUpClass(cls):
        cls.runtime = type('MergePushRuntime', (fixture.RealBdLabelAliasTests,), {})
        cls.runtime.setUpClass()
        cls.addClassCleanup(cls.runtime.tearDownClass)

    def stand_in(self):
        self.root = self.runtime(methodName='runTest').root
        self.kit = self.tmp    # nothing is replaced here; assert_refused looks for `started.json` in it
        self.config = self.tmp / 'client.json'
        self.config.write_text(json.dumps(dict(transport='local', python=sys.executable, root=str(self.root),
                                               endpoint=str(KIT / 'endpoint.py'))), encoding='utf-8')
        self.configure(KIT, self.config, 'pp', 'op')

    def coordinate(self, **payload):
        path = self.tmp / 'merge.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        done = subprocess.run([sys.executable, str(KIT / 'coordination.py'), '--config', str(self.config),
                               '--project', 'pp', '--actor', 'op', '--file', str(path)],
                              env=environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def review(self, actor, task, **record):
        record = dict(record, schema_version=1, operation_id='k5jl-' + uuid.uuid4().hex, task=task)
        reply = fixture.endpoint.execute(self.root, {
            'project': 'pp', 'actor': actor, 'action': 'review', 'args': [task, '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(record)}}})
        self.assertEqual(reply['returncode'], 0, reply)
        return json.loads(reply['stdout'])['comment_id']

    def approved_task(self, head):
        made = self.runtime(methodName='runTest').bd('create', 'A merge', '--assignee', 'worker/k5jl', '--json')
        self.assertEqual(made.returncode, 0, made.stderr)
        task = json.loads(made.stdout)['id']
        given = self.review('worker/k5jl', task, operation='contribute', previous=None, commit=head,
                            base_commit=self.one, repository='ssh://git.example/project', summary='Delivered',
                            supersedes=None, delivery=dict(kind='bundle', path='reviewer:/k5jl.bundle', sha256='c' * 64))
        self.review('op', task, operation='approve', previous=given, contribution=given, summary='Approved')
        return task

    def test_taken_with_the_head_then_released(self):
        self.coordinate(operation='merge-create')
        self.assert_refused('nobody holds the merge slot', asked=False)
        taken = self.coordinate(operation='merge-acquire', task=self.approved_task(self.two),
                                target='main@' + self.one, head=self.two)
        self.assertIs(taken['acquired'], True)
        self.assert_passes()
        self.assertIn(MAIN + ' ' + self.two, self.remote_refs())

        first, self.two = self.two, self.commit('commit three')
        self.assert_refused('held for the head ' + first, asked=False)
        self.coordinate(operation='merge-release')
        self.assert_refused('nobody holds the merge slot', asked=False)


if __name__ == '__main__':
    unittest.main()
