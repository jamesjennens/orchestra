"""Measure task detail on a disposable make_installation.py sample.

Pass the generated directory. This closes three unrelated synthetic tasks. Each record covers one
detail render, from navigation to the last visible section. Times are relative
milliseconds, measured on the client. This measures DOM readiness, not paint.
"""
import argparse
import collections
import json
import os
import subprocess
import time
from pathlib import Path


def validate(sample):
    calls = sample['calls']
    counts = collections.Counter(call['name'] for call in calls)
    if counts.pop('history', 0) < 1 or counts != dict(orch00=1, brief=1, files=1, lifecycle=1):
        raise ValueError('Unexpected task detail request set')
    for call in calls:
        if call['status'] != 200 or call['bytes'] <= 0:
            raise ValueError('Unsuccessful request')
        if not 0 <= call['start'] <= call['first'] <= call['end'] <= sample['complete']:
            raise ValueError('Invalid request times')
    brief = next(c for c in calls if c['name'] == 'brief')
    history = next(c for c in calls if c['name'] == 'history')
    if max(brief['start'], history['start']) >= min(brief['end'], history['end']):
        raise ValueError('History and brief did not overlap')
    if not brief['end'] <= sample['useful'] <= sample['activity'] <= sample['complete']:
        raise ValueError('Invalid rendering times')
    if history['end'] > sample['activity']:
        raise ValueError('Activity preceded history')


def main():
    import make_installation as generator

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    shape = json.loads((root / 'shape.json').read_text())
    if shape['seed'] != generator.SEED or shape['factor'] not in (1, 2):
        parser.error('Expected a synthetic installation')
    project = generator.PROJECTS[0]
    actions = []

    def endpoint(*args, **kwargs):
        start = time.monotonic()
        try:
            return real(*args, **kwargs)
        finally:
            actions.append([args[0], round(1000 * (time.monotonic() - start))])

    def page(mode, n):
        actions.clear()
        sample = dict(task=i, mode=mode, n=n, load=os.getloadavg(), utc=time.strftime('%FT%TZ', time.gmtime()))
        node.stdin.write(json.dumps(dict(port=port, token=token, tid=generator.task_id(project, i))) + '\n')
        node.stdin.flush()
        sample.update(json.loads(node.stdout.readline()), actions=actions)
        validate(sample)
        print(json.dumps(sample), flush=True)

    script = Path(__file__).with_name('task_detail.mjs')
    with subprocess.Popen(['node', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as node:
        for index, i in enumerate((2, 1, 0)):
            generator.checks(root, root / 'home')
            with generator.database(root), generator.website(root) as (port, backend):
                token = generator.login(root, port)
                real = backend._endpoint
                backend._endpoint = endpoint
                page('start', 0)
                for n in range(3):
                    page('warm', n)
                tid = generator.task_id(project, 302 + index)
                generator.admin.run_bd(root, project, ['close', tid, '--reason', 'Completed synthetic task'])
                for n in range(3):
                    page('closed', n)


if __name__ == '__main__':
    main()
