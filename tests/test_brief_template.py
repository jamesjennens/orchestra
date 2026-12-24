"""templates/BRIEF.md: the coordinator brief template v2 (kittrial-5bb.749, slice S4).

The template's example brief-v2 block must pass the lint's own parser (tools/stage_lint.py parse_brief), and the
template must carry the fixed lines the plan and the build brief name: the canonical undefined-term line, the re-post
line (triage row 2026-12-15T15:21Z), the class-sweep line (row 2026-12-20T14:31:50Z), and agy's N3 sentences on
`kind` and `binding-inputs`. README.md links it.
"""
import importlib.util
import re
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
TOOL_PATH = KIT / 'tools' / 'stage_lint.py'
TEMPLATE = KIT / 'templates' / 'BRIEF.md'
README = KIT / 'README.md'

CANONICAL = 'Undefined term rule: if a term is unclear to you, write it as a QUESTION'
REPOST = 'Read the record before you re-post after an unclear result.'
SWEEP = 'Sweep the class of each property, not only the cases named.'
N3_KIND = ('Every plan review, first or delta, is `kind: review`; `kind: delta-review` is only for a code delta review '
           'after a REQUEST CHANGES, and it carries `property:` lines.')
N3_INPUTS = ('`binding-inputs` names staged regular files in the stage folder, never an in-bundle repo path or a bare '
             'folder name.')


def _tool():
    if not TOOL_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location('stage_lint', TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL = _tool()


class TemplateTests(unittest.TestCase):

    def setUp(self):
        self.assertIsNotNone(TOOL, 'tools/stage_lint.py missing')
        self.assertTrue(TEMPLATE.is_file(), 'templates/BRIEF.md missing')
        self.text = TEMPLATE.read_text(encoding='utf-8')

    def test_its_example_block_passes_parse_brief_with_no_findings(self):
        self.assertTrue(hasattr(TOOL, 'parse_brief'), 'P11: stage_lint.parse_brief missing')
        fields, findings = TOOL.parse_brief(self.text)
        self.assertEqual(findings, [], 'P11: the template\'s own block must pass')
        self.assertEqual(len(re.findall(r'(?m)^(?:```|~~~)brief-v2\s*$', self.text)), 1, 'exactly one block')
        self.assertIn(fields.get('kind'), ('plan', 'build', 'review', 'delta-review', 'answer'))

    def test_it_holds_the_canonical_undefined_term_line(self):
        lines = [line.replace('**', '').strip() for line in self.text.splitlines()]
        self.assertTrue([line for line in lines if line.startswith(CANONICAL)], 'the canonical line is missing')

    def test_it_holds_the_two_fixed_lines(self):
        self.assertIn(REPOST, self.text, 'row 8 (2026-12-15T15:21Z): the re-post line')
        self.assertIn(SWEEP, self.text, 'row 10 (2026-12-20T14:31:50Z): the class-sweep line')

    def test_it_holds_both_n3_sentences(self):
        flat = ' '.join(self.text.split())
        self.assertIn(N3_KIND, flat, 'N3 (1): plan reviews are kind: review')
        self.assertIn(N3_INPUTS, flat, 'N3 (2): binding-inputs names staged regular files')

    def test_every_field_the_lint_knows_is_documented(self):
        self.assertTrue(hasattr(TOOL, 'KNOWN_KEYS'), 'stage_lint.KNOWN_KEYS missing')
        for key in TOOL.KNOWN_KEYS:
            with self.subTest(key=key):
                self.assertIn('`%s`' % key, self.text)

    def test_readme_links_it(self):
        self.assertIn('(templates/BRIEF.md)', README.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
