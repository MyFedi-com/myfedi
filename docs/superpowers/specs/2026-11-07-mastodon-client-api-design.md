# Mastodon client API: Mastodon and Pixelfed apps on PieFed

Date: 2026-11-07
Status: owner rulings M1-M8 given 2026-11-07 (§6); part of the API-completeness plan
(`docs/superpowers/plans/2026-11-07-api-completeness.md`, workstream W1). Phases 1-4 built as planned (`app/mastodon/`,
`app/oauth_server/`). Completed 2026-11-30 on `feat/mastodon-complete`: 200 of the 210 operations of Mastodon's API
(abraham/mastodon-openapi 5.0) are served, each mapped onto what PieFed has or answered as Mastodon answers for a
feature it has nothing in; streaming alone is not served (§8). Streaming designed and built 2026-11-30 on
`feat/mastodon-streaming` (§9: all ten operations and the WebSocket, off until `STREAMING_URL` is set), and the reported
version raised to 4.3.0 with API level 2 (§10).

The client-app harness (`interop/apps/README.md`, 2026-11-07) checked the top apps of five platforms against PieFed.
The Lemmy apps that speak PieFed's own API all work: Voyager, Blorp and Photon on the web, and Voyager, Thunder and
Summit on Android, each logging in, viewing and posting. So does AntennaPod with PieFed's podcast feeds. Every Mastodon
and Pixelfed app fails at its first call: there is no OAuth app registration, so no login. This spec is what it takes
to let them in.

## 1. Goal

A PieFed user signs in to PieFed from a Mastodon app (Tusky, the official Mastodon app, Moshidon, Phanpy, Elk, Ice
Cubes, Ivory) or a Pixelfed app (PixelDroid, Fedilab, possibly the official Pixelfed app, M7). They read what they
follow, and they post, reply, favourite and boost, with images. Proved by the harness: each of those apps driven for
real, as the Lemmy apps are now. The matrix entries flip from `unsupported` to `passed` one phase at a time.

### Out of scope (proposed)

- PeerTube's REST API (the PeerTube app, TubeLab, NewPipe) and Lemmy's `/api/v3` (Jerboa): separate decisions (M1).
- Web Push (`/api/v1/push/subscription`): apps then poll for notifications.
- Streaming (`/api/v1/streaming`): apps fall back to polling.
- Admin, filters v2, lists, announcements, trends, polls (create), scheduled statuses, edits history, quote posts.

## 2. Current state (harness run 2026-11-07)

| Call an app starts with | PieFed answers |
|---|---|
| `GET /api/v1/instance` | 200, a stub: title, uri, stats, registrations, approval_required (`app/activitypub/routes.py`) |
| `GET /api/v2/instance` | 404 |
| `POST /api/v1/apps` | 404 |
| `GET /oauth/authorize`, `POST /oauth/token` | 404 |
| `GET /api/v1/accounts/verify_credentials` | 404 |
| `GET /api/v1/timelines/home`, `/public` | 404 |

What exists to build on:

- Authlib (`Authlib~=1.8.0`, now used as an OAuth client for Google, Mastodon and Discord sign-in) ships an OAuth 2
  authorization server for Flask with PKCE.
- The alpha API's views (`app/api/alpha/`) already compute everything a Mastodon timeline needs: post lists by feed
  type and sort, a post's replies, votes, saves, uploads. A Mastodon layer is a second serialiser over the same
  queries, as the alpha API is over the models.
- Microblog posts (`Post.microblog`, the local `microblogs` community, spec 2026-10-14) are already PieFed's
  Mastodon-shaped content: title-less posts by people, which Mastodon shows natively.
- The login gate (`app/login_gate.py`) is deny-by-default; the new routes join it like the alpha API's.

## 3. Shape of the API

### 3.1 OAuth 2 (phase 1)

- `POST /api/v1/apps`: registers a client (name, redirect URIs, scopes, website); returns `client_id` and
  `client_secret`. Open to anyone, rate-limited per IP, as Mastodon's is.
- `GET /oauth/authorize`: PieFed's own login (with its 2FA, passkeys and the private-instance gate), then a consent
  page naming the app and scopes. Authorization code grant with PKCE (S256); `urn:ietf:wg:oauth:2.0:oob` shows the code
  to copy, for the apps that use it.
- `POST /oauth/token`: `authorization_code`, `refresh_token`, and `client_credentials` (app-level token, read only).
  No password grant (Mastodon dropped it).
- `POST /oauth/revoke`; a user settings page listing authorised apps, with revoke.
- Tokens: a new table, stored hashed (SHA-256), with scopes, app and user, last use; a banned or deleted user's tokens
  die with them. Scopes: `read`, `write`, `follow`, `profile` and their `:sub` forms, checked per route.
- `GET /.well-known/oauth-authorization-server` (Mastodon 4.3+ apps discover the endpoints there).

### 3.2 Instance and account (phase 1)

- `GET /api/v2/instance` and a complete `/api/v1/instance` (configuration: status length, media limits and types,
  registrations, contact account, rules). Apps size their composer and uploads from it.
- `GET /api/v1/accounts/verify_credentials`, `GET /api/v1/accounts/:id`, `GET /api/v1/accounts/lookup`,
  `PATCH /api/v1/accounts/update_credentials` (display name, bio, avatar, header).

Phase 1 done = every probed app's `login` passes, and the harness drives Tusky, Mastodon, Phanpy and Elk through it.

### 3.3 Reading (phase 2)

- `GET /api/v1/timelines/home`, `/public` (`local`, `remote`), `/tag/:tag`; `GET /api/v1/statuses/:id`,
  `/:id/context`; `GET /api/v1/accounts/:id/statuses`; `GET /api/v1/notifications`; `GET /api/v2/search`;
  `GET /api/v1/custom_emojis`; `GET /api/v1/markers` (read positions). Pagination by `max_id` / `since_id` /
  `min_id` with `Link` headers, ids as strings.
- The mapping of PieFed's content to statuses is M2-M5.

### 3.4 Writing (phase 3)

