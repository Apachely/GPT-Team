import { base, agentMode } from '../router'

export function goToLogin(next = '/') {
  const destination = next.startsWith('/') && !next.startsWith('//') && !next.includes('\\') ? `${base}${next}` : `${base}/`
  window.location.assign(`${agentMode ? '/agent/login' : '/admin/login'}?next=${encodeURIComponent(destination)}`)
}
