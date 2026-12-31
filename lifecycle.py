"""Evidence-scoped lifecycle facts carried by native Beads state events."""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('lifecycle.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import hashlib
import json
import record_json
import re
import run_evidence
import subprocess
import sys
from pathlib import Path
from requirements import canonical_bytes, content_hash, load_json

DIMENSIONS = ('implemented','tested','reviewed','integrated','deployed','live-verified')
VALUES = ('unknown','pending','passed','failed','not-applicable')
SCOPE_KEYS = {'source_commit','integration_commit','release_id','environment'}
#: The fields in the order every operator-facing refusal names them.
SCOPE_ORDER = ('source_commit','integration_commit','release_id','environment')
PREFIX = 'Kind: lifecycle-v1\n'
# Operational effect state, deliberately outside the six lifecycle facts. A
# release can be deployed and switched on while a known defect stops it working;
# recording that here keeps `deployed=passed` from reading as fully done, and the
# defect value names the task that will fix it.
ENABLED = 'enabled'
ENABLED_VALUES = ('enabled','disabled','enabled-with-known-defect')
DEFECT_VALUE = 'enabled-with-known-defect'
# Liveness, deliberately outside the six facts AND separate from the evidence
# scope (kittrial-5bb.107 rev2 item 4). A `live` fact names the recorded release
# scope that is - or is no longer - the live release for the task's environment,
# so an explicit rollback can say what is live without rewriting where evidence
# for an older release was recorded. `live` says the named scope is live;
# `superseded` says it is not live any more.
LIVE = 'live'
LIVE_VALUES = ('live','superseded')
LIVE_SUPERSEDED = 'superseded'
# The last two (kittrial-2lqz) name the test run behind a `tested=passed` fact. A stored one is read with
# any value; `apply_native` refuses a sent one until the evidence check is in place.
OPTIONAL_FIELDS = ('note','trigger','defect_task',*run_evidence.FACT_FIELDS)
PAYLOAD_FIELDS = {'schema_version','operation_id','task','dimension','value','scope','evidence','provenance','actor'}
TEXT_MAX = 500
# One release-level write covers many tasks: one operation for the caller, one
# payload on the wire, one native event per recorded fact. Bounded in the number
# of targets and in every text field.
RELEASE = 'release-deploy'
# A read-only release pre-flight: the client asks the endpoint which integrations
# are reverted by a host-issued operator record (item 5), so the default release
# command no longer needs a caller-side journal or ORCHESTRA_OPERATORS. It writes
# nothing.
RELEASE_QUERY = 'release-query'
RELEASE_FIELDS = (PAYLOAD_FIELDS - {'task'}) | {'targets','live_verified'}
# Additive, optional release fields. `rollback` marks an explicit rollback,
# `supersede` lists tasks whose live release is being moved back past them, and
# `supersede_scopes` names the exact recorded scopes the same rollback moves past
# (a task that is a TARGET of the rollback keeps its newer deployment scope as the
# live one unless that scope is named here, which is what made a roll forward lose
# the task's second delivery); all three are absent from every payload written
# before this revision, so an older kit and an exact older payload still validate.
RELEASE_OPTIONAL_FIELDS = ('rollback','supersede','supersede_scopes')
RELEASE_TARGETS_MAX = 200
RELEASE_OPERATION_MAX = 110
# A release is sent as one request per group so the project lock is released
# between groups and no single request can approach the client's 150 s timeout.
# The default group is DERIVED from the native writes a group costs instead of a
# fixed target count (kittrial-5bb.139 review item 1): one group may cost
# RELEASE_GROUP_WRITE_BUDGET native `set-state` processes, which is the client
# timeout at DRY_RUN_SECONDS_PER_WRITE (15 s + 1.5 s * 90 = 150 s). A first
# deployment writes three processes per target, so its historical
# RELEASE_CHUNK_DEFAULT group (75 writes) is kept; a release to a further
# environment of already-labelled tasks costs five processes per target and a
# `--live-verified` one six or seven, so the group shrinks instead of the run
# telling the operator to lower a size the kit itself picked.
RELEASE_CHUNK_DEFAULT = 25
# The native `set-state` processes one request group may cost. 90 writes keep the
# group estimate at exactly the 150 s client timeout
# (DRY_RUN_FIXED_SECONDS + DRY_RUN_SECONDS_PER_WRITE * RELEASE_GROUP_WRITE_BUDGET),
# so a default group the kit picks for itself never trips the timeout warning.
RELEASE_GROUP_WRITE_BUDGET = 90
# A single request must stay inside the client's 150 s timeout.
RELEASE_CLIENT_TIMEOUT_SECONDS = 150.0
# `release --dry-run` prints `expected_seconds`, a conservative ESTIMATE for the
# resolved page and not a guaranteed bound (kittrial-5bb.119 item 4). It is
# computed per NATIVE WRITE, because one `bd set-state` process is what a release
# really pays for. A new target costs THREE writes (scope, deployed, live) and a
# `--live-verified` first deployment costs FOUR (the extra live-verified fact); a
# verify-only target costs ONE. `_apply_fact` pays ONE EXTRA process for a fact
# whose target value the task already carries, because it rewrites the label
# through an intermediate `pending` value first; release_planned_native_writes
# counts those, so a --live-verified release to a second environment of
# already-labelled tasks is 1.5 native writes per planned fact (six processes for
# four facts) and 1.75 once the task was verified before (seven), and the estimate
# is not exceeded in the reviewer's 25-target 179 s worst case (kittrial-5bb.139
# item 2). A clean re-measurement of the delivered kit on real bd 1.2.2 + Dolt (two
# runs) measured 0.43 to 0.57 s per `bd` process and up to 0.92 s per planned fact
# in the slowest case (DRY_RUN_MEASURED_SECONDS_PER_WRITE); the policy keeps 1.5 s
# per native write, which also covers the reviewer's measured 1.47 s per planned
# fact, and replaced the per-TARGET figure taken under a concurrent suite
# (kittrial-5bb.119 review items 3 and 4; kittrial-5bb.139 items 2 and 3).
DRY_RUN_SECONDS_PER_WRITE = 1.5
DRY_RUN_FIXED_SECONDS = 15.0
DRY_RUN_WRITES_PLAIN = 3
DRY_RUN_WRITES_VERIFIED = 4
DRY_RUN_WRITES_VERIFY_ONLY = 1
# The extra `set-state` process `_apply_fact` pays for a fact the task already
# carries (it rewrites the label through `pending` first). release_planned_native_
# writes adds it per dimension so the estimate counts processes, not facts
# (kittrial-5bb.139 item 2).
DRY_RUN_PENDING_REWRITE_EXTRA = 1
# The measured floors ReleaseCostEstimateTests hard-codes, so weakening the
# constants the estimate rests on - or zeroing the fixed part - fails the suite
# (kittrial-5bb.119 p3 item 3). DRY_RUN_MEASURED_SECONDS_PER_WRITE is this
# revision's clean re-measurement of the delivered kit on real bd 1.2.2 + Dolt
# (the slowest measured run, a first --live-verified deployment to a second
# environment); DRY_RUN_SECONDS_PER_WRITE is kept above it and above the
# reviewer's 1.47 s per planned fact.
DRY_RUN_MEASURED_SECONDS_PER_WRITE = 1.0
DRY_RUN_MEASURED_FIXED_SECONDS = 15.0
# The writing command asks the endpoint which integrations are reverted; the
# offline dry run cannot, so it says plainly that its local revert view may list a
# target the writing run skips (rev3 item 3.4).
DRY_RUN_REVERT_NOTE = ('the dry run is offline: it reads reverts from the local journal view, so '
                       'without --journal PROJECT it may list a target that the writing run skips, '
                       'because the writing run asks the endpoint for the host-issued revert set'
                       ' (kittrial-5bb.107 rev3 item 3.4)')
# The export-visible marker an operator revert leaves on the task (reserved_comments
# forbids raw contributors writing it; the host journal stays the review reader's
# trust anchor, review_workflow.REVERT_PREFIX is the same wire string).
REVERT_PREFIX = 'Kind: integration-revert-v1\n'
# The dimensions a release itself still has to earn. Other dimensions count as
# owed only when the current scope explicitly records pending or failed.
DEPLOYMENT_DIMENSIONS = ('deployed','live-verified')
COMMIT = re.compile(r'[0-9a-f]{40}')
LABEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,160}')
SCOPE_ROLL_NOTE = ('The release scope becomes each target\'s current scope, so the six-fact readers '
                   '(brief, work, lifecycle.py list) show integrated=unknown (and any earlier-scope fact '
                   'unknown) until it is recorded for the release scope; per-scope integration evidence '
                   'and the review reads are unaffected.')
# A between-group failure leaves the earlier groups written, so the same file with
# the same export fails again at the same group; the retry needs fresh state.
FRESH_EXPORT_NOTE = ('the groups before this one were written; take a FRESH export and reconcile before '
                     'retrying, because the same file with the same export fails again at the same group')

# ---------------------------------------------------------------------------
# Slices 6 and 7 (kittrial-5bb.197): who may write which lifecycle fact.
#
# The table recorded on kittrial-5bb.106 (the design note of 2026-10-04) and
# slices 6 and 7 of docs/COORDINATORS_PER_PROJECT_DESIGN.md: `implemented`,
# `tested` and the task's `lifecycle-scope` may be recorded by the task's
# assignee or by a listed operator; `reviewed`, `integrated`, `deployed`,
# `live-verified`, `enabled`, `live` and a release deploy only by a listed
# operator. The whole rule sits behind the per-installation setting
# `lifecycle_authors`, OFF until an installation turns it on. While it is off
# nothing is refused: the write succeeds exactly as before and the refusal that
# WOULD apply is reported as a warning, so `admin.py lifecycle-authors PROJECT`
# and the warning can be read before it is turned on. The caller (the endpoint,
# from deployment.private.json) supplies the setting; this module never reads
# the installation's file, as it never reads the operator list by itself.
# ---------------------------------------------------------------------------
#: Dimensions only a listed operator may record.
OPERATOR_ONLY_DIMENSIONS=('reviewed','integrated','deployed','live-verified',ENABLED,LIVE)
#: Dimensions the task's assignee may record as well.
ASSIGNEE_DIMENSIONS=('implemented','tested','lifecycle-scope')
#: Every recorded dimension the rule names, in report order.
AUTHORED_DIMENSIONS=ASSIGNEE_DIMENSIONS+OPERATOR_ONLY_DIMENSIONS
#: The most of an actor name a refusal repeats (the limit docs/REVIEWS.md states).
AUTHOR_NAME_MAX=80
#: The most tasks `lifecycle_authors_report` lists; the rest are counted.
AUTHORS_REPORT_TASK_LIMIT=200


def attribution_key(value):
    """The normalised attribution key ``review_workflow.author_key`` applies.

    A private copy, so this module does not import the review module (the endpoint
    and `work` import both); tests/test_lifecycle_authors.py pins the two together.
    Only case and a ``/``-namespace suffix are normalised, so ``Worker`` and
    ``worker/sub`` name the same attributing party while ``worker-2`` does not.
    """
    if not isinstance(value,str):return value
    return value.strip().casefold().partition('/')[0]


def named_actor(value):
    """An actor name as a refusal may repeat it, or ``an actor``.

    The same bound docs/REVIEWS.md states for the base refusal: a name the
    lifecycle action accepts (letters, digits and ``_.@/-``, at most
    ``AUTHOR_NAME_MAX``) is repeated, anything else is called an actor, so a
    hand-written name cannot put escape sequences or a long line in a refusal.
    """
    if isinstance(value,str) and 0<len(value)<=AUTHOR_NAME_MAX and LABEL.fullmatch(value):
        return '"%s"'%value
    return 'an actor'


def dimension_authority(dimension,actor,assignee,operators=None,owners=None):
    """``(allowed, reason)`` for one recorded fact under the ``lifecycle_authors`` rule.

    True when the naming rule lets ``actor`` record ``dimension`` for a task whose
    current assignee is ``assignee``; ``reason`` is the clause a refusal uses when it
    does not, and None when it does. "Listed operator" is the ONE rule of
    ``review_workflow.listed_operator_actor`` (kittrial-5bb.197 review request
    01a12894, item 3a): a name on the installation's operator allowlist, or an actor
    whose principal the project's session registry gives to a listed operator. The
    assignee is compared EXACTLY, not case-folded and not with a ``/``-suffix dropped
    (item 3c): ``Worker`` and ``worker/sub`` are not the assignee ``worker``.
    """
    from review_workflow import listed_operator_actor
    if (dimension in ASSIGNEE_DIMENSIONS and isinstance(assignee,str)
            and assignee and actor==assignee):
        return True,None
    if listed_operator_actor(actor,operators,owners):return True,None
    if dimension in ASSIGNEE_DIMENSIONS:
        return False,('only the task\'s assignee or a listed operator may record %s, and %s is neither%s'
                      %(dimension,named_actor(actor),
                        ' (the task is assigned to %s)'%named_actor(assignee)
                        if isinstance(assignee,str) and assignee else ' (the task has no assignee)'))
    return False,('only a listed operator may record %s, and %s is not on the operator allowlist'
                  %(dimension,named_actor(actor)))


def lifecycle_authors_rule(dimension,actor,assignee,operators=None,owners=None,enforce=False,subject=None):
    """The one place slices 6 and 7 judge who may write which fact.

    Raises ValueError when ``enforce`` is true and the rule does not allow the actor;
    otherwise it returns False and lets the write through unchanged, so an
    installation with the setting OFF behaves exactly as an installation that never
    had the rule. The preview of what the rule WOULD refuse is the read-only
    ``admin.py lifecycle-authors PROJECT`` report, never a warning on every write:
    all-off must be byte-identical to main (kittrial-5bb.197 review request 01a12894,
    item 4b). Returns True when the actor is allowed.
    """
    if not enforce:
        # OFF is main: do not even judge, so no registry is read and nothing is added
        # to stderr (kittrial-5bb.197 review request 01a12894, items 4b and 4c).
        return False
    allowed,reason=dimension_authority(dimension,actor,assignee,operators,owners)
    if allowed:return True
    where=' on %s'%subject if subject else ''
    from review_workflow import CoordinatorRuleRefusal
    raise CoordinatorRuleRefusal('Refusing to record %s%s: the installation setting lifecycle_authors is on, and %s. '
                     'The read-only preview is `admin.py lifecycle-authors PROJECT`; an operator turns the '
                     'rule off with `admin.py coordinator-rules off --rule lifecycle_authors --actor OPERATOR`.'
                     %(dimension,where,reason))


def _reported_fact(dimension,value,actor,assignee,operators,owners=None):
    """One row of ``lifecycle_authors_report``: who recorded a fact and its verdict."""
    from review_workflow import listed_operator_actor
    allowed,reason=dimension_authority(dimension,actor,assignee,operators,owners)
    listed=listed_operator_actor(actor,operators,owners)
    return {'dimension':dimension,'value':value,'actor':actor,
            'allowed':allowed,'would_be_refused':not allowed,
            'authority':'operator' if listed else ('assignee' if allowed else 'refused'),
            'reason':reason}


def lifecycle_authors_report(rows,operators=None,owners=None,limit=AUTHORS_REPORT_TASK_LIMIT):
    """Read-only: who recorded each trusted lifecycle fact, and who would be refused.

    The report the decision on kittrial-5bb.106 names (``admin.py lifecycle-authors
    PROJECT``): for every task in the export, the actor on the newest TRUSTED
    recording of each dimension the rule names, whether that actor would be allowed
    under ``lifecycle_authors``, and the totals. The same reading every other reader
    uses decides trust (``trusted_payloads``), so an unattributed, unscoped,
    ambiguous or tampered event is not reported as a fact. It writes nothing and
    reads no setting: the caller says which rule it previews. ``owners`` is the
    project's actor -> principal map, so the report judges "listed" by the same one
    rule the writer applies. At most ``limit`` tasks are listed, and the counts cover
    every task either way.
    """
    authority=set(operators or ())
    events=events_by_dimension(rows)
    trusted=trusted_payloads(rows,events)
    listed=[];facts_total=0;refused_total=0;tasks_with_facts=0;tasks_refused=0
    for row in rows:
        if not isinstance(row,dict) or row.get('issue_type')=='event' or row.get('malformed') or not row.get('id'):
            continue
        task=row['id'];labels=row.get('labels') or [];assignee=row.get('assignee')
        facts=[]
        scope_event=latest_event(events,task,'lifecycle-scope')
        if (scope_event is not None and scope_event['payload'] is not None
                and label_agrees(labels,scope_event,'lifecycle-scope')):
            payload=scope_event['payload']
            facts.append(_reported_fact('lifecycle-scope',payload['value'],payload['actor'],assignee,operators,owners))
        for dim in (*DIMENSIONS,ENABLED,LIVE):
            state=trusted[task][dim];payload=state['payload']
            if payload is None or state['value']=='unknown':continue
            facts.append(_reported_fact(dim,state['value'],payload['actor'],assignee,operators,owners))
        if not facts:continue
        tasks_with_facts+=1
        refused=sum(1 for fact in facts if fact['would_be_refused'])
        facts_total+=len(facts);refused_total+=refused
        if refused:tasks_refused+=1
        if len(listed)<limit:
            listed.append({'id':task,'title':row.get('title',''),'assignee':assignee,'facts':facts})
    return {'schema_version':1,'read_only':True,'rule':'lifecycle_authors',
            'dimensions':{'assignee_or_operator':list(ASSIGNEE_DIMENSIONS),
                          'operator_only':list(OPERATOR_ONLY_DIMENSIONS)},
            'operators':sorted(authority),
            'tasks':listed,
            'counts':{'facts':facts_total,'would_be_refused':refused_total,
                      'tasks_with_facts':tasks_with_facts,'tasks_with_would_be_refused':tasks_refused,
                      'tasks_listed':len(listed)},
            'task_limit':limit,'truncated':tasks_with_facts>len(listed)}


def validate_scope(scope):
    if not isinstance(scope,dict) or set(scope)!=SCOPE_KEYS or any(not isinstance(v,str) for v in scope.values()):
        raise ValueError('scope requires source_commit, integration_commit, release_id and environment strings')
    if not any(v.strip() for v in scope.values()):raise ValueError('scope must identify some work')


def one_line(value,name,maxlen=TEXT_MAX):
    if not isinstance(value,str) or not value.strip():raise ValueError(name+' must be a nonempty string')
    if len(value)>maxlen or any(ord(c)<32 for c in value):
        raise ValueError(name+' must be up to %d characters on one line'%maxlen)
    return value


