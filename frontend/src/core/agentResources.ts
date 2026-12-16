import { Plus, Download } from '@element-plus/icons-vue'
import { post, request, download, type Row } from './api'
import { money } from './format.mjs'
import { number, optionalNumber, text, textarea, select } from './forms'
import { col, type Resource } from './resources'
import { productPurchaseView } from './productPurchase.mjs'
import { cdkRedemptionView } from './cdkRedemption.mjs'
import { purchaseForm } from './commerceV3'

const agentReceivedAnnouncements: Resource = {
  key: 'received', title: '收到的公告', url: '/agent/announcements', pageData: false, serverPaging: false,
  rows: data => data.announcements || [],
  columns: [col('title', '标题', undefined, 260), { key: 'source', label: '发布来源', format: row => row.source === 'platform' ? '平台' : '上级客户' }, col('markdown', '内容', undefined, 420), col('updated_at', '更新时间', 'time', 175), col('ends_at', '结束时间', 'time', 175)],
}
export const agentProducts: Resource = {
  key: 'products', title: '商品采购', url: '/agent/products', pageData: true, serverPaging: true, searchKey: false, size: 20,
  rows: d => d.products || [],
  columns: [col('name', '商品', undefined, 210), { key: 'sale_mode', label: '销售模式', format: row => row.sale_mode === 'reservation' ? '预约排队' : '即时销售' }, col('delivery_mode', '交付方式', 'status'), col('standard_price_minor', '平台价', 'money'), { key: 'price_minor', label: '我的价格', format: row => `${money(row.price_minor)} · ${row.price_label || '采购价'}` },
    { key: 'inventory_label', label: '当前资源', minWidth: 175, format: row => productPurchaseView(row).inventoryLabel },
    { key: 'purchase_label', label: '开卡额度', minWidth: 165, format: row => productPurchaseView(row).purchaseLabel }, col('valid_duration_label', '有效时长'), col('warranty_label', '质保'),
    col('timing_label', '计时规则', undefined, 260)],
  rowActions: [{ label: '采购 / 预约', show: row => productPurchaseView(row).allowed, form: row =>
    purchaseForm(row, productPurchaseView(row).reservation, productPurchaseView(row).limit) }],
}
export const agentOrders: Resource = {
  key: 'orders', title: '订单与卡密', url: '/agent/orders', pageData: true, serverPaging: true, size: 20, rows: d => d.orders || [], searchPlaceholder: '订单号 / 卡密 / 商品 / 客户',
  filters: [select('status', '支付状态', { paid: '已支付', partially_refunded: '部分退款', refunded: '已退款', cancelled: '已取消' })],
  columns: [col('order_no', '订单号', 'code', 175), { key: 'owner_name', label: '客户', minWidth: 180, format: row => row.is_own === true ? '我自己' : `${row.owner_name || '客户'} · ${row.owner_agent_no || '—'}` }, { key: 'product_name', label: '商品', minWidth: 200, format: row => row.items?.length ? row.items.map((item: Row) => `${item.product_name} × ${item.quantity}`).join('；') : row.product_name || '—' }, col('quantity', '数量'), col('amount_minor', '实付积分', 'money'),
    col('refunded_amount', '退款积分', 'money'), col('commission_net_amount', '我的返佣', 'money'), col('status_label', '交付状态', 'status'), { key: 'queue_position', label: '排队位置', format: row => row.queue_position ? `第 ${row.queue_position} 位（前面 ${row.queue_ahead || 0} 单）` : '—' }, col('payment_status_label', '支付状态'), col('created_at', '下单时间', 'time', 175)],
    rowActions: [{ label: '订单详情', detail: 'agent-order' }, { label: '取消预约并退款', show: row => row.is_own === true && row.can_cancel === true, confirm: '确认取消预约并全额退回余额？', run: row => post(`/agent/orders/${row.id}/cancel`, { reason: 'agent_cancelled' }) }, { label: '下载', icon: Download, show: row => row.is_own === true && row.can_download === true, run: async row => { await download(`/agent/orders/${row.id}/download?format=txt`, `${row.order_no}.txt`) } }],
}
export const agentFunds: Resource = {
  key: 'funds', title: '资金流水', url: '/agent/ledger', pageData: true, serverPaging: true, searchKey: false, size: 20, rows: d => d.ledger || [],
  rowKey: 'id',
  columns: [col('created_at', '时间', 'time', 175), col('type_label', '流水类型'), col('amount_minor', '变动积分', 'money'), col('balance_minor', '变动后积分', 'money'), col('reference_no', '关联记录', 'code', 170), col('description', '说明', undefined, 240)],
}
export const agentCdkRedemptions: Resource = {
  key: 'cdk-redemptions', title: 'CDK 兑换记录', url: '/agent/cdks/redemptions', searchKey: false, serverPaging: true, size: 50, query: values => ({ page: values.page, page_size: values.per_page }), rows: d => (d.items || []).map(cdkRedemptionView),
  columns: [col('id', '记录编号'), { key: 'purpose', label: '兑换内容', minWidth: 220, format: row => row.product ? row.product_name || `商品订单 #${row.order_id}` : `账户余额 ${money(row.amount_minor ?? row.balance_amount)}` }, col('label', '交付状态'), col('redeemed_at', '兑换时间', 'time', 175)],
  rowActions: [{ label: '查看凭证', show: row => !row.product, run: async row => {
    const latest = await request(`/agent/cdks/redemptions/${encodeURIComponent(row.id)}`)
    if (!latest.item) throw new Error('兑换记录暂不可用，请刷新后重试')
    return cdkRedemptionView({ ...latest.item, idempotent: true })
  } }, { label: '查询交付', show: row => row.product === true, run: async row => {
    const latest = await request(`/agent/cdks/redemptions/${encodeURIComponent(row.id)}`)
    const item = latest.item
    if (!item) throw new Error('兑换记录暂不可用，请刷新后重试')
    return cdkRedemptionView({ ...item, idempotent: true })
  } }],
}
export const agentSupport: Resource = {
  key: 'support', title: '售后', url: '/agent/support', pageData: true, serverPaging: true, searchKey: false, size: 20, rows: d => d.tickets || [],
  columns: [col('id', '工单 ID'), col('order_id', '订单 ID'), col('reason', '问题描述', undefined, 300), col('status', '状态', 'status'), col('resolution', '处理结果', undefined, 260), col('updated_at', '更新时间', 'time', 175)],
  actions: [{ label: '提交售后', icon: Plus, form: () => ({ title: '提交售后', fields: [{ ...optionalNumber('order_id', '订单 ID'), required: true }, text('code', '相关卡密 (可选)'), textarea('reason', '问题描述', true)], submit: v => post('/agent/support', v) }) }],
  rowActions: [
    { label: '补充资料', show: r => r.status === 'waiting_user', form: r => ({ title: `补充工单 #${r.id}`, fields: [textarea('reason', '补充内容', true)], submit: v => post(`/agent/support/${r.id}/reply`, v) }) },
    { label: '查看', run: async r => ({ lines: [`工单 #${r.id}`, `问题：${r.reason}`, `处理结果：${r.resolution || '尚未处理'}`] }) },
  ],
}
export const agentNetwork: Resource = {
  key: 'network', title: '直属客户', url: '/agent/network', pageData: true, serverPaging: true, size: 20,
  searchPlaceholder: '客户编号 / 名称 / 邮箱', rows: d => d.network || [], rowKey: 'agent_no',
  filters: [select('status', '账号状态', { active: '正常', disabled: '已禁用' })],
  columns: [col('agent_no', '客户编号', 'code'), col('display_name', '名称'), col('email', '邮箱', undefined, 240),
    col('balance_minor', '可用积分', 'money'), col('consumption_minor', '累计消费积分', 'money'),
    col('status', '状态', 'status'), col('commission_minor', '累计分润', 'money')],
}
export const agentInvites: Resource = {
  key: 'invites', title: '邀请码', url: '/agent/invites', pageData: true, serverPaging: true, searchKey: false, size: 20, rows: d => d.invite_codes || [],
  actionPlacement: 'summary',
  columns: [col('code', '邀请码', 'code', 320), col('status', '状态', 'status'), col('consumed_uses', '已注册'), col('reserved_uses', '待审核'), col('expires_at', '有效期'), col('created_at', '创建时间', 'time', 175)],
  actions: [{ label: '生成邀请码', icon: Plus, show: (_, d) => d.can_create === true, run: () => post('/agent/invites') }],
  rowActions: [
    { label: '复制', show: r => !!r.code, run: async r => { await navigator.clipboard.writeText(r.code); return { message: '已复制' } } },
    { label: '复制注册链接', show: r => !!r.code, run: async r => { const url = `${window.location.origin}/agent/register?invite_code=${encodeURIComponent(r.code)}`; await navigator.clipboard.writeText(url); return { message: '注册链接已复制' } } },
    { label: '禁用', show: r => r.can_disable, danger: true, confirm: '确定禁用此邀请码？', run: r => post(`/agent/invites/${r.id}/disable`) },
    { label: '替换历史邀请码', show: r => r.can_replace, confirm: '确定生成新邀请码并替换旧邀请码？', run: r => post(`/agent/invites/${r.id}/replace`) },
  ],
}
export const agentPricing: Resource = {
  key: 'pricing', title: '客户定价', url: '/agent/pricing', pageData: true, serverPaging: true, searchKey: false, size: 20, rows: d => d.pricing || [], rowKey: 'product_id',
  columns: [col('product_name', '商品', undefined, 220), col('standard_price_minor', '平台零售价', 'money'), { key: 'pickup_price_minor', label: '授权批发提货价', minWidth: 145, format: r => r.pickup_price_minor == null ? '不适用' : money(r.pickup_price_minor) }, col('agent_price_minor', '本人实际采购价', 'money'), col('outbound_rule', '分销成交规则', undefined, 340), col('product_updated_at', '商品更新时间', 'time', 175)],
  rowActions: [{ label: '设置加价', show: (_, d) => d.markup_disabled !== true, form: r => ({
    title: `客户定价 · ${r.product_name}`, fields: [
      { ...select('mode', '加价方式', { fixed: '固定积分', percent: '百分比' }, r.outbound_mode === 'percent' ? 'percent' : 'fixed'), segmented: true },
      { ...number('fixed_price_yuan', '固定加价积分', Number(r.outbound_markup_yuan || 0), 0), precision: 2, visible: v => v.mode === 'fixed' },
      { ...number('markup_percent', '百分比加价 (%)', Number(r.outbound_percent || 0), 0), precision: 2, visible: v => v.mode === 'percent' },
    ],
    submit: v => post('/agent/pricing', { product_id: r.product_id, mode: v.mode,
      ...(v.mode === 'percent' ? { markup_percent: v.markup_percent } : { fixed_price_yuan: v.fixed_price_yuan }) }),
  }) }, { label: '恢复默认价', show: (r, d) => d.markup_disabled !== true && r.has_product_override, confirm: '清除该商品加价，客户恢复按平台默认规则结算？', run: r => post(`/agent/pricing/${r.product_id}/inherit`) }],
}
export const agentBenefits: Resource = {
  key: 'benefits', title: '收益明细', url: '/agent/commerce/benefits', searchKey: false, serverPaging: true, size: 50,
  rows: data => data.items || [],
  columns: [col('order_id', '订单 ID'), { key: 'type', label: '收益类型', format: row => ({ commission: '渠道加价', referral_reward: '平台邀请奖', none: '无收益' } as Record<string, string>)[row.type] || row.type },
    col('amount_minor', '原始积分', 'money'), col('reversed_minor', '已冲回积分', 'money'), col('net_minor', '剩余积分', 'money'),
    { key: 'state', label: '状态', format: row => ({ pending: '待结算', held: '暂缓结算', posted: '已入账', reversed: '已冲回', none: '不产生收益' } as Record<string, string>)[row.state] || row.state },
    { key: 'reason', label: '原因', minWidth: 220, format: row => ({ NO_REFERRER: '没有直接邀请人', RATE_ZERO: '奖励比例为 0', ZERO_MARKUP: '未设置加价', ROUNDING_BELOW_CENT: '金额不足一分', PRODUCT_REFERRAL_DISABLED: '商品不参与邀请奖励', WHOLESALE_NOT_REWARDED: '内部批发不返邀请奖', CHANNEL_REFERRAL_DISABLED: '渠道交易不叠加邀请奖', BENEFICIARY_RESTRICTED: '收款账号暂不可用', WALLET_RECONCILIATION_REQUIRED: '收款钱包待核对，权益已保留' } as Record<string, string>)[row.reason] || row.reason || '—' },
    col('ready_at', '可结算时间', 'time', 175)],
}
export const agentGroups: Record<string, { title: string; resources: Resource[] }> = {
  '/': { title: '商品采购', resources: [agentProducts] },
  '/orders': { title: '订单与卡密', resources: [agentOrders] },
  '/funds': { title: '资金流水', resources: [agentFunds, agentBenefits] },
  '/recharge': { title: '积分充值', resources: [] },
  '/announcements': { title: '平台公告', resources: [agentReceivedAnnouncements] },
  '/support': { title: '售后', resources: [agentSupport] },
  '/network': { title: '分销中心', resources: [agentNetwork, agentInvites, agentPricing] },
  '/commerce': { title: '经营数据', resources: [] },
}
