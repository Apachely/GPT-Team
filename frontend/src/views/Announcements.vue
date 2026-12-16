<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Search, Refresh, Edit, Top, Bottom, Delete, View, Upload, Download } from '@element-plus/icons-vue'
import { request, post, type Row } from '../core/api'
import { announcementResource } from '../core/announcementResources'
import { announcementTargetSummary } from '../core/announcementTargeting.mjs'
import { time } from '../core/format.mjs'
import type { FormSpec } from '../core/forms'
import TablePanel from '../components/TablePanel.vue'
import DataTable from '../components/DataTable.vue'
import FormDialog from '../components/FormDialog.vue'
import AnnouncementContent from '../components/AnnouncementContent.vue'
import { announcementTemplates, noticeTemplate } from '../core/announcementPresentation.mjs'

const items = ref<Row[]>([])
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const keyword = ref('')
const filter = ref('')
const page = ref(1)
const form = ref<FormSpec | null>(null)
const preview = ref<Row | null>(null)
const resource = announcementResource('/admin/announcements')
const audiences: Record<string, string> = { user: '兑换页', agent: '会员工作台', all: '兑换页与会员工作台' }
const modes: Record<string, string> = { scroll: '逐条轮播', modal: '弹窗', both: '轮播与弹窗' }
let controller: AbortController | undefined
function status(row: Row) {
  if (row.owner_agent_id) return '历史分销公告'
  if (!row.enabled) return '未发布'
  const now = Date.now()
  if (row.ends_at && Date.parse(row.ends_at) <= now) return '已结束'
  if (row.starts_at && Date.parse(row.starts_at) > now) return '待定时发布'
  return '已发布'
}
const filtered = computed(() => items.value.filter(row =>
  (!filter.value || (filter.value === 'pinned' ? row.is_pinned : status(row) === filter.value)) &&
  `${row.title} ${row.markdown}`.toLowerCase().includes(keyword.value.trim().toLowerCase())))
