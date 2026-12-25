"""EndpointBackend -> endpoint.execute -> native-row fixture parity for .665."""
import os
from datetime import datetime, timedelta, timezone
from test_owed_r2_664 import EndpointBackendMeOwedTests, append_wait, make_open_task


class NativeOwedInbox(EndpointBackendMeOwedTests):
    def test_endpoint_backed_crossing_delivers_and_clears_undelivered(self):
        self.service.inbox_wakes_enabled = True
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc)
        row = make_open_task('alpha-native-665', self.ids['carl'], now - timedelta(hours=2))
        append_wait(row, self.ids['carl'], self.ids['olive'], now - timedelta(hours=1))
        self.ep_rows['alpha'] = [row]
        before = self.owed(self.olive)
        self.assertEqual(200, before.status, before.data)
        [item] = [item for item in before.data['items'] if item['task'] == row['id']]
        self.assertEqual('no-live-carrier', item.get('undelivered'))
        made = self.request('POST', '/v1/agents', {'name': 'Native665Carrier',
                            'working_directory': '/tmp/native-665', 'projects': ['alpha'], 'scopes': ['nudges']},
                            token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/alpha/wake-requests'
        enroll = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'inbox', 'unix_uid': os.getuid()}
        self.assertEqual(200, self.request('PUT', base + '/enrollment', enroll, token=self.olive).status)
        feed = self.request('GET', base, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        offer = next((x for x in feed.data['items'] if x.get('task') == row['id']
                      and x.get('reason') == 'owed-threshold'), None)
        self.assertIsNotNone(offer, feed.data)
        path = base + '/' + offer['id']
        claim = self.request('POST', path + '/claim', {}, token=secret)
        self.assertEqual(200, claim.status, claim.data)
        lease = claim.data['lease']
        self.assertEqual(200, self.request('POST', path + '/begin', {'lease': lease}, token=secret).status)
        self.assertEqual(200, self.request('POST', path + '/outcome',
                                         {'lease': lease, 'result': 'appended'}, token=secret).status)
        after = self.owed(self.olive)
        [item] = [item for item in after.data['items'] if item['task'] == row['id']]
        self.assertNotIn('undelivered', item)

    def test_private_wake_owed_action_is_refused_on_host_or_unbound_actor(self):
        import endpoint
        import http_authority
        request = {'project': 'alpha', 'actor': 'attacker', 'action': 'work',
                   'args': ['--limit', '100', '--json'], 'wake_owed_recipient': self.ids['olive'],
                   'carrier': 'carrier', 'owner': self.ids['olive']}
        try:
            endpoint.execute(self.ep_root, request)
        except ValueError:
            pass
        except Exception as error:
            self.fail('private read reached another operation: ' + type(error).__name__)
        else:
            self.fail('host request was not refused')
        cfg = http_authority.AuthorityConfig(str(self.store.path), str(self.store.path) + '.lock')
        with self.assertRaises(ValueError):
            endpoint.execute(self.ep_root, request, authority_config=cfg)
        request['actor'] = cfg.service_namespace + '/read'
        with self.assertRaises(ValueError):
            endpoint.execute(self.ep_root, request, authority_config=cfg)
        with self.assertRaises(ValueError):
            endpoint.execute(self.ep_root, request, authority_config=cfg, key_projects=frozenset({'alpha'}))
