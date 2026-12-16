import { ref } from 'vue'

const storageKey = 'console:admin-readable'
const adminWorkspace = /^\/admin-v2(?:\/|$)/.test(window.location.pathname)
function savedPreference() {
  try { return localStorage.getItem(storageKey) === '1' } catch { return false }
}
export const adminReadable = ref(adminWorkspace && savedPreference())
function apply() {
  // Root scope includes Element Plus dialogs and menus teleported to body.
  document.documentElement.classList.toggle('admin-readable', adminReadable.value)
}
export function toggleAdminReadable() {
  if (!adminWorkspace) return
  adminReadable.value = !adminReadable.value
  try { localStorage.setItem(storageKey, adminReadable.value ? '1' : '0') } catch {}
  apply()
}
export function readableWidth(width: number | undefined) {
  return width === undefined ? undefined : adminReadable.value ? Math.ceil(width * 1.3) : width
}
window.addEventListener('storage', event => {
  if (event.key === storageKey || event.key === null) {
    adminReadable.value = adminWorkspace && savedPreference()
    apply()
  }
})
apply()
