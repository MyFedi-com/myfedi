# Calm reading: the modern UI as a menu, not a to-do list

Date: 2026-12-17. Status: implemented on `feat/calm-reading`.

Builds on the modern UI (`2026-11-29-modern-ui-design.md`), the user sidebar order (`2026-11-22-user-sidebar-order`)
and the Microblog timeline's "You're caught up" (P2). Prompted by a usability review of the modern UI against
dynomight's essay "Feed readers have colossal screaming design issues" (December 2026), whose laws are: no unread
counts; no flat list of everything by default; don't force hard choices; be as engaging as the reader wants; make
good tradeoffs and offer several.

## Owner rulings (2026-12-17)

| # | Ruling |
|---|---|
| CR1 | Build these eight: prose styles and footnotes (§1), read posts dimmed (§2), "You're caught up" in Community mode (§3), subscription levels with "Show less" (§4), the notification badge (§5), share to join (§6), reading position and new comments (§7), the calm reading style and collapsible side cards (§8). Not now: a "by community" home view and in-context filter rules. |
| CR2 | Reading data kept in the browser (§7): an entry per post, kept **30 days**, at most **500 posts**. |
| CR3 | Subscription levels apply to the **web only** (§4): the Joined home feed and its Live view in both interfaces, and the sidebar live box. RSS feeds and the client APIs are unchanged. |
| CR4 | The notification badge's number counts only what is aimed at the member; subscription notifications alone show a **dot** (§5). |

## 1. Post text that renders (prose)

The modern stylesheet had no rules for tables, blockquotes, lists, code blocks, rules or footnotes inside post and
comment text (`.m-prose`, `.m-comment-body`, `.m-note-body`), and `reset.css` zeroes paragraph and blockquote margins.

- **Flow:** paragraphs, lists, blockquotes, `pre`, tables and `details` get vertical rhythm; nested lists indent.
- **Blockquotes:** an inset with a rule in the border colour, the text muted. Never colour alone.
- **Tables:** cell padding and borders, a header row, numbers in tabular figures. `prose.js` wraps each table in a
  horizontally scrolling region (`.m-table-scroll`), where cells keep their words (`overflow-wrap: normal`). The
  region is focusable and labelled ("Table, scrolls sideways") only while it overflows, so keyboard users can scroll
  it (WCAG 2.1.1, axe `scrollable-region-focusable`), and a table that fits is no tab stop. Without scripts the table
  stays in flow and wraps its words, as before.
- **Code:** `pre` scrolls sideways in its own box; inline `code` gets a tint.
- **Footnotes:** a link to a footnote in the same text (`a[href^="#"]` whose target is an `li` inside the same prose
  block, as markdown2's footnotes make them and `allowlist_html` keeps them) opens the footnote's text in a popover
  beside the reference (`popover="auto"`, so Escape and a click outside close it, and focus returns). Without scripts,
  or with an old browser, the link jumps to the footnote as before.

## 2. Read posts are dimmed, not hidden

A post card's title link (and a Tube card's) that the browser has visited is shown in the muted text colour
(`a:visited`). Nothing is stored on the server: `read_posts` is written only for members who turned on
`hide_read_posts` (or by client apps through the API), and recording every member's reading history would be a new
data-handling decision. The browser's history is the reader's own, per device, and works signed out too. Screen
readers announce "visited link", so the state is not colour alone for them. `hide_read_posts` keeps working as before
for those who want read posts gone.

## 3. "You're caught up" on the Community home

The Microblog timeline marks where new ends. The Community home now does too, under the **New** sort on the first
page, for a signed-in viewer, in the Joined and Quiet views: posts listed before the divider were posted after the
viewer last saw that view's top; the divider says "You're caught up · everything since <time>". The time is
`User.home_seen_at`, new, updated on each such view. The divider is a plain paragraph between the cards
(`<p class="m-caught-up">`), styled as the timeline's.

**Fix found on the way:** the timeline's divider said "everything since" the moment the page was rendered: it read
`timeline_seen_at` after setting it to now. Both now show the previous visit.

Never an unread count on a community, a feed or the page title (law 1).

## 4. Subscription levels

`community_member.feed_level` (small integer, not null, default 0):

| Value | Name | Joined home feed | Quiet home view | Community page, Communities list |
|---|---|---|---|---|
| 0 | **Front page** | yes | no | yes |
| 1 | **Quiet** | no | yes | yes |
| 2 | **Saved** | no | no | yes |

- Membership, federation, notifications (the bell) and moderation are unchanged at every level: a level is only what
  the member's own home feed draws from (CR3). People followed and hashtags followed still reach the Joined feed.
