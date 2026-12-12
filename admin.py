#!/usr/bin/env python3
"""Operator commands for an isolated, user-systemd Beads/Dolt deployment."""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('admin.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer; on an office installation that is the bundled interpreter, INSTALL_ROOT/current/python-runtime/....\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import base64
import contextlib
import csv
import hashlib
import io
import json
import ntpath
import os
import posixpath
import re
import secrets
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import weakref
from pathlib import Path
from contextlib import contextmanager
from bootstrap import install as install_binaries
import actor_names
import record_json
from requirements import content_hash
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

#: The live operation-journal store inside one project directory. It is included in a
#: native project backup through ``snapshot_journal``/``restore_journal`` below (`bd
#: backup` itself covers Dolt only).
JOURNAL_STORE_NAME='.http-operations.sqlite3'

#: The per-run scheduled-backup status file inside the runtime's backups directory.
#: One run writes one record covering the projects it attempted, so an operator's
#: off-machine copy can read which projects have a complete backup pair.
BACKUP_STATUS_NAME='backup-status.json'

#: The per-run record an off-machine ``backup-copy`` publishes BESIDE the completeness record
#: at the destination (kittrial-5bb.160 review 2). A partial run must not remove or rewrite the
#: completeness record already there — that record is the destination's only statement of when
#: the last FULL copy was made and that the skipped projects' copies, which a partial run
#: rightly leaves byte-identical, were complete then — so this file carries the run's own
#: outcome instead: the time, each project copied with the generation copied, each project
#: skipped and why, and which completeness record the skipped projects' copies belong to. Every
#: run (full or partial) writes it, so it never describes a superseded run. It lives only at an
#: operator's off-machine destination, never in a runtime.
BACKUP_COPY_RUN_NAME='backup-copy-run.json'

#: Explicit ceiling for one project's native Dolt sync through the SQL client. Unlike
#: ``bd backup sync``, the SQL client has no fixed ~10 s read timeout, so this only
#: bounds a genuinely hung server; a large database legitimately needs minutes.
BACKUP_SYNC_TIMEOUT=1800

#: Explicit ceiling for one native restore through the SQL client (``restore-new``).
#: ``bd backup restore`` has the same fixed ~10 s read timeout as ``bd backup sync``, so the
#: restore uses the SQL client too, with the same generous bound for a genuinely hung server.
RESTORE_TIMEOUT=BACKUP_SYNC_TIMEOUT

#: Suffix of the durable copy of a project's last COMPLETE coordination sidecar. A
#: failed or interrupted run must never destroy the previous restorable pair, so the
#: last complete sidecar is kept here and ``coordination_backup`` can fall back to it.
LAST_COMPLETE_SUFFIX='.coordination.last-complete.json'
#: The rooms backup is its OWN file beside the coordination sidecar (rooms design section 2,
#: option B): an older kit ignores it, so its fixed restore list never sees an unknown path and
#: its restore still works, without rooms. The schema is the rooms module's; this kit validates
#: every digest before it writes one byte.
ROOMS_SUFFIX='.rooms.json'
INTERVIEWS_SUFFIX='.interviews.json'
INTERVIEWS_LAST_COMPLETE_SUFFIX='.interviews.last-complete.json'
ROOMS_LAST_COMPLETE_SUFFIX='.rooms.last-complete.json'
STANDARDS_SUFFIX='.standards.json'
STANDARDS_LAST_COMPLETE_SUFFIX='.standards.last-complete.json'

#: Additive key in a COMPLETE coordination sidecar that records a manifest of the native
#: backup directory at the moment that generation completed. ``restore-new`` recomputes it
#: and warns when the directory no longer matches it, because a run that is killed outright
#: (or an interrupted sync) can leave the native directory partly rewritten while the
#: restore serves the previous complete sidecar and its operation-journal snapshot. The
#: sidecar schema stays 1: the manifest is additive and readers ignore keys they do not know.
NATIVE_MANIFEST_KEY='native_backup'

def checked(cmd, **kwargs):
    return subprocess.run(list(map(str,cmd)),text=True,encoding='utf-8',capture_output=True,check=True,**kwargs)

class TerminatedBySignal(BaseException):
    """The guarded section was stopped by ``SIGTERM`` (see ``signal_termination_guard``).

    ``BaseException`` on purpose: ``backup_project``'s ``last_complete_guard`` catches
    ``BaseException`` and its ``finally`` must run, exactly as they do for a
    ``KeyboardInterrupt``. An ordinary ``except Exception`` on the way out must not be able
    to swallow an operator's stop request.
    """

    def __init__(self,signum):
        super().__init__('terminated by signal %d'%signum)
        self.signum=signum

# The active termination guards, innermost last (kittrial-5bb.122). raise_termination
# consults them, so a stop that the interpreter runs late - at whatever bytecode
# boundary follows the signal - still lands on the guard's rules. Only the main thread
# installs a handler, so only main-thread guards are listed. A record holds the guard
# weakly (kittrial-5bb.124): a guard whose exit never runs - left behind by
# contextlib.ExitStack when a stop lands between the block and the exit - is not kept
# alive by its record, so its finaliser can release it. The record also keeps what a
# release needs (kittrial-5bb.125): a guard collected where its finaliser cannot
# release it - on another thread, where signal.signal is refused - leaves a dead
# record that the main thread releases at its next chance (_reap_abandoned).
_termination_guards=[]

class _GuardRecord:
    """One listed guard: a weak reference to it, the handler it replaced, and whether a
    stop it recorded is still owed to that handler once the guard is gone."""
    __slots__=('ref','previous','held')

    def __init__(self,guard,previous):
        self.ref=weakref.ref(guard)
        self.previous=previous
        self.held=False

def _listed_guards():
    """The listed guards still alive, innermost last."""
    return [guard for guard in (record.ref() for record in _termination_guards) if guard is not None]

def _reap_abandoned():
    """Release the records of guards that were collected without being released: dead
    records after the last live one (kittrial-5bb.125).

    Runs only on the main thread, where the handler can be restored: in the handler
    itself and at the start of every guard's ``__enter__``. The outermost of those
    records names the handler that was installed before them; it is put back if
    ``raise_termination`` is still installed. Returns whether one of them had recorded
    a stop, which the caller then sends to the handler now installed."""
    if threading.current_thread() is not threading.main_thread():
        return False
    live=[index for index,record in enumerate(_termination_guards) if record.ref() is not None]
    first=live[-1]+1 if live else 0
    dead=_termination_guards[first:]
    if not dead:
        return False
    del _termination_guards[first:]
    try:
        if signal.getsignal(signal.SIGTERM) is raise_termination:
            signal.signal(signal.SIGTERM,dead[0].previous)
    except _TERMINATION_ERRORS:
        pass
    return any(record.held for record in dead)

def _resend_sigterm():
    """Send a stop to whatever handler is installed now (it runs at once)."""
    try: signal.raise_signal(signal.SIGTERM)
    except _TERMINATION_ERRORS:
        try: os.kill(os.getpid(),signal.SIGTERM)
        except _TERMINATION_ERRORS: pass

_TERMINATION_ERRORS=(ValueError,OSError,RuntimeError,AttributeError,TypeError)

def _running_guard(frame):
    """``(guard, code)``: the innermost listed guard whose own setup or exit is on the
    stack at ``frame`` and the guard method running there, or ``(None, None)``.

    Python passes the handler the frame that was running when it checked for signals.
    That can be a helper the guard calls - ``signal.signal`` and ``signal.pthread_sigmask``
    are Python functions in ``Lib/signal.py`` - so the whole stack is walked, not just
    the frame passed (kittrial-5bb.122 review: the guard's own frame is not the one
    Python passes while it is inside those wrappers). A guard's block runs in the
    caller's frame, never under ``__enter__`` or ``__exit__``, so a stop in the block is
    not mistaken for one in the guard's code. A guard that is no longer listed (its
    exit has unlisted it) does not count: a stop handled in its last lines belongs to
    the guards still listed, or to the previous handler. A guard the collector is
    finalising has lost its weak reference and does not count either: the handler first
    releases its dead record (``_reap_abandoned``) and passes the stop on."""
    listed=_listed_guards()
    while frame is not None:
        if frame.f_code in _GUARD_CODES:
            owner=frame.f_locals.get('self')
            for guard in listed:
                if guard is owner:return guard,frame.f_code
        frame=frame.f_back
    return None,None

def _stop_guards():
    """Mark every listed guard stopped: the stop is raised once, for all of them."""
    for guard in _listed_guards():guard.stopped=True

def raise_termination(signum,frame):
    """Signal handler that turns a stop into an exception so the cleanup path runs.

    The FIRST stop becomes ``TerminatedBySignal``, and every active guard is marked
    stopped. A second ``SIGTERM`` would otherwise kill the interpreter inside the cleanup
    the first one started - including inside ``terminate_process_group``, before the
    ``killpg`` that stops the client group, or in an outer guard's block after an inner
    guard raised the stop - so while any guard is stopped this handler ignores later
    stops; it stays installed until each guard restores its previous handler.
    ``SIGKILL`` remains the operator's way to force a stop that runs no cleanup.

    Python runs this handler at a bytecode boundary after the signal arrived, so it can
    run inside a guard's own setup or exit, or in a function they call. There it never
    raises (the guard's restore would be skipped): the stop is recorded on THAT guard,
    which raises it once its previous handler and mask are back (kittrial-5bb.122).
    The one exception is the end of ``__enter__``, once the handler is installed and the
    guard is armed: a stop recorded there was only raised at the block's exit, after the
    whole block ran. There the handler releases the guard itself (previous handler,
    mask, record) and raises from ``__enter__``, exactly as a stop taken during setup is
    raised, so the block does not run (kittrial-5bb.124). ``raise_signal`` or
    ``interrupt_main`` cannot defer it to the block: the interpreter runs the handler
    again at its next check, which is still inside this handler.

    Guards that were collected without being released are released first
    (``_reap_abandoned``). If that puts the previous handler back, this stop is that
    handler's: it is sent on to it, after any stop those guards had recorded.
    """
    if _reap_abandoned():
        _resend_sigterm()
    if signal.getsignal(signum) is not raise_termination:
        _resend_sigterm()
        return
    listed=_listed_guards()
    if listed:
        guard,code=_running_guard(frame)
        if guard is not None:
            guard.held=True
            if code is _GUARD_ENTER_CODE and guard.entered:
                # The end of __enter__: release here and raise from __enter__, as a stop
                # taken during setup is, so the block does not run (kittrial-5bb.124).
                guard._release()
                guard._raise_held(False)
            return
        if any(guard.stopped for guard in listed):
            return
        _stop_guards()
        raise TerminatedBySignal(signum)
    # Installed without a listed guard (a guard could not restore its previous handler):
    # raise once and ignore later stops.
    try: signal.signal(signum,signal.SIG_IGN)
    except _TERMINATION_ERRORS: pass
    raise TerminatedBySignal(signum)

def _current_sigmask():
    """This thread's signal mask, unchanged, or None where masks are not available."""
    if not (hasattr(signal,'pthread_sigmask') and hasattr(signal,'SIG_BLOCK')):
        return None
    try: return signal.pthread_sigmask(signal.SIG_BLOCK,())
    except _TERMINATION_ERRORS: return None

def _take_pending_sigterm():
    """Take every ``SIGTERM`` the kernel holds for this (masked) thread; True if any.

    ``sigtimedwait`` where it exists (Linux and most POSIX systems). macOS has no
    ``sigtimedwait``; there ``sigpending`` shows the held stop and ``sigwait`` takes it
    without blocking, since it is already pending. Where neither is available the held
    stop is not taken here: it reaches the previous handler when the mask is restored,
    which is the behaviour before kittrial-5bb.122."""
    taken=False
    try:
        if hasattr(signal,'sigtimedwait'):
            while signal.sigtimedwait({signal.SIGTERM},0) is not None:taken=True
        elif hasattr(signal,'sigpending') and hasattr(signal,'sigwait'):
            while signal.SIGTERM in signal.sigpending():
                signal.sigwait({signal.SIGTERM})
                taken=True
    except _TERMINATION_ERRORS: pass
    return taken

class signal_termination_guard:
    """Turn ``SIGTERM`` into a ``TerminatedBySignal`` exception for the duration of the block.

    ``backup_project``'s ``last_complete_guard`` (which catches ``BaseException``) and its
    ``finally`` are what restore the previous complete sidecar, drop the staged journal
    snapshot and stop the native sync client. A ``SIGINT`` (Ctrl-C) already raises
    ``KeyboardInterrupt``, but a ``SIGTERM`` terminates the interpreter outright, so that
    cleanup never ran and the ``dolt`` client kept writing ``backups/<name>`` after the
    backup lock was released. A handler that raises puts a normal stop back on the cleanup
    path; the previous handler is restored on exit.

    A handler can only be installed in the main thread (``signal.signal`` raises
    ``ValueError`` elsewhere), an embedded host may have its own handlers and a platform
    may refuse the signal, so an install that is not possible is skipped instead of
    failing the backup for a reason unrelated to it: the caller keeps the previous
    behaviour, which is the honest limitation this cannot remove. Once a stop has been
    turned into the exception, later ``SIGTERM`` delivery is ignored until the outermost
    guard exits (see ``raise_termination``), so the cleanup it started cannot itself be
    interrupted; a very short window whose state must change as one unit additionally
    holds the signal with ``sigterm_blocked``.

    A class rather than a ``@contextmanager`` generator (kittrial-5bb.122 review): the
    handler recognises a stop that lands in the guard's own code by the ``__enter__`` and
    ``__exit__`` frames on the stack, and with a generator the stack between the block
    and the restore also held ``contextlib``'s frames, where a raised stop skipped the
    restore. The exit holds ``SIGTERM`` in this thread, restores the previous handler,
    takes any stop the kernel holds (``_take_pending_sigterm``), restores the mask and
    only then unlists the guard; each of those steps runs whatever the one before it
    raised. A stop recorded during setup or exit is then raised as ``TerminatedBySignal``
    - after the previous handler and mask are back - unless a guard already raised one.
    A stop that arrives after the guard is unlisted belongs to the previous handler.
    If the block is abandoned (``GeneratorExit``: the generator that holds the ``with``
    was closed, for example by the collector) a recorded stop cannot be raised into the
    closer, so it is sent again to the previous handler (``signal.raise_signal``) instead
    of being dropped. A stop recorded during setup is raised from ``__enter__`` after the
    same restore, so the block does not run.
    """

    def __init__(self):
        self.stopped=False
        self.held=False
        self.listed=False
        self.entered=False
        self.previous=None

    def __enter__(self):
        if threading.current_thread() is not threading.main_thread():
            return self
        if _reap_abandoned():
            _resend_sigterm()   # owed to the handler the abandoned guards replaced
        try:
            previous=signal.getsignal(signal.SIGTERM)
        except _TERMINATION_ERRORS:
            return self
        if previous is None:
            return self   # installed outside Python: it could not be restored
        self.previous=previous
        self._record=_GuardRecord(self,previous)
        _termination_guards.append(self._record)
        self.listed=True
        try:
            signal.signal(signal.SIGTERM,raise_termination)
        except _TERMINATION_ERRORS:
            self._release()
            return self
        except BaseException:
            self._release()
            raise
        self.entered=True   # from here a stop releases the guard and raises (raise_termination)
        if self.held:
            self._release()
            self._raise_held(False)
        return self

    def __exit__(self,kind,error,traceback):
        if self.listed:
            self._release()
            self._raise_held(kind is not None and issubclass(kind,GeneratorExit))
        return False

    def __del__(self):
        """A guard collected while still listed never ran its exit (kittrial-5bb.124):
        ``contextlib.ExitStack`` can drop it when a stop lands in its own code between the
        block and the guard's exit. Release it here, so the previous handler is back and
        no stopped record outlives it; a stop it had recorded goes to the previous
        handler, as for an abandoned block, or, while an outer guard is still active, to
        the innermost of those, which raises it at its exit. The kit itself uses plain
        ``with``.

        Only on the main thread (kittrial-5bb.125): elsewhere ``signal.signal`` is refused,
        and a stop sent from there would be raised in the main thread wherever it happens
        to be. There the guard only notes a stop it owes; its record stays, dead, until
        the main thread's next stop or next guard releases it (``_reap_abandoned``). At
        interpreter exit the guard is released but a stop it recorded is not sent on: the
        process is already ending, and the exit status it was asked to end with is kept
        rather than replaced by death by ``SIGTERM``. Nothing raised here can escape a
        finaliser usefully, so every exception, ``BaseException`` included, stops here."""
        try:
            if not self.listed:
                return
            if threading.current_thread() is not threading.main_thread():
                self._record.held=self.held and not self.stopped
                return
            self._release()
            live=_listed_guards()
            if live:
                # Sent on now, the stop would be raised by an outer guard's handler inside
                # this finaliser, where nothing can catch it: the innermost live guard
                # takes it instead and raises it at its exit.
                if self.held and not self.stopped and not any(guard.stopped for guard in live):
                    live[-1].held=True
            elif not sys.is_finalizing():
                self._raise_held(True)
        except BaseException:
            pass

    def _release(self):
        """Restore the previous handler and the mask and unlist the guard, on every path."""
        mask=_current_sigmask()
        try:
            try:
                if mask is not None:signal.pthread_sigmask(signal.SIG_BLOCK,{signal.SIGTERM})
            finally:
                try:
                    try: signal.signal(signal.SIGTERM,self.previous)
                    except _TERMINATION_ERRORS: pass
                finally:
                    # A stop the kernel holds for this thread arrived while the guard was
                    # exiting; it would otherwise reach the previous handler (usually
                    # SIG_DFL, ending the process with no cleanup) the moment the mask is
                    # restored. The guard takes it instead.
                    if mask is not None and _take_pending_sigterm():self.held=True
        finally:
            try:
                if mask is not None:
                    try: signal.pthread_sigmask(signal.SIG_SETMASK,mask)
                    except _TERMINATION_ERRORS: pass
            finally:
                self.listed=False
                record=getattr(self,'_record',None)
                _termination_guards[:]=[listed for listed in _termination_guards if listed is not record]

    def _raise_held(self,abandoned):
        """Raise a stop recorded in the guard's own code, once for all guards."""
        if not self.held or self.stopped or any(guard.stopped for guard in _listed_guards()):
            return
        self.stopped=True
        if abandoned:
            _resend_sigterm()
            return
        _stop_guards()
        raise TerminatedBySignal(signal.SIGTERM)

_GUARD_CODES=frozenset(method.__code__ for method in (
    signal_termination_guard.__enter__,signal_termination_guard.__exit__,
    signal_termination_guard._release,signal_termination_guard._raise_held,signal_termination_guard.__del__))
_GUARD_ENTER_CODE=signal_termination_guard.__enter__.__code__

@contextmanager
def sigterm_blocked():
    """Hold ``SIGTERM`` delivery for the duration of one very short critical window.

    ``signal_termination_guard`` turns a stop into an exception, which is what runs the
    cleanup. Two windows in ``backup_project``'s critical section must not be split by
    that exception, because the state the cleanup would then see is not yet consistent:

    * ``promote_journal_snapshot`` followed by the guard's ``promoted`` flag: a stop
      between them makes the guard restore the previous complete sidecar beside the
      journal that was already promoted, pairing two different generations.
    * ``Popen`` followed by the handle's pid/process recording in ``spawn_sync_client``:
      a stop between them orphans the sync client, whose group the cleanup can no longer
      find by pid.

    A signal delivered while blocked stays pending and is handled as soon as the mask is
    restored, so the stop is deferred, never dropped. ``signal.pthread_sigmask`` is
    POSIX-only; where it (or the mask call) is unavailable the window is simply not
    widened, which is the pre-existing behaviour rather than a new failure.
    """
    previous=None
    if hasattr(signal,'pthread_sigmask') and hasattr(signal,'SIG_BLOCK'):
        try: previous=signal.pthread_sigmask(signal.SIG_BLOCK,{signal.SIGTERM})
        except (ValueError,OSError,RuntimeError,AttributeError): previous=None
    try:
        yield
    finally:
        if previous is not None:
            try: signal.pthread_sigmask(signal.SIG_SETMASK,previous)
            except (ValueError,OSError,RuntimeError,AttributeError): pass

class SyncClientHandle:
    """Bookkeeping for a native sync client started in its own session.

    ``checked()`` runs children through ``subprocess.run`` and hides the pid, so a caller
    that has to be able to stop a child (and anything that child spawned) cannot use it.
    ``spawn_sync_client`` fills this in: ``pid``/``process`` name the client before the wait
    starts and ``finished`` becomes True only once the child has actually been waited for.
    ``backup_project`` terminates the group from its ``finally`` while the handle is
    unfinished, so a signal or an exception cannot leave the client writing
    ``backups/<name>`` after the backup lock is released, and a run in which the client
    exited normally never signals a pid the OS may have recycled by then.
    """

    def __init__(self):
        self.pid=None
        self.process=None
        self.finished=False

def terminate_process_group(handle):
    """Kill and reap a sync client's whole process group when it is still running.

    Called from ``backup_project``'s ``finally`` on every exit path. It is a no-op when
    nothing was started or the client already exited and was waited for. A client still
    running when the run unwinds (SIGTERM/SIGINT, an exception, the explicit ceiling) is
    killed as a GROUP - ``os.killpg(os.getpgid(pid), SIGKILL)`` - so a ``dolt`` helper it
    spawned cannot keep writing ``backups/<name>`` once the backup lock is released. A group
    that is already gone (``ProcessLookupError``) or one this process may not signal
    (``PermissionError``) is tolerated, so the run's real failure is reported instead of
    being replaced by a secondary one. The group is never this process's own group: that
    would only be possible if the child had not become a session leader, and killing it
    would kill the kit itself.
    """
    if handle is None or handle.pid is None or handle.finished:
        return
    process=handle.process
    pid=handle.pid
    handle.pid=None
    if hasattr(os,'killpg') and hasattr(os,'getpgid') and hasattr(os,'getpgrp'):
        group=None
        try: group=os.getpgid(pid)
        except OSError: group=None
        if group is not None and group!=os.getpgrp():
            try: os.killpg(group,signal.SIGKILL)
            except OSError: pass
    elif process is not None:
        try: process.kill()
        except OSError: pass
    if process is not None:
        try: process.wait()
        except OSError: pass
        for stream in (process.stdout,process.stderr):
            if stream is None:continue
            try: stream.close()
            except OSError: pass

def spawn_sync_client(command,handle,**kwargs):
    """Run the native sync client in its OWN session; return its captured stdout.

    The contract mirrors ``checked`` (UTF-8 text, captured stdout/stderr, ``check=True``,
    an optional ``timeout``), with the two differences the long native sync needs:

    * ``start_new_session=True`` - the client leads its own session and process group, so
      ``terminate_process_group`` reaches the ``dolt`` client AND whatever it spawned, not
      only the one process.
    * ``handle`` - a ``SyncClientHandle`` given the pid before the wait starts and marked
      finished only after the child has been waited for, so the caller can stop exactly the
      client that is still running and never a pid that has already been reaped.

    ``checked()`` keeps its exact behaviour for every other caller in this file: this is the
    one subprocess that runs in its own session.
    """
    args=list(map(str,command))
    timeout=kwargs.pop('timeout',None)
    # A stop landing between the spawn and the pid record would orphan the client: the
    # cleanup has no pid to kill and the group keeps writing the backup. SIGTERM is held
    # for exactly those statements; a stop arriving here is delivered when the window
    # closes and then runs the normal cleanup against a handle that already knows the pid.
    with sigterm_blocked():
        process=subprocess.Popen(args,text=True,encoding='utf-8',stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE,start_new_session=True,**kwargs)
        handle.pid=process.pid
        handle.process=process
        handle.finished=False
    try:
        stdout,stderr=process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # The explicit ceiling was reached. ``subprocess.run`` kills only the direct child
        # on its own timeout path; this stops the whole group and reaps it before reporting.
        terminate_process_group(handle)
        raise
    handle.finished=True
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode,args,output=stdout,stderr=stderr)
    return stdout

def validate_name(name):
    if not re.fullmatch(r'[a-z][a-z0-9]{1,23}',name): raise ValueError('Project: 2-24 lowercase letters/digits, beginning with a letter')
    return name

def root_path(value):
    p=Path(value).expanduser().resolve()
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+',str(p)) or p==Path('/'):
        raise ValueError('Use an explicit non-root absolute Linux path without spaces')
    return p

def _unique_json_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key %r'%key)
        result[key]=value
    return result

def read_json_file(path,what,encoding=None,strict_keys=False):
    """The parsed JSON of a file the kit was pointed at.

    A file that is not JSON (or not text) is a refusal that NAMES THE FILE: the bare
    ``JSONDecodeError`` says only a line and a column, which for a broken
    ``deployment.private.json`` or ``--file`` payload hides which file to fix. A file that
    cannot be opened keeps its ``OSError``, which already names the path.
    """
    try:
        return json.loads(Path(path).read_text(encoding=encoding),
                          object_pairs_hook=_unique_json_object if strict_keys else None)
    except UnicodeError as error:
        raise ValueError('%s %s is not readable text: %s'%(what,path,error)) from None
    except (ValueError,RecursionError) as error:
        raise ValueError('%s %s is not valid JSON: %s'%(what,path,error)) from None

class ConfigurationUnreadable(ValueError):
    """``deployment.private.json`` cannot be used as it is. The message names the file, for the operator.

    Not JSON, not text, not a JSON object, or a setting in it of the wrong kind. A
    ``ValueError`` with the words it always had where it had any, so every host command
    says what it said. Its own class so that the endpoint can mark the answer as a fault of
    the server and the web service can keep the path from the people it serves
    (kittrial-5bb.156). A file that cannot be OPENED keeps its ``OSError`` here (it names the
    path already); the endpoint marks that one too (``endpoint.configuration_fault``).
    """

def deployment_document(marker):
    """The parsed ``deployment.private.json`` at ``marker``, a JSON object; anything else is :class:`ConfigurationUnreadable`.

    Only a regular file is read. A FIFO in its place would block the reader until somebody
    wrote to it, and a directory has nothing to parse: both are refused at once, by opening
    without waiting and looking at what was opened (review of kittrial-5bb.156). A configured
    symlink is resolved before that one checked open. A file that is not there, or cannot be
    opened, keeps its ``OSError``.
    """
    configured=marker
    try:
        marker=Path(os.path.realpath(str(marker)))
        text=read_regular_text(marker)
    except UnicodeError as error:
        raise ConfigurationUnreadable('Deployment configuration %s is not readable text: %s'%(configured,error)) from None
    except ValueError as error:
        message=str(error)
        if message=='%s is not a regular file'%marker:
            message='Deployment configuration %s is not a regular file'%configured
        raise ConfigurationUnreadable(message) from None
    except OSError as error:
        if error.filename is None:raise
        raise type(error)(error.errno,error.strerror,str(configured)) from None
    try:
        document=record_json.loads(text)
    except ValueError as error:
        if 'nested too deeply' in str(error):raise RecursionError(str(error)) from None
        raise ConfigurationUnreadable('Deployment configuration %s is not valid JSON: %s'%(configured,error)) from None
    if not isinstance(document,dict):
        raise ConfigurationUnreadable('Deployment configuration %s is not a JSON object'%configured)
    return document

def deployment_password(root):
    """The database password in the deployment configuration; a file without one is :class:`ConfigurationUnreadable`."""
    password=config(root).get('password')
    if not isinstance(password,str):
        raise ConfigurationUnreadable('Deployment configuration %s has no password'%(root/'deployment.private.json'))
    return password

def config(root):
    return deployment_document(root/'deployment.private.json')

def operators(root, strict=False):
    """Server-side operator allowlist for void records.

    The deployment configuration (`deployment.private.json`'s `operators`) is
    the single authority source. Only these actors may author an operator void:
    the endpoint supplies this set to every read and the host `void-record`
    command refuses any other actor. A deployment that configures no operators
    authorizes nobody, so a forged or self-authored void comment is inert. This
    is never read from the void payload.

    `ORCHESTRA_OPERATORS` is not an authority source: a value that differs from
    the deployment configuration used to authorize an actor in an admin shell
    while the endpoint (config only) ignored the void. With `strict=True`
    (host-side write commands) that mismatch is refused loudly instead of being
    accepted in one place and ignored in another. Direct library use may still
    pass `operators` explicitly to `recovery.configured_operators`.
    """
    found=[]
    marker=root/'deployment.private.json'
    if marker.is_file():
        value=deployment_document(marker).get('operators')
        if isinstance(value,list):found.extend(value)
        elif isinstance(value,str):found.append(value)
        elif value is not None:raise ConfigurationUnreadable('deployment operators must be a list of actor identities')
    from recovery import configured_operators
    allowed=configured_operators(found)
    if strict:
        shell=configured_operators((os.environ.get('ORCHESTRA_OPERATORS') or '').replace(',',' ').split())
        if shell and shell!=allowed:
            raise ValueError('ORCHESTRA_OPERATORS is set in this shell but is not an authority source; '
                             'deployment.private.json operators is. Add the actor with `admin.py operators add` '
                             'or unset ORCHESTRA_OPERATORS before this command.')
    return allowed

def external_builder_contributions(root, warnings=None):
    """The per-installation switch for WRITING contributions carried for an external builder lane, and approvals
    naming a reviewer lane (kittrial-5bb.668). OFF by default: a kit built before it fails closed on a chain carrying
    one, so it is turned on only once every kit reading this tracker understands it. `deployment.private.json`'s
    `external_builder_contributions` is the single source; a value that is not true or false reads as OFF with a
    warning, as `review_workflow_writes` does."""
    marker = root/'deployment.private.json'
    if not marker.is_file():
        return False
    value = deployment_document(marker).get('external_builder_contributions')
    if isinstance(value, bool):
        return value
    if value is not None:
        message = ('deployment external_builder_contributions is %r, not true or false; reading it as off' % (value,))
        if warnings is not None:
            warnings.append('WARNING: ' + message)
        else:
            print('WARNING: ' + message, file=sys.stderr)
    return False


def external_builder_switch(root, action, actor):
    """`admin.py external-builder-contributions status|on|off` (kittrial-5bb.668): an operator flips the setting under
    the deployment switch lock; every flip is audited in deployment.private.json with what it was before. A flip
    that changes nothing writes nothing."""
    from recovery import identity
    actor = identity(actor, 'Invalid actor identity')
    if action not in ('status', 'on', 'off'):
        raise ValueError('Invalid external-builder-contributions action')
    marker = root/'deployment.private.json'
    if not marker.is_file():
        raise ValueError('Deployment is not installed; run install first')
    key, audit_key = 'external_builder_contributions', 'external_builder_contributions_audit'
    if action == 'status':
        return {key: external_builder_contributions(root, warnings=[])}
    with review_writes_lock(root):
        if actor not in operators(root, strict=True):
            raise ValueError('external-builder-contributions requires an actor on the deployment operator allowlist')
        cfg = config(root)
        audit = cfg.get(audit_key, [])
        if not isinstance(audit, list):
            raise ValueError('%s is not a list: an operator repairs it before the next flip' % audit_key)
        current = external_builder_contributions(root, warnings=[])
        enabled = action == 'on'
        if enabled == current and isinstance(cfg.get(key, False), bool):
            return {key: current, 'changed': False, 'audit_records': len(audit)}
        cfg[key] = enabled
        cfg[audit_key] = audit + [{'actor': actor, 'at': utc_stamp(), 'previous': current, 'enabled': enabled}]
        atomic_private_write(marker, json.dumps(cfg))
    if enabled:
        print('Note: a kit older than this one fails closed on a task carrying a carried contribution; turn this on '
              'only when every kit reading this tracker understands it.', file=sys.stderr)
    return {key: enabled, 'changed': True, 'audit_records': len(audit) + 1}


def external_lanes_command(root, project, action, actor, name=None, vendor=None, model_family=None):
    """`admin.py external-lanes list|set|remove` (kittrial-5bb.668, the PM's Q3): the project's operator-kept list
    of external file-route lanes. Only an actor on the deployment operator allowlist changes it; every change is
    audited in the file with what it was before and after. Held under the deployment switch lock."""
    import external_lanes
    from recovery import identity
    path = project_dir(root, project)
    if not path.is_dir():
        raise ValueError('No project %s' % project)
    actor = identity(actor, 'Invalid actor identity')
    if action not in ('list', 'set', 'remove'):
        raise ValueError('Invalid external-lanes action')
    if action == 'list':
        return {'project': project, 'lanes': external_lanes.load(path)}
    external_lanes.valid_name(name, 'name')
    if action == 'set':
        external_lanes.valid_token(vendor, 'vendor')
        external_lanes.valid_token(model_family, 'model family')
    with review_writes_lock(root):
        # r2 (Neon OBSERVATION): the allowlist is read under the same lock as the change it authorizes.
        if actor not in operators(root, strict=True):
            raise ValueError('external-lanes %s requires an actor on the deployment operator allowlist' % action)
        document = external_lanes.read_document(path)
        before = document['lanes'].get(name)
        if action == 'remove' and before is None:
            raise ValueError('lane %s is not on the list' % name)
        after = {'vendor': vendor, 'model_family': model_family} if action == 'set' else None
        if after is None:
            document['lanes'].pop(name)
        else:
            document['lanes'][name] = after
        document['audit'].append({'actor': actor, 'at': utc_stamp(), 'action': action, 'name': name,
                                  'before': before, 'after': after})
        external_lanes.parse(json.dumps(document))                     # never write what the readers refuse
        atomic_private_write(path/external_lanes.FILE, json.dumps(document, indent=1, sort_keys=True))
    return {'project': project, 'lanes': document['lanes'], 'audit_records': len(document['audit'])}


def review_workflow_writes(root, strict=False, warnings=None):
    """The per-installation switch for WRITING the new review-workflow shapes.

    kittrial-5bb.94 item 3 asked for a two-step ship: this kit's READERS understand
    the new operations and fields (withdraw, request-review, resolve-item,
    decline-review, an item severity and a request-changes summary), but writing
    them is refused unless this installation opts in, because a kit built before
    the change fails closed on any chain carrying one. `deployment.private.json`'s
    `review_workflow_writes` is the single source; absent or false means OFF, so a
    fresh install and a rolled-back one behave identically. Unlike `operators`
    there is deliberately no `ORCHESTRA_*` fallback: it is not an authority list,
    it is a deployment capability, and the endpoint supplies it to the review write
    path. The coordinator turns it on (`admin.py review-writes on --actor OPERATOR`)
    once the rollback target is a kit that reads the new shapes.

    A value that is neither true/false nor absent is read as OFF with a warning
    (kittrial-5bb.110 item 2): raising made `work` and `review TASK` fail for every
    actor on the installation while `brief` still answered. When `warnings` is a
    list the warning is appended to it (the endpoint surfaces it on stderr);
    otherwise it is printed to stderr here.
    """
    enabled = False
    marker = root/'deployment.private.json'
    if marker.is_file():
        value = deployment_document(marker).get('review_workflow_writes')
        if isinstance(value,bool):
            enabled = value
        elif value is not None:
            message = ('deployment review_workflow_writes is %r, not true or false; reading it as off '
                       '(no new-shaped review write is allowed)' % (value,))
            if warnings is not None:
                warnings.append('WARNING: ' + message)
            else:
                print('WARNING: ' + message,file=sys.stderr)
    return enabled


CI_GATE_FILE = '.ci-gate.json'
CI_GATE_MAX_BYTES = 16384
CI_GATE_KEYS = frozenset({'schema_version', 'mode', 'repository', 'workflow', 'required_jobs', 'set_by', 'set_at'})
CI_GATE_MODES = ('off', 'required')
CI_GATE_AUDIT_KEY = 'ci_gate_audit'
CI_GATE_AUDIT_FILE = 'ci-gate.audit.json'
CI_GATE_AUDIT_SCHEMA = 1
CI_GATE_AUDIT_MAX = 200
CI_GATE_AUDIT_MAX_BYTES = 2 * 1024 * 1024
_CI_GATE_AUDIT_ENTRY_KEYS = frozenset({
    'at', 'actor', 'project', 'previous_mode', 'mode', 'repository', 'workflow', 'required_jobs',
})
_CI_GATE_RESOLVED_ENTRY_KEYS = _CI_GATE_AUDIT_ENTRY_KEYS | frozenset({'resolution', 'resolved_by', 'resolved_at'})
_CI_GATE_DISCARD_ENTRY_KEYS = _CI_GATE_AUDIT_ENTRY_KEYS | frozenset({'resolution', 'reason'})
_CI_GATE_DISCARD_WITH_PROPOSED_KEYS = _CI_GATE_DISCARD_ENTRY_KEYS | frozenset({'proposed_mode'})
_CI_GATE_DISCARD_REASON_MAX = 400
_CI_GATE_MANUAL_RESOLUTIONS = frozenset({'committed', 'finalized'})
_CI_GATE_PENDING_KEYS = frozenset({'project', 'proposed_doc', 'entry'})
_CI_GATE_PENDING_FINALIZING_KEYS = _CI_GATE_PENDING_KEYS | frozenset({'finalizing'})
_CI_GATE_RECONCILED_KEYS = frozenset({'project', 'actor', 'at', 'proposed_doc'})
_CI_GATE_RECONCILED_R6_KEYS = frozenset({'project', 'proposed_doc'})
_CI_GATE_AUDIT_TOP_KEYS = frozenset({'schema_version', 'entries', 'pending', 'migrated_legacy_sha256', 'reconciled'})
_CI_GATE_PREVIOUS_MODES = frozenset({'off', 'required', 'damaged'})
_CI_GATE_AUDIT_MODES = frozenset({'off', 'required', 'discarded'})
_CI_GATE_DAMAGED_LEGACY_PREFIX = CI_GATE_AUDIT_KEY + '_damaged_'
_SHA256_HEX_RE = re.compile(r'^[0-9a-f]{64}$')


def _fsync_dir(directory):
    """Fsync a directory descriptor on POSIX after an atomic rename (kittrial-5bb.680 r4/r5, inv-a / c1 / c3).

    Propagates OSError so callers retain pending recovery state if directory durability fails.
    """
    if os.name != 'posix':
        return
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _fsync_file(path):
    """Fsync an existing regular file descriptor on POSIX (kittrial-5bb.680 r5, c4 / inv-c)."""
    if os.name != 'posix':
        return
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    file_fd = os.open(str(path), flags)
    try:
        os.fsync(file_fd)
    finally:
        os.close(file_fd)


def _valid_ci_gate_audit_entry(entry):
    """Validate strict schema and field bounds for one ci-gate audit entry (kittrial-5bb.680 r4/r5/r6, inv-d / c8)."""
    import review_workflow
    if not isinstance(entry, dict):
        return False
    keys = set(entry)
    if keys not in (
        _CI_GATE_AUDIT_ENTRY_KEYS,
        _CI_GATE_RESOLVED_ENTRY_KEYS,
        _CI_GATE_DISCARD_ENTRY_KEYS,
        _CI_GATE_DISCARD_WITH_PROPOSED_KEYS,
    ):
        return False
    at = entry.get('at')
    actor = entry.get('actor')
    project = entry.get('project')
    prev_mode = entry.get('previous_mode')
    mode = entry.get('mode')
    repo = entry.get('repository')
    wf = entry.get('workflow')
    jobs = entry.get('required_jobs')
    if not isinstance(at, str) or not at.strip() or len(at) > 64:
        return False
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
        return False
    if not isinstance(project, str) or not project.strip() or len(project) > 128:
        return False
    # c8 (inv-d): check field types BEFORE set/tuple membership so unhashable values never raise TypeError.
    if not isinstance(prev_mode, str) or prev_mode not in _CI_GATE_PREVIOUS_MODES:
        return False
    if not isinstance(mode, str) or mode not in _CI_GATE_AUDIT_MODES:
        return False
    try:
        validate_name(project)
        review_workflow.plain_text(at, 'at')
        review_workflow.plain_text(actor, 'actor')
    except ValueError:
        return False
    if not isinstance(jobs, list) or len(jobs) > review_workflow.CI_JOBS_MAX:
        return False
    seen = set()
    for job in jobs:
        if not isinstance(job, str) or not job.strip() or len(job) > review_workflow.CI_JOB_NAME_MAX:
            return False
        try:
            review_workflow.plain_text(job, 'required_job')
        except ValueError:
            return False
        if job in seen:
            return False
        seen.add(job)
    if mode == 'discarded':
        if keys not in (_CI_GATE_DISCARD_ENTRY_KEYS, _CI_GATE_DISCARD_WITH_PROPOSED_KEYS):
            return False
        resolution = entry.get('resolution')
        reason = entry.get('reason')
        if resolution != 'discarded_pending':
            return False
        if not isinstance(reason, str) or not reason.strip() or len(reason) > _CI_GATE_DISCARD_REASON_MAX:
            return False
        try:
            review_workflow.plain_text(reason, 'reason')
        except ValueError:
            return False
        if 'proposed_mode' in entry:
            proposed_mode = entry.get('proposed_mode')
            if not isinstance(proposed_mode, str) or proposed_mode not in CI_GATE_MODES:
                return False
        if repo != '' or wf != '' or jobs != []:
            return False
        return True
    if keys not in (_CI_GATE_AUDIT_ENTRY_KEYS, _CI_GATE_RESOLVED_ENTRY_KEYS):
        return False
    if keys == _CI_GATE_RESOLVED_ENTRY_KEYS:
        resolution = entry.get('resolution')
        resolved_by = entry.get('resolved_by')
        resolved_at = entry.get('resolved_at')
        if not isinstance(resolution, str) or resolution not in _CI_GATE_MANUAL_RESOLUTIONS:
            return False
        if not isinstance(resolved_by, str) or not resolved_by.strip() or len(resolved_by) > 200:
            return False
        if not isinstance(resolved_at, str) or not resolved_at.strip() or len(resolved_at) > 64:
            return False
        try:
            review_workflow.plain_text(resolved_by, 'resolved_by')
            review_workflow.plain_text(resolved_at, 'resolved_at')
        except ValueError:
            return False
    if mode == 'required':
        if not isinstance(repo, str) or not jobs or not review_workflow._valid_slug(repo):
            return False
        if not isinstance(wf, str) or not wf.strip() or len(wf) > review_workflow.CI_WORKFLOW_MAX:
            return False
        try:
            review_workflow.plain_text(wf, 'workflow')
        except ValueError:
            return False
    else:
        if not isinstance(repo, str) or (repo != '' and not review_workflow._valid_slug(repo)):
            return False
        if not isinstance(wf, str):
            return False
        if wf != '':
            if not wf.strip() or len(wf) > review_workflow.CI_WORKFLOW_MAX:
                return False
            try:
                review_workflow.plain_text(wf, 'workflow')
            except ValueError:
                return False
    return True


def _valid_ci_gate_pending_record(proj_key, pending):
    """Validate one per-project pending transition record including all cross-field invariants (inv-d / c4 / c3)."""
    if not isinstance(proj_key, str) or not proj_key.strip() or len(proj_key) > 128:
        return False
    try:
        validate_name(proj_key)
    except ValueError:
        return False
    if not isinstance(pending, dict):
        return False
    pkeys = set(pending)
    if pkeys == _CI_GATE_PENDING_FINALIZING_KEYS:
        if pending.get('finalizing') is not True:
            return False
    elif pkeys != _CI_GATE_PENDING_KEYS:
        return False
    if pending.get('project') != proj_key:
        return False
    entry = pending.get('entry')
    if not _valid_ci_gate_audit_entry(entry) or entry.get('mode') not in CI_GATE_MODES:
        return False
    if pending.get('finalizing') is not True and set(entry) != _CI_GATE_AUDIT_ENTRY_KEYS:
        return False
    try:
        proposed = _validate_ci_gate_doc(pending.get('proposed_doc'))
    except (ValueError, TypeError):
        return False
    encoded_policy = (json.dumps(proposed, indent=2, sort_keys=True) + '\n').encode('utf-8')
    if len(encoded_policy) > CI_GATE_MAX_BYTES:
        return False
    # Cross-field invariants: entry and proposed_doc MUST agree on project, actor, timestamp, mode, repo, workflow, jobs.
    if (
        entry['project'] != proj_key
        or entry['actor'] != proposed['set_by']
        or entry['at'] != proposed['set_at']
        or entry['mode'] != proposed['mode']
        or entry['repository'] != proposed['repository']
        or entry['workflow'] != proposed['workflow']
        or entry['required_jobs'] != proposed['required_jobs']
    ):
        return False
    return True


def _is_regular_file_changed_error(exc):
    """Return True if ``exc`` reports a transient device/inode change while opening a regular file."""
    import regular_file
    return isinstance(exc, regular_file.FileChangedError) or (
        isinstance(exc, ValueError) and 'changed while opening' in str(exc)
    )


def _ci_gate_reconciled_receipt(project, entry, proposed_doc):
    """Build a reconciled retry-identity receipt bound to the original operation (d1 / r7)."""
    return {
        'project': project,
        'actor': entry['actor'],
        'at': entry['at'],
        'proposed_doc': proposed_doc,
    }


def _normalize_ci_gate_reconciled_record(proj_key, rec):
    """Validate and normalize one per-project reconciled retry-identity receipt
    (kittrial-5bb.680 r6/r7/r8, d1 / inv-a / inv-d).

    Accepts the canonical r7+ shape ``{project, actor, at, proposed_doc}`` and upgrades a valid
    r6-shape receipt ``{project, proposed_doc}`` from ``proposed_doc['set_by']`` and ``['set_at']``
    so one r6 receipt never marks the whole audit store damaged. Returns the normalized dict or None.
    """
    import review_workflow
    if not isinstance(proj_key, str) or not proj_key.strip() or len(proj_key) > 128:
        return None
    try:
        validate_name(proj_key)
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    keys = set(rec)
    if keys not in (_CI_GATE_RECONCILED_KEYS, _CI_GATE_RECONCILED_R6_KEYS):
        return None
    if rec.get('project') != proj_key:
        return None
    try:
        proposed = _validate_ci_gate_doc(rec.get('proposed_doc'))
    except (ValueError, TypeError):
        return None
    encoded_policy = (json.dumps(proposed, indent=2, sort_keys=True) + '\n').encode('utf-8')
    if len(encoded_policy) > CI_GATE_MAX_BYTES:
        return None
    if keys == _CI_GATE_RECONCILED_R6_KEYS:
        actor = proposed['set_by']
        at = proposed['set_at']
    else:
        actor = rec.get('actor')
        at = rec.get('at')
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
        return None
    if not isinstance(at, str) or not at.strip() or len(at) > 64:
        return None
    try:
        review_workflow.plain_text(actor, 'actor')
        review_workflow.plain_text(at, 'at')
    except ValueError:
        return None
    if actor != proposed['set_by'] or at != proposed['set_at']:
        return None
    return {
        'project': proj_key,
        'actor': actor,
        'at': at,
        'proposed_doc': proposed,
    }


def _valid_ci_gate_reconciled_record(proj_key, rec):
    """Validate one per-project reconciled retry-identity receipt (kittrial-5bb.680 r6/r7/r8)."""
    return _normalize_ci_gate_reconciled_record(proj_key, rec) is not None


def _load_ci_gate_json(text):
    """Parse a CI-gate policy or audit file through the guarded duplicate-rejecting JSON loader."""
    return record_json.loads(text, object_pairs_hook=_unique_json_object)


def _ci_gate_audit_store_read_full(root):
    """Read ``(entries, pending_map, migrated_legacy_sha256, reconciled_map, damage, read_error, was_r3_singleton)``
    from ``ci-gate.audit.json`` (kittrial-5bb.680 r4/r5/r6, inv-a/inv-b/inv-c/inv-d).

    - ``read_error`` (non-None) indicates an indeterminate I/O failure (c2): callers MUST NOT archive
      the store and MUST fail retryably on writes.
    - ``damage`` (non-None) indicates confirmed corruption (symlink, non-regular, oversized, bad JSON/schema).
    - ``reconciled_map`` holds per-project retry-identity receipts preserved across foreign cleanup (d1).
    - ``was_r3_singleton`` indicates a valid r3 schema-1 singleton ``pending`` record (c5) converted
      in-memory to ``{project: pending_record}`` for upgrade under the deployment lock.
    """
    import stat as stat_mod
    path = Path(root) / CI_GATE_AUDIT_FILE
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return [], {}, None, {}, None, None, False
    except OSError as exc:
        return [], {}, None, {}, None, str(exc)[:200], False
    if stat_mod.S_ISLNK(st.st_mode):
        return [], {}, None, {}, 'audit file is a symlink', None, False
    if not stat_mod.S_ISREG(st.st_mode):
        return [], {}, None, {}, f'{path} is not a regular file', None, False
    try:
        raw = read_regular_text(path, limit=CI_GATE_AUDIT_MAX_BYTES)
    except OSError as exc:
        # c2 (inv-b): indeterminate I/O error reading a regular file is NOT confirmed damage.
        return [], {}, None, {}, None, str(exc)[:200], False
    except UnicodeError as exc:
        return [], {}, None, {}, str(exc)[:200], None, False
    except ValueError as exc:
        if _is_regular_file_changed_error(exc):
            return [], {}, None, {}, None, str(exc)[:200], False
        return [], {}, None, {}, str(exc)[:200], None, False
    except TypeError as exc:
        return [], {}, None, {}, str(exc)[:200], None, False
    try:
        record = _load_ci_gate_json(raw)
    except (ValueError, TypeError, record_json.NestingError) as exc:
        return [], {}, None, {}, str(exc)[:200], None, False
    if not isinstance(record, dict) or record.get('schema_version') != CI_GATE_AUDIT_SCHEMA:
        return [], {}, None, {}, 'not a ci-gate audit document', None, False
    if not set(record).issubset(_CI_GATE_AUDIT_TOP_KEYS):
        return [], {}, None, {}, 'unexpected keys in ci-gate audit document', None, False
    entries = record.get('entries')
    if not isinstance(entries, list):
        return [], {}, None, {}, 'entries is not a list', None, False
    if len(entries) > CI_GATE_AUDIT_MAX:
        return [], {}, None, {}, 'entries exceeds maximum retention (%d)' % CI_GATE_AUDIT_MAX, None, False
    kept = []
    for pos, entry in enumerate(entries):
        if _valid_ci_gate_audit_entry(entry):
            kept.append(entry)
            continue
        return kept, {}, None, {}, 'entry %d is not a valid ci-gate audit entry' % (pos + 1), None, False
    raw_pending = record.get('pending')
    pending_map = {}
    was_r3_singleton = False
    if raw_pending is None:
        pending_map = {}
    elif isinstance(raw_pending, dict):
        # c5 (inv-c): recognize valid r3 schema-1 singleton pending record and convert to per-project map.
        if (
            set(raw_pending) == _CI_GATE_PENDING_KEYS
            and isinstance(raw_pending.get('project'), str)
            and isinstance(raw_pending.get('proposed_doc'), dict)
            and isinstance(raw_pending.get('entry'), dict)
        ):
            proj_key = raw_pending['project']
            if not _valid_ci_gate_pending_record(proj_key, raw_pending):
                return kept, {}, None, {}, 'pending transition is not a valid ci-gate pending record', None, False
            pending_map[proj_key] = raw_pending
            was_r3_singleton = True
        else:
            for proj_key, pend_rec in raw_pending.items():
                if not _valid_ci_gate_pending_record(proj_key, pend_rec):
                    return (
                        kept, {}, None, {},
                        'pending transition for %r is not a valid ci-gate pending record' % (proj_key,),
                        None, False,
                    )
                pending_map[proj_key] = pend_rec
    else:
        return kept, {}, None, {}, 'pending is not a per-project map', None, False
    raw_reconciled = record.get('reconciled')
    reconciled_map = {}
    if raw_reconciled is None:
        reconciled_map = {}
    elif isinstance(raw_reconciled, dict):
        for proj_key, rec in raw_reconciled.items():
            norm_rec = _normalize_ci_gate_reconciled_record(proj_key, rec)
            if norm_rec is None:
                return (
                    kept, {}, None, {},
                    'reconciled retry identity for %r is not valid' % (proj_key,),
                    None, False,
                )
            reconciled_map[proj_key] = norm_rec
    else:
        return kept, {}, None, {}, 'reconciled is not a per-project map', None, False
    migrated_sha = record.get('migrated_legacy_sha256')
    if migrated_sha is not None:
        if not isinstance(migrated_sha, str) or not _SHA256_HEX_RE.fullmatch(migrated_sha):
            return kept, {}, None, {}, 'migrated_legacy_sha256 is not a valid sha256 hex digest', None, False
    return kept, pending_map, migrated_sha, reconciled_map, None, None, was_r3_singleton


def _ci_gate_audit_store_read_state(root):
    """Compatibility 6-tuple wrapper returning ``(entries, pending_map, migrated_legacy_sha256, damage, read_error, was_r3)``."""
    entries, pending_map, migrated_sha, _, damage, read_error, was_r3 = _ci_gate_audit_store_read_full(root)
    return entries, pending_map, migrated_sha, damage, read_error, was_r3


def _ci_gate_audit_store_read(root):
    """Compatibility 4-tuple wrapper returning ``(entries, pending_map, migrated_legacy_sha256, error)``."""
    entries, pending_map, migrated_sha, damage, read_error, _ = _ci_gate_audit_store_read_state(root)
    return entries, pending_map, migrated_sha, (damage if damage is not None else read_error)


def _encode_ci_gate_audit_store_parts(
    entries, pending=None, migrated_legacy_sha256=None, reconciled=None, *, min_retained=0,
):
    """Serialize ``ci-gate.audit.json`` strictly within ``CI_GATE_AUDIT_MAX`` and ``CI_GATE_AUDIT_MAX_BYTES``,
    returning ``(encoded_json, actually_retained_entries)`` and refusing to trim below ``min_retained``
    (kittrial-5bb.680 r4/r6, inv-a / inv-d / c4 / d2)."""
    trimmed = list(entries[-CI_GATE_AUDIT_MAX:])
    if len(trimmed) < min_retained:
        raise ValueError(
            f'ci-gate audit store requires at least {min_retained} retained entry(ies), got {len(trimmed)}'
        )
    pending_obj = dict(pending) if isinstance(pending, dict) else {}
    reconciled_obj = dict(reconciled) if isinstance(reconciled, dict) and reconciled else None
    while True:
        payload = {
            'schema_version': CI_GATE_AUDIT_SCHEMA,
            'entries': trimmed,
            'pending': pending_obj,
        }
        if migrated_legacy_sha256 is not None:
            payload['migrated_legacy_sha256'] = migrated_legacy_sha256
        if reconciled_obj is not None:
            payload['reconciled'] = reconciled_obj
        encoded = json.dumps(payload, ensure_ascii=False)
        if len(encoded.encode('utf-8')) <= CI_GATE_AUDIT_MAX_BYTES:
            return encoded, trimmed
        if len(trimmed) <= min_retained:
            raise ValueError(
                f'ci-gate audit store exceeds the {CI_GATE_AUDIT_MAX_BYTES}-byte limit even with '
                f'{len(trimmed)} retained entries (minimum required: {min_retained})'
            )
        trimmed = trimmed[1:]


def _encode_ci_gate_audit_store(
    entries, pending=None, migrated_legacy_sha256=None, reconciled=None, *, min_retained=0,
):
    """Serialize ``ci-gate.audit.json`` strictly within ``CI_GATE_AUDIT_MAX`` and ``CI_GATE_AUDIT_MAX_BYTES``."""
    encoded, _ = _encode_ci_gate_audit_store_parts(
        entries,
        pending=pending,
        migrated_legacy_sha256=migrated_legacy_sha256,
        reconciled=reconciled,
        min_retained=min_retained,
    )
    return encoded


def _ci_gate_doc_matches(actual, proposed):
    if not isinstance(actual, dict) or not isinstance(proposed, dict):
        return False
    return actual == proposed


def _legacy_ci_gate_damaged_keys(cfg):
    if not isinstance(cfg, dict):
        return []
    return sorted(k for k in cfg if isinstance(k, str) and k.startswith(_CI_GATE_DAMAGED_LEGACY_PREFIX))


def _has_legacy_ci_gate_keys(root):
    marker = Path(root) / 'deployment.private.json'
    if not marker.is_file():
        return False
    try:
        cfg = deployment_document(marker)
    except (OSError, ValueError):
        return False
    return CI_GATE_AUDIT_KEY in cfg or bool(_legacy_ci_gate_damaged_keys(cfg))


def _legacy_ci_gate_audit_read(root):
    """Read legacy r2 ``deployment.private.json[ci_gate_audit]`` read-only: ``(present, entries, sha256, damage)``."""
    from requirements import content_hash
    marker = Path(root) / 'deployment.private.json'
    if not marker.is_file():
        return False, [], None, None
    try:
        cfg = deployment_document(marker)
    except (OSError, ValueError):
        return False, [], None, 'deployment configuration unreadable'
    if CI_GATE_AUDIT_KEY not in cfg:
        return False, [], None, None
    raw_legacy = cfg[CI_GATE_AUDIT_KEY]
    try:
        digest = content_hash(raw_legacy)
    except (TypeError, ValueError):
        digest = hashlib.sha256(json.dumps(raw_legacy, sort_keys=True, default=str).encode('utf-8')).hexdigest()
    if not isinstance(raw_legacy, list):
        return True, [], digest, 'legacy ci_gate_audit is not a list'
    valid = []
    for pos, entry in enumerate(raw_legacy):
        if _valid_ci_gate_audit_entry(entry):
            valid.append(entry)
        else:
            return True, valid, digest, 'legacy entry %d is not a valid ci-gate audit entry' % (pos + 1)
    return True, valid[-CI_GATE_AUDIT_MAX:], digest, None


def _write_legacy_damaged_aside_durable(root, key_name, raw_value):
    """Persist one r2 kept-aside ``ci_gate_audit_damaged_*`` payload under ``root`` durably (o-s2 / inv-c)."""
    suffix = re.sub(r'[^A-Za-z0-9._-]', '_', key_name[len(CI_GATE_AUDIT_KEY) + 1:]) or 'damaged'
    base = '%s.legacy-%s' % (CI_GATE_AUDIT_FILE, suffix)
    payload_text = json.dumps(raw_value, ensure_ascii=False)
    payload_bytes = payload_text.encode('utf-8')
    seq = 1
    while True:
        cand = Path(root) / (base if seq == 1 else '%s.%d' % (base, seq))
        if cand.is_file() and not cand.is_symlink():
            try:
                if cand.read_bytes() == payload_bytes:
                    _fsync_file(cand)
                    _fsync_dir(root)
                    return cand
            except OSError:
                pass
        elif not (cand.exists() or cand.is_symlink()):
            atomic_private_write(cand, payload_text)
            _fsync_file(cand)
            _fsync_dir(root)
            return cand
        seq += 1


def _migrate_legacy_ci_gate_audit_locked(root, audit, pending_map, migrated_sha, reconciled_map=None):
    """One-time, idempotent migration of r2 ``deployment.private.json[ci_gate_audit]`` and any r2
    kept-aside ``ci_gate_audit_damaged_*`` keys into host files under ``root`` under the held
    deployment lock (kittrial-5bb.680 r4/r5, inv-c / c4 / o-s2).

    Makes ALL new host files durable FIRST (including unconditional file+dir fsync on a digest
    match per c4), then shrinks ``deployment.private.json`` SECOND. An interruption between the
    two steps and subsequent retry preserves every transition exactly once.
    """
    from requirements import content_hash
    root = Path(root)
    marker = root / 'deployment.private.json'
    if not marker.is_file():
        return audit, migrated_sha, False
    cfg = deployment_document(marker)
    has_main = CI_GATE_AUDIT_KEY in cfg
    damaged_keys = _legacy_ci_gate_damaged_keys(cfg)
    if not has_main and not damaged_keys:
        return audit, migrated_sha, False
    # o-s2 (inv-c): move every r2 kept-aside ci_gate_audit_damaged_* key out durable-first
    for dkey in damaged_keys:
        _write_legacy_damaged_aside_durable(root, dkey, cfg[dkey])
    audit_path = root / CI_GATE_AUDIT_FILE
    if has_main:
        raw_legacy = cfg[CI_GATE_AUDIT_KEY]
        try:
            digest = content_hash(raw_legacy)
        except (TypeError, ValueError):
            digest = hashlib.sha256(json.dumps(raw_legacy, sort_keys=True, default=str).encode('utf-8')).hexdigest()
        if migrated_sha != digest:
            valid_legacy = []
            legacy_damage = None
            if not isinstance(raw_legacy, list):
                legacy_damage = 'legacy ci_gate_audit is not a list'
            else:
                for pos, entry in enumerate(raw_legacy):
                    if _valid_ci_gate_audit_entry(entry):
                        valid_legacy.append(entry)
                    else:
                        legacy_damage = 'legacy entry %d is not valid' % (pos + 1)
                        break
            if legacy_damage is not None:
                aside = root / ('%s.legacy-damaged-%s' % (CI_GATE_AUDIT_FILE, utc_stamp().replace(':', '').replace('-', '')))
                atomic_private_write(aside, json.dumps(raw_legacy, ensure_ascii=False))
                _fsync_file(aside)
                _fsync_dir(root)
                valid_legacy = []
            merged = (valid_legacy + list(audit))[-CI_GATE_AUDIT_MAX:]
            encoded_store, audit = _encode_ci_gate_audit_store_parts(
                merged, pending=pending_map, migrated_legacy_sha256=digest, reconciled=reconciled_map,
            )
            atomic_private_write(audit_path, encoded_store)
            _fsync_dir(root)
            migrated_sha = digest
        else:
            # c4 (inv-c): even when digest matches on retry, unconditionally establish store
            # durability (file fsync + root-dir fsync) before shrinking deployment.private.json.
            _fsync_file(audit_path)
            _fsync_dir(root)
    cfg.pop(CI_GATE_AUDIT_KEY, None)
    for dkey in damaged_keys:
        cfg.pop(dkey, None)
    atomic_private_write(marker, json.dumps(cfg))
    _fsync_dir(root)
    return audit, migrated_sha, True


def ci_gate_migrate_audit(root):
    """Run the one-time idempotent r2 -> r6 ci-gate audit migration under the deployment lock (inv-c / o-s2)."""
    root = Path(root)
    marker = root / 'deployment.private.json'
    if not marker.is_file():
        raise ValueError('Deployment is not installed; run install first')
    try:
        with review_writes_lock(root):
            audit, pending_map, migrated_sha, reconciled_map, damage, read_error, was_r3 = _ci_gate_audit_store_read_full(root)
            if read_error is not None:
                raise ValueError(
                    f'ci-gate audit migration failed: cannot read {CI_GATE_AUDIT_FILE} ({read_error}); '
                    f'nothing was changed, retry once storage is healthy'
                )
            if damage is not None:
                _preserve_damaged_ci_gate_audit(root, damage)
                audit, pending_map, migrated_sha, reconciled_map, was_r3 = [], {}, None, {}, False
            if was_r3:
                atomic_private_write(
                    root / CI_GATE_AUDIT_FILE,
                    _encode_ci_gate_audit_store(
                        audit, pending=pending_map, migrated_legacy_sha256=migrated_sha, reconciled=reconciled_map,
                    ),
                )
                _fsync_dir(root)
            audit, migrated_sha, migrated = _migrate_legacy_ci_gate_audit_locked(
                root, audit, pending_map, migrated_sha, reconciled_map=reconciled_map,
            )
            return {'migrated': migrated, 'entries': len(audit), 'migrated_legacy_sha256': migrated_sha}
    except OSError as exc:
        raise ValueError(
            f'ci-gate audit migration failed: filesystem error ({exc.strerror or exc})'
        ) from None


def _maybe_migrate_legacy_ci_gate_audit(root):
    """Trigger idempotent r2 audit migration from read entry points when legacy keys remain (o-s2 / inv-c).

    Degrades gracefully if the runtime root is read-only or storage has a transient read error.
    """
    if not _has_legacy_ci_gate_keys(root):
        return
    try:
        ci_gate_migrate_audit(root)
    except (OSError, ValueError):
        pass


def _ci_gate_effective_entries(root, entries, pending_map, migrated_sha=None):
    """Combine any unmigrated legacy r2 entries, committed entries, and any crash-interrupted
    per-project pending transitions whose ``proposed_doc`` is already live on disk."""
    combined = list(entries)
    present, legacy_entries, legacy_sha, legacy_damage = _legacy_ci_gate_audit_read(root)
    if present and legacy_damage is None and migrated_sha != legacy_sha:
        combined = (list(legacy_entries) + combined)[-CI_GATE_AUDIT_MAX:]
    if isinstance(pending_map, dict):
        for proj_name, pending in sorted(pending_map.items()):
            # c3 / d2: finalizing=True suppresses re-adding ONLY when pending['entry'] is actually
            # present in combined (or the store already rolled off oldest entries at retention max).
            if pending.get('finalizing') is True:
                if pending['entry'] in combined or len(entries) >= CI_GATE_AUDIT_MAX:
                    continue
            try:
                pdir = project_dir(Path(root), proj_name)
                live = ci_gate_config(pdir)
            except (OSError, ValueError):
                live = None
            if _ci_gate_doc_matches(live, pending['proposed_doc']):
                combined = (combined + [pending['entry']])[-CI_GATE_AUDIT_MAX:]
    return combined


def _ci_gate_audit_entry(entry):
    if not isinstance(entry, dict):
        return None
    out = {
        'at': audit_field(entry.get('at')),
        'actor': audit_field(entry.get('actor')),
        'project': audit_field(entry.get('project')),
        'previous_mode': audit_field(entry.get('previous_mode')),
        'mode': audit_field(entry.get('mode')),
        'repository': audit_field(entry.get('repository')),
        'workflow': audit_field(entry.get('workflow')),
        'required_jobs': [audit_field(j) for j in (entry.get('required_jobs') or []) if isinstance(j, str)],
    }
    if 'resolution' in entry:
        out['resolution'] = audit_field(entry.get('resolution'))
    if 'reason' in entry:
        out['reason'] = audit_field(entry.get('reason'))
    if 'resolved_by' in entry:
        out['resolved_by'] = audit_field(entry.get('resolved_by'))
    if 'resolved_at' in entry:
        out['resolved_at'] = audit_field(entry.get('resolved_at'))
    if 'proposed_mode' in entry:
        out['proposed_mode'] = audit_field(entry.get('proposed_mode'))
    return out


def ci_gate_audit_history(root, project=None):
    """Return the persisted operator audit entries for ci-gate transitions (optionally filtered by project)."""
    root = Path(root)
    _maybe_migrate_legacy_ci_gate_audit(root)
    entries, pending_map, migrated_sha, damage, read_error, _ = _ci_gate_audit_store_read_state(root)
    if damage is not None or read_error is not None:
        return []
    effective = _ci_gate_effective_entries(root, entries, pending_map, migrated_sha)
    if project is not None:
        effective = [e for e in effective if e.get('project') == project]
    return [_ci_gate_audit_entry(e) for e in effective]


def ci_gate_show(root, project):
    """Return ``ci_gate_config`` plus bounded operator audit summary for ``admin.py ci-gate PROJECT show``."""
    root = Path(root)
    _maybe_migrate_legacy_ci_gate_audit(root)
    pdir = project_dir(root, project)
    result = dict(ci_gate_config(pdir))
    entries, pending_map, migrated_sha, damage, read_error, _ = _ci_gate_audit_store_read_state(root)
    if read_error is not None:
        print('WARNING: the ci-gate audit (%s) could not be read (%s); it is left untouched and reads '
              'as an empty history until storage recovers.'
              % (CI_GATE_AUDIT_FILE, read_error), file=sys.stderr)
        result['audit'] = None
        result['audit_records'] = 0
        result['audit_readable'] = False
    elif damage is not None:
        print('WARNING: the ci-gate audit (%s) is damaged (%s); it reads as an empty history. The next set '
              'keeps it aside as %s.damaged-<UTC stamp> and starts a fresh list.'
              % (CI_GATE_AUDIT_FILE, damage, CI_GATE_AUDIT_FILE), file=sys.stderr)
        result['audit'] = None
        result['audit_records'] = 0
        result['audit_readable'] = False
    else:
        effective = _ci_gate_effective_entries(root, entries, pending_map, migrated_sha)
        proj_entries = [e for e in effective if e.get('project') == project]
        result['audit'] = _ci_gate_audit_entry(proj_entries[-1]) if proj_entries else None
        result['audit_records'] = len(proj_entries)
        result['audit_readable'] = True
    return result


@contextlib.contextmanager
def _project_coordination_lock(pdir, project=None, *, bounded=False, wait_seconds=None):
    """Acquire ``<project>/.coordination.lock`` exclusively BEFORE ``deployment_config_lock(root)``
    (ONE canonical lock order across all admin writers and endpoint.py; kittrial-5bb.680 r5 c7 / o-s1)."""
    lock_path = Path(pdir) / '.coordination.lock'
    if lock_path.is_symlink():
        raise ValueError('Coordination lock must not be a symlink')
    handle = lock_path.open('a')
    try:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            if not bounded or not hasattr(fcntl, 'LOCK_NB'):
                fcntl.flock(handle, fcntl.LOCK_EX)
            else:
                ceiling = DEPLOYMENT_LOCK_WAIT_SECONDS if wait_seconds is None else wait_seconds
                deadline = time.monotonic() + ceiling
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            label = project or Path(pdir).name
                            raise ValueError(
                                'Nothing was changed: the coordination lock of project %s '
                                '(.coordination.lock) is still held after %s s. Run the command '
                                'again; if this repeats, find the process holding it.'
                                % (label, ceiling)
                            ) from None
                        time.sleep(DEPLOYMENT_LOCK_POLL_SECONDS)
        yield handle
    finally:
        handle.close()


@contextlib.contextmanager
def _ci_gate_project_lock(pdir, project=None, *, wait_seconds=None):
    """Hold the project's ``.coordination.lock`` exclusively with a bounded wait (same lock as
    ``endpoint.py:2068``; kittrial-5bb.680 r3/r4/r5)."""
    with _project_coordination_lock(pdir, project=project, bounded=True, wait_seconds=wait_seconds) as handle:
        yield handle


def _validate_ci_gate_doc(doc):
    """Validate strict closed schema of ``<project>/.ci-gate.json`` (kittrial-5bb.680)."""
    import review_workflow
    if not isinstance(doc, dict) or set(doc) != CI_GATE_KEYS:
        raise ValueError('expected exact keys: ' + ', '.join(sorted(CI_GATE_KEYS)))
    if type(doc['schema_version']) is not int or doc['schema_version'] != 1:
        raise ValueError('schema_version must be 1')
    mode = doc['mode']
    if not isinstance(mode, str) or mode not in CI_GATE_MODES:
        raise ValueError('mode must be off or required')
    for field in ('set_by', 'set_at'):
        val = doc[field]
        if not isinstance(val, str) or not val.strip() or len(val) > 200:
            raise ValueError(f'{field} must be a non-empty string')
        review_workflow.plain_text(val, field)
    jobs = doc['required_jobs']
    if not isinstance(jobs, list) or len(jobs) > review_workflow.CI_JOBS_MAX:
        raise ValueError(f'required_jobs must be a list of at most {review_workflow.CI_JOBS_MAX} entries')
    seen = set()
    for job in jobs:
        if not isinstance(job, str) or not job.strip() or len(job) > review_workflow.CI_JOB_NAME_MAX:
            raise ValueError('required_jobs entries must be 1..120 non-empty chars')
        review_workflow.plain_text(job, 'required_job')
        if job in seen:
            raise ValueError(f'duplicate required_job: {job!r}')
        seen.add(job)
    repo = doc['repository']
    wf = doc['workflow']
    if not isinstance(repo, str):
        raise ValueError('repository must be a string')
    if not isinstance(wf, str):
        raise ValueError('workflow must be a string')
    if mode == 'required':
        if not jobs:
            raise ValueError('required_jobs must be non-empty when mode is required')
        if not review_workflow._valid_slug(repo):
            raise ValueError('repository must be OWNER/REPO when mode is required')
        if not wf.strip() or len(wf) > review_workflow.CI_WORKFLOW_MAX:
            raise ValueError('workflow must be 1..80 non-empty chars when mode is required')
        review_workflow.plain_text(wf, 'workflow')
    else:
        if repo != '' and not review_workflow._valid_slug(repo):
            raise ValueError('repository must be empty or OWNER/REPO')
        if wf != '':
            if not wf.strip() or len(wf) > review_workflow.CI_WORKFLOW_MAX:
                raise ValueError('workflow must be empty or 1..80 non-empty chars')
            review_workflow.plain_text(wf, 'workflow')
    return {
        'schema_version': 1,
        'mode': mode,
        'repository': repo,
        'workflow': wf,
        'required_jobs': list(jobs),
        'set_by': doc['set_by'],
        'set_at': doc['set_at'],
    }


def _ci_gate_config_inspect(project_path):
    """Read ``<project>/.ci-gate.json`` fail-closed while distinguishing confirmed corruption from
    indeterminate I/O errors (kittrial-5bb.680 r6, m1-d3 / inv-b).

    Returns ``(doc, state)`` where ``state`` is:
    - ``'ok'``: valid policy or confirmed absent file (``{'mode': 'off'}``);
    - ``'damaged'``: confirmed corruption (symlink/non-regular policy, oversize, bad UTF-8/JSON/schema);
    - ``'read_error'``: indeterminate ``OSError`` stat'ing/reading the directory or file (e.g. EIO/EACCES);
    - ``'missing_dir'``: project directory does not exist (``ENOENT``);
    - ``'symlink_dir'``: project directory is a symlink.
    """
    import regular_file
    import stat as stat_mod
    pdir = Path(project_path)
    try:
        pdir_st = os.lstat(pdir)
    except FileNotFoundError:
        return {'mode': 'off'}, 'missing_dir'
    except OSError as exc:
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'read_error'
    if stat_mod.S_ISLNK(pdir_st.st_mode):
        return {'mode': 'damaged', 'error': 'project directory is a symlink'}, 'symlink_dir'
    if not stat_mod.S_ISDIR(pdir_st.st_mode):
        return {'mode': 'damaged', 'error': 'project path is not a directory'}, 'read_error'
    path = pdir / CI_GATE_FILE
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {'mode': 'off'}, 'ok'
    except OSError as exc:
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'read_error'
    if stat_mod.S_ISLNK(st.st_mode):
        return {'mode': 'damaged', 'error': '.ci-gate.json is a symlink'}, 'damaged'
    if not stat_mod.S_ISREG(st.st_mode):
        return {'mode': 'damaged', 'error': f'{CI_GATE_FILE} is not a regular file'}, 'damaged'
    try:
        text = regular_file.read_regular_text(path, limit=CI_GATE_MAX_BYTES)
    except OSError as exc:
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'read_error'
    except UnicodeError as exc:
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'damaged'
    except ValueError as exc:
        if _is_regular_file_changed_error(exc):
            return {'mode': 'damaged', 'error': str(exc)[:200]}, 'read_error'
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'damaged'
    except TypeError as exc:
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'damaged'
    try:
        doc = _load_ci_gate_json(text)
        return _validate_ci_gate_doc(doc), 'ok'
    except (ValueError, TypeError, record_json.NestingError) as exc:
        return {'mode': 'damaged', 'error': str(exc)[:200]}, 'damaged'


def _is_retired_project(root, project):
    """Return True iff ``project`` is recorded in ``retired/`` (and ``retired/`` is not a symlink)."""
    retired_base = Path(root) / RETIRED_DIR
    try:
        if retired_base.is_symlink():
            return False
        return any(name == project for name, _ in retired_entries(Path(root)))
    except OSError:
        return False


def ci_gate_config(project_path):
    """Read ``<project>/.ci-gate.json`` fail-closed (kittrial-5bb.680).

    Checks symlink, regular-file and 16 KiB size bound only (``regular_file.read_regular_text``),
    without private-mode/owner bits (condition I4(c)), and parses with ``record_json.loads`` +
    ``object_pairs_hook=_unique_json_object`` to reject duplicate keys and deep nesting.
    Absent file returns ``{'mode': 'off'}``; any damage returns ``{'mode': 'damaged', 'error': ...}``.
    """
    return _ci_gate_config_inspect(project_path)[0]


def _preserve_damaged_ci_gate_audit(root, damage):
    """Move a confirmed-damaged ``ci-gate.audit.json`` aside inside ``root`` before starting a fresh store."""
    audit_path = Path(root) / CI_GATE_AUDIT_FILE
    if not (audit_path.exists() or audit_path.is_symlink()):
        return
    base = '%s.damaged-%s' % (CI_GATE_AUDIT_FILE, utc_stamp().replace(':', '').replace('-', ''))
    suffix = 1
    while True:
        cand = Path(root) / (base if suffix == 1 else '%s.%d' % (base, suffix))
        if not (cand.exists() or cand.is_symlink()):
            break
        suffix += 1
    os.replace(audit_path, cand)
    _fsync_dir(root)
    print('WARNING: the ci-gate audit (%s) was damaged (%s); it is kept aside as %s and this change '
          'starts a fresh list.' % (CI_GATE_AUDIT_FILE, damage, cand.name), file=sys.stderr)


def _same_ci_gate_policy(a, b):
    return (
        isinstance(a, dict) and isinstance(b, dict)
        and a.get('mode') == b.get('mode')
        and a.get('repository') == b.get('repository')
        and a.get('workflow') == b.get('workflow')
        and a.get('required_jobs') == b.get('required_jobs')
    )


def _commit_ci_gate_finalization_locked(
    root, audit_path, audit, entry, project, proposed_doc, pending_map, migrated_sha,
    reconciled_map=None, *, record_reconciled=False,
):
    """Two-step durable finalization (kittrial-5bb.680 r5/r6, c3 / d1 / d2 / inv-a / inv-b / inv-d):
    - Phase 3a appends ``entry`` to ``entries`` while retaining ``pending[project]`` marked
      ``finalizing: True``, enforcing ``min_retained=1`` and verifying ``entry`` is actually
      retained in the encoded payload BEFORE writing Phase 3a or cleaning up (d2), then fsyncs ``root``.
    - Phase 3b removes ``pending[project]`` once Phase 3a's committed entry is durable. When
      ``record_reconciled=True`` (foreign or manual reconciliation), records a per-project retry
      receipt in ``reconciled_map`` so the original project's identical retry never duplicates (d1).
    """
    final_audit = (audit + [entry])[-CI_GATE_AUDIT_MAX:]
    prev_pending = pending_map.get(project)
    pending_map[project] = {
        'project': project,
        'proposed_doc': proposed_doc,
        'entry': entry,
        'finalizing': True,
    }
    try:
        encoded_3a, persisted_entries = _encode_ci_gate_audit_store_parts(
            final_audit,
            pending=pending_map,
            migrated_legacy_sha256=migrated_sha,
            reconciled=reconciled_map,
            min_retained=1,
        )
        if not persisted_entries or persisted_entries[-1] != entry:
            raise ValueError(
                f'ci-gate audit store cannot retain committed entry for {project} alongside finalizing marker'
            )
    except ValueError:
        if prev_pending is None:
            pending_map.pop(project, None)
        else:
            pending_map[project] = prev_pending
        raise
    atomic_private_write(audit_path, encoded_3a)
    _fsync_dir(root)
    del pending_map[project]
    if record_reconciled and reconciled_map is not None:
        reconciled_map[project] = _ci_gate_reconciled_receipt(project, entry, proposed_doc)
    try:
        atomic_private_write(
            audit_path,
            _encode_ci_gate_audit_store(
                persisted_entries,
                pending=pending_map,
                migrated_legacy_sha256=migrated_sha,
                reconciled=reconciled_map,
                min_retained=1,
            ),
        )
        _fsync_dir(root)
    except (OSError, ValueError):
        # Phase 3a already made the committed entry durable; any residual finalizing marker is
        # cleaned idempotently without duplicating the entry on the next operation.
        pass
    return persisted_entries


def ci_gate_resolve_pending(root, project, actor, *, discard=False, reason=''):
    """Explicit operator command to resolve or discard a named stale pending ci-gate slot
    (kittrial-5bb.680 r5/r6, o-m1 / m1-d3 / d1 / d2 / inv-b). Audited in ``ci-gate.audit.json``."""
    import review_workflow
    from recovery import identity
    root = Path(root)
    marker = root / 'deployment.private.json'
    if not marker.is_file():
        raise ValueError('Deployment is not installed; run install first')
    actor = identity(actor, 'Invalid actor identity')
    if actor not in operators(root, strict=True):
        raise ValueError('ci-gate requires an actor on the deployment operator allowlist')
    validate_name(project)
    clean_reason = ''
    if discard:
        clean_reason = (reason or '').strip() or 'operator discarded stale pending ci-gate transition'
        if len(clean_reason) > _CI_GATE_DISCARD_REASON_MAX:
            raise ValueError(f'--reason must be at most {_CI_GATE_DISCARD_REASON_MAX} characters')
        review_workflow.plain_text(clean_reason, 'reason')
    audit_path = root / CI_GATE_AUDIT_FILE
    try:
        pdir = project_dir(root, project)
        pdir_lockable = (not pdir.is_symlink() and pdir.is_dir())
        lock_ctx = _ci_gate_project_lock(pdir, project=project) if pdir_lockable else contextlib.nullcontext()
        with lock_ctx:
            with review_writes_lock(root):
                if actor not in operators(root, strict=True):
                    raise ValueError('ci-gate requires an actor on the deployment operator allowlist')
                audit, pending_map, migrated_sha, reconciled_map, damage, read_error, was_r3 = (
                    _ci_gate_audit_store_read_full(root)
                )
                if read_error is not None:
                    raise ValueError(
                        f'ci-gate resolve-pending failed: cannot read {CI_GATE_AUDIT_FILE} ({read_error}); '
                        f'nothing was changed, retry once storage is healthy'
                    )
                if damage is not None:
                    raise ValueError(
                        f'ci-gate resolve-pending failed: {CI_GATE_AUDIT_FILE} is damaged ({damage}); '
                        f'nothing was changed'
                    )
                if was_r3:
                    atomic_private_write(
                        audit_path,
                        _encode_ci_gate_audit_store(
                            audit, pending=pending_map, migrated_legacy_sha256=migrated_sha, reconciled=reconciled_map,
                        ),
                    )
                    _fsync_dir(root)
                audit, migrated_sha, _ = _migrate_legacy_ci_gate_audit_locked(
                    root, audit, pending_map, migrated_sha, reconciled_map=reconciled_map,
                )
                if project not in pending_map:
                    raise ValueError(f'No pending ci-gate transition for project {project}')
                pend = pending_map[project]
                if pend.get('finalizing') is True:
                    has_committed = (pend['entry'] in audit) or (len(audit) >= CI_GATE_AUDIT_MAX)
                    if has_committed:
                        if pdir_lockable:
                            _fsync_dir(pdir)
                        _fsync_file(audit_path)
                        _fsync_dir(root)
                        resolved_at = utc_stamp()
                        resolved_entry = dict(
                            pend['entry'],
                            resolution='finalized',
                            resolved_by=actor,
                            resolved_at=resolved_at,
                        )
                        updated_audit = list(audit)
                        for idx in range(len(updated_audit) - 1, -1, -1):
                            if updated_audit[idx] == pend['entry']:
                                updated_audit[idx] = resolved_entry
                                break
                        del pending_map[project]
                        reconciled_map[project] = _ci_gate_reconciled_receipt(
                            project, pend['entry'], pend['proposed_doc'],
                        )
                        atomic_private_write(
                            audit_path,
                            _encode_ci_gate_audit_store(
                                updated_audit,
                                pending=pending_map,
                                migrated_legacy_sha256=migrated_sha,
                                reconciled=reconciled_map,
                                min_retained=1 if updated_audit else 0,
                            ),
                        )
                        _fsync_dir(root)
                        return {
                            'project': project,
                            'resolution': 'finalized',
                            'resolved_by': actor,
                            'resolved_at': resolved_at,
                            'entry': _ci_gate_audit_entry(resolved_entry),
                        }
                live, live_state = _ci_gate_config_inspect(pdir)
                is_live_match = bool(
                    live_state == 'ok' and _ci_gate_doc_matches(live, pend['proposed_doc'])
                )
                is_retired_missing = bool(
                    live_state == 'missing_dir' and _is_retired_project(root, project)
                )
                is_confirmed_stale = bool(
                    (live_state == 'ok' and not is_live_match)
                    or live_state == 'damaged'
                    or is_retired_missing
                )
                if discard:
                    if is_live_match:
                        raise ValueError(
                            f'Cannot discard pending ci-gate transition for {project}: the proposed policy is '
                            f'already live on disk; run `admin.py ci-gate {project} resolve-pending --actor {actor}` '
                            f'without --discard to commit it'
                        )
                    if not is_confirmed_stale:
                        detail = live.get('error') or (
                            'project directory is missing and not retired'
                            if live_state == 'missing_dir' else live_state
                        )
                        raise ValueError(
                            f'Cannot discard pending ci-gate transition for {project}: cannot tell whether '
                            f'the transition is live ({detail}); nothing was changed'
                        )
                    discard_entry = {
                        'at': utc_stamp(),
                        'actor': actor,
                        'project': project,
                        'previous_mode': pend['entry']['previous_mode'],
                        'mode': 'discarded',
                        'proposed_mode': pend['entry']['mode'],
                        'repository': '',
                        'workflow': '',
                        'required_jobs': [],
                        'resolution': 'discarded_pending',
                        'reason': clean_reason,
                    }
                    final_audit = (audit + [discard_entry])[-CI_GATE_AUDIT_MAX:]
                    del pending_map[project]
                    reconciled_map.pop(project, None)
                    atomic_private_write(
                        audit_path,
                        _encode_ci_gate_audit_store(
                            final_audit,
                            pending=pending_map,
                            migrated_legacy_sha256=migrated_sha,
                            reconciled=reconciled_map,
                            min_retained=1,
                        ),
                    )
                    _fsync_dir(root)
                    return {
                        'project': project,
                        'resolution': 'discarded_pending',
                        'resolved_by': actor,
                        'entry': _ci_gate_audit_entry(discard_entry),
                    }
                if live_state == 'symlink_dir':
                    raise ValueError('Project directory must not be a symlink')
                if live_state == 'missing_dir':
                    if is_retired_missing:
                        raise ValueError(
                            f'Cannot resolve pending ci-gate transition for {project}: project is retired; '
                            f'pass --discard --reason "..." to discard the stale slot'
                        )
                    raise ValueError(
                        f'Cannot resolve pending ci-gate transition for {project}: project directory is '
                        f'missing and not retired; restore the directory and rerun '
                        f'`admin.py ci-gate {project} resolve-pending --actor {actor}`'
                    )
                if live_state == 'read_error':
                    raise ValueError(
                        f'Cannot resolve pending ci-gate transition for {project}: {CI_GATE_FILE} could '
                        f'not be read ({live.get("error")}); repair storage and rerun '
                        f'`admin.py ci-gate {project} resolve-pending --actor {actor}`'
                    )
                if live_state == 'damaged':
                    raise ValueError(
                        f'Cannot resolve pending ci-gate transition for {project}: {CI_GATE_FILE} is damaged '
                        f'({live.get("error")}); repair it or pass --discard --reason "..." to discard the stale slot'
                    )
                if not is_live_match:
                    raise ValueError(
                        f'Pending ci-gate transition for {project} is not live on disk (live mode is '
                        f'{live.get("mode")}); pass --discard --reason "..." to discard the unapplied slot'
                    )
                # c1 (inv-a): sync the project directory BEFORE committing the matching live pending slot.
                _fsync_dir(pdir)
                resolved_at = utc_stamp()
                committed_entry = dict(
                    pend['entry'],
                    resolution='committed',
                    resolved_by=actor,
                    resolved_at=resolved_at,
                )
                _commit_ci_gate_finalization_locked(
                    root, audit_path, audit, committed_entry, project, pend['proposed_doc'],
                    pending_map, migrated_sha, reconciled_map=reconciled_map, record_reconciled=True,
                )
                return {
                    'project': project,
                    'resolution': 'committed',
                    'resolved_by': actor,
                    'resolved_at': resolved_at,
                    'entry': _ci_gate_audit_entry(committed_entry),
                }
    except OSError as exc:
        raise ValueError(
            f'ci-gate resolve-pending failed: filesystem error ({exc.strerror or exc}); transition remains pending'
        ) from None


def ci_gate_set(root, project, mode, actor, *, repository='', workflow='', required_jobs=None):
    """Operator-gated CLI setter for ``<project>/.ci-gate.json`` (kittrial-5bb.680, r4/r5/r6).

    Enforces the four binding invariants:
    - **inv-a (write order):** reserves Phase-3a room for BOTH finalizing marker and committed entry
      BEFORE Phase 1/2 (d2) -> durable audit intent FIRST -> policy file write (exact measured UTF-8 LF
      bytes) + file fsync + atomic rename + project-directory fsync SECOND -> durable two-step audit
      finalize LAST (retaining retry identity across final sync failure AND foreign cleanup, c3/d1).
    - **inv-b (indeterminate & per-project slots):** per-project ``pending[project]`` slots;
      transient audit read errors leave ``ci-gate.audit.json`` untouched and fail retryably; a set
      on project A never blocks on or discards another project B's unresolvable/unreadable/retired slot
      (handling metadata lookup errors inside the per-project branch, d4) and reads B without taking B's lock.
      Uses ONE canonical lock order across ALL admin writers: project ``.coordination.lock`` FIRST,
      then ``deployment_config_lock`` (``review_writes_lock``) SECOND.
    - **inv-c (migration & upgrade):** idempotently migrates legacy ``deployment.private.json``
      ``ci_gate_audit`` AND ``ci_gate_audit_damaged_*`` keys durable-first (unconditional store
      fsync even on digest match) and upgrades valid r3 singleton pending stores without damage.
    - **inv-d (bounds):** validates exact measured UTF-8 LF serialized policy bytes against
      ``CI_GATE_MAX_BYTES`` (16 KiB) BEFORE taking locks or writing intent, writes those exact bytes
      without newline translation, and checks field types before membership on read.
    """
    from recovery import identity
    root = Path(root)
    marker = root / 'deployment.private.json'
    if not marker.is_file():
        raise ValueError('Deployment is not installed; run install first')
    actor = identity(actor, 'Invalid actor identity')
    if actor not in operators(root, strict=True):
        raise ValueError('ci-gate requires an actor on the deployment operator allowlist')
    if mode not in CI_GATE_MODES:
        raise ValueError('ci-gate --mode must be off or required')
    pdir = project_dir(root, project)
    if pdir.is_symlink() or not pdir.is_dir():
        raise ValueError(f'Project directory is missing or a symlink: {project}')
    jobs = list(required_jobs or [])
    stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    doc = _validate_ci_gate_doc({
        'schema_version': 1,
        'mode': mode,
        'repository': repository or '',
        'workflow': workflow or '',
        'required_jobs': jobs,
        'set_by': actor,
        'set_at': stamp,
    })
    encoded = json.dumps(doc, indent=2, sort_keys=True) + '\n'
    # inv-d / c6: measure and write exact UTF-8 LF bytes (no text-mode CRLF expansion) BEFORE any write
    encoded_bytes = encoded.encode('utf-8')
    encoded_bytes_len = len(encoded_bytes)
    if encoded_bytes_len > CI_GATE_MAX_BYTES:
        raise ValueError(
            f'ci-gate policy exceeds the {CI_GATE_MAX_BYTES}-byte limit '
            f'({encoded_bytes_len} bytes serialized); shorten job names or reduce required_jobs'
        )
    audit_path = root / CI_GATE_AUDIT_FILE
    try:
        # ONE canonical lock order (c7 / o-s1): project .coordination.lock FIRST, then deployment lock SECOND
        with _ci_gate_project_lock(pdir, project=project):
            with review_writes_lock(root):
                # r3-setter-authz-deadline: recheck operator allowlist and review_workflow_writes UNDER lock
                if actor not in operators(root, strict=True):
                    raise ValueError('ci-gate requires an actor on the deployment operator allowlist')
                if mode == 'required' and not review_workflow_writes(root):
                    raise ValueError('ci-gate set --mode required refused: review_workflow_writes is off; '
                                     'enable it first with `admin.py review-writes on --actor OPERATOR`')
                gate_path = pdir / CI_GATE_FILE
                if gate_path.is_symlink():
                    raise ValueError(f'{CI_GATE_FILE} is a symlink; refusing to overwrite')
                audit, pending_map, migrated_sha, reconciled_map, damage, read_error, was_r3 = (
                    _ci_gate_audit_store_read_full(root)
                )
                if read_error is not None:
                    # c2 (inv-b): never archive on indeterminate read error; fail retryably leaving file untouched.
                    raise ValueError(
                        f'ci-gate set failed: cannot read {CI_GATE_AUDIT_FILE} ({read_error}); '
                        f'nothing was changed, retry once storage is healthy'
                    )
                if damage is not None:
                    _preserve_damaged_ci_gate_audit(root, damage)
                    audit, pending_map, migrated_sha, reconciled_map, was_r3 = [], {}, None, {}, False
                if was_r3:
                    # c5 (inv-c): durably upgrade r3 singleton pending store to per-project map under lock.
                    atomic_private_write(
                        audit_path,
                        _encode_ci_gate_audit_store(
                            audit, pending=pending_map, migrated_legacy_sha256=migrated_sha, reconciled=reconciled_map,
                        ),
                    )
                    _fsync_dir(root)

                # inv-c / c4 / o-s2: idempotent one-time migration from deployment.private.json
                audit, migrated_sha, _ = _migrate_legacy_ci_gate_audit_locked(
                    root, audit, pending_map, migrated_sha, reconciled_map=reconciled_map,
                )

                # inv-b / c1 / o-m1 / d4: inspect OTHER projects' pending slots WITHOUT taking their
                # .coordination.lock. A set on A must NOT block on an unresolvable/unreadable/retired
                # slot B or on foreign directory-metadata errors: keep B pending, report on stderr,
                # and proceed on A. When B's live policy matches, sync B's project directory BEFORE
                # finalizing (c1) and preserve B's retry identity across foreign cleanup (d1).
                for other_proj, other_pend in list(pending_map.items()):
                    if other_proj == project:
                        continue
                    try:
                        other_pdir = project_dir(root, other_proj)
                        other_is_link = other_pdir.is_symlink()
                        other_is_dir = False if other_is_link else other_pdir.is_dir()
                    except ValueError as exc:
                        if 'symlink' in str(exc).lower():
                            print(
                                'WARNING: project %s has an unreconciled ci-gate pending transition '
                                '(project directory is a symlink); keeping it pending. Replace the symlink '
                                'with the real project directory before running `admin.py ci-gate %s '
                                'resolve-pending --actor OPERATOR`.'
                                % (other_proj, other_proj),
                                file=sys.stderr,
                            )
                        else:
                            print(
                                'WARNING: project %s has an unreconciled ci-gate pending transition '
                                '(invalid project path: %s); keeping it pending.'
                                % (other_proj, exc),
                                file=sys.stderr,
                            )
                        continue
                    except OSError as exc:
                        print(
                            'WARNING: project %s has an unreconciled ci-gate pending transition '
                            '(cannot inspect project directory: %s); keeping it pending. Retry once '
                            'storage is healthy.'
                            % (other_proj, exc.strerror or exc),
                            file=sys.stderr,
                        )
                        continue
                    if other_is_link:
                        print(
                            'WARNING: project %s has an unreconciled ci-gate pending transition '
                            '(project directory is a symlink); keeping it pending. Replace the symlink '
                            'with the real project directory before running `admin.py ci-gate %s '
                            'resolve-pending --actor OPERATOR`.'
                            % (other_proj, other_proj),
                            file=sys.stderr,
                        )
                        continue
                    if not other_is_dir:
                        if _is_retired_project(root, other_proj):
                            print(
                                'WARNING: project %s has an unreconciled ci-gate pending transition '
                                '(project is retired); keeping it pending. Use `admin.py ci-gate %s '
                                'resolve-pending --actor OPERATOR --discard --reason "..."` to clear it.'
                                % (other_proj, other_proj),
                                file=sys.stderr,
                            )
                        else:
                            print(
                                'WARNING: project %s has an unreconciled ci-gate pending transition '
                                '(project directory is missing); keeping it pending. Restore the project '
                                'directory before running `admin.py ci-gate %s resolve-pending --actor OPERATOR`.'
                                % (other_proj, other_proj),
                                file=sys.stderr,
                            )
                        continue
                    if other_pend.get('finalizing') is True:
                        has_committed = (other_pend['entry'] in audit) or (len(audit) >= CI_GATE_AUDIT_MAX)
                        if has_committed:
                            prev_rec = reconciled_map.get(other_proj)
                            had_rec = other_proj in reconciled_map
                            try:
                                _fsync_dir(other_pdir)
                                _fsync_file(audit_path)
                                _fsync_dir(root)
                                del pending_map[other_proj]
                                reconciled_map[other_proj] = _ci_gate_reconciled_receipt(
                                    other_proj, other_pend['entry'], other_pend['proposed_doc'],
                                )
                                atomic_private_write(
                                    audit_path,
                                    _encode_ci_gate_audit_store(
                                        audit,
                                        pending=pending_map,
                                        migrated_legacy_sha256=migrated_sha,
                                        reconciled=reconciled_map,
                                        min_retained=1 if audit else 0,
                                    ),
                                )
                                _fsync_dir(root)
                            except (OSError, ValueError) as exc:
                                pending_map[other_proj] = other_pend
                                if had_rec:
                                    reconciled_map[other_proj] = prev_rec
                                else:
                                    reconciled_map.pop(other_proj, None)
                                detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
                                print(
                                    'WARNING: project %s has a finalizing ci-gate pending transition '
                                    '(sync failed: %s); keeping it pending.'
                                    % (other_proj, detail),
                                    file=sys.stderr,
                                )
                            continue
                    live_other, other_state = _ci_gate_config_inspect(other_pdir)
                    if other_state == 'read_error':
                        print(
                            'WARNING: project %s has an unreconciled ci-gate pending transition '
                            '(%s could not be read: %s); keeping it pending. Retry once storage is '
                            'healthy, then run `admin.py ci-gate %s resolve-pending --actor OPERATOR`.'
                            % (other_proj, CI_GATE_FILE, live_other.get('error'), other_proj),
                            file=sys.stderr,
                        )
                        continue
                    if other_state == 'damaged':
                        print(
                            'WARNING: project %s has an unreconciled ci-gate pending transition '
                            '(%s is damaged: %s); keeping it pending. Repair it or run '
                            '`admin.py ci-gate %s resolve-pending --actor OPERATOR --discard --reason "..."` '
                            'to clear it.'
                            % (other_proj, CI_GATE_FILE, live_other.get('error'), other_proj),
                            file=sys.stderr,
                        )
                        continue
                    if other_state != 'ok':
                        print(
                            'WARNING: project %s has an unreconciled ci-gate pending transition '
                            '(%s); keeping it pending.'
                            % (other_proj, live_other.get('error') or other_state),
                            file=sys.stderr,
                        )
                        continue
                    if _ci_gate_doc_matches(live_other, other_pend['proposed_doc']):
                        try:
                            _fsync_dir(other_pdir)
                        except OSError as exc:
                            print(
                                'WARNING: project %s has an unreconciled ci-gate pending transition '
                                '(cannot sync project directory: %s); keeping it pending.'
                                % (other_proj, exc.strerror or exc),
                                file=sys.stderr,
                            )
                            continue
                        try:
                            audit = _commit_ci_gate_finalization_locked(
                                root, audit_path, audit, other_pend['entry'], other_proj,
                                other_pend['proposed_doc'], pending_map, migrated_sha,
                                reconciled_map=reconciled_map, record_reconciled=True,
                            )
                        except (OSError, ValueError) as exc:
                            pending_map[other_proj] = other_pend
                            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
                            print(
                                'WARNING: project %s has an unreconciled ci-gate pending transition '
                                '(finalization failed: %s); keeping it pending.'
                                % (other_proj, detail),
                                file=sys.stderr,
                            )
                            continue
                    # Else: live_other is a valid non-matching policy -> leave pending_map[other_proj] untouched!

                # inv-a / inv-b / c1 / c3 / d1 / d2: reconcile THIS project's own pending transition (if any)
                if project in pending_map:
                    own_pend = pending_map[project]
                    live_self, self_state = _ci_gate_config_inspect(pdir)
                    handled_finalizing = False
                    if own_pend.get('finalizing') is True:
                        has_committed = (own_pend['entry'] in audit) or (len(audit) >= CI_GATE_AUDIT_MAX)
                        if has_committed:
                            handled_finalizing = True
                            try:
                                _fsync_dir(pdir)
                                _fsync_file(audit_path)
                                _fsync_dir(root)
                            except OSError as exc:
                                raise ValueError(
                                    f'ci-gate set failed: cannot sync interrupted finalization for {project} '
                                    f'({exc.strerror or exc}); rerun to reconcile'
                                ) from None
                            reconciled_doc = own_pend['proposed_doc']
                            del pending_map[project]
                            reconciled_map.pop(project, None)
                            try:
                                atomic_private_write(
                                    audit_path,
                                    _encode_ci_gate_audit_store(
                                        audit,
                                        pending=pending_map,
                                        migrated_legacy_sha256=migrated_sha,
                                        reconciled=reconciled_map,
                                    ),
                                )
                                _fsync_dir(root)
                            except OSError:
                                pass
                            if (
                                self_state == 'ok'
                                and own_pend['entry']['actor'] == actor
                                and _ci_gate_doc_matches(live_self, reconciled_doc)
                                and _same_ci_gate_policy(reconciled_doc, doc)
                            ):
                                return reconciled_doc
                    if not handled_finalizing:
                        if self_state != 'ok':
                            raise ValueError(
                                f'nothing was changed: project {project} has an unreconciled ci-gate transition'
                            )
                        if _ci_gate_doc_matches(live_self, own_pend['proposed_doc']):
                            # c1 (inv-a): sync project directory BEFORE finalizing matching live policy.
                            try:
                                _fsync_dir(pdir)
                            except OSError as exc:
                                raise ValueError(
                                    f'ci-gate set failed: cannot sync project directory for pending transition '
                                    f'on {project} ({exc.strerror or exc}); transition remains pending for recovery'
                                ) from None
                            reconciled_doc = own_pend['proposed_doc']
                            reconciled_map.pop(project, None)
                            try:
                                audit = _commit_ci_gate_finalization_locked(
                                    root, audit_path, audit, own_pend['entry'], project,
                                    reconciled_doc, pending_map, migrated_sha,
                                    reconciled_map=reconciled_map, record_reconciled=False,
                                )
                            except OSError as exc:
                                raise ValueError(
                                    f'ci-gate policy updated with pending audit record, but finalizing audit failed '
                                    f'({exc.strerror or exc}); rerun to reconcile'
                                ) from None
                            if (
                                own_pend['entry']['actor'] == actor
                                and _same_ci_gate_policy(reconciled_doc, doc)
                            ):
                                return reconciled_doc
                        else:
                            del pending_map[project]
                            reconciled_map.pop(project, None)
                            atomic_private_write(
                                audit_path,
                                _encode_ci_gate_audit_store(
                                    audit,
                                    pending=pending_map,
                                    migrated_legacy_sha256=migrated_sha,
                                    reconciled=reconciled_map,
                                ),
                            )
                            _fsync_dir(root)
                elif project in reconciled_map:
                    # d1 (inv-a / c3 / r7): a foreign set or resolve-pending already finalized our
                    # interrupted transition and preserved its operation-bound retry receipt here;
                    # consume it once only for the original operator's identical retry, keeping the
                    # receipt intact across indeterminate reads and failed acknowledgement syncs.
                    rec = reconciled_map[project]
                    live_self, self_state = _ci_gate_config_inspect(pdir)
                    if self_state in ('read_error', 'symlink_dir', 'missing_dir'):
                        raise ValueError(
                            f'ci-gate set failed: cannot read {CI_GATE_FILE} for {project} '
                            f'({live_self.get("error") or self_state}); nothing was changed, '
                            f'retry once storage is healthy'
                        )
                    reconciled_doc = rec['proposed_doc']
                    if (
                        self_state == 'ok'
                        and rec['actor'] == actor
                        and _ci_gate_doc_matches(live_self, reconciled_doc)
                        and _same_ci_gate_policy(reconciled_doc, doc)
                    ):
                        # Establish durability of live policy and audit store BEFORE removing receipt.
                        try:
                            _fsync_dir(pdir)
                            _fsync_file(audit_path)
                            _fsync_dir(root)
                        except OSError as exc:
                            raise ValueError(
                                f'ci-gate set failed: cannot sync reconciled transition for {project} '
                                f'({exc.strerror or exc}); rerun to reconcile'
                            ) from None
                        del reconciled_map[project]
                        replaced = False
                        try:
                            atomic_private_write(
                                audit_path,
                                _encode_ci_gate_audit_store(
                                    audit,
                                    pending=pending_map,
                                    migrated_legacy_sha256=migrated_sha,
                                    reconciled=reconciled_map,
                                ),
                            )
                            replaced = True
                            _fsync_dir(root)
                        except OSError as exc:
                            reconciled_map[project] = rec
                            restored = False
                            restore_written = False
                            if replaced:
                                try:
                                    atomic_private_write(
                                        audit_path,
                                        _encode_ci_gate_audit_store(
                                            audit,
                                            pending=pending_map,
                                            migrated_legacy_sha256=migrated_sha,
                                            reconciled=reconciled_map,
                                        ),
                                    )
                                    restore_written = True
                                    _fsync_dir(root)
                                    restored = True
                                except (OSError, ValueError):
                                    restored = False
                            if replaced and not restored:
                                restore_detail = (
                                    'could not confirm the restore'
                                    if restore_written
                                    else 'restoring the receipt also failed'
                                )
                                raise ValueError(
                                    f'ci-gate set outcome is indeterminate: the reconciled transition for '
                                    f'{project} is already recorded, but clearing its retry receipt failed '
                                    f'({exc.strerror or exc}) and {restore_detail}; '
                                    f'inspect `admin.py ci-gate {project} show` and `history` before retrying'
                                ) from None
                            raise ValueError(
                                f'ci-gate set failed: cannot clear reconciled retry receipt for {project} '
                                f'({exc.strerror or exc}); rerun to reconcile'
                            ) from None
                        return reconciled_doc
                    reconciled_map.pop(project, None)

                prev_doc = ci_gate_config(pdir)
                prev_mode = str(prev_doc.get('mode') or 'off')
                entry = {
                    'at': stamp,
                    'actor': actor,
                    'project': project,
                    'previous_mode': prev_mode,
                    'mode': doc['mode'],
                    'repository': doc['repository'],
                    'workflow': doc['workflow'],
                    'required_jobs': list(doc['required_jobs']),
                }
                pending_record = {
                    'project': project,
                    'proposed_doc': doc,
                    'entry': entry,
                }
                pending_map[project] = pending_record

                # d2 (inv-a / inv-d): BEFORE Phase 1 intent write and BEFORE Phase 2 policy publication,
                # reserve room in CI_GATE_AUDIT_MAX_BYTES for BOTH the Phase-3a finalizing marker and the
                # new committed entry, so finalization can never trim away the new entry.
                phase3a_pending = dict(pending_map)
                phase3a_pending[project] = {
                    'project': project,
                    'proposed_doc': doc,
                    'entry': entry,
                    'finalizing': True,
                }
                phase3a_entries = (audit + [entry])[-CI_GATE_AUDIT_MAX:]
                _, reserved_entries = _encode_ci_gate_audit_store_parts(
                    phase3a_entries,
                    pending=phase3a_pending,
                    migrated_legacy_sha256=migrated_sha,
                    reconciled=reconciled_map,
                    min_retained=1,
                )
                if not reserved_entries or reserved_entries[-1] != entry:
                    raise ValueError(
                        f'ci-gate audit store cannot fit both the finalizing marker and the new committed '
                        f'entry within the {CI_GATE_AUDIT_MAX_BYTES}-byte limit; nothing was changed'
                    )
                phase1_encoded = _encode_ci_gate_audit_store(
                    audit,
                    pending=pending_map,
                    migrated_legacy_sha256=migrated_sha,
                    reconciled=reconciled_map,
                )

                # Phase 1 (inv-a): persist recoverable intent in ci-gate.audit.json FIRST and make durable
                try:
                    atomic_private_write(audit_path, phase1_encoded)
                    _fsync_dir(root)
                except OSError as exc:
                    raise ValueError(
                        f'ci-gate set failed: cannot persist audit before updating policy '
                        f'({exc.strerror or exc}); nothing was changed'
                    ) from None

                # Phase 2 (inv-a / c6): publish exact measured UTF-8 LF bytes of .ci-gate.json atomically,
                # fsync file AND fsync project dir. On ANY failure, keep pending_map[project] intact.
                tmp_name = None
                try:
                    fd, tmp_name = tempfile.mkstemp(prefix='.ci-gate.', suffix='.tmp', dir=str(pdir))
                    with os.fdopen(fd, 'wb') as handle:
                        handle.write(encoded_bytes)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp_name, gate_path)
                    tmp_name = None
                    _fsync_dir(pdir)
                except OSError as exc:
                    if tmp_name is not None:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                    raise ValueError(
                        f'ci-gate set failed: cannot durably write {CI_GATE_FILE} ({exc.strerror or exc}); '
                        f'transition remains pending for recovery'
                    ) from None
                except BaseException:
                    if tmp_name is not None:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                    raise

                # Phase 3 (inv-a / c3 / d2): two-step durable audit finalization retaining retry identity
                try:
                    _commit_ci_gate_finalization_locked(
                        root, audit_path, audit, entry, project, doc, pending_map, migrated_sha,
                        reconciled_map=reconciled_map, record_reconciled=False,
                    )
                except OSError as exc:
                    raise ValueError(
                        f'ci-gate policy updated with pending audit record, but finalizing audit failed '
                        f'({exc.strerror or exc}); rerun to reconcile'
                    ) from None
    except OSError as exc:
        raise ValueError(
            f'ci-gate set failed: filesystem error ({exc.strerror or exc}); nothing was changed'
        ) from None
    return doc


INTERFACE_BREAKING_WRITES = 'interface_breaking_writes'


def interface_breaking_writes(root):
    """Only an explicit deployment opt-in allows new breaking interface revisions."""
    try:
        return config(root).get(INTERFACE_BREAKING_WRITES) is True
    except FileNotFoundError:
        return False


def interface_breaking_writes_command(root, actor, action):
    from interface_lock import held
    from keyed_records import require_configured_operator

    marker = root / 'deployment.private.json'
    # Interface writers already hold this mutex. An off command waits for any
    # admitted write to finish before it publishes the new setting.
    with held(root), deployment_config_lock(root):
        require_configured_operator(actor, operators(root, strict=True), 'set interface breaking writes')
        cfg = config(root)
        enabled = cfg.get(INTERFACE_BREAKING_WRITES) is True
        if action == 'on' and not enabled:
            cfg[INTERFACE_BREAKING_WRITES] = True
        elif action == 'off' and INTERFACE_BREAKING_WRITES in cfg:
            del cfg[INTERFACE_BREAKING_WRITES]
        else:
            return {INTERFACE_BREAKING_WRITES: enabled, 'changed': False}
        atomic_private_write(marker, json.dumps(cfg))
        return {INTERFACE_BREAKING_WRITES: action == 'on', 'changed': True}

# ---------------------------------------------------------------------------
# Delivered code over HTTP (docs/design/DELIVERY_CODE_OVER_HTTP.md, kittrial-5bb.373):
# `delivery_roots` and `delivery_serve_max_bytes` in `deployment.private.json`.
#
#   delivery_roots           - list of absolute directory paths under which the
#                              HTTP service may open a recorded bundle path
#                              (default `()`, so a service that does not configure
#                              it refuses every bundle read with 410).
#   delivery_serve_max_bytes - maximum byte size of a served bundle (default
#                              268435456 = 256 MiB, hard cap 2 GiB).
#
# As with `review_workflow_writes`, a malformed value logs a warning (or appends
# to `warnings` when supplied) and falls back to the safe default rather than
# breaking unrelated endpoint or HTTP reads.
# ---------------------------------------------------------------------------
DELIVERY_SERVE_MAX_BYTES = 256 * 1024 * 1024
DELIVERY_SERVE_MAX_BYTES_CAP = 2 * 1024 ** 3


def _warn_deployment_setting(warnings, message):
    if warnings is not None:
        warnings.append('WARNING: ' + message)
    else:
        print('WARNING: ' + message, file=sys.stderr)


def _normalize_delivery_root_entry(item):
    """Normalize a non-root POSIX or Windows drive-letter absolute path for ``delivery_roots``."""
    if not isinstance(item, str) or '\x00' in item:
        return None, 'not_absolute'
    if item.startswith('/') and not item.startswith('//') and '\\' not in item:
        if item == '/':
            return None, 'root'
        normalized = posixpath.normpath(item)
        if not normalized.startswith('/') or normalized.startswith('//') or normalized == '/':
            return None, 'root'
        return normalized, None
    if len(item) >= 3 and item[0].isalpha() and item[1] == ':' and item[2] in ('/', '\\'):
        if len(item) >= 4 and item[3] in ('/', '\\'):
            return None, 'not_absolute'
        if len(item.rstrip('/\\')) <= 2:
            return None, 'root'
        normalized = ntpath.normpath(item)
        if not (len(normalized) > 3 and normalized[0].isalpha() and normalized[1:3] == ':\\'):
            return None, 'root'
        return normalized, None
    return None, 'not_absolute'


def delivery_roots(root, doc=None, warnings=None):
    """Configured bundle drop-root directories from `deployment.private.json` (`()` by default)."""
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return ()
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return ()
    value = doc.get('delivery_roots')
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        _warn_deployment_setting(
            warnings,
            'deployment delivery_roots is %r, not a list of absolute paths; reading it as empty' % (value,),
        )
        return ()
    roots = []
    for item in value:
        normalized, problem = _normalize_delivery_root_entry(item)
        if problem == 'not_absolute':
            _warn_deployment_setting(
                warnings,
                'deployment delivery_roots entry %r is not a non-root absolute path; reading delivery_roots as empty'
                % (item,),
            )
            return ()
        if problem == 'root':
            _warn_deployment_setting(
                warnings,
                'deployment delivery_roots entry %r resolves to root; reading delivery_roots as empty' % (item,),
            )
            return ()
        if normalized not in roots:
            roots.append(normalized)
    return tuple(roots)


def delivery_serve_max_bytes(root, doc=None, warnings=None):
    """Configured byte cap for served bundles from `deployment.private.json` (256 MiB default)."""
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return DELIVERY_SERVE_MAX_BYTES
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return DELIVERY_SERVE_MAX_BYTES
    value = doc.get('delivery_serve_max_bytes')
    if value is None:
        return DELIVERY_SERVE_MAX_BYTES
    if type(value) is int and 0 < value <= DELIVERY_SERVE_MAX_BYTES_CAP:
        return value
    _warn_deployment_setting(
        warnings,
        'deployment delivery_serve_max_bytes is %r, not a positive integer <= %d; reading it as %d'
        % (value, DELIVERY_SERVE_MAX_BYTES_CAP, DELIVERY_SERVE_MAX_BYTES),
    )
    return DELIVERY_SERVE_MAX_BYTES


def invites_enabled(root, doc=None, warnings=None):
    """The installation switch ``invites_enabled`` from `deployment.private.json` (kittrial-5bb.578).

    Absent or false means OFF, so an installation that sets nothing makes no invite links. A value that
    is neither true nor false is read as OFF with a warning naming it (bounded with ``audit_field``), as
    the coordinator rules read theirs. The web service reads it on every invite request, so turning it
    on or off needs no restart.
    """
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return False
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return False
    value = doc.get('invites_enabled')
    if value is None or value is False:
        return False
    if value is True:
        return True
    _warn_deployment_setting(
        warnings,
        'deployment invites_enabled is %s (%s), not the JSON value true or false; reading it as off (no invite links)'
        % (audit_field(json.dumps(value)), type(value).__name__),
    )
    return False


def agent_credential_extend_all(root, doc=None, warnings=None):
    """The installation switch ``agent_credential_extend_all`` from `deployment.private.json` (kittrial-5bb.630).

    When true, the Agents page offers "Extend all expiring" (one extend request per credential, through the existing
    owner-or-superuser route). Absent or false means OFF; a value that is neither true nor false is read as OFF with a
    warning naming it, as ``invites_enabled`` reads its own. Read on every paged agents list, so a change needs no
    restart. Its admin display and change audit come with kittrial-5bb.629.
    """
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return False
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return False
    value = doc.get('agent_credential_extend_all')
    if value is None or value is False:
        return False
    if value is True:
        return True
    _warn_deployment_setting(
        warnings,
        'deployment agent_credential_extend_all is %s (%s), not the JSON value true or false; reading it as off'
        % (audit_field(json.dumps(value)), type(value).__name__),
    )
    return False


def interview_links_enabled(root, doc=None, warnings=None):
    """The installation switch ``interview_links_enabled`` from `deployment.private.json` (kittrial-5bb.672).

    Its own switch, read as ``invites_enabled`` reads theirs, and separate from it on purpose: the two carry
    different risks, and an office may want only one. Absent or false means OFF, so an installation that sets
    nothing makes no interview links; while it is off every guest route and bind is refused, and listing and
    revoking stay open. A value that is neither true nor false is read as OFF with a warning naming it. The web
    service reads it on every interview request, so turning it on or off needs no restart.
    """
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return False
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return False
    value = doc.get('interview_links_enabled')
    if value is None or value is False:
        return False
    if value is True:
        return True
    _warn_deployment_setting(
        warnings,
        'deployment interview_links_enabled is %s (%s), not the JSON value true or false; '
        'reading it as off (no interview links)'
        % (audit_field(json.dumps(value)), type(value).__name__),
    )
    return False


def interview_rate_limits(root, doc=None, warnings=None):
    """Optional guest traffic limits from the runtime's private deployment settings."""
    import interview_links
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return {}
        doc = deployment_document(marker)
    value = doc.get('interview_rate_limits') if isinstance(doc, dict) else None
    try:
        interview_links.traffic_limits(value)
    except ValueError as error:
        _warn_deployment_setting(warnings, str(error) + ' Using the defaults.')
        return {}
    return value if value is not None else {}


def serving_repos(root, doc=None, warnings=None):
    """Configured per-project local bare/serving git repositories from ``deployment.private.json``."""
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return {}
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return {}
    value = doc.get('serving_repos')
    if value is None:
        return {}
    if not isinstance(value, dict):
        _warn_deployment_setting(
            warnings,
            'deployment serving_repos is %r, not a mapping of project -> absolute path; reading it as empty' % (value,),
        )
        return {}
    result = {}
    for pid, item in value.items():
        if not isinstance(pid, str) or not pid.strip():
            continue
        normalized, problem = _normalize_delivery_root_entry(item)
        if problem is not None:
            _warn_deployment_setting(
                warnings,
                'deployment serving_repos[%r] is %r (%s); skipping entry' % (pid, item, problem),
            )
            continue
        result[pid] = normalized
    return result


def serving_target_ref(root, doc=None, warnings=None):
    """Configured per-project target ref (default ``refs/heads/main``) from ``deployment.private.json``."""
    if doc is None:
        marker = Path(root) / 'deployment.private.json'
        if not marker.is_file():
            return {}
        doc = deployment_document(marker)
    if not isinstance(doc, dict):
        return {}
    value = doc.get('serving_target_ref')
    if value is None:
        return {}
    if not isinstance(value, dict):
        _warn_deployment_setting(
            warnings,
            'deployment serving_target_ref is %r, not a mapping of project -> ref; reading it as empty' % (value,),
        )
        return {}
    result = {}
    for pid, ref_val in value.items():
        if isinstance(pid, str) and pid.strip() and isinstance(ref_val, str) and ref_val.strip():
            result[pid] = ref_val.strip()
    return result


# ---------------------------------------------------------------------------
# Slices 6 and 7 of docs/COORDINATORS_PER_PROJECT_DESIGN.md (kittrial-5bb.197) and
# the decisions recorded on kittrial-5bb.106: three per-installation rules, each
# OFF until an installation turns it on.
#
#   lifecycle_authors    - who may record which lifecycle fact (part a)
#   independent_approval - nobody passes their own work, the self-approval half (part b)
#   coordinator_writes   - approval and the merge slot only for a listed actor (part c)
#
# Each is its own boolean in `deployment.private.json`; absent or false means OFF,
# so a fresh install and an installation that configures nothing behave exactly as
# before. `admin.py coordinator-rules` reads and flips them (operator allowlist,
# audited); `admin.py lifecycle-authors PROJECT` is the read-only preview of (a).
# The endpoint supplies the values to the write paths; `lifecycle.py` and
# `review_workflow.py` never read this file themselves.
# ---------------------------------------------------------------------------
COORDINATOR_RULE_KEYS=('lifecycle_authors','independent_approval','coordinator_writes')
COORDINATOR_RULES_AUDIT_KEY='coordinator_rules_audit'
#: The audit list keeps the last N flips, as `review-writes` and `bound-keys-only` bound theirs.
COORDINATOR_RULES_AUDIT_MAX=20
COORDINATOR_RULE_HELP={'lifecycle_authors':'record reviewed, integrated, deployed, live-verified, enabled, live and '
                                           'a release deploy only as a listed operator, and implemented, tested and '
                                           'the task scope only as the assignee or a listed operator',
                       'independent_approval':'refuse an approval from the contribution\'s author or the task\'s assignee',
                       'coordinator_writes':'allow only a listed actor of the project to approve a contribution or '
                                            'take the merge slot'}


def coordinator_rules(root,warnings=None):
    """The three slices 6/7 rules at once, read once; absent or false means OFF.

    A value that is neither true nor false is read as OFF with a warning, as
    `review_workflow_writes` is (kittrial-5bb.110 item 2): raising here would fail
    every review and every lifecycle write on the installation while the other
    readers kept answering. The warning NAMES the setting and shows the value ESCAPED
    and BOUNDED with `audit_field`, so a 200 kB hand-edited value cannot flood stderr
    on every request (kittrial-5bb.197 review request 01a12894, item 6). There is
    deliberately no `ORCHESTRA_*` fallback: these are deployment rules, not authority
    lists.
    """
    values={key:False for key in COORDINATOR_RULE_KEYS}
    marker=root/'deployment.private.json'
    if marker.is_file():
        document=deployment_document(marker)
        for key in COORDINATOR_RULE_KEYS:
            value=document.get(key)
            if isinstance(value,bool):values[key]=value
            elif value is not None:
                message=('WARNING: deployment %s is %s, not true or false; reading it as off (the rule refuses '
                         'nothing)'%(key,audit_field(value)))
                if warnings is not None:warnings.append(message)
                else:print(message,file=sys.stderr)
    return values


def coordinator_rule(root,key,warnings=None):
    """One of the three slices 6/7 rules by name."""
    if key not in COORDINATOR_RULE_KEYS:raise ValueError('Unknown coordinator rule %s'%key)
    return coordinator_rules(root,warnings)[key]


def coordinator_rules_audit(cfg):
    """``(entries, damage)`` for the coordinator-rules audit in a deployment document."""
    entries=cfg.get(COORDINATOR_RULES_AUDIT_KEY)
    if entries is None:return [],None
    if not isinstance(entries,list):return [],'not a list'
    kept=[]
    for position,entry in enumerate(entries):
        if (isinstance(entry,dict) and set(entry)=={'at','actor','rule','action','previous'}
                and all(isinstance(entry.get(key),str) for key in ('at','actor','rule','action'))
                and isinstance(entry.get('previous'),bool)):
            kept.append(entry)
            continue
        return kept,'entry %d is not a coordinator-rules audit entry'%(position+1)
    return kept,None


def coordinator_rules_audit_entry(entry):
    """One audit entry as ``status`` reports it: hand-editable strings bounded and escaped.

    The audit lives in `deployment.private.json`, which an operator (or a mistake) can
    edit by hand, so the entry is printed through `audit_field`: a 200 kB `actor` or a
    value carrying ESC must not flood or rewrite the operator's terminal
    (kittrial-5bb.197 review request 01a12894, item 6).
    """
    if not isinstance(entry,dict):return None
    return {'at':audit_field(entry.get('at')),'actor':audit_field(entry.get('actor')),
            'rule':audit_field(entry.get('rule')),'action':audit_field(entry.get('action')),
            'previous':entry.get('previous') if isinstance(entry.get('previous'),bool) else None}


def coordinator_rules_switch(root,action,rule,actor):
    """Read or flip one slices 6/7 rule, with its operator audit.

    Only an actor on the deployment operator allowlist may read or flip: the decision
    on kittrial-5bb.106 is an operator's. A flip holds `review_writes_lock` across the
    whole read-modify-write of `deployment.private.json`, as the other deployment
    switches do, so two simultaneous flips cannot lose each other. A flip that changes
    nothing writes nothing. `off` on a value that is not a bool is a REAL flip that
    writes false, not a no-op that leaves the bad value in the file
    (kittrial-5bb.197 review request 01a12894, item 6). A damaged audit is warned about
    and started afresh with the damaged value kept aside under a dated key, as the
    checkpoint switch does; `status` bounds every hand-edited audit field.
    """
    from recovery import identity
    marker=root/'deployment.private.json'
    if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
    actor=identity(actor,'Invalid actor identity')
    if actor not in operators(root,strict=True):
        raise ValueError('coordinator-rules requires an actor on the deployment operator allowlist')
    if action not in ('status','on','off'):raise ValueError('Invalid coordinator-rules action')
    if action=='status':
        audit,damage=coordinator_rules_audit(config(root))
        if damage is not None:
            print('WARNING: the coordinator-rules audit is damaged (%s); it reads as an empty history. The next '
                  'on/off keeps it aside in deployment.private.json under %s_damaged_<UTC stamp> and starts a '
                  'fresh list.'%(damage,COORDINATOR_RULES_AUDIT_KEY),file=sys.stderr)
        return dict(coordinator_rules=coordinator_rules(root),
                    audit=coordinator_rules_audit_entry(audit[-1]) if audit else None,
                    audit_records=len(audit),audit_readable=damage is None,changed=False,rule=rule)
    if rule not in COORDINATOR_RULE_KEYS:
        raise ValueError('coordinator-rules %s requires --rule with one of: %s'
                         %(action,', '.join(COORDINATOR_RULE_KEYS)))
    enabled=action=='on'
    with review_writes_lock(root):
        current=coordinator_rules(root)[rule]
        cfg=config(root)
        audit,damage=coordinator_rules_audit(cfg)
        # `off` must also be a real flip when the file holds a value that is not a bool:
        # reading it as off makes `on`==`off` a no-op that leaves the bad value and its
        # warning in place (the rule `bound-keys-only` follows, review item 6).
        stale_value=rule in cfg and not isinstance(cfg.get(rule),bool)
        if enabled==current and not (not enabled and stale_value):
            return dict(coordinator_rules=coordinator_rules(root),
                        audit=coordinator_rules_audit_entry(audit[-1]) if audit else None,
                        audit_records=len(audit),audit_readable=damage is None,changed=False,rule=rule)
        if damage is not None:
            kept='%s_damaged_%s'%(COORDINATOR_RULES_AUDIT_KEY,utc_stamp().replace(':','').replace('-',''))
            suffix=1
            while kept+('' if suffix==1 else '_%d'%suffix) in cfg:suffix+=1
            kept+=('' if suffix==1 else '_%d'%suffix)
            cfg[kept]=cfg.pop(COORDINATOR_RULES_AUDIT_KEY)
            print('WARNING: the coordinator-rules audit was damaged (%s); it is kept aside in '
                  'deployment.private.json as %s and this flip starts a fresh list.'%(damage,kept),file=sys.stderr)
        if enabled:cfg[rule]=True
        else:cfg.pop(rule,None)
        cfg[COORDINATOR_RULES_AUDIT_KEY]=(audit+[dict(actor=actor,at=utc_stamp(),rule=rule,action=action,
                                                      previous=current)])[-COORDINATOR_RULES_AUDIT_MAX:]
        atomic_private_write(marker,json.dumps(cfg))
    return dict(coordinator_rules=coordinator_rules(root),audit_records=min(len(audit)+1,COORDINATOR_RULES_AUDIT_MAX),
                audit_readable=True,changed=True,rule=rule)


def lifecycle_authors_command(root,project,limit=None):
    """``admin.py lifecycle-authors PROJECT``: the read-only preview of part (a).

    Writes nothing and reads the project's own export with the reader every other
    lifecycle read uses, so it can be run before `lifecycle_authors` is turned on
    (the decision on kittrial-5bb.106). It is a host command: the shell is already
    authority over the installation, so it takes no `--actor` and gates nothing.
    """
    import lifecycle
    if limit is None:limit=lifecycle.AUTHORS_REPORT_TASK_LIMIT
    if not isinstance(limit,int) or isinstance(limit,bool) or limit<0:raise ValueError('Invalid --limit')
    def run(argv):return run_bd(root,project,argv)
    run.lifecycle_project = project_dir(root, project)
    rows=lifecycle.read_event_rows(run)
    import sessions
    try:owners=sessions.owners(project_dir(root,project))
    except (ValueError,OSError):owners=None
    report=lifecycle.lifecycle_authors_report(rows,operators(root),owners=owners,limit=limit)
    report['project']=project
    report['setting']={'lifecycle_authors':coordinator_rule(root,'lifecycle_authors')}
    report['preview_scope']='host-lifecycle-authors-only'
    report['preview_note']=('allowed and would_be_refused preview only the host lifecycle_authors rule. '
                            'They do not judge live web coordinate authority or historical web integration marks; '
                            'use lifecycle-audit for recorded mark eligibility. The web route does not apply this host rule.')
    return report


def lifecycle_audit_command(root, project, limit=50, offset=0):
    """Host read-only audit of native attribution and standing approval evidence."""
    import lifecycle
    from lifecycle_voids import audit
    from review_workflow import operator_owners
    path = project_dir(root, project)
    def run(argv):
        return run_bd(root, project, argv)
    run.lifecycle_project = path
    rows=lifecycle.read_event_rows(run)
    from lifecycle_audit import load_assignment_history,HistoryReadError
    import native
    def read_history(identity,version_limit,byte_limit,timeout):
        command=[str(root/'bin/bd'),'--directory',str(path),'--sandbox','--readonly',
                 'history',identity,'--json','--limit',str(version_limit)]
        try:
            done,over=native.run_bounded(command,environment(root),byte_limit,timeout=timeout)
        except subprocess.TimeoutExpired:
            raise HistoryReadError('native-history-timeout') from None
        if over:raise HistoryReadError('native-history-byte-cap',byte_limit)
        if done.returncode:raise HistoryReadError('native-history-unavailable')
        return done.stdout
    history=load_assignment_history(rows,read_history)
    report = audit(rows, operators(root), operator_owners(path),limit=limit,offset=offset,
                   assignment_history=history,project=project)
    report['project'] = project
    return report


def lifecycle_void_generation_command(root, project):
    """Host read-only: the live native correction generation to compare with a backup.

    kittrial-5bb.274 item 5: the abandon rule tells the operator to compare the
    newest complete backup's manifest ``native_corrections_sha256`` with the live
    native correction generation before abandoning, and no command printed the
    live value. This prints it, and says where the manifest lives: the
    ``.lifecycle-voids-manifest.json`` entry inside
    ``backups/PROJECT.coordination.json``. It reads once and writes nothing.
    """
    import lifecycle_voids as voids
    rows = record_json.loads_rows(run_bd(root, project, ['export', '--all']))
    return dict(project=project,
                native_corrections_sha256=voids.native_generation(rows),
                native_correction_count=len(voids.native_correction_comments(rows)),
                manifest=voids.MANIFEST,
                backup_sidecar='backups/' + project + '.coordination.json',
                note='Compare native_corrections_sha256 with the manifest named above, which is the '
                     + voids.MANIFEST + ' entry inside backups/' + project + '.coordination.json.')


LIFECYCLE_VOID_WRITES_KEY = 'lifecycle_void_writes'
LIFECYCLE_VOID_AUDIT_KEY = 'lifecycle_void_writes_audit'
LIFECYCLE_VOID_AUDIT_MAX = 20


#: The installation switches that refuse a web write while off (kittrial-5bb.434): the name, the writes it
#: lets through, and the operator command that turns it on. Read by `installation_switches` for the web.
INSTALLATION_SWITCHES = (
    ('review_workflow_writes',
     'the newer review operations: withdraw, request-review, resolve-item, decline-review, an item severity and a '
     'request-changes summary',
     'admin.py review-writes on --actor OPERATOR'),
    ('checkpoint_provenance_writes',
     'checkpoints written with their retained provenance, so the directions given on a task can be resolved',
     'admin.py checkpoint-provenance-writes on --actor OPERATOR'),
    ('web_lifecycle_mark_writes',
     'the integration mark from the web: recording integrated as passed on a task',
     'admin.py web_lifecycle_mark_writes on --actor OPERATOR'),
)


def installation_switches(root):
    """Each web-write switch's name, state (`on`, `off` or `unreadable`), what it unlocks and the operator
    command (kittrial-5bb.434). The state is the one the writers themselves read, through their own readers;
    nothing here can change a switch, and no path, value or actor is returned."""
    from briefing import checkpoint_writes_enabled
    import contextlib
    import io
    readers = {'review_workflow_writes': lambda: review_workflow_writes(root, warnings=[]),
               'checkpoint_provenance_writes': lambda: checkpoint_writes_enabled(root),
               'web_lifecycle_mark_writes': lambda: web_lifecycle_mark_writes(root)}
    items = []
    for name, unlocks, command in INSTALLATION_SWITCHES:
        try:
            # A reader that warns on a malformed value prints to stderr; the state it returns is what counts.
            with contextlib.redirect_stderr(io.StringIO()):
                value = readers[name]()
            state = 'on' if value is True else 'off'
        except (ValueError, OSError):
            state = 'unreadable'
        items.append({'name': name, 'state': state, 'unlocks': unlocks, 'command': command})
    return items


def web_lifecycle_mark_writes(root):
    """Separate installation-only gate; no upgrade or VOID switch enables it."""
    value = config(root).get('web_lifecycle_mark_writes', False)
    if type(value) is not bool:
        raise ValueError('web_lifecycle_mark_writes must be true or false; operator repairs the setting')
    return value


def web_lifecycle_mark_switch(root, action, actor):
    """Operator-only audited gate, independent of the three rules and VOID gate."""
    from recovery import identity
    from review_workflow import _recorded_at
    identity(actor, 'Invalid actor identity')
    if action not in ('status', 'on', 'off'):
        raise ValueError('Invalid web_lifecycle_mark_writes action')
    if not (root / 'deployment.private.json').is_file():
        raise ValueError('Deployment is not installed; run install first')
    key = 'web_lifecycle_mark_writes'
    audit_key = key + '_audit'
    with deployment_config_lock(root):
        if actor not in operators(root, strict=True):
            raise ValueError('web_lifecycle_mark_writes requires a listed deployment operator')
        cfg = config(root)
        entries = cfg.get(audit_key, [])
        if not isinstance(entries, list) or len(entries) > 20:
            raise ValueError('Web lifecycle mark switch audit needs operator reconciliation')
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != {'at', 'actor', 'previous', 'enabled'}
                    or type(entry['previous']) is not bool or type(entry['enabled']) is not bool
                    or _recorded_at(entry['at']) is None):
                raise ValueError('Web lifecycle mark switch audit needs operator reconciliation')
            identity(entry['actor'], 'Invalid web lifecycle mark switch audit actor')
        raw = cfg.get(key, False)
        damaged = type(raw) is not bool
        current = raw if not damaged else None
        if action == 'on' and damaged:
            raise ValueError('Repair web_lifecycle_mark_writes with off before enabling it')
        changed = action != 'status' and (damaged or current != (action == 'on'))
        if changed:
            if damaged:cfg[key + '_damaged_' + utc_stamp()] = raw
            entries = (entries + [dict(at=utc_stamp(), actor=actor,
                                      previous=raw if not damaged else False, enabled=action == 'on')])[-20:]
            cfg[key] = action == 'on'
            cfg[audit_key] = entries
            atomic_private_write(root / 'deployment.private.json', json.dumps(cfg))
            current = action == 'on'
        last = entries[-1] if entries else None
        return dict(web_lifecycle_mark_writes=current, changed=changed, audit_history=entries,
                    audit_records=len(entries),
                    audit_agrees=last['enabled'] == current if last and current is not None else None,
                    enable_requirement='Install the mark reader and complete backup/restore support on every installation '
                                       'before enabling writes. Older kits ignore marks; take a new-kit backup before downgrade.')


def lifecycle_void_writes(root):
    """Installation-only writer gate: absence is OFF; damaged values refuse writes."""
    value = config(root).get(LIFECYCLE_VOID_WRITES_KEY, False)
    if type(value) is not bool:
        raise ValueError('lifecycle_void_writes must be true or false; operator repairs the setting')
    return value


def lifecycle_void_audit(cfg):
    entries = cfg.get(LIFECYCLE_VOID_AUDIT_KEY, [])
    if not isinstance(entries, list) or len(entries) > LIFECYCLE_VOID_AUDIT_MAX:
        raise ValueError('Lifecycle VOID switch audit is damaged; operator reconciliation required')
    from recovery import identity
    from review_workflow import _recorded_at
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {'at', 'actor', 'previous', 'enabled'}
                or type(entry['previous']) is not bool or type(entry['enabled']) is not bool
                or _recorded_at(entry['at']) is None):
            raise ValueError('Lifecycle VOID switch audit is damaged; operator reconciliation required')
        identity(entry['actor'], 'Invalid lifecycle VOID audit actor')
    return entries


def lifecycle_void_switch(root, action, actor):
    """Same atomic deployment-config lock as other flags; no implicit upgrade enable."""
    from recovery import identity
    identity(actor, 'Invalid actor identity')
    if action not in ('status', 'on', 'off'):
        raise ValueError('Invalid lifecycle_void_writes action')
    if not (root / 'deployment.private.json').is_file():
        raise ValueError('Deployment is not installed; run install first')
    with deployment_config_lock(root):
        # Authority is read AFTER acquiring the lock, so a concurrent revocation
        # cannot be lost between the allowlist check and the setting write.
        if actor not in operators(root, strict=True):
            raise ValueError('lifecycle_void_writes requires a listed deployment operator')
        cfg = config(root)
        audit = lifecycle_void_audit(cfg)
        raw = cfg.get(LIFECYCLE_VOID_WRITES_KEY, False)
        damaged = type(raw) is not bool
        current = raw if not damaged else None
        changed = action != 'status' and (damaged or current != (action == 'on'))
        if action == 'on' and damaged:
            raise ValueError('Repair lifecycle_void_writes with off before enabling it')
        if changed:
            # Preserve the damaged setting in the same atomic document. An
            # operator can repair it with OFF without manufacturing a prior bool.
            if damaged:
                cfg[LIFECYCLE_VOID_WRITES_KEY + '_damaged_' + utc_stamp()] = raw
            audit = (audit + [dict(at=utc_stamp(), actor=actor,
                                  previous=raw if not damaged else False,
                                  enabled=action == 'on')])[-LIFECYCLE_VOID_AUDIT_MAX:]
            cfg[LIFECYCLE_VOID_WRITES_KEY] = action == 'on'
            cfg[LIFECYCLE_VOID_AUDIT_KEY] = audit
            atomic_private_write(root / 'deployment.private.json', json.dumps(cfg))
            current = action == 'on'
        last = audit[-1] if audit else None
        return dict(lifecycle_void_writes=current, changed=changed,
                    audit_history=audit, audit_records=len(audit),
                    audit_agrees=(last['enabled'] == current) if last and current is not None else None,
                    audit_note='damaged setting' if damaged and not changed else
                               ('no entry' if last is None else 'agrees' if last['enabled'] == current else 'stale'),
                    enable_requirement='Install VOID reader, backup and restore support on every installation '
                                       'before enabling writes. Older kits ignore these corrections.')


def lifecycle_correction_command(root, project, operation, target, actor, reason, evidence,
                                 operation_id=None):
    """Host-only VOID/retraction of one exact event, without changing native facts."""
    import fcntl
    import lifecycle_voids as voids
    from recovery import identity
    from review_workflow import operator_owners, listed_operator_actor
    identity(actor, 'Invalid actor identity')
    key = operation_id or ('lifecycle-' + secrets.token_hex(16))
    voids._identity(key, 'operation identity')
    voids._text(reason, 'reason', 1000)
    if operation not in ('void', 'retract'):
        raise ValueError('Invalid lifecycle correction operation')
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 20:
        raise ValueError('Evidence needs one to twenty nonblank pointers')
    for pointer in evidence:
        voids._text(pointer, 'evidence')
    path = project_dir(root, project)
    if not (path / '.beads/metadata.json').is_file():
        raise ValueError('Unknown/uninitialized project')
    if (path / '.coordination.lock').is_symlink():
        raise ValueError('Coordination lock must not be a symlink')
    # c7 / o-s1: ONE canonical lock order across all admin writers: project lock FIRST, deployment lock SECOND.
    with _project_coordination_lock(path, project=project), deployment_config_lock(root):
        authority = operators(root, strict=True)
        owners = operator_owners(path)
        if not listed_operator_actor(actor, authority, owners):
            raise ValueError('Lifecycle correction requires a currently listed operator or its bound actor')
        enabled = lifecycle_void_writes(root)
        if not enabled:
            raise ValueError('lifecycle_void_writes is off; nothing was changed')
        def run(argv):
            return run_bd(root, project, ['--actor', actor, *argv])
        rows = record_json.loads_rows(run(['export', '--all']))
        target_void = None
        if operation == 'retract':
            journal = voids.read_journal(path)
            if journal['invalid']:
                raise ValueError('Lifecycle VOID journal is damaged; operator reconciliation required')
            entry = journal['entries'].get(target)
            if entry is None or entry['payload']['operation'] != 'void':
                raise ValueError('Retraction names an existing host VOID operation identity')
            binding = entry['payload']['binding']
            target_void = target
        else:
            candidates = [row for row in rows if row.get('id') == target]
            if len(candidates) != 1:
                raise ValueError('Lifecycle correction event is missing or ambiguous')
            binding = voids.event_binding(candidates[0])
        payload = dict(schema_version=1, operation=operation, operation_id=key, actor=actor,
                       reason=reason, evidence=evidence, binding=binding, target_void=target_void)
        return voids.apply(rows, actor, payload, run, path, authority, owners, enabled)


def lifecycle_abandon_command(root, project, comment_id, actor, reason, evidence,
                              operation_id=None):
    """Host-only closing of one incomplete correction, without its original words.

    The operator names the native correction comment the audit lists as
    incomplete; the kit reads that comment's retained payload for the exact
    binding and abandoned operation id, so the reason, evidence and key do not
    have to be reproduced. kittrial-5bb.274 item 1: the abandonment writes its OWN
    native comment through the same guarded native write as a void (the proof, by
    the abandoning actor) and then the host record BESIDE the family, so a family
    that holds an abandonment stays readable by the released F0 kit. The abandoned
    comment itself is never changed or deleted and the audit lists it as
    ``abandoned``. Any listed operator or its bound actor may abandon; the author
    of the cut need not still be listed, because the proof is the abandonment's own
    comment. A comment that already has a host entry is refused (an issued void is
    never abandoned). Before the write the command prints the rule that an
    abandonment also closes a void whose entry was LOST, so the operator rules that
    out first (kittrial-5bb.271 item 3). An abandonment is final: apply() refuses
    the exact retry of the abandoned operation, and a fresh void under a new key is
    the way to void the event - unless an older kit already re-opened it on a
    rollback, where the void in effect wins and the abandonment reads superseded.
    """
    import fcntl
    import lifecycle_voids as voids
    from recovery import identity
    from review_workflow import operator_owners, listed_operator_actor
    identity(actor, 'Invalid actor identity')
    voids._identity(str(comment_id), 'native correction comment identity')
    key = operation_id or ('lifecycle-abandon-' + secrets.token_hex(16))
    voids._identity(key, 'operation identity')
    voids._text(reason, 'reason', 1000)
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 20:
        raise ValueError('Evidence needs one to twenty nonblank pointers')
    for pointer in evidence:
        voids._text(pointer, 'evidence')
    path = project_dir(root, project)
    if not (path / '.beads/metadata.json').is_file():
        raise ValueError('Unknown/uninitialized project')
    if (path / '.coordination.lock').is_symlink():
        raise ValueError('Coordination lock must not be a symlink')
    # c7 / o-s1: ONE canonical lock order across all admin writers: project lock FIRST, deployment lock SECOND.
    with _project_coordination_lock(path, project=project), deployment_config_lock(root):
        authority = operators(root, strict=True)
        owners = operator_owners(path)
        if not listed_operator_actor(actor, authority, owners):
            raise ValueError('Lifecycle abandonment requires a currently listed operator or its bound actor')
        enabled = lifecycle_void_writes(root)
        if not enabled:
            raise ValueError('lifecycle_void_writes is off; nothing was changed')
        def run(argv):
            return run_bd(root, project, ['--actor', actor, *argv])
        rows = record_json.loads_rows(run(['export', '--all']))
        target = voids.incomplete_correction(rows, comment_id)
        if target is None:
            raise ValueError('Lifecycle abandonment target is missing or its correction payload is unreadable')
        payload = dict(schema_version=1, operation='abandon', operation_id=key, actor=actor,
                       reason=reason, evidence=evidence, binding=target['binding'],
                       target_void=target['target_void'])
        # kittrial-5bb.274 item 3: say it before the write, every time, on stderr
        # so the command's stdout stays exactly one JSON document (also when the
        # abandonment is then refused).
        print(voids.ABANDON_LOST_ENTRY_RULE, file=sys.stderr)
        return voids.abandon(rows, actor, payload, run, path, authority, owners, enabled,
                             comment_id=comment_id)


#: The key of the installation setting that accepts bound keys only, and the key of its short
#: operator audit list, in the same deployment.private.json (kittrial-5bb.196, slice 4 of
#: docs/COORDINATORS_PER_PROJECT_DESIGN.md).
BOUND_KEYS_ONLY_KEY='bound_keys_only'
BOUND_KEYS_ONLY_AUDIT_KEY='bound_keys_only_audit'
#: The most of `deployment.private.json` the bound-keys-only reader reads, the same bound the
#: forced command uses (kittrial-5bb.196 review, item 4a). The file is the operator's, but every
#: connection reads it, so a huge one must not be read whole.
BOUND_KEYS_ONLY_MAX_BYTES=1024*1024
#: The audit list keeps the last N flips, as `review-writes` keeps `REVIEW_WRITES_AUDIT_MAX`
#: (kittrial-5bb.196 review, item 4b): an unbounded list grew to 101 KB after 1,001 flips and
#: `status` printed all of it. `status` reports the cap.
BOUND_KEYS_ONLY_AUDIT_MAX=20
#: The most line numbers the preview (`would_be_refused`) NAMES, so a hand-written
#: authorized_keys with thousands of unbound lines cannot flood the operator's terminal
#: (kittrial-5bb.196 review, item 5): the report says how many more there are.
WOULD_BE_REFUSED_NAMED_MAX=20
#: The most of an authorized_keys file the listing reads (kittrial-5bb.196 review, item 5).
#: The file is the account's, but it is read on every `status`/`on`; a huge one must not be
#: read whole, and the report says when the tail was not inspected.
AUTHORIZED_KEYS_MAX_BYTES=1024*1024
#: The most command= text a key line may carry and still be judged (kittrial-5bb.265 r2), in
#: characters: a longer command is group two at the length alone, before any token work,
#: because Python 3.10's shlex is quadratic in one long word. There is NO bound - in this kit
#: or in the wrapper - on how many --project flags a line may carry, so a line the kit printed
#: with very many projects goes past this bound and reads as `over-long`: this listing did not
#: read its tokens, while the wrapper still serves the line as printed (kittrial-5bb.269 item 6).
AUTHORIZED_KEY_COMMAND_MAX=8192
#: The most of one audit field (`actor`, `at`) a warning prints (kittrial-5bb.196 review,
#: item 6): a hand-edited entry must not put escape sequences or 200 kB on the terminal.
AUDIT_FIELD_MAX=80

def bound_keys_only(root, warnings=None):
    """The per-installation setting that accepts bound keys only (kittrial-5bb.196, slice 4).

    `deployment.private.json`'s `bound_keys_only` is the single source. Absent or false means
    OFF, so a fresh install, an installation that never turned it on and one that turned it
    back off read identically. A value that is neither true nor false is read as OFF with a
    warning, for the reason `review_workflow_writes` does it (kittrial-5bb.110 item 2): raising
    would fail `work` and `brief` for every actor of the installation. A file that cannot be
    read as the deployment configuration raises :class:`ConfigurationUnreadable`, as it does
    for every other reader of that file.

    A path that is there but is not a regular file - a directory, a fifo, a symlink loop, a
    symlink to a non-regular file - or that cannot be stat'd also raises, so `setup-status` says
    UNKNOWN with its reason instead of reading OFF while the forced command refuses every key
    (kittrial-5bb.196 review, item 2c). A missing file (or a dangling symlink) stays OFF, which
    is what the wrapper reads too. The reader reads at most `BOUND_KEYS_ONLY_MAX_BYTES` and
    refuses a larger file (item 4a).

    The setting is ENFORCED by `ssh_forced_command.py`: with it on, the forced command of an
    authorized_keys line refuses a line that names no project or no principal. The wrapper
    cannot import this module (it must start on any interpreter the account has) and has its
    own reader of the same key; tests/test_bound_keys_only.py pins the two together.
    """
    enabled=False
    marker=root/'deployment.private.json'
    try:
        info=os.stat(str(marker))
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ConfigurationUnreadable('Deployment configuration %s cannot be read: %s'
                                      %(marker,error.strerror or error)) from None
    if not stat.S_ISREG(info.st_mode):
        raise ConfigurationUnreadable('Deployment configuration %s is not a regular file'%marker)
    if info.st_size>BOUND_KEYS_ONLY_MAX_BYTES:
        raise ConfigurationUnreadable('Deployment configuration %s is larger than the %d bytes the '
                                      'bound-keys-only setting reads'
                                      %(marker,BOUND_KEYS_ONLY_MAX_BYTES))
    try:
        document=deployment_document(marker)
    except RecursionError:
        raise ConfigurationUnreadable('Deployment configuration %s nests too deeply to read'%marker) from None
    value=document.get(BOUND_KEYS_ONLY_KEY)
    if isinstance(value,bool):
        enabled=value
    elif value is not None:
        message=('deployment %s is %r, not true or false; reading it as off (the forced command '
                 'does NOT refuse a line without a project or a principal)'
                 %(BOUND_KEYS_ONLY_KEY,value))
        if warnings is not None:
            warnings.append('WARNING: '+message)
        else:
            print('WARNING: '+message,file=sys.stderr)
    return enabled

#: What `setup-status` says about that setting (kittrial-5bb.196). The setting belongs to the
#: installation, so every project reports the same words, and the sentence is what an operator
#: needs to know before turning it on or after reading that it is on. The plainest statement of
#: what the setting cannot do (a line printed before this kit) is in docs/OPERATIONS.md.
BOUND_KEYS_ONLY_DETAIL_ON=('This installation accepts bound keys only: the forced command refuses an '
    'authorized_keys line that names no project or no principal. It does nothing about a line printed before '
    'this kit, which runs the release it names and does not know the setting: clean authorized_keys by hand, '
    'and `admin.py authorized-keys-list` flags the lines to look at.')
BOUND_KEYS_ONLY_DETAIL_OFF=('This installation accepts a line that names no project or no principal as before '
    '(the setting is off). Once every line is bound, `admin.py bound-keys-only on --actor OPERATOR` turns it '
    'on and the forced command then refuses such a line; a line printed before this kit keeps running the '
    'release it names and is not refused by it.')
BOUND_KEYS_ONLY_DETAIL_UNKNOWN=('The installation setting for bound keys only could not be read; an operator '
    'must look at deployment.private.json on the server.')

#: What `setup-status` says about the three coordinator rules (kittrial-5bb.197, review request
#: 01a12894 item 6), in the same shape as the bound-keys-only block. The rules are per
#: installation, so every project reports the same words.
COORDINATOR_RULES_DETAIL_ON=('This installation enforces the coordinator rules (%s). An operator turns one off '
    'with `admin.py coordinator-rules off --rule NAME --actor OPERATOR`.')
COORDINATOR_RULES_DETAIL_OFF=('This installation enforces none of the coordinator rules (all three are off, the '
    'default). An operator turns one on with `admin.py coordinator-rules on --rule NAME --actor OPERATOR`; read '
    '`admin.py lifecycle-authors PROJECT` before turning lifecycle_authors on.')
COORDINATOR_RULES_DETAIL_UNKNOWN=('The installation settings for the coordinator rules could not be read; an '
    'operator must look at deployment.private.json on the server.')

#: The key of the checkpoint switch's audit list inside deployment.private.json, and the
#: prefix a damaged value is kept aside under (kittrial-5bb.131).
CHECKPOINT_AUDIT_KEY='checkpoint_provenance_audit'

#: The fields of one audit entry, exactly as every kit since kittrial-5bb.1 writes them.
CHECKPOINT_AUDIT_FIELDS=frozenset({'actor','at','action','previous','enabled'})

def checkpoint_audit_entry(item):
    """Whether one audit entry has the shape ``checkpoint-provenance-writes`` writes."""
    return (isinstance(item,dict) and set(item)==CHECKPOINT_AUDIT_FIELDS
            and isinstance(item['actor'],str) and isinstance(item['at'],str)
            and item['action'] in ('on','off') and isinstance(item['previous'],bool)
            and isinstance(item['enabled'],bool))

def checkpoint_provenance_audit(cfg):
    """``(entries, damage)`` for the checkpoint switch audit in a deployment config.

    A list of entries of the written shape reads as the history; anything else is
    ``([], reason)``: not a list (kittrial-5bb.131), or an entry that is not a record of
    exactly the fields the switch writes (kittrial-5bb.136; a list of arbitrary objects
    used to count as a readable history). The reason names what is there, never its
    content."""
    value=cfg.get(CHECKPOINT_AUDIT_KEY,[])
    if not isinstance(value,list):
        return [],'%s is a %s, not a list of records'%(CHECKPOINT_AUDIT_KEY,type(value).__name__)
    for index,item in enumerate(value):
        if not checkpoint_audit_entry(item):
            return [],'entry %d of %s is not a record of the shape the switch writes'%(index,CHECKPOINT_AUDIT_KEY)
    return value,None

def checkpoint_provenance_switch(root,action,actor):
    """Read or flip ``checkpoint_provenance_writes`` with its operator audit.

    A flip holds the deployment switch lock (``review_writes_lock``) across the whole
    read-modify-write of deployment.private.json, as ``review-writes`` does: without it
    two simultaneous flips each rewrote the file from the same read and one audit entry
    was lost (kittrial-5bb.131: 18 of 24 recorded). The one lock serialises both switches,
    which rewrite the same file.

    A damaged audit (``checkpoint_provenance_audit`` not a list of records, a hand edit)
    no longer blocks the switch. ``status`` reads it as an empty history and warns; the
    next flip keeps the damaged value aside in the same file under
    ``checkpoint_provenance_audit_damaged_<UTC stamp>`` and starts a fresh list, as
    ``review-writes`` keeps a damaged audit file aside under a dated name. Warnings go to
    stderr; the result says whether the audit read."""
    from briefing import checkpoint_writes_enabled
    from recovery import identity
    marker=root/'deployment.private.json'
    if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
    actor=identity(actor,'Invalid actor identity')
    if actor not in operators(root,strict=True):
        raise ValueError('checkpoint-provenance-writes requires an actor on the deployment operator allowlist')
    if action not in ('status','on','off'):raise ValueError('Invalid checkpoint provenance switch action')
    if action=='status':
        current=checkpoint_writes_enabled(root)
        audit,damage=checkpoint_provenance_audit(config(root))
        if damage is not None:
            print('WARNING: the checkpoint provenance switch audit is damaged (%s); it reads as an empty history. '
                  'The next on/off keeps it aside in deployment.private.json under %s_damaged_<UTC stamp> and '
                  'starts a fresh list.'%(damage,CHECKPOINT_AUDIT_KEY),file=sys.stderr)
        return dict(checkpoint_provenance_writes=current,audit_records=len(audit),audit_readable=damage is None)
    enabled=action=='on'
    with review_writes_lock(root):
        current=checkpoint_writes_enabled(root)
        cfg=config(root)
        audit,damage=checkpoint_provenance_audit(cfg)
        if enabled==current:
            # A flip that changes nothing writes nothing, as `review-writes` does
            # (kittrial-5bb.136): the history records changes, and a repeated `on` cannot
            # rewrite the file or set a damaged audit aside.
            return dict(checkpoint_provenance_writes=current,audit_records=len(audit),
                        audit_readable=damage is None,changed=False)
        if damage is not None:
            kept='%s_damaged_%s'%(CHECKPOINT_AUDIT_KEY,utc_stamp().replace(':','').replace('-',''))
            suffix=1
            while kept+('' if suffix==1 else '_%d'%suffix) in cfg:suffix+=1
            kept+=('' if suffix==1 else '_%d'%suffix)
            cfg[kept]=cfg.pop(CHECKPOINT_AUDIT_KEY)
            print('WARNING: the checkpoint provenance switch audit was damaged (%s); it is kept aside in '
                  'deployment.private.json as %s and this flip starts a fresh list.'%(damage,kept),file=sys.stderr)
        if enabled:cfg['checkpoint_provenance_writes']=True
        else:cfg.pop('checkpoint_provenance_writes',None)
        cfg[CHECKPOINT_AUDIT_KEY]=audit+[dict(actor=actor,at=utc_stamp(),action=action,
                                              previous=current,enabled=enabled)]
        atomic_private_write(marker,json.dumps(cfg))
    if not enabled:
        print('Warning: existing provenance tasks refuse new legacy checkpoints; disabling does not make their history readable by older kits.',file=sys.stderr)
    return dict(checkpoint_provenance_writes=enabled,audit_records=len(audit)+1,audit_readable=True,changed=True)

#: Audit record of the switch flips, beside deployment.private.json. It is
#: deployment-level (there is one switch per installation, not per project), so it
#: is not part of any project's coordination backup. `review-writes` writes it under
#: ``REVIEW_WRITES_LOCK`` so a flip records the value it replaced.
REVIEW_WRITES_AUDIT = 'review-writes.audit.json'
REVIEW_WRITES_LOCK = '.review-writes.lock'
#: The append-only audit history's schema. Version 1 was the single-record form an
#: earlier kit wrote; it is still READ as its one entry so an upgrade keeps the record.
REVIEW_WRITES_AUDIT_SCHEMA = 2
#: How many flips the short history keeps. The audit exists to answer "who turned it
#: on, when, and who turned it off", not to be an unbounded log.
REVIEW_WRITES_AUDIT_MAX = 20


def _review_writes_entry(record):
    """Whether one audit entry is the shape `review-writes` writes."""
    return (isinstance(record,dict) and record.get('schema_version')==1
            and isinstance(record.get('review_workflow_writes'),bool)
            and isinstance(record.get('set_by'),str) and isinstance(record.get('set_at'),str)
            and isinstance(record.get('previous'),bool))


def _review_writes_history(record):
    """``(entries, damage)`` for a decoded audit file; ``damage`` is None when it reads.

    One place decides what a readable audit history is, so the reader and the flip that
    keeps a DAMAGED file aside cannot disagree (kittrial-5bb.110 item 3 P3). ``not JSON``
    never reaches here: the caller reports the parse failure itself.
    """
    if not isinstance(record,dict):
        return [],'not a JSON object'
    if record.get('schema_version')==1:
        return ([record],None) if _review_writes_entry(record) else ([],'malformed entry')
    if record.get('schema_version')!=REVIEW_WRITES_AUDIT_SCHEMA:
        return [],'schema %r is not 1 or %d'%(record.get('schema_version'),REVIEW_WRITES_AUDIT_SCHEMA)
    entries=record.get('entries')
    if not isinstance(entries,list):
        return [],'entries is not a list'
    kept=[entry for entry in entries if _review_writes_entry(entry)]
    if len(kept)!=len(entries):
        return kept,'malformed entr%s'%('y' if len(entries)-len(kept)==1 else 'ies')
    return kept,None


def _read_review_writes_audit(root):
    """``(entries, damage)`` for the audit file; ``(None, None)`` when it is absent.

    The ONE place the audit file is parsed, so the reader, the damage report and the flip
    that keeps a damaged file aside cannot disagree (kittrial-5bb.110 item 3 P3).
    ``damage`` is None when the file is absent or reads cleanly.
    """
    path=root/REVIEW_WRITES_AUDIT
    if not path.is_file():
        return None,None
    try:
        record=record_json.loads(read_regular_text(path))
    except (OSError,UnicodeError,ValueError):
        return [],'unreadable or not valid JSON'
    return _review_writes_history(record)


def _review_writes_audit_damage(root):
    """Why the audit file is not a readable history, or None when it is absent/readable."""
    return _read_review_writes_audit(root)[1]


def keep_damaged_review_writes_audit(root,stamp=None):
    """Rename a DAMAGED audit file aside under a dated name; None when it reads cleanly.

    The next flip REPLACES the history with a fresh readable one, so a file this kit
    cannot read used to be destroyed silently and `status` then reported
    ``audit_agrees: true`` beside an empty history (kittrial-5bb.110 item 3 P3). The
    damaged bytes are kept beside the deployment file instead, under
    ``review-writes.audit.json.damaged-<UTC date-time>`` (``.N`` on collision), and the
    caller says so. Returns the path kept aside.
    """
    if _review_writes_audit_damage(root) is None:
        return None
    from datetime import datetime,timezone
    path=root/REVIEW_WRITES_AUDIT
    stamp=stamp or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    aside=root/('%s.damaged-%s'%(REVIEW_WRITES_AUDIT,stamp))
    number=1
    while aside.exists():
        aside=root/('%s.damaged-%s.%d'%(REVIEW_WRITES_AUDIT,stamp,number));number+=1
    os.replace(path,aside)
    return aside


def review_writes_audit(root,warnings=None):
    """The switch-flip history this kit recorded, oldest first; ``[]`` when unreadable.

    A SHORT APPEND-ONLY HISTORY, not the last flip (kittrial-5bb.110 item 3): after one
    operator turns the switch on and another turns it off, both entries stay, each naming
    WHO, WHEN and the value replaced, so the audit says how the switch got where it is.
    Schema 2 is ``{schema_version, entries: [...]}``, bounded to the last
    ``REVIEW_WRITES_AUDIT_MAX`` flips. The pre-history schema-1 single-record form an
    older kit wrote is read as its one entry.

    Read through ``record_json.loads``: a deeply nested file raises ``NestingError`` (a
    ``ValueError``) instead of ``RecursionError``, so `review-writes status` can never
    die with a traceback. A file that exists but is not a readable history -- not JSON, a
    list, schema 3, malformed entries -- is reported in `warnings` and the entries that
    ARE readable are returned, rather than silently reading as "no history"
    (kittrial-5bb.110 item 3 P3).
    """
    entries,damage = _read_review_writes_audit(root)
    if entries is None:
        return []
    if damage is not None and warnings is not None:
        warnings.append('WARNING: the review-writes audit file %s is damaged (%s); the switch history '
                        'shown is incomplete, and the next flip keeps the file aside under a dated name '
                        'before writing a fresh history' % (root/REVIEW_WRITES_AUDIT,damage))
    return entries


def write_review_writes_audit(root, enabled, actor, previous, entries=None):
    """APPEND who flipped ``review_workflow_writes``, when, and the value replaced.

    The history passed in (`entries`, oldest first) plus the new entry is written as one
    atomic 0600 record, trimmed to the last ``REVIEW_WRITES_AUDIT_MAX`` flips. The caller
    holds ``REVIEW_WRITES_LOCK`` for the whole read-modify-write so two concurrent flips
    cannot lose one another (kittrial-5bb.110 item 3).
    """
    from datetime import datetime,timezone
    entry = {'schema_version':1,'review_workflow_writes':bool(enabled),'set_by':actor,
             'set_at':datetime.now(timezone.utc).isoformat(),'previous':bool(previous)}
    history = [item for item in (entries or []) if _review_writes_entry(item)]
    history.append(entry)
    history = history[-REVIEW_WRITES_AUDIT_MAX:]
    atomic_private_write(root/REVIEW_WRITES_AUDIT,
                         json.dumps({'schema_version':REVIEW_WRITES_AUDIT_SCHEMA,
                                     'entries':history}))
    return entry


#: How long a change to deployment.private.json waits for another one to finish before it
#: refuses (kittrial-5bb.136). The lock's own changes take milliseconds, but an
#: ``adopt-actor`` run holds it across its checks and two writes and its own bounded wait
#: for the project's coordination lock (kittrial-5bb.218, N1 of the .223 review), so a
#: holder keeping it much past that ceiling is stuck; refusing says so instead of hanging
#: the command for good.
DEPLOYMENT_LOCK_WAIT_SECONDS = 10
DEPLOYMENT_LOCK_POLL_SECONDS = 0.05


def deployment_lock_is_held(root):
    """Whether some holder - this process or another - currently holds the deployment lock.

    The runtime probe behind the lock-discipline test of ``adopt-actor``
    (kittrial-5bb.218, N2 of the .223 review): a non-blocking exclusive ``flock`` on a
    SEPARATE open of the lock file fails exactly while a holder keeps it, and ``flock``
    conflicts between two opens of the same process too, so the probe works while the
    tested command runs. ``None`` where ``fcntl`` is unavailable (there is no lock to
    see); it never waits and it never acquires for longer than the probe itself.
    """
    try:
        import fcntl
    except ImportError:
        return None
    if not hasattr(fcntl,'LOCK_NB'):
        return None
    handle=(root/REVIEW_WRITES_LOCK).open('a')
    try:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle,fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


class DeploymentLockBusy(ValueError):
    """``deployment_config_lock`` gave up on a lock another change still holds; nothing was changed."""


@contextmanager
def deployment_config_lock(root):
    """Serialise one read-modify-write of deployment.private.json with an exclusive flock.

    EVERY writer of that file takes it: both deployment switches (``review-writes``,
    ``checkpoint-provenance-writes``), ``operators add|remove``, ``verifiers add|remove``,
    ``project-creations --set-server-limit`` (``project_creation.set_server_limit``) and
    the restore merges of operators and verifiers (kittrial-5bb.136). ``adopt-actor``
    takes it too (kittrial-5bb.223, finding 1) - not for that file, but so two adoptions
    of one operator-listed name serialize - and its hold is bounded: its existence check
    (a ``bd export`` with no timeout) runs BEFORE the lock, and its wait for the project's
    coordination lock has the same ceiling this lock has (kittrial-5bb.218, N1 of the
    .223 review). Each re-reads the
    file under the lock, so no change is lost to another made at the same instant. The
    file keeps the name ``.review-writes.lock`` (REVIEW_WRITES_LOCK), so a flip on an older
    kit still excludes a change here.

    A holder that does not finish within ``DEPLOYMENT_LOCK_WAIT_SECONDS`` makes the change
    refuse with nothing changed, rather than wait for good; reads never take the lock, and
    a killed holder releases it with its process. Once it is held, temporary copies an
    interrupted write left beside the file are removed (``remove_private_write_leftovers``).
    POSIX-only, like every other
    coordination lock in the kit: on a host without ``fcntl`` the atomic file writes still
    stand. The lock file holds no state and is never backed up.
    """
    handle=(root/REVIEW_WRITES_LOCK).open('a')
    try:
        try:
            import fcntl
        except ImportError:
            fcntl=None
        if fcntl is not None and not hasattr(fcntl,'LOCK_NB'):
            fcntl.flock(handle,fcntl.LOCK_EX)   # a platform without non-blocking flock waits
        elif fcntl is not None:
            deadline=time.monotonic()+DEPLOYMENT_LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic()>=deadline:
                        raise DeploymentLockBusy('Nothing was changed: another change to deployment.private.json '
                                         'or an adopt-actor run still holds '
                                         'its lock (%s) after %d s. Run the command again; if this repeats, find '
                                         'the process holding it (for example `fuser %s`).'
                                         %(REVIEW_WRITES_LOCK,DEPLOYMENT_LOCK_WAIT_SECONDS,REVIEW_WRITES_LOCK)) from None
                    time.sleep(DEPLOYMENT_LOCK_POLL_SECONDS)
        if fcntl is not None:
            # Only while the lock is held: no writer of this kit is mid-write now, so a
            # temporary copy beside the file is a leftover, never another writer's.
            remove_private_write_leftovers(root)
        yield handle
    finally:
        handle.close()

def remove_private_write_leftovers(root):
    """Remove temporary copies the private files' interrupted writes left behind.

    ``atomic_private_write`` writes a sibling ``.NAME.XXXXXXXX`` (the ``mkstemp`` name) and
    renames it over the file; a writer killed between the two leaves that copy behind. For
    ``deployment.private.json`` that copy holds the full configuration with the Dolt password
    (kittrial-5bb.142). The audits this kit appends to are written exactly the same way, under
    the same deployment lock, so their leftovers are removed too (kittrial-5bb.192 review item
    4): a kill inside the audit's own write used to leave
    ``.authority-changes.audit.json.XXXXXXXX`` for good. The next locked write removes them,
    which is the only moment no writer of this kit can be mid-write. Returns the names removed.

    The authority-changes audit has a SECOND leftover shape: the copy of a damaged audit goes
    through ``.authority-changes.audit.json.damaged-<STAMP>[.N].tmp-<16 hex>`` and a kill inside
    that copy leaves the temporary name behind, which the 8-character pattern never matched
    (kittrial-5bb.229 rev-2 item 4). ``AUTHORITY_CHANGE_COPY_LEFTOVER`` is that alternation,
    added for this audit alone.
    """
    removed=[]
    try:
        names=os.listdir(root)
    except OSError:
        return removed
    for target in ('deployment.private.json',AUTHORITY_CHANGES_AUDIT,ACTOR_ADOPTIONS_AUDIT,REVIEW_WRITES_AUDIT,CI_GATE_AUDIT_FILE):
        alternatives=[r'\.[A-Za-z0-9_]{8}']
        if target==AUTHORITY_CHANGES_AUDIT:alternatives.append(AUTHORITY_CHANGE_COPY_LEFTOVER)
        pattern=re.compile(r'\.'+re.escape(target)+r'(?:'+'|'.join(alternatives)+r')')
        found=[]
        for name in sorted(names):
            if not pattern.fullmatch(name):continue
            try:
                os.unlink(os.path.join(str(root),name))
            except OSError:
                continue
            found.append(name)
        if not found:continue
        removed.extend(found)
        print('Removed %d temporary cop%s of %s left by an interrupted write: %s'
              %(len(found),'y' if len(found)==1 else 'ies',target,', '.join(found)),file=sys.stderr)
    return removed

#: The name the switch code and kittrial-5bb.110's tests use.
review_writes_lock=deployment_config_lock


def review_writes_command(root, actor, action):
    """Read or flip ``review_workflow_writes``; returns ``(result, warnings)``.

    The actor must be on the deployment operator allowlist, so a contributor that
    reaches the host command line cannot turn the switch on or off
    (kittrial-5bb.110 item 1 / review mutation M15). A flip then APPENDS who set it and
    when to the audit history under the deployment lock (item 3). An action that does not
    change the value writes nothing at all, so an on-that-changes-nothing cannot
    overwrite the history. `status` reports ``audit_agrees`` and warns when the switch
    value and the last recorded flip disagree (an older kit, or a hand edit, changed one
    without the other). Extracted from the CLI so the allowlist and audit behaviour are
    unit-testable without a subprocess.
    """
    marker=root/'deployment.private.json'
    if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
    from recovery import identity
    actor=identity(actor,'Invalid actor identity')
    authority=operators(root, strict=True)
    if actor not in authority:
        raise ValueError('review-writes requires an actor on the deployment operator allowlist '
                         '(deployment.private.json operators); ' + actor + ' is not on it')
    if action=='status':
        warnings=[]
        enabled=review_workflow_writes(root,warnings=warnings)
        history=review_writes_audit(root,warnings=warnings)
        last=history[-1] if history else None
        # The switch and the audit are written together by a flip, so they disagree only
        # when something else changed one of them: an older kit (which does not know the
        # audit file at all) or a hand edit. A DAMAGED audit file is not agreement either,
        # but its readable last value triggers the stale warning only on an actual mismatch.
        damage=_review_writes_audit_damage(root)
        agrees=damage is None and (last is None or last['review_workflow_writes']==enabled)
        if last is not None and last['review_workflow_writes']!=enabled:
            warnings.append('WARNING: deployment review_workflow_writes is %s but the recorded audit '
                            'history last says %s (set by %s at %s); the switch was changed without '
                            'recording it here (an older kit or a hand edit), so the audit is stale'
                            % ('on' if enabled else 'off',
                               'on' if last['review_workflow_writes'] else 'off',
                               last['set_by'],last['set_at']))
        return {'review_workflow_writes':enabled,'audit':last,'audit_history':history,
                'audit_agrees':agrees},warnings
    # One hold of the deployment lock for the whole read-modify-write, so the audit
    # history records the value that was actually replaced (item 3).
    with review_writes_lock(root):
        cfg=config(root)
        previous=review_workflow_writes(root)
        enabled=action=='on'
        if enabled==previous:
            # An on that changes nothing is not a flip: it must not add an entry or
            # overwrite the history (item 3).
            return {'review_workflow_writes':previous,'changed':False},[]
        # A DAMAGED history is kept aside under a dated name before it is replaced, and
        # the caller is told; it used to be silently destroyed (kittrial-5bb.110 item 3).
        warnings=[]
        aside=keep_damaged_review_writes_audit(root)
        if aside is not None:
            warnings.append('WARNING: the review-writes audit file was damaged and has been kept aside '
                            'as %s; this flip starts a fresh history' % aside)
        # OFF is the absent key, so a deployment that never turned it on and one
        # that turned it back off read identically.
        if enabled:cfg['review_workflow_writes']=True
        else:cfg.pop('review_workflow_writes',None)
        atomic_private_write(marker,json.dumps(cfg))
        write_review_writes_audit(root,enabled,actor,previous,entries=review_writes_audit(root))
    return {'review_workflow_writes':review_workflow_writes(root),'changed':True},warnings


def bound_keys_only_audit(cfg):
    """``(entries, damage)`` for the bound-keys-only switch audit in a deployment document.

    The entries have exactly the shape ``checkpoint-provenance-writes`` writes (actor, at,
    action, previous, enabled), so one validator decides both lists; anything else is
    ``([], reason)`` and the reason names what is there, never its content.
    """
    value=cfg.get(BOUND_KEYS_ONLY_AUDIT_KEY,[])
    if not isinstance(value,list):
        return [],'%s is a %s, not a list of records'%(BOUND_KEYS_ONLY_AUDIT_KEY,type(value).__name__)
    for index,item in enumerate(value):
        if not checkpoint_audit_entry(item):
            return [],'entry %d of %s is not a record of the shape the switch writes'%(index,BOUND_KEYS_ONLY_AUDIT_KEY)
    return value,None


def audit_field(value,limit=AUDIT_FIELD_MAX):
    """One hand-editable audit value, escaped and bounded, for a terminal message.

    ``actor`` and ``at`` come from a file an operator (or a mistake) can edit by hand: printed
    raw, a value carrying ESC or CR rewrites the terminal's line and a 200 kB one floods it
    (kittrial-5bb.196 review, item 4). Every non-printable character is escaped and the text is
    cut to ``limit``; nothing is executed or re-interpreted.
    """
    escaped=str(value).encode('unicode_escape').decode('ascii','backslashreplace')
    return escaped if len(escaped)<=limit else escaped[:limit]+'...'


def escaped_text(value):
    """One value with every non-printable character escaped, and nothing cut short.

    :func:`audit_field` above is the BOUNDED form, for one hand-editable value in a message.
    A command the operator is told to paste, or a path named in a sentence, must not be cut at
    80 characters - a truncated command cannot be pasted at all - but a control character in
    one must not reach the terminal or the set-up page either (kittrial-5bb.251 item 1). A
    backslash is left alone: it is a path character, not a control, and doubling it would print
    a different command.
    """
    return ''.join(ch if ch.isprintable() else ch.encode('unicode_escape').decode('ascii','backslashreplace')
                   for ch in str(value))


def audit_agreement(damage,last,current):
    """``(audit_agrees, audit_note)`` for a value and the last recorded flip.

    ``audit_agrees`` is True/False when there is an entry to compare with, and ``None`` when
    there is NO entry at all: a value hand-set to on with no recorded flip must not read as
    agreeing (kittrial-5bb.196 review, item 4). A damaged audit is a disagreement, never "no
    history, everything agrees".
    """
    if damage is not None:return False,'damaged'
    if last is None:return None,'no entry'
    if last['enabled']==current:return True,'agrees'
    return False,'stale'


def _may_sentence_for(numbers, more):
    """The one group-two sentence for the switch's warnings (kittrial-5bb.250 r3 item 5)."""
    if not numbers and not more:
        return 'No line runs a command this preview cannot judge'
    named=', '.join(str(number) for number in numbers) or ''
    one=len(numbers)==1 and not more
    return ('Line%s %s%s run%s a command this preview cannot judge (another wrapper or root, shell '
            'syntax, a relative path, or another program) and %s not decided: if %s reach%s a kit '
            'that has bound keys only on, %s refused unless bound'
            %('s' if not one else '', named, '' if not more else ' and %d more'%more,
              's' if one else '', 'was' if one else 'were', 'it' if one else 'they',
              'es' if one else '', 'it is' if one else 'they are'))

def bound_keys_only_switch(root,action,actor,file=None,without_preview=False):
    """Read or flip ``bound_keys_only`` with its operator audit (kittrial-5bb.196, slice 4).

    The actor must be on the deployment operator allowlist, as for the two rollout switches: a
    contributor that reaches a host command line cannot turn the installation's key rule on or
    off. A flip holds the deployment switch lock across the whole read-modify-write of
    deployment.private.json (both switches rewrite that file), writes nothing when it changes
    nothing, and keeps a damaged audit list aside as
    ``bound_keys_only_audit_damaged_<UTC stamp>`` before it starts a fresh one, exactly as
    ``checkpoint-provenance-writes`` does.

    ``status`` reports ``audit_agrees``: whether the value and the last recorded flip agree, the
    comparison ``review-writes`` makes (item 2b), with ``audit_note`` saying ``agrees``,
    ``stale``, ``damaged`` or ``no entry``. ``no entry`` (and ``audit_agrees`` null) is a value
    with no recorded flip at all: a hand-set value must not read as agreeing (item 4). ``off``
    on a value that is not a bool is a real flip that writes false, not a no-op that leaves the
    bad value in the file (item 2d). Both ``status`` and a flip to ``on`` report
    ``would_be_refused``: the lines of this kit and this root that the setting refuses (or would
    refuse while it is off), read from ``file`` or ``~/.ssh/authorized_keys`` (item 4c). The
    preview is read and built BEFORE a flip is written, so a slow or failing read of the keys
    file cannot leave the setting on with nothing printed (item 1). ``status`` on a settings
    path that is there but is not a regular file (a directory, a fifo, a symlink loop) reports
    the reader's UNKNOWN with its reason rather than "Deployment is not installed" (item 4). The
    audit list keeps the last ``BOUND_KEYS_ONLY_AUDIT_MAX`` flips (item 4b).
    """
    marker=root/'deployment.private.json'
    if not os.path.lexists(str(marker)):
        raise ValueError('Deployment is not installed; run install first')
    from recovery import identity
    actor=identity(actor,'Invalid actor identity')
    if action not in ('status','on','off'):raise ValueError('Invalid bound-keys-only switch action')
    if file is not None and not str(file).strip():
        # kittrial-5bb.250 r2 item 7: an empty --file silently meant the default path.
        raise ValueError('--file is empty: name the authorized_keys file, or give no --file at all')
    if without_preview and action!='on':
        # Same item: the option says something about turning the setting ON only.
        raise ValueError('--without-preview belongs to bound-keys-only on: it says the operator turned the '
                         'setting on without the preview, and nothing else')
    if not marker.is_file():
        # The path is there but is not a regular file (a directory, a fifo, a symlink loop): the
        # reader's answer for that shape is UNKNOWN (item 2c), so `status` says that with the
        # reader's own reason, and a flip refuses. There is no readable operator allowlist to
        # check against in this shape.
        try:
            bound_keys_only(root)
        except (OSError,ValueError,RecursionError) as error:
            reason=str(error)
            if action!='status':
                raise ConfigurationUnreadable(reason) from None
            print('WARNING: '+reason,file=sys.stderr)
            return dict(bound_keys_only=None,audit=None,audit_history=[],audit_records=0,audit_readable=False,
                        audit_agrees=None,audit_note='unknown',audit_max=BOUND_KEYS_ONLY_AUDIT_MAX,
                        would_be_refused=None,changed=False,unknown=reason)
        # F10 (kittrial-5bb.250): a dangling symlink reads as absent to the value reader but as
        # unreadable to the allowlist reader, which answered 'requires an actor on the
        # deployment operator allowlist' to a real operator. Say what is wrong with the file.
        reason=('%s is a dangling symlink: its target does not exist'%marker
                if marker.is_symlink()
                else '%s is not a regular file'%marker)
        if action!='status':
            raise ConfigurationUnreadable(reason) from None
        print('WARNING: '+reason,file=sys.stderr)
        return dict(bound_keys_only=None,audit=None,audit_history=[],audit_records=0,audit_readable=False,
                    audit_agrees=None,audit_note='unknown',audit_max=BOUND_KEYS_ONLY_AUDIT_MAX,
                    would_be_refused=None,changed=False,unknown=reason)
    if actor not in operators(root,strict=True):
        raise ValueError('bound-keys-only requires an actor on the deployment operator allowlist')
    if action=='status':
        warnings=[]
        current=bound_keys_only(root,warnings=warnings)
        audit,damage=bound_keys_only_audit(config(root))
        last=audit[-1] if audit else None
        # The switch and its audit are written together by a flip, so they disagree only when
        # something else changed one of them: an older kit or a hand edit. A damaged audit is a
        # disagreement too, not "no history, everything agrees" (the review-writes rule).
        agrees=damage is None and (last is None or last['enabled']==current)
        audit_note='agrees' if agrees else ('damaged' if damage is not None else 'stale')
        if damage is None and last is None:
            # Nothing was ever recorded: there is no entry to agree with, so a value hand-set to
            # on must not read as `true` (item 4). Say "no entry".
            agrees=None
            audit_note='no entry'
        if last is not None and not agrees:
            print('WARNING: deployment %s is %s but the recorded audit history last says %s (set by %s at '
                  '%s); the setting was changed without recording it here (an older kit or a hand edit), so '
                  'the audit is stale'
                  %(BOUND_KEYS_ONLY_KEY,'on' if current else 'off','on' if last['enabled'] else 'off',
                    audit_field(last['actor']),audit_field(last['at'])),file=sys.stderr)
        elif last is None and damage is None and current:
            print('WARNING: deployment %s is on but the audit history has no entry recording it (an older kit '
                  'or a hand edit); there is no entry for the value to agree with.'%BOUND_KEYS_ONLY_KEY,
                  file=sys.stderr)
        if damage is not None:
            print('WARNING: the bound-keys-only switch audit is damaged (%s); it reads as an empty history. '
                  'The next on/off keeps it aside in deployment.private.json under %s_damaged_<UTC stamp> and '
                  'starts a fresh list.'%(damage,BOUND_KEYS_ONLY_AUDIT_KEY),file=sys.stderr)
        for line in warnings:print(line,file=sys.stderr)
        # F1 (kittrial-5bb.250): the preview before `on` says what `on` itself says - the named
        # lines, the count beyond them (would_be_refused_more), and that only the first part of
        # a too-large file was inspected (truncated, with the same stderr warning) - so the
        # operator is not shown an incomplete preview without being told.
        preview_info=authorized_keys_preview(root,file)
        preview=None if preview_info is None else preview_info[0]
        preview_more=0 if preview_info is None else preview_info[1]
        preview_truncated=False if preview_info is None else preview_info[2]
        may_refuse=[] if preview_info is None else preview_info[3]
        may_refuse_more=0 if preview_info is None else preview_info[4]
        if preview:
            # kittrial-5bb.265 item 2: the consequence of the trusted first word is said
            # with the group-one list itself, in status and in on alike.
            print('WARNING: %s %d authorized_keys line(s) of this kit and this root: %s%s. Read the first '
                  'word of every listed line: if it is not the interpreter you installed, remove the line. '
                  'Print each such line again with `admin.py authorized-keys --project ... --principal ...` '
                  'and replace it%s.'
                  %('this installation refuses' if current else 'turning this setting on would refuse',
                    len(preview)+preview_more,', '.join(str(number) for number in preview),
                    ' and %d more'%preview_more if preview_more else '',
                    '' if current else ' before turning the setting on'),file=sys.stderr)
        elif preview is None:
            print('WARNING: the authorized_keys file could not be read, so the lines turning this setting on '
                  'would cut off could not be listed.',file=sys.stderr)
        if may_refuse or may_refuse_more:
            # Group two (kittrial-5bb.250 r3 item 5): the one sentence, the same as the
            # listing's, carried in the JSON with the hints.
            print('WARNING: %s.'%_may_sentence_for(may_refuse, may_refuse_more),file=sys.stderr)
        if preview_truncated:
            print('WARNING: the authorized_keys file is larger than the %d bytes this command reads, so only its '
                  'first part was inspected; a line beyond that was not listed and would still be refused '
                  'after on.'%AUTHORIZED_KEYS_MAX_BYTES,file=sys.stderr)
        # F7 (kittrial-5bb.250): the audit entries are hand-editable, so what stdout prints of
        # them is bounded and escaped exactly as the stderr warnings are (audit_field): a
        # hand-edited 800 kB field no longer prints whole.
        def _shown(entry):
            return None if entry is None else {key:(audit_field(value) if key in ('actor','at') else value)
                                               for key,value in entry.items()}
        # The hints travel with the group they explain (r3 item 5): a module-level read of
        # the same listing, so status and on say what the listing says.
        hints=(preview_info[5] if preview_info is not None else {})
        return dict(bound_keys_only=current,audit=_shown(last),audit_history=[_shown(e) for e in audit],
                    audit_records=len(audit),
                    audit_readable=damage is None,audit_agrees=agrees,audit_note=audit_note,
                    audit_max=BOUND_KEYS_ONLY_AUDIT_MAX,
                    would_be_refused=preview,would_be_refused_more=preview_more,
                    may_be_refused=may_refuse,may_be_refused_more=may_refuse_more,
                    wrapper_names_setting=hints,truncated=preview_truncated,changed=False)
    enabled=action=='on'
    warnings=[]
    if enabled and bound_keys_only(root) is True:
        # Same item: the setting is already on, so nothing is about to be flipped and an
        # unreadable keys file must not answer 'Refusing to turn on' over a no-op.
        current=True
        with review_writes_lock(root):
            cfg=config(root)
            audit,damage=bound_keys_only_audit(cfg)
            last=audit[-1] if audit else None
            flip_agrees,flip_note=audit_agreement(damage,last,current)
        return dict(bound_keys_only=True,audit_records=len(audit),audit_readable=damage is None,
                    audit_agrees=flip_agrees,audit_note=flip_note,changed=False)
    # Read and build the preview list BEFORE anything is flipped (item 1): a slow or failing read
    # of the keys file can then not leave the setting on with nothing printed. It is read after
    # the operator check, so a non-operator's call reads no key file at all (item 6).
    # The coordinator's decision of kittrial-5bb.250 F2: an operator who cannot see what will
    # be cut off must say so deliberately - `on` REFUSES when the keys file cannot be read or
    # was only partly inspected, unless the new explicit --without-preview was given.
    preview_info=authorized_keys_preview(root,file) if enabled else None
    if enabled and preview_info is None and not without_preview:
        raise ValueError('Refusing to turn bound-keys-only on: the authorized_keys file could not be read, so '
                         'what the setting would cut off cannot be shown. Fix the file (it must be a readable '
                         'regular file), or say so deliberately with --without-preview to turn the setting on '
                         'without this preview. Nothing was changed.')
    if enabled and preview_info is not None and preview_info[2] and not without_preview:
        raise ValueError('Refusing to turn bound-keys-only on: the authorized_keys file is larger than the %d '
                         'bytes this command reads, so only its first part was inspected and a line beyond that '
                         'was not listed although it would be refused. Split the file and preview each part, '
                         'or say so deliberately with --without-preview to turn the setting on without this '
                         'preview. Nothing was changed.'%AUTHORIZED_KEYS_MAX_BYTES)
    preview=None if preview_info is None else preview_info[0]
    preview_more=0 if preview_info is None else preview_info[1]
    preview_truncated=False if preview_info is None else preview_info[2]
    may_refuse=[] if preview_info is None else preview_info[3]
    may_refuse_more=0 if preview_info is None else preview_info[4]
    if enabled and preview is not None and bound_keys_only(root) is not True:
        # BOTH groups are printed BEFORE the flip is written (kittrial-5bb.250 r3 item 5):
        # whatever happens to the write, the operator has already seen every line it names.
        # A no-op on (the setting is already on; r4 item 4) prints no preview: nothing is
        # about to change, and the preview of an already-on installation is `status`'s
        # business.
        if preview:
            print('WARNING: turning this setting on refuses %d authorized_keys line(s) of this kit and this '
                  'root: %s%s. Read the first word of every listed line: if it is not the interpreter you '
                  'installed, remove the line. Print each such line again with `admin.py authorized-keys '
                  '--project ... --principal ...` and replace it.'
                  %(len(preview)+preview_more,', '.join(str(number) for number in preview),
                    ' and %d more'%preview_more if preview_more else ''),file=sys.stderr)
        if may_refuse or may_refuse_more:
            print('WARNING: %s.'%_may_sentence_for(may_refuse, may_refuse_more),file=sys.stderr)
        if preview_truncated:
            print('WARNING: the authorized_keys file is larger than the %d bytes this command reads, so only '
                  'its first part was inspected; a line beyond that was not listed and would still be '
                  'refused after on.'%AUTHORIZED_KEYS_MAX_BYTES,file=sys.stderr)
    with review_writes_lock(root):
        cfg=config(root)
        current=bound_keys_only(root,warnings=warnings)
        audit,damage=bound_keys_only_audit(cfg)
        # `off` must also be a real flip when the file holds a value that is not a bool: reading it
        # as off makes `on`==`off` a no-op that leaves the bad value and its warning in place.
        stale_value=BOUND_KEYS_ONLY_KEY in cfg and not isinstance(cfg.get(BOUND_KEYS_ONLY_KEY),bool)
        if enabled==current and not (not enabled and stale_value):
            # A flip that changes nothing writes nothing: the history records changes, and a
            # repeated `on` cannot rewrite the file or set a damaged audit aside. The report still
            # tells the truth about whether the value and the last recorded flip agree.
            last=audit[-1] if audit else None
            flip_agrees,flip_note=audit_agreement(damage,last,current)
            return dict(bound_keys_only=current,audit_records=len(audit),audit_readable=damage is None,
                        audit_agrees=flip_agrees,audit_note=flip_note,changed=False)
        if damage is not None:
            kept='%s_damaged_%s'%(BOUND_KEYS_ONLY_AUDIT_KEY,utc_stamp().replace(':','').replace('-',''))
            suffix=1
            while kept+('' if suffix==1 else '_%d'%suffix) in cfg:suffix+=1
            kept+=('' if suffix==1 else '_%d'%suffix)
            cfg[kept]=cfg.pop(BOUND_KEYS_ONLY_AUDIT_KEY)
            print('WARNING: the bound-keys-only switch audit was damaged (%s); it is kept aside in '
                  'deployment.private.json as %s and this flip starts a fresh list.'%(damage,kept),file=sys.stderr)
        # OFF is the absent key, so an installation that never turned it on and one that turned
        # it back off read identically (the rule `review-writes` follows).
        if enabled:cfg[BOUND_KEYS_ONLY_KEY]=True
        else:cfg.pop(BOUND_KEYS_ONLY_KEY,None)
        cfg[BOUND_KEYS_ONLY_AUDIT_KEY]=(audit+[dict(actor=actor,at=utc_stamp(),action=action,
                                                    previous=current,enabled=enabled)])[-BOUND_KEYS_ONLY_AUDIT_MAX:]
        atomic_private_write(marker,json.dumps(cfg))
        records=len(cfg[BOUND_KEYS_ONLY_AUDIT_KEY])
    result=dict(bound_keys_only=enabled,audit_records=records,audit_readable=True,
                audit_agrees=True,changed=True)
    if enabled:
        result['would_be_refused']=preview
        result['would_be_refused_more']=preview_more
        result['may_be_refused']=may_refuse
        result['may_be_refused_more']=may_refuse_more
        result['wrapper_names_setting']=(preview_info[5] if preview_info is not None else {})
        result['truncated']=preview_truncated
        # Both groups printed BEFORE the flip was written (above, r3 item 5); only the
        # unreadable-file truth is said here, after it.
        if preview is None:
            print('WARNING: the authorized_keys file could not be read, so the lines turning this setting on '
                  'would cut off could not be listed.',file=sys.stderr)
    for line in warnings:print(line,file=sys.stderr)
    return result


def stored_operators(cfg):
    """The deployment allowlist as a list of identity strings.

    ``deployment.private.json`` is hand-editable and ``operators()`` already
    treats a bare string as a one-element allowlist, so a string is normalised
    here rather than iterated: ``list('alice')`` is exactly what rewrote a string
    allowlist as the single letters of its name while dropping the real identity
    and granting five one-letter operators. Every writer of the allowlist uses
    this one normalisation point, and a value that is neither a list nor a string
    is refused before any write instead of being silently coerced.
    """
    from recovery import identity
    value=cfg.get('operators')
    if value is None:return []
    if isinstance(value,str):value=[value]
    elif not isinstance(value,list):raise ValueError('deployment operators must be a list of actor identities')
    return [identity(item,'Invalid operator identity in the deployment allowlist') for item in value]

def verifiers(root, strict=False):
    """Server-side `verifiers` list for capability and interface compatibility checks.

    A second, narrow deployment-wide authority beside `operators`: an actor listed here
    may record a capability check (`capability-verify`) or an offline pinned interface
    compatibility check (`interface-verify`). It grants no record acceptance or lifecycle right. `deployment.private.json`'s `verifiers` is
    the single authority source, and the list is empty by default. Like `operators`,
    `ORCHESTRA_VERIFIERS` is never an authority source: with `strict=True` (host-side
    write commands) a shell value that disagrees with the file is refused loudly.
    """
    found=[]
    marker=root/'deployment.private.json'
    if marker.is_file():
        value=deployment_document(marker).get('verifiers')
        if isinstance(value,list):found.extend(value)
        elif isinstance(value,str):found.append(value)
        elif value is not None:raise ConfigurationUnreadable('deployment verifiers must be a list of actor identities')
    from recovery import configured_operators
    allowed=configured_operators(found)
    if strict:
        shell=configured_operators((os.environ.get('ORCHESTRA_VERIFIERS') or '').replace(',',' ').split())
        if shell and shell!=allowed:
            raise ValueError('ORCHESTRA_VERIFIERS is set in this shell but is not an authority source; '
                             'deployment.private.json verifiers is. Add the actor with `admin.py verifiers add` '
                             'or unset ORCHESTRA_VERIFIERS before this command.')
    return allowed

def stored_verifiers(cfg):
    """The deployment verifiers list as identity strings, normalised like `stored_operators`."""
    from recovery import identity
    value=cfg.get('verifiers')
    if value is None:return []
    if isinstance(value,str):value=[value]
    elif not isinstance(value,list):raise ValueError('deployment verifiers must be a list of actor identities')
    return [identity(item,'Invalid verifier identity in the deployment verifiers list') for item in value]

def revoked_verifications(root,actor,limit=5):
    """Name the capability verifications one verifier's revocation changes.

    `verifiers remove ACTOR --confirm-revoke` makes every verification that actor
    recorded read `reported`, and drift that only their passes had cleared reappears.
    The answer is the difference between each capability's `verification` under the
    live lists and under the verifiers list without `actor`, read by the reader every
    other read uses. An actor who is also on the operator allowlist stays trusted, so
    nothing changes for them. Read-only and best-effort, like `revoked_revert_records`.
    """
    import capability_records
    authority=operators(root);listed=verifiers(root)
    remaining=frozenset(item for item in listed if item!=actor)
    changed=[];unreadable=0
    for name in initialized_projects(root):
        path=project_dir(root,name)
        try:
            rows=record_json.loads_rows(run_bd(root,name,['export','--all']))
            entries,_=capability_records.catalog(rows,authority)
            before=capability_records.Trust(None,authority,listed,path,export_rows=rows)
            after=capability_records.Trust(None,authority,remaining,path,export_rows=rows)
            for entry in entries:
                if entry['state'] in ('malformed','unsupported'):continue
                was=capability_records.verification_of(entry,before)['state']
                now=capability_records.verification_of(entry,after)['state']
                if was!=now:changed.append('%s/%s %s -> %s'%(name,entry['key'],was,now))
        except (OSError,ValueError,TypeError,KeyError):
            unreadable+=1
    changed.sort()
    shown=', '.join(changed[:limit])+(' (+%d more)'%(len(changed)-limit) if len(changed)>limit else '')
    return ' (capabilities whose verification changes: %s; projects that could not be read: %d)'%(shown or 'none',unreadable)

def atomic_private_write(path, text):
    """Write a private config file atomically at mode 0600.

    `deployment.private.json` also holds the Dolt password, so it must never be
    truncated in place or left group/world readable. The new bytes go to a
    sibling temporary file created 0600, are fsynced, and replace the target in
    one step; an existing permissive mode cannot survive because the
    replacement is a fresh inode.
    """
    import tempfile
    path=Path(path)
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=str(path.parent))
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(text.encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp,0o600)
        os.replace(tmp,path)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    try:  # POSIX: make the rename durable; not available on every platform.
        dir_fd=os.open(str(path.parent),os.O_RDONLY)
        try: os.fsync(dir_fd)
        finally: os.close(dir_fd)
    except OSError:
        pass
    return path


def environment(root):
    """Environment for the runtime's own binaries; every path stays under ``root``.

    ``HOME`` is scoped here as well as ``XDG_CONFIG_HOME``. bd 1.2.2 resolves its
    user-level config with ``UserConfigYamlPath()``: it prefers
    ``$HOME/.config/bd/config.yaml`` and consults ``os.UserConfigDir()``
    (``$XDG_CONFIG_HOME``) only when that file already exists, so a normal ``HOME``
    lets every bd command - including ``bd metrics off`` in ``prepare`` - create or
    rewrite ``~/.config/bd/config.yaml`` outside the runtime
    (``internal/config/yaml_config.go``, ``internal/metrics/userconfig.go``).
    Scoping ``HOME`` keeps that write, and bd's event data, inside the runtime so
    several runtimes can share a login user. Dolt's own global config is already
    pinned by ``DOLT_ROOT_PATH``.

    ``BD_DISABLE_METRICS`` is the durable guard for an UPGRADED runtime. A runtime
    prepared before this change (or by ``admin.install``) keeps its metrics-off
    setting only in the login user's ``~/.config/bd/config.yaml`` and has no
    ``<root>/home``. ``prepare`` then takes the existing-deployment early-return
    path and never runs ``bd metrics off``, so the new ``HOME`` - which lacks that
    config - would let bd re-enable usage metrics, queue
    ``home/.beads/eventsData/*.evtq`` and start a ``bd send-metrics`` child.
    Every bd child inherits this variable instead, which keeps a runtime that was
    prepared the old way metrics-off without touching anything outside ``root``.
    """
    env=os.environ.copy()
    password=deployment_password(root)
    # The account's own home, recorded before HOME is scoped into the runtime below: the
    # scheduled-backup units are installed there, and the web service and the endpoint
    # it starts run under this environment and must still find them (kittrial-5bb.118).
    # The kit SETS the variable, from the home it is about to replace; a value a caller
    # put in the environment is overwritten. Only a process that is already under the
    # scoped home (a child of one that ran this) keeps the value its parent set.
    if env.get('HOME') and Path(env['HOME'])!=root/'home':
        env[ACCOUNT_HOME_ENV]=env['HOME']
    elif not env.get('HOME'):
        env.pop(ACCOUNT_HOME_ENV,None)
    env.update({'HOME':str(root/'home'),
                'PATH':str(root/'bin')+os.pathsep+env.get('PATH',''),
                'DOLT_ROOT_PATH':str(root/'dolt-home'),'XDG_CONFIG_HOME':str(root/'config'),
                'BEADS_DOLT_PASSWORD':password,'DOLT_CLI_PASSWORD':password,
                'BD_NON_INTERACTIVE':'1','BEADS_NO_DAEMON':'1','BD_DISABLE_METRICS':'1'})
    return env

def sql(root,query,password=None,timeout=None):
    cfg=config(root);env=environment(root)
    if password is not None: env['DOLT_CLI_PASSWORD']=password
    return checked([root/'bin/dolt','--host','127.0.0.1','--port',cfg['port'],'--no-tls','--user','root','sql','--result-format','csv'],input=query,env=env,cwd=root,timeout=timeout).stdout

def project_dir(root,name):
    validate_name(name)
    path=root/'projects'/name
    if path.is_symlink(): raise ValueError('Project directory must not be a symlink')
    return path

def run_bd(root,name,args):
    import native
    path=project_dir(root,name)
    location=[] if args and args[0]=='init' else ['--directory',path]
    return checked([root/'bin/bd',*location,'--sandbox',*args],env=native.bd_env(environment(root)),cwd=path).stdout

def read_regular_text(path,limit=None,raw=False,validate=None,prefix=None):
    """Read a regular file through the shared nonblocking, no-follow primitive."""
    from regular_file import read_regular_text as read
    return read(path,limit=limit,raw=raw,validate=validate,prefix=prefix)

def project_metadata_document(root,name):
    """The parsed ``.beads/metadata.json`` object, or None when it cannot be read or is not an object."""
    try:
        data=json.loads(read_regular_text(project_dir(root,name)/'.beads'/'metadata.json'))
    except (OSError,ValueError,RecursionError):
        return None
    return data if isinstance(data,dict) else None

SERVER_COORDINATES=('dolt_server_host','dolt_server_port','dolt_server_user','dolt_database')

def server_metadata_fault(data):
    """Why a parsed ``.beads/metadata.json`` is not a server project bd may be run for: ``None``
    when it is one, ``coordinates`` when the Dolt server coordinates are not all recorded, ``mode``
    when they are but ``dolt_mode`` is missing or not exactly ``server``. bd runs EMBEDDED for any
    other mode, CREATES ``.beads/embeddeddolt`` and lists nothing (kittrial-5bb.171). The one rule
    every bd-running guard shares (admin, endpoint)."""
    if not isinstance(data,dict) or not all(data.get(key) for key in SERVER_COORDINATES):return 'coordinates'
    if data.get('dolt_mode')!='server':return 'mode'
    return None

def server_metadata_sentence(data):
    """What is wrong with the metadata, in the operator's words, ending with why bd was not run."""
    if server_metadata_fault(data)=='mode':
        mode=data.get('dolt_mode')
        shown='has no dolt_mode' if mode is None else 'has dolt_mode %s'%json.dumps(mode)[:40]
        problem='.beads/metadata.json records the Dolt server coordinates but %s, not "server"'%shown
    else:
        problem='.beads/metadata.json does not record the Dolt server coordinates'
    return problem+', so bd was not run (it would create an embedded database here and list nothing)'

def project_server_metadata(root,name):
    """(host,port,user,database) from the project's ``.beads/metadata.json``, or None.

    ``bd init --server`` records the loopback Dolt server coordinates there. The
    password is deliberately not part of this tuple: ``environment(root)`` supplies it
    through ``DOLT_CLI_PASSWORD``, so a credential never reaches a command line or a
    recorded failure reason. A project without those keys (an older or partial
    project) has no SQL coordinates, and the caller keeps the pre-existing native path.
    """
    data=project_metadata_document(root,name)
    if data is None:return None
    keys=SERVER_COORDINATES
    if not all(data.get(key) for key in keys):return None
    return tuple(data[key] for key in keys)

def project_metadata_state(root,name):
    """What ``.beads/metadata.json`` says about a project, for the checks that must not guess.

    ``server`` (it records the Dolt server coordinates and ``dolt_mode`` server), ``absent`` (no such file: the
    project was never initialized), or ``unreadable`` (the file is there but cannot be
    opened, is not JSON, or does not record the coordinates). Every project this kit
    creates is a server project (``bd init --server``), so ``unreadable`` never means "an
    embedded project": bd run there would fall back to an embedded database, CREATE
    ``.beads/embeddeddolt`` inside the project and report zero issues.
    """
    path=project_dir(root,name)/'.beads'/'metadata.json'
    try:
        os.lstat(path)
    except FileNotFoundError:
        return 'absent'
    except OSError:
        return 'unreadable'
    if project_server_metadata(root,name) is None:return 'unreadable'
    # bd runs embedded for any other dolt_mode (a missing one too): it CREATES .beads/embeddeddolt
    # and lists nothing, even with the server coordinates present (kittrial-5bb.171 item 1).
    data=project_metadata_document(root,name)
    return 'server' if server_metadata_fault(data) is None else 'unreadable'

def server_database_name(root,name):
    """Return the case-insensitively matched server database name, if any."""
    validate_name(name)
    rows=list(csv.reader(io.StringIO(sql(
        root,"SHOW DATABASES WHERE LOWER(`Database`)='%s';"%name,
        timeout=RETIRE_PROBE_TIMEOUT))))
    if not rows or len(rows[0])!=1 or rows[0][0].strip().lower()!='database':
        raise csv.Error('unexpected SHOW DATABASES output')
    databases=rows[1:]
    if len(databases)>1 or any(len(row)!=1 for row in databases):
        raise csv.Error('unexpected SHOW DATABASES output')
    if not databases:
        return None
    database=databases[0][0]
    if (not database.isascii() or database.casefold()!=name.casefold()):
        raise csv.Error('unexpected SHOW DATABASES output')
    return database

def server_database_issue_count(root,database,project):
    """Count Beads issues in the returned server database, excluding its merge slot."""
    validate_name(project)
    if not database.isascii() or database.casefold()!=project.casefold():
        raise ValueError('unexpected server database name')
    rows=list(csv.reader(io.StringIO(sql(
        root,"SELECT COUNT(*) FROM `%s`.issues WHERE id <> '%s-merge-slot';"%(database,project),
        timeout=RETIRE_PROBE_TIMEOUT))))
    if (len(rows)!=2 or len(rows[0])!=1 or rows[0][0].strip().lower()!='count(*)'
            or len(rows[1])!=1):
        raise ValueError('unexpected server issue-count output')
    count=int(rows[1][0])
    if count<0:raise ValueError('unexpected negative server issue count')
    return count

def project_backup_record(root,name):
    """The parsed ``.beads/dolt-backup.json`` a project records, or None.

    ``bd backup init`` writes ``backup_name`` (the Dolt backup entry a sync names) and
    ``backup_url`` (the destination that entry pushes to), so this file is the kit's local
    view of a project's native backup target. An absent, unreadable or non-object file
    reads as None, which keeps a project with no recorded target on its pre-existing path.
    """
    try:
        data=json.loads(read_regular_text(project_dir(root,name)/'.beads'/'dolt-backup.json'))
    except (OSError,ValueError):
        return None
    return data if isinstance(data,dict) else None

def project_backup_name(root,name):
    """The Dolt backup name recorded in the project's ``.beads/dolt-backup.json``."""
    record=project_backup_record(root,name)
    if record is None:return None
    value=record.get('backup_name')
    return value if isinstance(value,str) and value else None

def local_backup_path(url,base=None):
    """The local path a recorded ``backup_url`` names, or None when it names no local path.

    ``bd backup init`` records a filesystem destination as a ``file://`` URL (a bare path is
    accepted too). A DoltHub remote, a malformed URL, or a ``file:`` URL carrying a host is
    not this runtime's ``backups/<name>`` directory, so it resolves to None and a caller
    comparing targets refuses it. A bare relative path used to resolve against the process
    cwd, which made the same record acceptable or refused depending on where ``admin.py``
    was invoked; passing ``base`` (the project directory) makes that verdict deterministic.
    """
    if not isinstance(url,str) or not url:return None
    if url.startswith('file:'):
        parts=urlsplit(url)
        if parts.scheme!='file' or parts.netloc not in ('','localhost'):return None
        return Path(url2pathname(unquote(parts.path))).resolve()
    if '://' in url:return None
    path=Path(url).expanduser()
    if base is not None and not path.is_absolute():path=Path(base)/path
    return path.resolve()

def expected_backup_target(root,name):
    """The native backup directory a project named ``name`` must record: ``backups/<name>``."""
    return (root/'backups'/name).resolve()

def validate_backup_target(root,name):
    """Refuse a project whose recorded native backup target is not its own ``backups/<name>``.

    ``restore-new`` creates a clone with ``bd backup restore``, which brings the SOURCE
    project's ``.beads/dolt-backup.json`` and restored ``dolt_backups`` row along with the
    database: both still name ``backups/<source>``. Backing up the clone would then sync it
    into the SOURCE's directory - rewriting a generation whose complete sidecar and journal
    snapshot still describe the source - and leave the clone's own directory stale, so the
    kit refuses before any native command instead. A project that records no target at all
    keeps its pre-existing path.
    """
    record=project_backup_record(root,name)
    if record is None:return
    url=record.get('backup_url')
    if url is None:return
    expected=expected_backup_target(root,name)
    if local_backup_path(url,project_dir(root,name))!=expected:
        raise ValueError(
            'Project %s records native backup target %s, not %s; refusing to sync, because a '
            'restored clone inherits the source project\'s target and would overwrite that '
            'project\'s backup. Re-point it with `admin.py backup-repoint %s`, which runs '
            '`bd backup init` under the kit environment and verifies both the recorded file '
            'and the dolt_backups row; re-running `restore-new` onto an existing project is '
            'refused and would discard the clone.'
            %(name,url,expected,name))

def backup_rows(root,name):
    """The ``dolt_backups`` rows a project's database records, or None when they cannot be read.

    ``project_backup_record`` reads the kit's local view (``.beads/dolt-backup.json``);
    ``backup-repoint`` reads this row as well, so a re-point is confirmed in both the file
    and the database itself. A project with no loopback server coordinates has no SQL client
    to ask, so None means "could not be checked" rather than "no rows". The database name is
    validated before it reaches the statement, exactly like the backup name.
    """
    metadata=project_server_metadata(root,name)
    if metadata is None:return None
    database=metadata[3]
    if not re.fullmatch(r'[A-Za-z0-9_]{1,64}',database):
        raise ValueError('The project records an unusable Dolt database name')
    rows=[]
    for row in csv.reader(io.StringIO(sql(root,"USE `%s`; SELECT name,url FROM dolt_backups;"%database))):
        if len(row)>=2 and row[0] and row[0]!='name':rows.append((row[0],row[1]))
    return rows

def repoint_backup(root,name):
    """Point a project's native backup at its own ``backups/<name>`` and verify both records.

    ``restore-new`` re-points a clone it creates, but a clone restored before that re-point
    existed still records the SOURCE project's target, and ``validate_backup_target`` then
    refuses to sync it. The refusal used to tell the operator to run a bare ``bd backup
    init``, which fails without the kit environment (and can silently re-point a live
    project). This command runs it through ``run_bd`` (the project directory,
    ``DOLT_CLI_PASSWORD`` from ``environment(root)``) and then reads back BOTH
    ``.beads/dolt-backup.json`` and the ``dolt_backups`` row, failing closed when either
    still names another target. It is idempotent: ``bd backup init`` updates an
    already-configured destination in place. Re-pointing moves no data, so the operator must
    back the SOURCE project up again afterwards - its ``backups/<source>`` may already hold
    this clone's data.
    """
    path=project_dir(root,name)
    if not (path/'.beads'/'metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
    expected=expected_backup_target(root,name)
    with backup_lock(root,name):
        run_bd(root,name,['backup','init',str(expected)])
    record=project_backup_record(root,name)
    recorded=None if record is None else record.get('backup_url')
    if recorded is None or local_backup_path(recorded,path)!=expected:
        raise ValueError(
            'backup-repoint %s did not hold: .beads/dolt-backup.json records %s, not %s'
            %(name,recorded,expected))
    backup_name=project_backup_name(root,name)
    rows=backup_rows(root,name)
    if rows is None:
        return {'project':name,'backup_name':backup_name,'backup_url':recorded,
                'row_url':None,'row_checked':False}
    row_urls=[url for row_name,url in rows if row_name==backup_name]
    if not row_urls or local_backup_path(row_urls[0],path)!=expected:
        raise ValueError(
            'backup-repoint %s did not hold: the dolt_backups row for %r records %s, not %s'
            %(name,backup_name,row_urls[0] if row_urls else None,expected))
    return {'project':name,'backup_name':backup_name,'backup_url':recorded,
            'row_url':row_urls[0],'row_checked':True}

def native_backup_sync(root,name,client=None):
    """Synchronize one project's native Dolt backup without bd's fixed read timeout.

    ``bd backup sync`` inherits a fixed client read timeout of about ten seconds, which
    a large database cannot meet on a busy or stalled server (that timeout is what
    forced the live installations onto a long-sync wrapper). Dolt's SQL client has no
    such timeout, so the native step is ``CALL DOLT_BACKUP('sync', <backup_name>)``
    over the same loopback connection ``sql()`` uses, bounded only by the explicit
    ``BACKUP_SYNC_TIMEOUT``. It runs in the caller's critical section, so the
    coordination sidecar and the native state still move as one pair.

    The SQL client is started in its own session through ``spawn_sync_client`` and its pid
    is recorded in the optional ``client`` handle, so the caller can stop the whole process
    group when the run is interrupted instead of leaving a ``dolt`` client writing the
    native backup after the lock is released. The backup name is validated before it
    reaches the statement, and the password travels in the environment, never in the
    command. A project that carries no server metadata has no SQL coordinates to use, so
    it keeps the pre-existing ``bd backup sync`` path and is not part of that session
    handling.
    """
    # A clone restored from another project records THAT project's target until it is
    # re-pointed (see validate_backup_target), and syncing into it would overwrite the
    # source project's backup directory.
    validate_backup_target(root,name)
    metadata=project_server_metadata(root,name)
    backup_name=project_backup_name(root,name)
    if metadata is None or backup_name is None:
        return run_bd(root,name,['backup','sync'])
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',backup_name):
        raise ValueError('The project records an unusable Dolt backup name')
    host,port,user,database=metadata
    command=[root/'bin/dolt','--host',str(host),'--port',str(port),'--no-tls','--user',str(user),
             '--use-db',str(database),'sql','-q',"CALL DOLT_BACKUP('sync', '%s')"%backup_name]
    handle=client if client is not None else SyncClientHandle()
    return spawn_sync_client(command,handle,env=environment(root),cwd=root,timeout=BACKUP_SYNC_TIMEOUT)

def native_restore_url(backup):
    """The ``file://`` URL ``CALL DOLT_BACKUP('restore', ...)`` reads ``backup`` from.

    The same form ``bd backup restore`` builds (``"file://" + absolute path``, not
    percent-encoded). The URL is embedded in a SQL string literal, so a path that would need
    quoting there (a quote, a backslash or a control character) is refused rather than
    escaped; a runtime root accepted by ``root_path`` never contains one.
    """
    path=Path(backup).resolve().as_posix()
    url='file://'+(path if path.startswith('/') else '/'+path)
    if re.search(r"['\\\x00-\x1f]",url):
        raise ValueError('The backup path cannot be named in a native restore statement')
    return url

def project_identity(root,database):
    """The ``_project_id`` a project's Dolt database records, or None when it records none."""
    if not re.fullmatch(r'[A-Za-z0-9_]{1,64}',database):
        raise ValueError('The project records an unusable Dolt database name')
    rows=list(csv.reader(io.StringIO(
        sql(root,"SELECT value FROM `%s`.metadata WHERE `key`='_project_id';"%database))))
    values=[row[0].strip() for row in rows[1:] if row and row[0].strip()]
    return values[0] if values else None

def adopt_project_identity(root,name):
    """Write the restored database's ``_project_id`` into the project's ``.beads/metadata.json``.

    ``bd backup restore --force`` does this itself after its restore (``syncProjectIDFromDB``):
    the restored database carries the SOURCE project's identity, while ``metadata.json`` still
    holds the one ``bd init`` generated for the new project, and bd refuses every later command
    with ``PROJECT IDENTITY MISMATCH`` until the two agree. The SQL-client restore does not run
    bd, so the kit performs the same step. Like bd, a database that records no identity leaves
    the file unchanged. The file is replaced atomically and keeps its mode and every other key.
    Returns the adopted identity, or None when nothing changed.
    """
    metadata=project_server_metadata(root,name)
    if metadata is None:return None
    identity=project_identity(root,metadata[3])
    if identity is None:return None
    path=project_dir(root,name)/'.beads'/'metadata.json'
    opened=[]
    data=json.loads(read_regular_text(path,validate=opened.append))
    if data.get('project_id')==identity:return None
    data['project_id']=identity
    mode=opened[0].st_mode&0o777
    fd,temporary=tempfile.mkstemp(prefix=path.name+'.',suffix='.tmp',dir=str(path.parent))
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as handle:
            handle.write(json.dumps(data,indent=2)+'\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary,mode)
        os.replace(temporary,path)
    except BaseException:
        try: os.unlink(temporary)
        except OSError: pass
        raise
    return identity

def native_restore(root,source,destination,client=None):
    """Restore ``backups/<source>`` into the new project ``destination``; return a report line.

    ``bd backup restore`` inherits the same fixed client read timeout of about ten seconds as
    ``bd backup sync`` (see ``native_backup_sync``): a restore drill cut a 588 MB backup at
    exactly 10 s (``i/o timeout``, ``invalid connection``), while the same restore through the
    SQL client took under a minute. So the native step is ``CALL DOLT_BACKUP('restore',
    '--force', <file URL>, <database>)`` over the loopback connection, bounded only by the
    explicit ``RESTORE_TIMEOUT``. ``--force`` replaces the empty database ``bd init`` just
    created for the destination, exactly as ``bd backup restore --force`` does.

    The client runs in its own session through ``spawn_sync_client``; ``SIGTERM`` is turned
    into ``TerminatedBySignal`` for the duration, and on every exit that is not a normally
    finished client (a stop, the ceiling, an exception) the whole process group is killed
    before the source's backup lock is released. The password travels in the environment,
    never in the command. After the restore, the restored project identity is adopted into
    ``.beads/metadata.json`` (``adopt_project_identity``), which ``bd backup restore`` would
    otherwise have done. A destination with no Dolt server metadata has no SQL coordinates,
    so it keeps the ``bd backup restore`` path, as ``backup`` keeps ``bd backup sync``.
    """
    backup=root/'backups'/source
    metadata=project_server_metadata(root,destination)
    if metadata is None:
        return run_bd(root,destination,['backup','restore',str(backup),'--force'])
    host,port,user,database=metadata
    if not re.fullmatch(r'[A-Za-z0-9_]{1,64}',str(database)):
        raise ValueError('The project records an unusable Dolt database name')
    url=native_restore_url(backup)
    command=[root/'bin/dolt','--host',str(host),'--port',str(port),'--no-tls','--user',str(user),
             'sql','-q',"CALL DOLT_BACKUP('restore', '--force', '%s', '%s')"%(url,database)]
    handle=client if client is not None else SyncClientHandle()
    started=time.monotonic()
    with signal_termination_guard():
        try:
            spawn_sync_client(command,handle,env=environment(root),cwd=root,timeout=RESTORE_TIMEOUT)
        finally:
            # Inside the guard: a second stop cannot kill the interpreter before the
            # client's group is killed. A finished client is not signalled again.
            terminate_process_group(handle)
        elapsed=time.monotonic()-started
        # Still inside the guard (kittrial-5bb.82 review): a SIGTERM during the identity
        # step is an exception the caller reports, not a silent death between the
        # restored database and its metadata.
        identity=adopt_project_identity(root,destination)
    report='Restored backups/%s into %s through the Dolt SQL client in %.1f s.'%(source,destination,elapsed)
    if identity is not None:
        report+=' Adopted the restored project identity %s into .beads/metadata.json.'%identity
    return report

def restore_destination_state(root,destination):
    """``empty`` when the destination a failed restore left is still the clean project
    ``add-project`` made (bd reads it and it holds nothing but its merge slot), ``missing``
    when its directory is gone (moved or retired under the restore), ``uninitialized``
    when ``add-project`` stopped before the project was initialized (no
    ``.beads/metadata.json``), else ``partial``. A project that cannot be read is partial;
    bd is not run without server coordinates (it would create an embedded database
    inside the directory). Never raises."""
    try:
        if not project_dir(root,destination).is_dir():return 'missing'
        metadata=project_metadata_state(root,destination)
    except (OSError,ValueError):return 'partial'
    if metadata=='absent':return 'uninitialized'
    if metadata!='server':return 'partial'
    try:
        rows=json.loads(run_bd(root,destination,['list','--all','--limit','0','--json']) or '[]')
    except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,TypeError,RecursionError):
        return 'partial'
    if not isinstance(rows,list):return 'partial'
    slot=destination+'-merge-slot'
    return 'empty' if all(isinstance(row,dict) and row.get('id')==slot for row in rows) else 'partial'

#: The name ``finish_restore`` gives the step that provisions the clone's merge slot, so
#: ``restore_failure_notice`` can say what is true after it fails (kittrial-5bb.202 rev-2).
MERGE_SLOT_STEP='merge-slot provisioning'

def restore_failure_notice(destination,error,state='partial',step='native restore',merge_slot=None,
                           journals_restored=None,authority_note=None):
    """What an operator must do after the native step of ``restore-new`` did not complete.

    ``state`` is ``restore_destination_state``'s answer: the notice says "partial" only
    when the destination is partial (kittrial-5bb.82 review). ``step`` names the step
    that stopped: every step after the destination starts to exist prints this notice.
    ``merge_slot`` is ``project_merge_slot_state``'s answer for the destination, read AFTER
    a failure of the provisioning step: the step now runs after the re-point, the
    coordination sidecar and the journals, so the notice may say those are in place, and it
    must not call the slot unprovisioned or "named missing by the report" unless this fresh
    read of the clone actually says so (kittrial-5bb.202 review of revision 2, F1).

    ``journals_restored`` is ``args.journal_restored`` (True when the backup carried an
    operation-journal snapshot and it was restored, False when it carried none, None when the
    caller does not know): the notice may claim "its journals are in place" only when it is True
    (kittrial-5bb.240 F2). ``authority_note`` is the sentence about the deployment-authority step
    the failure skipped, appended to the provisioning notices (kittrial-5bb.240 F1); None adds
    nothing.
    """
    if isinstance(error,subprocess.TimeoutExpired):
        cause='the native restore reached its %d s ceiling and its client was stopped'%RESTORE_TIMEOUT
    elif isinstance(error,(TerminatedBySignal,KeyboardInterrupt)):
        cause='the restore was interrupted'+(' and its client was stopped' if step=='native restore' else
                                             ' during the %s step'%step)
    else:
        cause='the %s step failed'%step if step!='native restore' else 'the native restore failed'
    retire='admin.py retire-project %s --actor OPERATOR --reason TEXT'%destination
    retry_force=(' If it is refused because the half-restored DB has issues or the server is unreachable, '
                 'read its output and repeat it with --force.'
                 if state in ('partial','uninitialized') else '')
    if state=='missing':
        return ('restore-new did not complete: %s. The directory of project %s is no longer there (it was moved '
                'or retired while the restore ran), so nothing more was written: no re-point, no coordination '
                'sidecar, no journals. Its database may hold restored data. Run restore-new again into another '
                'unused destination name; the source backup was not modified.'%(cause,destination))
    if state=='uninitialized':
        return ('restore-new did not complete: %s. The directory projects/%s exists but the project was not '
                'initialized, so it is not a working project: nothing was restored into it, and its database '
                'may or may not have been created. Do not use it as a tracker. Retire it with %s.%s Run '
                'restore-new again into another unused destination name; the source backup was not modified.'
                %(cause,destination,retire,retry_force))
    if state=='empty' and step!=MERGE_SLOT_STEP:
        return ('restore-new did not complete: %s. Project %s exists as an empty, working project: nothing '
                'was restored into it (and its coordination sidecar, journals and operation journal were NOT '
                'restored). Do not use it as a tracker. Retire it (%s) and run restore-new again into another '
                'unused destination name; the source backup was not modified.'%(cause,destination,retire))
    if step==MERGE_SLOT_STEP:
        # This step runs LAST, after the re-point, the coordination sidecar and the journals
        # (kittrial-5bb.202 rev-3 item 1, review F1): so the clone really does hold the
        # restored tracker, its own backup target and its journals here, and the notice says
        # that. Whether the slot itself is there is re-read from the clone (``merge_slot``)
        # rather than assumed: the step can fail on its own check with a slot that came with
        # the source, and then "not provisioned" and "the report names it missing" would both
        # be untrue (the reviewer measured exactly that; merge-check rc 0, report healthy).
        # This branch comes BEFORE the "empty, working project" one on purpose: a clone from an
        # empty slotless source reads as that shape (bd lists no rows at all), and the generic
        # sentence there would then claim the sidecar and journals were NOT restored, which is
        # exactly what the reordering made false.
        in_place=merge_slot_step_in_place(destination,journals_restored)
        # The deployment-authority step runs after this one, so the failure skipped it: the
        # notice says what was not compared and not re-granted, and how to do it
        # (kittrial-5bb.240 F1).
        authority=(' '+authority_note) if authority_note else ''
        where=(merge_slot or {}).get('state')
        detail=(merge_slot or {}).get('detail')
        if where in ('missing','damaged'):
            return ('restore-new did not complete: %s. %s Its merge slot is still %s: %s Run the merge-create '
                    'coordination operation for %s, or retire it with %s.%s Run restore-new again into another '
                    'unused destination name; the source backup was not modified.%s'
                    %(cause,in_place,where,detail or 'the host read it as unusable.',destination,retire,retry_force,
                      authority))
        if where=='healthy':
            return ('restore-new did not complete: %s. %s Its merge slot reads healthy, so the failure was in the '
                    '%s step and not in the slot: nothing is left to mend, and merge-check and the read-only '
                    'merge-slot-report are expected to agree. Confirm with merge-check before using it, or retire '
                    'it with %s.%s Run restore-new again into another unused destination name; the source backup '
                    'was not modified.%s'%(cause,in_place,MERGE_SLOT_STEP,retire,retry_force,authority))
        return ('restore-new did not complete: %s. %s Whether it has a usable merge slot could not be read: the '
                'same fault stopped the %s step, so this notice does not claim it is missing. Run merge-check for '
                '%s, or the read-only merge-slot-report, and if it names the merge-create operation run that; else '
                'retire it with %s.%s Run restore-new again into another unused destination name. The source backup '
                'was not modified.%s'%(cause,in_place,MERGE_SLOT_STEP,destination,retire,retry_force,authority))
    return ('restore-new did not complete: %s. Project %s exists but holds a partial restore (its '
            'coordination sidecar, journals and operation journal were NOT restored). Preserve it for '
            'inspection, do not use or back it up as a tracker, and run restore-new again into another '
            'unused destination name; the source backup was not modified. While it stays in the runtime '
            'its backup fails and the backup gate reports the runtime incomplete: retire it with %s.%s'
            %(cause,destination,retire,retry_force))

def merge_slot_step_in_place(destination,journals_restored=None):
    """What the clone holds when the merge-slot provisioning step failed, as one sentence.

    That step runs LAST, after the re-point, the coordination sidecar and the journals
    (kittrial-5bb.202 rev-3 item 1), so the clone really does hold the restored tracker and its
    own backup target here. It must NOT claim the journals are in place when ``restore_journal``
    found no snapshot to restore (kittrial-5bb.240 F2): ``journals_restored`` is
    ``args.journal_restored`` - True when a snapshot was restored, False when the backup carried
    none, None when the caller does not know - and None only says that the steps before this one
    ran to completion.
    """
    if journals_restored is True:
        holds='its data, its re-pointed backup target and its journals are in place'
    elif journals_restored is False:
        holds=('its data and its re-pointed backup target are in place, and its operation journal starts empty '
               'because the backup carried no journal snapshot')
    else:
        holds=('its data and its re-pointed backup target are in place, and the steps before this one (the '
               're-point, the coordination sidecar and the journals) ran to completion')
    return ('Project %s exists and holds the restored tracker: %s, and a backup of it taken now is expected to '
            'succeed.'%(destination,holds))


def restore_authority_not_run(root,source,args):
    """The sentence the provisioning notice adds: the deployment-authority step did not run.

    ``restore_authority`` is the LAST thing ``finish_restore`` does, so when the merge-slot
    provisioning step fails it is skipped without a word: the "NOT restored: the backup records
    ..." lines a complete restore prints are never printed, and ``--restore-operators``/
    ``--restore-verifiers`` re-grant nothing while the command exits 1 (kittrial-5bb.240 F1).
    This returns what to say instead, and NEVER re-grants: the re-grant stays an explicit operator
    decision. It is called only for a failure of that step, where ``args.sidecar_restored`` is
    already set, and it never raises (it runs on a failure path).
    """
    asked=bool(getattr(args,'restore_operators',False) or getattr(args,'restore_verifiers',False))
    if getattr(args,'native_only',None) is not None:
        return ('This was a --without-coordination restore, so no coordination sidecar and no deployment authority '
                'were restored, and none was compared or re-granted'
                +(' (--restore-operators/--restore-verifiers re-granted nothing).' if asked
                  else ' (as the restore asked).'))
    if not getattr(args,'sidecar_restored',False):
        return ('This backup has no coordination sidecar, so it records no operators or verifiers: nothing was '
                'compared and nothing was re-granted'
                +(' (--restore-operators/--restore-verifiers re-granted nothing).' if asked else '.'))
    return recorded_authority_not_compared(root,source,args)


def recorded_authority_not_compared(root,source,args=None):
    """The read-only half of ``restore_authority``, for the notice of a later failed step.

    It makes the SAME comparison ``restore_authority`` makes and returns one sentence naming what
    the backup records and this host does not list, with the exact commands that re-grant one name
    and the read-only comparison line, or None when there is nothing to report. It follows the
    same rule as the rest of the restore: the comparison is read-only, and the re-grant is an
    explicit operator decision (kittrial-5bb.240 F1). It never raises: a sidecar or a deployment
    configuration that cannot be read is SAID, not raised, because this runs on a failure path.
    """
    import shlex
    try:
        missing=missing_operators(root,source)
        unlisted=missing_verifiers(root,source)
    except (OSError,ValueError,TypeError,KeyError,UnicodeError):
        return ('The deployment-authority step also did not run, so the operators and verifiers the backup records '
                'were NOT compared and NOT re-granted; they could not even be listed here, because the backup '
                'sidecar or the deployment configuration could not be read.')
    named=[]
    if missing:named.append('operator allowlist entries this host does not list: '+', '.join(missing))
    if unlisted:named.append('capability verifiers this host does not list: '+', '.join(unlisted))
    if not named:return None
    actor=getattr(args,'actor',None)
    reason=getattr(args,'reason',None)
    commands=authority_regrant_commands(root,missing,unlisted,actor,reason)
    return ('The deployment-authority step runs AFTER this one, so it did not run either: the operators and '
            'verifiers the backup records were NOT compared (the "NOT restored: ..." line a complete restore prints '
            'was not printed) and NOT re-granted (--restore-operators/--restore-verifiers re-granted nothing). The '
            'backup records %s. Compare this installation with the backup:\n  admin.py --root %s backup-authority '
            '%s\nRe-grant what you decide to with:\n  %s\n%sRe-run restore-new into another unused destination name '
            'with --restore-operators/--restore-verifiers to re-establish the whole recorded list in one step.'
            %('; '.join(named),shlex.quote(str(root)),shlex.quote(source),'\n  '.join(commands),
              authority_regrant_replace_note(actor,reason)))

def provision_merge_slot(root,name):
    """Create the project's merge slot once, tolerating an existing slot.

    bd 1.2.2 reports a missing slot as ``{"available": false, "error": "not
    found", "id": "<project>-merge-slot"}`` with exit code 0, so a missing slot
    is detected with ``coordination.merge_slot_missing`` instead of by an absent
    ``available`` key (which is always present). A missing, unparseable or empty
    check result means there is nothing usable, so create: ``bd merge-slot
    create`` is idempotent (an existing slot returns ``status: open`` with no
    refusal). A create refusal naming an existing slot is still tolerated
    defensively, so an operator retry stays idempotent without depending on the
    exact native error text.
    """
    from coordination import merge_slot_missing
    try:
        state=json.loads(run_bd(root,name,['merge-slot','check','--json']))
    except (TypeError,ValueError,RecursionError):
        state=None
    if not merge_slot_missing(state):return
    try:
        run_bd(root,name,['merge-slot','create','--json'])
    except subprocess.CalledProcessError as refusal:
        if 'exist' not in (refusal.stderr or '').lower():raise

def service(root,action):
    cfg=config(root)
    return checked(['systemctl','--user',action,cfg['unit']]).stdout

def install(root,port,unit):
    if not re.fullmatch(r'beads-[a-z0-9-]+\.service',unit): raise ValueError('Unit must be beads-NAME.service')
    if not 1024<=port<=65535: raise ValueError('Use an unprivileged port')
    marker=root/'deployment.private.json'
    if marker.exists():
        cfg=config(root)
        if (cfg['port'],cfg['unit'])!=(port,unit): raise ValueError('Existing deployment has different settings')
        install_binaries(root)
        print('Existing deployment preserved; checking authenticated connection')
        sql(root,'SELECT 1;')
        return
    with socket.socket() as s: s.bind(('127.0.0.1',port))
    root.mkdir(parents=True,exist_ok=True);root.chmod(0o700)
    unit_path=Path.home()/'.config/systemd/user'/unit
    if unit_path.exists(): raise ValueError('Refusing to replace an existing service unit')
    install_binaries(root)
    for name in ('data','projects','backups','config','dolt-home','home'):(root/name).mkdir(exist_ok=True)
    cfg={'port':port,'unit':unit,'password':secrets.token_hex(24),'schema':1}
    fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as f: json.dump(cfg,f)
    env=environment(root)
    checked([root/'bin/dolt','config','--global','--add','metrics.disabled','true'],env=env)
    checked([root/'bin/dolt','config','--global','--add','user.name','Beads team service'],env=env)
    checked([root/'bin/dolt','config','--global','--add','user.email','beads@localhost'],env=env)
    import native
    checked([root/'bin/bd','metrics','off'],env=native.bd_env(env))
    server={'log_level':'warning','behavior':{'autocommit':True,'auto_gc_behavior':{'enable':False}},
            'listener':{'host':'127.0.0.1','port':port,'socket':str(root/'mysql.sock')},
            'data_dir':str(root/'data'),'cfg_dir':str(root/'data/.doltcfg'),'metrics':{'port':-1}}
    (root/'server.json').write_text(json.dumps(server,indent=2)+'\n')
    unit_path.parent.mkdir(parents=True,exist_ok=True)
    unit_path.write_text(f'''# Managed by beads-team-kit; deployment {root}
[Unit]
Description=Beads team coordination database
After=network.target

[Service]
Type=simple
WorkingDirectory={root}
Environment=DOLT_ROOT_PATH={root}/dolt-home
ExecStart={root}/bin/dolt sql-server --config {root}/server.json
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
''')
    checked(['systemctl','--user','daemon-reload'])
    checked(['systemctl','--user','enable','--now',unit])
    try:
        for i in range(30):
            try:
                users=sql(root,'SELECT User,Host FROM mysql.user;',password='')
                break
            except subprocess.CalledProcessError: time.sleep(.5)
        else: raise RuntimeError('Server did not become ready')
        rows=list(csv.DictReader(io.StringIO(users)))
        roots=[r for r in rows if r.get('User')=='root']
        if not roots: raise RuntimeError('No initial root account found')
        changes=[]
        for r in roots:
            host=r['Host'].replace("'","''")
            changes.append(f"ALTER USER 'root'@'{host}' IDENTIFIED BY '{cfg['password']}';")
        sql(root,'\n'.join(changes),password='')
        sql(root,'SELECT 1;')
    except Exception:
        service(root,'stop')
        raise RuntimeError('Initialization failed; service stopped. Preserve runtime and inspect journal; do not overwrite the deployment.') from None
    print(f'Installed {unit}, authenticated loopback port {port}')

def install_current_link(path):
    """The ``current`` link that exposes ``path``, or None when this install has none.

    A release is a folder under a folder literally named ``releases`` whose sibling
    ``current`` link resolves to it. Both the path itself and every parent are tested:
    with the kit at a release root (``X/releases/R1`` plus ``X/current -> releases/R1``)
    the path IS the release directory, and a scan of ``Path.parents`` alone never tests
    it, so add-project and authorized-keys would disagree on that layout
    (kittrial-5bb.182 items 1 and 3). Only a folder named ``releases`` counts, so a
    folder that merely has a sibling ``current`` link is never rewritten.
    """
    resolved=Path(os.path.realpath(str(path)))
    for release in (resolved,*resolved.parents):
        install=release.parent
        if install.name!='releases':continue
        link=install.parent/'current'
        if link.is_symlink() and Path(os.path.realpath(str(link)))==release:
            return link
    return None

def install_current_path(path):
    """``path`` as this installation's ``current`` link exposes it, or unchanged.

    An office installation keeps every release under ``releases/<ID>`` and points
    ``current`` at the one in use. ``__file__`` and ``sys.executable`` resolve that
    link, so a client config printed from them pins the worker to the release that
    printed it: after an upgrade the old ``releases/<ID>`` folder remains, and
    ``endpoint.py`` run from it is the OLD kit against the new runtime
    (kittrial-5bb.182). Print the ``current`` spelling whenever the path lies inside
    a release this installation's ``current`` link names, so an upgrade moves the
    printed line with the service. A path that is not such a release (a plain
    checkout, ``/usr/bin/python3``) comes back exactly as it was given.
    """
    link=install_current_link(path)
    if link is None:return Path(str(path))
    resolved=Path(os.path.realpath(str(path)))
    return link/resolved.relative_to(Path(os.path.realpath(str(link))))

def office_bundled_python():
    """The bundled interpreter of the office installation this kit belongs to, or None.

    The release manifest names the interpreter's path inside ``python-runtime``
    (``office_release`` writes it at build and verifies it at install). Returning it
    through :func:`install_current_path` means a printed client config or forced
    command follows an upgrade instead of naming the release that printed it. None
    outside an office installation, where there is no manifest and no bundled
    interpreter. Read through ``record_json.loads``: a manifest made unreadable or
    nested too deeply is a reason to fall back, not a traceback from add-project.
    """
    release=Path(os.path.realpath(__file__)).parent.parent
    manifest=release/'manifest.json'
    if not manifest.is_file():return None
    try:
        document=record_json.loads(read_regular_text(Path(os.path.realpath(str(manifest)))))
    except (OSError,UnicodeError,ValueError):
        return None
    relative=document.get('python_executable') if isinstance(document,dict) else None
    if not isinstance(relative,str) or not relative:return None
    inside=Path(relative)
    if inside.is_absolute() or '..' in inside.parts:return None
    executable=release/'python-runtime'/inside
    if not executable.is_file():return None
    return install_current_path(executable)

def worker_client_setup(root,name):
    """Exact worker client configuration and bootstrap command for one project.

    The endpoint is this kit's generic ``endpoint.py`` (the file beside this
    module), which serves every project of the deployment. The host is a
    placeholder because the kit is public and each worker supplies its own SSH
    alias; never point a new project at a project-specific wrapper endpoint.

    The endpoint and the interpreter are printed through the installation's
    ``current`` link where it has one, and ``python`` names the interpreter that
    runs the endpoint on the server: a bare ``python3`` is platform-python 3.6 on
    RHEL 8, which cannot run the endpoint, and a host with no python3 on PATH fails
    outright (kittrial-5bb.182). A second example uses the local transport, for an
    agent that runs on the server itself.

    The sentence that introduces each example says what was ACTUALLY printed: on an
    installation with no ``current`` link (the live kits keep
    ``<base>/kit -> <base>/releases/<ID>``) the printed paths name the release, so the
    text says they must be printed again after an upgrade instead of claiming an
    upgrade moves them (kittrial-5bb.182 item 1).
    """
    source=Path(__file__).resolve().with_name('endpoint.py')
    endpoint=install_current_path(source)
    python=str(office_bundled_python() or default_authorized_key_python())
    config=json.dumps({'host':'WORKER_SSH_HOST','endpoint':str(endpoint),'root':str(root),
                       'python':python},indent=2)
    local=json.dumps({'transport':'local','python':python,'endpoint':str(endpoint),
                      'root':str(root)},indent=2)
    if install_current_link(source) is not None:
        endpoint_note=('The endpoint and the interpreter go through install/current, so an upgrade '
                       'moves them with the service')
        local_note='the same install/current paths, so it also follows an upgrade'
    else:
        endpoint_note=('This installation has no install/current link, so the endpoint and the '
                       'interpreter below name the release that printed them and must be printed '
                       'again after an upgrade')
        local_note=('the same paths, which name this release, so print them again after an upgrade')
    # The server's own host name is what an operator types first, and it need not resolve from
    # the worker's network (kittrial-5bb.191: the first use of this route from another machine).
    host_note=('WORKER_SSH_HOST must lead to a name or address the worker\'s machine can reach; this\n'
               'server\'s own host name may not resolve from the worker\'s network.')
    return (f'Worker client configuration for {name} (save as client.local.json in the worker\'s own\n'
            f'directory and replace WORKER_SSH_HOST with that worker\'s SSH alias; this kit endpoint serves\n'
            f'every project, so do not point it at a project-specific wrapper). {endpoint_note}:\n{config}\n'
            f'{host_note}\n'
            f'Bootstrap command (replace ACTOR with the actor returned by worker.py start or session\n'
            f'register):\n  python client.py --config client.local.json --project {name} --actor ACTOR -- onboard\n'
            f'An agent that runs on the server itself uses the local transport instead (no SSH and no\n'
            f'host; {local_note}):\n{local}\n'
            f'Host project {name} is not on the site yet; a superuser should register it under '
            f'Projects → Register a project, and the registering person becomes the owner '
            f'(they can add the intended owner and step down later).')

#: Set by ``environment`` to the account's home when it scopes HOME into the runtime.
ACCOUNT_HOME_ENV='ORCHESTRA_ACCOUNT_HOME'

def scheduled_backup_unit_dir():
    """The user systemd unit directory an operator installs the schedule into."""
    return Path.home()/'.config/systemd/user'

def account_unit_dir(root):
    """The account's unit directory, also for a process under the runtime's scoped home.

    From a shell this is ``scheduled_backup_unit_dir()`` and the environment variable is
    not looked at. Only when HOME is the runtime's own ``<root>/home`` (the web service
    and the endpoint it starts run that way, and that home holds no units) is the
    account's home taken from ``ORCHESTRA_ACCOUNT_HOME``, which ``environment`` set.
    """
    scoped=bool(os.environ.get('HOME')) and Path(os.environ['HOME'])==Path(root)/'home'
    if not scoped:return scheduled_backup_unit_dir()
    home=os.environ.get(ACCOUNT_HOME_ENV)
    # Under the scoped home with no record of the account's own: the units cannot be
    # found from here, and the scoped home never holds any. None, not a wrong directory.
    return Path(home)/'.config/systemd/user' if home else None

def scheduled_backup_unit_paths():
    """Every installed scheduled-backup candidate unit, sorted by path.

    ``beads-backup.service`` (the template's name) is only ONE candidate: a deployment
    may install the schedule under any ``beads-*backup*.service`` name, so every
    matching unit file is read instead of assuming the historical one. Only the unit
    files themselves are inspected; systemd drop-ins (``*.service.d/*.conf``) can
    override them and are NOT read, which the coverage report states plainly.
    """
    directory=scheduled_backup_unit_dir()
    try:
        return sorted(path for path in directory.glob('beads-*backup*.service') if path.is_file())
    except OSError:
        return []

def unit_unspellable(ch):
    """True for a character no ``ExecStart`` word can spell literally.

    systemd expands ``$VAR``/``${VAR}`` and a ``%`` specifier, and refuses a quote, a
    backslash or a control, format or line-separator character in the executable name
    (``systemd-analyze verify`` says "Executable name contains special characters").
    ``%`` is not here: it is spellable as ``%%`` (kittrial-5bb.220 review 2 item 2b).
    """
    return ch in '$"\'\\' or unicodedata.category(ch) in ('Cc','Cf','Zl','Zp')

def systemd_quote(word):
    """``word`` as one systemd word, quoted only when it must be.

    systemd splits ``ExecStart`` on whitespace and does NOT follow shell rules: a path
    with a space must be wrapped in double quotes, or systemd takes the first fragment as
    the program (kittrial-5bb.220 F4). A ``%`` begins a specifier, so it is doubled (``%%``)
    inside the quotes. A word holding a ``$``, a quote, a backslash or a control, format or
    line-separator character has no literal spelling in an ``ExecStart`` line, so it is
    refused here (naming the path) rather than printing a line systemd would expand or
    reject (kittrial-5bb.220 review 2 item 2b). A word that needs nothing comes back
    unchanged, so the printed line stays readable.
    """
    value=str(word)
    if not value:
        return '""'
    if any(unit_unspellable(ch) for ch in value):
        # The path is named in a sentence an operator reads on a terminal and a member reads on
        # the set-up page: printed raw, a control character in it rewrites the line it is shown
        # on (kittrial-5bb.251 item 3). Escaped as every other hand-editable value is.
        raise ValueError('no systemd ExecStart line can name the path "%s" literally: it holds a $, a quote, a '
                         'backslash or a control character systemd refuses or expands'%escaped_text(value))
    if any(ch.isspace() or ch=='%' for ch in value):
        return '"%s"'%value.replace('%','%%')
    return value

def scheduled_backup_execstart(root):
    """The exact ``ExecStart`` line that covers every project of this runtime.

    The interpreter and this module are both printed through the installation's
    ``install/current`` link where it has one, so an upgrade moves the schedule with the
    service. A line whose interpreter came through ``current`` but whose ``admin.py``
    named ``releases/<ID>`` kept running the release that printed it after the next
    upgrade (kittrial-5bb.182 item 2). The interpreter and module are quoted for systemd,
    not for a shell (kittrial-5bb.220 F4). ``root`` is quoted only when it must be: systemd
    splits the line on whitespace, so a runtime root with a space in it reached the unit as two
    arguments, and a ``%`` in it begins a specifier, so it is doubled (kittrial-5bb.251 item 7).
    ``root`` is NOT put through :func:`systemd_quote`, which refuses a quote, a backslash or a
    control character in the EXECUTABLE name (``systemd.service(5)``): the root here is an
    argument, and refusing a backslash in it would make every Windows root unnameable
    (kittrial-5bb.251 review item 4, small). Nothing a command line can produce is lost by the
    quoting below: :func:`root_path` admits only ``/[A-Za-z0-9_./-]+``, so a ``--root`` with a
    space, a backslash, a ``%`` or a control character is refused long before this function is
    reached, and the quoting is kept for a library caller that hands in its own root.
    """
    python=install_current_path(sys.executable)
    module=install_current_path(Path(__file__).resolve())
    root_text=str(root)
    if any(ch.isspace() or ch=='%' for ch in root_text):
        root_text='"'+root_text.replace('%','%%')+'"'
    return ('ExecStart=%s %s --root %s backup --all'
            %(systemd_quote(python),systemd_quote(module),root_text))

def host_command(root,*words):
    """A host command as the service user pastes it into a shell: interpreter, this module,
    ``--root``, then ``words``; every word quoted for a shell.

    ``admin.py`` alone is not a command: it is not on PATH and, in a release, not executable,
    and a set-up step that showed ``admin.py set-guidance ...`` or the unit-file line
    ``ExecStart=...`` could not be pasted (kittrial-5bb.200: "Permission denied"). The
    interpreter and the module go through ``install/current`` where there is one, as the
    schedule line does.
    """
    import shlex
    python=install_current_path(sys.executable)
    module=install_current_path(Path(__file__).resolve())
    command=' '.join(shlex.quote(str(word)) for word in (python,module,'--root',root,*words))
    # A runtime root holding a control character (a hand-made --root, or a path a member can
    # influence) reached the terminal raw in the command the operator is told to paste
    # (kittrial-5bb.251 item 1). Escaped, and NOT cut short: a truncated command cannot be pasted.
    return escaped_text(command)

def backup_now_command(root):
    """The command that backs up every project of this runtime now."""
    return host_command(root,'backup','--all')

def coordination_command(root,*words):
    """A host coordination command as the service user pastes it: interpreter, the installed
    kit's ``coordination.py``, then ``words``.

    ``coordination.py`` is ``admin.py``'s sibling and takes ``--config`` (the operator's own
    client configuration), not ``--root``, so it has its own beginning. The set-up page's
    merge-slot step shows one for the merge-create operation (kittrial-5bb.202 review item 4).
    """
    import shlex
    python=install_current_path(sys.executable)
    module=install_current_path(Path(__file__).resolve().with_name('coordination.py'))
    return ' '.join(shlex.quote(str(word)) for word in (python,module,*words))

def schedule_text(root):
    """The two things an operator needs for backups, each under its own label: the command
    that runs one now, and the line a schedule's unit file carries (which is NOT a command)."""
    return (f'To run a backup of every project now, as this account (a shell command):\n  {backup_now_command(root)}\n'
            f'The line for a schedule (a line of a systemd unit file, not a shell command; it goes in the '
            f'[Service] section of a beads-*backup*.service unit in {scheduled_backup_unit_dir()}, run by its '
            f'timer):\n  {scheduled_backup_execstart(root)}\n'
            f'To check afterwards: `systemctl --user list-timers`, and\n  '
            f'{host_command(root,"backup-status","--require-complete")}')

def _execstart_values(text):
    """The command of each ``ExecStart=`` line in a unit file, systemd prefix stripped.

    A oneshot service may carry several ``ExecStart`` lines (the template uses one) and
    each may start with systemd's ``-``/``+``/``!``/``:`` prefix. Comments and every
    other directive are ignored; drop-ins are not read here at all.
    """
    for raw in text.splitlines():
        line=raw.strip()
        if not line.startswith('ExecStart='):continue
        value=line[len('ExecStart='):].strip()
        while value[:1] in ('-','+','!',':'):value=value[1:].lstrip()
        if value:yield value

def _mentions_root(tokens,root):
    """True when a parsed command line names this runtime root.

    A ``%`` in the root is written DOUBLED in an ``ExecStart`` line (systemd expands a specifier),
    so the token is tested with ``%%`` turned back into ``%`` as well: without that the kit read
    its own line as another runtime's and told the operator to install a schedule it had already
    installed (kittrial-5bb.251 review item 4, small).
    """
    for index,token in enumerate(tokens):
        if token=='--root' and index+1<len(tokens):candidate=tokens[index+1]
        elif token.startswith('--root='):candidate=token.split('=',1)[1]
        elif token==str(root):return True
        else:continue
        for spelling in (candidate,candidate.replace('%%','%')):
            try:
                if Path(spelling).expanduser().resolve()==root:return True
            except OSError:pass
    return False

def _project_arguments(tokens):
    """The project names a command line names with ``--project``/``--project=``.

    Used for a long-sync wrapper, whose own command line is the only statement of
    which projects it backs up: the kit cannot know that a wrapper "covers every
    project" merely because it names the runtime root, so coverage is read from the
    project arguments it actually carries. A wrapper that names none covers none.
    """
    found=[]
    for index,token in enumerate(tokens):
        if token=='--project' and index+1<len(tokens):found.append(tokens[index+1])
        elif token.startswith('--project='):found.append(token.split('=',1)[1])
    return [name for name in found if name]

def scheduled_backup_unit_report(text,root):
    """Classify one unit file's ``ExecStart`` lines against one runtime root.

    ``ours`` is True when a line runs this kit's ``admin.py`` for THIS runtime, with
    ``all_line`` the durable ``backup --all`` form and ``named`` the projects a line of
    this runtime lists individually. ``wrapper`` is the command line of a recognised
    long-sync wrapper of this runtime (a line that runs a script other than
    ``admin.py`` and names this runtime) and ``wrapper_projects`` the projects those
    wrapper lines name with ``--project``; a wrapper is treated as covering only the
    projects it names, never every project. ``other_runtime`` is any line that belongs
    to a different runtime.
    """
    import shlex
    report={'all_line':False,'named':[],'ours':False,'wrapper':None,'wrapper_projects':[],
            'other_runtime':False}
    for value in _execstart_values(text):
        try:tokens=shlex.split(value)
        except ValueError:continue
        if not tokens:continue
        if any(Path(token).name=='admin.py' for token in tokens):
            if not _mentions_root(tokens,root):
                report['other_runtime']=True;continue
            report['ours']=True
            try:index=tokens.index('backup',next(i for i,token in enumerate(tokens) if Path(token).name=='admin.py'))
            except (StopIteration,ValueError):continue
            tail=tokens[index+1:]
            if '--all' in tail:report['all_line']=True
            else:report['named']+=[token for token in tail if not token.startswith('-')]
            continue
        if _mentions_root(tokens,root):
            if report['wrapper'] is None:report['wrapper']=value
            report['wrapper_projects']+=_project_arguments(tokens)
        else:
            report['other_runtime']=True
    return report

def scheduled_backup_timer_target(text,path):
    """The service unit a ``beads-*backup*.timer`` schedules: its ``[Timer] Unit=``, or its own base name.

    A timer file normally names the service it runs in ``[Timer] Unit=``; when it does
    not, the convention is that ``beads-backup.timer`` runs ``beads-backup.service``.
    """
    for raw in text.splitlines():
        line=raw.strip()
        if line.startswith('Unit='):
            value=line[len('Unit='):].strip()
            if value:return value
    base=Path(path).name
    return base[:-len('.timer')]+'.service' if base.endswith('.timer') else None

def scheduled_backup_enabled_timer_targets(directory,unreadable=None):
    """The service names an enabled ``beads-*backup*.timer`` schedules, or an empty set.

    An enabled user timer is a unit under ``timers.target.wants`` (``systemctl enable``
    puts a symlink there, but a real file there enables it too); a timer only in the unit
    directory is installed but not enabled, so it will not run. Reading the timer through
    the symlink gives its ``[Timer] Unit=``.

    A timer that cannot be read names no target, which on its own would read as "not
    enabled": pass a list as ``unreadable`` to be told which ones those were, so the caller
    can answer "could not check" instead (kittrial-5bb.251 item 7d).
    """
    targets=set()
    try:
        wants=directory/'timers.target.wants'
        paths=sorted(path for path in wants.glob('beads-*backup*.timer') if path.is_file())
    except OSError:
        return targets
    for path in paths:
        try:text=path.read_text(encoding='utf-8')
        except (OSError,ValueError):
            # A timer that cannot be read names no unit: the caller is told, so a covering unit
            # whose timer was unreadable reads "could not check", not "todo" (kittrial-5bb.251
            # item 7d). ``unreadable`` is an optional list the caller passes in.
            if unreadable is not None:unreadable.append(str(path))
            continue
        target=scheduled_backup_timer_target(text,path)
        if target:targets.add(target)
    return targets

def scheduled_backup_covers(root,name):
    """Whether the INSTALLED schedule backs up one project: True, False or None (unknown).

    The same unit files and the same classification as ``scheduled_backup_coverage``,
    reduced to one answer for the project setup page (kittrial-5bb.118): True when a
    unit runs ``backup --all`` for this runtime or names this project AND an enabled
    ``beads-*backup*.timer`` schedules it; a unit with no timer, or a timer that is not
    enabled, is not a schedule (kittrial-5bb.220 F4). False when units were read and none
    covers the project (or none is installed, or none is enabled), None when a unit could
    not be read and nothing that was read covers the project. Drop-ins are not inspected.
    """
    # The same candidates as scheduled_backup_unit_paths(), looked up in account_unit_dir.
    directory=account_unit_dir(root)
    if directory is None:return None
    try:
        paths=sorted(path for path in directory.glob('beads-*backup*.service') if path.is_file())
    except OSError:
        return None
    timer_unreadable=[]
    enabled=scheduled_backup_enabled_timer_targets(directory,unreadable=timer_unreadable)
    unreadable=False
    covering=[]
    for path in paths:
        try:text=path.read_text(encoding='utf-8')
        except (OSError,ValueError):
            unreadable=True;continue
        report=scheduled_backup_unit_report(text,root)
        if report['all_line'] or name in report['named'] or name in report['wrapper_projects']:
            covering.append(Path(path).name)
    if covering:
        if any(service in enabled for service in covering):
            return True
        # A covering unit was read and no ENABLED timer runs it. If a timer file could not be read,
        # its Unit= is unknown, so this is "could not check" and not "not covered"
        # (kittrial-5bb.251 item 7d: it read "todo" before).
        return None if timer_unreadable else False
    return None if unreadable else False

def project_merge_slot_state(root,name,path=None):
    """The project's merge slot as the host reads it, for the setup page and the report.

    Read-only (kittrial-5bb.202 item 2). ``healthy`` (bd reports a free or held slot),
    ``missing`` (bd reports no slot for this project), ``damaged`` (the row is there but it
    is not available and names no holder) or ``unknown`` (nothing was read: the metadata
    does not record the Dolt server coordinates, where bd would create an embedded database
    and answer nothing, or bd could not run or answer). ``detail`` is a sentence for a
    person; for missing and damaged it names the merge-create operation and uses the kit's
    existing words (``coordination.merge_slot_missing``, ``SLOT_DAMAGED``), and it is None
    for a healthy or unreadable slot.
    """
    from coordination import merge_slot_damaged,merge_slot_missing,SLOT_DAMAGED
    path=project_dir(root,name) if path is None else Path(path)
    # bd is never run without the server coordinates: it would fall back to an embedded
    # database and CREATE .beads/embeddeddolt here (see project_metadata_state).
    try:
        metadata=json.loads(read_regular_text(path/'.beads'/'metadata.json'))
    except (OSError,ValueError,UnicodeError):
        metadata=None
    if server_metadata_fault(metadata) is not None:
        return {'state':'unknown','detail':None}
    try:
        state=json.loads(run_bd(root,name,['merge-slot','check','--json']) or 'null')
    except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,TypeError,RecursionError):
        return {'state':'unknown','detail':None}
    if merge_slot_missing(state):
        return {'state':'missing','detail':'Merge slot does not exist for this project; run the merge-create '
                                           'operation to create it.'}
    if merge_slot_damaged(state):
        return {'state':'damaged','detail':SLOT_DAMAGED}
    return {'state':'healthy','detail':None}

def project_setup_status(root,name,path=None):
    """What the host knows about one project's setup, for the web setup page.

    Read-only, and no more than its caller may already read (kittrial-5bb.118): guidance
    and onboarding as set or not set with a version or a time, never their text; backup
    as covered, not covered or unknown, the line an operator would install, and how the
    last backup run recorded the project. Each part is answered on its own: one that
    cannot be read says ``unknown`` and never fails the others.
    """
    from datetime import datetime, timezone
    path=project_dir(root,name) if path is None else Path(path)
    result={'schema_version':1,'project':name}
    try:
        from guidance import state as guidance_state
        block=guidance_state(path)
        result['guidance']={'state':('unreadable' if block.get('unreadable') else 'unbound' if block.get('unbound')
                                     else 'set' if block.get('present') else 'not-set'),
                            'version':block.get('version'),'set_at':block.get('set_at')}
    except (OSError,ValueError):
        result['guidance']={'state':'unknown','version':None,'set_at':None}
    try:
        entry=path/'ONBOARDING.md'
        if entry.is_symlink():raise ValueError('symlink')
        present=entry.is_file() and bool(read_regular_text(entry).strip())
        result['onboarding']={'state':'set' if present else 'not-set',
                              'updated_at':(datetime.fromtimestamp(entry.stat().st_mtime,timezone.utc)
                                            .strftime('%Y-%m-%dT%H:%M:%SZ') if present else None)}
    except (OSError,ValueError,UnicodeError):
        result['onboarding']={'state':'unknown','updated_at':None}
    try:
        covers=scheduled_backup_covers(root,name)
    except OSError:
        covers=None
    # An operator's recorded statement that backups are scheduled elsewhere (kittrial-5bb.220
    # F1): it reads a found-nowhere answer done, but never a found-nowhere answer that was
    # not looked for. A found unit with an enabled timer still wins.
    note=read_backup_schedule_note(root)
    if covers is True:scheduled='covered'
    elif covers is None:scheduled='unknown'
    elif note is not None:scheduled='elsewhere'
    else:scheduled='not-covered'
    try:
        line=scheduled_backup_execstart(root)
        line_reason=None
    except ValueError as error:
        # The path systemd cannot name, in one sentence, so the page can say why it shows no line
        # (kittrial-5bb.220 review 2 item 2a).
        line=None
        line_reason=str(error)
    backup={'scheduled':scheduled,
            'elsewhere':(note['note'] if note else None),
            'elsewhere_at':(note['recorded_at'] if note else None),
            'elsewhere_by':(note['recorded_by'] if note else None),
            'line':line,'line_reason':line_reason,'last_run':None,
            # What can be pasted into a shell, beside the unit-file line that cannot (kittrial-5bb.200).
            'run_now':backup_now_command(root),
            'check':host_command(root,'backup-status','--require-complete')}
    try:
        directory=account_unit_dir(root)
        backup['unit_directory']=None if directory is None else str(directory)
    except OSError:
        backup['unit_directory']=None
    # The words every host command of this runtime begins with, for the steps an operator
    # does on the server.
    result['admin']=host_command(root)
    # The same for a coordination command (``coordination.py``, which takes ``--config``):
    # the merge-slot step's merge-create command begins this way (kittrial-5bb.202 rev-2).
    result['coordination']=coordination_command(root)
    # Why the schedule could not be checked, when it could not: this process runs under
    # the runtime's scoped home and was not told the account's own home (the service was
    # started without a usable HOME), or a unit file could not be read.
    if covers is None:
        backup['reason']='no-account-home' if account_unit_dir(root) is None else 'unreadable'
    try:
        record=read_backup_status(root)
        for item in record['projects']:
            if item['name']==name:
                backup['last_run']={'status':item['status'],'completed_at':item.get('completed_at'),
                                    'degraded':bool(item.get('degraded')),'scope':record.get('scope')}
                if item.get('reason'):
                    backup['last_run']['reason']=item['reason']
    except (ValueError,OSError):
        pass
    from requirement_baselines import pending_backup_message
    try:
        pending=pending_backup_message(path,name)
    except (ValueError,OSError):
        pending=None
    if pending:backup['baseline_stage']=pending
    result['backup']=backup
    # The project's merge slot, so the setup page can name a missing or damaged one as a
    # step (kittrial-5bb.202 item 2). Unknown when bd cannot say; never a write.
    result['merge_slot']=project_merge_slot_state(root,name,path)
    # The installation setting that accepts bound keys only (kittrial-5bb.196, slice 4). It is
    # one setting for the whole installation, reported here because this is where the setup
    # page and an operator ask; `enabled` is None with its own sentence when the file cannot be
    # read, so this part never fails the others (kittrial-5bb.118).
    try:
        enabled=bound_keys_only(root)
        result['bound_keys_only']={'enabled':enabled,
                                   'detail':BOUND_KEYS_ONLY_DETAIL_ON if enabled else BOUND_KEYS_ONLY_DETAIL_OFF}
    except (OSError,ValueError,RecursionError):
        # A deeply nested file must say unknown with a reason, not raise here (kittrial-5bb.196
        # review, item 3). RecursionError is not a ValueError.
        result['bound_keys_only']={'enabled':None,'detail':BOUND_KEYS_ONLY_DETAIL_UNKNOWN}
    # The three coordinator rules (kittrial-5bb.197, slices 6 and 7), in the same shape as
    # the bound-keys-only block: `enabled` is None with its own sentence when the file cannot
    # be read, so this part never fails the others (review request 01a12894, item 6).
    try:
        rules=coordinator_rules(root)
        on=[key for key in COORDINATOR_RULE_KEYS if rules[key]]
        result['coordinator_rules']={'enabled':bool(on),'rules':rules,
                                     'detail':(COORDINATOR_RULES_DETAIL_ON%', '.join(on)) if on
                                     else COORDINATOR_RULES_DETAIL_OFF}
    except (OSError,ValueError,RecursionError):
        result['coordinator_rules']={'enabled':None,'rules':None,'detail':COORDINATOR_RULES_DETAIL_UNKNOWN}
    # How full the server is (kittrial-5bb.118 part 2 revision): every project database on it
    # counts, and every bd write gets slower as they grow. The web service shows it to a
    # superuser only.
    try:
        import project_creation
        result['project_databases']=project_creation.server_usage(root)
    except (ValueError,OSError,RecursionError):
        # A deployment file that nests too deeply makes json.loads raise RecursionError, which is
        # not a ValueError: setup-status must answer `null` for this part (the sentence in
        # docs/OPERATIONS.md says so) and fail nothing else (kittrial-5bb.196 review, item 3).
        result['project_databases']=None
    # Why the web service may NOT register this project, or None (kittrial-5bb.149). The
    # endpoint serves a project whose creation record is damaged, so the register route no
    # longer learns of one from a refused read: it asks here. A sentence, never a path.
    try:
        import project_creation
        result['creation_record']=project_creation.registrable(root,name)
    except (ValueError,OSError):
        result['creation_record']='The creation record of project %s could not be checked; an operator must look at it first'%name
    return result

def _scheduled_backup_coverage_report(root,name):
    """(durably_covers_every_project, message) for the INSTALLED schedule.

    ``True`` only for a schedule that durably covers every project of this runtime: an
    ``admin.py ... backup --all`` unit. A unit that names projects individually —
    whether through ``admin.py ... backup PROJECT`` or through a long-sync wrapper's
    ``--project`` arguments — is reported as covering exactly those projects and no
    others, because the next project added would need another edit; a wrapper is never
    reported as something to replace with ``backup --all``, and a wrapper that names no
    project is not full coverage either.

    Every ``beads-*backup*.service`` unit installed for the account is read, not only
    the historical ``beads-backup.service``, and the report names the units it read and
    says that systemd drop-ins (``*.service.d/*.conf``) are not inspected. ``--all`` is
    never suggested next to named project lines (naming projects and ``--all`` in one
    command is refused). It is a report, not a gate: this never edits, installs or
    enables a unit.
    """
    directory=scheduled_backup_unit_dir()
    reason=None
    try:
        line=scheduled_backup_execstart(root)
    except ValueError as error:
        # A path systemd cannot name must not cut the whole report short (kittrial-5bb.220 review 2
        # item 2a): say so once, and print everything else.
        reason=str(error)
        line=None
    # The commands the schedule text carries, without the unit line: an installation whose path
    # systemd cannot name still gets the run-now and check commands (kittrial-5bb.251 item 4).
    commands_only=(f'To run a backup of every project now, as this account (a shell command):\n  '
                   f'{backup_now_command(root)}\n'
                   f'To check afterwards: `systemctl --user list-timers`, and\n  '
                   f'{host_command(root,"backup-status","--require-complete")}')
    # Every branch below that points the operator at the unit-file line uses ONE of these, so an
    # installation whose path systemd cannot name keeps the commands that do not need a line in
    # EVERY branch - it was only the branch with no unit installed at all that carried them, and
    # the others said "not a shell command:" with nothing after it, or "needs the line below" with
    # no line below (kittrial-5bb.251 item 4, review item 3c).
    if line:
        line_sentence='it is a line of the unit file, not a shell command:\n  %s'%line
        both=schedule_text(root)
    else:
        line_sentence=('no line for a schedule can be printed for this installation: %s. Install the schedule by '
                       'hand, or move the installation to a path systemd can name. The commands that do not need '
                       'one are:\n%s'%(reason,commands_only))
        both=('No line for a schedule can be printed for this installation: %s. Install the schedule by hand, or '
              'move the installation to a path systemd can name.\n%s'%(reason,commands_only))
    dropins=(f'Systemd drop-ins ({directory}/*.service.d/*.conf) are not inspected, so this reports the unit '
             f'files themselves.')
    # A unit file is not a schedule: an enabled timer must run it (kittrial-5bb.220 F4). A timer
    # file that cannot be read names no unit: without it the report below would claim "no enabled
    # timer runs them" where the read cannot support that, while the status for the same files says
    # could-not-check (kittrial-5bb.251 item 7d). So the unreadable ones are collected here and the
    # sentences that count timers use them (review item 3b).
    timer_unreadable=[]
    enabled=scheduled_backup_enabled_timer_targets(directory,unreadable=timer_unreadable)
    # What to say where a covering unit has no enabled timer to run it. When a timer file could
    # not be read it names no unit, so "no enabled timer runs them" would be a claim the read
    # cannot support while the status for the same files says could-not-check (kittrial-5bb.251
    # item 7d): the report says could-not-check too (review item 3b).
    if timer_unreadable:
        no_timer=('which of them an enabled beads-*backup*.timer runs could not be checked: %s could not be read. '
                  'Read the timer file(s) by hand, or record that backups are scheduled elsewhere.'
                  %'; '.join(escaped_text(path) for path in timer_unreadable))
    else:
        no_timer=('no enabled beads-*backup*.timer runs them, so they will not run. Install and enable a timer '
                  'for one, or record that backups are scheduled elsewhere.')
    paths=scheduled_backup_unit_paths()
    if not paths:
        if line:
            return False,(f'No installed scheduled backup unit matching beads-*backup*.service was found in '
                          f'{directory}, so no project of this runtime is on a schedule. A schedule that covers '
                          f'every project, including {name}, needs the line below.\n{both}')
        # ONE thing is said, not "needs the line below" and then "no line can be printed", and the
        # commands the schedule text carried are kept (kittrial-5bb.251 item 4).
        return False,(f'No installed scheduled backup unit matching beads-*backup*.service was found in '
                      f'{directory}, so no project of this runtime is on a schedule. No line for a schedule can '
                      f'be printed for this installation, so {name} cannot be put on one from here: {reason}\n'
                      f'{commands_only}')
    read=[];unreadable=[];durable=[];wrappers=[];named={};wrapper_projects={};foreign=[]
    for path in paths:
        try:text=path.read_text(encoding='utf-8')
        except (OSError,ValueError) as error:
            unreadable.append('%s (%s)'%(path,error));continue
        read.append(str(path))
        report=scheduled_backup_unit_report(text,root)
        if report['all_line']:durable.append(str(path))
        if report['wrapper']:
            wrappers.append(str(path))
            wrapper_projects[str(path)]=sorted(set(report['wrapper_projects']))
        if report['ours'] and not report['all_line']:
            named[str(path)]=sorted(set(report['named']))
        if report['other_runtime']:foreign.append(str(path))
    if durable:
        note=(' Read: '+', '.join(read)+'.') if read else ''
        if unreadable:note+=' Not readable: '+'; '.join(unreadable)+'.'
        scheduled=[path for path in durable if Path(path).name in enabled]
        if scheduled:
            return True,(f'The installed scheduled backup unit(s) read for this runtime cover every project, '
                          f'including {name}, so no change is needed (durable backup --all: '+', '.join(durable)+
                          ').'+note+' '+dropins)
        return False,(f'The installed scheduled backup unit(s) read for this runtime cover every project '
                      f'(durable backup --all: '+', '.join(durable)+f'), but '+no_timer+'\n{both}')
    covered=sorted({item for names in named.values() for item in names} |
                   {item for names in wrapper_projects.values() for item in names})
    individual=list(named)+list(wrapper_projects)
    if individual:
        note=' Read: '+', '.join(read)+'.'
        if foreign:note+=' Units for another runtime were also read and are not changed: '+', '.join(foreign)+'.'
        if unreadable:note+=' Not readable: '+'; '.join(unreadable)+'.'
        units=', '.join(individual)
        projectless=any(not projects for projects in wrapper_projects.values())
        # A named or wrapper line that covers this project only counts as a schedule when an
        # enabled timer runs its unit (kittrial-5bb.220 F4).
        covering_paths=[path for path,projects in {**named,**wrapper_projects}.items() if name in projects]
        covers_with_timer=any(Path(path).name in enabled for path in covering_paths)
        if name in covered:
            message=(f'The installed scheduled backup unit(s) read for this runtime already include {name} '
                     f'(projects: {", ".join(covered)}) at {units}, but they name projects individually, so the '
                     f'next project added needs the same edit.')
            if wrappers:
                message+=(f' The long-sync wrapper is the timeout-safe path and is not replaced; add a line naming '
                          f'the new project to the same wrapper schedule ({", ".join(wrappers)}). Do not combine '
                          f'named projects with --all in one command.')
            else:
                message+=(f' Replace that project list with the durable form (do not combine named projects with '
                          f'--all in one command); {line_sentence}')
            if not covers_with_timer:
                # Same rule as scheduled_backup_covers (kittrial-5bb.251 item 7d): a covering unit
                # with no enabled timer read for it is "not covered" only when every timer could be
                # read. One unreadable timer might be the one that runs it, so that is
                # could-not-check, and the report says so (review item 3b).
                if timer_unreadable:
                    message+=(' Which of them an enabled beads-*backup*.timer runs could not be checked: %s '
                              'could not be read; read the timer file(s) by hand, or record that backups are '
                              'scheduled elsewhere.'%'; '.join(escaped_text(path) for path in timer_unreadable))
                else:
                    message+=(' No enabled beads-*backup*.timer runs them, so they will not run; install and enable '
                              'a timer for one, or record that backups are scheduled elsewhere.')
            return False,message+note+' '+dropins
        message=(f'The installed scheduled backup unit(s) read for this runtime cover only '
                 f'{", ".join(covered) if covered else "no project"}, so they do not include {name}.')
        if wrappers:
            if projectless:
                message+=(f' The long-sync wrapper names no project, so it is not coverage of {name}; add a line '
                          f'naming each project, including {name}, to the same wrapper schedule '
                          f'({", ".join(wrappers)}). Do not combine named projects with --all in one command.')
            else:
                message+=(f' The long-sync wrapper is the timeout-safe path and is not replaced; add a line naming '
                          f'{name} to the same wrapper schedule ({", ".join(wrappers)}). Do not combine named '
                          f'projects with --all in one command.')
        else:
            message+=(f' Add {name} there, or replace the project list with the durable form (do not combine named '
                      f'projects with --all in one command); {line_sentence}')
        return False,message+note+' '+dropins
    details=[]
    if foreign:details.append('these units do not back up this runtime: '+', '.join(foreign))
    if unreadable:details.append('could not be read: '+'; '.join(unreadable))
    if not read:
        return False,(f'The installed scheduled backup unit(s) found in {directory} could not be read ('
                      +'; '.join(unreadable)+f'), so schedule coverage of {name} cannot be confirmed. Use a '
                      f'schedule that covers every project.\n{both}')
    return False,(f'The installed scheduled backup unit(s) read ('+', '.join(read)+f') do not cover {name}'
                  +(' ('+'; '.join(details)+')' if details else '')
                  +('. A schedule that covers every project needs the line below. ' if line else
                    '. A schedule that covers every project cannot be installed from here: %s. '%reason)
                  +dropins+f'\n{both}')

def scheduled_backup_coverage(root,name):
    """The report :func:`_scheduled_backup_coverage_report` builds, with the operator's note.

    The note is the operator's own statement that backups are scheduled elsewhere. It is shown
    on the set-up page, and it must be shown where add-project prints this report too
    (kittrial-5bb.251 item 7c: add-project did not read it). The report has several returns, so
    the sentence is added here, once, rather than in each of them.
    """
    covered,message=_scheduled_backup_coverage_report(root,name)
    recorded=read_backup_schedule_note(root)
    if recorded:
        # The three values come from a file an operator (or a mistake) can edit by hand, and
        # add-project prints this report on the terminal where admin.py ran: printed raw, ESC in
        # one rewrote the line it was shown on and a bidi override reordered it (kittrial-5bb.251
        # item 1). The reader refuses those characters and this escapes and bounds what it returns,
        # so neither the terminal nor the page can be rewritten by the file's contents.
        message=('%s\nAn operator recorded on this server that backups are scheduled elsewhere: "%s" '
                 '(by %s at %s).'%(message,audit_field(recorded['note']),
                                    audit_field(recorded['recorded_by']),
                                    audit_field(recorded['recorded_at'])))
    return covered,message

#: Where ``retire-project`` moves a project directory, and its append-only journal.
RETIRED_DIR='retired'
RETIRE_JOURNAL='journal.jsonl'
#: The receipt journals whose ``pending`` entries are reservations still in flight.
RESERVATION_JOURNALS=('.coordination-requests','.requirement-requests','.handoff-requests',
                      '.reference-requests','.proposal-requests','.capability-requests','.interface-requests','.interface-transitions',
                      '.open-item-requests','.requirement-owner-requests')

def retired_entries(root):
    """``[(project name, entry directory name)]`` for every retired project, sorted.

    An entry is ``retired/<name>-<UTC stamp>``, exactly what ``retire-project`` creates;
    anything else in that directory is ignored. Read-only.
    """
    base=root/RETIRED_DIR
    if base.is_symlink() or not base.is_dir():return []
    found=[]
    for path in sorted(base.iterdir(),key=lambda item:item.name):
        match=re.fullmatch(r'([a-z][a-z0-9]{1,23})-[0-9]{8}T[0-9]{6}Z',path.name)
        if match and path.is_dir() and not path.is_symlink():found.append((match.group(1),path.name))
    return found

def refuse_retired_name(root,name):
    """A retired name is never reused: its Dolt database is still on the server, so a new
    project of that name would silently adopt it."""
    if (root/RETIRED_DIR).is_symlink():
        # retired_entries sees nothing through a symlink, so no name could be checked.
        raise ValueError('The %s directory is a symlink, so retired project names cannot be checked; replace '
                         'it with a real directory before adding or restoring a project.'%RETIRED_DIR)
    held=[entry for project,entry in retired_entries(root) if project==name]
    if held:
        raise ValueError('Project name %s is retired (%s/%s): its database is still on the server, so the '
                         'name is not reused. Choose another name.'%(name,RETIRED_DIR,held[-1]))

#: The marker ``restore-new`` leaves in the destination from the moment it exists until the restore has put the
#: tracker, the coordination files and the journals in it, i.e. until ``finish_restore`` reaches the merge-slot
#: step (kittrial-5bb.500 F4). ``backup_project`` refuses a project that carries it, so a half
#: restore is recorded incomplete by ``backup --all`` and fails ``backup-status --require-complete``,
#: as the restore notice says. ``retire-project`` moves the directory, marker and all.
RESTORE_INCOMPLETE_MARKER='.restore-incomplete'

def restore_lock_path(root,name):
    """The lock ``restore-new`` holds for its DESTINATION for its whole run.

    A separate file from ``backups/NAME.lock``: restore-new's own ``add-project`` step
    takes that one for the first backup, and a second flock of it from the same process
    would block for ever. ``retire-project`` tests this lock without waiting.
    """
    validate_name(name)
    return root/'backups'/(name+'.restore.lock')

def write_restore_marker(root,destination,source):
    """Leave ``RESTORE_INCOMPLETE_MARKER`` in the destination (atomic, mode 0600): see the constant."""
    path=project_dir(root,destination)/RESTORE_INCOMPLETE_MARKER
    atomic_private_write(path,json.dumps({'schema_version':1,'restore_of':source,'started_at':utc_stamp()},sort_keys=True)+'\n')

def clear_restore_marker(root,destination):
    """Remove the marker once ``finish_restore`` has succeeded. A marker that is already gone is fine."""
    try:
        (project_dir(root,destination)/RESTORE_INCOMPLETE_MARKER).unlink()
    except FileNotFoundError:
        pass

#: Ceiling for each SQL probe ``retire-project`` sends the Dolt server. Retire holds the
#: restore, backup and coordination locks while it probes, so a frozen server must not
#: hold them forever; no answer in this time is "could not be checked".
RETIRE_PROBE_TIMEOUT=15

def retire_findings(root,name):
    """What ``retire-project`` checks before it moves a project. Never raises.

    The rule is fail-closed (kittrial-5bb.85 review 01a10219): what cannot be read is
    treated as the dangerous answer.

    * ``metadata`` is ``project_metadata_state``'s answer. bd runs only for ``server``
      (review 01a1026a): with ``unreadable`` nothing is known and bd would create an
      embedded database inside the project, so ``bd`` is ``unreachable``. With ``absent``,
      the same-named server database is checked directly before treating bd as uninitialized.
    * ``bd`` is ``reads`` (bd lists the project; ``issues`` counts what it holds besides
      its merge slot), ``rejects`` (the server answers and bd refuses the project, which
      is what a stopped restore leaves) or ``unreachable`` (the Dolt server, or bd
      itself, could not be reached or did not answer within ``RETIRE_PROBE_TIMEOUT``, so
      nothing is known: the project may be a healthy tracker).
    * ``merge_slot`` is ``held``, ``free``, ``missing``, ``unreadable`` (bd reads the
      project but not its slot, or nothing could be reached: treated as held) or
      ``not-applicable`` (bd rejects the project, so nothing holds a slot through it).
    * ``pending_reservations`` counts pending receipts per request journal, and
      ``unreadable_reservations`` the receipts that could not be read (treated as pending).
    * ``server_database`` and ``server_database_issues`` report the direct server check
      used when metadata is absent; an unreadable count is treated as a blocker.
    * ``backup_pair`` and ``last_backup_run`` are reported for the journal; they no longer
      decide anything, because a healthy project whose last backup failed is still a
      healthy project.
    """
    path=project_dir(root,name)
    complete,reason=backup_pair_state(root,name)
    recorded=None
    try:
        recorded=next((entry['status'] for entry in read_backup_status(root)['projects']
                       if entry['name']==name),None)
    except (OSError,ValueError,KeyError,TypeError):pass
    metadata=project_metadata_state(root,name)
    server='not-used'
    server_database='not-checked';server_database_issues=None
    if metadata=='server':
        try:
            sql(root,'SELECT 1;',timeout=RETIRE_PROBE_TIMEOUT);server='up'
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,KeyError,TypeError):
            server='unreachable'
    elif metadata=='absent':
        try:
            database=server_database_name(root,name)
            server='up';server_database='present' if database is not None else 'absent'
        except csv.Error:
            server='up';server_database='unreadable';database=None
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,KeyError,TypeError,
                RecursionError):
            server='unreachable';server_database='unreadable';database=None
        if server_database=='present':
            try:server_database_issues=server_database_issue_count(root,database,name)
            except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,KeyError,TypeError,
                    csv.Error,RecursionError):
                server_database='unreadable'
    bd='unreachable';issues=None;holder=None;slot='unreadable'
    if metadata=='absent':
        if server=='up':bd='uninitialized';slot='not-applicable'
    elif server=='up':
        try:
            rows=json.loads(run_bd(root,name,['list','--all','--limit','0','--json']) or '[]')
            if not isinstance(rows,list):raise ValueError('unexpected list output')
            bd='reads';issues=sum(1 for row in rows if not (isinstance(row,dict) and row.get('id')==name+'-merge-slot'))
        except (subprocess.CalledProcessError,ValueError,TypeError,RecursionError):
            bd='rejects';slot='not-applicable'
        except (subprocess.TimeoutExpired,OSError):
            bd='unreachable'
    if bd=='reads':
        try:
            state=json.loads(run_bd(root,name,['merge-slot','check','--json']) or 'null')
            if isinstance(state,dict) and 'available' in state and not state.get('error'):
                holder=state.get('holder');slot='held' if holder else 'free'
            elif isinstance(state,dict):slot='missing'
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,TypeError,RecursionError):pass
    pending={};unreadable={}
    for journal in RESERVATION_JOURNALS:
        directory=path/journal
        if not directory.exists() and not directory.is_symlink():continue
        if directory.is_symlink() or not directory.is_dir():
            unreadable[journal]=unreadable.get(journal,0)+1;continue
        for receipt in directory.glob('*.json'):
            try:
                status=json.loads(read_regular_text(receipt))['status']
                if not isinstance(status,str):raise ValueError('status')
                if status=='pending':pending[journal]=pending.get(journal,0)+1
            except (OSError,ValueError,KeyError,TypeError):
                unreadable[journal]=unreadable.get(journal,0)+1
    try:initialized=(path/'.beads'/'metadata.json').is_file()
    except OSError:initialized=False   # .beads itself cannot be entered: `metadata` says unreadable
    return {'initialized':initialized,'metadata':metadata,'server':server,'bd':bd,
            'issues':issues,
            'server_database':server_database,'server_database_issues':server_database_issues,
            'backup_pair':'complete' if complete else reason,'last_backup_run':recorded,
            'merge_slot':slot,'merge_slot_holder':holder,'pending_reservations':pending,
            'unreadable_reservations':unreadable}

def retire_blockers(findings):
    """Why a retire needs ``--force``, in the operator's words; empty when it does not."""
    counts=lambda found:', '.join('%d in %s'%(count,journal) for journal,count in sorted(found.items()))
    blockers=[]
    if findings.get('metadata')=='unreadable':
        blockers.append('its .beads/metadata.json is there but could not be read, or does not record the Dolt '
                        'server coordinates with dolt_mode "server", so the project could not be checked: it may be a healthy tracker')
    elif findings['bd']=='unreachable':
        blockers.append('the Dolt server (or bd) could not be reached, so the project could not be checked: it '
                        'may be a healthy tracker')
    elif findings['bd']=='reads' and findings['issues']:
        blockers.append('bd reads it and it holds %d issue(s), so it looks like a working tracker'%findings['issues'])
    if findings.get('server_database')=='unreadable' and findings.get('server')=='up':
        blockers.append('its same-named server database could not be checked for issues, so it may be a healthy '
                        'tracker')
    elif findings.get('server_database_issues') is not None and findings['server_database_issues']>0:
        blockers.append('its same-named server database holds %d issue(s), so it looks like a working tracker'
                        %findings['server_database_issues'])
    if findings['merge_slot']=='held':
        blockers.append('its merge slot is held by %s'%findings['merge_slot_holder'])
    elif findings['merge_slot']=='unreadable':
        blockers.append('its merge slot could not be read, so it is treated as held')
    if findings['pending_reservations']:
        blockers.append('it has pending reservations (%s)'%counts(findings['pending_reservations']))
    if findings['unreadable_reservations']:
        blockers.append('its reservations could not all be read, so they are treated as pending (%s)'
                        %counts(findings['unreadable_reservations']))
    return blockers

def retire_project(root,name,actor,reason,force=False,creation_locked=False):
    """Retire one project: move its directory aside. Nothing is deleted.

    For a project a stopped ``restore-new`` left behind, or a drill project. One rename
    moves ``projects/NAME`` to ``retired/NAME-<UTC stamp>``, so the project is no longer
    initialized: the backup gate stops counting it and the endpoint answers
    "Unknown/uninitialized project". ``backups/`` is never touched (this project's or any
    other's) and the Dolt database is not dropped; moving the directory back undoes it.
    The name stays reserved (``refuse_retired_name``).

    Refused, naming what was found, unless ``force`` (``retire_blockers``): bd reads the
    project and it holds issues; missing metadata hides a same-named server database with
    issues; the server or issue count could not be checked; its merge slot is held or could
    not be read; it has pending reservations or receipts that could not be read. Refused
    even with ``force`` while a ``restore-new`` into the name is running. The operator
    allowlist is checked first, strictly. Both steps are journaled in ``retired/journal.jsonl``
    (intent before the move, the result after it).

    It holds the project creation lock (kittrial-5bb.118 part 2, review 01a109cc), without
    waiting: retiring under a creation in flight pulled the directory away from it, and the
    creation then deleted the record this had just marked. ``creation_locked`` is for
    ``remove-creation``, which holds that lock already.
    """
    import fcntl
    from keyed_records import require_configured_operator
    require_configured_operator(actor,operators(root,strict=True),'retire a project')
    import project_creation
    # Where no creation was ever started there is no lock to take, and a refusal must leave
    # nothing behind, not even the lock file.
    if not creation_locked and project_creation.records_dir(root).is_dir():
        try:
            with project_creation.creation_lock(root,wait=0):
                return retire_project(root,name,actor,reason,force=force,creation_locked=True)
        except project_creation.Busy:
            raise ValueError('Refusing to retire %s: a project is being created on this server (%s). Wait for it '
                             'to finish, then retry. Nothing was changed.'
                             %(name,project_creation.running_name(root) or 'unknown')) from None
    path=project_dir(root,name)
    if not path.is_dir():raise ValueError('Unknown project: there is no projects/%s'%name)
    if not isinstance(reason,str) or not reason.strip():raise ValueError('A reason is required')
    if (root/RETIRED_DIR).is_symlink():raise ValueError('The retired directory must not be a symlink')
    (root/'backups').mkdir(exist_ok=True)
    # A restore-new into this name holds this lock for its whole run. It is tested without
    # waiting and it is NOT overridden by --force: retiring under a running restore pulls
    # the destination away from it.
    with restore_lock_path(root,name).open('a') as restoring:
        try:
            fcntl.flock(restoring,fcntl.LOCK_EX|getattr(fcntl,'LOCK_NB',4))
        except (BlockingIOError,PermissionError):
            raise ValueError('Refusing to retire %s: a restore-new into it is running. Wait for it to finish (or '
                             'stop it), then retry. Nothing was changed.'%name) from None
        with backup_lock(root,name):
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                findings=retire_findings(root,name)
                blockers=retire_blockers(findings)
                if blockers and not force:
                    raise ValueError('Refusing to retire %s: %s. Nothing was changed. Resolve that first, or pass '
                                     '--force to retire it anyway.'%(name,'; '.join(blockers)))
                entry='%s-%s'%(name,time.strftime('%Y%m%dT%H%M%SZ',time.gmtime()))
                destination=root/RETIRED_DIR/entry
                (root/RETIRED_DIR).mkdir(mode=0o700,exist_ok=True)
                if destination.exists():raise ValueError('A retired entry %s already exists; retry in a second'%entry)
                record={'project':name,'actor':actor,'reason':reason.strip(),'forced':bool(force),
                        'overrode':blockers,'findings':findings,'destination':'%s/%s'%(RETIRED_DIR,entry)}
                append_retire_journal(root,dict(record,event='intent',at=utc_stamp()))
                try:
                    os.rename(path,destination)
                except OSError as error:
                    # The intent line must not stand alone: record that nothing moved.
                    append_retire_journal(root,dict(record,event='failed',at=utc_stamp(),
                                                    error=error.__class__.__name__+': '+str(error.strerror or error)))
                    raise ValueError('Could not move projects/%s to %s/%s (%s). Nothing was changed; %s must be a real '
                                     'directory on the same filesystem as projects/.'
                                     %(name,RETIRED_DIR,entry,error.strerror or error.__class__.__name__,RETIRED_DIR)) from None
            append_retire_journal(root,dict(record,event='retired',at=utc_stamp()))
    # A web-started creation that stopped half way and is retired here holds its
    # creator's place no longer (kittrial-5bb.118 part 2). The name stays retired.
    import project_creation
    try:
        if project_creation.mark_removed(root,name,actor):record['creation']='removed'
    except (ValueError,OSError):
        pass
    return record

def append_retire_journal(root,record):
    """Append one line to ``retired/journal.jsonl`` (0600), flushed to disk."""
    path=root/RETIRED_DIR/RETIRE_JOURNAL
    if path.is_symlink():raise ValueError('The retire journal must not be a symlink')
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    with os.fdopen(fd,'a',encoding='utf-8') as handle:
        handle.write(json.dumps(record,sort_keys=True,ensure_ascii=False)+'\n')
        handle.flush();os.fsync(handle.fileno())

PROJECT_SETTINGS=[('no-git-ops','true'),('dolt.auto-push','false'),('dolt.auto-commit','on'),('backup.git-push','false')]

#: What ``bd init`` runs while it makes a project. ``bd init`` creates the project's
#: git repository, so a host without git fails part way through and used to leave a
#: half-made ``projects/NAME`` that the next ``add-project`` reads as "already exists"
#: and that ``backup --all`` cannot see. The list is deliberately small: each entry is
#: a program the kit has watched a plain install need, and the check runs before
#: anything is created.
BD_INIT_TOOLS=('git',)

def missing_bd_init_tools(root):
    """The programs ``bd init`` needs that are not on the runtime's PATH, in order.

    The PATH is composed as ``environment`` composes it - the runtime's own ``bin``
    first, then the caller's PATH - without reading the runtime's private config, so
    the check works before a runtime exists.
    """
    from shutil import which
    path=str(Path(root)/'bin')+os.pathsep+os.environ.get('PATH','')
    return [name for name in BD_INIT_TOOLS if which(name,path=path) is None]

def require_bd_init_tools(root):
    """Refuse, before anything is created, when a program ``bd init`` needs is missing.

    The sentence names what is missing so an operator can install it; the caller has
    not created the project directory yet, so a refusal leaves nothing behind.
    """
    missing=missing_bd_init_tools(root)
    if missing:
        names=' and '.join(missing)
        raise ValueError('This host has no %s on PATH, which bd init needs to create a project. '
                         'Install %s and run this command again; no project was created.'%(names,names))

def require_creatable_project(root,name):
    """The checks a creation needs before anything is made; returns the project directory.

    ``add-project`` runs this before it writes its creation record, and
    ``initialize_project`` runs it again: every refusal here must leave no directory, no
    database and no record, so the operator's route never has to take a record back
    (kittrial-5bb.176). The order is the order ``add-project`` has always used.
    """
    import project_creation
    path=project_dir(root,name)
    if name in project_creation.RESERVED_NAMES:
        raise ValueError('Project name %s is used by the database server itself: choose another name'%name)
    refuse_retired_name(root,name)
    if path.exists() and any(path.iterdir()): raise ValueError('Project already exists; use it rather than initializing again')
    require_bd_init_tools(root)
    # The deployment configuration is read before anything is created (kittrial-5bb.173
    # item 1): a missing file or a dangling link used to raise FileNotFoundError after
    # ``projects/NAME`` had been made, and left that empty folder behind. One sentence,
    # nothing left. A directory or a FIFO in its place is already one line (ConfigurationUnreadable).
    try:
        document = config(root)
    except FileNotFoundError:
        raise ValueError('Deployment is not installed; run install first. No project was created.') from None
    except OSError as error:
        raise ValueError('This host cannot read the deployment configuration %s (%s). '
                         'Fix that file and run this command again; no project was created.'
                         % (root/'deployment.private.json', error.strerror or error)) from None
    except ValueError:
        raise
    if not isinstance(document, dict):
        raise ValueError('Deployment configuration %s is not a JSON object. Fix that file and run '
                         'this command again; no project was created.' % (root/'deployment.private.json'))
    port = document.get('port')
    # isinstance(True, int) is true: a bool is not a port (review 01a1288a).
    # ASCII digits only, at most five characters (F3): str.isdigit() accepts superscripts
    # and non-ASCII digits, and int() of a 5000-digit string raises its own ValueError.
    usable = ((type(port) is int and 1 <= port <= 65535)
              or (isinstance(port, str) and 1 <= len(port) <= 5
                  and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535))
    if not usable:
        raise ValueError('Deployment configuration %s has no usable port. Fix that file and run '
                         'this command again; no project was created.' % (root/'deployment.private.json'))
    return path

def initialize_requirements_governance(root,name):
    """Only a durable, unfinished creation may install the new-project default."""
    import project_creation
    import requirement_governance
    record=project_creation.read_record(root,name)
    if record is None or record['state'] not in ('started','incomplete'):
        raise ValueError('Requirements governance initialization needs an unfinished project creation')
    if record.get('requirements_governance') != 'simple':
        return requirement_governance.current(project_dir(root,name),name)
    # Host creations predate operation_id; their durable start identity is stable
    # across finish-project, unlike the mutable stage and last-error fields.
    operation=record.get('operation_id') or content_hash({
        'project':name,'by':record['by'],'started_at':record['started_at']})
    return requirement_governance.initialize(project_dir(root,name),name,record['by'],operation)

def initialize_project(root,name,stage=None):
    """The work of ``add-project``: database, settings, backup target, merge slot, first backup.

    ``add-project`` calls this and then prints its advice. The web service's project
    creation calls it through ``project_creation.create`` (kittrial-5bb.118 part 2), which
    passes ``stage`` to record which step was running if the work stops.
    """
    at=stage or (lambda label:None)
    path=require_creatable_project(root,name)
    # Deliberately NO clean-up of a failed creation here. An earlier revision removed
    # ``projects/NAME`` whenever ``.beads/metadata.json`` was not there yet, so that a
    # failed creation would "leave nothing". The review (kittrial-5bb.162 items
    # cleanup-deletes-concurrent-creation and cleanup-hides-half-made-database) showed
    # that was worse than main in two ways: it deleted a directory a concurrent
    # ``add-project NAME`` was still filling (both calls then failed and the database
    # stayed on the server), and when ``bd init`` was killed part way it hid a
    # half-made database - the directory went while the database stayed, so the web
    # route answered "nothing was made" and every retry then failed on the half-made
    # database. A failure here now leaves the directory exactly as the failure left it,
    # which is how main behaves and what docs/HTTP_DEPLOYMENT.md describes.
    # ``project_creation.work`` is the web path's own, older clean-up and is unchanged:
    # under the creation lock it ``rmdir``s only a genuinely empty directory (and
    # tolerates failure), so it cannot remove another creation's work.
    path.mkdir(exist_ok=True)
    cfg=config(root)
    at('init')
    run_bd(root,name,['init','--server','--external','--server-host','127.0.0.1','--server-port',str(cfg['port']),
                      '--server-user','root','--prefix',name,'--database',name,'--skip-agents','--skip-hooks','--non-interactive'])
    at('configure')
    for key,value in PROJECT_SETTINGS:
        run_bd(root,name,['config','set',key,value])
    at('requirements-governance')
    initialize_requirements_governance(root,name)
    at('backup-target')
    run_bd(root,name,['backup','init',str(root/'backups'/name)])
    at('merge-slot')
    provision_merge_slot(root,name)
    at('first-backup')
    backup_project(root,name)

def finish_project_steps(root,name):
    """Complete an initialized project whose creation stopped: every step is safe to repeat.

    The settings are set again, the backup target is initialized only if it is not there
    yet, the merge slot is created only if missing, and a backup is taken.
    """
    path=project_dir(root,name)
    if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
    for key,value in PROJECT_SETTINGS:
        run_bd(root,name,['config','set',key,value])
    initialize_requirements_governance(root,name)
    target=root/'backups'/name
    if not (target.is_dir() and any(target.iterdir())):
        run_bd(root,name,['backup','init',str(target)])
    provision_merge_slot(root,name)
    backup_project(root,name)

def add_project(root,name,requirements_default=True):
    """Initialize one project, provision its merge slot and back it up once.

    The operator's route keeps the same creation record the web route keeps
    (``project_creation``, kittrial-5bb.176): a run that stops after ``bd init`` leaves an
    ``incomplete`` record, so ``finish-project`` and ``remove-creation`` act on it instead
    of refusing with "no project creation record", and a re-run that meets one is told
    those two commands rather than only "Project already exists".

    The schedule guidance this prints (``scheduled_backup_coverage``) is deliberately
    CONSERVATIVE about a unit whose ``ExecStart`` runs the backup through ``sh -c``: such a
    line is reported as not backing up this runtime, because only a recognised ``admin.py``
    or long-sync-wrapper command line can be attributed to this runtime with certainty. A
    ``sh -c`` line may well run our ``admin.py backup --all``, but proving that means
    parsing a shell command inside a shell command, and a wrong "already covered" answer
    would leave a project silently off the schedule. Reporting it as uncovered is the safe
    direction: it can only prompt an operator to double-check, never hide a gap. This is a
    deliberate choice, not a missed case, and it never edits, installs or enables a unit.
    """
    import project_creation
    try:
        if requirements_default:
            project_creation.host_create(root,name,initialize_project,require_creatable_project)
        else:
            project_creation.host_create(root,name,initialize_project,require_creatable_project,
                                         requirements_default=False)
    except ValueError as error:
        # A name held by a creation that stopped is not a dead end: the record names the
        # commands that act on it (kittrial-5bb.176).
        hint=project_creation.unfinished_sentence(root,name) if 'Project already exists' in str(error) else ''
        if hint:raise ValueError('%s %s'%(error,hint)) from None
        raise
    print(f'Created project {name}')
    print(scheduled_backup_coverage(root,name)[1])
    print(worker_client_setup(root,name))

@contextmanager
def backup_lock(root,name):
    import fcntl
    validate_name(name)
    with (root/'backups'/(name+'.lock')).open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield

# The idempotency journals of the accepted record designs (kittrial-5bb.64, the
# shared slice 0): .41 `.reference-requests`, .58 `.proposal-requests` and .60
# `.capability-requests`. No writer exists in this kit, but a backup taken by a
# later slice must restore here (a rollback target), so each is whitelisted,
# backed up, and validated with its frozen receipt schema before any write.
# kittrial-5bb.126 (open items design, slice 0) adds `.open-item-requests`, which no
# kit writes yet either. The host-issued `.owner-answers` journal is not a receipt
# journal: see OWNER_ANSWERS_JOURNAL.
INTERFACE_SSH_PROVENANCE='.interface-ssh-provenance'
RECORD_JOURNALS=('.reference-requests','.proposal-requests','.capability-requests','.interface-requests','.interface-transitions','.open-item-requests','.requirement-owner-requests',INTERFACE_SSH_PROVENANCE)
#: The host-issued owner answer and owner decision journal of the open items design
#: (kittrial-5bb.126, slice 0). Nothing writes it yet. It is backed up when present and
#: validated by its reader's own validator, open_items.validate_owner_entry, exactly
#: like `.integration-reverts`.
OWNER_ANSWERS_JOURNAL='.owner-answers'
#: Every directory inside one project this kit writes through the shared ``atomic`` form
#: (a unique ``<name>.tmp-<pid>-<hex>`` temporary beside the target), so a cut can leave
#: one behind. ``'.'`` is the project directory itself, where the single-file records
#: leave their temporary (.sessions.json, .merge-context.json, the guidance pair); the
#: rest are the one-file-per-key and cache families. A family whose writer uses the
#: private ``mode=`` form (``.web-lifecycle-marks``) is named too; its fixed
#: ``<name>.tmp`` does not match the sweep's shape, so sweeping it is a no-op.
ATOMIC_SWEEP_DIRECTORIES=('.',)+RESERVATION_JOURNALS+( '.handoffs','.handoff-recoveries',
    '.requirement-backfills','.integration-reverts','.assignee-followons','.lane-fault-clears','.lifecycle-voids',
    '.web-lifecycle-marks','.history-snapshots',OWNER_ANSWERS_JOURNAL,'.delegations','.decision-attests',
    INTERFACE_SSH_PROVENANCE)

def sweep_project_temporaries(root,name,*,dry_run=False,min_age_seconds=None):
    """Sweep the project directory and every atomic family in it; never touches a live write.

    The bound (``coordination.TEMPORARY_MIN_AGE_SECONDS`` by default) is what makes this
    safe beside a running service: a writer renames its temporary within one write, so an
    old file is a crash's leftover. Only the project's own directory and its family
    subdirectories (``ATOMIC_SWEEP_DIRECTORIES``) are swept, and nothing is read or
    rewritten. A directory that does not exist contributes nothing. Returns the names
    removed per directory, keyed by ``'.'`` for the project directory.
    """
    from coordination import sweep_temporaries, TEMPORARY_MIN_AGE_SECONDS
    path=project_dir(root,name)
    if not (path/'.beads'/'metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
    if min_age_seconds is None:min_age_seconds=TEMPORARY_MIN_AGE_SECONDS
    swept={}
    for directory in ATOMIC_SWEEP_DIRECTORIES:
        swept[directory]=sweep_temporaries(path/directory,min_age_seconds=min_age_seconds,dry_run=dry_run)
    return {'project':name,'dry_run':bool(dry_run),'min_age_seconds':min_age_seconds,
            'directories':list(ATOMIC_SWEEP_DIRECTORIES),'swept':swept,
            'removed_total':sum(len(names) for names in swept.values())}

def validate_record_receipt(name,record):
    """Frozen slice-0 receipt schema for one record-journal entry.

    The schema is requirement_records.validate_receipt's (.41 10.3, .58 8.4, .60 9):
    a 64-hex `sha256`, a known `status`, optional nonempty `actor`/`id`, an optional
    `revision >= 1` and an optional bound `acceptance`. It is a validated minimum,
    not a closed set: unknown keys (.58's `operation`, .60's batch `operation_id` and
    `key`) are read, never refused. .58 additionally freezes `operation` as a
    nonempty string when present.
    """
    if name.startswith(INTERFACE_SSH_PROVENANCE+'/'):
        from jjbp_interface_drafts import validate_entry
        return validate_entry(record,name.partition('/')[2])
    from requirement_records import validate_receipt
    validate_receipt(record)
    if name.startswith('.interface-transitions/'):
        from interface_records import validate_transition
        validate_transition(record)
        if name!='.interface-transitions/'+content_hash({'operation_id':record['operation_id']})+'.json':
            raise ValueError('Interface transition receipt path mismatch')
    if name.startswith('.requirement-owner-requests/'):
        from requirement_http import validate_receipt as validate_owner_receipt
        validate_owner_receipt(record)
        if 'owner_state' in record and name != '.requirement-owner-requests/' + content_hash(
                {'operation_id': record['owner_state']['operation_id']}) + '.json':
            raise ValueError('Owner terminal receipt path mismatch')
        if 'owner_decision' in record and name != '.requirement-owner-requests/' + content_hash(
                {'operation_id': record['owner_decision']['operation_id']}) + '.json':
            raise ValueError('Owner decision receipt path mismatch')
        if 'release_history' in record and name != '.requirement-owner-requests/' + content_hash(
                {'operation_id': record['release_history'][0]['operation_id']}) + '.json':
            raise ValueError('Owner release receipt path mismatch')
    if name.startswith('.proposal-requests/') and 'operation' in record and (
            not isinstance(record['operation'],str) or not record['operation'].strip()):
        raise ValueError('Invalid proposal receipt operation')
    return record

def validate_coordination_files(files):
    if not isinstance(files,dict):raise ValueError('Invalid coordination files map')
    for name,record in files.items():
        quarantine = isinstance(name,str) and re.fullmatch(r'\.feedback\.jsonl\.(?:[a-f0-9]{16}|[a-f0-9]{64})\.incomplete',name)
        journal = isinstance(name,str) and re.fullmatch(r'(?:\.coordination-requests|\.handoffs|\.handoff-requests|\.handoff-recoveries|\.requirement-requests|\.requirement-owner-requests|\.requirement-backfills|\.integration-reverts|\.assignee-followons|\.lane-fault-clears|\.delegations|\.lifecycle-voids|\.web-lifecycle-marks|\.reference-requests|\.proposal-requests|\.capability-requests|\.interface-requests|\.interface-transitions|\.open-item-requests|\.owner-answers|\.decision-attests)/[a-f0-9]{64}\.json',name)
        if isinstance(name,str) and name.startswith(INTERFACE_SSH_PROVENANCE+'/'):
            journal = re.fullmatch(r'[a-f0-9]{64}\.json',name.partition('/')[2])
        baseline = isinstance(name,str) and name.startswith('.requirements-baselines/')
        if name not in ('.merge-context.json','.claiming.json','ONBOARDING.md','GUIDANCE.md','.guidance.json','.guidance-clear.json','.sessions.json','.feedback.jsonl','.requirements-governance.json','.requirements-governance-source.json','.lifecycle-voids-manifest.json','.web-lifecycle-marks-manifest.json','.lifecycle-void-abandons.json') and not quarantine and not journal and not baseline:raise ValueError('Invalid coordination backup path')
        if not isinstance(record,dict):raise ValueError('Invalid coordination record')
        if name=='.sessions.json':
            from sessions import validate
            validate(record)
        if name.startswith('.handoffs/'):
            from handoff import validate_receipt
            validate_receipt(record)
            if name!='.handoffs/'+content_hash({'operation_id':record['identity']['payload']['operation_id']})+'.json':raise ValueError('Handoff receipt path mismatch')
        if name.startswith('.handoff-requests/'):
            from handoff import validate_request_record
            validate_request_record(record)
            if name!='.handoff-requests/'+content_hash({'request_id':record['request_id']})+'.json':
                raise ValueError('Handoff request path mismatch')
        if name.startswith('.handoff-recoveries/'):
            from handoff import validate_recovery
            validate_recovery(record)
            if name!='.handoff-recoveries/'+content_hash({'request_id':record['request_id']})+'.json':raise ValueError('Handoff recovery path mismatch')
        if name.startswith('.requirement-requests/'):
            from requirement_records import validate_receipt
            validate_receipt(record)
        if name.startswith('.requirement-backfills/'):
            from requirement_records import validate_receipt
            validate_receipt(record,backfill=True)
        if name.startswith(tuple(journal+'/' for journal in RECORD_JOURNALS)):
            validate_record_receipt(name,record)
        if name.startswith('.integration-reverts/'):
            # The host-issued revert journal (kittrial-5bb.52 P1). Its record shape
            # and its <sha256>.json path/hash binding are validated by the reader's
            # own validator, so a backup can never carry an entry the reader would
            # have to guess about.
            from review_workflow import JOURNAL_DIR, validate_revert_journal_entry
            validate_revert_journal_entry(record,name.partition('/')[2])
            if not name.startswith(JOURNAL_DIR+'/'):raise ValueError('Invalid coordination backup path')
        if name.startswith(OWNER_ANSWERS_JOURNAL+'/'):
            from open_items import validate_owner_entry
            validate_owner_entry(record,name.partition('/')[2])
        if name.startswith('.assignee-followons/'):
            # The host-issued assignee follow-on journal (kittrial-5bb.343). Its
            # record shape and its <sha256>.json path/hash binding are validated by
            # the reader's own validator, so a backup can never carry an entry the
            # reader would have to guess about; a restore that dropped it would
            # silently make every recorded hand-back inert.
            from followon import validate_entry as validate_followon_entry
            validate_followon_entry(record,name.partition('/')[2])
        if name.startswith('.lane-fault-clears/'):
            # The host-issued lane fault clear journal (kittrial-5bb.398): a restore that
            # dropped it would show every cleared fault again.
            from fault_clear import validate_entry as validate_fault_clear_entry
            validate_fault_clear_entry(record,name.partition('/')[2])
        if name.startswith('.delegations/'):
            # The delegation journal (kittrial-5bb.407): a restore that dropped it would
            # silently void every delegation, and every agent acceptance would be refused.
            from delegations import validate_entry as validate_delegation_entry
            validate_delegation_entry(record,name.partition('/')[2])
        if name=='ONBOARDING.md' and (set(record)!={'text'} or not isinstance(record['text'],str) or not record['text'].strip() or len(record['text'].encode('utf-8'))>8000):raise ValueError('Invalid onboarding backup')
        if name=='GUIDANCE.md':
            from guidance import validate_text
            if set(record)!={'text'}:raise ValueError('Invalid guidance backup')
            validate_text(record['text'])
        if name=='.guidance.json':
            from guidance import validate_meta
            validate_meta(record)
        if name=='.guidance-clear.json':
            # Accepted and validated so a backup that carries the clear record restores
            # (kittrial-5bb.105). `backup` does not write it yet: a kit before this one
            # refuses a whole restore on a sidecar path it does not know, so the writer
            # waits until every installation runs a kit that accepts it.
            from guidance import validate_clear_record
            validate_clear_record(record)
        if name=='.feedback.jsonl':
            from feedback import validate_feed_text
            if set(record) != {'text'}:raise ValueError('Invalid feedback backup')
            validate_feed_text(record['text'])
        if name=='.claiming.json':
            # The per-project claiming setting (kittrial-5bb.352): a validated record,
            # or the verbatim text/bytes of a damaged file that must read back damaged
            # (restrictive) after a restore, never as the permissive default.
            from claiming import restore_record as validate_claiming_backup
            validate_claiming_backup(record)
        if quarantine:
            from feedback import validate_quarantine_record
            validate_quarantine_record(name,record)
    from requirement_governance import validate_files as validate_governance_files
    validate_governance_files(files)
    from requirement_baselines import validate_backup as validate_baseline_backup
    validate_baseline_backup(files)
    from lifecycle_voids import validate_backup as validate_void_backup
    validate_void_backup(files)
    from web_lifecycle_marks import validate_backup as validate_mark_backup
    validate_mark_backup(files)
    # The guidance text and its audit record are one generation: a backup that
    # carries the text but not the matching record (or a record whose version is not
    # the hash of the text) is refused rather than restored as a mismatched pair
    # (kittrial-5bb.99 review `get-misattributes-on-mismatch`).
    if 'GUIDANCE.md' in files or '.guidance.json' in files:
        if 'GUIDANCE.md' not in files or '.guidance.json' not in files:
            raise ValueError('Invalid guidance backup: the text and its audit record must be backed up together')
        from guidance import version_of as guidance_version
        if files['.guidance.json'].get('version')!=guidance_version(files['GUIDANCE.md']['text']):
            raise ValueError('Invalid guidance backup: the audit record does not match the guidance text')

def journal_snapshot_path(root,name):
    """Where ``backup_project`` stores the project's operation-journal snapshot."""
    validate_name(name)
    return root/'backups'/(name+JOURNAL_STORE_NAME)

def staged_journal_snapshot_path(root,name):
    """Where this run stages the journal snapshot before the native sync succeeds."""
    validate_name(name)
    return root/'backups'/(name+JOURNAL_STORE_NAME+'.staging')

def stage_journal_snapshot(root,name):
    """Snapshot the live journal to a staging path (or None when there is no journal).

    The snapshot is NOT yet the one ``restore-new`` consumes: it is promoted to
    ``journal_snapshot_path`` only after the native sync and the complete sidecar are
    durable, so a failed or interrupted run cannot leave a newer journal beside the
    previous complete pair (see ``promote_journal_snapshot``).
    """
    staging=staged_journal_snapshot_path(root,name)
    if staging.is_symlink():raise ValueError('Journal snapshot path must not be a symlink')
    return snapshot_journal(project_dir(root,name)/JOURNAL_STORE_NAME,staging)

def discard_stale_journal_staging(root,name):
    """Remove a staged or temporary journal snapshot an earlier hard kill left behind.

    ``stage_journal_snapshot`` writes ``backups/<name>.http-operations.sqlite3.staging`` and
    ``snapshot_journal`` writes a ``.tmp`` sibling; a ``kill -9`` during the native sync can
    run no cleanup, so without this the file survives until the next successful run (the
    reviewer observed exactly that). The caller holds the project's backup lock for its whole
    critical section, which is what makes cleaning here safe: a concurrent ``backup`` of the
    same project is excluded by that lock, and ``backup-copy`` only ever reads the promoted
    snapshot, never a staging path, so no in-flight run can lose the file it is using. A
    symlink is removed as a link and never followed.
    """
    staging=staged_journal_snapshot_path(root,name)
    for path in (staging,Path(str(staging)+'.tmp')):
        try:
            if path.exists() or path.is_symlink():path.unlink()
        except OSError:
            pass

def promote_journal_snapshot(root,name,staging):
    """Publish ``staging`` as the project's journal snapshot, atomically.

    Only called after the native sync and the new complete sidecar are durable. A run
    with no live journal removes any previous snapshot, so the published snapshot always
    belongs to the same generation as the native backup and the complete sidecar.
    """
    final=journal_snapshot_path(root,name)
    if final.is_symlink():raise ValueError('Journal snapshot path must not be a symlink')
    if staging is None or not Path(staging).is_file():
        if final.is_file():final.unlink()
        return None
    os.replace(staging,final)
    return final

def snapshot_journal(source,destination):
    """Consistent SQLite snapshot of ``source`` into ``destination`` (or None).

    Uses the stdlib ``sqlite3.Connection.backup()`` API, which copies a live database
    page-by-page inside SQLite itself, so the snapshot is consistent even while a
    keyed mutation holds the project coordination lock. A missing source is not an
    error: a project that has never run a keyed operation has no journal yet.
    """
    source=Path(source)
    if not source.is_file():
        return None
    destination=Path(destination)
    destination.parent.mkdir(parents=True,exist_ok=True)
    temporary=destination.with_name(destination.name+'.tmp')
    if temporary.exists():temporary.unlink()
    _copy_sqlite(source,temporary)
    os.replace(temporary,destination)
    return destination

def restore_journal(snapshot,destination):
    """Restore a journal snapshot into ``destination`` (or None when there is none).

    Restores through the same sqlite backup API into a temporary file and then
    replaces the destination, so a half-written file can never become the live store;
    any stale ``-wal``/``-shm`` sidecars of the destination are removed so the restored
    database is authoritative. A snapshot that is not a readable journal database is
    refused before the destination is touched.
    """
    snapshot=Path(snapshot)
    if not snapshot.is_file():
        return None
    _check_journal_database(snapshot)
    destination=Path(destination)
    temporary=destination.with_name(destination.name+'.restore')
    if temporary.exists():temporary.unlink()
    _copy_sqlite(snapshot,temporary)
    os.replace(temporary,destination)
    for suffix in ('-wal','-shm'):
        sidecar=destination.with_name(destination.name+suffix)
        if sidecar.exists():sidecar.unlink()
    return destination

def _copy_sqlite(source,destination):
    from_connection=sqlite3.connect('file:%s?mode=ro'%source.as_posix(),uri=True)
    try:
        to_connection=sqlite3.connect(str(destination))
        try:
            from_connection.backup(to_connection)
            # The copy inherits the live store's WAL header; a snapshot is a single
            # self-contained file, so switch it to rollback-journal mode (no -wal/-shm
            # left in backups/). A restored store is reopened in WAL by the journal.
            to_connection.execute('PRAGMA journal_mode = DELETE').fetchone()
        finally:
            to_connection.close()
    finally:
        from_connection.close()

#: Tables a journal snapshot must contain to be restorable.
JOURNAL_REQUIRED_TABLES=('operations','meta')

def _check_journal_database(path):
    """Refuse a journal snapshot that is not a sound operation-journal database.

    Opens the snapshot read-only and runs ``PRAGMA quick_check`` plus a schema check
    (the required tables), so a truncated or corrupt snapshot is refused before
    anything is created or replaced.
    """
    try:
        connection=sqlite3.connect('file:%s?mode=ro'%Path(path).as_posix(),uri=True)
    except sqlite3.Error as error:
        raise ValueError('Journal snapshot is not a readable SQLite database: %s'%error) from None
    try:
        try:
            check=[row[0] for row in connection.execute('PRAGMA quick_check')]
            tables={row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.DatabaseError as error:
            raise ValueError('Journal snapshot is not a readable SQLite database: %s'%error) from None
    finally:
        connection.close()
    if check!=['ok']:
        raise ValueError('Journal snapshot failed PRAGMA quick_check: %s'%'; '.join(map(str,check[:3])))
    missing=[name for name in JOURNAL_REQUIRED_TABLES if name not in tables]
    if missing:
        raise ValueError('Journal snapshot does not contain the operation-journal schema (missing %s)'%', '.join(missing))

def _atomic_write_bytes(path,content):
    fd,temporary=tempfile.mkstemp(prefix=path.name+'.',suffix='.restore',dir=str(path.parent))
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,path)
        try:
            directory_fd=os.open(str(path.parent),os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)

def last_complete_sidecar_path(root,name):
    """The durable copy of this project's last COMPLETE coordination sidecar."""
    validate_name(name)
    return root/'backups'/(name+LAST_COMPLETE_SUFFIX)

def complete_sidecar(path):
    """The complete coordination record at ``path``, or None.

    Missing, symlinked, unreadable, wrong-schema and non-``complete`` sidecars all
    return None: every caller treats "not proven complete" as unusable rather than
    guessing, so a half-written or still-``pending`` marker is never restored from.
    """
    data,_=read_sidecar(path)
    return data

def read_sidecar(path):
    """``(record, None)`` for a complete coordination sidecar, else ``(None, problem)``.

    ``problem`` is None when the copy is absent and otherwise says why it cannot be used,
    for ``backup-authority`` (kittrial-5bb.145); ``complete_sidecar`` keeps only the record.
    """
    data,problem=read_sidecar_json(path)
    if problem is not None or data is None:return None,problem
    if not isinstance(data,dict) or data.get('schema_version')!=1:return None,'it is not a coordination sidecar of schema 1'
    if data.get('status')!='complete':return None,'its status is %s, not complete'%json.dumps(data.get('status'))
    return data,None

def read_sidecar_json(path):
    """``(parsed JSON, None)`` for a sidecar copy, ``(None, None)`` when it is absent, else
    ``(None, problem)``. The one place a sidecar is opened: never through a symlink, never
    blocking on a FIFO or device, and only a regular file is read (kittrial-5bb.150/152)."""
    path=Path(path)
    if path.is_symlink():return None,'it is a symlink'
    if not path.exists():return None,None
    if not path.is_file():return None,'it is not a regular file'
    try:
        raw=read_regular_text(path,raw=True)
    except OSError as error:
        return None,'it cannot be read (%s)'%error.__class__.__name__
    except ValueError:
        return None,'it is not a regular file'
    # record_json.loads bounds the nesting (record_json.NESTING_MAX) on every Python; the RecursionError
    # catch stays as a backstop (kittrial-5bb.171).
    try:return record_json.loads(raw.decode('utf-8')),None
    except (ValueError,RecursionError):return None,'it is not valid JSON'

def native_backup_manifest(directory):
    """``(manifest, None)`` for a native backup directory, or ``(None, reason)``.

    The manifest is a stat-only walk - sorted relative path, size and ``mtime_ns`` for
    every regular file, plus the name of every directory and symlink target - hashed with
    SHA-256. No file contents are read, so the cost is one ``stat`` per entry and it is
    safe on a large backup; any rewrite of a chunk changes the digest, and so does an added
    or removed entry. A same-size rewrite that also lands on the same timestamp tick (a
    coarse-grained filesystem) is the one change this cannot see, which is the deliberate
    price of never reading the backup's contents. A missing, symlinked or unreadable
    directory is REPORTED rather than raising: the caller decides what to tell the
    operator, and this never turns a reporting step into a failure.
    """
    directory=Path(directory)
    if directory.is_symlink():return None,'the native backup directory is a symlink'
    if not directory.is_dir():return None,'the native backup directory is missing'
    digest=hashlib.sha256();files=0
    def add(kind,entry,extra=''):
        digest.update(('%s\0%s\0%s\0'%(kind,entry,extra)).encode('utf-8','surrogateescape'))
    try:
        for base,dirnames,filenames in os.walk(directory):
            dirnames.sort();filenames.sort()
            relative=Path(base).relative_to(directory).as_posix()
            relative='' if relative=='.' else relative
            for name in list(dirnames):
                path=Path(base)/name
                entry=(relative+'/'+name) if relative else name
                if path.is_symlink():
                    add('link',entry,os.readlink(path));dirnames.remove(name)
                else:
                    add('dir',entry)
            for name in filenames:
                path=Path(base)/name
                entry=(relative+'/'+name) if relative else name
                if path.is_symlink():
                    add('link',entry,os.readlink(path));continue
                info=path.stat()
                add('file',entry,'%d/%d'%(info.st_size,info.st_mtime_ns))
                files+=1
    except OSError as error:
        return None,'the native backup directory could not be read: %s'%error
    return {'schema_version':1,'algorithm':'sha256-path-size-mtime_ns','files':files,
            'digest':digest.hexdigest()},None

def native_backup_change(root,source,record):
    """``(state, detail)`` for the native directory against a sidecar's recorded manifest.

    ``state`` is ``'unchanged'`` when the directory still matches the manifest recorded
    with ``record``, ``'changed'`` when it does not, and ``'unknown'`` when the check
    cannot be performed at all: a sidecar written by an older revision records no manifest,
    and a missing or unreadable directory cannot be walked. ``unknown`` is reported as
    unknown rather than as clean, so an operator is never told a pair was verified when it
    was not.
    """
    recorded=(record or {}).get(NATIVE_MANIFEST_KEY) if isinstance(record,dict) else None
    if not isinstance(recorded,dict) or not isinstance(recorded.get('digest'),str):
        return 'unknown',('the coordination sidecar records no native-backup manifest, so the check could not '
                          'be performed')
    manifest,problem=native_backup_manifest(root/'backups'/source)
    if manifest is None:
        return 'unknown',problem
    if manifest['digest']==recorded['digest']:
        return 'unchanged','the native backup directory matches the manifest recorded with this generation'
    return 'changed',('the native backup directory no longer matches the manifest recorded with this '
                      'generation')

def report_native_backup_change(root,source):
    """Print the truth about the native directory the restore is about to pair up.

    A restore serves a complete sidecar (the canonical one, or the durable last-complete
    copy when the canonical sidecar is still ``pending`` after a run that could not clean
    up) together with the operation-journal snapshot of that same generation. The native
    directory, however, is written by the ``dolt`` client outside that pair, so a run that
    was killed outright or interrupted can leave it partly rewritten: the restored Dolt
    could then hold an effect whose receipt the restored journal does not have, and an
    exact retry could repeat it. Recomputing the recorded manifest is how that is detected;
    a sidecar with no manifest is reported as unverifiable rather than clean.
    """
    record=resolved_coordination_sidecar(root,source)
    state,detail=native_backup_change(root,source,record)
    if state=='changed':
        print('WARNING: %s. The restore uses the previous complete coordination sidecar and its '
              'operation-journal snapshot, but the native backup under backups/%s changed after that '
              'generation completed (an interrupted or killed backup run can leave the native directory '
              'partly rewritten). Effects present in the restored Dolt may therefore have NO receipt in the '
              'restored journal, and an exact retry of one could repeat it. Inspect the restored project '
              'before accepting writes, and take a fresh complete backup (admin.py backup %s) from the '
              'original runtime before relying on this pair.'%(detail,source,source))
    elif state=='unknown':
        print('Note: the native backup under backups/%s could not be checked against the coordination '
              'sidecar being restored (%s), so this restore cannot claim the native directory is the one '
              'that belongs to it.'%(source,detail))

def _atomic_copy(source,destination):
    """Replace ``destination`` with a byte-for-byte copy of ``source``, atomically."""
    _atomic_write_bytes(Path(destination),read_regular_text(source,raw=True))

@contextmanager
def last_complete_guard(root,name):
    """Keep the previous complete sidecar restorable across one backup run.

    The complete sidecar is saved aside (durably) before the caller replaces it with
    the ``pending`` marker, and restored if the run fails or is interrupted, so a
    failed run never destroys the pair ``restore-new`` needs. A run with no previous
    complete pair leaves the honest ``pending`` marker in place: there is nothing to
    degrade. The caller's critical section still starts before the ``pending`` write;
    this guard only performs atomic file copies of an atomically-replaced file.

    The yielded ``state`` carries one flag the caller raises once the NEW generation is
    durable (native sync done, complete sidecar written, journal snapshot promoted):
    after that point the old sidecar must NOT be put back, because doing so would pair
    the previous sidecar with the new native directory if a later promotion step (for
    example refreshing the last-complete copy) fails.
    """
    bundle=root/'backups'/(name+'.coordination.json')
    last_complete=last_complete_sidecar_path(root,name)
    # A directory where a sidecar copy belongs is not something this kit wrote, so it is
    # neither replaced nor deleted: the run refuses before writing anything, naming it and
    # what to do (kittrial-5bb.157). It used to end in a raw "Is a directory" error.
    for copy in (bundle,last_complete):
        if copy.is_dir() and not copy.is_symlink():
            raise ValueError('%s is a directory where the coordination sidecar copy belongs, so this backup '
                             'cannot keep its pair restorable; the pair was not touched. It is not a file this kit '
                             'writes: look at what it holds, move it out of backups/, then run backup again.'
                             %copy.relative_to(root).as_posix())
    state={'promoted':False}
    if complete_sidecar(bundle) is not None:
        _atomic_copy(bundle,last_complete)
    try:
        yield bundle,last_complete,state
    except BaseException:
        if not state['promoted']:
            try:
                if last_complete.is_file() and not last_complete.is_symlink():
                    _atomic_copy(last_complete,bundle)
            except (OSError, ValueError):
                pass
        raise

def guidance_backup_pair(path):
    """The guidance fragment for one project's coordination sidecar, and any fault.

    Returns ``({'GUIDANCE.md': ..., '.guidance.json': ...}, None)`` for a healthy
    pair, ``({}, None)`` when the project carries no guidance, and ``({}, message)``
    when the pair is mismatched or unreadable. The caller leaves the bad pair out and
    marks the project degraded instead of skipping its tracker backup
    (kittrial-5bb.99 review `guidance-fault-skips-the-project-backup`).
    """
    if not ((path/'GUIDANCE.md').exists() or (path/'GUIDANCE.md').is_symlink()):
        return {}, None
    from guidance import (META_NAME as GUIDANCE_META, read_meta as read_guidance_meta,
                          read_text as read_guidance_text, validate_meta as validate_guidance_meta,
                          version_of as guidance_version)
    try:
        guidance_text=read_guidance_text(path)
        guidance_meta=read_guidance_meta(path)
        if guidance_meta is None:
            raise ValueError('the guidance text has no readable audit metadata')
        validate_guidance_meta(guidance_meta)
        if guidance_meta['version']!=guidance_version(guidance_text):
            raise ValueError('the audit record does not match the guidance text (a hand edit or a crashed set)')
    except ValueError as error:
        return {}, ('guidance is degraded: %s. The tracker backup is complete but carries no guidance pair; '
                    'ask the operator to repair it with `admin.py set-guidance PROJECT --actor OPERATOR '
                    '--file FILE` and then take a fresh backup. A set with the same text repairs a record that '
                    'is missing, does not match or is not valid; a guidance file that cannot be read needs a '
                    'set with clean text, which replaces it.'%(error,))
    return {'GUIDANCE.md': {'text': guidance_text}, GUIDANCE_META: guidance_meta}, None

def backup_lifecycle_void_family(root,name):
    """One native generation for both host lifecycle families, under project lock."""
    from lifecycle_voids import backup_files
    from web_lifecycle_marks import backup_files as mark_backup_files
    rows=record_json.loads_rows(run_bd(root,name,['export','--all']))
    path=project_dir(root,name)
    files=backup_files(path,rows)
    files.update(mark_backup_files(path,rows))
    return files


def backup_project(root,name):
    import fcntl
    from coordination import atomic
    path=project_dir(root,name)
    # Refuse a project whose recorded target is not its own backups/<name> BEFORE the
    # sidecar is replaced by a `pending` marker, so a clone that was never re-pointed
    # cannot leave a failed marker beside a foreign target (and cannot overwrite the
    # source project's backup). native_backup_sync repeats the check for direct callers.
    validate_backup_target(root,name)
    # kittrial-5bb.500 F6: the termination guard is entered FIRST, around the lock and the guard that
    # copies the last-complete sidecar. last_complete_guard's entry copy (_atomic_copy) used to run
    # before any guard: a SIGTERM there ran the default action, the interpreter died, and the copy's
    # '*.restore' temporary was left in backups/. The guard nests (the section below enters it again).
    with signal_termination_guard(), (path/'.coordination.lock').open('a') as lock, backup_lock(root,name), \
            last_complete_guard(root,name) as (bundle,last_complete,guard_state):
        fcntl.flock(lock,fcntl.LOCK_EX)
        atomic(bundle,{'schema_version':1,'status':'pending'})
        files={}
        from lifecycle_voids import read_journal as read_void_journal
        void_journal = read_void_journal(path)
        if void_journal['invalid']:
            raise ValueError('Cannot back up an unreadable/incomplete lifecycle VOID family')
        # kittrial-5bb.500 F4: after the refusals that name their own cause (a leftover whose restore stopped at
        # the VOID family keeps the message test_lifecycle_voids_native pins), a project that carries the
        # restore marker is still not backed up. It fails here, inside the guard, like any refused backup.
        if os.path.lexists(str(path/RESTORE_INCOMPLETE_MARKER)):
            raise ValueError('Project %s is the leftover of a restore-new that did not complete (%s is in it): it is not a '
                             'tracker to back up, so this backup is refused and the backup gate reports the runtime '
                             'incomplete until it is gone. Retire it with admin.py retire-project %s --actor OPERATOR '
                             '--reason REASON.'%(name,RESTORE_INCOMPLETE_MARKER,name))
        from requirement_governance import snapshot as governance_snapshot
        files.update(governance_snapshot(path,name))
        from requirement_baselines import backup_files as baseline_backup_files
        files.update(baseline_backup_files(path,name))
        if (path/'.coordination-requests').is_symlink() or (path/'.merge-context.json').is_symlink():raise ValueError('Coordination paths must not be symlinks')
        for record in sorted((path/'.coordination-requests').glob('*.json')):
            if record.is_symlink():raise ValueError('Coordination receipt must not be a symlink')
            files['.coordination-requests/'+record.name]=json.loads(read_regular_text(record))
        context=path/'.merge-context.json'
        if context.exists():files[context.name]=json.loads(read_regular_text(context))
        registry=path/'.sessions.json'
        if registry.is_symlink():raise ValueError('Session registry must not be a symlink')
        if registry.exists():files[registry.name]=json.loads(read_regular_text(registry))
        handoffs=path/'.handoffs'
        if handoffs.is_symlink():raise ValueError('Handoff journal must not be a symlink')
        for record in handoffs.glob('*.json'):
            if record.is_symlink():raise ValueError('Handoff receipt must not be a symlink')
            files['.handoffs/'+record.name]=json.loads(read_regular_text(record))
        requests=path/'.handoff-requests'
        if requests.is_symlink():raise ValueError('Handoff request journal must not be a symlink')
        for record in requests.glob('*.json'):
            if record.is_symlink():raise ValueError('Handoff request record must not be a symlink')
            files['.handoff-requests/'+record.name]=json.loads(read_regular_text(record))
        recoveries=path/'.handoff-recoveries'
        if recoveries.is_symlink():raise ValueError('Handoff recovery journal must not be a symlink')
        for record in recoveries.glob('*.json'):
            if record.is_symlink():raise ValueError('Handoff recovery record must not be a symlink')
            files['.handoff-recoveries/'+record.name]=json.loads(read_regular_text(record))
        # The requirement journals are the operator's recovery cache for
        # requirement-apply/backfill: back them up so a restore keeps the F3
        # acceptance evidence and the pending/reconciled operation IDs.
        requirement_requests=path/'.requirement-requests'
        if requirement_requests.is_symlink():raise ValueError('Requirement request journal must not be a symlink')
        for record in requirement_requests.glob('*.json'):
            if record.is_symlink():raise ValueError('Requirement request receipt must not be a symlink')
            files['.requirement-requests/'+record.name]=json.loads(read_regular_text(record))
        requirement_backfills=path/'.requirement-backfills'
        if requirement_backfills.is_symlink():raise ValueError('Requirement backfill journal must not be a symlink')
        for record in requirement_backfills.glob('*.json'):
            if record.is_symlink():raise ValueError('Requirement backfill receipt must not be a symlink')
            files['.requirement-backfills/'+record.name]=json.loads(read_regular_text(record))
        # The host-issued integration revert journal (kittrial-5bb.52 P1). It is the
        # proof a revert was issued on this host, so a restore that dropped it would
        # silently un-revert every reverted contribution: it is backed up, validated
        # and restored exactly like the requirement journals. The path is also what
        # the deployment order in docs/REVIEWS.md requires to be covered before the
        # first revert is recorded.
        revert_journal=path/'.integration-reverts'
        if revert_journal.is_symlink():raise ValueError('Integration revert journal must not be a symlink')
        for record in revert_journal.glob('*.json'):
            if record.is_symlink():raise ValueError('Integration revert journal entry must not be a symlink')
            files['.integration-reverts/'+record.name]=json.loads(read_regular_text(record))
        # The host-issued assignee follow-on journal (kittrial-5bb.343). It is the
        # proof a hand-back was recorded on this host, so a restore that dropped it
        # would silently make every recorded hand-back inert: it is backed up,
        # validated and restored exactly like the revert journal.
        followon_journal=path/'.assignee-followons'
        if followon_journal.is_symlink():raise ValueError('Assignee follow-on journal must not be a symlink')
        for record in followon_journal.glob('*.json'):
            if record.is_symlink():raise ValueError('Assignee follow-on journal entry must not be a symlink')
            files['.assignee-followons/'+record.name]=json.loads(read_regular_text(record))
        # The host-issued lane fault clear journal (kittrial-5bb.398), backed up and restored
        # like the follow-on journal: without it every cleared fault would show again.
        fault_journal=path/'.lane-fault-clears'
        if fault_journal.is_symlink():raise ValueError('Lane fault clear journal must not be a symlink')
        for record in fault_journal.glob('*.json'):
            if record.is_symlink():raise ValueError('Lane fault clear journal entry must not be a symlink')
            files['.lane-fault-clears/'+record.name]=record_json.loads(read_regular_text(record))
        # The delegation journal (kittrial-5bb.407), backed up and restored like the two above:
        # without it every delegation would be inert after a restore.
        delegation_journal=path/'.delegations'
        if delegation_journal.is_symlink():raise ValueError('Delegation journal must not be a symlink')
        for record in delegation_journal.glob('*.json'):
            if record.is_symlink():raise ValueError('Delegation journal entry must not be a symlink')
            files['.delegations/'+record.name]=record_json.loads(read_regular_text(record))
        # The attestation journal (kittrial-5bb.454 r2). restore-new always makes a new name, and a record binds its
        # project's name, so the rows it restores read not-attested and stand gated until an owner attests them again. The
        # journal is carried as the evidence of what was attested, and for a record's own name should a route ever restore it.
        attest_journal=path/'.decision-attests'
        if attest_journal.is_symlink():raise ValueError('Attestation journal must not be a symlink')
        for record in attest_journal.glob('*.json'):
            if record.is_symlink():raise ValueError('Attestation journal entry must not be a symlink')
            files['.decision-attests/'+record.name]=record_json.loads(read_regular_text(record))
        # The per-project claiming setting (kittrial-5bb.352). It lives outside the
        # tracker, so a backup that dropped it would silently open claiming again after
        # a restore. A damaged file is carried byte for byte and reads back restrictive.
        claiming_file=path/'.claiming.json'
        if claiming_file.is_symlink():raise ValueError('Claiming setting must not be a symlink')
        from claiming import backup_record as claiming_backup_record
        claiming_record=claiming_backup_record(path)
        if claiming_record is not None:files['.claiming.json']=claiming_record
        # The owner answers journal (kittrial-5bb.126): written by no kit yet, collected
        # only when present, so a backup of a runtime with open-item writes off is
        # byte-for-byte what the previous kit takes.
        owner_answers=path/OWNER_ANSWERS_JOURNAL
        if owner_answers.is_symlink():raise ValueError('Owner answers journal must not be a symlink')
        for record in owner_answers.glob('*.json'):
            if record.is_symlink():raise ValueError('Owner answers journal entry must not be a symlink')
            files[OWNER_ANSWERS_JOURNAL+'/'+record.name]=record_json.loads(read_regular_text(record))
        # The record journals (kittrial-5bb.64). This kit writes none, but after a
        # rollback from a later slice they exist and must round-trip.
        for journal in RECORD_JOURNALS:
            folder=path/journal
            if folder.is_symlink():raise ValueError('Record journal %s must not be a symlink'%journal)
            for record in folder.glob('*.json'):
                if record.is_symlink():raise ValueError('Record journal receipt must not be a symlink')
                files[journal+'/'+record.name]=json.loads(read_regular_text(record))
        if (path/'ONBOARDING.md').exists() or (path/'ONBOARDING.md').is_symlink():
            from onboarding import read_document, PROJECT_LIMIT
            files['ONBOARDING.md']={'text':read_document(path,'ONBOARDING.md',PROJECT_LIMIT)}
        if (path/'GUIDANCE.md').exists() or (path/'GUIDANCE.md').is_symlink():
            # The standing guidance channel (kittrial-5bb.99): the text and its audit
            # record are one generation. A mismatched or unreadable pair is a two-file
            # sidecar fault and must not stop the tracker backup (live installations
            # run `backup --all` on a daily timer): leave the pair out, mark the
            # project degraded with an actionable message, and keep this project's
            # tracker backup complete and usable
            # (kittrial-5bb.99 review `guidance-fault-skips-the-project-backup`).
            fragment,fault=guidance_backup_pair(path)
            files.update(fragment)
            if fault:
                print('backup degraded for %s: %s'%(name,fault),file=sys.stderr)
        feedback=path/'.feedback.jsonl'
        if feedback.exists() or feedback.is_symlink():
            if feedback.is_symlink():raise ValueError('Feedback feed must not be a symlink')
            from feedback import FEED_NAME, QUARANTINE_SUFFIX, _read as read_feedback, validate_quarantine_record
            read_feedback(feedback)
            files['.feedback.jsonl']={'text':read_regular_text(feedback)}
            for record in sorted(path.glob(FEED_NAME+'.*'+QUARANTINE_SUFFIX)):
                if record.is_symlink():raise ValueError('Feedback quarantine must not be a symlink')
                quarantine_name=record.name
                content=read_regular_text(record,raw=True)
                backup={'base64':base64.b64encode(content).decode('ascii')}
                validate_quarantine_record(quarantine_name,backup)
                files[quarantine_name]=backup
        validate_coordination_files(files)
        # Check under the held project lock, after local validation and before
        # any native sync. An absent family can be an omitted or cut family.
        files.update(backup_lifecycle_void_family(root,name))
        # The idempotency journal is a second local store inside the project directory;
        # take its consistent snapshot in the same critical section as the coordination
        # sidecar so a backup never pairs one store's state with the other's. It is
        # STAGED here and promoted only after the native sync and the new complete
        # sidecar are durable, so a failed run leaves the previous snapshot (which
        # belongs to the previous complete pair) in place for restore-new.
        staged=None
        client=SyncClientHandle()
        # SIGTERM is turned into an exception for exactly this section (SIGINT already
        # raises KeyboardInterrupt) and later SIGTERMs are ignored, so the cleanup below
        # still runs on a normal operator stop instead of the interpreter dying with the
        # dolt client still writing. The cleanup runs INSIDE the guard, while its handler
        # is still installed: outside it, a second stop would kill the interpreter before
        # terminate_process_group could kill the client group.
        with signal_termination_guard():
            try:
                # A staging file from an earlier hard kill is cleaned at the start of the run,
                # under the backup lock (see discard_stale_journal_staging).
                discard_stale_journal_staging(root,name)
                staged=stage_journal_snapshot(root,name)
                output=native_backup_sync(root,name,client=client)
                # The deployment operator allowlist travels with the project sidecar so a
                # restore can TELL the operator which recorded authority is missing on the
                # destination host. It is not applied automatically: the allowlist is
                # deployment-wide authority, so `restore-new` only re-grants it with an
                # explicit --restore-operators. Native backup preserves the void comments
                # and this preserves the record of the authority the reads would need.
                # The `verifiers` list travels the same way and under the same rule
                # (--restore-verifiers); older kits ignore the unknown key.
                record={'schema_version':1,'status':'complete','files':files,
                        'operators':sorted(operators(root)),'verifiers':sorted(verifiers(root))}
                # A manifest of the native directory as this generation completed it. A
                # restore recomputes it and warns when the directory no longer matches, so
                # a partly rewritten native backup is never paired silently with the
                # previous complete sidecar and its journal snapshot (see
                # report_native_backup_change). It is additive: the schema stays 1.
                manifest,problem=native_backup_manifest(root/'backups'/name)
                if manifest is not None:record[NATIVE_MANIFEST_KEY]=manifest
                atomic(bundle,record)
                # The separate rooms file belongs to this generation too, and it is written
                # only after the complete sidecar: a failure here leaves the previous sidecar
                # (the guard below) with the previous or no rooms file, never a half pair.
                import rooms
                rooms_record=rooms.backup_record(path)
                if rooms_record is not None:
                    atomic(root/'backups'/(name+ROOMS_SUFFIX),rooms_record)
                interviews_text=None
                interviews_temps=[]
                try:
                    import interview_store
                    interviews_temps=interview_store.temp_files(path)
                    if interviews_temps:
                        print('interviews backup of %s: ignored leftover temp file(s): %s'
                              %(name,', '.join(interviews_temps)),file=sys.stderr)
                    interviews_record=interview_store.backup_record(path)
                    if interviews_record is not None:
                        interview_store.validate_backup(interviews_record)
                        interviews_text=json.dumps(interviews_record,ensure_ascii=False,sort_keys=True)+'\n'
                        atomic_private_write(root/'backups'/(name+INTERVIEWS_SUFFIX),interviews_text)
                except Exception as error:
                    interviews_text=None
                    canonical_interviews=root/'backups'/(name+INTERVIEWS_SUFFIX)
                    last_interviews=last_complete_interviews_path(root,name)
                    move_aside_error=None
                    try:
                        if not canonical_interviews.is_symlink() and canonical_interviews.is_file():
                            canonical_data,_=complete_interviews_backup(canonical_interviews,name)
                            if canonical_data is not None:
                                os.replace(canonical_interviews,last_interviews)
                            elif not last_interviews.is_symlink() and not last_interviews.exists():
                                os.replace(canonical_interviews,last_interviews)
                            else:
                                canonical_interviews.unlink()
                    except OSError as cleanup_error:
                        move_aside_error=failure_reason(cleanup_error)
                        print('failed to move aside stale interviews backup %s for %s: %s'
                              %(canonical_interviews.name,name,move_aside_error),file=sys.stderr)
                    reason=failure_reason(error)
                    if move_aside_error:
                        reason='%s (also failed to move aside %s: %s)'%(reason,canonical_interviews.name,move_aside_error)
                    print('backup of the interviews of %s failed: %s'%(name,reason),file=sys.stderr)
                    _record_interviews_backup_outcome(error=reason)
                if interviews_temps:
                    _record_interviews_backup_outcome(ignored_temp_files=interviews_temps)
                import review_standards
                standards_record=review_standards.backup_record(path)
                if standards_record is not None:
                    atomic(root/'backups'/(name+STANDARDS_SUFFIX),standards_record)
                # The new generation is now native + complete sidecar + promoted journal;
                # from here the guard must not put the previous sidecar back. SIGTERM is
                # held across the promotion and the flag together: a stop landing between
                # them would restore the previous sidecar beside an already-promoted
                # journal, pairing two generations (see sigterm_blocked).
                with sigterm_blocked():
                    promote_journal_snapshot(root,name,staged)
                    staged=None
                    guard_state['promoted']=True
                # Refresh the durable last-complete copy so the next run has a restorable
                # pair to protect even if it is interrupted before it can write anything.
                # A failure here leaves the new complete generation in place (the guard no
                # longer rolls it back), and the next run's guard refreshes this copy.
                _atomic_copy(bundle,last_complete)
                if rooms_record is not None:
                    _atomic_copy(root/'backups'/(name+ROOMS_SUFFIX),last_complete_rooms_path(root,name))
                if interviews_text is not None:
                    atomic_private_write(last_complete_interviews_path(root,name),interviews_text)
                if standards_record is not None:
                    _atomic_copy(root/'backups'/(name+STANDARDS_SUFFIX),last_complete_standards_path(root,name))
            finally:
                # On ANY path that is not a normally-finished client - SIGTERM/SIGINT, the
                # explicit ceiling, an exception - stop the whole process group here, while
                # the backup lock and the SIGTERM guard are both still held, so the dolt
                # client and anything it spawned cannot keep writing backups/<name> past the
                # lock (the reviewer reproduced that after SIGTERM) and a second stop cannot
                # kill the interpreter before the group is killed. A successful run is a
                # no-op: the client already exited.
                terminate_process_group(client)
                if staged is not None:
                    try:
                        if Path(staged).exists():Path(staged).unlink()
                    except OSError:
                        pass
        return output

def utc_stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())

def utc_timestamp(value):
    """True for the exact second-precision UTC form this file writes."""
    return isinstance(value,str) and bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z',value))

def real_utc_timestamp(value):
    """True for that exact form AND a time that exists (kittrial-5bb.251 item 5).

    ``utc_timestamp`` checks the shape only, so a hand-made ``2026-99-99T99:99:99Z`` passed it:
    a month of 99, a day of 32 and a 25th hour all read as a time this kit recorded.
    """
    if not utc_timestamp(value):return False
    # ...and ASCII digits only: ``\\d`` in the shape above, and ``%Y`` below, both accept a digit
    # from another script, so a hand-made note could carry ٢٠٢٦ where the year belongs and read as
    # a time this kit recorded (kittrial-5bb.251 item 1).
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z',value):return False
    import datetime
    try:datetime.datetime.strptime(value,'%Y-%m-%dT%H:%M:%SZ')
    except ValueError:return False
    return True

def open_item_labelled(labels):
    """The open items family or state labels among ``labels``: ``open-item`` and ``open-item:*``."""
    return sorted(label for label in labels or [] if isinstance(label,str)
                  and (label=='open-item' or label.startswith('open-item:')))

def open_item_label_check(root,names=None):
    """Read-only deploy-time check of the open items design (kittrial-5bb.126, slice 0).

    The family label ``open-item`` is an exact label that a project may already use; a
    later slice would read such a row as a record anchor once it also carries an
    open-item record. ``open-item:`` became a reserved prefix in this slice, so a row
    already carrying one can no longer have it changed by a contributor. This lists,
    for every initialized project (or the ones named), the rows carrying either, so the
    operator knows before open-item writes are turned on. No lock, no write: bd runs
    only for a project whose metadata records the server coordinates
    (``project_metadata_state`` is ``server``); any other project is reported unreadable.
    Returns ``(report, clean)``; ``clean`` is false when a project uses a label or
    could not be read.
    """
    report={}
    for name in (names or initialized_projects(root)):
        try:
            state=project_metadata_state(root,name)
        except (ValueError,OSError):state='absent'
        if state=='absent':
            report[name]={'error':'unknown or uninitialized project'};continue
        if state!='server':
            # bd would fall back to an embedded database here: it would CREATE
            # .beads/embeddeddolt inside the project and list nothing, which would read
            # as clean (kittrial-5bb.126 review). Nothing is run for such a project.
            report[name]={'error':server_metadata_sentence(project_metadata_document(root,name))}
            continue
        try:
            rows=json.loads(run_bd(root,name,['list','--all','--limit','0','--json']) or '[]')
            if not isinstance(rows,list):raise ValueError('unexpected list output')
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,TypeError) as error:
            report[name]={'error':'could not list the project: %s'%type(error).__name__};continue
        found=[{'id':row.get('id'),'labels':open_item_labelled(row.get('labels'))} for row in rows
               if isinstance(row,dict) and open_item_labelled(row.get('labels'))]
        report[name]={'rows':found}
    using=sorted(name for name,entry in report.items() if entry.get('rows'))
    unreadable=sorted(name for name,entry in report.items() if 'error' in entry)
    return {'projects':report,'using':using,'unreadable':unreadable},not using and not unreadable

def initialized_projects(root):
    """Every initialized project name in this runtime, sorted.

    ``backup --all`` must enumerate real projects only, so a name counts when its
    directory carries the native marker ``.beads/metadata.json`` that the other
    host commands already require. A stray or half-created directory, a symlinked
    directory and a name that could never be a project are not targets.
    """
    projects=root/'projects'
    if not projects.is_dir():return []
    found=[]
    for path in projects.iterdir():
        if path.is_symlink() or not path.is_dir():continue
        if not re.fullmatch(r'[a-z][a-z0-9]{1,23}',path.name):continue
        if (path/'.beads'/'metadata.json').is_file():found.append(path.name)
    return sorted(found)

def merge_slot_report(root,names=None):
    """Read-only report of the projects whose merge slot is not healthy (kittrial-5bb.202 item 4).

    Every initialized project of this runtime (or the ones named) is read once through
    ``project_merge_slot_state``, which never writes. A project is listed under exactly one
    of ``missing``, ``damaged``, ``unreadable`` or ``healthy``. ``missing``/``damaged`` name
    the merge-create repair in the project's ``detail``; ``unreadable`` is a project whose
    slot could not be read at all. Returns ``(report, healthy)``: ``healthy`` is true only
    when at least one project was read and every one of them is healthy, so a caller can use
    it as a gate. No lock and no write: bd runs only for a project whose metadata records
    the Dolt server coordinates.
    """
    report={}
    for name in (names or initialized_projects(root)):
        report[name]=project_merge_slot_state(root,name)
    groups={state:sorted(name for name,entry in report.items() if entry['state']==state)
            for state in ('missing','damaged','unknown','healthy')}
    return ({'schema_version':1,'projects':report,
             'missing':groups['missing'],'damaged':groups['damaged'],
             'unreadable':groups['unknown'],'healthy':groups['healthy'],
             'not_healthy':sorted(groups['missing']+groups['damaged']+groups['unknown'])},
            bool(report) and not groups['missing'] and not groups['damaged'] and not groups['unknown'])

def assignee_name_report(root,names=None,state=None):
    """Read-only check: rows whose assignee is not an exact actor id (kittrial-5bb.333).

    An assignee is an actor id; a tracker row that stores a display name is undeliverable
    by the agent that owns it because every ownership check compares the actor id. This
    report lists every such row for a PERSON to decide, with ``candidates``: the actor ids
    that currently carry that display name (empty when no identity does).

    It deliberately does NOT emit a single resolved actor or recommend writing it back. A
    display name can be claimed by a newly registered session or agent that has never
    acted, so the candidate list is evidence, not an answer; the task's review showed that
    a write-back recommendation would make such a takeover permanent. It also never writes.

    ``state`` is the web service's live authority document (default
    ``root/http-state.json``); the accounts, agents and worker credentials there are what
    make an agent's display name visible. A project whose metadata does not record the Dolt
    server coordinates is not read at all, as in ``open-item-label-check``. Returns
    ``(report, clean)``; ``clean`` is true only when every project was read and no row was
    listed. No lock, no write.
    """
    import endpoint
    import assignee_names
    state_path=Path(state) if state is not None else (root/'http-state.json')
    class _Store:
        store=str(state_path)
    authority=_Store() if state_path.is_file() else None
    report={}
    for name in (names or initialized_projects(root)):
        path=project_dir(root,name)
        try:
            metadata=project_metadata_state(root,name)
        except (ValueError,OSError):metadata='absent'
        if metadata=='absent':
            report[name]={'error':'unknown or uninitialized project'};continue
        if metadata!='server':
            report[name]={'error':server_metadata_sentence(project_metadata_document(root,name))}
            continue
        try:
            rows=record_json.loads_rows(run_bd(root,name,['export','--all']))
            if not isinstance(rows,list) or any(not isinstance(row,dict) or row.get('malformed') for row in rows):
                raise ValueError('the project rows could not be read completely')
            # The IDENTITY roster only (sessions, accounts, agents, worker credentials). The
            # assignment-time writer additionally treats any stored assignee/author as exact;
            # this report deliberately does not, because its job is to surface a value that
            # is not a registered identity for a person to judge.
            found=endpoint.assignee_identities(root,path,authority)
            index=assignee_names.index(found['entries'])
            index['complete']=found['complete']
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired,OSError,ValueError,TypeError) as error:
            report[name]={'error':'could not read the project: %s'%type(error).__name__};continue
        exact=[];listed=[]
        for row in rows:
            if not isinstance(row,dict):continue
            assignee=row.get('assignee')
            if not isinstance(assignee,str) or not assignee:continue
            if assignee in index['by_actor']:
                exact.append(assignee);continue
            listed.append({'id':row.get('id'),'assignee':assignee,
                           'candidates':list(index['by_name'].get(assignee) or []),
                           'needs_decision':True})
        report[name]={'rows':listed,
                      'with_candidates':[item for item in listed if item['candidates']],
                      'no_candidate':[item for item in listed if not item['candidates']],
                      'exact_actor_rows':len(exact),
                      'roster_complete':bool(index.get('complete'))}
    listed=sorted(name for name,entry in report.items() if entry.get('rows'))
    unreadable=sorted(name for name,entry in report.items() if 'error' in entry)
    return ({'schema_version':1,'projects':report,'not_actor':listed,'unreadable':unreadable},not listed and not unreadable)

def _revoked_list(found,limit):
    """One revocation list: the first `limit` entries, or every entry when limit is None.

    `operators remove` truncates at 5 with `(+N more)`, which left an operator no way to
    see the rest; `--all-revoked` passes limit=None and names them all
    (kittrial-5bb.92 item 3).
    """
    if limit is None:
        return ', '.join(found) or 'none'
    return (', '.join(found[:limit])+(' (+%d more)'%(len(found)-limit) if len(found)>limit else '')) or 'none'

def revoked_proposal_records(root,actor,limit=5):
    """Name the requirement-proposal effects of one operator's revocation.

    A proposal disposition, an owner decision and a contribution-settings record count
    only while their native author is on the operator allowlist. Removing an operator
    therefore moves every proposal they decided back to its earlier trusted state, and
    can make the settings chain read empty (the actor map and the deciders), which stops
    triage. Both are named here, from the difference between a read under the live
    allowlist and one without `actor`, with the reader every other read uses. Read-only
    and best-effort, like `revoked_revert_records`.
    """
    import proposal_records
    authority=operators(root)
    changed=[];settings=[];unreadable=0
    for name in initialized_projects(root):
        path=project_dir(root,name)
        try:
            rows=record_json.loads_rows(run_bd(root,name,['export','--all']))
            moved,setting=proposal_records.revocation_effects(rows,authority,actor,path)
            changed+=['%s/%s'%(name,item) for item in moved]
            if setting:settings.append('%s: %s'%(name,setting))
        except (OSError,ValueError,TypeError,KeyError,subprocess.CalledProcessError):
            unreadable+=1
    def listed(found):
        return _revoked_list(found,limit)
    return (' Requirement proposals: dispositions, owner decisions and contribution settings they recorded stop '
            'counting too (proposals whose state changes: %s; contribution settings that change: %s; projects that '
            'could not be read: %d). Re-adding the operator restores them; otherwise re-enter the settings with '
            'admin.py proposal-settings, and note that %s.'
            %(listed(changed),listed(settings),unreadable,proposal_records.NO_REPAIR[0].lower()+proposal_records.NO_REPAIR[1:]))

def revoked_keyed_voids(root,actor,limit=5):
    """Name the reference and capability repairs one operator's revocation undoes.

    A void of a reference or capability record (kittrial-5bb.74) applies only while its
    native author is on the operator allowlist, so removing that operator brings back
    the record it voided: the entry reads malformed again, or an anchor whose every
    record was voided holds a record again. The count is the voids the actor authored
    that apply today; the entries are those whose reading changes between the live
    allowlist and the allowlist without `actor`, read by the reader every other read
    uses. Read-only and best-effort, like `revoked_revert_records`.
    """
    import capability_records,reference_records,interface_records
    authority=operators(root)
    remaining=frozenset(item for item in authority if item!=actor)
    count=0;changed=[];unreadable=0
    for name in initialized_projects(root):
        try:
            rows=record_json.loads_rows(run_bd(root,name,['export','--all']))
        except (OSError,ValueError,TypeError,KeyError,subprocess.CalledProcessError):
            unreadable+=1
            continue
        for kind in (reference_records.KIND,capability_records.KIND,interface_records.KIND):
            for row in rows:
                if not isinstance(row,dict) or kind.type_label not in (row.get('labels') or []):continue
                mine=[payload for payload,comment in kind.applied_voids(row,authority)[0] if comment.get('author')==actor]
                if not mine:continue
                count+=len(mine)
                def reading(allowed):
                    if not kind.has_live_record(row,allowed):return None,'no record'
                    view=kind.entry_view(row,allowed)
                    return view['key'],view['state']
                (key,before),(_,after)=reading(authority),reading(remaining)
                if before!=after:
                    changed.append('%s/%s %s %s -> %s'%(name,kind.noun,key or row.get('id'),before,after))
    changed.sort()
    shown=_revoked_list(changed,limit)
    return (' Voids of reference and capability records they authored stop applying too (%d void%s; entries '
            'whose reading changes: %s; projects that could not be read: %d).'
            %(count,'' if count==1 else 's',shown,unreadable))

def revoked_revert_records(root,actor,limit=5):
    """Name the host-issued records one operator's revocation changes.

    ``operators remove ACTOR --confirm-revoke`` makes every record that operator
    authored stop applying: voids (the pre-existing warning) and, since
    kittrial-5bb.52, the host-issued integration revert records and RETRACTIONS
    too. Those pull in opposite directions and both must be reported: a revert the
    actor issued stops applying, while a retraction the actor issued also stops
    applying, which RE-APPLIES the revert it retracted (kittrial-5bb.52 review item
    ``smaller``).

    The answer is the difference between the reverts honoured under the LIVE
    deployment allowlist and under that allowlist without ``actor``, read by the
    same reader every other read uses. That is what makes retractions count: a
    revert already retracted by another operator is reported as neither stopping
    nor re-applying, and the scan never invents a single-actor authority by passing
    the revoked actor alone. Read-only and best-effort: each initialized project is
    exported, its host journal is consulted, and a project that cannot be read is
    reported as unreadable rather than failed -- the allowlist change must not
    depend on one broken runtime.
    """
    from review_workflow import revert_records
    def listed(found):
        return _revoked_list(found,limit)
    authority=operators(root)
    remaining=frozenset(item for item in authority if item!=actor)
    stopped=[];reapplied=[];unreadable=0
    for name in initialized_projects(root):
        path=project_dir(root,name)
        try:
            rows=record_json.loads_rows(run_bd(root,name,['export','--all']))
        except (OSError,ValueError,TypeError,KeyError):
            unreadable+=1
            continue
        for row in rows:
            if not isinstance(row,dict) or row.get('issue_type')=='event':continue
            try:
                before,_=revert_records(row,authority,path)
                after,_=revert_records(row,remaining,path)
            except (ValueError,TypeError,KeyError):
                unreadable+=1
                continue
            task=str(row.get('id') or '?')
            was={record['comment_id'] for record in before}
            now={record['comment_id'] for record in after}
            stopped.extend(task+'/'+cid for cid in sorted(was-now))
            reapplied.extend(task+'/'+cid for cid in sorted(now-was))
    stopped=sorted(set(stopped));reapplied=sorted(set(reapplied))
    parts=[]
    if stopped:
        parts.append('host-issued integration revert records that stop applying: '+listed(stopped))
    if reapplied:
        parts.append('host-issued retractions that stop applying, so these reverted integrations '
                     're-apply: '+listed(reapplied))
    if not parts:
        parts.append('no host-issued integration revert record stops or re-applies')
    parts.append('projects that could not be read: %d'%unreadable)
    return ' ('+'; '.join(parts)+')'


def backup_pair_state(root,name):
    """(complete, reason) for one project's last backup pair, read from disk.

    The pair is the native backup directory plus its coordination sidecar, and the
    sidecar's own ``status`` is the record of whether the native sync finished, so
    the state is re-derived from the files rather than assumed from a successful
    call: an absent directory, an absent or still ``pending`` sidecar and an
    unreadable record all mean NOT complete, with the reason to report.
    """
    native=root/'backups'/name
    sidecar=root/'backups'/(name+'.coordination.json')
    if not native.is_dir():return False,'native backup directory is missing'
    # Through read_sidecar_json, never a plain open: a FIFO in place of the sidecar made
    # `backup-status --require-complete` wait until it was killed (kittrial-5bb.152).
    data,problem=read_sidecar_json(sidecar)
    if problem=='it is a symlink':return False,'coordination sidecar must not be a symlink'
    if problem=='it is not a regular file':return False,'coordination sidecar is not a regular file'
    if problem is not None:return False,'coordination sidecar is not readable JSON'
    if data is None:return False,'coordination sidecar is missing'
    if not isinstance(data,dict) or data.get('schema_version')!=1:
        return False,'coordination sidecar has an unexpected schema'
    if data.get('status')!='complete':
        return False,'coordination sidecar status is %r, not complete'%(data.get('status'),)
    return True,None

def backup_status_record(results,scope,generated_at,http_state=None):
    """Build the schema-1 status record for one run (see validate_backup_status).

    ``http_state`` (kittrial-5bb.331) is this run's HTTP-state entry; a copy that is
    neither complete nor absent makes the whole run incomplete - the accounts and
    agents are exactly what a lost disk must not lose.
    """
    projects=[]
    for item in results:
        entry={'name':item['name'],'status':item['status']}
        if item.get('degraded'):
            entry['degraded']=item['degraded']
        if item.get('task_files') is not None:
            entry['task_files']=item['task_files']   # kittrial-5bb.380: the files' backup beside the pair
        if item['status']=='complete':
            entry['completed_at']=item['completed_at']
            entry['pair']={'native':'backups/'+item['name'],
                           'coordination':'backups/'+item['name']+'.coordination.json'}
            if item.get('rooms') is not None:
                entry['rooms']=item['rooms']
            if item.get('interviews') is not None:
                entry['interviews']=item['interviews']
            if item.get('standards') is not None:
                entry['standards']=item['standards']
        else:
            entry['reason']=item['reason']
        projects.append(entry)
    complete=bool(projects) and all(p['status']=='complete' for p in projects)
    if http_state is not None and http_state.get('status') not in (None,'complete','absent'):
        complete=False
    record={'schema_version':1,'scope':scope,'generated_at':generated_at,
            'status':'complete' if complete else 'incomplete',
            'projects':projects}
    if http_state is not None:
        record['http_state']=http_state
    return record

def validate_backup_status(record):
    """Validate a scheduled-backup status record (schema 1).

    The file is the operator's machine-readable statement of which projects have a
    complete backup pair, so it is validated with the same strictness as the
    coordination records and before it is written or trusted. A record that could
    claim completeness it cannot support is refused: an unknown status or scope, a
    ``complete`` entry without a timestamp or without the exact pair paths for its
    own name, a non-complete entry without a reason, a repeated or invalid project
    name, an empty project list, and a run status that disagrees with its entries.
    """
    if not isinstance(record,dict):raise ValueError('Backup status must be an object')
    if record.get('schema_version')!=1:raise ValueError('Backup status schema_version must be 1')
    if record.get('scope') not in ('all','named'):raise ValueError('Backup status scope must be all or named')
    if not utc_timestamp(record.get('generated_at')):
        raise ValueError('Backup status generated_at must be a UTC timestamp')
    projects=record.get('projects')
    if not isinstance(projects,list) or not projects:
        raise ValueError('Backup status must list at least one project')
    seen=set();complete=0
    for entry in projects:
        if not isinstance(entry,dict):raise ValueError('Backup status project entry must be an object')
        name=entry.get('name')
        try:validate_name(name)
        except (TypeError,ValueError):raise ValueError('Backup status project name is invalid: %r'%(name,)) from None
        if name in seen:raise ValueError('Backup status repeats project '+name)
        seen.add(name)
        status=entry.get('status')
        if status not in ('complete','failed','skipped'):
            raise ValueError('Backup status for %s must be complete, failed or skipped'%name)
        if status=='complete':
            complete+=1
            if not utc_timestamp(entry.get('completed_at')):
                raise ValueError('Complete backup status for %s needs a UTC completed_at timestamp'%name)
            expected={'native':'backups/'+name,'coordination':'backups/'+name+'.coordination.json'}
            if entry.get('pair')!=expected:
                raise ValueError('Complete backup status for %s must name the pair %s'%(name,expected))
            if 'reason' in entry:
                raise ValueError('Complete backup status for %s must not carry a failure reason'%name)
            degraded=entry.get('degraded')
            if degraded is not None and (not isinstance(degraded,str) or not degraded.strip()):
                raise ValueError('Degraded backup status for %s needs a nonempty message'%name)
            files=entry.get('task_files')
            if files is not None and (not isinstance(files,dict) or files.get('status') not in ('complete','failed')):
                raise ValueError('Backup status task_files for %s must be complete or failed'%name)
            rooms=entry.get('rooms')
            if rooms is not None:
                if not isinstance(rooms,dict) or set(rooms)!={'file','sha256','last_complete'} \
                        and set(rooms)!={'file','sha256'}:
                    raise ValueError('Rooms backup status for %s must name file, sha256 and optionally last_complete'%name)
                if rooms['file']!='backups/'+name+ROOMS_SUFFIX:
                    raise ValueError('Rooms backup status for %s must name backups/%s%s'%(name,name,ROOMS_SUFFIX))
                if not re.fullmatch(r'[0-9a-f]{64}',rooms.get('sha256') or ''):
                    raise ValueError('Rooms backup status for %s needs the rooms file sha256'%name)
                last=rooms.get('last_complete')
                if last is not None:
                    if not isinstance(last,dict) or set(last)!={'file','sha256'}:
                        raise ValueError('Rooms last_complete status for %s must name file and sha256'%name)
                    if last['file']!='backups/'+name+ROOMS_LAST_COMPLETE_SUFFIX:
                        raise ValueError('Rooms last_complete status for %s must name backups/%s%s'%(
                            name,name,ROOMS_LAST_COMPLETE_SUFFIX))
                    if not re.fullmatch(r'[0-9a-f]{64}',last.get('sha256') or ''):
                        raise ValueError('Rooms last_complete status for %s needs its sha256'%name)
            interviews=entry.get('interviews')
            if interviews is not None:
                if not isinstance(interviews,dict):
                    raise ValueError('Interviews backup status for %s must be an object'%name)
                if interviews.get('status')=='failed':
                    if not isinstance(interviews.get('reason'),str) or not interviews['reason'].strip():
                        raise ValueError('Failed interviews backup status for %s must say why'%name)
                    if set(interviews)-{'status','reason','ignored_temp_files'}:
                        raise ValueError('Failed interviews backup status for %s has unknown fields'%name)
                else:
                    if not set(interviews)<={'file','sha256','last_complete','ignored_temp_files'} \
                            or not {'file','sha256'}<=set(interviews):
                        raise ValueError('Interviews backup status for %s must name file, sha256 and optionally last_complete'%name)
                    if interviews['file']!='backups/'+name+INTERVIEWS_SUFFIX:
                        raise ValueError('Interviews backup status for %s must name backups/%s%s'%(name,name,INTERVIEWS_SUFFIX))
                    if not re.fullmatch(r'[0-9a-f]{64}',interviews.get('sha256') or ''):
                        raise ValueError('Interviews backup status for %s needs the interviews file sha256'%name)
                    ilast=interviews.get('last_complete')
                    if ilast is not None:
                        if not isinstance(ilast,dict) or set(ilast)!={'file','sha256'}:
                            raise ValueError('Interviews last_complete status for %s must name file and sha256'%name)
                        if ilast['file']!='backups/'+name+INTERVIEWS_LAST_COMPLETE_SUFFIX:
                            raise ValueError('Interviews last_complete status for %s must name backups/%s%s'%(
                                name,name,INTERVIEWS_LAST_COMPLETE_SUFFIX))
                        if not re.fullmatch(r'[0-9a-f]{64}',ilast.get('sha256') or ''):
                            raise ValueError('Interviews last_complete status for %s needs its sha256'%name)
                ignored_temps=interviews.get('ignored_temp_files')
                if ignored_temps is not None and (not isinstance(ignored_temps,list) or not all(
                        isinstance(item,str) and item.strip() for item in ignored_temps)):
                    raise ValueError('Interviews backup status ignored_temp_files for %s must list file names'%name)
            standards=entry.get('standards')
            if standards is not None:
                if not isinstance(standards,dict) or set(standards)!={'file','sha256','last_complete'} \
                        and set(standards)!={'file','sha256'}:
                    raise ValueError('Standards backup status for %s must name file, sha256 and optionally last_complete'%name)
                if standards['file']!='backups/'+name+STANDARDS_SUFFIX:
                    raise ValueError('Standards backup status for %s must name backups/%s%s'%(name,name,STANDARDS_SUFFIX))
                if not re.fullmatch(r'[0-9a-f]{64}',standards.get('sha256') or ''):
                    raise ValueError('Standards backup status for %s needs the standards file sha256'%name)
                slast=standards.get('last_complete')
                if slast is not None:
                    if not isinstance(slast,dict) or set(slast)!={'file','sha256'}:
                        raise ValueError('Standards last_complete status for %s must name file and sha256'%name)
                    if slast['file']!='backups/'+name+STANDARDS_LAST_COMPLETE_SUFFIX:
                        raise ValueError('Standards last_complete status for %s must name backups/%s%s'%(
                            name,name,STANDARDS_LAST_COMPLETE_SUFFIX))
                    if not re.fullmatch(r'[0-9a-f]{64}',slast.get('sha256') or ''):
                        raise ValueError('Standards last_complete status for %s needs its sha256'%name)
        else:
            reason=entry.get('reason')
            if not isinstance(reason,str) or not reason.strip():
                raise ValueError('Backup status for %s must say why it is not complete'%name)
            if 'completed_at' in entry or 'pair' in entry:
                raise ValueError('Incomplete backup status for %s must not carry a completion'%name)
            if 'degraded' in entry:
                raise ValueError('Incomplete backup status for %s must not carry a degraded message'%name)
            if 'rooms' in entry:
                raise ValueError('Incomplete backup status for %s must not carry a rooms backup'%name)
            if 'interviews' in entry:
                raise ValueError('Incomplete backup status for %s must not carry an interviews backup'%name)
            if 'standards' in entry:
                raise ValueError('Incomplete backup status for %s must not carry a standards backup'%name)
    expected='complete' if complete==len(projects) else 'incomplete'
    http_state=record.get('http_state')
    if http_state is not None:
        if not isinstance(http_state,dict) or http_state.get('status') not in ('complete','absent','degraded'):
            raise ValueError('Backup status http_state must be complete, absent or degraded')
        if http_state['status']=='complete':
            if not isinstance(http_state.get('files'),list) or not http_state['files']:
                raise ValueError('A complete http_state entry must name the files it copied')
            if not isinstance(http_state.get('path'),str) or not http_state['path'].strip():
                raise ValueError('A complete http_state entry must name the live path it copied')
        if http_state['status']=='degraded' and (not isinstance(http_state.get('reason'),str)
                                                 or not http_state['reason'].strip()):
            raise ValueError('A degraded http_state entry must say why')
        if http_state['status'] in ('complete','degraded') and expected=='complete':
            expected='complete' if http_state['status'] in ('complete','absent') else 'incomplete'
    if record.get('status')!=expected:
        raise ValueError('Backup status run status must be %s for its project entries'%expected)

def write_backup_status(root,record):
    from coordination import atomic
    validate_backup_status(record)
    atomic(root/'backups'/BACKUP_STATUS_NAME,record)

def merged_backup_status(root,record):
    """``record`` merged with the last known state of the projects it did not touch.

    A named or single-project run must not erase the last known state of the other
    projects, so their entries are carried forward from the previous file. `scope` and
    `generated_at` always describe THIS run truthfully, and a carried-forward entry
    keeps the completion time or failure reason from when it was last observed, so the
    merge cannot dress a stale entry up as this run's result. ``--require-complete``
    still refuses a record whose scope is not ``all`` and still re-checks every pair on
    disk, so a merged record cannot pass the completeness gate on a stale entry alone.
    """
    try:
        previous=read_backup_status(root)
    except ValueError:
        previous=None
    if previous is None:return record
    # A project retired since the previous run is not carried forward: its last entry
    # (usually the failure that led to retiring it) would otherwise keep every later
    # record, and the health line built on it, incomplete for good.
    # An entry for a name that is not an initialized project at all (a mistyped name an
    # older kit recorded as skipped, or a directory removed by hand) is dropped for the
    # same reason; the gate checks every initialized project on disk, not this list.
    known=set(initialized_projects(root))
    entries={entry['name']:entry for entry in previous['projects'] if entry['name'] in known}
    for entry in record['projects']:entries[entry['name']]=entry
    merged=dict(record)
    merged['projects']=[entries[name] for name in sorted(entries)]
    complete=sum(1 for entry in merged['projects'] if entry['status']=='complete')
    merged['status']='complete' if complete==len(merged['projects']) else 'incomplete'
    # kittrial-5bb.500 F2: the run's HTTP state counts here too, as in backup_status_record. Without
    # it, every run after the first that had a degraded HTTP state built a 'complete' record that
    # validate_backup_status refused, so the run died with that ValueError and left the previous
    # status file standing.
    http_state=merged.get('http_state')
    if isinstance(http_state,dict) and http_state.get('status') not in (None,'complete','absent'):
        merged['status']='incomplete'
    return merged

def failure_reason(error):
    """One-line, size-bounded reason for a failed project, with the native stderr.

    The exception text alone (``Command '[...]' returned non-zero exit status 1.``)
    hides the diagnostic that says WHY the native command refused, so the captured
    stderr (or stdout) is appended when it adds anything. This is the native command's
    own output, never the environment or a command line, so no credential is echoed.
    """
    parts=[' '.join(str(error).split()) or error.__class__.__name__]
    extra=getattr(error,'stderr',None) or getattr(error,'stdout',None)
    if isinstance(extra,bytes):extra=extra.decode('utf-8','replace')
    extra=' '.join(str(extra or '').split())
    if extra and extra not in parts[0]:parts.append(extra)
    return ' '.join(parts)[:400]

def read_backup_status(root):
    path=root/'backups'/BACKUP_STATUS_NAME
    if path.is_symlink():raise ValueError('Backup status file must not be a symlink')
    if not path.is_file():raise ValueError('No backup status file; run a backup first')
    try:record=json.loads(read_regular_text(path))
    except (OSError,ValueError):raise ValueError('Backup status file is not readable JSON') from None
    validate_backup_status(record)
    return record

#: The operator's recorded statement that this runtime's backups are scheduled elsewhere
#: (kittrial-5bb.220 F1). A separate sidecar from backup-status.json, which a backup run
#: rewrites; this note is an operator statement, not a run result.
BACKUP_SCHEDULE_NOTE_NAME='backup-schedule-note.json'
#: The note is one short line of operator text, so a file much bigger than this is not read.
BACKUP_SCHEDULE_NOTE_MAX=300
BACKUP_SCHEDULE_NOTE_FILE_MAX=4096
#: ``recorded_by`` is an actor name, not free text: a hand-made note carrying a 3,000-character or
#: multi-line one is no note (kittrial-5bb.251 item 5).
BACKUP_SCHEDULE_ACTOR_MAX=200
#: Every set and clear is appended (who, when, which) to this bounded log beside the note
#: (kittrial-5bb.220 review 2 item 4a): the note itself is only the current statement.
BACKUP_SCHEDULE_LOG_NAME='backup-schedule-log.jsonl'
BACKUP_SCHEDULE_LOG_MAX=100
#: Bounded by BYTES as well as lines (kittrial-5bb.251 item 6): 100 lines of a bounded note and a
#: bounded actor are small, but the bound must not rest on that, and the byte bound is what the log
#: is trimmed to when a hand-written line makes it big.
BACKUP_SCHEDULE_LOG_BYTES_MAX=65536

def backup_schedule_log(root):
    """The recorded set and clear history, oldest first, as a read-only list of entries.

    A log holding bytes that are not UTF-8 is no log (its lines cannot be read), never an
    error for a caller that only wants the history (kittrial-5bb.220 review 3 item 4).
    """
    path=root/'backups'/BACKUP_SCHEDULE_LOG_NAME
    if path.is_symlink() or not path.is_file():return []
    try:lines=read_regular_text(path).splitlines()
    except (OSError,ValueError):return []
    entries=[]
    for line in lines[-BACKUP_SCHEDULE_LOG_MAX:]:
        if not line.strip():continue
        try:entry=record_json.loads(line)
        except ValueError:continue
        if isinstance(entry,dict):entries.append(entry)
    return entries

def _append_backup_schedule_log(root,entry):
    """Append one set or clear line, keeping the newest lines within the line AND byte bounds.

    A convenience log, never a gate: a log that cannot be read or written does not fail the
    command that recorded the note. A log holding bytes that are not UTF-8 cannot be read
    line by line, so the damaged file is kept aside and a new log started rather than
    failing every later set and clear (kittrial-5bb.220 review 3 item 4).

    Returns a sentence to show when a log was set aside, or None. It is bounded by BYTES as
    well as lines now (kittrial-5bb.251 item 6): bounding by lines alone left the mutant that
    dropped the bound alive, and nothing but the line count stood behind the size.
    """
    backups=root/'backups'
    if backups.is_symlink() or not backups.is_dir():return None
    path=backups/BACKUP_SCHEDULE_LOG_NAME
    if path.is_symlink():return None
    lines=[];set_aside=None
    try:
        if path.is_file():lines=[line for line in read_regular_text(path).splitlines() if line.strip()]
    except (OSError,ValueError):
        lines=[]
        # The damaged log is kept aside AND said, so an operator is not left wondering why the
        # history starts again (kittrial-5bb.251 item 6). An earlier set-aside is not overwritten
        # silently: the first free name wins and is the one the sentence names (review item 4,
        # small).
        try:
            index=1
            damaged=path.with_name(path.name+'.damaged')
            while damaged.exists():
                index+=1
                damaged=path.with_name('%s.damaged.%d'%(path.name,index))
            path.replace(damaged)
            set_aside='The backup schedule log could not be read, so it was kept aside as %s and a new log was started.'%damaged.name
        except OSError:
            set_aside=('The backup schedule log could not be read, and it could not be kept aside either, so a new '
                       'log replaced it.')
    lines.append(json.dumps(entry,sort_keys=True,ensure_ascii=True))
    lines=lines[-BACKUP_SCHEDULE_LOG_MAX:]
    # The byte bound: drop the OLDEST lines while the text is too big, keeping the new entry.
    while len(lines)>1 and len(('\n'.join(lines)+'\n').encode('utf-8'))>BACKUP_SCHEDULE_LOG_BYTES_MAX:
        lines=lines[1:]
    try:atomic_private_write(path,'\n'.join(lines)+'\n')
    except (OSError,ValueError):pass
    return set_aside

def read_backup_schedule_note(root):
    """The recorded statement that backups are scheduled elsewhere, or None.

    The statement is an explicit, attributed record written by an operator (never an
    inference from the age of the last run, which a manual or one-off run would fake).
    ``note``, ``recorded_by`` and ``recorded_at`` must each be a string of the expected
    shape: an unreadable, oversized or malformed note, or a hand-made one with a wrong
    type, reads as None, so one bad file can never take the whole set-up page down
    (kittrial-5bb.220 review 2 item 3).
    """
    path=root/'backups'/BACKUP_SCHEDULE_NOTE_NAME
    if path.is_symlink() or not path.is_file():return None
    try:
        record=record_json.loads(read_regular_text(path,limit=BACKUP_SCHEDULE_NOTE_FILE_MAX))
    except (OSError,ValueError):return None
    # The version must be the INTEGER 1: True == 1 and 1.0 == 1 in Python, so a hand-made
    # `schema_version: true` or `1.0` passed the plain comparison (kittrial-5bb.251 item 5).
    if not isinstance(record,dict) or type(record.get('schema_version')) is not int \
            or record.get('schema_version')!=1:return None
    note,by,at=record.get('note'),record.get('recorded_by'),record.get('recorded_at')
    if not isinstance(note,str) or not note.strip():return None
    # The WRITER refuses a control, format or line-separator character in the note, and a lone
    # surrogate (see write_backup_schedule_note). A hand-made file skipped all of that, so ESC, a
    # bidi override or U+2028 in the note reached the terminal and the set-up page
    # (kittrial-5bb.251 item 1). The same categories are refused HERE, on the read path, so a
    # record an older kit wrote still reads as long as its text is plain.
    if any(unicodedata.category(ch) in ('Cc','Cf','Zl','Zp','Cs') for ch in note):return None
    # The actor is a name, and one of the shape a name that reads as itself has: the rule
    # actor_names applies to a head. Bounded AND shaped, because a hand-made note could otherwise
    # carry ESC, a space, a bidi override or 3,000 characters where the note's author belongs
    # (kittrial-5bb.251 item 1). Surrounding whitespace is stripped first, as the note's is.
    author=by.strip() if isinstance(by,str) else None
    if not isinstance(author,str) or not actor_names.HEAD_SHAPE.fullmatch(author):return None
    if len(author)>BACKUP_SCHEDULE_ACTOR_MAX:return None
    if not isinstance(at,str) or not real_utc_timestamp(at):return None
    return {'note':note.strip(),'recorded_at':at,'recorded_by':author}

def write_backup_schedule_note(root,note,actor):
    """Record the operator's statement that backups are scheduled elsewhere, and log the set."""
    from coordination import atomic
    note=(note or '').strip()
    if not note:raise ValueError('The note must be non-empty text')
    if any(ch in '\n\r' for ch in note) or len(note)>BACKUP_SCHEDULE_NOTE_MAX:
        raise ValueError('The note must be one line of at most %d characters'%BACKUP_SCHEDULE_NOTE_MAX)
    # A control, format or line-separator character would be invisible or reorder the page, so it
    # is refused as a newline is (kittrial-5bb.220 review 2 item 3).
    if any(unicodedata.category(ch) in ('Cc','Cf','Zl','Zp') for ch in note):
        raise ValueError('The note must not contain control or format characters')
    # A note the shell decoded from a byte that is not valid UTF-8 holds a lone surrogate
    # (category Cs): written as UTF-8 it raised UnicodeEncodeError from coordination.atomic, after
    # nothing was written (kittrial-5bb.251 item 1). Refused here, in one sentence.
    if any(unicodedata.category(ch)=='Cs' for ch in note):
        raise ValueError('The note must be text that can be written as UTF-8; it holds a character that cannot '
                         '(a byte that is not valid UTF-8 reached the command line)')
    actor=(actor or '').strip()
    if not actor:raise ValueError('Name the operator recording it with --actor')
    backups=root/'backups'
    if backups.is_symlink() or not backups.is_dir():
        raise ValueError('The backups directory does not exist under this root; prepare the runtime first')
    record={'schema_version':1,'note':note,'recorded_at':utc_stamp(),'recorded_by':actor}
    atomic(backups/BACKUP_SCHEDULE_NOTE_NAME,record)
    warning=_append_backup_schedule_log(root,{'at':record['recorded_at'],'by':actor,'action':'set'})
    if warning:record['log_warning']=warning
    return record

def clear_backup_schedule_note(root,actor=None):
    """Remove the recorded statement; True if one was removed. The clear is logged too."""
    path=root/'backups'/BACKUP_SCHEDULE_NOTE_NAME
    if path.is_symlink():raise ValueError('Backup schedule note must not be a symlink')
    removed=False
    if path.is_file():
        path.unlink();removed=True
    elif path.exists():
        raise ValueError('Backup schedule note is not a file')
    if removed and isinstance(actor,str) and actor.strip():
        warning=_append_backup_schedule_log(root,{'at':utc_stamp(),'by':actor.strip(),'action':'clear'})
        if warning:print(warning)          # the operator asked on the command line; say it there
    return removed

def degraded_projects(root,record):
    """``[(name, message)]``: the projects the last run recorded complete but degraded.

    A degraded project has a restorable tracker backup that is missing something it
    should carry (today: a GUIDANCE pair that was mismatched or unreadable when the
    backup ran). It does not fail ``--require-complete`` or the daily timer; it is what
    ``--require-clean`` refuses, and what the summary lines name, so it cannot be missed
    (kittrial-5bb.105). A project retired since the run is left out, as in the gate.
    """
    retired={name for name,_ in retired_entries(root)}-set(initialized_projects(root))
    return [(entry['name'],entry['degraded']) for entry in record['projects']
            if entry.get('degraded') and entry['name'] not in retired]

def restore_degraded_note(root,project,destination):
    """The sentence ``restore-new`` prints when the last run recorded its source degraded.

    Read from the run record itself, whether or not the source project still exists (a
    restore is often of a project that is gone). None when the record is missing or
    unreadable, or does not name the project degraded.
    """
    try:record=read_backup_status(root)
    except (ValueError,OSError):return None
    for entry in record['projects']:
        if entry['name']==project and entry.get('degraded'):
            return ('Note: the last backup run recorded %s degraded, so what it names was not in this backup and '
                    'was not restored into %s: %s'%(project,destination,entry['degraded']))
    return None

def degraded_summary(degraded):
    """'2 degraded (alpha, beta)', or '' when none."""
    if not degraded:return ''
    return '%d degraded (%s)'%(len(degraded),', '.join(name for name,_ in degraded))

def require_complete_problems(root,record):
    """Why the last run does not cover every initialized project with a complete pair.

    This is the gate in front of both the operator's off-machine copy and the
    ``backup-copy`` helper, so it is one implementation. Beyond the run having used
    ``--all`` and every recorded pair still being complete on disk, the record is
    compared with ``initialized_projects(root)``: a project added after the last run is
    absent from the record and is reported by name instead of being silently ignored.
    A project is named at most once (the most concrete reason wins).
    """
    problems=[];seen=set()
    def add(key,text):
        if key in seen:return
        seen.add(key);problems.append(text)
    if record.get('scope')!='all':
        add('scope','the last run was a named run, so it does not cover every initialized project')
    entries={entry['name']:entry for entry in record['projects']}
    live=set(initialized_projects(root))
    retired={name for name,_ in retired_entries(root)}-live
    for entry in record['projects']:
        # A project retired since the run is no longer part of the runtime: the entry the
        # run recorded for it (often the failure that led to retiring it) is not a gap.
        if entry['name'] in retired:continue
        complete,reason=backup_pair_state(root,entry['name'])
        if not complete:add(entry['name'],'%s: %s'%(entry['name'],reason))
    for name in initialized_projects(root):
        entry=entries.get(name)
        if entry is None:
            add(name,'%s: initialized project is absent from the last run record (added after it, or not on '
                    'the schedule); run backup --all'%name)
        elif entry['status']!='complete':
            add(name,'%s: the last run recorded %s, not complete'%(name,entry['status']))
    return problems

def backup_copy_skips(root,record):
    """``[(name, why)]``: the projects a per-project off-machine copy must skip (kittrial-5bb.160).

    The default ``backup-copy`` copies every project whose pair is complete now instead of
    refusing the whole run for one bad project. A project is copyable only when BOTH the last
    run recorded it ``complete`` AND its pair is still complete on disk: a failed run puts the
    previous complete sidecar back, so a record that says ``failed`` must win over a canonical
    sidecar that merely looks complete. Everything else is skipped with the same reason
    ``--require-complete`` would name. A retired project is not part of the runtime and is not
    listed. Sorted by name so the output is deterministic.
    """
    entries={entry['name']:entry for entry in record['projects']}
    live=initialized_projects(root)
    retired={name for name,_ in retired_entries(root)}-set(live)
    reasons={}
    def add(name,reason):
        if name not in reasons:reasons[name]=reason
    for entry in record['projects']:
        if entry['name'] in retired:continue
        complete,reason=backup_pair_state(root,entry['name'])
        if not complete:add(entry['name'],reason)
    for name in live:
        entry=entries.get(name)
        if entry is None:
            add(name,'initialized project is absent from the last run record (added after it, or not on the '
                    'schedule); run backup --all')
        elif entry['status']!='complete':
            add(name,'the last run recorded %s, not complete'%entry['status'])
    return sorted(reasons.items())

def backup_copy_generation(entry,sidecar_bytes,rooms_bytes=None,rooms_last_bytes=None,
                           standards_bytes=None,standards_last_bytes=None,
                           interviews_bytes=None,interviews_last_bytes=None):
    """The generation of the pair a copy run wrote, named from what the destination holds.

    Native directory, complete sidecar, operation-journal snapshot and—when the project
    has rooms or interviews—the separate ``.rooms.json`` / ``.interviews.json`` and their
    last-complete copies are one generation (review s1). The complete sidecar is the small
    file that identifies it, so the SHA-256 of the sidecar bytes copied is the generation's
    own name at the destination; the sidecar file digests travel alongside so a destination
    reader can tell they came from the same run. Never raises: the caller has the bytes it
    just copied.
    """
    generation={'completed_at':entry.get('completed_at'),
                'coordination_sha256':hashlib.sha256(sidecar_bytes).hexdigest()}
    if rooms_bytes is not None:
        generation['rooms_sha256']=hashlib.sha256(rooms_bytes).hexdigest()
    if rooms_last_bytes is not None:
        generation['rooms_last_complete_sha256']=hashlib.sha256(rooms_last_bytes).hexdigest()
    if interviews_bytes is not None:
        generation['interviews_sha256']=hashlib.sha256(interviews_bytes).hexdigest()
    if interviews_last_bytes is not None:
        generation['interviews_last_complete_sha256']=hashlib.sha256(interviews_last_bytes).hexdigest()
    if standards_bytes is not None:
        generation['standards_sha256']=hashlib.sha256(standards_bytes).hexdigest()
    if standards_last_bytes is not None:
        generation['standards_last_complete_sha256']=hashlib.sha256(standards_last_bytes).hexdigest()
    # Through the record guard, not a bare json.loads: a sidecar an older kit or an
    # operator wrote is still text this kit did not just create, and a deeply nested one
    # must read as "no manifest to name", never as a RecursionError out of a copy run.
    try:record=record_json.loads(sidecar_bytes)
    except (UnicodeDecodeError,ValueError):record=None
    manifest=record.get(NATIVE_MANIFEST_KEY) if isinstance(record,dict) else None
    if isinstance(manifest,dict) and isinstance(manifest.get('digest'),str):
        generation['native_manifest']=manifest['digest']
    return generation

def backup_copy_full_record(path):
    """What the completeness record at the destination says, or ``None`` when there is none.

    A partial run must not touch that record, so this only READS it: its own ``generated_at``
    and ``scope`` name the last full copy, and its SHA-256 pins the exact bytes a reader sees.
    The record is described rather than validated: a hand-made or older record at an operator's
    destination is still the record the skipped projects' copies belong to, and refusing to
    describe it would hide that from the run record.
    """
    path=Path(path)
    if path.is_symlink() or not path.is_file():return None
    try:raw=read_regular_text(path,raw=True)
    except (OSError,ValueError):return None
    described={'name':BACKUP_STATUS_NAME,'sha256':hashlib.sha256(raw).hexdigest()}
    # The record guard again: this file sits at an operator's off-machine destination, so
    # it may be hand-made or written by an older kit, and a deeply nested one must be
    # described by name and SHA-256 rather than fail the run record.
    try:parsed=record_json.loads(raw)
    except (UnicodeDecodeError,ValueError):parsed=None
    if isinstance(parsed,dict):
        for key in ('generated_at','scope','status'):
            value=parsed.get(key)
            if isinstance(value,str):described[key]=value
    return described

def backup_copy_run_record(full_record,copied,skipped,all_or_nothing,generated_at):
    """The schema-1 record of ONE off-machine copy run, to publish beside the full record.

    ``status`` is ``partial`` exactly when a project was skipped. ``full_record`` names the
    completeness record already at the destination (never this run's, unless this run published
    one), and ``note`` says in words which record the skipped projects' copies belong to. The
    text is deliberately explicit: from the destination alone, with no log and no runtime, a
    reader must be able to tell which copy came from which run (kittrial-5bb.160 review 2).
    """
    partial=bool(skipped)
    if partial and full_record is not None:
        note=('The copies of the skipped projects at this destination are those of the full record named in '
              'full_record (%s, generated_at %s); this partial run copied only the projects in copied, published '
              'no new completeness record, and left every other file here unchanged.'
              %(full_record['name'],full_record.get('generated_at','(no generated_at)')))
    elif partial:
        note=('This destination held no completeness record when this partial run ran, so any copy of a skipped '
              'project here cannot be attributed to a full record; this partial run copied only the projects in '
              'copied and left every other file here unchanged.')
    else:
        note=('This run copied every project it selected and published the completeness record named in '
              'full_record; every entry in copied is this run\'s copy.')
    return {'schema_version':1,'kind':'backup-copy-run','status':'partial' if partial else 'complete',
            'generated_at':generated_at,'all_or_nothing':bool(all_or_nothing),
            'copied':copied,'skipped':skipped,'full_record':full_record,'note':note}

def validate_backup_copy_run(record):
    """Validate a run record before it is written, so a destination never gets one that lies.

    The record is a statement a reader at a backup destination may have to trust without the
    runtime, so it is checked with the same strictness as the other schema-1 records: a known
    kind and status, a real UTC time, a status that agrees with whether anything was skipped,
    no repeated project, and a generation or a reason for every entry.
    """
    if not isinstance(record,dict):raise ValueError('Backup-copy run record must be an object')
    if record.get('schema_version')!=1:raise ValueError('Backup-copy run record schema_version must be 1')
    if record.get('kind')!='backup-copy-run':
        raise ValueError('Backup-copy run record kind must be backup-copy-run')
    if record.get('status') not in ('complete','partial'):
        raise ValueError('Backup-copy run record status must be complete or partial')
    if not real_utc_timestamp(record.get('generated_at')):
        raise ValueError('Backup-copy run record generated_at must be a UTC timestamp')
    if not isinstance(record.get('all_or_nothing'),bool):
        raise ValueError('Backup-copy run record all_or_nothing must be true or false')
    copied=record.get('copied');skipped=record.get('skipped')
    if not isinstance(copied,list) or not isinstance(skipped,list):
        raise ValueError('Backup-copy run record must list copied and skipped projects')
    if (record.get('status')=='partial')!=(len(skipped)>0):
        raise ValueError('Backup-copy run record status must be partial exactly when a project was skipped')
    seen=set()
    for item in copied:
        if not isinstance(item,dict):raise ValueError('Backup-copy run copied entry must be an object')
        name=item.get('name')
        try:validate_name(name)
        except (TypeError,ValueError):raise ValueError('Backup-copy run copied name is invalid: %r'%(name,)) from None
        if name in seen:raise ValueError('Backup-copy run record repeats project '+name)
        seen.add(name)
        generation=item.get('generation')
        if not isinstance(generation,dict):
            raise ValueError('Backup-copy run copied entry for %s must carry its generation'%name)
        digest=generation.get('coordination_sha256')
        if not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):
            raise ValueError('Backup-copy run generation for %s needs the coordination sidecar sha256'%name)
        completed=generation.get('completed_at')
        if completed is not None and not real_utc_timestamp(completed):
            raise ValueError('Backup-copy run generation completed_at must be a UTC timestamp or absent for %s'%name)
    for item in skipped:
        if not isinstance(item,dict):raise ValueError('Backup-copy run skipped entry must be an object')
        name=item.get('name')
        try:validate_name(name)
        except (TypeError,ValueError):raise ValueError('Backup-copy run skipped name is invalid: %r'%(name,)) from None
        if name in seen:raise ValueError('Backup-copy run record repeats project '+name)
        seen.add(name)
        reason=item.get('reason')
        if not isinstance(reason,str) or not reason.strip():
            raise ValueError('Backup-copy run skipped entry must say why %s was skipped'%name)
    full=record.get('full_record')
    if full is not None:
        if not isinstance(full,dict):
            raise ValueError('Backup-copy run full_record must be an object or null')
        digest=full.get('sha256')
        if not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):
            raise ValueError('Backup-copy run full_record needs the completeness record sha256')
    note=record.get('note')
    if not isinstance(note,str) or not note.strip():
        raise ValueError('Backup-copy run record must say in note which record the skipped copies belong to')

def copy_destination_path(value):
    """Validate the operator's off-machine copy destination.

    The copy is a plain mirror an operator can copy back into a runtime's ``backups/``
    directory, so the destination must be an explicit, absolute, non-root path with no
    whitespace: an ambiguous path is refused rather than guessed at.
    """
    path=Path(value).expanduser()
    if not path.is_absolute():raise ValueError('Destination must be an absolute path')
    path=path.resolve()
    if path==Path(path.anchor):raise ValueError('Destination must not be the filesystem root')
    if any(character.isspace() for character in str(path)):
        raise ValueError('Destination path must not contain whitespace')
    return path

def path_is_within(path,directory):
    """Whether ``path`` names ``directory`` itself or a location inside it.

    ``Path.resolve`` collapses 8.3 short names (``C:/Users/RUNNER~1`` on a Windows
    runner), symlinks and ``..`` so one runtime cannot be spelled two ways, and
    ``normcase`` folds the case difference Windows ignores. Comparing the literal
    spelling instead let a destination inside the runtime pass the containment
    refusal whenever the root was spelled with its short name.
    """
    path=Path(path).resolve();directory=Path(directory).resolve()
    return (os.path.normcase(str(path))==os.path.normcase(str(directory))
            or any(os.path.normcase(str(parent))==os.path.normcase(str(directory))
                   for parent in path.parents))

def _replace_with(staged,target):
    """Move ``staged`` onto ``target``, replacing it fully instead of merging.

    A directory is swapped by moving the old one aside first and removing it only after
    the new one is in place, so a failure cannot leave the destination as a mixture of
    two generations; a file is replaced in one step. The temporary ``.previous`` name is
    removed on success and put back if the swap of the new content fails.
    """
    import shutil
    target=Path(target)
    previous=None
    if target.is_symlink() or target.exists():
        previous=target.with_name(target.name+'.previous')
        if previous.is_symlink():
            previous.unlink()
        elif previous.is_dir():
            shutil.rmtree(previous)
        elif previous.exists():
            previous.unlink()
        os.replace(target,previous)
    try:
        os.replace(staged,target)
    except BaseException:
        if previous is not None and not (target.exists() or target.is_symlink()):
            os.replace(previous,target)
        raise
    if previous is not None:
        if previous.is_dir() and not previous.is_symlink():
            shutil.rmtree(previous,ignore_errors=True)
        else:
            try:previous.unlink()
            except OSError:pass

def backup_copy(root,destination,require_clean=False,all_or_nothing=False):
    """Reference off-machine copy of every project's last complete backup pair.

    By default the copy is PER PROJECT: a project the last run did not record complete, or
    whose pair is no longer complete on disk (its native directory, sidecar or journal is
    missing, pending, unreadable or changed), is skipped and named with why, every other
    project is copied, and the run still exits non-zero because something was skipped. A
    skipped project's previous off-machine copy is never touched, and nothing already at the
    destination is removed or rewritten: the completeness record of the last FULL copy stays
    exactly where it is, byte-identical, and this run publishes its own record beside it
    (``backup-copy-run.json``) saying that the run was partial, what it copied with each
    project's generation, what it skipped and why, and which completeness record the skipped
    projects' copies belong to, so a destination reader can tell which copy came from which
    run (kittrial-5bb.160 review 2).
    ``--all-or-nothing`` keeps the older, stricter behaviour: the
    ``backup-status --require-complete`` gate over every initialized project, refusing and
    copying nothing when any project is not complete. Each project is written as
    ``<DEST>/<name>`` (its native backup directory), ``<DEST>/<name>.coordination.json``
    (its complete sidecar) and — when the project has one — its operation-journal
    snapshot under the same file name the runtime's ``backups/`` directory uses
    (``<name>`` plus the journal store name), the same shape a runtime's ``backups/``
    directory has, so the copy can be copied back and restored; the operation journal is
    what keeps an acknowledged retry from re-executing after an off-machine restore.
    Each project's pair is copied into a per-run staging directory and only then moved into
    place by rename, so a concurrent ``--all`` cannot yield a mixed native directory beside
    a complete sidecar, a stale destination file is replaced rather than merged, and a
    failure cannot leave a half-refreshed generation. That project's backup lock is held for
    its whole staging (the same lock ``backup`` takes), while the project coordination lock
    is held only long enough to re-check the pair and copy the sidecar plus the journal
    snapshot: the long native ``copytree`` runs after the coordination lock is released, so
    copying a large database cannot block endpoint writes on it. Both commands take the two
    locks in the same order, so no deadlock is possible. Each project's native directory is
    also checked against the manifest its complete sidecar records, before and after that
    project's ``copytree``: a directory that no longer matches — a killed or interrupted run
    can leave it partly rewritten — is refused instead of copied, and a sidecar that records
    no manifest is reported as unverifiable rather than called clean. The completeness record
    is published last, and only when every project was copied; a partial run leaves the record
    already at the destination untouched and records itself beside it, and if anything fails
    the command exits non-zero with a clear error and publishes nothing new. The scheduled,
    encrypted
    off-machine system, its retention and its encryption stay the operator's: this is a
    generic, credential-free reference the operator can gate and schedule. It reads and
    copies files only; it never touches a unit, timer or schedule.
    """
    import fcntl
    import shutil
    generated_at=utc_stamp()
    record=read_backup_status(root)
    retired={name for name,_ in retired_entries(root)}-set(initialized_projects(root))
    if all_or_nothing:
        problems=require_complete_problems(root,record)
        if problems:
            raise SystemExit('backup-copy refused: not every initialized project has a complete backup pair '
                             'on disk: '+'; '.join(problems))
        skipped=[]
    else:
        skipped=backup_copy_skips(root,record)
    skipped_names={name for name,_ in skipped}
    to_copy=[entry for entry in sorted(record['projects'],key=lambda item:item['name'])
             if entry['name'] not in retired and entry['name'] not in skipped_names]
    # A degraded project copies (its tracker backup is restorable), but never silently:
    # each one is named with its message, and --require-clean refuses instead.
    degraded=degraded_projects(root,record)
    if degraded and require_clean:
        raise SystemExit('backup-copy refused (--require-clean): %s. %s'%(
            degraded_summary(degraded),' '.join('%s: %s'%item for item in degraded)))
    for name,message in degraded:
        if name in skipped_names:continue
        print('Degraded, copied as it is: %s: %s'%(name,message))
    try:
        destination=copy_destination_path(destination)
    except ValueError as error:
        raise SystemExit('backup-copy refused: '+str(error)) from None
    if path_is_within(destination,root):
        raise SystemExit('backup-copy refused: destination %s is inside the runtime %s; use an off-machine '
                         'location'%(destination,Path(root).resolve()))
    backups=root/'backups'
    destination.mkdir(parents=True,exist_ok=True)
    target_status=destination/BACKUP_STATUS_NAME
    if target_status.is_symlink():
        raise SystemExit('backup-copy refused: %s must not be a symlink'%target_status)
    staging=destination/('.backup-copy-staging-'+secrets.token_hex(8))
    if staging.exists():shutil.rmtree(staging)
    staging.mkdir()
    staged=[];journals=0;copied=[];copied_meta=[];staged_task_files={};staged_interviews={}
    try:
        # Stage every selected project first, each under its locks, so a copy error touches
        # nothing in the destination.
        for entry in to_copy:
            name=entry['name']
            # A project retired since the run is not part of the runtime any more: its
            # recorded entry is neither a gap (the gate) nor something to copy.
            if name in retired:continue
            native=backups/name
            sidecar=backups/(name+'.coordination.json')
            rooms_file=backups/(name+ROOMS_SUFFIX)
            rooms_last=backups/(name+ROOMS_LAST_COMPLETE_SUFFIX)
            standards_file=backups/(name+STANDARDS_SUFFIX)
            standards_last=backups/(name+STANDARDS_LAST_COMPLETE_SUFFIX)
            journal=journal_snapshot_path(root,name)
            if native.is_symlink() or sidecar.is_symlink() or rooms_file.is_symlink() \
                    or rooms_last.is_symlink() or standards_file.is_symlink() \
                    or standards_last.is_symlink() or journal.is_symlink():
                raise ValueError('Backup pair paths must not be symlinks')
            for rooms_path in (rooms_file,rooms_last):
                if rooms_path.exists() and not rooms_path.is_file():
                    raise ValueError('The rooms backup %s must be a regular file or absent'%rooms_path.name)
            for std_path in (standards_file,standards_last):
                if std_path.exists() and not std_path.is_file():
                    raise ValueError('The standards backup %s must be a regular file or absent'%std_path.name)
            project=root/'projects'/name
            # This project's backup lock is held for its whole staging; it is the same lock
            # ``backup_project`` takes, so no concurrent backup can rewrite the native
            # directory or the sidecar underneath us. The project's coordination lock is
            # taken only long enough to re-check the pair and copy the two small
            # coordination files - it is what keeps an endpoint keyed write from landing
            # between the sidecar and the journal snapshot that must belong to it - and the
            # long native ``copytree`` then runs AFTER it is released, so copying a large
            # database cannot pin the coordination lock and delay endpoint writes.
            # Lock ORDER is the same in both commands: ``backups/<name>.lock`` is acquired
            # first and the project coordination lock second. ``backup_project`` merely
            # OPENS the coordination lock file first (in its ``with`` header); its ``flock``
            # runs in the body, after ``backup_lock`` is already held. A single consistent
            # order means no deadlock is possible between a backup and a copy.
            staged_journal=None
            with backup_lock(root,name):
                with contextlib.ExitStack() as stack:
                    if project.is_dir():
                        handle=stack.enter_context((project/'.coordination.lock').open('a'))
                        fcntl.flock(handle,fcntl.LOCK_EX)
                    complete,reason=backup_pair_state(root,name)
                    if not complete:
                        raise RuntimeError('%s is no longer a complete pair on disk: %s'%(name,reason))
                    # The complete sidecar records the native directory as its generation
                    # finished. Copying on regardless would propagate a pair whose Dolt and
                    # journal disagree (a killed or interrupted run can leave the native
                    # directory partly rewritten); a sidecar that records no manifest is
                    # reported as unverifiable, never called clean.
                    sidecar_record=complete_sidecar(sidecar)
                    state,detail=native_backup_change(root,name,sidecar_record)
                    if state=='changed':
                        raise SystemExit('backup-copy refused: the native backup of %s no longer matches '
                                         'the manifest its complete sidecar records, so a copy would pair '
                                         'two generations: %s. Take a fresh complete backup of %s (or '
                                         'restore it) before copying.'%(name,detail,name))
                    if state=='unknown':
                        print('Note: the native backup under backups/%s could not be checked against its '
                              'complete sidecar, because %s; this copy cannot claim the directory is the '
                              'one that sidecar belongs to.'%(name,detail))
                    _atomic_copy(sidecar,staging/(name+'.coordination.json'))
                    # The separate rooms files belong to the same generation (review s1).
                    # They are staged under the same locks, so an off-machine restore no
                    # longer silently loses every room.
                    #
                    # They are not used by backup_pair_state (an older kit ignores them),
                    # but they are copied by name because a restore prefers the canonical
                    # file and falls back to the durable last-complete one.
                    staged_rooms=staged_rooms_last=None
                    if rooms_file.is_file():
                        staged_rooms=staging/(name+ROOMS_SUFFIX)
                        _atomic_copy(rooms_file,staged_rooms)
                    if rooms_last.is_file():
                        staged_rooms_last=staging/(name+ROOMS_LAST_COMPLETE_SUFFIX)
                        _atomic_copy(rooms_last,staged_rooms_last)
                    staged_interviews_file=staged_interviews_last=None
                    interviews_failed=isinstance(entry.get('interviews'),dict) and entry['interviews'].get('status')=='failed'
                    for suffix in (INTERVIEWS_SUFFIX,INTERVIEWS_LAST_COMPLETE_SUFFIX):
                        if suffix==INTERVIEWS_SUFFIX and interviews_failed:
                            continue
                        member=backups/(name+suffix)
                        if member.is_symlink() or (member.exists() and not member.is_file()):
                            raise ValueError('The interviews backup %s must be a regular file or absent'%member.name)
                        if member.is_file():
                            target=staging/member.name
                            _atomic_copy(member,target)
                            if suffix==INTERVIEWS_SUFFIX:
                                staged_interviews_file=target
                            else:
                                staged_interviews_last=target
                    staged_interviews[name]=(staged_interviews_file,staged_interviews_last,interviews_failed)
                    staged_standards=staged_standards_last=None
                    if standards_file.is_file():
                        staged_standards=staging/(name+STANDARDS_SUFFIX)
                        _atomic_copy(standards_file,staged_standards)
                    if standards_last.is_file():
                        staged_standards_last=staging/(name+STANDARDS_LAST_COMPLETE_SUFFIX)
                        _atomic_copy(standards_last,staged_standards_last)
                    if journal.is_file():
                        staged_journal=staging/journal.name
                        _atomic_copy(journal,staged_journal)
                        journals+=1
                shutil.copytree(native,staging/name)
                # kittrial-5bb.380: the task files' backup travels with the pair, under the same backup
                # lock (backup_task_files writes it under that lock).
                files=task_files_backup_path(root,name)
                if files.is_symlink():raise ValueError('The task-files backup %s must not be a symlink'%files)
                if files.is_dir():
                    shutil.copytree(files,staging/(name+'.task-files'))
                    staged_task_files[name]=staging/(name+'.task-files')
                # The long copytree runs with the project's backup lock held, so the kit
                # cannot rewrite the directory underneath it; a direct native writer bypasses
                # that lock, so re-check and refuse rather than move a mixed directory into
                # the destination.
                state,detail=native_backup_change(root,name,sidecar_record)
                if state=='changed':
                    raise SystemExit('backup-copy refused: the native backup of %s changed while it was '
                                     'being copied: %s. Nothing new was published under %s, and the '
                                     'completeness record already there was left unchanged.'%(
                                         name,detail,destination))
            staged.append((name,staging/name,staging/(name+'.coordination.json'),staged_journal,
                           backup_copy_generation(entry,read_regular_text(staging/(name+'.coordination.json'),raw=True),
                                                  read_regular_text(staged_rooms,raw=True) if staged_rooms is not None else None,
                                                  read_regular_text(staged_rooms_last,raw=True) if staged_rooms_last is not None else None,
                                                  read_regular_text(staged_standards,raw=True) if staged_standards is not None else None,
                                                  read_regular_text(staged_standards_last,raw=True) if staged_standards_last is not None else None,
                                                  read_regular_text(staged_interviews_file,raw=True) if staged_interviews_file is not None else None,
                                                  read_regular_text(staged_interviews_last,raw=True) if staged_interviews_last is not None else None),
                           staged_rooms,staged_rooms_last,staged_standards,staged_standards_last))
        # Every project staged: move each pair into place, replacing (not merging) the
        # destination, then publish the completeness record last.
        for name,native_staged,sidecar_staged,journal_staged,generation,rooms_staged,rooms_last_staged,std_staged,std_last_staged in staged:
            _replace_with(native_staged,destination/name)
            _replace_with(sidecar_staged,destination/(name+'.coordination.json'))
            if journal_staged is not None:
                _replace_with(journal_staged,destination/journal_staged.name)
            if rooms_staged is not None:
                _replace_with(rooms_staged,destination/(name+ROOMS_SUFFIX))
                print('Copied %s rooms: %s -> %s'%(name,backups/(name+ROOMS_SUFFIX),
                                                   destination/(name+ROOMS_SUFFIX)))
            if rooms_last_staged is not None:
                _replace_with(rooms_last_staged,destination/(name+ROOMS_LAST_COMPLETE_SUFFIX))
                print('Copied %s rooms last-complete: %s -> %s'%(
                    name,backups/(name+ROOMS_LAST_COMPLETE_SUFFIX),
                    destination/(name+ROOMS_LAST_COMPLETE_SUFFIX)))
            interviews_staged,interviews_last_staged,interviews_failed=staged_interviews[name]
            if interviews_staged is not None:
                _replace_with(interviews_staged,destination/(name+INTERVIEWS_SUFFIX))
                print('Copied %s interviews: %s -> %s'%(name,backups/(name+INTERVIEWS_SUFFIX),
                                                        destination/(name+INTERVIEWS_SUFFIX)))
            elif interviews_failed:
                stale_interviews=destination/(name+INTERVIEWS_SUFFIX)
                if stale_interviews.is_file() and not stale_interviews.is_symlink():
                    stale_interviews.unlink()
            if interviews_last_staged is not None:
                _replace_with(interviews_last_staged,destination/(name+INTERVIEWS_LAST_COMPLETE_SUFFIX))
                print('Copied %s interviews last-complete: %s -> %s'%(
                    name,backups/(name+INTERVIEWS_LAST_COMPLETE_SUFFIX),
                    destination/(name+INTERVIEWS_LAST_COMPLETE_SUFFIX)))
            if std_staged is not None:
                _replace_with(std_staged,destination/(name+STANDARDS_SUFFIX))
                print('Copied %s standards: %s -> %s'%(name,backups/(name+STANDARDS_SUFFIX),
                                                       destination/(name+STANDARDS_SUFFIX)))
            if std_last_staged is not None:
                _replace_with(std_last_staged,destination/(name+STANDARDS_LAST_COMPLETE_SUFFIX))
                print('Copied %s standards last-complete: %s -> %s'%(
                    name,backups/(name+STANDARDS_LAST_COMPLETE_SUFFIX),
                    destination/(name+STANDARDS_LAST_COMPLETE_SUFFIX)))
            copied.append(name)
            copied_meta.append({'name':name,'generation':generation})
            print('Copied %s: %s -> %s'%(name,backups/name,destination/name))
            print('Copied %s: %s -> %s'%(name,backups/(name+'.coordination.json'),
                                         destination/(name+'.coordination.json')))
            if journal_staged is not None:
                print('Copied %s journal snapshot: %s -> %s'%(
                    name,journal_snapshot_path(root,name),destination/journal_staged.name))
            if name in staged_task_files:
                _replace_with(staged_task_files[name],destination/(name+'.task-files'))
                print('Copied %s task files: %s -> %s'%(name,task_files_backup_path(root,name),
                                                        destination/(name+'.task-files')))
        # kittrial-5bb.331: the HTTP-state pair joins every copy that publishes the
        # completeness record - the off-machine copy is what survives the lost disk,
        # and the accounts and agents are exactly what it must not lose. Copied
        # through the same staging rename, mode 0600, and named per file.
        http_state_copied=[]
        for name in (HTTP_STATE_JSON,HTTP_STATE_RECORDS):
            source=backups/name
            if source.is_file():
                staged_file=staging/('.http-'+name)
                _atomic_copy(source,staged_file)
                os.chmod(str(staged_file),0o600)
                _replace_with(staged_file,destination/name)
                http_state_copied.append({'name':name,'bytes':source.stat().st_size})
                print('Copied the HTTP state: %s -> %s'%(source,destination/name))
        if not skipped:
            _atomic_copy(backups/BACKUP_STATUS_NAME,staging/BACKUP_STATUS_NAME)
            _replace_with(staging/BACKUP_STATUS_NAME,target_status)
            print('Copied the completeness record: %s -> %s'%(backups/BACKUP_STATUS_NAME,target_status))
        # kittrial-5bb.160 review 2: a partial run must not remove or rewrite the completeness
        # record already at the destination. It is the destination's only statement of when the
        # LAST FULL copy was made and that the skipped projects' copies, which this run rightly
        # leaves byte-identical, were complete then; deleting it would make the destination say
        # less than it knows, remove a file from a backup destination, and hide a failure to
        # remove it. The run's own outcome goes into the run record published beside it: the
        # time, each project copied with its generation, each project skipped with its reason,
        # and which completeness record the skipped projects' copies belong to. Every run writes
        # it, so it never describes a superseded run.
        try:
            run_record=backup_copy_run_record(backup_copy_full_record(target_status),copied_meta,
                                              [{'name':name,'reason':reason} for name,reason in skipped],
                                              all_or_nothing,generated_at)
            run_record['http_state']=http_state_copied
            validate_backup_copy_run(run_record)
            _atomic_write_bytes(staging/BACKUP_COPY_RUN_NAME,
                                (json.dumps(run_record,sort_keys=True,indent=2)+'\n').encode('utf-8'))
            _replace_with(staging/BACKUP_COPY_RUN_NAME,destination/BACKUP_COPY_RUN_NAME)
        except Exception as error:
            # Its own message: the copies (and, for a full run, the completeness record) are
            # already in place, and nothing that was there before was removed.
            raise SystemExit('backup-copy: the project copies are in place%s, but this run could not be '
                             'recorded beside the completeness record under %s: %s. No file that was already '
                             'at the destination was removed. Re-run after fixing the cause.'
                             %(' and the destination completeness record was left unchanged' if skipped
                               else ' and the completeness record was published',
                               destination,error))
        print('Recorded this run (partial: %s): %s -> %s'
              %('yes' if skipped else 'no',BACKUP_COPY_RUN_NAME,destination/BACKUP_COPY_RUN_NAME))
    except Exception as error:
        # A copy that did not finish must not leave a destination that looks complete, and it
        # must not remove anything already there either: the completeness record of the last
        # full copy and the previous run record stay as they are (kittrial-5bb.160 review 2).
        raise SystemExit('backup-copy failed: %s; nothing already under %s was removed, and no new completeness '
                         'record was published, so the destination still shows only the last full copy (if any). '
                         'Re-run after fixing the cause.'%(error,destination))
    finally:
        shutil.rmtree(staging,ignore_errors=True)
    if retired_entries(root):
        print('Retired projects (not initialized, not copied): %s'%', '.join(entry for _,entry in retired_entries(root)))
    if skipped:
        # The summary line and the exit code both say this was not a full copy, the skipped
        # projects' previous copies were not touched, and the completeness record already at
        # the destination was left exactly as it was; this run recorded itself in the run
        # record beside it (kittrial-5bb.160 review 2).
        for name,reason in skipped:
            print('backup-copy skipped %s: %s'%(name,reason),file=sys.stderr)
        total=len(copied)+len(skipped)
        print('Copied %d of %d project(s) and %d operation-journal snapshot(s) to %s; skipped %d (%s). '
              'This is a partial copy: the destination completeness record was left unchanged and this run '
              'was recorded in %s.'
              %(len(copied),total,journals,destination,len(skipped),', '.join(name for name,_ in skipped),
                BACKUP_COPY_RUN_NAME))
        raise SystemExit('backup-copy copied %d of %d project(s) and skipped %d (%s); each skipped project\'s '
                         'previous off-machine copy is unchanged, the completeness record already under %s was '
                         'left byte-identical, and this partial run is recorded in %s.'
                         %(len(copied),total,len(skipped),' '.join(name for name,_ in skipped),destination,
                           BACKUP_COPY_RUN_NAME))
    print('Copied %d complete project pair(s) and %d operation-journal snapshot(s) of %d initialized to %s.'
          %(len(copied),journals,len(initialized_projects(root)),destination))
    return copied

#: The runtime-level HTTP/web-service state, backed up with every run (kittrial-5bb.331).
#: The live files are the service's JSON state and, beside it, its SQLite records file
#: (users and password hashes, agents and credential hashes, memberships, sessions,
#: audit); the office default is <RUNTIME_ROOT>/http-state.json (office_service.py).
HTTP_STATE_JSON='http-state.json'
HTTP_STATE_RECORDS='http-state.json.records.sqlite3'

def resolve_http_state_path(root, named=None, *, strict=False):
    """(path, where-from) of the runtime's live HTTP state file, or (None, None).

    In order: an explicit --http-state PATH; an optional ``http_state`` path in
    deployment.private.json (the office config is operator-private and has no fixed
    home, so the deployment records the same path for the backup); the office default
    ``<root>/http-state.json`` when that file exists. A runtime with none of these has
    no web state to back up (kittrial-5bb.331). Authorization callers use
    strict mode so a damaged configuration is distinct from an absent one.
    """
    if named is not None:
        if not isinstance(named,str) or not named.strip():
            raise ValueError('--http-state must be a path to the live HTTP state file')
        return Path(named),'flag'
    try:
        value=config(root).get('http_state')
    except FileNotFoundError:
        if strict and (root/'deployment.private.json').is_symlink():
            raise
        value=None
    except (ValueError,OSError):
        if strict:
            raise
        value=None
    if isinstance(value,str) and value.strip():
        return Path(value),'deployment'
    if strict and value is not None:
        raise ConfigurationUnreadable('The deployment http_state must be a nonempty path')
    default=root/HTTP_STATE_JSON
    if default.is_file():
        return default,'default'
    return None,None

def decision_web_state(root,named):
    """The web state an attestation is judged against (kittrial-5bb.454 r2), or None where the deployment has none, and
    then no person's attestation counts. A file the operator named has to be there."""
    from http_authority import read_state
    path,_=resolve_http_state_path(root,named)
    if path is None:return None
    if named is not None:
        if path.is_symlink() or not path.is_file():raise ValueError('Use the existing web service state document')
        return read_state(path)
    try:return read_state(path)
    except Exception:return None

def copy_sqlite_consistently(source, destination):
    """Copy a SQLite database consistently while others may use it; None or the reason.

    The sqlite3 CLI's ``.backup`` first (independent of the Python version), then
    ``sqlite3.Connection.backup`` (Python 3.7+; the office server runs 3.6). A host
    with neither answers a reason instead of taking a torn file silently
    (kittrial-5bb.331).
    """
    import shutil
    cli=shutil.which('sqlite3')
    if cli is not None:
        try:
            done=subprocess.run([cli,str(source),'.backup '+str(destination)],
                                capture_output=True,text=True,timeout=120)
        except (OSError,subprocess.SubprocessError) as error:
            return 'the sqlite3 CLI could not run: %s'%str(error)[:120]
        if done.returncode==0 and destination.is_file():
            return None
        return 'the sqlite3 CLI could not copy the records file: %s'%((done.stderr or done.stdout or '').strip()[:120])
    import sqlite3
    if hasattr(sqlite3.Connection,'backup'):
        # kittrial-5bb.331 review item 'windows-sqlite-handle': EVERY connection is
        # closed in finally - an open handle keeps the file locked on Windows, long
        # after this function returns, failing the caller's clean-up with WinError 32.
        holder=sqlite3.connect(str(source))
        try:
            target=sqlite3.connect(str(destination))
            try:
                holder.backup(target)
            finally:
                target.close()
        except sqlite3.Error as error:
            return 'the consistent SQLite copy failed: %s'%str(error)[:120]
        finally:
            holder.close()
        return None
    return ('no consistent SQLite copy is available on this host: no sqlite3 CLI and this '
            'Python lacks Connection.backup (the office server runs Python 3.6)')

def http_state_missing_entry(root,source,origin):
    """The ``degraded`` entry for a configured HTTP state path that is not a regular file."""
    where={'flag':'named with --http-state','deployment':'named by http_state in deployment.private.json'}.get(
        origin,'configured')
    what='is missing' if not os.path.lexists(str(source)) else 'is not a regular file'
    stale=root/'backups'/HTTP_STATE_JSON
    try:
        when=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(stale.stat().st_mtime)) if stale.is_file() else None
    except OSError:
        when=None
    if when is None:
        tail='there is no earlier copy of the HTTP state in backups/ either, so nothing of the accounts and agents is backed up'
    else:
        tail=('backups/%s is the copy from %s (its file time) and was NOT refreshed by this run: it is stale, and '
              'restore-new --restore-http-state would bring that older state back'%(HTTP_STATE_JSON,when))
    return {'status':'degraded','path':str(source),'origin':origin,
            'reason':'the HTTP state file %s (%s) %s; %s. Fix the path or restore the file, then run backup again'
                     %(source,where,what,tail)}

def backup_http_state(root, named=None):
    """The runtime's HTTP state into backups/, mode 0600; the status entry for the report.

    The JSON is copied as written; the records file through the consistent copy. Both
    are written to a temporary name and renamed, so a reader never sees a half copy.
    ``absent`` means the runtime has no web state to back up - not an error
    (kittrial-5bb.331).
    """
    backups=root/'backups'
    backups.mkdir(exist_ok=True)
    source,origin=resolve_http_state_path(root,named)
    if source is None:
        return {'status':'absent'}
    entry={'status':'absent','path':str(source)}
    if not source.is_file():
        # kittrial-5bb.500 F2: only the office default can be absent, and resolve_http_state_path
        # returns that one only when the file exists. A path the operator NAMED (--http-state, or
        # http_state in deployment.private.json) that is not a regular file is a moved file or a
        # typo: the run is degraded, so it is INCOMPLETE and exits non-zero, and the reason says
        # that the copy already in backups/ is stale instead of leaving it there unremarked.
        return http_state_missing_entry(root,source,origin)
    if source.is_symlink():
        raise ValueError('The HTTP state file %s must not be a symlink'%source)
    import shutil
    import tempfile
    json_target=backups/HTTP_STATE_JSON
    handle,temp=tempfile.mkstemp(dir=str(backups),prefix='.http-state-')
    os.close(handle)
    os.unlink(temp)
    try:
        shutil.copyfile(str(source),temp)
        os.chmod(temp,0o600)
        os.replace(temp,str(json_target))
    finally:
        if os.path.exists(temp):os.unlink(temp)
    files=[{'name':HTTP_STATE_JSON,'bytes':json_target.stat().st_size}]
    records=Path(str(source)+'.records.sqlite3')
    if origin in ('flag','deployment') and not records.is_file():
        # kittrial-5bb.500 r2 (review R5): the pair is what the docs promise. A named state with no records
        # file beside it is degraded, and the records copy already in backups/ is from an earlier run.
        stale=backups/HTTP_STATE_RECORDS
        entry.update(status='degraded',files=files,origin=origin,
                     reason=('the HTTP state %s has no records file beside it (%s is missing), so only the JSON half '
                             'was copied%s'%(source,records,
                              ('; backups/%s is from an earlier run (%s) and was NOT refreshed'
                               %(HTTP_STATE_RECORDS,_utc_text(stale.stat().st_mtime))) if stale.is_file() else '')))
        return entry
    if records.is_file():
        if records.is_symlink():
            raise ValueError('The HTTP state records file %s must not be a symlink'%records)
        records_target=backups/HTTP_STATE_RECORDS
        handle,temp=tempfile.mkstemp(dir=str(backups),prefix='.http-state-records-')
        os.close(handle)
        os.unlink(temp)
        try:
            reason=copy_sqlite_consistently(records,Path(temp))
            if reason is None:
                os.chmod(temp,0o600)
                os.replace(temp,str(records_target))
                files.append({'name':HTTP_STATE_RECORDS,'bytes':records_target.stat().st_size})
            else:
                entry.update(status='degraded',reason=reason,files=files)
                return entry
        finally:
            if os.path.exists(temp):os.unlink(temp)
    entry.update(status='complete',files=files,origin=origin)
    return entry

#: --credentials values of ``restore-new --restore-http-state`` (kittrial-5bb.500 F1).
HTTP_CREDENTIALS_CHOICES=('keep','revoke')

def _age_text(seconds):
    seconds=max(0,int(seconds))
    hours,minutes=divmod(seconds//60,60)
    return '%d h %02d min'%(hours,minutes)

def _utc_text(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(epoch))

def http_state_backup_time(root):
    """``(epoch, how, disagreement)`` for the HTTP state pair in ``backups/`` (kittrial-5bb.500 F1).

    The OLDER of the pair's file time and ``backup-status.json``'s ``generated_at`` (when that file is
    there and readable): a copy that did not keep its timestamps looks younger than it is, and a
    backup that looks newer than it is misleads in the unsafe direction. ``how`` says which one is
    printed; ``disagreement`` is None, or the sentence to print when they differ by more than a minute."""
    import calendar
    source_json=root/'backups'/HTTP_STATE_JSON
    mtime=source_json.stat().st_mtime
    generated=None
    try:
        stamp=read_backup_status(root).get('generated_at')
        if utc_timestamp(stamp):generated=calendar.timegm(time.strptime(stamp,'%Y-%m-%dT%H:%M:%SZ'))
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        generated=None
    if generated is None:
        return mtime,'the file time of backups/%s'%HTTP_STATE_JSON,None
    older,how=((generated,'generated_at in backups/%s'%BACKUP_STATUS_NAME) if generated<=mtime
               else (mtime,'the file time of backups/%s'%HTTP_STATE_JSON))
    disagreement=None
    if abs(mtime-generated)>60:
        disagreement=('The two times differ by %s: backups/%s was last written %s and backups/%s says its run '
                      'started %s. A long run, or a copy that did not keep file times, explains it; the older one '
                      'is the one used above.'%(_age_text(abs(mtime-generated)),HTTP_STATE_JSON,_utc_text(mtime),
                                                BACKUP_STATUS_NAME,_utc_text(generated)))
    return older,how,disagreement

def prepare_http_state_restore(root,credentials):
    """Read and check the backed-up state document; the parsed document. Raises ValueError, changes nothing.

    ``restore-new`` calls this BEFORE it creates anything, so a missing or unusable pair refuses the
    restore with no destination project and no half restore (kittrial-5bb.500 F1)."""
    if credentials not in HTTP_CREDENTIALS_CHOICES:
        raise ValueError('--restore-http-state needs --credentials keep or --credentials revoke')
    source_json=root/'backups'/HTTP_STATE_JSON
    if not source_json.is_file():
        raise ValueError('This backup set has no HTTP state pair to restore (no %s in %s); '
                         'nothing was changed'%(HTTP_STATE_JSON,root/'backups'))
    try:
        document=record_json.loads(read_regular_text(source_json))
    except ValueError as error:
        raise ValueError('The HTTP state in %s cannot be restored: it is not valid JSON (%s); nothing was changed'
                         %(source_json,str(error)[:120])) from None
    from http_auth import SCHEMA_VERSION
    if not isinstance(document,dict) or document.get('schema_version')!=SCHEMA_VERSION:
        raise ValueError('The HTTP state in %s cannot be restored: it is not a web service state document of '
                         'schema %s; nothing was changed'%(source_json,SCHEMA_VERSION))
    for key in ('sessions','credentials','reset_tokens','fenced_credentials'):
        value=document.get(key,{})
        if not isinstance(value,dict) or not all(isinstance(item,dict) for item in value.values()):
            raise ValueError('The HTTP state in %s cannot be restored: its %s are not a map of records; '
                             'nothing was changed'%(source_json,key))
    # kittrial-5bb.607 condition 1: the fenced token index is checked as the credentials are.
    tokens=document.get('fenced_credential_tokens',{})
    if not isinstance(tokens,dict) or not all(isinstance(k,str) and isinstance(v,str) for k,v in tokens.items()):
        raise ValueError('The HTTP state in %s cannot be restored: its fenced_credential_tokens are not a map of '
                         'token digests to credential ids; nothing was changed'%source_json)
    fenced_restore_fault=restore_fenced_fault(document)
    if fenced_restore_fault:
        raise ValueError('The HTTP state in %s cannot be restored: %s; nothing was changed'
                         %(source_json,fenced_restore_fault))
    import interview_links
    interview_links.validate_maintenance(document)
    return document

def restore_fenced_fault(document):
    """Why the fenced partition of a backed-up state document cannot be restored, or None (kittrial-5bb.607 r2,
    item 6 and condition 3). The same merge the service's load runs, on a copy, then the partition's own rules:
    each side holds only its own kind of credential, and a fenced credential is an agent's."""
    import copy
    from http_authority import is_fenced,merge_fenced
    trial=copy.deepcopy(document)
    trial.setdefault('credentials',{});trial.setdefault('credential_tokens',{})
    if not isinstance(trial['credential_tokens'],dict):
        return 'its credential_tokens are not a map of token digests to credential ids'
    try:
        merge_fenced(trial)
    except ValueError as error:
        return str(error).rstrip('.').replace('; nothing was loaded','')
    fenced=document.get('fenced_credentials') or {}
    for key,record in (document.get('credentials') or {}).items():
        if is_fenced(record):
            return 'credential %s carries a fenced scope but is not under fenced_credentials'%ascii(key)[:80]
    for key,record in fenced.items():
        if not is_fenced(record):
            return 'credential %s is under fenced_credentials but carries no fenced scope'%ascii(key)[:80]
        if not record.get('agent_id'):
            return 'fenced credential %s belongs to no agent; a fenced credential is an agent\'s alone'%ascii(key)[:80]
    for digest,key in (document.get('fenced_credential_tokens') or {}).items():
        if key not in fenced:
            return 'a fenced credential token names no fenced credential'
    return None

def restore_http_state(root, named=None, credentials='keep', now=None):
    """Restore the backed-up HTTP state pair to the live path; the text to print.

    kittrial-5bb.500 r2 (review R6): the whole of it runs under the termination guard, so a SIGTERM
    during the write is an exception: the temporaries are removed and the caller reports it."""
    with signal_termination_guard():
        return _restore_http_state(root,named,credentials,now)

def _restore_http_state(root, named=None, credentials='keep', now=None):
    """The work of ``restore_http_state``, which see.

    The ONLY caller is ``restore-new --restore-http-state`` (kittrial-5bb.331). The accounts, agents
    and memberships come back with their password and credential hashes. kittrial-5bb.500 F1: the
    sessions in the restored document are really revoked (it used to claim so and revoke nothing, so
    a signed-out token and a revoked credential were accepted again), and ``credentials`` says what
    happens to the worker and agent credentials in it: ``keep`` leaves them as the backup had them
    (one revoked since then is live again), ``revoke`` revokes every one. Unused password-reset
    values are revoked too: one redeemed since the backup would otherwise be live again. The
    document is edited in memory and written once, atomically, mode 0600; the service loads it as
    any state document (there is no integrity value or generation beside it to update). The caller
    holds the office lock, so no service is writing the file.

    ``credentials`` defaults to ``keep`` for the DIRECT callers that restore a pair in a fixture
    (test_agent_self_check, test_coordinator_notes, test_handover_note); the command line has no
    default and refuses to run without a choice (``restore-new``'s own check, before anything is made).
    """
    import interview_links
    backups=root/'backups'
    document=prepare_http_state_restore(root,credentials)
    when,how,disagreement=http_state_backup_time(root)
    now=time.time() if now is None else now
    sessions=document.get('sessions',{})
    for record in sessions.values():record['revoked']=True
    resets=document.get('reset_tokens',{})
    unused=[record for record in resets.values() if not record.get('used')]
    for record in resets.values():record['used']=True
    # kittrial-5bb.578: a pending invite link in the backup is withdrawn too, for the same reason: one
    # redeemed since the backup would otherwise create its account a second time.
    pending_invites=document.get('invites',{})
    for record in (pending_invites.values() if isinstance(pending_invites,dict) else ()):
        if isinstance(record,dict) and not record.get('used_at') and not record.get('revoked_at'):
            record['revoked_at']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(now))
            record['revoked_by']='(restore)'
    stored=document.get('credentials',{})
    revoked_before=sum(1 for record in stored.values() if record.get('revoked'))
    if credentials=='revoke':
        for record in stored.values():record['revoked']=True
        # kittrial-5bb.607 condition 1: the fenced credentials too, which an older kit's restore cannot see.
        for record in (document.get('fenced_credentials') or {}).values():record['revoked']=True
    interviews=interview_links.revoke_unfinished(document,now=now,revoke_credentials=credentials=='revoke')
    live,origin=resolve_http_state_path(root,named)
    if live is None:
        # The disaster this restores from is exactly the live file being GONE, so the
        # office default is the target even when nothing exists there yet: the service
        # will look for it there (kittrial-5bb.331).
        live=root/HTTP_STATE_JSON
    live.parent.mkdir(parents=True,exist_ok=True)
    import shutil
    import tempfile
    records=backups/HTTP_STATE_RECORDS
    records_live=Path(str(live)+'.records.sqlite3')
    # kittrial-5bb.500 r2 (review R3, R4): what the live state holds that the restore changes, by name,
    # read BEFORE anything is written; the backup's values stand and the operator is told.
    changes=http_state_changes(live,document)
    # r3 (review N3): a backup set the run record calls degraded is still restored (a host-loss
    # restore may have only this set), but its reason is said first and it is not called a pair.
    degraded=http_state_recorded_degraded(root)
    # The live pair is kept: copied aside, mode 0600, before it is replaced.
    aside=keep_live_http_state(live,records_live)
    try:
        return _write_restored_http_state(root,live,records,records_live,document,aside,changes,degraded,
                                          when,how,disagreement,now,sessions,stored,revoked_before,unused,credentials,
                                          interviews)
    except BaseException as error:
        # The notice of restore-new names the copies kept and what was written (r3, review N4, N5).
        error.http_state_kept=aside
        raise

def http_state_recorded_degraded(root):
    """The reason backups/backup-status.json gives when its run recorded the HTTP state degraded, else None."""
    try:
        entry=read_backup_status(root).get('http_state')
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return None
    if isinstance(entry,dict) and entry.get('status')=='degraded':
        return str(entry.get('reason') or 'no reason recorded')
    return None

def _write_restored_http_state(root,live,records,records_live,document,aside,changes,degraded,
                               when,how,disagreement,now,sessions,stored,revoked_before,unused,credentials,interviews):
    import shutil
    import tempfile
    from http_auth import write_state_bytes
    from http_authority import writer_entry,writer_trusted_entry
    data=(json.dumps(document,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    # kittrial-5bb.607 r2: the same writer as the service's Store (http_auth.write_state_bytes): exact bytes (no
    # newline translation), the pending record (the live file's entry, only when the record already trusted it,
    # and the restored one) before the replace, and the restored file's identity alone after it.
    trusted=None
    try:
        seen=[]
        current=read_regular_text(live,raw=True,validate=seen.append)
        if seen:trusted=writer_trusted_entry(live,writer_entry(current,seen[0]))
    except (OSError,ValueError):
        trusted=None
    def replace(temporary):
        os.chmod(str(temporary),0o600)
        # Review R1: a plain http_service started while the project restored (it takes no lock) is
        # looked for again here, immediately before the replace, while the office lock is still held.
        refuse_running_http_service(root,live,tail='The live HTTP state was not changed.',again='')
        os.replace(str(temporary),str(live))
    write_state_bytes(live,data,trusted,bool(document.get('fenced_credentials')),replace=replace)
    restored=[HTTP_STATE_JSON]
    if records.is_file():
        handle,temp=tempfile.mkstemp(dir=str(live.parent),prefix='.http-state-records-restore-')
        os.close(handle);os.unlink(temp)
        try:
            shutil.copyfile(str(records),temp)
            os.chmod(temp,0o600)
            os.replace(temp,str(records_live))
            restored.append(HTTP_STATE_RECORDS)
        except BaseException as error:
            # r3 (review N4): a stop between the halves leaves the JSON restored and the records file as it was.
            error.http_state_json_restored=str(live)
            raise
        finally:
            if os.path.exists(temp):os.unlink(temp)
        records_note=''
    else:
        records_note=(' The records file was not in this backup set; '+
                      ('the live records file %s was left as it was.'%records_live if records_live.exists()
                       else 'there is no live records file (%s does not exist), so none was written.'%records_live))
    stamp=_utc_text(when)
    if degraded:
        what='files from a backup set recorded DEGRADED'
    else:
        what='pair' if len(restored)==2 else 'JSON half only'
    lines=(['WARNING: the backup run that made this set recorded the HTTP state DEGRADED: %s. It was restored as it '
            'is; check it before relying on it.'%degraded] if degraded else [])
    lines+=['Restored the HTTP state %s (%s) to %s (mode 0600).%s'
            %(what,', '.join(restored),live,records_note),
            'The HTTP state in this backup is from %s UTC (%s old; %s).'%(stamp,_age_text(now-when),how)]
    if disagreement:lines.append(disagreement)
    lines.append('Every session in it was revoked (%d): users and agents must sign in again.'%len(sessions))
    if credentials=='revoke':
        lines.append('Every worker and agent credential in it was revoked (%d); issue new ones.'%len(stored))
        if document.get('fenced_credentials'):
            lines.append('Every fenced credential in it was revoked too (%d).'%len(document['fenced_credentials']))
    else:
        lines.append('Worker and agent credentials revoked since %s UTC are live again (%d of the %d in it were '
                     'revoked in the backup and stay revoked); credentials issued after that time are not in it.'
                     %(stamp,revoked_before,len(stored)))
        fenced=document.get('fenced_credentials') or {}
        if fenced:
            # kittrial-5bb.607 r2 (Neon NOTE-1c): the fenced ones are counted on their own line.
            lines.append('Fenced credentials in it: %d (%d revoked in the backup and stay revoked); this kit wrote '
                         'the restored file, so they are not suspended.'
                         %(len(fenced),sum(1 for record in fenced.values() if record.get('revoked'))))
    if unused:lines.append('Unused password-reset values in it were revoked (%d).'%len(unused))
    if interviews['links']:
        lines.append('Unfinished interview links revoked: %s.'%', '.join(interviews['links']))
    if interviews['credentials']:
        lines.append('Fenced credentials revoked: %s.'%', '.join(interviews['credentials']))
    if interviews.get('quarantined'):
        lines.append('Unreadable interview link records quarantined: %s.'%', '.join(
            '%s (%s)'%(item.get('id') or item['key'][:12],item['reason']) for item in interviews['quarantined']))
    lines.append('Passwords changed since %s UTC are back to their values at that time.'%stamp)
    lines.extend(changes)
    if aside:
        lines.append('The live HTTP state it replaced was kept as %s (mode 0600). These copies hold password and '
                     'credential hashes: delete them once the restore is verified.'%', '.join(map(str,aside)))
    return '\n'.join(lines)

def interview_link_maintenance(root,named,action,*,reason=None,now=None):
    """Perform an interview state migration under the stopped office's lock."""
    import interview_links
    from http_auth import SCHEMA_VERSION
    if action=='revoke-unfinished' and reason!='upgrade after rollback':
        raise ValueError('revoke-unfinished requires --reason "upgrade after rollback"')
    if action not in ('prepare-downgrade','revoke-unfinished') or (action=='prepare-downgrade' and reason is not None):
        raise ValueError('Choose prepare-downgrade or revoke-unfinished with its rollback reason')
    command='interview-links '+action
    with signal_termination_guard():
        lock=office_service_lock(root,command=command)
        try:
            live,_origin=resolve_http_state_path(root,named,strict=True)
            if live is None or not live.is_file() or live.is_symlink():
                raise ValueError('An existing regular HTTP state file is required. Nothing was changed.')
            refuse_running_http_service(root,live,again='',command=command)
            document=record_json.loads(read_regular_text(live))
            if not isinstance(document,dict) or document.get('schema_version')!=SCHEMA_VERSION:
                raise ValueError('The file is not a supported HTTP state document. Nothing was changed.')
            if action=='prepare-downgrade':
                result=interview_links.prepare_downgrade(document,now=time.time() if now is None else now)
            else:
                result=interview_links.revoke_unfinished(document,now=time.time() if now is None else now,
                                                          reason=interview_links.ROLLBACK)
            if any(result.values()):
                refuse_running_http_service(root,live,again='',command=command)
                atomic_private_write(live,json.dumps(document,ensure_ascii=False,indent=2)+'\n')
            return result
        finally:
            os.close(lock)

def http_state_changes(live,document):
    """Sentences naming what the restore changes in the live state (kittrial-5bb.500 r2, review R3, R4).

    Accounts and agents disabled in the live state but enabled in the backup come back ENABLED;
    those created since the backup are not in it. Nothing is merged: the backup's values stand."""
    if not live.is_file():
        records_live=Path(str(live)+'.records.sqlite3')
        return ['There was no live HTTP state JSON at %s, so no account or agent in it was replaced.%s'
                %(live,(' The live records file %s WAS there and is replaced (a copy is kept, below).'%records_live)
                       if records_live.is_file() else '')]
    try:
        # kittrial-5bb.607 r2 (condition 5): the same read-only loader as the service and the endpoint.
        from http_authority import load_state_document
        current,_info=load_state_document(live)
    except (OSError,ValueError,RecursionError) as error:
        return ['The live HTTP state at %s could not be read to compare with the backup (%s): what it held that '
                'the backup does not is not listed here; the copy kept beside it holds it.'%(live,str(error)[:120])]
    def table(doc,key):
        value=doc.get(key)
        return value if isinstance(value,dict) else {}
    def label(record,key):
        return str(record.get(key) or record.get('id') or '?') if isinstance(record,dict) else '?'
    out=[]
    users_now,users_then=table(current,'users'),table(document,'users')
    agents_now,agents_then=table(current,'agents'),table(document,'agents')
    def is_on(record,flag,on_when):
        return isinstance(record,dict) and bool(record.get(flag))==on_when
    disabled=sorted(label(users_now[k],'username') for k in users_now
                    if k in users_then and is_on(users_now[k],'disabled',True) and is_on(users_then[k],'disabled',False))
    agents_off=sorted(label(agents_now[k],'name') for k in agents_now
                      if k in agents_then and is_on(agents_now[k],'enabled',False) and is_on(agents_then[k],'enabled',True))
    new_users=sorted(label(users_now[k],'username') for k in users_now if k not in users_then)
    new_agents=sorted(label(agents_now[k],'name') for k in agents_now if k not in agents_then)
    if disabled:
        out.append('Accounts disabled since the backup are ENABLED again by this restore (%d): %s. Disable them again '
                   'if they should stay disabled.'%(len(disabled),', '.join(disabled)))
    if agents_off:
        out.append('Agents disabled since the backup are ENABLED again by this restore (%d): %s. Disable them again '
                   'if they should stay disabled.'%(len(agents_off),', '.join(agents_off)))
    if new_users:
        out.append('Accounts created since the backup are not in the restored state and are gone from it (%d): %s.'
                   %(len(new_users),', '.join(new_users)))
    if new_agents:
        out.append('Agents created since the backup are not in the restored state and are gone from it (%d): %s.'
                   %(len(new_agents),', '.join(new_agents)))
    if not out:
        out.append('No account or agent was disabled or created in the live state since the backup.')
    return out

def keep_live_http_state(live,records_live):
    """Copy the live pair aside as ``<state>.before-restore-<UTC stamp>`` (and its records file), mode 0600.

    kittrial-5bb.500 r2 (review R4): the restore never overwrites the live state without a copy. Each
    file goes to a temporary name and is renamed, so a stop leaves no half copy. The paths kept."""
    import shutil
    import tempfile
    if not live.is_file() and not records_live.is_file():
        return []
    stamp=time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())
    target=Path('%s.before-restore-%s'%(live,stamp))
    number=1
    while os.path.lexists(str(target)) or os.path.lexists(str(target)+'.records.sqlite3'):
        number+=1                                   # two restores in one second: never over an earlier copy
        target=Path('%s.before-restore-%s-%d'%(live,stamp,number))
    kept=[]
    # r3 (review N2): the records file is kept whenever it is a file, the JSON beside it or not.
    pairs=[(live,target)] if live.is_file() else []
    if records_live.is_file():
        pairs.append((records_live,Path(str(target)+'.records.sqlite3')))
    for source,destination in pairs:
        handle,temp=tempfile.mkstemp(dir=str(destination.parent),prefix='.http-state-aside-')
        os.close(handle)
        try:
            if source==records_live:
                # The service is stopped here (the office lock is held and no http_service process was
                # found), so where no consistent SQLite copy is available (Python 3.6 with no sqlite3 CLI)
                # a plain copy of the closed file is one: nothing is writing it.
                if copy_sqlite_consistently(source,Path(temp)) is not None:
                    shutil.copyfile(str(source),temp)
            else:
                shutil.copyfile(str(source),temp)
            os.chmod(temp,0o600)
            os.replace(temp,str(destination))
            kept.append(destination)
        finally:
            if os.path.exists(temp):os.unlink(temp)
    return kept

def office_service_lock(root, *, command='--restore-http-state', again=None):
    # ``again`` (kittrial-5bb.607): the way out a caller names; main's messages for another command need none.
    """The office lock ``<root>/office-service.lock``, held exclusively and without waiting; the fd.

    The same file and the same flock the supervisor (``office_service.py run``) holds for its whole life
    and ``http_service.py --bootstrap-user`` tests. Raises ValueError, naming the way out, when a
    supervisor holds it, or when the host has no ``fcntl`` (a POSIX deployment: skipping the guard
    would reintroduce the loss it exists for). admin.py does not import http_service for it."""
    try:
        import fcntl
    except ImportError:
        if command != '--restore-http-state':
            raise ValueError(command + ' needs the POSIX runtime lock. Nothing was changed.') from None
        raise ValueError('--restore-http-state needs the runtime lock to know no web service is running, and '
                         'this host has no fcntl; run restore-new on the POSIX host that runs the service. '
                         'Nothing was changed.') from None
    fd=os.open(str(root/'office-service.lock'),os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        if command != '--restore-http-state' and again is not None:
            # kittrial-5bb.607 r6: a caller that names its way out (fenced-credentials) keeps r4's whole instruction.
            raise ValueError('Refusing %s: a web service is running for this runtime (it holds %s). '
                             'Stop the service first, then %s: a running service keeps the state in '
                             'memory and writes it back over the file, so the change would be silently undone. '
                             'Nothing was changed.' % (command, root / 'office-service.lock', again)) from None
        if command != '--restore-http-state':
            raise ValueError('Refusing %s: the runtime lock is held. Stop the service first. Nothing was changed.'
                             % command) from None
        raise ValueError('Refusing --restore-http-state: a web service is running for this runtime (it holds %s). '
                         'Stop the service first, then run restore-new again: a running service keeps the state in '
                         'memory and writes it back over the restored file, so the restore would be silently undone. '
                         'Nothing was changed.'%(root/'office-service.lock')) from None
    return fd

#: What ``http_service_processes`` looks for in a process's arguments: the script, or the module of ``-m``.
HTTP_SERVICE_NAMES=('http_service.py','http_service')

FENCED_CREDENTIAL_ACTIONS=('confirm','revoke')

def fenced_credentials(path,action):
    """Decide the suspended fenced credentials of the state file at ``path`` (kittrial-5bb.607 condition 2).

    The web service suspends every fenced credential when it loads a state file it did not write (an older kit's
    restore or save). ``confirm`` lifts the suspension; ``revoke`` revokes them. Run with the service stopped: a
    running service would write its own copy back. Returns the text to print."""
    if action not in FENCED_CREDENTIAL_ACTIONS:
        raise ValueError('fenced-credentials takes confirm or revoke')
    from http_auth import Store,is_fenced,now_iso
    store=Store(path)
    with store.lock:
        held=[record for record in store.state['credentials'].values() if is_fenced(record) and record.get('suspended')]
        # kittrial-5bb.607 r2 (item 7): nothing suspended, nothing written; otherwise one audit event per action.
        if not held:
            return 'No fenced credential is suspended in %s; nothing was changed.'%path
        for record in held:
            record.pop('suspended',None)
            if action=='revoke':record['revoked']=True
        ids=sorted(str(record.get('id')) for record in held)
        store.state['audit'].append({'time':now_iso(store.clock()),'request_id':None,'user_id':None,'actor':'admin.py',
                                     'credential_id':None,'project_id':None,'action':'credential.fenced_'+action,
                                     'outcome':'committed','reason':('%d: %s'%(len(ids),', '.join(ids[:10])+
                                                                            (' ...' if len(ids)>10 else '')))[:200]})
        store.save()
    return '%d fenced credential(s) %s in %s.'%(len(held),'confirmed: they work again' if action=='confirm'
                                                else 'revoked: issue new ones',path)

def refuse_running_http_service(root, live, tail='Nothing was changed.', again=', then run restore-new again',
                                *, command='--restore-http-state'):
    """Raise the refusal of ``--restore-http-state`` when an http_service process serves ``live``."""
    pids=http_service_processes(root,live)
    if pids:
        if command != '--restore-http-state':
            raise ValueError('Refusing %s: an HTTP service is running. Stop the service first%s. %s'
                             % (command, again, tail))
        raise ValueError('Refusing --restore-http-state: an http_service.py process (pid %s) is serving this '
                         'runtime\'s HTTP state. Stop the service first%s: a running '
                         'service keeps the state in memory and writes it back over the restored file, so the '
                         'restore would be silently undone. %s'%(', '.join(map(str,pids)),again,tail))

def http_service_processes(root,live):
    """Pids of other ``http_service.py`` processes serving this runtime's HTTP state (Linux ``/proc``).

    A plain ``http_service.py`` holds NO office lock - only ``office_service.py run`` does - yet
    it keeps the state in memory and writes it back (kittrial-5bb.500 F3). A process counts when its
    ``--state`` is the live state file or its ``--root`` is this runtime. Empty where ``/proc`` is
    not there: the lock above is then the only check."""
    found=[]
    try:
        entries=[name for name in os.listdir('/proc') if name.isdigit()]
    except OSError:
        return found
    def same(left,right,cwd):
        try:
            return os.path.realpath(os.path.join(cwd,left))==os.path.realpath(str(right))
        except (OSError,ValueError):
            return False
    for entry in entries:
        if int(entry)==os.getpid():continue
        try:
            with open('/proc/%s/cmdline'%entry,'rb') as stream:arguments=stream.read().decode('utf-8','replace').split('\0')
        except OSError:
            continue
        # kittrial-5bb.500 r2 (review R2): anywhere in the argument list, and the module form too, so
        # ``python3 -m http_service`` and a script behind interpreter options are seen. A renamed or
        # symlinked copy of the script is not (docs/OPERATIONS.md says so).
        if not any(os.path.basename(item) in HTTP_SERVICE_NAMES for item in arguments):continue
        try:cwd=os.readlink('/proc/%s/cwd'%entry)
        except OSError:cwd='/'
        values={}
        for position,item in enumerate(arguments):
            for flag in ('--state','--root'):
                if item==flag and position+1<len(arguments):values[flag]=arguments[position+1]
                elif item.startswith(flag+'='):values[flag]=item[len(flag)+1:]
        if ('--state' in values and same(values['--state'],live,cwd)) or ('--root' in values and same(values['--root'],root,cwd)):
            found.append(int(entry))
    return found

@contextmanager
def http_restore_hold(root,args):
    """What ``restore-new --restore-http-state`` holds from before anything is created to its end.

    kittrial-5bb.500 F3: the office lock (``office_service_lock``) AND a check for a plain
    ``http_service.py`` serving this state, which holds no lock. Nothing without the flag."""
    if not getattr(args,'restore_http_state',False):
        yield
        return
    fd=office_service_lock(root)
    try:
        live,_=resolve_http_state_path(root)
        refuse_running_http_service(root,live if live is not None else root/HTTP_STATE_JSON)
        yield
    finally:
        import fcntl
        try:fcntl.flock(fd,fcntl.LOCK_UN)
        finally:os.close(fd)


def _agent_credential_bulk_plan(service, moment, raw, days):
    """Group eligible keys by agent and select only an unambiguous raw issuance winner."""
    from http_auth import AGENT_CREDENTIAL_DAYS_MAX, HttpError, now_iso

    candidates = {}
    blocked = set()
    refused = []
    for credential_id, key in sorted(service.state['credentials'].items()):
        if not isinstance(key, dict) or not key.get('agent_id'):
            continue
        agent_id = key['agent_id']
        last_used = key.get('last_used')
        last_used_iso = None
        if type(last_used) in (int, float) and last_used > 0:
            try:
                service._validate_agent_expiry_stamps(last_used)
                last_used_iso = now_iso(last_used)
            except HttpError:
                pass
        row = {'agent_id': agent_id if isinstance(agent_id, str) else None,
               'credential_id': credential_id, 'last_used': last_used_iso}
        if not isinstance(agent_id, str):
            refused.append(dict(row, reason='ineligible'))
            continue
        agent = service.state['agents'].get(agent_id)
        owner = service.state['users'].get(agent.get('owner')) if isinstance(agent, dict) else None
        if (not isinstance(agent, dict) or agent.get('id') != agent_id or not agent.get('enabled')
                or not isinstance(owner, dict) or owner.get('disabled') or key.get('id') != credential_id
                or key.get('user_id') != agent.get('owner') or key.get('project_id') is not None):
            refused.append(dict(row, reason='ineligible'))
            continue
        row['agent_name'] = agent['name']
        if key.get('revoked'):
            refused.append(dict(row, reason='revoked'))
            continue
        if key.get('suspended'):
            # kittrial-5bb.607 r6 (a semantic resolution of the merge): r4's suspended state is not live, but it is not
            # expired either; main's generic not-live branch below would call it 'expired'.
            refused.append(dict(row, reason='suspended'))
            continue
        try:
            live = service._credential_live(key, moment)
        except (ValueError, TypeError, OverflowError):
            refused.append(dict(row, reason='ineligible'))
            continue
        if not live:
            refused.append(dict(row, reason='expired'))
            continue
        issued_raw = service._credential_age(key)[0]
        try:
            if type(issued_raw) not in (int, float) or issued_raw <= 0:
                raise ValueError('Missing or invalid raw issuance time')
            service._validate_agent_expiry_stamps(issued_raw)
        except (ValueError, HttpError):
            blocked.add(agent_id)
            refused.append(dict(row, reason='cannot-order'))
            continue
        candidates.setdefault(agent_id, []).append((issued_raw, key, row))

    eligible, updates, bindings = [], {}, []
    for agent_id, keys in sorted(candidates.items()):
        newest = max(issued for issued, _, _ in keys)
        winners = [(key, row) for issued, key, row in keys if issued == newest]
        if agent_id in blocked or len(winners) != 1:
            refused.extend(dict(row, reason='cannot-order') for _, _, row in keys)
            continue
        key, row = winners[0]
        selected_last_used = key['last_used'] if row['last_used'] is not None else 0
        for issued, older_key, older_row in keys:
            if issued != newest:
                used_more_recently = (older_row['last_used'] is not None
                                      and older_key['last_used'] > selected_last_used)
                refused.append(dict(older_row, reason='superseded',
                                    used_more_recently_than_selected=used_more_recently))
        try:
            update = service.agent_credential_extension(key, moment=moment, raw=raw, days=days)
            max_lifetime = AGENT_CREDENTIAL_DAYS_MAX * 86400
            if update['expires_at'] > moment + max_lifetime or update['agent_raw_expires_at'] > raw + max_lifetime:
                raise ValueError('Expiry exceeds the agent lifetime cap')
            view = dict(row, current_expiry=now_iso(key['expires_at']), proposed_expiry=now_iso(update['expires_at']))
        except (ValueError, TypeError, HttpError, OverflowError, OSError):
            refused.append(dict(row, reason='expiry-out-of-range'))
            continue
        eligible.append(view)
        updates[key['id']] = update
        bindings.append((agent_id, row['agent_name'], key['user_id'], key['id'], newest, key['expires_at'],
                         key.get('agent_raw_expires_at'), key.get('agent_written_raw')))
    return eligible, refused, updates, bindings


def extend_all_agent_credentials(root, actor, reason, *, apply=None):
    """Preview or apply one extension batch under the saved policy while the installation is stopped."""
    from http_auth import AUDIT_LIMIT, Service, Store, request_hash
    from recovery import identity

    actor = identity(actor, 'Invalid operator identity')
    if actor not in operators(root, strict=True):
        raise ValueError('The actor must be on the deployment operator allowlist')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 200 or not reason.isprintable():
        raise ValueError('Give an extension reason of at most 200 printable characters')
    if apply is not None and not re.fullmatch(r'[0-9a-f]{64}', apply):
        raise ValueError('Supply the complete preview value from --dry-run')
    live, _ = resolve_http_state_path(root)
    if live is None or not live.is_file():
        raise ValueError('The configured HTTP state file could not be read. Nothing was changed.')

    if not Path('/proc/self/cmdline').is_file():
        raise ValueError('This command needs the Linux process check to verify the service is stopped.')
    command = 'agent-credentials-extend-all'
    fd = office_service_lock(root, command=command)
    try:
        retry = ', then rerun ' + command
        refuse_running_http_service(root, live, again=retry, command=command)
        try:
            store = Store(live, migrate=False)
            service = Service(store)
        except (ValueError, OSError) as error:
            raise ValueError('The configured HTTP state could not be opened. Nothing was changed.') from error
        with store.lock:
            action = 'agents.credentials.bulk-extended'
            if apply is not None:
                replay = [event for event in store.state['audit'] if event.get('action') == action
                          and event.get('request_id') == apply and event.get('actor') == actor
                          and event.get('reason') == reason]
                if replay:
                    if len(replay) != replay[0].get('bulk_total'):
                        raise ValueError('The earlier batch is recorded, but its audit tail is incomplete. Nothing was changed.')
                    return {'preview': apply, 'replayed': True, 'extended': [event['bulk_result'] for event in replay],
                            'lifetime_days': replay[0].get('lifetime_days'),
                            'lifetime_source': replay[0].get('lifetime_source', 'unrecorded')}
            policy = service.agent_credential_policy()
            if policy['source'] != 'stored':
                raise ValueError('Save the agent credential policy while the web service is running, then stop it '
                                 'and run a new dry run. No credentials were changed.')
            days = policy['agent_credential_days']
            lifetime = {'lifetime_days': days, 'lifetime_source': policy['source']}
            moment, raw = service._expiry_now(), service._raw_now()
            eligible, refused, updates, bindings = _agent_credential_bulk_plan(service, moment, raw, days)
            if len(eligible) > AUDIT_LIMIT:
                raise ValueError('The batch exceeds the retained audit limit. Nothing was changed.')
            # Bind the actor, reason and the exact targets and original deadlines. The UTC
            # proposal is an estimate at preview time. Apply rechecks eligibility and dates
            # the new expiry from the current clocks, with the same arithmetic as the web route.
            preview = request_hash({'actor': actor, 'reason': reason, 'targets': bindings, 'lifetime': lifetime})
            if apply is None:
                return {'preview': preview, 'eligible': eligible, 'refused': refused, **lifetime}
            if apply != preview:
                raise ValueError('The credential targets changed. Run a new dry run. Nothing was changed.')
            if eligible:
                for row in eligible:
                    cid = row['credential_id']
                    store.state['credentials'][cid] = updates[cid]
                    event = service.audit(preview, None, action, 'committed', actor=actor, reason=reason)
                    event.update(agent_id=row['agent_id'], target_credential_id=cid,
                                 expires_before=row['current_expiry'], expires_after=row['proposed_expiry'],
                                 bulk_total=len(eligible), bulk_result=row, **lifetime)
                refuse_running_http_service(root, live, again=retry, command=command)
                store.save()
            return {'preview': preview, 'replayed': False, 'extended': eligible, **lifetime}
    finally:
        os.close(fd)


def _temporary_dolt_lock(root):
    """Acquire ``<root>/office-service.lock`` non-blocking when plain restore-new starts a temporary Dolt."""
    try:
        import fcntl
    except ImportError:
        raise ValueError(
            'Starting a temporary Dolt for restore-new needs the runtime lock, and this host has no fcntl. '
            'Nothing was changed.'
        ) from None
    fd=os.open(str(root/'office-service.lock'),os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ValueError(
            'Refusing restore-new: the office service lock %s is held, yet Dolt did not answer SELECT 1. '
            'Wait for the service to finish starting or stop it cleanly, then run restore-new again. '
            'Nothing was changed.'%(root/'office-service.lock')
        ) from None
    return fd


def _check_existing_dolt(root,cfg,env):
    """Return True if Dolt answers SELECT 1, False if the port is free, or raise ValueError to refuse."""
    import office_dolt
    ready,detail=office_dolt.probe_database(root,cfg,env)
    if ready:
        return True
    port=cfg['port']
    if office_dolt.port_listening(port):
        if office_dolt.is_auth_refusal(detail):
            raise ValueError(
                'Refusing restore-new: Dolt on 127.0.0.1:%s refused the root connection (%s). '
                'Check that the running Dolt belongs to this runtime and that deployment.private.json '
                'has the matching root password; restore never sets or resets database credentials. '
                'Nothing was changed.'%(port,office_dolt.bounded_diagnostic(detail=detail,max_chars=240))
            )
        raise ValueError(
            'Refusing restore-new: 127.0.0.1:%s is already in use, but Dolt did not answer SELECT 1 (%s); '
            'a second Dolt server was not started. Stop whatever holds port %s, then run restore-new again. '
            'Nothing was changed.'%(port,office_dolt.bounded_diagnostic(detail=detail,max_chars=240),port)
        )
    return False


@contextmanager
def temporary_office_dolt(root,holds_office_lock=False):
    """Run a temporary loopback Dolt for ``restore-new`` on a stopped ``office-foreground`` runtime (kittrial-5bb.520).

    Reuses ``office_dolt`` so spawn, PDEATHSIG, shutdown, credential stripping, startup wait
    configuration, and ``SELECT 1`` probing follow the same rules as ``office_service.py``.
    Never bootstraps credentials; refuses a non-Dolt listener on the database port; always
    stops the temporary Dolt and removes its temp log before returning.
    """
    if os.name!='posix' or not (root/'deployment.private.json').is_file():
        yield
        return
    cfg=config(root)
    if cfg.get('unit')!='office-foreground':
        yield
        return
    if not (root/'server.json').is_file() or not os.access(str(root/'bin'/'dolt'),os.X_OK):
        yield
        return
    import office_dolt
    import tempfile
    startup_seconds=office_dolt.dolt_startup_seconds(cfg)
    env=environment(root)
    if _check_existing_dolt(root,cfg,env):
        yield
        return
    lock_fd=None
    if not holds_office_lock:
        lock_fd=_temporary_dolt_lock(root)
    child=None
    log_path=None
    try:
        if lock_fd is not None and _check_existing_dolt(root,cfg,env):
            yield
            return
        priv_path=office_dolt.privileges_db_path(root)
        if not priv_path.is_file():
            raise ValueError(
                'Refusing restore-new: this office runtime has not been initialized yet (%s is missing). '
                'Restore runs only against an initialized runtime and never sets or resets database '
                'credentials. Start the office service once, stop it, then run restore-new again. '
                'Nothing was changed.'%priv_path
            )
        # Clean up leftovers from a prior SIGKILL/SIGHUP now that we hold office-service.lock
        # and confirmed no Dolt is listening on this runtime's port.
        office_dolt.cleanup_stale_restore_logs(root)
        office_dolt.cleanup_stale_socket(root)
        fd,temp_log=tempfile.mkstemp(dir=str(root),prefix='.restore-dolt-',suffix='.log')
        os.close(fd)
        os.chmod(temp_log,0o600)
        log_path=Path(temp_log)
        db_env=office_dolt.db_server_env(env)
        with signal_termination_guard():
            try:
                child=office_dolt.spawn_process(office_dolt.dolt_command(root),root,log_path,db_env)
            except (OSError,subprocess.SubprocessError) as exc:
                detail=office_dolt.format_error_detail(exc,max_chars=240)
                if isinstance(exc,subprocess.SubprocessError) or 'PR_SET_PDEATHSIG' in str(exc):
                    raise ValueError(
                        'Refusing restore-new: could not start temporary Dolt with parent-death protection '
                        '(PR_SET_PDEATHSIG): %s. Nothing was changed.'%detail
                    ) from None
                raise ValueError(
                    'Refusing restore-new: could not start the temporary Dolt: %s. Nothing was changed.'%detail
                ) from None
            until=time.monotonic()+startup_seconds
            ready=False
            last_detail=''
            auth_refusals=0
            while time.monotonic()<until:
                if child.poll() is not None:
                    diag=office_dolt.bounded_diagnostic(log_path,last_detail)
                    raise ValueError(
                        'Refusing restore-new: temporary Dolt exited with status %d during startup (%s). '
                        'Nothing was changed.'%(child.returncode,diag)
                    )
                remaining=until-time.monotonic()
                probe_timeout=max(0.25,min(float(office_dolt.SQL_PROBE_TIMEOUT),remaining))
                ok,detail=office_dolt.probe_database(root,cfg,env,timeout=probe_timeout)
                if ok:
                    ready=True
                    break
                last_detail=detail
                if office_dolt.is_auth_refusal(detail):
                    auth_refusals+=1
                    if auth_refusals>=2:
                        office_dolt.stop_process(child,time.monotonic()+office_dolt.DOLT_STOP_SECONDS)
                        diag=office_dolt.bounded_diagnostic(log_path,detail)
                        raise ValueError(
                            'Refusing restore-new: temporary Dolt refused the root connection (%s). '
                            'Check that deployment.private.json has the root password for this runtime\'s '
                            'Dolt data directory; restore never sets or resets database credentials. '
                            'Nothing was changed.'%diag
                        )
                else:
                    auth_refusals=0
                remaining=until-time.monotonic()
                if remaining>0:
                    time.sleep(min(0.2,remaining))
            if not ready:
                office_dolt.stop_process(child,time.monotonic()+office_dolt.DOLT_STOP_SECONDS)
                diag=office_dolt.bounded_diagnostic(log_path,last_detail)
                if office_dolt.is_auth_refusal(last_detail):
                    raise ValueError(
                        'Refusing restore-new: temporary Dolt refused the root connection (%s). '
                        'Check that deployment.private.json has the root password for this runtime\'s '
                        'Dolt data directory; restore never sets or resets database credentials. '
                        'Nothing was changed.'%diag
                    )
                raise ValueError(
                    'Refusing restore-new: temporary Dolt did not become ready within %d seconds (%s). '
                    'Nothing was changed.'%(startup_seconds,diag)
                )
        yield
    finally:
        stop_error=None
        try:
            if child is not None:
                stop_deadline=time.monotonic()+office_dolt.DOLT_STOP_SECONDS
                with signal_termination_guard():
                    try:
                        office_dolt.stop_process(child,stop_deadline)
                    except BaseException as exc:
                        stop_error=exc
                        office_dolt.stop_process(child,stop_deadline)
        finally:
            if log_path is not None:
                try:os.unlink(str(log_path))
                except OSError:pass
            if lock_fd is not None:
                import fcntl
                try:fcntl.flock(lock_fd,fcntl.LOCK_UN)
                finally:os.close(lock_fd)
        if stop_error is not None:
            raise stop_error


def task_files_backup_path(root,name):
    """Where a project's task files are backed up: ``backups/<name>.task-files`` (kittrial-5bb.380)."""
    return root/'backups'/(name+'.task-files')

def _task_files_read_error(error):
    import errno
    return isinstance(error,ValueError) or (isinstance(error,OSError) and error.errno==errno.ELOOP)

def coordination_lock(path,shared=False):
    """A factory of context managers holding ``path/.coordination.lock`` (shared or exclusive), for the
    task-files functions that take the lock only around their short steps (kittrial-5bb.380 r2, s5)."""
    import contextlib
    @contextlib.contextmanager
    def held():
        import fcntl
        with (Path(path)/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
    return held

def backup_task_files(root,name):
    """Mirror the project's ``.task-files`` beside its backup (design 4a A, kittrial-5bb.380).

    Under the project's backup lock and then its coordination lock, the order ``backup_project`` and
    ``backup-copy`` take them in, so no record of a file can land half way through. The coordination
    sidecar is untouched: an older kit's restore of it is unchanged (design 6). Returns
    task_files.backup_folder's summary."""
    import task_files
    path=project_dir(root,name)
    target=task_files_backup_path(root,name)
    if target.is_symlink():raise ValueError('The task-files backup %s must not be a symlink'%target)
    if not os.path.lexists(str(path/task_files.FOLDER)) and not os.path.lexists(str(target)):
        # No files and no earlier backup of them: nothing to copy or empty, so no lock is taken.
        return {'files':0,'bytes':0,'records':0,'problems':[],'absent':True}
    # kittrial-5bb.380 r2 (s5): the backup lock for the whole copy; the project's lock only to read the journal
    # and to finish, never while the blobs are hashed and copied.
    with backup_lock(root,name):
        try:
            return task_files.backup_folder(path,target,now=utc_stamp,lock=coordination_lock(path))
        except (OSError,ValueError) as refused:
            if not _task_files_read_error(refused):raise
            raise ValueError(str(refused)) from None

def backup_projects(root,names,all_projects=False,named_http_state=None):
    """Back up one or more projects in one run and publish the run's status file.

    ``admin.py backup PROJECT`` keeps its existing output and exit behaviour: the
    native command output is printed and the process exits 0 on success. Several
    names, or ``--all`` (every initialized project in this runtime), are attempted
    in one run, each project's native output is printed in turn, one failing
    project does not stop the others, and the run exits non-zero when any target's
    pair is not complete. The status file is written (and validated) before that
    decision, so a failed or skipped project is recorded NOT complete instead of
    being lost with the process. A project whose GUIDANCE pair is mismatched or
    unreadable is recorded COMPLETE plus ``degraded``: the tracker backup is
    restorable and usable, so it does not fail the run or the daily timer, and the
    actionable repair message is in the entry and on stderr.
    """
    if all_projects:
        targets=initialized_projects(root);scope='all'
        if names:raise ValueError('backup --all already covers every project; do not also name projects')
        if not targets:raise ValueError('No initialized projects in this runtime; add one before backup --all')
    else:
        if not names:raise ValueError('backup needs at least one project, or --all')
        for name in names:validate_name(name)
        targets=sorted(dict.fromkeys(names));scope='named'
        # A name that is not an initialized project is refused BEFORE anything is backed
        # up or recorded (review 01a1026a): a recorded "skipped" entry for a mistyped
        # name was carried forward by every later run, so the --require-complete gate
        # and backup-copy failed for good.
        unknown=[name for name in targets if not (project_dir(root,name)/'.beads'/'metadata.json').is_file()]
        if unknown:
            raise ValueError('Not an initialized project in this runtime: %s. Nothing was backed up or recorded.'
                             %', '.join(unknown))
    generated_at=utc_stamp();results=[];incomplete=[]
    for name in targets:
        path=project_dir(root,name)
        if not (path/'.beads'/'metadata.json').is_file():
            results.append({'name':name,'status':'skipped','reason':'not an initialized project in this runtime'})
            incomplete.append(name);continue
        # One project's failure must not abandon the rest of the run, and the run's
        # status file must still record the truth; the reason is reported and the
        # process exits non-zero below. KeyboardInterrupt/SystemExit still propagate.
        interviews_outcome={}
        try:
            with _capture_interviews_backup_outcome(interviews_outcome):
                native=backup_project(root,name)
        except Exception as error:
            reason=failure_reason(error)
            results.append({'name':name,'status':'failed','reason':reason})
            print('Backup of %s failed: %s'%(name,reason),file=sys.stderr)
            incomplete.append(name);continue
        complete,reason=backup_pair_state(root,name)
        if complete:
            entry={'name':name,'status':'complete','completed_at':utc_stamp()}
            _,degraded_fault=guidance_backup_pair(path)
            if degraded_fault:entry['degraded']=degraded_fault
            rooms_entry=rooms_status_entry(root,name)
            if rooms_entry is not None:entry['rooms']=rooms_entry
            interviews_entry=interviews_status_entry(root,name,outcome=interviews_outcome)
            if interviews_entry is not None:entry['interviews']=interviews_entry
            standards_entry=standards_status_entry(root,name)
            if standards_entry is not None:entry['standards']=standards_entry
            results.append(entry)
            print(native)
            # kittrial-5bb.380: the task files beside the backup, and their size in the report. A failure
            # here leaves the tracker backup complete (it is restorable) and is said on stderr.
            try:
                files=backup_task_files(root,name)
            except Exception as error:
                entry['task_files']={'status':'failed','reason':failure_reason(error)}
                print('backup of the task files of %s failed: %s'%(name,failure_reason(error)),file=sys.stderr)
            else:
                if not files.get('absent'):
                    entry['task_files']={'status':'complete','files':files['files'],'bytes':files['bytes'],
                                         'path':'backups/'+name+'.task-files'}
                    print('task files of %s: %d files, %s (backups/%s.task-files)'
                          %(name,files['files'],task_files_size_text(files['bytes']),name))
                    for problem in files['problems']:
                        print('task files of %s: NOT backed up: %s: %s'%(name,problem.get('path') or problem['sha256'],
                                                                         problem['problem']),file=sys.stderr)
                    if files['problems']:entry['task_files']['problems']=len(files['problems'])
        else:
            results.append({'name':name,'status':'failed','reason':reason})
            incomplete.append(name)
    # kittrial-5bb.331: the runtime's HTTP state joins EVERY backup run (named or
    # --all); a copy that is neither complete nor absent makes the run incomplete.
    try:
        http_state=backup_http_state(root,named_http_state)
    except Exception as error:
        http_state={'status':'degraded','reason':failure_reason(error)}
    write_backup_status(root,merged_backup_status(root,backup_status_record(
        results,scope,generated_at,http_state=http_state)))
    for entry in results:
        if entry['status']!='complete':
            print('backup %s for %s: %s'%(entry['status'],entry['name'],entry['reason']),file=sys.stderr)
    if http_state.get('status')=='degraded':
        print('backup of the HTTP state is degraded: %s'%http_state.get('reason'),file=sys.stderr)
    degraded=[(entry['name'],entry['degraded']) for entry in results if entry.get('degraded')]
    # kittrial-5bb.331: the summary NAMES the HTTP state, so a run that skipped or
    # degraded it never reads like a clean one.
    http_note=''
    if http_state.get('status')=='complete':
        http_note='; http-state complete (%s)'%http_state.get('path')
    elif http_state.get('status')=='absent':
        http_note='; no http-state to back up'
    else:
        http_note='; http-state %s'%http_state.get('status')
    if len(targets)>1:
        # The count of degraded projects is IN the summary line: a run that is complete
        # and degraded used to read exactly like a clean one (kittrial-5bb.105).
        print('Backed up %d of %d project(s)%s%s; %s is %s.'%(
            len(targets)-len(incomplete),len(targets),
            ', '+degraded_summary(degraded) if degraded else '',http_note,
            root/'backups'/BACKUP_STATUS_NAME,
            'complete' if not incomplete and http_state.get('status') in (None,'complete','absent') else 'incomplete'))
    else:
        # kittrial-5bb.331: the single-project form keeps its single stdout line; the
        # HTTP state rides it only when it was actually copied or needs attention
        # (absent stays silent - a runtime without the web service changed nothing).
        if http_state.get('status')=='complete':
            print('Backup of %s; http-state complete (%s).'%(targets[0],http_state.get('path')))
        elif http_state.get('status')=='degraded':
            print('Backup of %s; http-state degraded: %s'%(targets[0],http_state.get('reason')))
        elif degraded:
            print('Backup of %s is complete but degraded: %s'%(degraded[0][0],degraded[0][1]))
    # kittrial-5bb.500 F2: a degraded HTTP state makes the run incomplete in the status file (above) and
    # now in its exit status too, as OPERATIONS.md says it does: a timer that only reads the exit code
    # used to see a clean run while the accounts and agents were not being backed up.
    if http_state.get('status')=='degraded':
        raise SystemExit('backup incomplete for: '+' '.join(incomplete+['the HTTP state'])+
                         ' (see %s)'%(root/'backups'/BACKUP_STATUS_NAME)+unfinished_creation_hint(root,incomplete))
    if incomplete:
        raise SystemExit('backup incomplete for: '+' '.join(incomplete)+
                         ' (see %s)'%(root/'backups'/BACKUP_STATUS_NAME)+unfinished_creation_hint(root,incomplete))

def unfinished_creation_hint(root,names):
    """What to do when a project that failed its backup is a web creation that did not finish.

    Such a project is initialized (so ``backup --all`` covers it) and has no backup target
    yet, so the run is incomplete and the nightly gate is red until an operator finishes
    or removes it (kittrial-5bb.118 part 2, review 01a109cc). Never raises.
    """
    try:
        import project_creation
        waiting=[record['project'] for record in project_creation.records(root)
                 if record['project'] in names and record['effective'] in ('incomplete',project_creation.STALLED)]
    except (ValueError,OSError):
        return ''
    if not waiting:return ''
    return ('. '+'; '.join('%s is a project creation from the web interface that did not finish: finish it (admin.py '
                           'finish-project %s) or remove it (admin.py remove-creation %s --actor OPERATOR --reason REASON)'
                           %(name,name,name) for name in waiting)+'. Until then every backup --all is incomplete.')

def validate_coordination_operators(value,noun='operators'):
    """Validate the optional operator (or verifier) snapshot carried by a backup sidecar."""
    if value is None:return []
    if not isinstance(value,list):raise ValueError('Coordination backup %s must be a list'%noun)
    from recovery import identity
    allowed=[]
    for item in value:
        try:allowed.append(identity(item,'Invalid %s identity in coordination backup'%noun[:-1]))
        except ValueError:raise ValueError('Invalid %s identity in coordination backup'%noun[:-1]) from None
    return allowed

def coordination_sidecar_source(root,source):
    """(path, record) of the complete coordination sidecar a restore should use.

    The canonical ``backups/<name>.coordination.json`` is preferred. A run that failed
    or was interrupted after writing its ``pending`` marker leaves that marker behind,
    so the durable last-complete copy is used instead: it is what keeps the previous
    restorable pair usable by ``restore-new``. Every path is refused if it is a
    symlink, exactly like the canonical sidecar. Returns ``(None, None)`` when neither
    is complete, so the caller can distinguish a legacy backup from an incomplete one.
    """
    validate_name(source)
    bundle=root/'backups'/(source+'.coordination.json')
    if bundle.is_symlink():raise ValueError('Coordination backup must not be a symlink')
    data=complete_sidecar(bundle)
    if data is not None:return bundle,data
    fallback=last_complete_sidecar_path(root,source)
    if fallback.is_symlink():raise ValueError('Coordination backup must not be a symlink')
    data=complete_sidecar(fallback)
    if data is not None:return fallback,data
    return None,None

def sidecar_outcome(root,source):
    """What a backup's coordination sidecar allows: ``(outcome, path, record, damaged)``.

    ``outcome`` is ``'answer'`` (``path``/``record`` are the copy ``coordination_sidecar_source``
    chooses), ``'refuse'`` (no copy is usable but at least one exists: ``damaged`` lists each
    with why), or ``'legacy'`` (no copy at all). ``restore-new``, ``coordination_backup`` and
    ``backup-authority`` all decide from this, so they cannot disagree (kittrial-5bb.152).
    ``damaged`` also lists a damaged copy the answer passed over.
    """
    validate_name(source)
    copies=[root/'backups'/(source+'.coordination.json'),last_complete_sidecar_path(root,source)]
    damaged=[(copy,problem) for copy,problem in ((copy,read_sidecar(copy)[1]) for copy in copies) if problem]
    try:
        path,data=coordination_sidecar_source(root,source)
    except ValueError:      # a symlink the restore reaches: no usable copy
        path,data=None,None
    if path is not None:return 'answer',path,data,damaged
    return ('refuse' if damaged else 'legacy'),None,None,damaged

def unusable_sidecar_message(root,source,damaged):
    """The refusal for a backup whose sidecar copies exist but none can be used."""
    named='; '.join('%s: %s'%(copy.relative_to(root).as_posix(),problem) for copy,problem in damaged)
    symlink=' A coordination backup must not be a symlink.' if any(problem=='it is a symlink' for _,problem in damaged) else ''
    return ('Incomplete coordination backup: no copy of the coordination sidecar of backup %s can be used (%s).%s '
            'Recover or reconcile the source first, or restore the native tracker data alone with '
            '`restore-new %s DEST --without-coordination`: its sessions, handoffs, requests, merge context and the '
            'other coordination records, and the operators and verifiers it records, are then not restored.'
            %(source,named,symlink,source))

def resolved_coordination_sidecar(root,source):
    """The complete coordination sidecar for a project, or None when there is none.

    The canonical ``backups/<name>.coordination.json`` is preferred; the durable
    last-complete copy is the fallback (see ``coordination_sidecar_source``).
    """
    return coordination_sidecar_source(root,source)[1]

def last_complete_rooms_path(root,name):
    validate_name(name)
    return root/'backups'/(name+ROOMS_LAST_COMPLETE_SUFFIX)

def rooms_status_entry(root,name):
    """The rooms file pair a complete backup generation carries, for ``backup-status``.

    Review s1: the separate rooms file is part of the restorable generation, so the run
    record names it and its durable last-complete copy with their SHA-256. Absent rooms
    (a project that never had any) contribute nothing; the key stays optional so an
    older record still validates.
    """
    canonical=root/'backups'/(name+ROOMS_SUFFIX)
    if canonical.is_symlink() or not canonical.is_file():
        return None
    entry={'file':canonical.relative_to(root).as_posix(),
           'sha256':hashlib.sha256(read_regular_text(canonical,raw=True)).hexdigest()}
    last=last_complete_rooms_path(root,name)
    if last.is_file() and not last.is_symlink():
        entry['last_complete']={'file':last.relative_to(root).as_posix(),
                                'sha256':hashlib.sha256(read_regular_text(last,raw=True)).hexdigest()}
    return entry

def complete_rooms_backup(path):
    """The complete, digest-verified rooms record at ``path``, or ``(None, problem)``."""
    path=Path(path)
    if path.is_symlink():return None,'it is a symlink'
    if not path.is_file():return None,None
    try:
        import rooms
        data=record_json.loads(read_regular_text(path))
        rooms.validate_backup(data)
        return data,None
    except (OSError,ValueError,UnicodeDecodeError) as error:
        return None,str(error) or 'it cannot be read'

def rooms_backup_outcome(root,source):
    """What the separate rooms file allows: ('answer',path,data,None), ('absent',...), ('refuse',...,problem).

    The canonical ``backups/<name>.rooms.json`` is preferred; the durable last-complete copy
    is the fallback, exactly as the coordination sidecar prefers its two copies. A copy that
    exists but cannot be verified refuses rather than silently restoring half the rooms.
    """
    validate_name(source)
    canonical=root/'backups'/(source+ROOMS_SUFFIX)
    fallback=last_complete_rooms_path(root,source)
    problems=[]
    for path in (canonical,fallback):
        data,problem=complete_rooms_backup(path)
        if data is not None:return 'answer',path,data,None
        if problem is not None:problems.append((path,problem))
    if problems:
        return 'refuse',None,None,'; '.join('%s: %s'%(path.relative_to(root).as_posix(),problem)
                                            for path,problem in problems)
    return 'absent',None,None,None

def unusable_rooms_message(root,source,problem):
    return ('The rooms backup of %s cannot be used (%s). Nothing was changed: repair or remove '
            'backups/%s and backups/%s, or restore the tracker alone with '
            '`restore-new %s DEST --without-rooms`.'
            %(source,problem,source+ROOMS_SUFFIX,source+ROOMS_LAST_COMPLETE_SUFFIX,source))

def restore_rooms(root,source,destination,without_rooms=False):
    """Restore the separate rooms file into a fresh destination; return a report line."""
    outcome,path,data,problem=rooms_backup_outcome(root,source)
    if without_rooms:
        if outcome=='absent':
            return None
        if outcome=='answer':
            return ('NOT restored (--without-rooms): the rooms backup %s and its last-complete copy; '
                    'the tracker and coordination data restored without rooms.'
                    %path.relative_to(root).as_posix())
        return ('NOT restored (--without-rooms): the rooms backup of %s (%s); the tracker and '
                'coordination data restored without rooms.'%(source,problem))
    if outcome=='absent':
        return ('This backup has no separate rooms file: no rooms were restored (an older kit or a '
                'project that never had rooms).')
    if outcome=='refuse':
        raise ValueError(unusable_rooms_message(root,source,problem))
    import rooms
    destination_path=project_dir(root,destination)
    try:
        count=rooms.restore_files(destination_path,data)
    except ValueError as error:
        raise ValueError('Cannot restore the rooms backup %s: %s'
                         %(path.relative_to(root).as_posix(),error)) from None
    return ('Restored %d rooms files from %s.'%(count,path.relative_to(root).as_posix()))

import threading as _threading
_INTERVIEWS_BACKUP_TLS=_threading.local()

@contextmanager
def _capture_interviews_backup_outcome(sink):
    prior=getattr(_INTERVIEWS_BACKUP_TLS,'sink',None)
    _INTERVIEWS_BACKUP_TLS.sink=sink
    try:
        yield sink
    finally:
        _INTERVIEWS_BACKUP_TLS.sink=prior

def _record_interviews_backup_outcome(**fields):
    sink=getattr(_INTERVIEWS_BACKUP_TLS,'sink',None)
    if sink is not None:
        sink.update(fields)

def last_complete_interviews_path(root,name):
    validate_name(name)
    return root/'backups'/(name+INTERVIEWS_LAST_COMPLETE_SUFFIX)

def interviews_status_entry(root,name,*,outcome=None):
    """The interviews file pair (or failure record) for ``backup-status``."""
    outcome=outcome or {}
    if outcome.get('error'):
        entry={'status':'failed','reason':outcome['error']}
        if outcome.get('ignored_temp_files'):
            entry['ignored_temp_files']=list(outcome['ignored_temp_files'])
        return entry
    canonical=root/'backups'/(name+INTERVIEWS_SUFFIX)
    if canonical.is_symlink() or not canonical.is_file():
        return None
    entry={'file':canonical.relative_to(root).as_posix(),
           'sha256':hashlib.sha256(read_regular_text(canonical,raw=True)).hexdigest()}
    last=last_complete_interviews_path(root,name)
    if last.is_file() and not last.is_symlink():
        entry['last_complete']={'file':last.relative_to(root).as_posix(),
                                'sha256':hashlib.sha256(read_regular_text(last,raw=True)).hexdigest()}
    if outcome.get('ignored_temp_files'):
        entry['ignored_temp_files']=list(outcome['ignored_temp_files'])
    return entry

def complete_interviews_backup(path,source):
    """The complete, digest-verified interviews record at ``path``, or ``(None, problem)``."""
    path=Path(path)
    if path.is_symlink():return None,'it is a symlink'
    if not path.is_file():return None,None
    try:
        import interview_store
        data=record_json.loads(read_regular_text(path))
        interview_store.validate_backup(data)
        if data['project']!=source:
            raise ValueError('the file is for a different project')
        return data,None
    except (OSError,ValueError,UnicodeDecodeError) as error:
        return None,str(error) or 'it cannot be read'

def interviews_backup_outcome(root,source):
    """What the separate interviews file allows: ('answer',path,data,None), ('absent',...), ('refuse',...,problem)."""
    validate_name(source)
    canonical=root/'backups'/(source+INTERVIEWS_SUFFIX)
    fallback=last_complete_interviews_path(root,source)
    order=(fallback,canonical) if _interviews_backup_failure_reason(root,source) else (canonical,fallback)
    problems=[]
    for path in order:
        data,problem=complete_interviews_backup(path,source)
        if data is not None:return 'answer',path,data,None
        if problem is not None:problems.append((path,problem))
    if problems:
        return 'refuse',None,None,'; '.join('%s: %s'%(path.relative_to(root).as_posix(),problem)
                                            for path,problem in problems)
    return 'absent',None,None,None

def unusable_interviews_message(root,source,problem):
    return ('The interviews backup of %s cannot be used (%s). Nothing was changed: repair or remove '
            'backups/%s and backups/%s, or restore the tracker alone with '
            '`restore-new %s DEST --without-interviews`.'
            %(source,problem,source+INTERVIEWS_SUFFIX,source+INTERVIEWS_LAST_COMPLETE_SUFFIX,source))

def interview_backup_data(root,source):
    """A verified interview snapshot and its path, preferring the canonical copy."""
    outcome,path,data,problem=interviews_backup_outcome(root,source)
    if outcome=='answer':
        return data,path
    if outcome=='refuse':
        raise ValueError(unusable_interviews_message(root,source,problem))
    return None,None

def _interviews_backup_failure_reason(root,source):
    """The failure reason recorded for ``source``'s latest interviews backup, or None."""
    try:record=read_backup_status(root)
    except (ValueError,OSError):return None
    for entry in record['projects']:
        if entry['name']==source:
            interviews=entry.get('interviews')
            if isinstance(interviews,dict) and interviews.get('status')=='failed':
                return interviews.get('reason')
    return None

def restore_interviews(root,source,destination,without_interviews=False):
    """Restore the project interview files without touching web-state links."""
    outcome,path,data,problem=interviews_backup_outcome(root,source)
    if without_interviews:
        if outcome=='absent':
            return None
        if outcome=='answer':
            return ('NOT restored (--without-interviews): the interviews backup %s and its last-complete copy; '
                    'the tracker and coordination data restored without interviews.'
                    %path.relative_to(root).as_posix())
        return ('NOT restored (--without-interviews): the interviews backup of %s (%s); the tracker and '
                'coordination data restored without interviews.'%(source,problem))
    failed_reason=_interviews_backup_failure_reason(root,source)
    if outcome=='absent':
        if failed_reason:
            return ('No interviews backup restored for %s: the latest interviews backup failed (%s) and no '
                    'previous complete copy exists.'%(source,failed_reason))
        return None
    if outcome=='refuse':
        raise ValueError(unusable_interviews_message(root,source,problem))
    import interview_store
    try:
        count=interview_store.restore_files(project_dir(root,destination),data,project_id=destination)
    except ValueError as error:
        raise ValueError('Cannot restore the interviews backup %s: %s'
                         %(path.relative_to(root).as_posix(),error)) from None
    rel=path.relative_to(root).as_posix()
    if path==last_complete_interviews_path(root,source):
        if failed_reason:
            return ('Restored %d interview files from %s (previous complete generation; latest interviews '
                    'backup failed: %s).'%(count,rel,failed_reason))
        return ('Restored %d interview files from %s (previous complete generation; canonical interviews '
                'backup was absent or unusable).'%(count,rel))
    if failed_reason:
        return ('Restored %d interview files from %s (latest interviews backup failed: %s; this file '
                'predates it).'%(count,rel,failed_reason))
    return 'Restored %d interview files from %s (current generation).'%(count,rel)

def last_complete_standards_path(root,name):
    validate_name(name)
    return root/'backups'/(name+STANDARDS_LAST_COMPLETE_SUFFIX)

def standards_status_entry(root,name):
    canonical=root/'backups'/(name+STANDARDS_SUFFIX)
    if canonical.is_symlink() or not canonical.is_file():
        return None
    entry={'file':canonical.relative_to(root).as_posix(),
           'sha256':hashlib.sha256(read_regular_text(canonical,raw=True)).hexdigest()}
    last=last_complete_standards_path(root,name)
    if last.is_file() and not last.is_symlink():
        entry['last_complete']={'file':last.relative_to(root).as_posix(),
                                'sha256':hashlib.sha256(read_regular_text(last,raw=True)).hexdigest()}
    return entry

def complete_standards_backup(path):
    path=Path(path)
    if path.is_symlink():return None,'it is a symlink'
    if not path.is_file():return None,None
    try:
        import review_standards
        from export_requirements import parse_json as _parse_json
        data=_parse_json(read_regular_text(path))
        review_standards.validate_backup(data)
        return data,None
    except (OSError,ValueError,UnicodeDecodeError) as error:
        return None,str(error) or 'it cannot be read'

def standards_backup_outcome(root,source):
    validate_name(source)
    canonical=root/'backups'/(source+STANDARDS_SUFFIX)
    fallback=last_complete_standards_path(root,source)
    problems=[]
    for path in (canonical,fallback):
        data,problem=complete_standards_backup(path)
        if data is not None:return 'answer',path,data,None
        if problem is not None:problems.append((path,problem))
    if problems:
        return 'refuse',None,None,'; '.join('%s: %s'%(path.relative_to(root).as_posix(),problem)
                                            for path,problem in problems)
    return 'absent',None,None,None

def unusable_standards_message(root,source,problem):
    return ('The standards backup of %s cannot be used (%s). Nothing was changed: repair or remove '
            'backups/%s and backups/%s, or restore without standards using '
            '`restore-new %s DEST --without-standards`.'
            %(source,problem,source+STANDARDS_SUFFIX,source+STANDARDS_LAST_COMPLETE_SUFFIX,source))

def restore_standards(root,source,destination,without_standards=False):
    outcome,path,data,problem=standards_backup_outcome(root,source)
    if without_standards:
        if outcome=='absent':
            return None
        if outcome=='answer':
            return ('NOT restored (--without-standards): the standards backup %s and its last-complete copy; '
                    'the tracker and coordination data restored without standards.'
                    %path.relative_to(root).as_posix())
        return ('NOT restored (--without-standards): the standards backup of %s (%s); the tracker and '
                'coordination data restored without standards.'%(source,problem))
    if outcome=='absent':
        return None
    if outcome=='refuse':
        raise ValueError(unusable_standards_message(root,source,problem))
    import review_standards
    destination_path=project_dir(root,destination)
    try:
        count=review_standards.restore_files(destination_path,data)
    except ValueError as error:
        raise ValueError('Cannot restore the standards backup %s: %s'
                         %(path.relative_to(root).as_posix(),error)) from None
    return ('Restored %d standards files from %s.'%(count,path.relative_to(root).as_posix()))

def coordination_backup(root,source):
    # None only for a truly legacy backup (no sidecar copy at all). A copy that exists but
    # cannot be used refuses, the last-complete copy included: with the canonical copy
    # absent and that copy damaged, the backup used to restore as legacy, silently without
    # any coordination data (kittrial-5bb.152).
    outcome,_,data,damaged=sidecar_outcome(root,source)
    if outcome=='legacy':return None
    if outcome=='refuse':raise ValueError(unusable_sidecar_message(root,source,damaged))
    validate_coordination_files(data.get('files'))
    validate_coordination_operators(data.get('operators'))
    validate_coordination_operators(data.get('verifiers'),'verifiers')
    return data['files']

def coordination_operators(root,source):
    """Operator allowlist snapshot in a project sidecar, or [] when absent.

    Reads the same sidecar ``coordination_backup`` restores (the canonical one, else the
    durable last-complete copy), so the "recorded but not listed here" report and the
    restore itself cannot disagree.
    """
    validate_name(source)
    bundle=root/'backups'/(source+'.coordination.json')
    if bundle.is_symlink():return []
    data=complete_sidecar(bundle)
    if data is None:data=complete_sidecar(last_complete_sidecar_path(root,source))
    if data is None:return []
    return validate_coordination_operators(data.get('operators'))

def coordination_verifiers(root,source):
    """Verifiers list snapshot in a project sidecar, or [] when absent (see `coordination_operators`)."""
    validate_name(source)
    bundle=root/'backups'/(source+'.coordination.json')
    if bundle.is_symlink():return []
    data=complete_sidecar(bundle)
    if data is None:data=complete_sidecar(last_complete_sidecar_path(root,source))
    if data is None:return []
    return validate_coordination_operators(data.get('verifiers'),'verifiers')

def authority_change_restore_reason(source,reason):
    """The reason recorded for a name ``restore-new`` re-grants (kittrial-5bb.192 review item 2).

    It always names ``restore-new`` and the source project, so a reader of the trail can tell a
    re-grant from a listing done with ``operators add``; the operator's own sentence follows it.
    The 400-character ceiling is on ``--reason``; the recorded reason also carries this prefix.
    """
    base='restore-new %s'%source
    return ('%s: %s'%(base,reason) if reason else
            '%s re-granted this name from the backup (--restore-operators/--restore-verifiers)'%base)

def _restore_authority_reason(source,reason):
    """Validate ``restore-new --reason`` before anything is restored; ``None`` when it was not given.

    The audit holds the COMPOSED reason (``authority_change_restore_reason``), so the 400-character
    ceiling is checked on that, before the destination exists: the re-grant runs last, and a value
    refused there would fail a restore that had already happened.
    """
    if reason is None:return None
    reason=reason.strip()
    if not reason:raise ValueError('--reason must be a sentence, not blank')
    line_refusal=authority_change_reason_line_refusal(reason)
    if line_refusal is not None:raise ValueError(line_refusal)
    room=AUTHORITY_CHANGES_REASON_MAX-len('restore-new %s: '%source)
    if len(reason)>room:
        raise ValueError('--reason must be at most %d characters here: the recorded reason also carries '
                         '"restore-new %s: ", so a reader of the authority-changes audit can tell a re-grant '
                         'from an `operators add`'%(room,source))
    return reason

def merge_authority(root,operators=(),verifiers=(),actor=None,reason=None,source=None):
    """Add missing operators and verifiers under ONE wait for the deployment lock.

    Returns ``(added_operators, added_verifiers)``. Additive only; ``restore_authority``
    calls it with exactly the lists the explicit restore flags asked for, so a busy lock
    refuses both at once with nothing changed (kittrial-5bb.144). Every name it re-grants is
    RECORDED in the authority-changes audit, one entry per name, under the same lock and before
    the configuration (kittrial-5bb.192 review item 2): this is the one route in the kit that
    undoes a revocation, so the trail must carry its last word on the name. ``actor`` is the
    ``--actor`` the restore was given (null when it was not) and the reason names ``restore-new``
    and the source. A damaged audit refuses the re-grant because it is an ADD; nothing is changed
    and the caller reports what was not re-granted. A re-grant nobody was named for prints the same
    one stderr sentence the four list commands print (round-2 review item 3), so a bare re-grant is
    never silently unattributed. A re-grant whose ``actor`` is the literal placeholder ``OPERATOR``
    while no listed operator carries that name is refused the same way and for the same reason as
    an ``operators add --actor OPERATOR``: it is an ADD, and the audit must not record an operator
    named OPERATOR (kittrial-5bb.233 finding 5). ``AuthorityPlaceholderRefused`` is raised for it,
    and the caller reports what was not re-granted rather than failing the finished restore.
    """
    marker=root/'deployment.private.json'
    if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
    from recovery import identity
    if isinstance(operators,str):operators=[operators]
    if isinstance(verifiers,str):verifiers=[verifiers]
    wanted_operators=[identity(item,'Invalid operator identity') for item in operators]
    wanted_verifiers=[identity(item,'Invalid verifier identity') for item in verifiers]
    with deployment_config_lock(root):
        cfg=config(root)
        current_operators=stored_operators(cfg)
        current_verifiers=stored_verifiers(cfg)
        # The same placeholder rule the four list commands apply to an ADD, judged against the list
        # read UNDER this lock (kittrial-5bb.233 finding 5): a restore cannot re-grant an operator
        # named OPERATOR with nobody of that name listed, and a removal is not involved here.
        refusal=authority_change_placeholder_refusal(actor,reason,'add',current_operators)
        if refusal is not None:raise AuthorityPlaceholderRefused(refusal)
        added_operators=[item for item in wanted_operators if item not in current_operators]
        added_verifiers=[item for item in wanted_verifiers if item not in current_verifiers]
        if not added_operators and not added_verifiers:return [],[]
        for noun,added in (('operators',added_operators),('verifiers',added_verifiers)):
            for name in added:
                record_authority_change(root,noun,'add',name,actor,
                                        authority_change_restore_reason(source,reason))
        if added_operators:cfg['operators']=current_operators+added_operators
        if added_verifiers:cfg['verifiers']=current_verifiers+added_verifiers
        atomic_private_write(marker,json.dumps(cfg))
    if actor is None or reason is None:
        print(authority_change_notice('restore-new','re-grant',actor,reason),file=sys.stderr)
    return added_operators,added_verifiers

def merge_verifiers(root,actors,actor=None,reason=None):
    """Add missing verifiers to the deployment list; return the added names.

    Additive only, and only ever called by `restore_coordination` when the operator
    explicitly passed `--restore-verifiers`: the list is deployment-wide authority, so
    a backup taken before `verifiers remove ACTOR --confirm-revoke` must not silently
    undo that revocation. Every name it adds is recorded in the authority-changes audit,
    one entry per name, under the same lock and before the configuration, so no route in
    this kit changes a list without an entry (kittrial-5bb.192 review item 2). ``restore-new``
    itself uses ``merge_authority``, because kittrial-5bb.144 requires both lists under ONE wait
    for the lock; this single-list helper stays because it is the writer the lock matrix
    (``tests/test_deployment_config_lock.py``) and the recovery tests (``tests/test_recovery.py``)
    hold directly, and it is what an operator script that merges ONE list uses (round-2 review
    item 4 asks why it stays: that is why). Its ``actor``/``reason`` are judged by the same
    placeholder rule as a ``verifiers add``, against the operator list read under the same lock
    (kittrial-5bb.233 finding 5).
    """
    marker=root/'deployment.private.json'
    if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
    from recovery import identity
    wanted=[identity(item,'Invalid verifier identity') for item in actors]
    with deployment_config_lock(root):
        cfg=config(root)
        current=stored_verifiers(cfg)
        refusal=authority_change_placeholder_refusal(actor,reason,'add',
                                                     authority_change_listed_operators(cfg))
        if refusal is not None:raise AuthorityPlaceholderRefused(refusal)
        added=[item for item in wanted if item not in current]
        if not added:return []
        for name in added:
            record_authority_change(root,'verifiers','add',name,actor,
                                    reason or 'admin.py merge_verifiers added this name to the capability '
                                              'verifiers list')
        cfg['verifiers']=current+added
        atomic_private_write(marker,json.dumps(cfg))
    return added

def missing_verifiers(root,source):
    """Verifiers recorded in a project backup sidecar that this host does not list."""
    listed=verifiers(root)
    return [item for item in coordination_verifiers(root,source) if item not in listed]

def merge_operators(root,actors,actor=None,reason=None):
    """Add missing operators to the deployment allowlist; return the added names.

    Additive only, and only ever called by `restore_coordination` when the
    operator explicitly passed `--restore-operators`. The deployment allowlist is
    authority for EVERY project, so re-adding an entry from a backup is a
    deployment-wide grant: a backup taken before `operators remove ACTOR
    --confirm-revoke` must not silently undo that revocation. The added names are
    returned so the caller can report exactly what was re-granted, and every one of
    them is recorded in the authority-changes audit, one entry per name, under the
    same lock and before the configuration (kittrial-5bb.192 review item 2). ``restore-new``
    itself uses ``merge_authority``, because kittrial-5bb.144 requires both lists under ONE wait
    for the lock; this single-list helper stays because it is the writer the lock matrix
    (``tests/test_deployment_config_lock.py``) and the recovery tests (``tests/test_recovery.py``)
    hold directly, and it is what an operator script that merges ONE list uses (round-2 review
    item 4 asks why it stays: that is why). Its ``actor``/``reason`` are judged by the same
    placeholder rule as an ``operators add``, against the list read under the same lock
    (kittrial-5bb.233 finding 5).
    """
    marker=root/'deployment.private.json'
    if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
    from recovery import identity
    if isinstance(actors,str):actors=[actors]
    wanted=[identity(item,'Invalid operator identity') for item in actors]
    with deployment_config_lock(root):
        cfg=config(root)
        current=stored_operators(cfg)
        refusal=authority_change_placeholder_refusal(actor,reason,'add',current)
        if refusal is not None:raise AuthorityPlaceholderRefused(refusal)
        added=[item for item in wanted if item not in current]
        if not added:return []
        for name in added:
            record_authority_change(root,'operators','add',name,actor,
                                    reason or 'admin.py merge_operators added this name to the operator allowlist')
        cfg['operators']=current+added
        atomic_private_write(marker,json.dumps(cfg))
    return added


def missing_operators(root,source):
    """Operators recorded in a project backup sidecar that this host does not list."""
    snapshot=coordination_operators(root,source)
    listed=operators(root)
    return [item for item in snapshot if item not in listed]


def using_last_complete_sidecar(root,source):
    """True when ``coordination_backup`` had to use the durable last-complete copy.

    ``complete_sidecar`` treats a symlinked or unreadable path as unusable rather than
    raising, so this is a pure report: it decides whether ``restore_coordination``
    should tell the operator which generation it is restoring.
    """
    validate_name(source)
    bundle=root/'backups'/(source+'.coordination.json')
    fallback=last_complete_sidecar_path(root,source)
    return complete_sidecar(bundle) is None and complete_sidecar(fallback) is not None

def restore_lifecycle_void_family(root,destination,files):
    """Check the restored native data even when every VOID member was omitted."""
    import fcntl
    import lifecycle_voids as voids
    path=project_dir(root,destination)
    if (path/'.coordination.lock').is_symlink():
        raise ValueError('Coordination restore lock must not be a symlink')
    with (path/'.coordination.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        native_rows=record_json.loads_rows(run_bd(root,destination,['export','--all']))
        return voids.restore_files(path,files,native_rows)


def restore_web_lifecycle_mark_family(root,destination,files):
    import web_lifecycle_marks as marks
    path=project_dir(root,destination)
    if (marks.MANIFEST not in files and not any(name.startswith(marks.DIRECTORY+'/') for name in files)
            and not os.path.lexists(path/marks.DIRECTORY) and not os.path.lexists(path/marks.RESTORE_MARKER)):
        return False              # legacy absent family: no extra read, no invented mark
    import fcntl
    if (path/'.coordination.lock').is_symlink():
        raise ValueError('Coordination restore lock must not be a symlink')
    with (path/'.coordination.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        native_rows=record_json.loads_rows(run_bd(root,destination,['export','--all']))
        return marks.restore_files(path,files,native_rows)


def restore_requirement_baseline_family(root,destination,files):
    from requirement_baselines import restore_files, PREFIX, DIRECTORY, RESTORE_MARKER
    path=project_dir(root,destination)
    if (not any(name.startswith(PREFIX) for name in files)
            and not os.path.lexists(path/DIRECTORY) and not os.path.lexists(path/RESTORE_MARKER)):
        return False
    import fcntl
    if (path/'.coordination.lock').is_symlink():
        raise ValueError('Coordination restore lock must not be a symlink')
    with (path/'.coordination.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return restore_files(path,files,destination)


def restore_coordination(root,source,destination,restore_operators=False,restore_verifiers=False,authority=True,
                         actor=None,reason=None):
    from coordination import atomic
    path=project_dir(root,destination)
    files=coordination_backup(root,source)
    if files is None:
        restore_requirement_baseline_family(root,destination,{})
        restore_lifecycle_void_family(root,destination,{})
        restore_web_lifecycle_mark_family(root,destination,{})
        print('Legacy backup has no coordination journal. Reconcile outstanding child requests and merge ownership before accepting writes.')
        return False
    from requirement_governance import restored_files as restored_governance_files
    files=restored_governance_files(files,source,destination)
    from requirement_baselines import restored_files as restored_baseline_files
    files=restored_baseline_files(files,source,destination)
    if using_last_complete_sidecar(root,source):
        print('The canonical coordination sidecar backups/%s.coordination.json is not complete, so this restore '
              'uses the durable last-complete copy %s (the previous complete generation, restored with the '
              'operation-journal snapshot that belongs to it).'
              %(source,last_complete_sidecar_path(root,source)))
    # The sidecar and journal snapshot are one generation by construction; the native
    # directory is not. Report it before any coordination or journal write, so the operator
    # learns here whether the restored Dolt really is the generation the journal describes.
    report_native_backup_change(root,source)
    from lifecycle_voids import validate_backup as validate_void_backup
    validate_void_backup(files)
    from web_lifecycle_marks import validate_backup as validate_mark_backup
    validate_mark_backup(files)
    for name in files:
        target=path/name
        if target.is_symlink() or target.parent.is_symlink() or target.with_suffix('.tmp').is_symlink():raise ValueError('Coordination restore paths must not be symlinks')
    # Validate every requirement receipt before the first write, so a malformed
    # one cannot create a journal directory or a partial restore. The host-issued
    # integration revert journal (kittrial-5bb.52 P1) is validated the same way:
    # a bad entry must refuse the whole restore rather than silently un-revert.
    for name,record in files.items():
        if name.startswith('.requirement-requests/'):
            from requirement_records import validate_receipt
            validate_receipt(record)
        elif name.startswith('.requirement-backfills/'):
            from requirement_records import validate_receipt
            validate_receipt(record,backfill=True)
        elif name.startswith('.integration-reverts/'):
            from review_workflow import validate_revert_journal_entry
            validate_revert_journal_entry(record,name.partition('/')[2])
        elif name.startswith('.assignee-followons/'):
            # The host-issued assignee follow-on journal (kittrial-5bb.343): validate
            # every entry BEFORE the first write, so a bad entry refuses the whole
            # restore rather than silently making an open hand-back inert.
            from followon import validate_entry as validate_followon_entry
            validate_followon_entry(record,name.partition('/')[2])
        elif name.startswith('.lane-fault-clears/'):
            from fault_clear import validate_entry as validate_fault_clear_entry
            validate_fault_clear_entry(record,name.partition('/')[2])
        elif name.startswith('.delegations/'):
            from delegations import validate_entry as validate_delegation_entry
            validate_delegation_entry(record,name.partition('/')[2])
        elif name.startswith('.decision-attests/'):
            from decision_attest import validate_entry as validate_attest_entry
            validate_attest_entry(record,name.partition('/')[2])
        elif name.startswith(OWNER_ANSWERS_JOURNAL+'/'):
            from open_items import validate_owner_entry
            validate_owner_entry(record,name.partition('/')[2])
        elif name.startswith(tuple(journal+'/' for journal in RECORD_JOURNALS)):
            validate_record_receipt(name,record)
        elif name=='GUIDANCE.md':
            from guidance import validate_text
            if set(record)!={'text'}:raise ValueError('Invalid guidance backup')
            validate_text(record['text'])
        elif name=='.guidance.json':
            from guidance import validate_meta
            validate_meta(record)
        elif name=='.guidance-clear.json':
            from guidance import validate_clear_record
            validate_clear_record(record)
        elif name=='.claiming.json':
            # The per-project claiming setting (kittrial-5bb.352): validated before the
            # first write, so a bad entry refuses the whole restore.
            from claiming import restore_record as validate_claiming_backup
            validate_claiming_backup(record)
    # The guidance text and its audit record are one generation: refuse to restore a
    # mismatched pair rather than installing text that cannot be attributed.
    if 'GUIDANCE.md' in files or '.guidance.json' in files:
        if 'GUIDANCE.md' not in files or '.guidance.json' not in files:
            raise ValueError('Invalid guidance backup: the text and its audit record must be restored together')
        from guidance import version_of as guidance_version
        if files['.guidance.json'].get('version')!=guidance_version(files['GUIDANCE.md']['text']):
            raise ValueError('Invalid guidance backup: the audit record does not match the guidance text')
    # Install this family as one explicitly uncertain generation, before other
    # sidecar writes. A hard cut retains the marker until the exact restore is
    # retried; it cannot expose an older passing event between member writes.
    import lifecycle_voids as voids
    restore_lifecycle_void_family(root,destination,files)
    import web_lifecycle_marks as marks
    restore_web_lifecycle_mark_family(root,destination,files)
    restore_requirement_baseline_family(root,destination,files)
    for name,record in files.items():
        if name in (voids.MANIFEST,marks.MANIFEST,voids.ABANDON_FILE) or name.startswith((voids.DIRECTORY+'/',marks.DIRECTORY+'/', '.requirements-baselines/')):
            continue
        target=project_dir(root,destination)/name
        if name.startswith(INTERFACE_SSH_PROVENANCE+'/'):
            from jjbp_interface_drafts import _private
            target.parent.mkdir(mode=0o700,exist_ok=True)
            _private(target.parent,directory=True)
            atomic(target,record,mode=0o600)
            continue
        target.parent.mkdir(exist_ok=True)
        if name.startswith('.handoff-recoveries/'):
            from handoff import validate_recovery
            validate_recovery(record)
            if name!='.handoff-recoveries/'+content_hash({'request_id':record['request_id']})+'.json':raise ValueError('Handoff recovery path mismatch')
        if name=='ONBOARDING.md':
            from onboarding import write_project
            write_project(target,record['text'])
        elif name=='GUIDANCE.md':
            from guidance import write_text as write_guidance_text
            write_guidance_text(target,record['text'])
        elif name=='.guidance.json':
            from guidance import validate_meta
            validate_meta(record)
            atomic(target,record)
        elif name=='.claiming.json':
            # A validated record is written as record JSON; the verbatim form of a
            # damaged file is written back byte for byte, so it still reads restrictive.
            from claiming import restore_record as validate_claiming_backup
            validate_claiming_backup(record)
            if set(record)=={'text'}:
                temporary=target.with_suffix('.tmp')
                temporary.write_text(record['text'],encoding='utf-8',newline='')
                os.replace(temporary,target)
            elif set(record)=={'base64'}:
                import base64
                temporary=target.with_suffix('.tmp')
                temporary.write_bytes(base64.b64decode(record['base64'],validate=True))
                os.replace(temporary,target)
            else:
                atomic(target,record)
        elif name=='.feedback.jsonl':
            temporary=target.with_suffix('.tmp')
            temporary.write_text(record['text'],encoding='utf-8',newline='\n')
            os.replace(temporary,target)
        elif re.fullmatch(r'\.feedback\.jsonl\.(?:[a-f0-9]{16}|[a-f0-9]{64})\.incomplete',name):
            from feedback import validate_quarantine_record
            _atomic_write_bytes(target,validate_quarantine_record(name,record))
        else:atomic(target,record)
    if authority:
        warning=restore_authority(root,source,restore_operators,restore_verifiers,actor,reason)
        if warning:print(warning,file=sys.stderr)
    return True

#: ``restore-new`` exit status when the restore is complete but ``--restore-operators`` or
#: ``--restore-verifiers`` could not re-grant what the backup records (kittrial-5bb.144).
RESTORE_AUTHORITY_NOT_REGRANTED=3

def restore_authority(root,source,restore_operators=False,restore_verifiers=False,actor=None,reason=None):
    """Report, and with the explicit flags re-grant, the deployment authority a backup records.

    ``restore-new`` runs this LAST, after the coordination files and the operation journal
    are in place (kittrial-5bb.142). Both requested lists are merged under ONE wait for the
    deployment lock (kittrial-5bb.144), so a busy lock costs one wait, not one per list, and
    every name the merge re-grants is recorded in the authority-changes audit (kittrial-5bb.192
    review item 2), with ``actor``/``reason`` from the new ``restore-new --actor``/``--reason``.
    A merge refused because another change still holds the lock, or because the audit is damaged
    and a re-grant is an ADD, leaves a completed restore: the warning naming what was not
    re-granted, with the exact commands to re-grant it, is RETURNED (``None`` when there is
    nothing to say) so the caller prints it last and exits ``RESTORE_AUTHORITY_NOT_REGRANTED``.
    """
    # The native and coordination records (original comment plus its void
    # disposition) are restored by the writes above. Operator AUTHORITY is not:
    # the deployment allowlist is authority for every project, so a stale backup
    # must never silently re-grant an operator the deployment has since revoked.
    # Re-adding entries recorded in the backup is an explicit operator decision
    # (`--restore-operators`), and what it re-grants is reported either way.
    missing=missing_operators(root,source)
    if missing and not restore_operators:
        print('NOT restored: the backup records operator allowlist entries this host does not list: '
              + ', '.join(missing) + '. Restoring them would re-grant deployment-wide authority for every project, '
              'so they stay revoked here and void records they authored stay inert. Re-grant one deliberately with '
              '`admin.py --root ROOT operators add ACTOR`, or re-run this restore with --restore-operators to '
              're-establish the whole recorded allowlist.')
    # The verifiers list is the second deployment-wide authority (.60 section 5.2) and
    # follows the same rule: never re-granted by a restore on its own.
    unlisted=missing_verifiers(root,source)
    if unlisted and not restore_verifiers:
        print('NOT restored: the backup records capability verifiers this host does not list: '
              + ', '.join(unlisted) + '. They stay unlisted here, so capability verifications they recorded read '
              '`reported`, not `verified`, and drift only their passes had cleared reappears. Re-grant one '
              'deliberately with `admin.py --root ROOT verifiers add ACTOR`, or re-run this restore with '
              '--restore-verifiers to re-establish the whole recorded list.')
    wanted_operators=missing if restore_operators else []
    wanted_verifiers=unlisted if restore_verifiers else []
    if not wanted_operators and not wanted_verifiers:return None
    try:
        added_operators,added_verifiers=merge_authority(root,wanted_operators,wanted_verifiers,actor,reason,source)
    except DeploymentLockBusy:
        return authority_not_regranted(root,source,wanted_operators,wanted_verifiers,actor,reason)
    except AuthorityAuditDamaged as error:
        # The re-grant is an ADD, and an ADD is refused on a damaged audit. The restore itself
        # is complete, so this is the same shape as a busy lock: report what was not re-granted
        # and exit 3 rather than fail the whole restore at its last step.
        return authority_not_regranted_damaged_audit(root,source,wanted_operators,wanted_verifiers,error,actor,reason)
    except AuthorityPlaceholderRefused as error:
        # The re-grant is an ADD under the literal placeholder OPERATOR, and nobody of that name is
        # listed: refused for the same reason an `operators add --actor OPERATOR` is
        # (kittrial-5bb.233 finding 5). The restore is complete, so report it like the two above.
        return authority_not_regranted_placeholder(root,source,wanted_operators,wanted_verifiers,error,actor,reason)
    if added_operators:
        print('Re-granted operator allowlist entries from the backup (--restore-operators): ' + ', '.join(added_operators))
    if added_verifiers:
        print('Re-granted capability verifiers from the backup (--restore-verifiers): ' + ', '.join(added_verifiers))
    return None

def authority_regrant_commands(root,operators,verifiers,actor=None,reason=None):
    """The exact commands that re-grant what a refused restore could not, with the recording flags.

    A printed ``operators add NAME`` without ``--actor``/``--reason`` would record a null operator
    and print the warning saying so: the remedy would leave the audit less complete than the
    restore tried to (round-2 review item 3). The operator and reason the restore was GIVEN are
    used where it had them, and the literal placeholders ``OPERATOR``/``TEXT`` where it had none;
    every word is shell-quoted as printed. The placeholders are refused when they are run
    unchanged (kittrial-5bb.229 finding 3): these commands are ADDs, and
    ``authority_change_arguments`` raises for ``--actor OPERATOR``/``--reason TEXT`` on an add, so a
    command copied from a warning cannot record an operator named OPERATOR with the entry counted
    as attributed. (On a REMOVAL the same placeholders are not a refusal: the entry is recorded
    without them and a sentence says so - rev-2 item 3.) The warnings that print these commands say
    so.
    """
    import shlex
    flags=' --actor %s'%(shlex.quote(actor) if actor else AUTHORITY_CHANGE_PLACEHOLDER_ACTOR)
    flags+=' --reason %s'%(shlex.quote(reason) if reason else AUTHORITY_CHANGE_PLACEHOLDER_REASON)
    return ['admin.py --root %s %s add %s%s'%(shlex.quote(str(root)),kind,shlex.quote(name),flags)
            for kind,actors in (('operators',operators),('verifiers',verifiers)) for name in actors]

def authority_regrant_replace_note(actor=None,reason=None,listed_operators=None):
    """The line beside printed re-grant commands whose flags are placeholders (finding 3).

    Empty when the restore was given both flags and neither is a placeholder. It is placed between
    the commands and the ``backup-authority`` line, so the warning still ends with its exit-status
    sentence. ``listed_operators`` is the deployment's operator list when the caller KNOWS the
    ``--actor`` was refused as the placeholder ``OPERATOR`` (nobody of that name is listed): then a
    value that WAS given is named for replacement too, not only an absent one
    (kittrial-5bb.233 finding 5).
    """
    missing=[]
    actor_placeholder=(actor is None or
                       (listed_operators is not None and actor==AUTHORITY_CHANGE_PLACEHOLDER_ACTOR
                        and actor not in set(listed_operators)))
    if actor_placeholder:missing.append('%s in --actor'%AUTHORITY_CHANGE_PLACEHOLDER_ACTOR)
    if reason is None or reason==AUTHORITY_CHANGE_PLACEHOLDER_REASON:
        missing.append('%s in --reason'%AUTHORITY_CHANGE_PLACEHOLDER_REASON)
    if not missing:return ''
    return ('Replace %s in the command(s) above before running them: these are ADDs, and a literal placeholder is '
            'refused on an add, so the audit does not count an operator named OPERATOR.\n'%' and '.join(missing))

def authority_not_regranted_placeholder(root,source,operators,verifiers,error,actor=None,reason=None):
    """The warning for a restore whose re-grant named the literal placeholder ``OPERATOR``.

    The re-grant is an ADD, and a literal placeholder is refused on an add (kittrial-5bb.229
    finding 3), so nothing was re-granted and nothing was written to the audit
    (kittrial-5bb.233 finding 5). The restore itself is complete: the same shape as a busy lock or
    a damaged audit, so it names what was not re-granted, the commands to do it by hand - with the
    placeholder flagged for replacement - and the exit status.
    """
    import shlex
    named=[]
    if operators:named.append('operators (--restore-operators): '+', '.join(operators))
    if verifiers:named.append('verifiers (--restore-verifiers): '+', '.join(verifiers))
    commands=authority_regrant_commands(root,operators,verifiers,actor,reason)
    return ('WARNING: the restore is complete, but deployment authority the backup records was NOT re-granted: '
            '%s. %s A re-grant is an ADD, and the literal placeholder is refused on an add, so it does not record '
            'an operator named OPERATOR. Do not repeat the restore; re-grant them with:\n  %s\n%sCompare what the '
            'backup records with this installation:\n  admin.py --root %s backup-authority %s\nrestore-new exits '
            '%d: the restore is complete, but the authority above was NOT re-granted.'
            %('; '.join(named),error,'\n  '.join(commands),
              authority_regrant_replace_note(actor,reason,listed_operators=()),
              shlex.quote(str(root)),shlex.quote(source),RESTORE_AUTHORITY_NOT_REGRANTED))

def authority_not_regranted_damaged_audit(root,source,operators,verifiers,error,actor=None,reason=None):
    """The warning for a restore whose re-grant a DAMAGED authority-changes audit refused.

    The restore is complete; nothing was re-granted and nothing was written to the audit. The
    recovery is the one the audit's own refusal names (move the file aside, then re-grant), so
    this says that instead of the busy-lock remedy of retrying the command.
    """
    import shlex
    named=[]
    if operators:named.append('operators (--restore-operators): '+', '.join(operators))
    if verifiers:named.append('verifiers (--restore-verifiers): '+', '.join(verifiers))
    commands=authority_regrant_commands(root,operators,verifiers,actor,reason)
    return ('WARNING: the restore is complete, but deployment authority the backup records was NOT re-granted: '
            '%s. The authority-changes audit refuses an ADD while it is damaged: %s Do not repeat the restore; '
            'move the damaged file aside, then re-grant them with:\n  %s\n%sCompare what the backup records with '
            'this installation:\n  admin.py --root %s backup-authority %s\nrestore-new exits %d: the restore is '
            'complete, but the authority above was NOT re-granted.'
            %('; '.join(named),error,'\n  '.join(commands),authority_regrant_replace_note(actor,reason),
              shlex.quote(str(root)),shlex.quote(source),RESTORE_AUTHORITY_NOT_REGRANTED))

def authority_not_regranted(root,source,operators,verifiers,actor=None,reason=None):
    """The warning for a restore whose authority merge was refused by a busy lock.

    One block for both lists, ending with the exit status, so it can be printed as the last
    thing the restore says. Every command is shell-quoted as printed.
    """
    import shlex
    named=[]
    if operators:named.append('operators (--restore-operators): '+', '.join(operators))
    if verifiers:named.append('verifiers (--restore-verifiers): '+', '.join(verifiers))
    commands=authority_regrant_commands(root,operators,verifiers,actor,reason)
    # Not the refusal's own text: it says to run the command again, and a second
    # restore-new into this destination is refused because the destination now exists.
    return ('WARNING: the restore is complete, but deployment authority the backup records was NOT re-granted: '
            '%s. Another change to deployment.private.json held its lock (%s) for more than %d s. Do not repeat '
            'the restore; re-grant them with:\n  %s\n%sCompare what the backup records with this installation:\n'
            '  admin.py --root %s backup-authority %s\nrestore-new exits %d: the restore is complete, but the authority '
            'above was NOT re-granted.'
            %('; '.join(named),REVIEW_WRITES_LOCK,DEPLOYMENT_LOCK_WAIT_SECONDS,'\n  '.join(commands),
              authority_regrant_replace_note(actor,reason),shlex.quote(str(root)),shlex.quote(source),
              RESTORE_AUTHORITY_NOT_REGRANTED))

def backup_authority(root,source):
    """Read only: the deployment authority a project backup records against this installation.

    The same complete sidecar ``restore-new`` would use (the canonical one, else the durable
    last-complete copy). For each list: what the backup records, what this installation
    lists now, and the recorded entries it does not list, which ``--restore-operators`` /
    ``--restore-verifiers`` (or ``operators add`` / ``verifiers add``) would re-grant.

    Three cases that once all read as empty lists are told apart (kittrial-5bb.145): a name
    with no backup is refused; a backup whose sidecar copies exist but none is usable is
    refused, naming each copy and why; a backup with no sidecar at all says so in ``note``.
    A copy passed over for the fallback is listed in ``unusable``.
    """
    validate_name(source)
    if not (root/'backups'/source).is_dir():
        raise ValueError('No such backup: backups/%s does not exist. Check the project name '
                         '(`backup-status` lists the backups this installation has).'%source)
    # Exactly what restore-new decides (kittrial-5bb.150/152): the same outcome, from the
    # same copy. A symlinked copy the restore never reaches (the last-complete copy behind a
    # good canonical one) is only listed as unusable.
    outcome,path,data,damaged=sidecar_outcome(root,source)
    if outcome=='refuse':
        raise ValueError('The coordination sidecar of backup %s is damaged: %s. What this backup records '
                         'cannot be read, so no operator or verifier list from it can be trusted.'
                         %(source,'; '.join('%s: %s'%(copy.relative_to(root).as_posix(),problem) for copy,problem in damaged)))
    def compare(recorded,listed):
        return {'recorded':recorded,'listed_here':sorted(listed),
                'not_listed_here':[item for item in recorded if item not in listed]}
    result={'project':source,
            'sidecar':None if path is None else path.relative_to(root).as_posix(),
            'operators':compare([] if data is None else validate_coordination_operators(data.get('operators')),
                                operators(root)),
            'verifiers':compare([] if data is None else validate_coordination_operators(data.get('verifiers'),'verifiers'),
                                verifiers(root))}
    if damaged:
        result['unusable']=[{'copy':copy.relative_to(root).as_posix(),'problem':problem} for copy,problem in damaged]
    if path is None:
        result['note']=('This backup has no coordination sidecar (a legacy backup): it records no operators '
                        'or verifiers.')
    return result

def record_store_path(state):
    """The HTTP record store beside the service state document (``http_auth.Store``)."""
    from http_auth import RECORD_STORE_SUFFIX
    state=Path(state)
    return state.with_name(state.name+RECORD_STORE_SUFFIX)

def existing_record_store(state):
    """Open the EXISTING record store beside the EXISTING service state document.

    ``http_auth.RecordStore`` is the running service's write path: its constructor runs
    ``_ensure()``, which creates the parent directory and the SQLite file. That is exactly
    the wrong failure mode for an operator command - a typo in ``--state`` fabricates an
    empty store beside it, reports a successful reset (rc=0) and leaves the real store
    pinned, so the operator sees success and no effect. This guard therefore requires the
    state document AND its sidecar to already exist, and proves the sidecar really is a
    record store by opening it read-only (``mode=ro`` cannot create a missing file) before
    the service's own open path runs. Nothing is created here; ``ValueError`` names the
    missing path.
    """
    import sqlite3
    from http_auth import RecordStore
    document=Path(state)
    path=record_store_path(document)
    if not document.is_file():
        raise ValueError('No HTTP service state document at '+str(document)+': refusing to '
                         'create one. Point --state at the running service\'s real --state path.')
    if not path.is_file():
        raise ValueError('No record store at '+str(path)+': refusing to create one. The store '
                         'is created by the HTTP service itself; check --state.')
    try:
        probe=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
    except sqlite3.Error as error:
        raise ValueError('Cannot read the record store at '+str(path)+' (not a SQLite store): '
                         +str(error))
    try:
        tables={row[0] for row in probe.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error as error:
        raise ValueError('Cannot read the record store at '+str(path)+': '+str(error))
    finally:
        probe.close()
    if 'records' not in tables:
        raise ValueError('The file at '+str(path)+' is not an HTTP record store (no records '
                         'table): refusing to create one over it.')
    return RecordStore(path),document,path

def record_store_reset(state):
    """Operator recovery for the service record store's monotone auth clock.

    Auth expiry is ``max(raw now, high_water)``; after a forward jump that is later
    corrected, ``high_water`` stays ahead until the raw clock passes it, so every
    session, credential and reset value issued in that period is stamped on the pinned
    timeline and lives late. This sets the floor to the corrected clock
    (``http_auth.RecordStore.reset_high_water``) and keeps ``jump_credit``, so records
    already ageing on the confirmed timeline keep their real expiry. The matching
    operation-journal command is ``admin.py journal <PROJECT> --reset-high-water``.
    The state document and its record store must already exist; a missing path is
    refused instead of being created (``existing_record_store``).
    """
    store,document,path=existing_record_store(state)
    report={'state':str(document),'record_store':str(path),
            'high_water':store.reset_high_water()}
    report['stats']=store.stats()
    return report

def record_store_stats(state):
    """Inspection: the EXISTING store's clock state and record counts, no clock change.

    The same guard as the reset path, so an inspection cannot create a store either.
    """
    store,document,path=existing_record_store(state)
    return {'state':str(document),'record_store':str(path),'stats':store.stats()}

# ---------------------------------------------------------------------------
# Confined contributor keys (kittrial-5bb.89).
#
# The endpoint takes its HTTP authority from its own launch flags and enforces every
# authority rule in the kit, so those rules bind only a caller who cannot choose the
# remote command. `ssh_forced_command.py` is the authorized_keys `command=` wrapper that
# makes that true for a contributor key; this helper prints the exact lines to install.
# ---------------------------------------------------------------------------

# One plain public key line is accepted; anything else (options, a private key, several
# keys) is refused rather than concatenated into a line nobody can audit.
AUTHORIZED_KEY_TYPES=('ssh-ed25519','ssh-rsa','ecdsa-sha2-nistp256','ecdsa-sha2-nistp384',
                      'ecdsa-sha2-nistp521','sk-ssh-ed25519@openssh.com',
                      'sk-ecdsa-sha2-nistp256@openssh.com','ssh-dss')
# `restrict` comes first: OpenSSH documents it as switching off pty, port forwarding, agent
# forwarding, X11 forwarding *and* the user rc file (~/.ssh/rc), so a capability OpenSSH adds
# later is off for this key by default rather than granted until someone edits this list. The
# explicit no-* options are redundant with `restrict`; keep them so a reader can see exactly
# what the entry closes. An sshd too old to recognize `restrict` refuses the entire key line;
# these options are not a compatibility fallback.
CONTRIBUTOR_KEY_OPTIONS=('restrict','no-pty','no-port-forwarding','no-agent-forwarding',
                         'no-X11-forwarding')
# The character class --root, the kit directory and --python must all satisfy: sshd hands
# `command=` to the account shell, so anything a shell would expand (`$`, backtick, `;`, `|`,
# `&`, `(`, `)`), any whitespace and any quote must never reach the printed line. A bare
# interpreter name (`python3`) or an absolute path are the only two accepted shapes.
AUTHORIZED_KEY_PATH=re.compile(r'/[A-Za-z0-9_./-]+')
AUTHORIZED_KEY_PYTHON=re.compile(r'(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|/[A-Za-z0-9_./-]+)')
# The flags the contributor line runs the interpreter with: -E ignores PYTHON* environment
# variables and -s drops the user site directory. Not -I, which also removes the script's own
# directory from sys.path and would stop the kit's modules importing each other.
AUTHORIZED_KEY_PYTHON_FLAGS=('-E','-s')
OPERATOR_KEY_NOTE=('Unrestricted service-account shell access: this key can run admin.py, bd '
                   'and anything else the account can. It is deliberately not confined. '
                   'Grant it only to an allowlisted operator.')

def public_key_line(text,source='key file'):
    """The one plain public-key line in `text` as (type, base64 body, comment).

    A line that already carries authorized_keys options, a private key, a second key line
    or no key at all is refused: the helper must never nest a `command=`, grant more than
    the one key the operator read, or silently ignore a key the operator did not see.
    """
    found=None
    for raw in str(text).splitlines():
        line=raw.strip()
        if not line or line.startswith('#'):continue
        if 'PRIVATE KEY' in line:
            raise ValueError('%s: that is a private key; install only its .pub public key'%source)
        parts=line.split()
        if len(parts)<2 or parts[0] not in AUTHORIZED_KEY_TYPES:
            raise ValueError('%s: expected one plain public key line (<type> <base64> [comment]); '
                             'remove any authorized_keys options and pass exactly one key'%source)
        if found is not None:
            raise ValueError('%s: expected exactly one public key line but found a second one; '
                             'pass one key per entry, one entry per key'%source)
        try:payload=base64.b64decode(parts[1],validate=True)
        except Exception:
            raise ValueError('%s: the key body is not valid base64'%source) from None
        if not payload:
            raise ValueError('%s: the key body is empty'%source)
        found=(parts[0],parts[1],' '.join(parts[2:]))
    if found is None:
        raise ValueError('%s: no public key line found'%source)
    return found

def _authorized_key_path(value,label):
    text=str(value)
    if not AUTHORIZED_KEY_PATH.fullmatch(text):
        raise ValueError('%s must be an absolute Linux path without spaces or quotes to be '
                         'usable inside an authorized_keys command='%label)
    return text

def default_authorized_key_python():
    """The interpreter the contributor line runs: this interpreter, else `/usr/bin/python3`.

    Absolute on purpose. A bare `python3` is resolved by the account shell through PATH,
    which PermitUserEnvironment or an AcceptEnv forwarding the caller's PATH can move, so
    the printed line names the interpreter the deployment actually tested. Inside an
    office installation the path goes through `install/current`, so an upgrade moves the
    line with the service instead of leaving it on the release that printed it
    (kittrial-5bb.182).
    """
    executable=getattr(sys,'executable','') or ''
    if executable.startswith('/') and AUTHORIZED_KEY_PYTHON.fullmatch(executable):
        return str(install_current_path(executable))
    return '/usr/bin/python3'

def _authorized_key_python(value):
    """One bare interpreter name (`python3`) or absolute path - never a name plus flags.

    The same character class as --root and the kit directory. sshd hands `command=` to the
    account shell, so `--python '$(touch${IFS}/tmp/canary)python3'` would run the substitution
    on every connection; a value outside this class is refused rather than printed. The
    authorized-keys command separately verifies absolute paths; bare names stay unresolved
    until the server account shell resolves them through PATH at connection time.
    """
    text=str(value)
    if not AUTHORIZED_KEY_PYTHON.fullmatch(text):
        raise ValueError('--python must be one interpreter name or absolute path using only '
                         'letters, digits, dot, underscore, dash and slash, to be usable '
                         'inside an authorized_keys command=')
    return text

AUTHORIZED_KEY_PYTHON_REFUSAL='--python path must be an executable Python 3.10+ interpreter.'

def _verified_authorized_key_python(value):
    text=_authorized_key_python(value)
    if not text.startswith('/'):
        return text
    if not os.path.isfile(text) or not os.access(text,os.X_OK):
        raise ValueError(AUTHORIZED_KEY_PYTHON_REFUSAL)
    try:
        result=subprocess.run(
            [text,'-c','import sys; print("%d.%d" % (sys.version_info[0], sys.version_info[1]))'],
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            text=True,timeout=3,check=False)
    except (OSError,subprocess.SubprocessError,UnicodeError):
        raise ValueError(AUTHORIZED_KEY_PYTHON_REFUSAL) from None
    output=result.stdout if isinstance(result.stdout,str) else ''
    version=re.fullmatch(r'(\d+)\.(\d+)\s*',output) if len(output)<=32 else None
    if result.returncode!=0 or version is None or tuple(map(int,version.groups()))<(3,10):
        raise ValueError(AUTHORIZED_KEY_PYTHON_REFUSAL)
    return text

def _authorized_key_comment(comment):
    text=str(comment)
    if any(character in text for character in '\0\r\n'):
        raise ValueError('--comment must be one line without control characters')
    return text.strip()

#: What a bound line's comment carries, so that authorized_keys can be read by eye.
KEY_PROJECTS_COMMENT='orchestra-projects='
#: The principal a bound line names, in the same comment (kittrial-5bb.194).
KEY_PRINCIPAL_COMMENT='orchestra-principal='

def key_projects(root,names):
    """The projects a key is to be bound to, checked: names of this runtime's projects, none twice.

    A name that is no project would bind the key to nothing, and a typo is the likely
    reason, so it is refused here and not printed (kittrial-5bb.193).
    """
    projects=[]
    for name in names or []:
        validate_name(name)
        if name in projects:raise ValueError('--project names %s twice'%name)
        if not (project_dir(Path(root),name)/'.beads/metadata.json').is_file():
            raise ValueError('--project %s: no such project in this runtime. A key bound to a name that is not '
                             'a project reaches nothing; create the project first, or check the name'%name)
        projects.append(name)
    return projects

def key_principal(value):
    """The principal a key is to name, checked (kittrial-5bb.194, rule 2).

    A lane, spelled `lane:NAME` or `person:NAME` (the coordinator decision of 2026-10-08:
    the two prefixes are different principals). One token with no space because the value is
    an argument of the authorized_keys command line. ``--principal`` is an append argument,
    so a value given twice is refused rather than silently taking the last.
    """
    if isinstance(value,list):
        if len(value)>1:
            raise ValueError('--principal names %s twice; a key may name at most one principal'
                             %', '.join(str(item) for item in value))
        value=value[0] if value else None
    if value is None:return None
    from sessions import valid_principal
    return valid_principal(value,'--principal')

def authorized_key_lines(root,kit,key_type,key_body,key_comment='',comment=None,python=None,projects=(),principal=None):
    """The exact contributor (confined) and operator (unrestricted) authorized_keys lines.

    The contributor line runs `ssh_forced_command.py` - under an absolute interpreter with
    `-E -s` - with the deployment's fixed root and the endpoint path, plus the options that
    close the interactive, forwarding, agent, X11 and user-rc paths. The operator line is the
    bare key: an operator needs the service account's shell for the host commands, and
    pretending otherwise would be a false guarantee.
    """
    root=_authorized_key_path(root,'--root')
    kit=_authorized_key_path(kit,'the kit directory')
    python=_authorized_key_python(default_authorized_key_python() if python is None else python)
    endpoint=kit+'/endpoint.py'
    wrapper=kit+'/ssh_forced_command.py'
    text=_authorized_key_comment(comment) if comment is not None else key_comment
    if any(character in text for character in '\0\r\n'):
        raise ValueError('the key comment must be one line without control characters')
    key=' '.join(part for part in (key_type,key_body,text) if part)
    bound=tuple(part for name in projects for part in ('--project',name))
    if principal is not None:
        bound=bound+('--principal',principal)
    command=' '.join((python,)+AUTHORIZED_KEY_PYTHON_FLAGS+(wrapper,'--root',root,
                                                           '--endpoint',endpoint)+bound)
    # The bound line says in its comment what it is bound to; the operator line stays the bare key.
    marks=[]
    if projects:marks.append(KEY_PROJECTS_COMMENT+','.join(projects))
    if principal is not None:marks.append(KEY_PRINCIPAL_COMMENT+principal)
    bound_key=' '.join(part for part in (key_type,key_body,text,*marks) if part) if marks else key
    contributor='command="%s",%s %s'%(command,','.join(CONTRIBUTOR_KEY_OPTIONS),bound_key)
    return {'root':root,'kit':kit,'endpoint':endpoint,'wrapper':wrapper,'python':python,
            'python_flags':list(AUTHORIZED_KEY_PYTHON_FLAGS),
            'contributor_options':list(CONTRIBUTOR_KEY_OPTIONS),
            'contributor':contributor,'operator':key}

def _key_line_options(line):
    """Split one authorized_keys line into (options text, the rest), as sshd reads it.

    Options end at the first blank outside double quotes; inside quotes a backslash keeps
    the next quote. A line that begins with a key type has no options.
    """
    first=line.split(None,1)[0]
    if first in AUTHORIZED_KEY_TYPES:return '',line
    quoted=False;index=0
    while index<len(line):
        character=line[index]
        if character=='\\' and quoted and index+1<len(line) and line[index+1]=='"':index+=2;continue
        if character=='"':quoted=not quoted
        elif character in ' \t' and not quoted:break
        index+=1
    if quoted:raise ValueError('a quote is not closed')
    return line[:index],line[index:].strip()

def _key_line_command(options):
    """The value of ``command=`` among a line's options, or None."""
    parts=[];current='';quoted=False;index=0
    while index<len(options):
        character=options[index]
        if character=='\\' and quoted and index+1<len(options) and options[index+1]=='"':
            current+='"';index+=2;continue
        if character=='"':quoted=not quoted
        elif character==',' and not quoted:parts.append(current);current='';index+=1;continue
        else:current+=character
        index+=1
    parts.append(current)
    for part in parts:
        name,equals,value=part.partition('=')
        if equals and name.strip().lower()=='command':return value
    return None

def _realpath_or_self(path):
    """os.path.realpath that answers the path unchanged when the name cannot even be asked."""
    try:
        return Path(os.path.realpath(str(path)))
    except (OSError, ValueError):
        return Path(str(path))

def _wrapper_exists(wrapper):
    """Whether the wrapper path names anything, without raising on a NUL or an over-long name.

    A RELATIVE wrapper path is not asked at all (r4 item 2): stat would answer by the
    caller's directory, so the listing's missing flag would differ by directory. The path
    is a key line's POSIX text, judged with posixpath on every host (kittrial-5bb.265
    item 4 - the Windows fixtures write C:/ spellings that ntpath and posixpath both
    read as absolute, and the //?/C:/ spelling likewise; the isabs calls here stay
    POSIX because sshd syntax is POSIX, not because the host is).
    """
    if not posixpath.isabs(str(wrapper)) or str(wrapper).startswith('~') or len(str(wrapper)) > 512:
        return False
    try:
        return Path(wrapper).is_file()
    except (OSError, ValueError):
        return False

def key_line(line,root,kit):
    """What one line of authorized_keys is, for this runtime and this kit; None for a blank or # line.

    Read only. ``kind`` is ``bound`` (this kit's forced command with projects), ``confined``
    (the forced command with none: any project), ``unrestricted`` (no command: the account's
    shell), ``other-command`` (a command that is not the kit's wrapper; said, not judged),
    ``over-long`` (a ``command=`` longer than ``AUTHORIZED_KEY_COMMAND_MAX`` characters, whose
    tokens were not read at all; the wrapper serves it as printed) or ``unreadable``.
    """
    import shlex
    text=line.strip()
    if not text or text.startswith('#'):return None
    try:
        options,rest=_key_line_options(text)
        parts=rest.split(None,2)
        if len(parts)<2 or parts[0] not in AUTHORIZED_KEY_TYPES:raise ValueError('no public key after the options')
        body=base64.b64decode(parts[1],validate=True)
        if not body:raise ValueError('the key body is empty')
    except Exception as error:
        return {'kind':'unreadable','reason':str(error)[:120]}
    entry={'key_type':parts[0],
           'fingerprint':'SHA256:'+base64.b64encode(hashlib.sha256(body).digest()).decode('ascii').rstrip('='),
           'comment':parts[2] if len(parts)>2 else ''}
    # kittrial-5bb.218 finding 1: the options a line carries are part of what it may do -
    # the kit prints `restrict` first (and the four no-* options after it, so a stock sshd
    # that predates restrict still gets them), and a line with this kit's command but
    # WITHOUT them keeps port forwarding and a pty open to that key. Report both shapes:
    # 'restrict' alone, the four no-* options, both, or neither.
    lowered=[word.strip().lower() for word in options.split(',')]
    entry['restrict']='restrict' in lowered
    entry['no_forwarding_options']=all(option in lowered
                                       for option in ('no-pty','no-port-forwarding',
                                                      'no-agent-forwarding','no-x11-forwarding'))
    entry['confined_options']=bool(entry['restrict'] or entry['no_forwarding_options'])
    command=_key_line_command(options)
    if command is None:
        entry['kind']='unrestricted'
        return entry
    # kittrial-5bb.265 r2 item 2: a bound on the RAW COMMAND TEXT, before shlex - Python
    # 3.10's shlex.split is quadratic in one long word (400,000 characters: 5.8 s alone),
    # so a 1 MB line of 200,000 path components cost ~40 s before any of the kit's own
    # code ran. A longer command is group two at once and no token work happens on it.
    # kittrial-5bb.269 item 4: it has its OWN kind, not `other-command` - a line the kit
    # printed with very many projects IS this kit's wrapper, and this kit and the wrapper put
    # no bound on how many --project flags a line may carry, so such a line is served as
    # printed; the listing only did not read its tokens (item 6).
    if len(command) > AUTHORIZED_KEY_COMMAND_MAX:
        entry['kind']='over-long'                        # group two: not judged at all
        entry['needs_shell'] = False
        entry['relative_path'] = True
        entry['foreign_invocation'] = True
        return entry
    try:tokens=shlex.split(command)
    except ValueError:tokens=[]
    at=next((index for index,token in enumerate(tokens) if token.rsplit('/',1)[-1]=='ssh_forced_command.py'),None)
    if at is None:
        entry['kind']='other-command'
        return entry
    wrapper=tokens[at]
    # kittrial-5bb.265 item 5 + r2 item 2: the wrapper-path bound, applied before any
    # path work on the tokens that remain (the raw-text bound above already refused the
    # megabyte shapes; this one catches a short command naming one very long path).
    if len(wrapper) > 512:
        entry['needs_shell'] = False
        relative_path = True
        entry['relative_path'] = relative_path
    else:
        # kittrial-5bb.250 r3 item 4, THE RULE: a command is decided only when it needs no
        # shell at all. A whitelist of plain characters decides that - letters, digits and the
        # few punctuation marks an authorized_keys command never needs beyond them - because a
        # blacklist always misses one more thing the shell treats specially (&, #, a glob, an
        # assignment, quotes). Relative means NOT ABSOLUTE (r3 item 3): './x' and 'dir/x' were
        # resolved against the caller's directory and wrongly decided; a leading ~ or $ is
        # relative here too. Both put the line in group two, hint None.
        plain=set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.+/=,: ')
        entry['needs_shell']=any(character not in plain for character in command)
        relative_path=(not posixpath.isabs(wrapper) or wrapper.startswith('~'))
        entry['relative_path']=relative_path
    # kittrial-5bb.250 r5 item 1, THE RULE final: group one only when the command is
    # EXACTLY the shape authorized_key_lines prints - taken from that function's own
    # constants, so the preview and the printer cannot drift. One ABSOLUTE interpreter
    # path (any name: the preview trusts the first word to be the interpreter the kit
    # printed), then zero or more of the two words -E and -s EACH ALONE (no other flag,
    # no combined -Es, no -W value that swallows the wrapper), then this kit's wrapper by
    # absolute path as the NEXT word - or the wrapper path as the first word. Everything
    # else - -W X, -X, -i, -Esi, a bare interpreter name - is group two: -W takes the
    # wrapper path as its own value and what follows runs instead, -i makes Python run
    # what stdin says once the wrapper has refused.
    def _printed_invocation(prefix):
        if not prefix:
            return True                                   # the wrapper invoked directly
        # kittrial-5bb.265 item 2, the coordinator's preference: EXACTLY the printed
        # flags - both -E and -s, alone, in the printed order - so a line without -E (which
        # obeys PYTHONPATH if sshd passes the environment) and any other flag shape is
        # group two. A bare interpreter name (authorized-keys --python NAME) is group two
        # too: the first word must be the absolute path the kit prints, and the docs say so.
        if prefix[1:] != list(AUTHORIZED_KEY_PYTHON_FLAGS):
            return False
        # A key line's command is POSIX text whatever the host: posixpath, not os.path, so that
        # /usr/bin/python3 is absolute on every platform (ntpath.isabs changed in Python 3.13).
        return posixpath.isabs(prefix[0]) and not prefix[0].startswith('~')
    prefix=tokens[:at]
    entry['foreign_invocation']=not _printed_invocation(prefix)
    values={'--root':[],'--endpoint':[],'--python':[],'--project':[],'--principal':[]};unknown=[]
    arguments=tokens[at+1:];index=0
    while index<len(arguments):
        flag,equals,joined=arguments[index].partition('=')
        if flag in values and equals:values[flag].append(joined)
        elif flag in values and index+1<len(arguments) and not arguments[index+1].startswith('-'):
            index+=1;values[flag].append(arguments[index])
        else:unknown.append(arguments[index])
        index+=1
    here=Path(os.path.realpath(str(kit)))
    endpoints=values['--endpoint'] or [wrapper.rsplit('/',1)[0]+'/endpoint.py']
    # The wrapper's argparse takes the LAST --root when the line names it twice, so that is the
    # root it will actually read its setting from (kittrial-5bb.196 review, item 2): the listing
    # must decide by the same one. A RELATIVE --root is resolved by the wrapper against its
    # own directory at run time, so this preview does not decide it (r4 small-things).
    line_root=values['--root'][-1] if values['--root'] else None
    relative_root=line_root is not None and (not posixpath.isabs(line_root) or line_root.startswith('~'))
    principals=values['--principal']
    entry.update({
        # A line bound to a principal is bound, not merely confined (kittrial-5bb.194 review,
        # finding 3): the summary counts the binding and the notes name both kinds.
        'kind':'bound' if (values['--project'] or principals) else 'confined',
        'projects':values['--project'],
        # Slice 2 of the design adds --principal; the field is here so that the shape of the
        # listing does not change with it.
        'principal':principals[0] if principals else None,
        'root':line_root,'wrapper':wrapper,'endpoints':endpoints,
        # A line names its wrapper and endpoint by path. One printed by an earlier release of an
        # office installation still runs THAT release's kit, which knows none of the rules of
        # this one, for as long as its folder is there (the design, Migration, step 6).
        'other_kit':(relative_path
                     or _realpath_or_self(wrapper)!=here/'ssh_forced_command.py'
                     or any(_realpath_or_self(endpoint)!=here/'endpoint.py' for endpoint in endpoints)),
        'other_root':line_root is None or relative_root
                     or _realpath_or_self(line_root)!=_realpath_or_self(str(root)),
        # A path with a NUL or an over-long name makes any stat raise (r3 item 7), and a
        # RELATIVE path would be stat-ed against the caller's directory (r4 item 2): both
        # answer safely - not there, one line, not a dead preview and not a
        # directory-dependent fact.
        'missing':relative_path or not _wrapper_exists(wrapper),
        'unknown_arguments':unknown})
    # It is this kit today and names its release folder: after the next upgrade it is another kit.
    link=install_current_link(here)
    entry['names_release']=bool(link is not None and not entry['other_kit'] and not relative_path
                                and not all(str(path).startswith(str(link)+'/') for path in [wrapper,*endpoints]))
    entry['unknown_projects']=([name for name in values['--project']
                               if not re.fullmatch(r'[a-z][a-z0-9]{1,23}',name)
                               or not (Path(root)/'projects'/name/'.beads/metadata.json').is_file()]
                              if not entry['other_root'] else [])
    if principals:
        # A repeated principal would be served as the last one while the listing showed the
        # first; an ill-formed one refuses every request of that key. Both go under attention.
        from sessions import PRINCIPAL as PRINCIPAL_FORM
        entry['principal_repeated']=len(principals)>1
        entry['principal_ill_formed']=any(not isinstance(item,str) or not PRINCIPAL_FORM.fullmatch(item)
                                          for item in principals)
    if values['--project'] and len(values['--project'])!=len(set(values['--project'])):
        # A project named twice (``--project pa --project pa``) is refused by the wrapper, as
        # a repeated principal is; the listing must say so too (kittrial-5bb.223, finding 6).
        entry['project_repeated']=True
    return entry

def authorized_keys_listing(root,file=None):
    """Every line of an authorized_keys file and what it may do here. Reads; never writes.

    The kit cannot audit sshd's file, only read it (kittrial-5bb.193): which keys have the
    account's shell, which are confined to the endpoint, which are bound to projects, and
    which point at a kit other than the installed one.
    """
    path=Path(file) if file else Path.home()/'.ssh'/'authorized_keys'
    kit=Path(__file__).resolve().parent
    # The file is read at most AUTHORIZED_KEYS_MAX_BYTES, whole lines only: it is read on every
    # `status`/`on`, and a hand-written file with thousands of unbound lines must not be read
    # whole or flood the operator's terminal (kittrial-5bb.196 review, item 5).
    # Open FIRST, judge the OPEN FILE (kittrial-5bb.250 r3 item 2, the r2 lstat pre-check
    # lost a race to a path swapped into a fifo between the two calls): O_NONBLOCK never
    # waits on a fifo, fstat judges the descriptor, and a file that is not regular is
    # refused fast instead of hanging `status` and `on` for ever.
    import stat as stat_module
    try:
        descriptor=os.open(str(path), os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0)
                           | getattr(os, 'O_CLOEXEC', 0))
    except OSError as error:
        raise ValueError('Cannot read %s: %s'%(path,error.strerror or error)) from None
    try:
        if not stat_module.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError('Cannot read %s: it is not a regular file (a directory, a fifo or '
                             'a dangling link), and this command will not wait on it'%path)
        with os.fdopen(descriptor,'rb',closefd=False) as handle:
            raw=handle.read(AUTHORIZED_KEYS_MAX_BYTES+1)
    except OSError as error:
        raise ValueError('Cannot read %s: %s'%(path,error.strerror or error)) from None
    finally:
        try: os.close(descriptor)
        except OSError: pass
    truncated=len(raw)>AUTHORIZED_KEYS_MAX_BYTES
    if truncated:
        raw=raw[:AUTHORIZED_KEYS_MAX_BYTES]
        raw=raw.rsplit(b'\n',1)[0] if b'\n' in raw else b''
    text=raw.decode('utf-8',errors='replace')
    lines=[];summary={}
    # sshd splits authorized_keys at the line feed alone, so the numbers must come from the
    # line feed alone too: str.splitlines() also cuts at U+2028, U+0085, a form feed and a
    # bare carriage return inside a line, shifting every later number against sshd's
    # (kittrial-5bb.250 F6).
    for number,raw in enumerate(text.split('\n'),1):
        entry=key_line(raw,root,kit)
        if entry is None:continue
        lines.append({'line':number,**entry})
        summary[entry['kind']]=summary.get(entry['kind'],0)+1
        # Both kinds of binding are counted and named (kittrial-5bb.194 review, finding 3):
        # `bound` counts every bound line, and `principal-bound` names the principal binding
        # on its own. The key appears only when such a line exists. An ill-formed or repeated
        # --principal is NOT counted there (kittrial-5bb.218, N5 of the .223 review): the
        # wrapper refuses every request of that key, so it is not a working binding - the
        # line stays under attention with its flag and is counted as `principal-refused`.
        if entry.get('principal') and not str(entry['principal']).startswith('-'):
            if entry.get('principal_ill_formed') or entry.get('principal_repeated'):
                summary['principal-refused']=summary.get('principal-refused',0)+1
            else:
                summary['principal-bound']=summary.get('principal-bound',0)+1
        if entry.get('confined_options') is False and entry.get('kind') in ('bound','confined'):
            summary['without-confined-options']=summary.get('without-confined-options',0)+1
    attention=[entry['line'] for entry in lines
               if entry.get('other_kit') or entry.get('missing') or entry.get('unknown_arguments')
               or entry.get('unknown_projects') or entry.get('names_release') or entry['kind']=='unreadable'
               or entry.get('principal_repeated') or entry.get('principal_ill_formed')
               or entry.get('project_repeated')
               # kittrial-5bb.218 finding 1: the lines OUTSIDE every rule of the kit belong
               # beside the stale-kit lines - an operator who reads only attention must see
               # them too, or the stale lines are all that is seen. kittrial-5bb.269 item 4:
               # an `over-long` line is here too - its tokens were not read, so it may be
               # another program OR this kit's wrapper, and it must not pass unseen.
               or entry['kind'] in ('unrestricted','other-command','over-long')
               or entry.get('other_root')
               or (entry['kind'] in ('bound','confined') and not entry['confined_options'])]
    # The installation setting that accepts bound keys only (kittrial-5bb.196, slice 4). While
    # it is on, a line that runs this kit's wrapper and names no project or no principal is
    # refused by the wrapper, so it is one more line an operator must look at: the migration
    # cleans authorized_keys by hand, and this is the command that names the lines. An
    # unrestricted key or another program does not run the wrapper and is not flagged for this.
    # A settings file that cannot be read says `unknown` (None) instead of failing this read.
    # Its warning is COLLECTED, never printed here: `status` reads the setting too and prints
    # each warning once (kittrial-5bb.196 review, item 6, the duplicated warning).
    read_warnings=[]
    try:setting=bound_keys_only(root,warnings=read_warnings)
    except (OSError,ValueError,RecursionError):setting=None
    # The three groups of kittrial-5bb.250 r2 item 3: DECIDED and refused (this kit's own
    # wrapper file and this root), NOT DECIDED and may be refused (any other wrapper or root,
    # a command that needs the shell, a relative or $HOME path - with the word in the wrapper
    # file said as a hint), and refused before the setting either way. A line of another kit
    # is served by the wrapper it names; whether that wrapper knows the setting is a hint in
    # its first 64 KiB, never a decision.
    def _unbound(entry):
        return (entry.get('kind') in ('bound','confined')
                and (not entry.get('projects') or not entry.get('principal')))
    here=Path(os.path.realpath(str(kit)))
    _wrapper_hint_cache={}
    def _wrapper_names_setting(wrapper):
        """Whether a wrapper file OUTSIDE this kit carries the word 'bound_keys_only' in its
        first 64 KiB - a HINT about the kit that serves the line, never a decision
        (kittrial-5bb.250 r2 item 3: a word in a comment made a served line read refused).

        Read once per distinct real path per run (item 2: 3,000 lines naming one wrapper
        opened it 2,505 times); the file is OPENED first and the descriptor judged - a
        fifo is opened non-blocking and never read, a symlink not followed (item 1) - and
        a relative path is never asked, which would be resolved against the caller's
        directory (item 2).
        """
        if str(wrapper) in _wrapper_hint_cache:
            return _wrapper_hint_cache[str(wrapper)]
        hint=None
        if (posixpath.isabs(str(wrapper)) and not str(wrapper).startswith('~')
                and len(str(wrapper)) <= 512):
            # Open FIRST, judge the OPEN FILE (r3 item 2): between an lstat and an open the
            # path can become a fifo, and the review's race hung status in 2 of 5 runs.
            # O_NONBLOCK never waits on a fifo, O_NOFOLLOW refuses a symlinked wrapper, and
            # fstat judges the descriptor that was opened - not the path again. A path with
            # a NUL or an over-long name is one unreadable line, not a dead preview (r3
            # item 7): ValueError/OSError say hint None like any other unreadable file.
            import stat as stat_module
            try:
                descriptor=os.open(str(wrapper), os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0)
                                   | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
            except (OSError, ValueError):
                descriptor = -1
            if descriptor >= 0:
                try:
                    if stat_module.S_ISREG(os.fstat(descriptor).st_mode):
                        body=os.read(descriptor, 64 * 1024)
                        hint=b'bound_keys_only' in body
                except (OSError, ValueError):
                    hint=None
                finally:
                    try: os.close(descriptor)
                    except OSError: pass
        _wrapper_hint_cache[str(wrapper)]=hint
        return hint
    def _setting_decided(entry):
        """Whether THIS preview decides the line (group one; THE RULE of kittrial-5bb.250
        r3 item 4, which replaces shape-hunting).

        Decided ONLY when the command needs no shell at all (a whitelist of plain
        characters in key_line), names this kit's wrapper by an ABSOLUTE path, serves this
        root, and parses as a line of the wrapper. EVERY other line that has a command= at
        all is group two - whatever it parses as, bound included, and other programs too -
        and a line refused before the setting is refused either way (group three). Only a
        line with no command= (the account's shell) is outside the three groups.
        """
        wrapper=entry.get('wrapper')
        return (bool(wrapper) and entry.get('kind') in ('bound','confined')
                and not entry.get('other_root') and not entry.get('needs_shell')
                and not entry.get('relative_path') and not entry.get('foreign_invocation')
                and Path(os.path.realpath(wrapper))==here/'ssh_forced_command.py')
    def _refused_before_the_setting(entry):
        """Whether the wrapper refuses this line before it ever reads the setting.

        kittrial-5bb.265 item 6: a relative --endpoint and an ill-formed project name are
        refused the same way (lines 78/79 of the r5 review's table) - they are group one
        lines the wrapper will not serve, and the listing says so through the
        refused-for-another-reason sentence. kittrial-5bb.265 r2 item 1: the FORM only -
        the wrapper checks the form of a project name, not whether the project exists, so a
        WELL-FORMED unknown project (removed, or not yet created) serves exactly as a bound
        line and is in no group: unknown_projects holds both kinds, and only the ill-formed
        kind refuses before the setting. The form is [a-z][a-z0-9]{1,23}-shaped lowercase,
        matching the wrapper's own check.
        """
        import re as _re
        ill_formed_projects=[name for name in (entry.get('projects') or [])
                             if not _re.fullmatch(r'[a-z][a-z0-9]{1,23}', name)]
        return bool(entry.get('unknown_arguments') or entry.get('principal_repeated')
                    or entry.get('principal_ill_formed') or entry.get('project_repeated')
                    or ill_formed_projects
                    or (isinstance(entry.get('endpoints'), list) and any(
                        not posixpath.isabs(str(e)) for e in entry['endpoints'])))
    # The three groups of kittrial-5bb.250 r2 item 3. Group one, DECIDED and refused (or
    # to-be-refused while off): this kit's own wrapper file, this root, a command needing no
    # shell on no relative path. Group two, NOT DECIDED and MAY be refused: every other
    # wrapper or root, a command that needs the shell, a relative or $HOME path - each with
    # the word in the wrapper file said as a hint, never as a decision. Lines refused before
    # the setting are refused either way and stay named in group one's list.
    # kittrial-5bb.265 item 6: a decided line the wrapper refuses for another reason (a
    # relative --endpoint, an ill-formed project name) is group one too - refused once on -
    # even when it parses as bound, and the sentence says why.
    would_be_refused=sorted({entry['line'] for entry in lines
                             if _setting_decided(entry)
                             and (_unbound(entry) or _refused_before_the_setting(entry))})
    # Group two is every OTHER line that has a command= at all (r3 item 5): bound lines the
    # shell decides, lines of another wrapper or root, shell syntax, relative paths, and
    # lines that run another program - none of them is decided here, and no such line is
    # cut off unnamed. Only a line with no command= is outside the groups.
    decided={entry['line'] for entry in lines if _setting_decided(entry)}
    may_be_refused=sorted({entry['line'] for entry in lines
                           if ('wrapper' in entry or entry.get('kind') in ('other-command','over-long'))
                           and entry['line'] not in decided})
    would_be_refused_total=len(would_be_refused)
    would_be_refused=would_be_refused[:WOULD_BE_REFUSED_NAMED_MAX]
    would_be_refused_more=would_be_refused_total-len(would_be_refused)
    may_be_refused_total=len(may_be_refused)
    may_be_refused=may_be_refused[:WOULD_BE_REFUSED_NAMED_MAX]
    may_be_refused_more=may_be_refused_total-len(may_be_refused)
    by_line={entry['line']:entry for entry in lines}
    wrapper_hints={number:_wrapper_names_setting(by_line[number]['wrapper'])
                   for number in may_be_refused if by_line[number].get('wrapper')}
    refused_for_another_reason=[number for number in would_be_refused
                                if _refused_before_the_setting(by_line[number])]
    # kittrial-5bb.269 items 1 and 2: the refused set has TWO causes, and each sentence names
    # only the lines of the cause it states. `lacks` is the ordinary group-one line that names
    # no project or no principal; `refused_for_another_reason` is a line the wrapper refuses
    # before it ever reads the setting (a relative --endpoint, an ill-formed project name, a
    # binding named twice, an unknown argument). A BOUND line with a relative --endpoint lacks
    # neither, and an ordinary unbound line is not refused for another reason. A line beyond
    # the named cap has no cause read here, so `more_text` counts the sentence's tail.
    lacks=[number for number in would_be_refused if number not in refused_for_another_reason]
    refused=would_be_refused if setting else []
    attention=sorted(set(attention+refused))
    notes=['unrestricted: the key has this account\'s shell and is outside every rule of the kit, on every project.',
           'confined: the key runs only the endpoint and may name any project and any actor.',
           'bound: the key runs only the endpoint and only for its projects and/or its principal - the '
           '`projects` and `principal` fields say which. A principal-bound line is `bound`, not `confined`.',
           'principal-bound: counted separately for the lines that name a principal, so a line bound only to '
           'a principal is not read as merely confined. A line whose --principal is ill-formed or repeated is '
           'not counted here (the wrapper refuses every request of that key, so it is not a working binding); '
           'it is counted as principal-refused and stays under attention.',
           'principal_ill_formed: the line names a principal that is not `lane:NAME` or `person:NAME`; the '
           'wrapper refuses every request of that key. principal_repeated: the line names more than one '
           'principal (the wrapper refuses it). Both are under attention and must be reprinted.',
           'project_repeated: the line names the same project twice (`--project pa --project pa`); the '
           'wrapper refuses the line. It is under attention and must be reprinted.',
           'other_kit: the line runs a wrapper or an endpoint that is not this kit\'s file. Such a line is '
           'served by that other kit, whatever its text says: a kit older than this one binds nothing, and a '
           'kit from this design line (from bound keys only, .196, on) refuses an unbound line itself, so '
           'such a line MAY be refused - this listing does not decide it. Print the line again with this '
           'kit (authorized-keys) and replace it.',
           'names_release: the line is this kit today but names its release folder, so after the next '
           'upgrade it is other_kit. Print it again; it then goes through install/current.',
           'other_root: the line serves another runtime than --root (or names none); its projects were not looked up here.']
    def _named(numbers):
        return 'line%s %s'%('s' if len(numbers)!=1 else '',', '.join(str(number) for number in numbers))
    # kittrial-5bb.218 finding 1: why each out-of-rule line is in attention, in words, so
    # the list is never read without its reasons. The operator's own full-shell key is
    # NORMAL on most installs: the reason says so rather than leaving the line out.
    by_line={entry['line']:entry for entry in lines}
    def _out_of_rule_reasons():
        reasons=[]
        unrestricted=[e['line'] for e in lines if e['kind']=='unrestricted']
        other_command=[e['line'] for e in lines if e['kind']=='other-command']
        over_long=[e['line'] for e in lines if e['kind']=='over-long']
        no_restrict=[e['line'] for e in lines
                     if e['kind'] in ('bound','confined') and not e['confined_options']]
        other_root=[e['line'] for e in lines if e.get('other_root')]
        if unrestricted:
            reasons.append('%s: unrestricted - the account\'s full shell. The operator\'s own key is '
                           'normally exactly this on most installs; every other such line can run '
                           'anything the account can.'%_named(unrestricted))
        if other_command:
            reasons.append('%s: a command that is another program or a shell, not this kit\'s wrapper - '
                           'outside every rule of this kit (judged by what runs, not by its '
                           'text).'%_named(other_command))
        if over_long:
            # kittrial-5bb.269 items 4 and 6: this is NOT "another program" - the tokens were
            # not read, so it may be this kit's wrapper with a very long project list, which
            # the wrapper serves as printed. Nothing bounds the number of --project flags.
            reasons.append('%s: a command longer than %d characters, so this listing did not read its '
                           'tokens (no shell is run and no --project path is judged here); the wrapper serves '
                           'it as printed. Neither this kit nor the wrapper bounds how many --project flags '
                           'a line may carry, so a line the kit printed with very many projects can be this '
                           'long and still be served.'%(_named(over_long), AUTHORIZED_KEY_COMMAND_MAX))
        if no_restrict:
            reasons.append('%s: this kit\'s command WITHOUT restrict or the no-forwarding options - '
                           'port forwarding and a pty stay open to that key, which is what the kit '
                           'prints restrict for.'%_named(no_restrict))
        if other_root:
            reasons.append('%s: serves another runtime than --root - its projects were not looked up '
                           'here.'%_named(other_root))
        return reasons
    def _may_sentence(numbers, more):
        """The one group-two sentence: _may_sentence_for is the single source, so the
        listing, status and on cannot drift (kittrial-5bb.265 item 3 - this body was a
        second copy of it)."""
        return _may_sentence_for(numbers, more)
    more_text=' and %d more'%would_be_refused_more if would_be_refused_more else ''
    if setting:
        # Each cause is stated with ITS OWN line numbers (kittrial-5bb.269 item 2): an
        # ordinary unbound line must not be named as refused "for another reason" just
        # because some other line is, and a bound line refused for another reason must not
        # be named as lacking a project or a principal.
        said=[text for numbers,text in
              ((lacks,'%s that lack%s a project or a principal'
                      %(_named(lacks),'s' if len(lacks)==1 else '')),
               (refused_for_another_reason,'%s that the wrapper refuses for another reason'
                      %_named(refused_for_another_reason))) if numbers]
        notes.append('bound_keys_only: this installation accepts bound keys only, so the forced command refuses '
                     '%s%s. Print each such line again with authorized-keys --project ... --principal ... and '
                     'replace it. %s.'
                     %(' and '.join(said) if said else 'no line of this kit and this root',
                       more_text if said else '',
                       _may_sentence(may_be_refused, may_be_refused_more)))
    else:
        # The preview before `on` (kittrial-5bb.196 review, item 4c): with the setting off nothing
        # is refused, but the operator must see what turning it on would cut off, all at once.
        # Only the lines that LACK a project or a principal are named in this sentence; a line
        # the wrapper refuses for another reason is named by the sentence below, with its own
        # numbers (kittrial-5bb.269 item 1: a bound line with a relative --endpoint lacks
        # neither, so this sentence must not claim it does).
        lacking=('%s that lack%s a project or a principal'%(_named(lacks),
                                                            's' if len(lacks)==1 else '')) if lacks \
                else 'no line of this kit and this root that lacks a project or a principal'
        notes.append('would_be_refused: the setting is off, so nothing is refused today; `admin.py '
                     'bound-keys-only on --actor OPERATOR` would refuse %s%s. Print each such line again with '
                     'authorized-keys --project ... --principal ... and replace it before turning the setting '
                     'on. %s.'
                     %(lacking, more_text if lacks else '',
                       _may_sentence(may_be_refused, may_be_refused_more)))
    if refused_for_another_reason:
        # Named because `on` would still not serve them, but the SETTING is not the reason: the
        # reviewer asked for that to be said rather than implied (kittrial-5bb.196 review, item 2).
        # kittrial-5bb.265 item 6: a relative --endpoint and an ill-formed project name are
        # refused the same way (lines 78/79 of the r5 review's table) - group one lines
        # refused before the setting - and the sentence names their causes too.
        another=_named(refused_for_another_reason)
        notes.append('%s %s refused whether the setting is on or off, for another reason (a bad or unknown '
                     'argument, a binding named twice, a relative or ill-formed --endpoint, or an ill-formed '
                     '--project name); the setting is not why %s refused.'
                     %(another, 'is' if len(refused_for_another_reason)==1 else 'are',
                       'it is' if len(refused_for_another_reason)==1 else 'they are'))
    if truncated:
        notes.append('Only the first %d bytes of this file were read; the file is larger than that, so a '
                     'line beyond it was not inspected.'%AUTHORIZED_KEYS_MAX_BYTES)
    for reason in _out_of_rule_reasons():
        notes.append(reason)
    notes.append('This command reads the file and changes nothing.')
    return {'schema_version':1,'file':str(path),'root':str(root),'kit':str(kit),'lines':lines,'summary':summary,
            'attention':attention,'bound_keys_only':setting,'would_be_refused':would_be_refused,
            'would_be_refused_total':would_be_refused_total,'would_be_refused_more':would_be_refused_more,
            # Group two of kittrial-5bb.250 r2 item 3: the lines this preview does NOT decide,
            # bounded like group one, with the wrapper word said as the hint it is.
            'may_be_refused':may_be_refused,'may_be_refused_total':may_be_refused_total,
            'may_be_refused_more':may_be_refused_more,'wrapper_names_setting':wrapper_hints,
            'would_be_refused_named_max':WOULD_BE_REFUSED_NAMED_MAX,'bytes_max':AUTHORIZED_KEYS_MAX_BYTES,
            'truncated':truncated,'warnings':read_warnings,'notes':notes}

def authorized_keys_preview(root,file=None):
    """The preview tuple, or None if the file cannot be read.

    Read-only and bounded; the one place the preview is computed, so ``status``, ``on`` and the
    listing cannot disagree (kittrial-5bb.196 review, item 5). ``would_be_refused`` names at most
    ``WOULD_BE_REFUSED_NAMED_MAX`` lines and ``more`` counts the rest; ``truncated`` is true when
    the file is larger than ``AUTHORIZED_KEYS_MAX_BYTES`` and only its first part was inspected.
    The hints ride along (r4 item 2: 'once per file per run' must be true), so status and on
    make ONE listing each, not two.
    """
    try:
        listing=authorized_keys_listing(root,file)
    except (OSError,ValueError,RecursionError):
        return None
    return (listing['would_be_refused'],listing['would_be_refused_more'],listing['truncated'],
            listing['may_be_refused'],listing['may_be_refused_more'],
            listing['wrapper_names_setting'])

def authorized_keys(root,key_file,role='both',python=None,comment=None,projects=None,principal=None):
    """Print the installable lines for one public key as JSON (see authorized_key_lines).

    The kit directory is taken through the installation's `install/current` link where it
    has one: a forced command that names `releases/<ID>` keeps running the old kit after an
    upgrade while the service runs the new one, and its exact `--endpoint` string is what
    the wrapper compares the caller's config against (kittrial-5bb.182).
    """
    kit=install_current_path(Path(__file__).resolve().parent)
    for name in ('ssh_forced_command.py','endpoint.py'):
        if not (kit/name).is_file():
            raise ValueError('This kit copy has no %s; run the helper from the installed kit directory'%name)
    projects=key_projects(root,projects)
    principal=key_principal(principal)
    if (projects or principal is not None) and role=='operator':
        raise ValueError('--project and --principal bind the confined contributor line; an unrestricted operator '
                         'key has a shell and cannot be bound to projects or to a principal')
    python=_verified_authorized_key_python(default_authorized_key_python() if python is None else python)
    if role in ('contributor','both') and (not projects or principal is None) and bound_keys_only(root):
        # This installation set `bound-keys-only`: the forced command refuses such a line, so
        # printing it would hand the operator a line that cannot work (kittrial-5bb.196).
        missing=' and '.join('no %s'%name for name,given in (('--project',bool(projects)),
                                                            ('--principal',principal is not None)) if not given)
        raise ValueError('This installation accepts bound keys only (deployment.private.json '
                         'bound_keys_only is true), so a confined line must name at least one --project and one '
                         '--principal, and this one names %s. Nothing was printed; add them, or print only '
                         'the unrestricted operator line with --role operator.'%missing)
    path=Path(key_file)
    lines=authorized_key_lines(root,kit,*public_key_line(path.read_text(encoding='utf-8-sig'),str(path)),
                               comment=comment,python=python,projects=projects,principal=principal)
    payload={'schema_version':1,'root':lines['root'],'kit':lines['kit'],'endpoint':lines['endpoint'],
             'wrapper':lines['wrapper'],'python':lines['python'],
             'contributor_options':lines['contributor_options'],
             'operator_note':OPERATOR_KEY_NOTE,
             'notes':['The contributor line needs "forced_command": true in that contributor\'s '
                      'client config; without it the client sends a --root the wrapper refuses.',
                      'The confined key and that client flag are a coupled pair per contributor: '
                      'the flag without the confined entry makes the connection fail '
                      '(Permission denied 126, the account shell cannot execute the path).',
                      'Verify the operator key in a second SSH session before closing the one '
                      'used to edit authorized_keys, so a bad edit cannot lock everyone out.',
                      'Confinement binds the key to the endpoint, not to an actor: a confined key '
                      'still self-declares its actor on every request, and what it protects is the '
                      'operator-gated and reserved operations, not the actor name.',
                      'Install one entry per key: both lines are alternatives for different keys, '
                      'never two entries for the same key.',
                      'The endpoint in the contributor line goes through the installation\'s '
                      'install/current link where it has one. Put that exact path in the contributor\'s '
                      'client config: the wrapper compares it as one token, and a releases/<ID> spelling '
                      'would keep that key on the release that printed it.',
                      'A bare --python name is left unchanged and resolved through the server account\'s '
                      'PATH when SSH starts the forced command; use an absolute path to verify the '
                      'interpreter while printing the line.']}
    if projects or principal is not None:
        # Rules 1 and 2 of docs/COORDINATORS_PER_PROJECT_DESIGN.md. Only the bound line is
        # printed: the operator line is a shell, and a shell is every project.
        role='contributor'
        if projects:
            payload['projects']=projects
            payload['notes'].append(
                'This line is bound to the projects above: the endpoint refuses every request of this key '
                'that names another project, with the answer it gives for a project that does not exist. '
                'The binding is the --project arguments of the line; the comment only repeats them.')
        if principal is not None:
            payload['principal']=principal
            payload['notes'].append(
                'This line is bound to the principal above (a lane): the endpoint refuses every request of '
                'this key whose actor the project\'s registry does not give to that principal. Registering '
                'a new session under this key makes the new actor that principal\'s. The binding is the '
                '--principal argument of the line; the comment only repeats it. A lane is spelled lane:NAME '
                '(or person:NAME, which is a different principal).')
            payload['notes'].append(
                'A bound key owns no actors in the project before its first registration, so its first kit '
                'call must be session register. No other command (such as docs or ready) can precede '
                'registration or be used as a check of the key: client.py requires --actor, and the '
                'endpoint\'s principal gate refuses any actor until registered. To verify the key without '
                'registering (or without making an actor), check the line on the server with admin.py '
                '--root RUNTIME authorized-keys-list, or test client SSH access with plain ssh HOST exit or '
                'ssh -T HOST (refused on stderr with status 2 by the forced command wrapper, confirming '
                'connection and confinement).')
        bound_note='--project or --principal' if principal is not None else '--project'
        payload['notes'].extend([
            'The operator line is not printed with %s: an unrestricted key has the account\'s shell and '
            'cannot be bound. A key that already has an unrestricted or an unbound line in authorized_keys '
            'is not bound by adding this one: replace that line.'%bound_note,
            'admin.py --root RUNTIME authorized-keys-list shows every line of authorized_keys, what it is '
            'bound to and whether it still points at the installed kit.'])
    if role in ('contributor','both'):payload['contributor']=lines['contributor']
    if role in ('operator','both'):payload['operator']=lines['operator']
    print(json.dumps(payload,ensure_ascii=True,indent=2))
    if role in ('operator','both'):
        print('warning: the operator line is unrestricted service-account shell access; '+OPERATOR_KEY_NOTE,
              file=sys.stderr)

#: The adoption audit (kittrial-5bb.194, rule 2): every give-an-actor-to-a-principal a host
#: command made. The registry's owners map is written by the server (session register under a
#: bound key) and by this host command; this audit says who ran the host command, when and
#: why. Runtime-level, beside deployment.private.json, and never part of a project's
#: coordination backup.
ACTOR_ADOPTIONS_AUDIT='actor-adoptions.audit.json'
ACTOR_ADOPTIONS_SCHEMA=1
#: A short history, like review-writes.audit.json: the audit answers "who adopted whom, when,
#: and why", not "every adoption since the installation was made".
ACTOR_ADOPTIONS_MAX=200
ACTOR_ADOPTIONS_FIELDS=frozenset({'at','operator','project','actor','principal','previous','reason'})
#: A MOVE (the actor already belonged to another principal, named with --from) is marked in
#: the entry. Entries written before the marker existed are still read, so the audit stays
#: forward-compatible with this kit's own history.
ACTOR_ADOPTIONS_MOVE='moved'
ACTOR_ADOPTIONS_FIELDS_WITH_MOVE=ACTOR_ADOPTIONS_FIELDS|{ACTOR_ADOPTIONS_MOVE}

def adoption_entry(item):
    """Whether one entry has the shape ``adopt-actor`` writes (with or without the move marker)."""
    return (isinstance(item,dict) and set(item) in (ACTOR_ADOPTIONS_FIELDS,ACTOR_ADOPTIONS_FIELDS_WITH_MOVE)
            and all(isinstance(item[field],str) and item[field] for field in
                    ('at','operator','project','actor','principal','reason'))
            and (item['previous'] is None or isinstance(item['previous'],str))
            and (ACTOR_ADOPTIONS_MOVE not in item or isinstance(item[ACTOR_ADOPTIONS_MOVE],bool)))

def actor_adoptions(root,project=None):
    """The recorded adoptions, oldest first, for one project or all of them. Reads only.

    An absent file is an empty history. A file this kit cannot read as its own history is a
    refusal, not an empty history: a caller must not be told "nobody was adopted" by a
    damaged audit.
    """
    path=root/ACTOR_ADOPTIONS_AUDIT
    if not path.is_file():return []
    try:record=record_json.loads(read_regular_text(path))
    except (OSError,UnicodeError,ValueError) as error:
        raise ValueError('The actor-adoptions audit %s cannot be read: %s'%(path,error)) from None
    entries=record.get('entries') if isinstance(record,dict) and record.get('schema_version')==ACTOR_ADOPTIONS_SCHEMA else None
    if not isinstance(entries,list) or any(not adoption_entry(item) for item in entries):
        raise ValueError('The actor-adoptions audit %s is not the history this kit writes; nothing was changed'%path)
    return [item for item in entries if project is None or item['project']==project]

def principal_conflicts(root,actor,principal,exclude):
    """Other projects' owners maps that give ``actor`` to a principal other than ``principal``.

    Read before an adoption. The design (rule 2) keeps one operator list for the whole
    installation, so a name on that list must mean the same principal everywhere; a name not
    on the list may differ from project to project. A registry that cannot be read is a whole
    refusal, never "no conflict".
    """
    from sessions import owners
    found=[]
    projects=root/'projects'
    if not projects.is_dir():return found
    for entry in sorted(projects.iterdir()):
        if not entry.is_dir() or entry.name==exclude or not (entry/'.sessions.json').is_file():continue
        try:other=owners(entry).get(actor)
        except ValueError as error:
            raise ValueError('Cannot read the session registry of project %s while adopting %s: %s'
                             %(entry.name,actor,error)) from None
        if other is not None and other!=principal:found.append((entry.name,other))
    return found

def project_actor_names(root,project,path):
    """The actor names the project already holds: session registrations, owners-map keys and
    the names its tracker rows use.

    Read before an adoption so that a name that appears nowhere in the project is refused
    rather than adopted into a fictitious owner (kittrial-5bb.194 review, finding 10). The
    tracker is read because the actors this command exists for are the legacy ones: they
    predate the registry and are visible only in the rows they wrote. A tracker that cannot
    be read is a refusal, never "the name is unknown". Rows are parsed with the row bound
    of kittrial-5bb.141 (``record_json.loads_rows``, ``ROW_NESTING_MAX`` 750): rows nested
    up to 750 levels read normally, and ANY row that cannot be parsed -- unparseable text,
    deeper than 750, a line cut short -- refuses the whole command as a tracker that could
    not be read, exactly as before (kittrial-5bb.221 revision 2): the unreadable row may be
    the one that names the actor, and a name that cannot be shown to be held must not be
    adopted either.
    """
    from sessions import read_registry, owner_map, used_actors
    data=read_registry(path)
    names={record['actor'] for record in data['records'].values()}|set(owner_map(data))
    try:
        rows=record_json.loads_rows(run_bd(root,project,['export','--all']))
    except (subprocess.SubprocessError,OSError,ValueError,RecursionError):
        raise ValueError('Cannot read the tracker of project %s to check whether that actor exists there; '
                         'nothing was changed'%project) from None
    if any(not isinstance(row,dict) or row.get('malformed') for row in rows):
        raise ValueError('Cannot read the tracker of project %s: it holds unreadable row(s) (nested deeper '
                         'than the row bound or not parseable), so the names it holds cannot be told; '
                         'nothing was changed'%project)
    names|=used_actors(rows)
    return names

def adopt_actor(root,project,actor,principal,operator,reason,from_principal=None):
    """Give an existing actor to a principal in one project, and record it in the audit.

    Rule 2 of docs/COORDINATORS_PER_PROJECT_DESIGN.md: actors that existed before a key was
    bound are given to a principal once, by a host command, so they keep their names and
    their history. The name must appear somewhere in the project the kit can read (a session
    registration, an owner entry or a tracker row): a name that appears nowhere is refused.
    It refuses a name on the operator allowlist that another principal owns in another
    project: the one operator list must mean one lane everywhere.

    An actor this project already gives to ANOTHER principal is not moved by the same plain
    command: ``from_principal`` (``--from``) must name the owner it has now, and the audit
    entry is marked ``moved``. Writing nothing when it already gives it to this one.

    The existence check runs BEFORE the deployment lock (kittrial-5bb.218, note N1 of the
    .223 review): it reads the project's tracker with a ``bd export --all`` that has no
    timeout, and it needs no lock, so a slow or hung export in one project no longer holds
    the deployment lock - and every deployment change with it - for good. The
    same-operator-name check and both writes run under the deployment lock
    (kittrial-5bb.223, finding 1): two ``adopt-actor`` commands for one operator-listed
    name in two projects serialize there, so the second reads the first's owner entry and
    refuses instead of both exiting 0. Within that lock the registry is written under the
    project's coordination lock, waited for with the same ceiling the deployment lock has:
    a holder past it is stuck, and the command refuses - releasing the deployment lock with
    its process - instead of hanging every other deployment change. A damaged audit refuses
    the whole command before the registry is touched. The audit is appended BEFORE the
    registry mutation, so a host crash between the two leaves an audit entry with no
    adoption - the safer mistake (review, item 6).
    """
    path=project_dir(root,project)
    if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
    from sessions import validate as validate_sessions, read_registry, owner_map, valid_actor, valid_principal
    from recovery import identity
    actor=valid_actor(actor,'actor')
    principal=valid_principal(principal,'--principal')
    if from_principal is not None:from_principal=valid_principal(from_principal,'--from')
    operator=identity(operator,'Invalid operator identity')
    from keyed_records import require_configured_operator
    require_configured_operator(operator,operators(root,strict=True),'adopt an actor')
    if not isinstance(reason,str) or not reason.strip():raise ValueError('A reason is required (--reason)')
    reason=reason.strip()
    if len(reason)>400:raise ValueError('--reason must be at most 400 characters')
    # Outside the deployment lock (kittrial-5bb.218, N1): this is the bd export, and the
    # export needs no lock - only the checks and writes below must serialize.
    if actor not in project_actor_names(root,project,path):
        raise ValueError('Refusing to adopt %s: no session registration, owner entry or tracker row in project %s '
                         'names that actor, so this project holds nothing to give to %s. Check the name '
                         '(session show ACTOR, or the project rows); nothing was changed.'%(actor,project,principal))
    # c7 / o-s1: ONE canonical lock order across all admin writers: project lock FIRST (bounded),
    # then deployment lock SECOND (never invert against ci-gate set or endpoint interface checks).
    with _project_coordination_lock(path, project=project, bounded=True):
        with deployment_config_lock(root):
            if actor in operators(root):
                conflicts=principal_conflicts(root,actor,principal,project)
                if conflicts:
                    raise ValueError('Refusing to adopt %s for %s: it is on the operator allowlist and project %s '
                                     'already gives it to %s. One operator name must mean one principal on this '
                                     'installation; adopt it there first, or take it off the operator list.'
                                     %(actor,principal,conflicts[0][0],conflicts[0][1]))
            actor_adoptions(root)                   # a damaged audit refuses before anything is written
            from coordination import atomic
            data=read_registry(path)
            current=dict(owner_map(data))
            previous=current.get(actor)
            if previous is not None and previous!=principal:
                # An actor belongs to one principal: moving it out of another's hands is not the
                # same plain command that gives a legacy actor its first owner (review, item 2).
                if from_principal is None:
                    raise ValueError('Refusing to move %s: project %s already gives it to %s. One actor belongs to one '
                                     'principal; to move it, name the owner it has now with --from %s. Nothing was changed.'
                                     %(actor,project,previous,previous))
                if from_principal!=previous:
                    raise ValueError('--from names %s, but project %s gives %s to %s; nothing was changed.'
                                     %(from_principal,project,actor,previous))
            elif from_principal is not None and from_principal!=previous:
                raise ValueError('--from names %s, but project %s does not give %s to it; nothing was changed.'
                                 %(from_principal,project,actor))
            changed=previous!=principal
            if changed:
                entry={'at':utc_stamp(),'operator':operator,'project':project,'actor':actor,'principal':principal,
                       'previous':previous,'reason':reason,'moved':previous is not None}
                history=actor_adoptions(root)
                history.append(entry)
                atomic_private_write(root/ACTOR_ADOPTIONS_AUDIT,
                                     json.dumps({'schema_version':ACTOR_ADOPTIONS_SCHEMA,
                                                 'entries':history[-ACTOR_ADOPTIONS_MAX:]}))
                current[actor]=principal
                data['owners']=current
                validate_sessions(data)
                atomic(path/'.sessions.json',data)
    if not changed:
        return {'schema_version':1,'project':project,'actor':actor,'principal':principal,
                'previous':previous,'changed':False,'moved':False,'audit_records':len(actor_adoptions(root))}
    return {'schema_version':1,'project':project,'actor':actor,'principal':principal,
            'previous':previous,'changed':True,'moved':entry['moved'],
            'audit_records':len(actor_adoptions(root))}

#: The deployment-authority audit (kittrial-5bb.192, slice 5 of
#: docs/COORDINATORS_PER_PROJECT_DESIGN.md): every change of the operator and verifier lists
#: made by ``operators add|remove`` and ``verifiers add|remove``. Where the adoption audit
#: above records who gave an actor to a principal, this one records who changed the
#: installation's authority and why. It is runtime-level, beside ``deployment.private.json``
#: and ``actor-adoptions.audit.json``, and never part of a project's coordination backup.
AUTHORITY_CHANGES_AUDIT='authority-changes.audit.json'
AUTHORITY_CHANGES_SCHEMA=1
#: A short history, like actor-adoptions.audit.json: the audit answers "who changed the
#: lists, when and why", not "every change since the installation was made".
AUTHORITY_CHANGES_MAX=200
AUTHORITY_CHANGES_FIELDS=frozenset({'at','operator','list','actor','change','reason'})
AUTHORITY_CHANGES_LISTS=('operators','verifiers')
AUTHORITY_CHANGES_ACTIONS=('add','remove')
#: The ceiling on a recorded ``--reason``, the same one ``adopt-actor`` uses.
AUTHORITY_CHANGES_REASON_MAX=400
#: What a damaged audit file is KEPT BESIDE the runtime as before a fresh history starts, the shape
#: ``review-writes.audit.json`` already uses (kittrial-5bb.192 review item 1).
AUTHORITY_CHANGES_DAMAGED='.damaged-'
#: What a READABLE history is kept beside the runtime as when ``authority-changes-baseline`` replaces
#: the whole history with a fresh baseline (kittrial-5bb.233 finding 1): a name of its own, never
#: ``.damaged-``, so the reader does not list a history the kit kept on purpose as a damaged file.
#: Nothing is deleted, and the command prints the name it used.
AUTHORITY_CHANGES_REPLACED='.replaced-'
#: How many free names or temporary names one set-aside tries before it gives up. A name is only
#: taken when ``os.path.lexists`` says it is free, so this is reached only on a race.
AUTHORITY_CHANGE_ASIDE_ATTEMPTS=64
#: Characters reserved in the fresh-baseline reason for the ``.N`` a name collision adds to the kept
#: name, which is chosen under the lock while the reason's room is checked before it.
AUTHORITY_CHANGE_ASIDE_SUFFIX_MARGIN=12
#: The name a copy of a damaged audit leaves behind when the process is killed inside the copy:
#: ``.authority-changes.audit.json.damaged-<STAMP>[.N].tmp-<16 hex>``. It is the alternation
#: ``remove_private_write_leftovers`` adds for this audit alone, so the leftover of a kill inside
#: the copy is cleaned by the next locked write like any other (kittrial-5bb.229 rev-2 item 4).
AUTHORITY_CHANGE_COPY_LEFTOVER=r'\.damaged-[0-9A-Za-z]+(?:\.[0-9]+)?\.tmp-[0-9a-f]{16}'
#: The literal words the printed re-grant commands carry when the restore was given no
#: ``--actor``/``--reason``. ``authority_change_arguments`` refuses them on an ADD, so a command
#: copied from a warning and run unchanged is refused instead of recording an operator named
#: OPERATOR (kittrial-5bb.229 findings 3 and rev-2 item 3). A REMOVAL is never made harder for
#: them: the placeholder is dropped, the entry is recorded unattributed, and one sentence says so.
#: ``OPERATOR`` is a placeholder only while no listed operator carries that name, so a real listed
#: operator named OPERATOR is not locked out of attributing a change (rev-2 item 3).
AUTHORITY_CHANGE_PLACEHOLDER_ACTOR='OPERATOR'
AUTHORITY_CHANGE_PLACEHOLDER_REASON='TEXT'
#: The baseline a NEW history begins with: the operator and verifier lists as they stood when the
#: trail began (round-2 review item 1, the coordinator's decision). It is one record beside the
#: capped ``entries``, not one entry per name: the cap is 200 ENTRIES, and a per-name baseline
#: costs one entry for every name it folds, so a history that lists ~200 names could never be
#: replayed within the cap (baseline plus kept would stay at 201 for ever). ``at`` is the moment
#: it was written, ``operator`` the operator of the change that started the history (null when
#: that change named nobody) and ``reason`` says why it was written.
AUTHORITY_CHANGES_BASELINE_FIELDS=frozenset({'at','operator','reason','lists','rebased_over'})
#: The fields EVERY baseline carries. ``rebased_over`` is OPTIONAL: a history an earlier revision
#: wrote holds none, and a history that was never re-based over a mismatch or a damaged file needs
#: none (kittrial-5bb.233 revision 4, review item 1: the fact is data, not a sentence).
AUTHORITY_CHANGES_BASELINE_REQUIRED_FIELDS=frozenset({'at','operator','reason','lists'})
#: The states of the history a re-base or a fold replaced that the field RECORDS. ``agrees``,
#: ``incomplete`` and ``no-trail`` add nothing: no mismatch and no damage was hidden.
AUTHORITY_CHANGES_REBASED_STATES=('mismatch','damaged')
#: The closed field sets of one ``rebased_over`` entry and of the field itself, so a hand-edited
#: field with an unknown key is refused as damage rather than obeyed.
AUTHORITY_CHANGES_REBASED_ENTRY_FIELDS=frozenset({'at','operator','kept_as','state','unexplained','names'})
AUTHORITY_CHANGES_REBASED_FIELDS=frozenset({'entries','dropped'})
#: How many entries the field keeps WHOLE - the FIRST and the newest seven - and so how many older
#: entries the ``dropped`` count covers. The first entry is the oldest re-base over a mismatch or a
#: damaged file, so the fact can never be lost however many re-bases and folds follow, and the field
#: cannot grow without limit (kittrial-5bb.233 revision 4, review item 2).
AUTHORITY_CHANGES_REBASED_OVER_MAX=8
#: How many whole names PER LIST one entry stores, and how long a name may be before its LENGTH is
#: stored instead. The JSON field has no character budget; capping the NUMBER of names is what stops
#: a hostile name from bloating the record (kittrial-5bb.233 revision 4, review item 1).
AUTHORITY_CHANGES_REBASED_NAMES_MAX=4
AUTHORITY_CHANGES_REBASED_NAME_MAX=200
#: Where the name the replaced history was kept under begins in the composed reason.
AUTHORITY_CHANGES_KEPT_CLAUSE='; kept as '
#: Where the operator's own sentence begins in a composed reason. The verdict on the replaced
#: history is written after it, and the reason may be squeezed freely: the fact itself lives in the
#: field (kittrial-5bb.233 revision 4, review items 1 and 2).
AUTHORITY_CHANGES_OPERATOR_CLAUSE='; the reason given: '
#: The flag that says the operator has looked at a history the reader calls a mismatch or damaged
#: and takes the baseline anyway (review item 2b). An ``incomplete`` history - the null-baseline
#: case the command exists for - needs no flag.
AUTHORITY_CHANGES_ACCEPT_UNEXPLAINED='--accept-unexplained'
#: How many names of EACH list a recorded mismatch verdict names at most, and the character budget
#: those names share (both lists together): the whole reason must stay inside
#: ``AUTHORITY_CHANGES_REASON_MAX``, and the operator's own ``--reason`` is never truncated.
AUTHORITY_CHANGES_VERDICT_NAMES_MAX=8
AUTHORITY_CHANGES_VERDICT_NAMES_BUDGET=64
#: How much of a damaged audit's own phrase the recorded verdict repeats.
AUTHORITY_CHANGES_VERDICT_DETAIL_MAX=80

class AuthorityAuditDamaged(ValueError):
    """A list change or a read was refused because the authority-changes audit is unusable."""

class AuthorityPlaceholderRefused(ValueError):
    """A re-grant named the literal placeholder ``OPERATOR``, and nobody of that name is listed.

    A re-grant is an ADD, and a literal placeholder is refused on an add (kittrial-5bb.229 finding
    3), so the restore re-grant route refuses it too rather than record OPERATOR as a real operator
    name (kittrial-5bb.233 finding 5). The restore itself is complete: the caller reports what was
    not re-granted and exits ``RESTORE_AUTHORITY_NOT_REGRANTED``, exactly as for a busy lock or a
    damaged audit.
    """

def authority_change_entry(item):
    """Whether one entry has the shape ``operators``/``verifiers`` add|remove writes.

    ``operator`` and ``reason`` are null when the caller did not say them. A call without
    the new flags keeps working - the office wrapper ``coord.sh`` runs the bare
    ``admin.py --root RT operators add ACTOR`` - and the entry then says plainly that the
    change was not attributed instead of pretending somebody was named. The other fields
    are always present, so the reader can always show what changed. ``at`` must be the exact
    UTC stamp ``utc_stamp`` writes: a hand-written entry whose ``at`` is any other text is not
    this kit's history, and neither is one that carries a field this kit does not write
    (kittrial-5bb.192 review item 4).
    """
    return (isinstance(item,dict) and set(item)==AUTHORITY_CHANGES_FIELDS
            and utc_timestamp(item['at'])
            and isinstance(item['actor'],str) and bool(item['actor'])
            and item['list'] in AUTHORITY_CHANGES_LISTS
            and item['change'] in AUTHORITY_CHANGES_ACTIONS
            and all(item[field] is None or (isinstance(item[field],str) and bool(item[field]))
                    for field in ('operator','reason')))

def authority_change_baseline(lists, operator, reason, at=None, rebased_over=None):
    """The baseline a NEW history begins with: the operator and verifier lists as they stand now.

    It is written (a) by the first change on an installation whose audit holds no baseline, which
    includes an installation from before this kit and a file a hand edit started, (b) by the first
    change after a damaged audit was set aside, and (c) carried forward by
    ``record_authority_change`` when a change would push the trail past its cap, where the entries
    dropped for room are folded into the fresh one. ``lists`` is either the
    ``{noun: [names]}`` mapping ``authority_changes_current_lists`` answers or the same mapping
    ``authority_change_fold`` answers. Reads nothing and writes nothing.

    A list that could not be read is recorded as ``None`` (UNKNOWN), never as an empty list
    (kittrial-5bb.229 rev-2 item 1, the coordinator's decision): a baseline holding ``[]`` for a
    list nobody could read would read every name that list really holds as one the trail never
    mentions, for good. A REMOVAL is never refused to avoid that: it starts the trail and records
    the list it could not read as ``None``, and the reader then says the trail is incomplete for
    that list. Only an ADD may be refused while a list cannot be read.

    ``rebased_over`` is the field recording the histories this baseline replaced that were a
    mismatch or were damaged (``authority_change_rebased_over_carry``). It is written only when it
    holds an entry, so a history that was never re-based over such a history carries NO extra field
    and an older kit's closed baseline field set still reads it (kittrial-5bb.233 revision 4).
    """
    record={'at':at or utc_stamp(),'operator':operator,'reason':reason,
            'lists':{noun:(None if (lists or {}).get(noun) is None else sorted(lists[noun]))
                     for noun in AUTHORITY_CHANGES_LISTS}}
    if rebased_over:record['rebased_over']=rebased_over
    return record

def authority_change_rebased_name(name):
    """One unexplained name as ``rebased_over`` stores it: WHOLE, or its length when it is huge.

    The field has no character budget, so a name is stored in full. A name longer than
    ``AUTHORITY_CHANGES_REBASED_NAME_MAX`` is stored as the sentence saying how long it is instead,
    so a hostile ``--actor`` cannot make one record unbounded (kittrial-5bb.233 revision 4).
    """
    if len(name)<=AUTHORITY_CHANGES_REBASED_NAME_MAX:return name
    return '%d-character name not shown'%len(name)

def authority_change_rebased_entry(verdict,at,operator,kept_as):
    """The ``rebased_over`` entry for the history a re-base or a fold replaced, or ``None``.

    ``None`` when the verdict is ``agrees``, ``incomplete``, ``no-trail`` (or no verdict at all):
    those replaced histories hid nothing. A ``mismatch`` records how many names the trail did not
    explain per list and the first few of them whole, and a ``damaged`` history records the same
    shape with zero names. ``kept_as`` is the file the replaced history was kept under, or ``None``
    when nothing was kept (a fold replaces the baseline in place, so it keeps nothing).
    """
    state=(verdict or {}).get('state')
    if state not in AUTHORITY_CHANGES_REBASED_STATES:return None
    unexplained={};names={}
    for noun in AUTHORITY_CHANGES_LISTS:
        listed=list((verdict or {}).get('unexplained',{}).get(noun) or [])
        unexplained[noun]=len(listed)
        names[noun]=[authority_change_rebased_name(name)
                     for name in listed[:AUTHORITY_CHANGES_REBASED_NAMES_MAX]]
    return {'at':at,'operator':operator,'kept_as':kept_as,'state':state,
            'unexplained':unexplained,'names':names}

def authority_change_rebased_over_bounded(entries,dropped):
    """The field holding at most ``AUTHORITY_CHANGES_REBASED_OVER_MAX`` entries, chronological.

    More entries than that keep the FIRST and the newest seven whole and count the omitted middle
    ones in ``dropped``. The first entry is never dropped, so the fact cannot be lost, and the count
    grows instead of the field (kittrial-5bb.233 revision 4, review item 2). ``dropped`` covers every
    entry no longer listed, including ones an earlier bound already omitted.
    """
    entries=[dict(entry) for entry in entries]
    if len(entries)<=AUTHORITY_CHANGES_REBASED_OVER_MAX:
        return {'entries':entries,'dropped':dropped}
    keep=[entries[0]]+entries[-(AUTHORITY_CHANGES_REBASED_OVER_MAX-1):]
    return {'entries':keep,'dropped':dropped+len(entries)-len(keep)}

def authority_change_rebased_over_carry(rebased_over,entry=None):
    """The field to WRITE: the existing one copied forward, with ``entry`` appended when there is one.

    Both a re-base and a fold copy the field forward UNCHANGED and append; nothing squeezes it. An
    agreeing or incomplete re-base appends nothing, so the field is the previous one. ``None`` when
    there is nothing to record at all.
    """
    entries=list((rebased_over or {}).get('entries') or [])
    dropped=int((rebased_over or {}).get('dropped') or 0)
    if entry is not None:entries.append(entry)
    if not entries:return None
    return authority_change_rebased_over_bounded(entries,dropped)

def authority_change_rebased_over_record(field):
    """Whether ``field`` is a ``rebased_over`` this kit writes.

    Strict, in the same spirit as ``authority_change_entry`` and
    ``authority_change_baseline_record``: the field sets are closed, the times are this kit's UTC
    stamps, the states are the two it records, the counts are non-negative integers, the names are
    whole non-empty strings no longer than the store limit, and the list bounds hold - at most the
    entry cap, and at most the name cap per list with no more shown names than the count. A
    hand-edited record that fails any of it is refused as damage rather than obeyed.
    """
    if not isinstance(field,dict) or set(field)!=AUTHORITY_CHANGES_REBASED_FIELDS:return False
    if type(field['dropped']) is not int or field['dropped']<0:return False
    entries=field['entries']
    if not isinstance(entries,list) or not 1<=len(entries)<=AUTHORITY_CHANGES_REBASED_OVER_MAX:return False
    for entry in entries:
        if not isinstance(entry,dict) or set(entry)!=AUTHORITY_CHANGES_REBASED_ENTRY_FIELDS:return False
        if not utc_timestamp(entry['at']):return False
        if entry['operator'] is not None and not (isinstance(entry['operator'],str) and entry['operator']):return False
        if entry['kept_as'] is not None and not (isinstance(entry['kept_as'],str) and entry['kept_as']):return False
        if entry['state'] not in AUTHORITY_CHANGES_REBASED_STATES:return False
        unexplained=entry['unexplained'];names=entry['names']
        if not isinstance(unexplained,dict) or set(unexplained)!=set(AUTHORITY_CHANGES_LISTS):return False
        if any(type(count) is not int or count<0 for count in unexplained.values()):return False
        if not isinstance(names,dict) or set(names)!=set(AUTHORITY_CHANGES_LISTS):return False
        for noun in AUTHORITY_CHANGES_LISTS:
            shown=names[noun]
            if not isinstance(shown,list) or len(shown)>AUTHORITY_CHANGES_REBASED_NAMES_MAX:return False
            if len(shown)>unexplained[noun]:return False
            if any(not isinstance(name,str) or not name or len(name)>AUTHORITY_CHANGES_REBASED_NAME_MAX
                   for name in shown):return False
    return True

def authority_change_baseline_record(item):
    """Whether ``item`` is a baseline this kit writes.

    ``lists`` must carry both lists and nothing else, each a list of non-empty names or ``null``
    (UNKNOWN: the list could not be read when that history began, kittrial-5bb.229 rev-2 item 1);
    the same strictness ``authority_change_entry`` applies to an entry, so a hand-written baseline
    this kit does not write is "not the history this kit writes" rather than something silently
    obeyed. ``rebased_over`` is optional - an earlier revision wrote none - and when it is present
    it must be a field this kit writes (``authority_change_rebased_over_record``), so a hand-edited
    field with a bad state, a bad count or an over-long list is refused as damage.
    """
    if not isinstance(item,dict) or not AUTHORITY_CHANGES_BASELINE_REQUIRED_FIELDS<=set(item):return False
    if set(item)-AUTHORITY_CHANGES_BASELINE_FIELDS:return False
    if not utc_timestamp(item['at']):return False
    if item['operator'] is not None and not (isinstance(item['operator'],str) and item['operator']):return False
    if not (isinstance(item['reason'],str) and item['reason']) or len(item['reason'])>AUTHORITY_CHANGES_REASON_MAX:
        return False
    if 'rebased_over' in item and not authority_change_rebased_over_record(item['rebased_over']):return False
    lists=item['lists']
    if not isinstance(lists,dict) or set(lists)!=set(AUTHORITY_CHANGES_LISTS):return False
    return all(lists[noun] is None or (isinstance(lists[noun],list)
               and all(isinstance(name,str) and bool(name) for name in lists[noun]))
               for noun in AUTHORITY_CHANGES_LISTS)

def authority_changes_document(record):
    """``(entries, baseline, damage)`` for a parsed audit document; ``([], None, (kind, phrase))`` when it is not ours.

    The ONE place the document's shape is judged, so the reader, the set-aside and the four
    commands cannot disagree. ``schema_version`` is compared strictly: JSON ``true`` equals 1 in
    Python and a hand-set ``1.0`` reads as 1, and neither is this kit's history (kittrial-5bb.192
    review item 4). An unknown top-level key is a refusal, not something quietly dropped at the
    next write, and every entry must carry exactly ``AUTHORITY_CHANGES_FIELDS``. The optional
    ``baseline`` (round-2 review item 1) must be one this kit writes; a document without it is
    still this kit's history - an older revision wrote none, and a hand-written file may have
    none - and the reader then says the trail does not begin with a baseline.
    """
    if (not isinstance(record,dict) or not {'schema_version','entries'}<=set(record)
            or set(record)-{'schema_version','entries','baseline'}):
        return [],None,('not-this-history','is not the history this kit writes')
    if type(record['schema_version']) is not int or record['schema_version']!=AUTHORITY_CHANGES_SCHEMA:
        return [],None,('not-this-history','is not the history this kit writes: its schema_version is %r, not %d'
                        %(record['schema_version'],AUTHORITY_CHANGES_SCHEMA))
    entries=record['entries']
    if not isinstance(entries,list) or any(not authority_change_entry(item) for item in entries):
        return [],None,('not-this-history','is not the history this kit writes')
    baseline=record.get('baseline')
    if baseline is not None and not authority_change_baseline_record(baseline):
        return [],None,('not-this-history','is not the history this kit writes: its baseline is not one this kit writes')
    return entries,baseline,None

def read_authority_changes(root,*,max_bytes=None):
    """``(entries, baseline, damage)`` for the audit file; ``damage`` is None when it is absent or readable.

    ``damage`` is ``(kind, phrase)``. ``not-a-regular-file``: the path is a directory, a fifo or a
    symlink - a dangling symlink is not a file at all, so it used to read as an empty history and
    then be replaced by a regular file. ``unreadable``: the bytes cannot be read as this kit's
    JSON (not JSON, empty, a BOM, non-UTF-8, a bare list or ``null``, nested past the guard, a
    ``NaN``, unreadable mode ``000``). ``not-this-history``: the document is JSON but is not the
    history this kit writes (another schema, an unknown top-level key, an entry or a baseline with
    an unknown or missing field, an ``at`` that is not this kit's stamp). An absent file is an
    empty history with no baseline, never damage.
    ``max_bytes`` is an optional read-only diagnostic bound. It opens without
    following a final symlink, checks the descriptor and reads at most the bound
    plus one detection byte, then uses this same document validator. Ordinary
    callers retain the existing unbounded reader contract when it is omitted.
    """
    path=root/AUTHORITY_CHANGES_AUDIT
    if path.is_symlink() or (path.exists() and not path.is_file()):
        return [],None,('not-a-regular-file','is not a regular file (a directory, a fifo or a symlink)')
    if not path.exists():return [],None,None
    try:
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes<1):
            raise ValueError('Invalid authority audit byte bound')
        try:
            text=read_regular_text(path,limit=max_bytes)
        except ValueError as error:
            if max_bytes is not None and str(error).endswith('exceeds its byte bound'):
                raise ValueError('Authority audit exceeds the read byte bound') from None
            raise
        record=record_json.loads(text)
    except (OSError,UnicodeError,ValueError) as error:
        return [],None,('unreadable','cannot be read: %s'%error)
    return authority_changes_document(record)

def authority_change_kept_files(root,marker):
    """The ``<audit><marker>*`` files kept beside this runtime, oldest name first. Reads only.

    ``marker`` is ``AUTHORITY_CHANGES_DAMAGED`` for the files a damage was set aside under and
    ``AUTHORITY_CHANGES_REPLACED`` for the readable histories ``authority-changes-baseline``
    replaced (kittrial-5bb.233 revision 2, review item 2c). Only a REGULAR, NON-SYMLINK file is
    one kept here (kittrial-5bb.229 finding 1): ``is_file`` follows a symlink, so a ``.damaged-*``
    link to any outside file used to read as bytes the kit had kept inside the runtime.
    """
    prefix=AUTHORITY_CHANGES_AUDIT+marker
    try:names=sorted(os.listdir(str(root)))
    except OSError:return []
    kept=[]
    for name in names:
        if not name.startswith(prefix):continue
        try:mode=os.lstat(str(root/name)).st_mode
        except OSError:continue
        if stat.S_ISREG(mode):kept.append(name)
    return kept

def authority_change_damaged_files(root):
    """The ``.damaged-*`` audit files kept beside this runtime, oldest name first. Reads only.

    The kit never removes one (round-2 review item 2), so the reader lists them: nothing else
    would tell an operator that the history they are reading was restarted beside a kept file.
    """
    return authority_change_kept_files(root,AUTHORITY_CHANGES_DAMAGED)

def authority_change_replaced_files(root):
    """The ``.replaced-*`` histories kept beside this runtime, oldest name first. Reads only.

    ``authority-changes-baseline`` keeps the readable history it replaces under one of these
    (kittrial-5bb.233 finding 1). They are NOT damaged files and the reader must not call them so;
    it lists them under their own report key beside ``damaged_files`` (revision 2, review item 2c).
    """
    return authority_change_kept_files(root,AUTHORITY_CHANGES_REPLACED)


def authority_change_aside_name(root,marker=AUTHORITY_CHANGES_DAMAGED):
    """The name the audit would be kept under right now: a real stamp, free at this moment.

    ``marker`` is ``AUTHORITY_CHANGES_DAMAGED`` for a damaged file and ``AUTHORITY_CHANGES_REPLACED``
    for a readable history ``authority-changes-baseline`` keeps (kittrial-5bb.233 finding 1).
    "Free" is ``os.path.lexists``, not ``Path.exists`` (kittrial-5bb.229 finding 1): a DANGLING
    symlink at the name is taken, where ``exists`` read it as free and the fallback copy then
    followed the link and wrote the damaged bytes outside the runtime.
    """
    from datetime import datetime,timezone
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    aside=root/('%s%s%s'%(AUTHORITY_CHANGES_AUDIT,marker,stamp))
    number=1
    while os.path.lexists(str(aside)):
        aside=root/('%s%s%s.%d'%(AUTHORITY_CHANGES_AUDIT,marker,stamp,number));number+=1
    return aside

def authority_change_aside_hint(root):
    """The ``mv`` command that gets a damaged audit out of the way, as the refusals print it.

    The name is a real, current UTC stamp, not the literal word ``STAMP``: a template two
    different set-asides both follow overwrites the first kept file (round-2 review item 4).
    """
    path=root/AUTHORITY_CHANGES_AUDIT
    return 'mv %s %s'%(path,authority_change_aside_name(root))

def authority_audit_refusal(root,damage,mode):
    """The sentence for an unusable audit; ``mode`` is ``read``, ``add`` or ``remove``.

    Every refusal names the path, what is wrong with it and the recovery, so an operator is never
    told only that the command was refused (kittrial-5bb.192 review items 1 and 4).
    """
    kind,phrase=damage
    path=root/AUTHORITY_CHANGES_AUDIT
    hint=authority_change_aside_hint(root)
    head='The authority-changes audit %s %s'%(path,phrase)
    # A read changes nothing at all, so it says that rather than "nothing was changed".
    tail='; nothing was read' if mode=='read' else '; nothing was changed'
    if kind=='not-a-regular-file':
        return (head+tail+'. The kit only sets a damaged regular FILE aside by itself. Move it aside by hand (%s) '
                'and run the command again.'%hint)
    if mode=='add':
        return (head+tail+'. This command ADDS to the deployment authority, and the kit does not start a fresh history '
                'for a grant. Move the file aside by hand (%s) and run the command again: the change is then '
                'recorded in a fresh history.'%hint)
    if mode=='read':
        return (head+tail+'. Move the file aside by hand (%s) and read it again; a REMOVAL made with this kit keeps a '
                'damaged file beside the runtime by itself and starts a fresh history.'%hint)
    return head+tail+'. Move it aside by hand (%s) and run the command again.'%hint

def authority_change_baseline_problem_refusal(problem):
    """The sentence for an ADD that would start a new history while a list cannot be read.

    A new history begins with a baseline of the lists as they stand, so a baseline that held an
    empty list for a list nobody could read would read every name that list really holds as one the
    trail never mentions, for good. That is why an ADD is refused here - and ONLY an add: a REMOVAL
    is never refused for the audit (kittrial-5bb.192 review item 1). A removal starts the trail and
    records the list it could not read as ``null`` (UNKNOWN) instead (kittrial-5bb.229 rev-2 item
    1). The change is refused BEFORE the configuration is written, so nothing changed.
    """
    return ('The authority-changes audit would start a new history with a baseline of the current operator and '
            'verifier lists, but they cannot both be read: %s. Nothing was changed: a baseline never holds an empty '
            'list for a list that could not be read, and this command ADDS to the deployment authority, so the ADD '
            'is the one refused. Repair deployment.private.json and run the command again; a REMOVAL is not refused '
            'for it - it starts the trail and records the unreadable list as null (UNKNOWN).'%problem)

def authority_changes(root):
    """The recorded operator/verifier list changes, oldest first. Reads only.

    An absent file is an empty history. A file this kit cannot read as its own history is a
    refusal, not an empty history, exactly as ``actor_adoptions``: a caller must not be told
    "nobody changed the lists" by a damaged audit.
    """
    entries,_,damage=read_authority_changes(root)
    if damage is not None:raise AuthorityAuditDamaged(authority_audit_refusal(root,damage,'read'))
    return entries

def authority_change_same_bytes(first,second):
    """Whether two regular files hold exactly the same bytes, never following a symlink. Reads only."""
    try:
        if os.lstat(str(first)).st_size!=os.lstat(str(second)).st_size:return False
        return read_regular_text(first,raw=True)==read_regular_text(second,raw=True)
    except (OSError,ValueError):
        return False

def authority_change_copy_bytes(source,destination):
    """Copy ``source``'s bytes to ``destination``; ``False`` when the name is taken.

    The bytes go to a fresh temporary name in the same directory and are renamed into place
    (kittrial-5bb.229 finding 4): a kill inside the copy leaves the temporary name, never a
    partial file under a ``.damaged-*`` name. The temporary file is opened
    ``O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW`` (finding 1), and ``destination`` is only renamed onto
    when ``os.path.lexists`` says it is free, so a symlink there is never followed or overwritten;
    the caller takes the next free name when this returns ``False``.

    ``O_EXCL`` is the flag that does the work: it refuses a name that is already taken, a symlink
    in the final component included, so ``O_NOFOLLOW`` adds nothing beside it (kittrial-5bb.229
    rev-2 item 4). It is kept anyway - it says the intent, it is read with ``getattr`` because a
    platform may not have it, and it costs nothing - but no test or comment should claim it is
    what stops the write through a symlink. When every one of the ``AUTHORITY_CHANGE_ASIDE_ATTEMPTS``
    temporary names is taken, this refuses with a sentence instead of a traceback (item 4).
    """
    import shutil
    directory=str(destination.parent)
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0)
    temporary=None;descriptor=None
    for _ in range(AUTHORITY_CHANGE_ASIDE_ATTEMPTS):
        candidate=os.path.join(directory,'.%s.tmp-%s'%(destination.name,secrets.token_hex(8)))
        try:descriptor=os.open(candidate,flags,0o600)
        except FileExistsError:continue
        except OSError as error:
            # A runtime directory that cannot be written (a read-only filesystem, mode 000, a full
            # disk) used to leave a Python traceback here (kittrial-5bb.233 revision 2, review item
            # 3.3). A sentence names the file and nothing-changed instead.
            raise AuthorityAuditDamaged(
                'The kit could not write a copy of %s beside it in %s: %s. Nothing was changed.'
                %(source,destination.parent,error)) from None
        temporary=candidate;break
    if temporary is None:
        raise AuthorityAuditDamaged(
            'The kit could not write a temporary copy of %s beside it: every one of the %d names it tried in %s was '
            'taken. Nothing was changed. Move the damaged file aside by hand and run the command again.'
            %(source,AUTHORITY_CHANGE_ASIDE_ATTEMPTS,destination.parent))
    try:
        with os.fdopen(descriptor,'wb') as out:
            shutil.copyfileobj(io.BytesIO(read_regular_text(source,raw=True)),out)
        if os.path.lexists(str(destination)):return False
        os.rename(temporary,destination)
        temporary=None
        return True
    finally:
        # The temporary copy never outlives this call, whether the copy failed or the name was
        # taken: a leftover here is exactly what the widened cleanup must not have to guess at
        # (kittrial-5bb.229 rev-2 item 4).
        if temporary is not None:
            try:os.unlink(temporary)
            except OSError:pass

def authority_change_keep_bytes(root,path):
    """Keep ``path``'s bytes beside the runtime under a fresh, free ``.damaged-*`` name; return it.

    ``os.link`` is the first choice, so the bytes are one inode under two names and the retry
    finds them with ``os.samefile``. A filesystem without hard links gets a copy that is written
    through a temporary name and renamed (kittrial-5bb.229 findings 1 and 4). A name is only used
    when ``os.path.lexists`` says it is free, and ``EEXIST`` on the link is never a reason to copy
    - a copy would follow a link that appeared at that name - so the next free name is taken.

    Every attempt failing is a REFUSAL with a sentence naming the recovery, not a traceback
    (kittrial-5bb.229 rev-2 item 4): 64 attempts was reached only by injecting ``EEXIST`` on a
    name ``os.path.lexists`` had just called free, and a Python traceback told an operator
    nothing.
    """
    for _ in range(AUTHORITY_CHANGE_ASIDE_ATTEMPTS):
        aside=authority_change_aside_name(root)
        try:
            os.link(path,aside)
        except FileExistsError:
            continue
        except OSError:
            if authority_change_copy_bytes(path,aside):return aside
            continue
        else:
            return aside
    raise AuthorityAuditDamaged(
        'The authority-changes audit %s is damaged, and the kit could not keep its bytes beside the runtime: every '
        'one of the %d names it tried was taken. Nothing was changed. Move the file aside by hand (%s) and run the '
        'command again.'%(root/AUTHORITY_CHANGES_AUDIT,AUTHORITY_CHANGE_ASIDE_ATTEMPTS,authority_change_aside_hint(root)))

def authority_change_keep_previous(root):
    """Keep the CURRENT audit beside the runtime under a dated ``.replaced-*`` name; return it, or ``None``.

    ``authority-changes-baseline`` writes a FRESH history, and the entries of the history it replaces
    describe changes made BEFORE the new baseline, so replaying them on top of it would corrupt the
    replay (kittrial-5bb.233 finding 1). Nothing is deleted: the old file is hard-linked (or copied
    where the filesystem has no hard links) to a free ``.replaced-<stamp>`` name FIRST, and only then
    does the atomic write replace the audit path, so the path is never absent. The name is never
    ``.damaged-``: the reader lists those as files a damage was set aside under, and this history was
    readable. An absent audit file is not a history to keep, so this returns ``None`` for it.
    """
    path=root/AUTHORITY_CHANGES_AUDIT
    if not os.path.lexists(str(path)):return None
    for _ in range(AUTHORITY_CHANGE_ASIDE_ATTEMPTS):
        aside=authority_change_aside_name(root,AUTHORITY_CHANGES_REPLACED)
        try:
            os.link(path,aside)
        except FileExistsError:
            continue
        except OSError:
            if authority_change_copy_bytes(path,aside):return aside
            continue
        else:
            return aside
    raise AuthorityAuditDamaged(
        'The authority-changes audit %s could not be kept beside the runtime before a fresh baseline replaced it: '
        'every one of the %d names it tried was taken. Nothing was changed. Move the file aside by hand (mv %s %s) '
        'and run the command again.'
        %(path,AUTHORITY_CHANGE_ASIDE_ATTEMPTS,AUTHORITY_CHANGES_AUDIT,
          authority_change_aside_name(root,AUTHORITY_CHANGES_REPLACED)))

def authority_change_verdict_names(names,budget=AUTHORITY_CHANGES_VERDICT_NAMES_BUDGET):
    """The first names that fit ``budget`` characters and ``AUTHORITY_CHANGES_VERDICT_NAMES_MAX``.

    The whole reason must stay inside ``AUTHORITY_CHANGES_REASON_MAX``, so the recorded name list is
    what is bounded: whole names are taken up to the budget and the rest is counted as ``(+N more)``
    rather than a name being cut in half (revision 2, review item 2a). At LEAST one name of a list
    is always named: when even the first name does not fit the shared budget, the sentence says that
    first name's length and how many there are instead - ``1 name of 70 characters not shown`` - so a
    verdict can never read as names with none of them, which is what ``operators: (+1 more)`` did
    (revision 3, review item 3.1). A list that reaches a budget nearly spent by an earlier list says
    the same two facts in fewer words (``70-char name, +11``), so the shared budget still bounds the
    total.
    """
    if not names:return ''
    kept=[];used=0
    for name in names:
        if len(kept)>=AUTHORITY_CHANGES_VERDICT_NAMES_MAX:break
        extra=len(name)+(2 if kept else 0)
        if used+extra>budget:break
        kept.append(name);used+=extra
    if not kept:
        note='1 name of %d characters not shown'%len(names[0])
        if len(names)>1:note+=', (+%d more)'%(len(names)-1)
        if budget<=0 or len(note)<=budget:return note
        # The budget this list has left cannot hold the whole sentence: say the same two facts in
        # the room there is, so the shared budget still bounds the total (revision 3, item 3.1).
        short='%d-char name'%len(names[0])
        if len(names)>1:short+=', +%d'%(len(names)-1)
        return short
    left=len(names)-len(kept)
    if left:kept.append('(+%d more)'%left)
    return ', '.join(kept)

def authority_change_verdict_lists(verdict,budget=AUTHORITY_CHANGES_VERDICT_NAMES_BUDGET):
    """The per-list names a mismatch verdict names, in ``AUTHORITY_CHANGES_LISTS`` order."""
    parts=[];remaining=budget
    for noun in AUTHORITY_CHANGES_LISTS:
        names=verdict.get('unexplained',{}).get(noun) or []
        if not names:continue
        rendered=authority_change_verdict_names(names,remaining)
        parts.append('%s: %s'%(noun,rendered))
        remaining=max(0,remaining-len(rendered))
    return '; '.join(parts)

def authority_change_verdict_detail(verdict):
    """The damage phrase a damaged verdict repeats, bounded so the reason still fits."""
    detail='%s'%(verdict.get('detail') or '')
    if len(detail)>AUTHORITY_CHANGES_VERDICT_DETAIL_MAX:
        detail=detail[:AUTHORITY_CHANGES_VERDICT_DETAIL_MAX]+'...'
    return detail

def authority_change_verdict_reason(verdict,kept_name=None,budget=AUTHORITY_CHANGES_VERDICT_NAMES_BUDGET):
    """The verdict on the history a fresh baseline replaced, as the baseline's ``reason`` records it.

    It names the state, the names the trail did not explain per list when it was a mismatch, and the
    name the replaced history was kept under. This is the operator-readable SENTENCE; the durable
    record is the baseline's ``rebased_over`` field, which nothing squeezes and which the reader
    reads (kittrial-5bb.233 revision 4, review items 1 and 2). The reason text is no longer parsed
    by the kit, so no marker and no state phrase is used to find it: the ``; the history this
    replaced`` wording is only how the sentence reads.
    """
    state=verdict['state']
    if state=='mismatch':
        note='; the history this replaced did NOT agree with the lists (mismatch)'
        lists=authority_change_verdict_lists(verdict,budget)
        if lists:note+=': '+lists
    elif state=='incomplete':
        note='; the history this replaced read as incomplete: a list could not be compared'
    elif state=='damaged':
        note='; the history this replaced was DAMAGED: %s'%authority_change_verdict_detail(verdict)
    elif state=='no-trail':
        note='; the history this replaced did not exist: there was no audit file'
    else:
        note='; the history this replaced agreed with the lists'
    if kept_name is not None:note+=AUTHORITY_CHANGES_KEPT_CLAUSE+kept_name
    return note

def authority_change_verdict_phrase(verdict):
    """The plain sentence for stderr and the JSON report: what the replaced history read as."""
    state=verdict['state']
    if state=='mismatch':
        lists=authority_change_verdict_lists(verdict)
        return ('the history this replaced does NOT agree with the current lists (mismatch)'
                +(': '+lists if lists else ''))
    if state=='incomplete':
        return 'the history this replaced read as incomplete: a list could not be compared'
    if state=='damaged':
        return 'the history this replaced was DAMAGED: %s'%authority_change_verdict_detail(verdict)
    if state=='no-trail':
        return 'there was no history to replace'
    return 'the history this replaced agreed with the lists'

def authority_change_rebaseline_reason(operator,reason,kept_name=None,verdict=None):
    """Why ``authority-changes-baseline`` wrote a fresh baseline, and what it replaced.

    The baseline's own ``reason`` says why the history was restarted: it names the command, the
    operator who ran it, the operator's own sentence and the reader's verdict on the history being
    replaced (``authority_change_baseline_verdict``) - its state, the names a mismatch left
    unexplained per list and the name the history was kept under. The ``operator`` field carries the
    same operator.

    This is the SENTENCE an operator reads, and it may be squeezed freely: the durable record of a
    mismatch or a damaged history is the baseline's ``rebased_over`` field, which the kit copies
    forward and the reader reads whatever this text says (kittrial-5bb.233 revision 4, review items 1
    and 2). Revision 3's carrying of a previous re-base note inside this text is REMOVED, and so is
    the ``--reason`` refusal that guarded it: nothing is parsed out of the reason any more.
    """
    note=('baseline: authority-changes-baseline by %s started a fresh history from the operator and verifier lists '
          'as they stood then'%operator)
    if reason:note+=AUTHORITY_CHANGES_OPERATOR_CLAUSE+reason
    if verdict is not None:note+=authority_change_verdict_reason(verdict,kept_name)
    elif kept_name is not None:note+=AUTHORITY_CHANGES_KEPT_CLAUSE+kept_name
    return note

def authority_change_rebaseline_room(operator,verdict,kept_name):
    """How many characters the operator's ``--reason`` may take, verdict and kept name recorded.

    The composed reason is what ``authority_change_baseline_record`` reads back, so this is exact:
    the operator's own sentence is never truncated, and a longer one is refused. A margin covers the
    ``.N`` a name collision adds to the kept name, which is only known under the lock. Nothing a
    previous re-base left behind is in the reason any more, so this is the room the operator's own
    sentence really has (kittrial-5bb.233 revision 4, review items 1, 2 and 3.2).
    """
    without=authority_change_rebaseline_reason(operator,None,kept_name,verdict)
    return (AUTHORITY_CHANGES_REASON_MAX-len(without)-len(AUTHORITY_CHANGES_OPERATOR_CLAUSE)
            -AUTHORITY_CHANGE_ASIDE_SUFFIX_MARGIN)

def authority_change_reason_room_refusal(room):
    """The sentence for a ``--reason`` that does not fit, NEVER a negative bound.

    ``room`` can be zero or negative when the operator's own name and the verdict already take the
    whole reason: the old wording then read ``--reason must be at most -18 characters here``, which
    is nonsense (kittrial-5bb.233 revision 4, review item 3.2). At or below zero the refusal says so
    in words and names the one thing that can be changed.
    """
    if room<=0:
        return ("--reason cannot be recorded here: the baseline's own sentence, naming the verdict on the history it "
                "replaces and the operator who ran the command, already needs all %d characters the reason may take, "
                "so no operator sentence fits. The room is measured with the operator's own name, so a shorter "
                "operator name is what makes it fit."%AUTHORITY_CHANGES_REASON_MAX)
    return ('--reason must be at most %d characters here: the baseline reason also records the verdict on the history '
            'it replaces, the operator and the history it keeps'%room)

def authority_change_unexplained_refusal(root,verdict,accept_unexplained):
    """The sentence refusing a fresh baseline over a mismatch or a damaged history, or ``None``.

    The command is not a way to make a warning go away: it replaces the whole history, so without
    an explicit statement that the operator has looked it refuses when the history it would replace
    does not agree with the lists, or cannot be read at all (revision 2, review items 1, 2a and 2b).
    An ``incomplete`` history - the null-baseline case the command exists for - is not refused.
    """
    state=verdict['state']
    if state in ('agrees','incomplete','no-trail'):return None
    if accept_unexplained:return None
    path=root/AUTHORITY_CHANGES_AUDIT
    prospective=authority_change_aside_name(root,AUTHORITY_CHANGES_REPLACED).name
    if state=='damaged':
        return ('The authority-changes audit %s is damaged: %s. Nothing was changed. Taking a fresh baseline would '
                'keep it beside the runtime as %s and start a history that no longer says it could not be read. Move '
                'it aside by hand (%s) and run the command again, or re-run with %s to say you have looked at the '
                'damaged file and take the baseline anyway.'
                %(path,authority_change_verdict_detail(verdict),prospective,
                  authority_change_aside_hint(root),AUTHORITY_CHANGES_ACCEPT_UNEXPLAINED))
    return ('The authority-changes audit %s does not agree with the current operator and verifier lists: %s. '
            'Nothing was changed. Taking a fresh baseline would keep that history beside the runtime as %s and start '
            'a history that no longer says the mismatch happened. Read it first (admin.py --root %s '
            'authority-changes), then re-run with %s to say you have looked and take the baseline anyway.'
            %(path,authority_change_verdict_phrase(verdict),prospective,root,
              AUTHORITY_CHANGES_ACCEPT_UNEXPLAINED))


def authority_change_rebaseline_problem_refusal(problem):
    """The sentence ``authority-changes-baseline`` refuses an unreadable list with.

    Recording a list nobody could read as ``null`` (UNKNOWN) is exactly the state the command exists
    to leave behind, so it refuses instead of taking a baseline that would still be incomplete
    (kittrial-5bb.233 finding 1).
    """
    return ('authority-changes-baseline needs the current operator and verifier lists, and they cannot both be '
            'read: %s. Nothing was changed. Repair deployment.private.json (or restore the value) and run the '
            'command again.'%problem)

def set_aside_damaged_authority_changes(root,damage):
    """Keep the DAMAGED audit's bytes beside the runtime under a dated name; return the path kept.

    A REMOVAL is never refused for the audit (kittrial-5bb.192 review item 1, the coordinator's
    decision). The bytes are put at the aside name FIRST - a hard link, or a copy where the
    filesystem has none - and ``record_authority_change`` then lets the atomic write of the new
    history REPLACE the audit path, so the path is never absent (round-2 review item 2): a kill, or
    a write that fails, at any point leaves the damaged file exactly where it was plus one extra
    name, and the retry reuses that name instead of filling the runtime with copies of the same
    bytes.

    It does NOT print the sentence saying a fresh history starts: ``record_authority_change``
    prints that once the fresh history is actually written, so the kit never says a fresh history
    starts and then refuses (kittrial-5bb.229 rev-2 item 1).

    Only a regular, non-symlink ``.damaged-*`` file is a candidate (kittrial-5bb.229 finding 1):
    a symlink at the name, even one pointing at the audit path, is neither reused nor listed, and
    an existing regular copy holding the same bytes is reused (finding 4) so a filesystem without
    hard links does not accumulate one copy per attempt. "The same bytes" is the BYTES, not the
    size: a same-size file holding something else is not the kept copy and its bytes are not taken
    for this audit's (rev-2 item 4).
    """
    path=root/AUTHORITY_CHANGES_AUDIT
    aside=None
    for name in authority_change_damaged_files(root):
        candidate=root/name
        try:
            if os.path.samefile(path,candidate):aside=candidate;break
        except OSError:
            pass
        if authority_change_same_bytes(path,candidate):aside=candidate;break
    if aside is None:
        aside=authority_change_keep_bytes(root,path)
    return aside

def authority_change_set_aside_reason(aside,reason):
    """The reason on the change that starts a fresh history after a damaged audit.

    The entry field set is closed, so the one place that change can record the set-aside is its
    reason; it is written BEFORE the operator's own sentence so the fact cannot be lost. The
    baseline written with it names the same file in the same way.
    """
    note='the previous audit was damaged and was kept beside the runtime as %s'%aside.name
    return '%s; %s'%(note,reason) if reason else note

def authority_change_baseline_reason(aside=None,dropped=0,late=False,unknown=()):
    """Why a baseline was written: the trail's start, a late start, a set-aside, or the cap making room.

    ``late`` says this history already held entries but no baseline - a file written by hand, or by
    a kit older than this one - so the baseline holds the lists as they stand at THIS change, and
    says plainly that the trail before it is incomplete instead of claiming to hold the lists "as
    they stood when this history began" (kittrial-5bb.229 finding 6).

    ``unknown`` names the lists this baseline holds as ``null`` because they could not be read
    (kittrial-5bb.229 rev-2 item 1). The sentence then says so and says the trail is incomplete for
    them. With the cap also folding entries in, the wording claims only the lists it could read: the
    fold cannot invent the names a list held when nobody could read it. The unknown-list clause is
    said ONCE, and the cap wording does not claim the trail leads to a list it cannot
    (kittrial-5bb.233 finding 6).

    Nothing about a previous re-base is carried in this sentence any more: the cap fold copies the
    baseline's ``rebased_over`` field forward instead, so the fact is data and this text may be
    squeezed freely (kittrial-5bb.233 revision 4, review items 1 and 3.1).
    """
    if dropped:
        if unknown:
            note=('baseline: the %d entr%s the trail dropped at its %d-entry cap are folded into the lists it could '
                  'read; the %s list could not be read and stays null (UNKNOWN), so the trail is incomplete for it'
                  %(dropped,'y' if dropped==1 else 'ies',AUTHORITY_CHANGES_MAX,' and '.join(unknown)))
        else:
            note=('baseline: the lists as the trail held them where it was cut to its %d-entry cap; the %d entr%s '
                  'dropped are folded in here, so the trail still leads to the lists'
                  %(AUTHORITY_CHANGES_MAX,dropped,'y' if dropped==1 else 'ies'))
    else:
        if late:
            note=('baseline: the lists as they stand at this change; this history held entries but no baseline, so '
                  'the trail before it is incomplete for these lists and nothing recorded what they were when it '
                  'began')
        else:
            note='baseline: the lists as they stood when this history began'
        if unknown:
            note+=('; the %s list could not be read, so the baseline holds null (UNKNOWN) for it and the trail is '
                   'incomplete for it'%' and '.join(unknown))
    if aside is not None:
        note+='; the previous audit was damaged and was kept beside the runtime as %s'%aside.name
    return note

def authority_change_fold(baseline,entries):
    """The ``{noun: [names]}`` a baseline holds after every entry in ``entries`` is applied to it.

    The trail is replayed exactly as the reader replays it (the last word on a name wins, and a
    baseline name is listed), so the state a cut trail is folded into is the state the reader would
    have computed for those names. A list the baseline holds as ``None`` (UNKNOWN) STAYS ``None``:
    the fold cannot invent the names a list held when nobody could read it, and an empty list there
    would be exactly the claim finding 2 forbids (kittrial-5bb.229 rev-2 item 1).
    """
    held={noun:(baseline or {}).get('lists',{}).get(noun) for noun in AUTHORITY_CHANGES_LISTS}
    lists={noun:set(held[noun] or ()) for noun in AUTHORITY_CHANGES_LISTS}
    for item in entries:
        if item['change']=='remove':lists[item['list']].discard(item['actor'])
        else:lists[item['list']].add(item['actor'])
    return {noun:(sorted(lists[noun]) if held[noun] is not None else None) for noun in AUTHORITY_CHANGES_LISTS}

def authority_change_precheck(root,action,changes=True):
    """Refuse an ADD that WOULD change the list on a damaged audit; refuse any command on a path that is not a regular file.

    A REMOVAL is NOT refused for a damaged file: ``record_authority_change`` keeps it beside the
    runtime under a dated name and starts a fresh history with the removal in it (kittrial-5bb.192
    review item 1). ``changes`` says whether this command would really change the list: a no-op ADD
    (the name is already listed) is NOT refused, because the release before this audit exited 0 for
    it and a wrapper that re-runs its bare ``operators add`` must keep working (round-2 review item
    4); only a grant that would change something pays the price of moving the file by hand. Called
    BEFORE the lock, so a refusal costs nothing at all: no lock file, nothing written.
    """
    _,_,damage=read_authority_changes(root)
    if damage is None:return
    if damage[0]=='not-a-regular-file':
        raise AuthorityAuditDamaged(authority_audit_refusal(root,damage,'remove' if action=='remove' else 'add'))
    if action=='add' and changes:
        raise AuthorityAuditDamaged(authority_audit_refusal(root,damage,'add'))

def record_authority_change(root,noun,action,actor,operator,reason):
    """Append one recorded list change and return the entry written.

    Called only when the list really changes, from inside ``deployment_config_lock`` and
    BEFORE the configuration is written: a host crash between the two leaves an audit entry
    with no change - the safer mistake, the same ordering ``adopt_actor`` uses.

    A damaged FILE is handled here (kittrial-5bb.192 review item 1, the coordinator's decision):
    a REMOVAL keeps the file beside the runtime and starts a fresh history, an ADD is refused, and
    a path that is not a regular file is refused for every command. A history with no baseline gets
    one here - the lists as they stand, read under the lock and before this change - so the replay
    starts from a known state and a listed-but-never-mentioned name really is a hand edit or an
    older kit (round-2 review item 1). A REMOVAL is never refused because one of the two lists
    cannot be read: that list is recorded as ``null`` (UNKNOWN) in the baseline and the removal
    goes on; only an ADD is refused while a list cannot be read (kittrial-5bb.229 rev-2 item 1).
    When a change needs room in the cap, the entries that make room are folded into a fresh
    baseline rather than lost, and the drop is named on stderr (review item 3e).

    The sentence saying a fresh history starts after a damaged audit is printed AFTER that fresh
    history has actually been written, so the kit never says it and then refuses (rev-2 item 1).
    """
    entries,baseline,damage=read_authority_changes(root)
    aside=None
    if damage is not None:
        if damage[0]=='not-a-regular-file' or action!='remove':
            raise AuthorityAuditDamaged(authority_audit_refusal(root,damage,'add' if action!='remove' else 'remove'))
        aside=set_aside_damaged_authority_changes(root,damage)
        reason=authority_change_set_aside_reason(aside,reason)
        entries=[];baseline=None
    # The history this change and any fold REPLACE, as it stood before the change: its verdict and
    # its own rebased_over field are what the fold copies and appends to (revision 4, items 1 and 2).
    replaced_entries=list(entries);replaced_baseline=baseline
    entry={'at':utc_stamp(),'operator':operator,'list':noun,'actor':actor,'change':action,'reason':reason}
    if baseline is None:
        listed,problem=authority_changes_current_lists(root)
        if problem is not None and action!='remove':
            raise ValueError(authority_change_baseline_problem_refusal(problem))
        unknown=[] if problem is None else [name for name in AUTHORITY_CHANGES_LISTS
                                            if listed is None or listed.get(name) is None]
        baseline=authority_change_baseline(listed,operator,
                                          authority_change_baseline_reason(aside,late=bool(entries),
                                                                           unknown=unknown),at=entry['at'])
    history=list(entries)
    history.append(entry)
    dropped=len(history)-AUTHORITY_CHANGES_MAX
    if dropped>0:
        # The oldest entries must go, and a trail cut at the head can no longer be replayed: the
        # state they recorded is carried forward in a fresh baseline, and the entries over the cap
        # are the newest ones (round-2 review item 1). A list the baseline holds as null (UNKNOWN)
        # stays null through the fold, so neither the baseline's reason nor this warning may claim
        # the trail still leads to it (kittrial-5bb.233 finding 6).
        unknown=[name for name in AUTHORITY_CHANGES_LISTS if baseline['lists'].get(name) is None]
        # The fold computes the READER's verdict on the history it replaces and appends an entry for
        # it when that history was a mismatch or damaged, and it copies the replaced baseline's
        # rebased_over field forward UNCHANGED either way: an audit that was ever re-based over a
        # mismatch says so for good, as data, however many folds follow (revision 4, review items 1
        # and 2; the revision-3 note-carrying inside the reason is gone).
        listed,problem=authority_changes_current_lists(root)
        verdict=authority_change_baseline_verdict(replaced_entries,replaced_baseline,None,listed)
        rebased=authority_change_rebased_over_carry(
            (replaced_baseline or {}).get('rebased_over'),
            authority_change_rebased_entry(verdict,entry['at'],operator,None))
        baseline=authority_change_baseline(authority_change_fold(baseline,history[:dropped]),operator,
                                           authority_change_baseline_reason(dropped=dropped,unknown=unknown),
                                           at=entry['at'],rebased_over=rebased)
        history=history[dropped:]
        tail=('what they recorded is folded into the baseline, so the trail still leads to the lists'
              if not unknown else
              'what they recorded is folded into the lists the baseline could read; the %s list stays null '
              '(UNKNOWN), so the trail does not lead to it'%' and '.join(unknown))
        print('WARNING: %d older entr%s dropped from %s: it keeps the last %d entries, and %s.'
              %(dropped,'y was' if dropped==1 else 'ies were',root/AUTHORITY_CHANGES_AUDIT,
                AUTHORITY_CHANGES_MAX,tail),
              file=sys.stderr)
    document={'schema_version':AUTHORITY_CHANGES_SCHEMA,'entries':history}
    if baseline is not None:document['baseline']=baseline
    atomic_private_write(root/AUTHORITY_CHANGES_AUDIT,json.dumps(document))
    if aside is not None:
        # Only now is it true (rev-2 item 1): the fresh history is on disk, so the sentence cannot
        # be followed by a refusal that leaves it false.
        print('The authority-changes audit %s is damaged (%s); it was kept beside the runtime as %s, and a fresh '
              'history starts with the change that follows.'%(root/AUTHORITY_CHANGES_AUDIT,damage[1],aside),
              file=sys.stderr)
    return entry

def authority_change_notice(noun,action,operator,reason):
    """The one sentence a list change without the new flags prints on stderr.

    It names exactly what to add, so the bare form the office wrapper uses keeps working and is
    never silently unattributed. With one flag given it names that flag's holder and asks for the
    other alone: a change made by a named operator is not called unattributed (kittrial-5bb.192
    review item 3c). ``restore-new``'s re-grant prints the same sentence with
    ``('restore-new','re-grant')`` when ``--actor`` or ``--reason`` was not given (round-2 review
    item 3), so an unattributed re-grant is as loud as an unattributed list change.
    """
    if operator is None and reason is None:
        return ('WARNING: this %s %s was recorded in %s without --actor OPERATOR and --reason TEXT, so the audit '
                'reads it as unattributed. Add --actor OPERATOR and --reason TEXT to say who changed the '
                'deployment authority and why.'%(noun,action,AUTHORITY_CHANGES_AUDIT))
    if reason is None:
        return ('WARNING: this %s %s by %s was recorded in %s without --reason TEXT, so the audit names %s but '
                'does not say WHY the change was made. Add --reason TEXT to say why the deployment authority was '
                'changed.'%(noun,action,operator,AUTHORITY_CHANGES_AUDIT,operator))
    return ('WARNING: this %s %s was recorded in %s without --actor OPERATOR, so the audit does not say WHO made '
            'the change (the reason you gave is recorded). Add --actor OPERATOR to name the operator who changed '
            'the deployment authority.'%(noun,action,AUTHORITY_CHANGES_AUDIT))

def authority_change_placeholder_notice(noun,action,dropped,operator):
    """The one sentence a REMOVAL prints when it accepted a printed placeholder instead of refusing.

    A removal must not be harder WITH the flags than without (kittrial-5bb.229 rev-2 item 3), so the
    literal ``--actor OPERATOR``/``--reason TEXT`` the printed re-grant commands carry are not a
    refusal on a removal: the placeholder is dropped, the entry is recorded without it, and this
    sentence says exactly what was recorded. Nothing is silent, and an ADD is still refused
    (finding 3), so a command copied from a warning and run unchanged does not record an operator
    named OPERATOR on a grant.

    It does NOT tell the operator to run the removal again "with the real value" (kittrial-5bb.233
    finding 4): the removal already happened, so a second one is a no-op that records nothing, and
    the unattributed entry stays unattributed. It says what is true instead - the entry keeps the
    gap, and the NEXT real change with ``--actor``/``--reason`` is what attributes a later state.
    """
    labels={'actor':'--actor OPERATOR','reason':'--reason TEXT'}
    given=' and '.join(labels[field] for field in dropped)
    recorded=('unattributed (operator null)' if operator is None else 'by %s'%operator)
    if operator is None:
        stays=('That entry is recorded WITHOUT an operator and stays unattributed. Running the removal again records '
               'nothing: the name is already gone, so the removal is a no-op. The next real change is what carries '
               'an operator.')
    else:
        stays=('That entry is recorded without a reason and stays without one. Running the removal again records '
               'nothing: the name is already gone, so the removal is a no-op. The next real change with '
               '--reason TEXT is what records why.')
    return ('WARNING: %s %s the placeholder the printed re-grant commands carry, not a real value. A REMOVAL is '
            'never refused for it, and the placeholder is not recorded as a real value: this %s %s is recorded %s. %s'
            %(given,'is' if len(dropped)==1 else 'are',noun,action,recorded,stays))

def authority_change_listed_operators(cfg):
    """The names the deployment lists as operators, or ``()`` when that value cannot be read.

    The literal ``--actor OPERATOR`` is a real name only while an operator this deployment lists
    carries it (kittrial-5bb.229 rev-2 item 3). A ``verifiers`` command needs that answer too, and
    an unusable ``operators`` value must NOT make it fail here: it lists nobody, so the literal is
    the placeholder, and the removal the reviewer's mirror case exercises goes on (rev-2 item 1).
    """
    try:return list(stored_operators(cfg))
    except (ValueError,TypeError,OSError,UnicodeError):return []

def authority_change_placeholder_refusal(operator,reason,action,listed_operators=()):
    """The refusal the literal ``--actor OPERATOR``/``--reason TEXT`` earns on an ADD, or ``None``.

    ``OPERATOR`` is the placeholder the printed re-grant commands carry only while no listed
    operator carries that name, so a real listed operator named ``OPERATOR`` is not locked out of
    attributing a change (kittrial-5bb.229 rev-2 item 3). A REMOVAL is never refused for either: it
    drops the placeholder and records the entry without it. The one answer is used BEFORE the lock
    (to refuse an add early and for free) and AGAIN inside it (kittrial-5bb.233 finding 5).
    """
    if action=='remove':return None
    if operator==AUTHORITY_CHANGE_PLACEHOLDER_ACTOR and operator not in set(listed_operators):
        return ('--actor %s is the placeholder the printed re-grant commands carry; replace it with the operator '
                'who is making the change, or the audit would record OPERATOR as a real name.'
                %AUTHORITY_CHANGE_PLACEHOLDER_ACTOR)
    if reason==AUTHORITY_CHANGE_PLACEHOLDER_REASON:
        return ('--reason %s is the placeholder the printed re-grant commands carry; replace it with a sentence '
                'saying why the deployment authority is changing.'%AUTHORITY_CHANGE_PLACEHOLDER_REASON)
    return None

def authority_change_placeholder_recheck(operator,reason,action,listed_operators=()):
    """Judge the placeholder ``--actor``/``--reason`` against the list read UNDER the lock.

    ``authority_change_arguments`` reads the list before the lock, so a change that removes a real
    operator named ``OPERATOR`` can land between that read and the write, and an add under
    ``--actor OPERATOR`` would then record a name nobody lists: the reviewer's ``race.py`` recorded
    an add by ``OPERATOR`` after the entry that removed ``OPERATOR`` (kittrial-5bb.233 finding 5).
    Re-made here, inside the same lock as the write, the two cannot both be recorded. A removal is
    still never refused for a placeholder: it drops it, exactly as before - and that is true here
    too, where the name can have stopped being listed between the two reads (revision 2, review item
    3.1). The REMOVAL side of the race used to stay open: ``--actor OPERATOR`` was read as a real
    name before the lock, another change removed ``OPERATOR``, and the removal then recorded an
    operator nobody lists. Under this lock it is judged again, and the now-unlisted placeholder is
    dropped so the entry is recorded unattributed, exactly as a removal that carried it all along.
    An ADD is still refused. Returns ``(operator,reason,dropped)``: ``dropped`` is the list of
    fields (``'actor'``/``'reason'``) the caller must say were not recorded.
    """
    if action!='remove':
        refusal=authority_change_placeholder_refusal(operator,reason,action,listed_operators)
        if refusal is not None:raise ValueError(refusal)
        return operator,reason,[]
    dropped=[]
    if operator==AUTHORITY_CHANGE_PLACEHOLDER_ACTOR and operator not in set(listed_operators):
        operator=None;dropped.append('actor')
    if reason==AUTHORITY_CHANGE_PLACEHOLDER_REASON:
        reason=None;dropped.append('reason')
    return operator,reason,dropped

def authority_change_reason_line_refusal(reason,flag='--reason'):
    """A sentence refusing a ``--reason`` that holds a line separator, or ``None``.

    The recorded reason goes on ONE line of the JSON and the reader prints it as one sentence, so a
    value holding a newline would read as several unexplained lines in the audit
    (revision 2, review item 3.6). The separators are the ones ``str.splitlines`` knows, named
    explicitly so the message says what was found.
    """
    for character in '\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029':
        if character in reason:
            return ('%s must be one line, and this value holds a line separator (%s). Give one sentence '
                    'without a line break.'%(flag,repr(character)))
    return None

def authority_change_arguments(args,noun,listed_operators=()):
    """Validate ``--actor``/``--reason`` for one list change; returns ``(operator,reason,notice)``.

    Both are optional, because the bare form ``admin.py --root RT operators add ACTOR`` (the
    office wrapper ``coord.sh``) must keep working. A value that IS given is normalised and
    checked here like ``adopt-actor``'s, and ``notice`` is the one sentence to print on
    stderr when one or both were not recorded, so the bare form is never silently unattributed.
    ``--actor``/``--reason`` may be given at most once: the parser refuses a repeat instead of
    recording the last value silently (kittrial-5bb.192 review item 4).

    The literal placeholders the printed re-grant commands carry are refused on an ADD
    (kittrial-5bb.229 finding 3) and never on a REMOVAL (rev-2 item 3): a removal must not be
    harder WITH the flags than without, so the placeholder is dropped, the entry is recorded
    without it and ``authority_change_placeholder_notice`` says so. ``OPERATOR`` is a placeholder
    only while no listed operator carries that name: ``operators add OPERATOR`` is still accepted,
    so a real operator named OPERATOR is not locked out of attributing a change (rev-2 item 3).
    This read is the one taken BEFORE the lock; the caller re-makes it under the lock
    (``authority_change_placeholder_recheck``), because the list can change in between
    (kittrial-5bb.233 finding 5).
    """
    from recovery import identity
    listed=set(listed_operators)
    operator=args.operator
    dropped=[]
    if operator is not None:
        operator=identity(operator,'Invalid operator identity')
        if operator==AUTHORITY_CHANGE_PLACEHOLDER_ACTOR and operator not in listed:
            authority_change_placeholder_recheck(operator,None,args.action,listed)
            dropped.append('actor');operator=None
    reason=args.reason
    if reason is not None:
        reason=reason.strip()
        if not reason:raise ValueError('--reason must be a sentence, not blank')
        line_refusal=authority_change_reason_line_refusal(reason)
        if line_refusal is not None:raise ValueError(line_refusal)
        if reason==AUTHORITY_CHANGE_PLACEHOLDER_REASON:
            authority_change_placeholder_recheck(None,reason,args.action,listed)
            dropped.append('reason');reason=None
        elif len(reason)>AUTHORITY_CHANGES_REASON_MAX:
            raise ValueError('--reason must be at most %d characters'%AUTHORITY_CHANGES_REASON_MAX)
    if dropped:
        notice=authority_change_placeholder_notice(noun,args.action,dropped,operator)
    else:
        notice=(authority_change_notice(noun,args.action,operator,reason)
                if operator is None or reason is None else None)
    return operator,reason,notice

def authority_change_list_arguments(args,noun):
    """Refuse the recording flags on ``list``: they were accepted and ignored (review item 4)."""
    given=[flag for flag,value in (('--actor',args.operator),('--reason',args.reason)) if value is not None]
    if given:
        raise ValueError('%s list takes no %s: it changes nothing, so the flag would be accepted and ignored. '
                         'The recording flags are for %s add and %s remove.'
                         %(noun,' or '.join(given),noun,noun))

def authority_changes_current_lists(root):
    """``(lists, problem)``: each list as the deployment holds it, or ``None`` when it cannot be read.

    Reads each list ON ITS OWN (kittrial-5bb.229 finding 2): a ``deployment.private.json`` whose
    ``verifiers`` value cannot be used no longer hides the readable ``operators`` list. ``lists``
    maps each noun to its names, or to ``None`` when that one alone could not be read; a file that
    cannot be read at all makes ``lists`` ``None``. ``problem`` names each unreadable list (or the
    whole file) and is ``None`` when both could be read. Reads only, and never raises: the reader
    must still show the trail when the lists cannot be read, saying beside it that they could not.
    """
    try:
        cfg=config(root)
    except (OSError,UnicodeError,ValueError,TypeError) as error:
        return None,'%s'%error
    lists={};problems=[]
    for noun,reader in (('operators',stored_operators),('verifiers',stored_verifiers)):
        try:lists[noun]=list(reader(cfg))
        except (OSError,UnicodeError,ValueError,TypeError) as error:
            lists[noun]=None;problems.append('%s: %s'%(noun,error))
    return lists,('; '.join(problems) if problems else None)

def authority_change_replay(entries,listed,noun,baseline=None):
    """Replay one list's trail against that list as it is now (kittrial-5bb.192 review item 3a).

    An entry holds no before/after of the list itself, so the trail can only be replayed: the last
    entry the trail holds for a name is the trail's last word on it, and a name the baseline holds
    is the trail's word for the state its history began in. With a baseline to replay from, a name
    the trail never mentions IS a hand edit or a change made by an older kit; without one - a file
    written before this kit, or by hand - the trail may simply be older than the lists, and the
    note says so (round-2 review item 1).

    ``None`` when the baseline holds THIS list as ``null`` (UNKNOWN): it could not be read when that
    history began, so there is no known state to replay from and the reader must say the trail is
    incomplete for the list rather than replay it from an empty one (kittrial-5bb.229 rev-2 item 1).
    """
    if baseline is not None and baseline['lists'].get(noun) is None:return None
    last={}
    if baseline is not None:
        for name in baseline['lists'].get(noun) or ():last[name]='baseline'
    for item in entries:
        if item['list']==noun:last[item['actor']]=item['change']
    written=list(listed.get(noun,[]))
    listed_twice=sorted({name for name in written if written.count(name)>1})
    current=sorted(set(written))
    expected=sorted(name for name,change in last.items() if change!='remove')
    return {'agrees':current==expected,
            'current':current,
            'trail_expects':expected,
            'listed_but_last_removed':sorted(name for name in current if last.get(name)=='remove'),
            'listed_but_not_in_trail':sorted(name for name in current if name not in last),
            'trail_added_but_not_listed':sorted(set(expected)-set(current)),
            'listed_more_than_once':listed_twice}

def authority_changes_lists_phrase(nouns):
    """``the current <noun> list``/``the current lists``, for a note that must not overclaim.

    With one list unreadable the note can only speak for the lists it could compare: saying "the
    current lists" would claim the other one too (kittrial-5bb.229 rev-2 item 2).
    """
    if len(nouns)==len(AUTHORITY_CHANGES_LISTS):return 'the current lists'
    return 'the current %s list'%' and '.join(nouns)

def authority_changes_incomplete_sentence(incomplete,problem,unknown_in_baseline=()):
    """The sentence for each list this read cannot compare, the unreadable list named FIRST.

    ``incomplete`` are the lists with no replay, in ``AUTHORITY_CHANGES_LISTS`` order. A list is in
    it because the deployment could not be read now (``problem`` names it) or because the baseline
    this trail begins with holds it as ``null`` (UNKNOWN): it could not be read when that history
    began (kittrial-5bb.229 rev-2 item 1). The caller puts this sentence BEFORE anything about the
    lists that could be compared, so the unreadable list is named first (rev-2 item 2).
    """
    reasons=[]
    for noun in incomplete:
        if noun in unknown_in_baseline:
            reasons.append('the baseline this trail begins with holds the %s list as null (UNKNOWN), because it could '
                           'not be read when that history began'%noun)
        else:
            reasons.append(problem or 'it could not be read')
    return ('The trail is incomplete for %s: %s. This read cannot say whether the trail leads to that list.'
            %(' and '.join(incomplete),'; '.join(reasons)))

def authority_changes_replay_note(replay,entries,capped,problem,baseline=None,unknown_in_baseline=()):
    """The plain sentence beside the entries: does the trail lead to the lists as they are now?

    ``capped`` says only that the trail HOLDS its cap (200 entries). It must never say entries were
    dropped: at exactly 200 with nothing dropped yet, that was untrue (round-2 review item 1). What
    the cap does with the entries that make room is said as the policy it is. A list that could not
    be read has no replay (``None``): the note then says the trail is incomplete for that list and
    that this read cannot say whether it leads to it (kittrial-5bb.229 finding 2), exactly as it
    says the trail is incomplete when the history has no baseline (finding 6) or when the baseline
    holds the list as ``null`` (rev-2 item 1). The incomplete sentence comes FIRST, so the
    unreadable list is named first (rev-2 item 2), and everything after it speaks only for the
    lists this read could compare.
    """
    if problem is not None and replay is None:
        return ('WARNING: the trail cannot be compared with the current lists: %s. The audit records only the '
                'changes the four list commands made here, so this read cannot say whether the trail leads to '
                'the lists.'%problem)
    incomplete=[noun for noun in AUTHORITY_CHANGES_LISTS if replay is None or replay.get(noun) is None]
    readable=[noun for noun in AUTHORITY_CHANGES_LISTS if noun not in incomplete]
    note=[]
    if incomplete:
        note.append(authority_changes_incomplete_sentence(incomplete,problem,unknown_in_baseline))
    if not entries and baseline is None:
        if incomplete:
            note.append('No trail yet: no operator or verifier list change has been recorded here, so there is '
                        'nothing to replay. The lists above are the ones this deployment holds and could be read; '
                        'the first change that CAN start the trail does. A REMOVAL is never refused for a list that '
                        'cannot be read: it starts the trail and the baseline records that list as null (UNKNOWN), '
                        'so the trail is incomplete for it. A GRANT (an add) is refused while a list cannot be read. '
                        'Reading again after a change says whether the trail leads to the lists.')
        else:
            note.append('No trail yet: no operator or verifier list change has been recorded here, so there is '
                        'nothing to replay. The lists above are the ones this deployment holds; the first change '
                        'starts the trail with a baseline of them, and reading again after it says whether the trail '
                        'leads to them.')
        return ' '.join(note)
    parts=[];listed_twice=[]
    for noun in readable:
        item=None if replay is None else replay.get(noun)
        if item is None:
            continue
        if item['listed_more_than_once']:
            listed_twice.append('%s in %s'%(', '.join(item['listed_more_than_once']),noun))
        if item['agrees']:continue
        detail=[]
        if item['listed_but_last_removed']:
            detail.append('the list holds %s, whose last recorded change is a remove'
                          %', '.join(item['listed_but_last_removed']))
        if item['trail_added_but_not_listed']:
            detail.append('the trail adds %s but the list does not hold it'
                          %', '.join(item['trail_added_but_not_listed']))
        if item['listed_but_not_in_trail']:
            detail.append('the list holds %s, which the trail never mentions'
                          %', '.join(item['listed_but_not_in_trail']))
        parts.append('%s: %s'%(noun,'; '.join(detail)))
    if readable and parts:
        note.append('WARNING: the trail does not lead to %s - '%authority_changes_lists_phrase(readable)
                    +' | '.join(parts)+'.')
        if baseline is None:
            note.append('A hand edit of deployment.private.json leaves no entry here; so does a list change made by a '
                        'kit older than this one. This trail does not begin with a baseline either, so it may simply '
                        'be older than the lists: nothing here can tell those apart. The trail is incomplete for '
                        'these lists.')
        else:
            note.append('A hand edit of deployment.private.json leaves no entry here; so does a list change made by a '
                        'kit older than the baseline this trail begins with (at %s).'%baseline['at'])
        if incomplete:
            # A mismatch of a list this read COULD compare is reported although another list could not be
            # compared (kittrial-5bb.233 finding 1a): a script that reads only replay.agrees must see the
            # false, not the null the incomplete read would otherwise answer.
            note.append('This mismatch is reported although the trail is incomplete for %s: replay.agrees is false '
                        'because a list this read could compare does not agree, even though the other list could '
                        'not be compared.'%' and '.join(incomplete))
    elif readable and baseline is None:
        note.append('The trail leads to %s, but it does not begin with a baseline, so it was written '
                    'before this kit or by hand and may be older than the lists. The trail is incomplete for these '
                    'lists.'%authority_changes_lists_phrase(readable))
    elif readable:
        note.append('The trail leads to %s: every name listed now was put there by an entry or by the '
                    'baseline this trail begins with (at %s), and every name the trail adds is listed.'
                    %(authority_changes_lists_phrase(readable),baseline['at']))
    if listed_twice:
        note.append('WARNING: deployment.private.json lists %s more than once; the trail compares names as a set.'
                    %'; '.join(listed_twice))
    if capped:
        if unknown_in_baseline:
            # The fold cannot invent the names a null (UNKNOWN) list held, so the trail cannot lead to
            # it however many entries the cap folds in (kittrial-5bb.233 finding 6).
            note.append('The trail is at its cap of %d entries: the newest are kept, and when the next change needs '
                        'room the oldest entries are folded into the baseline rather than lost; the %s list stays '
                        'null (UNKNOWN) there, so the trail does not lead to it.'
                        %(AUTHORITY_CHANGES_MAX,' and '.join(unknown_in_baseline)))
        else:
            note.append('The trail is at its cap of %d entries: the newest are kept, and when the next change needs room '
                        'the oldest entries are folded into the baseline rather than lost, so the trail still leads to '
                        'the lists.'%AUTHORITY_CHANGES_MAX)
    return ' '.join(note)

def authority_changes_replay_state(entries,baseline,listed):
    """``(agrees,state,replay)`` exactly as the reader answers for a readable history and lists.

    The ONE place the reader's verdict is computed, so ``authority-changes`` and the verdict
    ``authority-changes-baseline`` records on the history it replaces cannot disagree
    (kittrial-5bb.233 revision 2, review item 2a). ``listed`` is the mapping
    ``authority_changes_current_lists`` answers; a list it holds as ``None`` has no replay and the
    read is ``incomplete`` for it. ``no-trail`` means there is nothing to replay at all.
    """
    if listed is None:return None,None,None
    replay={noun:(None if listed[noun] is None else authority_change_replay(entries,listed,noun,baseline))
            for noun in AUTHORITY_CHANGES_LISTS}
    no_trail=not entries and baseline is None
    comparable=[noun for noun in AUTHORITY_CHANGES_LISTS if replay[noun] is not None]
    mismatched=[noun for noun in comparable if not replay[noun]['agrees']]
    if no_trail:
        # No trail at all: there is nothing to replay, so the state is still no-trail even when
        # the lists hold names (the note says no change was recorded here).
        agrees=None;state='no-trail'
    elif mismatched:
        # A list this read COULD compare disagrees, so the answer is false even when the other
        # list could not be compared at all (kittrial-5bb.233 finding 1a): a script that reads
        # only replay.agrees sees the mismatch instead of a null it would have to interpret.
        agrees=False;state='mismatch'
    elif len(comparable)<len(AUTHORITY_CHANGES_LISTS):
        # No comparable list mismatches, and one could not be compared: this read cannot say.
        agrees=None;state='incomplete'
    else:
        agrees=True;state='agrees'
    return agrees,state,replay

def authority_change_baseline_verdict(entries,baseline,damage,listed):
    """The reader's verdict on the history ``authority-changes-baseline`` would replace.

    ``{'state', 'unexplained', 'detail'}``. ``damage`` comes from ``read_authority_changes``: a
    damaged history has the state ``damaged`` and the damage phrase as its detail, and no replay.
    Otherwise the state is the reader's own (``agrees``/``mismatch``/``incomplete``/``no-trail``),
    and a mismatch holds the names the trail did not explain PER LIST
    (``AUTHORITY_CHANGES_LISTS`` order) in ``unexplained``.
    """
    if damage is not None:
        return {'state':'damaged','unexplained':{},'detail':damage[1]}
    agrees,state,replay=authority_changes_replay_state(entries,baseline,listed)
    unexplained={}
    if state=='mismatch':
        for noun in AUTHORITY_CHANGES_LISTS:
            item=replay.get(noun)
            if item is None or item['agrees']:continue
            names=(item['listed_but_last_removed']+item['trail_added_but_not_listed']
                   +item['listed_but_not_in_trail'])
            if names:unexplained[noun]=names
    return {'state':state,'unexplained':unexplained,'detail':None}

def authority_change_rebased_over_lines(rebased_over):
    """The reader's OWN lines for a baseline's ``rebased_over`` field: one block per entry.

    The field is read as DATA, whatever the baseline's ``reason`` says. The reason text is the
    operator's sentence and may be squeezed freely; an entry is never a sentence and is never
    squeezed by one. Each block says the state, when the history was replaced, who replaced it, the
    file the replaced history was kept under, the per-list counts of names the trail did not explain
    and the first few of those names WHOLE; one more line counts the older entries the bound no
    longer lists (kittrial-5bb.233 revision 4, review items 1, 2 and 3.1).
    """
    if not rebased_over:return []
    lines=[]
    for entry in rebased_over.get('entries') or []:
        if entry['state']=='mismatch':
            what='was re-based (or folded) over a history that did NOT agree with the lists (a mismatch)'
        else:
            what='was re-based (or folded) over a history that was DAMAGED'
        shown=[]
        for noun in AUTHORITY_CHANGES_LISTS:
            count=entry['unexplained'][noun]
            if not count:continue
            names=', '.join(entry['names'][noun]) or 'none shown'
            if count>len(entry['names'][noun]):names+=' (+%d more)'%(count-len(entry['names'][noun]))
            shown.append('%s: %d not explained (%s)'%(noun,count,names))
        lines.append('This baseline %s: at %s, by %s, the replaced history kept as %s%s.'
                     %(what,entry['at'],entry['operator'] or 'nobody (unattributed)',
                       entry['kept_as'] or 'nothing (no file was kept)',
                       ('' if not shown else '; '+'; '.join(shown))))
    dropped=rebased_over.get('dropped') or 0
    if dropped:
        lines.append('%d older re-base or fold entr%s no longer listed in rebased_over.'
                     %(dropped,'y is' if dropped==1 else 'ies are'))
    return lines

def authority_changes_report(root):
    """``(report, note)`` for the ``authority-changes`` reader: the trail, the lists and the replay.

    The report prints the current lists beside the entries, counts and marks the entries that name
    nobody, prints the baseline the trail begins with and every audit file kept beside the runtime
    (both the damaged ones and the readable histories ``authority-changes-baseline`` replaced,
    under their own keys), and replays the trail against the lists (kittrial-5bb.192 review items
    3a and 3b, round-2 review items 1 and 2). ``replay.agrees`` is ``true`` when the trail leads to
    both lists, ``false`` when ANY list this read could compare does not agree - even when the
    other list could not be compared (it could not be read now, or the baseline holds it as
    ``null`` because it could not be read when that history began, kittrial-5bb.233 finding 1a) -
    and ``null`` only when no comparable list mismatches and some list could not be compared
    (``incomplete``) or when there is no trail at all (``no-trail``); ``replay`` itself is
    ``null`` when the lists cannot be read at all. The exit code is 0 in all of those cases, so a
    script must read ``replay.agrees`` rather than the exit status (round-2 review item 4).
    """
    entries,baseline,damage=read_authority_changes(root)
    if damage is not None:raise AuthorityAuditDamaged(authority_audit_refusal(root,damage,'read'))
    listed,problem=authority_changes_current_lists(root)
    capped=len(entries)>=AUTHORITY_CHANGES_MAX
    kept=authority_change_damaged_files(root)
    replaced=authority_change_replaced_files(root)
    # A list the baseline holds as null (UNKNOWN) could not be read when that history began: it has
    # no replay either, and the note says so in those words (kittrial-5bb.229 rev-2 item 1).
    unknown_in_baseline=[noun for noun in AUTHORITY_CHANGES_LISTS
                         if baseline is not None and baseline['lists'].get(noun) is None]
    report={'schema_version':AUTHORITY_CHANGES_SCHEMA,
            'entries':[dict(item,unattributed=True) if item['operator'] is None else item for item in entries],
            'unattributed_entries':sum(1 for item in entries if item['operator'] is None),
            'baseline':None if baseline is None else
                       {'at':baseline['at'],'operator':baseline['operator'],'reason':baseline['reason'],
                        'rebased_over':baseline.get('rebased_over'),
                        'entries':sum(len(baseline['lists'][noun]) for noun in AUTHORITY_CHANGES_LISTS
                                      if baseline['lists'][noun] is not None),
                        'unknown_lists':list(unknown_in_baseline),
                        'lists':{noun:(None if baseline['lists'][noun] is None else list(baseline['lists'][noun]))
                                 for noun in AUTHORITY_CHANGES_LISTS}},
            'damaged_files':kept,
            'replaced_files':replaced,
            'current_lists':listed,
            'current_lists_problem':problem}
    # The rebased_over field is read as its own data, never out of the reason text (revision 4,
    # review items 1 and 2): the raw field is in the JSON, a top-level boolean says whether any
    # entry is a mismatch, and the reader's own lines are printed beside everything else.
    rebased=baseline.get('rebased_over') if baseline is not None else None
    report['rebased_over']=rebased
    report['ever_rebased_over_mismatch']=any(entry['state']=='mismatch'
                                             for entry in (rebased or {}).get('entries') or [])
    if listed is None:
        report['replay']=None
        note=authority_changes_replay_note(None,entries,capped,problem,baseline,unknown_in_baseline)
    else:
        agrees,state,replay=authority_changes_replay_state(entries,baseline,listed)
        note=authority_changes_replay_note(replay,entries,capped,problem,baseline,unknown_in_baseline)
        report['replay']={'agrees':agrees,'state':state,'lists':replay,'note':note}
    if kept:
        note+=' The kit has set %d damaged audit file(s) aside beside this runtime - %s - and never removes them.'\
              %(len(kept),', '.join(kept))
    if replaced:
        # A readable history authority-changes-baseline replaced is NOT damaged, so it is said, and
        # listed under its own key, in those words (kittrial-5bb.233 revision 2, review item 2c).
        note+=' The kit has also kept %d earlier authority-changes histor%s beside this runtime under a '\
              '".replaced-" name - %s - and never removes them: they are the readable histories a fresh baseline '\
              'replaced, not damaged files.'%(len(replaced),'y' if len(replaced)==1 else 'ies',', '.join(replaced))
    for line in authority_change_rebased_over_lines(rebased):
        note+=' '+line
    if report['replay'] is not None:report['replay']['note']=note      # the JSON and stderr say the same thing
    return report,note

def authority_changes_baseline_operator_check(root,operator):
    """Refuse an operator this deployment does not list, for the fresh-baseline command.

    Called BEFORE the lock (so a wrong name costs nothing) and AGAIN inside it, against the
    operator list the write sees: an operator revoked between the two reads must not be recorded as
    the one who took the baseline (kittrial-5bb.233 revision 2, review item 3.2).
    """
    from keyed_records import require_configured_operator
    require_configured_operator(operator,operators(root,strict=True),
                                'take a fresh authority-changes baseline')

def authority_changes_baseline_command(root,operator,reason,accept_unexplained=False):
    """Take a FRESH authority-changes history with one baseline of the lists as they stand now.

    The way out when a history's baseline holds a list as ``null`` (UNKNOWN) and the value has been
    repaired: the reader says ``incomplete`` for that list for good, because the trail has no known
    state to replay it from (kittrial-5bb.233 finding 1). A fresh history starts from a known state
    again.

    A FRESH history, not a new baseline in place: the entries the old history holds describe changes
    made BEFORE this snapshot, so replaying them on top of it would corrupt the replay, and the old
    file is kept beside the runtime instead (``authority_change_keep_previous``). The lists are read
    before the lock (so an unreadable one refuses for free) and AGAIN under it (so the baseline is
    the lists the write sees). A list that cannot be read refuses the command: recording it as
    ``null`` is exactly the state the command exists to leave behind.

    Before it replaces anything it runs the READER's own verdict on the history being replaced; a
    mismatch or a damaged history refuses the command unless ``accept_unexplained`` says the operator
    has looked, because taking the baseline is not a way to make a warning go away (kittrial-5bb.233
    revision 2, review items 1, 2a and 2b). The verdict is recorded BOTH as the reason sentence and
    as an entry in the new baseline's ``rebased_over`` field: the field is the durable record, it is
    copied forward by every later re-base and by the cap fold, and nothing about it is parsed out of
    the reason any more (revision 4, review items 1 and 2). Returns ``(baseline, kept, verdict)``;
    the caller prints what it did and the reader's verdict.
    """
    path=root/AUTHORITY_CHANGES_AUDIT
    if path.is_symlink() or (os.path.lexists(str(path)) and not path.is_file()):
        raise AuthorityAuditDamaged(authority_audit_refusal(
            root,('not-a-regular-file','is not a regular file (a directory, a fifo or a symlink)'),'read'))
    reason=reason.strip()
    if not reason:raise ValueError('--reason must be a sentence, not blank')
    line_refusal=authority_change_reason_line_refusal(reason)
    if line_refusal is not None:raise ValueError(line_refusal)
    if reason==AUTHORITY_CHANGE_PLACEHOLDER_REASON:
        raise ValueError('--reason %s is the placeholder the printed re-grant commands carry; replace it with a '
                         'sentence saying why the fresh baseline is taken'%AUTHORITY_CHANGE_PLACEHOLDER_REASON)
    # The verdict on the history being replaced, and the free refusals: an unreadable list, and a
    # mismatch or a damaged history without the flag that says the operator has looked (review items
    # 2a and 2b). The composed reason must stay inside the recorded ceiling, or this kit's own file
    # would read as "not the history this kit writes", so the room left for the operator's sentence
    # is computed from the exact wording, the verdict and the kept name a current stamp would use.
    lists,problem=authority_changes_current_lists(root)
    if problem is not None:raise ValueError(authority_change_rebaseline_problem_refusal(problem))
    entries,existing,damage=read_authority_changes(root)
    verdict=authority_change_baseline_verdict(entries,existing,damage,lists)
    refusal=authority_change_unexplained_refusal(root,verdict,accept_unexplained)
    if refusal is not None:raise AuthorityAuditDamaged(refusal)
    kept_name=authority_change_aside_name(root,AUTHORITY_CHANGES_REPLACED).name
    room=authority_change_rebaseline_room(operator,verdict,kept_name)
    if len(reason)>room:raise ValueError(authority_change_reason_room_refusal(room))
    with deployment_config_lock(root):
        # An operator revoked since the check before the lock must not be recorded as the one who
        # took the baseline (kittrial-5bb.233 revision 2, review item 3.2).
        authority_changes_baseline_operator_check(root,operator)
        # The write's baseline must be the lists the deployment holds at the moment of the write,
        # and the verdict must be the one on the history actually replaced. The operator's sentence
        # is measured AGAIN here, because the history that verdict is about can have changed while
        # the lock was being taken (revision 3, review item 3.2).
        lists,problem=authority_changes_current_lists(root)
        if problem is not None:raise ValueError(authority_change_rebaseline_problem_refusal(problem))
        entries,existing,damage=read_authority_changes(root)
        verdict=authority_change_baseline_verdict(entries,existing,damage,lists)
        refusal=authority_change_unexplained_refusal(root,verdict,accept_unexplained)
        if refusal is not None:raise AuthorityAuditDamaged(refusal)
        prospective=authority_change_aside_name(root,AUTHORITY_CHANGES_REPLACED).name
        room=authority_change_rebaseline_room(operator,verdict,prospective)
        if len(reason)>room:raise ValueError(authority_change_reason_room_refusal(room))
        kept=authority_change_keep_previous(root)
        at=utc_stamp()
        # The field the new baseline carries: the replaced baseline's own field copied forward
        # UNCHANGED, plus one entry for the history this command replaced when that history was a
        # mismatch or was damaged. Nothing is carried in the reason (revision 4, items 1 and 2).
        rebased=authority_change_rebased_over_carry(
            (existing or {}).get('rebased_over'),
            authority_change_rebased_entry(verdict,at,operator,None if kept is None else kept.name))
        baseline=authority_change_baseline(lists,operator,
                                           authority_change_rebaseline_reason(
                                               operator,reason,None if kept is None else kept.name,verdict),
                                           at=at,rebased_over=rebased)
        document={'schema_version':AUTHORITY_CHANGES_SCHEMA,'entries':[],'baseline':baseline}
        atomic_private_write(path,json.dumps(document))
    return baseline,kept,verdict

def credential_actors(root,state_path,service_namespace=None):
    """Every worker credential of the web service with the name it writes under, and whether
    that name is somebody else's on this host (kittrial-5bb.184). Reads; changes nothing.

    A worker credential writes under the actor namespace its issuer chose. Before
    kittrial-5bb.184 an owner could choose a registered session actor, a name on the operator
    or verifier list or the service's own namespace, and the credential then acted as that
    actor. Such a credential is refused when it writes from that kit on; this lists them, so
    an operator can tell their owners. Nothing is revoked here: revoking is the owner's, in
    the web interface.

    ``tracker_rows`` says whether the project's tracker already has rows under the name (an
    assignee, a creator, a comment author). For a name that collides they may be the real
    actor's or the credential's: the rows cannot tell. For a name that does not, they are
    what a credential under that name wrote, or an old actor from before sessions were
    registered: worth a look when nobody remembers issuing it.

    ``collides`` now holds the rows in too (kittrial-5bb.188 item 1): a plain name the tracker
    was already holding before the credential was issued is refused when it writes, and the
    credential is listed here. A credential issued after that rule carries
    ``actor_rows_checked`` and is judged only against the rows older than its own issuance, so
    the rows it wrote itself are not held against it. A credential issued before the rule is
    judged by the rows once, and the outcome is kept on it (``actor_rows_checked`` or
    ``actor_rows_refused``; item 5). A name a superuser waived carries ``actor_waived``
    (item 4): it is listed as allowed -- ``collides`` null, ``refused_when_it_writes`` false,
    with ``waived``, ``waived_by_username``, ``waived_at``, ``waived_reason`` and an
    ``actor_allowed`` sentence -- because it writes. Rows inside an earlier same-name,
    same-owner credential's lifetime are not held either (item 3). An export that answers no
    rows is said as ``tracker_rows`` null, not false: the tracker was not read. The rows are
    parsed with the row bound of kittrial-5bb.141 (``record_json.loads_rows``,
    ``ROW_NESTING_MAX`` 750): rows nested up to 750 levels read normally, and an export that
    holds ANY unreadable row is one the tracker could not be read from -- ``tracker_rows``
    null for every credential of that project, with the unreadable row ids named beside it
    (``unreadable_rows``), so an operator sees there is something unread rather than "no
    such rows" (kittrial-5bb.221 revision 2). Beside such a null, ``refused_when_it_writes``
    is null too -- but only when ``collides`` is null: a name a cheap rule refuses (a session,
    a list, the service's own namespace) is refused at every write without reading any
    tracker, so it stays true and is not counted as unjudged. The command's closing sentence
    counts the credentials no rule could judge (``could_not_be_judged``, a field of the
    report), names the unreadable rows when an id is printable, and says per project which
    thing happened (kittrial-5bb.243 item N5; r3 review items 1 and 3).
    ``service_namespace`` is the namespace the web service was started with (its
    ``--actor-namespace``), when the operator says so: a credential named under it is refused
    at use too (kittrial-5bb.188 item 3).
    """
    import actor_names
    from datetime import datetime,timezone
    from sessions import registered_actors
    source=Path(state_path)
    if not source.is_file():raise ValueError('No web service state at %s'%source)
    try:state=json.loads(read_regular_text(Path(os.path.realpath(str(source)))))
    except (ValueError,RecursionError):raise ValueError('The web service state at %s is not readable as JSON'%source) from None
    if not isinstance(state,dict) or not isinstance(state.get('credentials'),dict):
        raise ValueError('The file at %s is not a web service state document'%source)
    users=state.get('users') if isinstance(state.get('users'),dict) else {}
    listed_operators,listed_verifiers=sorted(operators(root)),sorted(verifiers(root))
    def moment(value):
        if isinstance(value,(int,float)) and not isinstance(value,bool):
            return datetime.fromtimestamp(value,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        return value if isinstance(value,str) else None
    projects={}
    def project(name):
        if name not in projects:
            found={'on_host':False,'sessions':[],'marks':None}
            try:path=project_dir(root,name)
            except ValueError:path=None
            if path is not None and (path/'.beads/metadata.json').is_file():
                found['on_host']=True
                found['sessions']=registered_actors(path)
                try:
                    text=run_bd(root,name,['export','--all'])
                    rows=record_json.loads_rows(text)
                    unreadable=[row.get('id') if isinstance(row,dict) else None
                                for row in rows if not isinstance(row,dict) or row.get('malformed')]
                    if unreadable:
                        # kittrial-5bb.221 revision 2: an unreadable row may be the row that holds the
                        # name, so no name of this project can be judged; said as null with the row ids
                        # named, never as "no such rows". The ids an operator sees are bounded and
                        # checked like the 503 sentence's, and the count is a field too, so the JSON
                        # says it, not only stderr (kittrial-5bb.243 r2 review item 2). WHY the tracker
                        # was not read is a field as well, said as the thing that happened -- r3 item 1.
                        # EVERY unreadable row is counted, not only those with a non-empty
                        # string id: an error line, a number or a list among the rows is an
                        # unreadable row with no id, and counting only the id-bearing ones
                        # answered '0 unreadable row(s)' beside a project refused for exactly
                        # that (kittrial-5bb.247 NEW-1). The named ids are a subset.
                        named=[i for i in unreadable if isinstance(i,str) and i
                               and actor_names.ROW_ID.fullmatch(i)][:actor_names.NAMED_ROWS_MAX]
                        found['unreadable_rows']=named
                        found['unreadable_total']=len(unreadable)
                        found['not_read_reason']='it holds %d unreadable row(s)'%len(unreadable)
                        raise ValueError('the export holds %d unreadable row(s)'%len(unreadable))
                    if not rows:
                        # Which of the three happened, in the operator's words (r3 review item 1):
                        # bd answered nothing, bd answered the word null, or rows did not come.
                        found['not_read_reason']=('bd answered nothing (exit 0)' if not text.strip()
                                                  else 'bd answered null' if text.strip()=='null'
                                                  else 'the export answered no rows')
                        raise ValueError('the export answered no rows, or something that is not rows')
                    # A listing, and main's answer here: an export that answered nothing is
                    # ``tracker_rows`` null ("the tracker was not read"), never false ("the
                    # tracker has no names"), which an operator would take as a read. This read
                    # does NOT run the merge-slot decision ``endpoint.tracker_actors`` runs, so
                    # the empty-project decision does not reach it (kittrial-5bb.202 review of
                    # revision 2, F3: revision 2 had changed it to false).
                    found['marks']=actor_names.tracker_marks(rows)
                except subprocess.CalledProcessError:
                    found['marks']=None                # the tracker could not be read: said as null, not as "no rows"
                    found['not_read_reason']='bd failed (exit not 0)'
                except (OSError,ValueError,RecursionError):
                    found['marks']=None                # the tracker could not be read: said as null, not as "no rows"
                    found.setdefault('not_read_reason','bd could not be read')
            projects[name]=found
        return projects[name]
    out=[]
    for identifier in sorted(state['credentials']):
        credential=state['credentials'][identifier]
        if not isinstance(credential,dict) or credential.get('agent_id'):continue
        namespace=credential.get('actor')
        if not isinstance(namespace,str) or not namespace:continue         # it writes under its issuer's own account id
        name=credential.get('project_id')
        host=project(name) if isinstance(name,str) else {'on_host':False,'sessions':[],'marks':None}
        issued=credential.get('created_at')
        before=issued if isinstance(issued,(str,int,float)) and not isinstance(issued,bool) else None
        authors=None if host['marks'] is None else actor_names.tracker_names(host['marks'],before)
        reason=actor_names.collision(namespace,sessions=host['sessions'],operators=listed_operators,
                                     verifiers=listed_verifiers,authors=authors or (),
                                     service=(service_namespace,actor_names.SERVICE_NAMESPACE)
                                     if service_namespace else actor_names.SERVICE_NAMESPACE)
        issuer=users.get(credential.get('user_id')) if isinstance(users.get(credential.get('user_id')),dict) else {}
        waived=credential.get('actor_waived') if isinstance(credential.get('actor_waived'),dict) else None
        if waived is not None:
            # A superuser allowed this name on purpose (kittrial-5bb.188 item 4): it is not
            # colliding and it is not refused when it writes; the listing says who allowed it
            # and when, in plain words as well as in fields.
            reason=None
        item={'credential':identifier,'project':name,'project_on_host':host['on_host'],'label':credential.get('label'),
              'actor':namespace,'collides':reason,'revoked':bool(credential.get('revoked')),
              # kittrial-5bb.243 item N5, r2 item 2(a): beside a tracker that could not be
              # read, a name NO cheap rule refuses is "not read" (null, like tracker_rows:
              # the name may be anybody's), never a False that reads as "it may write". A
              # name a cheap rule refuses (a session, a list, the service namespace) IS
              # refused at every write without reading any tracker: true was right.
              'refused_when_it_writes':None if host['marks'] is None and reason is None else reason is not None,
              'tracker_rows':None if host['marks'] is None else actor_names.head(namespace) in {n for n,_ in host['marks']},
              'issued_by':credential.get('user_id'),'issued_by_username':issuer.get('username'),
              'created_at':moment(credential.get('created_at')),'last_used':moment(credential.get('last_used')),
              'expires_at':moment(credential.get('expires_at'))}
        if waived is not None:
            item['waived']=True
            item['waived_by']=waived.get('by')
            item['waived_by_username']=issuer.get('username')
            item['waived_at']=moment(waived.get('at'))
            item['waived_reason']=waived.get('reason')
            item['actor_allowed']='allowed by %s on %s' % (issuer.get('username') or waived.get('by') or 'a superuser',
                                                            item['waived_at'] or 'an unrecorded date')
        if host.get('unreadable_rows') is not None:
            # kittrial-5bb.221 revision 2: this project's tracker holds unreadable row(s), so
            # tracker_rows is null (could not be read) and the row ids are named, so an
            # operator sees there is something unread rather than "no such rows". The ids are
            # bounded and checked (kittrial-5bb.243 r2 review item 2), and the count says how
            # many there are in all.
            item['unreadable_rows']=host['unreadable_rows']
            item['unreadable_total']=host.get('unreadable_total',len(host['unreadable_rows']))
        if host.get('not_read_reason') is not None:
            # WHY the tracker was not read, in the operator's words (r3 review item 1).
            item['tracker_not_read']=host['not_read_reason']
        out.append(item)
    colliding=[item for item in out if item['collides'] is not None and not item['revoked']]
    unjudged=[item for item in out if item.get('tracker_rows') is None and item.get('project_on_host')
              and item.get('collides') is None]
    return {'schema_version':1,'state':str(source),'worker_credentials_with_a_name':len(out),
            'colliding_and_not_revoked':len(colliding),
            # Only names NO rule could judge: a name a cheap rule refuses (a session, a list,
            # the service's own namespace) is refused at every write without reading any
            # tracker, so it is not also counted as unjudged (r3 review item 3a).
            'could_not_be_judged':len(unjudged),'credentials':out}

class _OnceFlag(argparse.Action):
    """A flag that may be given at most once.

    argparse's default ``store`` keeps the LAST value silently, so ``--actor a --actor b``
    recorded ``b`` with nothing said (kittrial-5bb.192 review item 4). The second occurrence is
    refused instead: whose change it was must never depend on the order of the arguments. An
    ABBREVIATED spelling never reaches this action: the subparsers that take these flags
    (``operators``, ``verifiers``, ``restore-new`` and ``adopt-actor``) are built with
    ``allow_abbrev=False``, so argparse refuses ``--act``/``--reas`` itself with exit 2.

    The ONE mechanism for every admin.py flag that may be named at most once
    (kittrial-5bb.218, N4 of the .223 review): ``adopt-actor``'s flags used to be
    ``append`` arguments unwrapped and refused after the parse by a second mechanism
    (``one_flag_value``, kittrial-5bb.223 finding 4); they take this action instead, so
    one sentence refuses every repeated flag. ``authorized-keys --principal`` keeps
    ``key_principal``'s value check, which mirrors the wrapper's own run-time parse of the
    LINE's arguments - a validator, not a second CLI-flag mechanism.
    """
    def __call__(self,parser,namespace,values,option_string=None):
        if getattr(namespace,self.dest,None) is not None:
            raise ValueError('%s was given more than once; give it once. The value recorded would otherwise be the '
                             'last one, silently.'%(option_string or self.dest))
        setattr(namespace,self.dest,values)

def main():
    import interface_lock
    words=sys.argv[1:]
    root_parser=argparse.ArgumentParser(add_help=False)
    root_parser.add_argument('--root')
    root_options,remaining=root_parser.parse_known_args(words)
    root_arg=root_options.root
    command=remaining[0] if remaining else None
    participating=command in ('interface-apply','interface-reconcile','interface-verify','interface-report',
        'record-reconcile','reference-reconcile','capability-reconcile',
        'void-record','anchor-release','operators','restore-new')
    if root_arg is not None and participating:
        with interface_lock.held(Path(root_arg)):
            return _main()
    return _main()


def _main():
    p=argparse.ArgumentParser();p.add_argument('--root',required=True)
    sub=p.add_subparsers(dest='command',required=True)
    a=sub.add_parser('install');a.add_argument('--port',type=int,default=13317);a.add_argument('--unit',default='beads-team.service')
    a=sub.add_parser('add-project');a.add_argument('project')
    a=sub.add_parser('fenced-credentials',help='confirm or revoke the fenced credentials the web service suspended '
                     'after another kit wrote or restored its state (kittrial-5bb.607); run with the service stopped')
    a.add_argument('action',choices=FENCED_CREDENTIAL_ACTIONS);a.add_argument('--state',default=None,metavar='PATH')
    a=sub.add_parser('finish-project',help='complete a project creation the web interface started and that stopped half way')
    a.add_argument('project')
    a=sub.add_parser('project-creations',help='list the project creations the web interface started (JSON), or set the limit of project databases on this server')
    a.add_argument('--attention',action='store_true',help='only the ones that are running or that an operator must finish or remove')
    a.add_argument('--usage',action='store_true',help='how many project databases this server holds, and its limit')
    a.add_argument('--set-server-limit',type=int,metavar='N',help='set the limit of project databases (operator allowlist, audited); needs --actor')
    a.add_argument('--actor')
    a=sub.add_parser('remove-creation',help='remove a project creation that did not finish (operator allowlist); refuses a finished project and a running creation')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
    a=sub.add_parser('set-onboarding');a.add_argument('project');a.add_argument('--file',required=True)
    a=sub.add_parser('project-setting',help='read a project setting, or set the claiming setting: open (workers may claim open tasks) or assigned (only coordinators assign); setting needs --actor on the operator allowlist')
    a.add_argument('project')
    a.add_argument('--claiming',choices=['open','assigned'],default=None)
    a.add_argument('--actor')
    a=sub.add_parser('set-guidance',help='set the standing coordinator guidance every actor reads each run (operator allowlist, audited)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('guidance-status',help='which actors have acknowledged which guidance version (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True)
    a=sub.add_parser('clear-guidance',help='remove the project standing guidance and its audit record (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True)
    a=sub.add_parser('compact-guidance-acks',help='drop guidance acknowledgements for versions no longer current or previous (operator allowlist, audited)')
    a.add_argument('project');a.add_argument('--actor',required=True)
    a=sub.add_parser('handoff');a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('followon',help='record or withdraw a coordinator hand-back of an integrated-but-open task (operator allowlist, host journal)')
    a.add_argument('--project',required=True);a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('fault-clear',help='clear a lane\'s needs-investigation flag (operator allowlist, host journal)')
    a.add_argument('--project',required=True);a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('host-notes',help='local operator enrollment for private host notes, owner facts, lookup or owner to-dos')
    a.add_argument('--scope',choices=('notes','owner-facts','lookup','owner-todos'),default='notes')
    a.add_argument('operation',choices=('enroll','revoke'));a.add_argument('project')
    a.add_argument('--principal',required=True);a.add_argument('--actor',required=True)
    a.add_argument('--approved-by');a.add_argument('--approval')
    a=sub.add_parser('lookup-metrics',help='record or report durable weekly repeated-question metrics for a project')
    a.add_argument('operation',choices=('record','report'));a.add_argument('project')
    a.add_argument('--file',default=None);a.add_argument('--stdin',action='store_true')
    a.add_argument('--week',default=None);a.add_argument('--cohort',default=None)
    a.add_argument('--rollout',action='append',default=None)
    a=sub.add_parser('delegation-record',help='grant, narrow or revoke a delegation of a decision right (operator allowlist, host journal)')
    a.add_argument('--project',required=True);a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('decision-attest',help="attest a decision's exact text (operator allowlist, host journal)")
    a.add_argument('--project',required=True);a.add_argument('--actor',required=True);a.add_argument('--decision',required=True)
    a.add_argument('--digest',required=True,help='the digest decision-attest-read printed for the text you read')
    a.add_argument('--state',help='the web service state document, read only, if it is not the deployment\'s own')
    a=sub.add_parser('decision-attest-read',help="read-only: a decision's exact text, its digest and how it reads now")
    a.add_argument('--project',required=True);a.add_argument('--decision',required=True)
    a.add_argument('--state',help='the web service state document, read only, if it is not the deployment\'s own')
    a=sub.add_parser('decision-change',help='close, reopen, retype or relabel a decision that carries an attestation (operator allowlist)')
    a.add_argument('--project',required=True);a.add_argument('--actor',required=True);a.add_argument('--decision',required=True)
    a.add_argument('--change',required=True,choices=('close','reopen','type-decision','type-task','add-decision-label','remove-decision-label'))
    a.add_argument('--reason')
    a=sub.add_parser('delegation-check',help='read-only: the delegations of a project and which granted coordinator agents they cover')
    a.add_argument('--project',required=True)
    a.add_argument('--state',required=True,help='the existing web service state document (read only)')
    a=sub.add_parser('requirement-backfill');a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('requirement-apply');a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('requirement-reconcile');a.add_argument('project');a.add_argument('--operation-id',required=True)
    a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
    a.add_argument('--disposition',choices=['failed','released','complete'],default='released')
    a.add_argument('--issue-id',dest='issue_id',default=None,
                   help='with --disposition complete, the exact native record to confirm')
    a.add_argument('--state',help='the existing web service state document; required for terminal recovery')
    a=sub.add_parser('capability-apply',help='accept a batch of capabilities, or a direct revision 1 (operator allowlist, F3 evidence)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('capability-retire',help='retire a capability in favour of a successor key (operator allowlist, F3 evidence)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('capability-alias-reject',help='reject a pending capability alias (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('capability-alias-propose',help='propose a capability alias as a verified operator (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('capability-misses-clear',help='delete a project\'s capability lookup-miss log (telemetry; not backed up)')
    a.add_argument('project')
    a=sub.add_parser('reference-misses-clear',help='delete a project\'s reference lookup-miss log (telemetry; not backed up)')
    a.add_argument('project')
    a=sub.add_parser('sweep-temporaries',help='remove leftover atomic temporaries '
                     '(<name>.tmp-<pid>-<hex>: a crash between the temporary and its rename) from one '
                     'project\'s own coordination families; the write path is unchanged')
    a.add_argument('project')
    a.add_argument('--dry-run',action='store_true',dest='dry_run',help='name the files without removing them')
    a.add_argument('--min-age-minutes',type=int,dest='min_age_minutes',default=60,
                   help='only remove a temporary at least this old (default 60; minimum 5)')
    for command in ('interface-verify','interface-report'):
        a=sub.add_parser(command,help='offline pinned interface compatibility check; reports remain untrusted',allow_abbrev=False)
        a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
        if command=='interface-report':a.add_argument('--claimed',choices=['additive','breaking','unknown'],default='unknown')
    a=sub.add_parser('jjbp-interface-drafts',help='configure the one JJBP staging interface draft route (operator allowlist)',
                     allow_abbrev=False)
    a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('interface-apply',help='apply an interface draft (rev 1), revise (draft rev N+1 on defining area behalf) or accept (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True);a.add_argument('--state',help='HTTP authority state for live owner-backed program links')
    a.add_argument('--reason',default=None,help='audit reason when a configured operator accepts a bound JJBP staging draft')
    a=sub.add_parser('reference-apply',help='accept a reference catalog entry, or a batch of them with items (operator allowlist, F3 evidence)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('proposal-review',help='record a coordinator disposition on a requirement proposal (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('proposal-decide',help='record the owner decision on an escalated requirement proposal (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('proposal-http-records',help='list the proposal revisions and dispositions whose native author has an HTTP account or agent id shape, with their native creation time (read-only; run after an upgrade and after a rollback)')
    a.add_argument('project');a.add_argument('--before',default=None,help='only records natively created before this UTC stamp (YYYY-MM-DDTHH:MM:SSZ), the deploy time of the kit with the reservation')
    a.add_argument('--after',default=None,help='only records natively created at or after this UTC stamp; with --before, the window in which an older kit was the endpoint')
    a=sub.add_parser('proposal-settings',help='read or change the contribution settings: the actor map and the owner deciders (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True)
    a.add_argument('--map-actor',dest='map_actor',metavar='ACTOR',help='map a session actor to a person, with --to')
    a.add_argument('--namespace',metavar='NAME',help='map a session name (and NAME/..., NAME-...) to a person, with --to')
    a.add_argument('--to',metavar='IDENTITY',help='account:<uid> or person:<name>')
    a.add_argument('--unmap-actor',dest='unmap_actor',metavar='ACTOR');a.add_argument('--unmap-namespace',dest='unmap_namespace',metavar='NAME')
    a.add_argument('--add-decider',dest='add_decider',metavar='IDENTITY');a.add_argument('--remove-decider',dest='remove_decider',metavar='IDENTITY')
    for name in ('reference-reconcile','capability-reconcile','interface-reconcile','proposal-reconcile','record-reconcile'):
        a=sub.add_parser(name);a.add_argument('project');a.add_argument('--operation-id',required=True)
        a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
        a.add_argument('--disposition',choices=['failed','released','complete'],default='released')
        a.add_argument('--issue-id',dest='issue_id',default=None,
                       help='with --disposition complete, the exact native record to confirm')
        if name in ('interface-reconcile','record-reconcile'):a.add_argument('--state',help='existing web service authority state for interface recovery')
        if name=='record-reconcile':a.add_argument('--kind',choices=['requirement','reference','capability','interface','proposal'],required=True)
    a=sub.add_parser('void-record');a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('attest-delivery',help='a listed verifier reads a delivered BUNDLE file ON THIS HOST (its bytes, '
                                            'SHA-256 and advertised heads) and writes the verifier attestation from '
                                            'what it found; the review kit itself reads no bundle (kittrial-5bb.10). '
                                            'It authorizes the caller first, opens the path without following a '
                                            'symlink, requires a regular git bundle within a stated 2 GiB limit, '
                                            'hashes it in blocks, bounds git with a 60-second timeout, and refuses a '
                                            'remote delivery because it never contacts the remote')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--task',required=True)
    a.add_argument('--bundle',required=True,help='path to the delivered bundle file on this host')
    a.add_argument('--contribution',default=None,help='the contribution record comment id; the current one by default')
    a.add_argument('--verdict',choices=['verified','failed','unknown'],default='verified')
    a.add_argument('--commit',default=None,help="the observed delivered tip; the bundle's single advertised head by default")
    a.add_argument('--base-commit',dest='base_commit',default=None,help='the observed base; the declared base by default')
    a.add_argument('--method',default=None,help='how the observation was made (<= 200 characters)')
    a.add_argument('--reason',required=True,help='why this verdict (<= 1000 characters)')
    a.add_argument('--operation-id',dest='operation_id',default=None,
                   help='a stable id so an interrupted run retries as the same record')
    a=sub.add_parser('anchor-release',help='close a reference or capability anchor that holds no record and free its key, or with --duplicate release a named duplicate anchor of a key (operator allowlist)')
    a.add_argument('project');a.add_argument('--kind',choices=['reference','capability','interface'],required=True)
    a.add_argument('--issue-id',dest='issue_id',required=True);a.add_argument('--actor',required=True)
    a.add_argument('--reason',required=True)
    a.add_argument('--duplicate',action='store_true',
                   help='release a NAMED anchor of a duplicated key although it holds well-formed records; another anchor of the key must remain')
    a.add_argument('--set-aside-evidence',action='store_true',dest='set_aside_evidence',
                   help='with --duplicate: release an anchor that carries acceptance evidence; with live evidence, a remaining anchor must have live evidence too')
    a=sub.add_parser('revert-record');a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('operators',allow_abbrev=False,
                     help='the installation operator allowlist: who may run the operator-gated host '
                          'commands; add and remove are recorded in the authority-changes audit')
    a.add_argument('action',choices=['list','add','remove']);a.add_argument('actor',nargs='?')
    a.add_argument('--actor',dest='operator',default=None,metavar='OPERATOR',action=_OnceFlag,
                   help='with add/remove: the operator making this change, recorded in the authority-changes '
                        'audit (the change still applies without it, and the entry records null). Given twice, '
                        'refused')
    a.add_argument('--reason',default=None,action=_OnceFlag,
                   help='with add/remove: why the list is changed, recorded in the '
                        'authority-changes audit (at most %d characters). Given twice, refused'
                        %AUTHORITY_CHANGES_REASON_MAX)
    a.add_argument('--confirm','--confirm-revoke',action='store_true',dest='confirm_revoke',
                   help='with remove: acknowledge that this operator\'s earlier operator voids stop applying')
    a.add_argument('--a','--all','--all-revoked',action='store_true',dest='all_revoked',
                   help='with remove: name every affected entry instead of the first 5 (the warning truncates otherwise)')
    a=sub.add_parser('verifiers',allow_abbrev=False,
                     help='the capability verifiers list: actors whose capability-verify records read verified')
    a.add_argument('action',choices=['list','add','remove']);a.add_argument('actor',nargs='?')
    a.add_argument('--actor',dest='operator',default=None,metavar='OPERATOR',action=_OnceFlag,
                   help='with add/remove: the operator making this change, recorded in the authority-changes '
                        'audit (the change still applies without it, and the entry records null). Given twice, '
                        'refused')
    a.add_argument('--reason',default=None,action=_OnceFlag,
                   help='with add/remove: why the list is changed, recorded in the '
                        'authority-changes audit (at most %d characters). Given twice, refused'
                        %AUTHORITY_CHANGES_REASON_MAX)
    a.add_argument('--confirm','--confirm-revoke',action='store_true',dest='confirm_revoke',
                   help='with remove: acknowledge that this verifier\'s capability verifications stop reading verified')
    a=sub.add_parser('external-builder-contributions',help='read or flip the per-installation setting that allows '
                     'contributions carried for an external lane (kittrial-5bb.668; OFF by default; operator, audited)')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a=sub.add_parser('external-lanes',help='list or change the project\'s operator-kept list of external file-route '
                     'lanes {name, vendor, model family} (kittrial-5bb.668); changes need an operator and are audited')
    a.add_argument('action',choices=['list','set','remove'])
    a.add_argument('--project',required=True)
    a.add_argument('--name')
    a.add_argument('--vendor')
    a.add_argument('--model-family',dest='model_family')
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a=sub.add_parser('review-writes',help='read or set the per-installation switch that allows WRITING the new review-workflow record shapes (readers understand them either way; OFF by default)')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a=sub.add_parser('ci-gate',help='show, set, migrate audit, or resolve pending transitions for a project\'s .ci-gate.json CI gate (kittrial-5bb.680; CLI-only, operator allowlist)')
    a.add_argument('project',help='project name, or `migrate-audit` for deployment-wide r2 audit migration')
    a.add_argument('action',nargs='?',choices=['show','set','history','migrate-audit','resolve-pending'],default=None)
    a.add_argument('--mode',choices=list(CI_GATE_MODES),default=None)
    a.add_argument('--repository',default='')
    a.add_argument('--workflow',default='')
    a.add_argument('--required-job',dest='required_jobs',action='append',default=[])
    a.add_argument('--actor',default=None,help='required for set / resolve-pending: an actor on the deployment operator allowlist')
    a.add_argument('--discard',action='store_true',default=False,help='with resolve-pending: discard a stale/unapplied pending slot (audited)')
    a.add_argument('--reason',default='',help='with resolve-pending --discard: operator reason recorded in the audit')
    a=sub.add_parser('interface-breaking-writes',help='status or set breaking-by-decision writes for this installation (off by default)')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a=sub.add_parser('checkpoint-provenance-writes',help='operator-audited reader-first checkpoint rollout switch; OFF by default, existing provenance tasks refuse legacy writes')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a=sub.add_parser('bound-keys-only',help='read or set the per-installation setting that accepts bound keys '
                     'only: the forced command then refuses an authorized_keys line that names no project or no '
                     'principal (OFF by default; operator allowlist, audited)')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a.add_argument('--without-preview',action='store_true',
                   help='turn the setting on even when the keys file cannot be read or was only partly '
                        'inspected: the deliberate operator answer to the refusal that otherwise stops `on` '
                        '(kittrial-5bb.250 F2)')
    a.add_argument('--file',default=None,help='the authorized_keys file to preview (default: '
                   '~/.ssh/authorized_keys of this account): status and on name the lines of this kit and this '
                   'root that the setting refuses or would refuse')
    a=sub.add_parser('coordinator-rules',help='read or set the three per-installation rules of the coordinators '
                                              'design, slices 6 and 7: who may record which lifecycle fact, nobody '
                                              'passes their own work, and approval and the merge slot only for a '
                                              'listed actor of the project (all OFF by default; an installation '
                                              'that configures nothing behaves exactly as before)')
    a.add_argument('action',choices=['status','on','off'])
    # `action='append'` so a repeated `--rule` can be REFUSED rather than silently letting
    # the last one win (kittrial-5bb.197 review request 01a12894, item 6).
    a.add_argument('--rule',default=None,action='append',choices=list(COORDINATOR_RULE_KEYS),metavar='RULE',
                   help='which rule to flip (required for on/off, at most once): '
                        +'; '.join('%s: %s'%(key,COORDINATOR_RULE_HELP[key]) for key in COORDINATOR_RULE_KEYS))
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a=sub.add_parser('lifecycle-authors',help='read-only: every recorded lifecycle fact of a project, the actor who '
                                              'recorded it, and whether the lifecycle_authors rule would refuse it '
                                              '(run this before turning that rule on); writes nothing')
    a.add_argument('project')
    a.add_argument('--limit',type=int,default=None,
                   help='list at most this many tasks, in the order the export gives them; the counts cover '
                        'every task either way (default 200)')
    a=sub.add_parser('lifecycle-audit',help='read-only, paged lifecycle event attribution/approval audit; '
                                         'questionable evidence for operator review, not a finding of fraud')
    a.add_argument('project')
    a.add_argument('--limit',type=int,default=50)
    a.add_argument('--offset',type=int,default=0)
    a=sub.add_parser('lifecycle-void-generation',help='read-only: print the live native correction generation '
                     'and where the backup manifest that binds it lives (for the abandon comparison)',
                     allow_abbrev=False)
    a.add_argument('project')
    a=sub.add_parser('lifecycle_void_writes',help='read or flip the audited installation VOID writer gate (OFF by default)')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True)
    a=sub.add_parser('web_lifecycle_mark_writes',help='read or flip the separate audited web integration mark gate (OFF by default)')
    a.add_argument('action',choices=['status','on','off'])
    a.add_argument('--actor',required=True)
    for command, target in (('lifecycle-event-void','event'), ('lifecycle-event-retract','void_operation')):
        a=sub.add_parser(command,help='host-only lifecycle correction; native facts remain unchanged',allow_abbrev=False)
        a.add_argument('project');a.add_argument(target)
        a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
        a.add_argument('--evidence',required=True,action='append')
        a.add_argument('--operation-id',default=None,help='retain the returned identity for an exact retry after uncertainty')
    a=sub.add_parser('lifecycle-event-abandon',help='host-only: close one native correction comment that has NO host '
                     'entry (a cut before publication), without its original words; nothing native is written or '
                     'deleted and an issued void is never a target',allow_abbrev=False)
    a.add_argument('project');a.add_argument('comment_id',help='the native correction comment the audit lists as incomplete')
    a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
    a.add_argument('--evidence',required=True,action='append')
    a.add_argument('--operation-id',default=None,help='retain the returned identity for an exact retry after uncertainty')
    a=sub.add_parser('capability-verify',help='record verified capability checks (operator allowlist or verifiers list)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('design-verify',help='record trusted design-document checks from trace --verify --payloads (operator allowlist or verifiers list)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--file',required=True)
    a=sub.add_parser('authorized-keys',help='print the confined contributor and unrestricted operator authorized_keys lines for one public key')
    a.add_argument('--key-file',required=True,help='a file holding one plain OpenSSH public key line')
    a.add_argument('--role',choices=['contributor','operator','both'],default='both',
                   help='which line(s) to print (default: both, for different keys)')
    a.add_argument('--python',default=None,
                   help='interpreter in the contributor forced command (absolute paths are checked for '
                        'executable Python 3.10+; a bare name is resolved through the server account PATH '
                        'at connection time; default: this interpreter, or /usr/bin/python3)')
    a.add_argument('--comment',default=None,help='replace the key line comment')
    a.add_argument('--project',action='append',default=None,metavar='NAME',
                   help='bind the contributor line to this project (repeatable): the endpoint then refuses every '
                        'request of that key for another project. Without it the key may name any project')
    a.add_argument('--principal',action='append',default=None,metavar='NAME',
                   help='bind the contributor line to this principal (a lane, lane:NAME or person:NAME): the '
                        'endpoint then refuses every request of that key whose actor that principal does not own '
                        'in the project. Without it the key acts as any actor. Given twice, refused')
    a=sub.add_parser('authorized-keys-list',help='read-only: every line of authorized_keys, what it may do here, the '
                     'projects and the principal it is bound to, and whether it points at the installed kit')
    a.add_argument('--file',default=None,help='the authorized_keys file to read (default: ~/.ssh/authorized_keys of this account)')
    a=sub.add_parser('adopt-actor',help='give an existing actor to a principal (a lane) in one project, so a key '
                                        'bound to that principal may act as it; recorded in the adoption audit '
                                        '(operator allowlist)',allow_abbrev=False)
    a.add_argument('project',help='the project whose registry records the actor')
    a.add_argument('actor',metavar='ACTOR',help='the actor name to give to the principal, as it already appears in '
                                                'the project (a session actor, or an older name with tracker rows)')
    a.add_argument('--principal',required=True,action=_OnceFlag,default=None,metavar='NAME',
                   help='the principal (a lane, lane:NAME or person:NAME) that actor is to belong to (given twice, refused)')
    a.add_argument('--from',dest='from_principal',action=_OnceFlag,default=None,metavar='NAME',
                   help='the principal that currently owns the actor, required to MOVE an actor another principal '
                        'already owns: without it the move is refused (given twice, refused)')
    a.add_argument('--actor',required=True,dest='operator',action=_OnceFlag,default=None,metavar='OPERATOR',
                   help='the actor performing the adoption, on the deployment operator allowlist (given twice, refused)')
    a.add_argument('--reason',required=True,action=_OnceFlag,default=None,
                   help='why this actor is being adopted (recorded in the audit; given twice, refused)')
    a=sub.add_parser('actor-adoptions',help='read-only: the recorded actor adoptions (who gave which actor to which '
                                            'principal, when and why)')
    a.add_argument('project',nargs='?',help='only the adoptions of this project')
    a=sub.add_parser('authority-changes',help='read-only: the recorded changes of the installation operator and '
                                              'verifier lists (which list changed, who changed it, when and why)')
    a=sub.add_parser('authority-changes-baseline',allow_abbrev=False,
                     help='configured operator only: write a FRESH authority-changes history with one baseline of '
                          'the operator and verifier lists as they stand now (the way out when a history begins '
                          'with a list recorded as null/UNKNOWN)')
    a.add_argument('--actor',required=True,metavar='OPERATOR',action=_OnceFlag,
                   help='the configured operator taking the fresh baseline, recorded on it (given twice, refused)')
    a.add_argument('--reason',required=True,metavar='TEXT',action=_OnceFlag,
                   help='why the fresh baseline is taken, recorded on it (given twice, refused)')
    a.add_argument('--accept-unexplained',action='store_true',dest='accept_unexplained',
                   help='take the baseline although the history it replaces does not agree with the lists (or is '
                        'damaged), which the command records on the new baseline and refuses without this flag')
    a=sub.add_parser('backup');a.add_argument('projects',nargs='*',metavar='project')
    a.add_argument('--all',action='store_true',dest='all_projects',
                   help='back up every initialized project in this runtime in one run')
    a.add_argument('--http-state',default=None,metavar='PATH',action=_OnceFlag,
                   help='the live HTTP/web-service state file to back up with this run (the JSON and its '
                        'SQLite records file, copied consistently, mode 0600); without it the http_state '
                        'path recorded in deployment.private.json is used, then the office default '
                        '<RUNTIME_ROOT>/http-state.json when that file exists (kittrial-5bb.331)')
    a=sub.add_parser('task-files',allow_abbrev=False,
                     help='files attached to tasks (kittrial-5bb.380): verify PROJECT re-hashes every stored file; '
                          'purge PROJECT --closed-before DATE --actor OPERATOR [--dry-run] removes the bytes of '
                          'withdrawn files, of files on tasks closed before DATE, of orphans and of old temporary '
                          'files, never a file a live record needs; proxy-check --url PUBLIC_URL shows whether a '
                          'reverse proxy cuts an upload of the size limit')
    a.add_argument('operation',choices=['verify','purge','proxy-check'])
    a.add_argument('project',nargs='?')
    a.add_argument('--closed-before',dest='closed_before',default=None,metavar='YYYY-MM-DD')
    a.add_argument('--actor',default=None,metavar='OPERATOR')
    a.add_argument('--reason',default=None)
    a.add_argument('--dry-run',action='store_true',dest='dry_run')
    a.add_argument('--url',default=None,metavar='PUBLIC_URL')
    a.add_argument('--bytes',type=int,default=None,dest='bytes')
    a.add_argument('--cafile',default=None)
    a=sub.add_parser('backup-schedule',help='record, as an operator, that this runtime\'s backups are scheduled '
                                             'elsewhere (the project setup step then reads done; a systemd user '
                                             'unit that covers the project still wins) (operator allowlist)')
    a.add_argument('--note',metavar='TEXT',help='the one-line statement to record (at most %d characters); '
                                                'with --clear it must be absent'%BACKUP_SCHEDULE_NOTE_MAX)
    a.add_argument('--actor',required=True,metavar='OPERATOR',help='the operator recording it (operator allowlist)')
    a.add_argument('--clear',action='store_true',help='remove the recorded statement')
    a=sub.add_parser('retire-project',help='retire a partial or drill project: move it to retired/; deletes nothing (operator allowlist)')
    a.add_argument('project');a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
    a.add_argument('--force',action='store_true',
                   help='retire it although it looks like a working tracker (or could not be checked), holds the merge slot or has pending reservations')
    a=sub.add_parser('backup-authority',help='read only: the operators and verifiers a project backup records, '
                                             'against what this installation lists now')
    a.add_argument('project')
    a=sub.add_parser('open-item-label-check',help='read only, at deploy time: list the projects whose rows already carry '
                                                 'the label open-item or an open-item: label (exit 1 when any does, or '
                                                 'cannot be read)')
    a.add_argument('projects',nargs='*',metavar='project')
    a=sub.add_parser('merge-slot-report',help='read only: the projects whose merge slot is missing, damaged or cannot '
                                              'be read, with the merge-create repair (exit 1 when any is not healthy)')
    a.add_argument('projects',nargs='*',metavar='project')
    a=sub.add_parser('assignee-names',help='read only: rows whose assignee is not an exact actor id, with the '
                                           'identity candidates that currently carry that name (exit 1 when any '
                                           'is listed; a person decides the repair)')
    a.add_argument('projects',nargs='*',metavar='project')
    a.add_argument('--state',default=None,
                   help='the web service live authority document (default: ROOT/http-state.json)')
    a=sub.add_parser('backup-status')
    a.add_argument('--require-complete',action='store_true',dest='require_complete',
                   help='exit non-zero unless the last run covered every project (--all) and every initialized '
                        'project has a complete pair on disk')
    a.add_argument('--require-clean',action='store_true',dest='require_clean',
                   help='everything --require-complete checks, and also exit non-zero when any project is '
                        'recorded degraded (complete, but missing something it should carry); for a release gate')
    a=sub.add_parser('backup-copy');a.add_argument('destination',metavar='DEST',
                   help='copy under this off-machine directory every project whose last backup pair is '
                        'complete; a project that is not complete is skipped and named, the run exits '
                        'non-zero and publishes no completeness record')
    a.add_argument('--all-or-nothing',action='store_true',dest='all_or_nothing',
                   help='the older gate: copy nothing unless every initialized project has a complete pair '
                        '(backup-status --require-complete over the whole runtime)')
    a.add_argument('--require-clean',action='store_true',dest='require_clean',
                   help='also refuse when any project is recorded degraded; without it a degraded project is '
                        'copied and named')
    a=sub.add_parser('backup-repoint');a.add_argument('project')
    a=sub.add_parser('agent-credentials-extend-all',allow_abbrev=False,
                     help='preview or apply an agent credential extension under the saved policy while HTTP is stopped')
    a.add_argument('--actor',required=True,help='an actor on the deployment operator allowlist')
    a.add_argument('--reason',required=True,help='operator reason recorded with every applied extension')
    mode=a.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run',action='store_true',help='list eligible and refused credentials without extending them')
    mode.add_argument('--apply',metavar='PREVIEW',help='recheck and apply the targets from this dry run')
    a=sub.add_parser('restore-new',allow_abbrev=False,
                     help='restore a backup into a new project; --restore-operators/--restore-verifiers '
                          're-grant the authority the backup records, recorded in the authority-changes audit')
    a.add_argument('project');a.add_argument('destination')
    a.add_argument('--restore-operators',action='store_true',dest='restore_operators',
                   help='explicitly re-grant the operator allowlist entries the backup records that this '
                        'host no longer lists; off by default because the allowlist is deployment-wide '
                        'authority for every project and a stale backup must not undo a revocation')
    a.add_argument('--restore-verifiers',action='store_true',dest='restore_verifiers',
                   help='explicitly re-grant the capability verifiers the backup records that this host no '
                        'longer lists; off by default for the same reason as --restore-operators')
    a.add_argument('--actor',default=None,metavar='OPERATOR',action=_OnceFlag,
                   help='with --restore-operators/--restore-verifiers: the operator making the re-grant, recorded '
                        'in the authority-changes audit (the re-grant still applies without it, and the entry '
                        'records null, with one sentence on stderr). Given twice, or abbreviated, refused')
    a.add_argument('--reason',default=None,action=_OnceFlag,
                   help='with --restore-operators/--restore-verifiers: why the re-grant is made; the recorded '
                        'reason names restore-new and the source project and then this sentence, which must leave '
                        'room for that prefix inside the %d-character ceiling. Given twice, or abbreviated, refused'
                        %AUTHORITY_CHANGES_REASON_MAX)
    a.add_argument('--without-coordination',action='store_true',dest='without_coordination',
                   help='restore only the native tracker data of a backup whose coordination sidecar exists but '
                        'cannot be used (restore-new refuses such a backup without this flag); its sessions, '
                        'handoffs, requests, merge context and recorded operators and verifiers are not restored')
    a.add_argument('--without-rooms',action='store_true',dest='without_rooms',
                   help='do not restore this backup set\'s separate rooms file (backups/PROJECT.rooms.json); '
                        'the tracker, coordination sidecar and journals restore as usual, without rooms. '
                        'A damaged rooms file otherwise refuses the restore before anything is created')
    a.add_argument('--without-interviews',action='store_true',dest='without_interviews',
                   help='do not restore this backup set\'s separate interviews file (backups/PROJECT.interviews.json); '
                        'the tracker, coordination sidecar and journals restore as usual, without interviews. '
                        'A damaged interviews file otherwise refuses the restore before anything is created')
    a.add_argument('--without-standards',action='store_true',dest='without_standards',
                   help='do not restore this backup set\'s separate standards file (backups/PROJECT.standards.json); '
                        'the tracker, coordination sidecar and journals restore as usual, without standards. '
                        'A damaged standards file otherwise refuses the restore before anything is created')
    a.add_argument('--restore-http-state',action='store_true',dest='restore_http_state',
                   help='ALSO restore the runtime HTTP state pair this backup set carries (accounts, agents, '
                        'memberships; mode 0600). The ONLY way it comes back: without the flag a restore never '
                        'touches the live HTTP state. Every session recorded in it is revoked - '
                        'users and agents must sign in again - and --credentials says what happens to the '
                        'credentials. Refused while a web service is running; needs --credentials '
                        '(kittrial-5bb.331, kittrial-5bb.500)')
    a.add_argument('--credentials',choices=HTTP_CREDENTIALS_CHOICES,default=None,
                   help='REQUIRED with --restore-http-state, refused without it, no default: keep = the worker and '
                        'agent credentials in the restored state stay as the backup had them (one revoked since then '
                        'is live again); revoke = every worker and agent credential in it is revoked. Every session '
                        'in the restored state is revoked either way')
    a.epilog=('Exit status: 0 restored; 3 restored, but --restore-operators/--restore-verifiers could not '
              're-grant (another change held the deployment lock, or the authority-changes audit is damaged): '
              'the last lines say what, with the commands to re-grant it; 1 failed. --actor OPERATOR and '
              '--reason TEXT are recorded on every re-grant in the authority-changes audit, and one sentence on '
              'stderr says so when they were not given. Compare a backup with this installation: '
              'backup-authority PROJECT.')
    a=sub.add_parser('reconcile-request');a.add_argument('project');a.add_argument('--request-id',required=True)
    a.add_argument('--actor',required=True);a.add_argument('--reason',required=True)
    a.add_argument('--disposition',choices=['failed','released','complete'],default='released')
    a.add_argument('--issue-id',dest='issue_id',default=None,
                   help='with --disposition complete, the exact labelled native issue to confirm and attach')
    a.add_argument('--any-actor',action='store_true',dest='any_actor',
                   help='with --disposition released (or failed on a receipt with no recorded actor), open the request ID to any actor')
    a=sub.add_parser('service');a.add_argument('action',choices=['start','stop','restart','status'])
    a=sub.add_parser('credential-actors',help='list the web service\'s worker credentials and whether the name each writes under is somebody else\'s on this host (reads only)')
    a.add_argument('--service-namespace',default=None,metavar='NS',dest='service_namespace',
                   help='the namespace the web service was started with (its --actor-namespace): a credential named '
                        'under it is listed as refused too. Without it only http is judged')
    a.add_argument('--state',required=True,help='the web service state document (the --state of http_service.py)')
    a=sub.add_parser('interview-links',allow_abbrev=False,help='prepare interview web state for a stopped-office rollback or re-upgrade')
    a.add_argument('action',choices=('prepare-downgrade','revoke-unfinished'))
    a.add_argument('--http-state')
    a.add_argument('--reason')
    a=sub.add_parser('record-store')
    a.add_argument('--state',required=True,
                   help='the HTTP service state document (its --state); the record store is '
                        '<state>.records.sqlite3. Both must already exist: a missing path is '
                        'refused, never created')
    a.add_argument('--reset-high-water',action='store_true',dest='reset_high_water',
                   help='set the record store high-water mark to the current clock and clear suspicion '
                        '(keeps jump_credit); the auth-clock recovery after a corrected forward jump')
    a=sub.add_parser('journal');a.add_argument('project')
    a.add_argument('--retention',type=float,default=None,
                   help='uncertain-reservation window in seconds for this command (default 7 days)')
    a.add_argument('--committed-retention',type=float,dest='committed_retention',default=None,
                   help='replayable committed-receipt window in seconds (default 1 day)')
    a.add_argument('--reclaim-expired',action='store_true',
                   help='compact identities whose receipt window has closed into tombstones')
    a.add_argument('--prune-before',type=float,default=None,
                   help='hard-remove identities last touched before this epoch second (after reconciling)')
    a.add_argument('--reset-high-water',action='store_true',dest='reset_high_water',
                   help='set the high-water mark to the current clock and clear clock suspicion (after a clock correction)')
    a.add_argument('--stats',action='store_true',
                   help='report the journal size (rows by state, bytes on disk, bounds); this is the default inspection')
    a=sub.add_parser('standards',allow_abbrev=False,
                     help='manage project review standards, warn/block gate, waivers, commit observations, and departed owners')
    a.add_argument('standards_op',choices=['show','history','lint','draft-list','waivers','sign-off','notifications','put','rule-edit','set-gate','waive','draft-decide','record-commit','owner-departed'])
    a.add_argument('--project',required=True,action=_OnceFlag)
    a.add_argument('--actor',default=None,action=_OnceFlag)
    a.add_argument('--file',default=None,action=_OnceFlag)
    a.add_argument('--reason',default=None,action=_OnceFlag)
    a.add_argument('--mode',choices=['warn','block'],default=None,action=_OnceFlag)
    a.add_argument('--rule',default=None,action=_OnceFlag)
    a.add_argument('--task',default=None,action=_OnceFlag)
    a.add_argument('--contribution',default=None,action=_OnceFlag)
    a.add_argument('--commit',default=None,action=_OnceFlag)
    a.add_argument('--until',default=None,action=_OnceFlag)
    a.add_argument('--draft',default=None,action=_OnceFlag)
    a.add_argument('--decision',choices=['accept','reject'],default=None,action=_OnceFlag)
    a.add_argument('--status',choices=['pending','accepted','rejected'],default=None,action=_OnceFlag)
    a.add_argument('--format',choices=['json','text','markdown'],default=None,dest='std_format',action=_OnceFlag)
    a.add_argument('--owner',default=None,action=_OnceFlag)
    a.add_argument('--version',type=int,default=None,action=_OnceFlag)
    a.add_argument('--expected-version',type=int,default=None,dest='expected_version',action=_OnceFlag)
    args=p.parse_args()
    # kittrial-5bb.454 (the trust boundary): no host command acts under an HTTP-shaped actor or a look-alike. Asked
    # first, before the root or anything else is looked at, of the value of the command's own --actor option however
    # it was spelled (a command's positional name, such as the verifier that `verifiers add` names, is not its actor).
    from reserved_comments import refuse_http_actor
    chosen=p._subparsers._group_actions[0].choices.get(args.command)
    for action in (chosen._actions if chosen is not None else []):
        value=getattr(args,action.dest,None) if '--actor' in action.option_strings else None
        if isinstance(value,str):
            try:refuse_http_actor(value,False)
            except ValueError as error:raise ValueError('Invalid operator identity: %s'%error) from None
    root=root_path(args.root)
    if args.command=='interview-links':
        print(json.dumps(interview_link_maintenance(root,args.http_state,args.action,reason=args.reason),sort_keys=True))
    elif args.command=='install':install(root,args.port,args.unit)
    elif args.command=='add-project':add_project(root,args.project)
    elif args.command=='fenced-credentials':
        live,_origin=resolve_http_state_path(root,args.state)
        if live is None:raise SystemExit('No web service state file was found; nothing was changed.')
        # kittrial-5bb.607 r2 (item 7): the office lock as restore-new takes it, and a refusal that names this command.
        fd=office_service_lock(root,command='fenced-credentials',again='run fenced-credentials again')
        try:
            refuse_running_http_service(root,live,again=', then run fenced-credentials again',command='fenced-credentials')
            print(fenced_credentials(live,args.action))
        finally:
            os.close(fd)
    elif args.command=='finish-project':
        import project_creation
        result=project_creation.finish(root,args.project)
        already=result.pop('already',False)
        print(json.dumps(result,sort_keys=True))
        if already:
            print('%s is complete on the server already: there was nothing to finish. If it is not in the web '
                  'interface, the account that started it creates it again there (the same name), or a superuser '
                  'registers it.'%args.project,file=sys.stderr)
        else:
            print('Finished %s on the server. If it is not in the web interface yet, the account that started it '
                  'creates it again there (the same name), or a superuser registers it.'%args.project,file=sys.stderr)
    elif args.command=='project-creations':
        import project_creation
        if args.set_server_limit is not None:
            if not args.actor:raise ValueError('--set-server-limit requires --actor (an operator on the allowlist)')
            from recovery import identity
            print(json.dumps(project_creation.set_server_limit(root,args.set_server_limit,identity(args.actor,'Invalid actor identity')),sort_keys=True))
            print('The limit counts every project database on this server: archived and retired projects and '
                  'unfinished creations too. Every bd write gets slower as their number grows; see OPERATIONS, '
                  '"The cost of many projects on one server".',file=sys.stderr)
        elif args.usage:
            try:
                print(json.dumps(project_creation.server_usage(root),sort_keys=True))
            except RecursionError:
                # The same deep-nesting read as setup-status (kittrial-5bb.196 review, item 3):
                # answer with a sentence instead of a traceback.
                raise ValueError('The server usage could not be read: deployment.private.json nests too '
                                 'deeply to parse') from None
        else:
            found=project_creation.attention(root) if args.attention else project_creation.records(root)
            print(json.dumps(found,sort_keys=True,indent=1))
    elif args.command=='remove-creation':
        import project_creation
        result=project_creation.remove(root,args.project,args.actor,args.reason)
        print(json.dumps(result,sort_keys=True))
        if result['removed']=='damaged-record':
            print('The creation record of %s could not be read. It is kept as project-creations/%s and nothing else '
                  'was touched. %s'%(args.project,result['kept_as'],
                  'Nothing is under projects/%s, so the name is free again.'%args.project if result['name']=='free' else
                  'projects/%s exists and is now a project with no creation record: register it in the web interface '
                  'if it is complete, or retire it (admin.py retire-project %s --actor OPERATOR --reason REASON).'
                  %(args.project,args.project)),file=sys.stderr)
        elif result['name']=='free':
            print('Removed the creation record of %s. Nothing had been made for it, so the name is free again.'
                  %args.project,file=sys.stderr)
        else:
            print('Removed the unfinished creation of %s: its directory is retired and nothing was deleted. The '
                  'name stays retired, because a database of that name may be on the server.'%args.project,file=sys.stderr)
    elif args.command=='set-onboarding':
        import fcntl
        from onboarding import probe_endpoints, write_project
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            text=Path(args.file).read_text(encoding='utf-8-sig')
            write_project(path/'ONBOARDING.md',text)
        # Warn after the atomic write: an endpoint that refuses this project must never
        # be installed silently, but a warning must not block the operator's update.
        for warning in probe_endpoints(text,args.project,Path(__file__).resolve().parent):
            print(warning,file=sys.stderr)
        print('Project onboarding installed; back up the project after changes.')
    elif args.command=='project-setting':
        import fcntl
        from claiming import read as read_claiming, write as write_claiming
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        if args.claiming is None:
            print(json.dumps(read_claiming(path),sort_keys=True,indent=2))
        else:
            from keyed_records import require_configured_operator
            # The operator allowlist is checked before the project is read or any file
            # is written, as set-guidance does, so a contributor actor cannot set it
            # even if it reaches the host command line.
            require_configured_operator(args.actor,operators(root,strict=True),
                                        'set the project claiming setting')
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                result=write_claiming(path,args.claiming,args.actor,via='host')
            print('Project claiming setting set to %s; back up the project after changes.'
                  %result['claiming'])
            print(json.dumps(result,sort_keys=True))
    elif args.command=='standards':
        import review_standards
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        ops_list=operators(root,strict=(args.standards_op not in ('show','history','lint','draft-list','waivers','sign-off','notifications')))
        vers_list=verifiers(root)
        result=review_standards.admin_standards_command(
            root,path,args.project,args,run_bd,ops_list,vers_list)
        if isinstance(result,str):
            print(result,end='' if result.endswith('\n') else '\n')
        else:
            print(json.dumps(result,sort_keys=True,indent=2,ensure_ascii=False))
    elif args.command=='set-guidance':
        import fcntl
        from guidance import write_guidance
        from keyed_records import require_configured_operator
        # The operator allowlist is checked before the project is read or any file
        # is written, so a contributor actor cannot set guidance even if it reaches
        # the host command line.
        require_configured_operator(args.actor,operators(root,strict=True),'set the project guidance')
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        text=Path(args.file).read_text(encoding='utf-8-sig')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=write_guidance(path,text,args.actor)
        outcome='installed' if result['changed'] else ('repaired' if result.get('repaired') else 'unchanged')
        print('Project guidance %s (version %s); back up the project after changes.'
              %(outcome,result['version']))
        if result.get('repaired') and not result['changed']:
            print('The audit record was missing or did not match the text; it is now bound to the text you set.')
        if result.get('warning'):
            print(result['warning']+'.')
        if result.get('replaced_unreadable'):
            print('The guidance file that was on disk could not be read as guidance (a refused character, over the '
                  'limit, or not UTF-8) and was replaced. Nothing of it was kept in the record.')
        print(json.dumps(result,sort_keys=True))
    elif args.command=='clear-guidance':
        import fcntl
        from guidance import clear as guidance_clear
        from keyed_records import require_configured_operator
        require_configured_operator(args.actor,operators(root,strict=True),'clear the project guidance')
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=guidance_clear(path,args.actor)
        print('Project guidance cleared (%s); back up the project after changes. A small local record in %s keeps '
              'who cleared it, when and the cleared version (guidance-status shows it; it is not in the backup); '
              'the removed guidance record itself stays in the most recent coordination backup, if one was taken.'
              %(', '.join(result['removed']) or 'nothing was set',result.get('clear_record','the project directory')))
        if result.get('invalid_record_kept_as'):
            print('The clear record that was already there was not a valid record this kit wrote. It was kept as %s '
                  'and a new record was started.'%result['invalid_record_kept_as'])
        print(json.dumps(result,sort_keys=True))
    elif args.command=='compact-guidance-acks':
        import fcntl
        from guidance import compact as guidance_compact
        from keyed_records import require_configured_operator
        require_configured_operator(args.actor,operators(root,strict=True),'compact the project guidance acks')
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=guidance_compact(path,args.actor)
        print('Guidance acknowledgements compacted: removed %d for versions no longer current or previous.'
              %result['removed_total'])
        print(json.dumps(result,sort_keys=True))
    elif args.command=='guidance-status':
        import fcntl
        from guidance import status as guidance_status
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            guidance_report=guidance_status(path,args.actor,operators(root,strict=True),host=True)
        print(json.dumps(guidance_report,sort_keys=True,indent=2))
    elif args.command=='service':print(service(root,args.action))
    elif args.command=='credential-actors':
        report=credential_actors(root,args.state,getattr(args,'service_namespace',None))
        # kittrial-5bb.243 r3 review item 1: the count is part of the report the JSON prints,
        # set inside credential_actors, so it reaches stdout -- not recomputed after the print.
        print(json.dumps(report,indent=2,sort_keys=True))
        if report['colliding_and_not_revoked']:
            print('%d worker credential(s) write under a name that is somebody else\'s on this host. Each is refused '
                  'when it writes; its owner revokes it in the web interface and issues one under another name. '
                  'Nothing was changed by this command.'%report['colliding_and_not_revoked'],file=sys.stderr)
        # kittrial-5bb.243 item N5: the count of credentials no rule could judge -- their
        # project's tracker could not be read and no cheap rule refused the name -- beside the
        # colliding count, saying per project WHAT happened: how many rows are unreadable (ids
        # named only when at least one is printable, bounded and checked like the 503
        # sentence's), or which of bd's three non-answers arrived (r3 review item 1).
        not_read=[item for item in report['credentials'] if item.get('tracker_not_read')]
        if not_read and report['could_not_be_judged']:
            # Only when a credential could not be judged (kittrial-5bb.247 NEW-2): when every
            # not-read credential was refused by a cheap rule, the refused sentence above
            # already covers them, and '0 ... could not be judged' would say what is not so.
            # The reason a tracker was not read belongs to the PROJECT, so it is said once
            # per project, however many credentials of it there are.
            by_project={}
            for item in not_read:
                by_project.setdefault(item.get('project'), item)
            def said_of(project):
                item = by_project[project]
                if item.get('unreadable_rows'):
                    named=', '.join(item['unreadable_rows'])
                    total=item.get('unreadable_total', len(item['unreadable_rows']))
                    more=' and %d more' % (total - len(item['unreadable_rows'])) \
                        if total > len(item['unreadable_rows']) else ''
                    return '%s: %s (%s%s)' % (project, item['tracker_not_read'], named, more)
                return '%s: %s' % (project, item['tracker_not_read'])
            said='; '.join(said_of(project) for project in sorted(by_project))
            print('%d worker credential(s) could not be judged: the tracker of their project could not be read, '
                  'so their names may be anybody\'s (%s). An operator repairs the tracker (for deeply nested '
                  'metadata: bd update ID --unset-metadata KEY) if a second run says the same; nothing was '
                  'changed by this command.'% (report['could_not_be_judged'], said),file=sys.stderr)
    elif args.command=='record-store':
        try:
            report=record_store_reset(args.state) if args.reset_high_water \
                else record_store_stats(args.state)
        except ValueError as error:
            # A typo in --state must never fabricate an empty store beside the real one and
            # report success; refuse before anything is opened or created.
            raise SystemExit('record-store refused: '+str(error))
        print(json.dumps(report,sort_keys=True))
        if not args.reset_high_water:
            print('Inspection only: the record store monotone auth floor is unchanged. Use '
                  '--reset-high-water after correcting a clock that ran ahead, so sessions, worker '
                  'credentials and reset values issued while the floor was pinned stop being stamped '
                  'on it; jump_credit is kept either way.',file=__import__('sys').stderr)
    elif args.command=='reconcile-request':
        import fcntl
        from coordination import reconcile_request
        from keyed_records import require_configured_operator
        # Strict allowlist first (kittrial-5bb.85): every host command that writes on
        # another actor's behalf checks it. The actor-binding rules still apply on top.
        require_configured_operator(args.actor,operators(root,strict=True),'reconcile a coordination request')
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=reconcile_request(path,args.request_id,args.actor,args.reason,args.disposition,
                                     lambda argv: run_bd(root,args.project,argv),any_actor=args.any_actor,
                                     issue_id=args.issue_id)
        print(json.dumps(result,ensure_ascii=False))
    elif args.command=='handoff':
        import fcntl
        from handoff import execute as handoff
        path=project_dir(root,args.project)
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            print(json.dumps(handoff(path,args.actor,payload,run,operator=True)))
    elif args.command=='followon':
        # The installation operator's host route for the coordinator's recorded
        # hand-back (kittrial-5bb.358): the confined coordinator's `coordinator
        # followon` and the web route both refuse on this host when no coordinator
        # key is bound. It calls the SAME followon.apply the endpoint calls at
        # endpoint.py:1801 and :2213, under the SAME project coordination lock as the
        # other host writes, so validation, fact derivation and the journal cannot
        # drift. The payload's own `operation` decides record or withdraw.
        import fcntl
        import followon as followon_records
        from keyed_records import require_configured_operator
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        if not isinstance(payload,dict):
            raise ValueError('The hand-back payload must be a JSON object. Nothing was written.')
        # A payload may repeat the command's actor, but only to AGREE with it: the
        # recorded actor is exactly the --actor given to this command (kittrial-5bb.358
        # coordinator addition). A differing value is refused, never silently ignored.
        # An agreeing one is dropped, because the request shape followon.apply takes
        # does not carry an actor at all (it derives the recorded fact from this name).
        if 'actor' in payload and payload['actor']!=args.actor:
            raise ValueError('The hand-back payload names actor %r but --actor is %r; the recorded actor is the '
                             '--actor given to this command, so the two must match. Nothing was written.'
                             %(payload['actor'],args.actor))
        # Authority is the deployment allowlist, read strictly, and it is checked BEFORE
        # the lock: a non-operator creates no coordination-lock file and reserves nothing.
        # Inside the lock it is read again and handed to the library, exactly as the
        # endpoint hands its configured set on (endpoint.py:1801, :2213).
        require_configured_operator(args.actor,operators(root,strict=True),
                                    'record or withdraw a hand-back')
        if (path/'.coordination.lock').is_symlink():
            raise ValueError('Coordination lock must not be a symlink')
        request=dict(payload)
        request.pop('actor',None)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with _project_coordination_lock(path, project=args.project), deployment_config_lock(root):
            authority=operators(root,strict=True)
            require_configured_operator(args.actor,authority,'record or withdraw a hand-back')
            print(json.dumps(followon_records.apply(request,args.actor,run,path,operators=authority),
                             ensure_ascii=False))
    elif args.command=='fault-clear':
        # The installation operator's host route for clearing a lane's needs-investigation
        # flag (kittrial-5bb.398); the SAME fault_clear.apply the endpoint's `coordinator
        # fault-clear` calls, under the same project lock, after the same operator check.
        import fcntl
        import fault_clear
        from keyed_records import require_configured_operator
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        if not isinstance(payload,dict):
            raise ValueError('The fault-clear payload must be a JSON object. Nothing was written.')
        require_configured_operator(args.actor,operators(root,strict=True),'clear a needs-investigation flag')
        if (path/'.coordination.lock').is_symlink():
            raise ValueError('Coordination lock must not be a symlink')
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with _project_coordination_lock(path, project=args.project), deployment_config_lock(root):
            authority=operators(root,strict=True)
            require_configured_operator(args.actor,authority,'clear a needs-investigation flag')
            print(json.dumps(fault_clear.apply(payload,args.actor,run,path,operators=authority),ensure_ascii=False))
    elif args.command=='host-notes':
        from host_notes import enroll
        print(json.dumps(enroll(root,args.project,args.principal,args.actor,approved_by=args.approved_by,
                                approval=args.approval,revoke=args.operation=='revoke',scope=args.scope)))
    elif args.command=='lookup-metrics':
        import lookup_metrics
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        if args.operation=='record':
            out=lookup_metrics.run_cli_record(path,file_path=args.file,use_stdin=args.stdin)
        else:
            if not args.week or not args.cohort:
                raise ValueError('lookup-metrics report requires --week and --cohort')
            out=lookup_metrics.report_durable(path,args.week,cohort=args.cohort,rollout_weeks=args.rollout)
        print(json.dumps(out,ensure_ascii=False))
    elif args.command=='delegation-record':
        # The installation operator's host route for a delegation (kittrial-5bb.407); the
        # SAME delegations.apply the web route and `coordinator delegation-record` call, under
        # the same project lock, after the same operator check. The record says via operator.
        import fcntl
        import delegations
        from keyed_records import require_configured_operator
        from http_authority import server_time
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        if not isinstance(payload,dict):
            raise ValueError('The delegation payload must be a JSON object. Nothing was written.')
        require_configured_operator(args.actor,operators(root,strict=True),'record a delegation')
        if (path/'.coordination.lock').is_symlink():
            raise ValueError('Coordination lock must not be a symlink')
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with _project_coordination_lock(path, project=args.project), deployment_config_lock(root):
            require_configured_operator(args.actor,operators(root,strict=True),'record a delegation')
            print(json.dumps(delegations.apply(payload,project=args.project,journal=path,run=run,recorded_by=args.actor,
                                               via='operator',account=None,at=server_time()),ensure_ascii=False))
    elif args.command=='decision-attest':
        # The operator's host route for an attestation (kittrial-5bb.454 r2); the SAME decision_attest.apply the web route
        # calls, under the same project lock, after the same operator check. The record says via operator.
        import fcntl
        import decision_attest
        from keyed_records import require_configured_operator
        from http_authority import server_time
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        require_configured_operator(args.actor,operators(root,strict=True),'attest a decision')
        if (path/'.coordination.lock').is_symlink():
            raise ValueError('Coordination lock must not be a symlink')
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        payload={'schema_version':1,'operation_id':'operator-'+secrets.token_hex(16),'decision':args.decision,'digest':args.digest}
        # An operator reads any project. Before this project's lock, so that no lock is held across projects.
        state=decision_web_state(root,args.state)
        def pinned_decision(other,issue):
            try:other_path=project_dir(root,other)
            except ValueError:return None
            if not (other_path/'.beads/metadata.json').is_file():return None
            def run_other(argv):return run_bd(root,other,argv)
            return decision_attest.pin_fact(decision_attest.read_issue(run_other,issue),other,state,operators(root),other_path)
        before=decision_attest.read_issue(lambda argv:run_bd(root,args.project,argv),args.decision)
        pinned=decision_attest.read_pins(before,pinned_decision) if isinstance(before,dict) else {}
        with _project_coordination_lock(path, project=args.project), deployment_config_lock(root):
            # Read again under the lock: the library's own check refuses an actor taken off the list since.
            listed=operators(root,strict=True)
            print(json.dumps(decision_attest.apply(payload,project=args.project,journal=path,run=run,author=args.actor,
                                                   via='operator',at=server_time(),state=state,operators=listed,
                                                   pinned=pinned),ensure_ascii=False))
    elif args.command=='decision-attest-read':
        # Read-only (kittrial-5bb.454 r2): what an operator reads before attesting. Nothing is written; no lock is taken.
        import decision_attest
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        state=decision_web_state(root,args.state)
        def run(argv):return run_bd(root,args.project,argv)
        print(json.dumps(decision_attest.read_answer(decision_attest.read_issue(run,args.decision),args.project,state,
                                                     operators(root),path),ensure_ascii=False))
    elif args.command=='decision-change':
        # The one route on the host for what the gate refuses every other host route (kittrial-5bb.454 r2, Q1). An operator
        # only, under the project lock. A retype changes the digest, so it reads attestation-stale until it is attested again.
        import fcntl
        from keyed_records import require_configured_operator
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        require_configured_operator(args.actor,operators(root,strict=True),'change an attested decision')
        if (path/'.coordination.lock').is_symlink():
            raise ValueError('Coordination lock must not be a symlink')
        argv={'close':['close',args.decision]+(['--reason',args.reason] if args.reason else []),
              'reopen':['reopen',args.decision]+(['--reason',args.reason] if args.reason else []),
              'type-decision':['update',args.decision,'--type','decision'],
              'type-task':['update',args.decision,'--type','task'],
              'add-decision-label':['update',args.decision,'--add-label','decision'],
              'remove-decision-label':['update',args.decision,'--remove-label','decision']}[args.change]
        with _project_coordination_lock(path, project=args.project), deployment_config_lock(root):
            require_configured_operator(args.actor,operators(root,strict=True),'change an attested decision')
            print(run_bd(root,args.project,['--actor',args.actor,*argv,'--json']))
    elif args.command=='delegation-check':
        # Read-only (kittrial-5bb.407): before a release that requires a delegation for every
        # agent acceptance, list each agent holding this project's coordinator grant and the
        # delegations in force that cover it. Nothing is written; no lock is taken.
        import delegations
        from http_authority import read_state
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        state_path=Path(args.state)
        if state_path.is_symlink() or not state_path.is_file():raise ValueError('Use the existing web service state document')
        state=read_state(state_path)
        def run(argv):return run_bd(root,args.project,argv)
        listed=record_json.loads_array_rows(run(['list','--label',delegations.LABEL,'--all','--limit','0','--json']) or '[]')
        ids=[str(row['id']) for row in listed if isinstance(row,dict) and row.get('id')]
        shown=record_json.loads_array_rows(run(['show',*ids,'--json','--include-comments']) or '[]') if ids else []
        try:
            from sessions import owners as session_owners
            owned=session_owners(path)
        except (OSError,ValueError):
            owned=None
        items=delegations.listing(shown,args.project,state,path,operators(root),owned)
        agents=delegations.coverage(state,args.project,items)
        print(json.dumps({'schema_version':1,'project':args.project,'granted_agents':agents,
                          'uncovered':[a['agent'] for a in agents if not a['covered']],'delegations':items},ensure_ascii=False))
    elif args.command=='requirement-backfill':
        import fcntl
        from requirement_records import backfill
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        authority=operators(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            print(json.dumps(backfill(payload,args.actor,run,path,operators=authority)))
    elif args.command=='requirement-apply':
        import fcntl
        from requirement_records import apply_native
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        authority=operators(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            print(json.dumps(apply_native(payload,args.actor,run,path,operator=True,operators=authority)))
    elif args.command=='requirement-reconcile':
        import contextlib
        import fcntl
        from requirement_records import reconcile
        from keyed_records import require_configured_operator
        from http_authority import file_lock, read_state
        from requirement_terminal import receipt_path
        require_configured_operator(args.actor,operators(root,strict=True),'reconcile a requirement operation')
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        # The host operator supplies the trusted service document, never an HTTP
        # request field. Match endpoint's project-then-authority lock order.
        if args.state:
            state=Path(args.state)
            if state.is_symlink() or not state.is_file():raise ValueError('Use the existing web service state document')
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with file_lock(str(state)+'.lock') if args.state else contextlib.nullcontext():
                if args.state:read_state(state)
                require_configured_operator(args.actor,operators(root,strict=True),'reconcile a requirement operation')
                if receipt_path(path,args.operation_id).exists() and not args.state:
                    raise ValueError('Owner requirement recovery needs --state with the existing web service state document')
                print(json.dumps(reconcile(path,args.operation_id,args.actor,args.reason,
                                           args.disposition,run,issue_id=args.issue_id)))
    elif args.command in ('interface-verify','interface-report'):
        import interface_records
        import interface_verification
        from http_authority import file_lock
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        interface_verification.request(payload)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        # The common --actor validator above keeps host identities native-only,
        # including these new subcommands and hand-edited legacy allowlists.
        # Global mutation gate is acquired by main before project -> config.
        with file_lock(path/'.coordination.lock'):
            with deployment_config_lock(root):
                authority=operators(root,strict=True);listed=verifiers(root,strict=True)
                if args.command=='interface-verify' and args.actor not in set(authority)|set(listed):raise ValueError('Current configured interface verifier authority required')
                rows=interface_records.KIND.read_key_rows(run,payload['key'])
                interface_records.KIND.require_unique_key(rows,payload['key'])
                entry=interface_records.KIND.find_entry(rows,payload['key'],authority)
                target=entry.get('record') or entry.get('proposed')
                if not target:raise ValueError('No readable interface revision')
                configuration=deployment_document(root/'deployment.private.json') if (root/'deployment.private.json').is_file() else {}
                repository=interface_verification.configured_repository(configuration,target['owner_project'])
                print(json.dumps(interface_verification.record(payload,args.actor,run,path,operators=authority,
                    verifiers=listed,repository=repository,trusted=args.command=='interface-verify',
                    independent=bool(configuration.get('independent_approval')),claimed=getattr(args,'claimed',None))))
    elif args.command=='jjbp-interface-drafts':
        from jjbp_interface_drafts import configure
        from keyed_records import require_configured_operator
        require_configured_operator(args.actor,operators(root,strict=True),'configure JJBP staging interface drafts')
        payload=read_json_file(args.file,'JJBP staging configuration',encoding='utf-8-sig',strict_keys=True)
        print(json.dumps(configure(root,args.actor,payload),sort_keys=True))
    elif args.command=='interface-apply':
        import contextlib
        import interface_records
        from http_authority import file_lock, read_state
        from keyed_records import require_configured_operator
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        authority=operators(root,strict=True)
        require_configured_operator(args.actor,authority,'apply an interface')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig',strict_keys=True)
        if not isinstance(payload,dict):raise ValueError('interface payload must be an object')
        payload.setdefault('operation','accept')
        action='revise an interface' if payload.get('operation')=='revise' else interface_records.KIND.accept_action
        require_configured_operator(args.actor,authority,action)
        def run(argv): return run_bd(root,args.project,['--actor',args.actor,*argv])
        def read_project(other):
            other_path=project_dir(root,other)
            if not (other_path/'.beads/metadata.json').is_file():return None
            def rows():return [record_json.loads_row(line) for line in run_bd(root,other,['export','--all']).splitlines() if line.strip()]
            with file_lock(other_path/'.coordination.lock',shared=True):return rows()
        if args.state:
            state_path=Path(args.state)
            if state_path.is_symlink() or not state_path.is_file():
                raise ValueError('Use the existing web service state document')
        if args.reason is not None:
            import review_workflow
            if (not args.reason.strip() or len(args.reason.strip())>500
                    or any(ord(ch)<32 or ord(ch)==127 for ch in args.reason)):
                raise ValueError('--reason must be a single-line nonempty string of at most 500 characters')
            review_workflow.plain_text(args.reason,'--reason')
        state=read_state(args.state) if args.state else {}
        context=interface_records.ProgramContext(args.project,read_project,operators=authority,
            authority_state=state,memberships=state.get('memberships'),users=state.get('users'),
            host_operator=args.actor,breaking_writes=interface_breaking_writes(root))
        if payload.get('operation')=='accept':
            from jjbp_interface_drafts import host_escape_hatch
            context.escape_reason=args.reason.strip() if args.reason else None
            context.host_escape_hatch=lambda row,revisions,target_rev,host_op: host_escape_hatch(
                root,path,context.operators,row,revisions,target_rev,host_op
            )
        with interface_records.context(context):
            interface_records.validate_host_payload(payload)
        context.prepare(payload)
        with file_lock(path/'.coordination.lock'):
            with file_lock(str(args.state)+'.lock') if args.state else contextlib.nullcontext():
                authority=operators(root,strict=True)
                require_configured_operator(args.actor,authority,action)
                context.operators=authority
                context.set_authority(read_state(args.state) if args.state else {})
                with interface_records.context(context):
                    print(json.dumps(interface_records.apply_host(payload,args.actor,run,path,operators=authority)))
    elif args.command=='reference-apply':
        import contextlib
        import fcntl
        import reference_records
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        authority=operators(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        @contextlib.contextmanager
        def held():
            import interface_lock
            with interface_lock.held(root) if reference_records.touches_program_links(payload) else contextlib.nullcontext():
                with (path/'.coordination.lock').open('a') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX)
                    yield
        if isinstance(payload,dict) and 'items' in payload:
            # A batch (kittrial-5bb.98) takes the lock once per item and releases it between
            # items, exactly as capability-apply does.
            print(json.dumps(reference_records.apply_batch(payload,args.actor,run,path,operators=authority,lock=held)))
        else:
            if isinstance(payload,dict):payload.setdefault('operation','accept')
            with held():
                print(json.dumps(reference_records.apply_native(payload,args.actor,run,path,operator=True,operators=authority)))
    elif args.command in ('capability-apply','capability-retire','capability-alias-reject','capability-alias-propose'):
        import contextlib
        import fcntl
        import capability_records
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        authority=operators(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        if args.command in ('capability-apply','capability-retire'):
            from keyed_records import require_configured_operator
            require_configured_operator(args.actor,authority,'apply a capability')
        @contextlib.contextmanager
        def held():
            import interface_lock
            candidate=dict(payload) if isinstance(payload,dict) else payload
            if isinstance(candidate,dict) and 'operation' not in candidate:
                candidate['operation']='retire' if args.command=='capability-retire' else 'accept'
            mutation=args.command in ('capability-apply','capability-retire') and capability_records.touches_interfaces(candidate,run,authority)
            with interface_lock.held(root) if mutation else contextlib.nullcontext():
                with (path/'.coordination.lock').open('a') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX)
                    yield
        if args.command=='capability-apply' and isinstance(payload,dict) and 'items' in payload:
            # A batch takes the lock once per item and releases it between items, so
            # another writer waits behind at most one item (kittrial-5bb.67 review 01a0fc55).
            result=capability_records.apply_batch(payload,args.actor,run,path,operators=authority,lock=held)
        else:
            with held():
                if args.command=='capability-alias-reject':
                    result=capability_records.reject_alias(payload,args.actor,run,path,operators=authority)
                elif args.command=='capability-alias-propose':
                    if not isinstance(payload,dict) or set(payload)-{'schema_version','key','alias','evidence'} or payload.get('schema_version')!=1:
                        raise ValueError('alias payload must be {schema_version: 1, key, alias, evidence?}')
                    result=capability_records.propose_alias(payload.get('key'),payload.get('alias'),args.actor,run,authority,
                                                            evidence=payload.get('evidence'),operator=True)
                elif args.command=='capability-retire':
                    if isinstance(payload,dict):payload.setdefault('operation','retire')
                    result=capability_records.apply_native(payload,args.actor,run,path,operator=True,operators=authority)
                else:
                    result=capability_records.apply_native(payload,args.actor,run,path,operator=True,operators=authority)
        print(json.dumps(result))
    elif args.command in ('capability-misses-clear','reference-misses-clear'):
        # Telemetry only (kittrial-5bb.77; the reference log, kittrial-5bb.98): no tracker
        # write, no coordination lock, no bd call and no allowlist. The log is not in any
        # backup, so nothing else changes.
        import capability_misses
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        which=capability_misses.REFERENCE if args.command=='reference-misses-clear' else capability_misses.CAPABILITY
        print(json.dumps(dict(capability_misses.clear(path,which),project=args.project)))
    elif args.command=='sweep-temporaries':
        # Only a crash's leftover temporary: a unique <name>.tmp-<pid>-<hex> named exactly as
        # coordination.temporary_name makes it, only inside this project's own families, and
        # only older than the bound. No tracker write, no coordination lock, no bd call and no
        # allowlist; no family is read or rewritten.
        if args.min_age_minutes<5:
            raise ValueError('--min-age-minutes must be at least 5: a live writer renames its temporary within one '
                             'write, and a shorter bound could remove a temporary that is still in use')
        print(json.dumps(sweep_project_temporaries(root,args.project,dry_run=args.dry_run,
                                                   min_age_seconds=args.min_age_minutes*60),
                         sort_keys=True,indent=1))
    elif args.command=='design-verify':
        # kittrial-5bb.418 (TRACEABILITY_DESIGN §5.1 step 4): the one route that writes a trusted design
        # verification. Each report names an accepted repo-document revision; the actor must be on the operator
        # allowlist or the verifiers list, both read strictly.
        import fcntl
        import reference_records
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        items=payload.get('items') if isinstance(payload,dict) else payload
        if not isinstance(items,list) or not 1<=len(items)<=100:raise ValueError('design-verify takes {"items": [1..100 reports]}')
        authority=operators(root,strict=True);listed=verifiers(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        results=[]
        for item in items:
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                try:
                    results.append(reference_records.write_verification(item,args.actor,run,operators=authority,
                                                                        verifiers=listed,route='host'))
                except ValueError as error:
                    results.append({'key':(item or {}).get('key') if isinstance(item,dict) else None,
                                    'recorded':False,'refused':str(error)})
        print(json.dumps({'items':results,'recorded':sum(1 for item in results if item.get('recorded'))}))
        # Review of part 2 (N5): a run that refused any item does not exit 0.
        if any('refused' in item for item in results):raise SystemExit(1)
    elif args.command=='capability-verify':
        import contextlib
        import fcntl
        import capability_verification
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        # Both lists are read strictly: a shell value that disagrees with the file is refused.
        authority=operators(root,strict=True);listed=verifiers(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        @contextlib.contextmanager
        def held():
            with (path/'.coordination.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                yield
        print(json.dumps(capability_verification.verify_batch(payload,args.actor,run,operators=authority,
                                                              verifiers=listed,journal=path,lock=held)))
    elif args.command=='proposal-http-records':
        import proposal_records
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        for flag,value in (('--before',args.before),('--after',args.after)):
            if value is not None and not proposal_records.STAMP.fullmatch(value):
                raise ValueError('%s is a UTC stamp, YYYY-MM-DDTHH:MM:SSZ'%flag)
        if args.before is not None and args.after is not None and args.after>=args.before:
            raise ValueError('--after must be earlier than --before')
        # Read-only: no lock, no actor. It reads every proposal anchor with its comments.
        rows=proposal_records.read_rows(lambda argv:run_bd(root,args.project,argv))
        print(json.dumps(proposal_records.http_authored(rows,args.before,args.after),ensure_ascii=False))
    elif args.command in ('proposal-review','proposal-decide','proposal-settings'):
        # Requirement proposals (.58 slice 1a, kittrial-5bb.68). Everything that rests on
        # the operator allowlist is a host command, because over SSH the actor is
        # self-declared: the allowlist is read strictly here and checked before any read.
        import fcntl
        import proposal_records
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        authority=operators(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            if args.command=='proposal-settings':
                changes={name:getattr(args,name) for name in proposal_records.SETTINGS_CHANGES}
                result=proposal_records.change_settings(changes,args.actor,run,operators=authority)
            else:
                payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
                result=proposal_records.dispose(payload,args.actor,run,path,operators=authority,
                                                route='decide' if args.command=='proposal-decide' else 'review')
        print(json.dumps(result))
    elif args.command in ('reference-reconcile','capability-reconcile','interface-reconcile','proposal-reconcile','record-reconcile'):
        import fcntl
        kind={'reference-reconcile':'reference','capability-reconcile':'capability','interface-reconcile':'interface','proposal-reconcile':'proposal'}.get(args.command) or args.kind
        if kind=='interface':
            from interface_records import reconcile as record_reconcile
        elif kind=='reference':from reference_records import reconcile as record_reconcile
        elif kind=='capability':from capability_records import reconcile as record_reconcile
        elif kind=='proposal':from proposal_records import reconcile as record_reconcile
        else:from requirement_records import reconcile as record_reconcile
        from keyed_records import require_configured_operator
        # Strict allowlist before the receipt is read (kittrial-5bb.85).
        require_configured_operator(args.actor,operators(root,strict=True),'reconcile a %s operation'%kind)
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        import contextlib
        extra={'operators':operators(root,strict=True)} if kind in ('proposal','reference','capability','interface') else {}
        if kind=='interface':
            import interface_records
            from http_authority import read_state,file_lock
            state=read_state(args.state) if args.state else {}
            def read_project(other):
                other_path=project_dir(root,other)
                if not (other_path/'.beads/metadata.json').is_file():return None
                def exported():
                    return [record_json.loads_row(line) for line in run_bd(root,other,
                        ['--actor',args.actor,'export','--all']).splitlines() if line.strip()]
                with file_lock(other_path/'.coordination.lock',shared=True):return exported()
            from keyed_records import read_host_json
            plan_path=path/'.interface-transitions'/(content_hash({'operation_id':args.operation_id})+'.json')
            plan=interface_records.validate_transition(read_host_json(plan_path)) if plan_path.exists() or plan_path.is_symlink() else None
            context=interface_records.ProgramContext(args.project,read_project,operators=extra['operators'],
                authority_state=state,memberships=state.get('memberships'),users=state.get('users'),
                breaking_writes=interface_breaking_writes(root)).prepare(
                    {'operation':'propose','owner_project':plan['record']['owner_project'] if plan else None})
            held_context=interface_records.context(context)
            held_authority=file_lock(str(args.state)+'.lock') if args.state else contextlib.nullcontext()
        else:
            held_context=contextlib.nullcontext();held_authority=contextlib.nullcontext()
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with held_authority:
                if kind=='interface':context.set_authority(read_state(args.state) if args.state else {})
                with held_context:
                    print(json.dumps(record_reconcile(path,args.operation_id,args.actor,args.reason,
                        args.disposition,run,issue_id=args.issue_id,**extra)))
    elif args.command=='anchor-release':
        # kittrial-5bb.74: an anchor whose propose stopped before its first record, or whose
        # every record an operator void names, holds its key for good once the original
        # payload is lost. Host route only: the allowlist is the authority.
        import fcntl
        if args.kind=='reference':import reference_records as records
        elif args.kind=='interface':import interface_records as records
        else:import capability_records as records
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        authority=operators(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            print(json.dumps(records.KIND.release(path,args.issue_id,args.actor,args.reason,run,operators=authority,
                                                  duplicate=args.duplicate,set_aside_evidence=args.set_aside_evidence)))
    elif args.command=='void-record':
        import fcntl
        from recovery import KEYED_KIND_PREFIXES
        from review_workflow import apply_void
        path=project_dir(root,args.project)
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        if not isinstance(payload,dict) or not isinstance(payload.get('task'),str):raise ValueError('Void record payload must name its task')
        authority=operators(root, strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            if payload.get('target_kind') in KEYED_KIND_PREFIXES:
                # A record on a reference or capability anchor (kittrial-5bb.74): the anchor's
                # kind owns the void and reads only that anchor.
                import capability_records,reference_records,interface_records
                kind=next((k for k in (reference_records.KIND,capability_records.KIND,interface_records.KIND)
                           if payload['target_kind'].startswith(k.family)),None)
                if kind is None:raise ValueError('Unsupported operator void target kind')
                print(json.dumps(kind.apply_void(payload,args.actor,run,authority)))
                return
            rows=record_json.loads_rows(run_bd(root,args.project,['export','--all']))
            print(json.dumps(apply_void(rows,payload['task'],args.actor,payload,run,operator=True,
                                        operators=authority,journal=path)))
    elif args.command=='attest-delivery':
        import fcntl
        from review_workflow import (read_bundle_observation, bundle_commit_problem,
                                     attest_authority_refusal,
                                     BUNDLE_GIT_TIMEOUT, CoordinatorRuleRefusal,
                                     execute as review_execute, project as review_project)
        from briefing import task_row
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        authority=operators(root,strict=True)
        verifier_list=verifiers(root,strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        def git_run(argv):
            # A bound on git, so a hung git cannot hold the host command (review item 3).
            try:
                done=subprocess.run(['git',*argv],capture_output=True,text=True,cwd=str(path),
                                    timeout=BUNDLE_GIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise ValueError('git %s timed out after %d seconds'%(' '.join(argv),BUNDLE_GIT_TIMEOUT)) from None
            if done.returncode!=0:
                raise ValueError('git %s failed: %s'%(' '.join(argv),(done.stderr or '').strip()[:200]))
            return done.stdout
        def owners_loader():
            # The party rule of attest/hold/release-hold is NOT switchable (review item 2),
            # so the host command always supplies the map. A damaged registry is caught by
            # ``load_party_owners`` and reported in the answer, never silently dropped.
            import sessions
            return sessions.owners(path)
        # AUTHORIZE FIRST (review item 3): the contribution, the actor's authority and the
        # party comparison are judged from native state BEFORE the bundle file is opened, so
        # an unlisted caller or the author cannot even make the host read or hash a file.
        # ``review_execute`` judges the same rules again as the authoritative write check.
        rows=record_json.loads_rows(run_bd(root,args.project,['export','--all']))
        issue=task_row(rows,args.task)
        state=review_project(issue,operators=authority,journal=path)
        contribution=state.get('contribution') or {}
        contribution_id=args.contribution or contribution.get('comment_id')
        if not contribution_id:
            raise ValueError('There is no current contribution to attest; name one with --contribution')
        refusal=attest_authority_refusal(args.actor,contribution,issue.get('assignee'),
                                         authority,verifier_list,owners_loader)
        if refusal is not None:
            raise CoordinatorRuleRefusal(refusal)
        # This command reads a LOCAL bundle file and never contacts a remote, so it can
        # never record a remote delivery as verified (review item 3).
        delivery=contribution.get('delivery') if isinstance(contribution.get('delivery'),dict) else {}
        if delivery.get('kind')!='bundle':
            raise ValueError('The current contribution declares a %s delivery; `attest-delivery` reads a local '
                             'bundle file only and never contacts the remote, so it cannot record an attestation '
                             'for it. Record the remote observation on the host review transport instead.'
                             %(delivery.get('kind') or 'non-bundle'))
        # The observation happens BEFORE any write and on the file itself: the byte
        # count and the SHA-256 are computed here, and the heads are what the bundle
        # advertises. The review record then names what was found, not what was claimed.
        # A file that is not a git bundle is refused before it is hashed.
        observation=read_bundle_observation(args.bundle,git=git_run)
        observed_commit=args.commit
        if observed_commit is None:
            named=[head['commit'] for head in observation['heads'] if head['ref']!='HEAD'] \
                or [head['commit'] for head in observation['heads']]
            unique=sorted(set(named))
            if len(unique)!=1:
                raise ValueError('Name the observed commit with --commit: the bundle advertises %s'
                                 %(', '.join(unique) or 'no head'))
            observed_commit=unique[0]
        base_commit=args.base_commit or contribution.get('base_commit')
        if not isinstance(base_commit,str) or not base_commit:
            raise ValueError('The base commit to attest is unknown; name it with --base-commit')
        if args.verdict=='verified':
            # A `verified` verdict must be something the delivered bytes actually carry:
            # the observed commit has to be one of the heads the bundle advertises, so a
            # commit that exists nowhere cannot be written as a pass (kittrial-5bb.10 item 5).
            problem=bundle_commit_problem(observation,observed_commit)
            if problem:
                raise ValueError('Cannot record a verified attestation: '+problem+
                                 '. Record --verdict failed or unknown with the reason instead.')
        method=args.method or ('bundle bytes and SHA-256 read on the host; git bundle list-heads (%d bytes)'
                               %observation['bytes'])
        # The default operation id must be a valid workflow ID: ``identity`` allows no
        # slash, and the old ``attest-delivery/HASH`` failed validation on every call
        # that reached the write (review item 1). The hash names the ACTOR as well, so
        # two listed verifiers attesting the same bundle get different default ids and
        # the second is not told the first one's id is already used (review item
        # ``an-exact-rerun-and-the-load-rule``); the same actor on the same observation
        # rebuilds the same id and reconciles.
        operation_id=args.operation_id or ('attest-delivery-'+content_hash(
            {'task':args.task,'actor':args.actor,'contribution':contribution_id,'commit':observed_commit,
             'sha256':observation['sha256']})[:24])
        payload={'schema_version':1,'operation':'attest','operation_id':operation_id,'task':args.task,
                 'previous':state.get('latest_comment_id'),'contribution':contribution_id,
                 'verdict':args.verdict,'commit':observed_commit,'base_commit':base_commit,
                 'method':method,'reason':args.reason,'sha256':observation['sha256'],
                 'bytes':observation['bytes']}
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=review_execute(rows,args.task,args.actor,payload,run,operators=authority,journal=path,
                                  review_writes=review_workflow_writes(root),verifiers=verifier_list,
                                  owners=owners_loader)
        print(json.dumps(dict(result,observation=observation),ensure_ascii=False))
    elif args.command=='revert-record':
        import fcntl
        from review_workflow import apply_revert
        path=project_dir(root,args.project)
        payload=read_json_file(args.file,'Payload file',encoding='utf-8-sig')
        if not isinstance(payload,dict) or not isinstance(payload.get('task'),str):raise ValueError('Integration revert payload must name its task')
        authority=operators(root, strict=True)
        def run(argv):return run_bd(root,args.project,['--actor',args.actor,*argv])
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            rows=record_json.loads_rows(run_bd(root,args.project,['export','--all']))
            print(json.dumps(apply_revert(rows,payload['task'],args.actor,payload,run,operator=True,
                                          operators=authority,journal=path)))
    elif args.command=='operators':
        marker=root/'deployment.private.json'
        if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
        from recovery import identity
        cfg=config(root)
        current=stored_operators(cfg)
        if args.action=='list':
            authority_change_list_arguments(args,'operators')
            print(json.dumps({'operators':current}))
            # An allowlist that already holds an HTTP account or agent id (added by hand, or
            # by an older kit following its own advice) makes that id an operator.
            from http_authority import http_shaped_names
            shaped=http_shaped_names(current)
            if shaped:
                print('Warning: the operator allowlist holds %s, which has the shape of an HTTP account or agent '
                      'id. Such an id must not be an operator; remove it with: admin.py operators remove NAME '
                      '--confirm-revoke'%', '.join(shaped),file=sys.stderr)
            return
        # Config is the single authority source; a shell-only ORCHESTRA_OPERATORS
        # that disagrees is refused before the change rather than applied here
        # and ignored by the endpoint.
        operators(root, strict=True)
        if not args.actor:raise ValueError('operators '+args.action+' requires an actor identity')
        actor=identity(args.actor,'Invalid operator identity')
        operator,reason,notice=authority_change_arguments(args,'operators',current)
        if args.action=='add':
            # An HTTP account or agent id is never an operator (kittrial-5bb.70 review
            # 01a10308): the web service acts under those ids, and an older kit's advice
            # ("operators add ACTOR" for an inert web disposition) must not allowlist one.
            from http_authority import http_actor_id
            if http_actor_id(actor) is not None:
                raise ValueError('%s has the shape of an HTTP account or agent id; such an id is never added to the '
                                 'operator allowlist. A web disposition counts through the web service, not '
                                 'through this list'%actor)
            changes=actor not in current
            if changes:current.append(actor)
        else:
            if not args.confirm_revoke:
                limit=None if args.all_revoked else 5
                raise ValueError('operators remove revokes ' + actor + ': voids they authored stop applying on '
                                 'reads, and so do the host-issued integration revert records and retractions '
                                 'they authored' + revoked_revert_records(root,actor,limit) +
                                 ' (re-add restores them).' + revoked_keyed_voids(root,actor,limit) +
                                 revoked_proposal_records(root,actor,limit) +
                                 ' Re-run with --confirm-revoke to acknowledge this.')
            changes=actor in current
        # A damaged audit refuses only an ADD that would really change the list: a no-op add is
        # rc 0 here, exactly as the release before this audit, and the refusal costs nothing at
        # all - no lock is taken (round-2 review item 4).
        authority_change_precheck(root,args.action,changes)
        # The change is applied to a fresh read under the deployment lock, so an add or
        # remove made at the same instant by another command is not lost (kittrial-5bb.136).
        changed=False
        with deployment_config_lock(root):
            cfg=config(root)
            current=stored_operators(cfg)
            # The placeholder check is re-made here, against the list the write sees
            # (kittrial-5bb.233 finding 5): the read before the lock can be stale. A REMOVAL that
            # named a real OPERATOR before the lock and finds the name gone now drops it here, so
            # the removal is recorded unattributed rather than with an operator nobody lists
            # (revision 2, review item 3.1).
            operator,reason,dropped=authority_change_placeholder_recheck(operator,reason,args.action,current)
            if dropped:
                notice=authority_change_placeholder_notice('operators',args.action,dropped,operator)
            changed=(actor not in current) if args.action=='add' else (actor in current)
            if changed:record_authority_change(root,'operators',args.action,actor,operator,reason)
            if args.action=='add':
                if actor not in current:current.append(actor)
            elif actor in current:current.remove(actor)
            if current:cfg['operators']=current
            else:cfg.pop('operators',None)
            atomic_private_write(marker,json.dumps(cfg))
        if changed and notice:print(notice,file=sys.stderr)
        print(json.dumps({'operators':current}))
    elif args.command=='verifiers':
        marker=root/'deployment.private.json'
        if not marker.is_file():raise ValueError('Deployment is not installed; run install first')
        from recovery import identity
        cfg=config(root)
        current=stored_verifiers(cfg)
        if args.action=='list':
            authority_change_list_arguments(args,'verifiers')
            # The same warning the operator allowlist gives (kittrial-5bb.70): a name of
            # that shape added by hand, or by an older kit, is a misconfiguration.
            from http_authority import http_shaped_names
            shaped=http_shaped_names(current)
            if shaped:
                print('Warning: the verifier list holds %s, which has the shape of an HTTP account or agent '
                      'id. Such an id attests nothing (the web route refuses attest whatever this list '
                      'holds, and the host command under it records an inert author); remove it with: '
                      'admin.py verifiers remove NAME --confirm-revoke'%', '.join(shaped),file=sys.stderr)
            print(json.dumps({'verifiers':current}));return
        # Config is the single authority source, exactly as for `operators`.
        verifiers(root, strict=True)
        if not args.actor:raise ValueError('verifiers '+args.action+' requires an actor identity')
        actor=identity(args.actor,'Invalid verifier identity')
        # The literal --actor placeholder is a real name for an operator the deployment lists
        # (kittrial-5bb.229 rev-2 item 3), so the operators list is passed in, exactly as above -
        # and an unusable operators value lists nobody rather than failing the command (item 1).
        operator,reason,notice=authority_change_arguments(args,'verifiers',
                                                          authority_change_listed_operators(cfg))
        if args.action=='add':
            # An HTTP account or agent id is never a verifier either (kittrial-5bb.272
            # review item 2): the rule the operator allowlist has had since
            # kittrial-5bb.70. The web route refuses attest whatever this list holds,
            # so such an id authorizes nobody there, and on the host it only lets the
            # command record under an inert name - a misconfiguration that must not be
            # written silently.
            from http_authority import http_actor_id
            if http_actor_id(actor) is not None:
                raise ValueError('%s has the shape of an HTTP account or agent id; such an id is never added to the '
                                 'verifier list. Name the actor that observes the deliveries instead (a session '
                                 'actor or a person principal), not a web account id'%actor)
            changes=actor not in current
            if changes:current.append(actor)
        else:
            if not args.confirm_revoke:
                raise ValueError('verifiers remove revokes ' + actor + ': every capability verification they '
                                 'recorded reads `reported` instead of `verified`, and drift that only their '
                                 'passes had cleared reappears' + revoked_verifications(root,actor) +
                                 ' (re-add restores them). Re-run with --confirm-revoke to acknowledge this.')
            changes=actor in current
        # As for `operators`: only a change that would really change the list is refused here, and
        # the refusal takes no lock and writes nothing (round-2 review item 4).
        authority_change_precheck(root,args.action,changes)
        changed=False
        with deployment_config_lock(root):
            cfg=config(root)
            current=stored_verifiers(cfg)
            # Exactly as for `operators`: the placeholder is judged against the operator list the
            # write sees (kittrial-5bb.233 finding 5), and `verifiers` itself is not that list. The
            # removal side of the race is closed here too (revision 2, review item 3.1).
            operator,reason,dropped=authority_change_placeholder_recheck(
                operator,reason,args.action,authority_change_listed_operators(cfg))
            if dropped:
                notice=authority_change_placeholder_notice('verifiers',args.action,dropped,operator)
            changed=(actor not in current) if args.action=='add' else (actor in current)
            if changed:record_authority_change(root,'verifiers',args.action,actor,operator,reason)
            if args.action=='add':
                if actor not in current:current.append(actor)
            elif actor in current:current.remove(actor)
            if current:cfg['verifiers']=current
            else:cfg.pop('verifiers',None)
            atomic_private_write(marker,json.dumps(cfg))
        if changed and notice:print(notice,file=sys.stderr)
        print(json.dumps({'verifiers':current}))
    elif args.command=='checkpoint-provenance-writes':
        print(json.dumps(checkpoint_provenance_switch(root,args.action,args.actor)))
    elif args.command=='bound-keys-only':
        print(json.dumps(bound_keys_only_switch(root,args.action,args.actor,args.file,
                                                without_preview=getattr(args,'without_preview',False))))
    elif args.command=='external-builder-contributions':
        print(json.dumps(external_builder_switch(root,args.action,args.actor)))
    elif args.command=='external-lanes':
        print(json.dumps(external_lanes_command(root,args.project,args.action,args.actor,name=args.name,
                                                vendor=args.vendor,model_family=args.model_family)))
    elif args.command=='review-writes':
        result,warnings=review_writes_command(root,args.actor,args.action)
        for line in warnings:print(line,file=sys.stderr)
        print(json.dumps(result))
    elif args.command=='ci-gate':
        if args.project=='migrate-audit' and args.action is None:
            print(json.dumps(ci_gate_migrate_audit(root)))
        elif args.action=='migrate-audit':
            print(json.dumps(ci_gate_migrate_audit(root)))
        elif args.action=='show':
            print(json.dumps(ci_gate_show(root,args.project)))
        elif args.action=='history':
            print(json.dumps(ci_gate_audit_history(root,project=args.project)))
        elif args.action=='resolve-pending':
            if not args.actor:raise ValueError('ci-gate resolve-pending requires --actor')
            print(json.dumps(ci_gate_resolve_pending(root,args.project,args.actor,
                                                     discard=args.discard,reason=args.reason)))
        elif args.action=='set':
            if not args.actor:raise ValueError('ci-gate set requires --actor')
            if not args.mode:raise ValueError('ci-gate set requires --mode (off or required)')
            print(json.dumps(ci_gate_set(root,args.project,args.mode,args.actor,
                                         repository=args.repository,workflow=args.workflow,
                                         required_jobs=args.required_jobs)))
        else:
            raise ValueError('ci-gate requires an action (show, set, history, resolve-pending, or migrate-audit)')
    elif args.command=='interface-breaking-writes':
        print(json.dumps(interface_breaking_writes_command(root,args.actor,args.action)))
    elif args.command=='coordinator-rules':
        rules=args.rule or []
        if len(rules)>1:
            raise ValueError('--rule may be given only once')
        print(json.dumps(coordinator_rules_switch(root,args.action,rules[0] if rules else None,args.actor)))
    elif args.command=='lifecycle-authors':
        print(json.dumps(lifecycle_authors_command(root,args.project,args.limit)))
    elif args.command=='lifecycle-audit':
        print(json.dumps(lifecycle_audit_command(root,args.project,args.limit,args.offset)))
    elif args.command=='lifecycle-void-generation':
        print(json.dumps(lifecycle_void_generation_command(root,args.project)))
    elif args.command=='lifecycle_void_writes':
        print(json.dumps(lifecycle_void_switch(root,args.action,args.actor)))
    elif args.command=='web_lifecycle_mark_writes':
        print(json.dumps(web_lifecycle_mark_switch(root,args.action,args.actor)))
    elif args.command in ('lifecycle-event-void','lifecycle-event-retract'):
        operation='void' if args.command=='lifecycle-event-void' else 'retract'
        target=args.event if operation=='void' else args.void_operation
        print(json.dumps(lifecycle_correction_command(root,args.project,operation,target,args.actor,
                         args.reason,args.evidence,args.operation_id)))
    elif args.command=='lifecycle-event-abandon':
        print(json.dumps(lifecycle_abandon_command(root,args.project,args.comment_id,args.actor,
                         args.reason,args.evidence,args.operation_id)))
    elif args.command=='authorized-keys':
        authorized_keys(root,args.key_file,args.role,args.python,args.comment,args.project,args.principal)
    elif args.command=='authorized-keys-list':
        print(json.dumps(authorized_keys_listing(root,args.file),ensure_ascii=True,indent=2))
    elif args.command=='adopt-actor':
        print(json.dumps(adopt_actor(root,args.project,args.actor,
                                     args.principal,args.operator,args.reason,
                                     from_principal=args.from_principal),
                         ensure_ascii=True,sort_keys=True))
    elif args.command=='actor-adoptions':
        print(json.dumps({'schema_version':ACTOR_ADOPTIONS_SCHEMA,'entries':actor_adoptions(root,args.project)},
                         ensure_ascii=True,indent=2))
    elif args.command=='authority-changes':
        report,note=authority_changes_report(root)
        print(json.dumps(report,ensure_ascii=True,indent=2))
        if note:print(note,file=sys.stderr)
    elif args.command=='authority-changes-baseline':
        from keyed_records import require_configured_operator
        require_configured_operator(args.actor,operators(root,strict=True),
                                    'take a fresh authority-changes baseline')
        _,kept,verdict=authority_changes_baseline_command(root,args.actor,args.reason,
                                                          args.accept_unexplained)
        report,note=authority_changes_report(root)
        report['previous_audit_kept_as']=None if kept is None else kept.name
        # The command's own record of what the history it replaced read as: the field describes the
        # command's work, not the reader's answer for the fresh history, so it is added here (round
        # three of kittrial-5bb.233, review items 1 and 2a). The WARNING text is the SAME in the
        # JSON and on stderr, so the mismatch cannot be lost by a caller that reads only one.
        verdict_note=authority_change_verdict_phrase(verdict)
        if verdict['state'] not in ('agrees','no-trail'):
            verdict_note=('WARNING: %s. The history it replaced was kept as %s.'
                          %(verdict_note,'nothing (there was no history)' if kept is None else kept.name))
        report['previous_audit_verdict']={'state':verdict['state'],
                                          'unexplained':{noun:list(names)
                                                         for noun,names in verdict['unexplained'].items()},
                                          'note':verdict_note}
        print(json.dumps(report,ensure_ascii=True,indent=2))
        if verdict_note.startswith('WARNING'):print(verdict_note,file=sys.stderr)
        print('Wrote a fresh authority-changes history: one baseline of the operator and verifier lists as they stand '
              'now, with the operator and reason recorded on it%s. The reader says: %s'
              %('' if kept is None else '; the history this replaced was kept beside the runtime as %s'%kept.name,
                note),file=sys.stderr)
    elif args.command=='backup':backup_projects(root,args.projects,args.all_projects,
                                                   getattr(args,'http_state',None))
    elif args.command=='task-files':
        raise SystemExit(task_files_command(root,args))
    elif args.command=='backup-schedule':
        from keyed_records import require_configured_operator
        require_configured_operator(args.actor,operators(root,strict=True),'record a backup schedule note')
        if args.clear:
            if args.note:raise ValueError('backup-schedule --clear takes no --note')
            print('Removed the recorded backup schedule note.' if clear_backup_schedule_note(root,args.actor)
                  else 'No backup schedule note was recorded.')
        else:
            if not args.note:raise ValueError('backup-schedule needs --note TEXT, or --clear to remove it')
            print(json.dumps(write_backup_schedule_note(root,args.note,args.actor),sort_keys=True))
    elif args.command=='backup-copy':backup_copy(root,args.destination,require_clean=args.require_clean,
                                                 all_or_nothing=args.all_or_nothing)
    elif args.command=='backup-repoint':print(json.dumps(repoint_backup(root,args.project),sort_keys=True))
    elif args.command=='retire-project':
        result=retire_project(root,args.project,args.actor,args.reason,force=args.force)
        print(json.dumps(result,sort_keys=True))
        print('Retired %s to %s. Nothing was deleted: backups/%s and the Dolt database are untouched, and the '
              'name stays reserved. If this project is registered in the web interface, archive it there: '
              'its task pages now answer "Unknown/uninitialized project".'
              %(args.project,result['destination'],args.project),file=sys.stderr)
    elif args.command=='backup-authority':
        print(json.dumps(backup_authority(root,args.project)))
    elif args.command=='open-item-label-check':
        report,clean=open_item_label_check(root,args.projects)
        print(json.dumps(report,sort_keys=True))
        if not clean:raise SystemExit(1)
    elif args.command=='merge-slot-report':
        report,healthy=merge_slot_report(root,args.projects)
        print(json.dumps(report,sort_keys=True))
        if not healthy:
            # stdout stays one JSON document; the plain sentences go to stderr. The
            # merge-create repair is named only for the projects that are missing or
            # damaged: an unreadable one (a dropped database, a stopped server, a name
            # that is no project) is not mended by it, so it is told what is true
            # instead (kittrial-5bb.202 review item 4; review F5).
            names=report['not_healthy']
            print('merge-slot-report: %d project(s) do not have a healthy merge slot: %s.'
                  %(len(names),', '.join(names)),file=sys.stderr)
            repairable=report['missing']+report['damaged']
            if repairable:
                print('An operator runs the merge-create coordination operation for %s (a missing or damaged '
                      'slot), then re-runs this report.'%', '.join(repairable),file=sys.stderr)
            if report['unreadable']:
                print('The merge slot of %s could not be read at all, and no merge-create run mends that: check '
                      'the project\'s database, its Dolt server coordinates and the name itself first.'
                      %', '.join(report['unreadable']),file=sys.stderr)
            raise SystemExit(1)
    elif args.command=='assignee-names':
        report,clean=assignee_name_report(root,args.projects,args.state)
        print(json.dumps(report,sort_keys=True))
        if not clean:
            names=report['not_actor']
            print('assignee-names: %d project(s) have rows whose assignee is not an exact actor id: %s.'
                  %(len(names),', '.join(names)),file=sys.stderr)
            if names:
                print('These rows are listed for a person to decide; this report does NOT recommend a rewrite. '
                      '`candidates` are the actor ids that currently carry that display name, and a name can be '
                      'claimed by a newly registered identity that has never acted, so confirm the right owner '
                      'before any `bd update TASK --assignee ACTOR`.',file=sys.stderr)
            if report['unreadable']:
                print('The project(s) %s could not be read at all; check the database, the Dolt server coordinates '
                      'and the name first.'%', '.join(report['unreadable']),file=sys.stderr)
            raise SystemExit(1)
    elif args.command=='backup-status':
        record=read_backup_status(root)
        # Retired projects are not part of the gate; they are listed so an operator can
        # see them (the key appears only when there are any, the record is unchanged).
        retired=[entry for _,entry in retired_entries(root)]
        from requirement_baselines import pending_backup_message
        stages=[]
        for name in initialized_projects(root):
            try:message=pending_backup_message(project_dir(root,name),name)
            except (ValueError,OSError):continue
            if message:stages.append({'project':name,'message':message})
        output=dict(record)
        if retired:output['retired']=retired
        if stages:output['baseline_stages']=stages
        print(json.dumps(output,sort_keys=True))
        degraded=degraded_projects(root,record)
        if degraded:
            # stdout stays one JSON document; the plain sentence goes to stderr.
            print('backup-status: %s. %s'%(degraded_summary(degraded),' '.join('%s: %s'%item for item in degraded)),
                  file=sys.stderr)
        if args.require_complete or args.require_clean:
            problems=require_complete_problems(root,record)
            if problems:
                raise SystemExit('backup-status: not every project has a complete backup pair on disk: '
                                 +'; '.join(problems))
        if args.require_clean and degraded:
            # The strict gate (for a release): complete is not enough, nothing may be degraded.
            raise SystemExit('backup-status: every pair is complete, but %s; --require-clean refuses a degraded '
                             'project. Repair it and take a fresh backup.'%degraded_summary(degraded))
    elif args.command=='journal':
        import fcntl
        from http_authority import OperationJournal, journal_path
        path=project_dir(root,args.project)
        if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
        if args.retention is not None and args.retention<=0:raise ValueError('Retention must be a positive number of seconds')
        if args.committed_retention is not None and args.committed_retention<=0:
            raise ValueError('Committed retention must be a positive number of seconds')
        options={}
        if args.retention is not None:options['retention']=args.retention
        if args.committed_retention is not None:options['committed_retention']=args.committed_retention
        journal=OperationJournal(str(journal_path(path)),**options)
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            report={'project':args.project}
            if args.reset_high_water:
                report['high_water']=journal.reset_high_water()
            if args.reclaim_expired:report['reclaimed']=journal.reclaim_expired()
            if args.prune_before is not None:report['pruned']=journal.prune(args.prune_before)
            report['stats']=journal.stats()
        print(json.dumps(report,sort_keys=True))
        if not args.reclaim_expired and args.prune_before is None and not args.reset_high_water:
            print('Size report (the default inspection; --stats is the same). Retention is by TIME ONLY: a '
                  'committed receipt is never compacted while its own replay window is open; the byte '
                  'budget (limit_bytes) and the advisory tombstone size (tombstone_limit) are reported '
                  '(over_bytes/over_tombstones), never enforced by eviction, and never block a write. '
                  'The only refusal is the live-identity count (limit) genuinely being reached, which fails '
                  'closed with rc=124. Use --reclaim-expired to compact closed receipt windows now, or '
                  '--prune-before EPOCH to hard-remove a still-live identity after reconciling canonical '
                  'state (an exact retry of a pruned identity can repeat its effect; a reclaimed one is '
                  'refused as expired). Clock: a step of more than 24 h since the last write makes the '
                  'journal suspect (suspect/anchor/suspect_since) for one hour; expiry is then capped at '
                  'anchor+24h and reclaim waits, and suspicion clears by itself. --reset-high-water sets '
                  'high_water to now and clears suspicion (use it after correcting a wrong clock).',
                  file=__import__('sys').stderr)
    elif args.command=='agent-credentials-extend-all':
        print(json.dumps(extend_all_agent_credentials(root,args.actor,args.reason,apply=args.apply),sort_keys=True))
    elif args.command=='restore-new':
        validate_name(args.project);validate_name(args.destination)
        # kittrial-5bb.500 F1: --credentials is checked HERE, before the lock or anything is created.
        if getattr(args,'credentials',None) is not None and not args.restore_http_state:
            raise ValueError('--credentials is only for --restore-http-state; without that flag restore-new does '
                             'not touch the live HTTP state. Nothing was changed.')
        if args.restore_http_state and getattr(args,'credentials',None) is None:
            raise ValueError('--restore-http-state needs --credentials keep or --credentials revoke, with no default. '
                             'keep: the worker and agent credentials in the backup stay as they were then (one '
                             'revoked since is live again). revoke: every one is revoked and new ones are issued. '
                             'Every session in the restored state is revoked either way. Nothing was changed.')
        # --actor/--reason record the re-grant the two restore flags make (kittrial-5bb.192 review
        # item 2). Everything about them is checked HERE, before the destination exists: a bad
        # value must not be discovered after the native restore, when the re-grant step runs last.
        args.reason=_restore_authority_reason(args.project,args.reason)
        if args.actor is not None:
            from recovery import identity
            args.actor=identity(args.actor,'Invalid operator identity')
        if (args.actor is not None or args.reason is not None) and not (args.restore_operators or args.restore_verifiers):
            raise ValueError('--actor/--reason on restore-new record the re-grant that --restore-operators or '
                             '--restore-verifiers makes in the authority-changes audit; without one of those '
                             'flags nothing is re-granted, so they would record nothing')
        refuse_retired_name(root,args.destination)
        backup=root/'backups'/args.project
        if not backup.is_dir():raise ValueError('Source backup missing')
        if args.project==args.destination:raise ValueError('Restore requires a different destination')
        with http_restore_hold(root,args), backup_lock(root,args.project):
            # The sidecar decides first, before anything is created (kittrial-5bb.152): a copy
            # that exists but cannot be used refuses the restore unless --without-coordination
            # asks for the native tracker data alone; a backup with no copy at all is legacy.
            outcome,_,_,damaged=sidecar_outcome(root,args.project)
            args.native_only=None
            if outcome=='refuse':
                if not args.without_coordination:
                    raise ValueError(unusable_sidecar_message(root,args.project,damaged))
                if args.restore_operators or args.restore_verifiers:
                    raise ValueError('--restore-operators and --restore-verifiers re-grant what the coordination sidecar '
                                     'records, and it cannot be read; they cannot be combined with --without-coordination')
                args.native_only=damaged
            elif args.without_coordination and outcome=='answer':
                raise ValueError('--without-coordination is only for a backup whose coordination sidecar cannot be '
                                 'used; this backup\'s can be, so restore it without the flag')
            else:
                # kittrial-5bb.500 F4: the project binding of the governance and baseline history is checked
                # HERE, with the other sidecar checks, by the same calls restore_coordination makes later.
                # A sidecar that belongs to another project used to pass every check, fail after the native
                # restore and leave a half-restored project.
                sidecar_files=coordination_backup(root,args.project)
                if sidecar_files is not None:
                    from requirement_governance import restored_files as restored_governance_files
                    from requirement_baselines import restored_files as restored_baseline_files
                    restored_baseline_files(restored_governance_files(sidecar_files,args.project,args.destination),
                                            args.project,args.destination)
            args.flag_had_nothing=args.without_coordination and outcome=='legacy'
            # The rooms file is validated BEFORE the destination exists too: a damaged one must
            # not leave a half-restored project behind (the same rule as the sidecar).
            rooms_outcome,rooms_path,rooms_data,rooms_problem=rooms_backup_outcome(root,args.project)
            if rooms_outcome=='refuse' and not args.without_rooms:
                raise ValueError(unusable_rooms_message(root,args.project,rooms_problem))
            if args.without_rooms and rooms_outcome=='answer':
                args.rooms_skipped=rooms_path
            interviews_outcome,interviews_path,interviews_data,interviews_problem=interviews_backup_outcome(root,args.project)
            if interviews_outcome=='refuse' and not getattr(args,'without_interviews',False):
                raise ValueError(unusable_interviews_message(root,args.project,interviews_problem))
            if getattr(args,'without_interviews',False) and interviews_outcome=='answer':
                args.interviews_skipped=interviews_path
            elif not getattr(args,'without_interviews',False):
                interviews_failed=_interviews_backup_failure_reason(root,args.project)
                if interviews_outcome=='answer' and interviews_path==last_complete_interviews_path(root,args.project):
                    detail=('latest interviews backup failed: %s'%interviews_failed if interviews_failed
                            else 'canonical interviews backup is absent or unusable')
                    print('Warning: restoring interviews for %s from previous complete generation %s (%s).'
                          %(args.project,interviews_path.relative_to(root).as_posix(),detail),file=sys.stderr)
                elif interviews_outcome=='answer' and interviews_failed:
                    print('Warning: restoring interviews for %s from %s (latest interviews backup failed: %s; '
                          'this file predates it).'
                          %(args.project,interviews_path.relative_to(root).as_posix(),interviews_failed),file=sys.stderr)
                elif interviews_outcome=='absent' and interviews_failed:
                    print('Warning: no interviews backup will be restored for %s (latest interviews backup failed: '
                          '%s; no previous complete copy exists).'%(args.project,interviews_failed),file=sys.stderr)
            standards_outcome,standards_path,standards_data,standards_problem=standards_backup_outcome(root,args.project)
            if standards_outcome=='refuse' and not getattr(args,'without_standards',False):
                raise ValueError(unusable_standards_message(root,args.project,standards_problem))
            if getattr(args,'without_standards',False) and standards_outcome=='answer':
                args.standards_skipped=standards_path
            # Validate the journal snapshot BEFORE creating anything: a corrupt snapshot
            # must fail the restore with no destination project, Dolt restore or
            # coordination files left behind.
            snapshot=journal_snapshot_path(root,args.project)
            if snapshot.is_file():_check_journal_database(snapshot)
            # Validate the deployment operator allowlist BEFORE creating anything too.
            # `restore_coordination` only consults it at its very end (inside
            # missing_operators/merge_operators), which is after the destination project
            # and its native data exist; a corrupt `operators` value or a missing
            # deployment config with --restore-operators would then leave a partial
            # destination behind. `operators(root)` raises for a corrupt value, and
            # --restore-operators needs the config file that merge_operators reads.
            operators(root);verifiers(root)
            if (args.restore_operators or args.restore_verifiers) and not (root/'deployment.private.json').is_file():
                raise ValueError('Deployment is not installed; run install first')
            # kittrial-5bb.500 F1: the HTTP state pair is read and checked here too, so a missing or unusable
            # one refuses the restore before the destination exists, not after the native restore.
            if args.restore_http_state:prepare_http_state_restore(root,args.credentials)
            # kittrial-5bb.520: on a stopped foreground-office runtime (unit == 'office-foreground'),
            # start a temporary Dolt for the database restore and stop it again before restoring HTTP state.
            # One termination guard spans startup, the restore body, AND temporary Dolt shutdown so a
            # SIGTERM during shutdown cannot end restore-new silently without printing the notice.
            project_restored=False
            warning=None
            try:
                with signal_termination_guard():
                    with temporary_office_dolt(root,holds_office_lock=bool(args.restore_http_state)):
                        # From here the destination starts to exist. Hold its restore lock to the end,
                        # so retire-project cannot pull it away mid-restore, and print the notice for
                        # every way the rest can stop (kittrial-5bb.85 review 01a10219): a failure, a
                        # stop or Ctrl-C in add-project, in the native restore, or in what follows it.
                        import fcntl
                        (root/'backups').mkdir(exist_ok=True)
                        restoring=restore_lock_path(root,args.destination).open('a')
                        fcntl.flock(restoring,fcntl.LOCK_EX)
                        # ``step`` is a one-word holder: ``finish_restore`` names the provisioning step
                        # inside itself, so a failure there prints the provisioning notice and not the
                        # re-point's (kittrial-5bb.202 review item 4, review F8).
                        step=['add-project']
                        try:
                            add_project(root,args.destination,requirements_default=False)
                            # kittrial-5bb.500 F4: from here until finish_restore has succeeded the project is a
                            # leftover if anything stops: backup_project refuses it (see RESTORE_INCOMPLETE_MARKER).
                            write_restore_marker(root,args.destination,args.project)
                            # The native restore runs through the Dolt SQL client (no bd ~10 s read
                            # timeout), in its own process group, and adopts the restored project
                            # identity; a destination without server metadata keeps `bd backup restore`.
                            step[0]='native restore'
                            print(native_restore(root,args.project,args.destination))
                            step[0]='re-point and coordination'
                            warning=finish_restore(root,args,snapshot,step)
                            step[0]='restore marker'
                            clear_restore_marker(root,args.destination)
                            project_restored=True
                        except BaseException as error:
                            # add-project's own refusals (a populated or retired destination) are raised
                            # before it creates anything: they need no notice about a leftover project.
                            if not (step[0]=='add-project' and isinstance(error,ValueError)):
                                destination_state=restore_destination_state(root,args.destination)
                                # The provisioning notice says what the clone now holds, so read the slot
                                # from the clone itself (read-only) instead of assuming the step's failure
                                # means a missing slot (kittrial-5bb.202 rev-3 item 1, review F1). Its
                                # "empty, working project" shape is included: a clone from an empty slotless
                                # source reads that way, and it still needs the provisioning notice.
                                slot=(project_merge_slot_state(root,args.destination)
                                      if step[0]==MERGE_SLOT_STEP and destination_state in ('partial','empty') else None)
                                # The deployment-authority step did not run when this one failed, and the
                                # provisioning notice must not leave that unsaid (kittrial-5bb.240 F1). The
                                # comparison it makes is read-only; the re-grant is never run from here.
                                authority=(restore_authority_not_run(root,args.project,args)
                                           if step[0]==MERGE_SLOT_STEP else None)
                                print(restore_failure_notice(args.destination,error,destination_state,step=step[0],
                                                             merge_slot=slot,
                                                             journals_restored=getattr(args,'journal_restored',None),
                                                             authority_note=authority),
                                      file=sys.stderr)
                            raise
                        finally:
                            restoring.close()
            except BaseException as error:
                if project_restored:
                    stop_reason=(str(error).strip().rstrip('.')
                                 or ('SIGINT' if isinstance(error,KeyboardInterrupt) else type(error).__name__))
                    if args.restore_http_state:
                        print('The project %s was restored, but restore-new was stopped while its temporary Dolt '
                              'was being stopped (%s): the HTTP state was NOT restored. To restore it, run '
                              'restore-new %s NEWNAME --restore-http-state --credentials %s into a NEW name; '
                              'the clone %s can then be retired (admin.py retire-project %s --actor OPERATOR '
                              '--reason REASON, with --force when it holds issues), and its name stays reserved: '
                              'a retired name is never reused.'
                              %(args.destination,stop_reason,args.project,args.credentials,
                                args.destination,args.destination),
                              file=sys.stderr)
                    else:
                        print('The project %s was restored, but restore-new was stopped while its temporary Dolt '
                              'was being stopped (%s).'
                              %(args.destination,stop_reason),
                              file=sys.stderr)
                    end_notes=[]
                    noted=restore_degraded_note(root,args.project,args.destination)
                    if noted:
                        end_notes.append(noted)
                    if getattr(args,'native_only',None) is not None:
                        end_notes.append(native_only_note(root,args,args.native_only))
                    elif getattr(args,'flag_had_nothing',False):
                        end_notes.append(
                            '--without-coordination: this backup has no coordination sidecar at all, so there was '
                            'nothing to leave out; it was restored as a legacy backup, exactly as without the flag.'
                        )
                    if warning:
                        stop_warning=warning
                        if stop_warning.startswith('WARNING: the restore is complete, '):
                            stop_warning='WARNING: the project was restored, '+stop_warning[len('WARNING: the restore is complete, '):]
                        exit_tail=('restore-new exits %d: the restore is complete, but the authority above was NOT re-granted.'
                                   %RESTORE_AUTHORITY_NOT_REGRANTED)
                        if stop_warning.endswith(exit_tail):
                            stop_warning=stop_warning[:-len(exit_tail)]+'restore-new was stopped; the authority above was NOT re-granted.'
                        end_notes.append(stop_warning)
                    files_warning=getattr(args,'task_files_warning',None)
                    if files_warning:
                        end_notes.append(files_warning)
                    for text in end_notes:
                        print(text,file=sys.stderr)
                raise
            # Still under the office lock (F3): the state is written once the project has restored
            # and any temporary Dolt has already been stopped.
            http_text=None
            if args.restore_http_state:
                try:
                    # Review R6: under the termination guard, so a stop removes the temporary and is reported.
                    with signal_termination_guard():
                        http_text=restore_http_state(root,credentials=args.credentials)
                except BaseException as error:
                    # Review R7, r3 N1: no new command during the freeze; the one way out that works.
                    half=getattr(error,'http_state_json_restored',None)
                    kept=getattr(error,'http_state_kept',None) or []
                    if half:
                        state=('the HTTP state was only HALF restored: its JSON %s is the backup\'s, its records file was '
                               'left as it was'%half)
                    else:
                        state='the HTTP state was NOT restored'
                    print('The project %s was restored, but %s: %s.%s To restore the HTTP state, run restore-new %s '
                          'NEWNAME --restore-http-state --credentials %s into a NEW name; the clone %s can then be '
                          'retired (admin.py retire-project %s --actor OPERATOR --reason REASON, with --force when it '
                          'holds issues), and its name stays reserved: a retired name is never reused.'
                          %(args.destination,state,str(error).rstrip('.'),
                            (' The live HTTP state before this restore is kept as %s (mode 0600).'%', '.join(map(str,kept)))
                            if kept else '',
                            args.project,args.credentials,args.destination,args.destination),
                          file=sys.stderr)
                    raise
        print('Restored only into the newly created project; retained original issue IDs. Never use this clone as a second live tracker.')
        # kittrial-5bb.331: the HTTP state pair comes back ONLY on the explicit request.
        if http_text is not None:
            print(http_text)
        else:
            # 'left unrestored', never 'NOT restored': a restore prints that phrase for
            # capability verifiers (tests pin its absence), and this line must not collide.
            print('The HTTP state pair in this backup set (accounts, agents, memberships) was left '
                  'unrestored: pass --restore-http-state (with --credentials keep or revoke, and the web service '
                  'stopped) to restore it. Restoring it revokes every session recorded in it - users and agents '
                  'must sign in again.')
        # A backup recorded degraded restores its tracker, and nothing says what is
        # missing unless this does (kittrial-5bb.105). The run record is advisory here:
        # an unreadable one must not fail a restore that has already succeeded.
        noted=restore_degraded_note(root,args.project,args.destination)
        if noted:print(noted)
        if args.native_only is not None:
            # The last lines, so the operator cannot miss what this restore left out.
            print(native_only_note(root,args,args.native_only))
        elif args.flag_had_nothing:
            print('--without-coordination: this backup has no coordination sidecar at all, so there was nothing '
                  'to leave out; it was restored as a legacy backup, exactly as without the flag.')
        files_warning=getattr(args,'task_files_warning',None)
        if files_warning:
            warning=(warning+'\n'+files_warning) if warning else files_warning
        if warning:
            # The last thing the restore says, after everything on stdout (kittrial-5bb.144),
            # and a distinct exit status, so `restore-new ... && next-step` does not proceed.
            sys.stdout.flush()
            print(warning,file=sys.stderr)
            sys.stderr.flush()
            raise SystemExit(RESTORE_AUTHORITY_NOT_REGRANTED)

def native_only_note(root,args,damaged):
    """What a ``restore-new --without-coordination`` did NOT restore (its last lines)."""
    journal=journal_snapshot_path(root,args.project)
    return ('NOT restored (--without-coordination): the coordination sidecar of backup %s could not be used (%s). '
            '%s has none of its coordination records: no sessions, handoffs, handoff or coordination requests, '
            'merge context, guidance, onboarding, feedback or record journals; and the operators and verifiers that '
            'backup records were neither compared nor re-granted.\nThe operation journal %s.'
            %(args.project,'; '.join('%s: %s'%(copy.relative_to(root).as_posix(),problem) for copy,problem in damaged),
              args.destination,
              'was restored from %s'%journal.relative_to(root).as_posix() if getattr(args,'journal_restored',False)
              else 'was not restored: the backup has no operation-journal snapshot'))

def task_files_size_text(count):
    import task_files
    return task_files.size_text(count)

def restore_task_files(root,source,destination):
    """Place the source's task-files backup into the restored project, checked first (kittrial-5bb.380).

    Returns None when the files were restored, or there were none to restore, and the warning that
    makes the restore end with exit 3 when the backup's files did not match their manifest (nothing
    of them is placed then). A backup without the folder (an older kit, or a copy that lost it)
    restores as before, and says that the restored file records will report their files missing."""
    import task_files
    backup=task_files_backup_path(root,source)
    path=project_dir(root,destination)
    if not os.path.lexists(str(backup)):
        outcome={'status':'absent'}        # nothing to place, so no lock is taken
    else:
        import fcntl
        with (path/'.coordination.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            try:
                outcome=task_files.restore_folder(backup,path)
            except (OSError,ValueError) as refused:
                if not _task_files_read_error(refused):raise
                outcome={'status':'refused','problems':[str(refused)]}
    if outcome['status']=='absent':
        print('This backup has no task files (backups/%s.task-files): any file records the task history '
              'holds now say that the stored file is missing.'%source)
        return None
    if outcome['status']=='restored':
        print('Task files restored: %d files, %s, checked against the backup\'s manifest.'
              %(outcome['files'],task_files.size_text(outcome['bytes'])))
        return None
    return ('Task files NOT restored: the backup %s does not match its manifest, so none of its files was '
            'placed (the project itself is restored). %s'%(backup,' '.join(outcome['problems'][:10])))

def finish_restore(root,args,snapshot,step=None):
    """What ``restore-new`` does after the native restore: re-point, sidecar, journals, slot.

    ``step`` is the caller's one-word holder, when it has one: the merge-slot provisioning
    step names itself in it, so a failure there prints its own notice rather than the
    re-point's (kittrial-5bb.202 review item 4, review F8). A caller that passes none (the
    focused tests) gets the same work with no naming.
    """
    def at(name):
        if isinstance(step,list) and step:step[0]=name
    # The native restore brings the SOURCE project's backup configuration with the
    # restored database: `.beads/dolt-backup.json` and the restored `dolt_backups`
    # row both still name `backups/<source>`. Left there, `backup <destination>`
    # would sync the clone into the source project's directory (rewriting a
    # generation whose complete sidecar and journal snapshot describe the source)
    # and leave the clone's own directory stale, so re-point the destination at
    # `backups/<destination>` before anything else. `bd backup init` updates an
    # already-configured destination in place; validate_backup_target refuses any
    # clone that was not re-pointed this way.
    run_bd(root,args.destination,['backup','init',str(root/'backups'/args.destination)])
    at('re-point and coordination')
    # The deployment authority merges come last (kittrial-5bb.142): they are the only step
    # that waits on the deployment lock, and a refusal there must leave a complete restore.
    # --without-coordination (kittrial-5bb.152): no coordination files, no authority; the
    # operation journal is restored as before when the backup has a snapshot.
    if getattr(args,'native_only',None) is not None:
        # An explicit omission of coordination still cannot silently revive
        # native facts whose correction evidence the command can see.
        restore_lifecycle_void_family(root,args.destination,{})
        restore_web_lifecycle_mark_family(root,args.destination,{})
        sidecar=False
    else:
        sidecar=restore_coordination(root,args.project,args.destination,authority=False)
    # Rooms are their own backup file, not coordination: restore them on both the sidecar and
    # --without-coordination paths. A damaged file refused before the destination existed.
    rooms_line=restore_rooms(root,args.project,args.destination,
                             without_rooms=getattr(args,'without_rooms',False))
    if rooms_line:print(rooms_line)
    interviews_line=restore_interviews(root,args.project,args.destination,
                                       without_interviews=getattr(args,'without_interviews',False))
    if interviews_line:print(interviews_line)
    standards_line=restore_standards(root,args.project,args.destination,
                                     without_standards=getattr(args,'without_standards',False))
    if standards_line:print(standards_line)
    # What the deployment-authority step at the END of this function needed: it does not run when
    # the merge-slot step below fails, so the notice must say what was not compared and not
    # re-granted, and it can only say that knowing this (kittrial-5bb.240 F1).
    args.sidecar_restored=sidecar
    import web_lifecycle_marks as marks
    mark_family=marks.read_journal(project_dir(root,args.destination))
    if mark_family['entries']:
        print('WARNING: restored web integration marks retain their original project binding. '
              'restore-new requires a different project name: these marks DO NOT confer marked '
              'integration eligibility in this destination. Historical marked integrations are '
              'questionable here and cannot qualify later contribution bases on mark authority. '
              'Preserve the complete original backup and ask an installation operator to reconcile '
              'eligibility before continuing integrations.',file=sys.stderr)
    else:
        print('This backup restored no web integration mark family: no marked eligibility was restored. '
              'An older kit may omit this family; absence here does not prove it was absent at the source.')
    restored=restore_journal(snapshot,
                             project_dir(root,args.destination)/JOURNAL_STORE_NAME)
    args.journal_restored=restored is not None
    if restored is None:
        print('Backup has no operation-journal snapshot; the restored project starts with an empty identity journal.')
    # The native restore replaced the destination's rows with the SOURCE database's, so a
    # source made before the slot was provisioned leaves the clone without a merge slot.
    # This is a way of making a project that the kit controls, so close it here: provision the
    # slot idempotently, AFTER the re-point, the coordination sidecar and the journals, so a
    # failure here leaves everything else the clone needs in place and only the slot to mend
    # (kittrial-5bb.202 item 3; rev-3 item 1, review F1: it ran BEFORE them and the notice
    # then claimed journals that were never restored). It still runs for a native-only
    # restore, whose journal step above is kept.
    # kittrial-5bb.500 F4: the clone now holds the restored tracker, its own backup target, its coordination
    # files and its journals, which is exactly what the notices of a failure from here on say (they promise
    # nothing about its backup failing, and test_merge_slot_real_bd pins that it succeeds): the leftover
    # marker, which makes backup refuse a half restore, ends here, not at the end of this function.
    clear_restore_marker(root,args.destination)
    at(MERGE_SLOT_STEP)
    provision_merge_slot(root,args.destination)
    at('task files')
    args.task_files_warning=restore_task_files(root,args.project,args.destination)
    if getattr(args,'native_only',None) is not None:
        return None
    if not sidecar:
        # A legacy backup records no deployment authority: there is nothing to re-grant, and
        # the authority step does not run (it would read no sidecar).
        if args.restore_operators or args.restore_verifiers:
            print('This backup has no coordination sidecar, so it records no operators or verifiers: '
                  '--restore-operators/--restore-verifiers re-granted nothing.')
        return None
    return restore_authority(root,args.project,restore_operators=args.restore_operators,
                             restore_verifiers=args.restore_verifiers,actor=args.actor,reason=args.reason)

def task_files_command(root,args):
    """``admin.py task-files verify|purge|proxy-check`` (kittrial-5bb.380); returns the exit status."""
    import fcntl
    import task_files
    if args.operation=='proxy-check':
        if args.project is not None:raise ValueError('task-files proxy-check takes no project; give --url')
        if not args.url:raise ValueError('task-files proxy-check needs --url PUBLIC_URL (the address people use)')
        from server_address import public_url_problem
        problem=public_url_problem(args.url,'--url')
        if problem:raise ValueError(problem)
        cap=task_files.limits(root)['max_file_bytes']
        if args.bytes is not None and not 1<=args.bytes<=cap:
            raise ValueError('task-files proxy-check --bytes is 1 to %d (the per-file limit, task_files.max_file_bytes)'%cap)
        size=args.bytes if args.bytes is not None else cap
        result=task_files.proxy_check(args.url,size,cafile=args.cafile)
        print(result['sentence'])
        print(json.dumps(result,sort_keys=True))
        return 0 if result['passed'] else 1
    if not args.project:raise ValueError('task-files %s needs a project'%args.operation)
    validate_name(args.project)
    path=project_dir(root,args.project)
    if not (path/'.beads/metadata.json').is_file():raise ValueError('Unknown/uninitialized project')
    if args.operation=='verify':
        try:
            # kittrial-5bb.380 r2 (s5): the shared lock only to read and to confirm, never while hashing.
            result=task_files.verify(path,lock=coordination_lock(path,shared=True))
        except (OSError,ValueError) as refused:
            if not _task_files_read_error(refused):raise
            raise ValueError(str(refused)) from None
        for key,label in (('mismatched','does not match its name'),('wrong_size','has another size than its record'),
                          ('missing','is missing (a live record names it)')):
            for item in result[key]:
                print('task file %s %s'%(item['sha256'],label))
        for item in result['unreadable']:
            print('journal file %s cannot be read as an entry: %s'%(item['path'],item['problem']))
        print('Checked %d stored files: %d mismatched, %d of another size, %d missing; %d journal files that cannot '
              'be read; %d orphans and %d old temporary files (task-files purge removes those).'
              %(result['checked'],len(result['mismatched']),len(result['wrong_size']),len(result['missing']),
                len(result['unreadable']),len(result['orphans']),len(result['stale_temp'])))
        print(json.dumps(result,sort_keys=True))
        return 1 if result['mismatched'] or result['wrong_size'] or result['missing'] or result['unreadable'] else 0
    # purge
    if not args.closed_before:raise ValueError('task-files purge needs --closed-before YYYY-MM-DD')
    from keyed_records import require_configured_operator
    require_configured_operator(args.actor,operators(root,strict=True),'purge task files')
    with (path/'.coordination.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        # kittrial-5bb.380 r2 (s2): the rows are read under the lock, so a task reopened before it is seen as open.
        rows={row.get('id'):row for row in record_json.loads_rows(run_bd(root,args.project,['export','--all']))
              if isinstance(row,dict)}
        try:
            if task_files.folder(path) is None:
                print('Project %s has no task files; nothing to purge.'%args.project)
                return 0
            plan=task_files.purge_plan(path,args.closed_before,rows)
            if args.dry_run:
                for item in plan['remove']:
                    print('would remove %s %s (%s): %s'%(item['kind'],item.get('sha256') or item.get('name'),
                                                         task_files.size_text(item['bytes']),item['why']))
                for item in plan['kept_referenced']:
                    print('kept %s of task %s (%s): another live record needs it'%(item['sha256'],item['task'],item['why']))
                print('Dry run: %d to remove (%s), %d kept because a live record needs them; nothing was removed.'
                      %(len(plan['remove']),task_files.size_text(sum(i['bytes'] for i in plan['remove'])),
                        len(plan['kept_referenced'])))
                return 0
            line=task_files.purge(path,plan,args.actor,utc_stamp,reason=args.reason)
        except task_files.Refusal as refused:
            raise ValueError(str(refused)) from None
    print('Purged %d (%s) as %s; the line is in .task-files/audit.jsonl; %d kept because a live record needs them.'
          %(len(line['removed']),task_files.size_text(line['bytes']),args.actor,len(line['kept_referenced'])))
    for item in line['failed']:
        print('NOT purged: %s %s: %s'%(item.get('kind'),item.get('sha256') or item.get('name'),item['problem']),
              file=sys.stderr)
    return 1 if line['failed'] else 0

def kit_refusal(error):
    """Whether a ``ValueError`` is one of the kit's own refusals: exactly ``ValueError``
    (what the kit raises), or a subclass a kit module defines. A standard-library
    subclass (``json.JSONDecodeError``, ``UnicodeDecodeError``) is not."""
    if type(error) is ValueError:return True
    module=sys.modules.get(type(error).__module__)
    try:
        return Path(getattr(module,'__file__','') or '/nonexistent/x').resolve().parent==Path(__file__).resolve().parent
    except (OSError,ValueError):
        return False

def run_main():
    """``main()`` with the command-line exits: a failure is one line, never a traceback.

    Kit refusals keep the ``ValueError: `` prefix; concrete kit exception names follow it,
    except for ``ConfigurationUnreadable`` whose existing one-line text is a compatibility
    contract. Embedded line breaks are escaped. Only the kit's own refusals are shortened
    (``kit_refusal``): any other error, including a ``ValueError`` subclass from the
    standard library such as ``JSONDecodeError``, keeps its traceback, because the traceback
    is the only thing that says where it came from.
    """
    try: main()
    except ValueError as e:
        if not kit_refusal(e):raise
        message=str(e).replace('\r','\\r').replace('\n','\\n')
        class_name = '' if type(e) in (ValueError, ConfigurationUnreadable) else type(e).__name__ + ': '
        raise SystemExit('ValueError: %s%s'%(class_name,message))
    except subprocess.CalledProcessError as e:
        # Never echo credential-bearing command input or the environment.
        raise SystemExit(f'Command failed ({e.returncode}): {e.stderr[:2000]}')
    except subprocess.TimeoutExpired as e:
        # The client's group was already stopped; report the ceiling, never the command.
        raise SystemExit(f'Command timed out after {e.timeout} s')
    except TerminatedBySignal as e:
        # The guarded cleanup ran (previous pair kept, sync client's group stopped); exit
        # with the conventional 128+signal status instead of a traceback.
        raise SystemExit(128+e.signum)
    except KeyboardInterrupt:
        # Ctrl-C: the command's own notice (if it has one) is already printed; exit with the
        # conventional status for SIGINT instead of a traceback.
        raise SystemExit(128+signal.SIGINT)

if __name__=='__main__':
    run_main()
