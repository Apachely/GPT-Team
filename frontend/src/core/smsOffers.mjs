export const offerKey = row => `${row.country}:${row.provider_id || ''}`
export function recommendedOffers(rows) {
  const available = rows.filter(row => row.stock >= 50 && Number(row.price) > 0)
  available.sort((a, b) => Number(b.tier === 'gold') - Number(a.tier === 'gold') || Number(a.price) - Number(b.price) || b.stock - a.stock)
  const countries = new Set()
  return available.filter(row => {
    if (countries.has(row.country)) return false
    countries.add(row.country)
    return true
  }).slice(0, 3)
}
export const runtimeOffers = rows => rows.map(row => ({ country: row.country, provider_id: row.provider_id || '', max_price: Number(row.price ?? row.max_price) }))
