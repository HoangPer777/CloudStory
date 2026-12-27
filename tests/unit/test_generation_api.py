import os
import unittest
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module
from cloudstory.persistence.repository import Conflict


class GenerationApiTests(unittest.TestCase):
    def test_abandoned_episode_cannot_queue_another_panel(self):
        with patch.object(api_module.repo, 'create_panel_generation',
                          side_effect=Conflict('Episode was abandoned; live panel generation is disabled')) as create, \
                TestClient(app) as client:
            response = client.post(
                '/api/v1/episodes/c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a/panels/1/generate',
                auth=('owner', api_module.settings.review_token), headers={'Idempotency-Key': 'cancelled-panel'})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('api_key', response.text.lower())
        create.assert_called_once()

    def test_story_endpoint_returns_async_mock_request(self):
        episode = {'id': 'c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a', 'provider': 'pipeline_mock', 'status': 'QUEUED'}
        request = {'id': 'b883bc42-6b07-47e7-84e8-09f4aa0ec80b', 'workflow_id': 'generation-story-test', 'status': 'PENDING'}
        with patch.object(api_module.repo, 'create_generation_story', return_value=episode) as create, \
             patch.object(api_module.repo, 'story_generation_request', return_value=request), \
             TestClient(app) as client:
            response = client.post('/api/v1/stories/generate', auth=('owner', api_module.settings.review_token),
                                   headers={'Idempotency-Key': 'unit-story-1'}, json={'theme': 'Một ngày nhiều mây'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['request_id'], request['id'])
        self.assertEqual(response.json()['provider'], 'mock')
        create.assert_called_once()

    def test_story_endpoint_can_create_live_request_when_enabled(self):
        episode = {'id': 'c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a', 'provider': 'live', 'status': 'QUEUED'}
        request = {'id': 'b883bc42-6b07-47e7-84e8-09f4aa0ec80b', 'workflow_id': 'generation-story-live', 'status': 'PENDING'}
        with patch.object(api_module, 'settings', api_module.settings.__class__(
                **{**api_module.settings.__dict__, 'live_enabled': True})), \
             patch.object(api_module.repo, 'create_generation_story', return_value=episode) as create, \
             patch.object(api_module.repo, 'story_generation_request', return_value=request), \
             TestClient(app) as client:
            response = client.post('/api/v1/stories/generate', auth=('owner', api_module.settings.review_token),
                                   headers={'Idempotency-Key': 'unit-live-story'},
                                   json={'theme': 'Một ngày nhiều mây', 'mode': 'live'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['provider'], 'live')
        create.assert_called_once_with('unit-live-story', 'Một ngày nhiều mây', api_module.settings.canon_root, 'live')

    def test_story_endpoint_rejects_live_when_disabled(self):
        with TestClient(app) as client:
            response = client.post('/api/v1/stories/generate', auth=('owner', api_module.settings.review_token),
                                   headers={'Idempotency-Key': 'unit-live-disabled'},
                                   json={'theme': 'Test', 'mode': 'live'})
        self.assertEqual(response.status_code, 403)

    def test_panel_endpoint_uses_idempotency_key_and_sequence(self):
        request = {'id': 'a1f4b78a-20d3-4774-a744-9e55b67c1b9f', 'workflow_id': 'generation-panel-test', 'status': 'PENDING'}
        with patch.object(api_module.repo, 'create_panel_generation', return_value={'existing': False, 'request': request}) as create, \
             TestClient(app) as client:
            response = client.post('/api/v1/episodes/c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a/panels/3/generate',
                                   auth=('owner', api_module.settings.review_token),
                                   headers={'Idempotency-Key': 'unit-panel-1'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['panel_sequence'], 3)
        create.assert_called_once_with('c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a', 3, 'unit-panel-1')

    def test_dialogue_panel_endpoint_queues_opt_in_generation(self):
        request = {'id': 'a1f4b78a-20d3-4774-a744-9e55b67c1b9f',
                   'workflow_id': 'generation-panel-test', 'status': 'PENDING'}
        with patch.object(api_module.repo, 'get', return_value={'provider': 'live'}), \
             patch.object(api_module, 'settings', api_module.settings.__class__(
                 **{**api_module.settings.__dict__, 'live_enabled': True})), \
             patch.object(api_module.repo, 'create_panel_generation',
                          return_value={'existing': False, 'request': request}) as create, \
             TestClient(app) as client:
            response = client.post(
                '/api/v1/episodes/c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a/panels/3/generate-with-dialogue',
                auth=('owner', api_module.settings.review_token),
                headers={'Idempotency-Key': 'unit-dialogue-panel'}, json={'confirm_live': True})
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()['dialogue_in_image'])
        create.assert_called_once_with('c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a', 3,
                                       'dialogue:unit-dialogue-panel', include_dialogue=True)

    def test_dialogue_panel_endpoint_requires_live_confirmation(self):
        with patch.object(api_module.repo, 'get', return_value={'provider': 'live'}), \
             patch.object(api_module, 'settings', api_module.settings.__class__(
                 **{**api_module.settings.__dict__, 'live_enabled': True})), \
             patch.object(api_module.repo, 'create_panel_generation') as create, \
             TestClient(app) as client:
            response = client.post(
                '/api/v1/episodes/c6a3e4c0-734b-4d65-ae1a-99e0a2ba639a/panels/3/generate-with-dialogue',
                auth=('owner', api_module.settings.review_token),
                headers={'Idempotency-Key': 'unit-dialogue-unconfirmed'}, json={})
        self.assertEqual(response.status_code, 400)
        create.assert_not_called()

    def test_daily_idempotency_namespace_is_reserved(self):
        with TestClient(app) as client:
            response = client.post('/api/v1/stories/generate', auth=('owner', api_module.settings.review_token),
                                   headers={'Idempotency-Key': 'daily:caller'}, json={'theme': 'Test'})
        self.assertEqual(response.status_code, 400)
