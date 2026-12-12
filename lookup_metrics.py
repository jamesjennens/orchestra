#!/usr/bin/env python3
"""Weekly repeated-question measurement for look-it-up-first rollout (kittrial-5bb.650.2).

Tracks PM/steward-marked outcomes using controlled opaque topics only (no raw questions,
no office codes, client data, credentials, or personal matters), idempotent per request_id,
with separate out-of-kit coverage, comparable baseline-vs-rollout cohort reports, and
durable atomic project storage + CLI (`record` / `report`).
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('lookup_metrics.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets

from export_requirements import _unique
from http_auth import request_hash
from http_authority import file_lock
import owner_ledger
import record_json
import regular_file

METRICS_FILENAME = '.lookup-metrics.json'
METRICS_LOCK_FILENAME = '.lookup-metrics.lock'
SCHEMA_VERSION = 1
MAX_METRICS_BYTES = 4 * 1024 * 1024
MAX_CLI_INPUT_BYTES = 65536

OUTCOMES = (
    'first-question',
    'repeated-already-answerable',
    'needed-clarification',
    'unknown',
)
ROLES = ('coordinator', 'lane')
COVERAGE_STATES = ('complete', 'partial', 'unknown')
WEEK_RE = re.compile(r'[0-9]{4}-W(?:0[1-9]|[1-4][0-9]|5[0-3])\Z')
TOPIC_RE = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z')
COHORT_RE = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z')
REQUEST_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z')
RECORD_KINDS = ('decision', 'requirement', 'owner-statement')


class MetricsDamagedError(ValueError):
    """The durable lookup-metrics file is corrupt, oversized, symlinked, or unsupported."""


def _validate_week(week):
    if not isinstance(week, str) or not WEEK_RE.fullmatch(week):
        raise ValueError('Supply an ISO week in YYYY-Www format')
    return week


def _validate_topic(topic):
    if not isinstance(topic, str) or not TOPIC_RE.fullmatch(topic):
        raise ValueError('Supply a controlled opaque topic token without excluded content')
    spaced = re.sub(r'[._-]+', ' ', topic)
    if owner_ledger.PROHIBITED.search(topic) or owner_ledger.PROHIBITED.search(spaced):
        raise ValueError('Supply a controlled opaque topic token without excluded content')
    return topic


def _validate_cohort(cohort):
    if not isinstance(cohort, str) or not COHORT_RE.fullmatch(cohort):
        raise ValueError('Supply a valid cohort identifier')
    return cohort


def _validate_timestamp(value, clock):
    if value is None:
        dt = clock() if callable(clock) else datetime.now(timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError('Supply a valid ISO UTC timestamp')
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Timestamp must include timezone')
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _validate_answer_record(outcome, answer_record):
    if outcome == 'repeated-already-answerable':
        if not isinstance(answer_record, dict):
            raise ValueError('repeated-already-answerable requires a vetted current readable answer_record')
        if set(answer_record) != {'kind', 'id', 'generation', 'current', 'readable_by_role'}:
            raise ValueError('answer_record must contain kind, id, generation, current, readable_by_role')
        if answer_record['kind'] not in RECORD_KINDS:
            raise ValueError('answer_record kind must be a vetted lookup source')
        owner_ledger.identifier(answer_record['id'])
        if not isinstance(answer_record['generation'], str) or not answer_record['generation'] or len(answer_record['generation']) > 128:
            raise ValueError('answer_record requires a vetted generation token')
        if answer_record['current'] is not True or answer_record['readable_by_role'] is not True:
            raise ValueError('Mark repeated-already-answerable only when a vetted record was current and readable by that role')
        return dict(answer_record)
    if answer_record is not None:
        raise ValueError('answer_record is attached only for repeated-already-answerable outcomes')
    return None


class RepeatMetricsLedger:
    """In-memory / serializable weekly repeat ledger supporting mock clocks and coverage controls."""

    def __init__(self, *, clock=None):
        self.clock = clock
        self._by_request = {}
        self._records = []
        self._out_of_kit = {}
        self._week_context = {}

    def record_question(self, *, request_id, week, cohort, actor_role, topic, outcome,
                        prior_lookup, answer_record=None, recorded_at=None):
        if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
            raise ValueError('Supply a valid request_id')
        week = _validate_week(week)
        cohort = _validate_cohort(cohort)
        if actor_role not in ROLES:
            raise ValueError('actor_role must be coordinator or lane')
        topic = _validate_topic(topic)
        if outcome not in OUTCOMES:
            raise ValueError('Invalid question outcome')
        if type(prior_lookup) is not bool:
            raise ValueError('prior_lookup must be true or false')
        vetted = _validate_answer_record(outcome, answer_record)
        stamp = _validate_timestamp(recorded_at, self.clock)

        payload = {
            'week': week,
            'cohort': cohort,
            'actor_role': actor_role,
            'topic': topic,
            'outcome': outcome,
            'prior_lookup': prior_lookup,
            'answer_record': vetted,
        }
        digest = request_hash(payload)
        prev = self._by_request.get(request_id)
        if prev is not None:
            if prev['digest'] != digest:
                raise ValueError('request_id already used for a different question measurement')
            return dict(prev['entry'])
        entry = dict(payload, request_id=request_id, recorded_at=stamp)
        self._by_request[request_id] = {'digest': digest, 'entry': entry}
        self._records.append(entry)
        return dict(entry)

    def set_week_context(self, *, week, cohort, eligible_actors, complete_observation=True, incomplete_reason=None):
        week = _validate_week(week)
        cohort = _validate_cohort(cohort)
        if type(eligible_actors) is not int or eligible_actors < 0:
            raise ValueError('eligible_actors must be a non-negative integer')
        if type(complete_observation) is not bool:
            raise ValueError('complete_observation must be true or false')
        reason = None
        if incomplete_reason is not None:
            reason = owner_ledger.text(incomplete_reason, 160)
        self._week_context[(week, cohort)] = {
            'eligible_actors': eligible_actors,
            'complete_observation': complete_observation,
            'incomplete_reason': reason,
        }

    def record_out_of_kit(self, *, week, cohort, counts, coverage='partial', note=None):
        week = _validate_week(week)
        cohort = _validate_cohort(cohort)
        if coverage not in COVERAGE_STATES:
            raise ValueError('Invalid out-of-kit coverage state')
        if not isinstance(counts, dict) or set(counts) != set(OUTCOMES):
            raise ValueError('Out-of-kit counts must specify every outcome key')
        if any(type(v) is not int or v < 0 for v in counts.values()):
            raise ValueError('Out-of-kit counts must be non-negative integers')
        safe_note = owner_ledger.text(note, 160) if note is not None else None
        self._out_of_kit[(week, cohort)] = {
            'counts': dict(counts),
            'total_observed': sum(counts.values()),
            'coverage': coverage,
            'note': safe_note,
        }

    def weekly_report(self, week, *, cohort):
        week = _validate_week(week)
        cohort = _validate_cohort(cohort)
        rows = [r for r in self._records if r['week'] == week and r['cohort'] == cohort]
        outcomes = {name: 0 for name in OUTCOMES}
        prior_hits = 0
        for r in rows:
            outcomes[r['outcome']] += 1
            if r['prior_lookup']:
                prior_hits += 1
        total = len(rows)
        repeated = outcomes['repeated-already-answerable']
        repeats_per_100 = round((repeated * 100.0) / total, 2) if total else None
        prior_fraction = round(prior_hits / total, 4) if total else None
        ctx = self._week_context.get((week, cohort))
        out_of_kit = self._out_of_kit.get((week, cohort))
        incomplete = (ctx is None or not ctx['complete_observation']
                      or (out_of_kit is not None and out_of_kit['coverage'] != 'complete'))
        reasons = []
        if ctx is None:
            reasons.append('missing-week-context')
        elif not ctx['complete_observation']:
            reasons.append(ctx['incomplete_reason'] or 'incomplete-in-kit-observation')
        if out_of_kit is not None and out_of_kit['coverage'] != 'complete':
            reasons.append('out-of-kit-' + out_of_kit['coverage'])
        return {
            'week': week,
            'cohort': cohort,
            'total_observed': total,
            'repeated_already_answerable': repeated,
            'repeats_per_100': repeats_per_100,
            'eligible_actors': ctx['eligible_actors'] if ctx is not None else None,
            'prior_lookup_fraction': prior_fraction,
            'outcomes': outcomes,
            'out_of_kit': out_of_kit,
            'incomplete_observation': incomplete,
            'incomplete_reasons': reasons,
        }

    def compare_weeks(self, baseline_week, rollout_weeks, *, cohort):
        base = self.weekly_report(baseline_week, cohort=cohort)
        if not rollout_weeks:
            raise ValueError('Supply at least one rollout week')
        rollout = []
        incomplete = base['incomplete_observation']
        for week in rollout_weeks:
            rep = self.weekly_report(week, cohort=cohort)
            incomplete = incomplete or rep['incomplete_observation']
            delta_rep = rep['repeated_already_answerable'] - base['repeated_already_answerable']
            delta_rate = (round(rep['repeats_per_100'] - base['repeats_per_100'], 2)
                          if rep['repeats_per_100'] is not None and base['repeats_per_100'] is not None else None)
            rollout.append({
                'week': week,
                'report': rep,
                'delta_repeated': delta_rep,
                'delta_repeats_per_100': delta_rate,
            })
        return {
            'cohort': cohort,
            'baseline': base,
            'rollout': rollout,
            'incomplete_observation': incomplete,
        }

    def to_document(self):
        return {
            'schema_version': SCHEMA_VERSION,
            'records': [dict(entry) for entry in self._records],
            'week_context': [
                dict(entry, week=week, cohort=cohort)
                for (week, cohort), entry in sorted(self._week_context.items())
            ],
            'out_of_kit': [
                {
                    'week': week,
                    'cohort': cohort,
                    'counts': dict(entry['counts']),
                    'coverage': entry['coverage'],
                    'note': entry['note'],
                }
                for (week, cohort), entry in sorted(self._out_of_kit.items())
            ],
        }


def _metrics_paths(project_dir):
    root = Path(project_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError('Project directory does not exist')
    return root / METRICS_FILENAME, root / METRICS_LOCK_FILENAME


def _parse_json_object(raw_text, *, label):
    try:
        doc = record_json.loads(raw_text, object_pairs_hook=_unique)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError('%s is not valid bounded JSON: %s' % (label, exc)) from None
    if not isinstance(doc, dict):
        raise ValueError('%s must be a JSON object' % label)
    return doc


def load_ledger(project_dir, *, clock=None):
    """Read durable project lookup metrics with size/depth/schema checks. Never silently resets damage."""
    target, _ = _metrics_paths(project_dir)
    if not os.path.lexists(str(target)):
        return RepeatMetricsLedger(clock=clock)
    try:
        raw_text = regular_file.read_regular_text(target, limit=MAX_METRICS_BYTES)
    except (OSError, ValueError) as exc:
        raise MetricsDamagedError('Lookup metrics file is unreadable or invalid: %s' % exc) from None
    try:
        doc = _parse_json_object(raw_text, label='Lookup metrics file')
    except ValueError as exc:
        raise MetricsDamagedError(str(exc)) from None
    if set(doc) != {'schema_version', 'records', 'week_context', 'out_of_kit'}:
        raise MetricsDamagedError('Lookup metrics file has unexpected top-level fields')
    if type(doc['schema_version']) is not int or doc['schema_version'] != SCHEMA_VERSION:
        raise MetricsDamagedError('Unsupported lookup metrics schema_version')
    if not isinstance(doc['records'], list) or not isinstance(doc['week_context'], list) or not isinstance(doc['out_of_kit'], list):
        raise MetricsDamagedError('Lookup metrics sections must be JSON lists')
    ledger = RepeatMetricsLedger(clock=clock)
    try:
        for row in doc['records']:
            if not isinstance(row, dict):
                raise ValueError('Record entry must be an object')
            expected_keys = {'request_id', 'week', 'cohort', 'actor_role', 'topic', 'outcome',
                             'prior_lookup', 'answer_record', 'recorded_at'}
            if set(row) != expected_keys:
                raise ValueError('Record entry has unexpected fields')
            ledger.record_question(
                request_id=row['request_id'], week=row['week'], cohort=row['cohort'],
                actor_role=row['actor_role'], topic=row['topic'], outcome=row['outcome'],
                prior_lookup=row['prior_lookup'], answer_record=row['answer_record'],
                recorded_at=row['recorded_at'])
        for ctx in doc['week_context']:
            if not isinstance(ctx, dict) or set(ctx) != {'week', 'cohort', 'eligible_actors',
                                                         'complete_observation', 'incomplete_reason'}:
                raise ValueError('Week context entry has unexpected fields')
            ledger.set_week_context(
                week=ctx['week'], cohort=ctx['cohort'], eligible_actors=ctx['eligible_actors'],
                complete_observation=ctx['complete_observation'], incomplete_reason=ctx['incomplete_reason'])
        for ook in doc['out_of_kit']:
            if not isinstance(ook, dict) or set(ook) != {'week', 'cohort', 'counts', 'coverage', 'note'}:
                raise ValueError('Out-of-kit entry has unexpected fields')
            ledger.record_out_of_kit(
                week=ook['week'], cohort=ook['cohort'], counts=ook['counts'],
                coverage=ook['coverage'], note=ook['note'])
    except (ValueError, TypeError, KeyError) as exc:
        raise MetricsDamagedError('Lookup metrics file is damaged: %s' % exc) from None
    return ledger


def save_ledger(project_dir, ledger):
    """Write the lookup metrics file atomically (temp file, fsync, os.replace, mode 0600)."""
    target, _ = _metrics_paths(project_dir)
    if target.is_symlink():
        raise MetricsDamagedError('Lookup metrics path must not be a symlink')
    encoded = (json.dumps(ledger.to_document(), ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    if len(encoded) > MAX_METRICS_BYTES:
        raise ValueError('Lookup metrics file exceeds the %d-byte bound' % MAX_METRICS_BYTES)
    tmp = target.with_name('%s.%d.%s.tmp' % (target.name, os.getpid(), secrets.token_hex(4)))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(target))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


def _check_lock_path(lock_path):
    if lock_path.is_symlink():
        raise MetricsDamagedError('Lookup metrics lock path must not be a symlink')


def record_durable(project_dir, *, request_id, week, cohort, actor_role, topic, outcome,
                   prior_lookup, answer_record=None, recorded_at=None, clock=None):
    """Persist one question outcome under an exclusive lock; concurrent calls never lose entries."""
    _, lock_path = _metrics_paths(project_dir)
    _check_lock_path(lock_path)
    with file_lock(str(lock_path)):
        ledger = load_ledger(project_dir, clock=clock)
        entry = ledger.record_question(
            request_id=request_id, week=week, cohort=cohort, actor_role=actor_role,
            topic=topic, outcome=outcome, prior_lookup=prior_lookup,
            answer_record=answer_record, recorded_at=recorded_at)
        save_ledger(project_dir, ledger)
        return entry


def set_week_context_durable(project_dir, *, week, cohort, eligible_actors,
                             complete_observation=True, incomplete_reason=None, clock=None):
    _, lock_path = _metrics_paths(project_dir)
    _check_lock_path(lock_path)
    with file_lock(str(lock_path)):
        ledger = load_ledger(project_dir, clock=clock)
        ledger.set_week_context(
            week=week, cohort=cohort, eligible_actors=eligible_actors,
            complete_observation=complete_observation, incomplete_reason=incomplete_reason)
        save_ledger(project_dir, ledger)
        return ledger.weekly_report(week, cohort=cohort)


def record_out_of_kit_durable(project_dir, *, week, cohort, counts, coverage='partial', note=None, clock=None):
    _, lock_path = _metrics_paths(project_dir)
    _check_lock_path(lock_path)
    with file_lock(str(lock_path)):
        ledger = load_ledger(project_dir, clock=clock)
        ledger.record_out_of_kit(week=week, cohort=cohort, counts=counts, coverage=coverage, note=note)
        save_ledger(project_dir, ledger)
        return ledger.weekly_report(week, cohort=cohort)


def report_durable(project_dir, week, *, cohort, rollout_weeks=None, clock=None):
    """Read durable weekly report (or baseline-vs-rollout comparison) under a shared lock."""
    _, lock_path = _metrics_paths(project_dir)
    _check_lock_path(lock_path)
    with file_lock(str(lock_path), shared=True):
        ledger = load_ledger(project_dir, clock=clock)
        if rollout_weeks:
            return ledger.compare_weeks(week, list(rollout_weeks), cohort=cohort)
        return ledger.weekly_report(week, cohort=cohort)


def _read_cli_payload(file_path, use_stdin):
    if bool(file_path) == bool(use_stdin):
        raise ValueError('Supply exactly one of --file or --stdin')
    if use_stdin:
        raw = sys.stdin.read(MAX_CLI_INPUT_BYTES + 1)
        if len(raw.encode('utf-8')) > MAX_CLI_INPUT_BYTES:
            raise ValueError('Metrics input exceeds %d bytes' % MAX_CLI_INPUT_BYTES)
    else:
        raw = regular_file.read_regular_text(Path(file_path), limit=MAX_CLI_INPUT_BYTES)
    return _parse_json_object(raw, label='Metrics input')


def run_cli_record(project_dir, *, file_path=None, use_stdin=False):
    payload = _read_cli_payload(file_path, use_stdin)
    allowed = {'request_id', 'week', 'cohort', 'actor_role', 'topic', 'outcome',
               'prior_lookup', 'answer_record', 'recorded_at'}
    required = {'request_id', 'week', 'cohort', 'actor_role', 'topic', 'outcome', 'prior_lookup'}
    unknown = set(payload) - allowed
    missing = required - set(payload)
    if unknown or missing:
        raise ValueError('Metrics record requires %s (optional: answer_record, recorded_at)' % ', '.join(sorted(required)))
    return record_durable(
        project_dir,
        request_id=payload['request_id'], week=payload['week'], cohort=payload['cohort'],
        actor_role=payload['actor_role'], topic=payload['topic'], outcome=payload['outcome'],
        prior_lookup=payload['prior_lookup'], answer_record=payload.get('answer_record'),
        recorded_at=payload.get('recorded_at'))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='lookup-metrics', description='Durable weekly lookup repeat-question metrics')
    sub = parser.add_subparsers(dest='action', required=True)

    rec = sub.add_parser('record', help='Persist one PM/steward-marked question outcome')
    rec.add_argument('--project-dir', required=True)
    rec.add_argument('--file', default=None)
    rec.add_argument('--stdin', action='store_true')

    rep = sub.add_parser('report', help='Print weekly repeat-question counts (or baseline-vs-rollout comparison)')
    rep.add_argument('--project-dir', required=True)
    rep.add_argument('--week', required=True)
    rep.add_argument('--cohort', required=True)
    rep.add_argument('--rollout', action='append', default=None)

    args = parser.parse_args(argv)
    try:
        if args.action == 'record':
            out = run_cli_record(args.project_dir, file_path=args.file, use_stdin=args.stdin)
        else:
            out = report_durable(args.project_dir, args.week, cohort=args.cohort, rollout_weeks=args.rollout)
    except (ValueError, OSError) as exc:
        sys.stderr.write('%s\n' % exc)
        return 2
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
