import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const root = path.resolve(import.meta.dirname, '../..')
const out = process.env.OAUTH_BROWSER_OUTPUT
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const origin = 'http://workspace-oauth.test'
const redirect = 'http://localhost:1455/auth/callback'
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
const results = []
if (out) await fs.mkdir(out, { recursive: true })
try {
  for (const width of [1440, 390]) {
    const context = await browser.newContext({ viewport: { width, height: width === 390 ? 844 : 960 } })
    const page = await context.newPage()
    const errors = [], calls = []
    page.on('pageerror', error => errors.push(error.message))
    let imports = 0
    const data = { authorize_url: 'https://auth.openai.com/oauth/authorize?' + new URLSearchParams({
      client_id: 'fixture-client', state: 'synthetic-state', redirect_uri: redirect,
    }), client_id: 'fixture-client', state: 'synthetic-state', code_verifier: 'fixture-verifier', redirect_uri: redirect }
    await context.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin === 'https://auth.openai.com') {
        assert.equal(request.url(), data.authorize_url)
        return route.fulfill({ contentType: 'text/html', body: '<title>Synthetic authorization only</title>' })
      }
      assert.equal(url.origin, origin, 'Never send data to a real service')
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
        site_name: '本地验收', site_logo: '/static/brand/black-cat-logo.png',
      } })
      if (url.pathname === '/admin/') return route.fulfill({ json: {
        teams: [], stats: { total_teams: 0 }, pagination: { total: 0, current_page: 1 },
      } })
      if (request.method() === 'POST') {
        const body = request.postDataJSON()
        calls.push({ path: url.pathname, body })
        if (url.pathname.endsWith('/oauth/openai/authorize')) return route.fulfill({ json: { success: true, data } })
        if (url.pathname.endsWith('/oauth/openai/parse-callback')) {
          assert.equal(body.code_verifier, data.code_verifier)
          assert.equal(body.expected_state, data.state)
          assert.equal(body.client_id, data.client_id)
          assert.equal(body.redirect_uri, redirect)
          return route.fulfill({ json: { success: true, data: {
            access_token: 'fixture-at', refresh_token: 'fixture-rt', id_token: 'fixture-id',
            client_id: data.client_id, email: 'owner@example.test',
          } } })
        }
        if (url.pathname === '/admin/teams/import') {
          assert.deepEqual(body, { import_type: 'single', access_token: 'fixture-at',
            refresh_token: 'fixture-rt', id_token: 'fixture-id', client_id: 'fixture-client' })
          imports++
          if (imports === 1) return route.fulfill({ status: 400, json: { success: false, error: '无法导入合成工作区，请重试' } })
          return route.fulfill({ json: { success: true, message: '合成导入完成', team_id: 1 } })
        }
        throw new Error('Unexpected write request: ' + url.pathname)
      }
      return route.fulfill({ json: { success: true, available: false, items: [], unread_count: 0, version: '4.1.5' } })
    })
    await page.goto(origin + '/admin-v2/')
    await page.getByRole('button', { name: 'OAuth 授权', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'OAuth 授权', exact: true })
    const link = dialog.locator('a', { hasText: '打开授权页面' })
    await link.waitFor()
    assert.equal(await link.getAttribute('href'), data.authorize_url)
    assert.equal(await dialog.getByLabel('授权 Client ID', { exact: true }).isVisible(), false)
    assert(!/fixture-verifier|synthetic-state|PKCE|Token/.test(await dialog.innerText()))
    const popupPromise = context.waitForEvent('page')
    await link.click()
    const popup = await popupPromise
    await popup.waitForLoadState()
    assert.equal(await popup.title(), 'Synthetic authorization only')
    assert.equal(await popup.evaluate(() => window.opener), null)
    await popup.close()
    const box = await dialog.boundingBox()
    assert(box.x >= 0 && box.x + box.width <= width + 1)
    assert(box.y >= 0 && box.y + box.height <= page.viewportSize().height + 1)
    if (out) await page.screenshot({ path: path.join(out, `oauth-${width}-callback.png`), fullPage: true })
    const input = dialog.getByRole('textbox', { name: '登录完成后的地址' })
    await input.fill(redirect + '?code=fixture-code&state=wrong')
    await dialog.getByRole('button', { name: '完成授权', exact: true }).click()
    await dialog.getByText('回调不属于本次授权，请使用当前授权页面完成登录', { exact: true }).waitFor()
    assert.equal(calls.filter(item => item.path.endsWith('parse-callback')).length, 0)
    await input.evaluate((element, text) => {
      const clipboard = new DataTransfer()
      clipboard.setData('text/plain', text)
      element.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: clipboard }))
    }, redirect + '?code=fixture-code&state=synthetic-state')
    await dialog.getByRole('heading', { name: '授权已完成' }).waitFor()
    assert.equal(calls.filter(item => item.path.endsWith('parse-callback')).length, 1)
    assert.equal(imports, 0)
    assert.equal(await dialog.getByText('owner@example.test').isVisible(), true)
    assert(!/fixture-at|fixture-rt|fixture-id/.test(await dialog.innerText()))
    if (out) await page.screenshot({ path: path.join(out, `oauth-${width}-confirm.png`), fullPage: true })
    await dialog.getByRole('button', { name: '确认导入' }).click()
    await dialog.getByText('无法导入合成工作区，请重试', { exact: true }).waitFor()
    await dialog.getByRole('button', { name: '确认导入' }).click()
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(imports, 2)
    assert.equal(calls.filter(item => item.path.endsWith('parse-callback')).length, 1)
    assert.deepEqual(errors, [])
    const storage = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }))
    assert(!/fixture-at|fixture-rt|fixture-id|fixture-verifier|synthetic-state/.test(storage))
    results.push({ width, valid_paste_auto_exchanged: true, wrong_state_blocked: true,
      confirmed_import_retry: true, no_secrets_in_storage: true, page_errors: errors })
    await context.close()
  }
  const result = { checks: results, real_oauth_requests: 0, real_imports: 0 }
  if (out) await fs.writeFile(path.join(out, 'oauth-browser.json'), JSON.stringify(result, null, 2))
  console.log(JSON.stringify(result, null, 2))
} finally { await browser.close() }
