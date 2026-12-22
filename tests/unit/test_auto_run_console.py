import os
import unittest
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from fastapi.testclient import TestClient
import cloudstory.api as api


class AutoConsoleTests(unittest.TestCase):
    def setUp(self):
        self.eid = str(uuid4())
        self.path = '/auto-run/' + self.eid
        self.auth = ('owner', 'test-only-' * 5)
        settings = replace(api.settings, local_no_auth=True, live_enabled=False, review_token=self.auth[1])
        self.enterContext(patch.object(api, 'settings', settings))
        self.repo = self.enterContext(patch.object(api, 'repo'))
        self.client = TestClient(api.app, base_url='http://localhost')

    def test_owner_even_with_local_bypass(self):
        for path in ('/auto-run', self.path):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.repo.auto_run.assert_not_called()

    def test_create_defaults(self):
        r = self.client.get('/auto-run', auth=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertIn('value="mock" checked', r.text)
        self.assertIn('value="live" disabled', r.text)
        self.assertIn('stop-between-calls', r.text)
        self.assertIn('max="0.50"', r.text)
        self.assertNotIn(self.auth[1], r.text)

    def test_non_auto_and_invalid_uuid(self):
        self.repo.auto_run.return_value = None
        self.assertEqual(self.client.get('/auto-run/not-uuid', auth=self.auth).status_code, 422)
        self.assertEqual(self.client.get(self.path, auth=self.auth).status_code, 404)

    def test_monitor_uses_stored_threshold_only(self):
        self.repo.auto_run.return_value = {'policy': {'stop_usd':'0.23', 'panels':5}, 'request':'private-spec'}
        r = self.client.get(self.path, auth=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertIn('0.23 USD', r.text)
        self.assertNotIn('private-spec', r.text)
        self.assertNotIn('id="create"', r.text)
        self.assertIn('/review/' + self.eid, r.text)

    def test_auto_review_no_manual_buttons(self):
        self.repo.get.return_value = dict(id=self.eid, provider='pipeline_mock', revision=1,
            status='AWAITING_STORY_APPROVAL', approval_mode='auto', theme='Mây', operations=[],
            artifacts=[dict(kind='story',revision=1,sha256='abc',content=dict(title='Mây',panels=[]))], approvals=[])
        self.repo.context.return_value = {'snapshot':{}}
        r = self.client.get('/review/' + self.eid, auth=self.auth)
        self.assertIn(self.path, r.text)
        self.assertNotIn(' data-kind=', r.text)
        self.assertNotIn('id="generate-all-panels"', r.text)
