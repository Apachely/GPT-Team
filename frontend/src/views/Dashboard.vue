<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, provide, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight, Box, Check, Close, FullScreen, Refresh, RefreshRight, Tickets, Timer, VideoPause, VideoPlay, Warning } from '@element-plus/icons-vue'
import { request, type Row } from '../core/api'
import { money, stateLabel, stateTone, time } from '../core/format.mjs'
import { channelName, cockpitRange, feedState, nextFeedPage, rangeError } from '../core/cockpit.mjs'
import CockpitNumber from '../components/CockpitNumber.vue'
import CockpitPager from '../components/CockpitPager.vue'
import CockpitTrend from '../components/CockpitTrend.vue'
import TaskHistoryDrawer from '../components/TaskHistoryDrawer.vue'

type Feed = 'products' | 'consumers' | 'orders' | 'tasks'
type Range = [string, string]
const router = useRouter()
const viewport = ref<HTMLElement>()
const scale = ref(1), compact = ref(false), expanded = ref(false), paused = ref(false)
const motionReplay = ref(0)
const taskOpen = ref(false), taskKey = ref('')
provide('cockpit-motion', { paused, replay: motionReplay })
const now = ref(new Date()), refreshedAt = ref('')
const mode = ref<'resources' | 'sales' | 'redeem'>('resources')
const selectedPeriod = ref('today'), range = ref<Range>(cockpitRange('today') as Range)
const customOpen = ref(false), customRange = ref<Range>([...range.value]), customError = ref('')
const data = ref<Row>({}), loaded = ref(false), loading = ref(false), error = ref('')
const feeds = reactive<Record<Feed, { page: number; holdUntil: number; hovered: boolean; focused: boolean }>>({
  products: { page: 0, holdUntil: 0, hovered: false, focused: false },
  consumers: { page: 0, holdUntil: 0, hovered: false, focused: false },
  orders: { page: 0, holdUntil: 0, hovered: false, focused: false },
  tasks: { page: 0, holdUntil: 0, hovered: false, focused: false },
})
let controller: AbortController | undefined
let refreshTimer: ReturnType<typeof setTimeout> | undefined
let clockTimer: ReturnType<typeof setInterval> | undefined
let observer: ResizeObserver | undefined
let stopped = false, unauthorized = false, ticks = 0
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)')
const summary = computed<Row>(() => data.value.summary || {})
const cards = computed<Row>(() => data.value.cards || {})
const inventory = computed<Row>(() => data.value.inventory || {})
const seats = computed<Row>(() => data.value.seats || {})
const agents = computed<Row>(() => data.value.agents || {})
const tasks = computed<Row>(() => data.value.tasks || {})
const redemptions = computed<Row[]>(() => data.value.redemptions || [])
const redemptionSummary = computed<Row>(() => data.value.redemption_summary || {})
const orders = computed<Row[]>(() => data.value.orders || [])
const todos = computed<Row[]>(() => data.value.todos || [])
const channels = computed<Row[]>(() => [
  ...(data.value.recharge_channels || []),
  { channel: 'cdk', amount: summary.value.cdk_recharge_amount || 0, order_count: summary.value.cdk_redeemed_count || 0 },
])
const channelTotal = computed(() => channels.value.reduce((sum, row) => sum + Number(row.amount || 0), 0))
const executing = computed(() => Number(tasks.value.status?.processing || 0) + Number(tasks.value.status?.running || 0))
const queued = computed(() => Number(tasks.value.status?.queued || 0))
const resourcesTotal = computed(() => Number(seats.value.available || 0) + Number(inventory.value.json_available || 0) + Number(inventory.value.manual_available || 0))
const clock = computed(() => now.value.toLocaleTimeString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }))
const date = computed(() => now.value.toLocaleDateString('zh-CN', { timeZone: 'Asia/Shanghai' }))
const periodLabel = computed(() => data.value.period ? `${data.value.period.start_date} 至 ${data.value.period.end_date}` : '')
const boardStyle = computed(() => compact.value ? {} : { transform: `translate(-50%, -50%) scale(${scale.value})` })
const kpis = computed(() => [
  { label: '销售积分', english: 'SALES', value: points(summary.value.gross_amount), unit: '积分', tone: 'gold', note: `净销售 ${amount(summary.value.net_amount)} 积分`, path: '/transactions?tab=stats', decimals: 2 },
  { label: '订单数量', english: 'ORDERS', value: metric(summary.value.order_count), unit: '笔', note: `已支付 ${summary.value.paid_order_count || 0} 笔`, path: '/transactions?tab=orders' },
  { label: '退款积分', english: 'REFUNDS', value: points(summary.value.refunded_amount), unit: '积分', tone: 'red', note: `退款 ${summary.value.refunded_order_count || 0} 笔`, path: '/transactions?tab=orders&status=refunded', decimals: 2 },
  { label: '代理钱包未使用余额', english: 'WALLET', value: points(agents.value.unused_balance), unit: '积分', note: `正常会员 ${agents.value.active || 0} 位 · 当前余额`, path: '/agents', decimals: 2 },
  { label: '未兑换卡密', english: 'CDK', value: metric(cards.value.unused), unit: '张', note: `已使用 ${cards.value.used || 0} · 已退款 ${cards.value.refunded || 0}`, path: '/catalog?tab=codes&status_filter=unused' },
  { label: '当前可用席位', english: 'CAPACITY', value: metric(seats.value.available), unit: '席', tone: 'cyan', note: `JSON 成品库存 ${inventory.value.json_available || 0} 份`, path: '/' },
])
const resourceStats = computed(() => [
  { label: '标准可用席位', value: seats.value.standard_available, unit: '席', path: '/' },
  { label: '高级可用席位', value: seats.value.premium_available, unit: '席', path: '/' },
  { label: 'JSON 可交付库存', value: inventory.value.json_available, unit: '份', path: '/inventory?tab=assets' },
])
const tabs = [{ key: 'resources', label: '资源总览' }, { key: 'sales', label: '销售趋势' }, { key: 'redeem', label: '兑换趋势' }] as const

