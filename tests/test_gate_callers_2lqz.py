"""Every caller of the three writers that judge an acceptance passes the project's gate (kittrial-2lqz slice S4).

``lifecycle.apply_native``, ``review_workflow.execute`` and ``work.execute`` take ``ci_gate`` as an optional
argument, so that callers from before it exist unchanged. A production caller that forgets it would record
acceptances as if the gate were off. This reads the source of every program and library outside ``tests/``,
resolves what each called name is bound to, and fails on a call without the argument. The in-process backend
calls none of the three; tests/test_run_evidence_inprocess_2lqz.py covers it.
"""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {('lifecycle', 'apply_native'), ('review_workflow', 'execute'), ('work', 'execute')}
#: The calls there are today, by target. A resolver that finds fewer has a fault of its own.
KNOWN = {('lifecycle', 'apply_native'): 3, ('review_workflow', 'execute'): 7, ('work', 'execute'): 3}
#: The calls that may leave the gate out, with the condition each stands under. The first carries the actions
#: ``work`` and ``handoff``, which judge nothing; the second an ``attest``, which no gate judges; the third is a
#: demonstration on rows in memory. tests/test_review_ci_gate.py pins the last two as reviewed exemptions.
EXCEPTIONS = {('tools/strict_canonical_endpoint.py', 'dispatch', ('work', 'execute')): "action in ('work', 'handoff')",
              ('admin.py', '_main', ('review_workflow', 'execute')): "args.command == 'attest-delivery'",
              ('tools/demonstrate_review_targeting.py', 'send', ('review_workflow', 'execute')): None}


def files():
    """Every Python file of the kit but the tests, whatever folder it is in."""
    return sorted(path for path in ROOT.rglob('*.py')
                  if not {'tests', '.git', '__pycache__', 'node_modules'} & set(path.relative_to(ROOT).parts[:-1]))


class Finder(ast.NodeVisitor):
    """Calls of a target in one module, by binding: a function of the same name elsewhere is another function."""

    def __init__(self, tree):
        self.found = []                             # (function name, target, call, enclosing function, if-tests above)
        self.scopes, self.functions, self.tests = [self.bindings(tree)], [tree], []
        self.visit(tree)

    @staticmethod
    def own(scope):
        """The nodes of one scope; those of a function inside it are that function's."""
        waiting = list(ast.iter_child_nodes(scope))
        while waiting:
            node = waiting.pop()
            yield node
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                waiting.extend(ast.iter_child_nodes(node))

    def bindings(self, scope):
        names = {}
        for node in self.own(scope):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names[alias.asname or alias.name.partition('.')[0]] = (alias.name,)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    names[alias.asname or alias.name] = (node.module, alias.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names[node.name] = None             # the module's own
        return names

    def bound(self, node):
        if isinstance(node, ast.Name):
            return next((scope[node.id] for scope in reversed(self.scopes) if node.id in scope), None)
        if isinstance(node, ast.Attribute):
            owner = self.bound(node.value)
            return owner + (node.attr,) if owner else None
        return None

    def visit_FunctionDef(self, node):
        self.scopes.append(self.bindings(node)); self.functions.append(node)
        self.generic_visit(node)
        self.scopes.pop(); self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_If(self, node):
        self.visit(node.test)
        self.tests.append(ast.unparse(node.test))
        for each in node.body:
            self.visit(each)
        self.tests.pop()
        for each in node.orelse:
            self.visit(each)

    def visit_Call(self, node):
        target = self.bound(node.func)
        if target in TARGETS:
            function = self.functions[-1]
            self.found.append((getattr(function, 'name', '<module>'), target, node, function, tuple(self.tests)))
        self.generic_visit(node)


def passes(call, function, name):
    """Whether ``call`` is given ``name``: as a keyword, or in a ``**options`` this function puts it in."""
    if any(keyword.arg == name for keyword in call.keywords):
        return True
    spread = {keyword.value.id for keyword in call.keywords if keyword.arg is None and isinstance(keyword.value, ast.Name)}
    # The nearest assignment of the dict before the call starts it anew, so an earlier branch does not count.
    begins = max([node.lineno for node in ast.walk(function) if isinstance(node, ast.Assign) and node.lineno < call.lineno
                  and any(isinstance(each, ast.Name) and each.id in spread for each in node.targets)] or [0])
    return any(isinstance(node, ast.Assign) and begins <= node.lineno < call.lineno and any(
        isinstance(each, ast.Subscript) and isinstance(each.value, ast.Name) and each.value.id in spread
        and isinstance(each.slice, ast.Constant) and each.slice.value == name for each in node.targets)
        for node in ast.walk(function))


def judge(sources):
    """``(counts by target, places without an argument, exceptions met)`` for ``{file name: source}``."""
    counts, missing, exceptions = {}, [], []
    for name, source in sources.items():
        for function, target, call, node, tests in Finder(ast.parse(source)).found:
            counts[target] = counts.get(target, 0) + 1
            wanted = ['ci_gate', 'review_writes'] if target[1] == 'apply_native' else ['ci_gate']
            absent = [each for each in wanted if not passes(call, node, each)]
            site = (name, function, target)
            if absent and site in EXCEPTIONS and (EXCEPTIONS[site] is None or EXCEPTIONS[site] in tests):
                exceptions.append(site)
            elif absent:
                missing.append('%s:%d %s %s' % (name, call.lineno, '.'.join(target), ', '.join(absent)))
    return counts, missing, exceptions


class Callers(unittest.TestCase):
    def test_every_caller_passes_the_gate(self):
        sources = {path.relative_to(ROOT).as_posix(): path.read_text(encoding='utf-8') for path in files()}
        for name in ('endpoint.py', 'work.py', 'web_lifecycle.py', 'admin.py', 'tools/strict_canonical_endpoint.py'):
            self.assertIn(name, sources)
        counts, missing, exceptions = judge(sources)
        self.assertEqual(missing, [])
        self.assertEqual(sorted(exceptions), sorted(EXCEPTIONS), 'each named exception matches exactly one call')
        for target, count in KNOWN.items():
            self.assertGreaterEqual(counts.get(target, 0), count, target)

    def test_the_guard_bites(self):
        """Each way to reach a target is seen; the same name of another module is not."""
        for source, found in (
                ('from lifecycle import apply_native\napply_native(p, a, r, review_writes=1)', 1),
                ('from lifecycle import apply_native\napply_native(p, a, r, ci_gate=1)', 1),
                ('def f():\n    import lifecycle as l\n    l.apply_native(p, a, r)', 1),
                ('def f():\n    from review_workflow import execute as review\n    def g():\n        return review(p)', 1),
                ('import work\nwork.execute(p)', 1),
                ('from work import execute\ndef f():\n    o = {}\n    o["ci_gate"] = 1\n    o = {}\n    execute(p, **o)', 1),
                ('from work import execute\ndef f():\n    o = {}\n    o["ci_gate"] = 1\n    execute(p, **o)', 0),
                ('from lifecycle import apply_native\napply_native(p, ci_gate=1, review_writes=2)', 0),
                ('from coordination import apply_native\napply_native(p)', 0),
                ('from lifecycle import apply_native\ndef f():\n    from coordination import apply_native\n    apply_native(p)', 0)):
            with self.subTest(source=source):
                self.assertEqual(len(judge({'x.py': source})[1]), found)


if __name__ == '__main__':
    unittest.main()
