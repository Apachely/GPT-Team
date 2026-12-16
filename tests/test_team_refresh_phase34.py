import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BASE_HTML = ROOT / "app" / "templates" / "base.html"
INDEX_HTML = ROOT / "app" / "templates" / "admin" / "index.html"
MAIN_JS = ROOT / "app" / "static" / "js" / "main.js"
SIDEBAR_CSS = ROOT / "app" / "static" / "css" / "sidebar-fixed.css"


class TeamRefreshPhase34StaticTests(unittest.TestCase):
    def setUp(self):
        self.base = BASE_HTML.read_text(encoding="utf-8")
        self.index = INDEX_HTML.read_text(encoding="utf-8")
        self.main = MAIN_JS.read_text(encoding="utf-8")
        self.css = SIDEBAR_CSS.read_text(encoding="utf-8")

    def test_single_refresh_uses_post_batch_endpoint_and_button_type(self):
        self.assertIn('type="button" class="btn btn-sm btn-icon btn-minimal btn-secondary btn-refresh-team"', self.index)
        refresh_start = self.index.index("async function refreshTeam")
        refresh_end = self.index.index("async function refreshATInModal", refresh_start)
        refresh_body = self.index[refresh_start:refresh_end]
        self.assertIn("runBatchRefreshTask", refresh_body)
        self.assertIn("requestBody: { ids: [Number(teamId)", refresh_body)
        self.assertIn("method: 'POST'", self.index)
        self.assertNotIn("/api/teams/${teamId}/refresh", refresh_body)

    def test_refresh_feedback_has_loading_timeout_finally_and_query_preservation(self):
        self.assertIn("function setButtonLoading", self.main)
        self.assertIn("function parseApiResponse", self.main)
        self.assertIn("function runAdminAction", self.main)
        self.assertIn("button-loading-label", self.main)
        # 批量刷新执行器位于工作台模板的 extra_js 中，通用 loading/反馈 API 位于 main.js。
        self.assertNotIn("progressFeedback", self.index)
        self.assertNotIn("showToast(`正在后台刷新", self.index)
        self.assertIn("updateBatchRefreshToast", self.index)
        self.assertIn("key: BATCH_REFRESH_TOAST_KEY", self.index)
        self.assertIn("finally", self.index)
        self.assertIn("AbortController", self.index)
        self.assertIn("请求超时", self.index)
        self.assertIn("window.location.reload()", self.index)
        self.assertIn("sessionStorage", self.index)

    def test_stale_refresh_is_current_page_normal_pool_and_hidden_aware(self):
        self.assertIn("STALE_REFRESH_SECONDS = 600", self.index)
        self.assertIn("data-team-last-sync", self.index)
        self.assertIn("data-team-pool-type", self.index)
        self.assertIn("row.dataset.teamPoolType === 'normal'", self.index)
        self.assertIn("document.visibilityState === 'hidden'", self.index)
        self.assertIn("runBatchRefreshTask", self.index)

    def test_column_toggle_reads_invalid_storage_defensively(self):
        toggler_start = self.index.index("function initColumnToggler")
        toggler_end = self.index.index("function toggleDropdown", toggler_start)
        toggler = self.index[toggler_start:toggler_end]
        self.assertIn("try", toggler)
        self.assertIn("Array.isArray(parsed)", toggler)
        self.assertNotIn("const saved = JSON.parse(localStorage", toggler)

    def test_global_feedback_uses_keyed_toast_without_external_cards(self):
        self.assertIn("const keyedToastItems = new Map()", self.main)
        self.assertIn("options.key", self.main)
        self.assertNotIn("pushOperationFeedback", self.main)
        self.assertNotIn("operationFeedbackCenter", self.main)
        self.assertNotIn("batchRefreshProgress", self.index)
        self.assertIn("updateBatchRefreshToast", self.index)
        self.assertIn("BATCH_REFRESH_TOAST_KEY", self.index)
        self.assertNotIn(".operation-feedback-center", self.css)
        self.assertIn(".toast-message-stack", self.css)

    def test_member_and_import_feedback_helpers_are_present(self):
        self.assertIn("handleSingleImport", self.main)
        self.assertIn("handleAddMember", self.main)
        self.assertIn("revokeInvite", self.main)
        self.assertIn("deleteMember", self.main)
        self.assertIn("setButtonLoading", self.main)
        self.assertIn("getFriendlyAdminErrorMessage", self.main)

    def test_team_import_preserves_scene_and_classifies_known_failures(self):
        self.assertIn("async function parseApiResponse(response, errorScene = 'common')", self.main)
        self.assertIn("const errorScene = options.errorScene || 'common'", self.main)
        self.assertIn("delete fetchOptions.errorScene", self.main)
        self.assertIn("parseApiResponse(response, errorScene)", self.main)
        self.assertIn("errorScene: 'import'", self.main)
        self.assertIn("该 Team 已存在，无需重复导入", self.main)
        self.assertIn("AT 已失效，请重新登录 ChatGPT 获取新的 AT 后再导入", self.main)
        self.assertIn("该 AT 未关联可导入的 Team 账号", self.main)

        # 单个、文本批量与 JSON 批量的失败信息均应经过导入场景分类。
        self.assertGreaterEqual(
            self.main.count("getFriendlyAdminErrorMessage(res.error || '导入失败', 0, 'import')"),
            2,
        )

    def test_team_drawers_have_scoped_structure_and_responsive_dimensions(self):
        self.assertIn('id="manageMembersModal" class="modal-overlay team-drawer team-drawer-members"', self.base)
        self.assertIn('id="editTeamModal" class="modal-overlay team-drawer team-drawer-edit"', self.index)
        self.assertIn('id="importTeamModal" class="modal-overlay team-drawer team-drawer-import"', self.base)
        self.assertIn('height: 100dvh', self.css)
        self.assertIn('width: min(56rem, 100vw)', self.css)
        self.assertIn('background: var(--bg-surface)', self.css)
        self.assertIn('border-left: 1px solid var(--border-base)', self.css)
        self.assertIn('width: min(44rem, 100vw)', self.css)
        self.assertIn('width: min(50rem, 100vw)', self.css)
        self.assertIn('width: 100vw', self.css)
        self.assertIn('env(safe-area-inset-bottom)', self.css)
        self.assertNotIn('<div class="modal" style="max-width: 800px;">', self.base)

    def test_member_drawer_uses_single_body_scroll_and_accessible_dynamic_rows(self):
        members_start = self.base.index('id="manageMembersModal"')
        members_end = self.base.index('id="toast"', members_start)
        members = self.base[members_start:members_end]
        self.assertEqual(members.count('max-height: 250px'), 0)
        self.assertIn('class="modal-footer"', members)
        self.assertIn('class="modal-header-copy"', members)
        self.assertIn('member-table-container', members)
        self.assertIn('class="member-actions-column"', members)
        self.assertIn('title="${escapeHtml(m.email)}"', self.main)
        self.assertIn('data-label="邮箱"', self.main)
        self.assertIn('member-invite-form', self.css)

    def test_modal_controller_resets_scroll_exclusivity_escape_aria_and_focus(self):
        self.assertIn("closeFloatingDropdowns();", self.main[self.main.index("function showModal"):self.main.index("function resetBatchImportForm")])
        self.assertIn(".modal-overlay.show:not(.operation-log-drawer-overlay)", self.main)
        self.assertIn("resetModalBodyScroll(modal)", self.main)
        modal_controller = self.main[self.main.index("function updateModalAria"):self.main.index("function switchModalTab")]
        self.assertIn("aria-hidden", modal_controller)
        self.assertIn("_returnFocus", self.main)
        self.assertIn("event.key === 'Escape'", self.main)
        self.assertIn("dataset.placement", self.main)

    def test_team_edit_and_import_use_fixed_action_footers(self):
        edit_start = self.index.index('id="editTeamModal"')
        edit_end = self.index.index('{% endblock %}', edit_start)
        edit = self.index[edit_start:edit_end]
        self.assertIn('id="editTeamSubmitBtn"', edit)
        self.assertIn('form="editTeamForm"', edit)
        self.assertIn('token-input-group', edit)
        import_start = self.base.index('id="importTeamModal"')
        import_end = self.base.index('<!-- 生成兑换码', import_start)
        imported = self.base[import_start:import_end]
        self.assertIn('id="importSingleSubmitBtn"', imported)
        self.assertIn('id="importBatchSubmitBtn"', imported)
        self.assertIn("switchModalTab('importTeamModal', 'singleImport')", self.main)
        self.assertIn("form=" + '"batchImportForm"', imported)

    def test_static_browser_metrics_cover_rect_scroll_overflow_aria_and_unique_show(self):
        for modal_id, source in (
            ('manageMembersModal', self.base),
            ('importTeamModal', self.base),
            ('editTeamModal', self.index),
        ):
            self.assertEqual(source.count(f'id="{modal_id}"'), 1)
            modal_start = source.index(f'id="{modal_id}"')
            modal_end = source.find('</div>', modal_start)
            self.assertNotEqual(modal_end, -1)
            self.assertIn('aria-hidden="true"', source[modal_start:modal_start + 180])

        self.assertIn('getBoundingClientRect()', self.main)
        self.assertIn('scrollHeight', self.main)
        self.assertIn('clientHeight', self.main)
        self.assertIn('overflow-y: auto', self.css)
        self.assertIn('overflow-x: auto', self.css)
        self.assertIn('overflow-y: hidden', self.css)
        self.assertIn('max-height: none', self.css)
        self.assertIn("document.querySelectorAll('.modal-overlay.show')", self.main)
        self.assertIn('operationLogClose', self.main)
        self.assertIn('modal.classList.add(\'show\')', self.main)
        self.assertIn('modal.classList.remove(\'show\')', self.main)


