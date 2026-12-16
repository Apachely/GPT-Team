<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Bottom, Download, FullScreen } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import type { Row } from '../core/api'
import { consoleDisplayRows, durationLabel, nearLogBottom, terminalRows } from '../core/taskConsole.mjs'

const props = defineProps<{ events: Row[]; privateEvents?: Row[]; raw?: string[] | null; taskKey?: string; title?: string; connection?: string;
  startedAt?: string | null; finishedAt?: string | null; running?: boolean; estimated?: boolean }>()
const shell = ref<HTMLElement>()
const viewport = ref<HTMLElement>()
const content = ref<HTMLElement>()
const following = ref(true)
const clock = ref(Date.now())
const rows = computed(() => terminalRows(props.events, props.raw))
const displayRows = computed(() => consoleDisplayRows(props.events, props.raw, props.privateEvents || []))
const elapsed = computed(() => durationLabel(props.startedAt, props.finishedAt, clock.value))
let timer: ReturnType<typeof setInterval> | undefined
let observer: ResizeObserver | undefined
let alive = true
async function bottom() {
  following.value = true
  await nextTick()
  if (alive && viewport.value) viewport.value.scrollTop = viewport.value.scrollHeight
}
function onScroll() {
  const el = viewport.value
  if (el) following.value = nearLogBottom(el.scrollTop, el.clientHeight, el.scrollHeight)
}
function exportLog() {
  const text = rows.value.map((row:Row) => [row.time, row.account_id ? `#${row.account_id}` : '', row.level, row.message].filter(Boolean).join(' ')).join('\n')
  const url = URL.createObjectURL(new Blob([text], {type:'text/plain;charset=utf-8'}))
  const link = document.createElement('a')
  link.href = url; link.download = `task-${props.taskKey || 'logs'}.log`; link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
async function fullscreen() {
  try {
    if (document.fullscreenElement) await document.exitFullscreen()
    else if (shell.value?.requestFullscreen) await shell.value.requestFullscreen()
    else ElMessage.info('当前浏览器不支持全屏')
  } catch { ElMessage.warning('无法进入全屏') }
}
watch(() => props.taskKey, () => { following.value = true; void bottom() })
watch(displayRows, () => { if (following.value) void bottom() }, {flush:'post'})
watch(() => props.running, active => {
  clearInterval(timer); clock.value = Date.now()
  if (active) timer = setInterval(() => { clock.value = Date.now() }, 1000)
}, {immediate:true})
onMounted(() => {
  observer = new ResizeObserver(() => { if (following.value) void bottom() })
  if (content.value) observer.observe(content.value)
  void bottom()
})
onBeforeUnmount(() => { alive = false; clearInterval(timer); observer?.disconnect() })
</script>
<template>
  <section ref="shell" class="task-console" aria-label="任务控制台">
    <header class="console-chrome">
      <span class="console-lights" aria-hidden="true"><i></i><i></i><i></i></span>
      <span class="console-title">{{ title || '执行日志' }}</span>
      <time class="console-elapsed" :title="startedAt || '尚未开始'">{{ estimated ? '约耗时' : '耗时' }} {{ elapsed }}</time>
    </header>
    <div class="console-tools">
      <span class="console-connection" role="status"><i :class="{'is-live':connection==='实时连接'}"></i>{{ connection || (running ? '执行中' : '执行记录') }}</span>
      <label class="console-follow"><el-switch v-model="following" size="small" aria-label="自动跟随日志" @change="(value:any)=>{ if(value) bottom() }"/><span>跟随</span></label>
      <el-tooltip content="滚动到底部"><el-button text :icon="Bottom" aria-label="滚动到底部" @click="bottom" /></el-tooltip>
      <el-tooltip content="下载日志"><el-button text :icon="Download" aria-label="下载日志" @click="exportLog" /></el-tooltip>
      <el-tooltip content="全屏日志"><el-button text :icon="FullScreen" aria-label="全屏日志" @click="fullscreen" /></el-tooltip>
    </div>
    <div ref="viewport" class="console-viewport" role="log" aria-live="off" tabindex="0" @scroll="onScroll">
      <div ref="content" class="console-output">
        <div v-for="row in displayRows" :key="row.id" class="console-line" :class="{'raw-line':!!raw}">
          <time v-if="row.time">{{ row.time }}</time>
          <span v-if="row.level" class="console-level" :class="`level-${row.level}`">{{ row.level }}</span>
          <span class="console-message"><span v-if="row.subject_email" class="console-subject">{{ row.subject_email }} · </span><span v-else-if="row.account_id" class="console-subject">#{{ row.account_id }} </span>{{ row.message }}</span>
        </div>
        <div v-if="!displayRows.length" class="console-empty">{{ running ? '等待执行输出...' : '暂无日志' }}</div>
        <span v-if="running && following" class="console-cursor" aria-hidden="true"></span>
      </div>
    </div>
  </section>
</template>
<style scoped>
.task-console { display:flex; flex-direction:column; min-width:0; height:min(66dvh,680px); min-height:280px; overflow:hidden; border:1px solid #393b41; border-radius:8px; background:#191b20; color:#e1e3e8; letter-spacing:0; }
.task-console:fullscreen { height:100dvh; border:0; border-radius:0; }
.console-chrome { display:flex; align-items:center; flex:0 0 38px; gap:12px; padding:0 12px; background:#2a2c32; border-bottom:1px solid #393c44; }
.console-lights { display:flex; gap:6px; flex-shrink:0; }
.console-lights i { width:10px; height:10px; border-radius:50%; background:#f0645b; }
.console-lights i:nth-child(2) { background:#efba4c; }.console-lights i:nth-child(3) { background:#55bf70; }
.console-title { min-width:0; flex:1; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; font-size:12px; color:#d4d6dd; }
.console-elapsed { flex-shrink:0; font:11px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace; color:#bbc2cc; font-variant-numeric:tabular-nums; }
.console-tools { display:flex; align-items:center; flex:0 0 36px; gap:5px; padding:0 8px 0 12px; border-bottom:1px solid #2d3038; }
.console-connection { display:flex; align-items:center; gap:6px; flex:1; min-width:0; font-size:11px; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; color:#a6aebb; }
.console-connection i { width:5px; height:5px; flex-shrink:0; border-radius:50%; background:#818997; }.console-connection i.is-live { background:#62c897; }
.console-follow { display:flex; align-items:center; gap:5px; color:#b7becb; font-size:11px; margin-right:5px; }
.console-tools .el-button { width:27px; height:27px; padding:0; margin:0; color:#b7becb; }.console-tools .el-button:hover { background:#323640; color:#fff; }
.console-viewport { flex:1; min-height:0; overflow:auto; scrollbar-color:#4c515d transparent; scrollbar-width:thin; overscroll-behavior:contain; overflow-anchor:none; }
.console-output { padding:10px 12px 22px; min-height:100%; }
.console-line { display:grid; grid-template-columns:64px 38px minmax(0,1fr); gap:9px; padding:3px 0; font:12px/1.7 ui-monospace,SFMono-Regular,Consolas,"Microsoft YaHei",monospace; }
.console-line.raw-line { display:block; }
.console-line time { color:#8791a3; font-variant-numeric:tabular-nums; }.console-level { font-size:10px; padding-top:2px; color:#729cd7; }.console-level.level-WARN { color:#e1b65b; }.console-level.level-ERROR { color:#ff8585; }
.console-message { white-space:pre-wrap; overflow-wrap:anywhere; min-width:0; }.console-subject { color:#81bfad; }.console-empty { color:#8e96a5; font-size:12px; padding:10px 0; }.console-cursor { display:block; width:7px; height:13px; margin-top:8px; background:#93c8b4; animation:terminal-blink 1s step-end infinite; }
@keyframes terminal-blink { 50%{opacity:0} }
@media(max-width:520px) { .console-chrome { gap:8px; }.console-title { font-size:11px; }.console-elapsed { font-size:10px; }.console-line { grid-template-columns:55px 31px minmax(0,1fr); gap:5px; font-size:11px; }.console-output { padding:9px 10px 20px; }.task-console { height:62dvh; }.console-lights { gap:4px; }.console-lights i { width:8px; height:8px; } }
@media(prefers-reduced-motion:reduce) { .console-cursor { animation:none; } }
</style>
