import os
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from cloudstory import api
from cloudstory.workflows.live import auto_pipeline_step
from cloudstory.persistence.repository import Conflict


class PreflightTests(unittest.TestCase):
    def test_key_errors_never_call_network(self):
        for expected, code in [('', 'MISSING'), ('0'*64, 'MISMATCH')]:
            repo = Mock()
            repo.auto_run.return_value = {'policy':{'context_sha256':'ctx'}, 'request':{'mode':'live'}}
            repo.get.return_value = {'revision':1}
            repo.context.return_value = {'sha256':'ctx'}
            repo.live_grant.return_value = None
            with patch.dict(os.environ, OPENROUTER_API_KEY='fake', CLOUDSTORY_REQUIRE_OPENROUTER_KEY_FINGERPRINT='1',
                            CLOUDSTORY_OPENROUTER_API_KEY_SHA256=expected), patch('urllib.request.urlopen') as http:
                auto_pipeline_step('test', repo, SimpleNamespace(live_enabled=True))
                repo.live_block.assert_called_once_with('test','BLOCKED_CONFIG','AUTO_KEY_FINGERPRINT_'+code)
                http.assert_not_called()

    def test_release_requires_explicit_verification(self):
        body = api.ReleaseLiveSlot(episode_id='12345678-1234-1234-1234-123456789012', confirm_abandon=True,
                                   reason='test', reconcile_blocked_config=True)
        with patch.object(api,'_completed_preflight',side_effect=TimeoutError), patch.object(api.repo,'release_live_slot') as release:
            with self.assertRaises(Conflict):
                api.release_live_slot(body)
            release.assert_not_called()

    def test_reconciliation_rejects_unresolved_or_unclean(self):
        repo = api.repo
        for blockers in (['EPISODE_WORKFLOW_DISPATCHED','L2_ATTEMPT_UNRESOLVED'], ['EPISODE_WORKFLOW_DISPATCHED']):
            with patch('cloudstory.persistence.repository.connect') as connect, patch.object(repo,'_dispatch_or_l2_blockers',return_value=blockers):
                c=connect.return_value.__enter__.return_value
                c.execute.return_value.fetchone.side_effect=[dict(provider='live',status='BLOCKED_CONFIG',revision=1,
                    workflow_id='auto-episode-id'),dict(episode_id='id'),None,None,None]
                with self.assertRaises(Conflict):
                    repo.release_live_slot('id','test',preflight_run_id='verified')
                self.assertFalse(any('DELETE FROM' in call.args[0] for call in c.execute.call_args_list))
