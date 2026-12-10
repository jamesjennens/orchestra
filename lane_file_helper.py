"""Lane-file read helper (jjbp-j02.678 PLAN r7, section 4.2-4.3).

LANE_READ_SOURCE is the kit constant that koopa's watcher runs on goomba as
``sudo -n -u <account> /usr/bin/python3 -I -S -c LANE_READ_SOURCE``. Its sha256
is pinned in the koopa config (4.1). It is read-only by construction (4.3,
write-free AST test). This stub is the commit-1 skeleton: the tests fail on
behaviour, not on import.
"""

LANE_READ_SOURCE = "raise NotImplementedError('lane-file helper: not built yet')\n"
