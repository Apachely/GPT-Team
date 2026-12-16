"""Export contracts use invented credentials, never customer sample contents."""
import base64
import copy
import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from app.services import asset_export as export

AUTH = "https://api.openai.com/auth"
PROFILE = "https://api.openai.com/profile"
ENVELOPE_KEYS = {"accounts", "exported_at", "proxies"}
ACCOUNT_KEYS = {"auto_pause_on_expired", "concurrency", "credentials", "extra", "name",
                "plan_type", "platform", "priority", "rate_multiplier", "type"}
CREDENTIAL_KEYS = {"access_token", "chatgpt_account_id", "chatgpt_user_id", "client_id", "email",
                   "expires_at", "id_token", "model_mapping", "organization_id", "plan_type",
                   "refresh_token", "token_type"}


def token(email="fixture@example.test", workspace="workspace-fixture", plan="team", *, user="user-fixture",
          client="fixture-oauth-client", organization="", exp=2208988800):
    claims = {"exp": exp, "client_id": client, "aud": client, PROFILE: {"email": email},
              AUTH: {"chatgpt_account_id": workspace, "chatgpt_plan_type": plan, "chatgpt_user_id": user}}
    if organization:
        claims[AUTH]["organization_id"] = organization
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "fixture-header." + encoded + ".fixture-signature"


def payload():
    return {"email": "fixture@example.test", "access_token": token(), "id_token": token(),
            "refresh_token": "fixture-refresh-not-a-real-credential", "account_id": "workspace-fixture",
            "chatgpt_account_id": "workspace-fixture", "plan_type": "team_standard",
            "last_refresh": "2026-09-09T01:00:00+08:00"}


def credentials(document):
    return document["accounts"][0]["credentials"]


