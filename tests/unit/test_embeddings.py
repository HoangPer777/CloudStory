import json
import math
import unicodedata
import unittest
from unittest.mock import Mock

from cloudstory.providers.embeddings import (DIMENSIONS, MODEL, EmbeddingsClient,
                                            profile_text, vectors_from_response)


def response(vectors):
    return json.dumps({'model': MODEL, 'data': [
        {'index': i, 'embedding': vector} for i, vector in enumerate(vectors)]})


class EmbeddingTests(unittest.TestCase):
    def test_full_dimensions_normalized_and_ordered_by_index(self):
        data = json.loads(response([[3, 4] + [0] * (DIMENSIONS - 2), [0, 2] + [0] * (DIMENSIONS - 2)]))
        data['data'].reverse()
        vectors = vectors_from_response(json.dumps(data), 2)
        self.assertEqual(vectors[0][:2], [0.6, 0.8])
        self.assertEqual(vectors[1][:2], [0, 1])
        self.assertAlmostEqual(math.hypot(*vectors[0]), 1)

    def test_invalid_response_is_rejected_without_guessing(self):
        valid = json.loads(response([[1] + [0] * (DIMENSIONS - 1)]))
        cases = [[], {}, {**valid, 'model': 'another/model'}, {**valid, 'data': {}},
                 {**valid, 'data': [None]}]
        for vector in ([0] * DIMENSIONS, [1] * 1024, [True] * DIMENSIONS,
                       [float('nan')] * DIMENSIONS, [float('inf')] * DIMENSIONS):
            cases.append(json.loads(response([vector])))
        for index in (True, -1, 1, '0'):
            cases.append({**valid, 'data': [{'index': index, 'embedding': [1] * DIMENSIONS}]})
        cases.append({**valid, 'data': valid['data'] * 2})
        for case in cases:
            with self.subTest(case=str(case)[:80]), self.assertRaises(ValueError):
                vectors_from_response(json.dumps(case), 1)

    def test_recipe_preserves_accents_nfc_and_separates_query_document(self):
        content = {k: ' Mây  muốn\n chơi ' for k in ('title','wish','setting','prop','conflict','turn','payoff')}
        decomposed = {k: unicodedata.normalize('NFD', v) for k, v in content.items()}
        doc = profile_text(content, 'topic', 'document')
        self.assertIn('Mây muốn chơi', doc)
        self.assertNotIn('Instruct:', doc)
        self.assertEqual(doc, profile_text(decomposed, 'topic', 'document'))
        self.assertTrue(profile_text(content, 'topic', 'query').startswith('Instruct:'))
        self.assertNotEqual(doc, profile_text(content, 'plot', 'document'))
        with self.assertRaises(ValueError):
            profile_text(content, 'topic', 'unknown')

    def test_pinned_route_raw_result_retained_before_validation(self):
        transport = Mock()
        transport._post_json.return_value = {'model': MODEL, 'data': 'malformed-but-charged',
                                             'id': 'fixture', 'usage': {'cost': 0.01}}
        result = EmbeddingsClient(transport).embed(['Mây muốn chơi'])
        url, payload = transport._post_json.call_args.args
        self.assertTrue(url.endswith('/embeddings'))
        self.assertEqual(payload['model'], MODEL)
        self.assertEqual(payload['encoding_format'], 'float')
        self.assertNotIn('dimensions', payload)
        self.assertEqual(payload['provider'], {'only': ['nebius'], 'quantizations': ['bf16'],
            'allow_fallbacks': False, 'data_collection': 'deny', 'require_parameters': True})
        self.assertEqual(json.loads(result.content)['data'], 'malformed-but-charged')
        self.assertEqual(result.cost_usd, 0.01)
        self.assertEqual(result.request_id, 'fixture')

    def test_missing_billing_is_not_estimated(self):
        transport = Mock()
        transport._post_json.return_value = {'model': MODEL, 'data': []}
        result = EmbeddingsClient(transport).embed(['Mây'])
        self.assertIsNone(result.cost_usd)
        self.assertIsNone(result.request_id)

    def test_input_bounds_prevent_transport(self):
        transport = Mock()
        client = EmbeddingsClient(transport)
        for texts in (None, 'text', [], ['x'] * 21, [''], [' '], [None], ['x' * 16001]):
            with self.subTest(texts=str(texts)[:30]), self.assertRaises(ValueError):
                client.embed(texts)
        transport._post_json.assert_not_called()
