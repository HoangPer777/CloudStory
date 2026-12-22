"""Immutable narrative records and exact, parameterized cosine retrieval."""
import math
import unicodedata
from uuid import uuid4

from psycopg.types.json import Jsonb

from cloudstory.evaluation.novelty import FIELDS
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, digest
from cloudstory.providers.embeddings import DIMENSIONS, MODEL, RECIPE, profile_text, vectors_from_response


def normalized_content(content):
    if (not isinstance(content, dict) or set(content) != set(FIELDS)
            or any(not isinstance(v, str) or not v.strip() or len(v) > 400 for v in content.values())):
        raise Conflict('Invalid narrative profile')
    return {k: ' '.join(unicodedata.normalize('NFC', content[k]).split()).casefold() for k in FIELDS}


def vector_literal(vector):
    if (not isinstance(vector, list) or len(vector) != DIMENSIONS
            or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector)):
        raise Conflict('Invalid search vector')
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or not norm:
        raise Conflict('Invalid search vector norm')
    return '[' + ','.join(str(x / norm) for x in vector) + ']'


class VectorMemory:
    def __init__(self, url):
        self.url = url

    def add(self, series, mode, kind, content, local_day, *, campaign_id=None, episode_id=None):
        canonical = normalized_content(content)
        if mode not in ('mock', 'live') or kind not in ('IDEA', 'STORY') or not isinstance(series, str) or not series.strip():
            raise Conflict('Invalid narrative scope')
        origin_sha, source_sha = digest(canonical), digest(content)
        with connect(self.url) as conn:
            if campaign_id:
                scope = conn.execute('SELECT series,mode FROM daily_campaigns WHERE id=%s', (campaign_id,)).fetchone()
                if not scope or scope['series'] != series or scope['mode'] != mode:
                    raise Conflict('Narrative campaign scope mismatch')
            row = conn.execute('''INSERT INTO narrative_records
                (id,series,mode,kind,origin_sha,source_sha,content,campaign_id,episode_id,local_day,state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'CANDIDATE')
                ON CONFLICT(series,mode,kind,origin_sha) DO NOTHING RETURNING *''',
                (uuid4(), series, mode, kind, origin_sha, source_sha, Jsonb(content), campaign_id, episode_id, local_day)).fetchone()
            if not row:
                row = conn.execute('''SELECT * FROM narrative_records
                    WHERE series=%s AND mode=%s AND kind=%s AND origin_sha=%s''',
                    (series, mode, kind, origin_sha)).fetchone()
                return {**row, 'created': False}
            return {**row, 'created': True}

    def attach(self, record_id, call_id, view, role, index):
        if view not in ('topic', 'plot') or role not in ('query', 'document') or type(index) is not int:
            raise Conflict('Invalid embedding identity')
        with connect(self.url) as conn:
            record = conn.execute('SELECT * FROM narrative_records WHERE id=%s FOR UPDATE', (record_id,)).fetchone()
            call = conn.execute('''SELECT p.*,c.state,c.evidence,d.series,d.mode FROM campaign_calls p
                JOIN campaign_current c ON c.call_id=p.id JOIN daily_campaigns d ON d.id=p.campaign_id
                WHERE p.id=%s''', (call_id,)).fetchone()
            if (not record or not call or call['action'] != 'embedding' or call['model'] != MODEL
                    or call['state'] != 'SETTLED' or call['series'] != record['series'] or call['mode'] != record['mode']
                    or digest(record['content']) != record['source_sha']):
                raise Conflict('Settled embedding receipt in matching scope required')
            texts = call['request'].get('texts')
            if (call['request'].get('recipe') != RECIPE or not isinstance(texts, list)
                    or not 0 <= index < len(texts) or texts[index] != profile_text(record['content'], view, role)):
                raise Conflict('Embedding receipt/input/profile mismatch')
            vectors = vectors_from_response(call['evidence']['content'], len(texts))
            conn.execute('''INSERT INTO narrative_vectors
                (record_id,view_name,role,model,recipe,source_sha,embedding,call_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s::vector,%s)
                ON CONFLICT DO NOTHING''', (record_id, view, role, MODEL, RECIPE,
                    record['source_sha'], vector_literal(vectors[index]), call_id))

    def cached(self, record_id, view, role):
        if view not in ('topic', 'plot') or role not in ('query', 'document'):
            raise Conflict('Invalid embedding identity')
        with connect(self.url) as conn:
            return conn.execute('''SELECT v.* FROM narrative_vectors v JOIN narrative_records r ON r.id=v.record_id
                JOIN campaign_current c ON c.call_id=v.call_id WHERE r.id=%s AND v.view_name=%s AND v.role=%s
                AND v.model=%s AND v.recipe=%s AND v.source_sha=r.source_sha AND c.state='SETTLED' ''',
                (record_id, view, role, MODEL, RECIPE)).fetchone()

    def nearest(self, series, mode, view, query_vector, *, exclude_id=None, limit=12):
        if mode not in ('mock', 'live') or view not in ('topic', 'plot') or type(limit) is not int or not 1 <= limit <= 30:
            raise Conflict('Invalid vector search scope')
        literal = vector_literal(query_vector)
        with connect(self.url) as conn:
            return conn.execute('''SELECT r.*,1-(v.embedding <=> %s::vector) AS similarity
                FROM narrative_records r JOIN narrative_vectors v ON v.record_id=r.id
                JOIN campaign_current c ON c.call_id=v.call_id
                WHERE r.series=%s AND r.mode=%s AND v.view_name=%s AND v.role='document'
                AND v.model=%s AND v.recipe=%s AND v.source_sha=r.source_sha AND c.state='SETTLED'
                AND (%s::uuid IS NULL OR r.id<>%s::uuid)
                ORDER BY v.embedding <=> %s::vector,r.id LIMIT %s''',
                (literal, series, mode, view, MODEL, RECIPE, exclude_id, exclude_id, literal, limit)).fetchall()
