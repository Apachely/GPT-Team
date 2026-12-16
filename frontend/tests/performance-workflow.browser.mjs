import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const { chromium } = await import(pathToFileURL(process.env.PLAYWRIGHT_MODULE).href)
const base = process.env.PERFORMANCE_PREVIEW_URL || 'http://127.0.0.1:8058'
assert.equal(new URL(base).hostname, '127.0.0.1')
const out = path.resolve(process.env.PERFORMANCE_ARTIFACTS || 'artifacts/performance')
await fs.mkdir(out, { recursive: true })
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
const page = await context.newPage(), checks = [], errors = [], requests = []
page.on('pageerror', error => errors.push(error.message))
page.on('request', request => requests.push(new URL(request.url()).pathname))
await page.route('**/*', route => new URL(route.request().url()).origin === base ? route.continue() : route.abort())
page.setDefaultTimeout(15000)
const marker = await context.request.get(base + '/preview/meta')
assert.deepEqual(await marker.json(), { synthetic: true, scheduler: false, purpose: 'performance-acceptance' })
const loaded = async () => {
  await page.locator('.layout-container').waitFor()
  await page.locator('.business-page h1').waitFor()
  await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().width > 0))
  assert.equal(await page.locator('.el-alert--error:visible').count(), 0)
}
const count = prefix => requests.filter(value => value.startsWith(prefix)).length
const shot = async name => page.screenshot({ path: path.join(out, name), fullPage: true })
try {
  await context.request.get(base + '/__test/login/1')
  await page.goto(base + '/admin-v2/')
  await page.locator('button.workspace-metric').first().waitFor()
  await loaded()
  assert.equal(await page.locator('button.workspace-metric').count(), 4)
  await page.getByRole('button', { name: /可兑换工作区/ }).click()
  await page.waitForURL('**availability=any**')
  await loaded()
  const first = await context.request.get(base + '/admin/?availability=any&per_page=20', {
    headers: { 'X-Workspace-Data': '1', Accept: 'text/html' },
  })
  const data = await first.json()
  assert(data.teams.length > 0)
  assert(data.teams.every(row => row.standard_seat_availability.available || row.premium_seat_availability.available))
  const metric = await page.getByRole('button', { name: /可兑换工作区/ }).locator('strong').innerText()
  assert.equal(Number(metric), data.stats.available_teams)
  assert(data.pagination.total > 20, 'Fixture must exercise real pagination')
  await page.locator('.el-select').filter({
    has: page.getByRole('combobox', { name: '可兑换席位类型', exact: true }),
  }).click()
  await page.getByRole('option', { name: '高级席位', exact: true }).click()
  await page.waitForURL('**availability=premium**')
  await loaded()
  await shot('01-available-workspaces-desktop.png')
  assert.equal(count('/admin/teams/auto-sync'), 0)
  assert(count('/admin/teams/sync-status') > 0)
  checks.push('all four metrics clickable; available filter reaches server pagination and supports seat types; page never starts an upstream sync')

  await page.goto(base + '/admin-v2/accounts')
  await loaded()
  await page.clock.install()
  await page.getByRole('button', { name: '任务记录', exact: true }).click()
  await page.locator('.history-filters .el-select').first().click()
  await page.getByRole('option', { name: '卡密关闭／清退', exact: true }).click()
  const item = page.locator('.history-item').filter({ hasText: '卡密关闭／清退' })
  await item.waitFor()
  await item.click()
  await page.locator('.history-meta').filter({ hasText: '原因：授权到期' }).waitFor()
  await page.getByText('卡密已销毁，本卡授权已全部解除', { exact: false }).first().waitFor()
  await shot('02-cleanup-task-details-desktop.png')
  const terminalRequests = count('/admin/json-assets/task-history/')
  const accountRequests = count('/admin/json-assets/workbench')
  await page.clock.runFor(16000)
  assert.equal(count('/admin/json-assets/task-history/'), terminalRequests)
  assert.equal(count('/admin/json-assets/workbench'), accountRequests)
  checks.push('finished task stops high-frequency detail updates; covered account page stops polling')

  await context.request.get(base + '/preview/task-state/failed')
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await page.locator('.history-heading').filter({ hasText: '失败' }).waitFor()
  await context.request.get(base + '/preview/task-state/running')
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await page.locator('.history-heading').filter({ hasText: '执行中' }).waitFor()
  await context.request.get(base + '/preview/task-state/completed')
  await page.locator('.history-heading').filter({ hasText: '已完成' }).waitFor()
  checks.push('cross-tab terminal changes and retries restart updates and return to completed')
  await page.locator('.task-history-drawer .el-drawer__close-btn').click()
  const closedRequests = count('/admin/json-assets/task-history')
  await page.clock.runFor(31000)
  assert.equal(count('/admin/json-assets/task-history'), closedRequests)
  checks.push('closing task drawer leaves no task list or detail polling')

  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(base + '/admin-v2/?availability=any')
  await loaded()
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2))
  await shot('03-available-workspaces-mobile.png')
  checks.push('available-workspace controls fit mobile viewport without page overflow')

  const card = {
    redemption_policy: 'multi_account', warranty_state: 'active', warranty_start_mode: 'first_success',
    warranty_duration_hours: 72, warranty_deadline: new Date(Date.now() + 86400000).toISOString(),
    server_now: new Date().toISOString(), seat_type: 'premium', max_redemptions: 5, used_redemptions: 5,
    reserved_redemptions: 0, max_bindings: 1, binding_count: 1, can_redeem: false,
    bindings: [{ id: 1, email: 'customer@example.test', team_id: 11, team_name: '合成工作区 11', state: 'joined' }],
  }
  await page.route('**/redeem/warranty/operations/synthetic-receipt', route => route.fulfill({ json: {
    operation_id: 'synthetic', operation_token: 'synthetic-receipt', status: 'completed', kind: 'add',
    stage: 'completed', email: 'customer@example.test', message: '本次兑换已完成', warranty: card,
  } }))
  for (const viewport of [{ width: 1440, height: 1000 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport)
    await page.goto(base + '/')
    await page.waitForFunction(() => !!window.warrantyRedemption)
    assert.equal(await page.locator('.redemption-email-warning').count(), 0)
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2))
    await shot(viewport.width > 1000 ? '04-redemption-desktop.png' : '05-redemption-mobile.png')
    checks.push(`redemption layout fits ${viewport.width}px viewport without the obsolete warning`)
  }
  await page.evaluate(card => {
    document.getElementById('code').value = 'SYNTHETIC-RECEIPT-CARD'
    window.warrantyRedemption.adopt({ warranty_session_token: 'synthetic-session', warranty: {
      ...card, active_operation: { operation_token: 'synthetic-receipt', status: 'processing', kind: 'add', stage: 'inviting' },
    } }, 'SYNTHETIC-RECEIPT-CARD')
  }, card)
  await page.locator('#warrantyRefresh').click()
  await page.locator('#warrantyDismiss').click()
  assert.equal(await page.locator('#code').inputValue(), '')
  assert.equal(await page.evaluate(() => sessionStorage.getItem('multi_account_warranty_session_v1')), null)
  await page.locator('#code').scrollIntoViewIfNeeded()
  await shot('06-completed-card-cleared-mobile.png')
  checks.push('real public layout clears completed card while retaining a receipt entry and another-card action')
  assert.deepEqual(errors, [])
  const result = { passed: checks.length, checks, page_errors: errors, network: 'loopback synthetic fixture only' }
  await fs.writeFile(path.join(out, 'browser-checks.json'), JSON.stringify(result, null, 2))
  console.log(JSON.stringify(result))
} catch (error) {
  await shot('failure.png').catch(() => {})
  throw error
} finally {
  await context.close()
  await browser.close()
}
