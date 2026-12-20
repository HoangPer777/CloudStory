"""Management contracts and dispatcher fences; no database or provider calls."""
import asyncio
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')

from fastapi.testclient import TestClient
import cloudstory.api as api_module
from cloudstory.persistence.repository import Conflict
from cloudstory.workflows.worker import dispatch_once


EID = '7a6b6674-6db0-45ec-b3b2-8286ab88d601'
RID = 'b883bc42-6b07-47e7-84e8-09f4aa0ec80b'


class LifecycleApiTests(unittest.TestCase):
    def setUp(self):
        self.auth = ('owner', api_module.settings.review_token)
        self.url = f'/api/v1/episodes/{EID}/abandon'
        self.body = {'confirm_abandon': True, 'revision': 1, 'reason': 'Stop unused draft'}

    def test_management_requires_owner_even_when_local_review_has_no_login(self):
        with patch.object(api_module, 'settings', replace(api_module.settings, local_no_auth=True)), \
                TestClient(api_module.app, base_url='http://localhost') as client:
            for method, url, kwargs in (
                ('GET', '/api/v1/live-slots/current', {}),
                ('GET', f'/api/v1/requests/{RID}', {}),
                ('POST', self.url, {'json': self.body}),
                ('POST', '/api/v1/live-slots/release', {'json': {
                    'episode_id': EID, 'confirm_abandon': True, 'reason': 'Stop'}}),
            ):
                with self.subTest(url=url):
                    self.assertEqual(client.request(method, url, **kwargs).status_code, 401)
                    self.assertEqual(client.request(method, url, auth=('owner', 'wrong'), **kwargs).status_code, 401)

    def test_empty_token_cannot_authorize_management_in_local_mode(self):
        with patch.object(api_module, 'settings', replace(api_module.settings, local_no_auth=True, review_token='')), \
                TestClient(api_module.app, base_url='http://localhost') as client:
            self.assertEqual(client.get('/api/v1/live-slots/current', auth=('owner', '')).status_code, 401)

    def test_slot_status_and_no_store(self):
        payload = {'slot': 'empty', 'episode_id': None, 'blockers': [], 'abandon_allowed': False}
        with patch.object(api_module.repo, 'current_live_slot', return_value=payload), \
                TestClient(api_module.app) as client:
            response = client.get('/api/v1/live-slots/current', auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_status_request_uuid_and_missing_request(self):
        with patch.object(api_module.repo, 'generation_request_status', side_effect=KeyError(RID)) as status, \
                TestClient(api_module.app) as client:
            response = client.get(f'/api/v1/requests/{RID}', auth=self.auth)
            invalid = client.get('/api/v1/requests/not-a-uuid', auth=self.auth)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'detail': 'Generation request not found'})
        self.assertEqual(invalid.status_code, 422)
        status.assert_called_once_with(RID)

    def test_abandon_requires_strict_confirmation_revision_and_nonblank_reason(self):
        with patch.object(api_module.repo, 'abandon_episode') as abandon, TestClient(api_module.app) as client:
            for change in ({'confirm_abandon': False}, {'confirm_abandon': 1}, {'confirm_abandon': 'true'},
                           {'reason': '   '}, {'reason': 'x' * 301}, {'revision': 0},
                           {'revision': True}, {'revision': '1'}, {'force': True}):
                with self.subTest(change=change):
                    self.assertEqual(client.post(self.url, auth=self.auth,
                                                json={**self.body, **change}).status_code, 422)
            self.assertEqual(client.post(self.url, auth=self.auth, json={}).status_code, 422)
        abandon.assert_not_called()

    def test_abandon_forwards_revision_and_trimmed_reason(self):
        payload = {'episode_id': EID, 'revision': 1, 'episode_status': 'CANCELLED', 'history_retained': True}
        with patch.object(api_module.repo, 'abandon_episode', return_value=payload) as abandon, \
                TestClient(api_module.app) as client:
            response = client.post(self.url, auth=self.auth, json={**self.body, 'reason': ' Stop '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        abandon.assert_called_once_with(EID, 1, 'Stop')

    def test_abandon_conflict_missing_and_cross_origin(self):
        with patch.object(api_module.repo, 'abandon_episode', side_effect=Conflict('Stale revision')), \
                TestClient(api_module.app) as client:
            self.assertEqual(client.post(self.url, auth=self.auth, json=self.body).status_code, 409)
            self.assertEqual(client.post(self.url, auth=self.auth, json=self.body,
                                         headers={'Origin': 'https://untrusted.example'}).status_code, 403)
        with patch.object(api_module.repo, 'abandon_episode', side_effect=KeyError(EID)), \
                TestClient(api_module.app) as client:
            self.assertEqual(client.post(self.url, auth=self.auth, json=self.body).status_code, 404)


class DispatcherFenceTests(unittest.TestCase):
    def settings(self):
        return SimpleNamespace(task_queue='test-only-queue')

    def repository(self, reserved):
        return Mock(**{
            'pending.return_value': [{'id': EID, 'workflow_id': 'episode-test'}],
            'pending_generation_requests.return_value': [
                {'id': RID, 'workflow_id': 'generation-test', 'kind': 'story'}],
            'reserve_episode_dispatch.return_value': reserved,
            'reserve_generation_dispatch.return_value': reserved,
        })

    def test_stale_candidates_never_start_temporal_when_abandonment_won(self):
        repo = self.repository(False)
        client = SimpleNamespace(start_workflow=AsyncMock())
        asyncio.run(dispatch_once(client, self.settings(), repo))
        client.start_workflow.assert_not_awaited()
        repo.delivered.assert_not_called()
        repo.mark_generation_delivered.assert_not_called()

    def test_reservation_precedes_each_temporal_start(self):
        repo = self.repository(True)
        observed = []

        async def start(*args, **kwargs):
            if kwargs['id'] == 'episode-test':
                repo.reserve_episode_dispatch.assert_called_once_with(EID)
            else:
                repo.reserve_generation_dispatch.assert_called_once_with(RID)
            observed.append(kwargs['id'])

        client = SimpleNamespace(start_workflow=AsyncMock(side_effect=start))
        asyncio.run(dispatch_once(client, self.settings(), repo))
        self.assertEqual(observed, ['episode-test', 'generation-test'])
        repo.delivered.assert_called_once_with(EID)
        repo.mark_generation_delivered.assert_called_once_with(RID)

    def test_lost_temporal_ack_does_not_mark_delivered_or_release_reservation(self):
        repo = self.repository(True)
        repo.pending.return_value = []
        client = SimpleNamespace(start_workflow=AsyncMock(side_effect=TimeoutError('lost start ack')))
        with self.assertRaises(TimeoutError):
            asyncio.run(dispatch_once(client, self.settings(), repo))
        repo.reserve_generation_dispatch.assert_called_once_with(RID)
        repo.mark_generation_delivered.assert_not_called()
