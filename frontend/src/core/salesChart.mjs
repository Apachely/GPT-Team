const finiteAmount = value => Number.isFinite(Number(value)) ? Number(value) : 0

// Keep amounts in minor units; only the labels convert them to yuan.
export function salesChartScale(values) {
  const amounts = values.map(finiteAmount)
  const low = Math.min(0, ...amounts)
  const high = Math.max(0, ...amounts)
  const target = (high - low || 100) / 4
  const magnitude = 10 ** Math.floor(Math.log10(target))
  const step = Math.max(1, Math.ceil([1, 2, 2.5, 5, 10].find(value => value * magnitude >= target) * magnitude))
  const min = Math.floor(low / step) * step
  const max = Math.ceil(high / step) * step || (min < 0 ? 0 : step * 4)
  const position = value => (max - finiteAmount(value)) / (max - min) * 100
  const ticks = []
  for (let value = max; value >= min; value -= step) ticks.push({ value, position: position(value) })
  return { min, max, zero: position(0), ticks, position }
}

export function salesBarGeometry(value, scale) {
  const amount = finiteAmount(value)
  const point = scale.position(amount)
  return { top: Math.min(point, scale.zero), height: Math.abs(point - scale.zero), negative: amount < 0 }
}

export function salesPreset(days, now = new Date()) {
  const end = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(now)
  const start = new Date(`${end}T00:00:00Z`)
  start.setUTCDate(start.getUTCDate() - Math.max(1, days) + 1)
  return [start.toISOString().slice(0, 10), end]
}
