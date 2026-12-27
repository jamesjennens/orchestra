"""The old words of a decision can be read, and who asked for a change (kittrial-ebjl).

Seven properties, each with a mutant in ``tests/decision_text_mutants.py``:

* P1 every version of title, description and acceptance is shown uncut, with its time, newest first;
* P2 a request is never shown as the author of a version;
* P3 a request is written before each real change of the text and for nothing else;
* P4 a raw comment of the form is refused, and none counts as activity or as an answer;
* P5 an answer over the bound is shortened, keeps the newest version and says so;
* P6 no write through the kit ends the versions of a decision: a flag that does is refused on its own too, and on ``create``;
* P7 a decision is known by every name bd takes for the type, before and after the write.

The host and the web are driven through the real endpoint over a small scripted bd, which answers as bd 1.2.2 was
measured to; the last class asks a real bd.
"""
import contextlib
import hashlib
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import reserved_comments
import test_bd_label_aliases as fixture
import test_http_review_fixes as fixes
import test_http_service as service_tests

endpoint = fixture.endpoint
FORM = 'Kind: decision-text-change-v1\n'
FIELDS = ('title', 'description', 'acceptance_criteria')
FLAGS = (('--title', 'title'), ('--description', 'description'), ('-d', 'description'),
         ('--acceptance', 'acceptance_criteria'))

#: bd as the kit calls it, over one JSON file: show, update, comments add, history. Every accepted write is a commit.
FAKE_BD = '''#!%s
import json, pathlib, sys
store = pathlib.Path(__file__).resolve().parent.parent / 'fake.json'
state = json.loads(store.read_text(encoding='utf-8'))
argv = sys.argv[1:]
actor = argv[argv.index('--actor') + 1] if '--actor' in argv else 'nobody'
args = argv[argv.index('--actor') + 2:] if '--actor' in argv else argv[argv.index('--sandbox') + 1:]
def moment():
    state['clock'] += 1
    return '2026-01-01T%%02d:%%02d:%%02dZ' %% (state['clock'] // 3600, state['clock'] // 60 %% 60, state['clock'] %% 60)
def save():
    store.write_text(json.dumps(state), encoding='utf-8')
def done(value, code=0, said=''):
    save()
    print(json.dumps(value))
    sys.stderr.write(said)
    sys.exit(code)
def commit(row):
    if row['id'] not in state['unkept']:
        state['history'].setdefault(row['id'], []).insert(
            0, {'CommitDate': moment(), 'Issue': {k: v for k, v in row.items() if k != 'comments'}})
def value(names):
    found = [args[i + 1] for i, a in enumerate(args[:-1]) if a in names]
    found += [a.split('=', 1)[1] for a in args if '=' in a and a.split('=', 1)[0] in names]
    return found[-1] if found else None
word = ' '.join(args[:2]) if args[0] == 'comments' else args[0]
if '--help' in args or '-h' in args:
    save(); print('Usage: bd ' + word); sys.exit(0)
state['calls'].append(args)
if word in state['fail'] or (word == 'show' and '--include-comments' in args and 'read again' in state['fail']):
    done({'error': 'the database is locked'}, 1, 'Error: the database is locked')
named = [a for a in args[1:] if a in state['rows']]
if word == 'show':
    if not named:
        done({'error': 'no issues found matching the provided IDs', 'schema_version': 1}, 1, 'no issue found matching')
    done([state['rows'][name] for name in named])
if word == 'comments add':
    comment = {'id': 'c%%d' %% (len(state['calls'])), 'issue_id': args[2], 'author': actor, 'text': args[3], 'created_at': moment()}
    state['rows'][args[2]].setdefault('comments', []).append(comment)
    commit(state['rows'][args[2]])
    done(comment)
if word.startswith('comments'):
    done(state['rows'][args[1]].get('comments') or [])
if word == 'history':
    limit = int(value(('--limit',)) or 0)
    kept = state['history'].get(named[0]) or None
    done(kept[:limit] if kept and limit else kept)
if word in ('list', 'export', 'ready'):
    save()
    rows = list(state['rows'].values())
    print('\\n'.join(json.dumps(row) for row in rows) if word == 'export' else json.dumps(rows))
    sys.exit(0)
if word == 'update':
    for name in named:
        row = state['rows'][name]
        if any(a.split('=')[0] in ('--no-history', '--history', '--ephemeral', '--persistent') for a in args):
            state['unkept'].append(name)
        for flags, key in ((('--title',), 'title'), (('--description', '-d'), 'description'), (('--acceptance',), 'acceptance_criteria'),
                           (('--type', '-t'), 'issue_type'), (('--status', '-s'), 'status'), (('--priority', '-p'), 'priority')):
            new = value(flags)
            if new is not None:
                row[key] = 'decision' if key == 'issue_type' and new.lower() in ('dec', 'adr') else new.strip() if key == 'title' else new
        body = value(('--body-file',))
        if body is not None:
            row['description'] = pathlib.Path(body).read_text(encoding='utf-8')
        if value(('--add-label',)):
            row['labels'] = row['labels'] + [value(('--add-label',))]
        commit(row)
    done([state['rows'][name] for name in named])
done({'ok': True})
''' % sys.executable


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def request_text(fields=None):
    pair = {'before': 'a' * 64, 'after': 'b' * 64}
    return FORM + json.dumps({'schema_version': 1, 'fields': fields or {name: pair for name in FIELDS}})


class Case(unittest.TestCase):
    def module(self, name='decision_text'):
        try:
            return importlib.import_module(name)
        except ImportError:
            self.fail('the kit has no %s' % name)

    def requests_in(self, comments):
        return [json.loads(item['text'][len(FORM):])['fields'] for item in comments or [] if item['text'].startswith(FORM)]


@unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class HostCase(Case):
    """The real endpoint over the scripted bd."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='decision-text-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install(self.root)

    def install(self, root):
        (root / 'bin').mkdir(parents=True, exist_ok=True)
        (root / 'bin' / 'bd').write_text(FAKE_BD, encoding='utf-8')
        (root / 'bin' / 'bd').chmod(0o755)
        (root / 'deployment.private.json').write_text('{"password": "x", "unit": "none", "port": "1"}', encoding='utf-8')
        (root / 'projects' / 'pp' / '.beads').mkdir(parents=True)
        (root / 'projects' / 'pp' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (root / 'fake.json').write_text(json.dumps(
            {'rows': {}, 'history': {}, 'unkept': [], 'fail': [], 'calls': [], 'clock': 0}), encoding='utf-8')

    @contextlib.contextmanager
    def tracker(self):
        path = self.root / 'fake.json'
        state = json.loads(path.read_text(encoding='utf-8'))
        yield state
        path.write_text(json.dumps(state), encoding='utf-8')

    def make(self, name='pp-d1', **extra):
        row = dict({'id': name, 'title': 'First title', 'description': 'First words.', 'acceptance_criteria': 'First test.',
                    'issue_type': 'decision', 'status': 'open', 'priority': 2, 'labels': [], 'comments': [],
                    'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-01-01T00:00:00Z'}, **extra)
        with self.tracker() as state:
            state['rows'][name] = row
            state['history'][name] = [{'CommitDate': '2026-01-01T00:00:00Z',
                                       'Issue': {k: v for k, v in row.items() if k != 'comments'}}]
        return name

    def row(self, name='pp-d1'):
        with self.tracker() as state:
            return state['rows'][name]

    def stop_keeping(self, name='pp-d1'):
        """The row's versions ended before: by a flag given past the kit, or through an older kit."""
        with self.tracker() as state:
            state['unkept'].append(name)

    def fail_at(self, *words):
        with self.tracker() as state:
            state['fail'] = list(words)

    def written(self):
        """The writes bd was asked for, in order."""
        with self.tracker() as state:
            return [' '.join(call[:2]) if call[0] == 'comments' else call[0] for call in state['calls']
                    if call[0] == 'update' or call[:2] == ['comments', 'add']]

    def host(self, action, args, actor='ops', **request):
        try:
            return endpoint.execute(self.root, dict({'project': 'pp', 'actor': actor, 'action': action, 'args': list(args)},
                                                    **request))
        except (ValueError, SystemExit) as refused:
            return {'returncode': 2, 'stdout': '', 'stderr': str(refused)}

    def bd(self, *args, **request):
        return self.host('bd', args, **request)

    def update(self, *args, **request):
        answer = self.bd('update', *args, **request)
        self.assertEqual(0, answer['returncode'], answer)
        return answer

    def asked(self, name='pp-d1'):
        return self.requests_in(self.row(name)['comments'])

    def words(self, name='pp-d1'):
        with contextlib.redirect_stderr(io.StringIO()):
            answer = self.host('history', [name, '--decision-text', '--json'])
        self.assertEqual(0, answer['returncode'], 'the old words of a decision cannot be read: %s' % answer['stderr'])
        return json.loads(answer['stdout'])


class VersionTests(HostCase):
    """P1, P2: what the read shows."""

    def test_every_version_is_there_uncut_with_its_time_newest_first(self):
        long = 'Line one.\n' + 'x' * 19000 + '\n  <b>last</b> \n'
        self.make()
        self.update('pp-d1', '--description', long)
        self.update('pp-d1', '--title', 'Second title', '--acceptance', 'Second test.')
        read = self.words()
        self.assertEqual([('Second title', long, 'Second test.'), ('First title', long, 'First test.'),
                          ('First title', 'First words.', 'First test.')],
                         [tuple(item[name] for name in FIELDS) for item in read['versions']])
        times = [item['at'] for item in read['versions']]
        self.assertEqual(sorted(times, reverse=True), times)
        self.assertEqual(3, len(set(times)))
        for item in read['versions']:
            self.assertEqual({name: digest(item[name]) for name in FIELDS}, item['sha256'])
        self.assertEqual((False, None), (read['older_versions_exist'], read['versions_note']))

    def test_no_version_names_an_author_and_each_list_says_what_it_does_not_prove(self):
        self.make()
        self.update('pp-d1', '--title', 'Second title', actor='somebody')
        read = self.words()
        for item in read['versions']:
            self.assertEqual({'at', 'sha256', *FIELDS}, set(item))
        self.assertNotIn('somebody', json.dumps(read['versions']))
        self.assertIn('does not record who', read['versions_heading'])
        self.assertEqual('Asked for through the kit. It does not prove that the change was made, or by whom. A change made '
                         'past the kit has no entry here.', read['requests_heading'])
        self.assertEqual(['somebody'], [item['asked_by'] for item in read['requests']])

    def test_a_change_made_past_the_kit_is_a_version_without_a_request(self):
        self.make()
        with self.tracker() as state:
            row = state['rows']['pp-d1']
            row['title'] = 'Changed past the kit'
            state['history']['pp-d1'].insert(0, {'CommitDate': '2026-01-01T09:00:00Z', 'Issue': dict(row)})
        read = self.words()
        self.assertEqual(['Changed past the kit', 'First title'], [item['title'] for item in read['versions']])
        self.assertEqual([], read['requests'])

    def test_the_hosts_plain_history_of_a_decision_carries_them_and_no_other_read_does(self):
        self.make()
        self.make('pp-t1', issue_type='task')
        self.update('pp-d1', '--title', 'Second title')
        plain = json.loads(self.host('history', ['pp-d1'])['stdout'])
        self.assertIn('decision_text', plain)
        self.assertEqual(['Second title', 'First title'], [item['title'] for item in plain['decision_text']['versions']])
        self.assertNotIn('decision_text', json.loads(self.host('history', ['pp-t1'])['stdout']))
        self.assertNotIn('decision_text', json.loads(self.host('history', ['pp-d1', '--recent', '5'])['stdout']))
        self.assertIn('is not a decision', self.host('history', ['pp-t1', '--decision-text'])['stderr'])

    def test_a_history_that_cannot_be_read_leaves_the_requests_and_the_tasks_own_history(self):
        self.make()
        self.update('pp-d1', '--title', 'Second title')
        self.fail_at('history')
        read = self.words()
        self.assertEqual(([], None, 1), (read['versions'], read['older_versions_exist'], len(read['requests'])))
        self.assertIn('could not be read', read['versions_note'])
        self.assertEqual(0, self.host('history', ['pp-d1'])['returncode'])

    def test_a_tracker_that_stopped_keeping_versions_is_said(self):
        self.make()
        self.stop_keeping()
        self.update('pp-d1', '--title', 'Second title')
        read = self.words()
        self.assertEqual(['First title'], [item['title'] for item in read['versions']])
        self.assertIn('stopped keeping versions', read['versions_note'])


