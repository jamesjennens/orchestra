"""kittrial-5bb.678 round 4, PLAN-678-r7 5.4 and 6.3-6.7 (tests 11.4), and the Q-R3-3 condition.

Lane-file events come from a real journal (lanefile.writer) under the build's scratch and real native-shaped comments
on export rows. The writer actor is deployment configuration (G6), set here with a patch. Acknowledgement needs the 6.2
authority record, deferred to S1 (decision .696): tests that clear an event pass an injected record check; production
passes none, so nothing clears.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import client  # noqa: E402
import http_service  # noqa: E402
import lanes  # noqa: E402
import waiting  # noqa: E402
import work  # noqa: E402
from lanefile import routing  # noqa: E402
from lanefile import writer as w  # noqa: E402
import test_lanes  # noqa: E402
from test_briefing import rows as briefing_rows, TASK  # noqa: E402

SCRATCH = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()
WRITER = "lane-file-watch"
X = "coord-x"
Y = "coord-y"


class Project(unittest.TestCase):
    """A project directory with an event journal, and a patch that names the writer actor."""

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.project = Path(self._td.name) / "trial"
        self.project.mkdir()
        self.journal = w.Journal(self.project / ".lane-file-events")
        patch = mock.patch.object(routing, "WRITER_ACTOR", WRITER)
        patch.start()
        self.addCleanup(patch.stop)
        self.seq = 0

    def tearDown(self):
        self._td.cleanup()

    def event(self, row, coordinator=X, name="DONE-x", lane="zcrev", commit=True):
        """Intent, the writer's comment on the row, commit: the 5.2 order."""
        self.seq += 1
        payload = w.build_payload(task=row["id"], coordinator=coordinator, registration="reg-aaaaaaaaaaaa",
                                  generation=1, seq=self.seq, writer=WRITER, lane=lane,
                                  body={"kind": "new", "name": name, "sha256": "ab" * 32, "identity": None,
                                        "attention": True, "cause": None, "group": "deliverable"})
        event = self.journal.write_intent(payload, written_at="t", observed_at="t")
        if not commit:
            return event
        comments = row.setdefault("comments", [])
        cid = "lfw-%d" % self.seq
        comments.append({"id": cid, "text": w.comment_body(payload), "author": WRITER,
                         "created_at": "2026-09-15T11:00:00Z"})
        entry = self.journal.read_entry(event)
        entry.update(state="committed", comment_id=cid, native_order=len(comments) - 1)
        self.journal._write_intent_state(event, entry)
        return event

    def ack(self, row, author, cid="ack-1"):
        row["comments"].append({"id": cid, "text": "seen", "author": author, "created_at": "2026-09-15T11:30:00Z"})

    def waiting_of(self, rows, ack_verify=None):
        found, _ = routing.lane_file_waiting(self.project, rows, ack_verify=ack_verify,
                                             holds_coordinate=lambda c: c in (X, Y))
        return found


# ---------------------------------------------------------------------------------------------- 6.3 decision

class MoveDecision(unittest.TestCase):
    def test_default_output_is_unchanged_for_every_state(self):
        for state in ("none", "awaiting-review", "changes-requested", "approved", "integrated", "error", None):
            with self.subTest(state=state):
                self.assertEqual(work.move_decision(state, TASK, True, assignee="a"),
                                 work.move_decision(state, TASK, True, assignee="a", caller=X, waiting_coordinators=()))

    def test_the_named_coordinator_is_told_you(self):
        self.assertEqual(work.move_decision("none", TASK, False, assignee="a", caller=X,
                                            waiting_coordinators={X: {"event_id": "e1"}})[0::2], ("you", "coordinator"))

    def test_a_sub_label_of_the_named_coordinator_is_you_by_same_activity_actor(self):
        self.assertEqual(work.move_decision("none", TASK, False, caller=X + "/sub", waiting_coordinators=[X])[0], "you")

    def test_another_caller_or_no_caller_reads_coordinator(self):
        for caller in ("someone", None, "coord"):        # "coord" is a text prefix of coord-x, not a sub-label
            self.assertEqual(work.move_decision("none", TASK, True, assignee="a", caller=caller,
                                                waiting_coordinators=[X])[0], "coordinator", caller)

    def test_closed_task_keeps_the_closed_sentence(self):
        move = work.move_decision("integrated", TASK, True, closed=True, caller=X, waiting_coordinators=[X])
        self.assertIn("closed", move[1])

    def test_an_applying_followon_wins(self):
        followon = {"applies": True}
        move = work.move_decision("integrated", TASK, True, assignee="a", followon=followon, caller=X,
                                  waiting_coordinators=[X])
        self.assertEqual(move[2], "assignee")

    def test_the_event_wins_over_a_pending_assignee_comment(self):
        move = work.move_decision("awaiting-review", TASK, True, assignee="a", comment_pending=True, caller="a",
                                  waiting_coordinators=[X])
        self.assertEqual((move[0], move[2]), ("coordinator", "coordinator"))

    def test_the_text_names_the_event_and_coordinator_not_a_body(self):
        text = work.move_decision("none", TASK, True, caller=None, waiting_coordinators={
            X: {"lane": "zcrev", "name": "DONE-dge3plan", "sha256": "ab" * 32}})[1]
        self.assertIn("lane zcrev reported DONE-dge3plan (sha256 abababababab...)", text)
        self.assertIn("the next move is %s's" % X, text)

    def test_review_move_passes_the_caller_and_the_coordinators(self):
        self.assertEqual(work.review_move("none", TASK, True, caller=X, waiting_coordinators=[X])[0], "you")


