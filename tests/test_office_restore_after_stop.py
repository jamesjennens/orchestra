"""Stopped-office restore-new tests and named refusal mutants (kittrial-5bb.520).

Verifies that on a stopped foreground-office runtime (unit == 'office-foreground'),
`admin.py restore-new` starts a temporary Dolt using the same shared rules as
`office_service.py` (via `office_dolt.py`), stops it before restoring HTTP state and on
every exit/failure/signal, never bootstraps credentials, refuses non-Dolt port holders,
honors configurable `dolt_startup_seconds` with bounded timeout diagnostics, cleans up
on `SIGKILL` via `PR_SET_PDEATHSIG`, and passes named mutant checks for every refusal.
"""
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import admin
import http_auth
import office_dolt

try:
    import fcntl
    import office_service
except ImportError:  # pragma: no cover - POSIX-only
    fcntl = None
    office_service = None


FAKE_DOLT_SCRIPT = '''#!__PYTHON__
import json, os, signal, socket, sys, time

ROOT = os.getcwd()
BEHAVIOR_PATH = os.path.join(ROOT, 'fake-dolt-behavior.json')
STARTS_LOG = os.path.join(ROOT, 'fake-dolt-starts.jsonl')
PROBES_LOG = os.path.join(ROOT, 'fake-dolt-probes.jsonl')
BOOTSTRAP_LOG = os.path.join(ROOT, 'fake-dolt-bootstrap.jsonl')
PID_FILE = os.path.join(ROOT, 'fake-dolt.pid')
PIDS_LOG = os.path.join(ROOT, 'fake-dolt-pids.txt')
SIGTERM_FLAG = os.path.join(ROOT, 'fake-dolt-sigterm.flag')
SIGINT_SENT_FLAG = os.path.join(ROOT, 'fake-dolt-sigint-sent.flag')
# kittrial-5bb.643 r7: the gate releases on the RESTORE's acknowledgment of the
# SIGINT (this flag, written by the runner where the KeyboardInterrupt unwinds
# the Dolt stop), not on the sent marker above - sent and received are
# different events and koopa window 1 proved the gap between them is real.
SIGINT_ACK_FLAG = os.path.join(ROOT, 'fake-dolt-sigint-ack.flag')
CLEAN_EXIT_FLAG = os.path.join(ROOT, 'fake-dolt-clean-exit.flag')
GATE_ARMED_FLAG = os.path.join(ROOT, 'fake-dolt-gate-armed.flag')


def load_behavior():
    if os.path.isfile(BEHAVIOR_PATH):
        with open(BEHAVIOR_PATH, encoding='utf-8') as f:
            return json.load(f)
    return {}


def append_jsonl(path, obj):
    with open(path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(obj) + '\\n')


args = sys.argv[1:]
behavior = load_behavior()

if 'sql-server' in args:
    ignore_sigterm = float(behavior.get('ignore_sigterm_seconds', 0))
    if ignore_sigterm > 0:
        # kittrial-5bb.643 r4/r7: a stale sigint-sent marker or ack left in
        # this root would release the gate below the instant it arms; the
        # fixture clears its own stop-window flags at startup, so every fake's
        # gate starts closed by construction.
        for stale_gate_flag in (SIGINT_SENT_FLAG, SIGINT_ACK_FLAG):
            try:
                os.unlink(stale_gate_flag)
            except OSError:
                pass
        stopping = {'active': False}
        ppid_at_start = os.getppid()
        owner_pid = int(behavior.get('gate_owner_pid', 0) or 0)
        def _slow_term(_signum, _frame):
            if stopping['active']:
                return
            stopping['active'] = True
            with open(SIGTERM_FLAG, 'w', encoding='utf-8') as f:
                f.write(str(os.getpid()))
            # kittrial-5bb.643 r2/r7: bounded handshake - hold the stop window
            # open until the restore ACKNOWLEDGES the SIGINT (r2 held it for
            # the test's sent marker; r7 orders it on the restore's own ack,
            # because the marker only proves the test called send_signal), so
            # the restore cannot finish before the signal lands (a signal to
            # an exited child is silently discarded). Only tests that opt in
            # via sigint_gate_seconds wait; on timeout the stop proceeds
            # anyway (fail-visible, never a hang).
            gate_setting = behavior.get('sigint_gate_seconds', 0)
            gate_unbounded = (gate_setting == 'unbounded')
            gate_seconds = 0.0 if gate_unbounded else float(gate_setting or 0)
            # kittrial-5bb.643 r8: the unbounded gate is unbounded only UNTIL the
            # test has sent the signal. The sent marker is written right after
            # send_signal, so from that moment the SIGINT is in flight and an
            # acknowledgment must follow; if none has come within
            # gate_after_marker_seconds the window closes and the record says
            # so (reason bound-after-marker, marker seen, ack not seen). Before
            # the marker there is still no clock at all (r5: a starved test
            # must not lose the window before it sends). r7 could hang here for
            # the test's whole patience whenever the signal was never handled.
            gate_after_marker = float(behavior.get('gate_after_marker_seconds', 0) or 0)
            # kittrial-5bb.643 r4/r5/r6: announce the gate (pid + bound) before
            # waiting, so the test can refuse to send SIGINT into a stop
            # window the fixture never armed - a defeated gate fails named,
            # never as the discarded-signal exit-3 shape. r5 publishes
            # 'unbounded' when the gate holds until the handshake. r6 also
            # records both ppid readings and the gate owner, so a host whose
            # spawn lineage differs names its own parentage in the record
            # instead of leaving us to guess.
            gate_record = {
                'pid': os.getpid(),
                'gate_seconds': 'unbounded' if gate_unbounded else gate_seconds,
                'gate_release': 'ack',
                'gate_owner_pid': owner_pid,
                'gate_after_marker_seconds': gate_after_marker if gate_unbounded else None,
                'ppid_at_start': ppid_at_start,
                'ppid_at_arm': os.getppid(),
            }

            def _owner_alive(pid):
                try:
                    with open('/proc/%d/stat' % pid, encoding='utf-8') as f:
                        stat = f.read()
                except OSError:
                    return False
                try:
                    return stat[stat.rindex(')') + 2] != 'Z'
                except ValueError:
                    return False

            def _write_json_atomic(path, obj):
                tmp = '%s.tmp.%d' % (path, os.getpid())
                with open(tmp, 'w', encoding='utf-8') as f:
                    f.write(json.dumps(obj))
                os.replace(tmp, path)

            def _read_monotonic_field(path, field):
                try:
                    with open(path, encoding='utf-8') as f:
                        data = json.loads(f.read())
                except (OSError, ValueError):
                    return None
                if not isinstance(data, dict):
                    return None
                val = data.get(field)
                if val is None or isinstance(val, bool):
                    return None
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return None

            def _end_record(reason, marker_at):
                # r6/r7/r8/r9: rewrite the armed record atomically with WHY the
                # gate ended and the parentage at both ends, so an early exit
                # names its own mechanism instead of leaving it to inference -
                # a passing run's record shows reason 'ack'. r8 adds both raw
                # facts (marker seen, ack seen) and marker_age_at_end; r9 takes
                # marker_at from the sender's published MONOTONIC timestamp in
                # SIGINT_SENT_FLAG (not the fake's own observation time) and
                # records marker_monotonic, ack_monotonic, and
                # ack_after_marker_seconds so late observation neither extends
                # the post-marker bound nor erodes the recorded delay.
                now = time.monotonic()
                if marker_at is None:
                    marker_at = _read_monotonic_field(SIGINT_SENT_FLAG, 'sent_monotonic')
                ack_at = _read_monotonic_field(SIGINT_ACK_FLAG, 'ack_monotonic')
                gate_record['gate_end_reason'] = reason
                gate_record['marker_seen_at_end'] = os.path.exists(SIGINT_SENT_FLAG)
                gate_record['ack_seen_at_end'] = os.path.exists(SIGINT_ACK_FLAG)
                gate_record['marker_monotonic'] = marker_at
                gate_record['ack_monotonic'] = ack_at
                gate_record['marker_age_at_end'] = (
                    None if marker_at is None else round(max(0.0, now - marker_at), 3))
                gate_record['ack_after_marker_seconds'] = (
                    None if (marker_at is None or ack_at is None)
                    else round(ack_at - marker_at, 3))
                gate_record['owner_state_at_end'] = (
                    'unconfigured' if owner_pid <= 0
                    else ('alive' if _owner_alive(owner_pid) else 'dead'))
                gate_record['ppid_at_exit'] = os.getppid()
                _write_json_atomic(GATE_ARMED_FLAG, gate_record)
            _write_json_atomic(GATE_ARMED_FLAG, gate_record)
            if gate_unbounded:
                # kittrial-5bb.643 r6/r7/r8/r9: load- AND lineage-independent window.
                # r5 keyed the leak-break on getppid(); koopa then produced a
                # clean exit before the SIGINT with the runner still alive,
                # so the fake's parentage is an environment detail the gate
                # must not depend on. r6 keyed the break to the handshake
                # author's death (the test process, gate_owner_pid, zombie
                # aware): while the author lives the ack can still arrive no
                # matter how starved this process is, and once it dies nobody
                # will ever write it, so ending the window lets the runner's
                # own escalation finish the stop. r7 changed WHAT the gate
                # waits for: koopa window 1 (CI 47175126326, merge 4fdcbd2a)
                # failed r6 3/3 with gate_end_reason=marker, owner alive, ppid
                # unchanged - the marker means SENT, not RECEIVED. The fake
                # released on it, clean-exited, the stop completed, and the
                # SIGINT reached the restore only after the window had closed.
                # The gate releases only on the restore's ack (the runner
                # writes it where the KeyboardInterrupt unwinds the Dolt stop),
                # so the window is open by construction whenever the signal is
                # finally handled. r8 bounds the wait AFTER the sent marker
                # (gate_after_marker_seconds): a signal that is sent and never
                # handled - r7 hung for the test's whole patience when the
                # runner had inherited SIG_IGN for SIGINT from a background
                # start - now closes the window on a clock of its own and the
                # record names it, instead of the 300 s stop deadline being
                # the only thing left to end the run. r9 anchors that clock to
                # the sender's atomically published sent_monotonic timestamp
                # (never the fake's own late observation time).
                marker_at = None
                bound_expired = False
                while not os.path.exists(SIGINT_ACK_FLAG) and (owner_pid <= 0 or _owner_alive(owner_pid)):
                    if marker_at is None:
                        marker_at = _read_monotonic_field(SIGINT_SENT_FLAG, 'sent_monotonic')
                    if (marker_at is not None and gate_after_marker > 0
                            and time.monotonic() - marker_at >= gate_after_marker):
                        bound_expired = True
                        break
                    time.sleep(0.02)
                if os.path.exists(SIGINT_ACK_FLAG):
                    _end_record('ack', marker_at)
                elif owner_pid > 0 and not _owner_alive(owner_pid):
                    _end_record('owner-dead', marker_at)
                elif bound_expired:
                    _end_record('bound-after-marker', marker_at)
                else:
                    _end_record('no-owner' if owner_pid <= 0 else 'unknown', marker_at)
            elif gate_seconds > 0:
                gate_until = time.monotonic() + gate_seconds
                marker_at = None
                while not os.path.exists(SIGINT_ACK_FLAG) and time.monotonic() < gate_until:
                    if marker_at is None:
                        marker_at = _read_monotonic_field(SIGINT_SENT_FLAG, 'sent_monotonic')
                    time.sleep(0.02)
                _end_record('ack' if os.path.exists(SIGINT_ACK_FLAG) else 'bound', marker_at)
            time.sleep(ignore_sigterm)
            with open(CLEAN_EXIT_FLAG, 'w', encoding='utf-8') as f:
                f.write(str(os.getpid()))
            os._exit(0)
        signal.signal(signal.SIGTERM, _slow_term)
    has_cli_pw = 'DOLT_CLI_PASSWORD' in os.environ
    has_beads_pw = 'BEADS_DOLT_PASSWORD' in os.environ
    append_jsonl(STARTS_LOG, {
        'pid': os.getpid(),
        'args': args,
        'has_cli_pw': has_cli_pw,
        'has_beads_pw': has_beads_pw,
    })
    with open(PID_FILE, 'w', encoding='utf-8') as f:
        f.write(str(os.getpid()))
    with open(PIDS_LOG, 'a', encoding='utf-8') as f:
        f.write(str(os.getpid()) + '\\n')
    if has_cli_pw or has_beads_pw:
        sys.stderr.write('a password is provided, a user must also be provided\\n')
        sys.stderr.flush()
        sys.exit(17)
    mode = behavior.get('server_mode', 'normal')
    if mode == 'exit_early':
        msg = behavior.get('stderr_message', 'fatal: corrupted data dir\\n')
        sys.stderr.write(msg)
        sys.stderr.flush()
        sys.exit(int(behavior.get('exit_code', 2)))
    if mode == 'hang':
        msg = behavior.get('stderr_message', 'still recovering journal...\\n')
        sys.stderr.write(msg)
        sys.stderr.flush()
        while True:
            time.sleep(0.5)
    delay = float(behavior.get('ready_delay', 0))
    if delay > 0:
        time.sleep(delay)
    cfg = json.load(open(args[args.index('--config') + 1], encoding='utf-8'))
    port = int(cfg['listener']['port'])
    expected_pw = behavior.get('expected_password', 'disposable-only')
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', port))
    sock.listen(16)
    while True:
        conn, _ = sock.accept()
        try:
            conn.settimeout(2.0)
            data = b''
            while b'\\n' not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.decode('utf-8', errors='replace').strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception:
                continue
            pw = req.get('password')
            query = req.get('query', '')
            if mode == 'auth_refusal' or (expected_pw is not None and pw != expected_pw):
                # Real Dolt 2.2.0 prints only "Access denied for user 'root'" (no "(using password: YES)").
                resp = {'ok': False, 'error': "Access denied for user 'root'"}
            else:
                if 'ALTER USER' in query.upper():
                    append_jsonl(BOOTSTRAP_LOG, {'query': query, 'password': pw})
                    if behavior.get('bootstrap_fail_echo_query'):
                        resp = {
                            'ok': False,
                            'error': 'error on line 1 for query %s\\nError parsing SQL: syntax error' % query.strip(),
                        }
                    else:
                        resp = {'ok': True, 'out': ''}
                elif 'mysql.user' in query:
                    resp = {'ok': True, 'out': 'User,Host\\nroot,localhost\\n'}
                else:
                    resp = {'ok': True, 'out': '1\\n1\\n'}
            conn.sendall((json.dumps(resp) + '\\n').encode('utf-8'))
        except Exception:
            pass
        finally:
            conn.close()
elif 'sql' in args:
    port = int(args[args.index('--port') + 1])
    query = sys.stdin.read()
    pw = os.environ.get('DOLT_CLI_PASSWORD', '')
    append_jsonl(PROBES_LOG, {'port': port, 'query': query, 'has_pw': bool(pw)})
    if 'ALTER USER' in query.upper():
        append_jsonl(BOOTSTRAP_LOG, {'query': query, 'password': pw})
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=1.0) as conn:
            conn.settimeout(1.0)
            conn.sendall((json.dumps({'password': pw, 'query': query}) + '\\n').encode('utf-8'))
            raw = b''
            while b'\\n' not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                raw += chunk
    except OSError as exc:
        sys.stderr.write('error connecting to server: %s\\n' % exc)
        sys.exit(1)
    try:
        resp = json.loads(raw.decode('utf-8', errors='replace'))
    except Exception:
        sys.stderr.write('invalid mysql handshake from 127.0.0.1:%d\\n' % port)
        sys.exit(1)
    if not resp.get('ok'):
        sys.stderr.write(resp.get('error', 'sql failed') + '\\n')
        sys.exit(1)
    sys.stdout.write(resp.get('out', ''))
    sys.exit(0)
else:
    sys.exit(2)
'''


