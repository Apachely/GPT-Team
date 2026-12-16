// Vendor data is mocked. Saved configuration uses the disposable preview DB.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const base = process.env.CONSOLE_TEST_URL || 'http://127.0.0.1:8017';
assert.equal(new URL(base).hostname, '127.0.0.1');
const artifacts = path.join(__dirname, 'artifacts');
const catalogueGroup = process.env.CONSOLE_CATALOGUE_GROUP || 'SMS 接码';
(async () => {
  await fs.mkdir(artifacts, { recursive: true });
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 } });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const checks = [], errors = [];
  page.on('pageerror', e => errors.push(e.message));
  const check = message => { checks.push(message); console.log('PASS ' + message); };
  const settle = async () => {
    await page.locator('.business-page').waitFor();
    await page.waitForTimeout(350);
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
  };
  const go = async url => { await page.goto(base + url); await settle(); };
  const fit = async () => {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
    const overflow = await page.locator('.filter-bar').evaluateAll(forms => forms.flatMap(form => [...form.children].filter(el => {
      const parent = form.getBoundingClientRect(), rect = el.getBoundingClientRect();
      return rect.right > parent.right + 2 || rect.left < parent.left - 2;
    }).map(el => el.className)));
    assert.deepEqual(overflow, []);
  };
  const dialog = () => page.locator('.console-form-dialog:visible');
  const group = label => dialog().locator('.el-segmented__item').filter({ hasText: label }).click();
  const close = async () => { await dialog().getByRole('button', { name: '取消', exact: true }).click(); };
  const discard = async () => {
    await close();
    await page.getByRole('button', { name: '放弃修改', exact: true }).click();
    await dialog().waitFor({ state: 'hidden' });
  };
  const open = async () => { await page.getByRole('button', { name: '运行配置', exact: true }).click(); await dialog().waitFor(); };
  const shot = name => page.screenshot({ path: path.join(artifacts, name + '.png') });
  try {
    await go('/preview/admin');
    const existing = (await (await context.request.get(base + '/console-api/sms/config')).json()).providers;
    const csrf = (await context.cookies()).find(cookie => cookie.name === 'csrf_token').value;
    for (const key of ['smsbower', 'herosms']) {
      const reset = await context.request.post(base + `/console-api/sms/${key}/config`, {
        headers: { 'X-CSRF-Token': csrf, Origin: base },
        data: { revision: existing[key].revision, clear_api_key: true, service: '', country: '', max_price: 0, in_stock_only: true },
      });
      assert.equal(reset.status(), 200);
    }
    for (const width of [1569, 1024, 390]) {
      await page.setViewportSize({ width, height: 912 });
      for (const url of ['/admin-v2/', '/admin-v2/mailboxes', '/admin-v2/transactions?tab=records', '/admin-v2/settings?tab=audit']) {
        await go(url);
        await fit();
        assert.equal(await page.locator('.search-heading').count(), 0);
      }
      check(`Global filters fit at ${width}px without nested filter headings`);
    }
    await page.setViewportSize({ width: 1569, height: 912 });
    await go('/admin-v2/');
    assert.equal(await page.locator('.workspace-metric').count(), 4);
    assert.equal(await page.locator('button.workspace-metric').count(), 3);
    await page.locator('.workspace-metric').filter({ hasText: '已过期' }).click();
    await settle();
    assert.equal(new URL(page.url()).searchParams.get('status'), 'expired');
    await page.getByRole('textbox', { name: '搜索工作区', exact: true }).fill('sample');
    await page.getByRole('textbox', { name: '搜索工作区', exact: true }).press('Enter');
    await settle();
    assert.equal(new URL(page.url()).searchParams.get('q'), 'sample');
    await page.getByRole('button', { name: '重置', exact: true }).click();
    await settle();
    assert.equal(new URL(page.url()).searchParams.get('q'), null);
    assert.equal(new URL(page.url()).searchParams.get('status'), null);
    await shot('filters-workspaces-light');
    check('Workspace metrics use the correct filters; Enter and reset retain their contract');

    await go('/admin-v2/accounts?tab=jobs');
    await open();
    await group('网络代理');
    assert.equal(await dialog().getByRole('textbox', { name: '动态代理提取地址', exact: true }).count(), 0);
    await group('静态代理');
    assert.equal(await dialog().getByRole('textbox', { name: '静态代理池', exact: true }).count(), 1);
    assert.equal(await dialog().getByRole('textbox', { name: '动态代理提取地址', exact: true }).count(), 0);
    await dialog().getByLabel('静态代理地址填写说明', { exact: true }).hover();
    await page.getByRole('tooltip').filter({ hasText: 'SOCKS5' }).waitFor();
    await group('动态代理');
    assert.equal(await dialog().getByRole('textbox', { name: '静态代理池', exact: true }).count(), 0);
    await shot('filters-proxy-hints');
    await discard();
    await open();
    await group('网络代理');
    await close();
    assert.equal(await page.locator('.el-message-box:visible').count(), 0);
    check('Proxy mode-specific fields, hints and tab-only close guard work');

    let catalogRequests = 0;
    const catalog = {
      success: true, balance: { value: '12.345' },
      services: { value: [{ id: 'ab', name: 'Fixture Project' }, { id: 'cd', name: 'Other Fixture' }] },
      countries: { value: [{ id: '2', name: '哈萨克斯坦' }, { id: '3', name: '测试地区' }] },
      updated_at: new Date().toISOString(),
    };
    await page.route('**/console-api/sms/*/catalogue', async route => {
      catalogRequests++;
      await route.fulfill({ json: catalog });
    });
    await page.route('**/console-api/sms/*/prices', route => route.fulfill({
      json: { success: true, rows: [
        { service: 'ab', country: '2', price: '0.08', stock: 20 },
        { service: 'ab', country: '3', price: '1.5', stock: 0 },
      ] },
    }));
    await open();
    await group(catalogueGroup);
    await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).waitFor();
    await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).fill('fixture-bower-key');
    await group('HeroSMS');
    await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).fill('fixture-hero-key');
    await group('SMSBower');
    assert.equal(await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).inputValue(), 'fixture-bower-key');
    await group('网络代理');
    await group(catalogueGroup);
    assert.equal(await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).inputValue(), 'fixture-bower-key');
    await dialog().getByRole('button', { name: '保存并连接', exact: true }).click();
    await dialog().locator('.sms-account-status strong').filter({ hasText: '12.345' }).waitFor();
    assert.equal(await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).inputValue(), '');
    assert.equal(catalogRequests, 1);
    const config = (await (await context.request.get(base + '/console-api/sms/config')).json()).providers;
    assert.equal(config.smsbower.has_key, true);
    assert.equal(config.herosms.has_key, false);
    assert.ok(!JSON.stringify(config).includes('fixture-bower-key'));
    check('Platform drafts survive switching; saved API key is never returned to the browser');

    await dialog().locator('.el-select').filter({ has: page.getByRole('combobox', { name: '短信项目', exact: true }) }).click();
    await page.getByRole('option', { name: 'Fixture Project (ab)', exact: true }).click();
    await dialog().getByRole('button', { name: '查询报价', exact: true }).click();
    await page.waitForTimeout(300);
    assert.equal(await dialog().locator('.sms-prices-table .el-table__body tr').count(), 1);
    await dialog().locator('.el-checkbox').filter({ hasText: '仅显示有库存' }).click();
    assert.equal(await dialog().locator('.sms-prices-table .el-table__body tr').count(), 2);
    await dialog().getByRole('spinbutton', { name: '报价上限', exact: true }).fill('0.1');
    await dialog().getByRole('spinbutton', { name: '报价上限', exact: true }).blur();
    assert.equal(await dialog().locator('.sms-prices-table .el-table__body tr').count(), 1);
    await dialog().getByRole('button', { name: '保存设置', exact: true }).click();
    await page.waitForTimeout(300);
    assert.equal(await dialog().locator('.sms-prices-table .el-table__body tr').count(), 1);
    await shot('filters-sms-fixture-light');
    check('Project selection, live-query table, stock and maximum-price filters work with mocked vendor data');
    await group('HeroSMS');
    await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).fill('');
    await close();
    await dialog().waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: '切换夜间模式', exact: true }).click();
    await page.waitForTimeout(550);
    await open();
    await group(catalogueGroup);
    await dialog().getByRole('textbox', { name: '平台 API Key', exact: true }).waitFor();
    await dialog().getByRole('button', { name: '刷新平台数据', exact: true }).click();
    await page.waitForTimeout(350);
    await shot('filters-sms-dark');
    await page.setViewportSize({ width: 390, height: 844 });
    await page.mouse.move(370, 8);
    await page.waitForTimeout(450);
    const rect = await dialog().boundingBox();
    assert.ok(rect.x >= 0 && rect.x + rect.width <= 392);
    const bodyFit = await dialog().locator('.el-dialog__body').evaluate(el => el.scrollWidth <= el.clientWidth + 2);
    assert.ok(bodyFit);
    await shot('filters-sms-mobile');
    check('SMS modal fits mobile with a scrollable body and dark-theme controls');
    await page.setViewportSize({ width: 1569, height: 912 });
    await page.unroute('**/console-api/sms/*/prices');
    await page.route('**/console-api/sms/*/prices', route => route.fulfill({ status: 422, json: { detail: '平台拒绝访问，请检查 API Key' } }));
    await dialog().getByRole('button', { name: '查询报价', exact: true }).click();
    await dialog().getByRole('alert').filter({ hasText: '平台拒绝访问' }).waitFor();
    assert.equal(new URL(page.url()).pathname, '/admin-v2/accounts');
    assert.equal((await context.request.get(base + '/console-api/session')).status(), 200);
    await close();
    check('Vendor credential errors stay in the dialog and do not log out the administrator');
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(artifacts, 'filters-sms-results.json'), JSON.stringify({
      checks, errors, vendor_data: 'mocked; no real API key or paid action used',
    }, null, 2));
  } catch (e) {
    await shot('filters-sms-failure');
    console.error(e);
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
