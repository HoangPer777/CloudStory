"""Isolated PostgreSQL ledger fixtures only; never activate a real campaign."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from cloudstory.config import Settings
from cloudstory.persistence.campaigns import Campaigns
from cloudstory.persistence.control import account_usage, _account_day_usage
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository, digest
from cloudstory.providers.openrouter import ProviderResult
from cloudstory.story.memory import freeze


def require_daily_test_settings(settings):
    db = urlsplit(settings.database_url)
    if (db.hostname != 'foundation-test-db' or db.path != '/cloudstory_test' or db.query
            or settings.live_enabled or settings.daily_enabled or settings.local_no_auth
            or settings.media_root != '/tmp/cloudstory-test-media'
            or settings.temporal_address != 'foundation-temporal:7233' or os.environ.get('OPENROUTER_API_KEY')):
        raise RuntimeError('Daily tests require isolated mock-only Compose settings')


def fixture_campaign(settings, *, state='ACTIVE', series=None):
    require_daily_test_settings(settings)
    with connect(settings.database_url) as conn:
        today = conn.execute("SELECT (clock_timestamp() AT TIME ZONE 'Asia/Ho_Chi_Minh')::date AS day").fetchone()['day']
    request = {'series': series or uuid4().hex, 'mode': 'mock', 'starts_on': today.isoformat(),
               'ends_on': (today + timedelta(days=365)).isoformat(), 'confirm_paid': False,
               'data_consent': False, 'accept_soft_overrun': False}
    row = Campaigns(settings.database_url).create(uuid4().hex, request, settings)
    # This is fixture preparation, not an API or worker activation path.
    if state != 'DRAFT':
        with connect(settings.database_url) as conn:
            conn.execute('UPDATE daily_campaigns SET state=%s WHERE id=%s', (state, row['id']))
        row['state'] = state
    return row


class CampaignLedgerTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings.load()
        require_daily_test_settings(self.settings)
        self.campaign = fixture_campaign(self.settings)
        self.repo = Campaigns(self.settings.database_url)
        self.account = 'fixture-account-' + uuid4().hex
        self.network = patch('urllib.request.urlopen', side_effect=AssertionError('No external HTTP in daily tests'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def claim(self, key='call', *, campaign=None, request=None):
        return self.repo.claim_call((campaign or self.campaign)['id'], key, 'ideas', digest({'batch': key}),
                                   request or {'fixture': key}, self.account)

    def settle(self, attempt, cost='0.01', request_id='fixture-generation'):
        return self.repo.record_result(attempt['id'], attempt['fence'],
            ProviderResult('{"ideas":[]}', None, cost, request_id, 'stop'))

    def test_creation_is_draft_idempotent_and_immutable(self):
        row = fixture_campaign(self.settings, state='DRAFT')
        same = self.repo.create(row['idempotency_key'], row['request'], self.settings)
        self.assertEqual(row['id'], same['id'])
        self.assertEqual(same['state'], 'DRAFT')
        with self.assertRaises(Conflict):
            self.repo.create(row['idempotency_key'], {**row['request'], 'series': 'changed'}, self.settings)
        with self.assertRaises(Conflict):
            self.claim(campaign=row)
        with self.assertRaises(InsufficientPrivilege), connect(self.settings.database_url) as conn:
            conn.execute("UPDATE daily_campaigns SET policy='{}' WHERE id=%s", (row['id'],))

    def test_single_send_restart_and_preserved_raw_receipt(self):
        first = self.claim()
        self.assertTrue(first['claimed'])
        self.assertEqual(first['amount'], Decimal('0.50'))
        restarted = Campaigns(self.settings.database_url).claim_call(self.campaign['id'], 'call', 'ideas',
            digest({'batch': 'call'}), {'fixture': 'call'}, self.account)
        self.assertFalse(restarted['claimed'])
        self.assertEqual(restarted['state'], 'CLAIMED')
        self.assertEqual(self.settle(first), 'SETTLED')
        self.assertEqual(self.settle(first), 'SETTLED')
        replay = self.claim()
        self.assertFalse(replay['claimed'])
        self.assertEqual(json.loads(replay['evidence']['content']), {'ideas': []})
        self.assertEqual(account_usage(self.settings.database_url, self.account, strict=True)['spent'], Decimal('0.01'))
        with self.assertRaises(Conflict):
            self.claim(request={'changed': True})
        with connect(self.settings.database_url) as conn:
            self.assertEqual(conn.execute('SELECT count(*) AS n FROM campaign_call_events WHERE call_id=%s',
                                         (first['id'],)).fetchone()['n'], 2)
            with self.assertRaises(InsufficientPrivilege):
                conn.execute('DELETE FROM campaign_call_events WHERE call_id=%s', (first['id'],))

    def test_missing_billing_quarantines_and_never_releases_reservation(self):
        for cost, request_id in ((None, 'fixture'), ('0', None)):
            self.account = 'fixture-account-' + uuid4().hex
            first = self.claim(key=uuid4().hex)
            self.assertEqual(self.settle(first, cost, request_id), 'UNKNOWN')
            usage = account_usage(self.settings.database_url, self.account, strict=True)
            self.assertTrue(usage['blocked'])
            self.assertEqual(usage['spent'], Decimal('0.50'))
            with self.assertRaises(Conflict):
                self.claim(key=uuid4().hex)
            with self.assertRaises(Conflict):
                self.settle(first, '0', 'later-id-not-reconciled')

    def test_transport_unknown_and_inflight_block_other_campaigns(self):
        other = fixture_campaign(self.settings)
        first = self.claim()
        with self.assertRaises(Conflict):
            self.claim('other', campaign=other)
        self.assertEqual(self.repo.record_unknown(first['id'], first['fence'], 'TimeoutError'), 'UNKNOWN')
        with self.assertRaises(Conflict):
            self.claim('other', campaign=other)

    def test_account_serialization_allows_only_one_concurrent_send(self):
        def attempt(_):
            try:
                return self.claim(uuid4().hex)['claimed']
            except Conflict:
                return False
        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(sorted(executor.map(attempt, range(2))), [False, True])

    def test_overrun_is_recorded_and_new_campaign_does_not_reset_account(self):
        first = self.claim()
        self.assertEqual(self.settle(first, '0.6'), 'SETTLED')
        self.assertEqual(account_usage(self.settings.database_url, self.account, strict=True)['spent'], Decimal('0.6'))
        with self.assertRaises(Conflict):
            self.claim('new', campaign=fixture_campaign(self.settings))

    def test_episode_and_planning_share_usage_and_unknown_fences(self):
        first = self.claim()
        self.settle(first, '0.12')
        episode = Repository(self.settings.database_url).create(uuid4().hex, 'ledger fixture')['id']
        with connect(self.settings.database_url) as conn:
            freeze(conn, episode, 1, self.campaign['series'], 'live-stop-v1')
            intent, fence = uuid4(), uuid4()
            conn.execute('INSERT INTO l2_intents VALUES (%s,%s,1,%s,%s)', (intent, episode, 'story', digest('fixture')))
            conn.execute('''INSERT INTO l2_attempt_events(intent_id,fence,state,amount,evidence)
                VALUES (%s,%s,'CLAIMED',0.2,%s)''',
                (intent, fence, Jsonb({'account': self.account})))
        usage = account_usage(self.settings.database_url, self.account, strict=True)
        self.assertEqual(usage['spent'], Decimal('0.32'))
        self.assertTrue(usage['in_flight'])
        with connect(self.settings.database_url) as conn:
            self.assertEqual(_account_day_usage(conn, self.account, self.campaign['starts_on']), Decimal('0.32'))
        with self.assertRaises(Conflict):
            self.claim('second')

    def test_scope_expiry_and_pause_do_not_authorize_calls(self):
        for state in ('PAUSED', 'EXPIRED', 'DRAFT'):
            row = fixture_campaign(self.settings, state=state)
            with self.assertRaises(Conflict):
                self.claim(campaign=row)
