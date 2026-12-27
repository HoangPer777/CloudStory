import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

from psycopg.errors import InsufficientPrivilege
from test_generation_workflow import require_mock_test_settings

from cloudstory.config import Settings
from cloudstory.persistence.control import claim, finish, reconcile
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.story.memory import freeze


class LedgerTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.load()
        require_mock_test_settings(settings)
        self.url = settings.database_url
        key = uuid4().hex
        self.eid = Repository(self.url).create(key, key)['id']
        with connect(self.url) as c:
            freeze(c, self.eid, 1, key, 'fixture')

    def test_v22_grant_is_not_an_unconditional_repair_or_export_allowance(self):
        settings = Settings.load()
        repo = Repository(self.url)
        key = uuid4().hex
        spec = {'theme': 'Điểm dừng ' + key, 'mode': 'mock', 'approval_mode': 'auto_until_final',
                'pipeline': '2.2', 'creative_mode': 'AUTO', 'auto_repair': True, 'panel_references': True,
                'writer_vision': True, 'confirm_paid': False, 'data_consent': False, 'accept_soft_overrun': False,
                'budget_mode': 'stop-between-calls', 'stop_usd': '0.50'}
        eid = repo.create_auto_run(key, spec, settings.canon_root)
        self.assertEqual(eid, repo.create_auto_run(key, spec, settings.canon_root))
        for altered in (dict(spec, creative_mode='ADULTHOOD'), {k: v for k, v in spec.items() if k != 'pipeline'}):
            with self.assertRaises(Conflict):
                repo.create_auto_run(key, altered, settings.canon_root)
        with self.assertRaises(Conflict):
            repo.prepare_auto_grant(eid, 'a' * 64, mock=False)
        repo.prepare_auto_grant(eid, 'b' * 64, mock=True)
        grant = repo.live_grant(eid, 1)
        self.assertEqual(len(grant['steps']), 17)
        self.assertEqual({b['route'] for b in grant['steps'].values()}, {'mock'})
        for step in ('story_revision', 'story_revision_qc', 'image_revision', 'image_revision_qc',
                     'anchor', 'panel_05', 'story_qc', 'final_qc'):
            with self.subTest(step=step):
                self.assertIsNone(repo.reserve_live_operation(eid, step, '.01'))
                with self.assertRaises(Conflict):
                    claim(self.url, eid, 1, step, 'd' * 64, '.01', binding=grant['steps'][step])
        for local in ('render', 'bundle'):
            self.assertIsNone(repo.reserve_live_operation(eid, local))
        self.assertEqual(repo.get(eid)['operations'], [])
        with connect(self.url) as c:
            self.assertIsNone(c.execute('SELECT 1 FROM l2_intents WHERE episode_id=%s', (eid,)).fetchone())
        self.assertEqual(repo.cancel_auto_run(eid, 'Owner stopped before the first call')['status'], 'CANCELLED')
        self.assertIsNone(repo.reserve_live_operation(eid, 'story', '.01'))
        with self.assertRaises(Conflict):
            claim(self.url, eid, 1, 'story', 'd' * 64, '.01', binding=grant['steps']['story'])

    def test_recovery_requires_matching_anchor_blob_and_independent_billing(self):
        args = (self.url, self.eid, 1, 'anchor_recovery_qc', 'a'*64)
        attempt = claim(*args, '0.1')
        finish(self.url, self.eid, 1, attempt['intent'], attempt['fence'], 'UNKNOWN', {'http_status':404})
        store = Mock()
        receipt = {'intent': str(attempt['intent']), 'input_sha': args[-1], 'revision': 1,
                   'request_id': 'fixture', 'cost': '0.01', 'blob': {'name': 'final_qc'}}
        store.attempt_receipt.return_value = receipt, 'b'*64
        check = (self.url, store, *args[1:])
        with self.assertRaises(Conflict):
            reconcile(*check, 'fixture', '0.01')
        receipt['blob']['name'] = 'anchor_qc'
        with self.assertRaises(Conflict):
            reconcile(*check, 'fixture', '0')
        self.assertEqual(claim(*args, '0.1')['state'], 'UNKNOWN')
        self.assertEqual(reconcile(*check, 'fixture', '0.01'), receipt['blob'])
        self.assertEqual(claim(*args, '0.1')['state'], 'SETTLED')

    def test_duplicate_and_conflicting_input(self):
        args = (self.url, self.eid, 1, 'story')
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: claim(*args, 'a' * 64, '0.1'), range(2)))
        self.assertEqual(sum(r['claimed'] for r in results), 1)
        with self.assertRaises(Conflict):
            claim(*args, 'b' * 64, '0.1')

    def test_competing_reservations_and_fencing(self):
        start = Barrier(2, timeout=10)

        def compete(step):
            start.wait()
            try:
                return step, claim(self.url, self.eid, 1, step, 'a' * 64, '0.6')
            except Conflict as error:
                self.assertIn('budget', str(error))
                return None

        with ThreadPoolExecutor(2) as pool:
            winners = list(filter(None, pool.map(compete, ['a', 'b'])))
        self.assertEqual(len(winners), 1)
        step, first = winners[0]
        args = (self.url, self.eid, 1, first['intent'])
        finish(*args, first['fence'], 'UNSENT', {'confirmed_not_sent': True})
        second = claim(self.url, self.eid, 1, step, 'a' * 64, '0.6')
        with self.assertRaises(Conflict):
            finish(*args, first['fence'], 'SETTLED', {'receipt': 'stale'}, '0.1')
        finish(*args, second['fence'], 'SETTLED', {'receipt': 'fixture'}, '0.2')
        with connect(self.url) as c:
            events = c.execute('SELECT state,amount FROM l2_attempt_events WHERE intent_id=%s ORDER BY event_id',
                               (first['intent'],)).fetchall()
            self.assertEqual([e['state'] for e in events], ['CLAIMED', 'UNSENT', 'CLAIMED', 'SETTLED'])
            projection = c.execute('SELECT state,amount FROM l2_current WHERE intent_id=%s', (first['intent'],)).fetchone()
            self.assertEqual(projection, events[-1])
            self.assertEqual(projection['amount'], Decimal('0.2'))

    def test_runtime_cannot_mutate_audit(self):
        with connect(self.url) as c:
            self.assertEqual(c.execute("SELECT count(*) AS n FROM schema_migrations WHERE name='006_l2_control.sql'").fetchone()['n'], 1)
        for table in ('l2_events', 'l2_memory', 'l2_attempt_events', 'l2_runs'):
            for action in ('UPDATE', 'DELETE', 'TRUNCATE'):
                with connect(self.url) as c:
                    self.assertFalse(c.execute('SELECT has_table_privilege(current_user,%s,%s) AS ok',
                                               (table, action)).fetchone()['ok'])
        with self.assertRaises(InsufficientPrivilege), connect(self.url) as c:
            c.execute('DELETE FROM l2_runs WHERE episode_id=%s', (self.eid,))
