// Run after `npm run build`: node tests/account-liveness.browser.mjs
// All requests use synthetic fixtures; no live service is contacted.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..')
const origin = 'http://account-liveness.test'
const states = ['alive', 'banned', 'invalid_credentials', 'unchecked', 'unknown']
const rows = states.map((liveness_status, index) => ({ id: index + 1, kind: 'account', email: `${liveness_status}@example.test`,
  oauth_status: 'completed', oauth_status_label: '已授权', join_status: 'none', stage_label: 'Free 账号',
  liveness_status, liveness_checked_at: liveness_status === 'unchecked' ? null : '2026-09-09T02:34:56Z',
  liveness_message: liveness_status === 'banned' ? '上游明确返回账号已停用' : '测试核验结果' }))
rows.push({ id: 6, kind: 'job', email: 'pending@example.test', stage_label: '待注册' },
  { id: 7, kind: 'asset', email: 'external@example.test', stage_label: '外部成品' },
  { id: 8, kind: 'account', email: 'legacy@example.test', oauth_status: 'completed', join_status: 'none', stage_label: 'Free 账号' })
const errors = [], mutations = []
let reads = 0
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1600, height: 960 } })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'This test must never contact a real service')
    if (url.pathname.startsWith('/admin-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (url.pathname.startsWith('/static/console/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static/console') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream', body: await fs.readFile(file) })
    }
    if (url.pathname === '/console-api/session') return route.fulfill({ json: { principal: { role: 'super_admin', username: 'fixture-admin' } } })
    if (url.pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '账号状态验收', site_logo: '' } })
    if (url.pathname === '/admin/json-assets/workbench') {
      reads++
      return route.fulfill({ json: { json_accounts: rows, json_total: rows.length, json_page: 1, json_status_options: [] } })
    }
    if (url.pathname === '/admin/json-assets/accounts/liveness') {
      assert.equal(request.method(), 'POST')
      assert.deepEqual(request.postDataJSON().account_ids, [4])
      mutations.push('liveness:4')
      Object.assign(rows[3], { liveness_status: 'alive', liveness_checked_at: '2026-09-09T02:40:00Z', liveness_message: '核验正常' })
      return route.fulfill({ json: { success: true, message: '测活完成' } })
    }
    if (url.pathname === '/admin/json-assets/accounts/join') {
      assert.equal(request.method(), 'POST')
      assert.deepEqual(request.postDataJSON(), { account_ids: [8], workspace_type: 'standard' })
      mutations.push('join:8')
      return route.fulfill({ json: { success: true, message: '已提交核验' } })
    }
    assert.equal(request.method(), 'GET', `Unexpected mutation ${url.pathname}`)
    return route.fulfill({ json: { rows: [], items: [], notifications: [], total: 0, unread_count: 0 } })
  })
  await page.goto(origin + '/admin-v2/accounts?tab=jobs')
  const table = page.locator('.el-table__body-wrapper')
  const row = email => table.locator('tr').filter({ hasText: email })
  await row('alive@example.test').waitFor()
  assert.equal(await page.getByRole('columnheader', { name: '账号状态', exact: true }).count(), 1)
  for (const [status, label, tone] of [['alive', '正常', 'success'], ['banned', '已封禁', 'danger'], ['invalid_credentials', '凭据失效', 'warning'], ['unchecked', '待核验', 'info'], ['unknown', '检测失败', 'warning']]) {
    const cell = row(`${status}@example.test`).locator('.workbench-liveness')
    assert.equal((await cell.innerText()).trim(), label)
    assert.match(await cell.locator('.el-tag').getAttribute('class'), new RegExp(`el-tag--${tone}`))
    assert.equal(await row(`${status}@example.test`).getByRole('button', { name: '加入工作区', exact: true }).isDisabled(), ['banned', 'invalid_credentials'].includes(status))
  }
  for (const email of ['pending@example.test', 'external@example.test']) assert.equal((await row(email).locator('.workbench-liveness').innerText()).trim(), '—')
  assert.match(await row('legacy@example.test').locator('.workbench-liveness').innerText(), /待核验/)
  await row('banned@example.test').locator('.workbench-liveness').hover()
  await page.getByRole('tooltip').filter({ hasText: '最近核验：2026-09-09 10:34:56；上游明确返回账号已停用' }).waitFor()

  await row('legacy@example.test').getByRole('button', { name: '加入工作区', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '加入工作区', exact: true })
  await dialog.getByText(/系统会先核验每个账号是否正常/).waitFor()
  await dialog.getByRole('button', { name: '核验并加入', exact: true }).click()
  await dialog.waitFor({ state: 'hidden' })

  await row('unchecked@example.test').getByRole('button', { name: '测活', exact: true }).click()
  await page.getByRole('button', { name: '确定', exact: true }).click()
  await row('unchecked@example.test').locator('.workbench-liveness .el-tag').filter({ hasText: '正常' }).waitFor()
  assert.equal((await row('unchecked@example.test').locator('.workbench-liveness').innerText()).trim(), '正常')
  await row('unchecked@example.test').locator('.workbench-liveness').hover()
  await page.getByRole('tooltip').filter({ hasText: '最近核验：2026-09-09 10:40:00；核验正常' }).waitFor()

  // Completed background tasks persist their result in the row on the normal poll.
  Object.assign(rows[4], { liveness_status: 'banned', liveness_message: '上游明确返回账号已停用' })
  await row('unknown@example.test').locator('.workbench-liveness .el-tag').filter({ hasText: '已封禁' }).waitFor({ timeout: 9000 })
  assert.equal(await row('unknown@example.test').getByRole('button', { name: '加入工作区', exact: true }).isDisabled(), true)
  await page.reload()
  await row('unchecked@example.test').locator('.workbench-liveness .el-tag').filter({ hasText: '正常' }).waitFor()
  assert.deepEqual(mutations, ['join:8', 'liveness:4'])
  assert.deepEqual(errors, [])
  console.log(JSON.stringify({ passed: true, fiveStates: true, legacyNotAssumedAlive: true, bannedAndInvalidJoinDisabled: true,
    preflightExplained: true, probeResultRefreshed: true, backgroundResultPolled: true, persistedAfterReload: true, reads, allRequestsMocked: true }))
} finally {
  await browser.close()
}