- `POST /api/v1/statuses` (text, `in_reply_to_id`, `media_ids`, `sensitive`, `spoiler_text`, `visibility`,
  `language`); `DELETE` and `PUT` (edit) on `/api/v1/statuses/:id`. A `spoiler_text` over `CONTENT_WARNING_MAX` (100)
  characters, the website form's limit, is refused (422).
- `POST /api/v2/media` (images; video and audio where the user may upload them, through the existing media pipeline,
  answering 202 while it probes); `PUT /api/v1/media/:id` (alt text).
- `/favourite`, `/unfavourite`, `/reblog`, `/unreblog`, `/bookmark`, `/unbookmark` on statuses.
- `POST /api/v1/accounts/:id/follow`, `/unfollow`, `/block`, `/mute`; `GET /api/v1/follow_requests`.

### 3.5 Pixelfed apps (phase 4, after a spike)

Pixelfed's apps are Mastodon clients with extras: `/api/v1.1/` and `/api/pixelfed/v1/` routes (discover, collections,
stories) and, for the official app, `GET /api/nodeinfo/2.0.json`, which it reads before logging in. A spike runs
PixelDroid and the official app against phase 1-3 and lists what each still needs (M7).

## 4. Harness

Each phase adds real drivers for the apps it unlocks (`interop/apps/test_android_apps.py`, `test_web_apps.py`),
replacing their probes, and removes their expectations from `matrix.json`; the gate's "now passes" error is the
reminder. Unit tests cover every route at 100% line and branch, as for the alpha API.

## 5. Security notes

- Redirect URIs are matched exactly against the registered ones; no open redirect from `/oauth/authorize`.
- PKCE is required for public clients (no secret), optional for confidential ones, as RFC 9700 advises.
- Codes are single use and expire in 10 minutes; access tokens never expire unless revoked (Mastodon's behaviour,
  which apps rely on), refresh tokens are accepted where an app asks for them.
- The consent page is CSRF-protected and frame-denied. Tokens are never logged.
- Scopes are enforced per route; `read` cannot post. A token on a private instance passes the login gate only for
  its own user.
- The rate limiter applies to app registration and to the token endpoint.

## 6. Questions for the owner

- **M1. Scope.** Mastodon client API only (Mastodon and Pixelfed apps), or also PeerTube's REST API (the PeerTube app,
  TubeLab, NewPipe) and Lemmy's `/api/v3` (Jerboa)? Recommendation: Mastodon only. Lemmy users already have three
  working apps, two on Android. PeerTube's API is a second large surface for a smaller audience.
  **Superseded 2026-11-07 by the owner's goal, "support as much of the fediverse as we possibly can"**: the
  API-completeness plan takes PeerTube's API and a Lemmy v3 subset too, as their own workstreams.
- **M2. What a Mastodon app's home timeline holds.** (a) posts and replies by people the user follows, plus posts in
  communities they joined, each as a status by its author; (b) people only, communities left to a "list" per community.
  Recommendation: (a), so the timeline matches PieFed's own home feed.
  **Ruled 2026-11-07: (b) people only.** Home holds posts and replies by accounts the user follows; each community the
  user joined is a Mastodon list (`/api/v1/lists`, `/api/v1/timelines/list/:id`), so communities stay reachable
  without turning the person-centred home timeline into a forum feed.
- **M3. How a titled community post shows as a status.** Mastodon has no titles. Recommendation: the title in bold as
  the first line, then the body, then the link, the community as a mention (`@apps@piefed.test`) so a reply stays in
  that community. This is how Mastodon renders Lemmy posts today, which its users know.
  **Ruled 2026-11-07: as recommended** (bold title, body, link, the community as a mention).
- **M4. Where a status written in a Mastodon app goes.** (a) the user's microblogs (the local `microblogs`
  community), as a title-less post; (b) a community when the status mentions one, else microblogs. Recommendation:
  (b), which is what a Mastodon user federating to Lemmy already does.
  **Ruled 2026-11-07: (b)**: a status mentioning a community is a post there (title derived as for an inbound Mastodon
  note), otherwise a title-less post in the user's microblogs.
- **M5. Votes.** Favourite = upvote, unfavourite = remove the vote; downvotes have no Mastodon form and are not shown.
  Boost = PieFed's boost (Announce). Agree?
  **Ruled 2026-11-07: agreed** (favourite = upvote, `favourites_count` = upvotes, downvotes not shown, boost = boost).
- **M6. Tokens.** Never expiring unless revoked (as Mastodon, which apps assume), listed and revocable in settings.
  Or a lifetime (e.g. a year) that apps then hit as a sudden logout. Recommendation: never expiring, revocable.
  **Ruled 2026-11-07: never expiring**, revoked by the user (settings lists authorised apps), a password change, a ban
  or the account's deletion.
- **M7. Pixelfed's own app.** Accept that it may need Pixelfed-only routes (phase 4 spike), or take PixelDroid and
  Fedilab as the Pixelfed apps and leave the official one `unsupported`?
  **Ruled 2026-11-07: spike, then build what it needs**: after phases 1-3 the app runs in the harness, its
  Pixelfed-only calls are listed and built, with per-client identity (as for Jerboa, plan D3) if it gates on the
  software name.
- **M8. Order.** Phase 1 (login) alone first, merged and harness-proved, then 2, then 3, each its own branch, as the
  native-federation steps were. Agree?
  **Ruled 2026-11-07: one phase per branch**, each merged when the harness flips its rows in two consecutive cold runs
  and the full gates pass.

## 7. Also found by the harness (not part of this API)

- **The harness runs a private instance.** A fresh site row is private (`Site.private_instance` defaults to true), so
  every logged-out app call gets 401 and the harness checks the logged-in path only. Apps also browse a public instance
  logged out (Voyager, Thunder, Summit open on a feed). A second harness pass with the site public would cover that.
- **iOS Mlem, unverifiable here.** Mlem tries a Lemmy connection before a PieFed one, and PieFed's `/api/v3/site`
  stub (upstream's, for Lemmy's instance crawlers) answers a full Lemmy site document. If Mlem decodes it as Lemmy, it
  logs in with `/api/v3/user/login`, which 404s. iOS cannot run in the harness; worth a manual check with Mlem before
  touching the stub, which crawlers rely on.

