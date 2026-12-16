<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { CopyDocument, Download } from '@element-plus/icons-vue'
import type { Row } from '../core/api'
import DataTable from './DataTable.vue'
import { col } from '../core/resources'
const props = defineProps<{ result: Row | null; title?: string }>()
const emit = defineEmits<{ close: [] }>()
const router = useRouter()
const page = ref(1)
watch(() => props.result, () => { page.value = 1 })
function openCard(id: number) { emit('close'); void router.push({ path: '/catalog', query: { tab: 'codes', detail: String(id) } }) }
const content = computed(() => {
  if (!props.result) return ''
  const result = props.result
  const codes = result.codes || (result.code ? [result.code] : result.api_key ? [result.api_key] : null)
  if (codes) return codes.map((code: any) => typeof code === 'string' ? code : code.code).join('\n')
  if (result.lines) return result.lines.join('\n')
  return JSON.stringify(result, null, 2)
})
async function copy() { try { await navigator.clipboard.writeText(content.value); ElMessage.success('已复制') } catch { ElMessage.error('复制失败，请在文本框中选择内容') } }
function save() {
  const url = URL.createObjectURL(new Blob([content.value], { type: 'text/plain;charset=utf-8' }))
  const a = document.createElement('a'); a.href = url; a.download = 'result.txt'; a.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
</script>
<template>
  <el-dialog :model-value="!!result" :title="title || (result?.order_id ? '采购结果' : '操作结果')" :width="result?.created_cards?.length ? '760px' : '560px'" class="operation-result-dialog" align-center :close-on-click-modal="false" @close="emit('close')" destroy-on-close>
    <el-alert v-if="result?.message" :title="result.message" :type="result.success === false ? 'error' : 'info'" :closable="false" />
    <div class="toolbar"><span class="spacer" /><el-button :icon="CopyDocument" @click="copy">复制</el-button><el-button :icon="Download" @click="save">下载</el-button></div>
    <DataTable v-if="result?.created_cards?.length" :rows="result.created_cards.slice((page - 1) * 25, page * 25)" :total="result.created_cards.length" :page="page" :size="25" :columns="[col('id','卡密 ID'),col('code','兑换码','code',300)]" @page="page=$event">
      <template #actions="{ row }"><el-button link type="primary" @click="openCard(row.id)">卡密详情</el-button></template>
    </DataTable>
    <el-input v-else :model-value="content" type="textarea" :autosize="{ minRows: 3, maxRows: 12 }" readonly aria-label="操作结果内容" class="result-output" />
    <template #footer><el-button type="primary" @click="emit('close')">完成</el-button></template>
  </el-dialog>
</template>
<style scoped>
.operation-result-dialog .toolbar { padding: 12px 0; min-height: 0; }
.operation-result-dialog .result-output :deep(textarea) { line-height: 1.7; resize: none; font-family: ui-monospace, monospace; }
.operation-result-dialog :deep(.el-dialog__body) { min-height: 0; overflow-y: auto; }
</style>