def validate_payload(p):
    if not isinstance(p,dict) or set(p)-set(OPTIONAL_FIELDS)!=PAYLOAD_FIELDS or type(p.get('schema_version')) is not int or p['schema_version']!=1:raise ValueError('invalid lifecycle payload')
    for key in ('operation_id','task','actor'):
        if not isinstance(p[key],str) or not LABEL.fullmatch(p[key]):raise ValueError('invalid '+key)
    validate_scope(p['scope'])
    if not isinstance(p['evidence'],list) or any(not isinstance(x,str) or not x.strip() for x in p['evidence']):raise ValueError('evidence must be a list of pointers')
    if p['provenance'] not in ('performed','reported','imported'):raise ValueError('invalid provenance')
    if 'note' in p:one_line(p['note'],'note')
    if 'trigger' in p:
        if p['value']!='pending':raise ValueError('a trigger belongs to a pending fact')
        one_line(p['trigger'],'trigger')
    if 'defect_task' in p:
        if p['dimension']!=ENABLED or p['value']!=DEFECT_VALUE:raise ValueError('defect_task belongs to an enabled-with-known-defect fact')
        if not isinstance(p['defect_task'],str) or not LABEL.fullmatch(p['defect_task']):raise ValueError('invalid defect_task')
    for key in run_evidence.FACT_FIELDS:
        if key in p and (p['dimension'],p['value'])!=('tested','passed'):raise ValueError(key+' belongs to a tested=passed fact')
    if p['dimension']==ENABLED:
        if p['value'] not in ENABLED_VALUES:raise ValueError('invalid lifecycle dimension/value')
        if not p['evidence']:raise ValueError('asserted facts need evidence')
        if p['value']==DEFECT_VALUE and 'defect_task' not in p:raise ValueError('enabled-with-known-defect needs the fixing task')
    elif p['dimension']=='lifecycle-scope':
        if p['value']!=content_hash(p['scope']):raise ValueError('scope token mismatch')
    elif p['dimension']==LIVE:
        # A liveness fact names a recorded release scope; it carries no commit of
        # its own, so it needs the release identity (release_id + environment) and
        # evidence like any other asserted fact.
        if p['value'] not in LIVE_VALUES:raise ValueError('invalid lifecycle dimension/value')
        if not p['evidence']:raise ValueError('asserted facts need evidence')
        if not p['scope']['release_id'].strip() or not p['scope']['environment'].strip():
            raise ValueError('a live fact needs a release_id and environment')
    elif p['dimension'] in DIMENSIONS and p['value'] in VALUES:
        if p['value'] in ('passed','failed','not-applicable') and not p['evidence']:raise ValueError('asserted facts need evidence')
        if p['value']=='passed':
            keys=('release_id','environment') if p['dimension'] in ('deployed','live-verified') else (('integration_commit',) if p['dimension']=='integrated' else ('source_commit',))
            if any(not p['scope'][key].strip() for key in keys):raise ValueError('passed fact needs relevant commit/release identity')
    else:raise ValueError('invalid lifecycle dimension/value')


def native_event(row):
    if not isinstance(row, dict) or row.get('issue_type')!='event' or row.get('malformed') or not row.get('id'):return None
    match=re.fullmatch(r'(?:Set |Changed )([A-Za-z0-9-]+)(?: from [^\n]+)? to ([^\n]+)(?:\n\nReason: ([\s\S]*))?',row.get('description',''))
    parents=[d.get('depends_on_id') for d in row.get('dependencies',[]) if d.get('type')=='parent-child']
    if len(parents)!=1:return None
    if match:dimension,value,reason=match.groups()
    else:
        title=re.fullmatch(r'State change: ([A-Za-z0-9-]+) → (.*)',row.get('title',''))
        if not title:return None
        dimension,value=title.groups();reason=None
    payload=None
    if reason and reason.startswith(PREFIX):
        try:
            payload=record_json.loads(reason[len(PREFIX):]);validate_payload(payload)
            if canonical_bytes(payload).decode()!=reason[len(PREFIX):] or payload['task']!=parents[0] or payload['dimension']!=dimension or payload['value']!=value or payload['actor']!=row.get('created_by'):payload=None
        except (ValueError,TypeError):payload=None
    suffix=row['id'].removeprefix(parents[0]+'.')
    # Native set-state allocates monotonically increasing hierarchical child IDs.
    # Unknown ordering is conservative: the view refuses ambiguous latest events.
    order=int(suffix) if suffix.isdigit() else None
    return {'task':parents[0],'dimension':dimension,'value':value,'payload':payload,'id':row['id'],'order':order,'created_at':row.get('created_at','')}


def latest_event(events,task,dim):
    """Newest trusted event for one task/dimension, or None when ambiguous.

    Native set-state allocates monotonically increasing hierarchical child IDs, so
    a numeric suffix orders events. A missing or duplicated order is ambiguous and
    is never trusted, matching the conservative view the whole kit documents.
    """
    found=events.get((task,dim),[])
    if not found or any(e['order'] is None for e in found):return None
    orders=[e['order'] for e in found]
    if len(set(orders))!=len(orders):return None
    return max(found,key=lambda e:e['order'])


def label_agrees(labels,event,dim):
    """The native ``dim:`` label must name exactly the event value."""
    return event is not None and [v for v in labels if v.startswith(dim+':')]==[dim+':'+event['value']]


def scoped_event(events,task,dim,scope):
    """Newest event of one task/dimension recorded under ``scope``, or None.

    Ordering is validated across ALL of the dimension's events exactly as
    ``latest_event`` does: a missing or duplicated order is ambiguous and returns
    None, so an ambiguous history is never guessed. Among the events whose payload
    scope IS ``scope`` the newest wins. This is what lets a fact recorded later
    under an OLDER scope leave the current scope's fact readable (rev3 item 2).
    """
    found=events.get((task,dim),[])
    if not found or any(e['order'] is None for e in found):return None
    orders=[e['order'] for e in found]
    if len(set(orders))!=len(orders):return None
    matching=[e for e in found if e['payload'] is not None and e['payload']['scope']==scope]
    if not matching:return None
    return max(matching,key=lambda e:e['order'])


def classified_events(rows):
    """Every historical lifecycle event, with optional trusted host correction context.

    Keep a voided event in its ordering position. Dropping it could revive an older
    passed event. A changed/deleted target gets the same bound position from the
    host record; native JSON fields cannot supply this host context.
    """
    from lifecycle_voids import Snapshot
    correction = rows.lifecycle_corrections if isinstance(rows, Snapshot) else {}
    reasons = correction.get('reasons', {})
    found = []
    positions = set()
    native_positions = set()
    for row in rows:
        event = native_event(row)
        if event and event['dimension'] in (*DIMENSIONS, 'lifecycle-scope', ENABLED, LIVE):
            reason = (correction.get('global_reason')
                      or correction.get('task_reasons',{}).get(event['task'])
                      or reasons.get(event['id']))
            if reason:
                event['void_reason'] = reason
            found.append(event)
            positions.add((event['task'], event['dimension'], event['id']))
            native_positions.add(event['id'])
    for entry in correction.get('entries', {}).values():
        binding = entry['payload']['binding']
        key = (binding['task'], binding['dimension'], binding['event_id'])
        reason = correction.get('global_reason') or reasons.get(binding['event_id'])
        if reason and key not in positions and binding['event_id'] not in native_positions:
            suffix = binding['event_id'].removeprefix(binding['task'] + '.')
            found.append(dict(task=binding['task'], dimension=binding['dimension'],
                              value=binding['value'], payload=binding['payload'],
                              id=binding['event_id'], order=int(suffix) if suffix.isdigit() else None,
                              created_at=binding['created_at'], void_reason=reason))
            positions.add(key)
    return found


def events_by_dimension(rows):
    """All classified current/historical state events, grouped by task/dimension."""
    # An unreadable event has no trustworthy parent or dimension. An older
    # readable fact cannot establish current truth for any task in this snapshot.
    if unreadable_events(rows):return {}
    events={}
    for event in classified_events(rows):
        events.setdefault((event['task'],event['dimension']),[]).append(event)
    return events


def trusted_payloads(rows,events=None):
    """The one trust decision for scoped facts, shared by every reader.

    Returns ``{task: {dimension: {'scope','value','event_id','payload'}}}``. A
    value is trusted only when the task's newest ``lifecycle-scope`` event agrees
    with its native label, event ordering is unambiguous, and the payload's scope
    is that trusted scope. ``project_facts``, ``enabled_states`` and
    ``evidence_owed`` all read this, so they cannot disagree about the same events.

    The value reported for a dimension is the newest event recorded for the task's
    CURRENT scope (rev3 item 2), not simply the newest event of that dimension. The
    native ``dim:`` label tracks the newest event of the dimension, so the tamper
    check compares the label with THAT event; a later fact recorded under an older,
    already-recorded scope therefore never hides the current scope's fact.
    """
    if events is None:events=events_by_dimension(rows)
    from lifecycle_voids import Snapshot
    global_reason = rows.lifecycle_corrections.get('global_reason') if isinstance(rows, Snapshot) else None
    trusted={}
    for row in rows:
        if not isinstance(row, dict) or row.get('issue_type')=='event' or row.get('malformed') or not row.get('id'):continue
        task=row['id'];labels=row.get('labels') or []
        scope_event=latest_event(events,task,'lifecycle-scope')
        scope=scope_event['payload']['scope'] if label_agrees(labels,scope_event,'lifecycle-scope') and scope_event['payload'] else None
        scope_reason = ((scope_event.get('void_reason') if scope_event else None)
                        or (rows.lifecycle_corrections.get('task_reasons',{}).get(task)
                            if isinstance(rows,Snapshot) else None))
        if scope_reason:
            scope = None
        dimensions={}
        for dim in (*DIMENSIONS,ENABLED,LIVE):
            newest=latest_event(events,task,dim)
            labelled=(newest is not None and newest['payload'] is not None
                      and label_agrees(labels,newest,dim))
            e=scoped_event(events,task,dim,scope) if scope is not None else None
            valid=labelled and e is not None
            reason = (global_reason or scope_reason or (e.get('void_reason') if e else None)
                      or (newest.get('void_reason') if newest and (not labelled or e is None) else None))
            if reason:
                valid = False
            # The event id names the event the value came from when the value is
            # trusted; when it is not, it still names the newest event of the
            # dimension, so a caller can see WHICH event made it unknown.
            dimensions[dim]={'scope':scope,'value':e['value'] if valid else 'unknown',
                             'event_id':e['id'] if valid else (newest['id'] if newest is not None else None),
                             'payload':e['payload'] if valid else None}
            if reason:
                dimensions[dim]['reason'] = reason
        trusted[task]=dimensions
    return trusted


def project_facts(rows,events=None):
    if events is None:events=events_by_dimension(rows)
    trusted=trusted_payloads(rows,events)
    history={entry['id']:entry['scopes'] for entry in scoped_evidence(rows,('deployed',LIVE),events=events)}
    result=[]
    for row in rows:
        if not isinstance(row, dict) or row.get('issue_type')=='event' or row.get('malformed') or not row.get('id'):continue
        dimensions=trusted[row['id']]
        live=dimensions[LIVE]['value']
        current_scope=dimensions[DIMENSIONS[0]]['scope']
        if current_scope is not None and dimensions['deployed']['value']=='passed':
            winner,value=environment_liveness(history.get(row['id'],[]),current_scope.get('environment',''))
            if winner is not None and (value==LIVE_SUPERSEDED or winner['scope']!=current_scope):
                live=LIVE_SUPERSEDED
        facts={}
        for dim in DIMENSIONS:
            state=dimensions[dim];payload=state['payload']
            value=state['value'];evidence=payload['evidence'] if payload else []
            # Liveness override (kittrial-5bb.107 rev2 item 2): a release the task
            # was rolled back out of is not live, so `deployed` reads unknown rather
            # than passed-at-an-old-release. Evidence is untouched in the history and
            # stays visible per scope through `scoped_evidence`/`evidence-owed`.
            if dim=='deployed' and live==LIVE_SUPERSEDED:
                value='unknown';evidence=[]
            facts[dim]={'value':value,'event_id':state['event_id'],
                        'evidence':evidence,'provenance':payload['provenance'] if payload else None}
            if state.get('reason'):
                facts[dim]['reason'] = state['reason']
        result.append({'id':row['id'],'title':row.get('title',''),'status':row.get('status'),
                       'scope':dimensions[DIMENSIONS[0]]['scope'],'facts':facts,'live':live,
                       'has_lifecycle':any((row['id'],dim) in events for dim in (*DIMENSIONS,'lifecycle-scope'))})
    return result


def enabled_states(rows):
    """Newest trusted ``enabled`` state per task: enabled, disabled or a known defect.

    The same trust rule as the six facts applies, so an unattributed, unscoped,
    ambiguous or tampered event reads ``unknown`` instead of being guessed. The
    ``enabled`` dimension is deliberately outside ``DIMENSIONS``: it says whether
    a deployed flag actually works, which is not one of the six completion facts.
    """
    trusted=trusted_payloads(rows)
    result=[]
    for row in rows:
        if not isinstance(row, dict) or row.get('issue_type')=='event' or row.get('malformed') or not row.get('id'):continue
        state=trusted[row['id']][ENABLED];payload=state['payload']
        result.append({'id':row['id'],'value':state['value'],'event_id':state['event_id'],
                       'evidence':payload['evidence'] if payload else [],
                       'defect_task':payload.get('defect_task') if payload else None,
                       'actor':payload['actor'] if payload else None,'scope':state['scope']})
        if state.get('reason'):
            result[-1]['reason'] = state['reason']
    return result


def untrusted_reason(dim,labels,found,scope_trusted,orders):
    """Why a task's dimension history cannot be trusted, or None when it can.

    Mirrors exactly the rule ``trusted_payloads``/``integration_evidence`` apply,
    so a task that is silently dropped from a release selection can be reported
    with the concrete cause (raw native set-state, two native labels, ambiguous
    ordering, or an untrusted scope) instead of vanishing.
    """
    if not found:return None
    if not scope_trusted:
        return 'the task has no trusted lifecycle scope, so its %s events are not trusted'%dim
    if any(o is None for o in orders):
        return 'the %s event order is ambiguous (a native event id has no numeric suffix)'%dim
    if len(set(orders))!=len(orders):
        return 'the %s event order is ambiguous (duplicate native event id suffixes)'%dim
    if len([v for v in labels if v.startswith(dim+':')])>1:
        return 'the task has more than one native %s: label'%dim
    newest=max(found,key=lambda e:e['order'])
    if newest.get('void_reason') and newest['payload'] is None:
        return newest['void_reason']
    if newest['payload'] is None:
        return 'the newest %s event has no structured lifecycle payload (raw native set-state)'%dim
    if not label_agrees(labels,newest,dim):
        return 'the native %s: label disagrees with the newest %s event'%(dim,dim)
    return None


def scoped_evidence(rows,dimensions=('integrated',),events=None):
    """Per-scope trusted values for the named dimensions, newest scope first.

    ``project_facts`` reports only the newest scope and treats older evidence as
    unknown once a later scope is recorded. This reader keeps the whole per-scope
    history, so a release can see what an earlier release and environment still
    owe and can tell what a task has already been deployed for. Trust is decided
    once with the same rule ``project_facts`` applies: the newest
    ``lifecycle-scope`` event must agree with the native ``lifecycle-scope:``
    label, the newest event of each dimension must agree with its native label,
    payloads must carry the trusted scope and ordering must be unambiguous.
    Otherwise no scoped value is trusted and the cause is reported under
    ``untrusted``; a task is never guessed.

    Cost is linear in rows plus one pass per dimension: each row is parsed once,
    each scoped payload is hashed once, and the NEWEST recording of each scope
    token is kept, so a recurring token cannot resurrect an older position.
    """
    dims=tuple(dimensions)
    if events is None:events=events_by_dimension(rows)
    result=[]
    for row in rows:
        if not isinstance(row, dict) or row.get('issue_type')=='event' or row.get('malformed') or not row.get('id'):continue
        task=row['id'];labels=row.get('labels') or []
        scope_event=latest_event(events,task,'lifecycle-scope')
        scope_trusted=(scope_event is not None and scope_event['payload'] is not None
                       and label_agrees(labels,scope_event,'lifecycle-scope'))
        trusted={};untrusted={}
        for dim in dims:
            found=events.get((task,dim),[])
            orders=[e['order'] for e in found]
            reason=untrusted_reason(dim,labels,found,scope_trusted,orders)
            if reason is not None:untrusted[dim]=reason
            elif found:trusted[dim]=found
        # One pass per dimension over the trusted events: hash each payload once and
        # keep the newest event per (scope token, dimension). The token is memoised
        # by the scope's canonical bytes (a repeated scope is hashed once), which is
        # what makes the per-scope readers linear in DISTINCT scopes rather than in
        # events (kittrial-5bb.107 rev2 item 6.4).
        per_token={};token_cache={}
        for dim in dims:
            for event in trusted.get(dim,[]):
                payload=event['payload']
                if not payload:continue
                canon=canonical_bytes(payload['scope'])
                token=token_cache.get(canon)
                if token is None:
                    token=hashlib.sha256(canon).hexdigest()
                    token_cache[canon]=token
                key=(event['order'],event['id'])
                slot=per_token.setdefault(token,{})
                prior=slot.get(dim)
                if prior is None or key>prior[0]:
                    reason = event.get('void_reason')
                    state = {'value':'unknown' if reason else event['value'],'event_id':event['id'],
                                    'evidence':[] if reason else payload['evidence'],
                                    'provenance':None if reason else payload['provenance'],
                                    'actor':payload['actor'],'trigger':payload.get('trigger'),
                                    'defect_task':payload.get('defect_task')}
                    if reason:
                        state['reason'] = reason
                    slot[dim] = (key, state)
        # One pass over the recorded scopes: the newest recording of a token wins.
        scopes={}
        for event in events.get((task,'lifecycle-scope'),[]):
            payload=event['payload']
            if not payload:continue
            key=(event['order'] if event['order'] is not None else -1,event['id'])
            if event['value'] not in scopes or key>scopes[event['value']][0]:
                scopes[event['value']]=(key,event,payload['scope'])
        entries=[]
        for token,(key,event,scope_value) in sorted(scopes.items(),key=lambda kv:(kv[1][0],kv[0]),reverse=True):
            entry={'scope_token':token,'scope':scope_value,'order':event['order']}
            scope_reason = event.get('void_reason')
            if scope_reason:
                entry['scope_reason'] = scope_reason
            for dim in dims:
                got=per_token.get(token,{}).get(dim)
                entry[dim]=dict(got[1]) if got else None
                if scope_reason:
                    entry[dim] = dict(value='unknown', event_id=got[1]['event_id'] if got else None,
                                      evidence=[], provenance=None, actor=None, trigger=None,
                                      defect_task=None, reason=scope_reason)
                # The recording order of that scope's fact, so a per-environment
                # liveness reader can order two scopes by the newest LIVE event
                # rather than by when each scope token first appeared (rev3 item 1).
                if got:entry[dim]['order']=got[0][0]
            entries.append(entry)
        result.append({'id':task,'scopes':entries,'untrusted':untrusted})
    return result


