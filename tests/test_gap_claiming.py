"""Gap tests closing baseline mutation survivors in claiming.py."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import claiming  # noqa: E402


class ClaimingGapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / 'proj-a'
        self.project.mkdir()

    def _valid_record(self, **overrides):
        rec = {
            'schema_version': claiming.SCHEMA_VERSION,
            'claiming': 'open',
            'set_by': 'coord-1',
            'set_at': '2026-10-20T17:00:00Z',
            'set_via': 'host',
            'previous': None,
            'history': [],
        }
        rec.update(overrides)
        return rec

    def test_validate_refuses_wrong_schema_missing_attribution_and_corrupt_history(self):
        cases = (
            ('wrong schema_version', {'schema_version': 2}),
            ('missing set_by', {'set_by': '   '}),
            ('missing set_at', {'set_at': ''}),
            ('missing set_via', {'set_via': None}),
            ('history is dict not list', {'history': {}}),
            ('history is None not list', {'history': None}),
            ('history contains non-dict', {'history': ['bad-entry']}),
            ('history entry has invalid claiming', {'history': [{'claiming': 'unknown'}]}),
        )
        target = claiming.path(self.project)
        for label, patch in cases:
            with self.subTest(case=label):
                bad = self._valid_record(**patch)
                with self.assertRaises(ValueError):
                    claiming.validate(bad)
                target.write_text(json.dumps(bad), encoding='utf-8')
                state = claiming.read(self.project)
                self.assertEqual(('assigned', 'damaged'), (state['claiming'], state['source']))

    def test_previous_survives_two_writes_and_restore(self):
        target = claiming.path(self.project)
        for start in ('absent', 'damaged'):
            with self.subTest(start=start):
                if start == 'damaged':
                    target.write_text('broken', encoding='utf-8')
                first = claiming.write(self.project, 'assigned', 'owner', via=None, at=None)
                self.assertIsNone(claiming.backup_record(self.project)['previous'])
                claiming.write(self.project, 'open', 'operator', via='web')
                expected = {'claiming': 'assigned', 'set_by': 'owner',
                            'set_at': first['set_at'], 'set_via': 'host'}
                state = claiming.read(self.project)
                self.assertEqual(('record', 'open'), (state['source'], state['claiming']))
                self.assertEqual(expected, state['previous'])
                self.assertEqual(expected, claiming.restore_record(claiming.backup_record(self.project))['previous'])

    def test_previous_is_optional_and_only_public_fields_are_read(self):
        target = claiming.path(self.project)
        record = self._valid_record()
        del record['previous']
        target.write_text(json.dumps(record), encoding='utf-8')
        state = claiming.read(self.project)
        self.assertEqual(('record', None), (state['source'], state['previous']))
        previous = {'claiming': 'assigned', 'set_by': 'owner', 'set_at': record['set_at'], 'set_via': 'web'}
        record['previous'] = dict(previous, set_by=' owner ', extra={'private': True})
        target.write_text(json.dumps(record), encoding='utf-8')
        self.assertEqual(previous, claiming.read(self.project)['previous'])

    def test_refusal_says_when_the_previous_entry_is_the_invalid_one(self):
        previous = {'claiming': 'open', 'set_by': 'owner', 'set_at': '2026-01-01T00:00:00Z', 'set_via': 'web'}
        for field in previous:
            with self.subTest(field=field):
                broken = {key: value for key, value in previous.items() if key != field}
                with self.assertRaisesRegex(ValueError, 'in previous$'):
                    claiming.validate(self._valid_record(previous=broken))
        with self.assertRaisesRegex(ValueError, '^Invalid claiming value$'):
            claiming.validate(self._valid_record(claiming='other', previous=previous))

    def test_invalid_previous_is_damaged_and_refused_on_restore(self):
        valid = {'claiming': 'assigned', 'set_by': 'owner', 'set_at': 'then', 'set_via': 'host'}
        invalid = [False, [], 'open', {}, dict(valid, claiming='unknown')]
        for key in valid:
            invalid.append({k: v for k, v in valid.items() if k != key})
            for value in (None, '  ', 1):
                invalid.append(dict(valid, **{key: value}))
        for previous in invalid:
            with self.subTest(previous=previous):
                record = self._valid_record(previous=previous)
                with self.assertRaises(ValueError):
                    claiming.validate(record)
                with self.assertRaises(ValueError):
                    claiming.restore_record(record)
                text = json.dumps(record)
                claiming.path(self.project).write_text(text, encoding='utf-8')
                self.assertEqual({'text': text}, claiming.backup_record(self.project))
                state = claiming.read(self.project)
                self.assertEqual(('assigned', 'damaged', None),
                                 (state['claiming'], state['source'], state['previous']))

    def test_schema_version_must_be_an_integer(self):
        for version in (True, 1.0):
            with self.subTest(version=version):
                with self.assertRaises(ValueError):
                    claiming.validate(self._valid_record(schema_version=version))

    def test_history_retains_latest_entries_in_order(self):
        total_writes = claiming.HISTORY_LIMIT + 5
        for idx in range(total_writes):
            value = 'assigned' if idx % 2 == 0 else 'open'
            claiming.write(
                self.project,
                value,
                'actor-%02d' % idx,
                via='host',
                at='2026-10-20T17:%02d:00Z' % idx,
            )
        state = claiming.read(self.project)
        self.assertEqual(claiming.HISTORY_LIMIT, len(state['history']))
        expected_actors = ['actor-%02d' % idx
                           for idx in range(total_writes - 1 - claiming.HISTORY_LIMIT, total_writes - 1)]
        self.assertEqual(expected_actors, [entry['set_by'] for entry in state['history']])

    def test_actor_and_route_are_stripped_and_bounded(self):
        long_actor = 'a' * claiming.MAX_SET_BY
        padded_actor = '  ' + long_actor + '  '
        res = claiming.write(
            self.project,
            'assigned',
            padded_actor,
            via='  web  ',
            at='  2026-10-20T17:00:00Z  ',
        )
        self.assertEqual(long_actor, res['set_by'])
        self.assertEqual('web', res['set_via'])
        self.assertEqual('2026-10-20T17:00:00Z', res['set_at'])
        oversized = '  ' + ('b' * (claiming.MAX_SET_BY + 50)) + '  '
        res_capped = claiming.write(
            self.project,
            'open',
            oversized,
            via='host',
            at='2026-10-20T17:01:00Z',
        )
        self.assertEqual('b' * claiming.MAX_SET_BY, res_capped['set_by'])
        self.assertEqual(claiming.MAX_SET_BY, len(res_capped['set_by']))
        # The record keeps who set the value: real actor names are never cut.
        for actor in ('session-0123abcd-0123-4567-89ab-0123456789ab/lane-1',
                      'agent_0123456789abcdef/sub0', 'usr_0123456789abcdef'):
            with self.subTest(actor=actor):
                self.assertEqual(actor, claiming.write(self.project, 'open', actor, via='web',
                                                       at='2026-10-20T17:02:00Z')['set_by'])

    def test_write_refuses_blank_actor_without_creating_setting_file(self):
        for actor in ('', '   ', None):
            with self.subTest(actor=repr(actor)):
                with self.assertRaises(ValueError):
                    claiming.write(self.project, 'assigned', actor, at='2026-10-20T17:00:00Z')
        self.assertFalse(claiming.path(self.project).exists())


if __name__ == '__main__':
    unittest.main()
