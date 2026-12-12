"""Isolated PostgreSQL + real local Temporal; every content artifact is a mock."""
import asyncio
import os
import subprocess
import sys
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Repository
from cloudstory.workflows.definitions import EpisodeWorkflow
from dataclasses import replace
from unittest.mock import patch
import cloudstory.api as api_module


class LocalAuthConfigurationTests(unittest.TestCase):
    def test_default_auth_and_explicit_no_login_configuration(self):
        with patch.dict(os.environ, {'CLOUDSTORY_LOCAL_NO_AUTH': '', 'CLOUDSTORY_REVIEW_TOKEN': ''}):
            with self.assertRaises(RuntimeError):
                Settings.load()
        for value in ('1', 'true', 'yes'):
            with patch.dict(os.environ, {'CLOUDSTORY_LOCAL_NO_AUTH': value, 'CLOUDSTORY_REVIEW_TOKEN': ''}):
                with self.assertRaises(RuntimeError):
                    Settings.load()
        with patch.dict(os.environ, {'CLOUDSTORY_LOCAL_NO_AUTH': 'owner-approved-local-only', 'CLOUDSTORY_REVIEW_TOKEN': ''}):
            self.assertTrue(Settings.load().local_no_auth)

    def test_local_review_no_login_keeps_host_and_origin_guards(self):
        enabled = replace(api_module.settings, local_no_auth=True)
        with patch.object(api_module, 'settings', enabled), TestClient(app, base_url='http://localhost') as client:
            self.assertEqual(client.get('/review').status_code, 200)
            self.assertEqual(client.get('/review', headers={'Host': 'foundation-api'}).status_code, 403)
            self.assertEqual(client.get('/review', headers={'Sec-Fetch-Site': 'cross-site'}).status_code, 403)
            self.assertEqual(client.post('/episodes', headers={'Origin': 'https://attacker.invalid'}, json={'theme': 'x'}).status_code, 403)
        with patch.object(api_module, 'settings', replace(enabled, local_no_auth=False)), TestClient(app, base_url='http://localhost') as client:
            self.assertEqual(client.get('/review').status_code, 401)
            self.assertEqual(client.get('/review', auth=('owner', 'wrong')).status_code, 401)


class FoundationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings.load()
        if '/cloudstory_test' not in cls.settings.database_url:
            raise RuntimeError('Integration tests require the isolated test database')
        cls.repo = Repository(cls.settings.database_url)
        cls.client = TestClient(app)
        cls.auth = ('owner', cls.settings.review_token)
        cls.env = dict(os.environ, CLOUDSTORY_TASK_QUEUE='test-' + uuid.uuid4().hex)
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
            cls.worker.kill()
            cls.worker.wait(timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.stop_worker()
        async def cleanup():
            client = await Client.connect(cls.settings.temporal_address)
            for row in cls.repo.list():
                try:
                    await client.get_workflow_handle(row['workflow_id']).terminate('Isolated test cleanup')
                except Exception:
                    pass
        asyncio.run(cleanup())
        cls.client.close()

    def create(self, key=None):
        response = self.client.post('/episodes', json={'theme': 'Fixture không live'},
                                    headers={'Idempotency-Key': key or uuid.uuid4().hex}, auth=self.auth)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def wait_status(self, eid, status):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            row = self.repo.get(eid)
            if row['status'] == status:
                return row
            if self.worker.poll() is not None:
                self.fail('Worker exited during test')
            time.sleep(.25)
        self.fail('Workflow did not reach ' + status)

    def approve(self, row, kind, **overrides):
        a = next(a for a in row['artifacts'] if a['kind'] == kind)
        body = {'kind': kind, 'revision': a['revision'], 'sha256': a['sha256']}
        body.update(overrides)
        return self.client.post(f"/episodes/{row['id']}/approvals", json=body, auth=self.auth)

    def test_auth_and_cross_origin(self):
        self.assertEqual(self.client.get('/review').status_code, 401)
        self.assertEqual(self.client.get('/review', auth=('owner', 'wrong')).status_code, 401)
        self.assertEqual(self.client.post('/episodes', json={'theme': 'x'},
            headers={'Origin': 'https://attacker.invalid', 'Idempotency-Key': 'x'}, auth=self.auth).status_code, 403)

    def test_full_gates_restart_duplicate_trigger(self):
        key = uuid.uuid4().hex
        created = self.create(key)
        self.assertEqual(self.create(key)['episode_id'], created['episode_id'])
        self.assertEqual(self.client.post('/episodes', json={'theme': 'other'},
            headers={'Idempotency-Key': key}, auth=self.auth).status_code, 409)
        eid = created['episode_id']
        row = self.wait_status(eid, 'AWAITING_STORY_APPROVAL')
        self.assertEqual(self.approve(row, 'story', revision=999).status_code, 409)
        self.assertEqual(self.approve(row, 'story', sha256='0' * 64).status_code, 409)
        page = self.client.get(f'/review/{eid}', auth=self.auth)
        self.assertEqual(page.status_code, 200)
        self.assertIn('MOCK ONLY', page.text)
        self.assertNotIn(self.settings.review_token, page.text)
        self.assertEqual(self.client.post(f'/episodes/{eid}/approvals', auth=self.auth,
            json={'kind': 'anchor', 'revision': 1, 'sha256': '0' * 64}).status_code, 409)
        self.assertEqual(len(row['operations']), 1)
        self.assertEqual(self.client.get(created['review_url'], auth=self.auth).status_code, 200)
        self.assertEqual(self.approve(row, 'story', revision=2).status_code, 409)
        self.assertEqual(self.approve(row, 'story', sha256='0'*64).status_code, 409)
        self.assertEqual(self.approve(row, 'story').status_code, 202)
        time.sleep(3)
        self.assertEqual(self.repo.get(eid)['status'], 'AWAITING_STORY_APPROVAL')
        self.stop_worker()
        self.start_worker()
        self.assertEqual(self.approve(row, 'reference').status_code, 202)
        row = self.wait_status(eid, 'AWAITING_ANCHOR_APPROVAL')
        self.assertEqual(len(row['operations']), 2)
        self.stop_worker()
        self.start_worker()

        async def duplicate():
            client = await Client.connect(self.settings.temporal_address)
            with self.assertRaises(WorkflowAlreadyStartedError):
                await client.start_workflow(EpisodeWorkflow.run, eid, id=created['workflow_id'],
                    task_queue=self.env['CLOUDSTORY_TASK_QUEUE'], id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        asyncio.run(duplicate())
        self.assertEqual(self.approve(row, 'anchor').status_code, 202)
        row = self.wait_status(eid, 'MOCK_PREVIEW_COMPLETE')
        self.assertEqual(len(row['operations']), 6)
        self.assertEqual(sum(op['cost_usd'] for op in row['operations']), 0)
        self.assertTrue(all(op['provider'] == 'mock' for op in row['operations']))
        self.assertEqual(self.approve(row, 'anchor').status_code, 409)

    def test_parallel_creation_uses_one_run(self):
        key = uuid.uuid4().hex
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.repo.create(key, 'Concurrent fixture'), range(4)))
        self.assertEqual(len({str(row['id']) for row in rows}), 1)

    def test_unknown_operation_blocks_generation(self):
        self.stop_worker()
        row = self.repo.create(uuid.uuid4().hex, 'Unknown fixture')
        eid = str(row['id'])
        # Stop dispatch for this fixture; exercise atomic activity directly.
        self.repo.delivered(eid)
        with connect(self.settings.database_url) as c:
            c.execute("INSERT INTO operations VALUES (%s,'story','IN_FLIGHT','mock',0)", (eid,))
        self.assertEqual(self.repo.step(eid), 'UNKNOWN')
        after = self.repo.get(eid)
        self.assertEqual(after['artifacts'], [])
        self.assertEqual(after['operations'][0]['outcome'], 'UNKNOWN')
        self.start_worker()
