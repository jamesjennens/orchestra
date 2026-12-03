"""Pin that ``waiting`` lists every lane question to the coordinator across a project (kittrial-5bb.640).

The .577 miss: on 12-02 a program manager read one task while a worker's questions sat on
another task it never opened, and the questions went unanswered for hours. The kit already
computes wait episodes project-wide (``waits.py``, kittrial-5bb.598 slice 1) and lists them
with ``waiting [--on-me | --all | --role ROLE] [--json]``; nobody had pinned that this list
catches exactly that case. This module is TESTS AND DOCS ONLY: a case the list misses today
is pinned as ``unittest.expectedFailure`` with a one-line reason and reported with file:line
in the delivery; the fix belongs to the coordinator, not here.

Every test drives ``waits.read`` - the same read the endpoint serves for ``waiting`` - with
an explicit ``now=`` and the fixture style ``test_waits.py`` already uses, so a pass here is
a pass of the served list, not of an internal helper.
"""
from datetime import datetime, timedelta, timezone
import sys
import unittest
import uuid

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1]))
import briefing as b
import lanes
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
    import review_workflow as rw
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


def read_all(rows):
    """The served ``waiting --all --json`` read: every open wait, no role filter.

    H2b reads through this form so its pin is about timestamp handling alone and
    not about which roles the caller happens to hold (review SHOULD-2: through
    ``--on-me`` the delivery wait is visible only via gap F2's over-inclusion, so
    fixing F2 first would silently stop this expectedFailure from ever flipping).
    """
    return waits.read(rows, COORD, default_reg(), ['--all', '--json'],
                      now=BASE_NOW, project=PROJECT, operators=[COORD])


def integrated_open_rows(task_id, question_at):
    """Review SHOULD-3(a): a delivered, approved and integrated task whose tracker
    status is still in_progress, with a question asked AFTER the integration.

    The integration facts follow the test_bd_label_aliases /
    test_integrated_move_real_bd event shapes: lifecycle state-change event rows
    parented on the task, task labels agreeing with the final states. The
    question checkpoint and lane state land after the facts, so any wait the list
    computes is genuinely post-integration.
    """
    import lifecycle
    import review_workflow as rw
    t0 = BASE_NOW - timedelta(hours=6)
    row = make_task(task_id, LANE_A, created_at=t0 - timedelta(hours=1))
    add_contribution(row, task_id + '-contrib', t0)
    approve = {'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-' + task_id + '-ap',
               'task': task_id, 'previous': task_id + '-contrib', 'contribution': task_id + '-contrib',
               'summary': 'Approved for integration.'}
    row['comments'].append(make_comment(task_id + '-appr', rw.PREFIX + canonical_bytes(approve).decode(),
                                        COORD, t0 + timedelta(minutes=10)))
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
    # The question, asked after everything above, with a paired lane state.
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
    """E: a question asked only in a free-text comment, with no checkpoint.

    GAP (pinned, not fixed): the list is built from checkpoints, lane states and review
    records only - nothing scans plain comments - so a free-text question with no
    checkpoint never becomes a wait episode and the coordinator's ``--on-me`` misses it.
    This is the exact shape of the .577 miss. Fix belongs to the coordinator.
    """

    @unittest.expectedFailure
    def test_free_text_question_without_checkpoint_is_listed(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-e', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment(
            'c-q', 'Question for the coordinator: which scale applies at --s-5? Blocking my next step.',
            LANE_A, t0))
        res = read_on_me([row])
        listed = [w for w in res['items'] if w['task'] == 't-e']
        self.assertTrue(listed, 'a free-text question must reach the coordinator list')


