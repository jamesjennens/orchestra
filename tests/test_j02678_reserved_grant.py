"""jjbp-j02.678 PLAN-678-r7 7.1 (r7 MUST 3): the ops_task writer grant is a reserved comment kind.

A raw comment carrying the grant's prefix is refused on every raw path, in every version, and the
grant is written only by the host-side admin operation (the raw path is never legitimate, as for the
void and revert records). The admin operation itself is blocked on QUESTIONS-678-build-r2 Q-R2-1.
"""
import unittest

import reserved_comments as rc

GRANT = "Kind: ops-task-writer-grant-v1\n"
BODY = GRANT + '{"action":"grant","principal":["credential","usr_0123456789abcdef","agent_0123456789abcdef"]}'


class ReservedGrantKind(unittest.TestCase):
    def test_the_grant_prefix_is_the_plan_kind(self):
        self.assertEqual(rc.OPS_TASK_WRITER_GRANT_PREFIX, GRANT)

    def test_the_grant_prefix_is_in_the_reserved_table_with_its_operation(self):
        self.assertIn(rc.OPS_TASK_WRITER_GRANT_PREFIX, rc.PREFIXES)
        match = rc.reserved_match(BODY)
        self.assertIsNotNone(match)
        self.assertEqual(match[1], "ops task writer grant")
        self.assertIn("admin", match[2])

    def test_a_raw_grant_comment_is_refused_with_actor_and_task_context(self):
        with self.assertRaises(ValueError):
            rc.check_comment_body(BODY, "raw comments add", actor="lane-file-watch", task="kittrial-ops")

    def test_a_raw_grant_comment_is_refused_by_the_raw_request_check(self):
        args = ["comments", "add", "kittrial-ops", "--body", BODY]
        with self.assertRaises(ValueError):
            rc.check_raw_request(args, [], actor="someone", task="kittrial-ops")

    def test_the_raw_path_is_never_a_legitimate_writer_for_the_grant(self):
        self.assertFalse(rc.is_legitimate_writer(BODY, actor="lane-file-watch", task="kittrial-ops"))
        self.assertFalse(rc.is_legitimate_writer(BODY))

    def test_every_version_of_the_grant_kind_is_reserved(self):
        for version in ("v2", "v9"):
            with self.subTest(version=version):
                body = "Kind: ops-task-writer-grant-%s\n{}" % version
                self.assertIsNotNone(rc.reserved_match(body))
                with self.assertRaises(ValueError):
                    rc.check_comment_body(body, "raw", actor="x", task="t")

    def test_prose_that_mentions_the_grant_is_not_reserved(self):
        self.assertIsNone(rc.reserved_match("the ops-task-writer-grant-v1 kind is written by admin"))


if __name__ == "__main__":
    unittest.main()
