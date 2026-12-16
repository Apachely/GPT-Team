<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Refresh, ShoppingCart } from '@element-plus/icons-vue'
import { request, type Row } from '../core/api'
import { money } from '../core/format.mjs'
import { salesBarGeometry, salesChartScale, salesPreset } from '../core/salesChart.mjs'

type DateRange = [string, string]
const router = useRouter()
const range = ref<DateRange>(salesPreset(30) as DateRange)
const data = ref<Row>({ summary: {}, trend: [], products: [], agents: [] })
const loading = ref(false)
const error = ref('')
const selectedDate = ref('')
const selectedMetric = ref('net_amount')
const showDailyTable = ref(false)
const chartScroller = ref<HTMLDivElement>()
let loadController: AbortController | undefined

const chartMetrics = [
  { key: 'net_amount', label: '订单净销售' },
  { key: 'ledger_net_amount', label: '钱包净变化' },
  { key: 'online_recharge_amount', label: '在线充值' },
  { key: 'cdk_recharge_amount', label: 'CDK 入账' },
]

const summary = computed(() => data.value.summary || {})
const trend = computed<Row[]>(() => data.value.trend || [])
const products = computed<Row[]>(() => data.value.products || [])
const agents = computed<Row[]>(() => data.value.agents || [])
const ledgerBreakdown = computed<Row[]>(() => data.value.ledger_breakdown || [])
const chartMetricLabel = computed(() => chartMetrics.find(metric => metric.key === selectedMetric.value)?.label || '')
const scale = computed(() => salesChartScale(trend.value.map(row => row[selectedMetric.value])))
const selectedDay = computed(() => trend.value.find(row => row.date === selectedDate.value) || trend.value.at(-1))
const chartWidth = computed(() => `${Math.max(280, trend.value.length * 28)}px`)
const activePreset = computed(() => [1, 7, 30, 90].find(days => salesPreset(days).join() === range.value?.join()))
const periodLabel = computed(() => {
  const period = data.value.period
  return period ? `${period.start_date} 至 ${period.end_date}` : `${range.value[0]} 至 ${range.value[1]}`
})

async function load() {
  if (!range.value?.[0] || !range.value?.[1]) return
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  loading.value = true
  error.value = ''
  try {
    const result = await request(`/admin/sales-stats?start_date=${encodeURIComponent(range.value[0])}&end_date=${encodeURIComponent(range.value[1])}`, { signal: controller.signal })
    if (controller.signal.aborted) return
    data.value = result
    selectedDate.value = ''
    await nextTick()
    if (chartScroller.value) chartScroller.value.scrollLeft = chartScroller.value.scrollWidth
  } catch (cause: any) {
    if (controller.signal.aborted) return
    error.value = cause.message || '销售统计加载失败'
  } finally {
    if (loadController === controller) loading.value = false
  }
}

function preset(days: number) {
  range.value = salesPreset(days) as DateRange
  void load()
}

function barStyle(row: Row) {
  const geometry = salesBarGeometry(row[selectedMetric.value], scale.value)
  return { top: `${geometry.top}%`, height: `${geometry.height}%` }
}

function selectDay(row: Row) { selectedDate.value = row.date }

function dateLabel(index: number) {
  const stride = Math.max(1, Math.ceil(trend.value.length / 12))
  return index === 0 || index === trend.value.length - 1 || index % stride === 0
}

function openOrders() {
  void router.push({ path: '/transactions', query: { tab: 'orders' } })
}

onMounted(load)
onBeforeUnmount(() => loadController?.abort())
</script>

