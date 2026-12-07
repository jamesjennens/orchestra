"""Cumulative stack trial of a batch order (kittrial-5bb.682).

Merge-trees each ITEM onto the base plus everything before it (commit-tree after each clean or proved
step), prints clean or conflict per item with the conflicted files and the colliding earlier items, and the
final tree id. --compare REF checks that a built stack has the trial's final tree.

  stack_trial.py --base REF [--repo PATH] [--resolution ITEM=COMMIT]... [--compare REF] [--json] ITEM...

Every REF is resolved to a full SHA once, at the start; the run is pinned to those SHAs. Nothing in the
repository is written: merge-tree and commit-tree write into a temporary object directory that uses the
repository's object store as an alternate, deleted at exit.

Exit codes: 0 clean (conflicts, if any, all resolved by a proved resolution; with --compare, trees equal);
1 an unresolved conflict, or trees differ; 2 usage error, unknown ref, git older than 2.38, or a git failure;
3 a --resolution whose marker-only proof failed (wins over 1 and 0). Nothing is carried out on exit 2 for an
old git: the version is checked before any object is written.

Requires git >= 2.38 (merge-tree --write-tree) and Python >= 3.10, standard library only.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import: an older interpreter fails in an import further down with a hidden cause.
    sys.stderr.write('stack_trial.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import difflib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile

MIN_GIT = (2, 38)
PINNED_CONFIG = ('merge.conflictStyle=merge', 'merge.renames=true', 'merge.renormalize=false')
IDENTITY = {'GIT_AUTHOR_NAME': 'stack-trial', 'GIT_AUTHOR_EMAIL': 'stack-trial@localhost',
            'GIT_COMMITTER_NAME': 'stack-trial', 'GIT_COMMITTER_EMAIL': 'stack-trial@localhost',
            'GIT_AUTHOR_DATE': '@0 +0000', 'GIT_COMMITTER_DATE': '@0 +0000'}
GIT_VERSION_RE = re.compile(r'^git version (\d+)\.(\d+)', re.M)
GIT_PROBE_TIMEOUT = 2.0
GIT_TIMEOUT = 900
HEX_SHA = re.compile(r'^[0-9a-f]{40}([0-9a-f]{24})?$')
CONFLICT_INFO = re.compile(r'^[0-7]{6} [0-9a-f]+ [0-3]\t(?P<path>.*)$')
SCOPE = ('Per conflicted path: the file must be the automatic merge of the CURRENT pair (markers kept, recomputed '
         'here) with every conflict-marker line of its hunks removed, and nothing else. Only those blobs are taken; '
         'the resolution\'s other paths are not. This does not prove the two sides are right together: the suite '
         'on the stack does that.')
EXIT_CLEAN, EXIT_CONFLICT, EXIT_USAGE, EXIT_REJECTED = 0, 1, 2, 3
_START = re.compile(rb'^<<<<<<<( |$)')
_BASE = re.compile(rb'^\|\|\|\|\|\|\|( |$)')
_SEP = re.compile(rb'^=======$')
_END = re.compile(rb'^>>>>>>>( |$)')


class ToolError(Exception):
    """Usage error, unknown ref, unusable git, or a git failure: exit 2."""


class Unproved(Exception):
    """A path whose hunks cannot be read exactly: no marker-only proof is possible for it."""


def scrubbed_env(extra=None):
    """The caller's environment minus every GIT_* variable, plus the tool's fixed settings and identity."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               GIT_NO_LAZY_FETCH='1')
    env.update(IDENTITY)
    env.update(extra or {})
    return env


