"""Exact pgvector behavior with synthetic vectors, not a Vietnamese model benchmark."""
import json
import unittest
from uuid import uuid4

from psycopg.errors import DataException, InsufficientPrivilege

from cloudstory.config import Settings
from cloudstory.evaluation.novelty import FIELDS
from cloudstory.persistence.campaigns import Campaigns
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, digest
from cloudstory.persistence.vectors import VectorMemory
from cloudstory.providers.embeddings import DIMENSIONS, MODEL, RECIPE, profile_text
from cloudstory.providers.openrouter import ProviderResult
from test_daily_campaign import fixture_campaign, require_daily_test_settings


class VectorMemoryTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings.load()
        require_daily_test_settings(self.settings)
        self.campaign = fixture_campaign(self.settings)
        self.ledger = Campaigns(self.settings.database_url)
        self.memory = VectorMemory(self.settings.database_url)
        self.content = {k: 'Mây muốn ngắm mưa ' + k for k in FIELDS}
        self.account = 'fixture-vector-' + uuid4().hex

    def record(self, content=None, *, series=None, mode='mock', kind='IDEA'):
        return self.memory.add(series or self.campaign['series'], mode, kind, content or self.content,
            self.campaign['starts_on'], campaign_id=self.campaign['id'] if not series and mode == 'mock' else None)

    def embed(self, records, *, roles=('document',), settle=True):
        specs = [(r, view, role) for r in records for view in ('topic','plot') for role in roles]
        texts = [profile_text(r['content'], view, role) for r, view, role in specs]
        attempt = self.ledger.claim_call(self.campaign['id'], uuid4().hex, 'embedding', digest(texts),
                                         {'texts': texts, 'recipe': RECIPE}, self.account)
        raw = json.dumps({'model': MODEL, 'data': [
            {'index': i, 'embedding': [1, i % 2] + [0] * (DIMENSIONS - 2)} for i in range(len(texts))]})
        if settle:
            self.ledger.record_result(attempt['id'], attempt['fence'], ProviderResult(raw, None, 0, 'fixture', 'stop'))
        return attempt, specs

    def attach(self, attempt, specs):
        for index, (record, view, role) in enumerate(specs):
            self.memory.attach(record['id'], attempt['id'], view, role, index)

    def test_records_and_vectors_persist_immutable_and_cache_is_role_scoped(self):
        record = self.record()
        self.assertTrue(record['created'])
        self.assertFalse(self.record()['created'])
        changed_case = {k: v.upper() for k, v in self.content.items()}
        self.assertFalse(self.record(changed_case)['created'])
        attempt, specs = self.embed([record], roles=('document','query'))
        self.attach(attempt, specs)
        self.attach(attempt, specs)
        restarted = VectorMemory(self.settings.database_url)
        for view in ('topic','plot'):
            for role in ('document','query'):
                cached = restarted.cached(record['id'], view, role)
                self.assertEqual((cached['model'], cached['recipe'], cached['source_sha']), (MODEL, RECIPE, record['source_sha']))
        with connect(self.settings.database_url) as conn:
            self.assertEqual(conn.execute('SELECT count(*) AS n FROM narrative_vectors WHERE record_id=%s',
                                         (record['id'],)).fetchone()['n'], 4)
        with self.assertRaises(InsufficientPrivilege), connect(self.settings.database_url) as conn:
            conn.execute("UPDATE narrative_records SET content='{}' WHERE id=%s", (record['id'],))
        with self.assertRaises(InsufficientPrivilege), connect(self.settings.database_url) as conn:
            conn.execute('DELETE FROM narrative_vectors WHERE record_id=%s', (record['id'],))

    def test_exact_cosine_search_filters_series_mode_role_and_view(self):
        first = self.record()
        second = self.record({**self.content, 'payoff': 'Một kết thúc khác'})
        attempt, specs = self.embed([first, second], roles=('document','query'))
        self.attach(attempt, specs)
        results = self.memory.nearest(self.campaign['series'], 'mock', 'topic', [1] + [0] * 4095)
        self.assertEqual({r['id'] for r in results}, {first['id'], second['id']})
        self.assertTrue(all(abs(r['similarity'] - 1) < 1e-6 for r in results))
        self.assertEqual(len(self.memory.nearest(self.campaign['series'], 'mock', 'topic',
                         [1] + [0] * 4095, exclude_id=first['id'])), 1)
        self.assertEqual(self.memory.nearest(self.campaign['series'], 'live', 'topic', [1] + [0] * 4095), [])
        self.assertEqual(self.memory.nearest('unrelated-series', 'mock', 'topic', [1] + [0] * 4095), [])

    def test_unsettled_receipt_cannot_be_used_or_silently_reembedded(self):
        record = self.record()
        attempt, specs = self.embed([record], settle=False)
        with self.assertRaises(Conflict):
            self.attach(attempt, specs)
        self.assertIsNone(self.memory.cached(record['id'], 'topic', 'document'))

    def test_profile_and_series_must_match_paid_embedding_input(self):
        record = self.record()
        attempt, specs = self.embed([record])
        other = self.record({**self.content, 'wish': 'Mong muốn khác'})
        with self.assertRaises(Conflict):
            self.memory.attach(other['id'], attempt['id'], 'topic', 'document', 0)
        other_series = self.record(series='other-' + uuid4().hex)
        with self.assertRaises(Conflict):
            self.memory.attach(other_series['id'], attempt['id'], 'topic', 'document', 0)
        with self.assertRaises(Conflict):
            self.memory.attach(record['id'], attempt['id'], 'topic', 'query', 0)

    def test_postgres_itself_rejects_wrong_dimensions_and_nonfinite_values(self):
        for literal in ('[1,2]', '[' + ','.join(['NaN'] * 4096) + ']', '[' + ','.join(['Infinity'] * 4096) + ']'):
            with self.subTest(value=literal[:20]), self.assertRaises(DataException), connect(self.settings.database_url) as conn:
                conn.execute('SELECT %s::vector(4096)', (literal,))

    def test_thirty_distinct_profiles_are_stored_with_full_document_vectors(self):
        records = [self.record({**self.content, 'title': 'Ý tưởng ' + str(i), 'payoff': 'Kết thúc ' + str(i)}) for i in range(30)]
        for offset in range(0, 30, 5):
            attempt, specs = self.embed(records[offset:offset+5])
            self.attach(attempt, specs)
        with connect(self.settings.database_url) as conn:
            counts = conn.execute('''SELECT count(DISTINCT r.id) AS profiles,count(*) AS vectors,
                min(vector_dims(v.embedding)) AS dimensions FROM narrative_records r
                JOIN narrative_vectors v ON v.record_id=r.id WHERE r.series=%s AND r.mode='mock' ''',
                (self.campaign['series'],)).fetchone()
        self.assertEqual(counts, {'profiles': 30, 'vectors': 60, 'dimensions': 4096})