function metric(value: unknown) { return loaded.value ? Number(value || 0) : null }
function points(value: unknown) { return loaded.value ? Number(value || 0) / 100 : null }
function amount(value: unknown) { return loaded.value ? money(value, false) : '--' }
function tone(value: unknown) { return stateTone(String(value || '')) }
function label(value: unknown) { return stateLabel(String(value || '')) }
function open(path: string) { void router.push(path) }
function openTask(key = '') { taskKey.value = key; taskOpen.value = true }
function shortTime(value: string) { return time(value).slice(-8) }
function redemptionTone(row: Row) {
  if (['active', 'delivered'].includes(String(row.status))) return 'completed'
  if (['revoked', 'expired', 'replaced'].includes(String(row.status))) return 'failed'
  return row.status
}
function width(value: unknown, maximum: number) { return `${Math.min(100, Math.max(0, Number(value || 0) / Math.max(1, maximum) * 100))}%` }
function rows(key: Feed): Row[] { return key === 'tasks' ? redemptions.value : data.value[key] || [] }
function visible(key: Feed) { return rows(key).slice(feeds[key].page * 4, feeds[key].page * 4 + 4) }
function page(key: Feed, direction: number) {
  const pages = Math.max(1, Math.ceil(rows(key).length / 4))
  feeds[key].page = (feeds[key].page + direction + pages) % pages
  feeds[key].holdUntil = Date.now() + 15000
}
function focusOut(key: Feed, event: FocusEvent) { feeds[key].focused = !!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node | null) }
function openTodo(todo: Row) { todo.key === 'jobs' ? openTask() : open(todo.path) }
function openRedemption(row: Row) { open(row.path || '/transactions?tab=records') }
function keyboardTab(event: KeyboardEvent, index: number) {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? 2 : (index + (event.key === 'ArrowRight' ? 1 : 2)) % 3
  mode.value = tabs[next].key
  viewport.value?.querySelector<HTMLButtonElement>(`#cockpit-tab-${mode.value}`)?.focus()
}
function choosePeriod(key: string) {
  if (key === 'custom') { customRange.value = [...range.value]; customError.value = ''; customOpen.value = true; return }
  customOpen.value = false
  selectedPeriod.value = key
  range.value = cockpitRange(key) as Range
  void load()
}
function applyCustom() {
  customError.value = rangeError(customRange.value)
  if (customError.value) return
  selectedPeriod.value = 'custom'; range.value = [...customRange.value]; customOpen.value = false
  void load()
}
function scheduleRefresh() {
  clearTimeout(refreshTimer)
  if (!stopped && !unauthorized && !document.hidden) refreshTimer = setTimeout(() => { void load(true) }, 30000)
}
async function load(silent = false) {
  if (stopped) return
  clearTimeout(refreshTimer)
  controller?.abort()
  const current = new AbortController()
  controller = current
  loading.value = !silent
  error.value = ''
  try {
    const result = await request(`/admin/dashboard?start_date=${range.value[0]}&end_date=${range.value[1]}`, { signal: current.signal, timeout: 45000 })
    if (current.signal.aborted || stopped) return
    const periodChanged = JSON.stringify(result.period) !== JSON.stringify(data.value.period)
    for (const key of ['orders', 'tasks'] as Feed[]) {
      const incoming = key === 'tasks' ? result.redemptions || [] : result[key] || []
      Object.assign(feeds[key], feedState(periodChanged ? [] : rows(key), incoming, feeds[key]))
    }
    for (const key of ['products', 'consumers'] as Feed[]) {
      feeds[key].page = periodChanged ? 0 : Math.min(feeds[key].page, Math.max(0, Math.ceil((result[key] || []).length / 4) - 1))
    }
    data.value = result
    loaded.value = true
    unauthorized = false
    refreshedAt.value = new Date().toLocaleTimeString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
  } catch (cause: any) {
    if (!current.signal.aborted) {
      error.value = cause.message || '数据加载失败'
      unauthorized = [401, 403].includes(cause.status)
    }
  } finally {
    if (controller === current) { loading.value = false; scheduleRefresh() }
  }
}
function visibilityChanged() {
  if (!document.hidden && !unauthorized) void load(true)
  else { clearTimeout(refreshTimer); controller?.abort() }
}
function escape(event: KeyboardEvent) {
  if (event.key === 'Escape') { customOpen.value = false; expanded.value = false }
}
onMounted(() => {
  observer = new ResizeObserver(entries => {
    const { width, height } = entries[0].contentRect
    compact.value = width < 900
    scale.value = Math.max(.1, Math.min(width / 1920, height / 1080))
  })
  if (viewport.value) observer.observe(viewport.value)
  void load()
  clockTimer = setInterval(() => {
    now.value = new Date()
    if (++ticks % 8 || document.hidden) return
    for (const key of Object.keys(feeds) as Feed[]) feeds[key].page = nextFeedPage(feeds[key], rows(key).length, { paused: paused.value || reducedMotion.matches || feeds[key].hovered || feeds[key].focused })
  }, 1000)
  document.addEventListener('visibilitychange', visibilityChanged)
  document.addEventListener('keydown', escape)
})
onBeforeUnmount(() => {
  stopped = true
  controller?.abort()
  clearTimeout(refreshTimer); clearInterval(clockTimer); observer?.disconnect()
  document.removeEventListener('visibilitychange', visibilityChanged)
  document.removeEventListener('keydown', escape)
})
</script>

