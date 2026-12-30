"""office_dolt.spawn_process: a child whose parent is gone ends itself (kittrial-q2yk round 3).

The kernel sends the parent-death signal only for a parent that dies after the child asked for it. A parent that
died before that is seen by the child itself: its parent is no longer the process that made it. Who adopted it does not
matter: pid 1, or a subreaper as the service manager of a user is, whose number is not 1.

The module under test is office_dolt.py, or the file named by OFFICE_DOLT_UNDER_TEST (the mutant runner,
tests/office_orc_sh_mutants.py, points it at mutated copies).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
DOLT = Path(os.environ.get('OFFICE_DOLT_UNDER_TEST') or KIT / 'office_dolt.py')

# The subreaper: it adopts what its descendants leave, starts the parent, and says how both ended and who adopted the
# child. The child's command writes the file "lived", then waits.
SUBREAPER = r'''
import ctypes, json, os, signal, subprocess, sys, time
folder, parent, when = sys.argv[1], sys.argv[2], sys.argv[4]
PR_SET_CHILD_SUBREAPER = 36
assert ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
first = subprocess.Popen([sys.executable, '-c', parent, folder] + sys.argv[3:])
said = {'me': os.getpid(), 'parent': first.wait(), 'child': None, 'lived': False}
end = time.monotonic() + 30
while time.monotonic() < end:
    said['lived'] = said['lived'] or os.path.exists(os.path.join(folder, 'lived'))
    try:
        pid, status = os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:      # (the parent collected its child itself)
        break
    if pid:
        said['child'] = status
        break
    if said['lived'] and when == 'before':
        break
    time.sleep(0.05)
said['adopted-by'] = int(open(os.path.join(folder, 'adopted-by')).read())
if said['child'] is None and when != 'never':
    said['left'] = int(open(os.path.join(folder, 'child')).read())
    os.kill(said['left'], signal.SIGKILL)
    os.waitpid(said['left'], 0)
print(json.dumps(said))
'''

# The parent: "before", it dies between the fork and the child's prctl (the child ends it, and goes on only when it was
# adopted); "after", it dies once the command runs; "never", it lives until the command ended.
PARENT = r'''
import importlib.util, os, signal, sys, time
folder, module, when = sys.argv[1:4]
sys.path.insert(0, sys.argv[4])
spec = importlib.util.spec_from_file_location('office_dolt', module)
office_dolt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(office_dolt)
def note(name, value):
    with open(os.path.join(folder, name), 'w') as out:
        out.write(str(value))
hook = office_dolt.after_fork
def late(*args):
    parent = os.getppid()
    note('child', os.getpid())
    if when == 'before':
        os.kill(parent, signal.SIGKILL)
        while os.getppid() == parent:
            time.sleep(0.01)
    note('adopted-by', os.getppid())
    hook(*args)
office_dolt.after_fork = late
command = 'import sys, time; open(sys.argv[1], "w").close(); time.sleep(float(sys.argv[2]))'
child = office_dolt.spawn_process([sys.executable, '-c', command, os.path.join(folder, 'lived'),
                                   '0' if when == 'never' else '60'], folder, os.path.join(folder, 'log'),
                                  dict(os.environ))
if when == 'never':
    sys.exit(child.wait())
while not os.path.exists(os.path.join(folder, 'lived')):
    time.sleep(0.01)
os.kill(os.getpid(), signal.SIGKILL)
'''


@unittest.skipUnless(sys.platform.startswith('linux'), 'the parent-death signal and subreapers are Linux')
class ParentDeath(unittest.TestCase):

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix='parent-death-'))
        self.addCleanup(shutil.rmtree, str(self.folder), True)

    def run_with(self, when):
        done = subprocess.run([sys.executable, '-c', SUBREAPER, str(self.folder), PARENT, str(DOLT), when, str(KIT)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        return json.loads(done.stdout.decode())

    def test_a_child_whose_parent_died_before_its_prctl_ends_itself_under_a_subreaper(self):
        said = self.run_with('before')
        self.assertEqual(said['parent'], -9)
        self.assertEqual(said['adopted-by'], said['me'], 'the subreaper did not adopt the child: nothing is tested')
        self.assertNotEqual(said['adopted-by'], 1)
        self.assertFalse(said['lived'], 'the child of a dead parent ran its command')
        self.assertIsNotNone(said['child'], 'the child of a dead parent was left')
        self.assertTrue(os.WIFEXITED(said['child']) and os.WEXITSTATUS(said['child']) == 1, said)

    def test_a_child_whose_parent_dies_later_is_killed(self):
        said = self.run_with('after')
        self.assertEqual(said['parent'], -9)
        self.assertTrue(said['lived'], said)
        self.assertIsNotNone(said['child'], 'the child outlived its parent')
        self.assertEqual(os.WTERMSIG(said['child']), 9, said)

    def test_a_child_of_a_living_parent_runs_its_command(self):
        said = self.run_with('never')
        self.assertEqual(said['parent'], 0)
        self.assertTrue(said['lived'], said)


if __name__ == '__main__':
    unittest.main()
