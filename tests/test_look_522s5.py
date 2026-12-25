"""kittrial-5bb.522 slice 5: the layout of the Programs rail entry, My work's filter control and its Showing line.

[guard] LookMeasured is a layout check, not a fail-first test: like tests/test_site_look_523.py it measures a static page
over the repo's own app.css in a real headless Chromium (ORCHESTRA_WEB_TEST_BROWSER, else the usual names on PATH), at
1280 and 375 px, and the slice changes no CSS. It SKIPS where there is no browser, and a skip is not a pass.
MarkupPin keeps that static page honest, and runs everywhere: its markup must be what web/js emits
(tests/web_my_work_filter_522s5.mjs, section `markup`).
"""
import html
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from test_my_work_filter_522s5 import observations  # noqa: E402
from test_site_look_523 import CSS, find_browser  # noqa: E402

LONG = 'Customer portal and warehouse migration programme 2027'
OFFERED = (
    '<div class="stack" data-work-filter=""><div class="filters">'
    '<button aria-pressed="false" data-action="only-project" type="button">Only ' + LONG + '</button>'
    '<button class="link" aria-controls="work-project-filter" aria-expanded="false" data-action="choose-project" type="button">Other project…</button>'
    '<select hidden aria-label="Filter by project" data-work-filter="project" id="work-project-filter">'
    '<option value="all" selected>All projects</option><option value="alpha">' + LONG + '</option>'
    '<option value="beta">Beta</option></select></div></div>')
FILTERED = (
    '<div class="stack" data-work-filter=""><div class="filters">'
    '<button aria-pressed="true" data-action="only-project" type="button">Only ' + LONG + '</button>'
    '<select aria-label="Filter by project" data-work-filter="project" id="work-project-filter">'
    '<option value="all">All projects</option><option value="alpha" selected>' + LONG + '</option>'
    '<option value="beta">Beta</option></select></div>'
    '<p class="small" data-showing="">Showing: tasks in ' + LONG + ' · other panels: all projects · '
    '<button class="link" data-action="change-filters" type="button">change</button> · '
    '<button class="link" data-action="show-all" type="button">show all projects</button></p></div>')
RAIL = ('<div class="rail-section"><a class="nav-link" href="#/programs"><span>Programs</span>'
        '<span class="nav-count">2</span></a></div>')


def markup(node):
    """The harness's canonical form ([tag, attributes, properties, events, children]) as HTML."""
    if isinstance(node, str):
        return html.escape(node, quote=False)
    tag, attributes, props, _events, children = node
    bits = ['class="%s"' % props['className']] if props.get('className') else []
    bits += ['hidden'] if props.get('hidden') else []
    if tag == 'OPTION':
        bits.append('value="%s"' % props['value'])
        bits += ['selected'] if props.get('selected') else []
    bits += ['%s="%s"' % (key, html.escape(value)) for key, value in attributes.items()]
    return '<%s>%s</%s>' % (' '.join([tag.lower()] + bits), ''.join(markup(c) for c in children), tag.lower())


def harness_page():
    return f'''<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="{CSS.as_uri()}"></head><body>
<div class="shell"><nav class="rail">{RAIL}</nav><div class="content"><main class="main"><div class="stack">
<header class="page-head"><div class="ph-title"><h1>My work</h1><p class="lede">Everything waiting on you.</p></div></header>
<section id="offered">{OFFERED}</section><section id="filtered">{FILTERED.replace('work-project-filter', 'work-project-filter-2')}</section>
</div></main></div></div><script>
const out = {{ pageScroll: document.documentElement.scrollWidth - document.documentElement.clientWidth, boxes: [], showing: null, rail: null }};
const head = document.querySelector('.page-head').getBoundingClientRect();
document.querySelectorAll('#offered button, #filtered button, #filtered select, [data-showing]').forEach((e) => {{
  const r = e.getBoundingClientRect();
  out.boxes.push({{ what: e.tagName + ' ' + e.textContent.slice(0, 30), pastHead: r.right - head.right, beforeHead: head.left - r.left, width: r.width, clipped: e.scrollWidth - e.clientWidth, tag: e.tagName }});
}});
const line = document.querySelector('[data-showing]');
out.showing = {{ over: line.scrollWidth - line.clientWidth, cut: line.scrollHeight - line.clientHeight }};
document.title = 'MEASURE' + JSON.stringify(out);
</script></body></html>'''


class MarkupPin(unittest.TestCase):
    maxDiff = None

    def test_static_markup_is_what_the_code_emits(self):
        seen = observations(self).get('markup') or {}
        for name, want in (('offered', OFFERED), ('filtered', FILTERED), ('rail', RAIL)):
            self.assertIsNotNone(seen.get(name), name)
            self.assertEqual(want, markup(seen[name]), name)


@unittest.skipUnless(find_browser(), 'no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)')
class LookMeasured(unittest.TestCase):
    """[guard] Nothing overflows, the control stays inside the page head's width, and the Showing line wraps unclipped."""

    def check(self, width, height):
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / 'harness.html'
            page.write_text(harness_page(), encoding='utf-8')
            proc = subprocess.run([find_browser(), '--headless', '--no-sandbox', '--disable-gpu', f'--window-size={width},{height}',
                                   '--virtual-time-budget=1500', '--dump-dom', page.as_uri()], capture_output=True, text=True, timeout=120)
        self.assertEqual(0, proc.returncode, proc.stderr)
        found = re.search(r'<title>(MEASURE.*?)</title>', proc.stdout, re.S)
        self.assertIsNotNone(found, 'measurement script did not run: ' + proc.stdout[:400])
        data = json.loads(html.unescape(found.group(1))[len('MEASURE'):])
        self.assertLessEqual(data['pageScroll'], 0.5)
        self.assertEqual(7, len(data['boxes']))
        for box in data['boxes']:
            self.assertGreater(box['width'], 0, box)
            self.assertLessEqual(round(box['pastHead'], 1), 0.5, box)
            self.assertLessEqual(round(box['beforeHead'], 1), 0.5, box)
            if box['tag'] == 'BUTTON':
                self.assertLessEqual(box['clipped'], 1, box)
        self.assertLessEqual(data['showing']['over'], 1)
        self.assertLessEqual(data['showing']['cut'], 1)

    def test_1280(self):
        self.check(1280, 800)

    def test_375(self):
        self.check(375, 812)


if __name__ == '__main__':
    unittest.main()
