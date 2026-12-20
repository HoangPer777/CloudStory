"""Real live control path on isolated DB with transport fakes; zero external model calls."""
import hashlib
import asyncio
import io
import json
import unittest
import zipfile
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch, AsyncMock
from uuid import uuid4

from PIL import Image
from fastapi.testclient import TestClient
from cloudstory.config import Settings
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Repository, Conflict
from cloudstory.providers.openrouter import ProviderResult, OpenRouterError
from cloudstory.providers.live_budget import MODE
from cloudstory.rendering.storage import Storage
from cloudstory.evaluation.live_qc import VERSION, TEXT_VERSION, STORY_AXES, IMAGE_AXES
from psycopg.types.json import Jsonb
from cloudstory.workflows.activities import pipeline_step, process_generation_request, mock_story
from cloudstory.workflows.live import run_live_attempt
from cloudstory.persistence.control import record_final_qc_413_evidence
from cloudstory.workflows.worker import dispatch_once
import cloudstory.api as api_module
from test_generation_workflow import require_mock_test_settings


class LiveControlTests(unittest.TestCase):
    def setUp(self):
        settings = Settings.load()
        require_mock_test_settings(settings)
        self.repo = Repository(settings.database_url)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.key = 'test-only-' + uuid4().hex
        self.fingerprint = hashlib.sha256(self.key.encode()).hexdigest()
        self.settings = replace(settings, live_enabled=True, media_root=self.temp.name,
                                openrouter_key_fingerprint=self.fingerprint)
        self.auth = ('owner', settings.review_token)
        self.ids = []
        self.theme = 'Live boundary fixture ' + uuid4().hex
        self.provider = Mock()
        self.provider.verify_fingerprint.side_effect = lambda value: self.assertEqual(value, self.fingerprint)
        self.provider.generate_story.return_value = ProviderResult(json.dumps(mock_story(self.theme), ensure_ascii=False),
                                                                  None, .002, 'test-story-' + uuid4().hex, 'stop')
        image = io.BytesIO()
        Image.new('RGB', (512, 768), '#EEDFC8').save(image, format='PNG')
        self.provider.generate_panel.side_effect = lambda *args: ProviderResult(
            image.getvalue(), 'image/png', .03, 'test-image-' + uuid4().hex)
        self.provider.review.side_effect = self.review

    def tearDown(self):
        with connect(self.repo.url) as c:
            for eid in self.ids:
                c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s', (eid,))

    def review(self, instruction, evidence, images):
        value = json.loads(evidence)
        stage, sequence = value['stage'], value['sequence']
        if stage != 'story':
            self.assertGreaterEqual(len(images), 2)
        axes = STORY_AXES if stage == 'story' else IMAGE_AXES
        report = {'schema_version': VERSION, 'stage': stage, 'sequence': sequence,
                  'hard_fail': False, 'uncertain': False, 'scores': {axis: 18 if stage == 'story' else 3.8 for axis in axes},
                  'evidence': [{'sequence': n, 'note': 'Fixture observation'}
                               for n in ([sequence] if stage == 'panel' else range(1, 6))], 'defects': []}
        if stage != 'story' and value.get('image_text_mode') == 'model_bubbles':
            report['schema_version'] = TEXT_VERSION
            selected = value['story']['panels'] if stage == 'final' else [value['story']['panels'][sequence-1]]
            report['transcriptions'] = [{'sequence': p['sequence'],
                                        'text': '\n'.join(line['text'] for line in p['dialogue'])} for p in selected]
        return ProviderResult(json.dumps(report), None, .001, 'test-qc-' + uuid4().hex, 'stop')

    def create(self, grant=True):
        row = self.repo.create_generation_story(uuid4().hex, self.theme, self.settings.canon_root, 'live')
        eid = str(row['id'])
        self.ids.append(eid)
        if grant:
            self.repo.create_live_grant(eid, 1, '.50', datetime.now(timezone.utc) + timedelta(hours=1), self.fingerprint)
        return eid, str(self.repo.story_generation_request(eid)['id'])

    def request(self, rid):
        with patch('cloudstory.config.Settings.load', return_value=self.settings), \
                patch('cloudstory.workflows.live.OpenRouterClient', return_value=self.provider):
            for _ in range(4):
                result = process_generation_request(rid)
                if result != 'WAITING':
                    return result
        self.fail('Request did not finish')

    def approve(self, eid, kind):
        row = self.repo.get(eid)
        artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
        self.repo.approve(eid, kind, row['revision'], artifact['sha256'])

    def test_missing_grant_or_fingerprint_sends_nothing(self):
        eid, _ = self.create(grant=False)
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider, 'story'), 'WAITING')
        self.provider.generate_story.assert_not_called()
        self.repo.create_live_grant(eid, 1, '.5', datetime.now(timezone.utc) + timedelta(hours=1), self.fingerprint)
        self.provider.verify_fingerprint.side_effect = ValueError('wrong fingerprint')
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider, 'story'), 'BLOCKED_CONFIG')
        self.provider.generate_story.assert_not_called()
        self.assertEqual(self.repo.get(eid)['operations'], [])

    def test_one_call_can_cross_stop_threshold_but_no_qc_or_image_follows(self):
        eid, rid = self.create()
        original = self.provider.generate_story.return_value
        self.provider.generate_story.return_value = replace(original, cost_usd=.60)
        self.assertEqual(self.request(rid), 'BLOCKED_COST')
        self.assertEqual(float(self.repo.live_spending(eid)['spent']), .60)
        self.assertFalse(self.repo.live_spending(eid)['unresolved'])
        self.provider.review.assert_not_called()
        self.provider.generate_panel.assert_not_called()
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider, 'story'), 'BLOCKED_COST')
        self.provider.generate_story.assert_called_once()

    def test_story_qc_failure_blocks_owner_approval_and_images(self):
        eid, rid = self.create()
        normal = self.review

        def fail(*args):
            result = normal(*args)
            report = json.loads(result.content)
            report['uncertain'] = True
            return replace(result, content=json.dumps(report))

        self.provider.review.side_effect = fail
        self.assertEqual(self.request(rid), 'BLOCKED_CONTENT')
        with self.assertRaises(Conflict):
            self.approve(eid, 'story')
        with self.assertRaises(Conflict):
            self.repo.create_panel_generation(eid, 1, uuid4().hex)
        self.provider.generate_panel.assert_not_called()

    def test_truncated_paid_story_remains_blocked_with_known_cost_and_no_image_purchase(self):
        eid, rid = self.create()
        self.provider.generate_story.return_value = replace(
            self.provider.generate_story.return_value, content='{"panels":[', finish_reason='length')
        self.assertEqual(self.request(rid), 'BLOCKED_CONTENT')
        self.assertEqual(float(self.repo.live_spending(eid)['spent']), .002)
        self.assertFalse(self.repo.live_spending(eid)['unresolved'])
        self.assertEqual(self.repo.get(eid)['operations'][0]['outcome'], 'COMPLETED')
        self.assertTrue(any(a['kind'] == 'story_invalid' for a in self.repo.get(eid)['artifacts']))
        self.provider.review.assert_not_called()
        self.provider.generate_panel.assert_not_called()

    def test_legacy_path_and_live_batch_cannot_bypass_l2_or_per_image_stop(self):
        eid, _ = self.create()
        with self.assertRaisesRegex(Conflict, 'L2'):
            self.repo.pipeline_action(eid)
        with self.assertRaisesRegex(Conflict, 'individual panel'):
            self.repo.create_panel_batch_generation(eid, uuid4().hex)

    def boundary(self, eid, store, generate):
        binding = self.repo.live_grant(eid, 1)['steps']['story']
        return run_live_attempt(self.repo.url, store, eid, 1, 'story', binding, '.5', {'prompt': 'fixed'}, generate)

    def test_settled_receipt_replay_never_resends(self):
        eid, _ = self.create()
        store = Storage(self.temp.name)
        generate = Mock(return_value=self.provider.generate_story.return_value)
        first = self.boundary(eid, store, generate)
        second = self.boundary(eid, store, generate)
        self.assertEqual(first[0], 'SETTLED')
        self.assertEqual(second[1].content, first[1].content)
        generate.assert_called_once()

    def test_changed_receipt_cannot_restore_a_settled_projection(self):
        eid, _ = self.create()
        store = Storage(self.temp.name)
        generate = Mock(return_value=self.provider.generate_story.return_value)
        self.assertEqual(self.boundary(eid, store, generate)[0], 'SETTLED')
        path = next((Path(self.temp.name) / eid).glob('*-receipt.json'))
        payload = json.loads(path.read_text())
        payload['request_id'] = 'test-forged-id'
        path.write_text(json.dumps(payload), encoding='utf-8')
        with self.assertRaisesRegex(Conflict, 'receipt input mismatch'):
            self.boundary(eid, store, generate)
        generate.assert_called_once()

    def test_timeout_and_missing_receipt_never_resend(self):
        eid, _ = self.create()
        store = Storage(self.temp.name)
        generate = Mock(side_effect=TimeoutError('fake transport'))
        self.assertEqual(self.boundary(eid, store, generate)[0], 'UNKNOWN')
        self.assertEqual(self.boundary(eid, store, generate)[0], 'UNKNOWN')
        generate.assert_called_once()
        self.assertTrue(self.repo.live_spending(eid)['unresolved'])
        with self.assertRaises(Conflict):
            self.repo.abandon_episode(eid, 1, 'Must retain unknown attempt')

    def test_provider_http_status_is_preserved_without_body_or_resend(self):
        eid, _ = self.create()
        store = Storage(self.temp.name)
        generate = Mock(side_effect=OpenRouterError('sensitive provider body must not persist', status_code=413))
        self.assertEqual(self.boundary(eid, store, generate)[0], 'UNKNOWN')
        self.assertEqual(self.boundary(eid, store, generate)[0], 'UNKNOWN')
        generate.assert_called_once()
        with connect(self.repo.url) as c:
            row = c.execute('SELECT a.evidence FROM l2_current a JOIN l2_intents i USING(intent_id) '
                            'WHERE i.episode_id=%s AND i.step=%s', (eid, 'story')).fetchone()
        self.assertEqual(row['evidence'], {'error_type': 'OpenRouterError', 'http_status': 413})
        self.assertTrue(self.repo.live_spending(eid)['unresolved'])

    def test_missing_usage_is_preserved_but_not_settled_as_zero(self):
        eid, _ = self.create()
        store = Storage(self.temp.name)
        generate = Mock(return_value=replace(self.provider.generate_story.return_value, cost_usd=None))
        self.assertEqual(self.boundary(eid, store, generate)[0], 'UNKNOWN')
        self.assertEqual(self.boundary(eid, store, generate)[0], 'UNKNOWN')
        generate.assert_called_once()
        receipts = list((Path(self.temp.name) / eid).glob('*-receipt.json'))
        self.assertEqual(len(receipts), 1)
        self.assertIsNone(json.loads(receipts[0].read_text())['cost'])

    def unknown_final_qc(self, status_code=None):
        eid, _ = self.create()
        binding = self.repo.live_grant(eid, 1)['steps']['final_qc']
        generate = Mock(side_effect=OpenRouterError('private body must not be recorded', status_code=status_code))
        result = run_live_attempt(self.repo.url, Storage(self.temp.name), eid, 1, 'final_qc',
                                 binding, '.5', {'manifest_sha': 'fixed'}, generate)
        self.assertEqual(result[0], 'UNKNOWN')
        with connect(self.repo.url) as c:
            item = c.execute('SELECT i.input_sha,c.fence,c.state,c.amount,c.evidence FROM l2_intents i '
                             'JOIN l2_current c USING(intent_id) WHERE i.episode_id=%s AND i.step=%s',
                             (eid, 'final_qc')).fetchone()
        return eid, binding, generate, item

    def test_record_413_evidence_is_idempotent_without_settlement_or_retry(self):
        eid, binding, generate, item = self.unknown_final_qc()
        before = self.repo.get(eid)
        args = (self.repo.url, eid, 1, item['input_sha'], item['fence'], 'gen-test-final-rejected')
        first = record_final_qc_413_evidence(*args, owner_confirmed=True)
        second = record_final_qc_413_evidence(*args, owner_confirmed=True)
        self.assertFalse(first['existing'])
        self.assertTrue(second['existing'])
        self.assertEqual(first['event_id'], second['event_id'])
        self.assertEqual(self.repo.get(eid), before)
        with connect(self.repo.url) as c:
            current = c.execute('SELECT i.input_sha,c.fence,c.state,c.amount,c.evidence FROM l2_intents i '
                                'JOIN l2_current c USING(intent_id) WHERE i.episode_id=%s AND i.step=%s',
                                (eid, 'final_qc')).fetchone()
            events = c.execute("SELECT actor,details FROM l2_events WHERE episode_id=%s AND kind='DECISION'", (eid,)).fetchall()
        self.assertEqual(current, item)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['actor'], 'owner')
        self.assertIsNone(events[0]['details']['cost_usd'])
        self.assertEqual(events[0]['details']['cost_status'], 'UNRESOLVED')
        self.assertFalse(events[0]['details']['retry_authorized'])
        self.assertNotIn('private body', json.dumps(events))
        self.assertEqual(run_live_attempt(self.repo.url, Storage(self.temp.name), eid, 1, 'final_qc',
                         binding, '.5', {'manifest_sha': 'fixed'}, generate)[0], 'UNKNOWN')
        generate.assert_called_once()
        self.assertTrue(self.repo.live_spending(eid)['unresolved'])

    def test_record_413_evidence_refuses_unconfirmed_stale_or_conflicting_input(self):
        eid, _, _, item = self.unknown_final_qc(413)
        args = [self.repo.url, eid, 1, item['input_sha'], item['fence'], 'gen-test-final-rejected']
        for confirmation in (False, 1, 'yes'):
            with self.assertRaises(Conflict):
                record_final_qc_413_evidence(*args, owner_confirmed=confirmation)
        for index, value in ((2, 2), (2, '1'), (3, '0' * 64), (4, uuid4()), (5, 'not-a-generation')):
            changed = list(args); changed[index] = value
            with self.assertRaises(Conflict):
                record_final_qc_413_evidence(*changed, owner_confirmed=True)
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute("SELECT count(*) AS n FROM l2_events WHERE episode_id=%s AND kind='DECISION'", (eid,)).fetchone()['n'], 0)
        record_final_qc_413_evidence(*args, owner_confirmed=True)
        args[5] = 'gen-conflicting-generation'
        with self.assertRaises(Conflict):
            record_final_qc_413_evidence(*args, owner_confirmed=True)

    def test_record_413_evidence_refuses_other_http_failure(self):
        eid, _, _, item = self.unknown_final_qc(429)
        with self.assertRaises(Conflict):
            record_final_qc_413_evidence(self.repo.url, eid, 1, item['input_sha'], item['fence'],
                                         'gen-test-rejected', owner_confirmed=True)

    def test_record_413_evidence_refuses_non_final_attempt(self):
        other, _ = self.create()
        self.boundary(other, Storage(self.temp.name), Mock(side_effect=OpenRouterError('error', status_code=413)))
        with connect(self.repo.url) as c:
            story = c.execute('SELECT i.input_sha,c.fence FROM l2_intents i JOIN l2_current c USING(intent_id) '
                              'WHERE i.episode_id=%s AND i.step=%s', (other, 'story')).fetchone()
        with self.assertRaises(Conflict):
            record_final_qc_413_evidence(self.repo.url, other, 1, story['input_sha'], story['fence'],
                                         'gen-story-not-final', owner_confirmed=True)

    def test_db_projection_failure_recovers_from_receipt_without_another_purchase(self):
        eid, _ = self.create()
        with patch.object(self.repo, 'settle', side_effect=OSError('lost projection')):
            with self.assertRaises(OSError):
                pipeline_step(eid, self.repo, self.settings, self.provider, 'story')
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider, 'story'), 'STORY_QC_PENDING')
        self.provider.generate_story.assert_called_once()
        self.assertEqual(len(self.repo.get(eid)['operations']), 1)

    def test_http_story_and_five_panels_qc_final_approval_and_zip(self):
        with patch.object(api_module, 'settings', self.settings), TestClient(api_module.app) as client:
            response = client.post('/api/v1/stories/generate', auth=self.auth,
                headers={'Idempotency-Key': uuid4().hex}, json={'theme': self.theme, 'mode': 'live'})
            self.assertEqual(response.status_code, 202, response.text)
            eid, rid = response.json()['episode_id'], response.json()['request_id']
            self.ids.append(eid)
            grant = client.post(f'/api/v1/episodes/{eid}/live-grant', auth=self.auth, json={
                'revision': 1, 'confirm_live': True, 'data_consent': True, 'budget_mode': MODE, 'stop_usd': '.50',
                'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()})
            self.assertEqual(grant.status_code, 200, grant.text)
            self.assertEqual(self.request(rid), 'COMPLETE')
            self.assertEqual(self.provider.review.call_count, 1)
            self.provider.generate_panel.assert_not_called()
            for kind in ('story', 'reference'):
                self.approve(eid, kind)
            for sequence in range(1, 6):
                response = client.post(f'/api/v1/episodes/{eid}/panels/{sequence}/generate-with-dialogue',
                                       auth=self.auth, headers={'Idempotency-Key': uuid4().hex}, json={'confirm_live': True})
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual(self.request(response.json()['request_id']), 'COMPLETE')
                self.assertEqual(self.provider.generate_panel.call_count, sequence)
                if sequence == 1:
                    self.approve(eid, 'anchor')
            self.assertEqual(self.repo.get(eid)['status'], 'REVIEW_READY')
            response = client.post(f'/api/v1/episodes/{eid}/finalize', auth=self.auth, json={'revision': 1})
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'FINAL_QC_PENDING')
            self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'AWAITING_FINAL_APPROVAL')
            with self.assertRaises(Conflict):
                self.repo.approve(eid, 'final', 1, '0' * 64)
            self.approve(eid, 'final')
            self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'COMPLETE')
            row = self.repo.get(eid)
            manifest = next(a['content'] for a in row['artifacts'] if a['kind'] == 'final')
            self.assertTrue(all(p['raw']['sha256'] == p['rendered']['sha256'] for p in manifest['panels']))
            self.assertAlmostEqual(manifest['usage']['reported_cost_usd'], .159)
            self.assertAlmostEqual(float(self.repo.live_spending(eid)['spent']), .159)
            blob = next(a['content']['blob'] for a in row['artifacts'] if a['kind'] == 'bundle')
            with zipfile.ZipFile(io.BytesIO(Storage(self.temp.name).read(eid, blob))) as archive:
                self.assertEqual(len([n for n in archive.namelist() if n.endswith('.png')]), 5)
                self.assertEqual(json.loads(archive.read('manifest.json'))['publication'], 'NOT_PUBLISHED')
            self.assertEqual(self.provider.generate_story.call_count, 1)
            self.assertEqual(self.provider.generate_panel.call_count, 5)
            self.assertEqual(self.provider.review.call_count, 7)

    def raw_parent(self):
        eid, rid = self.create()
        legacy = self.repo.live_grant(eid, 1)
        legacy['image_text_mode'] = 'caption_band'
        for binding in legacy['steps'].values():
            binding.pop('image_text_mode', None)
        with connect(self.repo.url) as c:
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,1,'GRANT','fixture',%s)",
                      (eid, Jsonb(legacy)))
        self.assertEqual(self.request(rid), 'COMPLETE')
        self.approve(eid, 'story'); self.approve(eid, 'reference')
        request = self.repo.create_panel_generation(eid, 1, uuid4().hex)['request']
        normal = self.review

        def malformed(*args):
            result = normal(*args)
            if json.loads(args[1])['stage'] == 'panel':
                return replace(result, content=result.content + '\n": []}', finish_reason='length')
            return result

        self.provider.review.side_effect = malformed
        self.assertEqual(self.request(str(request['id'])), 'BLOCKED_CONTENT')
        self.provider.review.side_effect = normal
        return eid

    def rejected_final_set(self):
        eid, rid = self.create()
        self.assertEqual(self.request(rid), 'COMPLETE')
        self.approve(eid, 'story'); self.approve(eid, 'reference')
        for sequence in range(1, 6):
            request = self.repo.create_panel_generation(eid, sequence, 'dialogue:' + uuid4().hex,
                                                        include_dialogue=True)['request']
            self.assertEqual(self.request(str(request['id'])), 'COMPLETE')
            if sequence == 1:
                self.approve(eid, 'anchor')
        self.repo.queue_live_finalize(eid, 1)
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'FINAL_QC_PENDING')
        self.provider.review.side_effect = OpenRouterError('suppressed', status_code=413)
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'UNKNOWN')
        self.provider.review.side_effect = self.review
        with connect(self.repo.url) as c:
            item = c.execute("SELECT i.input_sha,a.fence,a.amount,a.evidence FROM l2_intents i JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.step='final_qc'", (eid,)).fetchone()
        row = self.repo.get(eid)
        self.provider.key_metadata.return_value = {'usage': 1}
        body = {'revision': 1, 'source_input_sha256': item['input_sha'], 'source_fence': str(item['fence']),
                'generation_id': 'gen-rejected-final-413', 'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                'key_usage_before': '1', 'trial_spent_before': str(sum(op['cost_usd'] for op in row['operations'])),
                'confirm_paid': True, 'accept_unresolved_source_cost': True, 'confirm_inspected_413': True}
        return eid, item, body

    def test_one_owner_413_recovery_dispatch_qc_g4_and_zip_preserves_unknown_history(self):
        eid, source, body = self.rejected_final_set()
        before = self.repo.get(eid)
        url = f'/api/v1/episodes/{eid}/final-qc-recovery'
        headers = {'Idempotency-Key': 'recovery-once'}
        with patch.object(api_module, 'settings', self.settings), TestClient(api_module.app) as client:
            response = client.post(url, auth=self.auth, headers=headers, json=body)
            self.assertEqual(response.status_code, 202, response.text)
            workflow_id = response.json()['workflow_id']
            duplicate = client.post(url, auth=self.auth, headers=headers, json=body)
            self.assertEqual(duplicate.status_code, 200, duplicate.text)
            self.assertEqual(duplicate.json()['workflow_id'], workflow_id)
            conflict = client.post(url, auth=self.auth, headers={'Idempotency-Key': 'another'}, json=body)
            self.assertEqual(conflict.status_code, 409)
        self.assertFalse(self.repo.reserve_episode_dispatch(eid, before['workflow_id']))
        self.repo.delivered(eid, before['workflow_id'])
        self.assertTrue(any(str(p['id']) == eid for p in self.repo.pending()))
        pending = Mock()
        pending.pending.return_value = [{'id': eid, 'workflow_id': workflow_id}]
        pending.reserve_episode_dispatch.side_effect = self.repo.reserve_episode_dispatch
        pending.delivered.side_effect = self.repo.delivered
        pending.pending_generation_requests.return_value = []
        temporal = Mock(start_workflow=AsyncMock())
        asyncio.run(dispatch_once(temporal, self.settings, pending))
        asyncio.run(dispatch_once(temporal, self.settings, pending))
        self.assertEqual(temporal.start_workflow.await_count, 1)
        self.assertEqual(temporal.start_workflow.call_args.kwargs['id'], workflow_id)
        reviews_before = self.provider.review.call_count
        status = pipeline_step(eid, self.repo, self.settings, self.provider)
        with connect(self.repo.url) as c:
            recovery_ledger = c.execute("SELECT a.state,a.evidence FROM l2_intents i JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.step='final_recovery_qc'", (eid,)).fetchall()
        self.assertEqual(status, 'AWAITING_FINAL_APPROVAL', recovery_ledger)
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'AWAITING_FINAL_APPROVAL')
        self.assertEqual(self.provider.review.call_count, reviews_before + 1)
        with connect(self.repo.url) as c:
            unchanged = c.execute("SELECT a.state,a.fence,a.amount,a.evidence FROM l2_intents i JOIN l2_current a USING(intent_id) WHERE i.episode_id=%s AND i.step='final_qc'", (eid,)).fetchone()
        self.assertEqual(unchanged['state'], 'UNKNOWN')
        for field in ('fence', 'amount', 'evidence'):
            self.assertEqual(unchanged[field], source[field])
        row = self.repo.get(eid)
        self.assertEqual(next(op for op in row['operations'] if op['name'] == 'final_qc'), next(op for op in before['operations'] if op['name'] == 'final_qc'))
        artifacts = {a['kind']: a for a in row['artifacts']}
        self.assertNotIn('bundle', artifacts)
        self.assertTrue(artifacts['final']['content']['usage']['cost_unknown'])
        self.assertTrue(all(p['raw']['sha256'] == p['rendered']['sha256'] for p in artifacts['final']['content']['panels']))
        self.assertFalse(self.repo.live_spending(eid)['unresolved'])
        with self.assertRaises(Conflict):
            self.repo.approve(eid, 'final', 1, '0' * 64)
        self.approve(eid, 'final')
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'COMPLETE')
        row = self.repo.get(eid)
        blob = next(a['content']['blob'] for a in row['artifacts'] if a['kind'] == 'bundle')
        with zipfile.ZipFile(io.BytesIO(Storage(self.temp.name).read(eid, blob))) as archive:
            self.assertEqual(len([n for n in archive.namelist() if n.endswith('.png')]), 5)
            self.assertTrue(json.loads(archive.read('manifest.json'))['usage']['cost_unknown'])
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.generate_panel.call_count, 5)

    def test_recovery_requires_owner_strict_consent_and_unchanged_source(self):
        eid, _, body = self.rejected_final_set()
        url = f'/api/v1/episodes/{eid}/final-qc-recovery'
        headers = {'Idempotency-Key': 'recovery-once'}
        with patch.object(api_module, 'settings', replace(self.settings, local_no_auth=True)), \
                TestClient(api_module.app, base_url='http://localhost') as client:
            self.assertEqual(client.post(url, headers=headers, json=body).status_code, 401)
            for field in ('confirm_paid', 'accept_unresolved_source_cost', 'confirm_inspected_413'):
                self.assertEqual(client.post(url, auth=self.auth, headers=headers, json={**body, field: 1}).status_code, 422)
            self.assertEqual(client.post(url, auth=self.auth, headers=headers, json={**body, 'source_input_sha256': '0' * 64}).status_code, 409)
            self.assertEqual(client.post(url, auth=self.auth, headers=headers, json={**body, 'trial_spent_before': '.01'}).status_code, 409)
        self.assertEqual(self.repo.get(eid)['status'], 'UNKNOWN')
        self.assertTrue(self.repo.live_spending(eid)['unresolved'])

    def test_recovery_billing_change_sends_no_paid_call_and_does_not_retry(self):
        eid, _, body = self.rejected_final_set()
        with patch.object(api_module, 'settings', self.settings), TestClient(api_module.app) as client:
            response = client.post(f'/api/v1/episodes/{eid}/final-qc-recovery', auth=self.auth,
                                   headers={'Idempotency-Key': 'recovery-once'}, json=body)
            self.assertEqual(response.status_code, 202, response.text)
        self.provider.key_metadata.return_value = {'usage': 2}
        count = self.provider.review.call_count
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'UNKNOWN')
        self.assertEqual(pipeline_step(eid, self.repo, self.settings, self.provider), 'UNKNOWN')
        self.assertEqual(self.provider.review.call_count, count)
        self.assertTrue(self.repo.live_spending(eid)['unresolved'])

    def fork(self, source, key=None):
        row = self.repo.get(source)
        artifacts = {a['kind']: a for a in row['artifacts']}
        result = self.repo.fork_image_dialogue(source, 1, artifacts['story']['sha256'],
                    artifacts['reference']['sha256'], key or uuid4().hex, self.temp.name, self.fingerprint)
        eid = result['episode_id']
        if eid not in self.ids:
            self.ids.append(eid)
        return result

    def test_image_mode_fork_keeps_source_costs_and_story_without_repurchase(self):
        source = self.raw_parent()
        before = self.repo.get(source)
        before_story_calls = self.provider.generate_story.call_count
        key = uuid4().hex
        result = self.fork(source, key)
        eid = result['episode_id']
        self.assertEqual(self.fork(source, key)['episode_id'], eid)
        self.assertEqual(self.repo.get(source), before)
        child = self.repo.get(eid)
        self.assertEqual(len(child['approvals']), 2)
        self.assertEqual(self.repo.current_live_slot()['episode_id'], eid)
        self.assertAlmostEqual(float(child['budget_usd']), .466)
        self.assertEqual(float(self.repo.live_grant(eid, 1)['month_cap']), .5)
        with self.assertRaisesRegex(Conflict, 'Image text mode'):
            self.repo.create_panel_generation(eid, 1, uuid4().hex)
        request = self.repo.create_panel_generation(eid, 1, 'dialogue:' + uuid4().hex, include_dialogue=True)['request']
        self.assertEqual(self.request(str(request['id'])), 'COMPLETE')
        self.assertEqual(self.provider.generate_story.call_count, before_story_calls)
        prompt = self.provider.generate_panel.call_args.args[0]
        self.assertIn('EXACT APPROVED DIALOGUE', prompt)
        self.assertIn('Fixture.', prompt)
        self.assertTrue(self.repo.live_qc_passed(self.repo.get(eid), 'anchor'))
        self.assertTrue(next(a for a in self.repo.get(eid)['artifacts'] if a['kind'] == 'anchor')['content']['dialogue_in_image'])

    def test_fork_refuses_source_with_unresolved_cost_without_moving_slot(self):
        source = self.raw_parent()
        with connect(self.repo.url) as c:
            c.execute("UPDATE operations SET cost_unknown=true WHERE episode_id=%s AND name='anchor_qc'", (source,))
        with self.assertRaises(Conflict):
            self.fork(source)
        self.assertEqual(self.repo.current_live_slot()['episode_id'], source)
