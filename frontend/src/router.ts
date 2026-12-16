import { createRouter, createWebHistory } from 'vue-router'
import { inventoryDestination, legacySettingsDestination } from './core/legacyNavigation.mjs'
import { memberDestination } from './core/memberNavigation.mjs'
export const agentMode = location.pathname.startsWith('/agent-v2')
export const base = agentMode ? '/agent-v2' : '/admin-v2'
export const router = createRouter({
  history: createWebHistory(`${base}/`),
  routes: [
    { path: '/:pathMatch(.*)*', component: () => import('./views/Workspace.vue') },
  ],
})
router.beforeEach(to => {
  if (agentMode) return memberDestination(to.path, to.query) || true
  if (to.path === '/settings' && to.query.tab === 'announcements') return { path: '/announcements', replace: true }
  if (to.path === '/agents' && ['wallet', 'epay', 'adjustments', 'recharge', 'reconciliation'].includes(String(to.query.tab))) return { path: '/finance', query: to.query, replace: true }
  if (to.path === '/settings' && to.query.tab === 'release') return { path: '/settings', query: { tab: 'general', modal: 'release' }, replace: true }
  return inventoryDestination(to.path, to.query) || legacySettingsDestination(to.path, to.hash, to.query) || true
})
