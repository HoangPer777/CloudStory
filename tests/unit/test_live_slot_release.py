import os
import unittest
from unittest.mock import patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
from cloudstory.api import app
import cloudstory.api as api_module
import cloudstory.persistence.repository as repository_module
from cloudstory.persistence.repository import Conflict, Repository


EPISODE_ID = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'


class FakeResult:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self, *, operation=None, request=None, slot_episode=EPISODE_ID):
        self.operation = operation
        self.request = request
        self.slot_episode = slot_episode
        self.episode_status = 'AWAITING_ANCHOR_APPROVAL'
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, query, params=None):
        normalized = ' '.join(query.split())
        self.queries.append((normalized, params))
        if 'SELECT * FROM episodes WHERE id=%s FOR UPDATE' in normalized:
            return FakeResult({'id': EPISODE_ID, 'provider': 'live', 'status': self.episode_status})
        if 'SELECT episode_id FROM live_experiment_slot' in normalized:
            return FakeResult({'episode_id': self.slot_episode} if self.slot_episode else None)
        if 'SELECT name FROM operations' in normalized:
            if self.operation and self.operation.get('error_status') in (402, 404) and not self.operation.get('cost_unknown', True):
                return FakeResult()
            return FakeResult(self.operation)
        if 'SELECT id FROM generation_requests' in normalized:
            return FakeResult(self.request)
        if normalized.startswith('UPDATE episodes SET status='):
            self.episode_status = params[0]
            return FakeResult()
        if normalized.startswith('DELETE FROM live_experiment_slot'):
            if self.slot_episode == params[0]:
                self.slot_episode = None
                return FakeResult({'episode_id': params[0]})
            return FakeResult()
        return FakeResult()


class LiveSlotReleaseTests(unittest.TestCase):
    def test_release_cancels_incomplete_episode_and_keeps_history(self):
        connection = FakeConnection()
        with patch.object(repository_module, 'connect', return_value=connection):
            result = Repository('postgresql://unused').release_live_slot(EPISODE_ID, 'Starting a new approved test')

        self.assertEqual(result, {'episode_id': EPISODE_ID, 'status': 'CANCELLED'})
        self.assertIsNone(connection.slot_episode)
        statements = [query for query, _ in connection.queries]
        self.assertTrue(any(query.startswith('UPDATE episodes SET status=') for query in statements))
        self.assertTrue(any(query.startswith('INSERT INTO episode_events') for query in statements))
        self.assertTrue(any(query.startswith('DELETE FROM live_experiment_slot') for query in statements))
        self.assertFalse(any(query.startswith('DELETE FROM episodes') for query in statements))

    def test_release_refuses_unknown_paid_operation_without_unlocking(self):
        connection = FakeConnection(operation={'name': 'anchor'})
        with patch.object(repository_module, 'connect', return_value=connection):
            with self.assertRaisesRegex(Conflict, 'in flight or has an unresolved outcome'):
                Repository('postgresql://unused').release_live_slot(EPISODE_ID, 'Abandon')

        self.assertEqual(connection.slot_episode, EPISODE_ID)
        self.assertFalse(any(query.startswith('DELETE FROM live_experiment_slot') for query, _ in connection.queries))

    def test_release_allows_confirmed_http_rejections(self):
        connection = FakeConnection(operation={
            'name': 'anchor', 'error_status': 402, 'cost_unknown': False,
        })
        with patch.object(repository_module, 'connect', return_value=connection):
            result = Repository('postgresql://unused').release_live_slot(EPISODE_ID, 'Confirmed provider rejection')

        self.assertEqual(result['status'], 'CANCELLED')
        self.assertIsNone(connection.slot_episode)

    def test_release_still_refuses_rejection_with_unknown_cost(self):
        connection = FakeConnection(operation={
            'name': 'anchor', 'error_status': 404, 'cost_unknown': True,
        })
        with patch.object(repository_module, 'connect', return_value=connection):
            with self.assertRaisesRegex(Conflict, 'unresolved outcome'):
                Repository('postgresql://unused').release_live_slot(EPISODE_ID, 'Abandon')

        self.assertEqual(connection.slot_episode, EPISODE_ID)
        self.assertFalse(any(query.startswith('DELETE FROM live_experiment_slot') for query, _ in connection.queries))

    def test_release_refuses_reserved_generation_request(self):
        connection = FakeConnection(request={'id': 'reserved-before-temporal-start'})
        with patch.object(repository_module, 'connect', return_value=connection):
            with self.assertRaisesRegex(Conflict, 'unresolved outcome'):
                Repository('postgresql://unused').release_live_slot(EPISODE_ID, 'Abandon')
        self.assertEqual(connection.slot_episode, EPISODE_ID)

    def test_release_requires_episode_to_own_slot(self):
        connection = FakeConnection(slot_episode='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
        with patch.object(repository_module, 'connect', return_value=connection):
            with self.assertRaisesRegex(Conflict, 'does not hold the live experiment slot'):
                Repository('postgresql://unused').release_live_slot(EPISODE_ID, 'Abandon')

        self.assertFalse(any(query.startswith('DELETE FROM live_experiment_slot') for query, _ in connection.queries))

    def test_release_endpoint_requires_auth_and_explicit_confirmation(self):
        body = {'episode_id': EPISODE_ID, 'confirm_abandon': True, 'reason': 'Create a new live story'}
        with patch.object(api_module.repo, 'release_live_slot', return_value={'status': 'CANCELLED'}) as release:
            with TestClient(app) as client:
                unauthorized = client.post('/api/v1/live-slots/release', json=body)
                invalid = client.post(
                    '/api/v1/live-slots/release', auth=('owner', api_module.settings.review_token),
                    json={**body, 'confirm_abandon': False},
                )
                response = client.post(
                    '/api/v1/live-slots/release', auth=('owner', api_module.settings.review_token), json=body,
                )

        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['history_retained'])
        release.assert_called_once_with(EPISODE_ID, 'Create a new live story')


if __name__ == '__main__':
    unittest.main()
