import hashlib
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

    def test_live_worker_derives_account_from_key_alone(self):
        from cloudstory.config import Settings
        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-secret-key",
            "CLOUDSTORY_DATABASE_URL": "postgresql://test",
            "CLOUDSTORY_REVIEW_TOKEN": "x" * 32,
        }, clear=True):
            client = OpenRouterClient(live=True)
            self.assertEqual(client.account_fingerprint, Settings.load().openrouter_key_fingerprint)
            self.assertEqual(client.account_fingerprint, hashlib.sha256(b"unit-secret-key").hexdigest())

    def test_rotated_key_cannot_use_old_grant(self):
        old = OpenRouterClient(api_key="old-unit-key", live=True)
        new = OpenRouterClient(api_key="new-unit-key", live=True)
        with self.assertRaises(OpenRouterError) as caught:
            new.verify_fingerprint(old.account_fingerprint)
        self.assertEqual(caught.exception.config_code, "AUTO_KEY_FINGERPRINT_MISMATCH")

    def test_boundary_verification_cannot_be_bypassed_by_unsetting_worker_flag(self):
        with patch.dict(os.environ, {}, clear=True):
            client = OpenRouterClient(api_key='boundary-test-key', live=True)
        with self.assertRaises(OpenRouterError):
            client.verify_fingerprint('0' * 64)
        client.verify_fingerprint(hashlib.sha256(b'boundary-test-key').hexdigest())


if __name__ == "__main__":
    unittest.main()
