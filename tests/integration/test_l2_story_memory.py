import unittest
from unittest.mock import patch
from uuid import uuid4

from psycopg.types.json import Jsonb
from test_generation_workflow import require_mock_test_settings

from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, Repository, digest
from cloudstory.story.memory import freeze, motif_matches, snapshot, writing_memory


class StoryMemoryTests(unittest.TestCase):
    def test_v22_writer_caps_owner_facts_and_merges_recent_patterns_by_time(self):
        facts = [{'id': i, 'actor': 'owner', 'payload': {'fact': i}} for i in range(44)]
        facts.append({'id': 100, 'actor': 'assistant', 'payload': {'fact': 'unconfirmed'}})
        recent = [{'id': i, 'payload': {'title': f'Tập {i}', 'scenes': ['Not a fact']}} for i in range(16)]
        view = writing_memory({'facts': facts, 'history_confirmed': False,
                               'published': recent[::2], 'draft_warnings': recent[1::2]})
        self.assertEqual(view['facts_confirmed_by_owner'], [{'fact': i} for i in range(43, 3, -1)])
        self.assertEqual(view['avoid_repeating_only'], [{'title': f'Tập {i}'} for i in range(15, 3, -1)])
        self.assertFalse(view['history_confirmed'])

    def test_v22_freezes_only_this_series_and_owner_facts_before_the_first_call(self):
        from cloudstory.story.story_writer import writer_request

        settings = Settings.load()
        require_mock_test_settings(settings)
        repo = Repository(settings.database_url)
        series = 'may-test-' + uuid4().hex
        spec = {'theme': 'Mây ' + uuid4().hex, 'mode': 'mock', 'approval_mode': 'auto_until_final',
                'pipeline': '2.2', 'creative_mode': 'AUTO', 'auto_repair': True, 'panel_references': True,
                'writer_vision': True, 'confirm_paid': False, 'data_consent': False, 'accept_soft_overrun': False,
                'budget_mode': 'stop-between-calls', 'stop_usd': '0.5'}

        def record(conn, key, kind, payload, *, actor='owner', scope=series):
            conn.execute('INSERT INTO l2_memory(series,item_key,kind,payload,source,actor) VALUES (%s,%s,%s,%s,%s,%s)',
                         (scope, key, kind, Jsonb(payload), 'test', actor))

        with connect(repo.url) as c:
            record(c, 'true', 'FACT', {'prop': 'Đài của mẹ'})
            record(c, 'foreign', 'FACT', {'prop': 'FOREIGN_SERIES'}, scope=uuid4().hex)
            record(c, 'guess', 'FACT', {'prop': 'UNCONFIRMED_FACT'}, actor='assistant')
            record(c, 'published', 'PUBLISHED', {'title': 'Thử so sánh', 'prop': 'Ngoài hiên'})
            for i in range(13):
                record(c, f'draft:{i}', 'DRAFT', {'title': f'Nháp {i}', 'scenes': ['UNAPPROVED_ACTION']},
                       actor='policy:mock-reader')
            expected = snapshot(c, series)
        key = uuid4().hex
        with patch('cloudstory.persistence.repository.SERIES', series):
            eid = repo.create_auto_run(key, spec, settings.canon_root)
            frozen = repo.context(eid)
            view = frozen['snapshot']['series_memory']
            self.assertEqual(view, writing_memory(expected))
            self.assertEqual(frozen['snapshot']['memory_sha256'], digest(expected))
            self.assertEqual(frozen['snapshot']['history'], [])
            self.assertEqual(view['facts_confirmed_by_owner'], [{'prop': 'Đài của mẹ'}])
            self.assertEqual(view['avoid_repeating_only'], [{'title': f'Nháp {i}'} for i in range(12, 0, -1)])
            system, prompt = writer_request(frozen, spec['theme'])
            self.assertIn('STORY_APPROVED', system)
            self.assertIn('ILLUSTRATED', system)
            for marker in ('FOREIGN_SERIES', 'UNCONFIRMED_FACT', 'UNAPPROVED_ACTION'):
                self.assertNotIn(marker, prompt)
            with connect(repo.url) as c:
                record(c, 'true', 'REVOKED', {})
                record(c, 'changed', 'FACT', {'prop': 'Dữ kiện mới'})
                self.assertNotEqual(writing_memory(snapshot(c, series)), view)
            self.assertEqual(repo.create_auto_run(key, spec, settings.canon_root), eid)
            repo.prepare_auto_grant(eid, 'a' * 64, mock=True)
            self.assertEqual(repo.context(eid), frozen)
            self.assertEqual(repo.auto_run(eid)['policy']['context_sha256'], frozen['sha256'])
            repo.cancel_auto_run(eid, 'Fixture completed')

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
