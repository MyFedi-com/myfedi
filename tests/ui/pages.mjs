import { readFileSync } from 'node:fs';

const HOST = process.env.UI_TEST_HOST || 'test.piefed.local';

// The pages every check visits. Compatibility-shell pages are listed apart, so their findings are reported apart.
export const MODERN = [
  { name: 'styleguide', path: '/ui/styleguide' },
  { name: 'home', path: '/' },
  { name: 'community', path: '/c/woodworking' },
  { name: 'post', path: '/post/1' },
  { name: 'profile', path: '/u/ana' },
  { name: 'search', path: '/search' },
  { name: 'search-results', path: '/search?q=walnut' },
  { name: 'timeline-local', path: '/timeline/local' },
  { name: 'timeline-federated', path: '/timeline/federated' },
  { name: 'conversation', path: '/post/2' },
  { name: 'microblogs', path: '/c/microblogs' },
  { name: 'tube', path: '/tube' },
  { name: 'tube-recent', path: '/tube/recent' },
  { name: 'watch', path: '/post/5' },
  { name: 'watch-episode', path: '/post/6' },
  { name: 'channel', path: '/c/carpentry' },
  { name: 'show', path: '/c/joineryhour' },
  { name: 'merged', path: '/c/turning' },
];
// Pages not ported yet, in the compatibility shell (MU20).
export const SHELL = [
  { name: 'communities', path: '/communities' },
];
// Signed in as Ana (tests/ui/seed.py), through the login form.
export const SIGNED_IN = [
  { name: 'member-home', path: '/', signedIn: true },
  { name: 'member-post', path: '/post/1', signedIn: true },
  { name: 'notifications', path: '/notifications', signedIn: true },
  { name: 'settings', path: '/user/settings', signedIn: true },
  { name: 'edit-profile', path: '/u/ana/profile', signedIn: true },
  { name: 'settings-filters', path: '/user/settings/filters', signedIn: true },
  { name: 'settings-filter-add', path: '/user/settings/filters/add', signedIn: true },
  { name: 'settings-block-user', path: '/user/settings/block/user', signedIn: true },
  { name: 'settings-sidebar', path: '/user/settings/sidebar', signedIn: true },
  { name: 'settings-communities', path: '/user/settings/communities', signedIn: true },
  { name: 'settings-import-export', path: '/user/settings/import_export', signedIn: true },
  { name: 'settings-aliases', path: '/user/settings/aliases', signedIn: true },
  { name: 'settings-security', path: '/user/passkeys', signedIn: true },
  { name: 'settings-apps', path: '/user/settings/apps', signedIn: true },
  { name: 'settings-subscription', path: '/user/settings/subscription', signedIn: true },
  { name: 'settings-connections', path: '/user/settings/connections', signedIn: true },
  { name: 'settings-emoji', path: '/user/settings/emoji', signedIn: true },
  { name: 'settings-feedback', path: '/user/settings/feedback', signedIn: true },
  { name: 'settings-oauth', path: '/user/connect_oauth', signedIn: true },
  { name: 'compose', path: '/community/woodworking/submit/discussion', signedIn: true },
  { name: 'choose-community', path: '/add_post', signedIn: true },
  { name: 'timeline', path: '/timeline', signedIn: true },
  { name: 'timeline-live', path: '/timeline/local?live=1', signedIn: true },
  { name: 'write', path: '/timeline/write', signedIn: true },
  { name: 'profile-microblog', path: '/u/ana', signedIn: true, mode: 'microblog' },
  { name: 'tube-subscriptions', path: '/tube/subscriptions', signedIn: true },
  { name: 'captions', path: '/post/5/captions', signedIn: true },
  { name: 'community-appearance', path: '/community/3/appearance', signedIn: true },
  { name: 'community-theme', path: '/community/3/appearance/theme', signedIn: true },
  { name: 'own-theme', path: '/user/appearance/theme', signedIn: true },
  { name: 'member-merged', path: '/c/turning', signedIn: true },
];
export const PASSWORD = 'ui-checks-only-not-a-secret';   // tests/ui/seed.py's
export const SESSION = 'test-results/.auth/ana.json';   // auth.setup.mjs writes it
export const CLASSIC = [
  { name: 'classic-home', path: '/', classic: true },
];

// A page as a visitor sees it; `classic` asks for the classic UI with the switch's cookie.
export async function visit(page, context, entry) {
  if (entry.signedIn) {
    await context.addCookies(JSON.parse(readFileSync(SESSION, 'utf8')).cookies);
  }
  if (entry.mode) {
    await context.addCookies([{ name: 'mode', value: entry.mode, domain: HOST, path: '/' }]);
  }
  if (entry.classic) {
    await context.addCookies([{ name: 'ui', value: 'classic', domain: HOST, path: '/' }]);
  }
  const response = await page.goto(entry.path);
  if (!response || response.status() !== 200) {
    throw new Error(`${entry.path} answered ${response && response.status()}`);
  }
  await page.evaluate(() => document.fonts.ready);
}
