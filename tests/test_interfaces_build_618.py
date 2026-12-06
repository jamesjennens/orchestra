"""kittrial-5bb.618 slice 2: interfaces.json generated from the register at release build (tools/interfaces_build.py).

Inputs (coordinator C4; plan update 2):
- the committed declaration `interfaces.declared.json`: the component, and the KEYS it provides (with the shipped
  schema's path under contracts/), consumes (with min_revision) and implements (with revision); a note on any entry;
- a saved register snapshot: {"schema_version": 1, "items": [<the output of `interface get KEY --json`>, ...]}.
The revision and the schema sha of a provides entry come from the register and the shipped bytes, never from the
declaration (ID 28: "so it can't drift"). The build refuses (ID 51-55; OOM section 2; Q5):
- a key not in the snapshot, or without an accepted record there;
- a shipped schema missing, or whose sha is not the register pin, unless the entry carries a note AND the shipped
  schema is proved additive over the pinned one (interface_compatibility.classify); an unproved or unreadable pin is a
  named refusal;
- a consumed iface.office.* key; a min_revision above the register's; an implements revision above the register's;
- a provides key the previous candidate declared and this one drops, unless the register shows it retired.
"""
import hashlib
import json
import sys
import tarfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tools'), str(ROOT / 'tests')]
import interfaces_build as build  # noqa: E402
import interfaces_manifest as manifest  # noqa: E402

COMMIT = 'c' * 40
PIN_COMMIT = 'b' * 40
DIALECT = 'https://json-schema.org/draft/2020-12/schema'


def schema_bytes(properties, required=()):
    return json.dumps({'$schema': DIALECT, 'type': 'object', 'properties': properties, 'required': list(required),
                       'additionalProperties': False}, sort_keys=True).encode('utf-8')


OLD = schema_bytes({'id': {'type': 'string'}}, ['id'])
SAME = OLD
# Additive for both directions under interface-subset-2: identical shape (byte-different only by key order).
REORDERED = json.dumps(json.loads(OLD.decode('utf-8')), sort_keys=False, indent=2).encode('utf-8')
BREAKING = schema_bytes({'id': {'type': 'integer'}}, ['id'])
# A new optional field: old values are still accepted (request: additive), new values are not (response: breaking).
WIDER = schema_bytes({'id': {'type': 'string'}, 'name': {'type': 'string'}}, ['id'])
# No 2020-12 dialect: the classifier answers unknown.
NO_DIALECT = json.dumps({'type': 'object'}).encode('utf-8')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def item(key, revision, schema=OLD, lifecycle='accepted', state='accepted', record=True, pin_type='repo-path'):
    pin = {'type': 'repo-path', 'path': 'contracts/%s/schema.json' % key, 'commit': PIN_COMMIT, 'anchor': None,
           'media_type': 'application/schema+json', 'sha256': sha(schema)}
    if pin_type == 'url':
        pin = {'type': 'url', 'url': 'https://example.invalid/s.json', 'retrieved': '2026-11-28',
               'media_type': 'application/schema+json', 'sha256': sha(schema)}
    return {'key': key, 'state': state,
            'record': {'key': key, 'revision': revision, 'schema': pin, 'state': lifecycle} if record else None}


def snapshot(*items):
    return json.dumps({'schema_version': 1, 'items': list(items)}).encode('utf-8')


def declared(provides=(), consumes=(), implements=(), component='kit'):
    return json.dumps({'schema_version': 1, 'component': component, 'provides': list(provides),
                       'consumes': list(consumes), 'implements': list(implements)}).encode('utf-8')


def generate(declared_raw, snapshot_raw, shipped=None, pinned=None, previous=None, no_previous=True):
    files = dict(shipped or {})
    pins = dict(pinned or {})
    return build.generate(declared_raw, snapshot_raw, COMMIT, shipped=files.get,
                          pinned=lambda commit, path: pins.get((commit, path)),
                          previous_raw=previous, no_previous=no_previous and previous is None)


