import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'
import { productPurchaseView } from '../src/core/productPurchase.mjs'
import { inventoryDestination } from '../src/core/legacyNavigation.mjs'
const source = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')
const navScript = source('core/navigation.ts').replace(/^import .+$/gm, '').replaceAll('export ', '')
const icons = Object.fromEntries(source('core/navigation.ts').match(/import \{ (.+) \} from '@element-plus/)[1].split(', ').map(name => [name, {}]))
const nav = runInNewContext(ts.transpile(navScript) + '\n({adminMenus,adminSidebarMenus,agentMenus,findMenu})', icons)

test('admin sidebar is flat; finance and announcements have their own destinations', () => {
  assert.ok(nav.adminSidebarMenus.every(item => !item.children))
  assert.ok(nav.adminSidebarMenus.some(item => item.path === '/finance'))
  assert.ok(nav.adminSidebarMenus.some(item => item.path === '/announcements'))
  assert.equal(nav.adminSidebarMenus.find(item => item.path === '/dashboard').label, '数据大屏')
  assert.equal(nav.findMenu(nav.adminMenus, '/finance', 'epay').item.label, '在线充值')
  assert.equal(nav.findMenu(nav.adminMenus, '/agents', 'levels').item.label, '会员等级')
  assert.ok(!nav.adminMenus.find(item => item.path === '/settings').children.some(item => /release|announcements/.test(item.path)))
  assert.ok(!nav.agentMenus.some(item => item.children?.some(child => child.path.includes('announcements?tab=manage'))))
})
test('inventory defaults to finished assets and keeps manual goods in a separate tab', () => {
  assert.equal(nav.adminSidebarMenus.find(item => item.path === '/inventory').label, '库存管理')
  assert.equal(nav.findMenu(nav.adminMenus, '/inventory', undefined).item.label, '成品库存')
  assert.equal(nav.findMenu(nav.adminMenus, '/inventory', 'manual-inventory').item.label, '手动商品库存')
  assert.ok(!nav.adminMenus.find(item => item.path === '/accounts').children)
  assert.match(source('views/Workspace.vue'), /route\.path === '\/inventory' && route\.query\.tab !== 'manual-inventory'/)
})
test('both sidebars are 200px and collapse to 72px', () => {
  assert.match(source('layouts/KoiLayout.vue'), /:width="collapsed \? '72px' : '200px'"/)
})
test('old asset and delivery bookmarks preserve filters and details', () => {
  for (const [path, tab] of [['/accounts', 'assets'], ['/transactions', 'deliveries']]) {
    const query = { tab, asset: '15', q: 'fixture@example.test', status: 'delivered', page: '2' }
    assert.deepEqual(inventoryDestination(path, query), {
      path: '/inventory', query: { ...query, tab: 'assets' }, replace: true,
    })
    assert.equal(query.tab, tab)
  }
  for (const [path, tab] of [['/accounts', 'jobs'], ['/inventory', 'manual-inventory'], ['/transactions', 'orders']]) {
    assert.equal(inventoryDestination(path, { tab }), null)
  }
})
test('seat types use labeled color tags, with dark colors and neutral manual products', () => {
  const products = source('core/adminResources.ts').split('export const products: Resource = {')[1].split('export const manualInventory')[0]
  const definition = products.match(/\{ key: 'seat_type',[\s\S]*?format:[^\n]+ \}/)?.[0]
  assert.ok(definition)
  const column = runInNewContext(`(${definition})`, { isManualProduct: row => row.product_type === 'manual' })
  assert.equal(column.type, 'status')
  for (const [seat_type, tone, label] of [['standard', 'primary', '标准席位'], ['premium', 'warning', '高级席位'], ['unknown', 'info', '未记录']]) {
    assert.equal(column.statusTone({ seat_type }), tone)
    assert.equal(column.format({ seat_type }), label)
  }
  assert.equal(column.statusTone({ product_type: 'manual', seat_type: 'premium' }), 'info')
  assert.equal(column.format({ product_type: 'manual', seat_type: 'premium' }), '不适用')
  const table = source('components/DataTable.vue')
  assert.match(table, /:global\(html.dark\) \.table-status--premium\.el-tag--warning/)
  assert.match(table, /:global\(html.dark\) \.table-status--standard\.el-tag--primary/)
})
test('payment callback inputs are gone and merchant fields have aligned sections', () => {
  const settings = source('views/Settings.vue')
  assert.doesNotMatch(settings, /text\('(notify_url|return_url)'/)
  assert.match(settings, /inSection\('商户配置'/)
  assert.match(settings, /inSection\('支付方式'/)
})
test('announcements show excerpt, safe preview and explicit publish and pin controls', () => {
  const view = source('views/Announcements.vue')
  for (const text of ['notice-excerpt', 'showPreview', '置顶', '下架', '发布']) assert.ok(view.includes(text))
  assert.match(source('core/announcementMarkdown.ts'), /html: false/)
  assert.match(view, /<AnnouncementContent/)
  assert.match(view, /\/admin\/announcements\/\$\{row.id\}/)
})
test('manual caps never expand physical purchase limits', () => {
  const base = { supply_mode: 'instant', sellable_inventory_mode: 'manual', sellable_inventory: 8, available_seats: 2 }
  assert.equal(productPurchaseView({ ...base, seat_allocation_mode: 'order' }).limit, 2)
  assert.equal(productPurchaseView({ ...base, delivery_mode: 'json' }).limit, 2)
  assert.equal(productPurchaseView({ ...base, seat_allocation_mode: 'redeem' }).limit, 8)
  assert.equal(productPurchaseView({ ...base, sellable_inventory: 0 }).allowed, false)
})
