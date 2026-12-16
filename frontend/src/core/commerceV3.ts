import { ElMessageBox } from 'element-plus'
import { request, post, pageData, type Row } from './api'
import { number, toggle, type FormSpec } from './forms'
import { growthValue, money, idempotencyForPayload } from './format.mjs'
import { productWarrantySummary } from './productWarranty.mjs'
import { purchaseReviewRows, requirePurchaseReview } from './purchaseReview.mjs'

export async function purchaseForm(row: Row, reservation: boolean, limit: number): Promise<FormSpec> {
  const state = await request('/agent/commerce/state')
  const key = idempotencyForPayload()
  let quote: Row | null = null
  let fingerprint = ''
  return {
    title: `${reservation ? '预约' : '采购'} · ${row.name}`,
    review: { title: '交付与使用规则',
      rows: purchaseReviewRows(row), label: '我已阅读并确认本商品的交付、计时、换绑及质保规则' },
    fields: [
      number('quantity', '数量', 1, 1, limit),
    ],
    submitLabel: state.enabled ? '获取报价' : '确认采购',
    summary: values => state.enabled ? '' : `合计 ${money(row.price_minor * Number(values.quantity || 0))}`,
    submit: async values => {
      requirePurchaseReview(values)
      const input = { product_id: row.id, quantity: Number(values.quantity) }
      let payload: Row = { product_id: row.id, quantity: input.quantity }
      if (state.enabled) {
        const next = JSON.stringify(input)
        if (!quote || fingerprint !== next) {
          quote = await post('/agent/commerce/quotes', input)
          fingerprint = next
        }
        await ElMessageBox.confirm(
          `${input.quantity} 件，单价 ${money(quote!.unit_price_minor)}，实付 ${money(quote!.total_minor)}。履约后获得 ${growthValue(quote!.qualified_minor)}。${productWarrantySummary(row, input.quantity)}`,
          '确认订单积分',
          { confirmButtonText: '确认报价并扣款', cancelButtonText: '返回修改', type: 'warning', closeOnClickModal: false },
        )
        payload.quote_id = quote!.quote_id
      }
      let result: Row
      try {
        result = await post('/agent/orders', payload, { headers: { 'Idempotency-Key': key(payload) } })
      } catch (error: any) {
        if (/报价.*(过期|变化|不存在)/.test(error.message)) quote = null
        throw error
      }
      try {
        const detail = await pageData(`/agent/orders/${result.order_id}`)
        return { ...result, codes: detail.order.codes }
      } catch {
        return { ...result, message: '订单已成立，请在订单页查看交付结果', lines: [`订单 ID：${result.order_id}`] }
      }
    },
  }
}

export async function distributionForm(account: Row): Promise<FormSpec> {
  const [data, catalog] = await Promise.all([
    request(`/admin/commerce/grants/${account.id}`),
    request('/admin/card-products?per_page=200'),
  ])
  const grant = data.grant
  const products = catalog.items
  return {
    title: `分销权限 · ${account.display_name || account.id}`,
    values: { active: grant?.active === true, all_products: grant?.product_ids == null,
      product_ids: grant?.product_ids || [], max_markup_percent: Number(grant?.max_markup_bps || 0) / 100, expires_at: grant?.expires_at || null },
    fields: [
      toggle('active', '分销资格启用'),
      toggle('all_products', '全部商品'),
      { key: 'product_ids', label: '授权商品', type: 'select', multiple: true, default: [], visible: v => !v.all_products,
        options: (products || []).map((p: Row) => ({ label: p.name, value: p.id })) },
      { ...number('max_markup_percent', '加价上限 (%)，0 为不另设上限', 0, 0, 10000), precision: 2 },
      { key: 'expires_at', label: '授权到期时间', type: 'datetime' },
    ],
    submit: async values => {
      if (values.active) await ElMessageBox.confirm(
        '授予后归属平台，原上级不再参与后续订单分润。历史订单、佣金与已有直属会员保留。',
        '确认平台分销授权', { type: 'warning', closeOnClickModal: false },
      )
      return post('/admin/commerce/grants', {
      account_id: account.id, active: values.active,
      product_ids: values.all_products ? null : values.product_ids,
      max_markup_bps: Math.round(Number(values.max_markup_percent || 0) * 100),
      expires_at: values.expires_at || null, expected_version: grant?.version || 0,
      })
    },
  }
}
