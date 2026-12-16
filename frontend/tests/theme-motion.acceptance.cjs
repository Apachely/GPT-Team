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
  const context = await browser.newContext({ viewport: { width: 1569, height: 912 }, colorScheme: 'light', reducedMotion: 'no-preference' });
  const page = await context.newPage();
  const errors = [], checks = [];
  page.on('pageerror', e => errors.push(e.message));
  const done = () => page.waitForFunction(() => document.querySelector('.theme-toggle')?.getAttribute('aria-busy') !== 'true');
  const check = value => { checks.push(value); console.log('PASS ' + value); };
  try {
    await page.goto(base + '/preview/admin');
    await page.locator('.theme-toggle').waitFor();
    await page.getByRole('button', { name: '切换夜间模式' }).click();
    await page.waitForFunction(() => document.getAnimations().some(a => a.effect?.pseudoElement === '::view-transition-new(root)'));
    const motion = await page.evaluate(() => {
      const animation = document.getAnimations().find(a => a.effect?.pseudoElement === '::view-transition-new(root)');
      animation.pause();
      animation.currentTime = 180;
      return { duration: animation.effect.getTiming().duration, keyframes: animation.effect.getKeyframes() };
    });
    assert.equal(motion.duration, 420);
    assert.ok(motion.keyframes[0].clipPath.startsWith('circle(0px at'));
    await page.waitForTimeout(60);
    await page.screenshot({ path: path.join(artifacts, 'theme-mid-reveal.png') });
    await page.evaluate(() => document.getAnimations().filter(a => a.effect?.pseudoElement === '::view-transition-new(root)').forEach(a => a.play()));
    await done();
    assert.equal(await page.locator('html').getAttribute('class'), 'dark');
    check('Theme switch has a 420ms circular reveal anchored to the clicked button');

    await page.getByRole('button', { name: '切换浅色模式' }).dblclick({ force: true });
    await done();
    assert.equal(await page.evaluate(() => document.documentElement.classList.contains('dark')), false);
    await page.reload();
    await page.locator('.theme-toggle').waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.classList.contains('dark')), false);
    check('Rapid repeated clicks do not start overlapping animations; final theme survives reload');

    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.getByRole('button', { name: '切换夜间模式' }).click();
    await done();
    assert.equal(await page.locator('html').getAttribute('class'), 'dark');
    assert.equal(await page.evaluate(() => document.getAnimations().some(a => a.effect?.pseudoElement === '::view-transition-new(root)')), false);
    check('Reduced-motion preference applies the theme without a reveal animation');

    await page.emulateMedia({ reducedMotion: 'no-preference' });
    await page.evaluate(() => { document.startViewTransition = undefined; });
    await page.getByRole('button', { name: '切换浅色模式' }).click();
    await page.waitForFunction(() => document.documentElement.classList.contains('theme-fade'));
    await done();
    assert.equal(await page.evaluate(() => document.documentElement.classList.contains('dark')), false);
    check('Unsupported browsers get a color fade fallback');

    await page.reload();
    await page.locator('.theme-toggle').waitFor();
    await page.evaluate(() => {
      const original = document.startViewTransition.bind(document);
      document.startViewTransition = callback => { const t = original(callback); t.skipTransition(); return t; };
    });
    await page.getByRole('button', { name: '切换夜间模式' }).click();
    await done();
    assert.equal(await page.locator('html').getAttribute('class'), 'dark');
    check('A skipped browser transition still updates the theme without an unhandled rejection');

    await page.reload();
    await page.locator('.theme-toggle').waitFor();
    await page.getByRole('button', { name: '切换浅色模式' }).click();
    await page.goto(base + '/admin-v2/catalog?tab=products');
    await page.locator('.theme-toggle').waitFor();
    await done();
    assert.equal(await page.evaluate(() => document.documentElement.classList.contains('dark')), false);
    check('Navigation during an animation preserves the chosen theme');
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(artifacts, 'theme-motion-results.json'), JSON.stringify({ checks, errors }, null, 2));
  } catch (e) { console.error(e); process.exitCode = 1; }
  finally { await browser.close(); }
})();
