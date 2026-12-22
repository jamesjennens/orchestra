"""The program view: the program manager's dashboard (kittrial-5bb.453; PROGRAM_DESIGN.md sections 5 and 9.4).

One read of a program project: its areas, the interface register (slice 3), program requirements' coverage, and
the decisions and suggestions of slice 5. The endpoint action ``program`` gathers what may be read and this module
builds the answer, so the web route (``GET /v1/projects/{program}/program``) and the client's ``trace --program``
cannot disagree.

Permission comes before counts (section 5): an area the caller may not read, and an area that does not exist,
give the same row, its link state and "not visible to you", with no number. Only an area in the caller's readable
set is read beyond the one fact the program-links read already shows every reader of the program (kittrial-5bb.446:
whether the area's own side counts). A link grants nothing (section 2.3). Nothing here reads state or a clock.
"""
import argparse
import re

#: At most this many areas a read, as My work (section 5), and rows a page.
AREAS_MAX = 50
ROWS_MAX = 50
#: Open tasks (Q4 at VERIFIED): native issues open, in progress or blocked; not an epic, and not a row the queue
#: never lists as work (an event or gate row, the merge slot, a record anchor), nor a requirement record.
OPEN_STATUSES = ('open', 'in_progress', 'blocked')
NOT_WORK_TYPES = ('epic', 'event', 'gate')

NOT_VISIBLE = 'not visible to you'
INTERFACES_NOT_AVAILABLE = 'The interface register is not read by this build.'
INTERFACES_SCOPE = ('Providers and consumers are read from the readable areas of this read only. When any area is not '
                    'visible to you, or not on a page read, the flags that need every area are not shown.')
INTERFACES_UNSETTLED = ('Rights changed while this page was read, so the interfaces are not shown: '
                        'read the page again.')
DECISIONS_SCOPE = ('Adoptions are read from the readable areas of this read only: an area that is not visible to '
                   'you reads not-visible, and one not on this page of areas reads not-checked.')
COORDINATORS_ON_THE_WEB = 'Coordinators are shown on the web Program page.'
REQUIREMENTS_UNSETTLED = ('Rights changed while this page was read, so the program requirements are not shown: '
                          'read the page again.')
REQUIREMENTS_SCOPE = ('Program requirements are checked against the readable areas of this read only: an area '
                      'that is not visible to you, or not on this page, is not counted.')


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('Invalid program read: %s' % message)


def parse_args(args):
    """``--offset/--limit`` over the program's areas (at most 50), ``--idle-minutes`` (the lanes read's own argument,
    passed through) and ``--requirements-offset``, a page of 50 requirement rows."""
    import lanes
    parser = _Parser(prog='program', add_help=False)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=AREAS_MAX)
    parser.add_argument('--idle-minutes', type=int, default=lanes.DEFAULT_IDLE_MINUTES, dest='idle_minutes')
    parser.add_argument('--requirements-offset', type=int, default=0, dest='requirements_offset')
    parser.add_argument('--interfaces-offset', type=int, default=0, dest='interfaces_offset')
    parser.add_argument('--decisions-offset', type=int, default=0, dest='decisions_offset')
    parser.add_argument('--suggestions-offset', type=int, default=0, dest='suggestions_offset')
    parser.add_argument('--json', action='store_true')       # the answer is always JSON
    parsed = parser.parse_args(list(args))
    if not 1 <= parsed.limit <= AREAS_MAX or min(parsed.offset, parsed.requirements_offset, parsed.decisions_offset,
                                                 parsed.suggestions_offset, parsed.interfaces_offset) < 0:
        raise ValueError('Invalid program read: --limit must be 1..%d, and the offsets must be >= 0' % AREAS_MAX)
    if not lanes.IDLE_MINUTES_MIN <= parsed.idle_minutes <= lanes.IDLE_MINUTES_MAX:
        raise ValueError('Invalid program read: --idle-minutes must be %d..%d'
                         % (lanes.IDLE_MINUTES_MIN, lanes.IDLE_MINUTES_MAX))
    return {'offset': parsed.offset, 'limit': parsed.limit, 'idle_minutes': parsed.idle_minutes,
            'requirements_offset': parsed.requirements_offset, 'decisions_offset': parsed.decisions_offset,
            'suggestions_offset': parsed.suggestions_offset,
            'interfaces_offset': parsed.interfaces_offset}


def area_keys(items):
    """The program's ``program.area.<area>`` entries from its ``ref links`` items, by area name."""
    import program_links
    found = {}
    for item in items or []:
        side = program_links.side_of(item.get('key')) if isinstance(item, dict) else None
        if side is not None and side[0] == 'program':
            found[side[1]] = item
    return [(area, found[area]) for area in sorted(found)]


def program_side(program, area, own_item, memberships, users):
    """The program's own side of an area's link: 'in', 'left' or None (proposed, not accepted by an owner, ...).
    Decided from the program's records alone, before anything of the area is read (review of .453, B1)."""
    import program_links
    return program_links.side_status(own_item, program, area, memberships, users)[0]


def link_state(program, area, own_item, member_item, memberships, users):
    """The link state the program-links read gives this area (kittrial-5bb.446): the program's side, then the one
    fact about the area's side, read for every reader alike, and only when the program's side is in."""
    import program_links
    status = program_side(program, area, own_item, memberships, users)
    other = (program_links.side_status(member_item, area, program, memberships, users)[0] == 'in'
             if status == 'in' else False)
    return program_links.link_state(status, other)


