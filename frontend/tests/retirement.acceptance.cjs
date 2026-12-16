// Only disposable loopback preview data may be used by this suite.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { mockAcceptedTerms } = require('./terms-business-fixture.cjs');
const base = process.env.CONSOLE_TEST_URL || 'http://127.0.0.1:8015';
assert(['127.0.0.1', 'localhost'].includes(new URL(base).hostname));
const artifacts = process.env.CONSOLE_ARTIFACTS || path.resolve('artifacts');

(async () => {
  const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || 'msedge', headless: true });
  let context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
  let page = await context.newPage();
  const errors = [], checks = [];
  page.on('pageerror', error => errors.push(error.message));
  async function go(url) {
    await page.goto(base + url, { waitUntil: 'domcontentloaded' });
  }
  try {
    await fs.mkdir(artifacts, { recursive: true });
    await go('/preview/admin');
    await page.locator('.layout-aside').waitFor();
    for (const [old, destination, tab] of [
      ['/admin/', '/admin-v2/', null],
      ['/admin/codes?search=RESTORE&status_filter=unused', '/admin-v2/catalog', 'codes'],
      ['/admin/json-assets?section=mailbox_pool&mailbox_status=pending', '/admin-v2/mailboxes', null],
      ['/admin/json-assets?section=assets', '/admin-v2/accounts', 'assets'],
      ['/admin/settings#settings-webhook', '/admin-v2/settings', 'mail'],
      ['/admin/settings#settings-password', '/admin-v2/settings', 'password'],
    ]) {
      await go(old);
      await page.locator('.layout-aside').waitFor();
      await page.waitForFunction(() => !document.querySelector('.startup-state'));
      const url = new URL(page.url());
      assert.equal(url.pathname, destination);
      assert.equal(url.searchParams.get('tab'), tab);
      if (old.includes('search=')) {
        assert.equal(url.searchParams.get('q'), 'RESTORE');
        assert.equal(await page.getByRole('textbox', { name: '搜索', exact: true }).inputValue(), 'RESTORE');
      }
      assert.equal(await page.locator('#adminSidebar').count(), 0);
      const session = await context.request.get(base + '/console-api/session');
      assert.equal(session.status(), 200);
    }
    checks.push('Old admin bookmarks enter only the new backend, preserving filters, settings fragments and session');
    await go('/preview/agent');
    await go('/agent/orders/1');
    const orderDrawer = page.getByRole('dialog', { name: '订单与卡密', exact: true });
    await orderDrawer.waitFor();
    await page.getByText('OWNED-CODE-2', { exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, '/agent-v2/orders');
    await orderDrawer.locator('.el-drawer__close-btn').click();
    await page.waitForFunction(() => !new URL(location.href).searchParams.has('order'));
    checks.push('Old agent order detail opens its new drawer, including code access and close navigation');

    // A fresh browser context represents a cold visitor, without in-flight session responses.
    await context.close();
    context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    page = await context.newPage();
    page.on('pageerror', error => errors.push(error.message));
    await go('/admin/json-assets?section=assets');
    await page.locator('#identifier').waitFor();
    assert.equal(new URL(page.url()).searchParams.get('next'), '/admin-v2/accounts?tab=assets');
    await go('/admin/settings#settings-password');
    await page.locator('#identifier').waitFor();
    assert.equal(new URL(page.url()).searchParams.get('next'), '/admin-v2/settings?tab=password');
    checks.push('Cold old bookmarks keep their new destination through original login');

    for (const width of [1366, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const [url, marker] of [
        ['/', '#verifyForm'],
        ['/admin/login', '#identifier'],
        ['/agent/login', '#agIdentifier'],
        ['/auth/forgot-password', 'form'],
        ['/auth/reset-password', 'form'],
        ['/agent/forgot-password', 'form'],
        ['/agent/reset-password', 'form'],
        ['/agent/register', '#agentRegisterInvite'],
      ]) {
        await go(url);
        await page.locator(marker).first().waitFor();
        assert.equal(await page.locator('script[src*="/static/console/"],link[href*="workspace.css"],script[src*="/static/js/workspace.js"]').count(), 0);
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 2);
        assert.equal(overflow, false, `${url} overflow at ${width}`);
        if (url === '/') {
          await page.locator('.split-visual-panel').waitFor();
          assert.equal(await page.locator('#email').isDisabled(), true);
          await page.locator('#tabWarranty').click();
          await page.locator('#warrantyForm').waitFor({ state: 'visible' });
          await page.locator('#tabRedeem').click();
          await page.locator('#verifyForm').waitFor({ state: 'visible' });
        }
        await page.screenshot({ path: path.join(artifacts, `restored-${width}-${url.replaceAll('/', '-') || 'root'}.png`), fullPage: true, animations: 'disabled' });
      }
    }
    checks.push('Original public layouts, forms and redemption tabs work on desktop and mobile without backend assets');
    await go('/');
    await page.route('**/redeem/verify', route => route.fulfill({
      json: { success: true, valid: true, delivery_mode: 'invite', product: {} },
    }));
    await page.locator('#code').fill('TEST-RESTORATION-LONG-CODE-12345678901234567890');
    await mockAcceptedTerms(page);
    await page.locator('#verifyBtn').click();
    await page.locator('#email').waitFor({ state: 'visible' });
    assert.equal(await page.locator('#email').isDisabled(), false);
    assert.equal(await page.locator('select[name*="team"]').count(), 0);
    await page.locator('#code').fill('ANOTHER-CODE');
    assert.equal(await page.locator('#email').isDisabled(), true);
    checks.push('Invite form validates the code first, resets when code changes and never asks users to select a workspace (mock verification response)');
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(artifacts, 'console-retirement-results.json'), JSON.stringify({ checks, errors }, null, 2));
    console.log(`PASS ${checks.length} retirement/public-page groups`);
  } catch (error) {
    await page.screenshot({ path: path.join(artifacts, 'retirement-failure.png'), fullPage: true });
    console.error(error);
    console.error(JSON.stringify(errors));
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
