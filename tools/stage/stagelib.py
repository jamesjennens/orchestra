"""What stage.py and pm_deliver.py share: the walk, the sums files, and putting a tree on the far side.

"The far side" is a lane's account on this host (through sudo) or another host (through ssh). A Far is a
function that turns an argument list into the command that runs it there. The far side is Linux with GNU
or uutils coreutils, and GNU findutils and tar. Every path goes there as an argument, never as shell text.

Every failure is a Refused: the program prints it on stderr, prints nothing on stdout and exits non-zero.
"""
import contextlib
import hashlib
import json
import os
import posixpath
import re
import secrets
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

SOURCE_SUMS = 'SHA256SUMS'
STAGE_SUMS = 'SHA256SUMS.stage'
BLOCK = 1024 * 1024
ASK_LIMIT = 600     # seconds for one far-side check; the tests set a smaller one
COPY_LIMIT = 600    # seconds for one whole copy, up to the end of tar; a very large folder may need more
SUMS_LINE = re.compile(r'([0-9a-fA-F]{64}) [ *](.+)')
HEX = re.compile(r'[0-9a-f]{64}')
RECEIPT = 'kit-stage-receipt-v1'
RECEIPT_FIELDS = {'schema': str, 'user': str, 'dest': str, 'sums': str, 'files': int}
SSH = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10']


class Refused(Exception):
    """Why nothing was staged, typed or delivered."""


def tell(program, text):
    sys.stderr.write('%s: %s\n' % (program, text))


# ---- names -------------------------------------------------------------------------------------------------

