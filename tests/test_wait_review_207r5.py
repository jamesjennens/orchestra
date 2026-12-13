"""kittrial-5bb.207 r5: the r4 delta review (rc-207r4; codexrev review-k207r4-codexrev.md f1286d62, GLM
review-k207r4-glm.md 65d5ec9c).

F1 the owner replies are limited to the pass's note set N BEFORE the inbox's 50-reply limit, on both wait forms, and
not read at all when N is empty; F2 an empty contribution id has one meaning in both endpoint converters; F2b both
converters leave out the project's reserved merge-slot row; pins for the wrong fixes GLM named (explicit nulls, named
rows, sub-labels, a non-empty disagreeing owner read, the disagreement only on a partial page) and an owner-reply-only
503 on a second coordinated project. Every route item is driven through GET /v1/agents/me/wait.
"""
import time
import unittest
from unittest import mock

import http_service
import owner_todos
import test_wait_review_207r3 as r3
import test_wait_review_207r4 as r4
import waiting
from test_wait_review_207r2 import raw
from test_worker_hold_207 import WORKER

R3Case, actor_of = r3.R3Case, r3.actor_of
BARE = r4.R4M2OneNormalization.BARE


class R5F1ReplyScopeBeforeLimit(R3Case):
    """F1: a reply past the note set never takes one of the 50 places of an in-scope reply."""

    coordinate_51 = r4.R4S3OwnerRepliesInScope.coordinate_51
    reply = r4.R4S3OwnerRepliesInScope.reply

    def test_a_fiftieth_newer_reply_past_the_note_set_wakes_neither_form(self):
        uid, projects, token = self.coordinate_51()
        first, last = projects[0], projects[-1]
        self.reply(first, uid, token, 'inside')
        time.sleep(1.1)         # the ledger orders by a seconds-resolution time, then id: keep the first older
        for index in range(49):
            self.reply(last, uid, token, 'outside-%02d' % index)
        forms = ('', 'form=coordinator')

        def views():
            return [self.worker(query, token=token) for query in forms]
        before = views()
        for view in before:
            self.assertEqual(200, view.status, view.data)
            self.assertEqual([first], [reply['project'] for reply in view.data['owner_replies']])
        self.reply(last, uid, token, 'outside-49')
        after = views()
        for one, two in zip(before, after):
            self.assertEqual(200, two.status, two.data)
            self.assertEqual([first], [reply['project'] for reply in two.data.get('owner_replies') or []])
            self.assertEqual(one.data['fingerprint'], two.data['fingerprint'], 'only project #51 changed')
        for prefix, view in zip(('', 'form=coordinator&'), before):
            held = self.worker(prefix + 'timeout=1&since=' + view.data['fingerprint'], token=token)
            self.assertEqual((200, False), (held.status, held.data.get('changed')), held.data)

    def test_an_empty_note_set_reads_no_replies(self):
        self.uncoordinate()
        self.assertEqual((), self.service.agent_wait_authority(self.service.authenticate(self.agent))[1][5])
        calls = []
        real = owner_todos.OwnerTodos.read_replies

        def counted(todos, *args, **kwargs):
            calls.append(args)
            return real(todos, *args, **kwargs)
        with mock.patch.object(owner_todos.OwnerTodos, 'read_replies', counted):
            answer = self.worker()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([], calls)


class R5F2EmptyContributionId(R3Case):
    """F2: a false-valued contribution id is no id in both endpoint converters."""

    endpoint = r4.R4M2OneNormalization.endpoint
    check_unchanged_recovery = r4.R4M2OneNormalization.check_unchanged_recovery

    def test_both_converters_fingerprint_an_empty_id_alike(self):
        actor = actor_of(self)
        for value in ('', None):
            with self.subTest(contribution_id=value):
                row = dict(BARE, owner=actor, contribution_id=value)
                endpoint = self.endpoint(row)
                page = endpoint._queue_item_from_row(self.project, row, [])
                owned = endpoint.agent_owner_rows(self.project, actor)['own'][0]
                self.assertEqual(waiting.normalize_item(dict(page, task=page['id'])).get('contribution_id'),
                                 waiting.normalize_item(dict(owned, task=owned['id'])).get('contribution_id'))

    def test_an_empty_id_through_both_converters_is_no_change(self):
        self.check_unchanged_recovery(dict(BARE, owner=actor_of(self), contribution_id=''))

    def test_a_null_id_through_both_converters_is_no_change(self):
        self.check_unchanged_recovery(dict(BARE, owner=actor_of(self), contribution_id=None))