## 8. The whole API (completion, 2026-11-30)

Of the 210 operations in abraham/mastodon-openapi 5.0, 200 are served; the 10 `/api/v1/streaming/*` operations are
not (below). Each new route reuses the code the web's page or the alpha API runs, with that page's permission check
(moved into a function both call where the web did it inline), its rate limit, and its openness on a private instance.
Ids, errors and paging follow §3 and the earlier phases: status ids are the snowflakes of `app.mastodon.ids`; a
refusal is `{"error": ...}` with Mastodon's status (404 `Record not found` for anything the viewer may not see, one
answer for absent and hidden, 422 `Validation failed: ...` for a write refused, 403 for a scope or a permission); lists
are paged by a Link header that apps follow as given.

### 8.1 Served, and how each maps

- **Bookmarks, favourites, blocks, domain blocks** (`app/mastodon/saved.py`): bookmarks are PieFed's bookmarks of posts
  and comments; favourites are the person's upvotes (M5); blocks their account blocks. A Mastodon domain block blocks a
  whole server, which is PieFed's instance block (the web's and the alpha API's `block_remote_instance`), not its block
  of a link domain; a domain this instance has never met is refused (422), one's own instance is refused as the web
  refuses it, and unblocking a domain not blocked answers `{}`. Lists are paged by when each thing was kept
  (`app/mastodon/keyed.py`: a cursor of digits naming the marker), and leave out a status the viewer may no longer
  read or an account or server hidden on this domain. The Relationship now says `domain_blocking` and carries the
  viewer's `note`.
- **Notifications** (`notifications.py`, `grouped.py`): one notification by id; `dismiss` deletes it as the web's
  delete does (`app.shared.user.delete_notifications`, which the web now calls), keeping the unread count; `clear`
  deletes every notification an app is shown (the kinds with a Mastodon form) and leaves the others (bans, reports,
  moderation) for the web's page. `unread_count` (v1 and v2) counts unread ones an app would be shown, by PieFed's own
  read mark (no Mastodon marker is kept), to `limit` (100, at most 1000). v2's grouped notifications are v1's, each
  its own group `ungrouped-<id>`: Mastodon groups favourites, boosts and follows, and PieFed notifies only follows of
  those, so an app shows the same list. A group, its accounts and its dismissal follow from the key.
- **Statuses** (`status_extras.py`): several by `id[]` (those the viewer may read, in order); `favourited_by` lists the
  upvoters to whoever the web's voting activity page shows them (the community's moderators, staff who moderate every
  community) and refuses anyone else 403, as that page does; `reblogged_by` lists boosters to anyone who may read the
  post (a boost is a public Announce); `history` is the one version PieFed keeps (no earlier versions are stored);
  `quotes` are the posts and comments quoting it that the viewer may read; `translate` goes through the translator the
  web's translate buttons use (`TRANSLATE_ENDPOINT`, `app.post.routes.translated`, which the web now calls), and the
  instance documents now say `translation.enabled` when one is set up.
- **Scheduled statuses** (`scheduled.py`): PieFed's scheduled posts. `scheduled_at` on `POST /api/v1/statuses` makes
  one (UTC, at least five minutes ahead, as Mastodon requires) and answers a ScheduledStatus; a reply or a direct
  status is not scheduled (422), since PieFed schedules posts alone. Listing, rescheduling (the alpha API's edit, the
  instant kept in the author's timezone) and cancelling (the shared delete) reach only the person's own.
- **Accounts** (`accounts.py`, `routes.py`): sign-up is the web form's rules through the alpha API's registration
  (`register_user_from_api`), with the app's own token, open on a private instance as the web form is, at the web
  form's rate (300 a day and 10 in 5 minutes per address); `agreement` must be true. A token comes back only for an
  account that may sign in at once; one whose address must be checked, whose application waits for an admin, or that
  is banned is made and answered 403 with Mastodon's reason (`Your login is missing a confirmed e-mail address`,
  `... is currently pending approval`, `... is currently disabled`) and no token. `emails/confirmations` takes the own
  token of an account whose address has gone unchecked and sends the check again (the web's resend page's code,
  `resend_verification`), at the web's rate, and does nothing else for it. The profile (Mastodon 4.5's `/api/v1/profile`) reads and edits what update_credentials does; removing the avatar
  or banner is the profile page's remove (`remove_avatar_of`, `remove_cover_of`, which the web now calls). A note on an
  account is the web's note on a profile. `/oauth/userinfo` gives OpenID Connect's claims to a `profile` token.
- **The instance** (`about.py`): `extended_description` is the about page's text (its CMS page, else the domain's about
  text); `privacy_policy` the privacy page's (its CMS page, else the shipped one); both, and the terms, are open on a
  private instance as their web pages are, and a members-only CMS page is answered to a signed-in person alone.
  `terms_of_service` is the terms URL the sign-up form links. `peers` are the servers met and not lost (none banned,
  none local-only); `activity` twelve weeks of local statuses, sign-ups and logins; `translation_languages` the
  translator's pairs. A time PieFed does not keep is the epoch, as the announcement's.
- **Discovery** (`discover.py`, `timelines.py`, `chats.py`): `directory` is the web's people page's list
  (`app.reads.users.directory_people`, which the page now calls), `local` this server's, `order=new` newest first;
  `timelines/link` the posts linking a URL that All shows; `timelines/direct` the person's chat messages as direct
  statuses; `/api/oembed` a post's oEmbed as the web's oembed link answers it (`app.post.routes.oembed_document`), for
  a URL naming a post on this domain, with that link's checks and rate.
- **Media**: `DELETE /api/v1/media/:id` deletes the person's own upload, as the web's media library does, whether or
  not a post shows it (Mastodon refuses an attached one; the web does not).

### 8.2 Bugs found and fixed

