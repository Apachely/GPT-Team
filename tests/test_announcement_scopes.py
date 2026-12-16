from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import create_engine, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.database import Base, get_db
from app.db_migrations import run_auto_migration
from app.models import Account, AgentLevel, Announcement, CommerceMembership
from app.routes import admin, agent_portal, distribution_announcements
from app.services.account_auth import write_principal_session
from app.services.announcements import AnnouncementService
from app.utils.time_utils import get_now


class AnnouncementScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            for account_id in range(1, 8):
                db.add(Account(id=account_id, username=f"member-{account_id}", email=f"member-{account_id}@example.test",
                    password_hash="test", role="super_admin" if account_id == 1 else "agent", session_version=1,
                    distribution_enabled=account_id in {2, 3}, manual_level=1 if account_id in {4, 5} else 0,
                    status="disabled" if account_id == 6 else "active"))
            db.add_all([AgentLevel(rank=0, name="Base", discount_bps=10000, enabled=True),
                AgentLevel(rank=1, name="Growth", discount_bps=9800, recharge_threshold=1000, consumption_threshold=1000, enabled=True)])
            await db.flush()
            await db.execute(update(Account).where(Account.id == 4).values(billing_parent_id=2))
            await db.execute(update(Account).where(Account.id == 5).values(billing_parent_id=3))
            await db.commit()
        self.service = AnnouncementService()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="announcement-scopes-test")
        async def db_dependency():
            async with self.Session() as db:
                yield db
        self.app.dependency_overrides[get_db] = db_dependency
        @self.app.post("/test/login/{account_id}")
        async def login(account_id: int, request: Request):
            async with self.Session() as db:
                account = await db.get(Account, account_id)
                write_principal_session(request, account, "password")
            return {"success": True}
        self.app.include_router(admin.router)
        self.app.include_router(distribution_announcements.router)
        self.app.include_router(agent_portal.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def _create(self, title, **kwargs):
        async with self.Session() as db:
            if kwargs.get("owner_agent_id") is not None:
                # Historical distributor records predate the platform-only policy.
                row = Announcement(title=title, markdown=f"secret-{title}", audience="all", enabled=True, **kwargs)
                db.add(row)
                await db.commit()
                return row
            return await self.service.create(db, title=title, markdown=f"secret-{title}", audience="all", enabled=True, **kwargs)

    async def _titles(self, **kwargs):
        async with self.Session() as db:
            return [item.title for item in await self.service.list_active(db, audience="agent", **kwargs)]

    async def test_display_modes_update_and_expiry(self):
        for mode in ("scroll", "modal", "both"):
            notice = await self._create(mode, display_mode=mode)
            self.assertEqual(self.service.public_projection(notice)["display_mode"], mode)
        async with self.Session() as db:
            notice = await self.service.update(db, notice.id, title="updated", markdown="test",
                enabled=True, sort_order=0, starts_at=None, ends_at=get_now() - timedelta(seconds=1),
                display_mode="modal")
            self.assertEqual(notice.display_mode, "modal")
        self.assertEqual(await self._titles(), ["scroll", "modal"])
        with self.assertRaises(ValueError):
            await self._create("bad-mode", display_mode="raw-html")

    async def test_templates_round_trip_and_old_editors_preserve_template(self):
        await self.client.post("/test/login/1")
        for template in ("notice", "promo", "maintenance", "urgent", "policy"):
            result = await self.client.post("/admin/announcements", json={
                "title": template, "markdown": "template-body", "audience": "agent",
                "template": template, "enabled": True,
            })
            self.assertEqual(result.status_code, 201, result.text)
            row = result.json()["announcement"]
            self.assertEqual(row["template"], template)
            updated = await self.client.put(f"/admin/announcements/{row['id']}", json={
                "title": template, "markdown": "updated", "enabled": True,
            })
            self.assertEqual(updated.json()["announcement"]["template"], template)
        invalid = await self.client.post("/admin/announcements", json={"template": "raw-html"})
        self.assertEqual(invalid.status_code, 422)
        with self.assertRaises(ValueError):
            await self._create("invalid-template", template="raw-html")
        await self.client.post("/test/login/2")
        received = (await self.client.get("/agent/announcements")).json()["announcements"]
        self.assertEqual({row["template"] for row in received}, {"notice", "promo", "maintenance", "urgent", "policy"})

    async def test_popup_session_changes_only_on_new_login_and_targeting_remains_enforced(self):
        await self._create("public", template="notice")
        await self._create("private", template="urgent", target_scope="selected", target_account_ids=[7])
        self.assertEqual((await self.client.get("/agent/announcements")).status_code, 401)
        await self.client.post("/test/login/2")
        first = (await self.client.get("/agent/announcements")).json()
        second = (await self.client.get("/agent/announcements")).json()
        self.assertEqual(first["popup_session"], second["popup_session"])
        self.assertEqual([row["title"] for row in first["announcements"]], ["public"])
        self.assertNotIn("target_account_ids", first["announcements"][0])
        await self.client.post("/test/login/2")
        third = (await self.client.get("/agent/announcements")).json()
        self.assertNotEqual(first["popup_session"], third["popup_session"])
        await self.client.post("/test/login/7")
        fourth = (await self.client.get("/agent/announcements")).json()
        self.assertEqual([row["title"] for row in fourth["announcements"]], ["public", "private"])

    async def test_platform_selected_targets_use_or_and_never_match_anonymous_or_customer_ids(self):
        await self._create("public")
        await self._create("selected", target_scope="selected", target_level_ranks=[1], target_account_ids=[7])
        self.assertEqual(await self._titles(), ["public"])
        self.assertEqual(await self._titles(account_id="4"), ["public"])
        self.assertEqual(await self._titles(account_id=6), ["public"])
        self.assertEqual(await self._titles(account_id=2), ["public"])
        self.assertEqual(await self._titles(account_id=4), ["public", "selected"])
        self.assertEqual(await self._titles(account_id=7), ["public", "selected"])
        async with self.Session() as db:
            await db.execute(update(Account).where(Account.id == 7).values(manual_level=None, total_consumption_amount=1000))
            member = await db.get(CommerceMembership, 7)
            if member is None:
                db.add(CommerceMembership(account_id=7, qualified_amount=1000))
            else:
                member.qualified_amount = 1000
            await db.commit()
        await self._create("consumption", target_scope="selected", target_level_ranks=[1])
        self.assertIn("consumption", await self._titles(account_id=7))

    async def test_owner_scope_isolated_on_workbench_and_channel_with_active_windows(self):
        await self._create("platform")
        await self._create("own-public", owner_agent_id=2)
        await self._create("own-selected", owner_agent_id=2, target_scope="selected", target_level_ranks=[1])
        await self._create("other", owner_agent_id=3)
        await self._create("future", owner_agent_id=2, starts_at=get_now() + timedelta(days=1))
        await self._create("expired", owner_agent_id=2, ends_at=get_now() - timedelta(days=1))
        self.assertEqual(await self._titles(), ["platform"])
        self.assertEqual(await self._titles(account_id=4), ["platform"])
        self.assertEqual(await self._titles(account_id=5), ["platform"])
        self.assertEqual(await self._titles(owner_agent_id=2), ["platform"])
        self.assertEqual(await self._titles(owner_agent_id=2, account_id=5), ["platform"])
        async with self.Session() as db:
            await db.execute(update(Account).where(Account.id == 2).values(distribution_enabled=False))
            await db.commit()
        self.assertEqual(await self._titles(account_id=4), ["platform"])
        self.assertEqual(await self._titles(owner_agent_id=2), ["platform"])

    async def test_customer_types_follow_current_authorization_and_relationship(self):
        await self._create("distributors", target_customer_types=["distributor"])
        await self._create("platform", target_scope="selected", target_customer_types=["platform"])
        await self._create("direct", target_scope="selected", target_customer_types=["direct"])
        self.assertEqual(await self._titles(), [])
        self.assertEqual(await self._titles(account_id="2"), [])
        self.assertEqual(await self._titles(account_id=6), [])
        self.assertEqual(await self._titles(account_id=2), ["distributors"])
        self.assertEqual(await self._titles(account_id=4), ["direct"])
        self.assertEqual(await self._titles(account_id=7), ["platform"])
        async with self.Session() as db:
            await db.execute(update(Account).where(Account.id == 4).values(distribution_enabled=True))
            await db.execute(update(Account).where(Account.id == 2).values(distribution_enabled=False))
            await db.commit()
        self.assertEqual(await self._titles(account_id=4), ["distributors"])
        self.assertEqual(await self._titles(account_id=2), ["platform"])
        async with self.Session() as db:
            await db.execute(update(Account).where(Account.id == 4).values(distribution_enabled=False, billing_parent_id=None))
            await db.commit()
        self.assertEqual(await self._titles(account_id=4), ["platform"])

    async def test_customer_types_union_with_specific_users_and_legacy_edits_preserve_targets(self):
        announcement = await self._create("union", target_scope="selected", target_customer_types=["distributor"], target_account_ids=[7])
        self.assertEqual(await self._titles(account_id=2), ["union"])
        self.assertEqual(await self._titles(account_id=7), ["union"])
        self.assertEqual(await self._titles(account_id=4), [])
        async with self.Session() as db:
            updated = await self.service.update(db, announcement.id, title="union", markdown="updated",
                enabled=True, sort_order=0, starts_at=None, ends_at=None)
            self.assertEqual(updated.target_customer_types, ["distributor"])
            self.assertEqual(updated.target_account_ids, [7])
            self.assertNotIn("target_customer_types", self.service.public_projection(updated))
            await self.service.set_enabled(db, announcement.id, False)
            await self.service.set_enabled(db, announcement.id, True)
            with self.assertRaisesRegex(ValueError, "至少选择"):
                await self.service.update(db, announcement.id, title="union", markdown="updated",
                    enabled=True, sort_order=0, starts_at=None, ends_at=None,
                    target_customer_types=[], target_account_ids=[])

    async def test_distributor_customer_type_targets_cannot_cross_tenant_boundaries(self):
        await self._create("own-direct", owner_agent_id=2, target_scope="selected", target_customer_types=["direct"])
        self.assertEqual(await self._titles(account_id=4), [])
        self.assertEqual(await self._titles(account_id=5), [])
        self.assertEqual(await self._titles(account_id=5, owner_agent_id=2), [])
        self.assertEqual(await self._titles(owner_agent_id=2), [])
        base = "/agent/distribution/announcements"
        await self.client.post("/test/login/2")
        self.assertEqual((await self.client.get(base + "/options")).status_code, 403)
        for forbidden_type in ("distributor", "platform"):
            denied = await self.client.post(base, json={"markdown": "no", "enabled": True,
                "target_scope": "selected", "target_customer_types": [forbidden_type]})
            self.assertEqual(denied.status_code, 403, denied.text)
        await self.client.post("/test/login/1")
        options = (await self.client.get("/admin/announcements/options")).json()
        self.assertEqual({item["value"] for item in options["customer_types"]}, {"platform", "direct", "distributor"})
        created = await self.client.post("/admin/announcements", json={"markdown": "distributors",
            "enabled": True, "target_scope": "selected", "target_customer_types": ["distributor"]})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["announcement"]["target_customer_types"], ["distributor"])
        invalid = await self.client.post("/admin/announcements", json={"target_customer_types": ["super_admin"]})
        self.assertEqual(invalid.status_code, 422)

    async def test_selected_empty_draft_cannot_be_published_or_leaked_by_legacy_editor(self):
        async with self.Session() as db:
            with self.assertRaisesRegex(ValueError, "至少选择"):
                await self.service.create(db, title="empty-without-mode", markdown="private", enabled=True,
                    target_level_ranks=[], target_account_ids=[])
            draft = await self.service.create(db, title="empty", markdown="private", target_scope="selected")
            draft_id = draft.id
            with self.assertRaisesRegex(ValueError, "至少选择"):
                await self.service.set_enabled(db, draft_id, True)
            await db.rollback()
            selected = await self.service.create(db, title="selected", markdown="private", audience="user", enabled=True,
                target_scope="selected", target_account_ids=[7])
            selected_id = selected.id
            owned = Announcement(title="owned", markdown="owned-content", owner_agent_id=2, audience="user", enabled=True)
            db.add(owned)
            await db.commit()
            owned_id = owned.id
            legacy = await self.service.update_legacy_default(db, enabled=True, markdown="legacy-public")
            self.assertEqual(legacy.target_scope, "all")
            self.assertIsNone(legacy.owner_agent_id)
            self.assertNotIn(legacy.id, {draft_id, selected_id, owned_id})
            self.assertEqual((await db.get(Announcement, selected_id)).markdown, "private")
            self.assertEqual((await db.get(Announcement, owned_id)).markdown, "owned-content")
            # Old editors omit the new fields; existing targeting must remain.
            updated = await self.service.update(db, selected_id, title="updated", markdown="still-private", enabled=True,
                sort_order=0, starts_at=None, ends_at=None)
            self.assertEqual((updated.target_scope, updated.target_account_ids), ("selected", [7]))
            public = self.service.public_projection(updated)
            self.assertNotIn("target_account_ids", public)
            self.assertNotIn("target_level_ranks", public)

    async def test_distribution_http_permissions_ownership_and_target_options(self):
        base = "/agent/distribution/announcements"
        self.assertEqual((await self.client.get(base)).status_code, 401)
        await self.client.post("/test/login/4")
        self.assertEqual((await self.client.get(base)).status_code, 403)
        await self.client.post("/test/login/2")
        for member_id in (2, 3, 4):
            await self.client.post(f"/test/login/{member_id}")
            for method, suffix, payload in (("GET", "", None), ("GET", "/options", None),
                    ("POST", "", {"markdown": "mine"}), ("PUT", "/1", {"markdown": "edited"}),
                    ("POST", "/1/enabled", {"enabled": True}), ("DELETE", "/1", None)):
                denied = await self.client.request(method, f"{base}{suffix}", json=payload)
                self.assertEqual(denied.status_code, 403, denied.text)
        async with self.Session() as db:
            with self.assertRaises(PermissionError):
                await self.service.create(db, title="denied", markdown="test", owner_agent_id=2)

    async def test_admin_publish_pin_unpin_and_remove_are_independent(self):
        first = await self._create("first")
        second = await self._create("second", sort_order=10)
        await self.client.post("/test/login/1")
        pinned = await self.client.post(f"/admin/announcements/{second.id}/pin", json={"pinned": True})
        self.assertEqual(pinned.status_code, 200)
        self.assertTrue(pinned.json()["announcement"]["is_pinned"])
        self.assertEqual(await self._titles(), ["second", "first"])
        await self.client.post(f"/admin/announcements/{second.id}/enabled", json={"enabled": False})
        self.assertEqual(await self._titles(), ["first"])
        await self.client.post(f"/admin/announcements/{second.id}/enabled", json={"enabled": True})
        await self.client.post(f"/admin/announcements/{second.id}/pin", json={"pinned": False})
        self.assertEqual(await self._titles(), ["first", "second"])
        owned = await self._create("historical", owner_agent_id=2)
        rejected = await self.client.post(f"/admin/announcements/{owned.id}/enabled", json={"enabled": True})
        self.assertEqual(rejected.status_code, 400)
        await self.client.post("/test/login/2")
        self.assertEqual((await self.client.post(f"/admin/announcements/{first.id}/pin", json={"pinned": True})).status_code, 403)

    async def test_admin_http_can_manage_all_but_empty_target_toggle_is_rejected(self):
        owned = await self._create("owned", owner_agent_id=2)
        await self.client.post("/test/login/1")
        self.assertIn(owned.id, [item["id"] for item in (await self.client.get("/admin/announcements")).json()["announcements"]])
        empty = await self.client.post("/admin/announcements", json={"markdown": "private", "target_scope": "selected"})
        self.assertEqual(empty.status_code, 201, empty.text)
        announcement_id = empty.json()["announcement"]["id"]
        rejected = await self.client.post(f"/admin/announcements/{announcement_id}/enabled", json={"enabled": True})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        wrong_identity = await self.client.post("/admin/announcements", json={"target_scope": "selected", "target_account_ids": ["customer-uuid"]})
        self.assertEqual(wrong_identity.status_code, 422)
        options = await self.client.get("/admin/announcements/options")
        self.assertEqual({item["id"] for item in options.json()["accounts"]}, {2, 3, 4, 5, 7})
        owned_options = await self.client.get("/admin/announcements/options?owner_agent_id=2")
        self.assertEqual([item["id"] for item in owned_options.json()["accounts"]], [4])
        updated = await self.client.put(f"/admin/announcements/{owned.id}", json={"markdown": "admin-adjusted", "enabled": False})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["announcement"]["owner_agent_id"], 2)
        self.assertEqual(updated.json()["announcement"]["owner_display_name"], "member-2")

    async def test_targeted_account_and_owner_are_archived_to_preserve_identity(self):
        await self._create("targeted", target_scope="selected", target_account_ids=[7])
        await self._create("owned", owner_agent_id=3)
        # Remove the child relation so only the announcement blocks deletion.
        async with self.Session() as db:
            await db.execute(update(Account).where(Account.id == 5).values(billing_parent_id=None))
            await db.commit()
        await self.client.post("/test/login/1")
        for account_id in (7, 3):
            deleted = await self.client.post(f"/admin/agents/{account_id}/delete")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            async with self.Session() as db:
                account = await db.get(Account, account_id)
                self.assertIsNotNone(account)
                self.assertEqual(account.status, "deleted")