# ---------------------------------------------------------------------------------------------- 5.3 / 5.4 reader

class Reader(Project):
    def test_an_open_event_names_its_coordinator(self):
        data = briefing_rows()
        event = self.event(data[0])
        found = self.waiting_of(data)
        self.assertEqual(list(found[TASK]), [X])
        self.assertEqual(found[TASK][X]["event_ids"], [event])

    def test_no_writer_actor_counts_nothing(self):
        data = briefing_rows()
        self.event(data[0])
        with mock.patch.object(routing, "WRITER_ACTOR", None):
            self.assertEqual(routing.lane_file_waiting(self.project, data, holds_coordinate=lambda c: True)[0], {})

    def test_an_intent_without_commit_has_no_effect(self):
        data = briefing_rows()
        self.event(data[0], commit=False)
        self.assertEqual(self.waiting_of(data), {})

    def test_a_comment_body_that_differs_from_the_journal_has_no_effect(self):
        data = briefing_rows()
        self.event(data[0])
        data[0]["comments"][-1]["text"] += " edited"
        self.assertEqual(self.waiting_of(data), {})

    def test_a_moved_comment_has_no_effect(self):
        data = briefing_rows()
        self.event(data[0])
        data[0]["comments"].insert(0, {"id": "early", "text": "x", "author": "a", "created_at": "2026-09-15T00:00:00Z"})
        self.assertEqual(self.waiting_of(data), {})

    def test_a_raw_comment_with_the_prefix_and_no_journal_has_no_effect(self):
        data = briefing_rows()
        data[0]["comments"].append({"id": "forged", "text": w.PREFIX + "{}", "author": WRITER,
                                    "created_at": "2026-09-15T11:00:00Z"})
        self.assertEqual(self.waiting_of(data), {})

    def test_a_damaged_journal_gives_no_events_and_says_so(self):
        data = briefing_rows()
        self.event(data[0])
        (self.journal.directory / "junk.txt").write_text("x", encoding="utf-8")
        found, diagnostics = routing.lane_file_waiting(self.project, data, holds_coordinate=lambda c: True)
        self.assertEqual(found, {})
        self.assertTrue(diagnostics["journal-unreadable"])

    def test_no_comment_acknowledges_until_s1_records_exist(self):
        data = briefing_rows()
        self.event(data[0])
        self.ack(data[0], X)
        found, diagnostics = routing.lane_file_waiting(self.project, data, holds_coordinate=lambda c: True)
        self.assertIn(X, found[TASK])
        self.assertTrue(diagnostics["ack-unverified"])

    def test_an_authenticated_ack_after_the_event_clears_that_coordinators_events(self):
        data = briefing_rows()
        self.event(data[0])
        self.ack(data[0], X)
        self.assertEqual(self.waiting_of(data, ack_verify=lambda c, **k: True), {})

    def test_an_ack_before_the_event_does_not_clear_it(self):
        data = briefing_rows()
        self.ack(data[0], X, cid="early-ack")
        self.event(data[0])
        self.assertIn(X, self.waiting_of(data, ack_verify=lambda c, **k: True)[TASK])

    def test_a_writer_or_other_coordinator_comment_never_acknowledges(self):
        data = briefing_rows()
        self.event(data[0])
        self.ack(data[0], WRITER, cid="w")
        self.ack(data[0], Y, cid="y")
        self.assertIn(X, self.waiting_of(data, ack_verify=lambda c, **k: True)[TASK])

    def test_the_writers_own_comment_never_acknowledges_even_when_the_coordinator_shares_its_activity(self):
        coord = WRITER + "/coord"
        data = briefing_rows()
        self.event(data[0], coordinator=coord)
        self.ack(data[0], WRITER, cid="w")
        found, _ = routing.lane_file_waiting(self.project, data, ack_verify=lambda c, **k: True,
                                             holds_coordinate=lambda c: True)
        self.assertIn(coord, found[TASK])

    def test_an_event_whose_payload_names_another_writer_has_no_effect(self):
        data = briefing_rows()
        self.event(data[0])
        with mock.patch.object(routing, "WRITER_ACTOR", "another-writer"):
            found, _ = routing.lane_file_waiting(self.project, data, holds_coordinate=lambda c: True)
        self.assertEqual(found, {})

    def test_an_ack_whose_record_check_raises_does_not_clear(self):
        data = briefing_rows()
        self.event(data[0])
        self.ack(data[0], X)

        def boom(c, **k):
            raise OSError("record unreadable")
        self.assertIn(X, self.waiting_of(data, ack_verify=boom)[TASK])

    def test_two_coordinators_are_acknowledged_separately(self):
        data = briefing_rows()
        self.event(data[0], coordinator=X, name="BLOCKED-a.md")
        self.event(data[0], coordinator=Y, name="DONE-x")
        self.ack(data[0], X)
        found = self.waiting_of(data, ack_verify=lambda c, **k: True)
        self.assertEqual(list(found[TASK]), [Y])

    def test_blocked_then_done_for_one_coordinator_stays_open_with_both_ids(self):
        data = briefing_rows()
        first = self.event(data[0], name="BLOCKED-a.md")
        second = self.event(data[0], name="DONE-x")
        self.assertEqual(self.waiting_of(data)[TASK][X]["event_ids"], sorted([first, second]))

    def test_a_closed_task_carries_no_events(self):
        data = briefing_rows()
        self.event(data[0])
        data[0]["status"] = "closed"
        self.assertEqual(self.waiting_of(data), {})