<template>
  <div class="sales-stats-page">
    <header class="page-header sales-stats-header">
      <div>
        <div class="sales-eyebrow">经营与资金</div>
        <h1>销售统计</h1>
        <p class="sales-period">{{ periodLabel }} <span>北京时间</span></p>
      </div>
      <div class="sales-toolbar">
        <el-date-picker v-model="range" type="daterange" value-format="YYYY-MM-DD" range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期" :clearable="false" @change="load" />
        <el-button-group>
          <el-button v-for="days in [1, 7, 30, 90]" :key="days" :type="activePreset === days ? 'primary' : 'default'" :aria-pressed="activePreset === days" @click="preset(days)">{{ days === 1 ? '今日' : `近 ${days} 天` }}</el-button>
        </el-button-group>
        <el-button :icon="Refresh" :loading="loading" @click="load">刷新</el-button>
        <el-button type="primary" plain :icon="ShoppingCart" @click="openOrders">查看订单</el-button>
      </div>
    </header>

    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" class="sales-error" />
    <div v-loading="loading" class="sales-content">
      <div class="sales-section-title"><h2>经营总览</h2><span>已支付与已退款订单 · 已按请求指纹去重</span></div>
      <section class="sales-metrics sales-overview">
        <article class="sales-metric sales-metric-featured"><span>净销售额</span><strong>{{ money(summary.net_amount) }}</strong><small>销售额减去退款</small></article>
        <article class="sales-metric"><span>销售额</span><strong>{{ money(summary.gross_amount) }}</strong><small>{{ summary.order_count || 0 }} 笔去重订单</small></article>
        <article class="sales-metric"><span>平台结算额</span><strong>{{ money(summary.platform_sales_amount) }}</strong><small>商品标准结算部分</small></article>
        <article class="sales-metric"><span>退款积分</span><strong class="error-text">{{ money(summary.refunded_amount) }}</strong><small>{{ summary.refunded_order_count || 0 }} 笔发生退款</small></article>
      </section>
      <section class="sales-context-strip" aria-label="销售补充指标">
        <div class="sales-markup"><span>分销加价</span><strong>{{ money(summary.agent_markup_amount) }}</strong><small>价格链本层差价</small></div>
        <div><span>平均客单价</span><strong>{{ money(summary.order_count ? Math.round(Number(summary.gross_amount || 0) / Number(summary.order_count)) : 0) }}</strong><small>按去重订单计算</small></div>
        <div><span>重复订单</span><strong>{{ summary.duplicate_order_count || 0 }} <em>笔</em></strong><small>已从汇总和排行剔除</small></div>
      </section>

      <section class="sales-panel sales-trend-panel">
        <div class="sales-panel-heading"><div><h2>每日经营趋势</h2><p>悬停、点击或键盘选中日期，即可查看当天积分</p></div><div class="sales-chart-switch" aria-label="趋势指标"><button v-for="metric in chartMetrics" :key="metric.key" type="button" :aria-pressed="selectedMetric === metric.key" :class="{ active: selectedMetric === metric.key }" @click="selectedMetric = metric.key">{{ metric.label }}</button></div></div>
        <div v-if="trend.length" class="sales-chart" role="group" :aria-label="`每日${chartMetricLabel}柱状图，积分单位`">
          <div class="sales-chart-axis" aria-hidden="true"><span v-for="tick in scale.ticks" :key="tick.value" :style="{ top: `${tick.position}%` }">{{ money(tick.value) }}</span></div>
          <div ref="chartScroller" class="sales-chart-scroll">
            <div class="sales-chart-plot" :style="{ minWidth: chartWidth }">
              <div class="sales-chart-grid" aria-hidden="true"><i v-for="tick in scale.ticks" :key="tick.value" :class="{ 'is-zero': tick.value === 0 }" :style="{ top: `${tick.position}%` }" /></div>
              <div v-for="(row, index) in trend" :key="row.date" class="sales-chart-column">
                <el-tooltip placement="top" effect="light" :show-after="0" :hide-after="0">
                  <template #content><div class="sales-chart-tooltip"><strong>{{ row.date }}</strong><span>{{ row.order_count || 0 }} 笔去重订单</span><dl><div><dt>订单净销售</dt><dd>{{ money(row.net_amount) }}</dd></div><div><dt>钱包净变化</dt><dd>{{ money(row.ledger_net_amount) }}</dd></div><div><dt>在线充值</dt><dd>{{ money(row.online_recharge_amount) }}</dd></div><div><dt>CDK 入账</dt><dd>{{ money(row.cdk_recharge_amount) }}</dd></div><div v-if="row.other_recharge_amount"><dt>其他充值</dt><dd>{{ money(row.other_recharge_amount) }}</dd></div><div><dt>管理员调入</dt><dd>{{ money(row.admin_adjust_in_amount) }}</dd></div><div><dt>管理员调出</dt><dd>{{ money(row.admin_adjust_out_amount) }}</dd></div></dl></div></template>
                  <button type="button" class="sales-chart-hit" :class="{ 'is-selected': selectedDay?.date === row.date }" :aria-label="`${row.date}，${chartMetricLabel}${money(row[selectedMetric])}，${row.order_count || 0}笔订单`" :aria-pressed="selectedDay?.date === row.date" @mouseenter="selectDay(row)" @focus="selectDay(row)" @click="selectDay(row)">
                    <span v-if="Number(row[selectedMetric]) !== 0" class="sales-chart-bar" :class="{ 'is-negative': Number(row[selectedMetric]) < 0 }" :style="barStyle(row)" />
                    <span v-else class="sales-chart-zero" :style="{ top: `${scale.zero}%` }" />
                  </button>
                </el-tooltip>
                <span class="sales-chart-date" :class="{ 'is-active': selectedDay?.date === row.date }">{{ dateLabel(index) ? row.date.slice(5) : '' }}</span>
              </div>
            </div>
          </div>
        </div>
        <el-empty v-else description="该区间暂无销售数据" :image-size="72" />
        <div v-if="selectedDay" class="sales-day-detail" aria-live="polite" aria-atomic="true">
          <div class="sales-day-date"><span>当日明细</span><strong>{{ selectedDay.date }}</strong><small>{{ selectedDay.order_count || 0 }} 笔去重订单</small></div>
          <div><span>订单净销售</span><strong>{{ money(selectedDay.net_amount) }}</strong><small>销售 {{ money(selectedDay.gross_amount) }} / 退款 {{ money(selectedDay.refunded_amount) }}</small></div>
          <div><span>钱包净变化</span><strong :class="{ 'error-text': Number(selectedDay.ledger_net_amount) < 0 }">{{ money(selectedDay.ledger_net_amount) }}</strong></div>
          <div><span>在线充值</span><strong>{{ money(selectedDay.online_recharge_amount) }}</strong></div>
          <div><span>CDK 入账</span><strong>{{ money(selectedDay.cdk_recharge_amount) }}</strong></div>
          <div v-if="selectedDay.other_recharge_amount"><span>其他充值</span><strong>{{ money(selectedDay.other_recharge_amount) }}</strong></div>
          <div><span>管理员调入 / 调出</span><strong class="sales-day-adjust">{{ money(selectedDay.admin_adjust_in_amount) }} <em>/</em> {{ money(selectedDay.admin_adjust_out_amount) }}</strong></div>
        </div>
        <div class="sales-chart-caption"><span>订单按创建日期统计；钱包按流水发生日期统计，空白日期计为 0。</span><button v-if="trend.length" type="button" :aria-expanded="showDailyTable" aria-controls="sales-daily-table" @click="showDailyTable = !showDailyTable">{{ showDailyTable ? '收起每日数据' : '查看每日数据' }}</button></div>
        <el-table v-if="trend.length && showDailyTable" id="sales-daily-table" :data="trend" size="small" class="sales-daily-ledger-table">
          <el-table-column prop="date" label="日期" width="110" />
          <el-table-column prop="net_amount" label="订单净销售" align="right" sortable><template #default="{ row }">{{ money(row.net_amount) }}</template></el-table-column>
          <el-table-column prop="ledger_net_amount" label="钱包净变化" align="right" sortable><template #default="{ row }">{{ money(row.ledger_net_amount) }}</template></el-table-column>
          <el-table-column prop="online_recharge_amount" label="在线充值" align="right" sortable><template #default="{ row }">{{ money(row.online_recharge_amount) }}</template></el-table-column>
          <el-table-column prop="cdk_recharge_amount" label="CDK 入账" align="right" sortable><template #default="{ row }">{{ money(row.cdk_recharge_amount) }}</template></el-table-column>
          <el-table-column v-if="summary.other_recharge_count" prop="other_recharge_amount" label="其他充值" align="right" sortable><template #default="{ row }">{{ money(row.other_recharge_amount) }}</template></el-table-column>
          <el-table-column prop="admin_adjust_in_amount" label="管理员调入" align="right" sortable><template #default="{ row }">{{ money(row.admin_adjust_in_amount) }}</template></el-table-column>
          <el-table-column prop="admin_adjust_out_amount" label="管理员调出" align="right" sortable><template #default="{ row }">{{ money(row.admin_adjust_out_amount) }}</template></el-table-column>
        </el-table>
      </section>

      <div class="sales-section-title"><h2>钱包与充值</h2><span>统计区间内的资金流水</span></div>
      <section class="sales-metrics sales-ledger-metrics">
        <article class="sales-metric"><span>钱包净变化</span><strong>{{ money(summary.ledger_net_amount) }}</strong><small>流入 {{ money(summary.ledger_inflow_amount) }} · 流出 {{ money(summary.ledger_outflow_amount) }}</small></article>
        <article class="sales-metric"><span>在线充值入账</span><strong>{{ money(summary.online_recharge_amount) }}</strong><small>{{ summary.online_recharge_count || 0 }} 笔成功入账</small></article>
        <article class="sales-metric"><span>CDK 兑换充值额</span><strong>{{ money(summary.cdk_recharge_amount) }}</strong><small>{{ summary.cdk_redeemed_count || 0 }} 张成功兑换</small></article>
        <article v-if="summary.other_recharge_count" class="sales-metric"><span>其他充值入账</span><strong>{{ money(summary.other_recharge_amount) }}</strong><small>{{ summary.other_recharge_count }} 笔来源未分类</small></article>
        <article class="sales-metric"><span>管理员调账净额</span><strong class="accent-text">{{ money(summary.admin_adjust_net_amount) }}</strong><small>调入 {{ money(summary.admin_adjust_in_amount) }} · 调出 {{ money(summary.admin_adjust_out_amount) }}</small></article>
        <article class="sales-metric"><span>CDK 手续费参考</span><strong>{{ money(summary.cdk_fee_amount) }}</strong><small>按 CDK 兑换额 × 0.18% 估算</small></article>
      </section>

      <div class="sales-section-title"><h2>预约履约</h2><span>预约订单单独跟踪，积分已包含在对应销售口径中</span></div>
      <section class="sales-metrics sales-reservation-metrics">
        <article class="sales-metric"><span>预约收款</span><strong>{{ money(summary.reservation_gross_amount) }}</strong><small>{{ summary.reservation_order_count || 0 }} 笔预约订单</small></article>
        <article class="sales-metric"><span>预约待发货</span><strong class="warning-text">{{ money(summary.reservation_pending_gross_amount) }}</strong><small>{{ summary.reservation_pending_order_count || 0 }} 笔排队中</small></article>
        <article class="sales-metric"><span>已履约预约</span><strong class="success-text">{{ money(summary.reservation_fulfilled_gross_amount) }}</strong><small>{{ summary.reservation_fulfilled_order_count || 0 }} 笔已发货</small></article>
        <article class="sales-metric"><span>预约退款</span><strong class="error-text">{{ money(summary.reservation_refunded_amount) }}</strong><small>含已取消预约退款</small></article>
      </section>

      <div class="sales-panels-grid">
        <section class="sales-panel">
          <div class="sales-panel-heading"><div><h2>商品销售排行</h2><p>按订单明细积分统计，退款在上方汇总</p></div></div>
          <el-table v-if="products.length" :data="products" size="small">
            <el-table-column type="index" label="#" width="54" />
            <el-table-column prop="product_name" label="商品" min-width="170" show-overflow-tooltip sortable />
            <el-table-column prop="quantity" label="销量" width="76" align="right" sortable />
            <el-table-column prop="gross_amount" label="销售额" width="110" align="right" sortable><template #default="{ row }">{{ money(row.gross_amount) }}</template></el-table-column>
          </el-table>
          <el-empty v-else description="暂无商品销售" :image-size="56" />
        </section>
        <section class="sales-panel">
          <div class="sales-panel-heading"><div><h2>客户销售排行</h2><p>按客户归属订单统计，已去重</p></div></div>
          <el-table v-if="agents.length" :data="agents" size="small">
            <el-table-column type="index" label="#" width="54" />
            <el-table-column prop="agent_name" label="客户" min-width="170" sortable><template #default="{ row }"><div>{{ row.agent_name }}</div><small class="muted">{{ row.agent_no || `客户 #${row.agent_id}` }}</small></template></el-table-column>
            <el-table-column prop="order_count" label="订单" width="70" align="right" sortable />
            <el-table-column prop="net_amount" label="净销售额" width="115" align="right" sortable><template #default="{ row }">{{ money(row.net_amount) }}</template></el-table-column>
          </el-table>
          <el-empty v-else description="暂无分销销售" :image-size="56" />
        </section>
      </div>

      <section class="sales-panel sales-ledger-panel">
        <div class="sales-panel-heading"><div><h2>资金流水对账</h2><p>按不可变钱包流水分类；外部结算单积分需单独与本表核对</p></div></div>
        <el-table v-if="ledgerBreakdown.length" :data="ledgerBreakdown" size="small">
          <el-table-column prop="label" label="流水类型" min-width="150" />
          <el-table-column prop="count" label="笔数" width="80" align="right" sortable />
          <el-table-column prop="inflow_amount" label="流入" width="125" align="right" sortable><template #default="{ row }">{{ money(row.inflow_amount) }}</template></el-table-column>
          <el-table-column prop="outflow_amount" label="流出" width="125" align="right" sortable><template #default="{ row }">{{ money(row.outflow_amount) }}</template></el-table-column>
          <el-table-column prop="net_amount" label="净额" width="125" align="right" sortable><template #default="{ row }">{{ money(row.net_amount) }}</template></el-table-column>
        </el-table>
        <el-empty v-else description="该区间暂无资金流水" :image-size="56" />
      </section>
    </div>
  </div>
