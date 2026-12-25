"""kittrial-5bb.692: a release fixture archive must not depend on the clock it was built at.

`tar_bytes` (tests/test_office_release.py) used `tarfile.open(mode='w:gz')`, which stamps the
current time into the gzip header. InstallCheckTests.test_verify_says_which_bd_the_release_carries_
and_that_it_starts built the failing bd archive twice, once to write vendor/bd.tar.gz and once to
hash it for the versions.json pin. When the two builds straddled a second boundary, the pin did not
match the file, verify refused with 'bd archive differs from versions.json pin' before the bd-start
check, and the test failed (CI 48556151342).

- TarBytesClockTests: two builds with the clock stepped 1 s between them give the same bytes
  (kills the mutant that puts the gzip header time back).
- OneArchiveForFileAndPinTests: the verify test still passes when every `tar_bytes` call it makes
  is stamped with a clock that steps 1 s per call, so it writes and pins the same bytes
  (kills the mutant that builds the failing archive twice again).
"""
import itertools
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_office_release as office  # noqa: E402

LINUX = sys.platform.startswith('linux')
START = 1_700_000_000.0                         # any fixed instant; only the 1 s step matters


class TarBytesClockTests(unittest.TestCase):
    def test_two_builds_a_second_apart_are_the_same_bytes(self):
        now = [START + 0.5]
        with mock.patch('time.time', lambda: now[0]):
            first = office.tar_bytes('bd', b'#!/bin/sh\nexit 1\n', mode=0o755)
            now[0] += 1.0                       # the second build falls in the next second
            second = office.tar_bytes('bd', b'#!/bin/sh\nexit 1\n', mode=0o755)
        self.assertEqual(first, second)
        self.assertEqual(office.sha(first), office.sha(second))


def stamped(data, when):
    """``data`` (a gzip stream) with its header MTIME set to ``when``, as a clock-reading gzip writer would."""
    assert data[:3] == b'\x1f\x8b\x08' and not data[3] & 0x02          # no header CRC to keep in step
    return data[:4] + int(when).to_bytes(4, 'little') + data[8:]


@unittest.skipUnless(LINUX, 'Linux release install only')
class OneArchiveForFileAndPinTests(unittest.TestCase):
    TEST = 'test_verify_says_which_bd_the_release_carries_and_that_it_starts'

    def test_the_verify_test_writes_and_pins_the_same_bytes_across_a_clock_step(self):
        import test_bundled_binaries as bundled
        real = bundled.tar_bytes
        clock = itertools.count(int(START))      # steps 1 s at every build
        calls = []

        def clocked_tar_bytes(*args, **kwargs):
            calls.append(args[0])
            return stamped(real(*args, **kwargs), next(clock))

        result = unittest.TestResult()
        with mock.patch.object(bundled, 'tar_bytes', clocked_tar_bytes):
            bundled.InstallCheckTests(self.TEST).run(result)
        self.assertEqual((result.testsRun, result.skipped), (1, []))
        self.assertTrue(calls, 'the verify test no longer builds through tar_bytes')
        self.assertEqual([text for _, text in result.failures + result.errors], [])


if __name__ == '__main__':
    unittest.main()