def unsettled():
    """The requirements section when rights kept changing while the page was read: no row at all."""
    return {'items': [], 'total': 0, 'next_offset': None, 'scope': REQUIREMENTS_SCOPE,
            'state': 'unsettled', 'note': REQUIREMENTS_UNSETTLED}


def accepted_area(items, program, memberships, users):
    """Whether the program has at least one accepted, owner-accepted ``program.area.*`` side in force: the cached
    flag that shows the Program link in the project's menu (Q1 at VERIFIED)."""
    import program_links
    return any(program_links.side_status(item, program, area, memberships, users)[0] == 'in'
               for area, item in area_keys(items))


def open_task(row):
    """Q4: a native issue that is open, in progress or blocked, and is work."""
    from coordination import is_merge_slot
    from reserved_comments import is_record_anchor
    from work import requirement_record
    if not isinstance(row, dict) or row.get('status') not in OPEN_STATUSES:
        return False
    if row.get('issue_type') in NOT_WORK_TYPES or is_merge_slot(row) or is_record_anchor(row):
        return False
    return not requirement_record(row.get('labels'))


VIEW_ARG = '--view'
#: The views of the program read (kittrial-5bb.650.5): ``full``, today's answer, and ``glance``, the phone view of
#: PLAN-6505 section 4. Without ``--view`` the read is the full view, byte for byte.
VIEWS = ('full', 'glance')
#: The full view's own sections; the glance view does not read them, so a page offset into one is refused.
FULL_ONLY_OFFSETS = ('requirements_offset', 'decisions_offset', 'suggestions_offset', 'interfaces_offset')


def split_view(args):
    """``(the other arguments, view)``. ``--view full|glance`` at most once; any other value, or a second
    ``--view``, is refused. Kept apart from :func:`parse_args` so the full view's arguments stay what they were."""
    rest, view, index = [], None, 0
    args = list(args)
    while index < len(args):
        if args[index] != VIEW_ARG:
            rest.append(args[index])
            index += 1
            continue
        value = args[index + 1] if index + 1 < len(args) else None
        if view is not None or value not in VIEWS:
            raise ValueError('Invalid program read: %s takes one of %s, once' % (VIEW_ARG, ', '.join(VIEWS)))
        view = value
        index += 2
    return rest, view or 'full'


def check_view(view, options):
    """Refuse a glance read that names a page of a section the glance view does not read."""
    if view == 'glance':
        named = [name for name in FULL_ONLY_OFFSETS if options.get(name)]
        if named:
            raise ValueError('Invalid program read: the glance view reads no %s; leave out %s'
                             % (', '.join(name.replace('_offset', '') for name in named),
                                ', '.join('--' + name.replace('_', '-') for name in named)))


LANES_ARG = '--lanes-as'
#: At most this many lane rows an area, and held tasks a lane (section 5): the rest is counted, not listed.
LANE_ROWS_MAX = 50
LANES_MORE = 'Showing %d of %d lanes; the area\'s own Lanes page lists the rest.'


def split_lanes_as(args):
    """``(the other arguments, {area: (scope, elevated, actor)} or None)``: the web service gives, for each area
    on the page, the Lanes scope its caller reads that area with (the area's own Lanes rule), whether the caller
    coordinates the program (which widens ``own`` to ``all`` only for a link that is live on both sides), and the
    actor the caller's own lane is found by. Each is ``--lanes-as area|scope|0-or-1|actor``."""
    rest, found, index = [], None, 0
    args = list(args)
    while index < len(args):
        if args[index] != LANES_ARG:
            rest.append(args[index])
            index += 1
            continue
        found = {} if found is None else found
        parts = args[index + 1].split('|', 3) if index + 1 < len(args) else []
        if len(parts) != 4 or parts[1] not in ('all', 'own') or parts[2] not in ('0', '1') or not parts[0]:
            raise ValueError('Invalid program read: %s takes area|all-or-own|0-or-1|actor' % LANES_ARG)
        found[parts[0]] = (parts[1], parts[2] == '1', parts[3])
        index += 2
    return rest, found


def lanes_scope_for_area(given, area, link, program_actor, by_service, key_principal=None, key_projects=None,
                         operators=None, owners=None):
    """``(scope, actor)`` an area's lanes are read with. A caller other than the web service reads at the scope the
    host's ordinary Lanes and Waiting reads give it in that area (``endpoint.lanes_scope_for``: the host route and a
    key bound to an operator read ``all``; a project-only key and any other bound key read ``own``; ``owners`` is
    the AREA's actor -> principal map: r4 (rc-6505A-r3, r4-02), the snapshot the area's identity was checked on, and
    the rule refuses (ValueError) one that does not give the actor to a bound key's principal, or any loader). The
    web service always names the scope of each
    area it asks for; an area it did not name is read as the program's own lane only, never wider. ``own`` becomes
    ``all`` for a program coordinator only when the link is ``linked`` (live, owner-accepted on both sides): the
    owner accepting the link is the consent."""
    if not by_service:
        # kittrial-5bb.650.5 r2 (review A-01): never 'all' for every host caller; the ordinary endpoint rule. r3
        # (r3-04): from review_workflow, never from endpoint, which imports fcntl; this path runs in-process too.
        from review_workflow import lanes_scope_for
        return lanes_scope_for(program_actor, operators, key_principal, owners, key_projects=key_projects,
                               bound_owner=True), program_actor
    if given is None or area not in given:
        return 'own', program_actor
    scope, elevated, actor = given[area]
    if scope == 'own' and elevated and link == 'linked':
        return 'all', actor
    return scope, actor


