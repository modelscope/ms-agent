import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { chromium } from 'playwright';

const base = process.env.SHOWCASE_URL || 'http://127.0.0.1:4322/ms-agent/';
const chapters = [
  'overview',
  'design',
  'harness',
  'autonomy',
  'demo',
  'applications',
  'evolution',
  'ecosystem',
  'get-started',
];
let browser;
before(async () => {
  browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || undefined });
});
after(async () => {
  await browser?.close();
});

async function visit(t, path = '', options = {}) {
  const context = await browser.newContext({ viewport: { width: 1920, height: 1080 }, ...options });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  t.after(async () => {
    await context.close();
    assert.deepEqual(errors, [], 'No browser runtime errors');
  });
  await page.goto(new URL(path, base).href);
  await page.waitForFunction(() => document.querySelector('.nav-showcase')?.hidden === false);
  await page.evaluate(() => document.fonts.ready);
  return page;
}
const scene = (page) => page.locator('#main > .is-current').getAttribute('id');
const paused = (page) => page.locator('html').evaluate((el) => el.classList.contains('showcase-paused'));

test('ordinary browsing retains navigation, tab keyboard controls and image enlargement', async (t) => {
  const page = await visit(t);
  assert.equal(await page.locator('html').evaluate((el) => el.classList.contains('is-showcase')), false);
  assert.equal(await page.locator('#main > section:visible').count(), 9);
  assert.equal(await page.locator('#demo-video').evaluate((v) => v.defaultPlaybackRate), 2);
  await page.locator('#role-tab-1').click();
  await page.keyboard.press('ArrowRight');
  assert.equal(await page.locator('#role-tab-2').getAttribute('aria-selected'), 'true');
  assert.equal(await page.locator('#role-panel-2').isVisible(), true);
  await page.locator('[data-enlarge]').click();
  assert.equal(await page.locator('.image-dialog').evaluate((el) => el.open), true);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.image-dialog').evaluate((el) => el.open), false);
  await page.locator('[data-install-target="1"]').click();
  assert.equal(await page.locator('#get-started [role=tab][aria-selected=true]').textContent(), 'TUI');
  assert.match(
    await page.locator('#get-started [role=tabpanel]:visible pre').textContent(),
    /pip install -U ms-agent\nms-agent/,
  );
});

test('installation tabs preserve page geometry, scrolling and keyboard access after resizing', async (t) => {
  for (const language of ['', 'en/']) {
    const page = await visit(t, language, { reducedMotion: 'reduce' });
    const geometry = () =>
      page.evaluate(() => {
        const top = (selector) => document.querySelector(selector).getBoundingClientRect().top;
        return {
          scroll: window.scrollY,
          height: document.documentElement.scrollHeight,
          tabs: top('.install-tabs'),
          copy: top('.get-started-copy'),
          links: top('.install-links'),
          footer: top('footer'),
        };
      });
    for (const viewport of [
      { width: 1440, height: 900 },
      { width: 390, height: 844 },
      { width: 1024, height: 768 },
      { width: 1920, height: 1080 },
    ]) {
      await page.setViewportSize(viewport);
      await page.locator('#install-tab-3').click();
      await page.locator('.install-tabs').evaluate((el) => {
        window.scrollTo({ top: window.scrollY + el.getBoundingClientRect().top - 120, behavior: 'instant' });
      });
      const initial = await geometry();
      for (const index of [0, 1, 2, 3, 0]) {
        await page.locator(`#install-tab-${index}`).click();
        const current = await geometry();
        for (const key of Object.keys(initial))
          assert.ok(
            Math.abs(current[key] - initial[key]) <= 1,
            `${language} ${viewport.width}px tab ${index}: ${key} stays stable`,
          );
        assert.equal(await page.locator('#get-started').getByRole('tabpanel').count(), 1);
        await page.keyboard.press('Tab');
        assert.equal(
          await page.evaluate(() => document.activeElement.closest('[role=tabpanel]')?.id),
          `install-panel-${index}`,
          'Only the selected panel receives keyboard focus',
        );
      }
      await page.locator('#install-tab-0').focus();
      await page.keyboard.press('End');
      assert.equal(await page.locator('#install-tab-3').getAttribute('aria-selected'), 'true');
      assert.deepEqual(await geometry(), initial, 'Keyboard switching also preserves the layout');
    }
  }
});

