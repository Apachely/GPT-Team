const ids = values => [...new Set((Array.isArray(values) ? values : []).filter(value => value !== null && value !== '' && value !== undefined).map(Number).filter(value => Number.isSafeInteger(value) && value >= 0))]
const customerLabels = { platform: '平台客户', direct: '直属客户', distributor: '已授权分销' }
const customerTypes = values => [...new Set((Array.isArray(values) ? values : []).filter(value => Object.hasOwn(customerLabels, value)))]
export function announcementTargeting(values) {
  const target_scope = values.target_scope === 'selected' ? 'selected' : 'all'
  const target_level_ranks = target_scope === 'selected' ? ids(values.target_level_ranks) : []
  const target_account_ids = target_scope === 'selected' ? ids(values.target_account_ids).filter(id => id > 0) : []
  const target_customer_types = target_scope === 'selected' ? customerTypes(values.target_customer_types) : []
  if (values.enabled && target_scope === 'selected' && !target_level_ranks.length && !target_account_ids.length && !target_customer_types.length) throw new Error('请选择至少一个客户类型、会员等级或用户后再发布，也可先保存为草稿。')
  return { target_scope, target_level_ranks, target_account_ids, target_customer_types }
}
export function announcementTargetSummary(values) {
  if (values.target_scope !== 'selected') return '全部可见用户'
  const groups = ids(values.target_level_ranks).length
  const accounts = ids(values.target_account_ids).filter(id => id > 0).length
  const types = customerTypes(values.target_customer_types).map(value => customerLabels[value])
  return types.length || groups || accounts ? [...types, ...(groups ? [`${groups} 个会员等级`] : []), ...(accounts ? [`${accounts} 位指定用户`] : [])].join(' / ') + '（满足任一项可见）' : '未选择接收人，当前无人可见'
}