class CaseF(unittest.TestCase):
    """F: a question addressed to a reviewer or to the user, not to the coordinator."""

    def test_user_addressed_question_not_under_coordinator_on_me(self):
        """A coordinator who is not an owner and not a listed operator holds no 'user' role,
        so a waiting-on-user question stays out of that coordinator's ``--on-me``."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-fu', t0)
        add_lane_state(row, 't-fu-ls2', 't-fu-cp1', t0, state='waiting-on-user', waiting_on='user')
        # An HTTP membership coordinator: 'coordinator' (and its approve capability), never 'user'.
        state = {'users': {COORD: {'disabled': False}},
                 'memberships': {PROJECT: {COORD: 'coordinator'}},
                 'agents': {}}
        res = waits.read([row], COORD, default_reg(), ['--on-me', '--json'],
                         now=BASE_NOW, project=PROJECT, operators=[],
                         authority_state=state)
        self.assertNotIn('t-fu', [w['task'] for w in res['items']])

    @unittest.expectedFailure
    def test_reviewer_addressed_question_not_under_operator_coordinator_on_me(self):
        """GAP (over-inclusion, not a miss - pinned because case F states the rule): a
        listed operator acting as coordinator ALSO matches the 'reviewer' target
        (``waits.py`` reviewer fallback to ``listed_operator_actor``), so a
        waiting-on-review question appears in that coordinator's ``--on-me`` list. This is
        how the program manager saw the .577 wait as ``waiting_on reviewer`` on 12-02. The
        PM misses nothing - the list is noisier than the role addressing implies."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = question_row('t-fr', t0)
        add_lane_state(row, 't-fr-ls2', 't-fr-cp1', t0, state='waiting-on-review', waiting_on='reviewer')
        res = read_on_me([row])
        self.assertNotIn('t-fr', [w['task'] for w in res['items']])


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

    def test_weeks_idle_task_stays_listed_no_age_out(self):
        """An unanswered question on a task idle for three weeks is still listed - there is
        no age-out: only ``expect_by`` is capped (72 h max), the listing itself is not."""
        t0 = BASE_NOW - timedelta(weeks=3)
        row = question_row('t-old', t0)
        res = read_on_me([row])
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        self.assertEqual(item['task'], 't-old')
        self.assertTrue(item['overdue'])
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

    def test_terminal_statuses_other_than_closed_stay_listed(self):
        """Review SHOULD-3(b): the skip checks 'closed' only (``waits.py:802``,
        ``waits.py:1286-1288``). A task marked done, deferred, cancelled or tombstone
        with an unanswered question stays in the coordinator's list: finished is not
        closed, and only closing ends an episode."""
        for status in ('done', 'deferred', 'cancelled', 'tombstone'):
            with self.subTest(status=status):
                row = question_row('t-g-' + status, BASE_NOW - timedelta(hours=5), status=status)
                res = read_on_me([row])
                self.assertEqual(res['total'], 1)
                self.assertEqual(res['items'][0]['task'], 't-g-' + status)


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

    @unittest.expectedFailure
    def test_damaged_checkpoint_timestamp_still_lists_the_question(self):
        """GAP (pinned, not fixed): a damaged origin timestamp does not degrade to a
        null-``since`` row - it takes down the coordinator's ENTIRE waiting read. The
        episode builder reads the checkpoint comment's ``created_at`` tolerantly
        (``waits._parse_moment``), but the checkpoint chain first builds a history
        snapshot whose strict parser (``activity.parse_moment``, via
        ``briefing.snapshot`` from ``waits.py`` ``_task_episodes_and_waits``) raises
        ValueError on a blank or malformed timestamp, so one damaged comment on one task
        blanks every project's question list. Fail-visible, but total: the PM misses
        every question, not one."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-dmg', LANE_A, created_at=t0 - timedelta(hours=1))
        add_checkpoint(row, 't-dmg-cp1', t0, open_items=list(QUESTION))
        row['comments'][-1]['created_at'] = ''            # the damaged origin timestamp
        add_lane_state(row, 't-dmg-ls1', 't-dmg-cp1', t0,
                       state='waiting-on-coordinator', waiting_on='coordinator')
        res = read_on_me([row])                           # raises ValueError today
        self.assertEqual(res['total'], 1)
        item = res['items'][0]
        # Listed with a real since, or listed with the loss flagged - either clears the pin.
        self.assertTrue(item['started_at'] is not None or item['timestamp_unparseable'])

    @unittest.expectedFailure
    def test_damaged_delivery_timestamp_still_lists_the_wait(self):
        """GAP (pinned, not fixed): a delivered contribution whose review record carries
        a blank or malformed timestamp does not become a null-``since`` row either - the
        wait DISAPPEARS. ``work.workflow`` raises 'Malformed contribution-review history'
        and ``waits._review_for_row`` swallows it into an empty review state, so no
        Source 3 delivery wait is emitted at all. Silent loss: the PM's list simply lacks
        the row. (Verified: the same fixture with a valid timestamp lists
        source=delivery-awaiting-review.)

        Read through ``waiting --all`` (review SHOULD-2): through ``--on-me`` the
        delivery wait reaches the coordinator only via gap F2's reviewer
        over-inclusion, so an F2 fix would stop this expectedFailure from ever
        flipping on its own gap; through ``--all`` the wait is visible regardless of
        the caller's roles and the pin isolates timestamp handling alone."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-ddel', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 't-ddel-contrib', t0)
        row['comments'][-1]['created_at'] = ''            # the damaged delivery timestamp
        res = read_all([row])
        listed = [w for w in res['items'] if w['task'] == 't-ddel']
        self.assertTrue(listed, 'a damaged delivery timestamp must not drop the wait')


if __name__ == '__main__':
    unittest.main()
