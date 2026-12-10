"""kittrial-5bb.678 round 4, PLAN-678-r7 7.1, 7.5, 7.6: the durable spool, the independent reader, health.

The kit comment route is a fake port (no kit store, no network). The authority record (6.2) is deferred to S1
(decision .696), so the record check is an injected verifier: tests pass a verifier that checks a fake record
table; production passes none, and the reader holds every notice (Q-R4-1, default (b)).
"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lanefile import ops_reader as r
from lanefile import spool as s

SCRATCH = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()
WRITER = {"via": "credential", "user_id": "u-james", "agent_id": "agent-lfw"}
WRITER_ACTOR = "lane-file-watch"
OPS_TASK = "kittrial-ops"
OPS_COORD = "kittrial-coord"
NOW = 1_800_000_000.0


class Dir(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()


class FakeRoute:
    """The production tasks_comment route, faked: a post returns a comment id; the record table is what the
    6.2 record writer would have written. ``record`` False simulates a post whose record write failed."""

    def __init__(self):
        self.comments_by_task = {}
        self.records = {}
        self.posts = 0
        self.refuse = False
        self.record = True

    def comments(self, task):
        return [dict(c, native_order=i) for i, c in enumerate(self.comments_by_task.get(task, []))]

    def post(self, task, text):
        if self.refuse:
            raise r.PostRefused("403: writer holds no grant on this task")
        self.posts += 1
        cid = "c%03d" % (sum(len(v) for v in self.comments_by_task.values()) + 1)
        self.comments_by_task.setdefault(task, []).append({"comment_id": cid, "body": text, "author": WRITER_ACTOR})
        if self.record:
            self.records[cid] = {"task": task, "principal": dict(WRITER), "notice_digest": r.notice_digest(text)}
        return cid

    def add(self, task, body, author, *, record_principal=None, seq=None):
        cid = "x%03d" % (len(self.comments_by_task.get(task, [])) + 1)
        self.comments_by_task.setdefault(task, []).append({"comment_id": cid, "body": body, "author": author})
        if record_principal is not None:
            self.records[cid] = {"task": task, "principal": dict(record_principal), "notice_digest": r.notice_digest(body)}
        return cid

    def verify(self, comment, *, task, principal, notice_seq, notice_digest):
        rec = self.records.get(comment["comment_id"])
        return bool(rec) and rec["task"] == task and rec["principal"] == principal and rec["notice_digest"] == notice_digest


def heartbeat(age=10.0, **extra):
    doc = {"schema_version": 1, "written_at": NOW - age, "registrations": ["reg-aaaaaaaaaaaa"],
           "folders": {}, "catch_up_complete": True, "accounts": {}, "unknown_kind_refused": 0}
    doc.update(extra)
    return doc


# ---------------------------------------------------------------- 7.1 / 7.5 spool

class SpoolFile(Dir):
    def spool(self):
        return s.FileSpool(self.root / "lane-file-ops" / "kittrial")

    def test_lines_are_closed_objects_with_a_durable_per_project_seq(self):
        sp = self.spool()
        self.assertEqual(sp.spool("unregistered-delivery", "no-registration", lane="zcrev", observed_at=NOW), 1)
        self.assertEqual(sp.spool("ambiguous", "different-task-or-coordinator", lane="zcrev",
                                  registration="reg-aaaaaaaaaaaa", observed_at=NOW), 2)
        again = self.spool()                      # a restart: the next seq is max + 1
        self.assertEqual(again.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW), 3)
        lines = again.lines()
        self.assertEqual([l["seq"] for l in lines], [1, 2, 3])
        self.assertEqual(set(lines[0]), set(s.LINE_KEYS))

    def test_unknown_kind_is_refused_counted_and_never_written(self):
        sp = self.spool()
        with self.assertRaises(s.SpoolRefused):
            sp.spool("free-text-kind", "no-registration", lane="zcrev", observed_at=NOW)
        self.assertEqual(sp.unknown_kind_refused, 1)
        self.assertEqual(self.spool().unknown_kind_refused, 1)     # durable for the heartbeat
        self.assertEqual(sp.lines(), [])

    def test_a_detail_outside_the_kinds_fixed_list_is_refused(self):
        sp = self.spool()
        for kind, detail in (("unregistered-delivery", "DONE-secret-name"), ("roots-pin-mismatch", "no-registration"),
                             ("watcher-absent", "heartbeat stale since 10:00")):
            with self.assertRaises(s.SpoolRefused):
                sp.spool(kind, detail, lane=None, observed_at=NOW)
        self.assertEqual(sp.lines(), [])

    def test_every_v1_kind_has_a_fixed_code_list(self):
        from lane_file_policy import V1_KINDS
        self.assertEqual(set(s.DETAIL_CODES_V1), set(V1_KINDS))
        self.assertEqual(s.DETAIL_CODES_V1["roots-pin-mismatch"], frozenset({"roots-sha-mismatch"}))
        self.assertEqual(s.DETAIL_CODES_V1["helper-pin-mismatch"], frozenset({"helper-sha-mismatch"}))

    def test_a_lane_or_opaque_id_that_could_carry_a_file_name_is_refused(self):
        sp = self.spool()
        for field in ({"lane": "a b"}, {"registration": "DONE-x/../y"}, {"folder_identity": "x" * 200}):
            kw = dict(lane="zcrev", observed_at=NOW)
            kw.update(field)
            with self.assertRaises(s.SpoolRefused):
                sp.spool("unregistered-delivery", "no-registration", **kw)

    def test_once_key_reports_a_hit_once_until_its_episode_ends(self):
        sp = self.spool()
        key = ("unregistered-delivery", "dir-1", "DONE-x", "ino-5")
        self.assertEqual(sp.spool("unregistered-delivery", "not-in-expect", lane="zcrev", observed_at=NOW, once_key=key), 1)
        self.assertIsNone(self.spool().spool("unregistered-delivery", "not-in-expect", lane="zcrev",
                                             observed_at=NOW, once_key=key))
        sp.end_episode(key)
        self.assertEqual(sp.spool("unregistered-delivery", "not-in-expect", lane="zcrev", observed_at=NOW, once_key=key), 2)

    def test_a_damaged_spool_line_makes_lines_fail_closed(self):
        sp = self.spool()
        sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        with open(sp.path, "a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        with self.assertRaises(s.SpoolUnreadable):
            sp.lines()

    def test_a_spool_line_with_an_extra_field_is_damage(self):
        sp = self.spool()
        with open(sp.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"seq": 1, "kind": "unrouted", "lane": "z", "registration": None,
                                     "folder_identity": None, "detail": "coordinator-without-coordinate",
                                     "observed_at": NOW, "body": "leaked text"}) + "\n")
        with self.assertRaises(s.SpoolUnreadable):
            sp.lines()

    def test_a_spool_write_failure_raises_and_writes_no_seq(self):
        sp = self.spool()
        real = os.write
        def boom(fd, data):
            raise OSError("disk full")
        import unittest.mock as m
        with m.patch("lanefile.spool.os.write", boom):
            with self.assertRaises(OSError):
                sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.assertEqual(sp.lines(), [])
        self.assertEqual(sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW), 1)


# ---------------------------------------------------------------- 7.6 health

class Health(unittest.TestCase):
    REGS = [{"registration": "reg-aaaaaaaaaaaa", "status": "active", "registered_at": NOW - 10_000}]

    def test_fresh_heartbeat_is_healthy(self):
        h = r.health(heartbeat(), self.REGS, NOW)
        self.assertIsNone(h["watcher-absent"])
        self.assertEqual(h["watcher-never-started"], [])

    def test_no_heartbeat_is_watcher_absent(self):
        self.assertEqual(r.health(None, self.REGS, NOW)["watcher-absent"], "heartbeat-missing")

    def test_heartbeat_older_than_600_s_is_absent_and_a_420_s_cycle_is_not(self):
        self.assertEqual(r.health(heartbeat(age=601), self.REGS, NOW)["watcher-absent"], "heartbeat-stale")
        self.assertIsNone(r.health(heartbeat(age=420), self.REGS, NOW)["watcher-absent"])
        self.assertIsNone(r.health(heartbeat(age=600), self.REGS, NOW)["watcher-absent"])

    def test_a_damaged_heartbeat_is_absent_not_healthy(self):
        for bad in ("text", {"written_at": "yesterday"}, {"schema_version": 1}, [1]):
            self.assertEqual(r.health(bad, self.REGS, NOW)["watcher-absent"], "heartbeat-missing", bad)

    def test_never_started_needs_an_active_unlisted_registration_older_than_600_s(self):
        regs = [{"registration": "reg-bbbbbbbbbbbb", "status": "active", "registered_at": NOW - 601},
                {"registration": "reg-cccccccccccc", "status": "active", "registered_at": NOW - 100},
                {"registration": "reg-dddddddddddd", "status": "retired", "registered_at": NOW - 10_000}]
        self.assertEqual(r.health(heartbeat(), regs, NOW)["watcher-never-started"], ["reg-bbbbbbbbbbbb"])

    def test_scan_overdue_after_900_s_and_catch_up_pending(self):
        hb = heartbeat(folders={"f1": {"last_scanned_at": NOW - 901}, "f2": {"last_scanned_at": NOW - 899}},
                       catch_up_complete=False)
        h = r.health(hb, self.REGS, NOW)
        self.assertEqual(h["scan-overdue"], ["f1"])
        self.assertTrue(h["catch-up-pending"])

    def test_a_folder_without_a_readable_scan_time_is_overdue(self):
        hb = heartbeat(folders={"f1": {"last_scanned_at": "soon"}})
        self.assertEqual(r.health(hb, self.REGS, NOW)["scan-overdue"], ["f1"])

    def test_account_stuck_on_two_consecutive_timeouts(self):
        hb = heartbeat(accounts={"codext": {"consecutive_timeouts": 2}, "opusjj": {"consecutive_timeouts": 1}})
        self.assertEqual(r.health(hb, self.REGS, NOW)["account-stuck"], ["codext"])

    def test_heartbeat_round_trip_is_atomic_and_validated(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            path = Path(td) / "heartbeat.json"
            self.assertIsNone(r.read_heartbeat(path))
            r.write_heartbeat(path, heartbeat())
            self.assertEqual(r.read_heartbeat(path)["schema_version"], 1)
            path.write_text("{", encoding="utf-8")
            self.assertIsNone(r.read_heartbeat(path))


# ---------------------------------------------------------------- 7.1 / 7.6 the reader

class Reader(Dir):
    REGS = [{"registration": "reg-aaaaaaaaaaaa", "status": "active", "registered_at": NOW - 10_000}]

    def setUp(self):
        super().setUp()
        self.sp = s.FileSpool(self.root / "lane-file-ops" / "kittrial")
        self.route = FakeRoute()
        self.state = self.root / "reader-state"

    def run_reader(self, hb=None, mode="verified", ops_task=OPS_TASK, now=NOW, verify="route"):
        return r.run_reader(spool=self.sp, state_dir=self.state, heartbeat=heartbeat() if hb is None else hb,
                            registrations=self.REGS, now=now, ops_task=ops_task, port=self.route,
                            verify=self.route.verify if verify == "route" else verify,
                            writer_identity=WRITER, mode=mode)

    def notices(self):
        return [c for c in self.route.comments(OPS_TASK) if c["body"].startswith("lane-file ops notice ")]

    def test_the_notice_text_is_fixed_and_carries_no_free_text(self):
        self.assertEqual(r.notice_text(4, "unrouted", "zcrev", "coordinator-without-coordinate"),
                         "lane-file ops notice seq=4 kind=unrouted lane=zcrev: coordinator-without-coordinate")
        self.assertEqual(r.notice_text("R1", "watcher-absent", None, "heartbeat-stale"),
                         "lane-file ops notice seq=R1 kind=watcher-absent lane=-: heartbeat-stale")

    def test_a_spooled_notice_is_posted_once_and_a_second_run_posts_nothing(self):
        self.sp.spool("unregistered-delivery", "no-registration", lane="zcrev", observed_at=NOW)
        board = self.run_reader()
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(board["delivered_seq"], 1)
        self.assertNotIn("ops-undelivered", board["flags"])
        self.run_reader()
        self.assertEqual(len(self.notices()), 1)

    def test_a_text_match_without_a_record_is_not_delivery_and_the_reader_posts_again(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.route.add(OPS_TASK, r.notice_text(1, "unrouted", "zcrev", "coordinator-without-coordinate"), WRITER_ACTOR)
        board = self.run_reader()
        self.assertEqual(self.route.posts, 1)
        self.assertEqual(board["delivered_seq"], 1)
        self.run_reader()
        self.assertEqual(self.route.posts, 1)

    def test_the_same_text_from_another_principal_is_not_delivery(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        other = {"via": "credential", "user_id": "u-james", "agent_id": "agent-other"}
        self.route.add(OPS_TASK, r.notice_text(1, "unrouted", "zcrev", "coordinator-without-coordinate"),
                       WRITER_ACTOR, record_principal=other)
        self.run_reader()
        self.assertEqual(self.route.posts, 1)

    def test_an_existing_authenticated_exact_notice_advances_without_a_post(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.route.add(OPS_TASK, r.notice_text(1, "unrouted", "zcrev", "coordinator-without-coordinate"),
                       WRITER_ACTOR, record_principal=WRITER)
        board = self.run_reader()
        self.assertEqual(self.route.posts, 0)
        self.assertEqual(board["delivered_seq"], 1)

    def test_a_post_whose_record_failed_is_retried_on_the_next_run_and_not_lost(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.route.record = False
        board = self.run_reader()
        self.assertIn("ops-undelivered", board["flags"])
        self.assertEqual(board["delivered_seq"], 0)
        self.route.record = True
        board = self.run_reader()
        self.assertEqual(board["delivered_seq"], 1)

    def test_writer_without_comment_right_keeps_the_spool_and_shows_ops_undelivered(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.route.refuse = True
        board = self.run_reader()
        self.assertIn("ops-undelivered", board["flags"])
        self.assertEqual(len(self.sp.lines()), 1)
        self.route.refuse = False
        self.assertEqual(self.run_reader()["delivered_seq"], 1)

    def test_delivery_keeps_order_and_stops_at_the_first_undelivered_notice(self):
        for _ in range(3):
            self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.route.record = False
        self.run_reader()
        self.assertEqual(self.route.posts, 1)

    def test_a_port_that_raises_anything_is_undelivered_not_a_crash(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)

        class Broken(FakeRoute):
            def comments(self, task):
                raise RuntimeError("route down")
        self.route = Broken()
        board = self.run_reader()
        self.assertIn("ops-undelivered", board["flags"])
        self.assertEqual(board["delivered_seq"], 0)

    def test_a_verifier_that_raises_is_not_delivery(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)

        def boom(comment, **kw):
            raise ValueError("record unreadable")
        board = self.run_reader(verify=boom)
        self.assertEqual(board["delivered_seq"], 0)
        self.assertIn("ops-undelivered", board["flags"])

    def test_no_ops_task_posts_nothing_and_shows_ops_undelivered(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        board = self.run_reader(ops_task=None)
        self.assertEqual(self.route.posts, 0)
        self.assertIn("ops-undelivered", board["flags"])

    def test_production_default_hold_posts_nothing_until_s1_records_exist(self):
        """Q-R4-1 default (b): no verifier, no post; the spool is kept and the board says so."""
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        board = self.run_reader(mode="hold", verify=None)
        self.assertEqual(self.route.posts, 0)
        self.assertIn("ops-undelivered", board["flags"])
        self.assertEqual(r.DEFAULT_MODE, "hold")

    def test_verified_mode_without_a_verifier_refuses_to_post(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        board = self.run_reader(mode="verified", verify=None)
        self.assertEqual(self.route.posts, 0)
        self.assertIn("ops-undelivered", board["flags"])

    def test_an_unknown_kind_line_in_the_spool_file_is_refused_counted_and_never_posted(self):
        with open(self.sp.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"seq": 1, "kind": "made-up", "lane": "zcrev", "registration": None,
                                     "folder_identity": None, "detail": "x", "observed_at": NOW}) + "\n")
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        board = self.run_reader()
        self.assertEqual([c["body"] for c in self.notices()],
                         [r.notice_text(2, "unrouted", "zcrev", "coordinator-without-coordinate")])
        self.assertEqual(board["unknown_kind_refused"], 1)

    def test_an_unreadable_spool_still_delivers_reader_notices_and_flags_it(self):
        with open(self.sp.path, "a", encoding="utf-8") as handle:
            handle.write("garbage\n")
        board = self.run_reader(hb=None or {"bad": 1})
        self.assertIn("ops-spool-unreadable", board["flags"])
        kinds = [c["body"].split(" kind=")[1].split(" ")[0] for c in self.notices()]
        self.assertIn("watcher-absent", kinds)              # the reader's own notices still go

    def test_an_unreadable_reader_state_posts_nothing(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        self.state.mkdir(parents=True)
        (self.state / "reader.json").write_text("{", encoding="utf-8")
        board = self.run_reader()
        self.assertEqual(self.route.posts, 0)
        self.assertIn("ops-reader-state-unreadable", board["flags"])

    def test_a_reader_state_that_cannot_be_saved_is_flagged_not_a_crash(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        with mock.patch.object(r, "_save_state", side_effect=OSError("disk full")):
            board = self.run_reader()
        self.assertIn("ops-reader-state-unreadable", board["flags"])

    def test_watcher_absent_is_posted_once_per_episode_and_resets_when_fresh(self):
        stale = heartbeat(age=700)
        self.run_reader(hb=stale)
        self.run_reader(hb=stale)
        bodies = [c["body"] for c in self.notices()]
        self.assertEqual(bodies, [r.notice_text("R1", "watcher-absent", None, "heartbeat-stale")])
        self.run_reader(hb=heartbeat())                     # fresh: the episode ends
        self.run_reader(hb=stale)                           # a new episode
        self.assertEqual(len(self.notices()), 2)
        self.assertTrue(self.notices()[1]["body"].startswith("lane-file ops notice seq=R2 "))

    def test_watcher_absent_while_ops_task_is_down_is_kept_and_delivered_later(self):
        self.route.refuse = True
        self.run_reader(hb=heartbeat(age=700))
        self.route.refuse = False
        self.run_reader(hb=heartbeat(age=760))
        self.assertEqual(len(self.notices()), 1)

    def test_never_started_and_account_stuck_are_reader_notices_once_each(self):
        regs = [{"registration": "reg-bbbbbbbbbbbb", "status": "active", "registered_at": NOW - 601}]
        hb = heartbeat(registrations=[], accounts={"codext": {"consecutive_timeouts": 3}})
        for _ in range(2):
            r.run_reader(spool=self.sp, state_dir=self.state, heartbeat=hb, registrations=regs, now=NOW,
                         ops_task=OPS_TASK, port=self.route, verify=self.route.verify, writer_identity=WRITER,
                         mode="verified")
        kinds = sorted(c["body"].split(" kind=")[1].split(" ")[0] for c in self.notices())
        self.assertEqual(kinds, ["account-stuck", "watcher-never-started"])

    def test_once_mode_posts_each_notice_once_and_shows_ops_unverified(self):
        """Q-R4-1 option (a), behind the switch."""
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        board = self.run_reader(mode="once", verify=None)
        self.run_reader(mode="once", verify=None)
        self.assertEqual(self.route.posts, 1)
        self.assertIn("ops-unverified", board["flags"])

    def test_a_malformed_writer_identity_posts_nothing(self):
        self.sp.spool("unrouted", "coordinator-without-coordinate", lane="zcrev", observed_at=NOW)
        board = r.run_reader(spool=self.sp, state_dir=self.state, heartbeat=heartbeat(), registrations=self.REGS,
                             now=NOW, ops_task=OPS_TASK, port=self.route, verify=self.route.verify,
                             writer_identity={"via": "credential", "user_id": "u-james"}, mode="verified")
        self.assertEqual(self.route.posts, 0)
        self.assertIn("ops-undelivered", board["flags"])

    def test_an_unknown_mode_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_reader(mode="repost")


# ---------------------------------------------------------------- 7.1 move input for ops_task

class OpsMoveInput(unittest.TestCase):
    def setUp(self):
        self.route = FakeRoute()

    def waiting(self, ack_verify=None):
        return r.ops_waiting(self.route.comments(OPS_TASK), writer_actor=WRITER_ACTOR, writer_identity=WRITER,
                             ops_task=OPS_TASK, ops_coordinator=OPS_COORD, verify=self.route.verify,
                             verify_ack=ack_verify or (lambda c: c["author"] == OPS_COORD and c.get("ack_record")))

    def post_notice(self, seq):
        self.route.post(OPS_TASK, r.notice_text(seq, "unrouted", "zcrev", "coordinator-without-coordinate"))

    def ack(self, author=OPS_COORD, record=True):
        self.route.comments_by_task[OPS_TASK].append({"comment_id": "a1", "body": "seen", "author": author,
                                                      "ack_record": record})

    def test_an_open_notice_puts_the_ops_coordinator_on_the_move_input(self):
        self.post_notice(1)
        self.assertEqual(self.waiting(), frozenset({OPS_COORD}))

    def test_an_authenticated_ack_after_the_notice_clears_it(self):
        self.post_notice(1)
        self.ack()
        self.assertEqual(self.waiting(), frozenset())
        self.post_notice(2)
        self.assertEqual(self.waiting(), frozenset({OPS_COORD}))

    def test_an_ack_without_a_record_does_not_clear(self):
        self.post_notice(1)
        self.ack(record=False)
        self.assertEqual(self.waiting(), frozenset({OPS_COORD}))

    def test_the_writers_own_posts_and_other_actors_never_clear(self):
        self.post_notice(1)
        self.ack(author=WRITER_ACTOR)
        self.ack(author="someone-else")
        self.assertEqual(self.waiting(ack_verify=lambda c: True), frozenset({OPS_COORD}))

    def test_a_writer_post_never_clears_even_when_the_writer_shares_the_ops_coordinators_activity(self):
        # The ops coordinator is a sub-label of the writer actor, so the coordinator check alone would let the
        # writer's own post through: the writer check must refuse it first.
        coord = WRITER_ACTOR + "/ops"
        self.post_notice(1)
        self.route.comments_by_task[OPS_TASK].append({"comment_id": "w1", "body": "seen", "author": WRITER_ACTOR})
        self.assertEqual(r.ops_waiting(self.route.comments(OPS_TASK), writer_actor=WRITER_ACTOR,
                                       writer_identity=WRITER, ops_task=OPS_TASK, ops_coordinator=coord,
                                       verify=self.route.verify, verify_ack=lambda c: True), frozenset({coord}))

    def test_a_notice_text_without_a_record_opens_nothing(self):
        self.route.add(OPS_TASK, r.notice_text(1, "unrouted", "zcrev", "coordinator-without-coordinate"), WRITER_ACTOR)
        self.assertEqual(self.waiting(), frozenset())

    def test_a_notice_verifier_that_raises_opens_nothing(self):
        self.post_notice(1)

        def boom(comment, **kw):
            raise OSError("record unreadable")
        self.assertEqual(r.ops_waiting(self.route.comments(OPS_TASK), writer_actor=WRITER_ACTOR,
                                       writer_identity=WRITER, ops_task=OPS_TASK, ops_coordinator=OPS_COORD,
                                       verify=boom, verify_ack=None), frozenset())

    def test_an_ack_verifier_that_raises_clears_nothing(self):
        self.post_notice(1)
        self.ack()

        def boom(comment):
            raise OSError("record unreadable")
        self.assertEqual(self.waiting(ack_verify=boom), frozenset({OPS_COORD}))

    def test_a_malformed_writer_identity_opens_nothing_even_with_a_permissive_verifier(self):
        self.post_notice(1)
        self.assertEqual(r.ops_waiting(self.route.comments(OPS_TASK), writer_actor=WRITER_ACTOR,
                                       writer_identity={"via": "credential", "user_id": "u-james"},
                                       ops_task=OPS_TASK, ops_coordinator=OPS_COORD,
                                       verify=lambda c, **k: True, verify_ack=None), frozenset())

    def test_production_default_verifiers_open_nothing_and_clear_nothing(self):
        self.post_notice(1)
        self.assertEqual(r.ops_waiting(self.route.comments(OPS_TASK), writer_actor=WRITER_ACTOR,
                                       writer_identity=WRITER, ops_task=OPS_TASK, ops_coordinator=OPS_COORD,
                                       verify=None, verify_ack=None), frozenset())


if __name__ == "__main__":
    unittest.main()
