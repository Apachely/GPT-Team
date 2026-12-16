// Run after `npm run build`: node tests/asset-download.browser.mjs
// All requests are fulfilled locally with synthetic data; no backend is used.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..')
const origin = 'http://asset-download.test'
const asset = { id: 1, email: 'fixture@example.test', status: 'delivered', inventory_status: 'delivered',
  inventory_status_label: '已出库', health_status: 'normal', health_status_label: '正常', seat_type: 'standard',
  successful_download_count: 7, repair_count: 0, team_name: '测试工作区', created_at: '2026-09-08T12:00:00+08:00' }
const calls = [], errors = [], downloads = []
let successes = 0, deny = false, heldDownload
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
try {
  const page = await browser.newPage({ viewport: { width: 1294, height: 912 }, acceptDownloads: true })
  page.on('pageerror', error => errors.push(error.message))
  page.on('download', value => downloads.push(value))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'The fixture must never contact a real service')
    const pathname = url.pathname
    if (pathname.startsWith('/admin-v2/')) return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(root, 'app/static/console/index.html')) })
    if (pathname.startsWith('/static/console/')) {
      const file = path.resolve(root, 'app', '.' + pathname)
      assert(file.startsWith(path.join(root, 'app/static/console') + path.sep))
      const contentType = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream'
      return route.fulfill({ contentType, body: await fs.readFile(file) })
    }
    if (pathname === '/console-api/session') return route.fulfill({ json: { principal: { role: 'super_admin', username: 'fixture-admin' } } })
    if (pathname === '/console-api/login-config') return route.fulfill({ json: { site_name: '下载格式验收', site_logo: '' } })
    if (pathname === '/admin/json-assets/inventory/1/download') {
      assert.equal(request.method(), 'POST')
      const format = url.searchParams.get('format')
      calls.push(format)
      if (heldDownload) await heldDownload
      if (deny) return route.fulfill({ status: 409, json: { detail: '成品凭据不完整，缺少：refresh_token；请先补全授权后下载' } })
      assert(['cpa', 'sub2api'].includes(format))
      successes++
      const credential = { email: asset.email, access_token: 'fixture-access', refresh_token: 'fixture-refresh', id_token: 'fixture-id',
        chatgpt_account_id: 'fixture-workspace', chatgpt_user_id: 'fixture-user', client_id: 'fixture-client',
        expires_at: 2208988800, organization_id: 'fixture-org', plan_type: 'team', token_type: 'Bearer',
        model_mapping: { 'fixture-model': 'fixture-model' } }
      return route.fulfill({ contentType: 'application/json', json: { exported_at: '2026-09-08T00:00:00Z', proxies: [], accounts: [{
        name: asset.email, platform: 'openai', type: 'oauth', plan_type: 'team', auto_pause_on_expired: true,
        concurrency: 100, priority: 1, rate_multiplier: 1, credentials: credential,
        extra: { email: asset.email, openai_oauth_responses_websockets_v2_enabled: false,
          openai_oauth_responses_websockets_v2_mode: 'off', privacy_mode: 'training_off' } }] } })
    }
    if (pathname === '/admin/json-assets/inventory/1') return route.fulfill({ json: { asset } })
    if (pathname === '/admin/json-assets/inventory/1/admin-downloads') return route.fulfill({ json: { rows: [], total: successes, successful_download_count: successes, page: 1 } })
    if (pathname === '/admin/json-assets/inventory') return route.fulfill({ json: { rows: [asset], total: 1, counts: { all: 1, delivered: 1 }, page: 1 } })
    if (pathname.startsWith('/admin/json-assets/quota/')) return route.fulfill({ json: { success: true, quota: { status: 'unknown', stale: false, windows: [] } } })
    if (request.method() !== 'GET') throw new Error(`Unexpected mutation: ${pathname}`)
    return route.fulfill({ json: { rows: [], items: [], notifications: [], total: 0, unread_count: 0 } })
  })
  await page.goto(origin + '/admin-v2/accounts?tab=assets&asset=1')
  const drawer = page.locator('.el-drawer:visible').filter({ hasText: '成品详情' })
  const cpa = drawer.getByRole('button', { name: '下载 CPA JSON', exact: true })
  const sub = drawer.getByRole('button', { name: '下载 Sub2API JSON', exact: true })
  await cpa.waitFor()
  assert.equal(await cpa.isEnabled(), true)
  assert.equal(await sub.isEnabled(), true)

  for (const [button, format, filename] of [[cpa, 'cpa', 'fixture@example.test.codex.cpa.json'], [sub, 'sub2api', 'fixture@example.test.sub2api.json']]) {
    const [file] = await Promise.all([page.waitForEvent('download'), button.click()])
    assert.equal(file.suggestedFilename(), filename)
    const stream = await file.createReadStream(), chunks = []
    for await (const chunk of stream) chunks.push(chunk)
    const document = JSON.parse(Buffer.concat(chunks).toString('utf8'))
    assert.deepEqual(Object.keys(document).sort(), ['accounts', 'exported_at', 'proxies'])
    assert.equal(document.accounts.length, 1)
    const credentials = document.accounts[0].credentials
    assert.equal(credentials.refresh_token, 'fixture-refresh')
    assert.equal(credentials.email, asset.email)
    assert.equal(credentials.chatgpt_account_id, 'fixture-workspace')
    assert.equal(credentials.client_id, 'fixture-client')
    assert.equal(credentials.organization_id, 'fixture-org')
    assert.equal(credentials.expires_at, 2208988800)
    assert.equal(typeof credentials.expires_at, 'number')
    await page.waitForFunction(() => !document.querySelector('.asset-download-tools .el-button.is-loading'))
  }
  assert.deepEqual(calls, ['cpa', 'sub2api'])
  assert.match(await drawer.locator('.asset-summary').innerText(), /7 次/)

  let releaseDownload
  heldDownload = new Promise(resolve => { releaseDownload = resolve })
  const pending = page.waitForEvent('download')
  await cpa.click()
  await page.waitForFunction(() => document.querySelector('.asset-download-tools .el-button.is-loading'))
  assert.equal(await cpa.isDisabled(), true)
  assert.equal(await sub.isDisabled(), true)
  releaseDownload()
  await pending
  heldDownload = undefined
  await page.waitForFunction(() => !document.querySelector('.asset-download-tools .el-button.is-loading'))

  deny = true
  const downloadsBeforeDenial = downloads.length
  await sub.click()
  await page.getByText('成品凭据不完整，缺少：refresh_token；请先补全授权后下载', { exact: true }).waitFor()
  assert.equal(downloads.length, downloadsBeforeDenial)
  assert.equal(await cpa.isEnabled(), true)
  assert.equal(await sub.isEnabled(), true)

  for (const [status, health] of [['expired', 'expired'], ['delivered', 'repairing']]) {
    asset.status = status; asset.health_status = health
    await page.reload()
    await cpa.waitFor()
    assert.equal(await cpa.isDisabled(), true)
    assert.equal(await sub.isDisabled(), true)
  }
  assert.deepEqual(errors, [])
  console.log(JSON.stringify({ passed: true, formats: ['cpa', 'sub2api'], noRawDownload: true,
    incompleteDownloadDenied: true, concurrentDownloadPrevented: true, unhealthyDownloadDisabled: true,
    customerCountPreserved: true, allRequestsMocked: true }))
} finally {
  await browser.close()
}