class AnnouncementScopeMigrationTests(unittest.TestCase):
    def test_old_announcement_schema_migrates_without_widening_or_duplicating_records(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "old-announcements.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()
            with closing(sqlite3.connect(path)) as db:
                db.execute("DROP TABLE announcements")
                db.execute("""CREATE TABLE announcements (id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                    markdown TEXT NOT NULL, audience TEXT NOT NULL DEFAULT 'user', enabled BOOLEAN NOT NULL DEFAULT 0,
                    sort_order INTEGER NOT NULL DEFAULT 0, starts_at DATETIME, ends_at DATETIME,
                    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)""")
                db.execute("INSERT INTO announcements VALUES (1,'legacy','legacy-body','all',1,0,NULL,NULL,'2026-09-14','2026-09-14')")
                db.commit()
            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT template FROM announcements").fetchall(), [("notice",)])
                self.assertEqual(db.execute("SELECT id,markdown,owner_agent_id,target_scope,target_level_ranks,target_account_ids,target_customer_types FROM announcements").fetchall(),
                    [(1, "legacy-body", None, "all", "[]", "[]", "[]")])
                self.assertTrue(any(row[2] == "accounts" and row[3] == "owner_agent_id" and row[6] == "RESTRICT"
                    for row in db.execute("PRAGMA foreign_key_list(announcements)")))

    def test_customer_type_column_upgrade_preserves_existing_targeted_audience(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "targeted-announcements.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()
            with closing(sqlite3.connect(path)) as db:
                db.execute("ALTER TABLE announcements DROP COLUMN target_customer_types")
                db.execute("""INSERT INTO announcements (title,markdown,audience,target_scope,target_level_ranks,
                    target_account_ids,enabled,sort_order,created_at,updated_at)
                    VALUES ('selected','private','all','selected','[1]','[7]',1,0,'2026-09-14','2026-09-14')""")
                db.commit()
            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT target_scope,target_level_ranks,target_account_ids,target_customer_types FROM announcements").fetchall(),
                    [("selected", "[1]", "[7]", "[]")])
