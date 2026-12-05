"""kittrial-5bb.636 item 3, measured: the attention chip in an agent card's head is one line, inside its card.

A real headless Chromium (found as test_site_look_523 finds it: ORCHESTRA_WEB_TEST_BROWSER, else chromium/chrome on
PATH) runs the real Agents view on the prototype's mock service, as test_site_look_525 does, at 1280 and 375 px. Next
to the mock's own agents it renders one card per attention state (web/js/views/agents.js ATTENTION) with a long,
unbreakable agent name, so the heading competes with the chip for the width. For every `.agent-head > .chip` it
counts the line boxes of the chip's text and checks the chip ends inside its card. It skips when no browser is found.

KITTRIAL_636_SHOTS, when set to a folder, also writes a screenshot of each width there (for the delivery).
"""
import html
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_site_look_523 import find_browser

ROOT = Path(__file__).resolve().parent.parent
CSS = ROOT / 'web' / 'css' / 'app.css'


def harness_page(measure=True):
    js = (ROOT / 'web' / 'js').as_uri()
    return f'''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="{CSS.as_uri()}"></head>
<body><div id="app"></div>
<script type="module">
import {{ start }} from '{js}/app.js';
import {{ createMock }} from '{js}/mock.js';
import {{ agentCard, ATTENTION }} from '{js}/views/agents.js';
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const out = {{ chips: [], errors: [] }};
try {{
  const ctx = await start(document.getElementById('app'), {{ transport: createMock({{ extra: null, latency: 5 }}), features: {{ requirements: true }} }});
  await wait(300);
  const user = await ctx.api.login('priya', 'demo');
  await ctx.signedIn(user); await wait(400);
  ctx.go('/agents?project=all'); await wait(800);
  const host = document.querySelector('[data-agents-host]');
  const grid = document.createElement('div');
  grid.className = 'agent-grid'; grid.setAttribute('data-636-states', '');
  for (const state of Object.keys(ATTENTION)) {{
    const raw = {{ id: 'agt_' + state, name: 'n', display_name: 'Longagentnamewithoutanyspaces' + state.toUpperCase(),
      tool: 'GitHub Copilot in VS Code', owner: 'usr_priya', owner_display_name: 'Priya Raman', enabled: true, projects: [],
      coordinates: [], credentials: [], scopes: ['tasks'], attention: state, claimable: 0, items: [], last_seen_at: new Date().toISOString() }};
    const cell = document.createElement('div'); cell.className = 'stack'; cell.setAttribute('data-agent', raw.id);
    cell.append(agentCard(ctx, raw, {{ lean: true }}));
    grid.append(cell);
  }}
  (host || document.body).prepend(grid);
  await wait(100);
  for (const chip of document.querySelectorAll('.agent-head > .chip')) {{
    const card = chip.closest('.agent-card');
    const text = Array.from(chip.childNodes).find((n) => n.nodeType === 3 && n.textContent.trim());
    const range = document.createRange(); range.selectNodeContents(text || chip);
    const lines = new Set(Array.from(range.getClientRects()).map((x) => Math.round(x.top))).size;
    const c = chip.getBoundingClientRect(), k = card.getBoundingClientRect();
    out.chips.push({{ text: chip.textContent.trim(), lines, inside: c.right <= k.right + 0.5 && c.left >= k.left - 0.5,
      synthetic: Boolean(chip.closest('[data-636-states]')) }});
  }}
  // kittrial-5bb.630: the Agents page is a table; its own status chips are one line and inside their cell too.
  out.tableChips = [];
  for (const chip of document.querySelectorAll('.agent-table td .chip')) {{
    const cell = chip.closest('td');
    const text = Array.from(chip.childNodes).find((n) => n.nodeType === 3 && n.textContent.trim());
    const range = document.createRange(); range.selectNodeContents(text || chip);
    const lines = new Set(Array.from(range.getClientRects()).map((x) => Math.round(x.top))).size;
    const c = chip.getBoundingClientRect(), k = cell.getBoundingClientRect();
    out.tableChips.push({{ text: chip.textContent.trim(), lines, inside: c.right <= k.right + 0.5 && c.left >= k.left - 0.5 }});
  }}
  // kittrial-5bb.630 r2 (codexrev S4): the phone layout is still a compact table, one row per agent.
  const table = document.querySelector('.agent-table');
  if (table) {{
    const wrap = table.closest('.table-wrap') || table.parentElement;
    const firstRow = table.querySelector('tbody tr[data-agent]');
    out.tableLayout = {{
      cellDisplay: firstRow ? getComputedStyle(firstRow.querySelector('td')).display : null,
      visible: firstRow ? Array.from(firstRow.querySelectorAll('td')).filter((td) => getComputedStyle(td).display !== 'none')
        .map((td) => td.className) : [],
      fits: table.getBoundingClientRect().width <= wrap.getBoundingClientRect().width + 1,
      tallestRow: Math.max(0, ...Array.from(table.querySelectorAll('tbody tr[data-agent]')).map((tr) => Math.round(tr.getBoundingClientRect().height))),
    }};
  }}
  out.states = Object.keys(ATTENTION).length;
  out.pageScrollsSideways = document.documentElement.scrollWidth > document.documentElement.clientWidth + 1;
}} catch (error) {{ out.errors.push(String(error && error.stack || error).slice(0, 600)); }}
{"document.title = 'MEASURE' + JSON.stringify(out);" if measure else ""}
</script></body></html>'''


