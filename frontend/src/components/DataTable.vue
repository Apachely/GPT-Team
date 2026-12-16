<script setup lang="ts">
import { computed, inject, onBeforeUnmount, ref, watch } from 'vue'
import { money, yuan, time, stateLabel, stateTone } from '../core/format.mjs'
import { reconcileSelection, selectionKey } from '../core/tableSelection.mjs'
import type { Row } from '../core/api'
import { adminReadable, readableWidth } from '../core/adminReadability'
export type Column = { key: string; label: string; width?: number; minWidth?: number; sortKey?: string; type?: 'money' | 'yuan' | 'time' | 'status' | 'code' | 'boolean'; format?: (row: Row) => any; statusTone?: (row: Row) => 'success' | 'warning' | 'danger' | 'info' | 'primary'; tooltip?: (row: Row) => string }
const props = withDefaults(defineProps<{ rows: Row[]; columns: Column[]; loading?: boolean; selectable?: boolean; rowKey?: string; total?: number; page?: number; size?: number; resizable?: boolean; operationsWidth?: number; selection?: Row[]; selectionScope?: string; sortKey?: string; sortOrder?: string }>(), { rowKey: 'id', page: 1, size: 25, operationsWidth: 190 })
const emit = defineEmits<{ selection: [rows: Row[]]; page: [page: number]; size: [size: number]; sort: [key: string, order: string] }>()
const density = inject('table-density', ref<'default' | 'small' | 'large'>('default'))
const count = computed(() => props.total ?? props.rows.length)
const wide = ref(window.innerWidth >= 800)
const resize = () => { wide.value = window.innerWidth >= 800 }
window.addEventListener('resize', resize)
onBeforeUnmount(() => window.removeEventListener('resize', resize))
const table = ref<{ getSelectionRows: () => Row[]; toggleRowSelection: (row: Row, selected: boolean) => void; clearSelection: () => void; sort: (key: string, order: string) => void; clearSort: () => void }>()
let syncingSort = false
watch(() => [table.value, props.sortKey, props.sortOrder] as const, () => {
  if (!table.value || props.sortKey === undefined) return
  syncingSort = true
  try {
    const column = props.columns.find(c => c.sortKey === props.sortKey)
    if (column) table.value.sort(column.key, props.sortOrder === 'asc' ? 'ascending' : 'descending')
    else table.value.clearSort()
  } finally { syncingSort = false }
}, { flush: 'post' })
function sortChanged({ prop, order }: { prop: string; order: string | null }) {
  if (!syncingSort) emit('sort', order ? props.columns.find(c => c.key === prop)?.sortKey || '' : '', order === 'ascending' ? 'asc' : order === 'descending' ? 'desc' : '')
}
let syncingSelection = false
function selectionChanged(rows: Row[]) {
  if (!syncingSelection) emit('selection', props.selection === undefined ? rows : reconcileSelection(props.rows, rows, props.rowKey))
}
// Opt-in controlled selection retains IDs but always returns current row objects.
watch(() => [props.rows, props.selection, props.selectionScope, props.page, props.size, props.rowKey] as const, ([rows, selection, scope, page, size, rowKey], previous) => {
  if (!table.value) return
  if (selection === undefined) {
    if (previous[1] !== undefined) {
      syncingSelection = true
      try { table.value.clearSelection() } finally { syncingSelection = false }
    }
    return
  }
  const contextChanged = scope !== previous[2] || page !== previous[3] || size !== previous[4] || rowKey !== previous[5]
  const fresh: Row[] = contextChanged ? [] : reconcileSelection(rows, selection, props.rowKey)
  const current = table.value.getSelectionRows()
  const wantedKeys = new Set(fresh.map(row => selectionKey(row, props.rowKey)))
  const currentKeys = new Set(current.map(row => selectionKey(row, props.rowKey)))
  syncingSelection = true
  try {
    current.filter(row => !wantedKeys.has(selectionKey(row, props.rowKey))).forEach(row => table.value!.toggleRowSelection(row, false))
    fresh.filter(row => !currentKeys.has(selectionKey(row, props.rowKey))).forEach(row => table.value!.toggleRowSelection(row, true))
  } finally { syncingSelection = false }
  if (fresh.length !== selection.length || fresh.some((row, index) => row !== selection[index])) emit('selection', fresh)
}, { flush: 'post' })
function value(row: Row, column: Column) {
  if (column.format) return column.format(row)
  const raw = row[column.key]
  if (column.type === 'money') return money(raw)
  if (column.type === 'yuan') return yuan(raw)
  if (column.type === 'time') return time(raw)
  if (column.type === 'boolean') return raw ? '是' : '否'
  return raw == null || raw === '' ? '-' : raw
}
</script>
<template>
  <div class="data-table">
    <el-table ref="table" :data="rows" :row-key="rowKey" :size="adminReadable ? 'large' : density" v-loading="loading" @selection-change="selectionChanged" @sort-change="sortChanged" border table-layout="fixed" empty-text="暂无数据">
      <el-table-column v-if="selectable" :key="selection !== undefined ? 'controlled' : 'uncontrolled'" type="selection" :width="adminReadable ? 52 : 44" :reserve-selection="selection !== undefined" />
      <el-table-column v-for="col in columns" :key="col.key" :prop="col.key" :label="col.label" :width="readableWidth(col.width)" :min-width="readableWidth(col.minWidth || 130)" :sortable="col.sortKey ? 'custom' : false" :show-overflow-tooltip="!adminReadable">
        <template #default="{ row }">
          <slot :name="`cell-${col.key}`" :row="row" :column="col">
          <el-tooltip v-if="col.type === 'status'" :disabled="!col.tooltip?.(row)" :content="col.tooltip?.(row)" placement="top">
            <el-tag :class="['table-status', `table-status--${row[col.key]}`]" :type="col.statusTone ? col.statusTone(row) : stateTone(row[col.key + '_tone'] || row[col.key])" effect="light" size="small">{{ col.format ? col.format(row) : col.key === 'delivery_mode' ? stateLabel(row[col.key]) : (row[`${col.key}_label`] || stateLabel(row[col.key])) }}</el-tag>
          </el-tooltip>
          <el-tag v-else-if="col.type === 'boolean'" :type="row[col.key] ? 'success' : 'info'" effect="light" size="small">{{ value(row, col) }}</el-tag>
          <el-tag v-else-if="['inventory_ready', 'available_seats'].includes(col.key) && row[col.key] != null" :type="Number(row[col.key]) > 0 ? 'success' : 'danger'" effect="light" size="small">{{ value(row, col) }}</el-tag>
          <span v-else :class="{ 'mono': col.type === 'code' }">{{ value(row, col) }}</span>
          </slot>
        </template>
      </el-table-column>
      <el-table-column v-if="$slots.actions" label="操作" :width="readableWidth(operationsWidth)" :fixed="wide ? 'right' : false">
        <template #default="{ row }"><div class="row-actions"><slot name="actions" :row="row" /></div></template>
      </el-table-column>
    </el-table>
    <div class="table-footer"><span>共 {{ count }} 条</span><el-pagination v-if="total !== undefined" background :small="!wide" :current-page="page" :page-size="size" :page-sizes="[20,25,50,100]" :total="count" :layout="wide ? (resizable ? 'sizes, prev, pager, next, jumper' : 'prev, pager, next, jumper') : 'prev, pager, next'" :pager-count="5" @current-change="emit('page', $event)" @size-change="emit('size', $event)" /></div>
  </div>
</template>
<style scoped>
.table-status { font-weight: 550; }
.table-status--json { --el-tag-bg-color:#f2edff; --el-tag-border-color:#ded3fa; --el-tag-text-color:#7251ae; }
.table-status--premium.el-tag--warning { --el-tag-bg-color:#fff6df; --el-tag-border-color:#dbc086; --el-tag-text-color:#8c5b08; }
.table-status--standard.el-tag--primary { --el-tag-bg-color:#ebf2ff; --el-tag-border-color:#a8c4eb; --el-tag-text-color:#1e569c; }
:global(html.dark) .table-status--premium.el-tag--warning { --el-tag-bg-color:#3c3526; --el-tag-border-color:#80704a; --el-tag-text-color:#f0ce7b; }
:global(html.dark) .table-status--standard.el-tag--primary { --el-tag-bg-color:#243548; --el-tag-border-color:#5c7ea4; --el-tag-text-color:#acd1ff; }
</style>