def scope_liveness(candidate):
    """``(value, order_key)`` for ONE recorded scope, or ``(None, None)``.

    The single-scope half of the per-environment liveness rule: an explicit ``live``
    fact names the answer; without one a ``deployed=passed`` scope is a deployment
    written before the liveness dimension existed and reads ``deployed``, so an
    upgraded kit keeps the pre-liveness meaning. ``order_key`` is the recording order
    of the event that decided it, so two scopes can be compared by the NEWEST live
    event rather than by which scope token appeared first (rev4 item 3 (4)).
    """
    fact=candidate.get(LIVE)
    if fact and fact.get('value'):
        return fact['value'],(fact.get('order'),fact.get('event_id') or '')
    deployed=candidate.get('deployed') or {}
    if deployed.get('value')=='passed':
        return 'deployed',(deployed.get('order'),deployed.get('event_id') or '')
    return None,None


def scope_is_superseded(candidate):
    """Does THIS scope's own newest liveness event say the task was moved off it?

    The single-scope half of the rollback rule: an explicit ``live=superseded`` fact
    written under this scope says the task is no longer live HERE. Any other scope
    that has been re-lived after it wins, which is what makes a rollback and a roll
    forward agree on exactly one live scope.
    """
    fact=candidate.get(LIVE) or {}
    return fact.get('value')==LIVE_SUPERSEDED


def environment_liveness(scopes,environment):
    """What the scope history says about one task's liveness in ONE environment.

    Returns ``(scope_entry, value)`` where ``scope_entry`` is the
    ``scoped_evidence`` entry whose recorded scope carries the answer and ``value``
    is:

    * ``live`` - an explicit ``live=live`` fact in that environment;
    * ``superseded`` - the newest thing recorded about this task's liveness in that
      environment is a ``live=superseded`` fact, so it is deployed there but not live;
    * ``deployed`` - no ``live`` fact at all but a ``deployed=passed`` scope, i.e.
      data written before the liveness dimension existed. It is read as live so an
      upgraded kit keeps the pre-liveness meaning;
    * ``None`` - nothing is deployed there, with ``scope_entry`` None.

    THE RULE, applied once here for every reader: the scope carrying the NEWEST
    liveness event wins, where a liveness event is a ``live`` fact or, for a scope
    with no ``live`` fact, its legacy ``deployed=passed`` recording. A scope whose
    own newest liveness event is ``superseded`` is not re-lived and loses to any
    scope that was re-lived after it (a rollback re-lives an OLDER release, so its
    newer event must win), and when it is the newest event of all the answer is that
    the task is not live in this environment. A scope that is not ``live`` and has no
    legacy ``deployed=passed`` is not a liveness event at all.
    """
    newest=None
    for candidate in scopes:
        if (candidate['scope'].get('environment') or '')!=environment:continue
        value,key=scope_liveness(candidate)
        if value is not None and (newest is None or key>newest[0]):
            newest=(key,candidate,value)
    return (newest[1],newest[2]) if newest is not None else (None,None)


def integration_evidence(rows,events=None):
    """Per-scope ``integrated`` evidence, newest recorded scope first.

    Thin wrapper over ``scoped_evidence`` so every existing reader keeps exactly
    its documented shape. Integration is decided per scope: a contribution counts
    as integrated when ANY scope whose ``source_commit`` equals its full commit
    records ``integrated=passed``, regardless of scope order.
    """
    return scoped_evidence(rows,('integrated',),events=events)


def evidence_owed(rows):
    """Deployed releases and the evidence they still owe, grouped by release.

    Derived from the whole trusted SCOPE HISTORY, not only the task's current
    scope: a task released to one environment and then to another still owes the
    live verification of the earlier release, and a later release never hides an
    earlier debt. Every recorded scope whose ``deployed`` is passed, pending or
    failed gets a row carrying ``remaining_evidence``, the ``enabled`` flag and
    fixing task for a known defect, the responsible actor, and the free-text
    ``next_trigger`` recorded on a pending fact. The enabled flag is the one
    recorded for THAT row's scope (kittrial-5bb.107 item 8), so a later enabled
    change never appears on an earlier release's row. ``remaining_evidence`` is the
    deployment dimensions (``deployed``, ``live-verified``) that are not passed or
    not-applicable, plus any dimension explicitly recorded pending or failed in
    that scope. Reading changes nothing; a deployed release with no trusted scope
    is never invented.
    """
    issues={row['id']:row for row in rows if row.get('issue_type')!='event'}
    groups={}
    for entry in scoped_evidence(rows,DIMENSIONS+(ENABLED,LIVE)):
        task=entry['id'];issue=issues.get(task,{})
        # ONE live row per task and environment (rev4): the rule itself says whether
        # THIS row's scope is the live one, so the row is read with the same call the
        # other readers use. A scope the task is live on reads ``live``, and a scope it
        # has been moved off - superseded, or simply not the newest liveness event -
        # reads ``superseded``. A row written before this revision reads ``unknown``.
        for facts in entry['scopes']:
            deployed_value=(facts.get('deployed') or {}).get('value','unknown')
            if deployed_value not in ('passed','pending','failed'):continue
            remaining=[];trigger=None
            for dim in DIMENSIONS:
                got=facts.get(dim)
                value=(got or {}).get('value','unknown')
                if value in ('passed','not-applicable'):continue
                if dim not in DEPLOYMENT_DIMENSIONS and value not in ('pending','failed'):continue
                remaining.append(dim)
                if trigger is None and value=='pending' and got and got.get('trigger'):
                    trigger=got['trigger']
            scope=facts['scope']
            # The enabled flag is per SCOPE, not retroactively the task's current one:
            # a historical release row shows the flag recorded for that row's scope
            # (kittrial-5bb.107 item 8), so a later enabled change never rewrites it.
            enabled=facts.get(ENABLED) or {'value':'unknown'}
            # The per-scope liveness fact (rev2 item 2): a row whose release the task
            # has been rolled back out of reads `superseded` here instead of passing
            # silently as deployed. A row written before this revision reads `unknown`.
            recorded=(facts.get(LIVE) or {}).get('value','unknown')
            live=recorded
            if recorded in ('live','deployed'):
                that_scope,that_value=environment_liveness(entry['scopes'],
                                                           scope.get('environment',''))
                if that_value not in ('live','deployed') or that_scope is None \
                        or that_scope['scope']!=scope:
                    live=LIVE_SUPERSEDED
            item={'task':task,'deployed':deployed_value,'live':live,
                  'enabled':enabled.get('value','unknown'),
                  'defect_task':enabled.get('defect_task'),
                  'remaining_evidence':remaining,
                  'responsible':issue.get('assignee') or (facts.get('deployed') or {}).get('actor'),
                  'next_trigger':trigger}
            groups.setdefault((scope.get('environment',''),scope.get('release_id','')),[]).append(item)
    return [{'environment':environment,'release_id':release_id,
             'tasks':sorted(items,key=lambda item:(item['task'],item.get('deployed') or ''))}
            for (environment,release_id),items in sorted(groups.items())]


def validate_release_payload(p,require_targets=True):
    """A release covers many tasks: one shared evidence block, one scope, targets.

    ``rollback``, ``supersede`` and ``supersede_scopes`` are additive optional
    fields: an older payload (or an older kit's validator) never carries them. Only a
    stated MOVE may cover no new target at all (a rollback, or a release that names
    tasks or scopes to supersede - a hotfix that only drops work); every other
    release needs at least one target. ``supersede`` is allowed on a plain deploy too
    (rev3 item 1): a deploy of a hotfix release that does not carry a live task makes
    that task no longer live. A task may never be named as both a target and
    superseded (rev3 item 3.1), while a TARGET may carry ``supersede_scopes``
    (rev4 item 2), because a rollback re-lives a task at R and moves the same task
    past its own newer deployment.
    """
    if not isinstance(p,dict) or set(p)-set(RELEASE_OPTIONAL_FIELDS)!=RELEASE_FIELDS:raise ValueError('invalid release payload')
    if type(p['schema_version']) is not int or p['schema_version']!=1:raise ValueError('invalid release payload')
    for key in ('operation_id','actor'):
        if not isinstance(p[key],str) or not LABEL.fullmatch(p[key]) or len(p[key])>RELEASE_OPERATION_MAX:raise ValueError('invalid '+key)
    if p['dimension']!=RELEASE or p['value']!='passed':raise ValueError('invalid lifecycle dimension/value')
    if type(p['live_verified']) is not bool:raise ValueError('live_verified must be true or false')
    if 'rollback' in p and type(p['rollback']) is not bool:raise ValueError('rollback must be true or false')
    validate_scope(p['scope'])
    if p['scope']['source_commit'].strip():raise ValueError('a release scope names no single source commit')
    if not COMMIT.fullmatch(p['scope']['integration_commit']):raise ValueError('a release needs its full release commit in integration_commit')
    if not p['scope']['release_id'].strip() or not p['scope']['environment'].strip():raise ValueError('a release needs a release_id and environment')
    if not isinstance(p['evidence'],list) or any(not isinstance(x,str) or not x.strip() for x in p['evidence']):raise ValueError('evidence must be a list of pointers')
    if not p['evidence']:raise ValueError('asserted facts need evidence')
    if p['provenance'] not in ('performed','reported','imported'):raise ValueError('invalid provenance')
    supersede=p.get('supersede')
    if supersede is not None:
        if not isinstance(supersede,list) or any(not isinstance(x,str) or not LABEL.fullmatch(x) for x in supersede):
            raise ValueError('invalid release supersede list')
        if len(set(supersede))!=len(supersede):raise ValueError('duplicate supersede task')
        if len(supersede)>RELEASE_TARGETS_MAX:raise ValueError('a release supersedes at most %d tasks'%RELEASE_TARGETS_MAX)
    targets=p['targets']
    if not isinstance(targets,list):raise ValueError('invalid release targets')
    # A release that covers no new target is only valid when it is a STATED MOVE: a
    # rollback, a task-level supersede, or the scope-level list a rollback uses to move
    # past a task's own newer deployment (rev4 item 2). Nothing else may write a
    # release that covers and moves nothing at all.
    stated_move=bool(p.get('rollback') or p.get('supersede') or p.get('supersede_scopes'))
    if require_targets and not targets and not stated_move:
        raise ValueError('a release needs at least one integrated target')
    if len(targets)>RELEASE_TARGETS_MAX:raise ValueError('a release covers at most %d targets'%RELEASE_TARGETS_MAX)
    seen=set()
    for target in targets:
        if not isinstance(target,dict) or set(target)-{'note','verify_scope'}!={'task','source_commit','integration_commit'}:raise ValueError('invalid release target')
        if not isinstance(target['task'],str) or not LABEL.fullmatch(target['task']):raise ValueError('invalid release target task')
        if target['task'] in seen:raise ValueError('duplicate release target')
        seen.add(target['task'])
        for key in ('source_commit','integration_commit'):
            if not isinstance(target[key],str) or not COMMIT.fullmatch(target[key]):raise ValueError('release target needs a full lowercase '+key)
        if 'note' in target:one_line(target['note'],'note')
        if 'verify_scope' in target:
            validate_scope(target['verify_scope'])
            if (not p['live_verified'] or p.get('rollback')
                    or target['verify_scope']['environment']!=p['scope']['environment']
                    or any(target['verify_scope'][key]!=target[key] for key in ('source_commit','integration_commit'))):
                raise ValueError('invalid release verification scope')
    if supersede:
        # A hand-built payload could otherwise name one task as both carried by the
        # release and dropped by it, and the readers would then disagree about
        # whether it is live (rev3 item 3.1).
        overlap=sorted(set(supersede)&seen)
        if overlap:raise ValueError('a task cannot be both a release target and superseded: '+overlap[0])
    supersede_scopes=p.get('supersede_scopes')
    if supersede_scopes is not None:
        # The additive scope-level companion of `supersede` (rev4 item 2). It names
        # recorded SCOPES, not tasks, so a TARGET may carry one: a rollback moves an
        # environment past a task's own newer deployment while it re-records that
        # task live at R.
        if not isinstance(supersede_scopes,list):raise ValueError('invalid release supersede_scopes list')
        if len(supersede_scopes)>RELEASE_TARGETS_MAX:raise ValueError('a release supersedes scopes for at most %d entries'%RELEASE_TARGETS_MAX)
        filed=set()
        for item in supersede_scopes:
            if not isinstance(item,dict) or set(item)!={'task','scope'}:raise ValueError('invalid release supersede scope entry')
            if not isinstance(item['task'],str) or not LABEL.fullmatch(item['task']):raise ValueError('invalid release supersede scope task')
            validate_scope(item['scope'])
            if item['scope']['environment']!=p['scope']['environment']:
                raise ValueError('a release supersedes scopes in its own environment only')
            key=(item['task'],content_hash(item['scope']))
            if key in filed:raise ValueError('duplicate release supersede scope')
            filed.add(key)
    return p


def derived_id(operation_id,label,task):
    """A deterministic per-task operation ID, so an exact retry reconciles."""
    token=operation_id+'/'+label+'/'+task
    if len(token)<=161:return token
    return operation_id+'/'+label+'/'+hashlib.sha256(task.encode('utf-8')).hexdigest()[:24]


def reverted_integrations(rows,operators=None,journal=None):
    """``(task, integration_commit_lower)`` named by a HOST-ISSUED operator revert.

    This is the SAME reader every ``review``/``brief``/``work`` answer uses
    (``review_state.reverts_by_task``), so all four agree: a revert comment is
    honoured only when the host journal carries its matching entry and its author
    is on the configured operator allowlist, and a host-journaled retraction
    removes it. A raw comment written through host ``bd`` by a non-operator, or a
    revert the operator has retracted, no longer excludes a task here.
    ``journal`` is the project directory holding ``.integration-reverts/``;
    without it no revert is trusted, exactly as in review.
    """
    try:
        from review_state import reverts_by_task
    except ImportError:
        return set()
    reverts,_invalid=reverts_by_task(rows,operators,journal)
    result=set()
    for task,records in reverts.items():
        for record in records:
            commit=str(record.get('integration_commit') or '').lower()
            if commit:result.add((task,commit))
    return result


def current_contribution_commits(rows):
    """Newest contribution commit per task, read from the native review chain.

    Best effort: a task with no review chain (or a chain this read cannot parse)
    simply has no entry, and the release result then carries no delivery flag.
    Nothing here changes what is recorded.
    """
    try:
        from review_workflow import records, projection
    except ImportError:return {}
    result={}
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get('id'),str):continue
        from coordination import is_merge_slot
        if row.get('issue_type') in ('event','gate') or is_merge_slot(row):continue
        try:
            state=projection(records(row,None))
        except (ValueError,KeyError,TypeError):continue
        contribution=state.get('contribution')
        if isinstance(contribution,dict) and contribution.get('commit'):
            result[row['id']]=str(contribution['commit'])
    return result


def review_chain_state(row, operators=None, journal=None):
    """The shared review projection of one row, or ``None`` when it cannot be read.

    Best effort, exactly like :func:`current_contribution_commits`: a row with no review
    chain, or a chain this read cannot parse, yields ``None`` and the caller treats the
    task as unheld rather than inventing a hold. Nothing here changes what is recorded.

    It projects with the SAME operator voids and revert journal as ``review``, ``brief``
    and ``work`` (``project(row, operators, journal)``; kittrial-5bb.272 review item 1).
    The first revision read with ``records(row, None)`` and called that fail-closed -
    "a void can only REMOVE a chain record, so ignoring voids can only ADD a hold, never
    clear one" - which holds for a voided HOLD but not for a voided RELEASE-HOLD: a
    release-hold the surviving chain no longer links (a later record forked around it)
    IS voidable, and with the void applied the canonical readers read the hold back in
    force while this read, ignoring the void, read it released (or read the forked chain
    as unparseable and answered ``None``) - so the lifecycle facts would not refuse a
    held contribution. Reading through the same projection as every canonical reader
    removes the divergence; callers pass the operators and the project journal they
    already hold, and a caller that passes none gets no voids applied (an unconfigured
    allowlist authorizes nobody), which is the old behaviour.
    """
    try:
        from review_workflow import project
    except ImportError:return None
    if not isinstance(row,dict) or not isinstance(row.get('id'),str):return None
    from coordination import is_merge_slot
    if row.get('issue_type') in ('event','gate') or is_merge_slot(row):return None
    try:
        return project(row,operators,journal)
    except (ValueError,KeyError,TypeError):return None


def unreadable_hold_chain(row, operators=None, journal=None):
    """Why ``row``'s review chain cannot be read (kittrial-5bb.297, fail closed), or None.

    The fail-open of the design review of kittrial-5bb.252 DELIVERY2 item 3: a chain that
    EXISTS but cannot be parsed may carry a hold this read cannot see, and the hold exists
    to stop release selection, so every surface that selects or integrates treats such a
    task as not integration-ready, with this reason naming the task and why. A row with no
    chain comments at all has no holds to hide and is never flagged; neither is a missing
    or non-task row. Read through the SAME voids and journal as every canonical reader
    (kittrial-5bb.272 review item 1); nothing here changes what is recorded.
    """
    if not isinstance(row,dict) or not isinstance(row.get('id'),str):return None
    from coordination import is_merge_slot
    if row.get('issue_type') in ('event','gate') or is_merge_slot(row):return None
    import re
    from review_workflow import PREFIX, project, applied_review_voids
    # kittrial-5bb.297 review item 'family-prefix-dos': ONLY the reserved any-version
    # pattern 'Kind: contribution-review-v<N>' followed by a newline counts as a chain
    # record - an ordinary look-alike comment ('Kind: contribution-reviewer note...',
    # 'Kind: contribution-review-v1 (quoting...)') is not reserved and must never let a
    # contributor stop another task's release. And the operator voids are applied
    # BEFORE deciding, so a voided bad record no longer flags - the repair the
    # refusal names works here too. Both reads use the caller's operators, exactly as
    # every canonical reader does.
    reserved=re.compile(r'Kind: contribution-review-v[0-9]+\n')
    try:
        voided=set(applied_review_voids(row,operators)[0])
    except (ValueError,KeyError,TypeError):
        voided=set()
    comments=row.get('comments') or []
    chain_comments=[comment for comment in comments
                    if isinstance(comment,dict) and isinstance(comment.get('text'),str)
                    and reserved.match(comment['text'])
                    and str(comment.get('id')) not in voided]
    if not chain_comments:
        return None                                     # no chain at all: no holds to hide
    if any(not comment['text'].startswith(PREFIX) for comment in chain_comments):
        # A chain record of a version this kit does not know (review item 4b): the
        # chain reader keys on the exact version and never sees it, so a hold may
        # hide in it - unreadable, never 'no chain at all'.
        return ('the review chain of %s holds a record of a contribution-review version this kit '
                'cannot read, so a hold it may carry cannot be seen; an operator on the host '
                'removes that record (a void cannot: the void target must be a record of a version '
                'this kit reads), and until then the task is not integration-ready'
                %row.get('id'))
    try:
        project(row,operators,journal)
        return None
    except (ValueError,KeyError,TypeError) as error:
        return ('the review chain of %s cannot be read (%s), so a hold it may carry cannot be seen; '
                'an operator repairs the chain (voids reconcile it), and until then the task is not '
                'integration-ready'%(row.get('id'),str(error)[:120]))