test('automatic timing varies with content and supports a five-second override', async (t) => {
  const page = await visit(t);
  await page.clock.install();
  await page.locator('.nav-showcase').click();
  assert.equal(await page.locator('#showcase-speed').inputValue(), 'auto');
  await page.clock.runFor(6200);
  assert.equal(await scene(page), 'design');
  await page.clock.runFor(10_000);
  assert.equal(await scene(page), 'design', 'Denser content gets longer than the opening');
  await page.clock.runFor(2000);
  assert.equal(await scene(page), 'harness');
  await page.locator('#showcase-speed').selectOption('5');
  await page.clock.runFor(5200);
  assert.equal(await scene(page), 'autonomy');
});

test('autoplay advances chapters and tabs; pause freezes both; interaction takes priority', async (t) => {
  const page = await visit(t);
  await page.clock.install();
  await page.locator('.nav-showcase').click();
  await page.locator('#showcase-speed').selectOption('12');
  await page.clock.runFor(12_200);
  assert.equal(await scene(page), 'design');
  await page.clock.runFor(2600);
  assert.equal(await page.locator('#role-tab-1').getAttribute('aria-selected'), 'true');
  await page.locator('[data-showcase-toggle]').click();
  assert.equal(await paused(page), true);
  await page.clock.runFor(25_000);
  assert.equal(await scene(page), 'design');
  assert.equal(await page.locator('#role-tab-1').getAttribute('aria-selected'), 'true');
  await page.locator('[data-showcase-toggle]').click();
  await page.locator('#role-tab-3').click();
  assert.equal(await paused(page), true);
  await page.clock.runFor(20_000);
  assert.equal(await scene(page), 'design');
  assert.equal(await page.locator('#role-tab-3').getAttribute('aria-selected'), 'true');
});

test('chapter controls and keyboard navigation wrap without restarting paused playback', async (t) => {
  const page = await visit(t, '?showcase=1');
  await page.locator('[data-showcase-chapter="get-started"]').click();
  await page.locator('[data-showcase-next]').click();
  assert.equal(await scene(page), 'overview');
  await page.keyboard.press('ArrowLeft');
  assert.equal(await scene(page), 'get-started');
  assert.equal(await paused(page), true);
  await page.locator('[data-showcase-toggle]').focus();
  await page.keyboard.press('Space');
  assert.equal(await paused(page), false);
  await page.keyboard.press('Space');
  assert.equal(await paused(page), true);
});

test('exit restores reading position, focus and all nine sections', async (t) => {
  const page = await visit(t);
  await page.evaluate(() => scrollTo({ top: 1200, behavior: 'instant' }));
  const before = await page.evaluate(() => scrollY);
  // Click the visible sticky button without Playwright scrolling its ancestor into view.
  const button = await page.locator('.nav-showcase').boundingBox();
  await page.mouse.click(button.x + button.width / 2, button.y + button.height / 2);
  await page.locator('[data-showcase-chapter="ecosystem"]').click();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#showcase-controls').isVisible(), false);
  assert.equal(await page.locator('#main > section:visible').count(), 9);
  assert.equal(await page.locator('#main > section[inert]').count(), 0);
  assert.equal(await page.evaluate(() => scrollY), before);
  assert.equal(await page.locator('.nav-showcase').evaluate((el) => el === document.activeElement), true);
  assert.equal(new URL(page.url()).searchParams.has('showcase'), false);
});

