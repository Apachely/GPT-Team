<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ArrowRight, Box, Refresh } from '@element-plus/icons-vue'
import { request, type Row } from '../core/api'
import { agentMode, router } from '../router'

defineProps<{ collapsed: boolean }>()
const emit = defineEmits<{ open: [] }>()
const SystemUpdate = defineAsyncComponent(() => import('./SystemUpdate.vue'))
const route = useRoute()
const state = ref<Row>({})
const open = ref(false)
const panel = ref(agentMode ? 'notes' : 'update')
const loading = ref(false)
const failed = ref(false)
let stopped = false
let timer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined
const updateAvailable = computed(() => !failed.value && state.value.status === 'available')
const label = computed(() => {
  if (failed.value) return '版本信息暂不可用'
  return ({
    available: `发现新版 v${state.value.available_version}`, up_to_date: '已是最新版本',
    checking: '正在检查新版', unavailable: '更新状态暂不可用', disabled: '在线更新未配置',
    unchecked: state.value.current_release?.channel === 'test' ? '测试候选版 · 查看说明' : '查看版本说明',
  } as Record<string, string>)[state.value.status] || '读取版本信息'
})
async function load() {
  if (loading.value || stopped) return
  clearTimeout(timer)
  loading.value = true
  controller = new AbortController()
  try {
    state.value = await request('/console-api/release-info', { signal: controller.signal })
    failed.value = false
  } catch { if (!stopped) failed.value = true }
  finally {
    loading.value = false
    if (!stopped && !document.hidden) timer = setTimeout(load, 60000)
  }
}
function visibilityChanged() {
  clearTimeout(timer)
  if (!document.hidden) void load()
}
function show() { emit('open'); open.value = true; void load() }
watch(() => route.query.modal, value => {
  if (!agentMode && value === 'release') {
    panel.value = 'update'
    show()
  }
}, { immediate: true })
function closed() {
  if (route.query.modal === 'release') {
    const { modal: _modal, ...query } = route.query
    void router.replace({ path: route.path, query })
  }
}
onMounted(() => {
  void load()
  document.addEventListener('visibilitychange', visibilityChanged)
  window.addEventListener('console:refresh', load)
})
onBeforeUnmount(() => {
  stopped = true
  clearTimeout(timer)
  controller?.abort()
  document.removeEventListener('visibilitychange', visibilityChanged)
  window.removeEventListener('console:refresh', load)
})
</script>
<template>
  <el-tooltip :disabled="!collapsed" :content="`v${state.current_version || '…'} · ${label}`" placement="right">
    <button class="sidebar-version" :class="{ 'has-update': updateAvailable }" type="button" :aria-label="`版本说明 ${state.current_version || ''}，${label}`" @click="show">
      <span class="version-symbol"><el-icon><Box /></el-icon><i v-if="updateAvailable" /></span>
      <span v-if="!collapsed" class="version-copy"><strong>v{{ state.current_version || '…' }}<small v-if="state.current_release?.channel === 'test'">测试版</small></strong><span>{{ label }}</span></span>
      <el-icon v-if="!collapsed" class="version-arrow"><ArrowRight /></el-icon>
    </button>
  </el-tooltip>
  <el-dialog v-model="open" :title="!agentMode && state.can_update ? '系统更新' : '版本说明'" :width="!agentMode && state.can_update ? '580px' : '540px'" align-center append-to-body destroy-on-close class="version-dialog" :class="{ 'system-update-dialog': panel === 'update' && !agentMode && state.can_update }" @closed="closed">
    <SystemUpdate v-if="open && panel === 'update' && !agentMode && state.can_update" @close="open = false" />
    <template v-else>
    <el-alert v-if="failed" title="版本信息暂不可用，请稍后重试" type="warning" :closable="false" />
    <div class="version-dialog-summary">
      <span class="version-dialog-icon"><el-icon><Box /></el-icon></span>
      <div><strong>v{{ state.current_version || '…' }}</strong><span>{{ state.current_release?.channel === 'test' ? '当前测试候选版本' : '当前运行版本' }}</span></div>
      <el-tooltip content="刷新版本信息"><el-button :icon="Refresh" text :loading="loading" aria-label="刷新版本信息" @click="load" /></el-tooltip>
    </div>
    <div v-if="updateAvailable" class="version-notice" role="status">发现新版 v{{ state.available_version }}<span v-if="agentMode">由管理员统一更新</span></div>
    <h3>{{ state.current_release?.title || '本次更新' }}</h3>
    <ul v-if="state.current_release?.items?.length" class="version-notes"><li v-for="(item, index) in state.current_release.items" :key="index">{{ item }}</li></ul>
    <el-empty v-else description="暂无此版本的更新说明" :image-size="48" />
    </template>
    <template v-if="panel !== 'update' || agentMode || !state.can_update" #footer>
      <el-button @click="open = false">关闭</el-button>
    </template>
  </el-dialog>
