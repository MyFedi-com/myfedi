// Signs in as Ana and as the founder (tests/ui/seed.py) once, through the login form, and keeps the sessions for the
// signed-in and admin checks (pages.mjs's SIGNED_IN and ADMIN). The login route is rate limited, so the checks must not
// sign in one by one.
import { test as setup, expect } from '@playwright/test';
import { ADMIN_SESSION, PASSWORD, SESSION } from './pages.mjs';

for (const [who, session] of [['ana', SESSION], ['founder', ADMIN_SESSION]]) {
  setup(`sign in as ${who}`, async ({ page }) => {
    await page.goto('/auth/login');
    await page.fill('input[name="user_name"]', who);
    await page.fill('input[name="password"]', PASSWORD);
    // The login form's own button: the chrome has other forms (search, "Switch to classic") before it
    const login = page.locator('form:has(input[name="password"])');
    await Promise.all([page.waitForNavigation(), login.locator('[type="submit"]').first().click()]);
    await expect(page).not.toHaveURL(/\/auth\/login/);
    const cookies = await page.context().cookies();
    expect(cookies.some((cookie) => cookie.name === 'ui'), 'still the modern UI').toBe(false);
    await page.goto('/notifications');
    await expect(page).toHaveURL(/\/notifications$/);   // signed in: not sent to log in
    await page.context().storageState({ path: session });
  });
}
