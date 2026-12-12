import os
import unittest
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module


EPISODE_ID = 'ce81df81-c2a6-454c-8b27-a802f8ca3693'
STORY_HASH = 'a' * 64
REFERENCE_HASH = 'b' * 64


def make_episode(*, provider='live', batch=None):
    story = {'episode_id': EPISODE_ID, 'kind': 'story', 'revision': 1,
             'sha256': STORY_HASH, 'content': {'title': 'Story', 'summary': 'Summary', 'panels': []}}
    reference = {'episode_id': EPISODE_ID, 'kind': 'reference', 'revision': 1,
                 'sha256': REFERENCE_HASH, 'content': {}}
    return {
        'id': EPISODE_ID, 'provider': provider, 'status': 'AWAITING_STORY_APPROVAL',
        'revision': 1, 'theme': 'A theme', 'workflow_id': 'episode-' + EPISODE_ID,
        'artifacts': [story, reference],
        'approvals': [
            {'episode_id': EPISODE_ID, 'kind': 'story', 'revision': 1, 'sha256': STORY_HASH},
            {'episode_id': EPISODE_ID, 'kind': 'reference', 'revision': 1, 'sha256': REFERENCE_HASH},
        ],
        'operations': [], 'panel_batch': batch,
    }


class PanelBatchGenerationTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.auth = ('owner', api_module.settings.review_token)
        self.live_settings = api_module.settings.__class__(
            **{**api_module.settings.__dict__, 'live_enabled': True}
        )

    def tearDown(self):
        self.client.close()

    def test_live_batch_requires_confirmation_and_live_enabled(self):
        with patch.object(api_module, 'settings', self.live_settings), patch.object(
                api_module.repo, 'get', return_value=make_episode()), patch.object(
                api_module.repo, 'create_panel_batch_generation') as create:
            missing_confirmation = self.client.post(
                f'/api/v1/episodes/{EPISODE_ID}/panels/generate-all',
                auth=self.auth, headers={'Idempotency-Key': 'batch-live-1'}, json={},
            )
            disabled_settings = api_module.settings.__class__(
                **{**api_module.settings.__dict__, 'live_enabled': False}
            )
            with patch.object(api_module, 'settings', disabled_settings):
                disabled = self.client.post(
                    f'/api/v1/episodes/{EPISODE_ID}/panels/generate-all',
                    auth=self.auth, headers={'Idempotency-Key': 'batch-live-2'},
                    json={'confirm_live': True},
                )

        self.assertEqual(missing_confirmation.status_code, 400)
        self.assertEqual(disabled.status_code, 403)
        create.assert_not_called()

    def test_live_batch_enqueues_one_durable_idempotent_request(self):
        request = {
            'id': '59685915-2577-48cb-8084-091fb8dc6b45',
            'workflow_id': 'panel-batch-' + EPISODE_ID, 'status': 'PENDING',
        }
        with patch.object(api_module, 'settings', self.live_settings), patch.object(
                api_module.repo, 'get', return_value=make_episode()), patch.object(
                api_module.repo, 'create_panel_batch_generation',
                return_value={'existing': False, 'request': request}) as create:
            response = self.client.post(
                f'/api/v1/episodes/{EPISODE_ID}/panels/generate-all',
                auth=self.auth, headers={'Idempotency-Key': 'review-batch-1'},
                json={'confirm_live': True},
            )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['request_id'], request['id'])
        self.assertTrue(response.json()['waits_for_anchor_approval'])
        create.assert_called_once_with(EPISODE_ID, 'review-batch-1')

    def test_internal_batch_idempotency_namespace_is_reserved(self):
        with patch.object(api_module.repo, 'get', return_value=make_episode()), TestClient(app) as client:
            response = client.post(
                f'/api/v1/episodes/{EPISODE_ID}/panels/generate-all',
                auth=self.auth, headers={'Idempotency-Key': 'batch:internal'}, json={},
            )

        self.assertEqual(response.status_code, 400)

    def test_review_page_offers_batch_after_story_and_reference_approval(self):
        with patch.object(api_module.repo, 'get', return_value=make_episode()), patch.object(
                api_module.repo, 'context', return_value={'snapshot': {}}):
            response = self.client.get(f'/review/{EPISODE_ID}', auth=self.auth)

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="generate-panel-batch"', response.text)
        self.assertIn('id="confirm-live-batch"', response.text)
        self.assertIn('/panels/generate-all', response.text)

    def test_review_page_hides_batch_action_when_batch_is_active(self):
        batch = {'id': '59685915-2577-48cb-8084-091fb8dc6b45', 'status': 'RUNNING'}
        row = make_episode(batch=batch)
        row['status'] = 'AWAITING_ANCHOR_APPROVAL'
        row['artifacts'].append({
            'episode_id': EPISODE_ID, 'kind': 'anchor', 'revision': 1,
            'sha256': 'c' * 64, 'content': {'blob': {}},
        })
        with patch.object(api_module.repo, 'get', return_value=row), patch.object(
                api_module.repo, 'context', return_value={'snapshot': {}}):
            response = self.client.get(f'/review/{EPISODE_ID}', auth=self.auth)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="generate-panel-batch"', response.text)
        self.assertIn('Batch đang chờ bạn duyệt ảnh đầu', response.text)


if __name__ == '__main__':
    unittest.main()
