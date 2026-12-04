"""Slice 2 web UI tests for agent scores (kittrial-5bb.650.4, plan section 7.1 item 3).

Runs ``tests/web_agent_scores.mjs`` under Node against ``tests/web_dom_shim.mjs`` and
a stubbed transport, verifying:

* the ``/p/{pid}/scores`` route beside ``lanes``;
* the project Scores tab (``project.js::scoresPanel``): one ``GET /v1/projects/<pid>/scores``
  answers the three tables (by lane, by (lane, model), by model); the window toggle
  re-reads with ``days`` 7/30/90/all; a lane with nothing assessed reads ``—`` and its
  unassessed count, never a held claim; the filter narrows the rows in hand without
  another read; the scope sentence follows the server's ``scope``; 404 says so;
* the assignment picker (``task.js::assignmentForm``) asks ``include_scores=true`` on
  every roster page and shows the compact line for a scored candidate, the unscored
  note for one with no row, and nothing when the server sent no scores;
* the ``/agents`` score badge (``agents.js::list``) is lazy: the cards render before
  ``GET /v1/scores`` answers, badges fill once it does, a redraw re-applies them with no
  second read, and a refused read leaves them hidden.

Nothing here computes a number: every value asserted is one the stubbed server sent.
"""
import json
import shutil
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

SCORES_READ = ['GET', '/v1/projects/alpha/scores?days=30&limit=100']


