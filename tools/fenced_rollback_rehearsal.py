#!/usr/bin/env python3
"""Rehearse a rollback below the fenced credentials (kittrial-5bb.607), in a scratch folder only.

    python3 tools/fenced_rollback_rehearsal.py --scratch /path/to/new/empty/folder [--older COMMIT]

It never touches a running office or this checkout (kittrial-5bb.607 r2, item 5):

- ``--scratch`` must be an absolute path, not a symlink and with no symlink among its parents, outside this
  kit's checkout, and new or empty. ``--older`` must be a full 40-hex commit that git calls a commit.
- Both kits run from copies under ``--scratch``: the older one from ``git archive <older>``, this one from
  ``git archive HEAD`` (so what is committed is rehearsed, not the working tree). The archives are extracted with
  tarfile's ``data`` filter, or, on a Python without it, member by member: regular files and folders only, a
  relative path with no ``..``, inside the destination.
- Each step is its own ``python -I -B`` process (PYTHONDONTWRITEBYTECODE=1 too), with HOME, TMPDIR and its working
  folder in the scratch folder, so no ``__pycache__`` is written anywhere and nothing is imported from the checkout.
- No secret is on a command line: each step reads its job from a JSON file, mode 0600 in the scratch folder, and
  deletes it before it does anything else.
- The web services it starts listen on 127.0.0.1 on a free port for the length of one request.

It needs git and this kit's repository. It deletes nothing of its own output; remove the scratch folder yourself.

The steps, each run as its own Python process:

1. **issue** (this kit): a new state, one project, a rooms-only agent and an ordinary agent. The rooms
   credential gets 403 on the project's tasks, and the ordinary one 200.
2. **older** (the older kit, b1f2356c by default, on the same state file): the rooms token is 401 to the
   older kit's own credential lookup and to a GET of the tasks through its own web server. The older kit
   then writes the file (a sign-in) and keeps the two fenced keys it does not know.
3. **forward** (this kit again): the rooms credential is there but suspended, because another kit wrote
   the file. ``admin.py fenced-credentials confirm`` lifts the suspension, and the token then gets 403
   on the tasks again: rooms only.

Exit 0 when every step answered as above, 1 otherwise, with each answer printed as JSON lines.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('fenced_rollback_rehearsal.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import json
import os
import re
import secrets
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

KIT = Path(__file__).resolve().parents[1]
OLDER = 'b1f2356cdc53a0283b083577ed3113b56e64d568'

SERVE = r'''
import http.client, threading
def ask(service, method, path, token=None, body=None):
    import http_service
    backend = http_service.InProcessBackend(service)
    httpd = http_service.create_server(service, backend, host='127.0.0.1', port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        client = http.client.HTTPConnection('127.0.0.1', httpd.server_address[1], timeout=30)
        headers = {'Content-Type': 'application/json'} if body is not None else {}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        client.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        answer = client.getresponse()
        data = answer.read()
        client.close()
        return answer.status, (json.loads(data) if data else None)
    finally:
        httpd.shutdown()
        httpd.server_close()
'''

JOB = r'''
import json, os, sys
_job_path = sys.argv[2]
with open(_job_path, encoding='utf-8') as _handle:
    job = json.load(_handle)
os.unlink(_job_path)
sys.path.insert(0, sys.argv[1])
'''

ISSUE = JOB + r'''
from http_auth import Service, Store
''' + SERVE + r'''
state, password = job['state'], job['password']
Service.bootstrap_superuser(Store(state), 'rehearsal-admin', password)
service = Service(Store(state), public_url='https://rehearsal.invalid')
_, session = ask(service, 'POST', '/v1/sessions', body={'username': 'rehearsal-admin', 'password': password})
admin = session['session']['token']
_, project = ask(service, 'POST', '/v1/projects', admin, {'name': 'rehearsal'})
pid = project['id']
made = {}
for name, scopes in (('Scribe', ['rooms']), ('Plain', None)):
    body = {'name': name, 'working_directory': '/scratch/' + name, 'projects': [pid]}
    if scopes:
        body['scopes'] = scopes
    status, answer = ask(service, 'POST', '/v1/agents', admin, body)
    made[name] = answer['credential']['secret']
service.store.save()
print(json.dumps({'step': 'issue', 'project': pid, 'rooms': made['Scribe'], 'plain': made['Plain'],
                  'rooms_tasks': ask(service, 'GET', '/v1/projects/%s/tasks' % pid, made['Scribe'])[0],
                  'plain_tasks': ask(service, 'GET', '/v1/projects/%s/tasks' % pid, made['Plain'])[0]}))
'''

OLDER_STEP = JOB + r'''
from http_auth import Service, Store, HttpError
''' + SERVE + r'''
state, password, project, token = job['state'], job['password'], job['project'], job['token']
service = Service(Store(state), public_url='https://rehearsal.invalid')
try:
    service.authenticate(token)
    looked = 200
except HttpError as error:
    looked = error.status
tasks = ask(service, 'GET', '/v1/projects/%s/tasks' % project, token)[0]
service.login('rehearsal-admin', password)          # the older kit writes the file
kept = sorted(key for key in json.load(open(state)) if key.startswith('fenced_'))
print(json.dumps({'step': 'older', 'lookup': looked, 'tasks': tasks, 'kept': kept}))
'''

FORWARD = JOB + r'''
import admin
from http_auth import Service, Store, HttpError
''' + SERVE + r'''
state, project, token = job['state'], job['project'], job['token']
def status():
    try:
        Service(Store(state), public_url='https://rehearsal.invalid').authenticate(token)
        return 200
    except HttpError as error:
        return error.status
before = status()
suspended = bool(next(c for c in Store(state).state['credentials'].values()
                      if c.get('scopes') == ['rooms']).get('suspended'))
said = admin.fenced_credentials(state, 'confirm')
after = status()
tasks = ask(Service(Store(state), public_url='https://rehearsal.invalid'), 'GET',
            '/v1/projects/%s/tasks' % project, token)[0]
print(json.dumps({'step': 'forward', 'suspended': suspended, 'before_confirm': before, 'confirm': said,
                  'after_confirm': after, 'tasks': tasks}))
'''


COMMIT = re.compile(r'[0-9a-f]{40}')


def write_job(scratch, job):
    """The step's job, secrets included, in a new 0600 file in the scratch folder; the step deletes it."""
    path = scratch / 'jobs' / ('job-%s.json' % secrets.token_hex(8))
    descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        json.dump({key: str(value) for key, value in job.items()}, handle)
    return path


