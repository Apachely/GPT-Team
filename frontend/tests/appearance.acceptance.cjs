// UI preference and account mutations are restricted to the disposable fixture.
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
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 }, colorScheme: 'light' });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [], checks = [];
  page.on('pageerror', error => errors.push(error.message));
  const check = label => { checks.push(label); console.log('PASS ' + label); };
  const settle = async () => {
    await page.locator('.business-page').waitFor();
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
    await page.waitForTimeout(250);
  };
  const go = async url => { await page.goto(base + url); await settle(); };
  const screenshot = name => page.screenshot({ path: path.join(artifacts, `appearance-${name}.png`), fullPage: true, animations: 'disabled' });
  const menu = name => page.locator('.layout-menu-scroller').getByRole('menuitem', { name, exact: true });
  const drawer = () => page.locator('.account-drawer:visible');
  const openAccount = async () => {
    await page.getByRole('button', { name: '账号菜单', exact: true }).click();
    await page.getByRole('menuitem', { name: '个人设置', exact: true }).click();
    await drawer().waitFor();
    await page.waitForFunction(() => {
      const el = document.querySelector('.account-drawer');
      const rect = el?.getBoundingClientRect();
      return rect && rect.x >= -1 && rect.right <= innerWidth + 1 &&
        !el.getAnimations().some(animation => animation.playState === 'running');
    });
  };
  const assertDark = async selector => {
    const colors = await page.locator(selector).evaluateAll(elements => elements.map(el => getComputedStyle(el).backgroundColor));
    for (const color of colors) {
      const rgb = color.match(/\d+/g)?.map(Number);
      assert.ok(rgb && rgb.slice(0, 3).every(value => value < 100), `${selector}: ${color}`);
    }
  };
  try {
    await go('/preview/admin');
    await go('/admin-v2/settings?tab=general');
    assert.equal(await page.locator('.koi-tabs').count(), 0);
    assert.equal(await menu('系统维护').count(), 0);
    assert.equal(await menu('个人设置').count(), 0);
    await screenshot('general-light');
    await page.getByRole('button', { name: '收起菜单' }).click();
    await page.waitForTimeout(300);
    assert.equal((await page.locator('.layout-aside').boundingBox()).width, 72);
    await page.reload(); await settle();
    assert.equal(await page.getByRole('button', { name: '展开菜单' }).getAttribute('aria-expanded'), 'false');
    const settingsMenu = page.locator('.layout-menu-scroller .el-sub-menu').last();
    await settingsMenu.locator('.el-sub-menu__title').hover();
    await page.locator('.el-menu--popup:visible').getByRole('menuitem', { name: '业务规则', exact: true }).click();
    await settle();
    assert.equal(new URL(page.url()).searchParams.get('tab'), 'business');
    await screenshot('collapsed-submenu');
    await page.getByRole('button', { name: '展开菜单' }).click();
    await page.waitForTimeout(300);
    assert.equal((await page.locator('.layout-aside').boundingBox()).width, 236);
    assert.ok(await menu('业务规则').isVisible());
    await menu('邮箱与通知').click(); await settle();
    check('Sidebar collapses to 72px, persists after reload, opens popup submenus and restores the active submenu');

    await page.getByRole('button', { name: '切换夜间模式' }).click();
    await page.waitForFunction(() => document.querySelector('.theme-toggle')?.getAttribute('aria-busy') === 'false');
    assert.equal(await page.locator('html').getAttribute('class'), 'dark');
    await assertDark('.main-content, .layout-aside, .layout-header, .settings-band');
    await screenshot('mail-dark');
    await page.reload(); await settle();
    assert.equal(await page.evaluate(() => localStorage.getItem('console:theme')), 'dark');
    assert.ok(await page.getByRole('button', { name: '切换浅色模式' }).isVisible());
    await page.getByRole('button', { name: '发送测试邮件', exact: true }).click();
    await assertDark('.console-form-dialog:visible');
    await screenshot('dialog-dark');
    await page.locator('.console-form-dialog:visible .el-dialog__headerbtn').click();
    await go('/admin-v2/mailboxes');
    await assertDark('.table-surface, .el-table');
    await screenshot('table-dark');
    check('Night mode covers settings, tables and dialogs and persists after reload');

    const originalUrl = page.url();
    await openAccount();
    assert.equal(page.url(), originalUrl);
    assert.equal(await drawer().getByRole('textbox', { name: /Data URL/ }).count(), 0);
    await assertDark('.account-drawer:visible');
    const name = drawer().getByRole('textbox', { name: '昵称', exact: true });
    const originalName = await name.inputValue();
    await name.fill('未保存的昵称');
    await drawer().getByRole('button', { name: '关闭', exact: true }).click();
    await page.locator('.el-message-box').getByRole('button', { name: '继续编辑' }).click();
    assert.equal(await name.inputValue(), '未保存的昵称');
    await name.fill('界面验收');
    await drawer().getByRole('button', { name: '保存资料' }).click();
    await page.waitForFunction(() => document.querySelector('.account-drawer button.el-button--primary')?.disabled);
    const profile = await context.request.get(base + '/admin/settings/profile');
    assert.equal((await profile.json()).nickname, '界面验收');
    await name.fill(originalName);
    await drawer().getByRole('button', { name: '保存资料' }).click();
    await page.waitForFunction(() => document.querySelector('.account-drawer button.el-button--primary')?.disabled);
    await screenshot('account-dark');
    await drawer().getByRole('button', { name: '关闭', exact: true }).click();
    await drawer().waitFor({ state: 'hidden' });
    check('Account editing stays in the top-right drawer with draft protection and real profile save');

    await page.setViewportSize({ width: 390, height: 844 });
    await go('/admin-v2/settings?tab=business');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
    await screenshot('mobile-dark');
    await page.getByRole('button', { name: '打开菜单' }).click();
    await page.locator('.mobile-open').waitFor();
    await menu('基础设置').click(); await settle();
    assert.equal(await page.locator('.mobile-open').count(), 0);
    await openAccount();
    const mobileDrawer = await drawer().boundingBox();
    assert.ok(mobileDrawer.width <= 391 && mobileDrawer.x >= -1 && mobileDrawer.x + mobileDrawer.width <= 391, JSON.stringify(mobileDrawer));
    await screenshot('mobile-account-dark');
    await drawer().getByRole('button', { name: '关闭', exact: true }).click();
    await page.getByRole('button', { name: '切换浅色模式' }).click();
    await page.waitForFunction(() => document.querySelector('.theme-toggle')?.getAttribute('aria-busy') === 'false');
    await screenshot('mobile-light');
    check('Mobile menu opens/dismisses independently of desktop collapse; drawer and themes fit a 390px screen');

    await page.setViewportSize({ width: 1569, height: 912 });
    await go('/preview/agent');
    await page.getByRole('button', { name: '切换夜间模式' }).click();
    await page.waitForFunction(() => document.querySelector('.theme-toggle')?.getAttribute('aria-busy') === 'false');
    await assertDark('.main-content, .layout-aside, .table-surface');
    await page.getByRole('button', { name: '收起菜单' }).click();
    await page.reload(); await settle();
    assert.equal((await page.locator('.layout-aside').boundingBox()).width, 72);
    await screenshot('agent-dark');
    await openAccount();
    const agentName = drawer().getByRole('textbox', { name: '显示名称', exact: true });
    const previous = await agentName.inputValue();
    const updatedName = '代理验收-' + Date.now().toString(36);
    await agentName.fill(updatedName);
    await drawer().getByRole('button', { name: '保存资料' }).click();
    await page.waitForFunction(() => document.querySelector('.account-drawer button.el-button--primary')?.disabled);
    await page.waitForFunction(value => document.querySelector('.account-trigger')?.textContent.includes(value), updatedName);
    await agentName.fill(previous);
    await drawer().getByRole('button', { name: '保存资料' }).click();
    await page.waitForFunction(() => document.querySelector('.account-drawer button.el-button--primary')?.disabled);
    await drawer().getByRole('button', { name: '关闭', exact: true }).click();
    check('Agent workspace shares working collapse/theme and saves its own account profile');

    await context.clearCookies();
    await page.goto(base + '/admin/login');
    assert.equal(await page.locator('script[src*="/static/console/"]').count(), 0);
    check('Public login remains independent of private workspace appearance');
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(artifacts, 'appearance-results.json'), JSON.stringify({ checks, errors }, null, 2));
    console.log(`PASS ${checks.length} appearance workflows`);
  } catch (error) {
    await screenshot('failure');
    console.error(error);
    console.error((await page.locator('body').innerText()).slice(-4000));
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
