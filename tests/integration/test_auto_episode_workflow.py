"""Real local Temporal/DB, mock-only transport; no production or paid execution."""
import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client
from temporalio.worker import Worker
from test_generation_workflow import require_mock_test_settings

from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Repository
from cloudstory.workflows.activities import (
    advance_auto_episode,
    quarantine_auto_episode,
)
from cloudstory.workflows.auto import AutoEpisodeWorkflow


class AutoTemporalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings.load(); require_mock_test_settings(cls.settings)
        cls.repo = Repository(cls.settings.database_url)
        cls.http = TestClient(app)
        cls.auth = ('owner', cls.settings.review_token)
        cls.schedule_id = 'test-auto-schedule-' + uuid4().hex
        cls.env = dict(os.environ, CLOUDSTORY_TASK_QUEUE='test-auto-' + uuid4().hex,
                       CLOUDSTORY_DAILY_SCHEDULE_ID=cls.schedule_id)
        cls.start_worker()

    @classmethod
    def start_worker(cls):
        cls.worker = subprocess.Popen([sys.executable, '-B', '-m', 'cloudstory.workflows.worker'], env=cls.env)

    @classmethod
    def stop_worker(cls):
        cls.worker.terminate()
        try:
            cls.worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.worker.kill(); cls.worker.wait(timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.stop_worker()
        async def cleanup():
            client = await Client.connect(cls.settings.temporal_address)
            try:
                await client.get_schedule_handle(cls.schedule_id).delete()
            except Exception:
                pass
        asyncio.run(cleanup())
        cls.http.close()

    def create(self):
        response = self.http.post('/api/v1/episodes/run', auth=self.auth,
            headers={'Idempotency-Key': uuid4().hex}, json={
                'theme': 'Temporal auto fixture ' + uuid4().hex, 'mode': 'mock',
                'approval_mode': 'auto', 'stop_usd': '.5'})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()['episode_id']

    def wait(self, eid, predicate, timeout=150):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = self.repo.get(eid)
            if predicate(row):
                return row
            if row['status'] in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'BLOCKED_CONFIG'):
                self.fail('Auto worker stopped: ' + str(row['auto_run']))
            time.sleep(.25)
        self.fail('Auto Temporal timeout: ' + str(self.repo.get(eid)['auto_run']))

    def stop_worker_at_checkpoint(self, eid, timeout=150):
        """Crash only at an acknowledged idle boundary, not a DB projection.

        A committed receipt/artifact can be visible before Temporal receives the
        activity completion. Killing there is an in-flight crash and deliberately
        cannot resume the single-attempt activity. Freeze the Linux fixture worker
        first so it cannot race the history inspection into the next paid phase.
        No runtime retry, activity timeout or test completion deadline is changed.
        """
        async def stop():
            client = await Client.connect(self.settings.temporal_address)
            handle = client.get_workflow_handle(self.repo.get(eid)['workflow_id'])
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self.assertIsNone(self.worker.poll(), 'Fixture worker exited before checkpoint')
                self.worker.send_signal(signal.SIGSTOP)
                stopped = False
                try:
                    description = await handle.describe()
                    history = await handle.fetch_history()
                    # TIMER_STARTED is written in the same completed workflow task
                    # that consumed ActivityTaskCompleted. While the frozen worker
                    # sleeps, no activity is outstanding or authorized for resend.
                    if (not description.raw_description.pending_activities and history.events
                            and history.events[-1].event_type == EventType.EVENT_TYPE_TIMER_STARTED):
                        completed = [event for event in history.events
                                     if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED]
                        self.assertTrue(completed)
                        self.worker.kill()
                        self.worker.wait(timeout=10)
                        stopped = True
                        return history.events[-1].event_id
                finally:
                    if not stopped and self.worker.poll() is None:
                        self.worker.send_signal(signal.SIGCONT)
                await asyncio.sleep(.05)
            self.fail('No acknowledged idle Temporal checkpoint before restart')
        return asyncio.run(stop())

    def test_v2_worker_waits_for_owner_before_zip(self):
        response = self.http.post('/api/v2/episodes/run', auth=self.auth,
            headers={'Idempotency-Key': uuid4().hex}, json={
                'theme': 'Temporal V2 ' + uuid4().hex, 'mode': 'mock', 'creative_mode':'ADULTHOOD',
                'approval_mode': 'auto_until_final', 'stop_usd': '.5'})
        self.assertEqual(response.status_code, 202, response.text)
        eid = response.json()['episode_id']
        row = self.wait(eid, lambda r: r['current_stage'] == 'OWNER_REVIEW')
        self.assertEqual(row['status'], 'AWAITING_FINAL_APPROVAL')
        self.assertIsNone(row['download_url'])
        final = next(a for a in row['artifacts'] if a['kind']=='final')
        self.assertTrue(all(p['age']==25 for p in final['content']['story']['panels']))
        result = self.http.post(f'/api/v2/episodes/{eid}/approve-final', auth=self.auth,
                                json={'revision':row['revision'], 'sha256':final['sha256']})
        self.assertEqual(result.status_code, 202, result.text)
        done = self.wait(eid, lambda r:r['status']=='COMPLETE')
        self.assertEqual(done['panels_qc_complete'], 5)
        self.assertEqual(self.http.get(done['download_url'], auth=self.auth).status_code, 200)

    def test_v22_finishes_reader_then_dispatches_local_export_only(self):
        request = {'approval_mode': 'auto_until_final', 'mode': 'mock', 'pipeline': '2.2',
                   'theme': '', 'stop_usd': '.50'}
        headers = {'Idempotency-Key': uuid4().hex}
        response = self.http.post('/api/v2/episodes/run', auth=self.auth, headers=headers, json=request)
        self.assertEqual(response.status_code, 202, response.text)
        eid = response.json()['episode_id']
        row = self.wait(eid, lambda r: r['current_stage'] == 'OWNER_REVIEW')
        self.assertEqual(row['status'], 'AWAITING_FINAL_APPROVAL')
        self.assertTrue(row['reader_ready'])
        self.assertIsNone(row['download_url'])
        self.assertEqual(row['panels_qc_complete'], 5)
        self.assertEqual(row['reader_url'], response.json()['reader_url'])
        pdf = self.http.get(row['reader_url'], auth=self.auth)
        self.assertEqual(pdf.headers['content-type'], 'application/pdf')
        self.assertEqual(pdf.content.count(b'/Type /Page '), 5)
        self.assertEqual(self.http.get(f'/episodes/{eid}/artifacts/bundle', auth=self.auth).status_code, 404)
        replay = self.http.post('/api/v2/episodes/run', auth=self.auth, headers=headers, json=request)
        self.assertEqual(replay.json()['episode_id'], eid)
        self.assertIsNone(replay.json()['download_url'])
        monitor = self.http.get(response.json()['review_url'], auth=self.auth)
        self.assertIn('Bản đọc đã sẵn sàng', monitor.text)
        self.assertIn('id="reader-pdf"', monitor.text)
        self.assertNotIn('Tải bộ ZIP', monitor.text)
        pngs = []
        streams = pdf.content.split(b'/Filter /FlateDecode /Length ')[1:]
        self.assertEqual(len(streams), 5)
        for n, part in enumerate(streams, 1):
            page = self.http.get(f'/episodes/{eid}/artifacts/render_{n:02d}', auth=self.auth)
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.headers['content-type'], 'image/png')
            length, encoded = part.split(b' >>\nstream\n', 1)
            with Image.open(io.BytesIO(page.content)) as image:
                self.assertEqual(image.size, (1024, 1536))
                self.assertEqual(zlib.decompress(encoded[:int(length)]), image.convert('RGB').tobytes())
            pngs.append(page.content)
        self.assertEqual(len({sha256(data).digest() for data in pngs}), 5)

        async def result():
            client = await Client.connect(self.settings.temporal_address)
            return await asyncio.wait_for(client.get_workflow_handle(row['workflow_id']).result(), timeout=15)

        self.assertEqual(asyncio.run(result()), 'READER_READY')
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute('SELECT count(*) AS n FROM l2_intents WHERE episode_id=%s',
                                       (eid,)).fetchone()['n'], 13)
        # A late owner approval should need neither the original grant nor a running writer.
        owner_url = self.settings.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
        with connect(owner_url) as c:
            c.execute("UPDATE auto_episode_runs SET expires_at=clock_timestamp()-interval '1 hour' WHERE episode_id=%s",
                      (eid,))
        final = next(a for a in row['artifacts'] if a['kind'] == 'final')
        approved = self.http.post(f'/api/v2/episodes/{eid}/approve-final', auth=self.auth,
                                  json={'revision': 1, 'sha256': final['sha256']})
        self.assertEqual(approved.status_code, 202, approved.text)
        done = self.wait(eid, lambda r: r['status'] == 'COMPLETE')
        self.assertEqual(done['workflow_id'], 'auto-reader-export-' + eid)
        self.assertEqual({op['name'] for op in done['operations']} - {op['name'] for op in row['operations']},
                         {'bundle'})
        self.assertEqual(self.http.get(done['reader_url'], auth=self.auth).content, pdf.content)
        download = self.http.get(done['download_url'], auth=self.auth)
        self.assertEqual(download.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual([archive.read(f'panel_{n:02d}.png') for n in range(1, 6)], pngs)
            self.assertEqual(sha256(archive.read('manifest.json')).hexdigest(), final['sha256'])
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute('SELECT count(*) AS n FROM l2_intents WHERE episode_id=%s',
                                       (eid,)).fetchone()['n'], 13)
            self.assertEqual(c.execute("SELECT count(*) AS n FROM l2_events WHERE episode_id=%s AND kind='GRANT'",
                                       (eid,)).fetchone()['n'], 1)

    def test_one_post_survives_worker_restart_and_downloads_zip(self):
        eid = self.create()
        self.wait(eid, lambda row: any(a['kind'] == 'story_qc' for a in row['artifacts']))
        checkpoint_id = self.stop_worker_at_checkpoint(eid)
        with connect(self.repo.url) as c:
            before = c.execute('SELECT count(*) AS n FROM l2_intents WHERE episode_id=%s', (eid,)).fetchone()['n']
        self.assertGreaterEqual(before, 2)
        self.start_worker()
        row = self.wait(eid, lambda row: row['status'] == 'COMPLETE')
        response = self.http.get(row['download_url'], auth=self.auth)
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(len([x for x in archive.namelist() if x.endswith('.png')]), 5)
            self.assertEqual(json.loads(archive.read('manifest.json'))['automation']['execution_route'], 'mock')
        self.assertEqual(len(row['approvals']), 4)
        self.assertTrue(all(a['source'] == 'auto' for a in row['approvals']))
        async def check_history():
            client = await Client.connect(self.settings.temporal_address)
            history = await client.get_workflow_handle(row['workflow_id']).fetch_history()
            self.assertGreater(history.events[-1].event_id, checkpoint_id)
            self.assertFalse(any(event.event_type in (
                EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED, EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT)
                for event in history.events))
            started = [event.activity_task_started_event_attributes for event in history.events
                       if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED]
            self.assertTrue(started)
            self.assertTrue(all(event.attempt == 1 for event in started))
        asyncio.run(check_history())
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute('SELECT count(*) AS n FROM l2_intents WHERE episode_id=%s', (eid,)).fetchone()['n'], 13)
            duplicate = c.execute("SELECT i.step FROM l2_intents i JOIN l2_attempt_events a USING(intent_id) WHERE i.episode_id=%s AND a.state='CLAIMED' GROUP BY i.step HAVING count(*)>1", (eid,)).fetchall()
            self.assertFalse(duplicate)

    def test_cancel_endpoint_stops_auto_workflow_without_export(self):
        eid = self.create()
        response = self.http.post(f'/api/v1/episodes/{eid}/run/cancel', auth=self.auth,
                                  json={'confirm_cancel': True, 'reason': 'Test cancellation'})
        self.assertEqual(response.status_code, 202)
        row = self.wait(eid, lambda row: row['status'] == 'CANCELLED')
        self.assertIsNone(row['download_url'])


