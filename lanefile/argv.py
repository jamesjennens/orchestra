"""The per-account helper argv and the helper pin check (kittrial-5bb.678 PLAN-678-r7 4.1, 4.3 and 9; round 4).

The argv is the 4.3 constant. Names, roots and limits never appear in it: they travel on stdin. The only remote command
is ``sudo -n -u <account> /usr/bin/python3 -I -S -c <LANE_READ_SOURCE>``; the account is the lane map's, validated as a
plain unix name and never ``root``. ``launch_allowed`` is the 4.1 ``helper_sha256`` check before every launch: a source
whose sha differs from the kit pin or the koopa config pin refuses the launch and spools ONE ``helper-pin-mismatch``
per episode (7.1, r7 MUST 4). A spool failure still refuses (fail closed).
"""
import hashlib
import re
import shlex
import lane_file_helper
import lane_file_policy as policy
ACCOUNT = None
HOST = None
STATE_COMPONENT = None
PYTHON = None
EPISODE = None

def _state_dir_ok(path):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def helper_argv(account, *, host, state_dir, source=None):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def launch_allowed(config_pin, *, spool, observed_at, source=None):
    """True only when sha256(source) equals both the kit pin and the koopa config pin."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
