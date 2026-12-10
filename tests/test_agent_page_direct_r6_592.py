"""kittrial-5bb.592 r6: Neon's REQUEST CHANGES on r5 (2026-12-04T17:34Z), the direct read's checks.

- beads-symlink-and-shared-db (MUST): a project's database is taken only from its own, real .beads (a symlinked .beads
  is refused), and a database named by two projects is refused for EVERY caller: the owners are counted over all
  project directories, not over the caller's projects.
- ci-windows-and-should (SHOULD): only a server project (admin.server_metadata_fault None) on the deployment's own port
  is read directly.
- missing-rows-silent-empty (MUST, PM e): an answer without the project's rows tag, or with a non-array there, is
  refused, never read as an empty project.
A refused project takes the work path (complete:false); the service pins are in test_agent_page_direct_pins_592.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402


def server_metadata(database, port='3307', mode='server'):
    return {'backend': 'dolt', 'dolt_mode': mode, 'dolt_server_host': '127.0.0.1', 'dolt_server_port': port,
            'dolt_server_user': 'root', 'dolt_database': database}


@unittest.skipUnless(hasattr(os, 'symlink') and os.name == 'posix', 'symlinks as the direct read sees them (POSIX)')
class DatabaseChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'deployment.private.json').write_text(json.dumps({'password': 'x', 'port': '3307', 'unit': 'none'}))

    def project(self, pid, metadata=None):
        beads = self.root / 'projects' / pid / '.beads'
        beads.mkdir(parents=True)
        if metadata is not None:
            (beads / 'metadata.json').write_text(json.dumps(metadata))
        return beads.parent

    def test_a_valid_server_project_on_the_deployment_port_is_read(self):
        self.project('alpha', server_metadata('alpha_db'))
        self.assertEqual('alpha_db', direct.project_database(self.root, 'alpha'))
        self.assertEqual({'alpha': 'alpha_db'}, {p: e[1] for p, e in direct.direct_candidates(self.root, ['alpha']).items()})

    def test_a_symlinked_beads_is_refused(self):
        # Neon MUST-1: projects/alpha/.beads -> projects/secret/.beads named secret's database for alpha.
        self.project('secret', server_metadata('secret_db'))
        (self.root / 'projects' / 'alpha').mkdir()
        (self.root / 'projects' / 'alpha' / '.beads').symlink_to(self.root / 'projects' / 'secret' / '.beads')
        with self.assertRaises(ValueError):
            direct.project_database(self.root, 'alpha')
        self.assertEqual({}, direct.direct_candidates(self.root, ['alpha']))

    def test_a_non_server_project_or_another_port_is_refused(self):
        # Neon SHOULD-1: the direct read connects to the deployment's server; anything else is not read there.
        for name, metadata in (('embedded', server_metadata('embedded_db', mode='embedded')),
                               ('noport', dict(server_metadata('noport_db'), dolt_server_port='')),
                               ('otherport', server_metadata('otherport_db', port='3308')),
                               ('badname', server_metadata('Bad Name')),
                               ('nometa', None)):
            with self.subTest(name):
                self.project(name, metadata)
                with self.assertRaises(ValueError):
                    direct.project_database(self.root, name)
                self.assertEqual({}, direct.direct_candidates(self.root, [name]))

    def test_a_database_named_twice_is_refused_for_every_caller(self):
        # Neon MUST-3: the owners were counted over the caller's projects only, so a member of alpha alone could read
        # beta_db, which beta also names. They are counted over every project directory.
        self.project('alpha', server_metadata('beta_db'))
        self.project('beta', server_metadata('beta_db'))
        self.project('gamma', server_metadata('gamma_db'))
        self.assertEqual({'beta_db': ['alpha', 'beta'], 'gamma_db': ['gamma']}, direct.database_owners(self.root))
        for caller in (['alpha'], ['beta'], ['alpha', 'beta'], ['alpha', 'gamma']):
            with self.subTest(caller=caller):
                found = direct.direct_candidates(self.root, caller)
                self.assertNotIn('alpha', found)
                self.assertNotIn('beta', found)
        self.assertEqual(['gamma'], list(direct.direct_candidates(self.root, ['gamma'])))

    def test_a_symlinked_project_directory_is_neither_read_nor_an_owner(self):
        self.project('real', server_metadata('real_db'))
        (self.root / 'projects' / 'alias').symlink_to(self.root / 'projects' / 'real')
        self.assertEqual({'real_db': ['real']}, direct.database_owners(self.root))
        self.assertEqual({}, direct.direct_candidates(self.root, ['alias']))
        self.assertEqual(['real'], list(direct.direct_candidates(self.root, ['real'])))


class MissingRows(unittest.TestCase):
    def test_an_answer_without_the_rows_tag_is_refused_not_an_empty_project(self):
        # Neon MUST-2: export_rows read a missing tag as [], and the page said complete:true with no items.
        for answer in ({'_/clock': [{'t': '2026-12-04 17:00:00'}], 'alpha/guard': [{'cn': 0}]},
                       {'alpha/rows': None}, {'alpha/rows': {}}, {'alpha/rows': 'x'}):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                direct.export_rows(answer, 'alpha')
        self.assertEqual([], direct.export_rows({'alpha/rows': []}, 'alpha'))


if __name__ == '__main__':
    unittest.main()
