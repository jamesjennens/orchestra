"""Real-bd integration tests for Slice 1 server-computed waits (`waiting` action, kittrial-5bb.598).

Uses the same scratch server-mode Dolt/bd fixture as ``tests/test_lanes_real_bd.py``
(opt in via ``ORCHESTRA_BD_BIN`` or ``bd`` on PATH; skipped on Windows where endpoint
imports ``fcntl``). Derives all timestamps relative to ``now`` (never hard-coded dates
compared against the real clock).
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import briefing as b
import test_bd_label_aliases as rb
import waits
import work


@unittest.skipIf(rb.endpoint is None, 'real bd waits test needs POSIX endpoint imports')
@unittest.skipIf(rb.BD is None, 'real bd waits test needs ORCHESTRA_BD_BIN or bd on PATH')
class RealBdWaitingTests(unittest.TestCase):
    bd = rb.RealBdLabelAliasTests.bd
    export_rows = rb.RealBdLabelAliasTests.export_rows

    @classmethod
    def setUpClass(cls):
        base = rb.RealBdLabelAliasTests
        base.setUpClass()
        for name in ('_tmp', '_signals', 'root', 'bd_path', 'port', 'project', 'server'):
            setattr(cls, name, getattr(base, name))

    @classmethod
    def tearDownClass(cls):
        rb.RealBdLabelAliasTests.tearDownClass()

    def writer(self, actor):
        def run(args):
            argv = list(args)
            if argv[:2] == ['comments', 'add']:
                argv += ['--author', actor]
            result = self.bd(*argv, actor=actor)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        return run

    def test_open_task_wait_ack_verdict_and_metrics_over_real_bd(self):
        # Create an OPEN (not in_progress) task assigned to lane-1 (the .583 shape).
        created = self.bd('create', 'Open wait task', '--assignee', 'lane-1', '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = json.loads(created.stdout)['id']

        now = datetime.now(timezone.utc)
        past_expect = (now - timedelta(hours=1)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

        data = self.export_rows()
        read = b.brief(data, 'pp', task_id)
        payload = {
            'schema_version': 1,
            'task': task_id,
            'previous': None,
            'activity_cursor': read['activity_cursor'],
            'source_commit': '',
            'branch': '',
            'intent': 'plan review',
            'acceptance': 'verified',
            'summary': 'waiting on coordinator',
            'next_action': 'await verdict',
            'open_items': [{'id': 'p1', 'kind': 'decision', 'text': 'verify plan', 'source': 'plan.md'}],
            'resolved': [],
            'lane_state': {
                'schema_version': 1,
                'task': task_id,
                'state': 'waiting-on-coordinator',
                'waiting_on': 'coordinator',
                'expect_by': past_expect,
            },
        }
        b.save_checkpoint(data, 'pp', task_id, payload, 'lane-1', self.writer('lane-1'))

        # Coordinator runs `waiting --on-me` through work.execute (shared cached export path).
        res = work.execute(
            self.project, 'coord-1', 'waiting', ['--on-me', '--json'],
            {}, self.writer('coord-1'), operators=['coord-1'],
        )
        self.assertEqual([w['task'] for w in res['items']], [task_id])
        self.assertTrue(res['items'][0]['overdue'])
        self.assertEqual(res['items'][0]['status'], 'open')
        # Plain read never writes .wait-escalations/.
        self.assertFalse((self.project / waits.ESCALATION_LEDGER_DIR).exists())

        # Contributor scope='own' hides another lane's wait over real bd (MUST-2 / M11).
        other_view = work.execute(
            self.project, 'lane-2', 'waiting', ['--all'],
            {}, self.writer('lane-2'), operators=['coord-1'], lanes_scope='own',
        )
        self.assertEqual(other_view['scope'], 'own')
        self.assertNotIn(task_id, [w['task'] for w in other_view['items']])
        self.assertNotIn(task_id, [s['task'] for s in other_view['silent']])

        # Coordinator posts a plain acknowledgement -> wait stays open!
        ack = self.bd('comments', 'add', task_id, 'Coordinator: received r1; for .511: VERIFIED earlier',
                      '--author', 'coord-1', actor='coord-1')
        self.assertEqual(ack.returncode, 0, ack.stderr)
        res_ack = work.execute(
            self.project, 'coord-1', 'waiting', ['--on-me'],
            {}, self.writer('coord-1'), operators=['coord-1'],
        )
        self.assertEqual([w['task'] for w in res_ack['items']], [task_id])

        # Coordinator posts a case-insensitive header verdict -> wait closes!
        verdict = self.bd('comments', 'add', task_id, 'Kittrial coordinator, 2026-11-23 00:52Z: VERIFIED',
                          '--author', 'coord-1', actor='coord-1')
        self.assertEqual(verdict.returncode, 0, verdict.stderr)
        res_done = work.execute(
            self.project, 'coord-1', 'waiting', ['--on-me'],
            {}, self.writer('coord-1'), operators=['coord-1'],
        )
        self.assertEqual(res_done['items'], [])

        # Lanes board clears stale waiting flags after the verdict too.
        board = work.execute(
            self.project, 'coord-1', 'work', ['lanes', '--idle-minutes', '1'],
            {}, self.writer('coord-1'), operators=['coord-1'],
        )
        held = next(h for row in board['items'] for h in row['held'] if h['task'] == task_id)
        self.assertNotIn('waiting_too_long', held['flags'])
        self.assertNotIn('expect_by_passed', held['flags'])

        # Metrics record the answered wait under both by_target and by_actor.
        metrics = work.execute(
            self.project, 'coord-1', 'waiting', ['--metrics', '--days=7'],
            {}, self.writer('coord-1'), operators=['coord-1'],
        )
        self.assertTrue(any(x['waiting_on'] == 'coordinator' and x['answered']['count'] >= 1
                            for x in metrics['by_target']))
        self.assertTrue(any(x['actor'] == 'coord-1' and x['answered']['count'] >= 1
                            for x in metrics['by_actor']))

    def test_waiting_snooze_over_real_bd_endpoint(self):
        """Slice 2 real-bd test: endpoint `waiting snooze`, journal, anti-self-suppression, 422/403/409, raw refusal."""
        import wait_snooze
        created = self.bd('create', 'Snooze real-bd task', '--assignee', 'lane-s2', '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = json.loads(created.stdout)['id']

        now = datetime.now(timezone.utc)
        past_expect = (now - timedelta(hours=1)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future1 = (now + timedelta(hours=6)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future2 = (now + timedelta(hours=12)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future3 = (now + timedelta(hours=18)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

        data = self.export_rows()
        read = b.brief(data, 'pp', task_id)
        payload = {
            'schema_version': 1, 'task': task_id, 'previous': None,
            'activity_cursor': read['activity_cursor'], 'source_commit': '', 'branch': '',
            'intent': 'snooze test', 'acceptance': 'done',
            'summary': 'waiting on coordinator', 'next_action': 'wait',
            'open_items': [], 'resolved': [],
            'lane_state': {
                'schema_version': 1, 'task': task_id, 'state': 'waiting-on-coordinator',
                'waiting_on': 'coordinator', 'expect_by': past_expect,
            },
        }
        b.save_checkpoint(data, 'pp', task_id, payload, 'lane-s2', self.writer('lane-s2'))

        # Register real bound contributor and coordinator sessions via endpoint, and configure coord-1 as operator.
        reg_resp = rb.endpoint.execute(self.root, {
            'project': self.project.name, 'actor': '', 'action': 'session',
            'args': ['register', '--name', 'lane-s2-contrib', '--request-id', '11111111-2222-4333-8444-555555555555'],
        }, key_principal='lane:lane-s2')
        self.assertEqual(reg_resp['returncode'], 0, reg_resp)
        reg_data = json.loads(reg_resp['stdout'])
        bound_actor = reg_data['session']['actor']

        reg_coord = rb.endpoint.execute(self.root, {
            'project': self.project.name, 'actor': '', 'action': 'session',
            'args': ['register', '--name', 'coord-s2-bound', '--request-id', '22222222-3333-4444-8555-666666666666'],
        }, key_principal='lane:coord-1')
        self.assertEqual(reg_coord['returncode'], 0, reg_coord)
        coord_actor = json.loads(reg_coord['stdout'])['session']['actor']

        dep_file = self.root / 'deployment.private.json'
        orig_dep = dep_file.read_text(encoding='utf-8')
        dep_doc = json.loads(orig_dep)
        dep_doc['operators'] = [coord_actor]
        dep_file.write_text(json.dumps(dep_doc, indent=2) + '\n', encoding='utf-8')
        try:
            # 1. Missing --until refused 422.
            r_bad = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, '--reason', 'missing until'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r_bad['returncode'], 2, r_bad)
            self.assertEqual(r_bad.get('snooze_status'), 422)

            # 1b. r9 MUST 1: unbound key and project-only key refused 403 even when naming a listed operator,
            #     and project-only key reads only 'own' scope on waiting --all.
            r_unbound = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, '--until', future1, '--reason', 'unbound try'],
            })
            self.assertEqual(r_unbound['returncode'], 2, r_unbound)
            self.assertEqual(r_unbound.get('snooze_status'), 403)

            r_proj_only = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, '--until', future1, '--reason', 'proj-only try'],
            }, key_projects=frozenset({self.project.name}))
            self.assertEqual(r_proj_only['returncode'], 2, r_proj_only)
            self.assertEqual(r_proj_only.get('snooze_status'), 403)

            r_proj_read = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': bound_actor, 'action': 'waiting',
                'args': ['--all', '--json'],
            }, key_projects=frozenset({self.project.name}))
            self.assertEqual(r_proj_read['returncode'], 0, r_proj_read)
            self.assertEqual(json.loads(r_proj_read['stdout'])['scope'], 'own')

            # 2. Bound non-operator contributor key refused 403.
            r_forb = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': bound_actor, 'action': 'waiting',
                'args': ['snooze', task_id, '--until', future1, '--reason', 'not coord'],
            }, key_principal='lane:lane-s2')
            self.assertEqual(r_forb['returncode'], 2, r_forb)
            self.assertEqual(r_forb.get('snooze_status'), 403)

            # 3. 1st snooze succeeds via bound operator key ('lane:coord-1'), writes .wait-snoozes/ + comment,
            #    and anti-self-suppression recognizes the bound coordinator as waited_on_party.
            r1 = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, '--until', future1, '--reason', 'Waiting on 11-26 batch'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r1['returncode'], 0, r1)
            out1 = json.loads(r1['stdout'])
            self.assertEqual(out1['snooze_count'], 1)
            self.assertTrue(out1['waited_on_party'])
            self.assertFalse(out1['suppresses_owner_notice'])
            self.assertTrue(out1['comment_id'])
            self.assertTrue((self.project / wait_snooze.JOURNAL_DIR).is_dir())

            # 4. Read still shows the wait transparently with snoozed=True.
            r_read = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['--on-me', '--json'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r_read['returncode'], 0, r_read)
            listed = json.loads(r_read['stdout'])
            row = next(w for w in listed['items'] if w['task'] == task_id)
            self.assertTrue(row['snoozed'])
            self.assertEqual(row['snooze_count'], 1)
            self.assertEqual(row['snooze']['reason'], 'Waiting on 11-26 batch')

            # 5. Raw comments add with Kind: wait-snooze-v1 is refused.
            with self.assertRaises(ValueError):
                rb.endpoint.execute(self.root, {
                    'project': self.project.name, 'actor': coord_actor, 'action': 'bd',
                    'args': ['comments', 'add', task_id, 'Kind: wait-snooze-v1\n{"forged":true}'],
                }, key_principal='lane:coord-1')

            # 6. 2nd snooze with --request-id succeeds; repeating the same --request-id replays idempotently;
            #    reusing the same --request-id with a different payload is refused 409; 3rd distinct snooze refused 409.
            r2 = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, f'--until={future2}', '--reason=Second renewal',
                         '--request-id=ssh-real-bd-r2'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r2['returncode'], 0, r2)
            out2 = json.loads(r2['stdout'])
            self.assertEqual(out2['snooze_count'], 2)
            r2_replay = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, f'--until={future2}', '--reason=Second renewal',
                         '--request-id=ssh-real-bd-r2'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r2_replay['returncode'], 0, r2_replay)
            out2_replay = json.loads(r2_replay['stdout'])
            self.assertTrue(out2_replay.get('replayed'))
            self.assertEqual(out2_replay['snooze_count'], 2)
            self.assertEqual(out2_replay['comment_id'], out2['comment_id'])
            r2_conflict = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, f'--until={future3}', '--reason=Changed payload',
                         '--request-id=ssh-real-bd-r2'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r2_conflict['returncode'], 2, r2_conflict)
            self.assertEqual(r2_conflict.get('snooze_status'), 409)

            r3 = rb.endpoint.execute(self.root, {
                'project': self.project.name, 'actor': coord_actor, 'action': 'waiting',
                'args': ['snooze', task_id, f'--until={future3}', '--reason=Third renewal'],
            }, key_principal='lane:coord-1')
            self.assertEqual(r3['returncode'], 2, r3)
            self.assertEqual(r3.get('snooze_status'), 409)
        finally:
            dep_file.write_text(orig_dep, encoding='utf-8')


@unittest.skipIf(rb.endpoint is None, 'real bd endpoint HTTP test needs POSIX endpoint imports')
@unittest.skipIf(rb.BD is None, 'real bd endpoint HTTP test needs ORCHESTRA_BD_BIN or bd on PATH')
class NativeWebWaitingEndpointTests(unittest.TestCase):
    """End-to-end HTTP routes via EndpointBackend -> real endpoint.py -> real bd (Slice 2 r8 Item 1)."""

    @classmethod
    def setUpClass(cls):
        from test_coordinator_rules_endpoint import RulesHelpers
        cls._runtime = type('WaitingEndpointRuntime', (rb.RealBdLabelAliasTests,), {})
        cls._runtime.setUpClass()
        cls._rules_cls = RulesHelpers

    @classmethod
    def tearDownClass(cls):
        cls._runtime.tearDownClass()

    def setUp(self):
        import http_service
        import test_http_review_fixes as fixes
        import test_web_records as records

        self.r = self._runtime(methodName='runTest')
        self.root = self.r.root
        self.project = self.r.project
        self.pid = self.project.name
        kit = Path(__file__).resolve().parents[1]
        root = self.root

        class Harness(fixes.Harness):
            def make_backend(h):
                return http_service.EndpointBackend(
                    sys.executable, str(kit / 'endpoint.py'), str(root), service=h.service,
                )

        self.harness = Harness(methodName='runTest')
        self.harness.setUp()
        self.addCleanup(self.harness._stop_server)
        self.owner_token = self.harness.admin_token()
        reg = self.harness.request('POST', '/v1/projects', {'project_id': self.pid, 'name': 'Native Waiting'},
                                   token=self.owner_token)
        self.assertEqual(reg.status, 201, reg.data)
        self._records_mixin = records._RecordsScenarioMixin()
        self._records_mixin.pid = self.pid
        self._records_mixin.owner_token = self.owner_token
        self._records_mixin.assertEqual = self.assertEqual
        self._records_mixin.assertIn = self.assertIn

    def _writer(self, actor):
        def run(args):
            argv = list(args)
            if argv[:2] == ['comments', 'add']:
                argv += ['--author', actor]
            result = self.r.bd(*argv, actor=actor)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        return run

    def test_endpoint_backed_http_waiting_metrics_summary_and_snooze_authority(self):
        """Item 1 part 2: real EndpointBackend + endpoint.py + AuthorityConfig for all Slice 2 HTTP routes."""
        people = self._records_mixin._setup_actors(self.harness)
        granted = self.harness.request(
            'PUT', f'/v1/projects/{self.pid}/agents/{people["coord1_agent"]["id"]}/coordinator',
            {}, token=self.owner_token,
        )
        self.assertIn(granted.status, (200, 201), granted.data)

        created = self.r.bd('create', 'Endpoint HTTP wait task', '--assignee', 'lane-ep', '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = json.loads(created.stdout)['id']

        now = datetime.now(timezone.utc)
        past_expect = (now - timedelta(hours=2)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future1 = (now + timedelta(hours=6)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future2 = (now + timedelta(hours=12)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future3 = (now + timedelta(hours=18)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

        rows = self.r.export_rows()
        read = b.brief(rows, self.pid, task_id)
        payload = {
            'schema_version': 1, 'task': task_id, 'previous': None,
            'activity_cursor': read['activity_cursor'], 'source_commit': '', 'branch': '',
            'intent': 'endpoint http wait', 'acceptance': 'done',
            'summary': 'waiting on coordinator', 'next_action': 'await review',
            'open_items': [{'id': 'p1', 'kind': 'decision', 'text': 'review', 'source': 'spec.md'}],
            'resolved': [],
            'lane_state': {
                'schema_version': 1, 'task': task_id, 'state': 'waiting-on-coordinator',
                'waiting_on': 'coordinator', 'expect_by': past_expect,
            },
        }
        b.save_checkpoint(rows, self.pid, task_id, payload, 'lane-ep', self._writer('lane-ep'))

        coord_tok = people['coord1']['token']
        agent_tok = people['coord1_agent']['token']
        contrib_tok = people['contrib']['token']
        viewer_tok = people['viewer']['token']

        # 1. GET /waiting succeeds through EndpointBackend + endpoint.py AuthorityConfig.
        w_coord = self.harness.request('GET', f'/v1/projects/{self.pid}/waiting', token=coord_tok)
        self.assertEqual(w_coord.status, 200, w_coord.data)
        self.assertEqual(w_coord.data['scope'], 'all')
        self.assertTrue(w_coord.data['can_snooze'])
        ep = next(item for item in w_coord.data['items'] if item['task'] == task_id)
        episode_id = ep['episode_id']
        self.assertTrue(ep['overdue'])

        # Contributor gets own-scoped 200 and cannot snooze.
        w_contrib = self.harness.request('GET', f'/v1/projects/{self.pid}/waiting', token=contrib_tok)
        self.assertEqual(w_contrib.status, 200, w_contrib.data)
        self.assertEqual(w_contrib.data['scope'], 'own')
        self.assertFalse(w_contrib.data['can_snooze'])
        self.assertNotIn(task_id, [item['task'] for item in w_contrib.data['items']])

        # 2. GET /waiting/metrics succeeds through EndpointBackend.
        m_resp = self.harness.request('GET', f'/v1/projects/{self.pid}/waiting/metrics?days=7', token=coord_tok)
        self.assertEqual(m_resp.status, 200, m_resp.data)
        self.assertIn('by_target', m_resp.data)

        # 3. Project overview overdue_escalations and /me/work waiting_on_you succeed (unavailable=False/[]).
        proj = self.harness.request('GET', f'/v1/projects/{self.pid}', token=coord_tok)
        self.assertEqual(proj.status, 200, proj.data)
        esc = proj.data['overdue_escalations']
        self.assertFalse(esc.get('unavailable'), esc)
        self.assertGreaterEqual(esc['overdue_count'], 1)
        self.assertGreaterEqual(esc['total'], 1)

        me = self.harness.request('GET', '/v1/me/work', token=coord_tok)
        self.assertEqual(me.status, 200, me.data)
        woy = me.data['waiting_on_you']
        self.assertEqual(woy.get('unavailable'), [], woy)
        self.assertGreaterEqual(woy['overdue_count'], 1)
        self.assertIn(task_id, [item['task'] for item in woy['items']])

        # 4. POST /waiting/snooze: contributor and viewer refused 403.
        for tok, label in ((contrib_tok, 'contrib'), (viewer_tok, 'viewer')):
            ref = self.harness.request(
                'POST', f'/v1/projects/{self.pid}/waiting/snooze',
                {'task': task_id, 'episode_id': episode_id, 'until': future1, 'reason': f'{label} try'},
                token=tok, key=f'ep-snooze-forb-{label}',
            )
            self.assertEqual(ref.status, 403, (label, ref.data))

        # 5. POST /waiting/snooze: coordinator succeeds (201) via real endpoint wait-snooze + AuthorityConfig.
        s1 = self.harness.request(
            'POST', f'/v1/projects/{self.pid}/waiting/snooze',
            {'task': task_id, 'episode_id': episode_id, 'until': future1, 'reason': 'Batch hold'},
            token=coord_tok, key='ep-snooze-1',
        )
        self.assertEqual(s1.status, 201, s1.data)
        self.assertEqual(s1.data['snooze_count'], 1)
        self.assertTrue(s1.data['comment_id'])

        # 6. Coordinator-granted agent succeeds (201), then revoking its coordinator grant causes 403!
        s2 = self.harness.request(
            'POST', f'/v1/projects/{self.pid}/waiting/snooze',
            {'task': task_id, 'episode_id': episode_id, 'until': future2, 'reason': 'Agent renewal'},
            token=agent_tok, key='ep-snooze-2',
        )
        self.assertEqual(s2.status, 201, s2.data)
        self.assertEqual(s2.data['snooze_count'], 2)

        revoked = self.harness.request(
            'DELETE', f'/v1/projects/{self.pid}/agents/{people["coord1_agent"]["id"]}/coordinator',
            token=self.owner_token,
        )
        self.assertIn(revoked.status, (200, 204), revoked.data)

        s3_after_revoke = self.harness.request(
            'POST', f'/v1/projects/{self.pid}/waiting/snooze',
            {'task': task_id, 'episode_id': episode_id, 'until': future3, 'reason': 'Revoked agent try'},
            token=agent_tok, key='ep-snooze-3-revoked',
        )
        self.assertEqual(s3_after_revoke.status, 403, s3_after_revoke.data)

    def test_r9_endpoint_503_retry_reconciles_and_o1_under_lock_revocation_refuses(self):
        """r9 MUST 2 (EndpointBackend 503 retry + cap) & SHOULD O1 (under-lock verified_web_authority)."""
        import os
        import wait_snooze
        people = self._records_mixin._setup_actors(self.harness)
        agent_id = people['coord1_agent']['id']
        granted = self.harness.request(
            'PUT', f'/v1/projects/{self.pid}/agents/{agent_id}/coordinator',
            {}, token=self.owner_token,
        )
        self.assertIn(granted.status, (200, 201), granted.data)

        created = self.r.bd('create', 'Endpoint r9 retry & O1 task', '--assignee', 'lane-r9', '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = json.loads(created.stdout)['id']

        now = datetime.now(timezone.utc)
        past_expect = (now - timedelta(hours=2)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future1 = (now + timedelta(hours=6)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future2 = (now + timedelta(hours=12)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        future3 = (now + timedelta(hours=18)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

        rows = self.r.export_rows()
        read = b.brief(rows, self.pid, task_id)
        payload = {
            'schema_version': 1, 'task': task_id, 'previous': None,
            'activity_cursor': read['activity_cursor'], 'source_commit': '', 'branch': '',
            'intent': 'r9 endpoint retry', 'acceptance': 'done',
            'summary': 'waiting on coordinator', 'next_action': 'await review',
            'open_items': [{'id': 'p1', 'kind': 'decision', 'text': 'review', 'source': 'spec.md'}],
            'resolved': [],
            'lane_state': {
                'schema_version': 1, 'task': task_id, 'state': 'waiting-on-coordinator',
                'waiting_on': 'coordinator', 'expect_by': past_expect,
            },
        }
        b.save_checkpoint(rows, self.pid, task_id, payload, 'lane-r9', self._writer('lane-r9'))

        coord_tok = people['coord1']['token']
        agent_tok = people['coord1_agent']['token']
        w_coord = self.harness.request('GET', f'/v1/projects/{self.pid}/waiting', token=coord_tok)
        self.assertEqual(w_coord.status, 200, w_coord.data)
        ep_id = next(item['episode_id'] for item in w_coord.data['items'] if item['task'] == task_id)

        # Part A (Opus O1): revoke agent's coordinator grant AFTER endpoint pre-lock authority_refusal
        # has already passed, right as held_coordination_lock enters -> ONLY endpoint.py's under-lock
        # verified_web_authority check inside snooze_authority() can refuse 403!
        from contextlib import contextmanager
        from unittest import mock
        from http_authority import AuthorityConfig
        orig_ep_call = self.harness.backend._endpoint
        revoked_under_lock = [False]
        auth_cfg = AuthorityConfig(
            self.harness.backend.authority_store,
            self.harness.backend.authority_lock,
            self.harness.backend.actor_namespace,
        )

        def run_with_under_lock_revoke(action, project, actor, args, **kwargs):
            if action == 'wait-snooze' and not revoked_under_lock[0]:
                req = {'project': project, 'actor': actor, 'action': action, 'args': list(args), 'attachments': {}}
                if kwargs.get('authority'):
                    req['authority'] = kwargs['authority']
                if kwargs.get('extra'):
                    req.update(kwargs['extra'])
                real_lock_cm = rb.endpoint.held_coordination_lock

                @contextmanager
                def revoking_lock(path):
                    with real_lock_cm(path):
                        if not revoked_under_lock[0]:
                            revoked_under_lock[0] = True
                            rev = self.harness.request(
                                'DELETE', f'/v1/projects/{self.pid}/agents/{agent_id}/coordinator',
                                token=self.owner_token,
                            )
                            self.assertIn(rev.status, (200, 204), rev.data)
                        yield

                with mock.patch.object(rb.endpoint, 'held_coordination_lock', side_effect=revoking_lock):
                    return rb.endpoint.execute(self.root, req, authority_config=auth_cfg, require_authority=True)
            return orig_ep_call(action, project, actor, args, **kwargs)

        self.harness.backend._endpoint = run_with_under_lock_revoke
        try:
            r_o1 = self.harness.request(
                'POST', f'/v1/projects/{self.pid}/waiting/snooze',
                {'task': task_id, 'episode_id': ep_id, 'until': future1, 'reason': 'TOCTOU race'},
                token=agent_tok, key='ep-r9-o1-toctou',
            )
        finally:
            self.harness.backend._endpoint = orig_ep_call
        self.assertTrue(revoked_under_lock[0])
        self.assertEqual(r_o1.status, 403, f'endpoint under-lock verified_web_authority did not refuse: {r_o1.data}')

        # Part A2 (Opus O1 direct guard): an endpoint configured with authority_config receiving
        # action='waiting' args=['snooze', ...] with no authority descriptor passes pre-lock
        # block_mismatch_denial and run_guarded(require_authority=False); ONLY endpoint.py:3471
        # verified_web_authority(..., CAP_COORDINATE, name) refuses it with 403!
        r_o1_no_auth = rb.endpoint.execute(self.root, {
            'project': self.pid,
            'actor': 'lane-r9',
            'action': 'waiting',
            'args': ['snooze', task_id, '--until', future1, '--reason', 'no-authority escalation'],
        }, authority_config=auth_cfg, require_authority=False)
        self.assertEqual(r_o1_no_auth['returncode'], 2, r_o1_no_auth)
        self.assertEqual(r_o1_no_auth.get('snooze_status'), 403, r_o1_no_auth)

        # Part B (MUST 2 over real EndpointBackend -> real endpoint.py -> real bd):
        # Make .wait-snoozes/ read-only (0500) so real bd comments add succeeds and journal write fails -> 503
        # with comment_id; then restore 0700 and retry with same Idempotency-Key (no request_id in body).
        if hasattr(os, 'geteuid') and os.geteuid() != 0:
            jdir = self.project / wait_snooze.JOURNAL_DIR
            jdir.mkdir(mode=0o700, exist_ok=True)
            os.chmod(jdir, 0o500)
            try:
                r503 = self.harness.request(
                    'POST', f'/v1/projects/{self.pid}/waiting/snooze',
                    {'task': task_id, 'episode_id': ep_id, 'until': future1, 'reason': 'Endpoint 503 hold'},
                    token=coord_tok, key='ep-r9-503-idem-1',
                )
            finally:
                os.chmod(jdir, 0o700)
            self.assertEqual(r503.status, 503, r503.data)
            cid = ((r503.data.get('error') or {}).get('detail') or {}).get('comment_id')
            self.assertTrue(cid, f'EndpointBackend 503 dropped comment_id: {r503.data}')

            # Retry with the EXACT SAME Idempotency-Key -> 201 reconciled, single audit comment, snooze_count=1!
            r_rec = self.harness.request(
                'POST', f'/v1/projects/{self.pid}/waiting/snooze',
                {'task': task_id, 'episode_id': ep_id, 'until': future1, 'reason': 'Endpoint 503 hold'},
                token=coord_tok, key='ep-r9-503-idem-1',
            )
            self.assertEqual(r_rec.status, 201, r_rec.data)
            self.assertTrue(r_rec.data.get('reconciled'), r_rec.data)
            self.assertEqual(r_rec.data.get('comment_id'), cid)
            self.assertEqual(r_rec.data.get('snooze_count'), 1)

            # Verify real bd has ONLY ONE wait-snooze-v1 audit comment on this task!
            rows_after = self.r.export_rows()
            trow = next(r for r in rows_after if str(r.get('id')) == task_id)
            audit_cs = [
                c for c in (trow.get('comments') or [])
                if isinstance(c.get('text'), str) and c['text'].startswith('Kind: wait-snooze-v1\n')
            ]
            self.assertEqual(len(audit_cs), 1, f'expected 1 audit comment after retry, got {len(audit_cs)}')

            # Genuine 2nd renewal succeeds (snooze_count=2), 3rd refused 409!
            r2 = self.harness.request(
                'POST', f'/v1/projects/{self.pid}/waiting/snooze',
                {'task': task_id, 'episode_id': ep_id, 'until': future2, 'reason': 'Endpoint 2nd hold'},
                token=coord_tok, key='ep-r9-503-idem-2',
            )
            self.assertEqual(r2.status, 201, r2.data)
            self.assertEqual(r2.data.get('snooze_count'), 2)

            r3 = self.harness.request(
                'POST', f'/v1/projects/{self.pid}/waiting/snooze',
                {'task': task_id, 'episode_id': ep_id, 'until': future3, 'reason': 'Endpoint 3rd hold'},
                token=coord_tok, key='ep-r9-503-idem-3',
            )
            self.assertEqual(r3.status, 409, r3.data)


if __name__ == '__main__':
    unittest.main()