# ---------------------------------------------------------------------------------------------- 6.4 / 6.5 sites

class CallSites(Project):
    """One fixture task with an open event for X, through every call site that is reachable without a service."""

    def setUp(self):
        super().setUp()
        self.data = briefing_rows()
        self.data[0]["assignee"] = "alice/session"
        self.event(self.data[0])

    @staticmethod
    def coordinates(who):
        return who in (X, Y)

    def item(self, page):
        return [i for i in page["items"] if i["task"] == TASK][0]

    def test_work_queue_named_coordinator_is_you_and_carries_the_events(self):
        page = work.queue(self.data, X, ["--owner", X], journal=self.project, comment_authority=self.coordinates)
        item = self.item(page)
        self.assertEqual((item["whose_move"], item["next_actor"]), ("you", "coordinator"))
        self.assertIn(X, item["lane_file_waiting"])

    def test_work_queue_mine_admits_the_named_coordinator_only(self):
        page = work.queue(self.data, X, ["--mine"], journal=self.project, comment_authority=self.coordinates)
        self.assertEqual([i["task"] for i in page["items"]], [TASK])
        other = work.queue(self.data, Y, ["--mine"], journal=self.project, comment_authority=self.coordinates)
        self.assertEqual([i["task"] for i in other["items"]], [])

    def test_work_queue_unnamed_reader_reads_coordinator(self):
        item = self.item(work.queue(self.data, "alice/session", ["--mine"], journal=self.project,
                                         comment_authority=self.coordinates))
        self.assertEqual((item["whose_move"], item["next_actor"]), ("coordinator", "coordinator"))

    def test_work_queue_without_a_journal_is_unchanged(self):
        with_journal_off = self.item(work.queue(self.data, "alice/session", ["--mine"]))
        self.assertNotIn("lane_file_waiting", with_journal_off)
        self.assertNotEqual(with_journal_off["next_actor"], "coordinator")

    def test_lane_board_never_says_you_for_a_lane_file_event(self):
        rows = [test_lanes.task("t1", test_lanes.A)]
        self.event(rows[0])
        result = test_lanes.board(rows, test_lanes.A, None, journal=self.project, comment_authority=self.coordinates)
        _lane, entry = test_lanes.entry_of(result, "t1")
        self.assertEqual((entry["whose_move"], entry["next_actor"]), ("coordinator", "coordinator"))

    def test_lane_board_held_task_with_caller_none(self):
        entry = lanes.held_task(test_lanes.task("t1", X), "t1", X, test_lanes.NOW, 900,
                                review={"review_state": "none"}, lane_file={X: {"event_id": "e"}})
        self.assertEqual(entry["whose_move"], "coordinator")

    def test_http_holder_move_names_the_holder(self):
        self.assertEqual(http_service.holder_move("open", TASK, X, "none", 0, None,
                                                  lane_file_waiting={X: {"event_id": "e"}})[0], "you")
        self.assertEqual(http_service.holder_move("open", TASK, "alice/session", "none", 0, None,
                                                  lane_file_waiting={X: {"event_id": "e"}})[0], "coordinator")

    def test_http_own_queue_tasks_reads_the_row_field(self):
        # The holder is not the named coordinator: without the event it is the holder's own move ("you"); with it,
        # the coordinator's.
        queue = {"items": [{"id": TASK, "status": "open", "assignee": "alice/session", "review_state": "none",
                            "open_requests": 0, "lane_file_waiting": {X: {"event_id": "e"}}}]}
        tasks = http_service.own_queue_tasks(queue, "alice/session")["tasks"]
        self.assertEqual((tasks[0]["whose_move"], tasks[0]["next_actor"]), ("coordinator", "coordinator"))


