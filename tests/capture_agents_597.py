#!/usr/bin/env python3
"""Write the four screenshots of the Agents page with 30 agents (kittrial-5bb.597 slice 1) into a folder.

    python3 tests/capture_agents_597.py OUTPUT_FOLDER

The page, the roster and the checks are those of tests/test_agents_597_look.py. Each scenario is measured first and then
drawn; a picture is written even when a check fails, so it can be looked at. The browser is found as the look tests find
it: ORCHESTRA_WEB_TEST_BROWSER, else chromium/chrome on PATH.

Exit code: 0 every check held and every picture was written; 1 one did not; 2 wrong arguments or no browser.
"""
import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_agents_597_look as look  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description='Write the four screenshots of the Agents page with 30 agents.')
    parser.add_argument('folder', help='where the PNG files go; made when it is not there')
    folder = parser.parse_args(argv).folder
    browser = look.find_browser()
    if not browser:
        sys.stderr.write('capture_agents_597: no headless Chromium was found, so no screenshot was written. Install chromium or '
                         'chrome-headless-shell, or set ORCHESTRA_WEB_TEST_BROWSER to its full path.\n')
        return 2
    failed = False
    for chosen in look.SCENARIOS:
        try:
            data = look.run_browser(browser, chosen)
            wrong, notes = look.problems(chosen, data), look.remarks(chosen, data)
        except (AssertionError, OSError, subprocess.SubprocessError) as error:
            wrong, notes = ['could not be measured: %s' % error], []
        try:
            print('wrote %s' % look.capture(browser, chosen, folder))
        except (AssertionError, OSError, subprocess.SubprocessError) as error:
            wrong.append('could not be drawn: %s' % error)
        for line in wrong:
            print('  FAILED %s: %s' % (chosen['name'], line))
        for line in notes:
            print('  note %s: %s' % (chosen['name'], line))
        failed = failed or bool(wrong)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
