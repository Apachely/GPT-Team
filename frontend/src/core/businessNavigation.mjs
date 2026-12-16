const types = new Set(['order', 'agent-order', 'agent', 'product', 'code', 'record', 'application', 'recharge', 'audit', 'downloads'])
const defaults = {
  '/admin/agent-orders': 'order', '/agent/orders': 'agent-order', '/admin/agents': 'agent',
  '/admin/card-products': 'product', '/admin/codes': 'code', '/admin/records': 'record',
  '/admin/agents/applications': 'application',
}
export function businessDetail(url, query) {
  const raw = query.order || query.detail
  const type = query.order ? (url.startsWith('/agent/') ? 'agent-order' : 'order') : query.detail_type || defaults[url]
  const id = Number(raw)
  return !Array.isArray(raw) && Number.isSafeInteger(id) && id > 0 && types.has(type) ? { type, id } : null
}
export function withoutDetail(query) {
  const { order, detail, detail_type, ...rest } = query
  return rest
}
export function detailQuery(query, type, id) {
  return { ...withoutDetail(query), ...(type === 'order' || type === 'agent-order'
    ? { order: String(id) } : { detail: String(id), detail_type: type }) }
}
export function safeReturnTo(value) {
  if (typeof value !== 'string' || value.length > 4096 || /[\r\n\\]/.test(value)) return null
  return /^\/(?:catalog|transactions|agents|inventory|orders|funds|network)(?:\?|$)/.test(value) ? value : null
}
