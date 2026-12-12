import os
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudstory.providers.openrouter import OpenRouterClient, OpenRouterError


class OpenRouterSecretTests(unittest.TestCase):
    def test_reads_secret_file_when_environment_key_is_unset(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            Path, "read_text", return_value="file-secret\n"
        ) as read_text:
            client = OpenRouterClient()

        self.assertEqual(client._api_key, "file-secret")
        read_text.assert_called_once_with(encoding="utf-8")

    def test_environment_key_takes_precedence_over_secret_file(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "environment-secret"}), patch.object(
            Path, "read_text"
        ) as read_text:
            client = OpenRouterClient()

        self.assertEqual(client._api_key, "environment-secret")
        read_text.assert_not_called()

    def test_missing_secret_file_without_environment_key_fails_safely(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            Path, "read_text", side_effect=FileNotFoundError
        ):
            with self.assertRaisesRegex(OpenRouterError, "not configured"):
                OpenRouterClient()

    def test_secret_file_read_error_does_not_expose_details(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            Path, "read_text", side_effect=PermissionError("sensitive path detail")
        ):
            with self.assertRaisesRegex(OpenRouterError, "Unable to read OpenRouter secret file") as caught:
                OpenRouterClient()

        self.assertNotIn("sensitive path detail", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
