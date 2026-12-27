import os
import unittest
from dataclasses import replace
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from fastapi.testclient import TestClient
import cloudstory.api as api


class AutoEpisodeApiTests(unittest.TestCase):
    def test_owner_live_profile_binds_uuid_and_requires_consent(self):
        url = '/api/v2/episodes/run'
        key = '2cfbbcea-39a2-46fd-acf9-40a08b10fae2'
        headers = {'Idempotency-Key': key}
        profile = dict(mode='live', pipeline='2.2', approval_mode='auto_until_final', stop_usd='.50',
                       live_profile='owner-v2.2', confirm_paid=True, data_consent=True, accept_soft_overrun=True)
        with patch.object(api, 'settings', self.settings), patch.object(api, 'repo') as repo, TestClient(api.app) as client:
            repo.get.return_value = dict(status='QUEUED', policy_version='auto-episode/v2', download_url=None)
            repo.create_auto_run.return_value = key
            self.assertEqual(client.post(url, headers=headers, json=profile).status_code, 401)
            self.assertEqual(client.post(url, headers=self.headers, auth=self.auth, json=profile).status_code, 422)
            for change in (dict(confirm_paid=False), dict(data_consent=False), dict(accept_soft_overrun=False),
                           dict(canary_id='other'), dict(mode='mock'), dict(stop_usd='0.49'),
                           dict(creative_mode='UNKNOWN'), dict(live_run_id=key), dict(writer_model='other')):
                response = client.post(url, headers=headers, auth=self.auth, json={**profile, **change})
                self.assertEqual(response.status_code, 422)
            repo.create_auto_run.assert_not_called()
            for mode in ('AUTO', 'CHILDHOOD', 'ADULTHOOD', 'DUAL_TIMELINE'):
                response = client.post(url, headers=headers, auth=self.auth, json=dict(profile, creative_mode=mode))
                self.assertEqual(response.status_code, 202, response.text)
                spec = repo.create_auto_run.call_args.args[1]
                self.assertEqual((spec['live_run_id'], spec['creative_mode']), (key, mode))
                self.assertNotIn('canary_id', spec)

    def test_v22_explicit_mock_profile_cannot_be_upgraded_to_live(self):
        url = '/api/v2/episodes/run'
        eid = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
        profile = {'approval_mode': 'auto_until_final', 'pipeline': '2.2', 'theme': '  ', 'stop_usd': '.5'}
        row = {'status': 'QUEUED', 'policy_version': 'auto-episode/v2', 'download_url': None}
        with patch.object(api, 'settings', self.settings), \
                patch.object(api.repo, 'create_auto_run', return_value=eid) as create, \
                patch.object(api.repo, 'get', return_value=row), TestClient(api.app) as client:
            self.assertEqual(client.post(url, json=profile, headers=self.headers).status_code, 401)
            for change in ({'mode': 'live', 'confirm_paid': True, 'data_consent': True, 'accept_soft_overrun': True},
                           {'pipeline': '9.0'}, {'auto_repair': False}, {'writer_vision': False},
                           {'panel_references': False}, {'stop_usd': '.501'}, {'max_image_repairs': 2},
                           {'confirm_paid': True}):
                result = client.post(url, auth=self.auth, headers=self.headers, json={**profile, **change})
                self.assertEqual(result.status_code, 422, result.text)
            create.assert_not_called()
            response = client.post(url, auth=self.auth, headers=self.headers, json=profile)
            self.assertEqual(response.status_code, 202, response.text)
            spec = create.call_args.args[1]
            self.assertEqual(spec['theme'], 'Tự chọn một câu chuyện mới cho Mây')
            self.assertEqual(spec['creative_mode'], 'AUTO')
            self.assertEqual(spec['mode'], 'mock')
            self.assertTrue(all(spec[k] for k in ('auto_repair', 'writer_vision', 'panel_references')))
            self.assertEqual(response.json()['reader_url'], f'/api/v2/episodes/{eid}/reader.pdf')
            self.assertIsNone(response.json()['download_url'])
            del profile['pipeline']
            legacy = client.post(url, auth=self.auth, headers=self.headers, json=profile)
            self.assertEqual(legacy.status_code, 202)
            self.assertNotIn('pipeline', create.call_args.args[1])
            self.assertNotIn('reader_url', legacy.json())
            self.assertFalse(create.call_args.args[1]['auto_repair'])

    def test_reader_remains_owner_only_with_local_bypass(self):
        eid = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
        with patch.object(api, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api.repo, 'get') as get, TestClient(api.app, base_url='http://localhost') as client:
            self.assertEqual(client.get(f'/api/v2/episodes/{eid}/reader.pdf').status_code, 401)
            self.assertEqual(client.get(f'/episodes/{eid}/artifacts/reader_pdf').status_code, 404)
            get.assert_not_called()

    def test_retire_requires_owner_current_offer_and_completed_workflow(self):
        eid = '00000000-0000-0000-0000-000000000001'
        url = f'/api/v2/episodes/{eid}/retire'
        spec = dict(offer_sha256='a'*64, confirm_cancel=True, retain_reservations=True)
        offer = dict(sha256='a'*64, workflow='auto-owner-panel_02-'+eid, status='UNKNOWN')
        with patch.object(api,'settings',self.settings), patch.object(api.repo,'retirement_offer',return_value=offer), \
                patch.object(api.repo,'retire_auto_run') as retire, patch.object(api,'_completed_preflight',
                side_effect=TimeoutError) as check, TestClient(api.app) as client:
            self.assertEqual(client.post(url,json=spec).status_code,401)
            for change in ({'confirm_cancel':False},{'retain_reservations':False},{'confirm_cancel':1},
                           {'offer_sha256':'b'*64}):
                self.assertIn(client.post(url,auth=self.auth,json={**spec,**change}).status_code,(403,409,422))
            check.assert_not_called()
            self.assertEqual(client.post(url,auth=self.auth,json=spec).status_code,409)
            check.assert_awaited_once_with(eid,'UNKNOWN',prefix='auto-owner-panel_02-')
            retire.assert_not_called()

    def test_retire_missing_history_requires_separate_owner_consent_and_exact_workflow(self):
        eid = '00000000-0000-0000-0000-000000000001'
        url = f'/api/v2/episodes/{eid}/retire'
        offer = {'sha256': 'a' * 64, 'workflow': 'auto-episode-' + eid, 'status': 'UNKNOWN'}
        spec = {'offer_sha256': offer['sha256'], 'confirm_cancel': True, 'retain_reservations': True,
                'confirm_missing_workflow': True}
        with patch.object(api, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api.repo, 'retirement_offer', return_value=offer), \
                patch.object(api.repo, 'retire_auto_run') as retire, \
                patch.object(api, '_missing_retirement_evidence', side_effect=TimeoutError) as probe, \
                TestClient(api.app, base_url='http://localhost') as client:
            self.assertEqual(client.post(url, json=spec).status_code, 401)
            for change in ({'confirm_missing_workflow': 1}, {'retain_reservations': False},
                           {'confirm_cancel': False}, {'offer_sha256': 'b' * 64}):
                self.assertIn(client.post(url, auth=self.auth, json={**spec, **change}).status_code, (403, 409, 422))
            for change in ({'workflow': 'auto-owner-panel_02-' + eid}, {'status': 'BLOCKED_COST'}):
                with patch.dict(offer, change):
                    self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            probe.assert_not_called()
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            probe.assert_awaited_once_with(eid)
            retire.assert_not_called()

    def test_manual_anchor_requires_owner_and_separate_paid_consent(self):
        eid = '00000000-0000-0000-0000-000000000001'
        url = f'/api/v2/episodes/{eid}/approve-anchor'
        spec = dict(revision=1, sha256='a'*64, qc_sha256='b'*64, source_workflow='auto-episode-'+eid,
                    checked_image_and_dialogue=True, confirm_paid_resume_one_hour=True, data_consent=True,
                    accept_soft_overrun=True)
        with patch.object(api, 'settings', self.settings), patch.object(api.repo, 'approve_manual_anchor') as approve, \
                patch.object(api, '_completed_preflight', side_effect=TimeoutError) as check, TestClient(api.app) as client:
            self.assertEqual(client.post(url, json=spec).status_code, 401)
            for change in ({'checked_image_and_dialogue':False}, {'checked_image_and_dialogue':1},
                           {'confirm_paid_resume_one_hour':False}, {'data_consent':False},
                           {'accept_soft_overrun':False}, {'source_workflow':'other'}, {'qc_sha256':''}):
                self.assertIn(client.post(url, auth=self.auth, json={**spec,**change}).status_code, (403,409,422))
            check.assert_not_called()
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            approve.assert_not_called()

    def test_azure_review_requires_exact_owner_target_and_hold_consent(self):
        from cloudstory.evaluation.auto_policy import RECOVERY_TARGET
        eid, revision = RECOVERY_TARGET
        url = f'/api/v2/episodes/{eid}/azure-anchor-review'
        spec = dict(revision=revision, sha256='a'*64, qc_sha256='b'*64, source_sha256='c'*64,
                    confirm_paid_resume_one_hour=True, data_consent=True, accept_soft_overrun=True,
                    accept_unresolved_reservation=True)
        with patch.object(api, 'settings', self.settings), patch.object(api.repo, 'recover_anchor') as recover, \
                patch.object(api, '_completed_preflight', return_value='fixture') as check, TestClient(api.app) as client:
            self.assertEqual(client.post(url, json=spec).status_code, 401)
            for change in ({'accept_unresolved_reservation': False}, {'accept_unresolved_reservation': 1},
                           {'revision': 2}, {'source_sha256': ''}, {'confirm_paid_resume_one_hour': False},
                           {'confirm_labeled_review': True}, {'invalid_report_sha256':'d'*64}):
                self.assertIn(client.post(url, auth=self.auth, json={**spec,**change}).status_code, (403,422))
            other = url.replace(eid, '00000000-0000-0000-0000-000000000001')
            self.assertEqual(client.post(other, auth=self.auth, json=spec).status_code, 403)
            check.assert_not_called()
            recover.assert_not_called()
            recover.return_value = {'existing': False}
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 202)
            check.assert_awaited_once_with(eid, 'UNKNOWN', prefix='auto-anchor-recovery-')
            self.assertEqual(recover.call_args.kwargs['accepted_source_sha'], 'c'*64)
            check.reset_mock()
            labeled = dict(spec, invalid_report_sha256='d'*64, confirm_labeled_review=True)
            self.assertEqual(client.post(url, auth=self.auth, json=labeled).status_code, 202)
            check.assert_awaited_once_with(eid, 'BLOCKED_CONTENT', prefix='auto-anchor-azure-')
            self.assertEqual(recover.call_args.kwargs['invalid_report_sha'], 'd'*64)

    def test_recovery_requires_explicit_paid_owner_consent_and_completed_workflow(self):
        url = '/api/v2/episodes/00000000-0000-0000-0000-000000000001/recover-anchor'
        spec = dict(revision=1, sha256='a'*64, qc_sha256='b'*64, confirm_paid_resume_one_hour=True,
                    data_consent=True, accept_soft_overrun=True)
        with patch.object(api, 'settings', self.settings), patch.object(api.repo, 'recover_anchor') as recover, \
                patch.object(api, '_completed_preflight', side_effect=RuntimeError) as completed, \
                TestClient(api.app) as client:
            self.assertEqual(client.post(url, json=spec).status_code, 401)
            for change in ({'confirm_paid_resume_one_hour': 1}, {'data_consent': False},
                           {'accept_soft_overrun': False}, {'stop_usd': 1}):
                self.assertIn(client.post(url, auth=self.auth, json={**spec, **change}).status_code, (403,422))
            completed.assert_not_called()
            self.assertEqual(client.post(url, auth=self.auth, json=spec).status_code, 409)
            recover.assert_not_called()

    def test_v2_separate_consent_and_owner_auth(self):
        spec = dict(self.body, approval_mode='auto_until_final', creative_mode='DUAL_TIMELINE',
                    panel_references=True, writer_vision=True)
        with patch.object(api, 'settings', self.settings), patch.object(api.repo, 'create_auto_run') as create, TestClient(api.app) as client:
            url = '/api/v2/episodes/run'
            self.assertEqual(client.post(url, json=spec, headers=self.headers).status_code, 401)
            for invalid in (self.body, dict(spec, auto_repair=1), dict(spec, data_consent=False), dict(spec, writer_vision=1),
                            dict(spec, stop_usd='0.51'), dict(spec, creative_mode='UNKNOWN')):
                self.assertEqual(client.post(url, auth=self.auth, json=invalid, headers=self.headers).status_code, 422)
            self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, json=spec, headers=self.headers).status_code, 422)
            create.assert_not_called()

    def setUp(self):
        self.body = {'theme': 'Một buổi chiều', 'mode': 'live', 'approval_mode': 'auto',
                     'confirm_paid': True, 'data_consent': True, 'accept_soft_overrun': True,
                     'budget_mode': 'stop-between-calls', 'stop_usd': '.50'}
        self.settings = replace(api.settings, live_enabled=True)
        self.auth = ('owner', self.settings.review_token)
        self.headers = {'Idempotency-Key': 'auto-api-fixture'}

    def test_owner_auth_never_inherits_local_review_bypass(self):
        with patch.object(api, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api.repo, 'create_auto_run') as create, \
                TestClient(api.app, base_url='http://localhost') as client:
            self.assertEqual(client.post('/api/v1/episodes/run', json=self.body, headers=self.headers).status_code, 401)
        create.assert_not_called()

    def test_strict_contract_rejects_missing_consent_overrides_and_bad_limits(self):
        with patch.object(api, 'settings', self.settings), patch.object(api.repo, 'create_auto_run') as create, TestClient(api.app) as client:
            for change in ({'confirm_paid': 1}, {'data_consent': 'true'}, {'accept_soft_overrun': False},
                           {'stop_usd': '.51'}, {'stop_usd': 'NaN'}, {'approval_mode': 'manual'},
                           {'model': 'other/model'}, {'api_key': 'not-accepted'}, {'theme': '   '},
                           {'expires_at': '2099-01-01T00:00:00Z'}):
                with self.subTest(change=change):
                    self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, headers=self.headers,
                                                 json={**self.body, **change}).status_code, 422)
            self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, json=self.body).status_code, 422)
        create.assert_not_called()

    def test_accepts_background_run_and_returns_polling_contract(self):
        eid = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
        with patch.object(api, 'settings', self.settings), \
                patch.object(api.repo, 'create_auto_run', return_value=eid) as create, \
                patch.object(api.repo, 'get', return_value={'status': 'QUEUED', 'policy_version': 'auto-episode/v1', 'download_url': None}), \
                TestClient(api.app) as client:
            response = client.post('/api/v1/episodes/run', auth=self.auth, headers=self.headers, json=self.body)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['status_url'], '/episodes/' + eid)
        self.assertIsNone(response.json()['download_url'])
        self.assertEqual(create.call_args.args[1]['stop_usd'], '0.5')

    def test_live_disabled_but_mock_is_available_without_paid_consent(self):
        with patch.object(api, 'settings', replace(self.settings, live_enabled=False)), \
                patch.object(api.repo, 'create_auto_run') as create, TestClient(api.app) as client:
            self.assertEqual(client.post('/api/v1/episodes/run', auth=self.auth, headers=self.headers, json=self.body).status_code, 403)
        create.assert_not_called()
        mock = api.AutoEpisodeRun(theme='Demo', mode='mock', approval_mode='auto', stop_usd='.5')
        self.assertFalse(mock.confirm_paid)

    def test_cancel_requires_owner_strict_confirmation_and_reason(self):
        url = '/api/v1/episodes/7a6b6674-6db0-45ec-b3b2-8286ab88d601/run/cancel'
        with patch.object(api, 'settings', replace(self.settings, local_no_auth=True)), \
                patch.object(api.repo, 'cancel_auto_run', return_value={'cancel_requested': True}) as cancel, \
                TestClient(api.app, base_url='http://localhost') as client:
            self.assertEqual(client.post(url, json={'confirm_cancel': True, 'reason': 'Dừng'}).status_code, 401)
            for body in ({'confirm_cancel': 1, 'reason': 'Dừng'}, {'confirm_cancel': True, 'reason': '  '}):
                self.assertEqual(client.post(url, auth=self.auth, json=body).status_code, 422)
            self.assertEqual(client.post(url, auth=self.auth, json={'confirm_cancel': True, 'reason': 'Dừng'}).status_code, 202)
        cancel.assert_called_once()
