#!/usr/bin/env python3
"""Copy a lane's delivery, checked before and after, with nothing but tar in the tar stream.

  pm_deliver.py pull --host H --user LANE --out OUTDIR --marker DONE-X --to deliveries/NAME
  pm_deliver.py push --host H --from deliveries/NAME --to inbox/NAME

pull: ssh call A runs the checks and answers in fixed lines. Only if they pass, ssh call B runs tar and
nothing else. What arrived is checked again. push copies such a folder on to another host: is --to free, tar
and nothing else, check and rename. On failure there is no --to folder, stdout is empty, the reason is on
stderr and the exit code is not 0 (1 refused, 2 usage). See README.md beside this file.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause.
    sys.stderr.write('pm_deliver.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import os
import secrets
import shutil
import subprocess
import tarfile
from pathlib import Path

sys.dont_write_bytecode = True      # a __pycache__ beside this file would break the sums of a kit folder
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stagelib  # noqa: E402
from stagelib import SOURCE_SUMS, Refused  # noqa: E402

PROGRAM = 'pm_deliver.py'
LANE_SUMS = 'SHA256SUMS.lane'

#: out folder, marker, sums name. Before sha256sum -c opens anything: no hard link (tar would send its second
#: name as a link), no name that a sums file must escape, and only plain sums lines with relative names that
#: stay in the folder (sha256sum -c opens whatever a line names, /etc/hosts or ../x as well).
CHECKS = r'''
cd -- "$1" || exit 1
{ [ -f "$2" ] && [ ! -L "$2" ]; } || no "$1 has no marker $2"
{ [ -f "$3" ] && [ ! -L "$3" ]; } || no "$1 has no file $3"
hard=$(find . -type f -links +1 -print) || exit 1
[ -z "$hard" ] || no "a hard link (a file with more than one name) in $1: $hard"
odd=$(find . \( -name '*[[:cntrl:]]*' -o -name '*\\*' \) -print) || exit 1
[ -z "$odd" ] || no "a name with a control character or a backslash in $1, which a sums file must escape"
failed=$({ { find . -print0 || echo find >&3; } | iconv -f UTF-8 -t UTF-8 > /dev/null 2>&1 || echo iconv >&3; } 3>&1)
case $failed in '') ;; *iconv*) no "a name in $1 is not UTF-8" ;; *) no "the names in $1 could not be listed" ;; esac
grep -n -v -E -e '^[0-9a-fA-F]{64} [ *][^/]' -- "$3" >&2
case $? in 0) no "$3 in $1 has a line above that is not a plain relative sums line (absolute or escaped?)" ;;
  1) ;; *) exit 1 ;; esac
grep -n -E -e '^[0-9a-fA-F]{64} [ *](.*/)?[.][.](/|$)' -- "$3" >&2
case $? in 0) no "$3 in $1 has a line above whose name leaves the folder (..)" ;; 1) ;; *) exit 1 ;; esac
inspect "$1" "$3"
printf 'checked\n%s\n%s\nend\n' "$got" "$n"
'''


def unpack(stream, target):
    """Unpack the tar file stream into the empty folder target: files and folders only, and no byte besides."""
    trouble = ('the tar stream is not one whole archive (%s). Something besides tar wrote into it, or it was '
               'cut short')
    end = 0
    try:
        with tarfile.open(stream, 'r:') as archive:
            for member in archive:
                rel = member.name[2:] if member.name.startswith('./') else member.name
                parts = rel.split('/')
                if stagelib.name_problem(rel) or rel.startswith('/') or '..' in parts or '' in parts:
                    raise Refused('the delivery has an entry with the name %r' % member.name)
                path = os.path.join(target, *parts)
                end = member.offset_data
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not member.issparse():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, 'xb') as handle, archive.extractfile(member) as data:
                        shutil.copyfileobj(data, handle)
                    os.chmod(path, 0o644 | member.mode & 0o111)
                    end += (member.size + 511) // 512 * 512
                else:
                    raise Refused('%s is neither a plain file nor a folder (a link, also a hard link, is refused)' % rel)
    except tarfile.TarError as error:
        raise Refused(trouble % error)
    # tarfile stops without an error at stray bytes between two members, and never looks behind the archive.
    # An archive ends with at least two zero blocks, and tar writes only zeros after them.
    zeros = 0
    with open(stream, 'rb') as handle:
        handle.seek(end)
        for block in iter(lambda: handle.read(stagelib.BLOCK), b''):
            if block.strip(b'\0'):
                raise Refused(trouble % 'stray bytes after the last member')
            zeros += len(block)
    if zeros < 1024:
        raise Refused(trouble % 'no end of archive')


def fetch(argv, stream, target):
    """ssh call B: the stream into a file of ours, and only a stream that ended well, in time, is unpacked."""
    try:
        try:
            with open(stream, 'xb') as handle:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle)
                with stagelib.given_up(process, 'the copy', stagelib.COPY_LIMIT):
                    code = process.wait(timeout=stagelib.COPY_LIMIT)
        except OSError as error:
            raise Refused('the copy: %s' % error)
        if code:
            raise Refused('the copy failed (exit %d)' % code)
        os.mkdir(target)
        unpack(stream, target)
    finally:
        if os.path.exists(stream):
            os.unlink(stream)


def verify(folder, sums, count, marker, allowed):
    """What arrived is what call A checked, with the marker, and every other file is in the lane's sums. The files."""
    files = stagelib.walk(folder)[1]
    if SOURCE_SUMS not in files or stagelib.digest_of(os.path.join(folder, SOURCE_SUMS)) != sums:
        raise Refused('%s is not the one that was checked: the folder changed meanwhile' % SOURCE_SUMS)
    if len(files) != count:
        raise Refused('%d files arrived, %d were checked: the folder changed meanwhile' % (len(files), count))
    if marker not in files:
        raise Refused('the marker %s is not among the files that arrived: the folder changed meanwhile' % marker)
    unlisted = sorted(set(stagelib.check_sums(folder, SOURCE_SUMS, files)) - allowed - {marker})
    if unlisted:
        raise Refused("not in the lane's %s: %s. Name each file you know about with --allow-unlisted"
                      % (SOURCE_SUMS, ', '.join(unlisted)))
    return files


