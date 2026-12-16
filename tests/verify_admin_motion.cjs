/* Run against tests/preview_admin_motion.py, never live data.
 * Dependencies: playwright, sharp. Set NODE_PATH to the installed modules.
 */
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');
const sharp = require('sharp');

const base = process.env.MOTION_TEST_URL || 'http://127.0.0.1:8013';
const output = process.env.MOTION_TEST_OUTPUT || path.resolve('../../outputs');
assert.ok(['127.0.0.1', 'localhost'].includes(new URL(base).hostname), 'Use an isolated local fixture');

(async () => {
    const browser = await chromium.launch({ headless: true, channel: 'msedge' });
    const page = await browser.newPage({ viewport: { width: 1569, height: 912 } });
    const errors = [];
    const frames = [];
    let logRequests = 0;
    let tableRequests = 0;
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', request => {
        if (request.url().includes('/logs/live')) logRequests += 1;
        if (request.url().includes('/jobs/table')) tableRequests += 1;
    });
    await page.addInitScript(() => {
        sessionStorage.motionLoads = Number(sessionStorage.motionLoads || 0) + 1;
    });
    const section = async value => page.waitForFunction(
        value => document.querySelector('[data-json-center]')?.dataset.jsonCenter === value &&
            !document.querySelector('.is-fast-navigating'), value);
    const clickTab = async (name, value) => {
        await page.getByRole('link', { name, exact: true }).click();
        await section(value);
    };
    const cdp = await page.context().newCDPSession(page);
    cdp.on('Page.screencastFrame', ({ data, sessionId }) => {
        frames.push(Buffer.from(data, 'base64'));
        cdp.send('Page.screencastFrameAck', { sessionId }).catch(() => {});
    });
    try {
        await page.goto(`${base}/preview/login`);
        await section('jobs');
        assert.equal(await page.locator('[data-json-job-row="4"] .json-row-link').innerText(), 'preview-1@example.test');
        assert.ok(await page.evaluate(() => !!window.AdminMotion && !!window.lucide));
        assert.equal(await page.locator('script[src*="unpkg.com/lucide"]').count(), 0);
        const loads = await page.evaluate(() => sessionStorage.motionLoads);
        await page.evaluate(() => {
            window.motionRoot = document.querySelector('[data-fast-nav-root]');
            window.motionSidebar = document.querySelector('#adminSidebar');
            window.motionRow = document.querySelector('[data-json-job-row]');
            window.motionChanges = 0;
            new MutationObserver(() => window.motionChanges++).observe(
                document.querySelector('[data-json-job-table]'), { childList: true, subtree: true });
        });
        await page.waitForTimeout(10600);
        assert.ok(tableRequests >= 2, 'Polling still runs');
        assert.equal(logRequests, 0, 'Closed drawer must not request logs');
        assert.equal(await page.evaluate(() => window.motionChanges), 0, 'Unchanged polling must not repaint any table node');
        await cdp.send('Page.startScreencast', { format: 'png', maxWidth: 785, maxHeight: 456, everyNthFrame: 1 });
        await clickTab('账号库存', 'assets');
        assert.equal(await page.locator('.json-asset-table tbody strong').first().innerText(), 'inventory@example.test');
        await clickTab('运行记录', 'history');
        assert.equal(await page.locator('.json-row-link').first().innerText(), 'completed@example.test');
        await clickTab('注册任务', 'jobs');
        await page.getByRole('link', { name: '邮箱池', exact: true }).click();
        await section('mailbox_pool');
        await page.goBack();
        await section('jobs');
        await page.goForward();
        await section('mailbox_pool');
        assert.equal(await page.evaluate(() => sessionStorage.motionLoads), loads);
        assert.ok(await page.evaluate(() => window.motionRoot === document.querySelector('[data-fast-nav-root]') &&
            window.motionSidebar === document.querySelector('#adminSidebar')));
        await page.getByRole('button', { name: '导入邮箱', exact: true }).click();
        await page.locator('#mailboxContent').fill('draft@example.test----https://mail.example.test/draft');
        await page.locator('#mailboxImportForm button[aria-label="关闭"]').click();
        await page.getByRole('button', { name: '导入邮箱', exact: true }).first().click();
        assert.match(await page.locator('#mailboxContent').inputValue(), /draft@example.test/);
        await page.locator('#mailboxImportForm button[aria-label="关闭"]').click();
        await page.getByRole('link', { name: '账号中心', exact: true }).click();
        await section('jobs');

        await page.route('**/admin/json-assets?section=assets', async route => {
            await new Promise(resolve => setTimeout(resolve, 650));
            await route.continue();
        });
        await page.evaluate(() => document.querySelector('.json-tab[href$="assets"]').click());
        await page.waitForTimeout(180);
        assert.equal(await page.locator('html.admin-navigation-pending').count(), 1);
        assert.ok(await page.locator('[data-json-job-table]').isVisible(), 'Keep outgoing data visible while loading');
        await page.evaluate(() => document.querySelector('.json-tab[href$="history"]').click());
        await section('history');
        await page.waitForTimeout(800);
        await section('history');
        assert.equal(await page.locator('html.admin-navigation-pending').count(), 0);
        assert.equal(await page.evaluate(() => sessionStorage.motionLoads), loads);
        await page.unroute('**/admin/json-assets?section=assets');

        await page.route('**/admin/json-assets?section=assets', route => route.fulfill({ status: 503, body: 'Unavailable' }));
        await page.evaluate(() => document.querySelector('.json-tab[href$="assets"]').click());
        await page.waitForFunction(() => document.querySelector('.agent-toast.error'));
        await section('history');
        assert.equal(await page.evaluate(() => sessionStorage.motionLoads), loads, 'Failed navigation must retain the current document');
        await page.unroute('**/admin/json-assets?section=assets');

        // Legacy pages keep their native scripts and full-document transitions.
        for (const [name, pathname] of [['兑换码', '/admin/codes'], ['使用记录', '/admin/records'],
            ['商品管理', '/admin/card-products'], ['会员运营', '/admin/agents'], ['系统中心', '/admin/settings'],
            ['账号中心', '/admin/json-assets']]) {
            await page.locator('.sidebar-menu').getByRole('link', { name, exact: true }).click();
            await page.waitForURL(url => url.pathname.replace(/\/$/, '') === pathname);
            await page.waitForLoadState('domcontentloaded');
            await page.waitForTimeout(300);
            assert.ok(await page.locator('.sidebar-menu').isVisible());
            assert.ok(await page.locator('.main-content').isVisible());
        }
        await section('jobs');
        await cdp.send('Page.stopScreencast');
        await page.screenshot({ path: path.join(output, 'motion-desktop.png'), fullPage: true });
        const button = page.locator('[data-admin-open-form="#jsonCreateJobs"]').first();
        await button.hover();
        const box = await button.boundingBox();
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.down();
        await page.waitForTimeout(110);
        assert.notEqual(await button.evaluate(node => getComputedStyle(node).transform), 'none');
        await page.mouse.up();
        await page.locator('#jsonCreateJobs button[aria-label="关闭"]').click();

        await page.locator('[data-json-select-job="4"]').first().click();
        await page.locator('#jsonTaskDrawer[open]').waitFor();
        await page.waitForTimeout(250);
        await page.locator('[data-json-live-status][data-state="connected"]').waitFor();
        assert.equal(await page.locator('[data-json-terminal-task]').innerText(), 'preview-1@example.test');
        assert.match(await page.locator('[data-json-live-log]').innerText(), /preview-1@example\.test/);
        await page.screenshot({ path: path.join(output, 'motion-drawer.png'), fullPage: true });
        await page.keyboard.press('Escape');
        await page.locator('#jsonTaskDrawer').waitFor({ state: 'hidden' });
        assert.equal(await page.evaluate(() => document.activeElement.dataset.jsonSelectJob), '4');
        const closedLogs = logRequests;
        await page.waitForTimeout(5300);
        assert.equal(logRequests, closedLogs);

        await page.setViewportSize({ width: 390, height: 844 });
        await clickTab('账号库存', 'assets');
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
        await page.getByRole('button', { name: '查看来源任务', exact: true }).click();
        await page.waitForTimeout(260);
        const rect = await page.locator('#jsonTaskDrawer').boundingBox();
        assert.ok(rect.x >= -1 && rect.width <= 391);
        await page.screenshot({ path: path.join(output, 'motion-mobile.png'), fullPage: true });
        await page.keyboard.press('Escape');
        await page.locator('#jsonTaskDrawer').waitFor({ state: 'hidden' });
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await clickTab('注册任务', 'jobs');
        assert.equal(await page.evaluate(() => document.querySelector('.main-content').getAnimations().length), 0);
        await page.locator('[data-json-select-job="4"]').first().click();
        await page.waitForTimeout(40);
        assert.equal(await page.locator('#jsonTaskDrawer').evaluate(node => getComputedStyle(node).transitionDuration.split(',')[0].trim()), '1e-05s');
        await page.keyboard.press('Escape');
        assert.equal(errors.length, 0, errors.join('\n'));

        let worstDarkFraction = 0;
        for (const frame of frames) {
            const { data, info } = await sharp(frame).removeAlpha().raw().toBuffer({ resolveWithObject: true });
            let dark = 0;
            for (let n = 0; n < data.length; n += info.channels) {
                if (data[n] < 48 && data[n + 1] < 48 && data[n + 2] < 48) dark++;
            }
            worstDarkFraction = Math.max(worstDarkFraction, dark / (info.width * info.height));
        }
        assert.ok(frames.length >= 8, 'Capture actual transition frames');
        assert.ok(worstDarkFraction < .2, `Unexpected black transition frame: ${worstDarkFraction}`);
        console.log(JSON.stringify({ passed: true, frames: frames.length, worstDarkFraction, tableRequests,
            checks: ['unchanged DOM', 'partial navigation', 'history', 'rapid clicks', 'failed navigation',
                'global document transitions', 'press feedback', 'drawer focus', 'mobile', 'reduced motion', 'nonblack frames'] }));
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