class WebAgentScoresTests(unittest.TestCase):
    def setUp(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        import test_http_web
        done = test_http_web.run_node_module(
            self, node, 'await import(process.argv[1])',
            (KIT / 'tests' / 'web_agent_scores.mjs').as_uri(),
            (KIT / 'tests' / 'web_dom_shim.mjs').as_uri(),
            (KIT / 'web' / 'js' / 'api.js').as_uri(),
            (KIT / 'web' / 'js' / 'routes.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'project.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'task.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'agents.js').as_uri())
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        self.seen = json.loads(done.stdout.strip().splitlines()[-1])
        # A section records its own failure instead of raising: none may have failed.
        failures = {key: value for key, value in self.seen.items() if key.endswith('Error')}
        self.assertEqual({}, failures)

    def test_the_scores_route_sits_beside_lanes_in_the_route_table_and_the_section_list(self):
        self.assertEqual({'name': 'scores', 'params': {'pid': 'alpha'}, 'label': 'Scores'}, self.seen['route'])
        routes_js = (KIT / 'web' / 'js' / 'routes.js').read_text(encoding='utf-8')
        self.assertLess(routes_js.index("['lanes', '/p/{pid}/lanes']"), routes_js.index("['scores', '/p/{pid}/scores']"))
        app_js = (KIT / 'web' / 'js' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("['lanes', 'Lanes'],\n      ['scores', 'Scores'],", app_js)
        self.assertIn('scores: project.scoresPage', app_js)

    def test_the_tab_shows_three_tables_from_one_read_and_re_reads_on_a_new_window(self):
        scores = self.seen['scores']
        # The first read is the route's, with the window the tab opens on.
        self.assertEqual([SCORES_READ], scores['first'])
        self.assertEqual({'7': 'false', '30': 'true', '90': 'false', 'all': 'false'}, scores['pressed'])
        self.assertEqual('You see every lane: your role in this project is owner. Window: 30 days. '
                         'Coverage: 12 tasks, 40 comments, 1 skipped as malformed.', scores['banner'])
        tables = {table['kind']: table['rows'] for table in scores['tables']}
        self.assertEqual(['lanes', 'lane_models', 'models'], list(tables))
        self.assertEqual(['session-alpha', 'session-beta'], [row['row'] for row in tables['lanes']])
        self.assertEqual(['session-alpha::glm-5.4'], [row['row'] for row in tables['lane_models']])
        self.assertEqual(['glm-5.4'], [row['row'] for row in tables['models']])
        # A scored lane: what the server counted, in the server's units (a rate in percent, a time as age text).
        self.assertEqual({
            'tasks_delivered': '4', 'tasks_approved': '3', 'mean_rounds': '1.33', 'first_round_approval_rate': '67%',
            'blocking_received': '1', 'note_received': '2', 'blocking_raised': '2', 'reviews_completed': '1',
            'honest_rate': '83.3%', 'unassessed_count': '2', 'median_reply': '30 min',
            'own_move_stalls_total': '1', 'waiting_on_others_overdue': '1',
        }, tables['lanes'][0]['cols'])
        # A lane with nothing assessed: its unassessed count, and no rate invented for it.
        quiet = tables['lanes'][1]['cols']
        self.assertEqual('1', quiet['unassessed_count'])
        for key in ('honest_rate', 'mean_rounds', 'first_round_approval_rate', 'median_reply'):
            self.assertEqual('—', quiet[key], key)
        self.assertEqual('0', quiet['tasks_approved'])

        # Another window is another read with that window; the pressed state follows.
        self.assertEqual(SCORES_READ, scores['after7']['calls'][0])
        self.assertEqual(['GET', '/v1/projects/alpha/scores?days=7&limit=100'], scores['after7']['calls'][1])
        self.assertEqual({'7': 'true', '30': 'false', '90': 'false', 'all': 'false'}, scores['after7']['pressed'])
        self.assertEqual(['GET', '/v1/projects/alpha/scores?days=all&limit=100'], scores['afterAll']['calls'][2])
        self.assertEqual({'7': 'false', '30': 'false', '90': 'false', 'all': 'true'}, scores['afterAll']['pressed'])
        self.assertIn('Window: all time.', scores['afterAll']['banner'])

    def test_the_filter_narrows_the_rows_in_hand_without_another_read(self):
        scores = self.seen['scores']
        self.assertEqual(0, scores['filter']['extraCalls'])
        # A lane by its whole actor; a model by part of its name, on the two tables that carry one.
        self.assertEqual([['lanes', ['session-beta']], ['lane_models', []], ['models', []]], scores['filter']['byActor'])
        self.assertEqual([['lanes', []], ['lane_models', ['session-alpha::glm-5.4']], ['models', ['glm-5.4']]],
                         scores['filter']['byModel'])

    def test_the_scope_sentence_is_the_servers_and_a_missing_read_says_so(self):
        scores = self.seen['scores']
        self.assertEqual('You see your own lanes; installation operators, project owners and coordinators, '
                         'and agents with a coordinator grant see every lane. Window: 30 days. '
                         'Coverage: 12 tasks, 40 comments, 1 skipped as malformed.', scores['ownBanner'])
        self.assertIn('Scores are not served here', scores['missing'])

    def test_the_picker_asks_for_scores_on_every_page_and_shows_the_summary_or_why_none(self):
        picker = self.seen['picker']
        roster = '/v1/projects/alpha/assignment-roster?limit=100&include_scores=true'
        self.assertEqual([['GET', roster], ['GET', roster + '&cursor=cur-2']], picker['calls'])
        self.assertEqual(['', 'session-alpha', 'usr_cora'], picker['options'])
        self.assertEqual('session-alpha', picker['chosen'])
        self.assertEqual({
            'lineHidden': False,
            'line': 'Alpha Worker (session-alpha) — model glm-5.4 · rounds avg 1.33 · 3 approved · honest 5/6 · '
                    'blocking/round 0.2 · median reply 15 min · 1 own-move stalls (30 days)',
            'noteHidden': True, 'note': '',
        }, picker['onScored'])
        self.assertEqual({'lineHidden': True, 'noteHidden': False,
                          'note': 'Cora (usr_cora) — no scored activity in the last 30 days.',
                          'line': picker['onScored']['line']}, picker['onUnscored'])
        self.assertTrue(picker['onUnassigned']['lineHidden'])
        self.assertTrue(picker['onUnassigned']['noteHidden'])
        # A server that sent no scores at all (no scores_window_days) shows neither line.
        self.assertEqual({'lineHidden': True, 'noteHidden': True, 'line': '', 'note': ''}, picker['legacy']['onScored'])
        self.assertEqual(picker['calls'], picker['legacy']['calls'])

    def test_the_agents_badge_is_lazy_kept_across_a_redraw_and_quiet_when_refused(self):
        agents = self.seen['agents']
        read = ['/v1/scores?days=30&limit=50']
        badge = 'Score (30d): rounds avg 1.33 · 3 approved · honest 5/6 · 1 own-move stalls'
        # The cards are drawn while the scores read is still open: nothing waits for it.
        self.assertEqual(2, agents['before']['cards'])
        self.assertEqual(read, agents['before']['scoreCalls'])
        self.assertTrue(all(place['hidden'] for place in agents['before']['badges'].values()))
        # It answers: the scored agent's badge shows the server's numbers; an agent with no row stays unscored.
        self.assertEqual({'session-alpha': {'hidden': False, 'text': badge},
                          'session-quiet': {'hidden': True, 'text': ''}}, agents['after']['badges'])
        # A redraw keeps the badge from the answer in hand, with no second read.
        self.assertEqual(agents['after']['badges'], agents['redrawn']['badges'])
        self.assertEqual(read, agents['redrawn']['scoreCalls'])
        # A refused read: the agents still render, and no badge claims anything.
        self.assertEqual(2, agents['failed']['cards'])
        self.assertTrue(all(place['hidden'] for place in agents['failed']['badges'].values()))
        self.assertEqual(read, agents['failed']['scoreCalls'])


if __name__ == '__main__':
    unittest.main()
