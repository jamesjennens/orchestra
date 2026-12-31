"""Task brief HTTP bytes over a real loopback service, including trusted integration and revert."""
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing
import http_service as web
import test_capability_verification as verification
import test_web_waiting as waits
from test_briefing import TASK, rows, save_cp, blocker
from test_http_service import ServerHarness
from tools.slow_pages import task_records


def linked_rows():
    selected = rows() + [next_row for _, next_row in zip(range(4), task_records.catalogs(1))]
    selected.append(dict(id='trial-decision', title='Earlier decision', issue_type='decision',
                         status='closed', close_reason='superseded', labels=['decision']))
    selected[0].update(labels=['section-2'], description='req:sample.panel0')
    source = ('req:sample.panel0 cap:sample.panel0 task:orch00-proposal-0000 '
              'decision:trial-decision task:trial-decision')
    save_cp(selected, 'open', open_items=[dict(blocker(), source=source)])
    return selected


class BriefBytes(ServerHarness):
    def setUp(self):
        super().setUp()
        self.token = self.admin_token()
        self.pid = self.create_project(self.token, 'Sample')
        instant = self.service._now()
        self.service._now = lambda: instant
        self.path = '/v1/projects/%s/tasks/%s/brief' % (self.pid, TASK)
        backend = object.__new__(web.EndpointBackend)
        backend.actor_namespace = 'http'
        backend._actor_names = lambda *args: {}
        backend._endpoint = self.endpoint
        self.backend.task_brief = backend.task_brief

    def endpoint(self, action, project, actor, args, *rest, extra=None, **kwargs):
        if action == 'bd':
            return dict(returncode=0, stdout=json.dumps([self.chosen[0]]), stderr='')
        self.assertEqual(action, 'brief')
        def run(argv):
            self.assertEqual(argv, ['export', '--all'])
            self.exports += 1
            return ''.join(json.dumps(r) + '\n' for r in self.full)
        run.lifecycle_project = self.journal
        with patch.object(briefing, '_direct_task_rows', return_value=self.selected):
            stdout = briefing.execute(self.tmp_path, self.journal, project, actor, action, args, {}, run,
                                      operators=verification.OPS, web_items=bool((extra or {}).get('web_brief_items')))
        return dict(returncode=0, stdout=stdout, stderr='')

    def compare(self, chosen, journal):
        self.journal = journal
        self.chosen = chosen
        self.full = chosen + [dict(id='unused', issue_type='task', title='Other', status='open',
                                  comments=[dict(id='unrelated', text='Ordinary task')])]
        self.exports = 0
        self.selected = None
        old = self.request('GET', self.path, token=self.token)
        self.assertEqual(old.status, 200, old.data)
        self.assertEqual(self.exports, 1)
        self.selected = chosen
        new = self.request('GET', self.path, token=self.token)
        self.assertEqual(new.status, 200, new.data)
        self.assertEqual(old.body, new.body)
        self.assertEqual(self.exports, 1)
        return new.data

    def test_requirement_capability_proposal_and_superseded_decision(self):
        data = self.compare(linked_rows(), self.tmp_path)
        links = next(iter(data['checkpoint']['pointer_items'].values()))['pointers']
        self.assertEqual(links[-1]['state'], 'superseded')
        self.assertEqual(len(links), 5)

    def test_verification_from_a_closed_task_before_and_after_revert(self):
        case = verification.VerificationCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.accept()
        case.verify(missing=['review_workflow.py::execute'])
        case.verify(actor=verification.OPERATOR, operator=True, commit=verification.INTEGRATED)
        case.sync()
        related = case.fixture.rows[0]
        related.update(status='closed', issue_type='task')
        target = rows()
        target[0]['labels'] = ['review']
        for state in ('verified', 'drifted'):
            if state == 'drifted':
                case.fixture.operator_revert(verification.follow.revert_payload(contribution=case.contribution))
                case.sync()
            self.assertEqual(case.state()['state'], state)
            chosen = target + case.native.rows
            self.compare(chosen, case.journal)
            attention = briefing.brief(chosen, self.pid, TASK, operators=verification.OPS, journal=case.journal)['attention']
            self.assertEqual(next(item['verification'] for item in attention if item['kind'] == 'capability'), state)


class Overdue(waits._WaitingHttpBase):
    def test_minimal_only_omits_live_nonzero_summary(self):
        self._plant_wait(self.task_coord, self.backend.state['tasks'][self.task_coord]['assignee'], waiting_on='coordinator', hours_ago=8)
        path = '/v1/projects/' + self.project
        full = self.request('GET', path, token=self.admin)
        short = self.request('GET', path, token=self.admin, headers={'Prefer': 'return=minimal'})
        again = self.request('GET', path, token=self.admin)
        self.assertEqual((full.status, short.status, again.status), (200, 200, 200))
        self.assertEqual(full.body, again.body)
        self.assertEqual(full.data.pop('overdue_escalations')['overdue_count'], 1)
        self.assertEqual(full.data, short.data)
