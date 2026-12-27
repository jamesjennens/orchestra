"""One mutant for each property of tests/test_decision_text_ebjl.py, each in a disposable copy of the kit (kittrial-ebjl).

    python3 tests/decision_text_mutants.py --work-dir DIR [--jobs 4] [--only NAME ...]

DIR must be new. A mutant is judged killed only when its test runs and fails by assertion on the changed copy; the same
test must pass on an unchanged one. DIR is left to the caller to remove.
"""
import argparse
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
MODULE = 'test_decision_text_ebjl.'
WORDS, ENDPOINT, RESERVED, PAGE = 'decision_text.py', 'endpoint.py', 'reserved_comments.py', 'web/js/views/decision_text.js'
ASK = "        if after != before:\n            wanted.append("

#: name: (property, file, text, its replacement, the test that must fail)
MUTANTS = {
    'text-is-cut': ('P1', WORDS, 'item = dict(values, at=', 'item = dict({k: v[:200] for k, v in values.items()}, at=',
                    'VersionTests.test_every_version_is_there_uncut_with_its_time_newest_first'),
    'request-names-the-author': (
        'P2', WORDS, "    asked, more = requests(row)\n",
        "    asked, more = requests(row)\n    for item, request in zip(shown, asked):\n        item['author'] = request['asked_by']\n",
        'VersionTests.test_no_version_names_an_author_and_each_list_says_what_it_does_not_prove'),
    'written-without-a-change': ('P3', WORDS, ASK, ASK.replace('after != before', 'True'),
                                 'RequestTests.test_no_request_without_a_real_change'),
    'written-never': ('P3', WORDS, ASK, ASK.replace('after != before', 'False'),
                      'RequestTests.test_each_text_flag_that_changes_the_text_writes_one_request_before_the_change'),
    'written-for-help': ('P3', WORDS, 'if _asks_for_help(expanded) or (', 'if (',
                         'RequestTests.test_no_request_for_help_a_dry_run_or_a_refused_write'),
    'changed-without-its-request': (
        'P3', WORDS, "            raise Refusal(503, 'The request to change", "            continue\n            raise Refusal(503, 'The request to change",
        'RequestTests.test_a_request_that_cannot_be_written_leaves_the_text_as_it_was'),
    'form-is-an-ordinary-comment': ('P4', RESERVED, "    for view in (body, _reserved_prefix_view(body)):\n        if view.startswith('Kind: requirement-owner-'):",
                                    "    if is_text_change_request(body):\n        return None\n    for view in (body, _reserved_prefix_view(body)):\n"
                                    "        if view.startswith('Kind: requirement-owner-'):",
                                    'FormTests.test_a_raw_comment_of_the_form_is_refused_in_every_version'),
    'request-is-activity': ('P4', RESERVED, "return isinstance(text, str) and text.startswith('Kind: decision-text-change-')",
                            'return False', 'FormTests.test_a_request_answers_no_wait_and_is_nobodys_activity'),
    'request-answers-a-wait': ('P4', 'waits.py', "    'Kind: decision-text-change-v1',\n", '',
                               'FormTests.test_a_request_answers_no_wait_and_is_nobodys_activity'),
    'too-large-is-an-error': ('P5', WORDS, '        except field_history.TooLarge:\n            older = True',
                              '        except field_history.TooLarge:\n            raise',
                              'BoundTests.test_a_history_over_the_bound_is_shortened_and_says_so'),
    'shortened-in-silence': ('P5', WORDS, '        except field_history.TooLarge:\n            older = True',
                             '        except field_history.TooLarge:\n            older = False',
                             'BoundTests.test_a_history_over_the_bound_is_shortened_and_says_so'),
    'no-history-passes': ('P6', WORDS, "if ids and change['ends_versions']:", 'if False:',
                          'RequestTests.test_a_change_of_the_text_that_ends_the_versions_is_refused'),
    'the-flag-alone-passes': (
        'P6', WORDS, "if change['texts'] or change['stdin'] or change['ends_versions'] else None",
        "if change['texts'] or change['stdin'] else None",
        'RequestTests.test_a_flag_that_ends_the_versions_is_refused_without_a_change_of_the_text'),
    'the-type-of-the-same-call-is-missed': (
        'P6', WORDS, "issue_type=row.get('issue_type') if change['type'] is None else change['type'])", "issue_type=row.get('issue_type'))",
        'RequestTests.test_the_flag_is_refused_on_a_row_that_the_same_call_makes_a_decision'),
    'create-without-versions-passes': ('P6', WORDS, "        _refuse_new_decision(run, args, attachments)\n", "        pass\n",
                                       'RequestTests.test_a_new_decision_without_versions_is_refused'),
    'an-inherited-label-is-missed': ('P6', WORDS, "new['labels'] += _parent_labels(", "_ = _parent_labels(",
                                     'RequestTests.test_a_new_decision_without_versions_is_refused'),
    'only-the-word-decision': ('P7', WORDS, "return 'decision' if isinstance(value, str) and value.lower() in ('dec', 'adr') else value",
                               'return value', 'RequestTests.test_a_decision_is_known_by_every_name_before_and_after_the_write'),
    'only-before-the-write': ('P7', WORDS, 'return is_decision(row) or is_decision(after)', 'return is_decision(row)',
                              'RequestTests.test_a_decision_is_known_by_every_name_before_and_after_the_write'),
    'page-cuts-the-text': ('P1', PAGE, "h('pre', { class: 'small' }, version[key])", "h('pre', { class: 'small' }, version[key].slice(0, 200))",
                          'PageTests.test_the_texts_are_whole_and_are_text'),
}


def run(copy, test):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(copy), str(copy / 'tests')]), PYTHONDONTWRITEBYTECODE='1')
    done = subprocess.run([sys.executable, '-m', 'unittest', MODULE + test], cwd=copy, env=env, capture_output=True, text=True,
                          timeout=600)
    last = (done.stderr.strip().splitlines() or [''])[-1]
    return done.returncode, last


def judge(work, name):
    prop, file, old, new, test = MUTANTS[name]
    copy = work / name
    shutil.copytree(KIT, copy, ignore=shutil.ignore_patterns('.git', '.runtime', '__pycache__'), copy_function=os.link)
    text = (copy / file).read_text(encoding='utf-8')
    if text.count(old) != 1:
        return name, prop, 'NOT APPLIED (%d places)' % text.count(old)
    clean = run(copy, test)
    if clean[0] or 'skipped' in clean[1]:
        return name, prop, 'NOT JUDGED: the test does not pass on the unchanged copy: ' + clean[1]
    (copy / file).unlink()                         # a hard link: the kit's own file keeps its bytes
    (copy / file).write_text(text.replace(old, new), encoding='utf-8')
    code, last = run(copy, test)
    killed = code and 'failures=' in last and 'errors=' not in last
    return name, prop, ('killed: ' if killed else 'SURVIVED: ') + last


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--jobs', type=int, default=4)
    parser.add_argument('--only', nargs='*', choices=sorted(MUTANTS))
    options = parser.parse_args()
    options.work_dir.mkdir()
    names = options.only or list(MUTANTS)
    with ThreadPoolExecutor(options.jobs) as pool:
        results = list(pool.map(lambda name: judge(options.work_dir, name), names))
    for name, prop, said in results:
        print('%s %-28s %s' % (prop, name, said))
    return 0 if all(said.startswith('killed') for _name, _prop, said in results) else 1


if __name__ == '__main__':
    sys.exit(main())
