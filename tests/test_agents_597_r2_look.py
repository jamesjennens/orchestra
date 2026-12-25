"""kittrial-5bb.597 slice 1, round 2, measured in a real headless Chromium.

test_agents_597_look.py (round 1) had never met a browser. Its page loads the app with import() from its script, and
Chromium's virtual clock does not wait for that: the 30 s budget is spent before the app has loaded, and all four tests
end in "measurement did not run". This file runs the same page, roster and checks with one line more, which loads the
app's modules before the clock starts (PRELOAD), so the round 1 file stays as it was.

It also measures the page as the captures show it (MATRIX): 1280, 1440 and 390 px, light and dark, the table and the
open panel, with 0, 5 and 200 agents. The list is served in pages of 100, as the service does. Every name is invented.
tests/capture_agents_597_r2.py writes the pictures. It skips when no browser is found (ORCHESTRA_WEB_TEST_BROWSER).

The Python here is kept to what 3.6 has (tests/test_old_interpreter.py).
"""
import contextlib
import copy
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_agents_597_look as look  # noqa: E402

PRELOAD = "<script type=\"module\">import '@@JS@@/app.js'; import '@@JS@@/views/agents.js';</script>\n"
#: Tall enough that nothing scrolls the page: --screenshot draws from the document's top, so on a scrolled page the fixed
#: panel would be drawn lower than a reader sees it. On a phone the table starts below the first screen.
SIZES = ((1280, 1150), (1440, 1150), (390, 1800))
THEMES = ('light', 'dark')
COUNTS = (0, 5, 200)


def swapped(page, old, new):
    if page.count(old) != 1:
        raise AssertionError('the round 1 page has %d of %r, not one' % (page.count(old), old))
    return page.replace(old, new)


def loaded_page():
    """The round 1 page with the app's modules loaded before its script runs."""
    return swapped(look.PAGE, '<body>', '<body>' + PRELOAD)


def matrix_page():
    page = loaded_page()
    page = swapped(page, "if (route === '/v1/agents') return ok({ items: DATA.agents, total: DATA.agents.length, next_cursor: null,",
                   "if (route === '/v1/agents') return ok({ ...pageOf(path),")
    page = swapped(page, 'function transport(method, path) {', '''function pageOf(path) {
  const query = new URLSearchParams(path.split('?')[1] || ''), from = Number(query.get('cursor') || 0), to = from + Number(query.get('limit') || 100);
  return { items: DATA.agents.slice(from, to), total: DATA.agents.length, next_cursor: to < DATA.agents.length ? String(to) : null };
}
function transport(method, path) {''')
    # With no agent there is no table to measure.
    page = swapped(page, '  common();\n', '''  if (DATA.agents.length) common();
  else {
    await until('the empty page', () => /No agents yet/.test(text(one('[data-agents-host]'))));
    const page = document.documentElement;
    Object.assign(out, { viewport: { width: innerWidth, height: innerHeight }, page: { scrollWidth: page.scrollWidth, clientWidth: page.clientWidth },
      ids: ids(), count: text(one('[data-agent-count="top"]')), chips: [] });
  }
  out.dark = matchMedia('(prefers-color-scheme: dark)').matches;
  out.surface = getComputedStyle(document.documentElement).getPropertyValue('--surface').trim();
  out.panels = all('[data-agent-panel]').length;
  out.scrollY = round(scrollY);
''')
    return page


