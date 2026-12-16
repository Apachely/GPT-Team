<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh, Download, CircleCheck, Box, Warning, Clock, Right, Back, Loading } from '@element-plus/icons-vue'
import { post, request, type Row } from '../core/api'

const emit = defineEmits<{ close: [] }>()
const state = ref<Row>({})
const busy = ref(false)
const error = ref('')
const maintenance = ref(false)
const reconnectSeconds = ref(0)
let disconnectedAt: number | undefined
const historyTab = ref('notes')
const confirming = ref(false)
const taskView = ref(false)
let timer: ReturnType<typeof setTimeout> | undefined
let closed = false
let loading = false
let revision = 0
let controller: AbortController | undefined
const stages: Record<string, string> = {
  queued: '等待更新', downloading: '下载并校验', building: '后台构建新版',
  backing_up: '备份数据', switching: '切换版本', checking: '检查服务',
  succeeded: '更新完成', failed: '更新失败，原服务保持运行', rolled_back: '检查未通过，已恢复原版本',
  recovery_required: '自动恢复未完成，需要管理员处理',
}
const active = computed(() => state.value.job && !['succeeded', 'failed', 'rolled_back', 'recovery_required'].includes(state.value.job.status))
const jobFailed = computed(() => ['failed', 'rolled_back', 'recovery_required'].includes(state.value.job?.status))
const recoveryRequired = computed(() => state.value.job?.status === 'recovery_required')
const retryable = computed(() => !!state.value.enabled && ['failed', 'rolled_back'].includes(state.value.job?.status))
const backupEnabled = computed(() => state.value.backup_policy?.enabled !== false)
const history = computed<Row[]>(() => state.value.history || (state.value.job ? [state.value.job] : []))
const progress = computed(() => {
  if (state.value.job?.status === 'succeeded') return 100
  const value = state.value.job?.progress
  return typeof value === 'number' && Number.isFinite(value) ? Math.max(0, Math.min(99, Math.floor(value))) : null
})
const transferred = computed(() => {
  const { completed_bytes: done, total_bytes: total } = state.value.job || {}
  if (!['downloading', 'backing_up'].includes(state.value.job?.status) ||
    typeof done !== 'number' || typeof total !== 'number' ||
    !Number.isFinite(done) || !Number.isFinite(total) || done < 0 || total <= 0 || done > total) return ''
  return `${(done / 1024 / 1024).toFixed(1)} / ${(total / 1024 / 1024).toFixed(1)} MB`
})
const showingTask = computed(() => !!state.value.job && (!!active.value || taskView.value))
const reconnecting = computed(() => !!error.value && !!active.value)
const reconnectTitle = computed(() => maintenance.value ? '系统维护中，等待服务恢复' : '状态连接中断，正在重新连接')
const taskTitle = computed(() => reconnecting.value ? reconnectTitle.value : stages[state.value.job?.status] || '更新状态未知')
const taskMessage = computed(() => reconnecting.value
  ? maintenance.value ? '服务器已进入维护阶段，恢复后会自动读取实际更新结果。'
    : '暂时无法读取更新状态，不代表任务失败。恢复连接后将自动核对结果，请勿重复提交。'
  : state.value.job?.message)
