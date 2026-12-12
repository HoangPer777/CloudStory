import os
import unittest

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module


class ManualConsoleTests(unittest.TestCase):
    def test_manual_page_requires_authentication(self):
        with TestClient(app) as client:
            response = client.get('/manual')

        self.assertEqual(response.status_code, 401)

    def test_manual_page_exposes_three_manual_actions(self):
        with TestClient(app) as client:
            response = client.get('/manual', auth=('owner', api_module.settings.review_token))

        self.assertEqual(response.status_code, 200)
        self.assertIn('Tạo truyện chữ', response.text)
        self.assertIn('Tạo một panel', response.text)
        self.assertIn('Giải phóng slot live', response.text)
        self.assertIn('/api/v1/stories/generate', response.text)
        self.assertIn('/api/v1/live-slots/release', response.text)


if __name__ == '__main__':
    unittest.main()
