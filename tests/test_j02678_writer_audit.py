"""kittrial-5bb.678 round 4: the section 5 audit of the trusted writer (lanefile/writer.py) against PLAN-678-r7.

Each test pins one gap the audit found (REPORT-678-build-r4, writer audit table):
A1 5.2:  intent and commit, and 5.5 reconciliation, run under the project's coordination lock (endpoint.py
         held_coordination_lock, exclusive).
A2 5.2:  an interrupted atomic write leaves no stray file in the journal directory, so the 5.3 reader stays readable.
A3 5.5:  every intent is reconciled once on start and on each tick (reconcile_all); a second pass posts nothing.
A4 5.3:  an event whose coordinator no longer holds `coordinate` is `unrouted` at read time, with no move.
A5 5.3:  a damaged journal raises one `journal-unreadable` notice on the ops spool per episode.
A6 5.2B: the in-process comment port over the kit's native run path (briefing.py save_checkpoint pattern).
"""
import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lanefile import routing
from lanefile import spool as sp
from lanefile import writer as w

SCRATCH = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()
WRITER = "lane-file-watch"
TASK = "kittrial-5bb.678"


class FakePort:
    def __init__(self):
        self.export = []
        self.posts = 0

    def comments(self, task):
        return [dict(c, native_order=i) for i, c in enumerate(self.export) if c["task"] == task]

    def post(self, task, body, author):
        self.posts += 1
        cid = "c%03d" % (len(self.export) + 1)
        self.export.append({"comment_id": cid, "task": task, "body": body, "author": author})
        return cid, len(self.export) - 1


