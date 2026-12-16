export function durationLabel(start, end, now = Date.now()) {
  if (!start) return '--:--'
  const from = Date.parse(start)
  const to = end ? Date.parse(end) : now
  if (!Number.isFinite(from) || !Number.isFinite(to)) return '--:--'
  const seconds = Math.max(0, Math.floor((to - from) / 1000))
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor(seconds % 3600 / 60)
  return [ ...(hours ? [hours] : []), minutes, seconds % 60 ].map(value => String(value).padStart(2, '0')).join(':')
}
export function nearLogBottom(scrollTop, clientHeight, scrollHeight) {
  return scrollHeight - clientHeight - scrollTop <= 32
}
/** @param {any[]} events @param {string[] | null | undefined} raw */
export function terminalRows(events = [], raw = null) {
  if (raw) return raw.map((message, id) => ({ id, time:'', level:'', message }))
  return events.map((event, index) => ({ ...event, id:event.id ?? index,
    time:String(event.time || '').replace('T',' ').slice(11,19),
    level:event.level || 'INFO', message:String(event.message || '') }))
}

/** @param {any[]} events @param {string[] | null | undefined} raw @param {any[]} privateEvents */
export function consoleDisplayRows(events = [], raw = null, privateEvents = []) {
  if (raw) return [...terminalRows(events, raw), ...terminalRows(privateEvents)]
  const displayed = [...events]
  const timestamp = row => String(row.time || '').replace('T',' ').slice(0,19)
  for (const row of privateEvents) {
    const index = displayed.findIndex(item => timestamp(item) > timestamp(row))
    displayed.splice(index < 0 ? displayed.length : index, 0, row)
  }
  return terminalRows(displayed)
}
