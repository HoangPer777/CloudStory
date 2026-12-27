import base64
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from cloudstory.providers.openrouter import (
    IMAGE_MODEL,
    OpenRouterClient,
    OpenRouterError,
)

PNG = b"\x89PNG\r\n\x1a\nfixture"


class OpenRouterImageModelTests(unittest.TestCase):
    def test_terra_canary_pins_openai_without_changing_legacy_or_images(self):
        client = OpenRouterClient(api_key='fixture')
        response = {'id': 'fixture', 'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}],
                    'usage': {'cost': .001}}
        with patch.object(client, '_post_json', return_value=response) as send:
            client.generate_story('instructions', 'brief', reference=PNG, model='openai/gpt-6.1-terra', canary=True)
            payload = send.call_args.args[1]
            self.assertEqual(payload['model'], 'openai/gpt-6.1-terra')
            self.assertEqual(payload['provider'], {'only': ['openai'], 'allow_fallbacks': False,
                                                    'data_collection': 'deny'})
            self.assertEqual(payload['max_tokens'], 12000)
            self.assertEqual(payload['reasoning'], {'effort': 'medium'})
            self.assertEqual(payload['response_format'], {'type': 'json_object'})
            self.assertEqual(payload['messages'][1]['content'][1]['type'], 'image_url')
            with self.assertRaises(OpenRouterError):
                client.generate_story('instructions', 'brief', model='unapproved/other')
            with self.assertRaises(OpenRouterError):
                client.generate_story('instructions', 'brief', model='anthropic/claude-sonnet-5.6')
            with self.assertRaises(OpenRouterError):
                client.generate_story('instructions', 'brief', model='anthropic/claude-haiku-4.5', canary=True)
            send.assert_called_once()
            client.generate_story('instructions', 'legacy')
            self.assertEqual(send.call_args.args[1]['model'], 'openai/gpt-6.1-terra')
            self.assertEqual(send.call_args.args[1]['provider']['only'], ['openai'])
            self.assertEqual(send.call_args.args[1]['max_tokens'], 8000)
            self.assertEqual(send.call_args.args[1]['response_format'], {'type': 'json_object'})

    def test_403_classifies_without_leaking_provider_or_prompt_details(self):
        secret = 'never-log-the-fixture'
        client = OpenRouterClient(api_key=secret, live=True)
        for meta, message, expected in (
            ({'limit_source': 'openrouter_guardrail_budget'}, secret, 'openrouter_guardrail_budget'),
            ({'error_type': 'permission_denied'}, secret, 'permission_denied'),
            ({'error_type': 'content_policy_violation'}, secret, 'content_policy_violation'),
            ({'flagged_input': secret}, secret, 'moderation'),
            ({'patterns': [secret]}, secret, 'guardrail'),
            ({'raw': secret}, 'Model unavailable in this region', 'region_restricted'),
            ({'limit_source': [secret], 'error_type': secret}, secret, 'forbidden_unclassified'),
        ):
            error = {'code': 403, 'message': message, 'metadata': meta}
            body = json.dumps({'error': error, 'user_id': secret}).encode()
            with self.subTest(reason=expected), patch('urllib.request.urlopen') as send:
                send.side_effect = urllib.error.HTTPError('https://openrouter.ai', 403, secret, {}, io.BytesIO(body))
                with self.assertRaises(OpenRouterError) as caught:
                    client.generate_story('fixture', secret)
                send.assert_called_once()
                self.assertEqual(caught.exception.status_code, 403)
                self.assertEqual(caught.exception.forbidden_reason, expected)
                self.assertNotIn(secret, str(caught.exception) + repr(vars(caught.exception)))

    def test_403_malformed_or_large_body_and_embedded_errors_are_not_retried(self):
        client = OpenRouterClient(api_key='fixture', live=True)
        for raw in (b'<html>secret</html>', b'{' + b' ' * 20000 + b'}'):
            stream = io.BytesIO(raw)
            error = urllib.error.HTTPError('https://openrouter.ai', 403, 'forbidden', {}, stream)
            with patch('urllib.request.urlopen', side_effect=error) as send, self.assertRaises(OpenRouterError) as caught:
                client.generate_story('fixture', 'fixture')
            self.assertEqual(caught.exception.forbidden_reason, 'forbidden_unclassified')
            self.assertLessEqual(stream.tell(), 16384)
            send.assert_called_once()
        err = {'code': 403, 'message': 'secret', 'metadata': {'error_type': 'refusal'}}
        for payload in ({'error': err}, {'choices': [{'error': err}]}):
            with patch('urllib.request.urlopen') as send, self.assertRaises(OpenRouterError) as caught:
                response = send.return_value.__enter__.return_value
                response.headers = {}
                response.read.return_value = json.dumps(payload).encode()
                client.generate_story('fixture', 'fixture')
            self.assertIsNone(caught.exception.status_code)
            self.assertEqual(caught.exception.forbidden_reason, 'refusal')
            self.assertNotIn('secret', str(caught.exception))
            send.assert_called_once()

    def test_directed_panel_uses_four_ordered_images_without_changing_quality(self):
        raw = [PNG + bytes([n]) for n in range(4)]
        result = {'data': [{'b64_json': base64.b64encode(PNG).decode(), 'media_type': 'image/png'}]}
        client = OpenRouterClient(api_key='fixture')
        with tempfile.TemporaryDirectory() as folder, patch.object(client, '_post_json', return_value=result) as send:
            master = Path(folder) / 'master.png'
            master.write_bytes(raw[0])
            self.assertRaises(OpenRouterError, client.generate_panel, 'test', master, anchors=raw[1:])
            self.assertRaises(OpenRouterError, client.generate_panel, 'test', master, anchors=raw, directed=True)
            client.generate_panel('test', master, anchors=raw[1:], directed=True)
            send.assert_called_once()
            payload = send.call_args.args[1]
            self.assertEqual([base64.b64decode(p['image_url']['url'].split(',')[1])
                              for p in payload['input_references']], raw)
            self.assertEqual((payload['model'], payload['quality'], payload['n']), (IMAGE_MODEL, 'low', 1))

    def test_directed_qc_is_blind_to_script_copy_and_later_scenes(self):
        from cloudstory.story.story_writer import mock_package
        package = mock_package('Future-only theme', 'AUTO')
        scene = package['story']['panels'][3]
        frame = package['direction']['scenes'][3]
        data = {'stage': 'panel', 'sequence': 4, 'creative_qc': True, 'normalized_qc': True,
                'image_text_mode': 'model_bubbles', 'story': package['story'], 'storyboard': frame,
                'checks': {'hand': 'Only a hand'}, 'target_image_indices': [3],
                'reference_roles': frame['references'], 'context': {'secret': 'not for panel review'}}
        client = OpenRouterClient(api_key='fixture')
        with patch.object(client, '_post_json', return_value={'choices': [{'message': {'content': '{}'}}]}) as send:
            client.review('review', json.dumps(data), [PNG]*4)
            content = send.call_args.args[1]['messages'][1]['content']
            text = json.dumps(content, ensure_ascii=False)
            self.assertNotIn(scene['dialogue'][0]['text'], text)
            self.assertNotIn('Future-only theme', text)
            self.assertNotIn('not for panel review', text)
            self.assertNotIn(package['story']['panels'][4]['action'], text)
            self.assertIn('HAND_ONLY', text)
            self.assertIn('TARGET scene 4', content[-2]['text'])
            self.assertEqual(text.count('REFERENCE ONLY'), 3)
            with self.assertRaises(OpenRouterError):
                client.review('review', json.dumps(dict(data, reference_roles=[])), [PNG]*4)
            send.assert_called_once()

    def test_directed_final_qc_only_sees_five_targets_and_no_transcription_answers(self):
        from cloudstory.evaluation.scene_checks import FINAL_CHECKS
        from cloudstory.story.story_v2 import lettering
        from cloudstory.story.story_writer import mock_package

        package = mock_package('Private brief', 'AUTO')
        panels = package['story']['panels']
        data = {'stage': 'final', 'sequence': None, 'checks': FINAL_CHECKS, 'creative_qc': True,
                'normalized_qc': True, 'image_text_mode': 'model_bubbles', 'story': package['story'],
                'direction': package['direction'], 'target_image_indices': [1, 2, 3, 4, 5],
                'context': {'memory': 'Hidden draft'}, 'rendered_manifest': {'story': package['story']},
                'reading_order': [{'sequence': p['sequence'], 'age': p['age'],
                                   'speakers': [line['speaker'] for line in lettering(p)]} for p in panels]}
        client = OpenRouterClient(api_key='fixture')
        with patch.object(client, '_post_json', return_value={'choices': [{'message': {'content': '{}'}}]}) as send:
            for wrong in ([], [PNG]*5, [PNG]*7):
                self.assertRaises(OpenRouterError, client.review, 'review', json.dumps(data), wrong)
            wrong_order = dict(data, target_image_indices=[0, 1, 2, 3, 4])
            self.assertRaises(OpenRouterError, client.review, 'review', json.dumps(wrong_order), [PNG]*6)
            client.review('review', json.dumps(data), [PNG]*6)
            send.assert_called_once()
        content = send.call_args.args[1]['messages'][1]['content']
        details = json.loads(content[0]['text'])
        self.assertEqual(details['reading_order'], data['reading_order'])
        self.assertEqual(details['checks'], FINAL_CHECKS)
        self.assertFalse({'story', 'rendered_manifest', 'context'} & details.keys())
        for panel in panels:
            for line in lettering(panel):
                self.assertNotIn(line['text'], content[0]['text'])
        self.assertIn('REFERENCE ONLY', content[1]['text'])
        self.assertEqual(len(content), 13)
        for n in range(1, 6):
            self.assertIn(f'TARGET scene {n}', content[2*n+1]['text'])

    def test_oversized_qc_uses_full_resolution_jpeg_without_mutating_pngs(self):
        out = io.BytesIO()
        Image.new('RGBA', (128, 192), (12, 34, 56, 128)).save(out, format='PNG')
        # Trailing PNG bytes mimic large inputs without large test fixtures.
        raw = out.getvalue() + b'padding' * 10000
        images = [raw] * 6
        client = OpenRouterClient(api_key='test-only', live=True)
        response = {'id': 'qc-test', 'choices': [{'message': {'content': '{}'}}], 'usage': {'cost': .001}}
        with patch('cloudstory.providers.openrouter.QC_MAX_REQUEST_BYTES', 100000), \
                patch.object(client, '_post_json', return_value=response) as send:
            client.review('rubric', json.dumps({'stage': 'final', 'image_text_mode': 'model_bubbles'}), images)
        payload = send.call_args.args[1]
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False).encode()), 100000)
        content = payload['messages'][1]['content']
        labels, parts = content[1::2], content[2::2]
        self.assertIn('REFERENCE ONLY', labels[0]['text'])
        for n in range(1, 6):
            self.assertIn(f'TARGET scene {n}', labels[n]['text'])
        self.assertEqual(len(parts), 6)
        for part in parts:
            url = part['image_url']['url']
            self.assertTrue(url.startswith('data:image/jpeg;base64,'))
            with Image.open(io.BytesIO(base64.b64decode(url.split(',', 1)[1]))) as image:
                self.assertEqual(image.size, (128, 192))
        self.assertEqual(images, [raw] * 6)

    def test_qc_still_over_budget_sends_nothing(self):
        out = io.BytesIO()
        Image.new('RGB', (16, 24), 'white').save(out, format='PNG')
        client = OpenRouterClient(api_key='test-only', live=True)
        with patch('cloudstory.providers.openrouter.QC_MAX_REQUEST_BYTES', 1), \
                patch.object(client, '_post_json') as send:
            with self.assertRaisesRegex(OpenRouterError, 'no request sent'):
                client.review('rubric', json.dumps({'stage': 'final'}), [out.getvalue()]*6)
        send.assert_not_called()

    def test_reference_and_continuity_images_cannot_become_panel_targets(self):
        client = OpenRouterClient(api_key='test-only', live=True)
        evidence = {'stage':'panel', 'sequence':4, 'target_image_indices':[2],
                    'image_text_mode':'model_bubbles', 'creative_qc':True, 'normalized_qc':True}
        images = [PNG+b'sheet', PNG+b'prior', PNG+b'target']
        with patch.object(client, '_post_json', return_value={
                'id':'fixture', 'choices':[{'message':{'content':'{}'}}], 'usage':{'cost':.001}}) as send:
            client.review('review', json.dumps(evidence), images)
            content = send.call_args.args[1]['messages'][1]['content']
            self.assertIn('character sheet', content[1]['text'])
            self.assertIn('prior scene', content[3]['text'])
            self.assertIn('TARGET scene 4', content[5]['text'])
            for i, part in enumerate(content[2::2]):
                self.assertEqual(base64.b64decode(part['image_url']['url'].split(',')[1]), images[i])
            with self.assertRaises(OpenRouterError):
                client.review('review', json.dumps(dict(evidence, target_image_indices=[0])), images)
            send.assert_called_once()

    def test_live_panel_uses_gpt_image_2_with_reference_image(self):
        self.assertEqual(IMAGE_MODEL, "openai/gpt-image-2")
        encoded_image = base64.b64encode(PNG).decode("ascii")
        response = {
            "data": [{"b64_json": encoded_image, "media_type": "image/png"}],
            "usage": {"cost": 0.01},
        }
        client = OpenRouterClient(api_key="test-only", live=True)

        with tempfile.TemporaryDirectory() as temp_dir:
            reference = Path(temp_dir) / "reference.png"
            reference.write_bytes(PNG)
            with patch.object(client, "_post_json", return_value=response) as post_json:
                result = client.generate_panel("A scene for Mây", reference)

        post_json.assert_called_once()
        url, payload = post_json.call_args.args
        self.assertEqual(url, "https://openrouter.ai/api/v1/images")
        self.assertEqual(payload["model"], "openai/gpt-image-2")
        self.assertEqual(payload["aspect_ratio"], "2:3")
        self.assertEqual(payload["quality"], "low")
        self.assertEqual(payload["output_format"], "png")
        self.assertEqual(payload['response_format'], 'b64_json')
        self.assertEqual(payload["provider"]["only"], ["openai"])
        self.assertEqual(payload["input_references"][0]["image_url"]["url"],
                         f"data:image/png;base64,{encoded_image}")
        self.assertEqual(result.content, PNG)
        self.assertEqual(result.media_type, "image/png")

    def test_image_generation_id_is_preserved_from_response_header(self):
        response = MagicMock()
        response.read.return_value = json.dumps({'data': [{'b64_json': base64.b64encode(PNG).decode(),
                                                           'media_type': 'image/png'}],
                                                 'usage': {'cost': .01}}).encode()
        response.headers = {'X-Generation-Id': 'test-header-generation-id'}
        client = OpenRouterClient(api_key='test-only', live=True)
        with tempfile.TemporaryDirectory() as directory:
            reference = Path(directory) / 'reference.png'
            reference.write_bytes(PNG)
            with patch('urllib.request.urlopen') as urlopen:
                urlopen.return_value.__enter__.return_value = response
                result = client.generate_panel('test', reference)
        self.assertEqual(result.request_id, 'test-header-generation-id')
        self.assertEqual(result.usage['cost'], .01)
        urlopen.assert_called_once()

    def test_silent_panel_evidence_excludes_other_scenes(self):
        client = OpenRouterClient(api_key='test-only', live=True)
        silent = dict(sequence=2, dialogue=[], narration=None, in_scene_text=None)
        details = dict(stage='panel', sequence=2, creative_qc=True, normalized_qc=True,
                       story={'panels':[{'sequence':1,'dialogue':['Ba cũng no rồi.']},silent]},
                       image_text_mode='model_bubbles', target_image_indices=[2])
        with patch.object(client, '_post_json', return_value={
                'id':'fixture', 'choices':[{'message':{'content':'{}'}}], 'usage':{'cost':.001}}) as send:
            client.review('inspect', json.dumps(details), [PNG]*3)
        evidence = json.loads(send.call_args.args[1]['messages'][1]['content'][0]['text'])
        self.assertEqual(evidence['scene'], silent)
        self.assertEqual(evidence['text_mode'], 'silent')
        self.assertNotIn('story', evidence)

    def test_qc_uses_gemini_route_and_never_falls_back(self):
        client = OpenRouterClient(api_key='test-only', live=True)
        with patch.object(client, '_post_json', return_value={
                'id': 'test-qc', 'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}],
                'usage': {'cost': .001}}) as send:
            client.review('independent rubric', json.dumps({'stage': 'panel', 'sequence': 1,
                          'image_text_mode': 'model_bubbles'}), [PNG])
        payload = send.call_args.args[1]
        self.assertEqual(payload['model'], 'google/gemini-2.5-flash-lite')
        self.assertEqual(payload['provider']['only'], ['google-ai-studio'])
        self.assertEqual(payload['provider']['data_collection'], 'deny')
        self.assertEqual(payload['max_tokens'], 2500)
        self.assertNotIn('max_completion_tokens', payload)
        self.assertFalse(payload['provider']['allow_fallbacks'])
        self.assertTrue(payload['provider']['require_parameters'])
        self.assertEqual(payload['response_format']['type'], 'json_schema')
        schema = payload['response_format']['json_schema']
        self.assertTrue(schema['strict'])
        self.assertFalse(schema['schema']['additionalProperties'])
        self.assertIn('transcriptions', schema['schema']['required'])


if __name__ == "__main__":
    unittest.main()
