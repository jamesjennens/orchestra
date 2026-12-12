"""kittrial-5bb.618 slice 1: the interfaces.json format, version 1, and its parser (tools/interfaces_manifest.py).

The format is INTERFACE_DISCIPLINE section 2 (PM, 11-28):
- the top level: schema_version 1, component, release (a full commit sha), provides, consumes, and optional implements;
- provides entries: {key, revision, schema_sha256}; consumes entries: {key, min_revision}; implements entries:
  {key, revision};
- each entry may carry an optional "note" string;
- revisions are register record revisions, which are integers;
- keys are register keys (interface_records.KEY, copied here and pinned equal);
- a draft is a key carrying the '-draft.' segment (PM ruling relayed 2026-12-04 18:43Z); lookalikes are not drafts;
- office-only keys are 'iface.office.*' (OOM section 2).
The parser is Python 3.6 standard library only: the installer (tools/office_release.py) runs under the host's 3.6.
A refdata-equivalent fixture (invented, the same structure as refdata's hand-written rc7 file) validates unchanged;
the real file is read only from the read-only snapshot path, and only when present (coordinator C6).
"""
import ast
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tools')]
import interfaces_manifest as manifest  # noqa: E402
import interface_records  # noqa: E402

SHA = lambda c: c * 64          # noqa: E731
RELEASE = 'a' * 40
REFDATA_SNAPSHOT = Path('/srv/review-snapshot/k618add/refdata-rc7-interfaces.json')


def refdata_equivalent():
    """Invented, structurally equivalent to refdata's hand-written rc7 file: six top-level fields, sorted keys,
    one-space indents, an empty consumes, twelve provides (one a draft), and one implements carrying a note."""
    provides = [{'key': 'iface.sample-%02d.v1' % n, 'revision': n + 1, 'schema_sha256': SHA('0123456789abcdef'[n % 16])}
                for n in range(11)]
    provides.append({'key': 'iface.sample-feed-draft.v1', 'revision': 2, 'schema_sha256': SHA('e')})
    document = {'component': 'sample-office-data', 'consumes': [],
                'implements': [{'key': 'iface.sample-status.v1', 'note': 'register pins rev 1; rev 2 awaits the register',
                                'revision': 1}],
                'provides': provides, 'release': RELEASE, 'schema_version': 1}
    return json.dumps(document, indent=1, sort_keys=True)


def minimal(**over):
    document = {'schema_version': 1, 'component': 'kit', 'release': RELEASE,
                'provides': [{'key': 'iface.thing.v1', 'revision': 3, 'schema_sha256': SHA('a')}],
                'consumes': [{'key': 'iface.other.v2', 'min_revision': 1}]}
    document.update(over)
    return document


def parse(document):
    return manifest.parse(json.dumps(document).encode('utf-8'))


