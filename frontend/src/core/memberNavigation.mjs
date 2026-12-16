export function memberDestination(path, query = {}) {
  if (path === '/announcements') return { path: '/', query: { modal: 'announcements' }, replace: true }
  if (path === '/level') return { path: '/profile', query, replace: true }
  if (path === '/funds' && query.tab === 'cdk-redemptions') {
    return { path: '/recharge', query: { ...query, tab: 'cdk' }, replace: true }
  }
  return null
}
