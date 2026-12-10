#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

environment = dict(os.environ)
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
os.execvpe(sys.executable, [sys.executable, *sys.argv[1:]], environment)