class BoundTests(Case):
    """P5: at most 100 versions, 1 MB and 100 requests, and the answer says when some are left out."""

    def history(self, texts, comments_between=0):
        commits = []
        for number, text in enumerate(texts):
            for extra in range(comments_between + 1):
                second = number * (comments_between + 1) + extra
                commits.insert(0, {'CommitDate': '2026-01-01T%02d:%02d:%02dZ' % (second // 3600, second // 60 % 60, second % 60),
                                   'Issue': {'title': 'T%d' % number, 'description': text}})
        return commits

    def read(self, commits):
        words = self.module()
        import field_history
        asked = []

        def reader(limit, most):
            asked.append((limit, most))
            text = json.dumps(commits[:limit] if limit else commits)
            if most is not None and len(text) > most:
                raise field_history.TooLarge('over')
            return text
        try:
            items, older = words.read_versions(reader)
        except field_history.TooLarge:
            self.fail('a history over the bound gave no answer')
        return items, older, asked

    def test_a_history_over_the_bound_is_shortened_and_says_so(self):
        items, older, asked = self.read(self.history(['%03d' % n + 'x' * 60000 for n in range(40)]))
        self.assertTrue(older)
        self.assertEqual('T39', items[0]['title'])
        self.assertTrue(1 < len(items) < 40, len(items))
        self.assertLessEqual(sum(len(item['description']) for item in items), 1024 * 1024)
        self.assertEqual([0, 100, 20, 5], [limit for limit, _most in asked][:4])

    def test_the_newest_version_is_shown_whole_even_when_it_alone_is_over_the_bound(self):
        big = 'y' * (1024 * 1024 + 10)
        items, older, _asked = self.read(self.history(['small', big]))
        self.assertEqual(([big], True), ([item['description'] for item in items], older))
        items, older, _asked = self.read(self.history([big]))
        self.assertEqual(([big], False), ([item['description'] for item in items], older))

    def test_at_most_a_hundred_versions_and_comments_do_not_use_them_up(self):
        items, older, _asked = self.read(self.history(['v%d' % n for n in range(100)], comments_between=3))
        self.assertEqual((100, False), (len(items), older))
        items, older, _asked = self.read(self.history(['v%d' % n for n in range(101)]))
        self.assertEqual((100, True, 'v100', 'v1'), (len(items), older, items[0]['description'], items[-1]['description']))

    def test_the_answer_says_that_older_ones_exist_without_a_number(self):
        words = self.module()
        row = {'id': 'pp-d1', 'title': 'T', 'comments': [
            {'id': 'c%d' % n, 'author': 'ops', 'text': request_text(), 'created_at': '2026-01-01T00:%02d:%02dZ' % (n // 60, n % 60)}
            for n in range(103)]}
        read = words.answer(row, lambda: words.read_versions(
            lambda limit, most: json.dumps([{'CommitDate': '2026-01-01T00:00:%02dZ' % (n % 60), 'Issue': {'title': 'T' if n == 59 else str(n)}}
                                            for n in range(60)][::-1])))
        self.assertEqual((100, True, 'c102', 'c3'), (len(read['requests']), read['older_requests_exist'],
                                                     read['requests'][0]['comment_id'], read['requests'][-1]['comment_id']))
        self.assertRegex(read['requests_note'], r'^Older requests exist\D*$')
        items, older = words.versions([(moment, {name: str(n) for name in FIELDS})
                                       for n, moment in enumerate([self.moment()] * 120)])
        note = words.answer(dict(row, **{name: '0' for name in FIELDS}), lambda: (items, older))['versions_note']
        self.assertRegex(note, r'^Older versions exist\D*$')

    @staticmethod
    def moment():
        import datetime
        return datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


class RequestTests(HostCase):
    """P3, P6, P7 on the host: when a request is written, and when the text stays as it is."""

    def test_each_text_flag_that_changes_the_text_writes_one_request_before_the_change(self):
        for flag, field in FLAGS:
            with self.subTest(flag=flag):
                name = self.make('pp-' + uuid.uuid4().hex[:6])
                with self.tracker() as state:
                    state['calls'] = []
                before = self.row(name)[field]
                self.update(name, flag, 'New words', actor='somebody')
                self.assertEqual(['comments add', 'update'], self.written())
                (fields,) = self.asked(name)
                self.assertEqual({'before': digest(before), 'after': digest('New words')}, fields[field])
                self.assertEqual([field], [key for key in FIELDS if fields[key]['before'] != fields[key]['after']])
                self.assertEqual('somebody', self.row(name)['comments'][0]['author'])
                self.assertEqual('New words', self.row(name)[field])

    def test_a_body_file_is_compared_by_its_text(self):
        self.make()
        for text, count in (('First words.', 0), ('Other words.', 1)):
            self.update('pp-d1', '@attachment:d', attachments={'d': {'flag': '--body-file', 'text': text}})
            self.assertEqual(count, len(self.asked()))
        self.assertEqual(['Other words.'], [self.row()['description']])

    def test_no_request_without_a_real_change(self):
        self.make()
        self.make('pp-t1', issue_type='task')
        for args in (['pp-d1', '--title', 'First title'], ['pp-d1', '--title', '  First title\n'], ['pp-d1', '--description', 'First words.'],
                     ['pp-d1', '--status', 'open'], ['pp-d1', '--priority', '1'], ['pp-d1', '--title', 'Other', '--title', 'First title'],
                     ['pp-t1', '--title', 'Another title']):
            with self.subTest(args=args):
                self.update(*args)
                self.assertEqual([], self.asked() + self.asked('pp-t1'))

    def test_no_request_for_help_a_dry_run_or_a_refused_write(self):
        self.make()
        for args in (['pp-d1', '--title', 'Other', '--help'], ['pp-d1', '--title', 'Other', '--dry-run'],
                     ['pp-d1', '--title', 'Other', '--readonly'], ['pp-d1', '--title', 'Other', '--no-such-flag'],
                     ['pp-none', '--title', 'Other'], ['pp-d1', '--title', 'Other', '--add-label', 'requirement:accepted']):
            with self.subTest(args=args):
                self.bd('update', *args)
                self.assertEqual([], self.asked())

    def test_a_repeat_with_the_same_key_writes_no_second_request(self):
        self.make()
        for _ in range(2):
            self.update('pp-d1', '--title', 'Second title', operation_id='op-decision-text-1')
        self.assertEqual(1, len(self.asked()))
        self.assertEqual(['comments add', 'update'], self.written())

    def test_a_request_that_cannot_be_written_leaves_the_text_as_it_was(self):
        for word in ('comments add', 'read again'):
            with self.subTest(fails=word):
                self.make()
                self.fail_at(word)
                answer = self.bd('update', 'pp-d1', '--title', 'Second title', operation_id='op-' + word.replace(' ', '-'))
                self.fail_at()
                self.assertEqual((2, 503), (answer['returncode'], answer.get('delegation_status')), answer)
                self.assertEqual('First title', self.row()['title'])
                # Nothing was changed, so the same key may be used again.
                self.update('pp-d1', '--title', 'Second title', operation_id='op-' + word.replace(' ', '-'))
                self.assertEqual(1, len(self.asked()))

    def test_a_change_that_bd_refuses_leaves_its_request(self):
        self.make()
        self.fail_at('update')
        self.assertNotEqual(0, self.bd('update', 'pp-d1', '--title', 'Second title')['returncode'])
        self.fail_at()
        self.assertEqual(('First title', 1), (self.row()['title'], len(self.asked())))

    def test_one_write_of_two_decisions_writes_one_request_for_each_that_changes(self):
        self.make()
        self.make('pp-d2', title='Shared title')
        self.make('pp-d3')
        self.update('pp-d1', 'pp-d2', 'pp-d3', '--title', 'Shared title')
        self.assertEqual([1, 0, 1], [len(self.asked(name)) for name in ('pp-d1', 'pp-d2', 'pp-d3')])

    def test_a_change_of_the_text_that_ends_the_versions_is_refused(self):
        self.make()
        for flag in ('--no-history', '--no-history=true', '--no-history=false', '--history', '--ephemeral', '--persistent'):
            with self.subTest(flag=flag):
                answer = self.bd('update', 'pp-d1', '--title', 'Second title', flag)
                self.assertEqual(2, answer['returncode'], answer)
                if flag != '--ephemeral':            # an older guard refuses that one on any row
                    self.assertEqual(422, answer.get('delegation_status'), answer)
                    self.assertIn(flag.split('=')[0], answer['stderr'])
                self.assertEqual(('First title', []), (self.row()['title'], self.asked()))
        self.assertEqual([], self.written())

    def refused_for_good(self, answer, flag):
        self.assertEqual((2, 422), (answer['returncode'], answer.get('delegation_status')), answer)
        self.assertIn(flag.split('=')[0], answer['stderr'])
        self.assertIn('stop keeping versions of it for good', answer['stderr'])

    def test_a_flag_that_ends_the_versions_is_refused_without_a_change_of_the_text(self):
        self.make()
        self.make('pp-l1', issue_type='task', labels=['decision'])
        self.make('pp-t1', issue_type='task')
        for flag in ('--no-history', '--no-history=true', '--no-history=false', '--history', '--history=false', '--persistent',
                     '--persistent=0', '--ephemeral=false'):
            for args in (['pp-d1', flag], ['pp-l1', flag], ['pp-t1', 'pp-d1', flag], ['pp-d1', '--status', 'open', flag],
                         ['pp-d1', '--title', 'First title', flag], ['pp-l1', '--remove-label', 'decision', flag],
                         ['pp-d1', '--type', 'task', flag]):
                with self.subTest(args=args):
                    self.refused_for_good(self.bd('update', *args), flag)
        self.assertEqual([], self.written())
        self.assertEqual([], self.asked())

    def test_the_flag_is_refused_on_a_row_that_the_same_call_makes_a_decision(self):
        self.make('pp-t1', issue_type='task')
        for flag in ('--no-history', '--history', '--persistent', '--ephemeral=false'):
            for kind in (['--type', 'decision'], ['-t', 'dec'], ['--type=ADR'], ['--add-label', 'decision'], ['--set-labels', 'a,decision']):
                with self.subTest(flag=flag, kind=kind):
                    self.refused_for_good(self.bd('update', 'pp-t1', *kind, flag), flag)
        self.assertEqual(([], 'task'), (self.written(), self.row('pp-t1')['issue_type']))

    def test_an_ephemeral_row_keeps_the_sentence_of_the_older_guard(self):
        self.make()
        for flag in ('--ephemeral', '--ephemeral=true'):
            answer = self.bd('update', 'pp-d1', flag)
            self.assertEqual(2, answer['returncode'])
            self.assertIn('making an existing row ephemeral', answer['stderr'])
        self.refused_for_good(self.bd('update', 'pp-d1', '--ephemeral=false'), '--ephemeral')

    def test_the_flags_stay_allowed_on_other_rows_and_no_ordinary_write_reads_a_row_again(self):
        self.make()
        self.make('pp-t1', issue_type='task')
        for args in (['pp-t1', '--no-history'], ['pp-t1', '--persistent', '--title', 'Another title'], ['pp-d1', '--status', 'open'],
                     ['pp-d1', '--type', 'task'], ['pp-d1', '--type', 'decision']):
            self.update(*args)
        self.assertEqual(['update'] * 5, self.written())
        with self.tracker() as state:
            # The attestation guard has a read of its own; this is the one a request needs.
            self.assertEqual([], [call for call in state['calls'] if call[-2:] == ['--include-comments', '--json']])

    def test_a_decision_whose_versions_ended_before_can_still_be_changed(self):
        self.make()
        self.stop_keeping()
        self.update('pp-d1', '--title', 'Second title')
        self.update('pp-d1', '--status', 'open')
        self.assertEqual(('Second title', 1), (self.row()['title'], len(self.asked())))
        read = self.words()
        self.assertEqual(['First title'], [item['title'] for item in read['versions']])
        self.assertIn('stopped keeping versions', read['versions_note'])
        self.refused_for_good(self.bd('update', 'pp-d1', '--history'), '--history')

    def created(self):
        with self.tracker() as state:
            return [call for call in state['calls'] if call[0] == 'create']

    def test_a_new_decision_without_versions_is_refused(self):
        self.make('pp-p1', issue_type='task', labels=['decision'])
        for flag in ('--no-history', '--no-history=true', '--ephemeral', '--ephemeral=1'):
            for kind in (['--type', 'decision'], ['-t', 'dec'], ['--type=ADR'], ['--type', 'task', '--type', 'adr'],
                         ['-l', 'a,decision'], ['--label', 'decision'], ['--labels', 'a', '--labels', 'decision'],
                         ['--parent', 'pp-p1'], ['--parent', 'pp-p1', '--no-inherit-labels=false'],
                         ['--type', 'decision', '--dry-run']):
                with self.subTest(flag=flag, kind=kind):
                    answer = self.bd('create', 'A title', *kind, flag)
                    self.assertEqual((2, 422), (answer['returncode'], answer.get('delegation_status')), answer)
                    self.assertIn(flag.split('=')[0], answer['stderr'])
                    self.assertIn('no versions of it', answer['stderr'])
        self.assertEqual(([], []), (self.created(), self.written()))

    def test_a_parent_that_cannot_be_read_again_makes_no_row(self):
        words = self.module()

        def locked(argv):
            raise ValueError('the database is locked')
        for run in (locked, lambda argv: '[]', lambda argv: '[{"id": "pp-p1"}, {"id": "pp-p2"}]'):
            try:
                words.ask(run, ['create', 'A title', '--parent', 'pp-p1', '--no-history'], {}, [])
                self.fail('the row would have been made')
            except words.Refusal as refused:
                self.assertEqual(503, refused.status)
                self.assertIn('Nothing was written', str(refused))

    def test_every_other_new_row_is_made_as_before(self):
        self.make('pp-p1', issue_type='task', labels=['decision'])
        self.make('pp-t1', issue_type='task')
        calls = (['--no-history'], ['--ephemeral', '--type', 'task'], ['--type', 'decision'], ['--type', 'decision', '--no-history=false'],
                 ['--type', 'dec', '--no-history', '--no-history=false'], ['--parent', 'pp-p1'], ['--parent', 'pp-t1', '--no-history'],
                 ['--parent', 'pp-p1', '--no-inherit-labels', '--no-history'], ['--deps', 'pp-p1', '--no-history'],
                 ['--type', 'decision', '--description', '--no-history'])
        for args in calls:
            with self.subTest(args=args):
                answer = self.bd('create', 'A title', *args)
                self.assertEqual(0, answer['returncode'], answer)
        self.assertEqual((len(calls), []), (len(self.created()), self.written()))

    def test_a_text_from_standard_input_is_refused_for_a_decision(self):
        self.make()
        answer = self.bd('update', 'pp-d1', '--stdin')
        self.assertEqual(2, answer['returncode'])
        self.assertEqual([], self.written())

    def test_a_decision_is_known_by_every_name_before_and_after_the_write(self):
        words = self.module()
        for name in ('decision', 'dec', 'DEC', 'adr', 'aDr'):
            self.assertTrue(words.is_decision({'issue_type': name}), name)
            with self.subTest(before=name):
                issue = self.make('pp-' + uuid.uuid4().hex[:6], issue_type=name)
                self.update(issue, '--title', 'Second title')
                self.assertEqual(1, len(self.asked(issue)))
            with self.subTest(after=name):
                issue = self.make('pp-' + uuid.uuid4().hex[:6], issue_type='task')
                self.update(issue, '--title', 'Second title', '--type', name)
                self.assertEqual(1, len(self.asked(issue)))
        for name in ('task', 'Decision', ' adr', 'decisions', None, 5):
            self.assertFalse(words.is_decision({'issue_type': name}), name)
        issue = self.make('pp-label', issue_type='task', labels=['decision'])
        self.update(issue, '--title', 'Second title', '--remove-label', 'decision')
        self.assertEqual(1, len(self.asked(issue)))
        issue = self.make('pp-label2', issue_type='task')
        self.update(issue, '--title', 'Second title', '--add-label', 'decision')
        self.assertEqual(1, len(self.asked(issue)))
        issue = self.make('pp-away')
        self.update(issue, '--title', 'Second title', '--type', 'task')
        self.assertEqual(1, len(self.asked(issue)))


class FormTests(HostCase):
    """P4: the form is the server's own, and a request is no activity and no answer."""

    def test_a_raw_comment_of_the_form_is_refused_in_every_version(self):
        self.make()
        for text in (request_text(), FORM + 'x', request_text().replace('-v1', '-v2'), request_text().replace('-v1', '-v17')):
            with self.subTest(text=text[:40]):
                answer = self.bd('comments', 'add', 'pp-d1', text)
                self.assertNotEqual(0, answer['returncode'])
                self.assertEqual([], self.row()['comments'])
        self.assertIsNotNone(reserved_comments.reserved_match(request_text()))
        self.assertTrue(reserved_comments.is_record_comment(request_text()))
        self.assertIn('decision-text-change', reserved_comments._RECORD_KIND_RESERVATIONS)

    def test_a_request_answers_no_wait_and_is_nobodys_activity(self):
        import briefing
        import datetime
        import lanes
        import task_assignment
        import waits
        old, new = '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z'
        saved = {'id': 'c1', 'author': 'worker', 'text': 'checkpoint', 'created_at': old}

        def seen(text, author):
            comment = {'id': 'c2', 'author': author, 'text': text, 'created_at': new}
            row = {'id': 'pp-d1', 'assignee': 'worker', 'created_at': old, 'updated_at': old, 'comments': [saved, comment]}
            now = datetime.datetime(2026, 1, 3, tzinfo=datetime.timezone.utc)
            return {'others': briefing.newer_comment_by_other(row, saved),
                    'wrote': briefing.wrote_since(row, saved, author),
                    'holder': waits.holder_activity_timestamp(row, author),
                    'idle': lanes.holder_idle_seconds(dict(row, comments=[comment]), author, now),
                    'last': lanes.holder_last_write(row, author),
                    'lane': lanes.lane_writes([dict(row, comments=[comment])], {}, author),
                    'holds': task_assignment._comment_author_holds(comment, author)}
        plain, request = seen('An answer.', 'other'), seen(request_text(), 'other')
        self.assertTrue(plain['others'] and plain['wrote'] and plain['holds'])
        self.assertEqual((False, False, False), (request['others'], request['wrote'], request['holds']))
        for name in ('holder', 'idle', 'last', 'lane'):
            self.assertNotEqual(plain[name], request[name], name)
        self.assertTrue(any(request_text().startswith(prefix) for prefix in waits._NON_ANSWER_PREFIXES))

    def test_the_tasks_history_does_not_list_a_request_as_a_comment(self):
        self.make()
        self.update('pp-d1', '--title', 'Second title')
        self.assertEqual(1, len(self.asked()))
        answer = json.loads(self.host('history', ['pp-d1', '--kind', 'comment'])['stdout'])
        self.assertNotIn('decision-text-change', json.dumps(answer))

    def test_a_malformed_request_is_not_listed(self):
        words = self.module()
        good = {name: {'before': 'a' * 64, 'after': 'b' * 64} for name in FIELDS}
        self.assertEqual(good, words.parse(request_text()))
        for text in (None, 'Kind: decision-text-change-v1', FORM, FORM + '[]', FORM + '{"schema_version":1}',
                     request_text(dict(good, extra=good['title'])), request_text({'title': good['title']}),
                     request_text(dict(good, title={'before': 'A' * 64, 'after': 'b' * 64})),
                     FORM + json.dumps({'schema_version': True, 'fields': good}), FORM + '[' * 5000):
            self.assertIsNone(words.parse(text), str(text)[:60])


# -- the web -------------------------------------------------------------------------------------------------------
class WebCase(HostCase):
    """The real web service over the real endpoint and the scripted bd. No route takes a flag, so there is no help, no
    dry run and no --no-history to ask for here."""

    def setUp(self):
        super().setUp()
        import http_service
        root = self.root

        class Harness(fixes.Harness):
            def make_backend(harness):
                return http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(root), service=harness.service)
        self.web = Harness(methodName='runTest')
        self.web.setUp()
        self.addCleanup(self.web.doCleanups)
        admin = self.web.admin_token()
        self.user = self.web.create_account(admin, 'pat', 'pat-password-1')
        self.web.create_account(admin, 'out', 'out-password-1')
        made = self.web.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'Texts'}, token=admin)
        self.assertEqual(201, made.status, made.data)
        self.assertEqual(200, self.web.request('PUT', '/v1/projects/pp/members/' + self.user, {'role': 'owner'}, token=admin).status)
        self.token = self.web.login('pat', 'pat-password-1')[0]
        self.outside = self.web.login('out', 'out-password-1')[0]

    def patch(self, body, key=None):
        return self.web.request('PATCH', '/v1/projects/pp/tasks/pp-d1', body, token=self.token, key=key or 'k-' + uuid.uuid4().hex)

    def get(self, name='pp-d1', token=None):
        return self.web.request('GET', '/v1/projects/pp/tasks/%s/decision-text' % name, token=token or self.token)


