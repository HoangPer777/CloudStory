import json
import os
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from cloudstory import api
from cloudstory.workflows.live import auto_pipeline_step
from cloudstory.persistence.repository import Conflict
from cloudstory.providers.openrouter import OpenRouterClient, OpenRouterError


class PreflightTests(unittest.TestCase):
    def test_qc_catalogue_is_public_and_rejects_incompatible_endpoints(self):
        client = OpenRouterClient(api_key='unit-test')
        model = 'google/gemini-2.5-flash-lite'
        endpoint = dict(tag='google-ai-studio', model_id=model, status=0, max_completion_tokens=3000,
                        supported_parameters=['max_tokens','response_format','temperature','structured_outputs'])
        with patch('urllib.request.urlopen') as http:
            read = http.return_value.__enter__.return_value.read
            for change in ({}, {'tag':'openai'}, {'status':1}, {'supported_parameters':['temperature']},
                           {'max_completion_tokens':1000}, {'model_id':'other'}):
                read.return_value = json.dumps({'data': {'id':model, 'architecture':{'input_modalities':['image','text']},
                                                         'endpoints':[{**endpoint, **change}]}}).encode()
                if change:
                    with self.assertRaises(OpenRouterError):
                        client.verify_qc_endpoint()
                else:
                    client.verify_qc_endpoint()
                    http.assert_called_once_with(f'https://openrouter.ai/api/v1/models/{model}/endpoints',
                                                 timeout=10)
            http.side_effect = TimeoutError
            with self.assertRaises(OpenRouterError):
                client.verify_qc_endpoint()

    def test_key_errors_never_call_network(self):
        with patch.dict(os.environ, OPENROUTER_API_KEY=''), patch('pathlib.Path.read_text', side_effect=FileNotFoundError):
            repo = Mock()
            repo.auto_run.return_value = {'policy':{'context_sha256':'ctx'}, 'request':{'mode':'live'}}
            repo.get.return_value = {'revision':1}
            repo.context.return_value = {'sha256':'ctx'}
            repo.live_grant.return_value = None
            with patch('urllib.request.urlopen') as http:
                auto_pipeline_step('test', repo, SimpleNamespace(live_enabled=True))
                repo.live_block.assert_called_once_with('test','BLOCKED_CONFIG','AUTO_KEY_MISSING')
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
