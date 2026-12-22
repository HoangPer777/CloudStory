import os
import unittest
from dataclasses import replace
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from fastapi.testclient import TestClient
import cloudstory.api as api


class AutoEpisodeApiTests(unittest.TestCase):
    def setUp(self):
        self.body = {'theme': 'Một buổi chiều', 'mode': 'live', 'approval_mode': 'auto',
                     'confirm_paid': True, 'data_consent': True, 'accept_soft_overrun': True,
                     'budget_mode': 'stop-between-calls', 'stop_usd': '.50'}
        self.settings = replace(api.settings, live_enabled=True)
        self.auth = ('owner', self.settings.review_token)
        self.headers = {'Idempotency-Key': 'auto-api-fixture'}

    def test_owner_auth_never_inherits_local_review_bypass(self):
        with patch.object(api, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api.repo, 'create_auto_run') as create, \
                TestClient(api.app, base_url='http://localhost') as client:
            self.assertEqual(client.post('/api/v1/episodes/run', json=self.body, headers=self.headers).status_code, 401)
        create.assert_not_called()

    def test_strict_contract_rejects_missing_consent_overrides_and_bad_limits(self):
        with patch.object(api, 'settings', self.settings), patch.object(api.repo, 'create_auto_run') as create, TestClient(api.app) as client:
            for change in ({'confirm_paid': 1}, {'data_consent': 'true'}, {'accept_soft_overrun': False},
                           {'stop_usd': '.51'}, {'stop_usd': 'NaN'}, {'approval_mode': 'manual'},
                           {'model': 'other/model'}, {'api_key': 'not-accepted'}, {'theme': '   '},
                           {'expires_at': '2099-01-01T00:00:00Z'}):
                with self.subTest(change=change):
                    self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, headers=self.headers,
                                                 json={**self.body, **change}).status_code, 422)
            self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, json=self.body).status_code, 422)
        create.assert_not_called()

    def test_accepts_background_run_and_returns_polling_contract(self):
        eid = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
        with patch.object(api, 'settings', self.settings), \
                patch.object(api.repo, 'create_auto_run', return_value=eid) as create, \
                patch.object(api.repo, 'get', return_value={'status': 'QUEUED', 'policy_version': 'auto-episode/v1', 'download_url': None}), \
                TestClient(api.app) as client:
            response = client.post('/api/v1/episodes/run', auth=self.auth, headers=self.headers, json=self.body)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['status_url'], '/episodes/' + eid)
        self.assertIsNone(response.json()['download_url'])
        self.assertEqual(create.call_args.args[1]['stop_usd'], '0.5')

    def test_live_disabled_but_mock_is_available_without_paid_consent(self):
        with patch.object(api, 'settings', replace(self.settings, live_enabled=False)), \
                patch.object(api.repo, 'create_auto_run') as create, TestClient(api.app) as client:
            self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, headers=self.headers, json=self.body).status_code, 403)
        create.assert_not_called()
        mock = api.AutoEpisodeRun(theme='Demo', mode='mock', approval_mode='auto', stop_usd='.5')
        self.assertFalse(mock.confirm_paid)

    def test_cancel_requires_owner_strict_confirmation_and_reason(self):
        url = '/api/v1/episodes/7a6b6674-6db0-45ec-b3b2-8286ab88d601/run/cancel'
        with patch.object(api, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api.repo, 'cancel_auto_run', return_value={'cancel_requested': True}) as cancel, \
                TestClient(api.app, base_url='http://localhost') as client:
            self.assertEqual(client.post(url, json={'confirm_cancel': True, 'reason': 'Dừng'}).status_code, 401)
            for body in ({'confirm_cancel': 1, 'reason': 'Dừng'}, {'confirm_cancel': True, 'reason': '  '}):
                self.assertEqual(client.post(url, auth=self.auth, json=body).status_code, 422)
            self.assertEqual(client.post(url, auth=self.auth, json={'confirm_cancel': True, 'reason': 'Dừng'}).status_code, 202)
        cancel.assert_called_once()
