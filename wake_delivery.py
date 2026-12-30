"""Durable claim and receipt state for an explicitly enrolled move recipient."""
import hashlib
import json
import re
import secrets
from collections import Counter

from waiting import DEFAULT_INTERVAL


LEASE_SECONDS = 45
ACTIVE_POLL_SECONDS = 15
IDLE_POLL_SECONDS = DEFAULT_INTERVAL
CARRIER_WINDOW = 2 * IDLE_POLL_SECONDS
FIRST_WRITE_WINDOW = 900
MAX_ATTEMPTS = 3
MAX_REQUESTS = 1000
MAX_ENROLLMENTS = 1000
MAX_IDLE_FEEDS = 1000
MAX_UNREPORTED = 100     # outcomes that a carrier owes the service; it claims nothing new beside that many
RECEIPT_RETENTION_SECONDS = 24 * 60 * 60
TERMINAL_STATES = frozenset({'accepted', 'appended', 'failed', 'inactive'})
ACTIVE_STATES = frozenset({'pending', 'claimed', 'sending'})
STORE_FIELDS = ('wake_requests', 'wake_heartbeats', 'wake_retired_requests', 'wake_owed_crossings',
                'wake_undelivered')
RESUME_SIGNAL = 'Orchestra has a move for you. Read your Kit attention and act under your own identity.'
DELIVERY_RESULTS = frozenset({'accepted', 'appended', 'inactive', 'busy', 'unavailable', 'unsupported', 'unknown'})
ENROLLMENTS_DAMAGED = 'Wake enrollment store is damaged'
ENROLLMENT_KINDS = ('desktop', 'parked', 'inbox')
INBOX_UIDS = range(1, 2147483647 + 1)     # never root


class EnrollmentsDamaged(ValueError):
    """The stored enrollments were seen damaged. The whole read that meets this is incomplete and reconciles nothing."""

    def __init__(self):
        super().__init__(ENROLLMENTS_DAMAGED)


def inbox_uid(uid):
    """Whether this is the Unix user ID of an inbox enrollment: a whole number, and no boolean."""
    return type(uid) is int and uid in INBOX_UIDS


def sound_enrollment(key, entry):
    """Whether a stored enrollment is one that the enrollment write makes, under the one key it gives it.

    So an agent has at most one sound entry in a project. A member that is not known here is no damage.
    """
    return (isinstance(entry, dict)
            and all(isinstance(entry.get(field), str) and entry[field]
                    for field in ('project', 'recipient', 'carrier', 'owner'))
            and entry.get('kind') in ENROLLMENT_KINDS
            and (entry['kind'] != 'inbox' or inbox_uid(entry.get('unix_uid')))
            and key == identity(entry['project'], entry['recipient'], 'enrollment', None, 'recipient'))


def enrollments_damaged(block):
    """Whether a stored ``wake_enrollments`` block, or any entry in it, is not one this kit wrote.

    The caller passes ``{}`` for an absent block. While this holds nothing may write the block or withdraw a
    request for want of an enrollment: the unreadable entry may be the one that is missing (kittrial-3czk).
    """
    return not isinstance(block, dict) or not all(sound_enrollment(*item) for item in block.items())


def sound_enrollments(block):
    """The entries of a stored block that can be read. ``enrollments_damaged`` tells whether that is all of them."""
    return {key: entry for key, entry in (block.items() if isinstance(block, dict) else ())
            if sound_enrollment(key, entry)}


def identity(project, recipient, source, task, reason):
    parts = (project, recipient, source, task, reason)
    return 'wake-' + hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode('ascii')).hexdigest()


def task_move(project, row, role, named, review, plan_wait=None, episodes=(), assignment=None):
    recipient = named.get('next_actor_id')
    if not recipient or row.get('status') == 'closed':
        return None
    source = named.get('move_source')
    reason = 'review-verdict' if source else 'delivery'
    if plan_wait:
        reason = 'plan-answer-needed'
    elif role == 'assignee' and not source:
        answered = next((item for item in reversed(episodes) if item['outcome'] == 'answered'
                         and item['waiting_on'] in ('coordinator', 'user')), None)
        if answered is not None:
            source = answered['episode_id']
            reason = 'plan-answered'
        else:
            source = assignment or 'assigned:' + str(row.get('created_at') or row['id'])
            reason = 'assignment'
    elif not source:
        source = (review.get('contribution') or {}).get('comment_id')
    if not source:
        return None
    return {'project': project, 'task': row['id'], 'recipient': recipient, 'source': source,
            'reason': reason, 'due_at': named.get('due_at'), 'role': role}


