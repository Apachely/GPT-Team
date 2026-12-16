import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
import { mockAcceptedTerms } from './terms-business-fixture.cjs';

const root = path.resolve(import.meta.dirname, '../..');
const output = process.env.EMAIL_BROWSER_OUTPUT;
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright');
const html = execFileSync(process.env.PYTHON_BIN || 'python', ['-X', 'utf8', '-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('app/templates'), autoescape=True)
print(env.get_template('user/redeem.html').render(
    app_version='local-email-policy', site_name='本地兑换测试', announcements=[],
    turnstile_enabled=False, turnstile_site_key='', seat_template='classic',
    remaining_spots=5, card_purchase_url='', warranty_notice='合成测试，不发送邀请'
))
`], { cwd: root, encoding: 'utf8' });
const origin = 'http://email-history.test';
const historyMessage = '该邮箱已有历史使用记录，不能再次兑换，请更换邮箱后重新提交。本次未扣次数。';
const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' });
const checks = [], errors = [];
if (output) await fs.mkdir(path.join(output, 'screenshots'), { recursive: true });
try {
  for (const width of [1440, 390]) {
    for (const mode of ['invite', 'multi_account']) {
      const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 1000 } });
      const requests = [];
      page.on('pageerror', error => errors.push(error.message));
      const warranty = { redemption_policy: 'multi_account', warranty_state: 'active',
        warranty_start_mode: 'first_success', warranty_duration_hours: 24,
        max_redemptions: 5, used_redemptions: 0, reserved_redemptions: 0,
        max_bindings: 1, binding_count: 0, bindings: [], can_redeem: true,
        busy: false, seat_type: 'premium', server_now: new Date().toISOString() };
      await page.route('**/*', async route => {
        const url = new URL(route.request().url());
        assert.equal(url.origin, origin, 'Live traffic is forbidden');
        if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
        if (url.pathname.startsWith('/static/')) {
          const file = path.resolve(root, 'app', '.' + url.pathname);
          assert(file.startsWith(path.join(root, 'app/static') + path.sep));
          return route.fulfill({ path: file });
        }
        requests.push(url.pathname);
        if (url.pathname === '/redeem/verify') return route.fulfill({ json: {
          success: true, valid: true, delivery_mode: 'invite', teams: [],
          ...(mode === 'multi_account' ? { warranty, warranty_session_token: 'synthetic-session' } : {}),
        } });
        if (url.pathname.endsWith('/confirmation')) return route.fulfill({
          status: 409, json: { detail: historyMessage },
        });
        if (url.pathname.endsWith('/confirm')) throw new Error('A rejected email must not enter the queue');
        return route.fulfill({ json: { success: true, available_seats: 5, standard: 5, premium: 5 } });
      });
      await mockAcceptedTerms(page);
      await page.goto(origin);
      await page.waitForFunction(() => !!window.warrantyRedemption);
      assert((await page.locator('body').innerText()).includes('有历史使用记录的邮箱不能再次兑换'));
      assert((await page.locator('body').innerText()).includes('邮箱不限制后缀'));
      await page.locator('#code').fill('SYNTHETIC-UNUSED-CARD');
      await page.locator('#verifyBtn').click();
      if (mode === 'multi_account') {
        await page.locator('#warrantyStart').click();
        await page.locator('#warrantyEmail').fill('already-used@example.com');
        await page.locator('#warrantyPreview').click();
      } else {
        await page.locator('#email').waitFor({ state: 'visible' });
        await page.locator('#email').fill('already-used@example.com');
        await page.locator('#verifyBtn').click();
      }
      await page.getByText(historyMessage, { exact: true }).first().waitFor();
      const pendingMessage = '该邮箱已有正在处理的兑换，请勿重复提交；请查看原任务或更换邮箱。本次未扣次数。';
      assert.equal(await page.evaluate(message => getFriendlyRedeemErrorMessage(message, 409), pendingMessage), pendingMessage);
      assert.equal(requests.filter(value => value.endsWith('/confirmation')).length, 1);
      assert.equal(requests.filter(value => value.endsWith('/confirm')).length, 0);
      assert(!(await page.locator('body').innerText()).includes('[object Object]'));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
      if (output) await page.screenshot({
        path: path.join(output, 'screenshots', `history-rejected-${mode}-${width}.png`), fullPage: true, animations: 'disabled',
      });
      checks.push({ mode, width, history_error_visible: true, queue_submissions: 0, horizontal_overflow: false });
      await page.close();
    }
  }
  assert.deepEqual(errors, []);
  const result = { passed: checks.length, checks, page_errors: errors, production_requests: 0 };
  if (output) await fs.writeFile(path.join(output, 'history-browser.json'), JSON.stringify(result, null, 2));
  console.log(JSON.stringify(result));
} finally {
  await browser.close();
}