def payload(seq=1, coordinator="coord-x", task=TASK):
    return w.build_payload(task=task, coordinator=coordinator, registration="reg-aaaaaaaaaaaa", generation=1,
                           seq=seq, writer=WRITER, lane="zcrev",
                           body={"kind": "new", "name": "DONE-%d" % seq, "sha256": "ab" * 32, "identity": None,
                                 "attention": True, "cause": None, "group": "deliverable"})


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.project = Path(self._td.name) / "trial"
        self.project.mkdir()
        self.journal = w.Journal(self.project / ".lane-file-events")

    def tearDown(self):
        self._td.cleanup()

    def lock_is_held(self):
        with open(self.project / ".coordination.lock", "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(other, fcntl.LOCK_UN)
            return False


class ProjectLock(Base):
    def test_the_intent_is_written_under_the_exclusive_project_lock(self):
        seen = []
        real = w.Journal._write_atomic

        def spy(journal, path, data):
            seen.append(self.lock_is_held())
            return real(journal, path, data)
        with mock.patch.object(w.Journal, "_write_atomic", spy):
            self.journal.write_intent(payload(), written_at="t", observed_at="t")
        self.assertEqual(seen, [True])

    def test_the_comment_and_commit_of_a_reconcile_are_under_the_lock(self):
        event = self.journal.write_intent(payload(), written_at="t", observed_at="t")
        seen = []
        port = FakePort()
        real_post = port.post

        def post(task, body, author):
            seen.append(("post", self.lock_is_held()))
            return real_post(task, body, author)
        port.post = post
        real = w.Journal._write_atomic

        def spy(journal, path, data):
            seen.append(("write", self.lock_is_held()))
            return real(journal, path, data)
        with mock.patch.object(w.Journal, "_write_atomic", spy):
            self.journal.reconcile(port, event, WRITER, TASK)
        self.assertEqual(seen, [("post", True), ("write", True)])

    def test_the_lock_is_released_after_a_failed_write(self):
        with mock.patch.object(w.Journal, "_write_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.journal.write_intent(payload(), written_at="t", observed_at="t")
        self.assertFalse(self.lock_is_held())


class AtomicWrite(Base):
    def test_an_interrupted_write_leaves_the_journal_readable(self):
        self.journal.write_intent(payload(1), written_at="t", observed_at="t")
        with mock.patch("lanefile.writer.os.replace", side_effect=OSError("crash before rename")):
            with self.assertRaises(OSError):
                self.journal.write_intent(payload(2), written_at="t", observed_at="t")
        self.assertEqual(sorted(p.name for p in self.journal.directory.iterdir()),
                         [w.event_id(payload(1)) + ".json"])
        self.assertEqual(len(self.journal.entries()), 1)
        _events, _diag, unreadable = w.lane_file_open(self.journal, TASK, FakePort(), WRITER)
        self.assertFalse(unreadable)

    def test_a_stale_temp_file_from_an_old_crash_does_not_break_the_next_write(self):
        tmpdir = self.project / ".lane-file-events.tmp"
        tmpdir.mkdir(exist_ok=True)
        (tmpdir / (w.event_id(payload(1)) + ".json.tmp")).write_bytes(b"half")
        self.journal.write_intent(payload(1), written_at="t", observed_at="t")
        self.assertEqual(self.journal.read_entry(w.event_id(payload(1)))["state"], "intent")

    def test_the_entry_is_not_written_through_a_symlinked_temp_name(self):
        tmpdir = self.project / ".lane-file-events.tmp"
        tmpdir.mkdir(exist_ok=True)
        target = self.project / "elsewhere"
        os.symlink(target, tmpdir / (w.event_id(payload(1)) + ".json.tmp"))
        self.journal.write_intent(payload(1), written_at="t", observed_at="t")
        self.assertFalse(target.exists())


class ReconcileAll(Base):
    def test_every_intent_is_reconciled_once_and_a_second_pass_posts_nothing(self):
        for seq in (1, 2, 3):
            self.journal.write_intent(payload(seq), written_at="t", observed_at="t")
        port = FakePort()
        done = self.journal.reconcile_all(port, WRITER)
        self.assertEqual(len(done), 3)
        self.assertEqual(port.posts, 3)
        self.assertEqual({e["state"] for e in self.journal.entries().values()}, {"committed"})
        self.assertEqual(self.journal.reconcile_all(port, WRITER), [])
        self.assertEqual(port.posts, 3)

    def test_a_failure_on_one_intent_does_not_stop_the_others_and_it_is_retried(self):
        for seq in (1, 2):
            self.journal.write_intent(payload(seq), written_at="t", observed_at="t")
        port = FakePort()
        real = port.post
        calls = {"n": 0}

        def flaky(task, body, author):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("route down")
            return real(task, body, author)
        port.post = flaky
        done = self.journal.reconcile_all(port, WRITER)
        self.assertEqual(len(done), 1)
        port.post = real
        self.assertEqual(len(self.journal.reconcile_all(port, WRITER)), 1)
        self.assertEqual(port.posts, 2)

    def test_reconcile_all_on_a_damaged_journal_raises_and_posts_nothing(self):
        (self.journal.directory / "junk").write_text("x", encoding="utf-8")
        port = FakePort()
        with self.assertRaises(w.JournalUnreadable):
            self.journal.reconcile_all(port, WRITER)
        self.assertEqual(port.posts, 0)


class Unrouted(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(routing, "WRITER_ACTOR", WRITER)
        patch.start()
        self.addCleanup(patch.stop)

    def row_with_event(self):
        port = FakePort()
        event = self.journal.write_intent(payload(), written_at="t", observed_at="t")
        self.journal.reconcile(port, event, WRITER, TASK)
        comments = [{"id": c["comment_id"], "text": c["body"], "author": c["author"]} for c in port.export]
        return {"id": TASK, "status": "open", "comments": comments}

    def test_a_coordinator_who_lost_coordinate_is_unrouted_with_no_move(self):
        row = self.row_with_event()
        found, diagnostics = routing.lane_file_waiting(self.project, [row], holds_coordinate=lambda c: False)
        self.assertEqual(found, {})
        self.assertEqual(diagnostics["unrouted"], [[TASK, "coord-x"]])

    def test_a_coordinate_check_that_raises_is_unrouted(self):
        row = self.row_with_event()

        def boom(c):
            raise OSError("membership unreadable")
        found, diagnostics = routing.lane_file_waiting(self.project, [row], holds_coordinate=boom)
        self.assertEqual(found, {})
        self.assertEqual(diagnostics["unrouted"], [[TASK, "coord-x"]])

    def test_no_coordinate_check_routes_nothing(self):
        row = self.row_with_event()
        self.assertEqual(routing.lane_file_waiting(self.project, [row])[0], {})

    def test_a_coordinator_who_holds_coordinate_is_routed(self):
        row = self.row_with_event()
        found, _ = routing.lane_file_waiting(self.project, [row], holds_coordinate=lambda c: c == "coord-x")
        self.assertIn("coord-x", found[TASK])


class JournalNotice(Base):
    def test_a_damaged_journal_spools_one_notice_per_episode(self):
        spool = sp.FileSpool(self.project / "ops")
        (self.journal.directory / "junk").write_text("x", encoding="utf-8")
        for _ in range(3):
            self.assertTrue(w.check_and_report(self.journal, spool, observed_at=1.0))
        self.assertEqual([(l["kind"], l["detail"]) for l in spool.lines()], [("journal-unreadable", "journal-damaged")])
        (self.journal.directory / "junk").unlink()
        self.assertFalse(w.check_and_report(self.journal, spool, observed_at=2.0))
        (self.journal.directory / "junk").write_text("x", encoding="utf-8")
        self.assertTrue(w.check_and_report(self.journal, spool, observed_at=3.0))
        self.assertEqual(len(spool.lines()), 2)

    def test_a_spool_that_fails_still_reports_unreadable(self):
        (self.journal.directory / "junk").write_text("x", encoding="utf-8")

        class Broken:
            def spool(self, *a, **k):
                raise OSError("disk full")
        self.assertTrue(w.check_and_report(self.journal, Broken(), observed_at=1.0))


class NativePort(unittest.TestCase):
    def setUp(self):
        self.comments = [{"id": 11, "text": "first", "author": "alice"}]
        self.calls = []

    def bd_run(self, argv):
        self.calls.append(list(argv))
        if argv[:2] == ["comments", "add"]:
            self.comments.append({"id": 12, "text": argv[3], "author": WRITER})
            return json.dumps({"id": 12, "text": argv[3], "author": WRITER})
        if argv[0] == "show":
            return json.dumps([{"id": argv[1], "comments": self.comments}])
        raise AssertionError(argv)

    def test_post_uses_the_internal_run_path_and_returns_the_id_and_export_position(self):
        port = w.RunCommentPort(self.bd_run, WRITER)
        self.assertEqual(port.post(TASK, w.PREFIX + "{}", WRITER), ("12", 1))
        self.assertEqual(self.calls[0], ["comments", "add", TASK, w.PREFIX + "{}", "--json"])

    def test_comments_are_the_tasks_export_in_order(self):
        port = w.RunCommentPort(self.bd_run, WRITER)
        self.assertEqual(port.comments(TASK), [{"comment_id": "11", "body": "first", "author": "alice",
                                                "native_order": 0}])

    def test_a_post_for_another_author_is_refused_before_any_write(self):
        port = w.RunCommentPort(self.bd_run, WRITER)
        with self.assertRaises(ValueError):
            port.post(TASK, "x", "someone-else")
        self.assertEqual(self.calls, [])

    def test_a_stored_author_other_than_the_writer_is_an_error_even_when_the_comment_is_in_the_export(self):
        def run(argv):
            if argv[:2] == ["comments", "add"]:
                return json.dumps({"id": 12, "text": argv[3], "author": "someone-else"})
            return json.dumps([{"id": TASK, "comments": [{"id": 12, "text": "x", "author": "someone-else"}]}])
        with self.assertRaises(ValueError):
            w.RunCommentPort(run, WRITER).post(TASK, "x", WRITER)

    def test_a_post_whose_stored_author_is_not_the_writer_is_an_error(self):
        def run(argv):
            if argv[:2] == ["comments", "add"]:
                return json.dumps({"id": 12, "text": argv[3], "author": "someone-else"})
            return json.dumps([{"id": TASK, "comments": []}])
        with self.assertRaises(ValueError):
            w.RunCommentPort(run, WRITER).post(TASK, "x", WRITER)


if __name__ == "__main__":
    unittest.main()
