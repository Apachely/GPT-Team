// Synthetic layout fixture; never contacts a live service.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..'), origin = 'http://warranty-layout.test'
const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width"><link rel="stylesheet" href="/static/css/multi-warranty.css"><style>.redeem-workspace-layout{display:grid;grid-template-columns:1fr 1fr;min-height:900px}.split-content-panel{min-width:0;padding:20px}</style></head><body><main class="redeem-workspace-layout"><aside class="split-visual-panel"></aside><section class="split-content-panel"><form><input id="code"><section id="multiWarrantyPanel" hidden></section><div id="inviteEmailGroup" hidden><input id="email"></div><button id="verifyBtn">验证</button></form></section></main><script type="module" src="/static/js/warranty-redemption.js"></script></body></html>`
const card = { redemption_policy:'multi_account', warranty_state:'active', warranty_start_mode:'creation', warranty_duration_hours:72, warranty_deadline:new Date(Date.now()+86400000).toISOString(), server_now:new Date().toISOString(), seat_type:'premium', max_redemptions:5, used_redemptions:1, reserved_redemptions:0, max_bindings:1, binding_count:1, can_redeem:true, bindings:[], active_operation:{operation_id:'layout-op',operation_token:'layout-token',status:'processing',kind:'add',invite_phase:'sending'} }
const browser = await chromium.launch({ headless:true, ...(process.env.BROWSER_CHANNEL ? {channel:process.env.BROWSER_CHANNEL} : {}) })
const context = await browser.newContext({ viewport:{width:1440,height:900} }), page = await context.newPage()
await page.route('**/*', async route => { const u = new URL(route.request().url()); assert.equal(u.origin, origin); if (u.pathname === '/') return route.fulfill({contentType:'text/html',body:html}); if (u.pathname.startsWith('/static/')) { const file=path.resolve(root,'app','.'+u.pathname); return route.fulfill({contentType:file.endsWith('.css')?'text/css':'text/javascript',body:await fs.readFile(file)}) } if (u.pathname.startsWith('/redeem/warranty/')) return route.fulfill({json:{success:true,warranty:card}}); throw new Error(u.pathname) })
await page.goto(origin); await page.waitForFunction(() => !!window.warrantyRedemption)
await page.evaluate(snapshot => { document.getElementById('code').value='LAYOUT-CARD'; window.warrantyRedemption.adopt({warranty_session_token:'layout-session', warranty:snapshot}, 'LAYOUT-CARD'); }, card)
await page.locator('#warrantyModal').waitFor()
const desktop = await page.locator('#warrantyModal').evaluate(el => { const r=el.getBoundingClientRect(); return {left:r.left,width:r.width, animation:getComputedStyle(el.querySelector('.mw-stage-marker')||el).animationName} })
assert.ok(desktop.left > 720, `dialog should be anchored in right action area: ${desktop.left}`)
assert.ok(['mw-stage-pulse','none'].includes(desktop.animation))
await page.setViewportSize({width:390,height:844}); await page.evaluate(() => dispatchEvent(new Event('resize')))
await page.waitForFunction(() => {
  const bounds = document.getElementById('warrantyModal').getBoundingClientRect()
  return bounds.width >= 340 && bounds.x <= 25
})
const mobile = await page.locator('#warrantyModal').boundingBox(); assert.ok(mobile && mobile.width >= 340 && mobile.width <= 342.5 && mobile.x >= 23 && mobile.x <= 25, JSON.stringify(mobile))
await context.close(); await browser.close(); console.log(JSON.stringify({passed:2,desktop,mobile}))