BLOCKING_BD_SCRIPT = '''#!__PYTHON__
import os, sys, time
marker = os.environ.get('FAKE_BD_MARKER')
if marker:
    with open(marker, 'w', encoding='utf-8') as f:
        f.write(str(os.getpid()))
time.sleep(float(os.environ.get('FAKE_BD_SLEEP', '30')))
sys.exit(0)
'''


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def port_up(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.2):
            return True
    except OSError:
        return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_pid(pid, marker=None):
    """kittrial-5bb.643 r2: SIGKILL a leftover fake pid, but never a recycled one.

    A pid the test watched exit can be reused by cleanup time; skip the signal
    once the pid is confirmed gone, and when a marker is given only signal pids
    whose /proc cmdline still names our fake (the scratch script path).
    """
    if pid is None:
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    except PermissionError:
        pass
    if marker is not None:
        try:
            with open('/proc/%d/cmdline' % pid, 'rb') as fh:
                cmdline = fh.read()
        except OSError:
            return  # cannot prove the pid is still our fake
        if marker.encode('utf-8') not in cmdline:
            return  # pid was recycled or never was the fake
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def cmdline_has(pid, needle):
    try:
        with open('/proc/%d/cmdline' % pid, 'rb') as fh:
            return needle.encode('utf-8') in fh.read()
    except OSError:
        return False


def processes_matching(needle):
    """kittrial-5bb.643 r3: pids whose /proc cmdline still names our scratch path."""
    pids = []
    if not os.path.isdir('/proc'):
        return pids
    for entry in os.listdir('/proc'):
        if entry.isdigit() and cmdline_has(int(entry), needle):
            pids.append(int(entry))
    return pids


def sigint_late_exit_note(root, dolt_pid, err, runner_state=None):
    """kittrial-5bb.643 r2/r5/r6/r7/r8: name the late-exit shape after SIGINT was sent.

    Empty when stderr already carries the stop-window notice; otherwise the
    restore never acknowledged the signal inside its stop window (the stop
    then completed and the runner's own clocks ran it to exit 3:
    finish_restore's 10 s .review-writes.lock wait included). r5 removed both
    wall clocks that could close the window under load; r6 removed the getppid
    leak-break; r7 orders the gate on the restore's own acknowledgment (the
    runner writes fake-dolt-sigint-ack.flag where the KeyboardInterrupt
    unwinds the Dolt stop), so this shape now means the acknowledgment never
    happened before the process ended - and the gate record's
    gate_end_reason and marker_seen_at_end say which side broke: marker seen
    with any non-ack reason is exactly the sent-but-never-received gap koopa
    window 1 showed on r6. r8 adds the runner's kernel signal state as read
    just before the send (signal_state): an ignored or blocked SIGINT there
    names a signal that could never have been handled.
    """
    if 'was stopped while its temporary Dolt was being stopped' in err:
        return ''
    clean = (Path(root) / 'fake-dolt-clean-exit.flag').is_file()
    armed_text = gate_armed_text(root)
    return (' [kittrial-5bb.643 r2/r5/r6/r7/r8/r9 late-exit shape: stderr has no stop-window notice, '
            'so the restore never acknowledged the SIGINT inside its stop window; '
            'the stop completed and the runner ran on (10 s .review-writes.lock wait, '
            'exit 3) (fake clean-exit flag=%s, fake pid alive=%s, gate record=%s, '
            'runner signal state before the send=%s, runner SIGINT record=%s)'
            % (clean, pid_alive(dolt_pid), armed_text, runner_state,
               runner_sigint_record(root)))


# kittrial-5bb.643 r8/r9: the pins' outer communicate() patience is 90 s from
# the send. A missing-ack run must close the post-marker gate, complete the
# fake's 3.5 s linger, and finish restore-new's post-stop shutdown (including
# the 10 s .review-writes.lock wait on --restore-http-state) BEFORE that outer
# wait fires. The maximum accepted post-marker bound is derived independently
# from the outer wait minus shutdown headroom, never from
# GATE_AFTER_MARKER_SECONDS itself, so raising GATE_AFTER_MARKER_SECONDS (e.g.
# to 110 s) cannot silently raise the check that pins it.
SIGINT_OUTER_WAIT_SECONDS = 90.0
SIGINT_SHUTDOWN_HEADROOM_SECONDS = 30.0
SIGINT_MAX_GATE_AFTER_MARKER_SECONDS = (
    SIGINT_OUTER_WAIT_SECONDS - SIGINT_SHUTDOWN_HEADROOM_SECONDS
)
GATE_AFTER_MARKER_SECONDS = 40.0

RUNNER_SIGINT_RECORD = 'fake-dolt-runner-sigint.json'


def write_json_atomic(path, payload):
    """Write a complete JSON document atomically via temp file + os.replace."""
    target = Path(path)
    tmp = target.with_name('%s.tmp.%d.%d' % (target.name, os.getpid(), threading.get_ident()))
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    os.replace(tmp, target)


def write_sigint_sent_marker(root, sent_monotonic=None):
    """kittrial-5bb.643 r9: atomically publish the sender's MONOTONIC timestamp."""
    mono = time.monotonic() if sent_monotonic is None else float(sent_monotonic)
    record = {
        'pid': os.getpid(),
        'sent_monotonic': mono,
        'sent_wall': time.time(),
    }
    write_json_atomic(Path(root) / 'fake-dolt-sigint-sent.flag', record)
    return record


def write_sigint_ack(root, pid=None, ack_monotonic=None):
    """kittrial-5bb.643 r9: atomically publish a monotonic SIGINT ack record."""
    mono = time.monotonic() if ack_monotonic is None else float(ack_monotonic)
    record = {
        'pid': os.getpid() if pid is None else int(pid),
        'ack_monotonic': mono,
    }
    write_json_atomic(Path(root) / 'fake-dolt-sigint-ack.flag', record)
    return record


def read_sigint_ack(root):
    """kittrial-5bb.643 r9: read the runner's atomic JSON SIGINT ack record."""
    path = Path(root) / 'fake-dolt-sigint-ack.flag'
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    val = data.get('ack_monotonic')
    if val is None or isinstance(val, bool):
        return None
    try:
        data['ack_monotonic'] = float(val)
    except (TypeError, ValueError):
        return None
    return data


def gate_armed_text(root):
    """Return the armed gate record text for named diagnostics."""
    armed = Path(root) / 'fake-dolt-gate-armed.flag'
    return (armed.read_text(encoding='utf-8').strip()
            if armed.is_file() else 'no-armed-record')


def is_armed_gate_record_valid(armed, expected_pid, max_after_marker=SIGINT_MAX_GATE_AFTER_MARKER_SECONDS):
    """kittrial-5bb.643 r4/r5/r8/r9: validate an armed gate record against an independent budget."""
    if not isinstance(armed, dict) or armed.get('pid') != int(expected_pid):
        return False
    bound = armed.get('gate_seconds')
    after_marker = armed.get('gate_after_marker_seconds')
    if bound == 'unbounded':
        try:
            val = float(after_marker)
        except (TypeError, ValueError):
            return False
        return 0.0 < val <= float(max_after_marker)
    try:
        return float(bound) > 0.0
    except (TypeError, ValueError):
        return False

# kittrial-5bb.643 r8: every SIGINT runner starts with this, right after
# ``root`` is bound and before anything restores. A process started as a
# background job of a non-interactive shell (no job control) inherits SIG_IGN
# for SIGINT, and Python keeps an inherited ignore instead of installing its
# default handler - so the signal the test sends is discarded, no
# KeyboardInterrupt ever unwinds the stop, and the ack-released gate holds for
# the restore's whole 300 s stop deadline: the r7 hang. The pin is about what
# restore-new does with a SIGINT it RECEIVES, so the runner installs the
# handler a foreground start would have had, and records what it inherited so
# a failure can say which kind of start it was.
RUNNER_SIGINT_PREAMBLE = '''import signal as _signal
_sigint_inherited = _signal.getsignal(_signal.SIGINT)
_signal.signal(_signal.SIGINT, _signal.default_int_handler)
(Path(root) / %r).write_text(json.dumps({
    'pid': os.getpid(),
    'inherited': ('ignored' if _sigint_inherited is _signal.SIG_IGN
                  else ('default' if _sigint_inherited is _signal.SIG_DFL else 'handler')),
    'installed': 'default_int_handler',
}), encoding='utf-8')
''' % RUNNER_SIGINT_RECORD


def signal_state(pid):
    """kittrial-5bb.643 r8: the kernel's view of one process's signal dispositions.

    Read from /proc/<pid>/status (Linux): ignored, blocked and pending bits
    plus the decoded facts the SIGINT pins need, so a failure note can say
    'SIGINT ignored' instead of leaving a hang to inference.
    """
    try:
        with open('/proc/%d/status' % pid, encoding='utf-8') as f:
            status = f.read()
    except OSError as exc:
        return {'pid': pid, 'error': str(exc)}
    fields = {}
    for line in status.splitlines():
        for name in ('State', 'PPid', 'Threads', 'SigPnd', 'ShdPnd', 'SigBlk', 'SigIgn', 'SigCgt'):
            if line.startswith(name + ':'):
                fields[name] = line.split(':', 1)[1].strip()
    def _has(name, signum):
        try:
            return bool(int(fields.get(name, '0'), 16) & (1 << (signum - 1)))
        except ValueError:
            return None
    fields['pid'] = pid
    fields['sigint_ignored'] = _has('SigIgn', signal.SIGINT)
    fields['sigint_blocked'] = _has('SigBlk', signal.SIGINT)
    fields['sigint_caught'] = _has('SigCgt', signal.SIGINT)
    fields['sigint_pending'] = bool(_has('SigPnd', signal.SIGINT) or _has('ShdPnd', signal.SIGINT))
    return fields


def runner_sigint_record(root):
    """kittrial-5bb.643 r8: what the runner inherited and installed for SIGINT."""
    path = Path(root) / RUNNER_SIGINT_RECORD
    if not path.is_file():
        return 'no-runner-record'
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        return 'unreadable-runner-record'


def wait_for(predicate, timeout=15.0, interval=0.05):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return True
        time.sleep(interval)
    return False


