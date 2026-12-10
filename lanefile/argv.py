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

ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
STATE_COMPONENT = re.compile(r"[A-Za-z0-9_.@+-]{1,255}")
PYTHON = "/usr/bin/python3"
EPISODE = ["helper-pin-mismatch"]


def _state_dir_ok(path):
    if not isinstance(path, str) or not path.startswith("/"):
        return False
    parts = path.split("/")[1:]
    return bool(parts) and all(STATE_COMPONENT.fullmatch(p) and p not in (".", "..") for p in parts)


def helper_argv(account, *, host, state_dir, source=None):
    if not isinstance(account, str) or not ACCOUNT.fullmatch(account) or account == "root":
        raise ValueError("the account is a plain unix name and never root")
    if not isinstance(host, str) or not HOST.fullmatch(host):
        raise ValueError("the host is a plain ssh alias")
    if not _state_dir_ok(state_dir):
        raise ValueError("the state directory is an absolute canonical path")
    source = lane_file_helper.LANE_READ_SOURCE if source is None else source
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2", "-o", "ControlMaster=auto", "-o", "ControlPath=%s/cm-%%C" % state_dir,
            "-o", "ControlPersist=120", "--", host,
            "sudo", "-n", "-u", account, PYTHON, "-I", "-S", "-c", shlex.quote(source)]


def launch_allowed(config_pin, *, spool, observed_at, source=None):
    """True only when sha256(source) equals both the kit pin and the koopa config pin."""
    source = lane_file_helper.LANE_READ_SOURCE if source is None else source
    actual = hashlib.sha256(source.encode("utf-8")).hexdigest()
    if isinstance(config_pin, str) and config_pin == policy.HELPER_SHA256 == actual:
        try:
            spool.end_episode(EPISODE)
        except Exception:
            pass
        return True
    try:
        spool.spool("helper-pin-mismatch", "helper-sha-mismatch", lane=None, observed_at=observed_at,
                    once_key=EPISODE)
    except Exception:
        pass                                   # the notice could not be written; the launch is refused anyway
    return False
