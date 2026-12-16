import asyncio
import json
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select

import test_workbench as fixtures
from app.models import (AssetReservation, CredentialDeliveryRecord, CustomerActionReceipt, RedemptionCode,
    RedemptionQueueJob, RedemptionQueueEvent, RedemptionQueueConfirmation, Setting, Team, RedemptionRecord)
from app.routes.redeem import RedeemRequest
from app.services import redemption_queue as queue
from app.services import customer_confirmation
from app.services.encryption import encryption_service
from app.services.chatgpt import ChatGPTService
from app.utils.time_utils import get_now
from starlette.requests import Request


class RedemptionQueueTests(unittest.IsolatedAsyncioTestCase):
    config=fixtures.WorkbenchTests.config
    token=fixtures.WorkbenchTests.token
    asset=fixtures.WorkbenchTests.asset

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        queue_patches = [
            patch.object(queue, "AsyncSessionLocal", self.Session),
            patch("app.routes.redemption_tasks.AsyncSessionLocal", self.Session),
            patch("app.routes.redeem._enforce_turnstile", AsyncMock()),
        ]
        self.patches.extend(queue_patches)
        # Concurrent submissions must share one patch scope to restore the real gate.
        for item in queue_patches:
            item.start()
        async with self.Session() as db:
            db.add_all([Team(id=100+i, email=f"owner-{i}@example.com",
                team_name=f"Synthetic queue team {i}",
                access_token_encrypted="fixture", account_id=f"fixture-account-{i}",
                current_members=0, max_members=20, status="active", pool_type="normal",
                warranty_seat_enabled=False) for i in range(5)])
            await db.commit()
        self.request=Request({"type":"http","method":"POST","path":"/redeem/confirm","headers":[(b"user-agent",b"queue-test")],"client":("198.51.100.10",12345)})

    async def asyncTearDown(self):
        await queue.shutdown()
        await fixtures.WorkbenchTests.asyncTearDown(self)

    async def payload(self,number=1,*,email=None,json_mode=False):
        self.n+=1
        email = email or f"customer-{number}-{self.n}@example.com"
        async with self.Session() as db:
            code=RedemptionCode(code=f"QUEUE-{number}-{self.n}",status="unused",delivery_mode_snapshot="json" if json_mode else "invite",seat_type="standard")
            db.add(code);await db.commit();code_id=code.id
        if json_mode:
            aid,*_=await self.asset(email=f"asset-{number}-{self.n}@example.test")
            async with self.Session() as db:
                from app.models import CredentialAsset
                asset=await db.get(CredentialAsset,aid);asset.status="reserved";asset.reserved_code_id=code_id
                db.add(AssetReservation(asset_id=aid,redemption_code_id=code_id,status="reserved"));await db.commit()
        payload=RedeemRequest(code=code.code,email=None if json_mode else email,accepted=True)
        from app.routes.redeem import _confirmation_subject
        async with self.Session() as db:
            subject=await _confirmation_subject(payload,db)
        payload.confirmation_token=customer_confirmation.preview(subject)["confirmation_token"]
        return payload

    async def submit(self,payload):
        return await queue.submit(payload,self.request)

    async def drain(self):
        for _ in range(20):
            if not queue.RUNNING:
                return
            await asyncio.gather(*list(queue.RUNNING.values()),return_exceptions=True)
        self.fail("workers did not finish")

    async def test_confirmation_required_nonce_replay_alias_lookup_and_same_card_exclusion(self):
        payload=await self.payload()
        invalid=payload.model_copy(update={"accepted":False})
        with self.assertRaises(Exception):await self.submit(invalid)
        first,second=await asyncio.gather(self.submit(payload),self.submit(payload))
        self.assertEqual(first["task_token"],second["task_token"])
        self.assertEqual((await queue.lookup(payload.confirmation_token))["queue_number"],first["queue_number"])
        from app.routes.redeem import _confirmation_subject
        async with self.Session() as db:
            subject=await _confirmation_subject(payload,db)
        new_confirmation=payload.model_copy(update={"confirmation_token":customer_confirmation.preview(subject)["confirmation_token"]})
        third=await self.submit(new_confirmation)
        self.assertEqual(third["queue_number"],first["queue_number"])
        self.assertEqual((await queue.lookup(new_confirmation.confirmation_token))["queue_number"],first["queue_number"])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueJob)),1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)),2)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueConfirmation)),2)
            self.assertEqual((await db.scalar(select(RedemptionCode))).status,"unused")

    async def test_fifo_three_worker_bound_real_position_and_cancel(self):
        async with self.Session() as db:
            db.add(Setting(key="redemption_concurrency", value="3"))
            await db.commit()
        values=[await self.submit(await self.payload(i)) for i in range(5)]
        self.assertEqual(values[-1]["ahead_count"],4)
        release=asyncio.Event();started=[]
        async def execute(jid,owner):
            started.append(jid);await release.wait();return {"success":True,"message":"fixture complete"}
        with patch.object(queue,"_executor",execute):
            await asyncio.gather(queue.tick(),queue.tick())
            for _ in range(10):
                if len(started)==3:break
                await asyncio.sleep(0)
            self.assertEqual(started,[item["queue_number"] for item in values[:3]])
            last=await queue.get_status(values[-1]["task_token"])
            self.assertEqual((last["ahead_count"],last["running_count"],last["position"]),(4,3,5))
            cancelled=await queue.cancel(values[3]["task_token"])
            self.assertEqual(cancelled["status"],"cancelled")
            self.assertEqual((await queue.get_status(values[-1]["task_token"]))["ahead_count"],3)
            release.set();await self.drain();await queue.tick();await self.drain()
        self.assertEqual(started,[item["queue_number"] for item in values[:3]]+[values[-1]["queue_number"]])

    async def test_five_distinct_teams_dispatch_and_busy_team_remains_queued(self):
        async with self.Session() as db:
            db.add(Setting(key="redemption_concurrency", value="5"))
            await db.commit()
        payloads = [await self.payload(i) for i in range(6)]
        values = [await self.submit(payload) for payload in payloads]
        started, release = [], asyncio.Event()
        async def execute(jid, owner):
            async with self.Session() as db:
                started.append((jid, (await db.get(RedemptionQueueJob, jid)).target_team_id))
            await release.wait()
            return {"success": True, "message": "fixture complete"}
        with patch.object(queue, "_executor", execute):
            await queue.tick()
            for _ in range(100):
                if len(started) == 5:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(started), 5)
            self.assertEqual(len({team for _, team in started}), 5)
            self.assertNotIn(None, {team for _, team in started})
            self.assertEqual((await queue.get_status(values[-1]["task_token"]))["status"], "queued")
            release.set()
            await self.drain()
            await queue.tick()
            await self.drain()
        self.assertEqual(len(started), 6)

    async def test_dispatch_does_not_wait_for_official_review(self):
        review = AsyncMock(side_effect=AssertionError("Review must not run in submission"))
        with patch.object(queue, "reconcile_review_jobs", review):
            await queue.tick()
        review.assert_not_awaited()

    async def test_no_available_seat_finishes_existing_queue_without_consuming(self):
        payload = await self.payload()
        value = await self.submit(payload)
        async with self.Session() as db:
            from sqlalchemy import update
            await db.execute(update(Team).values(status="error"))
            await db.commit()
        with patch.object(queue, "_executor", AsyncMock(side_effect=AssertionError("No invite permitted"))) as executor:
            await queue.tick()
        executor.assert_not_awaited()
        status = await queue.get_status(value["task_token"])
        self.assertEqual(status["status"], "failed")
        self.assertIn("未扣次数", status["message"])
        async with self.Session() as db:
            code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == payload.code))
            self.assertEqual(code.status, "unused")
            self.assertEqual(code.used_redemptions or 0, 0)
            self.assertEqual(code.reserved_redemptions or 0, 0)
            receipt = await db.scalar(select(CustomerActionReceipt))
            self.assertEqual(receipt.outcome, "failed")
        with self.assertRaises(Exception) as blocked:
            await self.submit(await self.payload(2))
        self.assertEqual(blocked.exception.status_code, 409)

    async def test_busy_eligible_team_stays_queued_without_timeout(self):
        payload = await self.payload()
        value = await self.submit(payload)
        async with self.Session() as db:
            job = await db.get(RedemptionQueueJob, value["queue_number"])
            ready, target, reason = await queue._dispatch_team(db, job, {100, 101, 102, 103, 104})
            self.assertFalse(ready)
            self.assertIn(target, {100, 101, 102, 103, 104})
            self.assertIn("排队", reason)
            # Even an old queued job must not be released merely because it waited.
            job.created_at = get_now() - timedelta(days=30)
            await db.commit()
        with patch.object(queue, "_dispatch_team", AsyncMock(return_value=(False, target, "可兑换 Team 正在处理其他兑换，您正在排队中，等待处理"))):
            await queue.tick()
        self.assertEqual((await queue.get_status(value["task_token"]))["status"], "queued")

    async def test_unsent_interrupted_request_releases_only_its_own_card_claim(self):
        value = await self.submit(await self.payload())
        async with self.Session() as db:
            job = await db.get(RedemptionQueueJob, value["queue_number"])
            job.status, job.run_token, job.claim_token = "processing", "interrupted", "owned-claim"
            card = await db.get(RedemptionCode, job.redemption_code_id)
            card.redeeming_token, card.redeeming_at = "owned-claim", get_now()
            await db.commit()
        await queue.recover()
        self.assertEqual((await queue.get_status(value["task_token"]))["status"], "failed")
        async with self.Session() as db:
            card = await db.scalar(select(RedemptionCode))
            self.assertEqual(card.status, "unused")
            self.assertIsNone(card.redeeming_token)

    async def test_unknown_identity_never_releases_and_successful_card_never_reopens(self):
        value = await self.submit(await self.payload())
        async with self.Session() as db:
            team = Team(email="owner@example.com", access_token_encrypted="fixture", account_id="fixture-team")
            db.add(team)
            await db.flush()
            job = await db.get(RedemptionQueueJob, value["queue_number"])
            job.status, job.invite_phase = "needs_review", "uncertain"
            job.target_team_id, job.claim_token = team.id, "claim"
            job.finished_at = get_now() - timedelta(minutes=10)
            card = await db.get(RedemptionCode, job.redemption_code_id)
            card.redeeming_token, card.redeeming_at = "claim", get_now()
            await db.commit()
        observed = {"success": True, "complete": True, "present": False,
                    "absence_verified": False, "account_id": "fixture-team"}
        with patch("app.services.member_identity.member_identity_service.inspect", AsyncMock(return_value=observed)):
            result = await queue.reconcile_review_jobs()
            self.assertEqual(result["released"], 0)
        async with self.Session() as db:
            card = await db.scalar(select(RedemptionCode))
            self.assertEqual(card.redeeming_token, "claim")
            card.status = "used"
            (await db.get(RedemptionQueueJob, value["queue_number"])).lease_expires_at = None
            await db.commit()
        inspect = AsyncMock(return_value={**observed, "absence_verified": True})
        with patch("app.services.member_identity.member_identity_service.inspect", inspect):
            result = await queue.reconcile_review_jobs()
        inspect.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.scalar(select(RedemptionCode))).status, "used")

    async def test_backpressure_does_not_consume_confirmation_or_card(self):
        with patch.object(queue,"MAX_QUEUED",1):
            await self.submit(await self.payload(1))
            second=await self.payload(2)
            with self.assertRaises(Exception) as error:await self.submit(second)
            self.assertEqual(error.exception.status_code,429)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)),1)
            self.assertEqual((await db.scalar(select(RedemptionCode).where(RedemptionCode.code==second.code))).status,"unused")

    async def test_real_json_delivery_atomic_result_replay_keeps_asset_and_audit(self):
        payload=await self.payload(json_mode=True)
        value=await self.submit(payload)
        await queue.tick();await self.drain()
        status=await queue.get_status(value["task_token"])
        self.assertEqual(status["status"],"completed",status)
        self.assertTrue(status["result"]["download_url"].startswith("/redeem/delivery/"))
        again=await self.submit(payload)
        self.assertEqual(again["queue_number"],value["queue_number"])
        self.assertEqual(again["result"]["download_url"],status["result"]["download_url"])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDeliveryRecord)),1)
            row=await db.scalar(select(CredentialDeliveryRecord))
            self.assertEqual(row.issued_ip,"198.51.100.10")
            task=await db.scalar(select(RedemptionQueueJob));task.status="processing";task.run_token="crashed";await db.commit()
        await queue.recover()
        self.assertEqual((await queue.get_status(value["task_token"]))["result"]["download_url"],status["result"]["download_url"])

    async def test_uncertain_invite_restart_does_not_reexecute_or_truncate(self):
        first=await self.submit(await self.payload(1));second=await self.submit(await self.payload(2))
        calls=[]
        async def execute(jid,owner):
            calls.append(jid)
            queue._context.get()["invite_phase"]="sending"
            raise TimeoutError("lost response")
        with patch.object(queue,"_executor",execute):
            await queue.tick();await self.drain()
        self.assertEqual((await queue.get_status(first["task_token"]))["status"],"needs_review")
        async with self.Session() as db:
            row=await db.scalar(select(RedemptionQueueJob).where(RedemptionQueueJob.id==first["queue_number"]))
            db.add_all([RedemptionQueueEvent(task_id=row.id,stage="fixture",message=f"original-{i}") for i in range(410)])
            await db.commit();before=await db.scalar(select(func.count()).select_from(RedemptionQueueEvent))
        await queue.recover();await queue.recover()
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueEvent)),before)
        with patch.object(queue,"_executor",AsyncMock(return_value={"success":True})) as executor:
            await queue.tick();await self.drain()
            self.assertEqual(executor.call_count,1)
        self.assertEqual(calls,[first["queue_number"]])
        self.assertEqual((await queue.get_status(second["task_token"]))["status"],"completed")

    async def test_invite_intent_survives_rollback_and_transport_no_retry(self):
        value=await self.submit(await self.payload())
        async with self.Session() as db:
            task=await db.get(RedemptionQueueJob,value["queue_number"]);task.status="processing";task.run_token="owner"
            team=Team(email="owner@example.test",access_token_encrypted="fixture",account_id="team",team_name="Fixture",status="active")
            db.add(team);await db.commit();team_id=team.id
        token=queue._context.set({"id":value["queue_number"],"owner":"owner","invite_phase":"none"})
        try:
            async with self.Session() as db:
                await queue.before_invite(db,"unused",team_id,"claim")
                await queue.after_invite(db,{"success":True,"status_code":200})
                record=RedemptionRecord(code=(await db.scalar(select(RedemptionCode))).code,email="customer@example.com",team_id=team_id,account_id="team")
                db.add(record);await db.flush();await queue.link_record(db,record)
                await db.rollback()
            self.assertTrue(queue.uncertain_invite())
            self.assertTrue(queue.forbid_invite_retry())
            client=ChatGPTService();transport=AsyncMock(side_effect=TimeoutError("fixture network"))
            with patch.object(client,"_get_session",AsyncMock(return_value=SimpleNamespace(post=transport))), \
                 patch("app.services.multi_account_warranty.external_member_guard") as guard:
                guard.return_value.__aenter__.return_value = SimpleNamespace(resolve=AsyncMock())
                result=await client.send_invite("fixture","account","customer@example.com",None)
            self.assertFalse(result["success"]);self.assertEqual(transport.await_count,1)
            self.assertFalse(transport.call_args.kwargs["json"]["resend_emails"])
        finally:queue._context.reset(token)
        await queue.recover()
        self.assertEqual((await queue.get_status(value["task_token"]))["status"],"needs_review")

    async def test_full_invite_flow_lost_response_sends_once_without_local_hold(self):
        from test_redeem_flow import StubTeamService, StubRedemptionService
        from app.services.redeem_flow import RedeemFlowService
        async with self.Session() as db:
            team=Team(email="owner@example.test",access_token_encrypted="fixture",account_id="team-flow",team_name="Fixture",
                current_members=2,max_members=10,status="active",pool_type="normal",warranty_seat_enabled=False)
            db.add(team);await db.commit();tid=team.id
        payload=await self.payload()
        payload.team_id=tid
        from app.routes.redeem import _confirmation_subject
        async with self.Session() as db:subject=await _confirmation_subject(payload,db)
        payload.confirmation_token=customer_confirmation.preview(subject)["confirmation_token"]
        value=await self.submit(payload)
        service=RedeemFlowService();service.team_service=StubTeamService();service.redemption_service=StubRedemptionService()
        service.chatgpt_service=SimpleNamespace(send_invite=AsyncMock(return_value={"success":False,"status_code":0,"error":"lost response"}))
        snapshot={"capacity":{"default":{"paid":10,"occupied":2,"available":8}},"members":[],"invites":[]}
        with patch("app.routes.redeem.redeem_flow_service",service),patch("app.register.workspace_allocation.live_snapshot",AsyncMock(return_value=snapshot)):
            await queue.tick();await self.drain()
        current=await queue.get_status(value["task_token"])
        self.assertEqual(current["status"],"needs_review",current)
        self.assertEqual(service.chatgpt_service.send_invite.await_count,1)
        async with self.Session() as db:
            task=await db.get(RedemptionQueueJob,value["queue_number"])
            code=await db.get(RedemptionCode,task.redemption_code_id)
            self.assertEqual(code.status,"unused");self.assertEqual(code.redeeming_token,task.claim_token)
            self.assertEqual((await db.get(Team,tid)).current_members,2)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionRecord)),0)

    async def test_execution_timeout_frees_slot_and_known_not_sent_can_fail(self):
        value=await self.submit(await self.payload())
        async def hangs(jid,owner):await asyncio.Event().wait()
        with patch.object(queue,"_executor",hangs),patch.object(queue,"EXECUTION_TIMEOUT",0.01):
            await queue.tick();await self.drain()
        self.assertEqual((await queue.get_status(value["task_token"]))["status"],"failed")
        self.assertFalse(queue.RUNNING)

    async def test_public_events_and_receipt_error_redact_card_token_and_download_urls(self):
        payload=await self.payload();value=await self.submit(payload)
        secret_message=f'''失败 code={payload.code} /redeem/delivery/hidden-link Authorization: Bearer hidden-bearer 'refresh_token': 'hidden-refresh' https://example.test/?token=hidden-query {value['task_token']}'''
        with patch.object(queue,"_executor",AsyncMock(return_value={"success":False,"error":secret_message})):
            await queue.tick();await self.drain()
        current=await queue.get_status(value["task_token"])
        async with self.Session() as db:
            messages=list((await db.scalars(select(RedemptionQueueEvent.message))).all())
            messages.extend((await db.scalars(select(CustomerActionReceipt.message))).all())
        all_text=json.dumps([current["message"],*messages],ensure_ascii=False)
        for secret in (payload.code,value["task_token"],"hidden-link","hidden-bearer","hidden-refresh","hidden-query"):
            self.assertNotIn(secret,all_text)


if __name__=="__main__":unittest.main()
