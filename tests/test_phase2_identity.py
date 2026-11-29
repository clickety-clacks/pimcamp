"""AC2/AC4 fixture evidence only: synthetic authorities, never provider captures."""

import copy
import json
import sqlite3
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from tests import test_mail_v2 as fixtures
from tests import test_dovecot_identity as dovecot
from pimcamp.dovecot import DovecotIdentity
from pimcamp.errors import PimcampError
from pimcamp.state import State


class AllAccountFixtureCase(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.MailV2Case('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.accounts = ['account-a', 'g-personal', 'g-work', 'g-test']
        self.fixture.account_ids = self.accounts
        self.fixture.write_config(capability='native')
        self.config = json.loads(self.fixture.config_path.read_text())
        self.paths = {}
        self.senders = {}
        for account_id, account in self.config['mail_accounts'].items():
            sender = {'name': None, 'address': 'me@example.test' if account_id == 'account-a'
                      else f'{account_id}@example.test'}
            self.senders[account_id] = sender['address']
            account['address'] = sender['address']
            account['primary_from'] = sender
            account['selectable_from'] = [{'from': sender, 'provenance': 'synthetic-fixture-authority',
                                           'validity': 'valid'}]
            item = fixtures.message('same-uid', key=None)
            item['subject'] = f'Exact source {account_id}'
            item['reply_to'] = [{'name': None, 'address': f'reply-{account_id}@example.test'}]
            item['identity_evidence'] = {'namespace': f'fixture/{account_id}/incarnation-one',
                'key': 'same-native-id', 'continuity': 'native', 'backend': 'fixture-native',
                'folder': 'INBOX', 'generation': None}
            path = self.fixture.root / f'{account_id}.json'
            path.write_text(json.dumps({'messages': [item]}))
            self.paths[account_id] = path
            account['operations_adapter']['command'] = [
                *account['operations_adapter']['command'][:2], str(path), str(self.fixture.calls)]
        self.save()

    def save(self):
        self.fixture.config_path.write_text(json.dumps(self.config))

    def issue(self, account):
        listed = self.fixture.invoke('list_account', {'account_id': account, 'limit': 10})
        self.assertIn('result', listed, listed)
        result = self.fixture.invoke('issue_link', {'account_id': account,
            'source_ref': listed['result']['messages'][0]['source_ref']})['result']
        self.assertEqual('linked', result['status'])
        return result

    def preview(self, app, link, account):
        f = self.fixture
        cookie, csrf = f.establish_session(app)
        headers = {**f.authenticated_headers(cookie, csrf), 'origin': fixtures.ORIGIN}
        # Use the original issued URL's path, never reissue to open it.
        self.assertEqual(200, app.handle('GET', urlsplit(link['url']).path, headers).status)
        response = app.handle('GET', f'/mail/api/v2/messages/{link["locator"]}', headers)
        self.assertEqual(200, response.status, response.body)
        value = json.loads(response.body)
        self.assertEqual(account, value['account_id'])
        self.assertEqual(f'Exact source {account}', value['source']['subject'])
        response = app.handle('POST', '/mail/api/v2/replies/prepare', headers,
                              json.dumps({'locator': link['locator'], 'body_text': 'Unsent draft'}))
        self.assertEqual(200, response.status, response.body)
        draft = json.loads(response.body)
        self.assertEqual(account, draft['account_id'])
        self.assertEqual(self.senders[account], draft['reply']['selected_from']['address'])
        self.assertEqual([f'reply-{account}@example.test'],
                         [a['address'] for a in draft['reply']['to']])
        self.assertEqual(f'Re: Exact source {account}', draft['reply']['subject'])
        status = app.handle('GET', f'/mail/api/v2/accounts/{account}/send-status/{draft["operation_id"]}', headers)
        self.assertEqual('not_submitted', json.loads(status.body)['status'])
        self.assertEqual([], f.calls_for('send'))

    def test_four_accounts_cli_links_read_prepare_and_each_default_switch(self):
        inventory = self.fixture.invoke('accounts', {})['result']['accounts']
        self.assertEqual(set(self.accounts), {a['account_id'] for a in inventory})
        links = {a: self.issue(a) for a in self.accounts}
        self.assertEqual(4, len({v['locator'] for v in links.values()}))
        for default in self.accounts:
            with self.subTest(default=default):
                self.config['operations_adapter'] = self.config['mail_accounts'][default]['operations_adapter']
                self.save()
                app = self.fixture.app()
                for account, link in links.items():
                    self.preview(app, link, account)

    def test_account_incarnation_replacement_and_lost_registry_never_rebind(self):
        link = self.issue('g-personal')
        path = self.paths['g-personal']
        original = json.loads(path.read_text())
        changed = copy.deepcopy(original)
        changed['messages'][0]['identity_evidence']['namespace'] = 'fixture/g-personal/incarnation-two'
        path.write_text(json.dumps(changed))
        app = self.fixture.app()
        cookie, csrf = self.fixture.establish_session(app)
        headers = {**self.fixture.authenticated_headers(cookie, csrf), 'origin': fixtures.ORIGIN}
        for method, route, body in [('GET', f'/mail/api/v2/messages/{link["locator"]}', b''),
                ('POST', '/mail/api/v2/replies/prepare', json.dumps({'locator': link['locator'], 'body_text': 'draft'}))]:
            self.assertEqual(404, app.handle(method, route, headers, body).status)
        self.assertEqual([], self.fixture.calls_for('read'))
        path.write_text(json.dumps(original))
        # Offline disaster model, distinct from observation refresh. No production SQL.
        self.fixture.state_path.unlink()
        # A fresh service has no mail schema until its first stateful operation.
        # Initialize via the public listing, without reissuing the old link.
        self.fixture.invoke('list_account', {'account_id': 'g-personal', 'limit': 10})
        app = self.fixture.app()
        cookie, _ = self.fixture.establish_session(app)
        response = app.handle('GET', f'/mail/api/v2/messages/{link["locator"]}',
                              self.fixture.authenticated_headers(cookie))
        self.assertEqual(404, response.status)
        self.assertNotEqual(link['locator'], self.issue('g-personal')['locator'])
        self.assertEqual([], self.fixture.calls_for('send'))

    def test_mapped_lineage_refresh_succeeds_but_unestablished_command_cannot_link(self):
        account = 'account-a'
        path = self.paths[account]
        state = json.loads(path.read_text())
        item = state['messages'][0]
        item['identity_evidence']['continuity'] = 'mapped'
        self.config['mail_accounts'][account]['identity_capability'] = 'mapped'
        self.save()
        path.write_text(json.dumps(state))
        link = self.issue(account)
        # This port explicitly models an authoritative stable mapping. Its
        # evidence stays constant while the current folder-local handle changes.
        item['adapter_id'] = 'mapped-archive-92'
        path.write_text(json.dumps(state))
        with sqlite3.connect(self.fixture.state_path) as db:
            db.execute('DELETE FROM mail_source_references')
        self.preview(self.fixture.app(), link, account)
        item.pop('identity_evidence')
        path.write_text(json.dumps(state))
        listed = self.fixture.invoke('list_account', {'account_id': account, 'limit': 10})['result']
        result = self.fixture.invoke('issue_link', {'account_id': account,
            'source_ref': listed['messages'][0]['source_ref']})['result']
        self.assertEqual({'status': 'cannot_link', 'reason': 'identity_evidence_missing'}, result)
        self.assertEqual([], self.fixture.calls_for('send'))


class DovecotLifecycleFixtureCase(unittest.TestCase):
    def setUp(self):
        self.model = dovecot.DovecotServiceCase('runTest')
        self.model.setUp()
        self.addCleanup(self.model.doCleanups)
        self.f = self.model.fixture
        self.generations = {'INBOX': '123', 'Archive': '123'}
        original = DovecotIdentity.fetch_many
        def fetch_many(port, requests, body, deadline):
            result = original(port, requests, body, deadline)
            for folder, value in result.items():
                value['generation'] = self.generations[folder]
            return result
        patcher = patch.object(DovecotIdentity, 'fetch_many', fetch_many)
        patcher.start()
        self.addCleanup(patcher.stop)

    def preview(self, link):
        app = self.f.app()
        cookie, csrf = self.f.establish_session(app)
        headers = {**self.f.authenticated_headers(cookie, csrf), 'origin': fixtures.ORIGIN}
        self.assertEqual(200, app.handle('GET', urlsplit(link['url']).path, headers).status)
        value = app.handle('GET', f'/mail/api/v2/messages/{link["locator"]}', headers)
        self.assertEqual(200, value.status, value.body)
        self.assertEqual('native-a', json.loads(value.body)['source']['subject'])
        reply = app.handle('POST', '/mail/api/v2/replies/prepare', headers,
                          json.dumps({'locator': link['locator'], 'body_text': 'Unsent'}))
        self.assertEqual(200, reply.status, reply.body)
        self.assertEqual('native-a', json.loads(reply.body)['account_id'])
        self.assertEqual('reply@example.test', json.loads(reply.body)['reply']['to'][0]['address'])
        self.model.spawn.assert_not_called()

    def test_original_url_round_trip_uidvalidity_reindex_restart_observation_refresh(self):
        m = self.model
        link = m.issue()
        boxes = m.mailboxes['native-a']
        self.preview(link)
        boxes['Archive']['92'] = boxes['INBOX'].pop('1')
        boxes['INBOX']['1'] = dovecot.mail('unrelated', 'reused UID')
        self.preview(link)
        self.generations.update(INBOX='999', Archive='888')
        boxes['Archive']['201'] = boxes['Archive'].pop('92')
        # Rebuild ephemeral observations only, keeping the exact registry rows.
        before = m.state.connection.execute('SELECT * FROM mail_locators').fetchall()
        m.state.connection.execute('DELETE FROM mail_source_references')
        m.state.close()
        m.state = State(self.f.state_path)
        self.addCleanup(m.state.close)
        self.assertEqual(before, m.state.connection.execute('SELECT * FROM mail_locators').fetchall())
        self.preview(link)
        boxes['INBOX']['73'] = boxes['Archive'].pop('201')
        self.preview(link)
        self.assertIn(('native-a', 'fetch', 'INBOX', '73', 'body'), m.calls)
        m.spawn.assert_not_called()

    def test_duplicate_or_missing_message_id_is_not_identity_and_copy_blocks_preview(self):
        m = self.model
        for missing in (False, True):
            with self.subTest(missing_message_id=missing):
                boxes = m.mailboxes['native-a']
                boxes['INBOX'] = {'2': dovecot.mail('same-guid', 'native-a'),
                                  '1': dovecot.mail('other-guid', 'unrelated')}
                boxes['Archive'] = {}
                if missing:
                    for item in boxes['INBOX'].values():
                        for field in ('headers', 'body'):
                            item[field] = item[field].replace(b'Message-ID: <equal@example.test>\r\n', b'')
                source = m.source()
                link = m.service().issue_link('native-a', source)
                self.preview(link)
                boxes['Archive']['90'] = copy.deepcopy(boxes['INBOX']['2'])
                m.calls.clear()
                self.assertEqual({'status': 'cannot_link', 'reason': 'ambiguous_identity'},
                                 m.service().issue_link('native-a', source))
                for operation in (lambda: m.service().get_message(link['locator']),
                                  lambda: m.service().prepare_reply(link['locator'], 'draft')):
                    with self.assertRaises(PimcampError) as caught:
                        operation()
                    self.assertEqual('conflict', caught.exception.code)
                self.assertFalse(any(c[-1] == 'body' for c in m.calls))
                m.spawn.assert_not_called()

    def test_generation_or_guid_changes_during_listing_refuse_source_issuance(self):
        m = self.model
        original = DovecotIdentity.envelopes
        for mode in ('generation', 'guid'):
            with self.subTest(mode=mode):
                self.generations['INBOX'] = '123'
                m.mailboxes['native-a']['INBOX']['1'] = dovecot.mail('same-guid', 'native-a')
                def envelopes(port, folder, uids, deadline):
                    result = original(port, folder, uids, deadline)
                    if mode == 'generation':
                        self.generations[folder] = 'changed-generation'
                    else:
                        m.mailboxes['native-a'][folder]['1']['guid'] = 'changed-guid'
                    return result
                with patch.object(DovecotIdentity, 'envelopes', envelopes):
                    with self.assertRaises(PimcampError) as caught:
                        m.service().list_account({'account_id': 'native-a', 'limit': 10})
                self.assertEqual('conflict', caught.exception.code)
                # No inconsistent source reference is returned to issue a URL.
                m.spawn.assert_not_called()

    def test_incomplete_or_conflicting_lookup_cannot_prepare_wrong_source(self):
        m = self.model
        link = m.issue()
        original_fetch = DovecotIdentity.fetch_many
        for mode in ('failed-folder', 'conflicting-candidate'):
            with self.subTest(mode=mode):
                def search_many(port, folders, guid, deadline):
                    raise PimcampError('backend_unavailable', 'Synthetic inaccessible folder.')
                def fetch_many(port, requests, body, deadline):
                    result = original_fetch(port, requests, body, deadline)
                    for value in result.values():
                        for item in value['messages'].values():
                            item['guid'] = 'conflicting-guid'
                    return result
                m.calls.clear()
                method, replacement = ('search_many', search_many) if mode == 'failed-folder' else ('fetch_many', fetch_many)
                with patch.object(DovecotIdentity, method, replacement):
                    for operation in (lambda: m.service().get_message(link['locator']),
                                      lambda: m.service().prepare_reply(link['locator'], 'draft')):
                        with self.assertRaises(PimcampError) as caught:
                            operation()
                        self.assertEqual('backend_unavailable' if mode == 'failed-folder' else 'conflict', caught.exception.code)
                self.assertFalse(any(c[-1] == 'body' for c in m.calls))
                m.spawn.assert_not_called()
