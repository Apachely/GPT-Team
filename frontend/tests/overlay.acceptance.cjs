// Deployment-specific inventory responses are mocked; no production writes.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const path = require('node:path');
const base = process.env.CONSOLE_TEST_URL;
assert.equal(new URL(base).hostname, '127.0.0.1');
(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  const page = await browser.newPage({ viewport: { width: 1569, height: 912 } });
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  try {
    await page.goto(base + '/preview/admin');
    await page.locator('.business-page').waitFor();
    await page.route('**/admin/json-assets?**', async route => {
      const url = new URL(route.request().url());
      if (url.searchParams.get('section') !== 'accounts') return route.continue();
      await route.fulfill({ json: {
        json_accounts: [{ id: 901, email: 'fixture@example.test', chatgpt_password: 'fixture-only',
          sms_verified_label: '未接码', join_status_label: '未加入',
          workspace_type_label: '标准', sell_status_label: '未出售' }],
        json_total: 1, json_page: 1, json_status_options: [],
      } });
    });
    await page.goto(base + '/admin-v2/accounts?tab=accounts');
    await page.getByRole('heading', { name: '账号库存', exact: true }).waitFor();
    await page.locator('.el-table__body tr').first().waitFor();
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el =>
      getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
    await page.locator('.el-table__header .el-checkbox').first().click();
    await page.locator('.selection-count').filter({ hasText: '已选择 1 条' }).waitFor();
    assert.equal(await page.getByRole('button', { name: /^删除 \(/ }).count(), 0);
    assert.equal(await page.getByRole('button', { name: '加入工作区', exact: true }).isEnabled(), true);
    assert.equal(await page.getByRole('button', { name: '补接码', exact: true }).isEnabled(), true);
    console.log('PASS Inventory heading, selection and existing controls; no task-delete action');
    await page.getByRole('button', { name: '运行配置', exact: true }).click();
    const dialog = page.locator('.console-form-dialog:visible');
    await dialog.locator('.el-segmented__item').filter({ hasText: 'SMS 接码' }).click();
    await dialog.getByRole('textbox', { name: '通道密钥', exact: true }).waitFor();
    assert.equal(await dialog.getByRole('button', { name: '保存', exact: true }).isVisible(), true);
    await dialog.locator('.el-segmented__item').filter({ hasText: '平台查询' }).click();
    await dialog.getByRole('textbox', { name: '平台 API Key', exact: true }).waitFor();
    assert.equal(await dialog.getByRole('button', { name: '保存', exact: true }).count(), 0);
    await dialog.getByRole('button', { name: '取消', exact: true }).click();
    console.log('PASS Runtime SMS controls remain separate from read-only vendor queries');
    for (const width of [1569, 390]) {
      await page.setViewportSize({ width, height: 912 });
      await page.waitForTimeout(300);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 2), false);
      await page.screenshot({ path: path.join(__dirname, 'artifacts', `overlay-inventory-${width}.png`), fullPage: true });
    }
    assert.deepEqual(errors, []);
    console.log('PASS Inventory fits desktop and mobile without JavaScript errors');
  } catch (error) {
    await page.screenshot({ path: path.join(__dirname, 'artifacts', 'overlay-failure.png'), fullPage: true });
    throw error;
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
