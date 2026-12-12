"""Mock-only durable workflow coverage for opt-in dialogue-in-image requests."""
import asyncio
import os
import subprocess
import sys
import time
import unittest
import uuid

from temporalio.client import Client
from fastapi.testclient import TestClient

from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.repository import Repository


class PanelDialogueGenerationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings.load()
        if '/cloudstory_test' not in cls.settings.database_url:
            raise RuntimeError('Integration tests require the isolated test database')
        cls.repo = Repository(cls.settings.database_url)
        cls.client = TestClient(app)
        cls.auth = ('owner', cls.settings.review_token)
        cls.env = dict(os.environ, CLOUDSTORY_TASK_QUEUE='dialogue-panel-test-' + uuid.uuid4().hex,
                       CLOUDSTORY_DAILY_SCHEDULE_ID='test-dialogue-panel-' + uuid.uuid4().hex)
        cls.worker = subprocess.Popen([sys.executable, '-B', '-m', 'cloudstory.workflows.worker'], env=cls.env)

    @classmethod
    def tearDownClass(cls):
        cls.worker.terminate()
        try:
            cls.worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.worker.kill()
            cls.worker.wait(timeout=5)

        async def remove_test_schedule():
            client = await Client.connect(cls.settings.temporal_address)
            try:
                await client.get_schedule_handle(cls.env['CLOUDSTORY_DAILY_SCHEDULE_ID']).delete()
            except Exception:
                pass

        asyncio.run(remove_test_schedule())
        cls.client.close()

    def wait_for(self, episode_id, predicate):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            row = self.repo.get(episode_id)
            if predicate(row):
                return row
            if self.worker.poll() is not None:
                self.fail('Temporal worker exited during dialogue-panel test')
            time.sleep(.25)
        self.fail('Dialogue-panel request did not reach expected state')

    def test_approved_story_queues_dialogue_panel_and_marks_artifact(self):
        story = self.client.post(
            '/api/v1/stories/generate', auth=self.auth,
            headers={'Idempotency-Key': 'dialogue-story-' + uuid.uuid4().hex},
            json={'theme': 'Mây gặp một vũng nước ' + uuid.uuid4().hex, 'mode': 'mock'},
        )
        self.assertEqual(story.status_code, 202, story.text)
        episode_id = story.json()['episode_id']
        row = self.wait_for(episode_id, lambda item: any(a['kind'] == 'story' for a in item['artifacts']))

        for kind in ('story', 'reference'):
            artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
            approved = self.client.post(
                f'/episodes/{episode_id}/approvals', auth=self.auth,
                json={'kind': kind, 'revision': row['revision'], 'sha256': artifact['sha256']},
            )
            self.assertEqual(approved.status_code, 202, approved.text)

        response = self.client.post(
            f'/api/v1/episodes/{episode_id}/panels/1/generate-with-dialogue', auth=self.auth,
            headers={'Idempotency-Key': 'dialogue-panel-' + uuid.uuid4().hex}, json={},
        )
        self.assertEqual(response.status_code, 202, response.text)
        row = self.wait_for(episode_id, lambda item: any(a['kind'] == 'anchor' for a in item['artifacts']))
        anchor = next(a for a in row['artifacts'] if a['kind'] == 'anchor')
        self.assertTrue(anchor['content']['dialogue_in_image'])
        self.assertEqual(row['status'], 'AWAITING_ANCHOR_APPROVAL')


if __name__ == '__main__':
    unittest.main()
