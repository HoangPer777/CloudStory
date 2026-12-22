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
            return c.execute('SELECT * FROM episodes ORDER BY created_at DESC').fetchall()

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
            auto = c.execute('SELECT policy_version,current_stage,cancel_requested,stopped_reason,expires_at FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()
            if auto:
                row.update({'approval_mode': 'auto', 'policy_version': auto['policy_version'],
                            'current_stage': auto['current_stage'], 'auto_run': auto,
                            'download_url': f'/episodes/{eid}/artifacts/bundle' if row['status'] == 'COMPLETE' else None,
                            'cost_unknown': any(op['cost_unknown'] for op in row['operations']),
                            'known_cost_usd': sum(op['cost_usd'] for op in row['operations']),
                            'panels_qc_complete': sum(a['kind'] in ('anchor_qc','panel_02_qc','panel_03_qc','panel_04_qc','panel_05_qc') and a['content'].get('passed') is True for a in row['artifacts']),
                            'bundle_sha256': next((a['content']['blob']['sha256'] for a in row['artifacts'] if a['kind'] == 'bundle'), None)})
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

    def create_pipeline(self, key, theme, mode, canon_root, generation=False, auto_request=None):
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
                run = c.execute('SELECT request_sha256 FROM auto_episode_runs WHERE episode_id=%s', (previous['id'],)).fetchone()
                if (bool(run) != (auto_request is not None)
                        or (run and run['request_sha256'] != digest(auto_request))):
                    raise Conflict('Idempotency key belongs to another run contract')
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
            workflow_id = ('auto-episode-' if auto_request is not None else 'episode-') + eid
            row = c.execute('INSERT INTO episodes(id,idempotency_key,theme,workflow_id,provider) VALUES (%s,%s,%s,%s,%s) RETURNING *',
                            (eid, key, theme, workflow_id, mode)).fetchone()
            c.execute('INSERT INTO episode_context VALUES (%s,%s,%s,%s)', (eid, canon_hash, Jsonb(snapshot), digest(snapshot)))
            c.execute('INSERT INTO theme_reservations VALUES (%s,%s,%s)', (eid, mode, normalized))
            if auto_request is not None:
                from cloudstory.evaluation.auto_policy import policy_snapshot, VERSION
                from cloudstory.story.memory import freeze
                from cloudstory.providers.live_budget import POLICY
                # Consent/revocation events need their immutable run even before worker grant creation.
                freeze(c, eid, 1, 'may-8-auto-trial', POLICY)
                policy = policy_snapshot(auto_request, digest(snapshot), canon_hash)
                c.execute('''INSERT INTO auto_episode_runs(episode_id,revision,request_sha256,request,
                             policy_version,policy,policy_sha256,authorized_by,expires_at)
                             VALUES (%s,1,%s,%s,%s,%s,%s,'owner',clock_timestamp()+interval '1 hour')''',
                          (eid, digest(auto_request), Jsonb(auto_request), VERSION, Jsonb(policy), digest(policy)))
                c.execute('UPDATE episodes SET budget_usd=%s WHERE id=%s', (auto_request['stop_usd'], eid))
                c.execute("INSERT INTO episode_events(episode_id,event,details) VALUES (%s,'AUTO_RUN_AUTHORIZED',%s)",
                          (eid, Jsonb({'actor': 'owner', 'policy_version': VERSION, 'policy_sha256': digest(policy)})))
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
            return c.execute('SELECT *,expires_at>clock_timestamp() AS unexpired FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()

    @staticmethod
    def _checked_auto(c, eid, ep):
        from cloudstory.evaluation.auto_policy import VERSION, validate_request
        run = c.execute('SELECT *,expires_at>clock_timestamp() AS unexpired FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()
        if (not run or ep['revision'] != run['revision'] or run['policy_version'] != VERSION
                or digest(run['policy']) != run['policy_sha256']
                or digest(run['request']) != run['request_sha256']
                or run['policy'].get('request_sha256') != run['request_sha256']):
            raise Conflict('Auto-run policy/revision mismatch')
        validate_request(run['request'])
        if ep['provider'] != ('live' if run['request']['mode'] == 'live' else 'pipeline_mock'):
            raise Conflict('Auto-run provider mismatch')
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
            elif not run['unexpired']:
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
        if status not in TERMINAL:
            return status
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            c.execute('UPDATE auto_episode_runs SET current_stage=%s,stopped_reason=CASE WHEN %s IN (\'COMPLETE\',\'CANCELLED\') THEN stopped_reason ELSE coalesce(stopped_reason,%s) END WHERE episode_id=%s', (status, status, status, eid))
            if status == 'COMPLETE' and ep['status'] == 'COMPLETE':
                dirty = c.execute("SELECT 1 FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND a.state IN ('CLAIMED','UNKNOWN')", (eid,)).fetchone()
                if dirty or c.execute("SELECT 1 FROM operations WHERE episode_id=%s AND (outcome<>'COMPLETED' OR cost_unknown OR reservation_usd<>0)", (eid,)).fetchone():
                    raise Conflict('Cannot finish auto run with unresolved charges')
                released = c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s RETURNING episode_id', (eid,)).fetchone()
                if released:
                    c.execute("INSERT INTO episode_events(episode_id,event,details) VALUES (%s,'AUTO_SLOT_RELEASED',%s)", (eid, Jsonb({'policy_version': run['policy_version']})))
        return status

    def prepare_auto_grant(self, eid, fingerprint, *, mock=False, key_metadata=None):
        from cloudstory.evaluation.auto_policy import REFERENCE_SHA
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        from cloudstory.providers.openrouter import TEXT_MODEL, IMAGE_MODEL
        from cloudstory.providers.live_budget import POLICY, MODE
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
            for action in ('story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'):
                binding = {'account': fingerprint, 'model': TEXT_MODEL if action == 'story' else IMAGE_MODEL,
                           'route': 'mock' if mock else 'openrouter', 'provider': 'openai',
                           'pack_sha': REFERENCE_SHA, 'policy': POLICY, 'budget_mode': MODE,
                           'context_sha': context['sha256'], 'image_text_mode': 'model_bubbles',
                           'auto_policy_sha256': run['policy_sha256']}
                steps[action] = binding
                steps[action + '_qc'] = {**binding, 'model': MODEL, 'provider': PROVIDER}
            steps['final_qc'] = dict(steps['story_qc'])
            rules = {'steps': steps, 'budget_mode': MODE, 'stop_usd': run['request']['stop_usd'],
                     'call_cap': run['request']['stop_usd'], 'month_cap': run['policy']['account_month_stop_usd'],
                     'expires_at': run['expires_at'].isoformat(), 'data_consent': run['request']['data_consent'],
                     'image_text_mode': 'model_bubbles', 'auto_policy_sha256': run['policy_sha256'],
                     'execution_route': 'mock' if mock else 'openrouter', 'key_metadata_at_grant': key_metadata}
            freeze(c, eid, run['revision'], 'may-8-auto-trial', POLICY)
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'GRANT','policy:auto-episode/v1',%s)", (eid, run['revision'], Jsonb(rules)))

    def auto_approve(self, eid, kind, media_root):
        from cloudstory.evaluation.auto_policy import gate_evidence, VERSION
        from cloudstory.rendering.storage import Storage
        from cloudstory.persistence.control import money
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            run = self._checked_auto(c, eid, ep)
            if (run['cancel_requested'] or not run['unexpired']
                    or ep['status'] != {'story':'AWAITING_STORY_APPROVAL', 'reference':'AWAITING_STORY_APPROVAL',
                                        'anchor':'AWAITING_ANCHOR_APPROVAL', 'final':'AWAITING_FINAL_APPROVAL'}.get(kind)):
                raise Conflict('Auto gate is stale, stopped or expired')
            artifacts = {a['kind']: a for a in c.execute('SELECT * FROM artifacts WHERE episode_id=%s AND revision=%s', (eid, ep['revision'])).fetchall()}
            decision = gate_evidence(run['policy'], kind, artifacts)
            if c.execute("SELECT 1 FROM operations WHERE episode_id=%s AND (outcome<>'COMPLETED' OR cost_unknown OR reservation_usd<>0)", (eid,)).fetchone():
                raise Conflict('All auto gate costs must be settled and known')
            ledger = c.execute('SELECT i.intent_id,a.* FROM l2_intents i JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s', (eid, ep['revision'], decision['qc_step'])).fetchone()
            if not ledger or ledger['state'] != 'SETTLED':
                raise Conflict('Settled QC receipt required for auto gate')
            store = Storage(media_root)
            receipt, receipt_sha = store.attempt_receipt(eid, ledger['fence'])
            qc_content = artifacts[decision['qc_step']]['content']
            if (receipt_sha != ledger['evidence'].get('receipt_sha') or receipt['intent'] != str(ledger['intent_id'])
                    or receipt['request_id'] != ledger['evidence'].get('request_id')
                    or receipt['blob'] != ledger['evidence'].get('blob') or receipt['blob'] != qc_content['blob']
                    or money(receipt['cost']) != ledger['amount']
                    or json.loads(store.read(eid, qc_content['blob'])) != qc_content['report']):
                raise Conflict('QC receipt/report mismatch')
            if 'blob' in artifacts[kind]['content']:
                store.read(eid, artifacts[kind]['content']['blob'])
            old = c.execute('SELECT * FROM approvals WHERE episode_id=%s AND kind=%s AND revision=%s', (eid, kind, ep['revision'])).fetchone()
            if old:
                if old['source'] != 'auto' or old['sha256'] != decision['artifact_sha256']:
                    raise Conflict('Conflicting approval provenance')
                return
            decision.update({'action': 'AUTO_GATE_APPROVED', 'policy_sha256': run['policy_sha256'],
                             'authorized_by': 'owner', 'receipt_sha256': receipt_sha})
            event = c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,%s,'DECISION',%s,%s) RETURNING id", (eid, ep['revision'], 'policy:' + VERSION, Jsonb(decision))).fetchone()
            c.execute("INSERT INTO approvals(episode_id,kind,revision,sha256,source,actor,policy_version,decision_id) VALUES (%s,%s,%s,%s,'auto',%s,%s,%s)", (eid, kind, ep['revision'], decision['artifact_sha256'], 'policy:' + VERSION, VERSION, event['id']))
            if kind == 'story':
                c.execute("UPDATE story_history SET stage='STORY_APPROVED',updated_at=now() WHERE episode_id=%s", (eid,))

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
            pending = c.execute("SELECT a.* FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND a.state='CLAIMED'", (eid,)).fetchall()
            for item in pending:
                c.execute("INSERT INTO l2_attempt_events(intent_id,fence,state,amount,evidence) VALUES (%s,%s,'UNKNOWN',%s,%s)", (item['intent_id'], item['fence'], item['amount'], Jsonb({'error_type':'AutoActivityFailed'})))
            c.execute("UPDATE operations SET outcome='UNKNOWN',cost_unknown=true WHERE episode_id=%s AND outcome='IN_FLIGHT'", (eid,))
            c.execute("UPDATE episodes SET status='UNKNOWN' WHERE id=%s", (eid,))
            c.execute("UPDATE auto_episode_runs SET current_stage='UNKNOWN',stopped_reason='AUTO_ACTIVITY_FAILED' WHERE episode_id=%s", (eid,))
            return 'UNKNOWN'

    def create_generation_story(self, key, theme, canon_root, mode='mock'):
        provider = 'live' if mode == 'live' else 'pipeline_mock'
        return self.create_pipeline(key, theme, provider, canon_root, generation=True)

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

    def live_spending(self, eid):
        from cloudstory.persistence.control import chargeable_attempt
        with connect(self.url) as c:
            return c.execute('''SELECT coalesce(sum(a.amount),0) AS spent,
                                coalesce(bool_or(a.state IN ('UNKNOWN','CLAIMED')),false) AS unresolved
                                 FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s AND '''
                             + chargeable_attempt('a'), (eid,)).fetchone()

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
            if state == 'BLOCKED_CONFIG' and reason.startswith('AUTO_'):
                c.execute('UPDATE auto_episode_runs SET stopped_reason=%s WHERE episode_id=%s', (reason, eid))
            c.execute('INSERT INTO episode_events(episode_id,event,details) VALUES (%s,%s,%s)',
                      (eid, 'LIVE_BLOCKED', Jsonb({'state': state, 'reason': reason})))
            return state

    def reserve_live_operation(self, eid, action, reservation=0):
        with connect(self.url) as c:
            ep = c.execute('SELECT * FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
            auto = c.execute('SELECT cancel_requested,expires_at>clock_timestamp() AS unexpired FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()
            if auto and (auto['cancel_requested'] or not auto['unexpired']):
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
                             VALUES (%s,%s,'IN_FLIGHT','live',%s)""", (eid, action, reservation))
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
            auto = c.execute('SELECT cancel_requested FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()
            exception = self.final_qc_recovery_decision(eid, ep['revision']) if ep['provider'] == 'live' and not auto else None
            usage = c.execute('''SELECT sum(cost_usd) AS total,
                                 bool_or(cost_unknown AND NOT (name='final_qc' AND %s)) AS unknown
                                 FROM operations WHERE episode_id=%s''', (bool(exception), eid)).fetchone()
            status = next_status
            if usage['unknown'] or usage['total'] >= ep['budget_usd']:
                status = 'BLOCKED_COST'
            if content_block:
                status = 'BLOCKED_CONTENT'
            if auto and auto['cancel_requested'] and not usage['unknown']:
                status = 'CANCELLED'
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
