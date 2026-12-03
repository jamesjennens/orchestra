# Agents-page performance fixture

Run the same three scripts from the base and candidate checkout roots. Point
`PYTHONPATH` at that checkout and its `tests` directory. Invoke `detail.py`
by its absolute path when measuring a base that predates the fixture.

Use the pinned Beads binary via `ORCHESTRA_BD_BIN`, Node, and the test runner's
fresh `HOME` and `TMPDIR`. Set `ORCHESTRA_TEST_TMP` to the same temporary
directory and `TASK596_ENDPOINT_TRACE` to a file there. Keep bytecode caching
on with a fresh `PYTHONPYCACHEPREFIX` in the scratch directory. If running
Node with an 8 GiB address-space cap, use `NODE_OPTIONS=--disable-wasm-trap-handler`
for both sides of the comparison.

The fixture starts a disposable loopback HTTP service and a disposable Dolt
server. It seeds three projects and exercises 30 and 100 agents. Every API
phase uses three reads, with cold clearing the kit export cache, warm reading
the same generation, and active following a one-project write. The separate
stress case adds 960 closed rows with long descriptions to one project.

The JSON lines on stdout record elapsed times, read and file counts, and the
local DOM shim's card and settled times. The DOM shim runs the agents view
without a browser layout engine. The unpaged reference probe is measured
separately from the view's actual network requests.
