import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
import { mockAcceptedTerms } from './terms-business-fixture.cjs';

const root = path.resolve(import.meta.dirname, '../..');
const out = process.env.EMAIL_BROWSER_OUTPUT;
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright');
const html = execFileSync('python', ['-X', 'utf8', '-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('app/templates'), autoescape=True)
print(env.get_template('user/redeem.html').render(
    app_version='3.7.1', site_name='本地合成验收', announcements=[],
    turnstile_enabled=False, turnstile_site_key='', seat_template='classic',
    remaining_spots=5, card_purchase_url='', warranty_notice='合成测试，不发送真实邀请'
))
`], { cwd: root, encoding: 'utf8' });
const origin = 'http://email-validation.test';
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' });
const errors = [], results = [];
if (out) await fs.mkdir(path.join(out, 'screenshots'), { recursive: true });
try {
  for (const [mode, width] of [['invite', 1440], ['multi_account', 390]]) {
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 1000 } });
    const requests = [];
    page.on('pageerror', error => errors.push(error.message));
    const warranty = { redemption_policy: 'multi_account', warranty_state: 'active', warranty_start_mode: 'first_success',
      warranty_duration_hours: 24, max_redemptions: 5, used_redemptions: 0, reserved_redemptions: 0,
      max_bindings: 1, binding_count: 0, bindings: [], can_redeem: true, busy: false,
      seat_type: 'premium', server_now: new Date().toISOString() };
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url());
      assert.equal(url.origin, origin, 'Never contact live services');
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
      if (url.pathname.startsWith('/static/')) {
        const file = path.resolve(root, 'app', '.' + url.pathname);
        assert(file.startsWith(path.join(root, 'app/static') + path.sep));
        return route.fulfill({ path: file });
      }
      requests.push({ path: url.pathname, method: request.method() });
      if (url.pathname === '/redeem/verify') return route.fulfill({ json: {
        success: true, valid: true, delivery_mode: 'invite', teams: [],
        ...(mode === 'multi_account' ? { warranty, warranty_session_token: 'synthetic-session' } : {}),
      } });
      if (url.pathname === '/redeem/confirmation') return route.fulfill({
        status: 422, json: { detail: [{ type: 'value_error', loc: ['body', 'email'], msg: 'Value error, 邮箱格式不正确，请填写单个完整邮箱，邮箱后缀不限' }] },
      });
      if (url.pathname === '/redeem/warranty/confirmation') return route.fulfill({ json: {
        success: true, warranty, confirmation_token: 'synthetic-confirmation',
        subject: { email: 'first.last+tag@custom.technology', action: 'add', remaining_after: 4 },
      } });
      if (url.pathname.endsWith('/confirm')) throw new Error('No actual submission allowed');
      return route.fulfill({ json: { success: true, available_seats: 5, standard: 5, premium: 5 } });
    });
    await mockAcceptedTerms(page);
    await page.goto(origin);
    await page.waitForFunction(() => !!window.warrantyRedemption);
    await page.locator('#code').fill('SYNTHETIC-EMAIL-CARD');
    await page.locator('#verifyBtn').click();
    if (mode === 'multi_account') {
      await page.locator('#warrantyStart').click();
      for (const value of ['not-an-email', 'a@localhost', 'a..b@example.com', 'Name <a@example.com>']) {
        await page.locator('#warrantyEmail').fill(value);
        await page.locator('#warrantyPreview').click();
        await page.getByText(/邮箱格式不正确/).first().waitFor();
      }
    } else {
      await page.locator('#email').waitFor({ state: 'visible' });
      for (const value of ['a@localhost', 'a..b@example.com', 'a@-example.com']) {
        await page.locator('#email').fill(value);
        // A scripted submit also bypasses native form validation.
        await page.locator('#verifyForm').evaluate(form => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
        await page.locator('.toast-message-item.error').last().waitFor();
        await page.waitForFunction(() => !isRedeeming);
      }
    }
    assert.equal(requests.filter(row => row.path.includes('/confirmation') || row.path.endsWith('/confirm')).length, 0);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
    if (out) await page.screenshot({ path: path.join(out, 'screenshots', `local-invalid-email-${mode}.png`), fullPage: true });
    results.push(`${mode}: malformed inputs produce no confirmation, queue or invite request`);
    await page.locator(mode === 'invite' ? '#email' : '#warrantyEmail').fill('first.last+tag@custom.technology');
    if (mode === 'invite') {
      await page.locator('#verifyBtn').click();
      await page.locator('#resultContent').getByText(/邮箱/).first().waitFor();
      assert(!(await page.locator('#resultContent').innerText()).includes('[object Object]'));
    } else {
      await page.locator('#warrantyPreview').click();
      await page.getByText('first.last+tag@custom.technology', { exact: true }).waitFor();
    }
    assert.equal(requests.filter(row => row.path.includes('/confirmation')).length, 1);
    assert.equal(requests.filter(row => row.path.endsWith('/confirm')).length, 0);
    results.push(`${mode}: custom suffix and plus alias reach confirmation only`);
    await page.close();
  }
  assert.deepEqual(errors, []);
  const result = { passed: results.length, checks: results, page_errors: errors, real_invitations: 0 };
  if (out) await fs.writeFile(path.join(out, 'email-browser.json'), JSON.stringify(result, null, 2));
  console.log(JSON.stringify(result));
} finally {
  await browser.close();
}
