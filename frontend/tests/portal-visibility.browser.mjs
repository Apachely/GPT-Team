// All data is synthetic. No production requests or real credentials are used.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..')
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
const origin = 'http://portal-visibility.test'
const errors = [], requests = []
let issuing = true, capabilityFailure = false, generated = false
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url())
    assert.equal(url.origin, origin)
    requests.push(url.pathname + url.search)
    const json = data => route.fulfill({ json: data })
    if (url.pathname.startsWith('/agent-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname.startsWith('/static/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'image/png', body: await fs.readFile(file) })
    }
    if (url.pathname === '/console-api/session') return json({ principal: { role: 'agent', username: 'local-fixture', display_name: '本地合成验收' } })
    if (url.pathname === '/console-api/login-config') return json({ site_name: '3.7.0 候选验收 · 非生产数据', site_logo: '/static/brand/black-cat-logo.png' })
    if (url.pathname === '/agent/capabilities') return capabilityFailure ? route.fulfill({ status: 503, json: { detail: '模拟瞬时网络失败' } }) : json({ distribution_enabled: issuing, can_issue_cdks: issuing, can_view_cdks: true })
    if (url.pathname === '/agent/commerce/state') return json({ enabled: false })
    if (url.pathname === '/agent/announcements') return json({ announcements: [] })
    if (url.pathname === '/agent/cdks') {
      if (req.method() === 'POST') {
        assert(issuing)
        assert.equal(req.postDataJSON().recipient_type, 'agent')
        generated = true
        return json({ success: true, cdk: { plaintext_code: 'CDK-SYNTHETIC-NOT-VALID' } })
      }
      if (url.searchParams.get('status') === 'refunded') return json({ success: true, can_issue_cdks: issuing, total: 1, items: [{ id: 3, code: '****REFUND', face_value_minor: 800, status: 'refunded' }] })
      return json({ success: true, can_issue_cdks: issuing, total: generated ? 2 : 1, items: [
        ...(generated ? [{ id: 2, code: '****NEW002', code_available: true, face_value_minor: 10000, recipient_type: 'agent', status: 'unused' }] : []),
        { id: 1, code: '****OLD001', code_available: true, face_value_minor: 800, recipient_type: 'agent', status: 'redeemed', created_at: '2026-09-19T10:00:00+08:00' },
      ] })
    }
    if (/^\/agent\/cdks\/[12]\/plaintext$/.test(url.pathname)) return json({ success: true, code: 'CDK-SYNTHETIC-NOT-VALID', message: 'CDK #2' })
    if (url.pathname === '/agent/ledger') return json({ ledger: [{
      id: 1, created_at: '2026-09-20T16:16:57+08:00', type_label: 'CDK 面值冻结', amount_minor: -100,
      balance_minor: 1540, reference_no: '会员 CDK #2', description: '发行 CDK，面值已冻结',
      cdk_manageable: true, cdk_id: '2',
    }], pagination: { current_page: 1, total: 1, per_page: 20 } })
    if (url.pathname === '/agent/cdks/imported') return json({ success: true, can_issue_cdks: issuing, total: 1, items: [{ id: 5, code_prefix: 'EXTERNAL', amount_minor: 500, status: 'unused', redemption_kind: 'wallet' }] })
    if (url.pathname === '/agent/network') {
      const second = url.searchParams.get('page') === '2'
      const rows = Array.from({ length: second ? 5 : 20 }, (_, i) => ({
        id: (second ? 21 : 1) + i, agent_no: `AG-LOCAL${(second ? 21 : 1) + i}`, display_name: `合成客户 ${(second ? 21 : 1) + i}`,
        email: 'customer@example.test', contact_type: 'QQ', contact_value: 'synthetic-10086',
        balance_minor: 1234, consumption_minor: 5678, customer_type_label: '直属客户', status: i === 0 ? 'disabled' : 'active',
        distribution_status_label: '未授权', commission_minor: 40, direct_customer_count: 0,
      }))
      return json({ network: rows, network_summary: { direct_count: 25 }, pagination: { current_page: second ? 2 : 1, total: 25, per_page: 20, total_pages: 2 } })
    }
    errors.push('Unexpected request: ' + url.pathname)
    return route.fulfill({ status: 404, json: { detail: 'Not configured' } })
  })
  const shot = async name => {
    await page.locator('.el-loading-mask:visible').first().waitFor({ state: 'hidden' })
    await page.locator('.el-message').first().waitFor({ state: 'hidden' })
    if (output) await page.screenshot({ path: path.join(output, name), fullPage: true, animations: 'disabled' })
  }
  await page.goto(origin + '/agent-v2/cdks')
  await page.getByRole('cell', { name: '****OLD001', exact: true }).waitFor()
  await page.getByRole('button', { name: '直接生成 CDK', exact: true }).click()
  await page.getByRole('button', { name: '生成 CDK', exact: true }).click()
  await page.getByRole('cell', { name: '****NEW002', exact: true }).waitFor()
  await page.keyboard.press('Escape')
  await page.getByRole('row').filter({ hasText: '****NEW002' }).getByRole('button', { name: '查看卡密' }).click()
  await page.getByRole('textbox', { name: '操作结果内容' }).waitFor()
  assert.equal(await page.getByRole('textbox', { name: '操作结果内容' }).inputValue(), 'CDK-SYNTHETIC-NOT-VALID')
  await shot('06-reopen-generated-cdk.png')
  await page.keyboard.press('Escape')
  await shot('01-generated-cdks.png')
  await page.goto(origin + '/agent-v2/cdks?tab=cdks')
  await page.getByRole('cell', { name: 'EXTERNAL', exact: true }).waitFor()
  assert.equal(await page.getByRole('button', { name: '直接生成 CDK', exact: true }).count(), 0)
  await shot('02-imported-cdks.png')
  issuing = false
  await page.goto(origin + '/agent-v2/cdks')
  await page.getByRole('cell', { name: '****OLD001', exact: true }).waitFor()
  assert.equal(await page.getByRole('button', { name: '直接生成 CDK', exact: true }).count(), 0)
  await page.getByRole('button', { name: '查看卡密', exact: true }).first().click()
  assert.equal(await page.getByRole('textbox', { name: '操作结果内容' }).inputValue(), 'CDK-SYNTHETIC-NOT-VALID')
  await page.keyboard.press('Escape')
  await shot('03-revoked-owner-history.png')
  await page.getByRole('combobox', { name: '状态', exact: true }).press('Enter')
  await page.getByRole('option', { name: '已退款', exact: true }).click()
  await page.getByRole('button', { name: '查询', exact: true }).click()
  await page.getByRole('cell', { name: '****REFUND', exact: true }).waitFor()
  assert(requests.some(url => url.includes('/agent/cdks?') && url.includes('status=refunded')))
  await shot('14-refunded-cdk-filter.png')
  await page.goto(origin + '/agent-v2/funds')
  await page.getByRole('button', { name: '会员 CDK #2', exact: true }).waitFor()
  await shot('07-wallet-cdk-link.png')
  await page.getByRole('button', { name: '会员 CDK #2', exact: true }).click()
  await page.getByRole('cell', { name: '****NEW002', exact: true }).waitFor()
  assert.equal(new URL(page.url()).searchParams.get('cdk_id'), '2')
  assert(requests.some(url => url.includes('/agent/cdks?') && url.includes('cdk_id=2')))
  await page.getByRole('button', { name: '返回来源页面' }).click()
  await page.getByRole('button', { name: '会员 CDK #2', exact: true }).waitFor()
  await page.goto(origin + '/agent-v2/network')
  await page.getByRole('cell', { name: 'AG-LOCAL1', exact: true }).waitFor()
  await page.getByRole('cell', { name: 'customer@example.test', exact: true }).first().waitFor()
  await page.getByRole('cell', { name: 'QQ synthetic-10086', exact: true }).first().waitFor()
  await shot('04-direct-customers.png')
  await page.getByRole('button', { name: '下一页', exact: true }).click()
  await page.getByRole('cell', { name: 'AG-LOCAL21', exact: true }).waitFor()
  capabilityFailure = true
  await page.evaluate(() => window.dispatchEvent(new Event('console:contact-saved')))
  await page.getByRole('cell', { name: 'AG-LOCAL21', exact: true }).waitFor()
  await page.goto(origin + '/agent-v2/network')
  await page.getByText('账户状态暂未加载', { exact: true }).waitFor()
  assert.equal(await page.getByRole('cell', { name: 'AG-LOCAL1', exact: true }).count(), 0)
  capabilityFailure = false
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await page.getByRole('cell', { name: 'AG-LOCAL1', exact: true }).waitFor()
  assert.equal(new URL(page.url()).pathname, '/agent-v2/network')
  await page.setViewportSize({ width: 390, height: 844 })
  await shot('05-mobile-customer-list.png')
  const heading = await page.getByRole('heading', { name: '直属客户', exact: true }).boundingBox()
  assert(heading && heading.x >= 0 && heading.x + heading.width <= 391)
  await page.goto(origin + '/agent-v2/cdks')
  await page.getByRole('button', { name: '查看卡密', exact: true }).first().click()
  await page.getByRole('textbox', { name: '操作结果内容' }).waitFor()
  await shot('08-mobile-cdk-reveal.png')
  const drawer = await page.getByRole('textbox', { name: '操作结果内容' }).boundingBox()
  assert(drawer && drawer.x >= 0 && drawer.x + drawer.width <= 391)
  assert(requests.some(url => url.includes('/agent/network?') && url.includes('page=2')))
  assert.deepEqual(errors, [])
  console.log(JSON.stringify({ passed: true, cases: ['generated default and create refresh', 'reopen plaintext after dialog closed', 'imported navigation', 'revoked owner history and code reveal', 'refunded filter', 'wallet to CDK and return', 'paginated customers', 'transient capability failure preserves known state', 'first capability failure blocks until retry', 'mobile list and code reveal fit'], synthetic: true }))
} finally { await browser.close() }
