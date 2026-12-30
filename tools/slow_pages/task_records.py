"""Extra invented record histories and closed integrations for task detail measurements."""
import itertools

import capability_records as capabilities
import lifecycle
import lifecycle_voids as voids
import proposal_records as proposals
import reference_records as references
import requirement_records as requirements
from requirements import canonical_bytes, content_hash


def catalogs(factor):
    """Ten genuine revisions per record, split evenly over the four families."""
    for i in range(75 * factor):
        for kind in ('reference', 'capability', 'proposal', 'requirement'):
            task = 'orch00-%s-%04d' % (kind, i)
            key = 'sample.panel%d' % i if kind != 'proposal' else proposals.key_for(task)
            title = 'Panel %d' % i
            labels = [kind, kind + '-key:' + key]
            if kind in ('reference', 'capability'):
                labels[1] = (references if kind == 'reference' else capabilities).key_label(key)
                labels.append(kind + ':draft')
            comments = []
            for revision in range(1, 11):
                timestamp = '2026-12-01T00:00:%02dZ' % revision
                text = ('Panel %d, revision %d. ' % (i, revision) + 'Measure the blue strip again. ' * 65)
                if kind == 'reference':
                    fields = dict(key=key, title=title, statement=text[:1520].strip(), owner='account:u-0001',
                                  authority=dict(type='repo-path', path='docs/panels.md', commit='1'*40,
                                                 anchor='panels'), tags=['section-2'])
                    prefix = references.ENTRY_PREFIX
                    record = references.entry_record(fields, revision, 'draft')
                elif kind == 'capability':
                    fields = dict(key=key, name=title, summary=text[:1190].strip(), tags=['section-2'],
                                  code=['panels.py::measure_strip_%02d' % n for n in range(12)],
                                  tests=['tests/test_panels.py'], anchors=['docs/panels.md#measure'])
                    prefix = capabilities.ENTRY_PREFIX
                    record = capabilities.entry_record(fields, revision, 'draft')
                elif kind == 'proposal':
                    fields = dict(text=text[:1560].strip(), target=dict(kind='requirement-area', area='section-2'))
                    prefix = proposals.REVISION_PREFIX
                    record = proposals.revision_record(fields, task, revision, 'account:u-0001', key, None, timestamp)
                else:
                    fields = dict(key=key, title=title, description=text[:1740].strip(), kind=kind,
                                  acceptance_state='draft')
                    prefix = requirements.REVISION_PREFIX
                    record = requirements.requirement_record(fields, task, revision)
                comments.append(dict(id='%s-r%02d' % (task, revision), issue_id=task, author='account:u-0001',
                                     text=prefix + canonical_bytes(record).decode(), created_at=timestamp))
            yield dict(id=task, issue_type='task', status='closed', title=title, labels=labels, comments=comments)


def integrations(factor):
    """Use closed generated tasks without an existing event. Void each hundredth fact."""
    tasks = (i for i in itertools.count(1500) if i % 4)
    for n in range(1, 2000 * factor + 1):
        tid = 'orch00-t%05d' % next(tasks)
        scope = dict(source_commit='a' * 40, integration_commit='%040x' % n,
                     release_id='', environment='synthetic')
        labels = ['integrated:passed', 'lifecycle-scope:' + content_hash(scope)]
        task = dict(id=tid, labels=labels, status='closed', issue_type='task', comments=[])
        payload = dict(schema_version=1, operation_id='measured-%d' % n, task=tid, dimension='integrated',
                       value='passed', scope=scope, actor='operator', evidence=['panel check'], provenance='performed')
        lifecycle.validate_payload(payload)
        event = dict(id=tid+'.1', issue_type='event', title='State change: integrated → passed',
                     description='Set integrated to passed\n\nReason: ' + lifecycle.PREFIX + canonical_bytes(payload).decode(),
                     created_by='operator', created_at='2026-11-01T00:00:01Z',
                     dependencies=[dict(type='parent-child', depends_on_id=tid)])
        entry = None
        if n % 100 == 0:
            correction = dict(schema_version=1, operation='void', operation_id='correction-%d' % n,
                              actor='operator', reason='Panel sample withdrawn', evidence=['second pass'],
                              binding=voids.event_binding(event), target_void=None)
            entry = dict(schema_version=1, payload=correction, sha256=content_hash(correction),
                         comment_id='void-%d' % n, created_at='2026-11-01T00:00:02Z')
            voids.validate_entry(entry)
            task['comments'].append(dict(id=entry['comment_id'], issue_id=tid, author='operator',
                                         created_at=entry['created_at'], text=voids.PREFIX + canonical_bytes(correction).decode()))
        yield task, event, entry


def fill(root, factor, generator):
    """Add to the largest project of a fresh synthetic installation only."""
    pid = generator.PROJECTS[0]
    issues, labels, comments, edges, entries = [], [], [], [], []

    def collect(row, when):
        tid = row['id']
        issues.append((tid, row['title'], row.get('description', ''), '', '', '', 'closed', 2,
                       row['issue_type'], None, when, row.get('created_by', 'author'), when, when))

    def related(row):
        labels.extend((row['id'], label) for label in row['labels'])
        for c in row['comments']:
            comments.append((c['id'], row['id'], c['author'], c['text'], c['created_at'][:19].replace('T', ' ')))

    for row in catalogs(factor):
        collect(row, '2026-12-01 00:00:00')
        related(row)
    for task, event, entry in integrations(factor):
        related(task)
        when = event['created_at'][:19].replace('T', ' ')
        collect(event, when)
        edges.append((event['id'] + '-p', event['id'], task['id'], 'parent-child', when, event['created_by']))
        if entry:
            entries.append(entry)
    for table, rows in [('issues', issues), ('labels', labels), ('comments', comments), ('dependencies', edges)]:
        generator.insert(root, pid, table, rows)
    generator.admin.sql(root, "USE orch00; CALL DOLT_COMMIT('-Am', 'Add synthetic task evidence');", timeout=300)
    for entry in entries:
        voids.publish(root / 'projects' / pid, entry)
    return dict(records=300*factor, revisions=3000*factor, integrations=2000*factor, corrections=len(entries))
