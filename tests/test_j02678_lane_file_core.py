"""jjbp-j02.678 build, commit 1: behaviour tests for the lane-file security core.

PLAN-678-r7 sections pinned here:
  4.2 step 0 / 0b / 1-4  roots.json checks, owner-uid walk, component validation
  4.3                    helper verbs, write-free source, reply shapes
  4.1 / 4.2 step 0      pin mismatch: top-level error, in-flight cancel, two-phase
                         tick discard, latch across ticks, probe clears
  2.2 / 6.2 / 7.1        identity tuple (via, user_id, agent_id); credential_id never matched
  7.1 (r7 MUST 4)        the ten closed v1 kinds, fixed detail codes, unknown kinds refused

Every filesystem check runs on fixtures under this test's own TMPDIR. No real
roots.json, no drop folder, no sudo, no koopa. uid-dependent checks inject uid,
trusted_uids and a stat hook (the brief's allowed seams). Real two-uid and real
root-owned checks are deploy gates G15 and G16 and are not claimed here.
"""
import ast
import json
import os
import pwd
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import lane_file_helper
import lane_file_policy as policy

HELPER_SOURCE = lane_file_helper.LANE_READ_SOURCE
ME_UID = os.getuid()
ME = pwd.getpwuid(ME_UID).pw_name
# kittrial-5bb.678 r4: overridable, so a builder other than the round-1 one keeps its fixtures in its own folder.
TEST_SCRATCH = os.environ.get("K678_TEST_SCRATCH") or f"/data/scratch/{ME}/k678build/tmp"


def load_helper():
    """Execute the pinned helper source without running its stdin entry point."""
    ns = {"__name__": "lane_helper_under_test"}
    exec(compile(HELPER_SOURCE, "<LANE_READ_SOURCE>", "exec"), ns)
    return ns


def roots_bytes(accounts):
    return json.dumps({"schema": 1, "accounts": accounts}, sort_keys=True).encode()


def foreign_on_second_visit(name_to_change):
    """A stat hook that makes one directory foreign-owned only on its SECOND visit.

    The first visit is the roots.json read (its path runs through the same directories), so this
    flips the owner for the scan's walk alone and nothing else. The owner is another uid.
    """
    seen = {"n": 0}

    def hook(name, st):
        if name == name_to_change:
            seen["n"] += 1
            if seen["n"] == 2:
                return mock.Mock(st_uid=ME_UID + 1000, st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino)
        return st
    return hook


def mkdir_mode(path, mode=0o755):
    """mkdir with an explicit mode: the plan refuses group- or world-writable directories,
    and this environment's umask (0002) would otherwise create 0775."""
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)
    return path


def sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


class RootsFixture(unittest.TestCase):
    """A roots file under this test's TMPDIR, plus the account's real entry."""

    def setUp(self):
        # Fixtures live under this build's own scratch, which is inside the account's real entry
        # /data/scratch/<account>, so the requested roots are strictly under the allowlisted entry.
        os.makedirs(TEST_SCRATCH, exist_ok=True)
        # The plan refuses group- or world-writable directories on the walk. This build's own
        # scratch parents are made 0755 here (umask 0002 would otherwise create 0775).
        for own in (os.path.dirname(TEST_SCRATCH), TEST_SCRATCH):   # only this build's own folders
            os.chmod(own, 0o755)
        self._td = tempfile.TemporaryDirectory(dir=TEST_SCRATCH)
        self.base = Path(self._td.name)
        self.roots_path = self.base / "roots.json"
        self.account_root = f"/data/scratch/{ME}"           # real 3-component entry, owned by us
        self.work = self.base / "work"
        mkdir_mode(self.work)
        self.entries = {ME: [self.account_root]}

    def tearDown(self):
        self._td.cleanup()

    def write_roots(self, accounts=None, raw=None):
        data = raw if raw is not None else roots_bytes(self.entries if accounts is None else accounts)
        self.roots_path.write_bytes(data)
        os.chmod(self.roots_path, 0o644)   # production mode of roots.json (4.2 step 0); umask here is 0002
        return data

    def request(self, verb="run", roots_sha=None, data=None, roots=None):
        if roots is None:
            roots = [self._components(self.work / "job")]
        body = {"verb": verb, "roots_sha256": roots_sha if roots_sha is not None else sha(data),
                "scan": [{"root": r, "expect": []} for r in roots]}
        return json.dumps(body).encode()

    @staticmethod
    def _components(path):
        return [p for p in str(path).split("/") if p]

    def run_helper(self, stdin, **kw):
        ns = load_helper()
        return ns["main"](stdin, roots_path=str(self.roots_path), trusted_uids=(0, ME_UID), **kw)


