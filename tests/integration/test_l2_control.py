import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from psycopg.errors import InsufficientPrivilege

from cloudstory.config import Settings
from cloudstory.persistence.control import claim, finish
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.story.memory import freeze
from test_generation_workflow import require_mock_test_settings


class LedgerTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.load()
        require_mock_test_settings(settings)
        self.url = settings.database_url
        key = uuid4().hex
        self.eid = Repository(self.url).create(key, key)['id']
        with connect(self.url) as c:
            freeze(c, self.eid, 1, key, 'fixture')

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
