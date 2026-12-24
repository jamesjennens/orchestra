"""kittrial-5bb.650.5 (PLAN-6505 section 9.1, with the coordinator's ruling of 2026-12-13): the glance view's folds.

Pure: no tracker, no service, a fixed clock. Each fold is checked against the kit read it comes from, on the same
rows: the waits and both stalls against ``waits.read``, the other signals against ``lanes.read``. Exactly two
things carry the stall label (B3); the expected-areas line and the "Not linked:" names follow condition 2.
"""
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import lanes
import program_view
import waits
from program_glance_rows import Rows, expected_entry_rows, expected_history_rows

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
OPERATOR = 'ops-james'


def needed(name):
    found = getattr(program_view, name, None)
    if found is None:
        raise AssertionError('program_view.%s is not there' % name)
    return found


def area():
    """One area: a silent lane, a fresh wait, an overdue wait, a wait older than 14 days that is past due, and a
    lane busy on its own move."""
    r = Rows('qq', NOW)
    r.silent('ivy', 'Ivy quiet task', hours=6)
    r.wait('jo', 'Jo overdue wait', 'coordinator', 3, expect_by=r.ago(1))
    r.wait('kim', 'Kim fresh wait', 'coordinator', 0.1, expect_by=r.ahead(2))
    r.wait('lee', 'Lee old wait', 'coordinator', 24 * 15, expect_by=r.ago(24 * 14))
    r.busy('mo', 'Mo busy task', written_hours=0.5)
    return r.rows


#: The waits read the glance view makes: whole pages of the waiting read's groups (its own maximum, 200).
WAITS_ARGS = ['--limit', '200', '--silent-limit', '200']


def reads(rows, actor='op', scope='all'):
    waiting = waits.read(rows, actor, {}, list(WAITS_ARGS), now=NOW, scope=scope, project='qq')
    page = lanes.read(rows, actor, {}, ['--idle-minutes', '15', '--limit', '50'], now=NOW, scope=scope)
    return waiting, page


class WaitTests(unittest.TestCase):

    def test_wait_rows_are_the_waiting_reads_rows_with_who_and_since(self):
        waiting, page = reads(area())
        block = needed('glance_block')(waiting, page)
        shown = block['waits']
        self.assertEqual((waiting['total'], waiting['overdue_count']), (shown['total'], shown['overdue_count']))
        self.assertEqual([(w['task'], w['lane'], w['waiting_on'], w['started_at'], w['age_seconds'], w['expect_by'],
                           w['overdue']) for w in waiting['items']],
                         [(w['task'], w['lane'], w['waiting_on'], w['since'], w['age_seconds'], w['expect_by'],
                           w['overdue']) for w in shown['items']])
        self.assertEqual(['Jo overdue wait', 'Kim fresh wait'], [w['title'] for w in shown['items']])
        self.assertEqual('all', shown['scope'])

    def test_waits_under_own_are_the_waiting_reads_own_rows(self):
        waiting, page = reads(area(), actor='jo', scope='own')
        shown = needed('glance_block')(waiting, page)['waits']
        self.assertEqual(['jo'], [w['lane'] for w in shown['items']])
        self.assertEqual(('own', 1, 1), (shown['scope'], shown['total'], shown['overdue_count']))


