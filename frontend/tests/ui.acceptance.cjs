// Interaction/visual acceptance against the disposable loopback preview only.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const base = process.env.CONSOLE_TEST_URL || 'http://127.0.0.1:8015';
assert.equal(new URL(base).hostname, '127.0.0.1');
const artifacts = process.env.CONSOLE_ARTIFACTS || path.join(__dirname, 'artifacts');
(async () => {
  await fs.mkdir(artifacts, { recursive: true });
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 }, reducedMotion: 'no-preference' });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [], checks = [];
  page.on('pageerror', e => errors.push(e.message));
  const check = label => { checks.push(label); console.log('PASS ' + label); };
  const settle = async () => {
    await page.locator('.business-page').waitFor();
    await page.waitForTimeout(400);
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
    assert.equal(await page.locator('.el-alert--error:visible').count(), 0);
  };
  const go = async url => { await page.goto(base + url); await settle(); };
  const menu = label => page.locator('.layout-menu-scroller').getByRole('menuitem', { name: label, exact: true });
  const clickMenu = async (label, title = label) => {
    await menu(label).click();
    await page.getByRole('heading', { name: title, exact: true }).waitFor();
    await settle();
  };
  const screenshot = name => page.screenshot({ path: path.join(artifacts, `koi-${name}.png`), fullPage: true });
  const noOverflow = async () => assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
  try {
    await go('/preview/admin');
    await go('/admin-v2/mailboxes');
    const marker = await page.evaluate(() => window.__uiDocument = crypto.randomUUID());
    await menu('账号中心').click();
    assert.equal(new URL(page.url()).pathname, '/admin-v2/mailboxes');
    await clickMenu('账号工作台');
    await page.getByRole('textbox', { name: '搜索', exact: true }).fill('active');
    await page.getByRole('button', { name: '查询', exact: true }).click();
    await settle();
    await clickMenu('成品库存');
    await clickMenu('账号工作台');
    await page.goBack();
    await page.goBack();
    await settle();
    assert.equal(await page.getByRole('textbox', { name: '搜索', exact: true }).inputValue(), 'active');
    assert.equal(await page.locator('.layout-menu-scroller .el-menu-item.is-active').innerText(), '账号工作台');
    assert.equal(await page.locator('.koi-tabs').count(), 0);
    assert.equal(await page.evaluate(() => window.__uiDocument), marker);
    check('Expandable admin submenus and browser-history filter restoration without tabs or document reload');

    await page.getByRole('button', { name: '隐藏搜索', exact: true }).click();
    await page.locator('.search-band').waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: '显示搜索', exact: true }).click();
    await page.locator('.search-band').waitFor();
    assert.equal(await page.getByRole('button', { name: '筛选条件', exact: true }).count(), 0);
    await page.locator('.search-band form').waitFor();
    const row = page.locator('.el-table__body tbody tr').first();
    await page.getByRole('button', { name: '表格密度', exact: true }).click();
    await page.getByRole('menuitem', { name: '标准', exact: true }).click();
    await page.waitForTimeout(150);
    const standardHeight = (await row.boundingBox()).height;
    await page.getByRole('button', { name: '表格密度', exact: true }).click();
    await page.getByRole('menuitem', { name: '紧凑', exact: true }).click();
    await page.waitForTimeout(150);
    assert.ok((await row.boundingBox()).height < standardHeight);
    const refresh = page.waitForResponse(res => res.url().includes('/admin/json-assets/workbench') && res.status() === 200);
    await page.getByRole('button', { name: '刷新表格', exact: true }).click();
    await refresh;
    await settle();
    assert.equal(await page.evaluate(() => window.__uiDocument), marker);
    check('Search collapse/show, table density and refresh controls work');

    await page.getByRole('button', { name: '运行配置', exact: true }).click();
    await page.locator('.console-form-dialog:visible').waitFor();
    await page.locator('.console-form-dialog:visible .el-dialog__headerbtn').click();
    await page.locator('.console-form-dialog:visible').waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: '表格全屏', exact: true }).click();
    await page.locator('.table-maximized').waitFor();
    const rect = await page.locator('.table-maximized').boundingBox();
    assert.equal(rect.width, 1569);
    await screenshot('table-fullscreen');
    await page.keyboard.press('Escape');
    await page.locator('.table-maximized').waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: '收起菜单', exact: true }).click();
    await page.locator('.el-menu--collapse').waitFor();
    await page.waitForTimeout(350);
    assert.equal((await page.locator('.layout-aside').boundingBox()).width, 72);
    await page.getByRole('button', { name: '展开菜单', exact: true }).click();
    await page.locator('.el-menu--collapse').waitFor({ state: 'hidden' });
    await screenshot('admin-tasks');
    check('Table fullscreen exits with Escape after dialogs; sidebar collapses and restores');

    await clickMenu('工作区');
    await page.locator('.el-pagination__sizes .el-select').click();
    await page.getByRole('option', { name: '50条/页', exact: true }).click();
    await settle();
    assert.equal(new URL(page.url()).searchParams.get('size'), '50');
    const result = await context.request.get(base + '/admin/?per_page=50', { headers: { Accept: 'text/html', 'X-Workspace-Data': '1' } });
    assert.equal((await result.json()).pagination.per_page, 50);
    check('Page-size selector agrees with the existing server pagination contract');

    await go('/admin-v2/mailboxes');
    const batch = 'PAGING-' + Date.now().toString(36);
    await page.getByRole('button', { name: '导入邮箱', exact: true }).click();
    const importDialog = page.locator('.console-form-dialog:visible');
    await importDialog.getByRole('textbox', { name: '批次名称', exact: true }).fill(batch);
    await importDialog.getByRole('textbox', { name: '邮箱----接码 URL', exact: true }).fill(
      Array.from({ length: 55 }, (_, i) => `${batch.toLowerCase()}-${i}@example.test----https://mail.example.test/${i}`).join('\n')
    );
    await importDialog.getByRole('button', { name: '导入', exact: true }).click();
    await importDialog.waitFor({ state: 'hidden' });
    await page.locator('.el-dialog:visible .el-dialog__headerbtn').click();
    await settle();
    await page.getByRole('textbox', { name: '搜索', exact: true }).fill(batch);
    await page.getByRole('button', { name: '查询', exact: true }).click();
    await settle();
    const tableRows = page.locator('.el-table__body tbody tr');
    assert.equal(await tableRows.count(), 25);
    const firstPageEmail = await tableRows.first().innerText();
    await page.locator('.el-pagination .btn-next').click();
    await settle();
    assert.equal(await tableRows.count(), 25);
    assert.notEqual(await tableRows.first().innerText(), firstPageEmail);
    assert.equal(new URL(page.url()).searchParams.get('q'), batch);
    await page.locator('.el-pagination .btn-next').click();
    await settle();
    assert.equal(await tableRows.count(), 5);
    assert.ok(await page.locator('.el-pagination .btn-next').isDisabled());
    await page.locator('.el-pagination .btn-prev').click();
    await settle();
    for (const count of [25, 5, 25]) {
      assert.equal(await tableRows.count(), count);
      await page.locator('.el-table__header-wrapper .el-checkbox').click();
      await page.getByRole('button', { name: `删除 (${count})`, exact: true }).click();
      await page.locator('.el-message-box').getByRole('button', { name: '确定', exact: true }).click();
      await page.locator('.el-message-box').waitFor({ state: 'hidden' });
      await settle();
    }
    assert.equal(await tableRows.count(), 0);
    check('55 real mailbox records paginate with filters; bulk deletion clamps the last page correctly');

    await go('/admin-v2/accounts');
    await page.setViewportSize({ width: 390, height: 844 });
    await settle();
    await noOverflow();
    await page.getByRole('button', { name: '打开菜单', exact: true }).click();
    await page.locator('.mobile-open').waitFor();
    await clickMenu('成品库存');
    await page.locator('.mobile-open').waitFor({ state: 'hidden' });
    await noOverflow();
    await screenshot('admin-mobile');
    check('Mobile submenus dismiss on selection and the table scrolls without page overflow');

    await page.setViewportSize({ width: 1569, height: 912 });
    await go('/preview/agent');
    await menu('分销中心').click();
    await clickMenu('邀请码');
    await clickMenu('客户定价');
    assert.equal(await page.locator('.layout-menu-scroller > .el-menu > .el-sub-menu.is-opened').count(), 1);
    await page.goBack();
    await settle();
    await screenshot('agent-invites');
    await menu('采购与订单').click();
    await clickMenu('商品采购');
    await screenshot('agent-products');
    await page.setViewportSize({ width: 390, height: 844 });
    await settle();
    await noOverflow();
    await screenshot('agent-mobile');
    check('Agent procurement/channel submenus use the same tab-free layout');

    await context.clearCookies();
    await page.route('**/static/console/assets/Workspace-*.js', async route => {
      await new Promise(resolve => setTimeout(resolve, 700));
      await route.continue();
    });
    for (const [url, destination, input] of [
      ['/admin-v2/accounts?tab=jobs', '/admin/login', '#identifier'],
      ['/agent-v2/network?tab=invites', '/agent/login', '#agIdentifier'],
    ]) {
      await page.goto(base + url, { waitUntil: 'domcontentloaded' });
      await page.locator(input).waitFor();
      assert.equal(new URL(page.url()).pathname, destination);
      assert.equal(new URL(page.url()).searchParams.get('next'), url);
    }
    await page.unroute('**/static/console/assets/Workspace-*.js');
    check('Cold unauthenticated deep links preserve their destination while route chunks load slowly');

    const publicPages = [
      ['/admin-v2/login', '/admin/login', '#identifier'],
      ['/agent-v2/login', '/agent/login', '#agIdentifier'],
      ['/auth/forgot-password', '/auth/forgot-password', 'form'],
      ['/agent/forgot-password', '/agent/forgot-password', 'form'],
      ['/agent/application-status', '/agent/application-status', 'main'],
      ['/', '/', 'body'],
    ];
    await context.clearCookies();
    await page.setViewportSize({ width: 1569, height: 912 });
    for (const [url, destination, selector] of publicPages) {
      await page.goto(base + url, { waitUntil: 'domcontentloaded' });
      await page.locator(selector).first().waitFor();
      assert.equal(new URL(page.url()).pathname, destination);
      assert.equal(await page.locator('script[src*="/static/console/"]').count(), 0);
      await screenshot('public-' + destination.replaceAll('/', '-'));
    }
    check('Redemption, original login/recovery and application-status pages do not load the new UI');
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await go('/preview/admin');
    assert.equal(await page.locator('.el-button').first().evaluate(el => getComputedStyle(el).transitionDuration), '0s');
    check('Reduced-motion preference disables custom transitions');
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(artifacts, 'koi-ui-results.json'), JSON.stringify({ checks, errors }, null, 2));
    console.log(`PASS ${checks.length} UI interaction groups`);
  } catch (error) {
    await screenshot('ui-failure');
    console.error(error);
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