class Queue:
    """The caller serializes and persists the supplied state before returning receipts."""

    def __init__(self, state, now):
        self.rows = state.setdefault('wake_requests', {})
        self.heartbeats = state.setdefault('wake_heartbeats', {})
        self.retired = state.setdefault('wake_retired_requests', {})
        if any(not isinstance(block, dict) for block in (self.rows, self.heartbeats, self.retired)):
            raise ValueError('Wake receipt store is unavailable')
        self.now = now
        self.changed = False
        self.hidden = frozenset()

    def update(self, row, **changes):
        if any(row.get(key) != value for key, value in changes.items()):
            row.update(changes)
            self.changed = True

    def withdraw_unbound(self, bound):
        """Withdraw stale bindings and age out receipts across projects."""
        cutoff = self.now - RECEIPT_RETENTION_SECONDS
        for key, row in list(self.rows.items()):
            binding = (row['project'], row['recipient'])
            self.expire(row)
            phase = row['state']
            if phase == 'withdrawn':
                finished_at = row['withdrawn_at']
            elif phase in TERMINAL_STATES:
                finished_at = row.get('finished_at', row.get('accepted_at', row['created_at']))
            else:
                finished_at = None
            if finished_at is not None and finished_at <= cutoff:
                if phase in TERMINAL_STATES and binding in bound:
                    # Keep just enough to suppress this same still-current move.
                    self.retired[key] = {'project': binding[0], 'recipient': binding[1],
                                         'reason': row.get('reason'), 'task': row.get('task')}
                del self.rows[key]
                self.changed = True
            elif binding not in bound:
                # Give an unbound threshold request a bounded window to find a
                # carrier. An unattempted request can resume with the same ID.
                if (row.get('reason') == 'owed-threshold' and phase == 'pending'
                        and row['created_at'] > cutoff):
                    continue
                resumable = (row.get('reason') == 'owed-threshold' and phase == 'pending'
                             and row['attempts'] == 0)
                self.update(row, state='withdrawn', withdrawn_at=row.get('withdrawn_at', self.now),
                            **({'withdrawn_unbound': True} if resumable else {}))
        for key, marker in list(self.retired.items()):
            if (marker['project'], marker['recipient']) not in bound:
                del self.retired[key]
                self.changed = True
        live_heartbeats = {identity(project, recipient, 'heartbeat', None, 'carrier')
                           for project, recipient in bound}
        for key in self.heartbeats.keys() - live_heartbeats:
            del self.heartbeats[key]
            self.changed = True

    def forget_ordinary(self, project, recipients):
        """Delete the unattempted ordinary requests of recipients whose transport cannot carry them.

        Withdrawing them would keep the same still-current move from being offered for the whole retention
        time after the recipient changes transport. An attempted request is kept, so no wake is repeated.
        """
        for key, row in list(self.rows.items()):
            if (row['project'] == project and row['recipient'] in recipients
                    and row.get('reason') != 'owed-threshold'
                    and row['state'] in ('pending', 'claimed') and row['attempts'] == 0):
                del self.rows[key]
                self.changed = True

    def hide(self, moves):
        """Name the moves that are still current but that their recipient's transport cannot carry.

        The next ``observe`` offers none of them, and only the outcome of an attempt already begun is still taken
        for them. It keeps the receipts they already have as they are, so after
        the recipient changes transport an attempted wake waits for its own retry time and a delivered one is
        not repeated.
        """
        self.hidden = frozenset(
            identity(move['project'], move['recipient'], move['source'], move.get('task') or move.get('note'), reason)
            for move in moves for reason in (move['reason'], 'overdue'))

    def observe(self, project, recipients, moves, allowed=None, *, complete=True, preserve_owed_for=(), preserve_keys=()):
        """Reconcile a project snapshot and defer new requests for recipients at their limit.

        Only a complete snapshot can withdraw an unseen offer for a still-bound recipient.
        """
        from lane_state import due_moment
        allowed = recipients if allowed is None else allowed
        kept = self.hidden.union(preserve_keys)
        incoming = {}
        for move in moves:
            actor = move['recipient']
            if move['project'] != project or actor not in recipients or actor not in allowed:
                continue
            options = [move['reason']]
            if move.get('due_at') and due_moment(move['due_at']).timestamp() <= self.now:
                options.append('overdue')
            for reason in options:
                key = identity(project, actor, move['source'], move.get('task') or move.get('note'), reason)
                incoming[key] = dict(move, reason=reason)
        def uncertain(row):
            if row.get('reason') != 'owed-threshold':
                return False
            actor = row['recipient']
            if isinstance(preserve_owed_for, dict):
                return row.get('task') in preserve_owed_for.get(actor, ())
            return actor in preserve_owed_for

        for key, row in list(self.rows.items()):
            if row['project'] != project or row['recipient'] not in recipients:
                continue
            uncertain_owed = uncertain(row)
            if row['recipient'] not in allowed or (complete and key not in incoming and not uncertain_owed
                                                   and key not in kept):
                unbound = (row['recipient'] not in allowed and row.get('reason') == 'owed-threshold'
                           and row['state'] in ('pending', 'claimed') and row['attempts'] == 0)
                self.update(row, state='withdrawn', withdrawn_at=row.get('withdrawn_at', self.now),
                            **({'withdrawn_unbound': True} if unbound else {}))
            elif key in incoming:
                self.expire(row)
            if (row['state'] == 'withdrawn' and key not in incoming
                    and self.now - row['withdrawn_at'] >= RECEIPT_RETENTION_SECONDS):
                del self.rows[key]
                self.changed = True
        for key, marker in list(self.retired.items()):
            if (marker['project'] == project and marker['recipient'] in recipients
                    and complete and key not in incoming and not uncertain(marker) and key not in kept):
                del self.retired[key]
                self.changed = True
        self.active = frozenset(incoming)
        self.limited = False
        result = []
        active_counts = Counter(row['recipient'] for key, row in self.rows.items()
                                if row['project'] == project and row['state'] in ACTIVE_STATES
                                and key not in self.hidden)
        for key, move in incoming.items():
            if key in self.retired:
                continue
            row = self.rows.get(key)
            if row is None:
                recipient = move['recipient']
                if active_counts[recipient] >= MAX_REQUESTS:
                    self.limited = True
                    continue
                row = dict(move, id=key, state='pending', created_at=self.now, attempts=0, eligible_at=self.now)
                self.rows[key] = row
                active_counts[recipient] += 1
                self.changed = True
            elif row['state'] == 'withdrawn' and row.get('withdrawn_unbound') and row['attempts'] == 0:
                if active_counts[row['recipient']] >= MAX_REQUESTS:
                    self.limited = True
                    continue
                self.update(row, state='pending', eligible_at=self.now, withdrawn_unbound=False)
                row.pop('withdrawn_at', None)
                active_counts[row['recipient']] += 1
            elif row['state'] != 'withdrawn':
                changes = {'due_at': move.get('due_at')}
                self.update(row, **changes)
            if row['state'] == 'pending' and row['eligible_at'] <= self.now:
                offer = self.public(row)
                if 'age_seconds' in move:
                    offer['age_seconds'] = move['age_seconds']
                result.append(offer)
        return sorted(result, key=lambda item: (item['created_at'], item['id']))

    def expire(self, row):
        if row['state'] == 'claimed' and row['lease_until'] <= self.now:
            self.update(row, state='pending')
        if row['state'] == 'sending' and row['lease_until'] <= self.now:
            # The adapter may have acted before losing its reply. A repeat cannot be proven safe.
            self.update(row, state='failed', issue='delivery-outcome-unknown', finished_at=row['lease_until'])

    def claim(self, key, carrier):
        row = self.rows[key]
        self.expire(row)
        if row['state'] == 'claimed' and row['carrier'] == carrier:
            return row['lease']
        if row['state'] != 'pending' or row['eligible_at'] > self.now:
            return None
        lease = secrets.token_hex(16)
        self.update(row, state='claimed', carrier=carrier, lease=lease, lease_until=self.now + LEASE_SECONDS)
        return lease

    def begin(self, key, carrier, lease):
        row = self.rows[key]
        self.expire(row)
        if row['state'] != 'claimed' or row['carrier'] != carrier or row['lease'] != lease:
            return False
        self.update(row, state='sending', attempts=row['attempts'] + 1, lease_until=self.now + LEASE_SECONDS)
        return True

    def result(self, key, carrier, lease, result):
        if result not in DELIVERY_RESULTS:
            raise ValueError('Unknown wake delivery result')
        row = self.rows[key]
        if row.get('carrier') != carrier or row.get('lease') != lease:
            return False
        if row.get('reported_attempt') == row['attempts']:
            reported_lease = row.get('reported_lease')
            if reported_lease is None and row['state'] in TERMINAL_STATES:
                # Closed records from earlier kits have never advanced to a new lease.
                reported_lease = row['lease']
            return (row['state'] not in ('withdrawn', 'claimed') and reported_lease == lease
                    and row['result'] == result)
        self.expire(row)
        if row['state'] != 'sending':
            return False
        self.update(row, result=result, reported_attempt=row['attempts'], reported_lease=lease)
        if result == 'accepted':
            self.update(row, state='accepted', accepted_at=self.now)
        elif result == 'appended':
            self.update(row, state='appended', finished_at=self.now)
        elif result == 'inactive':
            self.update(row, state='inactive', issue='target-inactive', finished_at=self.now,
                        owner_action={'key': key, 'state': 'pending'})
        elif result in ('busy', 'unavailable') and row['attempts'] < MAX_ATTEMPTS:
            self.update(row, state='pending', eligible_at=self.now + 15 * 2 ** (row['attempts'] - 1))
        else:
            self.update(row, state='failed', issue='delivery-outcome-unknown' if result == 'unknown' else result,
                        finished_at=self.now)
        return True

    def heartbeat(self, project, recipient):
        key = identity(project, recipient, 'heartbeat', None, 'carrier')
        if key not in self.heartbeats or self.now - self.heartbeats[key] >= IDLE_POLL_SECONDS:
            self.heartbeats[key] = self.now
            self.changed = True

    def activity(self, project, recipient, task, note=None):
        """Record only an observed write on behalf of the exact recipient and move target."""
        for row in self.rows.values():
            if (row['project'], row['recipient'], row.get('task'), row.get('note')) != (
                project, recipient, task, note,
            ):
                continue
            if row['state'] in ('sending', 'accepted') and 'first_write_at' not in row:
                self.update(row, first_write_at=self.now)

    @staticmethod
    def public(row):
        keys = ('id', 'project', 'recipient', 'task', 'note', 'reason', 'due_at', 'age_seconds',
                'crossed_at', 'observed_at',
                'created_at', 'accepted_at', 'first_write_at', 'state', 'issue', 'owner_action')
        return {key: row[key] for key in keys if key in row}

    def attention(self, project, recipients):
        found = []
        for row in self.rows.values():
            if row['project'] != project or row['recipient'] not in recipients or row['state'] == 'withdrawn':
                continue
            view = self.public(row)
            state = row['state']
            heartbeat = self.heartbeats.get(identity(project, row['recipient'], 'heartbeat', None, 'carrier'))
            if state == 'sending' and row['lease_until'] <= self.now:
                view['issue'] = 'delivery-outcome-unknown'
            elif state == 'accepted' and not row.get('first_write_at') and self.now >= row['accepted_at'] + FIRST_WRITE_WINDOW:
                view['issue'] = 'first-write-missing'
            elif state in ('pending', 'claimed') and (heartbeat is None or self.now - heartbeat > CARRIER_WINDOW):
                if self.now - row['created_at'] > CARRIER_WINDOW:
                    view['issue'] = 'carrier-disconnected'
            if view.get('issue'):
                found.append(view)
        return sorted(found, key=lambda item: (item['created_at'], item['id']))

    def receipts(self, project, recipients, limit=20):
        observed = [self.public(row) for row in self.rows.values()
                    if row['project'] == project and row['recipient'] in recipients
                    and row['state'] != 'withdrawn' and 'accepted_at' in row]
        observed.sort(key=lambda item: (item['accepted_at'], item['id']), reverse=True)
        return observed[:limit]


