// All provider calls are intercepted; this never buys or queries a real seat.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const root = path.resolve(import.meta.dirname, '../..')
const origin = 'http://workspace-price.test'
const output = process.env.EVIDENCE_DIR
const playwrightModule = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const { chromium } = playwrightModule.default || playwrightModule
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
if (output) await fs.mkdir(output, { recursive: true })
const checks = []
try {
  for (const width of [1567, 390]) {
    const context = await browser.newContext({ viewport: { width, height: 910 } })
    const page = await context.newPage()
    const errors = [], writes = []
    let quote = null, failure = false, partial = false
    page.on('pageerror', error => errors.push(error.message))
    const team = {
      id: 1, account_id: 'synthetic-account', email: 'owner@example.test',
      team_name: '模拟报价工作区', plan_type: 'team', status: 'active', current_members: 2, max_members: 6,
      expires_at: '2026-10-04T03:14:38', warranty_standard_enabled: false, warranty_premium_enabled: false,
      billing_period_ends_at: '2026-10-03T21:14:38', billing_checked_at: '2026-09-28T09:00:00',
      standard_seat_availability: { remaining: 4, available: true },
      premium_seat_availability: { remaining: 0, available: false },
    }
    await context.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      assert.equal(url.origin, origin, 'Never contact real services')
      if (url.pathname === '/admin-v2/') return route.fulfill({ path: path.join(root, 'app/static/console/index.html') })
      if (url.pathname.startsWith('/static/')) {
        const file = path.resolve(root, 'app', '.' + url.pathname)
        assert(file.startsWith(path.join(root, 'app/static') + path.sep))
        return route.fulfill({ path: file })
      }
      if (url.pathname === '/console-api/session') return route.fulfill({ json: {
        principal: { role: 'super_admin', username: 'synthetic-admin', display_name: '本地验收' },
      } })
      if (url.pathname === '/console-api/login-config') return route.fulfill({ json: {
        site_name: '本地报价验收', site_logo: '/static/brand/black-cat-logo.png',
      } })
      if (url.pathname === '/admin/') return route.fulfill({ json: {
        teams: [{ ...team, seat_price_quote: quote }], stats: { total_teams: 1 }, pagination: { total: 1, current_page: 1 },
      } })
      if (request.method() === 'POST') {
        writes.push(url.pathname)
        assert.equal(url.pathname, '/admin/teams/1/seat-price-query')
        assert.deepEqual(request.postDataJSON(), {})
        if (failure) {
          quote = { ...quote, last_error: '报价查询失败，请稍后重试' }
          return route.fulfill({ status: 502, json: { success: false, error: quote.last_error } })
        }
        const standard = {
          amount: '138.22', currency: 'THB', cny_amount: '27.74', current_seats: 2, updated_seats: 3,
          queried_at: '2026-09-28T10:00:00', last_attempt_at: '2026-09-28T10:00:00',
          fx_date: '2026-09-28', fx_rate: '0.2007', fx_source: 'Frankfurter',
          renewal_at: '2026-10-03T13:14:38Z',
          provider_seat_type_verified: true, provider_seat_type: 'default', quote_status: 'live',
        }
        quote = {
          ...standard, seat_price_mode: 'independent',
          seat_price_basis: '分别预览新增 1 席当期应付费用，非整月单价；未购买席位',
          seat_prices: {
            standard,
            premium: {
              ...standard, amount: '691.11', cny_amount: '138.71', current_seats: 0, updated_seats: 1,
              provider_seat_type: 'prolite', queried_at: '2026-09-28T10:00:02',
              ...(partial ? { quote_status: 'stale', last_error: '上游查询失败' } : {}),
            },
          },
        }
        return route.fulfill({ json: { success: true, seat_price_quote: quote } })
      }
      return route.fulfill({ json: { success: true, available: false, items: [], unread_count: 0, version: '4.1.9' } })
    })
    await page.goto(origin + '/admin-v2/')
    const query = page.getByRole('button', { name: '查询新增一席报价：模拟报价工作区', exact: true })
    await query.waitFor()
    assert.match(await page.locator('.el-table__body .team-expiry-cell').innerText(), /2026-10-03/)
    assert.equal(writes.length, 0, 'Opening the workspace never queries a price')
    await query.click()
    await page.getByText('¥27.74', { exact: false }).first().waitFor()
    assert.match(await page.locator('.el-table__body .team-price-types').innerText(), /标准\s+约 ¥27.74/)
    assert.match(await page.locator('.el-table__body .team-price-types').innerText(), /高级\s+约 ¥138.71/)
    assert.doesNotMatch(await page.locator('.el-table__body .team-price-types').innerText(), /增席预览/)
    assert.equal(writes.length, 1)
    await page.getByRole('button', { name: '报价详情', exact: true }).click()
    const detail = page.locator('.el-popover:visible')
    await detail.waitFor()
    assert.match(await detail.innerText(), /THB 138.22/)
    assert.match(await detail.innerText(), /THB 691.11/)
    assert.match(await detail.innerText(), /标准席位预览\s+2 → 3/)
    assert.match(await detail.innerText(), /高级席位预览\s+0 → 1/)
    assert.match(await detail.innerText(), /2026-10-03 21:14:38/)
    assert.match(await detail.innerText(), /2026-10-04 03:14:38/)
    assert.match(await detail.innerText(), /2026-09-28 10:00:00/)
    assert.match(await detail.innerText(), /Frankfurter/)
    const bounds = await detail.boundingBox()
    assert(bounds.x >= 0 && bounds.x + bounds.width <= width + 1)
    assert(bounds.y >= 0 && bounds.y + bounds.height <= 911)
    if (output) await page.screenshot({ path: path.join(output, `seat-price-${width}.png`), fullPage: true, animations: 'disabled' })
    await page.reload()
    await query.waitFor()
    assert.match(await page.locator('.el-table__body .team-price-cell').innerText(), /27.74/)
    assert.equal(writes.length, 1, 'Reload only reads the saved quote')
    partial = true
    await query.click()
    await page.getByText('高级：上游查询失败（保留上次报价）', { exact: true }).first().waitFor()
    assert.match(await page.locator('.el-table__body .team-price-types').innerText(), /高级\s+约 ¥138.71/)
    failure = true
    await query.click()
    await page.locator('.el-message--error').getByText('报价查询失败，请稍后重试', { exact: true }).waitFor()
    assert.equal(await page.getByText('服务暂时不可用，请稍后重试。', { exact: true }).count(), 0)
    await page.getByText('查询失败 · 保留上次报价', { exact: true }).waitFor()
    assert.match(await page.locator('.el-table__body .team-price-cell').innerText(), /27.74/)
    assert.equal(writes.length, 3)
    assert.deepEqual(errors, [])
    checks.push({ width, explicit_query: true, persisted_quote: true, renewal_separate: true, failed_refresh_preserves_quote: true })
    await context.close()
  }
  console.log(JSON.stringify({ checks, real_provider_queries: 0, purchases: 0 }))
} finally {
  await browser.close()
}
