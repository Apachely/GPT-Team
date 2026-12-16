export function commercePeriodQuery(period, range) {
  const params = new URLSearchParams({ period })
  if (period === 'custom') {
    if (!range?.[0] || !range?.[1] || range[0] > range[1]) return null
    const [year, month, day] = range[1].split('-').map(Number)
    const end = new Date(Date.UTC(year, month - 1, day + 1))
    params.set('start', range[0])
    params.set('end', end.toISOString().slice(0, 10))
  }
  return params
}

export function commerceRangeLabel(period) {
  if (!period?.start || !period?.end) return ''
  const start = String(period.start).slice(0, 10)
  const end = String(period.end)
  const finish = /T00:00:00(?:\.0+)?$/.test(end)
    ? new Date(Date.parse(`${end.slice(0, 10)}T00:00:00Z`) - 86400000).toISOString().slice(0, 10)
    : end.slice(0, 10)
  return start === finish ? start : `${start} 至 ${finish}`
}

export function commerceBreakdown(stats) {
  const total = Math.max(0, Number(stats?.sales_amount_minor || 0))
  return [
    { key: 'platform_sales_amount_minor', label: '平台结算', tone: 'platform' },
    { key: 'agent_markup_amount_minor', label: '分销差价', tone: 'markup' },
    { key: 'platform_commission_amount_minor', label: '平台手续费', tone: 'fee' },
  ].map(item => {
    const amount = Math.max(0, Number(stats?.[item.key] || 0))
    return { ...item, amount, percent: total > 0 ? Math.min(100, amount / total * 100) : 0 }
  })
}
