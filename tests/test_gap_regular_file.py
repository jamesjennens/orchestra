"""Gap tests closing baseline mutation survivors in regular_file.py."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import regular_file  # noqa: E402


class RegularFileGapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_open_regular_raises_file_changed_error_on_device_or_inode_swap(self):
        path = self.base / 'item.json'
        path.write_text('{"ok": true}', encoding='utf-8')
        real_fstat = regular_file.os.fstat

        def swapped_dev(fd):
            info = list(real_fstat(fd))
            info[2] = info[2] + 1  # st_dev changed while st_ino stays identical
            return os.stat_result(info)

        with patch.object(regular_file.os, 'fstat', side_effect=swapped_dev):
            with self.assertRaises(ValueError) as caught_dev:
                regular_file.open_regular(path)
        self.assertIsInstance(caught_dev.exception, regular_file.FileChangedError)

        replacement = self.base / 'other.json'
        replacement.write_text('{"ok": false}', encoding='utf-8')
        real_lstat = regular_file.os.lstat

        def swapped_ino(target):
            before = real_lstat(target)
            os.replace(replacement, target)
            return before

        with patch.object(regular_file.os, 'lstat', side_effect=swapped_ino):
            with self.assertRaises(ValueError) as caught_ino:
                regular_file.open_regular(path)
        self.assertIsInstance(caught_ino.exception, regular_file.FileChangedError)

    def test_open_regular_refuses_reparse_points_on_both_initial_lstat_and_opened_fstat(self):
        path = self.base / 'item.json'
        path.write_text('content', encoding='utf-8')
        real_lstat = regular_file.os.lstat
        real_fstat = regular_file.os.fstat
        reparse_bit = 0x400

        class FakeStat:
            def __init__(self, base, attrs):
                self.st_mode = base.st_mode
                self.st_dev = base.st_dev
                self.st_ino = base.st_ino
                self.st_size = base.st_size
                self.st_file_attributes = attrs

        with patch.object(regular_file.stat, 'FILE_ATTRIBUTE_REPARSE_POINT', reparse_bit, create=True):
            with patch.object(regular_file.os, 'lstat', side_effect=lambda p: FakeStat(real_lstat(p), reparse_bit)), \
                    patch.object(regular_file.os, 'open') as mocked_open:
                with self.assertRaises(ValueError) as refused:
                    regular_file.open_regular(path)
                mocked_open.assert_not_called()
                self.assertNotIsInstance(refused.exception, regular_file.FileChangedError)

            closed = []
            real_close = regular_file.os.close

            def track_close(fd):
                closed.append(fd)
                return real_close(fd)

            with patch.object(regular_file.os, 'fstat', side_effect=lambda fd: FakeStat(real_fstat(fd), reparse_bit)), \
                    patch.object(regular_file.os, 'close', side_effect=track_close):
                with self.assertRaises(ValueError) as refused:
                    regular_file.open_regular(path)
            self.assertNotIsInstance(refused.exception, regular_file.FileChangedError)
            self.assertEqual(1, len(closed))


if __name__ == '__main__':
    unittest.main()
