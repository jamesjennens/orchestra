"""kittrial-5bb.522 slice 5: the server half of the access matrix (PLAN-k522s5.md section 3).

An access matrix here is a table of each route the slice's pages call and who may call it. Slice 5 changes no server
code, so every test in this module is a GUARD: it passes before the slice and must pass after it. The tables are
written by hand from the behaviour at 54b3f6e0.

- The program routes run on LinkCase (tests/test_program_links.py), where `prog` is a real program: every successful
  program read recomputes the flag (`set_program_flag`), so a flag set by hand would be undone by the first read.
- My work's routes run on TeamHarness (tests/test_http_web.py).
"""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import test_http_web  # noqa: E402
import test_program_links  # noqa: E402


class ProgramRoutes(test_program_links.LinkCase):
    """The areas north and south are admitted and joined, as test_program_view.WebTests does."""

    READERS = ('viewer', 'contributor', 'coordinator', 'owner', 'superuser')

    def setUp(self):
        super().setUp()
        for area in ('north', 'south'):
            self.admit(area)
            self.join(area)
        uid = self.create_account(self.admin, 'vic', 'vic-password-1')
        self.assertEqual(200, self.request('PUT', '/v1/projects/prog/members/%s' % uid, {'role': 'viewer'},
                                           token=self.admin).status)
        # The superuser made prog, so they are its member; the matrix needs a superuser who is not.
        left = self.request('DELETE', '/v1/projects/prog/members/%s' % self.admin_user['id'], token=self.admin)
        self.assertIn(left.status, (200, 204), left.data)
        self.who = {'viewer': self.login('vic', 'vic-password-1')[0], 'contributor': self.tokens['carl'],
                    'coordinator': self.tokens['cleo'], 'owner': self.tokens['pat'], 'non-member': self.tokens['sam'],
                    'superuser': self.admin, 'agent': self.tokens['wren'], 'no session': None}
        self.wren = self.request('GET', '/v1/agents', token=self.tokens['vera']).data['items'][0]['id']

    def test_access_matrix_server_unchanged(self):
        routes = ('/v1/sessions/current', '/v1/projects', '/v1/projects/prog/program', '/v1/agents/' + self.wren)
        table = {'viewer': (200, 200, 200, 404), 'contributor': (200, 200, 200, 404),
                 'coordinator': (200, 200, 200, 404), 'owner': (200, 200, 200, 404),
                 'non-member': (200, 200, 404, 404), 'superuser': (200, 200, 200, 200),
                 'agent': (200, 200, 200, 403), 'no session': (401, 401, 401, 401)}
        self.assertEqual(set(table), set(self.who))
        found = {role: tuple(self.request('GET', route, token=token).status for route in routes)
                 for role, token in self.who.items()}
        self.assertEqual(table, found)
        # Wren's own person reads Wren (the "Set up folder" button of an agent card).
        self.assertEqual(200, self.request('GET', routes[3], token=self.tokens['vera']).status)

    def test_program_flag_listed_for_readers(self):
        # The flag is false until a program read has computed it; one member's read is enough for every reader.
        self.assertEqual(200, self.request('GET', '/v1/projects/prog/program', token=self.who['viewer']).status)
        for role in self.READERS:
            items = {p['id']: p for p in self.request('GET', '/v1/projects', token=self.who[role]).data['items']}
            self.assertIn('prog', items, role)
            self.assertIs(True, items['prog'].get('program'), role)
        items = self.request('GET', '/v1/projects', token=self.who['non-member']).data['items']
        self.assertEqual(['south'], [p['id'] for p in items])
        self.assertIs(False, items[0].get('program'))


class MyWorkRoutes(test_http_web.TeamHarness):

    def setUp(self):
        super().setUp()
        # The in-process backend has no proposal log; an empty one lets the route's own checks answer.
        self.backend.PROPOSALS = True
        self.backend.proposal_read = lambda project_id, argv: {'items': [], 'total': 0}
        self.ids['cleo'] = self.create_account(self.admin, 'cleo', 'cleo-password-1')
        self.assertEqual(200, self.request('PUT', self.path('/members/%s' % self.ids['cleo']),
                                           {'role': 'coordinator'}, token=self.olive).status)
        made = self.request('POST', '/v1/agents', {'name': 'Kestrel', 'projects': [self.project]}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        self.who = {'viewer': self.vera, 'contributor': self.carl,
                    'coordinator': self.login('cleo', 'cleo-password-1')[0], 'owner': self.olive,
                    'non-member': self.otto, 'superuser': self.admin,
                    'agent': made.data['credential']['secret'], 'no session': None}

    def test_access_matrix_server_unchanged(self):
        routes = ('/v1/sessions/current', '/v1/projects', '/v1/me/work', '/v1/me/contributions')
        people = (200, 200, 200, 200)
        table = dict.fromkeys(('viewer', 'contributor', 'coordinator', 'owner', 'non-member', 'superuser'), people)
        table.update({'agent': (200, 200, 403, 403), 'no session': (401, 401, 401, 401)})
        self.assertEqual(set(table), set(self.who))
        found = {role: tuple(self.request('GET', route, token=token).status for route in routes)
                 for role, token in self.who.items()}
        self.assertEqual(table, found)


# The harness classes are imported as modules, so their own tests are not collected here again.
if __name__ == '__main__':
    unittest.main()
