"""kittrial-5bb.592 r5: pins on the Agents page's direct read, through the service and the endpoint backend.

- PM b: only the projects the caller may read reach the direct read (and its index rebuild), fixed before any read.
- V1: a superuser demoted while the direct read runs gets 403 and nothing of another owner's agent, as on the work
  path (.596 r2's pin), though the queue came from the direct read.
- PM e: a direct read that fails, or answers nothing for a project, sends it to the work path, and the page answers
  complete:false; a direct snapshot is used without a `work` call, and the page answers complete:true.
- V2: a project's database is read from its own metadata and must match agent_page_direct.DATABASE_NAME; a project
  whose database is invalid, or shared with another project, is not read directly.
"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin  # noqa: E402
import http_service  # noqa: E402
import test_agent_attention as attention  # noqa: E402


try:                                    # the endpoint imports fcntl (POSIX); the direct read is Linux-only (r6, Neon CI)
    import endpoint as _endpoint  # noqa: F401,E402
except ImportError:  # pragma: no cover - Windows
    _endpoint = None


@unittest.skipIf(_endpoint is None, 'the endpoint imports fcntl (POSIX-only); the direct read is Linux-only')
class DirectPins(attention.EndpointAttentionTests):
    def page(self, token=None):
        self.calls.clear()
        return self.request('GET', '/v1/agents?limit=20', token=token or self.people['alex'])

    def work_calls(self):
        return [c for c in self.calls if c[0] == 'work']

    def snapshot(self):
        return self.backend.review_queue(self.project, stop_if_over_bound=True)

    def test_only_the_projects_the_caller_may_read_reach_the_direct_read(self):
        beta = self.create_project(self.admin, 'Beta')
        user = self.service.authenticate(self.people['alex']).user_id
        added = self.request('PUT', '/v1/projects/%s/members/%s' % (beta, user), {'role': 'contributor'},
                             token=self.admin)
        self.assertIn(added.status, (200, 201), added.data)
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'projects': [self.project, beta]},
                               token=self.people['alex'])
        self.assertEqual(200, changed.status, changed.data)
        with self.service.store.lock:
            self.service.state['memberships'][beta].pop(user)
            self.service.store.save()
        with patch.object(self.backend, 'agent_page_direct', create=True, return_value={}) as direct, \
                patch.object(self.backend, 'agent_page_prepare', create=True, return_value={}) as prepare:
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([[self.project]], [list(c.args[0]) for c in direct.call_args_list])
        # r7 (codexrev 9): the page takes its rebuild preparation from the direct read's own batch, never a second call.
        self.assertEqual([], prepare.call_args_list)

    def test_a_superuser_demoted_during_the_direct_read_gets_403(self):
        snapshot = self.snapshot()
        admin_id = self.service.authenticate(self.admin).user_id

        def demote(project_ids, **kwargs):
            with self.service.store.lock:
                self.service.state['users'][admin_id]['superuser'] = False
            return {pid: snapshot for pid in project_ids}
        with patch.object(self.backend, 'agent_page_direct', create=True, side_effect=demote):
            answer = self.page(self.admin)
        self.assertEqual(403, answer.status, answer.data)
        body = json.dumps(answer.data)
        self.assertNotIn(self.agent_id, body)
        self.assertNotIn('/home/alex/kestrel', body)

    def test_a_direct_snapshot_is_used_without_a_work_call(self):
        worked = self.page()
        self.assertEqual(200, worked.status, worked.data)
        snapshot = self.snapshot()
        with patch.object(self.backend, 'agent_page_direct', create=True,
                          side_effect=lambda pids, **kw: {pid: snapshot for pid in pids}):
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([], self.work_calls())
        self.assertIs(True, answer.data['complete'])
        counts = lambda data: [a['attention']['counts'] for a in data['items']]
        self.assertEqual(counts(worked.data), counts(answer.data))

    def test_a_failed_or_empty_direct_read_falls_back_visibly(self):
        for name, effect in (('raises', RuntimeError('dolt went away')), ('answers none', lambda pids, **kw: {}),
                             ('answers None', lambda pids, **kw: {pid: None for pid in pids})):
            with self.subTest(name), \
                    patch.object(self.backend, 'agent_page_direct', create=True, side_effect=effect):
                answer = self.page()
                self.assertEqual(200, answer.status, answer.data)
                self.assertIs(False, answer.data['complete'])
                self.assertTrue(self.work_calls())
                self.assertGreater(answer.data['items'][0]['attention']['counts']['claimable'], 0)

    def test_the_database_must_be_valid_and_the_projects_own(self):
        beta = self.create_project(self.admin, 'Beta')
        names = {}
        real = admin.project_metadata_document

        port = '3307'                                       # the stub deployment has no deployment file of its own

        def metadata(root, pid):
            # r6: a server project on the deployment's port, as the direct read now requires (Neon SHOULD-1), naming
            # the database under test.
            document = dict(real(root, pid) or {})
            document.update({'dolt_mode': 'server', 'dolt_server_host': '127.0.0.1', 'dolt_server_port': port,
                             'dolt_server_user': 'root'})
            if pid in names:
                document['dolt_database'] = names[pid]
            return document
        with patch.object(admin, 'project_metadata_document', side_effect=metadata), \
                patch.object(admin, 'config', return_value={'port': port}):
            for case, given, expected in (
                    ('each its own', {self.project: 'alpha_db', beta: 'beta_db'}, {self.project, beta}),
                    ('invalid name', {self.project: 'alpha`; DROP', beta: 'beta_db'}, {beta}),
                    ('upper case', {self.project: 'Alpha', beta: 'beta_db'}, {beta}),
                    ('missing', {self.project: None, beta: 'beta_db'}, {beta}),
                    ('shared', {self.project: 'same_db', beta: 'same_db'}, set())):
                with self.subTest(case):
                    names.clear(); names.update(given)
                    found = self.backend._direct_candidates([self.project, beta])
                    self.assertEqual(expected, set(found))
                    for pid, (_path, database, _fp) in found.items():
                        self.assertEqual(given[pid], database)

    def test_the_direct_snapshot_pages_and_stops_as_the_work_path_does(self):
        # The same `work` pages through both paging loops give the same snapshot, the over-bound early stop included
        # (review_queue(stop_if_over_bound=True), the page's agent_snapshot). kittrial-5bb.596 r5 S2 / GLM SHOULD-2:
        # the over-bound cases run through the REAL work projection with more than bound rows (no fake page answer);
        # r6 restores the three .592 cases, including 'over the bound, none claimable' (no claimable rows), comparing
        # the work path through review_queue(stop_if_over_bound=True) with _direct_snapshot: complete, the light items
        # and the item count (this kills OM-F2b, a direct snapshot always shown complete).
        def native_rows(count, claimable_rows=True):
            return [{'_type': 'issue', 'id': '%s-r%04d' % (self.project, n), 'title': 't%d' % n,
                     'description': '', 'status': 'open', 'priority': 2, 'issue_type': 'task',
                     'assignee': None if claimable_rows else 'someone-else',
                     'created_at': '2026-11-01T00:00:00Z',
                     'labels': [], 'dependencies': [], 'comments': []}
                    for n in range(count)]
        bound = self.backend.QUEUE_MAX_PAGES * http_service.MAX_PAGE
        deployment = Path(self.backend.root) / 'deployment.private.json'
        if not deployment.exists():
            deployment.write_text(json.dumps({'password': 'x'}), encoding='utf-8')
        import endpoint
        from http_authority import AuthorityConfig
        config = AuthorityConfig(self.backend.authority_store, self.backend.authority_lock,
                                 self.backend.actor_namespace)

        def work_with_rows(rows):
            def read(args):
                reply = endpoint.execute(
                    Path(self.backend.root),
                    {'project': self.project, 'actor': self.backend.actor_namespace + '/read',
                     'action': 'work', 'args': list(args)},
                    authority_config=config, rows=rows)
                self.assertEqual(0, reply.get('returncode'), reply)
                return json.loads(reply.get('stdout') or 'null')

            def run(action, project_id, actor, args, *rest, **kwargs):
                self.assertEqual(('work', self.project, self.backend.actor_namespace + '/read'),
                                 (action, project_id, actor))
                return read(args)
            return run
        for case, total, claimable_rows, expected_complete in (
                ('ends', 3, True, True),
                ('over the bound, enough claimable', bound + 200, True, False),
                ('over the bound, none claimable', bound + 200, False, False)):
            with self.subTest(case):
                rows = native_rows(total, claimable_rows)
                with patch.object(self.backend, '_run', side_effect=work_with_rows(rows)):
                    worked = self.backend.review_queue(self.project, stop_if_over_bound=True)
                direct_snapshot, _kept = self.backend._direct_snapshot(self.project, rows)
                self.assertIs(expected_complete, worked.get('complete'), case)
                self.assertIs(expected_complete, direct_snapshot.get('complete'), case)
                self.assertIs(worked.get('complete'), direct_snapshot.get('complete'), case)
                # (a) the same light projection applied to the work-path rows equals the direct light snapshot,
                # field by field (kittrial-5bb.596 r3 F2); the snapshot-level facts must match in every subtest too
                # (kittrial-5bb.596 r4 S2 / r5: the old oracle compared these and the truncation bug broke complete).
                self.assertEqual([http_service.agent_page_light_item(item) for item in worked['items']],
                                 direct_snapshot['items'])
                self.assertEqual(min(total, bound), len(worked['items']), case)
                self.assertEqual(min(total, bound), len(direct_snapshot['items']), case)
                if not claimable_rows:
                    self.assertTrue(all(item.get('claimable') is False for item in worked['items']), case)
        # (b) for every agent in the fixture, _agent_attention and the page item the route builds are the
        # same from the direct light snapshot as from the work-path rows. Build direct_light through the
        # direct path over the exported rows, not by projecting worked_full (kittrial-5bb.596 r4 S2).
        worked_full = self.snapshot()
        direct_light, _kept = self.backend._direct_snapshot(self.project, self.canonical_rows())
        with patch.object(self.backend, 'agent_page_direct', create=True, return_value={}):
            worked_page = self.page()
        with patch.object(self.backend, 'agent_page_direct', create=True,
                          side_effect=lambda pids, **kw: {pid: direct_light for pid in pids}):
            direct_page = self.page()
        self.assertEqual(200, worked_page.status, worked_page.data)
        self.assertEqual(200, direct_page.status, direct_page.data)

        def cards(data):
            out = {}
            for item in data['items']:
                card = dict(item)
                attention = dict(card.get('attention') or {})
                attention.pop('computed_at', None)
                card['attention'] = attention
                out[card['id']] = card
            return out
        self.assertTrue(cards(worked_page.data))
        self.assertEqual(cards(worked_page.data), cards(direct_page.data))

    def test_a_batch_without_the_rows_tag_falls_back_and_leaves_the_index(self):
        # r6, Neon MUST-2 (PM e): an answer with the clock and a matching guard but no '<pid>/rows' gave an empty page
        # marked complete, and rewrote the index with no kept rows. Now that project takes the work path and its index
        # is untouched.
        import agent_page_direct as direct
        path = admin.project_dir(Path(self.backend.root), self.project)
        fingerprint = direct.context_fingerprint(Path(self.backend.root), path)
        guard = {'cn': 2, 'cx': 7, 'ln': 0, 'lx': 0}
        direct.write_index(path, direct.new_index('pp_db', '2026-12-04 10:00:00.0', ['%s-kept' % self.project], guard,
                                                  fingerprint))
        before = (path / direct.INDEX_NAME).read_bytes()
        answer = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}], '%s/guard' % self.project: [dict(guard)]}
        with patch.object(direct, 'direct_candidates', return_value={self.project: (path, 'pp_db', fingerprint)}), \
                patch.object(direct, 'run_batch', return_value=answer):
            got = self.backend.agent_page_direct([self.project])
        self.assertEqual({self.project: None}, got)
        self.assertEqual(before, (path / direct.INDEX_NAME).read_bytes())

    def test_the_direct_read_is_not_tried_off_linux(self):
        # r6 (Neon CI): the direct path is Linux-only; elsewhere every project takes the work path, with no batch run.
        import agent_page_direct as direct
        path = admin.project_dir(Path(self.backend.root), self.project)
        fingerprint = direct.context_fingerprint(Path(self.backend.root), path)
        direct.write_index(path, direct.new_index('pp_db', '2026-12-04 10:00:00.0', [],
                                                  {'cn': 0, 'cx': 0, 'ln': 0, 'lx': 0}, fingerprint))
        candidate = {self.project: (path, 'pp_db', fingerprint)}
        calls = []
        with patch.object(direct, 'direct_candidates', return_value=candidate), \
                patch.object(direct, 'run_batch', side_effect=lambda *a, **k: calls.append(a) or {}):
            self.backend.agent_page_direct([self.project])
        self.assertEqual(1, len(calls))                  # on Linux, with a candidate and an index, the batch runs
        calls.clear()
        with patch.object(http_service.sys, 'platform', 'win32'), \
                patch.object(direct, 'direct_candidates', return_value=candidate), \
                patch.object(direct, 'run_batch', side_effect=lambda *a, **k: calls.append(a) or {}):
            self.assertEqual({self.project: None}, self.backend.agent_page_direct([self.project]))
        self.assertEqual([], calls)

    def test_the_candidates_are_the_direct_modules_over_the_whole_root(self):
        # r6, Neon MUST-1/MUST-3: the service takes its candidates from agent_page_direct.direct_candidates over the
        # deployment root (symlinked .beads refused; the owners counted over every project).
        import agent_page_direct as direct
        with patch.object(direct, 'direct_candidates', return_value={}) as spy:
            self.backend._direct_candidates([self.project])
        spy.assert_called_once_with(Path(self.backend.root), [self.project])

    # -- r7 (codexrev on r6, 01a2436a) ------------------------------------------------------------------------------
    def _seed(self, pid, guard):
        import agent_page_direct as direct
        path = admin.project_dir(Path(self.backend.root), pid)
        fingerprint = direct.context_fingerprint(Path(self.backend.root), path)
        if guard is not None:
            direct.write_index(path, direct.new_index('%s_db' % pid, '2026-12-04 10:00:00.0', ['%s-kept' % pid],
                                                      guard, fingerprint))
        return path, fingerprint

    def test_an_incomplete_direct_snapshot_keeps_the_index_and_the_page_says_so(self):
        # complete-means-complete (codexrev 2): a queue truncated at the service's bound is complete:false; its kept
        # ids are a part, so the index is NOT replaced from it, and the page says complete:false.
        import agent_page_direct as direct
        guard = {'cn': 2, 'cx': 7, 'ln': 0, 'lx': 0}
        path, fingerprint = self._seed(self.project, guard)
        before = (path / direct.INDEX_NAME).read_bytes()
        answer = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}], '%s/guard' % self.project: [dict(guard)],
                  '%s/rows' % self.project: []}
        partial = {'items': [], 'complete': False, 'warnings': []}
        with patch.object(direct, 'direct_candidates',
                          return_value={self.project: (path, '%s_db' % self.project, fingerprint)}), \
                patch.object(direct, 'run_batch', return_value=answer), \
                patch.object(self.backend, '_direct_snapshot', return_value=(partial, [])):
            got = self.backend.agent_page_direct([self.project])
        self.assertIs(False, got[self.project]['complete'])
        self.assertEqual(before, (path / direct.INDEX_NAME).read_bytes())
        with patch.object(self.backend, 'agent_page_direct', create=True,
                          side_effect=lambda pids, **kw: {pid: dict(partial) for pid in pids}):
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(False, answer.data['complete'])

    def test_one_dolt_process_a_page_even_when_an_index_must_be_rebuilt(self):
        # server-identity-and-batches (codexrev 9, PM a): a guard mismatch, or a project with no index, used to start
        # a SECOND dolt client to prepare the rebuild. Its clock and guard now come from the one batch.
        import agent_page_direct as direct
        beta = self.create_project(self.admin, 'Beta')
        gamma = self.create_project(self.admin, 'Gamma')
        guard = {'cn': 2, 'cx': 7, 'ln': 0, 'lx': 0}
        paths = {self.project: self._seed(self.project, guard), beta: self._seed(beta, guard), gamma: self._seed(gamma, None)}
        candidates = {pid: (path, '%s_db' % pid, fp) for pid, (path, fp) in paths.items()}
        moved = dict(guard, cn=3)
        answer = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}],
                  '%s/guard' % self.project: [dict(guard)], '%s/rows' % self.project: [],
                  '%s/guard' % beta: [moved], '%s/rows' % beta: [],
                  '%s/guard' % gamma: [dict(guard)], '%s/rows' % gamma: []}
        answer.update({'%s/dirty' % pid: [{'n': 0}] for pid in (self.project, beta, gamma)})     # r10: committed
        batches = []
        prepared = {}
        whole = {'items': [], 'complete': True, 'warnings': []}
        with patch.object(direct, 'direct_candidates', return_value=candidates), \
                patch.object(self.backend, '_direct_snapshot', return_value=(whole, [])), \
                patch.object(direct, 'run_batch', side_effect=lambda root, sql, **k: batches.append(sql) or answer):
            got = self.backend.agent_page_direct([self.project, beta, gamma], prepared=prepared)
        self.assertEqual(1, len(batches))
        self.assertIsNotNone(got[self.project])
        self.assertIsNone(got[beta])
        # kittrial-5bb.596 r3 F2: gamma's index is ABSENT and its working set clean, so its rows are read in
        # the same batch, it gets a direct snapshot and its index is built; beta's guard moved -> work path.
        self.assertEqual(whole, got[gamma])
        self.assertEqual({beta}, set(prepared))
        for pid in (beta, gamma):
            self.assertIn("'%s/guard'" % pid, batches[0])
        self.assertEqual('2026-12-04 17:00:00.000000', prepared[beta][3])
        self.assertEqual([moved], prepared[beta][4])
        self.assertIn("'%s/rows'" % gamma, batches[0])
        self.assertIsNotNone(direct.read_index(paths[gamma][0]))
        # the page then prepares nothing more: no second batch
        with patch.object(self.backend, 'agent_page_prepare', create=True,
                          side_effect=AssertionError('no second dolt client on a page')), \
                patch.object(direct, 'direct_candidates', return_value=candidates), \
                patch.object(direct, 'run_batch', side_effect=lambda root, sql, **k: batches.append(sql) or answer):
            batches.clear()
            self.page()
        self.assertEqual(1, len(batches))
        # r10 (GLM MUST-1): a project whose exported tables are uncommitted (or whose answer lacks the count) is not
        # prepared: the work path's export cache cannot hold what its guard read, so its index keeps the old guard.
        for dirty in ([{'n': 2}], None):
            with self.subTest(dirty=dirty):
                again = dict(answer)
                if dirty is None:
                    again.pop('%s/dirty' % beta)
                else:
                    again['%s/dirty' % beta] = dirty
                prepared = {}
                with patch.object(direct, 'direct_candidates', return_value=candidates), \
                        patch.object(self.backend, '_direct_snapshot', return_value=(whole, [])), \
                        patch.object(direct, 'run_batch', side_effect=lambda root, sql, **k: again):
                    self.backend.agent_page_direct([self.project, beta, gamma], prepared=prepared)
                # gamma's index exists by then, so the read is on the chosen path; beta keeps the work path (dirty).
                self.assertEqual(set(), set(prepared))

    def test_the_guard_only_preparation_skips_a_dirty_working_set(self):
        # r10 (GLM MUST-1): agent_page_prepare (for callers other than the page) applies the same rule.
        import agent_page_direct as direct
        beta = self.create_project(self.admin, 'Beta')
        paths = {self.project: self._seed(self.project, None), beta: self._seed(beta, None)}
        candidates = {pid: (path, '%s_db' % pid, fp) for pid, (path, fp) in paths.items()}
        guard = {'cn': 0, 'cx': 0, 'ln': 0, 'lx': 0}
        answer = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}],
                  '%s/guard' % self.project: [dict(guard)], '%s/guard' % beta: [dict(guard)],
                  '%s/dirty' % self.project: [{'n': 0}], '%s/dirty' % beta: [{'n': 1}]}
        with patch.object(direct, 'direct_candidates', return_value=candidates), \
                patch.object(direct, 'run_batch', side_effect=lambda root, sql, **k: answer):
            got = self.backend.agent_page_prepare([self.project, beta])
        self.assertEqual({self.project}, set(got))

    def test_no_rebuild_preparation_off_linux(self):
        # codexrev SHOULD: the Linux-only decision covers the rebuild preparation too.
        import agent_page_direct as direct
        path, fingerprint = self._seed(self.project, None)
        calls = []
        with patch.object(http_service.sys, 'platform', 'win32'), \
                patch.object(direct, 'direct_candidates',
                             return_value={self.project: (path, '%s_db' % self.project, fingerprint)}), \
                patch.object(direct, 'run_batch', side_effect=lambda *a, **k: calls.append(a) or {}):
            prepared = {}
            self.backend.agent_page_direct([self.project], prepared=prepared)
            self.assertEqual({}, self.backend.agent_page_prepare([self.project]))
            self.page()
        self.assertEqual({}, prepared)
        self.assertEqual([], calls)

    def test_the_final_authority_decides_every_card_field_and_the_complete_flag(self):
        # authority-secrets-budget (codexrev 6): the locked re-check filtered the project reads, but the cards (their
        # owner-grantable project lists), the total, the cursor and the complete flag were built before it. Here alex
        # loses beta while the direct read runs: the answer offers beta nowhere, and beta's fallback, from before the
        # final check, does not make the page incomplete.
        beta = self.create_project(self.admin, 'Beta')
        user = self.service.authenticate(self.people['alex']).user_id
        added = self.request('PUT', '/v1/projects/%s/members/%s' % (beta, user), {'role': 'contributor'},
                             token=self.admin)
        self.assertIn(added.status, (200, 201), added.data)
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'projects': [self.project, beta]},
                               token=self.people['alex'])
        self.assertEqual(200, changed.status, changed.data)
        before = self.page()
        self.assertIn(beta, before.data['items'][0]['owner_grantable_projects'])
        snapshot = self.snapshot()

        def revoke_during_read(project_ids, **kwargs):
            with self.service.store.lock:
                self.service.state['memberships'][beta].pop(user)
                self.service.store.save()
            return {pid: (snapshot if pid == self.project else None) for pid in project_ids}
        with patch.object(self.backend, 'agent_page_direct', create=True, side_effect=revoke_during_read):
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        body = json.dumps(answer.data)
        for item in answer.data['items']:
            self.assertNotIn(beta, item.get('owner_grantable_projects') or [])
        self.assertIs(True, answer.data['complete'], 'a project dropped by the final check makes nothing incomplete')
        self.assertEqual(len(answer.data['items']), answer.data['total'])

    def test_the_deployment_can_turn_the_direct_read_off(self):
        # r7 (codexrev SHOULD, schema drift): the supported fallback for a bd or dolt other than the contract's pinned
        # versions is the switch agents_page_direct_read: false in deployment.private.json: no batch, the work path.
        import agent_page_direct as direct
        path, fingerprint = self._seed(self.project, {'cn': 0, 'cx': 0, 'ln': 0, 'lx': 0})
        calls = []
        with patch.object(admin, 'config', return_value={'agents_page_direct_read': False}), \
                patch.object(direct, 'direct_candidates',
                             return_value={self.project: (path, '%s_db' % self.project, fingerprint)}), \
                patch.object(direct, 'run_batch', side_effect=lambda *a, **k: calls.append(a) or {}):
            prepared = {}
            self.assertEqual({self.project: None}, self.backend.agent_page_direct([self.project], prepared=prepared))
            self.assertEqual({}, self.backend.agent_page_prepare([self.project]))
        self.assertEqual([], calls)
        self.assertEqual({}, prepared)

    # -- r8 (codexrev's delta on r7, 01a24...-04:34Z) ---------------------------------------------------------------
    def test_a_narrowing_kept_in_memory_without_a_save_retakes_the_page(self):
        # authority-change-indicator (codexrev 1): an own agent disabled while persistence times out stays disabled
        # in memory, unsaved; the page must not show the first take's card.
        snapshot = self.snapshot()
        user = self.service.authenticate(self.people['alex'])
        store = self.service.store

        def disable_unsaved(project_ids, **kwargs):
            # The real Store.save runs and its write times out, as persistence does; the narrowing stays in memory.
            with patch.object(type(store), '_write', autospec=True, side_effect=TimeoutError('persistence timed out')):
                try:
                    self.service.disable_agent(user, self.agent_id)
                except TimeoutError:
                    pass
            return {pid: snapshot for pid in project_ids}
        self.assertTrue(self.service.state['agents'][self.agent_id]['enabled'])
        with patch.object(self.backend, 'agent_page_direct', create=True, side_effect=disable_unsaved):
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        self.assertFalse(self.service.state['agents'][self.agent_id]['enabled'])    # disabled in memory, unsaved
        card = [a for a in answer.data['items'] if a['id'] == self.agent_id][0]
        self.assertIs(False, card['enabled'])

    def test_a_credential_issued_during_the_read_is_on_the_retaken_card(self):
        # authority-change-indicator (codexrev 2): the retake reused the first take's credential grouping, so a key
        # issued meanwhile was missing from the card a fresh take showed.
        snapshot = self.snapshot()

        def issue_during_read(project_ids, **kwargs):
            made = self.request('POST', '/v1/agents/%s/credentials' % self.agent_id, {'label': 'meanwhile',
                                                                                     'scopes': ['read']},
                                token=self.people['alex'])
            self.assertEqual(201, made.status, made.data)
            return {pid: snapshot for pid in project_ids}
        with patch.object(self.backend, 'agent_page_direct', create=True, side_effect=issue_during_read):
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        card = [a for a in answer.data['items'] if a['id'] == self.agent_id][0]
        fresh = [a for a in self.page().data['items'] if a['id'] == self.agent_id][0]
        self.assertEqual(sorted(c['id'] for c in fresh['credentials']), sorted(c['id'] for c in card['credentials']))

    def test_a_malformed_batch_clock_falls_back_and_leaves_the_index(self):
        # guard-and-shapes (codexrev 4): a malformed clock gave complete:true.
        import agent_page_direct as direct
        guard = {'cn': 2, 'cx': 7, 'ln': 0, 'lx': 0}
        path, fingerprint = self._seed(self.project, guard)
        before = (path / direct.INDEX_NAME).read_bytes()
        whole = {'items': [], 'complete': True, 'warnings': []}
        for clock in ([{'t': 'soon'}], [{}], [], None):
            with self.subTest(clock=clock):
                answer = {'%s/guard' % self.project: [dict(guard)], '%s/rows' % self.project: []}
                if clock is not None:
                    answer['_/clock'] = clock
                with patch.object(direct, 'direct_candidates',
                                  return_value={self.project: (path, '%s_db' % self.project, fingerprint)}), \
                        patch.object(direct, 'run_batch', return_value=answer), \
                        patch.object(self.backend, '_direct_snapshot', return_value=(whole, [])):
                    self.assertEqual({self.project: None}, self.backend.agent_page_direct([self.project]))
                self.assertEqual(before, (path / direct.INDEX_NAME).read_bytes())


for name in unittest.defaultTestLoader.getTestCaseNames(attention.EndpointAttentionTests):
    if name not in DirectPins.__dict__:
        setattr(DirectPins, name, None)


if __name__ == '__main__':
    unittest.main()
