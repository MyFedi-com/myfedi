// The modern UI by keyboard: the focus order of the chrome (skip link, brand, mode switch, scheme button and site menu,
// rail) and its focus rings, live timelines, the language search box, and menus that stay inside the window.
import { readFileSync } from 'node:fs';
import { test, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { ADMIN_SESSION, visit } from './pages.mjs';

test('chrome focus order and focus rings', async ({ page, context }) => {
  await visit(page, context, { path: '/ui/styleguide' });
  const order = [];
  for (let i = 0; i < 12; i += 1) {
    await page.keyboard.press('Tab');
    const focused = await page.evaluate(() => {
      const el = document.activeElement;
      const style = getComputedStyle(el);
      const region = el.closest('.m-skip, .m-header, .m-modes, .m-rail, main') ;
      return {
        region: region ? (region.classList.contains('m-skip') ? 'skip' : region.classList.contains('m-modes') ? 'modes'
          : region.classList.contains('m-rail') ? 'rail' : region.tagName === 'MAIN' ? 'main' : 'header') : 'other',
        ring: style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) >= 2,
      };
    });
    order.push(focused);
  }
  expect(order[0].region).toBe('skip');
  const regions = order.map((f) => f.region).filter((r, i, all) => i === 0 || r !== all[i - 1]);
  expect(regions.slice(0, 5)).toEqual(['skip', 'header', 'modes', 'header', 'rail']);
  expect(order.every((f) => f.ring), JSON.stringify(order)).toBe(true);
});

test('the skip link moves focus to the main content', async ({ page, context }) => {
  await visit(page, context, { path: '/ui/styleguide' });
  await page.keyboard.press('Tab');
  await page.keyboard.press('Enter');
  await expect(page.locator('#m-main')).toBeFocused();
});

// WCAG 2.4.11 on a phone: the sticky tab bar never hides what has focus (scroll-padding-bottom scrolls it clear).
test('focus is never hidden under the phone tab bar', async ({ page, context }) => {
  test.skip(!test.info().project.name.startsWith('phone'), 'the tab bar is a phone layout');
  await visit(page, context, { path: '/post/1' });
  for (let i = 0; i < 40; i += 1) {
    await page.keyboard.press('Tab');
    const hidden = await page.evaluate(() => {
      const el = document.activeElement;
      const rail = document.querySelector('.m-rail');
      // past the page's last link focus leaves the document (the body is active): nothing is focused to hide
      if (!el || el === document.body || !rail || rail.contains(el)) return false;
      const a = el.getBoundingClientRect();
      const b = rail.getBoundingClientRect();
      return a.bottom > b.top + 1 && a.top < b.bottom && a.height > 0;
    });
    expect(hidden, `tab stop ${i} is under the tab bar`).toBe(false);
  }
});

// Live is reached and turned on and off by keyboard alone, and its state announced.
test('a timeline goes live and back by keyboard', async ({ page, context }) => {
  await visit(page, context, { path: '/timeline/local', signedIn: true });
  const live = page.locator('#live_link');
  await expect(live).toHaveAccessibleName(/^Live/);
  for (let i = 0; i < 60 && !(await live.evaluate((el) => el === document.activeElement)); i += 1) {
    await page.keyboard.press('Tab');
  }
  await expect(live).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/\/timeline\/local\?live=1$/);
  await expect(page.locator('#live_status')).toHaveText('Live');
  await expect(page.locator('#live_status')).toHaveAttribute('role', 'status');
  const stop = page.locator('#live_stop');
  for (let i = 0; i < 60 && !(await stop.evaluate((el) => el === document.activeElement)); i += 1) {
    await page.keyboard.press('Tab');
  }
  await expect(stop).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/\/timeline\/local$/);
  await expect(page.locator('#live_link')).toBeVisible();
});

