// All requests use synthetic fixtures, including the production-built console files.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..'), origin = 'http://audit-log.test'
const artifacts = process.env.AUDIT_LOG_ARTIFACTS
const rows = [
  { id: 1, created_at: '2026-09-12T03:30:03+08:00', actor_type: 'anonymous', actor_name: null, actor_display: '匿名请求 · 203.0.113.8',
    action: 'auth.access.denied', action_label: '读取代理席位库存', target_label: null, target_display: '代理可用席位库存',
    result: 'denied', result_label: '已拒绝', message: '未登录或登录会话已失效', failure_reason: '未登录或登录会话已失效',
    reason_recorded: true, error_code: 'not_authenticated', method: 'GET', path: '/agent/seat-inventory', http_status: 401,
    request_id: 'synthetic-inventory-request', ip: '203.0.113.8', details: { requested_action: 'agent.inventory.read' } },
  { id: 2, created_at: '2026-09-12T03:29:54+08:00', actor_type: 'anonymous', actor_name: null, actor_display: '匿名请求',
    action: 'agent.login', action_label: '代理登录', target_display: '代理登录会话', result: 'failure', result_label: '失败',
    message: '历史日志未记录具体原因（HTTP 400）', failure_reason: '历史日志未记录具体原因（HTTP 400）', reason_recorded: false,
    method: 'POST', path: '/agent/auth/login', http_status: 400, request_id: 'synthetic-login-request', details: { response_complete: true } },
]
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })
  const errors = [], requests = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'No live service may be contacted')
    assert.equal(request.method(), 'GET', 'Audit inspection must not change business data')
    if (url.pathname.startsWith('/admin-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname.startsWith('/static/console/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static/console') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream', body: await fs.readFile(file) })
    }
    if (url.pathname === '/console-api/session') return route.fulfill({ json: { principal: { role: 'super_admin', username: 'synthetic-admin' } } })
    if (url.pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '日志验收', site_logo: '' } })
    if (url.pathname === '/admin/operation-logs/api') {
      requests.push(Object.fromEntries(url.searchParams))
      return route.fulfill({ json: { items: rows, pagination: { page: 1, total: rows.length, per_page: 50 } } })
    }
    if (/^\/admin\/operation-logs\/api\/\d+$/.test(url.pathname)) return route.fulfill({ json: { item: rows.find(row => String(row.id) === url.pathname.split('/').at(-1)) } })
    return route.fulfill({ json: { items: [], rows: [], notifications: [], total: 0, unread_count: 0 } })
  })
  await page.goto(origin + '/admin-v2/settings?tab=audit')
  const tableRow = text => page.locator('.el-table__body tbody tr').filter({ hasText: text }).first()
  await tableRow('读取代理席位库存').waitFor()
  assert.match(await tableRow('读取代理席位库存').innerText(), /匿名请求.*代理可用席位库存.*未登录/s)
  assert.match(await tableRow('代理登录').innerText(), /代理登录会话.*历史日志未记录具体原因/s)
  assert.doesNotMatch(await tableRow('代理登录').innerText(), /密码错误|凭据错误/)
  await page.getByRole('textbox', { name: '搜索', exact: true }).fill('/agent/seat-inventory')
  await page.getByRole('button', { name: '查询', exact: true }).click()
  await page.waitForFunction(() => new URL(location.href).searchParams.get('q') === '/agent/seat-inventory')
  await page.waitForTimeout(80)
  assert(requests.some(query => query.keyword === '/agent/seat-inventory'))
  if (artifacts) { await fs.mkdir(artifacts, { recursive: true }); await page.screenshot({ path: path.join(artifacts, 'audit-list-desktop.png') }) }
  await tableRow('读取代理席位库存').getByRole('button', { name: '详情', exact: true }).click()
  const drawer = page.getByRole('dialog', { name: '操作日志详情', exact: true })
  await drawer.getByText('synthetic-inventory-request', { exact: true }).waitFor()
  for (const value of ['GET /agent/seat-inventory', '401', '来源 IP', '203.0.113.8', 'not_authenticated']) assert((await drawer.innerText()).includes(value))
  if (artifacts) await page.screenshot({ path: path.join(artifacts, 'audit-detail-desktop.png') })
  await drawer.locator('.el-drawer__close-btn').click()
  await drawer.waitFor({ state: 'hidden' })
  await tableRow('代理登录').getByRole('button', { name: '详情', exact: true }).click()
  await drawer.getByText('synthetic-login-request', { exact: true }).waitFor()
  assert.match(await drawer.innerText(), /原因记录.*历史日志未记录具体原因/s)
  await page.setViewportSize({ width: 390, height: 844 })
  const detail = page.locator('.audit-log-detail')
  assert.equal(await detail.evaluate(element => element.scrollWidth <= element.clientWidth + 1), true)
  assert((await drawer.innerText()).includes('POST /agent/auth/login'))
  if (artifacts) await page.screenshot({ path: path.join(artifacts, 'audit-detail-mobile.png') })
  assert.deepEqual(errors, [])
  console.log('Passed: readable list, anonymous actor/target fallback, historical unknown reason, keyword query, HTTP/path/request details and mobile layout; zero mutations')
} finally { await browser.close() }