class WebTests(WebCase):

    def test_a_change_writes_one_request_and_a_repeat_or_an_unchanged_text_none(self):
        self.make()
        for _ in range(2):
            answer = self.patch({'title': 'Second title'}, key='the-same-key-0001')
            self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(1, len(self.asked()))
        self.assertEqual(200, self.patch({'title': 'Second title', 'priority': 1}).status)
        self.assertEqual(1, len(self.asked()))
        self.assertEqual(422, self.patch({'title': ''}).status)
        self.assertEqual(1, len(self.asked()))

    def test_a_request_that_cannot_be_written_answers_503_and_changes_nothing(self):
        self.make()
        self.fail_at('comments add')
        answer = self.patch({'title': 'Second title'}, key='the-same-key-0002')
        self.assertEqual(503, answer.status, answer.data)
        self.assertIn('was not changed', json.dumps(answer.data))
        self.assertEqual('First title', self.row()['title'])
        self.fail_at()
        self.assertEqual(200, self.patch({'title': 'Second title'}, key='the-same-key-0002').status)
        self.assertEqual(1, len(self.asked()))

    def test_the_route_gives_both_lists_with_the_name_of_who_asked(self):
        self.make()
        self.make('pp-t1', issue_type='task')
        self.assertEqual(200, self.patch({'description': 'Other <i>words</i>.'}).status)
        answer = self.get()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['Other <i>words</i>.', 'First words.'], [item['description'] for item in answer.data['versions']])
        (request,) = answer.data['requests']
        self.assertEqual('pat', request['asked_by_name'])
        self.assertIn(self.user, request['asked_by'])
        self.assertEqual(404, self.get('pp-t1').status)
        self.assertIn(self.get(token=self.outside).status, (403, 404))
        self.assertNotIn('decision-text-change', json.dumps(self.web.request(
            'GET', '/v1/projects/pp/tasks/pp-d1/history?limit=20', token=self.token).data))


