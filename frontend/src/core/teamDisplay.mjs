import { time } from './format.mjs'

export function teamWarrantyEnabled(row, seatType) {
  const value = row?.[seatType === 'premium' ? 'warranty_premium_enabled' : 'warranty_standard_enabled']
  const enabled = value == null ? row?.warranty_seat_enabled : value
  return typeof enabled === 'boolean' ? enabled : null
}

export function teamWarrantyDisplay(row) {
  const standard = teamWarrantyEnabled(row, 'standard')
  const premium = teamWarrantyEnabled(row, 'premium')
  if (standard === false && premium === true) return { enabled: true, label: '高级质保 · 标准普通', tone: 'success' }
  if (standard === true && premium === false) return { enabled: true, label: '标准质保 · 高级普通', tone: 'success' }
  const enabled = standard === premium ? standard : null
  if (enabled === true) return { enabled, label: '质保已开启', tone: 'success' }
  if (enabled === false) return { enabled, label: '质保未开启', tone: 'info' }
  return { enabled: null, label: '质保状态未知', tone: 'warning' }
}

function count(value) {
  if (value == null || value === '' || typeof value === 'boolean') return null
  const number = Number(value)
  return Number.isSafeInteger(number) && number >= 0 ? number : null
}
function millis(value) {
  const formatted = time(value)
  return formatted === '-' ? NaN : Date.parse(formatted.replace(' ', 'T') + '+08:00')
}
export function teamSeatDisplay(row) {
  const capacity = row.official_seat_capacity || {}
  function pair(key, fallback, observed) {
    const detail = capacity[key] || {}
    const total = count(detail.paid ?? fallback?.entitled)
    const remaining = count(detail.available)
    let occupied = count(detail.occupied) ?? (total !== null ? count(observed) : null)
    if (occupied === null) occupied = count(fallback?.used) ?? (remaining !== null && total !== null && remaining <= total ? total - remaining : null)
    if (remaining !== null && total !== null && remaining > total) occupied = null
    return `${occupied ?? '—'}/${total ?? '—'}`
  }
  const sync = capacity._sync || {}
  const last = sync.last_success_at || row.official_seat_synced_at
  const status = sync.status || (last ? 'synced' : 'unknown')
  const lastMillis = millis(last)
  const stale = Number.isFinite(lastMillis) && Date.now() - lastMillis > 180000
  const labels = { synced: '已同步', failed: '同步失败，保留上次结果', throttled: '上游限流，稍后重试', unknown: '尚未取得上游数据' }
  const workspaceLabels = { expired: '已到期', error: '工作区异常', banned: '已封禁', delinquent: '已欠费', deactivated: '已停用', deleted: '已删除' }
  const expired = Number.isFinite(millis(row.expires_at)) && millis(row.expires_at) < Date.now()
  const workspaceUnavailable = row.status && !['active', 'full'].includes(row.status)
  const workspaceReason = row.redemption_enabled === false
    ? '兑换已关闭'
    : workspaceUnavailable ? workspaceLabels[row.status] || '工作区不可用' : expired ? '已到期' : ''
  function remaining(key, backend, pool) {
    if (workspaceReason) return 0
    const detail = capacity[key] || {}
    const paid = count(detail.paid)
    const occupied = count(detail.occupied) ?? count(key === 'prolite' ? pool?.remote_member_count : row.current_members)
    const bounds = [count(detail.available), count(detail.operational_available), count(backend?.remaining)]
    if (paid !== null) bounds.push(occupied === null ? paid : Math.max(0, paid - occupied))
    if (backend?.available === false) bounds.push(0)
    if (key === 'default') {
      const source = row.standard_seat_limit_source === 'manual' ? 'manual' : 'official'
      const localLimit = source === 'manual' ? count(row.standard_seat_limit) : paid
      if (localLimit !== null && (occupied !== null || localLimit === 0)) {
        bounds.push(Math.max(0, localLimit - (occupied ?? 0)))
      }
    }
    if (key === 'prolite' && pool) {
      if (pool.enabled === false || pool.enabled === 0) bounds.push(0)
      const limit = pool.limit_source === 'official' ? paid : count(pool.manual_limit)
      if (limit !== null && (occupied !== null || limit === 0)) bounds.push(Math.max(0, limit - (occupied ?? 0)))
    }
    const known = bounds.filter(value => value !== null)
    return known.length ? Math.min(...known) : null
  }
  const standardRemaining = remaining('default', row.standard_seat_availability)
  const standardAvailable = standardRemaining === null ? !!row.standard_seat_availability?.available : standardRemaining > 0
  const premiumRemaining = remaining('prolite', row.premium_seat_availability, row.premium_seat_pool)
  const premiumAvailable = premiumRemaining === null ? !!row.premium_seat_availability?.available : premiumRemaining > 0
  const reasons = { expired: '已到期', inactive: '工作区不可用', workspace_unavailable: '工作区不可用', disabled: '未启用', premium_disabled: '未启用', manual_limit: '手动限额', manual_limit_reached: '手动限额', standard_manual_limit: '标准手动限额', provider_unavailable: '官方暂不可用', full: '已满' }
  function availabilityLabel(key, backend, value) {
    if (backend?.label && backend?.available === false) return backend.label
    if (workspaceReason) return workspaceReason
    if (value === null) return '未知'
    if (value > 0) return backend?.label || '可用'
    if (backend?.reason && reasons[backend.reason]) return reasons[backend.reason]
    const pool = row.premium_seat_pool
    if (key === 'prolite' && pool) {
      if (pool.enabled === false || pool.enabled === 0) return '未启用'
      if (pool.limit_source !== 'official' && count(pool.manual_limit) !== null
          && count(pool.manual_limit) <= (count(capacity.prolite?.occupied) ?? count(pool.remote_member_count) ?? 0)) return '手动限额'
    }
    if (key === 'default' && row.standard_seat_limit_source === 'manual'
        && count(row.standard_seat_limit) !== null
        && count(row.standard_seat_limit) <= (count(capacity.default?.occupied) ?? count(row.current_members) ?? 0)) return '手动限额'
    return '已满'
  }
  const standardLabel = availabilityLabel('default', row.standard_seat_availability, standardRemaining)
  const premiumLabel = availabilityLabel('prolite', row.premium_seat_availability, premiumRemaining)
  const detail = key => `${key === 'default' ? '标准' : '高级'}：已加入 ${count(capacity[key]?.joined) ?? '—'}，待接受 ${count(capacity[key]?.pending_invites) ?? '—'}`
  return { standard: pair('default', row.official_standard_seats, row.current_members), premium: pair('prolite', row.official_premium_seats, row.premium_seat_pool?.remote_member_count),
    maximum: count(row.official_maximum_seats) ?? '—', warning: status !== 'synced' || stale,
    premiumAvailable, premiumRemaining, premiumLabel,
    standardAvailable, standardRemaining, standardLabel,
    tooltip: `可兑换余量与前台使用同一口径；占用/已开通不能直接相减作为可兑换数。已占用=已加入+待接受邀请。${detail('default')}；${detail('prolite')}。标准：${standardLabel}；高级：${premiumLabel}。最大可开席位为上游总上限。${stale && status === 'synced' ? '同步延迟，显示上次结果' : labels[status] || labels.unknown}${last ? `，北京时间 ${time(last)}` : ''}` }
}

