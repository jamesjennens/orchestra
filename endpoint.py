#!/usr/bin/env python3
"""One request per process. JSON on stdin/stdout; no contributor shell interpolation.

The same entry point serves the SSH worker and the trusted HTTP service. The HTTP
service adds ``--authority-store``/``--authority-lock`` (and ``--require-authority``
for mutations) to the launch command; those are server-side configuration and are
never taken from the request body. An SSH-shaped request therefore cannot choose the
live-authority document or the lock path, and can only omit the check because it has
no HTTP principal at all. ``--service-namespace`` is the web service's own actor
namespace (``http`` unless it was started with another): at use the endpoint refuses a
credential named under it, and only its launcher knows it (kittrial-5bb.188 item 3).
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('endpoint.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Set "python" in the client configuration to an interpreter of 3.10 or newer on the server; on an office installation that is the bundled one, INSTALL_ROOT/current/python-runtime/..., as add-project prints it.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import contextlib
import difflib
import fcntl
import json
import os
import record_json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from admin import ConfigurationUnreadable,deployment_document,deployment_password,environment,project_dir,root_path,operators as configured_operators,verifiers as configured_verifiers,review_workflow_writes as configured_review_writes,coordinator_rules as configured_coordinator_rules
import bd_refusals
import native
import raw_lifecycle
from coordination import is_merge_slot, merge_slot_sentence
from render import render
from lifecycle import apply_native
from version import report
from reserved_comments import (attachment_value_refusal, bd_flag_value_slots, bd_flag_values, carries_record_label,
                               check_raw_request, comment_target, expand_bd_attachments,
                               first_reserved_label, is_record_anchor, label_guard_request,
                               operator_only_in_args, raw_file_flag_in_args,
                               is_merge_slot_id, shown_token, write_targets, MERGE_SLOT_LABEL, MERGE_SLOT_SUFFIX,
                               reserved_label_in_args, refuse_http_actor, status_change_targets, title_change_targets,
                               unresolved_bd_flags)
from http_authority import AuthorityConfig, NativeRunner, CAP_APPROVE, CAP_COORDINATE, CAP_PROJECT_ADMIN, CAP_RECORDS, verified_web_authority, block_mismatch_denial, required_capability, descriptor_actor_denial, http_actor_denial, is_mutating_invocation, journal_path, run_guarded, stamp_write

#: One warning per line on stderr (kittrial-5bb.197 review request 01a12894, item 6):
#: the configuration warnings and the native warnings are collected in one list, and
#: three joined warnings with no separator read as one run-on line.
def warning_text(warnings):
    """The stderr text of a warning list, one line per warning."""
    return ''.join(line if line.endswith('\n') else line+'\n' for line in warnings)


def owner_loader(path,rule):
    """A zero-argument reader of the project's actor -> principal map.

    The map (``sessions.owners``) is read only when a rule needs it. Advisory
    readers catch failures and retain name comparison. Independent-approval
    writers fail closed, including listed operators. The other naming rules can
    decide an exact assignee or directly listed name without a registry read.
    A failure names the setting and recovery once, without registry contents.
    """
    def load():
        import sessions
        try:
            return sessions.owners(path)
        except (ValueError,OSError):
            from review_workflow import CoordinatorRuleRefusal
            raise CoordinatorRuleRefusal('The installation setting %s is on, and the session registry cannot be read. '
                             'An operator turns the rule off with `admin.py coordinator-rules off --rule %s '
                             '--actor OPERATOR`, or repairs the session registry; nothing was changed.'
                             %(rule,rule)) from None
    return load


def comment_contact_authority(root, path, operators, authority_config=None, state=None):
    """A lazy, per-read current membership/operator view for comment attention. ``state``: the authority document the
    caller already parsed for this read (kittrial-5bb.592 r5), used instead of reading it again."""
    cached = {} if state is None else {'state': state}
    def ownership():
        if 'owners' not in cached:
            try:
                import sessions
                cached['owners'] = sessions.owners(path)
            except (ValueError, OSError):
                cached['owners'] = {}
        return cached['owners']
    def authority():
        if 'state' not in cached:
            try:
                from http_authority import read_state, AuthorityDenied
                store = authority_config.store if authority_config is not None else root / 'http-state.json'
                cached['state'] = read_state(store)
            except (ValueError, OSError, AuthorityDenied):
                cached['state'] = None
        return cached['state']
    def allowed(author):
        from briefing import comment_author_allowed
        return comment_author_allowed(author, operators, ownership, authority, path.name)
    return allowed


def party_owner_loader(path):
    """A lazy actor -> principal reader for the attest/hold/release-hold party rule.

    That rule is NOT one of the switchable coordinator rules (kittrial-5bb.10 review
    item 2), so a review action carries this map whatever ``coordinator_writes`` and
    ``independent_approval`` say. Unlike :func:`owner_loader` a damaged registry does
    not raise here: the review write catches it, compares names, and says in its answer
    that parties could not be compared.
    """
    def load():
        import sessions
        return sessions.owners(path)
    return load

ALLOWED={'list','show','ready','search','count','create','update','close','reopen','comments','dep','state','lint'}
# Legacy name kept for operators reading this file; enforcement is the
# spelling-aware reserved_comments.operator_only_in_args() below.
FORBIDDEN={'--directory','-C','--db','--repo','--global','--actor','--author','--profile','--graph','--config','--metadata'}
FILE_FLAGS={'--body-file','--design-file','--file','-f'}
from field_limits import DESCRIPTION_MAX,DESCRIPTION_TOO_LONG,NOTES_MAX,NOTES_TOO_LONG


def _description_over_limit(args,attachments):
    # create/update only: an inline --description/-d value, or an attached --body-file text, over the bound.
    if not args or args[0] not in ('create','update'):return False
    n=len(args)
    for i,a in enumerate(args[1:],1):
        if a=='--':break
        if a.startswith('@attachment:'):
            item=(attachments or {}).get(a.partition(':')[2])
            if isinstance(item,dict) and item.get('flag')=='--body-file' and isinstance(item.get('text'),str) and len(item['text'])>DESCRIPTION_MAX:return True
        elif a in ('--description','-d') and i+1<n and not args[i+1].startswith('@attachment:') and len(args[i+1])>DESCRIPTION_MAX:return True
        else:
            # pflag spellings with the value joined: --description=V, -d=V and -dV.
            for lead in ('--description=','-d=','-d'):
                if a.startswith(lead):
                    if len(a)-len(lead)>DESCRIPTION_MAX:return True
                    break
    return False


def _notes_over_limit(args,attachments):
    # create/update only: an inline --notes/--append-notes value, or a --file/-f note attachment, over the bound.
    if not args or args[0] not in ('create','update'):return False
    return any(name in ('--append-notes','--notes') and isinstance(value,str) and len(value)>NOTES_MAX
               for name,value in bd_flag_values(args,attachments))


def _validate_bd_attachments(args,attachments):
    for a in args:
        if isinstance(a,str) and a.startswith('@attachment:'):
            item=(attachments or {}).get(a.partition(':')[2]) if isinstance(attachments,dict) else None
            if not isinstance(item,dict) or item.get('flag') not in FILE_FLAGS or not isinstance(item.get('text'),str):
                raise ValueError('Invalid attachment')
            # bd refuses an empty body file; refuse it here, before any native call, so the
            # caller gets a clear refusal and not an uncertain outcome (review 01a10352).
            if item['flag']=='--body-file' and not item['text'].strip():
                raise ValueError('An attached description is empty; send an empty value inline to clear it')


def _expand_bd_argv(args,attachments,tmp):
    _validate_bd_attachments(args,attachments)
    paths={}
    for i,a in enumerate(args):
        if isinstance(a,str) and a.startswith('@attachment:'):
            key=a.partition(':')[2]
            item=attachments[key]
            dest=Path(tmp)/f'{i}.txt'
            dest.write_text(item['text'],encoding='utf-8')
            paths[key]=str(dest)
    return expand_bd_attachments(args,attachments or {},paths=paths)

def _guidance_ack_version(args):
    """The version named by `guidance ack --version VERSION` (kittrial-5bb.99).

    The caller must name the version it actually read with the explicit
    ``--version`` flag; the endpoint never assumes the current version and never
    accepts a bare positional version, so the documented form is the only form
    (kittrial-5bb.99 review `small` 3).
    """
    if not args:
        raise ValueError('Name the guidance version you read: guidance ack --version VERSION')
    if args[0]=='--version':
        if len(args)!=2:raise ValueError('Use guidance ack --version VERSION')
        return args[1]
    if args[0].startswith('--version='):
        if len(args)!=1:raise ValueError('Use guidance ack --version VERSION')
        value=args[0].split('=',1)[1]
        if not value:raise ValueError('Use guidance ack --version VERSION')
        return value
    raise ValueError('Use guidance ack --version VERSION')

def _native_labels(root,path,actor,task):
    """Canonical id and labels of one native issue, read through pinned bd.

    Used only by _guard_reserved_labels(), which runs under the same
    coordination lock as the write it guards, so the read cannot race a
    kit-mediated mutation. bd resolves an issue id by unambiguous suffix, so
    the argv token (`3q2`) is not always the canonical row id (`pp-3q2`);
    the returned rows are matched against the token and an unresolved or
    ambiguous read raises rather than reporting "no labels".
    """
    p=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','--actor',actor,'show',task,'--json'],env=native.bd_env(environment(root)),capture_output=True,text=True,encoding='utf-8',timeout=60)
    if p.returncode:raise ValueError('Could not read the current labels of %s before the label write, so the reserved-label guard cannot verify it: %s'%(task,(p.stderr or p.stdout).strip()))
    try:rows=json.loads(p.stdout)
    except (ValueError, RecursionError):raise ValueError('Could not parse the current labels of %s before the label write; refusing.'%(task,))
    if isinstance(rows,dict):rows=[rows]
    if not isinstance(rows,list):raise ValueError('Unexpected native read for %s; refusing the label write.'%(task,))
    matched={}
    for row in rows:
        if not isinstance(row,dict):continue
        rid=row.get('id')
        if not isinstance(rid,str):continue
        if rid==task or rid.endswith('.'+task) or rid.endswith('-'+task):
            matched.setdefault(rid,set(row.get('labels') or []))
    if len(matched)!=1:
        raise ValueError('Could not resolve %s to exactly one native issue before the label write (matched: %s), so the reserved-label guard cannot verify it; refusing. Pass the canonical issue id.'%(task,', '.join(sorted(matched)) or 'none'))
    rid,labels=next(iter(matched.items()))
    return rid,labels

def _native_comments(root,path,actor,task):
    """The comments of one canonical issue, for the record-anchor check."""
    p=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','--actor',actor,'comments',task,'--json'],env=native.bd_env(environment(root)),capture_output=True,text=True,encoding='utf-8',timeout=60)
    if p.returncode:raise ValueError('Could not read the comments of %s before the label write, so the record-anchor guard cannot verify it; refusing.'%(task,))
    try:rows=json.loads(p.stdout)
    except (ValueError, RecursionError):raise ValueError('Could not parse the comments of %s before the label write; refusing.'%(task,))
    if not isinstance(rows,list):raise ValueError('Unexpected comment read for %s; refusing the label write.'%(task,))
    return rows

def _guard_reserved_labels(root,path,args,actor,attachments=None):
    """Read-before-write guard for the reserved label namespace.

    Refusing a reserved label *value* is not enough: bd copies parent labels
    onto `create --parent X` children, and `--set-labels`/`--remove-label`
    replace labels on an existing issue. Both are read first, under the lock
    the mutation will hold, so a reserved label (a coordination `request:`/
    `request-content:` label, or a controlled requirement type/state label)
    can neither reach a contributor-created issue nor be removed from an
    operator-created holder.
    """
    request=label_guard_request(args,attachments)
    if request is None:return
    if request['ambiguous']:
        raise ValueError('Refusing label-affecting request: the flags could not be resolved unambiguously, so the reserved request/request-content/requirement label namespace cannot be verified; no native write was attempted. Pass one explicit target (and one --parent) with no unknown flags and a valid --no-inherit-labels value.')
    if request['kind']=='inherit':
        canonical,labels=_native_labels(root,path,actor,request['target'])
        label=first_reserved_label(list(labels))
        if label is not None:
            raise ValueError('Refusing create --parent %s: the parent currently holds the reserved label %s, and bd copies parent labels onto a new child unless --no-inherit-labels is given, which would make a second holder of the coordination/requirement namespace (for example a child that inherits requirement:accepted without F3 acceptance evidence). Re-run with --no-inherit-labels, or use the coordination create-child workflow (coordination.py).'%(canonical,label))
        return set(labels)
    for target in request['targets']:
        canonical,labels=_native_labels(root,path,actor,target)
        label=first_reserved_label(list(labels))
        if label is not None:
            raise ValueError('Refusing to replace labels on %s: it currently holds the reserved label %s, which only coordination.py and requirement_records.py may write. Replacing or removing it would silently drop the coordination namespace or an operator acceptance; use the coordination workflow (coordination.py) or the requirement command (requirement_records.py draft|revise, admin.py requirement-apply); --add-label remains available for ordinary labels.'%(canonical,label))
        # A record type label (reference/proposal/contribution-settings/capability) is
        # an ordinary label on an ordinary task, but on a real record anchor - one that
        # also holds a v1 record of the same family - its labels belong to the record
        # operations (kittrial-5bb.64): replacing or removing them is refused.
        row={'labels':sorted(labels)}
        if carries_record_label(row):
            row['comments']=_native_comments(root,path,actor,canonical)
            if is_record_anchor(row):
                raise ValueError('Refusing to replace labels on %s: it is a reference/proposal/settings/capability/open-item record anchor, whose labels only its record operations may change. --add-label remains available for ordinary labels.'%(canonical,))

def _native_anchor_rows(root,path,actor,tokens):
    """Resolve every named token to its canonical id and row, in ONE native read.

    `bd show ID... --json --include-comments` returns each row's labels and comments
    together, so the whole status guard costs one read per call however many ids the
    invocation names (kittrial-5bb.92 review item 1, one read per call). bd resolves an
    issue id by unambiguous suffix, so each requested token is matched against the
    returned rows; a token that resolves to zero or several rows fails closed, exactly
    as `_native_labels` does for one token.
    """
    p=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','--actor',actor,
                      'show',*tokens,'--json','--include-comments'],env=native.bd_env(environment(root)),
                     capture_output=True,text=True,encoding='utf-8',timeout=60)
    if p.returncode:raise ValueError('Could not read %s before the status write, so the record-anchor guard cannot verify it: %s'%(', '.join(tokens),(p.stderr or p.stdout).strip()))
    try:rows=json.loads(p.stdout)
    except (ValueError, RecursionError):raise ValueError('Could not parse the current rows of %s before the status write; refusing.'%(', '.join(tokens),))
    if isinstance(rows,dict):rows=[rows]
    if not isinstance(rows,list):raise ValueError('Unexpected native read for %s; refusing the status change.'%(', '.join(tokens),))
    resolved={}
    for token in tokens:
        matched={}
        for row in rows:
            if not isinstance(row,dict):continue
            rid=row.get('id')
            if not isinstance(rid,str):continue
            if rid==token or rid.endswith('.'+token) or rid.endswith('-'+token):
                matched.setdefault(rid,row)
        if len(matched)!=1:
            raise ValueError('Could not resolve %s to exactly one native issue before the status write (matched: %s), so the record-anchor guard cannot verify it; refusing. Pass the canonical issue id.'%(token,', '.join(sorted(matched)) or 'none'))
        rid,row=next(iter(matched.items()))
        resolved[token]=(rid,row)
    return resolved

#: The claiming guards' two flags, in both the long and the shorthand spelling the
#: shared parser reports (kittrial-5bb.352 B1/B2).
_ASSIGNEE_FLAGS = ('--assignee', '-a')
_STATUS_FLAGS = ('--status', '-s')


def _claims_the_row(args):
    """True when the bd invocation claims the row or makes it in_progress (kittrial-5bb.293).

    Flags are matched by PARSED argument, not substring: a ``--notes`` text that
    contains ``in_progress`` never triggers this (rev3). The parse is the shared
    pflag-aware ``bd_flag_values`` (kittrial-5bb.352 B2), so a status shorthand inside
    a boolean cluster (``-qs in_progress``, ``-qsin_progress``, ``-s=in_progress``,
    ``-sin_progress``) is seen exactly as bd sees it. A bare ``--claim`` (or any
    ``--claim=VALUE``) counts conservatively, as before.
    """
    for name,_value in bd_flag_values(list(args or [])):
        if name=='--claim':
            return True
        if name in _STATUS_FLAGS and _value=='in_progress':
            return True
    return False


def _names_assignee(args):
    """True when the bd invocation itself assigns the row (``--assignee``/``-a``).

    Every spelling bd 1.2.2 accepts is recognised (kittrial-5bb.352 review item B1),
    through the shared pflag-aware ``bd_flag_values``: ``--assignee W``,
    ``--assignee=W``, ``-a W``, ``-a=W``, the joined ``-aW``, and ``-a`` at the end of a
    run of boolean shorthands (``-qa W``, ``-qaW``, ``-va=W``, ``-qva W``). The scan
    stops at ``--`` because after it bd takes positionals, not flags. ``-a`` is the
    assignee shorthand on ``create``/``update`` only, which is where this is asked.
    """
    return any(name in _ASSIGNEE_FLAGS for name,_value in bd_flag_values(list(args or [])))


def _guard_claiming_on_claim(path, row):
    """Refuse a claim of an UNASSIGNED task while the project is set to ``assigned``.

    The per-project claiming setting (kittrial-5bb.352) is read fresh from the project
    directory here: it lives outside the tracker, so no cached row can hide a change.
    A task already assigned to its holder is not this guard's business: its holder may
    still start it, and a different claimant is refused by bd itself.
    """
    if row.get('assignee'):
        return
    from claiming import CLAIM_REFUSAL, mode
    if mode(path) == 'assigned':
        raise ValueError('Refusing to claim %s: %s' % (row.get('id'), CLAIM_REFUSAL))


def _may_assign_work(root, path, actor, authority_config=None, request=None,
                     *, key_projects=None, key_principal=None):
    """Whether this caller may hand work out while the project is ``assigned`` (via decide_authority)."""
    import dispatch_authority
    try:
        ops = configured_operators(root)
    except Exception:
        ops = frozenset()
    web_ops = dispatch_authority.configured_web_operators(root, strict=False)
    owned = None
    try:
        from sessions import owners as _sess_owners
        owned = _sess_owners(path)
    except (ValueError, OSError):
        owned = None
    if authority_config is None:
        try:
            dec = dispatch_authority.decide_authority(
                backend='canonical',
                principal_evidence={
                    'actor': actor, 'authority_config': None, 'request': request,
                    'key_projects': key_projects, 'key_principal': key_principal,
                },
                area_project=path.name,
                target_project=path.name,
                target_scope='area',
                operators=ops,
                web_operators=web_ops,
                owners=owned,
            )
            return bool(dec.is_operator)
        except Exception:
            return False
    if not isinstance(request, dict) or not isinstance(request.get('authority'), dict):
        return False
    try:
        if bool(verified_web_authority(request, authority_config, CAP_COORDINATE, path.name)):
            return True
    except Exception:
        pass
    try:
        dec = dispatch_authority.decide_authority(
            backend='canonical',
            principal_evidence={
                'actor': actor, 'authority_config': authority_config, 'request': request,
            },
            area_project=path.name,
            target_project=path.name,
            target_scope='area',
            operators=ops,
            web_operators=web_ops,
            owners=owned,
        )
        return bool(dec.is_operator)
    except Exception:
        return False


def _guard_claiming_on_assignment(root, path, actor, authority_config, request, args,
                                  *, key_projects=None, key_principal=None):
    """Refuse ``--assignee``/``-a`` on create/update under ``assigned`` (review B1 + R4)."""
    if not args or args[0] not in ('create', 'update') or not _names_assignee(args):
        return
    from claiming import CLAIM_REFUSAL, mode
    if mode(path) != 'assigned':
        return
    if _may_assign_work(root, path, actor, authority_config, request,
                        key_projects=key_projects, key_principal=key_principal):
        return
    raise ValueError('Refusing to assign work through bd here: %s' % CLAIM_REFUSAL)


def _guard_open_dependency_on_claim(root,path,actor,row):
    """Refuse a claim on a task blocked by an open dependency (kittrial-5bb.293 item 3a)."""
    from work import BLOCKING_DEPENDENCY_TYPES, dependency_index, dependency_ref, open_dependency_ids, open_dependency_sentence
    deps=[]
    ids=[]
    for d in row.get('dependencies') or []:
        other_id,kind,_=dependency_ref(d)
        if kind in BLOCKING_DEPENDENCY_TYPES and other_id:
            deps.append(d);ids.append(other_id)
    if not deps:return
    # Fail CLOSED: read the other ends in ONE native read; a missing one is open.
    completed=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','--actor',actor,
                             'show',*ids,'--json'],env=native.bd_env(environment(root)),
                            capture_output=True,text=True,encoding='utf-8',timeout=60)
    try:
        others=json.loads(completed.stdout or '[]')
    except ValueError:
        others=[]
    if isinstance(others,dict):others=[others]
    by_id=dependency_index([r for r in others if isinstance(r,dict)])
    missing=[i for i in ids if i not in by_id]
    if missing:
        raise ValueError('Refusing to claim %s: it is blocked by an open dependency: `%s`. '
                         'Its status cannot be read, so the claim is refused.'
                         %(row.get('id'),'`, `'.join(missing[:5])))
    open_deps=open_dependency_ids(row,[r for r in others if isinstance(r,dict)],index=by_id)
    if open_deps:
        raise ValueError('Refusing to claim %s: %s'
                         %(row.get('id'),open_dependency_sentence(open_deps) or 'it is blocked by an open dependency'))


def _guard_record_anchor_status(root,path,args,actor,rows_read=None,attachments=None):
    """Read-before-write guard: a status change never moves a record anchor.

    A reference/proposal/settings/capability anchor is created closed on purpose and is
    hidden from work by `is_record_anchor`; the raw bd path let a contributor `reopen`
    it (or `close` a forged open one), which the record operations own (kittrial-5bb.64,
    kittrial-5bb.92 item 4). Requirement and brd-section records are deliberately NOT
    covered: they stay visible as work items, so live projects claim, close, reassign
    and defer them through this endpoint exactly as on main. Keeping requirement records
    that are not work items out of the claimable pool is kittrial-5bb.97 (a
    not-a-work-item label), designed with the jjbp coordinator (kittrial-5bb.92 review
    item 1). Any flag that moves status or assignee counts, including the short `-s`
    spellings, `--claim`, `--defer` and `--assignee` (`status_change_targets`). Runs
    under the same coordination lock as the write it guards, reads every named target in
    ONE native read, and fails closed when the target cannot be resolved: bd would
    otherwise act on the last touched issue, which this guard cannot verify. ``rows_read``,
    when given, is filled with that read, so that the next guard on this write need not read
    the same rows again (kittrial-5bb.454 r3).
    """
    request=status_change_targets(args,attachments)
    if request is None:return
    command,targets=request
    if targets is None:
        raise ValueError('Refusing %s: name exactly the issue(s) to change; bd would otherwise act on the last '
                         'touched issue, whose record-anchor status cannot be verified.'%command)
    rows=_native_anchor_rows(root,path,actor,targets)
    if rows_read is not None:rows_read.update(rows)
    for token in targets:
        canonical,row=rows[token]
        if is_record_anchor(row):
            raise ValueError('Refusing to %s %s: it is a reference/proposal/settings/capability/open-item record anchor, '
                             'whose status only its record operations may change.'%(command,canonical))
        # The merge slot is held and released only through `coordinate` (kittrial-5bb.113).
        if is_merge_slot(row):
            raise ValueError('Refusing to %s %s: %s. Its holder changes only through `coordinate`.'
                             %(command,canonical,merge_slot_sentence(canonical)))
        # A claim (or an assignee/status change that makes the row in_progress) on a
        # task blocked by an open dependency is refused, the same rule the HTTP claim
        # route and work.claimable() apply (kittrial-5bb.293 item 3a). Fails CLOSED
        # when the other ends cannot be read (item 3c).
        if command in ('claim', 'update') and _claims_the_row(args):
            _guard_open_dependency_on_claim(root,path,actor,row)
            # The per-project claiming setting (kittrial-5bb.352): under 'assigned' a
            # bare claim of an unassigned task is refused on the host route too. A call
            # that ALSO names an assignee is the hand-out case, judged by
            # `_guard_claiming_on_assignment` below (review item B1): it is not a bare
            # claim, and it is not a claim at all when the caller may assign.
            if not _names_assignee(args):
                _guard_claiming_on_claim(path,row)

def _guard_attested_decision(root,path,name,args,actor,authority_config,rows=None):
    """Read-before-write guard: a status, type or label change on an attested decision needs standing
    (kittrial-5bb.454 r2, Q1 at VERIFIED). Returns the refusal's answer, or None.

    A reopen would otherwise bring an owner's retired decision back into force with no attestation, and a retype or a
    relabel would start or stop a row being a decision. An invocation that names no exact issue is refused, because bd
    would act on the last touched issue, which this guard cannot verify. On the web the standing the row asks for; on a
    host route nobody, an operator included (admin.py decision-change). A write this cannot stop reads nothing here, and a
    status write uses the rows the status guard read, ``rows``: an ordinary write stays one read for all its rows."""
    import decision_attest
    request=decision_attest.gated_change(args)
    if request is None:return None
    command,targets,change=request
    def refused(error):
        return {'returncode':2,'stdout':'','stderr':str(error)+'\n','delegation_status':error.status}
    if targets is None:
        return refused(decision_attest.AttestRefusal(422,'Refusing %s: name exactly the issue(s) to change; bd would '
                                                         'otherwise act on the last touched issue. Nothing was written.'%command))
    if rows is None:rows=_native_anchor_rows(root,path,actor,targets)
    state=None
    if authority_config is not None:
        from http_authority import read_state
        state=read_state(authority_config.store)
    for token in targets:
        canonical,row=rows[token]
        denied=decision_attest.gate(row,project=name,journal=path,actor=actor,state=state,
                                    by_service=authority_config is not None,command=command,change=change)
        if denied is not None:return refused(denied)
    return None

def _guard_record_anchor_title(root,path,args,actor,rows=None,attachments=None):
    """Read-before-write guard: the title of a record anchor is not changed through bd (kittrial-5bb.97).

    The kit finds a reference, proposal, settings or capability record by its anchor's
    title, so a renamed anchor is a record nobody finds again. The same rows as
    `_guard_record_anchor_status` protects. Requirement and brd-section records are worked
    as tasks and are renamed like tasks.

    ``rows`` are the rows `_guard_named_rows` has just read for this write (without their
    comments). An anchor carries a record type label, so only a row with such a label can
    be one, and only those are read again, with their comments, in one native read: a
    title change on ordinary rows costs no read beyond the one every write makes
    (kittrial-5bb.113). Without ``rows`` every named row is read.
    """
    targets=title_change_targets(args,attachments)
    if targets is None:return
    if targets=='unnamed':
        raise ValueError('Refusing update --title: name exactly the issue(s) to change; bd would otherwise act on the '
                         'last touched issue, which cannot be checked for a record anchor.')
    if rows is not None:
        targets=[row['id'] for row in rows if carries_record_label(row)]
        if not targets:return
    read=_native_anchor_rows(root,path,actor,targets)
    for token in targets:
        canonical,row=read[token]
        if is_record_anchor(row):
            raise ValueError('Refusing to update the title of %s: it is a reference/proposal/settings/capability/open-item record '
                             'anchor, and its title is how the kit finds it.'%canonical)

#: bd 1.2.2's structured answer when `show ID` resolved to no single row. bd prints it both
#: for an id that does not exist and for an id that is an ambiguous prefix of several; only
#: the stderr differs ("no issue found" against "ambiguous ID ... Use more characters to
#: disambiguate"). An exact id wins over bd's substring resolver (measured), so this answer
#: means no row has exactly the id asked for (kittrial-5bb.138).
BD_NO_MATCH_ERROR='no issues found matching the provided IDs'

def _bd_read(root,path,actor,argv,resolver_absence=False,strict=False):
    """One native read for a guard: ``(rows, stderr)``, or ``(None, why)`` when the read itself failed.

    A read that times out, exits non-zero for any reason but "no issue found", or prints
    something that is not JSON is a failure, never "nothing there": the write it guards
    is then refused. An empty answer (exit 0 and no output) is a failure too: bd prints
    ``[]`` for an empty JSON list, so an empty stdout means the read did not answer, and
    reading it as "no such id" let ``create --id NEW`` replace a row the read had not
    seen (kittrial-5bb.135, after review 01a10c0b).

    ``resolver_absence`` is for the ``create --id`` existence check: it additionally reads
    bd's own structured no-match answer as an absence, which is what makes the check exact.
    With ``p-abc`` and ``p-abd`` present, ``show p-ab`` answers rc 1 with that object and
    "ambiguous ID" on stderr, and no row has exactly ``p-ab``, so the create proceeds as it
    did before kittrial-5bb.135; any other non-zero exit still fails closed. The object means
    absent only at exactly rc 1 and only when ``resolver_absence`` asks for it: rc 0 with an
    error object is a failed read. A strict guard read also reads the object at rc 1 as an
    absence (kittrial-5bb.260 F1), only so that its refusal can name the token: every strict
    caller turns an absence into a refusal, so no write follows from it (kittrial-5bb.138
    items ``rc0`` and ``absence-pins``).
    """
    try:
        p=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','--actor',actor,*argv],env=native.bd_env(environment(root)),capture_output=True,text=True,encoding='utf-8',timeout=60)
    except subprocess.TimeoutExpired:
        return None,'the read of the tasks timed out'
    said=(p.stderr or '').strip()
    if not (p.stdout or '').strip():
        if p.returncode and 'no issue found' in said:
            # kittrial-5bb.260 (mutants): this branch and the no-match-object branch
            # below are REDUNDANT layers by design - one answer shape comes on stderr
            # with no stdout, the other as the resolver's rc-1 object on stdout - and
            # nothing pins them separately because they fail closed together in the
            # native tests; a change to one must keep its sibling in step.
            return [],said                      # bd's own "that id does not exist" answer
        if p.returncode:
            return None,'bd could not read the tasks (%s)'%(said[-200:] or 'exit %d'%p.returncode)
        # Exit 0 with no output: bd prints `[]` for an empty JSON list, so this read did
        # not answer. Reading it as "no such id" accepted `create --id NEW` (kittrial-5bb.135).
        return None,'bd gave no answer (%s)'%(said[-200:] or 'exit %d'%p.returncode)
    try:answer=record_json.loads(p.stdout)
    except ValueError:return None,'bd gave an unreadable answer'
    resolver_answer=isinstance(answer,dict) and answer.get('error')==BD_NO_MATCH_ERROR
    # A structured error object is an answer only at the exit code bd uses for it (1 for the
    # resolver's no-match object). rc 0 with an error object, or the no-match object with any
    # other exit code, is a failed read: the rule is exactly "rc 1 and the exact no-match
    # object means absent, anything else refuses" (kittrial-5bb.138 item rc0).
    if isinstance(answer,dict) and 'error' in answer and p.returncode!=1:
        return None,'bd could not read the tasks (%s)'%(said[-200:] or 'exit %d'%p.returncode)
    rows=[answer] if isinstance(answer,dict) else answer
    if not isinstance(rows,list):return None,'bd gave an unreadable answer'
    if strict and any(not isinstance(row,dict) or not isinstance(row.get('id'),str) for row in rows):
        if resolver_answer and p.returncode==1:
            # kittrial-5bb.260 F1: bd's exact no-match object at rc 1 is an ABSENCE, not
            # a failed read - reading it as absence here (exactly as the create --id
            # existence check below does) lets _resolve_rows name the token in its
            # refusal instead of answering 'an incomplete answer'. The guarded write
            # still refuses; only the sentence changes.
            return [],said
        return None,'bd gave an incomplete answer'
    rows=[row for row in rows if isinstance(row,dict) and isinstance(row.get('id'),str)]
    if p.returncode and not rows and 'no issue found' not in said and not (resolver_absence and resolver_answer and p.returncode==1):
        return None,'bd could not read the tasks (%s)'%(said[-200:] or 'exit %d'%p.returncode)
    return rows,said

def _resolve_rows(root,path,actor,tokens,strict=False):
    """The rows bd resolves ``tokens`` to: ``(rows, problem)``.

    One native read for all of them. bd answers with the rows it found and names the
    others on stderr; when the count does not account for every token, each is read by
    itself so the refusal can name the one at fault. ``problem`` is set when a token
    does not resolve to exactly one row, or when a read failed.
    """
    # A token that starts with a dash would be read by bd as a flag of `show`; the lone dash is an id to bd.
    for token in tokens:
        if not isinstance(token,str) or not token.strip() or (token.startswith('-') and token!='-'):
            return [],'%s is not a task id'%shown_token(token)
    rows,said=_bd_read(root,path,actor,['show',*tokens,'--json'],strict=strict)
    if rows is None:return [],said
    if len({row['id'] for row in rows})==len(tokens) and 'no issue found' not in said:return rows,None
    found=[]
    for token in tokens:
        rows,said=_bd_read(root,path,actor,['show',token,'--json'],strict=strict)
        if rows is None:return [],said
        if len(rows)!=1:return [],'%s does not name exactly one task'%shown_token(token)
        found.append(rows[0])
    return found,None

def _guard_new_id(root,path,name,new_id,actor):
    """``create --id``: the id must be this project's, in bd's own lower-case shape, and must not exist.

    bd 1.2.2 answers ``create TITLE --id EXISTING`` with rc 0 and REPLACES that row: the
    title is the new one, description, acceptance criteria, notes and assignee are
    emptied, status goes back to open and priority to the default (measured; review
    01a10c0b). On the merge slot that also freed a held slot. An explicit id that does
    not exist stays allowed.

    The existence read is ``show``, because ``list --all --id`` does not see every row
    class: an ephemeral row (``create --ephemeral``) and a gate row are both absent from
    it, and ``create --id`` replaced the ephemeral row in the review (kittrial-5bb.135).
    ``show`` answers for both (measured on bd 1.2.2), so the check asks it and refuses on
    an EXACT id match only: bd resolves an id from any substring, and a row merely near
    the name is not the row ``create --id`` would replace. bd answers an id that is an
    ambiguous prefix of several rows with rc 1 and its structured no-match object, and an
    exact id wins over that resolver (measured), so ``resolver_absence`` reads the
    ambiguous answer as "no row has exactly this id" and lets the create proceed; with
    ``p-abc`` and ``p-abd`` present, ``create --id p-ab`` made the row before
    kittrial-5bb.135 and does again (kittrial-5bb.138). Ids are case-sensitive to bd, so
    the shape rule is what keeps a look-alike that differs only in case from being made.
    """
    shown=shown_token(new_id)
    if is_merge_slot_id(new_id) or any(is_merge_slot_id(new_id[:cut]) for cut,ch in enumerate(new_id) if ch=='.'):
        raise ValueError('Refusing create --id %s: that id belongs to a merge slot, an internal record. Nothing was written.'%shown)
    # bd files an id with a trailing dot or hyphen as a child of the row it looks like
    # (`VICTIM.` made a row of that exact id filed under VICTIM; kittrial-5bb.135), so the
    # last character must be a letter or digit.
    if not re.fullmatch(re.escape(name)+r'-[a-z0-9](?:[a-z0-9.-]{0,94}[a-z0-9])?',new_id):
        raise ValueError('Refusing create --id %s: an explicit id is %s-NAME in lower-case letters, digits, dots and hyphens, ending in a letter or digit. Nothing was written.'%(shown,name))
    rows,said=_bd_read(root,path,actor,['show',new_id,'--json'],resolver_absence=True)
    if rows is None:
        raise ValueError('Refusing create --id %s: could not check whether a task with that id exists (%s). Nothing was written.'%(shown,said))
    if any(row['id']==new_id for row in rows):
        raise ValueError('Refusing create --id %s: a task with that id exists, and bd would replace its title, description, status and assignee. Choose another id, or use update. Nothing was written.'%shown)

def _guard_named_rows(root,path,name,args,attachments,actor,strict=False):
    """Every contributor write must name the rows it writes, and none may be the merge slot.

    ``write_targets`` (reserved_comments) says which tokens of the command name rows and
    refuses the forms whose rows are not named: no id (bd would use the last touched
    row), ``close --claim-next`` and ``--continue`` (bd chooses the row), creation from a
    file. Every named token is then resolved through bd, because bd resolves an id from
    any substring of it; a token bd cannot resolve to one row, or a read that fails,
    refuses the write. Runs under the project's coordination lock, which every write
    through this endpoint holds, so no row named here is made or replaced by another
    such write between the read and the write. A host `bd` run outside the kit takes no
    such lock.
    """
    request=write_targets(args,attachments)
    if request is None:return
    command=request['command']
    if request['new_id'] is not None:_guard_new_id(root,path,name,request['new_id'],actor)
    if request['refusal']:
        raise ValueError('Refusing %s: %s. Nothing was written.'%(command,request['refusal']))
    if not request['targets']:return
    rows,problem=_resolve_rows(root,path,actor,request['targets'],strict=strict)
    if problem:
        # kittrial-5bb.260 F1: a RESOLUTION problem (a mistyped or ambiguous id) gets no
        # lifecycle advice - naming the token is the whole remedy for a typo; the advice
        # stays on every other strict problem, where the dedicated lifecycle action is.
        resolution=('does not name exactly one task' in problem or 'is not a task id' in problem)
        advice=(' '+raw_lifecycle.ADVICE) if strict and not resolution else ''
        refusal=raw_lifecycle.Refusal if strict else ValueError
        raise refusal('Refusing %s: %s, so the rows this would write are not known. Name each task by its id. Nothing was written.%s'%(command,problem,advice))
    slot=name+MERGE_SLOT_SUFFIX
    for row in rows:
        if row['id']==slot or is_merge_slot(row):
            if status_change_targets(args) is not None:
                # A claim, a close, a reopen, an assignment: the sentence these have had since the first delivery.
                raise ValueError('Refusing to %s %s: %s. Its holder changes only through `coordinate`.'
                                 %(command,row['id'],merge_slot_sentence(row['id'])))
            raise ValueError('Refusing %s on %s: %s. Nothing but `coordinate` writes it; its merge-create operation repairs a damaged slot.'
                             %(command,row['id'],merge_slot_sentence(row['id'])))
    return rows

def guarded_write(root,request,journal,effect,**options):
    """``run_guarded``, after the server's configuration has been read (kittrial-5bb.156).

    Every write that reserves an operation identity needs ``deployment.private.json``: bd
    takes its password from it. Read for the first time inside the guarded write, a file cut
    short or closed to this user left the operation "outcome unknown" with nothing written,
    and its idempotency key unusable until that expired (seen on real bd). Read here, it
    refuses the write with nothing done and nothing reserved. The password is asked for as
    well as the file: a file that parses and has none failed in the same place (seen on real
    bd too). Only these writes read it ahead of time: an action that needs nothing from the
    file is not stopped by its damage, and one that reads it on the way fails there, as it
    always did.
    """
    # Whatever is at the name, or nothing: a file that is missing, a directory, a dangling
    # link or a FIFO failed in the same place as a damaged one, after the reservation
    # (review of revision 2). No write of this kind works without the file.
    deployment_document(root/'deployment.private.json')
    deployment_password(root)
    return run_guarded(request,journal,effect,**options)

def configuration_fault(root,error):
    """Whether ``error`` is a failure to read the server's own configuration file.

    The kit's class for a file that is not JSON, not text or not an object; and an
    ``OSError`` that names that file (it cannot be opened: closed to this user, a directory,
    gone while the service runs).
    """
    if isinstance(error,ConfigurationUnreadable):return True
    if not isinstance(error,OSError) or isinstance(error,TimeoutError):return False
    try:return Path(os.fsdecode(error.filename))==Path(root)/'deployment.private.json'
    except (TypeError,ValueError):return False       # it names no file, or a descriptor

def tracker_actors(root,path,before=None,own=()):
    """The names this project's tracker already holds as an author or assignee, older than
    ``before`` (all of them when it is None); kittrial-5bb.188 item 1.

    One ``bd export --all`` for the project, through the same read ``admin.py
    credential-actors`` makes: a bd process that opens the project's database. That is the
    cost of judging a plain name by the rows it has, and it is paid where the rule is
    applied, never by every write (docs/HTTP_DEPLOYMENT.md says so). What depends on it:
    ``reserved_actors`` feeds the tracker names to the worker-credential name rule on every
    HTTP-path write (``descriptor_actor_denial``, kittrial-5bb.184/188) and to the
    ``actor-standing`` rows read the web service makes when it issues a credential, so a
    read that fails blocks every write under a plain name and every issue, for the whole
    project.

    Rows are parsed with the row bound of kittrial-5bb.141 (``record_json.loads_rows``,
    ``ROW_NESTING_MAX`` 750), not the 64-level record-comment guard that used to refuse
    this read on one row nested 65 levels (kittrial-5bb.221): a row nested up to 750
    levels parses normally and its own author, assignee and comment names count. ANY row
    that cannot be parsed -- unparseable text, deeper than 750, a line cut short -- still
    refuses the whole read exactly as before: an unreadable row may be the row that holds
    the name, and a name the tracker might hold must not become issuable or writable
    through a worker credential (revision-2 review item 1: a comment holding U+0085, or
    751-level metadata, hid a row's author and a credential under that name was issued and
    wrote). A marked row never counts as the project's merge slot: its id can be recovered
    from text nobody has read, and the whole-read proof must rest on a row that was read.

    A tracker that cannot be read raises ``actor_names.TrackerUnreadable`` -- a bd that
    exits nonzero, or text that is not rows at all --, a read that came back holding a row
    that cannot be parsed raises ``actor_names.TrackerRowsUnreadable`` (its own sentence
    naming the row ids and the operator repair, never "try again shortly"; kittrial-5bb.243
    item N7), and a read that came back without the
    project's merge slot raises ``actor_names.TrackerMergeSlotMissing``: every project this
    kit makes holds that slot, and a missing slot is what the merge-create operation
    repairs, so it must not be answered as the transient fault "try again shortly"
    (kittrial-5bb.188 review of item 1, revision-3 item 3; kittrial-5bb.202 item 1). A read
    that answered no rows at all, the plain ``bd init`` shape, is one of the missing-slot
    cases, not a failed read: bd exited 0 and said nothing, so the tracker was read and the
    absent thing is the slot row (kittrial-5bb.202 review `documents-say-the-old-answer`;
    the empty-project decision is recorded in the lane plan and docs/HTTP_DEPLOYMENT.md).
    A project whose metadata records no Dolt server coordinates is not read at all: bd would
    fall back to an embedded database there, so that answer is the same host fault, never the
    empty-project decision (kittrial-5bb.202 rev-3 item 2, review F2).
    ``own`` are the lifetimes of earlier credentials of the same name whose rows are not
    held against this one (item 3)."""
    import actor_names
    from admin import run_bd,server_metadata_fault
    # The SAME guard ``admin.project_merge_slot_state`` uses, for the same reason: without the
    # Dolt server coordinates and ``dolt_mode`` server recorded in ``.beads/metadata.json`` bd falls back to an EMBEDDED
    # database, creates ``.beads/embeddeddolt`` and exits 0 having printed nothing. That answer
    # is not this project's tracker at all, so it is the host fault and never the empty-project
    # missing-slot answer: reading it as "no rows at all" answered 503 merge_slot_missing and
    # advised a merge-create that then fails (kittrial-5bb.202 review of revision 2, F2).
    try:
        from admin import read_regular_text
        metadata=json.loads(read_regular_text(path/'.beads'/'metadata.json'))
    except (OSError,ValueError,UnicodeError):
        metadata=None
    if server_metadata_fault(metadata) is not None:
        raise actor_names.TrackerUnreadable()
    try:
        text=run_bd(root,path.name,['export','--all'])
        rows=record_json.loads_rows(text)
    except (subprocess.SubprocessError,OSError,ValueError,RecursionError):
        # bd could not answer, or answered something that is not rows: a host fault, never an
        # empty tracker and never a rejection of the caller's request.
        raise actor_names.TrackerUnreadable()
    offending=[row for row in rows if not isinstance(row,dict) or row.get('malformed')]
    read_any_row=any(isinstance(row,dict) and not row.get('malformed') for row in rows)
    if offending and read_any_row:
        # One unreadable row refuses the whole read (not only its own names): the row may be
        # the one that holds the name, and an unreadable row's id never proves the slot
        # (kittrial-5bb.221). TrackerRowsUnreadable, not the bare fault: the row will not
        # read again until an operator repairs it, so the answer names the row ids and the
        # repair instead of "try again shortly" (kittrial-5bb.243 item N7).
        raise actor_names.TrackerRowsUnreadable(
            row.get('id') if isinstance(row, dict) else None for row in offending)
    if offending or (not rows and text.strip()):
        # Nothing rows-like came back at all: text that is not rows, the same failed read,
        # not an empty tracker and not a row an operator can repair (kittrial-5bb.202 rev-3
        # item 4: the transient fault, never the missing-slot answer).
        raise actor_names.TrackerUnreadable()
    if not any(is_merge_slot(row) for row in rows):
        # Zero rows (a plain `bd init`: the read succeeded and the tracker holds nothing,
        # so what is absent is the merge-slot row) or rows without the slot row: only an
        # operator's merge-create puts it back (kittrial-5bb.202 item 1).
        raise actor_names.TrackerMergeSlotMissing()
    return actor_names.tracker_names(actor_names.tracker_marks(rows),before,own)

def reserved_actors(root,path,rows=False,own=()):
    """The names a worker credential's namespace may not be, as this host has them: the
    project's registered session actors, the installation's operator and verifier lists, and
    (only when ``rows`` asks for it) the project's tracker rows.

    ``rows`` is False (no tracker read, the cheap rule), True (every row, for a name being
    issued) or the instant the credential was issued, so that a credential's own rows are
    not held against it. ``own`` are the earlier same-name credentials' lifetimes whose rows
    are not held either (kittrial-5bb.188 item 3)."""
    from sessions import registered_actors
    names={'sessions':registered_actors(path),'operators':sorted(configured_operators(root)),
            'verifiers':sorted(configured_verifiers(root))}
    if rows:
        names['authors']=sorted(tracker_actors(root,path,None if rows is True else rows,own))
    return names

def assignee_identities(root,path,authority_config=None,web_state=True,state=None):
    """Read the identities available for display labels and operator reports.

    ``{'entries': [{'actor', 'name', 'kind'}, ...], 'complete': bool}``. The project's
    session registry is always read. When ``web_state`` is true and the live authority
    document is readable -- the service store the HTTP service already passes, else the
    installation's default ``http-state.json`` -- the accounts, agents and worker
    credentials of this project are added. A failed web read leaves native session labels.
    """
    try:
        from sessions import read_registry
        registry=read_registry(path)
    except (ValueError,OSError):
        registry=None
    # ``state``: the authority document the caller already parsed for this read (kittrial-5bb.592 r5).
    if not web_state:
        state=None
    elif state is None:
        store=authority_config.store if authority_config is not None else (root/'http-state.json')
        try:
            import http_authority
            state=http_authority.read_state(store)
        except Exception:                # absent, unreadable or unsupported: sessions only
            state=None
    return {'entries': _assignee_identity_entries(path.name, registry, state),
            'complete': isinstance(state, dict)}

def _assignee_identity_entries(project, registry, state, *, include_ineligible=False):
    """Collect project identities for exact ids and display-name collision checks."""
    entries = [{'actor': record.get('actor'), 'name': record.get('name'), 'kind': 'session'}
               for record in ((registry or {}).get('records') or {}).values()
               if isinstance(record, dict)]
    if isinstance(state, dict):
        members=(state.get('memberships') or {}).get(project) or {}
        for user_id,user in (state.get('users') or {}).items():
            if isinstance(user,dict) and (user_id in members or user.get('superuser')):
                entries.append({'actor':user_id,
                                'name':user.get('display_name') or user.get('username'),
                                'kind':'account'})
        for agent_id,agent in (state.get('agents') or {}).items():
            if not isinstance(agent,dict):
                continue
            in_project = project in (agent.get('projects') or [])
            if not in_project and (include_ineligible or agent.get('owner') not in members):
                continue
            if include_ineligible or agent.get('enabled', True):
                entries.append({'actor':agent_id,'name':agent.get('name'),'kind':'agent'})
        for credential in (state.get('credentials') or {}).values():
            if not isinstance(credential,dict) or credential.get('agent_id'):
                continue
            if credential.get('project_id') != project or (credential.get('revoked') and not include_ineligible):
                continue
            entries.append({'actor':credential.get('actor') or credential.get('user_id'),
                            'name':credential.get('name'),'kind':'worker'})
    return entries

def assignee_display_names(root,path,authority_config=None,state=None):
    """``{actor id: display name}`` for LABELS only (kittrial-5bb.333).

    Actor -> name. It is used to render ``NAME (ACTOR id)`` now that an assignment stores
    the actor id; it is never consulted for an ownership, claim or move decision. No
    tracker read: the identities come from the registry and the live authority document.
    """
    found=assignee_identities(root,path,authority_config,state=state)
    return {entry['actor']:entry['name'] for entry in found['entries']
            if isinstance(entry.get('actor'),str) and entry.get('actor')
            and isinstance(entry.get('name'),str) and entry.get('name')}

def _assignee_export_rows(root,path):
    """One COMPLETE read of the project's tracker rows, or a refusal.

    The "has ever acted" set is built from these rows, so a partial read is a refusal:
    a row that cannot be parsed might be the one that carries the requested value as its
    assignee or author, and resolving past it could rename an actor that has acted here.
    """
    from admin import run_bd
    try:
        text=run_bd(root,path.name,['export','--all'])
        rows=record_json.loads_rows(text)
    except (subprocess.SubprocessError,OSError,ValueError,RecursionError) as error:
        raise ValueError('the project rows could not be read (%s)' % type(error).__name__) from None
    if not isinstance(rows,list) or any(not isinstance(row,dict) or row.get('malformed') for row in rows):
        raise ValueError('the project rows could not be read completely')
    return rows

_WEB_ASSIGNMENT_ROSTER_UNAVAILABLE = ('The assignee cannot be checked because the web roster could not be read. '
                                      'Use a known native actor id or retry when the roster is available. '
                                      'Nothing was assigned.')

def _assignment_rosters(root, path, authority_config, *, now=None):
    """Return collision candidates and the eligible targets from one project snapshot."""
    from admin import resolve_http_state_path
    from http_authority import AuthorityDenied, CAP_TASKS, read_state
    from sessions import read_registry
    from task_assignment import AssignmentError, eligible_roster, standing_allowed

    try:
        registry = read_registry(path)
    except (ValueError, OSError):
        raise AssignmentError(503, 'The project session roster cannot be read. Nothing was assigned.') from None
    native_route = authority_config is None
    try:
        if native_route:
            store, _ = resolve_http_state_path(root, strict=True)
            if store is None:
                return _assignee_identity_entries(path.name, registry, None), None
            authority_config = AuthorityConfig(str(store))
        state = read_state(authority_config.store)
    except (AuthorityDenied, OSError, ValueError, RecursionError):
        raise AssignmentError(503, _WEB_ASSIGNMENT_ROSTER_UNAVAILABLE) from None

    project = path.name
    projects = state.get('projects')
    if native_route and isinstance(projects, dict) and project not in projects:
        return _assignee_identity_entries(project, registry, None), None

    def worker_allowed(target, credential_id, credential):
        target_request = {'project': project, 'actor': target, 'authority': {
            'via': 'credential', 'user_id': credential.get('user_id'),
            'credential_id': credential_id, 'project': project, 'capability': CAP_TASKS}}
        return standing_allowed(descriptor_actor_denial(
            target_request, authority_config, lambda rows=False, own=(): reserved_actors(root, path, rows, own)))

    eligible = eligible_roster(state, project, registry, now=now, worker_actor_allowed=worker_allowed)
    return _assignee_identity_entries(project, registry, state, include_ineligible=True), eligible

def assignee_name_index(root, path, entries):
    """The one assignment-time resolver index.

    Every actor that has ever acted in the project -- anything stored as an assignee, an
    author or a ``created_by``, plus every registry actor -- is added as an EXACT actor
    id, so a display name that spells one of them can never rename it. This index is used
    only to resolve a value that is about to be WRITTEN; no reader of a stored assignee
    consults it.
    """
    import assignee_names
    from sessions import used_actors
    actors=set()
    for row in _assignee_export_rows(root, path):
        actors.update(used_actors(row))
    return assignee_names.index(entries, actors)

def _listed_operator(actor,root,path):
    """Whether ``actor`` is a listed operator of this installation (the host assignment case)."""
    from review_workflow import listed_operator_actor, operator_owners
    try:
        operators = configured_operators(root)
    except (ValueError,OSError):
        return False
    try:
        return bool(listed_operator_actor(actor,operators,operator_owners(path)))
    except (ValueError,OSError):
        return False

def _resolved_bd_assignee(root,path,authority_config,args):
    """Resolve an explicit native create or update assignee before the write.

    Every caller uses the same roster and complete tracker export for exact
    IDs in history. One export serves all assignee values in a write. An exact
    eligible ID is stored unchanged, and a unique name must resolve to an
    eligible actor. Writes with an omitted assignee or only explicit clears
    skip the roster and export.
    """
    if not args or args[0] not in ('create', 'update'):
        return args,None
    slots = [(position, offset) for flag, position, offset in bd_flag_value_slots(args)
             if flag in _ASSIGNEE_FLAGS and args[position][offset:]]
    if not slots:
        return args,None
    import assignee_names
    from http_authority import http_actor_id
    from task_assignment import AssignmentError
    entries, roster = _assignment_rosters(root, path, authority_config)
    try:
        index=assignee_name_index(root, path, entries)
    except ValueError as error:
        raise ValueError('The assignee cannot be checked against the actors that have acted '
                         'in this project: %s. Nothing was written; write one exact actor id, '
                         'or retry when the project can be read.' % error) from None
    rewritten=list(args)
    notes=[]
    identities = {entry['actor'] for entry in entries}
    eligible = {entry['actor'] for entry in roster or ()}
    for position, offset in slots:
        value = args[position][offset:]
        known_value = value in index['by_actor'] or value in index['by_name']
        if roster is None and (http_actor_id(value) is not None or not known_value):
            raise AssignmentError(503, _WEB_ASSIGNMENT_ROSTER_UNAVAILABLE)
        picked = assignee_names.resolve(value, index)
        target = picked['actor']
        listed_identity = target in identities or http_actor_id(target) is not None
        if roster is not None and listed_identity and target not in eligible:
            raise assignee_names.NameRefusal('The target is not currently eligible in this project; nothing was assigned.')
        if picked['resolved']:
            rewritten[position] = args[position][:offset] + target
            notes.append(picked['sentence'])
    return rewritten,(' '.join(notes) if notes else None)

#: The actions that exist only for the web service: they name no existing project.
#: ``host-coordination`` and ``host-projects`` are reads for the web interface (kittrial-5bb.198,
#: host_reads.py): the operator list, the project's session names and the runtime's projects,
#: which a bound key is not told. ``web-switches`` (kittrial-5bb.434) is the installation switches
#: read the HTTP route serves under CAP_COORDINATE; it checks no capability itself, so no bound key
#: may name it.
SERVICE_ONLY_ACTIONS=('create-project','project-creations','creation-standing','web-merge-slot','web-lifecycle','web-release','web-guidance',
                      'web-standards','assignee-followon','host-coordination','host-projects','assignment-roster','task-assign','task-release',
                      'task-file','room-decision','delegation','decision-attest','web-switches','wait-snooze')

def key_project_refusal(request,key_projects):
    """Refuse, for a key bound to projects, a request that is not for one of them.

    Rule 1 of docs/COORDINATORS_PER_PROJECT_DESIGN.md (kittrial-5bb.193). ``key_projects``
    comes from the endpoint's own launch flags (``--key-project``, which only the forced
    command of an authorized_keys line passes) and is None for every other caller, who is
    not looked at. It is asked before anything else in ``execute``: nothing of another
    project is read, and the answer for another project is the answer for a project that
    does not exist, so a bound key cannot tell the two apart.
    """
    if key_projects is None:return
    action=request.get('action') if isinstance(request,dict) else None
    if action in SERVICE_ONLY_ACTIONS:
        raise ValueError('%s is available only to the web service'%action)
    project=request.get('project') if isinstance(request,dict) else None
    if not isinstance(project,str) or project not in key_projects:
        raise ValueError('Unknown/uninitialized project')

def _ssh_snooze_identity(actor,operators,key_principal,owners=None):
    """Verify SSH waiting-snooze authority and return ``(verified_actor, verified_principal)``.

    Requires a principal-bound SSH key (``--key-principal``): unbound and project-only keys
    are refused (403) so a self-declared ``--actor`` can never claim operator standing or
    evade anti-self-suppression. Verifies that ``actor`` is bound to ``key_principal`` in the
    project's session ownership map (matching ``key_principal_refusal``) and checks operator
    standing on that verified actor through ``review_workflow.listed_operator_actor``.
    """
    import wait_snooze
    from review_workflow import listed_operator_actor, owner_map
    if not isinstance(key_principal, str) or not key_principal:
        raise wait_snooze.SnoozeRefusal(
            403, 'A principal-bound SSH key (--key-principal) is required to snooze a wait over SSH. Nothing was written.'
        )
    if not isinstance(actor, str) or not actor:
        raise wait_snooze.SnoozeRefusal(
            403, 'A verified registered actor is required to snooze a wait over SSH. Nothing was written.'
        )
    try:
        mapping = owner_map(owners)
    except (ValueError, OSError):
        raise wait_snooze.SnoozeRefusal(
            403, 'The project session registry cannot be read to verify SSH snooze identity. Nothing was written.'
        ) from None
    if not isinstance(mapping, dict) or mapping.get(actor) != key_principal:
        raise wait_snooze.SnoozeRefusal(
            403, 'This SSH key is not bound to actor %s in this project. Nothing was written.' % actor
        )
    if not listed_operator_actor(actor, operators, mapping):
        raise wait_snooze.SnoozeRefusal(
            403, 'Listed operator authority required to snooze a wait over SSH. Nothing was written.'
        )
    return actor, key_principal


def lanes_scope_for(actor,operators,key_principal,owners=None,key_projects=None,*,via_ssh=None):
    """The lanes read's route isolation (kittrial-5bb.263 + R5-04): ``'all'`` or ``'own'``."""
    import dispatch_authority
    if key_principal is None:
        if key_projects is not None or dispatch_authority.is_via_ssh(via_ssh, key_projects, key_principal):
            return 'own'
        return 'all'
    from review_workflow import listed_operator_actor
    try:
        allowed=listed_operator_actor(actor,operators,owners)
    except (ValueError,OSError):
        allowed=actor in set(operators or ())
    return 'all' if allowed else 'own'

def lanes_scope_requested(scope,requested):
    """``scope``, narrowed to ``'own'`` when the request asks for it (kittrial-5bb.263).

    A caller that already holds the cross-lane view may ask for the CONTRIBUTOR view of it:
    the web service calls this endpoint without a bound key, so its own route asks for
    ``'own'`` explicitly when its viewer is neither an owner nor a coordinator. Only the
    narrowing is honoured -- ``'all'``, a missing field or anything else leaves the scope
    this endpoint computed for its own caller alone -- so no request data can widen a bound
    key's view of the board.
    """
    return 'own' if requested=='own' else scope

def key_principal_refusal(request,path,key_principal):
    """Refuse, for a key bound to a principal, a request whose actor that principal does not own.

    Rule 2 of docs/COORDINATORS_PER_PROJECT_DESIGN.md (kittrial-5bb.194). ``key_principal``
    comes from the endpoint's own launch flags (``--key-principal``, which only the forced
    command of an authorized_keys line passes) and is None for every other caller, who is
    not looked at. A session registration is the one exception: it makes the new actor the
    key's principal's, so it is answered before that actor exists (sessions.execute writes
    the entry). Every other action must name an actor the project's registry gives to this
    principal; an actor with no entry has no principal, so a bound key cannot act as it.
    """
    if key_principal is None:return
    action=request.get('action') if isinstance(request,dict) else None
    args=request.get('args') if isinstance(request,dict) else None
    if action=='session' and isinstance(args,list) and args[:1]==['register']:return
    actor=request.get('actor') if isinstance(request,dict) else None
    from sessions import owners
    owned=owners(path)
    if not isinstance(actor,str) or owned.get(actor)!=key_principal:
        raise ValueError('This key is bound to principal %s and may act only as actors that principal '
                         'registered in this project; %s is not one of them'
                         % (key_principal,actor if isinstance(actor,str) and actor else repr(actor)))

#: The acceptance commands a confined coordinator may run through the endpoint (slice 3 of
#: docs/COORDINATORS_PER_PROJECT_DESIGN.md, kittrial-5bb.195). They are the host commands of
#: admin.py that rest on the operator allowlist, reachable here only because a bound key makes
#: the actor the server's fact instead of the caller's own word (rules 1 and 2, kittrial-5bb.193
#: and .194). Voiding, reverting, reconciling, backups, retiring and the rollout switches are
#: deliberately absent (James's answer to question 5, 2026-10-07).
COORDINATOR_COMMANDS=('guidance-set','guidance-clear','guidance-status','reference-apply',
                      'capability-apply','capability-verify','proposal-review','proposal-decide',
                      'handoff','set-onboarding','followon','fault-clear','delegation-record')
#: The coordinator commands that only read (no journal, no server time; the read takes the
#: project's coordination lock, exactly as the host command does).
COORDINATOR_READS=('guidance-status',)
#: The coordinator commands whose attachment is plain text rather than a JSON payload.
COORDINATOR_TEXTS=('guidance-set','set-onboarding')
#: The payload ``operation`` values ``reference-apply`` and ``capability-apply`` may carry
#: through this route (review of 958e883, item 1; the owner decision of 2026-10-09 on
#: kittrial-5bb.238). ``accept`` is the ONLY one: a record reaches this route only after
#: somebody proposed it as a draft, so every acceptance has a recorded proposal before it (two
#: attributed steps; that proposer and accepter differ is NOT checked here). ``draft`` - the
#: library's direct accepted revision 1, which
#: creates a key that did not exist already accepted, on one party's own word - is refused
#: here and stays with the installation operator on the host (``admin.py reference-apply`` /
#: ``admin.py capability-apply``). The host command's operator route also allows ``retire`` on
#: a capability, the only route that withdraws an accepted entry, and ``propose``/``revise``
#: are the contributor route; both stay off this surface. ``incorporated`` is not an
#: entry-apply operation at all: it is a proposal disposition state reached through
#: ``proposal-review``/``proposal-decide``, so it is neither allowed nor needed here.
COORDINATOR_APPLY_OPERATIONS=('accept',)

def onboarding_directory_refusal(target):
    """The one sentence both ``ONBOARDING.md`` directory checks answer with.

    The pre-check and the refusal inside ``coordinator_effect`` have to say the same thing, and
    say it the same way, because either can answer the same request depending on nothing the
    caller can see: whether a directory was put there before or after the project lock was
    waited for (kittrial-5bb.259 item 1).
    """
    return ValueError('Project onboarding cannot be written: %s is a directory, not a file. '
                      'Remove the directory, or write the document by hand on the host. '
                      'Nothing was written.'%target.name)

def coordinator_refusal(request,root,key_principal):
    """Refuse the coordinator acceptance commands unless the caller is a key bound to a principal
    whose actor is on this installation's operator list (or, for ``capability-verify``, verifiers).

    Slice 3 of docs/COORDINATORS_PER_PROJECT_DESIGN.md. ``key_principal`` is passed only by the
    forced command of a bound authorized_keys line (kittrial-5bb.194); the actor has already
    been checked to be one the project's registry gives to that principal, so the operator
    allowlist is asked of a name the server chose, not of a name the caller typed. An
    installation that configures nothing sends no ``--key-principal``: this surface is then
    unreachable and every other action behaves exactly as it did.
    """
    if key_principal is None:
        raise ValueError('These are the acceptance commands of a confined coordinator: they need an SSH key '
                         'bound to a principal (--principal on its authorized_keys line), so that the actor is '
                         'the server\'s fact and not the caller\'s word. This request names no principal, so '
                         'nothing was changed; run the matching admin.py command on the host instead.')
    args=request.get('args') if isinstance(request,dict) else None
    command=args[0] if isinstance(args,list) and args and isinstance(args[0],str) else None
    actor=request.get('actor') if isinstance(request,dict) else None
    # The verifiers list may also record a capability check, as the host command allows.
    if command=='capability-verify' and actor in configured_verifiers(root):return
    from keyed_records import require_configured_operator
    require_configured_operator(actor,configured_operators(root),
                                'run %s through the endpoint'
                                %(command if command else 'a coordinator command'))

def coordinator_operation_refusal(command,where,operation,in_batch=False):
    """One sentence for a payload operation this route does not carry (kittrial-5bb.238).

    ``where`` says where the operation was found: ``carries`` for the single payload, or
    ``items[2] carries`` for one item of a batch. ``draft`` gets its own sentence, because it
    is the one operation a caller may expect from the host command: through this route a
    record is accepted only after somebody proposed it, so the direct accepted revision 1
    (a key created already accepted, on one party's own word) stays on the host. A batch item
    carries no operation of its own whatever the value - the batch itself is the acceptance -
    and that has its own sentence too.
    """
    if operation=='draft':
        return ('coordinator %s %s operation %r: a new record is proposed first (capability propose / '
                'ref propose) and then accepted, or created directly by the installation operator on the '
                'host (admin.py %s with operation draft). Nothing was written.'
                %(command,where,operation,command))
    if in_batch:
        return ('coordinator %s %s operation %r; a batch item carries no operation of its own - the batch '
                'itself is the acceptance, and %s is the only operation this route carries. Nothing was '
                'written.'%(command,where,operation,', '.join(COORDINATOR_APPLY_OPERATIONS)))
    return ('coordinator %s %s operation %r; this route carries only %s. Nothing was written.'
            %(command,where,operation,', '.join(COORDINATOR_APPLY_OPERATIONS)))

def coordinator_apply_refusal(payload,command):
    """Refuse a payload operation ``reference-apply``/``capability-apply`` is not meant to carry.

    The check is on the PAYLOAD, before the library is called, for the single form and the
    ``items`` batch alike, so a payload can never carry an operation the route does not name
    (review of 958e883, item 1: ``operation: retire`` reached ``apply_native(operator=True)``
    and superseded an accepted capability). ``accept`` is the only operation carried here (the
    owner decision of 2026-10-09 on kittrial-5bb.238): ``draft``, the direct accepted
    revision 1, is refused with its own sentence. The host commands are unchanged.
    """
    operation=payload.get('operation','accept')
    if operation not in COORDINATOR_APPLY_OPERATIONS:
        raise ValueError(coordinator_operation_refusal(command,'carries',operation))
    items=payload.get('items')
    if isinstance(items,list):
        for index,item in enumerate(items):
            if isinstance(item,dict) and 'operation' in item:
                raise ValueError(coordinator_operation_refusal(command,'items[%d] carries'%index,
                                                               item.get('operation'),in_batch=True))

def coordinator_payload(args,request):
    """The text of the one attachment a coordinator command carries, or None.

    The client transports a local file as ONE token ``@attachment:N`` with the flag kept on
    the attachment (``client.py`` ``_attachments``), exactly as it does for every other write,
    so the server never reads a path out of the request (review of 958e883, item 2: this used
    to demand the two tokens ``--file @attachment:N`` the client never sends). The two-token
    form is still accepted for a hand-built request, and a token that is neither is refused
    without ever being read as a path. ``args`` is everything after the subcommand.
    """
    if not args:return None
    if len(args)==1:
        flag=None;token=args[0]
    elif len(args)==2 and args[0] in ('--file','-f'):
        flag=args[0];token=args[1]
    else:
        raise ValueError('Use --file with a local JSON or text file; the server reads no file path')
    attachments=request.get('attachments') if isinstance(request,dict) else None
    item=None
    if isinstance(attachments,dict) and isinstance(token,str) and token.startswith('@attachment:'):
        item=attachments.get(token.partition(':')[2])
    if (not isinstance(item,dict) or not isinstance(item.get('text'),str)
            or item.get('flag') not in ('--file','-f')):
        raise ValueError('Invalid attachment: a coordinator command needs --file with one local JSON or '
                         'text file, carried as a single @attachment token; the server reads no file path')
    if flag is not None and item.get('flag')!=flag:
        raise ValueError('Invalid attachment: the flag on the attachment does not match the request')
    return item['text']

#: The endpoint's ONE table of read-only actions (kittrial-5bb.281 review item 2). An
#: action named here holds the project's ``.coordination.lock`` SHARED; every action
#: NOT named here holds it EXCLUSIVE, and a failure to classify is exclusive too. The
#: value is a predicate ``(args, operation) -> bool`` because three actions decide from
#: their arguments or their inner payload operation, not from the action name alone.
#: ``history`` is read-only even though it may CREATE ``.history-snapshots/<digest>.json``:
#: that cache is content-addressed and written through ``coordination.atomic``, whose
#: temporary is now unique per writer, so a lost rename race to identical bytes is
#: success and two first readers no longer collide (item 1). Every OTHER action must be
#: proved read-only before it joins this table; the endpoint lock test walks every action
#: and fails for a write that is not classified exclusive.
def _read_only_always(args,operation):
    return True

def _web_guidance_read_only(args,operation):
    from web_guidance import READ_OPERATIONS
    return operation in READ_OPERATIONS

def _review_rounds_read_only(args,operation):
    return len(args)==2 and args[1]=='--rounds'

READ_ONLY_ACTIONS={
    'brief':_read_only_always,
    'history':_read_only_always,
    'requirements':_read_only_always,
    'trace':_read_only_always,
    # kittrial-5bb.453: the program view, read-only like the trace it is built beside.
    'program':_read_only_always,
    'web-switches':_read_only_always,
    'work':_read_only_always,
    'review':_review_rounds_read_only,
    # kittrial-5bb.285: the blocking wait's per-poll read. It is one work read (one export)
    # and nothing is written, so it takes the project lock SHARED like the work read itself.
    'wait':_read_only_always,
    # kittrial-5bb.598 Slice 1/2: waiting reads take SHARED lock; waiting snooze takes EXCLUSIVE lock.
    'waiting':lambda args,operation:not (isinstance(args,list) and bool(args) and args[0]=='snooze'),
    'find':_read_only_always,
    'bd':lambda args,operation:not is_mutating_invocation(args),
    # The integration check (kittrial-5bb.374) is a read with no identity: it must never
    # take the project lock exclusively or write.
    'web-lifecycle':lambda args,operation:operation in ('read','check'),
    'web-merge-slot':lambda args,operation:operation=='check',
    # The release query writes nothing (kittrial-5bb.378); a deploy reserves an
    # operation identity and stays exclusive.
    'web-release':lambda args,operation:operation=='query',
    'web-guidance':_web_guidance_read_only,
    'standards':lambda args,operation:__import__('review_standards').endpoint_standards_read_only(args,operation),
    'web-standards':lambda args,operation:__import__('review_standards').web_standards_read_only(args,operation),
    # kittrial-5bb.291 item 1: the roster read takes the project lock shared through
    # the one table, not a hand-coded LOCK_SH at its own call site. task-assign is
    # deliberately absent: it is a write and stays exclusive.
    'assignment-roster':_read_only_always,
}

def coordination_lock_shared(request,action=None,args=None,operation=None):
    """Whether THIS request may hold the project's ``.coordination.lock`` SHARED.

    The one decision point for every lock site in ``execute`` (kittrial-5bb.281 review
    item 2). An action outside :data:`READ_ONLY_ACTIONS` is exclusive, as is any request
    that carries an ``operation_id``: an operation identity is a reservation in the
    shared operation journal, and on main the exclusive project lock serialized it, so
    keeping it exclusive makes concurrent reads that share one id behave as they did
    there instead of answering "Operation identity reserved; outcome unknown".
    """
    action=action if action is not None else request.get('action','bd')
    args=request.get('args',[]) if args is None else args
    if request.get('operation_id'):return False
    rule=READ_ONLY_ACTIONS.get(action)
    return bool(rule(args,operation)) if rule is not None else False

@contextlib.contextmanager
def held_coordination_lock(path,shared=False,timeout=None):
    """Hold the project's ``.coordination.lock``, SHARED for a read and EXCLUSIVE for a write.

    The endpoint used to take the lock EXCLUSIVELY for reads too, so every web page
    request queued behind every other request in the project (kittrial-5bb.281). A
    shared lock still excludes a writer and is excluded by one, so a read can never
    observe a write half done - the invariant every read here was given the lock for;
    it only lets two reads run at the same time. ``shared`` comes from
    :func:`coordination_lock_shared` alone, so one action cannot be classified one way
    at one call site and another way at the next.

    When ``timeout`` is given (e.g. while holding ``interface_lock(SH)``, F11),
    polls non-blocking up to ``timeout`` seconds and raises ``interface_lock.Busy`` (503).
    """
    flag = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    with (path/'.coordination.lock').open('a') as lock:
        if timeout is None:
            fcntl.flock(lock, flag)
        else:
            import interface_lock
            import time as _time_hcl
            deadline = _time_hcl.monotonic() + max(0.0, float(timeout))
            while True:
                try:
                    fcntl.flock(lock, flag | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if _time_hcl.monotonic() >= deadline:
                        raise interface_lock.Busy(interface_lock.BUSY) from None
                    _time_hcl.sleep(0.02)
        yield


_REAL_HELD_COORDINATION_LOCK = held_coordination_lock


def _call_held_coordination_lock(path, shared=False, timeout=None):
    """Call held_coordination_lock with timeout when supported (F11), preserving 2-arg test spies."""
    if timeout is None:
        return held_coordination_lock(path, shared=shared)
    if held_coordination_lock is _REAL_HELD_COORDINATION_LOCK:
        return held_coordination_lock(path, shared=shared, timeout=timeout)
    _probe_fn = getattr(held_coordination_lock, 'side_effect', None)
    if not callable(_probe_fn):
        _probe_fn = held_coordination_lock
    try:
        import inspect as _insp_hcl
        _sig_hcl = _insp_hcl.signature(_probe_fn)
        if 'timeout' in _sig_hcl.parameters or any(
            p.kind == _insp_hcl.Parameter.VAR_KEYWORD for p in _sig_hcl.parameters.values()
        ):
            return held_coordination_lock(path, shared=shared, timeout=timeout)
    except (TypeError, ValueError):
        pass
    return held_coordination_lock(path, shared=shared)


def trace_answer(root,path,name,args,actor,authority_config=None,key_projects=None,by_service=False,project_path=None):
    """(answer, warnings) of one trace page (kittrial-5bb.425). Under a shared lock: the export from the read
    cache, the live membership (whose lines count: the round's publication line, the owner-only decision
    heuristic) and the governance snapshot. The views are built after the lock is released (review b2), from
    what was read; the generation is the caller's filtered snapshot's, and a page at another one is refused."""
    import trace_read
    from read_cache import cached_export_rows
    # kittrial-5bb.449: the projects this caller may read, for tokens into them. Only the web service gives them
    # (its caller's own check_authority); any other caller reads the projects its key is bound to, or, with an
    # operator's unbound key, any project.
    args,given=trace_read.split_readable(list(args))
    if given is not None and not by_service:raise ValueError(trace_read.READABLE_REFUSED)
    readable=frozenset(given or ()) if by_service else key_projects
    options=trace_read.parse_options(args)
    run_warnings=[]
    def run(argv):
        stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
        if warnings:run_warnings.append(warnings)
        return stdout
    with held_coordination_lock(path,shared=True):
        rows=cached_export_rows(root,path,run,name)
        members=None
        authority_state=None
        # kittrial-5bb.454 r2: a project's attestation journal, for whether a decision counts; another project's is
        # only asked for after the caller's read of it was allowed (others_loader).
        def journal_of(other):
            if other==name:return path
            if project_path is None:return None
            try:return project_path(other)
            except ValueError:return None
        from http_authority import AuthorityDenied,read_state
        if authority_config is not None:
            try:authority_state=read_state(authority_config.store)
            except AuthorityDenied:authority_state={}
            members=((authority_state.get('memberships') or {}).get(name)) or {}
        else:
            # kittrial-5bb.454: the host route reads the web state too, for who attested an adoption (Q6); without one,
            # no person owner counts.
            try:authority_state=read_state(root/'http-state.json')
            except Exception:authority_state=None
        governance=trace_read.read_governance(rows,path,name)
    def read_project(other):
        # Another project, read like this one, under its own lock and after this one's is released; a name that is
        # not a project, or one not fully made, is no project. Its path comes from execute, after the project gate
        # (project_path); without one, no other project is read.
        if project_path is None:return None
        try:other_path=project_path(other)
        except ValueError:return None
        if not (other_path/'.beads/metadata.json').is_file():return None
        import project_creation
        if project_creation.unfinished(root,other):return None
        def run_other(argv):
            stdout,warnings=native.split(native.run(native.argv(root,other_path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        with held_coordination_lock(other_path,shared=True):
            other_rows=cached_export_rows(root,other_path,run_other,other)
            other_governance=trace_read.read_governance(other_rows,other_path,other)
        from briefing import ContextPointers
        return ContextPointers(other_rows,other,configured_operators(root),governance=other_governance)
    result=trace_read.answer(rows,name,options,operators=configured_operators(root),verifiers=configured_verifiers(root),
                             members=members,governance=governance,
                             others=trace_read.others_loader(readable,read_project),authority_state=authority_state,
                             journal_of=journal_of)
    return result,''.join(run_warnings)

def interface_section(name,operators,readable,state,read_rows_of,rows,offset):
    """The program view's interfaces section (kittrial-5bb.467): the register entries of ``interface list`` and the
    usage the ProgramContext reads, where ``readable`` (None: any project, an operator's unbound key) is the only gate
    on an area, checked before it is read. An area outside it reads None, so the coverage is incomplete and the flags
    that need every area are withheld."""
    import interface_records
    import program_view
    def allowed(other):
        return readable is None or other in readable or other==name
    held=state or {}
    context=interface_records.ProgramContext(name,read_rows_of,operators=operators,authority_state=held,
        memberships=held.get('memberships'),users=held.get('users'),may_read=allowed)
    entries,incomplete=interface_records.catalog(rows,operators)
    views=[interface_records.view(entry,entries,operators=operators) for entry in entries]
    usage,coverage=context.usage()
    complete=bool(coverage['complete']) and not incomplete and all(
        entry['state'] not in ('malformed','unsupported','conflicted') for entry in entries)
    return program_view.interfaces_section(
        views,usage,complete,lambda record:interface_records.flags(record,usage,complete),offset)


def program_answer(root,path,name,args,actor,authority_config=None,key_projects=None,by_service=False,project_path=None,
                   now=None):
    """(answer, warnings) of one page of the program view (kittrial-5bb.453; PROGRAM_DESIGN.md section 5).

    The readable set is .449's rule exactly: the web service's own --readable, honoured only from its launch; on
    the host the key's projects, or any project for an operator's unbound key. An area outside it is never read
    for numbers. The one fact the program-links read shows every reader of the program (whether the area's own
    side counts, kittrial-5bb.446) is read for each area on the page, except that a key bound to projects reads
    nothing of a project it is not bound to (rule 1 of COORDINATORS_PER_PROJECT_DESIGN.md): there the link state is
    not-checked. Each project is read under its own shared lock, its path resolved only through execute's
    resolver, after the gate."""
    import program_links
    import program_view
    import reference_records
    import trace_read
    from briefing import ContextPointers
    from read_cache import cached_export_rows
    args,given=trace_read.split_readable(list(args))
    if given is not None and not by_service:raise ValueError(trace_read.READABLE_REFUSED)
    args,lanes_given=program_view.split_lanes_as(args)
    if lanes_given is not None and not by_service:raise ValueError(trace_read.READABLE_REFUSED)
    readable=frozenset(given or ()) if by_service else key_projects
    facts=None if (by_service or key_projects is None) else key_projects
    options=program_view.parse_args(args)
    operators=configured_operators(root)
    when=trace_read.snapshot_now(now)
    run_warnings=[]
    def runner(project_path_,project):
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,project_path_,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        return run
    with held_coordination_lock(path,shared=True):
        rows=cached_export_rows(root,path,runner(path,name),name)
        governance=trace_read.read_governance(rows,path,name)
    entries=program_view.area_keys(reference_records.links(rows,operators).get('items'))
    page=entries[options['offset']:options['offset']+options['limit']]
    state=None
    try:
        from http_authority import AuthorityDenied,read_state
        state=read_state(authority_config.store if authority_config is not None else root/'http-state.json')
    except Exception:                       # absent, unreadable or unsupported: no person owner counts
        state=None
    memberships,users=program_links.link_people(state,{name}|{area for area,_ in page})
    # kittrial-5bb.454: the program's side of every entry, from its records alone, for the decisions section.
    sides={area:program_view.program_side(name,area,own,memberships,users) for area,own in entries}
    on_page={area for area,_ in page}
    def read_area(area):
        # An area's rows, read like the program's, or None for no project (no directory, not a project,
        # unfinished): a missing area and one the caller may not read give the same row.
        if project_path is None:return None
        try:area_path=project_path(area)
        except ValueError:return None
        if not (area_path/'.beads/metadata.json').is_file():return None
        import project_creation
        if project_creation.unfinished(root,area):return None
        with held_coordination_lock(area_path,shared=True):
            area_rows=cached_export_rows(root,area_path,runner(area_path,area),area)
            area_governance=trace_read.read_governance(area_rows,area_path,area)
        return area_path,area_rows,area_governance
    areas,cited,pins,read_rows,journals=[],{},[],{},{name:path}
    for area,own_item in page:
        # Review of .453, B1: the program's own side first, from its records alone. A side that is not in (proposed,
        # left, not accepted by an owner) reads nothing of the area, so a proposed entry tells nothing about whether
        # a project of that name exists; .446 reads the other side only when this one is in.
        side=program_view.program_side(name,area,own_item,memberships,users)
        if side!='in':
            areas.append(program_view.area_row(area,program_links.link_state(side,False)))
            continue
        if facts is not None and area not in facts:
            areas.append(program_view.area_row(area,'not-checked'))
            continue
        loaded=read_area(area)
        member=None
        if loaded is not None:
            member=next((item for item in reference_records.links(loaded[1],operators).get('items') or []
                         if isinstance(item,dict) and item.get('key')==program_links.MEMBER_OF),None)
        link=program_view.link_state(name,area,own_item,member,memberships,users)
        if loaded is None or (readable is not None and area not in readable):
            areas.append(program_view.area_row(area,link))
            continue
        area_path,area_rows,area_governance=loaded
        import lanes
        from sessions import read_registry
        # Section 5: the lanes are read with the scope the caller's own Lanes page for this area has (the service
        # names it per area; an area it did not name is read as the program's own lane only), widened to the whole
        # area only for a program coordinator over a link live on both sides. Counts and rows come from the one read.
        scope,lanes_actor=program_view.lanes_scope_for_area(lanes_given,area,link,actor,by_service)
        page=lanes.read(area_rows,lanes_actor,read_registry(area_path),
                        ['--idle-minutes',str(options['idle_minutes']),'--limit',str(program_view.LANE_ROWS_MAX)],
                        now=when,operators=operators,journal=area_path,scope=scope,
                        comment_authority=comment_contact_authority(root,area_path,operators,authority_config))
        areas.append(program_view.area_row(area,link,program_view.area_details(area_rows,page['flags'],page)))
        read_rows[area]=area_rows
        journals[area]=area_path
        snap=trace_read.Snapshot(area_rows,area,now=when,operators=operators,verifiers=configured_verifiers(root),
                                 governance=area_governance)
        found,pinned=program_view.citations_to(snap,name,area)
        for key,where in found.items():cited.setdefault(key,[]).extend(where)
        pins.extend(pinned)
    requirements=program_view.requirements_section(ContextPointers(rows,name,operators,governance=governance),
                                                   cited,pins,options['requirements_offset'])
    # kittrial-5bb.467: the register, through the same context the `interface` read uses, gated by this read's
    # readable set. Its areas' rows are the ones read above when they were, so the page is one snapshot.
    def interface_rows(other):
        if other==name:return rows
        if other in read_rows:return read_rows[other]
        loaded=read_area(other)
        return None if loaded is None else loaded[1]
    interfaces=interface_section(name,operators,readable,state,interface_rows,rows,options['interfaces_offset'])
    import program_decisions
    states={area:('in' if area in on_page and (facts is None or area in facts) else 'not-checked')
            for area,side in sides.items() if side=='in'}
    decisions=program_decisions.decisions_section(rows,name,states,read_rows,state,operators,
                                                  options['decisions_offset'],journals)
    suggestions=program_decisions.suggestions_section(rows,options['suggestions_offset'])
    result=program_view.answer(name,areas,len(entries),options['offset'],options['limit'],requirements,decisions,
                               suggestions,interfaces)
    result['is_program']=program_view.accepted_area(reference_records.links(rows,operators).get('items'),name,
                                              memberships,users)
    if not by_service:
        result['coordinators']=program_view.COORDINATORS_ON_THE_WEB          # Q2: the web state is the web's
    return result,''.join(run_warnings)


def find_read(root, path, name, request, key_projects=None, key_principal=None):
    """Host/contributor search; no HTTP descriptor or caller-provided corpus."""
    import context_find
    import time
    import decision_attest
    import requirement_http
    import read_cache
    from http_authority import AuthorityDenied, read_state
    actor = request['actor']
    options = context_find.parse_args(request.get('args', []), actor)
    if set(request) - {'project', 'actor', 'action', 'args', 'attachments'} \
            or request.get('attachments'):
        raise ValueError('Find accepts only its documented read arguments')
    if options.get('help'):
        return {'returncode': 0, 'stdout': json.dumps(context_find.help_payload(), indent=2) + '\n',
                'stderr': ''}
    warnings = []

    def run(args):
        stdout, warning = native.split(native.run(native.argv(root, path, actor, args), environment(root)))
        if warning:
            warnings.append(warning)
        return stdout

    def scope_now():
        key_project_refusal(request, key_projects)
        key_principal_refusal(request, path, key_principal)
        return {'project': name, 'projects': [name], 'actor': actor,
                'route': 'confined' if key_principal is not None else 'host',
                'principal': key_principal,
                'key_projects': sorted(key_projects) if key_projects is not None else None,
                'kinds': list(context_find.KINDS),
                'operators': sorted(configured_operators(root))}

    with held_coordination_lock(path, shared=True):
        scope = scope_now()
        operators = scope['operators']
        if options.get('cursor'):
            token = context_find._untoken(options['cursor'])
            if token['scope'] != context_find.scope_digest(scope) or token['project'] != name:
                raise ValueError(context_find.RESTART)
        snapshot = read_cache.cached_export_snapshot(root, path, run, name)
        rows = snapshot['rows']

        def snapshot_run(args):
            # The own-kind requirement recovery reader occasionally asks for native
            # membership. A complete healthy export answers that same read without
            # a second native request; an unreadable row cannot prove absence.
            if not args or args[0] != 'list' or any(row.get('malformed') for row in rows):
                raise ValueError('Snapshot membership cannot be proved')
            labels = [args[i + 1] for i, value in enumerate(args[:-1]) if value == '--label']
            types = [args[i + 1] for i, value in enumerate(args[:-1]) if value == '--type']
            selected = [row for row in rows if all(label in (row.get('labels') or []) for label in labels)
                        and (not types or row.get('issue_type') in types)]
            return json.dumps([{'id': row['id']} for row in selected])

        def requirements(prepared, check_budget):
            return requirement_http.read_snapshot(path, name, ['list'], prepared, snapshot_run,
                                                  operators, check_budget=check_budget)

        def authority_state():
            try:
                state = read_state(root / 'http-state.json')
            except (AuthorityDenied, UnicodeError, RecursionError):
                # A host-only installation can still have operator decisions.
                # Missing web state never supplies web authority.
                return None
            views = {field: state.get(field, {}) for field in
                     ('users', 'agents', 'memberships', 'coordinator_grants')}
            if any(not isinstance(value, dict) for value in views.values()):
                return None
            members = views['memberships'].get(name, {})
            grants = views['coordinator_grants'].get(name, {})
            if (not isinstance(members, dict) or not isinstance(grants, dict)
                    or any(not isinstance(value, str) for value in members.values())
                    or any(not isinstance(value, dict) for field in ('users', 'agents')
                           for value in views[field].values())
                    or any(not isinstance(value, dict) for value in grants.values())):
                return None
            return state

        def read_decision(row, state):
            try:
                return decision_attest.read_answer(row, name, state, operators, path,
                                                   web_authority_unknown=state is None)
            except (AttributeError, TypeError):
                # A damaged member field can make a web authority check
                # unreadable even when the outer maps have the expected shape.
                return decision_attest.read_answer(row, name, None, operators, path,
                                                   web_authority_unknown=True)

        def decision_stamp(view):
            return tuple(view.get(key) for key in ('attestation', 'attested_by', 'attestation_id'))

        decision_states, decision_stamps = [], {}
        fresh_decision_rows = None

        def decision(row):
            if not decision_states:
                decision_states.append(authority_state())
            view = read_decision(row, decision_states[0])
            if fresh_decision_rows is not None:
                fresh_decision_rows[row['id']] = row
            else:
                # The returned page holds the original row and its authority stamp.
                decision_stamps.setdefault(row['id'], (row, decision_stamp(view)))
            return view

        deadline = time.monotonic() + context_find.COMPUTE_SECONDS
        answer = context_find.search(rows, name, actor, options, scope, operators=operators,
                                     project_path=path, requirement_reader=requirements,
                                     decision_reader=decision, deadline=deadline)
        current = read_cache.project_generation(root, name)
        generation_known = snapshot['generation'] is not None and current is not None
        if not generation_known:
            answer['stale'] = 'unknown'
            answer['cursor'] = None
        elif current != snapshot['generation']:
            # Compare permitted views, not HEADs: an excluded kind changing must
            # not invalidate the caller's cursor or reveal a different watermark.
            fresh = read_cache.cached_export_snapshot(root, path, run, name)
            rows = fresh['rows']
            fresh_decision_rows = {}
            checked = context_find.search(rows, name, actor, dict(options, cursor=None), scope,
                                          operators=operators, project_path=path,
                                          requirement_reader=requirements, decision_reader=decision,
                                          deadline=deadline)
            for task, row in fresh_decision_rows.items():
                if task in decision_stamps:
                    decision_stamps[task] = (row, decision_stamps[task][1])
            if checked['stale'] == 'partial':
                answer['stale'] = 'partial'
                answer['total_is_lower_bound'] = True
                answer['coverage']['truncated'] = True
                answer['warnings'].append('The changed source could not be checked completely within the budget.')
                answer['cursor'] = None
            elif checked['stale'] == 'unknown' or checked['watermark']['generation'] != answer['watermark']['generation']:
                if answer['stale'] == 'current':
                    answer['stale'] = 'unknown' if checked['stale'] == 'unknown' else 'lagging'
                answer['cursor'] = None
        if decision_stamps:
            fresh_state = authority_state()
            visible_decisions = {item['task']: item for item in answer['items'] if item['kind'] == 'decision'}
            for task, (row, stamp) in decision_stamps.items():
                view = read_decision(row, fresh_state)
                if decision_stamp(view) == stamp:
                    continue
                # Neither side of a race alone can establish that a decision
                # counts. If both deny standing, use the newer reason.
                if view['attestation'] != 'counts' and task in visible_decisions:
                    visible_decisions[task]['state'] = view['attestation']
                if generation_known and answer['stale'] != 'partial':
                    answer['stale'] = 'lagging'
                answer['cursor'] = None
        if scope_now() != scope:
            raise ValueError(context_find.RESTART)
        # A freshness warning may have been added after the ranked page was fit.
        # Partial/raced answers already have no continuation, never skip a page hit.
        while len(context_find._bytes(answer)) > context_find.MAX_ANSWER_BYTES and answer['items']:
            answer['items'].pop()
            answer['coverage']['truncated'] = True
        if len(context_find._bytes(answer)) > context_find.MAX_ANSWER_BYTES:
            raise ValueError('Find answer bounds could not be met')
        if options['json']:
            output = context_find._bytes(answer).decode('utf-8')
        else:
            output = context_find.format_text(answer)
        return {'returncode': 0, 'stdout': output, 'stderr': warning_text(warnings)}


def execute(root,request,authority_config=None,require_authority=False,key_projects=None,key_principal=None,frame=None,rows=None,authority_state=None):
    key_project_refusal(request,key_projects)
    import dispatch_authority
    try:
        dispatch_authority.check_route_exclusivity(
            authority_config=authority_config,
            via_ssh=bool(os.environ.get(dispatch_authority.VIA_SSH_ENV)),
            key_projects=key_projects,
            key_principal=key_principal,
        )
    except dispatch_authority.PairingRefusal as error:
        if (isinstance(request,dict) and request.get('action')=='coordinator'
                and isinstance(request.get('args'),list)
                and request['args'][:1] in (['notes'],['owner-facts'])):
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','host_notes_status':error.status}
        raise
    # ``rows`` and ``authority_state`` (kittrial-5bb.592 r5, the Agents page's direct read) are Python-only arguments of
    # this one path, after its gate: main's stdin loop never passes them and a request's own fields never become them.
    # kittrial-5bb.454 (the trust boundary): an HTTP-shaped actor, or a look-alike, is refused on every action of a
    # host route before any action is answered, so no native row a host route writes carries one.
    refuse_http_actor(request.get('actor') if isinstance(request,dict) else None,authority_config is not None)
    import interface_lock
    try:
        return _execute(root,request,authority_config,require_authority,key_projects,key_principal,frame,
                        rows=rows,authority_state=authority_state)
    except interface_lock.Busy as error:
        return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':503}
    except RuntimeError as error:
        if 'Cannot upgrade shared' in str(error):
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':503}
        raise


def _verified_dispatch_web_uid(request, authority_config, project, *, capability=None):
    """Extract server-verified web user_id ONLY when authority_config is set (r3-m1).

    Over SSH or host routes (authority_config is None), request['authority'] is
    NEVER read or trusted — returns (None, False) unconditionally.
    """
    if authority_config is None:
        return None, False
    auth_desc = request.get('authority') if isinstance(request.get('authority'), dict) else None
    if auth_desc is None:
        return None, False
    import http_authority
    if capability is not None:
        try:
            ok = bool(verified_web_authority(request, authority_config, capability, project))
        except (http_authority.AuthorityDenied, ValueError, OSError):
            ok = False
        if not ok:
            return None, False
        uid = auth_desc.get('user_id') if isinstance(auth_desc.get('user_id'), str) else None
        return uid, True
    if auth_desc.get('project') != project:
        return None, False
    descriptor = {k: v for k, v in auth_desc.items() if k not in ('store', 'lock')}
    try:
        state = http_authority.read_state(authority_config.store)
        http_authority.decide(state, descriptor)
    except (http_authority.AuthorityDenied, ValueError, OSError):
        return None, False
    uid = auth_desc.get('user_id') if isinstance(auth_desc.get('user_id'), str) else None
    return uid, True


VIA_SSH_ENV = 'ORCHESTRA_VIA_SSH'


def _is_via_ssh(via_ssh=None, key_projects=None, key_principal=None):
    """Whether this invocation arrived over SSH (delegates to dispatch_authority)."""
    import dispatch_authority
    return dispatch_authority.is_via_ssh(via_ssh=via_ssh, key_projects=key_projects, key_principal=key_principal)


def _area_may_have_board(root, path, name):
    """R5-06 / R6 / C04: Delegate to portable dispatch_board.area_may_have_board."""
    import dispatch_board
    return dispatch_board.area_may_have_board(root, path, name)


def _resolve_ssh_authority_lock_and_store(root, authority_config):
    """B7 / Q7: Resolve (store_path, lock_path) without ever reading/opening the state file itself.

    When authority_config is set, returns (Path(authority_config.store), authority_config.lock).
    When authority_config is None (SSH/host), delegates to admin.resolve_http_state_path(root, strict=True)
    and derives the lock path through AuthorityConfig(str(store_path)).lock (the exact same helper!).
    Strict-mode config errors fail closed with PairingRefusal(status=503, code='authority_unreadable').
    """
    import dispatch_pairing
    import http_authority

    if authority_config is not None:
        return Path(authority_config.store), getattr(authority_config, 'lock', None)
    try:
        import admin as _admin_mod
        store_path, _ = _admin_mod.resolve_http_state_path(root, strict=True)
    except Exception as err:
        raise dispatch_pairing.PairingRefusal(
            'Pairing refused: deployment http_state configuration cannot be verified (%s)' % err,
            status=503, code='authority_unreadable',
        ) from None
    if store_path is None:
        # C02 / F1 / :2972: Even before http-state.json exists on disk, fence first publication
        # on the default AuthorityConfig.lock path without opening or reading any state file (Q7).
        return None, http_authority.AuthorityConfig(str(Path(root) / 'http-state.json')).lock
    return Path(store_path), http_authority.AuthorityConfig(str(store_path)).lock


def _ref_items_version(items):
    """Deterministic digest of a reference_records.links() item list for D12 drift detection."""
    import hashlib
    if items is None:
        return None
    raw = json.dumps(items, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _ssh_dispatch_operator_standing(path, actor, operators, key_projects=None, key_principal=None, *, via_ssh=None):
    """Server-side operator standing for SSH and direct host routes (strictly via decide_authority)."""
    import dispatch_authority
    if not isinstance(actor, str) or not actor:
        return False
    owned = None
    try:
        from sessions import owners as _session_owners
        owned = _session_owners(path)
    except (ValueError, OSError):
        if key_principal is not None:
            return False
        owned = None
    dec = dispatch_authority.decide_authority(
        backend='canonical',
        principal_evidence={
            'actor': actor, 'authority_config': None, 'via_ssh': via_ssh,
            'key_projects': key_projects, 'key_principal': key_principal,
        },
        area_project=Path(path).name,
        target_project=Path(path).name,
        target_scope='area',
        operators=operators,
        owners=owned,
    )
    return bool(dec.is_operator)


def _resolve_dispatch_context(root, path, name, actor, *, authority_config=None, authority_state=None,
                              operators=None, uid=None, key_projects=None, key_principal=None,
                              web_has_coord=False, require_authority_read=False,
                              via_ssh=None, project_path=None, area_lock_held=False, request=None,
                              verify_project_capability=True, requested_scope=None,
                              target_scope='area', target_project=None,
                              authority_lock_held=False, read_only=False, lock_timeout=None,
                              defer_board_errors=False):
    """Canonical S1 evidence collector + single dispatch_authority.decide_authority() call (r9 v3 §1/§2/§6)."""
    import contextlib
    import dispatch_authority
    import dispatch_board
    import dispatch_pairing
    import http_authority
    import interface_lock as _iflock_rdc
    import reference_records
    import time as _time_rdc
    from read_cache import cached_export_rows

    _lock_deadline = (
        _time_rdc.monotonic() + max(0.0, float(lock_timeout))
        if lock_timeout is not None
        else None
    )
    def _rem_lock_timeout():
        if _lock_deadline is None:
            return None
        return max(0.0, _lock_deadline - _time_rdc.monotonic())

    dispatch_authority.check_route_exclusivity(
        authority_config=authority_config, via_ssh=via_ssh,
        key_projects=key_projects, key_principal=key_principal,
    )
    _proj_path = project_path if callable(project_path) else (lambda other: dispatch_board.resolve_project_path(root, other))
    try:
        ops = operators if operators is not None else configured_operators(root)
    except Exception as err:
        raise dispatch_pairing.PairingRefusal(
            'Pairing refused: installation operators allowlist cannot be verified (%s)' % err,
            status=503, code='operators_unreadable',
        ) from None
    web_ops = dispatch_authority.configured_web_operators(root, strict=False)
    area_store = dispatch_board.HostDispatchStore(path, name)
    deferred_discovery_error = None
    def _record_deferred(err):
        nonlocal deferred_discovery_error
        if deferred_discovery_error is None:
            deferred_discovery_error = err

    try:
        has_area_board = area_store.exists()
    except OSError as err:
        _eb_err = dispatch_pairing.PairingRefusal(
            'Pairing refused: dispatch board path for %s cannot be verified (%s)' % (name, err),
            status=503, code='corrupt_board',
        )
        if not defer_board_errors:
            raise _eb_err from None
        _record_deferred(_eb_err)
        has_area_board = True

    owned = None
    try:
        from sessions import owners as _session_owners
        owned = _session_owners(path)
    except (ValueError, OSError) as err:
        if key_principal is not None:
            raise dispatch_pairing.PairingRefusal(
                'Pairing refused: session owners map for %s cannot be verified (%s)' % (name, err),
                status=503, code='owners_unreadable',
            ) from None
        owned = None

    def _run_proj(proj_path):
        def _r(argv):
            stdout, _ = native.split(native.run(native.argv(root, proj_path, actor, argv), environment(root)))
            return stdout
        return _r

    def _decision_loader(dec_proj, dec_id):
        try:
            dpath = _proj_path(dec_proj)
        except ValueError as err:
            raise dispatch_pairing.PairingRefusal(
                'Pairing override refused: invalid decision project %r (%s)' % (dec_proj, err),
                status=409, code='override_refused',
            ) from None
        if not (dpath / '.beads' / 'metadata.json').is_file():
            return None, None
        try:
            out, _ = native.split(native.run(native.argv(root, dpath, actor, ['show', dec_id, '--json', '--include-comments']), environment(root)))
            rows_d = dispatch_board.export_requirements.parse_json(out) if out.strip() else []
        except Exception as err:
            raise dispatch_pairing.PairingRefusal(
                'Pairing override refused: decision %s/%s cannot be verified (%s)' % (dec_proj, dec_id, err),
                status=503, code='decision_unreadable',
            ) from None
        row_d = rows_d[0] if isinstance(rows_d, list) and rows_d else (rows_d if isinstance(rows_d, dict) else None)
        return row_d, dpath

    try:
        may_have_board = has_area_board or _area_may_have_board(root, path, name)
    except (dispatch_pairing.PairingRefusal, OSError) as err:
        if not defer_board_errors:
            raise
        _record_deferred(err)
        may_have_board = True
    try:
        program_ever_hist = dispatch_board.read_program_ever_history(path, name)
    except (dispatch_pairing.PairingRefusal, OSError) as err:
        if not defer_board_errors:
            raise
        _record_deferred(err)
        program_ever_hist = True

    # A1 / D15 / D03 / B4 option (b): Canonical proven_unpaired holds iff NO board marker exists anywhere
    # under root/projects, NO program_ever history marker exists, and authority read is not required.
    # Performs ZERO reference reads (and on host/SSH, ZERO http-state.json reads)!
    if (not may_have_board and not program_ever_hist and not require_authority_read
            and not (authority_config is None and authority_state is not None)):
        st_unp = authority_state
        if st_unp is None and authority_config is not None:
            lock_cm_u = (
                http_authority.file_lock(authority_config.lock, shared=True)
                if (getattr(authority_config, 'lock', None) and not authority_lock_held)
                else contextlib.nullcontext()
            )
            try:
                with lock_cm_u:
                    st_unp = http_authority.read_state(Path(authority_config.store))
            except Exception as err:
                raise dispatch_pairing.PairingRefusal(
                    'Pairing refused: authority state for %s cannot be verified (%s); repair authority state before proceeding.'
                    % (name, err),
                    status=503, code='authority_unreadable',
                ) from None
        ev_unp = dispatch_authority.LinkEvidence(
            discovery='proven_unpaired',
            area_board=None,
            program_board=None,
            unlink_program_board=None,
            linked_program=None,
            link_state=None,
            link_accepted_at=None,
            program_ref_count=0,
            program_ever_history=False,
        )
        dec_unp = dispatch_authority.decide_authority(
            backend='canonical',
            principal_evidence={
                'actor': actor, 'authority_config': authority_config, 'request': request,
                'via_ssh': via_ssh, 'key_projects': key_projects, 'key_principal': key_principal,
                'fallback_uid': uid, 'verify_project_capability': verify_project_capability,
            },
            area_project=name,
            target_project=target_project or name,
            target_scope=target_scope,
            evidence=ev_unp,
            authority_state=st_unp,
            operators=ops,
            web_operators=web_ops,
            owners=owned,
            requested_scope=requested_scope,
        )
        princ_unp = dec_unp.principal
        return {
            'decision': dec_unp,
            'discovery': 'proven_unpaired',
            'program': None,
            'program_path': None,
            'program_store': None,
            'unlink_program_board': None,
            'area_store': area_store,
            'link_state': None,
            'link_accepted_at': None,
            'program_ref_count': 0,
            'program_ever': False,
            'corrupt_reason': None,
            'deferred_discovery_error': None,
            'area_ref_items': [],
            'prog_refs_cache': {},
            'area_ref_version': None,
            'program_ref_version': None,
            'r3_state': dec_unp.r3_state,
            'principal': princ_unp,
            'via_ssh': dispatch_authority.is_via_ssh(via_ssh, key_projects, key_principal),
            'is_pm': dec_unp.is_pm,
            'is_area_coord': dec_unp.is_area_coord,
            'authority_state': st_unp,
            'web_operators': web_ops,
            'owners': owned,
            'decision_loader': _decision_loader,
            'web_verified_author': bool(princ_unp is not None and princ_unp.is_p1),
            'verified_key_principal': (princ_unp.key_principal if (princ_unp is not None and princ_unp.is_p3) else None),
        }

    # active_candidate (or require_authority_read): full reference read + authority state read under SH lock
    area_ref_items = []
    area_ref_failed = False
    try:
        _has_meta_rdc = (path / '.beads' / 'metadata.json').is_file()
    except OSError as err:
        if not defer_board_errors:
            raise
        _record_deferred(err)
        _has_meta_rdc = False
        area_ref_failed = True
    if _has_meta_rdc:
        try:
            if area_lock_held:
                area_rows = cached_export_rows(root, path, _run_proj(path), name)
            else:
                with _call_held_coordination_lock(path, shared=True, timeout=_rem_lock_timeout()):
                    area_rows = cached_export_rows(root, path, _run_proj(path), name)
            area_ref_items = reference_records.links(area_rows, ops).get('items') or []
        except _iflock_rdc.Busy as err:
            if not defer_board_errors:
                raise
            _record_deferred(err)
            area_ref_failed = True
        except Exception as err:
            _ref_err = dispatch_pairing.PairingRefusal(
                'Pairing refused: area program link references for %s cannot be verified (%s); '
                'repair reference state before proceeding.' % (name, err),
                status=503, code='link_unreadable',
            )
            if not defer_board_errors:
                raise _ref_err from None
            _record_deferred(_ref_err)
            area_ref_failed = True
    elif not area_ref_failed:
        _meta_ref_err = dispatch_pairing.PairingRefusal(
            'Pairing refused: area %s lacks readable beads metadata to verify link status.' % (name,),
            status=503, code='link_unreadable',
        )
        if not defer_board_errors:
            raise _meta_ref_err
        _record_deferred(_meta_ref_err)
        area_ref_failed = True
    area_ref_ver = _ref_items_version(area_ref_items) if not area_ref_failed else None

    # B7 / Q7: Resolve store & lock via admin.resolve_http_state_path(root, strict=True) + AuthorityConfig.lock
    st = authority_state
    if st is None:
        store_path, lock_path = _resolve_ssh_authority_lock_and_store(root, authority_config)
        if store_path is not None:
            try:
                store_present = store_path.exists() or store_path.is_symlink()
            except OSError as err:
                raise dispatch_pairing.PairingRefusal(
                    'Pairing refused: authority state path for %s cannot be verified (%s)' % (name, err),
                    status=503, code='authority_unreadable',
                ) from None
            if authority_config is not None or store_present:
                _auth_lock_kw = {'shared': True}
                if _lock_deadline is not None:
                    _auth_lock_kw['timeout'] = _rem_lock_timeout()
                lock_cm = (
                    http_authority.file_lock(lock_path, **_auth_lock_kw)
                    if (lock_path is not None and not authority_lock_held)
                    else contextlib.nullcontext()
                )
                try:
                    with lock_cm:
                        st = http_authority.read_state(store_path)
                except TimeoutError:
                    raise _iflock_rdc.Busy('Authority state lock is busy; retry the identical operation later.') from None
                except Exception as err:
                    raise dispatch_pairing.PairingRefusal(
                        'Pairing refused: authority state for %s cannot be verified (%s); repair authority state before proceeding.'
                        % (name, err),
                        status=503, code='authority_unreadable',
                    ) from None

    prog_refs_cache = {}
    prog_ref_failed = False
    def _prog_ref_loader(prog_name):
        nonlocal prog_ref_failed
        try:
            ppath = _proj_path(prog_name)
        except ValueError as err:
            _inv_ref_err = dispatch_pairing.PairingRefusal(
                'Pairing refused: invalid program reference %r in %s (%s)' % (prog_name, name, err),
                status=409, code='non_live_link',
            )
            if not defer_board_errors:
                raise _inv_ref_err from None
            _record_deferred(_inv_ref_err)
            prog_ref_failed = True
            return []
        try:
            _has_pmeta = (ppath / '.beads' / 'metadata.json').is_file()
        except OSError as err:
            if not defer_board_errors:
                raise
            _record_deferred(err)
            prog_ref_failed = True
            return []
        if not _has_pmeta:
            prog_refs_cache[prog_name] = []
            return []
        try:
            with _call_held_coordination_lock(ppath, shared=True, timeout=_rem_lock_timeout()):
                prows = cached_export_rows(root, ppath, _run_proj(ppath), prog_name)
            pitems = reference_records.links(prows, ops).get('items') or []
            prog_refs_cache[prog_name] = pitems
            return pitems
        except _iflock_rdc.Busy as err:
            if not defer_board_errors:
                raise
            _record_deferred(err)
            prog_ref_failed = True
            return []
        except Exception as err:
            _pref_err = dispatch_pairing.PairingRefusal(
                'Pairing refused: program link references for %s cannot be verified (%s); '
                'repair reference state before proceeding.' % (prog_name, err),
                status=503, code='link_unreadable',
            )
            if not defer_board_errors:
                raise _pref_err from None
            _record_deferred(_pref_err)
            prog_ref_failed = True
            return []

    if area_ref_failed:
        link_info = {'program': None, 'link_state': None, 'link_accepted_at': None, 'program_ref_count': 0}
    else:
        link_info = dispatch_board.resolve_program_link(
            name, area_ref_items=area_ref_items, program_ref_loader=_prog_ref_loader, authority_state=st,
        )
    if prog_ref_failed and defer_board_errors:
        # R12-M1: A LIVE program PM whose standing depends on a failed link read counts as without standing.
        program_id = None
        link_state_val = None
        link_accepted_at = None
        program_ref_count = 0
        program_ref_ver = None
    else:
        program_id = link_info.get('program')
        link_state_val = link_info.get('link_state')
        link_accepted_at = link_info.get('link_accepted_at')
        program_ref_count = link_info.get('program_ref_count', 0)
        program_ref_ver = _ref_items_version(prog_refs_cache.get(program_id)) if program_id else None
    program_path = None
    program_store = None
    if program_id:
        try:
            cand = _proj_path(program_id)
        except ValueError as err:
            _inv_lp_err = dispatch_pairing.PairingRefusal(
                'Pairing refused: invalid linked program %r (%s)' % (program_id, err),
                status=409, code='non_live_link',
            )
            if not defer_board_errors:
                raise _inv_lp_err from None
            _record_deferred(_inv_lp_err)
            cand = None
            program_id = None
            link_state_val = None
            link_accepted_at = None
            program_ref_count = 0
            program_ref_ver = None
        if cand is not None:
            try:
                if (cand / '.beads' / 'metadata.json').is_file():
                    program_path = cand
                    program_store = dispatch_board.HostDispatchStore(program_path, program_id)
            except OSError as err:
                if not defer_board_errors:
                    raise
                _record_deferred(err)
                program_id = None
                link_state_val = None
                link_accepted_at = None
                program_ref_count = 0
                program_ref_ver = None

    area_board_error = None
    try:
        _area_exists_rdc = area_store.exists()
    except OSError as err:
        if not defer_board_errors:
            raise
        _record_deferred(err)
        _area_exists_rdc = False
    if _area_exists_rdc:
        if defer_board_errors:
            try:
                area_snap_ro = area_store.read_raw()
            except (dispatch_pairing.PairingRefusal, OSError) as err:
                area_snap_ro = None
                area_board_error = err
        else:
            area_snap_ro = area_store.read_raw()
    else:
        area_snap_ro = None
    prog_snap_ro = None
    unlink_prog_snap = None
    prog_corrupt_reason = str(area_board_error) if area_board_error is not None else None
    if program_store is not None:
        try:
            _prog_exists_rdc = program_store.exists()
        except OSError as err:
            if not defer_board_errors:
                raise
            _record_deferred(err)
            _prog_exists_rdc = False
        if _prog_exists_rdc:
            try:
                prog_snap_ro = program_store.read_raw()
            except dispatch_pairing.PairingRefusal as err:
                prog_snap_ro = None
                prog_corrupt_reason = str(err)
                if defer_board_errors and area_board_error is None:
                    area_board_error = err
            except OSError as err:
                if not defer_board_errors:
                    raise
                prog_snap_ro = None
                prog_corrupt_reason = str(err)
                if area_board_error is None:
                    area_board_error = err
    elif program_id is None and isinstance(area_snap_ro, dict) and isinstance(area_snap_ro.get('unlinked'), dict):
        # D07 / C3: Consult ACTUAL program snapshot only (NEVER fabricate synthetic rev-0!)
        u_rec = area_snap_ro['unlinked']
        u_prog = u_rec.get('program')
        if isinstance(u_prog, str) and u_prog.strip():
            try:
                u_cand = _proj_path(u_prog.strip())
                u_store = dispatch_board.HostDispatchStore(u_cand, u_prog.strip())
                if u_store.exists():
                    unlink_prog_snap = u_store.read_raw()
            except dispatch_pairing.PairingRefusal as err:
                unlink_prog_snap = None
                prog_corrupt_reason = str(err)
            except (ValueError, OSError):
                unlink_prog_snap = None

    if (not read_only and not defer_board_errors and deferred_discovery_error is None
            and link_state_val == 'linked' and program_ref_count == 1 and prog_corrupt_reason is None
            and (area_store.exists() or prog_snap_ro is not None)):
        need_unlink_retire = isinstance(area_snap_ro, dict) and isinstance(area_snap_ro.get('unlinked'), dict)
        need_prog_ever = (area_snap_ro is None) or (isinstance(area_snap_ro, dict) and area_snap_ro.get('program_ever') is not True)
        if need_unlink_retire or need_prog_ever:
            def _do_live_link_markers():
                if need_unlink_retire:
                    dispatch_board.retire_unlink_if_linked(
                        area_store, link_state=link_state_val, linked_program=program_id,
                    )
                elif need_prog_ever:
                    dispatch_board.mark_program_ever(area_store, program=program_id)
            if area_lock_held:
                _do_live_link_markers()
            else:
                with _call_held_coordination_lock(path, shared=False, timeout=_rem_lock_timeout()):
                    _do_live_link_markers()
            area_snap_ro = area_store.read_raw() if area_store.exists() else None

    ev = dispatch_authority.LinkEvidence(
        discovery='active_candidate',
        area_board=area_snap_ro,
        program_board=prog_snap_ro,
        unlink_program_board=unlink_prog_snap,
        linked_program=program_id,
        link_state=link_state_val,
        link_accepted_at=link_accepted_at,
        program_ref_count=program_ref_count,
        program_ever_history=bool(program_ever_hist),
        corrupt_reason=prog_corrupt_reason,
        area_ref_version=area_ref_ver,
        program_ref_version=program_ref_ver,
    )
    dec = dispatch_authority.decide_authority(
        backend='canonical',
        principal_evidence={
            'actor': actor, 'authority_config': authority_config, 'request': request,
            'via_ssh': via_ssh, 'key_projects': key_projects, 'key_principal': key_principal,
            'fallback_uid': uid, 'verify_project_capability': verify_project_capability,
        },
        area_project=name,
        target_project=target_project or name,
        target_scope=target_scope,
        evidence=ev,
        authority_state=st,
        operators=ops,
        web_operators=web_ops,
        owners=owned,
        requested_scope=requested_scope,
    )
    princ = dec.principal
    return {
        'decision': dec,
        'discovery': 'active_candidate',
        'program': program_id,
        'program_path': program_path,
        'program_store': program_store,
        'unlink_program_board': unlink_prog_snap,
        'area_store': area_store,
        'link_state': link_state_val,
        'link_accepted_at': link_accepted_at,
        'program_ref_count': program_ref_count,
        'program_ever': program_ever_hist,
        'corrupt_reason': prog_corrupt_reason,
        'deferred_discovery_error': deferred_discovery_error,
        'area_board_error': area_board_error,
        'area_ref_items': area_ref_items,
        'prog_refs_cache': prog_refs_cache,
        'area_ref_version': area_ref_ver,
        'program_ref_version': program_ref_ver,
        'r3_state': dec.r3_state,
        'principal': princ,
        'via_ssh': dispatch_authority.is_via_ssh(via_ssh, key_projects, key_principal),
        'is_pm': dec.is_pm,
        'is_area_coord': dec.is_area_coord,
        'authority_state': st,
        'web_operators': web_ops,
        'owners': owned,
        'decision_loader': _decision_loader,
        'web_verified_author': bool(princ is not None and princ.is_p1),
        'verified_key_principal': (princ.key_principal if (princ is not None and princ.is_p3) else None),
    }


def _execute(root,request,authority_config=None,require_authority=False,key_projects=None,key_principal=None,frame=None,
             rows=None,authority_state=None):
    # kittrial-5bb.592 r5: rows the caller holds answer the `work` read only (the Agents page's direct read).
    if rows is not None and not (isinstance(request,dict) and request.get('action')=='work'):
        raise ValueError('Rows are given only to the work read')
    if isinstance(request,dict) and request.get('action')=='delivery':
        from review_workflow import DELIVERY_SSH_ONLY_HTTP
        raise ValueError(DELIVERY_SSH_ONLY_HTTP)
    # Rule 2: a key bound to a principal is refused the web-only actions here, before their
    # name is looked at. The gate proper needs the project's registry and is asked below,
    # after the project is known; this structural refusal means no action at all is answered
    # before the gate, so an action added above it later cannot slip past (kittrial-5bb.194
    # review, mutant N1; slice 1 does the same for a key bound to projects).
    if key_principal is not None:
        answered=request.get('action') if isinstance(request,dict) else None
        if answered in SERVICE_ONLY_ACTIONS:
            raise ValueError('%s is available only to the web service'%answered)
    if request.get('action')=='coordinator' and isinstance(request.get('args'),list) and request['args'][:1]==['notes']:
        import host_notes
        try:
            if authority_config is not None or key_principal is None or key_projects is None:
                raise host_notes.Refusal(403,host_notes.FORBIDDEN)
            if set(request)-{'project','actor','action','args','attachments'}:
                raise host_notes.Refusal(422,'Host note identity comes only from the confined launcher')
            if any(not isinstance(token,str) or '\0' in token for token in request['args']):
                raise host_notes.Refusal(422,'Invalid host notes arguments')
            payload=host_notes.parse(request['args'][1:],request.get('attachments',{}))
            forwarded={'project':request.get('project'),'actor':request.get('actor'),'principal':key_principal,
                       'projects':sorted(key_projects),'payload':payload}
            host_notes.authorize(root,forwarded)
            result=host_notes.call(root,forwarded)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''}
        except host_notes.Refusal as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','host_notes_status':error.status}
    if (request.get('action') == 'coordinator' and isinstance(request.get('args'), list)
            and request['args'][:1] == ['owner-facts']):
        import host_notes
        from owner_facts import HOST_UNAVAILABLE, parse_host_read
        try:
            if authority_config is not None or key_principal is None or key_projects is None:
                raise host_notes.Refusal(403, HOST_UNAVAILABLE)
            if set(request) - {'project', 'actor', 'action', 'args', 'attachments'} or request.get('attachments', {}) != {}:
                raise host_notes.Refusal(422, 'Host owner facts identity comes from the confined launcher')
            forwarded = dict(project=request.get('project'), actor=request.get('actor'), principal=key_principal,
                             projects=sorted(key_projects), scope=host_notes.OWNER_FACTS_SCOPE,
                             payload=parse_host_read(request['args'][1:]))
            host_notes.authorize(root, forwarded, scope=host_notes.OWNER_FACTS_SCOPE)
            result = host_notes.call(root, forwarded)
            return {'returncode': 0, 'stdout': json.dumps(result, ensure_ascii=False) + '\n', 'stderr': ''}
        except host_notes.Refusal as error:
            message = HOST_UNAVAILABLE if error.status == 403 else str(error)
            return {'returncode': 2, 'stdout': '', 'stderr': message + '\n', 'owner_facts_status': error.status}
    # Host notes repeat registry ownership at the private service before any read/effect.
    # Slot requests bind the block before project, tracker, or authority reads.
    # The shared table is the sole endpoint action/operation capability mapping.
    if request.get('action') in ('coordinate','web-merge-slot','web-lifecycle','web-release','web-guidance','web-standards','standards','assignee-followon','task-assign','assignment-roster','task-release','task-file','room-decision','delegation','decision-attest','wait-snooze'):
        denied=block_mismatch_denial(request,authority_config)
        if denied is not None:return denied
    # Two actions exist only for the web service and name no existing project
    # (kittrial-5bb.118 part 2); project_creation holds them, with what stops other callers.
    if request.get('action')=='create-project':
        import project_creation
        project_dir(root,request.get('project'))          # the name's shape, before anything else
        return project_creation.create_action(root,request,authority_config)
    if request.get('action')=='project-creations':
        import project_creation
        return project_creation.list_action(root,request,authority_config)
    if request.get('action')=='host-projects':
        import host_reads
        return host_reads.projects(request,root)
    if request.get('action')=='creation-standing':
        import project_creation
        return project_creation.standing_action(root,request,authority_config)
    name=request['project'];path=project_dir(root,name)
    _is_web_work_board_early = (
        authority_config is not None
        and request.get('action') == 'work'
        and isinstance(request.get('args'), list)
        and request['args'][:1] == ['board']
    )
    import project_creation
    _meta_os_err = None
    try:
        _missing_meta = not (path/'.beads/metadata.json').is_file()
        _unfinished = None if _missing_meta else project_creation.unfinished(root,name)
    except OSError as _err:
        _meta_os_err = _err
        _missing_meta = False
        _unfinished = None
    if _meta_os_err is not None or _missing_meta or _unfinished:
        # R11-04 / G4 / R12-M1: Establish current web read standing BEFORE disclosing project-specific
        # missing-metadata, unfinished-project, or directory EACCES errors on GET /board (so non-readers get identical 404).
        if _is_web_work_board_early:
            import contextlib as _cl_early
            import dispatch_authority as _da_early
            import http_authority as _ha_early
            denied_early = _da_early.verify_web_actor_binding(authority_config, request)
            if denied_early is not None:
                return denied_early
            st_early = authority_state
            if st_early is None:
                _early_lk = getattr(authority_config, 'lock', None)
                _early_cm = _ha_early.file_lock(_early_lk, shared=True) if _early_lk else _cl_early.nullcontext()
                with _early_cm:
                    st_early = _ha_early.read_state(Path(authority_config.store))
            ev_early = _da_early.LinkEvidence(
                discovery='proven_unpaired', area_board=None, program_board=None,
                unlink_program_board=None, linked_program=None, link_state=None,
                link_accepted_at=None, program_ref_count=0, program_ever_history=False,
            )
            dec_early = _da_early.decide_authority(
                backend='canonical',
                principal_evidence={
                    'actor': request.get('actor', ''), 'authority_config': authority_config,
                    'request': request, 'via_ssh': None, 'key_projects': key_projects,
                    'key_principal': key_principal, 'verify_project_capability': False,
                },
                area_project=name, target_project=name, target_scope='area',
                evidence=ev_early, authority_state=st_early,
                operators=configured_operators(root),
                web_operators=_da_early.configured_web_operators(root, strict=False),
                owners=None,
            )
            if dec_early.principal is None or not dec_early.principal.verified:
                return {'returncode': 126, 'stdout': '', 'stderr': 'Authentication is no longer valid\n', 'authority_status': 401}
            if not (dec_early.is_operator or dec_early.is_pm or dec_early.is_area_coord):
                auth_early = request.get('authority') if isinstance(request.get('authority'), dict) else None
                if auth_early is None:
                    return {'returncode': 126, 'stdout': '', 'stderr': 'Live authority descriptor required\n', 'authority_status': 401}
                desc_early = {k: v for k, v in auth_early.items() if k not in ('store', 'lock')}
                try:
                    _ha_early.decide(st_early, desc_early)
                except _ha_early.AuthorityDenied as _den_early:
                    return {'returncode': 126, 'stdout': '', 'stderr': '%s\n' % _den_early.message, 'authority_status': _den_early.status}
        if _meta_os_err is not None:
            raise _meta_os_err
        if _missing_meta:
            raise ValueError('Unknown/uninitialized project')
        raise ValueError('Unknown/uninitialized project: '+_unfinished)
    actor=request.get('actor','')
    # Rule 2 (kittrial-5bb.194): a key bound to a principal acts only as that principal's
    # actors in this project. Asked before any action runs; the registry is the only source.
    key_principal_refusal(request,path,key_principal)
    # Launched by the HTTP service, an HTTP-shaped actor still needs the verified
    # descriptor on every action, with or without --require-authority (review 01a10262).
    # C11 / D15: For dispatch-board AND work board, verify live session/credential identity and
    # actor binding here without requiring direct area CAP_COORDINATE/CAP_READ first so Q1
    # web_operators and Q2 LIVE program PMs reach dispatch_authority's unified S1 standing check.
    _is_s1_board_action = (
        request.get('action') in ('dispatch-board', 'dispatch')
        or (request.get('action') == 'work' and isinstance(request.get('args'), list) and request['args'][:1] == ['board'])
    )
    if _is_s1_board_action and authority_config is not None:
        import dispatch_authority as _da_db
        denied_db = _da_db.verify_web_actor_binding(authority_config, request)
        if denied_db is not None:
            return denied_db
    else:
        denied=http_actor_denial(request,authority_config)
        if denied is not None:return denied
    # And a name WITHOUT that shape, sent by the web service with a descriptor, is written only
    # by a worker credential inside a namespace that is nobody else's (kittrial-5bb.184).
    denied=descriptor_actor_denial(request,authority_config,lambda rows=False,own=():reserved_actors(root,path,rows,own))
    if denied is not None:return denied
    # The block must be FOR this request (kittrial-5bb.261): the project it names is this
    # project, and the capability it names is the one this action needs. Before any action.
    denied=block_mismatch_denial(request,authority_config)
    if denied is not None:return denied
    if request.get('action')=='session':
        from sessions import execute as session_execute
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(a,str) or '\0' in a for a in args):raise ValueError('Expected argument list')
        if args[:1]!=['register'] and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}',actor):raise ValueError('Supply a session actor')
        session_warnings=[]
        def export():
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,['export','--all'],scoped=False),environment(root)))
            if warnings:session_warnings.append(warnings)
            return stdout
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=session_execute(path,name,args,export,actor=actor,principal=key_principal)
        result['provenance'] = {'kit': report(Path(__file__).resolve().parent, 'kit')}
        answer={'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(session_warnings)}
        # The session writes are not guarded writes; they carry the server's time all the same
        # (kittrial-5bb.97). show and run status only read.
        # A request that is already recorded writes nothing (`reconciled`) and carries none.
        writes=args[:1] in (['register'],['resume']) or (args[:1]==['run'] and args[1:2] in (['start'],['heartbeat'],['end']))
        if writes and result.get('reconciled') is not True:stamp_write(answer)
        return answer
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}',actor):raise ValueError('Supply a short contributor/session actor')
    action=request.get('action','bd')
    import task_files
    if action in task_files.FRAMED_ACTIONS:
        # Only the framed reader of main() builds a Frame; a JSON request that names one of these actions has no
        # bytes to take or to give, and the web service never carries them (kittrial-5bb.384).
        if frame is None or authority_config is not None:
            raise ValueError('%s is a framed request: use the client\'s files command over SSH'%action)
        return framed_files(root,path,actor,request,frame)
    if action == 'find':
        if authority_config is not None:
            raise ValueError('HTTP find is not implemented; use the host or confined contributor read')
        return find_read(root, path, name, request, key_projects, key_principal)
    if action in ('dispatch-board', 'dispatch'):
        # kittrial-5bb.687.1 S1 (S6 + C1 + cx2): pre-lock scope branching BEFORE taking any project lock
        # so shared-lane writes lock ONLY the program store (and area-first on shared security),
        # making nested cross-project locks impossible by construction.
        # Program identity and link state are ALWAYS derived server-side from trusted reference records,
        # NEVER from the request body (cx2).
        import dispatch_board
        args = request.get('args', [])
        if not isinstance(args, list) or not args or not isinstance(args[0], str):
            raise ValueError('dispatch-board requires an operation name')
        op = args[0]
        if op in ('read', 'seed'):
            raise ValueError('dispatch-board %s is not a valid endpoint write action' % op)
        body = request.get('body')
        if body is None and len(args) >= 2 and isinstance(args[1], str) and args[1].startswith('@attachment:'):
            att = request.get('attachments', {}).get(args[1].partition(':')[2], {})
            if not isinstance(att, dict) or not isinstance(att.get('text'), str):
                raise ValueError('Invalid dispatch-board payload attachment')
            body = dispatch_board.parse_request_payload(att['text'])
        if not isinstance(body, dict):
            raise ValueError('dispatch-board requires a JSON object payload')
        operators = configured_operators(root)
        # C11 / r3-m1 / v3.2: Authority MUST come ONLY from server-side Principal via dispatch_authority!
        # Verify live session/credential identity WITHOUT requiring direct area CAP_COORDINATE first so
        # Q1 web_operators and Q2 LIVE program coordinators get identical S1 standing on both web backends.
        if authority_config is None:
            # SSH/host dispatch-board writes require operator standing; refuse non-operator keys
            # immediately (403) before reading program link references or bd!
            if not _ssh_dispatch_operator_standing(path, actor, operators, key_projects, key_principal):
                from dispatch_pairing import PairingRefusal
                raise PairingRefusal(
                    'Dispatch %s refused: principal-bound listed operator authority required over SSH/host.' % op,
                    status=403, code='forbidden',
                )
        dctx = _resolve_dispatch_context(
            root, path, name, actor, authority_config=authority_config,
            authority_state=authority_state, operators=operators, uid=None,
            key_projects=key_projects, key_principal=key_principal,
            web_has_coord=False, require_authority_read=True,
            project_path=lambda other: project_dir(root, other),
            request=request,
            verify_project_capability=False,
            read_only=(op == 'unlink'),
        )
        if not (dctx['is_pm'] or dctx['is_area_coord']):
            from dispatch_pairing import PairingRefusal
            raise PairingRefusal(
                'Dispatch %s refused: verified coordinator or PM standing required.' % op,
                status=403, code='forbidden',
            )
        uid = dctx['principal'].user_id if (dctx.get('principal') is not None and dctx['principal'].is_p1) else None
        # Never let caller-supplied body['link_state'] or body['program'] override trusted server derivation!
        clean_body = dict(body)
        clean_body.pop('link_state', None)
        unlink_prog_path = dctx['program_path']
        unlink_prog_id = dctx['program']
        if op != 'unlink':
            clean_body.pop('program', None)
        elif dctx['program'] and clean_body.get('program') != dctx['program']:
            from dispatch_pairing import PairingRefusal
            raise PairingRefusal(
                'Unlink refused: body program %r does not match trusted server link program %r'
                % (clean_body.get('program'), dctx['program']),
                status=409, code='override_refused',
            )
        elif not dctx['program']:
            # G05: INDETERMINATE area whose program.member-of ref was removed may still unlink when
            # body['program'] names a valid program whose dispatch board exists and does not list the area.
            cand_prog = clean_body.get('program')
            if isinstance(cand_prog, str) and cand_prog.strip():
                try:
                    cand_pdir = project_dir(root, cand_prog.strip())
                except ValueError as err:
                    from dispatch_pairing import PairingRefusal
                    raise PairingRefusal(
                        'Unlink refused: invalid program name %r (%s)' % (cand_prog, err),
                        status=422, code='invalid_field',
                    ) from None
                unlink_prog_path = cand_pdir
                unlink_prog_id = cand_prog.strip()
        # Resolve authoritative native task labels pre-lock if enqueue/start/update names a task.
        # r2-3: NEVER collapse a failed task-label lookup into an empty tuple (); preserve unknown (None)
        # so execute_locked_mutation refuses fail-closed when security status cannot be verified!
        native_labels = ()
        labels_error = None
        task_hint = None
        if op == 'enqueue' and isinstance(clean_body.get('entry'), dict):
            task_hint = clean_body['entry'].get('item')
        elif op == 'update' and clean_body.get('lane_id') and clean_body.get('entry_id'):
            for st_cand in (dctx['program_store'], dctx['area_store']):
                snap_c = st_cand.read_raw() if st_cand is not None else None
                if isinstance(snap_c, dict):
                    q_c = (snap_c.get('queues') or {}).get(clean_body['lane_id']) or {}
                    for e_c in ([q_c['current']] if q_c.get('current') else []) + list(q_c.get('queue') or []):
                        if isinstance(e_c, dict) and e_c.get('entry_id') == clean_body['entry_id']:
                            task_hint = e_c.get('item')
                            break
        elif op == 'start' and clean_body.get('lane_id'):
            for st_cand in (dctx['program_store'], dctx['area_store']):
                snap_c = st_cand.read_raw() if st_cand is not None else None
                if isinstance(snap_c, dict):
                    q_c = (snap_c.get('queues') or {}).get(clean_body['lane_id']) or {}
                    if q_c.get('queue'):
                        task_hint = q_c['queue'][0].get('item')
                        break
        if isinstance(task_hint, str) and task_hint.strip():
            try:
                out_t, _ = native.split(native.run(native.argv(root, path, actor, ['show', task_hint, '--json']), environment(root)))
                rows_t = dispatch_board.export_requirements.parse_json(out_t) if out_t.strip() else []
                row_t = rows_t[0] if isinstance(rows_t, list) and rows_t else (rows_t if isinstance(rows_t, dict) else None)
                if not isinstance(row_t, dict):
                    native_labels = None
                    labels_error = 'task %s not found or unreadable' % task_hint
                else:
                    import dispatch_pairing as _dp_lbl
                    extracted_lbls = _dp_lbl.extract_native_labels(row_t)
                    if extracted_lbls is None:
                        native_labels = None
                        labels_error = 'task %s labels field missing or malformed' % task_hint
                    else:
                        native_labels = extracted_lbls
            except Exception as err:
                native_labels = None
                labels_error = str(err)
        import contextlib as _cl_db
        import interface_lock as _iflock_db

        @_cl_db.contextmanager
        def _authorize_under_lock(target_project=None, lock_kind=None):
            """D01 / B6 / B7: Hold authority SH lock continuously across fresh decide_authority() AND write!"""
            import dispatch_authority
            import http_authority
            from http_authority import file_lock as _recheck_file_lock
            from read_cache import cached_export_rows as _recheck_cached_export_rows
            import reference_records
            from dispatch_pairing import PairingRefusal

            store_p, lock_p = _resolve_ssh_authority_lock_and_store(root, authority_config)
            lock_cm = _recheck_file_lock(lock_p, shared=True) if lock_p is not None else _cl_db.nullcontext()
            with lock_cm:
                fresh_state = dctx.get('authority_state')
                if store_p is not None:
                    try:
                        store_exists = store_p.exists() or store_p.is_symlink()
                    except OSError as err:
                        raise PairingRefusal(
                            'Dispatch %s refused: authority store path unreadable under lock (%s).' % (op, err),
                            status=503, code='authority_unreadable',
                        ) from None
                    if authority_config is not None or store_exists:
                        try:
                            fresh_state = http_authority.read_state(store_p)
                        except Exception as err:
                            raise PairingRefusal(
                                'Dispatch %s refused: authority store unreadable under lock (%s).' % (op, err),
                                status=503, code='authority_unreadable',
                            ) from None
                if authority_config is not None and not isinstance(fresh_state, dict):
                    raise PairingRefusal(
                        'Dispatch %s refused: authority store unreadable under lock.' % op,
                        status=503, code='authority_unreadable',
                    )
                fresh_ops = configured_operators(root)
                fresh_web_ops = dispatch_authority.configured_web_operators(root, strict=(authority_config is not None))
                fresh_owners = dctx.get('owners')
                try:
                    from sessions import owners as _session_owners
                    fresh_owners = _session_owners(path)
                except (ValueError, OSError):
                    fresh_owners = None

                # D01 / C01 / G03: Re-read BOTH area AND program link refs under held interface_lock(SH)
                # (zero nested cross-project locks; outer interface_lock(SH) prevents concurrent program.* mutations!)
                # and refuse 409 concurrent_state_change if either side's link version or link state drifted!
                fresh_area_refs = dctx.get('area_ref_items')
                def _run_proj_f(proj_p):
                    def _rf(argv_f):
                        stdout_f, _ = native.split(native.run(native.argv(root, proj_p, actor, argv_f), environment(root)))
                        return stdout_f
                    return _rf
                if (path / '.beads' / 'metadata.json').is_file():
                    try:
                        arows_f = _recheck_cached_export_rows(root, path, _run_proj_f(path), name)
                        fresh_area_refs = reference_records.links(arows_f, fresh_ops).get('items') or []
                    except Exception as err:
                        raise PairingRefusal(
                            'Dispatch %s refused: area link references unreadable under lock (%s).' % (op, err),
                            status=503, code='link_unreadable',
                        ) from None
                fresh_prog_cache = {}
                def _prog_ref_loader_f(pn):
                    try:
                        pp_f = project_dir(root, pn)
                    except ValueError as err:
                        raise PairingRefusal(
                            'Dispatch %s refused: invalid program reference %r under lock (%s).' % (op, pn, err),
                            status=409, code='non_live_link',
                        ) from None
                    if not (pp_f / '.beads' / 'metadata.json').is_file():
                        fresh_prog_cache[pn] = []
                        return []
                    try:
                        prows_f = _recheck_cached_export_rows(root, pp_f, _run_proj_f(pp_f), pn)
                        pitems_f = reference_records.links(prows_f, fresh_ops).get('items') or []
                        fresh_prog_cache[pn] = pitems_f
                        return pitems_f
                    except Exception as err:
                        raise PairingRefusal(
                            'Dispatch %s refused: program link references unreadable under lock (%s).' % (op, err),
                            status=503, code='link_unreadable',
                        ) from None
                fresh_link = dispatch_board.resolve_program_link(
                    name,
                    area_ref_items=fresh_area_refs,
                    program_ref_loader=_prog_ref_loader_f,
                    authority_state=fresh_state,
                )
                fresh_prog_id = fresh_link.get('program')
                fresh_link_state = fresh_link.get('link_state')
                fresh_link_acc = fresh_link.get('link_accepted_at')
                fresh_ref_cnt = fresh_link.get('program_ref_count')
                fresh_area_ver = _ref_items_version(fresh_area_refs)
                fresh_prog_ver = (_ref_items_version(fresh_prog_cache.get(fresh_prog_id))
                                  if (fresh_prog_id and fresh_prog_id in fresh_prog_cache) else None)
                if (fresh_area_ver != dctx.get('area_ref_version')
                        or fresh_prog_ver != dctx.get('program_ref_version')
                        or fresh_link_state != dctx.get('link_state')
                        or fresh_prog_id != dctx.get('program')
                        or fresh_ref_cnt != dctx.get('program_ref_count')):
                    raise PairingRefusal(
                        'Dispatch %s refused: program link references changed before lock acquisition for %s; retry.' % (op, name),
                        status=409, code='concurrent_state_change',
                    )
                fresh_area_snap = dctx['area_store'].read_raw() if dctx['area_store'].exists() else None
                fresh_prog_snap = None
                fresh_unlink_prog = None
                fresh_corrupt = dctx.get('corrupt_reason')
                if dctx.get('program_store') is not None and dctx['program_store'].exists():
                    try:
                        fresh_prog_snap = dctx['program_store'].read_raw()
                    except PairingRefusal as err:
                        fresh_prog_snap = None
                        fresh_corrupt = str(err)
                elif fresh_prog_id is None and isinstance(fresh_area_snap, dict):
                    # G3: Re-read unlink_program_board fresh from disk under hold #2 (never reuse stale hold #1 snapshot!).
                    unl_f = fresh_area_snap.get('unlinked')
                    if isinstance(unl_f, dict) and unl_f.get('kind') == 'dispatch-unlink-v1' and isinstance(unl_f.get('program'), str):
                        try:
                            up_dir_f = project_dir(root, unl_f['program'])
                            up_st_f = dispatch_board.HostDispatchStore(up_dir_f, unl_f['program'])
                            fresh_unlink_prog = up_st_f.read_raw() if up_st_f.exists() else None
                        except Exception as err:
                            raise PairingRefusal(
                                'Dispatch %s refused: unlink program board for %s cannot be read under lock (%s).' % (op, name, err),
                                status=503, code='board_unreadable',
                            ) from None
                if fresh_prog_id is None:
                    old_unl_prog = dctx.get('unlink_program_board')
                    old_unl_rev = old_unl_prog.get('revision') if isinstance(old_unl_prog, dict) else None
                    fresh_unl_rev = fresh_unlink_prog.get('revision') if isinstance(fresh_unlink_prog, dict) else None
                    if ((old_unl_prog is None) != (fresh_unlink_prog is None)
                            or old_unl_rev != fresh_unl_rev
                            or fresh_unlink_prog != old_unl_prog):
                        raise PairingRefusal(
                            'Dispatch %s refused: unlink program board changed before lock acquisition for %s; retry.' % (op, name),
                            status=409, code='concurrent_state_change',
                        )

                eff_target_f = target_project or name
                eff_scope_f = 'shared' if (fresh_prog_id and eff_target_f == fresh_prog_id) else 'area'
                fresh_ev = dispatch_authority.LinkEvidence(
                    discovery='active_candidate',
                    area_board=fresh_area_snap,
                    program_board=fresh_prog_snap,
                    unlink_program_board=fresh_unlink_prog,
                    linked_program=fresh_prog_id,
                    link_state=fresh_link_state,
                    link_accepted_at=fresh_link_acc,
                    program_ref_count=fresh_ref_cnt,
                    program_ever_history=bool(dctx.get('program_ever')),
                    corrupt_reason=fresh_corrupt,
                    area_ref_version=fresh_area_ver,
                    program_ref_version=fresh_prog_ver,
                )
                fresh_dec = dispatch_authority.decide_authority(
                    backend='canonical',
                    principal_evidence={
                        'actor': actor, 'authority_config': authority_config, 'request': request,
                        'via_ssh': (False if authority_config is not None else None),
                        'key_projects': key_projects, 'key_principal': key_principal,
                        'verify_project_capability': False,
                    },
                    area_project=name,
                    target_project=eff_target_f,
                    target_scope=eff_scope_f,
                    evidence=fresh_ev,
                    authority_state=fresh_state,
                    operators=fresh_ops,
                    web_operators=fresh_web_ops,
                    owners=fresh_owners,
                )
                if authority_config is not None and (fresh_dec.principal is None or not fresh_dec.principal.verified):
                    raise PairingRefusal(
                        'Dispatch %s refused: authentication is no longer valid under lock.' % op,
                        status=401, code='unauthenticated',
                    )
                yield fresh_dec

        with _iflock_db.held(root, shared=True):
            result = dispatch_board.execute_locked_mutation(
                root=root, area_path=path, area_id=name,
                program_path=(unlink_prog_path if op == 'unlink' else dctx['program_path']),
                program_id=(unlink_prog_id if op == 'unlink' else dctx['program']),
                operation=op, payload=clean_body, caller=uid or actor,
                caller_area=name,
                native_labels=native_labels, labels_error=labels_error,
                decision_loader=dctx['decision_loader'],
                decision=dctx.get('decision'),
                authorize_under_lock=_authorize_under_lock,
                lock_timeout=_iflock_db.TIMEOUT,
            )
        return {'returncode': 0, 'stdout': json.dumps(result, ensure_ascii=False, indent=2) + '\n', 'stderr': ''}
    if action in ('handoff','review','work','wait','waiting') and not (action=='waiting' and isinstance(request.get('args'),list) and request.get('args')[:1]==['snooze']):
        from work import execute as work_execute
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) or '\0' in x for x in args):raise ValueError('Expected argument list')
        run_warnings=[]
        def run(argv):
            if rows is not None:
                # kittrial-5bb.592 r5: the direct read holds its rows; a step that would read bd refuses, and the caller
                # reads this project the work path's way instead.
                raise ValueError('The direct read holds no native state')
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        # The instrumented runner is the work effect's only route to native state, so
        # a validation refusal raised before any write is provably pre-effect.
        runner=NativeRunner(run, project=path)
        # A malformed review_workflow_writes value reads as OFF and warns instead of
        # failing every work/review action (kittrial-5bb.110 item 2).
        switch_warnings=[]
        review_writes=configured_review_writes(root,warnings=switch_warnings)
        # kittrial-5bb.284: the direction readers must not report an outstanding direction
        # that no reader could ever disposition. The installation switch is read here, once,
        # exactly as review_workflow_writes is.
        from briefing import checkpoint_writes_enabled
        provenance_writes=checkpoint_writes_enabled(root)
        rules=configured_coordinator_rules(root,warnings=switch_warnings)
        run_warnings.extend(switch_warnings)
        # The principal rule of slice 7 and the party comparison of rule 3 both need the
        # project's actor -> principal map, and only when a rule that consults it is on:
        # an installation that configures nothing reads no registry here. Advisory
        # reads retain name comparison on failure; independent-approval writers
        # must load ownership strictly, even for a directly listed operator.
        registry_rule='coordinator_writes' if rules['coordinator_writes'] else 'independent_approval'
        if rules['coordinator_writes'] or rules['independent_approval']:
            owners=owner_loader(path,registry_rule)
        elif action=='review':
            # The party rule of attest/hold/release-hold is not switchable
            # (kittrial-5bb.10 review item 2): a review action always carries the lazy
            # map, and a damaged registry is reported by the write ("parties could not
            # be compared") instead of refusing. Nothing else reads it while the rules
            # are off.
            owners=party_owner_loader(path)
        else:
            owners=None
        # The lanes read's route isolation (kittrial-5bb.263): the host route and a key
        # bound to an operator may see every lane; any other bound key sees only its own
        # row. `configured_operators` is read once here and passed on unchanged.
        # "Operator" uses the kit's ONE definition (`review_workflow.listed_operator_actor`):
        # a listed name, or an actor bound to a listed principal. `owners` is the map the
        # rules already loaded; on a bound-key route that does not need a rule, it is read
        # advisory here (key_principal_refusal already reads the same registry for a bound
        # key), and a failure falls back to the plain name inside `lanes_scope_for`.
        #
        # Merge note (16e68c7): the web-approval fact is no longer computed inline here as
        # `web_approval`; that branch verified it with `verified_web_authority(...)` and
        # passes that boolean, so this side keeps only its own lanes isolation.
        operators=configured_operators(root)
        lanes_owners=owners
        if lanes_owners is None and key_principal is not None:
            def load_lanes_owners():
                import sessions
                return sessions.owners(path)
            lanes_owners=load_lanes_owners
        lanes_scope=lanes_scope_for(actor,operators,key_principal,lanes_owners,key_projects=key_projects)
        # A caller may ASK for the contributor view of the lanes board (kittrial-5bb.263
        # section 4): the web service calls this endpoint without a bound key, so its own
        # route asks for `own` explicitly when its viewer is neither an owner nor a
        # coordinator. Only the narrowing is honoured (see `lanes_scope_requested`), so the
        # scope this endpoint computed for its own callers stays authoritative for them.
        lanes_scope=lanes_scope_requested(
            lanes_scope,request.get('lanes_scope') if isinstance(request,dict) else None)
        git_obs=None
        dispatch_ctx=None
        is_review_write = action=='review' and not (len(args)==1 or args[1:]==['--rounds'])
        is_work_board = (action=='work' and args[:1]==['board'])
        pre_active_cand = False
        if is_review_write or is_work_board:
            import contextlib as _cl_wb
            import dispatch_authority as _da_wb
            import dispatch_board as _db_wb
            import dispatch_pairing as _dp_wb
            import interface_lock as _il_wb
            _defer_h1 = bool(is_work_board and authority_config is not None)
            try:
                pre_active_cand = bool(_area_may_have_board(root, path, name) or _db_wb.read_program_ever_history(path, name))
            except (_dp_wb.PairingRefusal, OSError):
                if not _defer_h1:
                    raise
                pre_active_cand = True
            uid_d, _ = (_verified_dispatch_web_uid(request, authority_config, name, capability=None)
                        if not is_work_board else (None, False))
            _if_pre_cm = _il_wb.held(root, shared=True) if pre_active_cand else _cl_wb.nullcontext()
            with _if_pre_cm:
                dispatch_ctx = _resolve_dispatch_context(
                    root, path, name, actor, authority_config=authority_config,
                    authority_state=authority_state, operators=operators, uid=uid_d,
                    key_projects=key_projects, key_principal=key_principal,
                    project_path=lambda other: project_dir(root, other),
                    request=request,
                    verify_project_capability=(not is_work_board),
                    requested_scope=(request.get('lanes_scope') if (is_work_board and isinstance(request, dict)) else None),
                    lock_timeout=(_il_wb.TIMEOUT if pre_active_cand else None),
                    defer_board_errors=_defer_h1,
                )
            if is_work_board:
                board_decision = dispatch_ctx['decision']
                if authority_config is not None:
                    princ_b = board_decision.principal
                    if princ_b is None or not princ_b.verified:
                        return {'returncode': 126, 'stdout': '', 'stderr': 'Authentication is no longer valid\n', 'authority_status': 401}
                    # D15 / G4 (B3) / R11-04 / R12-M1 / GLM-N6: Q1 web_operators, superusers, LIVE program PMs, and area coordinators have
                    # standing without ordinary area CAP_READ; everyone else MUST pass CAP_READ BEFORE
                    # disclosing ANY project-specific discovery, marker, lock, ref, or board error (zero existence oracle!).
                    _has_standing_h1 = bool(board_decision.is_operator or board_decision.is_pm or board_decision.is_area_coord)
                    if (not _has_standing_h1
                            and dispatch_ctx.get('area_board_error') is not None
                            and board_decision.evidence.corrupt_reason is not None
                            and board_decision.evidence.link_state == 'linked'
                            and board_decision.evidence.program_ref_count == 1
                            and board_decision.evidence.linked_program):
                        import dataclasses as _dc_h1
                        _dec_h1_st = _da_wb.decide_authority(
                            backend='canonical',
                            principal_evidence={
                                'actor': actor, 'authority_config': authority_config, 'request': request,
                                'via_ssh': None, 'key_projects': key_projects, 'key_principal': key_principal,
                                'fallback_uid': uid_d, 'verify_project_capability': False,
                            },
                            area_project=name, target_project=name, target_scope='area',
                            evidence=_dc_h1.replace(board_decision.evidence, corrupt_reason=None),
                            authority_state=dispatch_ctx.get('authority_state'),
                            operators=configured_operators(root),
                            web_operators=dispatch_ctx.get('web_operators'),
                            owners=dispatch_ctx.get('owners'),
                            requested_scope=(request.get('lanes_scope') if isinstance(request, dict) else None),
                        )
                        _has_standing_h1 = bool(_dec_h1_st.is_operator or _dec_h1_st.is_pm or _dec_h1_st.is_area_coord)
                    if not _has_standing_h1:
                        import http_authority as _ha_b
                        auth_b = request.get('authority') if isinstance(request.get('authority'), dict) else None
                        if auth_b is None:
                            return {'returncode': 126, 'stdout': '', 'stderr': 'Live authority descriptor required\n', 'authority_status': 401}
                        desc_b = {k: v for k, v in auth_b.items() if k not in ('store', 'lock')}
                        try:
                            _ha_b.decide(dispatch_ctx.get('authority_state'), desc_b)
                        except _ha_b.AuthorityDenied as _den_b:
                            return {'returncode': 126, 'stdout': '', 'stderr': '%s\n' % _den_b.message, 'authority_status': _den_b.status}
                if dispatch_ctx.get('deferred_discovery_error') is not None:
                    raise dispatch_ctx['deferred_discovery_error']
                if dispatch_ctx.get('area_board_error') is not None:
                    raise dispatch_ctx['area_board_error']
                _dp_wb.evaluate_board_activation(decision=board_decision, item_label=name)
                board_scope_b = board_decision.require_board_read_scope()
                dispatch_ctx['board_scope'] = board_scope_b
        if action=='review':
            import review_standards
            def _show_single_prelock(tid):
                out,_=native.split(native.run(native.argv(root,path,actor,['show',tid,'--json','--include-comments']),environment(root)))
                return out
            git_obs=review_standards.inspect_review_git_prelock(
                root,path,name,args,request.get('attachments',{}),_show_single_prelock,
                actor=actor,operators=operators,
                coordinator_writes=rules['coordinator_writes'],owners=owners,
                verified_web_authority=verified_web_authority(request,authority_config,CAP_APPROVE,name),
                dispatch_context=dispatch_ctx)
        def _refresh_dispatch_decision_under_lock():
            """B6-ii / D01 / R11-04: Re-verify board markers & re-derive AuthorityDecision under held project + authority locks."""
            import dispatch_authority as _da_rl
            import dispatch_board as _db_rl
            import dispatch_pairing as _dp_rl
            import http_authority as _ha_rl
            _defer_h2 = bool(is_work_board and authority_config is not None)
            deferred_h2_err = None
            deferred_board_err_rl = None
            if not pre_active_cand:
                try:
                    _h2_markers_now = bool(_area_may_have_board(root, path, name) or _db_rl.read_program_ever_history(path, name))
                except (_dp_rl.PairingRefusal, OSError) as _h2_m_err:
                    if not _defer_h2:
                        raise
                    if deferred_h2_err is None:
                        deferred_h2_err = _h2_m_err
                    _h2_markers_now = False
                if _h2_markers_now:
                    _marker_err = _dp_rl.PairingRefusal(
                        'Dispatch board markers changed under lock for %s; retry the operation.' % name,
                        status=409, code='concurrent_state_change',
                    )
                    if not _defer_h2:
                        raise _marker_err
                    if deferred_h2_err is None:
                        deferred_h2_err = _marker_err
                elif authority_config is None:
                    return None
            # Re-read fresh authority state (caller already holds authority lock EX or SH), boards, owners, operators.
            store_rl, _ = _resolve_ssh_authority_lock_and_store(root, authority_config)
            st_rl = dispatch_ctx.get('authority_state')
            if store_rl is not None:
                try:
                    present_rl = store_rl.exists() or store_rl.is_symlink()
                except OSError as err:
                    raise _dp_rl.PairingRefusal(
                        'Pairing refused: authority state path for %s cannot be verified (%s)' % (name, err),
                        status=503, code='authority_unreadable',
                    ) from None
                if authority_config is not None or present_rl:
                    try:
                        st_rl = _ha_rl.read_state(store_rl)
                    except Exception as err:
                        raise _dp_rl.PairingRefusal(
                            'Pairing refused: authority state for %s cannot be verified (%s)' % (name, err),
                            status=503, code='authority_unreadable',
                        ) from None
            ops_rl = configured_operators(root)
            web_ops_rl = _da_rl.configured_web_operators(root, strict=False)
            owned_rl = dispatch_ctx.get('owners')
            try:
                from sessions import owners as _so_rl
                owned_rl = _so_rl(path)
            except (ValueError, OSError):
                if key_principal is not None:
                    raise _dp_rl.PairingRefusal(
                        'Pairing refused: session owners map for %s cannot be verified.' % name,
                        status=503, code='owners_unreadable',
                    ) from None
            area_store_rl = dispatch_ctx['area_store']
            area_snap_rl = None
            prog_snap_rl = None
            unlink_snap_rl = dispatch_ctx.get('unlink_program_board')
            if pre_active_cand:
                if _defer_h2:
                    try:
                        if area_store_rl.exists():
                            area_snap_rl = area_store_rl.read_raw()
                    except (_dp_rl.PairingRefusal, OSError) as err:
                        deferred_board_err_rl = err
                elif area_store_rl.exists():
                    area_snap_rl = area_store_rl.read_raw()
                p_store_rl = dispatch_ctx.get('program_store')
                if p_store_rl is not None:
                    if _defer_h2:
                        try:
                            if p_store_rl.exists():
                                prog_snap_rl = p_store_rl.read_raw()
                        except (_dp_rl.PairingRefusal, OSError) as err:
                            if deferred_board_err_rl is None:
                                deferred_board_err_rl = err
                    elif p_store_rl.exists():
                        prog_snap_rl = p_store_rl.read_raw()
                if prog_snap_rl is None and isinstance(area_snap_rl, dict):
                    unl_rl = area_snap_rl.get('unlinked')
                    if isinstance(unl_rl, dict) and unl_rl.get('kind') == 'dispatch-unlink-v1' and isinstance(unl_rl.get('program'), str):
                        try:
                            up_dir_rl = project_dir(root, unl_rl['program'])
                            up_st_rl = _db_rl.HostDispatchStore(up_dir_rl, unl_rl['program'])
                            unlink_snap_rl = up_st_rl.read_raw() if up_st_rl.exists() else None
                        except Exception as err:
                            _unl_err = _dp_rl.PairingRefusal(
                                'Pairing refused: unlink program board for %s cannot be read under lock (%s).' % (name, err),
                                status=503, code='board_unreadable',
                            )
                            if _defer_h2:
                                if deferred_board_err_rl is None:
                                    deferred_board_err_rl = _unl_err
                            else:
                                raise _unl_err from None
            old_ev = dispatch_ctx['decision'].evidence
            # C01 / F3 / G04 / R11-04: Re-read BOTH area AND program references under hold #2 (interface_lock(SH) held)
            # and refuse 409 concurrent_state_change on ANY link/version drift between hold #1 and hold #2!
            # On web work board (_defer_h2), defer 409 drift until AFTER fresh read standing is verified!
            fresh_link_state_rl = old_ev.link_state
            fresh_prog_id_rl = old_ev.linked_program
            fresh_link_acc_rl = old_ev.link_accepted_at
            fresh_ref_cnt_rl = old_ev.program_ref_count
            area_ref_ver_rl = old_ev.area_ref_version
            prog_ref_ver_rl = old_ev.program_ref_version
            _has_meta_rl = False
            _meta_failed_rl = False
            if pre_active_cand:
                try:
                    _has_meta_rl = (path / '.beads' / 'metadata.json').is_file()
                except OSError as err:
                    if not _defer_h2:
                        raise
                    if deferred_h2_err is None:
                        deferred_h2_err = err
                    _meta_failed_rl = True
                if not _has_meta_rl and not _meta_failed_rl:
                    _h2_meta_err = _dp_rl.PairingRefusal(
                        'Pairing refused: area %s lacks readable beads metadata under lock to verify link status.' % (name,),
                        status=503, code='link_unreadable',
                    )
                    if not _defer_h2:
                        raise _h2_meta_err
                    if deferred_h2_err is None:
                        deferred_h2_err = _h2_meta_err
                    _meta_failed_rl = True
                if _meta_failed_rl:
                    fresh_prog_id_rl = None
                    fresh_link_state_rl = None
                    fresh_link_acc_rl = None
                    fresh_ref_cnt_rl = 0
                    area_ref_ver_rl = None
                    prog_ref_ver_rl = None
            if pre_active_cand and _has_meta_rl:
                from read_cache import cached_export_rows as _rl_cached_export_rows
                import reference_records as _rr_rl
                def _run_proj_rl(proj_p):
                    def _rr_fn(argv_r):
                        so_r, _ = native.split(native.run(native.argv(root, proj_p, actor, argv_r), environment(root)))
                        return so_r
                    return _rr_fn
                _rl_ref_failed = False
                area_refs_rl = []
                try:
                    arows_rl = _rl_cached_export_rows(root, path, _run_proj_rl(path), name)
                    area_refs_rl = _rr_rl.links(arows_rl, ops_rl).get('items') or []
                except Exception as err:
                    _h2_aref_err = _dp_rl.PairingRefusal(
                        'Area link references unreadable under lock for %s (%s).' % (name, err),
                        status=503, code='link_unreadable',
                    )
                    if not _defer_h2:
                        raise _h2_aref_err from None
                    if deferred_h2_err is None:
                        deferred_h2_err = _h2_aref_err
                    _rl_ref_failed = True
                    fresh_prog_id_rl = None
                    fresh_link_state_rl = None
                    fresh_link_acc_rl = None
                    fresh_ref_cnt_rl = 0
                    area_ref_ver_rl = None
                    prog_ref_ver_rl = None
                if not _rl_ref_failed:
                    area_ref_ver_rl = _ref_items_version(area_refs_rl)
                    prog_refs_rl_cache = {}
                    _rl_prog_ref_failed = False
                    def _prog_ref_loader_rl(pn):
                        nonlocal _rl_prog_ref_failed, deferred_h2_err
                        try:
                            pp_rl = project_dir(root, pn)
                        except ValueError as err:
                            _h2_inv_err = _dp_rl.PairingRefusal(
                                'Invalid program reference %r under lock for %s (%s).' % (pn, name, err),
                                status=409, code='non_live_link',
                            )
                            if not _defer_h2:
                                raise _h2_inv_err from None
                            if deferred_h2_err is None:
                                deferred_h2_err = _h2_inv_err
                            _rl_prog_ref_failed = True
                            return []
                        try:
                            _has_pm_rl = (pp_rl / '.beads' / 'metadata.json').is_file()
                        except OSError as err:
                            if not _defer_h2:
                                raise
                            if deferred_h2_err is None:
                                deferred_h2_err = err
                            _rl_prog_ref_failed = True
                            return []
                        if not _has_pm_rl:
                            prog_refs_rl_cache[pn] = []
                            return []
                        try:
                            prows_rl = _rl_cached_export_rows(root, pp_rl, _run_proj_rl(pp_rl), pn)
                            pitems_rl = _rr_rl.links(prows_rl, ops_rl).get('items') or []
                            prog_refs_rl_cache[pn] = pitems_rl
                            return pitems_rl
                        except Exception as err:
                            _h2_pref_err = _dp_rl.PairingRefusal(
                                'Program link references unreadable under lock for %s (%s).' % (pn, err),
                                status=503, code='link_unreadable',
                            )
                            if not _defer_h2:
                                raise _h2_pref_err from None
                            if deferred_h2_err is None:
                                deferred_h2_err = _h2_pref_err
                            _rl_prog_ref_failed = True
                            return []
                    link_rl = _db_rl.resolve_program_link(
                        name,
                        area_ref_items=area_refs_rl,
                        program_ref_loader=_prog_ref_loader_rl,
                        authority_state=st_rl,
                    )
                    if _rl_prog_ref_failed and _defer_h2:
                        # R12-M1: A LIVE program PM whose standing depended on failed Hold #2 link read counts as without standing.
                        fresh_prog_id_rl = None
                        fresh_link_state_rl = None
                        fresh_link_acc_rl = None
                        fresh_ref_cnt_rl = 0
                        prog_ref_ver_rl = None
                    else:
                        fresh_prog_id_rl = link_rl.get('program')
                        fresh_link_state_rl = link_rl.get('link_state')
                        fresh_link_acc_rl = link_rl.get('link_accepted_at')
                        fresh_ref_cnt_rl = link_rl.get('program_ref_count')
                        prog_ref_ver_rl = (_ref_items_version(prog_refs_rl_cache.get(fresh_prog_id_rl))
                                           if (fresh_prog_id_rl and fresh_prog_id_rl in prog_refs_rl_cache) else None)
                        if (area_ref_ver_rl != old_ev.area_ref_version
                                or prog_ref_ver_rl != old_ev.program_ref_version
                                or fresh_link_state_rl != old_ev.link_state
                                or fresh_prog_id_rl != old_ev.linked_program
                                or fresh_ref_cnt_rl != old_ev.program_ref_count):
                            _drift_err = _dp_rl.PairingRefusal(
                                'Dispatch link references changed between lock holds for %s; retry the operation.' % name,
                                status=409, code='concurrent_state_change',
                            )
                            if not _defer_h2:
                                raise _drift_err
                            if deferred_h2_err is None:
                                deferred_h2_err = _drift_err
            if pre_active_cand:
                try:
                    _pe_hist_rl = bool(_db_rl.read_program_ever_history(path, name) or old_ev.program_ever_history)
                except (_dp_rl.PairingRefusal, OSError) as _pe_rl_err:
                    if not _defer_h2:
                        raise
                    if deferred_h2_err is None:
                        deferred_h2_err = _pe_rl_err
                    _pe_hist_rl = True
            else:
                _pe_hist_rl = old_ev.program_ever_history
            ev_rl = _da_rl.LinkEvidence(
                discovery=old_ev.discovery,
                area_board=area_snap_rl,
                program_board=prog_snap_rl,
                unlink_program_board=unlink_snap_rl,
                linked_program=fresh_prog_id_rl,
                link_state=fresh_link_state_rl,
                link_accepted_at=fresh_link_acc_rl,
                program_ref_count=fresh_ref_cnt_rl,
                program_ever_history=_pe_hist_rl,
                corrupt_reason=(
                    str(deferred_board_err_rl) if deferred_board_err_rl is not None else old_ev.corrupt_reason
                ),
                area_ref_version=area_ref_ver_rl,
                program_ref_version=prog_ref_ver_rl,
            )
            uid_rl = (dispatch_ctx['principal'].user_id
                      if (dispatch_ctx.get('principal') is not None and dispatch_ctx['principal'].verified) else None)
            fresh_decision = _da_rl.decide_authority(
                backend='canonical',
                principal_evidence={
                    'actor': actor, 'authority_config': authority_config, 'request': request,
                    'via_ssh': None, 'key_projects': key_projects, 'key_principal': key_principal,
                    'fallback_uid': uid_rl, 'verify_project_capability': (not is_work_board),
                },
                area_project=name,
                target_project=name,
                target_scope='area',
                evidence=ev_rl,
                authority_state=st_rl,
                operators=ops_rl,
                web_operators=web_ops_rl,
                owners=owned_rl,
                requested_scope=(request.get('lanes_scope') if (is_work_board and isinstance(request, dict)) else None),
            )
            dispatch_ctx['decision'] = fresh_decision
            dispatch_ctx['principal'] = fresh_decision.principal
            dispatch_ctx['r3_state'] = fresh_decision.r3_state
            dispatch_ctx['is_pm'] = fresh_decision.is_pm
            dispatch_ctx['is_area_coord'] = fresh_decision.is_area_coord
            dispatch_ctx['authority_state'] = st_rl
            dispatch_ctx['owners'] = owned_rl
            dispatch_ctx['web_operators'] = web_ops_rl
            dispatch_ctx['unlink_program_board'] = unlink_snap_rl
            if is_work_board:
                if authority_config is not None:
                    princ_rl = fresh_decision.principal
                    if princ_rl is None or not princ_rl.verified:
                        return {'returncode': 126, 'stdout': '', 'stderr': 'Authentication is no longer valid\n', 'authority_status': 401}
                    _has_standing_rl = bool(fresh_decision.is_operator or fresh_decision.is_pm or fresh_decision.is_area_coord)
                    if (not _has_standing_rl
                            and deferred_board_err_rl is not None
                            and ev_rl.corrupt_reason is not None
                            and ev_rl.link_state == 'linked'
                            and ev_rl.program_ref_count == 1
                            and ev_rl.linked_program):
                        import dataclasses as _dc_rl
                        _dec_rl_st = _da_rl.decide_authority(
                            backend='canonical',
                            principal_evidence={
                                'actor': actor, 'authority_config': authority_config, 'request': request,
                                'via_ssh': None, 'key_projects': key_projects, 'key_principal': key_principal,
                                'fallback_uid': uid_rl, 'verify_project_capability': False,
                            },
                            area_project=name, target_project=name, target_scope='area',
                            evidence=_dc_rl.replace(ev_rl, corrupt_reason=None),
                            authority_state=st_rl,
                            operators=ops_rl, web_operators=web_ops_rl, owners=owned_rl,
                            requested_scope=(request.get('lanes_scope') if isinstance(request, dict) else None),
                        )
                        _has_standing_rl = bool(_dec_rl_st.is_operator or _dec_rl_st.is_pm or _dec_rl_st.is_area_coord)
                    if not _has_standing_rl:
                        auth_rl = request.get('authority') if isinstance(request.get('authority'), dict) else None
                        if auth_rl is None:
                            return {'returncode': 126, 'stdout': '', 'stderr': 'Live authority descriptor required\n', 'authority_status': 401}
                        desc_rl = {k: v for k, v in auth_rl.items() if k not in ('store', 'lock')}
                        try:
                            _ha_rl.decide(st_rl, desc_rl)
                        except _ha_rl.AuthorityDenied as _den_rl:
                            return {'returncode': 126, 'stdout': '', 'stderr': '%s\n' % _den_rl.message, 'authority_status': _den_rl.status}
                if deferred_h2_err is not None:
                    raise deferred_h2_err
                if deferred_board_err_rl is not None:
                    raise deferred_board_err_rl
                _dp_rl.evaluate_board_activation(decision=fresh_decision, item_label=name)
                board_scope_rl = fresh_decision.require_board_read_scope()
                dispatch_ctx['board_scope'] = board_scope_rl
                # R13-N1 / R5 / C3: For authorized web board GETs (_defer_h2) on a freshly verified LIVE link,
                # schedule C3 unlink retirement / program_ever backfill right after project(SH) releases (while
                # interface_lock(SH) stays held). Non-readers never reach here (H11).
                if (_defer_h2 and fresh_link_state_rl == 'linked' and fresh_ref_cnt_rl == 1
                        and ev_rl.corrupt_reason is None
                        and (area_store_rl.exists() or prog_snap_rl is not None)):
                    _need_retire_rl = isinstance(area_snap_rl, dict) and isinstance(area_snap_rl.get('unlinked'), dict)
                    _need_pe_rl = (area_snap_rl is None) or (isinstance(area_snap_rl, dict) and area_snap_rl.get('program_ever') is not True)
                    if _need_retire_rl or _need_pe_rl:
                        dispatch_ctx['_pending_live_link_markers'] = (_need_retire_rl, _need_pe_rl, fresh_prog_id_rl)
            return None

        def work_effect(reconcile_only=False, return_raw=False):
            import contextlib as _cl_we
            import http_authority as _ha_we
            with _cl_we.ExitStack() as _we_stack:
                if (is_work_board or is_review_write) and dispatch_ctx is not None:
                    # For non-guarded_write work board and SSH/host active-candidate review writes,
                    # acquire authority SH lock inside project lock (strict total order: interface -> project -> authority).
                    # Web review writes already hold authority_config.lock EX via guarded_write(require_authority_lock=True).
                    need_sh_auth = (
                        (is_work_board and (pre_active_cand or authority_config is not None))
                        or (is_review_write and authority_config is None and pre_active_cand)
                    )
                    if need_sh_auth:
                        _st_p, _lk_p = _resolve_ssh_authority_lock_and_store(root, authority_config)
                        # C02 / F1 / :2972: ALWAYS take authority SH lock when lock path is resolved,
                        # even before http-state.json exists (fencing first publication too!).
                        if _lk_p is not None:
                            _we_stack.enter_context(_ha_we.file_lock(_lk_p, shared=True))
                    denied_rl = _refresh_dispatch_decision_under_lock()
                    if denied_rl is not None:
                        return denied_rl
                read_context = {}
                if action in ('work', 'wait', 'waiting') and args[:1] != ['summary']:
                    read_context['comment_authority'] = comment_contact_authority(root,path,operators,authority_config,
                                                                                  state=authority_state)
                    store = authority_config.store if authority_config is not None else (root / 'http-state.json')
                    try:
                        import http_authority
                        # kittrial-5bb.592: a document the caller already parsed (the direct read's) is the read's state
                        # and is not read again; every other read takes the current state from the store.
                        read_context['authority_state'] = authority_state if authority_state is not None else http_authority.read_state(store)
                    except (OSError, ValueError, http_authority.AuthorityDenied):
                        read_context['authority_state'] = None
                    read_context['attention_service'] = authority_config is not None and (
                        require_authority or (action == 'work' and '--wake-candidates' in args))
                    if action == 'work' and read_context['attention_service'] and 'attention_now' in request:
                        from lane_state import due_moment
                        read_context['attention_now'] = due_moment(request['attention_now'], 'attention_now')
                if action == 'review':
                    read_context['comment_authority'] = comment_contact_authority(root,path,operators,authority_config)
                if action=='review' and authority_config is not None:
                    try:
                        import http_authority
                        import review_standards
                        st=(dispatch_ctx.get('authority_state')
                            if (isinstance(dispatch_ctx, dict) and dispatch_ctx.get('authority_state') is not None)
                            else http_authority.read_state(authority_config.store))
                        _,active_person,same_party_pair=review_standards._build_state_person_helpers(st,name)
                        auth_desc=request.get('authority') if isinstance(request.get('authority'),dict) else {}
                        uid=auth_desc.get('user_id') if isinstance(auth_desc.get('user_id'),str) else None
                        read_context['standards_context']={
                            'actor_user_id':uid,
                            'actor_owner_person':uid,
                            'actor_via':auth_desc.get('via','web'),
                            'active_person_checker':active_person,
                            'same_party_pair':same_party_pair,
                            'same_party_with_actor':lambda cand:(same_party_pair(actor,cand) or (bool(uid) and same_party_pair(uid,cand))),
                        }
                    except Exception:
                        pass
                if git_obs is not None:
                    read_context['git_observation']=git_obs
                if dispatch_ctx is not None:
                    read_context['dispatch_context']=dispatch_ctx
                if reconcile_only:
                    read_context['reconcile_only']=True
                result=work_execute(path,actor,action,args,request.get('attachments',{}),runner,
                                    operators=operators,
                                    verifiers=configured_verifiers(root),
                                    review_writes=review_writes,
                                    provenance_writes=provenance_writes,
                                    independent_approval=rules['independent_approval'],
                                    coordinator_writes=rules['coordinator_writes'],
                                    owners=owners,
                                    verified_web_authority=verified_web_authority(request,authority_config,CAP_APPROVE,name),
                                    lanes_scope=lanes_scope,
                                    identity_names=assignee_display_names(root,path,authority_config,state=authority_state),
                                    # Only the direct read passes rows: every other read's call is as it was.
                                    **({'rows':rows} if rows is not None else {}),
                                    **read_context)
                if reconcile_only and result is None:
                    return None
                # A handoff request and a decline are recorded in the kit's handoff journal and move
                # nothing in bd, so the runner saw no write; they are writes all the same (review
                # of kittrial-5bb.97). One that was already recorded (`reconciled`) wrote nothing.
                if action=='handoff' and len(args)==2 and isinstance(result,dict) and result.get('reconciled') is False:runner.wrote=True
                # The direct read's caller parses the answer at once: compact (the C encoder), not indented (0.3 s a page).
                if return_raw:
                    return {'returncode': 0, 'result': result, 'stderr': warning_text(run_warnings)}
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False,indent=None if rows is not None else 2)+'\n',
                        'stderr':warning_text(run_warnings)}
        import contextlib as _cl_wl
        import interface_lock as _il_wl
        _use_outer_if_wl = bool((is_work_board or is_review_write) and pre_active_cand)
        _outer_if_wl = (_il_wl.held(root, shared=True) if _use_outer_if_wl else _cl_wl.nullcontext())
        _is_review_contribute = False
        if is_review_write and len(args) == 2 and isinstance(args[1], str) and args[1].startswith('@attachment:'):
            _att_i = (request.get('attachments') or {}).get(args[1].partition(':')[2])
            if isinstance(_att_i, dict) and isinstance(_att_i.get('text'), str):
                try:
                    import export_requirements as _er_rev
                    _att_obj = _er_rev.parse_json(_att_i['text'])
                    _is_review_contribute = isinstance(_att_obj, dict) and _att_obj.get('operation') == 'contribute'
                except Exception:
                    _is_review_contribute = False
        def _check_work_board_standing_on_h2_lock_fault():
            """C13-M1a(3): When Hold #2 cannot open or acquire the project lock on web GET /board,
            re-verify fresh standing under authority SH lock BEFORE disclosing Busy or an OS lock fault."""
            import dispatch_authority as _da_lf
            import dispatch_pairing as _dp_lf
            import http_authority as _ha_lf
            store_lf, lock_lf = _resolve_ssh_authority_lock_and_store(root, authority_config)
            st_lf = dispatch_ctx.get('authority_state') if isinstance(dispatch_ctx, dict) else None
            if store_lf is not None:
                _lf_kw = {'shared': True}
                if _use_outer_if_wl:
                    _lf_kw['timeout'] = _il_wl.TIMEOUT
                _lf_cm = _ha_lf.file_lock(lock_lf, **_lf_kw) if lock_lf is not None else _cl_wl.nullcontext()
                try:
                    with _lf_cm:
                        st_lf = _ha_lf.read_state(store_lf)
                except TimeoutError:
                    raise _il_wl.Busy('Authority state lock is busy; retry the identical operation later.') from None
                except Exception as err:
                    raise _dp_lf.PairingRefusal(
                        'Pairing refused: authority state for %s cannot be verified (%s)' % (name, err),
                        status=503, code='authority_unreadable',
                    ) from None
            ev_lf = _da_lf.LinkEvidence(
                discovery='active_candidate' if pre_active_cand else 'proven_unpaired',
                area_board=None, program_board=None, unlink_program_board=None,
                linked_program=None, link_state=None, link_accepted_at=None,
                program_ref_count=0, program_ever_history=False,
            )
            uid_lf = (dispatch_ctx['principal'].user_id
                      if (isinstance(dispatch_ctx, dict) and dispatch_ctx.get('principal') is not None
                          and dispatch_ctx['principal'].verified) else None)
            dec_lf = _da_lf.decide_authority(
                backend='canonical',
                principal_evidence={
                    'actor': actor, 'authority_config': authority_config, 'request': request,
                    'via_ssh': None, 'key_projects': key_projects, 'key_principal': key_principal,
                    'fallback_uid': uid_lf, 'verify_project_capability': False,
                },
                area_project=name, target_project=name, target_scope='area',
                evidence=ev_lf, authority_state=st_lf,
                operators=configured_operators(root),
                web_operators=_da_lf.configured_web_operators(root, strict=False),
                owners=None,
                requested_scope=(request.get('lanes_scope') if isinstance(request, dict) else None),
            )
            if dec_lf.principal is None or not dec_lf.principal.verified:
                return {'returncode': 126, 'stdout': '', 'stderr': 'Authentication is no longer valid\n', 'authority_status': 401}
            if not (dec_lf.is_operator or dec_lf.is_pm or dec_lf.is_area_coord):
                auth_lf = request.get('authority') if isinstance(request.get('authority'), dict) else None
                if auth_lf is None:
                    return {'returncode': 126, 'stdout': '', 'stderr': 'Live authority descriptor required\n', 'authority_status': 401}
                desc_lf = {k: v for k, v in auth_lf.items() if k not in ('store', 'lock')}
                try:
                    _ha_lf.decide(st_lf, desc_lf)
                except _ha_lf.AuthorityDenied as _den_lf:
                    return {'returncode': 126, 'stdout': '', 'stderr': '%s\n' % _den_lf.message, 'authority_status': _den_lf.status}
            return None

        with _cl_wl.ExitStack() as _wl_stack:
            _proj_stack = _cl_wl.ExitStack()
            try:
                _wl_stack.enter_context(_outer_if_wl)
                # F11: Bound project-lock wait under interface_lock(SH) to TIMEOUT (503 Busy) instead of unbounded block!
                _proj_stack.enter_context(
                    _call_held_coordination_lock(path, shared=coordination_lock_shared(request, action, args),
                                                 timeout=(_il_wl.TIMEOUT if _use_outer_if_wl else None))
                )
            except (_il_wl.Busy, OSError):
                _proj_stack.close()
                if not (is_work_board and authority_config is not None):
                    raise
                _denied_lk = _check_work_board_standing_on_h2_lock_fault()
                if _denied_lk is not None:
                    return _denied_lk
                raise
            if is_work_board:
                with _proj_stack:
                    _wb_res = work_effect(return_raw=True)
                _mk_pending = dispatch_ctx.pop('_pending_live_link_markers', None) if isinstance(dispatch_ctx, dict) else None
                if _mk_pending and isinstance(_wb_res, dict) and _wb_res.get('returncode') == 0:
                    _need_retire_mk, _need_pe_mk, _mk_prog_id = _mk_pending
                    with _call_held_coordination_lock(path, shared=False, timeout=(_il_wl.TIMEOUT if _use_outer_if_wl else None)):
                        if _need_retire_mk:
                            _retired_now = _db_wb.retire_unlink_if_linked(
                                dispatch_ctx['area_store'],
                                link_state='linked',
                                linked_program=_mk_prog_id,
                            )
                            if _retired_now and isinstance(_wb_res.get('result'), dict) and _wb_res['result'].get('unlinked') is not None:
                                _wb_res = dict(_wb_res, result=dict(_wb_res['result'], unlinked=None))
                        elif _need_pe_mk:
                            _db_wb.mark_program_ever(
                                dispatch_ctx['area_store'],
                                program=_mk_prog_id,
                            )
                if isinstance(_wb_res, dict) and 'result' in _wb_res:
                    return {
                        'returncode': _wb_res['returncode'],
                        'stdout': json.dumps(_wb_res['result'], ensure_ascii=False, indent=None if rows is not None else 2) + '\n',
                        'stderr': _wb_res['stderr'],
                    }
                return _wb_res
            with _proj_stack:
                # C03: Restrict reconcile_unknown callback strictly to contribute review writes!
                _reconcile_cb = ((lambda _entry: work_effect(reconcile_only=True)) if _is_review_contribute else None)
                return guarded_write(root,request,journal_path(path),work_effect,
                                   authority_config=authority_config,
                                   require_authority=require_authority,
                                   require_authority_lock=bool(authority_config is not None and is_review_write),
                                   reconcile_unknown=_reconcile_cb,
                                   runner=runner)
    if action=='requirements':
        from requirement_http import read as read_requirements
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        with held_coordination_lock(path,shared=coordination_lock_shared(request,'requirements',request.get('args',[]))):
            result=read_requirements(path,name,request.get('args',[]),run,configured_operators(root))
        return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
    if action=='web-switches':
        # kittrial-5bb.434: the installation switches that refuse a web write, for a coordinator on the web:
        # each name, its state as its own writers read it, what it unlocks and the operator command. A read
        # of the host's own settings; it takes no lock and writes nothing, and it returns no path or actor.
        from admin import installation_switches
        if request.get('args',[]) not in ([],['--json']):raise ValueError('web-switches takes no arguments')
        return {'returncode':0,'stdout':json.dumps({'schema_version':1,'items':installation_switches(root)},
                                                   ensure_ascii=False)+'\n','stderr':''}
    if action=='trace':
        # kittrial-5bb.425: the trace read (TRACEABILITY_DESIGN §5.2-§5.4), answered from records alone.
        # Read-only: a shared lock and no guarded write. One export from the read cache; the generation it
        # was read at goes back with the answer, and a page asked for at another generation is refused.
        # kittrial-5bb.449: the web service is the launch with --authority-store, which only the service passes
        # (an SSH key line cannot: see main()); its reads go without --require-authority, as the reference read's
        # web_service does below. Only that launch's --readable is honoured. Another project's path is resolved
        # here, in execute after the gate, as every project path is; trace_answer reads only the projects its caller
        # may read.
        result=trace_answer(root,path,name,request.get('args',[]),actor,authority_config,key_projects=key_projects,
                            by_service=authority_config is not None,project_path=lambda other:project_dir(root,other))
        return {'returncode':0,'stdout':json.dumps(result[0],ensure_ascii=False)+'\n','stderr':result[1]}
    if action=='program':
        # kittrial-5bb.453: the program view. The same readable-set rule and the same resolver as the trace above;
        # the program's path is this request's, already through the gate.
        result=program_answer(root,path,name,request.get('args',[]),actor,authority_config,key_projects=key_projects,
                              by_service=authority_config is not None,project_path=lambda other:project_dir(root,other))
        return {'returncode':0,'stdout':json.dumps(result[0],ensure_ascii=False)+'\n','stderr':result[1]}
    if action=='owner-requirements':
        from requirement_http import web_action
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(run, project=path)
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            answer=web_action(root,path,name,request,authority_config,runner,guarded_write)
        answer['stderr']=answer.get('stderr','')+''.join(run_warnings)
        return answer
    if action=='room-decision':
        # One native decision issue from an accepted room decision item (kittrial-5bb.388).
        # Service-only; requirement_http.room_decision re-checks the signed-in account's
        # owner/coordinator membership LIVE under the authority lock and binds the item's
        # stored title/text/evidence before the guarded write.
        from requirement_http import room_decision
        run_warnings=[]
        def decision_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(decision_run, project=path)
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            answer=room_decision(root,path,name,request,authority_config,runner,guarded_write)
        answer['stderr']=answer.get('stderr','')+''.join(run_warnings)
        return answer
    if action=='set-onboarding':
        # An owner sets the project's onboarding text from the web interface
        # (kittrial-5bb.118 part 2). Service-only; see onboarding.web_action.
        from onboarding import web_action
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            return web_action(path,name,request,authority_config)
    if action in ('onboard','docs'):
        from onboarding import execute as onboard
        return {'returncode':0,'stdout':onboard(Path(__file__).resolve().parent,path,name,actor,action,request.get('args',[]),endpoint=Path(__file__).resolve()),'stderr':''}
    if action=='actor-standing':
        # Read-only (kittrial-5bb.184): for each name asked about, why a worker credential may
        # not write under it, or null. The web service asks before it issues one and when it
        # lists them. The answer says which rule, never the host's names. No lock, no write.
        # With ``tracker`` set it also reads the project's rows, which is one bd export: the
        # service asks for that only at issue (kittrial-5bb.188 item 1), and only the service
        # may ask (item 6): the flag is a launch-argument service, so a caller over SSH (no
        # authority store) cannot make the endpoint read a tracker by sending it.
        import actor_names
        names=request.get('args',[])
        if not isinstance(names,list) or not 1<=len(names)<=200 or any(not isinstance(n,str) or not 0<len(n)<=96 or '\0' in n for n in names):
            raise ValueError('Use actor-standing with 1 to 200 names')
        tracker=request.get('tracker')
        if tracker and authority_config is None:
            raise ValueError('actor-standing with rows is for the web service only; nothing was changed')
        own=request.get('own') if tracker else None
        own=own if isinstance(own,list) else ()
        rows=tracker if isinstance(tracker,str) else bool(tracker)
        reserved=reserved_actors(root,path,rows,own)
        return {'returncode':0,'stdout':json.dumps({'schema_version':1,'names':{n:actor_names.collision(n,**reserved) for n in names}})+'\n','stderr':''}
    if action=='host-coordination':
        # Read-only (kittrial-5bb.198): the operator list and the project's sessions with their
        # names and principals, for the web interface. No lock, no write; a web-service-only action.
        import host_reads
        return host_reads.coordination(request,path,configured_operators(root))
    if action=='setup-status':
        # Read-only (kittrial-5bb.118): what the host knows about this project's setup,
        # for the web setup page. States, versions and times only; never guidance or
        # onboarding text. It takes no lock and writes nothing.
        if request.get('args',[]) not in ([],None):raise ValueError('Use setup-status without arguments')
        from admin import project_setup_status
        return {'returncode':0,'stdout':json.dumps(project_setup_status(root,name))+'\n','stderr':''}
    if action=='web-guidance':
        from web_guidance import request_operation, web_action
        args=request.get('args',[])
        operation=request_operation(request)
        with held_coordination_lock(path,shared=coordination_lock_shared(request,action,args,operation)):
            return web_action(path,name,request,authority_config,configured_operators(root))
    if action=='web-standards':
        from review_standards import web_standards_action, web_standards_request_operation
        args=request.get('args',[])
        operation=web_standards_request_operation(request)
        run_warnings=[]
        def run_std_web(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        with held_coordination_lock(path,shared=coordination_lock_shared(request,action,args,operation)):
            return web_standards_action(root,path,name,request,authority_config,configured_operators(root),run_std_web)
    if action=='standards':
        import review_standards
        args=request.get('args',[])
        run_warnings=[]
        def run_std(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        if review_standards.endpoint_standards_read_only(args):
            with held_coordination_lock(path,shared=True):
                result,_=review_standards.endpoint_standards_action(
                    root,path,name,actor,args,request.get('attachments',{}),run_std,configured_operators(root))
            rendered = result if isinstance(result, str) else json.dumps(result,ensure_ascii=False,indent=2)+'\n'
            if not rendered.endswith('\n'):rendered += '\n'
            return {'returncode':0,'stdout':rendered,'stderr':warning_text(run_warnings)}
        tracker=review_standards._StandardsFileEffect()
        def std_effect():
            result,wrote=review_standards.endpoint_standards_action(
                root,path,name,actor,args,request.get('attachments',{}),run_std,configured_operators(root))
            if wrote:tracker.mark_write()
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False,indent=2)+'\n','stderr':warning_text(run_warnings)}
        with held_coordination_lock(path,shared=False):
            return guarded_write(root,request,journal_path(path),std_effect,
                                 authority_config=authority_config,
                                 require_authority=require_authority,runner=tracker)
    if action=='guidance':
        # The standing guidance channel (kittrial-5bb.99 slice 1, revised). The
        # host/SSH guidance action is read-only except for the caller's acknowledgement.
        # Authenticated web writes use the distinct service-only action above, and
        # this allowlist refuses every other subcommand, so adding a write route here
        # cannot pass unnoticed (review `tests`: the test enumerates the accepted
        # subcommands and fails on any not in the read+ack set). `ack` names the
        # version the caller read with the explicit --version flag; it is
        # unauthenticated, so any actor the endpoint accepts may ack for itself
        # (review `registration-gate-locks-out-unregistered-lanes`).
        import guidance
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(a,str) or '\0' in a for a in args):
            raise ValueError('Expected argument list')
        subcommand=args[0] if args else 'get'
        if subcommand not in ('get','version','ack','status'):
            raise ValueError('Unknown guidance action %r: the endpoint can only read guidance (get, version), '
                             'acknowledge the version the caller read (ack), or, for an operator, read status. '
                             'Host writes use admin.py set-guidance; authenticated web writes use the separate web service action.'%subcommand)
        if subcommand=='ack':
            version=_guidance_ack_version(args[1:])
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                result=guidance.acknowledge(path,actor,version)
        elif subcommand=='status':
            if len(args)!=1:raise ValueError('Use guidance status without arguments')
            # Endpoint status shows versions and actor names, never guidance text
            # (review `small` 1); the host guidance-status read adds the text.
            result=guidance.status(path,actor,configured_operators(root))
        elif subcommand=='version':
            if len(args)!=1:raise ValueError('Use guidance version without arguments')
            result=guidance.state(path,actor)
        else:
            result=guidance.read(path,args,actor)
        answer={'returncode':0,'stdout':json.dumps(result,ensure_ascii=False,indent=2)+'\n','stderr':''}
        return stamp_write(answer) if subcommand=='ack' and result.get('reconciled') is not True else answer
    if action=='anchors':
        # Read-only (kittrial-5bb.71): which rows are record anchors, by the predicate
        # every surface uses (reserved_comments.is_record_anchor), in ONE native read:
        # with task ids (at most ANCHOR_READ_IDS_MAX) only those rows, labels and
        # comments, through `bd show --include-comments`; with none, the whole
        # snapshot through `bd export --all`. Like refresh's export it takes no
        # coordination lock and writes no operation-journal row (it is not
        # run_guarded), so it never waits on a writer or makes one wait. One bd
        # command is one read; a row a concurrent writer has labelled but not yet
        # recorded reads as an ordinary row, exactly like one whose writer crashed.
        from reserved_comments import ANCHOR_READ_IDS_MAX, record_anchor_ids
        ids=request.get('args') or []
        raw_rows=[]
        if (not isinstance(ids,list) or len(ids)>ANCHOR_READ_IDS_MAX or len(set(ids))!=len(ids)
                or any(not isinstance(x,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}',x) for x in ids)):
            raise ValueError('anchors takes no arguments, or at most %d distinct task ids'%ANCHOR_READ_IDS_MAX)
        if ids:
            completed=native.run(native.argv(root,path,actor,['show',*ids,'--json','--include-comments']),environment(root))
            try:missing=completed.returncode==1 and json.loads(completed.stdout).get('error')=='no issues found matching the provided IDs'
            except (ValueError,AttributeError):missing=False
            if missing:
                # Every listed row was deleted after the list: none is an anchor.
                warnings=completed.stderr or ''
            else:
                stdout,warnings=native.split(completed)
                raw_rows=record_json.loads_array_rows(stdout or '[]')
                unreadable=[r for r in raw_rows if isinstance(r,dict) and r.get('malformed')]
                if unreadable:
                    unreadable_report='Unreadable issue row(s): %s' % ', '.join(
                        '%s (%s)' % (r.get('id') or 'unknown', r.get('error') or 'malformed') for r in unreadable)
                    warnings=(warnings + '\n' + unreadable_report).strip() if warnings else unreadable_report
        else:
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,['export','--all']),environment(root)))
            raw_rows=record_json.loads_rows(stdout)
            unreadable=[r for r in raw_rows if isinstance(r,dict) and r.get('malformed')]
            if unreadable:
                unreadable_report='Unreadable issue row(s): %s' % ', '.join(
                    '%s (%s)' % (r.get('id') or 'unknown', r.get('error') or 'malformed') for r in unreadable)
                warnings=(warnings + '\n' + unreadable_report).strip() if warnings else unreadable_report
        from reserved_comments import RECORD_ANCHOR_LABELS
        def anchor_run(argv):
            result,warning=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warning:anchor_warnings.append(warning)
            return result
        anchor_warnings=[]
        classified=record_json.classify(raw_rows,anchor_run,sorted(RECORD_ANCHOR_LABELS)) if raw_rows else []
        if anchor_warnings:warnings=(warnings+'\n'+'\n'.join(anchor_warnings)).strip()
        return {'returncode':0,'stdout':json.dumps({'schema_version':1,'anchors':record_anchor_ids(classified)})+'\n','stderr':warnings}
    if action=='delivery-record':
        # Read-only (docs/design/DELIVERY_CODE_OVER_HTTP.md, kittrial-5bb.373): the recorded
        # contribution delivery blocks of one task for the HTTP delivery routes. Like
        # `anchors`, it runs one `bd show --json --include-comments` without taking
        # `.coordination.lock` or `authority_config.lock` and writes no state.
        if authority_config is None:
            raise ValueError('delivery-record is available only to the web service')
        ids=request.get('args') or []
        if (not isinstance(ids,list) or len(ids)!=1 or not isinstance(ids[0],str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}',ids[0])):
            raise ValueError('delivery-record takes exactly one task id')
        task_id=ids[0]
        completed=native.run(native.argv(root,path,actor,['show',task_id,'--json','--include-comments']),environment(root))
        missing=completed.returncode==1 and 'no issues found matching the provided IDs' in (completed.stdout or '')
        if missing or (completed.returncode and 'no issue found' in (completed.stderr or '')):
            return {'returncode':0,'stdout':json.dumps({'schema_version':1,'found':False})+'\n','stderr':completed.stderr or ''}
        stdout,warnings=native.split(completed)
        raw_rows=record_json.loads_array_rows(stdout or '[]')
        matched=[r for r in raw_rows if isinstance(r,dict) and str(r.get('id') or '')==task_id]
        if not matched:
            return {'returncode':0,'stdout':json.dumps({'schema_version':1,'found':False})+'\n','stderr':warnings}
        row=matched[0]
        if row.get('malformed'):
            return {'returncode':0,'stdout':json.dumps({'schema_version':1,'found':True,'malformed':True,'id':row.get('id') or task_id})+'\n','stderr':warnings}
        from reserved_comments import RECORD_ANCHOR_LABELS
        anchor_warnings=[]
        def delivery_anchor_run(argv):
            result,warning=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warning:anchor_warnings.append(warning)
            return result
        classified=record_json.classify([row],delivery_anchor_run,sorted(RECORD_ANCHOR_LABELS))
        if anchor_warnings:warnings=(warnings+'\n'+'\n'.join(anchor_warnings)).strip()
        row=classified[0] if classified else row
        if is_record_anchor(row) or is_merge_slot(row) or row.get('issue_type')=='event':
            return {'returncode':0,'stdout':json.dumps({'schema_version':1,'found':False})+'\n','stderr':warnings}
        from review_workflow import contribution_delivery_records
        contributions=[dict(item,project=str(name)) for item in contribution_delivery_records(row,configured_operators(root))]
        return {'returncode':0,'stdout':json.dumps({'schema_version':1,'found':True,'project':str(name),'task':str(row['id']),'contributions':contributions})+'\n','stderr':warnings}
    if action in ('ref','capability','interface'):
        class RecordsRefusal(ValueError):
            def __init__(self,status,message):
                super().__init__(message)
                self.status=status
        def _records_http_context(coordinator,warnings,run=None,kind=None):
            if not (authority_config is not None and require_authority):
                return None,None,None
            from http_authority import actor_parties,CAP_COORDINATE,CAP_RECORDS,read_state
            from review_workflow import approval_owners,CoordinatorRuleRefusal,same_party
            needed=CAP_COORDINATE if coordinator else CAP_RECORDS
            authority=request.get('authority') if isinstance(request.get('authority'),dict) else {}
            user_id=authority.get('user_id') if isinstance(authority.get('user_id'),str) else None
            rules=configured_coordinator_rules(root,warnings=warnings)
            def identity_check():
                if not verified_web_authority(request,authority_config,needed,name):
                    raise RecordsRefusal(403,'Verified web authority required in this project')
                state=read_state(authority_config.store)
                role=((state.get('memberships') or {}).get(name) or {}).get(user_id) if user_id else None
                if coordinator:
                    if role not in ('owner','coordinator'):
                        raise RecordsRefusal(403,'Record coordination requires project membership as an owner or coordinator; '
                                                 'a superuser without project membership must add themselves to the project first.')
                elif role not in ('contributor','coordinator','owner'):
                    raise RecordsRefusal(403,'Record mutations require project membership; '
                                             'a superuser without project membership must add themselves to the project first.')
            checked={}
            def delegation_check(state,decision_id):
                # kittrial-5bb.407: every acceptance or verification by an AGENT needs a live,
                # person-rooted delegation of record acceptance (delegations.check_acceptance);
                # that same delegation is what lifts the own-party refusal below. It is read
                # under this write's lock and never cached beyond this one request.
                if decision_id in checked:
                    return
                if not isinstance(decision_id,str) or not decision_id or run is None or kind is None:
                    raise RecordsRefusal(403,'An agent accepts or verifies a record only within a delegation: name the '
                                             'delegation decision as decision_id. Nothing was written.')
                import delegations
                from sessions import owners as session_owners
                try:owned=session_owners(path)
                except (OSError,ValueError):owned=None
                agent=actor.split('/',1)[0] if isinstance(actor,str) else actor
                try:
                    delegations.check_acceptance(delegations.read_issue(run,decision_id),project=name,state=state,
                                                 journal=path,agent=agent,kind=kind,
                                                 operators=configured_operators(root),owners=owned)
                except delegations.DelegationRefusal as error:
                    raise RecordsRefusal(error.status,'%s. Nothing was written.'%error) from None
                checked[decision_id]=True
            def party_check(proposer,decision_id=None):
                state=read_state(authority_config.store)
                by_agent=authority.get('via')=='credential'
                settings_seen=state.get('settings_seen') if isinstance(state.get('settings_seen'),dict) else {}
                approval_by_another=bool(settings_seen.get('approval_by_another_party')
                                         or authority.get('approval_by_another_party')
                                         or rules.get('independent_approval'))
                if by_agent:
                    # kittrial-5bb.407 (review r1, item b1): a delegation lifts ONLY the agent-only
                    # own-party refusal - an agent accepting a draft its owner or a sibling agent
                    # proposed. It never lets an agent accept a draft it wrote itself, and where
                    # the project requires approval by another party (approval_by_another_party or
                    # independent_approval) the agent faces exactly the rule a person faces below.
                    delegation_check(state,decision_id)
                    import record_acceptance as shared_acceptance
                    head=(actor.split('/',1)[0] if isinstance(actor,str) else None)
                    caller_parties=set(actor_parties(state,actor,name))
                    if user_id:caller_parties.add(user_id)
                    proposer_parties=(set(actor_parties(state,proposer,name))
                                      if isinstance(proposer,str) and proposer else set())
                    if isinstance(proposer,str) and proposer:
                        if proposer.split('/',1)[0]==head:
                            raise RecordsRefusal(403,'An agent never accepts or verifies a draft it wrote itself, '
                                                     'whatever its delegation says.')
                    else:
                        raise RecordsRefusal(403,'This draft has no recorded proposer, so no delegation can admit it.')
                    same_session_owner=False
                    if rules.get('independent_approval') and isinstance(proposer,str) and proposer:
                        try:
                            owners=approval_owners(owner_loader(path,'independent_approval'))
                        except CoordinatorRuleRefusal as error:
                            raise RecordsRefusal(409,str(error)) from None
                        same_session_owner=same_party(actor,proposer,owners)
                    if not approval_by_another:
                        return
                    # proposer_known/own_draft are refused above, so decide's
                    # defaults (True/False) carry the same values (notes tidy-up).
                    may,reason=shared_acceptance.decide(
                        can_coordinate=True,approval_by_another_party=approval_by_another,
                        waiting=True,by_agent=True,agent_head=head,
                        delegation_covers_kind=True,delegation_missing=False,
                        caller_parties=caller_parties,draft_parties=proposer_parties,
                        own_party=bool(caller_parties & proposer_parties),
                        independent_hold=bool(same_session_owner))
                    if not may:
                        raise RecordsRefusal(403,reason)
                    return
                elif not approval_by_another:
                    return
                caller_parties=set(actor_parties(state,actor,name))
                if user_id:caller_parties.add(user_id)
                proposer_parties=set(actor_parties(state,proposer,name)) if isinstance(proposer,str) and proposer else set()
                same_session_owner=False
                if rules.get('independent_approval') and isinstance(proposer,str) and proposer:
                    try:
                        owners=approval_owners(owner_loader(path,'independent_approval'))
                    except CoordinatorRuleRefusal as error:
                        raise RecordsRefusal(409,str(error)) from None
                    same_session_owner=same_party(actor,proposer,owners)
                if (not isinstance(proposer,str) or not proposer or actor==proposer
                        or bool(caller_parties & proposer_parties) or same_session_owner):
                    if by_agent:
                        raise RecordsRefusal(403,'An agent holding a coordinator grant may not accept or verify a record '
                                                 'whose draft was proposed by its own party while this project requires '
                                                 'approval by another party; a delegation does not lift that.')
                    raise RecordsRefusal(403,'A coordinator may not accept or verify a record whose draft was proposed '
                                             'by the same party while approval_by_another_party is enabled.')
            return identity_check,(party_check if coordinator else None),user_id
    if action=='ref':
        # The reference catalog (.41 slice 1, kittrial-5bb.66). Reads (get, list, find, help)
        # read their own key, or the catalog in two native reads (reference_records), take no
        # coordination lock and are not run_guarded (like the anchors read); propose
        # and revise are writes, under the lock and the operation journal. misses is a read
        # of the reference lookup-miss log, which find and get feed (kittrial-5bb.98).
        import reference_records
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) or '\0' in x for x in args):raise ValueError('Expected argument list')
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        by_service=authority_config is not None and require_authority
        if args[:1]==['design']:
            # kittrial-5bb.418: the design page read (the stored document as text, its index and state).
            # Read-only, no lock; it reads one key's rows and that revision's stored bytes.
            rest=[token for token in args[1:] if token!='--json']
            revision=None
            if len(rest)==3 and rest[1]=='--revision' and re.fullmatch(r'[1-9][0-9]{0,8}',rest[2]):
                revision=int(rest[2]);rest=rest[:1]
            if len(rest)!=1 or not isinstance(rest[0],str):raise ValueError('ref design takes SCOPE [--revision N]')
            key='design.'+rest[0]
            try:reference_records.valid_key(key)
            except ValueError:raise ValueError('Design not found') from None
            result=reference_records.design_page(reference_records.read_key_rows(run,key),rest[0],path,
                                                 configured_operators(root),configured_verifiers(root),revision)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        writes=reference_records.CONTRIBUTOR_OPERATIONS+('verify',)+(reference_records.HTTP_WRITE_COMMANDS if by_service else ())
        if not args or args[0] not in writes:
            import capability_misses
            log=capability_misses.REFERENCE
            def counted(phrase,found):
                # Telemetry, exactly as for capability find: its own non-blocking lock file,
                # never .coordination.lock; no bd call; it cannot fail or delay the read.
                try:capability_misses.record_find(path,phrase,found,which=log)
                except Exception:pass
            if args[:1]==['misses'] and not any(token in ('--help','-h') for token in args):
                # Read-only, no lock, not run_guarded. It reads the telemetry file, and the
                # catalog once (only when the log holds a phrase) to mark the misses an entry
                # would now answer. ASCII-escaped: the phrases are untrusted text.
                limit=capability_misses.options(args[1:],log)['limit']
                result=capability_misses.report(path,lambda:reference_records.NowAnswered(reference_records.read_rows(run),configured_operators(root)),limit,log)
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=True)+'\n','stderr':''.join(run_warnings)}
            looked_up=reference_records.miss_phrase(args)
            try:result=reference_records.read(args,run,configured_operators(root),web_service=authority_config is not None,
                                              verifiers=configured_verifiers(root))
            except ValueError as error:
                # `ref get` of a key nobody has recorded is a lookup that missed.
                if looked_up is not None and str(error).startswith('Unknown reference key'):counted(looked_up,False)
                raise
            if args[:1]==['find'] and isinstance(result,dict) and isinstance(result.get('found'),bool):
                counted(result.get('normalized'),result['found'])
            elif looked_up is not None:counted(looked_up,True)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        coordinator=args[0] in reference_records.HTTP_WRITE_COMMANDS
        identity_check,party_check,_=_records_http_context(coordinator,run_warnings,run,'references')
        # kittrial-5bb.418: a design.<scope> propose or revise carries its document as a second
        # attachment (flag --document), checked, stored and indexed by reference_records.
        if args[0]=='verify':
            # kittrial-5bb.418 (Q4): a `trace --verify` report through the endpoint is written unverified;
            # only admin.py design-verify on the host writes a trusted one. Contributor-level, like propose.
            payload=reference_records.verification_payload(args,request.get('attachments',{}))
            runner=NativeRunner(run, project=path)
            def verify_effect():
                result=reference_records.write_verification(payload,actor,runner,operators=configured_operators(root),
                                                            verifiers=configured_verifiers(root),
                                                            route='web' if by_service else 'endpoint')
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                return guarded_write(root,request,journal_path(path),verify_effect,
                                     authority_config=authority_config,
                                     require_authority=require_authority,runner=runner,
                                     identity_check=identity_check)
        payload,document=reference_records.write_payload_and_document(args,request.get('attachments',{}),commands=writes)
        runner=NativeRunner(run, project=path)
        def ref_effect():
            import task_files
            try:
                result=reference_records.apply_native(payload,actor,runner,path,operator=coordinator,
                                                      operators=configured_operators(root),
                                                      web_coordinator=coordinator,party_check=party_check,
                                                      web_service=by_service,document=document,
                                                      document_limits=task_files.limits(root,run_warnings))
            except RecordsRefusal as error:
                return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':error.status}
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        import interface_lock
        import contextlib
        with interface_lock.held(root) if reference_records.touches_program_links(payload) else contextlib.nullcontext():
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                return guarded_write(root,request,journal_path(path),ref_effect,
                                     authority_config=authority_config,
                                     require_authority=require_authority,runner=runner,
                                     identity_check=identity_check)
    if action=='interface':
        from admin import interface_breaking_writes
        import interface_records
        import trace_read
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) for x in args):
            raise ValueError('Expected interface arguments')
        if any(v in ('--help','-h') for v in args):
            return {'returncode':0,'stdout':json.dumps(interface_records.help_payload())+'\n','stderr':''}
        args,given=trace_read.split_readable(args)
        by_service=authority_config is not None and require_authority
        if given is not None and authority_config is None:
            raise ValueError(trace_read.READABLE_REFUSED)
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings: run_warnings.append(warnings)
            return stdout
        writing=args[:1] and args[0] in ('propose','revise','accept','web-verify','report','web-verify-check','report-check')
        if writing and not by_service:
            return {'returncode':2,'stdout':'','stderr':'Interface writes need authenticated web authority or the operator interface-apply command.\n','records_status':403}
        def ctx_for(writing):
            from http_authority import read_state,decide,CAP_READ,CAP_COORDINATE
            state=read_state(authority_config.store) if authority_config is not None else {}
            authority=request.get('authority') or {}
            def allowed(other,cap=CAP_READ):
                if writing:
                    try:
                        decide(state,dict(authority,project=other,capability=cap))
                        if cap==CAP_COORDINATE and authority.get('via')=='session':
                            return ((state.get('memberships') or {}).get(other) or {}).get(authority.get('user_id')) in ('owner','coordinator')
                        return True
                    except Exception: return False
                permitted=given if authority_config is not None else key_projects
                return permitted is None or other in permitted or other==name
            def read_project(other):
                if not allowed(other): return None
                try: other_path=project_dir(root,other)
                except ValueError: return None
                if not (other_path/'.beads/metadata.json').is_file(): return None
                def exported():
                    stdout,warnings=native.split(native.run(native.argv(root,other_path,actor,['export','--all']),environment(root)))
                    if warnings: run_warnings.append(warnings)
                    import record_json
                    return [record_json.loads_row(line) for line in stdout.splitlines() if line.strip()]
                with held_coordination_lock(other_path,shared=True):
                    if writing:
                        from http_authority import file_lock
                        with file_lock(authority_config.lock,shared=True):
                            refresh()
                            if not allowed(other):return None
                            return exported()
                    return exported()
            context=interface_records.ProgramContext(name,read_project,operators=configured_operators(root),
                authority_state=state,memberships=state.get('memberships'),users=state.get('users'),
                may_propose=(lambda area:allowed(area,CAP_COORDINATE)) if writing else None,
                may_read=lambda other:allowed(other),breaking_writes=writing and interface_breaking_writes(root))
            def refresh():
                latest=dict(read_state(authority_config.store)) if authority_config is not None else {}
                state.clear();state.update(latest);context.set_authority(state)
            context.refresh_authority=refresh
            return context
        if not writing:
            context=ctx_for(False)
            configuration=deployment_document(root/'deployment.private.json') if (root/'deployment.private.json').is_file() else {}
            listed=configured_verifiers(root)
            result=interface_records.read(args,run,configured_operators(root),verification=lambda entry:
                context.compatibility(entry,verifiers=listed,config=configuration,journal=path))
            usage,coverage=context.usage()
            result['program_coverage']=coverage
            for item in result.get('items', [result] if 'record' in result else []):
                if item.get('record'):
                    item['flags']=interface_records.flags(item['record'],usage,coverage['complete'],item['compatibility'])
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        if args[0] in ('web-verify','report','web-verify-check','report-check'):
            import interface_verification as checks
            import interface_lock
            from http_authority import read_state
            from admin import deployment_config_lock
            trusted_check=args[0] in ('web-verify','web-verify-check')
            replay_only=args[0].endswith('-check')
            payload=interface_records.KIND.write_payload(args,request.get('attachments',{}),commands=('web-verify','report','web-verify-check','report-check'))
            payload.pop('operation')
            version=payload.pop('schema_version',1)
            if type(version) is not int or version!=1:raise ValueError('Interface check schema_version must be 1')
            claimed=payload.pop('claimed','unknown') if not trusted_check else None
            payload.setdefault('decision_id',None)
            checks.request(payload)
            base_identity,party_check,_=_records_http_context(trusted_check,run_warnings,run,'interfaces')
            runner=NativeRunner(run,project=path)
            def check_options():
                if base_identity is not None:base_identity()
                state=read_state(authority_config.store) if authority_config is not None else {}
                configuration=deployment_document(root/'deployment.private.json')
                authority=configured_operators(root);listed=configured_verifiers(root)
                bindings=checks.configured_bindings(configuration)
                rows=interface_records.KIND.read_key_rows(run,payload['key'])
                interface_records.KIND.require_unique_key(rows,payload['key'])
                entry=interface_records.KIND.find_entry(rows,payload['key'],authority)
                row=next(r for r in rows if r.get('id')==entry['native_id'])
                _,new=checks.pair(row,payload,authority)
                repository=checks.configured_repository(configuration,new['owner_project'])
                independent=bool(configuration.get('independent_approval') or (state.get('settings_seen') or {}).get('approval_by_another_party'))
                if trusted_check:
                    if payload['decision_id']:
                        import delegations
                        decision=delegations.read_issue(run,payload['decision_id'])
                        if decision is not None:rows.append(decision)
                    if not checks.authority(actor,name,authority,listed,state,rows,path,payload['decision_id'],bindings=bindings,http_only=True):
                        raise RecordsRefusal(403,'Current configured interface verifier binding and authority required')
                    ledger=interface_records.KIND.existing_revisions(interface_records.KIND.live_row(row,authority)[0])
                    authors=interface_records.KIND.draft_authors_for(row,new['revision'],ledger)
                    if not checks.party_allows(actor,authors,state,name,independent):
                        raise RecordsRefusal(403,'Current verifier/proposer party rule refuses this check')
                    for proposer in authors:party_check(proposer,payload['decision_id'])
                return dict(operators=authority,verifiers=listed,repository=repository,state=state,bindings=bindings,independent=independent,http_only=True)
            def live_check():
                with deployment_config_lock(root):check_options()
            def check_effect():
                with deployment_config_lock(root):
                    try:
                        options=check_options()
                        result=checks.record(payload,actor,runner,path,trusted=trusted_check,claimed=claimed,check_only=replay_only,**options)
                        return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
                    except RecordsRefusal as error:
                        return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':error.status}
                    except ValueError as error:
                        return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':409}
            with interface_lock.held(root):
                with held_coordination_lock(path):
                    # This hook's immutable native check record is its own replay
                    # receipt. Re-enter the effect on canonical retries so current
                    # pins/binding/authority and source evidence are always judged.
                    uncached=dict(request,operation_id=None)
                    return guarded_write(root,uncached,journal_path(path),check_effect,authority_config=authority_config,
                        require_authority=require_authority,runner=runner,identity_check=live_check)
        coordinator=args[0]=='accept'
        identity_check,party_check,user_id=_records_http_context(coordinator,run_warnings,run,'interfaces')
        runner=NativeRunner(run,project=path)
        payload=interface_records.KIND.write_payload(args,request.get('attachments',{}),commands=('propose','revise','accept'))
        interface_records.KIND.validate_payload(payload,operator=coordinator,web_coordinator=coordinator)
        def effect():
            try:
                context.refresh_authority()  # run_guarded holds authority; frozen reads do no project I/O.
                with interface_records.context(context):
                    result=interface_records.apply_native(payload,actor,runner,path,operator=coordinator,operators=configured_operators(root),
                        web_coordinator=coordinator,party_check=party_check,web_service=True)
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
            except (RecordsRefusal,interface_records.Refusal) as error:
                return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':error.status}
        import interface_lock
        with interface_lock.held(root):
            context=ctx_for(True)
            try:context.prepare(payload)
            except interface_records.Refusal as error:
                return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':error.status}
            with held_coordination_lock(path):
                return guarded_write(root,request,journal_path(path),effect,authority_config=authority_config,
                    require_authority=require_authority,runner=runner,identity_check=identity_check)
    if action=='capability':
        # The capability index (.60 slices 1a and 1b, kittrial-5bb.67/.69). get, list, find
        # and help are reads (one label-filtered bd list plus bd show; no lock, not
        # run_guarded); validate is the same read-only preflight as propose, without a lock
        # or journal; misses is a read of the lookup-miss log (capability_misses, kittrial-
        # 5bb.77), which find feeds; propose, revise, propose-alias and verify are writes,
        # under the lock and the journal. lookup, resolve, index, check and validate's
        # repository-pointer stage run in the client.
        # A verification written here is always `unverified`; the deployment verifiers list
        # only decides how host-written (`admin.py capability-verify`) records are read.
        import capability_records
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) or '\0' in x for x in args):raise ValueError('Expected argument list')
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        by_service=authority_config is not None and require_authority
        writes=capability_records.WRITE_COMMANDS+(capability_records.HTTP_WRITE_COMMANDS if by_service else ())
        if not args or args[0] not in writes:
            from capabilities import CLIENT_COMMANDS
            if args[:1] and args[0] in CLIENT_COMMANDS and not any(token in ('--help','-h') for token in args):
                raise ValueError(client_capability_sentence(CLIENT_COMMANDS[CLIENT_COMMANDS.index(args[0])]))
            if args[:1]==['validate'] and not any(token in ('--help','-h') for token in args):
                result=capability_records.validate(args,request.get('attachments',{}),run,configured_operators(root))
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                        'stderr':''.join(run_warnings)}
            if args[:1]==['misses'] and not any(token in ('--help','-h') for token in args):
                # The lookup-miss log (kittrial-5bb.77): read-only, no lock, not run_guarded.
                # It reads the telemetry file, and the records once (only when the log holds
                # a phrase) to mark the misses that would now resolve. ASCII-escaped: the
                # phrases are untrusted text.
                import capability_misses
                limit=capability_misses.options(args[1:])['limit']
                result=capability_misses.report(path,lambda:capability_records.exact_index(capability_records.read_catalog(run)[0],configured_operators(root)),limit)
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=True)+'\n','stderr':''.join(run_warnings)}
            result=capability_records.read(args,run,configured_operators(root),
                                           verifiers=configured_verifiers(root),journal=path,
                                           web_service=authority_config is not None)
            if args[:1]==['find'] and isinstance(result,dict) and isinstance(result.get('found'),bool):
                # Telemetry (kittrial-5bb.77): count the find and, with no exact match, its
                # normalised phrase. Its own non-blocking lock file, never .coordination.lock;
                # no bd call, no subprocess, no journal row; it cannot fail or delay the read.
                try:
                    import capability_misses
                    capability_misses.record_find(path,result.get('normalized'),result['found'])
                except Exception:pass
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        coordinator=args[0] in capability_records.HTTP_WRITE_COMMANDS
        identity_check,party_check,user_id=_records_http_context(coordinator,run_warnings,run,'capabilities')
        operators=configured_operators(root)
        runner=NativeRunner(run, project=path)
        def capability_effect():
            try:
                result=capability_records.write(args,request.get('attachments',{}),actor,runner,path,operators,
                                                verifiers=configured_verifiers(root),
                                                web_coordinator=coordinator,party_check=party_check,person=user_id,
                                                web_service=by_service)
            except RecordsRefusal as error:
                return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':error.status}
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        # Decode and select before the deployment mutex; authorization/CAS are
        # checked again by the project-locked writer. Unrelated v1 writes bypass it.
        import interface_lock
        import contextlib
        mutation=False
        if identity_check is not None:
            try:identity_check()
            except RecordsRefusal as error:
                return {'returncode':2,'stdout':'','stderr':str(error)+'\n','records_status':error.status}
        if args[0] in ('propose','revise','accept','retire'):
            candidate=capability_records.write_payload(args,request.get('attachments',{}),commands=(args[0],))
            mutation=capability_records.touches_interfaces(candidate,runner,operators)
        with interface_lock.held(root) if mutation else contextlib.nullcontext():
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                return guarded_write(root,request,journal_path(path),capability_effect,
                                     authority_config=authority_config,
                                     require_authority=require_authority,runner=runner,
                                     identity_check=identity_check)
    if action=='proposal':
        # Contributed requirement proposals (.58 slices 1a and 1b, kittrial-5bb.68/.70).
        # get, list, mine and help are reads (no lock, not run_guarded); submit and
        # revise are writes, under the lock and the operation journal. Over SSH review,
        # decide and settings are NOT reachable: the actor is self-declared there, so
        # everything that rests on the operator allowlist is a host command (admin.py
        # proposal-review, proposal-decide, proposal-settings). The HTTP service is the
        # other authority: launched by it, with live authority required, review and
        # decide run for a signed-in member whose capability the guard has just re-validated
        # (reviews.approve for a review, project.admin for a decide: kittrial-5bb.261), and a submission's submitter is bound to the verified account.
        import proposal_records
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) or '\0' in x for x in args):raise ValueError('Expected argument list')
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        operators=configured_operators(root)
        by_service=authority_config is not None and require_authority
        writes=proposal_records.WRITE_COMMANDS+(proposal_records.HTTP_WRITE_COMMANDS if by_service else ())
        if not args or args[0] not in writes:
            # Launched by the HTTP service, a read returns the unfiltered view: the
            # service withholds coordinator text per caller from its server-bound identity.
            result=proposal_records.read(args,run,actor,operators,project=path,full=authority_config is not None)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        runner=NativeRunner(run, project=path)
        def proposal_effect():
            http=proposal_records.http_context(request,authority_config,require_authority)
            if authority_config is not None and http is None:
                raise ValueError('A proposal write through the HTTP service needs live authority')
            result=proposal_records.write(args,request.get('attachments',{}),actor,runner,path,operators,http=http)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''.join(run_warnings)}
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            return guarded_write(root,request,journal_path(path),proposal_effect,
                               authority_config=authority_config,
                               require_authority=require_authority,runner=runner)
    if action=='coordinator':
        # Slice 3 of docs/COORDINATORS_PER_PROJECT_DESIGN.md (kittrial-5bb.195): the acceptance
        # commands a confined coordinator runs in its own project. These are the host commands
        # of admin.py; they are reachable here only because the caller is a bound key
        # (--key-principal, kittrial-5bb.194), so the actor is the one the project's registry
        # gives to the key's principal and not the caller's own word. An installation that
        # configures nothing sends no principal and reaches none of them (coordinator_refusal).
        args=request.get('args',[])
        if not isinstance(args,list) or not args or any(not isinstance(a,str) or '\0' in a for a in args):
            raise ValueError('Use coordinator with one of: %s'%', '.join(COORDINATOR_COMMANDS))
        command=args[0]
        if command not in COORDINATOR_COMMANDS:
            raise ValueError('Unknown coordinator command %r: a confined coordinator may run only %s. Voiding, '
                             'reverting, reconciling, backups, retiring and the rollout switches stay with the '
                             'installation operator.'%(command,', '.join(COORDINATOR_COMMANDS)))
        coordinator_refusal(request,root,key_principal)
        text=coordinator_payload(args[1:],request)
        payload=None
        if command in COORDINATOR_READS or command=='guidance-clear':
            if args[1:]:raise ValueError('Use coordinator %s without a payload'%command)
        elif command in COORDINATOR_TEXTS:
            if text is None:raise ValueError('coordinator %s needs --file with the text to set'%command)
        else:
            if text is None:raise ValueError('coordinator %s needs --file with its JSON payload'%command)
            try:
                payload=record_json.loads(text)
            except ValueError as error:
                # A bare JSONDecodeError is not a sentence a confined coordinator can act on
                # (review of 958e883, item 3c).
                raise ValueError('coordinator %s payload is not valid JSON (%s); supply one JSON object '
                                 'in the --file attachment. Nothing was changed.'%(command,error)) from None
            if not isinstance(payload,dict):
                raise ValueError('coordinator %s payload must be a JSON object'%command)
            if command in ('reference-apply','capability-apply'):
                coordinator_apply_refusal(payload,command)
        if command=='set-onboarding':
            # The document's name is checked BEFORE the guarded write, so no operation identity is
            # reserved and released for a refusal and no .http-operations.sqlite3 is created for one
            # (kittrial-5bb.259 item G1: this check used to sit inside the effect). The SYMLINK is
            # tested FIRST (item G2): a symlink to a directory matched is_dir() and was answered with
            # the directory sentence, where the base said the document must not be a symlink at all.
            #
            # Known and accepted order change (kittrial-5bb.259 item 2): this check answers before
            # the operation journal is consulted, so a COMMITTED operation_id retried after the host
            # turned the path into a directory or a symlink is answered with this refusal instead of
            # its recorded answer, and an identity reused with different text is answered with this
            # path sentence instead of 'Operation identity reused with a different request'. Both
            # need the host to change the path between two calls. The DIRECTORY refusal is made a
            # second time inside the effect as a backstop (coordinator_effect below), because this
            # check runs before the project lock and the effect can be reached long afterwards.
            target=path/'ONBOARDING.md'
            if target.is_symlink():
                raise ValueError('Project onboarding must not be a symlink')
            if target.is_dir():
                raise onboarding_directory_refusal(target)
        operators=configured_operators(root)
        verifiers=configured_verifiers(root)
        run_warnings=[]
        def coordinator_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(coordinator_run, project=path)
        import contextlib
        @contextlib.contextmanager
        def held():
            # One hold of the project's coordination lock; closing the file releases it. A
            # batch command takes it once per item through this callable and releases it
            # between items, so the caller holds nothing around the batch (kittrial-5bb.67
            # review 01a0fc55), exactly as admin.py does for the same commands.
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                yield
        per_item_lock=(command=='capability-verify'
                       or (command in ('reference-apply','capability-apply')
                           and isinstance(payload,dict) and 'items' in payload))
        if command=='guidance-status':
            # The host read (`admin.py guidance-status`): a bound, listed actor may see the
            # text, which the endpoint's self-declared `guidance status` withholds. The host
            # command takes the project's coordination lock around the read, so this does too
            # (review of 958e883, item 4d): the answer is one snapshot, not a read racing a set.
            import guidance
            with held():
                result=guidance.status(path,actor,operators,host=True)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''}
        def coordinator_effect():
            if command=='guidance-set':
                import guidance
                result=guidance.write_guidance(path,text,actor)
            elif command=='guidance-clear':
                import guidance
                result=guidance.clear(path,actor)
            elif command=='set-onboarding':
                from onboarding import write_project
                from http_authority import server_time as now_stamp
                target=path/'ONBOARDING.md'
                previous=None
                # The second of the two directory checks, and why there are two: the pre-check
                # above answers the ordinary case and, for kittrial-5bb.259 item G1, answers before
                # any identity is reserved. It runs before the project lock, though, so this effect
                # can be reached long after it, with a directory put there while the call waited.
                # os.replace over a directory raises IsADirectoryError, which is NOT in
                # REFUSAL_EXCEPTIONS: the identity would stay reserved and the answer would be
                # rc 124 "outcome unknown" for a call that wrote nothing - the case kittrial-5bb.242
                # item 5 fixed. The sentence is the pre-check's, so the caller cannot tell the two
                # apart. The symlink is deliberately not repeated here: os.replace does not follow
                # a symlink at the destination, it replaces the link itself, so a link swapped in
                # after the pre-check cannot raise this way.
                if target.is_dir():
                    raise onboarding_directory_refusal(target)
                if target.is_file() and not target.is_symlink():
                    try:
                        from admin import read_regular_text
                        previous=read_regular_text(target,raw=True).decode('utf-8-sig')
                    except (OSError,ValueError):
                        # A damaged previous document must not stop the route from replacing it
                        # (review of 6f3007a, finding 1; kittrial-5bb.238 item 1): the host command
                        # replaces it, and a caller with no shell has no other way. The unreadable
                        # previous text is treated as changed, and the answer says so in a sentence
                        # rather than the bare UnicodeDecodeError that used to answer rc 2 with
                        # nothing written. The sentence ends in a newline like every other warning
                        # the route joins: without one the client printed "...and replacedserver_time:
                        # ..." on one line (kittrial-5bb.242 item 4).
                        run_warnings.append('the previous ONBOARDING.md could not be read as UTF-8 text; '
                                            'it was treated as changed and replaced\n')
                write_project(target,text)
                # This route does NOT probe the text for endpoint paths (review of 958e883, item 3b):
                # probe_endpoints resolves and reads every absolute *.py path the text names and
                # reveals one bit about each plus the resolved symlink target, and the server must
                # never read a path out of the request. The host `admin.py set-onboarding` keeps its
                # warning for the operator with a shell. `set_by` ECHOES the actor the server chose
                # for this request (kittrial-5bb.238 item 4): the route records no attribution of its
                # own, a request field called set_by is ignored, and the installation's own log is
                # the only trace of who set the text.
                result={'state':'set','source':'operator','bytes':len(text.encode('utf-8')),
                        'changed':previous!=text,'set_by':actor,'set_at':now_stamp()}
            elif command=='handoff':
                from handoff import execute as handoff_execute
                result=handoff_execute(path,actor,payload,runner,operator=True)
            elif command=='followon':
                # The confined coordinator's recorded hand-back (kittrial-5bb.343). The
                # operator gate above has already run; this is the SAME library call the
                # web action makes, so the two authority gates cannot drift apart. The
                # library derives the contribution, integration evidence and native order
                # under this lock and writes the native comment plus its host journal entry.
                import followon
                result=followon.apply(payload,actor,runner,path,operators=operators)
            elif command=='fault-clear':
                # A lane's needs-investigation flag is cleared only here and by the host
                # command (kittrial-5bb.398). coordinator_refusal has already required a
                # configured operator behind a bound key, so the lane that raised the fault and
                # every other member are refused before this call; the library writes the clear
                # record and its host journal entry under this lock.
                import fault_clear
                result=fault_clear.apply(payload,actor,runner,path,operators=operators)
            elif command=='delegation-record':
                # A listed operator's delegation of a decision right (kittrial-5bb.407).
                # coordinator_refusal has already required a configured operator behind a
                # bound key, so the actor is the server's fact; the SAME library call as the
                # web route and `admin.py delegation-record` writes the record and its host
                # journal entry under this lock.
                import delegations
                from http_authority import server_time as now_stamp
                try:
                    result=delegations.apply(payload,project=name,journal=path,run=runner,recorded_by=actor,
                                             via='operator',account=None,at=now_stamp())
                except delegations.DelegationRefusal as error:
                    raise ValueError(str(error)) from None
            elif command=='reference-apply':
                import reference_records
                if isinstance(payload,dict) and 'items' in payload:
                    result=reference_records.apply_batch(payload,actor,runner,path,operators=operators,lock=batch_lock)
                else:
                    payload.setdefault('operation','accept')
                    result=reference_records.apply_native(payload,actor,runner,path,operator=True,
                                                          operators=operators)
            elif command=='capability-apply':
                import capability_records
                if isinstance(payload,dict) and 'items' in payload:
                    result=capability_records.apply_batch(payload,actor,runner,path,operators=operators,lock=batch_lock)
                else:
                    result=capability_records.apply_native(payload,actor,runner,path,operator=True,
                                                           operators=operators)
            elif command=='capability-verify':
                import capability_verification
                result=capability_verification.verify_batch(payload,actor,runner,operators=operators,
                                                            verifiers=verifiers,journal=path,lock=batch_lock)
            else:
                import proposal_records
                result=proposal_records.dispose(payload,actor,runner,path,operators=operators,
                                                route='decide' if command=='proposal-decide' else 'review')
            # The answer carries the server's time when this call wrote: a file set (guidance,
            # onboarding), a record accepted, a verification, a disposition. A no-op - an
            # idempotent retry the record module answered `reconciled: true` or `changed: false`,
            # an items batch whose every item was already-accepted, or a verify whose every item
            # was already-recorded - wrote nothing and carries no server_time (review of 958e883,
            # finding 11: the comment used to claim this while guidance-set, set-onboarding and a
            # batch still carried server_time; review of 6f3007a, finding 4: an all-
            # already-recorded verify still did).
            no_op=(isinstance(result,dict)
                   and (result.get('reconciled') is True or result.get('changed') is False
                        or (command in ('reference-apply','capability-apply') and isinstance(payload,dict)
                            and isinstance(payload.get('items'),list) and bool(result.get('items'))
                            and all(isinstance(item,dict) and item.get('result')=='already-accepted'
                                    for item in result['items']))
                        or (command=='capability-verify' and isinstance(result.get('items'),list)
                            and bool(result['items'])
                            and all(isinstance(item,dict) and item.get('result')=='already-recorded'
                                    for item in result['items']))))
            if not (isinstance(result,dict) and result.get('reconciled') is True):runner.wrote=True
            if no_op:runner.wrote=False
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                    'stderr':''.join(run_warnings)}
        # A4 / Q6b: Wrap coordinator reference-apply (single and whole items batch) with EX interface_lock
        # whenever any item touches program.* links.
        # B5: When per_item_lock and guarded_write will acquire authority_config.lock (needs_authority_lock),
        # take held() BEFORE guarded_write (interface_lock -> project -> authority) and pass nullcontext to batch.
        import interface_lock as _il_coord
        touches_prog_links = False
        if command=='reference-apply':
            import reference_records as _rr_coord
            touches_prog_links = _rr_coord.touches_program_links(payload)
        coord_needs_auth_lock = (
            authority_config is not None
            and getattr(authority_config, 'lock', None) is not None
            and bool(require_authority or request.get('authority') is not None
                     or request.get('operation_id') or request.get('account_identity'))
        )
        batch_lock = contextlib.nullcontext if (per_item_lock and coord_needs_auth_lock) else held
        outer_if_coord = _il_coord.held(root, shared=False) if touches_prog_links else contextlib.nullcontext()
        with outer_if_coord:
            if per_item_lock and not coord_needs_auth_lock:
                return guarded_write(root,request,journal_path(path),coordinator_effect,
                                     authority_config=authority_config,
                                     require_authority=require_authority,runner=runner)
            with held():
                return guarded_write(root,request,journal_path(path),coordinator_effect,
                                     authority_config=authority_config,
                                     require_authority=require_authority,runner=runner)
    if action in ('brief','history','checkpoint'):
        from briefing import execute as briefing_execute
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) or '\0' in x for x in args):raise ValueError('Expected argument list')
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        def bounded(argv,max_bytes):
            # kittrial-5bb.362: the field-history read stops reading bd's pipe at the cap.
            completed,over=native.run_bounded(native.argv(root,path,actor,argv),environment(root),max_bytes)
            if over:
                import field_history
                raise field_history.TooLarge('bd answered more than %d bytes' % max_bytes)
            stdout,warnings=native.split(completed)
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(run, project=path, bounded=bounded)
        brief_git_obs=None
        if action=='brief' and '--no-standards' not in args:
            import review_standards
            def _show_single_brief_prelock(tid):
                out,_=native.split(native.run(native.argv(root,path,actor,['show',tid,'--json','--include-comments']),environment(root)))
                return out
            brief_git_obs=review_standards.inspect_brief_git_prelock(root,path,name,args,_show_single_brief_prelock)
        def briefing_effect():
            rules=configured_coordinator_rules(root,warnings=run_warnings)
            std_pair=None
            std_active=None
            if action=='brief' and '--no-standards' not in args and authority_config is not None:
                import review_standards
                if review_standards.HostStandardsStore(path,name).inspect_register_raw()[0]!='none':
                    from http_authority import read_state as _read_auth_state
                    try:
                        _astate=_read_auth_state(authority_config.store)
                        _,std_active,std_pair=review_standards._build_state_person_helpers(_astate,name)
                    except Exception:
                        std_pair=None
                        std_active=None
            return {'returncode':0,'stdout':briefing_execute(root,path,name,actor,action,args,request.get('attachments',{}),runner,
                                                             operators=configured_operators(root),
                                                             verifiers=configured_verifiers(root),
                                                             independent_approval=rules['independent_approval'],
                                                             owners=owner_loader(path,'independent_approval')
                                                             if rules['independent_approval'] else None,
                                                             identity_names=assignee_display_names(root,path,authority_config),
                                                             git_observation=brief_git_obs,
                                                             standards_same_party_pair=std_pair,
                                                             standards_active_person=std_active),'stderr':''.join(run_warnings)}
        with held_coordination_lock(path,shared=coordination_lock_shared(request,action,args)):
            return guarded_write(root,request,journal_path(path),briefing_effect,
                               authority_config=authority_config,
                               require_authority=require_authority,runner=runner)
    if action in ('assignment-roster','task-assign','task-release'):
        from http_authority import CAP_COORDINATE, CAP_TASKS, http_actor_id, server_time
        from task_assignment import AssignmentError, validate_request, apply as assignment_apply
        args=request.get('args', [])
        try:
            payload=None
            if action=='assignment-roster':
                if not isinstance(args,list) or len(args)>1:
                    raise AssignmentError(422,'Assignment roster takes one optional page request.')
                page=record_json.loads(args[0]) if args else {'offset':0,'limit':200}
                if (not isinstance(page,dict) or set(page)!={'offset','limit'}
                        or type(page['offset']) is not int or page['offset']<0
                        or type(page['limit']) is not int or not 1<=page['limit']<=200):
                    raise AssignmentError(422,'Assignment roster requires a nonnegative offset and limit 1-200.')
            elif action=='task-release':
                # The holder releases its OWN claim (kittrial-5bb.301). The body carries
                # the task, the reason, and (when held under a <agent>/<label> sub-label,
                # kittrial-5bb.300) the row's current assignee as expected_assignee, verified
                # by claim_limit.actor_holds against the authenticated caller so no caller
                # can clear another actor's assignee. It is the same canonical assignment the
                # owner's bulk release uses, so there is one way to clear an assignee. The
                # canonical change check below refuses a task the caller does not hold, ANY
                # delivered contribution (awaiting review, changes requested, approved or
                # integrated), and the merge slot.
                if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
                    raise AssignmentError(422,'A claim release takes one closed JSON request.')
                fields=record_json.loads(args[0])
                if (not isinstance(fields,dict)
                        or not set(fields).issubset({'task_id','reason','expected_assignee'})
                        or not {'task_id','reason'}.issubset(fields)):
                    raise AssignmentError(422,'A claim release takes one task id and one reason.')
                from claim_limit import actor_holds
                expected_assignee=fields.get('expected_assignee') if 'expected_assignee' in fields else actor
                if not actor_holds(expected_assignee,actor):
                    raise AssignmentError(409,'That task is not claimed by you; only its holder can release it')
                payload={'schema_version':1,'operation_id':request.get('operation_id'),
                         'task':fields['task_id'],'expected_assignee':expected_assignee,'assignee':None,
                         'reason':fields['reason'],'allow_pending_review':False,
                         'allow_held_slot':False}
                validate_request(payload)
                if not request.get('operation_id') or payload['operation_id']!=request['operation_id']:
                    raise AssignmentError(422,'A claim release requires the same stable operation identity in its envelope and body.')
            else:
                if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
                    raise AssignmentError(422,'Assignment takes one closed JSON request.')
                payload=record_json.loads(args[0])
                validate_request(payload, resolve_assignee=True)
                if not request.get('operation_id') or payload['operation_id']!=request['operation_id']:
                    raise AssignmentError(422,'Assignment requires the same stable operation identity in its envelope and body.')
            def assignment_authority():
                # A claim release needs only the ordinary task authority: it can only
                # clear the caller's own assignee (kittrial-5bb.301). Every other
                # assignee-only change still needs coordinate authority, so nobody gains
                # the power to take another actor's task.
                if action=='task-release':
                    if not verified_web_authority(request,authority_config,CAP_TASKS,name):
                        raise AssignmentError(403,'Verified task authority is required in this project.')
                elif not verified_web_authority(request,authority_config,CAP_COORDINATE,name):
                    raise AssignmentError(403,'Verified coordinate authority is required in this project.')
                for denied in (http_actor_denial(request,authority_config),
                               descriptor_actor_denial(request,authority_config,
                                   lambda rows=False,own=():reserved_actors(root,path,rows,own))):
                    if denied is not None:
                        raise AssignmentError(503 if denied.get('fault') else denied.get('authority_status',403),
                                              'Current assignment caller standing cannot be verified.')
            def roster():
                return _assignment_rosters(root, path, authority_config,
                                           now=(request.get('authority') or {}).get('now'))
            warnings=[]
            def assignment_run(argv):
                stdout,said=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
                if said:warnings.append(said)
                return stdout
            runner=NativeRunner(assignment_run,project=path)
            def effect():
                entries, eligible = roster()
                actors={item['actor'] for item in eligible}
                # kittrial-5bb.333: the ONLY place a requested assignee is resolved is here,
                # when the assignment is written. A value that is already an actor that has
                # acted in the project is stored unchanged; a display name carried by exactly
                # one identity is stored as its actor id; zero or several matches are refused
                # before the native write. A stored row is never resolved again.
                fields=dict(payload);resolution=None
                if fields.get('assignee') is not None:
                    import assignee_names
                    try:
                        picked=assignee_names.resolve(
                            fields['assignee'],assignee_name_index(root, path, entries))
                    except assignee_names.NameRefusal as error:
                        raise AssignmentError(409,str(error)) from None
                    except ValueError as error:
                        raise AssignmentError(503,'The assignee cannot be checked against the '
                                              'actors that have acted in this project: %s. '
                                              'Nothing was assigned.' % error) from None
                    if picked['resolved']:
                        identity = http_actor_id(actor)
                        if identity and identity.startswith('agent_') and picked['actor'] == identity:
                            raise AssignmentError(422, 'Use your exact agent id for self-assignment.')
                        fields['assignee']=picked['actor'];resolution=picked['sentence']
                result=assignment_apply(fields,actor,runner,path,eligible=lambda target:target in actors,
                                        operators=configured_operators(root),at=server_time(),
                                        refuse_delivered=(action=='task-release'))
                if resolution:
                    result=dict(result,requested_assignee=payload['assignee'],resolution=resolution)
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(warnings)}
            with held_coordination_lock(path,shared=coordination_lock_shared(request,action,args)):
                if action=='assignment-roster':
                    if authority_config is None:raise AssignmentError(403,'Verified coordinate authority is required in this project.')
                    # SHARED and bounded: two roster reads can hold it at once and a
                    # writer is still excluded, with the same 60 s limit as the
                    # exclusive wait (kittrial-5bb.291 item 5). The old flock(LOCK_SH)
                    # was shared but waited forever.
                    from http_authority import file_lock
                    with file_lock(authority_config.lock, shared=True):
                        assignment_authority()
                        _, actors = roster()
                        offset=page['offset'];limit=page['limit']
                        result={'schema_version':1,'items':actors[offset:offset+limit],'total':len(actors),
                                'more':offset+limit<len(actors),'offset':offset,
                                'note':'Existing project identities only. Assignment grants no access; target eligibility is checked again at the effect.'}
                        return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''}
                status=[]
                def checked_authority():
                    try:assignment_authority()
                    except AssignmentError as error:status.append(error.status);raise
                answer=guarded_write(root,request,journal_path(path),effect,authority_config=authority_config,
                                     require_authority=True,runner=runner,identity_check=checked_authority)
                if status and answer.get('returncode')==2:answer['assignment_status']=status[-1]
                return answer
        except AssignmentError as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','assignment_status':error.status}
        except ValueError as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','assignment_status':422}
    if action=='web-lifecycle':
        from http_authority import (CAP_READ, CAP_COORDINATE, AuthorityDenied,
                                    actor_parties, decide, file_lock, read_state,
                                    recorded_by_agent_approval)
        from admin import web_lifecycle_mark_writes
        import web_lifecycle
        args=request.get('args',[])
        run_warnings=[]
        def lifecycle_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        # The web lifecycle write compares a fact against the task's LIVE bounded
        # rows rather than a full export (kittrial-5bb.289 item 2).
        runner=NativeRunner(lifecycle_run,project=path,bounded_task_reads=True)
        denied_status=[]
        try:
            if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
                raise web_lifecycle.LifecycleError(422,'Expected one lifecycle JSON payload')
            body=record_json.loads(args[0])
            operation,payload=web_lifecycle.validate(body,actor,request.get('operation_id'))
            capability=required_capability(request)
            if capability is None:
                raise web_lifecycle.LifecycleError(403,'This lifecycle operation has no endpoint capability binding')
            def lifecycle_authority():
                if not verified_web_authority(request,authority_config,capability,name):
                    denied_status.append(403)
                    raise web_lifecycle.LifecycleError(403,'Verified web authority required in this project')
                return True
            def lifecycle_identity():
                lifecycle_authority()
                if payload and payload['dimension'] in ('reviewed','integrated'):
                    from lifecycle import read_event_rows, require_unheld_fact
                    rows=read_event_rows(runner)
                    issue=next((row for row in rows if row.get('id')==body['task']),None)
                    # The same operators and project journal the canonical readers use
                    # (kittrial-5bb.272 review item 1): a voided release-hold reads held
                    # here too, never None where the caller has them.
                    try:require_unheld_fact(issue,payload['dimension'],body['task'],
                                            operators=configured_operators(root),journal=path)
                    except ValueError as error:
                        denied_status.append(409)
                        raise web_lifecycle.LifecycleError(409,str(error)) from None
            def lifecycle_parties(label):
                # Same full party policy as HTTP approval, from the configured
                # store under its held lock. No descriptor supplies this state.
                return actor_parties(read_state(authority_config.store),label,name)
            def lifecycle_by_agent(approver,author,assignee):
                # kittrial-5bb.560: the approve route's by-agent decision, asked again from the
                # present state when the party sets meet, against the descriptor's clocks (the
                # web service's _expiry_now and _raw_now). No decision clock: strict; no raw
                # clock: an agent key with a raw deadline does not count. Never time.time().
                descriptor=request.get('authority')
                now=descriptor.get('now') if isinstance(descriptor,dict) else None
                raw_now=descriptor.get('raw_now') if isinstance(descriptor,dict) else None
                return recorded_by_agent_approval(read_state(authority_config.store),name,approver,author,assignee,
                                                  now,raw_now)
            def lifecycle_effect():
                # The integration check needs the same operators, owners and mark family
                # read as the writers whose decisions it reports (kittrial-5bb.374).
                strict=operation in ('read','check') or (payload and payload['dimension'] in ('reviewed','integrated'))
                operators=configured_operators(root) if strict else None
                owners=owner_loader(path,'web lifecycle approval') if strict else None
                try:
                    # A check never reads the mark writer switch: it does not write, and
                    # its payload is None (kittrial-5bb.374).
                    enabled=(web_lifecycle_mark_writes(root) if (operation=='read' or
                              (operation=='fact' and payload['dimension']=='integrated'
                               and payload['value']=='passed')) else False)
                except ValueError as error:
                    raise web_lifecycle.LifecycleError(503,str(error)) from None
                if operation=='read':
                    descriptor=dict(request['authority'],capability=CAP_COORDINATE)
                    try:
                        decide(read_state(authority_config.store),descriptor)
                        coordinate=True
                    except AuthorityDenied:
                        coordinate=False
                    result=web_lifecycle.read(body['task'],actor,runner,path,coordinate=coordinate,
                                              mark_writes=enabled,operators=operators,owners=owners,
                                              parties=lifecycle_parties,by_agent=lifecycle_by_agent)
                elif operation=='check':
                    result=web_lifecycle.integration_check(body['task'],actor,runner,path,
                                                           target=body.get('target'),project_name=name,
                                                           operators=operators,owners=owners,
                                                           parties=lifecycle_parties,by_agent=lifecycle_by_agent)
                else:
                    result=web_lifecycle.apply(body,actor,runner,path,name,request['operation_id'],
                                               authority=lifecycle_authority,parties=lifecycle_parties,
                                               mark_writes=enabled,operators=operators,owners=owners,
                                               by_agent=lifecycle_by_agent)
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                        'stderr':warning_text(run_warnings)}
            with held_coordination_lock(path,shared=coordination_lock_shared(request,'web-lifecycle',args,operation)):
                if operation in ('read','check'):
                    if authority_config is None:
                        raise web_lifecycle.LifecycleError(403,'Configured web authority required for lifecycle reads')
                    with file_lock(authority_config.lock):
                        lifecycle_authority()
                        return lifecycle_effect()
                answer=guarded_write(root,request,journal_path(path),lifecycle_effect,
                                     authority_config=authority_config,require_authority=True,
                                     runner=runner,identity_check=lifecycle_identity)
                if denied_status and answer.get('returncode')==2:
                    answer['lifecycle_status']=denied_status[-1]
                return answer
        except web_lifecycle.LifecycleError as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','lifecycle_status':error.status}
    if action=='web-release':
        # ``verified_web_authority`` is imported at module scope; importing it again here
        # would make it a local of ``execute`` and break every earlier action's use of it.
        from http_authority import file_lock
        import lifecycle
        import web_release
        args=request.get('args',[])
        run_warnings=[]
        def release_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        # A release preflight compares every named target against ONE native export; the
        # writer below reads its own fresh export, as the host command does.
        runner=NativeRunner(release_run, project=path)
        denied_status=[]
        try:
            if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
                raise web_release.ReleaseError(422,'Expected one release JSON payload')
            body=record_json.loads(args[0])
            operation,payload=web_release.validate(body,actor,request.get('operation_id'))
            capability=required_capability(request)
            if capability is None:
                raise web_release.ReleaseError(403,'This release operation has no endpoint capability binding')
            def release_authority():
                # Live re-check: the descriptor alone is never authority, and a release
                # grant revoked, or an owner demoted, refuses the next request. A deploy
                # needs coordination AND the release authority (design section 4), the
                # same pair the HTTP gate checked; the table names both.
                if not verified_web_authority(request,authority_config,capability,name):
                    denied_status.append(403)
                    raise web_release.ReleaseError(403,'Verified web authority required for this release operation')
                if operation=='deploy':
                    from http_authority import read_state
                    record=(read_state(authority_config.store).get('projects') or {}).get(request.get('project')) or {}
                    if record.get('archived'):
                        denied_status.append(409)
                        raise web_release.ReleaseError(409,'This project is archived; release facts cannot be recorded')
                return True
            def release_effect():
                try:
                    return release_work()
                except web_release.ReleaseError:
                    raise
                except ValueError as error:
                    # A validation refusal before the first native write is safe to hand
                    # back whole (the hold, a stale scope, the release-author rule). A
                    # ValueError after a write may have left facts behind: keep the
                    # uncertain answer instead of calling it a clean refusal.
                    if runner.attempted_write:
                        raise
                    raise web_release.ReleaseError(422, str(error)) from None
            def release_work():
                try:operators=configured_operators(root)
                except ConfigurationUnreadable as error:
                    raise web_release.ReleaseError(503,'The installation operator list cannot be read, so the '
                                                        'host revert and hold set is unavailable: '+str(error)[:160])
                if operation=='query':
                    from lifecycle_audit import read_operator_history
                    operator_history=read_operator_history(root,operators)
                    result=lifecycle.release_query(payload,actor,runner,operators=operators,journal=path,
                                                   operator_history=operator_history)
                else:
                    rules=configured_coordinator_rules(root,warnings=run_warnings)
                    rows=lifecycle.read_event_rows(runner)
                    resolved,skipped=web_release.resolve_targets(rows,payload['targets'])
                    if skipped:
                        payload.update(targets=resolved)
                    if not resolved and not (payload.get('rollback') or payload.get('supersede')
                                             or payload.get('supersede_scopes')):
                        reasons='; '.join('%s: %s'%(row['task'],row['reason']) for row in skipped[:5])
                        raise web_release.ReleaseError(422,
                            'No named target is integrated at the commits it names, so nothing was written'
                            + (': '+reasons if reasons else ''))
                    result=lifecycle.apply_release(payload,actor,runner,operators=operators,journal=path,
                                                   lifecycle_authors=rules['lifecycle_authors'],
                                                   owners=(owner_loader(path,'web release lifecycle_authors')
                                                           if rules['lifecycle_authors'] else None))
                    result.update(groups_completed=1,groups_total=1,skipped=skipped,
                                  resolved=[target['task'] for target in resolved],
                                  flags=web_release.flags(result.get('targets')))
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                        'stderr':warning_text(run_warnings)}
            if operation=='query':
                if authority_config is None:
                    raise web_release.ReleaseError(403,'Configured web authority required for a release query')
                with held_coordination_lock(path,shared=True):
                    with file_lock(authority_config.lock):
                        release_authority()
                        return release_effect()
            answer=guarded_write(root,request,journal_path(path),release_effect,
                                 authority_config=authority_config,require_authority=True,
                                 runner=runner,identity_check=release_authority)
            if denied_status and answer.get('returncode')==2:
                answer['release_status']=denied_status[-1]
            return answer
        except web_release.ReleaseError as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','release_status':error.status}
    if action=='web-merge-slot':
        from http_authority import CAP_READ, CAP_COORDINATE, file_lock
        from web_merge_slot import SlotError, validate as slot_validate, apply as slot_apply
        from review_workflow import CoordinatorRuleRefusal
        args=request.get('args',[])
        run_warnings=[]
        def slot_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(slot_run, project=path)
        try:
            if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
                raise SlotError(422,'Expected one merge-slot JSON payload')
            payload=record_json.loads(args[0]);operation=slot_validate(payload)
            capability=required_capability(request)
            if capability is None:raise SlotError(403,'This merge-slot operation has no endpoint capability binding')
            denied_status=[]
            def slot_authority():
                descriptor=request.get('authority') or {}
                if (not verified_web_authority(request,authority_config,capability,name)
                        or (operation in ('create','force-release') and descriptor.get('via')!='session')):
                    denied_status.append(403)
                    raise SlotError(403,'Verified web authority required for this merge-slot operation in this project')
            def hold_slot_operators(root, warnings):
                # kittrial-5bb.297 review item (c): the web acquire reads the operator
                # allowlist ALWAYS now, and a malformed value keeps the old tolerance
                # (nobody, with a warning) instead of refusing an acquire that
                # answered 200 before the fix.
                try:
                    return configured_operators(root)
                except ConfigurationUnreadable as error:
                    warnings.append('deployment operators unreadable, so operator voids are not '
                                    'applied: '+str(error)[:160])
                    return None
            def slot_identity():
                slot_authority()
                if operation=='acquire':
                    from lifecycle import read_event_rows
                    from coordination import require_unheld_merge_task
                    rows=read_event_rows(runner)
                    issue=next((row for row in rows if row.get('id')==payload['task']),None)
                    try:
                        # kittrial-5bb.297 review item 'operators-on-every-surface':
                        # the configured operators ALWAYS, not only when
                        # independent_approval is on - an operator void that repairs
                        # the chain must be seen here exactly as the canonical
                        # readers see it, or the acquire stays refused while the
                        # coordinate route and the release accept.
                        require_unheld_merge_task(issue,payload['task'],
                                                  hold_slot_operators(root,run_warnings),path)
                    except CoordinatorRuleRefusal:
                        denied_status.append(409)
                        raise
            rules=configured_coordinator_rules(root,warnings=run_warnings)
            def slot_effect():
                result=slot_apply(payload,actor,runner,path,request.get('operation_id'),
                                  operators=hold_slot_operators(root,run_warnings),
                                  coordinator_writes=rules['coordinator_writes'],
                                  independent_approval=rules['independent_approval'],
                                  owners=owner_loader(path,'independent_approval'),
                                  review_writes=configured_review_writes(root,warnings=run_warnings))
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(run_warnings)}
            with held_coordination_lock(path,shared=coordination_lock_shared(request,'web-merge-slot',args,operation)):
                if operation=='check':
                    if authority_config is None:raise SlotError(403,'Verified web authority required for the merge-slot read')
                    with file_lock(authority_config.lock):
                        slot_authority()
                        return slot_effect()
                if not request.get('operation_id'):
                    raise SlotError(422,'A stable operation identity is required for a merge-slot write')
                answer=guarded_write(root,request,journal_path(path),slot_effect,
                                     authority_config=authority_config,require_authority=True,
                                     runner=runner,identity_check=slot_identity)
                if denied_status and answer.get('returncode')==2:answer['merge_slot_status']=denied_status[-1]
                return answer
        except CoordinatorRuleRefusal as error:
            # Preserve the slot's conflict status and identify the native rule refusal.
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n',
                    'merge_slot_status':409,'refused':'coordinator-rule'}
        except SlotError as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','merge_slot_status':error.status}
    if action=='delegation':
        # Delegated decision rights (kittrial-5bb.407). `list` is a read for any member;
        # `grant`, `narrow` and `revoke` are written ONLY for a person owner's own web session
        # (never an agent or worker credential, never a superuser without the owner role),
        # checked live inside the guarded write, and then by the SAME library call as the
        # operator's `coordinator delegation-record` and `admin.py delegation-record`.
        import delegations
        from http_authority import CAP_PROJECT_ADMIN, CAP_READ, read_state, server_time
        args=request.get('args',[])
        run_warnings=[]
        def delegation_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(delegation_run, project=path)
        def refused(error):
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','delegation_status':error.status}
        if not isinstance(args,list) or not args or args[0] not in ('list','grant','narrow','revoke'):
            return refused(delegations.DelegationRefusal(422,'Use delegation list, or grant|narrow|revoke with one JSON '
                                                              'payload. Nothing was written.'))
        operation=args[0]
        from sessions import owners as session_owners
        def owned():
            try:return session_owners(path)
            except (OSError,ValueError):return None
        if operation=='list':
            if len(args)!=1:
                return refused(delegations.DelegationRefusal(422,'delegation list takes no payload'))
            if not verified_web_authority(request,authority_config,CAP_READ,name):
                return refused(delegations.DelegationRefusal(403,'Verified read authority required in this project'))
            state=read_state(authority_config.store)
            listed=record_json.loads_array_rows(delegation_run(['list','--label',delegations.LABEL,'--all',
                                                                '--limit','0','--json']) or '[]')
            ids=[str(row['id']) for row in listed if isinstance(row,dict) and row.get('id')][:200]
            shown=record_json.loads_array_rows(delegation_run(['show',*ids,'--json','--include-comments']) or '[]') if ids else []
            items=delegations.listing(shown,name,state,path,configured_operators(root),owned())
            agents=delegations.coverage(state,name,items)
            # Display names only for the accounts and agents this answer names (members already
            # read them on the coordination panel); never a wider directory.
            named={agent['agent'] for agent in agents}
            for item in items:
                if item['delegation']:
                    named.update(x for x in (item['delegation'].get('grantee'),item['delegation'].get('account')) if x)
            names={}
            for ident in sorted(named):
                record=((state.get('agents') or {}).get(ident) or (state.get('users') or {}).get(ident)) \
                    if isinstance(ident,str) else None
                label=(record.get('name') or record.get('display_name')) if isinstance(record,dict) else None
                if isinstance(label,str) and label:names[ident]=label
            result={'schema_version':1,'project':name,'items':items,'granted_agents':agents,'names':names,
                    'listed':len(ids),'omitted':max(0,len(listed)-len(ids))}
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(run_warnings)}
        try:
            if len(args)!=2:
                raise delegations.DelegationRefusal(422,'delegation %s takes one JSON payload'%operation)
            try:
                payload=record_json.loads(args[1])
                delegations.validate_request(payload)
            except delegations.DelegationRefusal:
                raise
            except ValueError as error:
                raise delegations.DelegationRefusal(422,'%s. Nothing was written.'%error) from None
            if payload['action']!=operation:
                raise delegations.DelegationRefusal(422,'The payload action differs from the operation. Nothing was written.')
            if not request.get('operation_id') or payload['operation_id']!=request['operation_id']:
                raise delegations.DelegationRefusal(422,'A delegation needs the same stable operation identity in its '
                                                        'envelope and body. Nothing was written.')
        except delegations.DelegationRefusal as error:
            return refused(error)
        authority=request.get('authority') if isinstance(request.get('authority'),dict) else {}
        def delegation_authority():
            if not verified_web_authority(request,authority_config,CAP_PROJECT_ADMIN,name):
                raise delegations.DelegationRefusal(403,'Only a person owner of this project records a delegation. '
                                                        'Nothing was written.')
            user_id=authority.get('user_id')
            if authority.get('via')!='session' or not isinstance(user_id,str) or actor!=user_id \
                    or not delegations.ACCOUNT.fullmatch(user_id):
                raise delegations.DelegationRefusal(403,'A delegation is recorded by a person owner signed in to the web; '
                                                        'an agent or worker credential cannot record one. Nothing was written.')
            state=read_state(authority_config.store)
            if ((state.get('memberships') or {}).get(name) or {}).get(user_id)!='owner':
                raise delegations.DelegationRefusal(403,'Only a person owner of this project records a delegation; a '
                                                        'superuser without the owner role adds themselves as owner first. '
                                                        'Nothing was written.')
        def delegation_effect():
            try:
                result=delegations.apply(payload,project=name,journal=path,run=runner,recorded_by=actor,
                                         via='session',account=actor,at=server_time())
            except delegations.DelegationRefusal as error:
                return refused(error)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                    'stderr':warning_text(run_warnings)}
        with held_coordination_lock(path):
            try:
                return guarded_write(root,request,journal_path(path),delegation_effect,
                                     authority_config=authority_config,require_authority=True,
                                     runner=runner,identity_check=delegation_authority)
            except delegations.DelegationRefusal as error:
                return refused(error)
    if action=='decision-attest':
        # An author's attestation of a decision row's exact text (kittrial-5bb.454 r2). `read` is for any member; `attest`
        # only for the author's own web session or agent, its standing checked in the library call under the lock.
        import decision_attest
        from http_authority import AuthorityDenied,CAP_READ,CAP_TASKS,decide,read_state,server_time
        args=request.get('args',[])
        run_warnings=[]
        def attest_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(attest_run,project=path)
        def refused(error):
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','delegation_status':error.status}
        if not isinstance(args,list) or len(args)!=2 or args[0] not in ('read','attest') or not isinstance(args[1],str):
            return refused(decision_attest.AttestRefusal(422,'Use decision-attest read ID, or attest with one JSON payload. '
                                                             'Nothing was written.'))
        if args[0]=='read':
            if not verified_web_authority(request,authority_config,CAP_READ,name):
                return refused(decision_attest.AttestRefusal(403,'Verified read authority required in this project'))
            try:
                with held_coordination_lock(path,shared=True):
                    row=decision_attest.read_issue(attest_run,args[1])
                answer=decision_attest.read_answer(row,name,read_state(authority_config.store),configured_operators(root),path)
            except decision_attest.AttestRefusal as error:
                return refused(error)
            return {'returncode':0,'stdout':json.dumps(answer,ensure_ascii=False)+'\n','stderr':warning_text(run_warnings)}
        try:
            try:
                payload=record_json.loads(args[1])
                decision_attest.validate_request(payload)
            except ValueError as error:
                raise decision_attest.AttestRefusal(422,'%s. Nothing was written.'%error) from None
            if not request.get('operation_id') or payload['operation_id']!=request['operation_id']:
                raise decision_attest.AttestRefusal(422,'An attestation needs the same stable operation identity in its '
                                                        'envelope and body. Nothing was written.')
        except decision_attest.AttestRefusal as error:
            return refused(error)
        authority=request.get('authority') if isinstance(request.get('authority'),dict) else {}
        def attester():
            # The author's own web session (never a credential), or the agent's own credential. A worker credential's
            # actor has neither shape; the guarded write's identity check has proved the descriptor names this actor.
            if authority.get('via')=='session' and not authority.get('credential_id') and actor==authority.get('user_id') \
                    and decision_attest.PERSON.fullmatch(str(actor)):
                return 'session'
            if authority.get('via')=='credential' and decision_attest.AGENT.fullmatch(str(actor)):
                return 'agent'
            return None
        def attest_authority():
            if not verified_web_authority(request,authority_config,CAP_TASKS,name) or attester() is None:
                raise decision_attest.AttestRefusal(403,'An attestation is written by the author\'s own web session or '
                                                        'agent; a worker credential cannot write one. Nothing was written.')
        def caller_reads(other):
            # This caller's read of another project, decided live by the function the service's check_authority uses,
            # for that project (kittrial-5bb.454 r2). No service, no read.
            if authority_config is None:return False
            descriptor={key:value for key,value in authority.items() if key not in ('store','lock')}
            try:
                decide(read_state(authority_config.store),dict(descriptor,project=other,capability=CAP_READ))
            except AuthorityDenied:
                return False
            return True
        def pinned_decision(other,issue):
            # A pinned decision, read for this caller under its own project's shared lock; the same None for a project
            # it may not read, one that is not there and an issue that is not there.
            if not caller_reads(other):return None
            try:other_path=project_dir(root,other)
            except ValueError:return None
            if not (other_path/'.beads/metadata.json').is_file():return None
            import project_creation
            if project_creation.unfinished(root,other):return None
            def run_other(argv):
                stdout,warnings=native.split(native.run(native.argv(root,other_path,actor,argv),environment(root)))
                if warnings:run_warnings.append(warnings)
                return stdout
            with held_coordination_lock(other_path,shared=True):
                row=decision_attest.read_issue(run_other,issue)
            return decision_attest.pin_fact(row,other,read_state(authority_config.store),configured_operators(root),other_path)
        # Before this project's lock: no lock is held across projects (the .449 rule). What the row says under the lock
        # is checked against what was read here.
        with held_coordination_lock(path,shared=True):
            before=decision_attest.read_issue(attest_run,payload['decision'])
        pinned=decision_attest.read_pins(before,pinned_decision) if isinstance(before,dict) else {}
        def attest_effect():
            try:
                result=decision_attest.apply(payload,project=name,journal=path,run=runner,author=actor,via=attester(),
                                             at=server_time(),state=read_state(authority_config.store),
                                             operators=configured_operators(root),pinned=pinned)
            except decision_attest.AttestRefusal as error:
                return refused(error)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(run_warnings)}
        with held_coordination_lock(path):
            try:
                return guarded_write(root,request,journal_path(path),attest_effect,authority_config=authority_config,
                                     require_authority=True,runner=runner,identity_check=attest_authority)
            except decision_attest.AttestRefusal as error:
                return refused(error)
    if action=='wait-snooze' or (action=='waiting' and isinstance(request.get('args'),list) and request.get('args')[:1]==['snooze']):
        # Transparent, episode-keyed wait snooze written under the exclusive project lock
        # (kittrial-5bb.598 Slice 2): writes Kind: wait-snooze-v1 + <project>/.wait-snoozes/.
        # Serves both HTTP service (`wait-snooze`) and SSH CLI (`waiting snooze TASK ...`)
        # through ONE canonical `wait_snooze.apply` path.
        from datetime import datetime, timezone
        import wait_snooze
        import waits as waits_mod
        from http_authority import CAP_COORDINATE, read_state
        from read_cache import cached_export_rows
        from reserved_comments import RECORD_ANCHOR_LABELS
        from lifecycle import host_snapshot
        from sessions import read_registry
        is_cli_snooze = (action == 'waiting')
        run_warnings=[]
        def snooze_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(snooze_run, project=path)
        def refused(error):
            out={'returncode':2,'stdout':'','stderr':str(error)+'\n','snooze_status':error.status}
            if getattr(error,'comment_id',None) is not None:
                out['comment_id']=error.comment_id
            return out
        if is_cli_snooze:
            try:
                body=wait_snooze.parse_cli_snooze_args(request.get('args',[]))
            except wait_snooze.SnoozeRefusal as error:
                return refused(error)
        else:
            body=request.get('payload')
            if not isinstance(body,dict):
                return refused(wait_snooze.SnoozeRefusal(422,'Snooze request must be a JSON object. Nothing was written.'))
        authority=request.get('authority') if isinstance(request.get('authority'),dict) else {}
        verified_actor = [actor]
        verified_principal = [None]
        def snooze_authority():
            if authority_config is not None or not is_cli_snooze:
                if not verified_web_authority(request,authority_config,CAP_COORDINATE,name):
                    raise wait_snooze.SnoozeRefusal(403,'Verified coordinate authority required in this project. Nothing was written.')
            else:
                import sessions
                ops=configured_operators(root)
                eff_a, eff_p = _ssh_snooze_identity(
                    actor, ops, key_principal, lambda: sessions.owners(path),
                )
                verified_actor[0] = eff_a
                verified_principal[0] = eff_p
        def snooze_effect():
            try:
                now=datetime.now(timezone.utc)
                rows=cached_export_rows(root, path, runner)
                rows=record_json.classify(rows, runner, sorted(RECORD_ANCHOR_LABELS)+['gt:slot'], ['event','gate'])
                rows=host_snapshot(rows, run=runner, project=path)
                state=read_state(authority_config.store) if authority_config is not None else None
                operators=configured_operators(root)
                reg=read_registry(path)
                computed=waits_mod.compute_waits(
                    rows, now=now, project=name, registry=reg, operators=operators,
                    authority_state=state, journal=path,
                )
                req_body=dict(body)
                target_task=req_body.get('task')
                target_ep=req_body.get('episode_id')
                candidates=[w for w in computed['waits']+computed['silent'] if w.get('task')==target_task]
                if is_cli_snooze and not target_ep:
                    if len(candidates)==1:
                        found=candidates[0]
                        req_body['episode_id']=found['episode_id']
                    elif len(candidates)>1:
                        raise wait_snooze.SnoozeRefusal(422,'Multiple open waits exist on %s; pass --episode ID. Nothing was written.'%target_task)
                    else:
                        found=None
                        req_body['episode_id']='missing-episode-id'
                else:
                    found=next((w for w in candidates if w.get('episode_id')==target_ep), None)
                user_id=authority.get('user_id') if isinstance(authority,dict) else None
                is_human_owner=False
                if isinstance(authority,dict) and authority.get('via')=='session' and not authority.get('credential_id') and isinstance(state,dict):
                    members=(state.get('memberships') or {}).get(name) or {}
                    user_rec=(state.get('users') or {}).get(user_id) or {}
                    if members.get(user_id)=='owner' or user_rec.get('superuser'):
                        is_human_owner=True
                eff_actor = verified_actor[0]
                eff_display = eff_actor if is_cli_snooze else (request.get('actor_display') or eff_actor)
                task_comments = next(
                    (r.get('comments') for r in rows if isinstance(r, dict) and str(r.get('id')) == target_task),
                    None,
                )
                def write_comment(tid, text):
                    out=runner(['comments','add',tid,text,'--json'])
                    return wait_snooze.parse_comment_add_id(out)
                result=wait_snooze.apply(
                    req_body, actor=eff_actor, actor_display=eff_display,
                    caller_user_id=user_id, caller_principal=verified_principal[0],
                    wait_record=found, now=now, journal=path,
                    resolver=computed['resolver'], authority_state=state, project=name,
                    is_human_project_owner=is_human_owner, write_comment=write_comment,
                    task_comments=task_comments,
                )
            except wait_snooze.SnoozeRefusal as error:
                return refused(error)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(run_warnings)}
        with held_coordination_lock(path):
            try:
                res=guarded_write(root,request,journal_path(path),snooze_effect,authority_config=authority_config,
                                  require_authority=not is_cli_snooze,runner=runner,identity_check=snooze_authority)
            except wait_snooze.SnoozeRefusal as error:
                return refused(error)
            if isinstance(res,dict) and res.get('returncode')==2 and 'snooze_status' not in res and isinstance(res.get('records_status'),int):
                res=dict(res,snooze_status=res['records_status'])
            return res
    if action=='assignee-followon':
        # The web route's recorded hand-back (kittrial-5bb.343). It runs through the same
        # live-authority boundary every canonical web write uses, and then calls the SAME
        # library function as `coordinator followon`, so the two gates cannot drift apart.
        import followon
        args=request.get('args',[])
        run_warnings=[]
        def followon_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(followon_run, project=path)
        if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
            raise ValueError('Expected one hand-back JSON payload. Nothing was written.')
        try:
            body=record_json.loads(args[0])
        except ValueError:
            raise ValueError('The hand-back payload is not valid JSON; supply one JSON object. '
                             'Nothing was written.') from None
        if not isinstance(body,dict):
            raise ValueError('The hand-back payload must be a JSON object. Nothing was written.')
        capability=required_capability(request)
        if capability is None:
            raise ValueError('This hand-back operation has no endpoint capability binding. '
                             'Nothing was written.')
        def followon_authority():
            if not verified_web_authority(request,authority_config,capability,name):
                raise ValueError('Verified web authority required for this hand-back in this '
                                 'project. Nothing was written.')
        def followon_effect():
            result=followon.apply(body,actor,runner,path,operators=configured_operators(root))
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                    'stderr':warning_text(run_warnings)}
        with held_coordination_lock(path):
            return guarded_write(root,request,journal_path(path),followon_effect,
                                 authority_config=authority_config,require_authority=True,
                                 runner=runner,identity_check=followon_authority)
    if action=='task-file':
        # A file attached to a task, or its withdrawal (kittrial-5bb.370). The web service
        # stored the bytes under .task-files and verified the caller; here, under the project's
        # lock and live authority, task_files.apply reads the task row LIVE, applies the
        # assignee/author rule, writes the reserved history comment and then the host journal
        # entry that alone makes the file attached (the assignee-followon shape).
        import task_files
        from http_authority import server_time
        args=request.get('args',[])
        run_warnings=[]
        def files_run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        runner=NativeRunner(files_run, project=path)
        def refused(error):
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','task_file_status':error.status}
        try:
            if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):
                raise task_files.Refusal(422,'invalid','Expected one task-file JSON payload; nothing was written.')
            try:
                body=record_json.loads(args[0])
            except ValueError:
                raise task_files.Refusal(422,'invalid','The task-file payload is not valid JSON; nothing was written.') from None
            task_files.payload_check(body)
            capability=required_capability(request)
            if capability is None:
                raise task_files.Refusal(403,'forbidden','This task-file operation has no endpoint capability binding; '
                                         'nothing was written.')
            def files_authority():
                if not verified_web_authority(request,authority_config,capability,name):
                    raise task_files.Refusal(403,'forbidden','Verified web authority required for task files in this '
                                             'project; nothing was written.')
            limit=task_files.limits(root,warnings=run_warnings)
            def files_effect():
                status,result=task_files.apply(body,actor,runner,path,server_time,limit=limit)
                result=dict(result,status=status)
                return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n',
                        'stderr':warning_text(run_warnings)}
            with held_coordination_lock(path):
                return guarded_write(root,request,journal_path(path),files_effect,
                                     authority_config=authority_config,require_authority=True,
                                     runner=runner,identity_check=files_authority)
        except task_files.Refusal as error:
            return refused(error)
    if action in ('lifecycle','coordinate','requirement'):
        args=request.get('args',[])
        if not isinstance(args,list) or len(args)!=1 or not isinstance(args[0],str):raise ValueError('Expected one JSON payload')
        payload=record_json.loads(args[0])
        run_warnings=[]
        def run(argv):
            stdout,warnings=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
            if warnings:run_warnings.append(warnings)
            return stdout
        # The canonical lifecycle write compares a fact against the task's LIVE
        # bounded rows rather than a full export (kittrial-5bb.289 item 2).
        runner=NativeRunner(run, project=path, bounded_task_reads=True)
        # Slices 6 and 7 (kittrial-5bb.197): the three rules are read once, from the
        # installation's own file, and an installation that configures nothing reads
        # them all as OFF. A malformed value reads as OFF with a warning, as
        # review_workflow_writes does, rather than failing every lifecycle write.
        switch_warnings=[]
        rules=configured_coordinator_rules(root,warnings=switch_warnings)
        run_warnings.extend(switch_warnings)
        # The registry is read only when a rule that needs it is on, and for the
        # lifecycle write only when `lifecycle_authors` is on: with the rules OFF a
        # malformed `operators` value must not stop `coordinate`, and a damaged
        # registry must not stop the reads or a listed operator's operation
        # (kittrial-5bb.197 review request 01a12894, item 4).
        # kittrial-5bb.297 review item 'operators-everywhere-really' (a): the operator
        # allowlist is passed ALWAYS for the coordinate write's hold check (one
        # operator void that repairs a chain is seen here exactly as the canonical
        # readers see it), not only when a rule is on; the rules still gate what they
        # gated. (c) A malformed value keeps the old tolerance: it reads as nobody
        # WITH a warning, exactly as a malformed rules value does, so a broken
        # setting never refuses a coordinate write that answered 200 before.
        coordinate_operators=None
        try:coordinate_operators=configured_operators(root)
        except ConfigurationUnreadable as error:
            run_warnings.append('deployment operators unreadable, so operator voids are not applied: '
                               +str(error)[:160])
        def lifecycle_effect():
            if action=='lifecycle':
                lifecycle_operators=configured_operators(root)
                diagnostic_context={}
                if isinstance(payload,dict) and payload.get('dimension')=='release-query':
                    from lifecycle_audit import read_operator_history
                    diagnostic_context['operator_history']=read_operator_history(root,lifecycle_operators)
                result=apply_native(payload,actor,runner,
                                    operators=lifecycle_operators,journal=path,
                                    lifecycle_authors=rules['lifecycle_authors'],
                                    independent_approval=rules['independent_approval'],
                                    owners=owner_loader(path,'lifecycle_authors'),**diagnostic_context)
            elif action=='coordinate':
                from coordination import apply_native as coordinate
                def create_assignment(args):
                    import assignee_names
                    _guard_claiming_on_assignment(root,path,actor,authority_config,request,args)
                    try:
                        resolved,note=_resolved_bd_assignee(root,path,authority_config,args)
                    except assignee_names.NameRefusal as error:
                        raise ValueError('Invalid child assignee: '+str(error)) from None
                    if note:run_warnings.append(note)
                    return resolved
                result=coordinate(payload,actor,runner,path,operators=coordinate_operators,
                                  coordinator_writes=rules['coordinator_writes'],
                                  independent_approval=rules['independent_approval'],
                                  owners=owner_loader(path,'coordinator_writes'),
                                  review_writes=configured_review_writes(root,warnings=switch_warnings),
                                  create_assignment=create_assignment)
            else:
                from requirement_records import apply_native as requirement_apply
                result=requirement_apply(payload,actor,runner,path)
            return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(run_warnings)}
        # kittrial-5bb.297 review item 'rc2-scope-and-test-order': ONLY the coordinate
        # merge-acquire refusal answers rc 2 (the answer shape the web merge-slot
        # route returns). Every other CoordinatorRuleRefusal - a lifecycle write's
        # rule refusal included - keeps raising exactly as before: no contract
        # change beyond the one the item asked for.
        from review_workflow import MergeHoldRefusal
        try:
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                return guarded_write(root,request,journal_path(path),lifecycle_effect,
                                   authority_config=authority_config,
                                   require_authority=require_authority,runner=runner)
        except MergeHoldRefusal as error:
            return {'returncode':2,'stdout':'','stderr':str(error)+'\n','refused':'coordinator-rule'}
    if action == 'feedback':
        from feedback import execute as feedback_execute
        args=request.get('args',[])
        if not isinstance(args,list) or any(not isinstance(x,str) or '\0' in x for x in args):
            raise ValueError('Expected argument list')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=feedback_execute(path/'.feedback.jsonl',actor,args,request.get('attachments',{}))
        answer={'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':''}
        return answer if args[:1]==['list'] or result.get('reconciled') is True else stamp_write(answer)
    if action=='view':
        target=request.get('path','CURRENT.md')
        viewroot=(path/'views').resolve();view=(viewroot/target).resolve()
        if not view.is_relative_to(viewroot) or view.suffix not in ('.md','.jsonl'):raise ValueError('Invalid view path')
        from admin import read_regular_text
        return {'returncode':0,'stdout':read_regular_text(view),'stderr':''}
    if action=='refresh':
        with (path/'.refresh.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            p=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','export','--all'],env=native.bd_env(environment(root)),capture_output=True,text=True,encoding='utf-8',timeout=120)
            if p.returncode:return {'returncode':p.returncode,'stdout':p.stdout,'stderr':p.stderr}
            rows=record_json.loads_rows(p.stdout)
            from reserved_comments import RECORD_ANCHOR_LABELS
            def refresh_run(argv):
                stdout,warning=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
                if warning:refresh_warnings.append(warning)
                return stdout
            refresh_warnings=[]
            rows=record_json.classify(rows,refresh_run,sorted(RECORD_ANCHOR_LABELS)+['gt:slot'], ['event','gate'])
            from lifecycle import host_snapshot
            rows=host_snapshot(rows, run=refresh_run, project=path)
            return {'returncode':0,'stdout':json.dumps(render(rows,path/'views',configured_operators(root),configured_verifiers(root)))+'\n','stderr':p.stderr+''.join(refresh_warnings)}
    if action!='bd':raise ValueError('Unknown action')
    args=request.get('args',[])
    if not isinstance(args,list) or not args or any(not isinstance(a,str) or '\0' in a for a in args):raise ValueError('Expected argument list')
    if args[0] not in ALLOWED:
        # Refused as always - only the ANSWER changed (kittrial-5bb.283): the old one pointed a
        # worker at the installation operator's own host tool and gave it no commands at all.
        outside_contributor_interface(args[0])
    if args[:2]==['comments','list']:
        # The native tool answers this with its whole usage text (kittrial-5bb.97).
        raise ValueError('There is no `comments list`. Use `comments TASK` to list the comments of a task, and '
                         '`comments add TASK ...` to add one.')
    # Identity/connection/file flags in every pflag spelling (short, joined,
    # =value, boolean cluster) are operator-only. Shorthand knowledge is
    # per-command, so -a is --assignee on list/ready/search/count/create/update
    # but --author on `comments add`, -f is --force on close but --file on
    # comments/create, and an unknown shorthand fails closed so `-rC`/`-uC`
    # cannot switch project. `--` ends flag parsing, as in bd itself, so a body
    # operand after it is not a flag.
    if operator_only_in_args(args) is not None:raise ValueError('Connection/identity/file configuration flags are operator-only')
    # The reserved coordination/requirement label namespaces are written only
    # by coordination.py and requirement_records.py through their internal run
    # paths; the raw contributor bd path must not plant request:/
    # request-content: labels or the controlled requirement type/state labels,
    # nor reach them by inheriting them from a labelled parent or by replacing
    # the labels of an existing holder (checked under the lock below, before
    # the native write).
    label=reserved_label_in_args(args)
    if label==MERGE_SLOT_LABEL:raise ValueError('The label %s marks the merge slot of a project and is reserved: it is not added, removed or replaced on any task. Only `coordinate` writes it (merge-create restores it on a damaged slot).'%label)
    if label is not None:raise ValueError('Reserved coordination/requirement labels are operator-only; use the coordination request workflow (coordination.py) or the requirement command (requirement_records.py draft|revise); `open-item:` labels belong to open item records, which no command writes yet')
    attachments=request.get('attachments',{})
    _validate_bd_attachments(args,attachments)
    bad_value_attachment=attachment_value_refusal(args,attachments)
    if bad_value_attachment is not None:
        raise ValueError('Refusing %s: %s. Nothing was written.'%(args[0],bad_value_attachment))
    # bd 1.2.2 accepts the undocumented `create --label` alias of --labels, so a
    # table built only from --help missed a whole label-writing spelling. Every
    # accepted alias is now in the table above; an unresolvable create/update
    # flag could still be another hidden/deprecated alias (or a value-taking
    # flag the scan would misread), so it fails closed here rather than being
    # assumed harmless.
    unrecognized=unresolved_bd_flags(args,attachments)
    if unrecognized:raise ValueError('Refusing create/update with unrecognized flag(s) %s: the reserved coordination/requirement label namespace cannot be verified, so no native write was attempted. Pass only documented bd 1.2.2 flags.'%(', '.join(str(token) for token in unrecognized),))
    # Positional dep/comment IDs are fine; file inputs must be transported explicitly.
    # Command-aware: `-f` is --file on comments/create but --force on close, so a
    # legitimate force-close is no longer refused as a raw server path.
    if raw_file_flag_in_args(args) is not None:raise ValueError('Use client attachment transport; raw server file paths are not accepted')
    # Raw comments add bodies (positional and transported file inputs) must not
    # carry forged machine-record prefixes: those records require their
    # dedicated structured operations with chain/ownership validation.
    # Checked before any temp file or native mutation; rejected writes leave
    # no native record. Actor/task context binds supported records to the
    # actual request target; unresolvable targets fail closed.
    check_raw_request(args, attachments,
                      actor=actor, task=comment_target(args))
    if _description_over_limit(args,attachments):raise ValueError(DESCRIPTION_TOO_LONG)
    if _notes_over_limit(args,attachments):raise ValueError(NOTES_TOO_LONG)
    with tempfile.TemporaryDirectory(prefix='request-',dir=root) as tmp:
        final=_expand_bd_argv(args,attachments,tmp)

        def _run_bd_guards(argv_in):
            # Refuse assignment on an assigned-mode project before reading the
            # destination roster. Both checks see the same parsed flag spellings.
            _guard_claiming_on_assignment(
                root,path,actor,authority_config,request,argv_in,
                key_projects=key_projects,key_principal=key_principal,
            )
            # First the rows the write names (an existing id given to create, a write that names
            # none, the merge slot); then the guards that read what those rows carry.
            from review_workflow import listed_operator_actor, operator_owners
            try:
                lifecycle_operators=configured_operators(root)
            except (ConfigurationUnreadable,OSError) as error:
                if configuration_fault(root,error):
                    _resolved_bd_assignee(root,path,authority_config,argv_in)
                raise
            lifecycle_guard=args[0] in ('create','update','dep','close','reopen') and not listed_operator_actor(
                actor, lifecycle_operators)
            def bound_raw_exemption():
                try:
                    return listed_operator_actor(actor,lifecycle_operators,operator_owners(path))
                except (ValueError,OSError):
                    return False
            try:
                named=_guard_named_rows(root,path,name,args,request.get('attachments',{}),actor,strict=lifecycle_guard)
            except raw_lifecycle.Refusal:
                if not bound_raw_exemption():raise
                lifecycle_guard=False
                named=_guard_named_rows(root,path,name,args,request.get('attachments',{}),actor,strict=False)
            if lifecycle_guard:
                resolved_request=write_targets(args,request.get('attachments',{}))
                resolved_tokens=resolved_request['targets'] if resolved_request is not None else None
                def lifecycle_rows(tokens):
                    if tokens==resolved_tokens and isinstance(named,list):return named
                    rows,problem=_resolve_rows(root,path,actor,tokens,strict=True)
                    if problem:raw_lifecycle.refuse('the affected tasks could not be read completely')
                    return rows
                try:
                    raw_lifecycle.guard(args,request.get('attachments',{}),lifecycle_rows)
                except raw_lifecycle.Refusal:
                    if not bound_raw_exemption():raise
            anchor_rows={}
            _guard_record_anchor_status(root,path,args,actor,rows_read=anchor_rows)
            _guard_record_anchor_title(root,path,args,actor,named)
            denied=_guard_attested_decision(root,path,name,args,actor,authority_config,rows=anchor_rows or None)
            if denied is not None:return denied,None,argv_in,None,()
            inh_labels=_guard_reserved_labels(root,path,args,actor,attachments=attachments)
            fin_argv,assign_note=_resolved_bd_assignee(root,path,authority_config,argv_in)
            resolved_ids = tuple(dict.fromkeys(
                row['id'] for row in (named or ()) if isinstance(row, dict) and isinstance(row.get('id'), str)
            ))
            return None,inh_labels,fin_argv,assign_note,resolved_ids

        def _make_bd_runner():
            def bd_dispatch(argv):
                p=subprocess.run([str(root/'bin/bd'),'--directory',str(path),'--sandbox','--actor',actor,*argv],env=native.bd_env(environment(root)),capture_output=True,text=True,encoding='utf-8',timeout=120)
                refused=bd_refusals.refusal(p.returncode,p.stdout,p.stderr)
                if refused is not None:return bd_refusals.envelope(*refused)
                stdout=p.stdout
                if argv and argv[0]=='ready' and p.returncode==0 and stdout.lstrip()[:1] in ('[','{'):
                    try:
                        rows=record_json.loads(stdout)
                    except ValueError:
                        rows=None
                    if isinstance(rows,list):
                        from work import drop_internal_from_ready
                        rows=drop_internal_from_ready(rows)
                        from claiming import mode as claiming_mode
                        if claiming_mode(path)=='assigned':
                            rows=[]
                        stdout=json.dumps(rows)+'\n'
                    elif isinstance(rows,dict) and isinstance(rows.get('items'),list):
                        from work import drop_internal_from_ready
                        rows=dict(rows);rows['items']=drop_internal_from_ready(rows['items'])
                        from claiming import mode as claiming_mode
                        if claiming_mode(path)=='assigned':
                            rows['items']=[]
                        stdout=json.dumps(rows)+'\n'
                return {'returncode':p.returncode,'stdout':stdout,'stderr':p.stderr}
            return NativeRunner(bd_dispatch, project=path)

        # R5-07 / R7 / R7a: run refusal guards under area lock FIRST. If the write can add
        # 'security' (explicit add/set-labels, create --labels, or create --parent inherited),
        # RELEASE area lock, resolve dispatch link context & activation sequentially (ZERO
        # nested program lock under area write lock; export/link errors refuse BEFORE the
        # native bd write!), then re-acquire area lock, REVALIDATE guards, and execute + latch.
        import dispatch_board
        import dispatch_pairing
        bd_lock_shared = coordination_lock_shared(request,'bd',args)
        needs_sec_latch = False
        inherited_sec = False
        dctx_bd = None
        activation_bd = None

        _BD_KNOWN_DEP_TYPES = frozenset((
            'approved-by', 'assigned-to', 'attests', 'authored-by', 'blocked-by',
            'blocks', 'caused-by', 'conditional-blocks', 'delegated-from', 'depends-on',
            'discovered-from', 'duplicates', 'parent-child', 'related', 'relates-to',
            'replies-to', 'supersedes', 'tracks', 'until', 'validates', 'waits-for',
        ))

        def _bd_parent_id(argv_tokens):
            """G06(a) / G1 / M-1: Parse --parent AND --deps parent-child: via pflag-faithful
            reserved_comments.bd_flag_values (_bd_scan) and reserved_comments.parse_pflag_labels.

            Refuses repeated parents across --parent and --deps parent-child:, empty parent values,
            or any unresolvable/malformed --deps entry fail-closed (status 422).
            """
            import reserved_comments as _rc_par
            if not argv_tokens or argv_tokens[0] != 'create':
                return None
            flags = _rc_par.bd_flag_values(list(argv_tokens), attachments=attachments)
            parents = []
            for fname, val in flags:
                if fname == '--parent':
                    if not isinstance(val, str) or not val.strip():
                        raise dispatch_pairing.PairingRefusal(
                            'Refused: --parent flag requires a non-empty task ID.',
                            status=422, code='invalid_field',
                        )
                    parents.append(val.strip())
                elif fname == '--deps':
                    if not isinstance(val, str):
                        raise dispatch_pairing.PairingRefusal(
                            'Refused: --deps flag requires a resolvable string value.',
                            status=422, code='invalid_field',
                        )
                    try:
                        entries = _rc_par.parse_pflag_labels(val)
                    except ValueError as err:
                        raise dispatch_pairing.PairingRefusal(
                            'Refused: unparseable --deps value (%s).' % err,
                            status=422, code='invalid_field',
                        ) from None
                    for entry in entries:
                        if not entry:
                            raise dispatch_pairing.PairingRefusal(
                                'Refused: empty --deps entry cannot be resolved on bd create.',
                                status=422, code='invalid_field',
                            )
                        if entry.startswith('external:'):
                            ext_parts = [p.strip() for p in entry.split(':')]
                            if len(ext_parts) < 3 or any(not p for p in ext_parts[:3]):
                                raise dispatch_pairing.PairingRefusal(
                                    'Refused: unresolvable external --deps entry %r on bd create.' % (entry,),
                                    status=422, code='invalid_field',
                                )
                            continue
                        if ':' in entry:
                            raw_type, _, raw_target = entry.partition(':')
                            dep_type = raw_type.strip()
                            dep_target = raw_target.strip()
                            if not dep_type or not dep_target or dep_type not in _BD_KNOWN_DEP_TYPES:
                                raise dispatch_pairing.PairingRefusal(
                                    'Refused: unresolvable --deps entry %r on bd create.' % (entry,),
                                    status=422, code='invalid_field',
                                )
                            if dep_type == 'parent-child':
                                if ':' in dep_target or any(ch.isspace() for ch in dep_target):
                                    raise dispatch_pairing.PairingRefusal(
                                        'Refused: unresolvable --deps parent-child target %r on bd create.' % (entry,),
                                        status=422, code='invalid_field',
                                    )
                                parents.append(dep_target)
                            elif dep_target.startswith('external:'):
                                ext_parts = [p.strip() for p in dep_target.split(':')]
                                if len(ext_parts) < 3 or any(not p for p in ext_parts[:3]):
                                    raise dispatch_pairing.PairingRefusal(
                                        'Refused: unresolvable external --deps target %r on bd create.' % (entry,),
                                        status=422, code='invalid_field',
                                    )
                            elif ':' in dep_target or any(ch.isspace() for ch in dep_target):
                                raise dispatch_pairing.PairingRefusal(
                                    'Refused: unresolvable --deps target %r on bd create.' % (entry,),
                                    status=422, code='invalid_field',
                                )
                        else:
                            if any(ch.isspace() for ch in entry):
                                raise dispatch_pairing.PairingRefusal(
                                    'Refused: unresolvable --deps entry %r on bd create.' % (entry,),
                                    status=422, code='invalid_field',
                                )
            if len(parents) > 1:
                raise dispatch_pairing.PairingRefusal(
                    'Refused: multiple parent specifications across --parent and --deps parent-child are ambiguous and not allowed on bd create.',
                    status=422, code='invalid_field',
                )
            if not parents:
                return None
            return parents[0]

        def _canonical_parent_id(raw_parent_tid, area_snap_cur=None, *, fail_closed=False):
            """G06(a) / G1: Canonicalize an abbreviated --parent token via _native_labels; fail closed (503) when required."""
            if not raw_parent_tid or not isinstance(raw_parent_tid, str):
                return None
            if isinstance(area_snap_cur, dict) and raw_parent_tid in (area_snap_cur.get('sticky_security') or {}):
                return raw_parent_tid
            try:
                canon_p, _ = _native_labels(root, path, actor, raw_parent_tid)
                if isinstance(canon_p, str) and canon_p.strip():
                    return canon_p.strip()
                raise ValueError('empty canonical parent id returned')
            except Exception as err:
                if fail_closed:
                    raise dispatch_pairing.PairingRefusal(
                        'Pairing refused: cannot resolve --parent %r on active dispatch board (%s).'
                        % (raw_parent_tid, err),
                        status=503, code='parent_unresolvable',
                    ) from None
                return None

        def _parent_has_sticky_entry(parent_tid, area_snap_cur):
            """Phase-1 conservative trigger: enter Phase 2/3 if parent has ANY sticky_security entry (even cleared:True)
            so Phase 3 can evaluate parent security through is_task_security(..., decision=dec_now) under R12 (G06(b))."""
            if not parent_tid or not isinstance(area_snap_cur, dict):
                return False
            st_p = (area_snap_cur.get('sticky_security') or {}).get(parent_tid)
            return isinstance(st_p, dict) and (st_p.get('security') is True or st_p.get('cleared') is True)

        def _is_sec_active(act_obj):
            if act_obj is None:
                return False
            if hasattr(act_obj, 'active'):
                return bool(act_obj.active)
            if isinstance(act_obj, dict):
                return bool(act_obj.get('active'))
            return False

        def _run_guarded_bd(checked_argv, assign_note, *, sec_ctx=None, sec_act=None, sec_inherited=False,
                            sec_target_ids=(), pre_bd_hook=None, pre_bd_release=None, require_auth_lock=False,
                            ssh_auth_lock_path=None, post_state=None):
            runner=_make_bd_runner()
            def bd_effect():
                import contextlib as _cl_eff
                import http_authority as _ha_eff
                import reserved_comments as _rc_eff
                eff_act = sec_act
                eff_inherited = sec_inherited
                pending_key = None
                pre_latched_ids = set()
                # C02 / G07: On SSH/host (authority_config is None), hold authority SH lock across
                # _phase3_revalidate AND the pre-latch snapshot write, releasing BOTH before native bd!
                with _cl_eff.ExitStack() as _pre_auth_stack:
                    if authority_config is None and ssh_auth_lock_path is not None:
                        _pre_auth_stack.enter_context(_ha_eff.file_lock(ssh_auth_lock_path, shared=True))
                    if callable(pre_bd_hook):
                        eff_act, eff_inherited = pre_bd_hook()
                    sec_active = _is_sec_active(eff_act)
                    need_latch_now = bool(
                        eff_inherited
                        or (checked_argv and checked_argv[0] in ('create', 'update')
                            and _rc_eff.bd_adds_security_label(checked_argv, attachments=attachments))
                    )
                    if sec_ctx is not None and sec_active and need_latch_now:
                        area_store_eff = sec_ctx['area_store']
                        if checked_argv and checked_argv[0] == 'update':
                            # D04 / C05 / R7: Use resolved canonical task IDs for EVERY affected task BEFORE
                            # executing native bd update and commit them ATOMICALLY via latch_sticky_security_batch!
                            upd_tids = list(dict.fromkeys(t for t in (sec_target_ids or ()) if isinstance(t, str) and t.strip()))
                            if not upd_tids:
                                wt_u = write_targets(args, attachments)
                                if isinstance(wt_u, dict) and wt_u.get('targets'):
                                    rows_u, prob_u = _resolve_rows(root, path, actor, wt_u['targets'], strict=True)
                                    if prob_u or not rows_u:
                                        raise dispatch_pairing.PairingRefusal(
                                            'Pre-effect sticky_security latch failed: could not resolve update targets (%s)'
                                            % (prob_u or 'no targets'),
                                            status=503, code='latch_failed',
                                        )
                                    upd_tids = list(dict.fromkeys(r['id'] for r in rows_u if isinstance(r, dict) and isinstance(r.get('id'), str)))
                            if not upd_tids:
                                raise dispatch_pairing.PairingRefusal(
                                    'Pre-effect sticky_security latch failed: no canonical update target IDs resolved for %s' % name,
                                    status=503, code='latch_failed',
                                )
                            try:
                                dispatch_board.latch_sticky_security_batch(area_store_eff, upd_tids, caller=actor, source='label')
                            except dispatch_pairing.PairingRefusal:
                                raise
                            except Exception as err:
                                raise dispatch_pairing.PairingRefusal(
                                    'Pre-effect sticky_security latch failed for %s: %s' % (', '.join(upd_tids), err),
                                    status=503, code='latch_failed',
                                ) from None
                            pre_latched_ids.update(upd_tids)
                        elif checked_argv and checked_argv[0] == 'create':
                            # D12 / C05 / R7: deterministic pending key from operation_id when supplied (recoverable on retry!)
                            req_op_id = request.get('operation_id') if isinstance(request, dict) else None
                            if isinstance(req_op_id, str) and req_op_id.strip():
                                pending_key = 'create-op-' + req_op_id.strip()
                            else:
                                import secrets as _sec_mod
                                pending_key = 'create-' + _sec_mod.token_hex(8)
                            try:
                                dispatch_board.record_pending_security_latch(
                                    area_store_eff, pending_key, caller=actor,
                                    parent=_bd_parent_id(checked_argv), source='label',
                                )
                            except dispatch_pairing.PairingRefusal:
                                raise
                            except Exception as err:
                                raise dispatch_pairing.PairingRefusal(
                                    'Pre-effect pending sticky_security latch failed for %s: %s' % (name, err),
                                    status=503, code='latch_failed',
                                ) from None
                # B6: Never hold interface_lock(SH) or SSH authority SH across native bd execution!
                if callable(pre_bd_release):
                    pre_bd_release()
                answer=runner(checked_argv)
                if isinstance(post_state, dict):
                    post_state['ran_native'] = True
                    post_state['native_returncode'] = (answer.get('returncode') if isinstance(answer, dict) else None)
                    post_state['native_refused'] = (answer.get('refused') if isinstance(answer, dict) else None)
                    post_state['native_stdout'] = (answer.get('stdout') if isinstance(answer, dict) else '')
                    post_state['need_latch_now'] = need_latch_now
                    post_state['pre_sec_active'] = sec_active
                    post_state['eff_inherited'] = eff_inherited
                    post_state['pending_key'] = pending_key
                    post_state['pre_latched_ids'] = set(pre_latched_ids)
                    post_state['checked_argv'] = checked_argv
                if assign_note and isinstance(answer,dict):
                    answer=dict(answer)
                    answer['stderr']=(answer.get('stderr') or '')+assign_note+'\n'
                return answer
            return guarded_write(root,request,journal_path(path),bd_effect,
                                 authority_config=authority_config,
                                 require_authority=require_authority,
                                 require_authority_lock=require_auth_lock,
                                 runner=runner)

        canon_parent_p1 = None
        parent_unresolved_p1 = False
        if final and final[0] == 'create':
            # R15-S1: Refuse any contributor `create` whose `--dry-run` reads true (pflag bool rules)
            # fail-closed BEFORE any lock, journal reservation, pending key write, or native bd call.
            if dispatch_board._argv_is_create_dry_run(final):
                raise dispatch_pairing.PairingRefusal(
                    'Refusing bd create with --dry-run: --dry-run create is not supported on the contributor interface. Nothing was written.',
                    status=422, code='invalid_field',
                )
            # M-1: Fail closed (422) on ambiguous parents or unresolvable --deps before guards/bd show.
            _bd_parent_id(final)
        with held_coordination_lock(path,shared=bd_lock_shared):
            denied,inherited_labels,final_checked,assignment_note,resolved_tids=_run_bd_guards(final)
            if denied is not None:return denied
            inherited_sec = 'security' in {str(lbl).strip().lower() for lbl in (inherited_labels or ())}
            if final_checked and final_checked[0] == 'create':
                p_tid = _bd_parent_id(final_checked)
                if p_tid and not inherited_sec:
                    a_st_p1 = dispatch_board.HostDispatchStore(path, name)
                    has_local_p1 = a_st_p1.exists()
                    # R11-03: Check activation candidates (local store OR sibling program board OR program_ever),
                    # not only local-store presence, so program-board-only unresolved parents reach Phase 2/3!
                    if has_local_p1 or _area_may_have_board(root, path, name) or dispatch_board.read_program_ever_history(path, name):
                        snap_p1 = a_st_p1.read_raw() if has_local_p1 else None
                        canon_parent_p1 = _canonical_parent_id(p_tid, snap_p1, fail_closed=False)
                        if canon_parent_p1 is None:
                            parent_unresolved_p1 = True
                        else:
                            inherited_sec = _parent_has_sticky_entry(canon_parent_p1, snap_p1)
            import reserved_comments
            needs_sec_latch = bool(
                final_checked and final_checked[0] in ('create','update')
                and (reserved_comments.bd_adds_security_label(final_checked, attachments=attachments)
                     or inherited_sec or parent_unresolved_p1)
            )
            if not needs_sec_latch:
                return _run_guarded_bd(final_checked, assignment_note)

        # Phase 2 (area lock RELEASED): sequential locks only under interface_lock(SH) — resolve link context & activation BEFORE native write!
        import contextlib as _cl_bd
        import interface_lock as _il_bd
        with _il_bd.held(root, shared=True):
            dctx_bd = _resolve_dispatch_context(
                root, path, name, actor, authority_config=authority_config,
                authority_state=authority_state, key_projects=key_projects,
                key_principal=key_principal,
                project_path=lambda other: project_dir(root, other),
                area_lock_held=False, request=request,
                lock_timeout=_il_bd.TIMEOUT,
            )
            dec_pre_bd = dctx_bd['decision']
            area_board_pre = dec_pre_bd.evidence.area_board
            prog_store_pre = dctx_bd.get('program_store')
            prog_board_pre = dec_pre_bd.evidence.program_board
            unlink_board_pre = dec_pre_bd.evidence.unlink_program_board
            owners_pre_bd = dctx_bd.get('owners')
            area_ref_ver_pre = dctx_bd.get('area_ref_version')
            prog_ref_ver_pre = dctx_bd.get('program_ref_version')
            activation_bd = dispatch_pairing.evaluate_board_activation(decision=dec_pre_bd, item_label=name)

        # Phase 3 (re-acquire interface_lock(SH) -> project(EX) -> authority lock, REVALIDATE ALL dependencies,
        # write pre-latch, release interface_lock(SH) BEFORE native bd execution!)
        _store_p3_top, _lock_p3_top = _resolve_ssh_authority_lock_and_store(root, authority_config)
        with _cl_bd.ExitStack() as _p3_if_stack:
            _p3_if_stack.enter_context(_il_bd.held(root, shared=True))
            with _call_held_coordination_lock(path, shared=bd_lock_shared, timeout=_il_bd.TIMEOUT):
                denied,inherited_labels,final_checked,assignment_note,resolved_tids=_run_bd_guards(final)
                if denied is not None:return denied

                def _phase3_revalidate():
                    import dispatch_authority as _da_p3
                    import http_authority as _ha_p3
                    from read_cache import cached_export_rows as _p3_cached_export_rows
                    import reference_records as _rr_p3

                    if dctx_bd.get('discovery') == 'proven_unpaired':
                        if _area_may_have_board(root, path, name) or dispatch_board.read_program_ever_history(path, name):
                            raise dispatch_pairing.PairingRefusal(
                                'Dispatch board state changed between lock phases for %s; retry the operation.' % name,
                                status=409, code='concurrent_state_change',
                            )
                        inh_u = 'security' in {str(lbl).strip().lower() for lbl in (inherited_labels or ())}
                        return activation_bd, inh_u

                    area_board_now = dctx_bd['area_store'].read_raw() if dctx_bd['area_store'].exists() else None
                    prog_board_now = (prog_store_pre.read_raw()
                                      if (prog_store_pre is not None and prog_store_pre.exists())
                                      else None)
                    # D12: Re-read unlink_program_board fresh from disk (never reuse Phase-2 snapshot!)
                    unlink_board_now = None
                    if prog_board_now is None and isinstance(area_board_now, dict):
                        unl_p3 = area_board_now.get('unlinked')
                        if isinstance(unl_p3, dict) and unl_p3.get('kind') == 'dispatch-unlink-v1' and isinstance(unl_p3.get('program'), str):
                            try:
                                up_p3_dir = project_dir(root, unl_p3['program'])
                                up_p3_st = dispatch_board.HostDispatchStore(up_p3_dir, unl_p3['program'])
                                unlink_board_now = up_p3_st.read_raw() if up_p3_st.exists() else None
                            except Exception as err:
                                raise dispatch_pairing.PairingRefusal(
                                    'Unlinked program board unreadable in Phase 3 for %s (%s).' % (name, err),
                                    status=503, code='corrupt_board',
                                ) from None
                    # D12: Re-read owners fresh from disk (never reuse Phase-2 owners!)
                    owners_now = None
                    try:
                        from sessions import owners as _so_p3
                        owners_now = _so_p3(path)
                    except (ValueError, OSError) as err:
                        if key_principal is not None:
                            raise dispatch_pairing.PairingRefusal(
                                'Session owners map unreadable in Phase 3 for %s (%s).' % (name, err),
                                status=503, code='owners_unreadable',
                            ) from None
                        owners_now = None
                    ops_now = configured_operators(root)
                    web_ops_now = _da_p3.configured_web_operators(root, strict=False)
                    # B7 / Q7 / C02: Read authority_state via _resolve_ssh_authority_lock_and_store under held authority lock
                    # (web already holds EX via require_authority_lock=True or SH on replay; SSH/host holds SH via _pre_auth_stack).
                    auth_now = dctx_bd.get('authority_state')
                    store_p3, lock_p3 = _store_p3_top, _lock_p3_top
                    if store_p3 is not None:
                        try:
                            store_p3_present = store_p3.exists() or store_p3.is_symlink()
                        except OSError as err:
                            raise dispatch_pairing.PairingRefusal(
                                'Dispatch authority state path unreadable in Phase 3 for %s (%s).' % (name, err),
                                status=503, code='authority_unreadable',
                            ) from None
                        if authority_config is not None or store_p3_present:
                            try:
                                auth_now = _ha_p3.read_state(store_p3)
                            except Exception as err:
                                raise dispatch_pairing.PairingRefusal(
                                    'Dispatch authority state unreadable in Phase 3 for %s (%s).' % (name, err),
                                    status=503, code='authority_unreadable',
                                ) from None
                    # D12: Re-read BOTH area AND program references under held interface_lock(SH) (zero nested project locks!)
                    area_refs_now = dctx_bd.get('area_ref_items')
                    if (path / '.beads' / 'metadata.json').is_file():
                        try:
                            def _run_area_p3(argv_p3):
                                so_p3, _ = native.split(native.run(native.argv(root, path, actor, argv_p3), environment(root)))
                                return so_p3
                            arows_p3 = _p3_cached_export_rows(root, path, _run_area_p3, name)
                            area_refs_now = _rr_p3.links(arows_p3, ops_now).get('items') or []
                        except Exception as err:
                            raise dispatch_pairing.PairingRefusal(
                                'Area link references unreadable in Phase 3 for %s (%s).' % (name, err),
                                status=503, code='link_unreadable',
                            ) from None
                    area_ref_ver_now = _ref_items_version(area_refs_now)
                    prog_refs_now_cache = {}
                    def _prog_ref_loader_p3(pn):
                        try:
                            pp_p3 = project_dir(root, pn)
                        except ValueError as err:
                            raise dispatch_pairing.PairingRefusal(
                                'Invalid program reference %r in Phase 3 for %s (%s).' % (pn, name, err),
                                status=409, code='non_live_link',
                            ) from None
                        if not (pp_p3 / '.beads' / 'metadata.json').is_file():
                            prog_refs_now_cache[pn] = []
                            return []
                        try:
                            def _run_prog_p3(argv_pp):
                                so_pp, _ = native.split(native.run(native.argv(root, pp_p3, actor, argv_pp), environment(root)))
                                return so_pp
                            prows_p3 = _p3_cached_export_rows(root, pp_p3, _run_prog_p3, pn)
                            pitems_p3 = _rr_p3.links(prows_p3, ops_now).get('items') or []
                            prog_refs_now_cache[pn] = pitems_p3
                            return pitems_p3
                        except Exception as err:
                            raise dispatch_pairing.PairingRefusal(
                                'Program link references unreadable in Phase 3 for %s (%s).' % (pn, err),
                                status=503, code='link_unreadable',
                            ) from None
                    link_now = dispatch_board.resolve_program_link(
                        name,
                        area_ref_items=area_refs_now,
                        program_ref_loader=_prog_ref_loader_p3,
                        authority_state=auth_now,
                    )
                    prog_id_now = link_now.get('program')
                    prog_ref_ver_now = (_ref_items_version(prog_refs_now_cache.get(prog_id_now))
                                        if (prog_id_now and prog_id_now in prog_refs_now_cache) else None)
                    ev_now = _da_p3.LinkEvidence(
                        discovery=dctx_bd.get('discovery') or 'active_candidate',
                        area_board=area_board_now,
                        program_board=prog_board_now,
                        unlink_program_board=unlink_board_now,
                        linked_program=prog_id_now,
                        link_state=link_now.get('link_state'),
                        link_accepted_at=link_now.get('link_accepted_at'),
                        program_ref_count=link_now.get('program_ref_count'),
                        program_ever_history=dispatch_board.read_program_ever_history(path, name) or bool(dctx_bd.get('program_ever')),
                        corrupt_reason=dctx_bd.get('corrupt_reason'),
                        area_ref_version=area_ref_ver_now,
                        program_ref_version=prog_ref_ver_now,
                    )
                    dec_now = _da_p3.decide_authority(
                        backend='canonical',
                        principal_evidence={
                            'actor': actor, 'authority_config': authority_config, 'request': request,
                            'via_ssh': None, 'key_projects': key_projects, 'key_principal': key_principal,
                        },
                        area_project=name,
                        target_project=name,
                        target_scope='area',
                        evidence=ev_now,
                        authority_state=auth_now,
                        operators=ops_now,
                        web_operators=web_ops_now,
                        owners=owners_now,
                    )
                    pre_rev = area_board_pre.get('revision') if isinstance(area_board_pre, dict) else None
                    now_rev = area_board_now.get('revision') if isinstance(area_board_now, dict) else None
                    pre_prog_rev = prog_board_pre.get('revision') if isinstance(prog_board_pre, dict) else None
                    now_prog_rev = prog_board_now.get('revision') if isinstance(prog_board_now, dict) else None
                    pre_unl_rev = unlink_board_pre.get('revision') if isinstance(unlink_board_pre, dict) else None
                    now_unl_rev = unlink_board_now.get('revision') if isinstance(unlink_board_now, dict) else None
                    if ((area_board_pre is None) != (area_board_now is None) or pre_rev != now_rev
                            or (prog_board_pre is None) != (prog_board_now is None) or pre_prog_rev != now_prog_rev
                            or (unlink_board_pre is None) != (unlink_board_now is None) or pre_unl_rev != now_unl_rev
                            or owners_pre_bd != owners_now
                            or area_ref_ver_pre != area_ref_ver_now
                            or prog_ref_ver_pre != prog_ref_ver_now
                            or link_now.get('link_state') != dctx_bd.get('link_state')
                            or prog_id_now != dctx_bd.get('program')
                            or link_now.get('program_ref_count') != dctx_bd.get('program_ref_count')
                            or dec_now.r3_state != dec_pre_bd.r3_state
                            or dec_now.activation != dec_pre_bd.activation):
                        raise dispatch_pairing.PairingRefusal(
                            'Dispatch board state changed between lock phases for %s; retry the operation.' % name,
                            status=409, code='concurrent_state_change',
                        )
                    activation_now = dispatch_pairing.evaluate_board_activation(decision=dec_now, item_label=name)
                    if activation_now != activation_bd:
                        raise dispatch_pairing.PairingRefusal(
                            'Dispatch board state changed between lock phases for %s; retry the operation.' % name,
                            status=409, code='concurrent_state_change',
                        )
                    dctx_bd['decision'] = dec_now
                    inh_now = 'security' in {str(lbl).strip().lower() for lbl in (inherited_labels or ())}
                    if not inh_now and final_checked and final_checked[0] == 'create':
                        p_raw_now = _bd_parent_id(final_checked)
                        if p_raw_now:
                            p_canon_now = canon_parent_p1 or _canonical_parent_id(
                                p_raw_now, area_board_now, fail_closed=_is_sec_active(activation_now),
                            )
                            if p_canon_now:
                                # G06(a)/(b) / G1: Evaluate parent security through is_task_security(..., decision=dec_now)
                                # using canonical parent ID so revoked clears (R12) and abbreviated IDs latch the child!
                                inh_now = bool(dispatch_pairing.is_task_security(
                                    task_id=p_canon_now,
                                    native_labels=list(inherited_labels or ()),
                                    decision=dec_now,
                                ))
                    return activation_now, inh_now

                p3_post_state = {}
                res_p3 = _run_guarded_bd(
                    final_checked, assignment_note,
                    sec_ctx=dctx_bd, sec_act=activation_bd, sec_inherited=inherited_sec,
                    sec_target_ids=resolved_tids,
                    pre_bd_hook=_phase3_revalidate,
                    pre_bd_release=_p3_if_stack.close,
                    require_auth_lock=bool(authority_config is not None),
                    ssh_auth_lock_path=(_lock_p3_top if authority_config is None else None),
                    post_state=p3_post_state,
                )
                # D12 / Q2 / C02 / G07: Exact retry of a committed `bd create` with operation_id reconciles any leftover
                # `create-op-<op_id>` pending latch from the committed receipt WITHOUT creating a 2nd task,
                # holding BOTH interface_lock(SH) and authority_lock(SH) through _phase3_revalidate AND the latch write!
                if (isinstance(res_p3, dict) and res_p3.get('replayed') is True and res_p3.get('returncode') == 0
                        and final_checked and final_checked[0] == 'create'):
                    req_op_id = request.get('operation_id') if isinstance(request, dict) else None
                    if isinstance(req_op_id, str) and req_op_id.strip():
                        pk_rep = 'create-op-' + req_op_id.strip()
                        a_st_rep = dctx_bd['area_store']
                        if a_st_rep.exists():
                            snap_rep = a_st_rep.read_raw()
                            if isinstance(snap_rep, dict) and pk_rep in (snap_rep.get('pending_security_latches') or {}):
                                import http_authority as _ha_rep
                                # Note: guarded_write returned early on replay, so _p3_if_stack is STILL held here
                                # (interface_lock(SH) -> project(EX)); acquire authority SH lock inside both!
                                _rep_auth_cm = (
                                    _ha_rep.file_lock(_lock_p3_top, shared=True)
                                    if _lock_p3_top is not None
                                    else _cl_bd.nullcontext()
                                )
                                with _rep_auth_cm:
                                    reconcile_act, eff_inh_rep = _phase3_revalidate()
                                    if _is_sec_active(reconcile_act):
                                        dispatch_board.latch_sticky_security_after_bd(
                                            path, name, final_checked, res_p3.get('stdout') or '', actor=actor,
                                            decision=dctx_bd.get('decision'),
                                            program_store=dctx_bd.get('program_store'),
                                            inherited_security=eff_inh_rep,
                                            activation=reconcile_act,
                                            pending_key=pk_rep,
                                            attachments=attachments,
                                        )
        # G5 / N3 / R11-01 / R11-02 (M-2): Post-native RE-DECIDE + final latch write in strict total lock order
        # (interface_lock(SH) -> project(EX) -> authority_lock(SH)) AFTER native bd and project(EX) release!
        # Carry native_returncode separately from outer rc: once native rc == 0, NEVER clear the pending key
        # and NEVER report a fence exception (Busy/TimeoutError/discovery/latch fault) as nothing_done!
        if (isinstance(res_p3, dict) and p3_post_state.get('ran_native')
                and p3_post_state.get('need_latch_now')):
            import dispatch_authority as _da_pn
            import http_authority as _ha_pn
            import reference_records as _rr_pn
            from read_cache import cached_export_rows as _pn_cached_export_rows

            pn_checked = p3_post_state.get('checked_argv') or final_checked
            pn_pre_active = bool(p3_post_state.get('pre_sec_active'))
            pn_pending_key = p3_post_state.get('pending_key')
            pn_pre_latched = p3_post_state.get('pre_latched_ids') or set()
            pn_inh = bool(p3_post_state.get('eff_inherited'))
            pn_native_rc = p3_post_state.get('native_returncode')
            pn_native_refused = p3_post_state.get('native_refused')
            pn_native_stdout = p3_post_state.get('native_stdout') or ''
            pn_outer_rc = res_p3.get('returncode')
            pn_outer_refused = res_p3.get('refused')

            if pn_native_rc == 0:
                if pn_outer_rc != 0:
                    # R11-01: Native write committed, but outer rc != 0 (e.g. JournalFull receipt failure -> rc 124).
                    # KEEP the pending key on disk (never clear with task_id=None!) and report committed uncertainty.
                    out_uncertain = dict(res_p3)
                    if pn_native_stdout and not out_uncertain.get('stdout'):
                        out_uncertain['stdout'] = pn_native_stdout
                    if pn_pending_key:
                        out_uncertain['stderr'] = (out_uncertain.get('stderr') or '') + (
                            'Pending security latch %s was kept; reconcile canonical state before retrying.\n'
                            % pn_pending_key
                        )
                    return out_uncertain
                try:
                    with _il_bd.held(root, shared=True):
                        with _call_held_coordination_lock(path, shared=False, timeout=_il_bd.TIMEOUT):
                            _pn_auth_cm = (
                                _ha_pn.file_lock(_lock_p3_top, shared=True)
                                if _lock_p3_top is not None
                                else _cl_bd.nullcontext()
                            )
                            with _pn_auth_cm:
                                # Freshly re-decide activation/authority under interface_lock(SH) -> project(EX) -> authority(SH)
                                pn_dec = dctx_bd.get('decision')
                                pn_act = None
                                pn_prog_store = dctx_bd.get('program_store')
                                pn_may_board = bool(
                                    _area_may_have_board(root, path, name)
                                    or dispatch_board.read_program_ever_history(path, name)
                                )
                                if pn_may_board:
                                    try:
                                        pn_area_snap = dctx_bd['area_store'].read_raw() if dctx_bd['area_store'].exists() else None
                                        pn_ops = configured_operators(root)
                                        pn_web_ops = _da_pn.configured_web_operators(root, strict=False)
                                        pn_owners = None
                                        try:
                                            from sessions import owners as _so_pn
                                            pn_owners = _so_pn(path)
                                        except (ValueError, OSError):
                                            pn_owners = dctx_bd.get('owners')
                                        pn_auth = dctx_bd.get('authority_state')
                                        if _store_p3_top is not None and (
                                            authority_config is not None or _store_p3_top.exists() or _store_p3_top.is_symlink()
                                        ):
                                            pn_auth = _ha_pn.read_state(_store_p3_top)
                                        pn_area_refs = dctx_bd.get('area_ref_items') or []
                                        if (path / '.beads' / 'metadata.json').is_file():
                                            def _run_area_pn(argv_pn):
                                                so_pn, _ = native.split(native.run(native.argv(root, path, actor, argv_pn), environment(root)))
                                                return so_pn
                                            pn_area_refs = _rr_pn.links(
                                                _pn_cached_export_rows(root, path, _run_area_pn, name), pn_ops
                                            ).get('items') or []
                                        pn_prog_cache = {}
                                        def _prog_ref_loader_pn(pn_name):
                                            pp_pn = project_dir(root, pn_name)
                                            if not (pp_pn / '.beads' / 'metadata.json').is_file():
                                                pn_prog_cache[pn_name] = []
                                                return []
                                            def _run_prog_pn(argv_pp):
                                                so_pp, _ = native.split(native.run(native.argv(root, pp_pn, actor, argv_pp), environment(root)))
                                                return so_pp
                                            pitems_pn = _rr_pn.links(
                                                _pn_cached_export_rows(root, pp_pn, _run_prog_pn, pn_name), pn_ops
                                            ).get('items') or []
                                            pn_prog_cache[pn_name] = pitems_pn
                                            return pitems_pn
                                        pn_link = dispatch_board.resolve_program_link(
                                            name, area_ref_items=pn_area_refs,
                                            program_ref_loader=_prog_ref_loader_pn, authority_state=pn_auth,
                                        )
                                        pn_prog_id = pn_link.get('program')
                                        pn_prog_snap = None
                                        pn_unlink_snap = None
                                        if pn_prog_id:
                                            pn_pdir = project_dir(root, pn_prog_id)
                                            pn_prog_store = dispatch_board.HostDispatchStore(pn_pdir, pn_prog_id)
                                            if pn_prog_store.exists():
                                                pn_prog_snap = pn_prog_store.read_raw()
                                        elif isinstance(pn_area_snap, dict):
                                            unl_pn = pn_area_snap.get('unlinked')
                                            if (isinstance(unl_pn, dict) and unl_pn.get('kind') == 'dispatch-unlink-v1'
                                                    and isinstance(unl_pn.get('program'), str)):
                                                up_pn_dir = project_dir(root, unl_pn['program'])
                                                up_pn_st = dispatch_board.HostDispatchStore(up_pn_dir, unl_pn['program'])
                                                pn_unlink_snap = up_pn_st.read_raw() if up_pn_st.exists() else None
                                        pn_ev = _da_pn.LinkEvidence(
                                            discovery='active_candidate',
                                            area_board=pn_area_snap,
                                            program_board=pn_prog_snap,
                                            unlink_program_board=pn_unlink_snap,
                                            linked_program=pn_prog_id,
                                            link_state=pn_link.get('link_state'),
                                            link_accepted_at=pn_link.get('link_accepted_at'),
                                            program_ref_count=pn_link.get('program_ref_count'),
                                            program_ever_history=dispatch_board.read_program_ever_history(path, name) or bool(dctx_bd.get('program_ever')),
                                            area_ref_version=_ref_items_version(pn_area_refs),
                                            program_ref_version=(_ref_items_version(pn_prog_cache.get(pn_prog_id))
                                                                 if (pn_prog_id and pn_prog_id in pn_prog_cache) else None),
                                        )
                                        pn_dec = _da_pn.decide_authority(
                                            backend='canonical',
                                            principal_evidence={
                                                'actor': actor, 'authority_config': authority_config, 'request': request,
                                                'via_ssh': None, 'key_projects': key_projects, 'key_principal': key_principal,
                                            },
                                            area_project=name, target_project=name, target_scope='area',
                                            evidence=pn_ev, authority_state=pn_auth,
                                            operators=pn_ops, web_operators=pn_web_ops, owners=pn_owners,
                                        )
                                        if pn_dec.r3_state == 'INDETERMINATE':
                                            # G5/N3 (Probe E2): C3-voided/INDETERMINATE flip during native bd -> fail-closed latch!
                                            pn_act = {'active': True, 'r3_state': 'INDETERMINATE'}
                                        else:
                                            pn_act = dispatch_pairing.evaluate_board_activation(decision=pn_dec, item_label=name)
                                        if not pn_inh and pn_checked and pn_checked[0] == 'create':
                                            p_raw_pn = _bd_parent_id(pn_checked)
                                            if p_raw_pn:
                                                p_canon_pn = canon_parent_p1 or _canonical_parent_id(p_raw_pn, pn_area_snap, fail_closed=False)
                                                if p_canon_pn:
                                                    pn_inh = bool(dispatch_pairing.is_task_security(
                                                        task_id=p_canon_pn,
                                                        native_labels=list(inherited_labels or ()),
                                                        decision=pn_dec,
                                                    ))
                                    except Exception:
                                        # Post-native re-decide fault after committed native security write -> fail-closed latch!
                                        pn_act = {'active': True, 'r3_state': 'INDETERMINATE'}
                                else:
                                    pn_act = {'active': False, 'r3_state': 'STANDALONE'}
                                pn_should_latch = bool(pn_pre_active or _is_sec_active(pn_act))
                                if pn_should_latch:
                                    eff_pn_act = pn_act if _is_sec_active(pn_act) else {'active': True}
                                    if pn_checked and pn_checked[0] == 'update':
                                        # R14-S1(b): Never run plain 'Created issue' matching on update output.
                                        # Reconcile canonical update targets from resolved_tids plus any extra
                                        # canonical IDs returned in JSON stdout (L5).
                                        out_tids = list(dict.fromkeys(
                                            t for t in (resolved_tids or ()) if isinstance(t, str) and t.strip()
                                        ))
                                        stdout_tids = dispatch_board._extract_task_ids_from_bd(['update'], res_p3.get('stdout') or '')
                                        for _st in stdout_tids:
                                            if _st not in out_tids:
                                                out_tids.append(_st)
                                        if not out_tids:
                                            out_tids = dispatch_board._extract_task_ids_from_bd(pn_checked, res_p3.get('stdout') or '')
                                        missing_tids = [t for t in out_tids if t not in pn_pre_latched]
                                        if missing_tids:
                                            try:
                                                dispatch_board.latch_sticky_security_batch(
                                                    dctx_bd['area_store'], missing_tids, caller=actor, source='label',
                                                )
                                            except Exception as err:
                                                raise dispatch_pairing.PairingRefusal(
                                                    'Partial commit: native bd security-label write succeeded, but sticky_security '
                                                    'reconciliation failed for %s: %s' % (', '.join(missing_tids), err),
                                                    status=503, code='latch_failed', partial_commit=True,
                                                    committed_step='native bd security-label write in %s' % name,
                                                ) from None
                                    else:
                                        dispatch_board.latch_sticky_security_after_bd(
                                            path, name, pn_checked, res_p3.get('stdout') or '', actor=actor,
                                            decision=pn_dec,
                                            program_store=pn_prog_store,
                                            inherited_security=pn_inh,
                                            activation=eff_pn_act,
                                            pending_key=pn_pending_key,
                                            attachments=attachments,
                                        )
                except Exception as err:
                    # R11-02 / M-2 / R12-N2: Every post-native fence fault (Busy, TimeoutError, discovery, latch)
                    # after a committed native write maps to ONE committed rc 124 envelope keeping native stdout,
                    # explicitly naming the created task ID(s) and the kept pending key, and leaving out any inner
                    # 'retry the identical operation later' advice (never rc 2/503 'busy' or rc 75 'Nothing was done'!).
                    _pn_ids = dispatch_board._extract_task_ids_from_bd(pn_checked, pn_native_stdout)
                    if _pn_ids:
                        _id_note = ' (created task %s)' % ', '.join(_pn_ids)
                    elif pn_native_stdout.strip():
                        _id_note = ' (see native stdout for created task ID)'
                    else:
                        _id_note = ''
                    _err_detail = re.sub(
                        r'(?:;\s*)?retry\s+the\s+(?:identical\s+)?operation(?:\s+later)?\.?',
                        '', str(err), flags=re.IGNORECASE,
                    ).strip().rstrip(';., ')
                    _fault_tag = ('%s: %s' % (type(err).__name__, _err_detail)) if _err_detail else type(err).__name__
                    pk_note = (
                        ' Pending security latch %s was kept; reconcile canonical state before retrying.'
                        % pn_pending_key
                        if pn_pending_key
                        else ' Reconcile canonical state before retrying.'
                    )
                    return {
                        'returncode': 124,
                        'stdout': pn_native_stdout,
                        'stderr': (
                            'Partial commit: native bd security write committed but post-native latch fence failed '
                            '(%s)%s.%s\n' % (_fault_tag, _id_note, pk_note)
                        ),
                    }
            elif (pn_pending_key is not None and pn_native_rc == 2 and pn_outer_rc == 2
                    and bool(pn_native_refused) and bool(pn_outer_refused)):
                # R11-01 / C13-M2b: Clear the pending key ONLY after an explicitly classified pre-commit refusal!
                with _il_bd.held(root, shared=True):
                    with _call_held_coordination_lock(path, shared=False, timeout=_il_bd.TIMEOUT):
                        _pn_auth_cm = (
                            _ha_pn.file_lock(_lock_p3_top, shared=True)
                            if _lock_p3_top is not None
                            else _cl_bd.nullcontext()
                        )
                        with _pn_auth_cm:
                            dispatch_board.clear_pending_security_latch(
                                dctx_bd['area_store'], pn_pending_key, caller=actor,
                            )
        return res_p3

# --- the commands a contributor may run (kittrial-5bb.283) --------------------------------
# This is a COPY of the table in client.py, kept byte-for-byte equal by tests/test_endpoint_help.py:
# a worker is handed client.py on its own, so that file cannot import this module, and this module
# runs on the office host and must not import the client. `help` does not normally reach here - the
# client answers it without the server - so this copy is what an older client and a direct caller
# get. The refusal below used to point a worker at the installation operator's own host tool.

#: The commands a contributor may run, one line each (kittrial-5bb.283): ``client.py help`` prints
#: this, an unknown command is answered with it, and this module's refusal repeats it. The header
#: above says why the table is copied here rather than imported.
CONTRIBUTOR_COMMANDS = (
    ('brief TASK', 'the compact read of one task: its state, its newer activity, its checkpoint'),
    ('history TASK', "the task's comments and review records, newest first"),
    ('checkpoint TASK --file FILE', 'record where you are on a task, for the next run'),
    ('work', 'the tasks whose move is yours, and the ones you may claim'),
    ('wait', 'block until something is your move, then print it and its fingerprint'),
    ('waiting ...', 'open waits, silent lanes and wait metrics, oldest first (--on-me, --all, --role, --metrics)'),
    ('find PHRASE [--kind KIND] [--task TASK] [--state open|all] [--limit N] [--cursor TOKEN] [--json]',
     'bounded, permission-first topic search in this project'),
    ('ready', 'the tasks nobody holds that you may claim'),
    ('files list|get|put ...', "a task's files over SSH: list them, get one by its sha256 into a folder, put one"),
    ('session register|resume|end', 'the actor session the endpoint keeps for you'),
    ('review TASK --file FILE', 'contribute a delivery, answer review items, or record a review'),
    ('delivery TASK [--contribution ID] [--out FILE]', 'fetch and verify a delivered bundle over HTTP'),
    ('handoff ...', 'hand a task to another actor, and read what the endpoint reconciled'),
    ('guidance get|ack', 'the worker guidance in force, and the acknowledgement of a version'),
    ('onboard', 'what a new worker is told about this project'),
    ('docs [NAME] [--json]', 'a kit document (plain text by default, or JSON envelope with --json; --status is JSON); read `docs start` and `docs worker-guide` first'),
    ('feedback add|list|correct', 'Orchestra feedback - about Orchestra itself, not about the project'),
    ('requirement ...', 'requirement records (the project owns these)'),
    ('requirements ...', 'requirement reads and owner answers'),
    ('ref ...', 'reference records'),
    ('interface ...', 'program interface records: list, get, propose, revise; web-coordinator acceptance'),
    ('trace VIEW [--scope SCOPE] [--offset N] [--limit N] [--generation G]',
     'the trace read, answered by the server: summary, requirements, tasks, tokens, decisions, designs, round'),
    ('trace --verify [--repo DIR] [--record | --payloads FILE]',
     "check each accepted design document against git at its pinned commit (verified, design-drift)"),
    ('trace --program [--offset N] [--limit N] [--idle-minutes N] [--requirements-offset N] [--interfaces-offset N]',
     "the program view of a program project: its areas, interfaces and requirements' coverage"),
    ('capability ...', 'capability records: find, get, list, validate, propose, revise, verify'),
    ('proposal ...', 'proposal records and their review'),
    ('standards ...', 'review standards register, drafts, waivers, and delivery sign-offs'),
    ('coordinator ...', 'the coordinator reads for this project'),
    ('dispatch ...', 'dispatch board registry, queues, attributions and overrides (coordinator/PM)'),
    ('refresh', 'refresh the cached export the reads are answered from'),
    ('view [NAME]', 'render one of the project views'),
    ('list', 'the tasks of the project'),
    ('show TASK', 'one task as the tracker holds it'),
    ('search TEXT', 'the tasks matching a search'),
    ('count', 'how many tasks match'),
    ('create ...', 'create a task'),
    ('update TASK ...', 'change a task'),
    ('close TASK', 'close a task'),
    ('reopen TASK', 'reopen a closed task'),
    ('comments TASK', 'the comments of a task'),
    ('comments add TASK --file FILE', 'add a comment'),
    ('dep ...', 'the dependencies of a task'),
    ('state ...', 'the state events of a task'),
    ('lint', 'check the tracker for problems'),
)

#: The two documents a new worker should read, named in every answer this module gives (the task
#: says both by name: kittrial-5bb.283).
DOCS_TO_READ_FIRST = ('docs start', 'docs worker-guide')

#: The sentence every answer about a command outside the contributor interface carries: the refusal
#: used to point a worker at the installation operator's own host tool (kittrial-5bb.283).
ADMIN_TOOL_NOTE = 'admin.py is for the installation operator on the server, not for workers'

#: What someone typing a name that is nearly a command probably meant. The two the task names, and
#: the spellings seen in the field; anything else falls back to difflib.
NEAREST_COMMANDS = {'briefing': 'brief TASK', 'workerguide': 'docs worker-guide',
                    'worker-guide': 'docs worker-guide', 'workersguide': 'docs worker-guide'}

#: The actions the client dispatches itself; every other name in the table above is passed to the
#: endpoint. The dispatch in main() is written in terms of this tuple, and a test holds every one of
#: its names to a line of the table, so the help cannot fall behind the commands (kittrial-5bb.283).
CLIENT_ACTIONS = ('brief','history','checkpoint','onboard','docs','session','handoff','review','delivery','work',
                  'wait','waiting','find','feedback','requirement','requirements','ref','capability','interface','proposal','guidance',
                  'standards','coordinator','dispatch')


def contributor_command_names():
    """The first word of every command in the table: what a contributor may type."""
    return tuple(dict.fromkeys(usage.split()[0] for usage, _text in CONTRIBUTOR_COMMANDS))


def nearest_contributor_command(name):
    """The command ``name`` probably meant, or ``None`` (kittrial-5bb.283).

    The names people actually mistype are answered from the table above; anything else is matched
    against the command names, so a near miss still gets an answer rather than silence.
    """
    if name in NEAREST_COMMANDS:
        return NEAREST_COMMANDS[name]
    close = difflib.get_close_matches(name, sorted(contributor_command_names()), n=1, cutoff=0.6)
    return close[0] if close else None


def contributor_help_text(unknown=None):
    """The answer a contributor gets: the commands it may run, and the two documents to read.

    ``unknown`` is the command someone typed that is not one of them; the answer then names the
    nearest command when there is one, and always says where admin.py belongs (kittrial-5bb.283).
    """
    lines = []
    if unknown is None:
        lines.append('The commands a contributor may run, one line each:')
    else:
        lines.append('%r is outside the contributor interface. The commands a contributor may run, '
                     'one line each:' % unknown)
    lines += ['  %s - %s' % (usage, text) for usage, text in CONTRIBUTOR_COMMANDS]
    lines.append('')
    lines.append('Read %s and %s first.' % DOCS_TO_READ_FIRST)
    if unknown is not None:
        nearest = nearest_contributor_command(unknown)
        if nearest is not None:
            lines.append('Did you mean `%s`?' % nearest)
    lines.append(ADMIN_TOOL_NOTE + '.')
    return '\n'.join(lines)


def client_out_of_date_sentence(name):
    """One plain sentence for a command the CLIENT runs, sent to the endpoint by mistake.

    An older ``client.py`` (before CLIENT_ACTIONS) passes ``guidance`` or ``feedback``
    through as an action; the endpoint refused it with the contributor command list,
    which lists those same commands -- a contradiction that sent one lane looking for
    the cause for hours (kittrial-5bb.299). The answer now says the command is the
    client's own, that this client is older than the installation's kit, and how to
    update it. The endpoint still refuses; it never runs a client-side action.
    """
    from version import KIT_VERSION
    return ('`%s` is run by the client itself, not by the server. This client is older than '
            'the installation\'s kit (version %s). Update it by copying client.py from the kit; '
            'it carries its own wait logic, so wait needs no other kit file beside it (the '
            'capability commands still need capabilities.py).'
            % (name, KIT_VERSION))


def client_capability_sentence(name):
    """One plain sentence for a `capability` subcommand the client runs, sent to the endpoint (kittrial-5bb.310).

    ``name`` is only ever a member of ``capabilities.CLIENT_COMMANDS`` - a fixed table, never request
    text - and nothing else about the request is echoed.
    """
    return ('`capability %s` runs in the client, not on the server: it reads the checkout on your machine, '
            'which the server cannot see. Run it as `python client.py --config CONFIG --project PROJECT '
            'capability %s ...`.' % (name, name))


def outside_contributor_interface(name):
    """Refuse ``name`` with the commands a contributor may run (kittrial-5bb.283).

    One place so the answer cannot drift from the table above, and so the refusal is what a test
    can call without a runtime: the caller is still refused - the endpoint refuses everything
    outside the contributor interface - it is only told what it may run instead. A name the
    CURRENT client dispatches locally (CLIENT_ACTIONS) is answered with one plain out-of-date
    sentence instead of the refusal-plus-list contradiction (kittrial-5bb.299).
    """
    if name in CLIENT_ACTIONS:
        raise ValueError(client_out_of_date_sentence(name))
    raise ValueError(contributor_help_text(None if name in ('help', '-h', '--help') else name))


# -- framed task-file requests over SSH (kittrial-5bb.384, docs/TASK_FILES_DESIGN.md 3b option B) -----
# One JSON header line on stdin, then exactly ``bytes`` raw bytes (file-put); the answer is one JSON line,
# then the raw bytes of a file-get. Every rule (limits, digest, journal, authority of the record) is
# task_files', the same code the web service runs; this section only moves bytes between a pipe and it.
FRAME_SNIFF=re.compile(rb'\s*\{\s*"action"\s*:\s*"file-(?:list|get|put)"')

def could_be_framed(head):
    """True when ``head`` is, or can still grow into, the start of a framed header (an empty head included)."""
    text=head.lstrip()
    for literal in (b'{',b'"action"',b':',b'"file-'):
        text=text.lstrip()
        if not text:return True
        n=min(len(literal),len(text))
        if text[:n]!=literal[:n]:return False
        if n<len(literal):return True
        text=text[n:]
    return any(word.startswith(text) or text.startswith(word) for word in (b'list"',b'get"',b'put"'))

class Frame:
    """The bytes after a framed header: what was read past the line, then the pipe itself."""
    def __init__(self,fd,leftover=b''):
        self.fd=fd;self.leftover=bytearray(leftover);self.ends=None
    def finished(self,seconds=5.0):
        """Whether nothing follows the announced bytes: the client closed its end (EOF) and sent no more."""
        import select
        if self.leftover:return False
        if not select.select([self.fd],[],[],seconds)[0]:return False
        return os.read(self.fd,1)==b''
    def reader(self,length,limit):
        """``read(n)`` for task_files.receive: ends the transfer when it is slower than the limit allows."""
        import select,time,task_files
        self.ends=time.monotonic()+task_files.transfer_seconds(length,limit)
        def read(count):
            if self.leftover:
                chunk=bytes(self.leftover[:count]);del self.leftover[:count];return chunk
            wait=self.ends-time.monotonic()
            if wait<=0 or not select.select([self.fd],[],[],wait)[0]:
                raise task_files.too_slow(length,limit)
            return os.read(self.fd,count)
        return read

class Transfer:
    """A file-get answer's bytes: copied to stdout after the answer line, holding one transfer slot."""
    def __init__(self,handle,size,slot,limit):
        self.handle=handle;self.size=size;self.slot=slot;self.limit=limit
    def copy(self,out):
        import select,time,task_files
        ends=time.monotonic()+task_files.transfer_seconds(self.size,self.limit);sent=0
        # Non-blocking, so that a reader that stops cannot hold one write (and its slot) past the deadline.
        os.set_blocking(out,False)
        while sent<self.size:
            chunk=self.handle.read(min(task_files.STEP,self.size-sent))
            if not chunk:break
            view=memoryview(chunk)
            while view:
                wait=ends-time.monotonic()
                if wait<=0 or not select.select([],[out],[],wait)[1]:return False
                try:
                    view=view[os.write(out,view):]
                except BlockingIOError:
                    continue
            sent+=len(chunk)
        return sent==self.size
    def close(self):
        self.handle.close();self.slot.close()

def take_transfer_slot(root,limit):
    """One of the installation's ``max_transfers`` slots, held while a file moves; closing it frees it.

    Each SSH call is its own process, so the bound is a set of slot files under the runtime root, each
    taken with a non-blocking flock: a process that ends or dies frees its slot with it. None free is
    one sentence, answered before a byte is read.
    """
    import stat,task_files
    folder=Path(root)/'.task-file-slots'
    try:
        os.mkdir(str(folder),0o700)
    except FileExistsError:pass
    if not stat.S_ISDIR(os.lstat(str(folder)).st_mode):
        raise task_files.Refusal(503,'unavailable','The task-file slot folder cannot be used; nothing was read. An operator must look at it.')
    flags=os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)
    for number in range(limit['max_transfers']):
        handle=os.fdopen(os.open(str(folder/('slot-%d'%number)),flags,0o600),'r+b')
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return handle
        except OSError:
            handle.close()
    raise task_files.Refusal(503,'unavailable','The server is already moving %d files (%s); nothing was read. Try again shortly.'
                             %(limit['max_transfers'],task_files.setting('max_transfers')),retry_after=1)

def framed_files(root,path,actor,header,frame):
    """file-list, file-get and file-put under the gates ``execute`` has already passed."""
    import task_files
    from http_authority import server_time
    warnings=[]
    def run(argv):
        stdout,more=native.split(native.run(native.argv(root,path,actor,argv),environment(root)))
        if more:warnings.append(more)
        return stdout
    runner=NativeRunner(run,project=path)
    def answer(result,status=None):
        if status is not None:result=dict(result,status=status)
        return {'returncode':0,'stdout':json.dumps(result,ensure_ascii=False)+'\n','stderr':warning_text(warnings)}
    try:
        header=task_files.frame_check(header)
        action,task=header['action'],header['task']
        limit=task_files.limits(root,warnings=warnings)
        row=task_files.task_row(runner,task)
        coordinates=_listed_operator(actor,root,path)
        assignee=task_files.is_assignee(row,actor)
        if action=='file-list':
            may=coordinates or assignee
            items=task_files.listing(path,task,may)
            return answer({'task':task,'items':items,'total':len(items),'may_download':may})
        if action=='file-get':
            if not (coordinates or assignee):
                raise task_files.Refusal(403,'forbidden','Only the task\'s current assignee and the project\'s coordinators may download its files.')
            entry,handle=task_files.download_target(path,task,header['sha256'])
            try:
                slot=take_transfer_slot(root,limit)
            except BaseException:
                handle.close();raise
            result=answer(task_files.view(entry))
            result['frame_bytes']=entry['bytes']
            result['_stream']=Transfer(handle,entry['bytes'],slot,limit)
            return result
        direction=task_files.check_direction(header['direction'])
        if direction==task_files.TO_WORKER:
            if not coordinates:
                raise task_files.Refusal(403,'forbidden','Only the project\'s coordinators attach files to the worker.')
            operation='coordinator-record'
        else:
            if not assignee:
                raise task_files.Refusal(403,'forbidden','Only the task\'s current assignee attaches files from the worker, and only while the task is open.')
            operation='assignee-record'
        name=task_files.clean_name(header['name'])
        sha256=task_files.check_sha256(header['sha256'])
        known=task_files.read_entry(path,task,sha256)
        # kittrial-5bb.418 review r2 (N1): a design document's entry is not an attached file; it is never a replay.
        if known is not None and known.get('withdrawn') is None and known.get('direction')!=task_files.DESIGN and known['name']==name and task_files.blob_size(path,sha256)==known['bytes']:
            return answer(dict(task_files.view(known),replayed=True),200)
        length=header['bytes']
        task_files.check_room(path,task,length,limit)
        slot=take_transfer_slot(root,limit)
        try:
            task_files.sweep_uploads(path)
            stored,size,created=task_files.receive(frame.reader(length,limit),length,path,sha256)
            if not frame.finished():
                if created:
                    with held_coordination_lock(path):task_files.discard(path,stored)
                raise task_files.Refusal(400,'invalid','The upload sent more bytes than its header announced; nothing was stored.')
        finally:
            slot.close()
        body={'schema_version':1,'operation':operation,'task':task,'sha256':stored,'name':name,'bytes':size,
              'media_type':task_files.check_media_type(header.get('media_type')),'direction':direction,
              'note':task_files.check_text(header.get('note'),'note',task_files.NOTE_LIMIT)}
        try:
            with held_coordination_lock(path):
                if operation=='coordinator-record' and not _listed_operator(actor,root,path):
                    raise task_files.Refusal(403,'forbidden','Only the project\'s coordinators attach files to the worker.')
                status,result=task_files.apply(body,actor,runner,path,server_time,limit=limit)
        except task_files.Refusal:
            if created:
                with held_coordination_lock(path):task_files.discard(path,stored)
            raise
        return stamp_write(answer(result,status)) if status==201 else answer(result,status)
    except task_files.Refusal as error:
        return {'returncode':2,'stdout':'','stderr':str(error)+'\n','task_file_status':error.status}

def read_request(fd):
    """``(request, frame, refusal)``: the request on ``fd``, read as the old reader did unless it is a framed header.

    A framed request is a first line (at most ``HEADER_LIMIT`` bytes) that is a JSON object naming one of the
    three framed actions; everything after it stays in the pipe for the action to read. Any other request is
    read exactly as before: up to 2,000,000 characters, more refused.
    """
    import codecs,task_files
    head=b''
    import select,time
    ends=time.monotonic()+60
    while b'\n' not in head and len(head)<=task_files.HEADER_LIMIT:
        if could_be_framed(head) and not select.select([fd],[],[],max(0,ends-time.monotonic()))[0]:
            # A framed header that does not finish (no newline, stdin left open) must not hold the process.
            return None,None,task_files.Refusal(408,'request_timeout','The request header did not arrive in 60 seconds; nothing was read or stored.')
        chunk=os.read(fd,task_files.HEADER_LIMIT+1-len(head))
        if not chunk:break
        head+=chunk
    line,newline,rest=head.partition(b'\n')
    if len(head)>task_files.HEADER_LIMIT and not newline:
        if FRAME_SNIFF.match(head):return None,None,task_files.Refusal(413,'payload_too_large','The request header is over its %s limit; nothing was read or stored.'%task_files.size_text(task_files.HEADER_LIMIT))
    else:
        try:
            header=record_json.loads(line.decode('utf-8'))
        except (ValueError,UnicodeDecodeError):
            header=None
        if isinstance(header,dict) and header.get('action') in task_files.FRAMED_ACTIONS:
            return header,Frame(fd,rest),None
    decoder=codecs.getincrementaldecoder(sys.stdin.encoding or 'utf-8')(sys.stdin.errors or 'strict')
    text=decoder.decode(head)
    while len(text)<=2_000_000:
        chunk=os.read(fd,65536)
        if not chunk:
            text+=decoder.decode(b'',True);break
        text+=decoder.decode(chunk)
    if len(text)>2_000_000:raise ValueError('Request exceeds 2 MB')
    return record_json.loads(text),None,None

def main():
    # Keep stdin/stdout/stderr UTF-8 regardless of host locale or Windows legacy codepage:
    # the JSON envelope uses ensure_ascii=False and callers decode it as UTF-8 (kittrial-5bb.603).
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    # No prefix matching: the wrapper passes these flags exactly, and an abbreviation must
    # not silently select a different option (kittrial-5bb.223, finding 7).
    p=argparse.ArgumentParser(allow_abbrev=False);p.add_argument('--root',required=True)
    p.add_argument('--authority-store',help='server-side live-authority document (HTTP service only)')
    p.add_argument('--authority-lock',help='server-side authority lock (defaults to STORE.lock)')
    p.add_argument('--require-authority',action='store_true',
                   help='refuse a mutation that omits the live-authority descriptor')
    p.add_argument('--service-namespace',
                   help="the web service's own actor namespace (default http): a name the "
                        'service was started under is refused at use too (kittrial-5bb.188 item 3)')
    p.add_argument('--terminal-endpoint-timeout', type=float, default=150,
                   help='trusted service launch timeout for terminal write abandonment fencing')
    p.add_argument('--key-project',action='append',metavar='NAME',
                   help='a project the calling SSH key is bound to (repeatable; passed only by '
                        'ssh_forced_command.py from the authorized_keys line): every request for '
                        'another project is refused (kittrial-5bb.193)')
    p.add_argument('--key-principal',action='append',default=None,metavar='NAME',
                   help='the principal the calling SSH key belongs to (passed only by '
                        'ssh_forced_command.py from the authorized_keys line): every request whose '
                        'actor that principal does not own in the project is refused, except a '
                        'session registration, which makes the new actor its own (kittrial-5bb.194; '
                        'given twice, refused)')
    a=p.parse_args()
    authority_config=None
    if a.authority_store:
        authority_config=AuthorityConfig(a.authority_store,a.authority_lock,a.service_namespace,
                                         a.terminal_endpoint_timeout)
    try:
        if a.key_project is not None and a.authority_store:
            # A key line is not the web service, and the service passes no such flag.
            raise ValueError('--key-project is for an SSH key line and cannot be combined with --authority-store')
        if a.key_principal is not None and a.authority_store:
            raise ValueError('--key-principal is for an SSH key line and cannot be combined with --authority-store')
        if os.environ.get(VIA_SSH_ENV) and a.authority_store:
            raise ValueError('ORCHESTRA_VIA_SSH is for an SSH key line and cannot be combined with --authority-store')
        from admin import validate_name
        key_projects=None if a.key_project is None else frozenset(validate_name(name) for name in a.key_project)
        if a.key_principal is not None and len(a.key_principal)>1:
            # The flag may be named at most once: argparse would otherwise keep the last and a
            # line that names two principals would be served as one of them (finding 7).
            raise ValueError('--key-principal names %s twice; a key may name at most one principal'
                             %', '.join(str(value) for value in a.key_principal))
        from sessions import valid_principal
        key_principal=None if a.key_principal is None else valid_principal(a.key_principal[0],'--key-principal')
        try:
            descriptor=sys.stdin.fileno()
        except (AttributeError,OSError,ValueError):
            descriptor=None  # stdin is not a process pipe (a caller supplied a text stream): the whole-text read below
        if descriptor is None:
            text=sys.stdin.read(2_000_001)
            if len(text)>2_000_000:raise ValueError('Request exceeds 2 MB')
            request,frame,refusal=record_json.loads(text),None,None
        else:
            request,frame,refusal=read_request(descriptor)
        if refusal is not None:
            answer={'returncode':2,'stdout':'','stderr':str(refusal)+'\n','task_file_status':refusal.status}
        else:
            answer=execute(root_path(a.root),request,authority_config=authority_config,
                           require_authority=a.require_authority,key_projects=key_projects,key_principal=key_principal,
                           frame=frame)
    except subprocess.TimeoutExpired:
        answer={'returncode':124,'stdout':'','stderr':'Command timed out; mutation outcome may be uncertain. Inspect state before retrying.\n'}
    except TimeoutError as waited:
        # A wait for a lock ran out before anything was done (file_lock raises it while acquiring):
        # the server is busy, and the request may be sent again. Not a rejection of the request.
        answer={'returncode':75,'stdout':'','stderr':'Busy: %s. Nothing was done; try again shortly.\n'%waited}
    except Exception as e:
        answer={'returncode':2,'stdout':'','stderr':f'{type(e).__name__}: {e}\n'}
        if isinstance(e,OSError):
            # Mark OS errors explicitly so HTTP redacts host paths only on real OS errors
            # and never on user payloads that happen to contain '[Errno ...]' (kittrial-5bb.570 r8).
            answer['fault']='os-error'
        import raw_lifecycle
        if isinstance(e,raw_lifecycle.Refusal):
            answer['stderr']=f'ValueError: {e}\n'
        from dispatch_pairing import PairingRefusal
        if isinstance(e,PairingRefusal):
            answer['dispatch_status']=e.status
            answer['dispatch_code']=e.code
            if e.partial_commit:
                answer['partial_commit']=True
                answer['committed_step']=e.committed_step
        from review_workflow import CoordinatorRuleRefusal, SameCommitChangesRequested
        if isinstance(e,CoordinatorRuleRefusal):
            # Preserve the host's ValueError sentence while identifying a kit rule
            # refusal explicitly. HTTP never decides this from words in stderr.
            answer['stderr']=f'ValueError: {e}\n'
            answer['refused']='coordinator-rule'
            if type(getattr(e,'status',None)) is int:
                answer['standards_status']=e.status
        if isinstance(e,SameCommitChangesRequested):
            answer['stderr']=f'ValueError: {e}\n'
            answer['review_status']=409
            answer['review_id']=e.review_id
            answer['review_answered']=bool(e.answered)
        import actor_names
        if isinstance(e,actor_names.TrackerUnreadable):
            # The export could not be read (bd failed, or answered something that is not
            # rows): a host fault, not a refusal of the request. The service reads this mark
            # and answers 503 "nothing was changed" (kittrial-5bb.188 item 1); `fault` is how
            # it tells a read the service may retry from a rejection.
            answer['fault']='tracker'
        if isinstance(e,actor_names.TrackerRowsUnreadable):
            # The export was read but holds a row that cannot be parsed: not transient, so
            # its own mark and its own sentence naming the row ids and the operator repair
            # (kittrial-5bb.243 item N7), beside the bare fault above for older readers.
            # The ids ride as a field, bounded and checked by the exception itself, so the
            # web service builds its answer from them and never from a stderr tail a row
            # could shape (r2 review item 1).
            answer['fault']='unreadable-rows'
            answer['unreadable_rows']=list(e.ids or ())
            answer['unreadable_total']=e.total
        if isinstance(e,actor_names.TrackerMergeSlotMissing):
            # The read came back without the merge slot (rows, or no rows at all): not
            # transient, so its own mark and its own sentence naming the merge-create repair
            # (kittrial-5bb.202 item 1). The service answers its own 503 code and sentence.
            answer['fault']='merge-slot'
        if configuration_fault(a.root,e):
            # Not a fault of the request: the server's own configuration file cannot be read.
            # The line names the file, as it does for the operator; `fault` lets the web service
            # say it in its own words and keep the path to its log (kittrial-5bb.156).
            if isinstance(e,ConfigurationUnreadable):answer['stderr']=f'ValueError: {e}\n'
            answer['fault']='configuration'
    stream=answer.pop('_stream',None)
    print(json.dumps(answer,ensure_ascii=False),flush=True)
    if stream is not None:
        # The bytes of a file-get follow its answer line; a cut-off or too slow reader just ends the transfer.
        try:
            stream.copy(sys.stdout.fileno())
        except OSError:pass
        finally:stream.close()

if __name__=='__main__':main()
