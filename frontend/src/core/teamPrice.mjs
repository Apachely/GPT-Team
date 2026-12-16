import { time } from './format.mjs'

export function seatPriceDisplay(quote) {
  const hasAmount = quote?.amount != null && /^\d+(?:\.\d+)?$/.test(String(quote.amount))
    && /^[A-Z]{3}$/.test(String(quote.currency || ''))
  const hasCny = hasAmount && quote?.cny_amount != null && /^\d+(?:\.\d+)?$/.test(String(quote.cny_amount))
  const original = hasAmount ? `${quote.currency} ${quote.amount}` : '未查询'
  return {
    hasAmount,
    primary: hasCny ? `¥${quote.cny_amount}` : original,
    original,
    converted: hasCny,
    checked: quote?.queried_at ? time(quote.queried_at) : '',
    renewal: quote?.renewal_at ? time(quote.renewal_at) : hasAmount ? '未返回账单时间' : '待查询',
    warning: quote?.last_error || quote?.fx_error || quote?.renewal_error || '',
  }
}

export function seatTypePriceDisplay(quote, seatType) {
  const price = quote?.seat_prices?.[seatType]
  if (!price) return seatPriceDisplay(null)
  const expectedType = { standard: 'default', premium: 'prolite' }[seatType]
  if (price.provider_seat_type_verified !== true || price.provider_seat_type !== expectedType) {
    return {
      ...seatPriceDisplay({ queried_at: price.queried_at, renewal_at: price.renewal_at }),
      primary: price.quote_status === 'error' ? '查询失败' : '未取得类型报价',
      original: price.quote_status === 'error' ? '查询失败' : '未取得类型报价',
      warning: price.last_error || '上游未确认报价所属席位类型',
    }
  }
  return seatPriceDisplay(price)
}

export function workspaceBillingTime(row) {
  const value = row?.seat_price_quote?.renewal_at
  const queried = row?.seat_price_quote?.queried_at
  const useQuote = value && (time(row?.billing_period_ends_at) === '-' || !row?.billing_checked_at
    || (queried && time(queried) > time(row.billing_checked_at)))
  const formatted = time(useQuote ? value : row?.billing_period_ends_at)
  return formatted === '-' ? '未获取' : formatted
}

export function seatQuoteWarning(quote) {
  if (quote?.last_error) return quote.last_error
  if (quote?.seat_price_mode === 'untyped') {
    return seatPriceDisplay(quote.untyped_preview || quote).warning
  }
  return ['standard', 'premium']
    .map(seatType => {
      const warning = seatTypePriceDisplay(quote, seatType).warning
      if (!warning) return ''
      const label = seatType === 'standard' ? '标准' : '高级'
      const stale = quote?.seat_prices?.[seatType]?.quote_status === 'stale'
      return `${label}：${warning}${stale ? '（保留上次报价）' : ''}`
    })
    .find(Boolean) || quote?.last_error || ''
}
