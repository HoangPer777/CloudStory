"""Mock-only panel batch workflow through PostgreSQL and local Temporal."""
import os
import subprocess
import sys
import time
import unittest
import uuid
import asyncio

from fastapi.testclient import TestClient
from temporalio.client import Client
from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.repository import Repository


class PanelBatchGenerationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings.load()
        if '/cloudstory_test' not in cls.settings.database_url:
            raise RuntimeError('Integration tests require the isolated test database')
        cls.repo = Repository(cls.settings.database_url)
        cls.client = TestClient(app)
        cls.auth = ('owner', cls.settings.review_token)
        cls.env = dict(os.environ, CLOUDSTORY_TASK_QUEUE='panel-batch-test-' + uuid.uuid4().hex,
                       CLOUDSTORY_DAILY_SCHEDULE_ID='test-panel-batch-' + uuid.uuid4().hex)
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
                self.fail('Temporal worker exited during panel batch test')
            time.sleep(.25)
        self.fail('Panel batch did not reach expected state')

    def test_batch_pauses_for_anchor_approval_then_generates_panels_two_to_five(self):
        story_key = 'batch-story-' + uuid.uuid4().hex
        story_response = self.client.post(
            '/api/v1/stories/generate', auth=self.auth,
            headers={'Idempotency-Key': story_key},
            json={'theme': 'Một chiếc lá bay qua sân ' + uuid.uuid4().hex, 'mode': 'mock'},
        )
        self.assertEqual(story_response.status_code, 202, story_response.text)
        episode_id = story_response.json()['episode_id']
        row = self.wait_for(episode_id, lambda item: any(a['kind'] == 'story' for a in item['artifacts']))

        for kind in ('story', 'reference'):
            artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
            response = self.client.post(
                f'/episodes/{episode_id}/approvals', auth=self.auth,
                json={'kind': kind, 'revision': row['revision'], 'sha256': artifact['sha256']},
            )
            self.assertEqual(response.status_code, 202, response.text)

        batch_key = 'panel-batch-' + uuid.uuid4().hex
        response = self.client.post(
            f'/api/v1/episodes/{episode_id}/panels/generate-all', auth=self.auth,
            headers={'Idempotency-Key': batch_key}, json={'confirm_live': False},
        )
        self.assertEqual(response.status_code, 202, response.text)
        batch_id = response.json()['request_id']

        duplicate = self.client.post(
            f'/api/v1/episodes/{episode_id}/panels/generate-all', auth=self.auth,
            headers={'Idempotency-Key': batch_key}, json={'confirm_live': False},
        )
        self.assertEqual(duplicate.status_code, 202, duplicate.text)
        self.assertEqual(duplicate.json()['request_id'], batch_id)

        row = self.wait_for(
            episode_id,
            lambda item: any(a['kind'] == 'anchor' for a in item['artifacts'])
            and item['status'] == 'AWAITING_ANCHOR_APPROVAL',
        )
        self.assertFalse(any(a['kind'].startswith('panel_') for a in row['artifacts']))

        anchor = next(a for a in row['artifacts'] if a['kind'] == 'anchor')
        approval = self.client.post(
            f'/episodes/{episode_id}/approvals', auth=self.auth,
            json={'kind': 'anchor', 'revision': row['revision'], 'sha256': anchor['sha256']},
        )
        self.assertEqual(approval.status_code, 202, approval.text)

        row = self.wait_for(
            episode_id,
            lambda item: item.get('panel_batch', {}).get('status') == 'COMPLETE',
        )
        self.assertEqual(row['status'], 'REVIEW_READY')
        self.assertEqual(
            {a['kind'] for a in row['artifacts']} & {'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'},
            {'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'},
        )


if __name__ == '__main__':
    unittest.main()
