// Run only against the explicitly marked disposable Epay preview, never live data.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const base = process.env.CONSOLE_TEST_URL || 'http://127.0.0.1:8033'
assert.equal(new URL(base).hostname, '127.0.0.1')
const marker = await fetch(base + '/preview/epay-limit')
assert.deepEqual(await marker.json(), { fixture: 'epay-limit-disposable' })
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
const errors = [], writes = []
try {
  const admin = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
  const page = await admin.newPage()
  page.on('pageerror', error => errors.push(error.message))
  await admin.route('**/*', route => {
    assert.equal(new URL(route.request().url()).origin, base, 'Preview must not contact an external service')
    return route.continue()
  })
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/admin/settings/epay') {
      writes.push(request.postDataJSON())
    }
  })
  const settingsPath = '/admin-v2/settings?tab=business&section=' + encodeURIComponent('\u5145\u503c\u8bbe\u7f6e')
  const group = page.locator('[data-setting="epay"]')
  const input = group.getByRole('spinbutton')
  const save = page.locator('.settings-savebar .el-button--primary')
  const saved = async () => {
    const response = page.waitForResponse(response => response.url().endsWith('/admin/settings/epay') && response.request().method() === 'POST')
    await save.click()
    const result = await response
    assert.equal(result.status(), 200, await result.text())
    await page.waitForFunction(() => document.querySelector('.settings-savebar .el-button--primary')?.disabled === true)
  }
  await page.goto(base + '/preview/admin')
  await page.goto(base + settingsPath)
  await input.waitFor()
  await input.fill('250.25')
  await input.blur()
  await saved()
  assert.equal(writes.at(-1).max_amount_points, 250.25)
  assert(!Object.hasOwn(writes.at(-1), 'merchant_secret'), 'Saving limit must preserve the saved secret')
  await page.reload()
  assert.equal(await input.inputValue(), '250.25')
  console.log('PASS admin save, precise points, secret preservation and reload')

  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 900 })
    await input.scrollIntoViewIfNeeded()
    const rectangle = await input.boundingBox()
    assert(rectangle.x >= 0 && rectangle.x + rectangle.width <= width, 'Limit control must fit viewport')
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1))
    if (output) await page.screenshot({ path: path.join(output, `payment-limit-admin-${width}.png`), fullPage: true })
  }
  console.log('PASS desktop and mobile limit layout')

  const agent = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
  const member = await agent.newPage()
  member.on('pageerror', error => errors.push(error.message))
  await agent.route('**/*', route => {
    assert.equal(new URL(route.request().url()).origin, base, 'Preview must not contact an external gateway')
    return route.continue()
  })
  await member.goto(base + '/preview/agent')
  await member.goto(base + '/agent-v2/recharge')
  const amount = member.locator('#online-recharge-amount')
  await amount.waitFor()
  assert.equal(await amount.getAttribute('aria-valuemax'), '250.25')
  assert.match(await member.locator('.amount-limit').innerText(), /250\.25/)
  for (const value of await member.locator('.amount-options button strong').allTextContents()) {
    assert(Number(value.replaceAll(',', '')) <= 250.25)
  }
  await amount.fill('999')
  await amount.blur()
  assert.equal(await amount.inputValue(), '250.25')
  if (output) await member.screenshot({ path: path.join(output, 'payment-limit-member.png'), fullPage: true })
  console.log('PASS member limit display, input bounds and quick amounts')

  await page.setViewportSize({ width: 1440, height: 1000 })
  await input.fill('20.05')
  await input.blur()
  await saved()
  // Member still has the old page open. The backend must reject its stale quote.
  const token = (await agent.cookies()).find(cookie => cookie.name === 'csrf_token')?.value
  assert(token)
  for (const method of ['alipay', 'wxpay']) {
    const response = await agent.request.post(base + '/agent/recharge/online', {
      headers: { 'X-CSRF-Token': token, Origin: base },
      data: { amount_points: '20.06', payment_type: method },
    })
    assert.equal(response.status(), 422)
    assert.match(await response.text(), /20\.05/)
  }
  await member.reload()
  assert.equal(await amount.getAttribute('aria-valuemax'), '20.05')
  assert.deepEqual((await (await agent.request.get(base + '/agent/recharge/online')).json()).items, [])
  console.log('PASS stale page cannot bypass lower limit; no payment orders created')
  assert.deepEqual(errors, [])
} finally {
  await browser.close()
}