def lane_rows(page):
    """The lane rows of a ``lanes.read`` page, cut to LANE_ROWS_MAX: per lane its holder, whether it is idle, the
    three flags, and what it holds (task, title, state, who it waits on, expect-by, flags). ``actor`` is kept for
    the service to resolve the holder's name and is dropped there; it is never shown."""
    rows = []
    for lane in (page or {}).get('items') or []:
        if not isinstance(lane, dict) or len(rows) >= LANE_ROWS_MAX:
            continue
        held = [{'task': entry.get('task'), 'title': entry.get('title'), 'state': entry.get('state'),
                 'waiting_on': entry.get('waiting_on'), 'expect_by': entry.get('expect_by'),
                 **({'job': str(entry['job'])[:120]} if entry.get('state') == 'waiting-on-own-job' and entry.get('job') else {}),
                 'flags': list(entry.get('flags') or [])}
                for entry in (lane.get('held') or [])[:LANE_ROWS_MAX] if isinstance(entry, dict)]
        rows.append({'lane': lane.get('lane'), 'actor': lane.get('actor'), 'idle': bool(lane.get('idle')),
                     'held': held, 'held_total': len(lane.get('held') or []),
                     'waiting_too_long': bool(lane.get('waiting_too_long')),
                     'expect_by_passed': bool(lane.get('expect_by_passed')),
                     'your_move_idle': bool(lane.get('your_move_idle'))})
    return rows


def area_details(rows, lanes_flags, lane_page=None):
    """A readable area's numbers: its open tasks and its lanes' flags (lanes.read's own counts, over the lanes the
    reader's scope shows), and the lane rows behind them."""
    flags = lanes_flags or {}
    shown = lane_rows(lane_page)
    total = int((lane_page or {}).get('total') or 0)
    return {'open_tasks': sum(1 for row in rows or [] if open_task(row)), 'rows_read': len(rows or []),
            'lanes': {'waiting_too_long': int(flags.get('waiting_too_long') or 0),
                      'expect_by_passed': int(flags.get('expect_by_passed') or 0),
                      'your_move_idle': int(flags.get('your_move_idle') or 0)},
            'lanes_rows': shown, 'lanes_total': max(total, len(shown)),
            'lanes_more': LANES_MORE % (len(shown), total) if total > len(shown) else None}


def area_row(area, state, details=None):
    """One row of the areas section. Without details (not readable, or no such project) the row is the area's
    name, its link state and the one sentence: no number, no coordinator, no lane row."""
    if details is None:
        return {'area': area, 'state': state, 'visible': False, 'note': NOT_VISIBLE}
    return {'area': area, 'state': state, 'visible': True, 'open_tasks': details['open_tasks'],
            'lanes': dict(details['lanes']), 'rows_read': details['rows_read'], 'coordinators': None,
            'lanes_rows': [dict(row) for row in details.get('lanes_rows') or []],
            'lanes_total': details.get('lanes_total', 0), 'lanes_more': details.get('lanes_more')}


def citations_to(snap, program, area):
    """What an area cites of the program: ``({key: [where]}, [design pins])``. Task citations and design-section
    tokens qualified to the program (``req:<program>/KEY``), from the area's own trace snapshot."""
    from briefing import pointer_target
    cited = {}
    pins = []

    def note(pointer, where):
        project, local = pointer_target(pointer, snap.project)
        if pointer['kind'] != 'req' or project != program:
            return None
        key = local.split('@', 1)[0]
        cited.setdefault(key, []).append(where)
        return local
    for task, pointers in sorted(snap.citations().items()):
        for _where, pointer in pointers:
            note(pointer, {'area': area, 'task': task})
    for design in snap.designs():
        index = design.get('index')
        if not index:
            continue
        for heading in index['headings']:
            for pointer in snap.section_tokens(design, heading):
                local = note(pointer, {'area': area, 'design': design['scope'], 'heading': heading['anchor']})
                if local is not None and '@' in local:
                    pins.append({'area': area, 'design': design['scope'], 'heading': heading['anchor'],
                                 'token': pointer['pointer'], 'local': local})
    return cited, pins


def requirements_section(program_pointers, cited, pins, offset):
    """Program requirements no readable area of this read cites (``no-area-cites``), and area design sections that
    pin a superseded program revision (``cites-superseded-revision``). Pages of 50."""
    from briefing import parse_context_pointers
    rows = []
    for key in program_pointers.requirement_keys():
        entry = program_pointers.requirement(key)
        if entry['state'] != 'live' or entry.get('flags'):
            continue            # each accepted requirement, current and in force (trace_read.requirements_view)
        if not cited.get(key):
            rows.append({'key': key, 'title': entry.get('label'), 'reference': entry.get('reference'),
                         'flags': ['no-area-cites']})
    for pin in sorted(pins, key=lambda p: (p['local'], p['area'], p['design'], p['heading'])):
        found = parse_context_pointers('req:' + pin['local'])
        if len(found) != 1:
            continue
        resolved = program_pointers.resolve(found[0])
        if 'superseded' in (resolved.get('flags') or []):
            rows.append({'key': pin['local'].split('@', 1)[0], 'token': pin['token'], 'area': pin['area'],
                         'design': pin['design'], 'heading': pin['heading'], 'flags': ['cites-superseded-revision']})
    page = rows[offset:offset + ROWS_MAX]
    following = offset + ROWS_MAX
    return {'items': page, 'total': len(rows), 'next_offset': following if following < len(rows) else None,
            'scope': REQUIREMENTS_SCOPE}