class InProcessTests(Case):
    """The backend that keeps everything in memory keeps the versions there too."""

    def setUp(self):
        self.web = service_tests.ServerHarness(methodName='runTest')
        self.web.setUp()
        self.addCleanup(self.web.doCleanups)
        self.principal = type('P', (), {'user_id': 'usr_' + 'a' * 16, 'actor': 'http/usr_' + 'a' * 16})()
        self.backend = self.web.backend
        self.backend.state['tasks']['d1'] = {
            'id': 'd1', 'project_id': 'p', 'title': 'First title', 'description': 'First words.', 'status': 'open', 'priority': 2,
            'issue_type': 'adr', 'assignee': None, 'review_state': 'none', 'version': 1, 'created_by': 'x',
            'created_at': '2026-01-01T00:00:00Z', 'attachments': []}

    def change(self, **fields):
        task = self.backend.state['tasks']['d1']
        return self.backend._task_update(self.principal, 'p', dict(fields, task_id='d1', version=task['version']))

    def asked(self):
        return self.requests_in(self.backend.state['tasks']['d1'].get('comments'))

    def test_a_real_change_writes_a_request_and_keeps_the_version_and_nothing_else_does(self):
        from http_auth import HttpError
        self.change(title='First title ', description='First words.\n')
        self.change(priority=1)
        self.assertEqual([], self.asked())
        for refused in ({'title': 'Other', 'priority': 9}, {'title': ' '}):
            with self.assertRaises(HttpError):
                self.change(**refused)
        self.assertEqual(([], 'First title'), (self.asked(), self.backend.state['tasks']['d1']['title']))
        self.change(description='  Second words.\n')
        (fields,) = self.asked()
        # The digest is of the text as this backend stores it.
        self.assertEqual({'before': digest('First words.'), 'after': digest('Second words.')}, fields['description'])
        read = self.backend.decision_text('p', 'd1')
        self.assertEqual(['Second words.', 'First words.'], [item['description'] for item in read['versions']])
        self.assertEqual(('2026-01-01T00:00:00Z', None), (read['versions'][-1]['at'], read['versions_note']))
        self.assertEqual([self.principal.actor], [item['asked_by'] for item in read['requests']])

    def test_a_request_makes_no_event_so_it_is_no_activity(self):
        self.change(title='Second title')
        self.assertEqual(1, len(self.asked()))
        self.assertEqual(['task-updated'], [event['action'] for event in self.backend.state['events'] if event['task'] == 'd1'])

    def test_the_versions_in_memory_are_bounded(self):
        for number in range(105):
            self.change(title='Title %d' % number)
        self.assertEqual(105, len(self.asked()))
        read = self.backend.decision_text('p', 'd1')
        self.assertEqual((100, True, 'Title 104'), (len(read['versions']), read['older_versions_exist'], read['versions'][0]['title']))
        self.assertEqual((100, True), (len(read['requests']), read['older_requests_exist']))

    def test_the_route_over_http_with_a_repeat_of_the_same_key(self):
        web = self.web
        web.create_account(web.admin_token(), 'pat', 'pat-password-1')
        token = web.login('pat', 'pat-password-1')[0]
        pid = web.create_project(token, 'Texts')
        task = web.request('POST', '/v1/projects/%s/tasks' % pid, {'title': 'First title'}, token=token, key='make-task-0001')
        self.assertEqual(201, task.status, task.data)
        path = '/v1/projects/%s/tasks/%s' % (pid, task.data['id'])
        self.assertEqual(404, web.request('GET', path + '/decision-text', token=token).status)
        self.backend.state['tasks'][task.data['id']]['issue_type'] = 'decision'
        for _ in range(2):
            changed = web.request('PATCH', path, {'title': 'Second title', 'version': 1}, token=token, key='the-same-key-0003')
            self.assertEqual(200, changed.status, changed.data)
        read = web.request('GET', path + '/decision-text', token=token)
        self.assertEqual(200, read.status, read.data)
        self.assertEqual((2, 1), (len(read.data['versions']), len(read.data['requests'])))


