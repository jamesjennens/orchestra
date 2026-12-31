"""Create an isolated, synthetic Orchestra installation. All text and data are invented.

Supply a NEW directory and --factor 1 or 2. Requires the pinned bd and dolt side by
side, named by ORCHESTRA_BD_BIN. No install, service manager or external connection.
The seed fixes the workload. The kit generates its own account IDs and secrets.

A project for measuring speed needs all three, tasks, a long past and a few hundred
record entries; a small young one shows nothing. --commits and --record-entries give
each project its past (empty commits, made in one client) and bd's own record entries.
"""
import argparse
import csv
import http.client
import io
import json
import os
import random
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

KIT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(KIT))
import admin
import briefing
import http_auth
import http_service
import office_dolt
import project_creation
import review_workflow

SEED = 31209
EPOCH = datetime(2026, 12, 29, 12)
SHAPES = ((11400, 410), (3000, 350), (2750, 150), (2100, 128), (1550, 97),
          (1160, 86), (830, 72), (510, 51), (320, 39), (100, 20))
PROJECTS = tuple('orch%02d' % i for i in range(len(SHAPES)))
HOST = '127.0.0.1'
COLUMNS = {
    'issues': 'id title description design acceptance_criteria notes status priority issue_type assignee created_at created_by updated_at closed_at',
    'dependencies': 'id issue_id depends_on_issue_id type created_at created_by',
    'labels': 'issue_id label',
    'comments': 'id issue_id author text created_at',
    'events': 'id issue_id event_type actor old_value new_value created_at',
}
#: The fields a record entry names in turn; a status entry names none of the three a task page compares.
ENTRY_FIELDS = ('description', 'title', 'acceptance_criteria', 'status')


