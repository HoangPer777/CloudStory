"""Isolated PostgreSQL + fixture provider; no real model/key/network calls."""
import io
import json
import os
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
from psycopg.errors import InsufficientPrivilege
from test_generation_workflow import require_mock_test_settings

from cloudstory import api
from cloudstory.config import Settings
from cloudstory.evaluation.auto_policy import TERMINAL, checksum
from cloudstory.persistence.database import connect, migrate
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.providers.openrouter import OpenRouterError
from cloudstory.workflows.activities import AutoFixtureProvider
from cloudstory.workflows.live import auto_pipeline_step


class AutoRunTests(unittest.TestCase):
    def directed_run(self, *, fail_panels=(), bad_story=None, final_uncertain=False, failure='FAIL'):
        body = dict(self.request(), approval_mode='auto_until_final', creative_mode='AUTO', pipeline='2.2',
                    writer_vision=True, panel_references=True, auto_repair=True)
        eid = self.repo.create_auto_run(uuid4().hex, body, self.settings.canon_root)
        self.ids.append(eid)
        fixture = AutoFixtureProvider(eid, body)
        self.provider.generate_story.side_effect = fixture.generate_story
        self.provider.generate_panel.side_effect = fixture.generate_panel
        faults = list(fail_panels)

        def review(*args):
            result = fixture.review(*args)
            report = json.loads(result.content)
            n = report['sequence']
            if report['stage'] == 'story' and self.provider.review.call_count == 1 and bad_story is not None:
                report.update(scores=dict.fromkeys(report['scores'], bad_story),
                              targets=[{'sequence': 5, 'problem': 'Thiếu hành động', 'suggestion': 'Gọi lại chi tiết cũ'}])
            if n and faults and n == faults[0]:
                faults.pop(0)
                report['observations'][0]['result'] = failure
                report['targets'] = [{'sequence': n, 'problem': 'Sai vị trí', 'suggestion': 'UNTRUSTED_REPAIR_INSTRUCTION'}]
                report['defects'] = ['SCENE_MISMATCH']
            if report['stage'] == 'final' and final_uncertain:
                report['observations'][-1]['result'] = 'UNCERTAIN'
            return replace(result, content=json.dumps(report), cost_usd=self.fee)

        self.provider.review.side_effect = review
        return eid

    def reader(self, eid):
        for _ in range(30):
            status = self.step(eid)
            if status == 'AWAITING_FINAL_APPROVAL' or status in TERMINAL:
                break
        row = self.repo.get(eid)
        info = [(a['kind'], a['content'].get('error_type')) for a in row['artifacts']]
        self.assertEqual(status, 'AWAITING_FINAL_APPROVAL', (row['auto_run'], info))
        return row, {a['kind']: a for a in row['artifacts']}

    def test_v22_monitor_reads_one_snapshot_across_a_concurrent_commit(self):
        eid = self.directed_run()
        before = self.repo.get(eid)
        with connect(self.repo.url) as reader, patch('cloudstory.persistence.repository.connect') as opening:
            def read(query, *params):
                cursor = reader.execute(query, *params)
                if 'FROM episodes WHERE id=' in query:
                    # Commit on independent connections between reading the header and the run.
                    opening.side_effect = connect
                    self.repo.cancel_auto_run(eid, 'Cancel during monitor read')
                return cursor

            opening.return_value.__enter__.return_value.execute.side_effect = read
            during = self.repo.get(eid)
        self.assertEqual(during, before)
        after = self.repo.get(eid)
        self.assertEqual((after['status'], after['current_stage']), ('CANCELLED', 'CANCELLED'))
        self.assertTrue(after['auto_run']['cancel_requested'])
        self.provider.generate_story.assert_not_called()

    def test_v22_one_live_canary_with_offline_transport_and_separate_ledger(self):
        self._live_canary(recover=False)

    def test_v22_revalidate_story_once_without_repeating_paid_calls(self):
        self._live_canary(recover=True)

    def test_v22_owner_live_independent_during_dispatch_and_review(self):
        self._live_canary(recover=False, owner_live=True)

    def test_v22_silent_panel_owner_resume_preserves_receipts(self):
        self._live_canary(recover=False, owner_live=True, silent=True)

    def _live_canary(self, *, recover, owner_live=False, silent=False):
        from cloudstory.evaluation import auto_policy
        from cloudstory.story.series_pack import SERIES

        key = 'fixture-' + uuid4().hex
        body = {**self.request('live'), 'approval_mode': 'auto_until_final', 'creative_mode': 'AUTO',
                'pipeline': '2.2', 'writer_vision': True, 'panel_references': True, 'auto_repair': True,
                'canary_id': key}
        url = '/api/v2/episodes/run'
        fixture_canary = key
        if owner_live:
            key = str(uuid4())
            del body['canary_id']
            body.update(live_profile='owner-v2.2', creative_mode='DUAL_TIMELINE')
        with patch.object(auto_policy, 'CANARY_ID', fixture_canary), patch.object(api, 'settings', self.settings), \
                patch.dict(auto_policy.CANARY_WRITERS, {fixture_canary: ('openai/gpt-6.1-terra', 'openai')}), \
                TestClient(api.app) as client:
            def start(token, data):
                return client.post(url, auth=self.auth, headers={'Idempotency-Key': token}, json=data)

            for change in ({'confirm_paid': False}, {'data_consent': False}, {'accept_soft_overrun': False},
                           {'canary_id': 'other'}, {'canary_id': auto_policy.PREVIOUS_CANARY_ID},
                           {'mode': 'mock'}, {'stop_usd': '.51'}, {'pipeline': None}):
                self.assertEqual(start(key, {**body, **change}).status_code, 422)
            previous = {**body, 'canary_id': auto_policy.PREVIOUS_CANARY_ID, 'creative_mode': 'AUTO'}
            previous.pop('live_profile', None)
            historical_policy = auto_policy.policy_snapshot(previous, 'a' * 64, 'b' * 64)
            self.assertNotIn('writer_model', historical_policy)
            self.assertTrue(auto_policy.matches_snapshot(previous, historical_policy))
            self.assertEqual(start(uuid4().hex, body).status_code, 422 if owner_live else 409)
            result = start(key, body)
            self.assertEqual(result.status_code, 202, result.text)
            eid = result.json()['episode_id']
            self.ids.append(eid)
            self.assertEqual(start(key, body).json()['episode_id'], eid)
            self.assertEqual(start(key, {**body, 'theme': 'Other'}).status_code, 409)
            fixture = AutoFixtureProvider(eid, body)
            for method in ('generate_story', 'generate_panel', 'review'):
                def send(*args, fn=getattr(fixture, method), **kwargs):
                    if fn.__name__ == 'generate_story':
                        if owner_live:
                            parallel = dict(body, theme='Parallel ' + key)
                            other = start(str(uuid4()), parallel)
                            self.assertEqual(other.status_code, 202, other.text)
                            second = other.json()['episode_id']
                            self.ids.append(second)
                            provider = Mock(wraps=self.provider)
                            def parallel_story(*args, **kwargs):
                                from cloudstory.persistence.control import account_usage
                                usage = account_usage(self.repo.url, self.settings.openrouter_key_fingerprint,
                                                      strict=True, auto_v2=True)
                                self.assertEqual(usage['spent'], 1)
                                self.assertTrue(usage['in_flight'])
                                draft = AutoFixtureProvider(second, parallel).generate_story(
                                    *args, reference=kwargs['reference'])
                                package = json.loads(draft.content)
                                package['story']['title'] += ' ' + second[-12:]
                                return replace(draft, content=json.dumps(package, ensure_ascii=False), cost_usd=.001)
                            provider.generate_story.side_effect = parallel_story
                            for _ in range(4):
                                status = auto_pipeline_step(second, self.repo, self.settings, provider)
                                if provider.generate_story.called or status in TERMINAL:
                                    break
                            provider.generate_story.assert_called_once()
                            self.assertEqual(self.repo.get(second)['operations'][0]['outcome'], 'COMPLETED')
                            self.repo.cancel_auto_run(second, 'Independent cancellation')
                        self.assertEqual(kwargs.pop('model'), 'openai/gpt-6.1-terra')
                        self.assertIs(kwargs.pop('canary'), True)
                        result = fn(*args, **kwargs)
                        package = json.loads(result.content)
                        # Unlike mock runs, the live path checks prior titles in the persistent test DB.
                        package['story']['title'] += ' ' + key[-12:]
                        if silent:
                            package['story']['panels'][2]['narration'] = None
                            package['direction']['scenes'][2]['lettering_positions'] = []
                            package['story']['panels'][3]['dialogue'][0]['text'] = 'Tới ca rồi…'
                        return replace(result, content=json.dumps(package, ensure_ascii=False), cost_usd=.001)
                    if silent and fn.__name__ == 'review':
                        result = fn(*args, **kwargs)
                        report = json.loads(result.content)
                        if report['stage'] == 'panel' and report['sequence'] == 3:
                            report['transcriptions'][0]['text'] = 'Invented lyrics'
                        if report['stage'] == 'panel' and report['sequence'] == 4:
                            report['transcriptions'][0]['text'] = 'Tới ca rồi...'
                        return replace(result, content=json.dumps(report, ensure_ascii=False), cost_usd=.001)
                    return replace(fn(*args, **kwargs), cost_usd=.001)
                getattr(self.provider, method).side_effect = send
            if recover:
                self.repo.delivered(eid)
                with patch('cloudstory.workflows.live.validate_qc', side_effect=ValueError('old evidence limit')):
                    self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
                saved = self.repo.get(eid)
                source = checksum({a['kind']: a['sha256'] for a in saved['artifacts']})
                request = dict(revision=1, sha256=source, confirm_paid_resume=True,
                               data_consent=True, accept_soft_overrun=True)
                endpoint = f'/api/v2/episodes/{eid}/recover-story-qc'
                with patch.object(auto_policy, 'STORY_QC_RECOVERY', (eid, 1, source)), \
                        patch.object(api, '_completed_preflight', return_value='test-run'):
                    self.assertEqual(client.post(endpoint, json=request).status_code, 401)
                    self.assertEqual(client.post(endpoint, auth=self.auth,
                                                 json=dict(request, data_consent=False)).status_code, 403)
                    with patch('cloudstory.evaluation.live_qc.validate_qc', return_value=({}, False)):
                        self.assertEqual(client.post(endpoint, auth=self.auth, json=request).status_code, 409)
                    self.assertEqual(self.repo.get(eid)['status'], 'BLOCKED_CONTENT')
                    for existing in (False, True):
                        response = client.post(endpoint, auth=self.auth, json=request)
                        self.assertEqual(response.status_code, 202, response.text)
                        self.assertIs(response.json()['existing'], existing)
                recovered = self.repo.get(eid)
                self.assertEqual(recovered['operations'], saved['operations'])
                self.assertEqual(recovered['auto_run']['expires_at'], saved['auto_run']['expires_at'])
                self.assertIn('story_qc_invalid', {a['kind'] for a in recovered['artifacts']})
            if silent:
                self.repo.delivered(eid)
                self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
                saved = self.repo.get(eid)
                draft = {a['kind']: a for a in saved['artifacts']}
                page = client.get('/auto-run-v2/' + eid, auth=self.auth)
                self.assertIn('id="silent-review"', page.text)
                endpoint = f'/api/v2/episodes/{eid}/confirm-silent-panel'
                request = dict(revision=1, target='panel_03', source_workflow=saved['workflow_id'],
                               sha256=draft['panel_03_draft']['sha256'], qc_sha256=draft['panel_03_draft_qc']['sha256'],
                               confirm_no_text=True, confirm_paid_resume=True, data_consent=True, accept_soft_overrun=True)
                with patch.object(api, '_completed_preflight', return_value='completed-run'):
                    self.assertEqual(client.post(endpoint, json=request).status_code, 401)
                    for field in ('confirm_no_text','data_consent','accept_soft_overrun','confirm_paid_resume'):
                        response = client.post(endpoint, auth=self.auth, json={**request, field: False})
                        self.assertEqual(response.status_code, 403)
                    self.assertEqual(client.post(endpoint, auth=self.auth,
                                                 json=dict(request, sha256='0'*64)).status_code, 409)
                    response = client.post(endpoint, auth=self.auth, json=request)
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(client.post(endpoint, auth=self.auth, json=request).status_code, 409)
                self.assertEqual(self.repo.get(eid)['operations'], saved['operations'])
                self.repo.delivered(eid)
                from cloudstory.evaluation.live_qc import legacy_dialogue
                with patch('cloudstory.evaluation.live_qc.canonical_dialogue', legacy_dialogue):
                    self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
                fourth = self.repo.get(eid)
                drafts = {a['kind']: a for a in fourth['artifacts']}
                endpoint = f'/api/v2/episodes/{eid}/revalidate-ellipsis'
                payload = dict(revision=1, target='panel_04', source_workflow=fourth['workflow_id'],
                               sha256=drafts['panel_04_draft']['sha256'], qc_sha256=drafts['panel_04_draft_qc']['sha256'],
                               confirm_paid_resume=True, data_consent=True, accept_soft_overrun=True)
                with patch.object(api, '_completed_preflight', return_value='fourth-run'):
                    self.assertEqual(client.post(endpoint, json=payload).status_code, 401)
                    self.assertEqual(client.post(endpoint, auth=self.auth, json=dict(payload, data_consent=False)).status_code, 403)
                    self.assertEqual(client.post(endpoint, auth=self.auth, json=dict(payload, qc_sha256='0'*64)).status_code, 409)
                    response = client.post(endpoint, auth=self.auth, json=payload)
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(client.post(endpoint, auth=self.auth, json=payload).status_code, 409)
                self.assertEqual(self.repo.get(eid)['operations'], fourth['operations'])
            row, artifacts = self.reader(eid)
            if silent:
                self.assertEqual(artifacts['panel_04']['sha256'], payload['sha256'])
                self.assertFalse(artifacts['panel_04_draft_qc']['content']['passed'])
                self.assertEqual(artifacts['panel_03']['sha256'], request['sha256'])
                self.assertFalse(artifacts['panel_03_draft_qc']['content']['passed'])
                self.assertEqual(artifacts['panel_03_qc']['content']['silent_review']['actor'], 'owner')
            rules = self.repo.live_grant(eid, 1)
            self.assertEqual((rules['month_cap'], rules['stop_usd']), ('2.00', '0.5'))
            self.assertEqual(auto_policy.AUTO_MONTH_STOP_USD, '1.00')
            self.assertEqual(len(rules['steps']), 17)
            self.assertEqual({s['route'] for s in rules['steps'].values()}, {'openrouter'})
            self.assertEqual({s['model'] for s in rules['steps'].values()},
                             {'openai/gpt-6.1-terra', 'openai/gpt-image-2', 'google/gemini-2.5-flash-lite'})
            self.assertEqual(rules['steps']['story']['provider'], 'openai')
            self.assertEqual(rules['steps']['story_revision'], rules['steps']['story'])
            self.assertEqual(artifacts['story_lineage']['content']['model'], 'openai/gpt-6.1-terra')
            self.assertEqual(rules['steps']['image_revision']['provider'], 'openai')
            self.assertEqual({op['provider'] for op in row['operations']}, {'live'})
            self.assertEqual(artifacts['final']['content']['automation']['execution_route'], 'openrouter')
            self.assertEqual(self.provider.generate_story.call_count, 1)
            self.assertEqual(self.provider.generate_panel.call_count, 5)
            self.assertEqual(self.provider.review.call_count, 7)
            self.assertEqual(client.get(row['reader_url'], auth=self.auth).status_code, 200)
            self.assertIsNone(row['download_url'])
            with connect(self.repo.url) as c:
                records = c.execute('SELECT series,actor FROM l2_memory WHERE item_key=%s',
                                    ('reader:' + eid + ':1',)).fetchall()
            self.assertNotEqual(SERIES, auto_policy.CANARY_SERIES)
            self.assertEqual(records, [{'series': auto_policy.CANARY_SERIES, 'actor': 'policy:live-reader'}])
            other_body = dict(body, theme='Review ' + key, live_profile='owner-v2.2')
            other_body.pop('canary_id', None)
            other = start(str(uuid4()), other_body)
            self.assertEqual(other.status_code, 202, other.text)
            self.ids.append(other.json()['episode_id'])
            self.assertGreaterEqual(self.repo.live_activity()['reviewing'], 1)
            self.assertEqual(self.repo.get(eid)['status'], 'AWAITING_FINAL_APPROVAL')
            if owner_live:
                self.assertEqual(artifacts['story']['content']['timeline_mode'], 'DUAL_TIMELINE')
                policy = self.repo.auto_run(eid)['policy']
                self.assertEqual(policy['live_run_id'], key)
                self.assertNotIn('canary_id', policy)
                approval = client.post(f'/api/v2/episodes/{eid}/approve-final', auth=self.auth,
                                       json={'revision': 1, 'sha256': artifacts['final']['sha256']})
                self.assertEqual(approval.status_code, 202, approval.text)
                self.assertEqual(self.step(eid), 'COMPLETE')
                self.assertNotEqual(self.repo.get(self.ids[-1])['status'], 'COMPLETE')
                self.assertEqual(self.provider.generate_panel.call_count, 5)
                next_run = start(str(uuid4()), dict(body, creative_mode='ADULTHOOD', theme='Another ' + key))
                self.assertEqual(next_run.status_code, 202, next_run.text)
                self.ids.append(next_run.json()['episode_id'])
                self.assertNotEqual(eid, self.ids[-1])

    def test_v22_thirteen_calls_reader_and_late_local_export(self):
        from cloudstory.persistence.control import claim
        from cloudstory.story.series_pack import SERIES
        eid = self.directed_run()
        ctx = self.repo.context(eid)
        self.assertEqual(ctx['snapshot']['art_direction'], 'may-direction/v1')
        self.assertNotIn('mother-design', ctx['snapshot']['unresolved'])
        self.assertEqual(ctx['sources']['series']['assets'], {})
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            reader_url = f'/api/v2/episodes/{eid}/reader.pdf'
            self.assertEqual(client.get(reader_url, auth=self.auth).status_code, 404)
            row, artifacts = self.reader(eid)
            self.assertEqual(row['reader_url'], reader_url)
            self.assertIsNone(row['download_url'])
            self.assertEqual(self.provider.generate_story.call_count, 1)
            self.assertEqual(self.provider.generate_panel.call_count, 5)
            self.assertEqual(self.provider.review.call_count, 7)
            self.assertEqual([len(call.kwargs['anchors']) for call in self.provider.generate_panel.call_args_list],
                             [0, 1, 2, 2, 3])
            self.assertTrue(self.provider.generate_story.call_args.kwargs['reference'].startswith(b'\x89PNG'))
            self.assertEqual(artifacts['direction']['sha256'], artifacts['story_lineage']['content']['direction_sha256'])
            self.assertEqual(len({p['rendered']['sha256'] for p in artifacts['final']['content']['panels']}), 5)
            self.assertEqual(row['panels_qc_complete'], 5)
            self.assertEqual({a['kind'] for a in row['approvals']}, {'reference', 'anchor', 'story'})
            self.assertEqual(self.repo.context(eid), ctx)
            self.assertEqual(client.get(reader_url).status_code, 401)
            self.assertEqual(client.get(f'/episodes/{eid}/artifacts/reader_pdf', auth=self.auth).status_code, 404)
            pdf = client.get(reader_url, auth=self.auth)
            self.assertEqual(pdf.status_code, 200)
            self.assertEqual(pdf.headers['content-type'], 'application/pdf')
            self.assertEqual(pdf.content.count(b'/Type /Page '), 5)
            page = client.get('/auto-run-v2/'+eid, auth=self.auth)
            self.assertIn('id="reader-pdf"', page.text)
            self.assertIn('id="approve"', page.text)
            self.assertNotIn('Tải bộ ZIP', page.text)
            with connect(self.repo.url) as c:
                memory = c.execute('SELECT * FROM l2_memory WHERE series=%s AND item_key=%s',
                                   (SERIES, 'reader:' + eid + ':1')).fetchone()
                self.assertEqual(memory['kind'], 'DRAFT')
                self.assertEqual(memory['payload']['publication'], 'NOT_PUBLISHED')
                self.assertEqual(len(memory['payload']['scenes']), 5)
                self.assertIsNone(c.execute('SELECT 1 FROM story_history WHERE episode_id=%s', (eid,)).fetchone())
            grant = self.repo.live_grant(eid, 1)
            self.assertEqual(len(grant['steps']), 17)
            with self.assertRaises(Conflict):
                claim(self.repo.url, eid, 1, 'story_revision', 'a'*64, '.01', binding=grant['steps']['story_revision'])
            owner_url = self.base.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
            with connect(owner_url) as c:
                c.execute("UPDATE auto_episode_runs SET expires_at=clock_timestamp()-interval '1 day' WHERE episode_id=%s",
                          (eid,))
            self.assertIsNone(self.repo.reserve_live_operation(eid, 'bundle'))
            self.assertIsNone(self.repo.reserve_live_operation(eid, 'image_revision'))
            url = f'/api/v2/episodes/{eid}/approve-final'
            spec = {'revision': 1, 'sha256': artifacts['final']['sha256']}
            with patch.object(self.repo, 'live_grant', side_effect=AssertionError('Must not refresh grant')):
                self.assertEqual(self.step(eid), 'AWAITING_FINAL_APPROVAL')
                for invalid in (dict(spec, revision=2), dict(spec, sha256='0'*64)):
                    self.assertEqual(client.post(url, json=invalid, auth=self.auth).status_code, 409)
                for _ in range(2):
                    self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 202)
                self.assertEqual(self.step(eid), 'COMPLETE')
            self.assertFalse(self.repo.auto_run(eid)['unexpired'])
            self.assertEqual(self.provider.review.call_count, 7)
            self.assertEqual(self.provider.generate_panel.call_count, 5)
            result = self.repo.get(eid)
            zip_response = client.get(result['download_url'], auth=self.auth)
            with zipfile.ZipFile(io.BytesIO(zip_response.content)) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(json.loads(archive.read('manifest.json')), artifacts['final']['content'])
                self.assertEqual(sum(name.endswith('.png') for name in archive.namelist()), 5)
            next_id = self.directed_run()
            memory = self.repo.context(next_id)['snapshot']['series_memory']
            self.assertEqual(memory['avoid_repeating_only'][0]['title'], artifacts['story']['content']['title'])
            self.assertNotIn(artifacts['story']['content']['title'], str(memory['facts_confirmed_by_owner']))
            self.repo.cancel_auto_run(next_id, 'Fixture complete')

    def test_v22_combined_revisions_are_immutable_and_at_most_seventeen_calls(self):
        eid = self.directed_run(fail_panels=[1], bad_story=8)
        row, artifacts = self.reader(eid)
        self.assertEqual(self.provider.generate_story.call_count, 2)
        self.assertEqual(self.provider.generate_panel.call_count, 6)
        self.assertEqual(self.provider.review.call_count, 9)
        self.assertEqual(artifacts['story_lineage']['content']['edited_scenes'], [5])
        self.assertNotEqual(artifacts['story']['sha256'], artifacts['story_draft']['sha256'])
        self.assertNotEqual(artifacts['anchor_draft']['sha256'], artifacts['anchor']['sha256'])
        self.assertEqual(artifacts['anchor']['sha256'], artifacts['image_revision']['sha256'])
        self.assertFalse(artifacts['anchor_draft_qc']['content']['passed'])
        self.assertEqual(artifacts['anchor_qc']['sha256'], artifacts['image_revision_qc']['sha256'])
        self.assertNotIn('repair_only', self.provider.generate_panel.call_args_list[0].args[0])
        self.assertNotIn('UNTRUSTED_REPAIR_INSTRUCTION', self.provider.generate_panel.call_args_list[1].args[0])
        corrected = json.loads(self.provider.generate_panel.call_args_list[1].args[0].split('CURRENT FRAME: ', 1)[1])
        self.assertEqual(corrected['repair_only'], artifacts['image_repair_plan']['content']['conditions'])
        self.assertEqual(artifacts['panel_02']['content']['reference_roles'][1]['sha256'],
                         artifacts['image_revision']['content']['blob']['sha256'])
        self.assertEqual(next(a for a in row['approvals'] if a['kind'] == 'anchor')['sha256'],
                         artifacts['anchor']['sha256'])
        with connect(self.repo.url) as c:
            steps = c.execute('SELECT i.step,a.state FROM l2_intents i JOIN l2_current a USING(intent_id) '
                              'WHERE i.episode_id=%s', (eid,)).fetchall()
            self.assertEqual(len(steps), 17)
            self.assertEqual({s['state'] for s in steps}, {'SETTLED'})

    def test_v22_rethink_and_repair_one_later_scene_only(self):
        eid = self.directed_run(fail_panels=[4, 5], bad_story=7)
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        artifacts = {a['kind']: a['content'] for a in self.repo.get(eid)['artifacts']}
        self.assertEqual(artifacts['story_lineage']['edited_scenes'], [])
        self.assertEqual(artifacts['image_revision']['panel'], 4)
        self.assertEqual(artifacts['panel_04'], artifacts['image_revision'])
        self.assertEqual(artifacts['panel_05_draft']['reference_roles'][-1]['sha256'],
                         artifacts['image_revision']['blob']['sha256'])
        self.assertNotIn('reader_pdf', artifacts)
        self.assertNotIn('panel_05', artifacts)
        self.assertEqual(self.provider.generate_panel.call_count, 6)
        self.assertEqual(self.provider.review.call_count, 8)
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_panel.call_count, 6)

    def test_v22_uncertain_or_second_failure_is_not_an_edit_grant(self):
        eid = self.directed_run(fail_panels=[1], failure='UNCERTAIN')
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_panel.call_count, 1)
        self.provider.reset_mock()
        eid = self.directed_run(fail_panels=[1, 1])
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_panel.call_count, 2)
        self.assertNotIn('anchor', {a['kind'] for a in self.repo.get(eid)['artifacts']})

    def test_v22_unknown_image_repair_is_never_resent(self):
        eid = self.directed_run(fail_panels=[1])
        generate = self.provider.generate_panel.side_effect

        def lost(*args, **kwargs):
            if 'repair_only' in json.loads(args[0].split('CURRENT FRAME: ', 1)[1]):
                raise TimeoutError('Uncertain response')
            return generate(*args, **kwargs)

        self.provider.generate_panel.side_effect = lost
        self.assertEqual(self.drive(eid), 'UNKNOWN')
        self.assertEqual(self.step(eid), 'UNKNOWN')
        self.assertEqual(self.provider.generate_panel.call_count, 2)
        row = self.repo.get(eid)
        self.assertTrue(row['cost_unknown'])
        self.assertEqual([op['name'] for op in row['operations'] if op['outcome'] == 'UNKNOWN'], ['image_revision'])
        self.assertFalse(row['reader_ready'])
        self.assertIsNone(row['download_url'])

    def test_v22_final_uncertainty_does_not_publish_a_reader(self):
        eid = self.directed_run(final_uncertain=True)
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        row = self.repo.get(eid)
        self.assertFalse(row['reader_ready'])
        self.assertNotIn('reader_pdf', {a['kind'] for a in row['artifacts']})
        self.assertEqual(self.provider.generate_panel.call_count, 5)
        self.assertEqual(self.provider.review.call_count, 7)

    def test_v22_budget_prevents_a_repair_even_when_qc_requests_it(self):
        self.fee = .25
        eid = self.directed_run(fail_panels=[1])
        self.assertEqual(self.drive(eid), 'BLOCKED_COST')
        self.assertEqual(self.provider.generate_panel.call_count, 1)
        self.assertEqual(self.provider.review.call_count, 2)

    def test_v22_canon_hold_cannot_turn_into_a_story_revision(self):
        eid = self.directed_run(bad_story=7)
        review = self.provider.review.side_effect

        def fails_canon(*args):
            result = review(*args)
            report = json.loads(result.content)
            next(o for o in report['observations'] if o['id'] == 'canon')['result'] = 'FAIL'
            return replace(result, content=json.dumps(report))

        self.provider.review.side_effect = fails_canon
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.review.call_count, 1)
        self.provider.generate_panel.assert_not_called()
        row = self.repo.get(eid)
        self.assertFalse(row['approvals'])
        kinds = {a['kind'] for a in row['artifacts']}
        self.assertIn('story_draft_qc', kinds)
        self.assertFalse({'story', 'story_revision', 'direction'} & kinds)

    def test_v22_direction_tampering_stops_before_pixels_even_with_rehashed_sidecar(self):
        eid = self.directed_run()
        for _ in range(5):
            self.step(eid)
        get = self.repo.get
        self.assertEqual({a['kind'] for a in get(eid)['approvals']}, {'story', 'reference'})

        def changed(ident):
            row = get(ident)
            direction = next(a for a in row['artifacts'] if a['kind'] == 'direction')
            direction['content']['scenes'][0]['shot'] = 'An unapproved shot'
            direction['sha256'] = checksum(direction['content'])
            return row

        with patch.object(self.repo, 'get', side_effect=changed):
            self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.provider.generate_panel.assert_not_called()
        self.assertEqual(self.provider.review.call_count, 1)

    def test_v22_unchanged_repair_does_not_buy_qc_or_accept_the_failed_draft(self):
        eid = self.directed_run(fail_panels=[1])
        generate = self.provider.generate_panel.side_effect
        original = []

        def duplicate(*args, **kwargs):
            if not original:
                original.append(generate(*args, **kwargs))
            return replace(original[0], request_id=uuid4().hex)

        self.provider.generate_panel.side_effect = duplicate
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_panel.call_count, 2)
        self.assertEqual(self.provider.review.call_count, 2)
        kinds = {a['kind'] for a in self.repo.get(eid)['artifacts']}
        self.assertIn('image_revision_invalid', kinds)
        self.assertNotIn('anchor', kinds)

    def test_v22_reencoded_previous_page_is_not_a_new_panel(self):
        eid = self.directed_run()
        generate = self.provider.generate_panel.side_effect
        original = []

        def duplicate(*args, **kwargs):
            if not original:
                original.append(generate(*args, **kwargs))
                return original[0]
            stream = io.BytesIO()
            with Image.open(io.BytesIO(original[0].content)) as image:
                image.save(stream, 'PNG', compress_level=1)
            self.assertNotEqual(stream.getvalue(), original[0].content)
            return replace(original[0], content=stream.getvalue(), request_id=uuid4().hex)

        self.provider.generate_panel.side_effect = duplicate
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_panel.call_count, 2)
        self.assertEqual(self.provider.review.call_count, 2)
        kinds = {a['kind'] for a in self.repo.get(eid)['artifacts']}
        self.assertIn('panel_02_invalid', kinds)
        self.assertFalse({'panel_02_draft', 'panel_02', 'reader_pdf'} & kinds)

    def test_v22_cancellation_during_repair_keeps_receipt_but_blocks_more_calls(self):
        eid = self.directed_run(fail_panels=[1])
        generate = self.provider.generate_panel.side_effect

        def cancel_when_sent(*args, **kwargs):
            if self.provider.generate_panel.call_count == 2:
                self.repo.cancel_auto_run(eid, 'Stop during correction')
            return generate(*args, **kwargs)

        self.provider.generate_panel.side_effect = cancel_when_sent
        self.assertEqual(self.drive(eid), 'CANCELLED')
        self.assertEqual(self.step(eid), 'CANCELLED')
        row = self.repo.get(eid)
        repair = next(op for op in row['operations'] if op['name'] == 'image_revision')
        self.assertEqual(repair['outcome'], 'COMPLETED')
        self.assertTrue(repair['request_id'])
        self.assertFalse(row['cost_unknown'])
        self.assertEqual(self.provider.generate_panel.call_count, 2)
        self.assertEqual(self.provider.review.call_count, 2)
        self.assertFalse(row['reader_ready'])
        self.assertIsNone(row['download_url'])

    def test_v22_corrupted_pdf_cannot_be_read_or_approved(self):
        eid = self.directed_run()
        row, artifacts = self.reader(eid)
        pdf = artifacts['reader_pdf']['content']['blob']
        path = Path(self.temp.name) / eid / (pdf['name'] + '-' + pdf['sha256'])
        path.write_bytes(b'damaged test file')
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            self.assertEqual(client.get(row['reader_url'], auth=self.auth).status_code, 409)
            spec = {'revision': 1, 'sha256': artifacts['final']['sha256']}
            response = client.post(f'/api/v2/episodes/{eid}/approve-final', auth=self.auth, json=spec)
            self.assertEqual(response.status_code, 409)
        self.assertEqual(self.repo.get(eid)['approvals'], row['approvals'])
        self.assertIsNone(self.repo.reserve_live_operation(eid, 'bundle'))
        self.assertEqual(self.repo.cancel_auto_run(eid, 'Test cancelled')['status'], 'CANCELLED')
        self.assertIsNone(self.repo.get(eid)['reader_url'])

    def test_v22_changed_qc_evidence_cannot_open_or_export_the_reader(self):
        eid = self.directed_run()
        row, artifacts = self.reader(eid)
        url = f'/api/v2/episodes/{eid}/approve-final'
        spec = {'revision': 1, 'sha256': artifacts['final']['sha256']}

        def qc_path(key):
            blob = artifacts[key]['content']['blob']
            return Path(self.temp.name) / eid / (blob['name'] + '-' + blob['sha256'])

        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            for key in ('story_qc', 'panel_04_qc', 'final_qc'):
                path = qc_path(key)
                original = path.read_bytes()
                path.write_bytes(b'{}')
                self.assertEqual(client.get(row['reader_url'], auth=self.auth).status_code, 409)
                self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
                self.assertEqual(self.repo.get(eid)['approvals'], row['approvals'])
                path.write_bytes(original)
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 202)
            qc_path('final_qc').write_bytes(b'{}')
            self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
            self.assertNotIn('bundle', {op['name'] for op in self.repo.get(eid)['operations']})
            self.assertEqual(self.provider.review.call_count, 7)

    def test_403_records_only_safe_reason_and_preserves_hold_without_resend(self):
        import urllib.error

        from cloudstory.providers.openrouter import OpenRouterClient

        eid = self.editorial_run(9, live=True)
        self.provider.generate_story.side_effect = OpenRouterClient(api_key='fixture', live=True).generate_story
        body = json.dumps({'error': {'code': 403, 'message': 'sensitive text',
                                     'metadata': {'flagged_input': 'sensitive text'}}}).encode()
        rejected = urllib.error.HTTPError('https://openrouter.ai', 403, 'Forbidden', {}, io.BytesIO(body))
        with patch('urllib.request.urlopen', side_effect=rejected) as send:
            self.assertEqual(self.drive(eid), 'UNKNOWN')
            self.assertEqual(self.step(eid), 'UNKNOWN')
            send.assert_called_once()
        with connect(self.repo.url) as c:
            attempts = c.execute("""SELECT a.state,a.amount,a.evidence FROM l2_current a
                                 JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s""", (eid,)).fetchall()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]['state'], 'UNKNOWN')
        self.assertGreater(attempts[0]['amount'], 0)
        self.assertEqual(attempts[0]['evidence'], {'http_status': 403, 'error_type': 'OpenRouterError',
                                                   'forbidden_reason': 'moderation'})
        self.provider.review.assert_not_called()
        self.provider.generate_panel.assert_not_called()

    def test_retire_missing_temporal_history_rechecks_expiry_and_preserves_unknown(self):
        from cloudstory.persistence.control import account_usage

        eid = self.editorial_run(9, live=True)
        wid = 'auto-episode-' + eid
        self.assertTrue(self.repo.reserve_episode_dispatch(eid, wid))
        self.repo.delivered(eid, wid)
        self.provider.generate_story.side_effect = OpenRouterError('fixture', status_code=403)
        self.assertEqual(self.drive(eid), 'UNKNOWN')
        before = self.repo.get(eid)
        account = self.settings.openrouter_key_fingerprint
        usage = account_usage(self.repo.url, account, strict=True, auto_v2=True)
        self.assertTrue(usage['blocked'])
        offer = self.repo.retirement_offer(eid)
        spec = {'offer_sha256': offer['sha256'], 'confirm_cancel': True, 'retain_reservations': True}
        url = f'/api/v2/episodes/{eid}/retire'
        # There was no start in the isolated Temporal namespace; exercise the real NOT_FOUND RPC.
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            spec['confirm_missing_workflow'] = True
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            self.assertEqual(self.repo.current_live_slot()['episode_id'], eid)
            owner_url = self.base.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
            with connect(owner_url) as c:
                c.execute("""UPDATE auto_episode_runs SET expires_at=clock_timestamp()-interval '3 days'
                          WHERE episode_id=%s""", (eid,))
                c.execute("""UPDATE l2_events l SET details=jsonb_set(details,'{expires_at}',to_jsonb(r.expires_at))
                          FROM auto_episode_runs r WHERE r.episode_id=l.episode_id AND l.episode_id=%s
                          AND l.kind='GRANT'""", (eid,))
            # An old grant with a recent operation still cannot be retired as missing history.
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            with connect(owner_url) as c:
                c.execute("""UPDATE l2_attempt_events a SET created_at=created_at-interval '3 days'
                          FROM l2_intents i WHERE a.intent_id=i.intent_id AND i.episode_id=%s""", (eid,))
                c.execute("""UPDATE episode_events SET created_at=created_at-interval '3 days'
                          WHERE episode_id=%s""", (eid,))
            result = client.post(url, auth=self.auth, json=spec)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
        self.assertEqual(self.repo.current_live_slot()['slot'], 'empty')
        self.assertEqual(self.step(eid), 'CANCELLED')
        self.assertEqual(self.repo.get(eid)['operations'], before['operations'])
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(account_usage(self.repo.url, account, strict=True, auto_v2=True), {**usage, 'blocked': False})
        with connect(self.repo.url) as c:
            decisions = c.execute("""SELECT details FROM l2_events WHERE episode_id=%s AND actor='owner'
                                  AND kind='DECISION' AND details->>'action'='RETIRE_AUTO_RUN'""", (eid,)).fetchall()
        self.assertEqual(len(decisions), 1)
        evidence = decisions[0]['details']
        self.assertNotIn('run_id', evidence)
        self.assertEqual(evidence['missing_history']['workflow'], wid)
        self.assertEqual(evidence['missing_history']['status'], 'NOT_FOUND')
        self.assertEqual(evidence['holds']['story']['amount'], offer['amounts']['story'])

    def test_retire_missing_temporal_history_fails_closed_on_ambiguous_rpc(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from temporalio.api.enums.v1 import NamespaceState
        from temporalio.service import RPCError, RPCStatusCode

        eid = str(uuid4())
        wid = 'auto-episode-' + eid
        client = Mock(namespace='default')
        ns = SimpleNamespace(name='default', id=str(uuid4()), state=NamespaceState.NAMESPACE_STATE_REGISTERED)
        config = SimpleNamespace(workflow_execution_retention_ttl=SimpleNamespace(seconds=86400, nanos=0))
        client.workflow_service.describe_namespace = AsyncMock(return_value=SimpleNamespace(namespace_info=ns, config=config))
        describe = AsyncMock()
        client.get_workflow_handle.return_value.describe = describe
        client.count_workflows = AsyncMock()
        missing = RPCError('workflow not found for ID: ' + wid, RPCStatusCode.NOT_FOUND, b'')
        with patch('temporalio.client.Client.connect', new=AsyncMock(return_value=client)):
            for outcomes, visible in (([Mock()], 0), ([missing, Mock()], 0), ([missing], 1),
                                      ([RPCError('namespace', RPCStatusCode.NOT_FOUND, b'')], 0),
                                      ([RPCError('unavailable', RPCStatusCode.UNAVAILABLE, b'')], 0)):
                describe.side_effect = outcomes
                client.count_workflows.return_value = SimpleNamespace(count=visible)
                with self.assertRaises((Conflict, RPCError)):
                    asyncio.run(api._missing_retirement_evidence(eid))

    def test_retire_unknown_keeps_budget_and_allows_only_new_v2_work(self):
        from cloudstory.persistence.control import account_usage
        self.fee = .002
        eid = self.editorial_run(9, live=True)
        with self.assertRaises(Conflict):
            self.repo.retirement_offer(eid)
        self.provider.generate_panel.side_effect = OpenRouterError('lost response')
        self.assertEqual(self.drive(eid),'UNKNOWN')
        with connect(self.repo.url) as c:
            c.execute('UPDATE workflow_starts SET delivered=true WHERE episode_id=%s',(eid,))
        before = self.repo.get(eid)
        account = self.settings.openrouter_key_fingerprint
        usage = account_usage(self.repo.url,account,strict=True,auto_v2=True)
        self.assertTrue(usage['blocked'])
        offer = self.repo.retirement_offer(eid)
        self.assertIn('anchor',offer['amounts'])
        spec = dict(offer_sha256=offer['sha256'],confirm_cancel=True,retain_reservations=True)
        url = f'/api/v2/episodes/{eid}/retire'
        with patch.object(api,'settings',self.settings), patch.object(api,'_completed_preflight',return_value='finished'), \
                TestClient(api.app) as client:
            self.assertIn('id="retire-run"',client.get('/auto-run-v2/'+eid,auth=self.auth).text)
            result = client.post(url,auth=self.auth,json=spec)
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(self.repo.current_live_slot()['slot'],'empty')
            self.assertEqual(self.step(eid),'CANCELLED')
            self.assertEqual(self.repo.get(eid)['operations'],before['operations'])
            self.assertTrue(account_usage(self.repo.url,account,strict=True)['blocked'])
            self.assertEqual(account_usage(self.repo.url,account,strict=True,auto_v2=True),{**usage,'blocked':False})
            other = self.editorial_run(9, live=True)
            self.assertEqual(client.post(url,auth=self.auth,json=spec).status_code,409)
            self.assertEqual(self.repo.current_live_slot()['episode_id'],other)
            calls = self.provider.generate_story.call_count
            for _ in range(3):
                self.step(other)
                if self.provider.generate_story.call_count > calls:
                    break
            self.assertEqual(self.provider.generate_story.call_count,calls+1)

    def test_future_episode_manual_reviews_all_later_panels_and_final_no_repeat(self):
        self.fee = .002
        eid = self.editorial_run(9, live=True)
        review = self.provider.review.side_effect
        def wrong_ocr(*args):
            result = review(*args)
            report = json.loads(result.content)
            if report['stage'] == 'final' or (report['stage'] == 'panel' and report['sequence'] > 1):
                report['transcriptions'][0]['text'] = 'Ba cũng no rồi.'
            return replace(result, content=json.dumps(report))
        self.provider.review.side_effect = wrong_ocr
        with patch.object(api, 'settings', self.settings), patch.object(api, '_completed_preflight', return_value='done'), \
                TestClient(api.app) as client:
            for n, target in enumerate(('panel_02','panel_03','panel_04','panel_05','final'), 2):
                self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
                row = self.repo.get(eid)
                arts = {a['kind']:a for a in row['artifacts']}
                self.assertIn(target+'_qc', arts)
                self.assertEqual(self.provider.generate_panel.call_count, min(n,5))
                self.assertEqual(self.provider.review.call_count, n+1)
                page = client.get('/auto-run-v2/'+eid, auth=self.auth)
                self.assertIn('id="approve-anchor"', page.text)
                paid = target != 'final'
                body = dict(target=target, revision=1, sha256=arts[target]['sha256'],
                            qc_sha256=arts[target+'_qc']['sha256'], source_workflow=row['workflow_id'],
                            checked_image_and_dialogue=True, confirm_paid_resume_one_hour=paid,
                            data_consent=paid, accept_soft_overrun=paid, confirm_final_export=not paid)
                url = f'/api/v2/episodes/{eid}/approve-anchor'
                self.assertEqual(client.post(url, auth=self.auth, json=dict(body, qc_sha256='0'*64)).status_code,409)
                for existing in (False,True):
                    response = client.post(url, auth=self.auth, json=body)
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(response.json()['existing'], existing)
                self.assertFalse(self.repo.live_qc_passed(self.repo.get(eid), target))
                self.assertEqual(self.repo.get(eid)['known_cost_usd'],row['known_cost_usd'])
                rules = self.repo.live_grant(eid,1)
                self.assertNotIn(target+'_qc',rules['steps'])
                self.assertTrue(all(v['model']=='google/gemini-2.5-flash-lite' for k,v in
                                    rules['steps'].items() if k.endswith('_qc')))
            self.assertEqual(self.drive(eid), 'COMPLETE')
            self.assertEqual(self.provider.review.call_count, 7)
            self.assertEqual(self.provider.generate_panel.call_count, 5)

    def test_manual_anchor_after_labeled_qc_preserves_cost_and_owner_final(self):
        eid, spec, held, _, _ = self.invalid_azure_scope()
        self.repo.recover_anchor(eid, 1, spec['sha256'], spec['qc_sha256'], 'azure', self.settings.media_root,
                                 accepted_source_sha=spec['source_sha256'], invalid_report_sha=spec['invalid_report_sha256'])
        review = self.provider.review.side_effect
        def missed_dialogue(*args):
            result = review(*args)
            report = json.loads(result.content)
            report['scores'] = dict.fromkeys(report['scores'], 8)
            report['transcriptions'][0]['text'] = 'Ba cũng no rồi.'
            report['targets'] = [dict(sequence=1, problem='Expression', suggestion='Smile')]
            return replace(result, content=json.dumps(report))
        self.provider.review.side_effect = missed_dialogue
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.provider.review.side_effect = review
        row = self.repo.get(eid)
        before = {a['kind']:a for a in row['artifacts']}
        body = dict(revision=1, sha256=before['anchor']['sha256'], qc_sha256=before['anchor_recovery_qc']['sha256'],
                    source_workflow=row['workflow_id'], checked_image_and_dialogue=True,
                    confirm_paid_resume_one_hour=True, data_consent=True, accept_soft_overrun=True)
        url = f'/api/v2/episodes/{eid}/approve-anchor'
        with patch.object(api, 'settings', self.settings), patch.object(api, '_completed_preflight', return_value='target'), \
                TestClient(api.app) as client:
            page = client.get('/auto-run-v2/'+eid, auth=self.auth)
            self.assertIn('id="approve-anchor"', page.text)
            self.assertIn('Ba cũng no rồi.', page.text)
            for key in ('sha256','qc_sha256'):
                self.assertEqual(client.post(url, auth=self.auth, json={**body, key:'0'*64}).status_code,409)
            for existing in (False, True):
                response = client.post(url, auth=self.auth, json=body)
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual(response.json()['existing'], existing)
            self.assertNotIn('id="approve-anchor"', client.get('/auto-run-v2/'+eid, auth=self.auth).text)
        grant = self.repo.live_grant(eid,1)
        self.assertEqual(set(grant['steps']), {f'panel_{n:02d}{suffix}' for n in range(2,6)
                                             for suffix in ('','_qc')} | {'final_qc'})
        self.assertEqual(self.repo.get(eid)['known_cost_usd'], row['known_cost_usd'])
        count = self.provider.review.call_count
        self.assertEqual(self.step(eid), 'PANEL_02_QC_PENDING')
        self.assertEqual(self.provider.review.call_count, count)
        for _ in range(16):
            if self.step(eid) == 'AWAITING_FINAL_APPROVAL':
                break
        result = self.repo.get(eid)
        self.assertEqual(result['status'], 'AWAITING_FINAL_APPROVAL')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.generate_panel.call_count, 5)
        self.assertEqual(self.provider.review.call_count, count+5)
        self.assertEqual(self.repo.live_spending(eid)['spent'], result['known_cost_usd']+held)
        self.assertFalse(self.repo.live_qc_passed(result,'anchor'))
        after = {a['kind']:a for a in result['artifacts']}
        for key in ('anchor','anchor_qc','anchor_recovery_qc','story'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['final']['content']['automation']['anchor_approval'], 'manual')
        self.repo.auto_approve(eid, 'final', self.settings.media_root, owner_final=(1,after['final']['sha256']))
        self.assertEqual(self.drive(eid), 'COMPLETE')

    def test_manual_anchor_for_new_episode_claims_released_slot_only_once(self):
        eid, before, review = self.blocked_anchor()
        self.provider.review.side_effect = review
        self.assertEqual(self.repo.current_live_slot()['slot'], 'empty')
        def submit(_):
            return self.repo.approve_manual_anchor(eid, 1, before['anchor']['sha256'], before['anchor_qc']['sha256'],
                                                    'auto-episode-'+eid, 'fixture', self.settings.media_root)
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(r['existing'] for r in pool.map(submit,range(2))), [False,True])
        self.assertEqual(self.repo.current_live_slot()['episode_id'], eid)
        self.assertEqual(self.step(eid), 'PANEL_02_QC_PENDING')
        self.assertEqual(self.provider.review.call_count, 2)
        self.assertEqual(self.provider.generate_panel.call_count, 2)
        approvals = [a for a in self.repo.get(eid)['approvals'] if a['kind']=='anchor']
        self.assertEqual([(a['actor'],a['source']) for a in approvals], [('owner','manual')])

    def invalid_azure_scope(self):
        eid, spec, held = self.retained_source()
        self.repo.recover_anchor(eid, 1, spec['sha256'], spec['qc_sha256'], 'old', self.settings.media_root,
                                 accepted_source_sha=spec['source_sha256'])
        review = self.provider.review.side_effect
        def mixed_images(*args):
            result = review(*args)
            report = json.loads(result.content)
            report['evidence'].append({'sequence':2, 'note':'Extra scene'})
            report['transcriptions'] = [{'sequence':1, 'text':'Reference sheet'}, {'sequence':2, 'text':'Other'}]
            report['defects'] = ['Minor expression suggestion']
            return replace(result, content=json.dumps(report))
        self.provider.review.side_effect = mixed_images
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.provider.review.side_effect = review
        row = self.repo.get(eid)
        before = {a['kind']:a for a in row['artifacts']}
        spec.update(invalid_report_sha256=before['anchor_azure_qc_invalid']['sha256'], confirm_labeled_review=True)
        return eid, spec, held, before, mixed_images

    def test_labeled_review_of_invalid_azure_response_charges_once_and_reaches_owner(self):
        eid, spec, held, before, _ = self.invalid_azure_scope()
        url = f'/api/v2/episodes/{eid}/azure-anchor-review'
        known = self.repo.get(eid)['known_cost_usd']
        with patch.object(api, 'settings', self.settings), patch.object(api, '_completed_preflight', return_value='azure'), \
                TestClient(api.app) as client:
            page = client.get('/auto-run-v2/'+eid, auth=self.auth)
            self.assertIn('id="target-anchor-review"', page.text)
            self.assertEqual(client.post(url, auth=self.auth,
                                         json=dict(spec, invalid_report_sha256='0'*64)).status_code,409)
            for existing in (False, True):
                response = client.post(url, auth=self.auth, json=spec)
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual(response.json()['existing'], existing)
            self.assertNotIn('id="target-anchor-review"', client.get('/auto-run-v2/'+eid, auth=self.auth).text)
        self.assertEqual(self.step(eid), 'AWAITING_ANCHOR_APPROVAL')
        self.assertIn('Only TARGET scene 1', self.provider.review.call_args.args[0])
        self.assertEqual(self.provider.review.call_count, 5)
        self.assertEqual(self.provider.generate_panel.call_count, 1)
        self.assertEqual(self.provider.generate_story.call_count, 1)
        row = self.repo.get(eid)
        self.assertAlmostEqual(float(row['known_cost_usd'] - known), self.fee)
        self.assertEqual(self.repo.live_spending(eid)['spent'], row['known_cost_usd'] + held)
        after = {a['kind']:a for a in row['artifacts']}
        for name in ('story','anchor','anchor_qc','anchor_azure_qc_invalid'):
            self.assertEqual(before[name], after[name])
        for _ in range(18):
            if self.step(eid) == 'AWAITING_FINAL_APPROVAL':
                break
        row = self.repo.get(eid)
        self.assertEqual(row['status'], 'AWAITING_FINAL_APPROVAL')
        self.assertEqual(row['panels_qc_complete'], 5)
        self.assertEqual(self.provider.generate_panel.call_count, 5)
        self.assertEqual({a['kind'] for a in row['approvals']}, {'story','reference','anchor'})

    def test_labeled_review_invalid_again_cannot_be_repeated(self):
        eid, spec, held, _, mixed = self.invalid_azure_scope()
        def request(_):
            return self.repo.recover_anchor(eid, 1, spec['sha256'], spec['qc_sha256'], 'azure',
                self.settings.media_root, accepted_source_sha=spec['source_sha256'],
                invalid_report_sha=spec['invalid_report_sha256'])
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(r['existing'] for r in pool.map(request, range(2))), [False,True])
        self.provider.review.side_effect = mixed
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertTrue(request(None)['existing'])
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertNotIn('target_source_sha', self.repo.get(eid))
        self.assertEqual(self.provider.review.call_count, 5)
        self.assertEqual(self.provider.generate_panel.call_count, 1)

    def retained_source(self):
        # Replay historical Azure grants without enabling the retired route in production.
        for path, value in (
                ('cloudstory.evaluation.live_qc.MODEL','openai/gpt-4.1-nano'),
                ('cloudstory.evaluation.auto_policy.MODEL','openai/gpt-4.1-nano'),
                ('cloudstory.workflows.live.QC_MODEL','openai/gpt-4.1-nano'),
                ('cloudstory.evaluation.live_qc.PROVIDER','azure'),
                ('cloudstory.workflows.live.QC_PROVIDER','azure')):
            historical = patch(path, value)
            historical.start()
            self.addCleanup(historical.stop)
        # Previous episode spending leaves less monthly room than episode room.
        self.fee = .02
        self.assertEqual(self.drive(self.create('live')), 'COMPLETE')
        self.provider.reset_mock()
        with patch('cloudstory.evaluation.auto_policy.AUTO_MONTH_STOP_USD', '0.50'):
            eid, before, review = self.blocked_anchor()
        target = patch('cloudstory.evaluation.auto_policy.RECOVERY_TARGET', (eid, 1))
        target.start()
        self.addCleanup(target.stop)
        with patch('cloudstory.evaluation.live_qc.PROVIDER', 'openai'), \
                patch('cloudstory.workflows.live.QC_PROVIDER', 'openai'):
            self.repo.recover_anchor(eid, 1, before['anchor']['sha256'], before['anchor_qc']['sha256'],
                                     'fixture', self.settings.media_root)
            self.provider.review.side_effect = OpenRouterError('fixture', status_code=404)
            self.assertEqual(self.step(eid), 'UNKNOWN')
        self.provider.review.side_effect = review
        row = self.repo.get(eid)
        spec = dict(revision=1, sha256=before['anchor']['sha256'], qc_sha256=before['anchor_qc']['sha256'],
                    source_sha256=row['azure_source_sha'], confirm_paid_resume_one_hour=True, data_consent=True,
                    accept_soft_overrun=True, accept_unresolved_reservation=True)
        return eid, spec, row['unresolved_qc']['reserved_usd']

    def test_azure_hold_preserves_ledger_and_reaches_manual_final_once(self):
        from cloudstory.persistence.control import account_usage, money
        eid, spec, held = self.retained_source()
        account = self.settings.openrouter_key_fingerprint
        before = account_usage(self.repo.url, account, strict=True)
        self.assertTrue(before['blocked'])
        url = f'/api/v2/episodes/{eid}/azure-anchor-review'
        with patch.object(api, 'settings', self.settings), patch.object(api, '_completed_preflight', return_value='fixture'), \
                TestClient(api.app) as client:
            page = client.get('/auto-run-v2/'+eid, auth=self.auth)
            self.assertIn('id="azure-anchor-review"', page.text)
            self.assertEqual(client.post(url, auth=self.auth, json=dict(spec, source_sha256='0'*64)).status_code, 409)
            for existing in (False, True):
                result = client.post(url, auth=self.auth, json=spec)
                self.assertEqual(result.status_code, 202, result.text)
                self.assertEqual(result.json()['existing'], existing)
            self.assertNotIn('id="azure-anchor-review"', client.get('/auto-run-v2/'+eid, auth=self.auth).text)
        self.assertEqual(account_usage(self.repo.url, account, strict=True), before)
        rules = self.repo.live_grant(eid, 1)
        self.assertEqual(rules['month_cap'], '1.00')
        self.assertEqual(rules['steps']['anchor_azure_qc']['provider'], 'azure')
        self.assertNotIn('anchor_recovery_qc', rules['steps'])
        self.assertEqual(self.step(eid), 'AWAITING_ANCHOR_APPROVAL')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.generate_panel.call_count, 1)
        self.assertEqual(self.provider.review.call_count, 4)
        for _ in range(18):
            if self.step(eid) == 'AWAITING_FINAL_APPROVAL':
                break
        row = self.repo.get(eid)
        self.assertEqual(row['status'], 'AWAITING_FINAL_APPROVAL')
        self.assertEqual(row['panels_qc_complete'], 5)
        self.assertTrue(row['cost_unknown'])
        self.assertEqual(self.repo.live_spending(eid)['spent'], row['known_cost_usd'] + held)
        self.assertTrue(self.repo.live_spending(eid)['unresolved'])
        final = next(a for a in row['artifacts'] if a['kind']=='final')
        self.assertEqual(money(final['content']['usage']['retained_qc_usd']), held)
        self.assertTrue(final['content']['usage']['cost_unknown'])
        self.repo.auto_approve(eid, 'final', self.settings.media_root, owner_final=(1, final['sha256']))
        self.assertEqual(self.drive(eid), 'COMPLETE')
        self.assertTrue(account_usage(self.repo.url, account, strict=True)['blocked'])
        self.assertEqual(self.repo.current_live_slot()['slot'], 'empty')

    def test_azure_hold_second_unknown_blocks_without_another_grant(self):
        eid, spec, held = self.retained_source()
        args = (eid, 1, spec['sha256'], spec['qc_sha256'], 'fixture', self.settings.media_root)
        def request(_):
            return self.repo.recover_anchor(*args, accepted_source_sha=spec['source_sha256'])
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(r['existing'] for r in pool.map(request, range(2))), [False, True])
        self.provider.review.side_effect = OpenRouterError('fixture', status_code=404)
        self.assertEqual(self.step(eid), 'UNKNOWN')
        self.assertEqual(self.step(eid), 'UNKNOWN')
        self.assertTrue(request(0)['existing'])
        row = self.repo.get(eid)
        self.assertNotIn('azure_source_sha', row)
        self.assertEqual(self.provider.review.call_count, 4)
        self.assertEqual(self.provider.generate_panel.call_count, 1)
        self.assertTrue(self.repo.live_spending(eid, held_fence=row['accepted_anchor_hold']['fence'])['unresolved'])
        self.assertEqual(sum(op['cost_unknown'] for op in row['operations']), 2)

    def test_live_endpoint_disappears_before_qc_no_reservation_or_send(self):
        eid = self.editorial_run(9, live=True)
        self.step(eid)
        self.provider.verify_qc_endpoint.assert_called_once()
        self.step(eid)
        self.provider.verify_qc_endpoint.side_effect = OpenRouterError('missing endpoint')
        self.assertEqual(self.step(eid), 'BLOCKED_CONFIG')
        row = self.repo.get(eid)
        self.assertEqual(row['auto_run']['stopped_reason'], 'QC_ENDPOINT_UNAVAILABLE')
        self.assertEqual([op['name'] for op in row['operations']], ['story'])
        self.provider.review.assert_not_called()
        with connect(self.repo.url) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM l2_intents WHERE episode_id=%s AND step='story_qc'",
                                        (eid,)).fetchone())

    def test_recovery_404_remains_unknown_and_displays_reservation(self):
        eid, before, _ = self.blocked_anchor()
        self.repo.recover_anchor(eid, 1, before['anchor']['sha256'], before['anchor_qc']['sha256'],
                                 'fixture', self.settings.media_root)
        grant = self.repo.live_grant(eid, 1)
        self.assertEqual(grant['steps']['anchor_recovery_qc']['provider'], 'google-ai-studio')
        self.assertEqual(grant['steps']['panel_02']['provider'], 'openai')
        self.provider.review.side_effect = OpenRouterError('fixture', status_code=404)
        self.assertEqual(self.step(eid), 'UNKNOWN')
        self.assertEqual(self.step(eid), 'UNKNOWN')
        self.assertEqual(self.provider.review.call_count, 3)
        row = self.repo.get(eid)
        self.assertTrue(row['cost_unknown'])
        self.assertGreater(row['unresolved_qc']['reserved_usd'], 0)
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            page = client.get('/auto-run-v2/'+eid, auth=self.auth)
            self.assertEqual(page.status_code, 200)
            self.assertIn('HTTP 404', page.text)
            self.assertIn('Tạm giữ', page.text)
            self.assertIn('OpenRouter Activity', page.text)
            self.assertNotIn('id="recover-anchor"', page.text)

    def blocked_anchor(self):
        self.fee = .002
        eid = self.editorial_run(9, live=True)
        review = self.provider.review.side_effect
        def wrong_text(*args):
            result = review(*args)
            data = json.loads(result.content)
            if data['stage'] == 'panel':
                data['transcriptions'][0]['text'] = 'Sai lời thoại.'
            return replace(result, content=json.dumps(data))
        self.provider.review.side_effect = wrong_text
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        artifacts = {a['kind']: a for a in self.repo.get(eid)['artifacts']}
        return eid, artifacts, review

    def test_recovery_checks_same_image_once_then_waits_for_owner(self):
        eid, before, review = self.blocked_anchor()
        self.provider.review.side_effect = review
        spec = dict(revision=1, sha256=before['anchor']['sha256'], qc_sha256=before['anchor_qc']['sha256'],
                    confirm_paid_resume_one_hour=True, data_consent=True, accept_soft_overrun=True)
        with patch.object(api, 'settings', self.settings), patch.object(api, '_completed_preflight', return_value='fixture'), \
                TestClient(api.app) as client:
            url = f'/api/v2/episodes/{eid}/recover-anchor'
            self.assertIn('recover-anchor', client.get('/auto-run-v2/'+eid, auth=self.auth).text)
            self.assertEqual(client.post(url, auth=self.auth, json=dict(spec,sha256='0'*64)).status_code,409)
            for existing in (False, True):
                result = client.post(url, auth=self.auth, json=spec)
                self.assertEqual(result.status_code, 202, result.text)
                self.assertEqual(result.json()['existing'], existing)
        self.assertEqual(self.step(eid), 'AWAITING_ANCHOR_APPROVAL')
        self.assertEqual(self.provider.generate_panel.call_count, 1)
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.review.call_count, 3)
        for _ in range(18):
            if self.step(eid) == 'AWAITING_FINAL_APPROVAL':
                break
        row = self.repo.get(eid)
        self.assertEqual(row['status'], 'AWAITING_FINAL_APPROVAL')
        self.assertEqual(row['panels_qc_complete'], 5)
        self.assertEqual(self.provider.generate_panel.call_count, 5)
        self.assertEqual({a['kind'] for a in row['approvals']}, {'story','reference','anchor'})
        after = {a['kind']: a for a in row['artifacts']}
        for k in ('anchor','anchor_qc','story','story_qc'):
            self.assertEqual(before[k], after[k])
        self.assertEqual(after['anchor_recovery_qc']['content']['model'], 'google/gemini-2.5-flash-lite')
        self.assertEqual(sum(op['name']=='anchor_recovery_qc' for op in row['operations']), 1)
        self.assertGreater(float(row['known_cost_usd']), .008)

    def test_recovery_second_failure_never_renders_or_resends(self):
        eid, before, _ = self.blocked_anchor()
        args = (eid, 1, before['anchor']['sha256'], before['anchor_qc']['sha256'], 'fixture', self.settings.media_root)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.repo.recover_anchor(*args), range(2)))
        self.assertEqual(sorted(r['existing'] for r in results), [False, True])
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertTrue(self.repo.recover_anchor(*args)['existing'])
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.review.call_count, 3)
        self.assertEqual(self.provider.generate_panel.call_count, 1)

    def editorial_run(self, score, *, repair=True, live=False, hard=False, second=9):
        body = dict(self.request('live' if live else 'mock'), approval_mode='auto_until_final',
                    creative_mode='CHILDHOOD', auto_repair=repair, writer_vision=False, panel_references=False)
        eid = self.repo.create_auto_run(uuid4().hex, body, self.settings.canon_root)
        self.ids.append(eid)
        fixture = AutoFixtureProvider(eid, body)
        provider = self.provider
        provider.generate_story.side_effect = fixture.generate_story
        def review(*args):
            result = fixture.review(*args)
            report = json.loads(result.content)
            value = score if provider.review.call_count == 1 else second
            report.update(scores=dict.fromkeys(report['scores'], value), hard_fail=hard,
                          targets=[dict(sequence=5, problem='Flat', suggestion='Echo opening')]
                          if report['stage'] == 'story' else [])
            return replace(result, content=json.dumps(report), cost_usd=self.fee)
        provider.review.side_effect = review
        return eid

    def test_v21_revision_requires_new_receipt_and_only_then_approves(self):
        eid = self.editorial_run(8)
        for _ in range(7):
            status = self.step(eid)
            self.assertNotIn(status, TERMINAL)
        row = self.repo.get(eid)
        self.assertEqual({a['kind'] for a in row['approvals']}, {'story','reference'})
        artifacts = {a['kind']:a['content'] for a in row['artifacts']}
        self.assertEqual(artifacts['story_lineage']['edited_scenes'], [5])
        self.assertEqual(artifacts['story_qc']['blob']['name'], 'story_revision_qc')
        self.assertFalse(artifacts['story_draft_qc']['passed'])
        self.assertEqual(self.provider.generate_story.call_count, 2)
        self.assertEqual(self.provider.review.call_count, 2)

    def test_v21_rethink_stops_after_one_edit_and_releases_reconciled_slot(self):
        eid = self.editorial_run(6, live=True, second=7)
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_story.call_count, 2)
        self.assertEqual(self.provider.review.call_count, 2)
        self.provider.generate_panel.assert_not_called()
        with connect(self.repo.url) as c:
            self.assertIsNone(c.execute('SELECT 1 FROM live_experiment_slot WHERE episode_id=%s',(eid,)).fetchone())

    def test_v21_no_consent_no_edit(self):
        eid = self.editorial_run(8, repair=False)
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertNotIn('story_revision', self.repo.live_grant(eid, 1)['steps'])
        self.assertEqual(self.provider.generate_story.call_count, 1)

    def test_v21_threshold_after_first_review_prevents_edit(self):
        self.fee = .5
        eid = self.editorial_run(8)
        self.assertEqual(self.drive(eid), 'BLOCKED_COST')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.review.call_count, 1)

    def test_v21_first_pass_does_not_use_edit_grant(self):
        eid = self.editorial_run(9)
        for _ in range(5):
            self.step(eid)
        self.assertEqual({a['kind'] for a in self.repo.get(eid)['approvals']}, {'story','reference'})
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.review.call_count, 1)

    def test_v21_hard_fail_never_schedules_revision(self):
        eid = self.editorial_run(7, hard=True)
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        self.assertEqual(self.provider.generate_story.call_count, 1)

    def test_v21_unmatched_receipt_keeps_slot(self):
        eid = self.editorial_run(7, repair=False, live=True)
        self.step(eid)
        self.step(eid)
        with connect(self.repo.url) as c:
            c.execute("UPDATE operations SET request_id='unmatched' WHERE episode_id=%s AND name='story'", (eid,))
        self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
        with connect(self.repo.url) as c:
            self.assertIsNotNone(c.execute('SELECT 1 FROM live_experiment_slot WHERE episode_id=%s',(eid,)).fetchone())

    def test_v2_stops_at_final_and_exports_only_owner_approved_hash(self):
        body = dict(self.request(), approval_mode='auto_until_final', creative_mode='DUAL_TIMELINE',
                    writer_vision=True, panel_references=True)
        headers = {'Idempotency-Key': uuid4().hex}
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            def start():
                return client.post('/api/v2/episodes/run', auth=self.auth, headers=headers, json=body)
            res = start()
            self.assertEqual(res.status_code, 202, res.text)
            eid = res.json()['episode_id']
            self.ids.append(eid)
            self.assertEqual(start().json()['episode_id'], eid)
            self.provider = AutoFixtureProvider(eid, body)
            for _ in range(30):
                status = self.step(eid)
                if status in TERMINAL or status == 'AWAITING_FINAL_APPROVAL':
                    break
            self.assertEqual(status, 'AWAITING_FINAL_APPROVAL')
            self.assertEqual(self.step(eid), status)
            row = self.repo.get(eid)
            self.assertEqual(row['panels_qc_complete'], 5)
            self.assertEqual({a['kind'] for a in row['approvals']}, {'story','reference','anchor'})
            self.assertTrue(all(a['policy_version']=='auto-episode/v2' for a in row['approvals']))
            self.assertIsNone(row['download_url'])
            page = client.get(res.json()['review_url'], auth=self.auth)
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="approve"', page.text)
            self.assertIn('render_05', page.text)
            with self.assertRaises(Conflict):
                self.repo.auto_approve(eid, 'final', self.settings.media_root)
            url = f'/api/v2/episodes/{eid}/approve-final'
            final = next(a for a in row['artifacts'] if a['kind']=='final')
            spec = {'revision': row['revision'], 'sha256':final['sha256']}
            self.assertEqual(client.post(url, json=spec).status_code, 401)
            self.assertEqual(client.post(url, auth=self.auth, json=dict(spec, sha256='0'*64)).status_code, 409)
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 202)
            self.assertEqual(self.drive(eid), 'COMPLETE')
            done = self.repo.get(eid)
            self.assertEqual(next(a['source'] for a in done['approvals'] if a['kind']=='final'), 'manual')
            self.assertEqual(client.get(done['download_url'], auth=self.auth).status_code, 200)

    def setUp(self):
        self.base = Settings.load()
        require_mock_test_settings(self.base)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = replace(self.base, media_root=self.temp.name, live_enabled=True,
                                openrouter_key_fingerprint=checksum(str(uuid4())))
        self.repo = Repository(self.settings.database_url)
        self.ids = []
        self.fee = 0.0
        fixture = AutoFixtureProvider()
        self.provider = Mock()
        self.provider.verify_fingerprint.side_effect = lambda value: self.assertIn(value, (
            self.settings.openrouter_key_fingerprint,
            *(__import__('hashlib').sha256(('auto-mock:' + eid).encode()).hexdigest() for eid in self.ids)))
        self.provider.key_metadata.return_value = {'usage': 0.0}
        for name in ('generate_story', 'generate_panel', 'review'):
            method = getattr(fixture, name)
            getattr(self.provider, name).side_effect = lambda *args, method=method: replace(method(*args), cost_usd=self.fee)
        self.auth = ('owner', self.settings.review_token)
        self.network = patch('urllib.request.urlopen', side_effect=AssertionError('No external HTTP in auto tests'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def tearDown(self):
        with connect(self.repo.url) as c:
            for eid in self.ids:
                c.execute('DELETE FROM live_experiment_slot WHERE episode_id=%s', (eid,))

    def request(self, mode='mock'):
        return {'theme': 'Auto fixture ' + uuid4().hex, 'mode': mode, 'approval_mode': 'auto',
                'confirm_paid': mode == 'live', 'data_consent': mode == 'live',
                'accept_soft_overrun': mode == 'live', 'budget_mode': 'stop-between-calls', 'stop_usd': '0.5'}

    def create(self, mode='mock', *, key=None, body=None):
        body = body or self.request(mode)
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            response = client.post('/api/v1/episodes/run', auth=self.auth,
                                   headers={'Idempotency-Key': key or uuid4().hex}, json=body)
        self.assertEqual(response.status_code, 202, response.text)
        eid = response.json()['episode_id']
        if eid not in self.ids:
            self.ids.append(eid)
        return eid

    def step(self, eid):
        return auto_pipeline_step(eid, self.repo, self.settings, self.provider)

    def drive(self, eid):
        for _ in range(45):
            status = self.step(eid)
            if status in TERMINAL:
                return status
        self.fail('Auto state machine did not terminate: ' + str(self.repo.get(eid)['status']))

    def test_one_post_runs_all_auto_gates_and_verified_zip(self):
        eid = self.create()
        self.assertEqual(self.drive(eid), 'COMPLETE')
        row = self.repo.get(eid)
        self.assertEqual(row['current_stage'], 'COMPLETE')
        self.assertEqual(row['panels_qc_complete'], 5)
        self.assertIsNotNone(row['download_url'])
        self.assertEqual({a['kind'] for a in row['approvals']}, {'story', 'reference', 'anchor', 'final'})
        self.assertTrue(all(a['source'] == 'auto' and a['actor'] == 'policy:auto-episode/v1' and a['decision_id'] for a in row['approvals']))
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            response = client.get(row['download_url'], auth=self.auth)
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual([x for x in archive.namelist() if x.endswith('.png')], [f'panel_{n:02d}.png' for n in range(1, 6)])
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['automation']['execution_route'], 'mock')
            self.assertEqual(manifest['automation']['approval_mode'], 'auto')
            self.assertEqual(manifest['publication'], 'NOT_PUBLISHED')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.provider.generate_panel.call_count, 5)
        self.assertEqual(self.provider.review.call_count, 7)
        self.assertEqual(self.step(eid), 'COMPLETE')
        self.assertEqual(self.provider.review.call_count, 7)

    def test_idempotency_and_conflict_do_not_buy_calls(self):
        key, body = uuid4().hex, self.request()
        eid = self.create(key=key, body=body)
        self.assertEqual(self.create(key=key, body=body), eid)
        with self.assertRaises(Conflict):
            self.repo.create_auto_run(key, {**body, 'theme': 'Changed theme'}, self.settings.canon_root)
        self.assertFalse(self.provider.generate_story.called)
        self.assertEqual(self.drive(eid), 'COMPLETE')
        self.assertEqual(self.create(key=key, body=body), eid)
        self.assertEqual(self.provider.generate_story.call_count, 1)

    def test_concurrent_posts_share_one_outbox_and_policy(self):
        key, body = uuid4().hex, self.request()
        with ThreadPoolExecutor(max_workers=2) as executor:
            ids = list(executor.map(lambda _: self.repo.create_auto_run(key, body, self.settings.canon_root), range(2)))
        self.ids.append(ids[0])
        self.assertEqual(ids[0], ids[1])
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute('SELECT count(*) AS n FROM workflow_starts WHERE episode_id=%s', (ids[0],)).fetchone()['n'], 1)
            self.assertEqual(c.execute('SELECT count(*) AS n FROM auto_episode_runs WHERE episode_id=%s', (ids[0],)).fetchone()['n'], 1)
            self.assertFalse(c.execute('SELECT 1 FROM generation_requests WHERE episode_id=%s', (ids[0],)).fetchone())

    def test_manual_mutations_cannot_take_over_auto_episode(self):
        eid = self.create()
        for call in (lambda: self.repo.approve(eid, 'story', 1, 'a' * 64),
                     lambda: self.repo.create_panel_generation(eid, 1, uuid4().hex, True),
                     lambda: self.repo.create_panel_batch_generation(eid, uuid4().hex),
                     lambda: self.repo.queue_live_finalize(eid, 1)):
            with self.assertRaises(Conflict):
                call()
        with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
            self.assertEqual(client.get(f'/episodes/{eid}/artifacts/bundle', auth=self.auth).status_code, 404)

    def test_qc_failure_at_each_phase_stops_later_calls(self):
        fixture = AutoFixtureProvider()
        for stage, sequence in (('story', None), ('panel', 1), ('panel', 3), ('final', None)):
            eid = self.create()
            def review(instruction, evidence, images):
                result = fixture.review(instruction, evidence, images)
                value = json.loads(evidence)
                if (value['stage'], value['sequence']) == (stage, sequence):
                    report = json.loads(result.content); report['uncertain'] = True
                    return replace(result, content=json.dumps(report))
                return result
            self.provider.review.side_effect = review
            self.assertEqual(self.drive(eid), 'BLOCKED_CONTENT')
            row = self.repo.get(eid)
            self.assertFalse(any(a['kind'] == 'bundle' for a in row['artifacts']))
            count = self.provider.review.call_count
            self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
            self.assertEqual(self.provider.review.call_count, count)

    def test_unknown_transport_and_missing_usage_never_retry(self):
        for missing_usage in (False, True):
            eid = self.create()
            original = AutoFixtureProvider().generate_story
            self.provider.generate_story.side_effect = (
                (lambda *a: replace(original(*a), cost_usd=None)) if missing_usage
                else OpenRouterError('fixture timeout'))
            self.assertEqual(self.drive(eid), 'UNKNOWN')
            count = self.provider.generate_story.call_count
            self.assertEqual(self.step(eid), 'UNKNOWN')
            self.assertEqual(self.provider.generate_story.call_count, count)
            self.assertTrue(self.repo.live_spending(eid)['unresolved'])

    def test_cancel_before_first_call_is_idempotent_and_blocks_grant(self):
        eid = self.create()
        self.repo.cancel_auto_run(eid, 'Owner stop')
        self.repo.cancel_auto_run(eid, 'Repeated stop')
        self.assertEqual(self.step(eid), 'CANCELLED')
        self.assertFalse(self.provider.generate_story.called)
        with connect(self.repo.url) as c:
            self.assertEqual(c.execute("SELECT count(*) AS n FROM l2_events WHERE episode_id=%s AND kind='REVOKE'", (eid,)).fetchone()['n'], 1)

    def test_cancel_in_flight_preserves_accepted_call_receipt_and_charge(self):
        eid = self.create('live')
        self.fee = .002
        self.assertEqual(self.step(eid), 'QUEUED')
        fixture = AutoFixtureProvider()
        def accepted(instruction, prompt):
            response = self.repo.cancel_auto_run(eid, 'Stop after accepted call')
            self.assertTrue(response['cancel_requested'])
            return replace(fixture.generate_story(instruction, prompt), cost_usd=.002)
        self.provider.generate_story.side_effect = accepted
        self.assertEqual(self.step(eid), 'CANCELLED')
        row = self.repo.get(eid)
        self.assertEqual(row['operations'][0]['outcome'], 'COMPLETED')
        self.assertFalse(row['operations'][0]['cost_unknown'])
        self.assertFalse(self.provider.review.called)
        self.assertFalse(self.repo.live_spending(eid)['unresolved'])

    def test_settled_receipt_replays_projection_without_second_purchase(self):
        eid = self.create()
        self.step(eid)
        with patch.object(self.repo, 'settle', side_effect=OSError('projection lost acknowledgement')):
            with self.assertRaises(OSError):
                self.step(eid)
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.step(eid)
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertEqual(self.drive(eid), 'COMPLETE')

    def test_overrun_stops_before_next_paid_call(self):
        eid = self.create('live'); self.fee = .60
        self.assertEqual(self.drive(eid), 'BLOCKED_COST')
        self.assertEqual(self.provider.generate_story.call_count, 1)
        self.assertFalse(self.provider.review.called)

    def test_expiry_or_revocation_before_claim_sends_nothing(self):
        eid = self.create()
        owner_url = self.base.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
        with connect(owner_url) as c:
            c.execute("UPDATE auto_episode_runs SET expires_at=clock_timestamp()-interval '1 second' WHERE episode_id=%s", (eid,))
        self.assertEqual(self.step(eid), 'BLOCKED_CONFIG')
        another = self.create()
        with connect(self.repo.url) as c:
            c.execute("INSERT INTO l2_events(episode_id,revision,kind,actor,details) VALUES (%s,1,'REVOKE','owner','{}')", (another,))
        self.assertEqual(self.step(another), 'BLOCKED_CONFIG')
        self.assertFalse(self.provider.generate_story.called)

    def test_fingerprint_failure_stops_before_grant_or_paid_call(self):
        eid = self.create('live')
        self.provider.verify_fingerprint.side_effect = OpenRouterError('fixture fingerprint mismatch')
        self.assertEqual(self.step(eid), 'BLOCKED_CONFIG')
        self.assertFalse(self.provider.generate_story.called)

    def test_legacy_grant_unchanged_and_proposal_cannot_release_unknown(self):
        from cloudstory.persistence.control import _authorized_month_cap
        with patch('cloudstory.evaluation.auto_policy.AUTO_MONTH_STOP_USD', '0.50'):
            eid, before, _ = self.blocked_anchor()
        with patch('cloudstory.evaluation.auto_policy.RECOVERY_TARGET', (eid, 1)):
            old = self.repo.auto_run(eid)
            self.repo.recover_anchor(eid, 1, before['anchor']['sha256'], before['anchor_qc']['sha256'],
                                     'fixture', self.settings.media_root)
            self.provider.review.side_effect = OpenRouterError('fixture', status_code=404)
            self.assertEqual(self.step(eid), 'UNKNOWN')
            row = self.repo.get(eid)
            proposal = row['recovery_budget_proposal']
            self.assertEqual(proposal['month_cap'], '1.00')
            self.assertEqual(self.repo.live_grant(eid, 1)['month_cap'], '0.50')
            self.assertEqual(self.repo.auto_run(eid)['policy_sha256'], old['policy_sha256'])
            with connect(self.repo.url) as c:
                grant = c.execute("""SELECT id,actor,details FROM l2_events WHERE episode_id=%s
                                   AND kind='GRANT' ORDER BY id DESC LIMIT 1""", (eid,)).fetchone()
                grant['details'].update(month_cap='1.00', recovery_budget=proposal)
                with self.assertRaises(Conflict):
                    _authorized_month_cap(c, eid, old, grant)
            with patch.object(api, 'settings', self.settings), TestClient(api.app) as client:
                page = client.get('/auto-run-v2/'+eid, auth=self.auth)
                self.assertIn('khôi phục: 1.00 USD', page.text)
                self.assertIn('Chưa áp dụng', page.text)
            self.assertEqual(self.step(eid), 'UNKNOWN')
            self.assertEqual(self.provider.review.call_count, 3)

    def test_account_budget_carries_over_and_completed_live_slot_releases(self):
        self.fee = .03
        first = self.create('live')
        self.assertEqual(self.drive(first), 'COMPLETE')
        self.assertEqual(self.repo.live_grant(first, 1)['month_cap'], '1.00')
        self.assertEqual(self.repo.current_live_slot()['slot'], 'empty')
        second = self.create('live')
        self.assertEqual(self.drive(second), 'COMPLETE')
        third = self.create('live')
        self.assertEqual(self.drive(third), 'BLOCKED_COST')
        costs = [self.repo.get(eid)['known_cost_usd'] for eid in (first, second, third)]
        self.assertTrue(all(cost <= .50 for cost in costs))
        self.assertGreaterEqual(sum(costs), 1)
        self.assertLess(float(sum(costs)), 1.031)
        self.assertEqual(self.repo.current_live_slot()['episode_id'], third)
        with self.assertRaises(Conflict):
            self.repo.create_auto_run(uuid4().hex, self.request('live'), self.settings.canon_root)

    def test_tampered_reference_qc_or_policy_blocks_auto_approval(self):
        eid = self.create()
        while not any(a['kind'] == 'story_qc' for a in self.repo.get(eid)['artifacts']):
            self.step(eid)
        with connect(self.repo.url) as c:
            with self.assertRaises(InsufficientPrivilege):
                c.execute("UPDATE auto_episode_runs SET policy='{}' WHERE episode_id=%s", (eid,))
        qc = next(a for a in self.repo.get(eid)['artifacts'] if a['kind'] == 'story_qc')
        path = Path(self.temp.name) / eid / (qc['content']['blob']['name'] + '-' + qc['content']['blob']['sha256'])
        path.write_bytes(b'{}')
        self.assertEqual(self.step(eid), 'BLOCKED_CONTENT')
        self.assertFalse(self.provider.generate_panel.called)

    def test_migration_preserves_manual_rows_and_repeated_bootstrap_is_safe(self):
        parts = urlsplit(self.base.database_url)
        owner_url = self.base.database_url.replace('cloudstory_app:', 'cloudstory_owner:', 1)
        migration_sql = Path('/app/migrations/008_auto_episode_runs.sql').read_text()
        with connect(owner_url) as c:
            schema = 'migration_fixture_' + uuid4().hex
            c.execute('CREATE SCHEMA ' + schema)
            c.execute('SET LOCAL search_path TO ' + schema)
            c.execute('CREATE TABLE episodes(id uuid PRIMARY KEY); CREATE TABLE l2_events(id bigint PRIMARY KEY); CREATE TABLE approvals(episode_id uuid,kind text,revision integer,sha256 text)')
            old_id = str(uuid4())
            c.execute("INSERT INTO episodes VALUES (%s);", (old_id,))
            c.execute("INSERT INTO approvals VALUES (%s,'story',1,%s)", (old_id, 'a' * 64))
            c.execute(migration_sql)
            c.execute(Path('/app/migrations/010_auto_run_v2.sql').read_text())
            old = c.execute('SELECT * FROM approvals').fetchone()
            self.assertEqual(old['sha256'], 'a' * 64)
            self.assertEqual(old['source'], 'manual')
            self.assertEqual(old['actor'], 'owner')
            c.rollback()
        eid = self.create()
        before = self.repo.auto_run(eid)
        with patch.dict(os.environ, {'CLOUDSTORY_MIGRATION_URL': owner_url, 'CLOUDSTORY_DB_PASSWORD': unquote(parts.password)}):
            migrate(); migrate()
        after = self.repo.auto_run(eid)
        for key in ('request_sha256', 'policy_sha256', 'policy', 'expires_at'):
            self.assertEqual(before[key], after[key])
        with connect(self.repo.url) as c:
            with self.assertRaises(InsufficientPrivilege):
                c.execute('DELETE FROM auto_episode_runs WHERE episode_id=%s', (eid,))
