"""Mock-only generation requests through PostgreSQL and local Temporal."""
import asyncio
import os
import subprocess
import sys
import time
import unittest
import uuid
from datetime import timedelta
from fastapi.testclient import TestClient
from temporalio.client import Client
from temporalio.service import RPCError
from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.repository import Repository


class GenerationWorkflowIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings.load()
        if '/cloudstory_test' not in cls.settings.database_url:
            raise RuntimeError('Integration tests require the isolated test database')
        cls.repo = Repository(cls.settings.database_url)
        cls.client = TestClient(app)
        cls.auth = ('owner', cls.settings.review_token)
        cls.schedule_id = 'test-cloudstory-daily-' + uuid.uuid4().hex
        cls.env = dict(os.environ, CLOUDSTORY_TASK_QUEUE='generation-test-' + uuid.uuid4().hex,
                       CLOUDSTORY_DAILY_SCHEDULE_ID=cls.schedule_id)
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
                await client.get_schedule_handle(cls.schedule_id).delete()
            except Exception:
                pass
        asyncio.run(remove_test_schedule())
        cls.client.close()

    def wait_for(self, episode_id, predicate):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            row = self.repo.get(episode_id)
            if predicate(row):
                return row
            if self.worker.poll() is not None:
                self.fail('Temporal worker exited during generation test')
            time.sleep(.25)
        self.fail('Generation did not reach expected state')

    def test_story_then_individual_panels_and_duplicate_is_safe(self):
        key = 'story-' + uuid.uuid4().hex
        theme = 'Một chiếc lá bay qua sân ' + uuid.uuid4().hex
        response = self.client.post('/api/v1/stories/generate', auth=self.auth,
                                    headers={'Idempotency-Key': key}, json={'theme': theme})
        self.assertEqual(response.status_code, 202, response.text)
        eid = response.json()['episode_id']
        duplicate_story = self.client.post('/api/v1/stories/generate', auth=self.auth,
                                            headers={'Idempotency-Key': key}, json={'theme': theme})
        self.assertEqual(duplicate_story.status_code, 202)
        self.assertEqual(duplicate_story.json()['episode_id'], eid)
        row = self.wait_for(eid, lambda item: any(a['kind'] == 'story' for a in item['artifacts']))
        self.assertEqual(row['status'], 'AWAITING_STORY_APPROVAL')
        self.assertEqual(row['approvals'], [])

        for kind in ('story', 'reference'):
            artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
            approval = self.client.post(f'/episodes/{eid}/approvals', auth=self.auth,
                                         json={'kind': kind, 'revision': row['revision'], 'sha256': artifact['sha256']})
            self.assertEqual(approval.status_code, 202, approval.text)

        for sequence in range(1, 6):
            request_key = f'panel-{sequence}-' + uuid.uuid4().hex
            result = self.client.post(f'/api/v1/episodes/{eid}/panels/{sequence}/generate', auth=self.auth,
                                      headers={'Idempotency-Key': request_key})
            self.assertEqual(result.status_code, 202, result.text)
            artifact_kind = 'anchor' if sequence == 1 else f'panel_{sequence:02d}'
            row = self.wait_for(eid, lambda item, kind=artifact_kind:
                                any(a['kind'] == kind for a in item['artifacts']))
            if sequence == 1:
                artifact = next(a for a in row['artifacts'] if a['kind'] == 'anchor')
                approval = self.client.post(f'/episodes/{eid}/approvals', auth=self.auth,
                                             json={'kind': 'anchor', 'revision': row['revision'],
                                                   'sha256': artifact['sha256']})
                self.assertEqual(approval.status_code, 202, approval.text)

        row = self.wait_for(eid, lambda item: item['status'] == 'REVIEW_READY')
        self.assertEqual(row['status'], 'REVIEW_READY')
        self.assertEqual(len([a for a in row['artifacts'] if a['kind'] in
                              ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')]), 5)
        operation_count = len(row['operations'])
        duplicate = self.client.post(f'/api/v1/episodes/{eid}/panels/5/generate', auth=self.auth,
                                     headers={'Idempotency-Key': 'different-key-for-existing-panel'})
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json()['status'], 'COMPLETE')
        self.assertEqual(len(self.repo.get(eid)['operations']), operation_count)

    def test_daily_temporal_workflow_finishes_review_ready(self):
        async def run():
            client = await Client.connect(self.settings.temporal_address)
            handle = client.get_schedule_handle(self.schedule_id)
            schedule = None
            for _ in range(40):
                try:
                    schedule = await handle.describe()
                    break
                except RPCError:
                    await asyncio.sleep(.25)
            self.assertIsNotNone(schedule, 'Temporal worker did not create its daily schedule')
            for _ in range(40):
                if schedule.schedule.policy.catchup_window == timedelta(minutes=5):
                    break
                await asyncio.sleep(.25)
                schedule = await handle.describe()
            calendar = schedule.schedule.spec.calendars[0]
            self.assertEqual(calendar.hour[0].start, 9)
            self.assertEqual(calendar.minute[0].start, 0)
            self.assertEqual(schedule.schedule.spec.time_zone_name, 'Asia/Ho_Chi_Minh')
            self.assertEqual(schedule.schedule.policy.catchup_window.total_seconds(), 300)
            day = 'test-' + uuid.uuid4().hex
            handle = await client.start_workflow(
                'DailyGenerationWorkflow', day, id='test-daily-' + uuid.uuid4().hex,
                task_queue=self.env['CLOUDSTORY_TASK_QUEUE'])
            return await handle.result()
        self.assertEqual(asyncio.run(run()), 'REVIEW_READY')
        daily_rows = [row for row in self.repo.list() if row['theme'].startswith('Một khoảnh khắc đời thường nhỏ của Mây ·')]
        self.assertTrue(daily_rows)
        latest = daily_rows[0]
        finished = self.repo.get(str(latest['id']))
        self.assertEqual(finished['status'], 'REVIEW_READY')
        self.assertEqual(len([a for a in finished['artifacts'] if a['kind'] in
                              ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')]), 5)