class StallTests(unittest.TestCase):

    def test_exactly_two_kinds_carry_the_stall_label(self):
        waiting, page = reads(area())
        block = needed('glance_block')(waiting, page)
        stalls = block['stalls']
        self.assertEqual({'silent-lane', 'overdue-wait'}, {item['kind'] for item in stalls['items']})
        self.assertTrue(all(item['label'] == 'stall' for item in stalls['items']))
        self.assertGreater(block['signals']['idle_moves'], 0)
        self.assertGreater(block['signals']['long_waits'], 0)
        self.assertGreater(block['signals']['stale_waits'], 0)
        text = json.dumps({k: v for k, v in block.items() if k != 'stalls'})
        self.assertNotIn('stall', text)
        self.assertEqual({'idle-move', 'long-wait', 'stale-wait'},
                         {item['kind'] for item in block['signals']['items']} - {'lane-fault'})
        self.assertEqual(('silent-lane', 'overdue-wait'), needed('STALL_KINDS'))

    def test_each_count_equals_its_source(self):
        waiting, page = reads(area())
        block = needed('glance_block')(waiting, page)
        stalls, signals = block['stalls'], block['signals']
        self.assertEqual(waiting['silent_count'], stalls['silent_lanes'])
        self.assertEqual(waiting['overdue_count'] + sum(1 for w in waiting['stale'] if w['overdue']),
                         stalls['overdue_waits'])
        self.assertEqual(stalls['silent_lanes'] + stalls['overdue_waits'], stalls['total'])
        self.assertEqual((page['flags']['your_move_idle'], page['flags']['waiting_too_long'],
                          page['flags']['needs_investigation'], waiting['stale_count']),
                         (signals['idle_moves'], signals['long_waits'], signals['lane_faults'],
                          signals['stale_waits']))
        self.assertTrue(stalls['complete'])

    def test_an_overdue_wait_older_than_fourteen_days_is_still_a_stall(self):
        waiting, page = reads(area())
        self.assertEqual(1, waiting['overdue_count'])           # the kit's count leaves the stale wait out
        stalls = needed('glance_block')(waiting, page)['stalls']
        self.assertEqual(2, stalls['overdue_waits'])
        self.assertIn('Lee old wait', [item['title'] for item in stalls['items'] if item['kind'] == 'overdue-wait'])

    def test_stall_and_signal_rows_carry_since_from_their_reads(self):
        waiting, page = reads(area())
        block = needed('glance_block')(waiting, page)
        silent = {s['task']: s['started_at'] for s in waiting['silent']}
        waits_since = {w['task']: w['started_at'] for w in waiting['items'] + waiting['stale']}
        for item in block['stalls']['items']:
            source = silent if item['kind'] == 'silent-lane' else waits_since
            self.assertEqual(source[item['task']], item['since'], item)
        held = {h['task']: h for lane in page['items'] for h in lane['held']}
        for item in block['signals']['items']:
            if item['kind'] == 'idle-move':
                self.assertEqual(held[item['task']]['holder_last_write_at'], item['since'])
            elif item['kind'] == 'long-wait':
                self.assertEqual(held[item['task']]['state_since'], item['since'])
            elif item['kind'] == 'stale-wait':
                self.assertEqual(waits_since[item['task']], item['since'])

    def test_a_lane_fault_is_a_signal_never_a_stall(self):
        page = {'scope': 'all', 'flags': {'needs_investigation': 1},
                'items': [{'lane': 'nell', 'actor': 'nell', 'held': [],
                           'needs_investigation': {'task': 'qq-9', 'since': '2026-12-20T08:00:00Z',
                                                   'age_seconds': 14400}}]}
        block = needed('glance_block')({}, page)
        self.assertEqual(1, block['signals']['lane_faults'])
        self.assertEqual(['lane-fault'], [item['kind'] for item in block['signals']['items']])
        self.assertNotIn('label', block['signals']['items'][0])
        self.assertEqual(0, block['stalls']['total'])


class CapTests(unittest.TestCase):

    def test_every_list_is_cut_to_its_cap_and_keeps_its_total(self):
        r = Rows('qq', NOW)
        for n in range(9):
            r.silent('s%d' % n, 'quiet %d' % n, hours=6 + n)
            r.wait('w%d' % n, 'overdue %d' % n, 'coordinator', 3 + n, expect_by=r.ago(1))
        waiting, page = reads(r.rows)
        block = needed('glance_block')(waiting, page)
        cap = 5
        self.assertEqual(cap, program_view.GLANCE_ROWS_MAX)
        for section in ('waits', 'stalls', 'signals'):
            self.assertLessEqual(len(block[section]['items']), cap, section)
        self.assertEqual((9, 9, 18), (block['stalls']['silent_lanes'], block['stalls']['overdue_waits'],
                                      block['stalls']['total']))
        self.assertEqual(9, block['waits']['total'])
        self.assertEqual(5, len(block['stalls']['items']))
        # oldest first: the five oldest of the eighteen
        self.assertEqual(sorted(item['since'] for item in block['stalls']['items']),
                         [item['since'] for item in block['stalls']['items']])


