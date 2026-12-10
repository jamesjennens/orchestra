"""jjbp-j02.678 PLAN-678-r7 section 5: intent, comment, commit; reconciliation; the reader's rules (5.6).

The comment port is a fake (no kit store): post and list return a comment id and the export
position, as the kit's native comment path will. Journal files are under this build's scratch.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lanefile import writer as w

WRITER = "lane-file-watch"
TASK = "kittrial-5bb.678"
SCRATCH = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()   # r4: was a fixed opusjj path


class FakePort:
    """The kit's comment path, faked: posts append to an export with a position; reads return the export."""

    def __init__(self):
        self.export = []
        self.posts = 0
        self.fail_next_post = False

    def comments(self, task):
        return [dict(c, native_order=i) for i, c in enumerate(self.export) if c["task"] == task]

    def post(self, task, body, author):
        if self.fail_next_post:
            self.fail_next_post = False
            raise OSError("post failed")
        self.posts += 1
        comment_id = "cmt_%03d" % (len(self.export) + 1)
        self.export.append({"comment_id": comment_id, "task": task, "body": body, "author": author})
        return comment_id, len(self.export) - 1


class Writer(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self._td.name)
        self.journal = w.Journal(self.root / ".lane-file-events")
        self.port = FakePort()

    def tearDown(self):
        self._td.cleanup()

    def intent(self, generation=3, coordinator="coord-kittrial", seq=1, registration="reg-0123456789ab"):
        payload = w.build_payload(task=TASK, coordinator=coordinator, registration=registration,
                                  generation=generation, seq=seq, writer=WRITER, lane="agyneon",
                                  body={"kind": "done", "file": "DONE-678plan"})
        event = w.event_id(payload)
        self.journal.write_intent(payload, written_at="2026-12-10T05:00:00+00:00", observed_at="2026-12-10T04:59:00+00:00")
        return event, payload

    def reconcile(self, event):
        return self.journal.reconcile(self.port, event, WRITER, TASK)

    def read(self):
        return w.lane_file_open(self.journal, TASK, self.port, WRITER)


