"""L2 synthetic transport authority; no SMTP/provider proof or real mail."""

import json
import unittest

from tests import test_mail_v2 as fixtures


class SendOutcomeFixtureCase(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.MailV2Case('runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        config = json.loads(self.f.config_path.read_text())
        config['adapter_wait_seconds'] = 0.2
        self.f.config_path.write_text(json.dumps(config))

    def session(self, app):
        cookie, csrf = self.f.establish_session(app)
        return {**self.f.authenticated_headers(cookie, csrf), 'origin': fixtures.ORIGIN}

    def prepare(self, app, locator, headers):
        response = app.handle('POST', '/mail/api/v2/replies/prepare', headers,
                             json.dumps({'locator': locator, 'body_text': 'Explicit synthetic submission'}))
        self.assertEqual(200, response.status)
        draft = json.loads(response.body)
        reply = draft['reply']
        payload = {'account_id': 'account-a', 'locator': locator,
                   'from': {k: reply['from_choices'][0][k] for k in ('name', 'address')},
                   **{k: reply[k] for k in ('to', 'cc', 'bcc', 'subject', 'body_text')}}
        return draft['operation_id'], payload

    def test_acceptance_timeout_restart_without_authority_unknown_then_authority_resolves(self):
        f = self.f
        locator, _ = f.linked_locator()
        data = json.loads(f.adapter_state.read_text())
        data['behavior'] = {'send': 'accepted_then_timeout'}
        f.adapter_state.write_text(json.dumps(data))
        app = f.app()
        headers = self.session(app)
        operation, payload = self.prepare(app, locator, headers)
        route = f'/mail/api/v2/replies/{operation}/submit'
        status_route = f'/mail/api/v2/accounts/account-a/send-status/{operation}'
        self.assertEqual(409, app.handle('POST', route, headers, json.dumps(payload)).status)
        self.assertEqual(1, json.loads(f.adapter_state.read_text())['accepted_submissions'])
        # Reopen real application/state, with no provider outcome authority.
        app = f.app()
        headers = self.session(app)
        for _ in range(2):
            status = json.loads(app.handle('GET', status_route, headers).body)
            self.assertEqual('unknown', status['status'])
            self.assertFalse(status['retry_eligible'])
            self.assertEqual(409, app.handle('POST', route, headers, json.dumps(payload)).status)
        self.assertEqual(1, len(f.calls_for('send')))
        consulted = []
        def authority(principal, account, op):
            consulted.append((principal, account, op))
            self.assertEqual(('human-operator', 'account-a', operation), (principal, account, op))
            # This controlled fixture has precisely one submission and can
            # authoritatively bind its acceptance ledger to this operation.
            return 'sent' if json.loads(f.adapter_state.read_text()).get('accepted_submissions') == 1 else None
        app = f.app(status_reconciler=authority)
        headers = self.session(app)
        status = json.loads(app.handle('GET', status_route, headers).body)
        self.assertEqual('sent', status['status'])
        self.assertFalse(status['retry_eligible'])
        self.assertEqual(1, len(consulted))
        # Status reconciliation is read-only. Without its authority, the
        # durable local unknown remains unknown and must still block retry.
        app = f.app()
        headers = self.session(app)
        self.assertEqual('unknown', json.loads(app.handle('GET', status_route, headers).body)['status'])
        self.assertEqual(409, app.handle('POST', route, headers, json.dumps(payload)).status)
        self.assertEqual(1, len(f.calls_for('send')))
        self.assertEqual(1, json.loads(f.adapter_state.read_text())['accepted_submissions'])

    def test_proven_pre_call_failure_requires_deliberate_retry_of_same_snapshot(self):
        f = self.f
        locator, _ = f.linked_locator()
        app = f.app()
        headers = self.session(app)
        operation, payload = self.prepare(app, locator, headers)
        route = f'/mail/api/v2/replies/{operation}/submit'
        data = json.loads(f.adapter_state.read_text())
        original = data['messages']
        data['messages'] = []
        f.adapter_state.write_text(json.dumps(data))
        self.assertEqual(404, app.handle('POST', route, headers, json.dumps(payload)).status)
        status_route = f'/mail/api/v2/accounts/account-a/send-status/{operation}'
        status = json.loads(app.handle('GET', status_route, headers).body)
        self.assertEqual('not_submitted', status['status'])
        self.assertTrue(status['retry_eligible'])
        self.assertEqual([], f.calls_for('send'))
        data['messages'] = original
        f.adapter_state.write_text(json.dumps(data))
        app = f.app()
        headers = self.session(app)
        self.assertEqual('not_submitted', json.loads(app.handle('GET', status_route, headers).body)['status'])
        self.assertEqual([], f.calls_for('send'))
        self.assertEqual(200, app.handle('POST', route, headers, json.dumps(payload)).status)
        self.assertEqual(1, len(f.calls_for('send')))