class PageTests(Case):
    """The section on the task's page: closed at first, read when it is opened, and text shown as text."""

    def page(self, read, fails=False):
        import test_http_web
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        code = """await import(process.argv[1]);
const view=await import(process.argv[2]);
const [read,fails]=JSON.parse(process.argv[3]);
let calls=0;
const fold=view.decisionTextFold(async ()=>{calls+=1; if (fails) throw new Error('no answer'); return read;});
const host=document.createElement('div');
host.appendChild(fold);
const first={open:!!fold.open,calls,text:host.textContent};
fold.open=true; await fold.listeners.toggle[0]();
const read1=calls;
await fold.listeners.toggle[0]();
console.log(JSON.stringify({first,read1,calls,text:host.textContent,
  markup:host.querySelectorAll('img').length+host.querySelectorAll('script').length,
  pre:[...host.querySelectorAll('pre')].map((e)=>e.textContent),
  kinds:['decision','dec','ADR','task','Decision'].map((t)=>view.isDecision({issue_type:t})),
  label:view.isDecision({issue_type:'task',labels:['decision']})}));"""
        done = test_http_web.run_node_module(self, node, code, (KIT / 'tests/web_dom_shim.mjs').as_uri(),
                                             (KIT / 'web/js/views/decision_text.js').as_uri(), json.dumps([read, fails]))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def read(self):
        text = '<img src=x onerror=1>\n  **bold** ' + 'z' * 5000
        same = {'before': 'c' * 64, 'after': 'c' * 64}
        return text, {
            'versions_heading': 'VERSIONS', 'requests_heading': 'REQUESTS', 'versions_note': 'OLDER-V', 'requests_note': 'OLDER-R',
            'versions': [{'at': '2026-01-02T00:00:00Z', 'title': '<script>x</script>', 'description': text, 'acceptance_criteria': '',
                          'sha256': {name: 'd' * 64 for name in FIELDS}}],
            'requests': [{'asked_by': 'usr_x', 'asked_by_name': 'Pat', 'asked_at': '2026-01-03T00:00:00Z', 'comment_id': 'c1',
                          'fields': {'title': {'before': 'a' * 64, 'after': 'b' * 64}, 'description': same,
                                     'acceptance_criteria': same}}]}

    def test_it_is_closed_and_unread_until_opened_and_then_read_once(self):
        _text, read = self.read()
        out = self.page(read)
        self.assertEqual({'open': False, 'calls': 0, 'text': 'Earlier texts of this decision'}, out['first'])
        self.assertEqual((1, 1), (out['read1'], out['calls']))

    def test_the_texts_are_whole_and_are_text(self):
        text, read = self.read()
        out = self.page(read)
        self.assertEqual((0, ['<script>x</script>', text]), (out['markup'], out['pre']))

    def test_it_names_who_asked_only_in_the_list_of_requests(self):
        _text, read = self.read()
        words = self.page(read)['text']
        versions, requests = words.split('REQUESTS')
        self.assertNotIn('Pat', versions)
        self.assertIn('Pat asked', requests)
        self.assertIn('to change: title', requests)
        self.assertIn('OLDER-V', versions)
        self.assertIn('OLDER-R', requests)

    def test_a_read_that_failed_is_said_and_tried_again(self):
        out = self.page(self.read()[1], fails=True)
        self.assertEqual(2, out['calls'])

    def test_the_page_knows_a_decision_by_the_same_names(self):
        out = self.page(self.read()[1])
        self.assertEqual(([True, True, True, False, False], True), (out['kinds'], out['label']))
        task = (KIT / 'web/js/views/task.js').read_text(encoding='utf-8')
        self.assertIn('isDecision(t) ? decisionTextFold(', task)


