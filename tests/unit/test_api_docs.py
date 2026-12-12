import os
import unittest

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module


class ApiDocsTests(unittest.TestCase):
    def test_docs_and_openapi_require_authentication(self):
        with TestClient(app) as client:
            docs = client.get('/docs')
            schema = client.get('/openapi.json')

        self.assertEqual(docs.status_code, 401)
        self.assertEqual(schema.status_code, 401)

    def test_authenticated_docs_and_openapi_are_available(self):
        auth = ('owner', api_module.settings.review_token)
        with TestClient(app) as client:
            docs = client.get('/docs', auth=auth)
            schema = client.get('/openapi.json', auth=auth)

        self.assertEqual(docs.status_code, 200)
        self.assertIn('Swagger UI', docs.text)
        self.assertIn('/openapi.json', docs.text)
        self.assertEqual(schema.status_code, 200)
        self.assertIn('/api/v1/stories/generate', schema.json()['paths'])

    def test_cdn_policy_is_limited_to_swagger_docs(self):
        auth = ('owner', api_module.settings.review_token)
        with TestClient(app) as client:
            docs = client.get('/docs', auth=auth)
            schema = client.get('/openapi.json', auth=auth)

        docs_csp = docs.headers['content-security-policy']
        schema_csp = schema.headers['content-security-policy']
        self.assertIn('https://cdn.jsdelivr.net', docs_csp)
        self.assertIn("style-src 'self' 'unsafe-inline'", docs_csp)
        self.assertNotIn('https://cdn.jsdelivr.net', schema_csp)


if __name__ == '__main__':
    unittest.main()