class TheFormat(unittest.TestCase):
    def test_the_refdata_equivalent_fixture_validates_unchanged(self):
        text = refdata_equivalent()
        parsed = manifest.parse(text.encode('utf-8'))
        self.assertEqual(json.loads(text), parsed)                      # unchanged: nothing added, dropped or coerced
        self.assertEqual(12, len(parsed['provides']))
        self.assertEqual([], parsed['consumes'])
        self.assertEqual('register pins rev 1; rev 2 awaits the register', parsed['implements'][0]['note'])

    def test_order_and_layout_do_not_matter(self):
        document = json.loads(refdata_equivalent())
        compact = json.dumps(document, separators=(',', ':')).encode('utf-8')
        reordered = json.dumps(dict(reversed(list(document.items()))), indent=4).encode('utf-8')
        self.assertEqual(manifest.parse(compact), manifest.parse(reordered))

    def test_implements_is_optional_and_a_note_is_allowed_on_every_kind_of_entry(self):
        self.assertNotIn('implements', parse(minimal()))
        noted = minimal(provides=[{'key': 'iface.thing.v1', 'revision': 3, 'schema_sha256': SHA('a'), 'note': 'n'}],
                        consumes=[{'key': 'iface.other.v2', 'min_revision': 1, 'note': 'n'}],
                        implements=[{'key': 'iface.status.v1', 'revision': 1, 'note': 'n'}])
        self.assertEqual('n', parse(noted)['provides'][0]['note'])

    def test_the_top_level_is_exactly_the_v1_fields(self):
        for drop in ('schema_version', 'component', 'release', 'provides', 'consumes'):
            with self.subTest(missing=drop), self.assertRaises(manifest.ManifestError):
                document = minimal(); document.pop(drop); parse(document)
        with self.assertRaises(manifest.ManifestError):
            parse(minimal(extra=1))                             # unknown fields refused (addendum 1)
        for bad in (2, '1', True, 1.0, None):
            with self.subTest(schema_version=bad), self.assertRaises(manifest.ManifestError):
                parse(minimal(schema_version=bad))
        for bad in ([], 'not json at all', 7):
            with self.subTest(document=bad), self.assertRaises(manifest.ManifestError):
                manifest.parse(json.dumps(bad).encode('utf-8') if bad != 'not json at all' else b'not json at all')

    def test_component_and_release(self):
        for bad in ('', 'a b', '-lead', 'x' * 81, 7, None, 'café'):
            with self.subTest(component=bad), self.assertRaises(manifest.ManifestError):
                parse(minimal(component=bad))
        for bad in ('A' * 40, 'a' * 39, 'a' * 41, 'g' * 40, 7, None, 'a' * 64):
            with self.subTest(release=bad), self.assertRaises(manifest.ManifestError):
                parse(minimal(release=bad))

    def test_each_entry_has_its_exact_field_set_and_types(self):
        good = {'key': 'iface.thing.v1', 'revision': 3, 'schema_sha256': SHA('a')}
        for change in ({'revision': None}, {'revision': '3'}, {'revision': True}, {'revision': 0}, {'revision': -1},
                       {'revision': 1.5}, {'schema_sha256': SHA('A')}, {'schema_sha256': 'a' * 63}, {'schema_sha256': 7},
                       {'key': 'iface.Thing.v1'}, {'key': 'iface.thing.v0'}, {'key': 'thing.v1'}, {'key': 7},
                       {'note': ''}, {'note': 7}, {'note': 'a\nb'}, {'note': 'x' * 501}, {'min_revision': 1},
                       {'extra': 1}):
            with self.subTest(change=change), self.assertRaises(manifest.ManifestError):
                parse(minimal(provides=[dict(good, **change)]))
        for field in ('key', 'revision', 'schema_sha256'):
            with self.subTest(missing=field), self.assertRaises(manifest.ManifestError):
                entry = dict(good); entry.pop(field); parse(minimal(provides=[entry]))
        for bad in ({'key': 'iface.other.v2'}, {'key': 'iface.other.v2', 'revision': 1},
                    {'key': 'iface.other.v2', 'min_revision': 0}, {'key': 'iface.other.v2', 'min_revision': True}):
            with self.subTest(consumes=bad), self.assertRaises(manifest.ManifestError):
                parse(minimal(consumes=[bad]))
        for bad in ({'key': 'iface.status.v1'}, {'key': 'iface.status.v1', 'min_revision': 1},
                    {'key': 'iface.status.v1', 'revision': 1, 'schema_sha256': SHA('a')}):
            with self.subTest(implements=bad), self.assertRaises(manifest.ManifestError):
                parse(minimal(implements=[bad]))
        for role in ('provides', 'consumes', 'implements'):
            for bad in ({}, 'x', [7]):
                with self.subTest(role=role, value=bad), self.assertRaises(manifest.ManifestError):
                    parse(minimal(**{role: bad}))

    def test_a_key_is_listed_once_within_a_role(self):
        entry = {'key': 'iface.thing.v1', 'revision': 3, 'schema_sha256': SHA('a')}
        with self.assertRaises(manifest.ManifestError):
            parse(minimal(provides=[entry, dict(entry, revision=4)]))

    def test_json_that_python_would_take_but_the_format_does_not(self):
        text = json.dumps(minimal())
        for bad in (text.replace('"component": "kit"', '"component": "kit", "component": "kit"'),   # duplicate name
                    text.replace('"revision": 3', '"revision": NaN'), text.replace('"revision": 3', '"revision": Infinity'),
                    text.replace('"revision": 3', '"revision": 3.0'), text.replace('"revision": 3', '"revision": 3e0')):
            with self.subTest(text=bad[:80]), self.assertRaises(manifest.ManifestError):
                manifest.parse(bad.encode('utf-8'))
        for raw in (b'\xff' + text.encode('utf-8'), text.encode('utf-16')):
            with self.subTest(raw=raw[:8]), self.assertRaises(manifest.ManifestError):
                manifest.parse(raw)
        with self.assertRaises(manifest.ManifestError):
            manifest.parse(b' ' * (manifest.BYTES_MAX + 1))

    def test_a_float_revision_is_refused_at_its_field(self):
        # Every number in the format is a register revision: 3.0 is refused where it stands, by the integer check.
        text = json.dumps(minimal()).replace('"revision": 3', '"revision": 3.0')
        with self.assertRaises(manifest.ManifestError) as caught:
            manifest.parse(text.encode('utf-8'))
        self.assertIn('provides[0].revision', str(caught.exception))

    def test_a_refusal_names_where_and_stays_one_short_line(self):
        try:
            parse(minimal(provides=[{'key': 'iface.thing.v1', 'revision': '3', 'schema_sha256': SHA('a')}]))
        except manifest.ManifestError as error:
            said = str(error)
        self.assertIn('provides[0].revision', said)
        self.assertNotIn('\n', said)
        self.assertLessEqual(len(said), 72)


