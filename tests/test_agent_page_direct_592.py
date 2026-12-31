"""kittrial-5bb.592 r5: the Agents page's direct read, its pure parts (no bd needed).

Plan v2 VERIFIED 2026-12-03 14:53Z (V1-V6) under PM decision 01a23c55-2fe9 (a-f), with ruling R1-R5 (15:33Z).
- The SQL text is built only from VALIDATED project database names and constants: no request value, no task id, no
  user input reaches it (b, V2). A database name that is not [a-z][a-z0-9_]{1,63} is refused.
- Every statement runs inside START TRANSACTION READ ONLY ... COMMIT (a).
- Every query answers exactly ONE row, tagged '<project>/<kind>', so an empty result can never shift the answers
  (an empty SELECT prints {} exactly like START TRANSACTION on the pinned dolt). Answers are matched by tag.
- Rows come back in the shape `bd export` writes: timestamps 'YYYY-MM-DDTHH:MM:SSZ', empty fields omitted, labels a
  list, dependencies with depends_on_id (and the other side's status as depends_on_status), comments as dicts.
- T, the index time, is the database's UTC_TIMESTAMP (V4), floored to the second, minus one second.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402


class TheBatch(unittest.TestCase):
    def batch(self, projects=(('alpha', 'alpha'), ('beta', 'beta')), index=None):
        return direct.build_batch(list(projects), index or {})

    def test_one_read_only_transaction_around_every_statement(self):
        sql = self.batch()
        lines = [line for line in sql.strip().split('\n') if line.strip()]
        self.assertEqual('START TRANSACTION READ ONLY;', lines[0])
        self.assertEqual('COMMIT;', lines[-1])
        self.assertEqual(1, sql.count('START TRANSACTION'))
        import re
        for word in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'DROP', 'ALTER', 'CREATE', 'GRANT', 'CALL', 'SET', 'LOAD', 'TRUNCATE'):
            self.assertIsNone(re.search(r'(?<![A-Z_`])%s(?![A-Z_`])' % word, sql.upper()), word)

    def test_every_query_is_one_tagged_row(self):
        sql = self.batch()
        queries = [line for line in sql.split('\n') if line.startswith('SELECT')]
        self.assertTrue(queries)
        for query in queries:
            self.assertRegex(query, r"^SELECT '(?:_|[a-z][a-z0-9_]*)/[a-z_]+' AS q, ")
        tags = [query.split("'")[1] for query in queries]
        self.assertEqual(len(tags), len(set(tags)))
        self.assertIn('_/clock', tags)

    def test_only_validated_database_names_reach_the_sql(self):
        for bad in ('Alpha', 'al-pha', 'a`b', "a'b", 'a b', '1alpha', 'a;DROP', '', 'x' * 65):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                self.batch(projects=[('alpha', bad)])
        sql = self.batch(projects=[('alpha', 'alpha_db')])
        self.assertIn('`alpha_db`.', sql)
        self.assertNotIn('`beta`', sql)                        # only the projects given

    def test_no_value_from_outside_reaches_the_sql(self):
        # The index's own ids and times are the only non-constant inputs, and they are validated as such.
        index = {'alpha': {'t': '2026-12-03 16:00:00', 'closed_open': ['alpha-s00001', 'alpha-abc.1']}}
        sql = self.batch(projects=[('alpha', 'alpha')], index=index)
        self.assertIn("'alpha-s00001'", sql)
        for bad_id in ("x'); DROP TABLE issues; --", 'a b', 'Ä'):
            with self.subTest(id=bad_id), self.assertRaises(ValueError):
                self.batch(projects=[('alpha', 'alpha')], index={'alpha': {'t': '2026-12-03 16:00:00', 'closed_open': [bad_id]}})
        for bad_t in ("2026-12-03'; --", '2026-13-03 16:00:00x', None, 7):
            with self.subTest(t=bad_t), self.assertRaises(ValueError):
                self.batch(projects=[('alpha', 'alpha')], index={'alpha': {'t': bad_t, 'closed_open': []}})


class TheAnswer(unittest.TestCase):
    def test_answers_are_matched_by_tag_and_an_empty_result_cannot_shift_them(self):
        out = ('{}\n\n'
               '{"rows": [{"j":[],"q":"alpha/issues"}]}\n'
               '{}\n'
               '{"rows": [{"j":[{"id":"beta-1"}],"q":"beta/issues"}]}\n')
        parsed = direct.parse_answer(out)
        self.assertEqual([], parsed['alpha/issues'])
        self.assertEqual([{'id': 'beta-1'}], parsed['beta/issues'])

    def test_a_server_mode_answer_carries_the_array_as_json_text(self):
        # In server mode the dolt client prints a JSON column as JSON TEXT ("j":"[...]"); embedded mode embeds it.
        text = json.dumps({'rows': [{'q': 'alpha/issues', 'j': json.dumps([{'id': 'alpha-1'}])}]})
        self.assertEqual({'alpha/issues': [{'id': 'alpha-1'}]}, direct.parse_answer(text))
        for bad in ('null', '{}', 'not json', '"x"'):
            with self.subTest(text=bad), self.assertRaises(ValueError):
                direct.parse_answer(json.dumps({'rows': [{'q': 'alpha/issues', 'j': bad}]}))

    def test_a_null_or_non_array_answer_is_refused_never_read_as_empty(self):
        # PM e: never a silently partial table. A real-shape probe returned an empty answer for a project with 180
        # active rows; the parser had turned a non-array into []. Only a JSON array is an answer.
        for value in ('null', '{}', '"x"', '7'):
            with self.subTest(j=value), self.assertRaises(ValueError):
                direct.parse_answer('{"rows": [{"j":%s,"q":"alpha/issues"}]}' % value)

    def test_a_missing_or_repeated_tag_is_refused(self):
        with self.assertRaises(ValueError):
            direct.parse_answer('{"rows": [{"j":[],"q":"alpha/issues"}]}\n{"rows": [{"j":[],"q":"alpha/issues"}]}')
        with self.assertRaises(ValueError):
            direct.parse_answer('{"rows": [{"j":[],"x":"alpha/issues"}]}')
        with self.assertRaises(ValueError):
            direct.parse_answer('not json')


class TheRows(unittest.TestCase):
    def test_rows_take_the_shape_bd_export_writes(self):
        # One nested answer per project ('<p>/rows'): each issue carries its labels, dependencies (with the other
        # side's status), comments and dependent count, read by correlated subqueries in the same statement.
        answer = {'alpha/rows': [{
            'id': 'alpha-1', 'title': 'probe main', 'status': 'open', 'priority': 2, 'issue_type': 'task',
            'assignee': 'someone', 'description': '', 'created_at': '2026-12-03 18:47:44.000000', 'created_by': 'opusw',
            'updated_at': '2026-12-03 18:47:57.000000', 'closed_at': None, 'metadata': {},
            '_labels': ['alpha'],
            '_deps': [{'issue_id': 'alpha-1', 'depends_on_issue_id': 'alpha-2', 'type': 'blocks',
                       'created_at': '2026-12-03 13:47:48.000000', 'created_by': 'opusw', 'metadata': {},
                       'id': 'dep-uuid', 'depends_on_status': 'closed'}],
            '_comments': [{'id': 'c-1', 'issue_id': 'alpha-1', 'author': 'opusw', 'text': 'hello comment',
                           'created_at': '2026-12-03 18:47:54.000000'}],
            '_blocking_dependents': 0}, {
            'id': 'alpha-2', 'title': 'blocker', 'status': 'open', 'priority': 0, 'issue_type': 'task',
            'created_at': '2026-12-03 18:47:38.000000', 'created_by': 'opusw', 'updated_at': '2026-12-03 18:47:38.000000',
            '_labels': None, '_deps': [], '_comments': None, '_blocking_dependents': 1}]}
        rows = direct.export_rows(answer, 'alpha')
        self.assertEqual([{
            '_type': 'issue', 'id': 'alpha-1', 'title': 'probe main', 'status': 'open', 'priority': 2, 'issue_type': 'task',
            'assignee': 'someone', 'created_at': '2026-12-03T18:47:44Z', 'created_by': 'opusw',
            'updated_at': '2026-12-03T18:47:57Z', 'labels': ['alpha'],
            'dependencies': [{'issue_id': 'alpha-1', 'depends_on_id': 'alpha-2', 'type': 'blocks',
                              'created_at': '2026-12-03T13:47:48Z', 'created_by': 'opusw', 'metadata': '{}',
                              'depends_on_status': 'closed'}],
            'comments': [{'id': 'c-1', 'issue_id': 'alpha-1', 'author': 'opusw', 'text': 'hello comment',
                          'created_at': '2026-12-03T18:47:54Z'}],
            'dependency_count': 1, 'dependent_count': 0, 'comment_count': 1}, {
            '_type': 'issue', 'id': 'alpha-2', 'title': 'blocker', 'status': 'open', 'priority': 0, 'issue_type': 'task',
            'created_at': '2026-12-03T18:47:38Z', 'created_by': 'opusw', 'updated_at': '2026-12-03T18:47:38Z',
            'dependency_count': 0, 'dependent_count': 1, 'comment_count': 0}], rows)

    def test_the_integer_flags_bd_export_omits_at_zero_are_omitted(self):
        # The real-shape probe against `bd export --all`: these six were the only difference (0 here, absent there).
        flags = {'compaction_level': 0, 'ephemeral': 0, 'is_template': 0, 'no_history': 0, 'pinned': 0, 'timeout_ns': 0}
        base = {'title': 't', 'issue_type': 'task', 'created_at': '2026-12-04 10:00:00.000000',   # r8/r9: required
                'updated_at': '2026-12-04 10:00:00.000000',
                '_labels': None, '_deps': None, '_comments': None, '_blocking_dependents': 0}
        row = direct.export_rows({'alpha/rows': [dict(base, id='alpha-1', status='open', priority=0, **flags)]}, 'alpha')[0]
        self.assertEqual([], [k for k in flags if k in row])
        self.assertEqual(0, row['priority'])                   # priority 0 is written by bd export: kept
        kept = direct.export_rows({'alpha/rows': [dict(base, id='alpha-1', status='open', priority=0, pinned=1,
                                                       timeout_ns=5)]}, 'alpha')[0]
        # A-KS34-05 (M-R7): bd exports the flag as true, not as 1, and 1 == True in Python.
        self.assertIs(True, kept['pinned'])
        self.assertEqual(5, kept['timeout'])
        self.assertIs(int, type(kept['timeout']))
        self.assertNotIn('timeout_ns', kept)

    def test_each_project_is_two_statements_its_rows_and_its_guard(self):
        sql = direct.build_batch([('alpha', 'alpha')], {'alpha': {'t': '2026-12-03 16:00:00', 'closed_open': []}})
        tags = [line.split("'")[1] for line in sql.split('\n') if line.startswith('SELECT')]
        self.assertEqual(['_/clock', 'alpha/rows', 'alpha/guard', 'alpha/dirty'], tags)   # r10: and its working set

    def test_the_index_time_is_the_database_utc_clock_floored_less_one_second(self):
        self.assertEqual('2026-12-03 16:21:31', direct.index_time('2026-12-03 16:21:32.147162'))
        with self.assertRaises(ValueError):
            direct.index_time('2026-12-03T16:21:32')



class TheJsonColumns(unittest.TestCase):
    """The two JSON-typed columns read (issues.metadata, dependencies.metadata) are what others wrote and can nest.
    They come as text (CAST ... AS CHAR), so the answer's own nesting is the query's (fixed, shallow) and the fast C
    parser reads it; each metadata text is parsed alone with the guard (record_json.loads)."""

    def test_the_batch_reads_the_json_columns_as_text(self):
        sql = direct.build_batch([('alpha', 'alpha')], {'alpha': {'t': '2026-12-03 16:00:00', 'closed_open': []}})
        self.assertIn('CAST(i.`metadata` AS CHAR)', sql)
        self.assertIn('CAST(x.`metadata` AS CHAR)', sql)
        self.assertNotIn("'metadata', i.`metadata`", sql)
        self.assertNotIn("'metadata', x.`metadata`", sql)

    def row(self, issue_meta, dep_meta):
        return {'alpha/rows': [{'id': 'alpha-1', 'status': 'open', 'priority': 2, 'metadata': issue_meta, 'title': 't',
                                'issue_type': 'task', 'created_at': '2026-12-04 10:00:00.000000',
                                'updated_at': '2026-12-04 10:00:00.000000',
                                '_labels': None, '_comments': None, '_blocking_dependents': 0,
                                '_deps': [{'issue_id': 'alpha-1', 'depends_on_issue_id': 'alpha-2', 'type': 'blocks',
                                           'metadata': dep_meta, 'depends_on_status': 'open'}]}]}

    def test_metadata_text_is_read_back_as_before(self):
        with self.assertRaises(ValueError):
            direct.export_rows(self.row('{}', '{"a": 1}'), 'alpha')
        row = direct.export_rows(self.row('{"k": [1, {"n": 2}]}', '{"a": true}'), 'alpha')[0]
        self.assertEqual({'k': [1, {'n': 2}]}, row['metadata'])
        self.assertEqual('{"a":true}', row['dependencies'][0]['metadata'])
        empty = direct.export_rows(self.row('{}', '{}'), 'alpha')[0]
        self.assertNotIn('metadata', empty)
        self.assertEqual('{}', empty['dependencies'][0]['metadata'])

    def test_deeply_nested_metadata_is_refused_not_parsed(self):
        deep = '[' * 300 + ']' * 300
        for issue_meta, dep_meta in ((deep, '{}'), ('{}', deep)):
            with self.subTest(issue=issue_meta[:3], dep=dep_meta[:3]), self.assertRaises(ValueError):
                direct.export_rows(self.row(issue_meta, dep_meta), 'alpha')

if __name__ == '__main__':
    unittest.main()