class HelperRootsCheck(RootsFixture):
    """4.2 step 0 and 0b: the roots file and the request are checked before any drop folder is opened."""

    def test_pin_verb_scans_nothing_and_answers_ok_pin(self):
        data = self.write_roots()
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"status": "ok-pin"})

    def test_roots_sha_mismatch_is_top_level_error_not_boundary(self):
        data = self.write_roots()
        reply = self.run_helper(self.request("run", roots_sha="0" * 64, data=data))
        self.assertEqual(reply, {"error": "roots-pin-mismatch"})
        self.assertNotIn("unreadable", json.dumps(reply))

    def test_pin_verb_mismatch_is_the_same_top_level_error(self):
        self.write_roots()
        reply = self.run_helper(self.request("pin", roots_sha="1" * 64, roots=[]))
        self.assertEqual(reply, {"error": "roots-pin-mismatch"})

    def test_unknown_verb_is_refused(self):
        data = self.write_roots()
        reply = self.run_helper(self.request("write", data=data))
        self.assertEqual(reply.get("error"), "unreadable")
        self.assertEqual(reply.get("detail"), "malformed")

    def test_exact_three_component_entries_and_one_bad_entry_invalidates_the_file(self):
        good = {ME: [self.account_root]}
        bad = {ME: [self.account_root], "root": ["/srv/orchestra-drop/x/y"]}  # 4 components, other account
        data = self.write_roots(bad)
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})
        data = self.write_roots(good)
        self.assertEqual(self.run_helper(self.request("pin", data=data, roots=[])), {"status": "ok-pin"})

    def test_home_entry_for_another_account_is_refused(self):
        data = self.write_roots({ME: [f"/home/someoneelse/{'work'}"]})
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_component_validation_refuses_before_any_open(self):
        data = self.write_roots()
        opens = []
        real_open = os.open

        def recording_open(path, flags, *a, **k):
            if k.get("dir_fd") is not None:
                opens.append(str(path))
            return real_open(path, flags, *a, **k)

        bad_roots = [[ME, "..", "x"], ["data", "scratch", "", "y"]]
        with mock.patch("os.open", recording_open):
            reply = self.run_helper(self.request("run", data=data, roots=bad_roots))
        self.assertEqual(reply, {"error": "unreadable", "detail": "malformed"})
        self.assertEqual(opens, [], "a component was opened before validation refused it")

    def test_roots_file_over_64_kib_is_refused(self):
        big = b'{"schema":1,"accounts":{"x":[]},"pad":"' + b"a" * 70000 + b'"}'
        data = self.write_roots(raw=big)
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_roots_file_is_opened_once_by_descriptor_and_hashed_as_parsed(self):
        data = self.write_roots()
        opens = []
        real_open = os.open

        def counting_open(path, flags, *a, **k):
            opens.append((str(path), bool(k.get("dir_fd"))))
            return real_open(path, flags, *a, **k)

        with mock.patch("os.open", counting_open):
            reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"status": "ok-pin"})
        self.assertEqual(sum(1 for p, _ in opens if p == "roots.json"), 1)
        self.assertFalse(any(p == str(self.roots_path) for p, _ in opens))


