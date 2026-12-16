import type { Component } from 'vue'
import { Monitor, Message, Cpu, Tickets, ShoppingCart, UserFilled, Setting, Wallet, CreditCard, Connection, User, Box, Clock, Goods, Document, Service, Checked, Medal, PriceTag, Key, Bell, Tools, TrendCharts } from '@element-plus/icons-vue'

export type MenuItem = { path: string; label: string; icon: Component; children?: MenuItem[] }
export const settingsSections = [
  ['general', '基础设置'], ['business', '业务规则'], ['mail', '邮箱与通知'], ['advanced', '连接与防护'],
  ['api-keys', 'API 密钥'], ['invites', '管理员邀请码'], ['audit', '操作日志'],
]
const children = (path: string, items: [string, string, Component][]): MenuItem[] => items.map(([key, label, icon]) => ({ path: `${path}?tab=${key}`, label, icon }))
export const adminMenus: MenuItem[] = [
  { path: '/', label: '工作区', icon: Monitor },
  { path: '/mailboxes', label: '邮箱池', icon: Message },
  { path: '/accounts', label: '账号中心', icon: Cpu },
  { path: '/dashboard', label: '数据大屏', icon: TrendCharts },
  { path: '/catalog', label: '商品与卡密', icon: Tickets, children: children('/catalog', [
    ['products', '商品管理', Goods], ['codes', '卡密管理', Tickets],
  ]) },
  { path: '/inventory', label: '库存管理', icon: Box, children: children('/inventory', [
    ['assets', '成品库存', Document], ['manual-inventory', '手动商品库存', Box],
  ]) },
  { path: '/transactions', label: '交易管理', icon: ShoppingCart, children: children('/transactions', [
    ['orders', '订单管理', ShoppingCart], ['stats', '销售统计', TrendCharts], ['support', '售后工单', Service], ['records', '使用记录', Clock],
    ['confirmations','用户确认记录',Checked],
  ]) },
  { path: '/agents', label: '会员与分销', icon: UserFilled, children: children('/agents', [
    ['agents', '会员列表', UserFilled], ['applications', '申请审核', Checked], ['levels', '会员等级', Medal],
    ['pricing', '分销定价', PriceTag],
  ]) },
  { path: '/finance', label: '资金管理', icon: Wallet, children: children('/finance', [
    ['wallet', '资金流水', Wallet], ['epay', '在线充值', CreditCard], ['adjustments', '调账记录', Document],
    ['recharge', '充值卡', Tickets], ['reconciliation', '账务核对', Checked],
  ]) },
  { path: '/announcements', label: '公告管理', icon: Bell },
  { path: '/settings', label: '系统设置', icon: Setting, children: children('/settings', settingsSections.map(([key, label], i) => [
    key!, label!, [Setting, Tools, Message, Connection, Key, User, Bell, Document, Tools][i]!,
  ])) },
]
// Detailed destinations remain available as page tabs, not another sidebar tree.
export const adminSidebarMenus = adminMenus.map(({ children: _children, ...item }) => item)
export const agentMenus: MenuItem[] = [
  { path: 'purchase', label: '采购与订单', icon: ShoppingCart, children: [
    { path: '/', label: '商品采购', icon: Goods }, { path: '/orders', label: '订单与卡密', icon: Tickets }, { path: '/support', label: '售后工单', icon: Service },
  ] },
  { path: '/commerce', label: '经营数据', icon: TrendCharts },
  { path: '/funds', label: '资金流水', icon: Wallet },
  { path: '/recharge', label: '积分充值', icon: CreditCard },
  { path: '/network', label: '分销中心', icon: Connection, children: children('/network', [
    ['network', '直属客户', UserFilled], ['invites', '邀请码', Key], ['pricing', '客户定价', PriceTag],
  ]) },
  { path: '/profile', label: '会员中心', icon: User },
]
export function agentMenusForAccess(distributionEnabled: boolean): MenuItem[] {
  if (distributionEnabled) return agentMenus
  return agentMenus
    .filter(item => !['/commerce', '/network'].includes(item.path))
    .map(item => item.path === '/announcements'
      ? { ...item, children: item.children?.filter(child => child.path !== '/announcements?tab=manage') }
      : item)
}
export function findMenu(menus: MenuItem[], path: string, tab: unknown) {
  const parent = menus.find(item => item.path === path || item.children?.some(child => child.path.split('?')[0] === path))
  if (!parent) return { parent: undefined, item: undefined }
  const item = parent.children?.find(child => child.path === `${path}?tab=${String(tab)}` || child.path === path)
    || parent.children?.[0] || parent
  return { parent, item }
}
