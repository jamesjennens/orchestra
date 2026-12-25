"""Tests for kittrial-5bb.714: work.execute's optional parameters are keyword-only.

Pins:
- inspect.signature(work.execute) keeps the six leading parameters as
  POSITIONAL_OR_KEYWORD and marks every parameter after ``run`` as KEYWORD_ONLY,
  with unchanged names, order, and defaults;
- passing a 7th positional argument raises TypeError;
- passing ci_gate in its old (pre-.650.4) 25th positional slot raises TypeError
  at call binding rather than silently binding to another parameter (``full``)
  and leaving ``ci_gate`` as None.
"""
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import work


EXPECTED_LEADING = (
    'path',
    'actor',
    'action',
    'args',
    'attachments',
    'run',
)

EXPECTED_KWONLY = (
    ('operators', None),
    ('verifiers', None),
    ('review_writes', None),
    ('independent_approval', False),
    ('coordinator_writes', False),
    ('owners', None),
    ('verified_web_authority', False),
    ('lanes_scope', 'all'),
    ('provenance_writes', True),
    ('identity_names', None),
    ('comment_authority', None),
    ('authority_state', None),
    ('git_observation', None),
    ('standards_context', None),
    ('rows', None),
    ('attention_service', False),
    ('attention_bound', None),
    ('own_actors', None),
    ('nudges', None),
    ('full', False),
    ('budget_seconds', None),
    ('coordinate_standing', None),
    ('authority_clock', None),
    ('attention_now', None),
    ('waiting_now', None),
    ('ci_gate', None),
    ('external_builder', False),
    ('known_names', None),
    ('wake_status_root', None),
    ('wake_context', None),
    ('owed_actor', None),
)


class WorkExecuteKeywordOnlyTests(unittest.TestCase):
    def test_signature_six_leading_positional_and_rest_keyword_only(self):
        sig = inspect.signature(work.execute)
        params = list(sig.parameters.values())
        expected_names = list(EXPECTED_LEADING) + [name for name, _ in EXPECTED_KWONLY]
        self.assertEqual([p.name for p in params], expected_names)

        for name in EXPECTED_LEADING:
            param = sig.parameters[name]
            self.assertEqual(
                param.kind,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                f'{name} must remain POSITIONAL_OR_KEYWORD',
            )
            self.assertIs(
                param.default,
                inspect.Parameter.empty,
                f'{name} must remain a required parameter without a default',
            )

        for name, expected_default in EXPECTED_KWONLY:
            param = sig.parameters[name]
            self.assertEqual(
                param.kind,
                inspect.Parameter.KEYWORD_ONLY,
                f'{name} (after run) must be KEYWORD_ONLY',
            )
            self.assertEqual(param.default, expected_default, f'{name} default changed')
            self.assertIs(
                type(param.default),
                type(expected_default),
                f'{name} default type changed',
            )

    def test_seventh_positional_argument_raises_type_error(self):
        calls = []

        def stub_run(argv):
            calls.append(argv)
            return ''

        with self.assertRaises(TypeError):
            work.execute(
                Path('.'),
                'alice/session',
                'work',
                ['--help'],
                {},
                stub_run,
                ['alice/session'],
            )
        self.assertEqual(calls, [])

        # Passing the same optional parameter by keyword still works.
        payload = work.execute(
            Path('.'),
            'alice/session',
            'work',
            ['--help'],
            {},
            stub_run,
            operators=['alice/session'],
        )
        self.assertIsInstance(payload, dict)
        self.assertEqual(calls, [])

    def test_old_pre_650_4_positional_ci_gate_help_raises_type_error(self):
        # Pre-.650.4 positional layout had 22 leading params before attention_now (23),
        # waiting_now (24), and ci_gate (25). After .650.4 inserted 6 score params,
        # passing ci_gate at position 25 silently bound `full` while leaving ci_gate=None.
        ci_gate = {'mode': 'off'}

        def noop_run(_argv):
            return ''

        pre_650_4_help_args = (
            Path('.'),
            'reviewer/session',
            'work',
            ['--help'],
            {},
            noop_run,
            ['operator-main'],  # 7: operators
            None,               # 8: verifiers
            True,               # 9: review_writes
            False,              # 10: independent_approval
            False,              # 11: coordinator_writes
            None,               # 12: owners
            False,              # 13: verified_web_authority
            'all',              # 14: lanes_scope
            True,               # 15: provenance_writes
            None,               # 16: identity_names
            None,               # 17: comment_authority
            None,               # 18: authority_state
            None,               # 19: git_observation
            None,               # 20: standards_context
            None,               # 21: rows
            False,              # 22: attention_service
            None,               # 23: (old) attention_now
            None,               # 24: (old) waiting_now
            ci_gate,            # 25: (old) ci_gate -> silently bound `full` on 3f4574c3
        )
        self.assertEqual(len(pre_650_4_help_args), 25)
        with self.assertRaises(TypeError):
            work.execute(*pre_650_4_help_args)

    def test_old_pre_650_4_positional_ci_gate_approve_raises_type_error_not_silent_bind(self):
        # On a review approve call, position-25 ci_gate previously bound `full`,
        # entered execute() with ci_gate=None, invoked run, and raised ValueError
        # ('approve refused: ...'). With keyword-only optionals it must fail at
        # call binding with TypeError and never touch run.
        ci_gate = {'mode': 'off'}
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            issue = {
                'id': 'kittrial-5bb.714',
                'title': 'kwonly test',
                'status': 'open',
                'issue_type': 'task',
                'assignee': 'worker/session',
                'description': '',
                'labels': [],
                'comments': [],
            }
            approve_att = {
                '0': {
                    'flag': '--file',
                    'text': json.dumps({
                        'task': 'kittrial-5bb.714',
                        'operation': 'approve',
                        'contribution': 'c1',
                        'summary': 'ok',
                    }),
                }
            }
            runner_calls = []

            def fake_run(argv):
                runner_calls.append(argv)
                return json.dumps(issue) + '\n'

            pre_650_4_approve_args = (
                proj,
                'reviewer/session',
                'review',
                ['kittrial-5bb.714', '@attachment:0'],
                approve_att,
                fake_run,
                ['operator-main'],  # 7: operators
                None,               # 8: verifiers
                True,               # 9: review_writes
                False,              # 10: independent_approval
                False,              # 11: coordinator_writes
                None,               # 12: owners
                False,              # 13: verified_web_authority
                'all',              # 14: lanes_scope
                True,               # 15: provenance_writes
                None,               # 16: identity_names
                None,               # 17: comment_authority
                None,               # 18: authority_state
                None,               # 19: git_observation
                None,               # 20: standards_context
                None,               # 21: rows
                False,              # 22: attention_service
                None,               # 23: (old) attention_now
                None,               # 24: (old) waiting_now
                ci_gate,            # 25: (old) ci_gate
            )
            self.assertEqual(len(pre_650_4_approve_args), 25)
            with self.assertRaises(TypeError):
                work.execute(*pre_650_4_approve_args)
            self.assertEqual(runner_calls, [])


if __name__ == '__main__':
    unittest.main()
