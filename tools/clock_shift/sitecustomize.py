"""Wall-clock shift shim for Orchestra/kittrial tests (kittrial-5bb.681).

Activated only when this directory is on PYTHONPATH and
KITTRIAL_CLOCK_SHIFT_DAYS is set to a non-zero finite number.

Shifts Python wall-clock APIs (time.time, time.time_ns, time.gmtime,
time.localtime, time.strftime, time.ctime, datetime.date.today,
datetime.datetime.now, datetime.datetime.today, datetime.datetime.utcnow)
without touching monotonic/perf_counter/process_time/thread_time/sleep or
any kernel/OS/subprocess binary clock (dolt, bd, git, openssl).
"""
import datetime as _dt
import json as _json
import math as _math
import os as _os
import sys as _sys
import time as _time

_ENV_DAYS = 'KITTRIAL_CLOCK_SHIFT_DAYS'
_ENV_PROOF_DIR = 'KITTRIAL_CLOCK_SHIFT_PROOF_DIR'


def _parse_shift_days(raw):
    try:
        days = float(raw)
    except ValueError as exc:
        raise ValueError(
            'invalid %s=%r: must be a finite number' % (_ENV_DAYS, raw)
        ) from exc
    if not _math.isfinite(days):
        raise ValueError(
            'invalid %s=%r: must be a finite number' % (_ENV_DAYS, raw)
        )
    return days


def _activate():
    raw = _os.environ.get(_ENV_DAYS)
    if raw is None or raw == '':
        return
    try:
        shift_days = _parse_shift_days(raw)
    except ValueError as exc:
        # site.execsitecustomize() catches Exception and lets startup continue.
        # Exit with SystemExit (a BaseException) so bad values fail closed.
        _sys.stderr.write('ValueError: %s\n' % exc)
        _sys.stderr.flush()
        _sys.exit(2)
    if shift_days == 0.0:
        return

    shift_seconds = shift_days * 86400.0
    shift_ns = int(round(shift_seconds * 1_000_000_000))

    orig_time = _time.time
    orig_time_ns = _time.time_ns
    orig_gmtime = _time.gmtime
    orig_localtime = _time.localtime
    orig_strftime = _time.strftime
    orig_ctime = _time.ctime
    orig_date = _dt.date
    orig_datetime = _dt.datetime
    tz_utc = _dt.timezone.utc

    def _shifted_time():
        return orig_time() + shift_seconds

    def _shifted_time_ns():
        return orig_time_ns() + shift_ns

    def _shifted_gmtime(secs=None):
        if secs is None:
            return orig_gmtime(_shifted_time())
        return orig_gmtime(secs)

    def _shifted_localtime(secs=None):
        if secs is None:
            return orig_localtime(_shifted_time())
        return orig_localtime(secs)

    def _shifted_strftime(fmt, t=None):
        if t is None:
            return orig_strftime(fmt, _shifted_localtime())
        return orig_strftime(fmt, t)

    def _shifted_ctime(secs=None):
        if secs is None:
            return orig_ctime(_shifted_time())
        return orig_ctime(secs)

    class _DateMeta(type):
        def __instancecheck__(cls, instance):
            if cls is _ShiftedDate:
                return isinstance(instance, orig_date)
            return super().__instancecheck__(instance)

        def __subclasscheck__(cls, subclass):
            if cls is _ShiftedDate:
                return issubclass(subclass, orig_date)
            return super().__subclasscheck__(subclass)

    class _DatetimeMeta(type):
        def __instancecheck__(cls, instance):
            if cls is _ShiftedDatetime:
                return isinstance(instance, orig_datetime)
            return super().__instancecheck__(instance)

        def __subclasscheck__(cls, subclass):
            if cls is _ShiftedDatetime:
                return issubclass(subclass, orig_datetime)
            return super().__subclasscheck__(subclass)

    class _ShiftedDate(orig_date, metaclass=_DateMeta):
        @classmethod
        def today(cls):
            return cls.fromtimestamp(_shifted_time())

    class _ShiftedDatetime(orig_datetime, metaclass=_DatetimeMeta):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(_shifted_time(), tz=tz)

        @classmethod
        def today(cls):
            return cls.fromtimestamp(_shifted_time())

        @classmethod
        def utcnow(cls):
            # Avoid deprecated utcfromtimestamp() so Python 3.13 emits zero warnings.
            return cls.fromtimestamp(_shifted_time(), tz=tz_utc).replace(tzinfo=None)

    _time.time = _shifted_time
    _time.time_ns = _shifted_time_ns
    _time.gmtime = _shifted_gmtime
    _time.localtime = _shifted_localtime
    _time.strftime = _shifted_strftime
    _time.ctime = _shifted_ctime
    _dt.date = _ShiftedDate
    _dt.datetime = _ShiftedDatetime

    _sys._kittrial_clock_shift_days = shift_days

    proof_dir = _os.environ.get(_ENV_PROOF_DIR)
    if proof_dir and _os.path.isdir(proof_dir):
        pid = _os.getpid()
        start_ns = orig_time_ns()
        unshifted_epoch = orig_time()
        shifted_epoch = _shifted_time()
        payload = {
            'pid': pid,
            'ppid': _os.getppid(),
            'days': shift_days,
            'unshifted_epoch': unshifted_epoch,
            'shifted_epoch': shifted_epoch,
            'delta_seconds': shifted_epoch - unshifted_epoch,
            'argv0': _sys.argv[0] if _sys.argv else '',
        }
        final_name = '%d-%d.json' % (pid, start_ns)
        tmp_name = '.tmp-%d-%d.json' % (pid, start_ns)
        final_path = _os.path.join(proof_dir, final_name)
        tmp_path = _os.path.join(proof_dir, tmp_name)
        with open(tmp_path, 'w', encoding='utf-8') as handle:
            _json.dump(payload, handle, sort_keys=True)
        _os.replace(tmp_path, final_path)
        _sys._kittrial_clock_shift_proof_file = final_name


_activate()
