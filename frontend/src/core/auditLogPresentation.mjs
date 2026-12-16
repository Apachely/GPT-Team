/** Operation-log labels come from the server's sanitized audit projection. */
export function auditLogPresentation(record = {}) {
  const failed = ['failure', 'error', 'denied', 'partial'].includes(record.result)
  const action = record.action_label || '操作名称未记录'
  const target = record.target_display || record.target_label || record.path || '操作对象未记录'
  const actor = record.actor_name || record.actor_display || record.actor_label || '操作人未记录'
  const result = record.result_label || ({ success: '成功', failure: '失败', denied: '已拒绝', error: '异常' })[record.result] || '已记录'
  const reason = failed ? record.failure_reason || '历史日志未记录具体原因' : ''
  const request = [record.method, record.path].filter(Boolean).join(' ') || '非 HTTP 操作'
  const summary = record.operation_summary || [action, target, result, reason].filter(Boolean).join(' · ')
  return { action, target, actor, result, reason, request, summary, failed }
}

export function auditLogDetailItems(record = {}) {
  const view = auditLogPresentation(record)
  return [
    { label: '操作人', value: view.actor },
    { label: '执行动作', value: view.action },
    { label: '操作对象', value: view.target },
    { label: '执行结果', value: view.result },
    ...(record.details?.attempted_identifier ? [{ label: '尝试登录标识', value: record.details.attempted_identifier }] : []),
    ...(view.failed ? [{ label: record.reason_recorded === false ? '原因记录' : '具体原因', value: view.reason }] : []),
    { label: '请求入口', value: view.request },
    ...(record.http_status ? [{ label: 'HTTP 状态', value: String(record.http_status) }] : []),
    ...(record.error_code ? [{ label: '原因代码', value: record.error_code }] : []),
    ...(record.ip ? [{ label: '来源 IP', value: record.ip }] : []),
    ...(record.request_id ? [{ label: '请求编号', value: record.request_id }] : []),
  ]
}
