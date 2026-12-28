#!/usr/bin/env python3
"""Stage a folder for a lane on this host, so that a failed stage stops everything after it.

  stage.py task --user U --task N --receipt R SRC   make work/N in U's home folder: in/ (SRC), work/tmp/, out/
  stage.py into --user U --dest D --receipt R SRC   make the folder D, below U's home folder
  stage.py type --user U --dest IN --receipt R -- TYPER ARGS...
                                                    run TYPER, only if R says that IN was just staged for U

SRC is only read. The lane gets a checked, read-only copy with one top-level sums file, SHA256SUMS.stage.
On failure nothing stands under the final name, there is no receipt, stdout is empty, the reason is on stderr
and the exit code is not 0 (1 refused, 2 usage). `type` passes TYPER's exit code on. See README.md beside
this file.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause.
    sys.stderr.write('stage.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import errno
import os
import re
import shutil
import subprocess
import tempfile

sys.dont_write_bytecode = True      # a __pycache__ beside this file would break the sums of a kit folder
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stagelib  # noqa: E402
from stagelib import SOURCE_SUMS, STAGE_SUMS, Refused  # noqa: E402

PROGRAM = 'stage.py'
#: R.used was typed, R.void was still unused when a later stage began. The gate takes neither.
USED, VOID = '.used', '.void'
#: No guess at what a mistyped command line meant: it changes nothing, and says what that leaves.
USAGE_ERROR = ('usage error: nothing was changed. A receipt that was already at --receipt is still usable; '
               'run stage and type joined with &&.')


def prepare(source, copy, require_sums):
    """Fill the empty folder copy from source and write its SHA256SUMS.stage. Returns (digest, files listed)."""
    files = stagelib.copy_tree(source, copy)
    for name in (SOURCE_SUMS, STAGE_SUMS):
        if os.path.isdir(os.path.join(copy, name)):
            raise Refused('%s in the source is a folder' % name)
    if SOURCE_SUMS in files:
        unlisted = stagelib.check_sums(copy, SOURCE_SUMS, files)
        if unlisted:
            stagelib.tell(PROGRAM, "the source's %s does not list %d file%s; %s does"
                          % (SOURCE_SUMS, len(unlisted), '' if len(unlisted) == 1 else 's', STAGE_SUMS))
    elif require_sums:
        raise Refused('the source has no top-level %s (--require-sums)' % SOURCE_SUMS)
    # By exact path: a nested file with either name is the lane's input like any other.
    for name in (SOURCE_SUMS, STAGE_SUMS):
        if name in files:
            os.unlink(os.path.join(copy, name))
            files.remove(name)
    if not files:
        raise Refused('the source has no files')
    return stagelib.write_sums(copy, STAGE_SUMS, files), len(files)


def keep_folder(text):
    """--keep-stage without its trailing slashes. It must name a new folder: not empty, not . or .. ."""
    if text is None:
        return None
    path = text.rstrip('/' + os.sep)
    if not path or os.path.basename(path) in ('.', '..'):
        raise Refused('--keep-stage %r: give the path of a new folder' % text)
    return path


def void_older_receipt(receipt, source):
    """The first step of a stage: check the --receipt argument, then rename an older receipt R there to R.void.

    So whatever is refused after this, the older receipt cannot let this stage's message be typed over the old
    inputs. An argument that is itself refused changes nothing, and nothing inside source is ever renamed.
    The folder of R must be there: made here, a misspelled one would get the new receipt, and the older one in
    the right folder would stay usable. Returns R with that folder resolved: every later check and the write use
    this one path.
    """
    if not receipt:
        raise Refused('--receipt is empty')
    if receipt.endswith((USED, VOID)):
        raise Refused('the receipt %s: a name that ends in %s or %s is for a spent receipt' % (receipt, USED, VOID))
    if receipt.endswith(('/', os.sep)):
        raise Refused('the receipt %s ends in a slash: give the path of a file' % receipt)
    if os.path.basename(receipt) in ('.', '..'):        # as in keep_folder()
        raise Refused('the receipt %s names a folder: give the path of a file' % receipt)
    folder = os.path.dirname(receipt) or os.curdir      # as given: abspath() would drop a missing folder before a ..
    if not os.path.isdir(folder):
        raise Refused('the receipt %s: %s is not a folder that is there' % (receipt, folder))
    # Once, here: abspath() would drop link/.. as text.
    receipt = os.path.join(os.path.realpath(folder), os.path.basename(receipt))
    # A source that is not a folder is refused later, by its own check: '' would stand for the current folder here.
    if os.path.isdir(source) and stagelib.inside(receipt, source):
        raise Refused('the receipt %s is inside the source, which is only read' % receipt)
    older = stagelib.read_receipt(receipt)              # anything there that is not a receipt is refused
    can_be_made(receipt, 'the receipt')
    if older is not None:
        void_receipt(receipt)
    return receipt


def void_receipt(receipt):
    """Rename the receipt that is there to R.void, or remove it if that cannot be."""
    try:
        stagelib.read_receipt(receipt + VOID)           # never replace anything but a receipt
    except (Refused, OSError):
        remove_receipt(receipt)
        stagelib.tell(PROGRAM, '%s is not a receipt and is left alone; the receipt was removed instead'
                      % (receipt + VOID))
        return
    try:
        os.replace(receipt, receipt + VOID)
    except OSError as error:                            # a full disk, or R.void of another account (sticky folder)
        remove_receipt(receipt)
        stagelib.tell(PROGRAM, 'the receipt could not be renamed (%s); it was removed instead' % error)


def remove_receipt(receipt):
    """Remove a receipt. If even that fails, say what it means: the gate may still take it."""
    try:
        os.unlink(receipt)
    except FileNotFoundError:                           # another stage was faster
        pass
    except OSError as error:
        raise Refused('the receipt %s could not be voided and may still be usable: remove it by hand (%s)'
                      % (receipt, error))


def scratch_folders():
    """Where tempfile.gettempdir() will look, in its order."""
    named = [os.environ.get(name) for name in ('TMPDIR', 'TEMP', 'TMP')]
    return [name for name in named if name] + ['/tmp', '/var/tmp', '/usr/tmp', os.curdir]


def check_scratch(source):
    """Refuse when the private copy would be made inside source (TMPDIR may point there).

    gettempdir() tries a folder by writing a file into it, and even that would change the times of source. So the
    first folder that it can use is looked at before it is asked.
    """
    def refuse_inside(folder):
        if stagelib.inside(folder, source):
            raise Refused('the scratch folder %s is inside the source, which is only read: set TMPDIR to another one'
                          % folder)

    for folder in scratch_folders():
        if os.path.isdir(folder) and os.access(folder, os.W_OK | os.X_OK):
            refuse_inside(folder)
            break
    refuse_inside(tempfile.gettempdir())


def check_staging(args, keep):
    """Every other argument of task and into, before anything is made."""
    stagelib.account(args.user)
    if not os.path.isdir(args.source):
        raise Refused('the source %r is not a folder' % args.source)
    if keep is not None:
        if stagelib.inside(keep, args.source):
            raise Refused('the stage folder %s is inside the source, which is only read' % keep)
        if stagelib.inside(args.receipt, keep):
            raise Refused('the receipt %s is inside the stage folder %s' % (args.receipt, keep))
        if stagelib.inside(keep, args.receipt):
            raise Refused('the stage folder %s is inside the receipt %s' % (keep, args.receipt))
        if os.path.lexists(keep):
            raise Refused('%s is already there' % keep)
        can_be_made(keep, 'the stage folder')
    else:
        check_scratch(args.source)


def can_be_made(path, what):
    """Refuse path when the nearest of the folders above it that is there is not a folder, or is closed to us."""
    at = os.path.dirname(os.path.abspath(path))
    while not os.path.lexists(at):
        at = os.path.dirname(at)
    if not os.path.isdir(at):
        raise Refused('%s %s cannot be made: %s is not a folder' % (what, path, at))
    if not os.access(at, os.W_OK | os.X_OK):
        raise Refused('%s %s cannot be written in %s' % (what, path, at))


def make_folders(path, made):
    """Make the folder path and any folder above it that is missing; add each one made to made."""
    missing, at = [], os.path.abspath(path)
    while not os.path.lexists(at):
        missing.append(at)
        at = os.path.dirname(at)
    for each in reversed(missing):
        os.mkdir(each)
        made.append(each)


def say(text):
    """Print the one line on stdout, now: at the exit of Python it would be too late to void the receipt."""
    try:
        if sys.stdout is None:                          # started with a closed stdout: print() would say nothing
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        print(text, flush=True)
    except BaseException as error:
        if sys.stdout is not None:                      # what is left of the line must not be written at the exit
            with open(os.devnull, 'w') as nowhere:
                os.dup2(nowhere.fileno(), sys.stdout.fileno())
        if isinstance(error, (OSError, ValueError)):
            raise Refused('the line on stdout could not be written: %s' % error)
        raise


def withdraw_receipt(receipt):
    """After a failure at or after the write of the receipt: void it. What is then to be said of it."""
    try:
        if stagelib.read_receipt(receipt) is not None:
            void_receipt(receipt)
    except (Refused, OSError) as error:
        return str(error)
    return 'there is no receipt for it'


def clean_up(copy, made):
    """After a failure: remove the copy and every folder that was made. A second failure must not hide the first."""
    if copy is not None:
        try:
            stagelib.remove_tree(copy)
        except OSError as error:
            stagelib.tell(PROGRAM, 'the copy %s could not be removed: remove it by hand (%s)' % (copy, error))
    for folder in reversed(made):
        try:
            os.rmdir(folder)
        except OSError:
            pass


def stage(args, dest, folders_there=(), into='.', keep=None, open_to_all=False):
    """Stage, once every argument is checked and an older receipt is void.

    Everything that can fail comes before the receipt; only the line on stdout comes after it.
    """
    far = stagelib.lane(args.user)
    made, copy, final, issuing = [], None, None, False
    try:
        if keep is not None:
            make_folders(os.path.dirname(os.path.abspath(keep)), made)
            try:
                os.mkdir(keep)
            except FileExistsError:
                raise Refused('%s is already there' % keep)
            copy = keep
        else:
            copy = tempfile.mkdtemp(prefix='stage-')
        sums, count = prepare(args.source, copy, args.require_sums)
        if open_to_all:
            stagelib.change_modes(copy, stagelib.readable_by_all)
        final = stagelib.put(PROGRAM, far, dest, copy, STAGE_SUMS, folders_there, into,
                             sealed_note=', and there is no receipt for it')
        if keep is not None:
            stagelib.change_modes(copy, stagelib.read_only)
        else:
            stagelib.remove_tree(copy)
            copy = None
        staged = final if into == '.' else final + '/' + into
        issuing = True
        stagelib.write_receipt(args.receipt, args.user, staged, sums, count)
        say('staged %s stage=%s files=%d' % (staged, sums[:8], count))
    except BaseException as error:                      # also when the PM stops it by hand
        receipt = withdraw_receipt(args.receipt) if issuing else 'there is no receipt for it'
        clean_up(copy, made)
        if final is None:
            raise
        told = '%s has its final name, but %s' % (final, receipt)
        if isinstance(error, (Refused, OSError)):
            raise Refused('%s. %s' % (error, told))
        stagelib.tell(PROGRAM, told)
        raise
    return 0


def task(args):
    args.receipt = void_older_receipt(args.receipt, args.source)    # before any other check
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', args.task):
        raise Refused('not a task folder name: %r' % args.task)
    check_staging(args, None)
    return stage(args, 'work/' + args.task, ('in', 'work/tmp', 'out'), 'in')


def into(args):
    args.receipt = void_older_receipt(args.receipt, args.source)    # before any other check
    dest = stagelib.far_path(args.dest)
    keep = keep_folder(args.keep_stage)
    check_staging(args, keep)
    return stage(args, dest, keep=keep, open_to_all=True)


def type_(args):
    """The gate: TYPER runs only with a receipt for exactly this folder, which must still be what was staged."""
    if not args.typer:
        args.usage('give the typer and its arguments after --')
    far = stagelib.lane(stagelib.account(args.user))
    dest = stagelib.far_path(args.dest)
    if args.receipt.endswith((USED, VOID)):
        raise Refused('%s is a spent receipt (%s: typed already, %s: a later stage began). Nothing is typed'
                      % (args.receipt, USED, VOID))
    receipt = stagelib.read_receipt(args.receipt)
    if receipt is None:
        raise Refused('there is no receipt %s: nothing was staged, or it was typed already. Nothing is typed'
                      % args.receipt)
    if receipt['user'] != args.user:
        raise Refused('the receipt is for %s, not for %s. Nothing is typed' % (receipt['user'], args.user))
    what = 'the check of %s' % dest
    sums, count, there = stagelib.answer(
        stagelib.ask(far(stagelib.script(stagelib.LOOK, dest, STAGE_SUMS)), what),
        rb'verified\n([0-9a-f]{64})\n *([0-9]+)\n(/[^\n]*)\nend\n', what)
    if there != receipt['dest']:
        raise Refused('the receipt is for %s, not for %s (physical paths). Nothing is typed' % (receipt['dest'], there))
    if sums != receipt['sums'] or int(count) != receipt['files'] + 1:       # + 1: the sums file itself
        raise Refused('%s is not what was staged any more. Nothing is typed' % there)
    if shutil.which(args.typer[0]) is None:
        raise Refused('there is no program %s. Nothing is typed' % args.typer[0])
    used = args.receipt + USED
    stagelib.read_receipt(used)                         # refuses to replace anything but a receipt
    os.replace(args.receipt, used)                      # whoever moves it first is the only one to type
    code = subprocess.run(args.typer).returncode
    return code if code >= 0 else 128 - code


def main(argv=None):
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split('\n\n')[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    staging = argparse.ArgumentParser(add_help=False)
    staging.add_argument('--user', required=True, help="the lane's account on this host")
    staging.add_argument('--receipt', required=True, metavar='R',
                         help='the receipt to write here, last of all; an older one is first renamed to '
                              'R.void, before any other check')
    staging.add_argument('--require-sums', action='store_true',
                         help='refuse a source without a top-level SHA256SUMS')
    staging.add_argument('source', metavar='SRC', help='the folder to stage; it is only read')
    one = commands.add_parser('task', parents=[staging], allow_abbrev=False,
                              help="make work/N in the lane's home folder: in/, work/tmp/ and out/")
    one.add_argument('--task', required=True, metavar='N', help='the task folder name')
    one.set_defaults(run=task)
    one = commands.add_parser('into', parents=[staging], allow_abbrev=False, help='make one folder')
    one.add_argument('--dest', required=True, metavar='D',
                     help="the folder to make, below the lane's home folder (relative to it, or absolute)")
    one.add_argument('--keep-stage', metavar='S', help='keep the checked copy here; S must not exist yet')
    one.set_defaults(run=into)
    one = commands.add_parser('type', allow_abbrev=False, usage='%(prog)s --user U --dest IN --receipt R -- TYPER ...',
                              help='run TYPER only after a good stage')
    one.add_argument('--user', required=True, help="the lane's account on this host")
    one.add_argument('--dest', required=True, metavar='IN', help='the staged folder the message is about')
    one.add_argument('--receipt', required=True, metavar='R', help='the receipt of that stage; it works once')
    one.set_defaults(run=type_, usage=one.error)
    argv = list(sys.argv[1:] if argv is None else argv)
    typer = []
    if argv[:1] == ['type'] and '--' in argv:           # split here: everything after the first -- is the typer's
        cut = argv.index('--')
        argv, typer = argv[:cut], argv[cut + 1:]
    try:
        args = parser.parse_args(argv)
        args.typer = typer
        return args.run(args)
    except SystemExit as stop:                          # from argparse only, also for a type without a TYPER
        if stop.code:
            stagelib.tell(PROGRAM, USAGE_ERROR)
        raise
    except (Refused, OSError) as error:
        stagelib.tell(PROGRAM, error)
        return 1
    except KeyboardInterrupt:
        stagelib.tell(PROGRAM, 'interrupted')
        return 130


if __name__ == '__main__':
    sys.exit(main())
