import json
import unittest
from unittest.mock import patch

from cloudstory.providers.openrouter import OpenRouterClient, OpenRouterError
from cloudstory.evaluation.live_qc import MODEL as QC_MODEL, PROVIDER as QC_PROVIDER


class DailyProviderTests(unittest.TestCase):
    def test_planning_and_review_use_pinned_bounded_json_contract(self):
        client = OpenRouterClient(api_key='unit-only-not-real', live=False)
        raw = {'id': 'fixture', 'usage': {'cost': 0.001},
               'choices': [{'message': {'content': '{"ideas":[]}'}, 'finish_reason': 'length'}]}
        for method, model, provider in ((client.plan_ideas, 'openai/gpt-6.1-terra', 'openai'),
                                       (client.review_novelty, QC_MODEL, QC_PROVIDER)):
            with patch.object(client, '_post_json', return_value=raw) as post:
                result = method({'canon': 'fixture', 'history': []})
            payload = post.call_args.args[1]
            self.assertEqual(payload['model'], model)
            if method == client.plan_ideas:
                self.assertEqual(payload['max_tokens'], 4000)
                self.assertEqual(payload['reasoning'], {'effort': 'low'})
                self.assertNotIn('temperature', payload)
            else:
                self.assertEqual(provider, 'azure')
                self.assertEqual(payload['max_completion_tokens'], 4000)
                self.assertNotIn('max_tokens', payload)
                self.assertEqual(payload['temperature'], 0)
                self.assertNotIn('reasoning', payload)
            self.assertEqual(payload['provider']['only'], [provider])
            self.assertFalse(payload['provider']['allow_fallbacks'])
            self.assertEqual(payload['provider']['data_collection'], 'deny')
            self.assertTrue(payload['response_format']['json_schema']['strict'])
            self.assertEqual(result.finish_reason, 'length')
            self.assertEqual(result.cost_usd, 0.001)
            self.assertEqual(json.loads(result.content), {'ideas': []})

    def test_novelty_does_not_send_when_qc_route_unavailable(self):
        client = OpenRouterClient(api_key='unit-only-not-real', live=True)
        with patch.object(client, 'verify_qc_endpoint', side_effect=OpenRouterError('unavailable')) as verify, \
                patch.object(client, '_post_json') as send, self.assertRaises(OpenRouterError):
            client.review_novelty({})
        verify.assert_called_once_with(max_tokens=4000)
        send.assert_not_called()

    def test_disabled_transport_prevents_paid_send(self):
        client = OpenRouterClient(api_key='unit-only-not-real', live=False)
        with patch.object(client, '_send_once') as send, self.assertRaises(OpenRouterError):
            client.plan_ideas({})
        send.assert_not_called()

    def test_malformed_charged_response_is_not_discarded_before_receipt(self):
        client = OpenRouterClient(api_key='unit-only-not-real', live=False)
        raw = {'id': 'fixture-billed', 'usage': {'cost': 0.002}, 'choices': []}
        with patch.object(client, '_post_json', return_value=raw):
            result = client.plan_ideas({})
        self.assertEqual(json.loads(result.content), raw)
        self.assertEqual(result.cost_usd, 0.002)
        self.assertEqual(result.request_id, 'fixture-billed')
        self.assertIsNone(result.finish_reason)
