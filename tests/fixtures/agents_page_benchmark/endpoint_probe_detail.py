import collections
import json
import os
import subprocess
import time

import admin
import endpoint
import work
import http_authority
import read_cache
import record_json

events = collections.defaultdict(lambda: [0, 0.0, 0])
run = subprocess.run

def counted_run(cmd, *args, **kwargs):
    exe = os.path.basename(str(cmd[0]))
    started = time.perf_counter()
    result = run(cmd, *args, **kwargs)
    if exe in ('bd', 'dolt'):
        name = 'dolt.sql' if exe == 'dolt' else ('bd.export' if 'export' in cmd else 'bd.other')
        output = result.stdout or ''
        size = len(output.encode('utf-8') if isinstance(output, str) else output)
        row = events[name]
        row[0] += 1
        row[1] += time.perf_counter() - started
        row[2] += size
    return result

def meter(module, attr, name, size=None):
    original = getattr(module, attr)
    def traced(*args, **kwargs):
        start = time.perf_counter()
        result = original(*args, **kwargs)
        row = events[name]
        row[0] += 1
        row[1] += time.perf_counter() - start
        row[2] += size(result) if size else 0
        return result
    setattr(module, attr, traced)

subprocess.run = counted_run
meter(endpoint, 'execute', 'endpoint.execute')
meter(work, 'execute', 'work.execute')
meter(work, 'queue', 'work.queue')
meter(admin, 'read_regular_text', 'endpoint.regular_file')
meter(http_authority, 'read_state', 'endpoint.authority')
meter(read_cache, 'project_generation', 'generation')
meter(read_cache, '_read_no_follow', 'cache.file', lambda result: len(result or b''))
meter(read_cache, '_cached_rows', 'cache.lookup', lambda result: int(result is not None))
meter(read_cache, '_full_refresh', 'cache.refresh')
meter(read_cache, 'cached_export_rows', 'cached_export_rows')
meter(record_json, 'loads_rows', 'export.parse')
try:
    endpoint.main()
finally:
    with open(os.environ['TASK596_ENDPOINT_TRACE'], 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(events) + '\n')
