"""Transactional mock ledger. No external side effects occur inside transactions."""
import hashlib
import json
import re
import unicodedata
import uuid
from contextlib import nullcontext
from difflib import SequenceMatcher

from psycopg.types.json import Jsonb

from cloudstory.persistence.database import connect
from cloudstory.story.series_pack import (
    PACK,
    PIPELINE,
    PLAN_VERSION,
    SERIES,
    WRITER_VERSION,
    load_pack,
)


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
            return c.execute("""SELECT e.*,a.policy_version,a.policy->>'pipeline' AS pipeline
                FROM episodes e LEFT JOIN auto_episode_runs a ON a.episode_id=e.id
                ORDER BY e.created_at DESC""").fetchall()

    def get(self, eid):
        with connect(self.url) as c:
            # A worker can commit the reader between these SELECTs. Never mix an
            # in-flight episode header with the next stage, approvals or artifacts.
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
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
            auto = c.execute("""SELECT policy_version,current_stage,cancel_requested,stopped_reason,expires_at,
                                policy->>'pipeline' AS pipeline FROM auto_episode_runs WHERE episode_id=%s""",
                             (eid,)).fetchone()
            if auto:
                if row['provider'] == 'live' and auto['policy_version'] == 'auto-episode/v2':
                    from cloudstory.evaluation.auto_policy import (
                        RECOVERY_TARGET,
                        recovery_budget_proposal,
                    )
                    if (str(eid), row['revision']) == RECOVERY_TARGET:
                        from cloudstory.persistence.control import (
                            accepted_anchor_hold,
                            anchor_404_source,
                        )
                        run = self._checked_auto(c, eid, row)
                        row['recovery_budget_proposal'] = recovery_budget_proposal(eid, row['revision'], run['policy'])
                        row['accepted_anchor_hold'] = accepted_anchor_hold(c, eid, row['revision'])
                        if (row['status'] == 'BLOCKED_CONTENT' and row['accepted_anchor_hold']
                                and row['workflow_id'] == 'auto-anchor-azure-' + str(eid) and not run['cancel_requested']
                                and any(op['name'] == 'anchor_azure_qc' and op['outcome'] == 'COMPLETED'
                                        and not op['cost_unknown'] for op in row['operations'])):
                            row['target_source_sha'] = digest(row['accepted_anchor_hold'])
                        if (row['status'] == 'UNKNOWN' and row['recovery_budget_proposal']
                                and row['workflow_id'] == 'auto-anchor-recovery-' + str(eid)
                                and not run['cancel_requested'] and not row['accepted_anchor_hold']):
                            source = anchor_404_source(c, eid, row['revision'])
                            if source:
                                row['azure_source_sha'] = digest(source)
                if row['status'] == 'UNKNOWN':
                    row['unresolved_qc'] = c.execute("""
                        SELECT i.step, a.amount AS reserved_usd, a.created_at,
                               a.evidence->>'http_status' AS http_status
                        FROM l2_intents i JOIN l2_current a USING(intent_id)
                        WHERE i.episode_id=%s AND i.revision=%s AND right(i.step,3)='_qc'
                          AND a.state='UNKNOWN' ORDER BY a.event_id DESC LIMIT 1
                        """, (eid, row['revision'])).fetchone()
                row.update({'approval_mode': 'auto', 'policy_version': auto['policy_version'],
                            'current_stage': auto['current_stage'], 'auto_run': auto,
                            'download_url': f'/episodes/{eid}/artifacts/bundle' if row['status'] == 'COMPLETE' else None,
                            'cost_unknown': any(op['cost_unknown'] for op in row['operations']),
                            'known_cost_usd': sum(op['cost_usd'] for op in row['operations']),
                            'panels_qc_complete': sum(self.live_qc_passed(row, k) for k in
                                                      ('anchor','panel_02','panel_03','panel_04','panel_05')),
                             'bundle_sha256': next((a['content']['blob']['sha256'] for a in row['artifacts'] if a['kind'] == 'bundle'), None)})
                if auto['pipeline'] == PIPELINE:
                    ready = row['status'] in ('AWAITING_FINAL_APPROVAL', 'BUNDLE_IN_FLIGHT', 'COMPLETE')
                    row.update(pipeline=PIPELINE, approval_mode='auto_until_final', reader_ready=ready, reader_url=(
                        f'/api/v2/episodes/{eid}/reader.pdf' if ready else None))
            return row

    @staticmethod
    def _manual_only(c, eid):
        if c.execute('SELECT 1 FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone():
            raise Conflict('Auto-run owns this episode; use run status/cancel, not manual mutations')

    def approve(self, eid, kind, revision, sha):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            self._manual_only(c, eid)
            expected = {'story': 'AWAITING_STORY_APPROVAL', 'reference': 'AWAITING_STORY_APPROVAL',
                        'anchor': 'AWAITING_ANCHOR_APPROVAL', 'final': 'AWAITING_FINAL_APPROVAL'}
            if kind not in expected or ep['status'] != expected[kind] or ep['revision'] != revision:
                raise Conflict('Approval is stale or the episode is at another gate')
            if ep['provider'] == 'live' and kind in ('story', 'anchor', 'final'):
                target = c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s AND kind=%s',
                                   (eid, revision, kind)).fetchone()
                qc = c.execute('SELECT content FROM artifacts WHERE episode_id=%s AND revision=%s AND kind=%s',
                               (eid, revision, kind + '_qc')).fetchone()
                if (not target or not qc or not qc['content'].get('passed')
                        or qc['content'].get('target_sha256') != target['sha256']):
                    raise Conflict('Matching live QC is required before owner approval')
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
            return c.execute("SELECT e.id,e.workflow_id,(a.episode_id IS NOT NULL) AS auto_run FROM episodes e JOIN workflow_starts s ON s.episode_id=e.id LEFT JOIN auto_episode_runs a ON a.episode_id=e.id WHERE NOT s.delivered AND e.status != 'CANCELLED' LIMIT 100").fetchall()

    def reserve_episode_dispatch(self, eid, expected_workflow_id=None):
        """Durable reservation before Temporal; a lost start acknowledgement is not a release."""
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep or ep['status'] in ('CANCELLED', 'COMPLETE', 'MOCK_PREVIEW_COMPLETE'):
                return False
            if expected_workflow_id is not None and ep['workflow_id'] != expected_workflow_id:
                return False
            start = c.execute('SELECT delivered FROM workflow_starts WHERE episode_id=%s', (eid,)).fetchone()
            if not start or start['delivered']:
                return False
            if not c.execute("SELECT 1 FROM episode_events WHERE episode_id=%s AND event='DISPATCH_RESERVED'", (eid,)).fetchone():
                c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                          (eid, 'DISPATCH_RESERVED', Jsonb({'workflow_id': ep['workflow_id']})))
            return True

    def delivered(self, eid, expected_workflow_id=None):
        with connect(self.url) as c:
            c.execute('''UPDATE workflow_starts SET delivered=true WHERE episode_id=%s
                         AND (%s::text IS NULL OR EXISTS (SELECT 1 FROM episodes e
                         WHERE e.id=episode_id AND e.workflow_id=%s))''',
                      (eid, expected_workflow_id, expected_workflow_id))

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

    def create_pipeline(self, key, theme, mode, canon_root, generation=False, auto_request=None,
                        *, creative_mode=None, writer_vision=False, panel_references=False):
        if mode not in ('pipeline_mock', 'live'):
            raise Conflict('Unsupported episode mode')
        from cloudstory.story.context_builder import creative_scope, load_sources
        v2_run = auto_request is not None and auto_request.get('approval_mode') == 'auto_until_final'
        directed = v2_run and auto_request.get('pipeline') == PIPELINE
        needs_slot = mode == 'live'
        if directed:
            from cloudstory.evaluation.auto_policy import CANARY_SERIES, independent_live, live_run_key, validate_request
            validate_request(auto_request)
            needs_slot = needs_slot and not independent_live(auto_request)
            if (mode == 'live') != (auto_request['mode'] == 'live'):
                raise Conflict('V2.2 request and provider do not match')
            if mode == 'live' and (generation or key != 'autorun:' + live_run_key(auto_request)
                                   or theme != auto_request['theme']):
                raise Conflict('V2.2 Live requires the original idempotency key')
        if v2_run:
            creative_mode = auto_request['creative_mode']
            writer_vision = auto_request['writer_vision']
            panel_references = auto_request['panel_references']
        elif creative_mode is not None and (auto_request is not None or not generation):
            raise Conflict('Creative stories require manual approval and a generation request')
        if (writer_vision or panel_references) and not creative_mode:
            raise Conflict('Writer reference requires creative mode')
        try:
            sources = load_sources(canon_root)
            scope = creative_scope(creative_mode) if creative_mode is not None else None
            if directed:
                sources['series'] = load_pack(canon_root)
                if mode == 'live' and sources['series']['assets']:
                    raise Conflict('This canary is authorized for the master only')
        except OSError as exc:
            raise Conflict('Required canon or series pack is unavailable') from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        canon_hash = digest(sources)
        normalized = theme_key(theme)
        if v2_run and theme == 'Tự chọn một câu chuyện mới cho Mây':
            normalized += digest(key)
        if not normalized:
            raise Conflict('Theme must contain letters or numbers')
        with connect(self.url) as c:
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            previous = c.execute('SELECT * FROM episodes WHERE idempotency_key=%s', (key,)).fetchone()
            if previous:
                run = c.execute('SELECT request_sha256 FROM auto_episode_runs WHERE episode_id=%s', (previous['id'],)).fetchone()
                if (run and v2_run and auto_request.get('auto_repair') is False
                        and run['request_sha256'] == digest({k:v for k,v in auto_request.items() if k != 'auto_repair'})):
                    return previous  # replay of a pre-2.1 request, never upgrade its grant
                if (bool(run) != (auto_request is not None)
                        or (run and run['request_sha256'] != digest(auto_request))):
                    raise Conflict('Idempotency key belongs to another run contract')
                if previous['provider'] != mode or previous['theme'] != theme:
                    raise Conflict('Idempotency key already belongs to another request')
                if generation:
                    prior = c.execute('SELECT snapshot FROM episode_context WHERE episode_id=%s',
                                      (previous['id'],)).fetchone()
                    if (not prior or prior['snapshot'].get('timeline_mode') != creative_mode
                            or prior['snapshot'].get('writer_vision', False) != writer_vision
                            or prior['snapshot'].get('panel_references', False) != panel_references):
                        raise Conflict('Idempotency key belongs to a different creative brief')
                if generation and not c.execute(
                        "SELECT 1 FROM generation_requests WHERE episode_id=%s AND kind='story'", (previous['id'],)).fetchone():
                    raise Conflict('Episode was not created by the generation endpoint')
                return previous
            if c.execute('SELECT 1 FROM theme_reservations WHERE provider=%s AND theme_key=%s', (mode, normalized)).fetchone():
                raise Conflict('Duplicate theme already reserved; choose a new theme')
            if needs_slot and c.execute('SELECT 1 FROM live_experiment_slot WHERE id=1').fetchone():
                raise Conflict('Đã có tập giữ suất Live. Hãy kiểm tra tập đó trước khi tạo tập mới.')
            # A shared mock provider is not a shared series. The directed reader has its own
            # frozen history, with the two approved seed statuses in its pinned documents.
            history = [] if directed else c.execute(
                '''SELECT h.* FROM story_history h JOIN episodes e ON e.id=h.episode_id
                   WHERE e.provider=%s ORDER BY h.updated_at DESC LIMIT 100''', (mode,)).fetchall()
            warnings = [{'episode_id': str(h['episode_id']), 'title': h['title'], 'stage': h['stage']}
                        for h in history if SequenceMatcher(None, normalized, theme_key(h['theme'])).ratio() >= .65]
            summary = [{'episode_id': str(h['episode_id']), 'title': h['title'], 'theme': h['theme'],
                        'summary': h['summary'], 'stage': h['stage'], 'story_sha256': h['story_sha256']}
                       for h in history]
            snapshot = {'canon_sha256': canon_hash, 'history': summary, 'similarity_warnings': warnings,
                        'external_history': 'UNKNOWN', 'scope': 'may-8-only',
                        'unresolved': ['hairclip-side-coordinate', 'adult-reference', 'reference-rights-production'],
                        'rule': 'History is not approved canon; drafts must not become facts.'}
            if scope:
                snapshot.update(scope, writer_vision=writer_vision, panel_references=panel_references)
                if not directed:
                    snapshot['unresolved'].extend(['mother-design', 'father-design'])
                if v2_run and not directed and 'auto_repair' in auto_request:
                    from cloudstory.story.creative_prompts import DIRECTOR_VERSION
                    patterns = c.execute("""SELECT a.content->'selection'->'pattern' AS pattern
                        FROM story_history h JOIN episodes e ON h.episode_id=e.id
                        JOIN artifacts a ON a.episode_id=e.id AND a.revision=e.revision AND a.kind='story_lineage'
                        WHERE e.provider=%s AND h.stage IN ('STORY_APPROVED','COMPLETE')
                          AND a.content->'selection'->'pattern' IS NOT NULL
                        ORDER BY h.updated_at DESC LIMIT 12""", (mode,)).fetchall()
                    snapshot.update(writer=DIRECTOR_VERSION, approval='auto_until_final',
                                    patterns=[p['pattern'] for p in patterns])
            c.execute('INSERT INTO canon_versions(sha256,sources,scope) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                      (canon_hash, Jsonb(sources), PACK if directed else 'source-snapshot/child-only; conflicts remain unresolved'))
            eid = str(uuid.uuid4())
            workflow_id = ('auto-episode-' if auto_request is not None else 'episode-') + eid
            row = c.execute('INSERT INTO episodes(id,idempotency_key,theme,workflow_id,provider) VALUES (%s,%s,%s,%s,%s) RETURNING *',
                            (eid, key, theme, workflow_id, mode)).fetchone()
            c.execute('INSERT INTO theme_reservations VALUES (%s,%s,%s)', (eid, mode, normalized))
            if directed:
                from cloudstory.providers.live_budget import POLICY
                from cloudstory.story.memory import freeze, writing_memory
                memory = freeze(c, eid, 1, CANARY_SERIES if mode == 'live' else SERIES, POLICY)
                snapshot.update(writer=WRITER_VERSION, approval='auto_until_final',
                                art_direction=PLAN_VERSION, series_pack=PACK,
                                series_memory=writing_memory(memory), memory_sha256=digest(memory))
            c.execute('INSERT INTO episode_context VALUES (%s,%s,%s,%s)', (eid, canon_hash, Jsonb(snapshot), digest(snapshot)))
            if auto_request is not None:
                from cloudstory.evaluation.auto_policy import policy_snapshot
                from cloudstory.providers.live_budget import POLICY
                from cloudstory.story.memory import freeze
                # Consent/revocation events need their immutable run even before worker grant creation.
                if not directed:
                    freeze(c, eid, 1, 'may-family-auto-v2' if v2_run else 'may-8-auto-trial', POLICY)
                policy = policy_snapshot(auto_request, digest(snapshot), canon_hash)
                c.execute('''INSERT INTO auto_episode_runs(episode_id,revision,request_sha256,request,
                             policy_version,policy,policy_sha256,authorized_by,expires_at)
                             VALUES (%s,1,%s,%s,%s,%s,%s,'owner',clock_timestamp()+interval '1 hour')''',
                          (eid, digest(auto_request), Jsonb(auto_request), policy['version'], Jsonb(policy), digest(policy)))
                c.execute('UPDATE episodes SET budget_usd=%s WHERE id=%s', (auto_request['stop_usd'], eid))
                c.execute("INSERT INTO episode_events(episode_id,event,details) VALUES (%s,'AUTO_RUN_AUTHORIZED',%s)",
                          (eid, Jsonb({'actor': 'owner', 'policy_version': policy['version'], 'policy_sha256': digest(policy)})))
            if generation:
                request_id = str(uuid.uuid4())
                c.execute('INSERT INTO generation_requests(id,episode_id,kind,idempotency_key,workflow_id) VALUES (%s,%s,\'story\',%s,%s)',
                          (request_id, eid, key, 'generation-story-' + eid))
            else:
                c.execute('INSERT INTO workflow_starts(episode_id) VALUES (%s)', (eid,))
            if needs_slot:
                c.execute('INSERT INTO live_experiment_slot VALUES (1,%s)', (eid,))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'CREATED', Jsonb({'mode': mode, 'context_sha256': digest(snapshot)})))
            return row

    def live_activity(self):
        with connect(self.url) as c:
            return c.execute("""SELECT
                count(*) FILTER (WHERE e.status='AWAITING_FINAL_APPROVAL') AS reviewing,
                count(*) FILTER (WHERE e.status NOT IN ('AWAITING_FINAL_APPROVAL','COMPLETE','CANCELLED','UNKNOWN')
                                 AND e.status NOT LIKE 'BLOCKED_%%') AS running
                FROM auto_episode_runs r JOIN episodes e ON e.id=r.episode_id
                WHERE e.provider='live' AND r.policy->>'pipeline'=%s""", (PIPELINE,)).fetchone()

    def create_auto_run(self, key, request, canon_root):
        from cloudstory.evaluation.auto_policy import validate_request
        validate_request(request)
        if not key.strip() or len(key) > 128:
            raise Conflict('Valid auto-run idempotency key required')
        provider = 'live' if request['mode'] == 'live' else 'pipeline_mock'
        row = self.create_pipeline('autorun:' + key, request['theme'], provider, canon_root, auto_request=request)
        return str(row['id'])

    def auto_run(self, eid):
        with connect(self.url) as c:
            return self._auto_authorization(c, eid)

    @staticmethod
    def _auto_authorization(c, eid):
        # Never rewrite the original consent. A recovery has its own owner grant and expiry.
        run = c.execute('SELECT *,expires_at>clock_timestamp() AS unexpired FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()
        if run and run['policy'].get('pipeline') == '2.1':
            grant = c.execute("""SELECT kind,actor,details,(details->>'expires_at')::timestamptz AS expiry,
                           (details->>'expires_at')::timestamptz > clock_timestamp() AS valid
                           FROM l2_events WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE')
                           ORDER BY id DESC LIMIT 1""", (eid, run['revision'])).fetchone()
            details = grant['details'] if grant and grant['kind'] == 'GRANT' else {}
            recovery = details.get('latest_review') or details.get('manual_anchor') or details.get('anchor_recovery')
            if recovery:
                if (grant['actor'] != 'owner' or recovery['policy_sha256'] != run['policy_sha256']
                        or recovery['expires_at'] != grant['details']['expires_at']):
                    raise Conflict('Invalid recovery authorization')
                run.update(expires_at=grant['expiry'], unexpired=grant['valid'])
        return run

    @staticmethod
    def _checked_auto(c, eid, ep):
        from cloudstory.evaluation.auto_policy import V2, VERSION, matches_snapshot
        run = Repository._auto_authorization(c, eid)
        if (not run or ep['revision'] != run['revision'] or run['policy_version'] not in (VERSION, V2)
                or digest(run['policy']) != run['policy_sha256']
                or digest(run['request']) != run['request_sha256']
                or run['policy'].get('request_sha256') != run['request_sha256']):
            raise Conflict('Auto-run policy/revision mismatch')
        policy = run['policy']
        if policy['version'] != run['policy_version'] or not matches_snapshot(run['request'], policy):
            raise Conflict('Auto policy does not match consent')
        if ep['provider'] != ('live' if run['request']['mode'] == 'live' else 'pipeline_mock'):
            raise Conflict('Auto-run provider mismatch')
        if (policy.get('pipeline') == PIPELINE and ep['provider'] == 'live'
                and ep['idempotency_key'] != 'autorun:' + (policy.get('live_run_id') or policy['canary_id'])):
            raise Conflict('Unrecognized Live episode')
        return run

    def auto_guard(self, eid):
        from cloudstory.evaluation.auto_policy import TERMINAL
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            run = self._checked_auto(c, eid, ep)
            if ep['status'] in TERMINAL:
                return ep['status']
            status, reason = None, None
            if run['cancel_requested']:
                status, reason = 'CANCELLED', 'OWNER_CANCELLED'
            elif not run['unexpired'] and not (run['policy'].get('pipeline') == PIPELINE
                    and ep['status'] in ('AWAITING_FINAL_APPROVAL', 'BUNDLE_IN_FLIGHT')):
                status, reason = 'BLOCKED_CONFIG', 'AUTO_GRANT_EXPIRED'
            if status:
                pending = c.execute("SELECT a.state FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND a.state IN ('CLAIMED','UNKNOWN')", (eid,)).fetchall()
                if any(p['state'] == 'CLAIMED' for p in pending):
                    # An accepted call may still settle after cancellation; do not invalidate its fence.
                    return ep['status']
                if pending:
                    status, reason = 'UNKNOWN', 'UNRESOLVED_ATTEMPT_AT_STOP'
                c.execute('UPDATE episodes SET status=%s WHERE id=%s', (status, eid))
                c.execute('UPDATE auto_episode_runs SET current_stage=%s,stopped_reason=%s WHERE episode_id=%s', (status, reason, eid))
                return status
            return ep['status']

    def auto_stage(self, eid, stage):
        with connect(self.url) as c:
            c.execute('SELECT id FROM episodes WHERE id=%s FOR UPDATE', (eid,))
            c.execute('UPDATE auto_episode_runs SET current_stage=%s WHERE episode_id=%s', (stage, eid))

    def finish_auto_step(self, eid, status):
        from cloudstory.evaluation.auto_policy import TERMINAL
        from cloudstory.persistence.control import accepted_anchor_hold
        if status not in TERMINAL:
            return status
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            c.execute('UPDATE auto_episode_runs SET current_stage=%s,stopped_reason=CASE WHEN %s IN (\'COMPLETE\',\'CANCELLED\') THEN stopped_reason ELSE coalesce(stopped_reason,%s) END WHERE episode_id=%s', (status, status, status, eid))
            blocked = (status == ep['status'] == 'BLOCKED_CONTENT' and ep['provider'] == 'live'
                       and run['policy'].get('pipeline') == '2.1')
            if blocked:
                # Each paid operation must match a settled ledger entry, including its cost and request.
                mismatch = c.execute("""WITH paid AS (
                      SELECT * FROM operations WHERE episode_id=%s AND name NOT IN ('render','bundle')
                    ), ledger AS (
                      SELECT i.step,a.state,a.amount,a.evidence FROM l2_intents i
                      LEFT JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.revision=%s
                    )
                    SELECT 1 FROM paid o FULL JOIN ledger a ON a.step=o.name
                    WHERE a.state IS DISTINCT FROM 'SETTLED' OR a.amount IS DISTINCT FROM o.cost_usd
                       OR o.request_id IS NULL OR a.evidence->>'receipt_sha' IS NULL
                       OR a.evidence->>'request_id' IS DISTINCT FROM o.request_id LIMIT 1""",
                    (eid, eid, ep['revision'])).fetchone()
                if mismatch:
                    return status
            if blocked or status == ep['status'] == 'COMPLETE':
                hold = accepted_anchor_hold(c, eid, ep['revision'])
                if self._unresolved_auto(c, eid, hold):
                    if blocked:
                        return status
                    raise Conflict('Cannot finish auto run with unresolved charges')
                released = c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s RETURNING episode_id', (eid,)).fetchone()
                if released:
                    c.execute("INSERT INTO episode_events(episode_id,event,details) VALUES (%s,'AUTO_SLOT_RELEASED',%s)", (eid, Jsonb({'policy_version': run['policy_version'], 'status':status})))
        return status

    @staticmethod
    def _unresolved_auto(c, eid, hold):
        return c.execute("""SELECT 1 FROM l2_current a JOIN l2_intents i USING(intent_id)
            WHERE i.episode_id=%s AND a.state IN ('CLAIMED','UNKNOWN')
            AND a.fence IS DISTINCT FROM %s::uuid""", (eid, hold and hold['fence'])).fetchone() or c.execute(
            """SELECT 1 FROM operations WHERE episode_id=%s AND (outcome<>'COMPLETED' OR cost_unknown OR reservation_usd<>0)
            AND NOT (%s AND name='anchor_recovery_qc')""", (eid, bool(hold))).fetchone()

    def prepare_auto_grant(self, eid, fingerprint, *, mock=False, key_metadata=None):
        from cloudstory.evaluation.auto_policy import live_run_key, REFERENCE_SHA, V2
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        from cloudstory.providers.live_budget import MODE, POLICY
        from cloudstory.providers.openrouter import IMAGE_MODEL, TEXT_MODEL
        from cloudstory.story.memory import freeze
        if not re.fullmatch('[a-f0-9]{64}', fingerprint):
            raise Conflict('Verified worker key fingerprint required')
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            if run['cancel_requested'] or not run['unexpired'] or (mock != (run['request']['mode'] == 'mock')):
                raise Conflict('Auto grant cancelled, expired or wrong route')
            if ep['status'] != 'QUEUED':
                raise Conflict('Auto grant must precede generation')
            old = c.execute("SELECT kind,details FROM l2_events WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1", (eid, run['revision'])).fetchone()
            if old:
                if old['kind'] == 'GRANT' and old['details'].get('auto_policy_sha256') == run['policy_sha256']:
                    return
                raise Conflict('Auto grant cannot replace an existing grant')
            context = c.execute('SELECT sha256,canon_sha256 FROM episode_context WHERE episode_id=%s', (eid,)).fetchone()
            if (context['sha256'] != run['policy']['context_sha256']
                    or context['canon_sha256'] != run['policy']['canon_sha256']):
                raise Conflict('Auto context changed')
            steps = {}
            directed = run['policy'].get('pipeline') == PIPELINE
            if directed and not mock:
                live_run_key(run['policy'])
            for action in ('story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'):
                binding = {'account': fingerprint, 'model': TEXT_MODEL if action == 'story' else IMAGE_MODEL,
                           'route': 'mock' if mock else 'openrouter', 'provider': 'openai',
                           'pack_sha': REFERENCE_SHA, 'policy': POLICY, 'budget_mode': MODE,
                           'context_sha': context['sha256'], 'image_text_mode': 'model_bubbles',
                           'auto_policy_sha256': run['policy_sha256']}
                if directed and not mock and action == 'story':
                    binding.update(model=run['policy']['writer_model'], provider=run['policy']['writer_provider'])
                steps[action] = binding
                steps[action + '_qc'] = {**binding, 'model': MODEL, 'provider': PROVIDER}
            steps['final_qc'] = dict(steps['story_qc'])
            if run['policy'].get('pipeline') in ('2.1', PIPELINE) and run['policy']['auto_repair']:
                steps['story_revision'] = dict(steps['story'])
                steps['story_revision_qc'] = dict(steps['story_qc'])
            if directed:
                from cloudstory.evaluation.auto_policy import CANARY_SERIES
                steps['image_revision'] = dict(steps['anchor'])
                steps['image_revision_qc'] = dict(steps['anchor_qc'])
                if len(steps) != run['policy']['max_ai_calls']:
                    raise Conflict('Unexpected V2.2 route or call allowance')
            rules = {'steps': steps, 'budget_mode': MODE, 'stop_usd': run['request']['stop_usd'],
                     'call_cap': run['request']['stop_usd'], 'month_cap': run['policy']['account_month_stop_usd'],
                     'expires_at': run['expires_at'].isoformat(), 'data_consent': run['request']['data_consent'],
                     'image_text_mode': 'model_bubbles', 'auto_policy_sha256': run['policy_sha256'],
                     'execution_route': 'mock' if mock else 'openrouter', 'key_metadata_at_grant': key_metadata}
            series = 'may-family-auto-v2' if run['policy_version'] == V2 else 'may-8-auto-trial'
            if directed:
                series = SERIES if mock else CANARY_SERIES
            memory = freeze(c, eid, run['revision'], series, POLICY)
            if directed:
                snapshot = c.execute('SELECT snapshot FROM episode_context WHERE episode_id=%s', (eid,)).fetchone()['snapshot']
                if snapshot['memory_sha256'] != digest(memory):
                    raise Conflict('Changed writing memory')
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'GRANT',%s,%s)",
                      (eid, run['revision'], 'policy:' + run['policy_version'], Jsonb(rules)))

    def auto_approve(self, eid, kind, media_root, *, owner_final=None):
        from cloudstory.evaluation.auto_policy import V2, gate_evidence
        from cloudstory.persistence.control import accepted_anchor_hold, money
        from cloudstory.rendering.storage import Storage
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            version = run['policy_version']
            if (owner_final is not None) != (version == V2 and kind == 'final'):
                raise Conflict('V2 final requires explicit owner approval')
            directed = run['policy'].get('pipeline') == PIPELINE
            reader_review = directed and owner_final is not None
            if (run['cancel_requested'] or (not run['unexpired'] and not reader_review)
                    or ep['status'] != {'story':'AWAITING_STORY_APPROVAL', 'reference':'AWAITING_STORY_APPROVAL',
                                        'anchor':'AWAITING_ANCHOR_APPROVAL', 'final':'AWAITING_FINAL_APPROVAL'}.get(kind)):
                raise Conflict('Auto gate is stale, stopped or expired')
            artifacts = {a['kind']: a for a in c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, ep['revision'])).fetchall()}
            hold = accepted_anchor_hold(c, eid, ep['revision'])
            assets = {}
            if directed:
                sources = c.execute('SELECT sources FROM canon_versions WHERE sha256=%s',
                                    (run['policy']['canon_sha256'],)).fetchone()['sources']
                if digest(sources) != run['policy']['canon_sha256']:
                    raise Conflict('Series pack mismatch')
                assets = sources['series']['assets']
            decision = gate_evidence(run['policy'], kind, artifacts, owner_final=owner_final is not None,
                                     accepted_hold=hold, assets=assets)
            if owner_final is not None and owner_final != (ep['revision'], decision['artifact_sha256']):
                raise Conflict('Final revision or hash changed')
            if self._unresolved_auto(c, eid, hold):
                raise Conflict('All auto gate costs must be settled and known')
            ledger = c.execute('SELECT i.intent_id,a.* FROM l2_intents i JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s', (eid, ep['revision'], decision['qc_step'])).fetchone()
            if not ledger or ledger['state'] != 'SETTLED':
                raise Conflict('Settled QC receipt required for auto gate')
            store = Storage(media_root)
            receipt, receipt_sha = store.attempt_receipt(eid, ledger['fence'])
            qc_key = {'story_revision_qc': 'story_qc', 'anchor_azure_qc': 'anchor_recovery_qc',
                      'anchor_target_qc': 'anchor_recovery_qc'}.get(
                decision['qc_step'], decision['qc_step'])
            qc_content = artifacts[qc_key]['content']
            if (receipt_sha != ledger['evidence'].get('receipt_sha') or receipt['intent'] != str(ledger['intent_id'])
                    or receipt['request_id'] != ledger['evidence'].get('request_id')
                    or receipt['blob'] != ledger['evidence'].get('blob') or receipt['blob'] != qc_content['blob']
                    or money(receipt['cost']) != ledger['amount']
                    or json.loads(store.read(eid, qc_content['blob'])) != qc_content['report']):
                raise Conflict('QC receipt/report mismatch')
            if 'blob' in artifacts[kind]['content']:
                store.read(eid, artifacts[kind]['content']['blob'])
            if reader_review:
                from cloudstory.rendering.reader_pdf import read_reader_pdf
                read_reader_pdf(store, eid, artifacts)
                for panel in artifacts['final']['content']['panels']:
                    store.read(eid, panel['rendered'])
            old = c.execute('SELECT * FROM approvals WHERE episode_id=%s AND kind=%s AND revision=%s', (eid, kind, ep['revision'])).fetchone()
            if old:
                if old['source'] != ('manual' if owner_final else 'auto') or old['sha256'] != decision['artifact_sha256']:
                    raise Conflict('Conflicting approval provenance')
                return
            if owner_final:
                c.execute("INSERT INTO approvals(episode_id,kind,revision,sha256) VALUES (%s,'final',%s,%s)",
                          (eid, *owner_final))
                c.execute("INSERT INTO episode_events(episode_id,event,details) VALUES (%s,'APPROVED',%s)",
                          (eid, Jsonb({**decision, 'actor':'owner', 'receipt_sha256':receipt_sha})))
                if reader_review:
                    # The reader workflow has ended. Queue only local export, never renew the grant.
                    c.execute('UPDATE episodes SET workflow_id=%s WHERE id=%s', ('auto-reader-export-' + str(eid), eid))
                    c.execute('UPDATE workflow_starts SET delivered=false WHERE episode_id=%s', (eid,))
                    c.execute("UPDATE auto_episode_runs SET current_stage='BUNDLE' WHERE episode_id=%s", (eid,))
                return
            decision.update({'action': 'AUTO_GATE_APPROVED', 'policy_sha256': run['policy_sha256'],
                             'authorized_by': 'owner', 'receipt_sha256': receipt_sha})
            event = c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'DECISION',%s,%s) RETURNING id", (eid, ep['revision'], 'policy:' + version, Jsonb(decision))).fetchone()
            c.execute("INSERT INTO approvals(episode_id,kind,revision,sha256,source,actor,policy_version,decision_id) VALUES (%s,%s,%s,%s,'auto',%s,%s,%s)", (eid, kind, ep['revision'], decision['artifact_sha256'], 'policy:' + version, version, event['id']))
            if kind == 'story':
                c.execute("UPDATE story_history SET stage='STORY_APPROVED',updated_at=now() WHERE episode_id=%s", (eid,))

    @staticmethod
    def _retirement(c, ep):
        """Bind consent to a stopped workflow and its exact outstanding reservations."""
        from cloudstory.evaluation.auto_policy import V2, independent_live
        eid, rev = ep['id'], ep['revision']
        run = Repository._checked_auto(c, eid, ep)
        if (run['policy_version'] != V2 or ep['provider'] != 'live'
                or ep['status'] not in ('UNKNOWN','BLOCKED_CONTENT','BLOCKED_COST','BLOCKED_CONFIG')
                or run['current_stage'] != ep['status'] or not ep['workflow_id'].startswith('auto-')
                or not ep['workflow_id'].endswith(str(eid))
                or not c.execute('SELECT 1 FROM workflow_starts WHERE episode_id=%s AND delivered', (eid,)).fetchone()
                or (not independent_live(run['policy']) and not c.execute(
                    'SELECT 1 FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (eid,)).fetchone())):
            raise Conflict('Tập không còn giữ lượt chạy hoặc chưa dừng.')
        holds = {}
        for item in c.execute("""SELECT i.step,i.revision,a.intent_id,a.fence,a.amount,a.state
                FROM l2_intents i JOIN l2_current a USING(intent_id)
                WHERE i.episode_id=%s AND a.state IN ('CLAIMED','UNKNOWN')""", (eid,)):
            if item['revision'] != rev or item['state'] != 'UNKNOWN' or item['amount'] <= 0:
                raise Conflict('Lượt xử lý chưa kết thúc.')
            holds[item['step']] = dict(intent=str(item['intent_id']), fence=str(item['fence']),
                                       amount=str(item['amount']))
        pending = {}
        for op in c.execute("""SELECT name,outcome,reservation_usd FROM operations WHERE episode_id=%s
                AND (outcome<>'COMPLETED' OR cost_unknown OR reservation_usd<>0)""", (eid,)):
            if op['outcome'] != 'UNKNOWN':
                raise Conflict('Còn tác vụ đang chạy hoặc chưa đối soát.')
            pending[op['name']] = str(op['reservation_usd'])
        if pending != {k:v['amount'] for k,v in holds.items()} or (ep['status']=='UNKNOWN' and not holds):
            raise Conflict('Khoản tạm giữ không khớp sổ giao dịch.')
        return dict(action='RETIRE_AUTO_RUN', revision=rev, workflow=ep['workflow_id'],
                    status=ep['status'], holds=holds)

    def retirement_offer(self, eid):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            offer = self._retirement(c, ep)
            return dict(sha256=digest(offer), workflow=offer['workflow'], status=offer['status'],
                        revision=offer['revision'], amounts={k:v['amount'] for k,v in offer['holds'].items()})

    @staticmethod
    def _check_missing_history(c, ep, evidence):
        """Require an expired original authorization and a full quiet retention window."""
        eid = ep['id']
        seconds = evidence.get('retention_seconds')
        if (ep['status'] != 'UNKNOWN' or ep['workflow_id'] != f'auto-episode-{eid}'
                or evidence.get('workflow') != ep['workflow_id'] or evidence.get('status') != 'NOT_FOUND'
                or not evidence.get('namespace') or not evidence.get('namespace_id')
                or type(seconds) is not int or seconds <= 0):
            raise Conflict('Invalid missing-workflow evidence')
        # The caller holds both the episode and ledger locks. Even a stale dispatcher
        # or newer effective grant must not convert a missing history into a release.
        quiet = c.execute("""WITH cutoff AS (
                SELECT clock_timestamp() - make_interval(secs => %s) AS t
            )
            SELECT r.episode_id FROM auto_episode_runs r CROSS JOIN cutoff
            WHERE r.episode_id=%s AND NOT r.cancel_requested AND r.expires_at < t
              AND (SELECT count(*) FROM l2_events g WHERE g.episode_id=r.episode_id
                   AND g.kind IN ('GRANT','REVOKE'))=1
              AND EXISTS (SELECT 1 FROM l2_events g WHERE g.episode_id=r.episode_id
                          AND g.revision=r.revision AND g.kind='GRANT'
                          AND g.details->>'auto_policy_sha256'=r.policy_sha256
                          AND (g.details->>'expires_at')::timestamptz=r.expires_at)
              AND EXISTS (SELECT 1 FROM episode_events d WHERE d.episode_id=r.episode_id
                          AND d.event='DISPATCH_RESERVED' AND d.details->>'workflow_id'=%s)
              AND EXISTS (SELECT 1 FROM episode_events q WHERE q.episode_id=r.episode_id
                          AND q.event='QUARANTINED' AND q.created_at < t)
              AND NOT EXISTS (SELECT 1 FROM episode_events e WHERE e.episode_id=r.episode_id AND e.created_at>=t)
              AND NOT EXISTS (SELECT 1 FROM l2_intents i JOIN l2_current a USING(intent_id)
                              WHERE i.episode_id=r.episode_id AND a.created_at>=t)
              AND NOT EXISTS (SELECT 1 FROM generation_requests WHERE episode_id=r.episode_id)
              AND NOT EXISTS (SELECT 1 FROM operations o WHERE o.episode_id=r.episode_id
                              AND o.outcome='UNKNOWN' AND NOT o.cost_unknown)""",
                          (max(86400, seconds), eid, ep['workflow_id'])).fetchone()
        if not quiet:
            raise Conflict('Chưa đủ bằng chứng lượt chạy đã ngừng quá thời gian lưu lịch sử.')

    def retire_auto_run(self, eid, offer_sha, run_id, *, missing_history=None):
        from cloudstory.evaluation.auto_policy import independent_live
        with connect(self.url) as c:
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            c.execute('SELECT pg_advisory_xact_lock(793247)')
            offer = self._retirement(c, ep)
            if digest(offer) != offer_sha:
                raise Conflict('Lượt chạy hoặc khoản giữ đã thay đổi. Hãy tải lại trang.')
            if missing_history is not None and run_id is None:
                self._check_missing_history(c, ep, missing_history)
                offer['missing_history'] = missing_history
            elif run_id and missing_history is None:
                offer['run_id'] = run_id
            else:
                raise Conflict('Missing or conflicting workflow evidence')
            for event, details in (('DECISION',offer), ('REVOKE',{'scope':'auto-run','reason':'OWNER_RETIRED'})):
                c.execute("""INSERT INTO l2_events(episode_id,revision,kind,actor,details)
                             VALUES (%s,%s,%s,'owner',%s)""", (eid,ep['revision'],event,Jsonb(details)))
            c.execute("""UPDATE auto_episode_runs SET current_stage='CANCELLED',cancel_requested=true,
                         stopped_reason='OWNER_RETIRED' WHERE episode_id=%s""", (eid,))
            c.execute("UPDATE episodes SET status='CANCELLED' WHERE id=%s", (eid,))
            released = c.execute('DELETE FROM live_experiment_slot WHERE id=1 AND episode_id=%s RETURNING id',
                                 (eid,)).fetchone()
            if not released and not independent_live(self._auto_authorization(c, eid)['policy']):
                raise Conflict('Quyền chạy đã thay đổi.')
            c.execute("""INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)""",
                      (eid, 'AUTO_SLOT_RELEASED' if released else 'AUTO_RUN_RETIRED',
                       Jsonb({'status':'CANCELLED','reason':'OWNER_RETIRED'})))
            return {'status':'CANCELLED','history_retained':True,'new_url':'/auto-run-v2'}

    def cancel_auto_run(self, eid, reason):
        reason = reason.strip()
        if not reason or len(reason) > 300:
            raise Conflict('Nonblank cancellation reason required')
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            run = self._checked_auto(c, eid, ep)
            if ep['status'] == 'COMPLETE':
                raise Conflict('Completed auto run cannot be cancelled')
            if not run['cancel_requested']:
                c.execute("UPDATE auto_episode_runs SET cancel_requested=true,stopped_reason='OWNER_CANCEL_REQUESTED' WHERE episode_id=%s", (eid,))
                c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'REVOKE','owner',%s)", (eid, ep['revision'], Jsonb({'reason':reason,'scope':'auto-run'})))
        status = self.auto_guard(eid)
        return {'episode_id': str(eid), 'cancel_requested': True, 'status': status}

    def quarantine_auto_run(self, eid):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            if ep['status'] == 'COMPLETE':
                return 'COMPLETE'
            c.execute('SELECT pg_advisory_xact_lock(793247)')
            pending = c.execute("SELECT a.* FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND a.state='CLAIMED'", (eid,)).fetchall()
            for item in pending:
                c.execute("INSERT INTO l2_attempt_events(intent_id,fence,state,amount,evidence) VALUES (%s,%s,'UNKNOWN',%s,%s)", (item['intent_id'], item['fence'], item['amount'], Jsonb({'error_type':'AutoActivityFailed'})))
            c.execute("UPDATE operations SET outcome='UNKNOWN',cost_unknown=true WHERE episode_id=%s AND outcome='IN_FLIGHT'", (eid,))
            c.execute("UPDATE episodes SET status='UNKNOWN' WHERE id=%s", (eid,))
            c.execute("UPDATE auto_episode_runs SET current_stage='UNKNOWN',stopped_reason='AUTO_ACTIVITY_FAILED' WHERE episode_id=%s", (eid,))
            return 'UNKNOWN'

    def create_generation_story(self, key, theme, canon_root, mode='mock', *, creative_mode=None,
                                writer_vision=False, panel_references=False):
        provider = 'live' if mode == 'live' else 'pipeline_mock'
        return self.create_pipeline(key, theme, provider, canon_root, generation=True,
                                    creative_mode=creative_mode, writer_vision=writer_vision,
                                    panel_references=panel_references)

    def release_live_slot(self, eid, reason, *, preflight_run_id=None):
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
            blockers = self._dispatch_or_l2_blockers(c, eid)
            audit = {'reason': reason, 'previous_status': episode['status']}
            if preflight_run_id is not None:
                if (not preflight_run_id or episode['status'] != 'BLOCKED_CONFIG'
                        or episode['workflow_id'] != 'auto-episode-' + str(eid)
                        or blockers != ['EPISODE_WORKFLOW_DISPATCHED']):
                    raise Conflict('Not a dispatched blocked auto preflight')
                clean = c.execute('''SELECT 1 FROM auto_episode_runs a
                    JOIN workflow_starts w USING (episode_id)
                    WHERE a.episode_id=%s AND a.revision=%s AND w.delivered
                    AND a.current_stage='BLOCKED_CONFIG' AND NOT a.cancel_requested
                    AND EXISTS (SELECT 1 FROM episode_events WHERE episode_id=a.episode_id
                        AND event='LIVE_BLOCKED' AND details->>'state'='BLOCKED_CONFIG')
                    AND NOT EXISTS (SELECT 1 FROM operations WHERE episode_id=a.episode_id)
                    AND NOT EXISTS (SELECT 1 FROM generation_requests WHERE episode_id=a.episode_id)
                    AND NOT EXISTS (SELECT 1 FROM l2_intents WHERE episode_id=a.episode_id)
                    AND NOT EXISTS (SELECT 1 FROM l2_events WHERE episode_id=a.episode_id AND kind='GRANT')
                    AND NOT EXISTS (SELECT 1 FROM artifacts WHERE episode_id=a.episode_id)
                    FOR UPDATE OF a''', (eid, episode['revision'])).fetchone()
                if not clean:
                    raise Conflict('Cannot verify clean preflight before release')
                audit['completed_auto_run_id'] = preflight_run_id
                c.execute("UPDATE auto_episode_runs SET current_stage='CANCELLED' WHERE episode_id=%s", (eid,))
            elif blockers:
                raise Conflict('Cannot release a live slot with a dispatched workflow or unresolved L2 attempt')

            status = episode['status']
            if status != 'COMPLETE':
                status = 'CANCELLED'
                c.execute('UPDATE episodes SET status=%s WHERE id=%s', (status, eid))
            c.execute(
                'INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                (eid, 'LIVE_SLOT_RELEASED', Jsonb(audit)),
            )
            released = c.execute(
                'DELETE FROM live_experiment_slot WHERE id=1 AND episode_id=%s RETURNING episode_id', (eid,)
            ).fetchone()
            if not released:
                raise Conflict('Live slot changed before release; no episode data was removed')
            return {'episode_id': str(eid), 'status': status}

    @staticmethod
    def _dispatch_or_l2_blockers(c, eid):
        blockers = []
        if c.execute('''SELECT 1 FROM episodes e WHERE e.id=%s
                        AND e.status NOT IN ('COMPLETE','MOCK_PREVIEW_COMPLETE') AND (
                          EXISTS (SELECT 1 FROM workflow_starts WHERE episode_id=e.id AND delivered)
                          OR EXISTS (SELECT 1 FROM episode_events
                                     WHERE episode_id=e.id AND event='DISPATCH_RESERVED'))''', (eid,)).fetchone():
            blockers.append('EPISODE_WORKFLOW_DISPATCHED')
        if c.execute('''SELECT 1 FROM l2_current a JOIN l2_intents i USING(intent_id)
                        WHERE i.episode_id=%s AND a.state IN ('CLAIMED','UNKNOWN') LIMIT 1''', (eid,)).fetchone():
            blockers.append('L2_ATTEMPT_UNRESOLVED')
        return blockers

    @classmethod
    def _abandon_blockers(cls, c, ep):
        eid = ep['id']
        blockers = cls._dispatch_or_l2_blockers(c, eid)
        if ep['status'] in ('COMPLETE', 'MOCK_PREVIEW_COMPLETE'):
            blockers.append('EPISODE_COMPLETE')
        if ep['status'] == 'UNKNOWN' or ep['status'].endswith('_IN_FLIGHT'):
            blockers.append('EPISODE_UNRESOLVED')
        if c.execute('''SELECT 1 FROM operations WHERE episode_id=%s AND
                        (outcome IN ('IN_FLIGHT','UNKNOWN') OR cost_unknown OR reservation_usd > 0)
                        LIMIT 1''', (eid,)).fetchone():
            blockers.append('OPERATION_UNRESOLVED')
        if c.execute('''SELECT 1 FROM generation_requests WHERE episode_id=%s AND
                        (status IN ('RUNNING','UNKNOWN') OR
                         (delivered AND status NOT IN ('COMPLETE','CANCELLED'))) LIMIT 1''', (eid,)).fetchone():
            blockers.append('REQUEST_DISPATCHED_OR_UNRESOLVED')
        return blockers

    def current_live_slot(self):
        with connect(self.url) as c:
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            ep = c.execute('''SELECT e.* FROM live_experiment_slot s
                              JOIN episodes e ON e.id=s.episode_id WHERE s.id=1''').fetchone()
            if not ep:
                return {'slot': 'empty', 'episode_id': None, 'blockers': [], 'abandon_allowed': False}
            blockers = self._abandon_blockers(c, ep)
            return {'slot': 'occupied', 'episode_id': str(ep['id']), 'revision': ep['revision'],
                    'episode_status': ep['status'], 'blockers': blockers,
                    'abandon_allowed': not blockers}

    def generation_request_status(self, request_id):
        """Explicit response projection: never return stored error, key or request payload."""
        with connect(self.url) as c:
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            row = c.execute('''SELECT r.id,r.episode_id,r.kind,r.panel_sequence,r.status,r.delivered,
                               r.workflow_id,e.revision,e.status AS episode_status
                               FROM generation_requests r JOIN episodes e ON e.id=r.episode_id
                               WHERE r.id=%s''', (request_id,)).fetchone()
            if not row:
                raise KeyError(request_id)
            kind = 'story' if row['kind'] == 'story' else (
                'anchor' if row['panel_sequence'] == 1 else f"panel_{row['panel_sequence']:02d}"
                if row['panel_sequence'] is not None else None)
            artifact = kind and c.execute('''SELECT 1 FROM artifacts WHERE episode_id=%s
                                             AND revision=%s AND kind=%s''',
                                          (row['episode_id'], row['revision'], kind)).fetchone()
            return {**{k: row[k] for k in ('kind', 'panel_sequence', 'status', 'delivered',
                                         'workflow_id', 'revision', 'episode_status')},
                    'request_id': str(row['id']), 'episode_id': str(row['episode_id']),
                    'result_url': f"/episodes/{row['episode_id']}" if row['status'] == 'COMPLETE' else None,
                    'artifact_url': f"/episodes/{row['episode_id']}/artifacts/{kind}"
                                    if artifact and kind != 'story' and row['status'] == 'COMPLETE' else None,
                    'blocked_reason': 'OUTCOME_UNRESOLVED' if row['status'] == 'UNKNOWN' else None}

    def abandon_episode(self, eid, revision, reason):
        reason = reason.strip()
        if not reason or len(reason) > 300:
            raise Conflict('A non-empty abandonment reason of at most 300 characters is required')
        with connect(self.url) as c:
            # Same order as slot allocation/release and dispatcher reservations.
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            if ep['revision'] != revision:
                raise Conflict('Stale revision')
            requests = c.execute('SELECT id FROM generation_requests WHERE episode_id=%s FOR UPDATE', (eid,)).fetchall()
            blockers = self._abandon_blockers(c, ep)
            if blockers:
                raise Conflict('Cannot abandon episode: ' + ', '.join(blockers))
            if ep['status'] != 'CANCELLED':
                c.execute("UPDATE episodes SET status='CANCELLED' WHERE id=%s", (eid,))
                c.execute("""UPDATE generation_requests SET status='CANCELLED',error=NULL
                             WHERE episode_id=%s AND status='PENDING' AND NOT delivered""", (eid,))
                c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                          (eid, 'EPISODE_ABANDONED', Jsonb({'actor': 'owner', 'revision': revision,
                              'reason': reason, 'previous_status': ep['status'],
                              'request_count': len(requests)})))
            # No other episode's slot is touched; no receipt/history/artifact is deleted.
            c.execute('DELETE FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (eid,))
            return {'episode_id': str(eid), 'revision': revision, 'episode_status': 'CANCELLED',
                    'history_retained': True}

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
            return c.execute("""SELECT r.* FROM generation_requests r JOIN episodes e ON e.id=r.episode_id
                                WHERE r.status IN ('PENDING','RUNNING') AND NOT r.delivered
                                AND e.status != 'CANCELLED' AND r.idempotency_key NOT LIKE 'daily:%'
                                AND r.idempotency_key NOT LIKE 'batch:%' ORDER BY r.created_at LIMIT 100""").fetchall()

    def reserve_generation_dispatch(self, request_id):
        """Reserve before start_workflow; RUNNING + undelivered is retryable dispatch, not resend."""
        with connect(self.url) as c:
            request = c.execute('SELECT episode_id FROM generation_requests WHERE id=%s', (request_id,)).fetchone()
            if not request:
                raise KeyError(request_id)
            ep = c.execute('SELECT status FROM episodes WHERE id=%s FOR UPDATE', (request['episode_id'],)).fetchone()
            request = c.execute('SELECT * FROM generation_requests WHERE id=%s FOR UPDATE', (request_id,)).fetchone()
            if (ep['status'] == 'CANCELLED' or request['delivered']
                    or request['status'] not in ('PENDING', 'RUNNING')):
                return False
            c.execute("UPDATE generation_requests SET status='RUNNING' WHERE id=%s", (request_id,))
            return True

    def begin_generation_request(self, request_id):
        """Also fence daily/batch child workflows that bypass the dispatcher."""
        with connect(self.url) as c:
            request = c.execute('SELECT episode_id FROM generation_requests WHERE id=%s', (request_id,)).fetchone()
            if not request:
                raise KeyError(request_id)
            ep = c.execute('SELECT status FROM episodes WHERE id=%s FOR UPDATE', (request['episode_id'],)).fetchone()
            request = c.execute('SELECT * FROM generation_requests WHERE id=%s FOR UPDATE', (request_id,)).fetchone()
            if request['status'] in ('COMPLETE', 'UNKNOWN', 'CANCELLED'):
                return request
            if ep['status'] == 'CANCELLED':
                return {**request, 'status': 'CANCELLED'}
            return c.execute("""UPDATE generation_requests SET status='RUNNING',delivered=true
                                WHERE id=%s RETURNING *""", (request_id,)).fetchone()

    def mark_generation_delivered(self, request_id):
        with connect(self.url) as c:
            c.execute("""UPDATE generation_requests SET delivered=true,
                         status=CASE WHEN status='PENDING' THEN 'RUNNING' ELSE status END
                         WHERE id=%s AND status != 'CANCELLED'""", (request_id,))

    def set_generation_status(self, request_id, status, error=None):
        if status not in ('RUNNING', 'COMPLETE', 'UNKNOWN'):
            raise ValueError('Invalid generation request status')
        with connect(self.url) as c:
            c.execute("""UPDATE generation_requests SET status=%s,error=%s WHERE id=%s
                         AND status NOT IN ('CANCELLED','COMPLETE','UNKNOWN')""", (status, error, request_id))

    def create_panel_generation(self, eid, sequence, key, include_dialogue=False):
        if type(sequence) is not int or not 1 <= sequence <= 5:
            raise Conflict('Panel sequence must be from 1 through 5')
        if type(include_dialogue) is not bool:
            raise Conflict('Invalid panel text mode')
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            self._manual_only(c, eid)
            if ep['status'] == 'CANCELLED':
                raise Conflict('Episode was abandoned; live panel generation is disabled')
            if ep['provider'] not in ('pipeline_mock', 'live'):
                raise Conflict('Panel generation endpoint requires a generation episode')
            if ep['provider'] == 'live':
                rules = self.live_grant(eid, ep['revision'])
                bubbles = bool(rules and rules.get('image_text_mode') == 'model_bubbles')
                if include_dialogue != bubbles:
                    raise Conflict('Image text mode must match the live grant; use generate-with-dialogue for model bubbles')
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
            if (include_dialogue and not story_panel.get('dialogue')
                    and story_artifact['content'].get('schema_version') != 'may-story/v2'):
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
                if ep['provider'] == 'live':
                    qc = c.execute('SELECT content FROM artifacts WHERE episode_id=%s AND kind=%s AND revision=%s',
                                   (eid, previous_kind + '_qc', rev)).fetchone()
                    if not qc or not qc['content'].get('passed'):
                        raise Conflict('Prior live panel QC must pass before requesting the next image')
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
            self._manual_only(c, eid)
            if ep['provider'] not in ('pipeline_mock', 'live'):
                raise Conflict('Panel batch generation requires a generation episode')
            if ep['provider'] == 'live':
                raise Conflict('Live trial requires individual panel endpoints and a QC stop after each image')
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
            identity = c.execute("SELECT episode_id FROM generation_requests WHERE id=%s AND kind='panel_batch'", (batch_id,)).fetchone()
            if identity is None:
                raise KeyError(batch_id)
            # Keep the same episode -> request lock order as abandonment/dispatch.
            eid = str(identity['episode_id'])
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            batch = c.execute(
                "SELECT * FROM generation_requests WHERE id=%s AND kind='panel_batch' FOR UPDATE", (batch_id,)
            ).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            if batch['status'] == 'COMPLETE':
                return {'phase': 'COMPLETE'}
            if batch['status'] == 'CANCELLED' or ep['status'] == 'CANCELLED':
                return {'phase': 'STOPPED', 'status': 'CANCELLED'}
            if batch['status'] == 'UNKNOWN':
                return {'phase': 'STOPPED', 'status': 'UNKNOWN'}
            c.execute("UPDATE generation_requests SET status='RUNNING',delivered=true WHERE id=%s", (batch_id,))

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
                self._queue_creative_mock_render(c, eid)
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

    def daily_gate(self, day, eid, sequence):
        """Advisory readiness only. create_panel_generation rechecks under lock."""
        row = self.get(eid)
        if row['idempotency_key'] != 'daily:' + day or row['provider'] != 'pipeline_mock':
            return 'UNKNOWN'
        if row['status'] in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'CANCELLED', 'REVIEW_READY'):
            return row['status']
        if row['panel_batch'] and row['panel_batch']['status'] in ('PENDING', 'RUNNING'):
            return 'WAIT'
        current = {a['kind']: a['sha256'] for a in row['artifacts'] if a['revision'] == row['revision']}
        approved = {a['kind'] for a in row['approvals'] if a['revision'] == row['revision']
                    and current.get(a['kind']) == a['sha256']}
        required = {'story', 'reference'}
        if sequence > 1:
            required.add('anchor')
        if not required.issubset(current):
            return 'UNKNOWN'
        return 'READY' if required.issubset(approved) else 'WAIT'

    def create_daily_panel_generation(self, day, eid, sequence):
        result = self.create_panel_generation(eid, sequence, f'daily:{day}:panel:{sequence}')
        if result['existing']:
            return {'existing': True, 'episode_id': eid, 'sequence': sequence}
        request = result['request']
        return {'existing': False, 'episode_id': eid, 'request_id': str(request['id']), 'workflow_id': request['workflow_id']}

    @staticmethod
    def _queue_creative_mock_render(c, eid):
        # A generation request has no EpisodeWorkflow until the full set is ready.
        # A batch owns the transition until it completes, so never race its final child.
        c.execute("""INSERT INTO workflow_starts(episode_id)
                     SELECT e.id FROM episodes e JOIN episode_context x ON e.id=x.episode_id
                     WHERE e.id=%s AND e.provider='pipeline_mock' AND e.status='REVIEW_READY'
                       AND x.snapshot->>'scope'='may-family/v2'
                       AND NOT EXISTS (SELECT 1 FROM auto_episode_runs a WHERE a.episode_id=e.id)
                       AND NOT EXISTS (SELECT 1 FROM generation_requests g WHERE g.episode_id=e.id
                                       AND g.kind='panel_batch' AND g.status!='COMPLETE')
                     ON CONFLICT DO NOTHING""", (eid,))

    def mark_review_ready(self, eid):
        with connect(self.url) as c:
            ep = c.execute('SELECT status FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            if ep['status'] not in ('GENERATING_PANELS', 'PANELS_IN_PROGRESS', 'REVIEW_READY'):
                return ep['status']
            kinds = {row['kind'] for row in c.execute(
                'SELECT kind FROM artifacts WHERE episode_id=%s AND revision=(SELECT revision FROM episodes WHERE id=%s)',
                (eid, eid)).fetchall()}
            required = {'story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'}
            if not required.issubset(kinds):
                raise Conflict('All five panels must be present before review-ready')
            provider = c.execute('SELECT provider FROM episodes WHERE id=%s', (eid,)).fetchone()['provider']
            if provider == 'live' and not {kind + '_qc' for kind in required - {'story'}}.issubset(kinds):
                raise Conflict('All five live panel QC reports are required')
            c.execute("UPDATE episodes SET status='REVIEW_READY' WHERE id=%s", (eid,))
            if provider == 'pipeline_mock':
                self._queue_creative_mock_render(c, eid)
            return 'REVIEW_READY'

    def context(self, eid):
        with connect(self.url) as c:
            row = c.execute('SELECT x.*,v.sources FROM episode_context x JOIN canon_versions v ON v.sha256=x.canon_sha256 WHERE episode_id=%s', (eid,)).fetchone()
            if not row or digest(row['snapshot']) != row['sha256'] or digest(row['sources']) != row['canon_sha256']:
                raise Conflict('Context snapshot missing or changed')
            return row

    @staticmethod
    def live_qc_passed(row, target):
        artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
        qc, raw = artifacts.get(target + '_qc'), artifacts.get(target)
        if target == 'anchor' and 'anchor_recovery_qc' in artifacts:
            retry = artifacts['anchor_recovery_qc']
            if not qc or qc['content'].get('passed') is not False or retry['content'].get('source_qc_sha256') != qc['sha256']:
                return False
            qc = retry
        return bool(qc and raw and qc['content'].get('passed') is True
                    and qc['content'].get('target_sha256') == raw['sha256'])

    def create_live_grant(self, eid, revision, stop_usd, expires_at, fingerprint):
        from datetime import datetime, timezone, timedelta
        from cloudstory.providers.live_budget import MODE, POLICY, stop_threshold
        from cloudstory.providers.openrouter import TEXT_MODEL, IMAGE_MODEL
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        from cloudstory.story.memory import freeze
        threshold = stop_threshold(stop_usd, MODE)
        now = datetime.now(timezone.utc)
        if (expires_at.tzinfo is None or not now < expires_at <= now + timedelta(hours=24)
                or len(fingerprint) != 64 or any(ch not in '0123456789abcdef' for ch in fingerprint)):
            raise Conflict('Verified key fingerprint and expiry within 24 hours required')
        with connect(self.url) as c:
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            self._manual_only(c, eid)
            if ep['provider'] != 'live' or ep['revision'] != revision:
                raise Conflict('Live grant requires the exact live episode revision')
            context = c.execute('SELECT sha256 FROM episode_context WHERE episode_id=%s', (eid,)).fetchone()
            pack = '53706314f591042017037e7848d688f58400ae7a67294c06f3d90de0b7354853'
            steps = {}
            for action in ('story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'):
                steps[action] = {'account': fingerprint, 'model': TEXT_MODEL if action == 'story' else IMAGE_MODEL,
                                 'route': 'openrouter', 'provider': 'openai', 'pack_sha': pack,
                                 'policy': POLICY, 'budget_mode': MODE, 'context_sha': context['sha256'],
                                 'image_text_mode': 'model_bubbles'}
                steps[action + '_qc'] = {**steps[action], 'model': MODEL, 'provider': PROVIDER}
            steps['final_qc'] = {**steps['story_qc']}
            rules = {'steps': steps, 'budget_mode': MODE, 'stop_usd': str(threshold), 'image_text_mode': 'model_bubbles',
                     'call_cap': str(threshold), 'month_cap': str(threshold),
                     'expires_at': expires_at.isoformat(), 'data_consent': True}
            old = c.execute("""SELECT kind,details FROM l2_events WHERE episode_id=%s AND revision=%s
                               AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1""", (eid, revision)).fetchone()
            if old:
                if old['kind'] == 'GRANT' and old['details'] == rules:
                    return {'episode_id': str(eid), 'revision': revision, 'budget_mode': MODE, 'stop_usd': str(threshold)}
                raise Conflict('Existing live grant cannot be replaced or expanded in this trial')
            if ep['status'] != 'QUEUED' or c.execute('SELECT 1 FROM operations WHERE episode_id=%s', (eid,)).fetchone():
                raise Conflict('Grant must precede any episode operation')
            freeze(c, eid, revision, 'may-8-live-trial', POLICY)
            c.execute('UPDATE episodes SET budget_usd=%s WHERE id=%s', (threshold, eid))
            c.execute('INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,%s,%s,%s)',
                      (eid, revision, 'GRANT', 'owner', Jsonb(rules)))
            return {'episode_id': str(eid), 'revision': revision, 'budget_mode': MODE, 'stop_usd': str(threshold)}

    def fork_image_dialogue(self, source_id, revision, story_sha, reference_sha, key, media_root, fingerprint):
        """Explicit owner-only image-policy fork. Never mutate or repurchase the approved story."""
        from cloudstory.providers.live_budget import remaining_reservation
        from cloudstory.persistence.control import money as DecimalMoney
        from cloudstory.rendering.storage import Storage
        if not key.strip() or len(key) > 128:
            raise Conflict('Valid idempotency key required')
        with connect(self.url) as c:
            c.execute('SELECT pg_advisory_xact_lock(793246)')
            source = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (source_id,)).fetchone()
            if not source:
                raise KeyError(source_id)
            self._manual_only(c, source_id)
            previous = c.execute('SELECT * FROM episodes WHERE idempotency_key=%s', (key,)).fetchone()
            if previous:
                event = c.execute("SELECT details FROM episode_events WHERE episode_id=%s AND event='IMAGE_DIALOGUE_FORKED'", (previous['id'],)).fetchone()
                if (not event or event['details'].get('source_episode_id') != str(source_id)
                        or event['details'].get('source_revision') != revision
                        or event['details'].get('story_sha256') != story_sha
                        or event['details'].get('reference_sha256') != reference_sha):
                    raise Conflict('Idempotency key belongs to another fork')
                return {'episode_id': str(previous['id']), 'revision': previous['revision'],
                        'status': previous['status'], 'image_text_mode': 'model_bubbles', 'existing': True}
            if source['provider'] != 'live' or source['revision'] != revision or source['status'] != 'BLOCKED_CONTENT':
                raise Conflict('This fork requires the exact content-blocked live revision')
            slot = c.execute('SELECT episode_id FROM live_experiment_slot WHERE id=1').fetchone()
            if not slot or str(slot['episode_id']) != str(source_id):
                raise Conflict('Source episode must hold the live slot')
            rules = self.live_grant(source_id, revision)
            if (not rules or rules.get('image_text_mode') == 'model_bubbles'
                    or rules['steps']['anchor']['account'] != fingerprint):
                raise Conflict('Unexpired original grant/key and legacy raw image required')
            artifacts = {a['kind']: a for a in c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s',
                                                        (source_id, revision)).fetchall()}
            if (not all(k in artifacts for k in ('story', 'reference', 'story_qc', 'story_lineage', 'anchor', 'anchor_qc_invalid'))
                    or 'anchor_qc' in artifacts or artifacts['story']['sha256'] != story_sha
                    or artifacts['reference']['sha256'] != reference_sha
                    or not self.live_qc_passed({'artifacts': list(artifacts.values()), 'revision': revision}, 'story')):
                raise Conflict('Exact approved story/reference and format-invalid raw anchor QC required')
            approvals = c.execute('SELECT * FROM approvals WHERE episode_id=%s AND revision=%s', (source_id, revision)).fetchall()
            if not all(any(a['kind'] == kind and a['sha256'] == artifacts[kind]['sha256'] for a in approvals)
                       for kind in ('story', 'reference')):
                raise Conflict('Source G1/G2 approvals are missing or stale')
            if c.execute("SELECT 1 FROM generation_requests WHERE episode_id=%s AND (status IN ('PENDING','RUNNING') OR (status='UNKNOWN' AND (kind<>'panel' OR panel_sequence<>1)))", (source_id,)).fetchone():
                raise Conflict('Source has active or unrelated unresolved requests')
            operations = c.execute('SELECT * FROM operations WHERE episode_id=%s', (source_id,)).fetchall()
            attempts = c.execute('''SELECT i.step,i.intent_id,a.* FROM l2_current a JOIN l2_intents i USING(intent_id)
                                    WHERE i.episode_id=%s''', (source_id,)).fetchall()
            if (not attempts or any(a['state'] != 'SETTLED' for a in attempts)
                    or any(op['outcome'] != 'COMPLETED' or op['cost_unknown'] or op['reservation_usd'] != 0 for op in operations)
                    or {a['step'] for a in attempts} != {op['name'] for op in operations}):
                raise Conflict('All source calls must have settled, known costs before slot handoff')
            amounts = {a['step']: a['amount'] for a in attempts}
            if any(op['cost_usd'] != amounts[op['name']] for op in operations):
                raise Conflict('Source cost projections do not match ledger')
            store = Storage(media_root)
            for a in attempts:
                receipt, checksum = store.attempt_receipt(source_id, a['fence'])
                if (checksum != a['evidence'].get('receipt_sha') or receipt['request_id'] != a['evidence'].get('request_id')
                        or receipt['intent'] != str(a['intent_id']) or receipt['blob'] != a['evidence'].get('blob')
                        or DecimalMoney(receipt['cost']) != a['amount']):
                    raise Conflict('Source receipt does not match settled ledger')
            # API media is read-only: validate now, materialize identical blobs in the worker before any call.
            base_blobs = [artifacts['reference']['content']['blob'], artifacts['story_lineage']['content']['source'],
                          artifacts['story_qc']['content']['blob']]
            for blob in base_blobs:
                store.read(source_id, blob)
            spent = sum((a['amount'] for a in attempts), DecimalMoney(0))
            remaining = remaining_reservation(spent, rules['stop_usd'])
            eid = str(uuid.uuid4())
            c.execute('''INSERT INTO episodes(id,idempotency_key,theme,workflow_id,provider,status,budget_usd)
                         VALUES (%s,%s,%s,%s,'live','AWAITING_STORY_APPROVAL',%s)''',
                      (eid, key, source['theme'], 'episode-' + eid, remaining))
            c.execute('''INSERT INTO episode_context SELECT %s,canon_sha256,snapshot,sha256
                         FROM episode_context WHERE episode_id=%s''', (eid, source_id))
            c.execute('''INSERT INTO l2_runs SELECT %s,1,series,policy_version,snapshot,snapshot_sha
                         FROM l2_runs WHERE episode_id=%s AND revision=%s''', (eid, source_id, revision))
            for kind in ('story', 'reference', 'story_qc', 'story_lineage'):
                a = artifacts[kind]
                c.execute('INSERT INTO artifacts VALUES (%s,%s,1,%s,%s)', (eid, kind, Jsonb(a['content']), a['sha256']))
            for kind in ('story', 'reference'):
                c.execute('INSERT INTO approvals(episode_id,kind,revision,sha256) VALUES (%s,%s,1,%s)',
                          (eid, kind, artifacts[kind]['sha256']))
            c.execute('''INSERT INTO story_history SELECT %s,theme,title,summary,story_sha256,'STORY_APPROVED',now()
                         FROM story_history WHERE episode_id=%s''', (eid, source_id))
            new_rules = json.loads(json.dumps(rules))
            new_rules.update({'stop_usd': str(remaining), 'call_cap': str(remaining),
                              'source_episode_id': str(source_id), 'source_spent_usd': str(spent),
                              'source_stop_usd': rules['stop_usd'], 'image_text_mode': 'model_bubbles',
                              'base_blobs': base_blobs})
            # Keep account-wide month cap and expiry unchanged; only authorize the images/QC still needed.
            new_rules['steps'] = {step: {**binding, 'image_text_mode': 'model_bubbles'}
                                  for step, binding in rules['steps'].items() if step not in ('story', 'story_qc')}
            c.execute('INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,1,\'GRANT\',\'owner\',%s)',
                      (eid, Jsonb(new_rules)))
            details = {'actor': 'owner', 'source_episode_id': str(source_id), 'source_revision': revision,
                       'story_sha256': story_sha, 'reference_sha256': reference_sha,
                       'source_spent_usd': str(spent), 'remaining_stop_usd': str(remaining),
                       'reason': 'Owner requires model-drawn Vietnamese speech bubbles; no story repurchase'}
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'IMAGE_DIALOGUE_FORKED', Jsonb(details)))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (source_id, 'LIVE_SLOT_HANDED_OFF', Jsonb({'target_episode_id': eid, **details})))
            c.execute('DELETE FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (source_id,))
            c.execute('INSERT INTO live_experiment_slot VALUES (1,%s)', (eid,))
            return {'episode_id': eid, 'revision': 1, 'status': 'AWAITING_STORY_APPROVAL',
                    'image_text_mode': 'model_bubbles', 'remaining_stop_usd': str(remaining), 'existing': False}

    def live_grant(self, eid, revision):
        with connect(self.url) as c:
            row = c.execute("""SELECT kind,details,details->>'expires_at' > '' AS has_expiry,
                              (details->>'expires_at')::timestamptz > clock_timestamp() AS valid
                              FROM l2_events WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE')
                              ORDER BY id DESC LIMIT 1""", (eid, revision)).fetchone()
            return row['details'] if row and row['kind'] == 'GRANT' and row['valid'] else None

    def live_spending(self, eid, *, held_fence=None):
        from cloudstory.persistence.control import chargeable_attempt
        with connect(self.url) as c:
            return c.execute('''SELECT coalesce(sum(a.amount),0) AS spent,
                                 coalesce(bool_or(a.state IN ('UNKNOWN','CLAIMED')
                                                  AND a.fence IS DISTINCT FROM %s::uuid),false) AS unresolved
                                 FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND '''
                             + chargeable_attempt('a'), (held_fence, eid)).fetchone()

    def approve_manual_anchor(self, eid, revision, anchor_sha, qc_sha, source_workflow, run_id, media_root,
                              *, kind='anchor'):
        """Approve one verified image and queue only the remaining work, in one transaction."""
        from cloudstory.evaluation.auto_policy import gate_evidence, REFERENCE_SHA, V2, PANELS, manual_anchor_matches
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        from cloudstory.persistence.control import accepted_anchor_hold, _account_usage, _authorized_month_cap, money
        from cloudstory.rendering.storage import Storage
        final = kind == 'final'
        if not final and kind not in PANELS:
            raise Conflict('Unknown review target')
        index = len(PANELS) if final else PANELS.index(kind)
        action = 'OWNER_APPROVED_ANCHOR' if not index else 'OWNER_REVIEWED_IMAGE'
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            run = self._checked_auto(c, eid, ep)
            if (not run_id or revision != ep['revision'] or ep['provider'] != 'live'
                    or run['policy_version'] != V2 or run['policy'].get('pipeline') != '2.1'):
                raise Conflict('Chỉ duyệt bản hiện tại của Auto Run V2.1 Live.')
            prior = c.execute("""SELECT details FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind='DECISION' AND actor='owner' AND details->>'action'=%s AND details->>'kind'=%s""",
                (eid, revision, action, kind)).fetchone()
            if prior:
                d = prior['details']
                if (d['artifact_sha256'], d['qc_sha256'], d['source_workflow']) != (anchor_sha, qc_sha, source_workflow):
                    raise Conflict('Ảnh hoặc báo cáo không khớp lần duyệt trước.')
                return {'episode_id': eid, 'existing': True}
            if (ep['status'] != 'BLOCKED_CONTENT' or run['current_stage'] != 'BLOCKED_CONTENT'
                    or run['cancel_requested'] or ep['workflow_id'] != source_workflow):
                raise Conflict('Lượt chạy không còn chờ duyệt ảnh đầu.')
            grant = c.execute("""SELECT id,kind,actor,details FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1""", (eid, revision)).fetchone()
            if not grant or grant['kind'] != 'GRANT':
                raise Conflict('Quyền chạy gốc không còn hợp lệ.')
            rules = grant['details']
            if ((not index and rules.get('manual_anchor')) or rules.get('auto_policy_sha256') != run['policy_sha256']
                    or rules.get('execution_route') != 'openrouter' or rules.get('data_consent') is not True
                    or money(rules['stop_usd']) != ep['budget_usd']
                    or ep['budget_usd'] != money(run['policy']['stop_usd'])):
                raise Conflict('Quyền hoặc ngân sách đã thay đổi.')
            hold = accepted_anchor_hold(c, eid, revision)
            cap = _authorized_month_cap(c, eid, run, grant)
            if self._unresolved_auto(c, eid, hold):
                raise Conflict('Còn giao dịch chưa đối soát ngoài khoản đã xác nhận.')
            artifacts = {a['kind']: a for a in c.execute(
                'SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, revision))}
            decision = gate_evidence(run['policy'], kind, artifacts, accepted_hold=hold, owner_anchor=not index,
                                     manual_review=bool(index), owner_final=final)
            step = decision['qc_step']
            if (anchor_sha != decision['artifact_sha256'] or qc_sha != decision['qc_sha256']
                    or step not in rules['steps']):
                raise Conflict('Ảnh hoặc báo cáo đã thay đổi. Vui lòng tải lại trang.')
            approvals = c.execute("""SELECT * FROM approvals
                                    WHERE episode_id=%s AND revision=%s""", (eid, revision)).fetchall()
            base = [a for a in approvals if a['kind'] in ('story','reference')]
            if (len(base) != 2 or any(a['kind'] not in ('story','reference',*PANELS[:index]) for a in approvals)
                    or any(a['source'] != 'auto' or a['policy_version'] != V2 or
                           a['sha256'] != artifacts[a['kind']]['sha256'] for a in base)):
                raise Conflict('Thiếu phê duyệt kịch bản hoặc ảnh tham chiếu.')
            current = dict(ep, policy_version=V2, approvals=approvals, artifacts=list(artifacts.values()))
            for previous in PANELS[:index]:
                if previous == 'anchor' and not any(a['kind'] == previous and
                        a['sha256'] == artifacts[previous]['sha256'] for a in approvals):
                    raise Conflict('Missing anchor approval')
                if not (self.live_qc_passed(current, previous) or manual_anchor_matches(current, rules, previous)):
                    raise Conflict('Missing prior panel review')
            store = Storage(media_root)
            ref = artifacts['reference']['content']['blob']
            if ref['sha256'] != REFERENCE_SHA:
                raise Conflict('Ảnh tham chiếu đã thay đổi.')
            store.read(eid, ref)
            qc_key = 'anchor_recovery_qc' if not index and 'anchor_recovery_qc' in artifacts else kind + '_qc'
            qc = artifacts[qc_key]['content']
            if rules['steps'][step]['model'] != qc['model']:
                raise Conflict('Unexpected review model')
            if final:
                manifest = artifacts['render_manifest']
                if (digest(manifest['content']) != manifest['sha256'] or
                        manifest['content']['story_sha256'] != artifacts['story']['sha256'] or
                        len(manifest['content']['panels']) != 5 or
                        {k:v for k,v in artifacts['final']['content'].items() if k != 'usage'} != manifest['content']):
                    raise Conflict('Final render changed')
                for n, frame in enumerate(manifest['content']['panels'],1):
                    if (frame['sequence'] != n or frame['raw'] != artifacts[PANELS[n-1]]['content']['blob']
                            or frame['rendered'] != artifacts[f'render_{n:02d}']['content']['blob']):
                        raise Conflict('Unexpected final frame')
                    store.read(eid, frame['rendered'])
            ledger = c.execute("""SELECT i.step,i.input_sha,a.* FROM l2_intents i JOIN l2_current a USING(intent_id)
                                  WHERE i.episode_id=%s AND i.revision=%s""", (eid, revision)).fetchall()
            ops = {o['name']:o for o in c.execute("SELECT * FROM operations WHERE episode_id=%s AND name<>'render'", (eid,))}
            required = {'anchor',step,'story','story_qc','anchor_qc'}
            for panel in PANELS[1:index+1]:
                required.update((panel,panel+'_qc'))
            if (set(ops) != {a['step'] for a in ledger} or not required <= set(ops)
                    or any(name.startswith(('panel_','final_')) and name not in required for name in ops)):
                raise Conflict('Lịch sử tạo ảnh không khớp.')
            for item in ledger:
                if hold and str(item['fence']) == hold['fence'] and item['step'] == 'anchor_recovery_qc':
                    continue
                op = ops[item['step']]
                receipt, sha = store.attempt_receipt(eid, item['fence'])
                if (item['state'] != 'SETTLED' or item['evidence']['receipt_sha'] != sha
                        or receipt['input_sha'] != item['input_sha'] or receipt['revision'] != revision
                        or receipt['intent'] != str(item['intent_id']) or receipt['blob'] != item['evidence']['blob']
                        or receipt['request_id'] != item['evidence']['request_id'] or op['request_id'] != receipt['request_id']
                        or money(receipt['cost']) != item['amount'] or op['cost_usd'] != item['amount']):
                    raise Conflict('Không xác minh được biên nhận cũ.')
                if item['step'] in PANELS:
                    image = artifacts[item['step']]
                    if receipt['blob'] != image['content']['blob'] or digest(image['content']) != image['sha256']:
                        raise Conflict('Ảnh gốc đã thay đổi.')
                    store.read(eid, receipt['blob'])
                if item['step'] == step:
                    if receipt['blob'] != qc['blob'] or json.loads(store.read(eid, qc['blob'])) != qc['report']:
                        raise Conflict('Báo cáo QC không khớp biên nhận.')
                    decision['receipt_sha256'] = sha
            remaining = set() if final else {p+s for p in PANELS[index+1:] for s in ('','_qc')} | {'final_qc'}
            steps = {k:rules['steps'][k] for k in remaining}
            for name, binding in steps.items():
                if name.endswith('_qc'):
                    binding.update(model=MODEL, provider=PROVIDER)
            account = rules['steps'][step]['account']
            if any(v['account'] != account for v in steps.values()):
                raise Conflict('Tài khoản thanh toán không khớp.')
            c.execute('SELECT pg_advisory_xact_lock(793247)')
            usage = _account_usage(c, account, strict=True, held_fence=hold and hold['fence'], auto_v2=True)
            if (usage['blocked'] or usage['in_flight'] or (not final and (usage['spent'] >= money(cap)
                    or sum(a['amount'] for a in ledger) >= ep['budget_usd']))):
                raise Conflict('Hết ngân sách hoặc tài khoản còn giao dịch chưa rõ.')
            c.execute('INSERT INTO live_experiment_slot VALUES (1,%s) ON CONFLICT DO NOTHING', (eid,))
            if not c.execute('SELECT 1 FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (eid,)).fetchone():
                raise Conflict('Có tập khác đang chạy. Chưa gửi yêu cầu mới.')
            expiry = c.execute("SELECT clock_timestamp()+interval '1 hour' AS expiry").fetchone()['expiry'].isoformat()
            decision.update(action=action, revision=revision, policy_sha256=run['policy_sha256'],
                            source_workflow=source_workflow, source_run_id=run_id, expires_at=expiry,
                            checked_dialogue=True, confirm_paid_remaining=not final, retained_hold=hold)
            rules.update(steps=steps, latest_review=decision, expires_at=expiry)
            if not index:
                rules['manual_anchor'] = decision
            else:
                rules.setdefault('manual_reviews', {})[kind] = decision
            for event_kind, data in (('DECISION',decision), ('GRANT',rules)):
                c.execute("""INSERT INTO l2_events(episode_id,revision,kind,actor,details)
                             VALUES (%s,%s,%s,'owner',%s)""", (eid, revision, event_kind, Jsonb(data)))
            c.execute("""INSERT INTO approvals(episode_id,kind,revision,sha256,source,actor)
                         VALUES (%s,%s,%s,%s,'manual','owner')""", (eid, kind, revision, anchor_sha))
            stage = 'BUNDLE' if final else 'RENDER' if index == 4 else 'GENERATE:'+PANELS[index+1]
            c.execute("""UPDATE auto_episode_runs SET current_stage=%s,stopped_reason=NULL
                         WHERE episode_id=%s""", (stage, eid))
            c.execute("UPDATE episodes SET status=%s,workflow_id=%s WHERE id=%s",
                      ('AWAITING_FINAL_APPROVAL' if final else 'PANELS_IN_PROGRESS', 'auto-owner-'+kind+'-'+eid, eid))
            c.execute('UPDATE workflow_starts SET delivered=false WHERE episode_id=%s', (eid,))
            return {'episode_id': eid, 'existing': False}

    def resume_reviewed_panel(self, eid, revision, kind, image_sha, qc_sha, workflow, run_id, media_root,
                              *, revalidate_ellipsis=False):
        from cloudstory.evaluation.auto_policy import (
            PANELS, checked_direction, independent_live, panel_evidence, silent_review,
        )
        from cloudstory.persistence.control import money
        from cloudstory.rendering.storage import Storage
        store = Storage(media_root)
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            run = self._checked_auto(c, eid, ep)
            if (not run_id or ep['workflow_id'] != workflow or revision != ep['revision']
                    or ep['provider'] != 'live' or not independent_live(run['policy'])
                    or ep['status'] != 'BLOCKED_CONTENT' or run['current_stage'] != ep['status']
                    or run['cancel_requested'] or not run['unexpired'] or self._unresolved_auto(c, eid, None)
                    or self._directed_operation(c, eid, revision) is not None):
                raise Conflict('Source is not eligible for panel review')
            grant = c.execute("""SELECT kind,details FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1""", (eid, revision)).fetchone()
            if (not grant or grant['kind'] != 'GRANT'
                    or grant['details']['auto_policy_sha256'] != run['policy_sha256']):
                raise Conflict('Original authorization required')
            arts = {a['kind']: a for a in c.execute(
                'SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, revision))}
            if (next((k for k in PANELS if k not in arts), None) != kind or kind + '_qc' in arts
                    or 'render_manifest' in arts or 'final' in arts or 'reader_pdf' in arts):
                raise Conflict('Not the current draft')
            image = arts[kind + '_draft']['content']
            original = arts[kind + '_draft_qc']['content']
            if image_sha != digest(image) or qc_sha != digest(original):
                raise Conflict('Reviewed image or report changed')
            if revalidate_ellipsis:
                from cloudstory.evaluation.live_qc import canonical_dialogue, legacy_dialogue
                from cloudstory.story.story_v2 import copy_text
                n = PANELS.index(kind) + 1
                expected = copy_text(arts['story']['content']['panels'][n-1])
                observed = original['report']['transcriptions'][0]['text']
                if (original['passed'] is not False or 'silent_review' in original
                        or original.get('dialogue_issues') != [{'sequence': n, 'code': 'DIALOGUE_TEXT_MISMATCH'}]
                        or original['execution_route'] != 'openrouter' or image['execution_route'] != 'openrouter'
                        or arts[kind + '_draft_qc']['sha256'] != qc_sha
                        or legacy_dialogue(expected) == legacy_dialogue(observed)
                        or canonical_dialogue(expected) != canonical_dialogue(observed)):
                    raise Conflict('Not a legacy ellipsis mismatch')
                decision = dict(action='REVALIDATE_ELLIPSIS', sequence=n, image_sha256=image_sha, qc_sha256=qc_sha)
                # panel_evidence must pass the unmodified provider report under the new comparator.
                accepted = dict(original, passed=True)
                del accepted['dialogue_issues']
            else:
                decision = silent_review(arts, kind)
                accepted = dict(original, passed=True, silent_review=decision)
            for step, content in ((kind, image), (kind + '_qc', original)):
                item = c.execute("""SELECT i.intent_id,i.input_sha,a.fence,a.evidence,a.amount
                    FROM l2_intents i JOIN l2_current a USING(intent_id)
                    JOIN operations o ON o.episode_id=i.episode_id AND o.name=i.step
                    WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s AND a.state='SETTLED'
                    AND o.request_id=a.evidence->>'request_id' AND o.cost_usd=a.amount""",
                    (eid, revision, step)).fetchone()
                if not item:
                    raise Conflict('Missing settled operation')
                receipt, sha = store.attempt_receipt(eid, item['fence'])
                if (sha != item['evidence']['receipt_sha'] or receipt['intent'] != str(item['intent_id'])
                        or receipt['revision'] != revision or receipt['input_sha'] != item['input_sha']
                        or receipt['request_id'] != item['evidence']['request_id']
                        or receipt['blob'] != content['blob'] or receipt['blob'] != item['evidence']['blob']
                        or money(receipt['cost']) != item['amount']):
                    raise Conflict('Receipt mismatch')
            store.read(eid, image['blob'])
            if json.loads(store.read(eid, original['blob'])) != original['report']:
                raise Conflict('Review report changed')
            # Preserve the original failed draft QC and its receipt.
            outputs = {kind: image, kind + '_qc': accepted}
            for key, content in outputs.items():
                arts[key] = dict(content=content, sha256=digest(content))
            direction = checked_direction(arts, run['policy'], {})
            panel_evidence(arts, kind, direction, {})
            for key, content in outputs.items():
                c.execute('INSERT INTO artifacts VALUES (%s,%s,%s,%s,%s)',
                          (eid, key, revision, Jsonb(content), arts[key]['sha256']))
            audit = dict(decision, run_id=run_id, workflow=workflow, policy_sha256=run['policy_sha256'],
                         confirm_paid_resume=True, data_consent=True, accept_soft_overrun=True)
            c.execute("""INSERT INTO l2_events(episode_id,revision,kind,actor,details)
                         VALUES (%s,%s,'DECISION','owner',%s)""", (eid, revision, Jsonb(audit)))
            status = 'AWAITING_ANCHOR_APPROVAL' if kind == 'anchor' else 'PANELS_IN_PROGRESS'
            wid = f'auto-{"ellipsis" if revalidate_ellipsis else "silent"}-{kind}-{eid}'
            c.execute('UPDATE episodes SET status=%s,workflow_id=%s WHERE id=%s', (status, wid, eid))
            if not c.execute("""UPDATE auto_episode_runs SET current_stage=%s,stopped_reason=NULL
                    WHERE episode_id=%s AND NOT cancel_requested AND expires_at>clock_timestamp()
                    RETURNING episode_id""", (status, eid)).fetchone():
                raise Conflict('Authorization expired')
            if not c.execute("""UPDATE workflow_starts SET delivered=false WHERE episode_id=%s
                    AND delivered RETURNING episode_id""", (eid,)).fetchone():
                raise Conflict('Source dispatch not confirmed')
            return {'episode_id': eid, 'workflow_id': wid}

    def recover_story_qc(self, eid, revision, source_sha, run_id, media_root):
        """Reproject the two settled receipts, without renewing grants or reissuing either call."""
        from cloudstory.evaluation.auto_policy import CANARY_ID, STORY_QC_RECOVERY, REFERENCE_SHA, gate_evidence
        from cloudstory.evaluation.live_qc import MODEL, validate_qc
        from cloudstory.evaluation.scene_checks import STORY_CHECKS
        from cloudstory.persistence.control import _account_usage, money
        from cloudstory.rendering.storage import Storage
        from cloudstory.story.story_writer import read_package

        if (eid, revision, source_sha) != STORY_QC_RECOVERY or not run_id:
            raise Conflict('Unrecognized story recovery')
        store = Storage(media_root)
        context = self.context(eid)
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            policy = run['policy']
            c.execute('SELECT pg_advisory_xact_lock(793247)')
            prior = c.execute("""SELECT details FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind='DECISION' AND actor='owner' AND details->>'action'='REVALIDATE_STORY_QC'""",
                              (eid, revision)).fetchone()
            if prior:
                if prior['details']['run_id'] != run_id or prior['details']['source_sha'] != source_sha:
                    raise Conflict('Recovery source changed')
                return {'episode_id': eid, 'existing': True}
            if (ep['provider'] != 'live' or ep['revision'] != revision or policy.get('canary_id') != CANARY_ID
                    or policy.get('pipeline') != PIPELINE or run['cancel_requested'] or not run['unexpired']
                    or ep['status'] != 'BLOCKED_CONTENT' or run['current_stage'] != ep['status']
                    or ep['workflow_id'] != 'auto-episode-' + eid or context['sha256'] != policy['context_sha256']
                    or context['canon_sha256'] != policy['canon_sha256']
                    or not c.execute('SELECT 1 FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (eid,)).fetchone()
                    or c.execute('SELECT 1 FROM approvals WHERE episode_id=%s', (eid,)).fetchone()):
                raise Conflict('Source episode is not eligible for story recovery')
            grants = c.execute("""SELECT kind,details,(details->>'expires_at')::timestamptz AS expiry
                FROM l2_events WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE')""",
                               (eid, revision)).fetchall()
            if len(grants) != 1 or grants[0]['kind'] != 'GRANT' or grants[0]['expiry'] != run['expires_at']:
                raise Conflict('Original grant required')
            rules = grants[0]['details']
            account = rules['steps']['story']['account']
            usage = _account_usage(c, account, strict=True, auto_v2=True)
            if (rules['auto_policy_sha256'] != run['policy_sha256'] or rules['execution_route'] != 'openrouter'
                    or rules['data_consent'] is not True or money(rules['stop_usd']) != ep['budget_usd']
                    or money(rules['month_cap']) != money(policy['account_month_stop_usd'])
                    or usage['blocked'] or usage['in_flight'] or usage['spent'] >= money(rules['month_cap'])):
                raise Conflict('Original grant or spending checks failed')
            arts = {a['kind']: a for a in c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s',
                                                   (eid, revision))}
            if (digest({k: a['sha256'] for k, a in arts.items()}) != source_sha
                    or any(digest(a['content']) != a['sha256'] for a in arts.values())
                    or arts['story_qc_invalid']['content']['error_type'] != 'ValueError'):
                raise Conflict('Original artifacts changed')
            ref = arts['reference']['content']['blob']
            if ref['sha256'] != REFERENCE_SHA:
                raise Conflict('Reference changed')
            store.read(eid, ref)
            lineage = arts['draft_lineage']['content']
            blobs = {'story': lineage['source'], 'story_qc': arts['story_qc_invalid']['content']['blob']}
            ops = {op['name']: op for op in c.execute('SELECT * FROM operations WHERE episode_id=%s', (eid,))}
            ledger = c.execute("""SELECT i.step,i.input_sha,a.* FROM l2_intents i LEFT JOIN l2_current a
                USING(intent_id) WHERE i.episode_id=%s AND i.revision=%s""", (eid, revision)).fetchall()
            if (set(ops) != set(blobs) or len(ledger) != 2 or {a['step'] for a in ledger} != set(blobs)
                    or sum(op['cost_usd'] for op in ops.values()) >= ep['budget_usd']):
                raise Conflict('Unexpected operations or exhausted budget')
            receipts = {}
            for a in ledger:
                step = a['step']
                op = ops[step]
                if (a['state'] != 'SETTLED' or op['outcome'] != 'COMPLETED' or op['cost_unknown']
                        or op['reservation_usd'] or op['cost_usd'] != a['amount']):
                    raise Conflict('Unsettled source cost')
                receipt, sha = store.attempt_receipt(eid, a['fence'])
                if (sha != a['evidence']['receipt_sha'] or receipt['intent'] != str(a['intent_id'])
                        or receipt['input_sha'] != a['input_sha'] or receipt['revision'] != revision
                        or receipt['request_id'] != op['request_id'] or receipt['request_id'] != a['evidence']['request_id']
                        or receipt['blob'] != a['evidence']['blob'] or receipt['blob'] != blobs[step]
                        or money(receipt['cost']) != a['amount'] or receipt['finish_reason'] != 'stop'):
                    raise Conflict('Unverified source receipt')
                receipts[step] = sha
                if step == 'story_qc':
                    qc_input = receipt['input_sha']
            story, selection, direction = read_package(store.read(eid, blobs['story']), context)
            if (story != arts['story_draft']['content'] or selection != lineage['selection']
                    or direction != arts['draft_direction']['content']):
                raise Conflict('Writer output changed')
            report, passed = validate_qc(store.read(eid, blobs['story_qc']).decode(), 'story', None,
                                         creative=True, normalized=True, checks=STORY_CHECKS)
            if not passed:
                raise Conflict('Original QC does not pass')
            qc = dict(blob=blobs['story_qc'], report=report, passed=True, model=MODEL, execution_route='openrouter',
                      target_sha256=digest(story), direction_sha256=digest(direction),
                      checks_sha256=digest(STORY_CHECKS), receipt_input_sha256=qc_input)
            outputs = dict(story=story, story_lineage=lineage, direction=direction, story_qc=qc)
            for kind, content in outputs.items():
                arts[kind] = {'content': content, 'sha256': digest(content)}
            for gate in ('story', 'reference'):
                gate_evidence(policy, gate, arts, assets=context['sources']['series']['assets'])
            prior_stories = c.execute("""SELECT h.title,h.summary FROM story_history h JOIN episodes e
                ON h.episode_id=e.id WHERE e.provider='live'""")
            if any(theme_key(h['title']) == theme_key(story['title']) and
                   theme_key(h['summary']) == theme_key(story['summary']) for h in prior_stories):
                raise Conflict('Duplicate story')
            for kind, content in outputs.items():
                c.execute('INSERT INTO artifacts VALUES (%s,%s,%s,%s,%s)',
                          (eid, kind, revision, Jsonb(content), arts[kind]['sha256']))
            c.execute('INSERT INTO story_history VALUES (%s,%s,%s,%s,%s,%s,now())',
                      (eid, ep['theme'], story['title'], story['summary'], digest(story), 'DRAFT'))
            audit = dict(action='REVALIDATE_STORY_QC', source_sha=source_sha, run_id=run_id,
                         receipts=receipts, policy_sha256=run['policy_sha256'], qc_sha256=digest(qc))
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'DECISION','owner',%s)",
                      (eid, revision, Jsonb(audit)))
            workflow_id = 'auto-story-qc-recovery-' + eid
            c.execute("UPDATE episodes SET status='AWAITING_STORY_APPROVAL',workflow_id=%s WHERE id=%s",
                      (workflow_id, eid))
            if not c.execute("""UPDATE auto_episode_runs SET current_stage='AWAITING_STORY_APPROVAL',stopped_reason=NULL
                    WHERE episode_id=%s AND NOT cancel_requested AND expires_at>clock_timestamp() RETURNING episode_id""",
                             (eid,)).fetchone():
                raise Conflict('Source authorization expired or cancelled')
            if not c.execute("""UPDATE workflow_starts SET delivered=false WHERE episode_id=%s AND delivered
                              RETURNING episode_id""", (eid,)).fetchone():
                raise Conflict('Source dispatch not confirmed')
            return {'episode_id': eid, 'existing': False, 'workflow_id': workflow_id}

    def recover_anchor(self, eid, revision, anchor_sha, qc_sha, run_id, media_root, *,
                       accepted_source_sha=None, invalid_report_sha=None):
        """One owner-authorized new intent; keep the failed QC, paid ledger and all source blobs."""
        from cloudstory.evaluation.auto_policy import V2, REFERENCE_SHA, recovery_budget_proposal
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        from cloudstory.persistence.control import money, _account_usage, anchor_404_source, accepted_anchor_hold
        from cloudstory.rendering.storage import Storage
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            run = self._checked_auto(c, eid, ep)
            if (run['policy_version'] != V2 or run['policy'].get('pipeline') != '2.1'
                    or revision != ep['revision'] or ep['provider'] != 'live' or not run_id):
                raise Conflict('Expected the exact live V2.1 revision')
            azure = accepted_source_sha is not None
            labeled = invalid_report_sha is not None
            if labeled and not azure:
                raise Conflict('Explicit consent for the existing hold required')
            action = 'ACCEPT_ANCHOR_404_HOLD' if azure else 'ANCHOR_QC_RECOVERY'
            if labeled:
                action = 'REVIEW_LABELED_ANCHOR'
            prior = c.execute("""SELECT details FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind='DECISION' AND actor='owner' AND details->>'action'=%s""", (eid, revision, action)).fetchone()
            if prior:
                hashes = prior['details']['hashes']
                if (hashes['anchor'] != anchor_sha or hashes['anchor_qc'] != qc_sha
                        or (labeled and prior['details']['invalid_report_sha'] != invalid_report_sha)
                        or (azure and digest(prior['details']['hold']) != accepted_source_sha)):
                    raise Conflict('Recovery already bound to different inputs')
                return {'episode_id': eid, 'existing': True}
            stopped = 'UNKNOWN' if azure else 'BLOCKED_CONTENT'
            source_workflow = ('auto-anchor-recovery-' if azure else 'auto-episode-') + eid
            if labeled:
                stopped, source_workflow = 'BLOCKED_CONTENT', 'auto-anchor-azure-' + eid
            if (ep['status'] != stopped or run['current_stage'] != stopped
                    or run['cancel_requested'] or ep['workflow_id'] != source_workflow
                    or not c.execute("SELECT 1 FROM episode_events WHERE episode_id=%s AND event='AUTO_SLOT_RELEASED'",
                                     (eid,)).fetchone()):
                raise Conflict('Only a reconciled, stopped auto episode can be recovered')
            old = c.execute("""SELECT kind,details FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1""", (eid, revision)).fetchone()
            if not old or old['kind'] != 'GRANT':
                raise Conflict('Missing or revoked source grant')
            rules = old['details']
            if (rules.get('auto_policy_sha256') != run['policy_sha256'] or bool(rules.get('anchor_recovery')) != azure
                    or rules['execution_route'] != 'openrouter' or rules['data_consent'] is not True
                    or money(rules['stop_usd']) != ep['budget_usd']
                    or (not labeled and money(rules['month_cap']) != money(run['policy']['account_month_stop_usd']))):
                raise Conflict('Incompatible source grant')
            artifacts = {a['kind']: a for a in c.execute(
                'SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, revision))}
            required = ('story', 'story_qc', 'reference', 'anchor', 'anchor_qc')
            if (not set(required).issubset(artifacts) or 'panel_02' in artifacts
                    or any(digest(artifacts[k]['content']) != artifacts[k]['sha256'] for k in required)):
                raise Conflict('Missing or changed source artifacts')
            hashes = {k: artifacts[k]['sha256'] for k in required}
            hold = None
            source_step = 'anchor_recovery_qc' if azure else 'anchor_qc'
            if labeled:
                source_step = 'anchor_azure_qc'
            source_binding = rules['steps'][source_step]
            if azure:
                proposal = recovery_budget_proposal(eid, revision, run['policy'])
                hold = accepted_anchor_hold(c, eid, revision) if labeled else anchor_404_source(c, eid, revision)
                source_action = 'ACCEPT_ANCHOR_404_HOLD' if labeled else 'ANCHOR_QC_RECOVERY'
                if (not proposal or not hold or digest(hold) != accepted_source_sha
                        or MODEL != 'openai/gpt-4.1-nano' or PROVIDER != 'azure'
                        or rules['anchor_recovery']['action'] != source_action
                        or rules['anchor_recovery']['hashes'] != hashes
                        or 'anchor_recovery_qc' in artifacts or 'anchor_recovery_qc_invalid' in artifacts
                        or (not labeled and not c.execute("""SELECT 1 FROM l2_attempt_events WHERE intent_id=%s AND fence=%s
                            AND state='CLAIMED' AND evidence=%s""",
                            (hold['intent'], hold['fence'], Jsonb(source_binding))).fetchone())):
                    raise Conflict('Không khớp lượt QC 404 đã xác nhận. Không gửi yêu cầu mới.')
                if labeled:
                    invalid = artifacts.get('anchor_azure_qc_invalid')
                    if (not invalid or invalid['sha256'] != invalid_report_sha
                            or digest(invalid['content']) != invalid_report_sha
                            or invalid['content'].get('error_type') != 'ValueError'
                            or rules.get('recovery_budget') != proposal or rules['month_cap'] != proposal['month_cap']
                            or source_binding['model'] != MODEL or source_binding['provider'] != PROVIDER
                            or 'anchor_target_qc_invalid' in artifacts):
                        raise Conflict('Không khớp báo cáo QC sai phạm vi.')
                rules.update(month_cap=proposal['month_cap'], recovery_budget=proposal)
            anchor = artifacts['anchor']['content']
            qc = artifacts['anchor_qc']['content']
            story_qc = artifacts['story_qc']['content']
            if (anchor_sha != hashes['anchor'] or qc_sha != hashes['anchor_qc']
                    or anchor['story_sha'] != hashes['story'] or anchor['reference_sha'] != REFERENCE_SHA
                    or anchor.get('dialogue_in_image') is not True or anchor['panel'] != 1
                    or qc['target_sha256'] != anchor_sha or qc['passed'] is not False
                    or qc['report']['stage'] != 'panel' or qc['report']['sequence'] != 1
                    or qc['report']['hard_fail'] is not False or story_qc['passed'] is not True
                    or story_qc['target_sha256'] != hashes['story']):
                raise Conflict('This QC result is not eligible for a second opinion')
            approvals = c.execute("""SELECT kind,sha256 FROM approvals WHERE episode_id=%s AND revision=%s
                                    AND source='auto' AND policy_version=%s""", (eid, revision, V2)).fetchall()
            if {a['kind']: a['sha256'] for a in approvals} != {k: hashes[k] for k in ('story','reference')}:
                raise Conflict('Original story and reference approvals required')
            store = Storage(media_root)
            ref = artifacts['reference']['content']['blob']
            if ref['sha256'] != REFERENCE_SHA:
                raise Conflict('Reference changed')
            store.read(eid, ref)
            ops = {o['name']: o for o in c.execute('SELECT * FROM operations WHERE episode_id=%s', (eid,))}
            ledger = c.execute("""SELECT i.step,i.input_sha,a.* FROM l2_intents i LEFT JOIN l2_current a USING(intent_id)
                                  WHERE i.episode_id=%s AND i.revision=%s""", (eid, revision)).fetchall()
            expected = {'story','story_qc','anchor','anchor_qc'}
            if azure:
                expected.update(('anchor_recovery_qc', source_step))
                if (store.root / str(eid) / (hold['fence'] + '-receipt.json')).exists():
                    raise Conflict('Đã có biên nhận. Cần đối soát trước khi tiếp tục.')
            story_step = 'story_qc'
            if 'story_revision' in artifacts:
                expected.update(('story_revision','story_revision_qc'))
                story_step = 'story_revision_qc'
            if set(ops) != expected or {a['step'] for a in ledger} != expected:
                raise Conflict('Unexpected paid steps')
            for a in ledger:
                op = ops[a['step']]
                if hold and str(a['fence']) == hold['fence'] and a['step'] == 'anchor_recovery_qc':
                    continue
                if (a['state'] != 'SETTLED' or op['outcome'] != 'COMPLETED' or op['cost_unknown']
                        or op['reservation_usd'] or op['cost_usd'] != a['amount']):
                    raise Conflict('Unresolved charges')
                receipt, checksum = store.attempt_receipt(eid, a['fence'])
                if (checksum != a['evidence']['receipt_sha'] or receipt['intent'] != str(a['intent_id'])
                        or receipt['input_sha'] != a['input_sha'] or receipt['revision'] != revision
                        or receipt['request_id'] != op['request_id'] or receipt['request_id'] != a['evidence']['request_id']
                        or receipt['blob'] != a['evidence']['blob'] or money(receipt['cost']) != a['amount']):
                    raise Conflict('Source receipt mismatch')
                if a['step'] == 'anchor' and receipt['blob'] != anchor['blob']:
                    raise Conflict('Anchor changed')
                if labeled and a['step'] == source_step:
                    if (receipt['blob'] != invalid['content']['blob'] or receipt['finish_reason'] != 'stop'
                            or not c.execute("""SELECT 1 FROM l2_attempt_events WHERE intent_id=%s AND fence=%s
                                AND state='CLAIMED' AND evidence=%s""",
                                (a['intent_id'], a['fence'], Jsonb(source_binding))).fetchone()):
                        raise Conflict('Azure receipt or binding mismatch')
                    report = json.loads(store.read(eid, receipt['blob']))
                    if (report['stage'] != 'panel' or report['sequence'] != 1 or report['hard_fail'] is not False
                            or [x['sequence'] for x in report['evidence']] != [1, 2]
                            or [x['sequence'] for x in report['transcriptions']] != [1, 2]):
                        raise Conflict('Expected the specific two-image QC scope error')
                if a['step'] in (story_step, 'anchor_qc'):
                    report = story_qc if a['step'] == story_step else qc
                    if receipt['blob'] != report['blob'] or json.loads(store.read(eid, receipt['blob'])) != report['report']:
                        raise Conflict('QC evidence changed')
            c.execute('SELECT pg_advisory_xact_lock(793247)')
            usage = _account_usage(c, source_binding['account'], strict=True, held_fence=hold and hold['fence'], auto_v2=True)
            if (usage['blocked'] or usage['in_flight'] or usage['spent'] >= money(rules['month_cap'])
                    or sum(a['amount'] for a in ledger) >= ep['budget_usd']):
                raise Conflict('Account or episode allowance unavailable')
            if azure:
                if not c.execute('SELECT 1 FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (eid,)).fetchone():
                    raise Conflict('Original live slot is no longer held')
            elif not c.execute('INSERT INTO live_experiment_slot VALUES (1,%s) ON CONFLICT DO NOTHING RETURNING id',
                               (eid,)).fetchone():
                raise Conflict('Another live episode is active')
            expires = c.execute("""UPDATE auto_episode_runs SET current_stage='ANCHOR_RECOVERY_QC',
                stopped_reason=NULL WHERE episode_id=%s RETURNING clock_timestamp()+interval '1 hour' AS expiry""",
                (eid,)).fetchone()['expiry'].isoformat()
            details = {'action': action, 'source_run_id': run_id, 'hashes': hashes,
                       'expires_at': expires, 'model': MODEL, 'policy_sha256': run['policy_sha256']}
            if azure:
                details.update(hold=hold, budget=proposal, provider=PROVIDER)
            if labeled:
                details['invalid_report_sha'] = invalid_report_sha
            steps = {k: v for k, v in rules['steps'].items() if k.startswith('panel_') or k == 'final_qc'}
            qc_step = 'anchor_target_qc' if labeled else 'anchor_azure_qc' if azure else 'anchor_recovery_qc'
            steps[qc_step] = {**source_binding, 'recovery': digest(details)}
            for name, binding in steps.items():
                if name.endswith('_qc'):
                    binding.update(model=MODEL, provider=PROVIDER)
            rules.update(steps=steps, expires_at=expires, anchor_recovery=details)
            for kind, data in (('DECISION', details), ('GRANT', rules)):
                c.execute("""INSERT INTO l2_events(episode_id,revision,kind,actor,details)
                             VALUES (%s,%s,%s,'owner',%s)""", (eid, revision, kind, Jsonb(data)))
            prefix = 'auto-anchor-target-' if labeled else 'auto-anchor-azure-' if azure else 'auto-anchor-recovery-'
            c.execute("UPDATE episodes SET status='ANCHOR_RECOVERY_QC_PENDING',workflow_id=%s WHERE id=%s",
                      (prefix + eid, eid))
            c.execute('UPDATE workflow_starts SET delivered=false WHERE episode_id=%s', (eid,))
            return {'episode_id': eid, 'existing': False}

    def final_qc_recovery(self, eid, revision, expected_sha, expected_fence, generation_id,
                          key, fingerprint, expires_at, key_usage_before, trial_spent_before):
        """One owner-approved retry exception, not financial settlement of the rejected call."""
        from datetime import datetime, timezone, timedelta
        from cloudstory.persistence.control import money
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        now = datetime.now(timezone.utc)
        key_usage_before, trial_spent_before = money(key_usage_before), money(trial_spent_before)
        if (not key.strip() or len(key) > 128 or expires_at.tzinfo is None
                or not now < expires_at <= now + timedelta(hours=24)
                or not 0 <= trial_spent_before < money('.50')):
            raise Conflict('Recovery requires a valid key, expiry and remaining trial allowance')
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            self._manual_only(c, eid)
            c.execute('SELECT pg_advisory_xact_lock(793247)')
            prior = c.execute("SELECT details FROM l2_events WHERE episode_id=%s AND revision=%s AND kind='DECISION' AND details->>'action'='FINAL_QC_413_RECOVERY_AUTHORIZED'", (eid, revision)).fetchone()
            request = {'source_input_sha': expected_sha, 'source_fence': str(expected_fence),
                       'generation_id': generation_id, 'idempotency_key': key,
                       'key_usage_before': str(key_usage_before), 'trial_spent_before': str(trial_spent_before),
                       'expires_at': expires_at.isoformat(), 'account': fingerprint}
            if prior:
                if any(prior['details'].get(k) != v for k, v in request.items()):
                    raise Conflict('Only one exact final QC recovery is authorized')
                return {'episode_id': str(eid), 'workflow_id': prior['details']['workflow_id'], 'existing': True}
            if ep['provider'] != 'live' or ep['revision'] != revision or ep['status'] != 'UNKNOWN':
                raise Conflict('Exact quarantined live revision required')
            source = c.execute("SELECT i.intent_id,i.input_sha,a.* FROM l2_intents i JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.revision=%s AND i.step='final_qc'", (eid, revision)).fetchone()
            if (not source or source['state'] != 'UNKNOWN' or source['input_sha'] != expected_sha
                    or str(source['fence']) != str(expected_fence)):
                raise Conflict('Exact unresolved source attempt required')
            evidence = c.execute("SELECT details FROM l2_events WHERE episode_id=%s AND revision=%s AND kind='DECISION' AND actor='owner' AND details->>'action'='FINAL_QC_413_EVIDENCE_RECORDED' AND details->>'fence'=%s", (eid, revision, str(expected_fence))).fetchone()
            if (not evidence or evidence['details'].get('generation_id') != generation_id
                    or evidence['details'].get('input_sha256') != expected_sha):
                raise Conflict('Owner-inspected matching 413 evidence required first')
            row = self.get(eid)
            artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == revision}
            if ('render_manifest' not in artifacts or any(k in artifacts for k in ('final', 'final_qc', 'final_qc_invalid', 'bundle'))
                    or not all(self.live_qc_passed(row, k) for k in ('story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'))
                    or not all(any(a['kind'] == k and a['revision'] == revision and a['sha256'] == artifacts[k]['sha256'] for a in row['approvals']) for k in ('story', 'reference', 'anchor'))):
                raise Conflict('Frozen five-image set and G1/G2/G3 required')
            slot = c.execute('SELECT episode_id FROM live_experiment_slot WHERE id=1').fetchone()
            if not slot or str(slot['episode_id']) != str(eid):
                raise Conflict('Recovery episode must retain the live slot')
            if any(op['name'] != 'final_qc' and (op['outcome'] != 'COMPLETED' or op['cost_unknown'] or op['reservation_usd'] != 0) for op in row['operations']):
                raise Conflict('Other unresolved operations block recovery')
            if c.execute("SELECT 1 FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND a.state IN ('UNKNOWN','CLAIMED') AND a.fence<>%s", (eid, expected_fence)).fetchone():
                raise Conflict('Other unresolved ledger attempts block recovery')
            known = sum((money(op['cost_usd']) for op in row['operations']), money(0))
            if known + money('.50') - ep['budget_usd'] != trial_spent_before:
                raise Conflict('Cumulative trial baseline does not match known history')
            old = c.execute("SELECT kind,details FROM l2_events WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1", (eid, revision)).fetchone()
            binding = old['details'].get('steps', {}).get('final_qc') if old and old['kind'] == 'GRANT' else None
            if not binding or binding.get('account') != fingerprint or binding.get('model') != MODEL or binding.get('provider') != PROVIDER:
                raise Conflict('Original pinned final QC grant/key required')
            workflow_id = f'episode-{eid}-final-qc-recovery-1'
            details = {**request, 'action': 'FINAL_QC_413_RECOVERY_AUTHORIZED',
                       'source_intent': str(source['intent_id']), 'workflow_id': workflow_id,
                       'render_manifest_sha256': artifacts['render_manifest']['sha256'],
                       'source_cost_status': 'UNRESOLVED', 'reservation_exception': True,
                       'max_new_calls': 1, 'previous_workflow_id': ep['workflow_id']}
            rules = dict(old['details'])
            rules.update({'steps': {'final_recovery_qc': {**binding, 'recovery': digest(details)}},
                          'expires_at': expires_at.isoformat(), 'call_cap': '0.01', 'final_qc_recovery': details})
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'DECISION','owner',%s)", (eid, revision, Jsonb(details)))
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'GRANT','owner',%s)", (eid, revision, Jsonb(rules)))
            c.execute("UPDATE episodes SET status='FINAL_QC_PENDING',workflow_id=%s WHERE id=%s", (workflow_id, eid))
            c.execute('INSERT INTO workflow_starts(episode_id,delivered) VALUES (%s,false) ON CONFLICT(episode_id) DO UPDATE SET delivered=false', (eid,))
            return {'episode_id': str(eid), 'workflow_id': workflow_id, 'existing': False}

    def final_qc_recovery_decision(self, eid, revision):
        with connect(self.url) as c:
            row = c.execute("SELECT details FROM l2_events WHERE episode_id=%s AND revision=%s AND kind='DECISION' AND actor='owner' AND details->>'action'='FINAL_QC_413_RECOVERY_AUTHORIZED' ORDER BY id DESC LIMIT 1", (eid, revision)).fetchone()
            return row['details'] if row else None

    def live_block(self, eid, state, reason):
        if state not in ('UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'BLOCKED_CONFIG'):
            raise ValueError('Invalid live block')
        with connect(self.url) as c:
            ep = c.execute('SELECT status FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep['status'] in ('CANCELLED', 'COMPLETE'):
                return ep['status']
            c.execute('UPDATE episodes SET status=%s WHERE id=%s', (state, eid))
            if state == 'BLOCKED_CONFIG' and (reason.startswith('AUTO_') or reason in (
                    'QC_ENDPOINT_UNAVAILABLE', 'QC_ROUTE_MISMATCH')):
                c.execute('UPDATE auto_episode_runs SET stopped_reason=%s WHERE episode_id=%s', (reason, eid))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'LIVE_BLOCKED', Jsonb({'state': state, 'reason': reason})))
            return state

    @staticmethod
    def _directed_operation(c, eid, revision):
        """Recheck the expected operation under the episode lock, not against a worker's stale view."""
        from cloudstory.evaluation.auto_policy import (
            V2,
            directed_generation_step,
            next_action,
        )

        rows = c.execute("""SELECT a.kind, CASE WHEN a.kind='image_repair_plan' THEN a.content END AS content,
                                   p.kind IS NOT NULL AS approved
                            FROM artifacts a LEFT JOIN approvals p
                              ON p.episode_id=a.episode_id AND p.revision=a.revision
                             AND p.kind=a.kind AND p.sha256=a.sha256
                             AND ((p.kind='final' AND p.source='manual' AND p.actor='owner')
                               OR (p.kind<>'final' AND p.source='auto' AND p.policy_version=%s))
                            WHERE a.episode_id=%s AND a.revision=%s""", (V2, eid, revision)).fetchall()
        artifacts = {row['kind']: row for row in rows}
        if 'reader_pdf' in artifacts:
            return 'bundle' if artifacts.get('final', {}).get('approved') else None
        phase, target = next_action(artifacts, {r['kind'] for r in rows if r['approved']}, version=V2)
        if phase == 'GENERATE':
            return directed_generation_step(artifacts, target)
        return {'RENDER': 'render', 'FINAL_QC': 'final_qc'}.get(phase)

    def reserve_live_operation(self, eid, action, reservation=0, *, transaction=None):
        with (connect(self.url) if transaction is None else nullcontext(transaction)) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            auto = self._auto_authorization(c, eid)
            directed = auto and auto['policy'].get('pipeline') == PIPELINE
            local_export = directed and action == 'bundle'
            if auto and (auto['cancel_requested'] or (not auto['unexpired'] and not local_export)):
                return None
            if directed and action != self._directed_operation(c, eid, ep['revision']):
                return None
            if local_export and (reservation or ep['status'] != 'AWAITING_FINAL_APPROVAL'
                                 or self._unresolved_auto(c, eid, None)):
                return None
            if ep['provider'] != 'live' and not (auto and ep['provider'] == 'pipeline_mock'):
                raise Conflict('Live operation requires a live episode')
            if ep['status'] in ('UNKNOWN', 'CANCELLED', 'COMPLETE') or ep['status'].startswith('BLOCKED_'):
                return None
            other = c.execute("SELECT 1 FROM operations WHERE episode_id=%s AND name<>%s AND outcome='IN_FLIGHT'", (eid, action)).fetchone()
            if other:
                return None
            op = c.execute('SELECT outcome FROM operations WHERE episode_id=%s AND name=%s', (eid, action)).fetchone()
            if op and op['outcome'] != 'IN_FLIGHT':
                return None
            if not op:
                c.execute("""INSERT INTO operations(episode_id,name,outcome,provider,reservation_usd)
                             VALUES (%s,%s,'IN_FLIGHT',%s,%s)""",
                          (eid, action, 'mock' if directed and ep['provider'] == 'pipeline_mock' else 'live', reservation))
            c.execute('UPDATE episodes SET status=%s WHERE id=%s', (action.upper() + '_IN_FLIGHT', eid))
            return ep

    def queue_live_finalize(self, eid, revision):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if not ep:
                raise KeyError(eid)
            self._manual_only(c, eid)
            if ep['provider'] != 'live' or ep['revision'] != revision:
                raise Conflict('Exact live episode revision required')
            existing = c.execute('SELECT 1 FROM workflow_starts WHERE episode_id=%s', (eid,)).fetchone()
            if existing and ep['status'] in ('REVIEW_READY', 'AWAITING_FINAL_APPROVAL', 'COMPLETE',
                                            'RENDER_IN_FLIGHT', 'FINAL_QC_IN_FLIGHT', 'BUNDLE_IN_FLIGHT'):
                return {'episode_id': str(eid), 'workflow_id': ep['workflow_id'], 'status': ep['status']}
            row = self.get(eid)
            if ep['status'] != 'REVIEW_READY' or not all(self.live_qc_passed(row, target) for target in
                    ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')):
                raise Conflict('Five QC-passed live images required before finalization')
            c.execute('INSERT INTO workflow_starts(episode_id) VALUES (%s) ON CONFLICT DO NOTHING', (eid,))
            return {'episode_id': str(eid), 'workflow_id': ep['workflow_id'], 'status': ep['status']}

    def pipeline_action(self, eid, requested_action=None):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            if ep is None:
                raise KeyError(eid)
            if ep['provider'] == 'mock':
                return {'legacy': True}
            if ep['provider'] == 'live':
                raise Conflict('Live must use the L2 call boundary, not legacy pipeline_action')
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
            elif (status == 'REVIEW_READY' and ep['provider'] == 'pipeline_mock'
                  and artifacts.get('story', {}).get('content', {}).get('schema_version') == 'may-story/v2'
                  and all(approved(k) for k in ('story', 'reference', 'anchor'))
                  and all(f'panel_{n:02d}' in artifacts for n in range(2, 6))):
                action = 'render'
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
            auto = c.execute("""SELECT cancel_requested,policy->>'pipeline' AS pipeline
                                FROM auto_episode_runs WHERE episode_id=%s""", (eid,)).fetchone()
            directed = auto and auto['pipeline'] == PIPELINE
            # A repeatable offline fixture belongs to the mock series, never the real story registry.
            if (action in ('story', 'story_qc', 'story_revision') and 'story' in outputs
                    and not (directed and ep['provider'] == 'pipeline_mock')):
                story = outputs['story']
                prior = c.execute('SELECT h.title,h.summary FROM story_history h JOIN episodes e ON h.episode_id=e.id WHERE e.provider=%s', (ep['provider'],)).fetchall()
                if any(theme_key(h['title']) == theme_key(story['title']) and
                       theme_key(h['summary']) == theme_key(story['summary']) for h in prior):
                    content_block = True
                c.execute('INSERT INTO story_history VALUES (%s,%s,%s,%s,%s,%s,now())',
                          (eid,ep['theme'],story['title'],story['summary'],digest(story),'DRAFT'))
            exception = self.final_qc_recovery_decision(eid, ep['revision']) if ep['provider'] == 'live' and not auto else None
            from cloudstory.persistence.control import accepted_anchor_hold
            hold = accepted_anchor_hold(c, eid, ep['revision']) if auto else None
            usage = c.execute('''SELECT sum(cost_usd + CASE WHEN name='anchor_recovery_qc' AND %s
                                        THEN reservation_usd ELSE 0 END) AS total,
                                 bool_or(cost_unknown AND NOT (name='final_qc' AND %s)
                                         AND NOT (name='anchor_recovery_qc' AND %s)) AS unknown
                                 FROM operations WHERE episode_id=%s''', (bool(hold), bool(exception), bool(hold), eid)).fetchone()
            status = next_status
            if usage['unknown'] or usage['total'] >= ep['budget_usd']:
                status = 'BLOCKED_COST'
            if content_block:
                status = 'BLOCKED_CONTENT'
            if auto and auto['cancel_requested'] and not usage['unknown']:
                status = 'CANCELLED'
            if directed and status == 'AWAITING_FINAL_APPROVAL':
                from cloudstory.evaluation.auto_policy import reader_evidence
                from cloudstory.story.memory import record_reader
                artifacts = {a['kind']: a for a in c.execute(
                    'SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, ep['revision']))}
                if action != 'final_qc' or self._unresolved_auto(c, eid, hold):
                    raise Conflict('Cannot close reader before final settlement')
                reader_evidence(artifacts)
                record_reader(c, eid, ep['revision'], outputs['final'], artifacts['story_lineage']['content'],
                              artifacts['direction']['content'])
                c.execute("UPDATE auto_episode_runs SET current_stage='OWNER_REVIEW' WHERE episode_id=%s", (eid,))
                c.execute("INSERT INTO episode_events(episode_id,event,details) VALUES (%s,'READER_READY',%s)",
                          (eid, Jsonb({'final_sha256': digest(outputs['final']),
                                       'pdf_sha256': outputs['reader_pdf']['blob']['sha256']})))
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