class AssetExportTests(unittest.TestCase):
    def test_cpa_has_all_reference_keys_and_real_tokens(self):
        original = payload()
        untouched = copy.deepcopy(original)
        document = export.build_cpa_document(original)
        self.assertEqual(set(document), ENVELOPE_KEYS)
        account = document["accounts"][0]
        self.assertEqual(set(account), ACCOUNT_KEYS)
        self.assertEqual(set(credentials(document)), CREDENTIAL_KEYS)
        self.assertEqual(account["type"], "oauth")
        self.assertEqual((account["plan_type"], credentials(document)["plan_type"]), ("team", "team"))
        for key in ("access_token", "refresh_token", "id_token"):
            self.assertEqual(credentials(document)[key], original[key])
        self.assertEqual(credentials(document)["expires_at"], 2208988800)
        self.assertEqual(export.normalize_export_payload(original)["last_refresh"], "2026-09-08T17:00:00.000Z")
        self.assertEqual(original, untouched)

    def test_sub2api_reference_shape_adds_refresh_and_identity_tokens(self):
        original = payload()
        document = export.build_sub2api_document([original])
        self.assertEqual(set(document), {"exported_at", "proxies", "accounts"})
        self.assertEqual(document["proxies"], [])
        account = document["accounts"][0]
        self.assertEqual(set(account), ACCOUNT_KEYS)
        self.assertEqual((account["platform"], account["type"], account["concurrency"], account["priority"]),
                         ("openai", "oauth", 100, 1))
        self.assertIs(account["auto_pause_on_expired"], True)
        self.assertEqual(account["rate_multiplier"], 1)
        credentials = account["credentials"]
        self.assertEqual(set(credentials), CREDENTIAL_KEYS)
        for key in ("access_token", "refresh_token", "id_token"):
            self.assertEqual(credentials[key], original[key])
        self.assertEqual(account["extra"], {"email": original["email"],
                         "openai_oauth_responses_websockets_v2_enabled": False,
                         "openai_oauth_responses_websockets_v2_mode": "off", "privacy_mode": "training_off"})
        self.assertIsInstance(credentials["expires_at"], int)
        self.assertEqual(credentials["expires_at"], 2208988800)
        self.assertEqual(credentials["token_type"], "Bearer")
        self.assertEqual(len(credentials["model_mapping"]), 9)
        self.assertTrue(all(key == value for key, value in credentials["model_mapping"].items()))
        self.assertNotIn("expires_at", account, "AT lifetime must not become an account auto-pause date")
        self.assertNotIn("expires_in", credentials)

    def test_nested_sources_round_trip_without_dropping_tokens(self):
        original = payload()
        for key in ("tokens", "credentials", "oauth"):
            with self.subTest(key=key):
                nested = {"email": original["email"], "account_id": original["account_id"], key: original}
                self.assertEqual(export.build_cpa_document(nested)["accounts"], export.build_cpa_document(original)["accounts"])
        sub = export.build_sub2api_document([original])
        self.assertEqual(export.build_cpa_document(sub)["accounts"], export.build_cpa_document(original)["accounts"])

    def test_top_level_tokens_win_over_older_nested_tokens(self):
        original = payload()
        nested = copy.deepcopy(original)
        nested["refresh_token"] = "fixture-older-refresh"
        self.assertEqual(credentials(export.build_cpa_document({**original, "oauth": nested}))["refresh_token"], original["refresh_token"])

    def test_oauth_completes_tokens_without_replacing_workspace(self):
        candidate = payload()
        rt, identity = candidate.pop("refresh_token"), candidate.pop("id_token")
        candidate["oauth"] = {"access_token": token(workspace="personal-fixture", plan="free"),
                              "account_id": "personal-fixture", "refresh_token": rt, "id_token": identity}
        document = credentials(export.build_cpa_document(candidate))
        self.assertEqual(document["chatgpt_account_id"], "workspace-fixture")
        self.assertEqual(document["access_token"], candidate["access_token"])
        self.assertEqual(document["refresh_token"], rt)
        self.assertEqual(document["plan_type"], "team")

    def test_unrelated_nested_account_cannot_supply_missing_refresh_token(self):
        candidate = payload()
        del candidate["refresh_token"]
        candidate["oauth"] = {"access_token": token(email="other@example.test"), "refresh_token": "fixture-other-secret"}
        with self.assertRaises(export.AssetExportError) as error:
            export.build_cpa_document(candidate)
        self.assertNotIn("other@example.test", str(error.exception))
        self.assertNotIn("fixture-other-secret", str(error.exception))

    def test_oauth_personal_id_does_not_shadow_access_token_workspace(self):
        candidate = payload()
        del candidate["account_id"], candidate["chatgpt_account_id"]
        candidate["oauth"] = {"account_id": "personal-fixture", "access_token": token(workspace="personal-fixture")}
        self.assertEqual(credentials(export.build_cpa_document(candidate))["chatgpt_account_id"], "workspace-fixture")

    def test_nested_access_binding_and_token_user_are_checked(self):
        nested = payload()
        nested["account_id"] = nested["chatgpt_account_id"] = "different-workspace"
        with self.assertRaisesRegex(export.AssetExportError, "工作区"):
            export.build_cpa_document({"email": nested["email"], "tokens": nested})
        candidate = payload()
        candidate["id_token"] = token(user="different-user")
        with self.assertRaisesRegex(export.AssetExportError, "用户编号"):
            export.build_cpa_document(candidate)

    def test_identity_token_cannot_belong_to_another_account(self):
        candidate = payload()
        candidate["id_token"] = token(email="other@example.test")
        with self.assertRaisesRegex(export.AssetExportError, "账号归属"):
            export.build_cpa_document(candidate)

    def test_workspace_binding_is_not_silently_replaced(self):
        candidate = payload()
        candidate["access_token"] = token(workspace="another-workspace")
        with self.assertRaisesRegex(export.AssetExportError, "工作区"):
            export.build_cpa_document(candidate)
        candidate = payload()
        candidate["workspace_account_id"] = "another-workspace"
        with self.assertRaisesRegex(export.AssetExportError, "工作区"):
            export.build_cpa_document(candidate)

    def test_both_seat_grades_use_provider_plan_and_never_fabricate_it(self):
        for internal in ("team_standard", "team_premium"):
            candidate = payload()
            candidate["plan_type"] = internal
            self.assertEqual(credentials(export.build_cpa_document(candidate))["plan_type"], "team")
        candidate["access_token"] = token(plan="self_serve_business_prolite")
        self.assertEqual(credentials(export.build_cpa_document(candidate))["plan_type"], "self_serve_business_prolite")
        candidate["access_token"] = token(plan="")
        with self.assertRaisesRegex(export.AssetExportError, "套餐"):
            export.build_cpa_document(candidate)

    def test_missing_or_invalid_credential_types_refuse_both_formats(self):
        for key in ("access_token", "refresh_token", "id_token"):
            for invalid in (None, "", " \t", {"secret": "not-a-token"}):
                candidate = payload()
                candidate[key] = invalid
                for build in (export.build_cpa_document, export.build_sub2api_account):
                    with self.subTest(key=key, invalid=type(invalid).__name__, build=build.__name__):
                        with self.assertRaisesRegex(export.AssetExportError, key):
                            build(candidate)

    def test_unknown_optional_metadata_stays_empty_without_fake_values(self):
        candidate = payload()
        del candidate["last_refresh"]
        candidate["access_token"] = token(user="", client="")
        candidate["id_token"] = token(user="", client="")
        document = export.build_cpa_document(candidate)
        self.assertEqual(set(credentials(document)), CREDENTIAL_KEYS)
        self.assertEqual(credentials(document)["organization_id"], "")
        self.assertEqual(credentials(document)["client_id"], "")
        self.assertEqual(export.normalize_export_payload(candidate)["last_refresh"], "")
        self.assertEqual(export.build_sub2api_account(candidate)["credentials"]["chatgpt_user_id"], "")

    def test_both_named_formats_use_confirmed_envelope_and_keep_tokens_opaque(self):
        original = payload()
        original["refresh_token"] = "  fixture-opaque-refresh-with-whitespace  "
        cpa = export.build_cpa_document(original)
        sub = export.build_sub2api_document([original])
        self.assertEqual(cpa["accounts"], sub["accounts"])
        self.assertEqual(credentials(cpa)["refresh_token"], original["refresh_token"])

    def test_refresh_client_uses_issuing_oauth_source_not_workspace_web_client(self):
        candidate = payload()
        candidate["access_token"] = token(client="fixture-workspace-web-client")
        candidate["oauth"] = {
            "refresh_token": candidate["refresh_token"], "id_token": candidate["id_token"],
            "access_token": token(workspace="fixture-personal", client="fixture-oauth-client"),
            "client_id": "fixture-oauth-client", "account_id": "fixture-personal",
            "organization_id": "fixture-personal-org",
        }
        candidate["organization_id"] = "fixture-selected-org"
        document = credentials(export.build_cpa_document(candidate))
        self.assertEqual(document["client_id"], "fixture-oauth-client")
        self.assertEqual(document["organization_id"], "fixture-selected-org")
        self.assertEqual(document["chatgpt_account_id"], "workspace-fixture")

    def test_unrelated_nested_oauth_metadata_cannot_replace_export_client_or_org(self):
        candidate = payload()
        candidate["oauth"] = {"email": "other@example.test", "client_id": "fixture-wrong-client",
                              "organization_id": "fixture-wrong-org", "refresh_token": "fixture-unrelated-refresh"}
        document = credentials(export.build_cpa_document(candidate))
        self.assertEqual(document["client_id"], "fixture-oauth-client")
        self.assertEqual(document["organization_id"], "")
        candidate["oauth"]["refresh_token"] = candidate["refresh_token"]
        with self.assertRaisesRegex(export.AssetExportError, "账号归属"):
            export.build_cpa_document(candidate)

    def test_nested_identity_audience_beats_unrelated_workspace_at_client(self):
        candidate = payload()
        identity = candidate.pop("id_token")
        candidate["access_token"] = token(client="fixture-web-client")
        candidate["oauth"] = {"refresh_token": candidate["refresh_token"], "id_token": identity}
        document = credentials(export.build_cpa_document(candidate))
        self.assertEqual(document["client_id"], "fixture-oauth-client")

    def test_conflicting_client_ids_for_the_same_refresh_token_are_rejected(self):
        candidate = payload()
        candidate["client_id"] = "fixture-client-one"
        candidate["oauth"] = {"refresh_token": candidate["refresh_token"], "client_id": "fixture-client-two"}
        with self.assertRaisesRegex(export.AssetExportError, "客户端"):
            export.build_cpa_document(candidate)

    def test_selected_access_token_can_supply_real_organization_id(self):
        candidate = payload()
        candidate["access_token"] = token(organization="fixture-real-org")
        self.assertEqual(credentials(export.build_cpa_document(candidate))["organization_id"], "fixture-real-org")
        wrapped = export.build_cpa_document(candidate)
        self.assertEqual(credentials(export.build_cpa_document(wrapped))["organization_id"], "fixture-real-org")

    def test_custom_model_mapping_is_copied_without_mutating_inputs_or_defaults(self):
        candidate = payload()
        candidate["model_mapping"] = {"fixture-model-alias": "fixture-model-target"}
        result = export.build_sub2api_account(candidate)
        self.assertEqual(result["credentials"]["model_mapping"], candidate["model_mapping"])
        result["credentials"]["model_mapping"]["fixture-model-alias"] = "fixture-changed-target"
        self.assertEqual(candidate["model_mapping"]["fixture-model-alias"], "fixture-model-target")
        self.assertEqual(len(export.build_sub2api_account(payload())["credentials"]["model_mapping"]), 9)

    def test_zero_sample_expiry_never_overrides_the_actual_access_token_expiry(self):
        candidate = export.build_cpa_document(payload())
        credentials(candidate)["expires_at"] = 0
        candidate["accounts"][0]["expires_at"] = 9999999999
        for build in (export.build_cpa_document, lambda item: export.build_sub2api_document([item])):
            output = build(candidate)
            self.assertEqual(credentials(output)["expires_at"], 2208988800)
            self.assertNotIn("expires_at", output["accounts"][0])

    def test_batch_export_keeps_each_accounts_credentials_and_integer_expiry_separate(self):
        first, second = payload(), payload()
        second.update(email="second@example.test", access_token=token(email="second@example.test", workspace="second-workspace", exp=2208988900),
                      id_token=token(email="second@example.test", workspace="second-workspace"),
                      account_id="second-workspace", chatgpt_account_id="second-workspace", refresh_token="fixture-second-refresh")
        result = export.build_sub2api_document([first, second])
        self.assertEqual(len(result["accounts"]), 2)
        for source, account in zip((first, second), result["accounts"]):
            for key in ("email", "access_token", "refresh_token", "id_token", "chatgpt_account_id"):
                self.assertEqual(account["credentials"][key], source[key])
        self.assertEqual([account["credentials"]["expires_at"] for account in result["accounts"]], [2208988800, 2208988900])

    def test_multiple_account_wrapper_cannot_be_silently_collapsed(self):
        with self.assertRaisesRegex(export.AssetExportError, "唯一账号"):
            export.build_cpa_document({"accounts": [payload(), payload()]})

    def test_failed_atomic_replace_preserves_previous_complete_file(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(export.save_cpa_file(payload(), directory))
            previous = filename.read_bytes()
            candidate = payload()
            candidate["refresh_token"] = "fixture-rotated-refresh"
            with patch.object(export.os, "replace", side_effect=OSError("fixture interrupted replace")):
                with self.assertRaises(OSError):
                    export.save_cpa_file(candidate, directory)
            self.assertEqual(filename.read_bytes(), previous)
            self.assertEqual(list(filename.parent.glob(".export-*")), [])

    def test_export_files_are_private_and_pairs_do_not_collide(self):
        with tempfile.TemporaryDirectory() as directory:
            with ThreadPoolExecutor(max_workers=4) as pool:
                pairs = list(pool.map(lambda _: export.save_export_pair(payload(), directory), range(12)))
            paths = [Path(value) for pair in pairs for value in pair.values()]
            self.assertEqual(len(set(paths)), 24)
            for pair in pairs:
                cpa = json.loads(Path(pair["cpa"]).read_text(encoding="utf-8"))
                sub = json.loads(Path(pair["sub2api"]).read_text(encoding="utf-8"))
                self.assertEqual(credentials(cpa), credentials(sub))
                self.assertEqual(credentials(cpa)["refresh_token"], payload()["refresh_token"])
                self.assertEqual(credentials(cpa)["chatgpt_account_id"], "workspace-fixture")
            if os.name != "nt":
                for path in paths:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_pair_write_failure_publishes_neither_format(self):
        with tempfile.TemporaryDirectory() as directory:
            original_writer = export._atomic_json
            calls = []
            def fail_second(path, document):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError("fixture disk write failed")
                return original_writer(path, document)
            with patch.object(export, "_atomic_json", side_effect=fail_second):
                with self.assertRaises(OSError):
                    export.save_export_pair(payload(), directory)
            self.assertEqual(list(Path(directory).rglob("*.json")), [])
            self.assertEqual(list(Path(directory).rglob(".pending-*")), [])

    def test_sub2api_same_instant_exports_are_unique(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = {export.save_sub2api_file([payload()], directory) for _ in range(20)}
            self.assertEqual(len(paths), 20)
            for path in paths:
                self.assertEqual(len(json.loads(Path(path).read_text(encoding="utf-8"))["accounts"]), 1)


if __name__ == "__main__":
    unittest.main()
