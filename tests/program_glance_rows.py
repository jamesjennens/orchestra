"""kittrial-5bb.650.5: export rows for the glance view's tests (no tracker).

Rows are shaped as ``bd export`` gives them. Times are offsets from a given moment, never dates, so a test can run
against a fixed clock (the pure folds) or against the machine clock (the service and the endpoint read now).
"""
import datetime
from datetime import timedelta, timezone

import lane_state
from requirements import canonical_bytes


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class Rows:
    """Builds one project's rows relative to ``now`` (a datetime; the machine clock when None)."""

    def __init__(self, project, now=None):
        self.project = project
        self.now = now
        self.rows = [{'id': '%s-anchor' % project, 'title': 'closed anchor of %s' % project, 'status': 'closed',
                      'issue_type': 'task', 'labels': [], 'dependencies': [], 'comments': [],
                      'created_at': self.ago(1000), 'updated_at': self.ago(1000)}]
        self.count = 0

    def moment(self):
        return self.now or datetime.datetime.now(timezone.utc)

    def ago(self, hours):
        return iso(self.moment() - timedelta(hours=hours))

    def ahead(self, hours):
        return iso(self.moment() + timedelta(hours=hours))

    def task(self, assignee, title, created_hours=10, status='in_progress', labels=(), comments=()):
        self.count += 1
        task = '%s-%d' % (self.project, self.count)
        self.rows.append({'id': task, 'title': title, 'status': status, 'assignee': assignee, 'issue_type': 'task',
                          'labels': list(labels), 'dependencies': [], 'comments': list(comments),
                          'created_at': self.ago(created_hours), 'updated_at': self.ago(created_hours)})
        return task

    def silent(self, assignee, title, hours=6):
        """A held task with no word from its holder for ``hours``: a silent lane past 4 hours."""
        return self.task(assignee, title, created_hours=hours)

    def wait(self, assignee, title, waiting_on, started_hours, expect_by=None):
        """A held task whose holder declared a wait ``started_hours`` ago (a checkpoint and its lane state)."""
        task = self.task(assignee, title, created_hours=started_hours + 1)
        cid = 'c-%s' % task
        payload = {'schema_version': 1, 'task': task, 'checkpoint': cid, 'state': 'waiting-on-coordinator',
                   'waiting_on': waiting_on}
        if expect_by is not None:
            payload['expect_by'] = expect_by
        row = self.rows[-1]
        row['comments'] = [
            {'id': cid, 'issue_id': task, 'author': assignee, 'text': 'a checkpoint',
             'created_at': self.ago(started_hours)},
            {'id': cid + '-state', 'issue_id': task, 'author': assignee,
             'text': lane_state.PREFIX + canonical_bytes(payload).decode(), 'created_at': self.ago(started_hours)}]
        return task

    def busy(self, assignee, title, written_hours=0.1):
        """A held task its holder wrote on ``written_hours`` ago, with no wait."""
        task = self.task(assignee, title, created_hours=written_hours + 1)
        self.rows[-1]['comments'] = [{'id': 'c-%s' % task, 'issue_id': task, 'author': assignee, 'text': 'working',
                                      'created_at': self.ago(written_hours)}]
        return task


def expected_entry_rows(statement, accepted=True, operator='ops-james'):
    """The rows of one ``dashboard.expected-areas`` reference entry, written by the reference catalog's own code
    (an operator's direct accepted draft, or a contributor's draft)."""
    import tempfile
    from pathlib import Path
    import reference_records as rr
    from test_reference_records import RefNative, acceptance
    native = RefNative()
    native.seed('decision-42', issue_type='decision')
    native.actor = operator
    payload = {'schema_version': 1, 'operation': 'draft' if accepted else 'propose',
               'operation_id': 'expected-areas-1', 'key': 'dashboard.expected-areas', 'title': 'Expected areas',
               'statement': statement, 'authority': {'type': 'decision', 'id': 'decision-42'},
               'owner': 'person:example', 'review_by': (datetime.date.today() + timedelta(days=90)).isoformat(),
               'tags': [], 'decisions': []}
    with tempfile.TemporaryDirectory() as journal:      # the write's journal; the rows outlive it
        if accepted:
            payload.update(acceptance_state='accepted', acceptance=acceptance())
            rr.apply_native(payload, operator, native, Path(journal), operator=True, operators=[operator])
        else:
            native.actor = 'alice'
            rr.apply_native(payload, 'alice', native, Path(journal), operators=[operator])
    return native.rows


def expected_history_rows(first, second, newer, operator='ops-james', old_operator='ops-gone'):
    """r2 (A-06, agy F5): the rows of a ``dashboard.expected-areas`` entry with TWO revisions, written by the
    reference catalog's own code. Revision 1 (``first``) is accepted by ``operator``; revision 2 (``second``) is a
    contributor's revision on top of it, left a draft (``newer='draft'``), or accepted by ``old_operator``, who is
    on no operator list when the entry is read (``newer='inert'``: that acceptance is inert)."""
    import tempfile
    from pathlib import Path
    import reference_records as rr
    from test_reference_records import RefNative, acceptance
    key = 'dashboard.expected-areas'
    native = RefNative()
    native.seed('decision-42', issue_type='decision')
    native.actor = operator
    payload = {'schema_version': 1, 'operation': 'draft', 'operation_id': 'expected-areas-1', 'key': key,
               'title': 'Expected areas', 'statement': first, 'authority': {'type': 'decision', 'id': 'decision-42'},
               'owner': 'person:example', 'review_by': (datetime.date.today() + timedelta(days=90)).isoformat(),
               'tags': [], 'decisions': [], 'acceptance_state': 'accepted', 'acceptance': acceptance()}
    with tempfile.TemporaryDirectory() as journal:
        rr.apply_native(payload, operator, native, Path(journal), operator=True, operators=[operator])
        row, _ = rr.anchor_for(rr.read_key_rows(native, key), key)
        digest = rr.existing_revisions(row)[1]['sha256']
        native.actor = 'alice'
        revised = {name: value for name, value in payload.items() if name not in ('acceptance_state', 'acceptance')}
        revised.update(operation='revise', operation_id='expected-areas-2', revision=2, expected_sha256=digest,
                       statement=second)
        rr.apply_native(revised, 'alice', native, Path(journal), operators=[operator])
        if newer == 'inert':
            row, _ = rr.anchor_for(rr.read_key_rows(native, key), key)
            digest = rr.existing_revisions(row)[2]['sha256']
            native.actor = old_operator
            rr.apply_native({'schema_version': 1, 'operation_id': 'expected-areas-accept-2', 'operation': 'accept',
                             'key': key, 'revision': 2, 'record_sha256': digest, 'acceptance_state': 'accepted',
                             'acceptance': acceptance()}, old_operator, native, Path(journal), operator=True,
                            operators=[old_operator])
    return native.rows
