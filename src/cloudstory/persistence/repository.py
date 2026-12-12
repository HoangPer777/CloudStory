"""Transactional mock ledger. No external side effects occur inside transactions."""
import hashlib
import json
import uuid
import re
import unicodedata
from pathlib import Path
from difflib import SequenceMatcher
from psycopg.types.json import Jsonb
from cloudstory.persistence.database import connect


class Conflict(ValueError):
    pass


def digest(content):
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


class Repository:
    def __init__(self, url):
        self.url = url

    def create(self, key, theme, mode='mock', canon_root='/app/canon'):
        if mode != 'mock':
            return self.create_pipeline(key, theme, mode, canon_root)
        eid = str(uuid.uuid4())
        with connect(self.url) as c:
            row = c.execute('INSERT INTO episodes(id,idempotency_key,theme,workflow_id) VALUES (%s,%s,%s,%s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING *',
                            (eid, key, theme, 'episode-' + eid)).fetchone()
            if row:
                c.execute('INSERT INTO workflow_starts(episode_id) VALUES (%s)', (eid,))
            else:
                row = c.execute('SELECT * FROM episodes WHERE idempotency_key=%s', (key,)).fetchone()
                if row['theme'] != theme:
                    raise Conflict('Idempotency key already belongs to another theme')
            return row

    def list(self):
        with connect(self.url) as c:
            return c.execute('SELECT * FROM episodes ORDER BY created_at DESC LIMIT 100').fetchall()

    def get(self, eid):
        with connect(self.url) as c:
            row = c.execute('SELECT * FROM episodes WHERE id=%s', (eid,)).fetchone()
            if row is None:
                raise KeyError(eid)
            row['artifacts'] = c.execute('SELECT * FROM artifacts WHERE episode_id=%s ORDER BY kind', (eid,)).fetchall()
            row['approvals'] = c.execute('SELECT * FROM approvals WHERE episode_id=%s', (eid,)).fetchall()
            row['operations'] = c.execute('SELECT name,outcome,provider,cost_usd,cost_unknown,request_id,reservation_usd,error_status FROM operations WHERE episode_id=%s ORDER BY name', (eid,)).fetchall()
            row['panel_batch'] = c.execute(
                "SELECT id,workflow_id,status,error FROM generation_requests WHERE episode_id=%s AND kind='panel_batch'",
                (eid,),
            ).fetchone()
            return row

    def approve(self, eid, kind, revision, sha):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            expected = {'story': 'AWAITING_STORY_APPROVAL', 'reference': 'AWAITING_STORY_APPROVAL',
                        'anchor': 'AWAITING_ANCHOR_APPROVAL', 'final': 'AWAITING_FINAL_APPROVAL'}
            if kind not in expected or ep['status'] != expected[kind] or ep['revision'] != revision:
                raise Conflict('Approval is stale or the episode is at another gate')
            a = c.execute('SELECT sha256 FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s',
                          (eid, kind, revision)).fetchone()
            if not a or a['sha256'] != sha:
                raise Conflict('Artifact hash mismatch')
            c.execute('INSERT INTO approvals(episode_id,kind,revision,sha256) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                      (eid, kind, revision, sha))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'APPROVED', Jsonb({'kind': kind, 'revision': revision, 'sha256': sha})))
            if kind == 'story':
                c.execute("UPDATE story_history SET stage='STORY_APPROVED',updated_at=now() WHERE episode_id=%s", (eid,))

    def pending(self):
        with connect(self.url) as c:
            return c.execute('SELECT e.id,e.workflow_id FROM episodes e JOIN workflow_starts s ON s.episode_id=e.id WHERE NOT s.delivered LIMIT 100').fetchall()

    def delivered(self, eid):
        with connect(self.url) as c:
            c.execute('UPDATE workflow_starts SET delivered=true WHERE episode_id=%s', (eid,))

    def step(self, eid):
        """One idempotent DB transition. Mock artifacts and charge settle atomically.

        A real provider MUST NOT be inserted here: it needs a write-ahead call
        boundary plus UNKNOWN quarantine. That is outside this foundation.
        """
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            rev = ep['revision']
            def put(kind, content):
                c.execute('INSERT INTO artifacts VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                          (eid, kind, rev, Jsonb(content), digest(content)))
            def mock_operation(name, content):
                op = c.execute('SELECT outcome FROM operations WHERE episode_id=%s AND name=%s', (eid, name)).fetchone()
                if op and op['outcome'] != 'COMPLETED':
                    c.execute("UPDATE operations SET outcome='UNKNOWN' WHERE episode_id=%s AND name=%s", (eid, name))
                    return False
                c.execute("INSERT INTO operations VALUES (%s,%s,'COMPLETED','mock',0) ON CONFLICT DO NOTHING", (eid, name))
                put(name, content)
                return True
            def approved(kind):
                return c.execute('SELECT 1 FROM approvals p JOIN artifacts a USING(episode_id,kind,revision) WHERE p.episode_id=%s AND p.kind=%s AND p.revision=%s AND p.sha256=a.sha256', (eid, kind, rev)).fetchone() is not None
            status = ep['status']
            if status == 'QUEUED':
                from cloudstory.workflows.activities import mock_story
                if mock_operation('story', mock_story(ep['theme'])):
                    put('reference', {'provider': 'mock', 'reference': 'fixture-only-not-an-upload'})
                    status = 'AWAITING_STORY_APPROVAL'
                else:
                    status = 'UNKNOWN'
            elif status == 'AWAITING_STORY_APPROVAL' and approved('story') and approved('reference'):
                if mock_operation('anchor', {'provider': 'mock', 'panel': 1, 'image': None}):
                    status = 'AWAITING_ANCHOR_APPROVAL'
                else:
                    status = 'UNKNOWN'
            elif status == 'AWAITING_ANCHOR_APPROVAL' and approved('anchor'):
                status = 'GENERATING_PANELS'
            elif status == 'GENERATING_PANELS':
                for seq in range(2, 6):
                    name = f'panel_{seq:02d}'
                    if not c.execute('SELECT 1 FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s', (eid, name, rev)).fetchone():
                        if not mock_operation(name, {'provider': 'mock', 'panel': seq, 'image': None}):
                            status = 'UNKNOWN'
                        break
                else:
                    status = 'MOCK_PREVIEW_COMPLETE'
            c.execute('UPDATE episodes SET status=%s WHERE id=%s', (status, eid))
            return status

    def create_pipeline(self, key, theme, mode, canon_root, generation=False):
        if mode not in ('pipeline_mock', 'live'):
            raise Conflict('Unsupported episode mode')
        sources = {}
        known = {'Cot_truyen.md': '4ed1d45e655813f936090a171ff6c83fb1d3614b27c9f392c2ee5679ecec8824',
                 'story_style.md': '92fdd4f0bfa4eef203e7cf84f59fdfde16793c2ed240b3d4763cfc6022ef2e85'}
        for name, expected in known.items():
            raw = (Path(canon_root) / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise Conflict('Canon source changed; approval required')
            sources[name] = {'sha256': expected, 'text': raw.decode('utf-8')}
        canon_hash = digest(sources)
        normalized = theme_key(theme)
        if not normalized:
            raise Conflict('Theme must contain letters or numbers')
        with connect(self.url) as c:
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            previous = c.execute('SELECT * FROM episodes WHERE idempotency_key=%s', (key,)).fetchone()
            if previous:
                if previous['provider'] != mode or previous['theme'] != theme:
                    raise Conflict('Idempotency key already belongs to another request')
                if generation and not c.execute(
                        "SELECT 1 FROM generation_requests WHERE episode_id=%s AND kind='story'", (previous['id'],)).fetchone():
                    raise Conflict('Episode was not created by the generation endpoint')
                return previous
            if c.execute('SELECT 1 FROM theme_reservations WHERE provider=%s AND theme_key=%s', (mode, normalized)).fetchone():
                raise Conflict('Duplicate theme already reserved; choose a new theme')
            if mode == 'live' and c.execute('SELECT 1 FROM live_experiment_slot WHERE id=1').fetchone():
                raise Conflict('The one authorized live experiment slot is already used')
            history = c.execute('SELECT h.* FROM story_history h JOIN episodes e ON e.id=h.episode_id WHERE e.provider=%s ORDER BY h.updated_at DESC LIMIT 100', (mode,)).fetchall()
            warnings = [{'episode_id': str(h['episode_id']), 'title': h['title'], 'stage': h['stage']}
                        for h in history if SequenceMatcher(None, normalized, theme_key(h['theme'])).ratio() >= .65]
            summary = [{'episode_id': str(h['episode_id']), 'title': h['title'], 'theme': h['theme'],
                        'summary': h['summary'], 'stage': h['stage'], 'story_sha256': h['story_sha256']}
                       for h in history]
            snapshot = {'canon_sha256': canon_hash, 'history': summary, 'similarity_warnings': warnings,
                        'external_history': 'UNKNOWN', 'scope': 'may-8-only',
                        'unresolved': ['hairclip-side-coordinate', 'adult-reference', 'reference-rights-production'],
                        'rule': 'History is not approved canon; drafts must not become facts.'}
            c.execute('INSERT INTO canon_versions(sha256,sources,scope) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                      (canon_hash, Jsonb(sources), 'source-snapshot/child-only; conflicts remain unresolved'))
            eid = str(uuid.uuid4())
            row = c.execute('INSERT INTO episodes(id,idempotency_key,theme,workflow_id,provider) VALUES (%s,%s,%s,%s,%s) RETURNING *',
                            (eid, key, theme, 'episode-' + eid, mode)).fetchone()
            c.execute('INSERT INTO episode_context VALUES (%s,%s,%s,%s)', (eid, canon_hash, Jsonb(snapshot), digest(snapshot)))
            c.execute('INSERT INTO theme_reservations VALUES (%s,%s,%s)', (eid, mode, normalized))
            if generation:
                request_id = str(uuid.uuid4())
                c.execute('INSERT INTO generation_requests(id,episode_id,kind,idempotency_key,workflow_id) VALUES (%s,%s,\'story\',%s,%s)',
                          (request_id, eid, key, 'generation-story-' + eid))
            else:
                c.execute('INSERT INTO workflow_starts(episode_id) VALUES (%s)', (eid,))
            if mode == 'live':
                c.execute('INSERT INTO live_experiment_slot VALUES (1,%s)', (eid,))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'CREATED', Jsonb({'mode': mode, 'context_sha256': digest(snapshot)})))
            return row

    def create_generation_story(self, key, theme, canon_root, mode='mock'):
        provider = 'live' if mode == 'live' else 'pipeline_mock'
        return self.create_pipeline(key, theme, provider, canon_root, generation=True)

    def release_live_slot(self, eid, reason):
        reason = reason.strip()
        if not reason:
            raise Conflict('A non-empty abandonment reason is required')
        with connect(self.url) as c:
            # Serialize releases against live episode creation, then lock the episode
            # so a worker cannot start a paid operation while it is being abandoned.
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            episode = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if episode is None:
                raise KeyError(eid)
            if episode['provider'] != 'live':
                raise Conflict('Only the live episode holding the slot can release it')
            # The shared advisory lock serializes this slot with live creation;
            # avoid SELECT FOR UPDATE because it requires UPDATE privilege on the slot table.
            slot = c.execute('SELECT episode_id FROM live_experiment_slot WHERE id=1').fetchone()
            if not slot or str(slot['episode_id']) != str(eid):
                raise Conflict('This episode does not hold the live experiment slot')
            active_operation = c.execute(
                "SELECT name FROM operations WHERE episode_id=%s AND ("
                "outcome='IN_FLIGHT' OR (outcome='UNKNOWN' AND ("
                "cost_unknown=true OR error_status IS NULL OR error_status NOT IN (402,404)"
                "))) LIMIT 1",
                (eid,),
            ).fetchone()
            active_request = c.execute(
                "SELECT id FROM generation_requests WHERE episode_id=%s AND status IN ('PENDING','RUNNING','UNKNOWN') LIMIT 1",
                (eid,),
            ).fetchone()
            if active_operation or active_request:
                raise Conflict('Cannot release a live slot while an operation is in flight or has an unresolved outcome')

            status = episode['status']
            if status != 'COMPLETE':
                status = 'CANCELLED'
                c.execute('UPDATE episodes SET status=%s WHERE id=%s', (status, eid))
            c.execute(
                'INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                (eid, 'LIVE_SLOT_RELEASED', Jsonb({'reason': reason, 'previous_status': episode['status']})),
            )
            released = c.execute(
                'DELETE FROM live_experiment_slot WHERE id=1 AND episode_id=%s RETURNING episode_id', (eid,)
            ).fetchone()
            if not released:
                raise Conflict('Live slot changed before release; no episode data was removed')
            return {'episode_id': str(eid), 'status': status}

    def generation_request(self, request_id):
        with connect(self.url) as c:
            row = c.execute('SELECT * FROM generation_requests WHERE id=%s', (request_id,)).fetchone()
            if row is None:
                raise KeyError(request_id)
            return row

    def story_generation_request(self, eid):
        with connect(self.url) as c:
            row = c.execute("SELECT * FROM generation_requests WHERE episode_id=%s AND kind='story'", (eid,)).fetchone()
            if row is None:
                raise KeyError(eid)
            return row

    def pending_generation_requests(self):
        with connect(self.url) as c:
            return c.execute("SELECT * FROM generation_requests WHERE status='PENDING' AND NOT delivered AND idempotency_key NOT LIKE 'daily:%' AND idempotency_key NOT LIKE 'batch:%' ORDER BY created_at LIMIT 100").fetchall()

    def mark_generation_delivered(self, request_id):
        with connect(self.url) as c:
            c.execute("UPDATE generation_requests SET delivered=true,status='RUNNING' WHERE id=%s AND status='PENDING'", (request_id,))

    def set_generation_status(self, request_id, status, error=None):
        if status not in ('RUNNING', 'COMPLETE', 'UNKNOWN'):
            raise ValueError('Invalid generation request status')
        with connect(self.url) as c:
            c.execute('UPDATE generation_requests SET status=%s,error=%s WHERE id=%s', (status, error, request_id))

    def create_panel_generation(self, eid, sequence, key, include_dialogue=False):
        if type(sequence) is not int or not 1 <= sequence <= 5:
            raise Conflict('Panel sequence must be from 1 through 5')
        if type(include_dialogue) is not bool:
            raise Conflict('Invalid panel text mode')
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            if ep['status'] == 'CANCELLED':
                raise Conflict('Episode was abandoned; live panel generation is disabled')
            if ep['provider'] not in ('pipeline_mock', 'live'):
                raise Conflict('Panel generation endpoint requires a generation episode')
            if not key.startswith('batch:') and c.execute(
                    "SELECT 1 FROM generation_requests WHERE episode_id=%s AND kind='panel_batch' AND status IN ('PENDING','RUNNING')",
                    (eid,)).fetchone():
                raise Conflict('A panel batch is active; wait for it to finish before requesting an individual panel')
            rev = ep['revision']
            kind = 'anchor' if sequence == 1 else f'panel_{sequence:02d}'
            previous_key = c.execute('SELECT * FROM generation_requests WHERE idempotency_key=%s', (key,)).fetchone()
            if previous_key:
                previous_dialogue = str(previous_key['idempotency_key']).startswith('dialogue:')
                if (str(previous_key['episode_id']) != str(eid) or previous_key['kind'] != 'panel' or
                        previous_key['panel_sequence'] != sequence or previous_dialogue != include_dialogue):
                    raise Conflict('Idempotency key already belongs to another generation request')
                return {'existing': False, 'request': previous_key}
            artifact = c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s',
                                 (eid, kind, rev)).fetchone()
            if artifact:
                artifact_dialogue = bool(artifact['content'].get('dialogue_in_image'))
                if artifact_dialogue != include_dialogue:
                    raise Conflict('A panel artifact already exists in the other dialogue mode')
                return {'existing': True, 'artifact': artifact}
            story_artifact = c.execute('SELECT content FROM artifacts WHERE episode_id=%s AND kind=\'story\' AND revision=%s',
                                       (eid, rev)).fetchone()
            if not story_artifact:
                raise Conflict('Generate the story before requesting a panel')
            story_panel = story_artifact['content']['panels'][sequence - 1]
            if include_dialogue and not story_panel.get('dialogue'):
                raise Conflict('This panel has no approved dialogue to render')
            def approved(approval_kind, artifact_kind):
                artifact = c.execute('SELECT sha256 FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s',
                                     (eid, artifact_kind, rev)).fetchone()
                return artifact and c.execute('SELECT 1 FROM approvals WHERE episode_id=%s AND kind=%s AND revision=%s AND sha256=%s',
                                              (eid, approval_kind, rev, artifact['sha256'])).fetchone()
            if not approved('story', 'story') or not approved('reference', 'reference'):
                raise Conflict('Story and reference approval are required before panel generation')
            if sequence > 1:
                if not approved('anchor', 'anchor'):
                    raise Conflict('Anchor approval is required before panel 2-5')
                previous_kind = f'panel_{sequence - 1:02d}' if sequence > 2 else 'anchor'
                if not c.execute('SELECT 1 FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s',
                                 (eid, previous_kind, rev)).fetchone():
                    raise Conflict('Panels must be generated in sequence')
            if ep['status'] in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'CANCELLED'):
                raise Conflict('Episode is blocked; refusing another generation request')
            previous_panel = c.execute("SELECT * FROM generation_requests WHERE episode_id=%s AND kind='panel' AND panel_sequence=%s",
                                       (eid, sequence)).fetchone()
            if previous_panel:
                previous_dialogue = str(previous_panel['idempotency_key']).startswith('dialogue:')
                if previous_dialogue != include_dialogue:
                    raise Conflict('A generation request already exists for this panel in the other dialogue mode')
                return {'existing': False, 'request': previous_panel}
            request_id = str(uuid.uuid4())
            workflow_id = f'generation-panel-{eid}-{sequence:02d}'
            request = c.execute('''INSERT INTO generation_requests
                (id,episode_id,kind,panel_sequence,idempotency_key,workflow_id)
                VALUES (%s,%s,'panel',%s,%s,%s) RETURNING *''',
                (request_id, eid, sequence, key, workflow_id)).fetchone()
            return {'existing': False, 'request': request}

    def create_panel_batch_generation(self, eid, key):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            if ep['provider'] not in ('pipeline_mock', 'live'):
                raise Conflict('Panel batch generation requires a generation episode')
            if ep['status'] in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'CANCELLED', 'COMPLETE', 'MOCK_PREVIEW_COMPLETE'):
                raise Conflict('Episode is blocked or complete; refusing a panel batch')
            if c.execute('SELECT 1 FROM operations WHERE episode_id=%s AND outcome=%s', (eid, 'IN_FLIGHT')).fetchone():
                raise Conflict('An episode operation is still in flight')
            if c.execute('SELECT 1 FROM operations WHERE episode_id=%s AND outcome=%s AND cost_unknown=true',
                          (eid, 'UNKNOWN')).fetchone():
                raise Conflict('An operation has an unknown cost; refusing a panel batch')

            revision = ep['revision']
            def artifact(kind):
                return c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s',
                                 (eid, kind, revision)).fetchone()
            def approved(kind, selected):
                return selected and c.execute(
                    'SELECT 1 FROM approvals WHERE episode_id=%s AND kind=%s AND revision=%s AND sha256=%s',
                    (eid, kind, revision, selected['sha256']),
                ).fetchone()
            story, reference = artifact('story'), artifact('reference')
            if not approved('story', story) or not approved('reference', reference):
                raise Conflict('Story and reference approval are required before starting a panel batch')

            by_key = c.execute('SELECT * FROM generation_requests WHERE idempotency_key=%s', (key,)).fetchone()
            if by_key:
                if str(by_key['episode_id']) != str(eid) or by_key['kind'] != 'panel_batch':
                    raise Conflict('Idempotency key already belongs to another request')
                return {'existing': True, 'request': by_key}
            previous = c.execute(
                "SELECT * FROM generation_requests WHERE episode_id=%s AND kind='panel_batch'", (eid,)
            ).fetchone()
            if previous:
                if previous['status'] == 'COMPLETE':
                    return {'existing': True, 'request': previous}
                raise Conflict('A panel batch already exists for this episode')
            active_panel = c.execute(
                "SELECT id FROM generation_requests WHERE episode_id=%s AND kind='panel' AND status IN ('PENDING','RUNNING','UNKNOWN') LIMIT 1",
                (eid,),
            ).fetchone()
            if active_panel:
                raise Conflict('A panel request is already pending, running, or unresolved')
            if all(artifact(kind) for kind in ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')):
                raise Conflict('All five panel artifacts already exist')

            request_id = str(uuid.uuid4())
            workflow_id = f'panel-batch-{eid}'
            request = c.execute(
                "INSERT INTO generation_requests(id,episode_id,kind,idempotency_key,workflow_id) "
                "VALUES (%s,%s,'panel_batch',%s,%s) RETURNING *",
                (request_id, eid, key, workflow_id),
            ).fetchone()
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'PANEL_BATCH_QUEUED', Jsonb({'request_id': request_id, 'revision': revision})))
            return {'existing': False, 'request': request}

    def panel_batch_next_step(self, batch_id):
        with connect(self.url) as c:
            batch = c.execute(
                "SELECT * FROM generation_requests WHERE id=%s AND kind='panel_batch' FOR UPDATE", (batch_id,)
            ).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            if batch['status'] == 'COMPLETE':
                return {'phase': 'COMPLETE'}
            if batch['status'] == 'UNKNOWN':
                return {'phase': 'STOPPED', 'status': 'UNKNOWN'}

            eid = str(batch['episode_id'])
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)

            def stop(message):
                c.execute("UPDATE generation_requests SET status='UNKNOWN',error=%s WHERE id=%s",
                          (message, batch_id))
                c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                          (eid, 'PANEL_BATCH_STOPPED', Jsonb({'request_id': str(batch_id), 'reason': message})))
                return {'phase': 'STOPPED', 'status': ep['status']}

            if ep['status'] in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'CANCELLED'):
                return stop('Episode is blocked or its operation outcome is unknown')
            if c.execute("SELECT 1 FROM operations WHERE episode_id=%s AND outcome='IN_FLIGHT'", (eid,)).fetchone():
                return {'phase': 'WAIT'}
            if c.execute("SELECT 1 FROM operations WHERE episode_id=%s AND outcome='UNKNOWN' AND cost_unknown=true", (eid,)).fetchone():
                return stop('An operation has an unknown cost')

            revision = ep['revision']
            artifacts = {row['kind']: row for row in c.execute(
                'SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, revision)
            ).fetchall()}
            def approved(kind):
                selected = artifacts.get(kind)
                return bool(selected and c.execute(
                    'SELECT 1 FROM approvals WHERE episode_id=%s AND kind=%s AND revision=%s AND sha256=%s',
                    (eid, kind, revision, selected['sha256']),
                ).fetchone())
            if 'story' not in artifacts or 'reference' not in artifacts or not approved('story') or not approved('reference'):
                return stop('Current story and reference approvals are missing')

            if 'anchor' in artifacts:
                if not approved('anchor'):
                    if ep['status'] != 'AWAITING_ANCHOR_APPROVAL':
                        c.execute("UPDATE episodes SET status='AWAITING_ANCHOR_APPROVAL' WHERE id=%s", (eid,))
                    return {'phase': 'WAIT_FOR_ANCHOR_APPROVAL'}
                first_sequence = 2
            else:
                first_sequence = 1

            sequence = next((n for n in range(first_sequence, 6)
                             if ('anchor' if n == 1 else f'panel_{n:02d}') not in artifacts), None)
            if sequence is None:
                c.execute("UPDATE episodes SET status='REVIEW_READY' WHERE id=%s", (eid,))
                c.execute("UPDATE generation_requests SET status='COMPLETE',error=NULL WHERE id=%s", (batch_id,))
                c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                          (eid, 'PANEL_BATCH_COMPLETE', Jsonb({'request_id': str(batch_id), 'revision': revision})))
                return {'phase': 'COMPLETE'}

            if sequence > 1:
                previous_kind = 'anchor' if sequence == 2 else f'panel_{sequence - 1:02d}'
                if previous_kind not in artifacts:
                    return stop('A prior panel is missing; refusing to skip sequence')
                if not approved('anchor'):
                    return {'phase': 'WAIT_FOR_ANCHOR_APPROVAL'}

            panel_request = c.execute(
                "SELECT * FROM generation_requests WHERE episode_id=%s AND kind='panel' AND panel_sequence=%s FOR UPDATE",
                (eid, sequence),
            ).fetchone()
            if panel_request:
                if panel_request['status'] == 'UNKNOWN':
                    return stop('A panel request has an unknown result')
                if panel_request['status'] == 'COMPLETE':
                    return stop('A panel request completed without its artifact')
            else:
                request_id = str(uuid.uuid4())
                request_key = f'batch:{batch_id}:panel:{sequence}'
                workflow_id = f'batch-panel-{batch_id}-{sequence:02d}'
                panel_request = c.execute(
                    "INSERT INTO generation_requests(id,episode_id,kind,panel_sequence,idempotency_key,workflow_id) "
                    "VALUES (%s,%s,'panel',%s,%s,%s) RETURNING *",
                    (request_id, eid, sequence, request_key, workflow_id),
                ).fetchone()
            return {'phase': 'GENERATE_PANEL', 'request': {
                'id': str(panel_request['id']), 'workflow_id': panel_request['workflow_id'],
                'panel_sequence': sequence,
            }}

    def create_daily_generation(self, day, canon_root):
        episode = self.create_generation_story('daily:' + day, f'Một khoảnh khắc đời thường nhỏ của Mây · {day}', canon_root)
        with connect(self.url) as c:
            request = c.execute("SELECT * FROM generation_requests WHERE episode_id=%s AND kind='story'", (episode['id'],)).fetchone()
            return {'episode_id': str(episode['id']), 'request_id': str(request['id']), 'workflow_id': request['workflow_id']}

    def create_daily_panel_generation(self, day, eid, sequence):
        result = self.create_panel_generation(eid, sequence, f'daily:{day}:panel:{sequence}')
        if result['existing']:
            return {'existing': True, 'episode_id': eid, 'sequence': sequence}
        request = result['request']
        return {'existing': False, 'episode_id': eid, 'request_id': str(request['id']), 'workflow_id': request['workflow_id']}

    def mark_review_ready(self, eid):
        with connect(self.url) as c:
            c.execute('SELECT id FROM episodes WHERE id=%s FOR UPDATE', (eid,))
            kinds = {row['kind'] for row in c.execute(
                'SELECT kind FROM artifacts WHERE episode_id=%s AND revision=(SELECT revision FROM episodes WHERE id=%s)',
                (eid, eid)).fetchall()}
            required = {'story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'}
            if not required.issubset(kinds):
                raise Conflict('All five panels must be present before review-ready')
            c.execute("UPDATE episodes SET status='REVIEW_READY' WHERE id=%s", (eid,))

    def context(self, eid):
        with connect(self.url) as c:
            row = c.execute('SELECT x.*,v.sources FROM episode_context x JOIN canon_versions v ON v.sha256=x.canon_sha256 WHERE episode_id=%s', (eid,)).fetchone()
            if not row or digest(row['snapshot']) != row['sha256'] or digest(row['sources']) != row['canon_sha256']:
                raise Conflict('Context snapshot missing or changed')
            return row

    def pipeline_action(self, eid, requested_action=None):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            if ep['provider'] == 'mock':
                return {'legacy': True}
            status = ep['status']
            artifacts = {a['kind']: a for a in c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, ep['revision'])).fetchall()}
            def approved(kind):
                a = artifacts.get(kind)
                return a and c.execute('SELECT 1 FROM approvals WHERE episode_id=%s AND kind=%s AND revision=%s AND sha256=%s',
                                       (eid, kind, ep['revision'], a['sha256'])).fetchone()
            if status in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'CANCELLED', 'COMPLETE', 'MOCK_PREVIEW_COMPLETE'):
                return {'status': status}
            if status.endswith('_IN_FLIGHT'):
                active = c.execute("SELECT name FROM operations WHERE episode_id=%s AND outcome='IN_FLIGHT'", (eid,)).fetchone()
                if requested_action is not None and active and active['name'] != requested_action:
                    return {'status': status, 'busy': True}
                c.execute("UPDATE operations SET outcome='UNKNOWN',cost_unknown=true WHERE episode_id=%s AND outcome='IN_FLIGHT'", (eid,))
                c.execute("UPDATE episodes SET status='UNKNOWN' WHERE id=%s", (eid,))
                return {'status': 'UNKNOWN'}
            action = None
            if requested_action is not None:
                allowed = requested_action == 'story' or requested_action == 'anchor' or requested_action in {
                    f'panel_{n:02d}' for n in range(2, 6)
                }
                if not allowed or ep['provider'] not in ('pipeline_mock', 'live'):
                    raise Conflict('Unsupported generation action')
                if requested_action == 'story':
                    if status != 'QUEUED':
                        return {'status': status}
                else:
                    if 'story' not in artifacts or 'reference' not in artifacts:
                        raise Conflict('Story and reference artifacts are required before panel generation')
                    if requested_action in artifacts:
                        return {'status': status, 'already_complete': True}
                    busy = c.execute("SELECT 1 FROM operations WHERE episode_id=%s AND outcome='IN_FLIGHT'", (eid,)).fetchone()
                    if busy:
                        return {'status': status, 'busy': True}
                action = requested_action
            elif status == 'QUEUED':
                action = 'story'
            elif status == 'AWAITING_STORY_APPROVAL' and approved('story') and approved('reference'):
                action = 'anchor'
            elif status == 'AWAITING_ANCHOR_APPROVAL' and approved('anchor'):
                action = 'panel_02'
            elif status == 'GENERATING_PANELS':
                action = next((f'panel_{n:02d}' for n in range(2, 6) if f'panel_{n:02d}' not in artifacts), 'render')
            elif status == 'AWAITING_FINAL_APPROVAL' and approved('final'):
                action = 'bundle'
            if not action:
                return {'status': status}
            op = c.execute('SELECT * FROM operations WHERE episode_id=%s AND name=%s', (eid, action)).fetchone()
            if op:
                c.execute("UPDATE episodes SET status='UNKNOWN' WHERE id=%s", (eid,))
                return {'status': 'UNKNOWN'}
            paid = ep['provider'] == 'live' and action not in ('render', 'bundle')
            usage = c.execute('SELECT COALESCE(sum(cost_usd+reservation_usd),0) AS amount, bool_or(cost_unknown) AS unknown FROM operations WHERE episode_id=%s', (eid,)).fetchone()
            if paid and (usage['unknown'] or usage['amount'] >= ep['budget_usd']):
                c.execute("UPDATE episodes SET status='BLOCKED_COST' WHERE id=%s", (eid,))
                return {'status': 'BLOCKED_COST'}
            reserve = ep['budget_usd'] - usage['amount'] if paid else 0
            c.execute("INSERT INTO operations(episode_id,name,outcome,provider,cost_usd,reservation_usd) VALUES (%s,%s,'IN_FLIGHT',%s,0,%s)", (eid,action,ep['provider'],reserve))
            in_flight_status = 'STORY_IN_FLIGHT' if action == 'story' else action.upper() + '_IN_FLIGHT'
            c.execute('UPDATE episodes SET status=%s WHERE id=%s', (in_flight_status, eid))
            return {'action': action, 'episode': ep, 'artifacts': artifacts}

    def settle(self, eid, action, outputs, cost=0, request_id=None, next_status=None, content_block=False):
        import math
        valid = type(cost) in (float, int) and math.isfinite(cost) and cost >= 0
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep['status'] != action.upper() + '_IN_FLIGHT':
                raise Conflict('Operation quarantined; output preserved, refusing stale settle')
            for kind, content in outputs.items():
                c.execute('INSERT INTO artifacts VALUES (%s,%s,%s,%s,%s)', (eid,kind,ep['revision'],Jsonb(content),digest(content)))
            c.execute("UPDATE operations SET outcome='COMPLETED',cost_usd=%s,cost_unknown=%s,reservation_usd=0,request_id=%s WHERE episode_id=%s AND name=%s AND outcome='IN_FLIGHT'",
                      (cost if valid else 0, not valid, request_id, eid, action))
            if action == 'story' and 'story' in outputs:
                story = outputs['story']
                prior = c.execute('SELECT h.title,h.summary FROM story_history h JOIN episodes e ON h.episode_id=e.id WHERE e.provider=%s', (ep['provider'],)).fetchall()
                if any(theme_key(h['title']) == theme_key(story['title']) and
                       theme_key(h['summary']) == theme_key(story['summary']) for h in prior):
                    content_block = True
                c.execute('INSERT INTO story_history VALUES (%s,%s,%s,%s,%s,%s,now())',
                          (eid,ep['theme'],story['title'],story['summary'],digest(story),'DRAFT'))
            usage = c.execute('SELECT sum(cost_usd) AS total, bool_or(cost_unknown) AS unknown FROM operations WHERE episode_id=%s', (eid,)).fetchone()
            status = next_status
            if usage['unknown'] or usage['total'] >= ep['budget_usd']:
                status = 'BLOCKED_COST'
            if content_block:
                status = 'BLOCKED_CONTENT'
            c.execute('UPDATE episodes SET status=%s WHERE id=%s', (status,eid))
            if status == 'COMPLETE':
                c.execute("UPDATE story_history SET stage='COMPLETE',updated_at=now() WHERE episode_id=%s", (eid,))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid,'SETTLED',Jsonb({'operation':action,'status':status})))
            return status

    def quarantine(self, eid, action, error_status=None):
        with connect(self.url) as c:
            c.execute('SELECT id FROM episodes WHERE id=%s FOR UPDATE', (eid,))
            c.execute("UPDATE operations SET outcome='UNKNOWN',cost_unknown=true,error_status=%s WHERE episode_id=%s AND name=%s AND outcome='IN_FLIGHT'", (error_status,eid,action))
            c.execute("UPDATE episodes SET status='UNKNOWN' WHERE id=%s", (eid,))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid,'QUARANTINED',Jsonb({'operation':action,'http_status':error_status})))


def theme_key(theme):
    return ' '.join(re.findall(r'\w+', unicodedata.normalize('NFC', theme).casefold(), flags=re.UNICODE))
