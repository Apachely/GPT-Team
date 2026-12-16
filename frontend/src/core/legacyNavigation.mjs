const settingsTabs = {
  'settings-password': 'password',
  'settings-system': 'invites',
  'settings-agent-invites': 'invites',
  'settings-api-keys': 'api-keys',
  'settings-smtp': 'mail',
  'settings-webhook': 'mail',
  'settings-proxy': 'advanced',
  'settings-turnstile': 'advanced',
  'settings-site-identity': 'general',
  'settings-seat-template': 'general',
  'settings-card-purchase': 'general',
  'settings-delivery-mode': 'general',
  'settings-warranty': 'business',
  'settings-seat-safety': 'business',
  'settings-refresh': 'business',
  'settings-team-auto-refresh': 'business',
  'settings-warranty-auto-kick': 'business',
  'settings-log': 'advanced',
  'settings-updates': 'advanced',
}

export function inventoryDestination(path, query = {}) {
  if ((path === '/accounts' && query.tab === 'assets') ||
      (path === '/transactions' && query.tab === 'deliveries')) {
    return { path: '/inventory', query: { ...query, tab: 'assets' }, replace: true }
  }
  return null
}

// URL fragments are not sent to the server, so translate old settings bookmarks here.
export function legacySettingsDestination(path, hash, query = {}) {
  if (path !== '/settings') return null
  if (!hash && query.tab === 'maintenance') return { path, query: { ...query, tab: 'advanced' }, replace: true }
  const key = hash.replace(/^#/, '')
  if (key === 'settings-runtime') return { path: '/accounts', query: { ...query, tab: 'jobs' }, hash: '', replace: true }
  const tab = Object.hasOwn(settingsTabs, key) ? settingsTabs[key] : null
  return tab ? { path, query: { ...query, tab }, hash: '', replace: true } : null
}
