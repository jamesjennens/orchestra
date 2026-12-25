"""Shared by the tests of tools/lanecheck: no lane test can reach a real tmux server (kittrial-libn).

The name does not start with ``test_``, so discovery does not run it. It holds
- the wrapper: a small script ``private-tmux`` that talks to a private server only;
- the guard: an audit hook that stops any command naming a file ``tmux`` BEFORE it starts;
- ``load`` and ``in_child``, so that a missing program or a hang is a FAIL and not an ERROR or a stuck suite.

An audit hook cannot be removed, so it is installed once and does nothing unless a lane test module is
running. Nothing here imports a POSIX-only module at module level.
"""
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
FOLDER = KIT / 'tools' / 'lanecheck'
REAL_TMUX = '/usr/bin/tmux'
WRAPPER = 'private-tmux'
POSIX = os.name == 'posix'
LINUX = sys.platform.startswith('linux')
HAVE_TMUX = LINUX and os.path.exists(REAL_TMUX) and os.path.exists('/usr/bin/timeout')
#: Given to the one child of ``run_module_guarded``, as an argument and never from the environment.
CHILD_FLAG = '--lane-guarded-child'

#: ``stopped``: commands the guard refused. ``wrapped``: how each command that names the wrapper goes out.
GUARD = {'on': 0, 'installed': False, 'stopped': [], 'wrapped': []}


class RealTmux(BaseException):
    """A test was about to run the real tmux. Not an ``Exception``, so no program can swallow it."""


def load(name):
    """(module, None), or (None, why). The tests assert on it, so a missing program is a FAIL."""
    if str(FOLDER) not in sys.path:
        sys.path.insert(0, str(FOLDER))
    try:
        return importlib.import_module(name), None
    except Exception as error:
        return None, '%s: %s' % (type(error).__name__, error)


# ------------------------------------------------------------------------------------------- the guard

def _words(event, arguments):
    """Every word of the command an audit event is about."""
    found = []
    if event == 'os.system':
        parts = [arguments[0]]
    else:                                            # Popen: (executable, args, cwd, env); exec, spawn: (path, args, env)
        parts = [arguments[0]]
        parts += [arguments[1]] if isinstance(arguments[1], (str, bytes, os.PathLike)) else list(arguments[1] or ())
    for part in parts:
        if part is None:
            continue
        text = os.fsdecode(part)
        found.append(text)
        if any(space in text for space in ' \t\n;|&'):         # a shell line: its words count too
            found.extend(text.replace(';', ' ').replace('|', ' ').replace('&', ' ').split())
    return found


def _hook(event, arguments):
    if not GUARD['on'] or event not in ('subprocess.Popen', 'os.posix_spawn', 'os.exec', 'os.system'):
        return
    words = _words(event, arguments)
    names = [word.rstrip('/').rpartition('/')[2] for word in words]
    if 'tmux' in names:
        GUARD['stopped'].append(words)
        raise RealTmux('a lane test was about to run the real tmux: %r' % (words,))
    for word, name in zip(words, names):
        if name == WRAPPER:
            try:
                last = Path(word).read_text(encoding='utf-8').strip().splitlines()[-1]
            except OSError:
                last = 'unreadable'
            GUARD['wrapped'].append(last)


def guard_on():
    """For ``setUpModule``, and for a child interpreter before it calls anything."""
    if not GUARD['installed']:
        sys.addaudithook(_hook)
        GUARD['installed'] = True
    GUARD['on'] += 1


def guard_off():
    GUARD['on'] -= 1


# ----------------------------------------------------------------------------------------- the wrapper

class PrivateTmux:
    """One private server in ``folder``. ``path`` is what every program under test gets as its tmux."""

    def __init__(self, folder, name='libn'):
        self.folder = Path(folder)
        self.path = str(self.folder / WRAPPER)
        self.calls_file = self.folder / 'calls'
        with open(self.path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write('#!/bin/sh\n'
                         'unset TMUX\n'
                         "TMUX_TMPDIR='%s'; export TMUX_TMPDIR\n"
                         "printf '%%s\\n' \"$*\" >> '%s'\n"
                         "exec %s -f /dev/null -L %s \"$@\"\n" % (self.folder, self.calls_file, REAL_TMUX, name))
        os.chmod(self.path, 0o700)

    def run(self, *words):
        """The tests' own calls go through the wrapper too."""
        done = subprocess.run([self.path] + list(words), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=20)
        return done.returncode, done.stdout, done.stderr

    def calls(self):
        return self.calls_file.read_text(encoding='utf-8').splitlines() if self.calls_file.exists() else []

    def stop(self):
        self.run('kill-server')


# ------------------------------------------------------------------------------------ child interpreters

def in_child(module, function, limit, *arguments):
    """Run ``module.function(*arguments)`` of a test file in a fresh interpreter, guard on, for ``limit`` s.

    Returns what the function returned (as JSON carries it), or the word ``hung``, or ``failed: ...``."""
    code = ('import sys, json, importlib\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'import lane_private_tmux_libn as private\n'
            'private.guard_on()\n'
            'answer = getattr(importlib.import_module(sys.argv[2]), sys.argv[3])(*sys.argv[4:])\n'
            'sys.stdout.write("\\nANSWER " + json.dumps(answer) + "\\n")\n'
            'sys.stdout.flush()\n')
    child = subprocess.Popen([sys.executable, '-c', code, str(KIT / 'tests'), module, function] + list(arguments),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = child.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        return 'hung'
    for line in out.decode('utf-8', 'replace').splitlines():
        if line.startswith('ANSWER '):
            return json.loads(line[len('ANSWER '):])
    return 'failed: ' + err.decode('utf-8', 'replace')[-600:]


def run_module_guarded(file, folder, limit=300):
    """Run every other test of the test file ``file`` in a fresh interpreter with the guard on; its report."""
    report = Path(folder) / 'guarded.json'
    child = subprocess.run([sys.executable, str(file), CHILD_FLAG, str(report)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=limit)
    if not report.exists():
        return {'ran': 0, 'said': child.stdout.decode('utf-8', 'replace')[-2000:]}
    answer = json.loads(report.read_text(encoding='utf-8'))
    answer['said'] = child.stdout.decode('utf-8', 'replace')[-2000:]
    return answer


def child_main(module, without):
    """The ``__main__`` of a guarded child: all tests of ``module`` but ``without``, then the report."""
    import unittest
    report = sys.argv[sys.argv.index(CHILD_FLAG) + 1]

    def tests(suite):
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                for test in tests(item):
                    yield test
            elif item.id().rpartition('.')[2] != without:
                yield item

    guard_on()
    suite = unittest.TestSuite(tests(unittest.defaultTestLoader.loadTestsFromModule(module)))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    Path(report).write_text(json.dumps({
        'ran': result.testsRun, 'bad': [case.id() for case, _ in result.failures + result.errors],
        'stopped': GUARD['stopped'], 'wrapped': GUARD['wrapped']}), encoding='utf-8')
