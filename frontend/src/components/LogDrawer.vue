<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Refresh, VideoPause, VideoPlay, ArrowRight } from '@element-plus/icons-vue'
import { post, type Row } from '../core/api'
import TaskConsole from './TaskConsole.vue'
import { taskStream } from '../core/taskStream'
import { accountAuditItems, configurationAuditItems, remainingSeconds, secretDeadline } from '../core/taskAudit.mjs'
const props = defineProps<{ open: boolean; jobId?: number }>()
const emit = defineEmits<{ close: [] }>()
const lines = ref<string[]>([])
const events = ref<Row[]>([])
const mode = ref('actions')
const verification = ref<Row | null>(null)
const audit = ref<Row | null>(null)
const auditOpen = ref(false)
const clock = ref(Date.now())
const verificationDeadline = ref(0)
let clockTimer: ReturnType<typeof setInterval> | undefined
const revealedOtp = ref('')
const codeLoading = ref(false)
const codeError = ref('')
let codeRequest: AbortController | undefined
let requestedCodeKey = ''
const verificationRemaining = computed(() => remainingSeconds(verificationDeadline.value, clock.value))
const canReveal = computed(() => !!verification.value?.available && verificationRemaining.value > 0)
const accountItems = computed(() => accountAuditItems(audit.value?.account))
const configItems = computed(() => configurationAuditItems(audit.value || {}))
const verificationEvents = computed<Row[]>(() => verification.value?.received_at ? [{
  id:`private-verification-${props.jobId}-${verification.value.received_at}`, time:verification.value.received_at,level:'INFO',
  message:revealedOtp.value ? `收到邮箱验证码：${revealedOtp.value}` : !canReveal.value ? '收到邮箱验证码（已过期）' : codeError.value ? '收到邮箱验证码（未能读取）' : '收到邮箱验证码（读取中）',
}] : [])
const visibleEvents = computed(() => events.value.filter(event => event.level !== 'DEBUG' && !String(event.message).startsWith('指纹:')))
const job = ref<Row | null>(null)
const paused = ref(false)
const connection = ref('')
const error = ref('')
const level = ref('')
const busy = ref(false)
let closeStream: (() => void) | undefined
let stopped = false
function load() {
  stop()
  requestedCodeKey = ''
  if (stopped || !props.open || paused.value) return
  busy.value = true
  closeStream = taskStream(`/admin/json-assets/logs/events?${new URLSearchParams({ ...(props.jobId ? { job_id: String(props.jobId) } : {}), level: level.value })}`, {
    onSnapshot(data) {
      lines.value = data.lines; events.value = data.events || []; job.value = data.job; audit.value = data.audit || null
      if (verification.value?.received_at !== data.verification?.received_at) concealCode()
      verification.value = data.verification; clock.value = Date.now()
      verificationDeadline.value = data.verification?.available ? secretDeadline(data.verification.expires_in_seconds, clock.value) : 0
      if (!canReveal.value) concealCode()
      else void loadVerification()
      error.value = ''; busy.value = false
    },
    onError(e) { error.value = e.message; busy.value = false },
    onConnection(state) { connection.value=({connected:'实时连接',completed:'执行已结束',reconnecting:'正在重连',paused:'后台已暂停，切回后续接'} as Row)[state] || state; if (state === 'reconnecting') error.value = '连接中断，正在重连'; else error.value = '' },
  })
}
function stop() { closeStream?.(); closeStream = undefined; busy.value = false; codeRequest?.abort(); codeLoading.value = false }
function concealCode() { revealedOtp.value = '' }
function updateClock() {
  clock.value = Date.now()
  if (!canReveal.value) concealCode()
}
watch(() => [props.open, props.jobId], () => {
  stop(); concealCode(); clearInterval(clockTimer); verification.value = null; verificationDeadline.value = 0; codeError.value = ''; requestedCodeKey = ''
  audit.value = null; auditOpen.value = false; lines.value = []; events.value = []; job.value = null
  if (props.open) { clockTimer = setInterval(updateClock, 1000); void load() }
}, { immediate:true })
watch(paused, load)
watch(level, () => void load())
onBeforeUnmount(() => { stopped = true; stop(); concealCode(); clearInterval(clockTimer) })
async function loadVerification() {
  const key = `${props.jobId}:${verification.value?.received_at}`
  if (!props.open || !canReveal.value || requestedCodeKey === key) return
  requestedCodeKey = key; codeRequest?.abort()
  const active = new AbortController(); codeRequest = active; codeLoading.value = true; codeError.value = ''
  try {
    const value = await post(`/admin/json-assets/jobs/${props.jobId}/verification-code`,{}, {signal:active.signal})
    if (active.signal.aborted || !props.open || value.job_id !== props.jobId || value.received_at !== verification.value?.received_at) return
    clock.value = Date.now()
    verificationDeadline.value = Math.min(verificationDeadline.value, secretDeadline(value.expires_in_seconds, clock.value))
    if (canReveal.value && /^\d{4,10}$/.test(String(value.otp || ''))) revealedOtp.value = String(value.otp)
  } catch (error:any) {
    if (!active.signal.aborted) {
      if (error.status === 404) { verificationDeadline.value = 0; concealCode() }
      else codeError.value = error.message
    }
  } finally { if (codeRequest === active) codeLoading.value = false }
}
</script>
<template>
  <el-drawer :model-value="open" title="任务日志" size="min(820px, 100vw)" @close="emit('close')" destroy-on-close>
    <header v-if="job" class="job-heading"><strong>{{ job.email }}</strong><span>{{ job.stage_label }} · {{ job.status_label }}</span><p v-if="job.error" class="error-text">{{ job.error }}</p></header>
    <section v-if="job" class="task-audit" aria-label="任务审计摘要">
      <dl class="audit-grid"><div v-for="item in accountItems" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ item.value }}</dd></div></dl>
      <details :open="auditOpen" @toggle="auditOpen=($event.target as HTMLDetailsElement).open">
        <summary><el-icon><ArrowRight/></el-icon><span>任务配置</span><small v-if="audit?.batch">批次 #{{ audit.batch.id }} · {{ audit.batch.quantity }} 个任务</small></summary>
        <dl class="audit-grid config-grid"><div v-for="item in configItems" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ item.value }}</dd></div></dl>
      </details>
    </section>
    <section v-if="job" class="verification-status" aria-label="邮箱验证码状态">
      <div><strong>邮箱验证码</strong><output v-if="revealedOtp" aria-label="邮箱验证码">{{ revealedOtp }}</output><span v-if="canReveal">{{ verificationRemaining }} 秒后过期</span><span v-else>{{ verification?.received_at ? '已过期' : '未留存' }}</span></div>
      <time v-if="verification?.received_at">收码 {{ String(verification.received_at).replace('T',' ').slice(0,19) }}</time>
      <span v-if="codeLoading">读取中</span><span v-if="codeError" class="error-text">{{ codeError }}</span>
    </section>
    <div class="toolbar log-toolbar"><el-segmented v-model="mode" :options="[{label:'动作记录',value:'actions'},{label:'原始日志',value:'raw'}]" aria-label="日志视图" /><el-select v-model="level" aria-label="日志级别" style="width:100px"><el-option label="全部级别" value="" /><el-option v-for="v in ['INFO','WARN','ERROR']" :key="v" :label="v" :value="v" /></el-select><span class="spacer" />
      <el-tooltip :content="paused ? '恢复更新' : '暂停更新'"><el-button :icon="paused ? VideoPlay : VideoPause" :aria-label="paused ? '恢复更新' : '暂停更新'" @click="paused = !paused" /></el-tooltip>
      <el-tooltip content="刷新"><el-button :icon="Refresh" aria-label="刷新日志" :loading="busy" @click="load" /></el-tooltip>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <TaskConsole class="job-console" :task-key="String(jobId || 'all')" :events="visibleEvents" :private-events="verificationEvents" :raw="mode==='raw'?lines:null" :title="job ? `任务 #${job.id}` : '全部任务'" :connection="paused?'已暂停更新':connection" :started-at="job?.started_at" :finished-at="job?.finished_at" :running="job?.status==='processing'" />
  </el-drawer>