def coverage(areas, total_areas, offset, requirements):
    """What was read: the readable areas of this page, the rows read (over the visible rows only, so a row hidden
    after the read adds nothing), and what a bound cut."""
    rows_read = sum(row.get('rows_read') or 0 for row in areas if row.get('visible'))
    linked = [row for row in areas if row['state'] == 'linked']
    readable_linked = sum(1 for row in linked if row['visible'])
    shown = offset + len(areas)
    cut = {'areas': max(0, total_areas - shown) if shown < total_areas else 0,
           'requirements': max(0, requirements['total'] - len(requirements['items']))}
    text = '%d of %d linked areas readable; %s rows read' % (readable_linked, len(linked), format(rows_read, ','))
    if total_areas > len(areas):
        text += '; areas %d-%d of %d on this page' % (offset + 1 if areas else offset, shown, total_areas)
    return {'text': text, 'linked': len(linked), 'linked_readable': readable_linked,
            'areas_on_page': len(areas), 'areas_readable': sum(1 for row in areas if row['visible']),
            'areas_total': total_areas, 'rows_read': rows_read, 'cut': cut}


def interfaces_unsettled():
    """The interfaces section when rights kept changing while the page was read: no row at all."""
    return {'state': 'unsettled', 'items': [], 'total': 0, 'next_offset': None, 'complete': False,
            'scope': INTERFACES_SCOPE, 'note': INTERFACES_UNSETTLED}


def interfaces_section(views, usage, complete, flags, offset):
    """The register as the program view shows it (kittrial-5bb.467): the entries of ``interface list`` (a draft too,
    for a reader of the program, as there), by key, pages of 50. Providers and consumers come from ``usage``, which
    holds the readable areas only, so a row never names an area the caller may not read as a provider or consumer.
    There is no count of the areas left out: with one other area a count would name it. ``attribution``,
    ``attribution_verified``, and ``pending_draft`` (with its own ``attribution`` and ``attribution_verified``) are
    program-register metadata already returned to every ``CAP_READ`` reader by ``GET /v1/projects/{pid}/interfaces``,
    so they are exempt from the provider/consumer area filter and shown directly with their verification status.
    ``flags`` is interface_records.flags over the usage and ``complete``, which withholds the flags that need every
    area when any was not read."""
    rows = []
    for view in sorted(views, key=lambda v: v.get('key') or ''):
        record = view.get('record') or view.get('proposed')
        if not isinstance(record, dict):
            continue
        key = view.get('key')
        found = [u for u in usage if u.get('key') == key]
        proposed = view.get('proposed')
        pending_draft = None
        if isinstance(proposed, dict):
            pending_attr = view.get('proposed_attribution', proposed.get('attribution'))
            pending_draft = {
                'revision': proposed.get('revision'),
                'attribution': pending_attr,
                'attribution_verified': view.get('proposed_attribution_verified') if pending_attr is not None else None,
            }
        attr = view.get('attribution', record.get('attribution'))
        rows.append({'key': key, 'name': record.get('name'), 'lifecycle': view.get('lifecycle'),
                     'revision': record.get('revision'), 'replacement': view.get('replacement'),
                     'attribution': attr,
                     'attribution_verified': view.get('attribution_verified') if attr is not None else None,
                     'pending_draft': pending_draft,
                     'flags': flags(view['record']) if view.get('record') else ['compatibility-unverified'],
                     'providers': sorted(({'area': u['project'], 'minimum': u['minimum']}
                                          for u in found if u.get('role') == 'provides'),
                                         key=lambda u: (u['area'], u['minimum'])),
                     'consumers': sorted(({'area': u['project'], 'minimum': u['minimum']}
                                          for u in found if u.get('role') == 'consumes'),
                                         key=lambda u: (u['area'], u['minimum']))})
        if view.get('proposal_origin') is not None:
            rows[-1]['proposal_origin'] = view['proposal_origin']
    page = rows[offset:offset + ROWS_MAX]
    following = offset + ROWS_MAX
    return {'state': 'ok', 'items': page, 'total': len(rows), 'next_offset': following if following < len(rows) else None,
            'complete': bool(complete), 'scope': INTERFACES_SCOPE}


def empty_section():
    return {'items': [], 'total': 0, 'next_offset': None}


def answer(program, areas, total_areas, offset, limit, requirements, decisions=None, suggestions=None,
           interfaces=None):
    """The whole answer, from what the endpoint read (no I/O)."""
    following = offset + limit
    return {'schema': 'program-view-v1', 'program': program,
            'areas': {'items': areas, 'total': total_areas,
                      'next_offset': following if following < total_areas else None},
            'interfaces': interfaces or {'state': 'not-available', 'note': INTERFACES_NOT_AVAILABLE},
            'requirements': requirements,
            'decisions': dict(decisions or empty_section(), scope=DECISIONS_SCOPE),
            'suggestions': dict(suggestions or empty_section()),
            'coverage': coverage(areas, total_areas, offset, requirements)}