def record_entries(pid, count, rng):
    """``count`` of bd's record entries over the project's first tasks, ids of UUID version 7 from their times."""
    for n in range(count):
        when = EPOCH - timedelta(days=6) + timedelta(minutes=n)
        ms = int((when.replace(tzinfo=timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1000)
        eid = '%08x-%04x-7%03x-%04x-%012x' % (ms >> 16, ms & 0xffff, rng.getrandbits(12),
                                             0x8000 | rng.getrandbits(14), rng.getrandbits(48))
        field = ENTRY_FIELDS[n % len(ENTRY_FIELDS)]
        value = 'in_progress' if field == 'status' else 'Revision %d of the sample %s.' % (n, field)
        yield (eid, task_id(pid, n % 50), 'updated', 'sample-builder', '', json.dumps({field: value}), stamp(when))


def empty_commits(pid, count):
    """One client's statements for ``count`` empty commits: a long past without more rows."""
    return 'USE `%s`;\n' % pid + "CALL DOLT_COMMIT('--allow-empty', '-m', 'Sample past');\n" * count


def stamp(t):
    return t.strftime('%Y-%m-%d %H:%M:%S')


def task_id(pid, n):
    return '%s-t%05d' % (pid, n)


def checks(root, home):
    for directory, minimum in ((root, 50), (home, 20)):
        if shutil.disk_usage(directory).free < minimum * 1024**3:
            raise RuntimeError('Insufficient free space on %s' % directory)


def prepare(root):
    bin_path = Path(os.environ['ORCHESTRA_BD_BIN']).resolve(strict=True)
    home = Path(os.environ['HOME']).resolve(strict=True)
    checks(root.parent, home)
    root.mkdir(mode=0o700)
    for name in ('bin', 'config', 'dolt-home', 'data', 'projects', 'backups'):
        (root / name).mkdir()
    (root / 'home').mkdir(mode=0o700)
    for name in ('bd', 'dolt'):
        (root / 'bin' / name).symlink_to(bin_path.with_name(name).resolve(strict=True))
    with socket.socket() as s:
        s.bind((HOST, 0))
        port = s.getsockname()[1]
    cfg = dict(port=str(port), password=secrets.token_hex(24), unit='none', schema=1)
    (root / 'deployment.private.json').write_text(json.dumps(cfg), encoding='utf-8')
    server = dict(log_level='warning', behavior=dict(autocommit=True, auto_gc_behavior=dict(enable=False)),
                  listener=dict(host=HOST, port=port, socket=str(root / 'mysql.sock')),
                  data_dir=str(root / 'data'), cfg_dir=str(root / 'data/.doltcfg'), metrics=dict(port=-1))
    (root / 'server.json').write_text(json.dumps(server), encoding='utf-8')
    env = office_dolt.db_server_env(admin.environment(root))
    for key, value in [('user.name', 'Sample Builder'), ('user.email', 'sample@example.invalid'),
                       ('metrics.disabled', 'true')]:
        subprocess.run([root / 'bin/dolt', 'config', '--global', '--add', key, value],
                       env=env, cwd=root, check=True)


@contextmanager
def database(root, *, first=False):
    cfg = admin.config(root)
    with (root / 'server.log').open('ab') as log:
        server = subprocess.Popen(office_dolt.dolt_command(root), cwd=root, stdout=log, stderr=log,
                                  env=office_dolt.db_server_env(admin.environment(root)))
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError('Scratch database stopped, see server.log')
                try:
                    admin.sql(root, 'SELECT 1;', password='' if first else None, timeout=3)
                    break
                except subprocess.SubprocessError:
                    time.sleep(.1)
            else:
                raise RuntimeError('Scratch database did not start')
            if first:
                users = admin.sql(root, 'SELECT User,Host FROM mysql.user;', password='')
                changes = ["ALTER USER 'root'@'%s' IDENTIFIED BY '%s';" %
                           (row['Host'].replace("'", "''"), cfg['password'])
                           for row in csv.DictReader(io.StringIO(users)) if row['User'] == 'root']
                if not changes or server.poll() is not None:
                    raise RuntimeError('Unable to initialize scratch database')
                admin.sql(root, '\n'.join(changes), password='')
            yield
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


@contextmanager
def website(root, endpoint=KIT / 'endpoint.py'):
    service = http_auth.Service(http_auth.Store(root / 'state.json'))
    backend = http_service.EndpointBackend(sys.executable, str(endpoint), str(root), service=service)
    web = http_service.create_server(service, backend, host=HOST, port=0)
    thread = threading.Thread(target=web.serve_forever, daemon=True)
    thread.start()
    try:
        yield web.server_address[1], backend
    finally:
        web.shutdown()
        web.server_close()
        thread.join()
        service.stop_activity()


def api(port, method, path, body, token=None):
    conn = http.client.HTTPConnection(HOST, port, timeout=180)
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    try:
        conn.request(method, path, json.dumps(body), headers)
        reply = conn.getresponse()
        data = json.loads(reply.read())
        if reply.status not in (200, 201):
            raise RuntimeError((path, reply.status, data.get('error')))
        return data
    finally:
        conn.close()


def login(root, port, name='marin'):
    password = json.loads((root / 'people.json').read_text())[name]
    return api(port, 'POST', '/v1/sessions', dict(username=name, password=password))['session']['token']


def register(root):
    passwords = {user: secrets.token_hex(18) for user in ('marin', 'robin')}
    (root / 'people.json').write_text(json.dumps(passwords))
    http_auth.Service.bootstrap_superuser(http_auth.Store(root / 'state.json'), 'marin', passwords['marin'])
    with website(root) as (port, _):
        token = login(root, port)
        uid = api(port, 'POST', '/v1/accounts', dict(username='robin'), token)['id']
        api(port, 'POST', '/v1/accounts/%s/password' % uid, dict(new_password=passwords['robin']), token)
        for pid in PROJECTS:
            api(port, 'POST', '/v1/projects', dict(project_id=pid, name=pid), token)
            if pid in PROJECTS[:2]:
                api(port, 'PUT', '/v1/projects/%s/members/%s' % (pid, uid), dict(role='contributor'), token)
        return [api(port, 'POST', '/v1/agents', dict(name='Loom %02d' % i, projects=PROJECTS,
                                                     claim_limit=50), token)['agent']['id']
                for i in range(40)]


def quote(value):
    if value is None:
        return 'NULL'
    if isinstance(value, int):
        return str(value)
    return "'" + value.replace('\\', '\\\\').replace("'", "''").replace('\n', '\\n') + "'"


def insert(root, pid, table, rows):
    """Bound each statement and each invocation. Only generated values enter this SQL."""
    names = COLUMNS[table].split()
    prefix = 'INSERT INTO `%s` (`%s`) VALUES ' % (table, '`,`'.join(names))
    batch, statements, size = [], [], 0
    for row in rows:
        if len(row) != len(names):
            raise ValueError(table)
        values = '(' + ','.join(map(quote, row)) + ')'
        size += len(values)
        batch.append(values)
        if size >= 512000 or len(batch) == 500:
            statements.append(prefix + ','.join(batch) + ';')
            batch, size = [], 0
        if len(statements) == 16:
            admin.sql(root, 'USE `%s`;\n' % pid + '\n'.join(statements), timeout=300)
            statements.clear()
    if batch:
        statements.append(prefix + ','.join(batch) + ';')
    if statements:
        admin.sql(root, 'USE `%s`;\n' % pid + '\n'.join(statements), timeout=300)


def checkpoint(pid, tid, previous, n):
    # Legacy records with timestamp coverage. A cursor is opaque evidence, never
    # passed off as a verified digest chain.
    cursor = briefing.token(dict(v=1, kind='activity', project=pid, task=tid, sha256='%064x' % n))
    payload = dict(schema_version=1, task=tid, previous=previous, activity_cursor=cursor,
                   source_commit='', branch='', intent='Align the sample blocks.',
                   acceptance='All seams are level.', summary='Measured block %d.' % n,
                   next_action='Check the next join.', open_items=[], resolved=[])
    briefing.validate_checkpoint(payload, tid)
    return briefing.PREFIX + json.dumps(payload, separators=(',', ':'))


def reviews(tid):
    first = tid + '-offer'
    common = dict(schema_version=1, task=tid)
    offer = dict(common, operation='contribute', operation_id=first, previous=None,
                 repository='sample', commit='a'*40, base_commit='b'*40, supersedes=None,
                 delivery=dict(kind='remote', remote='sample', branch='sample-seam'),
                 summary='Aligned the corner.')
    approve = dict(common, operation='approve', operation_id=tid+'-ok', previous=first,
                   contribution=first, summary='The join is flush.')
    for item in (offer, approve):
        review_workflow.validate(item, tid)
        yield item['operation_id'], review_workflow.PREFIX + json.dumps(item)


def fill(root, index, factor, agents, commits=0, entries=0):
    pid = PROJECTS[index]
    scale = factor if index == 0 else 1
    total, opened = (v * scale for v in SHAPES[index])
    rng = random.Random(SEED + index)
    tasks, events, deps, labels, special = [], [], [], [], []
    for i in range(total):
        tid = task_id(pid, i)
        author = agents[i % len(agents)]
        closed = i >= opened
        end = EPOCH - timedelta(hours=(i - opened + 1) if closed else 0)
        start = end - timedelta(days=8)
        created = stamp(start)
        tasks.append((tid, 'Check panel %d' % i, 'Compare the two marked edges.', '', '', '',
                      'closed' if closed else 'open', rng.randrange(1, 5), 'task',
                      author if i % 3 else None, created, author, stamp(end), stamp(end) if closed else None))
        if i % 4:
            labels.append((tid, 'section-%d' % (i % 9)))
        if i % 5 in (1, 2):
            deps.append((tid+'-p', tid, task_id(pid, i-i%5), 'parent-child', created, author))
        if i % 10 == 9:
            deps.append((tid+'-b', tid, task_id(pid, i-1), 'blocks', created, author))
        if i % 4 == 0:
            eid = tid + '.1'
            when = stamp(start + timedelta(hours=1))
            events.append((eid, 'Panel marked', 'Sample panel was marked.', '', '', '', 'closed', 2, 'event',
                           None, when, author, when, when))
            deps.append((eid+'-p', eid, tid, 'parent-child', when, author))
        if i % 10 == 7:
            for j, (cid, body) in enumerate(reviews(tid)):
                who = author if not j else 'inspector'
                special.append((cid, tid, who, body, stamp(start + timedelta(minutes=j+2))))
    if index == 0:
        prev = None
        for n in range(1000 * scale):
            tid = task_id(pid, 1)
            cid = 'check%05d' % n
            special.append((cid, tid, agents[1], checkpoint(pid, tid, prev, n),
                            stamp(EPOCH - timedelta(days=7) + timedelta(minutes=n))))
            prev = cid
    for table, rows in [('issues', tasks), ('issues', events), ('labels', labels),
                        ('dependencies', deps), ('comments', special)]:
        insert(root, pid, table, rows)

    def notes(start, stop, count, budget, number=None):
        # Decimal MB. Keep ordinary notes small enough to exercise pagination.
        number = number or (stop-start)*count
        length, extra = divmod(budget, number)
        passes, remainder = divmod(number, stop-start)
        ordinal = 0
        for k, i in enumerate(range(start, stop)):
            task = tasks[i]
            for j in range(passes + (k < remainder)):
                size = length + (ordinal < extra)
                ordinal += 1
                prefix = 'Panel %05d, pass %05d. ' % (i, j)
                sentence = rng.choice(('The blue strip is level. ', 'Check both ends again. ',
                                       'The outer edge is flush. ', 'The sample is square. '))
                body = (prefix + sentence * (size//len(sentence)+1))[:size]
                created = datetime.fromisoformat(task[10]) + timedelta(seconds=60+j*30)
                yield ('n%05d-%05d' % (i, j), task[0], agents[(i+j) % 40], body, stamp(created))

    if index == 0:
        extra = [0, 0]
        for _, tid, _, body, _ in special:
            extra[int(tid.rsplit('-t', 1)[1]) >= opened] += len(body.encode())
        insert(root, pid, 'comments', notes(0, 1, 3000*scale, 51000000*scale))
        insert(root, pid, 'comments', notes(2, opened, 32, 14000000*scale-extra[0], 408*32*scale))
        insert(root, pid, 'comments', notes(opened, total, 4, 65000000*scale-extra[1]))
    else:
        insert(root, pid, 'comments', notes(0, total, 3, total*1200))
    insert(root, pid, 'events', record_entries(pid, entries, rng))
    admin.sql(root, "USE `%s`; CALL DOLT_COMMIT('-Am', 'Populate synthetic sample');" % pid, timeout=300)
    if commits:
        admin.sql(root, empty_commits(pid, commits), timeout=3600)
    return dict(project=pid, tasks=total, open=opened, events=len(events), labels=len(labels),
                edges=len(deps), structured=len(special), commits=commits, record_entries=entries)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('root', type=Path)
    parser.add_argument('--factor', type=int, choices=(1, 2), required=True)
    parser.add_argument('--task-records', action='store_true',
                        help='Add synthetic catalog revisions, integrations and lifecycle corrections')
    parser.add_argument('--commits', type=int, default=0, metavar='N',
                        help='Empty commits in the past of each project (a long past: some thousands)')
    parser.add_argument('--record-entries', type=int, default=0, metavar='N',
                        help="bd's own record entries per project (a few hundred)")
    return parser


def main():
    args = arguments().parse_args()
    if args.commits < 0 or args.record_entries < 0:
        raise SystemExit('--commits and --record-entries are counts')
    os.umask(0o077)
    os.environ.update(BD_DISABLE_METRICS='1', DOLT_DISABLE_EVENT_FLUSH='1')
    root = args.root.absolute()
    prepare(root)
    with database(root, first=True):
        for pid in PROJECTS:
            print('Creating', pid, flush=True)
            project_creation.host_create(root, pid, admin.initialize_project, admin.require_creatable_project)
        agents = register(root)
        manifest = []
        for i in range(len(PROJECTS)):
            checks(root, root / 'home')
            result = fill(root, i, args.factor, agents, args.commits, args.record_entries)
            print(json.dumps(result), flush=True)
            manifest.append(result)
        shape = dict(seed=SEED, factor=args.factor, projects=manifest)
        if args.task_records:
            from tools.slow_pages import task_records
            shape['evidence'] = task_records.fill(root, args.factor, sys.modules[__name__])
        (root / 'shape.json').write_text(json.dumps(shape))


if __name__ == '__main__':
    main()
