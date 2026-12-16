<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Refresh, RefreshLeft, InfoFilled, ArrowRight } from '@element-plus/icons-vue'
import { request, type Row } from '../core/api'
import { money, stateLabel, stateTone, time } from '../core/format.mjs'
import { commerceBreakdown, commercePeriodQuery, commerceRangeLabel } from '../core/agentCommerceDisplay.mjs'

type DateRange = [string, string]
const router = useRouter()
const period = ref('7d')
const customRange = ref<DateRange | null>(null)
const salesStatus = ref('')
const stats = ref<Row | null>(null)
const sales = ref<Row[]>([])
const salesTotal = ref(0)
const salesPage = ref(1)
const pageSize = 20
const loading = ref(false)
const salesLoading = ref(false)
const error = ref('')
const salesError = ref('')
const appliedQuery = ref('')
const selectedPoint = ref('')
let summaryController: AbortController | undefined
let salesController: AbortController | undefined
let generation = 0

const rangeLabel = computed(() => commerceRangeLabel(stats.value?.period))
const trend = computed<Row[]>(() => stats.value?.trend || [])
const peak = computed(() => Math.max(1, ...trend.value.map(row => Number(row.sales_amount_minor || 0))))
const selected = computed(() => trend.value.find(row => row.time === selectedPoint.value))
const breakdown = computed(() => commerceBreakdown(stats.value))
const metric = (key: string) => stats.value == null ? '—' : money(stats.value[key], false)
const axes = computed(() => [peak.value, peak.value / 2, 0].map(value => money(value, false)))
function showLabel(index: number) {
  return index === 0 || index === trend.value.length - 1 || index % Math.max(1, Math.ceil(trend.value.length / 7)) === 0
}
function salesQuery(base: string, page: number) {
  const params = new URLSearchParams(base)
  params.set('page', String(page))
  params.set('page_size', String(pageSize))
  if (salesStatus.value) params.set('status', salesStatus.value)
  return params
}
async function loadAll() {
  const query = commercePeriodQuery(period.value, customRange.value)
  if (!query) return
  const revision = ++generation
  summaryController?.abort()
  salesController?.abort()
  const controller = new AbortController()
  summaryController = controller
  loading.value = true
  salesLoading.value = false
  error.value = ''
  salesError.value = ''
  stats.value = null
  sales.value = []
  salesTotal.value = 0
  appliedQuery.value = ''
  try {
    const [summary, result] = await Promise.all([
      request(`/agent/commerce/stats?${query}`, { signal: controller.signal }),
      request(`/agent/commerce/sales?${salesQuery(query.toString(), 1)}`, { signal: controller.signal }),
    ])
    if (controller.signal.aborted || revision !== generation) return
    stats.value = summary
    sales.value = result.items || []
    salesTotal.value = Number(result.total || 0)
    salesPage.value = 1
    appliedQuery.value = query.toString()
    selectedPoint.value = ''
  } catch (cause: any) {
    if (!controller.signal.aborted) error.value = cause.message || '经营数据加载失败'
  } finally { if (revision === generation) loading.value = false }
}
async function loadSales(page = 1) {
  if (!appliedQuery.value || loading.value) return
  salesController?.abort()
  const controller = new AbortController()
  salesController = controller
  const revision = generation
  salesLoading.value = true
  salesError.value = ''
  sales.value = []
  try {
    const result = await request(`/agent/commerce/sales?${salesQuery(appliedQuery.value, page)}`, { signal: controller.signal })
    if (controller.signal.aborted || revision !== generation) return
    sales.value = result.items || []
    salesTotal.value = Number(result.total || 0)
    salesPage.value = page
  } catch (cause: any) {
    if (!controller.signal.aborted) salesError.value = cause.message || '销售明细加载失败'
  } finally { if (salesController === controller) salesLoading.value = false }
}
function changePeriod() {
  // Invalidate in-flight requests even while a custom range is still incomplete.
  generation++
  summaryController?.abort()
  salesController?.abort()
  loading.value = false
  salesLoading.value = false
  if (period.value !== 'custom' || customRange.value) void loadAll()
  else { stats.value = null; sales.value = []; salesTotal.value = 0; appliedQuery.value = ''; error.value = ''; salesError.value = '' }
}
function reset() { period.value = '7d'; customRange.value = null; salesStatus.value = ''; void loadAll() }
function openOrder(row: Row) { void router.push({ path: '/orders', query: { order: row.order_id, returnTo: '/commerce' } }) }
onMounted(() => { void loadAll(); window.addEventListener('console:refresh', loadAll) })
onBeforeUnmount(() => {
  generation++
  summaryController?.abort()
  salesController?.abort()
  window.removeEventListener('console:refresh', loadAll)
})
</script>

