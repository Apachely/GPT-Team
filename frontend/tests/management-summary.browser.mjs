// Synthetic data only. Every request is intercepted; no live wallet writes.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const root = path.resolve(import.meta.dirname, '../..')
const origin = 'http://management-summary.test'
const output = process.env.EVIDENCE_DIR
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
if (output) await fs.mkdir(output, { recursive: true })
const checks = []
try {
  for (const width of [1567, 390]) {
    const context = await browser.newContext({ viewport: { width, height: 910 } })
    const page = await context.newPage()
    const errors = [], writes = []
    page.on('pageerror', error => errors.push(error.message))
    const agent = { id: 2, agent_no: 'AG-DEMO', display_name: '模拟客户', email: 'demo@example.test',
      status: 'active', customer_type_label: '平台客户', distribution_status_label: '未授权',
      level_name: '黄金会员', discount_bps: 9500, balance_minor: 128640, balance_yuan: '1286.40' }
    const advice = { suggested_minor: 80000, balance_minor: 128640, principal_minor: 80000,
      earnings_minor: 40000, unverified_minor: 8640, debt_minor: 0, status: 'partial',
      reason: '仅计可追溯的充值本金', checked_at: '2026-09-28T15:00:00+08:00' }
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url())
      assert.equal(url.origin, origin)
      if (req.method() !== 'GET') writes.push(url.pathname)
      if (url.pathname.startsWith('/admin-v2/')) return route.fulfill({ path: path.join(root, 'app/static/console/index.html') })
      if (url.pathname.startsWith('/static/')) {
        const file = path.resolve(root, 'app', '.' + url.pathname)
        assert(file.startsWith(path.join(root, 'app/static') + path.sep))
        return route.fulfill({ path: file })
      }
      if (url.pathname === '/console-api/session') return route.fulfill({ json: {
        principal: { role: 'super_admin', username: 'synthetic-admin', display_name: '验收账号' },
      } })
      if (url.pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '模拟验收', site_logo: '/static/brand/black-cat-logo.png' } })
      if (url.pathname === '/admin/agents') return route.fulfill({ json: {
        items: [agent], pagination: { total: 30, current_page: 1, per_page: 25 },
        account_stats: { total: 35, active: 25, distributors: 4, disabled: 5, deleted: 5, available_balance_minor: 999900 },
      } })
      if (url.pathname === '/admin/agents/2') return route.fulfill({ json: { agent, recent_orders: [], refund_advice: advice } })
      if (url.pathname === '/admin/agents/2/refund-advice') return route.fulfill({ json: advice })
      if (url.pathname === '/admin/codes') return route.fulfill({ json: {
        codes: [{ id: 1, code: 'SYNTHETIC-CARD', status: 'unused', display_status: 'unused' }],
        card_products: [], pagination: { total: 200, current_page: 1, per_page: 25 },
        list_stats: { total: 200, used: 90, unused: 80, refunded: 20, invalid: 10 },
      } })
      return route.fulfill({ json: { success: true, items: [], available: false, unread_count: 0, version: '4.1.10' } })
    })
    await page.goto(origin + '/admin-v2/agents')
    const stats = page.getByLabel('客户统计')
    await stats.waitFor()
    assert.match(await stats.innerText(), /9999\.00/)
    assert.match(await page.locator('.el-table__header').first().innerText(), /当前等级/)
    assert.match(await page.locator('.el-table__header').first().innerText(), /当前折扣/)
    assert.match(await page.locator('.el-table__body').first().innerText(), /95%/)
    const layout = await stats.evaluate(el => ({
      client: document.documentElement.clientWidth,
      scroll: document.documentElement.scrollWidth,
      items: [...el.querySelectorAll('strong')].map(x => ({ client: x.clientWidth, scroll: x.scrollWidth })),
    }))
    assert(layout.scroll <= layout.client + 1, JSON.stringify(layout))
    assert(layout.items.every(x => x.scroll <= x.client + 1), JSON.stringify(layout))
    if (output) await page.screenshot({ path: path.join(output, `customers-${width}.png`), fullPage: true })
    await page.goto(origin + '/admin-v2/agents?detail=2')
    const drawer = page.getByRole('dialog')
    await drawer.getByText('余额退款建议', { exact: true }).waitFor()
    assert.match(await drawer.innerText(), /800\.00/)
    assert.match(await drawer.innerText(), /400\.00/)
    assert.match(await drawer.innerText(), /不是自动退款/)
    await drawer.locator('.refund-advice').scrollIntoViewIfNeeded()
    await page.waitForFunction(() => [...document.querySelectorAll('.el-drawer')].every(el =>
      el.getBoundingClientRect().right <= innerWidth + 1))
    assert(await drawer.locator('.refund-advice').evaluate(el => el.scrollWidth <= el.clientWidth + 1))
    if (output) await page.screenshot({ path: path.join(output, `refund-advice-${width}.png`), fullPage: true })
    await page.goto(origin + '/admin-v2/catalog?tab=codes')
    const cards = page.getByLabel('卡密统计')
    await cards.waitFor()
    assert.deepEqual(await cards.locator('strong').allTextContents(), ['200', '90', '20', '80', '10'])
    if (output) await page.screenshot({ path: path.join(output, `cards-${width}.png`), fullPage: true })
    assert.deepEqual(errors, [])
    assert.deepEqual(writes, [])
    checks.push({ width, summary: true, level_discount: true, refund_advice: true, no_live_writes: true })
    await context.close()
  }
  console.log(JSON.stringify({ checks }))
} finally { await browser.close() }