</template>

<style scoped>
.sales-stats-page { --sales-positive: #237b70; --sales-negative: #bb5d4d; --sales-accent: #9b6d32; min-width: 0; }
.sales-stats-header { align-items: flex-end; gap: 24px; margin-bottom: 26px; }
.sales-stats-header h1 { margin: 4px 0 0; font-size: 28px; letter-spacing: -.6px; }
.sales-eyebrow { color: var(--sales-positive); font-size: 11px; font-weight: 650; letter-spacing: 1.6px; }
.sales-period { display: flex; align-items: center; gap: 10px; margin: 8px 0 0; color: var(--el-text-color-secondary); font-size: 12px; font-variant-numeric: tabular-nums; }
.sales-period span { padding-left: 10px; border-left: 1px solid var(--el-border-color); }
.sales-toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; max-width: 840px; }
.sales-toolbar .el-date-editor { width: 265px; }
.sales-toolbar > .el-button { margin-left: 0; }
.sales-error { margin-bottom: 18px; }
.sales-content { min-height: 260px; }
.sales-section-title { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; margin: 26px 0 12px; }
.sales-section-title:first-child { margin-top: 0; }
.sales-section-title h2 { margin: 0; font-size: 14px; font-weight: 650; }
.sales-section-title > span { color: var(--el-text-color-secondary); font-size: 11px; }
.sales-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 14px; }
.sales-ledger-metrics { grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); }
.sales-metric, .sales-panel { background: var(--el-bg-color); border: 1px solid var(--el-border-color-lighter); border-radius: 12px; }
.sales-metric { display: grid; align-content: start; gap: 9px; padding: 21px 23px; min-width: 0; }
.sales-metric > span { color: var(--el-text-color-regular); font-size: 12px; }
.sales-metric > strong { color: var(--el-text-color-primary); font-size: clamp(23px, 1.65vw, 31px); line-height: 1.3; font-weight: 650; letter-spacing: -.8px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.sales-metric > small { margin-top: 2px; line-height: 1.6; }
.sales-metric-featured { background: #1d4843; border-color: #1d4843; }
.sales-metric-featured > span, .sales-metric-featured > small { color: #b9d4ce; }
.sales-metric-featured > strong { color: #fff; }
.sales-metric strong.warning-text { color: var(--sales-accent); }
.sales-metric strong.accent-text { color: var(--sales-accent); }
.sales-metric strong.error-text, .sales-day-detail strong.error-text { color: var(--sales-negative); }
.sales-metric strong.success-text { color: var(--sales-positive); }
.sales-metric small, .sales-panel-heading p { color: var(--el-text-color-secondary); font-size: 11px; }
.sales-context-strip { display: grid; grid-template-columns: 1.2fr 1fr 1fr; background: var(--el-bg-color); border: 1px solid var(--el-border-color-lighter); border-radius: 10px; margin-bottom: 22px; padding: 15px 0; }
.sales-context-strip > div { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; padding: 0 22px; border-left: 1px solid var(--el-border-color-lighter); }
.sales-context-strip > div:first-child { border-left: 0; }
.sales-context-strip span { color: var(--el-text-color-regular); font-size: 12px; }
.sales-context-strip strong { font-size: 18px; font-weight: 650; font-variant-numeric: tabular-nums; }
.sales-context-strip small { color: var(--el-text-color-secondary); font-size: 11px; }
.sales-context-strip em { font-size: 11px; font-weight: 400; font-style: normal; color: var(--el-text-color-secondary); }
.sales-markup strong { color: var(--sales-accent); }
.sales-panel { padding: 22px 24px; margin-bottom: 18px; min-width: 0; }
.sales-panel-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 20px; margin-bottom: 20px; }
.sales-panel-heading h2 { margin: 0; font-size: 15px; font-weight: 650; }
.sales-panel-heading p { margin: 7px 0 0; line-height: 1.7; }
.sales-chart-switch { display: flex; flex-wrap: wrap; padding: 4px; border: 1px solid var(--el-border-color-lighter); background: var(--el-fill-color-lighter); border-radius: 8px; gap: 3px; }
.sales-chart-switch button { appearance: none; border: 0; border-radius: 5px; background: transparent; color: var(--el-text-color-secondary); font: inherit; font-size: 11px; padding: 7px 11px; cursor: pointer; }
.sales-chart-switch button.active { color: var(--sales-positive); background: var(--el-bg-color); box-shadow: 0 1px 3px #20372d12; font-weight: 650; }
.sales-chart-switch button:focus-visible, .sales-chart-caption button:focus-visible { outline: 2px solid var(--sales-positive); outline-offset: 3px; }
.sales-chart { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 14px; padding-top: 16px; }
.sales-chart-axis { position: relative; height: 220px; min-width: 76px; margin-top: 8px; }
.sales-chart-axis span { position: absolute; right: 0; transform: translateY(-50%); color: var(--el-text-color-secondary); font-size: 10px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.sales-chart-scroll { overflow-x: auto; padding: 8px 2px 2px; scrollbar-width: thin; }
.sales-chart-plot { position: relative; display: flex; align-items: stretch; gap: 4px; height: 258px; }
.sales-chart-grid { position: absolute; top: 0; right: 0; left: 0; height: 220px; pointer-events: none; }
.sales-chart-grid i { position: absolute; left: 0; right: 0; border-top: 1px dashed var(--el-border-color-lighter); }
.sales-chart-grid i.is-zero { border-top: 1px solid var(--el-border-color); }
.sales-chart-column { display: grid; grid-template-rows: 220px 30px; gap: 8px; flex: 1 0 24px; min-width: 24px; text-align: center; }
.sales-chart-hit { position: relative; width: 100%; height: 220px; appearance: none; border: 0; margin: 0; padding: 0; background: transparent; cursor: pointer; border-radius: 4px; }
.sales-chart-hit.is-selected { background: color-mix(in srgb, var(--sales-positive) 5%, transparent); }
.sales-chart-hit:hover { background: color-mix(in srgb, var(--sales-positive) 9%, transparent); }
.sales-chart-hit:focus-visible { outline: 2px solid var(--sales-positive); outline-offset: 1px; }
.sales-chart-bar { position: absolute; left: 50%; width: calc(100% - 8px); max-width: 48px; transform: translateX(-50%); border-radius: 3px 3px 0 0; background: #7daf9f; pointer-events: none; }
.sales-chart-hit.is-selected .sales-chart-bar, .sales-chart-hit:hover .sales-chart-bar { background: var(--sales-positive); }
.sales-chart-bar.is-negative, .sales-chart-hit.is-selected .sales-chart-bar.is-negative, .sales-chart-hit:hover .sales-chart-bar.is-negative { border-radius: 0 0 3px 3px; background: var(--sales-negative); }
.sales-chart-zero { position: absolute; left: 50%; width: 4px; height: 4px; border: 1px solid var(--el-text-color-placeholder); border-radius: 50%; background: var(--el-bg-color); transform: translate(-50%, -50%); }
.sales-chart-date { color: var(--el-text-color-secondary); font-size: 10px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.sales-chart-date.is-active { color: var(--sales-positive); font-weight: 650; }
.sales-chart-tooltip { min-width: 225px; padding: 5px 4px; color: var(--el-text-color-primary); }
.sales-chart-tooltip > strong { display: block; font-size: 13px; }
.sales-chart-tooltip > span { display: block; margin-top: 3px; color: var(--el-text-color-secondary); font-size: 11px; }
.sales-chart-tooltip dl { display: grid; gap: 8px; margin: 12px 0 0; padding-top: 10px; border-top: 1px solid var(--el-border-color-lighter); }
.sales-chart-tooltip dl > div { display: flex; justify-content: space-between; gap: 28px; }
.sales-chart-tooltip dt { color: var(--el-text-color-secondary); font-size: 11px; }
.sales-chart-tooltip dd { margin: 0; font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums; }
.sales-day-detail { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 18px; padding: 20px; border: 1px solid var(--el-border-color-lighter); border-radius: 9px; background: var(--el-fill-color-extra-light); margin-top: 10px; }
.sales-day-detail > div { display: flex; flex-direction: column; gap: 7px; min-width: 0; }
.sales-day-detail span { color: var(--el-text-color-secondary); font-size: 11px; }
.sales-day-detail strong { font-size: 17px; color: var(--el-text-color-primary); font-weight: 650; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.sales-day-detail small { color: var(--el-text-color-secondary); font-size: 10px; line-height: 1.6; }
.sales-day-date { border-right: 1px solid var(--el-border-color-lighter); padding-right: 16px; }
.sales-day-detail .sales-day-adjust { font-size: 14px; line-height: 1.6; }
.sales-day-adjust em { color: var(--el-text-color-placeholder); font-style: normal; font-weight: 400; padding: 0 3px; }
.sales-chart-caption { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; margin-top: 14px; }
.sales-chart-caption > span { color: var(--el-text-color-secondary); font-size: 10px; line-height: 1.7; }
.sales-chart-caption button { appearance: none; background: none; border: 0; padding: 0; color: var(--sales-positive); font: inherit; font-size: 11px; white-space: nowrap; cursor: pointer; }
.sales-daily-ledger-table { margin-top: 18px; }
.sales-panels-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; margin-top: 26px; }
.sales-panels-grid .sales-panel { margin-bottom: 0; }
.sales-ledger-panel { margin-top: 18px; }
@media (max-width: 1250px) {
  .sales-stats-header { align-items: flex-start; flex-direction: column; }
  .sales-toolbar { justify-content: flex-start; max-width: none; }
  .sales-context-strip > div { gap: 8px; }
  .sales-context-strip small { width: 100%; }
  .sales-day-detail { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 900px) {
  .sales-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .sales-panel-heading { flex-wrap: wrap; }
  .sales-metric { padding: 18px; }
  .sales-section-title { flex-wrap: wrap; gap: 5px; }
}
@media (max-width: 700px) {
  .sales-stats-header { margin-bottom: 20px; gap: 16px; }
  .sales-stats-header h1 { font-size: 25px; }
  .sales-toolbar { width: 100%; }
  .sales-toolbar .el-date-editor { width: 100%; flex: 1 0 100%; }
  .sales-context-strip { grid-template-columns: minmax(0, 1fr); gap: 13px; padding: 16px; }
  .sales-context-strip > div { padding: 0; border-left: 0; }
  .sales-context-strip small { width: auto; margin-left: auto; }
  .sales-panel { padding: 18px 14px; }
  .sales-day-detail { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px 12px; padding: 16px; }
  .sales-day-date { border: 0; }
  .sales-day-detail strong { font-size: 15px; }
  .sales-chart { gap: 9px; }
  .sales-chart-axis { min-width: 65px; }
  .sales-chart-caption { align-items: flex-start; }
  .sales-panels-grid { grid-template-columns: minmax(0, 1fr); }
}
@media (prefers-reduced-motion: reduce) { .sales-chart * { transition: none !important; } }
</style>
