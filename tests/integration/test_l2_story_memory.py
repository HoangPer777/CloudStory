import unittest
from uuid import uuid4

from psycopg.types.json import Jsonb

from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.story.memory import freeze, motif_matches, snapshot
from test_generation_workflow import require_mock_test_settings


class StoryMemoryTests(unittest.TestCase):
    def test_motif_only_matches_published_complete_triples(self):
        candidate = {'hook': 'Câu hỏi', 'prop': 'Bút', 'payoff': 'Bức vẽ'}
        draft = {'item_key': 'draft', 'payload': candidate}
        memory = {'published': [{'item_key': 'episode', 'payload': dict(candidate, prop='BÚT')}],
                  'draft_warnings': [draft]}
        self.assertEqual(motif_matches(memory, candidate), ['episode'])
        self.assertEqual(motif_matches(memory, dict(candidate, payoff='Kết khác')), [])
        with self.assertRaises(Conflict):
            motif_matches(memory, dict(candidate, prop=''))

    def test_freeze_is_immutable_and_series_scoped(self):
        settings = Settings.load()
        require_mock_test_settings(settings)
        series = uuid4().hex
        eid = Repository(settings.database_url).create(series, series)['id']
        with connect(settings.database_url) as c:
            def record(key, kind, provider):
                c.execute('INSERT INTO l2_memory(series,item_key,kind,payload,source,actor) VALUES (%s,%s,%s,%s,%s,%s)',
                          (series, key, kind, Jsonb({'provider': provider}), 'fixture', 'editor'))

            self.assertFalse(snapshot(c, series)['history_confirmed'])
            record('fact:1', 'FACT', 'a')
            record('draft:1', 'DRAFT', 'b')
            record('episode:1', 'PUBLISHED', 'a')
            record('episode:2', 'PUBLISHED', 'b')
            record('history', 'HISTORY_CONFIRMED', 'editor')
            saved = freeze(c, eid, 1, series, 'policy')
            self.assertTrue(saved['history_confirmed'])
            self.assertEqual([f['item_key'] for f in saved['facts']], ['fact:1'])
            self.assertEqual(len(saved['published']), 2)
            self.assertEqual(len(saved['draft_warnings']), 1)
            self.assertFalse(snapshot(c, uuid4().hex)['published'])
            record('fact:1', 'REVOKED', 'editor')
            self.assertEqual(snapshot(c, series)['facts'], [])
            self.assertEqual(freeze(c, eid, 1, series, 'policy'), saved)
            with self.assertRaises(Conflict):
                freeze(c, eid, 1, series, 'other-policy')
