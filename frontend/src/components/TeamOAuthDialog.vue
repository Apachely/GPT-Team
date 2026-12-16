<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Link, Refresh, CopyDocument, CircleCheck, Upload, QuestionFilled } from '@element-plus/icons-vue'
import { post, type Row } from '../core/api'
import { authorizationDraft, callbackRequest, importCredentials } from '../core/teamOAuth.mjs'

const emit = defineEmits<{ close: []; saved: [result: Row] }>()
const draft = ref<Row | null>(null)
const credentials = ref<Row | null>(null)
const callback = ref('')
const email = ref('')
const clientId = ref('')
const redirectUri = ref('')
const advanced = ref<string[]>([])
const busy = ref('')
const error = ref('')
let disposed = false
let controller: AbortController | undefined

function clearSecrets() {
  draft.value = null; credentials.value = null; callback.value = ''; email.value = ''
}
async function generate() {
  if (busy.value || disposed) return
  if (draft.value || credentials.value) {
    try {
      await ElMessageBox.confirm('重新授权后，当前链接和未导入的授权结果将被清除。', '重新授权',
        { confirmButtonText: '重新授权', cancelButtonText: '取消', type: 'warning' })
    } catch { return }
  }
  if (busy.value || disposed) return
  clearSecrets(); busy.value = 'generate'; error.value = ''
  controller = new AbortController()
  try {
    const options: Row = {}
    if (clientId.value.trim()) options.client_id = clientId.value.trim()
    if (redirectUri.value.trim()) options.redirect_uri = redirectUri.value.trim()
    const result = await post('/admin/oauth/openai/authorize', options, { signal: controller.signal })
    if (!disposed) draft.value = authorizationDraft(result.data)
  } catch (e: any) { if (!disposed) error.value = e.message }
  finally { if (!disposed) busy.value = '' }
}
async function complete() {
  if (busy.value || disposed || credentials.value) return
  error.value = ''
  try {
    const body = callbackRequest(callback.value, draft.value)
    busy.value = 'authorize'
    controller = new AbortController()
    const result = await post('/admin/oauth/openai/parse-callback', body, { signal: controller.signal, timeout: 120000 })
    if (!disposed) {
      credentials.value = importCredentials(result.data, draft.value)
      email.value = result.data.email || ''
      callback.value = ''
      // A successful code exchange is kept in memory for import retries, never exchanged twice.
      draft.value = null
    }
  } catch (e: any) { if (!disposed) error.value = e.message }
  finally { if (!disposed) busy.value = '' }
}
function pasteCallback(event: ClipboardEvent) {
  if (busy.value || disposed || !draft.value) return
  const text = event.clipboardData?.getData('text/plain') || ''
  try { callbackRequest(text, draft.value) } catch { return }
  event.preventDefault()
  callback.value = text.trim()
  return complete()
}
function changedCallback() {
  if (!callback.value.trim()) return
  void complete()
}
async function save() {
  if (busy.value || disposed || !credentials.value) return
  busy.value = 'import'; error.value = ''
  controller = new AbortController()
  try {
    const result = await post('/admin/teams/import', { ...credentials.value }, { signal: controller.signal, timeout: 120000 })
    if (!disposed) {
      clearSecrets()
      ElMessage.success(result.message || '工作区已导入')
      emit('saved', result); emit('close')
    }
  } catch (e: any) { if (!disposed) error.value = e.message }
  finally { if (!disposed) busy.value = '' }
}
async function copyLink() {
  if (!draft.value) return
  try { await navigator.clipboard.writeText(draft.value.authorize_url); ElMessage.success('授权链接已复制') }
  catch { ElMessage.warning('无法复制，请直接打开授权页面') }
}
async function close() {
  if (busy.value) return
  if (draft.value || credentials.value) {
    try {
      await ElMessageBox.confirm('当前授权尚未导入，关闭后需要重新授权。', '关闭授权',
        { confirmButtonText: '关闭', cancelButtonText: '继续授权', type: 'warning' })
    } catch { return }
  }
  if (busy.value || disposed) return
  clearSecrets(); emit('close')
}
onMounted(generate)
onBeforeUnmount(() => { disposed = true; controller?.abort(); clearSecrets() })
</script>
<template>
  <el-dialog :model-value="true" title="OAuth 授权" width="560px" class="team-oauth-dialog" align-center
    :close-on-click-modal="false" :before-close="close" :show-close="!busy">
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="oauth-error" />
    <template v-if="!credentials">
      <div class="oauth-connect">
        <el-button v-if="draft" tag="a" :href="draft.authorize_url" target="_blank" rel="noopener noreferrer"
          :icon="Link" type="primary" :disabled="!!busy">打开授权页面</el-button>
        <el-button v-else type="primary" :icon="Link" :loading="busy === 'generate'" @click="generate">准备授权</el-button>
        <el-tooltip v-if="draft" content="复制授权链接"><el-button :icon="CopyDocument" :disabled="!!busy" aria-label="复制授权链接" @click="copyLink" /></el-tooltip>
        <el-tooltip v-if="draft" content="重新授权"><el-button :icon="Refresh" :disabled="!!busy" aria-label="重新授权" @click="generate" /></el-tooltip>
      </div>
      <el-form label-position="top" @submit.prevent="complete">
        <el-form-item>
          <template #label><span class="oauth-label">登录完成后的地址
            <el-tooltip content="登录后若 localhost 页面无法打开，仍可复制地址栏中的完整地址。" placement="top"><el-icon tabindex="0" aria-label="回调页面无法打开"><QuestionFilled /></el-icon></el-tooltip>
          </span></template>
          <el-input v-model="callback" type="textarea" :rows="4" :disabled="!!busy || !draft" autocomplete="off"
            aria-label="登录完成后的地址" placeholder="http://localhost:1455/auth/callback?code=..."
            @paste="pasteCallback" @change="changedCallback" />
        </el-form-item>
      </el-form>
      <el-collapse v-model="advanced" class="oauth-advanced">
        <el-collapse-item title="高级设置" name="advanced">
          <el-form label-position="top">
            <el-form-item label="Client ID"><el-input v-model="clientId" :disabled="!!busy" placeholder="使用系统默认值" autocomplete="off" aria-label="授权 Client ID" /></el-form-item>
            <el-form-item label="回调地址"><el-input v-model="redirectUri" :disabled="!!busy" placeholder="使用系统默认值" autocomplete="off" aria-label="授权回调地址" /></el-form-item>
            <el-button :icon="Refresh" :disabled="!!busy" @click="generate">重新生成授权链接</el-button>
          </el-form>
        </el-collapse-item>
      </el-collapse>
    </template>
    <section v-else class="oauth-ready" aria-label="待导入授权">
      <div class="oauth-ready-heading"><el-icon><CircleCheck /></el-icon><h2>授权已完成</h2></div>
      <dl>
        <div v-if="email"><dt>授权账号</dt><dd>{{ email }}</dd></div>
        <div><dt>访问凭据</dt><dd>{{ credentials.access_token ? '已取得' : '待刷新' }}</dd></div>
        <div><dt>刷新凭据</dt><dd>{{ credentials.refresh_token ? '已取得' : '未返回' }}</dd></div>
        <div><dt>导入范围</dt><dd>按现有规则识别该账号的工作区</dd></div>
      </dl>
      <el-alert title="相同工作区将更新凭据，保留已有席位设置和历史记录。" type="warning" :closable="false" show-icon />
    </section>
    <template #footer>
      <el-button :disabled="!!busy" @click="close">取消</el-button>
      <el-button v-if="credentials" :icon="Upload" type="primary" :loading="busy === 'import'" @click="save">确认导入</el-button>
      <el-button v-else type="primary" :icon="CircleCheck" :disabled="!draft || !callback.trim() || busy === 'generate'"
        :loading="busy === 'authorize'" @click="complete">完成授权</el-button>
    </template>
  </el-dialog>
</template>
<style scoped>
.oauth-error { margin-bottom: 16px; }
.oauth-connect { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 24px; }
.oauth-connect .el-button + .el-button { margin-left: 0; }
.oauth-label { display: inline-flex; gap: 7px; align-items: center; }
.oauth-label .el-icon { color: var(--el-text-color-secondary); }
.oauth-advanced { border-bottom: 0; }
.oauth-ready-heading { display: flex; align-items: center; gap: 10px; margin-bottom: 20px; }
.oauth-ready-heading .el-icon { color: var(--el-color-success); font-size: 24px; }
.oauth-ready h2 { margin: 0; font-size: 16px; }
.oauth-ready dl { margin: 0 0 20px; }
.oauth-ready dl > div { display: grid; grid-template-columns: 84px minmax(0, 1fr); gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--el-border-color-lighter); }
.oauth-ready dt { color: var(--el-text-color-secondary); }
.oauth-ready dd { margin: 0; overflow-wrap: anywhere; }
</style>