# -- the glance view (kittrial-5bb.650.5; PLAN-6505 section 4 with the coordinator's ruling of 2026-12-13) --------
#: At most this many rows a list, an area; every total and count stays whole.
GLANCE_ROWS_MAX = 5
#: Exactly two things are called a stall on this view (ruling B3): a silent lane and an overdue wait. Every other
#: signal keeps its own name and carries no stall label.
STALL = 'stall'
STALL_KINDS = ('silent-lane', 'overdue-wait')
SIGNAL_KINDS = ('idle-move', 'long-wait', 'stale-wait', 'lane-fault')
#: The waits read the glance view makes of an area: whole pages of the waiting read's three groups, so the stall
#: counts are whole (the waiting read's own maximum page, waits.WAITING_LIMIT_MAX).
GLANCE_WAITS_ARGS = ('--limit', '200', '--silent-limit', '200')
NOT_READ = {'state': 'not-read'}
#: Condition 2 of the ruling: the areas the program's coordinator expects, one accepted reference entry in the
#: program project. Not a ``program.`` key: those are kept for the two link keys (program_links.write_problem).
EXPECTED_KEY = 'dashboard.expected-areas'
EXPECTED_LINE = re.compile(r'Expected areas: (%s(?:, %s)*)\Z' % (r'[a-z][a-z0-9]{1,23}', r'[a-z][a-z0-9]{1,23}'))
NOT_LINKED = 'Not linked:'


def _wait_item(wait):
    return {'task': wait.get('task'), 'title': wait.get('title'), 'lane': wait.get('lane'), 'actor': wait.get('actor'),
            'waiting_on': wait.get('waiting_on'), 'waiting_on_name': wait.get('waiting_on_name'),
            'since': wait.get('started_at'), 'age_seconds': wait.get('age_seconds'),
            'expect_by': wait.get('expect_by'), 'overdue': bool(wait.get('overdue'))}


def _oldest_first(items):
    return sorted(items, key=lambda item: (item.get('since') is not None, item.get('since') or '',
                                           str(item.get('task') or ''), str(item.get('kind') or '')))


def glance_waits(waiting):
    """The area's open waits, from one ``waits.read`` page: who waits on whom, since when, oldest first (the waiting
    read's own order), at most GLANCE_ROWS_MAX rows; ``total`` and ``overdue_count`` are the read's own."""
    waiting = waiting or {}
    return {'scope': waiting.get('scope'), 'total': int(waiting.get('total') or 0),
            'overdue_count': int(waiting.get('overdue_count') or 0),
            'items': [_wait_item(w) for w in (waiting.get('items') or [])[:GLANCE_ROWS_MAX]]}


def glance_stalls(waiting):
    """The two stalls of ruling B3 and nothing else: silent lanes (the kit's own test, waits.py, unchanged) and
    overdue waits (an open wait past its own due time, whether the waiting read files it as fresh or as stale).
    Each row carries ``label: 'stall'``."""
    waiting = waiting or {}
    silent = [dict(kind='silent-lane', label=STALL, task=s.get('task'), title=s.get('title'), lane=s.get('lane'),
                   actor=s.get('actor'), since=s.get('started_at'), age_seconds=s.get('age_seconds'))
              for s in waiting.get('silent') or []]
    stale = waiting.get('stale') or []
    overdue = [dict(_wait_item(w), kind='overdue-wait', label=STALL)
               for w in list(waiting.get('items') or []) + list(stale) if w.get('overdue')]
    for row in overdue:
        row.pop('overdue', None)
    silent_lanes = int(waiting.get('silent_count') or 0)
    overdue_waits = int(waiting.get('overdue_count') or 0) + sum(1 for w in stale if w.get('overdue'))
    # overdue_count and silent_count are whole; the stale group is counted from its page, so the count is whole
    # while that page held every stale wait (200, the waiting read's own maximum).
    complete = int(waiting.get('stale_count') or 0) <= len(stale)
    return {'scope': waiting.get('scope'), 'silent_lanes': silent_lanes, 'overdue_waits': overdue_waits,
            'total': silent_lanes + overdue_waits, 'complete': bool(complete),
            'items': _oldest_first(silent + overdue)[:GLANCE_ROWS_MAX]}


def glance_signals(waiting, lanes_page):
    """The other signals, each under its own name and never called a stall: lanes idle on their own move, long
    waits and lane faults (the lanes read's own counts) and stale waits (the waiting read's stale group)."""
    waiting, lanes_page = waiting or {}, lanes_page or {}
    flags = lanes_page.get('flags') or {}
    items = []
    for lane in lanes_page.get('items') or []:
        if not isinstance(lane, dict):
            continue
        base = {'lane': lane.get('lane'), 'actor': lane.get('actor')}
        fault = lane.get('needs_investigation')
        if fault:
            items.append(dict(base, kind='lane-fault', task=fault.get('task') if isinstance(fault, dict) else None,
                              title=None, since=fault.get('since') if isinstance(fault, dict) else None,
                              age_seconds=fault.get('age_seconds') if isinstance(fault, dict) else None))
        for held in lane.get('held') or []:
            if not isinstance(held, dict):
                continue
            held_flags = held.get('flags') or []
            if 'your_move_idle' in held_flags:
                items.append(dict(base, kind='idle-move', task=held.get('task'), title=held.get('title'),
                                  since=held.get('holder_last_write_at'),
                                  age_seconds=held.get('holder_last_write_seconds')))
            if 'waiting_too_long' in held_flags:
                items.append(dict(base, kind='long-wait', task=held.get('task'), title=held.get('title'),
                                  since=held.get('state_since'), age_seconds=held.get('state_age_seconds')))
    for wait in waiting.get('stale') or []:
        items.append({'kind': 'stale-wait', 'lane': wait.get('lane'), 'actor': wait.get('actor'),
                      'task': wait.get('task'), 'title': wait.get('title'), 'since': wait.get('started_at'),
                      'age_seconds': wait.get('age_seconds')})
    return {'scope': lanes_page.get('scope'), 'idle_moves': int(flags.get('your_move_idle') or 0),
            'long_waits': int(flags.get('waiting_too_long') or 0),
            'stale_waits': int(waiting.get('stale_count') or 0),
            'lane_faults': int(flags.get('needs_investigation') or 0),
            'items': _oldest_first(items)[:GLANCE_ROWS_MAX]}


