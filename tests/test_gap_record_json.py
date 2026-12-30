"""Gap tests closing baseline mutation survivors in record_json.py."""
import json
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import record_json  # noqa: E402


class RecordJsonGapTests(unittest.TestCase):
    def test_nesting_and_check_guard_unmatched_closers_outside_backslashes_and_bytearray(self):
        # Unmatched leading closers must not push depth negative to hide later deep nesting.
        smuggled = ']' * 65 + '[' * 65 + ']' * 65
        self.assertGreater(record_json.nesting(smuggled), record_json.NESTING_MAX)
        with self.assertRaises(record_json.NestingError):
            record_json.check(smuggled)

        # Backslash escape outside a string literal must not decrement bracket depth.
        escaped_outside = '[' * record_json.NESTING_MAX + '\\a' + '['
        self.assertGreater(record_json.nesting(escaped_outside), record_json.NESTING_MAX)

        # Mutable bytearray input must be checked identically to bytes/str.
        deep_ba = bytearray(b'[' * (record_json.NESTING_MAX + 1) + b']' * (record_json.NESTING_MAX + 1))
        with self.assertRaises(record_json.NestingError):
            record_json.check(deep_ba)

    def test_loads_row_and_loads_array_rows_accept_exact_row_nesting_max(self):
        # Row wrapper is 1 level; an extra sibling [] pushes total bracket count past
        # ROW_NESTING_MAX while keeping actual nesting depth at exactly ROW_NESTING_MAX.
        at_max_val = '{"k":' * (record_json.ROW_NESTING_MAX - 1) + '1' + '}' * (record_json.ROW_NESTING_MAX - 1)
        exact_row_text = '{"id":"proj-1","extra":[],"m":' + at_max_val + '}'
        self.assertEqual(record_json.ROW_NESTING_MAX, record_json.nesting(exact_row_text, record_json.ROW_NESTING_MAX))
        parsed_row = record_json.loads_row(exact_row_text)
        self.assertEqual('proj-1', parsed_row['id'])
        self.assertFalse(parsed_row.get('malformed', False))

        exact_array_text = '[' + '[' * (record_json.ROW_NESTING_MAX - 1) + ']' * (record_json.ROW_NESTING_MAX - 1) + ',[]]'
        self.assertEqual(record_json.ROW_NESTING_MAX, record_json.nesting(exact_array_text, record_json.ROW_NESTING_MAX))
        try:
            parsed_array = record_json.loads_array_rows(exact_array_text)
        except ValueError as exc:
            self.fail('exact ROW_NESTING_MAX array unexpectedly raised ValueError: %s' % exc)
        self.assertIsInstance(parsed_array, list)
        self.assertEqual(2, len(parsed_array))

    def test_deep_row_boundaries(self):
        limit = record_json.ROW_NESTING_MAX
        # The array alone puts the first row over the scan threshold. The
        # second row exceeds it on its own and must retain loads_row recovery.
        boundary = '{"id":"ok","data":' + '[' * (limit - 1) + '0' + ']' * (limit - 1) + '}'
        deep = '{"id":"deep","data":' + '[' * limit + '0' + ']' * limit + '}'
        quoted = json.dumps({'text': '}, " ] { \\', 'items': [{}]})
        accepted = (
            ('boundary', '[' + boundary + ']'),
            ('whitespace', ' \n[\t' + quoted + ' \r,\n ' + boundary + '\t] '),
            ('mixed', '[' + deep + ',' + quoted + ',' + deep + ']'),
            ('single', '\r ' + deep + '\n'),
        )
        for label, text in accepted:
            with self.subTest(case=label):
                self.assertGreater(record_json.nesting(text, limit), limit)
                decoded = json.loads(text)
                expected = decoded if isinstance(decoded, list) else [decoded]
                actual = record_json.loads_array_rows(text)
                self.assertEqual(len(expected), len(actual))
                for row, result in zip(expected, actual):
                    if row.get('id') == 'deep':
                        self.assertEqual(row['id'], result['id'])
                        self.assertEqual(record_json.loads_row(deep), result)
                    else:
                        self.assertEqual(row, result)

        refused = (
            '[word %s]', '[,%s]', '[{} %s]', '[{},,%s]', '[{} word, %s]',
            '[%s,]', '[%s junk]', '[%s 42]', '[%s,0]', '[null,%s]',
            '[%s,"{}"]', '[true,%s]', '[[{}],%s]', '[%s,[]]', '[%s]\n{}',
            '[%s,\u00a0{}]', '\u00a0[%s]', '[%s]\u00a0',
            '[{"x":[1},%s]', '[{"x":1]},%s]', '[{"x":[1}},%s]', '[{"x":1\\ },%s]',
            '%s {}', '%s,{}', '%s junk}', '%s}', '%s[]',
        )
        for pattern in refused:
            with self.subTest(pattern=pattern):
                text = pattern % deep
                self.assertGreater(record_json.nesting(text, limit), limit)
                with self.assertRaises(ValueError):
                    record_json.loads_array_rows(text)

    def test_empty_array_and_shallow_values_keep_normal_decoding(self):
        for text in ('[ \t\n]', '[null, 1, [], "text"]'):
            self.assertEqual(json.loads(text), record_json.loads_array_rows(text))

    def test_loads_array_rows_refuses_truncated_deep_object_and_stray_closing_brace(self):
        truncated_deep = '{"id":"proj-1","m":' + '[' * (record_json.ROW_NESTING_MAX + 1)
        with self.assertRaises(ValueError):
            record_json.loads_array_rows(truncated_deep)

        deep_obj = '{"id":"proj-1","m":' + '[' * (record_json.ROW_NESTING_MAX + 1) + '0' + ']' * (record_json.ROW_NESTING_MAX + 1) + '}'
        # An extra '}' drives depth to -1; a following unclosed '{' would bring depth back to 0
        # before ']' unless negative depth fails immediately.
        stray_brace_array = '[' + deep_obj + '}, {"id":"proj-2"]'
        with self.assertRaises(ValueError):
            record_json.loads_array_rows(stray_brace_array)

    def test_native_membership_rejects_empty_id_and_separates_multi_label_or_arms(self):
        with self.assertRaises(ValueError):
            record_json.ids_from_native([{'id': ''}])

        deep_meta = '[' * (record_json.ROW_NESTING_MAX + 1) + '0' + ']' * (record_json.ROW_NESTING_MAX + 1)
        row_a_raw = '{"id":"proj-a","m":' + deep_meta + '}'
        row_b_raw = '{"id":"proj-b","m":' + deep_meta + '}'
        rows = record_json.loads_rows(row_a_raw + '\n' + row_b_raw + '\n')
        listed = [{'id': 'proj-a'}, {'id': 'proj-b'}]
        calls = []

        def fake_run(argv):
            calls.append(list(argv))
            if 'key:alpha' in argv:
                return '[' + row_a_raw + ']'
            if 'request:req-1' in argv:
                return '[' + row_b_raw + ']'
            return '[]'

        marked = record_json.classify_key_rows(rows, listed, fake_run, 'reference', ['key:alpha', 'request:req-1'])
        by_id = {row['id']: row for row in marked}
        self.assertTrue(record_json.selected(by_id['proj-a'], labels=['key:alpha']))
        self.assertFalse(record_json.selected(by_id['proj-a'], labels=['request:req-1']))
        self.assertTrue(record_json.selected(by_id['proj-b'], labels=['request:req-1']))
        self.assertFalse(record_json.selected(by_id['proj-b'], labels=['key:alpha']))
        self.assertEqual(2, len(calls))


if __name__ == '__main__':
    unittest.main()
