"""Lifecycle on isolated PostgreSQL only; deliberately never start a live provider/worker."""
import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from temporalio.exceptions import WorkflowAlreadyStartedError

from cloudstory.api import app
from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.workflows.activities import process_generation_request
from cloudstory.workflows.worker import dispatch_once
from test_generation_workflow import require_mock_test_settings


class GenerationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings.load()
        require_mock_test_settings(self.settings)
        self.repo = Repository(self.settings.database_url)
        self.auth = ('owner', self.settings.review_token)
        self.ids = []

    def tearDown(self):
        # Fault fixtures remain in this disposable DB for assertions; only clear their test slot.
        with connect(self.settings.database_url) as c:
            for eid in self.ids:
                c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s', (eid,))

    def new(self, mode='mock'):
        key = 'lifecycle-' + uuid4().hex
        ep = self.repo.create_generation_story(key, key, self.settings.canon_root, mode)
        eid = str(ep['id'])
        self.ids.append(eid)
        return eid, str(self.repo.story_generation_request(eid)['id'])

    def abandon(self, eid):
        return self.repo.abandon_episode(eid, 1, 'Unused test draft')

    def scoped_dispatcher_repo(self, rid):
        proxy = Mock(wraps=self.repo)
        proxy.pending.return_value = []
        proxy.pending_generation_requests.return_value = [self.repo.generation_request(rid)]
        return proxy

    def test_pending_live_slot_abandonment_is_atomic_and_idempotent(self):
        eid, rid = self.new('live')  # Metadata fixture only: Settings still forbid provider sends.
        before = self.repo.current_live_slot()
        self.assertEqual(before['episode_id'], eid)
        self.assertTrue(before['abandon_allowed'])
        with TestClient(app) as client:
            result = client.post(f'/api/v1/episodes/{eid}/abandon', auth=self.auth,
                                 json={'revision': 1, 'confirm_abandon': True, 'reason': 'Unused draft'})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.abandon(eid), result.json())
        self.assertEqual(self.repo.generation_request(rid)['status'], 'CANCELLED')
        self.assertEqual(self.repo.current_live_slot()['slot'], 'empty')
        self.assertFalse(self.repo.reserve_generation_dispatch(rid))
        with connect(self.settings.database_url) as c:
            count = c.execute("SELECT count(*) AS n FROM episode_events WHERE episode_id=%s AND event='EPISODE_ABANDONED'", (eid,)).fetchone()
        self.assertEqual(count['n'], 1)

    def test_stale_revision_or_missing_episode_does_not_mutate(self):
        eid, rid = self.new()
        with self.assertRaisesRegex(Conflict, 'Stale revision'):
            self.repo.abandon_episode(eid, 2, 'Stale caller')
        with self.assertRaises(KeyError):
            self.abandon(str(uuid4()))
        self.assertEqual(self.repo.generation_request(rid)['status'], 'PENDING')

    def test_dispatched_unknown_and_delivered_requests_cannot_be_abandoned(self):
        for status, delivered in (('RUNNING', False), ('PENDING', True), ('UNKNOWN', False)):
            with self.subTest(status=status, delivered=delivered):
                eid, rid = self.new('live')
                with connect(self.settings.database_url) as c:
                    c.execute('UPDATE generation_requests SET status=%s,delivered=%s WHERE id=%s', (status, delivered, rid))
                self.assertIn('REQUEST_DISPATCHED_OR_UNRESOLVED', self.repo.current_live_slot()['blockers'])
                with self.assertRaises(Conflict):
                    self.abandon(eid)
                with self.assertRaises(Conflict):
                    self.repo.release_live_slot(eid, 'Cannot bypass abandonment guard')
                with connect(self.settings.database_url) as c:
                    c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s', (eid,))

    def test_unresolved_operations_and_reservations_block_cleanup(self):
        for outcome, unknown, reserve in (('IN_FLIGHT', False, 0), ('UNKNOWN', False, 0),
                                          ('COMPLETED', True, 0), ('COMPLETED', False, .01)):
            with self.subTest(outcome=outcome, unknown=unknown, reserve=reserve):
                eid, _ = self.new()
                with connect(self.settings.database_url) as c:
                    c.execute('''INSERT INTO operations(episode_id,name,outcome,provider,cost_unknown,reservation_usd)
                                 VALUES (%s,'story',%s,'pipeline_mock',%s,%s)''', (eid, outcome, unknown, reserve))
                with self.assertRaisesRegex(Conflict, 'OPERATION_UNRESOLVED'):
                    self.abandon(eid)
                self.assertEqual(self.repo.get(eid)['status'], 'QUEUED')

    def test_complete_episode_is_not_cancelled(self):
        eid, _ = self.new()
        with connect(self.settings.database_url) as c:
            c.execute("UPDATE episodes SET status='COMPLETE' WHERE id=%s", (eid,))
        with self.assertRaisesRegex(Conflict, 'EPISODE_COMPLETE'):
            self.abandon(eid)

    def test_stale_dispatch_list_cannot_start_cancelled_request(self):
        eid, rid = self.new()
        proxy = self.scoped_dispatcher_repo(rid)
        self.abandon(eid)
        client = SimpleNamespace(start_workflow=AsyncMock())
        asyncio.run(dispatch_once(client, self.settings, proxy))
        client.start_workflow.assert_not_awaited()
        self.assertFalse(any(str(r['id']) == rid for r in self.repo.pending_generation_requests()))

    def test_cancelled_activity_never_calls_provider_or_resurrects_request(self):
        eid, rid = self.new()
        self.abandon(eid)
        with patch('cloudstory.workflows.activities.pipeline_step') as step:
            self.assertEqual(process_generation_request(rid), 'CANCELLED')
        step.assert_not_called()
        self.repo.mark_generation_delivered(rid)
        self.repo.set_generation_status(rid, 'COMPLETE')
        self.assertEqual(self.repo.generation_request(rid)['status'], 'CANCELLED')
        self.assertFalse(self.repo.generation_request(rid)['delivered'])
        with self.assertRaisesRegex(Conflict, 'abandoned'):
            self.repo.create_panel_generation(eid, 1, uuid4().hex)

    def test_dispatch_and_abandon_race_has_exactly_one_winner(self):
        for _ in range(6):
            eid, rid = self.new()
            barrier = Barrier(2)

            def dispatch():
                barrier.wait(timeout=10)
                return self.repo.reserve_generation_dispatch(rid)

            def abandon():
                barrier.wait(timeout=10)
                try:
                    self.abandon(eid)
                    return True
                except Conflict:
                    return False

            with ThreadPoolExecutor(max_workers=2) as pool:
                dispatched, cancelled = pool.submit(dispatch), pool.submit(abandon)
                won_dispatch, won_cancel = dispatched.result(timeout=15), cancelled.result(timeout=15)
            self.assertNotEqual(won_dispatch, won_cancel)
            request = self.repo.generation_request(rid)
            self.assertEqual(request['status'], 'RUNNING' if won_dispatch else 'CANCELLED')

    def test_legacy_episode_dispatch_is_also_fenced(self):
        for dispatch_first in (True, False):
            key = 'legacy-lifecycle-' + uuid4().hex
            eid = str(self.repo.create_pipeline(key, key, 'pipeline_mock', self.settings.canon_root)['id'])
            self.ids.append(eid)
            if dispatch_first:
                self.assertTrue(self.repo.reserve_episode_dispatch(eid))
                with self.assertRaisesRegex(Conflict, 'EPISODE_WORKFLOW_DISPATCHED'):
                    self.abandon(eid)
            else:
                self.abandon(eid)
                self.assertFalse(self.repo.reserve_episode_dispatch(eid))
                self.assertFalse(any(str(row['id']) == eid for row in self.repo.pending()))

    def test_lost_temporal_ack_keeps_dispatch_reserved_until_same_id_reconciled(self):
        eid, rid = self.new()
        proxy = self.scoped_dispatcher_repo(rid)
        client = SimpleNamespace(start_workflow=AsyncMock(side_effect=TimeoutError('unknown start')))
        with self.assertRaises(TimeoutError):
            asyncio.run(dispatch_once(client, self.settings, proxy))
        self.assertEqual(self.repo.generation_request(rid)['status'], 'RUNNING')
        self.assertFalse(self.repo.generation_request(rid)['delivered'])
        self.assertTrue(any(str(r['id']) == rid for r in self.repo.pending_generation_requests()))
        with self.assertRaises(Conflict):
            self.abandon(eid)
        request = self.repo.generation_request(rid)
        client.start_workflow = AsyncMock(side_effect=WorkflowAlreadyStartedError(request['workflow_id'], 'StoryGenerationWorkflow'))
        asyncio.run(dispatch_once(client, self.settings, proxy))
        self.assertEqual(client.start_workflow.await_args.kwargs['id'], request['workflow_id'])
        self.assertTrue(self.repo.generation_request(rid)['delivered'])

    def test_l2_unresolved_attempts_block_abandonment_and_release(self):
        for state in ('CLAIMED', 'UNKNOWN'):
            eid, _ = self.new('live')
            with connect(self.settings.database_url) as c:
                c.execute('INSERT INTO l2_runs VALUES (%s,1,%s,%s,%s,%s)',
                          (eid, 'test-series', 'test-policy', Jsonb({}), '0' * 64))
                intent, fence = uuid4(), uuid4()
                c.execute('INSERT INTO l2_intents VALUES (%s,%s,1,%s,%s)', (intent, eid, 'story', '0' * 64))
                c.execute('''INSERT INTO l2_attempt_events(intent_id,fence,state,amount,evidence)
                             VALUES (%s,%s,%s,.01,%s)''', (intent, fence, state, Jsonb({})))
            with self.assertRaisesRegex(Conflict, 'L2_ATTEMPT_UNRESOLVED'):
                self.abandon(eid)
            # Remove the unsent request blocker only in this disposable fault fixture.
            with connect(self.settings.database_url) as c:
                c.execute("UPDATE generation_requests SET status='COMPLETE' WHERE episode_id=%s", (eid,))
            with self.assertRaisesRegex(Conflict, 'L2 attempt'):
                self.repo.release_live_slot(eid, 'Unresolved cost must retain slot')
            with connect(self.settings.database_url) as c:
                c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s', (eid,))

    def test_abandon_preserves_artifacts_receipts_and_cost_history(self):
        eid, rid = self.new()
        self.assertEqual(process_generation_request(rid), 'COMPLETE')
        before = self.repo.get(eid)
        self.abandon(eid)
        after = self.repo.get(eid)
        for key in ('artifacts', 'operations', 'approvals'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(self.repo.generation_request(rid)['status'], 'COMPLETE')

    def test_request_status_projection_never_exposes_error_or_idempotency_payload(self):
        eid, rid = self.new()
        marker = 'secret-like-private-provider-error'
        with connect(self.settings.database_url) as c:
            c.execute("UPDATE generation_requests SET status='UNKNOWN',error=%s,idempotency_key=%s WHERE id=%s",
                      (marker, marker + uuid4().hex, rid))
        with TestClient(app) as client:
            response = client.get(f'/api/v1/requests/{rid}', auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(marker, response.text)
        self.assertEqual(response.json()['blocked_reason'], 'OUTCOME_UNRESOLVED')
        self.assertNotIn('error', response.json())
        self.assertNotIn('idempotency_key', response.json())

    def test_migration_007_preserves_old_rows_and_is_repeatable(self):
        eid, rid = self.new()
        admin_url = make_conninfo(self.settings.database_url, user='cloudstory_owner')
        sql = Path('/app/migrations/007_generation_request_cancellation.sql').read_text(encoding='utf-8')
        with connect(admin_url) as c:
            # Exercise pre-007 constraint on a temporary clone, never alter shared fixture tables.
            c.execute('CREATE TEMP TABLE generation_requests (LIKE public.generation_requests INCLUDING ALL)')
            c.execute('ALTER TABLE pg_temp.generation_requests DROP CONSTRAINT generation_requests_status_check')
            c.execute("""ALTER TABLE pg_temp.generation_requests ADD CONSTRAINT generation_requests_status_check
                         CHECK (status IN ('PENDING','RUNNING','COMPLETE','UNKNOWN'))""")
            c.execute('INSERT INTO pg_temp.generation_requests SELECT * FROM public.generation_requests WHERE id=%s', (rid,))
            before = c.execute('SELECT * FROM pg_temp.generation_requests').fetchall()
            c.execute(sql)
            c.execute(sql)
            self.assertEqual(c.execute('SELECT * FROM pg_temp.generation_requests').fetchall(), before)
            c.execute("UPDATE pg_temp.generation_requests SET status='CANCELLED' WHERE id=%s", (rid,))
            count = c.execute("SELECT count(*) AS n FROM schema_migrations WHERE name='007_generation_request_cancellation.sql'").fetchone()
        self.assertEqual(count['n'], 1)
        self.assertEqual(self.repo.generation_request(rid)['status'], 'PENDING')
