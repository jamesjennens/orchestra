"""Overdue episode tracking and the private local inbox for enrolled actors.

All state changes must be made under the service store lock and persisted together
with the wake queue. A partial snapshot must never retire a crossing.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('overdue_inbox.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)

import os
import re
import stat
from pathlib import Path

_TASK = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}\Z')
DEFAULT_THRESHOLD_MINUTES = 45


def crossing_source(key, marker):
    """A stable episode identity that contains the computed threshold time."""
    stamp = marker['crossed_at'].replace(':', '')
    return key + ':' + str(marker['generation']) + '@' + stamp


def crossings(state, project, actor, items, threshold, *, complete, now=None, retained=None, observed_at=None):
    if type(threshold) is not int or not 1 <= threshold <= 10080:
        raise ValueError('threshold must be whole minutes in 1..10080')
    if not complete:
        return []
    import json
    from datetime import datetime, timedelta, timezone
    observed = observed_at if observed_at is not None else now
    if observed is None:
        raise ValueError('An observation time is required')
    observed_time = datetime.fromtimestamp(observed, timezone.utc)
    from waits import _parse_moment
    prefix = json.dumps([project, actor], separators=(',', ':')) + ':'
    if now is not None and retained is not None:
        for old_key, old in list(state.items()):
            if not isinstance(old_key, str) or not isinstance(old, dict):
                continue
            if (old_key.startswith(prefix) and not old.get('active') and old.get('ended_at') is not None
                    and now - old['ended_at'] >= 86400 and not retained(old_key, old)):
                del state[old_key]
    current = set()
    uncertain_tasks = set()
    result = []
    for item in items:
        task, source, since, age = (item.get(k) for k in ('task', 'source', 'since', 'age_seconds'))
        if not isinstance(task, str) or not _TASK.fullmatch(task):
            continue
        since_time = _parse_moment(since) if isinstance(since, str) else None
        if ((source is not None and not isinstance(source, str)) or since_time is None):
            uncertain_tasks.add(task)
            continue
        episode = ['source', source] if source else ['since', since]
        key = prefix + json.dumps([task, episode], separators=(',', ':'))
        current.add(key)
        if key in state and not isinstance(state[key], dict):
            continue
        if type(age) is not int or age < 0:
            continue
        eligible = age >= threshold * 60 and since_time + timedelta(minutes=threshold) <= observed_time
        if key not in state and eligible:
            state[key] = {'project': project, 'recipient': actor, 'task': task, 'source': source,
                          'since': since, 'active': True, 'generation': 1,
                          'crossed_at': (since_time + timedelta(minutes=threshold)).astimezone(timezone.utc)
                          .isoformat().replace('+00:00', 'Z'),
                          'observed_at': observed_time.isoformat().replace('+00:00', 'Z')}
        elif key in state and not state[key].get('active') and eligible:
            state[key]['active'] = True
            state[key]['generation'] += 1
            state[key]['crossed_at'] = (since_time + timedelta(minutes=threshold)).astimezone(timezone.utc)\
                .isoformat().replace('+00:00', 'Z')
            state[key]['observed_at'] = observed_time.isoformat().replace('+00:00', 'Z')
            state[key].pop('ended_at', None)
            state[key].pop('appended', None)
            state[key].pop('delivered', None)
        if key in state and state[key].get('active') and not state[key].get('delivered'):
            result.append(dict(project=project, recipient=actor, task=task,
                               source=crossing_source(key, state[key]),
                               reason='owed-threshold', due_at=None, age_seconds=age,
                               crossed_at=state[key]['crossed_at'], observed_at=state[key]['observed_at']))
    if complete:
        for key in list(state):
            if not isinstance(key, str) or not isinstance(state[key], dict):
                continue
            if (key.startswith(prefix) and key not in current and state[key].get('active')
                    and state[key].get('task') not in uncertain_tasks):
                state[key]['active'] = False
                if now is not None:
                    state[key]['ended_at'] = now
    return result


def inbox_enabled(settings):
    return settings.get('enabled') is True


def gaps(items):
    from waits import _parse_moment
    found = []
    for row in items:
        if not isinstance(row, dict):
            continue
        task, since, age = row.get('task'), row.get('since'), row.get('age_seconds')
        if (isinstance(task, str) and _TASK.fullmatch(task)
                and (not isinstance(since, str) or _parse_moment(since) is None
                     or type(age) is not int or age < 0)):
            found.append({'task': task, 'reason': 'unknown-age'})
    return found


def _safe_info(fd, directory=False):
    info = os.fstat(fd)
    if ((not stat.S_ISDIR(info.st_mode) if directory else not stat.S_ISREG(info.st_mode))
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError('Inbox path must be private and owned by the actor')
    # A POSIX ACL can grant access despite mode bits; refuse extended ACLs.
    if hasattr(os, 'listxattr') and any('posix_acl' in name for name in os.listxattr(fd)):
        raise ValueError('Inbox paths must not have access ACLs')
    return info


class InboxUnavailable(ValueError):
    """The append failed before any write could begin."""


def append_inbox(root, task, age, *, enabled=False, max_bytes=65536):
    started = [False]
    try:
        return _append_inbox(root, task, age, enabled=enabled, max_bytes=max_bytes, started=started)
    except (OSError, ValueError) as error:
        if started[0]:
            raise
        raise InboxUnavailable(str(error)) from error


def _append_inbox(root, task, age, *, enabled, max_bytes, started):
    try:
        import fcntl
    except ImportError:
        raise ValueError('The inbox writer requires POSIX file locking') from None
    if not enabled:
        raise ValueError('Inbox delivery is disabled')
    if not isinstance(task, str) or not _TASK.fullmatch(task) or type(age) is not int or age < 0:
        raise ValueError('A task id and nonnegative integer age are required')
    if type(max_bytes) is not int or not 1 <= max_bytes <= 1048576:
        raise ValueError('Invalid inbox size cap')
    line = ('%s %d\n' % (task, age)).encode('ascii')
    if len(line) > max_bytes:
        raise ValueError('Inbox record exceeds size cap')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    dfd = os.open(root, flags)
    try:
        _safe_info(dfd, directory=True)
        lock = os.open('.inbox.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0), 0o600, dir_fd=dfd)
        try:
            _safe_info(lock)
            fcntl.flock(lock, fcntl.LOCK_EX)
            fd = os.open('inbox', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0), 0o600, dir_fd=dfd)
            try:
                info = _safe_info(fd)
                if info.st_size + len(line) > max_bytes:
                    # Refuse unsafe previous rotation targets rather than replace them.
                    try:
                        old = os.open('inbox.1', os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0), dir_fd=dfd)
                    except FileNotFoundError:
                        pass
                    else:
                        try:
                            _safe_info(old)
                        finally:
                            os.close(old)
                        os.unlink('inbox.1', dir_fd=dfd)
                    os.close(fd)
                    fd = -1
                    if info.st_size > max_bytes:
                        os.unlink('inbox', dir_fd=dfd)
                    else:
                        os.rename('inbox', 'inbox.1', src_dir_fd=dfd, dst_dir_fd=dfd)
                    fd = os.open('inbox', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0),
                                 0o600, dir_fd=dfd)
                    _safe_info(fd)
                started[0] = True
                if os.write(fd, line) != len(line):
                    raise OSError('Short inbox append')
                os.fsync(fd)
            finally:
                if fd != -1:
                    os.close(fd)
        finally:
            os.close(lock)
    finally:
        os.close(dfd)
    return Path(root) / 'inbox'


def delivery_result(state, project, actor, task, result):
    import json
    key = json.dumps([project, actor, task], separators=(',', ':'))
    if result == 'appended' or (result == 'accepted' and state.get(key) == 'no-live-carrier'):
        state.pop(key, None)


def undelivered(state, project, actor, task):
    import json
    value = state.get(json.dumps([project, actor, task], separators=(',', ':'))) if isinstance(state, dict) else None
    return value if value in ('no-live-carrier', 'enrollment-ended') else None


def inactive(rows, project, actor, task):
    """Only a terminal inactive carrier receipt can establish this status."""
    events = [row for row in rows.values() if isinstance(row, dict)
              and (row.get('project'), row.get('recipient'), row.get('task')) == (project, actor, task)
              and row.get('state') in ('inactive', 'accepted')]
    if not events:
        return False
    newest = max(events, key=lambda row: (row.get('finished_at', row.get('accepted_at', row.get('created_at', 0))),
                                          row.get('id', '')))
    return newest.get('state') == 'inactive' and newest.get('result') == 'inactive'


class Inbox:
    """A private carrier adapter; append reports no claim about session liveness."""

    def __init__(self, bindings, *, max_bytes=65536, registry_dir=None):
        if type(max_bytes) is not int or not 1 <= max_bytes <= 1048576:
            raise ValueError('Invalid inbox size cap')
        if not isinstance(bindings, dict) or not bindings:
            raise ValueError('Inbox bindings are required')
        uids = []
        for actor, entry in bindings.items():
            if (not isinstance(actor, str) or not actor or len(actor) > 160 or not isinstance(entry, dict)
                    or type(entry.get('uid')) is not int or not isinstance(entry.get('path'), str)
                    or not os.path.isabs(entry['path'])):
                raise ValueError('Inbox bindings must name actors, Unix users and absolute directories')
            uids.append(entry['uid'])
        if len(set(uids)) != len(uids):
            raise ValueError('Each inbox actor needs a distinct Unix user')
        if len(bindings) != 1 or uids[0] != os.getuid():
            raise ValueError('Run one carrier under the dedicated inbox actor Unix user')
        if registry_dir is None:
            import pwd
            registry_dir = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, '.orchestra')
        self._bind_user(next(iter(bindings)), registry_dir)
        self.bindings = dict(bindings)
        self.max_bytes = max_bytes

    @staticmethod
    def _bind_user(actor, registry_dir):
        import json
        import record_json
        try:
            import fcntl
        except ImportError:
            raise ValueError('The inbox writer requires POSIX file locking') from None
        dfd = os.open(registry_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0))
        try:
            _safe_info(dfd, directory=True)
            lock = os.open('.inbox-binding.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0), 0o600, dir_fd=dfd)
            try:
                _safe_info(lock)
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    fd = os.open('inbox-binding.json', os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0), dir_fd=dfd)
                except FileNotFoundError:
                    import secrets
                    temporary = '.inbox-binding-' + secrets.token_hex(16)
                    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=dfd)
                    try:
                        try:
                            _safe_info(fd)
                            data = json.dumps({'actor': actor}, separators=(',', ':')).encode('utf-8')
                            if os.write(fd, data) != len(data):
                                raise OSError('Short inbox binding write')
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                        os.link(temporary, 'inbox-binding.json', src_dir_fd=dfd, dst_dir_fd=dfd,
                                follow_symlinks=False)
                    finally:
                        os.unlink(temporary, dir_fd=dfd)
                    os.fsync(dfd)
                else:
                    try:
                        info = _safe_info(fd)
                        if info.st_size > 1024:
                            raise ValueError('Inbox user binding is damaged')
                        try:
                            data = record_json.loads(os.read(fd, 1025).decode('utf-8'))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            raise ValueError('Inbox user binding is damaged') from None
                        if data != {'actor': actor}:
                            raise ValueError('This Unix user already belongs to another inbox actor')
                    finally:
                        os.close(fd)
            finally:
                os.close(lock)
        finally:
            os.close(dfd)

    def deliver_offer(self, offer):
        from pathlib import Path
        entry = self.bindings.get(offer.get('recipient'))
        if entry is None or entry['uid'] != os.getuid() or offer.get('unix_uid') != entry['uid']:
            return 'unsupported'
        if offer.get('reason') != 'owed-threshold':
            return 'unsupported'
        try:
            append_inbox(Path(entry['path']), offer.get('task'), offer.get('age_seconds'),
                         enabled=True, max_bytes=self.max_bytes)
        except InboxUnavailable:
            return 'unavailable'
        except (OSError, ValueError):
            # It may have appended before fsync or acknowledgement failed.
            # Do not retry an outcome whose effect is unknown.
            return 'unknown'
        return 'appended'


if __name__ == '__main__':
    import argparse
    argparse.ArgumentParser(description='Private inbox and overdue crossing support module').parse_args()