class AutoActivityFailureTests(unittest.TestCase):
    def test_committed_projection_is_not_temporal_activity_completion(self):
        """Reproduce the old race deterministically without killing a paid phase."""
        settings = Settings.load(); require_mock_test_settings(settings)
        repo = Repository(settings.database_url)
        request = {'theme': 'Projection boundary fixture ' + uuid4().hex, 'mode': 'mock', 'approval_mode': 'auto',
                   'confirm_paid': False, 'data_consent': False, 'accept_soft_overrun': False,
                   'budget_mode': 'stop-between-calls', 'stop_usd': '.5'}
        eid = repo.create_auto_run(uuid4().hex, request, settings.canon_root)
        workflow_id = repo.get(eid)['workflow_id']
        self.assertTrue(repo.reserve_episode_dispatch(eid, workflow_id))

        async def run():
            projected, release = asyncio.Event(), asyncio.Event()
            held = False

            @activity.defn(name='advance_auto_episode')
            async def project_then_wait(episode_id: str) -> str:
                nonlocal held
                result = await asyncio.to_thread(advance_auto_episode, episode_id)
                row = await asyncio.to_thread(repo.get, episode_id)
                if not held and any(a['kind'] == 'story_qc' for a in row['artifacts']):
                    held = True
                    projected.set()
                    await release.wait()  # DB commit exists, activity ACK deliberately does not.
                return result

            client = await Client.connect(settings.temporal_address)
            queue = 'auto-projection-' + uuid4().hex
            with ThreadPoolExecutor(max_workers=2) as executor:
                async with Worker(client, task_queue=queue, workflows=[AutoEpisodeWorkflow],
                                  activities=[project_then_wait, quarantine_auto_episode], activity_executor=executor):
                    handle = await client.start_workflow(AutoEpisodeWorkflow.run, eid,
                        id=workflow_id, task_queue=queue,
                        execution_timeout=timedelta(seconds=150))
                    await asyncio.to_thread(repo.delivered, eid, workflow_id)
                    try:
                        await asyncio.wait_for(projected.wait(), timeout=150)
                        row = await asyncio.to_thread(repo.get, eid)
                        self.assertTrue(any(a['kind'] == 'story_qc' for a in row['artifacts']))
                        description = await handle.describe()
                        pending = description.raw_description.pending_activities
                        self.assertEqual(len(pending), 1)
                        history = await handle.fetch_history()
                        scheduled = next(event for event in reversed(history.events)
                            if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
                            and event.activity_task_scheduled_event_attributes.activity_id == pending[0].activity_id)
                        self.assertFalse(any(event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                            and event.activity_task_completed_event_attributes.scheduled_event_id == scheduled.event_id
                            for event in history.events))
                    finally:
                        release.set()
                    self.assertEqual(await handle.result(), 'COMPLETE')
                    history = await handle.fetch_history()
                    self.assertTrue(all(event.activity_task_started_event_attributes.attempt == 1
                        for event in history.events if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED))

        asyncio.run(run())
        with connect(repo.url) as c:
            self.assertEqual(c.execute('SELECT count(*) AS n FROM l2_intents WHERE episode_id=%s',
                                       (eid,)).fetchone()['n'], 13)

    def test_activity_failure_is_not_retried_and_quarantines_run(self):
        settings = Settings.load(); require_mock_test_settings(settings)
        repo = Repository(settings.database_url)
        request = {'theme': 'Failure fixture ' + uuid4().hex, 'mode': 'mock', 'approval_mode': 'auto',
                   'confirm_paid': False, 'data_consent': False, 'accept_soft_overrun': False,
                   'budget_mode': 'stop-between-calls', 'stop_usd': '.5'}
        eid = repo.create_auto_run(uuid4().hex, request, settings.canon_root)
        workflow_id = repo.get(eid)['workflow_id']
        self.assertTrue(repo.reserve_episode_dispatch(eid, workflow_id))
        calls = []
        @activity.defn(name='advance_auto_episode')
        def fail_activity(episode_id: str) -> str:
            calls.append(episode_id)
            raise RuntimeError('Fixture activity failure; no provider call')
        async def run():
            client = await Client.connect(settings.temporal_address)
            queue = 'auto-fault-' + uuid4().hex
            with ThreadPoolExecutor(max_workers=2) as executor:
                async with Worker(client, task_queue=queue, workflows=[AutoEpisodeWorkflow],
                                  activities=[fail_activity, quarantine_auto_episode], activity_executor=executor):
                    handle = await client.start_workflow(AutoEpisodeWorkflow.run, eid,
                        id=workflow_id, task_queue=queue, execution_timeout=timedelta(seconds=40))
                    await asyncio.to_thread(repo.delivered, eid, workflow_id)
                    return await handle.result()
        self.assertEqual(asyncio.run(run()), 'UNKNOWN')
        self.assertEqual(calls, [eid])
        self.assertEqual(repo.get(eid)['status'], 'UNKNOWN')
        self.assertEqual(repo.get(eid)['operations'], [])
