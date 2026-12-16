// Synthetic UI acceptance. Real authentication/API rules are tested in Python.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..')
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
const origin = 'http://contact-gate.test'
const errors = []
let saved = false, prefilled = false, distributor = true
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1040 } })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url())
    assert.equal(url.origin, origin)
    const json = data => route.fulfill({ json: data })
    if (url.pathname.startsWith('/agent-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname.startsWith('/static/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'image/png', body: await fs.readFile(file) })
    }
    if (url.pathname === '/console-api/session') return json({ principal: { role: 'agent', username: 'synthetic-parent', display_name: '本地分销账号' } })
    if (url.pathname === '/console-api/login-config') return json({ site_name: '本地验收 · 合成数据', site_logo: '/static/brand/black-cat-logo.png' })
    if (url.pathname === '/agent/capabilities') return json({ distribution_enabled: distributor, contact_required: distributor, contact_profile_required: distributor && !saved })
    if (url.pathname === '/agent/profile') return json({
      profile: { display_name: '本地分销账号', contact_required: distributor, contact_profile_required: distributor && !saved },
      agent_summary: { display_name: '本地分销账号', agent_no: 'AG-LOCAL-ONLY', email: 'parent@example.test',
        customer_type_label: distributor ? '分销商' : '普通会员', direct_descendant_count: 3, distribution_enabled: distributor, balance_minor: 0 },
    })
    if (url.pathname === '/agent/profile/channel') {
      if (req.method() !== 'GET') {
        assert.equal(req.method(), 'PATCH')
        const body = req.postDataJSON()
        assert.equal(body.contact_type, 'email')
        assert.equal(body.contact_value, 'support@example.test')
        assert.equal(body.enabled, true)
        assert.equal(body.contact_validity_confirmed, true)
        assert.equal(body.purchase_url, '')
        saved = true
      }
      return json({ success: true, channel: {}, own: { contact_type: saved || prefilled ? 'email' : '', contact_value: saved || prefilled ? 'support@example.test' : '', enabled: true, contact_validity_confirmed: saved, prefilled_from_application: prefilled && !saved } })
    }
    if (distributor && !saved) return route.fulfill({ status: 428, json: { detail: { code: 'CONTACT_PROFILE_REQUIRED', message: '请先填写并公开联系方式' } } })
    if (url.pathname === '/agent/commerce/state') return json({ enabled: false })
    if (url.pathname === '/agent/announcements') return json({ announcements: [] })
    if (url.pathname === '/agent/cdks') return json({ success: true, can_issue_cdks: false, total: 0, items: [] })
    if (url.pathname === '/agent/ledger') return json({
      ledger: [], agent_summary: { balance_minor: 0, level_name: '普通会员' },
      purchase_channel: { source_kind: 'agent', source_display_name: '合成分销商', contact_type: 'email', contact_value: 'support@example.test' },
    })
    errors.push('Unexpected request: ' + url.pathname)
    return route.fulfill({ status: 404, json: {} })
  })
  const screenshot = async name => {
    await page.locator('.el-loading-mask:visible').first().waitFor({ state: 'hidden' })
    if (output) await page.screenshot({ path: path.join(output, name), fullPage: true, animations: 'disabled' })
  }
  await page.goto(origin + '/agent-v2/cdks')
  await page.getByText('请完善分销联系方式', { exact: true }).waitFor()
  await page.getByRole('heading', { name: '客户联系方式', exact: true }).waitFor()
  assert.equal(new URL(page.url()).pathname, '/agent-v2/profile')
  assert.equal(await page.locator('.layout-menu-scroller .el-menu-item').count(), 1)
  await page.getByRole('switch', { name: '向客户公开' }).isDisabled().then(value => assert(value))
  await page.keyboard.press('Escape')
  assert.equal(await page.getByRole('dialog').count(), 1)
  await screenshot('09-contact-required-desktop.png')
  await page.getByRole('button', { name: '保存并启用业务功能' }).click()
  await page.getByText('请填写联系方式类型和内容', { exact: true }).waitFor()
  assert.equal(saved, false)
  await page.setViewportSize({ width: 390, height: 844 })
  await screenshot('10-contact-required-mobile.png')
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1))
  const field = await page.getByRole('textbox', { name: '联系方式', exact: true }).boundingBox()
  assert(field && field.width > 80 && field.x >= 0 && field.x + field.width <= 391)
  await page.setViewportSize({ width: 1440, height: 1040 })
  prefilled = true
  await page.reload()
  await page.getByText('申请资料 · 待本人确认公开', { exact: true }).waitFor()
  assert.equal(await page.getByRole('textbox', { name: '联系方式', exact: true }).inputValue(), 'support@example.test')
  assert.equal(saved, false)
  await screenshot('13-private-contact-prefill.png')
  await page.getByRole('button', { name: '保存并启用业务功能' }).click()
  await page.getByText('请确认联系方式真实有效并同意公开', { exact: true }).waitFor()
  assert.equal(saved, false)
  await page.getByText('本人确认联系方式真实有效、可联系，并同意向客户公开', { exact: true }).click()
  assert(await page.getByRole('checkbox', { name: '本人确认联系方式真实有效、可联系，并同意向客户公开' }).isChecked())
  await page.getByRole('button', { name: '保存并启用业务功能' }).click()
  await page.getByText('请完善分销联系方式', { exact: true }).waitFor({ state: 'hidden' })
  assert(saved)
  assert(await page.locator('.layout-menu-scroller .el-menu-item').count() > 1)
  await screenshot('11-contact-unlocked.png')
  await page.goto(origin + '/agent-v2/cdks')
  await page.getByRole('heading', { name: '直接生成记录', exact: true }).waitFor()
  assert.equal(new URL(page.url()).pathname, '/agent-v2/cdks')
  await page.goto(origin + '/agent-v2/funds')
  await page.getByText('support@example.test', { exact: true }).waitFor()
  assert.equal(await page.getByRole('button', { name: '复制联系方式', exact: true }).count(), 1)
  await screenshot('12-child-recharge-contact.png')
  distributor = false
  saved = false
  await page.goto(origin + '/agent-v2/cdks')
  await page.getByRole('heading', { name: '直接生成记录', exact: true }).waitFor()
  assert.equal(await page.getByRole('dialog').count(), 0)
  assert.deepEqual(errors, [])
  const result = { passed: true, synthetic: true, cases: ['distributor mandatory modal', 'business menus blocked', 'Escape cannot dismiss', 'empty save rejected', 'explicit validity confirmation', 'mandatory visibility', 'mobile fits', 'private application prefills without auto-saving', 'ordinary members not blocked', 'no purchase URL required', 'business unlocked without login', 'distributor contact visible on recharge page'] }
  if (output) await fs.writeFile(path.join(output, '../contact-browser-verification.json'), JSON.stringify(result, null, 2))
  console.log(JSON.stringify(result))
} finally { await browser.close() }
