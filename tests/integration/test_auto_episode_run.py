"""Isolated PostgreSQL + fixture provider; no real model/key/network calls."""
import io
import json
import os
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4
from urllib.parse import urlsplit, unquote

from fastapi.testclient import TestClient
from psycopg.errors import InsufficientPrivilege
from cloudstory.config import Settings
from cloudstory.persistence.database import connect, migrate
from cloudstory.persistence.repository import Repository, Conflict
from cloudstory.providers.openrouter import OpenRouterError
from cloudstory.evaluation.auto_policy import TERMINAL, checksum
from cloudstory.workflows.activities import AutoFixtureProvider
from cloudstory.workflows.live import auto_pipeline_step
import cloudstory.api as api
from test_generation_workflow import require_mock_test_settings


class AutoRunTests(unittest.TestCase):
    def setUp(self):
        self.base = Settings.load()
        require_mock_test_settings(self.base)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = replace(self.base, media_root=self.temp.name, live_enabled=True,
                                openrouter_key_fingerprint=checksum(str(uuid4())))
        self.repo = Repository(self.settings.database_url)
        self.ids = []
        self.fee = 0.0
        fixture = AutoFixtureProvider()
        self.provider = Mock()
        self.provider.verify_fingerprint.side_effect = lambda value: self.assertIn(value, (
            self.settings.openrouter_key_fingerprint,
            *(__import__('hashlib').sha256(('auto-mock:' + eid).encode()).hexdigest() for eid in self.ids)))
        self.provider.key_metadata.return_value = {'usage': 0.0}
        for name in ('generate_story', 'generate_panel', 'review'):
            method = getattr(fixture, name)
            getattr(self.provider, name).side_effect = lambda *args, method=method: replace(method(*args), cost_usd=self.fee)
        self.auth = ('owner', self.settings.review_token)
        self.network = patch('urllib.request.urlopen', side_effect=AssertionError('No external HTTP in auto tests'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def tearDown(self):
        with connect(self.repo.url) as c:
            for eid in self.ids:
                c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s', (eid,))

    def request(self, mode='mock'):
        return {'theme': 'Auto fixture ' + uuid4().hex, 'mode': mode, 'approval_mode': 'auto',
                'confirm_paid': mode == 'live', 'data_consent': mode == 'live',
                'accept_soft_overrun': mode == 'live', 'budget_mode': 'stop-between-calls', 'stop_usd': '0.5'}

    def create(self, mode='mock', *, key=None, body=None):
        body = body or self.request(mode)
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            response = client.post('/api/v1/episodes/run', auth=self.auth,
                                   headers={'Idempotency-Key': key or uuid4().hex}, json=body)
        self.assertEqual(response.status_code, 202, response.text)
        eid = response.json()['episode_id']
        if eid not in self.ids:
            self.ids.append(eid)
        return eid

    def step(self, eid):
        return auto_pipeline_step(eid, self.repo, self.settings, self.provider)

    def drive(self, eid):
        for _ in range(45):
            status = self.step(eid)
            if status in TERMINAL:
                return status
        self.fail('Auto state machine did not terminate: ' + str(self.repo.get(eid)['status']))

    def test_one_post_runs_all_auto_gates_and_verified_zip(self):
        eid = self.create()
        self.assertEqual(self.drive(eid), 'COMPLETE')
        row = self.repo.get(eid)
        self.assertEqual(row['current_stage'], 'COMPLETE')
        self.assertEqual(row['panels_qc_complete'], 5)
        self.assertIsNotNone(row['download_url'])
        self.assertEqual({a['kind'] for a in row['approvals']}, {'story', 'reference', 'anchor', 'final'})
        self.assertTrue(all(a['source'] == 'auto' and a['actor'] == 'policy:auto-episode/v1' and a['decision_id'] for a in row['approvals']))
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            response = client.get(row['download_url'], auth=self.auth)
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual([x for x in archive.namelist() if x.endswith('.png')], [f'panel_{n:02d}.png' for n in range(1, 6)])
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['automation']['execution_route'], 'mock')
            self.assertEqual(manifest['automation']['approval_mode'], 'auto')
            self.assertEqual(manifest['publication'], 'NOT_PUBLISHED')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.generate_panel.call_count, 5)
        self.assertEqual(self.provider.review.call_count, 7)
        self.assertEqual(self.step(eid), 'COMPLETE')
        self.assertEqual(self.provider.review.call_count, 7)

    def test_idempotency_and_conflict_do_not_buy_calls(self):
        key, body = uuid4().hex, self.request()
        eid = self.create(key=key, body=body)
        self.assertEqual(self.create(key=key, body=body), eid)
        with self.assertRaises(Conflict):
            self.repo.create_auto_run(key, {**body, 'theme': 'Changed theme'}, self.settings.canon_root)
        self.assertFalse(self.provider.generate_story.called)
        self.assertEqual(self.drive(eid), 'COMPLETE')
        self.assertEqual(self.create(key=key, body=body), eid)
        self.assertEqual(self.provider.generate_story.call_count, 1)

    def test_concurrent_posts_share_one_outbox_and_policy(self):
        key, body = uuid4().hex, self.request()
        with ThreadPoolExecutor(max_workers=2) as executor:
            ids = list(executor.map(lambda _: self.repo.create_auto_run(key, body, self.settings.canon_root), range(2)))
        self.ids.append(ids[0])
        self.assertEqual(ids[0], ids[1])
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute('SELECT count(*) AS n FROM workflow_starts WHERE episode_id=%s', (ids[0],)).fetchone()['n'], 1)
            self.assertEqual(c.execute('SELECT count(*) AS n FROM auto_episode_runs WHERE episode_id=%s', (ids[0],)).fetchone()['n'], 1)
            self.assertFalse(c.execute('SELECT 1 FROM generation_requests WHERE episode_id=%s', (ids[0],)).fetchone())

    def test_manual_mutations_cannot_take_over_auto_episode(self):
        eid = self.create()
        for call in (lambda: self.repo.approve(eid, 'story', 1, 'a' * 64),
                     lambda: self.repo.create_panel_generation(eid, 1, uuid4().hex, True),
                     lambda: self.repo.create_panel_batch_generation(eid, uuid4().hex),
                     lambda: self.repo.queue_live_finalize(eid, 1)):
            with self.assertRaises(Conflict):
                call()
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            self.assertEqual(client.get(f'/episodes/{eid}/artifacts/bundle', auth=self.auth).status_code, 404)

    def test_qc_failure_at_each_phase_stops_later_calls(self):
        fixture = AutoFixtureProvider()
        for stage, sequence in (('story', None), ('panel', 1), ('panel', 3), ('final', None)):
            eid = self.create()
            def review(instruction, evidence, images):
                result = fixture.review(instruction, evidence, images)
                value = json.loads(evidence)
                if (value['stage'], value['sequence']) == (stage, sequence):
                    report = json.loads(result.content); report['uncertain'] = True
                    return replace(result, content=json.dumps(report))
                return result
            self.provider.review.side_effect = review
            self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
            row = self.repo.get(eid)
            self.assertFalse(any(a['kind'] == 'bundle' for a in row['artifacts']))
            count = self.provider.review.call_count
            self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
            self.assertEqual(self.provider.review.call_count, count)

    def test_unknown_transport_and_missing_usage_never_retry(self):
        for missing_usage in (False, True):
            eid = self.create()
            original = AutoFixtureProvider().generate_story
            self.provider.generate_story.side_effect = (
                (lambda *a: replace(original(*a), cost_usd=None)) if missing_usage
                else OpenRouterError('fixture timeout'))
            self.assertEqual(self.drive(eid), 'UNKNOWN')
            count = self.provider.generate_story.call_count
            self.assertEqual(self.step(eid), 'UNKNOWN')
            self.assertEqual(self.provider.generate_story.call_count, count)
            self.assertTrue(self.repo.live_spending(eid)['unresolved'])

    def test_cancel_before_first_call_is_idempotent_and_blocks_grant(self):
        eid = self.create()
        self.repo.cancel_auto_run(eid, 'Owner stop')
        self.repo.cancel_auto_run(eid, 'Repeated stop')
        self.assertEqual(self.step(eid), 'CANCELLED')
        self.assertFalse(self.provider.generate_story.called)
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute("SELECT count(*) AS n FROM l2_events WHERE episode_id=%s AND kind='REVOKE'", (eid,)).fetchone()['n'], 1)

    def test_cancel_in_flight_preserves_accepted_call_receipt_and_charge(self):
        eid = self.create('live')
        self.fee = .002
        self.assertEqual(self.step(eid), 'QUEUED')
        fixture = AutoFixtureProvider()
        def accepted(instruction, prompt):
            response = self.repo.cancel_auto_run(eid, 'Stop after accepted call')
            self.assertTrue(response['cancel_requested'])
            return replace(fixture.generate_story(instruction, prompt), cost_usd=.002)
        self.provider.generate_story.side_effect = accepted
        self.assertEqual(self.step(eid), 'CANCELLED')
        row = self.repo.get(eid)
        self.assertEqual(row['operations'][0]['outcome'], 'COMPLETED')
        self.assertFalse(row['operations'][0]['cost_unknown'])
        self.assertFalse(self.provider.review.called)
        self.assertFalse(self.repo.live_spending(eid)['unresolved'])

    def test_settled_receipt_replays_projection_without_second_purchase(self):
        eid = self.create()
        self.step(eid)
        with patch.object(self.repo, 'settle', side_effect=OSError('projection lost acknowledgement')):
            with self.assertRaises(OSError):
                self.step(eid)
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.step(eid)
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.drive(eid), 'COMPLETE')

    def test_overrun_stops_before_next_paid_call(self):
        eid = self.create('live'); self.fee = .60
        self.assertEqual(self.drive(eid), 'BLOCKED_COST')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertFalse(self.provider.review.called)

    def test_expiry_or_revocation_before_claim_sends_nothing(self):
        eid = self.create()
        owner_url = self.base.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
        with connect(owner_url) as c:
            c.execute("UPDATE auto_episode_runs SET expires_at=clock_timestamp()-interval '1 second' WHERE episode_id=%s", (eid,))
        self.assertEqual(self.step(eid), 'BLOCKED_CONFIG')
        another = self.create()
        with connect(self.repo.url) as c:
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,1,'REVOKE','owner','{}')", (another,))
        self.assertEqual(self.step(another), 'BLOCKED_CONFIG')
        self.assertFalse(self.provider.generate_story.called)

    def test_fingerprint_failure_stops_before_grant_or_paid_call(self):
        eid = self.create('live')
        self.provider.verify_fingerprint.side_effect = OpenRouterError('fixture fingerprint mismatch')
        self.assertEqual(self.step(eid), 'BLOCKED_CONFIG')
        self.assertFalse(self.provider.generate_story.called)

    def test_account_budget_carries_over_and_completed_live_slot_releases(self):
        self.fee = .02
        first = self.create('live')
        self.assertEqual(self.drive(first), 'COMPLETE')
        self.assertEqual(self.repo.current_live_slot()['slot'], 'empty')
        second = self.create('live')
        self.assertEqual(self.drive(second), 'BLOCKED_COST')
        self.assertLessEqual(self.repo.get(second)['known_cost_usd'], .25)
        self.assertEqual(self.repo.current_live_slot()['episode_id'], second)
        with self.assertRaises(Conflict):
            self.repo.create_auto_run(uuid4().hex, self.request('live'), self.settings.canon_root)

    def test_tampered_reference_qc_or_policy_blocks_auto_approval(self):
        eid = self.create()
        while not any(a['kind'] == 'story_qc' for a in self.repo.get(eid)['artifacts']):
            self.step(eid)
        with connect(self.repo.url) as c:
            with self.assertRaises(InsufficientPrivilege):
                c.execute("UPDATE auto_episode_runs SET policy='{}' WHERE episode_id=%s", (eid,))
        qc = next(a for a in self.repo.get(eid)['artifacts'] if a['kind'] == 'story_qc')
        path = Path(self.temp.name) / eid / (qc['content']['blob']['name'] + '-' + qc['content']['blob']['sha256'])
        path.write_bytes(b'{}')
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertFalse(self.provider.generate_panel.called)

    def test_migration_preserves_manual_rows_and_repeated_bootstrap_is_safe(self):
        parts = urlsplit(self.base.database_url)
        owner_url = self.base.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
        migration_sql = Path('/app/migrations/008_auto_episode_runs.sql').read_text()
        with connect(owner_url) as c:
            schema = 'migration_fixture_' + uuid4().hex
            c.execute('CREATE SCHEMA ' + schema)
            c.execute('SET LOCAL search_path TO ' + schema)
            c.execute('CREATE TABLE episodes(id uuid PRIMARY KEY); CREATE TABLE l2_events(id bigint PRIMARY KEY); CREATE TABLE approvals(episode_id uuid,kind text,revision integer,sha256 text)')
            old_id = str(uuid4())
            c.execute("INSERT INTO episodes VALUES (%s);", (old_id,))
            c.execute("INSERT INTO approvals VALUES (%s,'story',1,%s)", (old_id, 'a' * 64))
            c.execute(migration_sql)
            old = c.execute('SELECT * FROM approvals').fetchone()
            self.assertEqual(old['sha256'], 'a' * 64)
            self.assertEqual(old['source'], 'manual')
            self.assertEqual(old['actor'], 'owner')
            c.rollback()
        eid = self.create()
        before = self.repo.auto_run(eid)
        with patch.dict(os.environ, {'CLOUDSTORY_MIGRATION_URL': owner_url, 'CLOUDSTORY_DB_PASSWORD': unquote(parts.password)}):
            migrate(); migrate()
        after = self.repo.auto_run(eid)
        for key in ('request_sha256', 'policy_sha256', 'policy', 'expires_at'):
            self.assertEqual(before[key], after[key])
        with connect(self.repo.url) as c:
            with self.assertRaises(InsufficientPrivilege):
                c.execute('DELETE FROM auto_episode_runs WHERE episode_id=%s', (eid,))
