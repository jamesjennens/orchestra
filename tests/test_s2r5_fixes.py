"""Fail-first pins for kittrial-5bb.650.4 Slice 2 r5 review (01a26f82-fc9d): M1-M6, S1-S2."""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import agent_scores  # noqa: E402
import briefing  # noqa: E402
try:
    import endpoint  # noqa: E402
except ImportError:                                   # fcntl: the endpoint is POSIX only
    endpoint = None
import http_auth  # noqa: E402
import recovery  # noqa: E402
import review_workflow  # noqa: E402
import work  # noqa: E402
import test_http_agent_scores as http_scores  # noqa: E402
from test_agent_scores import NOW, assessment_comment, contrib_payload, iso, review_comment, task_row  # noqa: E402
from test_void_validity_669 import (  # noqa: E402
    AGENT, ASSESSOR, ASSESSED, BUILDER, COORD, CREDENTIAL, PROJECT, T0, VOIDED,
    Recorder, agent_evidence, assessed_row, operator_void_comment, operator_void_payload,
    registry, stored_void, totals, void_payload,
)


@http_scores.POSIX
class M1BriefKeyProjectsTests(unittest.TestCase):
    """M1: endpoint brief passes key_projects to lanes_scope_for and derives own_actors for principal keys."""

    def test_m1_project_only_key_brief_only_own_lane_and_principal_key_gets_all_its_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'deployment.private.json').write_text('{"password": "test-password"}', encoding='utf-8')
            proj = root / 'projects' / 'proj'
            proj.mkdir(parents=True)
            (proj / '.beads').mkdir()
            (proj / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            from test_key_principals import write_registry
            write_registry(proj, owners={'worker-a': 'lane:alice', 'worker-a2': 'lane:alice', 'worker-b': 'lane:bob'})
            rows = [
                task_row('t-1', assignee='worker-b', status='open', comments=[
                    review_comment('c-1', 'worker-b', T0, contrib_payload('t-1', 'op-1')),
                ]),
                task_row('t-2', assignee='worker-a2', status='open', comments=[
                    review_comment('c-2', 'worker-a2', T0, contrib_payload('t-2', 'op-2')),
                    review_comment('c-3', 'worker-b', T0 + timedelta(minutes=5), {
                        'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'op-3',
                        'task': 't-2', 'previous': 'c-2', 'contribution': 'c-2',
                        'items': [{'id': 'i1', 'text': 'fix it'}],
                    }),
                ]),
            ]
            warm_report = agent_scores.compute_scores(rows, now=NOW, days=30)

            def fake_run(argv, env=None):
                if 'export' in argv:
                    return subprocess.CompletedProcess(argv, 0, ''.join(json.dumps(r) + '\n' for r in rows), '')
                return subprocess.CompletedProcess(argv, 0, '', '')

            with mock.patch.object(endpoint.native, 'run', side_effect=fake_run), \
                 mock.patch.object(agent_scores, 'read_warm_project_scores', return_value=warm_report):
                # 1. Project-only SSH key (key_projects set, key_principal=None):
                #    worker-a asking for brief on worker-b's task MUST NOT see worker-b's score.
                res = endpoint.execute(
                    root, {'project': 'proj', 'actor': 'worker-a', 'action': 'brief', 'args': ['t-1', '--json']},
                    key_projects=frozenset({'proj'}), key_principal=None,
                )
                self.assertEqual(0, res['returncode'], res.get('stderr'))
                data = json.loads(res['stdout'])
                self.assertNotIn('assignee_score', data,
                                 'project-only key leaked another lane score via host-wide scope')

                # 2. Principal-bound SSH key (p-alice owns worker-a & worker-a2, NOT worker-b):
                #    worker-a asking for brief on t-2 (assignee=worker-a2, reviewer=worker-b)
                #    MUST see worker-a2's assignee_score and MUST NOT see worker-b's reviewer_score.
                res2 = endpoint.execute(
                    root, {'project': 'proj', 'actor': 'worker-a', 'action': 'brief', 'args': ['t-2', '--json']},
                    key_projects=frozenset({'proj'}), key_principal='lane:alice',
                )
                self.assertEqual(0, res2['returncode'], res2.get('stderr'))
                data2 = json.loads(res2['stdout'])
                self.assertIn('assignee_score', data2,
                              'principal-bound key should see its own sibling lane worker-a2')
                self.assertNotIn('reviewer_score', data2,
                                 'principal-bound key must not see another principal lane worker-b')


@http_scores.POSIX
class M2OperatorEvidenceUnverifiedTests(unittest.TestCase):
    """M2: a project-only SSH key whose actor names a listed operator writes no operator-evidenced void."""

    def test_m2_project_only_key_naming_operator_cannot_write_operator_evidenced_void(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'deployment.private.json').write_text('{"password": "test-password"}', encoding='utf-8')
            proj = root / 'projects' / 'proj'
            proj.mkdir(parents=True)
            (proj / '.beads').mkdir()
            (proj / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            rows = [assessed_row('t-669', builder=BUILDER, assessor=ASSESSOR, at=T0)]
            written = []

            def fake_run(argv, env=None):
                if 'export' in argv:
                    return subprocess.CompletedProcess(argv, 0, ''.join(json.dumps(r) + '\n' for r in rows), '')
                if 'comments' in argv and 'add' in argv:
                    written.append(argv)
                    return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'c-new', 'created_at': iso(NOW)}), '')
                return subprocess.CompletedProcess(argv, 0, '', '')

            payload = void_payload('t-669', 't-669-assess', operation='void-m2')
            req = {
                'project': 'proj',
                'actor': 'op-1',
                'action': 'scores',
                'args': ['void', 't-669', '@attachment:void.json'],
                'attachments': {'void.json': {'flag': '--file', 'text': json.dumps(payload)}},
            }
            with mock.patch.object(endpoint, 'configured_operators', return_value=['op-1']), \
                 mock.patch.object(endpoint.native, 'run', side_effect=fake_run):
                with self.assertRaises(agent_scores.ScorePermissionError):
                    endpoint.execute(
                        root, req,
                        key_projects=frozenset({'proj'}), key_principal=None,
                    )
            self.assertEqual([], written, 'no operator-evidenced void may be written')


