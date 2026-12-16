<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Back, Download, Refresh } from '@element-plus/icons-vue'
import { safeReturnTo } from '../core/businessNavigation.mjs'
import { request, pageData, post, download, type Row } from '../core/api'
import { money, time, stateLabel } from '../core/format.mjs'
import DataTable from './DataTable.vue'
import AssetHistoryDrawer from './AssetHistoryDrawer.vue'
import TaskHistoryDrawer from './TaskHistoryDrawer.vue'
import AuditLogDetails from './AuditLogDetails.vue'
import { col } from '../core/resources'
import { productCardView, productWarrantyRows } from '../core/productWarranty.mjs'
const props = defineProps<{ detail: { type: string; id: number } | null }>()
const emit = defineEmits<{ close: []; changed: []; warranty: [code: string]; related: [detail: { type: string; id: number }] }>()
const router = useRouter()
const route = useRoute()
const returnTo = computed(() => safeReturnTo(route.query.returnTo))
const data = ref<Row>({})
const compactMedia = window.matchMedia('(max-width: 599px)')
const descriptionColumns = ref(compactMedia.matches ? 1 : 2)
const resizeDescriptions = () => { descriptionColumns.value = compactMedia.matches ? 1 : 2 }
compactMedia.addEventListener('change', resizeDescriptions)
onBeforeUnmount(() => compactMedia.removeEventListener('change', resizeDescriptions))
const assetId = ref<number | null>(null), taskKey = ref(''), taskOpen = ref(false)
const busy = ref(false)
const error = ref('')
const deliveryInput = ref(''), deliverySource = ref('inventory')
const downloadPage = ref(1)
let controller: AbortController | undefined
let seq = 0
const title = computed(() => ({ order: '订单详情', 'agent-order': '订单与卡密', agent: '会员详情', recharge: '未使用充值卡', audit: '操作日志详情',downloads:'JSON 下载记录', record: '使用记录详情', code: '卡密详情', product: '商品详情', application: '会员申请详情' }[props.detail?.type || ''] || '详情'))
const record = computed(() => data.value.record || {})
const card = computed(() => productCardView(data.value.card || {}))
const order = computed(() => data.value.order || {})
const allocations = computed(() => (order.value.items || []).flatMap((item: Row) => (item.allocations || []).map((r: Row) => productCardView({ ...r, product_id: item.product_id, product_name: item.product_name, unit_price: item.unit_price }))))
const deliveryItems = computed(() => (order.value.delivery_items || []).map(productCardView))
const hasMultiCards = computed(() => [...allocations.value, ...deliveryItems.value].some(row => row.policy_label === '多账号质保码'))
const cardColumns = computed(() => [col('redemption_code_id', '卡密 ID', undefined, 100), col('code', '卡密', 'code', 260), col('status', '状态', 'status'),
  col('quota_label', '兑换次数', undefined, 220), col('bindings_label', '绑定 / 上限', undefined, 130),
  col('timer_label', '计时状态', undefined, 230), ...(hasMultiCards.value ? [col('activation_label', '首次兑换截止', undefined, 220)] : []), col('release_at', '整卡到期时间', 'time', 175)])