def glance_block(waiting, lanes_page, releases=None, decisions=None, milestones=None):
    """The ``glance`` key of one readable area (PLAN-6505 section 4.3 as the ruling changed it). Built from the
    reads the caller made at the area's own scope; it reads nothing and no clock itself. ``releases`` and
    ``decisions`` are slice S2's folds and ``milestones`` slice S3's, given by the caller."""
    block = {'source': 'live', 'waits': glance_waits(waiting), 'stalls': glance_stalls(waiting),
             'signals': glance_signals(waiting, lanes_page)}
    if milestones is not None:
        block['milestones'] = milestones
    if releases is not None:
        block['releases'] = releases
    if decisions is not None:
        block['decisions'] = decisions
    return block


def glance_area_row(area, state, rows, lanes_page, block):
    """A readable area's row in the glance view: the full view's counts with no lane rows (``lanes_total`` still
    says how many lanes there are), and the glance block."""
    lanes_page = lanes_page or {}
    details = area_details(rows, lanes_page.get('flags'), None)
    details['lanes_total'] = int(lanes_page.get('total') or 0)
    details['lanes_more'] = None
    row = area_row(area, state, details)
    row['glance'] = block
    return row


def expected_areas(rows, operators):
    """Condition 2: ``{'state', 'areas'}`` from the program's accepted ``dashboard.expected-areas`` reference entry.
    ``none`` without an accepted entry (a draft counts for nothing); ``unreadable`` when its statement is not
    exactly the one line ``Expected areas: a, b, ...`` (host project names, at most AREAS_MAX, none twice): never
    guessed."""
    import reference_records
    entries, _incomplete = reference_records.catalog(rows or [], operators)
    found = [entry for entry in entries if isinstance(entry, dict) and entry.get('key') == EXPECTED_KEY]
    # r2 (A-06): the catalog's selected record is the newest revision with LIVE acceptance evidence; a newer
    # revision with only inert evidence (``acceptance_inert``) or a newer draft does not unseat it. A draft-only,
    # conflicted or malformed entry has no accepted state and still counts for nothing.
    accepted = [entry for entry in found if entry.get('state') == 'accepted' and isinstance(entry.get('record'), dict)]
    if not accepted:
        return {'state': 'none', 'areas': []}
    statement = accepted[0]['record'].get('statement')
    match = EXPECTED_LINE.fullmatch(statement) if isinstance(statement, str) else None
    areas = match.group(1).split(', ') if match else []
    if match is None or len(areas) != len(set(areas)) or len(areas) > AREAS_MAX:
        return {'state': 'unreadable', 'areas': []}
    return {'state': 'ok', 'areas': areas}


def order_by_expected(page, expected):
    """The cards of one page in the expected line's order first, then the rest by name (condition 3: the program's
    entry order is by name, so it cannot carry the PM's order; the line can). Paging itself is unchanged."""
    wanted = list((expected or {}).get('areas') or [])
    rank = {area: index for index, area in enumerate(wanted)}
    return sorted(page, key=lambda entry: (0, rank[entry[0]]) if entry[0] in rank else (1, entry[0]))


def not_linked(expected, sides, states):
    """The "Not linked:" names: each expected area whose link on this read is not ``linked``. ``sides`` is the
    program's own side of every entry ({area: 'in', 'left', None}); ``states`` the link state of each area read on
    this page. An area with no entry, or whose program side is not in, is named from the program's records alone;
    one read on this page by its state; one that reads ``not-checked`` (nothing known of it) is not named."""
    if (expected or {}).get('state') != 'ok':
        return []
    named = []
    for area in expected['areas']:
        if area in states:
            if states[area] not in ('linked', 'not-checked'):
                named.append(area)
        elif sides.get(area) != 'in':
            named.append(area)
    return named


def glance_answer(program, areas, total_areas, offset, limit, expected, missing):
    """The whole glance answer (no I/O): the areas, the expected areas and the "Not linked:" names, and the full
    view's other sections as ``not-read``."""
    following = offset + limit
    requirements = {'state': 'not-read', 'items': [], 'total': 0, 'next_offset': None}
    return {'schema': 'program-view-v1', 'view': 'glance', 'program': program,
            'areas': {'items': areas, 'total': total_areas,
                      'next_offset': following if following < total_areas else None},
            'expected': {'state': (expected or {}).get('state', 'none'), 'areas': list((expected or {}).get('areas') or []),
                         'label': NOT_LINKED, 'not_linked': list(missing or [])},
            'interfaces': dict(NOT_READ), 'requirements': requirements, 'decisions': dict(NOT_READ),
            'suggestions': dict(NOT_READ), 'coverage': coverage(areas, total_areas, offset, requirements)}


# -- slice S2: releases and decisions not adopted (kittrial-5bb.650.5; ruling B4, Q10) ------------------------------
#: B4: a recent release is one recorded in the last ``releases_days`` days (default 14), at most 10 rows, newest
#: first. The other lists keep GLANCE_ROWS_MAX.
RELEASES_DAYS = 14
RELEASES_DAYS_MAX = 365
RELEASE_ROWS_MAX = 10
NO_RELEASES = 'no releases recorded'
RELEASES_ARG = '--releases-days'