class ExpectedAreaTests(unittest.TestCase):

    def test_the_expected_areas_line_is_read_from_the_accepted_entry_only(self):
        read = needed('expected_areas')
        self.assertEqual({'state': 'ok', 'areas': ['north', 'south', 'west']},
                         read(expected_entry_rows('Expected areas: north, south, west'), [OPERATOR]))
        self.assertEqual({'state': 'none', 'areas': []},
                         read(expected_entry_rows('Expected areas: north', accepted=False), [OPERATOR]))
        self.assertEqual({'state': 'none', 'areas': []}, read([], [OPERATOR]))
        # an acceptance by someone who is no operator is inert: nothing is expected
        self.assertEqual('none', read(expected_entry_rows('Expected areas: north'), [])['state'])

    def test_the_live_accepted_revision_counts_under_a_newer_draft_or_inert_acceptance(self):
        # r2 (A-06, agy F5): the catalog keeps the live accepted record when a newer revision is a draft or carries
        # only inert acceptance evidence; that record is the expected list. A draft alone still counts for nothing.
        import reference_records
        read = needed('expected_areas')
        for newer in ('draft', 'inert'):
            rows = expected_history_rows('Expected areas: north, south', 'Expected areas: west', newer)
            entry = next(e for e in reference_records.catalog(rows, [OPERATOR])[0]
                         if e.get('key') == 'dashboard.expected-areas')
            self.assertEqual(('accepted', newer == 'inert'), (entry['state'], bool(entry.get('acceptance_inert'))),
                             newer)
            self.assertEqual({'state': 'ok', 'areas': ['north', 'south']}, read(rows, [OPERATOR]), newer)
        # with the second operator listed too, revision 2 is live and is the list
        rows = expected_history_rows('Expected areas: north, south', 'Expected areas: west', 'inert')
        self.assertEqual({'state': 'ok', 'areas': ['west']}, read(rows, [OPERATOR, 'ops-gone']))
        # neither revision live: nothing is expected
        self.assertEqual({'state': 'none', 'areas': []}, read(rows, []))

    def test_a_line_that_does_not_read_exactly_is_unreadable_never_guessed(self):
        read = needed('expected_areas')
        for statement in ('Expected areas: north,south', 'Expected areas: north, north', 'Expected areas: North',
                          'Expected areas: north\nExpected areas: south', 'Expected areas: north, ',
                          'expected areas: north', 'Expected areas: ' + ', '.join('a%02d' % n for n in range(51))):
            self.assertEqual({'state': 'unreadable', 'areas': []},
                             read(expected_entry_rows(statement), [OPERATOR]), statement)

    def test_not_linked_names_each_expected_area_with_no_accepted_link(self):
        names = needed('not_linked')
        expected = {'state': 'ok', 'areas': ['im2', 'north', 'south', 'west', 'east', 'far', 'bound']}
        sides = {'north': 'in', 'south': 'in', 'east': 'left', 'far': 'in', 'bound': 'in', 'gone': 'in'}
        states = {'north': 'linked', 'south': 'one-sided', 'east': 'left', 'bound': 'not-checked'}
        # im2 and west have no entry; south is one-sided; east has left; far is on another page with its side in
        # (named only from the program's side: not named); bound is not-checked (nothing known: not named).
        self.assertEqual(['im2', 'south', 'west', 'east'], names(expected, sides, states))
        self.assertEqual([], names({'state': 'unreadable', 'areas': []}, sides, states))
        self.assertEqual([], names({'state': 'none', 'areas': []}, sides, states))

    def test_cards_follow_the_expected_order_within_a_page(self):
        order = needed('order_by_expected')
        page = [('alpha', 1), ('gui', 2), ('im2', 3), ('jjbp', 4), ('zeta', 5)]
        self.assertEqual(['jjbp', 'im2', 'gui', 'alpha', 'zeta'],
                         [a for a, _ in order(page, {'state': 'ok', 'areas': ['jjbp', 'conn', 'im2', 'gui']})])
        self.assertEqual([a for a, _ in page], [a for a, _ in order(page, {'state': 'none', 'areas': []})])


class AnswerTests(unittest.TestCase):

    def test_the_glance_view_reads_whole_pages_of_the_waiting_read(self):
        needed('glance_block')
        self.assertEqual(tuple(WAITS_ARGS), tuple(program_view.GLANCE_WAITS_ARGS))
        self.assertEqual(200, waits.WAITING_LIMIT_MAX)

    def test_the_glance_answer_reads_no_full_view_section(self):
        answer = needed('glance_answer')('prog', [], 0, 0, 50, {'state': 'ok', 'areas': ['im2']}, ['im2'])
        self.assertEqual('glance', answer['view'])
        for section in ('interfaces', 'requirements', 'decisions', 'suggestions'):
            self.assertEqual('not-read', answer[section]['state'], section)
        self.assertEqual({'state': 'ok', 'areas': ['im2'], 'label': 'Not linked:', 'not_linked': ['im2']},
                         answer['expected'])

    def test_a_glance_row_has_counts_no_lane_rows_and_the_block(self):
        waiting, page = reads(area())
        block = needed('glance_block')(waiting, page)
        row = needed('glance_area_row')('qq', 'linked', area(), page, block)
        self.assertEqual([], row['lanes_rows'])
        self.assertEqual(page['total'], row['lanes_total'])
        self.assertIsNone(row['lanes_more'])
        self.assertIs(block, row['glance'])
        self.assertEqual(program_view.area_details(area(), page['flags'], None)['open_tasks'], row['open_tasks'])

    def test_the_block_reads_no_clock_of_its_own(self):
        first = json.dumps(needed('glance_block')(*reads(area())), sort_keys=True)
        second = json.dumps(needed('glance_block')(*reads(area())), sort_keys=True)
        self.assertEqual(first, second)


if __name__ == '__main__':
    unittest.main()
