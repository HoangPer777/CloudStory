import os
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from fastapi.testclient import TestClient

from cloudstory import api
from cloudstory.evaluation.story_quality import DIRECTED, rubric
from cloudstory.story.story_writer import mock_package


class AutoConsoleTests(unittest.TestCase):
    def test_live_activity_is_informational(self):
        self.repo.live_activity.return_value = dict(running=1, reviewing=2)
        with patch.object(api, 'settings', replace(api.settings, live_enabled=True)):
            response = self.client.get('/auto-run-v2', auth=self.auth)
        self.assertIn('Đang sản xuất: 1 · Chờ duyệt: 2', response.text)
        self.assertNotIn('live-slot', response.text)
        self.assertIn('2,00 USD/tháng', response.text)
        self.repo.create_auto_run.assert_not_called()

    def test_home_and_auto_console_default_to_same_directed_request(self):
        self.repo.list.return_value = [{'id': self.eid, 'theme': 'Mây', 'revision': 1, 'provider': 'pipeline_mock',
                                       'policy_version': 'auto-episode/v2', 'pipeline': '2.2',
                                       'status': 'AWAITING_FINAL_APPROVAL'}]
        home = self.client.get('/review', auth=self.auth)
        console = self.client.get('/auto-run-v2', auth=self.auth)
        for response in (home, console):
            self.assertEqual(response.status_code, 200)
            for text in ('Tạo tập mẫu cho Mây', 'directedRequest(', "pipeline:'2.2'", 'cloudstory.auto.v2.pending',
                         '/api/v2/episodes/run', 'Idempotency-Key', "mode:'mock'"):
                self.assertIn(text, response.text)
            self.assertNotIn('/api/v1/stories/generate', response.text)
        self.assertIn('/auto-run-v2/' + self.eid, home.text)
        self.assertIn('Có bản đọc', home.text)
        self.assertIn('id="legacy" hidden', console.text)
        self.assertIn('V2.1 · Tùy chọn cũ', console.text)

    def test_v2_page_and_monitor_are_owner_only(self):
        self.assertEqual(self.client.get('/auto-run-v2').status_code, 401)
        response = self.client.get('/auto-run-v2', auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertIn('/api/v2/episodes/run', response.text)
        self.assertIn('auto_until_final', response.text)
        self.assertIn('auto_repair:el(\'repair\').checked', response.text)
        self.assertIn('value="live" disabled', response.text)
        self.repo.auto_run.return_value = {'policy_version':'auto-episode/v1'}
        self.assertEqual(self.client.get('/auto-run-v2/'+self.eid, auth=self.auth).status_code, 404)

    def test_directed_review_uses_weighted_score_and_reports_the_failed_repair_once(self):
        package = mock_package('Ca sáng', 'AUTO')

        def qc(stage, sequence, passed):
            return {'passed': passed, 'report': {
                'schema_version': DIRECTED, 'stage': stage, 'sequence': sequence,
                'scores': dict.fromkeys(rubric(stage), 9), 'hard_fail': False, 'uncertain': False,
                'targets': [], 'defects': [] if passed else ['SCENE_MISMATCH'],
                'observations': [{'id': 'example', 'result': 'PASS' if passed else 'FAIL', 'evidence': 'Mock'}]}}

        contents = {'story': package['story'], 'direction': package['direction'], 'story_qc': qc('story', None, True),
                    'anchor_draft': {}, 'anchor_draft_qc': qc('panel', 1, False),
                    'image_repair_plan': {'sequence': 1, 'kind': 'anchor', 'conditions': ['Approved framing only']},
                    'image_revision': {'panel': 1}, 'image_revision_qc': qc('panel', 1, False)}
        self.repo.auto_run.return_value = {'policy_version': 'auto-episode/v2', 'expires_at': datetime.now(timezone.utc),
                                           'policy': {'pipeline': '2.2', 'stop_usd': '0.50', 'creative_mode': 'AUTO'}}
        self.repo.get.return_value = {
            'id': self.eid, 'provider': 'pipeline_mock', 'revision': 1, 'theme': 'Ca sáng',
            'approval_mode': 'auto_until_final', 'policy_version': 'auto-episode/v2',
            'status': 'BLOCKED_CONTENT', 'current_stage': 'BLOCKED_CONTENT', 'panels_qc_complete': 0,
            'known_cost_usd': 0, 'cost_unknown': False, 'reader_ready': False, 'download_url': None,
            'auto_run': {'stopped_reason': 'BLOCKED_CONTENT'}, 'approvals': [],
            'operations': [{'name': 'image_revision', 'outcome': 'COMPLETED', 'cost_usd': 0, 'cost_unknown': False}],
            'artifacts': [{'revision': 1, 'kind': k, 'sha256': 'a'*64, 'content': v} for k, v in contents.items()]}
        self.repo.context.return_value = {'snapshot': {}}
        page = self.client.get('/auto-run-v2/' + self.eid, auth=self.auth)
        self.assertEqual(page.status_code, 200)
        for text in ('Cảnh 1 · Bản vẽ lại · Lỗi QC', 'Ảnh gốc chưa đạt', 'Vẽ lại ảnh: 1/1',
                     'Approved framing only', 'Đã có bản sửa', 'Không đạt · đã dừng'):
            self.assertIn(text, page.text)
        self.assertEqual(page.text.count('Cảnh 1 · Bản vẽ lại · 90.0/100'), 1)
        for text in ('id="reader-pdf"', 'id="approve"', 'Tải bộ ZIP', 'id="recover-anchor"'):
            self.assertNotIn(text, page.text)
        generic = self.client.get('/review/' + self.eid, auth=self.auth)
        self.assertEqual(generic.status_code, 200)
        self.assertIn('Biên tập · 90.0/100 · Đạt QC', generic.text)
        self.assertIn('/auto-run-v2/' + self.eid, generic.text)
        self.assertNotIn(' data-kind=', generic.text)

    def setUp(self):
        self.eid = str(uuid4())
        self.path = '/auto-run/' + self.eid
        self.auth = ('owner', 'test-only-' * 5)
        settings = replace(api.settings, local_no_auth=True, live_enabled=False, review_token=self.auth[1])
        self.enterContext(patch.object(api, 'settings', settings))
        self.repo = self.enterContext(patch.object(api, 'repo'))
        self.client = TestClient(api.app, base_url='http://localhost')

    def test_owner_even_with_local_bypass(self):
        for path in ('/auto-run', self.path):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.repo.auto_run.assert_not_called()

    def test_create_defaults(self):
        r = self.client.get('/auto-run', auth=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertIn('value="mock" checked', r.text)
        self.assertIn('value="live" disabled', r.text)
        self.assertIn('stop-between-calls', r.text)
        self.assertIn('max="0.50"', r.text)
        self.assertNotIn(self.auth[1], r.text)

    def test_non_auto_and_invalid_uuid(self):
        self.repo.auto_run.return_value = None
        self.assertEqual(self.client.get('/auto-run/not-uuid', auth=self.auth).status_code, 422)
        self.assertEqual(self.client.get(self.path, auth=self.auth).status_code, 404)

    def test_monitor_uses_stored_threshold_only(self):
        self.repo.auto_run.return_value = {'policy': {'stop_usd':'0.23', 'panels':5}, 'request':'private-spec'}
        r = self.client.get(self.path, auth=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertIn('0.23 USD', r.text)
        self.assertNotIn('private-spec', r.text)
        self.assertNotIn('id="create"', r.text)
        self.assertIn('/review/' + self.eid, r.text)

    def test_auto_review_no_manual_buttons(self):
        self.repo.get.return_value = dict(id=self.eid, provider='pipeline_mock', revision=1,
            status='AWAITING_STORY_APPROVAL', approval_mode='auto', theme='Mây', operations=[],
            artifacts=[dict(kind='story',revision=1,sha256='abc',content=dict(title='Mây',panels=[]))], approvals=[])
        self.repo.context.return_value = {'snapshot':{}}
        r = self.client.get('/review/' + self.eid, auth=self.auth)
        self.assertIn(self.path, r.text)
        self.assertNotIn(' data-kind=', r.text)
        self.assertNotIn('id="generate-all-panels"', r.text)