- **Quiet view:** a home view, "Quiet", beside Joined, in both interfaces, shown only to a member with a Quiet
  community (a URL to it works for anyone signed in, and is empty without one). Not offered as Live.
- **Settings → Your communities** (`/user/settings/communities`): every joined community, by name, with a three-way
  choice each; one form per community, a plain POST, so no script is needed. Moderated communities are listed too.
- **"Show less from <community>"** in a post's More menu (group "Hide and block"), for a member whose level there is
  Front page: moves the community to Quiet. With htmx the item is replaced in place by a status line
  ("<community>: Quiet. Its posts are in your Quiet view, not in Joined.") and an **Undo** button (back to Front
  page), which in turn offers "Show less" again; without scripts the browser returns to the page with the same message as a
  flash, and the settings page undoes it. Route: `POST /community/<id>/feed_level` with `level` (0, 1 or 2) and
  `back=1` (`app.ui_actions`). Not offered on a microblogs community's notes.
- Not in the API (CR3); a later API field can expose it.

## 5. The notification badge

The rail's Notifications badge showed `unread_shown`: every unread notification, including the new-post alerts of
community, person, topic and feed bells (`NOTIF_COMMUNITY`, `NOTIF_USER`, `NOTIF_TOPIC`, `NOTIF_FEED`). With a busy
community's bell on, it became a feed's unread count.

Now (`notification_badge(user)`, `app/reading.py`): the **number** counts unread notifications less the unread
subscription ones (both less those hidden on this domain, as before); when that is zero but subscription
notifications are unread, a **dot** with the visually hidden text "new posts from your subscriptions" (CR4). The
notifications page, its filters and the API counts are unchanged. One extra count query, only when something is
unread.

## 6. Share to join

The PWA share target (`/share`) always offered to post the link. Now, when the shared URL names a community, feed or
person this site already knows (`find_actor_or_create(url, create_if_not_found=False)`: a database lookup, never a
fetch; only one the reader may see here: not banned, deleted, local-only off its domain, or a private feed), the
page leads with it: a community's name and **Join** (or "You are a member"), a feed's or person's name
and a link to open it. "Post this link" stays below. A URL that looks like a remote community (`/c/<name>` or
`/m/<name>`) but is unknown gets a link to Add a remote community with the address filled in (`/community/add_remote`
now reads `?address=`).

The modern home's empty-feed state mentions the share sheet, only in the installed app
(`@media (display-mode: standalone)`), where the share target exists.

## 7. Where you stopped, and what is new

`reading.js`, on a post page, keeps one entry per post in `localStorage` (`m-reading`): the scroll position and when
the page was last opened (the server's time, from the page, so a skewed device clock does not matter). Entries are
dropped after 30 days and beyond the newest 500 (CR2).

- **Position:** saved when the page is hidden or left, if the reader is more than one screen down; otherwise
  cleared. On return, if the page opens at the top with no `#fragment`, a "Continue where you left off" button
  appears; it scrolls there, and goes away once used or once the reader scrolls. Never a jump the reader did not ask
  for.
- **New comments:** comments (`li.m-comment-item[data-posted]`) posted after the previous visit get the class
  `m-comment-new` and a "New" mark in their byline (not the reader's own comments); a status line above the comments says how many, with a link to
  the first. Comments that htmx loads later (lazy loading, "continue this thread") are marked against the same
  previous visit. The first visit marks nothing.
- No server storage and no cross-device sync.

## 8. Calm reading style and collapsible side cards

- **Side cards on the home page** become disclosures (`side_card(..., collapsible=true)`): each card's heading is a
  `<summary>`, open by default, and its open or closed state is remembered per browser (`localStorage`
  `m-side-cards`, one flag per card id) by `modern_chrome.js`, over what the page drew. Side cards on other pages
  are unchanged. Hiding and ordering boxes stays on Settings → Sidebar.
- **Reading style** (`User.reading_style`, `standard` or `calm`; Settings → Appearance; default `standard`, so nothing
  changes for anyone who does not choose it):
  - **Calm:** no Live anywhere (`community.live.live_wanted`: the Live sort is not offered on the home page or a
    community, in either interface, and a Live URL is served as New; timelines show no Live link), and the home
    page's side cards start closed except "About", until the member opens one. The setting is on the modern settings
    page only, as "Show people's profiles as" is; the classic page leaves it as it is.
  - **Standard:** as today.

## Tests

Python: every route and helper above, with their edge cases (anonymous viewers, foreign ids, bad levels, banned
members, empty lists), the migration up and down, and fuzz seeds for the new routes. JavaScript: `prose.js`,
`reading.js` and the side-card code in `modern_chrome.js` to the repository's 100% floor. Browser: axe on the
settings page and on a post with a table and footnotes; the visual snapshots re-recorded where the prose styles
change them.
