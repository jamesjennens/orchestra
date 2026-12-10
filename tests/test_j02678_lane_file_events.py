"""kittrial-5bb.678 round 4, PLAN-678-r7 7.2-7.5 and 7.7: what a helper reply means.

Pure functions over helper replies (the reply shape of lane_file_helper) and the watcher's per-registration state.
No helper run, no filesystem except the state store and lock tests (under the build's scratch).
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from lanefile import events as ev
from lanefile import spool as sp
from lanefile import writer as w

SCRATCH = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()
T0 = 1_800_000_000.0
EXPECT_BY = "2027-01-15T12:00:00+00:00"          # = 1_800_000_000 + 3_888_000 - ... (not used as a number)


def reg(**over):
    doc = {"registration": "reg-aaaaaaaaaaaa", "generation": 3, "status": "active", "task": "kittrial-5bb.678",
           "coordinator": "kittrial-coord", "lane": "zcrev", "account": "zcrev",
           "root_identity": {"dev": 1, "ino": 100}, "expect_by": EXPECT_BY,
           "expect": [{"name": "DONE-dge3plan", "kind": "done", "required": True, "group": "deliverable"},
                      {"name": "BLOCKED-*.md", "kind": "blocked", "required": False, "group": "deliverable"},
                      {"name": "QUESTIONS-*.md", "kind": "questions", "required": False, "group": "questions"},
                      {"name": "REPORT-*.md", "kind": "report", "required": False, "group": "report"}]}
    doc.update(over)
    return doc


def ident(ino, size=5, mtime=1, ctime=1, dev=1):
    return {"dev": dev, "ino": ino, "size": size, "mtime_ns": mtime, "ctime_ns": ctime}


def digest(name, ino, sha="a" * 64, **kw):
    return {"name": name, "status": "digest", "sha256": sha, "identity": ident(ino, **kw)}


def root(files, status="ok", identity=None):
    out = {"root": "/home/zcrev/work/rddge3", "status": status, "identity": identity or {"dev": 1, "ino": 100}}
    if status == "ok":
        out["files"] = files
    return out


def kinds(events):
    return [(e["kind"], e.get("name")) for e in events]


class Matching(unittest.TestCase):
    def test_literal_and_one_star_globs(self):
        expect = reg()["expect"]
        self.assertEqual(ev.match_expect("DONE-dge3plan", expect)["kind"], "done")
        self.assertEqual(ev.match_expect("BLOCKED-why.md", expect)["kind"], "blocked")
        self.assertIsNone(ev.match_expect("DONE-other", expect))
        self.assertIsNone(ev.match_expect("BLOCKED-.txt", expect))
        self.assertIsNone(ev.match_expect("xBLOCKED-a.md", expect))

    def test_discovery_patterns_are_the_plans_list(self):
        for name in ("DONE-x", "BLOCKED-y", "QUESTIONS-z.md", "REPORT-a.md", "review-b.md", "PLAN-c.md",
                     "k.bundle", "k.sums", "SHA256SUMS", "out/REPORT-1.md"):
            self.assertTrue(ev.discoverable(name), name)
        for name in ("notes.txt", "review-b.txt", "PLAN-c", "sub/out/REPORT", "deep/x/DONE-a"):
            self.assertFalse(ev.discoverable(name), name)


class Baseline(unittest.TestCase):
    def test_a_deliverable_present_at_staging_raises_attention(self):
        state, events = ev.baseline(reg(), root([digest("DONE-dge3plan", 7)]), now=T0)
        self.assertEqual(kinds(events), [("present-at-staging", "DONE-dge3plan")])
        self.assertTrue(events[0]["attention"])
        self.assertEqual(state["files"]["DONE-dge3plan"]["sha256"], "a" * 64)

    def test_questions_and_unrelated_names_are_recorded_silently(self):
        state, events = ev.baseline(reg(), root([digest("QUESTIONS-1.md", 8), digest("notes.txt", 9)]), now=T0)
        self.assertEqual(events, [])
        self.assertIn("QUESTIONS-1.md", state["files"])

    def test_an_unreadable_or_incomplete_baseline_refuses_the_receipt(self):
        for reply in (root([], status="folder-missing"), {"error": "unreadable", "detail": "boundary"},
                      root([{"name": "DONE-dge3plan", "status": "budget"}]),
                      root([{"name": "DONE-dge3plan", "status": "timeout-file"}]),
                      root([digest("DONE-dge3plan", 7)], identity={"dev": 1, "ino": 999})):
            with self.assertRaises(ev.BaselineIncomplete, msg=reply):
                ev.baseline(reg(), reply, now=T0)

    def test_a_file_after_the_baseline_and_before_the_first_tick_is_new(self):
        state, _ = ev.baseline(reg(), root([]), now=T0)
        state, events = ev.observe(reg(), state, root([digest("DONE-dge3plan", 7)]), now=T0 + 5)
        self.assertEqual(kinds(events), [("new", "DONE-dge3plan")])
        self.assertTrue(events[0]["attention"])

    def test_receipt_only_after_baseline_and_active_generation(self):
        self.assertTrue(ev.receipt_allowed(baseline_committed=True, status="active"))
        self.assertFalse(ev.receipt_allowed(baseline_committed=False, status="active"))
        self.assertFalse(ev.receipt_allowed(baseline_committed=True, status="retired"))


class Kinds(unittest.TestCase):
    def setUp(self):
        self.state, _ = ev.baseline(reg(), root([digest("DONE-dge3plan", 7)]), now=T0)

    def step(self, files, **kw):
        self.state, events = ev.observe(reg(), self.state, root(files, **kw), now=T0 + 60)
        return events

    def test_same_inode_size_digest_with_new_times_is_touched_without_attention(self):
        events = self.step([digest("DONE-dge3plan", 7, mtime=2, ctime=2)])
        self.assertEqual(kinds(events), [("touched", "DONE-dge3plan")])
        self.assertFalse(events[0]["attention"])

    def test_a_new_inode_with_equal_bytes_is_rewritten_with_attention(self):
        events = self.step([digest("DONE-dge3plan", 8)])
        self.assertEqual(kinds(events), [("rewritten", "DONE-dge3plan")])
        self.assertTrue(events[0]["attention"])

    def test_a_new_size_or_digest_is_rewritten(self):
        self.assertEqual(kinds(self.step([digest("DONE-dge3plan", 7, size=6)])), [("rewritten", "DONE-dge3plan")])
        self.assertEqual(kinds(self.step([digest("DONE-dge3plan", 7, size=6, sha="b" * 64)])),
                         [("rewritten", "DONE-dge3plan")])

    def test_unchanged_is_no_event(self):
        self.assertEqual(self.step([{"name": "DONE-dge3plan", "status": "unchanged"}]), [])

    def test_vanished_then_reappeared(self):
        self.assertEqual(kinds(self.step([])), [("vanished", "DONE-dge3plan")])
        self.assertEqual(self.step([]), [])                                       # once
        events = self.step([digest("DONE-dge3plan", 9)])
        self.assertEqual(kinds(events), [("reappeared", "DONE-dge3plan")])
        self.assertTrue(events[0]["attention"])

    def test_reappearing_with_the_same_inode_and_digest_raises_no_attention(self):
        self.step([])
        events = self.step([digest("DONE-dge3plan", 7)])
        self.assertEqual(kinds(events), [("reappeared", "DONE-dge3plan")])
        self.assertFalse(events[0]["attention"])

    def test_folder_replaced_and_folder_missing(self):
        events = self.step([digest("DONE-dge3plan", 7)], identity={"dev": 1, "ino": 555})
        self.assertEqual(kinds(events)[0], ("folder-replaced", None))
        self.assertTrue(events[0]["attention"])
        self.state, _ = ev.baseline(reg(), root([digest("DONE-dge3plan", 7)]), now=T0)
        self.assertEqual(kinds(self.step([], status="folder-missing")), [("folder-missing", None)])
        self.assertEqual(self.step([], status="folder-missing"), [])               # until it returns
        self.assertEqual(self.step([{"name": "DONE-dge3plan", "status": "unchanged"}]), [])
        self.assertEqual(kinds(self.step([], status="folder-missing")), [("folder-missing", None)])

    def test_unreadable_causes_keep_the_last_good_digest_and_are_reported_once_per_cause(self):
        for cause in ("timeout-file", "timeout-account", "oversize", "not-regular", "unreadable-link"):
            self.setUp()
            events = self.step([{"name": "DONE-dge3plan", "status": cause}])
            self.assertEqual(kinds(events), [("unreadable", "DONE-dge3plan")], cause)
            self.assertEqual(events[0]["cause"], cause)
            self.assertEqual(self.state["files"]["DONE-dge3plan"]["sha256"], "a" * 64)
            self.assertEqual(self.step([{"name": "DONE-dge3plan", "status": cause}]), [])

    def test_budget_is_deferred_without_attention_and_keeps_deferred_since(self):
        done = {"name": "DONE-dge3plan", "status": "unchanged"}
        events = self.step([done, {"name": "REPORT-x.md", "status": "budget"}])
        self.assertEqual(kinds(events), [("deferred", "REPORT-x.md")])
        self.assertFalse(events[0]["attention"])
        since = self.state["files"]["REPORT-x.md"]["deferred_since"]
        self.state, _ = ev.observe(reg(), self.state, root([done, {"name": "REPORT-x.md", "status": "budget"}]), now=T0 + 999)
        self.assertEqual(self.state["files"]["REPORT-x.md"]["deferred_since"], since)
        self.assertEqual(ev.prior_for(self.state)[0]["name"], "DONE-dge3plan")
        deferred = [p for p in ev.prior_for(self.state) if p["name"] == "REPORT-x.md"][0]
        self.assertEqual(deferred["deferred_since"], since)

    def test_inconclusive_reads_are_retained_with_no_transition(self):
        for status in ("identity-changed", "changed-during-read", "abandoned"):
            self.assertEqual(self.step([{"name": "DONE-dge3plan", "status": status}]), [], status)
            self.assertEqual(self.state["files"]["DONE-dge3plan"]["identity"]["ino"], 7)

    def test_a_late_first_event_is_late(self):
        late_now = ev.parse_time(EXPECT_BY) + 1
        state, _ = ev.baseline(reg(), root([]), now=T0)
        _, events = ev.observe(reg(), state, root([digest("REPORT-1.md", 3)]), now=late_now)
        self.assertEqual(kinds(events), [("new", "REPORT-1.md"), ("late", "REPORT-1.md")])

    def test_an_unknown_helper_status_is_unreadable_malformed_not_a_digest(self):
        events = self.step([{"name": "DONE-dge3plan", "status": "weird"}])
        self.assertEqual([(e["kind"], e.get("cause")) for e in events], [("unreadable", "malformed")])

    def test_a_root_reply_that_is_not_ok_is_unreadable_for_the_folder(self):
        state, events = ev.observe(reg(), self.state, {"error": "unreadable", "detail": "boundary"}, now=T0 + 60)
        self.assertEqual([(e["kind"], e.get("cause")) for e in events], [("unreadable", "boundary")])
        self.assertFalse(state["last_scan_ok"])


class Deadline(unittest.TestCase):
    def deadline(self, files, *, ok=True):
        state, _ = ev.baseline(reg(), root([]), now=T0)
        if files is not None:
            state, _ = ev.observe(reg(), state, root(files), now=T0 + 1)
        if not ok:
            state, _ = ev.observe(reg(), state, {"error": "unreadable", "detail": "boundary"}, now=T0 + 2)
        return ev.deadline_events(reg(), state, now=ev.parse_time(EXPECT_BY) + 1)

    def test_missing_expected_when_the_required_group_is_empty_and_the_last_scan_succeeded(self):
        events = self.deadline([])
        self.assertEqual([(e["kind"], e["group"]) for e in events], [("missing-expected", "deliverable")])

    def test_a_healthy_blocked_satisfies_the_group(self):
        self.assertEqual(self.deadline([digest("BLOCKED-a.md", 4)]), [])

    def test_a_failed_last_scan_is_unreadable_at_deadline(self):
        events = self.deadline([], ok=False)
        self.assertEqual([e["kind"] for e in events], ["unreadable-at-deadline"])

    def test_nothing_before_expect_by_and_once_after(self):
        state, _ = ev.baseline(reg(), root([]), now=T0)
        self.assertEqual(ev.deadline_events(reg(), state, now=ev.parse_time(EXPECT_BY) - 1), [])
        self.assertEqual(len(ev.deadline_events(reg(), state, now=ev.parse_time(EXPECT_BY) + 1)), 1)
        self.assertEqual(ev.deadline_events(reg(), state, now=ev.parse_time(EXPECT_BY) + 2), [])


class Unregistered(unittest.TestCase):
    def test_a_discoverable_name_in_a_registered_folder_not_in_its_expect_list(self):
        reply = root([digest("DONE-dge3plan", 7), digest("DONE-other", 8), {"name": "notes.txt", "status": "unchanged"}])
        hits = ev.unregistered_in_folder([reg()], reply)
        self.assertEqual([h["name"] for h in hits], ["DONE-other"])
        self.assertEqual(hits[0]["detail"], "not-in-expect")

    def test_a_name_matched_by_any_registration_on_the_folder_is_not_reported(self):
        other = reg(registration="reg-bbbbbbbbbbbb",
                    expect=[{"name": "DONE-other", "kind": "done", "required": True, "group": "d"}])
        reply = root([digest("DONE-other", 8)])
        self.assertEqual(ev.unregistered_in_folder([reg(), other], reply), [])

    def test_discovery_hits_outside_registered_folders_are_no_registration(self):
        disc = {"root": "/home/zcrev/work", "status": "ok", "truncated": False,
                "entries": [{"dir": {"dev": 1, "ino": 50}, "path": "DONE-x", "identity": ident(11)},
                            {"dir": {"dev": 1, "ino": 100}, "path": "rddge3/DONE-dge3plan", "identity": ident(7)},
                            {"dir": {"dev": 1, "ino": 100}, "path": "rddge3/REPORT-zz.txt", "identity": ident(12)}]}
        hits = ev.unregistered_in_discovery([reg()], disc)
        self.assertEqual([(h["name"], h["detail"]) for h in hits], [("DONE-x", "no-registration"),
                                                                     ("rddge3/REPORT-zz.txt", "not-in-expect")])

    def test_each_hit_has_a_once_key_of_directory_name_and_identity(self):
        hits = ev.unregistered_in_folder([reg()], root([digest("DONE-other", 8)]))
        self.assertEqual(hits[0]["once_key"], ["unregistered-delivery", "1:100", "DONE-other", "1:8:5:1:1"])

    def test_spooling_hits_reports_each_once_and_never_the_name(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            spool = sp.FileSpool(Path(td))
            hits = ev.unregistered_in_folder([reg()], root([digest("DONE-other", 8)]))
            for _ in range(2):
                ev.spool_hits(spool, hits, lane="zcrev", observed_at=T0)
            lines = spool.lines()
            self.assertEqual(len(lines), 1)
            self.assertNotIn("DONE-other", json.dumps(lines))

    def test_missing_scan_roots_are_reported_once_per_lane(self):
        seen = set()
        self.assertTrue(ev.missing_scan_root_once(seen, "zcrev", "/home/zcrev/gone"))
        self.assertFalse(ev.missing_scan_root_once(seen, "zcrev", "/home/zcrev/gone"))
        self.assertTrue(ev.missing_scan_root_once(seen, "codext", "/home/codext/gone"))


class Routing61(unittest.TestCase):
    """6.1, used by the event path: the registration decides the task and coordinator, never the file name."""

    def test_one_match_is_an_event_under_that_registration(self):
        out = ev.route("DONE-dge3plan", [reg()], holds_coordinate=lambda c: True)
        self.assertEqual(out["outcome"], "event")
        self.assertEqual(out["registration"], "reg-aaaaaaaaaaaa")

    def test_no_match_is_unregistered(self):
        self.assertEqual(ev.route("DONE-x", [reg()], holds_coordinate=lambda c: True)["outcome"], "unregistered-delivery")

    def test_two_matches_same_task_and_coordinator_go_to_the_lowest_id(self):
        second = reg(registration="reg-0000000000aa")
        out = ev.route("DONE-dge3plan", [reg(), second], holds_coordinate=lambda c: True)
        self.assertEqual((out["outcome"], out["registration"], out["shadowed"]),
                         ("event", "reg-0000000000aa", ["reg-aaaaaaaaaaaa"]))

    def test_two_matches_different_coordinator_is_ambiguous(self):
        second = reg(registration="reg-0000000000aa", coordinator="other-coord")
        self.assertEqual(ev.route("DONE-dge3plan", [reg(), second], holds_coordinate=lambda c: True)["outcome"],
                         "ambiguous")

    def test_a_coordinator_without_coordinate_is_unrouted(self):
        self.assertEqual(ev.route("DONE-dge3plan", [reg()], holds_coordinate=lambda c: False)["outcome"], "unrouted")

    def test_a_coordinate_check_that_raises_is_unrouted(self):
        def boom(c):
            raise OSError("membership unreadable")
        self.assertEqual(ev.route("DONE-dge3plan", [reg()], holds_coordinate=boom)["outcome"], "unrouted")

    def test_retired_registrations_never_route(self):
        self.assertEqual(ev.route("DONE-dge3plan", [reg(status="retired")], holds_coordinate=lambda c: True)["outcome"],
                         "unregistered-delivery")


class StateAndRestart(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.dir = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_state_lives_outside_the_journal_directory(self):
        store = ev.StateStore(self.dir / "kittrial")
        self.assertNotEqual(store.directory.parent, self.dir / "kittrial" / ".lane-file-events")
        self.assertFalse(str(store.directory).startswith(str(self.dir / "kittrial" / ".lane-file-events") + "/"))

    def test_state_round_trip_is_atomic_and_damage_fails_closed(self):
        store = ev.StateStore(self.dir / "kittrial")
        state, _ = ev.baseline(reg(), root([digest("DONE-dge3plan", 7)]), now=T0)
        store.save(reg(), state)
        self.assertEqual(store.load(reg()), state)
        path = store.path(reg())
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(ev.StateUnreadable):
            store.load(reg())

    def test_next_seq_after_restart_is_max_journal_seq_plus_one(self):
        journal = w.Journal(self.dir / "kittrial" / ".lane-file-events")
        for seq in (1, 2, 5):
            journal.write_intent(ev.event_payload(reg(), {"kind": "new", "name": "DONE-%d" % seq, "attention": True,
                                                          "sha256": "a" * 64, "identity": ident(seq)},
                                                  seq=seq, writer="lane-file-watch"),
                                 written_at="t", observed_at="t")
        self.assertEqual(ev.next_seq(journal, "reg-aaaaaaaaaaaa"), 6)
        self.assertEqual(ev.next_seq(journal, "reg-bbbbbbbbbbbb"), 1)

    def test_rebuild_from_the_journal_restores_the_last_identity_and_digest(self):
        journal = w.Journal(self.dir / "kittrial" / ".lane-file-events")
        journal.write_intent(ev.event_payload(reg(), {"kind": "new", "name": "DONE-dge3plan", "attention": True,
                                                      "sha256": "a" * 64, "identity": ident(7)},
                                              seq=1, writer="lane-file-watch"), written_at="t", observed_at="t")
        journal.write_intent(ev.event_payload(reg(), {"kind": "rewritten", "name": "DONE-dge3plan", "attention": True,
                                                      "sha256": "b" * 64, "identity": ident(8)},
                                              seq=2, writer="lane-file-watch"), written_at="t", observed_at="t")
        state = ev.rebuild_state(journal, reg())
        self.assertEqual(state["files"]["DONE-dge3plan"]["identity"]["ino"], 8)
        self.assertEqual(state["files"]["DONE-dge3plan"]["sha256"], "b" * 64)
        _, events = ev.observe(reg(), state, root([digest("DONE-dge3plan", 8, sha="b" * 64)]), now=T0)
        self.assertEqual(events, [])                      # no duplicate after the restart

    def test_a_damaged_journal_refuses_the_rebuild(self):
        journal = w.Journal(self.dir / "kittrial" / ".lane-file-events")
        (journal.directory / ("f" * 64 + ".json")).write_text("{", encoding="utf-8")
        with self.assertRaises(w.JournalUnreadable):
            ev.rebuild_state(journal, reg())

    def test_the_event_payload_carries_no_file_body(self):
        payload = ev.event_payload(reg(), {"kind": "new", "name": "DONE-dge3plan", "attention": True,
                                           "sha256": "a" * 64, "identity": ident(7)}, seq=1, writer="lane-file-watch")
        self.assertEqual(set(payload), set(w.PAYLOAD_KEYS))
        self.assertEqual(payload["coordinator"], "kittrial-coord")
        self.assertEqual(payload["generation"], 3)
        self.assertEqual(set(payload["body"]), {"kind", "name", "sha256", "identity", "attention", "cause", "group"})

    def test_second_instance_is_refused_and_a_dead_holders_lock_is_released(self):
        lock_path = self.dir / "state" / "lock"
        first = ev.WatcherLock(lock_path)
        first.acquire()
        with self.assertRaises(ev.AlreadyRunning):
            ev.WatcherLock(lock_path).acquire()
        first.release()                                   # the kernel does the same when the holder dies
        again = ev.WatcherLock(lock_path)
        again.acquire()
        again.release()

    def test_a_lock_in_a_dead_child_process_is_released_by_the_kernel(self):
        lock_path = self.dir / "state" / "lock"
        pid = os.fork()
        if pid == 0:
            try:
                ev.WatcherLock(lock_path).acquire()
            finally:
                os._exit(0)
        os.waitpid(pid, 0)
        lock = ev.WatcherLock(lock_path)
        lock.acquire()
        lock.release()

    def test_a_damaged_registration_is_refused_with_one_notice_and_others_continue(self):
        regdir = self.dir / "registrations"
        regdir.mkdir()
        (regdir / "reg-aaaaaaaaaaaa.g1.json").write_text(json.dumps(reg(generation=1)), encoding="utf-8")
        (regdir / "reg-aaaaaaaaaaaa.g2.json").write_text(json.dumps(reg(generation=2)), encoding="utf-8")
        (regdir / "reg-bbbbbbbbbbbb.g1.json").write_text("{", encoding="utf-8")
        spool = sp.FileSpool(self.dir / "ops")
        for _ in range(2):
            loaded = ev.load_registrations(regdir, spool, observed_at=T0)
        self.assertEqual([(d["registration"], d["generation"]) for d in loaded], [("reg-aaaaaaaaaaaa", 2)])
        lines = spool.lines()
        self.assertEqual([(l["kind"], l["registration"], l["detail"]) for l in lines],
                         [("damaged-registration", "reg-bbbbbbbbbbbb", "registration-damaged")])

    def test_a_registration_file_whose_name_and_content_disagree_is_damaged(self):
        regdir = self.dir / "registrations"
        regdir.mkdir()
        (regdir / "reg-aaaaaaaaaaaa.g1.json").write_text(json.dumps(reg(generation=4)), encoding="utf-8")
        spool = sp.FileSpool(self.dir / "ops")
        self.assertEqual(ev.load_registrations(regdir, spool, observed_at=T0), [])
        self.assertEqual(spool.lines()[0]["kind"], "damaged-registration")


if __name__ == "__main__":
    unittest.main()
