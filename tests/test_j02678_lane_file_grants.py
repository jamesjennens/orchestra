"""jjbp-j02.678 PLAN-678-r7 7.1 (r7 MUST 3): the ops_task writer grant, read from the task's comments.

Only the latest grant or revoke for the writer's identity tuple counts. Grant comments authored by anyone
but an admin actor are ignored, and so are malformed bodies (fail closed). The create and revoke operation
is a stub: it waits on QUESTIONS-678-build-r2 Q-R2-1 (PM standing and the installation admin list).
"""
import unittest

from lanefile import grants as g

PREFIX = "Kind: ops-task-writer-grant-v1\n"
ADMIN = {"admin-cli"}
CRED = {"via": "credential", "user_id": "usr_0123456789abcdef", "agent_id": "agent_0123456789abcdef",
        "credential_id": "cred_1"}


def comment(body, author="admin-cli", position=0):
    return {"comment_id": "c%d" % position, "body": body, "author": author, "native_order": position}


def grant_text(action, principal):
    return PREFIX + g.canonical_grant(action, principal, reason="r", actor="admin-cli", written_at="2026-12-10T06:00:00+00:00")


class Resolution(unittest.TestCase):
    def test_no_grant_comments_means_no_grant(self):
        self.assertFalse(g.grant_active([], CRED, ADMIN))

    def test_a_grant_for_the_writers_tuple_is_active(self):
        cs = [comment(grant_text("grant", CRED), position=1)]
        self.assertTrue(g.grant_active(cs, CRED, ADMIN))

    def test_a_later_revoke_ends_the_grant(self):
        cs = [comment(grant_text("grant", CRED), position=1), comment(grant_text("revoke", CRED), position=2)]
        self.assertFalse(g.grant_active(cs, CRED, ADMIN))

    def test_a_grant_for_another_agent_does_not_apply(self):
        other = dict(CRED, agent_id="agent_fedcba9876543210")
        self.assertFalse(g.grant_active([comment(grant_text("grant", other), position=1)], CRED, ADMIN))

    def test_the_same_user_under_a_session_does_not_inherit_a_credential_grant(self):
        session = {"via": "session", "user_id": CRED["user_id"], "agent_id": None}
        self.assertFalse(g.grant_active([comment(grant_text("grant", CRED), position=1)], session, ADMIN))

    def test_a_credential_rotation_keeps_the_grant(self):
        rotated = dict(CRED, credential_id="cred_2")
        self.assertTrue(g.grant_active([comment(grant_text("grant", CRED), position=1)], rotated, ADMIN))

    def test_a_grant_comment_by_a_non_admin_is_ignored(self):
        cs = [comment(grant_text("grant", CRED), author="someone-else", position=1)]
        self.assertFalse(g.grant_active(cs, CRED, ADMIN))

    def test_a_malformed_grant_body_is_ignored_and_fails_closed(self):
        cs = [comment(PREFIX + "{not json", position=1), comment(grant_text("grant", CRED), position=2)]
        self.assertTrue(g.grant_active(cs, CRED, ADMIN))              # the good later grant still counts
        self.assertFalse(g.grant_active([comment(PREFIX + "{not json", position=1)], CRED, ADMIN))

    def test_a_grant_naming_a_credential_without_agent_id_is_refused(self):
        bad = dict(CRED, agent_id=None)
        self.assertFalse(g.grant_active([comment(PREFIX + '{"action":"grant","principal":{"via":"credential","user_id":"usr_0123456789abcdef","agent_id":null}}', position=1)], CRED, ADMIN))

    def test_a_writer_without_agent_id_cannot_be_matched_at_all(self):
        with self.assertRaises(ValueError):
            g.grant_active([], {"via": "credential", "user_id": "usr_0123456789abcdef", "agent_id": None}, ADMIN)


class Stub(unittest.TestCase):
    def test_the_create_and_revoke_operation_is_a_marked_stub_until_q_r2_1(self):
        with self.assertRaises(NotImplementedError) as caught:
            g.create_grant(CRED, reason="x", actor="admin-cli")
        self.assertIn("Q-R2-1", str(caught.exception))
        with self.assertRaises(NotImplementedError):
            g.revoke_grant(CRED, reason="x", actor="admin-cli")


if __name__ == "__main__":
    unittest.main()