def split_glance_args(args):
    """``(the other arguments, releases_days)``: ``--releases-days N`` (1..365) at most once, for the glance view
    only (checked by :func:`check_view`'s caller). Kept apart from :func:`parse_args` as ``--view`` is."""
    rest, days, index = [], None, 0
    args = list(args)
    while index < len(args):
        if args[index] != RELEASES_ARG:
            rest.append(args[index])
            index += 1
            continue
        value = args[index + 1] if index + 1 < len(args) else ''
        if days is not None or not value.isdigit() or len(value) > 3 or not 1 <= int(value) <= RELEASES_DAYS_MAX:
            raise ValueError('Invalid program read: %s takes a whole number of days from 1 to %d, once'
                             % (RELEASES_ARG, RELEASES_DAYS_MAX))
        days = int(value)
        index += 2
    return rest, days


def ordinary_task(row):
    """The task routes' rule for a row a fold may count (web_lifecycle.task_state): not a merge slot and not a
    record anchor (kittrial-5bb.650.5 r2, review A-04)."""
    from coordination import is_merge_slot
    from reserved_comments import is_record_anchor
    return not is_merge_slot(row) and not is_record_anchor(row)


def glance_releases(rows, now, days=RELEASES_DAYS):
    """The area's recent releases (ruling B4, Q10): one row per release and environment, from the trusted
    ``deployed=passed`` facts of ``lifecycle.scoped_evidence`` (an untrusted or voided fact gives no row), dated by
    the ``created_at`` of the newest such event (when Orchestra recorded it, not proof of a deploy), with how many
    tasks it covers and how many of them ``lifecycle.environment_liveness`` reads as still live there. No evidence
    pointer and no issuer name. Newest first, RELEASE_ROWS_MAX rows; ``total`` counts the window whole and
    ``older`` the releases before it."""
    import lifecycle
    from datetime import timedelta
    recorded = {str(row.get('id')): str(row.get('created_at') or '') for row in rows or []
                if isinstance(row, dict) and row.get('issue_type') == 'event'}
    internal = {row.get('id') for row in rows or [] if isinstance(row, dict) and row.get('issue_type') != 'event'
                and not ordinary_task(row)}
    groups = {}
    for entry in lifecycle.scoped_evidence(rows or [], ('deployed', lifecycle.LIVE)):
        if entry['id'] in internal:
            continue                    # r2 (A-04): an internal row is no task of a release
        for scope in entry['scopes']:
            fact = scope.get('deployed') or {}
            release, environment = scope['scope'].get('release_id'), scope['scope'].get('environment')
            if fact.get('value') != 'passed' or not release or not environment:
                continue
            group = groups.setdefault((release, environment), {'tasks': {}, 'recorded_at': ''})
            group['tasks'][entry['id']] = entry['scopes']
            group['recorded_at'] = max(group['recorded_at'], recorded.get(fact.get('event_id'), ''))
    floor = (now - timedelta(days=days)).astimezone(now.tzinfo).isoformat().replace('+00:00', 'Z')
    items, older = [], 0
    for (release, environment), group in groups.items():
        if not group['recorded_at'] or _moment_text(group['recorded_at']) < _moment_text(floor):
            older += 1
            continue
        live = 0
        for scopes in group['tasks'].values():
            where, value = lifecycle.environment_liveness(scopes, environment)
            if where is not None and value in ('live', 'deployed') and where['scope'].get('release_id') == release:
                live += 1
        tasks = len(group['tasks'])
        items.append({'release_id': release, 'environment': environment, 'recorded_at': group['recorded_at'],
                      'tasks': tasks, 'live_tasks': live,
                      'liveness': 'live' if live == tasks else 'partly-live' if live else 'superseded'})
    items.sort(key=lambda r: (_moment_text(r['recorded_at']), r['release_id'], r['environment']), reverse=True)
    return {'state': 'ok' if groups else 'none', 'note': None if groups else NO_RELEASES,
            'window_days': days, 'total': len(items), 'older': older, 'items': items[:RELEASE_ROWS_MAX]}


def _moment_text(text):
    """A recorded moment as comparable UTC text ('' when it does not parse)."""
    from datetime import datetime, timezone
    try:
        moment = datetime.fromisoformat(str(text).replace('Z', '+00:00'))
    except ValueError:
        return ''
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')


def program_decisions_of(program_rows, program, state, operators, journals=None):
    """The program's decisions as ``decisions_section`` builds them, once a read: ``(decisions, chains, superseded)``."""
    import program_decisions as pd
    decisions = [d for d in (pd.program_decision(row, program, state, operators, journals)
                             for row in program_rows or []) if d]
    decisions.sort(key=lambda d: d['id'])
    by_id = {d['id']: d for d in decisions}
    for decision in decisions:
        pd.check_supersession(decision, by_id.get(decision['supersedes']))
    links = pd.chains(decisions)
    superseded = {old for chain in links.values() for old in chain[:1]}
    return decisions, links, superseded