def _run_git_probe():
    try:
        done = subprocess.run(['git', '--version'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=GIT_PROBE_TIMEOUT, env=scrubbed_env(), check=False)
    except (OSError, subprocess.SubprocessError):
        return None, ''
    return done.returncode, done.stdout.decode('utf-8', 'replace')


def check_git_version():
    """Return the git version line, or raise ToolError. Runs before anything is read or written."""
    code, text = _run_git_probe()
    match = GIT_VERSION_RE.search(text or '') if code == 0 else None
    if not match:
        raise ToolError('stack_trial.py needs git %d.%d or newer, and no usable git was found. '
                        'Nothing was carried out.' % MIN_GIT)
    if (int(match.group(1)), int(match.group(2))) < MIN_GIT:
        raise ToolError('stack_trial.py needs git %d.%d or newer (merge-tree --write-tree); found %s. '
                        'Nothing was carried out.' % (MIN_GIT[0], MIN_GIT[1], text.strip().splitlines()[0]))
    return text.strip().splitlines()[0]


class Git:
    """Git as argument lists, scrubbed environment, pinned merge config, no replace objects, no optional locks."""

    def __init__(self, repo, extra_env=None):
        self.repo = str(repo)
        self.extra_env = dict(extra_env or {})

    def run(self, args, ok=(0,), data=None):
        pinned = []
        for setting in PINNED_CONFIG:
            pinned += ['-c', setting]
        command = ['git', '--no-replace-objects', '--no-optional-locks', '-C', self.repo, *pinned, *args]
        try:
            done = subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=scrubbed_env(self.extra_env), timeout=GIT_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            raise ToolError('git %s could not run: %s' % (args[0], error)) from None
        if done.returncode not in ok:
            raise ToolError('git %s failed with exit %d: %s'
                            % (args[0], done.returncode, done.stderr.decode('utf-8', 'replace').strip()))
        return done.returncode, done.stdout


def _clear_and_retry(function, path, _info):
    os.chmod(path, stat.S_IWRITE)  # loose objects are read-only; Windows refuses to delete them otherwise
    function(path)


class Scratch:
    """Temporary object directory and index for everything the trial writes; the repository is read-only."""

    def __init__(self, git):
        self.main = git
        self.dir = None
        self.git = None

    def __enter__(self):
        _, out = self.main.run(['rev-parse', '--path-format=absolute', '--git-path', 'objects'])
        store = out.decode('utf-8', 'surrogateescape').strip()
        self.dir = tempfile.mkdtemp(prefix='stack-trial-')
        objects = os.path.join(self.dir, 'objects')
        os.mkdir(objects)
        self.git = Git(self.main.repo, {
            'GIT_OBJECT_DIRECTORY': objects,
            'GIT_ALTERNATE_OBJECT_DIRECTORIES': store,
            'GIT_INDEX_FILE': os.path.join(self.dir, 'index'),
        })
        return self

    def __exit__(self, *exc):
        if self.dir:
            shutil.rmtree(self.dir, onerror=_clear_and_retry)
        return False


def resolve_commit(git, ref):
    if not ref or ref.startswith('-'):
        raise ToolError('not a usable ref: %r' % ref)
    code, out = git.run(['rev-parse', '--verify', '--quiet', ref + '^{commit}'], ok=(0, 1))
    sha = out.decode('utf-8', 'replace').strip()
    if code != 0 or not HEX_SHA.match(sha):
        raise ToolError('unknown ref: %s' % ref)
    return sha


def resolve_tree(git, commit):
    _, out = git.run(['rev-parse', commit + '^{tree}'])
    return out.decode().strip()


class Merge:
    def __init__(self, clean, tree, paths):
        self.clean = clean
        self.tree = tree
        self.paths = paths


def parse_merge_tree(code, out):
    """git merge-tree --write-tree --name-only: line 1 the tree; on a conflict, the conflicted paths up to a blank line."""
    lines = out.decode('utf-8', 'surrogateescape').split('\n')
    tree = lines[0].strip()
    if not HEX_SHA.match(tree):
        raise ToolError('merge-tree printed no tree id')
    if code == 0:
        return Merge(True, tree, [])
    paths = []
    for line in lines[1:]:
        if line in ('', '\r'):
            break
        match = CONFLICT_INFO.match(line)
        paths.append(match.group('path') if match else line)
    if not paths:
        raise ToolError('merge-tree reported a conflict but listed no path')
    return Merge(False, tree, sorted(set(paths)))


def merge_tree(git, a, b):
    code, out = git.run(['merge-tree', '--write-tree', '--name-only', a, b], ok=(0, 1))
    return parse_merge_tree(code, out)


def list_tree(git, tree):
    _, out = git.run(['ls-tree', '-r', '-z', tree])
    entries = {}
    for record in out.split(b'\0'):
        if record:
            meta, _, path = record.partition(b'\t')
            mode, kind, oid = meta.decode().split(' ')
            entries[path.decode('utf-8', 'surrogateescape')] = (mode, kind, oid)
    return entries


def commit_tree(git, tree, parent, item, label):
    _, out = git.run(['commit-tree', tree, '-p', parent, '-p', item, '-m', 'stack-trial ' + label])
    return out.decode().strip()


def _is_marker(core):
    return any(pattern.match(core) for pattern in (_START, _BASE, _SEP, _END))


def _hunk_marks(data):
    """Return (hunk count, indices of git's own marker lines); raise Unproved unless every hunk reads exactly."""
    hunks, marks, state = 0, [], None
    for index, line in enumerate(data.splitlines(keepends=True)):
        core = line.rstrip(b'\r\n')
        if state is None:
            if _START.match(core):
                hunks += 1
                marks.append(index)
                state = 'ours'
            continue
        if _END.match(core):
            if state != 'theirs':
                raise Unproved('a hunk end comes before its separator')
            marks.append(index)
            state = None
        elif _START.match(core):
            raise Unproved('a hunk holds another hunk start')
        elif _BASE.match(core):
            if state != 'ours':
                raise Unproved('ambiguous hunk: a second base marker')
            marks.append(index)
            state = 'base'
        elif _SEP.match(core):
            if state == 'theirs':
                raise Unproved('ambiguous hunk: a side holds a separator line')
            marks.append(index)
            state = 'theirs'
    if state is not None:
        raise Unproved('a hunk is not terminated')
    if hunks == 0:
        raise Unproved('the automatic merge has no conflict hunk')
    return hunks, marks


def _without_marks(data, marks):
    drop = set(marks)
    kept = [line for index, line in enumerate(data.splitlines(keepends=True)) if index not in drop]
    for line in kept:
        if _is_marker(line.rstrip(b'\r\n')):
            raise Unproved('a conflict-marker-like line lies outside every hunk')
    return b''.join(kept)


class PathProof:
    def __init__(self, ok, reason='', hunks=0, marker_lines=0, extra=None):
        self.ok = ok
        self.reason = reason
        self.hunks = hunks
        self.marker_lines = marker_lines
        self.extra = extra or []


def prove_path(path, a_data, r_data, a_mode, r_mode):
    """Marker-only proof for one conflicted path. a_data: the automatic merge's file, markers kept."""
    try:
        hunks, marks = _hunk_marks(a_data)
        expected = _without_marks(a_data, marks)
    except Unproved as error:
        return PathProof(False, 'no marker-only proof possible for %s: %s' % (path, error))
    if a_mode != r_mode:
        return PathProof(False, 'mode of %s differs from the automatic merge' % path)
    if any(_is_marker(line.rstrip(b'\r\n')) for line in r_data.splitlines(keepends=True)):
        return PathProof(False, 'the resolution of %s still contains conflict markers' % path,
                         extra=['resolution of %s still holds a conflict-marker line' % path])
    if r_data != expected:
        diff = difflib.unified_diff(expected.decode('utf-8', 'surrogateescape').splitlines(keepends=True),
                                    r_data.decode('utf-8', 'surrogateescape').splitlines(keepends=True),
                                    fromfile='automatic merge, markers removed: ' + path,
                                    tofile='resolution: ' + path)
        return PathProof(False, 'the resolution of %s is not the automatic merge with its markers removed' % path,
                         extra=[line.rstrip('\n') for line in diff])
    return PathProof(True, hunks=hunks, marker_lines=len(marks))


def tree_with_blobs(git, base_tree, replacements):
    """base_tree with the given (mode, blob, path) entries replaced, built in the scratch index only."""
    git.run(['read-tree', base_tree])
    info = ''.join('%s %s\t%s\0' % (mode, oid, path) for mode, oid, path in replacements).encode('utf-8', 'surrogateescape')
    git.run(['update-index', '-z', '--index-info'], data=info)
    _, out = git.run(['write-tree'])
    return out.decode().strip()


def apply_resolution(git, a_tree, a_paths, resolution_commit):
    """Prove each conflicted path; return (ok, trial tree or None, details). Only proved blobs are taken."""
    a_entries = list_tree(git, a_tree)
    r_entries = list_tree(git, resolve_tree(git, resolution_commit))
    replacements, reasons, extra, hunks, marker_lines = [], [], [], 0, 0
    for path in a_paths:
        a = a_entries.get(path)
        r = r_entries.get(path)
        if a is None or a[1] != 'blob':
            proof = PathProof(False, 'no marker-only proof possible for %s: the automatic merge has no file there' % path)
        elif r is None or r[1] != 'blob':
            proof = PathProof(False, 'the resolution has no file %s' % path)
        else:
            _, a_data = git.run(['cat-file', 'blob', a[2]])
            _, r_data = git.run(['cat-file', 'blob', r[2]])
            proof = prove_path(path, a_data, r_data, a[0], r[0])
            if proof.ok:
                replacements.append((r[0], r[2], path))
        hunks += proof.hunks
        marker_lines += proof.marker_lines
        if not proof.ok:
            reasons.append(proof.reason)
            extra.extend(proof.extra)
    details = {'commit': resolution_commit, 'used': True, 'marker_only': not reasons,
               'marker_lines': marker_lines, 'hunks': hunks, 'extra_hunks': extra if reasons else [],
               'reasons': reasons}
    if reasons:
        return False, None, details
    return True, tree_with_blobs(git, a_tree, replacements), details


class Analysis:
    """Pairwise merges (cached) and the own / inherited rule (M3)."""

    def __init__(self, git):
        self.git = git
        self.cache = {}

    def merge(self, a, b):
        if (a, b) not in self.cache:
            self.cache[(a, b)] = merge_tree(self.git, a, b)
        return self.cache[(a, b)]

    def is_ancestor(self, ancestor, descendant):
        code, _ = self.git.run(['merge-base', '--is-ancestor', ancestor, descendant], ok=(0, 1))
        return code == 0

    def touched(self, base, item):
        _, out = self.git.run(['diff-tree', '-r', '-z', '--name-only', '--no-renames', base, item])
        return {name.decode('utf-8', 'surrogateescape') for name in out.split(b'\0') if name}

    def ownership(self, item, collider, candidates):
        """INHERITED when the item contains, by ancestry, an earlier item or the base that already conflicts with
        the same collider; otherwise OWN."""
        for label, sha in candidates:
            if sha in (item, collider):
                continue
            if self.is_ancestor(sha, item) and not self.merge(sha, collider).clean:
                return 'inherited', label
        return 'own', None

    def collisions(self, base, item, cumulative_paths, colliders):
        found, named = [], set()
        for label, sha in colliders:
            if sha == item:
                continue
            pair = self.merge(sha, item)
            if pair.clean:
                continue
            shared = sorted(set(pair.paths) & set(cumulative_paths))
            if not shared:
                continue
            kind_owner = self.ownership(item, sha, [c for c in colliders if c[1] != sha])
            found.append({'item': label, 'sha': sha, 'kind': 'pairwise', 'paths': shared,
                          'ownership': kind_owner[0], 'inherited_from': kind_owner[1]})
            named.add(sha)
        if found:
            return found  # a pairwise collider explains the conflict: clean carriers are not listed
        for label, sha in colliders[1:]:
            if sha == item:
                continue
            shared = sorted(self.touched(base, sha) & set(cumulative_paths))
            if shared:
                found.append({'item': label, 'sha': sha, 'kind': 'cumulative-only', 'paths': shared,
                              'ownership': 'undetermined', 'inherited_from': None})
        return found


def run_trial(git, base, items, resolutions):
    """items: [(ref, sha)] in batch order. resolutions: {item sha: (label, resolution commit sha)}."""
    analysis = Analysis(git)
    current, steps = base, []
    for position, (ref, sha) in enumerate(items, 1):
        step = {'ref': ref, 'commit': sha, 'position': position, 'status': None, 'files': [],
                'collides': [], 'resolution': None, 'trial_commit': None}
        merged = analysis.merge(current, sha)
        given = resolutions.get(sha)
        tree = None
        if merged.clean:
            step['status'], tree = 'clean', merged.tree
            if given:
                step['resolution'] = {'commit': given[1], 'used': False, 'marker_only': None,
                                      'marker_lines': 0, 'hunks': 0, 'extra_hunks': [], 'reasons': []}
        else:
            step['files'] = merged.paths
            colliders = [('base', base)] + items[:position - 1]
            step['collides'] = analysis.collisions(base, sha, merged.paths, colliders)
            if given is None:
                step['status'] = 'conflict'
            else:
                ok, tree, details = apply_resolution(git, merged.tree, merged.paths, given[1])
                step['resolution'] = details
                step['status'] = 'resolved' if ok else 'rejected'
        if tree is not None:
            current = commit_tree(git, tree, current, sha, ref)
            step['trial_commit'] = current
        steps.append(step)
    return steps, resolve_tree(git, current)


def exit_code(rejected, unresolved, compare_equal):
    """3 beats 1 beats 0. compare_equal is None when --compare was not given."""
    if rejected:
        return EXIT_REJECTED
    if unresolved or compare_equal is False:
        return EXIT_CONFLICT
    return EXIT_CLEAN


def carry_out(args):
    git = Git(args.repo)
    base = resolve_commit(git, args.base)
    items, seen = [], set()
    for ref in args.items:
        sha = resolve_commit(git, ref)
        if sha in seen:
            raise ToolError('item %s appears twice in the order' % ref)
        seen.add(sha)
        items.append((ref, sha))
    resolutions = {}
    for spec in args.resolution or []:
        item, sep, commit = spec.partition('=')
        if not sep or not item or not commit:
            raise ToolError('--resolution takes ITEM=COMMIT, got %r' % spec)
        item_sha = resolve_commit(git, item)
        if item_sha not in seen:
            raise ToolError('--resolution names %s, which is not in the order' % item)
        if item_sha in resolutions:
            raise ToolError('two --resolution values for %s' % item)
        resolutions[item_sha] = (commit, resolve_commit(git, commit))
    head = resolve_commit(git, args.compare) if args.compare else None
    with Scratch(git) as scratch:
        steps, trial_tree = run_trial(scratch.git, base, items, resolutions)
        compare = None
        if head is not None:
            head_tree = resolve_tree(scratch.git, head)
            equal = head_tree == trial_tree
            first = None
            if not equal:
                _, out = scratch.git.run(['diff-tree', '-r', '-z', '--name-only', '--no-renames',
                                          trial_tree, head_tree])
                names = [n.decode('utf-8', 'surrogateescape') for n in out.split(b'\0') if n]
                first = names[0] if names else None
            compare = {'head': head, 'head_tree': head_tree, 'equal': equal, 'first_difference': first}
    rejected = any(step['status'] == 'rejected' for step in steps)
    unresolved = sum(1 for step in steps if step['status'] in ('conflict', 'rejected'))
    code = exit_code(rejected, unresolved > 0, None if compare is None else compare['equal'])
    return {'schema': 1, 'base': base, 'base_ref': args.base, 'items': steps, 'trial_tree': trial_tree,
            'result': 'clean' if unresolved == 0 else 'conflict', 'unresolved': unresolved,
            'compare': compare, 'resolution_scope': SCOPE, 'config': list(PINNED_CONFIG), 'exit': code}


def render(report):
    lines = ['base %s (%s)' % (report['base'], report['base_ref'])]
    total = len(report['items'])
    for step in report['items']:
        head = '%d/%d %s %s' % (step['position'], total, step['commit'], step['ref'])
        if step['status'] == 'clean':
            lines.append(head + '  clean')
        else:
            label = {'conflict': 'CONFLICT', 'resolved': 'RESOLVED', 'rejected': 'REJECTED'}[step['status']]
            lines.append(head + '  %s files: %s' % (label, ', '.join(step['files'])))
            for collide in step['collides']:
                tag = collide['ownership'] if collide['kind'] == 'pairwise' else 'cumulative-only'
                if collide['inherited_from']:
                    tag += ' from %s' % collide['inherited_from']
                lines.append('      collides: %s (%s) [%s] %s' % (collide['item'], collide['kind'], tag,
                                                              ', '.join(collide['paths'])))
        res = step['resolution']
        if res and res['used']:
            if res['marker_only']:
                lines.append('      resolution %s marker-only: yes (proof: %d marker lines in %d hunk(s))'
                             % (res['commit'], res['marker_lines'], res['hunks']))
            else:
                lines.append('      resolution %s marker-only: NO' % res['commit'])
                lines.extend('      ' + reason for reason in res['reasons'])
                lines.extend('      ' + line for line in res['extra_hunks'])
        elif res:
            lines.append('      resolution %s not used (this step is clean)' % res['commit'])
    lines.append('trial tree %s' % report['trial_tree'])
    if report['result'] == 'clean':
        lines.append('result: CLEAN')
    else:
        lines.append('result: CONFLICT (%d unresolved)' % report['unresolved'])
    lines.append('proof scope: ' + report['resolution_scope'])
    if report['compare']:
        cmp_ = report['compare']
        if cmp_['equal']:
            lines.append('compare %s: equal' % cmp_['head'])
        else:
            lines.append('compare %s: DIFFERENT, first difference %s' % (cmp_['head'], cmp_['first_difference']))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0], epilog='Exit codes: see the module docstring.')
    parser.add_argument('--base', required=True, help='the base ref (pinned to its full SHA at run time)')
    parser.add_argument('--repo', default='.', help='the repository (default: the current directory)')
    parser.add_argument('--resolution', action='append', metavar='ITEM=COMMIT',
                        help='a known resolution for ITEM, taken only after its marker-only proof passes')
    parser.add_argument('--compare', metavar='REF', help='check that REF has the trial tree')
    parser.add_argument('--json', action='store_true', help='print JSON (schema 1)')
    parser.add_argument('items', nargs='+', metavar='ITEM', help='item refs in batch order')
    args = parser.parse_args(argv)
    try:
        check_git_version()
        report = carry_out(args)
    except ToolError as error:
        sys.stderr.write('stack_trial.py: %s\n' % error)
        return EXIT_USAGE
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + '\n')
    else:
        sys.stdout.write(render(report) + '\n')
    return report['exit']


if __name__ == '__main__':
    sys.exit(main())