class HelperOwnerWalk(RootsFixture):
    """4.2 steps 1-4 and r7 MUST 2: the owner-uid walk on the descended fd."""

    def test_own_entry_and_requested_root_are_walked_and_missing_root_is_folder_missing(self):
        data = self.write_roots()
        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "absent")]))
        self.assertEqual(reply["roots"][0]["status"], "folder-missing")

    def test_existing_requested_root_is_ok(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")
        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "job")]))
        self.assertEqual(reply["roots"][0]["status"], "ok")

    def test_missing_sibling_entry_does_not_fail_the_account(self):
        data = self.write_roots({ME: [self.account_root, f"/data/scratch/{ME}-nope"]})
        mkdir_mode(self.work / "job")
        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "job")]))
        self.assertEqual(reply["roots"][0]["status"], "ok")

    def test_foreign_owned_entry_leaf_is_refused_as_boundary(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")

        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "job")]),
                                stat_hook=foreign_on_second_visit(ME))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_squatting_drop_folder_owned_by_another_uid_under_the_account_parent_is_refused(self):
        data = self.write_roots()
        squat = self.work / "squat" / "drop"
        mkdir_mode(self.work / "squat")          # intermediate: 0755, so only the owner check can refuse
        mkdir_mode(squat)
        other_uid = ME_UID + 1000

        def stat_hook(component, st):
            # The squatter's folder is the requested leaf; every other directory stays ours.
            if component == "drop":
                st = mock.Mock(st_uid=other_uid, st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino)
            return st

        reply = self.run_helper(self.request("run", data=data, roots=[self._components(squat)]),
                                stat_hook=stat_hook)
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_parent_owned_by_an_untrusted_uid_is_refused(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")
        ns = load_helper()
        reply = ns["main"](self.request("run", data=data, roots=[self._components(self.work / "job")]),
                           roots_path=str(self.roots_path), trusted_uids=(ME_UID + 1000,))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_entry_parent_owned_by_another_uid_during_the_scan_is_refused(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")
        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "job")]),
                                stat_hook=foreign_on_second_visit("scratch"))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_symlink_on_the_walk_is_unreadable_link_not_followed(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")
        os.symlink(self.work / "job", self.work / "link")
        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "link")]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "link"})

    def test_group_or_world_writable_intermediate_directory_is_refused(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")
        os.chmod(self.work, 0o777)
        try:
            reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "job")]))
        finally:
            os.chmod(self.work, 0o700)
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_requested_root_must_be_strictly_under_an_entry(self):
        data = self.write_roots()
        reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.account_root)]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_helper_source_is_write_free_by_ast(self):
        forbidden = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND", "O_EXCL", "remove", "unlink",
                     "rename", "replace", "rmdir", "mkdir", "makedirs", "chmod", "chown", "link", "symlink",
                     "truncate", "ftruncate", "utime", "system", "popen", "spawn", "fork", "execv", "execve"}
        tree = ast.parse(HELPER_SOURCE)
        self.assertTrue(any(isinstance(n, ast.FunctionDef) and n.name == "main" for n in tree.body),
                        "the helper must define main(); an empty source is not a helper")
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden:
                found.add(node.attr)
            if isinstance(node, ast.Name) and node.id in forbidden:
                found.add(node.id)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "open":
                mode = node.args[1] if len(node.args) > 1 else None
                if mode is not None and not (isinstance(mode, ast.Constant) and mode.value == "rb"):
                    found.add("open-mode")
        self.assertEqual(found, set())


class IdentityTuple(unittest.TestCase):
    """2.2, 6.2, 7.1 (r7 MUST 3): credentials bind to (via, user_id, agent_id); sessions to (via, user_id)."""

    def test_credential_without_agent_id_is_refused(self):
        with self.assertRaises(ValueError):
            policy.identity_tuple({"via": "credential", "user_id": "usr_1", "agent_id": None, "credential_id": "c1"})

    def test_credential_binds_to_user_and_agent(self):
        t = policy.identity_tuple({"via": "credential", "user_id": "usr_1", "agent_id": "agent_a", "credential_id": "c1"})
        self.assertEqual(t, ("credential", "usr_1", "agent_a"))

    def test_credential_rotation_keeps_the_tuple_and_never_matches_credential_id(self):
        old = policy.identity_tuple({"via": "credential", "user_id": "usr_1", "agent_id": "agent_a", "credential_id": "c1"})
        new = policy.identity_tuple({"via": "credential", "user_id": "usr_1", "agent_id": "agent_a", "credential_id": "c2"})
        self.assertEqual(old, new)

    def test_same_user_different_agent_is_a_different_identity(self):
        a = policy.identity_tuple({"via": "credential", "user_id": "usr_1", "agent_id": "agent_a", "credential_id": "c1"})
        b = policy.identity_tuple({"via": "credential", "user_id": "usr_1", "agent_id": "agent_b", "credential_id": "c1"})
        self.assertNotEqual(a, b)

    def test_session_binds_to_user_with_agent_null(self):
        t = policy.identity_tuple({"via": "session", "user_id": "usr_1", "agent_id": None})
        self.assertEqual(t, ("session", "usr_1", None))

    def test_session_with_an_agent_id_is_refused(self):
        with self.assertRaises(ValueError):
            policy.identity_tuple({"via": "session", "user_id": "usr_1", "agent_id": "agent_a"})


