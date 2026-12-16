import { money } from './format.mjs'

export function cdkRedemptionView(result = {}) {
  const product = result.purpose === 'product' || result.redemption_kind === 'product' || Boolean(result.order_id)
  const state = result.fulfillment_status
  const stopped = ['cancelled', 'refunded'].includes(result.order_status) || state === 'cancelled'
  const delivered = product && state === 'fulfilled' && !stopped
  const codes = delivered && Array.isArray(result.codes) ? result.codes.map(item => typeof item === 'string' ? item : item?.code).filter(Boolean) : []
  const manual = delivered && Array.isArray(result.manual_delivery_items) ? result.manual_delivery_items.map(item => typeof item.payload === 'string' ? item.payload : JSON.stringify(item.payload ?? '')).filter(Boolean) : []
  const label = !product ? '已入账' : stopped ? '已结束' : delivered ? '已交付' : state === 'manual_review' ? '待人工处理' : '待交付'
  const total = Number(result.amount_minor ?? result.balance_amount ?? 0)
  const offset = Math.max(0, Number(result.debt_offset_amount ?? 0))
  const credited = Number(result.credited_amount ?? Math.max(0, total - offset))
  const historical = result.idempotent === true
  const walletMessage = offset > 0 ? `可用余额入账 ${money(credited)}；抵扣欠款 ${money(offset)}` : `已入账 ${money(credited)}`
  const walletLines = historical
    ? [`原兑换记录：可用余额入账 ${money(credited)}${offset > 0 ? `；抵扣欠款 ${money(offset)}` : ''}`, '本次未新增余额。']
    : [walletMessage]
  if (result.redeemed_at) walletLines.push(`原兑换时间：${String(result.redeemed_at).replace('T', ' ')}`)
  const lines = !product ? walletLines : [
    `兑换订单 #${result.order_id || '—'} · ${label}`,
    ...manual,
    ...(!delivered && !stopped ? ['可在「我的资金 → CDK 兑换记录」中重新查询并领取交付内容。'] : []),
    ...(delivered && !codes.length && !manual.length ? ['暂未读取到交付内容，请重新查询。'] : []),
  ]
  return { ...result, codes: codes.length ? codes : undefined, label,
    message: product ? label : historical ? '已兑换，本次未新增余额' : '兑换成功',
    lines, product, delivered, credited_this_request_minor: product || historical ? 0 : credited }
}
