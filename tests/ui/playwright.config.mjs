// Browser checks of the modern UI: axe for WCAG 2.2 AA, screenshot comparisons, layout and the keyboard. Run by
// scripts/run_ui_tests.sh inside the pinned Playwright image, against the app served by test-runner. The browser maps
// the test SERVER_NAME to that container, so the app sees the host it is configured for.
import { defineConfig, devices } from '@playwright/test';

const host = process.env.UI_TEST_HOST || 'test.piefed.local';
const target = process.env.UI_TEST_TARGET || 'test-runner';
const browserArgs = [`--host-resolver-rules=MAP ${host} ${target}`];
const desktop = { viewport: { width: 1280, height: 900 } };
const phone = { ...devices['Pixel 7'], viewport: { width: 390, height: 844 }, deviceScaleFactor: 1 };
const schemes = [
  { name: 'light', use: { colorScheme: 'light' } },
  { name: 'dark', use: { colorScheme: 'dark' } },
  { name: 'forced-colors', use: { colorScheme: 'light', forcedColors: 'active' } },
  { name: 'reduced-motion', use: { colorScheme: 'light', reducedMotion: 'reduce' } },
];

export default defineConfig({
  testDir: '.',
  testMatch: /.*\.spec\.mjs/,
  snapshotPathTemplate: '{testDir}/snapshots/{projectName}/{arg}{ext}',
  fullyParallel: true,
  forbidOnly: true,
  retries: 0,
  reporter: [['list']],
  expect: { toHaveScreenshot: { maxDiffPixelRatio: 0.001, animations: 'disabled', caret: 'hide' } },
  use: {
    baseURL: `http://${host}`,
    launchOptions: { args: browserArgs },
    locale: 'en-GB',
    timezoneId: 'UTC',
  },
  // Sign in once (auth.setup.mjs): the login route is rate limited, so the signed-in checks share one session.
  projects: [{ name: 'setup', testMatch: /auth\.setup\.mjs/ }].concat(schemes.flatMap((scheme) => [
    { name: `desktop-${scheme.name}`, use: { ...desktop, ...scheme.use }, dependencies: ['setup'] },
    { name: `phone-${scheme.name}`, use: { ...phone, ...scheme.use }, dependencies: ['setup'] },
  ])),
});
