export function errorText(value) {
  if (typeof value === 'string') return value
  if (Array.isArray(value)) return value.map(item => [item.loc?.slice(1).join('.'), item.msg].filter(Boolean).join(': ')).join('; ')
  if (value && typeof value === 'object') return errorText(value.message || value.error || value.detail || '操作失败')
  return '操作失败'
}
// Server validation messages are useful when they describe a normal business
// outcome, but raw exception details must never be rendered in the browser.
export function publicErrorText(value, fallback = '操作未完成，请稍后重试。') {
  const candidate = errorText(value).trim()
  if (!candidate || candidate === '操作失败' || candidate.length > 160 || /[\r\n<>]/.test(candidate)) return fallback
  if (/(?:access[_ -]?token|refresh[_ -]?token|session[_ -]?token|id[_ -]?token|password|secret|authorization|cookie|private-cdk)/i.test(candidate)) return fallback
  if (/[A-Za-z0-9+/=_-]{24,}/.test(candidate)) return fallback
  // Internal wording is never shown: stack traces, exception names, paths.
  if (/(?:traceback|exception|error:|\bat \w+\/|\/app\/|\.py\b|line \d+|greenlet|sqlalchemy|nonetype|keyerror|indexerror)/i.test(candidate)) return fallback
  // Keep user-actionable business messages; unknown internal wording falls back.
  if (!/(余额不足|库存不足|席位库存不足|卡密|卡码|CDK|兑换|邀请码|邀请|订单|工单|预约|排队|质保|绑定|换绑|解绑|邮箱|成员|下级|代理|会员|客户|商品|价格|报价|汇率|设置|额度|限额|上限|状态已变化|状态|已变化|请先|请填|请检查|请确认|请使用|请通过|不能|不可|无法|无效|不满|不足|过期|已退款|已停用|已失效|不存在|冲突|权限|未启用|未开通|均未|必须使用有效的 HTTPS 地址)/.test(candidate)) return fallback
  return candidate
}
export function queryString(values = {}) {
  return new URLSearchParams(Object.entries(values).filter(([, value]) => value !== '' && value != null).map(([key, value]) => [key, String(value)])).toString()
}
export function csrfCookie(cookies) {
  const value = cookies.split(';').map(item => item.trim()).find(item => item.startsWith('csrf_token='))
  return value ? decodeURIComponent(value.slice('csrf_token='.length)) : ''
}
export function money(value, withUnit = true) {
  return Number.isFinite(Number(value)) ? `${(Number(value) / 100).toFixed(2)}${withUnit ? ' 积分' : ''}` : '-'
}
export function growthValue(value, withUnit = true) {
  return Number.isFinite(Number(value)) ? `${(Number(value) / 100).toFixed(2)}${withUnit ? ' 成长值' : ''}` : '-'
}
export function yuan(value) {
  return Number.isFinite(Number(value)) ? `${(Number(value) / 100).toFixed(2)} 元` : '-'
}
export function time(value) {
  if (!value) return '-'
  let source = String(value).trim().replace(' ', 'T')
  if (!/^\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d(?:\.\d+)?)?)?(?:Z|[+-]\d\d:\d\d)?$/i.test(source)) return '-'
  if (!source.includes('T')) source += 'T00:00:00'
  // Legacy database timestamps are Beijing wall time; explicit offsets represent instants.
  if (!/(?:Z|[+-]\d\d:\d\d)$/i.test(source)) source += '+08:00'
  const date = new Date(source)
  if (!Number.isFinite(date.getTime())) return '-'
  return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }).format(date)
}
export function safeReturnPath(value, base) {
  return typeof value === 'string' && value.startsWith(`${base}/`) && !value.includes('\\') && !/[\r\n]/.test(value) ? value : `${base}/`
}
export function isSessionExpired(status) {
  return status === 401
}
export function stableIdempotencyKey() {
  if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID()
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 15) | 64
  bytes[8] = (bytes[8] & 63) | 128
  const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}
export function idempotencyForPayload() {
  const keys = new Map()
  return values => {
    const payload = JSON.stringify(Object.keys(values).sort().map(key => [key, values[key]]))
    if (!keys.has(payload)) keys.set(payload, stableIdempotencyKey())
    return keys.get(payload)
  }
}
export function codeEditValues(row) {
  return {
    ...row,
    valid_hours_after_use: row.valid_hours_after_redeem ?? 0,
    warranty_hours: row.warranty_hours ?? (row.warranty_days ?? 30) * 24,
  }
}
export const stateLabels = {
  active: '正常', full: '已满', expired: '已过期', banned: '已封禁', error: '异常', delinquent: '欠费', deactivated: '已停用',
  ready: '可售', reserved: '已预留', delivered: '已交付', revoked: '已撤销', quarantined: '已隔离',
  fulfilled: '已交付', fulfilling: '处理中', manual_review: '待人工处理',
  queued: '待启动', processing: '执行中', completed: '已完成', retryable_failed: '可重试', manual_required: '待处理',
  permanent_failed: '失败', paused: '已暂停', pending: '待处理', failed: '失败', consumed: '已使用',
  unused: '未使用', used: '已使用', warranty_active: '质保中', destroyed: '已作废',
  paid: '已支付', refunded: '已退款', cancelled: '已取消', disabled: '已停用', deleted: '已注销',
  approved: '已通过', rejected: '已驳回', reviewing: '处理中', waiting_user: '待补充', replaced: '已替换', closed: '已关闭',
  allocated: '待兑换', redeemed: '已兑换', voided: '已作废', invite: '邮箱邀请', json: 'JSON 账号', hybrid: '双模式',
  standard: '标准席位', premium: '高级席位', exhausted: '已用完',
}
export function stateLabel(value) { return stateLabels[value] || value || '-' }
export function stateTone(value) {
  value = ({
    '已授权': 'approved', '已到账': 'paid', '已支付': 'paid', '已完成': 'completed', '已通过': 'approved',
    '待支付': 'pending', '待处理': 'pending', '待核对': 'reconciling', '处理中': 'processing',
    '支付失败': 'failed', '失败': 'failed', '已驳回': 'rejected',
    '未授权': 'disabled', '已过期': 'expired', '已取消': 'cancelled', '已退款': 'refunded',
  })[value] || value
  if (['active', 'ready', 'approved', 'completed', 'delivered', 'fulfilled', 'paid', 'success', 'unused', 'warranty_active', 'invite'].includes(value)) return 'success'
  if (['failed', 'permanent_failed', 'error', 'banned', 'rejected', 'destroyed', 'voided', 'quarantined', 'refunded'].includes(value)) return 'danger'
  if (['pending', 'processing', 'queued', 'fulfilling', 'manual_review', 'manual_required', 'retryable_failed', 'reserved', 'waiting_user', 'usage_missing', 'premium', 'partially_refunded', 'reconciling'].includes(value)) return 'warning'
  if (['used', 'redeemed', 'consumed', 'allocated', 'standard', 'json', 'hybrid'].includes(value)) return 'primary'
  return 'info'
}

export function mailboxRegistrationTone(value) {
  if (['completed', 'account_authorized'].includes(value)) return 'success'
  if (['queued', 'processing', 'account_authorizing'].includes(value)) return 'primary'
  if (['account_pending', 'sms_pending', 'manual_required', 'paused', 'unknown', 'executor_missing'].includes(value)) return 'warning'
  if (['retryable_failed', 'permanent_failed', 'failed', 'quarantined'].includes(value)) return 'danger'
  return 'info'
}
