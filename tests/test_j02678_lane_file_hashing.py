"""jjbp-j02.678 PLAN-678-r7 sections 4.3 and 4.6: the bounded read of one candidate.

Fixtures are under this build's scratch. Caps and deadlines are injected through the request
(tighten-only, as the plan says). Blocking and growing reads are injected with os.read, because a
regular file cannot block; a FIFO is refused as not-regular and is tested separately.
"""
import errno
import hashlib
import json
import os
import stat
import time
import unittest
from unittest import mock

from tests.test_j02678_lane_file_core import RootsFixture, ME, ME_UID, mkdir_mode, sha

MIB = 1024 * 1024
GIB = 1024 * MIB


def candidate_read(fd):
    """True for a read of a candidate file, False for the roots.json read (which the tests never inject)."""
    return not os.readlink("/proc/self/fd/%d" % fd).endswith("roots.json")


def identity_of(path):
    st = os.stat(path, follow_symlinks=False)
    return {"dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


class Bounded(RootsFixture):
    def setUp(self):
        super().setUp()
        self.job = mkdir_mode(self.work / "job")
        self.data = self.write_roots()

    def scan(self, files=(), prior=(), account_bytes=2 * GIB, file_cap_bytes=None, file_cap_s=None,
             account_deadline_s=None, deferred=None):
        body = {"verb": "run", "roots_sha256": sha(self.data),
                "scan": [{"root": self._components(self.job), "expect": [], "prior": list(prior)}],
                "account_bytes": account_bytes}
        if file_cap_bytes is not None:
            body["file_cap_bytes"] = file_cap_bytes
        if file_cap_s is not None:
            body["file_cap_s"] = file_cap_s
        if account_deadline_s is not None:
            body["account_deadline_s"] = account_deadline_s
        reply = self.run_helper(json.dumps(body).encode())
        self.assertEqual(reply.get("status"), "ok", reply)
        return {f["name"]: f for f in reply["roots"][0]["files"]}

    def put(self, name, data):
        path = self.job / name
        path.write_bytes(data)
        os.chmod(path, 0o644)
        return path


class HashingWithinTheShare(Bounded):
    """4.3 steps 2-7: identity, the cap, the reservation and the digest."""

    def test_a_regular_file_within_the_share_is_hashed_and_the_digest_is_its_bytes(self):
        self.put("a.txt", b"hello\n")
        files = self.scan()
        self.assertEqual(files["a.txt"]["status"], "digest")
        self.assertEqual(files["a.txt"]["sha256"], hashlib.sha256(b"hello\n").hexdigest())

    def test_a_file_over_the_cap_is_oversize_at_open_with_nothing_charged(self):
        self.put("big.bin", b"x" * 100)
        files = self.scan(file_cap_bytes=10, account_bytes=1000)
        self.assertEqual(files["big.bin"]["status"], "oversize")
        self.assertEqual(files["big.bin"].get("charged", 0), 0)

    def test_an_exact_cap_file_completes_when_the_share_is_at_least_cap_plus_one(self):
        data = b"y" * 64
        self.put("exact.bin", data)
        files = self.scan(file_cap_bytes=64, account_bytes=65)
        self.assertEqual(files["exact.bin"]["status"], "digest")

    def test_an_exact_cap_file_with_a_share_of_exactly_the_cap_is_budget_not_oversize(self):
        self.put("exact.bin", b"y" * 64)
        files = self.scan(file_cap_bytes=64, account_bytes=64)
        self.assertEqual(files["exact.bin"]["status"], "budget")

    def test_an_empty_file_needs_one_byte_of_share_for_the_probe(self):
        self.put("empty.txt", b"")
        self.assertEqual(self.scan(account_bytes=1)["empty.txt"]["status"], "digest")
        self.assertEqual(self.scan(account_bytes=0)["empty.txt"]["status"], "budget")

    def test_a_share_smaller_than_the_file_is_budget_and_deferred_not_an_error(self):
        self.put("f.bin", b"z" * 50)
        files = self.scan(file_cap_bytes=1000, account_bytes=20)
        self.assertEqual(files["f.bin"]["status"], "budget")

    def test_a_file_that_grows_past_the_cap_during_the_read_is_oversize_at_the_probe(self):
        path = self.put("grow.bin", b"a" * 8)
        real_read = os.read
        state = {"calls": 0}

        def growing_read(fd, n):
            if candidate_read(fd):
                state["calls"] += 1
            if state["calls"] == 1 and candidate_read(fd):
                with open(path, "ab") as handle:
                    handle.write(b"b" * 16)
            return real_read(fd, n)

        with mock.patch("os.read", growing_read):
            files = self.scan(file_cap_bytes=8, account_bytes=100)
        self.assertEqual(files["grow.bin"]["status"], "oversize")

    def test_an_in_place_write_during_the_read_is_changed_during_read_and_no_digest(self):
        path = self.put("inplace.bin", b"c" * 40)
        real_read = os.read
        state = {"calls": 0}

        def rewriting_read(fd, n):
            if candidate_read(fd):
                state["calls"] += 1
            if state["calls"] == 1 and candidate_read(fd):
                with open(path, "r+b") as handle:
                    handle.write(b"d" * 40)
                    handle.flush()
                    os.utime(path, ns=(time.time_ns(), time.time_ns() + 1000))
            return real_read(fd, n)

        with mock.patch("os.read", rewriting_read):
            files = self.scan(file_cap_bytes=100, account_bytes=1000)
        self.assertEqual(files["inplace.bin"]["status"], "changed-during-read")
        self.assertNotIn("sha256", files["inplace.bin"])

    def test_a_replacement_between_the_walk_and_the_open_is_identity_changed_and_no_digest(self):
        self.put("swap.txt", b"old")
        real_stat = os.stat

        def walk_saw_another_inode(path, *a, **k):
            st = real_stat(path, *a, **k)
            if path == "swap.txt" and k.get("dir_fd") is not None and k.get("follow_symlinks") is False:
                return mock.Mock(st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 1,
                                 st_size=st.st_size, st_mtime_ns=st.st_mtime_ns, st_ctime_ns=st.st_ctime_ns)
            return st

        with mock.patch("os.stat", walk_saw_another_inode):
            files = self.scan()
        self.assertEqual(files["swap.txt"]["status"], "identity-changed")
        self.assertNotIn("sha256", files["swap.txt"])

    def test_a_fifo_is_not_regular_and_is_never_read(self):
        fifo = self.job / "pipe"
        os.mkfifo(fifo)
        files = self.scan()
        self.assertEqual(files["pipe"]["status"], "not-regular")

    def test_a_symlink_candidate_is_not_followed(self):
        target = self.put("target.txt", b"secret")
        os.symlink(target, self.job / "link.txt")
        files = self.scan()
        self.assertEqual(files["link.txt"]["status"], "not-regular")
        self.assertNotIn("sha256", files["link.txt"])

    def test_the_request_cannot_raise_the_kit_file_cap(self):
        self.put("x.bin", b"x")
        files = self.scan(file_cap_bytes=10 * GIB)
        self.assertEqual(files["x.bin"]["status"], "digest")
        self.assertEqual(self.scan_cap_reported(), GIB)

    def scan_cap_reported(self):
        body = {"verb": "run", "roots_sha256": sha(self.data), "scan": [], "file_cap_bytes": 10 * GIB}
        reply = self.run_helper(json.dumps(body).encode())
        return reply.get("effective", {}).get("file_cap_bytes")

    def test_hostile_names_are_recorded_and_never_executed(self):
        names = ["a b", "x\"y", "$(id)", "`id`", "a;b", "-rf", "café.txt"]
        for name in names:
            self.put(name, b"n")
        files = self.scan()
        for name in names:
            self.assertEqual(files[name]["status"], "digest", name)


class Deadlines(Bounded):
    """4.6: the earlier of the file and the account deadline is armed before every blocking read."""

    def blocking_read(self, seconds=5):
        """Blocks only candidate reads; the roots.json read passes."""
        real_read = os.read

        def blocked(fd, n):
            if candidate_read(fd):
                time.sleep(seconds)
            return real_read(fd, n)
        return blocked

    def test_the_file_deadline_alone_times_out_and_returns_promptly(self):
        self.put("slow.bin", b"s" * 10)
        start = time.monotonic()
        with mock.patch("os.read", self.blocking_read()):
            files = self.scan(file_cap_s=0.3, account_deadline_s=60)
        self.assertEqual(files["slow.bin"]["status"], "timeout-file")
        self.assertLess(time.monotonic() - start, 3)
        self.assertNotIn("sha256", files["slow.bin"])

    def test_the_account_deadline_alone_times_out_and_the_rest_are_abandoned(self):
        self.put("a.bin", b"a" * 10)
        self.put("b.bin", b"b" * 10)
        with mock.patch("os.read", self.blocking_read()):
            files = self.scan(file_cap_s=60, account_deadline_s=0.3)
        self.assertEqual(files["a.bin"]["status"], "timeout-account")
        self.assertEqual(files["b.bin"]["status"], "abandoned")

    def test_the_earlier_deadline_decides_in_both_orders(self):
        self.put("c.bin", b"c" * 10)
        with mock.patch("os.read", self.blocking_read()):
            early_file = self.scan(file_cap_s=0.2, account_deadline_s=0.5)
        self.assertEqual(early_file["c.bin"]["status"], "timeout-file")
        with mock.patch("os.read", self.blocking_read()):
            early_account = self.scan(file_cap_s=0.5, account_deadline_s=0.2)
        self.assertEqual(early_account["c.bin"]["status"], "timeout-account")

    def test_a_slow_read_past_the_file_deadline_is_timeout_file_without_a_digest(self):
        self.put("d.bin", b"d" * 10)
        slow = self.blocking_read(seconds=0.4)
        with mock.patch("os.read", slow):
            files = self.scan(file_cap_s=0.2, account_deadline_s=60)
        self.assertEqual(files["d.bin"]["status"], "timeout-file")


if __name__ == "__main__":
    unittest.main()
