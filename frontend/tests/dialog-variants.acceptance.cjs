// Read-only layout checks for rare and conditional dialogs, using synthetic GET rows.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const base = process.env.CONSOLE_TEST_URL || 'http://127.0.0.1:8015';
assert.equal(new URL(base).hostname, '127.0.0.1');
const artifacts = process.env.CONSOLE_ARTIFACTS || path.join(__dirname, 'artifacts');
(async () => {
  await fs.mkdir(artifacts, { recursive: true });
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 } });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [], writes = [], checks = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', r => { if (!['GET', 'HEAD'].includes(r.method())) writes.push(r.url()); });
  const synthetic = {
    '/admin/agents/applications': { items: [{ id: 999, username: 'dialog-fixture', email: 'dialog@example.test', status: 'pending' }], total: 1 },
    '/admin/support': { tickets: [[{ id: 999, reason: 'Dialog layout fixture', status: 'pending' }, 'LAYOUT-ONLY']] },
    '/admin/announcements': { items: [{ id: 999, title: 'Dialog layout fixture', markdown: 'Text', enabled: false, sort_order: 0 }] },
    '/agent/support': { tickets: [{ id: 999, reason: 'Dialog layout fixture', status: 'waiting_user' }] },
  };
  await page.route(url => !!synthetic[url.pathname] || /^\/admin\/teams\/\d+\/members\/list$/.test(url.pathname), async route => {
    assert.equal(route.request().method(), 'GET');
    await route.fulfill({ json: synthetic[new URL(route.request().url()).pathname] || { members: [] } });
  });
  const modal = () => page.locator('.console-form-dialog:visible');
  const field = key => modal().locator(`[data-field="${key}"]`);
  const go = async url => {
    await page.goto(base + url);
    await page.locator('.business-page').waitFor();
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
  };
  const inspect = async label => {
    await modal().waitFor();
    await page.waitForTimeout(180);
    const box = await modal().boundingBox();
    const viewport = page.viewportSize();
    assert.ok(box.x >= 0 && box.x + box.width <= viewport.width + 1 && box.y >= 0 && box.y + box.height <= viewport.height + 1, label);
    assert.equal(await modal().evaluate(el => {
      const body = el.querySelector('.el-dialog__body');
      return body.scrollWidth > body.clientWidth + 2;
    }), false, label);
    await modal().getByRole('button', { name: '取消', exact: true }).click();
    const discard = page.locator('.el-message-box:visible').getByRole('button', { name: '放弃修改', exact: true });
    if (await discard.isVisible()) await discard.click();
    await modal().waitFor({ state: 'hidden' });
    checks.push({ label, width: viewport.width });
  };
  const rowAction = async (label, more = false) => {
    const row = page.locator('.el-table__body tbody tr').first();
    if (more) {
      await row.getByRole('button', { name: '更多操作', exact: true }).click();
      await page.getByRole('menuitem', { name: label, exact: true }).click();
    } else await row.getByRole('button', { name: label, exact: true }).click();
  };
  try {
    await go('/preview/admin');
    for (const width of [1569, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 912 });
      for (const [url, label, more] of [
        ['/admin-v2/agents?tab=applications', '通过'],
        ['/admin-v2/agents?tab=applications', '驳回'],
        ['/admin-v2/transactions?tab=support', '处理'],
        ['/admin-v2/settings?tab=announcements', '编辑'],
        ['/admin-v2/catalog?tab=codes', '恢复撤回记录', true],
      ]) {
        await go(url);
        await rowAction(label, more);
        await inspect(url + ': ' + label);
      }
      await go('/admin-v2/catalog?tab=codes');
      await page.locator('.el-table__header-wrapper .el-checkbox').click();
      await page.getByRole('button', { name: /^批量操作/ }).click();
      await page.getByRole('menuitem', { name: '批量修改', exact: true }).click();
      await inspect('批量修改卡密');

      await go('/admin-v2/');
      await rowAction('成员');
      await page.locator('.el-drawer:visible').getByRole('button', { name: '邀请成员', exact: true }).click();
      await inspect('成员抽屉上方的邀请弹窗');
      await page.locator('.el-drawer:visible .el-drawer__close-btn').click();

      await go('/admin-v2/');
      await page.getByRole('button', { name: '导入工作区', exact: true }).click();
      assert.equal(await modal().getByRole('button', { name: '选择文件', exact: true }).count(), 0);
      await modal().getByText('批量文本', { exact: true }).click();
      await modal().getByRole('button', { name: '选择文件', exact: true }).waitFor();
      assert.equal(await field('email').count(), 0);
      await modal().getByText('JSON 文件', { exact: true }).click();
      await inspect('工作区批量文本与 JSON 导入');

      await page.getByRole('button', { name: 'OAuth', exact: true }).click();
      await modal().getByText('解析回调', { exact: true }).click();
      await field('callback_text').waitFor();
      await inspect('OAuth 回调模式');

      await go('/admin-v2/catalog?tab=codes');
      await page.getByRole('button', { name: '生成卡密', exact: true }).click();
      await field('type').locator('.el-select').click();
      await page.getByRole('option', { name: '单个生成', exact: true }).click();
      await field('code').waitFor();
      assert.equal(await field('count').count(), 0);
      await field('validity_start_mode').locator('.el-select').click();
      await page.getByRole('option', { name: '创建完成后', exact: true }).click();
      await field('timing_buffer_minutes').waitFor();
      await field('has_warranty').locator('.el-switch').click();
      await field('warranty_hours').waitFor();
      await inspect('卡密单个生成、提前计时和质保');

      await go('/admin-v2/agents?tab=recharge');
      await page.getByRole('button', { name: '生成充值卡', exact: true }).click();
      await field('expiry_mode').locator('.el-select').click();
      await page.getByRole('option', { name: '指定日期', exact: true }).click();
      await field('expires_at').waitFor();
      await inspect('充值卡指定日期');
      console.log(`PASS Rare and conditional admin dialogs at ${width}px`);
    }
    await go('/preview/agent');
    for (const width of [1569, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 912 });
      await go('/agent-v2/support');
      await rowAction('补充资料');
      await inspect('代理补充售后资料');
    }
    assert.deepEqual(errors, []);
    assert.deepEqual(writes, []);
    await fs.writeFile(path.join(artifacts, 'dialog-variants-results.json'), JSON.stringify({ checks, errors, writes }, null, 2));
    console.log('PASS No page errors or mutations while inspecting dialog variants');
  } catch (error) {
    await page.screenshot({ path: path.join(artifacts, 'dialog-variants-failure.png') });
    console.error(error);
    console.error((await page.locator('body').innerText()).slice(-2500));
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
