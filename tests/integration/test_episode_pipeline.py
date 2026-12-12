import asyncio
import io
import json
import os
import subprocess
import sys
import time
import unittest
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch
from fastapi.testclient import TestClient
from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Repository, Conflict
from cloudstory.workflows.activities import pipeline_step, mock_story
from cloudstory.providers.openrouter import ProviderResult, OpenRouterError
from cloudstory.story.prompts import build_panel_image_prompt
from cloudstory.rendering.storage import Storage
import cloudstory.api as api_module


class LocalPipelineAccessTests(unittest.TestCase):
    def test_no_login_does_not_disable_live_or_hash_approval_gates(self):
        settings = replace(api_module.settings, local_no_auth=True, live_enabled=False)
        with patch.object(api_module, 'settings', settings), TestClient(app, base_url='http://127.0.0.1') as client:
            denied = client.post('/episodes', headers={'Idempotency-Key': uuid.uuid4().hex},
                                 json={'theme': 'No automatic live', 'mode': 'live'})
            self.assertEqual(denied.status_code, 403)
            row = api_module.repo.create(uuid.uuid4().hex, 'Local review mock fixture')
            eid = str(row['id'])
            api_module.repo.delivered(eid)
            api_module.repo.step(eid)
            response = client.post(f'/episodes/{eid}/approvals', json={'kind': 'story', 'revision': 1, 'sha256': '0'*64})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(api_module.repo.get(eid)['status'], 'AWAITING_STORY_APPROVAL')


class PipelineIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings=Settings.load()
        if '/cloudstory_test' not in cls.settings.database_url:
            raise RuntimeError('Isolated test database required')
        cls.repo=Repository(cls.settings.database_url)
        cls.client=TestClient(app)
        cls.auth=('owner',cls.settings.review_token)
        cls.env=dict(os.environ,CLOUDSTORY_TASK_QUEUE='pipeline-test-'+uuid.uuid4().hex)

    def create(self,mode='pipeline_mock',theme=None):
        row=self.repo.create(uuid.uuid4().hex,theme or ('Chủ đề '+uuid.uuid4().hex),mode,self.settings.canon_root)
        self.repo.delivered(str(row['id']))
        return str(row['id'])

    def approve(self,eid,kind):
        row=self.repo.get(eid)
        a=next(a for a in row['artifacts'] if a['kind']==kind)
        self.repo.approve(eid,kind,row['revision'],a['sha256'])

    def test_image_prompt_receives_story_context(self):
        theme='Một niềm vui nhỏ '+uuid.uuid4().hex
        eid=self.create(mode='pipeline_mock',theme=theme)
        self.assertEqual(pipeline_step(eid,self.repo,self.settings),'AWAITING_STORY_APPROVAL')
        story=next(a['content'] for a in self.repo.get(eid)['artifacts'] if a['kind']=='story')
        self.approve(eid,'story')
        self.approve(eid,'reference')
        with patch('cloudstory.story.prompts.build_panel_image_prompt', wraps=build_panel_image_prompt) as prompt_builder:
            self.assertEqual(pipeline_step(eid,self.repo,self.settings),'AWAITING_ANCHOR_APPROVAL')
        self.assertEqual(prompt_builder.call_count,1)
        self.assertEqual(prompt_builder.call_args.kwargs['story_theme'],story['theme'])
        self.assertEqual(prompt_builder.call_args.kwargs['story_summary'],story['summary'])

    def test_memory_reservation_snapshot_and_near_warning(self):
        theme='Kỷ niệm '+uuid.uuid4().hex
        eid=self.create(theme=theme)
        self.assertEqual(self.repo.context(eid)['snapshot']['external_history'],'UNKNOWN')
        with self.assertRaises(Conflict):
            self.create(theme=theme.upper()+'!!!')
        pipeline_step(eid,self.repo,self.settings)
        self.approve(eid,'story')
        new=self.create(theme=theme+' vui')
        context=self.repo.context(new)['snapshot']
        self.assertTrue(context['similarity_warnings'])
        self.assertTrue(any(h['stage']=='STORY_APPROVED' for h in context['history']))

    def test_concurrent_exact_theme_reservation(self):
        theme='Concurrency '+uuid.uuid4().hex
        def attempt(_):
            try: return self.create(theme=theme)
            except Conflict: return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows=list(pool.map(attempt,range(4)))
        self.assertEqual(sum(r is not None for r in rows),1)

    def test_inflight_and_missing_usage_block_resend(self):
        eid=self.create()
        task=self.repo.pipeline_action(eid)
        self.assertEqual(task['action'],'story')
        self.assertEqual(pipeline_step(eid,self.repo,self.settings),'UNKNOWN')
        self.assertEqual(pipeline_step(eid,self.repo,self.settings),'UNKNOWN')
        self.assertEqual(self.repo.get(eid)['artifacts'],[])
        other=self.create()
        self.repo.pipeline_action(other)
        self.assertEqual(self.repo.settle(other,'story',{'story':mock_story('missing usage')},None,None,'AWAITING_STORY_APPROVAL'),'BLOCKED_COST')
        self.assertEqual(pipeline_step(other,self.repo,self.settings),'BLOCKED_COST')

    def test_live_gate_and_transport_error_never_retried(self):
        # Only one live slot in the isolated test DB; never a real transport.
        eid=self.create(mode='live')
        self.assertEqual(pipeline_step(eid,self.repo,self.settings),'QUEUED')
        enabled=replace(self.settings,live_enabled=True)
        with patch('cloudstory.providers.openrouter.OpenRouterClient') as constructor:
            constructor.return_value.generate_story.side_effect=OpenRouterError('fake timeout')
            self.assertEqual(pipeline_step(eid,self.repo,enabled),'UNKNOWN')
            self.assertEqual(pipeline_step(eid,self.repo,enabled),'UNKNOWN')
            self.assertEqual(constructor.return_value.generate_story.call_count,1)
        with self.assertRaises(Conflict):
            self.create(mode='live')

    def test_full_temporal_pipeline_final_gate_and_bundle(self):
        env=dict(self.env)
        worker=subprocess.Popen([sys.executable,'-B','-m','cloudstory.workflows.worker'],env=env)
        eid=None
        try:
            # Endpoint creates a durable pending-start row; dispatcher starts workflow.
            response=self.client.post('/episodes',auth=self.auth,headers={'Idempotency-Key':uuid.uuid4().hex},
                                      json={'theme':'Temporal pipeline '+uuid.uuid4().hex,'mode':'pipeline_mock'})
            self.assertEqual(response.status_code,202,response.text)
            eid=response.json()['episode_id']
            def wait(status):
                deadline=time.monotonic()+60
                while time.monotonic()<deadline:
                    row=self.repo.get(eid)
                    if row['status']==status:return row
                    if row['status']=='UNKNOWN':self.fail('Pipeline quarantined')
                    time.sleep(.25)
                self.fail('Did not reach '+status)
            wait('AWAITING_STORY_APPROVAL')
            self.approve(eid,'story'); self.approve(eid,'reference')
            wait('AWAITING_ANCHOR_APPROVAL')
            worker.terminate(); worker.wait(timeout=10)
            worker=subprocess.Popen([sys.executable,'-B','-m','cloudstory.workflows.worker'],env=env)
            self.approve(eid,'anchor')
            row=wait('AWAITING_FINAL_APPROVAL')
            self.assertEqual(self.client.get(f'/episodes/{eid}/artifacts/bundle',auth=self.auth).status_code,404)
            final=next(a for a in row['artifacts'] if a['kind']=='final')
            self.assertEqual(len(final['content']['panels']),5)
            with self.assertRaises(Conflict):self.repo.approve(eid,'final',row['revision'],'0'*64)
            self.approve(eid,'final')
            row=wait('COMPLETE')
            response=self.client.get(f'/episodes/{eid}/artifacts/bundle',auth=self.auth)
            self.assertEqual(response.status_code,200)
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                self.assertEqual(len([n for n in archive.namelist() if n.endswith('.png')]),5)
                self.assertEqual(json.loads(archive.read('manifest.json'))['provider'],'pipeline_mock')
            self.assertTrue(all(op['cost_usd']==0 for op in row['operations']))
        finally:
            worker.terminate()
            try:worker.wait(timeout=10)
            except subprocess.TimeoutExpired:worker.kill();worker.wait()
            async def cleanup():
                from temporalio.client import Client
                client=await Client.connect(self.settings.temporal_address)
                for row in self.repo.list():
                    if row['provider']!='mock':
                        try:await client.get_workflow_handle(row['workflow_id']).terminate('Pipeline test cleanup')
                        except Exception:pass
            asyncio.run(cleanup())