async function load() {
  controller?.abort(); controller = new AbortController()
  const current = ++seq
  if (!props.detail) return
  const { type, id } = props.detail
  busy.value = true; error.value = ''
  try {
    const value = type === 'agent-order' ? await pageData(`/agent/orders/${id}`, {}, controller.signal) : await request(
      type === 'product' ? `/admin/card-products/${id}` : type === 'record' ? `/admin/records/${id}` : type === 'code' ? `/admin/codes/${id}/detail` : type === 'application' ? `/admin/agents/applications/${id}` : type === 'downloads' ? `/admin/deliveries/${id}/downloads?page=${downloadPage.value}` : type === 'order' ? `/admin/agent-orders/${id}` : type === 'agent' ? `/admin/agents/${id}` : type === 'recharge' ? `/admin/recharge-cards/batches/${id}/unused` : `/admin/operation-logs/api/${id}`, { signal: controller.signal })
    if (current === seq) data.value = value
  } catch (e: any) { if (current === seq && e.name !== 'AbortError') error.value = e.message } finally { if (current === seq) busy.value = false }
}
watch(() => props.detail, () => { data.value = {}; deliveryInput.value=''; deliverySource.value='inventory'; downloadPage.value=1; void load() }, { immediate: true })
onBeforeUnmount(() => { seq++; controller?.abort() })
async function action(url: string, message: string, payload: Row = {}) {
  if (busy.value) return
  try {
    await ElMessageBox.confirm(message, '确认操作', { type: 'warning', confirmButtonText: '确定', cancelButtonText: '取消' })
    busy.value = true
    const value = await post(url, payload)
    ElMessage.success(value.message || '操作完成')
    await load(); emit('changed')
  } catch (e: any) { if (!['cancel','close'].includes(e)) ElMessage.error(e.message) } finally { busy.value = false }
}
async function copyDelivery(value: string) {
  try { await navigator.clipboard.writeText(value); ElMessage.success('已复制') } catch { ElMessage.error('复制失败') }
}
async function downloadCodes(format: string) {
  try { await download(`/agent/orders/${props.detail!.id}/download?format=${format}`, `${order.value.order_no}.${format}`) } catch (e: any) { ElMessage.error(e.message) }
}
function openAgentOrders(orderId?: number) {
  if (props.detail?.type !== 'agent') return
  const query = { tab: 'orders', agent_id: String(props.detail.id), ...(orderId ? { order: String(orderId) } : {}) }
  navigate('/transactions', query)
}
const auditRecord = computed(() => data.value.item || data.value.log || data.value)
function navigate(path: string, query: Row) {
  void router.push({ path, query: { ...query, returnTo: safeReturnTo(route.fullPath) || undefined } })
}
</script>
<template>
  <el-drawer :model-value="!!detail" :title="title" size="min(1050px, 100vw)" @close="emit('close')" destroy-on-close>
    <div v-loading="busy">
      <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon /><div class="toolbar"><el-button v-if="returnTo" :icon="Back" @click="router.push(returnTo)">返回来源页面</el-button><span class="spacer" /><el-button :icon="Refresh" aria-label="刷新详情" @click="load" /></div>
      <template v-if="detail?.type === 'order' || detail?.type === 'agent-order'">
        <el-descriptions :column="2" border><el-descriptions-item label="订单号">{{ order.order_no }}</el-descriptions-item><el-descriptions-item label="状态">{{ order.status_label }}</el-descriptions-item><el-descriptions-item v-if="detail.type === 'order'" label="所属会员">{{ order.agent_name || '—' }}</el-descriptions-item><el-descriptions-item v-if="detail.type === 'order'" label="会员编号">{{ order.agent_no || '—' }}</el-descriptions-item><el-descriptions-item label="订单金额">{{ money(order.total_amount) }}</el-descriptions-item><el-descriptions-item label="已退款">{{ money(order.refunded_amount) }}</el-descriptions-item><el-descriptions-item label="分销加价收益">{{ money(order.markup_commission_net_amount) }}</el-descriptions-item><el-descriptions-item label="系统返佣">{{ money(order.referral_reward_net_amount) }}</el-descriptions-item><el-descriptions-item label="返佣合计">{{ money(order.commission_net_amount) }}</el-descriptions-item><el-descriptions-item label="返佣毛额">{{ money(order.commission_gross_amount) }}</el-descriptions-item><el-descriptions-item label="已冲回返佣">{{ money(order.commission_reversed_amount) }}</el-descriptions-item><el-descriptions-item label="创建时间">{{ time(order.created_at) }}</el-descriptions-item><el-descriptions-item label="支付状态">{{ order.payment_status_label }}</el-descriptions-item></el-descriptions>
        <el-alert v-if="order.fulfillment_note" :title="order.fulfillment_note" type="info" :closable="false" show-icon />
        <div v-if="detail.type === 'order' && order.agent_id" class="toolbar"><el-button @click="navigate('/agents', { tab: 'agents', detail: order.agent_id })">关联会员</el-button><el-button @click="navigate('/agents', { tab: 'adjustments', order_id: detail.id })">该订单调账明细</el-button></div>
        <DataTable v-if="detail.type === 'order' && !allocations.length && order.items?.length" :rows="order.items" :columns="[col('product_name','商品'),col('quantity','数量'),col('unit_price','单价','money'),col('line_total','金额','money')]">
          <template #cell-product_name="{ row }"><el-button link type="primary" @click="navigate('/catalog', { tab: 'products', detail: row.product_id })">{{ row.product_name }}</el-button></template>
        </DataTable>
        <el-alert v-if="hasMultiCards" title="换绑不续期；次数用完，已绑账号可用至到期。" type="info" :closable="false" />
        <div v-if="order.manual_deliveries?.length" class="manual-deliveries"><h3>交付内容</h3><div v-for="item in order.manual_deliveries" :key="item.id"><div class="toolbar"><span>库存 #{{ item.id }} · {{ time(item.delivered_at) }}</span><el-button v-if="item.content" link type="primary" @click="copyDelivery(item.content)">复制内容</el-button></div><pre v-if="item.content" class="manual-content">{{ item.content }}</pre><span v-else class="muted">已作废</span></div></div>
        <div v-if="detail.type === 'order' && order.product_type === 'manual' && order.can_manual_fulfill" class="manual-deliveries">
          <div class="toolbar"><h3>发货方式</h3><el-radio-group v-model="deliverySource"><el-radio-button value="inventory">从库存发货</el-radio-button><el-radio-button value="text">填写交付内容</el-radio-button></el-radio-group><el-button @click="navigate('/inventory', { product_id: order.items[0].product_id })">管理库存</el-button></div>
          <el-input v-if="deliverySource === 'text'" v-model="deliveryInput" type="textarea" :rows="6" aria-label="交付内容" placeholder="每份内容之间用单独一行 --- 分隔，份数需等于订单数量" />
        </div>
        <template v-if="detail.type === 'order'">
          <div class="toolbar"><span class="spacer" /><el-button v-if="order.can_manual_fulfill" type="primary" :disabled="busy" @click="action(`/admin/agent-orders/${detail.id}/manual-fulfill`, '确认发货此订单？', order.product_type === 'manual' && deliverySource === 'text' ? {content: deliveryInput.trim().split(/\n\s*---\s*\n/)} : {})">人工发货</el-button><el-button v-if="order.can_cancel" type="danger" plain :disabled="busy" @click="action(`/admin/agent-orders/${detail.id}/cancel`, '确认取消预约并将已付款退回会员余额？')">取消预约并退款</el-button><el-button v-else-if="order.can_refund_entire_order" type="danger" plain :disabled="busy" @click="action(`/admin/agent-orders/${detail.id}/refund`, '确认退款整笔订单并作废所有未兑换卡密？')">整单退款</el-button></div>
          <DataTable v-if="allocations.length" :rows="allocations" :columns="[...cardColumns, col('product_name', '商品')]">
            <template #cell-code="{ row }"><el-button link type="primary" class="mono" @click="navigate('/catalog', { tab: 'codes', detail: row.redemption_code_id })">{{ row.code }}</el-button></template>
            <template #cell-product_name="{ row }"><el-button link type="primary" @click="navigate('/catalog', { tab: 'products', detail: row.product_id })">{{ row.product_name }}</el-button></template>
            <template #actions="{ row }"><el-button v-for="asset in row.assets || []" :key="asset.id" link type="primary" :title="asset.email" @click="assetId=asset.id">成品详情</el-button><el-button v-if="row.refundable" type="danger" link :disabled="busy" @click="action(`/admin/agent-orders/${detail.id}/allocations/${row.id}/refund`, row.refund_requires_destroy ? '此卡已兑换，确认销毁卡密、清退成员并退款？' : '确认退回此卡金额并作废卡密？')">单卡退款</el-button><span v-else class="muted">不可退款</span></template>
          </DataTable>
        </template>
        <template v-else>
          <div class="toolbar"><span class="spacer" /><el-button v-if="order.can_cancel" type="danger" plain :disabled="busy" @click="action(`/agent/orders/${detail.id}/cancel`, '确认取消预约并退回余额？')">取消预约并退款</el-button><el-button v-if="order.codes?.length" :icon="Download" @click="downloadCodes('txt')">TXT</el-button><el-button v-if="order.codes?.length" :icon="Download" @click="downloadCodes('csv')">CSV</el-button></div>
          <DataTable :rows="deliveryItems" row-key="code" :columns="cardColumns">
            <template #actions="{ row }"><el-button v-if="row.can_self_refund" type="danger" link :disabled="busy" @click="action(`/agent/orders/${detail.id}/allocations/${row.allocation_id}/refund`, `确认退回此卡原采购金额 ${money(row.refund_amount_minor)}？退款后卡密作废，对应成长值与收益将一并扣回。`)">自助退款</el-button><el-tooltip v-else :content="row.self_refund_reason || '请联系管理员处理'"><span class="muted">管理员处理</span></el-tooltip></template>
          </DataTable>
        </template>
      </template>
      <template v-else-if="detail?.type === 'record' && record.id">
        <el-descriptions :column="2" border>
          <el-descriptions-item label="使用记录 ID"><strong>#{{ record.id }}</strong></el-descriptions-item>
          <el-descriptions-item label="内部 Team ID"><strong>{{ record.team_id ? `#${record.team_id}` : '未关联 Team' }}</strong></el-descriptions-item>
          <el-descriptions-item label="工作区名称">{{ record.team_name || '历史工作区名称未保留' }}</el-descriptions-item>
          <el-descriptions-item label="状态">{{ stateLabel(record.status) }}</el-descriptions-item>
          <el-descriptions-item label="兑换邮箱">{{ record.email }}</el-descriptions-item>
          <el-descriptions-item label="上游 Account ID"><span class="mono">{{ record.account_id || '未记录' }}</span></el-descriptions-item>
          <el-descriptions-item label="兑换码"><span class="mono">{{ record.code }}</span></el-descriptions-item>
          <el-descriptions-item label="卡密 ID">{{ record.redemption_code_id || '历史卡密已移除' }}</el-descriptions-item>
          <el-descriptions-item label="商品">{{ record.product_name || (record.product_id ? `历史商品 #${record.product_id}` : '独立卡密') }}</el-descriptions-item>
          <el-descriptions-item label="席位">{{ record.seat_type ? stateLabel(record.seat_type) : '未记录' }}</el-descriptions-item>
          <el-descriptions-item label="兑换时间">{{ time(record.redeemed_at) }}</el-descriptions-item>
          <el-descriptions-item label="使用到期时间">{{ time(record.usage_expires_at) }}</el-descriptions-item>
          <el-descriptions-item label="撤回时间">{{ time(record.revoked_at) }}</el-descriptions-item>
          <el-descriptions-item label="撤回原因">{{ record.revoke_reason || '—' }}</el-descriptions-item>
        </el-descriptions>
        <div class="toolbar">
          <el-button v-if="record.team_id" @click="navigate('/transactions', { tab: 'records', team_id: record.team_id })">查看该 Team 全部记录</el-button>
          <el-button v-if="record.redemption_code_id" @click="navigate('/catalog', { tab: 'codes', detail: record.redemption_code_id })">卡密详情</el-button>
          <el-button v-if="record.product_id" @click="navigate('/catalog', { tab: 'products', detail: record.product_id })">商品详情</el-button>
          <el-button v-if="record.order_id" type="primary" plain @click="navigate('/transactions', { tab: 'orders', order: record.order_id })">订单详情 · ORD-{{ String(record.order_id).padStart(8, '0') }}</el-button>
        </div>
      </template>
      <template v-else-if="detail?.type === 'code' && card.id">
        <el-descriptions :column="2" border>
          <el-descriptions-item label="卡密 ID">#{{ card.id }}</el-descriptions-item><el-descriptions-item label="兑换码"><span class="mono">{{ card.code }}</span></el-descriptions-item>
          <el-descriptions-item label="商品">{{ card.product_name }}</el-descriptions-item><el-descriptions-item label="卡密类型">{{ card.redemption_policy === 'multi_account' ? '多账号质保码' : '普通 / 原邮箱售后卡' }}</el-descriptions-item>
          <el-descriptions-item label="业务状态">{{ card.display_status_label || stateLabel(card.display_status) }}</el-descriptions-item><el-descriptions-item label="席位">{{ stateLabel(card.seat_type) }}</el-descriptions-item>
          <el-descriptions-item label="交付方式">{{ stateLabel(card.delivery_mode) }}</el-descriptions-item><el-descriptions-item label="兑换邮箱">{{ card.used_by_email || '尚未兑换' }}</el-descriptions-item>
          <el-descriptions-item label="绑定 / 上限">{{ card.bindings_label }}</el-descriptions-item><el-descriptions-item label="兑换次数">{{ card.quota_label }}</el-descriptions-item>
          <el-descriptions-item label="计时状态">{{ card.timer_label || card.timer_status_label }}</el-descriptions-item><el-descriptions-item :label="card.fixed_expires_at ? '统一到期' : '有效时长'">{{ card.fixed_expires_at ? time(card.fixed_expires_at) : (card.warranty?.warranty_duration_hours || card.valid_hours_after_redeem) ? `${card.warranty?.warranty_duration_hours || card.valid_hours_after_redeem} 小时` : '按系统规则' }}</el-descriptions-item>
          <el-descriptions-item v-if="card.redemption_policy !== 'multi_account'" label="原邮箱售后">{{ card.has_warranty ? `${card.warranty_hours || card.warranty_days * 24} 小时` : '未启用' }}</el-descriptions-item><el-descriptions-item v-if="card.has_warranty && card.redemption_policy !== 'multi_account'" label="质保到期">{{ time(card.warranty_expires_at) }}</el-descriptions-item>
          <el-descriptions-item label="创建时间">{{ time(card.created_at) }}</el-descriptions-item><el-descriptions-item label="首次兑换截止">{{ card.redemption_policy === 'multi_account' ? card.activation_label : time(card.expires_at) }}</el-descriptions-item>
          <el-descriptions-item label="使用到期时间">{{ time(card.redemption_policy === 'multi_account' ? card.warranty?.warranty_deadline : card.usage_expires_at) }}</el-descriptions-item>
          <el-descriptions-item label="内部 Team ID">{{ card.used_team_id || card.reservation_team_id || '未关联 Team' }}</el-descriptions-item>
        </el-descriptions>
        <div class="toolbar"><el-button v-if="card.product_id" @click="navigate('/catalog', { tab: 'products', detail: card.product_id })">商品详情</el-button><el-button v-if="card.redemption_policy === 'multi_account'" @click="emit('warranty', card.code)">绑定与销毁</el-button><el-button v-if="card.json_delivery_id" @click="emit('related', { type: 'downloads', id: card.json_delivery_id })">下载记录</el-button></div>
        <div class="toolbar"><h2 class="drawer-section-title">最近使用记录 · 共 {{ data.record_total }} 条</h2><span class="spacer" />
          <el-button @click="navigate('/transactions', { tab: 'records', redemption_code_id: card.id })">全部使用记录</el-button>
          <el-button v-if="card.agent_order_id" type="primary" plain @click="navigate('/transactions', { tab: 'orders', order: card.agent_order_id })">关联订单</el-button>
        </div>
        <DataTable :rows="data.records || []" :columns="[col('id','记录 ID'),col('team_id','内部 Team ID'),col('team_name','工作区名称',undefined,170),col('email','邮箱',undefined,230),col('status','状态','status'),col('redeemed_at','兑换时间','time',175)]">
          <template #actions="{ row }"><el-button link type="primary" @click="navigate('/transactions', { tab: 'records', record_id: row.id, detail: row.id })">详情</el-button></template>
        </DataTable>
      </template>
      <template v-else-if="detail?.type === 'product' && data.id">
        <el-descriptions :column="2" border>
          <el-descriptions-item label="商品 ID">#{{ data.id }}</el-descriptions-item><el-descriptions-item label="商品名称">{{ data.name }}</el-descriptions-item>
          <el-descriptions-item label="SKU"><span class="mono">{{ data.sku }}</span></el-descriptions-item><el-descriptions-item label="状态">{{ data.status_label }}</el-descriptions-item>
          <el-descriptions-item label="标准售价">{{ money(data.standard_price) }}</el-descriptions-item><el-descriptions-item label="卡密类型">{{ data.product_type === 'manual' ? '商品内容' : data.redemption_policy === 'multi_account' ? '多账号质保码' : '普通 / 原邮箱售后卡' }}</el-descriptions-item>
          <el-descriptions-item label="交付方式">{{ data.delivery_mode_label }}</el-descriptions-item><el-descriptions-item label="席位">{{ data.product_type === 'manual' ? '不适用' : data.seat_type_label }}</el-descriptions-item>
          <el-descriptions-item label="销售模式">{{ data.sale_mode === 'reservation' ? '预约排队' : '即时销售' }}</el-descriptions-item><el-descriptions-item label="席位分配">{{ data.seat_allocation_label }}</el-descriptions-item>
          <el-descriptions-item v-if="data.sale_mode === 'reservation'" label="预约履约">{{ data.fulfillment_mode === 'manual' ? '人工发货' : '自动发货' }}</el-descriptions-item><el-descriptions-item v-if="data.sale_mode === 'reservation'" label="履约触发">{{ data.fulfillment_trigger === 'admin_release' ? '管理员放行' : '资源补齐后' }}</el-descriptions-item>
          <template v-if="data.product_type !== 'manual' && data.redemption_policy !== 'multi_account'">
            <el-descriptions-item label="到期规则">{{ data.valid_duration_label }}</el-descriptions-item><el-descriptions-item v-if="!data.fixed_expires_at" label="首次兑换期限">{{ data.first_redeem_days || data.validity_days }} 天</el-descriptions-item>
            <el-descriptions-item label="原邮箱售后">{{ data.has_warranty ? `${data.warranty_hours} 小时` : '未启用' }}</el-descriptions-item><el-descriptions-item label="计时缓冲">{{ data.delivery_delay_minutes }} 分钟</el-descriptions-item>
          </template>
          <el-descriptions-item v-for="[label, value] in productWarrantyRows(data)" :key="label" :label="label">{{ value }}</el-descriptions-item>
          <el-descriptions-item v-if="data.delivery_mode === 'json'" label="库存目标">{{ data.inventory_min }} / {{ data.inventory_target }} / {{ data.inventory_max }}</el-descriptions-item>
          <el-descriptions-item label="更新时间">{{ time(data.updated_at) }}</el-descriptions-item>
        </el-descriptions>
        <div class="toolbar"><el-button type="primary" plain @click="navigate('/catalog', { tab: 'codes', product_id: data.id })">相关卡密</el-button><el-button @click="navigate('/transactions', { tab: 'orders', product_id: data.id })">相关订单</el-button><el-button @click="navigate('/transactions', { tab: 'records', product_id: data.id })">使用记录</el-button></div>
      </template>
      <template v-else-if="detail?.type === 'application' && data.application">
        <el-descriptions :column="2" border><el-descriptions-item v-for="(label, key) in { reference: '申请编号', account_id: '内部账号 ID', username: '用户名', display_name: '显示名称', email: '邮箱', contact_label: '联系方式类型', contact_value: '联系方式', invite_code_id: '邀请码 ID', status_label: '审核状态', reviewed_by: '审核人 ID', review_note: '审核意见' }" :key="key" :label="label">{{ data.application[key] ?? '—' }}</el-descriptions-item>
          <el-descriptions-item label="申请时间">{{ time(data.application.created_at) }}</el-descriptions-item><el-descriptions-item label="审核时间">{{ time(data.application.reviewed_at) }}</el-descriptions-item>
        </el-descriptions>
      </template>
      <template v-else-if="detail?.type === 'agent'">
        <el-descriptions v-if="data.agent" :column="descriptionColumns" border><el-descriptions-item v-for="(label, key) in { agent_no: '会员编号', username: '用户名', display_name: '显示名称', email: '邮箱', level_name: '等级', direct_parent_label: '上级', status_label: '状态', direct_descendant_count: '直属下级', balance_yuan: '可用积分', total_recharge_yuan: '累计充值积分', total_consumption_yuan: '累计采购积分', delete_blocker_label: '注销限制' }" :key="key" :label="label">{{ data.agent[key] ?? '-' }}</el-descriptions-item></el-descriptions>
        <div class="toolbar"><el-button @click="navigate('/agents', { tab: 'wallet', agent_id: detail.id })">资金流水</el-button><el-button @click="navigate('/agents', { tab: 'adjustments', agent_id: detail.id })">管理员调账明细</el-button><span class="spacer" /><el-button type="primary" plain @click="openAgentOrders()">查看该会员全部订单</el-button></div>
        <section v-if="data.refund_advice" class="refund-advice">
          <h3 class="drawer-section-title">余额退款建议</h3>
          <el-descriptions :column="descriptionColumns" border>
            <el-descriptions-item label="建议可退积分"><strong>{{ data.refund_advice.suggested_minor == null ? '需核对流水' : money(data.refund_advice.suggested_minor) }}</strong></el-descriptions-item>
            <el-descriptions-item label="剩余充值本金">{{ money(data.refund_advice.principal_minor) }}</el-descriptions-item>
            <el-descriptions-item label="返佣 / 加价余额（不退）">{{ money(data.refund_advice.earnings_minor) }}</el-descriptions-item>
            <el-descriptions-item label="来源未确认（不计入建议）">{{ money(data.refund_advice.unverified_minor) }}</el-descriptions-item>
            <el-descriptions-item label="待偿还欠款">{{ money(data.refund_advice.debt_minor) }}</el-descriptions-item>
            <el-descriptions-item label="核算时间">{{ time(data.refund_advice.checked_at) }}</el-descriptions-item>
          </el-descriptions>
          <p class="muted">{{ data.refund_advice.reason }}。建议金额只按剩余、可追溯到已支付在线充值订单的本金计算，并扣除待偿还佣金欠款；返佣和分销加价收益不是充值本金，不计入退款。</p>
          <div v-if="data.refund_advice.unverified_breakdown?.length" class="refund-source-breakdown">
            <strong>以下余额不计入建议退款：</strong>
            <div v-for="source in data.refund_advice.unverified_breakdown" :key="source.key">
              {{ source.label }} {{ money(source.amount_minor) }}：{{ source.reason }}
            </div>
          </div>
          <p class="muted">这只是管理员核算参考，不会自动退款；实际退款还需核对支付订单、退款路径和支付手续费。</p>
        </section>
        <h2 class="drawer-section-title">最近订单</h2>
        <DataTable :rows="data.recent_orders || []" :columns="[col('order_no','订单号','code',175),col('product_name','商品'),col('quantity','数量'),col('total_amount','金额','money'),col('status','状态','status'),col('created_at','下单时间','time',175)]">
          <template #cell-order_no="{ row }"><el-button link type="primary" class="mono" @click="openAgentOrders(row.id)">{{ row.order_no }}</el-button></template>
          <template #actions="{ row }"><el-button link type="primary" @click="openAgentOrders(row.id)">订单详情</el-button></template>
        </DataTable>
      </template>
      <DataTable v-else-if="detail?.type === 'recharge'" :rows="data.items || []" :columns="[col('id','卡片 ID'),col('amount','面额','money'),col('status','状态','status'),col('expires_at','到期时间','time',175)]">
        <template #actions="{ row }"><el-button type="danger" link :disabled="busy" @click="action(`/admin/recharge-cards/${row.id}/disable`, '禁用这张未使用的充值卡？')">禁用</el-button></template>
      </DataTable>
      <template v-else-if="detail?.type === 'audit'">
        <AuditLogDetails :record="auditRecord" />
      </template>
      <template v-else-if="detail?.type === 'downloads'">
        <el-alert v-if="data.historical_details_missing" title="历史下载明细未记录，次数和 IP 无法还原" type="info" :closable="false" />
        <el-descriptions :column="2" border><el-descriptions-item label="兑换 IP">{{ data.issued_ip || '未记录' }}</el-descriptions-item><el-descriptions-item label="兑换时间">{{ time(data.issued_at) }}</el-descriptions-item></el-descriptions>
        <DataTable :rows="data.rows || []" :total="data.total || 0" :page="downloadPage" :size="50" :columns="[col('requested_at','请求时间','time',175),col('ip','来源 IP',undefined,160),{key:'outcome',label:'结果',width:115,format:row=>({sent:'已返回文件',denied:'已拒绝',failed:'发送中断',prepared:'待确认'} as Row)[row.outcome] || row.outcome},col('http_status','HTTP 状态'),col('bytes_returned','返回字节数'),col('user_agent','客户端',undefined,230),col('message','原因',undefined,240)]" @page="downloadPage=$event; load()" />
      </template>
    </div>
  </el-drawer>
  <AssetHistoryDrawer :asset-id="assetId" @close="assetId=null" @task="key=>{taskKey=key;taskOpen=true}" @changed="load"/>
  <TaskHistoryDrawer :open="taskOpen" :initial-key="taskKey" @close="taskOpen=false" @changed="load"/>
</template>
