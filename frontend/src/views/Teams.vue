<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Upload, Refresh, MoreFilled, Link, Search, Edit, User, Monitor, CircleCheck, Clock, CircleClose, InfoFilled } from '@element-plus/icons-vue'
import { useListing } from '../core/listing'
import { post, request, pageData, download, streamCommand, type Row } from '../core/api'
import { text, number, secret, select, toggle, textarea, inSection, type FormSpec, type Field } from '../core/forms'
import { col } from '../core/resources'
import DataTable from '../components/DataTable.vue'
import FormDialog from '../components/FormDialog.vue'
import ResultDrawer from '../components/ResultDrawer.vue'
import TablePanel from '../components/TablePanel.vue'
import TeamOAuthDialog from '../components/TeamOAuthDialog.vue'
import { planLabel } from '../core/accountDisplay.mjs'
import { teamSeatDisplay, teamWarrantyDisplay, teamEditValues, teamUpdatePayload, memberRole, memberState, memberSeat } from '../core/teamDisplay.mjs'
import { time as beijingTime } from '../core/format.mjs'
import { seatPriceDisplay, seatTypePriceDisplay, seatQuoteWarning, workspaceBillingTime } from '../core/teamPrice.mjs'
const route = useRoute()
const router = useRouter()
const size = computed(() => [20,25,50,100].includes(Number(route.query.size)) ? Number(route.query.size) : 25)
// The snapshot worker writes through a separate process. Add a monotonic
// read marker so a proxy or service worker cannot replay the pre-sync page.
const { data, loading, error, load, query } = useListing((q, signal) => pageData('/admin/', {
  page: q.page || 1, per_page: size.value, search: q.q, status_filter: q.status, availability: q.availability || undefined, _sync: Date.now(),
}, signal))
const search = ref(String(route.query.q || ''))
const filter = ref(String(route.query.status || ''))
const selected = ref<Row[]>([])
watch(() => route.query, () => { search.value = String(route.query.q || ''); filter.value = String(route.query.status || ''); selected.value = [] })
const form = ref<FormSpec | null>(null)
const output = ref<Row | null>(null)
const busy = ref(false)
const oauthOpen = ref(false)
const membersTeam = ref<Row | null>(null)
watch(() => data.value.teams, (rows: Row[] | undefined) => {
  if (!membersTeam.value) return
  const fresh = rows?.find(row => row.id === membersTeam.value!.id)
  if (fresh) membersTeam.value = fresh
}, { flush: 'sync' })
const members = ref<Row[]>([])
const membersError = ref('')
const membersBusy = ref(false)
const membersFilter = ref('')
let memberController: AbortController | undefined
let memberSeq = 0
let operationController: AbortController | undefined
const visibleMembers = computed(() => members.value.filter(row => String(row.email || '').toLowerCase().includes(membersFilter.value.toLowerCase())))
const statusOptions = { active: '正常', full: '已满', expired: '过期', error: '异常', banned: '封禁', delinquent: '欠费', deactivated: '停用' }
const metrics = computed(() => [
  { label: '全部工作区', value: data.value.stats?.total_teams, filter: '', icon: Monitor, tone: 'primary' },
  { label: '可兑换工作区', value: data.value.stats?.available_teams, filter: 'available', icon: CircleCheck, tone: 'success' },
  { label: '已过期', value: data.value.stats?.expired_teams, filter: 'expired', icon: Clock, tone: 'warning' },
  { label: '已封禁', value: data.value.stats?.banned_teams, filter: 'banned', icon: CircleClose, tone: 'danger' },
])
const selectedMetric = computed(() => route.query.availability ? 'available' : String(route.query.status || ''))
function metricFilter(value: string) {
  filter.value = value === 'available' ? '' : value
  query({ q: search.value, status: filter.value, availability: value === 'available' ? 'any' : '', page: 1 })
}
function viewMemberUsage(row: Row) {
  if (!row.email) return
  void router.push({ path: '/transactions', query: { tab: 'records', email: String(row.email) } })
}
const columns = [
  { key: 'id', label: 'ID', width: 74 }, { key: 'email', label: '邮箱 / 质保', minWidth: 210 },
  { key: 'account_id', label: 'Account ID', width: 112, format: (row: Row) => row.account_id ? `${String(row.account_id).slice(0, 8)}...` : '-' },
  { key: 'team_name', label: '工作区名称', minWidth: 115 }, { key: 'current_members', label: '席位与可兑换余量', width: 246 },
  { key: 'plan_type', label: '套餐', width: 100, format: (row: Row) => planLabel(row.plan_type) },
  { key: 'seat_price_quote', label: '新增一席费用预览', width: 250 },
  { key: 'billing_period_ends_at', label: '账单周期时间（北京）', width: 180 }, { key: 'device_code_auth_enabled', label: '设备验证', width: 90 },
  { key: 'status', label: '状态', type: 'status' as const, width: 135 },
]
const priceQueries = ref<number[]>([])
const priceControllers = new Map<number, AbortController>()
async function queryPrice(row: Row) {
  const id = Number(row.id)
  if (priceQueries.value.includes(id)) return
  const controller = new AbortController()
  priceControllers.set(id, controller)
  priceQueries.value = [...priceQueries.value, id]
  try {
    const result = await post(`/admin/teams/${id}/seat-price-query`, {}, { signal: controller.signal, timeout: 110000 })
    if (disposed) return
    const fresh = (data.value.teams || []).find((item: Row) => item.id === row.id && item.account_id === row.account_id)
    if (fresh) fresh.seat_price_quote = result.seat_price_quote
    if (membersTeam.value?.id === row.id && membersTeam.value?.account_id === row.account_id) membersTeam.value!.seat_price_quote = result.seat_price_quote
    if (seatQuoteWarning(result.seat_price_quote)) ElMessage.warning(seatQuoteWarning(result.seat_price_quote))
    else ElMessage.success('报价已更新')
  } catch (e: any) {
    if (!disposed && e.name !== 'AbortError') {
      ElMessage.error(e.message)
      await load(true)
    }
  } finally {
    priceControllers.delete(id)
    priceQueries.value = priceQueries.value.filter(value => value !== id)
  }
}
async function run(url: string, body: Row = {}, confirmation?: string, onSuccess?: (result: Row) => void) {
  if (busy.value) return
  try {
    if (confirmation) await ElMessageBox.confirm(confirmation, '确认操作', { type: 'warning', confirmButtonText: '确定', cancelButtonText: '取消' })
    busy.value = true
    const result = await post(url, body)
    onSuccess?.(result)
    ElMessage.success(result.message || '操作完成')
    if (result.results) output.value = result
    await load()
    if (membersTeam.value) await loadMembers()
  } catch (e: any) { if (!['cancel','close'].includes(e)) ElMessage.error(e.message) } finally { busy.value = false }
}
async function streamed(url: string, body: Row) {
  if (busy.value) throw new Error('已有操作正在进行')
  busy.value = true
  output.value = { lines: [] }
  const events: Row[] = []
  operationController = new AbortController()
  try {
    await streamCommand(url, body, event => {
      events.push(event)
      const line = [event.email, event.message || event.error || event.status || event.type, event.success === false ? '失败' : ''].filter(Boolean).join(' | ')
      if (output.value) output.value.lines = [...output.value.lines, line || JSON.stringify(event)].slice(-1000)
    }, operationController.signal)
    await load()
    return { message: '处理已结束，请查看逐项结果', results: events }
  } finally { busy.value = false }
}
function importTeams() {
  const fields: Field[] = [
    { ...select('import_type', '导入方式', { single: '单个账号', batch: '批量文本', json: 'JSON 文件' }, 'single'), wide: true, segmented: true },
    ...[text('email', '邮箱'), text('account_id', '工作区 Account ID'), secret('access_token', 'Access Token'), secret('refresh_token', 'Refresh Token'), secret('session_token', 'Session Token'), secret('id_token', 'ID Token'), text('client_id', 'Client ID')].map(f => ({ ...f, visible: (v: Row) => v.import_type === 'single' })),
    { ...textarea('content', '导入内容', true), visible: v => v.import_type !== 'single' },
  ]
  form.value = { title: '导入工作区', fileImport: { field: 'content', accept: '.txt,.json' }, fields, submitLabel: '导入', submit: values => values.import_type === 'single' ? post('/admin/teams/import', values) : streamed('/admin/teams/import', values) }
}
function edit(row: Row) {
  form.value = { title: `编辑工作区 · ${row.team_name || row.id}`, values: teamEditValues(row), fields: [
    ...inSection('工作区信息', [text('team_name', '工作区名称'), text('email', '所有者邮箱'), text('account_id', 'Account ID'), select('status', '状态', statusOptions),
    ]),
    ...inSection('席位质保分流', [
      { ...toggle('warranty_standard_enabled', '标准席位用于质保'), help: '开启后标准席位仅接收质保卡；关闭后按普通标准席位出售。' },
      { ...toggle('warranty_premium_enabled', '高级席位用于质保'), help: '开启后高级席位仅接收质保卡；两类席位独立设置，不改变已有卡密和绑定。' },
    ]),
    ...inSection('兑换与席位容量', [
    toggle('redemption_enabled', '允许前台兑换'),
    { ...text('redemption_disabled_reason', '关闭原因'), visible: v => v.redemption_enabled === false, help: '关闭后自动同步不会重新开启，只有管理员重新打开才会恢复兑换。' },
    { ...select('standard_seat_limit_source', '标准席位可售来源', { official: '自动读取官方容量', manual: '手动设置本地上限' }, 'official'), help: '手动上限只会减少标准席位可售数量，不会改变上游官方容量。' },
    { ...number('standard_seat_limit', '标准席位可售上限', 0, 0, 1000), required: true, default: undefined, help: '填写 0 表示停止标准席位兑换。', visible: v => v.standard_seat_limit_source === 'manual' },
    toggle('premium_seat_enabled', '启用高级席位'), { ...select('premium_seat_limit_source', '可售库存来源', { official: '自动读取（按官方已开通席位）', manual: '手动设置可售上限' }, 'official'), help: '自动读取：每次同步按母号官方已开通席位自动计算可售数量；手动设置：由你指定本地上限，只会减少可售数量，不会超过官方已开通席位。' },
    { ...number('premium_seat_limit', '可售库存上限', 0, 0, 1000), required: true, default: undefined, help: '填写 0 表示停止出售高级席位；不会增加官方已开通席位。', visible: v => v.premium_seat_limit_source === 'manual' },
    ]),
    ...inSection('账号凭据', [secret('access_token', 'Access Token'), secret('refresh_token', 'Refresh Token'), secret('session_token', 'Session Token'), secret('id_token', 'ID Token'), text('client_id', 'Client ID')]),
  ], submit: v => post(`/admin/teams/${row.id}/update`, teamUpdatePayload(row, v)) }
}
async function batch(command: string) {
  const ids = selected.value.map(row => row.id)
  try {
    if (command === 'export') { await download('/admin/teams/batch-export-json', 'workspaces.zip', { ids }); return }
    if (command === 'device') { await streamed('/admin/teams/batch-enable-device-auth', { ids }); return }
    if (command === 'delete') await run('/admin/teams/batch-delete', { ids }, `确定删除 ${ids.length} 个工作区？已有卡密、成员关联将由系统校验。`)
  } catch (e: any) { ElMessage.error(e.message) }
}
async function more(command: string, row: Row) {
  try {
    if (command === 'export') await download(`/admin/teams/${row.id}/export-json`, `workspace-${row.id}.json`)
    if (command === 'warranty-standard' || command === 'warranty-premium') {
      const seatType = command === 'warranty-premium' ? 'premium' : 'standard'
      const key = seatType === 'premium' ? 'warranty_premium_enabled' : 'warranty_standard_enabled'
      const current = teamEditValues(row)[key]
      if (current === null) { ElMessage.warning('质保状态未知，请刷新工作区后重试'); return }
      await run(`/admin/teams/${row.id}/warranty-seat`, { enabled: !current, seat_type: seatType }, undefined, result => {
        if (typeof result.enabled !== 'boolean') return
        const fields = Object.fromEntries(['warranty_seat_enabled', 'warranty_standard_enabled', 'warranty_premium_enabled'].map(key => [key, result[key]]))
        Object.assign(row, fields)
        const listed = data.value.teams?.find((item: Row) => item.id === row.id)
        if (listed) Object.assign(listed, fields)
        const openTeam = membersTeam.value
        if (openTeam && openTeam.id === row.id) Object.assign(openTeam, fields)
      })
    }
    if (command === 'device') await run(`/admin/teams/${row.id}/enable-device-auth`)
    if (command === 'delete') await run(`/admin/teams/${row.id}/delete`, {}, '确定删除此工作区？已有权益关联将由系统校验。')
  } catch (e: any) { ElMessage.error(e.message) }
}
async function loadMembers() {
  memberController?.abort()
  const current = ++memberSeq
  if (!membersTeam.value) return
  memberController = new AbortController(); membersBusy.value = true; membersError.value = ''
  try {
    const result = await request(`/admin/teams/${membersTeam.value.id}/members/list`, { signal: memberController.signal, timeout: 120000 })
    if (current === memberSeq) members.value = (result.members || []).map((r: Row) => ({ ...r, row_id: r.id || r.user_id || r.email }))
  } catch (e: any) { if (current === memberSeq && e.name !== 'AbortError') membersError.value = e.message } finally { if (current === memberSeq) membersBusy.value = false }
}
function showMembers(row: Row) { members.value = []; membersTeam.value = row; membersFilter.value = ''; void loadMembers() }
function closeMembers() { memberSeq++; memberController?.abort(); membersTeam.value = null; membersBusy.value = false }
function invite() {
  const teamId = membersTeam.value!.id
  form.value = { title: '邀请成员', fields: [{ ...textarea('pairs', '邮箱----兑换码', true), placeholder: '每行一个邮箱及对应兑换码' }], submit: v => {
    const pairs = v.pairs.split(/\r?\n/).filter((s: string) => s.trim()).map((s: string) => s.trim().split('----'))
    if (pairs.some((p: string[]) => p.length !== 2 || !p[0]?.trim() || !p[1]?.trim())) throw new Error('每行必须包含邮箱----兑换码')
    return post(`/admin/teams/${teamId}/members/add`, { emails: pairs.map((p: string[]) => p[0]!.trim()), redemption_codes: pairs.map((p: string[]) => p[1]!.trim()) })
  } }
}
function memberAction(command: string, row: Row) {
  const teamId = membersTeam.value!.id
  const userId = encodeURIComponent(row.user_id || row.id || '')
  if (command === 'revoke') return run(`/admin/teams/${teamId}/invites/revoke`, { email: row.email }, '撤回此成员邀请？')
  if (command === 'delete') return run(`/admin/teams/${teamId}/members/${userId}/delete`, { email: row.email }, '移除此成员并按既有规则处理关联卡密？')
  return run(`/admin/teams/${teamId}/members/${userId}/seat-type`, { email: row.email, seat_type: command }, `确定调整为${command === 'premium' ? '高级' : '标准'}席位？`)
}
function oauth() {
  oauthOpen.value = true
}
function saved(value: Row) {
  if (value.results || value.counts) output.value = value
  void load()
  if (membersTeam.value) void loadMembers()
}
const syncing = ref(false)
const syncNote = ref('正在准备自动同步…')
let syncController: AbortController | undefined
let disposed = false
async function autoSync() {
  if (disposed || document.hidden || syncing.value) return
  syncing.value = true
  syncNote.value = '正在读取最近同步结果…'
  syncController = new AbortController()
  try {
    const result = await request('/admin/teams/sync-status', { signal: syncController.signal, timeout: 10000 })
    if (disposed) return
    await load(true)
    const failed = (data.value.teams || []).filter((row: Row) => teamSeatDisplay(row).warning).length
    const failures = Number(result.failed || 0)
    syncNote.value = !result.available ? '等待后台同步结果' : failed || failures
      ? '部分工作区同步异常，保留上次结果；每分钟自动重试'
      : `每分钟自动同步 · 最近完成 ${beijingTime(result.checked_at)}`
  } catch (e: any) {
    if (!disposed && e.name !== 'AbortError') syncNote.value = '最近同步状态暂不可读；一分钟后重新读取'
  } finally { syncing.value = false }
}
const refreshVisible = () => { if (!document.hidden) void autoSync() }
const refreshTimer = window.setInterval(refreshVisible, 60000)
document.addEventListener('visibilitychange', refreshVisible)
onMounted(() => { void autoSync() })
onBeforeUnmount(() => { disposed = true; syncController?.abort(); memberController?.abort(); operationController?.abort(); priceControllers.forEach(controller => controller.abort()); window.clearInterval(refreshTimer); document.removeEventListener('visibilitychange', refreshVisible) })
</script>
<template>
  <section class="business-page">
    <header class="page-header"><h1>工作区</h1></header>
    <div class="workspace-overview" aria-label="工作区概览">
      <button v-for="metric in metrics" :key="metric.label" class="workspace-metric"
        :class="[`metric-${metric.tone}`, { 'is-selected': selectedMetric === metric.filter }]"
        type="button" :aria-pressed="selectedMetric === metric.filter"
        @click="metricFilter(metric.filter)">
        <span class="metric-label">{{ metric.label }}</span>
        <strong>{{ metric.value ?? (loading ? '-' : 0) }}</strong>
        <el-icon class="metric-icon"><component :is="metric.icon" /></el-icon>
      </button>
    </div>
    <TablePanel :loading="loading" compact hide-refresh>
      <template #commands><el-button :icon="Link" @click="oauth">OAuth 授权</el-button><el-button type="primary" :icon="Upload" @click="importTeams">导入工作区</el-button></template>
      <template #search>
        <form class="filter-bar" @submit.prevent="query({ q: search, status: filter, page: 1 })">
          <div class="filter-field filter-keyword"><span>关键词</span><el-input v-model="search" :prefix-icon="Search" placeholder="搜索邮箱或工作区" aria-label="搜索工作区" clearable class="search-input" /></div>
          <div class="filter-field"><span>状态</span><el-select v-model="filter" aria-label="工作区状态" placeholder="全部状态" class="filter-select"><el-option label="全部状态" value="" /><el-option v-for="(label, value) in statusOptions" :key="value" :label="label" :value="value" /></el-select></div>
          <div class="filter-field filter-keyword" v-if="route.query.availability"><span>可兑换席位</span><el-select :model-value="String(route.query.availability)" aria-label="可兑换席位类型" @change="(value: string) => query({ availability: value, page: 1 })"><el-option label="标准或高级" value="any" /><el-option label="标准席位" value="standard" /><el-option label="高级席位" value="premium" /></el-select></div>
          <div class="filter-actions"><el-button native-type="submit" type="primary" :icon="Search">查询</el-button><el-button :icon="Refresh" @click="search = ''; filter = ''; query({ q: '', status: '', availability: '', page: 1 })">重置</el-button></div>
        </form>
      </template>
      <template #actions>
        <span class="selection-count">{{ selected.length ? `已选择 ${selected.length} 条` : `共 ${data.pagination?.total || 0} 条记录` }}</span><span class="seat-sync-note" role="status">{{ syncNote }}</span>
        <el-dropdown v-if="selected.length" @command="batch"><el-button :disabled="busy">批量操作 ({{ selected.length }})</el-button><template #dropdown><el-dropdown-menu><el-dropdown-item command="export">导出 JSON</el-dropdown-item><el-dropdown-item command="device">开启设备验证</el-dropdown-item><el-dropdown-item command="delete" divided>删除</el-dropdown-item></el-dropdown-menu></template></el-dropdown>
      </template>
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <DataTable :rows="data.teams || []" :columns="columns" :loading="loading" selectable resizable :selection="selected" :selection-scope="route.fullPath" :operations-width="125" :size="size" :total="data.pagination?.total || 0" :page="data.pagination?.current_page || 1" @selection="selected = $event" @page="query({ page: $event })" @size="query({ size: $event, page: 1 })">
        <template #empty><div class="data-empty"><span class="data-empty-symbol"><el-icon><Monitor /></el-icon></span><strong>{{ loading ? '正在加载工作区' : error ? '工作区加载失败' : search || filter ? '没有符合条件的工作区' : '导入第一个工作区' }}</strong><p>{{ error ? '请重试加载，已有工作区不会因此改变。' : search || filter ? '尝试其他邮箱、工作区名称或状态。' : '导入账号后，即可在这里同步席位、管理成员和查看到期状态。' }}</p><el-button v-if="error && !loading" type="primary" plain :icon="Refresh" @click="load">重新加载</el-button><el-button v-else-if="!loading && !search && !filter" type="primary" plain :icon="Upload" @click="importTeams">导入工作区</el-button></div></template>
        <template #cell-email="{ row }"><div class="team-identity-cell"><span class="team-email" :title="row.email">{{ row.email || '—' }}</span><el-tag class="team-warranty-tag" :type="teamWarrantyDisplay(row).tone" size="small"><el-icon><CircleCheck v-if="teamWarrantyDisplay(row).enabled === true" /><CircleClose v-else-if="teamWarrantyDisplay(row).enabled === false" /><Clock v-else /></el-icon>{{ teamWarrantyDisplay(row).label }}</el-tag></div></template>
        <template #cell-account_id="{ row }"><span :title="row.account_id">{{ row.account_id ? `${String(row.account_id).slice(0, 8)}...` : '-' }}</span></template>
        <template #cell-current_members="{ row }"><el-tooltip :content="teamSeatDisplay(row).tooltip" placement="top" popper-class="field-help-tooltip"><div class="team-seat-cell" :class="{ 'seat-sync-warning': teamSeatDisplay(row).warning }"><div class="team-seat-line"><strong :class="teamSeatDisplay(row).standardAvailable ? 'seat-available' : 'seat-unavailable'">标准 可兑换 {{ teamSeatDisplay(row).standardRemaining ?? '—' }}</strong><span>占用 {{ teamSeatDisplay(row).standard }}</span></div><div class="team-seat-line"><strong :class="teamSeatDisplay(row).premiumAvailable ? 'seat-available' : 'seat-unavailable'">高级 可兑换 {{ teamSeatDisplay(row).premiumRemaining ?? '—' }}</strong><span>占用 {{ teamSeatDisplay(row).premium }}</span></div><span class="team-seat-capacity">占用 / 已开通 · 最大可开 {{ teamSeatDisplay(row).maximum }}</span></div></el-tooltip></template>
        <template #cell-seat_price_quote="{ row }">
          <div class="team-price-cell" :aria-busy="priceQueries.includes(Number(row.id))">
            <div class="team-price-line">
              <div class="team-price-types">
                <template v-if="row.seat_price_quote?.seat_price_mode === 'untyped'">
                  <span><b>增席预览</b>{{ seatPriceDisplay(row.seat_price_quote.untyped_preview || row.seat_price_quote).converted ? '约 ' : '' }}{{ seatPriceDisplay(row.seat_price_quote.untyped_preview || row.seat_price_quote).primary }}</span>
                </template>
                <template v-else>
                  <span><b>标准</b>{{ seatTypePriceDisplay(row.seat_price_quote, 'standard').converted ? '约 ' : '' }}{{ seatTypePriceDisplay(row.seat_price_quote, 'standard').primary }}</span>
                  <span><b>高级</b>{{ seatTypePriceDisplay(row.seat_price_quote, 'premium').converted ? '约 ' : '' }}{{ seatTypePriceDisplay(row.seat_price_quote, 'premium').primary }}</span>
                </template>
              </div>
              <span class="team-price-actions">
                <el-tooltip content="查询新增一席报价"><el-button link type="primary" :icon="Search" :loading="priceQueries.includes(Number(row.id))" :aria-label="`查询新增一席报价：${row.team_name || row.id}`" @click="queryPrice(row)" /></el-tooltip>
                <el-popover v-if="row.seat_price_quote" trigger="click" placement="bottom" :width="320">
                  <template #reference><el-button link :icon="InfoFilled" aria-label="报价详情" title="报价详情" /></template>
                  <dl class="team-price-details">
                    <template v-if="row.seat_price_quote?.seat_price_mode === 'untyped'">
                      <dt>上游统一增席报价</dt><dd>{{ seatPriceDisplay(row.seat_price_quote.untyped_preview || row.seat_price_quote).primary }}</dd>
                      <dt>原币报价</dt><dd>{{ seatPriceDisplay(row.seat_price_quote.untyped_preview || row.seat_price_quote).original }}</dd>
                    </template>
                    <template v-else>
                      <dt>标准席位</dt><dd>{{ seatTypePriceDisplay(row.seat_price_quote, 'standard').primary }}</dd>
                      <dt>高级席位</dt><dd>{{ seatTypePriceDisplay(row.seat_price_quote, 'premium').primary }}</dd>
                      <dt>标准原币报价</dt><dd>{{ seatTypePriceDisplay(row.seat_price_quote, 'standard').original }}</dd>
                      <dt>高级原币报价</dt><dd>{{ seatTypePriceDisplay(row.seat_price_quote, 'premium').original }}</dd>
                    </template>
                    <template v-if="row.seat_price_quote?.seat_price_mode !== 'untyped'">
                      <dt>标准席位预览</dt><dd>{{ row.seat_price_quote.seat_prices?.standard?.current_seats ?? '-' }} → {{ row.seat_price_quote.seat_prices?.standard?.updated_seats ?? '-' }}</dd>
                      <dt>高级席位预览</dt><dd>{{ row.seat_price_quote.seat_prices?.premium?.current_seats ?? '-' }} → {{ row.seat_price_quote.seat_prices?.premium?.updated_seats ?? '-' }}</dd>
                    </template>
                    <template v-else><dt>席位变化</dt><dd>{{ row.seat_price_quote.current_seats ?? '-' }} → {{ row.seat_price_quote.updated_seats ?? '-' }}</dd></template>
                     <template v-if="row.seat_price_quote?.seat_price_mode === 'untyped'">
                       <dt>统一换算汇率</dt><dd>{{ row.seat_price_quote.untyped_preview?.fx_rate ? `1 ${row.seat_price_quote.untyped_preview.currency} = ${row.seat_price_quote.untyped_preview.fx_rate} CNY` : '-' }}</dd>
                       <dt>汇率来源</dt><dd>{{ row.seat_price_quote.untyped_preview?.fx_source || '-' }}</dd>
                       <dt>报价时间</dt><dd>{{ seatPriceDisplay(row.seat_price_quote.untyped_preview || row.seat_price_quote).checked || '-' }}</dd>
                     </template>
                     <template v-else>
                       <dt>标准换算汇率</dt><dd>{{ row.seat_price_quote.seat_prices?.standard?.fx_rate ? `1 ${row.seat_price_quote.seat_prices.standard.currency} = ${row.seat_price_quote.seat_prices.standard.fx_rate} CNY` : '-' }}</dd>
                       <dt>高级换算汇率</dt><dd>{{ row.seat_price_quote.seat_prices?.premium?.fx_rate ? `1 ${row.seat_price_quote.seat_prices.premium.currency} = ${row.seat_price_quote.seat_prices.premium.fx_rate} CNY` : '-' }}</dd>
                       <dt>汇率来源</dt><dd>标准 {{ row.seat_price_quote.seat_prices?.standard?.fx_source || '-' }} · 高级 {{ row.seat_price_quote.seat_prices?.premium?.fx_source || '-' }}</dd>
                       <dt>报价时间</dt><dd>标准 {{ seatTypePriceDisplay(row.seat_price_quote, 'standard').checked || '-' }}<br />高级 {{ seatTypePriceDisplay(row.seat_price_quote, 'premium').checked || '-' }}</dd>
                     </template>
                    <dt>最近查询</dt><dd>{{ beijingTime(row.seat_price_quote.last_attempt_at) }}</dd>
                    <dt>账单周期时间</dt><dd>{{ workspaceBillingTime(row) }}</dd>
                    <dt>权益到期</dt><dd>{{ beijingTime(row.expires_at) }}</dd>
                  </dl>
                  <p v-if="row.seat_price_quote?.seat_price_basis" class="team-price-warning">{{ row.seat_price_quote.seat_price_basis }}</p>
                  <p v-if="seatPriceDisplay(row.seat_price_quote).warning" class="team-price-warning">{{ seatPriceDisplay(row.seat_price_quote).warning }}</p>
                </el-popover>
              </span>
            </div>
            <span v-if="row.seat_price_quote?.seat_price_mode === 'untyped' && row.seat_price_quote.untyped_preview" class="team-price-meta">统一增席原币 {{ seatPriceDisplay(row.seat_price_quote.untyped_preview).original }}</span>
            <span v-else-if="seatTypePriceDisplay(row.seat_price_quote, 'standard').converted || seatTypePriceDisplay(row.seat_price_quote, 'premium').converted" class="team-price-meta">标准 {{ seatTypePriceDisplay(row.seat_price_quote, 'standard').original }} · 高级 {{ seatTypePriceDisplay(row.seat_price_quote, 'premium').original }}</span>
             <span v-if="row.seat_price_quote?.seat_price_mode === 'untyped' && row.seat_price_quote.untyped_preview" class="team-price-meta">查询于 {{ seatPriceDisplay(row.seat_price_quote.untyped_preview).checked || '-' }}</span>
             <span v-else-if="seatTypePriceDisplay(row.seat_price_quote, 'standard').checked || seatTypePriceDisplay(row.seat_price_quote, 'premium').checked" class="team-price-meta">分别查于 {{ seatTypePriceDisplay(row.seat_price_quote, 'standard').checked || '-' }} / {{ seatTypePriceDisplay(row.seat_price_quote, 'premium').checked || '-' }}</span>
            <span v-if="row.seat_price_quote?.seat_price_basis" class="team-price-meta">{{ row.seat_price_quote.seat_price_basis }}</span>
             <span v-if="seatQuoteWarning(row.seat_price_quote)" class="team-price-warning" :title="seatQuoteWarning(row.seat_price_quote)">{{ row.seat_price_quote?.last_error ? '查询失败 · 保留上次报价' : seatQuoteWarning(row.seat_price_quote) }}</span>
          </div>
        </template>
        <template #cell-billing_period_ends_at="{ row }"><el-tooltip :content="`最近获取：${row.billing_checked_at ? beijingTime(row.billing_checked_at) : '未记录'}；权益截止：${row.expires_at ? beijingTime(row.expires_at) : '未获取'}`" placement="top"><div class="team-expiry-cell"><span>{{ workspaceBillingTime(row).split(' ')[0] }}</span><span>{{ workspaceBillingTime(row).split(' ')[1] || '' }}</span></div></el-tooltip></template>
        <template #cell-device_code_auth_enabled="{ row }"><el-tag :type="row.device_code_auth_enabled ? 'success' : 'info'" size="small">{{ row.device_code_auth_enabled ? '已开启' : '未开启' }}</el-tag></template>
        <template #cell-status="{ row }"><div v-if="['active','full'].includes(row.status)" class="team-seat-state"><el-tag :type="teamSeatDisplay(row).standardAvailable ? 'success' : 'info'" size="small">标准 {{ teamSeatDisplay(row).standardLabel }}</el-tag><el-tag :type="teamSeatDisplay(row).premiumAvailable ? 'success' : 'info'" size="small">高级 {{ teamSeatDisplay(row).premiumLabel }}</el-tag></div><el-tag v-else :type="['expired','banned','error'].includes(row.status) ? 'danger' : 'warning'" size="small">{{ statusOptions[row.status as keyof typeof statusOptions] || row.status }}</el-tag></template>
        <template #actions="{ row }"><el-tooltip content="查看成员"><el-button link type="primary" :icon="User" aria-label="查看成员" @click="showMembers(row)" /></el-tooltip><el-tooltip content="编辑工作区"><el-button link type="primary" :icon="Edit" aria-label="编辑工作区" @click="edit(row)" /></el-tooltip><el-dropdown @command="(command: string) => more(command, row)"><el-button text :icon="MoreFilled" aria-label="更多操作" /><template #dropdown><el-dropdown-menu><el-dropdown-item command="export">导出 JSON</el-dropdown-item><el-dropdown-item command="warranty-standard" :disabled="busy || teamEditValues(row).warranty_standard_enabled === null">{{ teamEditValues(row).warranty_standard_enabled ? '关闭标准质保' : '开启标准质保' }}</el-dropdown-item><el-dropdown-item command="warranty-premium" :disabled="busy || teamEditValues(row).warranty_premium_enabled === null">{{ teamEditValues(row).warranty_premium_enabled ? '关闭高级质保' : '开启高级质保' }}</el-dropdown-item><el-dropdown-item command="device">开启设备验证</el-dropdown-item><el-dropdown-item command="delete" divided>删除</el-dropdown-item></el-dropdown-menu></template></el-dropdown></template>
      </DataTable>
    </TablePanel>
    <el-drawer :model-value="!!membersTeam" :title="`成员 · ${membersTeam?.team_name || ''}`" size="min(1080px, 100vw)" @close="closeMembers" destroy-on-close>
      <div v-if="membersTeam" class="team-account-summary" aria-label="工作区账号详情"><div class="team-account-identity"><strong>{{ membersTeam.team_name || `工作区 #${membersTeam.id}` }}</strong><span>{{ membersTeam.email || '—' }}</span><small>Account ID：{{ membersTeam.account_id || '—' }}</small></div><el-tag class="team-warranty-tag" :type="teamWarrantyDisplay(membersTeam).tone"><el-icon><CircleCheck v-if="teamWarrantyDisplay(membersTeam).enabled === true" /><CircleClose v-else-if="teamWarrantyDisplay(membersTeam).enabled === false" /><Clock v-else /></el-icon>{{ teamWarrantyDisplay(membersTeam).label }}</el-tag></div>
      <div class="toolbar"><el-input v-model="membersFilter" placeholder="搜索成员邮箱" aria-label="搜索成员邮箱" class="search-input" clearable /><span class="spacer" /><span class="seat-sync-note">打开时及每分钟自动更新</span><el-button type="primary" @click="invite">邀请成员</el-button></div>
      <el-alert v-if="membersError" :title="membersError" type="error" :closable="false" />
      <DataTable :rows="visibleMembers" row-key="row_id" :loading="membersBusy" :columns="[col('email','成员邮箱',undefined,260),col('name','名称'),col('role','角色'),col('status','状态','status'),col('seat_type','席位','status')]" :operations-width="160">
        <template #cell-role="{ row }"><el-tag :type="memberRole(row.role).tone" size="small">{{ memberRole(row.role).label }}</el-tag></template>
        <template #cell-status="{ row }"><el-tag :type="memberState(row.status).tone" size="small">{{ memberState(row.status).label }}</el-tag></template>
        <template #cell-seat_type="{ row }"><el-tag :type="memberSeat(row.seat_type).tone" size="small">{{ memberSeat(row.seat_type).label }}</el-tag></template>
        <template #actions="{ row }"><el-button link type="primary" :disabled="!row.email" @click="viewMemberUsage(row)">使用记录</el-button><el-dropdown @command="(command: string) => memberAction(command, row)"><el-button :disabled="busy">管理</el-button><template #dropdown><el-dropdown-menu><template v-if="row.status !== 'pending' && row.status !== 'invited'"><el-dropdown-item command="standard">设为标准席位</el-dropdown-item><el-dropdown-item command="premium">设为高级席位</el-dropdown-item><el-dropdown-item command="delete" divided>移除成员</el-dropdown-item></template><el-dropdown-item v-else command="revoke">撤回邀请</el-dropdown-item></el-dropdown-menu></template></el-dropdown></template>
      </DataTable>
    </el-drawer>
    <FormDialog :spec="form" @close="form = null" @saved="saved" />
    <TeamOAuthDialog v-if="oauthOpen" @close="oauthOpen = false" @saved="saved" />
    <ResultDrawer :result="output" @close="output = null" />
  </section>
