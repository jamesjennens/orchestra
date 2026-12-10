"""jjbp-j02.678 PLAN-678-r7 section 2: the registration shape, its refusals, overlap and generations.

Every name, root and identity here is a fixture. Nothing is written outside a temp directory
under this build's scratch, and no roots file, drop folder or koopa state is read.
"""
import copy
import os
import tempfile
import unittest
from pathlib import Path

from lanefile import registry as reg

ACCOUNT = "agyargon"
ROOT_OK = "/home/agyargon/work/rddge3"
ENTRY = ["home", "agyargon", "work"]


def base_doc():
    return {
        "schema_version": 1, "registration": "reg-0123456789ab", "generation": 1, "status": "active",
        "project": "kittrial", "task": "kittrial-5bb.678", "lane": "agyneon", "account": ACCOUNT,
        "root": ROOT_OK, "root_identity": {"dev": 2049, "ino": 1234567},
        "expect": [{"name": "DONE-678plan", "kind": "done", "required": True, "group": "deliverable"},
                   {"name": "QUESTIONS-*.md", "kind": "questions", "required": False, "group": "questions"}],
        "coordinator": "coord-kittrial", "expect_by": "2026-12-08T18:00:00+00:00",
        "registered_by": "pm", "registered_at": "2026-12-07T16:00:00+00:00",
    }


LANE_MAP = {"agyneon": {"account": ACCOUNT, "uid": 1001}, "codexrev": {"account": "codext", "uid": 1002}}
ROOTS = {ACCOUNT: [ENTRY, ["srv", "orchestra-drop", "agyneon"]]}
COORD_MEMBERSHIP = [{"label": "coord-kittrial", "via": "session", "user_id": "usr_1", "agent_id": None}]


def refused(doc, field, membership=COORD_MEMBERSHIP, roots=ROOTS, lane_map=LANE_MAP):
    with_error = None
    try:
        reg.validate_registration(doc, lane_map=lane_map, roots_entries=roots, membership=membership)
    except reg.RegistrationRefused as error:
        with_error = error
    return with_error


class Shape(unittest.TestCase):
    def test_a_valid_registration_is_accepted(self):
        out = reg.validate_registration(base_doc(), lane_map=LANE_MAP, roots_entries=ROOTS, membership=COORD_MEMBERSHIP)
        self.assertEqual(out["account"], ACCOUNT)

    def test_an_unknown_field_is_refused(self):
        doc = base_doc()
        doc["extra"] = 1
        self.assertEqual(refused(doc, "extra").field, "extra")

    def test_the_schema_version_must_be_one(self):
        doc = base_doc()
        doc["schema_version"] = 2
        self.assertEqual(refused(doc, "schema_version").field, "schema_version")

    def test_the_registration_id_must_match_reg_plus_twelve_hex(self):
        doc = base_doc()
        doc["registration"] = "reg-XYZ"
        self.assertEqual(refused(doc, "registration").field, "registration")

    def test_a_lane_not_in_the_map_is_refused(self):
        doc = base_doc()
        doc["lane"] = "nobody"
        self.assertEqual(refused(doc, "lane").field, "lane")

    def test_the_account_is_taken_from_the_map_and_a_different_one_is_refused(self):
        doc = base_doc()
        doc["account"] = "codext"
        self.assertEqual(refused(doc, "account").field, "account")

    def test_root_uid_zero_or_an_unmapped_account_is_refused(self):
        doc = base_doc()
        lane_map = {"agyneon": {"account": "root", "uid": 0}}
        self.assertEqual(refused(doc, "account", lane_map=lane_map).field, "account")

    def test_the_root_must_be_strictly_under_an_entry(self):
        doc = base_doc()
        doc["root"] = "/home/agyargon/elsewhere/rddge3"
        self.assertEqual(refused(doc, "root").field, "root")

    def test_a_root_equal_to_an_entry_is_refused(self):
        doc = base_doc()
        doc["root"] = "/home/agyargon/work"
        self.assertEqual(refused(doc, "root").field, "root")

    def test_a_root_with_dotdot_is_refused(self):
        doc = base_doc()
        doc["root"] = "/home/agyargon/work/../work/x"
        self.assertEqual(refused(doc, "root").field, "root")

    def test_the_root_identity_is_closed_and_numeric(self):
        doc = base_doc()
        doc["root_identity"] = {"dev": "2049", "ino": 1}
        self.assertEqual(refused(doc, "root_identity").field, "root_identity")

    def test_expect_by_is_required(self):
        doc = base_doc()
        del doc["expect_by"]
        self.assertEqual(refused(doc, "expect_by").field, "expect_by")

    def test_an_expect_kind_outside_the_list_is_refused(self):
        doc = base_doc()
        doc["expect"][0]["kind"] = "binary"
        self.assertEqual(refused(doc, "expect").field, "expect")

    def test_expect_names_refuse_slash_nul_control_leading_dash_and_long_names(self):
        for bad in ("a/b", "a\0b", "a\nb", "-rf", "x" * 121):
            doc = base_doc()
            doc["expect"][0]["name"] = bad
            with self.subTest(name=bad):
                self.assertEqual(refused(doc, "expect").field, "expect")

    def test_an_expect_name_has_at_most_one_star_in_its_basename(self):
        doc = base_doc()
        doc["expect"][0]["name"] = "DONE-*-*"
        self.assertEqual(refused(doc, "expect").field, "expect")


