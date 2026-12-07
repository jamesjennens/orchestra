"""Weekly repeated-question measurement for look-it-up-first rollout (kittrial-5bb.650.2).

Tracks PM/steward-marked outcomes using controlled opaque topics only (no raw questions,
no office codes, client data, credentials, or personal matters), idempotent per request_id,
with separate out-of-kit coverage and comparable baseline-vs-rollout cohort reports.
"""
from datetime import datetime, timezone
import re

from http_auth import request_hash
import owner_ledger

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