const rows = computed(() => filtered.value.slice((page.value - 1) * 25, page.value * 25))
const columns = [
  { key: 'title', label: '公告内容', minWidth: 320 },
  { key: 'status', label: '发布状态', minWidth: 125 },
  { key: 'audience', label: '展示范围', minWidth: 205 },
]
async function load() {
  controller?.abort()
  const current = new AbortController()
  controller = current
  loading.value = true
  try {
    const result = await request('/admin/announcements', { signal: current.signal })
    if (current.signal.aborted) return
    items.value = result.announcements || []
    page.value = Math.min(page.value, Math.max(1, Math.ceil(filtered.value.length / 25)))
    error.value = ''
  } catch (e: any) { if (!current.signal.aborted) error.value = e.message }
  finally { if (!current.signal.aborted) loading.value = false }
}
async function edit(row?: Row) {
  if (busy.value) return
  busy.value = true
  try { form.value = await (row ? resource.rowActions![0]!.form!(row, {}) : resource.actions![0]!.form!({}, {})) }
  catch (e: any) { ElMessage.error(e.message) }
  finally { busy.value = false }
}
async function mutate(row: Row, action: 'enabled' | 'pin' | 'delete') {
  if (busy.value) return
  busy.value = true
  try {
    if (action === 'delete' || (action === 'enabled' && !row.enabled)) {
      await ElMessageBox.confirm(action === 'delete' ? `删除公告“${row.title}”？` : `发布公告“${row.title}”？`,
        action === 'delete' ? '删除公告' : '发布公告', { type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消' })
    }
    await post(`/admin/announcements/${row.id}${action === 'delete' ? '' : '/' + action}`,
      action === 'enabled' ? { enabled: !row.enabled } : action === 'pin' ? { pinned: !row.is_pinned } : {},
      action === 'delete' ? { method: 'DELETE' } : {})
    ElMessage.success(action === 'delete' ? '公告已删除' : action === 'pin' ? (row.is_pinned ? '已取消置顶' : '公告已置顶') : row.enabled ? '公告已下架' : '公告已发布')
    await load()
  } catch (e: any) { if (!['cancel', 'close'].includes(e)) ElMessage.error(e.message || '操作失败') }
  finally { busy.value = false }
}
function showPreview(row: Row) { preview.value = row }
onMounted(() => { void load(); window.addEventListener('console:refresh', load) })
onBeforeUnmount(() => { controller?.abort(); window.removeEventListener('console:refresh', load) })
</script>

<template>
  <section class="business-page announcements-page">
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <TablePanel :loading="loading" @refresh="load">
      <template #search>
        <form class="filter-bar" @submit.prevent="page = 1">
          <el-input v-model="keyword" :prefix-icon="Search" placeholder="搜索标题或正文" aria-label="搜索标题或正文" clearable @input="page = 1" />
          <el-select v-model="filter" aria-label="公告状态" placeholder="全部公告" clearable @change="page = 1">
            <el-option v-for="value in ['已发布', '未发布', '待定时发布', '已结束', '历史分销公告']" :key="value" :label="value" :value="value" />
            <el-option label="已置顶" value="pinned" />
          </el-select>
          <el-button :icon="Refresh" @click="keyword = ''; filter = ''; page = 1">重置</el-button>
        </form>
      </template>
      <template #commands><el-button type="primary" :icon="Plus" :disabled="busy" @click="edit()">新增公告</el-button></template>
      <DataTable :rows="rows" :columns="columns" :loading="loading" :total="filtered.length" :page="page" :operations-width="315" @page="page = $event">
        <template #cell-title="{ row }">
          <button type="button" class="notice-title" @click="showPreview(row)">
            <el-tag v-if="row.is_pinned" size="small" type="warning">置顶</el-tag><strong>{{ row.title }}</strong><el-icon><View /></el-icon>
          </button>
          <p class="notice-excerpt">{{ row.markdown || '暂无正文' }}</p>
          <small class="notice-meta">{{ row.starts_at ? time(row.starts_at) + ' 起' : '发布后立即展示' }} · {{ row.ends_at ? time(row.ends_at) + ' 结束' : '长期有效' }}</small>
        </template>
        <template #cell-status="{ row }"><el-tag :type="status(row) === '已发布' ? 'success' : status(row) === '待定时发布' ? 'warning' : 'info'">{{ status(row) }}</el-tag><small class="notice-meta">{{ announcementTemplates[noticeTemplate(row.template)] }} · {{ modes[row.display_mode || 'scroll'] }}</small></template>
        <template #cell-audience="{ row }"><span>{{ audiences[row.audience] }}</span><small class="notice-meta">{{ announcementTargetSummary(row) }}</small></template>
        <template #actions="{ row }">
          <el-button link type="primary" :icon="Edit" :disabled="busy || !!row.owner_agent_id" @click="edit(row)">编辑</el-button>
          <el-button link :type="row.enabled ? 'warning' : 'success'" :icon="row.enabled ? Download : Upload" :disabled="busy || !!row.owner_agent_id" @click="mutate(row, 'enabled')">{{ row.enabled ? '下架' : '发布' }}</el-button>
          <el-button link type="primary" :icon="row.is_pinned ? Bottom : Top" :disabled="busy || !!row.owner_agent_id" @click="mutate(row, 'pin')">{{ row.is_pinned ? '取消置顶' : '置顶' }}</el-button>
          <el-tooltip content="删除公告"><el-button link type="danger" :icon="Delete" aria-label="删除公告" :disabled="busy" @click="mutate(row, 'delete')" /></el-tooltip>
        </template>
      </DataTable>
    </TablePanel>
    <FormDialog :spec="form" @close="form = null" @saved="load">
      <template #extra="{ model }">
        <details v-if="form" class="announcement-draft-preview"><summary>预览公告</summary><AnnouncementContent :notice="{ ...model, id: 'draft' }" /></details>
      </template>
    </FormDialog>
    <el-dialog :model-value="!!preview" :title="preview?.title || '公告预览'" align-center append-to-body destroy-on-close class="announcement-modal" @update:model-value="!$event && (preview = null)">
      <template #header><span class="preview-title">公告预览</span></template>
      <AnnouncementContent v-if="preview" :notice="preview" />
      <template #footer><el-button @click="preview = null">关闭</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.filter-bar .el-input { width: 280px; }
.filter-bar .el-select { width: 160px; }
.notice-title { display: flex; align-items: center; gap: 8px; padding: 0; border: 0; background: transparent; color: var(--el-text-color-primary); font: inherit; text-align: left; cursor: pointer; max-width: 100%; }
.notice-title strong { overflow-wrap: anywhere; white-space: normal; }
.notice-title .el-icon { flex-shrink: 0; color: var(--el-color-primary); }
.notice-title:hover { color: var(--el-color-primary); }
.notice-excerpt { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; white-space: normal; overflow-wrap: anywhere; margin: 6px 0 0; color: var(--el-text-color-secondary); line-height: 1.6; }
.notice-meta { display: block; color: var(--el-text-color-secondary); font-size: 12px; margin-top: 6px; white-space: normal; }
.preview-title { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
.announcement-draft-preview { margin-top: 16px; border-top: 1px solid var(--el-border-color-light); }
.announcement-draft-preview summary { padding: 14px 0; color: var(--el-color-primary); cursor: pointer; }
@media (max-width: 600px) { .filter-bar .el-input, .filter-bar .el-select { width: 100%; } }
</style>