def roster_of(count):
    """``count`` invented agents: the 30 of round 1, then the same again under new names and ids."""
    base, items = look.roster(), []
    for number in range(1, count + 1):
        agent = copy.deepcopy(base[(number - 1) % len(base)])
        if number > len(base):
            old, new = agent['id'], 'agt_%02d' % number
            agent.update(id=new, actor=new, name='%s %d' % (agent['name'], (number - 1) // len(base) + 1))
            agent['working_directory'] += '-%d' % number
            for credential in agent['credentials']:
                credential.update(id=credential['id'].replace(old[4:], new[4:], 1), agent=new, actor=new)
        items.append(agent)
    return items


def matrix():
    out = []
    for count in COUNTS:
        for width, height in SIZES:
            for theme in THEMES:
                for view in ('table', 'panel') if count else ('table',):
                    chosen = {'name': '%s-%d-%d-%s' % (view, count, width, theme), 'width': width, 'height': height, 'theme': theme, 'count': count}
                    chosen['shot'] = 'agents-%s.png' % chosen['name']
                    if view == 'panel':
                        chosen.update(open=look.OPENED, cell='col-state' if width <= 640 else 'col-seen')
                    out.append(chosen)
    return out


MATRIX = matrix()


@contextlib.contextmanager
def round_two(page, items=None):
    with mock.patch.object(look, 'PAGE', page):
        if items is None:
            yield
        else:
            with mock.patch.object(look, 'roster', lambda: items):
                yield


def pages():
    """[(scenario, page to measure, page to draw)] of the matrix. Built at once: look's globals are swapped meanwhile."""
    page, rosters, out = matrix_page(), dict((n, roster_of(n)) for n in COUNTS), []
    for chosen in MATRIX:
        with round_two(page, rosters[chosen['count']]):
            out.append((chosen, look.harness_page(chosen, measure=True), look.harness_page(chosen, measure=False)))
    return out


def run_browser(browser, chosen, page_text, shot=None):
    """As look.run_browser, for a page in hand and a colour scheme."""
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / 'agents597r2.html'
        page.write_text(page_text, encoding='utf-8')
        args = [browser, '--headless', '--no-sandbox', '--disable-gpu', '--allow-file-access-from-files', '--hide-scrollbars',
                '--force-device-scale-factor=1', '--lang=en-US', '--window-size=%d,%d' % (chosen['width'], chosen['height']),
                '--blink-settings=preferredColorScheme=%d' % (0 if chosen['theme'] == 'dark' else 1), '--virtual-time-budget=30000',
                '--user-data-dir=' + str(Path(tmp) / 'profile')]
        args += ['--screenshot=' + str(shot), page.as_uri()] if shot else ['--dump-dom', page.as_uri()]
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, env=dict(os.environ, TZ='UTC'))
    stderr = proc.stderr.decode('utf-8', 'replace')
    if shot:
        if not Path(str(shot)).is_file():
            raise AssertionError('no screenshot was written (rc %s): %s' % (proc.returncode, stderr[-600:]))
        if look.png_size(shot) != (chosen['width'], chosen['height']):
            raise AssertionError('%s is %dx%d' % ((Path(str(shot)).name,) + look.png_size(shot)))
        return None
    found = re.search(r'<title>(MEASURE.*?)</title>', proc.stdout.decode('utf-8', 'replace'), re.S)
    if not found:
        raise AssertionError('measurement did not run (rc %s): %s' % (proc.returncode, stderr[-600:]))
    return json.loads(html.unescape(found.group(1))[len('MEASURE'):])


def problems(chosen, data):
    """Everything one page of the matrix has wrong, as sentences."""
    if data['errors']:
        return ['the page failed: ' + e for e in data['errors']]
    count, dark = chosen['count'], chosen['theme'] == 'dark'
    wanted = [('viewport width', chosen['width'], data['viewport']['width']),
              ('colour scheme and surface', (dark, '#1a1920' if dark else '#ffffff'), (data['dark'], {'#fff': '#ffffff'}.get(data['surface'], data['surface']))),
              ('rows', count, len(set(data['ids']))),
              ('count line', '%d agents' % count, data['count']),
              ('reads of the agents list', 2 if count == 200 else 1, data['requests'].count('GET /v1/agents')),
              ('requests the stub does not know', [], data['unexpected']),
              ('the page scrolls sideways', False, data['page']['scrollWidth'] > data['page']['clientWidth']),
              ('chips on more than one line or outside their cell', [], [c for c in data['chips'] if c['lines'] != 1 or not c['inside']]),
              ('scroll of the page', 0, data['scrollY']),
              ('open panels', 1 if chosen.get('open') else 0, data['panels'])]
    if count and chosen['width'] <= 640:
        wanted.append(('the table is wider than its wrap', False, data['tableFits']['table'] > data['tableFits']['wrap'] + 1))
    if chosen.get('open'):
        panel = data['panel']
        wanted += [('the open agent', chosen['open'], panel['id']), ('panel top and width', (0, min(520, chosen['width'])), (panel['box']['top'], panel['box']['width'])),
                   ('the panel scrolls sideways', False, panel['fits']['scrollWidth'] > panel['fits']['clientWidth']),
                   ('the table was built again', True, data['sameTable'])]
    return ['%s: wanted %r, got %r' % (what, want, got) for what, want, got in wanted if want != got]


@unittest.skipUnless(look.find_browser(), 'no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)')
class RoundOnesScenarios(unittest.TestCase):
    """The four scenarios of test_agents_597_look.py, with its own checks, on the page that waits for the app."""
    maxDiff = None

    def check(self, name):
        chosen = look.scenario(name)
        with round_two(loaded_page()):
            data = look.run_browser(look.find_browser(), chosen)
        self.assertEqual([], look.problems(chosen, data))

    def test_thirty_agents_by_default_1280(self):
        self.check('default')

    def test_a_click_on_a_cell_opens_the_panel_and_the_table_stays_1280(self):
        self.check('selected')

    def test_filtered_1280(self):
        self.check('filtered')

    def test_a_click_on_a_cell_opens_the_panel_and_the_table_stays_375(self):
        self.check('selected-phone')


@unittest.skipUnless(look.find_browser(), 'no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)')
class TheCaptureMatrix(unittest.TestCase):
    def test_every_size_theme_and_roster(self):
        for chosen, measured, _ in pages():
            with self.subTest(page=chosen['name']):
                self.assertEqual([], problems(chosen, run_browser(look.find_browser(), chosen, measured)))


if __name__ == '__main__':
    unittest.main()
