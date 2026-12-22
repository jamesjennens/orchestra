"""Fixture shared with .664 without inheriting its tests."""
import shutil
import tempfile
import time
from pathlib import Path
import test_owed_664 as _owed


class OwedFixtureMixin:
    def setUp(self):
        super().setUp()
        self.clock = [time.time()]
        self.service._now = lambda: self.clock[0]
        self.backend.review_workflow_writes = True
        self.deploy = Path(tempfile.mkdtemp(prefix='owed-665-'))
        self.addCleanup(shutil.rmtree, self.deploy, ignore_errors=True)
        (self.deploy / 'deployment.private.json').write_text(
            '{"operators": ["%s"]}' % self.ids['olive'], encoding='utf-8')
        self.backend.waiting_on_actor_root = self.deploy
        self.claim(self.carl)

    wait = _owed.OwedHttp.wait
    owed = _owed.OwedHttp.owed
    rows_for = _owed.OwedHttp.rows_for