class NoticeKinds(unittest.TestCase):
    """7.1 (r7 MUST 4): ten closed v1 kinds, fixed detail codes, unknown kinds refused and counted."""

    V1 = {"unregistered-delivery", "ambiguous", "unrouted", "journal-unreadable", "watcher-absent",
          "watcher-never-started", "damaged-registration", "account-stuck", "roots-pin-mismatch",
          "helper-pin-mismatch"}

    def test_there_are_exactly_ten_closed_v1_kinds(self):
        self.assertEqual(set(policy.V1_KINDS), self.V1)
        self.assertEqual(len(policy.V1_KINDS), 10)

    def test_pin_kinds_have_fixed_detail_codes(self):
        self.assertEqual(policy.DETAIL_CODES["roots-pin-mismatch"], "roots-sha-mismatch")
        self.assertEqual(policy.DETAIL_CODES["helper-pin-mismatch"], "helper-sha-mismatch")

    def test_unknown_kind_is_refused_and_counted_never_written(self):
        spool = policy.NoticeSpool()
        with self.assertRaises(ValueError):
            spool.spool("free-text-kind", "anything")
        self.assertEqual(spool.unknown_kind_refused, 1)
        self.assertEqual(spool.lines, [])

    def test_a_known_kind_with_a_free_text_detail_is_refused(self):
        spool = policy.NoticeSpool()
        with self.assertRaises(ValueError):
            spool.spool("roots-pin-mismatch", "the roots file at /etc/... changed")
        self.assertEqual(spool.lines, [])

    def test_one_notice_per_pin_mismatch_episode(self):
        spool = policy.NoticeSpool()
        spool.spool("roots-pin-mismatch", "roots-sha-mismatch")
        spool.spool("roots-pin-mismatch", "roots-sha-mismatch")
        self.assertEqual(len(spool.lines), 1)