# ---------------------------------------------------------------------------------------------- 6.6 / 6.7 wait

class CoordinatorWait(unittest.TestCase):
    ITEM = {"task": TASK, "status": "open", "review_state": "none", "whose_move": "coordinator",
            "next_actor": "coordinator"}

    def view(self, viewer, ids=("e1",), engine=waiting):
        lane_file = {TASK: {X: {"event_id": ids[0], "event_ids": list(ids)}}} if ids else {}
        return engine.coordinator_view([dict(self.ITEM)], {}, lane_file=lane_file, viewer=viewer)

    def rows(self, view):
        return [r for r in view["triggers"]["checkpoint-to-coordinator"] if r.get("lane_file_event_ids")]

    def test_the_named_coordinator_gets_a_row_for_a_task_with_no_held_lane_row(self):
        rows = self.rows(self.view(X))
        self.assertEqual([(r["task"], r["lane_file_event_ids"]) for r in rows], [(TASK, ["e1"])])

    def test_another_coordinator_and_no_viewer_get_nothing_and_keep_their_fingerprint(self):
        quiet = waiting.coordinator_view([dict(self.ITEM)], {})
        for viewer in (Y, None):
            view = self.view(viewer)
            self.assertEqual(self.rows(view), [])
            self.assertEqual(view["fingerprint"], quiet["fingerprint"])

    def test_a_new_event_id_changes_only_the_named_coordinators_fingerprint(self):
        self.assertNotEqual(self.view(X, ("e1",))["fingerprint"], self.view(X, ("e1", "e2"))["fingerprint"])
        self.assertEqual(self.view(Y, ("e1",))["fingerprint"], self.view(Y, ("e1", "e2"))["fingerprint"])

    def test_with_no_event_the_fingerprint_is_the_one_it_had_before(self):
        before = waiting.coordinator_view([dict(self.ITEM)], {})["fingerprint"]
        self.assertEqual(self.view(X, ids=())["fingerprint"], before)

    def test_the_fingerprint_with_the_id_differs_from_without(self):
        self.assertNotEqual(self.view(X)["fingerprint"], self.view(X, ids=())["fingerprint"])

    def test_queue_item_field_is_the_default_source(self):
        item = dict(self.ITEM, lane_file_waiting={X: {"event_id": "e1", "event_ids": ["e1"]}})
        view = waiting.coordinator_view([item], {}, viewer=X)
        self.assertEqual(len(self.rows(view)), 1)

    def test_the_held_entry_rule_is_unchanged_for_rows_without_lane_file_fields(self):
        lanes_payload = {"items": [{"lane": "l", "actor": "a", "held": [{"task": "t9", "waiting_on": "coordinator"}]}]}
        self.assertEqual(waiting.coordinator_view([], lanes_payload),
                         waiting.coordinator_view([], lanes_payload, lane_file={}, viewer=X))

    def test_the_inlined_client_copy_answers_the_same(self):
        for viewer in (X, Y, None):
            self.assertEqual(self.view(viewer), self.view(viewer, engine=client._InlineWait))