<template>
  <div ref="viewport" class="cockpit-viewport" :class="{ 'is-expanded': expanded, 'is-compact': compact, 'motion-paused': paused }">
    <main class="cockpit-board" :style="boardStyle" aria-label="平台经营指挥中心" :aria-busy="loading">
      <header class="masthead">
        <div class="mast-left"><div class="brand-mark" aria-hidden="true"><span>T</span></div><div><strong>TEAM / OPERATIONS</strong><small><i class="signal" :class="{ 'is-error': error }" />{{ loading ? '正在读取数据' : error ? '数据刷新异常' : loaded ? '运营数据 · 已连接' : '等待连接' }}</small></div></div>
        <div class="title-frame"><h1>平台经营指挥中心</h1><p>BUSINESS OPERATIONS · COMMAND CENTER</p></div>
        <div class="mast-right">
          <div class="clock"><strong>{{ clock }}</strong><small>{{ date }} 北京时间</small></div>
          <div class="period" aria-label="统计周期"><button v-for="item in [{ key: 'today', label: '今日' }, { key: 'yesterday', label: '昨日' }, { key: 'week', label: '近7天' }, { key: 'month', label: '本月' }, { key: 'custom', label: '自定义' }]" :key="item.key" type="button" :aria-pressed="selectedPeriod === item.key" @click="choosePeriod(item.key)">{{ item.label }}</button></div>
          <form v-if="customOpen" class="custom-range" role="dialog" aria-label="自定义统计区间" @submit.prevent="applyCustom">
            <h2>自定义统计区间</h2>
            <div class="custom-fields"><label>开始日期<input v-model="customRange[0]" type="date" required /></label><label>结束日期<input v-model="customRange[1]" type="date" required /></label></div>
            <p v-if="customError" class="range-error" role="alert">{{ customError }}</p>
            <div class="custom-actions"><button type="button" @click="customOpen = false">取消</button><button type="submit">应用区间</button></div>
          </form>
        </div>
      </header>

      <section class="kpis" aria-label="核心经营指标">
        <button v-for="(item, index) in kpis" :key="item.english" type="button" class="kpi" :class="item.tone" @click="open(item.path)">
          <span class="kpi-label">{{ item.label }} <em>{{ item.english }}</em></span>
          <span class="kpi-value" :class="{ 'long-value': String(Math.floor(item.value || 0)).length > 8 }"><strong><CockpitNumber :value="item.value" :decimals="item.decimals" :delay="index * 70" /></strong><small>{{ item.unit }}</small></span>
          <span class="kpi-note">{{ loaded ? item.note : '正在读取' }}</span>
        </button>
      </section>

      <div class="content-grid">
        <div class="column left-col">
          <section v-for="key in (['products', 'consumers'] as const)" :key="key" class="panel ranking-panel" @mouseenter="feeds[key].hovered = true" @mouseleave="feeds[key].hovered = false" @focusin="feeds[key].focused = true" @focusout="focusOut(key, $event)">
            <div class="panel-head"><h2>{{ key === 'products' ? '商品销量排行' : '客户消费排行' }}</h2><CockpitPager :page="feeds[key].page" :total="rows(key).length" :label="key === 'products' ? '商品排行' : '消费排行'" @change="page(key, $event)" /></div>
            <div class="scroll-region">
              <Transition name="feed" mode="out-in">
                <div :key="`${feeds[key].page}-${motionReplay}`" class="rank-list">
                  <button v-for="(item, index) in visible(key)" :key="item.product_id || item.agent_id" type="button" class="rank-item" @click="open(key === 'products' ? `/catalog?tab=products&detail=${item.product_id}` : `/agents?detail=${item.agent_id}`)">
                    <span class="rank-no">{{ String(feeds[key].page * 4 + index + 1).padStart(2, '0') }}</span>
                    <span class="rank-content"><span class="rank-topline"><span class="rank-name" :title="item.product_name || item.agent_name || item.agent_no">{{ item.product_name || item.agent_name || item.agent_no }}</span><b><CockpitNumber :value="points(item.gross_amount)" :decimals="2" :delay="100 + index * 45" /></b></span><span class="rank-track"><i :style="{ width: width(item.gross_amount, Math.max(...rows(key).map(row => Number(row.gross_amount || 0)))), '--bar-delay': `${160 + index * 65}ms`, '--glint-delay': `${index * -1.4}s` }" /></span></span>
                    <span class="rank-extra"><CockpitNumber :value="metric(key === 'products' ? item.quantity : item.order_count)" :delay="100 + index * 45" /> {{ key === 'products' ? '件' : '单' }}</span>
                  </button>
                  <div v-if="!rows(key).length" class="empty-state"><el-icon><Tickets /></el-icon><span>{{ loaded ? '该区间暂无记录' : '正在读取' }}</span></div>
                </div>
              </Transition>
            </div>
            <div class="panel-note"><span>按成交积分排名</span><span>TOP {{ rows(key).length }}</span></div>
          </section>
          <section class="panel channels-panel">
            <div class="panel-head"><h2>充值通道</h2><span class="meta">入账积分 / 成功笔数</span></div>
            <div class="channel-summary"><span>充值入账合计</span><strong><CockpitNumber :value="points(channelTotal)" :decimals="2" /></strong></div>
            <div class="channel-list">
              <button v-for="(channel, index) in channels" :key="`${channel.channel}-${motionReplay}`" type="button" class="channel-row" @click="open(channel.channel === 'cdk' ? '/finance?tab=recharge' : '/finance?tab=epay')">
                <span class="channel-icon" :class="`channel-${channel.channel}`">{{ channel.channel === 'cdk' ? '卡' : channelName(channel.channel).slice(0, 1) }}</span>
                <span class="channel-main"><span>{{ channelName(channel.channel) }}</span><span class="channel-track"><i :style="{ width: width(channel.amount, channelTotal), background: ['var(--accent)', 'var(--good)', 'var(--violet)'][index % 3], '--bar-delay': `${index * 80}ms` }" /></span></span>
                <span class="channel-number"><CockpitNumber :value="points(channel.amount)" :decimals="2" :delay="index * 90" /><small><CockpitNumber :value="metric(channel.order_count)" :delay="index * 90" /> 笔</small></span>
              </button>
            </div>
            <div class="panel-note"><span>在线支付 <CockpitNumber :value="points(summary.online_recharge_amount)" :decimals="2" /> 积分</span><span>充值卡独立统计</span></div>
          </section>
        </div>

        <div class="column center-col">
          <section class="panel overview-panel">
            <div class="panel-head overview-head"><h2>资源与经营趋势</h2><div class="overview-tabs" role="tablist" aria-label="资源与经营视图"><button v-for="(tab, index) in tabs" :id="`cockpit-tab-${tab.key}`" :key="tab.key" type="button" role="tab" :aria-selected="mode === tab.key" :aria-controls="`cockpit-view-${tab.key}`" :tabindex="mode === tab.key ? 0 : -1" @click="mode = tab.key" @keydown="keyboardTab($event, index)">{{ tab.label }}</button></div></div>
            <div :id="`cockpit-view-${mode}`" class="overview-view" role="tabpanel" :aria-labelledby="`cockpit-tab-${mode}`">
              <template v-if="mode === 'resources'">
                <div class="resource-top"><button v-for="item in resourceStats" :key="item.label" type="button" class="resource-stat" @click="open(item.path)"><small>{{ item.label }}</small><strong><CockpitNumber :value="metric(item.value)" /></strong><em>{{ item.unit }}</em></button></div>
                <div class="resource-map">
                  <div class="resource-wings"><button type="button" class="resource-node" @click="open('/catalog?tab=codes&status_filter=unused')"><span>未兑换卡密</span><b><CockpitNumber :value="metric(cards.unused)" /></b></button><button type="button" class="resource-node" @click="open('/catalog?tab=codes&status_filter=expired')"><span>已过期卡密</span><b><CockpitNumber :value="metric(cards.expired)" /></b></button></div>
                  <div class="hub">
                    <svg viewBox="0 0 360 182" aria-hidden="true">
                      <path class="hub-link" d="M0 58H54L91 78M0 128H54L91 108M360 58H306L269 78M360 128H306L269 108" />
                      <ellipse class="hub-ring" cx="180" cy="112" rx="119" ry="31" /><ellipse class="hub-ring" cx="180" cy="128" rx="91" ry="20" />
                      <ellipse class="hub-halo" cx="180" cy="113" rx="112" ry="28" />
                      <path class="resource-flow" pathLength="100" d="M0 58H54L91 78" /><path class="resource-flow reverse" pathLength="100" d="M0 128H54L91 108" /><path class="resource-flow reverse" pathLength="100" d="M360 58H306L269 78" /><path class="resource-flow" pathLength="100" d="M360 128H306L269 108" />
                      <circle cx="54" cy="58" r="2.5" /><circle cx="306" cy="128" r="2.5" />
                    </svg>
                    <div class="hub-core"><small>交付资源合计</small><b><CockpitNumber :value="metric(resourcesTotal)" /></b><em>席位 + JSON + 手动库存</em></div>
                  </div>
                  <div class="resource-wings right-nodes"><button type="button" class="resource-node" @click="open('/inventory?tab=manual-inventory')"><span>手动可交付库存</span><b><CockpitNumber :value="metric(inventory.manual_available)" /></b></button><button type="button" class="resource-node" @click="openTask()"><span>兑换执行 / 排队</span><b><CockpitNumber :value="metric(executing + queued)" /></b></button></div>
                </div>
                <div class="overview-footnote"><span>当前资源快照<span v-if="seats.sync?.status && seats.sync.status !== 'synced'"> · 席位待同步确认</span></span><button type="button" @click="open('/')">资源明细 <el-icon><ArrowRight /></el-icon></button></div>
              </template>
              <template v-else>
                <div class="trend-total"><span>{{ mode === 'sales' ? '销售积分' : '兑换数量' }}</span><strong><CockpitNumber :value="mode === 'sales' ? points(summary.gross_amount) : metric((data.trend || []).reduce((total: number, row: Row) => total + Number(row.redemption_count || 0), 0))" :decimals="mode === 'sales' ? 2 : 0" /></strong><small>{{ periodLabel }}</small></div>
                <CockpitTrend :key="`${mode}-${motionReplay}`" :rows="data.trend || []" :mode="mode" />
                <div class="overview-footnote"><span>{{ mode === 'sales' ? '销售与退款分开统计' : '邀请兑换与凭证交付记录' }}</span><button type="button" @click="open('/transactions?tab=stats')">经营明细 <el-icon><ArrowRight /></el-icon></button></div>
              </template>
            </div>
          </section>
          <section class="panel orders-panel" @mouseenter="feeds.orders.hovered = true" @mouseleave="feeds.orders.hovered = false" @focusin="feeds.orders.focused = true" @focusout="focusOut('orders', $event)">
            <div class="panel-head"><h2>订单实时动态</h2><CockpitPager :page="feeds.orders.page" :total="orders.length" label="订单" @change="page('orders', $event)" /></div>
            <div class="scroll-region orders-scroll">
              <table class="live-table"><colgroup><col style="width:21%" /><col style="width:26%" /><col style="width:16%" /><col style="width:14%" /><col style="width:13%" /><col style="width:10%" /></colgroup><thead><tr><th>订单编号</th><th>商品</th><th>客户</th><th class="number">积分</th><th>状态</th><th>时间</th></tr></thead>
                <TransitionGroup name="order" tag="tbody">
                  <tr v-for="(order, index) in visible('orders')" :key="order.id" :class="{ 'is-latest': order.id === orders[0]?.id }" @click="open(`/transactions?tab=orders&order=${order.id}`)">
                    <td class="order-id"><button type="button" :title="order.order_no" @click.stop="open(`/transactions?tab=orders&order=${order.id}`)">{{ order.order_no }}</button></td><td :title="order.product_name">{{ order.product_name }}</td><td :title="order.agent_name">{{ order.agent_name }}</td><td class="number"><CockpitNumber :value="points(order.amount)" :decimals="2" :delay="index * 45" /></td><td><span class="status-pill" :class="tone(order.status)">{{ label(order.status) }}</span></td><td class="time" :title="time(order.created_at)">{{ shortTime(order.created_at) }}</td>
                  </tr>
                </TransitionGroup>
              </table>
              <div v-if="!orders.length" class="empty-state"><el-icon><Tickets /></el-icon><span>{{ loaded ? '该区间暂无订单' : '正在读取' }}</span></div>
            </div>
            <div class="panel-note"><span>最近 {{ orders.length }} 笔 · {{ periodLabel }}</span><button type="button" @click="open('/transactions?tab=orders')">订单明细 <el-icon><ArrowRight /></el-icon></button></div>
          </section>
        </div>

        <div class="column right-col">
          <section class="panel tasks-panel" @mouseenter="feeds.tasks.hovered = true" @mouseleave="feeds.tasks.hovered = false" @focusin="feeds.tasks.focused = true" @focusout="focusOut('tasks', $event)">
            <div class="panel-head"><h2>兑换日志</h2><CockpitPager :page="feeds.tasks.page" :total="rows('tasks').length" label="兑换日志" @change="page('tasks', $event)" /></div>
            <div class="task-summary"><div><span>区间兑换</span><b><CockpitNumber :value="metric(redemptionSummary.total)" /></b></div><div><span>已生效 / 已交付</span><b><CockpitNumber :value="metric(redemptionSummary.effective)" /></b></div><div><span>撤回 / 到期</span><b><CockpitNumber :value="metric(redemptionSummary.closed)" /></b></div></div>
            <div class="scroll-region"><TransitionGroup name="task" tag="div" class="task-list">
              <button v-for="log in visible('tasks')" :key="log.id" type="button" class="task-item" :class="{ 'is-latest': log.id === rows('tasks')[0]?.id }" @click="openRedemption(log)">
                <span class="task-icon" :class="redemptionTone(log)"><el-icon><component :is="['revoked', 'expired', 'replaced'].includes(log.status) ? Warning : ['pending'].includes(log.status) ? Timer : Check" /></el-icon></span>
                <span class="task-main"><span class="task-top"><b>{{ log.product_name }}</b><span class="status-pill" :class="redemptionTone(log)">{{ log.status_label }}</span></span><span class="task-subject" :title="log.email">{{ log.email }} · {{ log.code_ref }}</span><span class="task-meta"><span :title="log.team_name">{{ log.mode === 'json' ? 'JSON 交付' : '邮箱邀请' }} · {{ log.team_name }}</span><time>{{ shortTime(log.occurred_at) }}</time></span></span>
              </button>
            </TransitionGroup><div v-if="!rows('tasks').length" class="empty-state"><el-icon><Check /></el-icon><span>{{ loaded ? '该区间暂无兑换日志' : '正在读取' }}</span></div></div>
            <div class="panel-note"><span>所选区间共 {{ redemptionSummary.total || 0 }} 条 · {{ periodLabel }}</span><button type="button" @click="open('/transactions?tab=records')">兑换记录 <el-icon><ArrowRight /></el-icon></button></div>
          </section>
          <section class="panel todos-panel">
            <div class="panel-head"><h2>待办与预警</h2><span class="meta">当前待办</span></div>
            <div class="todo-list"><button v-for="todo in todos" :key="todo.key" type="button" class="todo-link" :class="todo.tone" @click="openTodo(todo)"><span class="todo-icon"><el-icon><component :is="todo.tone === 'danger' ? Warning : todo.key === 'jobs' ? Timer : Box" /></el-icon></span><span class="todo-title">{{ todo.title }}</span><b><CockpitNumber :value="Number(todo.count || 0)" /></b><el-icon><ArrowRight /></el-icon></button><div v-if="!todos.length" class="empty-state"><el-icon><Check /></el-icon><span>{{ loaded ? '当前没有待办事项' : '正在读取' }}</span></div></div>
          </section>
        </div>
      </div>
      <footer class="screen-footer">
        <div class="footer-left"><span v-if="error" class="error-text" role="alert">{{ error }}{{ loaded ? ' · 保留上次数据' : '' }}</span><template v-else><b><i class="signal" />{{ refreshedAt ? `更新于 ${refreshedAt}` : '正在连接' }}</b><span>{{ periodLabel }}</span><span>余额 / 库存 / 待办为当前快照</span></template></div>
        <div class="footer-tools"><button type="button" class="icon-button" :disabled="loading" title="刷新数据" aria-label="刷新数据" @click="load()"><el-icon :class="{ spinning: loading }"><Refresh /></el-icon></button><button type="button" class="icon-button" title="重播动效" aria-label="重播动效" @click="motionReplay++"><el-icon><RefreshRight /></el-icon></button><button type="button" class="icon-button" :title="paused ? '继续动效' : '暂停动效'" :aria-label="paused ? '继续动效' : '暂停动效'" :aria-pressed="paused" @click="paused = !paused"><el-icon><component :is="paused ? VideoPlay : VideoPause" /></el-icon></button><button type="button" class="icon-button" :title="expanded ? '退出大屏' : '展开大屏'" :aria-label="expanded ? '退出大屏' : '展开大屏'" @click="expanded = !expanded"><el-icon><component :is="expanded ? Close : FullScreen" /></el-icon></button></div>
      </footer>
    </main>
    <TaskHistoryDrawer :open="taskOpen" :initial-key="taskKey" redemption-only @close="taskOpen = false" @changed="load(true)" />
  </div>
</template>

<style scoped src="../styles/cockpit.css"></style>