def run(browser, width, height, shot=None):
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / 'chips.html'
        page.write_text(harness_page(measure=shot is None), encoding='utf-8')
        args = [browser, '--headless', '--no-sandbox', '--disable-gpu', '--allow-file-access-from-files', '--hide-scrollbars',
                f'--window-size={width},{height}', '--virtual-time-budget=30000']
        args += ['--screenshot=' + str(shot), page.as_uri()] if shot else ['--dump-dom', page.as_uri()]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=180)
    if shot:
        return None
    m = re.search(r'<title>(MEASURE.*?)</title>', proc.stdout, re.S)
    if not m:
        raise AssertionError('measurement did not run (rc %s): %s %s' % (proc.returncode, proc.stdout[:300], proc.stderr[-600:]))
    return json.loads(html.unescape(m.group(1))[len('MEASURE'):])


@unittest.skipUnless(find_browser(), 'no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)')
class AttentionChipMeasured(unittest.TestCase):
    def check(self, width, height):
        data = run(find_browser(), width, height)
        self.assertEqual([], data['errors'])
        synthetic = [c for c in data['chips'] if c['synthetic']]
        self.assertGreaterEqual(data['states'], 7)
        self.assertEqual(data['states'], len(synthetic), data['chips'])   # one per ATTENTION state
        # kittrial-5bb.630: the mock's own agents are table rows; their chips are measured in the table.
        self.assertTrue(data['tableChips'], data)
        self.assertEqual([], [c for c in data['tableChips'] if c['lines'] != 1 or not c['inside']])
        wrapped = [c for c in data['chips'] if c['lines'] != 1 or not c['inside']]
        self.assertEqual([], wrapped)
        self.assertFalse(data['pageScrollsSideways'])
        folder = os.environ.get('KITTRIAL_636_SHOTS')
        if folder:
            run(find_browser(), width, height, shot=Path(folder) / ('agents-636-%d.png' % width))

    def test_phone_375(self):
        self.check(375, 2400)

    def test_the_phone_table_is_compact(self):
        # codexrev S4: at 375 px the table stays a table (no full-width block per cell). Machine, Keys, Projects,
        # Last seen and Owner live in the side panel there; the row keeps select, name, expiry and state, and fits.
        layout = run(find_browser(), 375, 2400)['tableLayout']
        self.assertEqual('table-cell', layout['cellDisplay'], layout)
        self.assertEqual(['col-select', 'col-name', 'col-expires', 'col-state'], layout['visible'])
        self.assertTrue(layout['fits'], layout)
        self.assertLessEqual(layout['tallestRow'], 96, layout)

    def test_the_desktop_table_shows_every_column(self):
        layout = run(find_browser(), 1280, 1400)['tableLayout']
        self.assertEqual('table-cell', layout['cellDisplay'], layout)
        self.assertEqual(9, len(layout['visible']), layout)

    def test_desktop_1280(self):
        self.check(1280, 1400)


if __name__ == '__main__':
    unittest.main()
