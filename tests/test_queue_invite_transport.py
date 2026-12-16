import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from app.services.chatgpt import ChatGPTService

class QueueInviteTransportTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  guard_patch=patch('app.services.multi_account_warranty.external_member_guard')
  guard=guard_patch.start();self.addCleanup(guard_patch.stop)
  guard.return_value.__aenter__.return_value=SimpleNamespace(resolve=AsyncMock())
 async def test_unknown_invite_response_is_never_replayed_by_transport(self):
  service=ChatGPTService()
  transport=SimpleNamespace(post=AsyncMock(side_effect=TimeoutError('unknown server outcome')))
  with patch.object(service,'_get_session',AsyncMock(return_value=transport)),patch('app.services.redemption_queue.in_queue_execution',return_value=True):
   result=await service.send_invite('fixture','workspace','fixture@example.com',None,seat_type='premium')
  self.assertFalse(result['success']);self.assertEqual(result['status_code'],0)
  transport.post.assert_awaited_once();self.assertFalse(transport.post.call_args.kwargs['json']['resend_emails'])
 async def test_server_error_does_not_replay_queue_invitation(self):
  service=ChatGPTService();transport=SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(status_code=503)))
  with patch.object(service,'_get_session',AsyncMock(return_value=transport)),patch('app.services.redemption_queue.in_queue_execution',return_value=True):
   result=await service.send_invite('fixture','workspace','fixture@example.com',None)
  self.assertEqual(result['status_code'],503);transport.post.assert_awaited_once()
