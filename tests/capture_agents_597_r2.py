#!/usr/bin/env python3
"""Write the pictures the .597 brief asks for into a folder: 1280, 1440 and 390 px, light and dark, the table and the
open panel, with 0, 5 and 200 invented agents (30 pictures; with 0 agents there is no panel to open).

    ORCHESTRA_WEB_TEST_BROWSER=/path/to/chrome-headless-shell python3 tests/capture_agents_597_r2.py OUTPUT_FOLDER

The pages and the checks are those of tests/test_agents_597_r2_look.py. Each page is measured, then drawn; a picture is
written even when a check fails. Exit code: 0 all held; 1 one did not; 2 wrong arguments or no browser.
"""
import argparse
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_agents_597_r2_look as r2  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description='Write the pictures of the Agents page.')
    parser.add_argument('folder', help='where the PNG files go; made when it is not there')
    folder = Path(parser.parse_args(argv).folder).resolve()
    browser = r2.look.find_browser()
    if not browser:
        sys.stderr.write('capture_agents_597_r2: no headless Chromium was found: set ORCHESTRA_WEB_TEST_BROWSER.\n')
        return 2
    folder.mkdir(parents=True, exist_ok=True)

    def one(entry):
        chosen, measured, drawn = entry
        target = folder / chosen['shot']
        if target.exists():
            target.unlink()                                             # an earlier picture never stands in for this one
        wrong = []
        for step in (lambda: wrong.extend(r2.problems(chosen, r2.run_browser(browser, chosen, measured))),
                     lambda: r2.run_browser(browser, chosen, drawn, shot=target)):
            try:
                step()
            except (AssertionError, OSError, subprocess.SubprocessError) as error:
                wrong.append(str(error))
        return target, wrong

    failed = False
    with ThreadPoolExecutor(4) as pool:
        for target, wrong in pool.map(one, r2.pages()):
            print('%s %s' % ('FAILED' if wrong else 'ok', target.name) + ''.join('\n  ' + w for w in wrong))
            failed = failed or bool(wrong)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
