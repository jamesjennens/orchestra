"""Pin that ``waiting`` lists every lane question to the coordinator across a project (kittrial-5bb.640).

The .577 miss: on 12-02 a program manager read one task while a worker's questions sat on
another task it never opened, and the questions went unanswered for hours. The kit already
computes wait episodes project-wide (``waits.py``, kittrial-5bb.598 slice 1) and lists them
with ``waiting [--on-me | --all | --role ROLE] [--json]``; nobody had pinned that this list
catches exactly that case.

kittrial-5bb.644 fixed the gaps this module had pinned as ``unittest.expectedFailure``; they are
regression pins now: E, a free-text question with no checkpoint (Source 4 question markers);
F2, ``--on-me`` lists the exact addressee; H, a damaged timestamp no longer blanks the whole
read or drops the row (the row is recomputed tolerantly, listed with the 'waits-unreadable'
flag, and sits in the ``stale`` group when its start does not parse). G pins the rules that end
or group a wait: terminal statuses, a passed integration, the stale group with ``--max-age`` and
the 'no-wait' label.

Every test drives ``waits.read`` - the same read the endpoint serves for ``waiting`` - with
an explicit ``now=`` and the fixture style ``test_waits.py`` already uses, so a pass here is
a pass of the served list, not of an internal helper.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import briefing as b
import lanes
import recovery
import review_workflow as rw
import waits
from requirements import canonical_bytes

PROJECT = 'kittrial'
BASE_NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def actor_id(seed):
    return 'session-' + str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


LANE_A = actor_id('lane-a')
LANE_B = actor_id('lane-b')
LANE_C = actor_id('lane-c')
COORD = actor_id('coord-1')
OWNER_HUMAN = actor_id('owner-james')


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def make_registry(entries, owners=None):
    records = {}
    for name, act in entries:
        rid = str(uuid.uuid5(uuid.NAMESPACE_URL, name + '|' + act))
        records[rid] = {'request_id': rid, 'actor': act, 'name': name,
                        'created_at': iso(BASE_NOW - timedelta(days=5))}
    reg = {'schema_version': 1, 'records': records}
    if owners is not None:
        reg['owners'] = dict(owners)
    return reg


def default_reg():
    return make_registry(
        [('lane-a', LANE_A), ('lane-b', LANE_B), ('lane-c', LANE_C), ('coord', COORD)],
        owners={LANE_A: 'lane:agyneon', LANE_B: 'lane:agyargon', COORD: 'person:coord'},
    )


def make_comment(cid, text, author, when):
    return {'id': cid, 'text': text, 'author': author,
            'created_at': iso(when) if isinstance(when, datetime) else when}


def make_task(task_id, assignee, comments=None, status='in_progress', description='Intent',
              created_at=None):
    created = created_at or (BASE_NOW - timedelta(hours=10))
    return {
        'id': task_id,
        'title': 'Task ' + task_id,
        'issue_type': 'task',
        'status': status,
        'assignee': assignee,
        'description': description,
        'acceptance_criteria': 'Acceptance',
        'labels': [],
        'priority': 2,
        'created_by': COORD,
        'created_at': iso(created),
        'updated_at': iso(created),
        'dependencies': [],
        'comments': list(comments or []),
    }


QUESTION = [{'id': 'q1', 'kind': 'question', 'source': LANE_A, 'text': 'Which scale applies at --s-5?'}]


def add_checkpoint(row, cid, when, author=None, previous=None, **changes):
    """A holder task-checkpoint-v1; ``changes`` override open_items/next_action/... ."""
    snap = b.snapshot([row], PROJECT, row['id'])
    payload = {
        'schema_version': 1,
        'task': row['id'],
        'previous': previous,
        'activity_cursor': b.activity_cursor(snap),
        'source_commit': '',
        'branch': '',
        'intent': 'intent',
        'acceptance': 'acceptance',
        'summary': 'summary',
        'next_action': 'continue work',
        'open_items': [],
        'resolved': [],
    }
    payload.update(changes)
    who = author if author is not None else row['assignee']
    row['comments'].append(make_comment(cid, b.PREFIX + canonical_bytes(payload).decode(), who, when))
    return payload


def add_lane_state(row, cid, checkpoint_id, when, author=None, **changes):
    import lane_state
    payload = {
        'schema_version': 1,
        'task': row['id'],
        'checkpoint': checkpoint_id,
        'state': 'waiting-on-coordinator',
        'waiting_on': 'coordinator',
    }
    payload.update(changes)
    who = author if author is not None else row['assignee']
    row['comments'].append(make_comment(cid, lane_state.PREFIX + canonical_bytes(payload).decode(), who, when))
    return payload


def question_row(task_id, when, assignee=LANE_A, **task_kwargs):
    """The case-A shape: a holder checkpoint with a question open_item and a paired
    waiting-on-coordinator lane state, on a task the coordinator never touched."""
    row = make_task(task_id, assignee, created_at=when - timedelta(hours=1), **task_kwargs)
    add_checkpoint(row, task_id + '-cp1', when, open_items=list(QUESTION))
    add_lane_state(row, task_id + '-ls1', task_id + '-cp1', when,
                   state='waiting-on-coordinator', waiting_on='coordinator')
    return row


def add_contribution(row, cid, when, author=None, op_id='op-c1'):
    """A holder contribution-review-v1 delivery record (Source 3 anchor)."""
    payload = {
        'schema_version': 1,
        'operation': 'contribute',
        'operation_id': op_id,
        'task': row['id'],
        'previous': None,
        'supersedes': None,
        'follows': None,
        'repository': 'https://example.org/repo.git',
        'commit': '1' * 40,
        'base_commit': '2' * 40,
        'delivery': {'kind': 'bundle', 'path': '/tmp/x.bundle', 'sha256': '3' * 64},
        'summary': 'delivered',
    }
    who = author if author is not None else row['assignee']
    row['comments'].append(make_comment(cid, rw.PREFIX + canonical_bytes(payload).decode(), who, when))


def add_review_request(row, cid, contribution_cid, reviewer, when, author=None):
    """A holder request-review record naming ``reviewer`` (Source 3, a named pending request)."""
    payload = {
        'schema_version': 1,
        'operation': 'request-review',
        'operation_id': 'op-' + cid,
        'task': row['id'],
        'previous': contribution_cid,
        'contribution': contribution_cid,
        'reviewer': reviewer,
    }
    who = author if author is not None else row['assignee']
    row['comments'].append(make_comment(cid, rw.PREFIX + canonical_bytes(payload).decode(), who, when))


def add_void(row, cid, target_cid, when, operator=COORD, reason='Damaged native stamp; reconciled'):
    """An operator record-void-v1 of the review record ``target_cid``
    (the ``test_record_voids.void_payload`` shape)."""
    target = next(c for c in row['comments'] if c['id'] == target_cid)
    payload = {
        'schema_version': 1,
        'operation': 'void-record',
        'operation_id': 'void-' + cid,
        'task': row['id'],
        'target': target_cid,
        'target_kind': 'contribution-review',
        'target_sha256': recovery.digest(target['text']),
        'original': target['text'],
        'reason': reason,
        'disposition': 'void',
        'operator': operator,
    }
    row['comments'].append(make_comment(cid, recovery.PREFIX + canonical_bytes(payload).decode(), operator, when))


def read_on_me(rows, actor=COORD, extra=(), operators=None):
    """The served ``waiting --on-me --json`` read for ``actor``."""
    if operators is None:
        operators = [COORD]
    return waits.read(rows, actor, default_reg(), ['--on-me', '--json', *extra],
                      now=BASE_NOW, project=PROJECT, operators=operators)


def read_role(rows, role):
    """The served ``waiting --role ROLE --json`` read."""
    return waits.read(rows, COORD, default_reg(), ['--role', role, '--json'],
                      now=BASE_NOW, project=PROJECT, operators=[COORD])


def read_all(rows, extra=()):
    """The served ``waiting --all --json`` read: every open wait, no role filter (the broad
    authority reading a coordinator or a PM runs)."""
    return waits.read(rows, COORD, default_reg(), ['--all', '--json', *extra],
                      now=BASE_NOW, project=PROJECT, operators=[COORD])


def read_own(rows, actor):
    """A bound key's plain ``waiting --json``: scope=own, the holder's own view."""
    return waits.read(rows, actor, default_reg(), ['--json'], now=BASE_NOW, project=PROJECT,
                      operators=[COORD], scope='own')


def read_metrics(rows, actor=COORD):
    """The served ``waiting --metrics --days 7 --json`` read."""
    return waits.read(rows, actor, default_reg(), ['--metrics', '--days', '7', '--json'],
                      now=BASE_NOW, project=PROJECT, operators=[COORD])


def http_coordinator_state(coordinator=COORD):
    """An HTTP authority state in which ``coordinator`` holds this project's coordinator
    membership only: no listed operator, no approve grant of its own."""
    return {'users': {coordinator: {'disabled': False}},
            'memberships': {PROJECT: {coordinator: 'coordinator'}},
            'agents': {}}


def integrated_task(task_id, approver=COORD, before=None, t0=None):
    """A delivered, approved and integrated task whose tracker status is still in_progress.

    The integration facts follow the test_bd_label_aliases /
    test_integrated_move_real_bd event shapes: lifecycle state-change event rows
    parented on the task, task labels agreeing with the final states. ``before(row)`` may put
    the holder's question on ``row`` ahead of the delivery. Returns ``(task_row, event_rows)``.
    """
    import lifecycle
    t0 = t0 or BASE_NOW - timedelta(hours=6)
    row = make_task(task_id, LANE_A, created_at=t0 - timedelta(hours=1))
    if before is not None:
        before(row)
    add_contribution(row, task_id + '-contrib', t0)
    approve = {'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-' + task_id + '-ap',
               'task': task_id, 'previous': task_id + '-contrib', 'contribution': task_id + '-contrib',
               'summary': 'Approved for integration.'}
    row['comments'].append(make_comment(task_id + '-appr', rw.PREFIX + canonical_bytes(approve).decode(),
                                        approver, t0 + timedelta(minutes=10)))
    scope = {'source_commit': '1' * 40, 'integration_commit': 'e' * 40,
             'release_id': 'rel-' + task_id, 'environment': 'synthetic'}
    token = lifecycle.content_hash(scope)
    events = []
    for n, (dim, val) in enumerate((('lifecycle-scope', token), ('integrated', 'passed')), start=1):
        body = {'schema_version': 1, 'operation_id': 'op-' + task_id + '-lc%d' % n,
                'task': task_id, 'dimension': dim, 'value': val, 'scope': scope,
                'actor': COORD, 'evidence': ['synthetic'], 'provenance': 'performed'}
        eid = '%s.%d' % (task_id, n)
        events.append({'id': eid, 'issue_type': 'event',
                       'title': 'State change: %s → %s' % (dim, val),
                       'description': 'Set %s to %s\n\nReason: %s' % (dim, val, lifecycle.PREFIX + canonical_bytes(body).decode()),
                       'status': 'closed', 'assignee': None, 'created_by': COORD,
                       'created_at': iso(t0 + timedelta(minutes=20)), 'updated_at': iso(t0 + timedelta(minutes=20)),
                       'labels': [], 'priority': 2, 'comments': [],
                       'dependencies': [{'issue_id': eid, 'depends_on_id': task_id, 'type': 'parent-child'}]})
    row['labels'] = ['lifecycle-scope:' + token, 'integrated:passed']
    return row, events


def integrated_open_rows(task_id, question_at):
    """Review SHOULD-3(a): a delivered, approved and integrated task whose tracker
    status is still in_progress, with a question asked AFTER the integration, so any
    wait the list computes is genuinely post-integration."""
    row, events = integrated_task(task_id)
    add_checkpoint(row, task_id + '-cpq', question_at, open_items=list(QUESTION))
    add_lane_state(row, task_id + '-lsq', task_id + '-cpq', question_at,
                   state='waiting-on-coordinator', waiting_on='coordinator')
    return [row] + events


class CaseA(unittest.TestCase):
    """A: a worker question on a task the coordinator never opened is listed for the coordinator."""

    def test_question_on_unopened_task_listed_with_all_columns(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-x', t0)
        # The coordinator never opened t-x: no comment, checkpoint or lane state of COORD's is on it.
        self.assertFalse(any(c.get('author') == COORD for c in row['comments']))

        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual(item['task'], 't-x')
        self.assertEqual(item['waiting_on'], 'coordinator')
        self.assertEqual(item['started_at'], iso(t0))          # since: when the question was posted
        self.assertEqual(item['age_seconds'], 5 * 3600)        # age counted from that moment
        self.assertEqual(item['expect_by'], iso(t0 + timedelta(hours=4)))  # 4 h default expect_by
        self.assertTrue(item['overdue'])                       # 5 h old > 4 h default

        # The role form a coordinator or PM would run sees it too.
        role_res = read_role([row], 'coordinator')
        self.assertEqual([w['task'] for w in role_res['items']], ['t-x'])
        self.assertEqual(role_res['items'][0]['waiting_on'], 'coordinator')


class CaseB(unittest.TestCase):
    """B: three sibling questions appear in ONE call, oldest first.

    The ids deliberately run AGAINST the clock (the oldest task carries the highest
    id) and the rows are fed in yet another order, so the test fails when the
    oldest-first sort is deleted, when it is reversed, and when it is replaced by an
    id sort (review SHOULD-1: r1's rows agreed with the clock, the ids and the feed
    order, so a deleted sort survived).
    """

    def test_three_child_tasks_one_call_oldest_first(self):
        when = {'t-w9': BASE_NOW - timedelta(hours=7),   # oldest, highest id
                't-m5': BASE_NOW - timedelta(hours=4),
                't-a1': BASE_NOW - timedelta(hours=2)}   # newest, lowest id
        lanes_for = {'t-w9': LANE_C, 't-m5': LANE_B, 't-a1': LANE_A}
        feed = ['t-a1', 't-w9', 't-m5']                  # neither clock order nor id order
        rows = []
        for tid in feed:
            row = question_row(tid, when[tid], assignee=lanes_for[tid])
            row['dependencies'] = ['kittrial-pp']   # three children of one parent
            rows.append(row)
        res = read_on_me(rows)
        self.assertEqual(res['total'], 3)
        self.assertEqual([w['task'] for w in res['items']], ['t-w9', 't-m5', 't-a1'])  # oldest first
        self.assertEqual([w['started_at'] for w in res['items']],
                         [iso(when['t-w9']), iso(when['t-m5']), iso(when['t-a1'])])


class CaseC(unittest.TestCase):
    """C: an acknowledgement leaves the question listed; a verdict-led comment clears it."""

    def test_acknowledgement_leaves_question_listed(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-ack', t0)
        row['comments'].append(make_comment(
            'c-ack', 'Coordinator: Received - reading the scale question now.', COORD,
            BASE_NOW - timedelta(hours=1)))
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        self.assertEqual(res['items'][0]['task'], 't-ack')

    def test_each_verdict_led_comment_clears_the_question(self):
        verdicts = ['VERIFIED', 'APPROVE', 'REQUEST CHANGES', 'REVISE', 'DECLINED', 'PARKED']
        for token in verdicts:
            with self.subTest(verdict=token):
                t0 = BASE_NOW - timedelta(hours=5)
                row = question_row('t-v-' + token.replace(' ', ''), t0)
                row['comments'].append(make_comment(
                    'c-v', 'Coordinator, 2026-12-03 04:30Z: ' + token + ' - decided.', COORD,
                    BASE_NOW - timedelta(hours=1)))
                res = read_on_me([row])
                self.assertEqual(res['total'], 0, 'verdict %r must clear the wait' % token)


class CaseD(unittest.TestCase):
    """D: the worker re-posts the same question later.

    Pinned behaviour: the re-post CONTINUES the open episode, so ``since`` KEEPS the first
    time - it does not reset to the newer checkpoint (waits.py walks the whole holder
    checkpoint chain and only ``latest_checkpoint`` moves; ``started_at`` is set once at
    episode creation and never slides).
    """

    def test_repost_keeps_first_since(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = question_row('t-d', t0)
        # The same question, re-stated on a fresh checkpoint an hour ago.
        add_checkpoint(row, 't-d-cp2', BASE_NOW - timedelta(hours=1), previous='t-d-cp1',
                       open_items=list(QUESTION))
        add_lane_state(row, 't-d-ls2', 't-d-cp2', BASE_NOW - timedelta(hours=1),
                       state='waiting-on-coordinator', waiting_on='coordinator')
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual(item['started_at'], iso(t0))            # since kept from the FIRST post
        self.assertGreaterEqual(item['age_seconds'], 5 * 3600)   # aged from the first post
        self.assertEqual(item['latest_checkpoint'], 't-d-cp2')   # the newer checkpoint is current


class CaseE(unittest.TestCase):
    """E: a question asked only in a free-text comment, with no checkpoint (kittrial-5bb.644, Source 4).

    A holder comment whose FIRST line is a question marker - 'Question(s) for/to [the]
    <coordinator|reviewer|user|session-id>:' or the bare 'Question(s):' / 'Q:', which addresses
    the coordinator - opens a question episode with no checkpoint at all. This is the exact
    shape of the .577 miss.
    """

    def test_free_text_question_without_checkpoint_is_listed(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-e', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment(
            'c-q', 'Question for the coordinator: which scale applies at --s-5? Blocking my next step.',
            LANE_A, t0))
        res = read_on_me([row])
        listed = [w for w in res['items'] if w['task'] == 't-e']
        self.assertEqual(len(listed), 1, 'a free-text question must reach the coordinator list')
        item = listed[0]
        self.assertEqual(item['source'], 'question-comment')
        self.assertEqual((item['waiting_on'], item['state']), ('coordinator', 'waiting-on-coordinator'))
        self.assertEqual((item['origin_id'], item['origin_checkpoint']), ('c-q', None))
        self.assertEqual((item['started_at'], item['age_seconds']), (iso(t0), 5 * 3600))
        self.assertTrue(item['overdue'])
        self.assertFalse(item['inferred'])

    def test_bare_marker_forms_address_the_coordinator(self):
        t0 = BASE_NOW - timedelta(hours=5)
        forms = ('Question: which scale applies?',
                 'Questions: which scale, and which environment?',
                 'Q: which scale applies?',
                 '  question : which scale applies?',
                 'QUESTION TO THE COORDINATOR: which scale applies?')
        for n, text in enumerate(forms):
            with self.subTest(text=text):
                row = make_task('t-eb', LANE_A, created_at=t0 - timedelta(hours=1))
                row['comments'].append(make_comment('c-%d' % n, text + '\nDetails follow.', LANE_A, t0))
                res = read_on_me([row])
                self.assertEqual([(w['task'], w['waiting_on'], w['origin_id']) for w in res['items']],
                                 [('t-eb', 'coordinator', 'c-%d' % n)])

    def test_marker_grammar_negatives_are_prose(self):
        """No colon, a longer word, a marker below the first line, a possessive, a role the
        grammar does not name, or the word inside a sentence: none of them is a question marker."""
        t0 = BASE_NOW - timedelta(hours=5)
        negatives = ('Question about the scale at --s-5',
                     'Questionnaire: which scale applies?',
                     'Q&A: which scale applies?',
                     'Status: bench done.\nQuestion for the coordinator: which scale applies?',
                     'I have a question for the coordinator: which scale applies?',
                     "Question for the coordinator's notes: which scale applies?",
                     'Question for the team lead: which scale applies?')
        for text in negatives:
            with self.subTest(text=text):
                row = make_task('t-en', LANE_A, created_at=t0 - timedelta(hours=1))
                row['comments'].append(make_comment('c-n', text, LANE_A, t0))
                self.assertEqual(read_on_me([row])['total'], 0)

    def test_marker_by_the_coordinator_is_not_a_holder_question(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-ec', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment('c-cq', 'Question: which scale applies at --s-5?', COORD, t0))
        self.assertEqual(read_all([row])['total'], 0)

    def test_reviewer_addressed_marker_lists_for_the_reviewer_role(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-er', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment(
            'c-qr', 'Question to the reviewer: is the bundle path acceptable?', LANE_A, t0))
        role = read_role([row], 'reviewer')
        # The derived state follows the checkpoint-open-items spelling ('waiting-on-' + target),
        # not the lane-state vocabulary's 'waiting-on-review'.
        self.assertEqual([(w['task'], w['waiting_on'], w['state']) for w in role['items']],
                         [('t-er', 'reviewer', 'waiting-on-reviewer')])
        # F2: a listed operator acting as coordinator is not the reviewer addressee on --on-me.
        self.assertEqual(read_on_me([row])['total'], 0)
        self.assertEqual([w['task'] for w in read_all([row])['items']], ['t-er'])

    def test_marker_addressed_to_a_session_lists_for_that_session(self):
        t0 = BASE_NOW - timedelta(hours=5)
        target = actor_id('session-target')
        row = make_task('t-es', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment(
            'c-qs', 'Question to %s: which config applies?' % target, LANE_A, t0))
        res = read_on_me([row], actor=target)
        self.assertEqual([(w['task'], w['waiting_on'], w['state']) for w in res['items']],
                         [('t-es', target, 'waiting-on-coordinator')])
        self.assertEqual(read_on_me([row])['total'], 0)       # the coordinator is not the addressee

    def test_answer_verdict_clears_the_question_and_an_acknowledgement_does_not(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-ea', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment('c-q', 'Question: which scale applies at --s-5?', LANE_A, t0))
        row['comments'].append(make_comment(
            'c-ack', 'Coordinator: Received - reading the scale question now.', COORD, t0 + timedelta(hours=1)))
        self.assertEqual(read_on_me([row])['total'], 1)
        for token in ('ANSWER', 'VERIFIED', 'APPROVE', 'REQUEST CHANGES', 'REVISE', 'DECLINED', 'PARKED'):
            with self.subTest(verdict=token):
                row = make_task('t-ev', LANE_A, created_at=t0 - timedelta(hours=1))
                row['comments'].append(make_comment('c-q', 'Question: which scale applies at --s-5?', LANE_A, t0))
                row['comments'].append(make_comment(
                    'c-v', 'Coordinator, 2026-12-03 08:30Z: %s - the small scale.' % token, COORD,
                    t0 + timedelta(hours=1)))
                self.assertEqual(read_on_me([row])['total'], 0, 'verdict %r must clear the question' % token)

    def test_re_ask_continues_the_episode_from_the_first_question(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-e2', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment('c-q1', 'Question: which scale applies at --s-5?', LANE_A, t0))
        row['comments'].append(make_comment(
            'c-q2', 'Question for the coordinator: asking again - which scale applies at --s-5?', LANE_A,
            BASE_NOW - timedelta(hours=1)))
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual(item['origin_id'], 'c-q1')            # since kept from the FIRST question
        self.assertEqual((item['started_at'], item['age_seconds']), (iso(t0), 6 * 3600))

    def test_question_after_a_verdict_opens_a_new_episode(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-e3', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment('c-q1', 'Question: which scale applies at --s-5?', LANE_A, t0))
        row['comments'].append(make_comment(
            'c-a1', 'Coordinator: ANSWER - the small scale.', COORD, t0 + timedelta(hours=1)))
        row['comments'].append(make_comment('c-q2', 'Question: and at --s-6?', LANE_A, t0 + timedelta(hours=2)))
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual(item['origin_id'], 'c-q2')
        self.assertEqual((item['started_at'], item['age_seconds']), (iso(t0 + timedelta(hours=2)), 3 * 3600))
        metrics = read_metrics([row])
        answered = [g for g in metrics['by_target'] if g['waiting_on'] == 'coordinator']
        self.assertEqual([(g['day'], g['answered']['count'], g['answered']['max_seconds'],
                           g['open_now']['open_count']) for g in answered],
                         [('2026-12-03', 1, 3600, 1)])
        self.assertEqual([(a['actor'], a['answered']['count']) for a in metrics['by_actor']], [(COORD, 1)])

    def test_marker_and_checkpoint_for_the_same_target_are_one_row(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-e5', t0)
        row['comments'].append(make_comment(
            'c-q', 'Question for the coordinator: which scale applies at --s-5?', LANE_A,
            BASE_NOW - timedelta(hours=1)))
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual(item['origin_id'], 't-e5-cp1')        # the checkpoint episode carries the row
        self.assertEqual(item['started_at'], iso(t0))          # and the question never slides its since
        self.assertNotEqual(item['source'], 'question-comment')
        metrics = read_metrics([row])
        self.assertEqual([(g['open_now']['open_count'], g['answered']['count']) for g in metrics['by_target']],
                         [(1, 0)])

    def test_question_on_a_closed_task_reaches_the_metrics(self):
        t0 = BASE_NOW - timedelta(days=2)
        closed_at = BASE_NOW - timedelta(days=1)
        row = make_task('t-e6', LANE_A, created_at=t0 - timedelta(hours=1), status='closed')
        row['closed_at'] = iso(closed_at)
        row['comments'].append(make_comment('c-q', 'Question: which scale applies at --s-5?', LANE_A, t0))
        self.assertEqual(read_on_me([row])['total'], 0)
        metrics = read_metrics([row])
        self.assertEqual([(g['day'], g['waiting_on'], g['closed_unanswered']['count'],
                           g['open_now']['open_count']) for g in metrics['by_target']],
                         [(iso(closed_at)[:10], 'coordinator', 1, 0)])


class CaseF(unittest.TestCase):
    """F: a question addressed to a reviewer or to the user, not to the coordinator."""

    def test_user_addressed_question_not_under_coordinator_on_me(self):
        """A coordinator who is not an owner and not a listed operator holds no 'user' role,
        so a waiting-on-user question stays out of that coordinator's ``--on-me``."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-fu', t0)
        add_lane_state(row, 't-fu-ls2', 't-fu-cp1', t0, state='waiting-on-user', waiting_on='user')
        # An HTTP membership coordinator: 'coordinator' (and its approve capability), never 'user'.
        res = waits.read([row], COORD, default_reg(), ['--on-me', '--json'],
                         now=BASE_NOW, project=PROJECT, operators=[],
                         authority_state=http_coordinator_state())
        self.assertNotIn('t-fu', [w['task'] for w in res['items']])

    def test_reviewer_addressed_question_not_under_operator_coordinator_on_me(self):
        """F2 (kittrial-5bb.644): ``--on-me`` lists the EXACT addressee. A listed operator acting
        as coordinator still holds the reviewer verdict authority (``resolver.matches``: snooze
        party membership and the lanes board read it) but is not the reviewer addressee
        (``resolver.is_addressee`` consults no operator fallback), so a waiting-on-review
        question stays out of that coordinator's ``--on-me`` list; ``--role reviewer`` and
        ``--all`` keep listing it."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-fr', t0)
        add_lane_state(row, 't-fr-ls2', 't-fr-cp1', t0, state='waiting-on-review', waiting_on='reviewer')
        self.assertEqual(read_on_me([row])['total'], 0)
        self.assertEqual([w['task'] for w in read_role([row], 'reviewer')['items']], ['t-fr'])
        self.assertEqual([w['task'] for w in read_all([row])['items']], ['t-fr'])


class CaseF2(unittest.TestCase):
    """F2: ``--on-me`` lists the exact addressee (kittrial-5bb.644); ``--all``, ``--role`` and
    ``--metrics`` keep the broad authority reading a coordinator or a PM runs."""

    def test_operator_coordinator_does_not_see_a_user_addressed_question(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-f2u', t0)
        add_lane_state(row, 't-f2u-ls2', 't-f2u-cp1', t0, state='waiting-on-user', waiting_on='user')
        self.assertEqual(read_on_me([row])['total'], 0)        # SSH: COORD is a listed operator
        self.assertEqual([w['task'] for w in read_role([row], 'user')['items']], ['t-f2u'])
        self.assertEqual([w['task'] for w in read_all([row])['items']], ['t-f2u'])

    def test_membership_coordinator_does_not_see_a_reviewer_addressed_question(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-f2r', t0)
        add_lane_state(row, 't-f2r-ls2', 't-f2r-cp1', t0, state='waiting-on-review', waiting_on='reviewer')
        state = http_coordinator_state()

        def view(args):
            return waits.read([row], COORD, default_reg(), args, now=BASE_NOW, project=PROJECT,
                              operators=[], authority_state=state)

        self.assertEqual(view(['--on-me', '--json'])['total'], 0)
        self.assertEqual([w['task'] for w in view(['--role', 'reviewer', '--json'])['items']], ['t-f2r'])
        self.assertEqual([w['task'] for w in view(['--all', '--json'])['items']], ['t-f2r'])
        # The same caller holds the reviewer verdict authority through the membership; that
        # authority is not the addressee.
        resolver = waits._AuthorityResolver(project=PROJECT, operators=[], owners=default_reg().get('owners'),
                                            authority_state=state, lane_owners={})
        self.assertTrue(resolver.matches(COORD, 'reviewer'))
        self.assertFalse(resolver.is_addressee(COORD, 'reviewer', holder=LANE_A, pending_reviewers=()))

    def test_named_pending_reviewer_sees_the_request_on_me(self):
        t0 = BASE_NOW - timedelta(hours=5)
        REVIEWER = actor_id('reviewer-1')
        row = make_task('t-f2n', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 't-f2n-contrib', t0)
        add_review_request(row, 't-f2n-rr', 't-f2n-contrib', REVIEWER, t0 + timedelta(minutes=5))
        res = read_on_me([row], actor=REVIEWER)
        self.assertEqual([(w['task'], w['source'], w['waiting_on'], w['named_reviewers']) for w in res['items']],
                         [('t-f2n', 'delivery-awaiting-review', 'reviewer', [REVIEWER]),
                          ('t-f2n', 'review-request', REVIEWER, [REVIEWER])])
        # A listed operator who is not the named reviewer sees neither on --on-me, while --all
        # keeps both.
        self.assertEqual(read_on_me([row])['total'], 0)
        self.assertEqual(sorted(w['source'] for w in read_all([row])['items']),
                         ['delivery-awaiting-review', 'review-request'])

    def test_lane_owner_keeps_a_user_addressed_question(self):
        """SSH ``lane_owners``: the person who owns the waiting lane is the 'user' addressee, so
        the wait stays on that person's ``--on-me``; a listed operator is not the addressee (the
        operator fallback that ``resolver.matches`` keeps for verdict authority is not one)."""
        t0 = BASE_NOW - timedelta(hours=5)
        reg = make_registry(
            [('lane-a', LANE_A), ('lane-b', LANE_B), ('lane-c', LANE_C), ('coord', COORD)],
            owners={LANE_A: 'lane:agyneon', LANE_B: 'lane:agyargon',
                    COORD: 'person:coord', OWNER_HUMAN: 'person:james'})
        row = question_row('t-f2o', t0)
        add_lane_state(row, 't-f2o-ls2', 't-f2o-cp1', t0, state='waiting-on-user', waiting_on='user')
        other = question_row('t-f2x', t0, assignee=LANE_B)      # lane:agyargon has no mapping
        add_lane_state(other, 't-f2x-ls2', 't-f2x-cp1', t0, state='waiting-on-user', waiting_on='user')
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            (jdir / waits.ESCALATION_CONFIG_FILE).write_text(
                json.dumps({'lane_owners': {'lane:agyneon': 'person:james'}}), encoding='utf-8')

            def view(rows, actor, args):
                return waits.read(rows, actor, reg, args, now=BASE_NOW, project=PROJECT,
                                  operators=[COORD], journal=jdir)

            self.assertEqual([w['task'] for w in view([row], OWNER_HUMAN, ['--on-me', '--json'])['items']],
                             ['t-f2o'])
            self.assertEqual(view([row], COORD, ['--on-me', '--json'])['total'], 0)
            self.assertEqual([w['task'] for w in view([row], COORD, ['--role', 'user', '--json'])['items']],
                             ['t-f2o'])
            # An unmapped lane falls back to the operators for verdict authority only.
            self.assertEqual(view([other], COORD, ['--on-me', '--json'])['total'], 0)
            self.assertEqual([w['task'] for w in view([other], COORD, ['--role', 'user', '--json'])['items']],
                             ['t-f2x'])

    def test_owner_owned_agent_is_a_reviewer_addressee_for_its_owner(self):
        t0 = BASE_NOW - timedelta(hours=5)
        AGENT = 'agy/runner'
        state = {'users': {OWNER_HUMAN: {'disabled': False}, COORD: {'disabled': False}},
                 'memberships': {PROJECT: {OWNER_HUMAN: 'owner', COORD: 'coordinator'}},
                 'agents': {'agy': {'owner': OWNER_HUMAN, 'enabled': True, 'projects': [PROJECT]}}}
        row = question_row('t-f2a', t0, assignee=AGENT)
        add_lane_state(row, 't-f2a-ls2', 't-f2a-cp1', t0, state='waiting-on-review', waiting_on='reviewer')

        def view(actor):
            return waits.read([row], actor, default_reg(), ['--on-me', '--json'], now=BASE_NOW,
                              project=PROJECT, operators=[], authority_state=state)

        self.assertEqual([w['task'] for w in view(OWNER_HUMAN)['items']], ['t-f2a'])
        self.assertEqual([w['task'] for w in view(AGENT)['items']], ['t-f2a'])   # through its owner's membership
        state['agents']['agy']['enabled'] = False
        self.assertEqual(view(AGENT)['total'], 0)         # a disabled agent: not an addressee
        state['agents']['agy']['enabled'] = True
        state['agents']['agy']['owner'] = COORD           # owned by a coordinator, not an owner member
        self.assertEqual(view(AGENT)['total'], 0)
        state['agents']['agy']['owner'] = OWNER_HUMAN
        self.assertEqual(view(COORD)['total'], 0)         # a membership coordinator: not a reviewer addressee
        resolver = waits._AuthorityResolver(project=PROJECT, operators=[], owners=default_reg().get('owners'),
                                            authority_state=state, lane_owners={})
        self.assertTrue(resolver.matches(COORD, 'reviewer'))                      # verdict authority
        self.assertFalse(resolver.is_addressee(COORD, 'reviewer', holder=AGENT))  # addressee

    def test_project_owner_is_a_reviewer_addressee(self):
        t0 = BASE_NOW - timedelta(hours=5)
        state = {'users': {OWNER_HUMAN: {'disabled': False}, COORD: {'disabled': False}},
                 'memberships': {PROJECT: {OWNER_HUMAN: 'owner', COORD: 'coordinator'}},
                 'agents': {}}
        row = question_row('t-f2p', t0)
        add_lane_state(row, 't-f2p-ls2', 't-f2p-cp1', t0, state='waiting-on-review', waiting_on='reviewer')

        def view(actor):
            return waits.read([row], actor, default_reg(), ['--on-me', '--json'], now=BASE_NOW,
                              project=PROJECT, operators=[], authority_state=state)

        self.assertEqual([w['task'] for w in view(OWNER_HUMAN)['items']], ['t-f2p'])
        self.assertEqual(view(COORD)['total'], 0)


class CaseG(unittest.TestCase):
    """G: episodes on a closed task, a weeks-idle task, and a files-only carrier task."""

    def test_closed_task_drops_out(self):
        """A natively closed task emits no open wait (``compute_waits`` skips closed rows;
        the trailing episode ends ``closed_unanswered``)."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-closed', t0, status='closed')
        row['closed_at'] = iso(BASE_NOW - timedelta(hours=1))
        res = read_on_me([row])
        self.assertEqual(res['total'], 0)

    def test_weeks_idle_question_moves_to_the_stale_group(self):
        """G3 (kittrial-5bb.644): an unanswered question older than 14 days leaves ``items`` for
        the ``stale`` group - still served, oldest first, with its own page - and ``total``
        counts the fresh list only. Nothing is dropped: the list itself has no age-out, only
        ``expect_by`` is capped (72 h max) and only ``--max-age`` drops."""
        t0 = BASE_NOW - timedelta(weeks=3)
        row = question_row('t-old', t0)
        res = read_on_me([row])
        self.assertEqual((res['total'], res['stale_count'], res['stale_next_offset']), (0, 1, None))
        self.assertEqual(res['items'], [])
        item = res['stale'][0]
        self.assertEqual(item['task'], 't-old')
        self.assertEqual(item['started_at'], iso(t0))
        self.assertTrue(item['overdue'])
        self.assertFalse(item['timestamp_unparseable'])
        self.assertGreaterEqual(item['age_seconds'], 3 * 7 * 24 * 3600 - 60)

    def test_files_only_carrier_task_stays_listed(self):
        """A 'files only' carrier task with an open question checkpoint stays listed:
        nothing in the wait computation reads the description, so no rule drops it."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-carrier', t0,
                           description='Files only: this task carries attachments; no work happens here.')
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        self.assertEqual(res['items'][0]['task'], 't-carrier')

    def test_integrated_but_unclosed_task_keeps_the_question(self):
        """Review SHOULD-3(a): review_state 'integrated' with the tracker status still
        in_progress keeps a question asked after the integration listed (the episode
        append at ``waits.py:1157-1158``; only status 'closed' drops a row, at
        ``waits.py:1286-1288`` and ``waits.py:802``). Pinned as correct behaviour with
        the sharp edge named: finished-but-never-closed work keeps its unanswered
        questions in the coordinator's list until someone closes it - the likely shape
        behind the long-finished jjbp tasks the PM saw."""
        rows = integrated_open_rows('t-gint', BASE_NOW - timedelta(hours=2))
        res = read_on_me(rows)
        listed = [w for w in res['items'] if w['task'] == 't-gint']
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]['waiting_on'], 'coordinator')
        self.assertEqual(listed[0]['started_at'], iso(BASE_NOW - timedelta(hours=2)))

    def test_terminal_statuses_end_the_question(self):
        """G1 (kittrial-5bb.644): a task marked done, deferred, cancelled or tombstone has no open
        wait and no silent lane, exactly like 'closed' (finished IS closed for the list). Its
        trailing episode ends ``closed_unanswered`` at closed_at or updated_at and reaches
        ``--metrics``, while the waiting list shows nothing."""
        for status in ('done', 'deferred', 'cancelled', 'tombstone'):
            with self.subTest(status=status):
                row = question_row('t-g-' + status, BASE_NOW - timedelta(hours=5), status=status)
                res = read_on_me([row])
                self.assertEqual((res['total'], res['stale_count'], res['silent']), (0, 0, []))
        row = question_row('t-g-done', BASE_NOW - timedelta(days=2), status='done')
        metrics = read_metrics([row])
        self.assertEqual([(g['day'], g['waiting_on'], g['closed_unanswered']['count'],
                           g['open_now']['open_count']) for g in metrics['by_target']],
                         [(iso(BASE_NOW - timedelta(days=2))[:10], 'coordinator', 1, 0)])


class CaseGRules(unittest.TestCase):
    """The G rules of kittrial-5bb.644 the earlier cases do not reach: a passed integration ends a
    trailing wait (G2), the stale group and ``--max-age`` (G3), the 'no-wait' label (G4) and the
    ``terminal_statuses`` override (G1)."""

    def test_question_declared_before_the_integration_drops_after_it_stays(self):
        """G2: a wait whose newest declaration is not newer than the passed integration ends
        ``closed_unanswered`` at the integration time (the work is done; nobody has to answer).
        A wait re-declared after the integration survives with its FIRST since. The approver is a
        reviewer here on purpose: a coordinator's approve record is itself a verdict that answers
        a coordinator-addressed question (case C's grammar), which ends the episode before G2 runs.
        """
        tq = BASE_NOW - timedelta(hours=7)
        REVIEWER = actor_id('reviewer-1')

        def ask_first(row):
            add_checkpoint(row, row['id'] + '-cp1', tq, open_items=list(QUESTION))
            add_lane_state(row, row['id'] + '-ls1', row['id'] + '-cp1', tq,
                           state='waiting-on-coordinator', waiting_on='coordinator')

        row, events = integrated_task('t-gin2', approver=REVIEWER, before=ask_first)
        res = read_on_me([row] + events)
        self.assertEqual((res['total'], res['stale_count']), (0, 0))
        metrics = read_metrics([row] + events)
        self.assertEqual([(g['day'], g['waiting_on'], g['closed_unanswered']['count'],
                           g['open_now']['open_count']) for g in metrics['by_target']],
                         [(iso(BASE_NOW - timedelta(hours=6))[:10], 'coordinator', 1, 0)])
        # Re-declared after the integration: listed, since kept from the first declaration.
        add_checkpoint(row, 't-gin2-cp2', BASE_NOW - timedelta(hours=3), previous='t-gin2-cp1',
                       open_items=list(QUESTION))
        add_lane_state(row, 't-gin2-ls2', 't-gin2-cp2', BASE_NOW - timedelta(hours=3),
                       state='waiting-on-coordinator', waiting_on='coordinator')
        res = read_on_me([row] + events)
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual((item['origin_id'], item['latest_checkpoint'], item['started_at']),
                         ('t-gin2-cp1', 't-gin2-cp2', iso(tq)))

        # The same rule for a marker question (Source 4).
        def marker_first(row_):
            row_['comments'].append(make_comment('c-q1', 'Question: which scale applies at --s-5?', LANE_A, tq))

        row, events = integrated_task('t-gin2m', approver=REVIEWER, before=marker_first)
        self.assertEqual(read_on_me([row] + events)['total'], 0)

        # Approved but not integrated: the question is still open (on the integration wait).
        row, events = integrated_task('t-gin2n', approver=REVIEWER, before=ask_first)
        row['labels'] = []
        res = read_on_me([row])
        self.assertEqual([(w['task'], w['source'], w['latest_checkpoint']) for w in res['items']],
                         [('t-gin2n', 'delivery-awaiting-integration', 't-gin2n-cp1')])

    def test_terminal_status_ends_the_silent_lane_too(self):
        rows = [make_task('t-idle-' + status, LANE_A, created_at=BASE_NOW - timedelta(hours=10), status=status)
                for status in ('done', 'deferred', 'cancelled', 'tombstone', 'closed')]
        rows.append(make_task('t-idle-open', LANE_B, created_at=BASE_NOW - timedelta(hours=10)))
        res = read_on_me(rows)
        self.assertEqual([s['task'] for s in res['silent']], ['t-idle-open'])
        self.assertEqual(res['silent_count'], 1)

    def test_thirteen_days_listed_fifteen_days_stale_oldest_first(self):
        d13 = question_row('t-13d', BASE_NOW - timedelta(days=13, hours=1))
        d15 = question_row('t-15d', BASE_NOW - timedelta(days=15))
        d20 = question_row('t-20d', BASE_NOW - timedelta(days=20))
        res = read_on_me([d20, d15, d13])
        self.assertEqual([w['task'] for w in res['items']], ['t-13d'])
        self.assertEqual((res['total'], res['overdue_count']), (1, 1))    # the fresh list only
        self.assertEqual([w['task'] for w in res['stale']], ['t-20d', 't-15d'])  # oldest first
        self.assertEqual((res['stale_count'], res['stale_next_offset']), (2, None))

    def test_stale_group_unparseable_first_then_oldest_with_its_own_page(self):
        d15 = question_row('t-p15', BASE_NOW - timedelta(days=15))
        d20 = question_row('t-p20', BASE_NOW - timedelta(days=20))
        unparseable = question_row('t-punp', BASE_NOW - timedelta(hours=5))
        unparseable['comments'][0]['created_at'] = ''            # the origin checkpoint stamp
        rows = [d15, unparseable, d20]
        res = read_on_me(rows)
        self.assertEqual([w['task'] for w in res['stale']], ['t-punp', 't-p20', 't-p15'])
        page1 = read_on_me(rows, extra=['--limit', '2'])
        self.assertEqual([w['task'] for w in page1['stale']], ['t-punp', 't-p20'])
        self.assertEqual(page1['stale_next_offset'], 2)
        self.assertEqual((page1['total'], page1['items'], page1['next_offset']), (0, [], None))
        page2 = read_on_me(rows, extra=['--limit', '2', '--stale-offset', '2'])
        self.assertEqual([w['task'] for w in page2['stale']], ['t-p15'])
        self.assertEqual((page2['stale_count'], page2['stale_next_offset']), (3, None))
        for bad in (['--stale-offset', '-1'], ['--stale-offset', 'x']):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read_on_me(rows, extra=bad)

    def test_max_age_drops_older_waits_from_both_groups_and_counts_them(self):
        rows = [question_row('t-a10h', BASE_NOW - timedelta(hours=10)),
                question_row('t-a13d', BASE_NOW - timedelta(days=13, hours=1)),
                question_row('t-a15d', BASE_NOW - timedelta(days=15)),
                question_row('t-a20d', BASE_NOW - timedelta(days=20))]
        self.assertIsNone(read_on_me(rows)['max_age_hours'])     # no bound unless asked for
        res = read_on_me(rows, extra=['--max-age', '24'])
        self.assertEqual(([w['task'] for w in res['items']], res['stale_count'], res['aged_out_count'],
                          res['max_age_hours']), (['t-a10h'], 0, 3, 24))
        res = read_on_me(rows, extra=['--max-age', '336'])      # 14 days
        self.assertEqual(([w['task'] for w in res['items']], res['stale_count'], res['aged_out_count']),
                         (['t-a13d', 't-a10h'], 0, 2))
        res = read_on_me(rows, extra=['--max-age', '240'])
        self.assertEqual(([w['task'] for w in res['items']], res['aged_out_count']), (['t-a10h'], 3))
        # A wait whose start does not parse has no age: it stays in the stale group under any bound.
        unparseable = question_row('t-aunp', BASE_NOW - timedelta(hours=5))
        unparseable['comments'][0]['created_at'] = ''
        res = read_on_me([unparseable], extra=['--max-age', '1'])
        self.assertEqual((res['stale_count'], res['aged_out_count']), (1, 0))
        for bad in (['--max-age', '0'], ['--max-age', '8761'], ['--max-age', 'x'], ['--max-age', '1.5']):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read_on_me(rows, extra=bad)

    def test_waiting_max_age_hours_config_sets_the_default_bound(self):
        row = question_row('t-cfg', BASE_NOW - timedelta(days=20))
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            config = jdir / waits.ESCALATION_CONFIG_FILE

            def read(extra=()):
                return waits.read([row], COORD, default_reg(), ['--on-me', '--json', *extra],
                                  now=BASE_NOW, project=PROJECT, operators=[COORD], journal=jdir)

            config.write_text(json.dumps({'waiting_max_age_hours': 24}), encoding='utf-8')
            res = read()
            self.assertEqual((res['max_age_hours'], res['aged_out_count'], res['total'], res['stale_count']),
                             (24, 1, 0, 0))
            res = read(['--max-age', '1000'])                    # the option wins over the configuration
            self.assertEqual((res['max_age_hours'], res['stale_count'], res['aged_out_count']), (1000, 1, 0))
            config.write_text(json.dumps({'waiting_max_age_hours': 0}), encoding='utf-8')
            res = read()                                          # out of range: ignored
            self.assertEqual((res['max_age_hours'], res['stale_count']), (None, 1))

    def test_terminal_statuses_override_keeps_closed_terminal(self):
        def total(status, jdir):
            row = question_row('t-ts-' + status, BASE_NOW - timedelta(hours=5), status=status)
            return waits.read([row], COORD, default_reg(), ['--on-me', '--json'], now=BASE_NOW,
                              project=PROJECT, operators=[COORD], journal=jdir)['total']

        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            config = jdir / waits.ESCALATION_CONFIG_FILE
            config.write_text(json.dumps({'terminal_statuses': ['closed', 'archived']}), encoding='utf-8')
            self.assertEqual(total('done', jdir), 1)         # no longer terminal in this installation
            self.assertEqual(total('deferred', jdir), 1)
            self.assertEqual(total('archived', jdir), 0)     # terminal here
            self.assertEqual(total('closed', jdir), 0)       # always terminal

            def silent(status):
                # The configured terminal status ends the silent lane too, exactly like 'closed'.
                row = make_task('t-ts-idle-' + status, LANE_A, created_at=BASE_NOW - timedelta(hours=10), status=status)
                return waits.read([row], COORD, default_reg(), ['--on-me', '--json'], now=BASE_NOW,
                                  project=PROJECT, operators=[COORD], journal=jdir)['silent_count']

            self.assertEqual((silent('archived'), silent('done')), (0, 1))
            config.write_text(json.dumps({'terminal_statuses': 'done'}), encoding='utf-8')
            self.assertEqual(total('done', jdir), 0)         # a malformed override: the default list

    def test_no_wait_label_drops_the_wait_and_the_silent_lane_and_is_counted(self):
        t0 = BASE_NOW - timedelta(hours=5)
        labelled = question_row('t-nw1', t0)
        labelled['labels'] = ['area:x', 'no-wait']
        idle = make_task('t-nw2', LANE_B, created_at=BASE_NOW - timedelta(hours=10))
        idle['labels'] = 'no-wait, area:y'                     # the comma-separated spelling
        healthy = question_row('t-nw3', t0)
        res = read_on_me([labelled, idle, healthy])
        self.assertEqual([w['task'] for w in res['items']], ['t-nw3'])
        self.assertEqual(res['silent'], [])
        self.assertEqual(res['no_wait_count'], 2)
        self.assertEqual(res['no_wait_tasks'], ['t-nw1', 't-nw2'])
        plain = waits.read([labelled, idle, healthy], COORD, default_reg(), ['--on-me'],
                           now=BASE_NOW, project=PROJECT, operators=[COORD])
        self.assertEqual(plain['no_wait_count'], 2)
        self.assertNotIn('no_wait_tasks', plain)               # the task list is --json only
        self.assertEqual(read_own([labelled, idle, healthy], LANE_A)['no_wait_tasks'], ['t-nw1'])
        self.assertEqual(read_own([labelled, idle, healthy], LANE_B)['no_wait_tasks'], ['t-nw2'])
        # The opt-out is a superseded episode in the metrics, not an open wait.
        metrics = read_metrics([labelled])
        self.assertEqual([(g['superseded']['count'], g['open_now']['open_count'])
                          for g in metrics['by_target'] if g['waiting_on'] == 'coordinator'], [(1, 0)])
        # The token is matched exactly: near-misses and other casings do not opt out.
        for labels in (['no wait'], ['No-Wait'], ['nowait'], ['no-waiting'], ['waits-no']):
            with self.subTest(labels=labels):
                row = question_row('t-nwx', t0)
                row['labels'] = labels
                res = read_on_me([row])
                self.assertEqual((res['total'], res['no_wait_count']), (1, 0))


class CaseH(unittest.TestCase):
    """H: ``since`` and ``started_at`` are populated for the listed questions."""

    def test_started_at_and_age_populated_for_a_and_b(self):
        t_a = BASE_NOW - timedelta(hours=5)
        when = {'t-c1': BASE_NOW - timedelta(hours=7),
                't-c2': BASE_NOW - timedelta(hours=4),
                't-c3': BASE_NOW - timedelta(hours=2)}
        rows = [question_row('t-x', t_a)]
        for tid, lane in (('t-c1', LANE_A), ('t-c2', LANE_B), ('t-c3', LANE_C)):
            row = question_row(tid, when[tid], assignee=lane)
            row['dependencies'] = ['kittrial-pp']
            rows.append(row)
        res = read_on_me(rows)
        self.assertEqual(res['total'], 4)
        for item in res['items']:
            self.assertIsNotNone(item['started_at'])
            self.assertIsNotNone(item['age_seconds'])
            # 'since' is a docs/display name only: the served item carries started_at.
            self.assertNotIn('since', item)
        # The lanes board surfaces the same moment as its 'since' column.
        held = lanes.held_task(question_row('t-x', t_a), 't-x', LANE_A, BASE_NOW,
                               30 * 60, operators=[COORD],
                               owners=default_reg().get('owners'), project=PROJECT)
        self.assertIsNotNone(held['state_since'])

    def test_damaged_checkpoint_timestamp_still_lists_the_question(self):
        """H2a (kittrial-5bb.644): a damaged origin timestamp no longer takes down the whole read.
        The row is recomputed tolerantly and LISTED with the 'waits-unreadable' flag, and the read
        reports it under ``unreadable_tasks`` with the sanitized reason. The episode's start does
        not parse, so it sits in the ``stale`` group (fail-visible) with ``timestamp_unparseable``.
        The other tasks in the same read are unaffected."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-dmg', LANE_A, created_at=t0 - timedelta(hours=1))
        add_checkpoint(row, 't-dmg-cp1', t0, open_items=list(QUESTION))
        row['comments'][-1]['created_at'] = ''            # the damaged origin timestamp
        add_lane_state(row, 't-dmg-ls1', 't-dmg-cp1', t0,
                       state='waiting-on-coordinator', waiting_on='coordinator')
        healthy = question_row('t-h-ok', t0)
        res = read_on_me([row, healthy])
        reason = 't-dmg comment t-dmg-cp1: created_at is not ISO-8601'
        listed = [w for w in res['items'] + res['stale'] if w['task'] == 't-dmg']
        self.assertEqual(len(listed), 1)
        item = listed[0]
        self.assertEqual((item['waiting_on'], item['started_at'], item['timestamp_unparseable']),
                         ('coordinator', None, True))
        self.assertEqual((item['warnings'], item['waits_unreadable_reason']), (['waits-unreadable'], reason))
        self.assertEqual(res['stale_count'], 1)
        self.assertEqual(res['unreadable_tasks'],
                         [{'task': 't-dmg', 'lane': 'lane-a', 'actor': LANE_A, 'reason': reason}])
        self.assertEqual(res['unreadable_tasks_count'], 1)
        self.assertEqual((res['unreadable'], res['unreadable_count']), ([], 0))   # nothing is dropped
        self.assertEqual([(w['task'], w['warnings']) for w in res['items']], [('t-h-ok', [])])

    def test_damaged_delivery_timestamp_still_lists_the_wait(self):
        """H2b (kittrial-5bb.644): a delivered contribution whose review record carries a blank or
        malformed native timestamp no longer disappears. ``review_workflow.records`` still refuses
        that history, but ``waits._review_for_row`` now recognises exactly that damage (its
        pre-check mirrors the stamp check ``records`` applies), so the holder's delivery keeps a
        fail-visible wait flagged 'review_history_damaged'; its start does not parse, so it sits
        in the ``stale`` group. Through ``--on-me`` the delivery wait reaches nobody (F2: the
        reviewer is the addressee), so this reads through ``--all``."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-ddel', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 't-ddel-contrib', t0)
        row['comments'][-1]['created_at'] = ''            # the damaged delivery timestamp
        res = read_all([row])
        listed = [w for w in res['items'] + res['stale'] if w['task'] == 't-ddel']
        self.assertEqual(len(listed), 1, 'a damaged delivery timestamp must not drop the wait')
        item = listed[0]
        self.assertEqual((item['source'], item['waiting_on']), ('delivery-awaiting-review', 'reviewer'))
        self.assertEqual((item['started_at'], item['timestamp_unparseable']), (None, True))
        self.assertIn('review_history_damaged', item['warnings'])
        # The review marker is no tolerant recomputation: no advisory and nothing dropped.
        self.assertEqual((res['unreadable'], res['unreadable_tasks']), ([], []))


class CaseH2a(unittest.TestCase):
    """H2a (kittrial-5bb.644): a row whose history does not parse strictly is recomputed tolerantly
    and LISTED; the dropped-row entry of kittrial-5bb.613 stays only for a row whose tolerant walk
    raises too."""

    def damaged_row(self, task_id):
        """A case-A row whose ORIGIN checkpoint stamp is blank (the shape that used to blank the
        whole read)."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task(task_id, LANE_A, created_at=t0 - timedelta(hours=1))
        add_checkpoint(row, task_id + '-cp1', t0, open_items=list(QUESTION))
        row['comments'][-1]['created_at'] = ''
        add_lane_state(row, task_id + '-ls1', task_id + '-cp1', t0,
                       state='waiting-on-coordinator', waiting_on='coordinator')
        return row

    def test_only_the_damaged_row_is_computed_twice(self):
        t0 = BASE_NOW - timedelta(hours=5)
        healthy = question_row('t-h-ok', t0)
        damaged = self.damaged_row('t-h-bad')
        calls = []
        real = waits._task_episodes_and_waits

        def counting(row, *args, **kwargs):
            calls.append((row['id'], kwargs.get('tolerate_history_errors', False)))
            return real(row, *args, **kwargs)

        with mock.patch.object(waits, '_task_episodes_and_waits', counting):
            res = read_on_me([healthy, damaged])
        self.assertEqual([c for c in calls if c[0] == 't-h-ok'], [('t-h-ok', False)])
        self.assertEqual([c for c in calls if c[0] == 't-h-bad'], [('t-h-bad', False), ('t-h-bad', True)])
        self.assertEqual((res['total'], res['stale_count']), (1, 1))

    def test_damage_on_a_later_comment_lists_the_wait_flagged(self):
        """The damage need not be on the origin: any comment whose stamp fails the strict parser
        sends the row through the tolerant walk. The wait keeps its real since, and no verdict is
        scanned over the damaged history (the flag says so)."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-h-late', t0)
        row['comments'].append(make_comment('c-late', 'Ran the bench; results attached.', LANE_A,
                                            t0 + timedelta(hours=1)))
        row['comments'][-1]['created_at'] = 'not-a-timestamp'
        reason = 't-h-late comment c-late: created_at is not ISO-8601'
        res = read_on_me([row])
        self.assertEqual([(w['task'], w['started_at'], w['age_seconds']) for w in res['items']],
                         [('t-h-late', iso(t0), 5 * 3600)])
        item = res['items'][0]
        self.assertEqual((item['warnings'], item['waits_unreadable_reason']), (['waits-unreadable'], reason))
        self.assertEqual(res['unreadable_tasks'],
                         [{'task': 't-h-late', 'lane': 'lane-a', 'actor': LANE_A, 'reason': reason}])
        self.assertEqual(res['unreadable_tasks_count'], 1)
        self.assertEqual((res['unreadable'], res['unreadable_count']), ([], 0))

    def test_damage_on_a_lane_state_fallback_row_lists_the_wait_flagged(self):
        """The holder fallback (no checkpoint chain: a holder comment paired with a lane-state
        record) scans verdicts over the shared snapshot only in the strict walk, so a damaged
        comment there sends the row through the same tolerant retry: the lane-state wait keeps its
        real since and is listed flagged, nothing is dropped."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-h-fb', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment('c-plain', 'Working on it; one thing to confirm.', LANE_A, t0))
        add_lane_state(row, 't-h-fb-ls1', 'c-plain', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        row['comments'].append(make_comment('c-late', 'Ran the bench; results attached.', LANE_A, t0 + timedelta(hours=1)))
        row['comments'][-1]['created_at'] = ''
        reason = 't-h-fb comment c-late: created_at is not ISO-8601'
        res = read_on_me([row])
        self.assertEqual([(w['task'], w['source'], w['started_at'], w['warnings'], w['waits_unreadable_reason'])
                          for w in res['items'] + res['stale']],
                         [('t-h-fb', 'lane-state-v1', iso(t0), ['waits-unreadable'], reason)])
        self.assertEqual(res['unreadable_tasks'],
                         [{'task': 't-h-fb', 'lane': 'lane-a', 'actor': LANE_A, 'reason': reason}])
        self.assertEqual((res['unreadable'], res['unreadable_count']), ([], 0))

    def test_unreadable_tasks_is_served_without_json(self):
        row = self.damaged_row('t-h-plain')
        res = waits.read([row], COORD, default_reg(), ['--on-me'], now=BASE_NOW, project=PROJECT,
                         operators=[COORD])
        self.assertEqual(res['unreadable_tasks'],
                         [{'task': 't-h-plain', 'lane': 'lane-a', 'actor': LANE_A,
                           'reason': 't-h-plain comment t-h-plain-cp1: created_at is not ISO-8601'}])
        self.assertEqual(res['unreadable_tasks_count'], 1)
        self.assertEqual(res['stale'][0]['warnings'], ['waits-unreadable'])

    def test_row_that_fails_the_tolerant_walk_too_is_dropped_with_the_613_entry(self):
        row = self.damaged_row('t-h-drop')
        real = waits._task_episodes_and_waits

        def failing(row_, *args, **kwargs):
            if row_['id'] == 't-h-drop' and kwargs.get('tolerate_history_errors'):
                raise ValueError('the tolerant walk failed too')
            return real(row_, *args, **kwargs)

        with mock.patch.object(waits, '_task_episodes_and_waits', failing):
            res = read_on_me([row])
            other_lane = read_own([row], LANE_B)
        self.assertEqual((res['total'], res['stale_count']), (0, 0))
        self.assertEqual(res['unreadable_count'], 1)
        self.assertEqual(res['unreadable'], [{
            'task': 't-h-drop', 'title': 'Task t-h-drop', 'status': 'in_progress', 'lane': 'lane-a',
            'actor': LANE_A, 'flags': ['waits-unreadable'],
            'waits_unreadable_reason': 't-h-drop comment t-h-drop-cp1: created_at is not ISO-8601',
        }])
        self.assertEqual((res['unreadable_tasks'], res['unreadable_tasks_count']), ([], 0))
        # The holder-only rule of the dropped-row entry is unchanged (.613).
        self.assertEqual((other_lane['unreadable'], other_lane['unreadable_count']), ([], 0))

    def test_tolerant_row_advisory_follows_the_read_scope(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-h-scope', t0)
        row['comments'].append(make_comment('c-note', 'Ran the bench; results attached.', LANE_A,
                                            t0 + timedelta(hours=1)))
        row['comments'][-1]['created_at'] = ''
        expected = [{'task': 't-h-scope', 'lane': 'lane-a', 'actor': LANE_A,
                     'reason': 't-h-scope comment c-note: created_at is not ISO-8601'}]
        self.assertEqual(read_on_me([row])['unreadable_tasks'], expected)              # the coordinator
        self.assertEqual(read_own([row], LANE_A)['unreadable_tasks'], expected)         # the holder
        self.assertEqual(read_role([row], 'coordinator')['unreadable_tasks'], expected)
        self.assertEqual(read_all([row])['unreadable_tasks'], expected)
        for view in (read_own([row], LANE_B), read_own([row], LANE_C), read_role([row], 'reviewer')):
            self.assertEqual((view['unreadable_tasks'], view['unreadable_tasks_count']), ([], 0))
        self.assertEqual([w['task'] for w in read_on_me([row])['items']], ['t-h-scope'])


class CaseH2b(unittest.TestCase):
    """H2b (kittrial-5bb.644): a damaged native stamp on a review record is recognised and reported."""

    def test_damaged_record_by_a_non_holder_lists_no_wait(self):
        """The marker alone lists nothing: a holder who did not deliver has no delivery wait to
        keep, and the damage is reported through the review read (``review_history_damaged``),
        not as a tolerant-walk flag."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-h2n', LANE_A, created_at=t0 - timedelta(hours=1))
        approve = {'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-h2n',
                   'task': 't-h2n', 'previous': None, 'contribution': 'c-none', 'summary': 'Approved.'}
        row['comments'].append(make_comment('c-rc', rw.PREFIX + canonical_bytes(approve).decode(), COORD, ''))
        self.assertEqual(waits._review_stamp_damage(row, 't-h2n', [COORD]), 'c-rc')
        res = read_all([row], extra=['--silent-hours', '100'])     # --all: a reviewer-addressed row would show
        self.assertEqual((res['total'], res['stale_count']), (0, 0))
        self.assertEqual((res['unreadable'], res['unreadable_tasks']), ([], []))

    def test_unparseable_delivery_stamp_lists_in_stale_without_the_marker(self):
        """A stamp that is present but is not a timestamp is not blank: ``records`` lets it through,
        the delivery reads with an unparseable start, and the wait is served in the ``stale``
        group with ``timestamp_unparseable`` - no tolerant recomputation, no flag, no advisory."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-h2u', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 't-h2u-contrib', t0)
        row['comments'][-1]['created_at'] = 'not-a-timestamp'
        self.assertIsNone(waits._review_stamp_damage(row, 't-h2u', [COORD]))
        res = read_all([row])
        self.assertEqual((res['total'], res['stale_count']), (0, 1))
        item = res['stale'][0]
        self.assertEqual((item['task'], item['source'], item['started_at'], item['timestamp_unparseable']),
                         ('t-h2u', 'delivery-awaiting-review', None, True))
        self.assertEqual((item['warnings'], res['unreadable'], res['unreadable_tasks']), ([], [], []))

    def test_duplicate_operation_id_is_not_stamp_damage(self):
        """The H2b marker is reserved for a damaged stamp. A history ``records`` refuses for another
        reason (here a duplicate operation id) gets no marker and no fail-visible wait: that is
        the boundary of the fix, and operator reconciliation (``admin.py void-record``) stays the
        remedy."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-h2d', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 'c-1', t0)
        add_contribution(row, 'c-2', t0 + timedelta(minutes=1))      # the same operation id
        self.assertIsNone(waits._review_stamp_damage(row, 't-h2d', [COORD]))
        from work import workflow
        with self.assertRaises(ValueError):                           # the history IS refused ...
            workflow(row, {}, operators=[COORD], reverts=[], journal=None, invalid_reverts=None)
        self.assertEqual(waits._review_for_row(row, 't-h2d', {}, {}, {}, [COORD], None), {})   # ... without the marker
        # --all: the reviewer-addressed delivery this would list is invisible under --on-me (F2)
        res = read_all([row], extra=['--silent-hours', '100'])
        self.assertEqual((res['total'], res['stale_count']), (0, 0))
        self.assertEqual((res['unreadable'], res['unreadable_tasks']), ([], []))

    def test_voided_damaged_record_keeps_the_real_review_state(self):
        """An operator void of the damaged record (the reconciliation ``records`` documents) removes
        it from the history the review reads: no marker, and the surviving delivery lists the real
        awaiting-review state unflagged. Without the void the same history is flagged."""
        t0 = BASE_NOW - timedelta(hours=5)

        def delivered(task_id, void):
            row = make_task(task_id, LANE_A, created_at=t0 - timedelta(hours=1))
            add_contribution(row, 'c-bad', t0)
            row['comments'][-1]['created_at'] = ''                    # the damaged copy
            add_contribution(row, 'c-ok', t0 + timedelta(minutes=1))  # the same operation id, intact
            if void:
                add_void(row, 'c-void', 'c-bad', t0 + timedelta(minutes=2))
            return row

        repaired = delivered('t-h2v', void=True)
        self.assertIsNone(waits._review_stamp_damage(repaired, 't-h2v', [COORD]))
        res = read_all([repaired])
        self.assertEqual([(w['task'], w['source'], w['origin_id'], w['started_at'], w['warnings'])
                          for w in res['items'] + res['stale']],
                         [('t-h2v', 'delivery-awaiting-review', 'c-ok', iso(t0 + timedelta(minutes=1)), [])])
        self.assertEqual((res['unreadable'], res['unreadable_tasks']), ([], []))

        damaged = delivered('t-h2w', void=False)
        self.assertEqual(waits._review_stamp_damage(damaged, 't-h2w', [COORD]), 'c-bad')
        res = read_all([damaged])
        self.assertEqual([(w['source'], w['warnings']) for w in res['items'] + res['stale']],
                         [('delivery-awaiting-review', ['review_history_damaged'])])


if __name__ == '__main__':
    unittest.main()
