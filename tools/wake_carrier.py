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
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from http_authority import file_lock
from http_client import Client, HttpApiError
from tools.nudge.supervisor import Refused, open_config
from wake_delivery import Carrier, Desktop, ParkedLane


def foreground(carrier, *, clock=time.monotonic, sleep=time.sleep):
    """A continuous foreground feed with 20-minute renewal and bounded reconnects."""
    while True:
        deadline = clock() + 1200
        while clock() < deadline:
            try:
                carrier.pass_once()
            except HttpApiError as error:
                if error.status in (401, 403, 404):
                    raise
            except OSError:
                pass
            remaining = deadline - clock()
            if remaining > 0:
                sleep(min(30, remaining))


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
    client = Client(config['server'], timeout=25).use_credential(config['token'])
    carrier = Carrier(client.request, config['project'], adapters)
    with file_lock(path.with_name(path.name + '.lock'), timeout=0):
        foreground(carrier)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
    except (HttpApiError, Refused, OSError, ValueError, ImportError, KeyError, TypeError, AttributeError):
        print('Wake carrier stopped. Check the local enrollment and the Kit carrier authorization.', file=sys.stderr)
        sys.exit(2)