- `scheduled_at` on a new status was ignored: the status was published at once.
- `update_credentials` ignored `locked` (an app's "approve followers" switch changed nothing), and its `indexable` was
  not carried to the person's posts, which keep their own copy, as the settings page carries it
  (`app.user.profile_text.set_indexable`, which the settings page now calls).
- The Relationship always said `domain_blocking: false` and `note: ""`.
- The instance documents said `translation.enabled: false` with a translator set up.
- Security: a post not yet published (scheduled, a draft, held for review) was readable by anyone through the API by
  its status id (`readable` asked nothing of a post's status): one status, its thread, several at once, and the
  actions, replies and lists that take an id. It predates this branch (`GET /api/v1/statuses/:id` and `/context` had
  it). `readable` now refuses it but to its author, its community's moderators and staff who moderate every
  community, as its web page does; PeerTube's and gpodder's reads, which ask `readable` too, are fixed with it.
- Security: an OAuth token acted for an account the web login refuses because it has not finished joining: a paid
  domain's unpaid sign-up (`registration_pending_since`) or an application not yet approved. `usable_user` now
  refuses both, for every token however it was made (with the unverified, banned and deleted it refused already).

### 8.3 What PieFed has no form of, answered as Mastodon answers

Endorsements, followed and featured hashtags, `remove_from_followers` and the conversation mute were in this table
until rulings R3, R4 and R7 (2026-11-30) built them: spec 2026-11-30-peertube-pixelfed-completion §12.

| Endpoint | Answer | Why |
|---|---|---|
| `POST /api/v1/lists`, `PUT`/`DELETE /api/v1/lists/:id`, `POST`/`DELETE /api/v1/lists/:id/accounts` | 422 (404 for a list that is not one) | A list is a community the person joined (M2): join or leave the community |
| `GET /api/v1/lists/:id/accounts`, `GET /api/v1/accounts/:id/lists` | `[]` | A community's list holds no accounts |
| `POST /api/v1/statuses/:id/pin` | 422; the status when its moderators pinned it | Nothing is pinned to a profile; a community's pin shows as `pinned` |
| `POST /api/v1/statuses/:id/unpin` | the status; 422 when its moderators pinned it | Only they unpin it |
| `POST /api/v1/statuses/:id/quotes/:id/revoke`, `PUT /api/v1/statuses/:id/interaction_policy` | 422 | No quote is revoked, no quote policy kept |
| `POST /api/v1/statuses/:id/translate` without a translator, or when it fails | 503 | Translation unavailable |
| `POST /api/v1/statuses/:id/translate` of a followers-only or direct status | 403 | As Mastodon |
| `GET /api/v1/suggestions` | `[]` | Nobody is suggested (as v2) |
| `DELETE /api/v1/suggestions/:id` | `{}` | Not suggested, which nobody is |
| `GET /api/v1/notifications/requests` | `[]` | Nothing is filtered into requests |
| `GET /api/v1/notifications/requests/merged` | `{"merged": true}` | Nothing waits to merge |
| `GET /api/v1/notifications/requests/:id`, `POST .../:id/accept`, `.../:id/dismiss` | 404 | None exists |
| `POST /api/v1/notifications/requests/accept`, `/dismiss` | `{}` | Mastodon passes over ids that name none |
| `PATCH /api/v2/notifications/policy` | the policy when every value asked is `accept`; else 422 | Every kind is accepted, the one policy there is |
| `GET /api/v1/accounts/:id/collections`, `/in_collections` | `{"collections": []}` | No collections (4.6) |
| `POST /api/v1/collections` | 422 | As above |
| `GET`/`PATCH`/`DELETE /api/v1/collections/:id`, its items and revoke | 404 | None exists |
| `GET /api/v1/annual_reports` | empty | No annual report is made |
| `GET /api/v1/annual_reports/:year`, `POST .../read` | 404 | As above |
| `GET /api/v1/annual_reports/:year/state` | `{"state": "ineligible"}` | As above |
| `POST /api/v1/annual_reports/:year/generate` | 422 | As above |
| `GET /api/v1_alpha/async_refreshes/:id` | 404 | Nothing refreshes asynchronously |
| `PUT`/`DELETE /api/v1/announcements/:id/reactions/:name` | 422 (404 with no announcement) | The admin's banner takes no reactions |
| `GET /api/v2/filters/:id/statuses` | `[]` | Filters are keywords and hold no statuses |
| `POST /api/v2/filters/:id/statuses` | 422 | As above |
| `GET`/`DELETE /api/v2/filters/statuses/:id` | 404 | None exists |
| `GET /api/v1/instance/terms_of_service` (and `/:date`) with no terms URL set | 404 | As Mastodon with no terms; PieFed keeps no dated versions, so a date finds the one there is |

### 8.4 Streaming

Superseded by §9 (2026-11-30): served by a process of its own when the operator turns it on (`STREAMING_URL`); off,
the instance documents name no streaming URL and apps poll, as §1 intended.

A post hidden from the whole site (PeerTube's blacklist, spec 2026-11-30-peertube-pixelfed-completion §14.1) and its
comments reach no stream: the renderer asks `readable`, which asks `hidden_here`
(`tests/test_mastodon_streaming_visibility.py`).

### 8.5 For the owner

- `MASTODON_COMPAT` was raised to `4.3.0` with `api_versions` `{"mastodon": 2}` on 2026-11-30 (§10).
- Activity's `logins` count accounts last seen in a week, since PieFed keeps no record of each login: earlier weeks
  undercount.
- `emails/confirmations` does not change an unchecked account's address, which Mastodon allows and the web does not
  offer.
- Sign-up answers 403 with no token where Mastodon answers a token that waits on confirmation or approval: an app
  shows the reason and the person signs in once they may. Refusing every token of an unpaid sign-up or an unapproved
  application also applies to tokens issued before an admin moved an account back to waiting, which the web login
  refuses too.
- A community's moderators and staff read an unpublished post through the API as the web shows it them.
- Removing a follower, muting a conversation (PieFed's post notification toggle is a near fit) and following
  hashtags are refused; each would be a new feature.
- Deleting one's own media deletes it from the posts that show it, as the web's media library does; Mastodon refuses
  that.

### 8.4 The admin API (2026-11-30, `app/mastodon/admin.py`)

Mastodon's admin operations are not in abraham/mastodon-openapi's paths (its schemas are: `AdminAccount`,
`AdminReport`, `AdminDomainBlock`, `AdminDomainAllow`, which the answers follow). Each is mapped onto the PieFed admin
page that does the same, by the rule of spec 2026-11-30-peertube-pixelfed-completion §11.1: the admin scopes, the
page's permission on the row acted on, the page's code, nothing hidden here, personal data only where the web shows it.

| Endpoint | Served as | Permission |
|---|---|---|
| `GET /api/v1/admin/accounts`, `/api/v2/admin/accounts`, `GET .../:id` | the admin users page's list: local/remote, active/pending/suspended, staff, username, display name, e-mail, domain, ip (within the 'view user details' scope); disabled, silenced and sensitized list nobody | 'administer all users' |
| `POST .../:id/action` `suspend` | the profile's ban (no purge, no address ban) | the ban page's rule |
| `POST .../:id/action` `none` with `report_id` | the queue's resolve of that report | 'administer all users' |
| `POST .../:id/unsuspend` | the profile's unban | 'ban users' |
| `POST .../:id/approve`, `/reject` | the registration queue's approve and deny | 'approve registrations' |
| `DELETE .../:id` | the users page's delete, of a suspended account (O16) | 'administer all users' (RB6) |
| `POST .../:id/enable`, `unsilence`, `unsensitive` | the account as it is: PieFed never puts one in those states | 'administer all users' |
| `GET /api/v1/admin/reports`, `GET .../:id`, `POST .../:id/resolve` | the reports queue (open, or `resolved`: resolved and ignored), its resolve; `account_id` and `target_account_id` resolve through `account_named` | 'administer all users' |
| `GET/POST /api/v1/admin/domain_blocks`, `GET/PUT/DELETE .../:id` | the federation page's blocklist (`sync_blocklist`): a suspension with one public reason | 'change instance settings' |
| `GET/POST /api/v1/admin/domain_allows`, `GET/DELETE .../:id` | the federation page's allowlist (`sync_allowlist`) | 'change instance settings' |

### 8.4.1 Built since (owner instruction 2026-11-30, `feat/api-gaps`)

What the paragraph above once refused is now served:

| Endpoint | Served as | Permission |
|---|---|---|
| `POST .../:id/action` `disable`, `silence`, `sensitive`; `enable`, `unsilence`, `unsensitive` | `app.shared.account_state`, also the admin edit page's "Login disabled" and "Mark everything they post sensitive"; silencing is the page's ban posts and ban comments together | 'administer all users' on the account (RB6: only an admin on an admin; never oneself or the first account) |
| `POST .../:id/action` `none` with `text` | a warning (`account_warning`), told to a local account, which reads its own at `/user/warnings`; every action is kept as one | as above |
| `POST /api/v1/admin/reports/:id/reopen`, `assign_to_self`, `unassign` | `app.shared.report.reopen_report`, `assign_report` (`report.assigned_account_id`); the queue's Reopen, Take on, Give up | 'administer all users' on the report |
| `ip_blocks`, `email_domain_blocks`, `canonical_email_blocks` (list, one, create, delete; an IP block's comment updated; `canonical_email_blocks/test`) | `app.shared.sign_up_blocks` and the admin's Sign-up blocks page: IP bans (one address, `no_access`, no expiry), e-mail domain blocks (the domain and those under it) and address blocks (Mastodon's canonical SHA-256 digest) | 'manage blocklists' (instance-wide) |
| `POST /api/v1/admin/measures`, `dimensions`, `retention` | `app.mastodon.admin_metrics`, from PieFed's rows | the users page's for accounts and reports, the instances page's for an instance, the site's figures and servers |
| `GET /api/v1/admin/trends/tags`, `statuses`, `links` (and the public `/api/v1/trends/*`) | `app.reads.trends`: the week's readable posts by score, the hashtags and links the most authors used | 'administer all users' |

Effects: a disabled login signs in nowhere (web, every API login, connected accounts), its tokens and JWTs stop and its
web session ends; a sensitized account's posts, made here or arriving, are NSFW. A blocked address or domain is refused
at sign-up, at an address change and at sign-in, and ends a live session and token, as a ban does (never the first
account); addresses are matched in one stored normal form (`user.email_domain`, `user.email_canonical_hash`,
`ip_ban.ip`; app.email_address, IDNA2008, a deviation character refused at sign-up). A block that would shut out an
account the person may not act on (an admin, the first account, a role holder but for an admin acting) is refused. An
IP ban a user ban made (`ip_ban.source`) is lifted only with 'ban users'.

Still refused: trend review (`approve`, `reject`: PieFed reviews no trends; a banned hashtag never trends), IP blocks
of a range or with another severity or an expiry, e-mail domain blocks that admit with approval, and a warning to a
remote account (none federates). Dimensions PieFed keeps nothing for (`sources`) are left out.

Measures, for the owner: `active_users` counts each account on the day it was last seen (no record of each visit);
`resolved_reports` count by `report.updated`, stamped at resolution from now on; `retention` counts a cohort's
accounts last seen on or after each period.

## 9. Streaming (2026-11-30, owner instruction: serve `/api/v1/streaming`)

Replaces §8.4: the ten `/api/v1/streaming/*` operations and the WebSocket endpoint are served, by a process of their
own, when the operator turns streaming on. Off (the default), nothing changes: the instance documents name no
streaming URL and apps poll, as before.

### 9.1 Where it runs: a separate ASGI process, not gunicorn

The web app is gunicorn with `gthread` workers, two threads each (`gunicorn.conf.py`): a stream held open in a worker
holds one of its two threads for as long as the app stays open, so a handful of phones would starve the site. Flask-Sock
or gevent/eventlet inside gunicorn would change the worker model of the whole site for one feature. PieFed already runs
one small async process beside gunicorn, `piefednotifs` (`fastapi_server.py`, uvicorn, fed by Redis pub/sub), for the
web's own server-sent events; Mastodon streaming follows that model as a second one, `streaming`, because unlike
`piefednotifs` it must run PieFed's own code (tokens, visibility, serialisers) and so imports the Flask app, which
`piefednotifs` deliberately does not.

- **Process.** `uvicorn --factory app.mastodon.streaming.asgi:create` (`entrypoint_streaming.sh`, port 4000), a
  Starlette app. One event loop holds every connection; nothing in gunicorn changes.
- **Blocking work.** Authentication, the visibility checks and rendering are PieFed's synchronous code (SQLAlchemy).
  They run in a bounded thread pool (`STREAMING_THREADS`, default 4), each call in its own app and request context for
  the connection's domain, so the process holds at most that many database connections.
- **Feed.** Redis pub/sub, channel `mastodon_streaming`. A message names what happened by id only (no content, no
  recipient list beyond a notification's own person); every payload is rendered per viewer in the streaming process,
  so Redis never carries what a viewer may not read.
- **Transports.** WebSocket at `/api/v1/streaming` (most apps: Elk, Phanpy, Ice Cubes, Ivory, Tusky, Mastodon's own),
  with `subscribe`/`unsubscribe` messages and an initial `stream` query parameter; and server-sent events at
  `/api/v1/streaming/<stream>` (the ten operations, `health` included).

### 9.2 What publishes, and from where

Each event is published after the transaction that made it commits, by whichever process made it (gunicorn, Celery),
and only when streaming is on; a Redis failure is logged and never fails the write.

| Event | Published from | Redis message |
|---|---|---|
| a post published | `app.connections.dispatch.post_published` (every local publication: the web and API create, a draft or scheduled post going out, media finishing), and `post_stored_hooks` (an incoming post, final; a backfill is not new and is not streamed) | `{"event": "status", "kind": "post", "id": N}` |
| a comment | an ORM listener on new `PostReply` rows (every path: web, alpha API, Mastodon API, inbox) | `{"event": "status", "kind": "reply", "id": N}` |
| an edit | an ORM listener on `edited_at` changing on an existing post or comment | `{"event": "edit", ...}` |
| a deletion | an ORM listener on `deleted` turning true, or the row deleted | `{"event": "delete", "status_id": "<snowflake>"}` |
| a notification | an ORM listener on new `Notification` rows of a kind apps are shown (as Web Push's, `app.push_delivery`) | `{"event": "notification", "user_id": U, "id": N}` |
| a chat message | an ORM listener on new `ChatMessage` rows | `{"event": "chat", "id": N}` |

### 9.3 Streams and events

| Operation (SSE path) | WebSocket `stream` | Events | Who gets an event |
|---|---|---|---|
| `health` | (none) | `OK` | anyone |
| `user` | `user` | `update`, `status.update`, `delete`, `notification` | a status the home timeline (`/api/v1/timelines/home`) would list; a notification `/api/v1/notifications` would list |
| `user/notification` | `user:notification` | `notification` | as above, notifications only |
| `public` (`only_media`) | `public`, `public:media` | `update`, `status.update`, `delete` | a status `/api/v1/timelines/public` would list |
| `public/local` | `public:local`, `public:local:media` | as public | as `/api/v1/timelines/public?local=true` |
| `public/remote` | `public:remote`, `public:remote:media` | as public | as `/api/v1/timelines/public?remote=true` |
| `hashtag?tag=` | `hashtag` | as public | as `/api/v1/timelines/tag/:tag` |
| `hashtag/local?tag=` | `hashtag:local` | as public | as `/api/v1/timelines/tag/:tag?local=true` |
| `list?list=` | `list` | as public | as `/api/v1/timelines/list/:id`: a community the viewer joined (M2) |
| `direct` | `direct` | `conversation` | a chat message's conversation as `/api/v1/conversations` lists it, to each member it is listed for |

Messages are Mastodon's: over WebSocket `{"stream": ["hashtag", "tag"], "event": "update", "payload": "<JSON>"}`
(`delete`'s payload is the bare status id), over SSE `event: update` and `data: <JSON>`.

### 9.4 Visibility: an event reaches only a viewer who could read it through REST

The guarantee holds by construction: the stream asks the REST read itself. Each timeline's query is built by one
function the REST route and the stream share (`app.mastodon.timelines`: `public_sources`, `tag_sources`,
`home_sources`, `list_sources`); for a new status the stream takes that query narrowed to the one row, then
`readable()`, then renders it with the same `Page` serialiser, inside a request context for the connection's domain
with `g.oauth_user` set, as a request to the route would. So every rule the REST read applies is applied:
`readable()` (deleted, `hidden_here`, unpublished refused but to its author and moderators, private communities,
followers-only), the listing's blocks (people, communities, instances, domains), mutes, the microblog feed setting, and
whatever the REST read gains later. A notification passes `app.mastodon.notifications.shown` (hidden here, the author
muted with notifications, the subject no longer readable), the gate the list and Web Push share; a chat message
`readable_chat` and the conversations list's query.

- Each event is checked when it is sent, not when the connection opened: a block, a mute, a leave, a ban or a
  revocation made since applies to the next event.
- The token is looked up again at every event (unrevoked, `tokens.usable_token`: `usable_user`, no password change
  since); a token no longer usable closes the connection. A sweep each minute does the same for idle connections.
- `delete` carries only an id, but goes only to connections that were sent that status's `update` (each connection
  remembers its last 1000), so a delete tells nobody of a status they were never shown. An app that loaded the status
  over REST before connecting drops it at its next refresh, as without streaming.
- Keyword filters: the stream's statuses are the REST timeline's statuses, so they carry what REST's carry.

Tests (`tests/test_mastodon_streaming_visibility.py`) prove it per stream: for each stream type and each reason a
viewer may not read a status (deleted, unpublished, private community, followers-only, an author or community or
instance blocked, a muted author, hidden on this domain, a revoked token, a banned or unapproved account), the event
reaches the viewer exactly when the REST read lists the status; the REST answer is asked in the same test.

### 9.5 Authentication and scopes

The access token is taken, as Mastodon takes it, from `Authorization: Bearer`, the `access_token` query parameter, or
`Sec-WebSocket-Protocol` (echoed back as the accepted subprotocol). Tokens are found on the connection's domain only
(the Host header's storefront, as every API call; an unregistered host is refused, 421 as the web refuses it).

Every stream needs a person's token, public ones included, as Mastodon's streaming server asks (a token for every
channel); nobody and an app's own token are refused at the handshake. Beyond Mastodon's rule this is what lets the
process share out its capacity per person and per address (§9.6): an anonymous client could otherwise hold
connections no cap names.

| Stream | Scope (`read` covers each) |
|---|---|
| public, hashtag | `read:statuses`, as their REST reads |
| user | `read:statuses`; its notifications also need `read:notifications` |
| user:notification | `read:notifications` |
| list | `read:lists`, as `/api/v1/timelines/list/:id` |
| direct | `read:statuses`, as `/api/v1/conversations` |

Refusals are Mastodon's: 401 `{"error": ...}` for a missing, invalid or insufficient token (a WebSocket handshake is
refused with that HTTP answer), 400 for a missing `tag` or `list`, 404 for an unknown stream; over an open WebSocket a
refused `subscribe` answers `{"error": ..., "status": N}` and the connection stays.

### 9.6 Resources

Every queue is bounded and every wait has an end:

- **Per address, per person, in all:** at most `STREAMING_MAX_PER_IP` connections from one client address (default
  16), `STREAMING_MAX_PER_USER` for one person (default 8), and `STREAMING_MAX_CONNECTIONS` in all (default 2000);
  over the first two 429, over the total 503, and no connection. The address is the peer's own unless the peer is a
  trusted proxy (`STREAMING_TRUSTED_PROXIES`, loopback by default): then `TRUSTED_CLIENT_IP_HEADER` when set (as the
  web app's `app.get_ip_address`), else the right-most `X-Forwarded-For` entry that is not itself a trusted proxy.
  The process listens on 127.0.0.1 unless `STREAMING_HOST` says otherwise, for the proxy alone. So one client cannot fill the total and leave every account a 503,
  whatever accounts it holds; and with a person's token required for every stream there are no anonymous
  connections to cap separately or to give a lifetime (S2).
- **Per connection:** an outbound queue of `STREAMING_QUEUE` messages (default 100). A consumer that falls that far
  behind is dropped (WebSocket close 1013, SSE stream ended); the app reconnects and catches up over REST, as Mastodon's
  apps do.
- **Intake:** a backlog of `STREAMING_BACKLOG` events (default 1000) waiting to be checked; past it an event is dropped
  and logged rather than queued without end.
- **Heartbeat:** every 15 seconds, `:thump` on SSE; WebSocket pings from uvicorn (`--ws-ping-interval 20
  --ws-ping-timeout 20`), which drop a peer that stops answering.
- **Idle:** a WebSocket subscribed to nothing for `STREAMING_IDLE_SECONDS` (default 300) is closed (1000); a client
  message is at most 4 KiB (`--ws-max-size`) and at most 32 subscriptions are held per connection.
- **Ordering:** events are checked one at a time, in the order Redis delivers them, each fanned out over the thread pool
  by viewer, so a connection sees `update` before the `delete` of the same status.

The clock, the pub/sub feed and the thread pool are injected, so the tests drive heartbeats, idle timeouts, slow
consumers and event order without real time or a real Redis.

### 9.7 Configuration and what an operator adds

- `STREAMING_URL`: empty (the default) is off. Otherwise the base URL apps connect to, e.g. `wss://piefed.example`;
  `{domain}` in it is replaced by each domain's own name (`wss://{domain}`), for a site with several domains. The
  instance documents then name it (v1 `urls.streaming_api`, v2 `configuration.urls.streaming`) on clearnet domains;
  an onion domain names none and is not served (as Web Push, clearnet only).
- The process: compose's `streaming` service (`entrypoint_streaming.sh`), or `uvicorn --factory
  app.mastodon.streaming.asgi:create --host 0.0.0.0 --port 4000 --ws-ping-interval 20 --ws-ping-timeout 20
  --ws-max-size 4096` under any supervisor, with the same environment as the web app.
- The reverse proxy: `/api/v1/streaming` and everything under it to that process, with WebSocket upgrade and no
  response buffering (the repo's Caddyfile does this; INSTALL.md has nginx's).
- Without the process, leave `STREAMING_URL` empty: apps poll.

### 9.8 Owner decisions (made conservatively, 2026-11-30)

- **S1.** A separate process, not gunicorn (§9.1).
- **S2.** Every stream needs a person's token, public ones included, as Mastodon's streaming server asks. First
  built open to nobody on a public instance (as the public REST reads are); a review found that one client could
  then fill the process with anonymous streams, capped only by the total, and leave every account a 503
  (§9.9). A token per stream, the per-address cap and the per-person cap close that.
- **S3.** Scopes are the REST read's (§9.5): `list` needs `read:lists` where Mastodon asks only `read:statuses`.
- **S4.** `delete` only to connections that were sent the status (§9.4).
- **S5.** Not on onion domains.
- **S6.** A slow consumer is dropped and an event past the backlog is dropped, never queued without bound.
- **S7.** Not sent: `filters_changed`, `announcement*`, `notifications_merged`, `encrypted_message` (PieFed has no
  counterpart that changes live), and `status.update` for a chat message (chats are edited only on the web).

### 9.9 Bugs found and fixed

- Security (review, 2026-11-30): anonymous public streams were capped only by `STREAMING_MAX_CONNECTIONS`, so one
  client could open them until the total was full and every signed-in person was refused 503. Every stream now
  needs a person's token (S2, Mastodon's rule), and connections are capped per client address
  (`STREAMING_MAX_PER_IP`) as well as per person.
- Security (review, 2026-11-30): that address was read from `X-Forwarded-For` whoever sent it, so a client reaching
  the port directly could name any address and step round the cap. The header is now believed only from a trusted
  proxy (`STREAMING_TRUSTED_PROXIES`, loopback by default), through a chain its right-most untrusted hop, and the
  process binds to 127.0.0.1 by default.
- The tag timeline ignored `local` and `remote` (`/api/v1/timelines/tag/:tag?local=true` listed every server's
  posts); it now narrows as the public timeline does, which `hashtag:local` needs.

### 9.10 Open items

- **Fixed 2026-12-02 (`fix/home-blocked-followed`): the home timeline listed the posts of a person the viewer follows
  and had also blocked, and the `user` stream delivered them, as it mirrors home.** The shared post listing
  (`app.reads.posts`) treated a set of authors (`person_ids`, the home timeline's) as a profile, which is shown with
  no block on its author. A set of authors now leaves out the people the viewer blocked; a single author's profile
  still shows. Comments were already filtered (`comment_listing`), and so was an instance the viewer blocked, and a
  muted person. The same rule now holds for boosts in the web home's Subscribed feed (`FOLLOWED_BOOSTER_SQL`: a
  booster the viewer blocked, or one on an instance they blocked or that banned them, brings no post; another
  followed booster still does) and in Microblog mode's Following (a booster on a blocked instance). Tests:
  `tests/test_mastodon_timelines.py`, `tests/test_mastodon_streaming_visibility.py` (the `user` stream's exemption for
  a blocked author is gone), `tests/test_subscribed_feed_microblogs.py`, `tests/test_reads_timeline.py`.

## 10. The Mastodon version PieFed reports (2026-11-30)

`MASTODON_COMPAT` is raised from `4.0.0` to `4.3.0`, and `/api/v2/instance` gains `api_versions: {"mastodon": 2}`,
4.3.0's own pair. The `(compatible; PieFed x.y)` suffix stays. Chosen from the public source of the apps (read, never
run): Tusky, Mastodon's Android and iOS apps, Moshidon, Fedilab, Ice Cubes, Elk (masto.js), Phanpy and Pixelfed's app;
Ivory is closed source.

### 10.1 What apps turn on, by version and API level

| Gate | Feature | What PieFed must serve | Apps | Served |
|---|---|---|---|---|
| version ≥ 3.5 | edit | `PUT /api/v1/statuses/:id`, `/source`, `/history` | Ice Cubes | yes |
| version ≥ 4.0 | filters v2 | `/api/v2/filters`, keywords, and each status's `filtered` | Ice Cubes (and every app that reads `filtered`: Tusky, Elk, Mastodon's) | yes, `filtered` fixed (§10.3) |
| version ≥ 4.1 | edit a picture's alt text in an edit | `media_attributes[]` on `PUT /api/v1/statuses/:id` | Ice Cubes | yes, fixed (§10.3) |
| version ≥ 4.2 | exclusive lists | `exclusive` on lists | Phanpy (only when nodeinfo says mastodon; PieFed's says piefed) | not asked |
| version ≥ 4.3 | grouped notifications, notification policy, link timeline | `/api/v2/notifications` (+ `/:group_key`, accounts, dismiss, unread_count), `/api/v2/notifications/policy`, `/api/v1/notifications/requests`, `/api/v1/timelines/link` | Ice Cubes; Phanpy (mastodon nodeinfo only) | yes (§8.1, §8.3) |
| api ≥ 2 | grouped notifications | as above; none of these apps falls back to v1 on an error | Mastodon Android and iOS, Moshidon, Phanpy | yes |
| api ≥ 3 | PKCE | `code_challenge` S256 | Mastodon Android | yes (§3.1), not claimed: it also works without |
| api ≥ 5 | filter action `blur` | `filter_action: blur` | Tusky, Phanpy | accepted, but read back as `warn` (both are PieFed's one "semi-transparent") |
| api ≥ 6 (4.4) | featured accounts; quote-policy settings | endorsements; `quote_approval_policy` | Mastodon Android and iOS | endorsements yes; **quote policy no** |
| api ≥ 7 (4.5) | quote posts | `quoted_status_id`, `quote_approval_policy` on `POST /api/v1/statuses`, quote notifications | Mastodon Android/iOS, Moshidon, Ice Cubes, Phanpy | **no**: quotes are read, never written |
| api ≥ 8 | profile tabs, `/api/v1/profile` | `/api/v1/profile`, avatar/header delete | Mastodon Android and iOS | served, but past 6 |
| api ≥ 10 | collections | `/api/v1/collections` | Mastodon apps, Ice Cubes, Phanpy | no (§8.3) |
| api ≥ 12 (5.0) | home timeline filters | 5.0's exclude params | Mastodon iOS | no |

Elk, masto.js and Fedilab gate on nothing (Elk sends quote fields whatever the version; Fedilab chooses by nodeinfo's
software); Pixelfed's app requires nodeinfo's software to be pixelfed; Tusky gates only blur on the API level.

### 10.2 Why 4.3.0 and level 2, not higher

- **4.4 / level 6** turns on Mastodon iOS's quote-policy settings: a person would choose who may quote them, and
  PieFed, which keeps no such policy, would let anyone quote them anyway. A setting that silently does nothing is not
  served honestly.
- **Level 5** (blur) is in between, but a blur filter reads back as warn, and no 4.x release reported 3-5 with a 4.3
  version string; 4.3.0's own pair (4.3.0, 2) is what apps were tested against.
- **4.5 / level 7** turns on quote posting in five apps; `POST /api/v1/statuses` ignores `quoted_status_id`, so the
  quote would be lost silently.
- Everything 4.3 and level 2 turn on is served (table above), once the two fixes below are in.

### 10.3 Bugs found and fixed

- Statuses carried no `filtered`: v2 filters made in an app (since 4.0) filtered nothing in it. Each status now names
  the viewer's filters in force whose keywords it matches (`app.mastodon.filters.filter_results`); the app hides or
  warns by the filter's action and context.
- An edit ignored `media_attributes[]`, which Ice Cubes sends from 4.1 on: the picture's new description was lost.

### 10.4 For the owner

- To go to 4.4 / level 6: a quote policy (PieFed would need to keep and enforce who may quote a person).
- To go to 4.5 / level 7: quote posting from `POST /api/v1/statuses` (`quoted_status_id`) and the quote policy.
- An edit's `media_ids` (adding or removing pictures) is still ignored, as before; Ice Cubes offers it from 3.5.
