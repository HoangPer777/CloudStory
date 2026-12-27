import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from dataclasses import replace

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
import cloudstory.api as api_module
from cloudstory.providers.live_budget import MODE, amount, stop_threshold, remaining_reservation, account_reservation
from cloudstory.providers.openrouter import OpenRouterClient


class LiveBudgetTests(unittest.TestCase):
    def test_new_month_limit_still_obeys_episode_limit_and_unknown_hold(self):
        from cloudstory.evaluation.auto_policy import AUTO_MONTH_STOP_USD
        self.assertEqual(account_reservation('0', '.50', '.50', AUTO_MONTH_STOP_USD), Decimal('.50'))
        self.assertEqual(account_reservation('.49', '.50', '.50', AUTO_MONTH_STOP_USD), Decimal('.01'))
        self.assertEqual(account_reservation('0', '.50', '.99', AUTO_MONTH_STOP_USD), Decimal('.01'))
        for spent, unknown in [('1.00', False), ('.50', True)]:
            with self.assertRaises(ValueError):
                account_reservation('0', '.50', spent, AUTO_MONTH_STOP_USD, unresolved=unknown)
        with self.assertRaises(ValueError):
            stop_threshold(AUTO_MONTH_STOP_USD, MODE)

    def test_auto_reservation_respects_account_carryover(self):
        self.assertEqual(account_reservation('0', '.5', '.17', '.5'), Decimal('.33'))
        self.assertEqual(account_reservation('.45', '.5', '.17', '.5'), Decimal('.05'))

    def test_auto_account_exhaustion_and_unknown_do_not_reset(self):
        for spent, unresolved in (('.50', False), ('.51', False), ('.1', True)):
            with self.assertRaises(ValueError):
                account_reservation('0', '.5', spent, '.5', unresolved=unresolved)

    def test_story_output_allowance_is_8k_without_dropping_system_or_route_guards(self):
        client = OpenRouterClient(api_key='test-only', live=True)
        with patch.object(client, '_post_json', return_value={
                'id': 'test-story', 'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}],
                'usage': {'cost': .002}}) as send:
            client.generate_story('complete system prompt', 'five scene request')
        payload = send.call_args.args[1]
        self.assertEqual(payload['max_tokens'], 8000)
        self.assertEqual(payload['messages'][0], {'role': 'system', 'content': 'complete system prompt'})
        self.assertEqual(payload['messages'][1], {'role': 'user', 'content': 'five scene request'})
        self.assertFalse(payload['provider']['allow_fallbacks'])
        self.assertEqual(payload['model'], 'openai/gpt-6.1-terra')
        self.assertEqual(payload['reasoning'], {'effort': 'medium'})
        self.assertNotIn('temperature', payload)

    def test_stop_mode_is_explicit_and_bounded(self):
        self.assertEqual(stop_threshold('.5', MODE), Decimal('.5'))
        for value, mode in (('.51', MODE), ('0', MODE), ('.5', 'hard-cap'), ('NaN', MODE)):
            with self.subTest(value=value, mode=mode), self.assertRaises(ValueError):
                stop_threshold(value, mode)

    def test_invalid_money_never_becomes_zero(self):
        for value in (None, True, False, 'NaN', 'Infinity', '-.01', 'not-money'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                amount(value)

    def test_stop_between_calls_reserves_remaining_not_a_fake_per_call_bound(self):
        self.assertEqual(remaining_reservation('.12', '.5'), Decimal('.38'))
        for spent, unresolved in (('.5', False), ('.6', False), ('0', True)):
            with self.subTest(spent=spent, unresolved=unresolved), self.assertRaises(ValueError):
                remaining_reservation(spent, '.5', unresolved=unresolved)

    def test_grant_contract_requires_owner_consent_and_stop_policy(self):
        eid = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
        body = {'revision': 1, 'confirm_live': True, 'data_consent': True, 'budget_mode': MODE,
                'stop_usd': '.50', 'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        enabled = replace(api_module.settings, live_enabled=True, openrouter_key_fingerprint='a' * 64)
        with patch.object(api_module, 'settings', enabled), \
                patch.object(api_module.repo, 'create_live_grant', return_value={'budget_mode': MODE}) as grant, \
                TestClient(api_module.app) as client:
            auth = ('owner', enabled.review_token)
            url = f'/api/v1/episodes/{eid}/live-grant'
            self.assertEqual(client.post(url, json=body).status_code, 401)
            for change in ({'budget_mode': 'hard-cap'}, {'confirm_live': 1}, {'data_consent': False},
                           {'stop_usd': '.51'}, {'api_key': 'must-not-be-accepted'}):
                with self.subTest(change=change):
                    self.assertEqual(client.post(url, auth=auth, json={**body, **change}).status_code, 422)
            response = client.post(url, auth=auth, json=body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(grant.call_args.args[-1], 'a' * 64)
        grant.assert_called_once()

    def test_live_legacy_episode_route_cannot_bypass_manual_trial(self):
        with patch.object(api_module, 'settings', replace(api_module.settings, live_enabled=True)), \
                patch.object(api_module.repo, 'create') as create, TestClient(api_module.app) as client:
            response = client.post('/episodes', auth=('owner', api_module.settings.review_token),
                                   headers={'Idempotency-Key': 'no-legacy-live'}, json={'theme': 'test', 'mode': 'live'})
        self.assertEqual(response.status_code, 409)
        create.assert_not_called()