// Every Live view's held posts: the count is said through a polite status region, not by the pill, and the pill inserts
// the posts by keyboard (Enter). The fragment route is answered here, and the page's clock is ours.
const HELD = [
  { name: 'timeline', path: '/timeline/local?live=1', route: '**/community/microblogs/live/posts**', item: 'li',
    id: 'entry-post-999999', cls: 'm-timeline-entry' },
  { name: 'microblogs community', path: '/c/microblogs?sort=live', route: '**/community/microblogs/live/posts**',
    item: 'li', id: 'entry-post-999999', cls: 'm-timeline-entry' },
  { name: 'home', path: '/home/live/subscribed', route: '**/home/live_posts/subscribed**', item: 'article',
    id: 'post_999999', cls: 'm-post' },
  { name: 'classic community', path: '/c/microblogs?sort=live', classic: true,
    route: '**/community/microblogs/live/posts**', item: 'div', id: 'post_999999', cls: 'post_teaser' },
];
for (const view of HELD) {
  test(`live: held posts are announced and inserted by keyboard (${view.name})`, async ({ page, context }) => {
    await page.clock.install();
    let calls = 0;
    await page.route(view.route, async (route) => {
      calls += 1;
      if (calls === 1) {
        await route.fulfill({ status: 204, body: '' });
        return;
      }
      await route.fulfill({ status: 200, contentType: 'text/html', headers: { 'X-Live-Cursor': '999999' },
        body: `<${view.item} class="${view.cls}" id="${view.id}"><p>A fresh post</p>`
          + '<button type="button" class="m-note-translate" hx-post="/nowhere" hx-trigger="never">Translate</button>'
          + `</${view.item}>` });
    });
    await visit(page, context, { path: view.path, signedIn: true, classic: view.classic });
    // Scrolled down past the top threshold, however short the page: a reader further down gets the pill, not a jump.
    // A spacer gives the room, and the scroll is instant (classic's Bootstrap scrolls smoothly unless motion is
    // reduced). The page's own layout may still be settling (its timers are this test's clock), so the scroll is
    // repeated until it holds.
    await expect.poll(() => page.evaluate(() => {
      if (!document.getElementById('ui-check-spacer')) {
        const spacer = document.createElement('div');
        spacer.id = 'ui-check-spacer';
        spacer.style.height = '2000px';
        document.body.append(spacer);
      }
      window.scrollTo({ top: 300, behavior: 'instant' });
      return window.scrollY;
    })).toBeGreaterThan(100);
    await page.clock.fastForward(16000);
    const pill = page.locator('#live_pill');
    const said = page.locator('#live_announce');
    await expect(pill).toBeVisible();
    await expect(pill).toHaveText('New posts: 1');
    await expect(said).toHaveText('New posts: 1');
    await expect(said).toHaveAttribute('role', 'status');
    await expect(pill).not.toHaveAttribute('aria-live', /.*/);
    if (!view.classic && test.info().project.name.startsWith('desktop')) {   // WCAG 2.2 AA with the pill showing
      const results = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
      expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
    }
    // The pill sits in the live bar at the top of the tab order: tabbing up to it scrolls to the top, which inserts
    // the posts by itself. Here the pill takes the focus where it floats (it is fixed, so nothing scrolls), and Enter
    // works it.
    await pill.focus();
    await expect(pill).toBeFocused();
    expect(await page.evaluate(() => window.scrollY)).toBeGreaterThan(100);
    await page.keyboard.press('Enter');
    await expect(page.locator(`#${view.id}`)).toBeVisible();
    // an arrival's htmx (Translate on a note, votes, menus) is wired up, as the page's own entries are
    const wired = await page.locator(`#${view.id} .m-note-translate`).evaluate((el) => Boolean(el['htmx-internal-data']));
    expect(wired).toBe(true);
    await expect(pill).toBeHidden();
    await expect(said).toHaveText('');
  });
}

// Another server's rules open in place in a merged page's sidebar. Nothing answers for that server here, so what opens
// is our own copy, and says so.
for (const view of [{ name: 'modern' }, { name: 'classic', classic: true }]) {
  test(`a merged page opens a server's rules by keyboard (${view.name})`, async ({ page, context }) => {
    await visit(page, context, { path: '/c/turning', classic: view.classic });
    const rules = page.locator('#merged_rules');
    await expect(rules).toContainText('Say which wood.');
    await rules.locator('summary').focus();
    await page.keyboard.press('Enter');
    await expect(rules).toContainText('No unmarked advertising.');
    await expect(rules).toContainText('This is our last copy, from ');
    await expect(rules.locator('h1')).toHaveCount(0);
    await expect(page).toHaveURL(/\/c\/turning$/);
    const wide = await rules.evaluate((el) => el.scrollWidth > el.clientWidth);
    expect(wide, 'nothing in the rules is cut off').toBe(false);
  });

  test(`without scripts a server's rules are a page (${view.name})`, async ({ browser }) => {
    const context = await browser.newContext({ ...test.info().project.use, javaScriptEnabled: false });
    const page = await context.newPage();
    if (view.classic) await context.addCookies([{ name: 'ui', value: 'classic', url: test.info().project.use.baseURL }]);
    await page.goto('/c/turning');
    await page.locator('#merged_rules summary').click();
    await page.locator('#merged_rules details a').click();
    await expect(page).toHaveURL(/\/community\/turning@lathe\.example\/rules$/);
    await expect(page.locator('main, .m-page').first()).toContainText('No unmarked advertising.');
    await context.close();
  });
}

