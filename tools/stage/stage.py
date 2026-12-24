#!/usr/bin/env python3
"""Stage a folder for a lane on this host, so that a failed stage stops everything after it.

  stage.py task --user U --task N SRC     make work/N in U's home folder: in/ (SRC), work/tmp/ and out/
  stage.py into --user U --dest D SRC     make the folder D (absolute, or below U's home folder)

SRC is only read. The lane gets a checked, read-only copy with one top-level sums file, SHA256SUMS.stage.
On failure nothing stands under the final name, stdout is empty, the reason is on stderr and the exit code
is not 0 (1 refused, 2 usage). See README.md beside this file.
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
import os
import re
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stagelib  # noqa: E402
from stagelib import SOURCE_SUMS, STAGE_SUMS, Refused  # noqa: E402

PROGRAM = 'stage.py'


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
    return stagelib.write_sums(copy, STAGE_SUMS, files, prefix='./'), len(files)


def stage(args, dest, folders_there=(), into='.', keep=None, open_to_all=False):
    far = stagelib.lane(stagelib.account(args.user))
    if not os.path.isdir(args.source):
        raise Refused('the source %r is not a folder' % args.source)
    if keep is not None:
        if stagelib.inside(keep, args.source):
            raise Refused('%s is inside the source, which is only read' % keep)
        os.makedirs(os.path.dirname(os.path.abspath(keep)), exist_ok=True)
        try:
            os.mkdir(keep)
        except FileExistsError:
            raise Refused('%s is already there' % keep)
        copy = keep
    else:
        copy = tempfile.mkdtemp(prefix='stage-')
    done = False
    try:
        sums, count = prepare(args.source, copy, args.require_sums)
        if open_to_all:
            stagelib.change_modes(copy, stagelib.readable_by_all)
        final = stagelib.put(PROGRAM, far, dest, copy, STAGE_SUMS, folders_there, into)
        if keep is not None:
            stagelib.change_modes(copy, stagelib.read_only)
        done = True
    finally:
        if keep is None or not done:
            stagelib.remove_tree(copy)
    staged = final if into == '.' else final + '/' + into
    print('staged %s stage=%s files=%d' % (staged, sums[:8], count))
    return 0


def task(args):
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', args.task):
        raise Refused('not a task folder name: %r' % args.task)
    return stage(args, 'work/' + args.task, ('in', 'work/tmp', 'out'), 'in')


def into(args):
    return stage(args, stagelib.far_path(args.dest), keep=args.keep_stage, open_to_all=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split('\n\n')[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    staging = argparse.ArgumentParser(add_help=False)
    staging.add_argument('--user', required=True, help="the lane's account on this host")
    staging.add_argument('--require-sums', action='store_true',
                         help='refuse a source without a top-level SHA256SUMS')
    staging.add_argument('source', metavar='SRC', help='the folder to stage; it is only read')
    one = commands.add_parser('task', parents=[staging], allow_abbrev=False,
                              help="make work/N in the lane's home folder: in/, work/tmp/ and out/")
    one.add_argument('--task', required=True, metavar='N', help='the task folder name')
    one.set_defaults(run=task)
    one = commands.add_parser('into', parents=[staging], allow_abbrev=False, help='make one folder')
    one.add_argument('--dest', required=True, metavar='D',
                     help="the folder to make: absolute, or below the lane's home folder")
    one.add_argument('--keep-stage', metavar='S', help='keep the checked copy here; S must not exist yet')
    one.set_defaults(run=into)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except (Refused, OSError) as error:
        stagelib.tell(PROGRAM, error)
        return 1
    except KeyboardInterrupt:
        stagelib.tell(PROGRAM, 'interrupted')
        return 130


if __name__ == '__main__':
    sys.exit(main())
