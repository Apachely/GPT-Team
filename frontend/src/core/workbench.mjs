export function canJoinAccount(row) {
  return row.kind === 'account' && row.oauth_status === 'completed' && !row.asset_id && !['joining', 'switched'].includes(row.join_status) && !['banned', 'invalid_credentials'].includes(row.liveness_status)
}
export function joinAccountHint(row) {
  if (row.asset_id) return '已形成成品，无需重复加入'
  if (row.liveness_status === 'banned') return '账号已封禁，重新测活确认恢复后才可加入'
  if (row.liveness_status === 'invalid_credentials') return '账号凭据失效，请先补授权并重新测活'
  if (row.oauth_status !== 'completed') return '请先补授权并取得 RT'
  if (row.join_status === 'joining') return '正在加入工作区'
  if (row.join_status === 'switched') return '已完成工作区切换'
  return '加入前自动核验账号，确认正常后才会邀请'
}
export function batchDefaults(config) {
  return { ...config, _group: 'task', mode: config.concurrency > 1 ? 'parallel' : 'serial', proxy_mode: 'inherit', sms_platform: 'inherit', sms_max_price: config.sms_max_price || 0.1, sms_budget: config.sms_budget || undefined }
}
export function batchUsesSms(values, config) {
  return values.sms_platform !== 'disabled' && (values.sms_platform !== 'inherit' || config.sms_platform !== 'disabled')
}
export function batchPayload(values, config) {
  const { _group, _advanced, ...payload } = values
  if (payload.mode === 'serial') payload.concurrency = 1
  if (!batchUsesSms(payload, config)) { delete payload.sms_max_price; delete payload.sms_budget }
  if (payload.sms_budget == null) delete payload.sms_budget
  return payload
}
