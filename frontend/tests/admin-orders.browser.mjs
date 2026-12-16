// Run after npm run build. Every browser request is served from synthetic fixtures.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..')
const origin = 'http://admin-orders.test'
const agent = { id: 55, agent_no: 'AG-SYNTHETIC', username: 'synthetic-agent', display_name: '合成代理', email: 'agent@example.test', status: 'active' }
const target = { id: 322, order_no: 'ORD-00000322', agent_id: agent.id, agent_no: agent.agent_no, agent_name: agent.display_name,
  product_name: '合成商品', quantity: 1, total_amount: 3900, refunded_amount: 0, status: 'paid', status_label: '已发卡',
  payment_status_label: '已支付', created_at: '2026-09-12T10:00:00+08:00' }
const requests = [], errors = []
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'No live service may be contacted')
    assert.equal(request.method(), 'GET', 'Order lookup must not change business data')
    if (url.pathname.startsWith('/admin-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname.startsWith('/static/console/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static/console') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream', body: await fs.readFile(file) })
    }
    if (url.pathname === '/console-api/session') return route.fulfill({ json: { principal: { role: 'super_admin', username: 'synthetic-admin' } } })
    if (url.pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '订单验收', site_logo: '' } })
    if (url.pathname === '/admin/agent-orders') {
      requests.push(Object.fromEntries(url.searchParams))
      const filtered = url.searchParams.has('q') || url.searchParams.has('agent_id')
      const pageNumber = Number(url.searchParams.get('page') || 1), size = Number(url.searchParams.get('per_page') || 25)
      const row = filtered ? target : { ...target, id: 600 + pageNumber, order_no: `ORD-0000060${pageNumber}` }
      return route.fulfill({ json: { items: [row], pagination: { current_page: pageNumber, per_page: size, total: filtered ? 1 : 61 } } })
    }
    if (/^\/admin\/agent-orders\/\d+$/.test(url.pathname)) {
      if (url.pathname.endsWith('/999')) return route.fulfill({ status: 404, json: { detail: '订单不存在' } })
      return route.fulfill({ json: { order: { ...target, items: [{ product_name: '合成商品', unit_price: 3900,
        allocations: [{ id: 1, code: 'SYNTHETIC-LOOKUP-CARD', status: 'allocated', redemption_policy: 'ordinary' }] }] } } })
    }
    if (url.pathname === '/admin/agents') return route.fulfill({ json: { items: [agent], pagination: { current_page: 1, per_page: 25, total: 1 } } })
    if (url.pathname === '/admin/agents/55') return route.fulfill({ json: { agent, recent_orders: [target] } })
    return route.fulfill({ json: { items: [], rows: [], notifications: [], announcements: [], total: 0, unread_count: 0 } })
  })

  await page.goto(origin + '/admin-v2/transactions?tab=orders')
  await page.getByRole('button', { name: 'ORD-00000601', exact: true }).waitFor()
  await page.getByRole('textbox', { name: '搜索', exact: true }).fill('SYNTHETIC-LOOKUP-CARD')
  await page.getByRole('button', { name: '查询', exact: true }).click()
  await page.getByRole('button', { name: target.order_no, exact: true }).waitFor()
  assert(requests.some(query => query.q === 'SYNTHETIC-LOOKUP-CARD' && query.page === '1'), 'Keyword must reach server search')
  assert.equal(await page.getByRole('columnheader', { name: '代理编号', exact: true }).count(), 1)
  await page.getByRole('button', { name: target.order_no, exact: true }).click()
  const orderDrawer = page.getByRole('dialog', { name: '订单详情', exact: true })
  await orderDrawer.getByText('SYNTHETIC-LOOKUP-CARD', { exact: true }).waitFor()
  assert.equal(new URL(page.url()).searchParams.get('order'), '322')
  for (const text of ['所属代理', agent.display_name, '代理编号', agent.agent_no, '合成商品']) assert((await orderDrawer.innerText()).includes(text))
  await page.goBack()
  await orderDrawer.waitFor({ state: 'hidden' })
  assert.equal(new URL(page.url()).searchParams.get('q'), 'SYNTHETIC-LOOKUP-CARD')
  await page.getByRole('button', { name: '订单详情', exact: true }).click()
  await orderDrawer.getByText('SYNTHETIC-LOOKUP-CARD', { exact: true }).waitFor()
  await orderDrawer.locator('.el-drawer__close-btn').click()
  await orderDrawer.waitFor({ state: 'hidden' })
  assert.equal(new URL(page.url()).searchParams.get('order'), null)
  assert.equal(new URL(page.url()).searchParams.get('q'), 'SYNTHETIC-LOOKUP-CARD')
  await page.getByRole('button', { name: '重置', exact: true }).click()
  await page.getByRole('button', { name: 'ORD-00000601', exact: true }).waitFor()
  await page.locator('.el-pagination .btn-next').click()
  await page.getByRole('button', { name: 'ORD-00000602', exact: true }).waitFor()
  assert(requests.some(query => query.page === '2' && query.per_page === '25' && !query.q), 'Pagination must request the next server page')

  await page.goto(origin + '/admin-v2/agents?tab=agents')
  await page.getByRole('button', { name: '详情', exact: true }).click()
  const agentDrawer = page.getByRole('dialog', { name: '代理详情', exact: true })
  await agentDrawer.getByRole('button', { name: target.order_no, exact: true }).click()
  await orderDrawer.getByText('SYNTHETIC-LOOKUP-CARD', { exact: true }).waitFor()
  assert.equal(new URL(page.url()).searchParams.get('agent_id'), '55')
  assert.equal(new URL(page.url()).searchParams.get('order'), '322')
  await page.reload()
  await orderDrawer.getByText('SYNTHETIC-LOOKUP-CARD', { exact: true }).waitFor()
  await page.goto(origin + '/admin-v2/agents?tab=agents')
  await page.getByRole('button', { name: '详情', exact: true }).click()
  await agentDrawer.getByRole('button', { name: '查看该代理全部订单', exact: true }).click()
  await page.getByRole('button', { name: target.order_no, exact: true }).waitFor()
  assert(requests.some(query => query.agent_id === '55'), 'Agent history must use the selected owner filter')
  assert.equal(new URL(page.url()).searchParams.get('order'), null)

  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: target.order_no, exact: true }).click()
  await orderDrawer.getByText('SYNTHETIC-LOOKUP-CARD', { exact: true }).waitFor()
  assert(await orderDrawer.getByText(agent.agent_no, { exact: true }).isVisible())
  await page.goto(origin + '/admin-v2/transactions?tab=orders&order=999')
  await orderDrawer.getByText('订单不存在', { exact: true }).waitFor()
  assert.equal(await orderDrawer.getByText('SYNTHETIC-LOOKUP-CARD', { exact: true }).count(), 0)
  assert.deepEqual(errors, [])
  console.log('Passed: server search and pagination, order links, detail action, back/close/reload, agent history, mobile, and missing order; zero mutations')
} finally {
  await browser.close()
}
