// Screenshot comparisons. To re-record them all: `./scripts/run_ui_tests.sh visual --update-snapshots`.
import { test, expect } from '@playwright/test';
import { MODERN, SHELL, SIGNED_IN, visit } from './pages.mjs';

for (const entry of [...MODERN, ...SIGNED_IN, ...SHELL].filter(({ moving }) => !moving)) {
  test(`looks: ${entry.name}`, async ({ page, context }) => {
    await visit(page, context, entry);
    // The mask hides the "You're caught up" line but not its height: on a phone "43 seconds ago" wraps and "1 minute ago"
    // does not, which moves everything below. So its time always reads the same.
    await page.locator('.m-caught-up time').evaluateAll((times) => times.forEach((el) => { el.textContent = '43 seconds ago'; }));
    // A line with two dates is masked too, and "1 Jan 2027" makes it narrower than "31 Dec 2026" does. So its dates
    // always read the same.
    await page.locator('p.m-hint:has(time + time) time').evaluateAll((times) => times.forEach((el) => { el.textContent = '23 Dec 2026'; }));
    await expect(page).toHaveScreenshot(`${entry.name}.png`, {
      fullPage: true,
      // a player's own controls and its loading state are the browser's, and differ run to run. "You're caught up"
      // names the last visit, an earlier check's: its centred words move with the time's width, so all of it is masked.
      // So is a line with two times ("Allowed … · Last used …"): what follows the first moves with its width.
      mask: [page.locator('img[src*="/static/media/"]'), page.locator('time'), page.locator('#timeSpent'),
             page.locator('video'), page.locator('audio'), page.locator('.m-caught-up'),
             page.locator('p.m-hint:has(time + time)')],
    });
  });
}