def held_tasks(rows, operators=None, journal=None):
    """``{task: sentence}`` for tasks whose CURRENT contribution is held (kittrial-5bb.10).

    A hold, or a positively FAILED verifier attestation, makes a contribution not
    integration-ready, so the release selection skips the task with the sentence that
    names the open hold (or the failed attestation) and who can release it. Best effort:
    a chain this read cannot parse simply yields no entry, exactly as the delivery flag
    read does. The operators and journal are the caller's, so the projection applies the
    same voids and reverts as every canonical reader (kittrial-5bb.272 review item 1).
    """
    from review_workflow import integration_hold_sentence
    result={}
    for row in rows:
        state=review_chain_state(row,operators,journal)
        if state is None:continue
        sentence=integration_hold_sentence(state)
        if sentence:result[row['id']]=sentence
    return result


def held_issue_sentence(issue, operators=None, journal=None):
    """The hold sentence for one task row, or ``None`` (kittrial-5bb.10 item 4)."""
    from review_workflow import integration_hold_sentence
    state=review_chain_state(issue,operators,journal)
    return None if state is None else integration_hold_sentence(state)


def run_advances_past(live_scope,release,is_ancestor):
    """Does running ``release`` here ADVANCE the environment past this live scope?

    THE ONE GATE of the rev4 rule, used by both the supersede resolution and the
    already-deployed resolution so they can never disagree:

    * ``True`` exactly when the live deployment's own integration commit is an
      ANCESTOR of R and is not R itself - R strictly contains what is live, which is
      what makes deploying R a move forward that leaves the older deployment behind.
      That covers the hotfix/mainline release that drops a task it does not carry.
    * ``False`` when R is an ANCESTOR of the live commit (R is a release this
      environment has already moved past: a redeploy of an older release, an exact
      retry of its command, or a late ``--live-verified``), when R IS the live commit
      (its own redeploy), when the two DIVERGE (a hotfix branch taken before the live
      release does not replace it), and whenever ancestry cannot be decided.

    A ``False`` therefore means "this run writes no liveness for that task": it can
    neither supersede it nor move it back, which is exactly review item 1 ("a run
    without --rollback never writes live=superseded for a task it does not target when
    its release is an ancestor of, or equal to, a release live in that environment")
    without also silently dropping a mainline hotfix. Moving an environment backwards
    on purpose is what ``--rollback`` is for, with its own refusals.
    """
    if live_scope is None:return False
    commit=live_scope['scope'].get('integration_commit') or ''
    if not COMMIT.fullmatch(commit) or commit==release:return False
    try:return bool(is_ancestor(commit,release))
    except ValueError:return False


def live_scope_is_release(live_scope,scope,chosen,is_ancestor,deployed=None):
    """Is what is live here already the deployment this run would write for the task?

    THE decision both the client selection and the endpoint write plan use, so a
    release run can never write a fact the selection said it would not write. It is
    True when the live deployment is in the release id and environment being run and
    it is at or past the integration this run would write - the live scope carries
    either the chosen integration or the release commit being deployed, or it carries
    a deployment that already contains the chosen integration. Deploying such a task
    again changes no fact, so it is reported the pre-rev4 way ("already deployed ...;
    not reselected") instead of being passed over as a task this run moves backwards.
    Anything else - a newer release, a divergent branch, undecidable ancestry - is not
    this release and the caller must leave it alone.
    """
    if live_scope is None:return False
    live=live_scope['scope']
    if not scope.get('release_id'):return False
    if (live.get('release_id') or '')!=(scope.get('release_id') or ''):return False
    if (live.get('environment') or '')!=(scope.get('environment') or ''):return False
    live_commit=live.get('integration_commit') or ''
    chosen_commit=(deployed or chosen)['scope']['integration_commit']
    if not COMMIT.fullmatch(live_commit):return False
    if live_commit in (chosen_commit,scope.get('integration_commit')):return True
    # The reverse test: the live scope of the SAME release id that does NOT carry the
    # chosen integration is a DIFFERENT deployment of this release, so this run must
    # write under it rather than treat the task as already deployed. Ancestry is only
    # consulted when it can decide that; an undecidable answer reads as "write".
    if is_ancestor is not None:
        try:
            if not is_ancestor(live_commit,chosen_commit):return False
        except ValueError:return False
    return True


def release_selection(rows,scope,is_ancestor,previous_commit=None,subset=None,reverted=None,current_commits=None,
                      live_verified=False,operators=None,journal=None):
    """Incremental deploy, derived from the global task/environment live state.

    Choose the newest trusted integration contained in the release. A deployment
    already carrying that integration is left at its recorded release; verification
    may be appended there without moving it. Newer carried integrations advance,
    and a negative newest liveness event permits restoration. Older/divergent
    requests and tasks the release does not carry are left alone. Full membership
    changes require explicit rollback; plain deploy is not a hotfix rollback.
    """
    release=scope['integration_commit'];environment=scope['environment']
    if reverted is None:reverted=reverted_integrations(rows,operators,journal)
    if current_commits is None:current_commits=current_contribution_commits(rows)
    wanted=set(subset) if subset else None
    # The same voids and journal as every canonical reader (kittrial-5bb.272 review item 1).
    # A held contribution is not integration-ready (kittrial-5bb.10 item 4): the release
    # selection skips the task with the sentence naming the open hold (or the failed
    # attestation) and who can release it, instead of offering it as a target.
    held=held_tasks(rows,operators,journal)
    # kittrial-5bb.297, fail closed: a chain that exists but cannot be parsed may carry a
    # hold this read cannot see, so such a target is skipped with the reason naming the
    # task - and the skipped list is the release audit's report of it. A task with no
    # chain at all is never flagged (no holds to hide).
    unreadable={}
    for row in rows:
        reason=unreadable_hold_chain(row,operators,journal)
        if reason is not None:unreadable[row.get('id')]=reason
    targets=[];skipped=[];flags=[];verifying=[];restoring=[]
    for entry in scoped_evidence(rows,('integrated','deployed','live-verified',LIVE)):
        task=entry['id'];scopes=entry['scopes']
        if wanted is not None and task not in wanted:continue
        if task in held:
            skipped.append({'task':task,'reason':'held from integration: '+held[task]})
            continue
        if task in unreadable:
            skipped.append({'task':task,'reason':'unreadable hold chain: '+unreadable[task]})
            continue
        chosen=None;reason=entry['untrusted'].get('integrated')
        for candidate in sorted(scopes,key=lambda c:((c.get('integrated') or {}).get('order') or -1,
                                                      (c.get('integrated') or {}).get('event_id') or ''),reverse=True):
            integration = candidate.get('integrated') or {}
            if integration.get('value')!='passed':
                if integration.get('reason'):
                    reason = 'integrated evidence is unknown: ' + integration['reason']
                continue
            commit=candidate['scope']['integration_commit']
            if not COMMIT.fullmatch(commit):
                reason='integration commit is not a full lowercase commit: '+str(commit);continue
            if (task,commit.lower()) in reverted:
                reason='integration commit was reverted by an operator revert record: '+commit;continue
            try:
                if previous_commit is not None and not is_ancestor(previous_commit,commit):
                    reason='integration commit is not in the previous release..release range: '+commit;continue
                if is_ancestor(commit,release):chosen=candidate;break
            except ValueError as exc:reason=str(exc)
        if chosen is None:
            if reason or any((c.get('integrated') or {}).get('value')=='passed' for c in scopes):skipped.append({'task':task,'reason':reason or 'no passing integration commit is an ancestor of the release'})
            continue
        live_scope,live_value=environment_liveness(scopes,environment)
        active=live_scope if live_value in ('live','deployed') else None
        if active is not None:
            deployed_commit=active['scope']['integration_commit']
            try:
                carried=is_ancestor(chosen['scope']['integration_commit'],deployed_commit) and is_ancestor(deployed_commit,release)
                forward=run_advances_past(active,release,is_ancestor)
            except ValueError as exc:
                skipped.append({'task':task,'reason':str(exc)});continue
            if carried:
                if live_verified and (active.get('live-verified') or {}).get('value')!='passed':
                    verifying.append(task)
                else:
                    skipped.append({'task':task,'reason':'already deployed for %s at release %s (integration commit %s); not reselected'
                                    %(environment,active['scope'].get('release_id') or 'unknown',deployed_commit)})
                    continue
            elif not forward:
                skipped.append({'task':task,'reason':'already live in %s at release %s, which this run does not advance past; nothing to write'
                                %(environment,active['scope'].get('release_id') or 'unknown')});continue
        elif live_value==LIVE_SUPERSEDED:restoring.append(task)
        target={'task':task,'source_commit':chosen['scope']['source_commit'],
                'integration_commit':chosen['scope']['integration_commit']}
        if task in verifying:
            target.update(source_commit=active['scope']['source_commit'],
                          integration_commit=active['scope']['integration_commit'],
                          verify_scope=dict(active['scope']))
        targets.append(target)
        current=current_commits.get(task)
        if current and current.lower()!=target['source_commit'].lower():
            flags.append({'task':task,'flag':'delivery-not-current',
                          'reason':'the deployed fact would be for delivery %s but the task\'s current contribution is %s'%(target['source_commit'],current),
                          'delivery':dict(scope,source_commit=target['source_commit'],integration_commit=target['integration_commit']),
                          'current_contribution':current})
    result={'targets':sorted(targets,key=lambda t:t['task']),'skipped':sorted(skipped,key=lambda t:t['task']),
            'flags':sorted(flags,key=lambda t:t['task']),'verify_only':sorted(verifying),
            'supersede':[],'restored':sorted(restoring)}
    from lifecycle_audit import review_void_report
    result.update(review_void_report(rows,operators,journal,wanted))
    return result


def release_targets(rows,scope,is_ancestor,previous_commit=None):
    """Backward-compatible ``(targets, skipped)`` view of ``release_selection``."""
    selection=release_selection(rows,scope,is_ancestor,previous_commit=previous_commit)
    return selection['targets'],selection['skipped']


def require_rollback_target_deployed(rows,scope):
    """Refuse a rollback whose environment or release has no deployment (rev3 3.1).

    A rollback is a move of an existing environment back to a release it once ran.
    A rollback in an environment with nothing deployed is not a rollback at all (it
    would act as a full deploy), and a rollback to a release that was never deployed
    in that environment would supersede everything from an unverifiable position.
    Both are refused before the first write, on the client and at the endpoint.
    """
    environment=scope['environment']
    release_id=scope.get('release_id') or ''
    any_deployed=False;release_deployed=False
    for entry in scoped_evidence(rows,('deployed',)):
        for candidate in entry['scopes']:
            if (candidate['scope'].get('environment') or '')!=environment:continue
            if (candidate.get('deployed') or {}).get('value')!='passed':continue
            any_deployed=True
            # A recorded release scope names the RELEASE by release_id (its
            # integration_commit is the task's own integration commit), so the
            # release identity is release_id + environment.
            if (candidate['scope'].get('release_id') or '')==release_id:
                release_deployed=True
    if not any_deployed:
        raise ValueError('refusing a rollback in %s: nothing is deployed in that environment'%environment)
    if not release_deployed:
        raise ValueError('refusing a rollback: release %s was never deployed in %s'%(release_id,environment))


def rollback_selection(rows,scope,is_ancestor,reverted=None,current_commits=None,
                       operators=None,journal=None):
    """Explicit full membership switch to a previously deployed release.

    Choose the newest passing integration event contained in R. Targets are
    re-lived at R; tasks R does not carry get a negative liveness event. Historical
    deployed scopes outside R are named for both carried and dropped tasks.
    Negative writes precede final target positives, so an old positive cannot
    revive dropped membership and the carried rollback target wins last.
    """
    release=scope['integration_commit'];environment=scope['environment']
    if reverted is None:reverted=reverted_integrations(rows,operators,journal)
    if current_commits is None:current_commits=current_contribution_commits(rows)
    require_rollback_target_deployed(rows,scope)
    targets=[];supersede=[];skipped=[]
    # (task, scope token) -> the exact scope this rollback moves past. A rollback
    # keeps R's membership and everything R contains, and stops every OTHER recorded
    # deployment of the environment from reading live (rev4 item 2).
    beyond={}
    for entry in scoped_evidence(rows,('integrated','deployed','live-verified',LIVE)):
        task=entry['id'];scopes=entry['scopes']
        # Every recorded deployment of this environment that R does NOT contain is a
        # scope this rollback moves past, whether the task is carried back by R or
        # dropped by it (rev4 item 2). Collected in its own pass so a candidate that
        # ends the selection loop early cannot hide a later scope.
        for candidate in scopes:
            if (candidate.get('deployed') or {}).get('value')!='passed':continue
            if (candidate['scope'].get('environment') or '')!=environment:continue
            dcommit=candidate['scope']['integration_commit']
            try:within=bool(COMMIT.fullmatch(dcommit)) and is_ancestor(dcommit,release)
            except ValueError:within=False
            # A scope R contains is a deployment the rollback keeps; a scope R does
            # not contain is one it moves past, unless it is already superseded
            # (then there is nothing left to write).
            if not within and scope_liveness(candidate)[0]!=LIVE_SUPERSEDED:
                beyond[(task,content_hash(candidate['scope']))]={'task':task,'scope':dict(candidate['scope'])}
        chosen=None;reason=None
        for candidate in sorted(scopes,key=lambda c:((c.get('integrated') or {}).get('order') or -1,
                                                      (c.get('integrated') or {}).get('event_id') or ''),reverse=True):
            if (candidate.get('integrated') or {}).get('value')!='passed':continue
            commit=candidate['scope']['integration_commit']
            if not COMMIT.fullmatch(commit):
                reason=reason or 'integration commit is not a full lowercase commit: '+str(commit)
                continue
            if (task,commit.lower()) in reverted:
                reason=reason or 'integration commit was reverted by an operator revert record: '+commit
                continue
            try:ancestor=is_ancestor(commit,release)
            except ValueError as exc:
                reason=reason or str(exc);continue
            if ancestor:chosen=candidate;break
            reason=reason or 'no passing integration commit is an ancestor of the rollback release'
        if chosen is not None:
            targets.append({'task':task,'source_commit':chosen['scope']['source_commit'],
                            'integration_commit':chosen['scope']['integration_commit']})
            continue
        # Not part of R. Supersede it only when it is live in THIS environment (its
        # own history, whichever scope is newest overall) at a release R does not
        # contain. A task with no deployment here is left alone, and a task live in
        # another environment is not touched by this rollback (rev3 item 1/4.1c).
        live_scope,live_value=environment_liveness(scopes,environment)
        if live_value==LIVE_SUPERSEDED:continue
        if live_scope is None:
            if reason:skipped.append({'task':task,'reason':reason})
            continue
        dcommit=live_scope['scope'].get('integration_commit') or ''
        try:within=COMMIT.fullmatch(dcommit) and is_ancestor(dcommit,release)
        except ValueError:within=False
        if within:
            skipped.append({'task':task,'reason':'already live in %s at a release contained in the rollback target'%environment})
            continue
        supersede.append(task)
    targets.sort(key=lambda t:t['task']);supersede=sorted(set(supersede));skipped.sort(key=lambda s:s['task'])
    # A task this rollback CARRIES is a target, so it is never named by the
    # task-level `supersede` (which would be refused as an overlap); the newer
    # deployment scopes the rollback moves past for it are named scope by scope
    # instead. That is what leaves exactly ONE live row for the task (rev4 item 2).
    carried={item['task'] for item in targets}
    supersede=sorted(set(supersede)-carried)
    superseded_scopes=sorted(beyond.values(),
                             key=lambda item:(item['task'],item['scope']['release_id']))
    result={'targets':targets,'supersede':supersede,'supersede_scopes':superseded_scopes,
            'skipped':skipped}
    from lifecycle_audit import review_void_report
    result.update(review_void_report(rows,operators,journal))
    return result


def git_ancestry(repo):
    """An ``is_ancestor(commit,release)`` predicate over the caller's Git checkout.

    Only exit 0 (ancestor) and exit 1 (not an ancestor) are answers; any other
    outcome is undecidable and raises ValueError instead of guessing. A commit the
    checkout does not contain (a shallow clone, or the wrong repository) is
    reported as the missing commit rather than as a misleading ancestry answer.
    """
    root=str(Path(repo))
    def repo_ok():
        try:return subprocess.run(['git','-C',root,'rev-parse','--git-dir'],
                                  capture_output=True,text=True).returncode==0
        except OSError:return False
    def is_ancestor(commit,release):
        try:
            done=subprocess.run(['git','-C',root,'merge-base','--is-ancestor',commit,release],
                                capture_output=True,text=True)
        except OSError as exc:raise ValueError('cannot run git: %s'%exc)
        if done.returncode==0:return True
        if done.returncode==1:return False
        stderr=(done.stderr or '').strip()
        if repo_ok():
            try:
                known=subprocess.run(['git','-C',root,'cat-file','-e',commit+'^{commit}'],
                                     capture_output=True,text=True)
            except OSError as exc:raise ValueError('cannot run git: %s'%exc)
            if known.returncode!=0:
                raise ValueError('commit is not in this checkout (shallow clone or wrong repository): '+commit)
        raise ValueError('cannot decide Git ancestry: %s'%(stderr or 'git exit %d'%done.returncode))
    return is_ancestor


def _native_event_row(event_id,task,dimension,value,reason,actor):
    """The export shape a native set-state event has, so a batch keeps one view.

    The in-memory view exists only to avoid a second full export inside one
    request; the authoritative rows always come from the next real export.
    """
    return {'_type':'issue','id':event_id,'issue_type':'event',
            'title':'State change: '+dimension+' → '+value,
            'description':'Set '+dimension+' to '+value+'\n\nReason: '+reason,
            'status':'closed','created_by':actor,'created_at':'',
            'dependencies':[{'issue_id':event_id,'depends_on_id':task,'type':'parent-child'}]}


class OperationIndex(dict):
    def __init__(self):
        super().__init__()
        self.blocked = {}


def _operation_index(rows):
    """``{operation_id: (payload, event_id)}`` from one pass over the export."""
    index=OperationIndex()
    for row in rows:
        if record_json.selected(row, types=['event']) and row.get('malformed'):
            raise ValueError('Event row %s cannot be parsed: %s; operator must reconcile or repair the event'
                             % (row.get('id') or 'unknown', row.get('error') or 'malformed'))
    for event in classified_events(rows):
        if event['payload'] and event.get('void_reason'):
            index.blocked[event['payload']['operation_id']] = event['void_reason']
            continue
        if event and event['payload'] and event['payload']['operation_id'] not in index:
            index[event['payload']['operation_id']]=(event['payload'],event['id'])
    return index


def unreadable_events(rows):
    return [r for r in rows if isinstance(r,dict) and r.get('malformed')
            and record_json.selected(r,types=['event'])]


def read_event_rows(run, *, rows=None):
    """Classify the export, including unreadable rows, then apply live host journals."""
    if rows is None:
        rows=record_json.loads_rows(run(['export','--all']))
    try:
        return host_snapshot(record_json.classify(rows,run,types=['event']), run=run)
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        raise ValueError('Lifecycle event membership cannot be read: %s; operator must reconcile or repair the event index'
                         % error) from None


