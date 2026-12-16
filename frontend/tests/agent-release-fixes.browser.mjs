// UI regression evidence uses only synthetic responses; it never contacts production.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..')
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
const origin = 'http://agent-release.test'
const errors = [], requests = []
let distribution = true
const notices = [
  { id: 1, title: '平台功能升级说明', markdown: '标准与高级席位仍按工作区实际可分配数量兑换。', source: 'platform', updated_at: '2026-09-16T10:00:00+08:00' },
  { id: 2, title: '上级服务通知', markdown: '换绑完成后，请登录新邮箱并接受工作区邀请。', source: 'distribution', updated_at: '2026-09-16T11:00:00+08:00' },
]
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'No live service may be contacted')
    assert.equal(request.method(), 'GET', 'Viewing these pages must not mutate data')
    requests.push(url.pathname)
    if (url.pathname.startsWith('/agent-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname === '/static/brand/black-cat-logo.png') return route.fulfill({ contentType: 'image/png', body: await fs.readFile(path.join(root, 'app/static/brand/black-cat-logo.png')) })
    if (['/static/css/agent-announcements.css', '/static/js/vendor/markdown-it.min.js', '/static/js/agent-announcements.js'].includes(url.pathname)) {
      return route.fulfill({ contentType: url.pathname.endsWith('.css') ? 'text/css' : 'text/javascript',
        body: await fs.readFile(path.join(root, 'app', url.pathname.slice(1))) })
    }
    if (url.pathname.startsWith('/static/console/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static/console') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream', body: await fs.readFile(file) })
    }
    if (url.pathname === '/console-api/session') return route.fulfill({ json: { principal: { role: 'agent', username: 'acceptance-agent', display_name: '本地验收账号' } } })
    if (url.pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '3.0.1 修复验收 · 模拟数据', site_logo: '/static/brand/black-cat-logo.png' } })
    if (url.pathname === '/agent/profile') return route.fulfill({ json: { agent_summary: { distribution_enabled: distribution, cdk_enabled: distribution } } })
    if (url.pathname === '/agent/capabilities') return route.fulfill({ json: { distribution_enabled: distribution, can_view_cdks: true, can_issue_cdks: distribution } })
    if (url.pathname === '/agent/commerce/state') return route.fulfill({ json: { enabled: false } })
    if (url.pathname === '/agent/commerce/stats') return route.fulfill({ json: { sales_amount_minor: 12000, platform_sales_amount_minor: 10000, agent_markup_amount_minor: 2000, order_count: 3, cdk_recharge_amount_minor: 5000, cdk_redeemed_count: 1 } })
    if (url.pathname === '/agent/commerce/sales') return route.fulfill({ json: { total: 1, items: [{ order_id: 101, time: '2026-09-16T10:00:00+08:00', user: '合成客户', product: '高级质保席位 · 模拟订单', amount_minor: 12000, status: 'paid' }] } })
    if (url.pathname === '/agent/commerce/cdks') return route.fulfill({ json: { total: 0, items: [] } })
    if (url.pathname === '/agent/announcements') return route.fulfill({ json: { announcements: notices } })
    if (url.pathname === '/agent/distribution/announcements') return route.fulfill({ status: distribution ? 200 : 403, json: distribution ? { items: [] } : { detail: '未开通分销' } })
    errors.push('Unexpected request: ' + url.pathname)
    return route.fulfill({ status: 404, json: { detail: 'fixture not configured' } })
  })
  await page.goto(origin + '/agent-v2/commerce')
  await page.getByRole('heading', { name: '经营数据', exact: true }).waitFor()
  await page.getByText('高级质保席位 · 模拟订单', { exact: true }).waitFor()
  assert.equal(await page.getByRole('tab', { name: '销售明细', exact: true }).getAttribute('aria-selected'), 'true')
  assert.equal(await page.getByText('页面不存在', { exact: true }).count(), 0)
  await page.locator('.el-loading-mask:visible').first().waitFor({ state: 'hidden' })
  if (output) await page.screenshot({ path: path.join(output, '01-agent-commerce.png'), fullPage: true, animations: 'disabled' })

  await page.goto(origin + '/agent-v2/announcements?tab=received')
  for (const notice of notices) await page.getByText(notice.title, { exact: true }).waitFor()
  await page.getByRole('cell', { name: '上级客户', exact: true }).waitFor()
  await page.locator('.el-loading-mask:visible').first().waitFor({ state: 'hidden' })
  if (output) await page.screenshot({ path: path.join(output, '02-received-announcements.png'), fullPage: true, animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: '打开菜单', exact: true }).waitFor()
  await page.waitForFunction(() => document.querySelector('#workspace-navigation').getBoundingClientRect().right <= 1)
  const mobileHeading = await page.getByRole('heading', { name: '收到的公告', exact: true }).boundingBox()
  assert(mobileHeading && mobileHeading.x >= 0 && mobileHeading.x + mobileHeading.width <= 391, 'Mobile heading must fit the viewport')
  if (output) await page.screenshot({ path: path.join(output, '03-mobile-announcements.png'), fullPage: true, animations: 'disabled' })

  distribution = false
  await page.goto(origin + '/agent-v2/announcements?tab=manage')
  await page.waitForURL('**/agent-v2/announcements?tab=received')
  await page.getByText(notices[0].title, { exact: true }).waitFor()
  assert.equal(await page.getByText('管理客户公告', { exact: true }).count(), 0)
  assert(requests.includes('/agent/commerce/stats'))
  assert(requests.includes('/agent/announcements'))
  assert.deepEqual(errors, [])
  console.log('Passed: commerce mounted, first sales tab visible, platform/parent announcements, mobile rendering, non-distributor access, zero mutations; synthetic UI data only')
} finally { await browser.close() }
