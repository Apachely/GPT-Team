export function selectionKey(row, rowKey = 'id') {
  const value = row?.[rowKey]
  return typeof value === 'string' && value !== '' || typeof value === 'number' && Number.isFinite(value) ? String(value) : null
}

export function reconcileSelection(rows, selection, rowKey = 'id') {
  const current = new Map(rows.map(row => [selectionKey(row, rowKey), row]).filter(([key]) => key !== null))
  const seen = new Set()
  return selection.flatMap(row => {
    const key = selectionKey(row, rowKey)
    if (key === null || seen.has(key) || !current.has(key)) return []
    seen.add(key)
    return [current.get(key)]
  })
}
