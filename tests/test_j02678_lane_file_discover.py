"""kittrial-5bb.678 round 4, PLAN-678-r7 7.2 and 7.4: the helper's discovery listing and the root identity.

The helper runs as in the round 1 fixtures (the pinned source, executed in-process, the account's real entry).
Discovery lists names and metadata only, depth at most 2, the plan's patterns, 2,000 entries per account per scan,
no hashing, inside the same boundary walk as a scan root.
"""
import json
import os
import unittest
from unittest import mock

from tests.test_j02678_lane_file_core import RootsFixture, mkdir_mode, sha


class Discover(RootsFixture):
    def setUp(self):
        super().setUp()
        self.data = self.write_roots()
        self.lanes = mkdir_mode(self.work / "lanes")

    def put(self, rel, data=b"x"):
        path = self.lanes / rel
        mkdir_mode(path.parent)
        path.write_bytes(data)
        os.chmod(path, 0o644)
        return path

    def discover(self, roots=None, scan=()):
        body = {"verb": "run", "roots_sha256": sha(self.data),
                "scan": [{"root": self._components(p), "expect": [], "prior": []} for p in scan],
                "discover": [{"root": self._components(p)} for p in (roots or [self.lanes])]}
        return self.run_helper(json.dumps(body).encode())

    def test_root_replies_carry_the_root_identity(self):
        job = mkdir_mode(self.lanes / "job")
        reply = self.discover(scan=[job])
        st = os.stat(job)
        self.assertEqual(reply["roots"][0]["identity"], {"dev": st.st_dev, "ino": st.st_ino})

    def test_depth_two_names_and_patterns_only_with_no_digest(self):
        for rel in ("DONE-a", "job/BLOCKED-b.md", "job/notes.txt", "job/deep/DONE-c", "out/REPORT-1.md",
                    "review-x.md", "k.bundle", "SHA256SUMS", "PLAN-z.md"):
            self.put(rel)
        reply = self.discover()
        self.assertEqual(reply["status"], "ok", reply)
        found = reply["discover"][0]
        self.assertEqual(found["status"], "ok")
        paths = sorted(e["path"] for e in found["entries"])
        self.assertEqual(paths, ["DONE-a", "PLAN-z.md", "SHA256SUMS", "job/BLOCKED-b.md", "k.bundle",
                                 "out/REPORT-1.md", "review-x.md"])
        for entry in found["entries"]:
            self.assertEqual(set(entry), {"dir", "path", "identity"})
            self.assertNotIn("sha256", json.dumps(entry))
        job_st = os.stat(self.lanes / "job")
        blocked = [e for e in found["entries"] if e["path"] == "job/BLOCKED-b.md"][0]
        self.assertEqual(blocked["dir"], {"dev": job_st.st_dev, "ino": job_st.st_ino})

    def test_a_symlinked_subdirectory_is_not_followed(self):
        target = mkdir_mode(self.work / "elsewhere")
        (target / "DONE-hidden").write_bytes(b"x")
        os.symlink(target, self.lanes / "linked")
        reply = self.discover()
        self.assertNotIn("linked/DONE-hidden", [e["path"] for e in reply["discover"][0]["entries"]])

    def test_the_entry_cap_is_per_account_and_truncation_is_reported(self):
        for i in range(5):
            self.put("DONE-%d" % i)
        with mock.patch.dict(os.environ, {}):
            body = {"verb": "run", "roots_sha256": sha(self.data), "scan": [],
                    "discover": [{"root": self._components(self.lanes)}], "max_entries": 3}
            reply = self.run_helper(json.dumps(body).encode())
        found = reply["discover"][0]
        self.assertTrue(found["truncated"])
        self.assertLessEqual(len(found["entries"]), 3)

    def test_the_cap_is_tighten_only(self):
        body = {"verb": "run", "roots_sha256": sha(self.data), "scan": [],
                "discover": [{"root": self._components(self.lanes)}], "max_entries": 10 ** 9}
        reply = self.run_helper(json.dumps(body).encode())
        self.assertEqual(reply["effective"]["max_entries"], 2000)

    def test_a_missing_discovery_root_is_folder_missing_not_an_error(self):
        reply = self.discover(roots=[self.work / "nope"])
        self.assertEqual(reply["discover"][0]["status"], "folder-missing")

    def test_a_discovery_root_outside_the_entries_is_a_boundary(self):
        body = {"verb": "run", "roots_sha256": sha(self.data), "scan": [],
                "discover": [{"root": ["etc", "x"]}]}
        self.assertEqual(self.run_helper(json.dumps(body).encode()), {"error": "unreadable", "detail": "boundary"})

    def test_discovery_components_are_validated_before_any_open(self):
        body = {"verb": "run", "roots_sha256": sha(self.data), "scan": [],
                "discover": [{"root": ["data", "..", "x"]}]}
        self.assertEqual(self.run_helper(json.dumps(body).encode()), {"error": "unreadable", "detail": "malformed"})
        body["discover"] = "not-a-list"
        self.assertEqual(self.run_helper(json.dumps(body).encode()), {"error": "unreadable", "detail": "malformed"})

    def test_an_os_error_while_listing_a_discovery_root_is_a_boundary(self):
        self.put("DONE-a")
        real = os.listdir
        calls = {"n": 0}

        def failing(fd):
            calls["n"] += 1
            raise PermissionError("listing refused")
        with mock.patch("os.listdir", failing):
            reply = self.discover()
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})
        self.assertEqual(calls["n"], 1)

    def test_hostile_names_are_records_never_executed(self):
        for name in ("DONE-a b", 'DONE-x"y', "DONE-$(id)", "DONE-`id`", "DONE-a;b", "DONE-é"):
            self.put(name)
        reply = self.discover()
        self.assertEqual(len(reply["discover"][0]["entries"]), 6)


if __name__ == "__main__":
    unittest.main()
