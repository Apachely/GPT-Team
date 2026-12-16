import { Plus, Download, Setting, Search, Delete } from '@element-plus/icons-vue'
import { request, post, download, type Row } from './api'
import { growthValue, money, idempotencyForPayload, codeEditValues, stateLabel } from './format.mjs'
import { number, optionalNumber, text, textarea, secret, toggle, select, inSection, type Field, type FormSpec } from './forms'
import { col, type Resource } from './resources'
import { multiWarrantyFields, multiWarrantyEdit } from './warrantyForms'
import { warrantyGenerationPayload, warrantyGenerationSummary } from './warranty.mjs'
import { warrantyView } from '../../../app/static/js/warranty-state.mjs'
import { auditLogPresentation } from './auditLogPresentation.mjs'
import { productWarrantyValues, productWarrantyPayload, productWarrantyFormSummary, isManualProduct, productFieldVisible, manualDeliveryLabel } from './productWarranty.mjs'
import { announcementResource } from './announcementResources'
import { distributionForm } from './commerceV3'

const states = (values: Record<string, string>) => select('status', '状态', values)
const price = (key: string, label: string, value = 0): Field => ({ ...number(key, label, value), precision: 2 })
const send = (title: string, url: string, fields: Field[], values: Row = {}, method = 'POST'): FormSpec => ({ title, fields, values, submit: data => post(url, data, { method }) })
const codeUrl = (row: Row, action: string) => `/admin/codes/${encodeURIComponent(row.code)}/${action}`
const multiCode = (row: Row) => row.redemption_policy === 'multi_account'
function ordinarySelection(rows: Row[]) {
  if (rows.some(multiCode)) throw new Error('多账号质保码请逐卡打开绑定与销毁页面，核对各账号实际影响后操作。')
  return rows.map(row => row.code)
}
const codeFields: Field[] = [
  ...inSection('有效期', [
  number('valid_hours_after_use', '兑换后有效时长 (小时，0 为关闭)', 0, 0, 8760),
  select('validity_start_mode', '计时方式', { redeem: '首次兑换后', generation: '创建完成后' }, 'redeem'),
  { ...number('timing_buffer_minutes', '计时缓冲 (分钟)', 0, 0, 10080), visible: v => v.validity_start_mode === 'generation' },
  ]),
  ...inSection('质保', [toggle('has_warranty', '启用质保'), { ...number('warranty_hours', '质保时长 (小时)', 720, 1, 87600), visible: v => v.has_warranty }]),
]
const productFields: Field[] = [
  ...inSection('商品信息', [
  text('name', '商品名称', true), price('standard_price_yuan', '平台价（积分）'),
  { ...select('pickup_mode', '提货基准', { discount: '平台价折扣', fixed: '固定积分' }, 'discount'), segmented: true },
  { ...number('pickup_discount_percent', '提货折扣 (%)', 90, 0.01, 100), precision: 2, visible: v => v.pickup_mode === 'discount', required: true },
  { ...optionalNumber('pickup_price_yuan', '基础提货价（积分）', 0), precision: 2, visible: v => v.pickup_mode === 'fixed' },
  { ...select('product_type', '商品类型', { team: 'Team 商品', manual: '手动商品' }, 'team'), help: 'Team 商品通过卡密兑换席位或账号；手动商品使用独立库存，由管理员确认发货。' },
  { ...select('redemption_policy', '卡密类型', { standard: '普通 / 原邮箱售后卡', multi_account: '多账号质保码' }, 'standard'), onChange: (value, values) => { if (value === 'multi_account') { values.delivery_mode = 'invite'; if (values.seat_allocation_mode === 'order') { values.warranty_start_mode = 'creation'; values.max_bindings = 1; values.delivery_delay_minutes = 0 } } } },
  { ...select('delivery_mode', '交付方式', { invite: '邮箱邀请', json: 'JSON 账号' }, 'invite'), disabledWhen: multiCode, help: '多账号质保商品仅支持邮箱邀请，不能选择 JSON 账号。' },
  select('status', '商品状态', { active: '上架', disabled: '下架' }, 'active'),
  ]),
  ...inSection('交付规则', [
  { ...select('manual_delivery_type', '交付内容', { manual_text: '文本内容 / 账号卡密', manual_file: '文件引用 / 下载地址' }, 'manual_text'), help: '先到「库存管理」录入内容，每条库存对应 1 件商品。采购后在订单详情确认发货。文件引用请填写可访问的下载地址。' },
  select('sale_mode', '销售模式', { instant: '即时销售', reservation: '预约排队' }, 'instant'),
  select('fulfillment_mode', '履约方式', { automatic: '自动履约', manual: '人工发货' }, 'automatic'),
  select('fulfillment_trigger', '履约触发', { resource_ready: '资源可用时', admin_release: '管理员放行', scheduled: '指定时间' }, 'resource_ready'),
  select('delivery_type', '交付类型', { cdk: 'CDK / 卡密', manual_text: '人工文本', manual_file: '人工文件' }, 'cdk'),
  select('seat_type', '席位类型', { standard: '标准席位', premium: '高级席位' }, 'standard'),
  { ...select('supply_mode', '供货方式', { instant: '即时生成', stock: '库存供货（当前不可采购）' }, 'instant'), disabled: true },
  { ...select('seat_allocation_mode', '席位分配', { redeem: '兑换成功时占用', order: '下单锁位并开始计时' }, 'redeem'), help: '兑换模式开卡不锁位；多账号质保下单锁位须立即计时、同时绑定 1 个账号。仅影响以后新卡。', onChange: (value, values) => { if (value === 'order' && multiCode(values)) { values.warranty_start_mode = 'creation'; values.max_bindings = 1; values.delivery_delay_minutes = 0 } } },
  { ...number('delivery_delay_minutes', '下单计时缓冲 (分钟)', 0, 0, 10080), visible: v => v.expiry_mode !== 'fixed' && !multiCode(v) && v.seat_allocation_mode === 'order' },
  ]),
  ...inSection('到期规则', [
    { ...select('expiry_mode', '有效期模式', { duration: '按时长', fixed: '统一到期' }, 'duration'), segmented: true },
    { key: 'fixed_expires_at', label: '统一到期（北京时间）', type: 'datetime', required: true, wide: true, visible: v => v.expiry_mode === 'fixed' },
  ]),
  ...inSection('有效期与质保', [
  { ...number('valid_hours_after_redeem', '有效时长 (小时)', 720, 1, 8760), visible: v => v.expiry_mode !== 'fixed' },
  { ...number('redeem_deadline_days', '首次兑换期限 (天)', 30, 1, 3650), visible: v => v.expiry_mode !== 'fixed' },
  toggle('has_warranty', '启用质保'), { ...number('warranty_hours', '质保时长 (小时)', 720, 1, 87600), visible: v => v.has_warranty && v.expiry_mode !== 'fixed' },
  ]).map(field => ({ ...field, visible: (v: Row) => !multiCode(v) && (!field.visible || field.visible(v)) })),
  ...multiWarrantyFields(true).map(field => ['warranty_start_mode', 'max_bindings'].includes(field.key) ? { ...field, disabledWhen: (v: Row) => v.seat_allocation_mode === 'order', help: field.key === 'max_bindings' ? '下单锁位质保卡每卡锁定 1 个席位，可在次数内按需换绑。' : '下单锁位质保卡开卡成功即开始计时，未兑换也计时。' } : field),
  ...inSection('库存目标', ['min','target','max'].map((key, i) => ({ ...number(`inventory_${key}`, ['最低库存','目标库存','最高库存'][i]!, 0), visible: (v: Row) => !multiCode(v) && v.delivery_mode === 'json' }))),
  ...inSection('可售库存与母号空间', [
    { ...select('sellable_inventory_mode', '可售库存模式', { auto: '自动读取', manual: '手动设置' }, 'auto'), segmented: true },
    { ...number('sellable_inventory_limit', '可售总量上限（含已售）', 0, 0, 1000000), required: true, visible: v => v.sellable_inventory_mode === 'manual' },
    { ...select('workspace_scope', '可用母号空间', { all: '全部可用 Team', selected: '指定母号 Team' }, 'all'), visible: v => !isManualProduct(v) && v.delivery_mode !== 'json', segmented: true },
    { key: 'workspace_team_ids', label: '母号 Team', type: 'select', multiple: true, default: [], required: true, wide: true,
      visible: v => !isManualProduct(v) && v.delivery_mode !== 'json' && v.workspace_scope === 'selected' },
  ]),
  ...inSection('会员与收益', [
    toggle('qualify_consumption', '计入本人履约净消费', true),
    toggle('referral_enabled', '参与平台邀请奖励', true),
    toggle('inherit_referral', '邀请比例使用全局设置', true),
    { ...price('referral_percent', '本商品邀请奖励比例 (%)'), max: 100, visible: v => !v.inherit_referral },
    number('settlement_delay_hours', '收益结算等待 (小时)', 0, 0, 2160),
  ]),
].map(field => ({ ...field, visible: (values: Row) => productFieldVisible(field.key, values) && (!field.visible || field.visible(values)) }))
const productForm = async (item?: Row): Promise<FormSpec> => {
  const teams = await request('/admin/card-products/team-options')
  const teamOptions = (teams.items || []).map((team: Row) => ({ label: team.label, value: team.id }))
  for (const id of item?.workspace_team_ids || []) {
    if (!teamOptions.some((option: Row) => option.value === id)) teamOptions.push({ label: `Team #${id}（已不可用）`, value: id })
  }
  return { title: item ? '编辑商品' : '新增商品', fields: productFields.map(field => field.key === 'workspace_team_ids' ? { ...field, options: teamOptions } : field),
  values: item ? { ...productWarrantyValues(item), pickup_price_yuan: item.pickup_price_is_default || item.pickup_price == null ? undefined : Number(item.pickup_price) / 100,
    workspace_scope: item.workspace_team_ids?.length ? 'selected' : 'all',
    pickup_mode: item.metadata?.pickup_discount_bps != null || item.pickup_price_is_default ? 'discount' : 'fixed',
    pickup_discount_percent: Number(item.metadata?.pickup_discount_bps ?? 9000) / 100,
    qualify_consumption: item.metadata?.qualify_consumption !== false, referral_enabled: item.metadata?.referral_enabled !== false,
    inherit_referral: item.metadata?.referral_reward_bps == null, referral_percent: Number(item.metadata?.referral_reward_bps || 0) / 100,
    settlement_delay_hours: item.metadata?.settlement_delay_hours || 0 } : {},
  summary: values => {
    const platform = Number(values.standard_price_yuan || 0)
    const pickup = values.pickup_mode === 'discount' ? Math.round(platform * Number(values.pickup_discount_percent || 0)) / 100 :
      values.pickup_price_yuan == null || values.pickup_price_yuan === '' ? Math.ceil(Math.round(platform * 100) * 0.9) / 100 : Number(values.pickup_price_yuan)
    const ratio = platform > 0 ? `（平台价的 ${Number((pickup / platform * 100).toFixed(2))}%）` : ''
    return `平台价 ${money(Math.round(platform * 100))}；基础提货价 ${money(Math.round(pickup * 100))}${ratio}。分销提货另享本人会员折扣。${productWarrantyFormSummary(values, !!item)}`
  },
  submit: values => {
    const { qualify_consumption, referral_enabled, inherit_referral, referral_percent, settlement_delay_hours, pickup_mode, pickup_discount_percent, workspace_scope, workspace_team_ids, ...product } = values
    if (!isManualProduct(values) && values.delivery_mode !== 'json' && workspace_scope === 'selected' && !workspace_team_ids?.length) throw new Error('请选择至少一个母号 Team')
    if (!isManualProduct(values) && values.delivery_mode !== 'json') {
      const policy = { ...(item?.workspace_policy || {}) }
      delete policy.team_ids
      product.workspace_policy = workspace_scope === 'selected' ? { ...policy, team_ids: workspace_team_ids } : policy
    }
    const metadata: Row = { ...(item?.metadata || {}), qualify_consumption, referral_enabled, settlement_delay_hours }
    if (inherit_referral) delete metadata.referral_reward_bps
    else metadata.referral_reward_bps = Math.round(Number(referral_percent || 0) * 100)
    if (pickup_mode === 'discount') metadata.pickup_discount_bps = Math.round(Number(pickup_discount_percent) * 100)
    else delete metadata.pickup_discount_bps
    return post(item ? `/admin/card-products/${item.id}` : '/admin/card-products', productWarrantyPayload({ ...product, metadata, pickup_price_yuan: pickup_mode === 'discount' ? '' : values.pickup_price_yuan ?? '' }), { method: item ? 'PATCH' : 'POST' })
  },
  }
}
const levelFields = [text('name', '权益名称', true), { ...price('discount_percent', '会员折扣比例 (%)', 100), min: 0.01, max: 100 },
  price('consumption_threshold_yuan', '成长值门槛'), toggle('enabled', '启用', true)]