class Desktop:
    """Local-only mapping to enrolled opaque session IDs. The transport belongs to the app."""

    def __init__(self, bindings, send, verify):
        if (len(set(bindings.values())) != len(bindings) or
                any(not re.fullmatch(r'local_[A-Za-z0-9_-]{1,120}', session) for session in bindings.values())):
            raise ValueError('Desktop bindings must use distinct exact local_ session IDs')
        self.bindings = dict(bindings)
        self.send = send
        self.verify = verify

    def deliver(self, recipient, key):
        session = self.bindings.get(recipient)
        if session is None or self.send is None or self.verify is None:
            return 'unsupported'
        state = self.verify(session)
        if state == 'inactive':
            return 'inactive'
        if state != 'active':
            return 'unavailable'
        return self.send(session, RESUME_SIGNAL, key)


class ParkedLane:
    """An idle agent cooperatively grants a lease and atomically consumes it when resuming."""

    def __init__(self, recipient, idle_claim, resume_if_idle):
        if not isinstance(recipient, str) or not recipient:
            raise ValueError('A parked runner requires its exact Kit actor')
        self.recipient = recipient
        self.idle_claim = idle_claim
        self.resume_if_idle = resume_if_idle

    def deliver(self, recipient, key):
        if recipient != self.recipient:
            return 'unsupported'
        lease = self.idle_claim()
        return 'accepted' if lease and self.resume_if_idle(lease, RESUME_SIGNAL) else 'busy'


