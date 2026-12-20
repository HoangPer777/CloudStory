import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from cloudstory.config import Settings
from psycopg.types.json import Jsonb
from cloudstory.persistence.control import claim, reconcile, finish
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository, digest
from cloudstory.providers.openrouter import ProviderResult
from cloudstory.rendering.storage import Storage, sha256
from cloudstory.story.memory import freeze
from cloudstory.workflows.activities import finish_daily_episode, pipeline_step, process_generation_request, run_mock_attempt
from test_generation_workflow import require_mock_test_settings


class MockBoundaryTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.load()
        require_mock_test_settings(settings)
        self.url = settings.database_url
        self.eid = Repository(self.url).create_daily_generation(uuid4().hex, settings.canon_root)['episode_id']
        self.binding = {'model': 'fixture', 'account': uuid4().hex, 'route': 'mock',
                        'pack_sha': sha256(b'pack'), 'policy': 'p1'}
        self.payload = {'prompt': 'fixture', 'reference': b'pack'}
        self.sha = digest({'prompt': 'fixture', 'binding': self.binding})
        self.generate = Mock(return_value=ProviderResult(b'bytes', 'image/png', 0.02, 'request-1'))
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Storage(temp.name)
        with connect(self.url) as c:
            freeze(c, self.eid, 1, uuid4().hex, 'p1')

    def grant(self, **overrides):
        details = dict(steps={'anchor': self.binding}, expires_at='2099-01-01T00:00:00Z',
                       call_cap='0.05', month_cap='10')
        details.update(overrides)
        with connect(self.url) as c:
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,1,'GRANT','test',%s)",
                      (self.eid, Jsonb(details)))

    def send(self):
        return run_mock_attempt(self.url, self.store, self.eid, 1, 'anchor', self.payload,
                                self.binding, '0.04', self.generate)

    def test_guard_before_send(self):
        with self.assertRaises(Conflict):
            claim(self.url, self.eid, 1, 'anchor', self.sha, '0.04')
        with self.assertRaises(Conflict):
            self.send()
        for invalid in ({'steps': {}}, {'call_cap': '0.01'}, {'month_cap': '0.01'},
                        {'expires_at': '2000-01-01T00:00:00Z'}):
            self.grant(**invalid)
            with self.assertRaises(Conflict):
                self.send()
        self.generate.assert_not_called()

    def test_crash_before_send_does_not_lease_again(self):
        self.grant()
        result = claim(self.url, self.eid, 1, 'anchor', self.sha, '0.04', binding=self.binding)
        self.assertTrue(result['claimed'])
        self.assertEqual(self.send(), 'CLAIMED')
        self.generate.assert_not_called()

    def test_commit_ack_lost_does_not_replace_settlement(self):
        self.grant()

        def lose_ack(*args):
            finish(*args)
            raise OSError('commit acknowledgement lost')

        with patch('cloudstory.persistence.control.finish', side_effect=lose_ack):
            self.assertEqual(self.send(), 'UNKNOWN')
        self.assertEqual(self.send(), 'SETTLED')
        self.generate.assert_called_once()

    def test_reconcile_receipt_once_after_db_interruption(self):
        self.grant()
        def lose_first_write(*args):
            if args[5] == 'SETTLED':
                raise OSError('interrupted')
            return finish(*args)

        with patch('cloudstory.persistence.control.finish', side_effect=lose_first_write):
            self.assertEqual(self.send(), 'UNKNOWN')
        with connect(self.url) as c:
            row = c.execute('SELECT c.* FROM l2_current c JOIN l2_intents USING(intent_id) WHERE episode_id=%s',
                            (self.eid,)).fetchone()
        self.assertEqual(row['state'], 'UNKNOWN')
        self.assertEqual(self.send(), 'UNKNOWN')
        args = self.url, self.store, self.eid, 1, 'anchor', self.sha
        with self.assertRaises(Conflict):
            reconcile(*args, 'wrong-id', '0.02')
        for _ in range(2):
            blob = reconcile(*args, 'request-1', '0.02')
            self.assertEqual(self.store.read(self.eid, blob), b'bytes')
        with self.assertRaises(Conflict):
            finish(self.url, self.eid, 1, row['intent_id'], row['fence'], 'SETTLED', {'late': True}, '0.02')
        self.assertEqual(self.send(), 'SETTLED')
        self.generate.assert_called_once()

    def test_timeout_never_resends(self):
        self.grant()
        self.generate.side_effect = TimeoutError
        self.assertEqual(self.send(), 'UNKNOWN')
        self.assertEqual(self.send(), 'UNKNOWN')
        self.generate.assert_called_once()
        with self.assertRaises(FileNotFoundError):
            reconcile(self.url, self.store, self.eid, 1, 'anchor', self.sha, 'request-1', '0.02')
        self.grant(steps={'panel_02': self.binding})
        with self.assertRaisesRegex(Conflict, 'Unresolved attempt'):
            claim(self.url, self.eid, 1, 'panel_02', self.sha, '0.04', binding=self.binding)

    def test_blob_without_receipt_does_not_authorize_resend(self):
        self.grant()
        with patch.object(self.store, 'receipt', side_effect=OSError('storage full')):
            self.assertEqual(self.send(), 'UNKNOWN')
        self.assertEqual(self.send(), 'UNKNOWN')
        self.generate.assert_called_once()


class BlockedPanelTests(unittest.TestCase):
    def test_final_artifact_does_not_override_cost_block(self):
        settings = Settings.load()
        require_mock_test_settings(settings)
        repo = Repository(settings.database_url)
        for bad_cost in (None, -1, float('inf'), float('nan'), 2):
            with self.subTest(cost=bad_cost):
                day = 'blocked-' + uuid4().hex
                episode = repo.create_daily_generation(day, settings.canon_root)
                eid = episode['episode_id']
                self.assertEqual(process_generation_request(episode['request_id']), 'COMPLETE')
                for kind in ('story', 'reference', 'anchor'):
                    if kind == 'anchor':
                        self.assertEqual(pipeline_step(eid, repo, settings), 'AWAITING_ANCHOR_APPROVAL')
                    row = repo.get(eid)
                    artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
                    repo.approve(eid, kind, row['revision'], artifact['sha256'])
                for _ in range(3):
                    self.assertEqual(pipeline_step(eid, repo, settings), 'GENERATING_PANELS')
                request = repo.create_daily_panel_generation(day, eid, 5)['request_id']
                self.assertEqual(repo.pipeline_action(eid, 'panel_05')['action'], 'panel_05')
                outcome = repo.settle(eid, 'panel_05', {'panel_05': {'fixture': True}}, cost=bad_cost,
                                      next_status='GENERATING_PANELS')
                self.assertEqual(outcome, 'BLOCKED_COST')
                before = repo.get(eid)['operations']
                self.assertEqual(process_generation_request(request), 'BLOCKED_COST')
                self.assertEqual(repo.generation_request(request)['status'], 'UNKNOWN')
                self.assertEqual(finish_daily_episode(eid), 'BLOCKED_COST')
                self.assertEqual(repo.get(eid)['status'], 'BLOCKED_COST')
                self.assertEqual(repo.get(eid)['operations'], before)
