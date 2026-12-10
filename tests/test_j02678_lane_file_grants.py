"""jjbp-j02.678 PLAN-678-r7 7.1 (r7 MUST 3): the ops_task writer grant, read from the task's comments.

Round 3 (addendum item 1): each grant record stores its AUTHOR as the verified 7yem tuple (via, user_id,
agent_id), and the reader counts it only when that tuple is in the admin collection (StandingAuthors). The
comment's recorded author label must also equal the record's actor label, so a body cannot be replayed under
another comment. Malformed bodies fail closed. The create and revoke operation is a stub until decision .696 and
the S1 authority page land.
"""
import unittest

from lanefile import grants as g

PREFIX = "Kind: ops-task-writer-grant-v1\n"
ADMIN_LABEL = "admin-cli"
ADMIN = frozenset({("session", "usr_aaaaaaaaaaaaaaaa", None)})   # verified admins (StandingAuthors)
ADMIN_AUTHOR = ("session", "usr_aaaaaaaaaaaaaaaa", None)
CRED = {"via": "credential", "user_id": "usr_0123456789abcdef", "agent_id": "agent_0123456789abcdef",
        "credential_id": "cred_1"}


def comment(body, author=ADMIN_LABEL, position=0):
    return {"comment_id": "c%d" % position, "body": body, "author": author, "native_order": position}


def grant_text(action, principal, author=ADMIN_AUTHOR, actor=ADMIN_LABEL):
    return PREFIX + g.canonical_grant(action, principal, reason="r", actor=actor, author=author,
                                      written_at="2026-12-10T06:00:00+00:00")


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

    def test_a_grant_comment_by_a_non_admin_label_is_ignored(self):
        cs = [comment(grant_text("grant", CRED), author="someone-else", position=1)]
        self.assertFalse(g.grant_active(cs, CRED, ADMIN))

    def test_a_grant_whose_comment_label_is_not_its_recorded_actor_is_ignored(self):
        cs = [comment(grant_text("grant", CRED, actor="other-admin"), author=ADMIN_LABEL, position=1)]
        self.assertFalse(g.grant_active(cs, CRED, ADMIN))

    def test_a_grant_whose_stored_author_is_not_a_verified_admin_is_ignored(self):
        # Addendum item 1: a credential author never counts through its issuer's user id.
        issuer_cred = ("credential", ADMIN_AUTHOR[1], "agent_0123456789abcdef")
        cs = [comment(grant_text("grant", CRED, author=issuer_cred), position=1)]
        self.assertFalse(g.grant_active(cs, CRED, ADMIN))

    def test_a_bare_name_stored_as_author_is_ignored(self):
        cs = [comment(PREFIX + '{"action":"grant","principal":["credential","usr_0123456789abcdef",'
                               '"agent_0123456789abcdef"],"reason":"r","actor":"admin-cli",'
                               '"author":"admin-cli","written_at":"x"}', position=1)]
        self.assertFalse(g.grant_active(cs, CRED, ADMIN))

    def test_a_malformed_grant_body_is_ignored_and_fails_closed(self):
        cs = [comment(PREFIX + "{not json", position=1), comment(grant_text("grant", CRED), position=2)]
        self.assertTrue(g.grant_active(cs, CRED, ADMIN))              # the good later grant still counts
        self.assertFalse(g.grant_active([comment(PREFIX + "{not json", position=1)], CRED, ADMIN))

    def test_a_grant_naming_a_credential_without_agent_id_is_refused(self):
        body = PREFIX + ('{"action":"grant","principal":["credential","usr_0123456789abcdef",null],'
                         '"reason":"r","actor":"admin-cli","author":["session","usr_aaaaaaaaaaaaaaaa",null],'
                         '"written_at":"x"}')
        self.assertFalse(g.grant_active([comment(body, position=1)], CRED, ADMIN))

    def test_a_credential_author_without_agent_id_never_counts_even_if_the_collection_holds_it(self):
        bad_author = ("credential", "usr_aaaaaaaaaaaaaaaa", None)
        body = PREFIX + ('{"action":"grant","principal":["credential","usr_0123456789abcdef",'
                         '"agent_0123456789abcdef"],"reason":"r","actor":"admin-cli",'
                         '"author":["credential","usr_aaaaaaaaaaaaaaaa",null],"written_at":"x"}')
        self.assertFalse(g.grant_active([comment(body, position=1)], CRED, ADMIN | {bad_author}))

    def test_a_writer_without_agent_id_cannot_be_matched_at_all(self):
        with self.assertRaises(ValueError):
            g.grant_active([], {"via": "credential", "user_id": "usr_0123456789abcdef", "agent_id": None}, ADMIN)


class Stub(unittest.TestCase):
    def test_the_create_and_revoke_operation_is_a_marked_stub_until_decision_696(self):
        with self.assertRaises(NotImplementedError) as caught:
            g.create_grant(CRED, reason="x", actor="admin-cli")
        self.assertIn("Q-R2-1", str(caught.exception))
        with self.assertRaises(NotImplementedError):
            g.revoke_grant(CRED, reason="x", actor="admin-cli")


if __name__ == "__main__":
    unittest.main()
