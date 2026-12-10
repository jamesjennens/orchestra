"""The lane account map (kittrial-5bb.678 PLAN-678-r7 4.1 and 10; round 4).

``lane -> {account, uid, scan_roots}``, kept on koopa by the PM. Lanes may share an account (codext, agyargon, opusjj);
an account has exactly one uid. ``root`` and uid 0 are refused. A scan root is an absolute canonical path under one of
the three 4.2 shapes: ``/home/<account>/...`` (the account's own home), ``/srv/orchestra-drop/...`` or
``/data/scratch/...``. Any bad entry refuses the WHOLE map (fail closed), as one bad roots entry does (4.2 step 0).
The map never widens the helper's boundary: the helper does not read it.
"""
import re
from pathlib import Path
from lanefile import spool as spool_mod
LANE = None
ACCOUNT = None
ENTRY_KEYS = None

class LaneMapRefused(ValueError):
    pass

def _components(path):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _scan_root_ok(path, account):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def load_lane_map(doc):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def load_lane_map_file(path):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def accounts(lane_map):
    """Distinct accounts: the unit of work and of cost (8.1). Lanes sharing an account count once."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def account_for(lane_map, lane):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def uid_matches(lane_map, lane, *, observed_uid):
    """4.1: a lane is refused when the host's uid for its account differs from the configured one."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