<template>
  <section class="business-page agent-commerce-page">
    <header class="commerce-toolbar">
      <div class="commerce-period">
        <el-radio-group v-model="period" aria-label="统计区间" size="small" @change="changePeriod">
          <el-radio-button value="today">今日</el-radio-button>
          <el-radio-button value="yesterday">昨日</el-radio-button>
          <el-radio-button value="7d">近 7 天</el-radio-button>
          <el-radio-button value="month">本月</el-radio-button>
          <el-radio-button value="custom">自定义</el-radio-button>
        </el-radio-group>
        <el-date-picker v-if="period === 'custom'" v-model="customRange" type="daterange" popper-class="commerce-date-range" value-format="YYYY-MM-DD" range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期" :clearable="false" @change="loadAll" />
      </div>
      <div class="commerce-tools">
        <span class="commerce-timezone">北京时间</span>
        <el-tooltip content="刷新数据"><el-button :icon="Refresh" :loading="loading" aria-label="刷新经营数据" @click="loadAll" /></el-tooltip>
        <el-tooltip content="重置筛选"><el-button :icon="RefreshLeft" aria-label="重置经营筛选" @click="reset" /></el-tooltip>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <div v-if="rangeLabel" class="commerce-range">{{ rangeLabel }}</div>
    <section class="commerce-metrics" aria-label="经营汇总" v-loading="loading">
      <div class="commerce-metric"><span>成交净额 <el-tooltip content="当前账户订单扣除退款后的净积分，不等同于钱包余额或个人利润。"><el-icon><InfoFilled /></el-icon></el-tooltip></span><strong>{{ metric('sales_amount_minor') }}<small>积分</small></strong><p>成交 {{ metric('gross_amount_minor') }} · 退款 {{ metric('refund_amount_minor') }}</p></div>
      <div class="commerce-metric"><span>平台结算</span><strong>{{ metric('platform_sales_amount_minor') }}<small>积分</small></strong><p>订单中的平台结算部分</p></div>
      <div class="commerce-metric commerce-metric--green"><span>分销差价 <el-tooltip content="当前订单价格链中的差价净额，已扣平台手续费；实际入账以收益明细为准。"><el-icon><InfoFilled /></el-icon></el-tooltip></span><strong>{{ metric('agent_markup_amount_minor') }}<small>积分</small></strong><el-button link type="primary" @click="router.push('/funds?tab=benefits')">收益明细 <el-icon><ArrowRight /></el-icon></el-button></div>
      <div class="commerce-metric"><span>成交订单</span><strong>{{ stats?.order_count ?? '—' }}<small>笔</small></strong><p>{{ stats?.refunded_order_count ?? '—' }} 笔发生退款</p></div>
    </section>
    <section class="commerce-analysis" v-loading="loading">
      <div class="commerce-trend">
        <div class="commerce-section-head"><h2>成交趋势</h2><span>净积分</span></div>
        <div v-if="trend.length && stats?.order_count" class="commerce-chart" role="group" aria-label="成交净额趋势">
          <div class="chart-axis" aria-hidden="true"><span v-for="(label, index) in axes" :key="index">{{ label }}</span></div>
          <div class="chart-scroll"><div class="chart-columns" :style="{ minWidth: `${Math.max(240, trend.length * 20)}px` }">
            <div v-for="(point, index) in trend" :key="point.time" class="chart-column">
              <el-tooltip :content="`${time(point.time)} · ${money(point.sales_amount_minor)} · ${point.order_count} 笔`">
                <button class="chart-bar" :class="{ 'is-selected': selectedPoint === point.time }" :style="{ height: `${point.sales_amount_minor ? Math.max(2, Number(point.sales_amount_minor) / peak * 100) : 0}%` }" :aria-label="`${time(point.time)}，${money(point.sales_amount_minor)}，${point.order_count} 笔`" @focus="selectedPoint = point.time" @click="selectedPoint = point.time" />
              </el-tooltip>
              <span class="chart-date">{{ showLabel(index) ? point.label : '' }}</span>
            </div>
          </div></div>
        </div>
        <el-empty v-else :description="error ? '趋势暂不可用' : loading ? '正在读取' : '该区间暂无成交'" :image-size="56" />
        <div class="chart-selection">{{ selected ? `${time(selected.time)} · ${money(selected.sales_amount_minor)} · ${selected.order_count} 笔` : ' ' }}</div>
      </div>
      <div class="commerce-composition">
        <div class="commerce-section-head"><h2>金额构成</h2><el-tooltip content="成交净额 = 平台结算 + 分销差价 + 平台手续费。退款按原订单时间计入统计。"><el-icon><InfoFilled /></el-icon></el-tooltip></div>
        <div class="composition-track" aria-hidden="true"><i v-for="part in breakdown" :key="part.key" :class="part.tone" :style="{ width: `${part.percent}%` }" /></div>
        <dl><div v-for="part in breakdown" :key="part.key"><dt><i :class="part.tone" />{{ part.label }}</dt><dd>{{ stats ? money(part.amount) : '—' }}</dd></div></dl>
      </div>
    </section>
    <section class="commerce-detail">
      <div class="commerce-section-head">
        <h2>销售明细 <small>{{ salesTotal }} 笔</small></h2>
        <el-select v-model="salesStatus" clearable placeholder="全部状态" aria-label="销售状态" size="small" :disabled="loading || !appliedQuery" @change="loadSales(1)">
          <el-option label="已支付" value="paid" /><el-option label="已退款" value="refunded" /><el-option label="部分退款" value="partially_refunded" />
        </el-select>
      </div>
      <el-alert v-if="salesError" :title="salesError" type="error" :closable="false"><el-button link @click="loadSales(salesPage)">重试</el-button></el-alert>
      <el-table :data="sales" v-loading="salesLoading || loading" size="small" :empty-text="error || salesError ? '数据暂不可用，请重试' : '该区间暂无销售记录'">
        <el-table-column prop="time" label="下单时间" min-width="170"><template #default="{ row }">{{ time(row.time) }}</template></el-table-column>
        <el-table-column prop="order_id" label="订单号" min-width="155"><template #default="{ row }"><el-button link type="primary" class="mono" @click="openOrder(row)">AG-{{ String(row.order_id).padStart(8, '0') }}</el-button></template></el-table-column>
        <el-table-column prop="product" label="商品" min-width="210" show-overflow-tooltip />
        <el-table-column prop="amount_minor" label="净积分" min-width="130" align="right"><template #default="{ row }">{{ money(row.amount_minor) }}</template></el-table-column>
        <el-table-column prop="status" label="状态" width="110"><template #default="{ row }"><el-tag size="small" effect="light" :type="stateTone(row.status)">{{ stateLabel(row.status) }}</el-tag></template></el-table-column>
      </el-table>
      <div class="commerce-pagination"><span>共 {{ salesTotal }} 条</span><el-pagination background layout="prev, pager, next" :pager-count="5" :current-page="salesPage" :page-size="pageSize" :total="salesTotal" :disabled="loading || salesLoading" @current-change="loadSales" /></div>
    </section>
  </section>