export const products: Resource = {
  key: 'products', title: '商品', url: '/admin/card-products', searchFields: ['name', 'sku'], operationsWidth: 136, columns: [
    col('name', '商品名称', undefined, 180),
    { key: 'delivery_mode', label: '交付方式', minWidth: 105, format: row => isManualProduct(row) ? `人工 · ${manualDeliveryLabel(row)}` : row.delivery_mode_label || (row.delivery_mode === 'json' ? 'JSON 账号' : '邮箱邀请') },
    col('standard_price', '平台价', 'money', 112), { key: 'pickup_price', label: '提货价', minWidth: 112, format: row => row.pickup_price == null ? '平台价的 90%' : money(row.pickup_price) },
    { key: 'sales_quantity', label: '销量', width: 70 },
    { key: 'sellable_inventory', label: '可售卡密库存', minWidth: 135, format: row => `${row.sellable_inventory ?? '-'} · ${row.sellable_inventory_mode === 'manual' ? '手动' : '自动'}` },
    { key: 'workspace_policy_label', label: '可用母号空间', minWidth: 150, format: row => isManualProduct(row) || row.delivery_mode === 'json' ? '不适用' : row.workspace_policy_label || '全部可用 Team' },
    { key: 'seat_type', label: '席位类型', type: 'status', width: 104,
      statusTone: row => isManualProduct(row) ? 'info' : row.seat_type === 'premium' ? 'warning' : row.seat_type === 'standard' ? 'primary' : 'info',
      format: row => isManualProduct(row) ? '不适用' : row.seat_type === 'premium' ? '高级席位' : row.seat_type === 'standard' ? '标准席位' : '未记录' },
    { key: 'seat_allocation_label', label: '席位分配', minWidth: 112, format: row => isManualProduct(row) ? '不占用席位' : row.delivery_mode === 'json' ? '下单预留账号' : row.seat_allocation_label },
    { key: 'valid_duration_label', label: '到期规则', minWidth: 235, format: row => isManualProduct(row) ? '不适用' : row.valid_duration_label },
    { key: 'status', label: '状态', type: 'status', width: 76 },
  ],
  filters: [states({ active: '上架', disabled: '下架' })],
  actions: [{ label: '新增商品', icon: Plus, form: () => productForm() }],
  rowActions: [
    { label: '编辑', form: async row => {
      const item = await request(`/admin/card-products/${row.id}`)
      return productForm(item)
    } },
    { label: '下架', show: row => row.status === 'active', run: row => post(`/admin/card-products/${row.id}/toggle`) },
    { label: '上架', show: row => row.status !== 'active', run: row => post(`/admin/card-products/${row.id}/toggle`) },
    { label: '删除', danger: true, confirm: '确定删除商品？已有关联记录的商品由系统保留。', run: row => post(`/admin/card-products/${row.id}`, {}, { method: 'DELETE' }) },
  ],
}
export const manualInventory: Resource = {
  key: 'manual-inventory', title: '手动商品库存', url: '/admin/manual-inventory', serverPaging: true,
  filters: [select('status', '库存状态', { in_stock: '在库', reserved: '已预留', delivered: '已交付', voided: '已作废' }), optionalNumber('product_id', '商品 ID')],
  columns: [col('product_name', '商品', undefined, 230), col('product_sku', 'SKU', 'code', 170), col('payload_kind', '内容类型', 'status'), col('status', '库存状态', 'status'), col('note', '备注', undefined, 260), col('created_at', '录入时间', 'time', 175)],
  actions: [{ label: '补充库存', icon: Plus, form: async () => {
    const catalog = await request('/admin/card-products?status=active')
    const manual = catalog.items.filter((p: Row) => p.product_type === 'manual')
    return { title: '补充手动商品库存', fields: [
      { key: 'product_id', label: '手动商品', type: 'select', required: true, options: manual.map((p: Row) => ({ label: `${p.name} (${p.sku})`, value: p.id })) },
      select('payload_kind', '内容类型', { text: '文本', file: '文件引用' }, 'text'),
      textarea('content', '库存内容（每行一条）', true), textarea('note', '备注'),
    ], summary: () => '库存内容会加密保存；列表不会回显明文。每次最多录入 1000 条。', submit: v => post('/admin/manual-inventory', v) }
  } }],
  rowActions: [{ label: '作废', danger: true, show: row => row.status === 'in_stock', confirm: '确定作废这条库存？作废后不能恢复。', run: row => post(`/admin/manual-inventory/${row.id}/void`) }],
}
export const codes: Resource = {
  key: 'codes', title: '卡密', url: '/admin/codes', pageData: true, serverPaging: true, searchKey: 'search', rowKey: 'code',
  rows: d => (d.codes || []).map((r: Row) => { const view = multiCode(r) ? warrantyView(r.warranty || r) : null; return { ...r,
    product_name: multiCode(r) ? '多账号质保码' : (d.card_products || []).find((p: Row) => p.id === r.product_id)?.name || '独立卡密',
    binding_summary: view ? `${view.bindingCount}/${view.maximum}` : '—', redemption_summary: view?.quotaText || '—',
    team_label: r.used_team_id ? `Team #${r.used_team_id}${r.used_team_name ? ` · ${r.used_team_name}` : ''}` : r.reservation_team_id ? `预留 Team #${r.reservation_team_id}` : '未兑换',
    usage_expires_at: multiCode(r) ? (r.warranty || r).warranty_deadline : r.usage_expires_at,
  } }),
  filters: [text('product_id', '商品 ID'), select('status_filter', '状态', { unused: '未使用', used: '已使用', warranty_active: '质保中', expired: '已过期', refunded: '已退款', destroyed: '已销毁' })],
  columns: [col('code', '兑换码', 'code', 300), col('product_name', '商品', undefined, 170), col('team_label', '所属 Team', undefined, 210), col('delivery_mode', '交付方式', 'status'),
    col('display_status', '状态', 'status'), col('used_by_email', '兑换邮箱', undefined, 220), col('has_warranty', '质保', 'boolean'),
    col('binding_summary', '绑定/上限'), col('redemption_summary', '可用兑换次数', undefined, 200),
    col('created_at', '创建时间', 'time', 175), col('usage_expires_at', '到期时间', 'time', 175)],
  actions: [
    { label: '生成卡密', icon: Plus, form: async () => {
      const catalog = await request('/admin/card-products?status=active')
      const fields: Field[] = [
        select('redemption_policy', '卡密类型', { standard: '普通 / 原邮箱售后卡', multi_account: '多账号质保码' }, 'standard'),
        { key: 'product_id', label: '关联商品', type: 'select', default: '', visible: v => v.redemption_policy !== 'multi_account', help: '此处关联普通 Team 商品。手动商品请使用库存管理；独立多账号质保码请选择上方对应卡密类型。', options: [{ label: '独立卡密', value: '' }, ...catalog.items.filter((p: Row) => !isManualProduct(p) && p.redemption_policy !== 'multi_account').map((p: Row) => ({ label: `${p.name} (${p.delivery_mode})`, value: p.id }))] },
        select('type', '生成方式', { batch: '批量生成', single: '单个生成' }, 'batch'),
        { ...number('count', '生成卡密数量', 1, 1, 1000), visible: v => v.type === 'batch' },
        { ...text('code', '自定义兑换码'), visible: v => v.type === 'single', placeholder: '留空自动生成随机兑换码' },
        { ...select('delivery_mode', '交付方式', { invite: '邮箱邀请', json: 'JSON 账号' }, 'invite'), visible: v => v.redemption_policy !== 'multi_account' },
        select('seat_type', '席位类型', { standard: '标准席位', premium: '高级席位' }, 'standard'),
        { ...number('expires_days', '首次兑换期限 (天)', 30, 1, 3650), visible: v => v.redemption_policy !== 'multi_account' },
        ...codeFields.map(field => ({ ...field, visible: (v: Row) => v.redemption_policy !== 'multi_account' && (!field.visible || field.visible(v)) })),
        ...multiWarrantyFields(),
      ]
      return { title: '生成卡密', fields, submitLabel: '生成', summary: warrantyGenerationSummary, submit: values => post('/admin/codes/generate', warrantyGenerationPayload({ ...values, product_id: values.product_id || undefined, code: values.code || undefined })) }
    } },
    { label: '导出', icon: Download, run: async () => { await download('/admin/codes/export', 'codes.xlsx') } },
    { label: '检查无效卡密', icon: Search, run: () => request('/admin/codes/invalid/scan') },
    { label: '清理无效卡密', icon: Delete, danger: true, form: () => ({
      title: '清理无效卡密', fields: [textarea('codes', '待清理兑换码 (每行一条)', true)], submit: v => post('/admin/codes/invalid/cleanup', { codes: v.codes.split(/\r?\n/).map((s: string) => s.trim()).filter(Boolean) }),
    }) },
  ],
  rowActions: [
    { label: '编辑', show: row => multiCode(row) || !row.fixed_expires_at, form: row => multiCode(row) ? multiWarrantyEdit(row) : send('编辑卡密', codeUrl(row, 'update'), codeFields, codeEditValues(row)) },
    { label: '绑定与销毁', show: multiCode, warranty: true },
    { label: '关联订单 / 退款', show:row=>!!row.agent_order_id,detail:'order',detailId:row=>row.agent_order_id },
    { label: '下载记录', show: row => row.delivery_mode === 'json' && !!row.json_delivery_id, detail: 'downloads', detailId: row => row.json_delivery_id },
    { label: '处理说明',run:async row=>({lines:[row.delete_action_reason || '可按当前状态编辑或销毁',row.destroy_action_reason || '操作前会再次校验当前业务状态']}) },
    { label: '复制', run: async row => { await navigator.clipboard.writeText(row.code); return { message: '已复制' } } },
    { label: '销毁', danger: true, show: row => !multiCode(row) && row.can_destroy, confirm: '确定销毁此卡密并结束对应权益？此操作不能撤销。', run: row => post(codeUrl(row, 'destroy')) },
    { label: '删除 / 归档', danger: true, show: row => !multiCode(row) && row.can_delete, confirm: '确定删除或归档此卡密？有关联历史的卡密按原有规则归档。', run: row => post(codeUrl(row, 'delete')) },
    { label: '修复使用记录', show: row => !multiCode(row) && row.delivery_mode === 'invite', confirm: '核验并修复此卡密的使用记录？', run: row => post(codeUrl(row, 'repair-usage-record')) },
    { label: '恢复撤回记录', show: row => !multiCode(row) && row.delivery_mode === 'invite', form: row => ({ title: '恢复撤回记录', fields: [{ ...optionalNumber('team_id', '原工作区 ID'), required: true }], submit: v => post(`${codeUrl(row, 'restore-revoked-record')}?team_id=${v.team_id}`) }) },
  ],
  batch: [
    { label: '批量修改', form: (row) => { const codes = ordinarySelection(row.selection); return { title: `修改 ${codes.length} 条卡密`, fields: codeFields, submit: v => post('/admin/codes/bulk-update', { ...v, codes }) } } },
    { label: '批量删除', confirm: '确定删除选中的卡密？已使用或有关联记录的卡密由系统校验。', run: (_, data) => post('/admin/codes/batch-delete', { codes: ordinarySelection(data.selection) }) },
    { label: '批量销毁', confirm: '确定销毁选中卡密并结束对应权益？此操作不能撤销。', run: (_, data) => post('/admin/codes/batch-destroy', { codes: ordinarySelection(data.selection) }) },
  ],
}
export const orders: Resource = {
  key: 'orders', title: '订单', url: '/admin/agent-orders', serverPaging: true,
  searchPlaceholder: '订单号 / 客户编号、名称、邮箱 / 卡密 / 商品',
  filters: [text('agent_id', '会员账号 ID'), text('product_id', '商品 ID'), states({ paid: '已支付', refunded: '已退款', pending: '待处理', cancelled: '已取消' }), select('fulfillment_status', '履约状态', { queued: '排队中', fulfilling: '处理中', fulfilled: '已交付', manual_review: '待人工处理', cancelled: '已取消' })],
  columns: [col('order_no', '订单号', 'code', 175), col('agent_no', '客户编号', 'code', 175), col('agent_name', '客户'), col('product_name', '商品', undefined, 200),
    col('total_amount', '订单积分', 'money'), col('refunded_amount', '退款积分', 'money'), col('markup_commission_net_amount', '分销加价', 'money'), col('referral_reward_net_amount', '系统返佣', 'money'), { ...col('fulfillment_status', '履约状态', 'status'), format: row => row.fulfillment_status === 'queued' ? '排队中' : row.fulfillment_status_label || stateLabel(row.fulfillment_status) }, col('status', '订单状态', 'status'),
    col('payment_status_label', '支付状态', 'status'), col('created_at', '下单时间', 'time', 175)],
  rowActions: [{ label: '订单详情', detail: 'order' }],
}
export const deliveries: Resource = {
  key: 'deliveries', title: '交付记录', url: '/admin/deliveries', pageData: true, serverPaging: true,
  filters: [select('mode', '交付方式', { invite: '邮箱邀请', json: 'JSON 账号' })], rows: d => (d.rows || []).map((r: Row) => ({ ...r, key: `${r.mode}-${r.id}` })), rowKey: 'key',
  columns: [col('email', '交付邮箱', undefined, 210), col('code', '兑换码', 'code', 200), col('mode', '交付方式', 'status'), col('status', '领取状态', 'status'), col('download_count', '下载次数'), col('last_download_ip', '最近下载 IP', undefined, 160), col('last_download_at', '最近下载时间', 'time', 175), col('issued_ip', '兑换 IP',undefined,150), col('created_at', '分配时间', 'time', 175)],
  rowActions: [{ label:'下载记录',detail:'downloads',show:row=>row.mode==='json' },{ label:'关联订单 / 退款',show:row=>!!row.order_id,detail:'order',detailId:row=>row.order_id },{label:'补发下载入口',show:row=>row.mode==='json' && ['pending','delivered'].includes(row.status),form:row=>send('补发下载入口',`/admin/deliveries/${row.id}/reissue`,[textarea('reason','补发原因',true)])}],
}
export const support: Resource = {
  key: 'support', title: '售后', url: '/admin/support', pageData: true, serverPaging: true,
  filters: [select('state', '状态', { pending: '待处理', reviewing: '处理中', waiting_user: '待补充', replaced: '已替换', rejected: '已驳回', closed: '已关闭' })],
  rows: d => (d.tickets || []).map(([ticket, code]: [Row, string]) => ({ ...ticket, code })),
  columns: [col('id', '工单 ID'), col('order_id', '订单 ID'), col('code', '卡密', 'code', 260), col('reason', '问题描述', undefined, 270), col('status', '状态', 'status'), col('resolution', '处理结果', undefined, 230), col('updated_at', '更新时间', 'time', 175)],
  rowActions: [{ label: '处理', show: row => !['closed','replaced','rejected'].includes(row.status), form: row => ({
    title: `处理工单 #${row.id}`, columns: 1, fields: [{ ...textarea('reason', '问题描述'), disabled: true }, select('status', '处理状态', { reviewing: '处理中', waiting_user: '待用户补充', rejected: '驳回', closed: '关闭' }, 'reviewing'), textarea('resolution', '处理结果', true)],
    values: { reason: row.reason, resolution: row.resolution, status: row.status === 'pending' ? 'reviewing' : row.status },
    submit: ({ reason, ...v }) => post(`/admin/support/${row.id}`, { ...v, expected_status: row.status, expected_updated_at: row.updated_at }),
  }) }, { label: '查看', run: async row => ({ lines: [`工单 #${row.id}`, `问题：${row.reason}`, `处理结果：${row.resolution || '尚未处理'}`] }) }],
}
export const records: Resource = {
  key: 'records', title: '使用记录', url: '/admin/records', pageData: true, serverPaging: true, searchKey: 'email', rows: d => d.records || [],
  filters: [text('code', '兑换码'), text('redemption_code_id', '卡密 ID'), text('product_id', '商品 ID'), text('record_id', '记录 ID'), text('team_id', '工作区 ID'), text('start_date', '开始日期 YYYY-MM-DD'), text('end_date', '结束日期 YYYY-MM-DD')],
  columns: [col('email', '邮箱', undefined, 240), col('code', '兑换码', 'code', 290), col('team_name', '工作区'), col('status', '状态', 'status'), col('redeemed_at', '兑换时间', 'time', 175), col('revoke_reason', '撤回原因', undefined, 200)],
  rowActions: [{ label: '详情', detail: 'record' }, { label: '撤回', danger: true, show: row => row.status === 'active', confirm: '确定撤回此使用记录？系统将按既有规则处理成员及卡密。', run: row => post(`/admin/records/${row.id}/withdraw`) }],
}
export const agents: Resource = {
  key: 'agents', title: '客户', url: '/admin/agents', serverPaging: true,
  filters: [states({ active: '正常', disabled: '停用', pending: '待激活', deleted: '注销' })],
  columns: [col('agent_no', '客户编号', 'code', 150), col('display_name', '客户名称'), col('email', '邮箱', undefined, 240), col('customer_type_label', '客户类型'), col('distribution_status_label', '分销状态', 'status'), col('level_name', '当前等级'), { key: 'discount_bps', label: '当前折扣', width: 110, format: row => row.discount_bps == null ? '-' : `${Number(row.discount_bps) / 100}%` }, col('direct_customer_count', '直属客户数'), col('balance_minor', '可用积分', 'money'), col('status', '状态', 'status'), col('created_at', '创建时间', 'time', 175)],
  actions: [{ label: '新增客户', icon: Plus, form: () => send('新增客户', '/admin/agents', [text('username', '用户名', true), text('display_name', '显示名称'), text('email', '邮箱', true), secret('password', '初始密码 (至少 8 位)', true), optionalNumber('billing_parent_id', '上级客户 ID')]) }],
  rowActions: [
    { label: '详情', detail: 'agent' },
    { label: '分销权限', form: row => distributionForm(row) },
    { label: '成长值核对', form: async row => {
      const info = await request(`/admin/commerce/memberships/${row.id}`)
      const eventId = crypto.randomUUID().replaceAll('-', '')
      return { title: `成长值核对 · ${row.display_name}`, fields: [
        { ...text('opening', '当前成长值'), disabled: true },
        { ...price('amount_yuan', '调整成长值（负数为扣减）'), min: -10000000, max: 10000000 },
        textarea('reason', '核对依据及调整原因', true),
      ], values: { opening: growthValue(info.membership.qualified_amount), amount_yuan: 0 },
      submit: v => post(`/admin/commerce/memberships/${row.id}/opening-adjustment`, {
        amount_minor: Math.round(Number(v.amount_yuan) * 100), reason: v.reason,
        expected_version: info.membership.version, event_id: eventId,
      }) }
    } },
    { label: '编辑', form: row => send('编辑会员', `/admin/agents/${row.id}`, [text('display_name', '显示名称', true), text('email', '邮箱', true), select('status', '状态', { active: '正常', disabled: '停用' })], row) },
    { label: '调整积分', form: async row => {
      const key = idempotencyForPayload()
      const advice = await request(`/admin/agents/${row.id}/refund-advice`)
      return { title: `调整积分 · ${row.display_name}`, values: { balance: money(advice.balance_minor), refund_hint: advice.suggested_minor == null ? '资金待核对，暂无建议金额' : `${money(advice.suggested_minor)} 积分（仅已核实充值本金，不含佣金 / 加价）` }, fields: [{ ...text('balance', '当前积分'), disabled: true }, { ...text('refund_hint', '余额退款参考'), disabled: true }, { ...price('amount_yuan', '调整积分（负数为扣减）'), min: -1000000 }, select('reason_code', '调账类型', { manual: '人工积分调整', negative_markup_recovery: '负加价补扣', direct_referral_correction: '直接邀请返佣补差' }, 'manual'), optionalNumber('order_id', '关联订单 ID'), text('batch_id', '核账批次'), textarea('description', '调账依据与原因', true)],
        submit: ({ balance, refund_hint, ...values }) => post(`/admin/agents/${row.id}/balance`, values, { headers: { 'Idempotency-Key': key(values) } }) }
    } },
    { label: '调整价格策略', form: async row => {
      const d = await request('/admin/agent-levels')
      return send('调整价格策略', `/admin/agents/${row.id}/manual-level`, [{ key: 'rank', label: '会员成长计划', type: 'select', options: [{ label: '按净消费自动计算', value: '' }, ...d.items.filter((x: Row) => x.enabled).map((x: Row) => ({ label: x.display_name || x.name, value: x.rank }))] }, number('valid_days', '人工等级有效天数', 30, 1, 365)], { rank: row.manual_level ?? '' })
    } },
    { label: '重置密码', form: row => send('重置客户密码', `/admin/agents/${row.id}/reset-password`, [secret('new_password', '新密码 (至少 8 位)', true)]) },
    { label: '失效全部会话', confirm: '确定使此客户的所有登录会话失效？', run: row => post(`/admin/agents/${row.id}/session-version`) },
    { label: '停用', show: row => row.status === 'active', confirm: '确定停用此客户？', run: row => post(`/admin/agents/${row.id}/disable`) },
    { label: '启用', show: row => row.status === 'disabled', run: row => post(`/admin/agents/${row.id}/enable`) },
    { label: '删除 / 注销', danger: true, confirm: '确定删除或注销此客户？系统将检查积分、下级和历史订单。', run: row => post(`/admin/agents/${row.id}/delete`) },
  ],
}

