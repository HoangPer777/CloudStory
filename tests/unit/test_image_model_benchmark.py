from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudstory.evaluation.image_candidates import BASELINE_MODEL, CANDIDATE_MODELS
from cloudstory.providers.openrouter import OpenRouterClient, OpenRouterError
from cloudstory.evaluation.image_benchmark import client_from_dotenv


class ImageModelBenchmarkTests(unittest.TestCase):
    def test_dotenv_overrides_environment_without_mutating_it(self):
        import os
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            path.write_text('export OPENROUTER_API_KEY="file-test-key" # comment\n', encoding="utf-8")
            with patch.dict(os.environ, {"OPENROUTER_API_KEY": "wrong-env-key"}):
                with patch("cloudstory.evaluation.image_benchmark.OpenRouterClient") as factory:
                    client_from_dotenv(path)
                    factory.assert_called_once_with(api_key="file-test-key", live=True)
                self.assertEqual(os.environ["OPENROUTER_API_KEY"], "wrong-env-key")

    def test_missing_or_empty_dotenv_key_never_falls_back(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            for content in (None, "OTHER=value\n", "OPENROUTER_API_KEY=\n"):
                if content is not None:
                    path.write_text(content, encoding="utf-8")
                with patch("cloudstory.evaluation.image_benchmark.OpenRouterClient") as factory:
                    with self.assertRaises(OpenRouterError):
                        client_from_dotenv(path)
                    factory.assert_not_called()

    def test_ten_models_counting_existing_baseline(self):
        self.assertEqual(BASELINE_MODEL, "openai/gpt-image-1-mini")
        self.assertEqual(len(CANDIDATE_MODELS), 9)
        self.assertEqual(len(set((BASELINE_MODEL, *CANDIDATE_MODELS))), 10)

    def test_explicit_image_model_is_routed_without_fallback(self):
        image = b"\x89PNG\r\n\x1a\nfixture"
        response = {"data": [{"b64_json": base64.b64encode(image).decode(), "media_type": "image/png"}],
                    "usage": {"cost": 0.03}, "id": "request-1"}
        with tempfile.TemporaryDirectory() as temp:
            ref = Path(temp) / "reference.png"
            ref.write_bytes(b"\x89PNG\r\n\x1a\nref")
            client = OpenRouterClient(api_key="test", live=True)
            with patch.object(client, "_post_json", return_value=response) as post:
                result = client.generate_panel_with_model("google/gemini-3-pro-image", "same prompt", ref)
        self.assertEqual(result.content, image)
        payload = post.call_args.args[1]
        self.assertEqual(payload["model"], "google/gemini-3-pro-image")
        self.assertEqual(payload["prompt"], "same prompt")
        self.assertEqual(payload["aspect_ratio"], "2:3")
        self.assertEqual(payload["n"], 1)
        self.assertEqual(payload["provider"]["only"], ["google"])
        self.assertFalse(payload["provider"]["allow_fallbacks"])
        self.assertTrue(payload["input_references"])


if __name__ == "__main__":
    unittest.main()