class TheKeys(unittest.TestCase):
    def test_the_key_grammar_is_the_registers(self):
        self.assertEqual(interface_records.KEY.pattern, manifest.KEY.pattern)
        self.assertEqual(interface_records.KEY.flags, manifest.KEY.flags)

    def test_a_draft_is_the_draft_segment_and_nothing_like_it(self):
        for key in ('iface.enquiry-draft.v1', 'iface.gui-fdc3-contexts-draft.v1', 'iface.refdata-mode-acceptor-draft.v1',
                    'iface.sample-draft.sub.v1'):
            with self.subTest(key=key):
                self.assertTrue(manifest.is_draft(key))
        for key in ('iface.enquiry.v1', 'iface.drafting.v1', 'iface.enquiry-drafts.v1', 'iface.enquiry-draft-two.v1',
                    'iface.draft.v1', 'iface.enquirydraft.v1'):
            with self.subTest(key=key):
                self.assertFalse(manifest.is_draft(key))

    def test_office_only_keys(self):
        self.assertTrue(manifest.is_office('iface.office.desk-binding.v1'))
        for key in ('iface.officer.v1', 'iface.home-office.v1', 'iface.back.office.v1'):
            with self.subTest(key=key):
                self.assertFalse(manifest.is_office(key))

    def test_name_and_major(self):
        self.assertEqual(('enquiry-draft', 1), manifest.name_and_major('iface.enquiry-draft.v1'))
        self.assertEqual(('refdata.calendar', 12), manifest.name_and_major('iface.refdata.calendar.v12'))
        with self.assertRaises(manifest.ManifestError):
            manifest.name_and_major('iface.thing.v0')


class TheInterpreter(unittest.TestCase):
    def test_python_3_6_can_read_it_and_it_imports_only_the_standard_library(self):
        source = (ROOT / 'tools' / 'interfaces_manifest.py').read_text(encoding='utf-8')
        tree = ast.parse(source, feature_version=(3, 6))
        imported = {alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {node.module.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertLessEqual(imported, {'json', 'os', 're', 'time'}, imported)    # slice 3: os and time for the records
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.NamedExpr)])
        self.assertNotIn('dataclass', source)
        self.assertFalse([n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == '__future__'])

    def test_the_parse_does_not_change_its_input(self):
        document = minimal(implements=[{'key': 'iface.status.v1', 'revision': 1, 'note': 'n'}])
        before = copy.deepcopy(document)
        parse(document)
        self.assertEqual(before, document)


@unittest.skipUnless(REFDATA_SNAPSHOT.is_file(), 'the private refdata rc7 file is read only from its snapshot path')
class RefdataRc7(unittest.TestCase):
    def test_refdatas_hand_written_file_validates_unchanged(self):
        raw = REFDATA_SNAPSHOT.read_bytes()
        self.assertEqual(json.loads(raw.decode('utf-8')), manifest.parse(raw))


if __name__ == '__main__':
    unittest.main()
