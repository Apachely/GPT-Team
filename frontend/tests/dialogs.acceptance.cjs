// Open real forms against disposable data; this suite never submits mutations.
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
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 }, colorScheme: 'light' });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const checks = [], errors = [], writes = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', request => { if (request.method() === 'POST') writes.push(request.url()); });
  const modal = () => page.locator('.console-form-dialog:visible');
  const settle = async () => {
    await page.locator('.business-page').waitFor();
    await page.waitForFunction(() => ![...document.querySelectorAll('.el-loading-mask')].some(el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden'));
  };
  const go = async url => { await page.goto(base + url, { waitUntil: 'domcontentloaded' }); await settle(); };
  const close = async () => {
    await modal().getByRole('button', { name: '取消', exact: true }).click();
    await page.waitForFunction(() => !!document.querySelector('.el-message-box') ||
      ![...document.querySelectorAll('.console-form-dialog')].some(el => el.getBoundingClientRect().width > 0));
    const box = page.locator('.el-message-box:visible');
    if (await box.count()) await box.getByRole('button', { name: '放弃修改', exact: true }).click();
    await modal().waitFor({ state: 'hidden' });
  };
  const inspect = async name => {
    await modal().waitFor();
    await page.waitForFunction(() => !document.querySelector('.console-form-dialog')?.closest('.el-overlay')
      ?.getAnimations({ subtree: true }).some(animation => animation.playState === 'running'));
    const metrics = await modal().evaluate(el => {
      const box = el.getBoundingClientRect(), footer = el.querySelector('.el-dialog__footer').getBoundingClientRect();
      const body = el.querySelector('.el-dialog__body');
      const fields = [...el.querySelectorAll('.dialog-form-grid .el-form-item')].filter(field => field.getBoundingClientRect().width);
      return {
        width: box.width, x: box.x, right: box.right, bottom: box.bottom,
        footerBottom: footer.bottom, height: innerHeight, viewport: innerWidth,
        columns: [...el.querySelectorAll('.dialog-form-grid')].map(grid => getComputedStyle(grid).gridTemplateColumns.split(' ').length),
        overflow: body.scrollWidth > body.clientWidth + 2,
        fieldsFit: fields.every(field => field.getBoundingClientRect().left >= box.left && field.getBoundingClientRect().right <= box.right),
        textareaSpans: [...el.querySelectorAll('.el-textarea')].every(textarea => textarea.closest('.el-form-item').classList.contains('dialog-field-wide')),
      };
    });
    assert.ok(metrics.x >= 0 && metrics.right <= metrics.viewport + 1, name);
    assert.ok(metrics.bottom <= metrics.height + 1 && metrics.footerBottom <= metrics.height, name);
    assert.equal(metrics.overflow, false, name);
    assert.ok(metrics.fieldsFit && metrics.textareaSpans, name);
    if (metrics.viewport < 800) assert.ok(metrics.columns.every(n => n === 1), name);
    checks.push({ name, viewport: metrics.viewport, columns: metrics.columns });
  };
  const topForms = [
    ['/admin-v2/', '导入工作区'], ['/admin-v2/', 'OAuth'],
    ['/admin-v2/mailboxes', '导入邮箱'], ['/admin-v2/accounts?tab=jobs', '创建任务'],
    ['/admin-v2/accounts?tab=jobs', '运行配置'], ['/admin-v2/catalog?tab=products', '新增商品'],
    ['/admin-v2/catalog?tab=codes', '生成卡密'], ['/admin-v2/catalog?tab=codes', '清理无效卡密'],
    ['/admin-v2/agents?tab=agents', '新增代理'], ['/admin-v2/agents?tab=applications', '自动审核设置'],
    ['/admin-v2/agents?tab=levels', '新增等级'], ['/admin-v2/agents?tab=pricing', '渠道层级设置'],
    ['/admin-v2/agents?tab=recharge', '生成充值卡'], ['/admin-v2/settings?tab=api-keys', '创建密钥'],
    ['/admin-v2/settings?tab=announcements', '新增公告'], ['/admin-v2/settings?tab=mail', '发送测试邮件'],
  ];
  const rowForms = [
    ['/admin-v2/', '编辑'], ['/admin-v2/mailboxes', '编辑'], ['/admin-v2/catalog?tab=products', '编辑'],
    ['/admin-v2/catalog?tab=codes', '编辑'], ['/admin-v2/agents?tab=agents', '编辑'],
    ['/admin-v2/agents?tab=agents', '调整余额', true], ['/admin-v2/agents?tab=agents', '设置等级', true],
    ['/admin-v2/agents?tab=agents', '重置密码', true], ['/admin-v2/agents?tab=levels', '编辑'],
  ];
  try {
    await go('/preview/admin');
    for (const width of [1569, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 912 });
      if (width === 390) {
        await page.getByRole('button', { name: '切换夜间模式', exact: true }).click();
        await page.waitForFunction(() => !document.documentElement.classList.contains('theme-reveal'));
      }
      for (const [url, button] of topForms) {
        await go(url);
        await page.getByRole('button', { name: button, exact: true }).click();
        await inspect(button);
        if (['新增商品', '运行配置', '新增公告'].includes(button)) {
          await page.screenshot({ path: path.join(artifacts, `dialog-${button}-${width}.png`), animations: 'disabled' });
        }
        await close();
      }
      for (const [url, button, more] of rowForms) {
        await go(url);
        const row = page.locator('.el-table__body tbody tr').first();
        if (more) {
          await row.getByRole('button', { name: '更多操作', exact: true }).click();
          await page.getByRole('menuitem', { name: button, exact: true }).click();
        } else await row.getByRole('button', { name: button, exact: true }).click();
        await inspect(url + ': ' + button);
        await close();
      }
      console.log(`PASS ${topForms.length + rowForms.length} admin dialog entries at ${width}px`);
    }
    await page.setViewportSize({ width: 1569, height: 912 });
    await go('/admin-v2/catalog?tab=products');
    await page.getByRole('button', { name: '新增商品', exact: true }).click();
    await inspect('商品双列布局');
    const field = key => modal().locator(`[data-field="${key}"]`);
    const first = await field('name').boundingBox(), second = await field('standard_price_yuan').boundingBox();
    assert.equal(first.y, second.y);
    assert.ok(second.x > first.x + first.width);
    const fixedWidth = (await modal().boundingBox()).width;
    await field('delivery_mode').locator('.el-select').click();
    await page.getByRole('option', { name: 'JSON 账号', exact: true }).click();
    await field('has_warranty').locator('.el-switch').click();
    await field('seat_allocation_mode').locator('.el-select').click();
    await page.getByRole('option', { name: '下单时预留', exact: true }).click();
    for (const key of ['inventory_min', 'inventory_target', 'inventory_max', 'warranty_hours', 'delivery_delay_minutes']) assert.ok(await field(key).count());
    assert.equal((await modal().boundingBox()).width, fixedWidth);
    await inspect('商品条件字段');
    await page.screenshot({ path: path.join(artifacts, 'dialog-product-expanded.png'), animations: 'disabled' });
    await close();
    await go('/admin-v2/accounts?tab=jobs');
    await page.getByRole('button', { name: '运行配置', exact: true }).click();
    for (const label of ['网络代理', 'SMS 接码', '注册配置']) {
      await modal().getByText(label, { exact: true }).click();
      await inspect('运行配置: ' + label);
    }
    await close();
    console.log('PASS Product conditional fields and runtime configuration modes retain a stable dialog width');

    await go('/preview/agent');
    const agentForms = [
      ['/agent-v2/', '采购', true], ['/agent-v2/funds', '充值'],
      ['/agent-v2/support', '提交售后'], ['/agent-v2/network?tab=pricing', '设置售价', true],
    ];
    for (const width of [1569, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 912 });
      for (const [url, button, row] of agentForms) {
        await go(url);
        const scope = row ? page.locator('.el-table__body tbody tr').filter({ has: page.getByRole('button', { name: button, exact: true }) }).first() : page;
        await scope.getByRole('button', { name: button, exact: true }).click();
        await inspect('代理: ' + button);
        await close();
      }
    }
    console.log('PASS Agent procurement, recharge, support and pricing dialogs fit desktop and mobile');
    assert.deepEqual(errors, []);
    assert.deepEqual(writes, []);
    await fs.writeFile(path.join(artifacts, 'dialogs-results.json'), JSON.stringify({ checks, errors, writes }, null, 2));
  } catch (error) {
    await page.screenshot({ path: path.join(artifacts, 'dialogs-failure.png') });
    console.error(error);
    console.error((await page.locator('body').innerText()).slice(-3500));
    process.exitCode = 1;
  } finally { await browser.close(); }
})();
