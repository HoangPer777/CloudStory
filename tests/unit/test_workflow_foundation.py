import os
import unittest
from unittest.mock import patch
from cloudstory.config import Settings
from cloudstory.persistence.repository import Repository, digest
from cloudstory.workflows.activities import mock_story
from cloudstory.story.contracts import StoryDraft


class FoundationUnitTests(unittest.TestCase):
    def test_missing_configuration_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                Settings.load()

    def test_mock_story_validated_and_not_canon(self):
        story = StoryDraft.from_dict(mock_story('Fixture chủ đề'))
        self.assertEqual(len(story.panels), 5)
        self.assertEqual(story.status, 'DRAFT_UNAPPROVED')

    def test_content_hash_stable_and_revision_sensitive(self):
        self.assertEqual(digest({'a': 1, 'b': 2}), digest({'b': 2, 'a': 1}))
        self.assertNotEqual(digest({'revision': 1}), digest({'revision': 2}))

    def test_unavailable_database_has_no_provider_side_effect(self):
        with patch('cloudstory.persistence.repository.connect', side_effect=ConnectionError), patch(
                'cloudstory.providers.openrouter.OpenRouterClient.generate_panel') as call:
            with self.assertRaises(ConnectionError):
                Repository('unused').step('unused')
            call.assert_not_called()