test('reduced motion starts paused and still permits explicit playback and navigation', async (t) => {
  const page = await visit(t, '?showcase=1', { reducedMotion: 'reduce' });
  assert.equal(await paused(page), true);
  await page.clock.install();
  await page.clock.runFor(25_000);
  assert.equal(await scene(page), 'overview');
  await page.locator('[data-showcase-next]').click();
  assert.equal(await scene(page), 'design');
  await page.locator('[data-showcase-toggle]').click();
  await page.clock.runFor(12_200);
  assert.equal(await scene(page), 'harness');
});

test('demo plays muted, pauses with the tour, and stops when leaving its chapter', async (t) => {
  const page = await visit(t, '?showcase=1');
  await page.locator('[data-showcase-chapter="demo"]').click();
  await page.locator('[data-showcase-toggle]').click();
  await page.waitForFunction(() => {
    const v = document.querySelector('#demo-video');
    return !v.hidden && !v.paused && v.readyState >= 2;
  });
  assert.equal(await page.locator('#demo-video').evaluate((v) => v.muted), true);
  assert.equal(await page.locator('#demo-video').evaluate((v) => v.playbackRate), 2);
  await page.locator('[data-showcase-toggle]').click();
  assert.equal(await page.locator('#demo-video').evaluate((v) => v.paused), true);
  await page.locator('[data-showcase-next]').click();
  assert.equal(await page.locator('#demo-video').evaluate((v) => v.paused && v.hidden), true);
  assert.equal(await scene(page), 'applications');
});

test('a failed demo request falls back to its screenshot without stopping the tour', async (t) => {
  const page = await visit(t, '?showcase=1');
  await page.route('**/webui-demo.mp4', (route) => route.abort());
  await page.locator('[data-showcase-chapter="demo"]').click();
  await page.locator('[data-showcase-toggle]').click();
  await page.waitForFunction(() => document.querySelector('[data-showcase-notice]').textContent.length > 0);
  assert.equal(await page.locator('[data-enlarge]').isVisible(), true);
  assert.equal(await paused(page), false);
  await page.unroute('**/webui-demo.mp4');
  await page.locator('[data-play]').click();
  await page.waitForFunction(() => {
    const video = document.querySelector('#demo-video');
    return !video.hidden && !video.paused && video.readyState >= 2;
  });
  assert.equal(await paused(page), true, 'Manual playback owns the presentation after retry');
});

test('the five-second setting waits for the complete 2× video without an extra delay', async (t) => {
  const page = await visit(t, '?showcase=1');
  await page.locator('#showcase-speed').selectOption('5');
  await page.locator('[data-showcase-chapter="demo"]').click();
  await page.evaluate(() => {
    document.querySelector('#demo-video').addEventListener(
      'ended',
      () => {
        document.documentElement.dataset.videoCompleted = 'true';
      },
      { once: true },
    );
  });
  await page.locator('[data-showcase-toggle]').click();
  await page.waitForFunction(() => document.querySelector('#demo-video').currentTime > 12);
  assert.equal(await scene(page), 'demo', 'The fixed interval never cuts off the video');
  assert.equal(await page.locator('#demo-video').evaluate((v) => v.playbackRate), 2);
  await page.waitForFunction(() => document.documentElement.dataset.videoCompleted === 'true', null, {
    timeout: 30_000,
  });
  await page.waitForFunction(
    () => document.querySelector('#applications').classList.contains('is-current'),
    null,
    { timeout: 3000 },
  );
  assert.equal(await page.locator('html').getAttribute('data-video-completed'), 'true');
});

test('fullscreen control enters and exits without losing the current chapter', async (t) => {
  const page = await visit(t, '?showcase=1');
  await page.locator('[data-showcase-chapter="harness"]').click();
  await page.locator('[data-showcase-fullscreen]').click();
  await page.waitForFunction(() => document.fullscreenElement === document.documentElement);
  assert.equal(await scene(page), 'harness');
  await page.locator('[data-showcase-fullscreen]').click();
  await page.waitForFunction(() => !document.fullscreenElement);
  assert.equal(await scene(page), 'harness');
});