def run(code, kit, scratch, job):
    environment = dict(os.environ, HOME=str(scratch / 'home'), TMPDIR=str(scratch / 'tmp'), PYTHONDONTWRITEBYTECODE='1')
    environment.pop('PYTHONPATH', None)
    path = write_job(scratch, job)
    try:
        done = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(kit), str(path)],
                              capture_output=True, text=True, timeout=900, env=environment, cwd=str(scratch / 'tmp'))
    finally:
        if path.exists():
            path.unlink()
    if done.returncode != 0:
        raise SystemExit('A step failed:\n' + done.stderr[-4000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


def scratch_folder(text):
    """The checked --scratch folder, or SystemExit naming the rule it breaks (nothing is created then)."""
    given = Path(text)
    if not given.is_absolute():
        raise SystemExit('--scratch must be an absolute path; nothing was changed.')
    for part in [given] + list(given.parents):
        if part.is_symlink():
            raise SystemExit('--scratch must not be or lie under a symlink (%s is one); nothing was changed.' % part)
    resolved = Path(os.path.realpath(str(given)))
    kit = Path(os.path.realpath(str(KIT)))
    if resolved == kit or kit in resolved.parents:
        raise SystemExit('--scratch must be outside this kit\'s checkout; nothing was changed.')
    if resolved.exists() and (not resolved.is_dir() or any(resolved.iterdir())):
        raise SystemExit('%s is not empty: give a new folder; nothing was changed.' % resolved)
    return resolved


def older_commit(text):
    """The checked --older commit: a full 40-hex id that git calls a commit; never a ref or an option."""
    if not COMMIT.fullmatch(text or ''):
        raise SystemExit('--older must be a full 40-hex commit id; nothing was changed.')
    done = subprocess.run(['git', '-C', str(KIT), 'cat-file', '-t', text], capture_output=True, text=True, timeout=120)
    if done.returncode != 0 or done.stdout.strip() != 'commit':
        raise SystemExit('--older %s is not a commit in this repository; nothing was changed.' % text)
    return text


def extract(archive, destination):
    """Extract a git archive into ``destination``: the data filter, or the same rules by hand."""
    destination.mkdir(parents=True)
    with tarfile.open(archive) as bundle:
        if hasattr(tarfile, 'data_filter'):
            bundle.extractall(destination, filter='data')
            return
        root = os.path.realpath(str(destination))
        members = []
        for member in bundle.getmembers():
            name = PurePosixPath(member.name)
            target = os.path.realpath(os.path.join(root, member.name))
            if not (member.isfile() or member.isdir()) or name.is_absolute() or '..' in name.parts or \
                    not (target == root or target.startswith(root + os.sep)):
                raise SystemExit('The archive holds %r, which is not a plain file or folder inside it; stopped.'
                                 % member.name)
            members.append(member)
        bundle.extractall(destination, members=members)


def archive_into(commit, scratch, name):
    archive = scratch / 'tmp' / (name + '.tar')
    with open(archive, 'wb') as handle:
        subprocess.run(['git', '-C', str(KIT), 'archive', '--format=tar', commit], stdout=handle, check=True,
                       timeout=600)
    extract(archive, scratch / name)
    archive.unlink()
    return scratch / name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--scratch', required=True, help='a folder that does not exist yet, or is empty')
    parser.add_argument('--older', default=OLDER, help='the older kit commit (default b1f2356c)')
    options = parser.parse_args(argv)
    scratch = scratch_folder(options.scratch)
    older_kit = older_commit(options.older)
    current_kit = subprocess.run(['git', '-C', str(KIT), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                                 check=True, timeout=120).stdout.strip()
    scratch.mkdir(parents=True, exist_ok=True)
    for name in ('home', 'tmp', 'state', 'jobs'):
        (scratch / name).mkdir(mode=0o700)
    older_dir = archive_into(older_kit, scratch, 'older')
    current_dir = archive_into(current_kit, scratch, 'current')
    state = scratch / 'state' / 'http-state.json'
    password = 'rehearsal-' + secrets.token_hex(12)
    issued = run(ISSUE, current_dir, scratch, {'state': state, 'password': password})
    older = run(OLDER_STEP, older_dir, scratch, {'state': state, 'password': password, 'project': issued['project'],
                                             'token': issued['rooms']})
    forward = run(FORWARD, current_dir, scratch, {'state': state, 'project': issued['project'], 'token': issued['rooms']})
    for step in (dict(issued, rooms='(secret)', plain='(secret)'), older, forward):
        print(json.dumps(step))
    good = (issued['rooms_tasks'] == 403 and issued['plain_tasks'] == 200
            and older['lookup'] == 401 and older['tasks'] == 401
            and older['kept'] == ['fenced_credential_tokens', 'fenced_credentials']
            and forward['suspended'] and forward['before_confirm'] == 401
            and forward['after_confirm'] == 200 and forward['tasks'] == 403)
    print('REHEARSAL %s (older %s, current %s; scratch %s; remove it when done)'
          % ('PASSED' if good else 'FAILED', older_kit[:12], current_kit[:12], scratch))
    return 0 if good else 1


if __name__ == '__main__':
    sys.exit(main())