class R5F2bReservedRow(R3Case):
    """F2b: the project's merge-slot row (an older endpoint listed it) is no move on either converter."""

    def test_the_merge_slot_is_no_move_from_the_owner_read(self):
        self.uncoordinate()
        actor = actor_of(self)
        slot = self.project + http_service.MERGE_SLOT_SUFFIX
        row = {'task': slot, 'title': 'merge slot', 'owner': actor, 'status': 'open', 'review_state': 'none',
               'pending_review_items': 0, 'claimable': False}
        endpoint = object.__new__(http_service.EndpointBackend)
        endpoint.actor_namespace = 'fixture'
        state = {'partial': False}

        def canned(command, project, reader, args):
            more = state['partial'] and '--owner' not in args
            return {'items': [dict(row)], 'next_offset': 1 if more else None}
        endpoint._run = canned
        self.assertEqual([], endpoint.agent_owner_rows(self.project, actor)['own'])
        with mock.patch.object(self.backend, 'agent_snapshot', endpoint.agent_snapshot, create=True), \
                mock.patch.object(self.backend, 'agent_owner_rows', endpoint.agent_owner_rows, create=True):
            prior = self.worker()
            self.assertEqual((200, []), (prior.status, prior.data.get('items')))
            state['partial'] = True
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + prior.data['fingerprint'],
                                      self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('fingerprint', body)


class R5Pins(R3Case):
    """GLM S2 and S3: each wrong fix that survived the r4 wait modules fails here."""

    endpoint = r4.R4M2OneNormalization.endpoint
    check_unchanged_recovery = r4.R4M2OneNormalization.check_unchanged_recovery

    def test_explicit_null_state_and_count_through_both_converters_is_no_change(self):
        self.check_unchanged_recovery(dict(BARE, owner=actor_of(self), review_state=None,
                                           pending_review_items=None))

    def test_a_named_row_through_both_converters_is_no_change(self):
        """A review this agent was named to, on a task someone else holds, with no count and a null one."""
        self.uncoordinate()
        for count in ({}, {'pending_review_items': None}):
            with self.subTest(count=count):
                row = dict(BARE, task='named-one', owner='someone-else', review_state='awaiting-review',
                           contribution_id='c-named', review_request=True, **count)
                endpoint = self.endpoint(row)
                page = endpoint._queue_item_from_row(self.project, row, [])
                with mock.patch.object(self.backend, 'agent_owner_rows', endpoint.agent_owner_rows, create=True):
                    with self.snapshot([page]):
                        # The owner read is made on a hold only, so the complete answer is a held one too.
                        baseline = self.worker('timeout=1&since=' + self.worker_since())
                    self.assertEqual(['named-one'], [item['task'] for item in baseline.data['items']])
                    with self.snapshot([page], complete=False):
                        status, retry, body = raw(
                            self.port, WORKER + '?timeout=1&since=' + baseline.data['fingerprint'], self.agent)
                self.assertEqual((503, '5'), (status, retry), body)

    def test_an_owned_sub_label_missing_from_the_owner_read_is_unavailable(self):
        self.uncoordinate()
        own = self.row('label', assignee=actor_of(self) + '/other', review_state='none')
        with self.snapshot([own], complete=False), self.owner_read():
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + self.worker_since(), self.agent)
        self.assertEqual((503, '5'), (status, retry), body)

    def test_a_non_empty_owner_read_missing_an_owned_page_row_is_unavailable(self):
        self.uncoordinate()
        actor = actor_of(self)
        shown = self.row('shown', assignee=actor, review_state='none')
        other = self.row('elsewhere', assignee=actor, review_state='none')
        with self.snapshot([shown], complete=False), self.owner_read(own=[other]):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + self.worker_since(), self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertFalse({'items', 'fingerprint'} & body.keys(), body)

    def test_a_complete_page_is_never_judged_against_the_owner_read(self):
        """A complete page with a review someone else holds makes the owner read; the page's own row stands."""
        self.uncoordinate()
        own = self.row('mine', assignee=actor_of(self), review_state='none')
        theirs = self.row('theirs-review')
        with self.snapshot([own, theirs]), self.owner_read():
            answer = self.worker('timeout=1&since=' + self.worker_since())
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['mine'], [item['task'] for item in answer.data['items']])

    def test_an_unchanged_owner_reply_on_a_coordinated_project_does_not_hide_an_incomplete_snapshot(self):
        """GLM S2: test_7a's reply is on a project the agent no longer coordinates, so s3 drops it. Here the reply
        is on a second project it does coordinate; the partial page is the first project's."""
        other = self.create_project(self.admin, 'Q-Proj')
        self.assertEqual(200, self.member('cora', 'coordinator', project=other, token=self.admin).status)
        self.assertEqual(200, self.request('PATCH', '/v1/agents/' + self.agent_id,
                                           {'projects': [self.project, other]}, token=self.tokens['cora']).status)
        self.assertEqual(200, self.grant(project=other, token=self.admin).status)
        self.uncoordinate()
        reply = {'id': 'reply_q', 'project': other}

        def pages(first_complete):
            def read(handler, project_id, many=False):
                complete = first_complete if project_id == self.project else True
                return {'tasks': [], 'complete': complete, 'queue': {}}
            return mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', read)
        with mock.patch.object(owner_todos.OwnerTodos, 'read_replies', lambda *args, **kwargs: [dict(reply)]):
            with pages(True):
                since = self.worker()
            self.assertEqual([other], [item['project'] for item in since.data['owner_replies']])
            with pages(False), self.owner_read():
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since.data['fingerprint'],
                                          self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)


if __name__ == '__main__':
    unittest.main()
