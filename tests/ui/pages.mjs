import { readFileSync } from 'node:fs';

const HOST = process.env.UI_TEST_HOST || 'test.piefed.local';

// The pages every check visits. `moving` leaves a page out of the screenshots: it shows a captcha, today's date or an age in
// seconds. Compatibility-shell pages are listed apart, so their findings are reported apart.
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
  { name: 'community-rules', path: '/community/turning@lathe.example/rules' },
  { name: 'communities', path: '/communities' },
  { name: 'topics', path: '/topics' },
  { name: 'explore', path: '/explore' },
  { name: 'feeds', path: '/feeds' },
  { name: 'servers', path: '/instances', moving: true },
  { name: 'statistics', path: '/statistics' },
  { name: 'sites', path: '/domains' },
  { name: 'tag-cloud', path: '/tags/cloud' },
  { name: 'about', path: '/about', moving: true },
  { name: 'privacy', path: '/privacy' },
  { name: 'keyboard-shortcuts', path: '/keyboard_shortcuts' },
  { name: 'login', path: '/auth/login' },
  { name: 'register', path: '/auth/register', moving: true },
  { name: 'forgot-password', path: '/auth/reset_password_request' },
  { name: 'modlog', path: '/modlog' },
];
// Pages still in the compatibility shell. None is now; one that a plugin or an upgrade brings goes here.
export const SHELL = [];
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
  { name: 'bookmarks', path: '/bookmarks', signedIn: true },
  { name: 'chat', path: '/chat', signedIn: true },
  { name: 'my-feeds', path: '/u/ana/myfeeds', signedIn: true },
  { name: 'feed-new', path: '/feed/new', signedIn: true },
  { name: 'community-add', path: '/community/add_local', signedIn: true },
  { name: 'community-find', path: '/community/add_remote', signedIn: true },
  { name: 'community-settings', path: '/community/3/edit', signedIn: true },
  { name: 'community-moderators', path: '/community/community/3/moderators', signedIn: true },
  { name: 'community-reports', path: '/community/carpentry/moderate', signedIn: true },
  { name: 'community-subscribers', path: '/community/carpentry/moderate/subscribers', signedIn: true, moving: true },
  { name: 'community-wiki', path: '/community/carpentry/moderate/wiki', signedIn: true },
  { name: 'community-flair', path: '/community/carpentry/moderate/flair', signedIn: true },
  { name: 'post-report', path: '/post/3/report', signedIn: true },
  { name: 'post-options', path: '/post/1/options_menu', signedIn: true },
];
// Signed in as the founder, who may do everything. Checked for accessibility and layout, not by screenshot: many show
// the server's load, versions and dates.
export const ADMIN = [
  { name: 'admin-home', path: '/admin/' },
  { name: 'admin-site', path: '/admin/site' },
  { name: 'admin-domains', path: '/admin/domains' },
  { name: 'admin-misc', path: '/admin/misc' },
  { name: 'admin-sidebar', path: '/admin/sidebar' },
  { name: 'admin-messaging', path: '/admin/messaging' },
  { name: 'admin-message', path: '/admin/messaging/new' },
  { name: 'admin-payments', path: '/admin/payments' },
  { name: 'admin-codes', path: '/admin/payments/codes' },
  { name: 'admin-ledger', path: '/admin/payments/ledger' },
  { name: 'admin-offer', path: '/admin/payments/offers/add' },
  { name: 'admin-roles', path: '/admin/roles' },
  { name: 'admin-role-form', path: '/admin/roles/new' },
  { name: 'admin-connections', path: '/admin/connections' },
  { name: 'admin-federation', path: '/admin/federation' },
  { name: 'admin-ban-lists', path: '/admin/federation/ban_lists' },
  { name: 'admin-relays', path: '/admin/federation/relays' },
  { name: 'admin-discovery', path: '/admin/federation/discovery' },
  { name: 'admin-activities', path: '/admin/activities' },
  { name: 'admin-instances', path: '/admin/instances' },
  { name: 'admin-instance', path: '/admin/instance/1/edit' },
  { name: 'admin-communities', path: '/admin/communities' },
  { name: 'admin-community', path: '/admin/community/1/edit' },
  { name: 'admin-topics', path: '/admin/topics' },
  { name: 'admin-topic', path: '/admin/topic/add' },
  { name: 'admin-users', path: '/admin/users' },
  { name: 'admin-user', path: '/admin/user/2/edit' },
  { name: 'admin-content', path: '/admin/content' },
  { name: 'admin-reports', path: '/admin/reports' },
  { name: 'admin-registrations', path: '/admin/approve_registrations' },
  { name: 'admin-votes', path: '/admin/votes' },
  { name: 'admin-watched-words', path: '/admin/watched_words' },
  { name: 'admin-blocked-images', path: '/admin/blocked_images' },
  { name: 'admin-pages', path: '/admin/pages' },
  { name: 'admin-page', path: '/admin/pages/add' },
  { name: 'admin-emoji', path: '/admin/emoji' },
  { name: 'admin-media', path: '/admin/media' },
].map((entry) => ({ ...entry, admin: true }));
export const PASSWORD = 'ui-checks-only-not-a-secret';   // tests/ui/seed.py's
export const SESSION = 'test-results/.auth/ana.json';   // auth.setup.mjs writes it
export const ADMIN_SESSION = 'test-results/.auth/founder.json';   // and this
export const CLASSIC = [
  { name: 'classic-home', path: '/', classic: true },
];

// Open `entry` signed in as it asks, in its mode and UI (set by cookie), and wait for the fonts; fails unless it
// answers 200.
export async function visit(page, context, entry) {
  if (entry.signedIn || entry.admin) {
    await context.addCookies(JSON.parse(readFileSync(entry.admin ? ADMIN_SESSION : SESSION, 'utf8')).cookies);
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
