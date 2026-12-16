"""The UI release must preserve deployment-specific inventory and runtime behavior."""
from pathlib import Path
import unittest

from scripts.prepare_console_overlay import merge_accounts, replace_once


LOCAL = (Path(__file__).resolve().parents[1] / "frontend/src/views/Accounts.vue").read_text(encoding="utf-8")
LIVE = """
import TablePanel from '../components/TablePanel.vue'
const actionBusy = ref(false)
const rows = 'json_accounts'
function runtime() {
    const response = await request('/admin/json-assets/runtime-config')
    const groups = { register: '注册配置', proxy: '网络代理', sms: 'SMS 接码' }
    const fields = [
      ...[select('proxy_mode', 'Connection')].map(identity),
      ...[select('sms_platform', 'SMS'), secret('sms_api_key', 'Key')].map(identity),
    ]
    form.value = { includeHidden: true, values: { ...response.config }, submit: values => {
      const { _group, ...payload } = values
      return post('/admin/json-assets/runtime-config', payload)
    } }
}
async function addPhone() { existingPhoneAction() }
async function joinWorkspace() { existingWorkspaceAction() }
<h1>{{ { jobs: '注册任务', assets: '账号库存', history: '运行记录' }[section] }}</h1>
      <form class="toolbar">
      </form>
<button v-else-if="selected.length" :icon="Delete">Delete</button>
<button v-if="row.error_code !== 'SMS_PENDING'">Start</button>
    <FormDialog :spec="form" @close="form = null" @saved="saved" />
    <LogDrawer />
"""


class ConsoleOverlayTests(unittest.TestCase):
    def test_runtime_actions_and_pending_guard_remain_unchanged(self):
        merged = merge_accounts(LIVE, LOCAL)
        for line in [
            "async function addPhone() { existingPhoneAction() }",
            "async function joinWorkspace() { existingWorkspaceAction() }",
            """<button v-if="row.error_code !== 'SMS_PENDING'">Start</button>""",
            "...[select('sms_platform', 'SMS'), secret('sms_api_key', 'Key')].map(identity)",
        ]:
            self.assertIn(line, merged)

    def test_catalogue_is_separate_and_does_not_disable_runtime_sms_save(self):
        merged = merge_accounts(LIVE, LOCAL)
        self.assertIn("catalogue: '平台查询'", merged)
        self.assertIn("model._group === 'catalogue'", merged)
        self.assertIn("model._group !== 'catalogue'", merged)
        self.assertNotIn("model._group !== 'sms'", merged)
        self.assertIn("extraDirty: () => smsDirty.value", merged)
        self.assertNotIn("proxyTestBusy", merged)
        self.assertNotIn("TaskHistoryDrawer", merged)

    def test_inventory_cannot_offer_job_deletion(self):
        merged = merge_accounts(LIVE, LOCAL)
        self.assertIn("""v-else-if="selected.length && ['jobs', 'history'].includes(section)" """, merged)
        self.assertIn("accounts: '账号库存'", merged)

    def test_filters_and_proxy_help_are_from_reviewed_shared_ui(self):
        merged = merge_accounts(LIVE, LOCAL)
        self.assertIn('class="filter-bar"', merged)
        self.assertIn("help: '完整地址含协议", merged)
        self.assertIn("v.proxy_mode==='dynamic'", merged)

    def test_changed_baseline_fails_closed(self):
        with self.assertRaises(ValueError):
            merge_accounts(LIVE.replace("'json_accounts'", "'different'"), LOCAL)
        with self.assertRaises(ValueError):
            replace_once("duplicate duplicate", "duplicate", "replacement")
