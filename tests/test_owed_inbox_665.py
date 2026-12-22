"""An undelivered mark is scoped to the recipient in the actual owed route."""
import json
from test_owed_664 import OwedHttp


class OwedInboxContracts(OwedHttp):
    def test_undelivered_is_visible_only_on_the_recipients_owed_row(self):
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])
        key = json.dumps([self.project, self.ids['olive'], self.task], separators=(',', ':'))
        self.service.state['wake_undelivered'] = {key: 'no-live-carrier'}
        rows = self.rows_for(self.owed(self.olive))
        self.assertEqual('no-live-carrier', rows[0].get('undelivered'))
        self.assertEqual([], self.rows_for(self.owed(self.carl)))
