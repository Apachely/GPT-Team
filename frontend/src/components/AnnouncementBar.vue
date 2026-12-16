<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowLeft, ArrowRight, Refresh } from '@element-plus/icons-vue'
import { useSession } from '../core/session'
import { request, type Row } from '../core/api'
import { activeNotices, noticePreferences, noticeVersion, recordNoticeRead, shouldPopup } from '../core/announcementPresentation.mjs'
import AnnouncementContent from './AnnouncementContent.vue'

const session = useSession()
const route = useRoute()
const router = useRouter()
const items = ref<Row[]>([])
const clock = ref(Date.now())
const notices = computed<Row[]>(() => activeNotices(items.value, clock.value))
const selectedId = ref<number>()
const current = computed(() => notices.value.find(item => item.id === selectedId.value))
const index = computed(() => notices.value.findIndex(item => item.id === selectedId.value))
const preferences = ref(noticePreferences({}, ''))
const unread = computed(() => notices.value.filter(item => preferences.value.seen[item.id] !== noticeVersion(item)).length)
const open = ref(false)
const muteToday = ref(false)
const loading = ref(false)
const loaded = ref(false)
const error = ref('')
const storageKey = computed(() => `console:notices:v2:${session.principal?.principal_id}`)
let controller: AbortController | undefined
let timer: ReturnType<typeof setInterval> | undefined
let poll: ReturnType<typeof setInterval> | undefined

