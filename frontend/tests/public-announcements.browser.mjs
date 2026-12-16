// Public announcement presentation only; every response is synthetic and GET-only.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'

const root = path.resolve(import.meta.dirname, '../..')
const origin = 'http://public-announcements.test'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const fixture = JSON.parse(execFileSync('python', ['-X', 'utf8', '-c', `
import json
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
items = [
    dict(id=i, title=mode, markdown=mode + " message", display_mode=mode, updated_at="2026-01-01T00:00:00+08:00")
    for i, mode in enumerate(("scroll", "modal", "both"), 1)
]
scenarios = dict(empty=[], scroll=items[:1], modal=items[1:2], both=items[2:], mixed=items)
pages = {
    key: env.get_template("user/redeem.html").render(
        announcements=values, app_version="synthetic", site_name="Synthetic preview",
        turnstile_enabled=False, turnstile_site_key="", remaining_spots=5, seat_template="classic",
    ) for key, values in scenarios.items()
}
pages["member"] = (
    '<!doctype html><html><head><link rel="stylesheet" href="/static/css/agent-announcements.css">'
    '<script src="/static/js/vendor/markdown-it.min.js" defer></script>'
    '<script src="/static/js/agent-announcements.js" defer></script></head><body>'
    + env.get_template("agent/_announcements.html").render(
        agent_announcements=items[2:], announcement_static=True, agent_no="synthetic-member")
    + '</body></html>'
)
print(json.dumps(pages))
`], { cwd: root, encoding: 'utf8' }))
const output = process.env.EVIDENCE_DIR
if (output) await fs.mkdir(output, { recursive: true })
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' })
const errors = []
try {
  for (const width of [1440, 390, 320]) {
    for (const mode of ['empty', 'scroll', 'modal', 'both', 'mixed', 'member']) {
      const context = await browser.newContext({ viewport: { width, height: 900 } })
      const page = await context.newPage()
      page.on('pageerror', error => errors.push(error.message))
      await page.route('**/*', async route => {
        const request = route.request(), url = new URL(request.url())
        assert.equal(url.origin, origin, 'No external services may be contacted')
        assert.equal(request.method(), 'GET', 'No business mutation may be submitted')
        if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: fixture[mode] })
        if (url.pathname.startsWith('/static/')) {
          const file = path.resolve(root, 'app', '.' + url.pathname)
          assert(file.startsWith(path.join(root, 'app/static') + path.sep))
          return route.fulfill({ path: file })
        }
        return route.fulfill({ json: { success: true, available_seats: 5 } })
      })
      await page.goto(origin)
      const hasBar = ['scroll', 'both', 'mixed'].includes(mode)
      const popups = mode === 'mixed' ? 2 : ['modal', 'both', 'member'].includes(mode) ? 1 : 0
      const dialog = page.locator('.agent-notice-dialog')
      if (popups) await page.locator('.agent-notice-dialog[open]').waitFor()
      assert.equal(await page.locator('#announcementBar').count(), Number(hasBar))
      if (hasBar) {
        await page.locator('.announcement-bar-segment').first().waitFor()
        assert.equal(await page.locator('#announcementBar').evaluate(element => getComputedStyle(element).backgroundColor), 'rgb(37, 99, 235)')
        const ids = await page.evaluate(() => window.REDEEM_ANNOUNCEMENTS.map(item => item.id))
        assert.deepEqual(ids, mode === 'mixed' ? [1, 3] : mode === 'both' ? [3] : [1])
      }
      if (popups) {
        assert.equal(await page.locator('.agent-notice-bar').isVisible(), mode === 'member')
        if (mode === 'both' && output) {
          await page.screenshot({ path: path.join(output, `public-notice-popup-${width}.png`), fullPage: true })
        }
        for (let n = 0; n < popups; n++) {
          await page.locator('.agent-notice-dialog[open]').waitFor()
          assert.equal(await page.locator('dialog[open]').count(), 1)
          const rectangle = await dialog.boundingBox()
          assert(rectangle.x >= 0 && rectangle.x + rectangle.width <= width)
          const dismissed = await dialog.evaluate(element => ({
            id: element.dataset.noticeId, version: element.dataset.version,
            key: `agent-notices-v1:${element.closest('[data-account]').dataset.account}:seen`,
          }))
          await dialog.locator('[data-notice-close]').first().click()
          await page.waitForFunction(({ id, version, key }) => JSON.parse(localStorage.getItem(key) || '{}')[id] === version, dismissed)
        }
        await page.locator('.agent-notice-dialog[open]').waitFor({ state: 'hidden' })
        if (mode !== 'member') {
          assert(await page.locator('[data-dialog-only]').isHidden())
          assert(await page.locator('.agent-notice-bar').isHidden())
        }
        await page.reload()
        await page.waitForFunction(() => Boolean(window.AgentAnnouncements))
        assert.equal(await page.locator('dialog[open]').count(), 0, 'Acknowledged popups must not reopen on reload')
      }
      if (hasBar) {
        await page.locator('#announcementBar').waitFor()
        const bar = await page.locator('#announcementBar').boundingBox()
        const workspace = await page.locator('.page-wrap').boundingBox()
        assert(bar.y + bar.height <= workspace.y + 1, 'Announcement must not cover redemption content')
        if (mode === 'both' && output) {
          await page.screenshot({ path: path.join(output, `public-notice-bar-${width}.png`), fullPage: true })
        }
        const count = mode === 'mixed' ? 2 : 1
        for (let n = 0; n < count; n++) await page.locator('#announcementDismissBtn').click()
        assert(await page.locator('#announcementBar').isHidden())
        await page.reload()
        await page.waitForFunction(() => document.querySelector('#announcementBar')?.hidden)
        assert.equal(await page.locator('dialog[open]').count(), 0)
      }
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1))
      console.log(`PASS ${mode} at ${width}px`)
      await context.close()
    }
  }
  assert.deepEqual(errors, [])
} finally {
  await browser.close()
}
