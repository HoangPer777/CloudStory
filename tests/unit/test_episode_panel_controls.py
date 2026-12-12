import os
import unittest
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module


EPISODE_ID = 'ce81df81-c2a6-454c-8b27-a802f8ca3693'


def artifact(kind, sha):
    content = {'title': 'Story test', 'summary': 'Summary', 'panels': []} if kind == 'story' else {}
    return {'episode_id': EPISODE_ID, 'kind': kind, 'revision': 1, 'content': content, 'sha256': sha}


def approval(kind, sha):
    return {'episode_id': EPISODE_ID, 'kind': kind, 'revision': 1, 'sha256': sha}


def episode(status='AWAITING_STORY_APPROVAL', provider='live', approved=(), extra_artifacts=()):
    story = artifact('story', 'a' * 64)
    reference = artifact('reference', 'b' * 64)
    artifacts = [story, reference, *extra_artifacts]
    approvals = [approval(kind, {'story': 'a' * 64, 'reference': 'b' * 64, 'anchor': 'c' * 64}[kind])
                 for kind in approved]
    return {
        'id': EPISODE_ID, 'provider': provider, 'status': status, 'revision': 1,
        'theme': 'Theme', 'workflow_id': 'episode-' + EPISODE_ID,
        'artifacts': artifacts, 'approvals': approvals, 'operations': [],
    }


class EpisodePanelControlsTests(unittest.TestCase):
    def render(self, row):
        with patch.object(api_module.repo, 'get', return_value=row), patch.object(
            api_module.repo, 'context', return_value={'snapshot': {}}
        ), TestClient(app) as client:
            return client.get(f'/review/{EPISODE_ID}', auth=('owner', api_module.settings.review_token))

    def test_panel_one_requires_story_and_reference_approval(self):
        response = self.render(episode(approved=('story',)))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="generate-next-panel"', response.text)
        self.assertIn('Cần duyệt cả kịch bản và reference', response.text)

    def test_panel_one_is_available_after_both_approvals_and_requires_live_confirmation(self):
        response = self.render(episode(approved=('story', 'reference')))

        self.assertIn('id="generate-next-panel"', response.text)
        self.assertIn('data-sequence="1"', response.text)
        self.assertIn('id="confirm-live-panel"', response.text)
        self.assertIn('/api/v1/episodes/', response.text)

    def test_panel_two_requires_approved_anchor_and_uses_existing_episode_id(self):
        anchor = artifact('anchor', 'c' * 64)
        response = self.render(episode(approved=('story', 'reference', 'anchor'), extra_artifacts=(anchor,)))

        self.assertIn('data-sequence="2"', response.text)
        self.assertIn(f'data-episode-id="{EPISODE_ID}"', response.text)

    def test_cancelled_episode_has_no_panel_action(self):
        response = self.render(episode(status='CANCELLED', approved=('story', 'reference')))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="generate-next-panel"', response.text)

    def test_pipeline_mock_panel_action_does_not_show_live_cost_confirmation(self):
        response = self.render(episode(provider='pipeline_mock', approved=('story', 'reference')))

        self.assertIn('data-sequence="1"', response.text)
        self.assertNotIn('id="confirm-live-panel"', response.text)


if __name__ == '__main__':
    unittest.main()