class Carrier:
    """One bounded pass of the existing HTTP carrier credential's wake lane.

    ``feed_error`` is the ``wake_error`` of the last feed that was read, and ``outcome_error`` the error of an outcome
    that the service last refused with 503. Each is None when there is none. ``full`` says why nothing new is claimed.
    ``claim_changes`` holds what changed about that in the last pass, in order: the text of ``full`` when claiming
    stopped, None when a wake was claimed again. It is right also after a pass that an error ended.
    """

    def __init__(self, request, project, adapters):
        self.request = request
        self.project = project
        self.adapters = adapters
        self.cursor = None
        self.unreported = {}
        self.feed_error = self.outcome_error = None
        self.stopped = False        # whether the last change said was that nothing new is claimed
        self.claim_changes = []

    @property
    def full(self):
        """A text while as many outcomes are owed as may be, else None. A wake that is not claimed stays pending."""
        owed = len(self.unreported)
        return '%d outcomes are owed' % owed if owed >= MAX_UNREPORTED else None

    @staticmethod
    def refusal(error):
        """The text of a 503, never an empty one: an empty text would read as no refusal."""
        return str(error.message or '').strip() or 'the service gave no reason'

    def pass_once(self):
        self.claim_changes = []
        try:
            return self._pass()
        finally:
            # A pass can fill up only at its end: an outcome that is refused after a claim ends it.
            if self.full and not self.stopped:
                self.stopped = True
                self.claim_changes.append(self.full)

    def _pass(self):
        from http_client import HttpApiError
        from urllib.parse import quote
        path = '/v1/projects/%s/wake-requests' % quote(self.project, safe='')
        feed = self.request('GET', path + ('?since=' + quote(self.cursor, safe='') if self.cursor else ''))
        self.feed_error = feed.get('wake_error')
        refused = None
        for key, receipt in list(self.unreported.items()):
            try:
                self.request('POST', path + '/' + key + '/outcome', receipt)
            except HttpApiError as error:
                if error.status == 503:
                    # The service cannot take it now. It is kept, and the other wakes go on (kittrial-3czk, M2).
                    refused = refused or error
                    continue
                if error.status not in (404, 409):
                    raise
            del self.unreported[key]
        self.outcome_error = refused and self.refusal(refused)
        for offer in feed['items']:
            key = offer['id']
            if not re.fullmatch(r'wake-[a-f0-9]{64}', key):
                raise ValueError('Wake request id is invalid')
            if key in self.unreported:
                continue        # it was delivered, and only its outcome is owed
            if self.full:
                break           # each new wake could add one more; the service offers these again
            step = path + '/' + key
            try:
                lease = self.request('POST', step + '/claim', {})['lease']
                if self.stopped:
                    self.stopped = False
                    self.claim_changes.append(None)
                authorization = self.request('POST', step + '/begin', {'lease': lease})
                if authorization.get('deliver') is not True:
                    continue
            except HttpApiError as error:
                if error.status in (404, 409):
                    continue
                raise
            adapter = self.adapters.get(offer['kind'])
            if offer['kind'] == 'inbox' and (type(offer.get('unix_uid')) is not int
                                               or authorization.get('unix_uid') != offer['unix_uid']):
                outcome = 'busy'
            elif adapter and offer['kind'] == 'inbox':
                outcome = adapter.deliver_offer(offer)
            else:
                outcome = adapter.deliver(offer['recipient'], key) if adapter else 'unsupported'
            if outcome not in DELIVERY_RESULTS:
                raise ValueError('Adapter returned an unknown outcome')
            receipt = {'lease': lease, 'result': outcome}
            self.unreported[key] = receipt
            try:
                self.request('POST', step + '/outcome', receipt)
            except HttpApiError as error:
                if error.status == 503:
                    self.outcome_error = self.refusal(error)
                raise
            del self.unreported[key]
        self.cursor = feed['cursor']
        delay = feed.get('poll_after')
        return delay if type(delay) is int and 1 <= delay <= IDLE_POLL_SECONDS else 30