def _row_belongs_to(row,task):
    """Is ``row`` one of ``task``'s OWN records: its native row or one of its events?

    A bounded read also carries the named defect task's row(s) and whatever the
    operation-id substring matched, and a full export carries every task. Only a
    row whose id IS the task, or whose parent-child dependency names it, is
    evidence about THIS task's view (kittrial-5bb.289 item 4b).
    """
    if not isinstance(row,dict):
        return False
    if row.get('id')==task:
        return True
    return any(isinstance(dep,dict) and dep.get('type')=='parent-child'
               and dep.get('depends_on_id')==task for dep in row.get('dependencies') or [])


def _recorded_stamps(row):
    """The times one row carries: its own ``created_at`` and its own comments'."""
    stamp=row.get('created_at')
    if isinstance(stamp,str) and stamp.strip():
        yield stamp
    for comment in row.get('comments') or []:
        if not isinstance(comment,dict):
            continue
        stamp=comment.get('created_at')
        if isinstance(stamp,str) and stamp.strip():
            yield stamp


def newest_record_time(rows,task=None):
    """The newest ``created_at`` among the records a comparison was made from.

    An operator reads this as "the view this write was judged against knows
    records up to T": a scope written after T cannot be in that view, which is
    how a lagging export or a later scope write becomes visible instead of
    hiding behind one fixed sentence (kittrial-5bb.289 item 1). ``None`` when no
    row carries a time; the caller prints it as unknown rather than inventing one.

    Given ``task``, only that task's OWN row, its own events and their comments
    count. A row that merely matched the operation-id substring, or the named
    defect task, records another task's work and must not become this task's view
    time (kittrial-5bb.289 item 4b).
    """
    stamps=[]
    for row in rows:
        if not isinstance(row,dict):
            continue
        if task is not None and not _row_belongs_to(row,task):
            continue
        stamps.extend(_recorded_stamps(row))
    # Native RFC3339 UTC stamps in one format sort as text; the newest is last.
    return max(stamps) if stamps else None


def scope_fields(scope):
    """One line naming a scope's exact four fields, for an operator-facing refusal.

    Each value is JSON-escaped, so a free-text ``release_id`` or ``environment``
    cannot forge a second line or smuggle a control character into the refusal.
    ``None`` (no trusted current scope) is named as such, never rendered as an
    empty object an operator could mistake for a real scope.
    """
    if not isinstance(scope,dict):
        return 'none recorded'
    return '{'+', '.join('%s: %s'%(key,json.dumps(scope.get(key),ensure_ascii=False))
                         for key in SCOPE_ORDER)+'}'


def _native_array_rows(run,argv,what):
    """One bounded native read, decoded as a JSON array; a failure is labelled."""
    try:
        text=run(argv)
        return record_json.loads_array_rows(text or '[]')
    except (ValueError,OSError,RecursionError,subprocess.SubprocessError) as error:
        raise ValueError('%s cannot be read: %s' % (what,error)) from None


def read_task_rows(run,task,operation_id=None,defect_task=None):
    """A LIVE bounded view of one task: its row, its own events and its receipts.

    A single-fact write compares against this instead of a full ``export --all``
    (kittrial-5bb.289 item 2): one ``show`` of the task (with comments, so a host
    correction that binds one of its events is consulted), one ``list --parent``
    of its child events, one ``show`` of the named defect task when there is one,
    and one ``list --desc-contains`` of the events that carry this operation id
    (any task, so the reuse and void guards still see a conflicting receipt). The
    cost follows the task, not the project.

    A runner that cannot answer these reads raises; it is never silently given a
    weaker check. ``apply_native`` decides which runners may take this path.
    """
    rows=[]
    # The child events first: a runner that cannot serve this read fails here with
    # its own labelled error rather than being mistaken for a missing task.
    rows.extend(_native_array_rows(
        run,['list','--all','--parent',task,'--limit','0','--json'],
        "the lifecycle events of %s"%task))
    # One show per task: a missing defect task must not hide the task's own row
    # (the two absences are refused separately by ``_apply_fact``).
    for name in dict.fromkeys([task] if defect_task in (None,task) else [task,defect_task]):
        try:
            rows.extend(_native_array_rows(
                run,['show',name,'--json','--include-comments'],'the task row %s'%name))
        except ValueError:
            # bd answers a ``show`` of an unknown id with a failure (measured,
            # kittrial-5bb.185). The row is simply absent then and the caller
            # refuses with its unknown-task sentence; no weaker check runs.
            pass
    if operation_id:
        rows.extend(_native_array_rows(
            run,['list','--all','--desc-contains',operation_id,'--limit','0','--json'],
            'the receipts of operation %s'%operation_id))
    seen=set();unique=[]
    for row in rows:
        if not isinstance(row,dict):
            continue
        identity=row.get('id')
        if isinstance(identity,str):
            if identity in seen:
                continue
            seen.add(identity)
        unique.append(row)
    return unique


def read_task_view(run,task,operation_id=None,defect_task=None):
    """The bounded live view in the shape the readers take (one task's rows)."""
    rows=read_task_rows(run,task,operation_id=operation_id,defect_task=defect_task)
    try:
        return host_snapshot(record_json.classify(rows,run,types=['event']), run=run)
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        raise ValueError('The lifecycle view of %s cannot be read: %s; a fresh view is needed '
                         'before recording facts'%(task,error)) from None


def _apply_fact(payload,actor,rows,run,current_scope,op_index,issues,recorded=None):
    """One native fact write against an already-read export (``rows``).

    Identical to the single-fact path: an exact operation-ID retry reconciles, a
    reused ID with different content is refused, the task must exist, a non-scope
    fact needs the matching current scope, and the task's native label is moved
    through an intermediate value when it already shows the target. The passed
    ``rows``/``op_index``/``issues`` view is updated after a committed write so a
    release batch never pays for a second full export.

    ``recorded`` is the set of scope tokens already recorded for the task. A fact
    whose scope is one of them is accepted even when it is not the task's CURRENT
    scope, so evidence for an older release can be recorded without moving what is
    live (rev2 item 3). A scope that was never recorded is still refused.
    """
    from lifecycle_voids import Snapshot
    correction=rows.lifecycle_corrections if isinstance(rows,Snapshot) else {}
    if correction.get('global_reason'):
        raise ValueError('Lifecycle correction family is damaged or its restore is incomplete ('
                         +correction['global_reason']+'); an operator repairs the family before recording facts')
    prior=op_index.get(payload['operation_id'])
    if payload['operation_id'] in getattr(op_index, 'blocked', {}):
        raise ValueError('Lifecycle operation names an event that reads unknown ('
                         + op_index.blocked[payload['operation_id']] + '); operator reconciliation required')
    if prior is not None:
        if prior[0]!=payload:raise ValueError('operation ID already used for different content')
        return {'event_id':prior[1],'reconciled':True}
    issue=issues.get(payload['task'])
    if issue is None:
        bad=next((r for r in rows if isinstance(r,dict) and r.get('id')==payload['task'] and r.get('malformed')),None)
        if bad:raise ValueError('Task %s is malformed: %s' % (payload['task'], bad.get('error') or 'cannot parse row'))
        raise ValueError('unknown lifecycle task or event is not a task')
    if issue.get('issue_type')=='event':raise ValueError('unknown lifecycle task or event is not a task')
    if payload['dimension']==ENABLED and payload.get('defect_task') is not None:
        fix=issues.get(payload['defect_task'])
        if fix is None:
            bad_fix=next((r for r in rows if isinstance(r,dict) and r.get('id')==payload['defect_task'] and r.get('malformed')),None)
            if bad_fix:raise ValueError('Task %s is malformed: %s' % (payload['defect_task'], bad_fix.get('error') or 'cannot parse row'))
            raise ValueError('unknown defect_task: '+payload['defect_task'])
        if fix.get('issue_type')=='event':
            raise ValueError('unknown defect_task: '+payload['defect_task'])
    if payload['dimension']!='lifecycle-scope' and current_scope!=payload['scope']:
        if recorded is None or content_hash(payload['scope']) not in recorded:
            # Name what was compared and how old the view is (kittrial-5bb.289
            # item 1). Without the two scopes and the newest record time an
            # operator cannot tell a lagging view from a scope that moved, and a
            # fact stays unrecorded behind one fixed sentence.
            seen=newest_record_time(rows,payload['task'])
            raise ValueError(
                'set matching lifecycle scope before recording facts: the task\'s current scope is '
                +scope_fields(current_scope)+', the payload names '+scope_fields(payload['scope'])
                +', and the newest record in the view compared is '+(seen if seen else 'unknown')
                +'; re-read the current scope and retry with it')
    dim,value=payload['dimension'],payload['value']
    if dim+':'+value in (issue.get('labels') or []):
        intermediate='pending' if value!='pending' else 'unknown'
        reason='Lifecycle update in progress; retry the same operation if interrupted.'
        run(['set-state',payload['task'],dim+'='+intermediate,'--reason',reason,'--json'])
        issue['labels']=[x for x in (issue.get('labels') or []) if not x.startswith(dim+':')]+[dim+':'+intermediate]
    reason=PREFIX+canonical_bytes(payload).decode()
    result=json.loads(run(['set-state',payload['task'],dim+'='+value,'--reason',reason,'--json']))
    event_id=result.get('event_id')
    if not event_id:raise ValueError('native write returned no evidence event; inspect and reconcile')
    issue['labels']=[x for x in (issue.get('labels') or []) if not x.startswith(dim+':')]+[dim+':'+value]
    rows.append(_native_event_row(event_id,payload['task'],dim,value,reason,actor))
    op_index[payload['operation_id']]=(payload,event_id)
    return result


def _not_integrated_sentence(task,target,scopes,rows):
    """Why a release target is refused as not integrated, naming what was compared.

    The request's two commits, the integrated scopes the view records for the task
    (at most three) and the newest record time of the view, so a lagging client
    file and a really different integration read differently (kittrial-5bb.313).
    The text is built from the task's own recorded scopes, in the view the writer
    reads under the lock; nothing here is reachable before the release authority.
    """
    recorded=[c['scope'] for c in scopes if (c.get('integrated') or {}).get('value')=='passed']
    seen=newest_record_time(rows,task)
    return ('release target is not integrated at that commit: %s; the request names source %s and '
            'integration %s, the integrated scopes recorded for it are %s, and the newest record in the '
            'view compared is %s; get a fresh read and retry'
            %(task,json.dumps(target['source_commit']),json.dumps(target['integration_commit']),
              '; '.join(scope_fields(scope) for scope in recorded[:3]) if recorded else 'none',
              seen if seen else 'unknown'))


def _not_live_sentence(task,bound,live_scope,live_value,environment,rows):
    """Why a verification binding is refused: the scope it named against the live one."""
    live=scope_fields(live_scope['scope']) if live_scope is not None and live_value in ('live','deployed') else None
    seen=newest_record_time(rows,task)
    return ('verification target is no longer live: %s was bound to %s, %s, and the newest record in the '
            'view compared is %s; get a fresh export'
            %(task,scope_fields(bound),
              'the live scope in %s is %s'%(json.dumps(environment),live) if live
              else 'nothing is live in %s'%json.dumps(environment),
              seen if seen else 'unknown'))


LIVE_SHOW_CHUNK=40


def read_live_rows(call,chunk=LIVE_SHOW_CHUNK):
    """The project's rows as the planners take them, from the endpoint's EXISTING bd reads.

    One ``list --all --limit 0 --json`` (every task and lifecycle event, with the
    labels a task carries), then ``show IDS --json --include-comments`` for the rows
    that have comments, so a correction, a hold or a revert recorded as a comment is
    seen exactly as ``export --all`` shows it (kittrial-5bb.313). Both verbs are in
    the endpoint's ``ALLOWED`` set for every contributor: this reads nothing a caller
    cannot read today and adds no read action. A row that disappears between the two
    reads, or a read that fails, raises: a plan is never made from a partial view.
    """
    rows=_native_array_rows(call,['list','--all','--limit','0','--json'],'the project task list')
    index={}
    for position,row in enumerate(rows):
        if isinstance(row,dict) and isinstance(row.get('id'),str):index[row['id']]=position
    wanted=[row['id'] for row in rows if isinstance(row,dict) and isinstance(row.get('id'),str)
            and (row.get('comment_count') or 0)>0]
    for start in range(0,len(wanted),max(1,chunk)):
        names=wanted[start:start+max(1,chunk)]
        shown=_native_array_rows(call,['show',*names,'--json','--include-comments'],
                                 'the comments of %s'%', '.join(names[:3]))
        got={row.get('id'):row for row in shown if isinstance(row,dict)}
        missing=[name for name in names if name not in got]
        if missing:
            raise ValueError('the project changed while it was read (%s is gone); read again'%missing[0])
        for name in names:rows[index[name]]=got[name]
    return rows


def _release_plan(rows,payload,operators=None,journal=None):
    """Resolve and verify the complete target write plan without writes.

    Every target must have passing integration evidence at the named source and
    integration commits. An optional client verify_scope must still be the live
    recorded deployment. Historical explicit verification keeps its evidence
    contract without moving the current scope; a superseded deployment instead
    receives a new live fact before verification. Target positives are planned
    after any negative scope writes for the same task.
    """
    issues={row['id']:row for row in rows if row.get('issue_type')!='event' and not row.get('malformed')}
    facts={state['id']:state for state in project_facts(rows)}
    evidence={entry['id']:entry for entry in
              scoped_evidence(rows,('integrated','deployed','live-verified',LIVE))}
    reverted=reverted_integrations(rows,operators,journal)
    selected=[];plans={}
    for target in sorted(payload['targets'],key=lambda t:t['task']):
        task=target['task']
        if issues.get(task) is None:
            bad=next((r for r in rows if isinstance(r,dict) and r.get('id')==task and r.get('malformed')),None)
            if bad:raise ValueError('Task %s is malformed: %s' % (task, bad.get('error') or 'cannot parse row'))
            raise ValueError('unknown release target: '+task)
        scopes=evidence.get(task,{}).get('scopes',[])
        match=next((c for c in scopes
                    if (c.get('integrated') or {}).get('value')=='passed'
                    and c['scope']['integration_commit']==target['integration_commit']
                    and c['scope']['source_commit']==target['source_commit']),None)
        if match is None:raise ValueError(_not_integrated_sentence(task,target,scopes,rows))
        if (task,target['integration_commit'].lower()) in reverted:
            raise ValueError('release target integration commit was reverted by an operator revert record: '+task)
        release_scope=dict(match['scope'])
        release_scope['release_id']=payload['scope']['release_id']
        release_scope['environment']=payload['scope']['environment']
        live_scope,live_value=environment_liveness(scopes,release_scope['environment'])
        def same_release(candidate):
            return ((candidate['scope'].get('environment') or '')==release_scope['environment']
                    and (candidate['scope'].get('release_id') or '')==release_scope['release_id']
                    and candidate['scope']['integration_commit']==target['integration_commit']
                    and candidate['scope']['source_commit']==target['source_commit'])
        current_scope=facts[task]['scope']
        at_current=current_scope==release_scope
        already=next((c for c in scopes if (c.get('deployed') or {}).get('value')=='passed'
                      and same_release(c)),None)
        verified=next((c for c in scopes if (c.get('live-verified') or {}).get('value')=='passed'
                       and same_release(c)),None)
        is_live=live_value in ('live','deployed') and live_scope['scope']==release_scope
        if any(item['task']==task for item in payload.get('supersede_scopes') or []):is_live=False
        common=dict(schema_version=1,task=task,scope=release_scope,evidence=list(payload['evidence']),
                    provenance=payload['provenance'],actor=payload['actor'])
        # Already deployed here and only the verification is owed: record that
        # evidence against the scope that really carries the deployment and touch
        # nothing else (rev4 item 3 (3)). The release scope is used only when no
        # recorded scope of this task carries this exact deployment, so a task
        # deployed at an earlier release and verified from a later one no longer has
        # its `live-verified` fact filed under the later release.
        verify_only=(already is not None and payload['live_verified'] and not payload.get('rollback')
                     and live_value in ('live','deployed') and not scope_is_superseded(already))
        # The client explicitly binds an incremental verification to the currently
        # live recorded scope. A direct target with no binding retains the historical
        # release contract; it is never silently redirected to a different release.
        if 'verify_scope' in target:
            if live_value not in ('live','deployed') or live_scope['scope']!=target['verify_scope']:
                raise ValueError(_not_live_sentence(task,target['verify_scope'],live_scope,live_value,
                                                    release_scope['environment'],rows))
            if (live_scope.get('deployed') or {}).get('value')!='passed':
                raise ValueError('verification target has no passed deployment')
            release_scope=dict(live_scope['scope']);common['scope']=release_scope
            already=live_scope
            verified=live_scope if (live_scope.get('live-verified') or {}).get('value')=='passed' else None
            is_live=True;verify_only=True
        fact_scope=release_scope
        if verify_only:
            exact_deployed=next((c for c in scopes if (c.get('deployed') or {}).get('value')=='passed'
                                 and c['scope']==release_scope),None)
            fact_scope=(exact_deployed or already or {}).get('scope') or release_scope
        plan=[]
        if verify_only:
            if verified is None:
                plan.append((fact_scope,dict(common,operation_id=derived_id(payload['operation_id'],'verified',task),
                                             dimension='live-verified',value='passed')))
        else:
            if not at_current:
                plan.append((None,dict(common,operation_id=derived_id(payload['operation_id'],'scope',task),
                                       dimension='lifecycle-scope',value=content_hash(release_scope))))
            if not (at_current and already is not None):
                deployed=dict(common,operation_id=derived_id(payload['operation_id'],'deployed',task),
                              dimension='deployed',value='passed')
                if 'note' in target:deployed['note']=target['note']
                plan.append((release_scope,deployed))
            if not is_live:
                plan.append((release_scope,dict(common,operation_id=derived_id(payload['operation_id'],'live',task),
                                                dimension=LIVE,value='live')))
            if payload['live_verified'] and verified is None:
                plan.append((release_scope,dict(common,operation_id=derived_id(payload['operation_id'],'verified',task),
                                                dimension='live-verified',value='passed')))
        selected.append({'target':target,'release_scope':release_scope,'already':already,
                         'verified':verified,'verify_only':verify_only})
        plans[task]=plan
    return selected,plans,issues,evidence