</template>
<style scoped>
.sidebar-version { display: flex; align-items: center; gap: 10px; width: 100%; min-height: 70px; padding: 16px 18px; border: 0; border-top: 1px solid var(--el-border-color-light); color: var(--el-text-color-primary); background: var(--console-sidebar-bg); text-align: left; cursor: pointer; }
.sidebar-version:hover { background: var(--console-sidebar-hover); }
.sidebar-version:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: -3px; }
.version-symbol { position: relative; display: grid; place-items: center; width: 32px; height: 32px; flex: 0 0 32px; border-radius: 6px; background: var(--el-fill-color); font-size: 19px; color: var(--el-text-color-secondary); }
.version-symbol i { position: absolute; right: -1px; top: -1px; width: 8px; height: 8px; border-radius: 50%; background: var(--el-color-warning); border: 2px solid var(--console-sidebar-bg); }
.version-copy { min-width: 0; flex: 1; display: grid; gap: 5px; }
.version-copy strong { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; font-size: 12px; }
.version-copy small { color: var(--el-text-color-secondary); font-size: 10px; font-weight: 400; }
.version-copy > span { font-size: 10px; color: var(--el-text-color-secondary); overflow-wrap: anywhere; }
.has-update .version-copy > span { color: var(--el-color-warning-dark-2); }
.version-arrow { font-size: 12px; color: var(--el-text-color-secondary); }
:global(.layout-aside.is-collapsed .sidebar-version) { justify-content: center; padding-inline: 0; }
.version-dialog-summary { display: flex; align-items: center; gap: 14px; padding: 4px 0 20px; border-bottom: 1px solid var(--el-border-color-light); }
.version-dialog-icon { display: grid; place-items: center; width: 44px; height: 44px; border-radius: 8px; background: var(--el-color-primary-light-9); color: var(--el-color-primary); font-size: 24px; }
.version-dialog-summary > div { flex: 1; display: grid; gap: 5px; }
.version-dialog-summary strong { font-size: 22px; color: var(--el-text-color-primary); }
.version-dialog-summary div > span { font-size: 12px; color: var(--el-text-color-secondary); }
.version-notice { display: grid; gap: 5px; margin-top: 16px; padding: 12px; border-left: 3px solid var(--el-color-warning); background: var(--el-color-warning-light-9); color: var(--el-text-color-primary); font-size: 14px; }
.version-notice span { color: var(--el-text-color-secondary); font-size: 12px; }
h3 { margin: 22px 0 14px; font-size: 15px; color: var(--el-text-color-primary); }
.version-notes { padding-left: 20px; margin: 0; display: grid; gap: 12px; line-height: 1.7; font-size: 13px; overflow-wrap: anywhere; }
:global(.version-dialog) { max-width: calc(100vw - 32px); }
:global(.version-dialog .el-dialog__body) { max-height: 65svh; overflow-y: auto; }
:global(.system-update-dialog) { padding: 0; border-radius: 14px; overflow: hidden; }
:global(.system-update-dialog .el-dialog__header) { height: 0; padding: 0; margin: 0; }
:global(.system-update-dialog .el-dialog__title) { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
:global(.system-update-dialog .el-dialog__headerbtn) { top: 19px; right: 16px; width: 32px; height: 32px; z-index: 1; }
:global(.system-update-dialog .el-dialog__body) { max-height: none; overflow: hidden; }
</style>