class Generation(unittest.TestCase):
    def test_provides_takes_its_revision_from_the_register_and_its_sha_from_the_shipped_bytes(self):
        raw, document = generate(declared(provides=[{'key': 'iface.thing.v1', 'schema': 'contracts/thing/schema.json'}],
                                          consumes=[{'key': 'iface.other.v2', 'min_revision': 2}],
                                          implements=[{'key': 'iface.status.v1', 'revision': 1, 'note': 'n'}]),
                                 snapshot(item('iface.thing.v1', 7), item('iface.other.v2', 3), item('iface.status.v1', 2)),
                                 shipped={'contracts/thing/schema.json': SAME})
        self.assertEqual(manifest.parse(raw), document)              # what is written is valid format v1
        self.assertEqual({'schema_version': 1, 'component': 'kit', 'release': COMMIT,
                          'provides': [{'key': 'iface.thing.v1', 'revision': 7, 'schema_sha256': sha(SAME)}],
                          'consumes': [{'key': 'iface.other.v2', 'min_revision': 2}],
                          'implements': [{'key': 'iface.status.v1', 'revision': 1, 'note': 'n'}]}, document)

    def test_an_empty_declaration_gives_an_empty_file(self):
        raw, document = generate(declared(), snapshot())
        self.assertEqual([], document['provides'] + document['consumes'] + document['implements'])
        self.assertEqual(raw, build.canonical(document))

    def test_a_key_must_be_accepted_in_the_snapshot(self):
        for snap in (snapshot(), snapshot(item('iface.thing.v1', 1, record=False)),
                     snapshot(item('iface.thing.v1', 1, state='malformed'))):
            with self.subTest(snapshot=snap[:60]), self.assertRaises(build.BuildRefusal):
                generate(declared(consumes=[{'key': 'iface.thing.v1', 'min_revision': 1}]), snap)

    def test_a_shipped_schema_must_be_there_and_match_the_pin(self):
        provides = [{'key': 'iface.thing.v1', 'schema': 'contracts/thing/schema.json'}]
        with self.assertRaises(build.BuildRefusal):
            generate(declared(provides=provides), snapshot(item('iface.thing.v1', 1)))               # not shipped
        with self.assertRaises(build.BuildRefusal) as caught:                                   # no note, pin readable
            generate(declared(provides=provides), snapshot(item('iface.thing.v1', 1)),
                     shipped={'contracts/thing/schema.json': REORDERED},
                     pinned={(PIN_COMMIT, 'contracts/iface.thing.v1/schema.json'): OLD})
        self.assertIn('no note', str(caught.exception))
        for bad in ('../x.json', 'schema.json', '/abs/contracts/x.json', 'contracts/../x.json', 'contracts/'):
            with self.subTest(path=bad), self.assertRaises(build.BuildRefusal):
                generate(declared(provides=[{'key': 'iface.thing.v1', 'schema': bad}]), snapshot(item('iface.thing.v1', 1)))

    def test_a_note_passes_only_with_an_additive_proof_over_the_pinned_bytes(self):
        provides = [{'key': 'iface.thing.v1', 'schema': 'contracts/thing/schema.json', 'note': 'rev 2 pending'}]
        pin = (PIN_COMMIT, 'contracts/iface.thing.v1/schema.json')
        raw, document = generate(declared(provides=provides), snapshot(item('iface.thing.v1', 1)),
                                 shipped={'contracts/thing/schema.json': REORDERED}, pinned={pin: OLD})
        self.assertEqual(sha(REORDERED), document['provides'][0]['schema_sha256'])     # the bytes shipped (ID 54)
        self.assertEqual('rev 2 pending', document['provides'][0]['note'])
        for shipped_bytes, pinned_map, item_kwargs in (
                (BREAKING, {pin: OLD}, {}),                                  # proved breaking
                (REORDERED, {}, {}),                                         # the pinned bytes are not in the repo
                (REORDERED, {pin: b'{not json'}, {}),                        # unreadable: unknown, not additive
                (REORDERED, {pin: REORDERED}, {}),                           # pinned bytes do not match the pin sha
                (REORDERED, {pin: OLD}, {'pin_type': 'url'}),                # a url pin cannot be read offline
                (WIDER, {pin: OLD}, {}),                                     # additive one way only: not additive
                (REORDERED, {pin: NO_DIALECT}, {'schema': NO_DIALECT})):     # classified unknown: not additive
            with self.subTest(case=(shipped_bytes[:20], sorted(pinned_map), item_kwargs)), \
                    self.assertRaises(build.BuildRefusal):
                generate(declared(provides=provides), snapshot(item('iface.thing.v1', 1, **item_kwargs)),
                         shipped={'contracts/thing/schema.json': shipped_bytes}, pinned=pinned_map)

    def test_only_an_accepted_or_superseded_view_is_usable(self):
        # r2 (Neon MUST-1): an allowlist of view states, not a blocklist. A 'conflicted' or 'draft-only' view that still
        # carries a record dict is not usable (keyed_entries.py:1723-1731).
        for state in ('conflicted', 'draft-only', 'malformed', 'unsupported', 'proposed', None):
            with self.subTest(state=state), self.assertRaises(build.BuildRefusal):
                generate(declared(consumes=[{'key': 'iface.thing.v1', 'min_revision': 1}]),
                         snapshot(item('iface.thing.v1', 1, state=state)))
        for state in ('accepted', 'superseded'):
            with self.subTest(state=state):
                generate(declared(consumes=[{'key': 'iface.thing.v1', 'min_revision': 1}]),
                         snapshot(item('iface.thing.v1', 1, state=state)))

    def test_a_retirement_counts_only_in_a_usable_view(self):
        # r2 (Neon MUST-1 probes): HOSTILE_dropped_retired_in_conflicted_view and _in_draft_only_view.
        thing = {'key': 'iface.thing.v1', 'schema': 'contracts/thing/schema.json'}
        files = {'contracts/thing/schema.json': SAME}
        previous, _ = generate(declared(provides=[thing, dict(thing, key='iface.gone.v1')]),
                               snapshot(item('iface.thing.v1', 1), item('iface.gone.v1', 1)), shipped=dict(files))
        for state in ('conflicted', 'draft-only'):
            with self.subTest(state=state), self.assertRaises(build.BuildRefusal):
                generate(declared(provides=[thing]),
                         snapshot(item('iface.thing.v1', 1), item('iface.gone.v1', 2, lifecycle='retired', state=state)),
                         shipped=files, previous=previous)

    def test_a_pin_without_a_string_media_type_is_a_named_refusal(self):
        # r2 (Neon MUST-2): a missing or non-string media type was a TypeError traceback.
        provides = [{'key': 'iface.thing.v1', 'schema': 'contracts/thing/schema.json', 'note': 'pending'}]
        pin = (PIN_COMMIT, 'contracts/iface.thing.v1/schema.json')
        for media in (None, 7):
            view = item('iface.thing.v1', 1)
            view['record']['schema']['media_type'] = media
            with self.subTest(media=media), self.assertRaises(build.BuildRefusal) as caught:
                generate(declared(provides=provides), snapshot(view),
                         shipped={'contracts/thing/schema.json': REORDERED}, pinned={pin: OLD})
            self.assertIn('iface.thing.v1', str(caught.exception))

    def test_nan_is_not_json_here(self):
        # r2 (Neon NOTE): the declaration and the snapshot refuse NaN and Infinity, as the parser does.
        for raw in (declared().replace(b'"schema_version": 1', b'"schema_version": NaN'),
                    declared().replace(b'"schema_version": 1', b'"schema_version": Infinity')):
            with self.subTest(raw=raw[:40]), self.assertRaises(build.BuildRefusal):
                generate(raw, snapshot())
        with self.assertRaises(build.BuildRefusal):
            generate(declared(), b'{"schema_version": NaN, "items": []}')
        # NaN where nothing else checks the value: an unvalidated field of a snapshot view
        view = json.dumps(item('iface.thing.v1', 1))[:-1] + ', "warnings": NaN}'
        with self.assertRaises(build.BuildRefusal):
            generate(declared(consumes=[{'key': 'iface.thing.v1', 'min_revision': 1}]),
                     ('{"schema_version": 1, "items": [%s]}' % view).encode('utf-8'))

    def test_the_docs_build_examples_show_the_new_inputs(self):
        # r2 (the coordinator's note at 05:37Z): the docs' own build examples carried neither new input.
        text = (ROOT / 'docs' / 'OFFICE_SERVICE.md').read_text(encoding='utf-8')
        examples = [line for line in text.splitlines() if 'office_release.py build' in line]
        self.assertGreaterEqual(len(examples), 2)
        start = text.index('python3 tools/office_release.py build --repo <SOURCE_CHECKOUT>')
        first = text[start:text.index('```', start)]
        self.assertIn('--register-snapshot', first)
        self.assertIn('--no-previous-candidate', first)
        for line in examples[1:]:
            self.assertIn('--register-snapshot', line)
        # r3 (GLM N-5): a later build names the previous candidate's interfaces.json.
        self.assertIn('--previous-interfaces <PREVIOUS_RELEASE_interfaces.json>', text)
        # r3 (GLM N-2): the installer says it is Linux only.
        self.assertIn('Linux only', (ROOT / 'tools' / 'office_release.py').read_text(encoding='utf-8').split('"""')[1])

    def test_a_home_release_never_consumes_an_office_key(self):
        with self.assertRaises(build.BuildRefusal) as caught:
            generate(declared(consumes=[{'key': 'iface.office.desk.v1', 'min_revision': 1}]),
                     snapshot(item('iface.office.desk.v1', 1)))
        self.assertIn('iface.office.desk.v1', str(caught.exception))

    def test_revisions_cannot_run_ahead_of_the_register(self):
        with self.assertRaises(build.BuildRefusal):
            generate(declared(consumes=[{'key': 'iface.other.v2', 'min_revision': 4}]), snapshot(item('iface.other.v2', 3)))
        with self.assertRaises(build.BuildRefusal):
            generate(declared(implements=[{'key': 'iface.status.v1', 'revision': 3}]), snapshot(item('iface.status.v1', 2)))

    def test_the_previous_candidates_provides_are_kept_unless_retired(self):
        thing = {'key': 'iface.thing.v1', 'schema': 'contracts/thing/schema.json'}
        files = {'contracts/thing/schema.json': SAME}
        previous, _ = generate(declared(provides=[thing, dict(thing, key='iface.gone.v1')]),
                               snapshot(item('iface.thing.v1', 1), item('iface.gone.v1', 1)),
                               shipped=dict(files))
        with self.assertRaises(build.BuildRefusal) as caught:                          # dropped, not retired
            generate(declared(provides=[thing]), snapshot(item('iface.thing.v1', 1), item('iface.gone.v1', 1)),
                     shipped=files, previous=previous)
        self.assertIn('iface.gone.v1', str(caught.exception))
        with self.assertRaises(build.BuildRefusal):                                    # dropped, absent from snapshot
            generate(declared(provides=[thing]), snapshot(item('iface.thing.v1', 1)), shipped=files, previous=previous)
        generate(declared(provides=[thing]), snapshot(item('iface.thing.v1', 1), item('iface.gone.v1', 2, lifecycle='retired')),
                 shipped=files, previous=previous)                                     # retired: passes (Q5)

    def test_the_previous_candidate_is_named_or_its_absence_is_explicit(self):
        with self.assertRaises(build.BuildRefusal):
            build.generate(declared(), snapshot(), COMMIT, shipped={}.get, pinned=lambda c, p: None,
                           previous_raw=None, no_previous=False)
        with self.assertRaises(build.BuildRefusal):
            build.generate(declared(), snapshot(), COMMIT, shipped={}.get, pinned=lambda c, p: None,
                           previous_raw=b'{}', no_previous=True)

    def test_the_declaration_and_the_snapshot_are_strict(self):
        for bad in (b'{', json.dumps({'schema_version': 1, 'component': 'kit', 'provides': [], 'consumes': []}).encode(),
                    declared(provides=[{'key': 'iface.thing.v1', 'schema': 'contracts/t.json', 'revision': 1}]),
                    declared(consumes=[{'key': 'iface.thing.v1'}]),
                    declared(provides=[{'key': 'thing', 'schema': 'contracts/t.json'}]),
                    declared(component='a b')):
            with self.subTest(declared=bad[:70]), self.assertRaises(build.BuildRefusal):
                generate(bad, snapshot())
        for bad in (b'[]', json.dumps({'schema_version': 2, 'items': []}).encode(), json.dumps({'items': []}).encode(),
                    snapshot(item('iface.thing.v1', 1), item('iface.thing.v1', 2)),
                    snapshot(dict(item('iface.thing.v1', 1), key='iface.other.v1'))):
            with self.subTest(snapshot=bad[:70]), self.assertRaises(build.BuildRefusal):
                generate(declared(), bad)

    def test_the_kits_own_declaration_is_committed_and_valid(self):
        raw = (ROOT / 'interfaces.declared.json').read_bytes()
        _, document = build.generate(raw, snapshot(), COMMIT, shipped={}.get, pinned=lambda c, p: None,
                                     previous_raw=None, no_previous=True)
        self.assertEqual('orchestra-kit', document['component'])