// The content languages' search box (checklist_search.js) in a real browser, modern and classic. The seed has no
// languages, so the check gives the list three, as WTForms draws them, and runs the script again over it.
for (const view of [{ name: 'modern' }, { name: 'classic', classic: true }]) {
  test(`settings: languages are found, ticked and unticked by keyboard (${view.name})`, async ({ page, context }) => {
    await visit(page, context, { path: '/user/settings', signedIn: true, classic: view.classic });
    await page.evaluate(async () => {
      const list = document.getElementById('read_languages');
      list.innerHTML = ['Danish', 'English', 'Español'].map((name, i) => `<li><input id="read_languages-${i}"`
        + ` name="read_languages" type="checkbox" value="${i + 1}"> <label for="read_languages-${i}">${name}</label></li>`).join('');
      await import('/static/js/checklist_search.js');
    });
    const list = page.locator('#read_languages');
    const box = page.locator('#read_languages-search');
    await expect(list).toBeHidden();
    await expect(page.locator('label[for="read_languages-search"]')).toHaveCount(1);
    await box.focus();
    await page.keyboard.type('espan');
    await expect(list).toBeVisible();
    await expect(page.locator('#read_languages li:visible')).toHaveText(['Español']);
    await expect(page.locator('#read_languages-status')).toHaveText('1 language matches.');
    await page.keyboard.press('Enter');   // ticks it, and the form is not sent
    await expect(page).toHaveURL(/\/user\/settings$/);
    await expect(page.locator('#read_languages-2')).toBeChecked();
    await expect(box).toHaveValue('');
    await expect(list).toBeHidden();
    const chip = page.getByRole('button', { name: 'Remove Español' });
    await expect(chip).toBeVisible();
    await expect(page.locator('#read_languages-status')).toHaveText('Español added.');
    await page.keyboard.type('d');
    await page.keyboard.press('ArrowDown');
    await expect(page.locator('#read_languages-0')).toBeFocused();
    await page.keyboard.press('Space');
    await expect(page.getByRole('button', { name: 'Remove Danish' })).toBeVisible();
    if (!view.classic && test.info().project.name.startsWith('desktop')) {   // WCAG 2.2 AA with the box in use
      const results = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
      expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
    }
    await chip.click();
    await expect(page.locator('#read_languages-2')).not.toBeChecked();
    await expect(page.getByRole('button', { name: 'Remove Danish' })).toBeFocused();
    await page.getByRole('button', { name: 'Show all languages' }).click();
    await expect(page.locator('#read_languages li:visible')).toHaveCount(3);
  });
}

// Where the More actions button sits near the card's start or the window is narrow, the panel lines up with the
// button's end and would run off the left edge without menu_fit.js.
for (const path of ['/u/ana', '/', '/post/1']) {
  test(`menus: every More actions panel opens inside the window (${path})`, async ({ page, context }) => {
    await visit(page, context, { path, signedIn: true });
    const menus = page.locator('details.m-menu:has(> .m-menu-panel[hx-get])');
    const count = await menus.count();
    expect(count).toBeGreaterThan(0);
    for (let i = 0; i < count; i += 1) {
      const menu = menus.nth(i);
      if (!(await menu.isVisible())) continue;
      await menu.locator('summary').focus();
      await page.keyboard.press('Enter');
      await expect(menu).toHaveAttribute('open', '');
      const panel = menu.locator('.m-menu-panel');
      await expect(panel.locator('.m-menu-list').first()).toBeVisible();   // the actions have loaded
      // fitted on the next frame after the menu opens, and again once its actions have settled in
      await expect.poll(() => panel.evaluate((el) => {
        const r = el.getBoundingClientRect();
        return r.left >= 0 && r.right <= document.documentElement.clientWidth
          || JSON.stringify({ left: r.left, right: r.right, width: document.documentElement.clientWidth });
      }), { timeout: 2000, message: `menu ${i} of ${count}` }).toBe(true);
      await menu.evaluate((el) => { el.open = false; });
    }
  });
}

// The web fonts are wider than the fonts that stand in for them, so a table that fits at first can overflow once they
// arrive. Held back here until the page has measured its tables.
test('a table that a late font widens can still be scrolled by keyboard', async ({ page, context }) => {
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  await page.route('**/static/fonts/**', async (route) => { await held; await route.continue(); });
  await context.addCookies(JSON.parse(readFileSync(ADMIN_SESSION, 'utf8')).cookies);
  await page.goto('/admin/payments/ledger', { waitUntil: 'domcontentloaded' });
  const region = page.locator('.m-table-scroll');
  await region.evaluate((el) => {
    el.firstElementChild.style.width = 'max-content';
    el.style.width = `${Math.ceil(el.firstElementChild.getBoundingClientRect().width)}px`;
    el.style.maxWidth = 'none';
    window.dispatchEvent(new Event('resize'));
  });
  await expect(region, 'it fits, so it is no tab stop').not.toHaveAttribute('tabindex');
  release();
  await page.evaluate(() => document.fonts.ready);
  expect(await region.evaluate((el) => el.scrollWidth > el.clientWidth), 'the web font made it overflow').toBe(true);
  await expect(region).toHaveAttribute('tabindex', '0');
});
