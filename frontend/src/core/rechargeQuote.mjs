export function rechargeQuote(amount, feeBps, minMinor, maxMinor) {
  const text = String(amount ?? '').trim()
  if (!/^\d+(?:\.\d{1,2})?$/.test(text)) return null
  const [whole, fraction = ''] = text.split('.')
  const amountMinor = Number(whole) * 100 + Number(fraction.padEnd(2, '0'))
  if (!Number.isSafeInteger(amountMinor) || amountMinor <= 0
    || amountMinor < minMinor || amountMinor > maxMinor
    || !Number.isSafeInteger(feeBps) || feeBps < 0 || feeBps > 10000) return null
  // Match the server's upward rounding to a whole minor currency unit.
  const feeMinor = Number((BigInt(amountMinor) * BigInt(feeBps) + 9999n) / 10000n)
  if (!Number.isSafeInteger(amountMinor + feeMinor)) return null
  return {
    amountMinor, feeMinor, paymentMinor: amountMinor + feeMinor,
    amount: (amountMinor / 100).toFixed(2),
    fee: (feeMinor / 100).toFixed(2),
    payment: ((amountMinor + feeMinor) / 100).toFixed(2),
    feePercent: (feeBps / 100).toFixed(2),
  }
}