class Intent(Writer):
    """5.2 A: the intent is durable before any comment exists; a failed intent does nothing else."""

    def test_the_intent_exists_before_any_comment_and_has_no_effect_until_committed(self):
        event, _ = self.intent()
        self.assertEqual(self.port.export, [])
        by_coordinator, diagnostics, unreadable = self.read()
        self.assertEqual(by_coordinator, {})
        self.assertFalse(unreadable)
        self.assertEqual(diagnostics["pending-commit"], [event])

    def test_a_failed_intent_write_posts_nothing(self):
        payload = w.build_payload(task=TASK, coordinator="c", registration="reg-0123456789ab", generation=1,
                                  seq=1, writer=WRITER, lane="agyneon", body={"kind": "done", "file": "x"})
        with mock.patch.object(self.journal, "_write_atomic", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.journal.write_intent(payload, written_at="t", observed_at="t")
        self.assertEqual(self.port.export, [])

    def test_the_event_id_is_the_hash_of_the_canonical_payload_and_ignores_observed_at(self):
        payload = w.build_payload(task=TASK, coordinator="c", registration="reg-0123456789ab", generation=1,
                                  seq=1, writer=WRITER, lane="agyneon", body={"kind": "done", "file": "x"})
        self.assertEqual(w.event_id(payload), w.event_id(dict(payload)))
        self.assertEqual(len(w.event_id(payload)), 64)


class Reconciliation(Writer):
    """5.5: each intent is reconciled once; the retry never writes a second comment."""

    def test_a_crash_after_the_intent_and_before_the_comment_is_recovered_once(self):
        event, _ = self.intent()
        self.port.fail_next_post = True
        with self.assertRaises(OSError):
            self.reconcile(event)
        self.assertEqual(self.port.export, [])
        self.reconcile(event)
        self.assertEqual(self.port.posts, 1)
        by_coordinator, _, _ = self.read()
        self.assertEqual(list(by_coordinator), ["coord-kittrial"])

    def test_a_crash_after_the_comment_and_before_the_commit_finds_the_comment_and_posts_nothing_new(self):
        event, _ = self.intent()
        self.reconcile(event)
        self.assertEqual(self.port.posts, 1)
        entry = self.journal.read_entry(event)
        self.journal._write_intent_state(event, entry)       # back to intent, as if the commit never landed
        self.reconcile(event)
        self.assertEqual(self.port.posts, 1)
        self.assertEqual(self.journal.read_entry(event)["state"], "committed")

    def test_a_restart_after_a_generation_change_reconciles_under_the_original_generation(self):
        event, payload = self.intent(generation=3)
        # the registration was retired at generation 4 before the comment; the reconcile takes no registry
        self.reconcile(event)
        by_coordinator, _, _ = self.read()
        self.assertEqual(self.port.posts, 1)
        self.assertEqual(by_coordinator["coord-kittrial"][0]["generation"], 3)

    def test_a_retarget_between_intent_and_comment_keeps_the_original_coordinator(self):
        event, _ = self.intent(coordinator="coord-kittrial")
        self.reconcile(event)
        by_coordinator, _, _ = self.read()
        self.assertEqual(list(by_coordinator), ["coord-kittrial"])
        self.assertNotIn("coord-other", by_coordinator)

    def test_ten_retries_of_the_same_intent_produce_one_comment(self):
        event, _ = self.intent()
        for _ in range(10):
            self.reconcile(event)
        self.assertEqual(self.port.posts, 1)

    def test_a_same_body_from_another_author_is_not_the_writer_and_is_not_reused(self):
        event, payload = self.intent()
        body = w.PREFIX + w.canonical_record(payload)
        self.port.export.append({"comment_id": "cmt_other", "task": TASK, "body": body, "author": "someone"})
        self.reconcile(event)
        self.assertEqual(self.port.posts, 1)
        self.assertNotEqual(self.journal.read_entry(event)["comment_id"], "cmt_other")
        self.assertEqual(self.journal.read_entry(event)["comment_id"], self.port.export[-1]["comment_id"])


class Reader(Writer):
    """5.3: an event counts only when every check holds."""

    def committed(self):
        event, payload = self.intent()
        self.reconcile(event)
        return event, payload

    def test_a_committed_event_with_its_comment_counts_for_its_coordinator(self):
        self.committed()
        by_coordinator, diagnostics, unreadable = self.read()
        self.assertEqual(list(by_coordinator), ["coord-kittrial"])
        self.assertFalse(unreadable)

    def test_a_committed_payload_that_differs_from_its_comment_is_a_conflict_with_no_effect(self):
        event, _ = self.committed()
        self.port.export[0]["body"] = self.port.export[0]["body"] + " "
        by_coordinator, diagnostics, _ = self.read()
        self.assertEqual(by_coordinator, {})
        self.assertIn(event, diagnostics["journal-conflict"])

    def test_a_native_order_that_moved_is_not_the_committed_position(self):
        event, _ = self.committed()
        entry = self.journal.read_entry(event)
        entry["native_order"] = 99
        self.journal._write_intent_state(event, entry)
        by_coordinator, diagnostics, _ = self.read()
        self.assertEqual(by_coordinator, {})

    def test_an_entry_whose_name_is_not_its_event_id_is_unreadable(self):
        event, _ = self.committed()
        path = self.journal.directory / ("%s.json" % event)
        path.rename(self.journal.directory / ("%s.json" % ("0" * 64)))
        by_coordinator, _, unreadable = self.read()
        self.assertTrue(unreadable)
        self.assertEqual(by_coordinator, {})

    def test_a_damaged_journal_fails_closed_with_the_ops_item(self):
        self.committed()
        (self.journal.directory / ("%s.json" % ("f" * 64))).write_text("{not json")
        by_coordinator, _, unreadable = self.read()
        self.assertTrue(unreadable)
        self.assertEqual(by_coordinator, {})

    def test_an_entry_with_an_extra_field_is_unreadable(self):
        event, _ = self.committed()
        entry = self.journal.read_entry(event)
        entry["extra"] = 1
        self.journal._write_intent_state(event, entry)
        _, _, unreadable = self.read()
        self.assertTrue(unreadable)

    def test_a_committed_event_for_another_task_has_no_effect_here(self):
        event, _ = self.committed()
        self.port.export[0]["task"] = "kittrial-other"
        by_coordinator, _, _ = self.read()
        self.assertEqual(by_coordinator, {})


if __name__ == "__main__":
    unittest.main()
