import { time } from './format.mjs'

/** @returns {{label: string, tone: 'info' | 'success' | 'danger' | 'warning', checked: string, hint: string}} */
export function accountLiveness(row) {
  if (row.kind !== 'account') return { label: '—', tone: 'info', checked: '', hint: row.kind === 'job' ? '尚未生成账号，暂无核验结果' : '暂无账号测活记录' }
  const states = {
    unchecked: { label: '待核验', tone: 'info' },
    alive: { label: '正常', tone: 'success' },
    banned: { label: '已封禁', tone: 'danger' },
    invalid_credentials: { label: '凭据失效', tone: 'warning' },
    unknown: { label: '检测失败', tone: 'warning' },
  }
  const status = states[row.liveness_status || 'unchecked'] || states.unknown
  const checkedAt = time(row.liveness_checked_at)
  const checked = checkedAt === '-' ? '' : checkedAt.slice(5, 16)
  const hint = [checked ? `最近核验：${checkedAt}` : '尚无核验时间', row.liveness_message || (status === states.unchecked ? '加入工作区前会自动核验账号状态' : '状态以最近一次核验结果为准')].join('；')
  return { ...status, checked, hint }
}

export function planLabel(value) {
  if (!value) return '未知'
  const key = String(value).toLowerCase()
  return ({ free: 'Free', go: 'Go', plus: 'Plus', pro: 'Pro', team: 'Team', business: 'Business', enterprise: 'Enterprise', edu: 'Edu' })[key] || String(value)
}

export function accountPlan(row, quota) {
  if (quota?.plan_type) return { type: quota.plan_type, source: 'upstream', checked_at: quota.plan_checked_at, stale: quota.plan_stale }
  return row.account_plan || { type: null, source: 'unknown', stale: true }
}

export function planSource(plan) {
  const source = ({ upstream: '上游返回', token: 'Token 声明，未实时确认', file: '文件声明，未实时确认', unknown: '尚未取得套餐信息' })[plan.source] || '未知来源'
  return `${source}${plan.checked_at ? ` · ${String(plan.checked_at).replace('T', ' ').slice(0, 19)}` : ''}${plan.source === 'upstream' && plan.stale ? ' · 上次数据' : ''}`
}

export function credentialSummary(flags = {}) {
  const found = [['access_token','AT'],['session_token','ST'],['refresh_token','RT'],['id_token','ID']].filter(([key]) => flags[key]).map(([,label]) => label)
  return found.length ? found.join(' / ') : '暂无凭据'
}

export function authorizationTone(status) {
  if (status === 'completed') return 'success'
  if (status === 'running') return 'primary'
  if (['pending', 'unverified'].includes(status)) return 'warning'
  if (['failed', 'error'].includes(status)) return 'danger'
  return 'info'
}

export function phoneVerificationTone(status) {
  if (status === 'done') return 'success'
  if (status === 'submitted') return 'primary'
  if (status === 'pending') return 'warning'
  if (status === 'failed') return 'danger'
  return 'info'
}

export function workspaceJoinTone(status) {
  if (['joined', 'switched'].includes(status)) return 'success'
  if (status === 'joining') return 'primary'
  if (status === 'pending_confirmation') return 'warning'
  if (status === 'failed') return 'danger'
  return 'info'
}