class M3OwnVoidCompromiseTests(unittest.TestCase):
    """M3: credential-authored own-assessor void records provenance, is listed after compromise, and un-void restores."""

    def test_m3_own_assessor_credential_void_after_compromise_is_listed_and_unvoid_restores_assessment(self):
        # Agent assesses builder's delivery, then voids its OWN assessment using its credential.
        compromised = T0 + timedelta(hours=1)
        voided_at = T0 + timedelta(hours=2)
        rows = [assessed_row('t-669', builder=BUILDER, assessor=AGENT, at=T0)]
        run = Recorder(rows, AGENT)
        # Credential provenance on own-assessor void (even without CAP_COORDINATE).
        cred_prov = agent_scores.void_authority('agent-self', AGENT, credential_id=CREDENTIAL,
                                                project=PROJECT, at=voided_at)
        agent_scores.execute_void(rows, 't-669', AGENT, void_payload('t-669', 't-669-assess'), run,
                                  coordinators=set(), authority=cred_prov)
        stored = json.loads(run.written[0][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
        self.assertIn('authority', stored, 'own-assessor credential void must store credential provenance')
        self.assertEqual(CREDENTIAL, stored['authority']['credential_id'])
        # Listed under compromise:
        state = registry(compromised)
        report = agent_scores.compute_scores(rows, now=NOW, days=30, authority_state=state)
        self.assertEqual(1, len(report['listed_voids']), 'own-assessor void after cutoff must be listed')
        self.assertEqual(VOIDED, totals(report))
        # Operator un-void MUST restore the assessment even though the void was by the assessor itself:
        void_cid = rows[0]['comments'][-1]['id']
        void_text = rows[0]['comments'][-1]['text']
        op_payload = operator_void_payload(void_cid, void_text, operator='op-1', task='t-669')
        rows[0]['comments'].append(operator_void_comment('ov-m3', op_payload, author='op-1', at=NOW))
        restored = agent_scores.compute_scores(rows, now=NOW, days=30, authority_state=state, operators=['op-1'])
        self.assertEqual(ASSESSED, totals(restored), 'operator un-void must restore own-assessor voided assessment')
        self.assertTrue(restored['listed_voids'][0]['reversed'])


class M4CutoffPrecisionTests(unittest.TestCase):
    """M4: subsecond precision preserved, strict '>' for 'after', and raw event clock on work.execute."""

    def test_m4_subsecond_compromise_cutoff_strict_after_and_raw_event_clock(self):
        base = datetime(2026, 12, 12, 13, 0, 0, tzinfo=timezone.utc)
        cutoff = base.replace(microsecond=200000)      # 13:00:00.200000Z
        after = base.replace(microsecond=600000)       # 13:00:00.600000Z
        # 1. void_authority preserves subseconds:
        ev_after = agent_scores.void_authority('agent-grant', AGENT, credential_id=CREDENTIAL,
                                               project=PROJECT, at=after)
        self.assertEqual(after, agent_scores.moment(ev_after['time']),
                         'void_authority must not truncate subseconds: %r' % (ev_after['time'],))
        # 2. Strict '>' on compromise cutoff:
        #    13:00:00.600Z > 13:00:00.200Z -> listed
        rows_after = [assessed_row()]
        rows_after[0]['comments'].append(stored_void('v-after', AGENT, after,
                                                     void_payload('t-669', 't-669-assess'), ev_after))
        rep_after = agent_scores.compute_scores(rows_after, now=NOW, days=30,
                                                authority_state=registry(cutoff.strftime('%Y-%m-%dT%H:%M:%S.%fZ')))
        self.assertEqual(1, len(rep_after['listed_voids']), 'void 400ms after cutoff must be listed')
        #    13:00:00.200Z == 13:00:00.200Z -> NOT listed (strict >)
        ev_equal = agent_scores.void_authority('agent-grant', AGENT, credential_id=CREDENTIAL,
                                               project=PROJECT, at=cutoff)
        rows_equal = [assessed_row()]
        rows_equal[0]['comments'].append(stored_void('v-equal', AGENT, cutoff,
                                                     void_payload('t-669', 't-669-assess'), ev_equal))
        rep_equal = agent_scores.compute_scores(rows_equal, now=NOW, days=30,
                                                authority_state=registry(cutoff.strftime('%Y-%m-%dT%H:%M:%S.%fZ')))
        self.assertEqual([], rep_equal['listed_voids'], 'void at exact cutoff time must NOT be listed (strict >)')
        # 3. work.execute uses raw clock (not judged/expiry clock) for void evidence time:
        rows_w = [assessed_row()]
        run = Recorder(rows_w, COORD)
        judged_ts = (base - timedelta(seconds=30)).timestamp()
        raw_ts = after.timestamp()
        payload = void_payload('t-669', 't-669-assess', operation='void-m4-clock')
        work.execute(
            Path('/tmp/' + PROJECT), COORD, 'scores', ['void', 't-669', '@attachment:v.json'],
            {'v.json': {'flag': '--file', 'text': json.dumps(payload)}}, run,
            coordinate_standing={'kind': 'role', 'holder': COORD, 'credential_id': None},
            authority_clock=(judged_ts, raw_ts),
        )
        stored = json.loads(run.written[0][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
        self.assertEqual(after, agent_scores.moment(stored['authority']['time']),
                         'work.execute must record raw event time, not judged/expiry clock')


class M6BriefByteCapTests(unittest.TestCase):
    """M6: brief byte cap measures actual serialized UTF-8 bytes (CLI indent=2 + \\n, HTTP wire + generated_at)."""

    def test_m6_cli_json_brief_respects_cap_with_indent_and_newline(self):
        rows = [task_row('t-cap', assignee='alice', status='open', comments=[
            review_comment('c-1', 'alice', T0, contrib_payload('t-cap', 'op-1')),
        ])]
        warm = agent_scores.compute_scores(rows, now=NOW, days=30)
        # Patch BRIEF_SCORE_SIZE_CAP right between compact JSON size and indent=2 + '\n' size
        # so the bug (measuring compact JSON) attaches scores while real CLI JSON exceeds the cap.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / 'proj'
            proj.mkdir()

            def run(argv):
                if argv == ['export', '--all']:
                    return ''.join(json.dumps(r) + '\n' for r in rows)
                return ''

            with mock.patch.object(agent_scores, 'read_warm_project_scores', return_value=warm):
                uncapped = briefing.execute(root, proj, 'proj', 'alice', 'brief', ['t-cap', '--json'],
                                            {}, run, score_scope='all')
                cap = len(uncapped.encode('utf-8')) - 1
                with mock.patch.object(briefing, 'BRIEF_SCORE_SIZE_CAP', cap):
                    out = briefing.execute(root, proj, 'proj', 'alice', 'brief', ['t-cap', '--json'],
                                           {}, run, score_scope='all')
        data = json.loads(out)
        # If any score key was attached, the actual emitted CLI JSON bytes MUST be < cap.
        if any(k in data for k in ('score_state', 'assignee_score', 'reviewer_score')):
            self.assertLess(len(out.encode('utf-8')), cap,
                            'CLI JSON with score keys exceeded cap (%d): %d bytes' % (cap, len(out.encode('utf-8'))))


@http_scores.without_inherited_tests
class M6AndS2HttpBriefTests(http_scores.BriefAndRosterScoresTests):
    """M6 HTTP wire cap (including generated_at + \\n) and S2 mid-read promotion own-set intersection."""

    def test_m6_http_brief_wire_bytes_including_generated_at_stay_under_cap(self):
        self.request_changes_from_blairs_agent('op-s2-m6-0001')
        self.warm()
        full_resp = self.brief(self.alex, self.t1)
        wire_full = (json.dumps(full_resp.data, ensure_ascii=False) + '\n').encode('utf-8')
        # Set cap to wire_full - 1: with generated_at + \n, all 3 score keys cannot fit.
        cap = len(wire_full) - 1
        with mock.patch.object(briefing, 'BRIEF_SCORE_SIZE_CAP', cap):
            capped = self.brief(self.alex, self.t1)
        wire_capped = (json.dumps(capped.data, ensure_ascii=False) + '\n').encode('utf-8')
        if any(k in capped.data for k in ('score_state', 'assignee_score', 'reviewer_score')):
            self.assertLess(len(wire_capped), cap,
                            'HTTP brief wire bytes (%d) with generated_at exceeded cap (%d)' % (len(wire_capped), cap))

    def test_s2_mid_read_own_set_growth_does_not_widen_brief_started_under_own(self):
        # blair (contributor: 'own') reads brief on t2 (assignee=b_actor, reviewer=a_actor).
        # Mid-read, a_id is transferred to blair so post-read own_actors includes a_actor.
        # Because the read started under 'own' without a_actor, reviewer_score MUST stay out.
        res = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (self.alpha, self.t2), {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'op-s2-grow-0001',
            'previous': self.c2, 'contribution': self.c2,
            'summary': 'One blocking item.',
            'items': [{'id': 'i-1', 'severity': 'blocking', 'text': 'Fix it.'}],
        }, token=self.a_secret, key='op-s2-grow-0001')
        self.assertEqual(201, res.status, res.data)
        self.warm()
        real_warm = self.backend.warm_scores_read

        def warm_and_grow(project_id, *args, **kwargs):
            result = real_warm(project_id, *args, **kwargs)
            if project_id == self.alpha:
                self._mutate(lambda: self.service.state['agents'][self.a_id].__setitem__('owner', self.blair_id))
            return result

        with mock.patch.object(self.backend, 'warm_scores_read', side_effect=warm_and_grow):
            resp = self.brief(self.blair, self.t2)
        self.assertEqual(200, resp.status, resp.data)
        self.assertEqual('warm', resp.data['score_state'])
        self.assertNotIn('reviewer_score', resp.data,
                         'own_actors growing mid-read must not widen a brief started under own scope')

    def test_o_s1_roster_degrades_on_scores_read_failure_and_budget(self):
        # Opus S-1: a failed scores read (uncertain 503) or budget exhaustion must degrade
        # assignment-roster?include_scores=true to 200 with score_summary: None and scores_unavailable,
        # never 503 (which breaks the web assignment picker).
        from http_service import HttpError
        with mock.patch.object(self.backend, 'scores_read',
                               side_effect=HttpError(503, 'uncertain', 'Canonical endpoint failed')):
            resp = self.roster(self.alex, '?include_scores=true')
        self.assertEqual(200, resp.status, resp.data)
        self.assertEqual('read_failed', resp.data.get('scores_unavailable'))
        self.assertTrue(resp.data['items'])
        for item in resp.data['items']:
            self.assertIsNone(item['score_summary'])
        with mock.patch.object(self.backend, 'scores_read',
                               side_effect=agent_scores.ScoresBudgetExceeded('over budget')):
            resp2 = self.roster(self.alex, '?include_scores=true')
        self.assertEqual(200, resp2.status, resp2.data)
        self.assertEqual('budget_exceeded', resp2.data.get('scores_unavailable'))
        for item in resp2.data['items']:
            self.assertIsNone(item['score_summary'])


class S1AndS2UnitTests(unittest.TestCase):
    """S1: compact_lane_summary indexed scan count; S2: lane_scoreable normalizes own_actors."""

    def test_s1_indexed_lane_summaries_avoid_quadratic_scans(self):
        # 1000 rows in by_lane / by_lane_model, 100 candidates queried.
        class CountingList(list):
            def __init__(self, items):
                super().__init__(items)
                self.visits = 0

            def __iter__(self):
                for item in super().__iter__():
                    self.visits += 1
                    yield item

        by_lane = CountingList([
            {'actor': 'lane-%04d' % i, 'rounds': {'total_rounds': 1},
             'builder_findings': {'blocking_received': 0},
             'honest_totals': {'claims_held': 1, 'claims_did_not_match': 0},
             'turnaround': {}, 'stalls': {}}
            for i in range(1000)
        ])
        by_lane_model = CountingList([
            {'actor': 'lane-%04d' % i, 'model': 'm1', 'rounds': {'total_rounds': 1},
             'reviewer_findings': {'reviews_completed': 0}}
            for i in range(1000)
        ])
        report = {'by_lane': by_lane, 'by_lane_model': by_lane_model}
        index = agent_scores.index_lane_summaries(report)
        for i in range(900, 1000):
            s = agent_scores.compact_lane_summary(report, 'lane-%04d' % i, index=index)
            self.assertIsNotNone(s)
        self.assertLessEqual(by_lane.visits, 1000)
        self.assertLessEqual(by_lane_model.visits, 1000)

    def test_s2_lane_scoreable_normalizes_own_actors(self):
        # Raw labelled actor in own_actors must match another label of the same account.
        self.assertTrue(briefing.lane_scoreable(
            'usr_00000000000000a1/worker1', 'own', {'usr_00000000000000a1/worker2'},
        ))


class OpusS2UnitPins(unittest.TestCase):
    """Opus S-2 mutant-killing pins: MC8, MW1, MF1, ME4."""

    def test_mc8_operators_in_cache_digest(self):
        # Changing configured operators must change both _context_key and memory_signature.
        rows = [assessed_row()]
        state = registry(T0 + timedelta(hours=1))
        k1 = agent_scores._context_key(state, [], [], 'proj', ['op-1'])
        k2 = agent_scores._context_key(state, [], [], 'proj', ['op-2'])
        self.assertNotEqual(k1, k2)
        s1 = agent_scores.memory_signature(rows, state, [], [], 'proj', ['op-1'])
        s2 = agent_scores.memory_signature(rows, state, [], [], 'proj', ['op-2'])
        self.assertNotEqual(s1, s2)

    def test_mw1_warm_read_returns_none_when_cache_pin_unsupported(self):
        import read_cache
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / 'proj'
            proj.mkdir()
            rows = [assessed_row()]
            with mock.patch.object(read_cache, 'project_generation', return_value='g' * 32):
                # A VALID warm payload is planted by name on every platform: no pin probe, no descriptor
                # held. Where the directory cannot be pinned the warm read must answer None; it must not
                # fall back to reading the cache file by path.
                result = agent_scores.compute_scores(rows, now=NOW, days=30)
                payload = agent_scores._cache_bytes(result, 'g' * 32, 30)
                cache_dir = proj / read_cache.CACHE_DIR
                cache_dir.mkdir(mode=0o700)
                (cache_dir / agent_scores.CACHE_FILE).write_bytes(payload)
                if read_cache._dir_fds():
                    # The planted payload is a real warm entry: where the directory can be pinned, it answers.
                    self.assertIsNotNone(agent_scores.read_warm_project_scores(root, proj, days=30, now=NOW))
                with mock.patch.object(read_cache, 'pin_cache_directory', return_value=(None, 'unsupported')):
                    self.assertIsNone(agent_scores.read_warm_project_scores(root, proj, days=30, now=NOW))

    def test_mf1_cli_scores_void_file_rejects_caller_sent_authority(self):
        rows = [assessed_row()]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / 'proj'
            proj.mkdir()
            payload = dict(void_payload('t-669', 't-669-assess'),
                           authority={'kind': 'operator', 'holder': 'op-1', 'at': '2026-12-06T02:00:00Z'})
            f = root / 'void.json'
            f.write_text(json.dumps(payload), encoding='utf-8')

            def run(argv):
                if argv == ['export', '--all']:
                    return ''.join(json.dumps(r) + '\n' for r in rows)
                return ''

            with self.assertRaises(ValueError) as ctx:
                work.execute(
                    proj, 'alice', 'scores', ['void', 't-669', '@attachment:a1'],
                    {'a1': {'flag': '--file', 'text': json.dumps(payload)}}, run,
                )
            self.assertIn('invalid score void fields', str(ctx.exception).lower())

    def test_me4_older_compromised_key_stays_shown_when_newer_key_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = http_auth.Service(http_auth.Store(Path(tmp) / 'state.json'))
            now = svc._expiry_now()
            keep = http_auth.AGENT_DEAD_CREDENTIALS_KEPT
            agent = {'id': 'ag-1', 'owner': 'u-1', 'projects': ['proj']}
            def _cred(cid, created, revoked, **extra):
                return dict({
                    'id': cid, 'agent_id': 'ag-1', 'user_id': 'u-1', 'project_id': None,
                    'label': cid, 'prefix': 'orch_test', 'scopes': ['read'],
                    'revoked': revoked, 'created_at': created, 'expires_at': now + 3600,
                }, **extra)

            old_comp = _cred('crd_old_comp', now - 10000, True, compromised_at='2026-12-06T01:00:00Z')
            newer_dead = [_cred(f'crd_dead_{i}', now - 5000 + i * 10, True) for i in range(keep + 3)]
            active = _cred('crd_active', now - 10, False)
            shown = svc._agent_credentials_shown(agent, moment=now, credentials=[old_comp] + newer_dead + [active])
            shown_ids = [v['id'] for v in shown]
            self.assertIn('crd_old_comp', shown_ids)
            self.assertIn('crd_active', shown_ids)


@http_scores.without_inherited_tests
class OpusS2HttpPins(http_scores.BriefAndRosterScoresTests):
    """Opus S-2 MC5: /v1/scores and /v1/agents/{aid}/scores include listed_voids narrowed by scope."""

    def test_mc5_cross_project_and_agent_scores_include_listed_voids_narrowed_by_scope(self):
        # Blair records an assessment on t1; Alex's agent a_id gets coordinator grant, voids it, then a_cred is compromised.
        assess_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'op-mc5-assess',
            'subject_actor': self.a_actor, 'subject_comment_id': self.c1, 'subject_role': 'builder',
            'claims_held': 2, 'claims_refuted': 0,
        }, token=self.blair, key='op-mc5-assess')
        self.assertEqual(201, assess_res.status, assess_res.data)
        grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.alpha, self.a_id),
                             {}, token=self.alex)
        self.assertEqual(200, grant.status, grant.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        assess_cid = [c['id'] for c in t1_row['comments'] if 'score-assessment-v1' in c.get('text', '')][0]
        void_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-mc5-void',
            'target_comment_id': assess_cid, 'reason': 'Compromised void for MC5',
        }, token=self.a_secret, key='op-mc5-void')
        self.assertEqual(201, void_res.status, void_res.data)
        compromised_at = datetime.fromtimestamp(self.service._now() - 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        a_cred_id = next(cid for cid, c in self.service.state['credentials'].items() if c.get('agent_id') == self.a_id)
        self._mutate(lambda: self.service.state['credentials'][a_cred_id].update({
            'revoked': True, 'compromised_at': compromised_at,
        }))
        # Cross-project /v1/scores: alex ('all') sees the listed void; blair ('own') does not.
        all_cross = self.request('GET', '/v1/scores?days=30', token=self.alex)
        self.assertEqual(200, all_cross.status, all_cross.data)
        self.assertTrue(all_cross.data.get('listed_voids'), all_cross.data)
        own_cross = self.request('GET', '/v1/scores?days=30', token=self.blair)
        self.assertEqual(200, own_cross.status, own_cross.data)
        self.assertEqual([], own_cross.data.get('listed_voids'))
        # Per-agent /v1/agents/{aid}/scores: alex sees a_id's listed void.
        agent_rep = self.request('GET', '/v1/agents/%s/scores?days=30' % self.a_id, token=self.alex)
        self.assertEqual(200, agent_rep.status, agent_rep.data)
        self.assertTrue(agent_rep.data.get('listed_voids'), agent_rep.data)


@http_scores.without_inherited_tests
class OpusS2EndpointPins(http_scores.BriefWarmReadOnTheEndpointBackend):
    """Opus S-2 MA3 and MH2 on the endpoint backend."""

    @http_scores.POSIX
    def test_ma3_endpoint_agent_void_stores_agent_grant_and_lists_after_compromise(self):
        aid, actor, tid, target = self._pp()
        # Grant coordinator to aid in PP and issue a credential.
        grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.PP, aid),
                             {}, token=self.alex)
        self.assertEqual(200, grant.status, grant.data)
        cred = self.request('POST', '/v1/agents/%s/credentials' % aid, {}, token=self.alex)
        self.assertEqual(201, cred.status, cred.data)
        secret = cred.data['credential']['secret']
        cred_id = cred.data['credential']['id']
        with self.service.store.lock:
            self.service.state['credentials'][cred_id]['actor_rows_checked'] = True
        _requests, tracker = self._endpoint_stack(self.backend._score_rows(self.PP))
        res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.PP, tid), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-ma3-void',
            'target_comment_id': target, 'reason': 'MA3 void',
        }, token=secret, key='op-ma3-void')
        self.assertEqual(201, res.status, res.data)
        stored = next(json.loads(c['text'][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
                      for row in tracker.rows for c in row['comments'] if c['id'] == res.data['comment_id'])
        auth = stored.get('authority') or {}
        self.assertEqual(('agent-grant', aid, cred_id, self.PP),
                         (auth.get('kind'), auth.get('holder'), auth.get('credential_id'), auth.get('project')))
        # Compromise credential before the void and verify it is listed in /v1/projects/PP/scores.
        compromised_at = datetime.fromtimestamp(self.service._now() - 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.service.store.lock:
            self.service.state['credentials'][cred_id].update({
                'revoked': True, 'compromised_at': compromised_at,
            })
            self.service.store.save()
        rep = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.alex)
        self.assertEqual(200, rep.status, rep.data)
        self.assertEqual([res.data['comment_id']],
                         [item['void_comment_id'] for item in rep.data.get('listed_voids', [])])

    @http_scores.POSIX
    def test_mh2_endpoint_brief_warm_read_tracks_configured_operators(self):
        import admin
        import read_cache
        import review_workflow
        from requirements import canonical_bytes
        aid, actor, tid, _target = self._pp()
        delivery = dict(schema_version=1, operation='contribute', operation_id='op-mh2-deliv', task=tid,
                        previous=None, supersedes=None, commit=http_scores.COMMIT, base_commit=http_scores.BASE,
                        repository='ssh://git/example',
                        delivery=dict(kind='bundle', path='server:/rev.bundle', sha256='c' * 64),
                        summary='Delivered in PP')
        tracker_rows = [dict(id=tid, title='MH2', issue_type='task', status='in_progress',
                             assignee=actor, labels=[], created_by=self.alex_id, created_at='2026-12-05T00:00:00Z',
                             comments=[dict(id='pp-deliv', author=actor, created_at='2026-12-06T00:00:00Z',
                                            text=review_workflow.PREFIX + canonical_bytes(delivery).decode())])]
        _requests, tracker = self._endpoint_stack(tracker_rows)
        tracker.row = dict(tracker_rows[0])
        handler = self.httpd.RequestHandlerClass
        dep_file = Path(handler.backend.root) / 'deployment.private.json'
        patcher = mock.patch.object(read_cache, 'project_generation', return_value='b' * 32)
        patcher.start()
        self.addCleanup(patcher.stop)
        dep_file.write_text(json.dumps({'password': 'test-password', 'operators': ['op-1']}), encoding='utf-8')
        scores = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.alex)
        self.assertEqual(200, scores.status, scores.data)
        warm = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid), token=self.alex)
        self.assertEqual(200, warm.status, warm.data)
        self.assertEqual('warm', warm.data['score_state'])
        dep_file.write_text(json.dumps({'password': 'test-password', 'operators': ['op-2']}), encoding='utf-8')
        cold = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid), token=self.alex)
        self.assertEqual(200, cold.status, cold.data)
        self.assertEqual('cold', cold.data['score_state'])