# ---------------------------------------------------------------------------------------------- Q-R3-3

class ServerSetsTheAuthor(unittest.TestCase):
    """ANSWERS-678-build-r3 Q-R3-3: the stored author is the server's, never the body's."""

    def test_endpoint_backend_ignores_a_payload_actor_on_tasks_comment(self):
        backend = http_service.EndpointBackend.__new__(http_service.EndpointBackend)
        principal = mock.Mock(actor="alice-actor", user_id="u-alice")
        self.assertEqual(backend._run_actor("tasks.comment", {"actor": "admin", "text": "x"}, principal), "alice-actor")

    def test_other_routes_keep_their_server_bound_payload_actor(self):
        backend = http_service.EndpointBackend.__new__(http_service.EndpointBackend)
        principal = mock.Mock(actor="alice-actor", user_id="u-alice")
        self.assertEqual(backend._run_actor("tasks.update", {"actor": "alice-actor/sub"}, principal),
                         "alice-actor/sub")


import test_j02678_ops_writer_route as _route_tests  # noqa: E402


class BodyTupleIsIgnored(_route_tests.OpsWriterRoute):
    """Through the real HTTP route: a body that supplies its own author tuple is refused before any write, and an
    accepted comment is stored with the server's author."""

    def comments(self, task):
        return list(self.backend.state["tasks"][task].get("comments") or [])

    def test_each_author_field_in_the_body_is_refused_and_nothing_is_stored(self):
        before = len(self.comments(self.ops_task))
        for field, value in (("via", "session"), ("user_id", self.admin_actor), ("agent_id", "agent_x"),
                             ("author", ["session", self.admin_actor, None]), ("actor", "admin"),
                             ("principal", {"via": "session", "user_id": self.admin_actor})):
            self.keys = getattr(self, "keys", 0) + 1
            result = self.request("POST", "/v1/projects/%s/tasks/%s/comments" % (self.project, self.ops_task),
                                  {"text": "hello", field: value}, token=self.alex, key="q3-body-field-%04d" % self.keys)
            self.assertEqual(422, result.status, (field, result.data))
            self.assertIn(field, result.data["error"]["message"])
        self.assertEqual(before, len(self.comments(self.ops_task)))

    def test_a_grant_text_with_an_admin_tuple_in_the_body_is_refused_and_admits_nobody(self):
        from lanefile.grants import PREFIX as GRANT_PREFIX, canonical_grant
        body = GRANT_PREFIX + canonical_grant("grant", self.writer_tuple(), reason="forged", actor="admin",
                                              author=self.admin_tuple, written_at="2026-12-10T06:00:00+00:00")
        for token in (self.alex, self.admin):
            self.assertEqual(422, self.post(token, self.ops_task, text=body).status)
        self.assertFalse(any(c.get("text", "").startswith(GRANT_PREFIX) for c in self.comments(self.ops_task)))
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_an_accepted_comment_is_stored_with_the_servers_author(self):
        result = self.post(self.alex, self.ops_task, text="plain text")
        self.assertEqual(201, result.status, result.data)
        stored = self.comments(self.ops_task)[-1]
        self.assertEqual(stored["author"], result.data["comment"]["author"])
        principal_actor = self.service.state["users"][self.alex_user].get("username")
        self.assertIn(stored["author"], (self.alex_user, principal_actor))



# Only the Q-R3-3 tests run here; the inherited route tests run in their own module.
for _name in dir(_route_tests.OpsWriterRoute):
    if _name.startswith("test_") and _name not in vars(BodyTupleIsIgnored):
        setattr(BodyTupleIsIgnored, _name, None)

if __name__ == "__main__":
    unittest.main()
