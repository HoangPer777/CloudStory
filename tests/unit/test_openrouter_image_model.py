import base64
import io
import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from cloudstory.providers.openrouter import IMAGE_MODEL, OpenRouterClient, OpenRouterError
from PIL import Image


PNG = b"\x89PNG\r\n\x1a\nfixture"


class OpenRouterImageModelTests(unittest.TestCase):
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
        parts = payload['messages'][1]['content'][1:]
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
                client.review('rubric', json.dumps({'stage': 'final'}), [out.getvalue()])
        send.assert_not_called()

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

    def test_qc_uses_google_route_and_never_falls_back(self):
        client = OpenRouterClient(api_key='test-only', live=True)
        with patch.object(client, '_post_json', return_value={
                'id': 'test-qc', 'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}],
                'usage': {'cost': .001}}) as send:
            client.review('independent rubric', json.dumps({'stage': 'panel', 'sequence': 1,
                          'image_text_mode': 'model_bubbles'}), [PNG])
        payload = send.call_args.args[1]
        self.assertEqual(payload['model'], 'google/gemini-2.5-flash-lite')
        self.assertEqual(payload['provider']['only'], ['google-ai-studio'])
        self.assertFalse(payload['provider']['allow_fallbacks'])
        self.assertTrue(payload['provider']['require_parameters'])
        self.assertEqual(payload['response_format']['type'], 'json_schema')
        schema = payload['response_format']['json_schema']
        self.assertTrue(schema['strict'])
        self.assertFalse(schema['schema']['additionalProperties'])
        self.assertIn('transcriptions', schema['schema']['required'])


if __name__ == "__main__":
    unittest.main()
