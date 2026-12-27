// The customizer's preview, framed as a customizer frames it. A stand-in customizer page at the configured origin
// (https://customizer.example, served by routing) frames a preview link minted through the token set API with the token
// tests/ui/seed.py made. The bridge says it is ready, applies a live patch through the server, lists the themable
// elements and runs axe-core. It checks the plumbing, not looks, so it runs once, on desktop light.
import { test, expect } from '@playwright/test';

const ORIGIN = 'https://customizer.example';
const TOKEN = 'ui-checks-customizer-token-not-a-secret';   // tests/ui/seed.py's CUSTOMIZER_TOKEN
const HOST = process.env.UI_TEST_HOST || 'test.piefed.local';
const TARGET = process.env.UI_TEST_TARGET || 'test-runner';

// The app is plain http on a private address here, and a customizer must be https on a public name. The framed
// preview is therefore served to the browser as https by routing (each request fetched from the app over http, with
// its host), so the page is what production serves: no mixed content, no crossing into a private network.

test('a framed preview talks to its customizer', async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== 'desktop-light', 'once is enough');
  await page.goto('/about');
  const minted = await page.evaluate(async (token) => {
    const response = await fetch('/api/tokens/v1/sets/community/3/preview',
      { method: 'POST', headers: { Authorization: `Bearer ${token}` } });
    return response.json();
  }, TOKEN);
  expect(minted.url.startsWith(`https://${HOST}/tokens/preview/`)).toBe(true);
  await page.route(`https://${HOST}/**`, async (route) => {
    const request = route.request();
    const response = await route.fetch({ url: request.url().replace(`https://${HOST}`, `http://${TARGET}`),
      headers: { ...request.headers(), host: HOST } });
    await route.fulfill({ response });
  });
  await page.route(`${ORIGIN}/**`, (route) => route.fulfill({
    contentType: 'text/html',
    body: `<!doctype html><html lang="en"><title>Customizer</title>
      <script>window.got = []; addEventListener('message', (event) => window.got.push(event.data));</script>
      <iframe id="preview" title="Preview" src="${minted.url}" width="1000" height="700"></iframe></html>`,
  }));
  await page.goto(`${ORIGIN}/`);
  const types = () => page.evaluate(() => window.got.map((message) => message.type));
  await expect.poll(types, { timeout: 15000 }).toContain('ready');
  const frame = page.frames().find((each) => each.url().includes('/tokens/preview/'));
  const send = (message) => page.evaluate(([data, origin]) =>
    document.getElementById('preview').contentWindow.postMessage(data, origin), [message, `https://${HOST}`]);

  await send({ type: 'tokens', set: { shape: { radius: { $type: 'dimension', $value: { value: 3, unit: 'px' } } } } });
  await expect.poll(types).toContain('applied');
  await expect.poll(() => frame.evaluate(() =>
    getComputedStyle(document.documentElement).getPropertyValue('--m-radius').trim())).toBe('3px');

  await send({ type: 'list' });
  await expect.poll(types).toContain('elements');
  const elements = await page.evaluate(() => window.got.find((message) => message.type === 'elements').elements);
  expect(elements.length).toBeGreaterThan(3);

  await send({ type: 'audit' });
  await expect.poll(types, { timeout: 30000 }).toContain('audit');
  const audit = await page.evaluate(() => window.got.find((message) => message.type === 'audit'));
  expect(Array.isArray(audit.violations)).toBe(true);
  expect(audit.violations.filter((violation) => violation.impact === 'critical')).toEqual([]);
});
