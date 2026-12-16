// Settings mutations run only against the disposable console_preview.py fixture.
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
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 } });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [], checks = [], writes = [];
  page.on('pageerror', error => {
    errors.push(error.message);
    console.error('PAGE ERROR', page.url(), error.stack);
  });
  page.on('request', request => {
    if (request.method() === 'POST') writes.push({ path: new URL(request.url()).pathname, body: request.postDataJSON() });
  });
  const check = label => { checks.push(label); console.log('PASS ' + label); };
  const settle = async () => {
    await page.locator('.layout-container').waitFor();
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
    await page.waitForTimeout(150);
  };
  const go = async tab => { await page.goto(base + '/admin-v2/settings?tab=' + tab); await settle(); };
  const group = key => page.locator(`[data-setting="${key}"]`);
  const number = (key, name) => group(key).getByRole('spinbutton', { name, exact: true });
  const text = (key, name) => group(key).getByRole('textbox', { name, exact: true });
  const saveButton = () => page.getByRole('button', { name: '保存更改', exact: true });
  const save = async () => {
    await saveButton().click();
    await page.waitForFunction(() => document.querySelector('.settings-save-state')?.textContent?.includes('无未保存'));
    await settle();
  };
  const settings = async () => {
    const result = await context.request.get(base + '/admin/settings', { headers: { Accept: 'text/html', 'X-Workspace-Data': '1' } });
    assert.equal(result.status(), 200);
    return result.json();
  };
  const screenshot = name => page.screenshot({ path: path.join(artifacts, `settings-${name}.png`), fullPage: true });
  try {
    await page.goto(base + '/preview/admin');
    await settle();
    await go('general');
    assert.equal(await page.getByRole('button', { name: '配置', exact: true }).count(), 0);
    assert.equal(await page.getByText('前台配色', { exact: true }).count(), 0);
    assert.equal(await page.getByText('前台风格', { exact: true }).count(), 0);
    assert.ok(await saveButton().isDisabled());
    const siteRect = await group('site-identity').boundingBox();
    const modeRect = await group('delivery-mode').boundingBox();
    assert.ok(siteRect.y < modeRect.y);
    assert.equal(await page.locator('.settings-section').count(), 2);
    assert.ok((await page.locator('.settings-savebar').boundingBox()).y < 700);
    await screenshot('general-desktop');
    check('Purpose-based compact sections fit one screen; obsolete themes and configure dialogs removed');

    const original = await settings();
    const oldTitle = await text('site-identity', '站点名称').inputValue();
    const siteName = `设置验收-${Date.now().toString(36)}`;
    await text('site-identity', '站点名称').fill(siteName);
    await group('delivery-mode').getByText('JSON 账号', { exact: true }).click();
    writes.length = 0;
    await save();
    assert.deepEqual(writes.map(item => item.path), ['/admin/settings/site-identity', '/admin/settings/delivery-mode']);
    const stored = await settings();
    assert.equal(stored.site_name, siteName);
    assert.equal(stored.delivery_mode, 'json');
    assert.equal(stored.ui_theme, original.ui_theme);
    assert.equal(stored.ui_style, original.ui_style);
    await text('site-identity', '站点名称').fill(oldTitle);
    await group('delivery-mode').getByText(original.delivery_mode === 'hybrid' ? '双模式' : original.delivery_mode === 'invite' ? '邮箱邀请' : 'JSON 账号', { exact: true }).click();
    await save();
    check('Unified save writes only changed groups and preserves legacy theme values');

    await text('site-identity', '站点名称').fill('');
    writes.length = 0;
    await saveButton().click();
    await group('site-identity').getByText('请填写站点名称', { exact: true }).waitFor();
    assert.equal(writes.length, 0);
    await text('site-identity', '站点名称').fill('尚未保存的站点');
    await page.locator('.layout-menu-scroller').getByRole('menuitem', { name: '业务规则', exact: true }).click();
    await page.locator('.el-message-box').getByRole('button', { name: '继续编辑', exact: true }).click();
    assert.equal(await text('site-identity', '站点名称').inputValue(), '尚未保存的站点');
    assert.equal(new URL(page.url()).searchParams.get('tab'), 'general');
    await page.getByRole('button', { name: '刷新设置', exact: true }).click();
    await page.locator('.el-message-box').getByRole('button', { name: '继续编辑', exact: true }).click();
    assert.equal(await text('site-identity', '站点名称').inputValue(), '尚未保存的站点');
    await page.getByRole('button', { name: '重置', exact: true }).click();
    await page.locator('.el-message-box').getByRole('button', { name: '放弃修改', exact: true }).click();
    assert.equal(await text('site-identity', '站点名称').inputValue(), oldTitle);
    assert.ok(await saveButton().isDisabled());
    check('Required-field validation, navigation/refresh guards and reset preserve or discard drafts explicitly');

    await go('business');
    const beforeBusiness = await settings();
    const newCapacity = Number(beforeBusiness.default_team_max_members) === 9 ? 8 : 9;
    const newInterval = Number(beforeBusiness.token_refresh_interval_minutes) === 45 ? 40 : 45;
    await number('team-import', '默认总席位').fill(String(newCapacity));
    await page.getByRole('button', { name: '后台定时任务', exact: true }).click();
    await number('token-refresh', '凭据刷新间隔 (分钟)').fill(String(newInterval));
    await page.route('**/admin/settings/token-refresh', route => route.fulfill({
      status: 500, contentType: 'application/json', body: JSON.stringify({ success: false, error: '模拟保存失败' }),
    }));
    writes.length = 0;
    await saveButton().click();
    await group('token-refresh').getByText('模拟保存失败', { exact: true }).waitFor();
    await page.waitForFunction(() => document.querySelector('.settings-save-state')?.textContent?.includes('1 组'));
    assert.equal((await settings()).default_team_max_members, String(newCapacity));
    assert.equal((await settings()).token_refresh_interval_minutes, beforeBusiness.token_refresh_interval_minutes);
    assert.equal(Number(await number('token-refresh', '凭据刷新间隔 (分钟)').inputValue()), newInterval);
    assert.equal(await group('team-import').getByText('未保存', { exact: true }).count(), 0);
    await screenshot('partial-failure');
    await page.unroute('**/admin/settings/token-refresh');
    writes.length = 0;
    await save();
    assert.deepEqual(writes.map(item => item.path), ['/admin/settings/token-refresh']);
    assert.equal((await settings()).token_refresh_interval_minutes, String(newInterval));
    check('Partial failures preserve unsaved values; retry does not resubmit successful groups');

    const currentCapacity = Number(await number('team-import', '默认总席位').inputValue());
    await number('team-import', '默认总席位').fill(String(currentCapacity + 1));
    await page.route('**/admin/settings/team-import', async route => {
      await new Promise(resolve => setTimeout(resolve, 700));
      await route.continue();
    });
    writes.length = 0;
    await saveButton().dblclick({ force: true });
    await page.waitForFunction(() => document.querySelector('.settings-save-state')?.textContent?.includes('无未保存'));
    assert.equal(writes.filter(item => item.path === '/admin/settings/team-import').length, 1);
    await page.unroute('**/admin/settings/team-import');
    await number('team-import', '默认总席位').fill(String(beforeBusiness.default_team_max_members));
    await number('token-refresh', '凭据刷新间隔 (分钟)').fill(String(beforeBusiness.token_refresh_interval_minutes));
    await save();
    check('Repeated save clicks submit once; original business values can be restored');
    await screenshot('business-desktop');

    await go('mail');
    assert.ok(await text('smtp', 'SMTP 主机').isVisible());
    await text('webhook', 'Webhook 地址').fill(`https://example.test/inventory/${Date.now()}`);
    writes.length = 0;
    await save();
    assert.deepEqual(writes.map(item => item.path), ['/admin/settings/webhook']);
    assert.ok(!('api_key' in writes[0].body));
    await group('webhook').getByRole('button', { name: '库存预警高级选项' }).click();
    await group('webhook').locator('.el-switch').filter({
      has: page.getByRole('switch', { name: '清除已保存 API Key', exact: true }),
    }).click();
    writes.length = 0;
    await save();
    assert.equal(writes[0].body.api_key, '');
    assert.equal(await group('webhook').getByRole('switch', { name: '清除已保存 API Key', exact: true }).isChecked(), false);
    check('Untouched incomplete SMTP fields do not block webhook save; blank secrets retain values and explicit clear works');

    await text('smtp', 'SMTP 主机').fill('smtp.example.test');
    await text('smtp', '发件邮箱').fill('sender@example.test');
    await group('smtp').getByLabel('邮箱授权码', { exact: true }).fill('FixtureMailAuthorization-2026!');
    await group('smtp').locator('.el-select').click();
    await page.getByRole('option', { name: 'STARTTLS', exact: true }).click();
    writes.length = 0;
    await save();
    assert.deepEqual(writes.map(item => item.path), ['/admin/smtp/config']);
    assert.equal(writes[0].body.smtp_tls, false);
    assert.equal(writes[0].body.smtp_starttls, true);
    assert.ok(!('transport' in writes[0].body));
    assert.equal((await settings()).smtp_config.password_configured, true);
    await text('smtp', '发件名称').fill(`运营通知-${Date.now()}`);
    await save();
    assert.equal((await settings()).smtp_config.password_configured, true);
    assert.equal(await group('smtp').getByLabel('邮箱授权码', { exact: true }).inputValue(), '');
    check('SMTP encryption selector maps to existing flags; later edits retain the saved authorization secret');

    for (const [width, height, name] of [[1569, 912, 'desktop'], [1024, 900, 'tablet'], [390, 844, 'mobile']]) {
      await page.setViewportSize({ width, height });
      for (const tab of ['general', 'business', 'mail', 'advanced']) {
        await go(tab);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2), `${tab} overflow at ${width}`);
        const fields = await page.locator('.settings-fields .el-input:visible, .settings-fields .el-input-number:visible').evaluateAll(elements =>
          elements.every(element => element.getBoundingClientRect().right <= document.documentElement.clientWidth));
        assert.ok(fields, `${tab} field overflow at ${width}`);
        await saveButton().scrollIntoViewIfNeeded();
        assert.ok(await saveButton().isVisible());
        if (tab === 'mail' && width === 1569) {
          await group('smtp').scrollIntoViewIfNeeded();
          await screenshot('mail-desktop');
        }
        if (tab === 'business') {
          const first = await group('team-import').boundingBox();
          const second = await group('seat-safety').boundingBox();
          assert.ok(first.y < second.y);
          await group('team-import').scrollIntoViewIfNeeded();
          await screenshot(`business-${name}`);
        }
      }
    }
    check('General/business/mail/advanced forms fit desktop, tablet and mobile viewports');

    await page.setViewportSize({ width: 1569, height: 912 });
    await page.goto(base + '/preview/admin-initial-password');
    await settle();
    const account = page.locator('.account-drawer');
    await account.waitFor();
    assert.equal(new URL(page.url()).searchParams.get('tab'), 'password');
    assert.equal(await account.getByRole('button', { name: '关闭', exact: true }).count(), 0);
    await account.getByText('请先修改初始密码', { exact: true }).waitFor();
    await account.getByLabel('原密码', { exact: true }).fill('ConsolePreview-2026!');
    await account.getByLabel('新密码 (至少 8 位)', { exact: true }).fill('SettingsPreview-2026!');
    await account.getByLabel('确认新密码', { exact: true }).fill('Mismatch-2026!');
    writes.length = 0;
    await account.getByRole('button', { name: '更新密码' }).click();
    await account.getByText('两次密码不一致', { exact: true }).waitFor();
    assert.equal(writes.length, 0);
    await account.getByLabel('确认新密码', { exact: true }).fill('SettingsPreview-2026!');
    await account.getByRole('button', { name: '更新密码' }).click();
    await page.locator('#identifier').waitFor();
    await page.locator('#identifier').fill('json-admin');
    await page.locator('#password').fill('SettingsPreview-2026!');
    await page.locator('#submitBtn').click();
    await settle();
    assert.equal(new URL(page.url()).pathname, '/admin-v2/');
    check('Mandatory initial-password drawer cannot be dismissed; validates confirmation and returns through the original login');
    await page.getByRole('button', { name: '账号菜单', exact: true }).click();
    await page.getByRole('menuitem', { name: '个人设置', exact: true }).click();
    await account.getByRole('tab', { name: '修改密码', exact: true }).click();
    await account.getByLabel('原密码', { exact: true }).fill('SettingsPreview-2026!');
    await account.getByLabel('新密码 (至少 8 位)', { exact: true }).fill('ConsolePreview-2026!');
    await account.getByLabel('确认新密码', { exact: true }).fill('ConsolePreview-2026!');
    await account.getByRole('button', { name: '更新密码' }).click();
    await page.locator('#identifier').waitFor();
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(artifacts, 'settings-results.json'), JSON.stringify({ checks, errors }, null, 2));
    console.log(`PASS ${checks.length} settings workflows`);
  } catch (error) {
    await screenshot('failure');
    console.error(error);
    console.error((await page.locator('body').innerText()).slice(-6500));
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
