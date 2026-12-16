export function purchaseLinkUrl(value) {
  if (typeof value !== 'string') return ''
  const text = value.trim()
  if (!/^https?:\/\//i.test(text) || /[\u0000-\u0020\u007f\\]/.test(text)) return ''
  try {
    const url = new URL(text)
    return url.hostname && !url.username && !url.password ? url.href : ''
  } catch { return '' }
}
