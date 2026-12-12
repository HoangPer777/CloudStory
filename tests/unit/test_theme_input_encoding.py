import os
import unittest
import unicodedata
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from pydantic import ValidationError
from cloudstory.api import CreateEpisode, GenerateStory, app
import cloudstory.api as api_module


CORRUPTED_THEME = 'M?y ??t m?t chi?c gh? nh? cho n?ng gh? ch?i'
VALID_THEME = 'Mây tìm thấy một chiếc ô bị bỏ quên sau cơn mưa'


class ThemeInputEncodingTests(unittest.TestCase):
    def test_both_theme_models_reject_replacement_question_marks(self):
        for model in (CreateEpisode, GenerateStory):
            with self.subTest(model=model.__name__), self.assertRaisesRegex(
                ValidationError, 'lỗi mã hóa'
            ):
                model(theme=CORRUPTED_THEME)

    def test_both_theme_models_reject_unicode_replacement_character(self):
        for model in (CreateEpisode, GenerateStory):
            with self.subTest(model=model.__name__), self.assertRaisesRegex(
                ValidationError, 'lỗi mã hóa'
            ):
                model(theme='Mây tìm thấy \ufffd chiếc ô')

    def test_valid_vietnamese_is_preserved_and_decomposed_text_is_normalized(self):
        for model in (CreateEpisode, GenerateStory):
            with self.subTest(model=model.__name__):
                self.assertEqual(model(theme=VALID_THEME).theme, VALID_THEME)
                decomposed = unicodedata.normalize('NFD', VALID_THEME)
                self.assertEqual(model(theme=decomposed).theme, VALID_THEME)

    def test_corrupt_theme_is_rejected_before_either_endpoint_writes(self):
        auth = ('owner', api_module.settings.review_token)
        with patch.object(api_module.repo, 'create') as create, patch.object(
            api_module.repo, 'create_generation_story'
        ) as create_story, TestClient(app) as client:
            legacy = client.post(
                '/episodes', auth=auth, headers={'Idempotency-Key': 'bad-theme-legacy'},
                json={'theme': CORRUPTED_THEME, 'mode': 'live'},
            )
            generation = client.post(
                '/api/v1/stories/generate', auth=auth,
                headers={'Idempotency-Key': 'bad-theme-generation'},
                json={'theme': CORRUPTED_THEME, 'mode': 'live'},
            )

        self.assertEqual(legacy.status_code, 422)
        self.assertEqual(generation.status_code, 422)
        self.assertIn('UTF-8', legacy.text)
        self.assertIn('UTF-8', generation.text)
        create.assert_not_called()
        create_story.assert_not_called()

    def test_question_mark_at_sentence_end_is_allowed(self):
        self.assertEqual(GenerateStory(theme='Mây có nên mời nắng ngồi?').theme,
                         'Mây có nên mời nắng ngồi?')


if __name__ == '__main__':
    unittest.main()
