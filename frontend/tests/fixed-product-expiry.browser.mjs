// Actual built console, synthetic responses only. No server or business mutations.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..'), origin = 'http://fixed-expiry.test'
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
const errors = [], writes = [], checks = []
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
let product = { id: 1, name: '统一到期测试商品', sku: 'FIXED-TEST', standard_price: 100,
  product_type: 'team', delivery_mode: 'invite', status: 'active', seat_type: 'standard',
  redemption_policy: 'standard', seat_allocation_mode: 'redeem', sellable_inventory_mode: 'auto',
  fixed_expires_at: '2030-01-01T09:00:00+08:00', expiry_mode: 'fixed', has_warranty: false,
  valid_duration_label: '统一到期 2030-01-01 09:00（北京时间）', workspace_team_ids: [], metadata: {} }
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, timezoneId: 'America/New_York' })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin)
    if (url.pathname.startsWith('/admin-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname.startsWith('/static/console/')) return route.fulfill({ path: path.resolve(root, 'app', '.' + url.pathname) })
    if (url.pathname === '/console-api/session') return route.fulfill({ json: { principal: { role: 'super_admin', username: 'synthetic' } } })
    if (url.pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '本地商品测试' } })
    if (url.pathname === '/admin/card-products/team-options') return route.fulfill({ json: { items: [] } })
    if (url.pathname === '/admin/card-products/1') {
      if (request.method() === 'PATCH') {
        const data = request.postDataJSON()
        writes.push(data)
        product = { ...product, ...data }
        return route.fulfill({ json: { success: true, product } })
      }
      return route.fulfill({ json: product })
    }
    if (url.pathname === '/admin/card-products') return route.fulfill({ json: { items: [product] } })
    assert.equal(request.method(), 'GET', `Unexpected mutation: ${url.pathname}`)
    return route.fulfill({ json: { items: [], announcements: [], notifications: [], total: 0, unread_count: 0 } })
  })
  await page.goto(origin + '/admin-v2/catalog?tab=products')
  await page.getByRole('columnheader', { name: '到期规则', exact: true }).waitFor()
  await page.getByRole('button', { name: '编辑', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '编辑商品', exact: true })
  const date = dialog.locator('[data-field="fixed_expires_at"] input')
  await date.waitFor()
  assert.equal(await date.inputValue(), '2030-01-01 09:00:00', 'Date uses Beijing time even in a US browser')
  for (const key of ['valid_hours_after_redeem', 'redeem_deadline_days', 'warranty_hours', 'delivery_delay_minutes']) {
    assert.equal(await dialog.locator(`[data-field="${key}"]`).count(), 0)
  }
  assert.match(await dialog.locator('.form-summary').innerText(), /统一到期.*2030.*09:00/)
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 })
    if (width < 800) {
      await page.waitForFunction(() => document.querySelector('.layout-aside').getBoundingClientRect().right <= 1)
    }
    await date.scrollIntoViewIfNeeded()
    const box = await date.boundingBox()
    assert(box.x >= 0 && box.x + box.width <= width)
    assert(await date.evaluate(element => {
      const box = element.getBoundingClientRect()
      return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === element
    }), 'The expiry input must not be covered by navigation or an overlay')
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1))
    if (output) await page.screenshot({ path: path.join(output, `fixed-product-${width}.png`) })
    checks.push(`fixed expiry form ${width}px, no duration fields`)
  }
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await dialog.waitFor({ state: 'hidden' })
  assert.equal(writes.at(-1).fixed_expires_at, '2030-01-01T09:00:00')
  assert.equal(writes.at(-1).valid_hours_after_redeem, undefined)
  await page.getByRole('button', { name: '编辑', exact: true }).click()
  await dialog.locator('[data-field="expiry_mode"]').getByText('按时长', { exact: true }).click()
  await dialog.locator('[data-field="valid_hours_after_redeem"]').waitFor()
  assert.equal(await date.count(), 0)
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await dialog.waitFor({ state: 'hidden' })
  assert.equal(writes.at(-1).fixed_expires_at, null)
  assert.equal(writes.at(-1).valid_hours_after_redeem, 720)
  checks.push('save/reopen and switch back clears fixed date; timezone stable')
  assert.deepEqual(errors, [])
  console.log(JSON.stringify({ checks, mock_saves: writes.length, live_writes: 0, errors }))
} finally { await browser.close() }
