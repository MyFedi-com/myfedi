// Screenshot comparisons. Updating them is a deliberate `./scripts/run_ui_tests.sh visual --update-snapshots`,
// which re-records them all, committed alone.
import { test, expect } from '@playwright/test';
import { MODERN, SHELL, SIGNED_IN, visit } from './pages.mjs';

for (const entry of [...MODERN, ...SIGNED_IN, ...SHELL].filter(({ moving }) => !moving)) {
  test(`looks: ${entry.name}`, async ({ page, context }) => {
    await visit(page, context, entry);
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
