"""Compare complete exports to deliberately reduced, invented task-page inputs."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing as b
import lifecycle
import web_lifecycle
import review_workflow
from test_briefing import PROJECT, TASK, rows, comment, blocker, save_cp
from test_lifecycle import NativeStore
import test_reference_records as refs
import test_capability_records as caps
import test_proposal_records as proposals


def fixture():
    data = rows()
    store = NativeStore().seed()
    data[0].update(labels=store.rows[0]['labels'] + ['calendar', 'review'], issue_type='epic',
                   dependencies=[dict(type='blocks', depends_on_id='other-blocker')])
    data.extend(store.rows[1:])
    data.extend(dict(id='trial-child%d' % i, status='open', issue_type='task', title='Child',
                     dependencies=[dict(type='parent-child', depends_on_id=TASK)],
                     comments=[comment('noise%d' % i, 'unrelated')]) for i in range(300))
    data.append(dict(id='trial-linked', title='Linked', issue_type='decision', status='closed',
                     close_reason='superseded', comments=[comment('linked', 'pointer evidence')]))
    save_cp(data, 'point', open_items=[dict(blocker(), id='i%d' % i, source=(
        'task:trial-linked comment:linked decision:trial-linked task:trial-absent ref:calendar.trading'
        if i == 0 else 'task:trial-absent')) for i in range(12)])
    return data


def outcome(call):
    try:
        return json.dumps(call(), ensure_ascii=False)
    except (ValueError, web_lifecycle.LifecycleError) as exc:
        return type(exc).__name__, getattr(exc, 'status', None), str(exc)


class Projection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    def compare(self, full, reduced):
        def brief(data):
            return b.brief(data, PROJECT, TASK, operators=proposals.OPS, actor=proposals.COORD,
                           journal=self.path)
        self.assertEqual(outcome(lambda: brief(full)), outcome(lambda: brief(reduced)))
        return brief(reduced)

    def test_task_page_dependencies(self):
        data = fixture()
        chosen = data[:3] + [data[-1]]
        narrow = chosen[:3] + [{k: v for k, v in chosen[-1].items()
                                if k in ('id', 'issue_type', 'title', 'status', 'close_reason', 'comments')}]
        result = self.compare(data, narrow)
        self.assertEqual(result['dependencies']['items'][0]['depends_on_id']['text'], 'other-blocker')
        states = result['unresolved']['pointer_items']['i0']['pointers']
        self.assertEqual([v['state'] for v in states[:4]], ['superseded', 'live', 'live', 'unavailable'])
        self.assertNotEqual(b.brief(data[:3], PROJECT, TASK)['unresolved'], result['unresolved'])
        self.assertEqual(result['lifecycle']['implemented']['value'], 'passed')
        self.assertEqual(b.snapshot(data, PROJECT, TASK), b.snapshot(chosen[:3], PROJECT, TASK))
        self.assertEqual(review_workflow.project(b.task_row(data, TASK)),
                         review_workflow.project(b.task_row(data[:1], TASK)))
        for coordinate in (False, True):
            def read(source):
                run = Mock(spec=[], return_value=''.join(json.dumps(r)+'\n' for r in source))
                run.lifecycle_project = self.path
                return web_lifecycle.read(TASK, 'reader', run, self.path, coordinate=coordinate)
            self.assertEqual(read(data), read(data[:3]))

    def test_catalogs_need_comments(self):
        for case, kind in ((refs.ReferenceCase, 'reference-review'), (caps.CapabilityCase, 'capability'),
                           (proposals.ProposalCase, 'proposal-review')):
            with self.subTest(kind=kind):
                f = case()
                f.setUp()
                try:
                    if case is refs.ReferenceCase:
                        f.propose()
                        f.accept(1, f.sha(1))
                    elif case is caps.CapabilityCase:
                        f.propose()
                        f.batch([f.item()])
                    else:
                        f.submit()
                    data = fixture()
                    anchors = [{k: v for k, v in r.items() if k in
                                ('id', 'labels', 'comments', 'issue_type', 'title', 'status', 'description')}
                               for r in f.native.rows if r.get('labels')]
                    result = self.compare(data + f.native.rows, data[:3] + [data[-1]] + anchors)
                    self.assertIn(kind, [item['kind'] for item in result['attention']])
                    self.assertNotIn(kind, [item['kind'] for item in b.brief(
                        data + [dict(a, comments=[]) for a in anchors], PROJECT, TASK)['attention']])
                finally:
                    f.doCleanups()
