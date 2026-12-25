"""kittrial-5bb.692: a release fixture archive must not depend on the clock it was built at.

`tar_bytes` (tests/test_office_release.py) used `tarfile.open(mode='w:gz')`, which stamps the
current time into the gzip header. InstallCheckTests.test_verify_says_which_bd_the_release_carries_
and_that_it_starts built the failing bd archive twice, once to write vendor/bd.tar.gz and once to
hash it for the versions.json pin. When the two builds straddled a second boundary, the pin did not
match the file, verify refused with 'bd archive differs from versions.json pin' before the bd-start
check, and the test failed (CI 48556151342).

- TarBytesClockTests: two builds with the clock stepped 1 s between them give the same bytes
  (kills the mutant that puts the gzip header time back), and the gzip header has no optional field,
  whatever buffer it is written to (A-K692-03).
- ClockedBuildsTests: the recorder the next test uses sees a build's name and content whether they are
  passed by position or by keyword (A-K692-02).
- OneArchiveForFileAndPinTests: the verify test still passes when every `tar_bytes` call it makes
  is stamped with a clock that steps 1 s per call, so it writes and pins the same bytes
  (kills the mutant that builds the failing archive twice again), and the failing archive is built
  exactly once through the stamped `tar_bytes`. `gzip.GzipFile` is stamped as well, so two builds
  through any other reference to `tar_bytes` (one bound at import, or a second copy of the module)
  differ too, even beside a build through the stamped one (A-K692-01).
"""
import gzip
import io
import itertools
import sys
import types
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

    def test_the_gzip_header_has_no_optional_field_even_when_the_buffer_has_a_name(self):
        """GzipFile writes the file object's ``.name`` into the header (FNAME) unless it is given a filename."""
        class NamedBytesIO(io.BytesIO):
            name = 'elsewhere.tar'

        plain = office.tar_bytes('bd', b'#!/bin/sh\nexit 1\n', mode=0o755)
        with mock.patch.object(office, 'io', types.SimpleNamespace(BytesIO=NamedBytesIO)):
            named = office.tar_bytes('bd', b'#!/bin/sh\nexit 1\n', mode=0o755)
        self.assertEqual((plain[3], named[3]), (0, 0), 'the gzip FLG byte')
        self.assertEqual(plain, named)


def stamped(data, when):
    """``data`` (a gzip stream) with its header MTIME set to ``when``, as a clock-reading gzip writer would."""
    assert data[:3] == b'\x1f\x8b\x08' and not data[3] & 0x02          # no header CRC to keep in step
    return data[:4] + int(when).to_bytes(4, 'little') + data[8:]


class ClockedBuilds:
    """Stands in for ``tar_bytes``: every build's header time is 1 s after the last one's, and is recorded."""

    def __init__(self, real):
        self.real = real
        self.clock = itertools.count(int(START))
        self.builds = []                         # (name, content) of each build, in order

    def __call__(self, name, content, *args, **kwargs):
        self.builds.append((name, content))
        return stamped(self.real(name, content, *args, **kwargs), next(self.clock))


class ClockedBuildsTests(unittest.TestCase):
    def test_a_build_is_recorded_by_position_and_by_keyword(self):
        clocked = ClockedBuilds(office.tar_bytes)
        first = clocked('bd', b'one', 0o755)
        second = clocked(mode=0o755, content=b'one', name='bd')
        self.assertEqual(clocked.builds, [('bd', b'one'), ('bd', b'one')])
        times = [int.from_bytes(data[4:8], 'little') for data in (first, second)]
        self.assertEqual(times, [int(START), int(START) + 1])
        self.assertEqual(first[8:], second[8:])


@unittest.skipUnless(LINUX, 'Linux release install only')
class OneArchiveForFileAndPinTests(unittest.TestCase):
    TEST = 'test_verify_says_which_bd_the_release_carries_and_that_it_starts'

    def test_the_verify_test_writes_and_pins_the_same_bytes_across_a_clock_step(self):
        import test_bundled_binaries as bundled
        clocked = ClockedBuilds(office.tar_bytes)
        gzip_file, clock = gzip.GzipFile, itertools.count(int(START) + 1000)

        def clocked_gzip_file(*args, **kwargs):  # what a reference that neither tar_bytes patch reaches writes with
            return gzip_file(*args, **dict(kwargs, mtime=next(clock)))

        result = unittest.TestResult()
        with mock.patch.object(bundled, 'tar_bytes', clocked), mock.patch.object(office, 'tar_bytes', clocked), \
                mock.patch.object(gzip, 'GzipFile', clocked_gzip_file):
            bundled.InstallCheckTests(self.TEST).run(result)
        self.assertEqual((result.testsRun, result.skipped), (1, []))
        self.assertEqual([text for _, text in result.failures + result.errors], [])
        self.assertEqual((result.expectedFailures, result.unexpectedSuccesses), ([], []))
        # A single build through a reference that neither tar_bytes patch reaches is not recorded, and fails here.
        failing = [name for name, content in clocked.builds if content == bundled.InstallCheckTests.FAILS]
        self.assertEqual(failing, ['bd'], 'the verify test must build the failing archive once, through tar_bytes')


if __name__ == '__main__':
    unittest.main()
