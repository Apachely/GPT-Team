export const announcementTemplates = {
  notice: '通用通知',
  promo: '活动通知',
  maintenance: '系统维护',
  urgent: '紧急公告',
  policy: '条款更新',
}

/** @returns {keyof typeof announcementTemplates} */
export const noticeTemplate = value => Object.hasOwn(announcementTemplates, value) ? value : 'notice'
export const noticeVersion = item => `${item.id}:${item.updated_at || item.created_at || ''}`
export const noticeDay = (now = Date.now()) => new Date(now + 8 * 3600000).toISOString().slice(0, 10)

export function activeNotices(items, now = Date.now()) {
  const seen = new Set()
  return items.filter(item => {
    if (!item?.id || seen.has(item.id) || !String(item.markdown || '').trim() ||
      (item.ends_at && !(Date.parse(item.ends_at) > now)) ||
      (item.starts_at && !(Date.parse(item.starts_at) <= now))) return false
    seen.add(item.id)
    return true
  }).sort((a, b) => Number(Boolean(b.is_pinned)) - Number(Boolean(a.is_pinned)))
}

function record(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
}

export function noticePreferences(value, session) {
  const stored = record(value)
  const sameSession = stored.session === session
  return {
    session,
    seen: sameSession ? record(stored.seen) : {},
    snoozed: sameSession ? record(stored.snoozed) : {},
    muted: record(stored.muted),
  }
}

export function shouldPopup(item, preferences, now = Date.now()) {
  const version = noticeVersion(item)
  return preferences.seen[item.id] !== version && preferences.snoozed[item.id] !== version &&
    preferences.muted[item.id] !== `${noticeDay(now)}:${version}`
}

export function recordNoticeRead(preferences, item, muteToday = false, now = Date.now()) {
  preferences.seen[item.id] = noticeVersion(item)
  if (muteToday) preferences.muted[item.id] = `${noticeDay(now)}:${noticeVersion(item)}`
  for (const key of ['seen', 'snoozed', 'muted']) {
    preferences[key] = Object.fromEntries(Object.entries(preferences[key]).slice(-200))
  }
}