class TeamRefreshPhase34BackendTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from app.routes import admin, api
        from app.services.team import TeamService
        cls.admin = admin
        cls.api = api
        cls.TeamService = TeamService

    async def test_legacy_get_is_not_a_mutation_entrypoint(self):
        response = await self.api.retired_get_refresh(7)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.headers.get("allow"), "POST")

    async def test_get_all_teams_dto_has_refresh_metadata_fields(self):
        service = self.TeamService()

        class ScalarResult:
            def scalar(self):
                return 1

            def scalars(self):
                return self

            def all(self):
                return [type("Team", (), {
                    "id": 1, "email": "owner@example.com", "account_id": "acct-1",
                    "team_name": "Team", "plan_type": "team", "subscription_plan": "pro",
                    "expires_at": None, "current_members": 0, "max_members": 6,
                    "status": "active", "account_role": "account-owner", "seat_source": "real",
                    "device_code_auth_enabled": False, "warranty_seat_enabled": False,
                    "last_sync": None, "created_at": None, "pool_type": "normal",
                    "redemption_retry_at": None,
                })()]

        class FakeDb:
            async def execute(self, statement):
                # count query and list query both use the same compact fake result.
                return ScalarResult()

        result = await service.get_all_teams(FakeDb(), per_page=20, pool_type="normal")
        self.assertTrue(result["success"])
        dto = result["teams"][0]
        for key in ("seat_source", "account_role", "last_sync"):
            self.assertIn(key, dto)
        self.assertEqual(
            dto["standard_seat_availability"],
            {"available": True, "remaining": 6, "label": "可用"},
        )
        self.assertEqual(
            dto["premium_seat_availability"],
            {"available": False, "remaining": 0, "label": "未启用", "reason": "该工作区未启用高级席位分配"},
        )

    async def test_resolve_max_seats_prefers_actual_account_data(self):
        max_seats, source = self.TeamService.resolve_max_seats(
            [{"account_id": "actual", "max_seats": 9}],
            id_token="not-a-token",
        )
        self.assertEqual(max_seats, 9)
        self.assertEqual(source, "real")

    async def test_batch_request_rejects_retired_pool_marker(self):
        with self.assertRaises(ValueError):
            self.admin.BatchRefreshRequest.model_validate({"ids": [1], "pool_type": "welfare"})


if __name__ == "__main__":
    unittest.main()
