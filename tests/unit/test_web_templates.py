import os
import unittest
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module


class WebTemplateTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.auth = ('owner', api_module.settings.review_token)

    def tearDown(self):
        self.client.close()

    def assert_utf8_html(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/html; charset=utf-8', response.headers['content-type'].lower())
        self.assertIn('charset="utf-8"', response.text.lower())
        self.assertNotIn('\ufffd', response.text)

    def test_review_list_renders_vietnamese_utf8(self):
        with patch.object(api_module.repo, 'list', return_value=[]):
            response = self.client.get('/review', auth=self.auth)

        self.assert_utf8_html(response)
        self.assertIn('Xưởng truyện của Mây', response.text)

    def test_review_list_renders_unknown_episode(self):
        episode = {
            'id': '7a6b6674-6db0-45ec-b3b2-8286ab88d601', 'provider': 'mock',
            'status': 'UNKNOWN', 'revision': 1, 'theme': 'Câu chuyện chưa rõ kết quả',
        }
        with patch.object(api_module.repo, 'list', return_value=[episode]):
            response = self.client.get('/review', auth=self.auth)

        self.assert_utf8_html(response)
        self.assertIn('Câu chuyện chưa rõ kết quả', response.text)

    def test_episode_page_labels_cancelled_episode_in_vietnamese(self):
        episode_id = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
        episode = {
            'id': episode_id, 'provider': 'mock', 'status': 'CANCELLED', 'revision': 1,
            'theme': 'Chủ đề kiểm tra tiếng Việt', 'workflow_id': 'episode-' + episode_id,
            'artifacts': [], 'approvals': [], 'operations': [],
        }
        with patch.object(api_module.repo, 'get', return_value=episode):
            response = self.client.get(f'/review/{episode_id}', auth=self.auth)

        self.assert_utf8_html(response)
        self.assertIn('Đã hủy workflow', response.text)
        self.assertIn('kết quả đã lưu vẫn có thể xem', response.text)

    def test_manual_page_renders_vietnamese_utf8(self):
        response = self.client.get('/manual', auth=self.auth)

        self.assert_utf8_html(response)
        self.assertIn('Điều khiển thủ công', response.text)


if __name__ == '__main__':
    unittest.main()