test('narrow screens keep branding, navigation and presentation controls separate', async (t) => {
  for (const language of ['', 'en/']) {
    const page = await visit(t, language, {
      viewport: { width: 320, height: 740 },
      reducedMotion: 'reduce',
    });
    assert.equal(
      await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
      true,
      'The ordinary page has no horizontal overflow',
    );
    const fits = (bar, actions) =>
      page.evaluate(
        ({ bar, actions }) => {
          const label = document.querySelector(`${bar} .brand span`).getBoundingClientRect();
          const controls = document.querySelector(actions).getBoundingClientRect();
          return label.right + 4 <= controls.left && controls.right <= innerWidth;
        },
        { bar, actions },
      );
    const diagramFits = () =>
      page.locator('.agent-diagram').evaluate((el) => {
        const nodes = [...el.querySelectorAll('.part-node, .core-node')];
        const outcomes = el.querySelector('.diagram-outcomes').getBoundingClientRect();
        return (
          nodes.every((node) => node.scrollWidth <= node.clientWidth + 1) &&
          Math.max(...nodes.map((node) => node.getBoundingClientRect().bottom)) + 4 <= outcomes.top
        );
      });
    assert.equal(await fits('.site-header', '.nav-actions'), true);
    assert.equal(await diagramFits(), true, 'Diagram labels and outcomes do not overlap');
    await page.locator('.menu-toggle').click();
    assert.equal(await page.locator('.menu-toggle').getAttribute('aria-expanded'), 'true');
    assert.equal(await page.locator('#main-nav').isVisible(), true);
    await page.locator('.menu-toggle').click();
    await page.locator('.nav-showcase').click();
    await page.locator('#showcase-speed').selectOption('12');
    assert.equal(await fits('.showcase-topbar', '.showcase-top-actions'), true);
    assert.equal(await diagramFits(), true, 'The presentation diagram keeps every label readable');
  }
});

test('all chapters fit both desktop languages and retain readable mobile scrolling', async (t) => {
  for (const language of ['', 'en/']) {
    for (const viewport of [
      { width: 1920, height: 1080 },
      { width: 1366, height: 768 },
      { width: 1024, height: 768 },
      { width: 390, height: 844 },
      { width: 320, height: 740 },
    ]) {
      const page = await visit(t, `${language}?showcase=1`, { viewport, reducedMotion: 'reduce' });
      for (const id of chapters) {
        await page.locator(`[data-showcase-chapter="${id}"]`).click();
        await page.locator(`#${id}`).evaluate((el) => el.getAnimations().forEach((a) => a.finish()));
        const bounds = await page.locator(`#${id} > .container`).evaluate((el) => {
          const r = el.getBoundingClientRect();
          const m = document.querySelector('#main').getBoundingClientRect();
          return {
            left: r.left,
            right: r.right,
            top: r.top,
            bottom: r.bottom,
            stageTop: m.top,
            stageBottom: m.bottom,
            overflow: el.scrollWidth - el.clientWidth,
          };
        });
        assert.ok(
          bounds.left >= -1 && bounds.right <= viewport.width + 1,
          `${language}${id}: horizontal bounds`,
        );
        assert.ok(bounds.overflow <= 1, `${language}${id}: no horizontal content overflow`);
        if (id === 'harness')
          assert.equal(
            await page.locator('#harness .step-detail:not([hidden]) pre').isVisible(),
            true,
            `${language}${id}: execution code remains visible at ${viewport.width}px`,
          );
        if (viewport.width > 760)
          assert.ok(
            bounds.top >= bounds.stageTop - 1 && bounds.bottom <= bounds.stageBottom + 1,
            `${language}${id}: vertical bounds`,
          );
      }
      await page.close();
    }
  }
});
