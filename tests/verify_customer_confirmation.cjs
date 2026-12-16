/* Completely local browser fixtures; all requests are fulfilled in Playwright. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const sharp = require('sharp');

const root = path.resolve(__dirname, '..');
const base = 'http://127.0.0.1:8039';
const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/static/css/customer-actions.css"><style>
body{margin:0;display:flex;font-family:system-ui}.left{width:560px;flex-shrink:0;min-height:100vh;background:rgb(120,170,150)}
.redeem-action-column{flex:1;min-height:100vh;background:#fff;box-sizing:border-box;padding:40px}
@media(max-width:700px){.left{display:none}.redeem-action-column{padding:20px}}
</style></head><body><aside class="left">左侧内容</aside><main class="redeem-action-column split-content-panel">
<button id="start">下载 JSON</button><div id="status"></div></main>
<script type="module" src="/static/js/customer-confirmation.js"></script></body></html>`;
const preview = (token = 'fixture-confirmation') => ({
  title: '下载前确认', confirm_label: '确认并下载', confirmation_token: token,
  subject: { email: 'fixture@example.test', product_name: 'Team 标准席位', action: 'download' },
  notice: ['核对本次账号。', '请保存好下载的 JSON。', '下载入口限时一次性使用。'],
});

(async () => {
  const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' });
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
  const errors = [];
  const requests = [];
  let failPost = false;
  let longNotice = false;
  let getCount = 0;
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url());
    assert.equal(url.origin, base, 'No external requests');
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (url.pathname.startsWith('/static/')) return route.fulfill({
      contentType: url.pathname.endsWith('.css') ? 'text/css' : 'application/javascript',
      body: fs.readFileSync(path.join(root, 'app', url.pathname)),
    });
    if (url.pathname === '/delivery/fixture') {
      requests.push({ method: request.method(), headers: request.headers(), body: request.postDataJSON() });
      if (request.method() === 'GET') {
        const data = preview('fixture-confirmation-' + (++getCount));
        if (longNotice) data.notice = Array.from({ length: 30 }, (_, index) => '第 ' + (index + 1) + ' 条确认内容，请仔细阅读并核对。');
        return route.fulfill({ json: data });
      }
      if (failPost) return route.fulfill({ status: 409, json: { detail: '确认已过期，请重新核对' } });
      return route.fulfill({ contentType: 'application/json', body: '{"email":"fixture@example.test"}',
        headers: { 'Content-Disposition': "attachment; filename*=UTF-8''%E6%B5%8B%E8%AF%95.json" } });
    }
    return route.fulfill({ status: 404, body: 'Fixture route missing' });
  });
  const start = async (duplicate = false) => {
    await page.locator('#start').focus();
    await page.evaluate(duplicate => {
      window.outcome = undefined; window.failure = undefined; window.states = [];
      const options = { trigger: document.getElementById('start'), onState: state => window.states.push(state) };
      window.downloadPromise = window.downloadJsonInPlace('/delivery/fixture', options);
      window.duplicateSamePromise = !duplicate || window.downloadPromise === window.downloadJsonInPlace('/delivery/fixture', options);
      window.downloadPromise.then(value => { window.outcome = value; }, error => { window.failure = error.message; });
    }, duplicate);
    await page.locator('.customer-confirmation').waitFor({ state: 'visible' });
  };
  try {
    await page.goto(base);
    await page.waitForFunction(() => typeof window.downloadJsonInPlace === 'function');
    await page.context().addCookies([{ name: 'csrf_token', value: 'fixture%2Bcsrf', url: base }]);
    const baseline = await page.screenshot();
    await start(true);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].headers.accept, 'application/json');
    assert.equal(await page.evaluate(() => window.duplicateSamePromise), true);
    assert.deepEqual(await page.evaluate(() => window.states), ['preparing', 'confirming']);
    assert.equal(await page.locator('.customer-primary').isDisabled(), true);
    const dialog = await page.locator('.customer-confirmation').boundingBox();
    assert.ok(Math.abs(dialog.x + dialog.width / 2 - 880) < 1, 'Dialog centered in right column');
    assert.ok(Math.abs(dialog.y + dialog.height / 2 - 450) < 1, 'Dialog vertically centered');
    assert.ok(dialog.width <= 480 && dialog.x >= 560);
    const masked = await page.screenshot();
    const pixel = async (buffer, left, top) => [...await sharp(buffer).extract({ left, top, width: 1, height: 1 }).raw().toBuffer()];
    assert.deepEqual(await pixel(masked, 300, 700), await pixel(baseline, 300, 700), 'Left column is not darkened');
    assert.notDeepEqual(await pixel(masked, 590, 20), await pixel(baseline, 590, 20), 'Backdrop covers right column');
    await page.keyboard.press('Shift+Tab');
    assert.equal(await page.evaluate(() => document.activeElement.textContent), '取消');
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(() => document.activeElement.value), 'cpa');
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => window.outcome === false);
    assert.equal(requests.length, 1, 'Cancel never posts');
    assert.deepEqual(await page.evaluate(() => window.states), ['preparing', 'confirming', 'cancelled']);
    assert.equal(await page.locator('#start').isDisabled(), false);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'start');

    await start();
    await page.locator('.confirmation-download-formats input[value="sub2api"]').check();
    await page.locator('.confirmation-check input').check();
    await page.locator('.customer-primary').focus();
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(() => document.activeElement.value), 'sub2api', 'Tab wraps to selected format inside dialog');
    const downloadEvent = page.waitForEvent('download');
    await page.locator('.customer-primary').click();
    const download = await downloadEvent;
    assert.equal(download.suggestedFilename(), '测试.json');
    await page.waitForFunction(() => window.outcome === true);
    assert.equal(page.url(), base + '/', 'Download stays on the same page');
    const post = requests.filter(item => item.method === 'POST');
    assert.equal(post.length, 1);
    assert.deepEqual(post[0].body, { accepted: true, format: 'sub2api', confirmation_token: 'fixture-confirmation-2' });
    assert.equal(post[0].headers['x-csrf-token'], 'fixture+csrf');
    assert.deepEqual(await page.evaluate(() => window.states), ['preparing', 'confirming', 'downloading', 'completed']);

    failPost = true;
    await start();
    await page.locator('.confirmation-check input').check();
    await page.locator('.customer-primary').click();
    await page.waitForFunction(() => Boolean(window.failure));
    assert.equal(await page.evaluate(() => window.failure), '确认已过期，请重新核对');
    assert.equal(await page.locator('#start').isDisabled(), false);
    const afterFailure = requests.length;
    await page.waitForTimeout(150);
    assert.equal(requests.length, afterFailure, 'No automatic POST replay');
    failPost = false;
    await start();
    assert.equal(requests.at(-1).method, 'GET', 'Manual retry starts with a fresh preview');
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => window.outcome === false);

    longNotice = true;
    await page.setViewportSize({ width: 390, height: 520 });
    await start();
    const mobile = await page.locator('.customer-confirmation').boundingBox();
    assert.ok(mobile.x >= 0 && mobile.x + mobile.width <= 390);
    assert.ok(mobile.y >= 0 && mobile.y + mobile.height <= 520);
    assert.equal(await page.locator('.confirmation-notice').evaluate(element => element.scrollHeight > element.clientHeight), true);
    assert.equal(await page.locator('.customer-confirmation').evaluate(element => element.scrollTop), 0);
    const mobileTitle = await page.locator('.customer-confirmation h2').boundingBox();
    const mobileActions = await page.locator('.confirmation-actions').boundingBox();
    assert.ok(mobileTitle.y >= mobile.y && mobileActions.y + mobileActions.height <= mobile.y + mobile.height, 'Account confirmation heading and actions remain visible around long notices');
    await page.locator('.confirmation-notice').evaluate(element => element.scrollTop = element.scrollHeight);
    assert.equal(await page.locator('.customer-confirmation').evaluate(element => element.scrollTop), 0, 'Reading long notices does not scroll the account out of view');
    await page.locator('.confirmation-check input').check();
    assert.equal(await page.locator('.customer-primary').isEnabled(), true);
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => window.outcome === false);

    await page.setViewportSize({ width: 390, height: 320 });
    await start();
    assert.equal(await page.locator('.customer-confirmation').evaluate(element => element.scrollHeight > element.clientHeight), true, 'Very short screens retain outer scrolling');
    await page.locator('.confirmation-check input').check();
    assert.equal(await page.locator('.customer-primary').isEnabled(), true);
    await page.locator('.customer-secondary').click();
    await page.waitForFunction(() => window.outcome === false);

    await page.setViewportSize({ width: 1000, height: 700 });
    await page.evaluate(() => document.querySelector('main').className = 'unrelated-page');
    longNotice = false;
    await start();
    const fallback = await page.locator('.customer-confirmation').boundingBox();
    assert.ok(Math.abs(fallback.x + fallback.width / 2 - 500) < 1, 'Other pages remain viewport centered');
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => window.outcome === false);
    const beforeInvalid = requests.length;
    assert.equal(await page.evaluate(async () => {
      try { await window.downloadJsonInPlace('https://other.example.test/download'); return false; }
      catch { return true; }
    }), true);
    assert.equal(requests.length, beforeInvalid);
    assert.deepEqual(errors, []);
    console.log('PASS: right-column modal, clipped backdrop, mobile scrolling, keyboard/focus, in-place download, dedupe, CSRF, cancellation and explicit retry');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
