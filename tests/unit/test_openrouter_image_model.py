import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudstory.providers.openrouter import IMAGE_MODEL, OpenRouterClient


PNG = b"\x89PNG\r\n\x1a\nfixture"


class OpenRouterImageModelTests(unittest.TestCase):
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
        self.assertEqual(payload["provider"]["only"], ["openai"])
        self.assertEqual(payload["input_references"][0]["image_url"]["url"],
                         f"data:image/png;base64,{encoded_image}")
        self.assertEqual(result.content, PNG)
        self.assertEqual(result.media_type, "image/png")


if __name__ == "__main__":
    unittest.main()