</template>
<style scoped>
.team-identity-cell { display: flex; flex-direction: column; align-items: flex-start; gap: 5px; }
.team-email { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.team-warranty-tag { flex-shrink: 0; font-weight: 600; }
.team-warranty-tag :deep(.el-tag__content) { display: inline-flex; align-items: center; gap: 4px; }
.team-account-summary { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: 14px; margin-bottom: 16px; border: 1px solid var(--el-border-color-lighter); border-radius: 8px; background: var(--el-fill-color-light); }
.team-account-identity { display: flex; flex-direction: column; gap: 4px; min-width: 0; overflow-wrap: anywhere; }
.team-account-identity small { color: var(--el-text-color-secondary); }
.team-seat-cell, .team-seat-state { display: flex; flex-direction: column; align-items: flex-start; }
.team-seat-state { gap: 3px; line-height: 18px; }
.team-seat-cell { gap: 1px; font-size: 11px; line-height: 15px; font-variant-numeric: tabular-nums; white-space: nowrap; }
.team-seat-line { display: flex; justify-content: space-between; gap: 12px; width: 100%; }
.team-seat-line strong { font-size: 12px; font-weight: 600; }
.team-seat-line > span, .team-seat-capacity { color: var(--el-text-color-secondary); }
.seat-available { color: var(--el-color-success); }
.seat-unavailable { color: var(--el-text-color-secondary); }
.seat-sync-warning { color: var(--el-color-warning); }
.seat-sync-note { font-size: 12px; color: var(--el-text-color-secondary); }
.team-expiry-cell { display: flex; flex-direction: column; gap: 1px; line-height: 17px; font-variant-numeric: tabular-nums; }
.team-price-cell { display: flex; flex-direction: column; gap: 3px; min-width: 0; font-variant-numeric: tabular-nums; }
.team-price-line { display: flex; align-items: center; justify-content: space-between; gap: 4px; min-height: 24px; }
.team-price-line strong { min-width: 0; overflow-wrap: anywhere; font-size: 13px; }
.team-price-types { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px; min-width: 0; }
.team-price-types span { display: inline-flex; align-items: baseline; gap: 4px; min-width: 0; overflow-wrap: anywhere; font-size: 12px; }
.team-price-types b { flex: 0 0 auto; color: var(--el-text-color-secondary); font-size: 11px; font-weight: 500; }
.team-price-line small, .team-price-meta { font-size: 11px; font-weight: 400; color: var(--el-text-color-secondary); line-height: 16px; overflow-wrap: anywhere; }
.team-price-actions { display: inline-flex; align-items: center; flex: 0 0 auto; }
.team-price-actions :deep(.el-button) { width: 26px; height: 26px; padding: 0; margin: 0; }
.team-price-details { display: grid; grid-template-columns: 78px minmax(0, 1fr); gap: 8px 12px; margin: 0; font-size: 12px; }
.team-price-details dt { color: var(--el-text-color-secondary); }
.team-price-details dd { margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.team-price-warning { color: var(--el-color-warning); font-size: 11px; line-height: 16px; overflow-wrap: anywhere; }
</style>
