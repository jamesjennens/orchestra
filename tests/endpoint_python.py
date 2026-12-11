#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path


def build_environment(base_env):
    environment = dict(base_env)
    home = Path(environment.get('HOME', ''))
    shim = home / 'future_clock.so'
    if shim.is_file():
        environment['LD_PRELOAD'] = str(shim)
    clock_shift = home / 'clock_shift.json'
    if clock_shift.is_file():
        cfg = json.loads(clock_shift.read_text(encoding='utf-8'))
        shim_dir = str(cfg.get('shim_dir', '') or '')
        days = cfg.get('days')
        if shim_dir and days is not None and str(days) != '':
            existing = [p for p in environment.get('PYTHONPATH', '').split(os.pathsep) if p]
            if shim_dir not in existing:
                existing.insert(0, shim_dir)
            environment['PYTHONPATH'] = os.pathsep.join(existing)
            environment['KITTRIAL_CLOCK_SHIFT_DAYS'] = str(days)
            proof_dir = str(cfg.get('proof_dir', '') or '')
            if proof_dir:
                environment['KITTRIAL_CLOCK_SHIFT_PROOF_DIR'] = proof_dir
    return environment


def _signed_exit_code(returncode):
    if 0x80000000 <= returncode <= 0xFFFFFFFF:
        return returncode - 0x100000000
    return returncode


def main():
    environment = build_environment(os.environ)
    argv = [sys.executable, *sys.argv[1:]]
    if os.name == 'posix':
        os.execvpe(sys.executable, argv, environment)
    completed = subprocess.run(argv, env=environment)
    raise SystemExit(_signed_exit_code(completed.returncode))


if __name__ == '__main__':
    main()