class CoordinatorIdentity(unittest.TestCase):
    def test_the_coordinator_must_be_a_concrete_actor_not_a_role(self):
        doc = base_doc()
        doc["coordinator"] = "coordinator"
        self.assertEqual(refused(doc, "coordinator").field, "coordinator")

    def test_zero_identities_is_refused(self):
        self.assertEqual(refused(base_doc(), "coordinator_identity", membership=[]).field, "coordinator_identity")

    def test_two_identities_is_refused(self):
        two = COORD_MEMBERSHIP + [{"label": "coord-kittrial", "via": "session", "user_id": "usr_2", "agent_id": None}]
        self.assertEqual(refused(base_doc(), "coordinator_identity", membership=two).field, "coordinator_identity")

    def test_a_credential_member_without_agent_id_is_refused(self):
        cred = [{"label": "coord-kittrial", "via": "credential", "user_id": "usr_1", "agent_id": None, "credential_id": "c1"}]
        self.assertEqual(refused(base_doc(), "coordinator_identity", membership=cred).field, "coordinator_identity")

    def test_the_accepted_identity_is_recorded_as_the_tuple(self):
        out = reg.validate_registration(base_doc(), lane_map=LANE_MAP, roots_entries=ROOTS, membership=COORD_MEMBERSHIP)
        self.assertEqual(out["coordinator_identity"], ("session", "usr_1", None))


class Overlap(unittest.TestCase):
    def test_two_different_literals_never_overlap(self):
        self.assertFalse(reg.names_may_overlap("DONE-a", "DONE-b"))

    def test_a_literal_matching_a_glob_overlaps(self):
        self.assertTrue(reg.names_may_overlap("DONE-a", "DONE-*"))

    def test_a_literal_failing_a_glob_does_not_overlap(self):
        self.assertFalse(reg.names_may_overlap("REPORT-a", "DONE-*"))

    def test_incompatible_literal_prefixes_do_not_overlap(self):
        self.assertFalse(reg.names_may_overlap("DONE-*", "QUESTIONS-*"))

    def test_incompatible_suffixes_do_not_overlap(self):
        self.assertFalse(reg.names_may_overlap("*.md", "*.json"))

    def test_compatible_globs_overlap(self):
        self.assertTrue(reg.names_may_overlap("DONE-*", "*.md"))

    def test_the_same_account_and_root_identity_are_needed_for_registrations_to_overlap(self):
        a = dict(base_doc(), account=ACCOUNT, root_identity={"dev": 1, "ino": 1})
        b = dict(base_doc(), account="codext", root_identity={"dev": 1, "ino": 1})
        self.assertFalse(reg.registrations_overlap(a, b))
        c = dict(base_doc(), account=ACCOUNT, root_identity={"dev": 1, "ino": 2})
        self.assertFalse(reg.registrations_overlap(a, c))

    def test_overlap_with_the_same_task_and_coordinator_is_allowed(self):
        a = base_doc()
        b = dict(base_doc(), registration="reg-aaaaaaaaaaaa", expect=[{"name": "DONE-*", "kind": "done", "required": True, "group": "deliverable"}])
        self.assertEqual(reg.overlap_decision(a, b), "allowed")

    def test_overlap_with_a_different_coordinator_is_refused(self):
        a = base_doc()
        b = dict(base_doc(), registration="reg-aaaaaaaaaaaa", coordinator="coord-other",
                 expect=[{"name": "DONE-*", "kind": "done", "required": True, "group": "deliverable"}])
        self.assertEqual(reg.overlap_decision(a, b), "refused")

    def test_overlap_with_a_different_task_is_refused(self):
        a = base_doc()
        b = dict(base_doc(), registration="reg-aaaaaaaaaaaa", task="kittrial-other",
                 expect=[{"name": "DONE-*", "kind": "done", "required": True, "group": "deliverable"}])
        self.assertEqual(reg.overlap_decision(a, b), "refused")

    def test_a_file_matching_two_registrations_of_one_task_gives_one_event_to_the_lowest_id(self):
        winner, shadowed = reg.resolve_event_matches([{"registration": "reg-bbbbbbbbbbbb", "task": "t", "coordinator": "c"},
                                                      {"registration": "reg-aaaaaaaaaaaa", "task": "t", "coordinator": "c"}])
        self.assertEqual(winner, "reg-aaaaaaaaaaaa")
        self.assertEqual(shadowed, ["reg-bbbbbbbbbbbb"])

    def test_a_file_matching_two_tasks_is_ambiguous_and_moves_nothing(self):
        self.assertEqual(reg.resolve_event_matches([{"registration": "reg-aaaaaaaaaaaa", "task": "t1", "coordinator": "c"},
                                                    {"registration": "reg-bbbbbbbbbbbb", "task": "t2", "coordinator": "c"}]),
                         ("ambiguous", []))


class Generations(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get("K678_TEST_SCRATCH") or tempfile.gettempdir()   # r4: was a fixed opusjj path
        os.makedirs(scratch, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=scratch)
        self.dir = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_a_generation_file_is_written_once_and_never_overwritten(self):
        reg.write_generation(self.dir, base_doc())
        with self.assertRaises(FileExistsError):
            reg.write_generation(self.dir, base_doc())

    def test_retire_writes_a_new_generation_with_status_retired(self):
        nxt = reg.next_generation(base_doc(), status="retired")
        self.assertEqual(nxt["generation"], 2)
        self.assertEqual(nxt["status"], "retired")
        self.assertEqual(base_doc()["status"], "active")

    def test_retarget_changes_the_coordinator_and_its_identity_in_a_new_generation(self):
        nxt = reg.next_generation(base_doc(), coordinator="coord-other", coordinator_identity=("session", "usr_2", None))
        self.assertEqual(nxt["generation"], 2)
        self.assertEqual(nxt["coordinator"], "coord-other")
        self.assertEqual(nxt["coordinator_identity"], ("session", "usr_2", None))
        self.assertEqual(base_doc()["coordinator"], "coord-kittrial")


if __name__ == "__main__":
    unittest.main()
