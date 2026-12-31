"""Made-up checkpoint histories, whole and damaged, and what every read answers for them (kittrial-35rd).

``python3 tests/checkpoint_histories.py FILE COMMIT`` writes the answers of the kit it lies in. The file under
``tests/fixtures/`` was written that way by the kit of the commit it names, BEFORE the change it guards, and is never
written again by a kit that has the change. No tracker, no server, no clock.
"""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import briefing as b
import waits
import work
from activity import build_entries
from requirements import canonical_bytes, content_hash

PROJECT, TASK, OWNER, OTHER = 'trial', 'trial-task', 'lane-a', 'coordinator-a'
START = datetime(2026, 9, 1, tzinfo=timezone.utc)
NOW = datetime(2026, 9, 12, tzinfo=timezone.utc)
LANE_STATE = 'Kind: lane-state-v1\n'
#: The two kinds an open item needs to be read as a wait, and one that is none.
WAIT_KINDS, QUIET_KINDS = ('question', 'dependency'), ('correction',)


def stamp(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


class History:
    """One task whose checkpoints follow each other with the evidence the kit itself would have kept."""

    def __init__(self, seed=35, count=6, wait=True, lane=False, items=5, words=12):
        self.dice, self.wait, self.lane, self.words = random.Random(seed), wait, lane, words
        self.comments, self.digests, self.exact, self.older = [], {}, {}, {}
        self.items, self.number, self.previous = [], 0, None
        for index in range(count):
            moment = START + timedelta(minutes=30 * index)
            if index % 3 == 0:
                self.add('note-%d' % index, OTHER, moment - timedelta(minutes=5), 'Made-up note %d. ' % index + self.text())
            if index == count - 2 and seed % 2:
                self.add('answer-%d' % index, OTHER, moment - timedelta(minutes=2), 'VERIFIED: made-up answer.')
            self.checkpoint('cp-%d' % index, moment, items, newest=index == count - 1)
            if lane:
                self.lane_states('cp-%d' % index, index, moment)

    def text(self):
        return ' '.join(self.dice.choice(('made', 'up', 'text', 'with', 'no', 'meaning')) for _ in range(self.words))

    def row(self):
        return {'id': TASK, 'title': 'Made-up task', 'description': 'Made up.', 'acceptance_criteria': 'None.',
                'status': 'in_progress', 'priority': 1, 'issue_type': 'task', 'assignee': OWNER, 'created_by': OTHER,
                'created_at': stamp(START - timedelta(days=1)), 'updated_at': stamp(START), 'comments': self.comments}

    def add(self, name, author, moment, text):
        self.comments.append({'id': name, 'issue_id': TASK, 'author': author, 'created_at': stamp(moment), 'text': text})
        [entry] = build_entries([{'id': TASK, 'comments': self.comments[-1:]}])
        entry.pop('issue_title')
        self.digests[entry['entry_id']] = content_hash(entry)

    def item(self):
        self.number += 1
        return {'id': 'item-%d' % self.number, 'kind': self.dice.choice(WAIT_KINDS if self.wait else QUIET_KINDS),
                'text': self.text(), 'source': 'made up'}

    def checkpoint(self, name, moment, items, newest):
        resolved = []
        if self.previous is None:
            self.items = [self.item() for _ in range(items)]
        else:
            gone = self.items.pop(self.dice.randrange(len(self.items)))
            resolved = [{'id': gone['id'], 'reason': 'done', 'evidence': 'made up'}]
            self.items.append(self.item())
        cursor = (b.activity_cursor(b.snapshot([self.row()], PROJECT, TASK)) if newest else
                  b.token({'v': 1, 'kind': 'activity', 'project': PROJECT, 'task': TASK, 'sha256': '%064x' % self.dice.getrandbits(256)}))
        body = {'schema_version': 1, 'task': TASK, 'previous': self.previous, 'activity_cursor': cursor,
                'source_commit': '', 'branch': 'made-up', 'intent': self.text(), 'acceptance': self.text(),
                'summary': self.text(), 'next_action': 'Go on.', 'open_items': list(self.items), 'resolved': resolved,
                'direction_owner': OWNER}
        payload, _size = b.fit_provenance(body, self.digests, (self.exact, self.older) if self.previous else None)
        b.validate_checkpoint(payload, TASK, require_digests=False)
        for key, value in payload['provenance']['digests'].items():
            self.exact[key] = value
            self.older.pop(key, None)
        for key, value in payload['provenance']['older'].items():
            self.older[key] = value
            self.exact.pop(key, None)
        self.previous = name
        self.add(name, OWNER, moment, b.PREFIX + canonical_bytes(payload).decode())

    def lane_states(self, name, index, moment):
        """The record written with the checkpoint; now and then one by another author, or one that isn't readable."""
        state = {'schema_version': 1, 'task': TASK, 'checkpoint': name, 'state': 'working'}
        if self.wait:
            state.update(state='waiting-on-coordinator', waiting_on='coordinator', expect_by=stamp(moment + timedelta(hours=5)))
        text = LANE_STATE + canonical_bytes(state).decode()
        self.add('ls-%d' % index, OWNER, moment + timedelta(seconds=1), text)
        if index % 3 == 1:
            self.add('lx-%d' % index, OTHER, moment + timedelta(seconds=2), text)
        if index % 3 == 2:
            self.add('lb-%d' % index, OWNER, moment + timedelta(seconds=3), LANE_STATE + '{')


def marks(row):
    return [index for index, comment in enumerate(row['comments']) if str(comment['text']).startswith(b.PREFIX)]


def edit(change):
    """Damage the payload of the checkpoint at a position."""
    def do(row, at):
        comment = row['comments'][marks(row)[at]]
        payload = json.loads(comment['text'][len(b.PREFIX):])
        change(payload)
        comment['text'] = b.PREFIX + canonical_bytes(payload).decode()
    return do


def on(change):
    return lambda row, at: change(row['comments'], marks(row)[at])


def copy_of(name=None):
    return on(lambda all_, i: all_.append(dict(all_[i], id=name or all_[i]['id'])))


def at(position, damage):
    return lambda row, _at: damage(row, position)


def loose(row, _at):
    row['comments'].append({'id': 'loose', 'author': OTHER, 'created_at': '2026-09-01T03:10:00Z', 'text': b.PREFIX + '{'})


def digest_changed(payload):
    key = next(iter(payload['provenance']['digests']))
    payload['provenance']['digests'][key] = 'f' * 64


NOT_JSON = on(lambda all_, i: all_[i].update(text=b.PREFIX + '{'))
MISSING = on(lambda all_, i: all_.pop(i))
NO_PROVENANCE = edit(lambda p: p.pop('provenance'))
BY_ANOTHER = on(lambda all_, i: all_[i].update(author=OTHER))
#: The 33 histories of the design. True: the damage is put at each of POSITIONS; False: it has a place of its own.
CASES = [
    ('whole', False, lambda row, _at: None),
    ('native order reversed', False, lambda row, _at: row['comments'].reverse()),
    ('not JSON', True, NOT_JSON),
    ('nested 70 deep', True, on(lambda all_, i: all_[i].update(text=b.PREFIX + '[' * 70 + ']' * 70))),
    ('a field too long', True, edit(lambda p: p['open_items'][0].update(text='x' * 401))),
    ('an unknown field', True, edit(lambda p: p.update(extra=1))),
    ('cursor of another task', True, edit(lambda p: p.update(activity_cursor=b.token({'kind': 'activity', 'task': 'trial-x'})))),
    ('provenance broken', True, edit(lambda p: p['provenance'].update(chain='x'))),
    ('the newest: not JSON', False, at(-1, NOT_JSON)),
    ('one more, not JSON, that nobody links', False, loose),
    ('missing', True, MISSING),
    ('the first missing', False, at(0, MISSING)),
    ('the newest missing', False, at(-1, MISSING)),
    ('twice, same id', True, copy_of()),
    ('the newest twice, same id', False, at(-1, copy_of())),
    ('again under another id', True, copy_of('again')),
    ('the newest again under another id', False, at(-1, copy_of('again'))),
    ('one more first', True, edit(lambda p: p.update(previous=None))),
    ('links in a ring', False, at(0, edit(lambda p: p.update(previous='cp-5')))),
    ('drops a carried item unresolved', True, edit(lambda p: p['open_items'].pop(0))),
    ('lacks the item it had opened itself', True, edit(lambda p: p['open_items'].pop())),
    ('changes a carried item', True, edit(lambda p: p['open_items'][0].update(text='changed'))),
    ('summary edited, still valid', True, edit(lambda p: p.update(summary='edited later'))),
    ('a recorded digest changed, still valid', True, edit(digest_changed)),
    ('no provenance (older kit)', True, NO_PROVENANCE),
    ('the newest: no provenance (older kit)', False, at(-1, NO_PROVENANCE)),
    ('resolves a direction', True, edit(lambda p: p.update(directions=[
        {'id': TASK + '-cnote-0', 'state': 'acknowledged', 'digest': 'a' * 64}]))),
    ('by another author', True, BY_ANOTHER),
    ('the newest by another author', False, at(-1, BY_ANOTHER)),
    ('a later time', True, on(lambda all_, i: all_[i].update(created_at='2026-09-20T00:00:00Z'))),
    ('a time that is none', True, on(lambda all_, i: all_[i].update(created_at='yesterday'))),
    ('an ordinary note edited', False, lambda row, _at: row['comments'][0].update(text='edited later')),
    ('text is null', True, on(lambda all_, i: all_[i].update(text=None))),
]
POSITIONS = (('first', 0), ('middle', 2), ('newest but one', -2), ('newest', -1))


def older_cursor(row, _at):
    """The newest checkpoint's cursor in the form of the first kit with provenance: the digests hashed with the rest."""
    bare = dict(row, comments=row['comments'][:marks(row)[-1]])
    data = b.snapshot([bare], PROJECT, TASK)
    edit(lambda p: p.update(activity_cursor=b.token({'v': 1, 'kind': 'activity', 'project': PROJECT, 'task': TASK,
                                                     'sha256': content_hash(data)})))(row, -1)


#: Where an entry's digest could be taken from the wrong place: beside the 33.
EXTRA = [
    ('older cursor form', older_cursor),
    ('a comment id longer than an entry id', lambda row, _at: row['comments'].append(
        {'id': 'n' * 600, 'author': OTHER, 'created_at': '2026-09-02T00:00:00Z', 'text': 'Long id.'})),
    ('the holder asks in a comment', lambda row, _at: row['comments'].append(
        {'id': 'ask', 'author': OWNER, 'created_at': '2026-09-02T00:00:00Z', 'text': 'QUESTION (for the coordinator): made up?'})),
]


def variants():
    for wait in (False, True):
        for lane in (False, True):
            yield '%s, %s' % ('wait open' if wait else 'no wait', 'lane states' if lane else 'no lane states'), wait, lane


def damaged(row, damages):
    row = copy.deepcopy(row)
    for damage, position in damages:
        try:
            damage(row, position)
        except (KeyError, IndexError, StopIteration, ValueError, TypeError, AttributeError) as error:
            return None, type(error).__name__        # e.g. a second damage on a checkpoint that is gone
    return row, None


def histories():
    """(name, row or None) of every history: the 33 with their positions, the extra ones, the random chains."""
    for variant, wait, lane in variants():
        whole = History(wait=wait, lane=lane).row()
        for name, moves, damage in CASES:
            for where, position in (POSITIONS if moves else (('', None),)):
                yield ' | '.join(filter(None, (name, where, variant))), damaged(whole, [(damage, position)])[0]
        for name, damage in EXTRA:
            yield ' | '.join((name, variant)), damaged(whole, [(damage, None)])[0]
    for seed in range(1, 61):
        dice = random.Random(seed)
        row = History(seed, dice.randint(6, 12), wait=dice.random() < 0.7, lane=dice.random() < 0.5, items=dice.randint(2, 7)).row()
        chosen = [dice.choice(CASES[1:]) for _ in range(dice.randint(1, 3))]
        damages = [(damage, dice.randrange(-3, 4)) for _name, _moves, damage in chosen]
        yield 'random chain %d: %s' % (seed, ' + '.join(name for name, _moves, _damage in chosen)), damaged(row, damages)[0]


def walk_waits(row):
    resolver = waits._AuthorityResolver(PROJECT, [OTHER], None, None)
    return dict(zip(('open', 'episodes'), waits._task_episodes_and_waits(row, PROJECT, NOW, resolver)))


def chain(row):
    state = b.checkpoint_state(row)
    return {'newest': state['current'][1]['id'] if state['current'] else None, 'invalid': state['invalid'],
            'linked': [cid for cid, _payload in state['history']]}


def history_since(row, ids):
    data = b.snapshot([row], PROJECT, TASK, normalize_ids=ids)
    return b.history_page(data, PROJECT, TASK, limit=20, since_checkpoint=True)


#: Every read that classifies or hashes entries. Each takes the row alone.
READS = {
    'chain': chain,
    'work row': lambda row: b.checkpoint_queue_fields([row], row),
    'work row, coordinator': lambda row: b.coordinator_checkpoint_fields([row], row, OTHER, b.checkpoint_state(row)),
    'waits': walk_waits,
    'work': lambda row: work.queue([row], OWNER, ['--mine'], operators=[OTHER], now=NOW),
    'work, attention': lambda row: work.queue([row], OTHER, ['--attention'], operators=[OTHER], now=NOW),
    'brief': lambda row: b.brief([row], PROJECT, TASK, operators=[OTHER], actor=OWNER),
    'brief, project renamed': lambda row: b.brief([row], 'renamed', TASK, operators=[OTHER], actor=OWNER),
    'verify': lambda row: b.verify_checkpoint([row], PROJECT, TASK),
    'directions': lambda row: b.direction_page([row], PROJECT, TASK),
    'history since the checkpoint': lambda row: history_since(row, False),
    'history since the checkpoint, ids normalized': lambda row: history_since(row, True),
}


def fields(value, path=''):
    """{path: value}, dicts and lists opened to the last value; the order of a dict's keys is a field, too."""
    if not isinstance(value, (dict, list, tuple)) or not value:
        return {path: value}
    named = isinstance(value, dict)
    found = {path + '(keys)' if named else path + '(length)': list(value) if named else len(value)}
    for key, item in value.items() if named else enumerate(value):
        found.update(fields(item, '%s.%s' % (path, key)))
    return found


def answer(read, row):
    """{field: its JSON text} of one read; an error is an answer: its kind and its whole text."""
    try:
        value = READS[read](copy.deepcopy(row))
    except Exception as error:  # noqa: BLE001 - whatever a read raises is what its caller sees
        value = {'error': type(error).__name__, 'text': str(error)}
    found = {}
    for name, item in fields(value).items():
        text = json.dumps(item, ensure_ascii=False, default=str)
        found[name] = text if len(text) <= 200 else text[:60] + '... sha256 ' + hashlib.sha256(text.encode()).hexdigest()
    return found


def row_digest(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def write(target, commit):
    texts, frozen = {}, {}
    for name, row in histories():
        if row is None:
            frozen[name] = None
            continue
        frozen[name] = {'row': row_digest(row), 'answers': [
            [texts.setdefault(json.dumps(pair, ensure_ascii=False), len(texts)) for pair in answer(read, row).items()]
            for read in READS]}
    lines = ['{"commit": %s,' % json.dumps(commit), '"reads": %s,' % json.dumps(list(READS)), '"fields": [',
             ',\n'.join(texts), '],', '"histories": {',
             ',\n'.join('%s: %s' % (json.dumps(name), json.dumps(entry, separators=(',', ':'))) for name, entry in frozen.items()), '}}']
    Path(target).write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    write(sys.argv[1], sys.argv[2])