@http_scores.without_inherited_tests
class R7RosterDegradedAuthorityTests(http_scores.BriefAndRosterScoresTests):
    """s2r6-s1-roster-final-check: degraded _attach_roster_scores runs the same final authority check."""

    def test_s2r6_s1_roster_degraded_returns_403_when_access_lost_during_failed_read(self):
        # Grant blair coordinator so blair can enter assignment-roster, then revoke it during scores_read.
        self._mutate(lambda: self.service.state['memberships'][self.alpha].update({self.blair_id: 'coordinator'}))

        def fail_and_revoke(*args, **kwargs):
            with self.service.store.lock:
                self.service.state['memberships'][self.alpha][self.blair_id] = 'contributor'
            raise agent_scores.ScoresBudgetExceeded('budget exceeded during test')

        with mock.patch.object(self.backend, 'scores_read', side_effect=fail_and_revoke):
            res = self.request('GET', '/v1/projects/%s/assignment-roster?include_scores=true' % self.alpha,
                               token=self.blair)
        self.assertEqual(403, res.status, res.data)

    def test_s2r6_s1_roster_degraded_returns_200_with_scores_unavailable_when_access_kept(self):
        with mock.patch.object(self.backend, 'scores_read',
                               side_effect=agent_scores.ScoresBudgetExceeded('budget exceeded')):
            res = self.request('GET', '/v1/projects/%s/assignment-roster?include_scores=true' % self.alpha,
                               token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual('budget_exceeded', res.data.get('scores_unavailable'))
        self.assertTrue(all(item.get('score_summary') is None for item in res.data.get('items', [])))

    def test_t8_roster_read_failed_returns_403_when_access_lost(self):
        # The failed-read outcome takes the same final authority check as the over-budget one: access lost
        # during a FAILED scores_read (HttpError) answers 403, never a 200 `read_failed` roster.
        from http_service import HttpError
        self._mutate(lambda: self.service.state['memberships'][self.alpha].update({self.blair_id: 'coordinator'}))

        def fail_and_revoke(*args, **kwargs):
            with self.service.store.lock:
                self.service.state['memberships'][self.alpha][self.blair_id] = 'contributor'
            raise HttpError(503, 'uncertain', 'the canonical read failed during test')

        with mock.patch.object(self.backend, 'scores_read', side_effect=fail_and_revoke):
            res = self.request('GET', '/v1/projects/%s/assignment-roster?include_scores=true' % self.alpha,
                               token=self.blair)
        self.assertEqual(403, res.status, res.data)


@http_scores.without_inherited_tests
class R7BackendMutantPinsTests(http_scores.BriefAndRosterScoresTests):
    """s2r6-s3-pins-through-backends: N1, N3c, N11/N11b, N14, N13/N13b through real routes."""

    def test_n1_inprocess_own_void_stores_agent_self_and_lists_after_compromise(self):
        # Non-coordinator agent b_id records an assessment on t1 (authored by a_actor) and voids its OWN assessment.
        assess = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'op-n1-assess',
            'subject_actor': self.a_actor, 'subject_comment_id': self.c1, 'subject_role': 'builder',
            'claims_held': 1, 'claims_refuted': 0,
        }, token=self.b_secret, key='op-n1-assess')
        self.assertEqual(201, assess.status, assess.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        assess_cid = [c['id'] for c in t1_row['comments'] if 'op-n1-assess' in c.get('text', '')][0]
        void_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-n1-void',
            'target_comment_id': assess_cid, 'reason': 'Own void by non-coordinator agent',
        }, token=self.b_secret, key='op-n1-void')
        self.assertEqual(201, void_res.status, void_res.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        void_c = [c for c in t1_row['comments'] if 'op-n1-void' in c.get('text', '')][0]
        _kind, parsed = agent_scores._classify(void_c['text'])
        self.assertEqual('agent-self', (parsed.get('authority') or {}).get('kind'), parsed)
        compromised_at = datetime.fromtimestamp(self.service._now() - 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        b_cred_id = next(cid for cid, c in self.service.state['credentials'].items() if c.get('agent_id') == self.b_id)
        self._mutate(lambda: self.service.state['credentials'][b_cred_id].update({
            'revoked': True, 'compromised_at': compromised_at,
        }))
        rep = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=self.alex)
        self.assertEqual(200, rep.status, rep.data)
        self.assertIn(void_c['id'], [v['void_comment_id'] for v in rep.data.get('listed_voids', [])])

    def test_n3c_own_void_with_agent_grant_stores_agent_grant(self):
        # Coordinator-granted agent b_id voids its OWN assessment -> stored authority is agent-grant (not dropped).
        self._mutate(lambda: self.service.state['memberships'][self.alpha].update({self.blair_id: 'coordinator'}))
        grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.alpha, self.b_id),
                             {}, token=self.alex)
        self.assertEqual(200, grant.status, grant.data)
        assess = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'op-n3c-assess',
            'subject_actor': self.a_actor, 'subject_comment_id': self.c1, 'subject_role': 'builder',
            'claims_held': 1, 'claims_refuted': 0,
        }, token=self.b_secret, key='op-n3c-assess')
        self.assertEqual(201, assess.status, assess.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        assess_cid = [c['id'] for c in t1_row['comments'] if 'op-n3c-assess' in c.get('text', '')][0]
        void_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-n3c-void',
            'target_comment_id': assess_cid, 'reason': 'Own void by coordinator-granted agent',
        }, token=self.b_secret, key='op-n3c-void')
        self.assertEqual(201, void_res.status, void_res.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        void_c = [c for c in t1_row['comments'] if 'op-n3c-void' in c.get('text', '')][0]
        _kind, parsed = agent_scores._classify(void_c['text'])
        self.assertEqual('agent-grant', (parsed.get('authority') or {}).get('kind'), parsed)

    def test_n11_inprocess_void_evidence_uses_service_now_with_subsecond(self):
        # Void evidence time must come from service._now() with sub-second precision, not _expiry_now() or whole seconds.
        assess = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'op-n11-assess',
            'subject_actor': self.a_actor, 'subject_comment_id': self.c1, 'subject_role': 'builder',
            'claims_held': 1, 'claims_refuted': 0,
        }, token=self.b_secret, key='op-n11-assess')
        self.assertEqual(201, assess.status, assess.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        assess_cid = [c['id'] for c in t1_row['comments'] if 'op-n11-assess' in c.get('text', '')][0]
        base_now = int(self.service._now())
        with mock.patch.object(self.service, '_now', return_value=base_now + 0.5), \
                mock.patch.object(self.service, '_expiry_now', return_value=float(base_now + 120)):
            void_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
                'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-n11-void',
                'target_comment_id': assess_cid, 'reason': 'Subsecond clock check',
            }, token=self.b_secret, key='op-n11-void')
        self.assertEqual(201, void_res.status, void_res.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        void_c = [c for c in t1_row['comments'] if 'op-n11-void' in c.get('text', '')][0]
        _kind, parsed = agent_scores._classify(void_c['text'])
        ev_time = (parsed.get('authority') or {}).get('time')
        expected = datetime.fromtimestamp(base_now + 0.5, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        self.assertEqual(expected, ev_time)

    def test_n11_agent_grant_void_evidence_uses_service_now_with_subsecond(self):
        # The same clock rule on the agent-grant call: the caller is an agent credential holding the
        # coordinator grant, so this reaches the agent-grant branch of the in-process route (the test
        # above ends in the agent-self fallback). The evidence time is service._now() with sub-second
        # precision, neither _expiry_now() nor whole seconds.
        self._mutate(lambda: self.service.state['memberships'][self.alpha].update({self.blair_id: 'coordinator'}))
        grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.alpha, self.b_id),
                             {}, token=self.alex)
        self.assertEqual(200, grant.status, grant.data)
        assess = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'op-n11g-assess',
            'subject_actor': self.a_actor, 'subject_comment_id': self.c1, 'subject_role': 'builder',
            'claims_held': 1, 'claims_refuted': 0,
        }, token=self.b_secret, key='op-n11g-assess')
        self.assertEqual(201, assess.status, assess.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        assess_cid = [c['id'] for c in t1_row['comments'] if 'op-n11g-assess' in c.get('text', '')][0]
        base_now = int(self.service._now())
        with mock.patch.object(self.service, '_now', return_value=base_now + 0.5), \
                mock.patch.object(self.service, '_expiry_now', return_value=float(base_now + 120)):
            void_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
                'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-n11g-void',
                'target_comment_id': assess_cid, 'reason': 'Subsecond clock check under the coordinator grant',
            }, token=self.b_secret, key='op-n11g-void')
        self.assertEqual(201, void_res.status, void_res.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        void_c = [c for c in t1_row['comments'] if 'op-n11g-void' in c.get('text', '')][0]
        _kind, parsed = agent_scores._classify(void_c['text'])
        authority = parsed.get('authority') or {}
        # The call site is the agent-grant one (not the agent-self fallback the previous test pins).
        self.assertEqual('agent-grant', authority.get('kind'), parsed)
        expected = datetime.fromtimestamp(base_now + 0.5, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        self.assertEqual(expected, authority.get('time'))

    def test_t7_role_void_evidence_uses_service_now_with_subsecond(self):
        # Alex's session (role) voids the assessment of Blair's agent: the role call site too must take its
        # evidence time from service._now() with sub-second precision, under the same patched clocks.
        assess = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'op-t7-assess',
            'subject_actor': self.a_actor, 'subject_comment_id': self.c1, 'subject_role': 'builder',
            'claims_held': 1, 'claims_refuted': 0,
        }, token=self.b_secret, key='op-t7-assess')
        self.assertEqual(201, assess.status, assess.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        assess_cid = [c['id'] for c in t1_row['comments'] if 'op-t7-assess' in c.get('text', '')][0]
        base_now = int(self.service._now())
        with mock.patch.object(self.service, '_now', return_value=base_now + 0.5), \
                mock.patch.object(self.service, '_expiry_now', return_value=float(base_now + 120)):
            void_res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.t1), {
                'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-t7-void',
                'target_comment_id': assess_cid, 'reason': 'Void by the coordinator role session',
            }, token=self.alex, key='op-t7-void')
        self.assertEqual(201, void_res.status, void_res.data)
        rows = self.backend._score_rows(self.alpha)
        t1_row = [r for r in rows if r['id'] == self.t1][0]
        void_c = [c for c in t1_row['comments'] if 'op-t7-void' in c.get('text', '')][0]
        _kind, parsed = agent_scores._classify(void_c['text'])
        authority = parsed.get('authority') or {}
        # The call site is the role one (a person's session holding coordinate), not agent-grant or agent-self.
        self.assertEqual('role', authority.get('kind'), parsed)
        expected = datetime.fromtimestamp(base_now + 0.5, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        self.assertEqual(expected, authority.get('time'))

    def test_n14_roster_passes_summary_index_not_none(self):
        real_compact = agent_scores.compact_lane_summary
        seen_indices = []

        def spy_compact(report, actor, *, index=None):
            seen_indices.append(index)
            return real_compact(report, actor, index=index)

        with mock.patch.object(agent_scores, 'compact_lane_summary', side_effect=spy_compact):
            res = self.request('GET', '/v1/projects/%s/assignment-roster?include_scores=true' % self.alpha,
                               token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertTrue(seen_indices, 'compact_lane_summary was not called')
        self.assertTrue(all(idx is not None for idx in seen_indices), f'Expected non-None index: {seen_indices}')

    def test_n13_m6_trailing_newline_enforced_cli_and_http(self):
        # HTTP N13b: cap == len(wire_full) (which includes trailing '\n') must NOT attach all score keys,
        # because wire_full + '\n' is NOT strictly < cap (kills dropping '+ 1' for '\n' in HTTP measure).
        self.request_changes_from_blairs_agent('op-s2-n13-0001')
        self.warm()
        full_resp = self.brief(self.alex, self.t1)
        wire_full = (json.dumps(full_resp.data, ensure_ascii=False) + '\n').encode('utf-8')
        cap_http = len(wire_full)
        with mock.patch.object(briefing, 'BRIEF_SCORE_SIZE_CAP', cap_http):
            capped = self.brief(self.alex, self.t1)
        wire_capped = (json.dumps(capped.data, ensure_ascii=False) + '\n').encode('utf-8')
        self.assertLess(len(wire_capped), cap_http)
        # CLI N13: cap == len(cli_full) (indent=2 + '\n') must NOT attach all score keys.
        rows = [task_row('t-n13', assignee='alice', status='open', comments=[
            review_comment('c-1', 'alice', T0, contrib_payload('t-n13', 'op-n13')),
        ])]
        warm = agent_scores.compute_scores(rows, now=NOW, days=30)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / 'proj'
            proj.mkdir()
            def run(argv):
                if argv == ['export', '--all']:
                    return ''.join(json.dumps(r) + '\n' for r in rows)
                return ''
            with mock.patch.object(agent_scores, 'read_warm_project_scores', return_value=warm):
                full_cli = briefing.execute(root, proj, 'proj', 'alice', 'brief', ['t-n13', '--json'],
                                            {}, run, score_scope='all')
                cap_cli = len(full_cli.encode('utf-8'))
                with mock.patch.object(briefing, 'BRIEF_SCORE_SIZE_CAP', cap_cli):
                    capped_cli = briefing.execute(root, proj, 'proj', 'alice', 'brief', ['t-n13', '--json'],
                                                  {}, run, score_scope='all')
        self.assertLess(len(capped_cli.encode('utf-8')), cap_cli)


@http_scores.without_inherited_tests
class R7EndpointMutantPinsTests(http_scores.BriefWarmReadOnTheEndpointBackend):
    """s2r6-s3-pins-through-backends: N2 (endpoint.py:2308) through real endpoint.py."""

    @http_scores.POSIX
    def test_n2_endpoint_own_void_stores_agent_self_and_lists_after_compromise(self):
        aid, actor, tid, target = self._pp()
        # Issue a non-coordinator credential for aid; target assessment on tid is authored by actor.
        cred = self.request('POST', '/v1/agents/%s/credentials' % aid, {}, token=self.alex)
        self.assertEqual(201, cred.status, cred.data)
        secret = cred.data['credential']['secret']
        cred_id = cred.data['credential']['id']
        with self.service.store.lock:
            self.service.state['credentials'][cred_id]['actor_rows_checked'] = True
        rows = self.backend._score_rows(self.PP)
        # Make actor the author of the target assessment so this is an own-assessor void without coordinator grant.
        for c in rows[0]['comments']:
            if c['id'] == target:
                c['author'] = actor
        _requests, tracker = self._endpoint_stack(rows)
        res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.PP, tid), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'op-n2-void',
            'target_comment_id': target, 'reason': 'Endpoint own-assessor void',
        }, token=secret, key='op-n2-void')
        self.assertEqual(201, res.status, res.data)
        void_c = [c for c in tracker.rows[0]['comments'] if 'op-n2-void' in c.get('text', '')][0]
        _kind, parsed = agent_scores._classify(void_c['text'])
        self.assertEqual('agent-self', (parsed.get('authority') or {}).get('kind'), parsed)
        compromised_at = datetime.fromtimestamp(self.service._now() - 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.service.store.lock:
            self.service.state['credentials'][cred_id].update({
                'revoked': True, 'compromised_at': compromised_at,
            })
            self.service.store.save()
        rep = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.alex)
        self.assertEqual(200, rep.status, rep.data)
        self.assertEqual([res.data['comment_id']],
                         [item['void_comment_id'] for item in rep.data.get('listed_voids', [])])



if __name__ == '__main__':
    unittest.main()
