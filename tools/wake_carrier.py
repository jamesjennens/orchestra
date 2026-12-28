#!/usr/bin/env python3
"""Run a locally enrolled wake carrier in the foreground."""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('wake_carrier.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import importlib
import json
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from client import server_text
from http_client import Client, HttpApiError
from tools.nudge.supervisor import Refused, open_config
from wake_delivery import Carrier, Desktop, ParkedLane


@contextmanager
def carrier_lock(path):
    """Take the carrier's private POSIX lock on the opened file itself."""
    if os.name != 'posix' or not hasattr(os, 'O_NOFOLLOW'):
        raise Refused('The wake carrier requires a POSIX private lock')
    import fcntl

    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        raise Refused('The wake carrier lock could not be opened safely') from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise Refused('The wake carrier lock must be your regular file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused('The wake carrier lock is unavailable') from None
        yield
    finally:
        os.close(fd)


def tell(line):
    """One line for the operator. A stderr that is gone does not stop the carrier."""
    try:
        print('Wake carrier: ' + line, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def one_line(text, secret=None):
    """Server text as one bounded line of what the client prints of a server, without this carrier's credential."""
    text = str(text)
    if secret:
        text = text.replace(secret, '(credential)')
    return server_text(' '.join(text.split())[:200]).encode('ascii', 'backslashreplace').decode('ascii')


def foreground(carrier, *, sleep=time.sleep, secret=None):
    """Keep the foreground carrier running at the feed's bounded cadence.

    What the service cannot serve or take is said on stderr when it begins and when it is over, not at each pass.
    An error that ends the carrier comes after the lines of its last pass.
    """
    told = set()

    def report(name, error, begins, over):
        if error and name not in told:
            told.add(name)
            tell(begins % one_line(error, secret))
        elif not error and name in told:
            told.remove(name)
            tell(over)

    while True:
        delay = 30
        try:
            try:
                delay = carrier.pass_once()
            finally:
                report('feed', carrier.feed_error, 'the feed is incomplete: %s', 'the feed names no error any more')
                report('outcome', carrier.outcome_error, 'an outcome is refused for now, kept and tried again: %s',
                       'no outcome is refused any more')
                for stopped in carrier.claim_changes:
                    report('full', stopped, 'no new wake is claimed: %s', 'new wakes are claimed again')
        except HttpApiError as error:
            if error.status in (401, 403, 404):
                raise
        except OSError:
            pass
        sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args(argv)
    path = args.config.absolute()
    with open_config(path) as handle:
        config = json.load(handle)
    adapters = {}
    if config.get('desktop_module'):
        module = importlib.import_module(config['desktop_module'])
        adapters['desktop'] = Desktop(config['desktop_bindings'], module.send, module.verify)
    if config.get('parked_module'):
        module = importlib.import_module(config['parked_module'])
        adapters['parked'] = ParkedLane(config['parked_recipient'], module.idle_claim, module.resume_if_idle)
    if config.get('inbox_bindings'):
        from overdue_inbox import Inbox
        adapters['inbox'] = Inbox(config['inbox_bindings'], max_bytes=config.get('inbox_max_bytes', 65536))
    client = Client(config['server'], timeout=25).use_credential(config['token'])
    carrier = Carrier(client.request, config['project'], adapters)
    with carrier_lock(path.with_name(path.name + '.lock')):
        foreground(carrier, secret=config['token'])


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
    except (HttpApiError, Refused, OSError, ValueError, ImportError, KeyError, TypeError, AttributeError):
        print('Wake carrier stopped. Check the local enrollment and the Kit carrier authorization.', file=sys.stderr)
        sys.exit(2)
