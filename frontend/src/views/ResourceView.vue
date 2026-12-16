<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Search, Refresh, MoreFilled, Back } from '@element-plus/icons-vue'
import { businessDetail, detailQuery, safeReturnTo, withoutDetail } from '../core/businessNavigation.mjs'
import { request, pageData, type Row } from '../core/api'
import { money, queryString } from '../core/format.mjs'
import { useListing } from '../core/listing'
import type { Action, Resource } from '../core/resources'
import type { FormSpec } from '../core/forms'
import DataTable from '../components/DataTable.vue'
import ProductCatalog from '../components/ProductCatalog.vue'
import FormDialog from '../components/FormDialog.vue'
import ResultDrawer from '../components/ResultDrawer.vue'
import BusinessDrawer from '../components/BusinessDrawer.vue'
import TablePanel from '../components/TablePanel.vue'
import WarrantyDrawer from '../components/WarrantyDrawer.vue'
const props = defineProps<{ resource: Resource }>()
const route = useRoute()
const router = useRouter()
const filters = reactive<Row>({})
const selected = ref<Row[]>([])
const form = ref<FormSpec | null>(null)
const result = ref<Row | null>(null)
const detail = ref<{ type: string; id: number } | null>(null)
const warrantyCode = ref<string | null>(null)
const orderDetailType = computed(() => props.resource.url === '/admin/agent-orders' ? 'order' : props.resource.url === '/agent/orders' ? 'agent-order' : null)
const isAgentOrders = computed(() => orderDetailType.value === 'agent-order')
const orderScope = computed(() => String(route.query.scope || 'own'))
const returnTo = computed(() => safeReturnTo(route.query.returnTo))
watch(() => [props.resource.url, route.query] as const, () => {
  detail.value = businessDetail(props.resource.url, route.query)
}, { immediate: true })
function openDetail(type: string, id: number) {
  if (Number.isSafeInteger(id) && id > 0) void router.push({ query: detailQuery(route.query, type, id) })
}
function openOrder(id: number) {
  if (orderDetailType.value) openDetail(orderDetailType.value, id)
}
function closeDetail() {
  detail.value = null
  if (route.query.order || route.query.detail) void router.replace({ query: withoutDetail(route.query) })
}
const busy = ref(false)
const resizable = computed(() => !props.resource.serverPaging || ['/admin/codes', '/admin/records', '/admin/agents', '/admin/agents/applications', '/admin/wallet-ledger', '/admin/wallet-adjustments', '/admin/agent-orders'].includes(props.resource.url))
const requestedSize = computed(() => resizable.value && [20,25,50,100].includes(Number(route.query.size)) ? Number(route.query.size) : props.resource.size || 25)
const { data, error, loading, load, query } = useListing(async (q, signal) => {
  const values: Row = { page: q.page || 1, per_page: requestedSize.value }
  if (props.resource.searchKey !== false) values[props.resource.searchKey || 'q'] = q.q || undefined
  props.resource.filters?.forEach(f => { values[f.key] = q[f.key] || undefined })
  if (isAgentOrders.value) Object.assign(values, { scope: q.scope || 'own', start_date: q.start_date || undefined, end_date: q.end_date || undefined })
  const params = props.resource.query ? props.resource.query(values) : values
  if (props.resource.pageData) return pageData(props.resource.url, params, signal)
  const qs = queryString(params)
  return request(`${props.resource.url}${qs ? '?' + qs : ''}`, { signal })
})
watch(() => route.query, () => {
  filters.q = route.query.q || ''
  props.resource.filters?.forEach(field => { filters[field.key] = route.query[field.key] || '' })
  if (isAgentOrders.value) { filters.start_date = route.query.start_date || ''; filters.end_date = route.query.end_date || '' }
  selected.value = []
}, { immediate: true })
const allRows = computed<Row[]>(() => {
  const items = props.resource.rows ? props.resource.rows(data.value) : data.value.items || []
  if (props.resource.serverPaging) return items
  const q = String(route.query.q || '').toLowerCase()
  return items.filter((row: Row) => (!q || (props.resource.searchFields || props.resource.columns.map(c => c.key)).some(key => String(row[key] ?? '').toLowerCase().includes(q))) &&
    (props.resource.filters || []).every(f => !route.query[f.key] || String(row[f.key] ?? '') === String(route.query[f.key])))
})
const page = computed(() => props.resource.serverPaging ? data.value.pagination?.current_page || data.value.page || Number(route.query.page || 1) : Math.min(Number(route.query.page || 1), Math.max(1, Math.ceil(allRows.value.length / requestedSize.value))))
const total = computed(() => props.resource.serverPaging ? data.value.pagination?.total ?? data.value.total ?? allRows.value.length : allRows.value.length)
const size = computed(() => data.value.pagination?.per_page || requestedSize.value)
const rows = computed(() => props.resource.serverPaging ? allRows.value : allRows.value.slice((page.value - 1) * size.value, page.value * size.value))
const columns = computed(() => isAgentOrders.value && orderScope.value === 'own' ? props.resource.columns.filter(column => column.key !== 'owner_name') : props.resource.columns)
function shown(actions: Action[] | undefined, row: Row = {}) { return (actions || []).filter(action => !action.show || action.show(row, data.value)) }
function submitFilters() {
  if (isAgentOrders.value && filters.start_date && filters.end_date && filters.start_date > filters.end_date) {
    ElMessage.warning('结束日期不能早于开始日期'); return
  }
  query({ ...filters, page: 1 })
}
function completed(value: Row = {}) {
  if (value.codes || value.code || value.api_key || value.lines || value.results || value.counts || value.guide) result.value = value
  selected.value = []
  void load()
}
async function act(action: Action, row: Row = {}) {
  if (busy.value) return
  busy.value = true
  try {
    if (action.warranty) { warrantyCode.value = row.code; return }
    if (action.detail) {
      const id = action.detailId ? action.detailId(row) : row.id
      openDetail(action.detail, id)
      return
    }
    if (action.form) { form.value = await action.form(row, data.value); return }
    if (action.confirm) await ElMessageBox.confirm(action.confirm, action.label, { type: 'warning', confirmButtonText: '确定', cancelButtonText: '取消' })
    if (action.run) {
      const value = await action.run(row, { ...data.value, selection: selected.value })
      if (value) { completed(value); ElMessage.success(value.message || '操作完成') }
    }
  } catch (e: any) { if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '操作失败') }
  finally { busy.value = false }
}
</script>
<template>
  <div class="resource-view">
    <div v-if="returnTo" class="toolbar"><el-button :icon="Back" @click="router.push(returnTo)">返回来源页面</el-button></div>
    <div v-if="resource.url === '/admin/codes' && data.list_stats" class="order-stat-strip" aria-label="卡密统计">
      <div><span>筛选卡密</span><strong>{{ data.list_stats.total }}</strong></div>
      <div><span>已使用</span><strong>{{ data.list_stats.used }}</strong><small>含到期，不含已退款</small></div>
      <div><span>已退款</span><strong class="danger-text">{{ data.list_stats.refunded }}</strong></div>
      <div><span>未使用</span><strong>{{ data.list_stats.unused }}</strong><small>尚未失效</small></div>
      <div><span>未使用已失效</span><strong>{{ data.list_stats.invalid }}</strong></div>
    </div>
    <div v-if="resource.url === '/admin/agents' && data.account_stats" class="order-stat-strip" aria-label="客户统计">
      <div><span>正常客户</span><strong>{{ data.account_stats.active }}</strong></div>
      <div><span>有效分销</span><strong>{{ data.account_stats.distributors }}</strong></div>
      <div><span>已停用</span><strong>{{ data.account_stats.disabled }}</strong></div>
      <div><span>已注销</span><strong>{{ data.account_stats.deleted }}</strong></div>
      <div><span>全部客户未使用积分</span><strong>{{ money(data.account_stats.available_balance_minor) }}</strong><small>全站可用余额，不含冻结</small></div>
    </div>
    <template v-if="isAgentOrders">
      <el-tabs v-if="data.can_view_customer_orders === true" class="order-scope-tabs" :model-value="orderScope" @update:model-value="query({ scope: String($event), page: 1, order: undefined })">
        <el-tab-pane label="我的订单" name="own" /><el-tab-pane label="客户订单" name="customers" /><el-tab-pane label="全部订单" name="all" />
      </el-tabs>
      <div v-if="data.order_stats" class="order-stat-strip" aria-label="订单统计">
        <div><span>今日净额</span><strong>{{ money(data.order_stats.today_net_minor) }}</strong><small>{{ data.order_stats.today_order_count }} 笔已支付订单</small></div>
        <div><span>筛选订单</span><strong>{{ data.order_stats.order_count }}</strong><small>{{ data.order_stats.paid_order_count }} 笔已支付</small></div>
        <div><span>净额</span><strong>{{ money(data.order_stats.net_minor) }}</strong><small>成交 {{ money(data.order_stats.sales_minor) }}</small></div>
        <div><span>退款</span><strong>{{ money(data.order_stats.refund_minor) }}</strong><small>{{ data.order_stats.refunded_order_count }} 笔发生退款</small></div>
        <div v-if="data.can_view_customer_orders === true && orderScope !== 'own'"><span>客户订单收益</span><strong>{{ money(data.order_stats.commission_net_minor) }}</strong><small>已扣除退款冲回</small></div>
      </div>
    </template>
    <TablePanel :loading="loading" :catalog="resource.url === '/agent/products'" @refresh="load()">
      <template v-if="resource.searchKey !== false || !resource.serverPaging || resource.filters?.length" #search>
      <form class="filter-bar" @submit.prevent="submitFilters">
        <div v-if="resource.searchKey !== false || !resource.serverPaging" class="filter-field filter-keyword"><span>关键词</span><el-input v-model="filters.q" :prefix-icon="Search" :placeholder="resource.searchPlaceholder || '请输入关键词'" aria-label="搜索" clearable class="search-input" /></div>
        <template v-for="field in resource.filters" :key="field.key">
          <div class="filter-field"><span>{{ field.label }}</span>
          <el-select v-if="field.type === 'select'" v-model="filters[field.key]" :aria-label="field.label" class="filter-select" clearable :placeholder="`全部${field.label}`"><el-option label="全部" value="" /><el-option v-for="opt in field.options" :key="String(opt.value)" :label="opt.label" :value="opt.value" /></el-select>
          <el-input v-else v-model="filters[field.key]" :placeholder="field.label" :aria-label="field.label" class="filter-select" clearable />
          </div>
        </template>
        <template v-if="isAgentOrders">
          <div class="filter-field"><span>开始日期</span><el-input v-model="filters.start_date" type="date" aria-label="开始日期" :max="filters.end_date || undefined" /></div>
          <div class="filter-field"><span>结束日期</span><el-input v-model="filters.end_date" type="date" aria-label="结束日期" :min="filters.start_date || undefined" /></div>
        </template>
        <div class="filter-actions">
          <el-button native-type="submit" type="primary" :icon="Search">查询</el-button>
          <el-button :icon="Refresh" @click="Object.keys(filters).forEach(k => filters[k] = ''); query({ ...filters, page: 1 })">重置</el-button>
        </div>
      </form>
      </template>
      <template v-if="(resource.actionPlacement !== 'summary' && shown(resource.actions).length) || $slots.commands" #commands>
        <slot name="commands" />
        <el-button v-for="action in shown(resource.actions)" :key="action.label" :icon="action.icon" :type="action.danger ? 'danger' : 'primary'" :disabled="busy" @click="act(action)">{{ action.label }}</el-button>
      </template>
      <template #actions>
        <slot name="summary" :data="data" />
        <template v-if="resource.actionPlacement === 'summary'">
          <el-button v-for="action in shown(resource.actions)" :key="action.label" :icon="action.icon" :type="action.danger ? 'danger' : 'primary'" :disabled="busy" :loading="busy" @click="act(action)">{{ action.label }}</el-button>
        </template>
        <el-dropdown v-if="selected.length && resource.batch?.length" @command="(index: number) => act(resource.batch![Number(index)]!, { selection: selected })"><el-button>批量操作 ({{ selected.length }})</el-button><template #dropdown><el-dropdown-menu><el-dropdown-item v-for="(action, index) in resource.batch" :key="index" :command="index">{{ action.label }}</el-dropdown-item></el-dropdown-menu></template></el-dropdown>
      </template>
      <el-alert v-if="resource.url === '/agent/invites' && data.can_create === false" :title="data.create_invite_reason || '当前不能创建邀请码'" type="info" show-icon :closable="false" />
      <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
      <ProductCatalog v-if="resource.url === '/agent/products'" :rows="rows" :purchase-url="data.purchase_url" :loading="loading" :busy="busy" :total="total" :page="page" :size="size" @page="query({ page: $event })" @purchase="row => { const action = shown(resource.rowActions, row)[0]; if (action) act(action, row) }" />
      <DataTable v-else :rows="rows" :columns="columns" :row-key="resource.rowKey || 'id'" :loading="loading" :selectable="!!resource.batch?.length" :total="total" :page="page" :size="size" :resizable="resizable" :operations-width="resource.operationsWidth || (resource.rowActions?.length && resource.rowActions.length > 2 ? 210 : 160)" @page="query({ page: $event })" @size="query({ size: $event, page: 1 })" @selection="selected = $event">
        <template v-if="orderDetailType" #cell-order_no="{ row }"><el-button link type="primary" class="mono" @click="openOrder(row.id)">{{ row.order_no }}</el-button></template>
        <template v-if="resource.key === 'products'" #cell-sales_quantity="{ row }"><el-tooltip content="累计成交件数，包含已退款订单；不含未支付及已取消订单"><span class="table-money">{{ row.sales_quantity ?? '-' }}</span></el-tooltip></template>
        <template v-if="resource.rowActions?.length" #actions="{ row }">
          <el-button v-for="action in shown(resource.rowActions, row).slice(0,2)" :key="action.label" :icon="action.icon" link :type="action.danger ? 'danger' : 'primary'" :disabled="busy" @click="act(action, row)">{{ action.label }}</el-button>
          <el-dropdown v-if="shown(resource.rowActions, row).length > 2" @command="(index: number) => act(shown(resource.rowActions, row)[Number(index)]!, row)"><el-button text :icon="MoreFilled" aria-label="更多操作" /><template #dropdown><el-dropdown-menu><el-dropdown-item v-for="(action, index) in shown(resource.rowActions, row).slice(2)" :key="index" :command="index + 2" :disabled="busy">{{ action.label }}</el-dropdown-item></el-dropdown-menu></template></el-dropdown>
        </template>
      </DataTable>
    </TablePanel>
    <FormDialog :spec="form" @close="form = null" @saved="completed" />
    <ResultDrawer :result="result" @close="result = null" />
    <BusinessDrawer :detail="detail" @close="closeDetail" @changed="load()" @warranty="warrantyCode=$event" @related="openDetail($event.type, $event.id)" />
    <WarrantyDrawer :code="warrantyCode" @close="warrantyCode = null" @changed="load()" />
  </div>
</template>
<style scoped>
.order-scope-tabs { margin-bottom: 6px; }
.order-stat-strip { display: flex; flex-wrap: wrap; gap: 20px 0; padding: 6px 0 24px; }
.order-stat-strip > div { display: grid; gap: 6px; flex: 1 1 170px; min-width: 0; padding: 0 24px; border-left: 1px solid var(--el-border-color-light); }
.order-stat-strip > div:first-child { padding-left: 0; border-left: 0; }
.order-stat-strip span, .order-stat-strip small { font-size: 12px; color: var(--el-text-color-secondary); }
.order-stat-strip strong { font-size: 24px; line-height: 1.3; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.order-stat-strip > div { align-content: start; }
.order-stat-strip .danger-text { color: var(--el-color-danger); }
@media (max-width: 799px) { .order-stat-strip { gap: 18px 12px; } .order-stat-strip > div { flex-basis: calc(50% - 12px); padding: 0; border-left: 0; } .order-stat-strip strong { font-size: 21px; } }
</style>