def _supersede_plan(rows,payload,issues=None,evidence=None):
    """Read-only: the ``live=superseded`` write for every task a release drops.

    ``payload['supersede']`` names tasks the client resolved as no longer live in
    the payload's environment. Each must exist, must not be a target of the same
    release, and must be live there according to THAT ENVIRONMENT'S scope history
    (``environment_liveness``, rev3 item 1) - not according to the task's single
    newest scope, so a task deployed to production and then to staging can still be
    superseded in production. The fact is written under the environment's live
    scope, which may be older than the task's current scope; a task already recorded
    ``superseded`` there is a no-op, so an exact retry reconciles. Returns a list of
    ``(task,planned_payload)``; evidence events are untouched.
    """
    if issues is None:
        issues={row['id']:row for row in rows if row.get('issue_type')!='event' and not row.get('malformed')}
    if evidence is None:
        evidence={entry['id']:entry for entry in
                  scoped_evidence(rows,('integrated','deployed','live-verified',LIVE))}
    environment=payload['scope']['environment']
    target_tasks={target['task'] for target in payload.get('targets') or []}
    planned=[]
    for task in sorted(payload.get('supersede') or []):
        issue=issues.get(task)
        if issue is None:
            bad=next((r for r in rows if isinstance(r,dict) and r.get('id')==task and r.get('malformed')),None)
            if bad:raise ValueError('Task %s is malformed: %s' % (task, bad.get('error') or 'cannot parse row'))
            raise ValueError('unknown release supersede task: '+task)
        if issue.get('issue_type')=='event':
            raise ValueError('unknown release supersede task: '+task)
        if task in target_tasks:
            raise ValueError('a task cannot be both a release target and superseded: '+task)
        live_scope,live_value=environment_liveness(evidence.get(task,{}).get('scopes',[]),environment)
        if live_value==LIVE_SUPERSEDED:
            continue
        if live_scope is None:
            raise ValueError('release supersede task is not deployed in %s: %s'%(environment,task))
        planned.append((task,dict(schema_version=1,task=task,scope=live_scope['scope'],
                                  evidence=list(payload['evidence']),provenance=payload['provenance'],
                                  actor=payload['actor'],
                                  operation_id=derived_id(payload['operation_id'],'superseded',task),
                                  dimension=LIVE,value=LIVE_SUPERSEDED)))
    return planned


def derived_scope_id(operation_id,task,scope):
    """A deterministic per-(task, scope) operation ID, so an exact retry reconciles.

    A rollback may move the same task past more than one recorded deployment, so the
    scope-level supersede needs an ID that names the SCOPE as well as the task.
    """
    token=operation_id+'/superseded-scope/'+task+'/'+content_hash(scope)[:24]
    if len(token)<=161:return token
    return operation_id+'/superseded-scope/'+content_hash({'task':task,'scope':scope})[:32]


def _supersede_scope_plan(rows,payload,issues=None,evidence=None):
    """Read-only: the ``live=superseded`` write for every scope a run moves past.

    ``payload['supersede_scopes']`` names recorded SCOPES (rev4 item 2). Each entry's
    task must exist, the scope must be a scope that task already has recorded IN THE
    PAYLOAD'S ENVIRONMENT (``_apply_fact`` accepts a fact under any recorded scope of
    the task), and it must be a real deployment there: ``deployed=passed``. The
    environment check runs twice - the payload shape, and the recorded scope - because
    a rollback in one environment must never touch another's row. A scope already
    recorded ``superseded`` is a no-op, so an exact retry reconciles. Unlike the
    task-level ``supersede``, a TARGET may be named here: the rollback re-lives the
    task at R while marking the newer deployment it moves past. Returns a list of
    ``(task,planned_payload)``; evidence events are untouched.
    """
    if issues is None:
        issues={row['id']:row for row in rows if row.get('issue_type')!='event' and not row.get('malformed')}
    if evidence is None:
        evidence={entry['id']:entry for entry in
                  scoped_evidence(rows,('integrated','deployed','live-verified',LIVE))}
    environment=payload['scope']['environment']
    planned=[]
    for item in payload.get('supersede_scopes') or []:
        task=item['task'];wanted=item['scope']
        issue=issues.get(task)
        if issue is None:
            bad=next((r for r in rows if isinstance(r,dict) and r.get('id')==task and r.get('malformed')),None)
            if bad:raise ValueError('Task %s is malformed: %s' % (task, bad.get('error') or 'cannot parse row'))
            raise ValueError('unknown release supersede scope task: '+task)
        if issue.get('issue_type')=='event':
            raise ValueError('unknown release supersede scope task: '+task)
        recorded=next((c for c in evidence.get(task,{}).get('scopes',[]) if c['scope']==wanted),None)
        if recorded is None:
            raise ValueError('release supersede scope is not a recorded scope of %s: %s/%s'
                             %(task,wanted.get('release_id') or 'unknown',wanted.get('integration_commit') or ''))
        if (recorded['scope'].get('environment') or '')!=environment:
            raise ValueError('release supersede scope is not in environment %s: %s'%(environment,task))
        if (recorded.get('deployed') or {}).get('value')!='passed':
            raise ValueError('release supersede scope is not a deployment of %s: %s'%(task,environment))
        if (recorded.get(LIVE) or {}).get('value')==LIVE_SUPERSEDED:continue
        planned.append((task,dict(schema_version=1,task=task,scope=dict(recorded['scope']),
                                  evidence=list(payload['evidence']),provenance=payload['provenance'],
                                  actor=payload['actor'],
                                  operation_id=derived_scope_id(payload['operation_id'],task,recorded['scope']),
                                  dimension=LIVE,value=LIVE_SUPERSEDED)))
    return planned


def _check_release_identity(payload,op_index):
    """Bind reused release IDs to their original release/environment before writes."""
    prefix=payload['operation_id']+'/'
    for operation,(prior,_event) in op_index.items():
        if not operation.startswith(prefix):continue
        if prior['dimension'] not in ('lifecycle-scope','deployed'):continue
        if any(prior['scope'][key]!=payload['scope'][key] for key in ('release_id','environment')):
            raise ValueError('operation ID already used for different content (release/environment); a new operation ID is needed: '+payload['operation_id'])


def _check_release_operations(plans,negative,op_index,evidence,operation_id):
    """Check every receipt before writing, including historical liveness retries.

    ``operation_id`` is the OPERATOR's base id from the request payload. Every
    derived per-task id is reported as that base id, because the derived id is
    not something the operator wrote or can choose (kittrial-5bb.119 added point
    4). An exact retry whose recorded state is still current is accepted, so an
    interrupted run completes by retrying the same export with the same id.
    """
    identities={}
    for planned in [p for plan in plans.values() for _,p in plan]+[p for _,p in negative]:
        if planned['operation_id'] in getattr(op_index, 'blocked', {}):
            raise ValueError('Release operation names a voided or mismatched lifecycle event; '
                             'operator reconciliation required for operation ' + operation_id)
        earlier=identities.setdefault(planned['operation_id'],planned)
        if earlier!=planned:raise ValueError('operation ID already used for different content in the same plan; a new operation ID is needed: '+operation_id)
        prior=op_index.get(planned['operation_id'])
        if prior is None:continue
        if prior[0]!=planned:
            raise ValueError('operation ID already used for different content; a new operation ID is needed: '+operation_id)
        if planned['dimension']!=LIVE:continue
        current,value=environment_liveness(evidence.get(planned['task'],{}).get('scopes',[]),
                                           planned['scope']['environment'])
        effective=(current is not None and current['scope']==planned['scope'] and value==planned['value'])
        if planned['value']=='live' and any(p['task']==planned['task'] for _,p in negative):effective=False
        if not effective:
            raise ValueError('operation ID was already used for a state that has since changed; a new operation ID is needed: '+operation_id)


def apply_release(payload,actor,run,operators=None,journal=None,lifecycle_authors=False,owners=None):
    """Preflight one release against one native export, then apply its facts.

    Validate all target/supersede identities, integrations, scopes and derived
    operation receipts before the first write. Historical liveness receipts whose
    state changed are refused with a new-ID instruction. Negative facts are written
    first, then target scopes/deployed/live facts and optional verification. All
    native facts keep the old payload shape; verify_scope exists only on requests.
    Git membership is decided in the client's checkout; the endpoint rechecks
    integration evidence, the live verification binding, and recorded scopes.
    Retries of interrupted native writes reconcile still-current facts. A backend
    failure may leave partial writes, so callers take a fresh export before retry.
    """
    validate_release_payload(payload,require_targets=not (payload.get('rollback')
                                                          or payload.get('supersede')
                                                          or payload.get('supersede_scopes')))
    # A release that covers no new target must at least be a STATED move: a rollback,
    # a task-level supersede, or the scope-level list a rollback uses to move past a
    # task's own newer deployment (rev4 item 2). Nothing else may write a release that
    # covers and moves nothing at all.
    if not payload.get('targets') and not (payload.get('rollback') or payload.get('supersede')
                                           or payload.get('supersede_scopes')):
        raise ValueError('a release needs at least one integrated target')
    if payload['actor']!=actor:raise ValueError('payload actor must match request actor')
    # A release deploy writes `deployed`/`live-verified`/`live`/scope facts for every
    # target at once, so slices 6 and 7 judge it as one operator-only fact, before
    # the first write (kittrial-5bb.197; the decision on kittrial-5bb.106).
    lifecycle_authors_rule(RELEASE,actor,None,operators,owners,
                           enforce=lifecycle_authors,
                           subject=payload['scope'].get('release_id') or None)
    rows=read_event_rows(run)
    # A release that explicitly NAMES a held task is refused with the hold's own sentence
    # (kittrial-5bb.10 item 4), before any plan or write: a held contribution is not
    # integration-ready, so a caller cannot release it by naming it. The selection already
    # skipped it; this is the explicit refusal.
    held=held_tasks(rows,operators,journal)
    named=set()
    for target in payload.get('targets') or []:
        if isinstance(target,str):named.add(target)
        elif isinstance(target,dict) and isinstance(target.get('task'),str):named.add(target['task'])
    for task in payload.get('supersede') or []:
        if isinstance(task,str):named.add(task)
    for item in payload.get('supersede_scopes') or []:
        if isinstance(item,dict) and isinstance(item.get('task'),str):named.add(item['task'])
    refused=sorted(task for task in named if task in held)
    if refused:
        raise ValueError('Refusing a release that names %s: %s. A held contribution is not integration-ready; '
                         'the hold must be released (or a corrected attestation recorded) first.'
                         %(', '.join(refused[:5]),'; '.join('%s: %s'%(task,held[task]) for task in refused[:5])))
    # kittrial-5bb.297, fail closed: naming a task whose chain cannot be read is refused
    # the same way - a hold it may carry cannot be seen, so it is not integration-ready.
    issues={row.get('id'):row for row in rows if isinstance(row,dict)}
    unreadable_named={}
    for task in named:
        reason=unreadable_hold_chain(issues.get(task),operators,journal)
        if reason is not None:unreadable_named[task]=reason
    if unreadable_named:
        raise ValueError('Refusing a release that names %s: %s.'
                         %(', '.join(sorted(unreadable_named)[:5]),
                           '; '.join('%s: %s'%(task,unreadable_named[task])
                                     for task in sorted(unreadable_named)[:5])))
    if payload.get('rollback'):require_rollback_target_deployed(rows,payload['scope'])
    selected,plans,issues,evidence=_release_plan(rows,payload,operators,journal)
    superseded=_supersede_plan(rows,payload,issues,evidence)
    superseded_scopes=_supersede_scope_plan(rows,payload,issues,evidence)
    current=current_contribution_commits(rows)
    op_index=_operation_index(rows)
    _check_release_identity(payload,op_index)
    _check_release_operations(plans,superseded+superseded_scopes,op_index,evidence,payload['operation_id'])
    # Scope tokens already recorded for a task, so a verify-only fact under the
    # release's older scope, and a per-environment supersede under the environment's
    # live scope, are accepted without moving the task's current scope (item 3,
    # rev3 item 1). The SINGLE-fact path deliberately does not get this relaxation.
    recorded=recorded_scope_tokens(rows)
    supersede_results=[]
    for task,planned in superseded:
        result=_apply_fact(planned,actor,rows,run,planned['scope'],op_index,issues,
                           recorded=recorded.get(task))
        supersede_results.append({'task':task,'live':result.get('event_id'),
                                  'scope':dict(planned['scope']),
                                  'reconciled':bool(result.get('reconciled'))})
    superseded_scope_results=[]
    for task,planned in superseded_scopes:
        result=_apply_fact(planned,actor,rows,run,planned['scope'],op_index,issues,
                           recorded=recorded.get(task))
        superseded_scope_results.append({'task':task,'live':result.get('event_id'),
                                         'scope':dict(planned['scope']),
                                         'reconciled':bool(result.get('reconciled'))})
    results=[]
    for entry in selected:
        target=entry['target'];release_scope=entry['release_scope']
        task=target['task'];plan=plans[task]
        recorded_row={'task':task,'scope_recorded':False,'deployed':None,'live':None,'live_verified':None,
                      'reconciled':not plan,'already_deployed':entry['already'] is not None,
                      'verify_only':entry['verify_only'],
                      'delivery':{'release_id':release_scope['release_id'],
                                  'environment':release_scope['environment'],
                                  'source_commit':release_scope['source_commit'],
                                  'integration_commit':release_scope['integration_commit']}}
        for fact_scope,planned in plan:
            result=_apply_fact(planned,actor,rows,run,fact_scope,op_index,issues,
                               recorded=recorded.get(task))
            if planned['dimension']=='lifecycle-scope':
                recorded_row['scope_recorded']=True
            elif planned['dimension']=='deployed':
                recorded_row['deployed']=result['event_id']
            elif planned['dimension']==LIVE:
                recorded_row['live']=result['event_id']
            elif planned['dimension']=='live-verified':
                recorded_row['live_verified']=result['event_id']
            recorded_row['reconciled']=recorded_row['reconciled'] or bool(result.get('reconciled'))
        current_commit=current.get(task)
        if current_commit and current_commit.lower()!=release_scope['source_commit'].lower():
            recorded_row['flag']='delivery-not-current'
            recorded_row['current_contribution']=current_commit
            recorded_row['flag_reason']=('the deployed fact is for delivery %s but the task\'s current contribution is %s'
                                         %(release_scope['source_commit'],current_commit))
        results.append(recorded_row)
    return {'operation_id':payload['operation_id'],'release_id':payload['scope']['release_id'],
            'environment':payload['scope']['environment'],'targets':results,
            'rollback':bool(payload.get('rollback')),
            'superseded':supersede_results,
            'superseded_scopes':superseded_scope_results,
            'reader_note':SCOPE_ROLL_NOTE,
            'ancestry_note':('Ancestry/membership in the release is checked by git in the caller\'s checkout '
                             '(lifecycle.py release --repo); this endpoint re-verifies only that each target is '
                             'integrated at the commits named, in its own export.')}


def validate_query_payload(p):
    """A read-only release pre-flight: the release shape, no writes.

    The client sends it so the endpoint, which always has the host journal and the
    operator allowlist, answers which integrations are reverted (item 5). Exactly
    the release field set, so it can never carry an unknown field into a write path.
    """
    if not isinstance(p,dict) or set(p)!=RELEASE_FIELDS:raise ValueError('invalid release query payload')
    if type(p['schema_version']) is not int or p['schema_version']!=1:raise ValueError('invalid release query payload')
    for key in ('operation_id','actor'):
        if not isinstance(p[key],str) or not LABEL.fullmatch(p[key]) or len(p[key])>RELEASE_OPERATION_MAX:raise ValueError('invalid '+key)
    if p['dimension']!=RELEASE_QUERY:raise ValueError('invalid lifecycle dimension')
    validate_scope(p['scope'])
    if not p['scope']['environment'].strip():raise ValueError('a release query needs an environment')
    return p


def release_query(payload,actor,run,operators=None,journal=None,operator_history=None):
    """Read-only endpoint answer for the release pre-flight (rev2 item 5).

    Returns the host-issued reverted ``(task, integration_commit)`` set - the same
    reader ``review`` uses - and the recorded live releases for the environment.
    Writes nothing and touches no journal.

    ``live_releases`` is decided PER TASK PER ENVIRONMENT from the scope history
    (rev3 item 3.5): the previous reader looked only at each task's newest live
    scope and gave up when that scope was in another environment, so an environment
    that had live tasks reported none. A pre-liveness ``deployed=passed`` scope is
    reported too, under the value it really is, so an upgraded kit does not invent a
    ``live`` fact that was never written. That legacy branch is reachable only when
    the scope read asks for ``deployed`` as well as ``LIVE`` (rev4 item 3 (1)): the
    previous call asked for the live dimension alone, so the documented branch could
    never fire and no test could tell.
    """
    validate_query_payload(payload)
    if payload['actor']!=actor:raise ValueError('payload actor must match request actor')
    rows=read_event_rows(run)
    environment=payload['scope']['environment']
    reverted=sorted(reverted_integrations(rows,operators,journal))
    live=[]
    seen=set()
    for entry in scoped_evidence(rows,(LIVE,'deployed')):
        task=entry['id']
        scope,value=environment_liveness(entry['scopes'],environment)
        if scope is None or value not in ('live','deployed'):continue
        # One row PER TASK and environment (rev4): two tasks live at the same release
        # and integration commit are two live rows, so the key names the task as well.
        key=(task,scope['scope'].get('release_id') or '',scope['scope'].get('integration_commit') or '')
        if key in seen:continue
        seen.add(key)
        live.append({'task':task,'release_id':key[1],'integration_commit':key[2],'liveness':value})
    result={'schema_version':1,'dimension':RELEASE_QUERY,'query':True,
            'environment':environment,
            'reverted':[{'task':task,'integration_commit':commit} for task,commit in reverted],
            'live_releases':live}
    from lifecycle_audit import review_void_report
    result.update(review_void_report(rows,operators,journal,operator_history=operator_history))
    return result


def require_unheld_fact(issue, dimension, task, operators=None, journal=None):
    """The native hold gate, also used before web approval checks and receipt replay.

    ``operators`` and ``journal`` are keyword arguments (as :func:`held_issue_sentence`
    takes them, kittrial-5bb.272 review item 1): the gate judges the hold through the
    SAME voids and revert journal the canonical readers use, so a voided release-hold
    reads held here too. Callers that HAVE the deployment's operators or the project's
    journal must pass them (never None where the caller holds them); a caller that has
    neither - or a read that must not depend on configuration - passes none and gets no
    voids applied.
    """
    if dimension in ('reviewed','integrated'):
        sentence=held_issue_sentence(issue,operators,journal)
        if sentence:
            raise ValueError('Refusing to record %s for %s: %s. A held contribution is not '
                             'integration-ready; the hold must be released (or a corrected attestation '
                             'recorded) first.'%(dimension,task,sentence))
        # kittrial-5bb.297, fail closed: a chain that exists but cannot be parsed may carry
        # a hold this read cannot see, so the fact is refused with the reason naming the
        # task and why. A task with no chain at all is not flagged.
        unreadable=unreadable_hold_chain(issue,operators,journal)
        if unreadable:
            raise ValueError('Refusing to record %s for %s: %s.'%(dimension,task,unreadable))


