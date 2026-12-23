// What fits where: text a screenshot would only show cut off, and would go on showing once it was recorded that way.
import { test, expect } from '@playwright/test';
import { ADMIN, MODERN, SIGNED_IN, visit } from './pages.mjs';

// A longer count, and a language whose word for Notifications is longer than the rail is wide for.
for (const [name, count, label] of [['as seeded', null, null], ['a long count', '123', null],
                                    ['a long label', '12', 'Benachrichtigungen']]) {
  test(`the unread badge is never cut off: ${name}`, async ({ page, context }) => {
    await visit(page, context, { path: '/notifications', signedIn: true });
    const link = page.locator('.m-nav-alerts');
    await expect(link).toHaveAccessibleName(/^Notifications\s*, 1 unread$/);
    const boxes = await link.evaluate((el, [number, words]) => {
      const badge = el.querySelector('.m-badge');
      if (number) badge.querySelector('[aria-hidden]').textContent = number;
      if (words) el.querySelector(':scope > span:not(.m-badge)').textContent = words;
      const text = el.querySelector(':scope > span:not(.m-badge)');
      const edges = (node) => { const box = node.getBoundingClientRect(); return [box.left, box.right]; };
      return { link: edges(el), badge: edges(badge), text: edges(text), row: getComputedStyle(el).flexDirection === 'row',
               lines: Math.round(text.getBoundingClientRect().height / parseFloat(getComputedStyle(text).lineHeight)) };
    }, [count, label]);
    if (!label) expect(boxes.lines, 'Notifications is on one line').toBe(1);
    expect(boxes.badge[0]).toBeGreaterThanOrEqual(boxes.link[0]);
    expect(boxes.badge[1]).toBeLessThanOrEqual(boxes.link[1]);
    if (boxes.row) {   // side by side on a wide screen; on a phone the badge is under the words
      expect(boxes.badge[0]).toBeGreaterThanOrEqual(boxes.text[1]);
    }
  });
}

test("a profile's favourites stay inside their boxes", async ({ page, context }) => {
  await visit(page, context, { path: '/u/ana' });
  const boxes = page.locator('.m-featured-list li:not(.m-featured-heading)');
  await expect(boxes).toHaveCount(3);
  const spills = () => boxes.evaluateAll((all) => all.map((el) => el.scrollWidth - el.clientWidth));
  expect(await spills()).toEqual([0, 0, 0]);
  // one unbroken word, longer than any box
  await boxes.nth(1).locator('a').last().evaluate((el) => { el.textContent = 'Woodworking'.repeat(12); });
  expect(await spills()).toEqual([0, 0, 0]);
});

test('the post editor scrolls under the phone tab bar, not over it', async ({ page, context }) => {
  test.skip(!test.info().project.name.startsWith('phone'), 'the tab bar is a phone layout');
  await visit(page, context, { path: '/community/woodworking/submit/discussion', signedIn: true });
  const editor = page.locator('.downarea').first();
  await expect(editor).toBeVisible();
  // Each part of the editor in turn, brought under the bar: what is on top there is the bar
  const over = await editor.evaluate((el) => {
    const rail = document.querySelector('.m-rail');
    const found = [];
    let met = 0;
    for (const part of [el, ...el.querySelectorAll('*')]) {
      const wanted = rail.getBoundingClientRect();
      const at = part.getBoundingClientRect();
      // not the closed emoji picker's, unseen and off the screen's side
      if (!part.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      if (!at.width || !at.height || at.left + at.width / 2 >= window.innerWidth) continue;
      window.scrollBy({ top: at.top + at.height / 2 - (wanted.top + wanted.height / 2), behavior: 'instant' });
      const now = part.getBoundingClientRect();
      const bar = rail.getBoundingClientRect();
      const [x, y] = [now.left + now.width / 2, now.top + now.height / 2];
      if (y <= bar.top || y >= bar.bottom) continue;
      met += 1;
      if (!rail.contains(document.elementFromPoint(x, y))) found.push(part.className || part.tagName);
    }
    return { met, found };
  });
  expect(over.met).toBeGreaterThan(0);
  expect(over.found).toEqual([]);
});

test('every settings page is as wide as the others, and nothing in it sticks out', async ({ page, context }) => {
  test.slow();   // a page load for each
  const widths = {};
  for (const entry of SIGNED_IN.filter(({ name }) => name.startsWith('settings') || name === 'edit-profile')) {
    await visit(page, context, entry);
    const seen = await page.evaluate(() => {
      const width = (selector) => Math.round(document.querySelector(selector).getBoundingClientRect().width);
      const main = document.querySelector('#m-main');
      return { frame: width('.m-column'), tabs: width('nav.m-tabs'), spills: main.scrollWidth - main.clientWidth,
               room: Math.round(main.clientWidth - parseFloat(getComputedStyle(main).paddingLeft) * 2) };
    });
    expect(seen.spills, `${entry.name} scrolls sideways`).toBeLessThanOrEqual(0);
    expect(seen.frame, `${entry.name} takes the whole width`).toBe(seen.room);
    widths[entry.name] = [seen.frame, seen.tabs];
  }
  expect(Object.keys(widths).length).toBeGreaterThan(10);
  expect(new Set(Object.values(widths).map(String)).size, JSON.stringify(widths)).toBe(1);
});

for (const [group, entries] of [['a visitor sees', MODERN], ['a member sees', SIGNED_IN], ['an admin sees', ADMIN]]) {
  test(`nothing sticks out sideways of a page ${group}`, async ({ page, context }) => {
    test.setTimeout(300_000);   // a page load for each
    const wide = [];
    for (const entry of entries) {
      await visit(page, context, entry);
      const spill = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      if (spill > 0) wide.push(`${entry.name}: ${spill}px`);
    }
    expect(wide).toEqual([]);
  });
}
