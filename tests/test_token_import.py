import json
import unittest
from unittest.mock import AsyncMock

from app.services.team import TeamService
from app.utils.token_parser import TokenParser


class TeamImportNormalizationTests(unittest.TestCase):
    def test_cli_proxy_api_flat_auth_file(self):
        item = {
            "type": "codex",
            "access_token": " at-flat ",
            "refresh_token": "rt-flat",
            "id_token": "id-flat",
            "account_id": "account-flat",
            "email": "flat@example.com",
            "expired": "2026-08-12T12:00:00+08:00",
        }

        self.assertEqual(
            TeamService._normalize_team_import_item(item),
            {
                "access_token": "at-flat",
                "id_token": "id-flat",
                "refresh_token": "rt-flat",
                "session_token": None,
                "client_id": None,
                "email": "flat@example.com",
                "account_id": "account-flat",
            },
        )

    def test_nested_token_object_and_metadata_are_supported(self):
        item = {
            "type": "codex",
            "metadata": {
                "email": "nested@example.com",
                "token": {
                    "access_token": "at-nested",
                    "refresh_token": "rt-nested",
                    "id_token": "id-nested",
                    "chatgpt_account_id": "account-nested",
                },
            },
        }

        normalized = TeamService._normalize_team_import_item(item)
        self.assertEqual(normalized["access_token"], "at-nested")
        self.assertEqual(normalized["refresh_token"], "rt-nested")
        self.assertEqual(normalized["id_token"], "id-nested")
        self.assertEqual(normalized["email"], "nested@example.com")
        self.assertEqual(normalized["account_id"], "account-nested")

    def test_legacy_string_token_is_treated_as_access_token(self):
        normalized = TeamService._normalize_team_import_item(
            {"token": "at-legacy", "email": "legacy@example.com"}
        )

        self.assertEqual(normalized["access_token"], "at-legacy")
        self.assertEqual(normalized["email"], "legacy@example.com")

    def test_unrelated_json_object_is_ignored(self):
        self.assertIsNone(TeamService._normalize_team_import_item({"type": "codex"}))

    def test_text_import_keeps_org_workspace_id(self):
        parser = TokenParser()
        parsed = parser.parse_team_import_text(
            "same@example.com----eyJheader.payload.signature----org-Lge3L4t3gV9dMZcO8PCRhqXA"
        )

        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["email"], "same@example.com")
        self.assertEqual(parsed[0]["account_id"], "org-Lge3L4t3gV9dMZcO8PCRhqXA")

    def test_text_import_can_distinguish_same_email_workspaces(self):
        parser = TokenParser()
        parsed = parser.parse_team_import_text(
            "same@example.com----eyJheader.one.signature----org-workspace-one\n"
            "same@example.com----eyJheader.two.signature----org-workspace-two"
        )

        self.assertEqual(
            [item["account_id"] for item in parsed],
            ["org-workspace-one", "org-workspace-two"],
        )

    def test_org_workspace_id_format_is_valid(self):
        self.assertTrue(TokenParser().validate_account_id_format("org-Lge3L4t3gV9dMZcO8PCRhqXA"))

    def test_current_refresh_token_format_is_parsed_without_access_token(self):
        parsed = TokenParser().parse_team_import_text(
            "rt.1.ABC_def-123.456"
        )

        self.assertEqual(len(parsed), 1)
        self.assertIsNone(parsed[0]["token"])
        self.assertEqual(parsed[0]["refresh_token"], "rt.1.ABC_def-123.456")

    def test_organization_id_resolves_to_real_account_id(self):
        account = {
            "account_id": "27fc31e2-1d1d-4909-a4fd-b092d1232188",
            "organization_id": "org-Lge3L4t3gV9dMZcO8PCRhqXA",
        }

        self.assertIs(
            TeamService._find_account_by_identifier(
                [account],
                "org-Lge3L4t3gV9dMZcO8PCRhqXA",
            ),
            account,
        )
        self.assertIs(
            TeamService._find_account_by_identifier(
                [account],
                "27fc31e2-1d1d-4909-a4fd-b092d1232188",
            ),
            account,
        )


class TeamBatchImportDedupTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_refresh_token_import_overwrites_existing_workspace(self):
        service = TeamService()
        service.token_parser.parse_team_import_text = lambda _: [{
            "token": None,
            "refresh_token": "rt.1.refresh-token",
            "email": "same@example.com",
            "account_id": "acct-existing",
            "client_id": None,
        }]
        service.import_team_single = AsyncMock(return_value={
            "success": True,
            "team_id": 8,
            "email": "same@example.com",
            "message": "Team #8 已覆盖更新",
            "imported_count": 0,
            "overwritten_count": 1,
            "overwritten": True,
            "error": None,
        })

        events = [event async for event in service.import_team_batch("ignored", AsyncMock())]

        call = service.import_team_single.await_args
        self.assertEqual(call.kwargs["refresh_token"], "rt.1.refresh-token")
        self.assertTrue(call.kwargs["overwrite_existing"])
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual(events[-1]["imported_count"], 0)
        self.assertEqual(events[-1]["overwritten_count"], 1)
        self.assertTrue(events[-2]["last_result"]["overwritten"])

    async def test_same_email_with_distinct_workspace_ids_is_not_deduplicated(self):
        service = TeamService()
        service.token_parser.parse_team_import_text = lambda _: [
            {"token": "token-one", "email": "same@example.com", "account_id": "org-one"},
            {"token": "token-two", "email": "same@example.com", "account_id": "org-two"},
        ]
        service.import_team_single = AsyncMock(side_effect=[
            {"success": True, "team_id": 1, "email": "same@example.com", "message": "ok", "error": None},
            {"success": True, "team_id": 2, "email": "same@example.com", "message": "ok", "error": None},
        ])

        events = [event async for event in service.import_team_batch("ignored", AsyncMock())]

        self.assertEqual(events[0]["input_total"], 2)
        self.assertEqual(events[0]["total"], 2)
        self.assertEqual(events[-1]["success_count"], 2)
        self.assertEqual(events[-1]["duplicate_count"], 0)

    async def test_exact_workspace_duplicate_is_reported(self):
        service = TeamService()
        service.token_parser.parse_team_import_text = lambda _: [
            {"token": "token-one", "email": "same@example.com", "account_id": "org-one"},
            {"token": "token-two", "email": "same@example.com", "account_id": "org-one"},
        ]
        service.import_team_single = AsyncMock(return_value={
            "success": True,
            "team_id": 1,
            "email": "same@example.com",
            "message": "ok",
            "error": None,
        })

        events = [event async for event in service.import_team_batch("ignored", AsyncMock())]

        self.assertEqual(events[0]["total"], 1)
        self.assertEqual(events[0]["duplicate_count"], 1)
        self.assertEqual(events[-1]["duplicate_count"], 1)


class TeamJsonImportOverwriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_import_requests_overwrite_and_reports_counts(self):
        service = TeamService()
        service.import_team_single = AsyncMock(return_value={
            "success": True,
            "team_id": 15,
            "email": "same@example.com",
            "message": "Team #15 已存在，已使用本次 JSON 凭据和最新账号信息覆盖更新",
            "imported_count": 0,
            "overwritten_count": 1,
            "duplicate_count": 0,
            "overwritten": True,
            "error": None,
        })

        events = [event async for event in service.import_team_json(
            json.dumps({
                "access_token": "token-new",
                "email": "same@example.com",
                "account_id": "workspace-15",
            }),
            AsyncMock(),
        )]

        call = service.import_team_single.await_args
        self.assertTrue(call.kwargs["overwrite_existing"])
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual(events[-1]["imported_count"], 0)
        self.assertEqual(events[-1]["overwritten_count"], 1)
        self.assertEqual(events[-1]["duplicate_count"], 0)
        self.assertTrue(events[-2]["last_result"]["overwritten"])


if __name__ == "__main__":
    unittest.main()
