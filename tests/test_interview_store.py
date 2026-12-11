"""The interviews' own folder, slice 1 (kittrial-5bb.672): layout, ids, lines, the index as a cache,
the guest stamps sidecar and its own backup file."""
import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

import interview_store as store
import rooms


OWNER = {'id': 'usr_fedcba9876543210', 'name': 'Carol', 'role': 'owner'}
GUEST_ID = 'il-0123456789ab'
GUEST_NAME = 'Robin (guest, invited by Carol)'
LIMITS = dict(store.LIMIT_DEFAULTS)
STAMPS = {'schema_version': 1, 'last_activity_raw': 1800000000.5, 'last_activity_at': 1800000000.75,
          'saved_at': '2027-01-15T10:00:00Z'}


class InterviewStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / 'alpha'
        self.project.mkdir()
        self.addCleanup(self.tmp.cleanup)

    def make_interview(self, label='Robin', intro='Carol asked for your help with alpha.'):
        self.interview = store.create(self.project, OWNER, label, intro)
        self.ivid = self.interview['id']
        self.folder = self.project / '.interviews' / self.ivid
        return self.interview

    def guest(self, kind, text, op, link_id=GUEST_ID, name=GUEST_NAME):
        return store.guest_post(self.project, self.ivid, kind, text, op, link_id, name, LIMITS)

    def question(self, text='Where does it hurt?', op='op-q1', actor=OWNER):
        return store.post_question(self.project, self.ivid, text, op, actor, LIMITS)

    def lines(self):
        return store.load_lines(self.project, self.ivid)

    # -- layout and the record --------------------------------------------------------------------
    def test_create_makes_the_folder_the_record_and_the_index_entry(self):
        record = self.make_interview()
        self.assertRegex(record['id'], r'^iv-[0-9a-f]{12}$')
        root = self.project / '.interviews'
        self.assertEqual({'index.json', record['id']}, {p.name for p in root.iterdir()})
        self.assertEqual({'interview.json'}, {p.name for p in self.folder.iterdir()})
        on_disk = json.loads((self.folder / 'interview.json').read_text(encoding='utf-8'))
        self.assertEqual(record, on_disk)
        self.assertEqual(sorted(store.RECORD_FIELDS), sorted(record))
        # S1's shape: no brief and no points yet (slice 2 fills them), open, no binding yet.
        self.assertEqual(('', [], 'open', None, None, None, None, 0),
                         (record['brief'], record['points'], record['state'], record['binding_confirmed_by'],
                          record['binding_confirmed_at'], record['binding_confirmed_how'], record['reissued_from'],
                          record['last_sequence']))
        self.assertEqual(('alpha', OWNER['id'], 'Carol', 'Robin'), (record['project'], record['created_by'],
                                                                   record['inviter_name'], record['label']))
        self.assertEqual('Carol asked for your help with alpha.', record['intro'])
        self.assertRegex(record['created_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        index = store.read_index(self.project)
        self.assertEqual(1, index['schema_version'])
        self.assertEqual([record['id']], sorted(index['interviews']))
        self.assertEqual({'last_sequence': 0, 'segments': []}, index['interviews'][record['id']])
        # The same project makes different ids.
        other = store.create(self.project, OWNER, 'Robin', 'Again.')
        self.assertNotEqual(record['id'], other['id'])
        self.assertEqual(sorted([record['id'], other['id']]), sorted(store.list_ids(self.project)))
        # "Start again" names the interview it follows.
        again = store.create(self.project, OWNER, 'Robin', 'Once more.', reissued_from=record['id'])
        self.assertEqual(record['id'], again['reissued_from'])
        with self.assertRaises(store.Refusal):
            store.create(self.project, OWNER, 'Robin', 'Once more.', reissued_from='r-0123456789ab')

    def test_create_refuses_a_label_that_is_not_a_plain_name_and_an_intro_that_is_not_plain_text(self):
        bad_labels = ['', '   ', 'x' * 61, '@robin', 'Agent Smith', 'the Coordinator', 'site owner',
                      'Superuser', 'Admin', 'operator', 'a viewer', 'Contributor', 'team member', 'a guest',
                      'System', 'invited by Carol', 'Ad-min', 'OPERATOR1', 'Rob\u202bin', 'Robin\n']
        for label in bad_labels:
            with self.subTest(label=label):
                with self.assertRaises(store.Refusal) as caught:
                    store.create(self.project, OWNER, label, 'Hello.')
                self.assertEqual(422, caught.exception.status)
        with self.assertRaises(store.Refusal) as caught:
            store.create(self.project, OWNER, 'Robin', 'x' * 601)
        self.assertEqual(('too_long', 422), (caught.exception.code, caught.exception.status))
        for intro in ('', '   ', 'Hello.\x1b[31m', 7, None, 'Kind: task-checkpoint-v1\nnot an intro'):
            with self.subTest(intro=intro):
                with self.assertRaises(store.Refusal):
                    store.create(self.project, OWNER, 'Robin', intro)
        self.assertFalse((self.project / '.interviews').exists())
        # A label with inner spacing and a number is fine; it is stored trimmed. So is a name in
        # any script.
        record = store.create(self.project, OWNER, '  Robin   Lee 2 ', 'Hello.')
        self.assertEqual('Robin   Lee 2', record['label'])
        self.assertEqual(60, len(store.create(self.project, OWNER, 'L' * 60, 'Hello.')['label']))
        self.assertEqual('رها', store.create(self.project, OWNER, ' رها ', 'Hello.')['label'])
        self.assertEqual('Hello.\nSecond line.',
                         store.create(self.project, OWNER, 'Kim', '  Hello.\nSecond line.  ')['intro'])

    def test_g_should2_nfkc_folding_empty_fold_refusal_and_whole_word_role_matching(self):
        for bad in ('\uff41\uff44\uff4d\uff49\uff4e', '\uff20robin', '---', ' . - , ', '\uff21\uff44\uff0d\uff4d\uff49\uff4e'):
            with self.subTest(bad=bad):
                with self.assertRaises(store.Refusal) as caught:
                    store.check_label_form(bad)
                self.assertEqual(422, caught.exception.status)
        for allowed in ('Magenta desk', 'Downer', 'Remember Tuesday', 'Badminton club', 'Cooperator', 'رها'):
            with self.subTest(allowed=allowed):
                self.assertEqual(allowed, store.check_label_form(allowed))

    def test_the_folder_refuses_symlinks_unknown_entries_and_bad_ids(self):
        record = self.make_interview()
        root = self.project / '.interviews'
        for bad in ('r-0123456789ab', 'iv-0123456789AB', 'iv-0123456789a', 'iv-0123456789abc', '', None, 7,
                    '../' + record['id']):
            with self.subTest(bad=bad):
                with self.assertRaises(store.Refusal) as caught:
                    store.read_interview(self.project, bad)
                self.assertEqual(('not_found', 404), (caught.exception.code, caught.exception.status))
        with self.assertRaises(store.Refusal) as caught:
            store.read_interview(self.project, 'iv-ffffffffffff')
        self.assertEqual(('not_found', 404), (caught.exception.code, caught.exception.status))
        for name in ('notes.txt', store.INDEX + '.bak', 'iv-0123456789ab.json', 'iv-0123456789ab'):
            with self.subTest(name=name):
                path = root / name
                path.write_text('stray', encoding='utf-8')
                with self.assertRaises(store.Refusal) as caught:
                    store.list_ids(self.project)
                self.assertEqual(('damaged', 500), (caught.exception.code, caught.exception.status))
                path.unlink()
        # An orphan folder (a create that died before its record) is not an interview and stops nothing.
        (root / 'iv-000000000000').mkdir()
        self.assertEqual([record['id']], store.list_ids(self.project))
        (root / 'iv-000000000000').rmdir()
        elsewhere = Path(self.tmp.name) / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / store.RECORD).write_text('{}', encoding='utf-8')
        os.symlink(str(elsewhere), root / 'iv-aaaaaaaaaaaa')
        with self.assertRaises(store.Refusal) as caught:
            store.list_ids(self.project)
        self.assertEqual('damaged', caught.exception.code)
        (root / 'iv-aaaaaaaaaaaa').unlink()
        linked_root = Path(self.tmp.name) / 'linked' / 'alpha'
        linked_root.mkdir(parents=True)
        os.symlink(str(root), linked_root / '.interviews')
        for reader in (store.read_index, store.list_ids, store.backup_record):
            with self.subTest(reader=reader.__name__):
                with self.assertRaises(store.Refusal) as caught:
                    reader(linked_root)
                self.assertEqual('damaged', caught.exception.code)
        (self.project / '.interviews' / record['id'] / '000001.jsonl').write_text('{}\n', encoding='utf-8')
        os.symlink(str(self.folder / '000001.jsonl'), self.folder / '000002.jsonl')
        with self.assertRaises(store.Refusal) as caught:
            self.lines()
        self.assertEqual('damaged', caught.exception.code)

    def test_the_record_is_read_strictly_and_can_be_closed(self):
        record = self.make_interview()
        path = self.folder / 'interview.json'
        for damage in ('extra', 'missing', 'state', 'id', 'schema', 'label', 'sequence', 'brief'):
            with self.subTest(damage=damage):
                broken = dict(record)
                if damage == 'extra':
                    broken['token'] = 'never'
                elif damage == 'missing':
                    broken.pop('label')
                elif damage == 'state':
                    broken['state'] = 'archived'
                elif damage == 'id':
                    broken['id'] = 'iv-000000000000'
                elif damage == 'schema':
                    broken['schema_version'] = 2
                elif damage == 'label':
                    broken['label'] = ''
                elif damage == 'sequence':
                    broken['last_sequence'] = -1
                else:
                    broken['brief'] = None
                path.write_text(json.dumps(broken), encoding='utf-8')
                with self.assertRaises(store.Refusal) as caught:
                    store.read_interview(self.project, record['id'])
                self.assertEqual(('damaged', 500), (caught.exception.code, caught.exception.status))
        path.write_text('{not json', encoding='utf-8')
        with self.assertRaises(store.Refusal) as caught:
            store.read_interview(self.project, record['id'])
        self.assertEqual('damaged', caught.exception.code)
        # A record file that is a symlink is refused, never followed.
        keep = path.with_name(path.name + '.bak')
        path.rename(keep)
        os.symlink(str(keep), path)
        with self.assertRaises(store.Refusal) as caught:
            store.read_interview(self.project, record['id'])
        self.assertEqual('damaged', caught.exception.code)
        path.unlink()
        keep.rename(path)
        path.write_text(json.dumps(record), encoding='utf-8')
        self.assertEqual('closed', store.close(self.project, record['id'])['state'])
        self.assertEqual('closed', store.read_interview(self.project, record['id'])['state'])
        with self.assertRaises(store.Refusal) as caught:
            self.question()
        self.assertEqual(('closed', 409), (caught.exception.code, caught.exception.status))
        for kind in ('answer', 'skip', 'pause'):
            with self.subTest(kind=kind):
                with self.assertRaises(store.Refusal) as caught:
                    self.guest(kind, '' if kind != 'answer' else 'Yes', 'op-' + kind)
                self.assertEqual(('closed', 409), (caught.exception.code, caught.exception.status))
        # Closing again is idempotent, and the lines stay readable.
        self.assertEqual('closed', store.close(self.project, record['id'])['state'])
        self.assertEqual([], self.lines())

    # -- lines -------------------------------------------------------------------------------------
    def test_one_question_at_a_time_and_an_answer_or_a_skip_closes_it(self):
        self.make_interview()
        self.assertIsNone(store.open_question(self.lines()))
        first = self.question()
        self.assertEqual(('question', 1, False, 'Where does it hurt?'),
                         (first['kind'], first['sequence'], first['replayed'], first['text']))
        self.assertEqual({'id': OWNER['id'], 'name': 'Carol', 'role': 'owner'}, first['author'])
        self.assertEqual('op-q1', first['operation_id'])
        self.assertRegex(first['created_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(1, first['sequence'])
        self.assertNotIn('link_id', first)
        self.assertEqual(first['sequence'], store.open_question(self.lines())['sequence'])
        with self.assertRaises(store.Refusal) as caught:
            self.question('And here?', 'op-q2')
        self.assertEqual(('question_open', 409), (caught.exception.code, caught.exception.status))
        # A guest cannot post a question.
        with self.assertRaises(store.Refusal) as caught:
            store.post_question(self.project, self.ivid, 'Where?', 'op-q3',
                                {'id': 'guest:' + GUEST_ID, 'name': 'Robin', 'role': 'guest'}, LIMITS)
        self.assertEqual(('invalid', 422), (caught.exception.code, caught.exception.status))
        # A pause interrupts nothing: the question stays open under it.
        pause = self.guest('pause', '', 'op-p0')
        self.assertEqual(('pause', '', 2), (pause['kind'], pause['text'], pause['sequence']))
        self.assertEqual(1, store.open_question(self.lines())['sequence'])
        # The guest answers: the question closes.
        answer = self.guest('answer', 'Here, mostly.', 'op-a1')
        self.assertEqual(('answer', 3, False), (answer['kind'], answer['sequence'], answer['replayed']))
        self.assertEqual({'id': 'guest:' + GUEST_ID, 'name': GUEST_NAME, 'role': 'guest'}, answer['author'])
        self.assertEqual(GUEST_ID, answer['link_id'])
        self.assertIsNone(store.open_question(self.lines()))
        # With no question open there is nothing to answer or to skip.
        for kind, text in (('answer', 'More.'), ('skip', '')):
            with self.subTest(kind=kind):
                with self.assertRaises(store.Refusal) as caught:
                    self.guest(kind, text, 'op-x-' + kind)
                self.assertEqual(('no_open_question', 409), (caught.exception.code, caught.exception.status))
        self.question('And now?', 'op-q2')
        skipped = self.guest('skip', '', 'op-s1')
        self.assertEqual(('', 5), (skipped['text'], skipped['sequence']))
        self.assertIsNone(store.open_question(self.lines()))
        # The lines on disk, read back, are the lines posted.
        segment = (self.folder / '000001.jsonl').read_text(encoding='utf-8').splitlines()
        on_disk = [json.loads(line) for line in segment]
        self.assertEqual(self.lines(), on_disk)
        self.assertEqual(sorted(on_disk[0]), sorted(store.LINE_FIELDS))
        self.assertEqual(sorted(on_disk[2]), sorted(store.GUEST_LINE_FIELDS))
        self.assertEqual(5, store.read_interview(self.project, self.ivid)['last_sequence'])
        entry = store.read_index(self.project)['interviews'][self.ivid]
        self.assertEqual(5, entry['last_sequence'])
        self.assertEqual([{'name': '000001.jsonl', 'count': 5, 'first': 1, 'last': 5,
                           'bytes': (self.folder / '000001.jsonl').stat().st_size}], entry['segments'])

    def test_bounds_of_a_question_an_answer_and_the_guest_author(self):
        self.make_interview()
        self.question('Q' * 600, 'op-q600')
        self.guest('answer', 'A' * 4000, 'op-a4000')
        with self.assertRaises(store.Refusal) as caught:
            self.question('Q' * 601, 'op-q601')
        self.assertEqual(('too_long', 422), (caught.exception.code, caught.exception.status))
        self.question('next', 'op-q2')
        with self.assertRaises(store.Refusal) as caught:
            self.guest('answer', 'A' * 4001, 'op-a4001')
        self.assertEqual('too_long', caught.exception.code)
        for text in ('', '   ', '\n', 'Kind: task-checkpoint-v1\nx', 'x\u202ey', 3, None, ['x']):
            with self.subTest(text=text):
                with self.assertRaises(store.Refusal) as caught:
                    store.post_question(self.project, self.ivid, text, 'op-bad', OWNER, LIMITS)
                self.assertEqual(422, caught.exception.status)
                with self.assertRaises(store.Refusal) as caught:
                    self.guest('answer', text, 'op-bad-answer')
                self.assertEqual(422, caught.exception.status)
        # A skip and a pause carry no text at all: one that carries text is a caller's mistake.
        for kind in ('skip', 'pause'):
            for text in ('x', ' '):
                with self.subTest(kind=kind, text=text):
                    with self.assertRaises(store.Refusal) as caught:
                        self.guest(kind, text, 'op-bad-' + kind)
                    self.assertEqual(('invalid', 422), (caught.exception.code, caught.exception.status))
        with self.assertRaises(store.Refusal) as caught:
            self.guest('pause', None, 'op-bad-none')
        self.assertEqual(422, caught.exception.status)
        for kind in ('note', 'question', 'ack', 'summary', ''):
            with self.subTest(kind=kind):
                with self.assertRaises(store.Refusal) as caught:
                    self.guest(kind, '', 'op-bad-kind')
                self.assertEqual(('invalid', 422), (caught.exception.code, caught.exception.status))
        for link_id in ('il-0123456789AB', 'iv-0123456789ab', 'guest:il-0123456789ab', '', None, 7):
            with self.subTest(link_id=link_id):
                with self.assertRaises(store.Refusal):
                    self.guest('pause', '', 'op-bad-link', link_id=link_id)
        for name in ('', '   ', 'x' * 201, 7, None, 'Rob‫in', 'Robin\x1b[0m'):
            with self.subTest(name=name):
                with self.assertRaises(store.Refusal):
                    self.guest('pause', '', 'op-bad-name', name=name)
        for actor in ({'id': 'svc', 'name': 'S', 'role': 'service'}, {'id': 'a', 'name': 'A', 'role': 'boss'},
                      {'id': '', 'name': 'A', 'role': 'owner'}, {'name': 'A', 'role': 'owner'}):
            with self.subTest(actor=actor):
                with self.assertRaises(store.Refusal) as caught:
                    store.post_question(self.project, self.ivid, 'Where?', 'op-bad-actor', actor, LIMITS)
                self.assertEqual(422, caught.exception.status)
        # Nothing above was written.
        self.assertEqual(['op-q600', 'op-a4000', 'op-q2'], [line['operation_id'] for line in self.lines()])
        # A key may not start with the interview's own namespace, and must be a key at all.
        for op in ('service-pause-1', 'bad id with spaces', '', None, 7, 'x' * 201):
            with self.subTest(op=op):
                with self.assertRaises(store.Refusal) as caught:
                    store.post_question(self.project, self.ivid, 'Q', op, OWNER, LIMITS)
                self.assertEqual(422, caught.exception.status)
        with self.assertRaises(store.Refusal) as caught:
            store.guest_post(self.project, self.ivid, 'pause', '', 'service-pause-1', GUEST_ID, GUEST_NAME, LIMITS)
        self.assertEqual(422, caught.exception.status)
        self.assertEqual(3, len(self.lines()))

    def test_a_retried_operation_replays_its_line_and_a_reused_id_is_refused(self):
        self.make_interview()
        first = self.question()
        again = self.question()
        self.assertTrue(again['replayed'])
        self.assertEqual({k: v for k, v in first.items() if k != 'replayed'},
                         {k: v for k, v in again.items() if k != 'replayed'})
        self.assertEqual(1, len(self.lines()))
        with self.assertRaises(store.Refusal) as caught:
            self.question('Different', 'op-q1')
        self.assertEqual(('operation_reused', 409), (caught.exception.code, caught.exception.status))
        # The key space is the interview's: a key is one line whoever sends it.
        paused = self.guest('pause', '', 'op-p1')
        self.assertFalse(paused['replayed'])
        replayed = self.guest('pause', '', 'op-p1')
        self.assertTrue(replayed['replayed'])
        self.assertEqual(paused['sequence'], replayed['sequence'])
        for call in (lambda: self.guest('pause', '', 'op-q1'),
                     lambda: self.question('Where does it hurt?', 'op-p1'),
                     lambda: self.question('Where does it hurt?', 'op-q1',
                                           actor={'id': 'usr_other', 'name': 'O', 'role': 'owner'}),
                     lambda: self.guest('pause', '', 'op-q1', link_id='il-ffffffffffff', name='Kim (guest)')):
            with self.subTest():
                with self.assertRaises(store.Refusal) as caught:
                    call()
                self.assertEqual(('operation_reused', 409), (caught.exception.code, caught.exception.status))
        self.assertEqual(2, len(self.lines()))
        # A replay answers with the stored line, read again.
        self.assertEqual(1, self.question(op='op-q1')['sequence'])
        self.assertEqual(2, self.guest('pause', '', 'op-p1')['sequence'])
        self.assertIsNone(store.find_operation(self.project, self.ivid, 'op-none'))
        self.assertEqual(2, store.find_operation(self.project, self.ivid, 'op-p1')['sequence'])

    def test_segments_roll_over_by_messages_and_by_bytes(self):
        self.make_interview()
        small = {'segment_messages': 2, 'segment_bytes': 10 ** 6}
        for n in range(5):
            store.guest_post(self.project, self.ivid, 'pause', '', 'op-%d' % n, GUEST_ID, GUEST_NAME, small)
        self.assertEqual(['000001.jsonl', '000002.jsonl', '000003.jsonl'],
                         sorted(p.name for p in self.folder.iterdir() if p.suffix == '.jsonl'))
        self.assertEqual([1, 2], [line['sequence'] for line in store._read_segment(self.folder / '000001.jsonl', 1)])
        self.assertEqual(5, len(self.lines()))
        entry = store.read_index(self.project)['interviews'][self.ivid]
        self.assertEqual([('000001.jsonl', 1, 2), ('000002.jsonl', 3, 4), ('000003.jsonl', 5, 5)],
                         [(s['name'], s['first'], s['last']) for s in entry['segments']])
        self.assertEqual([3, 4, 5], [line['sequence'] for line in store.load_lines(self.project, self.ivid, start=3)])
        self.assertEqual([], store.load_lines(self.project, self.ivid, start=6))
        other = store.create(self.project, OWNER, 'Second', 'Hi.')
        by_bytes = {'segment_bytes': 300}
        for n in range(4):
            store.guest_post(self.project, other['id'], 'pause', '', 'op-%d' % n, GUEST_ID, GUEST_NAME, by_bytes)
        entry = store.read_index(self.project)['interviews'][other['id']]
        self.assertTrue(all(s['bytes'] <= 300 for s in entry['segments']), entry)
        self.assertEqual([1, 2, 3, 4], [s['first'] for s in entry['segments']])
        self.assertEqual(4, len(store.load_lines(self.project, other['id'])))
        self.assertEqual([4], [line['sequence'] for line in store.load_lines(self.project, other['id'], start=4)])

    def test_a_torn_tail_is_set_aside_and_a_complete_last_line_without_its_newline_is_kept(self):
        self.make_interview()
        self.question()
        segment = self.folder / '000001.jsonl'
        raw = segment.read_bytes()
        torn = b'{"schema_version": 1, "sequence": 2, "op'
        segment.write_bytes(raw + torn)                 # a torn second line
        self.assertEqual(1, len(self.lines()))
        quarantine = segment.with_name(segment.name + '.' + hashlib.sha256(torn).hexdigest()[:16] + '.incomplete')
        self.assertTrue(quarantine.is_file())
        self.assertEqual(torn, quarantine.read_bytes())
        self.assertEqual(raw, segment.read_bytes())
        # Reading again finds the same tail set aside under the same name and writes nothing more.
        self.assertEqual(1, len(self.lines()))
        self.assertEqual(1, len(list(self.folder.glob('*.incomplete'))))
        # Writing goes on after the torn line was set aside.
        self.guest('answer', 'Heal.', 'op-a1')
        self.question('Again?', 'op-q2')
        self.assertEqual(3, len(self.lines()))
        complete = segment.read_bytes()
        segment.write_bytes(complete[:-1])              # a complete line that lost its newline
        self.assertEqual(3, len(self.lines()))
        self.assertEqual(complete, segment.read_bytes())
        segment.write_bytes(b'{"bad\n' + complete)      # an invalid line that is not the last one
        with self.assertRaises(store.Refusal) as caught:
            self.lines()
        self.assertEqual(('damaged', 500), (caught.exception.code, caught.exception.status))
        with self.assertRaises(store.Refusal):
            self.question('More?', 'op-q3')
        segment.write_bytes(b'')
        self.assertEqual([], self.lines())
        segment.write_bytes(b'\n')
        with self.assertRaises(store.Refusal):
            self.lines()

    def test_the_index_is_a_cache_rebuilt_from_the_lines(self):
        self.make_interview()
        self.question()
        self.guest('answer', 'Yes.', 'op-a1')
        index_path = self.project / '.interviews' / 'index.json'
        rebuilt = store.read_index(self.project)
        index_path.unlink()
        self.assertEqual(rebuilt, store.read_index(self.project))
        self.assertEqual(rebuilt, store.rebuild_index(self.project))
        index_path.write_text('{broken', encoding='utf-8')
        self.assertEqual(rebuilt, store.read_index(self.project))
        # An index that lags a segment by one line is rebuilt from the files.
        self.question('Three', 'op-q3')
        stale = json.loads(json.dumps(rebuilt))
        stale['interviews'][self.ivid]['segments'][0]['bytes'] -= 10
        stale['interviews'][self.ivid]['last_sequence'] = 2
        index_path.write_text(json.dumps(stale), encoding='utf-8')
        fresh = store.read_index(self.project)
        self.assertEqual(3, fresh['interviews'][self.ivid]['last_sequence'])
        self.assertEqual((self.folder / '000001.jsonl').stat().st_size,
                         fresh['interviews'][self.ivid]['segments'][0]['bytes'])
        # A read rebuilds in memory only: the stale file is replaced by the next append, not by a read.
        self.assertEqual(stale, json.loads(index_path.read_text(encoding='utf-8')))
        # An index naming a segment that is gone, or a damaged interview, is rebuilt too.
        gone = json.loads(index_path.read_text(encoding='utf-8'))
        gone['interviews'][self.ivid]['segments'].append(dict(gone['interviews'][self.ivid]['segments'][0],
                                                              name='000002.jsonl'))
        index_path.write_text(json.dumps(gone), encoding='utf-8')
        self.assertEqual(fresh, store.read_index(self.project))
        marked = json.loads(index_path.read_text(encoding='utf-8'))
        marked['interviews'][self.ivid]['damaged'] = 'Room x is damaged'
        index_path.write_text(json.dumps(marked), encoding='utf-8')
        self.assertEqual(fresh, store.read_index(self.project))
        (self.folder / 'stray.bin').write_bytes(b'x')
        with self.assertRaises(store.Refusal) as caught:
            store.read_index(self.project)
        self.assertEqual('damaged', caught.exception.code)
        (self.folder / 'stray.bin').unlink()
        self.assertEqual({'schema_version': 1, 'interviews': {}}, store.read_index(self.project / 'nowhere'))

    def test_lines_on_disk_are_validated_strictly(self):
        self.make_interview()
        self.question()
        self.guest('answer', 'Yes.', 'op-a1')
        segment = self.folder / '000001.jsonl'
        good = [json.loads(line) for line in segment.read_text(encoding='utf-8').splitlines()]

        def write(*lines):
            segment.write_text(''.join(json.dumps(line) + '\n' for line in lines), encoding='utf-8')

        damages = [
            lambda: write(dict(good[0], kind='note')),                                 # a kind this kit does not know
            lambda: write(dict(good[0], extra=1)),
            lambda: write({k: v for k, v in good[0].items() if k != 'text'}),
            lambda: write(dict(good[0], schema_version=2)),
            lambda: write(dict(good[0], schema_version=True)),
            lambda: write(dict(good[0], sequence=2)),                                  # a log starts at 1
            lambda: write(dict(good[0], sequence=True)),
            lambda: write(dict(good[0], operation_id='bad id')),
            lambda: write(dict(good[0], created_at='2027-01-15 10:00')),
            lambda: write(dict(good[0], text='')),
            lambda: write(dict(good[0], text=7)),
            lambda: write(dict(good[0], author=dict(good[0]['author'], role='guest'))),   # a guest cannot ask
            lambda: write(dict(good[0], author=dict(good[0]['author'], role='service'))),
            lambda: write(dict(good[0], author=dict(good[0]['author'], role='boss'))),
            lambda: write(dict(good[0], author=dict(good[0]['author'], id=' '))),
            lambda: write(dict(good[0], author=dict(good[0]['author'], name=''))),
            lambda: write(dict(good[0], author={k: v for k, v in good[0]['author'].items() if k != 'role'})),
            lambda: write(dict(good[0], author='Carol')),
            lambda: write(dict(good[1], text='')),                                     # an empty answer
            lambda: write(dict(good[1], kind='pause')),                                # a pause that carries text
            lambda: write(dict(good[1], author=dict(good[1]['author'], role='owner'))),  # a member cannot answer
            lambda: write(dict(good[1], link_id='il-0123456789AB')),
            lambda: write(dict(good[1], link_id='iv-0123456789ab')),
            lambda: write(dict(good[1], link_id='il-ffffffffffff')),                    # not the author's link
            lambda: write(dict(good[1], author=dict(good[1]['author'], id='guest:x'))),
            lambda: write({k: v for k, v in good[1].items() if k != 'link_id'}),
            lambda: write(good[0], dict(good[1], sequence=3)),                          # a gap in the log
            lambda: write(good[1], good[0]),                                           # out of order
            lambda: write([good[0]]),
            lambda: write('x'),
        ]
        for index, damage in enumerate(damages):
            with self.subTest(damage=index):
                damage()
                with self.assertRaises(store.Refusal) as caught:
                    self.lines()
                self.assertEqual(('damaged', 500), (caught.exception.code, caught.exception.status))
                # A strict rebuild reads every line and refuses. The cached index is checked by
                # names and sizes only (as a room's is), and a backup copies bytes: neither
                # judges a line.
                with self.assertRaises(store.Refusal) as caught:
                    store.rebuild_index(self.project)
                self.assertEqual('damaged', caught.exception.code)
        write()
        self.assertEqual([], self.lines())
        write(*good)
        self.assertEqual(['question', 'answer'], [line['kind'] for line in self.lines()])

    # -- the guest stamps sidecar --------------------------------------------------------------------
    def test_the_guest_stamps_sidecar_round_trips_and_is_not_a_line(self):
        self.make_interview()
        self.assertIsNone(store.read_guest_stamps(self.project, self.ivid))
        store.save_guest_stamps(self.project, self.ivid, STAMPS)
        self.assertEqual(STAMPS, store.read_guest_stamps(self.project, self.ivid))
        self.assertEqual(STAMPS, json.loads((self.folder / 'guest.json').read_text(encoding='utf-8')))
        self.assertEqual([], self.lines())
        self.assertEqual([self.ivid], store.list_ids(self.project))
        with self.assertRaises(store.Refusal) as caught:
            store.save_guest_stamps(self.project, 'iv-ffffffffffff', STAMPS)
        self.assertEqual(('not_found', 404), (caught.exception.code, caught.exception.status))
        path = self.folder / 'guest.json'
        for broken in ('{', json.dumps(dict(STAMPS, schema_version=2)), json.dumps(dict(STAMPS, extra=1)),
                       json.dumps({k: v for k, v in STAMPS.items() if k != 'saved_at'}),
                       json.dumps(dict(STAMPS, last_activity_raw='1800000000.5')),
                       json.dumps(dict(STAMPS, last_activity_raw=float('inf'))),
                       json.dumps(dict(STAMPS, last_activity_at=0)),
                       json.dumps(dict(STAMPS, last_activity_at='soon')),
                       json.dumps({k: v for k, v in STAMPS.items() if k != 'last_activity_at'}),
                       json.dumps(dict(STAMPS, saved_at='yesterday'))):
            with self.subTest(broken=broken[:60]):
                path.write_text(broken, encoding='utf-8')
                with self.assertRaises(store.Refusal) as caught:
                    store.read_guest_stamps(self.project, self.ivid)
                self.assertEqual('damaged', caught.exception.code)
        # Stamps the service cannot have written are a caller's mistake, not a client's refusal.
        for bad in (dict(STAMPS, extra=True), dict(STAMPS, last_activity_raw=-1),
                    dict(STAMPS, last_activity_raw=float('nan')), dict(STAMPS, last_activity_raw=True),
                    dict(STAMPS, last_activity_at=-1), dict(STAMPS, last_activity_at=float('nan')),
                    dict(STAMPS, last_activity_at=True), {k: v for k, v in STAMPS.items() if k != 'saved_at'},
                    {k: v for k, v in STAMPS.items() if k != 'last_activity_at'}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    store.save_guest_stamps(self.project, self.ivid, bad)
                self.assertNotIsInstance(caught.exception, store.Refusal)
        path.unlink()
        self.assertEqual(0, len(self.lines()))

    # -- its own backup file ------------------------------------------------------------------------
    def test_backup_record_validate_and_restore(self):
        self.assertIsNone(store.backup_record(self.project))
        self.make_interview()
        self.question()
        self.guest('answer', 'Yes.', 'op-a1')
        store.save_guest_stamps(self.project, self.ivid, STAMPS)
        (self.folder / '.item-decisions.lock').write_bytes(b'')
        (self.folder / '000001.jsonl.0123456789abcdef.incomplete').write_bytes(b'torn')
        record = store.backup_record(self.project)
        self.assertEqual(('alpha', 'complete', 1), (record['project'], record['status'], record['schema_version']))
        self.assertEqual({'index.json', self.ivid + '/interview.json', self.ivid + '/000001.jsonl',
                          self.ivid + '/guest.json', self.ivid + '/000001.jsonl.0123456789abcdef.incomplete'},
                         set(record['files']))
        self.assertEqual(sorted(record['files']), list(record['files']))
        self.assertNotIn(self.ivid + '/.item-decisions.lock', record['files'])
        content = base64.b64decode(record['files'][self.ivid + '/000001.jsonl']['base64'])
        self.assertEqual((self.folder / '000001.jsonl').read_bytes(), content)
        self.assertEqual(hashlib.sha256(content).hexdigest(), record['files'][self.ivid + '/000001.jsonl']['sha256'])
        store.validate_backup(record)
        destination = Path(self.tmp.name) / 'copy' / 'alpha'
        destination.mkdir(parents=True)
        self.assertEqual(5, store.restore_files(destination, record))
        self.assertEqual(self.lines(), store.load_lines(destination, self.ivid))
        self.assertEqual(store.read_interview(self.project, self.ivid), store.read_interview(destination, self.ivid))
        self.assertEqual(STAMPS, store.read_guest_stamps(destination, self.ivid))
        copied = store.backup_record(destination)
        self.assertEqual({k: v for k, v in record.items() if k != 'generated_at'},
                         {k: v for k, v in copied.items() if k != 'generated_at'})
        self.assertFalse((destination / '.interviews' / self.ivid / '.item-decisions.lock').exists())
        # A live folder is never overwritten, and an empty one is a fine destination.
        with self.assertRaises(ValueError):
            store.restore_files(destination, record)
        empty_root = Path(self.tmp.name) / 'empty' / 'alpha'
        (empty_root / '.interviews').mkdir(parents=True)
        self.assertEqual(5, store.restore_files(empty_root, record))
        # A damaged, foreign or traversing record is refused before any write.
        first = self.ivid + '/000001.jsonl'
        for damage in ('digest', 'bytes', 'path', 'root', 'traversal', 'rooms', 'status', 'extra', 'no_files',
                       'base64', 'project', 'generated_at'):
            with self.subTest(damage=damage):
                broken = json.loads(json.dumps(record))
                if damage == 'digest':
                    broken['files'][first]['sha256'] = '0' * 64
                elif damage == 'bytes':
                    broken['files'][first]['bytes'] += 1
                elif damage == 'path':
                    broken['files']['elsewhere/interview.json'] = broken['files'][first]
                elif damage == 'root':
                    broken['files']['interview.json'] = broken['files'][first]
                elif damage == 'traversal':
                    broken['files']['../' + self.ivid + '/interview.json'] = broken['files'][first]
                elif damage == 'rooms':
                    broken['files']['r-0123456789ab/room.json'] = broken['files'][first]
                elif damage == 'status':
                    broken['status'] = 'partial'
                elif damage == 'no_files':
                    broken['files'] = {}
                elif damage == 'base64':
                    broken['files'][first]['base64'] = 'not base64!'
                elif damage == 'project':
                    broken['project'] = ' '
                else:
                    broken['generated_at'] = '2027-01-15 10:00'
                with self.assertRaises(ValueError):
                    store.validate_backup(broken)
        with self.assertRaises(ValueError):
            store.validate_backup([record])
        fresh = Path(self.tmp.name) / 'fresh' / 'alpha'
        fresh.mkdir(parents=True)
        tampered = json.loads(json.dumps(record))
        tampered['files'][first]['sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            store.restore_files(fresh, tampered)
        self.assertFalse((fresh / '.interviews').exists())

    def test_rooms_and_interviews_live_apart(self):
        room = rooms.create(self.project, 'Planning', OWNER, rooms.LIMIT_DEFAULTS)
        rooms.post(self.project, room['id'], 'hello', 'op-1', OWNER, rooms.LIMIT_DEFAULTS)
        self.make_interview()
        self.question()
        # The room readers never see the interviews folder, and the interviews backup has no room file.
        self.assertEqual([room['id']], [r['id'] for r in rooms.list_rooms(self.project)])
        room_backup = rooms.backup_record(self.project)
        self.assertTrue(all(name == 'index.json' or name.startswith('r-') for name in room_backup['files']))
        interview_backup = store.backup_record(self.project)
        self.assertTrue(all(name == 'index.json' or name.startswith('iv-') for name in interview_backup['files']))
        self.assertNotIn(self.ivid, {name.split('/')[0] for name in room_backup['files']})
        self.assertNotIn(room['id'], {name.split('/')[0] for name in interview_backup['files']})
        # The rooms store refuses an interview id, and the interview store a room id.
        with self.assertRaises(rooms.Refusal):
            rooms.read_room(self.project, self.ivid)
        with self.assertRaises(store.Refusal):
            store.read_interview(self.project, room['id'])


if __name__ == '__main__':
    unittest.main()