function readPreferences(visit: string) {
  let stored = null
  try { stored = JSON.parse(localStorage.getItem(storageKey.value) || 'null') } catch {}
  preferences.value = noticePreferences(stored || preferences.value, visit)
}
function save() {
  try { localStorage.setItem(storageKey.value, JSON.stringify(preferences.value)) } catch {}
}
function markCurrent() {
  if (current.value) recordNoticeRead(preferences.value, current.value, muteToday.value)
  muteToday.value = false
  save()
}
function close() {
  markCurrent()
  // Closing the queue does not mark unseen items read or immediately open another modal.
  for (const item of notices.value) preferences.value.snoozed[item.id] = noticeVersion(item)
  preferences.value.snoozed = Object.fromEntries(Object.entries(preferences.value.snoozed).slice(-200))
  save()
  open.value = false
}
function move(delta: number) {
  const next = notices.value[index.value + delta]
  if (!next) return
  markCurrent()
  selectedId.value = next.id
}
function readNext() {
  if (index.value < notices.value.length - 1) move(1)
  else close()
}
function maybePopup() {
  if (!loaded.value || open.value || document.hidden || session.principal?.must_change_password) return
  const item = notices.value.find(notice => shouldPopup(notice, preferences.value, clock.value))
  const blocking = [...document.querySelectorAll('.el-dialog, .el-drawer, dialog[open]')]
    .some(element => element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden')
  if (item && !blocking) { selectedId.value = item.id; muteToday.value = false; open.value = true }
}
async function load() {
  if (loading.value || document.hidden) return
  const currentController = new AbortController()
  controller = currentController
  loading.value = true
  try {
    const result = await request('/agent/announcements', { signal: currentController.signal })
    if (currentController.signal.aborted) return
    readPreferences(String(result.popup_session || 'browser-session'))
    items.value = Array.isArray(result.announcements) ? result.announcements : []
    clock.value = Date.now()
    loaded.value = true
    error.value = ''
    if (open.value && !current.value) { selectedId.value = notices.value[0]?.id; muteToday.value = false }
    maybePopup()
  } catch (cause: any) {
    if (!currentController.signal.aborted) error.value = cause.message || '公告加载失败'
  } finally { if (!currentController.signal.aborted) loading.value = false }
}
async function show() {
  selectedId.value = notices.value.find(item => preferences.value.seen[item.id] !== noticeVersion(item))?.id || notices.value[0]?.id
  muteToday.value = false
  open.value = true
  await load()
}
function visibility() { if (!document.hidden) void load() }
function syncStorage(event: StorageEvent) {
  if (event.key === storageKey.value && preferences.value.session) readPreferences(preferences.value.session)
}
watch(() => route.query.modal, value => {
  if (value !== 'announcements') return
  void show()
  void router.replace({ query: { ...route.query, modal: undefined } })
}, { immediate: true })
watch(() => current.value && noticeVersion(current.value), () => { muteToday.value = false })
onMounted(() => {
  void load()
  timer = setInterval(() => {
    clock.value = Date.now()
    if (open.value && !current.value) selectedId.value = notices.value[0]?.id
    maybePopup()
  }, 1000)
  poll = setInterval(load, 60000)
  document.addEventListener('visibilitychange', visibility)
  window.addEventListener('console:refresh', load)
  window.addEventListener('storage', syncStorage)
})
onBeforeUnmount(() => {
  controller?.abort()
  clearInterval(timer)
  clearInterval(poll)
  document.removeEventListener('visibilitychange', visibility)
  window.removeEventListener('console:refresh', load)
  window.removeEventListener('storage', syncStorage)
})
</script>

<template>
  <div class="header-announcements">
    <el-tooltip :content="unread ? `公告 · ${unread} 条未读` : '公告'">
      <el-badge :is-dot="unread > 0" :hidden="unread === 0">
        <el-button text aria-label="公告" aria-haspopup="dialog" @click="show"><span class="announcement-speaker" aria-hidden="true" /></el-button>
      </el-badge>
    </el-tooltip>
    <el-dialog :model-value="open" :title="current?.title || '平台公告'" class="announcement-modal" align-center append-to-body destroy-on-close :close-on-click-modal="false" @update:model-value="!$event && close()">
      <template #header><span class="sr-only">{{ current?.title || '平台公告' }}</span></template>
      <el-alert v-if="error" :title="error" type="error" :closable="false"><el-button link :icon="Refresh" :loading="loading" @click="load">重新加载</el-button></el-alert>
      <AnnouncementContent v-if="current" :key="current.id" :notice="current" />
      <el-empty v-else :description="loading ? '正在读取公告' : '暂无公告'" :image-size="72" />
      <template #footer>
        <div class="announcement-footer">
          <el-checkbox v-if="current" v-model="muteToday">今日不再提示本条</el-checkbox>
          <div v-if="current" class="announcement-pagination">
            <el-tooltip content="上一条"><el-button :icon="ArrowLeft" aria-label="上一条公告" :disabled="index <= 0" @click="move(-1)" /></el-tooltip>
            <span aria-live="polite">{{ index + 1 }} / {{ notices.length }}</span>
            <el-tooltip content="下一条"><el-button :icon="ArrowRight" aria-label="下一条公告" :disabled="index >= notices.length - 1" @click="move(1)" /></el-tooltip>
          </div>
          <el-button type="primary" @click="current ? readNext() : close()">{{ current && index < notices.length - 1 ? '已读，下一条' : '我知道了' }}</el-button>
        </div>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.header-announcements { display: flex; align-items: center; flex: 0 0 34px; }
.header-announcements .el-button { width: 34px; height: 34px; padding: 0; }
.announcement-speaker { width: 17px; height: 17px; background: currentColor; mask: url('../assets/megaphone.svg') center / contain no-repeat; }
.header-announcements :deep(.el-badge__content.is-dot) { right: 9px; top: 5px; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.announcement-footer { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.announcement-footer > .el-button { margin-left: auto; }
.announcement-pagination { display: flex; align-items: center; gap: 8px; margin-left: auto; }
.announcement-pagination span { min-width: 35px; font-size: 12px; color: var(--el-text-color-secondary); text-align: center; }
.announcement-pagination .el-button { width: 28px; height: 28px; padding: 0; }
.announcement-footer .el-checkbox { margin-right: 0; }
@media (max-width: 520px) { .announcement-footer > .el-checkbox { width: 100%; } .announcement-pagination { margin-left: 0; } }
</style>