def apply_native(payload, actor, run, operators=None, journal=None, lifecycle_authors=False,
                 independent_approval=False, owners=None, operator_history=None,
                 ci_gate=run_evidence._NOT_PASSED, review_writes=run_evidence._NOT_PASSED):
    """Caller holds project lock; run(argv) invokes pinned bd and returns stdout.

    ``lifecycle_authors`` and ``independent_approval`` are the per-installation
    settings of slices 6 and 7 (``admin.coordinator_rules``, supplied by the endpoint
    from ``deployment.private.json``; absent/false is OFF), and ``owners`` is the
    project's actor -> principal map, or a callable returning it so the registry is
    read only when a rule needs it. While a setting is OFF the write is not refused
    and no warning is printed: all-off is byte-identical to main, and the read-only
    ``admin.py lifecycle-authors PROJECT`` report is the preview (kittrial-5bb.197
    review request 01a12894, item 4b). ``independent_approval`` adds the task's rule
    3: ``reviewed`` and ``integrated`` need the CURRENT contribution approved by a
    party other than its author and the task's assignee (part b).

    ``ci_gate`` is the project's gate as ``admin.ci_gate_config`` reads it, and ``review_writes``
    the installation's switch for new record shapes (kittrial-2lqz): a ``tested=passed`` fact is
    judged by ``run_evidence.check_tested``, whose files are the task files under ``journal``. A
    gate of None could not be read, and refuses. A caller that leaves them out writes as with the
    gate off, and may send no run evidence; every production caller passes both
    (tests/test_gate_callers_2lqz.py).
    """
    if isinstance(payload,dict) and payload.get('dimension')==RELEASE_QUERY:
        return release_query(payload,actor,run,operators,journal,operator_history)
    if isinstance(payload,dict) and payload.get('dimension')==RELEASE:
        return apply_release(payload,actor,run,operators,journal,
                             lifecycle_authors=lifecycle_authors,owners=owners)
    validate_payload(payload)
    if payload['actor']!=actor:raise ValueError('payload actor must match request actor')
    run_evidence.check_fact_fields(payload)
    if ci_gate is run_evidence._NOT_PASSED and run_evidence.fact_field(payload):
        raise run_evidence.RunEvidenceRefusal(run_evidence.fact_field(payload)+' is not accepted here: this writer '
                                              'passes no CI gate to judge it by')
    if getattr(run,'bounded_task_reads',False):
        # The endpoint's host runner can answer a bounded per-task read, so a
        # one-fact write compares against the task's LIVE rows instead of paying
        # for `export --all` (kittrial-5bb.289 item 2). The rows are the ones
        # `project_facts` needs, so an up-to-date view yields the same current
        # scope the export yields, and a real mismatch is still refused. A bare
        # callable - an offline tool or a synthetic test double - cannot answer
        # the bounded reads and keeps the full export's answer.
        rows=read_task_view(run,payload['task'],operation_id=payload['operation_id'],
                            defect_task=payload.get('defect_task'))
    else:
        rows=read_event_rows(run)
    issues={row['id']:row for row in rows if row.get('issue_type')!='event' and not row.get('malformed')}
    state=next((r for r in project_facts(rows) if r['id']==payload['task']),None)
    current_scope=state['scope'] if state else None
    # Slices 6 and 7: who may record THIS fact, judged before the write so a refusal
    # leaves nothing behind. The assignee comes from the native task row (the same
    # row `validate_payload`'s task identity resolves to), never from the payload,
    # and is compared exactly (item 3c).
    lifecycle_authors_rule(payload['dimension'],actor,(issues.get(payload['task']) or {}).get('assignee'),
                           operators,owners,enforce=lifecycle_authors,subject=payload['task'])
    # Part (b) (kittrial-5bb.197): `reviewed` and `integrated` need the CURRENT
    # contribution approved by another party. Judged before any write, from the same
    # review chain every reader uses, so an approval of an older contribution cannot
    # satisfy a newer one.
    if independent_approval and payload['dimension'] in ('reviewed','integrated'):
        issue=issues.get(payload['task'])
        if issue is not None:
            from review_workflow import require_independent_approval
            require_independent_approval(issue,payload['dimension'],payload['task'],
                                         operators=operators,owners=owners,journal=journal)
    # The hold gate (kittrial-5bb.10 item 4), through the shared projection: a held
    # contribution is not integration-ready, so `reviewed`/`integrated` are refused with
    # the hold's own sentence before any write, judged with the same voids and journal
    # every canonical reader uses (kittrial-5bb.272 review item 1).
    require_unheld_fact(issues.get(payload['task']), payload['dimension'], payload['task'],
                        operators=operators, journal=journal)
    # The run evidence of `tested=passed`, and the contribution it speaks of (kittrial-2lqz).
    # Not for an exact retry, an unknown task or a scope that is not current: _apply_fact
    # answers those, as before.
    op_index=_operation_index(rows);issue=issues.get(payload['task'])
    if (payload['operation_id'] not in op_index and payload['operation_id'] not in op_index.blocked
            and issue is not None and issue.get('issue_type')!='event' and current_scope==payload['scope']
            and (payload['dimension'],payload['value'])==('tested','passed')):
        run_evidence.require_fact_writes(payload,review_writes)
        # A chain judged with operators None takes them from the environment; no list names nobody (kittrial-x6yr).
        voiders=() if operators is None else operators
        run_evidence.check_tested(payload,ci_gate,lambda:run_evidence.review_chain(issue,voiders,journal),
                                  actor=actor,assignee=issue.get('assignee'),files=journal,task=payload['task'],
                                  operators=operators,owners=owners)
    # A SINGLE fact must name the task's CURRENT scope: a fact recorded under an
    # older, previously recorded scope is refused here with main's rule (rev3 item
    # 2). Only the release operation may write a fact under an already-recorded
    # older scope - a verify-only target or a per-environment supersede; see
    # apply_release and docs/OPERATIONAL_WORKFLOW.md.
    return _apply_fact(payload,actor,rows,run,current_scope,op_index,issues)


def recorded_scope_tokens(rows):
    """``{task: {scope token, ...}}`` for every recorded trusted scope.

    One pass over the export, shared by the single-fact and release paths so a fact
    may be recorded against any scope a task already has, not only its newest.
    """
    return {entry['id']:{content_hash(c['scope']) for c in entry['scopes'] if not c.get('scope_reason')}
            for entry in scoped_evidence(rows,())}


def host_snapshot(rows, run=None, project=None):
    """Attach a host family's context once to this request's native snapshot."""
    from lifecycle_voids import Snapshot, read_journal, snapshot
    project = project if project is not None else getattr(run, 'lifecycle_project', None)
    if project is None:
        return rows
    if getattr(rows, 'offline_corrections_consulted', None) is False:
        return rows              # a journal that did not bind this export is not authority
    if getattr(rows, 'web_lifecycle_mark_directory', None) == str(project):
        return rows
    cached = getattr(run, '_lifecycle_void_journal', None) if run is not None else None
    if cached is None or cached[0] != str(project):
        cached = (str(project), read_journal(project))
        if run is not None:
            try:
                run._lifecycle_void_journal = cached
            except (AttributeError, TypeError):
                pass
    corrected = rows if isinstance(rows, Snapshot) else snapshot(rows, journal=cached[1])
    import web_lifecycle_marks as marks
    marked = getattr(run, '_web_lifecycle_mark_journal', None) if run is not None else None
    if marked is None or marked[0] != str(project):
        marked = (str(project), marks.read_journal(project))
        if run is not None:
            try:run._web_lifecycle_mark_journal = marked
            except (AttributeError, TypeError):pass
    return marks.snapshot(corrected, project, marked[1])


def _declared_targets(raw):
    """The caller's optional subset: task names, or full targets to check."""
    names=[];identity={}
    for item in raw:
        if isinstance(item,str):
            one_line(item,'target');names.append(item);continue
        if not isinstance(item,dict):raise ValueError('invalid release target')
        task=item.get('task')
        if not isinstance(task,str) or not LABEL.fullmatch(task):raise ValueError('invalid release target task')
        names.append(task)
        identity[task]=(item.get('source_commit'),item.get('integration_commit'))
    return sorted(set(names)),identity


def _chunks(items,size):
    size=max(1,min(int(size),RELEASE_TARGETS_MAX))
    return [items[index:index+size] for index in range(0,len(items),size)]


def release_planned_writes(page,verify_only,live_verified):
    """Native fact writes the resolved page will cost (kittrial-5bb.119 item 4).

    A verify-only target (already deployed, only the verification is owed) costs
    ONE write. A new target costs THREE writes (scope, deployed, live) and FOUR
    with ``--live-verified`` (the extra live-verified fact). The count is what
    ``expected_seconds`` is computed from, so the estimate follows the writes
    instead of a fixed per-target figure.
    """
    verifying=set(verify_only)
    return sum(DRY_RUN_WRITES_VERIFY_ONLY if item['task'] in verifying else
               (DRY_RUN_WRITES_VERIFIED if live_verified else DRY_RUN_WRITES_PLAIN)
               for item in page)


def release_target_native_writes(task,verifying,live_verified,labels):
    """The native ``set-state`` processes ONE target will cost.

    ``_apply_fact`` pays one extra process for a fact whose target value the task
    already carries (it rewrites the label through ``pending`` first), so a plain
    first deployment is three processes for three facts, a verify-only target is
    one (two when a ``live-verified`` fact already passed somewhere), and a
    ``--live-verified`` target in a second environment of already-labelled tasks is
    six or seven for four facts (kittrial-5bb.139 item 2). ``labels`` maps a task
    id to its native labels read from the same export.
    """
    carrying=set(labels.get(task) or ())
    if task in verifying:
        return 1+(DRY_RUN_PENDING_REWRITE_EXTRA if 'live-verified:passed' in carrying else 0)
    # scope is always written for a selected target whose scope differs; the
    # other dimensions are each one process, plus one when the task already
    # carries the target value.
    total=1
    total+=1+(DRY_RUN_PENDING_REWRITE_EXTRA if 'deployed:passed' in carrying else 0)
    total+=1+(DRY_RUN_PENDING_REWRITE_EXTRA if 'live:live' in carrying else 0)
    if live_verified:
        total+=1+(DRY_RUN_PENDING_REWRITE_EXTRA if 'live-verified:passed' in carrying else 0)
    return total


def release_planned_native_writes(page,verify_only,live_verified,labels):
    """Native ``set-state`` processes the page will cost (kittrial-5bb.139 item 2).

    ``release_planned_writes`` counts the planned FACTS; this counts the processes
    they become, which is what ``expected_seconds`` is priced in. It is an UPPER
    count for a ``--live-verified`` roll-forward: a re-lived target may already be
    at the release scope and already live there, so the endpoint writes fewer facts
    than a page-level estimate assumes (kittrial-5bb.139 review item 3). For the
    FIRST group of a rollback it is a LOWER count instead, because the negative
    (supersede and scope) writes ride that request on top of these planned facts
    and the caller adds them separately (kittrial-5bb.159 review item 2).
    """
    verifying=set(verify_only)
    return sum(release_target_native_writes(item['task'],verifying,live_verified,labels)
               for item in page)


def release_page_writes_per_target(page,verify_only,live_verified,labels):
    """The most native processes any ONE target of this page will cost.

    The default group is sized from the WORST target on the page, so no group the
    kit chooses for itself can exceed the per-group write budget. Zero for an
    empty page.
    """
    if not page:return 0
    verifying=set(verify_only)
    return max(release_target_native_writes(item['task'],verifying,live_verified,labels)
               for item in page)