def finish(folder, files):
    """Keep the lane's sums as SHA256SUMS.lane, write ours over every file, lock the folder. (digest, count)."""
    if LANE_SUMS in files:
        raise Refused('the delivery already has a file %s' % LANE_SUMS)
    os.rename(os.path.join(folder, SOURCE_SUMS), os.path.join(folder, LANE_SUMS))
    files = sorted(set(files) - {SOURCE_SUMS} | {LANE_SUMS})
    sums = stagelib.write_sums(folder, SOURCE_SUMS, files)
    stagelib.change_modes(folder, stagelib.read_only)
    return sums, len(files)


def pull(args):
    far = stagelib.host(args.host)
    out = stagelib.far_path(args.out)
    if not out.startswith('/'):
        raise Refused('--out %s: give the absolute path on the host' % args.out)
    if not args.marker or '/' in args.marker or args.marker in ('.', '..', SOURCE_SUMS, LANE_SUMS) \
            or stagelib.name_problem(args.marker):
        raise Refused('not a marker name: %r' % args.marker)
    if not args.to:
        raise Refused('--to is empty')
    if '..' in args.to.replace(os.sep, '/').split('/'):     # abspath() would drop link/.. as text
        raise Refused('--to %s has a .. in it' % args.to)
    target = os.path.abspath(args.to)
    if os.path.lexists(target):
        raise Refused('%s is already there' % target)
    parent, name = os.path.split(target)
    for folder in [Path(parent)] + list(Path(parent).parents):
        if folder.is_symlink():
            raise Refused('%s is a symbolic link: give --to a folder whose way there has no link' % folder)
    if not os.path.isdir(parent):
        raise Refused('there is no folder %s' % parent)
    sudo = ['sudo', '-n', '-u', stagelib.account(args.user)]
    what = 'the checks of %s' % out
    sums, count = stagelib.answer(
        stagelib.ask(far(sudo + stagelib.script(CHECKS, out, args.marker, SOURCE_SUMS)), what),
        rb'checked\n([0-9a-f]{64})\n *([0-9]+)\nend\n', what)
    token = secrets.token_hex(6)
    partial = os.path.join(parent, '.%s.partial-%s' % (name, token))
    try:
        fetch(far(sudo + ['tar', '-C', out, '-cf', '-', '.']),
              os.path.join(parent, '.%s.stream-%s' % (name, token)), partial)
        allowed = {each[2:] if each.startswith('./') else each for each in args.allow_unlisted}
        files = verify(partial, sums, int(count), args.marker, allowed)
        digest, count = finish(partial, files)
        if os.path.lexists(target):
            raise Refused('%s appeared meanwhile' % target)
        os.rename(partial, target)
    except BaseException:                               # also when the PM stops it by hand
        if os.path.isdir(partial):
            stagelib.tell(PROGRAM, 'left there, for you to remove: %s' % partial)
        raise
    print('delivered %s sums=%s files=%d' % (target, digest[:8], count))
    return 0


def push(args):
    far = stagelib.host(args.host)
    dest = stagelib.far_path(args.to)
    if not os.path.isdir(args.source):
        raise Refused('there is no folder %r' % args.source)
    files = stagelib.walk(args.source)[1]
    if SOURCE_SUMS not in files:
        raise Refused('%s has no top-level %s' % (args.source, SOURCE_SUMS))
    unlisted = stagelib.check_sums(args.source, SOURCE_SUMS, files)
    if unlisted:
        raise Refused('not in %s: %s' % (SOURCE_SUMS, ', '.join(unlisted)))
    sums = stagelib.digest_of(os.path.join(args.source, SOURCE_SUMS))
    final = stagelib.put(PROGRAM, far, dest, args.source, SOURCE_SUMS, outside_home=True)
    print('pushed %s:%s sums=%s files=%d' % (args.host, final, sums[:8], len(files) - 1))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split('\n\n')[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    one = commands.add_parser('pull', allow_abbrev=False, help="copy a lane's out folder here")
    one.add_argument('--host', required=True, metavar='H', help='the ssh name of the host the lane is on')
    one.add_argument('--user', required=True, metavar='LANE', help="the lane's account there")
    one.add_argument('--out', required=True, metavar='OUTDIR', help="the lane's out folder, an absolute path")
    one.add_argument('--marker', required=True, metavar='DONE-X', help='the file the lane writes last')
    one.add_argument('--to', required=True, help='the folder to make here; it must not exist yet')
    one.add_argument('--allow-unlisted', action='append', default=[], metavar='NAME',
                     help="accept this file although the lane's SHA256SUMS does not list it (repeatable)")
    one.set_defaults(run=pull)
    one = commands.add_parser('push', allow_abbrev=False, help='copy a locked delivery to another host')
    one.add_argument('--host', required=True, metavar='H', help='the ssh name of that host')
    one.add_argument('--from', required=True, dest='source', metavar='FOLDER',
                     help='a folder whose SHA256SUMS lists every other file in it, as pull leaves it')
    one.add_argument('--to', required=True,
                     help='the folder to make there: relative to the home folder, or absolute, also outside it')
    one.set_defaults(run=push)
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
