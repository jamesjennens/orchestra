import collections
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

import admin
import claiming
import http_auth
import http_service
import read_cache
import test_bd_label_aliases as native
import test_http_review_fixes as fixes

KIT = Path.cwd()
OUT = Path(__file__).resolve().parent
PROJECTS = ('pp', 'qq', 'rr')
TRACE = Path(os.environ['TASK596_ENDPOINT_TRACE'])

class Runtime(native.RealBdLabelAliasTests):
    pass

class Site(fixes.Harness):
    def make_backend(self):
        return http_service.EndpointBackend(sys.executable, str(OUT / 'endpoint_probe_detail.py'),
                                            str(Runtime.root), service=self.service)

def checked(job):
    assert job.returncode == 0, job.stderr
    return job.stdout

def measure(scratch):
    fixture = Runtime()
    tasks = {}
    for pid in PROJECTS:
        fixture.project = project = Runtime.root / 'projects' / pid
        if pid != 'pp':
            project.mkdir()
            checked(subprocess.run([
                str(Runtime.bd_path), 'init', '--server', '--external', '--server-host',
                '127.0.0.1', '--server-port', str(Runtime.port), '--server-user', 'root',
                '--prefix', pid, '--database', pid, '--skip-agents', '--skip-hooks', '--non-interactive',
            ], cwd=project, env=admin.environment(Runtime.root), capture_output=True, text=True, timeout=120))
        tasks[pid] = []
        for index in range(8):
            reply = checked(fixture.bd('create', 'Fixture task %d' % index, '--json'))
            tasks[pid].append(json.loads(reply)['id'])
        checked(fixture.bd('comments', 'add', tasks[pid][0], 'fixture comment'))
        claiming.write(project, 'open', 'op', 'host')
    site = Site()
    try:
        site.setUp()
        token = site.admin_token()
        owner_id = site.create_account(token, 'owner', 'owner-password-1')
        owner_token = site.login('owner', 'owner-password-1')[0]
        superuser = site.service.authenticate(token)
        owner = site.service.authenticate(owner_token)
        for pid in PROJECTS:
            result = site.request('POST', '/v1/projects', {'project_id': pid, 'name': pid}, token=token)
            assert result.status == 201, result.data
            site.service.set_member(superuser, pid, owner_id, 'contributor')

        totals = collections.defaultdict(lambda: [0, 0.0])
        def meter(cls, attr, name):
            original = getattr(cls, attr)
            def traced(*args, **kwargs):
                start = time.perf_counter()
                answer = original(*args, **kwargs)
                entry = totals[name]
                entry[0] += 1
                entry[1] += time.perf_counter() - start
                return answer
            setattr(cls, attr, traced)
        for attr in ('agent_page', 'list_agents', 'agent_view', '_owner_grantable_projects',
                     '_visible_project_ids', '_agent_credentials_shown', 'agent_scope_differences'):
            meter(http_auth.Service, attr, attr)
        for attr in ('_agent_attention', '_agent_own_tasks', '_agent_may_read', '_claiming_mode',
                     '_agent_resume_prompt', '_agent_review_actions'):
            meter(http_service.ApiHandler, attr, attr)
        meter(http_service.EndpointBackend, 'review_queue', 'review_queue')
        meter(http_service.EndpointBackend, '_endpoint', 'endpoint')
        meter(claiming, 'read', 'claiming.file')

        def measured(population, phase, route, path, caller):
            totals.clear()
            TRACE.write_text('', encoding='utf-8')
            start = time.perf_counter()
            result = site.request('GET', path, token=caller)
            elapsed = time.perf_counter() - start
            assert result.status == 200, result.data
            assert result.data['total'] == population, result.data['total']
            assert len(result.data['items']) == (20 if route != 'probe' else population)
            assert all(item['attention']['counts']['read_errors'] == 0 for item in result.data['items'])
            children = collections.defaultdict(lambda: [0, 0.0, 0])
            traces = [json.loads(line) for line in TRACE.read_text().splitlines()]
            for trace in traces:
                for name, values in trace.items():
                    for index, value in enumerate(values):
                        children[name][index] += value
            print(json.dumps(dict(population=population, phase=phase, route=route, elapsed=elapsed,
                                  server=totals, children=children, endpoint_traces=len(traces))), flush=True)

        count = 0
        for population in (30, 100):
            for index in range(count, population):
                # 30 includes one regular owner with 25 agents, and a superuser with five.
                # 100 spans both accounts to respect the per-owner cap.
                principal = owner if index < 25 or 30 <= index < 55 else superuser
                agent = site.service.create_agent(principal, name='fixture-%03d' % index,
                                                  projects=list(PROJECTS), working_directory='/fixture')
                if index < 3:
                    fixture.project = Runtime.root / 'projects' / PROJECTS[index]
                    checked(fixture.bd('update', tasks[PROJECTS[index]][0],
                                       '--assignee', agent['agent']['actor'], '--json'))
            count = population
            for pid in PROJECTS:
                shutil.rmtree(Runtime.root / 'projects' / pid / read_cache.CACHE_DIR, ignore_errors=True)
            page = '/v1/agents?limit=20&unconfirmed=false'
            for rep in range(3):
                # Cold means no kit export cache; the SQL server and OS stay up.
                for pid in PROJECTS:
                    shutil.rmtree(Runtime.root / 'projects' / pid / read_cache.CACHE_DIR, ignore_errors=True)
                measured(population, 'cold', 'page', page, token)
                measured(population, 'warm', 'page', page, token)
                measured(25 if population == 30 else 50, 'warm', 'owner-page', page, owner_token)
                measured(25 if population == 30 else 50, 'warm', 'probe', '/v1/agents', owner_token)
                fixture.project = Runtime.root / 'projects' / 'pp'
                checked(fixture.bd('update', tasks['pp'][1], '--title',
                                   'changed %d %d' % (population, rep), '--json'))
                measured(population, 'active', 'page', page, token)
            for label, caller, user_id in (('owner', owner_token, owner_id), ('admin', token, site.admin_user['id'])):
                result = subprocess.run(['node', str(OUT / 'view_probe.mjs')], capture_output=True, text=True,
                                        env=dict(os.environ, TASK596_SITE_BASE='http://127.0.0.1:%d' % site.port,
                                                 TASK596_SITE_TOKEN=caller, TASK596_SITE_USER=user_id,
                                                 TASK596_SITE_SUPERUSER='yes' if label == 'admin' else 'no'),
                                        timeout=45)
                print(json.dumps(dict(population=population, **json.loads(checked(result)))), flush=True)
            print(json.dumps({'population': population, 'cache_file_sizes': {
                pid: (Runtime.root / 'projects' / pid / read_cache.CACHE_DIR / read_cache.FILE_NAME).stat().st_size
                for pid in PROJECTS}}), flush=True)
        fixture.project = Runtime.root / 'projects' / 'pp'
        stress_rows = scratch / 'stress.jsonl'
        with stress_rows.open('w', encoding='utf-8') as output:
            for index in range(960):
                row = {'id': 'pp-stress%03d' % index, 'title': 'Closed fixture %03d' % index,
                       'description': 'a' * 61100, 'status': 'closed', 'issue_type': 'task'}
                output.write(json.dumps(row) + '\n')
        checked(fixture.bd('import', '--input', str(stress_rows)))
        shutil.rmtree(fixture.project / read_cache.CACHE_DIR)
        for rep in range(3):
            if rep:
                shutil.rmtree(fixture.project / read_cache.CACHE_DIR)
            measured(100, 'stress-cold-pp', 'page', page, token)
            measured(100, 'stress-warm', 'page', page, token)
        print(json.dumps({'stress_cache_file_size': (fixture.project / read_cache.CACHE_DIR / read_cache.FILE_NAME).stat().st_size}), flush=True)
    finally:
        site.doCleanups()

Runtime.setUpClass()
try:
    measure(Runtime.root)
finally:
    Runtime.tearDownClass()
