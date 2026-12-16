import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services.chatgpt import ChatGPTService


class LivenessTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_structured_account_errors_survive_transport(self):
        service = ChatGPTService()
        for payload, expected in [({'error': 'invalid_grant'}, 'invalid_grant'),
                                  ({'error': {'code': 'account_deactivated'}}, 'account_deactivated'),
                                  ({'detail': {'code': 'account_deleted'}}, 'account_deleted'),
                                  ({'code': 'user_banned'}, 'user_banned')]:
            with self.subTest(payload=payload):
                response = SimpleNamespace(status_code=400, text='fixture error', json=lambda: payload)
                session = SimpleNamespace(post=AsyncMock(return_value=response))
                with patch.object(service, '_get_session', AsyncMock(return_value=session)):
                    result = await service.refresh_access_token_with_refresh_token(
                        'fixture-rt', 'app_EMoamEEZ73f0CkXaXp7hrann', None, identifier='fixture')
                self.assertFalse(result['success'])
                self.assertEqual(result['error_code'], expected)

    async def test_200_without_account_document_is_not_liveness_evidence(self):
        service = ChatGPTService()
        for document in ({}, [], {'accounts': None}, {'accounts': '<html>challenge</html>'}):
            with patch.object(service, '_make_request', AsyncMock(return_value={
                    'success': True, 'status_code': 200, 'data': document})):
                result = await service.get_account_info('fixture-at', None)
            self.assertFalse(result['success'])

    async def test_free_account_document_is_valid_without_a_team(self):
        service = ChatGPTService()
        with patch.object(service, '_make_request', AsyncMock(return_value={
                'success': True, 'status_code': 200, 'data': {'accounts': {
                    'personal': {'account': {'plan_type': 'free'}, 'entitlement': {}}}}})):
            result = await service.get_account_info('fixture-at', None)
        self.assertTrue(result['success'])
        self.assertEqual(result['accounts'], [])


if __name__ == '__main__':
    unittest.main()