class NonDoltListener:
    """Loopback TCP listener that accepts connections and is NOT Dolt."""

    def __init__(self, port, banner=None):
        self.port = port
        self.banner = banner
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', port))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                if self.banner is not None:
                    conn.sendall(self.banner)
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class OfficeRuntimeMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='office-restore-stop-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'runtime'
        self.logs = self.base / 'logs'
        self.root.mkdir(mode=0o700)
        (self.root / 'bin').mkdir()
        (self.root / 'data').mkdir()
        (self.root / 'projects').mkdir()
        (self.root / 'backups').mkdir()
        self.db_port = free_port()
        self.web_port = free_port()
        self.password = 'disposable-only'
        self.write_deployment()
        (self.root / 'data' / '.doltcfg').mkdir(parents=True, exist_ok=True)
        (self.root / 'data' / '.doltcfg' / 'privileges.db').write_bytes(b'initialized')
        (self.root / 'server.json').write_text(json.dumps({
            'listener': {'host': '127.0.0.1', 'port': self.db_port, 'socket': str(self.root / 'mysql.sock')},
            'data_dir': str(self.root / 'data'),
            'cfg_dir': str(self.root / 'data' / '.doltcfg'),
        }), encoding='utf-8')
        self.config = self.base / 'office.json'
        self.config.write_text('{"schema_version":1}', encoding='utf-8')
        self.install_fake_dolt()
        self.state_path = self.root / 'http-state.json'
        self.backup_dir = self.create_backup()
        self.live_http_state()

    def write_deployment(self, **extra):
        doc = {
            'schema': 1,
            'port': self.db_port,
            'unit': 'office-foreground',
            'password': self.password,
        }
        doc.update(extra)
        (self.root / 'deployment.private.json').write_text(
            json.dumps(doc), encoding='utf-8')

    def install_fake_dolt(self):
        script = self.root / 'bin' / 'dolt'
        script.write_text(FAKE_DOLT_SCRIPT.replace('__PYTHON__', sys.executable), encoding='utf-8')
        script.chmod(0o755)

    def kill_fake_dolt(self, pid):
        """kittrial-5bb.643 r2: cleanup kill scoped to our own fake's pid."""
        kill_pid(pid, str(self.root / 'bin' / 'dolt'))

    def install_blocking_bd(self):
        script = self.root / 'bin' / 'bd'
        script.write_text(BLOCKING_BD_SCRIPT.replace('__PYTHON__', sys.executable), encoding='utf-8')
        script.chmod(0o755)
        return script

    def set_fake_dolt_behavior(self, **behavior):
        (self.root / 'fake-dolt-behavior.json').write_text(
            json.dumps(behavior), encoding='utf-8')

    def read_starts(self):
        path = self.root / 'fake-dolt-starts.jsonl'
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

    def read_probes(self):
        path = self.root / 'fake-dolt-probes.jsonl'
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

    def read_bootstrap(self):
        path = self.root / 'fake-dolt-bootstrap.jsonl'
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

    def create_backup(self):
        backup_dir = self.root / 'backups' / 'src'
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / 'issues.jsonl').write_text('{}\n', encoding='utf-8')
        backup_state_path = self.root / 'backups' / admin.HTTP_STATE_JSON
        store = http_auth.Store(backup_state_path)
        http_auth.Service.bootstrap_superuser(store, 'owner', 'correct-horse-battery-staple')
        svc = http_auth.Service(store)
        logged = svc.login('owner', 'correct-horse-battery-staple')
        principal = svc.authenticate(logged['session_token'])
        svc.create_project(principal, 'src', project_id='src')
        svc.issue_credential(principal, 'src', label='agent-1')
        backup_state_path.chmod(0o600)
        return backup_dir

    def live_http_state(self):
        store = http_auth.Store(self.state_path)
        http_auth.Service.bootstrap_superuser(store, 'liveowner', 'live-secret-password-9999')
        return self.state_path

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, 'argv', ['admin.py', '--root', str(self.root)] + list(argv)), \
                mock.patch.object(admin, 'root_path', return_value=self.root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                admin.run_main()
            except SystemExit as stopped:
                code = stopped.code if isinstance(stopped.code, int) else (1 if stopped.code else 0)
                if isinstance(stopped.code, str):
                    err.write(stopped.code)
        return code, out.getvalue(), err.getvalue()

    def start_office(self):
        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'office_service.py'), 'run',
             '--root', str(self.root), '--port', str(self.web_port),
             '--logs', str(self.logs), '--config', str(self.config)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            encoding='utf-8')
        self.addCleanup(self.stop_proc, proc)
        ready = wait_for(lambda: port_up(self.db_port) and port_up(self.web_port), timeout=15)
        if not ready:
            err = ''
            if proc.poll() is not None and proc.stderr is not None:
                err = proc.stderr.read()
            self.fail('office_service did not open db and web ports: %s' % err)
        return proc

    @staticmethod
    def stop_proc(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    def assert_sigint_gate_budget(self, after_marker=GATE_AFTER_MARKER_SECONDS,
                                  outer_wait=SIGINT_OUTER_WAIT_SECONDS,
                                  headroom=SIGINT_SHUTDOWN_HEADROOM_SECONDS):
        """kittrial-5bb.643 r9: pin the post-marker gate bound independently of its own constant."""
        max_bound = float(outer_wait) - float(headroom)
        self.assertGreater(float(after_marker), 0.0,
                           'post-marker gate bound must be positive (kittrial-5bb.643 r9 budget pin): %r'
                           % (after_marker,))
        self.assertLessEqual(
            float(after_marker), max_bound,
            'post-marker gate bound (%s s) exceeds the independent ceiling (%s s = %s s outer wait '
            '- %s s shutdown headroom; kittrial-5bb.643 r9 budget pin)'
            % (after_marker, max_bound, outer_wait, headroom))

    def resume_and_kill_fake_dolt(self, pid):
        try:
            os.kill(pid, signal.SIGCONT)
        except OSError:
            pass
        self.kill_fake_dolt(pid)

    def communicate_named(self, proc, timeout, what, dolt_pid, runner_state):
        """kittrial-5bb.643 r8/r9: the test's own patience expires as a NAMED failure.

        A ``TimeoutExpired`` out of ``communicate`` is a bare traceback (the r7
        hang shape: nothing said why). Here it becomes a failure that carries the
        gate record, the runner's kernel signal state as read just before the
        send, its SIGINT record, and the flags on disk - the facts that name
        the mechanism (never handled, discarded, blocked, or a fake that never
        released). The cleanups still stop whatever is left.
        """
        try:
            return proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail('%s did not exit within %g s of SIGINT (kittrial-5bb.643 r8/r9 named patience): '
                      'gate record=%s; fake pid alive=%s; runner signal state before the send=%s; '
                      'runner signal state now=%s; runner SIGINT record=%s; flags=%r'
                      % (what, timeout,
                         gate_armed_text(self.root),
                         pid_alive(dolt_pid), runner_state, signal_state(proc.pid),
                         runner_sigint_record(self.root),
                         sorted(p.name for p in self.root.glob('fake-dolt-*'))))

    def make_fake_add(self, observed_ready=None):
        def fake_add(root, name, **kwargs):
            ready = office_service._database_ready(root)
            if observed_ready is not None:
                observed_ready.append(ready)
            if not ready:
                raise RuntimeError('Dolt server is not reachable on 127.0.0.1:%d' % self.db_port)
            (root / 'projects' / name).mkdir(parents=True, exist_ok=True)
            return {'project': name, 'database': name, 'prefix': name}
        return fake_add


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux foreground office supervisor only')
class OfficeRestoreAfterStopTests(OfficeRuntimeMixin, unittest.TestCase):

    def test_stopped_office_restore_new_with_http_state_starts_and_stops_temporary_dolt(self):
        """Running office refuses --restore-http-state; after stop it succeeds, stops Dolt before HTTP restore, and restarts."""
        proc = self.start_office()
        code, _, err = self.run_cli('restore-new', 'src', 'dst', '--restore-http-state', '--credentials', 'keep')
        self.assertEqual(code, 1)
        self.assertIn('office-service.lock', err)
        # kittrial-9oyn r4 C-OM3-01 (RULING-OM3-1): this run created the interface lock and found the office lock
        # held, so the refusal names both (r3 item 10) instead of "Nothing was changed.".
        self.assertIn('Nothing was restored and no project was created; the only file restore-new has written is '
                      'its empty lock file .interface-mutations.lock.', err)
        self.assertIn('The lock file office-service.lock was already there and was left as it was.', err)
        self.assertNotIn('Nothing was changed.', err)
        self.assertFalse((self.root / 'projects' / 'dst').exists())

        proc.terminate()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertFalse(port_up(self.db_port))
        self.assertFalse(port_up(self.web_port))
        starts_before = len(self.read_starts())

        dolt_during_add = []
        dolt_during_http_restore = []
        orig_restore_http = admin.restore_http_state

        def spy_http_restore(*args, **kwargs):
            dolt_during_http_restore.append(port_up(self.db_port))
            return orig_restore_http(*args, **kwargs)

        with mock.patch.object(admin, 'add_project', side_effect=self.make_fake_add(dolt_during_add)), \
                mock.patch.object(admin, 'native_restore', return_value='restored'), \
                mock.patch.object(admin, 'finish_restore', return_value=None), \
                mock.patch.object(admin, 'restore_http_state', side_effect=spy_http_restore):
            code, out, err = self.run_cli(
                'restore-new', 'src', 'dst',
                '--restore-http-state', '--credentials', 'keep',
            )

        self.assertEqual(code, 0, err)
        self.assertEqual(dolt_during_add, [True], 'temporary Dolt must answer SELECT 1 during restore')
        self.assertEqual(dolt_during_http_restore, [False], 'temporary Dolt must stop before HTTP state restore')
        self.assertFalse(port_up(self.db_port), 'temporary Dolt must be stopped after restore-new')
        self.assertFalse(list(self.root.glob('.restore-dolt-*.log')))
        starts = self.read_starts()
        self.assertEqual(len(starts), starts_before + 1)
        self.assertFalse(starts[-1]['has_cli_pw'])
        self.assertFalse(starts[-1]['has_beads_pw'])
        self.assertFalse(pid_alive(starts[-1]['pid']))

        restored = json.loads(self.state_path.read_text(encoding='utf-8'))
        self.assertIn('owner', restored['usernames'])
        self.assertTrue(restored['sessions'])
        self.assertTrue(all(s.get('revoked') for s in restored['sessions'].values()))
        self.assertEqual(len(restored['credentials']), 1)
        self.assertTrue(all(not c.get('revoked') for c in restored['credentials'].values()))

        restarted = self.start_office()
        restarted.terminate()
        self.assertEqual(restarted.wait(timeout=10), 0)

    def test_stopped_office_restore_new_credentials_revoke(self):
        """--credentials revoke revokes both sessions and worker credentials on a stopped office runtime."""
        with mock.patch.object(admin, 'add_project', side_effect=self.make_fake_add()), \
                mock.patch.object(admin, 'native_restore', return_value='restored'), \
                mock.patch.object(admin, 'finish_restore', return_value=None):
            code, _, err = self.run_cli(
                'restore-new', 'src', 'dstrev',
                '--restore-http-state', '--credentials', 'revoke',
            )
        self.assertEqual(code, 0, err)
        self.assertFalse(port_up(self.db_port))
        restored = json.loads(self.state_path.read_text(encoding='utf-8'))
        self.assertTrue(all(s.get('revoked') for s in restored['sessions'].values()))
        self.assertTrue(all(c.get('revoked') for c in restored['credentials'].values()))

    def test_plain_restore_new_after_stop_takes_lock_and_stops_temporary_dolt(self):
        """Plain restore-new (without --restore-http-state) on a stopped office starts/stops temporary Dolt under office lock."""
        dolt_during_add = []
        lock_held_during_add = []

        def check_lock_and_add(root, name, **kwargs):
            fd = os.open(str(root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_held_during_add.append(False)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    lock_held_during_add.append(True)
            finally:
                os.close(fd)
            return self.make_fake_add(dolt_during_add)(root, name, **kwargs)

        with mock.patch.object(admin, 'add_project', side_effect=check_lock_and_add), \
                mock.patch.object(admin, 'native_restore', return_value='restored'), \
                mock.patch.object(admin, 'finish_restore', return_value=None):
            code, _, err = self.run_cli('restore-new', 'src', 'dstplain')

        self.assertEqual(code, 0, err)
        self.assertEqual(dolt_during_add, [True])
        self.assertEqual(lock_held_during_add, [True], 'plain restore-new must hold office-service.lock while running temporary Dolt')
        self.assertFalse(port_up(self.db_port))
        fd = os.open(str(self.root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_plain_restore_new_while_office_running_leaves_running_dolt_untouched(self):
        """When Dolt already answers SELECT 1, plain restore-new starts no second server and never stops the running one."""
        proc = self.start_office()
        starts_before = self.read_starts()
        running_pid = starts_before[-1]['pid']

        with mock.patch.object(admin, 'add_project', side_effect=self.make_fake_add()), \
                mock.patch.object(admin, 'native_restore', return_value='restored'), \
                mock.patch.object(admin, 'finish_restore', return_value=None):
            code, _, err = self.run_cli('restore-new', 'src', 'dstrunning')

        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.read_starts()), len(starts_before), 'must not spawn a second Dolt')
        self.assertTrue(pid_alive(running_pid), 'running Dolt must stay untouched')
        self.assertTrue(office_service._database_ready(self.root))
        proc.terminate()
        self.assertEqual(proc.wait(timeout=10), 0)

    def test_plain_restore_new_refused_when_office_lock_held_and_dolt_not_answering(self):
        """If office-service.lock is held while Dolt is down, plain restore-new refuses and spawns nothing."""
        fd = os.open(str(self.root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, fd)

        code, _, err = self.run_cli('restore-new', 'src', 'dstlocked')
        self.assertEqual(code, 1)
        self.assertIn('office-service.lock', err)
        self.assertIn('Nothing was changed.', err)
        self.assertEqual(self.read_starts(), [])
        self.assertFalse((self.root / 'projects' / 'dstlocked').exists())

    def test_mid_restore_failure_stops_temporary_dolt_and_cleans_temp_log(self):
        """A failure during native_restore still sees Dolt during failure reporting, then stops Dolt and cleans temp log."""
        dolt_during_state_check = []
        orig_dest_state = admin.restore_destination_state

        def spy_dest_state(*args, **kwargs):
            dolt_during_state_check.append(port_up(self.db_port))
            return orig_dest_state(*args, **kwargs)

        with mock.patch.object(admin, 'add_project', side_effect=self.make_fake_add()), \
                mock.patch.object(admin, 'native_restore', side_effect=RuntimeError('injected native failure')), \
                mock.patch.object(admin, 'restore_destination_state', side_effect=spy_dest_state):
            with self.assertRaises(RuntimeError) as exc:
                self.run_cli('restore-new', 'src', 'dstfail')

        self.assertIn('injected native failure', str(exc.exception))
        self.assertEqual(dolt_during_state_check, [True])
        self.assertFalse(port_up(self.db_port), 'temporary Dolt must be stopped after mid-restore failure')
        self.assertFalse(list(self.root.glob('.restore-dolt-*.log')))
        starts = self.read_starts()
        self.assertEqual(len(starts), 1)
        self.assertFalse(pid_alive(starts[0]['pid']))

    def test_preflight_failure_refuses_before_starting_temporary_dolt(self):
        """Missing backed-up HTTP state refuses before spawning any temporary Dolt."""
        (self.root / 'backups' / admin.HTTP_STATE_JSON).unlink()
        code, _, err = self.run_cli('restore-new', 'src', 'dstpreflight',
                                    '--restore-http-state', '--credentials', 'keep')
        self.assertEqual(code, 1)
        self.assertEqual(self.read_starts(), [], 'preflight refusal must happen before spawning Dolt')
        self.assertFalse((self.root / 'projects' / 'dstpreflight').exists())

    def test_sigterm_during_restore_stops_temporary_dolt_and_cleans_temp_log(self):
        """SIGTERM sent to restore-new subprocess stops temporary Dolt cleanly and leaves no temp log."""
        self.install_blocking_bd()
        marker = self.base / 'bd-running.pid'
        env = dict(os.environ, FAKE_BD_MARKER=str(marker), FAKE_BD_SLEEP='30')
        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'admin.py'), '--root', str(self.root),
             'restore-new', 'src', 'dstterm', '--restore-http-state', '--credentials', 'keep'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', env=env)
        self.addCleanup(self.stop_proc, proc)
        self.assertTrue(wait_for(lambda: marker.is_file() and (self.root / 'fake-dolt.pid').is_file(), timeout=15),
                        'restore-new did not reach add-project with temporary Dolt running')
        dolt_pid = int((self.root / 'fake-dolt.pid').read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        self.assertTrue(pid_alive(dolt_pid))
        # kittrial-5bb.643 r3: the fake bd is a plain child with no death
        # signal, so it outlives the runner (koopa counted one leftover bd per
        # module run); stop it after the runner dies and prove none is left.
        bd_pid = int(marker.read_text(encoding='utf-8').strip())
        self.addCleanup(kill_pid, bd_pid, str(self.root / 'bin' / 'bd'))

        proc.terminate()
        proc.wait(timeout=15)
        kill_pid(bd_pid, str(self.root / 'bin' / 'bd'))
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=10),
                        'temporary Dolt survived SIGTERM of restore-new')
        self.assertFalse(port_up(self.db_port))
        self.assertFalse(list(self.root.glob('.restore-dolt-*.log')))
        self.assertTrue(wait_for(lambda: not processes_matching(str(self.root / 'bin' / 'bd')), timeout=8),
                        'fake bd from the fixture outlived the test (leftover process)')

    def test_sigkill_of_restore_new_leaves_no_temporary_dolt_running(self):
        """Condition 6(a): SIGKILL of restore-new kills temporary Dolt via PR_SET_PDEATHSIG."""
        self.install_blocking_bd()
        marker = self.base / 'bd-sigkill.pid'
        env = dict(os.environ, FAKE_BD_MARKER=str(marker), FAKE_BD_SLEEP='30')
        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'admin.py'), '--root', str(self.root),
             'restore-new', 'src', 'dstkill', '--restore-http-state', '--credentials', 'keep'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', env=env)
        self.addCleanup(self.stop_proc, proc)
        self.assertTrue(wait_for(lambda: marker.is_file() and (self.root / 'fake-dolt.pid').is_file(), timeout=15),
                        'restore-new did not start temporary Dolt before SIGKILL')
        dolt_pid = int((self.root / 'fake-dolt.pid').read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        self.assertTrue(pid_alive(dolt_pid))
        self.assertTrue(office_service._database_ready(self.root))
        # kittrial-5bb.643 r3: same leftover-bd guard as the SIGTERM test - the
        # fake bd has no death signal, so stop it and assert none is left.
        bd_pid = int(marker.read_text(encoding='utf-8').strip())
        self.addCleanup(kill_pid, bd_pid, str(self.root / 'bin' / 'bd'))

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        kill_pid(bd_pid, str(self.root / 'bin' / 'bd'))
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=5),
                        'temporary Dolt PID %d survived SIGKILL of restore-new' % dolt_pid)
        self.assertFalse(port_up(self.db_port))
        self.assertTrue(wait_for(lambda: not processes_matching(str(self.root / 'bin' / 'bd')), timeout=8),
                        'fake bd from the fixture outlived the test (leftover process)')

    def test_non_dolt_listener_on_db_port_is_refused_and_never_starts_second_server(self):
        """Condition 3 & 6(b): a non-Dolt TCP listener on the DB port is refused without spawning Dolt."""
        for label, banner in (('silent-tcp', None), ('http-banner', b'HTTP/1.1 400 Bad Request\r\n\r\n')):
            with self.subTest(listener=label):
                other = NonDoltListener(self.db_port, banner=banner)
                try:
                    code, _, err = self.run_cli('restore-new', 'src', 'dstnondolt')
                finally:
                    other.close()
                self.assertEqual(code, 1)
                self.assertIn('already in use', err)
                self.assertIn('SELECT 1', err)
                self.assertIn('a second Dolt server was not started', err)
                self.assertIn('Nothing was changed.', err)
                self.assertEqual(self.read_starts(), [], 'must never spawn a second Dolt when port is held')
                self.assertFalse((self.root / 'projects' / 'dstnondolt').exists())

    def test_auth_refusal_never_bootstraps_credentials_for_temporary_or_running_dolt(self):
        """Condition 2: root auth refusal refuses with 'Nothing was changed.' and never sets a password."""
        self.set_fake_dolt_behavior(server_mode='auth_refusal')
        code, _, err = self.run_cli('restore-new', 'src', 'dstauth')
        self.assertEqual(code, 1)
        self.assertIn('refused the root connection', err)
        self.assertIn('never sets or resets database credentials', err)
        self.assertIn('Nothing was changed.', err)
        self.assertFalse(port_up(self.db_port), 'temporary Dolt must be stopped on auth refusal')
        self.assertEqual(self.read_bootstrap(), [], 'restore must NEVER bootstrap credentials')
        probes = self.read_probes()
        self.assertTrue(probes)
        self.assertTrue(all(p['has_pw'] for p in probes), 'restore must never probe with an empty root password')
        self.assertFalse((self.root / 'projects' / 'dstauth').exists())

        self.set_fake_dolt_behavior(server_mode='normal', expected_password='some-other-password')
        db_env = office_dolt.db_server_env(admin.environment(self.root))
        external_log = self.base / 'external-dolt.log'
        external = office_dolt.spawn_process(office_dolt.dolt_command(self.root), self.root, external_log, db_env)
        self.addCleanup(office_dolt.stop_process, external, time.monotonic() + 5)
        self.assertTrue(wait_for(lambda: port_up(self.db_port), timeout=10))
        starts_before = len(self.read_starts())

        code, _, err = self.run_cli('restore-new', 'src', 'dstauthrunning')
        self.assertEqual(code, 1)
        self.assertIn('refused the root connection', err)
        self.assertIn('Nothing was changed.', err)
        self.assertEqual(len(self.read_starts()), starts_before, 'must not spawn a second Dolt on running auth refusal')
        self.assertEqual(self.read_bootstrap(), [], 'restore must NEVER bootstrap credentials')
        office_dolt.stop_process(external, time.monotonic() + 5)

    def test_configurable_startup_seconds_timeout_stops_child_and_prints_bounded_diagnostic(self):
        """Condition 5: dolt_startup_seconds bounds wait, stops child on timeout, and prints bounded single-line diagnostic."""
        self.assertEqual(office_dolt.dolt_startup_seconds({}), 30)
        self.write_deployment(dolt_startup_seconds=2)
        noisy = ('\x1b[31mRECOVERY_MARKER\x07\r\n' + ('x' * 1500) + '\nTAIL_MARKER\n')
        self.set_fake_dolt_behavior(server_mode='hang', stderr_message=noisy)

        started = time.monotonic()
        code, _, err = self.run_cli('restore-new', 'src', 'dsttimeout')
        elapsed = time.monotonic() - started

        self.assertEqual(code, 1)
        self.assertLess(elapsed, 10.0, 'must honor dolt_startup_seconds=2 rather than 30s default')
        self.assertIn('within 2 seconds', err)
        self.assertIn('Nothing was changed.', err)
        self.assertIn('TAIL_MARKER', err)
        self.assertNotIn('\x1b', err)
        self.assertNotIn('\x07', err)
        self.assertLessEqual(len(err), 900, 'timeout diagnostic must be bounded')
        starts = self.read_starts()
        self.assertEqual(len(starts), 1)
        self.assertFalse(pid_alive(starts[0]['pid']), 'timed-out temporary Dolt must be stopped')
        self.assertFalse(list(self.root.glob('.restore-dolt-*.log')))
        self.assertFalse((self.root / 'projects' / 'dsttimeout').exists())

    def test_early_exit_during_startup_reports_bounded_diagnostic_and_cleans_up(self):
        """If temporary Dolt exits during startup, restore-new reports status and bounded log tail."""
        self.set_fake_dolt_behavior(server_mode='exit_early', exit_code=9,
                                    stderr_message='fatal: cannot open data lock\n')
        code, _, err = self.run_cli('restore-new', 'src', 'dstearly')
        self.assertEqual(code, 1)
        self.assertIn('exited with status 9', err)
        self.assertIn('cannot open data lock', err)
        self.assertIn('Nothing was changed.', err)
        self.assertFalse(list(self.root.glob('.restore-dolt-*.log')))
        self.assertFalse((self.root / 'projects' / 'dstearly').exists())

    def test_invalid_dolt_startup_seconds_refused_in_restore_and_supervisor(self):
        """Invalid dolt_startup_seconds values are refused before starting Dolt in both admin and office_service."""
        for bad in (0, -1, 601, True, False, '5', 2.5, None):
            with self.subTest(dolt_startup_seconds=bad):
                self.write_deployment(dolt_startup_seconds=bad)
                code, _, err = self.run_cli('restore-new', 'src', 'dstbadcfg')
                self.assertEqual(code, 1)
                self.assertIn('dolt_startup_seconds', err)
                self.assertIn('Nothing was changed.', err)
                self.assertEqual(self.read_starts(), [])
                with self.assertRaises(ValueError) as exc:
                    office_service.run(self.root, self.logs, self.config, self.web_port, 5)
                self.assertIn('dolt_startup_seconds', str(exc.exception))

    def test_shared_helper_single_source_of_truth(self):
        """Condition 1: office_service and admin share office_dolt's spawn/stop/PDEATHSIG/env helpers."""
        self.assertIs(office_service._after_fork, office_dolt.after_fork)
        self.assertIs(office_service._stop, office_dolt.stop_process)
        cleaned = office_dolt.db_server_env({
            'PATH': '/usr/bin',
            'DOLT_CLI_PASSWORD': 'secret',
            'BEADS_DOLT_PASSWORD': 'secret',
        })
        self.assertEqual(cleaned, {'PATH': '/usr/bin'})


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux foreground office supervisor only')
class RefusalPinTests(OfficeRuntimeMixin, unittest.TestCase):
    """Condition 6(c) & r2 pins: every test exercises real code and fails when its source mutant is injected."""

    def test_pin_sigterm_during_temporary_dolt_stop_prints_http_notice_and_cleans_up(self):
        """SHOULD-1 (stop-guard): SIGTERM while stopping temporary Dolt exits 143 with the HTTP notice and cleans up."""
        self.set_fake_dolt_behavior(ignore_sigterm_seconds=3.5)
        before_http = self.state_path.read_bytes()
        runner = self.base / 'run_stop_guard.py'
        runner.write_text('''import sys
from unittest import mock
sys.path.insert(0, %r)
import admin
root = %r
def fake_add(r, name, **kw):
    (r / 'projects' / name).mkdir(parents=True, exist_ok=True)
    return {'project': name, 'database': name, 'prefix': name}
sys.argv = ['admin.py', '--root', root, 'restore-new', 'src', 'dststop',
            '--restore-http-state', '--credentials', 'keep']
with mock.patch.object(admin, 'add_project', side_effect=fake_add), \\
     mock.patch.object(admin, 'native_restore', return_value='restored'), \\
     mock.patch.object(admin, 'finish_restore', return_value=None):
    admin.run_main()
''' % (str(KIT), str(self.root)), encoding='utf-8')
        proc = subprocess.Popen(
            [sys.executable, str(runner)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        sigterm_flag = self.root / 'fake-dolt-sigterm.flag'
        self.assertTrue(wait_for(lambda: sigterm_flag.is_file(), timeout=15),
                        'temporary Dolt did not enter its stop phase')
        dolt_pid = int(sigterm_flag.read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        time.sleep(0.2)
        proc.terminate()
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 143, 'expected guarded exit 143, got %r (stderr=%r)' % (proc.returncode, err))
        self.assertIn('The project dststop was restored', err)
        self.assertIn('the HTTP state was NOT restored', err)
        self.assertIn('restore-new src NEWNAME --restore-http-state --credentials keep into a NEW name', err)
        self.assertEqual(self.state_path.read_bytes(), before_http, 'live HTTP state must stay unchanged')
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=8),
                        'temporary Dolt survived interrupted stop')
        self.assertFalse(port_up(self.db_port))
        self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])
        self.assertTrue((self.root / 'fake-dolt-clean-exit.flag').is_file(),
                        'restore-new must wait for temporary Dolt to finish stopping before exiting')

    def test_pin_bootstrap_database_escapes_backslashes_and_never_leaks_password(self):
        """SHOULD-2 (bootstrap-password): failing bootstrap escapes backslashes and never leaks password to error or logs."""
        secret = "Secr3t'Part\\"
        self.password = secret
        self.write_deployment(password=secret, dolt_startup_seconds=3)
        self.set_fake_dolt_behavior(server_mode='normal', expected_password='', bootstrap_fail_echo_query=True)

        db_env = office_dolt.db_server_env(admin.environment(self.root))
        child = office_dolt.spawn_process(
            office_dolt.dolt_command(self.root), self.root, self.base / 'boot-dolt.log', db_env)
        self.addCleanup(office_dolt.stop_process, child, time.monotonic() + 5)
        self.assertTrue(wait_for(lambda: port_up(self.db_port), timeout=10))
        try:
            with self.assertRaises(RuntimeError) as exc:
                office_dolt.bootstrap_database(self.root, admin.config(self.root), admin.environment(self.root))
            msg = str(exc.exception)
            self.assertNotIn(secret, msg)
            self.assertNotIn("Secr3t", msg)
            self.assertNotIn('ALTER USER', msg)
            boot_entries = self.read_bootstrap()
            self.assertTrue(boot_entries)
            self.assertIn("IDENTIFIED BY 'Secr3t''Part\\\\';", boot_entries[-1]['query'])
        finally:
            office_dolt.stop_process(child, time.monotonic() + 5)

        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'office_service.py'), 'run',
             '--root', str(self.root), '--port', str(self.web_port),
             '--logs', str(self.logs), '--config', str(self.config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        _, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn(secret, stderr)
        self.assertNotIn('Secr3t', stderr)
        self.assertNotIn('ALTER USER', stderr)
        for log_file in self.logs.glob('*'):
            text = log_file.read_text(encoding='utf-8', errors='replace')
            self.assertNotIn(secret, text)
            self.assertNotIn('Secr3t', text)

    def test_pin_sigterm_during_startup_wait_stops_temporary_dolt_and_cleans_log(self):
        """SHOULD-3 (R1, CLI): SIGTERM during the startup wait exits 143, stops Dolt, and cleans temp log."""
        self.write_deployment(dolt_startup_seconds=30)
        self.set_fake_dolt_behavior(server_mode='hang')
        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'admin.py'), '--root', str(self.root),
             'restore-new', 'src', 'dstwaitterm', '--restore-http-state', '--credentials', 'keep'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        self.assertTrue(wait_for(lambda: (self.root / 'fake-dolt.pid').is_file()
                                 and bool(list(self.root.glob('.restore-dolt-*.log'))), timeout=15),
                        'restore-new did not enter startup wait')
        dolt_pid = int((self.root / 'fake-dolt.pid').read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        proc.terminate()
        proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 143)
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=8))
        self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])

    def test_pin_direct_temporary_office_dolt_startup_wait_is_signal_guarded(self):
        """SHOULD-3 (R1, direct): calling temporary_office_dolt directly guards SIGTERM during startup wait."""
        self.write_deployment(dolt_startup_seconds=30)
        self.set_fake_dolt_behavior(server_mode='hang')
        runner = self.base / 'run_direct_wait.py'
        runner.write_text('''import sys
from pathlib import Path
sys.path.insert(0, %r)
import admin
try:
    with admin.temporary_office_dolt(Path(%r), holds_office_lock=False):
        pass
except admin.TerminatedBySignal as exc:
    sys.exit(128 + exc.signum)
''' % (str(KIT), str(self.root)), encoding='utf-8')
        proc = subprocess.Popen(
            [sys.executable, str(runner)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        self.assertTrue(wait_for(lambda: (self.root / 'fake-dolt.pid').is_file()
                                 and bool(list(self.root.glob('.restore-dolt-*.log'))), timeout=15),
                        'direct temporary_office_dolt did not enter startup wait')
        dolt_pid = int((self.root / 'fake-dolt.pid').read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        proc.terminate()
        proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 143)
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=8))
        self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])

    def test_pin_supervisor_honors_dolt_startup_seconds(self):
        """SHOULD-3 (R3): office_service.py run honors dolt_startup_seconds rather than hardcoded 30 s."""
        self.write_deployment(dolt_startup_seconds=2)
        self.set_fake_dolt_behavior(server_mode='hang')
        started = time.monotonic()
        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'office_service.py'), 'run',
             '--root', str(self.root), '--port', str(self.web_port),
             '--logs', str(self.logs), '--config', str(self.config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        _, stderr = proc.communicate(timeout=15)
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 1)
        self.assertLess(elapsed, 10.0, 'supervisor did not honor dolt_startup_seconds=2 (elapsed=%.2fs)' % elapsed)
        self.assertIn('within 2 seconds', stderr)
        starts = self.read_starts()
        self.assertEqual(len(starts), 1)
        self.assertFalse(pid_alive(starts[0]['pid']))

    def test_pin_restore_http_state_reuses_hand_started_dolt_and_leaves_it_running(self):
        """NOTE-7 (R2b): --restore-http-state reuses an already-running hand-started Dolt without spawning another."""
        db_env = office_dolt.db_server_env(admin.environment(self.root))
        external_log = self.base / 'hand-dolt.log'
        external = office_dolt.spawn_process(
            office_dolt.dolt_command(self.root), self.root, external_log, db_env)
        self.addCleanup(office_dolt.stop_process, external, time.monotonic() + 5)
        self.assertTrue(wait_for(lambda: office_service._database_ready(self.root), timeout=10))
        starts_before = len(self.read_starts())

        with mock.patch.object(admin, 'add_project', side_effect=self.make_fake_add()), \
                mock.patch.object(admin, 'native_restore', return_value='restored'), \
                mock.patch.object(admin, 'finish_restore', return_value=None):
            code, _, err = self.run_cli(
                'restore-new', 'src', 'dstreuse',
                '--restore-http-state', '--credentials', 'keep',
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.read_starts()), starts_before, 'must reuse hand-started Dolt without spawning a second one')
        self.assertTrue(pid_alive(external.pid), 'hand-started Dolt must remain running after restore-new')
        self.assertTrue(office_service._database_ready(self.root))
        office_dolt.stop_process(external, time.monotonic() + 5)

    def test_pin_never_run_runtime_refused_before_spawn_without_touching_data(self):
        """NOTE-1: a prepared, never-run runtime (missing privileges.db) is refused before spawning Dolt."""
        priv = self.root / 'data' / '.doltcfg' / 'privileges.db'
        priv.unlink()
        (self.root / 'data' / '.doltcfg').rmdir()
        before_data = sorted(str(p.relative_to(self.root / 'data')) for p in (self.root / 'data').rglob('*'))

        code, _, err = self.run_cli('restore-new', 'src', 'dstneverrun',
                                    '--restore-http-state', '--credentials', 'keep')
        self.assertEqual(code, 1)
        self.assertIn('privileges.db', err)
        self.assertIn('Start the office service once, stop it, then run restore-new again.', err)
        self.assertIn('Nothing was changed.', err)
        self.assertEqual(self.read_starts(), [], 'must not spawn Dolt in a never-run runtime')
        after_data = sorted(str(p.relative_to(self.root / 'data')) for p in (self.root / 'data').rglob('*'))
        self.assertEqual(after_data, before_data)
        self.assertFalse((self.root / 'projects' / 'dstneverrun').exists())

    def test_pin_prctl_unavailable_gives_one_line_refusal_no_traceback(self):
        """NOTE-2 / r3 NOTE-F: missing or ENOSYS prctl gives exact parent-death refusal without 'last probe:' or '..'."""
        import errno
        expected = (
            'ValueError: Refusing restore-new: could not start temporary Dolt with parent-death protection '
            '(PR_SET_PDEATHSIG): Exception occurred in preexec_fn. Nothing was changed.'
        )
        for err_obj in (OSError(errno.ENOSYS, 'PR_SET_PDEATHSIG failed'), AttributeError('undefined symbol: prctl')):
            with self.subTest(error=type(err_obj).__name__):
                with mock.patch.object(office_dolt, 'after_fork', side_effect=err_obj):
                    code, _, err = self.run_cli('restore-new', 'src', 'dstnoprctl')
                self.assertEqual(code, 1)
                self.assertEqual(err.strip(), expected)
                self.assertNotIn('last probe:', err)
                self.assertNotIn('..', err)
                self.assertNotIn('Traceback', err)
                self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])
                self.assertFalse((self.root / 'projects' / 'dstnoprctl').exists())

    def test_pin_spawn_oserror_gives_generic_temporary_dolt_refusal_exact(self):
        """r3 NOTE-F: non-prctl spawn OSError says 'could not start the temporary Dolt' without PR_SET_PDEATHSIG."""
        import errno
        cases = [
            ('missing_binary', FileNotFoundError(errno.ENOENT, 'No such file or directory', '/missing/dolt'),
             "ValueError: Refusing restore-new: could not start the temporary Dolt: "
             "[Errno 2] No such file or directory: '/missing/dolt'. Nothing was changed."),
            ('log_open_denied', PermissionError(errno.EACCES, 'Permission denied.', '/tmp/restore.log'),
             "ValueError: Refusing restore-new: could not start the temporary Dolt: "
             "[Errno 13] Permission denied.: '/tmp/restore.log'. Nothing was changed."),
            ('trailing_dot_message', OSError('exec failed.'),
             "ValueError: Refusing restore-new: could not start the temporary Dolt: exec failed. Nothing was changed."),
        ]
        for label, err_obj, expected in cases:
            with self.subTest(case=label):
                with mock.patch.object(office_dolt, 'spawn_process', side_effect=err_obj):
                    code, _, err = self.run_cli('restore-new', 'src', 'dstspawnerr')
                self.assertEqual(code, 1)
                self.assertEqual(err.strip(), expected)
                self.assertNotIn('PR_SET_PDEATHSIG', err)
                self.assertNotIn('last probe:', err)
                self.assertNotIn('..', err)
                self.assertNotIn('Traceback', err)
                self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])
                self.assertFalse((self.root / 'projects' / 'dstspawnerr').exists())

        # r4 NOTE-C: an overlong spawn OSError (>240 chars) preserves a clear [truncated] marker without '..'.
        long_path = '/home/beads/' + ('x' * 310) + '/.restore-dolt-x.log'
        long_err = PermissionError(errno.EACCES, 'Permission denied', long_path)
        with mock.patch.object(office_dolt, 'spawn_process', side_effect=long_err):
            code, _, err = self.run_cli('restore-new', 'src', 'dstspawnlong')
        self.assertEqual(code, 1)
        self.assertIn('[truncated]. Nothing was changed.', err.strip())
        self.assertNotIn('PR_SET_PDEATHSIG', err)
        self.assertNotIn('last probe:', err)
        self.assertNotIn('..', err)
        self.assertLessEqual(len(office_dolt.format_error_detail(long_err, max_chars=240)), 240)
        self.assertTrue(office_dolt.format_error_detail(long_err, max_chars=240).endswith(' [truncated]'))

    def test_pin_sigint_during_temporary_dolt_stop_names_sigint_and_keeps_warnings(self):
        """r3/r4 NOTE-C, NOTE-G, NOTE-A, NOTE-E: Ctrl-C during Dolt stop names (SIGINT), rewrites exit-3 authority text, and keeps end notes."""
        # kittrial-5bb.643 r2/r3: sigint_gate_seconds arms the fake's bounded
        # handshake - its SIGTERM handler holds the stop window open until the
        # test writes the sigint-sent marker right after send_signal(SIGINT).
        # r3: gate widened to 25 s and the runner (test code) patches
        # office_dolt.DOLT_STOP_SECONDS to 30 for this child, so under load the
        # handshake - not the runner's own 5 s SIGKILL escalation - ends the
        # stop window; the graceful-exit shape the koopa load run hit cannot
        # preempt the signal any more.
        # r4: the fixture itself now clears a stale sigint-sent marker at
        # startup and announces its armed gate (fake-dolt-gate-armed.flag,
        # pid + bound); the test waits for that record, so a gate defeated by
        # leftover state fails NAMED - with the behaviour file and flags it
        # saw - instead of discarding SIGINT on an exited child (exit 3).
        # r5: load-independent window. koopa hit the r4 pin 3/3 inside the
        # tail of a heavy job (passed 6/6 minutes later; order bisect clean):
        # under starvation the fake's 25 s gate bound expired between poll
        # slices while the send was still pending, the fake self-exited
        # (clean-exit flag set, pid dead) and the late SIGINT was discarded
        # (exit 3). The gate is now closed only by the marker handshake
        # ('unbounded'), the runner's DOLT stop deadline is 300 s so the
        # SIGKILL escalation cannot end the window under the signal either,
        # and the test's own latch/communicate patience (90 s) is the only
        # clock left - its expiry fails named, never as a changed exit shape.
        # r6: koopa then failed r5 3/3 in the SAME early-clean-exit shape at
        # load 9-11 with no burners (passing minutes later): the unbounded
        # gate ended before the SIGINT while the runner demonstrably lived
        # on into the 10 s .review-writes.lock wait and exit 3. On goomba
        # the fake's PPid IS the runner (verified live during a held gate),
        # so r5's getppid leak-break is the only exit that fits - the fake's
        # parentage differs on koopa and is not ours to depend on. The leak
        # break now tracks the handshake's AUTHOR (this process,
        # gate_owner_pid in the behavior): alive by construction whenever
        # the ack can still arrive, dead exactly when it never will. The
        # armed record publishes both ppid readings so any recurrence names
        # its lineage.
        # r7: koopa window 1 (18:33-18:35Z, load 6-11, merge 4fdcbd2a, CI
        # 47175126326) failed r6 3/3 and the r6 record finally named the
        # mechanism: gate_end_reason=marker, owner alive, ppid unchanged
        # (762624 at start, arm and exit) - no reparent, no lineage break.
        # The marker means SENT, not RECEIVED: the test writes it right
        # after send_signal, the fake released on it and clean-exited, the
        # stop completed, and the SIGINT reached the restore only after the
        # stop window had closed (no notice; the 10 s lock wait; exit 3).
        # The handshake is now ordered on the RESTORE's own acknowledgment:
        # the runner wraps office_dolt.stop_process and writes
        # fake-dolt-sigint-ack.flag exactly where the KeyboardInterrupt
        # unwinds the stop call, and the fake's gate releases only on that
        # ack - so the window is open by construction whenever the signal
        # is finally handled, however late its delivery. The sent marker
        # stays as a diagnostic (marker_seen_at_end in the record), and the
        # delayed-delivery pin below fails on r6's marker-released gate by
        # construction.
        # r8 (request pin-can-deadlock / pin-why-and-fix): r7's pins HUNG -
        # hosted CI 47263527854 (ubuntu 3.13) and goomba unpinned 5/5 plus the
        # merge alone 2/2 - as communicate timeouts, with no named failure.
        # Reproduced on goomba: the module started as a BACKGROUND job of a
        # non-interactive shell inherits SIG_IGN for SIGINT and Python keeps an
        # inherited ignore, so the runner discarded the signal the test sent,
        # no KeyboardInterrupt ever unwound the stop, no ack was written, and
        # the fake held its unbounded gate while the restore waited on its
        # 300 s stop deadline - past the test's 90 s patience every time.
        # Foreground, unpinned, r7 passes 10/10 on the same 88 cores: the
        # many-core reading is refuted, the inherited-ignore reading proven.
        # r8: (1) the runner records what it inherited and installs the handler
        # a foreground start would have had (the pin is about what restore-new
        # does with a SIGINT it RECEIVES); (2) the gate is bounded after the
        # sent marker (GATE_AFTER_MARKER_SECONDS), so a sent-but-never-handled
        # signal ends the window on its own clock and the record names it;
        # (3) the test's patience expires named, carrying the gate record and
        # the runner's kernel signal state read just before the send.
        # r9: pin the post-marker gate bound independently of its own constant
        # (so raising GATE_AFTER_MARKER_SECONDS fails immediately rather than
        # widening the check), and anchor both gate deadline and ack delay to
        # atomically published MONOTONIC timestamps.
        self.assert_sigint_gate_budget(GATE_AFTER_MARKER_SECONDS)
        self.set_fake_dolt_behavior(ignore_sigterm_seconds=3.5, sigint_gate_seconds='unbounded',
                                    gate_owner_pid=os.getpid(),
                                    gate_after_marker_seconds=GATE_AFTER_MARKER_SECONDS)
        before_http = self.state_path.read_bytes()
        # Plant a valid degraded backup-status.json to also pin NOTE-E (restore_degraded_note kept in stop window).
        backup_status = self.root / 'backups' / 'backup-status.json'
        old_backup_status = backup_status.read_bytes() if backup_status.exists() else None
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        admin.write_backup_status(
            self.root,
            admin.backup_status_record(
                [{'name': 'src', 'status': 'complete', 'completed_at': stamp,
                  'degraded': 'task-files checksum mismatch in backup'}],
                'named', stamp,
            ),
        )
        def restore_backup_status():
            if old_backup_status is None:
                if backup_status.exists():
                    backup_status.unlink()
            else:
                backup_status.write_bytes(old_backup_status)
        self.addCleanup(restore_backup_status)

        runner = self.base / 'run_sigint_stop.py'
        runner.write_text('''import json, os, sys, time
from pathlib import Path
from unittest import mock
sys.path.insert(0, %r)
import admin
import office_dolt
root = %r
%s# kittrial-5bb.643 r7/r9: the restore acknowledges the SIGINT exactly where it
# receives it - the KeyboardInterrupt unwinding the Dolt stop call - publishing
# its own MONOTONIC timestamp atomically; the fake's gate releases only on this,
# never on the test's sent marker.
ack_flag = Path(root) / 'fake-dolt-sigint-ack.flag'
_real_stop = office_dolt.stop_process
def _ack_stop(child, deadline):
    try:
        return _real_stop(child, deadline)
    except KeyboardInterrupt:
        tmp = ack_flag.with_name(ack_flag.name + '.tmp.%%d' %% os.getpid())
        tmp.write_text(json.dumps({'pid': os.getpid(), 'ack_monotonic': time.monotonic()}), encoding='utf-8')
        os.replace(tmp, ack_flag)
        raise
def fake_add(r, name, **kw):
    (r / 'projects' / name).mkdir(parents=True, exist_ok=True)
    return {'project': name, 'database': name, 'prefix': name}
def fake_finish(r, args, snapshot, step):
    args.task_files_warning = 'task files of dstsigint: mismatch warning'
    return admin.authority_not_regranted(Path(r), 'src', ['alice'], [], actor='op1', reason='restore')
sys.argv = ['admin.py', '--root', root, 'restore-new', 'src', 'dstsigint',
            '--restore-http-state', '--credentials', 'keep']
with mock.patch.object(admin, 'add_project', side_effect=fake_add), \\
     mock.patch.object(admin, 'native_restore', return_value='restored'), \\
     mock.patch.object(admin, 'finish_restore', side_effect=fake_finish), \\
     mock.patch.object(office_dolt, 'DOLT_STOP_SECONDS', 300), \\
     mock.patch.object(office_dolt, 'stop_process', side_effect=_ack_stop):
    admin.run_main()
''' % (str(KIT), str(self.root), RUNNER_SIGINT_PREAMBLE), encoding='utf-8')
        proc = subprocess.Popen(
            [sys.executable, str(runner)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        sigterm_flag = self.root / 'fake-dolt-sigterm.flag'
        gate_armed = self.root / 'fake-dolt-gate-armed.flag'

        def stop_window_armed():
            # kittrial-5bb.643 r4/r5/r8/r9: the stop window counts as open only
            # when the fake that announced it (sigterm flag pid) also confirmed
            # its gate is armed within the independent post-marker ceiling
            # (SIGINT_MAX_GATE_AFTER_MARKER_SECONDS), never self-referentially
            # against GATE_AFTER_MARKER_SECONDS.
            pid_text = (sigterm_flag.read_text(encoding='utf-8').strip()
                        if sigterm_flag.is_file() else '')
            if not pid_text or not gate_armed.is_file():
                return False
            try:
                armed = json.loads(gate_armed.read_text(encoding='utf-8'))
            except ValueError:
                return False
            return is_armed_gate_record_valid(armed, int(pid_text))

        def gate_failure_note():
            behavior_file = self.root / 'fake-dolt-behavior.json'
            return 'stop-window fixture defeated: behavior=%r armed=%r flags=%r' % (
                behavior_file.read_text(encoding='utf-8')
                if behavior_file.is_file() else None,
                gate_armed.read_text(encoding='utf-8')
                if gate_armed.is_file() else None,
                sorted(p.name for p in self.root.glob('fake-dolt-*')))

        # kittrial-5bb.643: the flag is written at the fake Dolt's SIGTERM-handler
        # entry, so waiting for its CONTENT (not only its existence) is waiting for
        # the child's explicit signal that the stop window is open; r4 additionally
        # requires the fake's gate-armed record for the same pid.
        # r5: 90 s latch patience - under load the armed record can sit
        # unread while this process waits for a slice; the latch itself must
        # not be the clock that false-fails.
        self.assertTrue(wait_for(stop_window_armed, timeout=90),
                        'temporary Dolt did not arm its stop-window gate (%s)'
                        % gate_failure_note())
        dolt_pid = int(sigterm_flag.read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        # kittrial-5bb.643: no fixed sleep before SIGINT - it only burned stop-window
        # margin. A signal sent to a restore that already exited is silently discarded
        # on a dead child (the observed exit-3 flake). r5: with the unbounded gate
        # the stop window cannot close before the test's marker, and the runner's
        # 300 s escalation horizon keeps it blocked in the stop, so a non-None poll
        # here names a temporary Dolt that died before the handshake - not a
        # schedule race - and the note after the send names the discarded shape,
        # so every failure is a named one.
        self.assertIsNone(proc.poll(),
                          'the restore exited before SIGINT was sent (%r); with an '
                          'unbounded gate the stop window cannot close first, so the '
                          'temporary Dolt died before the marker handshake '
                          '(kittrial-5bb.643 r5 shape)'
                          % proc.returncode)
        # kittrial-5bb.643 r8: read the runner's kernel signal state BEFORE the
        # send, so every failure below can say whether the SIGINT was even
        # deliverable; a runner with SIGINT ignored at the kernel level is the
        # r7 hang's exact shape and is refused here, by name, before any wait.
        runner_state = signal_state(proc.pid)
        self.assertFalse(runner_state.get('sigint_ignored'),
                         'the restore has SIGINT ignored at the kernel level (%r): the signal '
                         'would be discarded, no ack would follow, and the gate would hold '
                         '(kittrial-5bb.643 r7 hang shape; runner SIGINT record=%r; gate record=%s)'
                         % (runner_state, runner_sigint_record(self.root), gate_armed_text(self.root)))
        sent_monotonic = time.monotonic()
        proc.send_signal(signal.SIGINT)
        sent_record = write_sigint_sent_marker(self.root, sent_monotonic=sent_monotonic)
        _, err = self.communicate_named(proc, SIGINT_OUTER_WAIT_SECONDS, 'the restore', dolt_pid, runner_state)
        self.assertEqual(proc.returncode, 130, 'expected SIGINT exit 130, got %r (stderr=%r)%s'
                         % (proc.returncode, err,
                            sigint_late_exit_note(self.root, dolt_pid, err, runner_state)))
        expected_notice = (
            'The project dstsigint was restored, but restore-new was stopped while its temporary Dolt '
            'was being stopped (SIGINT): the HTTP state was NOT restored. To restore it, run '
            'restore-new src NEWNAME --restore-http-state --credentials keep into a NEW name; '
            'the clone dstsigint can then be retired (admin.py retire-project dstsigint --actor OPERATOR '
            '--reason REASON, with --force when it holds issues), and its name stays reserved: '
            'a retired name is never reused.'
        )
        err_lines = err.strip().splitlines()
        self.assertEqual(err_lines[0], expected_notice)
        self.assertIn('task-files checksum mismatch in backup', err)
        self.assertIn('WARNING: the project was restored, but deployment authority the backup records was NOT re-granted:', err)
        self.assertIn('restore-new was stopped; the authority above was NOT re-granted.', err_lines)
        self.assertNotIn('restore-new exits 3', err)
        self.assertNotIn('the restore is complete', err)
        self.assertIn('backup-authority src', err)
        self.assertIn('task files of dstsigint: mismatch warning', err_lines)
        self.assertNotIn('()', err)
        self.assertEqual(self.state_path.read_bytes(), before_http)
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=8))
        self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])
        # kittrial-5bb.643 r7/r8/r9: the gate must have ended on the restore's
        # acknowledgment, with monotonic timestamps proving the ack arrived
        # inside the independent post-marker budget.
        gate_final = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate_final.get('gate_end_reason'), 'ack',
                         "stop-window gate ended without the restore's SIGINT acknowledgment "
                         '(kittrial-5bb.643 r7 handshake): %r' % (gate_final,))
        ack_record = read_sigint_ack(self.root)
        self.assertIsNotNone(ack_record,
                             'the restore never wrote a monotonic SIGINT ack (kittrial-5bb.643 r7/r9 handshake)')
        self.assertEqual(ack_record.get('pid'), proc.pid)
        ack_delay = ack_record['ack_monotonic'] - sent_record['sent_monotonic']
        self.assertGreaterEqual(ack_delay, 0.0)
        self.assertLess(ack_delay, GATE_AFTER_MARKER_SECONDS,
                        'ack arrived after the post-marker bound (kittrial-5bb.643 r9): delay=%.3f gate=%r'
                        % (ack_delay, gate_final))
        self.assertLess(ack_delay, SIGINT_MAX_GATE_AFTER_MARKER_SECONDS,
                        'ack arrived after the independent ceiling (kittrial-5bb.643 r9): delay=%.3f gate=%r'
                        % (ack_delay, gate_final))
        self.assertTrue(gate_final.get('ack_seen_at_end'),
                        'gate record lacks ack fact (kittrial-5bb.643 r8 record): %r' % (gate_final,))
        self.assertEqual(gate_final.get('ack_monotonic'), ack_record['ack_monotonic'],
                         'gate record ack_monotonic must match runner ack (kittrial-5bb.643 r9): %r' % (gate_final,))
        self.assertIn('marker_seen_at_end', gate_final,
                      'gate record lacks marker_seen_at_end key (kittrial-5bb.643 r8 record): %r' % (gate_final,))
        if gate_final.get('marker_monotonic') is not None:
            self.assertEqual(gate_final['marker_monotonic'], sent_record['sent_monotonic'],
                             'gate record must anchor to sent_monotonic (kittrial-5bb.643 r9): %r' % (gate_final,))

        # Clear degraded backup-status before plain restore-new check so expected stderr is exact.
        restore_backup_status()

        # Plain restore-new (without --restore-http-state) on SIGINT during Dolt stop.
        # Clear the first phase's stop-window flags so the second fake's gate starts closed.
        for stale_name in ('fake-dolt-sigterm.flag', 'fake-dolt-sigint-sent.flag',
                           'fake-dolt-sigint-ack.flag',
                           'fake-dolt-clean-exit.flag', 'fake-dolt-gate-armed.flag',
                           RUNNER_SIGINT_RECORD):
            stale = self.root / stale_name
            if stale.exists():
                stale.unlink()
        # kittrial-5bb.643 r4: re-assert the fixture behaviour before the second
        # restore, so no mid-test writer can hand the second fake a gateless
        # stop window (r5: same unbounded gate as phase 1).
        self.set_fake_dolt_behavior(ignore_sigterm_seconds=3.5, sigint_gate_seconds='unbounded',
                                    gate_owner_pid=os.getpid(),
                                    gate_after_marker_seconds=GATE_AFTER_MARKER_SECONDS)
        runner_plain = self.base / 'run_sigint_stop_plain.py'
        runner_plain.write_text('''import json, os, sys, time
from pathlib import Path
from unittest import mock
sys.path.insert(0, %r)
import admin
import office_dolt
root = %r
%s# kittrial-5bb.643 r7/r9: same atomic monotonic acknowledgment handshake as the first runner.
ack_flag = Path(root) / 'fake-dolt-sigint-ack.flag'
_real_stop = office_dolt.stop_process
def _ack_stop(child, deadline):
    try:
        return _real_stop(child, deadline)
    except KeyboardInterrupt:
        tmp = ack_flag.with_name(ack_flag.name + '.tmp.%%d' %% os.getpid())
        tmp.write_text(json.dumps({'pid': os.getpid(), 'ack_monotonic': time.monotonic()}), encoding='utf-8')
        os.replace(tmp, ack_flag)
        raise
def fake_add(r, name, **kw):
    (r / 'projects' / name).mkdir(parents=True, exist_ok=True)
    return {'project': name, 'database': name, 'prefix': name}
sys.argv = ['admin.py', '--root', root, 'restore-new', 'src', 'dstsigintplain']
with mock.patch.object(admin, 'add_project', side_effect=fake_add), \\
     mock.patch.object(admin, 'native_restore', return_value='restored'), \\
     mock.patch.object(admin, 'finish_restore', return_value=None), \\
     mock.patch.object(office_dolt, 'DOLT_STOP_SECONDS', 300), \\
     mock.patch.object(office_dolt, 'stop_process', side_effect=_ack_stop):
    admin.run_main()
''' % (str(KIT), str(self.root), RUNNER_SIGINT_PREAMBLE), encoding='utf-8')
        proc2 = subprocess.Popen(
            [sys.executable, str(runner_plain)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc2)
        self.assertTrue(wait_for(stop_window_armed, timeout=90),
                        'second temporary Dolt did not arm its stop-window gate (%s)'
                        % gate_failure_note())
        dolt_pid2 = int(sigterm_flag.read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid2)
        self.assertIsNone(proc2.poll(),
                          'the second restore exited before SIGINT was sent (%r); with '
                          'an unbounded gate the stop window cannot close first, so the '
                          'second temporary Dolt died before the marker handshake '
                          '(kittrial-5bb.643 r5 shape)'
                          % proc2.returncode)
        # kittrial-5bb.643 r8/r9: same deliverability check (carrying armed gate record) and named patience as phase 1.
        runner_state2 = signal_state(proc2.pid)
        self.assertFalse(runner_state2.get('sigint_ignored'),
                         'the second restore has SIGINT ignored at the kernel level (%r): the signal '
                         'would be discarded, no ack would follow, and the gate would hold '
                         '(kittrial-5bb.643 r7 hang shape; runner SIGINT record=%r; gate record=%s)'
                         % (runner_state2, runner_sigint_record(self.root), gate_armed_text(self.root)))
        sent_monotonic2 = time.monotonic()
        proc2.send_signal(signal.SIGINT)
        sent_record2 = write_sigint_sent_marker(self.root, sent_monotonic=sent_monotonic2)
        _, err2 = self.communicate_named(proc2, SIGINT_OUTER_WAIT_SECONDS, 'the second restore', dolt_pid2, runner_state2)
        self.assertEqual(proc2.returncode, 130, 'expected SIGINT exit 130, got %r (stderr=%r)%s'
                         % (proc2.returncode, err2,
                            sigint_late_exit_note(self.root, dolt_pid2, err2, runner_state2)))
        self.assertEqual(
            err2.strip(),
            'The project dstsigintplain was restored, but restore-new was stopped while its temporary Dolt '
            'was being stopped (SIGINT).',
        )
        self.assertNotIn('()', err2)
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid2), timeout=8))
        # kittrial-5bb.643 r7/r8/r9: same handshake and monotonic ack check as phase 1.
        gate_final2 = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate_final2.get('gate_end_reason'), 'ack',
                         "second stop-window gate ended without the restore's SIGINT "
                         'acknowledgment (kittrial-5bb.643 r7 handshake): %r' % (gate_final2,))
        ack_record2 = read_sigint_ack(self.root)
        self.assertIsNotNone(ack_record2,
                             'the second restore never wrote a monotonic SIGINT ack (kittrial-5bb.643 r7/r9 handshake)')
        self.assertEqual(ack_record2.get('pid'), proc2.pid)
        ack_delay2 = ack_record2['ack_monotonic'] - sent_record2['sent_monotonic']
        self.assertGreaterEqual(ack_delay2, 0.0)
        self.assertLess(ack_delay2, GATE_AFTER_MARKER_SECONDS,
                        'second ack arrived after the post-marker bound (kittrial-5bb.643 r9): delay=%.3f gate=%r'
                        % (ack_delay2, gate_final2))
        self.assertLess(ack_delay2, SIGINT_MAX_GATE_AFTER_MARKER_SECONDS,
                        'second ack arrived after the independent ceiling (kittrial-5bb.643 r9): delay=%.3f gate=%r'
                        % (ack_delay2, gate_final2))
        self.assertTrue(gate_final2.get('ack_seen_at_end'),
                        'second gate record lacks ack fact (kittrial-5bb.643 r8 record): %r'
                        % (gate_final2,))
        self.assertEqual(gate_final2.get('ack_monotonic'), ack_record2['ack_monotonic'],
                         'second gate record ack_monotonic must match runner ack (kittrial-5bb.643 r9): %r'
                         % (gate_final2,))
        self.assertIn('marker_seen_at_end', gate_final2,
                      'second gate record lacks marker_seen_at_end key (kittrial-5bb.643 r8 record): %r'
                      % (gate_final2,))
        if gate_final2.get('marker_monotonic') is not None:
            self.assertEqual(gate_final2['marker_monotonic'], sent_record2['sent_monotonic'],
                             'second gate record must anchor to sent_monotonic (kittrial-5bb.643 r9): %r'
                             % (gate_final2,))

    def test_pin_sigint_delayed_after_marker_still_lands_in_open_stop_window(self):
        """r7 NOTE: SIGINT whose delivery is delayed past the sent marker still lands inside the open stop window."""
        # kittrial-5bb.643 r7 (coordinator direction after CI 47175126326):
        # the r6 record showed gate_end_reason=marker with the owner alive and
        # ppid unchanged - the fixture released the fake on the SENT marker,
        # the stop completed, and the restore only received the SIGINT after
        # the window had closed (exit 3, no notice). This pin reproduces that
        # delivery gap deterministically: the runner blocks SIGINT at the
        # kernel level in every thread before the restore starts, so the
        # signal the test sends sits pending while the process runs on, and a
        # helper thread releases the block 15 s later. On the r6 gate
        # (marker-released) the fake exits at once, the restore completes with
        # exit 3, and the still-pending signal dies with the process - the
        # koopa window-1 shape. On the r7 gate the fake holds until the
        # restore's ack, which is written exactly when the delayed
        # KeyboardInterrupt unwinds the Dolt stop, so the signal lands inside
        # the open window no matter how late it came.
        # r8: the helper used to release the block 15 s after the RUNNER'S
        # START, so a restore that took longer than that to reach its stop
        # window outran its own releaser: the thread was gone, the main thread
        # still blocked SIGINT, and the signal the test then sent could never
        # be delivered - a second way to hang. The helper now counts the 15 s
        # from the sent marker itself (gated on the armed record), so the
        # delay is 'after the marker' on every host, however slow the restore.
        # r9: pin the post-marker bound independently, publish complete atomic
        # MONOTONIC timestamps for both the sent marker and the runner's ack,
        # and measure the delayed delivery against the runner's own ack
        # timestamp so late observation by a paused fake Dolt neither erodes
        # the delay floor nor extends the post-marker bound.
        self.assert_sigint_gate_budget(GATE_AFTER_MARKER_SECONDS)
        self.set_fake_dolt_behavior(ignore_sigterm_seconds=3.5, sigint_gate_seconds='unbounded',
                                    gate_owner_pid=os.getpid(),
                                    gate_after_marker_seconds=GATE_AFTER_MARKER_SECONDS)
        runner = self.base / 'run_sigint_stop_delayed.py'
        runner.write_text('''import json, os, signal, sys, threading, time
from pathlib import Path
from unittest import mock
sys.path.insert(0, %r)
import admin
import office_dolt
root = %r
%s# kittrial-5bb.643 r7/r9: same atomic monotonic acknowledgment handshake as the
# other runners - the ack is written where KeyboardInterrupt unwinds the Dolt stop.
ack_flag = Path(root) / 'fake-dolt-sigint-ack.flag'
_real_stop = office_dolt.stop_process
def _ack_stop(child, deadline):
    try:
        return _real_stop(child, deadline)
    except KeyboardInterrupt:
        tmp = ack_flag.with_name(ack_flag.name + '.tmp.%%d' %% os.getpid())
        tmp.write_text(json.dumps({'pid': os.getpid(), 'ack_monotonic': time.monotonic()}), encoding='utf-8')
        os.replace(tmp, ack_flag)
        raise
# kittrial-5bb.643 r7/r8/r9: hold SIGINT kernel-pending in every thread (the
# helper below inherits the blocked mask), then release it DELAY_SECONDS
# after the sender's published sent_monotonic timestamp in SIGINT_SENT_FLAG -
# delivery genuinely after the marker, not a handler-side sleep, which would
# freeze the restore's own progress and hide the window-closing race.
DELAY_SECONDS = 15.0
armed_flag = Path(root) / 'fake-dolt-gate-armed.flag'
sent_flag = Path(root) / 'fake-dolt-sigint-sent.flag'
def _release_sigint():
    until = time.monotonic() + 120.0
    sent_mono = None
    while time.monotonic() < until:
        if armed_flag.exists() and sent_flag.exists():
            try:
                sent_mono = float(json.loads(sent_flag.read_text(encoding='utf-8'))['sent_monotonic'])
                break
            except (OSError, ValueError, KeyError, TypeError):
                pass
        time.sleep(0.05)
    if sent_mono is not None:
        remaining = (sent_mono + DELAY_SECONDS) - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
    else:
        time.sleep(DELAY_SECONDS)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
threading.Thread(target=_release_sigint, daemon=True).start()
def fake_add(r, name, **kw):
    (r / 'projects' / name).mkdir(parents=True, exist_ok=True)
    return {'project': name, 'database': name, 'prefix': name}
def fake_finish(r, args, snapshot, step):
    args.task_files_warning = 'task files of dstsigintdelay: mismatch warning'
    return admin.authority_not_regranted(Path(r), 'src', ['alice'], [], actor='op1', reason='restore')
sys.argv = ['admin.py', '--root', root, 'restore-new', 'src', 'dstsigintdelay',
            '--restore-http-state', '--credentials', 'keep']
with mock.patch.object(admin, 'add_project', side_effect=fake_add), \\
     mock.patch.object(admin, 'native_restore', return_value='restored'), \\
     mock.patch.object(admin, 'finish_restore', side_effect=fake_finish), \\
     mock.patch.object(office_dolt, 'DOLT_STOP_SECONDS', 300), \\
     mock.patch.object(office_dolt, 'stop_process', side_effect=_ack_stop):
    admin.run_main()
''' % (str(KIT), str(self.root), RUNNER_SIGINT_PREAMBLE), encoding='utf-8')
        proc = subprocess.Popen(
            [sys.executable, str(runner)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        sigterm_flag = self.root / 'fake-dolt-sigterm.flag'
        gate_armed = self.root / 'fake-dolt-gate-armed.flag'

        def stop_window_armed():
            pid_text = (sigterm_flag.read_text(encoding='utf-8').strip()
                        if sigterm_flag.is_file() else '')
            if not pid_text or not gate_armed.is_file():
                return False
            try:
                armed = json.loads(gate_armed.read_text(encoding='utf-8'))
            except ValueError:
                return False
            return is_armed_gate_record_valid(armed, int(pid_text))

        self.assertTrue(wait_for(stop_window_armed, timeout=90),
                        'delayed-delivery temporary Dolt did not arm its stop-window gate '
                        '(behavior=%r armed=%r flags=%r)'
                        % ((self.root / 'fake-dolt-behavior.json').read_text(encoding='utf-8')
                           if (self.root / 'fake-dolt-behavior.json').is_file() else None,
                           gate_armed.read_text(encoding='utf-8')
                           if gate_armed.is_file() else None,
                           sorted(p.name for p in self.root.glob('fake-dolt-*'))))
        dolt_pid = int(sigterm_flag.read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        self.assertIsNone(proc.poll(),
                          'the delayed-delivery restore exited before SIGINT was sent (%r); '
                          'with an unbounded ack gate the stop window cannot close first '
                          '(kittrial-5bb.643 r7 shape)' % proc.returncode)
        # kittrial-5bb.643 r8/r9: here SIGINT is blocked on purpose (the delay),
        # so the deliverability check is 'caught by the runner's handler and not
        # ignored'; the refusal also carries the armed gate record.
        runner_state = signal_state(proc.pid)
        self.assertFalse(runner_state.get('sigint_ignored'),
                         'the delayed-delivery restore has SIGINT ignored at the kernel level (%r): '
                         'the signal would be discarded once unblocked, no ack would follow, and the gate '
                         'would hold (kittrial-5bb.643 r7 hang shape; runner SIGINT record=%r; gate record=%s)'
                         % (runner_state, runner_sigint_record(self.root), gate_armed_text(self.root)))
        self.assertTrue(runner_state.get('sigint_caught') and runner_state.get('sigint_blocked'),
                        'the delayed-delivery runner should hold SIGINT caught and blocked before the '
                        'send (kittrial-5bb.643 r7 ordering): %r' % (runner_state,))
        sent_monotonic = time.monotonic()
        proc.send_signal(signal.SIGINT)
        sent_record = write_sigint_sent_marker(self.root, sent_monotonic=sent_monotonic)
        # The delivery is released by the runner's helper thread 15 s after
        # sent_monotonic (r8/r9); the gate holds until the restore's ack, so the
        # stop window is still open when the KeyboardInterrupt finally unwinds it.
        _, err = self.communicate_named(
            proc, SIGINT_OUTER_WAIT_SECONDS, 'the delayed-delivery restore', dolt_pid, runner_state)
        self.assertEqual(proc.returncode, 130, 'expected SIGINT exit 130, got %r (stderr=%r)%s'
                         % (proc.returncode, err,
                            sigint_late_exit_note(self.root, dolt_pid, err, runner_state)))
        err_lines = err.strip().splitlines()
        self.assertEqual(
            err_lines[0],
            'The project dstsigintdelay was restored, but restore-new was stopped while its temporary Dolt '
            'was being stopped (SIGINT): the HTTP state was NOT restored. To restore it, run '
            'restore-new src NEWNAME --restore-http-state --credentials keep into a NEW name; '
            'the clone dstsigintdelay can then be retired (admin.py retire-project dstsigintdelay '
            '--actor OPERATOR --reason REASON, with --force when it holds issues), and its name stays reserved: '
            'a retired name is never reused.')
        # On the r6 gate this same test fails with the koopa window-1 shape:
        # exit 3, the authority warning, no notice - the marker-released gate
        # closed the window before the delayed delivery arrived.
        self.assertNotIn('()', err)
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=8))
        gate_final = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate_final.get('gate_end_reason'), 'ack',
                         'delayed-delivery gate ended without the restore\'s acknowledgment '
                         '(kittrial-5bb.643 r7 handshake): %r' % (gate_final,))
        self.assertTrue(gate_final.get('marker_seen_at_end'),
                        'the sent marker must precede the delayed delivery '
                        '(kittrial-5bb.643 r7 ordering): %r' % (gate_final,))
        self.assertTrue(gate_final.get('ack_seen_at_end'),
                        'delayed-delivery gate record lacks the ack fact (kittrial-5bb.643 r8 record): %r'
                        % (gate_final,))
        # kittrial-5bb.643 r9: measure the delayed delivery from the sender's
        # published monotonic marker to the runner's own monotonic ack timestamp
        # (independent of when a possibly starved fake Dolt polled the marker).
        ack_record = read_sigint_ack(self.root)
        self.assertIsNotNone(ack_record,
                             'delayed-delivery runner never wrote a monotonic SIGINT ack (kittrial-5bb.643 r9)')
        self.assertEqual(ack_record.get('pid'), proc.pid)
        ack_delay = ack_record['ack_monotonic'] - sent_record['sent_monotonic']
        self.assertGreaterEqual(ack_delay, 5.0,
                                'the delayed delivery was not delayed (kittrial-5bb.643 r9 runner ack): '
                                'ack_delay=%.3f gate=%r' % (ack_delay, gate_final))
        self.assertLess(ack_delay, GATE_AFTER_MARKER_SECONDS,
                        'delayed ack arrived after the post-marker bound (kittrial-5bb.643 r9): '
                        'ack_delay=%.3f gate=%r' % (ack_delay, gate_final))
        self.assertLess(ack_delay, SIGINT_MAX_GATE_AFTER_MARKER_SECONDS,
                        'delayed ack arrived after the independent ceiling (kittrial-5bb.643 r9): '
                        'ack_delay=%.3f gate=%r' % (ack_delay, gate_final))
        self.assertEqual(gate_final.get('marker_monotonic'), sent_record['sent_monotonic'],
                         'delayed gate record did not anchor to sent_monotonic (kittrial-5bb.643 r9): %r'
                         % (gate_final,))
        self.assertEqual(gate_final.get('ack_monotonic'), ack_record['ack_monotonic'],
                         'delayed gate record ack_monotonic must match runner ack (kittrial-5bb.643 r9): %r'
                         % (gate_final,))
        self.assertGreaterEqual(float(gate_final.get('ack_after_marker_seconds') or 0), 5.0,
                                'delayed gate record ack_after_marker_seconds eroded (kittrial-5bb.643 r9): %r'
                                % (gate_final,))
        self.assertEqual(gate_final.get('ack_after_marker_seconds'), round(ack_delay, 3),
                         'delayed gate record ack_after_marker_seconds must equal rounded ack-marker difference '
                         '(kittrial-5bb.643 r10): %r' % (gate_final,))
        self.assertGreaterEqual(float(gate_final.get('marker_age_at_end') or 0), 5.0,
                                'delayed gate marker_age_at_end eroded below delay floor (kittrial-5bb.643 r9): %r'
                                % (gate_final,))
        self.assertGreaterEqual(float(gate_final.get('marker_age_at_end') or 0), round(ack_delay, 3) - 0.01,
                                'gate closed earlier than runner ack relative to sent_monotonic '
                                '(kittrial-5bb.643 r9): ack_delay=%.3f gate=%r' % (ack_delay, gate_final))

    def test_pin_sigint_gate_clock_starts_at_marker_not_observer(self):
        """r9 MUST (gate-clock-from-marker): pausing the fake across the send neither extends the bound nor erodes ack delay."""
        sigterm_flag = self.root / 'fake-dolt-sigterm.flag'
        gate_armed = self.root / 'fake-dolt-gate-armed.flag'

        def _clear_flags():
            for name in ('fake-dolt-sigterm.flag', 'fake-dolt-sigint-sent.flag',
                         'fake-dolt-sigint-ack.flag', 'fake-dolt-clean-exit.flag',
                         'fake-dolt-gate-armed.flag'):
                p = self.root / name
                if p.exists():
                    p.unlink()

        def _spawn_and_arm(after_marker_s, log_name):
            _clear_flags()
            self.set_fake_dolt_behavior(ignore_sigterm_seconds=0.2, sigint_gate_seconds='unbounded',
                                        gate_owner_pid=os.getpid(),
                                        gate_after_marker_seconds=after_marker_s)
            db_env = office_dolt.db_server_env(admin.environment(self.root))
            child = office_dolt.spawn_process(
                office_dolt.dolt_command(self.root), self.root, self.base / log_name, db_env)
            self.addCleanup(self.resume_and_kill_fake_dolt, child.pid)
            self.assertTrue(wait_for(lambda: port_up(self.db_port), timeout=15),
                            'fake dolt did not open db port for %s' % log_name)
            child.terminate()
            def _armed():
                pid_text = sigterm_flag.read_text(encoding='utf-8').strip() if sigterm_flag.is_file() else ''
                if not pid_text or not gate_armed.is_file():
                    return False
                try:
                    armed = json.loads(gate_armed.read_text(encoding='utf-8'))
                except ValueError:
                    return False
                return is_armed_gate_record_valid(armed, int(pid_text))
            self.assertTrue(wait_for(_armed, timeout=15),
                            'fake dolt did not arm its gate for %s (armed=%s)' % (log_name, gate_armed_text(self.root)))
            return child

        # 1. late-bound: ack disabled, armed fake paused 2.5 s across the send with a 4.0 s bound.
        # Gate must close at ~4.0 s from sent_monotonic (NOT 2.5 + 4.0 = 6.5 s from late observation).
        child1 = _spawn_and_arm(4.0, 'late-bound.log')
        os.kill(child1.pid, signal.SIGSTOP)
        try:
            sent1 = write_sigint_sent_marker(self.root)
            time.sleep(2.5)
        finally:
            os.kill(child1.pid, signal.SIGCONT)
        # r10 (codexrev R9-M1): the bounded wait only guards a hung child. The deadline is asserted
        # from the gate's OWN record below, never from a sample of the PARENT's clock taken after
        # wait() returned: a delay in the parent alone, after the fake had exited 0 with a recorded
        # age of 4.003 s, gave a false deadline failure at 6.349 s (late_waiter). Of the parent's
        # sample only the lower bound is read, which a late sample can only lengthen.
        self.assertEqual(child1.wait(timeout=10), 0)
        elapsed1 = time.monotonic() - sent1['sent_monotonic']
        gate1 = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate1.get('gate_end_reason'), 'bound-after-marker', '%r' % (gate1,))
        self.assertTrue(gate1.get('marker_seen_at_end'), '%r' % (gate1,))
        self.assertFalse(gate1.get('ack_seen_at_end'), '%r' % (gate1,))
        self.assertGreaterEqual(elapsed1, 4.0, 'late-bound closed before bound: elapsed=%.3f gate=%r' % (elapsed1, gate1))
        # The deadline itself: the gate ended no later than the bound (plus its 20 ms poll and the
        # exit), measured on the marker's own clock. A gate clock that started at the fake's late
        # observation would end at 2.5 + 4.0 s and fail here and on marker_monotonic below.
        self.assertGreaterEqual(float(gate1.get('marker_age_at_end') or 0), 4.0, '%r' % (gate1,))
        self.assertLess(float(gate1.get('marker_age_at_end')), 5.6, '%r' % (gate1,))
        self.assertEqual(gate1.get('marker_monotonic'), sent1['sent_monotonic'], '%r' % (gate1,))
        self.assertIsNone(gate1.get('ack_monotonic'), '%r' % (gate1,))
        self.assertEqual(gate1.get('owner_state_at_end'), 'alive', '%r' % (gate1,))
        self.assertIn('ppid_at_start', gate1)
        self.assertIn('ppid_at_arm', gate1)
        self.assertIn('ppid_at_exit', gate1)

        # 2. late-observer (before ack): armed fake paused 2.0 s across the send, ack written at 2.6 s.
        # Gate must report marker_age_at_end >= 2.4 s (NOT ~0.6 s from late observation).
        child2 = _spawn_and_arm(8.0, 'late-observer-pre.log')
        os.kill(child2.pid, signal.SIGSTOP)
        try:
            sent2 = write_sigint_sent_marker(self.root)
            time.sleep(2.0)
        finally:
            os.kill(child2.pid, signal.SIGCONT)
        time.sleep(0.6)
        ack2 = write_sigint_ack(self.root, pid=os.getpid())
        self.assertEqual(child2.wait(timeout=10), 0)
        gate2 = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate2.get('gate_end_reason'), 'ack', '%r' % (gate2,))
        self.assertTrue(gate2.get('marker_seen_at_end'), '%r' % (gate2,))
        self.assertTrue(gate2.get('ack_seen_at_end'), '%r' % (gate2,))
        self.assertGreaterEqual(float(gate2.get('marker_age_at_end') or 0), 2.4,
                                'late-observer eroded marker_age_at_end: %r' % (gate2,))
        self.assertEqual(gate2.get('marker_monotonic'), sent2['sent_monotonic'], '%r' % (gate2,))
        self.assertEqual(gate2.get('ack_monotonic'), ack2['ack_monotonic'], '%r' % (gate2,))
        self.assertGreaterEqual(float(gate2.get('ack_after_marker_seconds') or 0), 2.4, '%r' % (gate2,))
        # r10 (codexrev R9-S1): the reported delay IS the difference of the two published samples,
        # to the record's own 3 decimals. A range of 2.4..8.0 s let an origin moved to the gate's
        # start stay green (2.659 s reported for an actual 2.606 s).
        self.assertEqual(gate2.get('ack_after_marker_seconds'),
                         round(ack2['ack_monotonic'] - sent2['sent_monotonic'], 3), '%r' % (gate2,))

        # 3. late-observer (paused past ack): ack arrives at 1.2 s while fake is still paused until 1.8 s.
        # Fake must still read sent_monotonic and ack_monotonic on exit rather than recording None.
        child3 = _spawn_and_arm(8.0, 'late-observer-post.log')
        os.kill(child3.pid, signal.SIGSTOP)
        try:
            sent3 = write_sigint_sent_marker(self.root)
            time.sleep(1.2)
            ack3 = write_sigint_ack(self.root, pid=os.getpid())
            time.sleep(0.6)
        finally:
            os.kill(child3.pid, signal.SIGCONT)
        self.assertEqual(child3.wait(timeout=10), 0)
        gate3 = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate3.get('gate_end_reason'), 'ack', '%r' % (gate3,))
        self.assertTrue(gate3.get('marker_seen_at_end'), '%r' % (gate3,))
        self.assertTrue(gate3.get('ack_seen_at_end'), '%r' % (gate3,))
        self.assertGreaterEqual(float(gate3.get('marker_age_at_end') or 0), 1.7, '%r' % (gate3,))
        self.assertEqual(gate3.get('marker_monotonic'), sent3['sent_monotonic'], '%r' % (gate3,))
        self.assertEqual(gate3.get('ack_monotonic'), ack3['ack_monotonic'], '%r' % (gate3,))
        self.assertGreaterEqual(float(gate3.get('ack_after_marker_seconds') or 0), 1.1, '%r' % (gate3,))
        self.assertEqual(gate3.get('ack_after_marker_seconds'),
                         round(ack3['ack_monotonic'] - sent3['sent_monotonic'], 3), '%r' % (gate3,))

    def test_pin_sigint_missing_ack_closes_gate_before_outer_wait_and_budget_is_independent(self):
        """r9 SHOULD (budget-pin-independent): budget ceiling is independent and missing ack ends bound-after-marker before outer wait."""
        # Independent budget checks: raising GATE_AFTER_MARKER_SECONDS (e.g. to 110 s)
        # cannot widen the accepted ceiling or satisfy is_armed_gate_record_valid.
        self.assert_sigint_gate_budget(GATE_AFTER_MARKER_SECONDS)
        self.assertFalse(
            is_armed_gate_record_valid(
                {'pid': 12345, 'gate_seconds': 'unbounded', 'gate_after_marker_seconds': 110.0},
                12345),
            'armed-record check must reject a post-marker bound (110 s) past the independent ceiling')
        self.assertFalse(
            is_armed_gate_record_valid(
                {'pid': 12345, 'gate_seconds': 'unbounded', 'gate_after_marker_seconds': 0.0},
                12345),
            'armed-record check must reject a non-positive post-marker bound')
        self.assertTrue(
            is_armed_gate_record_valid(
                {'pid': 12345, 'gate_seconds': 'unbounded',
                 'gate_after_marker_seconds': GATE_AFTER_MARKER_SECONDS},
                12345))

        # Real missing-ack run using GATE_AFTER_MARKER_SECONDS and SIGINT_OUTER_WAIT_SECONDS:
        # runner intentionally ignores SIGINT so no ack is ever written; gate must close on
        # bound-after-marker and the runner must finish BEFORE the 90 s outer communicate wait.
        self.set_fake_dolt_behavior(ignore_sigterm_seconds=3.5, sigint_gate_seconds='unbounded',
                                    gate_owner_pid=os.getpid(),
                                    gate_after_marker_seconds=GATE_AFTER_MARKER_SECONDS)
        runner = self.base / 'run_sigint_missing_ack.py'
        runner.write_text('''import json, os, signal, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, %r)
import admin
import office_dolt
root = %r
signal.signal(signal.SIGINT, signal.SIG_IGN)
(Path(root) / %r).write_text(json.dumps({
    'pid': os.getpid(),
    'inherited': 'ignored-by-test',
    'installed': 'SIG_IGN',
}), encoding='utf-8')
def fake_add(r, name, **kw):
    (r / 'projects' / name).mkdir(parents=True, exist_ok=True)
    return {'project': name, 'database': name, 'prefix': name}
sys.argv = ['admin.py', '--root', root, 'restore-new', 'src', 'dstsigintnoack']
with mock.patch.object(admin, 'add_project', side_effect=fake_add), \\
     mock.patch.object(admin, 'native_restore', return_value='restored'), \\
     mock.patch.object(admin, 'finish_restore', return_value=None), \\
     mock.patch.object(office_dolt, 'DOLT_STOP_SECONDS', 300):
    admin.run_main()
''' % (str(KIT), str(self.root), RUNNER_SIGINT_RECORD), encoding='utf-8')
        proc = subprocess.Popen(
            [sys.executable, str(runner)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        sigterm_flag = self.root / 'fake-dolt-sigterm.flag'
        gate_armed = self.root / 'fake-dolt-gate-armed.flag'

        def stop_window_armed():
            pid_text = (sigterm_flag.read_text(encoding='utf-8').strip()
                        if sigterm_flag.is_file() else '')
            if not pid_text or not gate_armed.is_file():
                return False
            try:
                armed = json.loads(gate_armed.read_text(encoding='utf-8'))
            except ValueError:
                return False
            return is_armed_gate_record_valid(armed, int(pid_text))

        self.assertTrue(wait_for(stop_window_armed, timeout=90),
                        'missing-ack temporary Dolt did not arm its stop-window gate (armed=%s)'
                        % gate_armed_text(self.root))
        dolt_pid = int(sigterm_flag.read_text(encoding='utf-8').strip())
        self.addCleanup(self.kill_fake_dolt, dolt_pid)
        self.assertIsNone(proc.poll())
        runner_state = signal_state(proc.pid)
        self.assertTrue(runner_state.get('sigint_ignored'),
                        'missing-ack test runner should have SIGINT ignored: %r' % (runner_state,))
        sent_monotonic = time.monotonic()
        proc.send_signal(signal.SIGINT)
        sent_record = write_sigint_sent_marker(self.root, sent_monotonic=sent_monotonic)
        _, err = self.communicate_named(
            proc, SIGINT_OUTER_WAIT_SECONDS, 'the missing-ack restore', dolt_pid, runner_state)
        elapsed = time.monotonic() - sent_record['sent_monotonic']
        self.assertEqual(proc.returncode, 0,
                         'expected missing-ack plain restore to finish after bound-after-marker, '
                         'got %r (stderr=%r, gate=%s)'
                         % (proc.returncode, err, gate_armed_text(self.root)))
        self.assertTrue(wait_for(lambda: not pid_alive(dolt_pid), timeout=8))
        gate_final = json.loads(gate_armed.read_text(encoding='utf-8'))
        self.assertEqual(gate_final.get('gate_end_reason'), 'bound-after-marker',
                         'missing-ack gate must close on bound-after-marker before outer wait: %r'
                         % (gate_final,))
        self.assertTrue(gate_final.get('marker_seen_at_end'), '%r' % (gate_final,))
        self.assertFalse(gate_final.get('ack_seen_at_end'), '%r' % (gate_final,))
        self.assertEqual(gate_final.get('marker_monotonic'), sent_record['sent_monotonic'], '%r' % (gate_final,))
        self.assertIsNone(gate_final.get('ack_monotonic'), '%r' % (gate_final,))
        self.assertEqual(gate_final.get('owner_state_at_end'), 'alive', '%r' % (gate_final,))
        self.assertIn('ppid_at_start', gate_final)
        self.assertIn('ppid_at_arm', gate_final)
        self.assertIn('ppid_at_exit', gate_final)
        self.assertGreaterEqual(float(gate_final.get('marker_age_at_end') or 0),
                                GATE_AFTER_MARKER_SECONDS - 0.05, '%r' % (gate_final,))
        self.assertLess(float(gate_final.get('marker_age_at_end')),
                        SIGINT_MAX_GATE_AFTER_MARKER_SECONDS, '%r' % (gate_final,))
        self.assertLess(elapsed, SIGINT_OUTER_WAIT_SECONDS,
                        'missing-ack run exceeded outer wait: elapsed=%.3f gate=%r'
                        % (elapsed, gate_final))

    def test_pin_cleanup_stale_restore_logs_keeps_symlinks_dirs_subfolders_and_other_logs(self):
        """r4 SHOULD-1 (C1, C1b, C2, C2b): cleanup_stale_restore_logs removes only regular root .restore-dolt-*.log files."""
        sandbox = self.base / 'cleanup-sandbox'
        outside = sandbox / 'outside'
        rt = sandbox / 'rt'
        outside.mkdir(parents=True)
        rt.mkdir(parents=True)

        outside_target = outside / 'target.txt'
        outside_target.write_text('outside-secret\n', encoding='utf-8')
        inside_target = rt / 'inside.txt'
        inside_target.write_text('inside-keep\n', encoding='utf-8')

        reg_stale = rt / '.restore-dolt-old.log'
        reg_stale.write_text('stale\n', encoding='utf-8')
        outside_link = rt / '.restore-dolt-outlink.log'
        outside_link.symlink_to(outside_target)
        inside_link = rt / '.restore-dolt-inlink.log'
        inside_link.symlink_to('inside.txt')

        matching_dir = rt / '.restore-dolt-dir.log'
        matching_dir.mkdir()
        dir_inner = matching_dir / '.restore-dolt-inner.log'
        dir_inner.write_text('inner\n', encoding='utf-8')

        sub = rt / 'sub'
        sub.mkdir()
        sub_file = sub / '.restore-dolt-sub.log'
        sub_file.write_text('sub\n', encoding='utf-8')

        notes_log = rt / 'notes.log'
        notes_log.write_text('notes\n', encoding='utf-8')
        dolt_log = rt / 'dolt.log'
        dolt_log.write_text('dolt\n', encoding='utf-8')
        plain_name = rt / 'restore-dolt-x.log'
        plain_name.write_text('plain\n', encoding='utf-8')

        removed = office_dolt.cleanup_stale_restore_logs(rt)
        self.assertEqual(removed, 1)
        self.assertFalse(reg_stale.exists(), 'regular root .restore-dolt-*.log must be removed')
        self.assertTrue(outside_link.is_symlink(), 'symlink to outside file must stay (C1b)')
        self.assertTrue(outside_target.is_file(), 'outside symlink target must not be deleted (C1)')
        self.assertEqual(outside_target.read_text(encoding='utf-8'), 'outside-secret\n')
        self.assertTrue(inside_link.is_symlink(), 'relative symlink must stay (C1b)')
        self.assertTrue(inside_target.is_file(), 'inside symlink target must stay (C1)')
        self.assertEqual(inside_target.read_text(encoding='utf-8'), 'inside-keep\n')
        self.assertTrue(matching_dir.is_dir(), 'directory with matching name must stay')
        self.assertTrue(dir_inner.is_file(), 'file inside matching directory must stay')
        self.assertTrue(sub_file.is_file(), 'subfolder matching file must stay (C2b)')
        self.assertTrue(notes_log.is_file(), 'notes.log must stay (C2)')
        self.assertTrue(dolt_log.is_file(), 'dolt.log must stay (C2)')
        self.assertTrue(plain_name.is_file(), 'restore-dolt-x.log without leading dot must stay (C2)')

    def test_pin_office_service_run_keeps_live_restore_log_when_lock_held(self):
        """r4 SHOULD-1 (C3): office_service.py run refuses at office-service.lock before cleaning stale logs."""
        live_log = self.root / '.restore-dolt-live.log'
        live_log.write_text('live restore-new temporary dolt log\n', encoding='utf-8')
        live_inode = live_log.stat().st_ino
        lock_file = (self.root / 'office-service.lock').open('a')
        self.addCleanup(lock_file.close)
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

        proc = subprocess.run(
            [sys.executable, str(KIT / 'office_service.py'), 'run',
             '--root', str(self.root), '--port', str(self.web_port),
             '--logs', str(self.logs), '--config', str(self.config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', timeout=15,
        )
        self.assertEqual(proc.returncode, 1, 'expected rc 1 when office-service.lock is held, got %r (err=%r)' % (proc.returncode, proc.stderr))
        self.assertIn('Office service is already running for this runtime', proc.stderr)
        self.assertTrue(live_log.is_file(), 'live .restore-dolt-*.log must NOT be deleted before lock acquisition (C3)')
        self.assertEqual(live_log.stat().st_ino, live_inode)
        self.assertEqual(live_log.read_text(encoding='utf-8'), 'live restore-new temporary dolt log\n')

    def test_pin_stale_restore_log_and_dead_socket_cleaned_on_next_run(self):
        """NOTE-3 / r3 SHOULD-1: stale .restore-dolt-*.log and dead mysql.sock are cleaned by both restore-new and office_service.py run."""
        stale_log = self.root / '.restore-dolt-stale123.log'
        stale_log.write_text('old crash log\n', encoding='utf-8')
        sock_path = self.root / 'mysql.sock'
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sock_path))
        s.close()
        self.assertTrue(sock_path.exists())

        with mock.patch.object(admin, 'add_project', side_effect=self.make_fake_add()), \
                mock.patch.object(admin, 'native_restore', return_value='restored'), \
                mock.patch.object(admin, 'finish_restore', return_value=None):
            code, _, err = self.run_cli('restore-new', 'src', 'dstclean')
        self.assertEqual(code, 0, err)
        self.assertFalse(stale_log.exists(), 'stale .restore-dolt-*.log should be cleaned up by restore-new')
        self.assertFalse(sock_path.exists(), 'dead mysql.sock should be cleaned up by restore-new')

        # Now verify office_service.py run also cleans stale .restore-dolt-*.log and dead mysql.sock on start.
        stale_log2 = self.root / '.restore-dolt-stale456.log'
        stale_log2.write_text('old crash log 2\n', encoding='utf-8')
        s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s2.bind(str(sock_path))
        s2.close()
        self.assertTrue(stale_log2.exists())
        self.assertTrue(sock_path.exists())
        proc = subprocess.Popen(
            [sys.executable, str(KIT / 'office_service.py'), 'run',
             '--root', str(self.root), '--port', str(self.web_port),
             '--logs', str(self.logs), '--config', str(self.config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        )
        self.addCleanup(self.stop_proc, proc)
        self.assertTrue(wait_for(lambda: not stale_log2.exists() and not sock_path.exists(), timeout=15),
                        'office_service.py run must remove stale .restore-dolt-*.log and dead mysql.sock on start')
        self.stop_proc(proc)

    def test_pin_existing_dolt_auth_refusal_refuses_without_spawning(self):
        """SHOULD-3 (R8): existing Dolt refusing root with real Dolt 2.2.0 text refuses without spawning."""
        self.set_fake_dolt_behavior(server_mode='normal', expected_password='other-root-password')
        db_env = office_dolt.db_server_env(admin.environment(self.root))
        external = office_dolt.spawn_process(
            office_dolt.dolt_command(self.root), self.root, self.base / 'ext-auth.log', db_env)
        self.addCleanup(office_dolt.stop_process, external, time.monotonic() + 5)
        self.assertTrue(wait_for(lambda: port_up(self.db_port), timeout=10))
        starts_before = len(self.read_starts())

        code, _, err = self.run_cli('restore-new', 'src', 'dstextauth')
        self.assertEqual(code, 1)
        self.assertIn('refused the root connection', err)
        self.assertIn('Nothing was changed.', err)
        self.assertEqual(len(self.read_starts()), starts_before)
        self.assertTrue(pid_alive(external.pid))
        office_dolt.stop_process(external, time.monotonic() + 5)

    def test_pin_temporary_dolt_early_exit_refuses_immediately_with_status_and_log(self):
        """SHOULD-3 (R14): temporary Dolt exiting during startup refuses immediately with status and log tail."""
        self.write_deployment(dolt_startup_seconds=15)
        self.set_fake_dolt_behavior(server_mode='exit_early', exit_code=11,
                                    stderr_message='fatal: database demo is locked by another dolt process\n')
        started = time.monotonic()
        code, _, err = self.run_cli('restore-new', 'src', 'dstearlypin')
        elapsed = time.monotonic() - started
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 6.0, 'early exit must not wait out dolt_startup_seconds')
        self.assertIn('exited with status 11', err)
        self.assertIn('locked by another dolt process', err)
        self.assertIn('Nothing was changed.', err)
        self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])

    def test_pin_temporary_dolt_not_ready_in_time_refuses_and_stops_child(self):
        """SHOULD-3 (R15): temporary Dolt that never becomes ready refuses after dolt_startup_seconds and stops child."""
        self.write_deployment(dolt_startup_seconds=1)
        self.set_fake_dolt_behavior(server_mode='hang', stderr_message='still opening table\n')
        code, _, err = self.run_cli('restore-new', 'src', 'dstnotreadypin')
        self.assertEqual(code, 1)
        self.assertIn('within 1 seconds', err)
        self.assertIn('still opening table', err)
        self.assertIn('Nothing was changed.', err)
        starts = self.read_starts()
        self.assertEqual(len(starts), 1)
        self.assertFalse(pid_alive(starts[0]['pid']))
        self.assertEqual(list(self.root.glob('.restore-dolt-*.log')), [])

    def test_pin_office_service_uses_shared_dolt_command(self):
        """NOTE-5: office_service.py uses office_dolt.dolt_command instead of duplicating sql-server argv."""
        src = (KIT / 'office_service.py').read_text(encoding='utf-8')
        self.assertIn('office_dolt.dolt_command(', src)
        self.assertNotIn("'sql-server', '--config'", src)


if __name__ == '__main__':
    unittest.main()