</template>
<style scoped>
.job-heading { display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 12px;margin-bottom:12px; }
.job-heading strong { font-size:14px;overflow-wrap:anywhere; }.job-heading>span { font-size:12px;color:var(--el-text-color-secondary); }
.job-heading p { width:100%;margin:0;font-size:12px;line-height:1.6;overflow-wrap:anywhere; }
.task-audit { border-block:1px solid var(--el-border-color-lighter);padding:10px 0; }
.audit-grid { display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px 18px;margin:0; }
.audit-grid>div { display:grid;grid-template-columns:78px minmax(0,1fr);gap:8px;align-items:baseline;font-size:12px;line-height:1.65; }
.audit-grid dt { color:var(--el-text-color-secondary); }.audit-grid dd { margin:0;overflow-wrap:anywhere; }
.task-audit summary { display:flex;align-items:center;gap:7px;cursor:pointer;padding-top:10px;list-style:none;font-size:12px; }
.task-audit summary::-webkit-details-marker { display:none; }.task-audit summary small { margin-left:auto;color:var(--el-text-color-secondary);font-size:11px; }
.task-audit details[open] summary .el-icon { transform:rotate(90deg); }.config-grid { padding-top:10px; }
.verification-status { display:flex;align-items:center;flex-wrap:wrap;gap:7px 12px;padding:12px 0;font-size:11px;color:var(--el-text-color-secondary); }
.verification-status>div { display:flex;align-items:center;gap:8px; }.verification-status strong { font-size:12px;color:var(--el-text-color-primary);font-weight:500; }
.verification-status time { font-size:11px; }.verification-status output { color:var(--el-text-color-primary);font:600 16px/1.4 monospace; }
.job-console { height:min(54dvh,max(260px,calc(100dvh - 380px)));min-height:260px; }
.log-toolbar .el-button { width:28px;min-width:28px;height:28px;padding:0;margin-left:0; }
@media(max-width:600px) { .audit-grid { grid-template-columns:minmax(0,1fr);gap:4px; }.audit-grid>div { font-size:11px;grid-template-columns:78px minmax(0,1fr); }.job-console { height:min(42dvh,max(240px,calc(100dvh - 530px)));min-height:240px; }.log-toolbar { display:grid;grid-template-columns:minmax(0,1fr) 100px 28px 28px;gap:6px; }.log-toolbar .spacer { display:none; }.log-toolbar :deep(.el-segmented__item) { padding:0 6px;font-size:11px; } }
</style>
