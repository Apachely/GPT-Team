import asyncio
import base64
import io
from concurrent.futures import ThreadPoolExecutor
import unittest

from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
from sqlalchemy import func, select
from unittest.mock import patch
from app.dependencies.auth import require_agent
from app.models import WarrantyTicket, WarrantyTicketAttachment, WarrantyTicketMessage
from app.services import support_images
from tests import test_workspace_refactor


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workspace_refactor.WorkspaceRefactorTests()
        self.fixture.setUp()
        self.client = self.fixture.client
        asyncio.run(self.fixture.seed_commerce())
        self.client.app.dependency_overrides[require_agent] = lambda: {"principal_id": 2, "role": "agent"}
        response = self.client.post("/agent/support", json={"order_id": 1, "reason": "Synthetic original question"})
        self.assertEqual(response.status_code, 200, response.text)
        self.id = response.json()["ticket_id"]

    def tearDown(self):
        self.fixture.tearDown()

    def conversation(self, prefix="agent"):
        response = self.client.get(f"/{prefix}/support/{self.id}/conversation")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def payload(self, body, key, prefix="agent", **extra):
        return {"body": body, "revision": self.conversation(prefix)["ticket"]["revision"],
                "client_key": key, **extra}

    def send(self, payload, prefix="agent"):
        return self.client.post(f"/{prefix}/support/{self.id}/messages", json=payload)

    def test_continuous_replies_preserve_every_message(self):
        for body, key, prefix, status in [
            ("member first", "member-first", "agent", None),
            ("member second", "member-second", "agent", None),
            ("admin first", "admin-first", "admin", "reviewing"),
            ("admin second", "admin-second", "admin", "waiting_user"),
        ]:
            response = self.send(self.payload(body, key, prefix, status=status), prefix)
            self.assertEqual(response.status_code, 200, response.text)
        data = self.conversation()
        self.assertEqual([m["body"] for m in data["messages"]],
                         ["Synthetic original question", "member first", "member second", "admin first", "admin second"])
        self.assertTrue(data["ticket"]["can_reply"])
        self.assertEqual(data["ticket"]["status"], "waiting_user")

    def test_real_application_entrypoint_mounts_conversation_subrouter(self):
        from app.main import app
        from app.services import audit
        with patch.dict(app.dependency_overrides, self.client.app.dependency_overrides, clear=True), \
             patch.object(audit.audit_service, "enqueue"):
            client = TestClient(app, raise_server_exceptions=True)
            try:
                response = client.get("/agent/support/inbox")
                self.assertEqual(response.status_code, 200, response.text)
                detail = client.get(f"/agent/support/{self.id}/conversation")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["ticket"]["id"], self.id)
            finally:
                client.close()

    def test_ownership_and_admin_access(self):
        payload = self.payload("private", "private-message")
        self.client.app.dependency_overrides[require_agent] = lambda: {"principal_id": 3, "role": "agent"}
        self.assertEqual(self.client.get(f"/agent/support/{self.id}/conversation").status_code, 404)
        self.assertEqual(self.send(payload).status_code, 404)
        self.assertEqual(self.client.get("/agent/support/inbox").json()["total"], 0)
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/admin/support/inbox").status_code, 401)

    def test_order_options_only_include_owned_orders_and_creation_rechecks_ownership(self):
        data = self.client.get("/agent/support/order-options").json()
        self.assertTrue(any(row["id"] == 1 for row in data["items"]))
        self.assertEqual(self.client.get("/agent/support/order-options?q=AG-00000001").json()["items"][0]["id"], 1)
        self.assertEqual(self.client.get("/agent/support/order-options?q=absent-product").json()["items"], [])
        self.assertNotIn("codes", data["items"][0])
        self.client.app.dependency_overrides[require_agent] = lambda: {"principal_id": 3, "role": "agent"}
        other = self.client.get("/agent/support/order-options").json()
        self.assertFalse(any(row["id"] == 1 for row in other["items"]))
        self.assertEqual(self.client.post("/agent/support", json={"order_id": 1, "reason": "Forbidden cross-account"}).status_code, 404)

    def test_order_options_keyset_pagination_does_not_repeat_rows(self):
        from app.models import AgentOrder
        async def seed():
            async with self.fixture.Session() as db:
                db.add_all([AgentOrder(agent_id=2, idempotency_key=f"support-option-{n}", total_amount=100)
                            for n in range(25)])
                await db.commit()
        asyncio.run(seed())
        first = self.client.get("/agent/support/order-options").json()
        self.assertEqual(len(first["items"]), 20)
        second = self.client.get(f"/agent/support/order-options?before_id={first['next_before_id']}").json()
        self.assertTrue(second["items"])
        self.assertFalse({row["id"] for row in first["items"]} & {row["id"] for row in second["items"]})

    def test_idempotency_conflict_and_stale_revision_preserve_draft(self):
        payload = self.payload("first body", "same-message-key")
        first = self.send(payload)
        self.assertEqual(first.status_code, 200, first.text)
        repeated = self.send(payload)
        self.assertTrue(repeated.json()["idempotent"])
        self.assertEqual(first.json()["message_id"], repeated.json()["message_id"])
        self.assertEqual(self.send({**payload, "body": "changed"}).status_code, 409)
        self.assertEqual(self.send({**payload, "client_key": "another-message"}).status_code, 409)
        self.assertEqual(len(self.conversation()["messages"]), 2)

    def test_concurrent_same_message_is_credited_once(self):
        payload = self.payload("concurrent", "concurrent-same")
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.send(payload), range(2)))
        self.assertTrue(all(r.status_code == 200 for r in responses), [r.text for r in responses])
        self.assertEqual(len(self.conversation()["messages"]), 2)
        self.assertEqual(len({r.json()["message_id"] for r in responses}), 1)

    def test_close_blocks_new_messages_and_retries_remain_idempotent(self):
        payload = self.payload("resolved", "member-close", close=True)
        response = self.send(payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(self.send(payload).json()["idempotent"])
        self.assertFalse(self.conversation()["ticket"]["can_reply"])
        self.assertEqual(self.send(self.payload("late reply", "late-message")).status_code, 409)
        self.assertEqual(self.send(self.payload("late admin", "late-admin", "admin", status="reviewing"), "admin").status_code, 409)

    def test_admin_close_overrides_composer_status(self):
        payload = self.payload("admin resolved", "admin-close", "admin", close=True, status="waiting_user")
        self.assertEqual(self.send(payload, "admin").status_code, 200)
        self.assertEqual(self.conversation()["ticket"]["status"], "closed")
        self.assertTrue(self.send(payload, "admin").json()["idempotent"])
        self.assertEqual(self.send(self.payload("late member", "after-admin-close")).status_code, 409)

    def test_legacy_write_routes_append_to_same_conversation(self):
        for body in ("legacy admin one", "legacy admin two"):
            response = self.client.post(f"/admin/support/{self.id}", json={"status": "waiting_user", "resolution": body})
            self.assertEqual(response.status_code, 200, response.text)
        response = self.client.post(f"/agent/support/{self.id}/reply", json={"reason": "legacy member reply"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.conversation()["messages"]), 4)

    def test_history_pagination_and_message_search(self):
        async def seed():
            async with self.fixture.Session() as db:
                db.add_all([WarrantyTicketMessage(ticket_id=self.id, sender_type="agent", sender_id="2",
                    body=f"history {n}", kind="message") for n in range(60)])
                await db.commit()
        asyncio.run(seed())
        recent = self.conversation()
        self.assertEqual(len(recent["messages"]), 50)
        self.assertTrue(recent["has_more"])
        earliest = recent["messages"][0]["id"]
        older = self.client.get(f"/agent/support/{self.id}/conversation?before_id={earliest}").json()
        self.assertEqual(len(older["messages"]), 11)
        self.assertFalse(older["has_more"])
        self.assertFalse(set(m["id"] for m in recent["messages"]) & set(m["id"] for m in older["messages"]))
        self.assertEqual(self.client.get("/agent/support/inbox", params={"q": "history 42"}).json()["total"], 1)
        self.assertEqual(self.client.get("/agent/support/inbox", params={"q": "%"}).json()["total"], 0)

    def test_body_validation_and_member_cannot_choose_admin_state(self):
        payload = self.payload(" ", "empty-message")
        self.assertEqual(self.send(payload).status_code, 422)
        payload = self.payload("member content", "member-status", status="rejected")
        self.assertEqual(self.send(payload).status_code, 200)
        self.assertEqual(self.conversation()["ticket"]["status"], "pending")

    @staticmethod
    def image(color="red", size=(20, 12), format="PNG"):
        output = io.BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("secret", "synthetic-private-metadata")
        Image.new("RGB", size, color).save(output, format=format, pnginfo=metadata)
        return {"content": base64.b64encode(output.getvalue()).decode()}

    def test_image_only_reply_normalizes_metadata_and_is_private(self):
        payload = self.payload("", "image-only", images=[self.image()])
        response = self.send(payload)
        self.assertEqual(response.status_code, 200, response.text)
        repeated = self.send(payload)
        self.assertTrue(repeated.json()["idempotent"])
        message = self.conversation()["messages"][-1]
        self.assertEqual(message["body"], "")
        self.assertEqual(len(message["images"]), 1)
        image_id = message["images"][0]["id"]
        path = f"/agent/support/{self.id}/images/{image_id}"
        image = self.client.get(path)
        self.assertEqual(image.status_code, 200)
        self.assertIn("private", image.headers["cache-control"])
        self.assertEqual(image.headers["x-content-type-options"], "nosniff")
        self.assertEqual(image.headers["cross-origin-resource-policy"], "same-origin")
        self.assertNotIn(b"synthetic-private-metadata", image.content)
        self.assertEqual(self.client.get(path.replace("/agent/", "/admin/")).status_code, 200)
        self.assertEqual(self.send({**payload, "images": [self.image("blue")]}).status_code, 409)
        self.assertEqual(self.client.get(path.replace(f"/{self.id}/", "/99999/")).status_code, 404)
        for method in ("put", "patch", "delete"):
            self.assertEqual(getattr(self.client, method)(path).status_code, 405)
        self.client.app.dependency_overrides[require_agent] = lambda: {"principal_id": 3, "role": "agent"}
        self.assertEqual(self.client.get(path).status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(path.replace("/agent/", "/admin/")).status_code, 401)

    def test_invalid_raster_and_request_limits_never_write(self):
        for image in ({"content": "not-base64"}, {"content": base64.b64encode(b"<svg/>").decode()},
                      self.image(format="GIF"), self.image(size=(8193, 1))):
            with self.subTest(image=image["content"][:20]):
                response = self.send(self.payload("invalid", "invalid-image", images=[image]))
                self.assertEqual(response.status_code, 422, response.text)
        response = self.send(self.payload("too many", "many-images", images=[self.image()] * 4))
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(self.image()["content"], response.text)
        response = self.client.post(f"/agent/support/{self.id}/messages",
            content=b"x" * (support_images.MAX_BODY + 1), headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 413)
        with self.assertRaises(HTTPException) as raised:
            support_images.normalize_image(support_images.ImageInput(
                content=base64.b64encode(b"x" * (support_images.MAX_BYTES + 1)).decode()))
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(len(self.conversation()["messages"]), 1)

    def test_initial_image_only_retry_survives_close_and_concurrent_requests(self):
        self.assertEqual(self.send(self.payload("closed", "fixture-close", close=True)).status_code, 200)
        payload = {"order_id": 1, "reason": "", "images": [self.image()], "client_key": "initial-request"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.client.post("/agent/support", json=payload), range(2)))
        self.assertTrue(all(row.status_code == 200 for row in responses), [row.text for row in responses])
        ids = {row.json()["ticket_id"] for row in responses}
        self.assertEqual(len(ids), 1)
        self.id = ids.pop()
        data = self.conversation()
        self.assertEqual(data["ticket"]["intake"]["images"], data["messages"][0]["images"])
        self.assertEqual(data["ticket"]["intake"]["order_no"], "AG-00000001")
        self.assertEqual(len(data["messages"]), 1)
        self.assertEqual(self.send(self.payload("closed", "created-close", close=True)).status_code, 200)
        retry = self.client.post("/agent/support", json=payload)
        self.assertTrue(retry.json()["idempotent"], retry.text)
        self.assertEqual(retry.json()["ticket_id"], self.id)
        conflict = self.client.post("/agent/support", json={**payload, "reason": "changed"})
        self.assertEqual(conflict.status_code, 409)

    def test_animated_png_and_webp_are_rejected_without_writes(self):
        for format in ("PNG", "WEBP"):
            with self.subTest(format=format):
                output = io.BytesIO()
                Image.new("RGB", (20, 12), "red").save(
                    output, format=format, save_all=True,
                    append_images=[Image.new("RGB", (20, 12), "blue")],
                    duration=100, loop=0)
                image = {"content": base64.b64encode(output.getvalue()).decode()}
                response = self.send(self.payload("", "animated-image", images=[image]))
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(len(self.conversation()["messages"]), 1)

    def test_ticket_image_count_limit_is_atomic_and_retry_safe(self):
        async def seed():
            async with self.fixture.Session() as db:
                message = await db.scalar(select(WarrantyTicketMessage)
                    .where(WarrantyTicketMessage.ticket_id == self.id))
                image = support_images.normalize_image(support_images.ImageInput(**self.image()))
                db.add_all([WarrantyTicketAttachment(message_id=message.id, **image) for _ in range(29)])
                await db.commit()
        asyncio.run(seed())
        before = self.conversation()
        response = self.send(self.payload("over count", "count-over", images=[self.image()] * 2))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.conversation(), before)
        payload = self.payload("last image", "count-last", images=[self.image()])
        self.assertEqual(self.send(payload).status_code, 200)
        self.assertTrue(self.send(payload).json()["idempotent"])
        response = self.send(self.payload("over count", "count-full", images=[self.image()]))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(len(self.conversation()["messages"]), 2)

    def test_ticket_image_byte_limit_rolls_back_message(self):
        async def seed():
            async with self.fixture.Session() as db:
                message = await db.scalar(select(WarrantyTicketMessage)
                    .where(WarrantyTicketMessage.ticket_id == self.id))
                image = support_images.normalize_image(support_images.ImageInput(**self.image()))
                # Quota accounting uses persisted normalized byte lengths.
                image["size"] = 3 * 1024 * 1024
                db.add_all([WarrantyTicketAttachment(message_id=message.id, **image) for _ in range(10)])
                await db.commit()
        asyncio.run(seed())
        before = self.conversation()
        response = self.send(self.payload("over bytes", "bytes-full", images=[self.image()]))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.conversation(), before)

    def test_duplicate_open_ticket_does_not_persist_new_draft(self):
        response = self.client.post("/agent/support", json={
            "order_id": 1, "reason": "draft kept by client", "images": [self.image()], "client_key": "duplicate-open"})
        self.assertTrue(response.json()["existing"])
        self.assertFalse(response.json().get("idempotent", False))
        self.assertEqual(response.json()["ticket_id"], self.id)
        self.assertEqual(len(self.conversation()["messages"]), 1)

    def test_attachment_failure_rolls_back_text_status_and_initial_ticket(self):
        original = support_images.attach_images
        async def fail_after_write(db, message, images):
            await original(db, message, images)
            await db.flush()
            raise HTTPException(422, "图片附件已达上限")
        before = self.conversation()
        with patch.object(support_images, "attach_images", side_effect=fail_after_write):
            response = self.send(self.payload("must roll back", "rollback-image", images=[self.image()]))
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.conversation(), before)
        self.assertEqual(self.send(self.payload("closed", "rollback-close", close=True)).status_code, 200)
        with patch.object(support_images, "attach_images", side_effect=fail_after_write):
            response = self.client.post("/agent/support", json={
                "order_id": 1, "reason": "failed creation", "images": [self.image()], "client_key": "failed-create"})
            self.assertEqual(response.status_code, 422)
        async def counts():
            async with self.fixture.Session() as db:
                return [await db.scalar(select(func.count()).select_from(model))
                        for model in (WarrantyTicket, WarrantyTicketAttachment)]
        self.assertEqual(asyncio.run(counts()), [1, 0])