def name_problem(name):
    """Why a file name cannot travel in a sums file, or None."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return 'its name holds a control character'
    if '\\' in name:
        return 'its name holds a backslash'
    try:
        name.encode('utf-8')
    except UnicodeEncodeError:
        return 'its name is not UTF-8'
    return None


def account(name):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', name):
        raise Refused('not a user name: %r' % name)
    return name


def far_path(text):
    """A path on the far side, tidied: absolute, or relative to the home folder there."""
    if not text or name_problem(text):
        raise Refused('not a usable destination: %r' % text)
    if text.startswith('~'):
        raise Refused('%r: give a path relative to the home folder there, without the ~' % text)
    if '..' in text.split('/'):
        raise Refused('%r has a .. in it' % text)
    path = posixpath.normpath(text)
    if path.startswith('//'):
        path = path[1:]
    if path in ('/', '.'):
        raise Refused('not a usable destination: %r' % text)
    return path


def inside(path, folder):
    """Whether path is folder, or lies below it."""
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:                                  # two drives (Windows)
        return False


# ---- the local tree ----------------------------------------------------------------------------------------

def walk(root):
    """The (folders, files) below root, relative with '/', sorted. Anything else that is there is Refused."""
    folders, files, waiting = [], [], ['']
    while waiting:
        prefix = waiting.pop()
        for entry in os.scandir(os.path.join(root, prefix)):
            rel = prefix + entry.name
            problem = name_problem(entry.name)
            if problem:
                raise Refused('%r: %s' % (rel, problem))
            if entry.is_symlink():
                raise Refused('%s is a symbolic link: it has no sum and would travel unchecked' % rel)
            if entry.is_dir(follow_symlinks=False):
                folders.append(rel)
                waiting.append(rel + '/')
            elif entry.is_file(follow_symlinks=False):
                files.append(rel)
            else:
                raise Refused('%s is neither a file nor a folder' % rel)
    return sorted(folders), sorted(files)


def copy_tree(source, target):
    """Copy source into the empty folder target; everything in the copy is writable by its owner. Its files."""
    folders, files = walk(source)
    for rel in folders:
        path = os.path.join(target, rel)
        os.mkdir(path)
        os.chmod(path, stat.S_IMODE(os.stat(os.path.join(source, rel)).st_mode) & 0o777 | 0o700)
    for rel in files:
        path = os.path.join(target, rel)
        shutil.copyfile(os.path.join(source, rel), path)
        looked = os.stat(os.path.join(source, rel))
        os.chmod(path, stat.S_IMODE(looked.st_mode) & 0o777 | 0o600)
        os.utime(path, ns=(looked.st_atime_ns, looked.st_mtime_ns))
    return files


def change_modes(root, change):
    """chmod everything below root, and root last."""
    folders, files = walk(root)
    for rel in files + sorted(folders, reverse=True) + ['']:
        path = os.path.join(root, rel) if rel else root
        os.chmod(path, change(stat.S_IMODE(os.stat(path).st_mode)))


def read_only(mode):
    return mode & ~0o222


def readable_by_all(mode):
    """chmod a+rX."""
    return mode | 0o444 | (0o111 if mode & 0o111 else 0)


def remove_tree(root):
    """Remove a folder this program made, read-only or not."""
    if os.path.isdir(root):
        for folder, _, _ in os.walk(root):
            os.chmod(folder, 0o700)
        shutil.rmtree(root)


# ---- sums --------------------------------------------------------------------------------------------------

def digest_of(path):
    found = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(BLOCK), b''):
            found.update(block)
    return found.hexdigest()


def write_sums(root, name, files):
    """Write root/name over files, a list made before that file exists, so it never lists itself. Its digest.

    Every line names its file as ./REL: sha256sum reads a bare - from stdin, and a name that starts with a dash
    or a space stays a name.
    """
    text = ''.join('%s  ./%s\n' % (digest_of(os.path.join(root, rel)), rel) for rel in files)
    with open(os.path.join(root, name), 'x', encoding='utf-8', newline='\n') as handle:
        handle.write(text)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def check_sums(root, name, files):
    """Check every line of root/name against files (the walk of root). Returns the files it does not list."""
    try:
        with open(os.path.join(root, name), encoding='utf-8', newline='\n') as handle:
            lines = handle.read().split('\n')
    except UnicodeDecodeError:
        raise Refused('%s is not UTF-8' % name)
    if lines[-1] == '':
        lines.pop()
    if not lines:
        raise Refused('%s is empty' % name)
    there, listed, bad = set(files), set(), []
    for number, line in enumerate(lines, 1):
        match = SUMS_LINE.fullmatch(line)
        if not match:
            raise Refused('%s line %d is not a sums line' % (name, number))
        rel = match.group(2)
        rel = rel[2:] if rel.startswith('./') else rel
        if rel == name:
            raise Refused('%s lists itself, so it can never verify. A command like "find ... > %s" does that: the '
                          'file is there before find runs. Regenerate it without its own line.' % (name, name))
        listed.add(rel)
        if rel not in there:
            bad.append('%s (missing)' % rel)
        elif digest_of(os.path.join(root, rel)) != match.group(1).lower():
            bad.append('%s (digest differs)' % rel)
    if bad:
        raise Refused('%s does not verify: %s%s' % (name, ', '.join(bad[:10]),
                                                    ' and %d more' % (len(bad) - 10) if len(bad) > 10 else ''))
    return sorted(there - listed - {name})


# ---- the receipt -------------------------------------------------------------------------------------------

def read_receipt(path):
    """The receipt at path, or None when nothing is there. Anything else that is there is Refused."""
    if not os.path.lexists(path):
        return None
    problem = Refused('%s is there and is not a receipt of stage.py: it is left alone' % path)
    if os.path.islink(path) or not os.path.isfile(path):
        raise problem
    with open(path, 'rb') as handle:
        data = handle.read(65536)
    try:
        found = json.loads(data.decode('utf-8'))
    except (ValueError, RecursionError):
        raise problem
    if not isinstance(found, dict) or {name: type(value) for name, value in found.items()} != RECEIPT_FIELDS \
            or found['schema'] != RECEIPT:
        raise problem
    return found


def write_receipt(path, user, dest, sums, files):
    """Write the receipt whole, through a temporary file and a rename."""
    handle, partial = tempfile.mkstemp(prefix='.receipt-', dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump({'schema': RECEIPT, 'user': user, 'dest': dest, 'sums': sums, 'files': files}, stream)
            stream.write('\n')
        os.replace(partial, path)
    except BaseException:
        os.unlink(partial)
        raise


# ---- the far side ------------------------------------------------------------------------------------------

def lane(user):
    """The lane's account on this host. -H: $HOME there is the lane's own home folder."""
    return lambda argv: ['sudo', '-n', '-H', '-u', account(user)] + list(argv)


def host(name):
    """The ssh account on another host."""
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]*', name):
        raise Refused('not a host name: %r' % name)
    return lambda argv: SSH + [name, ' '.join(shlex.quote(each) for each in argv)]


#: Begins every far-side script. place: the path $1, absolute or below the home folder there.
#: below: $1 must lie below the home folder there, and no folder between the two may be a symbolic link;
#: d = $1 by its physical path, parent = the folder that holds it (cd -P, so a home folder that is reached
#: through a link is fine). A folder that does not exist yet is made later, by mkdir, and is no link.
#: anywhere: the absolute path $1 may lie outside the home folder there (a push only). Outside it, no folder
#: from / down to $1 may be a symbolic link, so the path given is the physical path; below it, as below.
#: steps: no folder from $1 on along the relative path $2 is a symbolic link (the last name is not looked at).
#: inspect: every sum of $2 in the folder $1 verifies; got = the digest of $2, n = the number of files.
#: A pipe has the status of its last command only, so the others say on 3 that they failed: n is then no number.
PRELUDE = r'''
LC_ALL=C; export LC_ALL
no() { printf '%s\n' "$1" >&2; exit 1; }
place() {
  case $1 in
    /*) d=$1 ;;
    *) case ${HOME-} in /*) d=${HOME%/}/$1 ;; *) no 'there is no home folder there' ;; esac ;;
  esac
}
below() {
  case ${HOME-} in /*) ;; *) no 'there is no home folder there' ;; esac
  home=$(cd -P -- "$HOME" && pwd -P) || no "the home folder $HOME cannot be entered"
  [ "$home" != / ] || no 'the home folder there is /'
  case $1 in
    "${HOME%/}"/?*) rest=${1#"${HOME%/}"/} ;;
    "$home"/?*) rest=${1#"$home"/} ;;
    *) no "$1 is not below the home folder $HOME there: refused" ;;
  esac
  d=$home/$rest
  parent=${d%/*}
  steps "$home" "$rest"
}
anywhere() {
  case ${HOME-} in
    /*) home=$(cd -P -- "$HOME" 2> /dev/null && pwd -P) || home=/
      if [ "$home" != / ]; then
        case $1 in "${HOME%/}"/?* | "$home"/?*) below "$1"; return ;; esac
      fi ;;
  esac
  d=$1
  parent=${d%/*}
  steps '' "${d#/}"
}
steps() {
  at=$1
  left=$2
  while :; do
    case $left in */*) ;; *) break ;; esac
    at=$at/${left%%/*}
    left=${left#*/}
    if [ -L "$at" ]; then no "$at is a symbolic link: refused, as nothing may land behind a link"; fi
    if [ -e "$at" ] && [ ! -d "$at" ]; then no "$at is not a folder"; fi
  done
}
physical() {
  set -- "${1:-/}"
  [ "$(cd -P -- "$1" && pwd -P)" = "$1" ] || no "$1 is not where it was looked at (a symbolic link?): refused"
}
inspect() {
  cd -- "$1" || exit 1
  { [ -f "$2" ] && [ ! -L "$2" ]; } || no "$1 has no file $2"
  # First what each name is, then the sums: sha256sum -c opens whatever a line names, through a link too,
  # and waits for ever on a FIFO.
  odd=$(find . ! -type f ! -type d -print) || exit 1
  [ -z "$odd" ] || no "neither a file nor a folder in $1: $odd"
  sha256sum -c --strict --quiet -- "$2" >&2 || no "$2 does not verify in $1"
  n=$({ { find . -type f -print0 || echo find >&3; } | { tr -dc '\000' || echo tr >&3; } | wc -c; } 3>&1) || exit 1
  case $n in '' | *[!0-9' ']*) no "the files in $1 could not be counted" ;; esac
  got=$(sha256sum < "$2") || exit 1
  got=${got%% *}
}
'''

#: dest, below or anywhere (see PRELUDE), token, folders to make: answer absent (and make the partial folder beside dest) or present.
OPEN = r'''
place "$1"
case $2 in anywhere) anywhere "$d" ;; *) below "$d" ;; esac
if [ -e "$d" ] || [ -L "$d" ]; then printf 'present\n%s\nend\n' "$d"; exit 0; fi
mkdir -p -- "${parent:-/}" || exit 1
physical "$parent"
p=$parent/.${d##*/}.partial-$3
mkdir -- "$p" || exit 1
shift 3
for each do mkdir -p -- "$p/$each" || exit 1; done
printf 'absent\n%s\nend\n' "$d"
'''

#: partial, the folder in it that holds the tree, final name, sums name, digest, number of files:
#: check, make read-only, and only then give the folder its final name. The far account owns the partial
#: folder, so it may have put a link in its place since the first call: that is refused, never renamed.
#: mv -T is not POSIX, but both GNU and uutils coreutils have it.
SEAL = r'''
physical "$1"
case $2 in .) ;; *) physical "$1/$2" ;; esac
inspect "$1/$2" "$4"
[ "$got" = "$5" ] || no "$4 is not the one that was sent"
[ "$n" -eq "$6" ] || no "$n files arrived, $6 were sent"
chmod -R a-w . || exit 1
cd / || exit 1
physical "${3%/*}"
if [ -e "$3" ] || [ -L "$3" ]; then no "CLASH: $3 appeared meanwhile"; fi
mv -T -- "$1" "$3" || exit 1
physical "$3"
case $2 in .) ;; *) physical "$3/$2" ;; esac
printf 'sealed\n%s\nend\n' "$got"
'''

#: dest, sums name: what stands there now, and its physical path, which must be the one in the receipt. A link
#: on the way is refused as for a stage: it could lead to the folder of another task, with a true receipt.
LOOK = r'''
place "$1"
below "$d"
[ ! -L "$d" ] || no "$d is a symbolic link: refused"
there=$(cd -P -- "$d" && pwd -P) || no "$d cannot be entered"
inspect "$there" "$2"
printf 'verified\n%s\n%s\n%s\nend\n' "$got" "$n" "$there"
'''


def script(text, *args):
    return ['sh', '-c', PRELUDE + text, 'stage'] + [str(each) for each in args]


@contextlib.contextmanager
def given_up(process, what, limit):
    """Around every wait for process: when its time is over, or the PM stops it by hand, kill it and go on.

    Not subprocess.run(timeout=...): it kills the child and then waits for it, but sudo runs as root, so the
    kill is not permitted and that wait would never end.
    """
    try:
        yield
    except BaseException as error:
        try:
            process.kill()
        except OSError:
            pass
        if isinstance(error, subprocess.TimeoutExpired):
            raise Refused('%s: no answer within %d seconds. Something may still run there' % (what, limit))
        raise


def ask(argv, what):
    """Run a far-side check; its stdout. A sudo or ssh that fails is a refusal, never an answer, and so is one
    that gives no answer within ASK_LIMIT seconds (sha256sum waits for ever on a FIFO, for one).
    """
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    except OSError as error:
        raise Refused('%s: cannot run %s: %s' % (what, argv[0], error.strerror))
    with given_up(process, what, ASK_LIMIT):
        out = process.communicate(timeout=ASK_LIMIT)[0]
    if process.returncode:
        raise Refused('%s failed (exit %d)' % (what, process.returncode))
    return out


def answer(data, pattern, what):
    """The groups of the one answer that is expected; any other byte is a refusal."""
    match = re.fullmatch(pattern, data)
    if not match:
        raise Refused('%s: unexpected answer %r. Does something print at login there?' % (what, data[:200]))
    return [os.fsdecode(each) for each in match.groups()]


class TimedPipe:
    """The write side of a pipe to a child, for tarfile: a write that is not taken by the deadline is given up."""

    def __init__(self, pipe, deadline):
        self.number, self.deadline = pipe.fileno(), deadline
        os.set_blocking(self.number, False)

    def write(self, data):
        rest = memoryview(data)
        while rest:
            left = self.deadline - time.monotonic()
            if left <= 0 or not select.select([], [self.number], [], left)[1]:
                raise subprocess.TimeoutExpired('the copy', COPY_LIMIT)
            try:
                rest = rest[os.write(self.number, rest):]
            except BlockingIOError:
                pass
        return len(data)


def send_tree(argv, root, folders, files):
    """Stream the tree into a far-side tar, all of it within COPY_LIMIT seconds. Only tar runs there."""
    def member(rel, looked, kind, least):
        info = tarfile.TarInfo('./' + rel)
        info.type, info.mtime = kind, int(looked.st_mtime)
        info.mode = stat.S_IMODE(looked.st_mode) & 0o777 | least
        return info

    try:
        # stdout goes to our stderr: nothing of a failed copy may reach our stdout.
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=2, bufsize=0)
    except OSError as error:
        raise Refused('the copy: cannot run %s: %s' % (argv[0], error.strerror))
    failure = None
    deadline = time.monotonic() + COPY_LIMIT
    with given_up(process, 'the copy', COPY_LIMIT):
        try:
            with tarfile.open(fileobj=TimedPipe(process.stdin, deadline), mode='w|',
                              format=tarfile.PAX_FORMAT) as archive:
                for rel in folders:
                    archive.addfile(member(rel, os.stat(os.path.join(root, rel)), tarfile.DIRTYPE, 0o700))
                for rel in files:
                    with open(os.path.join(root, rel), 'rb') as handle:
                        looked = os.fstat(handle.fileno())
                        info = member(rel, looked, tarfile.REGTYPE, 0o600)
                        info.size = looked.st_size
                        archive.addfile(info, handle)
        except OSError as error:
            failure = error
        try:
            process.stdin.close()
        except OSError as error:
            failure = failure or error
        code = process.wait(timeout=deadline - time.monotonic())
    if code:
        raise Refused('the copy failed (exit %d)' % code)
    if failure:
        raise Refused('the copy failed: %s' % failure)


def put(program, far, dest, root, name, folders_there=(), into='.', outside_home=False, sealed_note=''):
    """Put the tree root under the name dest on the far side, whole and checked, or not at all.

    root/name is its sums file. The tree goes into the folder `into` of dest. Three calls: is dest free (and
    make a partial folder beside it), tar and nothing else, check and rename. Returns the absolute dest.
    dest must lie below the home folder there; with outside_home, an absolute dest need not. sealed_note: what
    the caller has to say of a folder that got its final name although the last call failed.
    """
    folders, files = walk(root)
    sums = digest_of(os.path.join(root, name))
    token = secrets.token_hex(6)
    scope = 'anywhere' if outside_home and dest.startswith('/') else 'below'

    def partial_of(path):
        return posixpath.join(posixpath.dirname(path), '.%s.partial-%s' % (posixpath.basename(path), token))

    what = 'the check whether %s is free' % dest
    try:
        state, final = answer(ask(far(script(OPEN, dest, scope, token, *folders_there)), what),
                              rb'(absent|present)\n(/[^\n]*)\nend\n', what)
    except BaseException:
        tell(program, 'if %s was made, it is left there' % partial_of(dest))
        raise
    if state == 'present':
        raise Refused('CLASH: %s is already there' % final)
    partial = partial_of(final)
    left = 'left there, for you to remove: %s' % partial
    try:
        send_tree(far(['tar', '-xf', '-', '-C', posixpath.normpath(posixpath.join(partial, into))]),
                  root, folders, files)
        # The last call may fail after its rename: its answer is lost, or it took too long.
        left += '. If that is gone, it has its final name %s already%s' % (final, sealed_note)
        what = 'the check of what arrived'
        sealed, = answer(ask(far(script(SEAL, partial, into, final, name, sums, len(files))), what),
                         rb'sealed\n([0-9a-f]{64})\nend\n', what)
        if sealed != sums:
            raise Refused('%s there is not the one that was sent' % name)
    except BaseException:                               # also when the PM stops it by hand
        tell(program, left)
        raise
    return final