def glance_decisions(decided, program, area, area_rows, state, operators, journals=None):
    """``{'not_adopted'}``: the program's decisions that count, are not superseded, bind this area and read anything
    but ``adopted`` for it, by ``program_decisions.area_state``, the full view's own rule, on the rows in hand."""
    import program_decisions as pd
    decisions, links, superseded = decided
    count = 0
    for decision in decisions:
        if decision['flags'] or decision['id'] in superseded or area not in decision['binds']:
            continue
        found = pd.area_state(decision, links[decision['id']], program, area, area_rows, state, operators, journals)
        if found.get('state') != 'adopted':
            count += 1
    return {'not_adopted': count}


# -- slice S3: milestones (kittrial-5bb.650.5; ruling B2, option A) -------------------------------------------------
#: A milestone is an open epic whose description carries this one whole line (PLAN-6505 section 3.1).
TARGET_LABEL = 'Target:'
TARGET_LINE = re.compile(r'Target: ([0-9]{4}-[0-9]{2}-[0-9]{2})\Z')
TITLE_MAX = 200


def target_line(row):
    """(state, date) of a row's ``Target:`` line, read as ``program_decisions.lines`` reads the decision lines: a
    whole line anywhere in the description, at most once. ``('none', None)`` when there is no such line;
    ``('unreadable', None)`` when a line starts with the label but does not read exactly as a real calendar date,
    or when there are two. A date is never guessed."""
    from datetime import date
    description = row.get('description') if isinstance(row, dict) else None
    if not isinstance(description, str):
        return 'none', None
    found, problem = None, False
    for line in description.split('\n'):
        line = line.rstrip('\r')
        if not line.startswith(TARGET_LABEL):
            continue
        match = TARGET_LINE.fullmatch(line)
        if match is None or found is not None:
            problem = True
            continue
        try:
            date.fromisoformat(match.group(1))
        except ValueError:
            problem = True
            continue
        found = match.group(1)
    if problem:
        return 'unreadable', None
    return ('ok', found) if found is not None else ('none', None)


def glance_milestones(rows, now):
    """The ``milestones`` list of one readable area: each open epic with a ``Target:`` line, nearest target first
    and an unreadable line last, at most GLANCE_ROWS_MAX rows, ``total`` whole. ``children_open`` and
    ``children_total`` count the rows that name the epic as their parent (``parent-child``), work rows only (no
    event or gate). ``overdue`` is a readable target before ``now``'s UTC day. A row shows its id, title (cut),
    target, the state of its line and its ``updated_at``; nothing else of it, so not who wrote the date."""
    from decision_attest import NOT_WORK_TYPES
    rows = [row for row in rows or [] if isinstance(row, dict) and isinstance(row.get('id'), str)
            and ordinary_task(row)]     # r2 (A-04): the task routes' rule, for the epics and their children
    children = {}
    for row in rows:
        if row.get('issue_type') in NOT_WORK_TYPES:
            continue
        for dep in row.get('dependencies') or []:
            if isinstance(dep, dict) and dep.get('type') == 'parent-child' and isinstance(dep.get('depends_on_id'), str):
                counts = children.setdefault(dep['depends_on_id'], [0, 0])
                counts[1] += 1
                if row.get('status') != 'closed':
                    counts[0] += 1
    from datetime import timezone
    today = now.astimezone(timezone.utc).date().isoformat()
    items = []
    for row in rows:
        if row.get('issue_type') != 'epic' or row.get('status') == 'closed':
            continue
        state, target = target_line(row)
        if state == 'none':
            continue
        open_children, all_children = children.get(row['id'], (0, 0))
        title = row.get('title') if isinstance(row.get('title'), str) else ''
        items.append({'id': row['id'], 'title': title[:TITLE_MAX], 'target': target, 'target_state': state,
                      'updated_at': row.get('updated_at'), 'children_open': open_children,
                      'children_total': all_children, 'overdue': target is not None and target < today})
    items.sort(key=lambda item: (item['target'] is None, item['target'] or '', item['id']))
    return {'state': 'ok', 'total': len(items), 'items': items[:GLANCE_ROWS_MAX]}


# -- slice S4: owner to-dos per area, added by the web service (kittrial-5bb.650.5; ruling Q5) -----------------------
#: One read of the to-do list per area: its own page size at most (``owner_todos.list_todos`` takes 1 to 50).
TODO_READ_LIMIT = 50
OWNER_TODOS_ON_THE_WEB = 'Owner to-dos are shown on the web page.'


def glance_owner_todos(page, unavailable=False):
    """The ``owner_todos`` list of one readable area, from ONE answer of ``OwnerTodos.list_todos`` for this caller
    and this area (so the to-do's own audience decides every row, ruling Q5), open to-dos only. ``open`` counts the
    rows that answer gave (at most TODO_READ_LIMIT; ``open_more`` says the list goes on), ``overdue`` those flagged
    overdue in it. ``page`` None (no ledger, or the read was refused) is the empty block, the same as an area with
    no to-do for this caller; ``unavailable`` (a damaged ledger) is that block with ``state: 'unavailable'``."""
    rows = [] if not isinstance(page, dict) else [row for row in page.get('items') or [] if isinstance(row, dict)]
    items = [{'id': row.get('id'), 'title': row.get('title'), 'horizon': row.get('horizon'),
              'due_at': row.get('due_at'), 'overdue': bool(row.get('overdue')),
              'raised_by': (row.get('raiser') or {}).get('name')} for row in rows]
    return {'state': 'unavailable' if unavailable else 'ok', 'open': len(items),
            'open_more': bool(isinstance(page, dict) and page.get('next_cursor')),
            'overdue': sum(1 for item in items if item['overdue']), 'items': items[:GLANCE_ROWS_MAX]}
