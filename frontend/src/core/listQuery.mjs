export function listParameters(resource, query, size) {
  const values = { page: query.page || 1, per_page: size }
  if (resource.searchKey !== false) values[resource.searchKey || 'q'] = query.q || undefined
  for (const field of resource.filters || []) values[field.key] = query[field.key] || undefined
  if (resource.serverPaging && resource.sorts?.length && query.sort) {
    values.sort = query.sort
    values.order = query.direction || 'desc'
  }
  return resource.query ? resource.query(values) : values
}

export function sortRows(rows, key, direction = 'desc', primary = 'id') {
  if (!key) return rows
  const compare = (a, b) => {
    if (a == null || a === '') return b == null || b === '' ? 0 : 1
    if (b == null || b === '') return -1
    const result = typeof a === 'number' && typeof b === 'number' ? a - b
      : String(a).localeCompare(String(b), 'zh-CN', { numeric: true })
    return direction === 'asc' ? result : -result
  }
  return [...rows].sort((a, b) => compare(a[key], b[key]) || compare(a[primary], b[primary]))
}

export function bulkCodePayload(values) {
  return Object.fromEntries(Object.entries(values).filter(([key]) => !key.startsWith('_apply_') && values[`_apply_${key}`] === true))
}
