"""kittrial-5bb.678 round 4, PLAN-678-r7 sections 9, 10 and 11.3 (the watcher run loop, 8.1/8.4, is trimmed from
round 4 by the PM).

9:    the per-account argv is the 4.3 constant; every sudo is `sudo -n -u <account>`; nothing from a request reaches
      argv; a changed helper source refuses every launch (helper-pin-mismatch, once per episode).
10:   the lane account map: lane -> {account, uid, scan_roots}; root or uid 0 refused; one account, one uid; shared
      accounts allowed; one bad entry refuses the whole map.
11.3: `Kind: lane-file-event-v1` is reserved: refused on the raw and route paths whatever actor is declared, every
      version, its lookalikes; is_legitimate_writer is False.
"""
import os
import shlex
import tempfile
import unittest
from pathlib import Path

import lane_file_helper
import lane_file_policy as policy
import reserved_comments as rc
from lanefile import account_map as am
from lanefile import argv as av
from lanefile import spool as sp
from lanefile import writer as w

SCRATCH = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()
STATE = "/home/lfw/.local/state/lane-file-watch"


# ---------------------------------------------------------------------------------------------- 9

class Argv(unittest.TestCase):
    def test_the_argv_is_the_plan_constant(self):
        argv = av.helper_argv("codext", host="goomba", state_dir=STATE)
        expected = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5",
                    "-o", "ServerAliveCountMax=2", "-o", "ControlMaster=auto", "-o", "ControlPath=%s/cm-%%C" % STATE,
                    "-o", "ControlPersist=120", "--", "goomba",
                    "sudo", "-n", "-u", "codext", "/usr/bin/python3", "-I", "-S", "-c",
                    shlex.quote(lane_file_helper.LANE_READ_SOURCE)]
        self.assertEqual(argv, expected)

    def test_every_sudo_is_n_u_account_and_never_a_widening_flag(self):
        argv = av.helper_argv("opusjj", host="goomba", state_dir=STATE)
        i = argv.index("sudo")
        self.assertEqual(argv[i:i + 4], ["sudo", "-n", "-u", "opusjj"])
        self.assertEqual(argv.count("sudo"), 1)
        for flag in ("-E", "-H", "-i", "-s", "root"):
            self.assertNotIn(flag, argv[i:i + 8])

    def test_the_argv_carries_no_name_root_or_limit(self):
        argv = " ".join(av.helper_argv("codext", host="goomba", state_dir=STATE)[:-1])
        for leak in ("DONE-", "/home/codext/work", "file_cap", "account_bytes", "roots_sha256", "{"):
            self.assertNotIn(leak, argv)

    def test_the_remote_words_survive_the_remote_shell_unchanged(self):
        argv = av.helper_argv("codext", host="goomba", state_dir=STATE)
        remote = " ".join(argv[argv.index("--") + 2:])
        self.assertEqual(shlex.split(remote)[-1], lane_file_helper.LANE_READ_SOURCE)

    def test_root_and_malformed_accounts_and_hosts_are_refused(self):
        for account in ("root", "", "-rf", "a b", "x;id", "Codext", "a" * 33, None, 0):
            with self.assertRaises(ValueError, msg=account):
                av.helper_argv(account, host="goomba", state_dir=STATE)
        for host in ("", "-oProxyCommand=x", "goomba x", None):
            with self.assertRaises(ValueError, msg=host):
                av.helper_argv("codext", host=host, state_dir=STATE)
        for state in ("relative", "/a/../b", "/a b"):
            with self.assertRaises(ValueError, msg=state):
                av.helper_argv("codext", host="goomba", state_dir=state)

    def test_a_changed_helper_source_refuses_every_launch_and_spools_once(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            spool = sp.FileSpool(Path(td))
            config_pin = policy.HELPER_SHA256
            self.assertTrue(av.launch_allowed(config_pin, spool=spool, observed_at=1.0))
            changed = lane_file_helper.LANE_READ_SOURCE + "\n# edited\n"
            for _ in range(3):
                self.assertFalse(av.launch_allowed(config_pin, spool=spool, observed_at=1.0, source=changed))
            self.assertEqual([(l["kind"], l["detail"]) for l in spool.lines()],
                             [("helper-pin-mismatch", "helper-sha-mismatch")])
            self.assertTrue(av.launch_allowed(config_pin, spool=spool, observed_at=2.0))   # episode ends
            self.assertFalse(av.launch_allowed(config_pin, spool=spool, observed_at=3.0, source=changed))
            self.assertEqual(len(spool.lines()), 2)

    def test_a_config_pin_that_differs_from_the_kit_pin_refuses(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            spool = sp.FileSpool(Path(td))
            self.assertFalse(av.launch_allowed("0" * 64, spool=spool, observed_at=1.0))
            self.assertFalse(av.launch_allowed(None, spool=spool, observed_at=1.0))

    def test_a_spool_that_cannot_record_the_mismatch_still_refuses(self):
        class Broken:
            def spool(self, *a, **k):
                raise OSError("disk full")

            def end_episode(self, *a, **k):
                raise OSError("disk full")
        self.assertFalse(av.launch_allowed("0" * 64, spool=Broken(), observed_at=1.0))


# ---------------------------------------------------------------------------------------------- 10

def lane_map():
    return {"codext": {"account": "codext", "uid": 1011, "scan_roots": ["/home/codext/work", "/home/codext/rev"]},
            "codexrev": {"account": "codext", "uid": 1011, "scan_roots": ["/srv/orchestra-drop/codexrm"]},
            "hkbuild": {"account": "opusjj", "uid": 1020, "scan_roots": ["/data/scratch/opusjj"]}}


class AccountMap(unittest.TestCase):
    def test_a_good_map_loads_and_shared_accounts_count_once(self):
        loaded = am.load_lane_map(lane_map())
        self.assertEqual(am.accounts(loaded), ["codext", "opusjj"])
        self.assertEqual(am.account_for(loaded, "codexrev"), ("codext", 1011))

    def test_an_unknown_lane_is_refused(self):
        with self.assertRaises(am.LaneMapRefused):
            am.account_for(am.load_lane_map(lane_map()), "zcrev")

    def test_one_bad_entry_refuses_the_whole_map(self):
        bad_entries = [
            {"account": "root", "uid": 0, "scan_roots": ["/root/x"]},
            {"account": "codext", "uid": 0, "scan_roots": ["/home/codext/work"]},
            {"account": "codext", "uid": True, "scan_roots": ["/home/codext/work"]},
            {"account": "codext", "uid": 1011, "scan_roots": ["/home/opusjj/work"]},       # another account's home
            {"account": "codext", "uid": 1011, "scan_roots": ["/home/codext/../x"]},
            {"account": "codext", "uid": 1011, "scan_roots": ["home/codext/work"]},
            {"account": "codext", "uid": 1011, "scan_roots": ["/etc"]},
            {"account": "codext", "uid": 1011, "scan_roots": "/home/codext/work"},
            {"account": "codext", "uid": 1011, "scan_roots": []},
            {"account": "codext", "uid": 1011, "scan_roots": ["/home/codext/work"], "sudo": "-E"},
            {"account": "a b", "uid": 1011, "scan_roots": ["/home/a b/work"]},
        ]
        for entry in bad_entries:
            doc = lane_map()
            doc["extra-lane"] = entry
            with self.assertRaises(am.LaneMapRefused, msg=entry):
                am.load_lane_map(doc)

    def test_uid_0_is_refused_for_an_account_used_nowhere_else(self):
        # The uid 0 entry above shares codext's account, so the two-uid check would refuse it on its own.
        doc = lane_map()
        doc["extra-lane"] = {"account": "zeroacct", "uid": 0, "scan_roots": ["/home/zeroacct/work"]}
        with self.assertRaises(am.LaneMapRefused):
            am.load_lane_map(doc)
        doc["extra-lane"]["uid"] = 1099
        self.assertIn("zeroacct", am.accounts(am.load_lane_map(doc)))

    def test_one_account_with_two_uids_is_refused(self):
        doc = lane_map()
        doc["codexrev"]["uid"] = 1012
        with self.assertRaises(am.LaneMapRefused):
            am.load_lane_map(doc)

    def test_bad_lane_names_and_shapes_are_refused(self):
        for doc in ([], {"a b": lane_map()["codext"]}, {"": lane_map()["codext"]}, {"x": "codext"}):
            with self.assertRaises(am.LaneMapRefused, msg=doc):
                am.load_lane_map(doc)

    def test_a_uid_that_differs_from_the_host_is_refused(self):
        loaded = am.load_lane_map(lane_map())
        self.assertTrue(am.uid_matches(loaded, "hkbuild", observed_uid=1020))
        self.assertFalse(am.uid_matches(loaded, "hkbuild", observed_uid=1021))
        self.assertFalse(am.uid_matches(loaded, "hkbuild", observed_uid=None))
        self.assertFalse(am.uid_matches(loaded, "zcrev", observed_uid=1020))

    def test_load_from_a_file_refuses_damage(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            path = Path(td) / "lanes.json"
            path.write_text('{"codext": {"account": "codext", "uid": 1, "uid": 2, "scan_roots": []}}', encoding="utf-8")
            with self.assertRaises(am.LaneMapRefused):
                am.load_lane_map_file(path)
            with self.assertRaises(am.LaneMapRefused):
                am.load_lane_map_file(Path(td) / "missing.json")


# ---------------------------------------------------------------------------------------------- 11.3

EVENT = "Kind: lane-file-event-v1\n"
BODY = EVENT + '{"task":"kittrial-5bb.678","coordinator":"coord-x"}'


class ReservedEventKind(unittest.TestCase):
    def test_the_writer_prefix_is_the_reserved_kind(self):
        self.assertEqual(rc.LANE_FILE_EVENT_PREFIX, EVENT)
        self.assertEqual(w.PREFIX, rc.LANE_FILE_EVENT_PREFIX)
        self.assertIn(EVENT, rc.PREFIXES)
        match = rc.reserved_match(BODY)
        self.assertEqual(match[1], "lane-file event")

    def test_raw_and_route_writes_are_refused_even_with_the_writers_declared_name(self):
        for actor in ("lane-file-watch", "coord-x", "admin", None):
            with self.assertRaises(ValueError, msg=actor):
                rc.check_comment_body(BODY, "attachment", actor=actor, task="kittrial-5bb.678")
            with self.assertRaises(ValueError, msg=actor):
                rc.check_raw_request(["comments", "add", "kittrial-5bb.678", "--body", BODY], [], actor=actor,
                                     task="kittrial-5bb.678")

    def test_is_legitimate_writer_is_false(self):
        self.assertFalse(rc.is_legitimate_writer(BODY, actor="lane-file-watch", task="kittrial-5bb.678"))
        self.assertFalse(rc.is_legitimate_writer(BODY))

    def test_every_version_and_lookalike_is_refused(self):
        for body in ("Kind: lane-file-event-v2\n{}", "Kind: lane-file-event-v1{}", "Kind: lane-file-event-vx\n{}",
                     "﻿Kind: lane-file-event-v1\n{}", "Kind: lane-file-event-v1\r\n{}"):
            with self.subTest(body=body):
                self.assertIsNotNone(rc.reserved_match(body))
                with self.assertRaises(ValueError):
                    rc.check_comment_body(body, "attachment", actor="x", task="t")

    def test_prose_that_mentions_the_kind_is_not_reserved(self):
        self.assertIsNone(rc.reserved_match("the lane-file-event-v1 kind is written by the watcher"))


if __name__ == "__main__":
    unittest.main()