export function teamEditValues(row) {
  const pool = row.premium_seat_pool || {}
  const source = pool.limit_source === 'manual' ? 'manual' : 'official'
  return { ...row,
    warranty_standard_enabled: teamWarrantyEnabled(row, 'standard'),
    warranty_premium_enabled: teamWarrantyEnabled(row, 'premium'),
    premium_seat_enabled: pool.enabled == null ? true : !!pool.enabled,
    premium_seat_limit_source: source,
    premium_seat_limit: source === 'manual' ? count(pool.manual_limit)
      : count(row.official_seat_capacity?.prolite?.paid) ?? count(pool.official_limit) ?? count(pool.manual_limit),
    redemption_enabled: row.redemption_enabled == null ? true : !!row.redemption_enabled,
    standard_seat_limit_source: row.standard_seat_limit_source === 'manual' ? 'manual' : 'official',
    standard_seat_limit: row.standard_seat_limit_source === 'manual'
      ? count(row.standard_seat_limit)
      : count(row.official_seat_capacity?.default?.paid) ?? count(row.max_members),
  }
}

export function teamUpdatePayload(row, values) {
  const initial = teamEditValues(row)
  const payload = Object.fromEntries(Object.entries(values).filter(([key, value]) =>
    !['access_token', 'refresh_token', 'session_token', 'id_token', 'client_id'].includes(key) || value))
  // Saving unrelated fields must not rewrite a newer synchronized capacity or
  // turn an omitted source plus a default numeric value into a manual limit.
  if (Number(payload.max_members) === Number(row.max_members)) delete payload.max_members
  for (const key of ['warranty_standard_enabled', 'warranty_premium_enabled']) {
    delete payload[key]
    if (typeof values[key] === 'boolean' && values[key] !== initial[key]) payload[key] = values[key]
  }
  delete payload.premium_seat_enabled
  delete payload.premium_seat_limit_source
  delete payload.premium_seat_limit
  if ('premium_seat_enabled' in values && !!values.premium_seat_enabled !== initial.premium_seat_enabled) {
    payload.premium_seat_enabled = !!values.premium_seat_enabled
  }
  const source = ['manual', 'official'].includes(values.premium_seat_limit_source)
    ? values.premium_seat_limit_source : initial.premium_seat_limit_source
  const sourceChanged = source !== initial.premium_seat_limit_source
  const limit = count(values.premium_seat_limit)
  if (source === 'manual' && (sourceChanged || ('premium_seat_limit' in values && limit !== initial.premium_seat_limit))) {
    if (limit === null) throw new Error('请填写高级席位上限；填写 0 表示禁止高级席位兑换')
    payload.premium_seat_limit_source = 'manual'
    payload.premium_seat_limit = limit
  } else if (sourceChanged) {
    payload.premium_seat_limit_source = 'official'
  }
  delete payload.redemption_enabled
  delete payload.redemption_disabled_reason
  if ('redemption_enabled' in values && !!values.redemption_enabled !== initial.redemption_enabled) {
    payload.redemption_enabled = !!values.redemption_enabled
    if (!values.redemption_enabled) {
      payload.redemption_disabled_reason = String(values.redemption_disabled_reason || '').trim() || '管理员手动关闭兑换'
    }
  } else if (!initial.redemption_enabled && 'redemption_disabled_reason' in values
      && String(values.redemption_disabled_reason || '').trim() !== String(initial.redemption_disabled_reason || '').trim()) {
    payload.redemption_disabled_reason = String(values.redemption_disabled_reason || '').trim()
  }
  delete payload.standard_seat_limit_source
  delete payload.standard_seat_limit
  const standardSource = ['manual', 'official'].includes(values.standard_seat_limit_source)
    ? values.standard_seat_limit_source : initial.standard_seat_limit_source
  const standardSourceChanged = standardSource !== initial.standard_seat_limit_source
  const standardLimit = count(values.standard_seat_limit)
  if (standardSource === 'manual' && (standardSourceChanged
      || ('standard_seat_limit' in values && standardLimit !== initial.standard_seat_limit))) {
    if (standardLimit === null) throw new Error('请填写标准席位上限；填写 0 表示停止标准席位兑换')
    payload.standard_seat_limit_source = 'manual'
    payload.standard_seat_limit = standardLimit
  } else if (standardSourceChanged) {
    payload.standard_seat_limit_source = 'official'
  }
  return payload
}
const roles = { 'account-owner': ['所有者', 'warning'], owner: ['所有者','warning'], 'account-admin': ['管理员','primary'], admin: ['管理员','primary'], 'standard-user': ['普通成员','info'], member: ['普通成员','info'], user: ['普通成员','info'] }
const states = { joined: ['已加入','success'], active: ['已加入','success'], invited: ['待接受','warning'], pending: ['待接受','warning'], removed: ['已移除','info'], revoked: ['已撤回','info'], failed: ['失败','danger'], error: ['异常','danger'], disabled: ['已停用','info'], deactivated: ['已停用','info'] }
const seats = { default: ['标准席位','primary'], standard: ['标准席位','primary'], prolite: ['高级席位','warning'], premium: ['高级席位','warning'], usage_based: ['按量席位','info'], automation: ['自动化席位','info'] }
function badge(values, value, unknown) { const [label,tone] = values[String(value || '').toLowerCase()] || [unknown,'info']; return { label,tone } }
export const memberRole = value => badge(roles,value,'其他角色')
export const memberState = value => badge(states,value,'未知状态')
export const memberSeat = value => badge(seats,value,'未知席位')
