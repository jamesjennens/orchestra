"""Lane-file policy for the watcher side (jjbp-j02.678 PLAN r7, sections 2.2, 4.1, 4.2, 4.7, 7.1).

Commit-1 skeleton: every behaviour raises NotImplementedError so the tests fail
on behaviour, not on import. Constants are None so their tests fail on use.
"""

V1_KINDS = None          # closed v1 notice kinds (7.1)
DETAIL_CODES = None      # fixed detail codes per kind (7.1, r7 MUST 4)
FORBIDDEN_HELPER_NAMES = None  # write-free AST list (4.3)


def identity_tuple(principal):
    raise NotImplementedError("identity_tuple")


class PinLatch:
    def __init__(self):
        raise NotImplementedError("PinLatch")


def run_tick(accounts, latch, pin_ok):
    raise NotImplementedError("run_tick")


class NoticeSpool:
    def __init__(self):
        raise NotImplementedError("NoticeSpool")

    def spool(self, kind, detail):
        raise NotImplementedError("spool")
