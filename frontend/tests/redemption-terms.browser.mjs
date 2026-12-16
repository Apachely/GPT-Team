// Render the real public template. Every response is local, with no redemption submitted.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'

const root = path.resolve(import.meta.dirname, '../..'), origin = 'http://redemption-terms.test'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const fixture = JSON.parse(execFileSync('python', ['-X', 'utf8', '-c', `
import json
from jinja2 import Environment, FileSystemLoader
from app.services.redemption_terms import preview
env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
print(json.dumps(dict(terms=preview(), html=env.get_template("user/redeem.html").render(
    app_version="synthetic", site_name="本地条款确认测试", announcements=[],
    turnstile_enabled=False, turnstile_site_key="", seat_template="classic", remaining_spots=5
))))
`], { cwd: root, encoding: 'utf8' }))
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
const checks = [], errors = []
async function open(width, mode = 'invite', height = 900) {
  const context = await browser.newContext({ viewport: { width, height } })
  const page = await context.newPage(), verifies = [], unexpected = []
  let fail = false
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'Never contact external services')
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: fixture.html })
    if (url.pathname.startsWith('/static/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static') + path.sep))
      return route.fulfill({ path: file })
    }
    if (url.pathname === '/redeem/terms') {
      assert.equal(request.method(), 'GET')
      return route.fulfill({ json: fixture.terms })
    }
    if (url.pathname === '/redeem/verify') {
      verifies.push(request.postDataJSON())
      if (fail) return route.fulfill({ status: 409, json: { detail: 'synthetic stale version' } })
      return route.fulfill({ json: { success: true, valid: true, teams: [], delivery_mode: mode === 'json' ? 'json' : 'invite',
        product: { name: 'Synthetic product' },
        ...(mode === 'multi_account' ? { warranty_session_token: 'synthetic-session', warranty: {
          redemption_policy: 'multi_account', warranty_state: 'active', warranty_start_mode: 'first_success',
          warranty_duration_hours: 24, max_redemptions: 5, used_redemptions: 0, reserved_redemptions: 0,
          max_bindings: 1, binding_count: 0, bindings: [], can_redeem: true, busy: false,
          seat_type: 'standard', server_now: new Date().toISOString(),
        } } : {}),
      } })
    }
    if (request.method() !== 'GET') {
      unexpected.push(url.pathname)
      return route.fulfill({ status: 500, json: { detail: 'No actual redemption allowed' } })
    }
    return route.fulfill({ json: { success: true, available_seats: 5 } })
  })
  await page.goto(origin)
  await page.waitForFunction(() => !!window.customerConfirm && !!window.warrantyRedemption)
  assert.equal(await page.locator('.redemption-email-warning').count(), 0)
  assert.equal(await page.locator('[class*="redemption-slider"]').count(), 0)
  await page.locator('#code').fill('SYNTHETIC-TERMS-CARD')
  const start = async () => {
    await page.locator('#verifyBtn').click()
    await page.locator('.customer-confirmation--terms[open]').waitFor()
  }
  return { page, verifies, start, setFailure: value => { fail = value }, close: async () => {
    assert.deepEqual(unexpected, [])
    await context.close()
  } }
}
async function accept(page) {
  assert.equal(await page.locator('.customer-confirmation input').count(), 0)
  assert(await page.locator('.customer-confirmation .customer-primary').isEnabled())
  await page.getByRole('button', { name: '我同意', exact: true }).click()
}
try {
  for (const width of [1440, 390, 320]) {
    const f = await open(width), { page } = f
    try {
      await f.start()
      const dialog = page.locator('.customer-confirmation--terms')
      assert.equal(f.verifies.length, 0, 'Showing terms must not verify the card')
      assert(await page.locator('#email').isDisabled())
      assert.equal(await dialog.locator('.confirmation-notice li').count(), fixture.terms.notice.length)
      const typography = await dialog.locator('.confirmation-notice li').evaluateAll(elements => elements.map(element => {
        const style = getComputedStyle(element)
        return { size: style.fontSize, weight: style.fontWeight, family: style.fontFamily, color: style.color }
      }))
      assert.equal(new Set(typography.map(style => JSON.stringify(style))).size, 1, 'All clauses use the same typography')
      assert.equal(typography[0].size, '14px')
      assert.equal(typography[0].weight, '400')
      assert.match(await dialog.locator('.confirmation-notice').innerText(), /一经发现，将销毁相关卡密并终止服务/)
      const button = dialog.locator('.customer-primary')
      assert.equal(await dialog.locator('input').count(), 0, 'No typing or checkbox is required')
      assert(await button.isEnabled())
      assert.equal(await button.innerText(), '我同意')
      assert.equal(f.verifies.length, 0)
      const bounds = await dialog.boundingBox()
      assert(bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= width + 1 && bounds.y + bounds.height <= 901)
      const layout = await dialog.evaluate(element => {
        const list = element.querySelector('.confirmation-notice')
        const actions = element.querySelector('.confirmation-actions')
        return { scrolls: list.scrollHeight > list.clientHeight, noticeBottom: list.getBoundingClientRect().bottom,
          actionsTop: actions.getBoundingClientRect().top, actionsBottom: actions.getBoundingClientRect().bottom,
          dialogBottom: element.getBoundingClientRect().bottom }
      })
      assert(layout.noticeBottom <= layout.actionsTop)
      assert(layout.actionsBottom < layout.dialogBottom)
      assert(await dialog.locator('.confirmation-actions button').evaluateAll(buttons => buttons.every(button => {
        const range = document.createRange()
        range.selectNodeContents(button)
        return range.getBoundingClientRect().height <= parseFloat(getComputedStyle(button).lineHeight) + 1
      })), 'Action labels must remain on one line')
      if (output) await page.screenshot({ path: path.join(output, `redemption-terms-${width}.png`), fullPage: true })
      assert(!layout.scrolls, `All terms fit without internal scrolling at ${width}px: ${JSON.stringify(bounds)}`)
      if (width === 1440) assert(bounds.height < 580, `Desktop terms stay compact: ${JSON.stringify(bounds)}`)
      if (width > 1000) {
        const column = await page.locator('.redeem-action-column').boundingBox()
        assert(Math.abs(bounds.x + bounds.width / 2 - (column.x + column.width / 2)) < 2, 'Modal belongs to the right column')
      }
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1))
      if (output) await page.screenshot({ path: path.join(output, `redemption-terms-${width}.png`), fullPage: true })
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'hidden' })
      assert.equal(f.verifies.length, 0)
      await f.start()
      await dialog.locator('.customer-secondary').click()
      assert.equal(f.verifies.length, 0)
      await f.start()
      await accept(page)
      await page.locator('#email').waitFor({ state: 'visible' })
      assert.equal(f.verifies.length, 1)
      assert.equal(f.verifies[0].terms_accepted, true)
      assert.equal(f.verifies[0].terms_acknowledgement, undefined)
      assert.equal(f.verifies[0].terms_version, fixture.terms.version)
      assert.equal(f.verifies[0].code, 'SYNTHETIC-TERMS-CARD')
      checks.push(`one-click agreement, cancel, pre-lookup gate, layout ${width}px`)
    } finally { await f.close() }
  }
  for (const mode of ['json', 'multi_account']) {
    const f = await open(1440, mode), { page } = f
    try {
      await f.start()
      assert.equal(f.verifies.length, 0)
      await accept(page)
      if (mode === 'json') await page.getByRole('button', { name: '领取成品 JSON' }).waitFor()
      else await page.locator('#warrantyModal[open]').waitFor()
      assert.equal(f.verifies.length, 1)
      checks.push(`${mode}: accepted terms continue existing verification only`)
    } finally { await f.close() }
  }
  {
    const f = await open(390, 'invite', 360), { page } = f
    try {
      await f.start()
      const dialog = page.locator('.customer-confirmation--terms')
      await dialog.locator('.customer-primary').scrollIntoViewIfNeeded()
      await accept(page)
      await page.locator('#email').waitFor({ state: 'visible' })
      assert.equal(f.verifies.length, 1)
      checks.push('short viewport keeps acknowledgement and confirmation reachable')
    } finally { await f.close() }
  }
  {
    const f = await open(390), { page } = f
    try {
      await f.start()
      await page.evaluate(() => { document.getElementById('code').value = 'OTHER-CARD' })
      await accept(page)
      await page.locator('.customer-confirmation').waitFor({ state: 'hidden' })
      assert.equal(f.verifies.length, 0, 'Changing the card invalidates the modal')
      checks.push('changing card while dialog open cannot verify a stale card')
    } finally { await f.close() }
  }
  {
    const f = await open(390), { page } = f
    try {
      f.setFailure(true)
      await f.start()
      await accept(page)
      await page.locator('#resultContent').waitFor({ state: 'visible' })
      await page.reload()
      await page.locator('#code').fill('SYNTHETIC-TERMS-CARD')
      f.setFailure(false)
      await f.start()
      assert(await page.locator('.customer-primary').isEnabled(), 'A retry requires a fresh click, not typed input')
      assert.equal(f.verifies.length, 1)
      await accept(page)
      await page.locator('#email').waitFor({ state: 'visible' })
      assert.equal(f.verifies.length, 2)
      checks.push('failed request retry requires a fresh button agreement')
    } finally { await f.close() }
  }
  assert.deepEqual(errors, [])
  console.log(JSON.stringify({ passed: checks.length, checks, page_errors: errors, real_redemptions: 0 }))
} finally { await browser.close() }