class TwoPhaseTick(unittest.TestCase):
    """4.1 / 4.2 step 0 (r7 MUST 1): a pin mismatch refuses everything, in-flight runs included."""

    def test_mismatch_cancels_in_flight_discards_all_replies_and_spools_one_notice(self):
        cancelled = threading.Event()
        saw_cancel = {}

        def clean(cancel):
            return {"status": "ok", "digests": ["a"]}

        def mismatch(cancel):
            return {"error": "roots-pin-mismatch"}

        def in_flight(cancel):
            saw_cancel["waited"] = cancel.wait(5)
            cancelled.set()
            return {"status": "cancelled"}

        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        result = policy.run_tick({"A": clean, "B": mismatch, "C": in_flight}, latch, spool)
        self.assertTrue(result.halted)
        self.assertTrue(saw_cancel.get("waited"), "C was not told to cancel")
        self.assertEqual(result.committed, [])
        self.assertTrue(latch.latched)
        self.assertEqual([l for l in spool.lines if "roots-pin-mismatch" in l], spool.lines)
        self.assertEqual(len(spool.lines), 1)

    def test_clean_tick_commits_every_reply(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        result = policy.run_tick({"A": lambda c: {"status": "ok"}, "B": lambda c: {"status": "ok"}}, latch, spool)
        self.assertFalse(result.halted)
        self.assertEqual(sorted(result.committed), ["A", "B"])
        self.assertEqual(spool.lines, [])

    def test_latch_holds_across_ticks_with_one_probe_and_no_scan(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        policy.run_tick({"A": lambda c: {"error": "roots-pin-mismatch"}}, latch, spool)
        scanned = []

        def scan(name):
            def run(cancel):
                scanned.append(name)
                return {"status": "ok"}
            return run

        def probe_bad(cancel):
            return {"error": "roots-pin-mismatch"}

        result = policy.run_tick({"A": probe_bad, "B": scan("B")}, latch, spool)
        self.assertEqual(scanned, [], "a scan ran while latched")
        self.assertEqual(result.committed, [])
        self.assertEqual(len(spool.lines), 1, "a second notice in the same episode")

    def test_a_failed_probe_keeps_the_latch_and_the_next_tick_still_scans_nothing(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        policy.run_tick({"A": lambda c: {"error": "roots-pin-mismatch"}}, latch, spool)
        policy.run_tick({"A": lambda c: {"error": "roots-pin-mismatch"}}, latch, spool)
        self.assertTrue(latch.latched)
        scanned = []
        result = policy.run_tick({"A": lambda c: {"error": "roots-pin-mismatch"},
                                  "B": lambda c: scanned.append("B") or {"status": "ok"}}, latch, spool)
        self.assertEqual(scanned, [])
        self.assertTrue(result.halted)

    def test_probe_clears_the_latch_only_on_ok_pin(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        policy.run_tick({"A": lambda c: {"error": "roots-pin-mismatch"}}, latch, spool)
        result = policy.run_tick({"A": lambda c: {"status": "ok-pin"}}, latch, spool)
        self.assertFalse(latch.latched)
        self.assertFalse(result.halted)
        scanned = []
        result = policy.run_tick({"A": lambda c: scanned.append("A") or {"status": "ok"}}, latch, spool)
        self.assertEqual(scanned, ["A"])
        self.assertEqual(result.committed, ["A"])

    def test_helper_pin_mismatch_uses_the_same_latch_and_its_own_kind(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        policy.run_tick({"A": lambda c: {"error": "helper-pin-mismatch"}}, latch, spool)
        self.assertTrue(latch.latched)
        self.assertEqual(len(spool.lines), 1)
        self.assertIn("helper-pin-mismatch", spool.lines[0])
        self.assertIn("helper-sha-mismatch", spool.lines[0])


class FailClosedSites(RootsFixture):
    """Error injection on every fail-closed site of the helper and the watcher policy.

    Each site must answer with a refusal or a non-commit, never with a digest, a commit or a scan.
    """

    def test_non_json_stdin_is_malformed_not_a_scan(self):
        reply = self.run_helper(b"not json")
        self.assertEqual(reply, {"error": "unreadable", "detail": "malformed"})

    def test_unknown_uid_has_no_account_and_is_a_boundary(self):
        self.write_roots()
        reply = self.run_helper(self.request("run", data=self.roots_path.read_bytes(), roots=[]), uid=4294967000)
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_missing_roots_file_is_a_boundary_not_a_pin_match(self):
        reply = self.run_helper(self.request("pin", data=b"", roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_roots_path_that_is_a_directory_is_a_boundary(self):
        os.makedirs(self.roots_path, exist_ok=True)
        reply = self.run_helper(self.request("pin", data=b"", roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_roots_that_is_not_json_is_a_boundary_even_with_a_matching_pin(self):
        data = self.write_roots(raw=b"{not json")
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_roots_with_the_wrong_schema_is_a_boundary(self):
        data = self.write_roots(raw=json.dumps({"schema": 2, "accounts": {}}).encode())
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_a_non_utf8_roots_file_is_a_boundary(self):
        data = self.write_roots(raw=b"\xff\xfe\x00")
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_a_request_without_a_scan_list_is_malformed(self):
        data = self.write_roots()
        body = json.dumps({"verb": "run", "roots_sha256": sha(data), "scan": "nope"}).encode()
        self.assertEqual(self.run_helper(body), {"error": "unreadable", "detail": "malformed"})

    def test_a_runner_that_raises_is_never_committed(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()

        def boom(cancel):
            raise RuntimeError("runner failed")

        result = policy.run_tick({"A": boom, "B": lambda c: {"status": "ok"}}, latch, spool)
        self.assertEqual(result.committed, ["B"])
        self.assertFalse(result.halted)
        self.assertEqual(spool.lines, [])

    def test_a_missing_user_id_is_refused_for_both_via_values(self):
        for via in ("credential", "session"):
            with self.assertRaises(ValueError):
                policy.identity_tuple({"via": via, "user_id": "", "agent_id": "agent_a" if via == "credential" else None})

    def test_an_unknown_via_is_refused(self):
        with self.assertRaises(ValueError):
            policy.identity_tuple({"via": "oauth", "user_id": "usr_1", "agent_id": None})

    def test_a_non_mapping_principal_is_refused(self):
        with self.assertRaises(ValueError):
            policy.identity_tuple("usr_1")

    def test_a_probe_that_raises_keeps_the_latch(self):
        spool = policy.NoticeSpool()
        latch = policy.PinLatch()
        policy.run_tick({"A": lambda c: {"error": "roots-pin-mismatch"}}, latch, spool)

        def boom(cancel):
            raise OSError("probe died")

        result = policy.run_tick({"A": boom}, latch, spool)
        self.assertTrue(latch.latched)
        self.assertTrue(result.halted)


    def test_a_group_writable_roots_file_is_a_boundary(self):
        data = self.write_roots()
        os.chmod(self.roots_path, 0o664)
        reply = self.run_helper(self.request("pin", data=data, roots=[]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})

    def test_an_unexpected_os_error_during_the_scan_is_a_boundary(self):
        data = self.write_roots()
        mkdir_mode(self.work / "job")
        real_open = os.open

        def failing_open(path, flags, *a, **k):
            if k.get("dir_fd") is not None and path == "job":
                raise PermissionError(13, "injected")
            return real_open(path, flags, *a, **k)

        with mock.patch("os.open", failing_open):
            reply = self.run_helper(self.request("run", data=data, roots=[self._components(self.work / "job")]))
        self.assertEqual(reply, {"error": "unreadable", "detail": "boundary"})


class TrustBoundaryParsing(RootsFixture):
    """Answers to Q-B2: every parse that crosses a trust boundary caps its size first, refuses
    duplicate keys and non-finite numbers inline, and answers a refusal (never a scan)."""

    def test_an_oversize_request_is_refused_before_it_is_parsed(self):
        huge = b'{"verb":"pin","pad":"' + b"a" * 1048576 + b'"}'
        self.assertEqual(self.run_helper(huge), {"error": "unreadable", "detail": "malformed"})

    def test_a_duplicate_key_in_the_request_is_refused(self):
        data = self.write_roots()
        body = b'{"verb":"run","verb":"pin","roots_sha256":"' + sha(data).encode() + b'","scan":[]}'
        self.assertEqual(self.run_helper(body), {"error": "unreadable", "detail": "malformed"})

    def test_a_nan_in_the_request_is_refused(self):
        data = self.write_roots()
        body = b'{"verb":"run","roots_sha256":"' + sha(data).encode() + b'","scan":[],"x":NaN}'
        self.assertEqual(self.run_helper(body), {"error": "unreadable", "detail": "malformed"})

    def test_an_infinity_in_the_request_is_refused(self):
        data = self.write_roots()
        body = b'{"verb":"run","roots_sha256":"' + sha(data).encode() + b'","scan":[],"x":-Infinity}'
        self.assertEqual(self.run_helper(body), {"error": "unreadable", "detail": "malformed"})

    def test_a_number_that_overflows_to_infinity_is_refused(self):
        data = self.write_roots()
        body = b'{"verb":"run","roots_sha256":"' + sha(data).encode() + b'","scan":[],"x":1e400}'
        self.assertEqual(self.run_helper(body), {"error": "unreadable", "detail": "malformed"})

    def test_a_duplicate_key_in_the_roots_file_is_a_boundary(self):
        raw = b'{"schema":1,"accounts":{"' + ME.encode() + b'":["/data/scratch/' + ME.encode() + b'"]},"accounts":{}}'
        data = self.write_roots(raw=raw)
        self.assertEqual(self.run_helper(self.request("pin", data=data, roots=[])),
                         {"error": "unreadable", "detail": "boundary"})

    def test_a_non_finite_number_in_the_roots_file_is_a_boundary(self):
        raw = b'{"schema":1,"accounts":{"' + ME.encode() + b'":[]},"x":NaN}'
        data = self.write_roots(raw=raw)
        self.assertEqual(self.run_helper(self.request("pin", data=data, roots=[])),
                         {"error": "unreadable", "detail": "boundary"})

    def test_the_helper_source_is_pinned_and_starts_with_the_version_check(self):
        import hashlib
        digest = hashlib.sha256(HELPER_SOURCE.encode("utf-8")).hexdigest()
        self.assertEqual(digest, policy.HELPER_SHA256)
        self.assertTrue(HELPER_SOURCE.lstrip().startswith("import sys\nif sys.version_info < (3, 10):"))


if __name__ == "__main__":
    unittest.main()
