"""Mock-only generation requests through PostgreSQL and local Temporal."""
import asyncio
import os
import subprocess
import sys
import time
import unittest
import uuid
from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlsplit
from fastapi.testclient import TestClient
from temporalio.client import Client
from temporalio.service import RPCError
from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.workflows.activities import pipeline_step, process_generation_request


def require_mock_test_settings(settings):
    db = urlsplit(settings.database_url)
    if (db.hostname != 'foundation-test-db' or db.path != '/cloudstory_test'
            or db.query or settings.live_enabled or settings.local_no_auth
            or settings.media_root != '/tmp/cloudstory-test-media'
            or settings.temporal_address != 'foundation-temporal:7233'
            or os.environ.get('OPENROUTER_API_KEY')):
        raise RuntimeError('Generation integration tests require isolated mock-only Compose settings')


class DailyBaselineTests(unittest.TestCase):
    """Drive repository steps without a dispatcher racing the test fixtures."""

    def setUp(self):
        self.settings = Settings.load()
        require_mock_test_settings(self.settings)
        self.repo = Repository(self.settings.database_url)

    def approve(self, eid, kind):
        row = self.repo.get(eid)
        artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
        self.repo.approve(eid, kind, row['revision'], artifact['sha256'])

    def test_daily_baseline_rejects_unsafe_settings(self):
        for override in ({'live_enabled': True}, {'media_root': '/app/media'},
                         {'database_url': 'postgresql://foundation-test-db/cloudstory_test_other'},
                         {'temporal_address': 'other:7233'}):
            with self.subTest(field=next(iter(override))), self.assertRaises(RuntimeError):
                require_mock_test_settings(replace(self.settings, **override))

    def test_daily_baseline_legacy_and_full_pipeline(self):
        for mode, terminal in [('mock', 'MOCK_PREVIEW_COMPLETE'), ('pipeline_mock', 'COMPLETE')]:
            with self.subTest(mode=mode):
                key = 'baseline-' + uuid.uuid4().hex
                eid = str(self.repo.create(key, key, mode, self.settings.canon_root)['id'])

                def advance():
                    if mode == 'mock':
                        return self.repo.step(eid)
                    return pipeline_step(eid, self.repo, self.settings)

                self.assertEqual(advance(), 'AWAITING_STORY_APPROVAL')
                self.approve(eid, 'story')
                self.assertEqual(advance(), 'AWAITING_STORY_APPROVAL')
                self.approve(eid, 'reference')
                self.assertEqual(advance(), 'AWAITING_ANCHOR_APPROVAL')
                self.approve(eid, 'anchor')
                for _ in range(7):
                    status = advance()
                    if status == 'AWAITING_FINAL_APPROVAL':
                        self.approve(eid, 'final')
                    if status == terminal:
                        break
                self.assertEqual(status, terminal)
                row = self.repo.get(eid)
                kinds = {a['kind'] for a in row['artifacts']}
                expected = {'story', 'reference', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'}
                if mode == 'pipeline_mock':
                    expected.update({'story_lineage', 'final', 'bundle'}, {f'render_{n:02d}' for n in range(1, 6)})
                self.assertEqual(kinds, expected)
                self.assertTrue(all(op['cost_usd'] == 0 for op in row['operations']))

    def test_daily_baseline_batch_stops_at_raw(self):
        day = 'batch-' + uuid.uuid4().hex
        story = self.repo.create_daily_generation(day, self.settings.canon_root)
        eid = story['episode_id']
        self.assertEqual(process_generation_request(story['request_id']), 'COMPLETE')
        self.approve(eid, 'story')
        self.approve(eid, 'reference')
        batch = self.repo.create_panel_batch_generation(eid, day)['request']['id']
        for sequence in range(1, 6):
            step = self.repo.panel_batch_next_step(batch)
            self.assertEqual(step['phase'], 'GENERATE_PANEL')
            self.assertEqual(step['request']['panel_sequence'], sequence)
            self.assertEqual(process_generation_request(step['request']['id']), 'COMPLETE')
            if sequence == 1:
                self.assertEqual(self.repo.panel_batch_next_step(batch)['phase'], 'WAIT_FOR_ANCHOR_APPROVAL')
                self.approve(eid, 'anchor')
        self.assertEqual(self.repo.panel_batch_next_step(batch)['phase'], 'COMPLETE')
        row = self.repo.get(eid)
        self.assertEqual(row['status'], 'REVIEW_READY')
        self.assertEqual({a['kind'] for a in row['artifacts']}, {
            'story', 'story_lineage', 'reference', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'})

    def test_daily_baseline_gate_and_missing_usage(self):
        day = 'fixture-' + uuid.uuid4().hex
        eid = self.repo.create_daily_generation(day, self.settings.canon_root)['episode_id']
        self.assertEqual(pipeline_step(eid, self.repo, self.settings), 'AWAITING_STORY_APPROVAL')
        row = self.repo.get(eid)
        self.assertEqual(row['provider'], 'pipeline_mock')
        with self.assertRaisesRegex(Conflict, 'hash mismatch'):
            self.repo.approve(eid, 'story', row['revision'], '0' * 64)
        self.approve(eid, 'reference')
        with self.assertRaisesRegex(Conflict, 'Story and reference approval'):
            self.repo.create_daily_panel_generation(day, eid, 1)
        self.approve(eid, 'story')
        self.assertEqual(pipeline_step(eid, self.repo, self.settings), 'AWAITING_ANCHOR_APPROVAL')
        with self.assertRaisesRegex(Conflict, 'Anchor approval'):
            self.repo.create_daily_panel_generation(day, eid, 2)
        self.approve(eid, 'anchor')
        for _ in range(3):
            self.assertEqual(pipeline_step(eid, self.repo, self.settings), 'GENERATING_PANELS')
        self.assertEqual(self.repo.pipeline_action(eid)['action'], 'panel_05')
        status = self.repo.settle(eid, 'panel_05', {'panel_05': {'fixture': True}}, cost=None,
                                  next_status='GENERATING_PANELS')
        self.assertEqual(status, 'BLOCKED_COST')
        self.assertEqual(self.repo.pipeline_action(eid), {'status': 'BLOCKED_COST'})


class GenerationWorkflowIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings.load()
        require_mock_test_settings(cls.settings)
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

        row = self.wait_for(eid, lambda item: item['status'] == 'REVIEW_READY'
                            and self.repo.generation_request(result.json()['request_id'])['status'] == 'COMPLETE')
        self.assertEqual(row['status'], 'REVIEW_READY')
        request_status = self.client.get(f"/api/v1/requests/{result.json()['request_id']}", auth=self.auth)
        self.assertEqual(request_status.status_code, 200)
        self.assertEqual(request_status.json()['status'], 'COMPLETE')
        self.assertEqual(request_status.json()['artifact_url'], f'/episodes/{eid}/artifacts/panel_05')
        self.assertNotIn('error', request_status.json())
        self.assertEqual(len([a for a in row['artifacts'] if a['kind'] in
                              ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')]), 5)
        operation_count = len(row['operations'])
        duplicate = self.client.post(f'/api/v1/episodes/{eid}/panels/5/generate', auth=self.auth,
                                     headers={'Idempotency-Key': 'different-key-for-existing-panel'})
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json()['status'], 'COMPLETE')
        self.assertEqual(len(self.repo.get(eid)['operations']), operation_count)

    def test_daily_temporal_workflow_finishes_review_ready(self):
        day = 'test-' + uuid.uuid4().hex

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
            handle = await client.start_workflow(
                'DailyGenerationWorkflow', day, id='test-daily-' + uuid.uuid4().hex,
                task_queue=self.env['CLOUDSTORY_TASK_QUEUE'])
            for _ in range(80):
                rows = [r for r in await asyncio.to_thread(self.repo.list) if r['idempotency_key'] == 'daily:' + day]
                if rows:
                    break
                await asyncio.sleep(.25)
            self.assertEqual(len(rows), 1)
            eid = str(rows[0]['id'])
            for sequence, status, kinds in (
                    (1, 'AWAITING_STORY_APPROVAL', ('story', 'reference')),
                    (2, 'AWAITING_ANCHOR_APPROVAL', ('anchor',))):
                row = await asyncio.to_thread(self.wait_for, eid, lambda item: item['status'] == status)
                for kind in kinds:
                    self.assertEqual(self.repo.daily_gate(day, eid, sequence), 'WAIT')
                    artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
                    self.repo.approve(eid, kind, row['revision'], artifact['sha256'])
            return await asyncio.wait_for(handle.result(), timeout=90)
        self.assertEqual(asyncio.run(run()), 'REVIEW_READY')
        daily_rows = [row for row in self.repo.list() if row['idempotency_key'] == 'daily:' + day]
        self.assertEqual(len(daily_rows), 1)
        finished = self.repo.get(str(daily_rows[0]['id']))
        self.assertEqual(finished['status'], 'REVIEW_READY')
        self.assertEqual({a['kind'] for a in finished['approvals']}, {'story', 'reference', 'anchor'})
        self.assertEqual(len(finished['operations']), 6)
        self.assertEqual(len([a for a in finished['artifacts'] if a['kind'] in
                              ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')]), 5)
