"""Owner-only, idempotent image policy fork; no database/provider writes in unit tests."""
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
import cloudstory.api as api_module
from cloudstory.persistence.repository import Conflict


class ImageDialogueApiTests(unittest.TestCase):
    def test_creative_mode_is_explicit_and_validated(self):
        from pydantic import ValidationError
        self.assertIsNone(api_module.GenerateStory(theme='Mây').creative_mode)
        with self.assertRaises(ValidationError):
            api_module.GenerateStory(theme='Mây', writer_vision=True)
        body = api_module.GenerateStory(theme='Mây', creative_mode='AUTO', writer_vision=True, panel_references=True)
        with patch.object(api_module.repo, 'create_generation_story', return_value={'id':'offline'}) as create, \
             patch.object(api_module.repo, 'story_generation_request',
                          return_value=dict(id='test', workflow_id='test', status='PENDING')):
            api_module.generate_story(body, 'test')
        self.assertEqual(create.call_args.kwargs, dict(creative_mode='AUTO', writer_vision=True, panel_references=True))
    def setUp(self):
        self.eid = 'fc96c6de-b492-4d2e-b102-7461acd3b56d'
        self.url = f'/api/v1/episodes/{self.eid}/image-dialogue-fork'
        self.body = {'revision': 1, 'story_sha256': 'a' * 64, 'reference_sha256': 'b' * 64, 'confirm_paid': True}
        self.settings = replace(api_module.settings, live_enabled=True, openrouter_key_fingerprint='c' * 64)
        self.auth = ('owner', self.settings.review_token)

    def test_owner_required_even_with_local_review_bypass(self):
        with patch.object(api_module, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api_module.repo, 'fork_image_dialogue') as fork, \
                TestClient(api_module.app, base_url='http://localhost') as client:
            response = client.post(self.url, headers={'Idempotency-Key': 'fork-1'}, json=self.body)
        self.assertEqual(response.status_code, 401)
        fork.assert_not_called()

    def test_fork_requires_strict_confirmation_hashes_and_idempotency(self):
        with patch.object(api_module, 'settings', self.settings), patch.object(api_module.repo, 'fork_image_dialogue') as fork, \
                TestClient(api_module.app) as client:
            for change in ({'confirm_paid': False}, {'confirm_paid': 1}, {'revision': '1'},
                           {'story_sha256': 'bad'}, {'api_key': 'never accepted'}):
                self.assertEqual(client.post(self.url, auth=self.auth, headers={'Idempotency-Key': 'fork-1'},
                                             json={**self.body, **change}).status_code, 422)
            self.assertEqual(client.post(self.url, auth=self.auth, json=self.body).status_code, 422)
        fork.assert_not_called()

    def test_fork_forwards_fixed_runtime_and_returns_existing_without_new_job(self):
        with patch.object(api_module, 'settings', self.settings), \
                patch.object(api_module.repo, 'fork_image_dialogue', return_value={
                    'episode_id': self.eid, 'existing': True, 'image_text_mode': 'model_bubbles'}) as fork, \
                TestClient(api_module.app) as client:
            response = client.post(self.url, auth=self.auth, headers={'Idempotency-Key': 'fork-1'}, json=self.body)
        self.assertEqual(response.status_code, 200)
        fork.assert_called_once_with(self.eid, 1, 'a' * 64, 'b' * 64, 'fork-1',
                                     self.settings.media_root, 'c' * 64)

    def test_conflicting_or_missing_source_fails_without_dispatch(self):
        for error, code in ((Conflict('Source changed'), 409), (KeyError(self.eid), 404)):
            with patch.object(api_module, 'settings', self.settings), \
                    patch.object(api_module.repo, 'fork_image_dialogue', side_effect=error), \
                    TestClient(api_module.app) as client:
                self.assertEqual(client.post(self.url, auth=self.auth, headers={'Idempotency-Key': 'fork-1'},
                                             json=self.body).status_code, code)