const succeeded = computed(() => state.value.job?.status === 'succeeded')
const releaseNotes = computed(() => {
  const notes = state.value.available?.notes
  const items = state.value.available
    ? (typeof notes === 'string' ? notes.split(/\r?\n/).map(line => line.replace(/^\s*(?:[-*+]|\d+\.)\s+|^\s*#{1,6}\s+/g, '').trim()).filter(Boolean) : [])
    : (state.value.current_release?.items || [])
  return items.map((text: string) => {
    const match = text.match(/^(?:【|\[)?(新增|优化|修复)(?:】|\])?[\s:：、-]*/)
    return { kind: match?.[1] || '更新', text: match ? text.slice(match[0].length) : text,
      tone: match?.[1] === '新增' ? 'success' : match?.[1] === '修复' ? 'warning' : 'primary' }
  })
})
const packageSize = computed(() => {
  const bytes = Number(state.value.available?.size)
  return Number.isFinite(bytes) && bytes > 0 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : ''
})
const headline = computed(() => error.value ? (active.value ? reconnectTitle.value : '暂时无法连接更新服务')
  : active.value ? `正在更新到 v${state.value.job.version}`
  : !state.value.current_version ? '正在读取版本信息'
  : !state.value.enabled ? '在线更新服务未启用'
  : recoveryRequired.value ? '上次更新需要人工恢复'
  : state.value.checking ? '正在检查新版本'
  : state.value.check_error ? '检查更新失败'
  : state.value.available ? `新版本 v${state.value.available.version} 可用`
  : state.value.checked_at ? '当前已是最新版本' : '尚未检查更新')
function displayTime(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '-' : date.toLocaleString()
}
function resetConnection() {
  error.value = ''; maintenance.value = false; reconnectSeconds.value = 0; disconnectedAt = undefined
}
async function load() {
  if (closed || loading) return
  clearTimeout(timer)
  if (busy.value) { timer = setTimeout(load, 3000); return }
  loading = true
  const currentRevision = revision
  controller = new AbortController()
  try {
    const result = await request('/admin/system-update/status', { signal: controller.signal, timeout: 10000 })
    if (!closed && currentRevision === revision) {
      if (active.value) taskView.value = true
      state.value = { ...state.value, ...result }; resetConnection()
    }
  }
  catch (e: any) {
    if (!closed && currentRevision === revision) {
      error.value = e.message
      maintenance.value = e.status === 503 && e.data?.code === 'update_maintenance'
      disconnectedAt ??= Date.now()
      reconnectSeconds.value = Math.floor((Date.now() - disconnectedAt) / 1000)
    }
  }
  finally {
    loading = false
    if (!closed) { clearTimeout(timer); timer = setTimeout(load, active.value || state.value.checking ? 3000 : 15000) }
  }
}
async function check() {
  if (closed || busy.value || confirming.value || active.value || state.value.checking || recoveryRequired.value || !state.value.enabled) return
  revision++
  busy.value = true
  try {
    const result = await post('/admin/system-update/check')
    if (!closed) { state.value = { ...state.value, ...result }; resetConnection() }
  }
  catch (e: any) { error.value = e.message }
  finally { busy.value = false; clearTimeout(timer); if (!closed) timer = setTimeout(load, 3000) }
}
async function retry() {
  if (closed || !retryable.value || busy.value || confirming.value || active.value || state.value.checking) return
  taskView.value = false
  historyTab.value = 'notes'
  await check()
}
async function apply() {
  const release = state.value.available
  if (closed || !release || busy.value || confirming.value || active.value || state.value.checking || state.value.check_error || error.value || recoveryRequired.value || !state.value.enabled) return
  const withBackup = backupEnabled.value
  confirming.value = true
  try {
    const policy = withBackup
      ? '备份数据并切换容器。检查未通过时恢复原版本。'
      : '不创建自动备份，直接切换容器。新版启动后若检查未通过，将保留现有数据并暂停访问，不自动恢复到更新前。'
    await ElMessageBox.confirm(`更新到 ${release.version}？先在后台下载并构建新版，期间旧版继续服务；准备完成后短暂停止访问，${policy}`, '确认更新',
      { confirmButtonText: withBackup ? '备份并更新' : '确认更新', cancelButtonText: '取消', type: 'warning', center: true })
  } catch { return }
  finally { confirming.value = false }
  if (closed || active.value || busy.value || state.value.checking || state.value.check_error || error.value || !state.value.enabled || recoveryRequired.value || release.sha256 !== state.value.available?.sha256 || withBackup !== backupEnabled.value) return
  revision++
  busy.value = true
  try {
    const result = await post('/admin/system-update/apply', { release_id: release.release_id, digest: release.sha256 })
    if (!closed) { state.value = { ...state.value, ...result }; resetConnection(); taskView.value = true; ElMessage.success('更新任务已提交') }
  } catch (e: any) { error.value = e.message }
  finally { busy.value = false; clearTimeout(timer); if (!closed) timer = setTimeout(load, 3000) }
}
function refreshPage() { window.location.reload() }
onMounted(load)
onUnmounted(() => { closed = true; controller?.abort(); clearTimeout(timer) })
</script>
<template>
  <section class="release-panel">
    <header class="update-head">
      <span class="update-icon"><el-icon><Download v-if="state.available" /><Box v-else /></el-icon></span>
      <div class="update-head-copy">
        <h2>{{ showingTask ? '系统更新' : state.available ? '发现新版本' : '版本更新' }}<span v-if="state.available && !showingTask">v{{ state.available.version }}</span></h2>
        <p>当前版本 v{{ state.current_version || '...' }}<span v-if="state.current_release?.channel === 'test'"> · 测试版</span></p>
      </div>
    </header>
    <template v-if="showingTask">
      <div class="update-body task-body" aria-label="更新进度" role="status" aria-live="polite">
        <el-progress v-if="active && !reconnecting && progress !== null" type="circle" :percentage="progress" :width="146" :stroke-width="8" class="task-progress">
          <strong>{{ progress }}<small>%</small></strong><span>总体进度（估算）</span>
        </el-progress>
        <div v-else class="task-symbol" :class="{ 'is-success': succeeded, 'is-warning': jobFailed }">
          <template v-if="active"><el-icon class="task-loading"><Loading /></el-icon><span>{{ reconnecting ? '等待连接' : '处理中' }}</span></template>
          <el-icon v-else><CircleCheck v-if="succeeded" /><Warning v-else /></el-icon>
        </div>
        <h3>{{ taskTitle }}</h3>
        <p class="task-version">目标版本 v{{ state.job.version }}</p>
        <p class="task-message">{{ taskMessage }}</p>
        <p v-if="reconnecting" class="task-note">最后确认：{{ stages[state.job.status] || '等待状态' }}<template v-if="progress !== null"> · {{ progress }}%</template>（非实时）</p>
        <el-alert v-if="reconnecting && reconnectSeconds >= 120" title="已超过两分钟未能读取状态，请检查服务器或网络。页面会继续重试，不会重复执行更新。" type="warning" :closable="false" />
        <p v-if="active && !reconnecting && transferred" class="task-bytes">{{ transferred }}</p>
        <el-alert v-if="state.job.cleanup_warning" :title="state.job.cleanup_warning" type="warning" :closable="false" class="cleanup-warning" />
        <p v-if="active" class="task-note">关闭弹窗后，服务器仍会继续更新。</p>
        <p v-else-if="succeeded" class="task-note">新版本已通过服务检查，刷新页面后使用。</p>
      </div>
      <footer class="update-foot">
        <el-button v-if="!active" :icon="Back" @click="taskView = false">返回详情</el-button>
        <el-button v-if="retryable" type="primary" :icon="Refresh" :loading="busy || state.checking" :disabled="confirming" @click="retry">重新检查更新</el-button>
        <el-button v-if="succeeded" type="primary" :icon="Refresh" @click="refreshPage">刷新页面</el-button>
        <el-button v-else @click="emit('close')">{{ active ? '后台继续' : '关闭' }}</el-button>
      </footer>
    </template>
    <template v-else>
      <el-tabs v-model="historyTab" class="update-tabs">
        <el-tab-pane label="更新详情" name="notes">
          <div class="update-body">
            <div v-if="state.available" class="version-compare">
              <span>v{{ state.current_version }}</span><el-icon><Right /></el-icon><strong>v{{ state.available.version }}</strong><small v-if="packageSize">{{ packageSize }}</small>
            </div>
            <div class="update-status" :class="{ 'is-warning': error || state.check_error || state.enabled === false || recoveryRequired }" role="status" aria-live="polite">
              <el-icon><Warning v-if="error || state.check_error || state.enabled === false || recoveryRequired" /><Refresh v-else-if="state.checking" /><CircleCheck v-else-if="state.checked_at && !state.available" /><Clock v-else /></el-icon>
              <div><strong>{{ headline }}</strong>
                <p v-if="error">{{ error }}</p>
                <p v-else-if="state.check_error">{{ state.check_error }}</p>
                <p v-else-if="state.enabled === false">服务器未连接更新服务，当前无法检查或安装新版本。</p>
                <p v-else-if="recoveryRequired">{{ state.job.message }}</p>
                <small v-else-if="state.available?.published_at">发布于 {{ displayTime(state.available.published_at) }}</small>
                <small v-else-if="state.checked_at">上次检查 {{ displayTime(state.checked_at) }}</small>
              </div>
              <el-tooltip v-if="error || state.enabled === false" content="重新连接"><el-button text :icon="Refresh" aria-label="重新连接更新服务" @click="load" /></el-tooltip>
            </div>
            <p v-if="state.enabled && !backupEnabled" class="backup-policy">自动备份已关闭</p>
            <h3 class="section-title">{{ state.available ? '更新内容' : '当前版本更新内容' }}</h3>
            <ul v-if="releaseNotes.length" class="update-notes">
              <li v-for="(item, index) in releaseNotes" :key="index"><el-tag :type="item.tone" size="small">{{ item.kind }}</el-tag><span>{{ item.text }}</span></li>
            </ul>
            <p v-else class="update-muted">{{ state.available ? '此版本未提供更新说明' : '暂无更新说明' }}</p>
            <button v-if="state.job" type="button" class="last-task" @click="taskView = true"><span>最近更新 · v{{ state.job.version }}</span><span>{{ stages[state.job.status] || '状态未知' }}<el-icon><Right /></el-icon></span></button>
          </div>
        </el-tab-pane>
        <el-tab-pane label="版本历史" name="history">
          <div class="update-body">
            <ol class="version-timeline">
              <li v-if="state.available"><div><strong>v{{ state.available.version }}</strong><el-tag type="success" size="small">可用更新</el-tag></div><time v-if="state.available.published_at">{{ displayTime(state.available.published_at) }}</time><p>{{ state.available.name }}</p></li>
              <li class="is-current"><div><strong>v{{ state.current_version || '...' }}</strong><el-tag type="primary" size="small">当前版本</el-tag></div><p>{{ state.current_release?.title }}</p></li>
              <li v-for="backup in state.rollback_versions || []" :key="backup.id"><div><strong>v{{ backup.version }}</strong><el-tag type="warning" size="small">恢复前需核对</el-tag></div><time>{{ displayTime(backup.created_at) }}</time><p>{{ backup.reason || '仅保留更新前备份，不支持直接回退。' }}</p></li>
            </ol>
            <p v-if="state.rollback_versions?.length" class="rollback-note">历史备份不支持直接回退，恢复前需核对后续订单与到账记录。</p>
            <p v-if="!backupEnabled" class="backup-policy">自动备份已关闭</p>
            <p v-else-if="state.backup_policy?.keep" class="backup-policy">自动更新备份保留：最近 {{ state.backup_policy.keep }} 份</p>
            <h3 class="section-title">更新记录</h3>
            <ul v-if="history.length" class="update-records">
              <li v-for="job in history" :key="job.id"><div><strong>v{{ job.version }}</strong><time>{{ displayTime(job.started_at) }}</time></div><el-tag :type="job.status === 'succeeded' ? 'success' : 'warning'" size="small">{{ stages[job.status] || '状态未知' }}</el-tag><p>{{ job.message }}</p></li>
            </ul>
            <p v-else class="update-muted">{{ state.enabled ? '暂无更新记录' : '更新服务未连接，无法读取更新记录与备份' }}</p>
          </div>
        </el-tab-pane>
      </el-tabs>
      <footer class="update-foot">
        <el-button @click="emit('close')">稍后再说</el-button>
        <el-tooltip :disabled="!!state.enabled" content="服务器尚未配置在线更新服务">
          <span><el-button :icon="Refresh" :type="state.available ? 'default' : 'primary'" :loading="busy || state.checking" :disabled="!state.enabled || !!active || recoveryRequired" @click="check">{{ state.check_error ? '重新检查' : '检查更新' }}</el-button></span>
        </el-tooltip>
        <el-button v-if="state.available" type="primary" :icon="Download" :disabled="recoveryRequired || !!error || !!state.check_error || !state.enabled || state.checking" :loading="busy || confirming" @click="apply">{{ retryable && state.available.version === state.job.version ? '重试更新' : '立即更新' }}</el-button>
      </footer>
    </template>
  </section>
</template>
<style scoped>
.release-panel { display: flex; flex-direction: column; min-width: 0; max-height: min(760px, calc(100svh - 48px)); color: var(--el-text-color-primary); letter-spacing: 0; }
.update-head { display: flex; align-items: flex-start; gap: 14px; padding: 24px 62px 20px 24px; flex-shrink: 0; }
.update-icon { display: grid; place-items: center; flex: 0 0 44px; width: 44px; height: 44px; border-radius: 8px; background: var(--el-color-primary); color: white; font-size: 23px; }
.update-head-copy { min-width: 0; }
.update-head h2 { display: flex; flex-wrap: wrap; gap: 8px; margin: 0; font-size: 18px; line-height: 1.4; overflow-wrap: anywhere; }
.update-head h2 span { color: var(--el-color-primary); }
.update-head p { margin: 7px 0 0; color: var(--el-text-color-secondary); font-size: 12px; }
.update-body { padding: 20px 24px 24px; overflow-y: auto; min-height: 0; }
small, time, .update-muted { color: var(--el-text-color-secondary); font-size: 12px; }
.version-compare { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; padding: 14px 16px; border: 1px solid var(--el-color-primary-light-7); border-radius: 8px; background: var(--el-color-primary-light-9); font-variant-numeric: tabular-nums; }
.version-compare > span { color: var(--el-text-color-secondary); }
.version-compare strong, .version-compare .el-icon { color: var(--el-color-primary); }
.version-compare small { margin-left: auto; }
.update-status { display: flex; align-items: flex-start; gap: 10px; padding: 0 0 22px; }
.version-compare + .update-status { padding-top: 18px; }
.update-status > .el-icon { margin-top: 3px; color: var(--el-color-success); font-size: 20px; }
.update-status.is-warning > .el-icon { color: var(--el-color-warning); }
.update-status > div { flex: 1; min-width: 0; }
.update-status strong { font-size: 14px; line-height: 1.5; }
.update-status p { margin: 7px 0 0; color: var(--el-text-color-secondary); line-height: 1.7; font-size: 13px; overflow-wrap: anywhere; }
.update-status small { display: block; margin-top: 7px; }
.update-tabs { display: flex; flex-direction: column; min-height: 0; }
.update-tabs :deep(.el-tabs__header) { flex-shrink: 0; margin: 0; padding: 0 24px; }
.update-tabs :deep(.el-tabs__content) { overflow-y: auto; }
.update-tabs :deep(.el-tabs__item) { height: 44px; }
.section-title { margin: 0 0 14px; font-size: 12px; font-weight: 600; color: var(--el-text-color-secondary); }
.update-notes { margin: 0; padding: 0; list-style: none; display: grid; gap: 12px; }
.update-notes li { display: flex; align-items: flex-start; gap: 10px; font-size: 13px; line-height: 1.7; }
.update-notes .el-tag { flex-shrink: 0; margin-top: 2px; }
.update-notes li > span { min-width: 0; overflow-wrap: anywhere; }
.update-muted { margin: 12px 0; line-height: 1.7; }
.last-task { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; width: 100%; padding: 16px 0 0; margin-top: 22px; border: 0; border-top: 1px solid var(--el-border-color-light); background: transparent; color: var(--el-text-color-secondary); font: inherit; font-size: 12px; text-align: left; cursor: pointer; }
.last-task > span:last-child { display: flex; align-items: center; gap: 6px; color: var(--el-color-primary); }
.version-timeline { margin: 0 0 20px 5px; padding: 0 0 0 24px; list-style: none; border-left: 2px solid var(--el-border-color-light); }
.version-timeline li { position: relative; padding: 0 0 22px; }
.version-timeline li:last-child { padding-bottom: 0; }
.version-timeline li::before { content: ''; position: absolute; left: -31px; top: 5px; width: 8px; height: 8px; border: 2px solid var(--el-border-color); border-radius: 50%; background: var(--el-bg-color); }
.version-timeline .is-current::before { border-color: var(--el-color-primary); }
.version-timeline li > div { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.version-timeline strong { font-size: 14px; }
.version-timeline time { display: block; margin-top: 8px; }
.version-timeline p { color: var(--el-text-color-secondary); font-size: 13px; line-height: 1.7; margin: 8px 0 0; overflow-wrap: anywhere; }
.rollback-note { padding-left: 12px; border-left: 3px solid var(--el-color-warning); margin: 0 0 24px; font-size: 12px; line-height: 1.7; color: var(--el-text-color-secondary); }
.update-records { margin: 0; padding: 0; list-style: none; }
.update-records li { display: flex; align-items: center; flex-wrap: wrap; gap: 9px; padding: 14px 0; border-top: 1px solid var(--el-border-color-lighter); }
.update-records li > div { display: flex; flex: 1; flex-wrap: wrap; align-items: center; gap: 9px; font-size: 13px; }
.update-records p { flex-basis: 100%; margin: 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.7; overflow-wrap: anywhere; }
.update-records .el-tag { max-width: 100%; height: auto; white-space: normal; line-height: 1.7; }
.update-foot { flex-shrink: 0; display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 10px; padding: 18px 24px 22px; border-top: 1px solid var(--el-border-color-light); }
.update-foot .el-button + .el-button { margin-left: 0; }
.task-body { text-align: center; padding-top: 16px; padding-bottom: 28px; }
.task-progress strong { font-size: 34px; font-variant-numeric: tabular-nums; color: var(--el-color-primary); }
.task-progress strong small { font-size: 18px; color: inherit; }
.task-progress span { display: block; margin-top: 9px; font-size: 11px; color: var(--el-text-color-secondary); }
.task-bytes { font-size: 13px; font-variant-numeric: tabular-nums; color: var(--el-text-color-primary); }
.cleanup-warning { margin-top: 18px; text-align: left; }
.backup-policy { margin: -10px 0 24px; font-size: 12px; color: var(--el-text-color-secondary); }
.task-loading { animation: update-spin 1s linear infinite; }
@keyframes update-spin { to { transform: rotate(360deg); } }
.task-symbol { display: flex; flex-direction: column; justify-content: center; width: 132px; aspect-ratio: 1; margin: 0 auto; border: 7px solid var(--el-color-primary-light-8); border-top-color: var(--el-color-primary); border-radius: 50%; color: var(--el-color-primary); }
.task-symbol strong { font-size: 32px; font-variant-numeric: tabular-nums; }
.task-symbol strong small { font-size: 16px; }
.task-symbol > span { margin-top: 5px; font-size: 12px; color: var(--el-text-color-secondary); }
.task-symbol > .el-icon { margin: auto; font-size: 58px; }
.task-symbol.is-success { border-color: var(--el-color-success-light-8); color: var(--el-color-success); }
.task-symbol.is-warning { border-color: var(--el-color-warning-light-8); color: var(--el-color-warning); }
.task-body h3 { font-size: 18px; line-height: 1.5; margin: 22px 0 8px; }
.task-version, .task-message, .task-note { font-size: 13px; line-height: 1.7; color: var(--el-text-color-secondary); overflow-wrap: anywhere; }
.task-message { margin: 8px 0 0; }
.task-note { margin: 22px 0 0; font-size: 12px; }
:global(html.admin-readable .release-panel h3) { font-size: 19px !important; }
@media (max-width: 600px) { .update-head { gap: 10px; padding-left: 18px; } .update-body, .update-foot { padding-inline: 18px; } .update-tabs :deep(.el-tabs__header) { padding-inline: 18px; } }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; animation: none !important; } }
</style>
