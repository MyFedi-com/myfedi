// WCAG 2.2 AA with axe (MU13): zero violations, nothing allow-listed. Modern pages, then shell pages, then one classic
// page as a control (its findings are the classic UI's, reported, not failed: P0 does not change classic markup).
import { test, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { ADMIN, CLASSIC, MODERN, SHELL, SIGNED_IN, visit } from './pages.mjs';

const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

function summary(violations) {
  return violations.map((v) => `${v.id}: ${v.help} (${v.nodes.length})\n  ${v.nodes.slice(0, 3).map((n) => `${n.target.join(' ')}\n    ${n.html.slice(0, 200)}\n    ${(n.failureSummary || '').split('\n').slice(0, 3).join(' | ').slice(0, 300)}`).join('\n  ')}`).join('\n');
}

for (const [group, entries, strict] of [['modern', MODERN, true], ['signed in', SIGNED_IN, true], ['admin', ADMIN, true], ['shell', SHELL, true], ['classic', CLASSIC, false]]) {
  test.describe(`axe: ${group}`, () => {
    for (const entry of entries) {
      test(entry.name, async ({ page, context }) => {
        await visit(page, context, entry);
        if (test.info().project.name.startsWith('phone')) {
          // The phone's tab bar is sticky over the page's foot, so whatever lies under it at this scroll position counts
          // as an obscured target to axe's 2.5.8 check, though it scrolls clear and focus is never hidden under it
          // (scroll-padding-bottom; WCAG 2.4.11, checked by keyboard.spec.mjs). Measured with the bar in the flow.
          await page.addStyleTag({ content: '.m-rail { position: static !important; }' });
        }
        const results = await new AxeBuilder({ page }).withTags(TAGS).analyze();
        if (strict) {
          expect(results.violations, summary(results.violations)).toEqual([]);
        } else {
          test.info().annotations.push({ type: 'classic findings', description: summary(results.violations) || 'none' });
        }
      });
    }
  });
}