import test_office_release as office  # noqa: E402


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux release build only')
class TheBuild(office.ReleaseFixture):
    def members(self, output):
        with tarfile.open(str(output), 'r:gz') as package:
            manifest_doc = json.loads(package.extractfile('manifest.json').read().decode('utf-8'))
            source = package.extractfile('source.tar').read()
        import io
        with tarfile.open(fileobj=io.BytesIO(source), mode='r:') as tar:
            names = tar.getnames()
            interfaces = tar.extractfile('interfaces.json').read() if 'interfaces.json' in names else None
        return manifest_doc, names, interfaces

    def test_the_release_carries_the_generated_file_and_the_manifest_names_both_inputs(self):
        output = self.build('b618')
        manifest_doc, names, interfaces = self.members(output)
        document = manifest.parse(interfaces)
        self.assertEqual(self.commit(), document['release'])
        self.assertEqual(hashlib.sha256(interfaces).hexdigest(), manifest_doc['interfaces_sha256'])
        self.assertEqual(hashlib.sha256(self.register_snapshot.read_bytes()).hexdigest(),
                         manifest_doc['register_snapshot_sha256'])
        self.assertEqual(1, names.count('interfaces.json'))

    def test_a_refused_generation_writes_no_release(self):
        (self.repo / 'interfaces.declared.json').write_text(json.dumps(
            {'schema_version': 1, 'component': 'kit', 'provides': [],
             'consumes': [{'key': 'iface.missing.v1', 'min_revision': 1}], 'implements': []}), encoding='utf-8')
        self.commit()
        result, output = self.try_build('b618-refused')
        self.assertNotEqual(0, result.returncode)
        self.assertIn('iface.missing.v1', result.stderr)
        self.assertFalse(output.exists())

    def test_the_build_needs_the_snapshot_and_a_declaration(self):
        result, output = self.try_build('b618-nosnap', drop=('--register-snapshot',))
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(output.exists())
        (self.repo / 'interfaces.declared.json').unlink()
        self.commit()
        result, output = self.try_build('b618-nodecl')
        self.assertNotEqual(0, result.returncode)
        self.assertIn('a release declares its interfaces', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