class NoWaitWordsTests(unittest.TestCase):
    """The label no-wait: the page and the guide say that nobody checks who sets it."""

    def test_both_places_say_it(self):
        for name in ('web/js/views/waiting.js', 'docs/FINDING_WORK.md'):
            text = ' '.join((KIT / name).read_text(encoding='utf-8').split())
            self.assertIn('nobody checks who sets it', text, name)


# -- a real bd -----------------------------------------------------------------------------------------------------
@unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class RealBdDecisionTextTests(Case):
    """What the scripted bd stands for, asked of the real one."""

    @classmethod
    def setUpClass(cls):
        cls.runtime = type('DecisionTextRuntime', (fixture.RealBdLabelAliasTests,), {})
        cls.runtime.setUpClass()
        cls.bound = cls.runtime(methodName='runTest')

    @classmethod
    def tearDownClass(cls):
        cls.runtime.tearDownClass()

    def host(self, action, *args):
        try:
            return endpoint.execute(self.runtime.root, {'project': 'pp', 'actor': 'ops', 'action': action, 'args': list(args)})
        except (ValueError, SystemExit) as refused:
            return {'returncode': 2, 'stdout': '', 'stderr': str(refused)}

    def make(self, kind='decision', title='First title'):
        answer = self.host('bd', 'create', title, '--type', kind, '--description', 'First words.', '--acceptance', 'First test.', '--json')
        self.assertEqual(0, answer['returncode'], answer)
        return json.loads(answer['stdout'])['id']

    def words(self, issue):
        with contextlib.redirect_stderr(io.StringIO()):
            answer = self.host('history', issue, '--decision-text', '--json')
        self.assertEqual(0, answer['returncode'], 'the old words of a decision cannot be read: %s' % answer['stderr'])
        return json.loads(answer['stdout'])

    def test_the_old_words_and_the_requests_of_every_name_of_the_type(self):
        for kind in ('decision', 'dec', 'ADR'):
            with self.subTest(kind=kind):
                issue = self.make(kind)
                self.assertEqual(0, self.host('bd', 'update', issue, '--title', '\u00a0Second title ', '-d', 'Two\r\n\n')['returncode'])
                self.assertEqual(0, self.host('bd', 'update', issue, '--title', 'Second title')['returncode'])
                self.assertEqual(0, self.host('bd', 'comments', 'add', issue, 'A comment.')['returncode'])
                read = self.words(issue)
                self.assertEqual([('Second title', 'Two\r\n\n', 'First test.'), ('First title', 'First words.', 'First test.')],
                                 [tuple(item[name] for name in FIELDS) for item in read['versions']])
                self.assertIsNone(read['versions_note'])
                (request,) = read['requests']
                self.assertEqual({name: request['fields'][name]['after'] for name in FIELDS}, read['versions'][0]['sha256'])
                self.assertEqual({name: request['fields'][name]['before'] for name in FIELDS}, read['versions'][1]['sha256'])

    def test_a_change_with_no_history_is_refused_and_the_versions_stay(self):
        issue = self.make()
        self.assertEqual(2, self.host('bd', 'update', issue, '--title', 'Second title', '--no-history')['returncode'])
        self.assertEqual(['First title'], [item['title'] for item in self.words(issue)['versions']])

    def test_a_flag_that_ends_the_versions_is_refused_alone_and_the_next_change_is_kept(self):
        issue = self.make()
        for flag in ('--no-history', '--history', '--persistent', '--ephemeral', '--ephemeral=false'):
            self.assertEqual(2, self.host('bd', 'update', issue, flag)['returncode'], flag)
        self.assertEqual(0, self.host('bd', 'update', issue, '--title', 'Second title')['returncode'])
        read = self.words(issue)
        self.assertEqual((['Second title', 'First title'], None), ([item['title'] for item in read['versions']], read['versions_note']))

    def test_a_row_bd_stopped_keeping_versions_of_is_said(self):
        issue = self.make()
        self.assertEqual(0, self.bound.bd('update', issue, '--no-history').returncode)
        self.assertEqual(0, self.host('bd', 'update', issue, '--title', 'Second title')['returncode'])
        read = self.words(issue)
        self.assertNotIn('Second title', [item['title'] for item in read['versions']])
        self.assertIn('stopped keeping versions', read['versions_note'])

    def test_a_raw_comment_of_the_form_is_refused_and_help_writes_nothing(self):
        issue = self.make()
        self.assertNotEqual(0, self.host('bd', 'comments', 'add', issue, request_text())['returncode'])
        self.host('bd', 'update', issue, '--title', 'Second title', '--help')
        self.assertEqual([], self.words(issue)['requests'])


if __name__ == '__main__':
    unittest.main()