def release_default_chunk(page,verify_only,live_verified,labels=None,reserved=0):
    """The default group size, derived from the native writes the page costs.

    One request group may cost RELEASE_GROUP_WRITE_BUDGET native ``set-state``
    processes (90 writes is the client timeout at the policy per-write figure), so
    the group size is derived from the native-write count of the page rather than a
    fixed target count (kittrial-5bb.139 review item 1). A plain first deployment
    writes three processes per target and keeps the historical
    RELEASE_CHUNK_DEFAULT group (75 writes); a release to a further environment of
    already-labelled tasks pays five per target and a ``--live-verified`` one six or
    seven, so those use a smaller group instead of telling the operator to lower a
    size the kit itself picked. ``reserved`` is the negative (supersede and scope)
    write count that rides the FIRST group; ``release_default_groups`` is what the
    planner calls, so only the first group pays it (kittrial-5bb.159 review item 1).
    """
    if not page:return RELEASE_CHUNK_DEFAULT
    per_target=release_page_writes_per_target(page,verify_only,live_verified,labels or {})
    available=RELEASE_GROUP_WRITE_BUDGET-reserved
    return max(1,min(RELEASE_CHUNK_DEFAULT,available//per_target))


def release_default_groups(page,verify_only,live_verified,labels,reserved):
    """The kit's own default groups, the FIRST one paying the reserved writes.

    ``reserved`` is the negative (supersede and scope) write count that rides only
    the FIRST request, so only the first group is sized out of the budget left
    after it; every later group is sized out of the FULL budget again. Sizing every
    group from the reduced budget turned a large rollback into one-target groups
    all the way down (kittrial-5bb.159 review item 1). Each group is clamped to
    RELEASE_CHUNK_DEFAULT and to one target at the floor. With ``reserved == 0``
    this returns exactly
    ``_chunks(page, release_default_chunk(page, verify_only, live_verified, labels))``.
    """
    if not page:return []
    first=release_default_chunk(page,verify_only,live_verified,labels,reserved=reserved)
    later=release_default_chunk(page,verify_only,live_verified,labels)
    groups=[];index=0
    while index<len(page):
        size=max(1,first if not groups else later)
        groups.append(page[index:index+size]);index+=size
    return groups


def release_group_estimate(writes):
    """The printed estimate for a group/page with ``writes`` native writes."""
    return round(DRY_RUN_FIXED_SECONDS+DRY_RUN_SECONDS_PER_WRITE*writes,1)


def offline_snapshot(rows, project=None):
    """Preserve legacy export truth except where the export shows a correction.

    A path alone is not evidence of consultation. Bind a read family to native
    comments in THIS export; establish an absent family only at a native project
    whose database identity agrees with the export's issue prefix.
    """
    from lifecycle_voids import (Snapshot, context, read_journal, native_correction_comments,
                                 entry_binds_comment)
    native = native_correction_comments(rows)
    consulted = False
    journal = None
    if project is not None:
        directory = Path(project)
        if not directory.is_dir():
            raise ValueError('--journal must name an existing project directory')
        journal = read_journal(directory)
        # Matching every native comment establishes the family/export association
        # even when a target event was subsequently changed or deleted. An
        # abandonment record - in the store beside the family (kittrial-5bb.271
        # item 1) or in a legacy family member the reviewed kit wrote - binds an
        # existing cut comment the same way a void/retraction entry binds the
        # comment it created.
        records = list(journal['entries'].values()) + list((journal.get('abandons') or {}).values())
        consulted = bool(native) and all(
            any(entry_binds_comment(entry, comment) for entry in records)
            for comment in native)
        # Metadata can establish absence only when the export has no corrections.
        if not native:
            metadata = directory / '.beads' / 'metadata.json'
            try:
                from admin import read_regular_text
                identity = json.loads(read_regular_text(metadata)).get('dolt_database')
                prefixes = {row['id'].split('-', 1)[0] for row in rows
                            if isinstance(row, dict) and isinstance(row.get('id'), str)}
                consulted = bool(identity and prefixes == {identity})
            except (OSError, ValueError, AttributeError):
                pass
    if consulted:
        result = Snapshot(rows, context(rows, journal))
    else:
        reasons = {}
        tasks = {}
        from lifecycle_voids import PREFIX, validate_payload
        for comment in native:
            try:
                payload = record_json.loads(comment['text'][len(PREFIX):])
                validate_payload(payload)
                if payload['binding']['task'] != comment['task']:
                    raise ValueError('Correction names a different task')
                reasons[payload['binding']['event_id']] = 'lifecycle-corrections-not-consulted'
                if not any(isinstance(r,dict) and r.get('id') == payload['binding']['event_id'] for r in rows):
                    tasks[comment['task']] = 'lifecycle-corrections-not-consulted'
            except (ValueError, TypeError, KeyError):
                tasks[comment['task']] = 'lifecycle-corrections-not-consulted'
        result = Snapshot(rows, dict(entries={}, reasons=reasons, task_reasons=tasks,
                                     invalid=[], retracted=set(), global_reason=None))
    result.offline_corrections_consulted = consulted
    return result


OFFLINE_CORRECTION_NOTE = ('Lifecycle corrections were not consulted; pass --journal PROJECT_DIRECTORY. '
                           'Only events named by correction comments in this export read unknown.')


def offline_correction_note(project):
    if not project:
        return OFFLINE_CORRECTION_NOTE
    return ('Lifecycle corrections were not consulted: the supplied --journal directory '
            'did not establish the correction family for this export. '
            'Only events named by correction comments in this export read unknown.')


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    record=sub.add_parser('record')
    for name in ('config','project','actor','file'):record.add_argument('--'+name,required=True)
    release=sub.add_parser('release')
    for name in ('config','project','actor','file','repo'):release.add_argument('--'+name,required=True)
    # Without --export the command reads the project through the endpoint's existing bd
    # read action (read_live_rows), so a coordinator never plans from an old file; a
    # given file keeps its old meaning exactly (kittrial-5bb.313).
    release.add_argument('--export')
    release.add_argument('--live-verified',action='store_true')
    release.add_argument('--dry-run',action='store_true')
    # An explicit rollback (rev2 item 2): move the environment's live release back to
    # this release and mark the tasks it does not carry as no longer live.
    release.add_argument('--rollback',action='store_true')
    # A caller subset, a previous release to select PREV..R, paging past the bound,
    # and the request group size (the lock is released between groups).
    release.add_argument('--target',action='append',default=None)
    release.add_argument('--previous-release-commit')
    release.add_argument('--page',type=int,default=1)
    release.add_argument('--page-size',type=int)
    # The group size. Unset means the command derives one from the page's native
    # write count (a plain first deployment keeps the historical 25; a release to a
    # further environment of already-labelled tasks uses a smaller group), so the
    # kit never warns about a default it chose itself (kittrial-5bb.139 review item 1).
    release.add_argument('--chunk-size',type=int,default=None)
    # The project directory holding the host journal (.integration-reverts/). When
    # given, revert records are read with the SAME operator/journal rule as review;
    # without it (a remote worker usually cannot read the host journal) no revert
    # is trusted locally and the endpoint, which always has both, is authoritative.
    release.add_argument('--journal')
    view=sub.add_parser('list');view.add_argument('--export',required=True);view.add_argument('--implemented-not-deployed',action='store_true');view.add_argument('--journal')
    owed=sub.add_parser('evidence-owed',help='list release evidence still owed from an exported snapshot; '
        'without --journal it exits 1 when a correction comment names an event of a release row, because '
        'that hidden row makes the owed list unknown')
    owed.add_argument('--export',required=True);owed.add_argument('--journal')
    a=parser.parse_args()
    try:
        if a.command=='record':
            from client import request
            data=load_json(a.file);validate_payload(data)
            answer=request(load_json(a.config),a.project,a.actor,[canonical_bytes(data).decode()],action='lifecycle')
            if answer['returncode']:raise ValueError(answer['stderr'])
            print(answer['stdout'],end='')
        elif a.command=='release':
            from client import request
            from export_requirements import read_export
            data=load_json(a.file)
            if not isinstance(data,dict):raise ValueError('invalid release payload')
            data['live_verified']=bool(data.get('live_verified',False))
            if a.live_verified:data['live_verified']=True
            data['rollback']=bool(data.get('rollback',False)) or a.rollback
            declared,declared_identity=_declared_targets(data.get('targets') or [])
            subset=sorted(set(declared)|set(a.target or []))
            if a.page<1:raise ValueError('--page must be >= 1')
            if a.page_size is not None and a.page_size<1:raise ValueError('--page-size must be >= 1')
            check=dict(data,targets=[])
            validate_release_payload(check,require_targets=False)
            if data['rollback'] and subset:
                raise ValueError('--target/--rollback cannot be combined: a rollback resolves its own targets')
            if a.export:
                rows=read_export(a.export)
            else:
                config_for_read=load_json(a.config)
                def read_call(argv):
                    answer=request(config_for_read,a.project,a.actor,list(argv),action='bd')
                    if answer['returncode']:raise ValueError(answer['stderr'].strip()[:400] or 'the endpoint refused the read')
                    return answer['stdout']
                rows=read_live_rows(read_call)
            journal=a.journal or None
            # Offline selection must consult the same family as host readers.
            # A writing release still has its authoritative endpoint check; its
            # local candidate report below discloses an unconsulted family.
            if a.dry_run or journal is not None:
                rows=offline_snapshot(rows,journal)
            is_ancestor=git_ancestry(a.repo)
            config=load_json(a.config)
            warnings=[]
            # The default (writing) command is endpoint-authoritative about
            # host-issued reverts (item 5): it asks the endpoint, which always has
            # the host journal and the operator allowlist, instead of trusting a
            # caller-side journal. A dry run stays offline and views reverts locally
            # (pass --journal PROJECT for a host-accurate dry run).
            endpoint_reverts=None
            endpoint_diagnostics=None
            # kittrial-5bb.297 review item 'operators-on-every-surface': the offline
            # dry run consults the SAME configured operators the canonical readers
            # use (from the config's runtime root), so an operator void that repairs
            # an unreadable hold chain is seen here too. A config without a readable
            # local root (a remote transport) degrades to no operators with a
            # warning, exactly as an unreadable setting degrades elsewhere.
            selection_operators=None
            try:
                # kittrial-5bb.297 review item (b): the name is admin.operators (an
                # ImportError here was swallowed and left the operators silently
                # unused). A malformed value or a config without a readable local
                # root keeps the tolerance: no operators, with a warning.
                from admin import ConfigurationUnreadable, operators as configured_operators
                selection_operators=configured_operators(Path(config['root']))
            except ConfigurationUnreadable as exc:
                warnings.append('operator voids not applied: the configured operators are '
                                'unreadable (%s)'%str(exc)[:120])
            except (OSError, KeyError, TypeError, ValueError) as exc:
                warnings.append('operator voids not applied: the configured operators could not be '
                                'read from %s (%s)'%(config.get('root'),str(exc)[:80]))
            if not a.dry_run:
                query=dict(data,dimension=RELEASE_QUERY,targets=[],live_verified=False,
                           operation_id=(data['operation_id'][:RELEASE_OPERATION_MAX-6]+'/query'))
                query.pop('rollback',None);query.pop('supersede',None)
                query.pop('supersede_scopes',None)
                try:
                    answer=request(config,a.project,a.actor,[canonical_bytes(query).decode()],action='lifecycle')
                    if answer['returncode']:raise ValueError(answer['stderr'])
                    query_view=json.loads(answer['stdout'])
                    endpoint_reverts={(item['task'],str(item['integration_commit']).lower())
                                      for item in (query_view.get('reverted') or [])}
                    endpoint_diagnostics={key:query_view[key] for key in
                        ('review_void_diagnostics','review_void_diagnostics_total','review_void_diagnostics_omitted') if key in query_view}
                except (ValueError,OSError,RuntimeError) as exc:
                    warnings.append('the endpoint could not be asked which integrations are reverted (%s); '
                                    'using the local journal view instead'%exc)
            # --previous-release-commit must be a full lowercase commit that really is
            # an ancestor of R and is not R itself: HEAD, a short or uppercase commit,
            # a descendant and a missing commit are all refused (item 5).
            previous=a.previous_release_commit
            if previous is not None:
                if not COMMIT.fullmatch(previous):
                    raise ValueError('--previous-release-commit must be a full lowercase 40-character commit: '+previous)
                if previous==data['scope']['integration_commit']:
                    raise ValueError('--previous-release-commit must not be the release commit itself')
                if not is_ancestor(previous,data['scope']['integration_commit']):
                    raise ValueError('--previous-release-commit must be an ancestor of the release commit: '+previous)
            if data['rollback']:
                selection=rollback_selection(rows,data['scope'],is_ancestor,
                                             reverted=endpoint_reverts,journal=journal,
                                             operators=selection_operators,
                                             current_commits=current_contribution_commits(rows))
                targets=selection['targets'];supersede=list(selection['supersede'])
                # The scope-level list of what the rollback moves past (rev4 item 2):
                # a task the rollback carries back may still have a newer deployment
                # scope of this environment reading live, and that is what made a
                # roll forward lose the task's second delivery.
                supersede_scopes=list(selection['supersede_scopes'])
                skipped=list(selection['skipped']);flags=[];verify_only=[]
            else:
                selection=release_selection(rows,data['scope'],is_ancestor,
                                            previous_commit=previous,
                                            subset=set(subset) if subset else None,
                                            current_commits=current_contribution_commits(rows),
                                            live_verified=data['live_verified'],journal=journal,
                                            operators=selection_operators,
                                            reverted=endpoint_reverts)
                targets=selection['targets'];supersede=list(selection['supersede'])
                supersede_scopes=[]
                skipped=list(selection['skipped']);flags=selection['flags']
                verify_only=selection['verify_only']
            seen={item['task'] for item in skipped}
            # A caller-supplied full commit identity must agree with the resolution.
            resolved={item['task']:item for item in targets}
            for task in subset:
                identity=declared_identity.get(task)
                if identity and task in resolved:
                    source,integration=identity
                    if source is not None and source!=resolved[task]['source_commit'] or \
                       integration is not None and integration!=resolved[task]['integration_commit']:
                        skipped.append({'task':task,'reason':'the caller-specified commits do not match the resolved integration'})
                        targets=[item for item in targets if item['task']!=task];seen.add(task)
                elif task not in resolved and task not in seen:
                    skipped.append({'task':task,'reason':'the caller named this task but it is not a new release target (not integrated, already deployed, reverted, or not an ancestor of the release)'})
                    seen.add(task)
            skipped.sort(key=lambda s:s['task'])
            page=targets
            if a.page_size is not None:
                start=(a.page-1)*a.page_size
                page=targets[start:start+a.page_size]
            page_verify_only=sorted(set(verify_only)&{item['task'] for item in page})
            # The negative facts (task-level supersede and per-scope supersede) ride
            # only the FIRST group of the FIRST page, so they are counted in that
            # page's estimate and paid out of that page's write budget. A scope-level
            # supersede costs TWO processes, not one: its target value is rewritten
            # through `pending` first, so 45 dropped tasks is 135 processes, not the
            # 90 a one-process-per-receipt count assumed (kittrial-5bb.159 item 2).
            negatives_here=bool(supersede or supersede_scopes) and (not a.page_size or a.page==1)
            negative_writes=(len(supersede)+2*len(supersede_scopes)) if negatives_here else 0
            # The native label state from the same export: `_apply_fact` pays an
            # extra process for a fact the task already carries, so the estimate and
            # the derived group size count processes, not planned facts
            # (kittrial-5bb.139 item 2).
            labels={row['id']:row.get('labels') or [] for row in rows
                    if row.get('issue_type')!='event' and isinstance(row.get('id'),str)}
            explicit_chunk=a.chunk_size is not None
            per_target=release_page_writes_per_target(page,page_verify_only,data['live_verified'],labels)
            if explicit_chunk:
                # An explicit --chunk-size is the caller's choice: one size for the
                # whole page, still clamped to the wire bound.
                chunk_size=max(1,min(int(a.chunk_size),RELEASE_TARGETS_MAX))
                chunks=_chunks(page,chunk_size)
            else:
                # The kit's own default: only the FIRST group pays the reserved
                # negative writes, so only it is sized from the reduced budget and
                # every later group keeps the plain derived size (kittrial-5bb.159
                # review item 1).
                chunk_size=max(1,min(release_default_chunk(page,page_verify_only,
                                                           data['live_verified'],labels),
                                     RELEASE_TARGETS_MAX))
                chunks=release_default_groups(page,page_verify_only,data['live_verified'],
                                              labels,negative_writes)
            # The kit derives its own default group from the native-write budget, so
            # it no longer warns the operator to lower a size the kit picked; say why
            # the group is smaller than the historical default when it is
            # (kittrial-5bb.139 review item 1). An explicit --chunk-size is the
            # caller's choice and may still warn below.
            if not explicit_chunk and chunk_size<RELEASE_CHUNK_DEFAULT:
                warnings.append('this page costs up to %d native bd process(es) per target (a fact the task '
                                'already carries is rewritten through pending first), so the default group '
                                "is %d target(s), not the plain %d, to keep one request inside the client's "
                                '%s s limit; pass --chunk-size to override (kittrial-5bb.139 review item 1)'
                                %(per_target,chunk_size,RELEASE_CHUNK_DEFAULT,RELEASE_CLIENT_TIMEOUT_SECONDS))
            group_estimates=[]
            for index,chunk in enumerate(chunks):
                writes=(release_planned_native_writes(chunk,page_verify_only,data['live_verified'],labels)
                        +(negative_writes if index==0 else 0))
                group_estimates.append(release_group_estimate(writes))
            if max(group_estimates or [0.0])>RELEASE_CLIENT_TIMEOUT_SECONDS:
                if not explicit_chunk and negative_writes>RELEASE_GROUP_WRITE_BUDGET:
                    # The reserved writes alone pass the budget, so no group size can
                    # bring the first request inside the timeout: a group of one
                    # target is the floor and this request cannot be split below it.
                    # Advising a smaller --chunk-size here would be advice the
                    # operator cannot follow (kittrial-5bb.159 review item 1).
                    warnings.append('the supersede/scope writes alone are %d native bd process(es) '
                                    '(%s s), above the client write budget of %d (%s s); the first '
                                    'request carries them on top of its targets and cannot be split '
                                    'below one target, so it will exceed the client timeout '
                                    '(kittrial-5bb.159 review item 1)'
                                    %(negative_writes,release_group_estimate(negative_writes),
                                      RELEASE_GROUP_WRITE_BUDGET,
                                      release_group_estimate(RELEASE_GROUP_WRITE_BUDGET)))
                else:
                    warnings.append('expected_seconds estimates %s s for one group of %d target(s), above the '
                                    'client timeout of %s s; lower --chunk-size so no single request can time '
                                    'out (kittrial-5bb.119 review item 3)'
                                    %(max(group_estimates),chunk_size,RELEASE_CLIENT_TIMEOUT_SECONDS))
            # The supersede list rides the first group payload, so a rollback or a
            # hotfix deploy that drops tasks is one logical operation beside the rest
            # of the release. The field is only present when it is non-empty, so a
            # plain incremental deploy still sends the exact pre-rev3 payload shape
            # (rev3 item 1). The scope-level list rides the first group the same way
            # (rev4 item 2), so an older client-side payload is unchanged.
            chunk_payloads=[]
            for index,chunk in enumerate(chunks):
                payload_chunk=dict(data,targets=chunk)
                if supersede:payload_chunk['supersede']=supersede if index==0 else []
                if supersede_scopes:payload_chunk['supersede_scopes']=supersede_scopes if index==0 else []
                chunk_payloads.append(payload_chunk)
            if not chunk_payloads and (supersede or supersede_scopes):
                payload_chunk=dict(data,targets=[])
                if supersede:payload_chunk['supersede']=supersede
                if supersede_scopes:payload_chunk['supersede_scopes']=supersede_scopes
                chunk_payloads=[payload_chunk]
            report={'operation_id':data['operation_id'],'scope':data['scope'],
                    'targets':page,'skipped':skipped,'flags':flags,
                    'verify_only':sorted(set(verify_only)&{item['task'] for item in page}),
                    'superseded':supersede,
                    'superseded_scopes':[{'task':item['task'],'scope':item['scope']}
                                         for item in supersede_scopes],
                    'total_targets':len(targets),'page':a.page,'page_size':a.page_size,
                    'chunks':[len(chunk) for chunk in chunks],'total_chunks':len(chunks),
                    'chunk_size':chunk_size,
                    # `planned_writes` and `planned_state_changes` are exact for a
                    # plain release, and an UPPER count for a --live-verified
                    # roll-forward: a re-lived target may already be at the release
                    # scope and already live there, so the endpoint writes fewer
                    # facts than this page-level estimate assumes. For a rollback the
                    # page-level planned-fact part is still an upper count, but the
                    # FIRST group's total is a LOWER one: the negative writes added
                    # here ride that one request on top of the planned facts
                    # (kittrial-5bb.139 review item 3; kittrial-5bb.159 review item 2).
                    'planned_writes':release_planned_writes(page,page_verify_only,data['live_verified'])
                                     +negative_writes,
                    'planned_state_changes':
                        release_planned_native_writes(page,page_verify_only,data['live_verified'],labels)
                        +negative_writes,
                    'expected_seconds':release_group_estimate(
                        release_planned_native_writes(page,page_verify_only,data['live_verified'],labels)
                        +negative_writes),
                    'reader_note':SCOPE_ROLL_NOTE,'dry_run':bool(a.dry_run),
                    'rollback':bool(data['rollback'])}
            diagnostic_keys=('review_void_diagnostics','review_void_diagnostics_total','review_void_diagnostics_omitted')
            diagnostics=(endpoint_diagnostics if endpoint_diagnostics is not None else
                         {key:selection[key] for key in diagnostic_keys if key in selection})
            if diagnostics:
                report.update(diagnostics)
                report['review_void_diagnostics_source']='host' if endpoint_diagnostics is not None else 'local'
            if a.dry_run:
                # The dry run is offline, so it cannot ask the endpoint which
                # integrations a host-issued revert record excludes; say so plainly
                # instead of letting the reader trust the target list (rev3 item 3.4).
                report['reverts_source']='local'
                report['dry_run_revert_note']=DRY_RUN_REVERT_NOTE
                warnings=warnings+[DRY_RUN_REVERT_NOTE]
            report['corrections_consulted']=getattr(rows,'offline_corrections_consulted',False)
            if not report['corrections_consulted']:
                report['correction_note']=offline_correction_note(a.journal)
                warnings.append(report['correction_note'])
            if warnings:report['warnings']=warnings
            # Check every target and every derived operation ID for the WHOLE release
            # before the first group request, so a conflict or a stale target in group
            # 3 of 4 writes nothing instead of completing groups 1 and 2. A planted
            # operation id is reported with the SAME JSON failure report as a group
            # failure, not only the plain error line (item 6.2).
            if not a.dry_run:
                op_index=_operation_index(rows)
                try:
                    _check_release_identity(data,op_index)
                    for chunk_payload in chunk_payloads:
                        _selected,plans,_issues,_evidence=_release_plan(rows,chunk_payload,journal=journal)
                        negative=_supersede_plan(rows,chunk_payload)+_supersede_scope_plan(rows,chunk_payload)
                        _check_release_operations(plans,negative,op_index,_evidence,data['operation_id'])
                except ValueError as exc:
                    report['results']=[]
                    report['groups_completed']=0
                    report['groups_total']=len(chunk_payloads)
                    report['failure']=str(exc)
                    report['fresh_export_required']=False
                    print(json.dumps(report,ensure_ascii=False,indent=2))
                    raise SystemExit('release %s failed before the first group: %s'
                                     %(data['scope']['release_id'],exc))
            if a.dry_run or not chunk_payloads:
                print(json.dumps(report,ensure_ascii=False,indent=2))
            else:
                results=[]
                try:
                    for index,chunk_payload in enumerate(chunk_payloads,1):
                        print('release %s: group %d/%d (%d target(s))'
                              %(data['scope']['release_id'],index,len(chunk_payloads),
                                len(chunk_payload['targets'])),file=sys.stderr,flush=True)
                        answer=request(config,a.project,a.actor,[canonical_bytes(chunk_payload).decode()],action='lifecycle')
                        if answer['returncode']:raise ValueError(answer['stderr'])
                        results.append(json.loads(answer['stdout']))
                except (ValueError,OSError,RuntimeError) as exc:
                    # Report what actually completed and say plainly that a fresh
                    # export is needed, because the written groups cannot be replayed
                    # from the same file with the same export (item 6.3).
                    report['results']=results
                    report['groups_completed']=len(results)
                    report['groups_total']=len(chunk_payloads)
                    report['failure']=str(exc)
                    report['fresh_export_required']=True
                    report['fresh_export_note']=FRESH_EXPORT_NOTE
                    print(json.dumps(report,ensure_ascii=False,indent=2))
                    raise SystemExit('release %s failed after %d of %d group(s): %s. %s'
                                     %(data['scope']['release_id'],len(results),len(chunk_payloads),exc,FRESH_EXPORT_NOTE))
                report['results']=results
                report['groups_completed']=len(results)
                report['groups_total']=len(chunk_payloads)
                report['result']=results[0] if len(results)==1 else None
                print(json.dumps(report,ensure_ascii=False,indent=2))
        elif a.command=='evidence-owed':
            from export_requirements import read_export
            rows=offline_snapshot(read_export(a.export),a.journal or None)
            consulted=rows.offline_corrections_consulted
            report=evidence_owed(rows)
            if not consulted and (rows.lifecycle_corrections['reasons'] or rows.lifecycle_corrections['task_reasons']):
                def debts(groups):
                    return {(g['environment'],g['release_id'],t['task']) for g in groups for t in g['tasks']}
                if debts(evidence_owed(list(rows))) - debts(report):
                    raise ValueError('Lifecycle corrections were not consulted; evidence owed is unknown for '
                                     'release rows hidden by correction comments. Pass --journal PROJECT_DIRECTORY; '
                                     'no empty or partial evidence-owed result is asserted.')
            if not consulted:print(offline_correction_note(a.journal),file=sys.stderr)
            for item in report:
                item['corrections_consulted']=consulted
                if not consulted:item['correction_note']=offline_correction_note(a.journal)
            print(json.dumps(report,ensure_ascii=False,indent=2))
        else:
            from export_requirements import read_export
            rows=offline_snapshot(read_export(a.export),a.journal or None)
            consulted=rows.offline_corrections_consulted
            facts=project_facts(rows)
            if not consulted:print(offline_correction_note(a.journal),file=sys.stderr)
            for fact in facts:
                fact['corrections_consulted']=consulted
                if not consulted:fact['correction_note']=offline_correction_note(a.journal)
            if a.implemented_not_deployed:facts=[r for r in facts if r['facts']['implemented']['value']=='passed' and r['facts']['deployed']['value'] not in ('passed','not-applicable')]
            print(json.dumps(facts,ensure_ascii=False,indent=2))
    except (ValueError,OSError,RuntimeError) as exc:raise SystemExit(str(exc))


if __name__=='__main__':main()
