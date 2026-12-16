import { salesPreset } from './salesChart.mjs'

export function cockpitRange(preset, now = new Date()) {
  const [today] = salesPreset(1, now)
  if (preset === 'month') return [`${today.slice(0, 8)}01`, today]
  if (preset === 'yesterday') {
    const yesterday = new Date(`${today}T00:00:00Z`)
    yesterday.setUTCDate(yesterday.getUTCDate() - 1)
    const date = yesterday.toISOString().slice(0, 10)
    return [date, date]
  }
  return salesPreset(preset === 'week' ? 7 : 1, now)
}

export function rangeError(range) {
  if (!range?.[0] || !range?.[1]) return '请选择开始和结束日期'
  const start = Date.parse(`${range[0]}T00:00:00Z`)
  const end = Date.parse(`${range[1]}T00:00:00Z`)
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return '结束日期不能早于开始日期'
  return end - start > 365 * 86400000 ? '统计区间不能超过 366 天' : ''
}

export function feedState(previous = [], incoming = [], state = {}, now = Date.now()) {
  const ids = new Set(previous.map(row => row.id))
  const added = incoming.some(row => !ids.has(row.id))
  return {
    page: added ? 0 : Math.min(state.page || 0, Math.max(0, Math.ceil(incoming.length / 4) - 1)),
    holdUntil: added ? now + 20000 : state.holdUntil || 0,
  }
}

export function nextFeedPage(state, length, { paused = false, now = Date.now() } = {}) {
  if (paused || now < (state.holdUntil || 0)) return state.page
  return ((state.page || 0) + 1) % Math.max(1, Math.ceil(length / 4))
}

export function channelName(value) {
  return { alipay: '支付宝', wxpay: '微信支付', wechat: '微信支付', qqpay: 'QQ 钱包', unionpay: '云闪付', cdk: '充值卡' }[value] || value || '其他通道'
}

// Match the approved prototype: a full first roll, then directional digit changes.
export function numberPlan(value, previous, decimals = 0, replay = false) {
  const valid = value != null && Number.isFinite(Number(value))
  const format = amount => Number(amount).toLocaleString('en-US', {
    minimumFractionDigits: decimals, maximumFractionDigits: decimals,
  })
  const text = valid ? format(value) : '--'
  const initial = replay || previous == null || !Number.isFinite(Number(previous))
  const from = initial ? 0 : Number(previous)
  const oldDigits = format(from).replace(/\D/g, '')
  const newDigits = text.replace(/\D/g, '')
  const backwards = Number(value) < from
  const changed = valid && format(from) !== text
  let index = 0
  const columns = [...text].map(char => {
    if (!/\d/.test(char)) return { char, digits: [], from: 0, to: 0, duration: 0, delay: 0 }
    const remaining = newDigits.length - index++ - 1
    const offset = oldDigits.length - remaining - 1
    const start = offset >= 0 ? Number(oldDigits[offset]) : 0
    const end = Number(char)
    const moving = changed && (initial || start !== end)
    const steps = moving ? (backwards ? (start - end + 10) % 10 : (end - start + 10) % 10) + (initial ? 10 : 0) : 0
    const digits = moving ? Array.from({ length: steps + 1 }, (_, n) => (start + (backwards ? -n : n) + 100) % 10) : [end]
    if (backwards) digits.reverse()
    return {
      char, digits, from: backwards ? steps : 0, to: backwards ? 0 : steps,
      duration: steps ? (initial ? 1250 : 850) + remaining * 40 : 0,
      delay: remaining * 24,
    }
  })
  return { text, columns }
}
