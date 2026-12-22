#!/usr/bin/env python3
"""Time one page of the program view, glance or full (kittrial-5bb.650.5, PLAN-6505 section 7.6).

Usage: python3 tools/program_glance_timing.py RUNTIME_ROOT PROGRAM [--view glance|full] [--warm N] [--cold N]
           [--readable AREA ...]

Each read runs in a fresh interpreter, as the web service pays it, and calls
``endpoint.execute(action='program')``. It prints, per read: the time to import, the time to execute, the export
reads (``read_cache.cached_export_rows``), the HEAD queries (``read_cache.project_generation``), the native
``export --all`` runs, the bytes of the cached exports those reads parsed, and the interpreter's peak memory.
Then p50 and p95 of the warm reads and of the cold reads.

* Warm: the read caches stay as they are. The first warm read fills any cache that is missing.
* Cold: before each cold read the ``.read-cache/`` of the program and of every project under ``projects/`` is
  removed, so every project pays a full export.
* Without ``--readable`` the read is the host's: an operator's unbound key, every area read whole. With
  ``--readable`` it is the web service's launch: those areas are the readable set, each read with scope ``all``.

Nothing here writes to a tracker: the only files touched are the projects' ``.read-cache/`` files. Run it on a
scratch deployment or a restored copy, never on a live installation.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('program_glance_timing.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import json
import shutil
import subprocess
import time
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]

CODE = r'''
import json, resource, sys, time
from pathlib import Path
t0 = time.perf_counter()
sys.path.insert(0, %(kit)r)
import endpoint
import read_cache
t1 = time.perf_counter()
root, program, args, service = Path(%(root)r), %(program)r, %(args)r, %(service)r
counts = {'export_reads': 0, 'head_queries': 0, 'native_exports': 0}
parsed = {}
inner_rows, inner_head, inner_full = (read_cache.cached_export_rows, read_cache.project_generation,
                                      read_cache._full_refresh)
def rows(root_, path, run, name=None):
    counts['export_reads'] += 1
    found = inner_rows(root_, path, run, name)
    cache = Path(path) / read_cache.CACHE_DIR / read_cache.FILE_NAME
    try:
        parsed[str(name)] = cache.stat().st_size
    except OSError:
        parsed[str(name)] = None
    return found
def head(*a, **k):
    counts['head_queries'] += 1
    return inner_head(*a, **k)
def full(*a, **k):
    counts['native_exports'] += 1
    return inner_full(*a, **k)
read_cache.cached_export_rows, read_cache.project_generation, read_cache._full_refresh = rows, head, full
kw = {}
actor = 'op'
if service:
    kw['authority_config'] = endpoint.AuthorityConfig(str(root / 'program-glance-timing-unread-authority.json'))
    actor = 'http/read'
answer = endpoint.execute(root, {'project': program, 'actor': actor, 'action': 'program', 'args': args}, **kw)
t2 = time.perf_counter()
ok = answer.get('returncode') == 0
page = json.loads(answer['stdout']) if ok else {}
print(json.dumps({'imports': round(t1 - t0, 3), 'execute': round(t2 - t1, 3), 'total': round(t2 - t0, 3),
                  'rc': answer.get('returncode'), 'error': None if ok else (answer.get('stderr') or '')[-300:],
                  'areas': len((page.get('areas') or {}).get('items') or []),
                  'areas_visible': sum(1 for r in (page.get('areas') or {}).get('items') or [] if r.get('visible')),
                  **counts, 'bytes_parsed': sum(v or 0 for v in parsed.values()), 'parsed': parsed,
                  'peak_rss_kb': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))
'''


def percentile(values, pct):
    """Nearest rank, as waits.nearest_rank_percentile."""
    if not values:
        return None
    ordered = sorted(values)
    rank = -(-(pct * len(ordered)) // 100)
    return ordered[max(0, min(len(ordered) - 1, int(rank) - 1))]


def remove_caches(root, program):
    """The read caches of the program and of every project under projects/ (a cold read)."""
    removed = 0
    for project in sorted((root / 'projects').iterdir()):
        cache = project / '.read-cache'
        if project.is_dir() and cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(str(cache))
            removed += 1
    return removed


def one_read(code):
    started = time.perf_counter()
    done = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, cwd=str(KIT))
    wall = time.perf_counter() - started
    line = [text for text in done.stdout.splitlines() if text.startswith('{')]
    if not line:
        raise SystemExit('read failed: %s' % (done.stderr[-300:] or done.stdout[-300:]))
    found = json.loads(line[-1])
    if found['rc'] != 0:
        raise SystemExit('the program read was refused: %s' % found['error'])
    found['wall'] = round(wall, 3)
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('runtime_root', help='the runtime root holding projects/')
    parser.add_argument('program', help='the program project to read')
    parser.add_argument('--view', choices=('glance', 'full'), default='glance')
    parser.add_argument('--warm', type=int, default=10, help='warm reads (default 10)')
    parser.add_argument('--cold', type=int, default=3, help='cold reads (default 3)')
    parser.add_argument('--readable', action='append', default=None,
                        help="read as the web service with this area readable (repeat for more)")
    args = parser.parse_args()
    root = Path(args.runtime_root).resolve()
    if not (root / 'projects' / args.program / '.beads' / 'metadata.json').is_file():
        raise SystemExit('not an initialized project under that runtime root')
    read_args = ['--view', args.view] if args.view != 'full' else []
    service = args.readable is not None
    if service:
        read_args += [arg for area in args.readable for arg in ('--readable', area)]
        read_args += [arg for area in args.readable for arg in ('--lanes-as', '%s|all|0|op' % area)]
    code = CODE % {'kit': str(KIT), 'root': str(root), 'program': args.program, 'args': read_args,
                   'service': service}
    results = {'cold': [], 'warm': []}
    for attempt in range(args.cold):
        remove_caches(root, args.program)
        found = one_read(code)
        results['cold'].append(found)
        print('cold %d: %s' % (attempt + 1, json.dumps(found, sort_keys=True)))
    for attempt in range(args.warm):
        found = one_read(code)
        results['warm'].append(found)
        print('warm %d: %s' % (attempt + 1, json.dumps(found, sort_keys=True)))
    for kind in ('warm', 'cold'):
        walls = [r['wall'] for r in results[kind]]
        if walls:
            print('%s: n=%d p50 %.3f s p95 %.3f s (wall, fresh interpreter); execute p50 %.3f s; export reads %s; '
                  'HEAD queries %s; native exports %s; bytes parsed %s; peak rss %s KB'
                  % (kind, len(walls), percentile(walls, 50), percentile(walls, 95),
                     percentile([r['execute'] for r in results[kind]], 50),
                     sorted({r['export_reads'] for r in results[kind]}),
                     sorted({r['head_queries'] for r in results[kind]}),
                     sorted({r['native_exports'] for r in results[kind]}),
                     max(r['bytes_parsed'] for r in results[kind]),
                     max(r['peak_rss_kb'] for r in results[kind])))


if __name__ == '__main__':
    main()
