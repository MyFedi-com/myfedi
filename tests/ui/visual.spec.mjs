// Screenshot comparisons. Updating them is a deliberate `./scripts/run_ui_tests.sh --update-snapshots`, committed alone.
import { test, expect } from '@playwright/test';
import { MODERN, SHELL, SIGNED_IN, visit } from './pages.mjs';

for (const entry of [...MODERN, ...SIGNED_IN, ...SHELL]) {
  test(`looks: ${entry.name}`, async ({ page, context }) => {
    await visit(page, context, entry);
    await expect(page).toHaveScreenshot(`${entry.name}.png`, {
      fullPage: true,
      // a player's own controls and its loading state are the browser's, and differ run to run
      mask: [page.locator('img[src*="/static/media/"]'), page.locator('time'), page.locator('#timeSpent'),
             page.locator('video'), page.locator('audio')],
    });
  });
}