const periodFilters = [select('period', '时间范围', { today: '今日', yesterday: '昨日', '7d': '近 7 天', month: '本月', custom: '自定义' }, 'today'), text('start', '开始时间'), text('end', '结束时间')]
export const commerceStats: Resource = {
  key: 'commerce', title: '销售与 CDK 统计', url: '/admin/commerce/stats', serverPaging: false, searchKey: false,
  filters: periodFilters,
  rows: d => [d], rowKey: 'period',
  columns: [col('platform_sales_amount_minor', '平台结算额', 'money'), col('sales_amount_minor', '分销采购净额', 'money'), col('agent_markup_amount_minor', '分销加价', 'money'), col('platform_commission_amount_minor', '平台抽佣', 'money'), col('distributor_markup_amount_minor', '分销净加价', 'money'), col('order_count', '去重订单数'), col('duplicate_order_count', '重复订单'), col('cdk_recharge_amount_minor', 'CDK 兑换充值额', 'money'), col('cdk_redeemed_count', 'CDK 成功兑换数量')],
}
export const commerceSales: Resource = {
  key: 'commerce-sales', title: '销售明细', url: '/admin/commerce/sales', serverPaging: true, searchKey: false,
  filters: [...periodFilters, text('agent_id', '客户账号 ID'), states({ paid: '已支付', refunded: '已退款', partially_refunded: '部分退款' }), select('sort', '排序字段', { time: '时间', amount: '积分' }, 'time'), select('order', '排序方向', { desc: '从新到旧', asc: '从旧到新' }, 'desc')],
  rows: d => d.items || [], columns: [col('time', '时间', 'time', 175), col('order_id', '订单号', 'code'), col('agent_id', '客户 ID'), col('user', '用户'), col('product', '商品'), col('amount_minor', '净积分', 'money'), col('status', '状态', 'status')],
}
export const commerceCdks: Resource = {
  key: 'commerce-cdks', title: 'CDK 明细', url: '/admin/commerce/cdks', serverPaging: true, searchKey: false,
  filters: [...periodFilters, text('agent_id', '生成客户 ID'), states({ unused: '未兑换', redeemed: '已兑换', expired: '已过期', refunded: '已退款' }), select('sort', '排序字段', { time: '时间', amount: '积分' }, 'time'), select('order', '排序方向', { desc: '从新到旧', asc: '从旧到新' }, 'desc')],
  rows: d => d.items || [], columns: [col('created_at', '生成时间', 'time', 175), col('generated_by_agent_id', '生成客户'), col('face_value_minor', '面值积分', 'money'), col('debit_amount_minor', '扣除积分', 'money'), col('status', '状态', 'status'), col('recipient_account_id', '指定接收账号', 'code'), col('redeemed_account_id', '兑换账号', 'code'), col('redeemed_at', '兑换时间', 'time', 175)],
  rowActions: [{ label: '退款', danger: true, show: row => ['unused', 'expired', 'voided'].includes(row.status), confirm: '确定退回该 CDK 的扣款并使其失效？', run: row => post(`/admin/agent-cdks/${row.id}/refund`) }],
}
export const agentSupply: Resource = {
  key: 'supply', title: '账号供货审核', url: '/admin/agent-supply/submissions', serverPaging: false, searchKey: false,
  rows: d => d.items || [], columns: [col('id', '提交 ID'), col('agent_id', '客户 ID'), col('account_type', '账号类型'), col('seat_type', '席位类型'), col('status', '审核状态', 'status'), col('sale_price', '售价', 'money'), col('settlement_amount', '结算金额', 'money'), col('created_at', '提交时间', 'time', 175), col('review_note', '审核意见')],
  rowActions: [
    { label: '审核通过', show: row => row.status === 'submitted', confirm: '确认审核通过该账号？', run: row => post(`/admin/agent-supply/${row.id}/approve`) },
    { label: '驳回', show: row => row.status === 'submitted', form: row => ({ title: `驳回供货 #${row.id}`, fields: [textarea('review_note', '驳回原因', true)], submit: v => post(`/admin/agent-supply/${row.id}/reject`, v) }) },
    { label: '设置销售条款', show: row => row.status === 'approved', form: row => ({ title: `设置供货条款 #${row.id}`, fields: [price('sale_price_yuan', '销售价（积分）'), price('settlement_amount_yuan', '供货结算积分（积分）'), textarea('support_note', '售后约定')], values: { ...row, sale_price_yuan: Number(row.sale_price || 0) / 100, settlement_amount_yuan: Number(row.settlement_amount || 0) / 100 }, submit: v => post(`/admin/agent-supply/${row.id}/set-terms`, { ...v, sale_price: Math.round(Number(v.sale_price_yuan || 0) * 100), settlement_amount: Math.round(Number(v.settlement_amount_yuan || 0) * 100) }) }) },
  ],
}
export const applications: Resource = {
  key: 'applications', title: '申请审核', url: '/admin/agents/applications', serverPaging: true,
  filters: [states({ pending: '待审核', approved: '已通过', rejected: '已驳回' })],
  columns: [col('reference', '申请编号', 'code', 145), col('username', '用户名'), col('email', '邮箱', undefined, 240), col('contact_label', '联系类型'), col('contact_value', '联系方式'), col('status', '状态', 'status'), col('review_note', '审核备注', undefined, 180), col('created_at', '申请时间', 'time', 175)],
  actions: [{ label: '自动审核设置', icon: Setting, form: (_, data) => send('自动审核设置', '/admin/agents/applications/auto-review', [toggle('enabled', '新申请自动审核')], { enabled: data.auto_review_enabled }) }],
  rowActions: [
    { label: '通过', show: row => row.status === 'pending', form: row => send('通过申请', `/admin/agents/applications/${row.id}/approve`, [textarea('note', '审核备注')]) },
    { label: '驳回', danger: true, show: row => row.status === 'pending', form: row => send('驳回申请', `/admin/agents/applications/${row.id}/reject`, [textarea('reason', '驳回原因', true)]) },
  ],
}
export const levels: Resource = {
  key: 'levels', title: '会员成长计划', url: '/admin/agent-levels',
  columns: [col('rank', '阶段编号'), col('display_name', '权益名称'), { key: 'discount_bps', label: '会员折扣比例', format: r => `${r.discount_bps / 100}%` },
    { key: 'consumption_threshold', label: '成长值门槛', format: row => growthValue(row.consumption_threshold) }, col('enabled', '启用', 'boolean')],
  actions: [{ label: '新增成长权益', icon: Plus, form: () => send('新增会员成长计划', '/admin/agent-levels', levelFields) }],
  rowActions: [
    { label: '编辑权益', form: row => send('编辑会员成长权益', `/admin/agent-levels/${row.id}`, levelFields, { ...row, discount_percent: row.discount_bps / 100, recharge_threshold_yuan: row.recharge_threshold / 100, consumption_threshold_yuan: row.consumption_threshold / 100 }, 'PATCH') },
    { label: '删除权益', danger: true, show: row => row.rank !== 0, confirm: '确定删除此会员成长权益？', run: row => post(`/admin/agent-levels/${row.id}`, {}, { method: 'DELETE' }) },
  ],
}
export const pricing: Resource = {
  key: 'pricing', title: '定价规则', url: '/admin/agent-pricing', rows: d => d.policies || [],
  columns: [col('agent_name', '分销商'), col('product_name', '商品', undefined, 200), col('standard_price_minor', '平台零售价', 'money'), col('mode_label', '规则'), col('value_label', '加价金额 / 比例'), col('enabled', '启用', 'boolean')],
  actions: [{ label: '邀请返现设置', icon: Setting, form: (_, d) => ({
    ...send('邀请返现设置', '/admin/agent-pricing/settings', [
      { ...number('customer_referral_reward_percent', '邀请返现比例 (%)', 0, 0, 100), precision: 2, required: true },
    ], { customer_referral_reward_percent: Number(d.settings?.customer_referral_reward_percent ?? 0) }),
    columns: 1,
    summary: values => `普通会员直接邀请的客户平台消费 100 积分，返佣 ${(Number(values.customer_referral_reward_percent || 0)).toFixed(2)} 积分。分销商领取价差和加价收益，不叠加邀请返佣。收益仅限平台消费；商品独立比例优先，已付订单不变。`,
  }) }, { label: '定价与渠道设置', icon: Setting, form: (_, d) => send('定价与渠道设置', '/admin/agent-pricing/settings', [
    toggle('invite_creation_enabled', '允许会员创建邀请码'),
    { ...toggle('markup_disabled', '禁止分销加价'), help: '开启后，客户统一按平台基础价格销售；保留原定价规则，关闭后恢复。' },
  ], d.settings) }],
}
export const wallet: Resource = {
  key: 'wallet', title: '资金流水', url: '/admin/wallet-ledger', serverPaging: true, searchKey: false,
  filters: [text('agent_id', '客户 ID'), select('ledger_type', '流水类型', { recharge: '充值', purchase: '采购', refund: '退款', commission: '佣金', admin_adjust: '管理员调账' })],
  columns: [col('agent_name', '客户'), col('ledger_type_label', '类型'), col('amount', '变动积分', 'money'), col('balance_after', '变动后积分', 'money'), col('reference_display', '关联记录'), col('description', '说明', undefined, 230), col('created_at', '时间', 'time', 175)],
  rowActions: [{ label: '会员详情', detail: 'agent', detailId: row => row.agent_id }, { label: '关联订单', detail: 'order', detailId: row => Number(row.reference_id), show: row => row.reference_type === 'agent_order' && Number(row.reference_id) > 0 }],
}
export const epayRechargeOrders: Resource = {
  key: 'epay', title: '在线充值订单', url: '/admin/epay-recharge-orders', serverPaging: true, searchKey: false,
  filters: [text('agent_id', '客户 ID'), select('status', '订单状态', { pending: '待支付', paid: '已到账', failed: '支付失败', expired: '已过期', reconciling: '待核对' })],
  columns: [col('order_no', '订单号', 'code', 220), col('agent_name', '客户', undefined, 180), col('amount_minor', '充值积分', 'money'),
    col('credited_amount_minor', '到账积分', 'money'), col('debt_offset_minor', '抵扣欠款', 'money'),
    col('fee_amount_minor', '手续费（元）', 'yuan'), col('payment_amount_minor', '支付金额（元）', 'yuan'),
    col('payment_type_label', '支付方式'), col('status', '状态', 'status'), col('callback_count', '通知/核验次数'),
    col('gateway_trade_no', '平台流水号', 'code', 180), col('failure_reason', '失败原因', undefined, 220), col('created_at', '创建时间', 'time', 175), col('paid_at', '到账时间', 'time', 175)],
  rowActions: [{ label: '核验到账', show: row => row.status !== 'paid',
    confirm: '向支付网关核验此订单，确认支付成功后补记积分？',
    run: row => post(`/admin/epay-recharge-orders/${encodeURIComponent(row.order_no)}/reconcile`) }],
}
export const adjustments: Resource = {
  key: 'adjustments', title: '管理员调账明细', url: '/admin/wallet-adjustments', serverPaging: true, searchKey: false,
  filters: [text('agent_id', '会员 ID'), text('actor_id', '管理员 ID'), text('order_id', '订单 ID'),
    select('reason_code', '调账类型', { manual: '人工积分调整', negative_markup_recovery: '负加价补扣', direct_referral_correction: '直接邀请返佣补差' }),
    text('start_date', '开始日期 YYYY-MM-DD'), text('end_date', '结束日期 YYYY-MM-DD')],
  columns: [col('id', '流水 ID', undefined, 95), col('actor_name', '操作管理员'), col('agent_name', '会员'),
    col('reason_label', '调账类型'), col('amount', '调账积分', 'money'), col('balance_before', '调整前积分', 'money'),
    col('balance_after', '调整后积分', 'money'), col('order_id', '关联订单'), col('batch_id', '核账批次'),
    col('reason', '依据与原因', undefined, 300), col('created_at', '操作时间', 'time', 175)],
  rowActions: [{ label: '会员详情', detail: 'agent', detailId: row => row.agent_id },
    { label: '关联订单', detail: 'order', detailId: row => row.order_id, show: row => !!row.order_id }],
}
export const recharge: Resource = {
  key: 'recharge', title: '充值卡', url: '/admin/recharge-cards',
  columns: [col('batch_no', '批次', 'code', 260), col('amount', '面额', 'money'), col('quantity', '总数'), col('unused_count', '未使用'), col('used_count', '已使用'), col('status', '状态', 'status'), col('expires_at', '到期时间', 'time', 175)],
  actions: [{ label: '生成充值卡', icon: Plus, form: () => ({
    title: '生成充值卡', fields: [price('amount_yuan', '面额（积分）', 100), number('quantity', '数量', 1, 1, 1000), select('expiry_mode', '有效期', { permanent: '永久有效', scheduled: '指定日期' }, 'permanent'), { key: 'expires_at', label: '过期时间', type: 'datetime', visible: v => v.expiry_mode === 'scheduled', required: true }],
    submit: ({ amount_yuan, ...v }) => post('/admin/recharge-cards', { ...v, amount: Math.round(Number(amount_yuan) * 100) }),
  }) }],
  rowActions: [{ label: '查看卡密', run: row => request(`/admin/recharge-cards/batches/${row.id}/cards`) }, { label: '未使用卡', detail: 'recharge' }, { label: '禁用批次', danger: true, show: row => row.status === 'active', confirm: '确定禁用此批次和其中未使用的充值卡？', run: row => post(`/admin/recharge-cards/batches/${row.id}/disable`) }],
}
export const invites: Resource = {
  key: 'invites', title: '管理员邀请码', url: '/admin/agent-invite-codes',
  columns: [col('code', '邀请码', 'code', 300), col('status', '状态', 'status'), col('consumed_uses', '已注册'), col('reserved_uses', '待审核'), col('created_at', '创建时间', 'time', 175)],
  actions: [{ label: '生成邀请码', icon: Plus, run: () => post('/admin/agent-invite-codes') }],
  rowActions: [{ label: '复制', show: r => !!r.code, run: async r => { await navigator.clipboard.writeText(r.code); return { message: '已复制' } } }, { label: '禁用', danger: true, show: r => r.status === 'active', confirm: '确定禁用此邀请码？', run: r => post(`/admin/agent-invite-codes/${r.id}/disable`) }],
}
export const apiKeys: Resource = {
  key: 'api-keys', title: 'API 密钥', url: '/admin/api-keys',
  columns: [col('name', '名称'), col('prefix', '密钥前缀', 'code', 160), col('agent_name', '所属账号'), { key: 'scopes', label: '权限范围', minWidth: 220, format: r => r.scopes.join(', ') }, col('last_used_at', '最近使用', 'time', 175), col('expires_at', '到期时间', 'time', 175)],
  actions: [{ label: '创建密钥', icon: Plus, form: () => ({
    title: '创建 API 密钥', fields: [text('name', '名称'), optionalNumber('agent_id', '客户 ID (留空归属管理员)'), select('profile', '用途', { import: '工作区导入', read: '只读查询', full: '导入与查询', redemptions: '兑换记录查询' }, 'read'), textarea('ip_allowlist', 'IP 白名单 (每行一条)'), { key: 'expires_at', label: '过期时间', type: 'datetime' }],
    submit: v => post('/admin/api-keys', { ...v, expires_at: v.expires_at || undefined, ip_allowlist: v.ip_allowlist.split(/\r?\n/).map((s: string) => s.trim()).filter(Boolean) }),
  }) }],
  rowActions: [{ label: '轮换', confirm: '生成新密钥并撤销旧密钥？', run: row => post(`/admin/api-keys/${row.id}/rotate`, { revoke_old: true }) }, { label: '撤销', danger: true, confirm: '确定撤销此密钥？使用它的调用将立即失效。', run: row => post(`/admin/api-keys/${row.id}/revoke`) }],
}
export const announcements: Resource = announcementResource('/admin/announcements')
export const audit: Resource = {
  key: 'audit', title: '操作日志', url: '/admin/operation-logs/api', serverPaging: true, searchKey: 'keyword',
  filters: [text('actor_id', '操作人 ID'), select('result', '操作结果', { success: '成功', failure: '失败', error: '异常', denied: '拒绝', partial: '部分成功' }), select('include_system', '日志范围', { 'false': '业务操作', 'true': '包含系统任务' })],
  rows: d => d.items || d.logs || [],
  columns: [col('created_at', '时间', 'time', 175), { key: 'actor_name', label: '操作人', minWidth: 180, format: row => auditLogPresentation(row).actor }, col('action_label', '执行动作', undefined, 200), col('target_display', '操作对象', undefined, 200), col('result_label', '结果', undefined, 90), col('message', '具体原因 / 结果', undefined, 320), { key: 'path', label: '请求入口', minWidth: 250, format: row => auditLogPresentation(row).request }],
  rowActions: [{ label: '详情', detail: 'audit' }],
}
export const customerActions: Resource = {
  key:'confirmations',title:'用户确认记录',url:'/admin/customer-actions',serverPaging:true,
  rows:d=>d.items || [],columns:[col('accepted_at','确认时间','time',175),col('email','账号',undefined,220),
    {key:'action',label:'动作',minWidth:130,format:r=>({redeem_invite:'邮箱兑换确认',redeem_json:'成品领取确认',json_download:'成品下载确认',repair_download:'修复下载确认',repair_json:'卡密刷新确认'} as Row)[r.action] || r.action},
    col('ip_address','来源 IP',undefined,155),{key:'outcome',label:'结果',minWidth:130,format:r=>({accepted:'已确认，结果待核对',succeeded:'执行成功',sent:'已返回文件',failed:'未完成',denied:'已拒绝',unconfirmed:'待核对'} as Row)[r.outcome] || r.outcome},col('notice_version','提示版本')],
  rowActions:[{label:'确认详情',run:async row=>({lines:[`确认时间：${row.accepted_at}`,`账号：${row.email || '系统分配'}`,`交付记录：${row.delivery_id || '-'}`,`刷新任务：${row.repair_job_id || '-'}`,`来源 IP：${row.ip_address || '未记录'}`,`客户端：${row.user_agent || '未记录'}`,`提示版本：${row.notice_version}`,row.notice_text,`内容校验：${row.notice_hash}`,`结果：${row.outcome}`,`处理说明：${row.message || '-'}`,`完成时间：${row.completed_at || '-'}`,`文件字节数：${row.bytes_returned}`,`文件 SHA256：${row.content_sha256 || '未发送'}`]})}],
}
export const commerceReconciliation: Resource = {
  key: 'reconciliation', title: '新版账务核对', url: '/admin/commerce/reconciliation', searchKey: false,
  rows: data => data.checks || [], rowKey: 'check',
  columns: [{ key: 'check', label: '核对项目', minWidth: 230, format: row => ({
    membership_journal: '会员净消费与明细', fulfilled_contract: '履约订单与结算记录',
    benefit_commission: '收益与佣金流水', commission_wallet: '佣金与钱包入账',
    wallet_current_balance: '钱包余额与最近流水', wallet_arithmetic: '钱包流水金额运算',
  } as Row)[row.check] || row.check }, col('passed', '一致', 'boolean'), col('differences', '差异数量')],
  actions: [{ label: '差异详情', run: async () => {
    const result = await request('/admin/commerce/reconciliation')
    return { lines: [`核对时间：${result.checked_at}`, `差异：${result.issue_count}`,
      `已确认收益：${money(result.totals.recognized_minor)}`, `已冲回：${money(result.totals.reversed_minor)}`,
      `待结算：${money(result.totals.pending_minor)}`, ...result.items.map((row: Row) => JSON.stringify(row))] }
  } }],
}
export const adminGroups: Record<string, { title: string; resources: Resource[] }> = {
  '/catalog': { title: '商品与卡密', resources: [products, codes] },
  '/inventory': { title: '库存管理', resources: [manualInventory] },
  '/transactions': { title: '交易管理', resources: [orders, support, records,customerActions] },
  '/agents': { title: '会员与分销', resources: [agents, applications, levels, pricing] },
  '/finance': { title: '资金管理', resources: [wallet, epayRechargeOrders, adjustments, recharge, commerceReconciliation] },
}