</template>

<style scoped>
.agent-commerce-page { min-width: 0; letter-spacing: 0; }
.commerce-toolbar, .commerce-period, .commerce-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.commerce-toolbar { justify-content: space-between; margin: 0 0 10px; }
.commerce-period { min-width: 0; }
.commerce-period .el-date-editor { width: 260px; max-width: 100%; }
.commerce-tools { margin-left: auto; }
.commerce-tools .el-button { margin: 0; width: 30px; height: 30px; padding: 0; }
.commerce-timezone, .commerce-range { color: var(--el-text-color-secondary); font-size: 12px; }
.commerce-range { margin: 8px 0 18px; }
.commerce-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); padding: 22px 0; background: var(--el-bg-color); border-block: 1px solid var(--el-border-color-lighter); }
.commerce-metric { min-width: 0; padding: 0 22px; border-left: 1px solid var(--el-border-color-lighter); }
.commerce-metric:first-child { border-left: 0; }
.commerce-metric > span { display: flex; align-items: center; gap: 7px; color: var(--el-text-color-regular); font-size: 13px; }
.commerce-metric .el-icon { color: var(--el-text-color-secondary); font-size: 13px; }
.commerce-metric strong { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px; margin: 12px 0 8px; font-size: 27px; line-height: 1.25; font-weight: 650; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.commerce-metric strong small { font-size: 12px; color: var(--el-text-color-secondary); font-weight: 400; }
.commerce-metric--green strong { color: #16816d; }
.commerce-metric p { margin: 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.commerce-metric > .el-button { font-size: 12px; min-height: 19px; padding: 0; }
.commerce-analysis { display: grid; grid-template-columns: minmax(0, 1.65fr) minmax(240px, 1fr); background: var(--el-bg-color); padding: 24px 22px 14px; gap: 28px; border-bottom: 1px solid var(--el-border-color-lighter); }
.commerce-trend, .commerce-composition { min-width: 0; }
.commerce-section-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin-bottom: 18px; }
.commerce-section-head h2 { font-size: 15px; font-weight: 600; margin: 0; }
.commerce-section-head span, .commerce-section-head small { font-size: 12px; font-weight: 400; color: var(--el-text-color-secondary); }
.commerce-section-head small { margin-left: 6px; }
.commerce-chart { display: flex; gap: 14px; height: 174px; }
.chart-axis { display: flex; flex: none; flex-direction: column; justify-content: space-between; padding-bottom: 26px; font-size: 10px; color: var(--el-text-color-secondary); font-variant-numeric: tabular-nums; }
.chart-scroll { flex: 1; min-width: 0; overflow-x: auto; overflow-y: hidden; padding: 2px 4px 26px; }
.chart-columns { height: 100%; display: flex; gap: 5px; border-bottom: 1px solid var(--el-border-color); background: repeating-linear-gradient(to top, transparent 0 calc(50% - 1px), var(--el-border-color-lighter) calc(50% - 1px) 50%); }
.chart-column { position: relative; flex: 1; min-width: 15px; display: flex; align-items: flex-end; justify-content: center; }
.chart-bar { width: min(70%, 26px); min-height: 2px; padding: 0; border: 0; border-radius: 3px 3px 0 0; background: #6c9fe9; cursor: pointer; }
.chart-bar:hover, .chart-bar.is-selected, .chart-bar:focus-visible { background: #2563eb; outline: 2px solid var(--el-color-primary-light-7); }
.chart-date { position: absolute; top: calc(100% + 8px); font-size: 10px; white-space: nowrap; color: var(--el-text-color-secondary); }
.chart-selection { min-height: 24px; margin-top: 6px; color: var(--el-text-color-secondary); font-size: 11px; }
.commerce-trend .el-empty { padding: 0; height: 174px; }
.commerce-composition { padding-left: 26px; border-left: 1px solid var(--el-border-color-lighter); }
.composition-track { display: flex; height: 10px; background: var(--el-fill-color); overflow: hidden; margin: 28px 0 24px; }
.platform { background: #397cda; }
.markup { background: #16816d; }
.fee { background: #bc8b2e; }
.commerce-composition dl { margin: 0; display: grid; gap: 20px; font-size: 12px; }
.commerce-composition dl > div { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }
.commerce-composition dt { display: flex; align-items: center; gap: 8px; color: var(--el-text-color-regular); }
.commerce-composition dt i { width: 8px; height: 8px; flex: none; }
.commerce-composition dd { margin: 0; font-variant-numeric: tabular-nums; }
.commerce-detail { background: var(--el-bg-color); margin-top: 16px; padding: 20px 20px 0; border-block: 1px solid var(--el-border-color-lighter); }
.commerce-detail .el-select { width: 140px; }
.commerce-pagination { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; min-height: 62px; color: var(--el-text-color-secondary); font-size: 12px; }
.mono { font-family: Consolas, "Courier New", monospace; }
:global(html.dark) .commerce-metric--green strong { color: #67cbb7; }
@media (max-width: 1100px) {
  .commerce-metric { padding-inline: 14px; }
  .commerce-metric strong { font-size: 23px; }
}
@media (max-width: 700px) {
  :global(.commerce-date-range .el-date-range-picker) { width: min(360px, calc(100vw - 24px)); }
  :global(.commerce-date-range .el-picker-panel__body) { min-width: 0; max-height: calc(100dvh - 180px); overflow: auto; }
  :global(.commerce-date-range .el-date-range-picker__content) { display: block; width: 100%; padding: 12px; }
  :global(.commerce-date-range .el-date-range-picker__content.is-left) { border-right: 0; border-bottom: 1px solid var(--el-border-color-lighter); }
  .commerce-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 24px 0; }
  .commerce-metric:nth-child(3) { border-left: 0; }
  .commerce-analysis { grid-template-columns: minmax(0, 1fr); padding: 20px 14px 14px; gap: 18px; }
  .commerce-composition { border-left: 0; padding: 18px 0 10px; border-top: 1px solid var(--el-border-color-lighter); }
  .commerce-composition dl { gap: 14px; }
  .composition-track { margin: 12px 0 18px; }
  .commerce-detail { padding: 16px 12px 0; }
  .commerce-period { width: 100%; }
  .commerce-period .el-radio-group { max-width: 100%; }
  .commerce-period :deep(.el-radio-button__inner) { padding-inline: 10px; }
}
</style>
