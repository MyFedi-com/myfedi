# Changes since v1.9.6

This document summarises how this fork differs from upstream PieFed `v1.9.6`, the last release merged into it. It
goes back to the tag `v1.8.10`, onto which the fork was rebased before the later releases were merged, so "since
v1.8.10" in the text below is meant as written. The file is named after the release the fork stands on, and renamed
at each merge of a newer one. It is written for two audiences: instance
operators who are upgrading, and PieFed developers reviewing the fork. The
upgrade notes come first because they are what an operator must act on.

The branch was started on `v1.7.17` and rebased onto `v1.8.10` on 2026-10-31.
Section 1.1 records what the rebase changed and 1.2 what the merge of `v1.9.6`
brought and left out; everything else describes the branch's own work, which is
the same as before them except where those two say otherwise.

Short commit hashes (8 characters) are given inline so that any claim here can
be traced to the commit that made it. Defect identifiers such as `D895`,
`R207` or `PERM-1` refer to rows in the findings register,
`docs/superpowers/specs/2026-08-25-coverage-campaign-findings.md`.

---

## 1. Overview

This body of work began as a test-coverage campaign. Writing tests against
code that had never been executed under test surfaced roughly 1,400 registered
defects, each recorded in the findings register with the evidence that
reproduced it. The campaign was followed by two days (2026-09-30 and
2026-10-01) in which the open register was worked through: every open defect
was fixed, closed as not a defect, or deferred, one commit per defect, each
with a failing test written first. Where a fix required a choice about how
PieFed should behave, that choice was put to the project owner and the owner's
ruling was implemented; none of the behaviour changes below were decided by
the implementer alone.

After the register closed (2026-10-01 to 2026-10-14), work moved to feature
and hardening tracks, each with a design spec under `docs/superpowers/specs/`:

- ActivityPub audience: followers-only posts and replies, stored, enforced on
  every surface, then accepted and created locally (`2026-10-01-activitypub-interop-design.md`).
- Content warnings, multi-image galleries and sensitive-image blur.
- Discovery of PeerTube channels and Castopod podcasts, with a proactive sync
  run by the instance actor (interop D24).
- A Live view that streams new posts into microblogs and home pages.
- ActivityPub relays.
- Microblog server views: `/c/microblogs@<host>`, listed among communities and
  joinable.
- The ActivityPub security track: LD-signature fixes, RFC 9421 signatures,
  secure mode, verified Announces, capped outbound fetches
  (`2026-10-10-ap-security-track-design.md`).
- Interop tracks C1 to C5: actor and collection completeness, quote posts,
  multi-language content, media-type objects, count-only collections.
- Fuzzing every input surface with atheris, with each finding fixed
  (`2026-10-13-fuzz-all-input-surfaces-design.md`).

This summary covers the branch up to the end of the fuzzing track
(2026-10-14). That part of the range contains 3,248 commits on top of
`v1.8.10`:

| Type | Commits |
|---|---|
| `fix` | 1,178 |
| `test` | 1,099 |
| `docs` | 702 |
| `feat` | 146 |
| `refactor` | 48 |
| `chore` | 39 |
| `security` | 12 |
| `perf` | 6 |
| other (`revert`, `build`, `deploy`, untyped) | 18 |

Before the rebase the same work was 3,250 commits on `v1.7.17`; the two that
dropped out are listed in section 1.1. The branch has since grown to
4,525 commits. Of the tracks after 2026-10-14, roles and permissions, payments,
the media cap, the client-app APIs and the work of 2026-11-12 and 2026-11-13
(below) are summarised here; onion storefronts and multi-domain storefronts,
Pixelfed and Loops interop and referral-code registration are not yet.

The client-app APIs (2026-11-07 to 2026-11-12, 233 commits after the payments
track) follow `docs/superpowers/plans/2026-11-07-api-completeness.md`, whose goal
is to serve as many fediverse client apps as PieFed can. A harness under
`interop/apps/` drives 21 third-party apps against a PieFed stack, on an Android
emulator and in browsers, and each phase was merged only when the apps it serves
logged in, read and posted there:

- An OAuth 2 authorization server for client apps (W0.2), and a shared read layer
  under `/api/alpha` that every new API reads through (W0.1).
- Mastodon's client API (W1), with Pixelfed's own routes for its official app,
  PixelDroid and Fedilab (W1.4), including direct messages and stories.
- PeerTube's API for NewPipe and PeerTube's own app, uploads included (W2).
- Lemmy's `/api/v3` for Jerboa (W3).
- gpodder.net sync for podcast apps (W4).

After the client-app APIs (2026-11-12 and 2026-11-13, 43 commits):

- Admins order the home and community sidebars' boxes and hide some, for the
  site and for each domain (`5c424327`).
- The footer's source-code, bug-report and get-involved links are set on the
  site profile, and the source link is also what nodeinfo and the Mastodon API
  report (`b65b4fd6`).
- Optional HLS copies of uploaded videos, off by default (`8e94a322`).
- Uploaded video and audio lose their metadata (position, device, date, tags, embedded cover art, and what cameras and
  editors write inside an H.264 or AV1 picture stream) before the post is published, without being encoded again. Closed
  captions, HDR hints, chapters and rotation stay. Files uploaded before this change keep theirs.
- PeerTube's My videos and video reports, for P2Play (`c9683362`).
- The app harness gives every test a clean PieFed and puts it back afterwards,
  and drives every app it lists, Moshidon and P2Play included.
- Every HTTP route is fuzzed with atheris, signed in and out, with each finding
  fixed (spec `2026-11-13-fuzz-every-route-design.md`, section 4).
- Connected accounts: members' public posts are published to their Bluesky
  accounts, Facebook Pages, Instagram and YouTube too (`5f5f2e77`, `23529744`,
  `6516ec15`, `c16d585b`).

The test suite collected 23,526 tests on 2026-10-14, 29,440 after the
rebase, 33,001 on 2026-11-12 and 33,380 on 2026-11-13.

### 1.1 The rebase onto v1.8.10

On 2026-10-31 the branch was moved from `v1.7.17` onto `v1.8.10`: its 4,143
commits were replayed one by one on top of the 395 that v1.8.10 adds, and every
conflict was resolved in the commit that met it. Every commit hash in this
document is the rebased one, except the three dropped commits named below and
the old tip: the branch as it stood before is kept as
`backup/blentz-pre-v1.8.10` (tip `77df00a8`), where those four are.

**What dropped out.** Three commits became empty and were dropped:
`3b0dd026` (upstream's own "ensure rss bot can post in mod-only communities",
already in v1.8.10), `ddc41f65` (an RSS crash on an author with no
`ap_public_url`, which v1.8.10's RSS rewrite had already removed), and
`df75c6a5` (a second copy of "init-db makes the default SiteDomain row", whose
first copy survives).

**What v1.8.10 brings that this branch now has.** Gallery posts (several
uploaded images, a composite thumbnail); reposter accounts (`User.reposter`,
`Post.from_reposter`, a per-user filter, and an unanswered bot challenge now
flags a reposter); the post approval queue (`ban_posts` holds an account's
posts for review instead of refusing them); a statistics page and per-instance
active-user counts; instance liability and defederation flags; a community's
default hashtag and posting-warning override; scheduled posts in the API; the
"Following / Everyone" choice on the microblogs community; the instance chooser
fed from the main instance list instead of fediverse.observer; one `RSSFeed`
class behind every RSS feed (items carry `media:content`, newest first, cached
by posting rate, channel language dropped); a votes "spicy score" that
amplifies early votes in the ranking only, the stored score counting each vote
once; native AVIF in Pillow, so `pillow-avif-plugin` is gone.

**Where the branch's work was moved onto v1.8.10's.** Where v1.8.10 rewrote
code the branch had changed, the branch's change was applied to the new code
rather than restoring the old:

- RSS: the content-warning, podcast (Podcasting 2.0), storefront, branding and
  XML-safety changes are now in `app/rss_extras.py`'s `RSSFeed`, which gained
  `language=` and `podcast=` arguments, and each feed route builds its links on
  the visitor's storefront. The domain feed still gives one entry per URL.
- `update_post_from_activity` keeps v1.8.10's `try ... except
  LockNotOwnedError` wrapper and 120 s lock; the body is the branch's. A reply's
  Update lock takes the same timeouts (D249's ruling).
- Community deletion runs in v1.8.10's `delete_community_task`, which also
  forgets a synced community (interop D24).
- `get_emoji_replacements`, the instance chooser, the community feed, the
  community and user actor documents and the API's `user_view` took v1.8.10's
  new fields and filters on top of the branch's fixes.
- v1.8.10's gallery uploads go through the branch's `store_post_image`, so they
  get the type check, metadata stripping, SVG refusal, blocked-image check and
  the uploader's domain; the composite thumbnail is stored on the post's
  domain.
- **One multi-image post: v1.8.10's gallery** (owner ruling 2026-11-01, spec
  `docs/superpowers/specs/2026-11-01-gallery-type-design.md`, G-1 to G-8). A
  post with two or more pictures is a gallery post (type 7) everywhere: an
  incoming Pixelfed or Mastodon album, the web form and the API. The branch's
  album (an image post whose other pictures were its gallery) is gone, and its
  features moved onto the gallery: every picture federates in order as a
  Document (a WebP, AVIF or HEIC as its JPEG), the Page form adding v1.8.10's
  Link to the post; the Galleries filters, blur, content warning, teaser count
  badge, RSS `media:content` and the API's `extensions.gallery` take gallery
  posts. The web gallery form offers one slot per picture the site allows
  (`max_album_images`, default 4), each checked as an image post's is (size
  cap, chan filter) and stored by `store_post_image`; the image form takes one
  picture. The API's `gallery` is every picture, two to `max_album_images`,
  and makes the post a gallery. Migration `c3e9a7d1f5b2` converts existing
  album posts (section 2.1).

**Upstream changes kept out, or corrected.**

- *`Post.vote` and `PostReply.vote`* refuse a downvote from anyone the author
  has blocked, local author or not; v1.8.10 checks local authors only.
- *`index_rss`* stays uncached, so a private instance's check runs on every
  request; v1.8.10 re-enabled `@cache.cached`.
- *`retrieve_metadata_of_url`* stays the branch's single capped, non-redirecting
  fetch with the `<title>` fallback, now also returning `og:image`; v1.8.10's
  version returned two values on one path and three on the other.
- *An audio `Document`* (a PieFed podcast episode) is still a link post to its
  audio; v1.8.10 counted it as an image.
- *Function-level imports, `Query.get` and tuple form choices* that v1.8.10's
  new code uses were brought to the branch's rules.

**Bugs in v1.8.10 fixed after the rebase** (`9cd67edc`, after `d7e52f2c` restored the two functions the replay broke and `089750fb` dropped the `pillow_avif` imports):

- Deleting a community called `delete_community_task()` without the community
  id, and the task read `current_user`, which a Celery worker does not have.
- `/admin/activity_json` wrote a valid JSON document into the page unescaped.
- A post preview with no `type` was a 500.
- An unreadable or future `published` on an incoming post or reply was not
  caught (`ap_parse_datetime`), so the object was refused; it is now read with
  `parse_ap_published`, as the rest of the branch does.
- A nodeinfo document without `usage`, and a Lemmy site document without
  `site_view.local_site`, raised and rolled back the rest of the instance's
  refresh.
- The instance chooser raised on a list that was not a list of nodes, ending
  daily maintenance.
- Seven admin routes sent an anonymous visitor to "permission denied" instead
  of the login page (decorator order).
- The teaser's Join link posted to a GET-only URL.
- The Markdown preprocessors rewrote the inside of an HTML `<code>` block.
- An image a `ban_posts` account uploaded as media was published when it was
  ready; it is now held for review like the account's other posts.
- `tests/test_gallery_thumbnail.py` read sample photographs that are not in the
  repository, after a `chdir` out of it.

Found while covering v1.8.10's code to the floors, each fixed test-first:

- The gallery form's picture slots each demanded a CSRF token the page never
  rendered, so with CSRF on (as in production) no gallery ever validated;
  v1.8.10's `validate()` returned True whatever the fields said, which hid it
  (`2647d5df`). A gallery post's url was never stored either.
- `build_instance_list` compared versions as text, so every PieFed past 1.9
  was left out of `known_instances.json`, and one malformed entry from a peer
  stopped the list being written (`01cc77c7`).
- `/statistics` listed the onion's instance row on the clearnet, linked its
  pages to the moderation log (or to `/statistics/?page=2`), and sent a
  second, public Cache-Control on a signed-in reader's page (`2c4a355c`).
- The admin voting-pattern, downvote and post-timing views answered an
  unknown actor with an empty page or a 500, and on the clearnet showed an
  onion account and the onion authors it downvoted (`49b02c65`).
- Approving a held post re-published and re-federated a post that was
  already published or deleted, and was a 500 for a permission holder with no
  say over the community; the inline comment edit dropped its redirect and
  skipped the edit page's visibility and post checks (`f5992942`).
- A local gallery's thumbnail fetched our own uploads over HTTP (`0d7b9750`).
- A scheduled post whose author had no timezone failed through the API and
  was never published by `publish-scheduled-posts` (`900cee40`).

**Database.** v1.8.10 adds seven migrations from the same revision the
branch's start from; `b8d1e6f4` merges the two chains (section 2.1).

**Decisions taken after the rebase** (owner, 2026-11-01).

1. An incoming multi-image post is v1.8.10's gallery post, and so is a local
   one: the branch's album and v1.8.10's gallery upload are one feature (above).
2. The author-blocked-instance 401 on `post_ap`, `comment_ap`, their
   collections and the user outbox is dropped, as v1.8.10 dropped it
   (`449ffac0`), with its `Vary: User-Agent, Signature`. A public object was
   never kept from a blocked instance by it: an unsigned fetch, another
   User-Agent or a third party got round it, and the `Vary` kept every
   blocking author's objects out of shared caches. An author's instance block
   still refuses that instance's votes, replies and deliveries.

### 1.2 The merge of v1.9.6

Merged 2026-12-16, on top of v1.9.3. One migration, `f2b7d9a4c6e8`, joins the two chains; it also copies the expiry of
a ban a peer gave its own account onto the account, because an expired `instance_ban` now lifts an account's ban only
when it is an auto-ban, and marks the auto-bans made before the merge as such, so their expiry and the banning
instance's undo go on lifting them.

What operators, members and client developers will notice:

- A bearer token that is missing, invalid or no longer usable is answered **401** by the alpha API (it was 400), with
  the same message, `incorrect_login`. A wrong password at login is still a 400.
- `POST /api/alpha/user/ban` takes `expires_at`; a community ban or unban made over the API is in the modlog; modlog
  entries say whether content was removed (`remove_data`); notifications are filtered before they are paged; the site
  endpoint says whether a new account's posts need approval and whether images may be uploaded.
- `/tags/cloud` draws the tags of the last month's public posts across the site. `/favicon.ico` answers with the
  domain's own small logo.
- A member's own comments are never collapsed or hidden from them by their score thresholds. A link from Mastodon shows
  its whole address. Nested quotes close where they should, and text pasted into a quote stays in it. The filter for
  emoji applies to the comment reaction page as well.
- A wiki page is reachable only through its own community. A user name may not be the name of a blocklist.
- An actor is refreshed once at a time, unless an Update brings the new version with it.

What was left out, and why:

- Upstream's answer to forged LD signatures (rebuilding the document from the signed graph): this branch refuses a
  document its signature does not cover, and takes content from the origin. Upstream's attack cases are in
  `tests/test_ld_signature_forgery.py` and are refused. Its limit of four days on a signature without an expiry is not
  taken.
- `PRIVACY_MODE=weak`, which shows a private instance's front pages and listings to everyone.
- Sending verification and password-reset mail inside the request, the newsletter composed in Markdown, and the cached
  bot-challenge page.
- Distinct API messages when the token of a banned, deleted, unverified or pending account is refused: each stays
  `incorrect_login`.
- The lightbox library's 1.13.0 release, except its AVIF support: it writes a caption, which is an image's alt text
  and so may come from a peer, into the page as HTML.
- Storing a single line break without the two spaces that make it one in other software.

---

## 2. Upgrade notes

### 2.1 Database migrations

The branch's migrations start from `7b8bf43fa079`, the last migration of
v1.7.17. v1.8.10 added seven migrations of its own from that same revision
(instance liability and statistics, reposters, the community default hashtag
and posting-warning override, the nodeinfo index), so after the rebase there
are two chains. The merge migration `b8d1e6f4a2c7` joins them and is the
single head. None of the seven touches a column or index the branch touches.

- **From v1.8.10:** `flask db upgrade` applies the branch's chain, then the
  merge migration.
- **From a deployment of this fork made before the rebase** (database at
  `a7c2e5f9d3b1`): `flask db upgrade` applies v1.8.10's seven migrations,
  then the merge migration. Nothing of the branch's runs again.
- **Then, either way:** `c3e9a7d1f5b2` album_posts_become_galleries turns
  every image post with an album (`gallery_count > 0`) into a gallery post. A
  copy of the image's File (url, alt text, size, hash and paths, flagged as
  not written by us, so it never removes the image's files) becomes the
  picture at weight 0, ahead of the album's weights 1..; `gallery_count`
  counts it; the image stays as the thumbnail and `post.url` keeps the first
  picture. Rewrites data: those posts only. The downgrade reverses exactly the
  posts it converted.

The table lists the branch's first twenty-six migrations, which cover the
work this summary describes, in the order they apply. The branch has added
more since. Several of them rewrite data. Only the last in the table deletes
rows: it merges rows that name one IPv6 address in different spellings.

The NOT NULL migrations among the first four use a lock-friendly recipe: each adds a
`CHECK (col IS NOT NULL) NOT VALID` constraint, validates it (which scans the
table but only takes a `SHARE UPDATE EXCLUSIVE` lock, so reads and writes
continue), then sets NOT NULL without a second scan and drops the constraint.
This needs PostgreSQL 12 or later to avoid a full-table `ACCESS EXCLUSIVE`
scan. The backfill `UPDATE`s touch only rows that are actually NULL.

| Order | Revision | What it does | Rewrites data? |
|---|---|---|---|
| 1 | `9e99070afe06` backfill_reply_count_cross_posted | Fills `post.reply_count_cross_posted` from `reply_count` where it is NULL, and gives the column a server default of 0. Several code paths did `None - 1` on old rows. (`f3edf04e`) | Yes, NULL rows only |
| 2 | `c4f1a9d7e2b8` post_sort_columns_not_null | Backfills and makes NOT NULL the seven columns the post sorts page by: `sticky`, `instance_sticky`, `score`, `ranking`, `ranking_scaled`, `posted_at`, `last_active`. `posted_at` falls back to `created_at`; `last_active` falls back to the newest reply's time, then `posted_at`. Adds matching server defaults. A NULL in any of these made a post silently missing from every page of that sort. (`43a98a7f`) | Yes, NULL rows only. This is the largest migration: it scans `post` once per column |
| 3 | `1812a0b161d5` user_verified_not_null | Sets `user.verified = false` where NULL, adds a server default, and makes the column NOT NULL. A NULL user had been let through guards as if verified (D645). (`7cec275d`) | Yes, NULL rows only |
| 4 | `05ae68b2ebb9` user_unread_notifications_not_null | Sets `user.unread_notifications = 0` where NULL, adds a server default, makes it NOT NULL. Incrementing a NULL count raised `TypeError` (D274). (`f1c2a0dc`) | Yes, NULL rows only |
| 5 | `9c3e5a1d7b20` passkey_counter_reset | Sets every `passkey.counter` to 0. The stored values were invented by the old code rather than reported by authenticators; real counts are recorded from each passkey's next login (D886, D887). (`0e4f61fc`) | Yes, every passkey row. Not reversible |
| 6 | `3f8b2c6d9e41` event_more_info_url | Adds a nullable `event.more_info_url` column (R223). (`d8f7a9f5`) | No |
| 7 | `23d65cdb8207` pending_follows_are_null | In `user_follower`, outward follows stored as `is_accepted = false` that still have a matching follow request are reset to NULL (pending). Rows with no request left are genuine refusals and stay `false` (R265). (`9d488574`) | Yes, matching rows only |
| 8 | `8c1d4e7f2a90` quote_authorization | Creates the `quote_authorization` table (post, reply, quoting URI, approval time), used by `/quote_boost_auth` (R205). (`35abcf19`) | No |
| 9 | `a7e3f1c2b9d4` visibility | Adds `visibility` (NOT NULL, default `public`) to `post` and `post_reply`, each with an index. The column is instant on PostgreSQL 11+, but the indexes are built with a plain `CREATE INDEX`, which blocks writes to each table while it builds. (`5330d53c`) | No |
| 10 | `b5d2c8e1f7a3` content_warning | Adds `content_warning` to `post` and `post_reply`, and `post.gallery_count` (default 0). (`19d2d43b`, `16a784c6`) | No |
| 11 | `c6e1d9a4b7f2` discovery_entry_and_post_extensions | Creates `discovery_entry` and adds the JSON `post.extensions`. (`e90eee65`) | No |
| 12 | `d7f3a9c2e4b1` ap_activity_ids_255 | Widens `ap_create_id` and `ap_announce_id` on `post` and `post_reply` from 100 to 255 characters. (`49f3bf17`) | No |
| 13 | `e8a4c1f9d2b6` discovery_sync | Creates `discovery_sync`, the communities the instance actor keeps synced. (`0a53700f`) | No |
| 14 | `f1b7d3a8c5e2` discovery_exclusion | Creates `discovery_exclusion`, actor URLs the sync must never re-add. (`d996fc73`) | No |
| 15 | `a3c9e5f1b7d4` rerank_backfilled_posts | Recomputes `ranking` (and shifts `ranking_scaled` by the same amount) for every post whose `posted_at` is more than an hour before `created_at`, so that backfilled posts sort by when they were published. (`9cb75f3f`) | Yes, those rows. Not reversible |
| 16 | `b7e1c2d9f4a6` relays | Creates `relay` and adds a nullable `post.relay_id`. The foreign key is added `NOT VALID` and the index is built `CONCURRENTLY`, so `post` is never locked for a scan. (`95959445`, `1cb4a5a7`) | No |
| 17 | `c4a8e2f61d3b` instance_signature_format | Adds `instance.signature_format` (default `cavage`), which records whether a peer takes RFC 9421 signatures. (`c0219bec`) | No |
| 18 | `e5c1d8a2b7f9` strip_non_open_cross_posts | Removes the ids of followers-only posts from every `post.cross_posts` array, clears a followers-only post's own list, and recounts. No row is deleted. (`98a30ad3`) | Yes, matching rows. Not reversible |
| 19 | `d9f3b7a15c2e` site_require_signed_fetch | Adds `site.require_signed_fetch` (default false), the secure-mode switch. (`89cad496`) | No |
| 20 | `e2a7c4f9d1b3` report_ap_id | Adds `report.ap_id`, so an Undo of a Flag can find its report. (`47f461b2`) | No |
| 21 | `f4b8d2a6c1e7` user_outbox_indexes | Builds `(user_id, posted_at DESC NULLS LAST)` partial indexes on `post` and `post_reply` `CONCURRENTLY`. A rerun after an interruption rebuilds an invalid leftover. Needs Alembic 1.12 or later, now pinned. (`2d856085`, `64a89627`, `3016d564`) | No |
| 22 | `a7c3e9f1b5d2` quote_ap_id | Adds `quote_ap_id` to `post` and `post_reply`. (`a5651338`) | No |
| 23 | `b8e2d4f6a1c3` language_variants | Adds the JSONB `language_variants` to `post` and `post_reply`. (`521bfe91`) | No |
| 24 | `c9f3a5b7d2e4` vote_federated_like | Adds the nullable `federated_like` to `post_vote` and `post_reply_vote`. (`097ff04f`, `e9c160e9`) | No |
| 25 | `d4a8e2c6f1b9` server_view_member | Creates `server_view_member` (user, instance), the joins of microblog server views. (`2e12b601`) | No |
| 26 | `3d52b8a19cf5` ipv6_canonical_hosts | Rewrites IPv6 hosts in `domain`, `banned_instances` and `allowed_instances` to one canonical spelling (`[0:0::1]` becomes `::1`). `domain` rows that name the same address are merged into the oldest or already-canonical row: flags are OR-ed, `post_count` is summed, a posting warning is kept, and every foreign key to `domain.id` (found from the catalogue: `post`, `post_reply`, `scheduled_post`, `domain_block`) is repointed before the duplicates are deleted. A user's block of a merged row is dropped when that user already blocks the survivor. A repeated `banned_instances` or `allowed_instances` row is deleted. Hosts without a `:` are untouched. (`bf837e71`) | Yes, IPv6 host rows only. Deletes duplicates. Not reversible |
| 27 | `b4e8d2a6f1c9` role_grants | Replaces `user_role` with `role_grant` (user, role, optional domain, granted by, granted at, optional expiry), adds `role.built_in`, `role.listed_publicly`, `role.description` and `mod_log.site_domain_id`, deletes the roles "Anonymous user" and "Authenticated user", which conferred nothing, and marks the role named Admin as the built-in one. (`b0056476`) | Yes. The downgrade drops domain grants |
| 28 | `c5f9e3b7a2d1` split_permissions | Moves every role onto the finer permission catalogue so that each keeps what it could do: each old permission's rows become the permissions split from it, and the role named Staff gains what its name used to give it. Removes `change user roles`. (`ec35df1e`) | Yes, `role_permission` rows. The downgrade does not restore `change user roles` |
| 29 | `d6a1f4c8e2b3` permission_scope | Adds `role_permission.all_domains` and `role_permission_domain`, and drops `role_grant.site_domain_id`: a role granted on a domain becomes its own role limited to that domain. The role named Staff gains `administer all users` and its scopable permissions are limited to the primary domain. `site_domain.registration` values `staff` and `admin` become `closed`. | Yes. The downgrade restores Staff's reach and drops other limited permissions rather than widen them |
| 30 | `e4c8a1d7f3b6` split_moderation_permissions | Gives every role holding `moderate all communities` the new `remove and restore content` and `turn comments off`, at the same domains, so nobody loses anything. The downgrade drops both. |
| 31 | `a7d3f1c9e5b2` cms_nav_links_and_donate_page | Adds `in_header`, `in_footer` and `show_sidebar` to `cms_page`, and seeds the `/donate` page, or turns all three on for an existing one. (`aa71e0c2`) | Yes, an existing `/donate` page's three flags |
| 32 | `b2e6c4a8d1f3` payments | Creates `payment_provider`, `offer`, `offer_domain`, `member_subscription`, `payment` and `payment_event`, and adds `user.donor_until`. (`3c9ba6bc`) | No |
| 33 | `c3f7a9e1d5b8` payment_link_offers | Adds `offer.url`, an offer that links elsewhere. (`0e58d103`) | No |
| 34 | `d4a8b2f6c1e9` paid_private_domains | Adds `site_domain.login_required`, `registration_offer_id` and `lapse_grace_days`, `member_subscription.ends_at`, and `user.registration_pending_since` and `access_lapsed_at`. Every domain but the default takes `login_required` from the site's `private_instance`. (`94917dfa`) | Yes, `site_domain.login_required` |
| 35 | `e5b9c3a7d2f4` prepaid_reminders | Adds `member_subscription.reminded_at`. (`ca555b17`) | No |
| 36 | `f6c2a8e4b1d7` oauth_server | Creates `oauth_app`, `oauth_code` and `oauth_token`. Secrets and tokens are stored as SHA-256 digests. (`bd9e7096`) | No |
| 37 | `a7d3e9b2c4f1` oauth_domain | Adds `domain` to `oauth_code` and `oauth_token`: a code or token is found only on the domain it was issued on. Existing rows take the primary domain. (`ec88a532`) | Yes, existing codes and tokens |
| 38 | `b8e4f0c3d5a2` user_mute | Creates `user_mute` (muter, muted, whether notifications too, until when). (`32948b64`) | No |
| 39 | `c9f5a1d4e6b3` push_subscription | Creates `push_subscription`, a Web Push subscription per token. (`8aa72e3c`) | No |
| 40 | `d1a6b2e7f4c8` video_upload | Creates `video_upload`, a video arriving in parts through PeerTube's resumable upload. (`88bac4d8`) | No |
| 41 | `e2b7c3f9a1d5` conversation_member_state | Adds `state` (`active` or `request`), `hidden` and `muted` to `conversation_member`. Existing members are active, shown and unmuted. (`e84dc5fb`) | No |
| 42 | `f3c8d4a2b6e9` chat_message_file | Creates `chat_message_file`, a message's pictures in order. (`a22c9518`) | No |
| 43 | `a4d9e1c7b3f2` story_view_and_expiry | Creates `story_view` (who saw a story) and `story_expiry` (a story its author ended early). (`c9aadf19`) | No |
| 44 | `b7e2c9d4f1a3` gpodder_devices_and_subscriptions | Creates `gpodder_device` and `gpodder_subscription`. (`35f5053a`) | No |
| 45 | `c3f8a1e6d2b9` gpodder_episode_actions | Creates `gpodder_episode_action`. (`03f0b400`) | No |
| 46 | `e5a8c2f7b4d1` sidebar_box_order | Adds `home_sidebar` and `community_sidebar` to `site` (default empty: the boxes in their usual order) and to `domain_branding` (NULL: the site's order). (`5c424327`) | No |
| 47 | `f2b6d8a4c9e1` project_links | Adds `source_url`, `bug_report_url` and `get_involved_url` to `site`, each empty by default, which means upstream PieFed's. (`b65b4fd6`) | No |
| 48 | `d7a2c5e9f3b1` user_also_known_as | Adds `also_known_as` (account aliases, NULL by default) to `user`. | No |
| 49 | `e8b3d6a1f4c7` custom_themes | Creates `custom_theme` (a domain's own copy of a theme: name, base theme, CSS, retired) and `custom_theme_file` (its images and fonts). Both go with their domain. (`cfa0caf5`) | No |
| 50 | `f1c7a3e9d2b4` theme_code | Creates `custom_theme_template` (a custom theme's override of one app template) and adds `script`, `code_failed_template`, `code_failure` and `code_failed_at` to `custom_theme`. (`a21ccbca`) | No |
| 51 | `c4e8a2d6f1b3` site_domain_referral_codes | Adds `site_domain.referral_codes` (NOT NULL, default true): whether, in referral-code mode, a valid code opens signup on a domain whose registration is closed. True keeps every existing domain as it was. (`33812c3b`) | No |
| 48 | `d4f8a2c6e1b9` social_connections | Adds the `social_connection` and `social_crosspost` tables: members' connected accounts (tokens sealed) and each post's copies on them. (`83aa1637`) | No |
| 49 | `e6a2c9d4f8b1` connection_apps | Creates `connection_app` (a domain's own Meta, Instagram, Google and Bluesky app credentials, secrets sealed) and adds `app_domain_id` and `app_client_id` to `social_connection`: the app each connection was made with. (`a960a103`) | No |
| 50 | `f3b7d1a9c5e2` crosspost_progress | Adds `progress` (JSON) to `social_crosspost`, what a copy's sending did so far, and widens its `state` to 20 characters for `unconfirmed`. The downgrade turns unconfirmed copies into failed ones. | No |
| 51 | `a95a82e17b01` atproto_groundwork | Adds `is_identity` (one per member, a partial unique index), `import_own`, `slot_state` and `slot_pinned` to `social_connection` and marks every Bluesky connection and copy `oauth`; adds `post.requires_login` and `user.requires_login` (NOT NULL, default false); creates `atproto_record` (ATProto records that are not post copies) and `atproto_cursor` (the Jetstream position). The downgrade deletes hosted Bluesky connections. | No |
| 52 | `b4d8e2f6a913` admin_messaging | Creates `email_template` (an admin's subject and text for a built-in email), `admin_message` (a message admins write: text, audience, schedule, counts), `admin_message_pick` (the accounts one picked) and `admin_message_delivery` (each recipient, claimed before it is mailed). | No |
| 53 | `f2c6a8e1b4d7` domain_config_taglines | Adds `domain_config.taglines` (text, NULL everywhere): the modern header's taglines, one a line. The default domain's NULL or empty shows none; a sister domain's NULL shows the default domain's. The downgrade drops the column. | No |
| 54 | `a9d2e6f4c8b1` theme_modlog_links_relative | Makes stored custom theme moderation log links relative (`admin/domains/<id>/themes`); they were stored with a leading `/`, which the moderation log wrote as `//admin/…`, a link to another host. | No |
| 55 | `f3a7c1e9d5b2` custom_theme_looks | Seeds a token set (owner kind `theme`, version 1, kept in its history) for each custom theme that has none, from its base theme's shipped counterpart, or the modern defaults for `piefed` or a base without one. The downgrade removes every theme's look and its uploads' rows. | No |
| 56 | `e4b8c2d6a1f3` site_domain_is_primary | Renames `site_domain.is_default` to `is_primary`, and its one-row index `ix_site_domain_one_default` to `ix_site_domain_one_primary`: the domain the site federates as is its primary domain, and "default" names the domain the others inherit settings from. Values are kept both ways. | No |
| 57 | `b2d6f8a4c1e7` site_default_domain | Adds `site.default_domain_id` (FK `site_domain`, NULL: the primary domain is the default) and renames `ix_domain_config_first` to `ix_domain_config_default`. The downgrade refuses while another domain is the default. | No |
| 58 | `f7c3a9e5b1d4` per_domain_microblogs | Data only: gives each federating sister domain its own `microblogs` community, a copy of the primary domain's with its own id, keys, URLs, domain and instance row. Skips (and prints) a domain that already has a local community of that name of another kind; running it again changes nothing. The downgrade deletes the ones nothing was posted in and nobody joined. | No |
| 59 | `a7d3e9f1c5b8` instance_server_actor_key | Adds `instance.server_actor_id`, `server_actor_public_key` and `server_actor_key_at`: a peer server's own actor and its key, learned when it signs a fetch under secure mode. | No |
| 60 | `c3e8a1f5d9b2` delivery_count_and_alert | Creates `delivery_count` (outbound deliveries per hour, host and status, kept 21 days) and `delivery_alert` (episodes of peers refusing them). | No |
| 61 | `c8e4a2f6d1b9` calm_reading | Adds `user.home_seen_at` (nullable: when the member last opened the Community home's New list), `user.reading_style` (NOT NULL, default `standard`) and `community_member.feed_level` (NOT NULL, default 0, Front page). Applies after `f2b7d9a4c6e8`, the v1.9.6 merge. The defaults keep every member's feeds as they were. | No |
| 62 | `a3d7f2c9e1b4` member_subscription_reward_columns | Adds `member_subscription.renewal_noticed_at` (nullable: when the member was told a reward period will not follow) and `reward_stopped_at` (nullable: when the organizer reward stopped the row's renewal at its provider). Applies after `c8e4a2f6d1b9`, calm reading. Both stay NULL until the reward is turned on. | No |
| 63 | `e7b3c9a1d5f2` role_listed_on_about | Adds `role.listed_on_about` (NOT NULL, default false): whether a role's holders are named as the site's moderators on `/about` and beside the admins in the API's site document. Applies after `c4e8b2d6f1a9`. Starts true for each non-built-in role listed publicly that no subscription tier carries (the seeded Staff role among them), so a tier's badge role stops naming its subscribers as moderators. | No |
| 64 | `d4a8c2e6f1b3` cms_page_open_to_all | Adds `cms_page.open_to_all` (NOT NULL, default false): a signed-out visitor reads the page without the bot challenge, as they read the privacy page. Applies after `b8f3d6a2e9c4`. Every existing page stays behind the challenge. | No |

Downgrades remove defaults, constraints, columns and the new tables, but do
not restore the NULLs, invented counters, rankings, cross-post links or
merged host rows that the upgrades replaced; there is no record of which rows
held them. The downgrade of `3d52b8a19cf5` does nothing.

### 2.2 Configuration

New or changed settings in `env.sample`, `env.docker.sample` and `config.py`:

| Setting | Default | Effect |
|---|---|---|
| `TRUSTED_CLIENT_IP_HEADER` | empty | Where the client IP is read from for rate limiting, IP bans, the honeypot ban, geolocation and the `user.ip_address` audit column. Empty means `request.remote_addr`, which `ProxyFix(x_for=1)` already takes from the last `X-Forwarded-For` entry your proxy appended. **Behind a single Caddy or nginx proxy, leave it empty.** Behind Cloudflare or a similar CDN, set it to the CDN's header (for example `CF-Connecting-IP`), and only if clients cannot reach PieFed directly. If the header holds a list, the last entry is used. Previously PieFed read `CF-Connecting-IP` and then the *first* `X-Forwarded-For` entry, which the client controls. (`6acda199`) |
| `GEOIP_COUNTRY_DB` | empty | Path to a local country database in MaxMind's `.mmdb` format (DB-IP "IP to Country Lite" or MaxMind GeoLite2 Country), read with the `maxminddb` package. Used only to screen bitcoin checkouts (see 5, BTCPay Server). No address is sent anywhere. Empty, or a file that cannot be opened (logged once), means every payer's country is unknown. Keep the file current; both sources publish monthly. |
| `WEBHOOK_SECRET` | empty | Shared secret for the plugin `/webhook` endpoint. Empty disables the endpoint (it answers 404). When set, a request must carry it in an `X-Webhook-Secret` header (compared in constant time) or it is refused with 403. **If you use a webhook plugin, set this and configure the sender, or the plugin stops receiving calls.** `docs/PLUGINS.md` is updated to match. (R223, `5a912e27`) |
| `MAX_CONTENT_LENGTH` | `104857600` (100 MB) | Largest request body accepted, in bytes. Larger requests are refused with 413 before the body is read (a rendered page on the web, JSON under `/api/`). Image uploads are separately capped at 10 MB, so raise this only if you allow large video uploads. (`82301ada`) |
| `SKIP_RATE_LIMIT_IPS` | `127.0.0.1` | Parsing changed. It is now always a list: a comma-separated string from the environment is split and trimmed. Previously, once set from the environment it was a plain string and the membership test was a *substring* test, so `192.168.1.10` also exempted `92.168.1.1` and `2.168.1.1` from the login rate limits (D1396, `0228d697`). Existing comma-separated values keep working. |
| `redirect_policy` (admin setting, not `.env`) | `same_origin` | Stored in the `Setting` table and chosen on the admin Misc page. Controls which hosts `?next=` and `Referer` redirects may go to: `same_origin` (this server only), `trusted_servers`, `federated_servers` (known, not banned, not gone) or `all_referrers` (labelled dangerous). The default keeps the new strict behaviour. URL parsing rules do not change with the policy. (`5f531bf7`) |
| `SIG_REQUIRED_HEADERS_ENFORCE` | `0` | When `1`, an inbound HTTP signature that does not cover `(request-target)`, `host`, `date` and (on a POST) `digest` is refused. At `0` the gap is only logged as a warning. Review the warnings before turning it on. It is read in `config.py` but not listed in `env.sample`. (`d3e67c06`) |
| `CELERY_QUEUES`, `CELERY_CONCURRENCY`, `CELERY_PREFETCH_MULTIPLIER`, `CELERY_MAX_TASKS_PER_CHILD` | `celery,send`, `4`, `1`, `1000` | Read by `entrypoint_celery.sh`. **The default worker no longer consumes the `background` queue.** See 2.2.1. (`0346d103`, `05ec16c6`) |
| `INSTANCE_CHOOSER_FETCHES` | `4` | New. How many peers `refresh_instance_chooser` asks at once (at least 1). See section 6, "Instance chooser asked in parallel". |
| `VIDEO_COPY_DIR`, `VIDEO_COPY_MAX_SIDE`, `VIDEO_COPY_MAX_BYTES`, `VIDEO_COPY_KEEP_DAYS`, `VIDEO_COPY_CAP_BYTES`, `VIDEO_COPY_AT_ONCE`, `VIDEO_COPY_ADDRESS_SECONDS` | unset, `480`, `500000000`, `7`, `20000000000`, `2`, `86400` | New. Copies of other servers' videos played through the C2S API (spec `2026-12-22-c2s-video-copies-design.md` §6): where they are kept (unset: the feature is off; the app never creates it), a copy's short side in pixels, the most a fetch and a copy may be, how many days a copy is kept after its last play, the most all copies may take, how many are made at once across every worker, and how long a play address lasts (rounded up to the next whole hour). See 2.2.1. |
| `LANGUAGES` (`config.py`) | | The interface now also offers Basque, Finnish, Hindi, Italian, Korean, Polish and Russian (`15dc82fc`). |
| `require_signed_fetch` (admin Federation page) | off | Secure mode. ActivityPub GETs must be signed by an actor this instance already knows. Unsigned fetches of user, community and feed actors get a minimal document (inbox, outbox and key: Lemmy cannot parse an actor without outbox, `97ba5d56`); everything else is refused. A peer server's own actor (Lemmy's site actor, Mastodon's `/actor`) counts as a signer: on a server this instance already federates with, its key is fetched once (rate-limited per server and overall) and kept on the instance row (spec 2026-12-10-secure-mode-instance-signers-design.md). Signed answers are kept out of shared caches. (`89cad496`, `fafdac03`, `7705d2f1`) |
| `cross_origin_delete_delay` (admin Federation page) | 90 seconds | How long a moderator's Announced Delete of a post from another server waits before it is applied, unless the origin confirms the deletion first (`59a6cbec`). |
| `block_pages_dev` (admin Federation page) | on | Posts linking to a `*.pages.dev` site are refused, whether made here or received. Upstream hard-codes this rule; here an admin can turn it off. |
| `relay_retention_days` (admin Relays page) | 7 | Relayed posts that nobody here engaged with are purged after this many days (`18ee6657`). |
| `CUSTOM_THEME_MAX_FILE_BYTES`, `CUSTOM_THEME_MAX_BYTES`, `CUSTOM_THEME_MAX_FILES`, `CUSTOM_THEME_MAX_CSS_BYTES` | 2 MB, 10 MB, 50, 512 KB | Limits on a custom theme: each uploaded file, all of a theme's files together, how many files, and its stylesheet. Theme files are stored under `app/static/media/themes/`, with the other local media, so a backup of the media directory covers them. (`92f08764`, `b2d6c651`) |
| `CUSTOM_THEME_MAX_TEMPLATES`, `CUSTOM_THEME_MAX_TEMPLATE_BYTES`, `CUSTOM_THEME_MAX_SCRIPT_BYTES`, `CUSTOM_THEME_MAX_ARCHIVE_BYTES` | 100, 256 KB, 512 KB, 12 MB | Limits on theme code and archives: how many templates a theme overrides, each template, its script, and an uploaded archive. |
| `discovery_sync_per_host` (admin Discovery tab) | 0 (off) | How many of each host's top PeerTube channels and Castopod podcasts the instance actor follows and polls. Proactive sync does nothing until it is set (`cdc0ab1c`, `819fb1b4`). |
| `STATE_REDIS_URL` | `CACHE_REDIS_URL` | Where scraper bans, honeypot hits and the rate limiter's counters are kept. Set it to a Redis that does not evict when the cache does: in a capped cache Redis that evicts any key when full, a swarm of addresses evicted the bans and the sign-in limits with the cache, and a write burst got the sign-in limiter's counter refused (`OutOfMemoryError` on `/auth/login`, a 500). An onion store on the same Redis server is refused like one on `CACHE_REDIS_URL`. |
| `discovery_external_search` (admin Discovery tab) | on | Lets search include PeerTube videos from the wider network through SepiaSearch. Each viewer must still tick the option (`35b61d6c`). |
| `remote_image_cache_days` (admin Misc page) | 30 | **Now enforced.** Local copies of a remote post's images are deleted once the post arrived this many days ago, and pages load the image from its origin instead. 0 or empty keeps them forever. The column existed before but nothing read it, so an instance holding the old default of 30 starts evicting once `expire_old_media.sh` runs (see 2.2.1). (`f2182a54`) |
| `video_hls` (admin, `/admin/video_hls`, linked from Misc) | off | HLS copies of local video uploads (5). Turning it on affects new uploads only; the page has a button that makes copies for earlier videos. Turning it off stops listing the copies and keeps their files; another button deletes them all. A video's storage roughly doubles while it has them. (`8e94a322`) |
| `source_url`, `bug_report_url`, `get_involved_url` (admin site profile) | empty, meaning upstream PieFed's | The footer's AGPL source link, bug-report link and get-involved link. The source URL is also nodeinfo's repository and the Mastodon API's `source_url` (2.5). A link must be an http or https URL with a host. **An instance running modified code should set the source URL**, as the AGPL asks. (`b65b4fd6`) |
| `STREAMING_URL`, `STREAMING_TRUSTED_PROXIES`, `STREAMING_MAX_PER_IP`, `STREAMING_MAX_PER_USER`, `STREAMING_MAX_CONNECTIONS`, `STREAMING_QUEUE`, `STREAMING_BACKLOG`, `STREAMING_IDLE_SECONDS`, `STREAMING_THREADS`, `STREAMING_HOST` | empty (off); `127.0.0.1,::1`; 16; 8; 2000; 100; 1000; 300; 4; `127.0.0.1` | Mastodon's streaming API, served by a process of its own (`entrypoint_streaming.sh`, compose's `streaming`) behind the proxy's `/api/v1/streaming` route. The instance documents name the URL only while it is set. See INSTALL.md, "Mastodon streaming". |
| `oauth_admin_role` (admin Misc page) | the role named Staff | Which role an app's `admin:read` and `admin:write` scopes stand for. A person holding it (or Admin) is granted them; anyone else is told on the consent page that they are left out. A token's admin reach is that role's permissions, as the person holds them. Mastodon's, PeerTube's and Pixelfed's admin APIs use them (spec 2026-11-30-peertube-pixelfed-completion §11). (`52c495b8`) |
| `CONNECTIONS_SECRETS_KEY` | empty | Fernet key(s), newest first, comma separated, that seal members' connected-account tokens in the database (any Fernet key; `flask generate-payment-key` makes one). Empty means no service is offered. Back it up apart from the database. (`83aa1637`) |
| `BLUESKY_OAUTH_KEY` | empty | An ES256 private JWK that signs PieFed's Bluesky OAuth client assertions; `flask connections-bluesky-key` prints a new one. Bluesky also needs `SERVER_NAME` on a public domain: a Bluesky server refuses a client on `.test`, `.local`, `.localhost`, `.invalid` or `.example`. (`5f5f2e77`) |
| `BLUESKY_PLC_URL`, `BLUESKY_RESOLVER`, `BLUESKY_DEFAULT_SERVER` | `https://plc.directory`, `https://bsky.social`, `https://bsky.social` | Where Bluesky DIDs and handles resolve, and where a member who types no handle signs in. Leave them. (`5f5f2e77`) |
| `ATPROTO_PDS_URL`, `ATPROTO_PDS_ADMIN_PASSWORD` | empty | The Bluesky PDS run beside PieFed, on which members create accounts, and its admin password. Each domain offering handles needs wildcard DNS and TLS with `/.well-known/atproto-did` on `*.<domain>` sent to the PDS, and the PDS lists it in `PDS_SERVICE_HANDLE_DOMAINS`. Leave the PDS's email settings unset. |
| `ATPROTO_MAX_ACCOUNTS`, `ATPROTO_HOSTED_LIMIT` | `100`, `100` | Accounts active at once, and accounts the PDS holds at all (turned off ones count): Bluesky's relay takes 100 from a new PDS until asked for more. Past either, members wait. |
| `ATPROTO_RESERVED_LABELS` | `www,mail,smtp,imap,pop,ftp,pds,api,admin,pay,mta-sts,autoconfig,autodiscover` | First labels no member's Bluesky handle may have, since the domains already serve those hosts; a member with such a name is offered a numbered one. |
| `ATPROTO_SLOT_POLICY` | `sticky` | `sticky`: a place is kept until 90 days pass with no copy, then the account is turned off. `ranked`: the top accounts by followers keep places, recomputed daily. |
| `ATPROTO_JETSTREAM_URL`, `ATPROTO_JETSTREAM_RECHECK` | Bluesky's us-east Jetstream v2, `60` | The Jetstream `flask atproto-jetstream` follows, and how often (seconds) it looks again at who is followed. |
| `ATPROTO_BUDGET_SECOND`, `ATPROTO_BUDGET_HOUR`, `ATPROTO_BUDGET_DAY` | `40`, `2000`, `18000` | Writes the PDS makes, under the relay's 50 a second, 2,600 an hour and 21,000 a day. |
| `FACEBOOK_APP_ID`, `FACEBOOK_APP_SECRET` | empty | A Meta app with Facebook Login for Business and the Page permissions (`pages_show_list`, `pages_manage_posts`, `pages_read_engagement`), which need Meta's App Review and Business Verification before members outside the app's own roles can connect. Its redirect is `https://<SERVER_NAME>/user/settings/connections/facebook/callback`. (`23529744`) |
| `FACEBOOK_GRAPH_VERSION` | `v27.0` | The Graph API version PieFed calls; raise it when Meta retires this one. (`23529744`) |
| `INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET` | empty | Instagram Login (the Instagram app id of the Meta app), for members whose Instagram account has no Facebook Page; its redirect is `https://<SERVER_NAME>/user/settings/connections/instagram/callback`. With `FACEBOOK_APP_ID` set as well, Instagram is also offered through Facebook (the same Meta app, with `instagram_basic`, `instagram_content_publish` and `instagram_manage_contents`), which can delete copies. Both need Meta's App Review. (`6516ec15`) |
| `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_SECRET` | empty | A Google OAuth client with the YouTube Data API v3 enabled and the `youtube` scope, which needs Google's OAuth app verification before members outside its test users can connect (the YouTube API audit is no longer needed for public uploads). Its redirect is `https://<SERVER_NAME>/user/settings/connections/youtube/callback`. (`c16d585b`) |
| `YOUTUBE_DAILY_UPLOADS` | `100` | The Google project's daily `videos.insert` allowance, shared by every member; past it, uploads wait for midnight Pacific. `0` stops uploads. Raise it only after Google raised the quota. (`c16d585b`) |
| (the redirects above, per domain) | | Each domain whose members use the instance's apps signs in on its own address, so each app needs every such domain's redirect registered too; Admin > Connected accounts lists them. A domain with its own apps sets them at Admin > Domains > Connected accounts instead (ruling C9). |

`config.py` no longer imports `app.constants`; it reads `VERSION` from
`app/constants.py` by path so that `import config` does not cycle through
`app/__init__.py` (`9f03cc02`). No action is needed.

Packaging: `pytest` was removed from `requirements.txt`. Test-only
dependencies (pytest, pytest-cov, pytest-timeout, pytest-xdist, respx, moto,
fakeredis, atheris) live in the new `requirements-test.txt`, installed only by
a new `test` stage in the `Dockerfile`, which sits above `runtime` so the
default build is still the production image (`c0f01c47`). atheris has no
aarch64 wheel, which is why it must stay out of the production install.

#### 2.2.1 Deployment

- **Schedule `expire_old_media.sh` hourly.** It expires relayed posts past
  `relay_retention_days`, enforces `remote_image_cache_days`, and removes
  PeerTube app uploads no post came of a day after their last part
  (`f2182a54`, W2.3). `docker.cron` runs it at half past each hour for a
  container with `CRON=true`; `INSTALL.md` and `INSTALL-docker.md` give the line
  for a host's crontab. An instance whose cron lines were copied from the guides
  before must add it. Relay expiry also still runs daily, but the media cap and
  the upload sweep run nowhere else. Once the job
  has run, the admin dashboard warns when it is more than two hours overdue; an
  instance that never runs it gets no warning, because the dashboard reads the
  jobs' last runs.
- **Video uploads gain 480p and 360p copies** (`23d94091`), made with ffmpeg on
  the `background` queue after the upload is ready. Expect that worker to use
  more CPU on an instance that takes video uploads. HLS copies, when turned on,
  are made on the same queue by stream copy, which costs little CPU but roughly
  doubles a video's storage, on disk or in S3 (`8e94a322`).
- **The web container starts when data.lemmyverse.net does not answer**
  (`b0f9a296`). `entrypoint.sh` used to exit when `flask populate_community_search`
  failed; it now keeps the previous run's list and starts anyway.

- **A second Celery worker is required.** `entrypoint_celery.sh` now runs the
  queues named in `CELERY_QUEUES`, by default `celery,send` (the inbox and
  outbound delivery). Backfills, discovery sync and maintenance run on the
  `background` queue, so no long task can hold the slots the inbox needs
  (`0346d103`). `compose.yaml` adds a `celery_background` service with
  `CELERY_QUEUES=background` and `CELERY_CONCURRENCY=2`. **If you run your own
  worker containers or units, add one for `background`, or that queue is
  never processed.** The bare-metal `CELERYD_OPTS` in `INSTALL.md` already
  splits the queues this way. Each slot now prefetches one task, and a child
  process is replaced after 1,000 tasks (`05ec16c6`).
- **Proxy route for the Live view.** `/live/stream` must be proxied to the
  notification server (`piefednotifs:8000`) without buffering, like
  `/notifications/stream`. The `Caddyfile` does this, and `INSTALL.md` has the
  nginx `location = /live/stream` block (`4009cbd2`).
- **Caddy holds requests during a restart.** `reverse_proxy web:5000` now
  retries the dial for up to 30 s. A restart used to answer inbox deliveries
  with 502, and senders that do not retry lost them (`d7765780`).
- **`daily.sh`** also runs `flask refresh_discovery` and
  `flask sync_discovery` (`b693d2ef`, `57e51667`), and `flask evict_video_copies`, which
  keeps the copies of other servers' videos under their settings.
- **Copies of other servers' videos (only with `VIDEO_COPY_DIR` set).** They are made on a Celery queue of their
  own, `video_copies`: **a deployment must run a worker on that queue** (`CELERY_QUEUES=video_copies`), with
  `CELERY_CONCURRENCY` equal to `VIDEO_COPY_AT_ONCE`. The compose files add one, `celery_video_copies`, with 2. Each
  copy holds its slot for its fetch and transcode, up to about an hour, so no other queue shares that worker; the
  deletion of a changed post's copy runs there too. **The deployment provides the directory `VIDEO_COPY_DIR` names**
  (the app never creates it) **and mounts it read-write into `web` and the `video_copies` worker, and read-only into
  Caddy at `/srv/video_copies`** (or sets `VIDEO_COPY_ROOT` to where Caddy has it). Without `VIDEO_COPY_DIR` the
  feature stays off; set but not mounted, `/c2s/video/` answers 404 and the worker logs a warning once. The compose
  files leave these mounts to the deployment, as they do the onion media cache's. The `Caddyfile` serves a copy when the app answers with
  `X-Accel-Store: video_copies`.
- **Images and versions.** Python 3.14, Redis 8.10 (from 6.2) and PostgreSQL
  pinned to 17.11 (`dd1d4231`). Python dependencies were updated to their
  latest compatible releases (`fa6ccbec`), among them celery 5.6, pyld 3,
  webauthn 3, stripe 16 and redis-py 6. `alembic>=1.12` is pinned
  (`3016d564`).
- **Build context.** `.env` files, every `pgdata` copy and `deploy/` are kept
  out of the Docker build context, so the secrets in `.env` no longer end up
  in the image (`0c8d8d37`, `0cf4e018`). Rebuild any image built from a
  checkout that held a `.env`.
- New CLI commands: `flask refresh_discovery`, `flask sync_discovery`,
  `flask discovery-seed-fixtures` (local validation data, no network) and the
  `flask relays` group, including `flask relays refresh`, which follows every
  accepted relay again after a restart (`cc41d630`, `e08a4e7f`).
- `flask cms export` prints every CMS page as JSON, and `flask cms import`
  creates or updates pages from that JSON on standard input (by URL, never
  deleting, every page checked before any is stored, each stored as the admin
  editor stores it), so a site can keep its pages in files. Both carry
  `open_to_all`, optional on import: a page given without it keeps its value.
- `flask themes import` installs a theme export (`.piefed-theme.zip`, on
  standard input, raw or with `--base64`) as a custom theme of every domain,
  or of those named with `--domain`. It finds the theme by name, creates it or
  brings its stylesheet, base theme, script, templates and files up to date,
  leaves a theme already up to date alone, checks every domain before storing
  anything, and with `--check` only reports what would change, so a site can
  keep its themes in files. `--default` also makes it each domain's default
  theme.

### 2.3 Behaviour changes operators and users will notice

**Calm reading in the modern UI** (spec `2026-12-17-calm-reading-design.md`). Most of it is opt-in; four things
change for everyone using the modern UI. Post text has paragraph spacing, list markers, quotes and headings, wide
tables scroll sideways and footnotes open in place. A post the reader has opened is dimmed in feeds (the browser's
visited-link colour, so nothing is stored). The Community home's New list marks "You're caught up" where the last
visit's posts begin. The rail's Notifications badge counts only notifications aimed at the member: new posts from
community, person, topic and feed bells alone show a dot, with words for screen readers. The notifications page and
the API counts are unchanged.

**The Newsletter page is now Messaging, and the expiring-subscription email is daily.** `/admin/newsletter` redirects to `/admin/messaging`, which lists every email the site sends, with when and to whom. A message is stored, can be scheduled, and is sent by a background task from `send-queue` instead of inside the request. Its body is one Markdown text where the old form had a text and an HTML body, and its test send goes to the admin writing it. A member whose prepaid subscription has ten days or less left now gets the reminder once a day until it runs out or is renewed, where before they got one, seven days before. (spec `2026-11-24-admin-messaging-design.md`)

**Built-in emails name the site, not PieFed.** The default password reset, verification, unread notifications and
welcome emails put the member's home domain's display name where they said PieFed: `[Site name] Reset Your
Password`, "welcome to Site name", "The Site name Team", and "Unsubscribe from the Site name newsletter". A domain
with no display name, its own or Site's, still says PieFed. These subjects are new strings, so their translations
fall back to English until the catalogues are updated. Emails an admin has reworded in Messaging are unchanged.

**State-changing links became POST forms.** Actions that changed state on a
GET (and so could be triggered by any page a signed-in user visited) are now
POST-only with a CSRF token. The buttons look the same; each is now a small
form, and the htmx variants post the same form.

- Joining a community, `/<actor>/subscribe` (`0e64d420`); leaving one,
  `/<actor>/unsubscribe`, and join-then-post, `/<actor>/join_then_add`
  (`d77ca3f7`). The feed and topic post pickers reach `join_then_add` with a
  307 so the browser re-posts its own form.
- Adding a community to a feed (`db7046ce`), joining a feed (`7e38e67d`),
  leaving a feed (`476c3745`).
- The notification bells: feed (`a595e044`), post and comment
  (`a14c2617`), profile (`f9c79194`), topic.
- Reverting a wiki page to an old revision, and deleting a notification.
- The feed dropdown's dead "None" item (a link to the removed
  `/feed/remove_community`) is gone.

**Invite and remote-interaction links land on the community page.** Because
joining is now a POST, the FEP-3b86 intent `/c/<actor>/subscribe` (the link
used in community invites) and `/activitypub/externalInteraction` no longer
join directly; they open the community page, where the reader confirms with
Join (`0e64d420`).

**Passwords.** Leading and trailing whitespace is stripped from a password
wherever it is set or checked: registration, login, settings, the reset link,
the admin edit, the API and NNTP. A password that was stored with edge
whitespace by a path that did not strip it will stop matching; the owner
accepted this, and affected users need a password reset (`6cbc0f7b`).
A password reset by any route (forgot-password, admin, CLI) now revokes the
user's API tokens, as the settings-page change already did (`09ded49e`).
`lemmy-import` now stamps `password_updated_at` too (`656fce82`).

**Passkeys.** Login now checks the authenticator's signature counter and
stores the real one; the migration resets stored counters to 0 so that no
existing passkey is refused (`0e4f61fc`). An unknown username gets passkey
options indistinguishable from a real account's (`db2bb045`), and an account
with no passkeys fails verification like any other failure (`70cde35b`).

**Login and accounts.** Web and API login share one finder that matches email
case-insensitively, so both accept the same forms (`4dac7396`). Disconnecting
an account's last login method is refused with a message to set a password
first (`9508049d`). A registration that fills the honeypot field is refused,
and the field is marked up so autofill skips it (`10500e84`).

**`resolve_object` requires authentication.** `GET /api/alpha/resolve_object`
used to let an anonymous caller make the instance fetch and store remote
content. It now answers the standard `incorrect_login` 400 without a token
(PERM-1, `c092b039`).

**Instance-banned users are refused in more places.** One helper now decides
whether a user is banned from a community, counting both community and
instance bans and a fresh ban row. Join-then-post, onboarding's topic join,
the feed and topic post pickers, the inbound Follow, profile-import joins, the
import tasks and the API follow all use it (D995, `ab8d9ade`).

**Moderation scope is one rule.** Every post, reply and community moderation
gate now asks one predicate, `can_moderate`: a moderator of the community, an
admin, staff, or a holder of the "administer all communities" permission
(`a8075d70`). Consequences:

- Staff may now edit a community and read its subscriber list.
- A site admin may restore and lock a reply.
- A *remote* instance's admin (an `InstanceRole` admin) no longer gets local
  moderation powers that some guards used to grant.
- Community delete and restore stay limited to the owner and admins
  (`c658f133`).
- An author undoing a moderator's removal of their own post gets 403, and an
  "administer all communities" holder may remove a post (`0dc5ecc2`,
  `758367a5`).
- Only an admin may ban an admin, and nobody may ban user 1, on web and API
  (`9dcaa2e9`). User 1's ban exemption is one named helper,
  `User.is_ban_exempt` (`8ab7ee7a`).

**User 1 receives admin notifications.** `Site.admins()` used to drop the
founding account when it had no role row, so it missed notifications sent to
admins. It is now included (`1b5f4d1a`).

**Search and link previews.** The sitemap also lists `/`, `/about`,
`/communities` and the domain's own public communities, so a new instance no
longer serves an empty one, and robots.txt names it. The About page has a
title, description and canonical link; every page's `og:image` is absolute,
with `og:site_name`, `og:title`, `og:description` and `og:url` from the
page's own values (`4a9049ac`). No robots.txt line is indented any more, since
robots.txt validators warn on every line with leading spaces; the rules are
unchanged. The home page has a canonical link (and `og:url`) naming itself on the
domain it is served on: `/home` is `/`, and only `page` and `tag` are kept
from the query string, so sort links and stray parameters are not seen as
more pages. The sitemap lists the CMS help pages a logged-out reader may open
(`/help` and every page under it), and a CMS page's title, description and
canonical link are its own; its `<title>` used to be the site's name alone. Each domain names itself, never another. Tag and topic pages
have a canonical link too: the tag's lowercase name or the topic's path of
machine names, keeping only the page (and, for a topic, the comments listing),
so each sort, category, layout and flair option is no longer reported as a
duplicate without a user-selected canonical. robots.txt disallows
`/post/*/cross_posts`, the cross-posts dropdown's HTML fragment, which search
engines fetched and filed as a soft 404. Every page's `<title>` ends with the
domain's name ("Memes – Example") unless it already names the site, and a page
with no title is the name alone; `og:title` stays the page's own title. A
community, profile, post, tag or topic page whose description is missing or
under 25 characters (Bing Webmaster Tools' minimum) starts with what the page
is and where ("Memes, a community on Example. You know what to do."); the cut
at 150 characters is unchanged, and a post its author deleted still has none
(`app/page_meta.py`). A community's page and RSS feed describe it with its
description's text, read from the rendered HTML, so Markdown such as `*art*`
or a link's `[text](url)` no longer shows as markup.
A post or community from another server carries `noindex`: its canonical link names its origin, but search
engines ignored that, indexed the copy and left the instance's own pages out. The home and About pages add
schema.org `Organization` and `WebSite` data (name, URL and logo from the domain's branding; the tagline as the
site's description), and their description is the first paragraph of the domain's About text (of the About CMS
page first, on `/about`), else (home) its sidebar or (About) its tagline, where it used to be the sidebar or tagline
alone. The communities listing has a canonical link keeping only
the page number. robots.txt no longer refuses YandexBot, SeznamBot, Baiduspider, PetalBot or Sogou, search engines
whose crawlers can be verified; 360Spider, Yisouspider, Bytespider and the AI crawlers stay refused,
and so is ExaSearchBot, which solves the bot challenge that robots.txt keeps crawlers off.
The site's own pages, which every hosted domain serves alike (home, About, the communities, topic and tag listings,
CMS pages such as help), name the default domain's page as canonical on every domain (`storefront.site_page_base`),
where each domain used to name itself, so search engines index one copy instead of one per domain; posts,
communities and profiles still name the domain that owns them. The response rewrite that moves our links onto the
domain serving a page no longer moves its canonical link or `og:url` off the onion: it had made every domain's copy,
posts included, name itself whatever the page said. The onion still names itself, as its pages name only onion URLs.
A sitemap lists only canonical URLs, so only the default domain's (and the onion's) lists those pages; another
domain's lists its own communities, posts and profiles. Help pages carry when they were last edited and communities
when they were last active.
NodeInfo's `openRegistrations`, which server directories show, is true on a paid domain open to anyone who pays, in
referral-code mode too, where a visitor without a code pays (`storefront.nodeinfo_open_registrations`): it read as closed, so directories listed such a domain as taking no
members. The Mastodon API's `registrations`, on which a client offers sign-up in the app, still says closed, since no
client can take the first fee.
A video's poster, wherever it plays (post page, Tube player, feeds, both UIs
and the dillo theme), is its picture only when we hold a copy of it
(`File.poster_url`): a peer's address, which the poster fell back to, and an
empty poster are left out, since search engines report such videos as
unindexable ("thumbnail could not be reached", "could not be crawled due to
hostload", "no thumbnail URL provided"). A post page that plays a video file
with such a poster adds a `VideoObject` (name, description, thumbnail, content
URL, upload date) to its JSON-LD; not for an embedded player, or a warned, nsfw
or nsfl post.
A member can tick **Allow my profile in search** (settings, "Privacy: who sees
you"; off by default, new column `user.profile_in_search`, migration
`e5d2a7c41b93`). robots.txt still disallows `/u/` for every crawler, but each
such member's domain adds `Allow: /u/<name>$`, which wins as the longer match
and covers the profile page only: their feeds, follower lists, other pages and
lookalike names stay disallowed. The sitemap lists the profile too. A profile
is listed only on its home domain, and only if it is local, verified, not
deleted or banned, not waiting on a paid signup, not signed-in-only, and its
owner also lets their posts appear in search (otherwise the page carries
`noindex`). No profile is listed on a non-federating domain, or one whose name
has characters other than letters, digits and underscore
(`app/profile_search.py`). On a domain that requires login to browse, a
listed profile page is public: a signed-out reader (and so a search engine)
may open it, and sees the member's own posts as their privacy settings show
anyone, never a private (local-only) post. Nothing on it names or quotes the
domain's other members, who never chose to be public: no comments (each shows
the post it answers), at most a count of followers, and no lists of who the
member follows or endorses or which communities they moderate or have joined
(`profile_privacy.members_only_outsider`). Everything it links to still asks
for a login (`login_required_if_private_instance_unless`, on `show_profile`).
That domain's sitemap, which used to 404, now lists only what a signed-out
reader may open: the listed profiles and the About page, unless an admin made
it members-only; its cache is keyed by whether the domain requires login, so a
switch either way is answered at once. The setting's hint says anyone can
open the profile without signing in. The bot challenge now keeps its parsed robots.txt
per domain, because the files differ from domain to domain.

**Private instances.** A private instance serves no sitemap, and a public
instance's sitemap omits posts from private and local-only communities
(R222, `8c269ad9`). RSS on a private instance works for a URL carrying a
member's valid RSS token and stays 404 for anonymous readers (R219,
`619de402`); page RSS links include the member's token (`c1f96cb0`). Earlier
in the campaign, every RSS feed (not just the front page), the embed, oEmbed
and calendar routes, five metadata routes and the modlog were brought behind
the private-instance check (`2cd72bf3`, `049f3a5b`, `6e51a243`, `afda6d4d`),
and the check now runs before the response cache and conditional-request
handling (`80b23c54`, `309e3569`).

**Deleted content.** A post its author deleted shows a "deleted by author"
placeholder for title and body, with its comments still visible; moderators
and admins see the original (D1085, `203f7c0d`).

**Follows.** A refused follow of a remote user is shown as "Request declined"
with a way to retry; a pending one is stored as NULL rather than `false`
(R265, `9d488574`).

**Uploads.** Every image upload on the post and event forms is capped at
10 MB (previously only `.gif` was) (R207, `82301ada`). The same 10 MiB cap
(`app/image_cap.py`) now holds for every other picture upload too: the media
library, avatars, icons, banners, site logos and the client APIs, which went up
to `MAX_CONTENT_LENGTH` before. The Mastodon, Pixelfed and Lemmy v4
configuration documents tell apps that number. With an image shrinker
(`IMAGE_SHRINKER_URL`, `docs/image-shrinker.md`), pictures up to 100 MiB are
accepted and shrunk to the cap. `.mov` uploads and links
are treated as video like `.mp4` and `.webm` (D476, `2f42f431`). Genuine
`.heic` uploads are accepted (`831fb345`) and `.heif`-named files are accepted
and decoded the same way, including for community icons and banners
(`c8d26793`, `d3d09657`). The admin site-icon upload no longer accepts `.gif`
(D918, `61fbee82`). An SVG upload that cannot be sanitised is refused rather
than stored (`c0ac3305`).

**Search.** A logged-out search never returns NSFW content, whatever `nsfw=`
says, and the form no longer offers the choice (D798, `986c32ce`).

**Feeds.** The server refuses to rename a feed that has subscribers, including
crafted POSTs and the API (D696, `b9ff5cd5`). Admins may edit any public feed on
the web as the API already allowed (D697, `0186638a`); a private feed is its
owner's alone, admins included, on both (O5, `dc94f723c`). Creating an NSFW or NSFL
feed through the API is refused where the site disallows it (D708,
`31374f29`). `feed_auto_leave` defaults to off in the model as in the form
(D663, `4cf60b08`).

**Reply keyword filters work.** A user's reply filters were never applied.
A matching reply now renders as a collapsed "Filtered: <keyword>" stub with
its replies still visible. Admin and moderation views are unfiltered (R168,
`43512918`).

**Scheduled posts.** A scheduled post re-checks `can_create_post` at each
publication and skips (and logs) an occurrence that would be refused (F7,
`1cd3fea6`).

**Admin pages.** `/admin/` itself had no permission check and showed host
details to any signed-in account; it now requires admin permission
(`d665128a`). Every admin route sends an anonymous visitor to log in
(D943, `b7b58342`). Masquerading as an account writes an admin-only modlog
entry (D942, `e54d183e`). `/admin/perf_test` runs 1,000,000 iterations by
default with `?n=` clamped to that (R237, `4ed61765`). The LibreTranslate
status on the admin home is fetched with a 3-second timeout and cached for an
hour (D909, `8a83e0b3`). A new admin tool follows accounts from a Mastodon
server's public directory (`6659cdd4`).

**Request-path retries removed.** A failed remote actor fetch or feed
webfinger no longer sleeps and retries on the request or inbox thread; only
housekeeping Celery tasks retry (D738, D775, `2fe8a3be`, `cd562ced`). Profile
refresh tasks give up on a failed fetch instead of sleeping (D224,
`47091a3f`). The same rule now holds for every resolver and inbox fetch:
`get_request` retries only when a housekeeping task asks it to
(`7bb92a8a`, `b5cf4322`, `140c4cae`).

**Followers-only content.** Posts and replies now carry an ActivityPub
audience: `public`, or followers-only. Federated content records the audience
it arrived with (`dac11364`), and one predicate, `can_view`, decides access in
Python, the ORM and SQL (`f9beff5b`). A followers-only item is shown only to
its author's accepted followers, to the author it replies to, and to anyone it
mentions (`8fddcfb5`). Everyone else sees this:

- 404 on single-object views (`b04ba5e4`);
- nothing in listings, search, RSS and the sitemap (`a07b2e8e`), or on
  profiles, bookmarks and the user API (`f7ed8cd4`);
- a placeholder in a thread that keeps the reply's public children (`70e14d25`);
- notifications that name "a followers-only post" (`520dc82d`).

Moderators can still remove, restore, lock, sticky and purge such content
without seeing it, and their acknowledgements and the modlog do not reveal it
(`8a120e20`, `6805d599`, `9d0c7676`). Once every surface enforced this,
followers-only content from peers was accepted instead of refused
(`ecb72a2a`). Local users can now write followers-only posts in the local
microblogs community, and replies under them inherit the audience
(`7ab23572`, `40eb0c78`). Such a post cannot be moved, cross-posted,
quote-authorised or prefilled into a form (`d3d78eff`, `7a5e4b38`).

**Content warnings and galleries.** A peer's content warning is kept, and the
post or reply is shown collapsed under it everywhere it appears: teasers, the
post page, reply forms, polls, link previews, RSS and JSON-LD (`19d2d43b` and
follow-ups). Every image of a multi-image post is kept in a gallery
(`2e8ba47f`). Sensitive images, the gallery included, are blurred until
clicked, as are images under a spoiler flair (`9470a6fe`, `214a5888`). Gallery
images are hashed against the blocked-image list, and deleting a post deletes
its gallery's files (`2b8537f9`, `f39f2b6a`).

**Discovery of video channels and podcasts.** The daily `refresh_discovery`
reads opt-in directories into `discovery_entry`: SepiaSearch for PeerTube
channels, the Mastodon and Pixelfed directories, and index.castopod.org's
public export for Castopod podcasts (`f36343d0`, `0c264e79`, `9d994fde`,
`032a6bf9`). Community and people search fall back to these entries
(`3be4678d`, `f69acf06`). An admin can turn on proactive sync on the new
Discovery tab: the instance actor follows each host's top channels and
podcasts, polls them and unfollows the rest (`cdc0ab1c`, `36cf2c91`,
`819fb1b4`). A synced community that an admin deletes is never re-added
(`d996fc73`).

**Castopod podcasts.** A Castopod Podcast actor gets a community beside its
user, and its episodes land there instead of in microblogs (`fc1995e5`,
`9b1eb4ea`). An episode gets its audio player and cover (`6649d2a6`). Its
byline names the hosts and guests from the podcast's RSS feed, and links only
those whose account links back to the podcast (`b11f8251`, `4e211e38`).

**Media tab and video search.** A new Media tab on the home page shows
PeerTube and Castopod posts (`17be37b5`, `a35268b2`). Post search can be
narrowed to videos and podcasts (`e4c4c7d8`). A viewer can tick an option to
include PeerTube videos from the wider network (`35b61d6c`). Backfilled posts
are ranked by when they were published (`fd308889`).

**Live view.** A Live view now exists on these pages:

- the `microblogs` community, local or on another PieFed instance;
- microblog server views;
- the home page's Subscribed, Local, Popular, Media and All tabs.

New posts stream in over `/live/stream` and are held while the reader is
scrolled down (`96240c16`, `64089097`, `3bed3c37`, `65fc6e11`, `385aa20b`).
Live is off under a flair or tag filter. It falls back to polling when the
stream closes (`6f225b1b`).

**Microblog server views.** `/c/microblogs@<host>` shows the microblogs
community filtered to one server (`6e186e6c`). `/c/microblogs` lists its
busiest servers (`3bf5dae7`). Server views appear in `/communities` and in
search (`96304a8c`), and joining one brings that server's public microblogs
into Subscribed (`2e12b601`).

**Relays.** Admins can subscribe the instance actor to ActivityPub relays of
both the LitePub and Mastodon styles, on the federation admin page or with
`flask relays` (`6d1c89bb`, `cc41d630`). Relayed posts are marked. They are
kept only when they are top-level and wanted, and a relayed reply is kept only
in an open thread (`05ea2558`, `51c959da`). Relayed content is never
re-broadcast (`22850bf0`). A relayed post that nobody here engaged with
expires after the retention period (`18ee6657`).

**Quote posts.** An inbound post or comment that quotes another records the
quoted id, and its `RE:` fallback link is stripped (`a5651338`, `ae6cc321`).
The quoted object is shown as a card only to a viewer allowed to see it, and
as a plain link otherwise (`c2db4204`, `69198c28`). A card respects the quoted
object's content warning and the quoting item's NSFW blur (`5de16b58`,
`b97bd580`).

**Multi-language content.** A peer's `contentMap`, `nameMap` and `summaryMap` are kept
as language variants (`aad1aa31`). Each viewer sees the variant in their
language, with an "Also in" line to switch (`32b7fb95`, `3dcd2215`). Blocked
phrases and keyword filters check every variant (`3ea53a2b`, `afcac6c7`).
The translate buttons translate the variant shown (`c07b32e8`).

**Media objects.** A Create of a bare `Audio`, `Image`, `Document` or `Video`
object becomes a post (`cc3d0292`, `4fd45415`), and an Audio post plays on
its page even when its URL has no audio extension (`71fa95bf`).

**Input limits from the fuzzing track.** The fuzzing track (section 4) set
limits on input that could cost seconds of CPU or crash a request:

- **Long posts render truncated.** `markdown_to_html` renders at most 25,000
  characters of one text and puts `…` in place of the rest. The markdown2
  constructs whose cost is quadratic in their length (`![a::b](`, runs of
  `![` and of `<img `) are neutralised first; ordinary text is unchanged.
  The worst case measured was about 1 s (`cd0ffb7d`).
- **Images over 50 megapixels are refused.** This applies on every decode
  path: uploads, post edits, icons and banners, link thumbnails and the
  background resizing of federated images. The check runs at the header, and
  again for each GIF frame, ICO entry and TIFF tile, before a pixel is
  decoded. Pillow used to decode up to 179 MP, so a 6 KB PNG could cost seconds
  of CPU and hundreds of MB (`4522e3f5`).
- **Link thumbnails and federated images are capped at 16 megapixels,**
  counting every frame. This covers link thumbnails and the background
  resizing of images other servers send with posts, avatars, icons and
  banners. A 29-byte GIF could declare a 37.7 MP screen. Larger sources get
  no thumbnail or resized copies. Local uploads keep the 50 MP cap
  (`cc511621`, `a22ffc64`).
- **Stored images carry no EXIF or XMP.** With `MEDIA_IMAGE_FORMAT=AVIF`, the
  uploader's EXIF and XMP, including GPS position and camera make, were
  copied into the stored file. Every re-encoded image is now saved without
  them, and malformed EXIF no longer fails the save (`d3c06d7b`).
- **Uploads Pillow cannot handle are refused, not 500s.** The message is
  "filetype not allowed" on the web forms and a 400 on icon and banner
  uploads, and the file is removed. This covers images Pillow cannot decode
  (`bf8c428d`, `0ef14bf1`, `ad503683`), an icon in a format PieFed does not
  accept (`5ebe7b35`), and a GIF icon that cannot be written back
  (`360ba6ab`). The user-files, feed create and feed edit forms show the
  refusal as a message, also for an SVG that cannot be sanitised (`db648dd8`,
  `bff82774`). An icon or avatar stored before its banner is refused is
  deleted again, locally or from S3, on the feed create and edit forms
  (`0cb5f454`), feed copy (`f6778835`), community create (`b64bfb76`),
  community edit by its owner (`5eef3f16`) or an admin (`ed938962`), and the
  admin add-user form (`f247c97d`). With `MEDIA_IMAGE_FORMAT` set, an icon
  or banner upload no longer leaves its original beside the re-encoded file
  (`a6a9545c`). `.mpo` photos are stored as RGB instead of failing
  (`1f2aa073`).
- **A query string that is not UTF-8 gets a 400** on every route, not only
  the API (`5c4a5374`, `3270d449`).
- **Bulk follows are capped at 500.** The "Add people" box and the Mastodon
  follows CSV follow the first 500 handles, like the settings import, and
  the message counts those followed (`00d3a7e0`).
- **Settings import.** A user note in a PieFed settings export imports again
  (`49812275`). A file that is not a JSON object imports nothing, and an
  entry of the wrong shape is skipped (`25d15084`, `e372df4b`).
- **Followed people are exported and imported.** The settings export lists
  the accounts a user follows under `followed_users`, and the import follows
  them again. The import page also takes Mastodon's "Follows" CSV. The first
  500 are followed, under the same rules as an account move: no one blocked
  either way, on a blocked server, or remote for a local-only account.
- **Flair colours must be `#hex`.** A peer's flair colour that is not one is
  stored as no colour (`061500ba`). The API (`18ef7e3b`) and the local flair
  form (`8b6e7857`) refuse it.
- **IPv6 bans match every spelling.** Domain bans, instance bans, user domain
  blocks, discovery's banned-domain check, the admin ban-list import,
  defederation subscriptions and `flask init-db` all compare and store IPv6
  hosts canonically. Migration 26 rewrites existing rows (`826e9783`,
  `1743d55f`, `3055db7f`, `bf837e71`, `4e1be989`).
- **`flask init-db` adds no empty banned domain.** A blank line in the
  No-QAnon or Peertube Isolation block list, such as the No-QAnon list's
  trailing newline, used to add a banned Domain named `''` (`2426de68`).
  A host on both lists, or repeated in one, is added once; 51 of Peertube
  Isolation's 52 hosts are also on No-QAnon, and unbanning one of the twin
  rows left the other banned (`e2dcc0e4`).
- **The admin ban-list upload** refuses a file that is not a ban list with a
  message (`72993d16`).
- **NNTP clients.** An article body keeps its indentation and trailing
  spaces (`8bbb0982`). A client that sends LF-only line ends works
  (`8e0aa522`). A line split over several reads is read whole
  (`a917b0f4`). LISTGROUP of a group not yet selected sends one status line
  (`a65b9389`). Malformed commands get an NNTP error reply instead of
  closing the connection (section 4).

**Moderation is visible to the author.** A local author gets a
notification when a moderator or admin removes or restores their post or comment,
turns its comments off or on, or changes the labels on their post (flair, NSFW,
NSFL, AI). It gives the content, the community, the reason and "a moderator" or "an
admin", and names no one. A label change is also a new modlog entry.

**Two moderation actions are permissions of their own.** "Remove and
restore content" and "Turn comments off" are split out of "moderate all communities",
so a custom role can hold just one of them. Holders keep both on upgrade. A role with
"moderate all communities" alone can no longer remove content or turn comments off.
A holder of the first can now also remove a comment on the web, which the API already
allowed.

**A community's text is its moderators'.** Its wiki pages, title,
description and rules can now be changed only by its own moderators. Instance roles,
Admin included, keep its other settings and may delete a wiki page. For an abandoned
community, an admin appoints a moderator first. The API refuses such a change with
`community_text_is_for_moderators`.

**Roles and permissions (RBAC).** An instance
admin now builds named roles in the admin area (`/admin/roles`, replacing
`/admin/permissions`). Each permission in a role reaches all domains or selected
domains; a grant says who holds the role, with an optional expiry. Admin is the
only built-in role. Changes take effect on the holder's next request.

**Staff changes on upgrade.** Staff is now an ordinary role an admin may edit,
rename or delete. It gains "administer all users", and all its domain-scopable
permissions are limited to the instance's primary domain. Staff members can now
edit, add and delete that domain's accounts, and can no longer moderate or ban on
other domains, or act on remote communities and remote accounts. An admin who
wants the old reach sets those permissions to "All domains" on the role.

- Roles are created, edited, duplicated and deleted from `/admin/roles`. An
  instance-only permission (the editor marks them) always applies to the whole
  instance. A role with grants is deleted only once its grants are revoked,
  which the delete page offers.
- The user edit page's single Role drop-down is replaced by a Roles panel, and
  the add-user form takes a list of roles to grant. Only an admin sees either,
  and only an admin may grant roles.
- Every grant, revocation, expiry change and role change is in the modlog, for
  admins only, whatever the public modlog setting.
- A grant past its expiry stops working at once, and `flask send-queue` removes
  it with a modlog entry.
- The permission "shown as admin" makes its holder appear as an admin of a domain
  on that domain's host, in the API's site `admins` and `is_admin`, and on its
  About page. It gives no power by itself. A sister domain's About page now names
  only the admins homed on it, as its API already did.
- Profiles, the user preview and the About page name the roles an admin has
  marked "listed publicly" (Staff is), by their own names.
- A domain's registration setting is now "Anyone" or "Closed" and only governs
  public sign-up; "Staff only" and "Admins only" both became "Closed". Whoever
  holds "administer all users" on a domain may add accounts there, in any mode. A
  Closed site's accounts are no longer an admin's alone.
- The referral setting "Admins + Staff" reads "Admins and holders of 'generate
  referral codes'". Its stored value is unchanged.
- Only an admin may act on an admin: unbanning, deleting or editing an admin (the
  admin user form can ban) is refused to everyone else, as banning one was.
- A permission limited to some domains reaches those domains in the admin area:
  its lists of users, communities, content, reports, registration applications,
  referrals and domains, the report counts and the modlog show their rows, with
  a domain picker for anyone who may see more than one. The modlog can be filtered
  by domain.
- Notifications follow permissions. Registration applications go to holders of
  "approve registrations", held posts to "administer communities pages", reports
  on content to "moderate all communities" and reports on accounts to "administer
  all users", on all domains or the one concerned, as well as to the admins.

The work follows `docs/superpowers/specs/2026-11-03-rbac-design.md`; its Status
section records what is done.

**Third-party client apps.** Mastodon, Pixelfed, PeerTube and Lemmy apps, and
podcast apps that sync through gpodder.net, can now sign in to a PieFed account.
2.4 lists what each API serves; here is what operators and members will see.

- **Authorised apps** (`/user/settings/apps`, in the settings menu) lists every app
  a member has allowed, with what it may do and when it was last used, and takes
  any one's access back. An app's tokens never expire; revoking it, changing the
  password, a ban or deleting the account ends them (ruling M6, `bd9e7096`). A
  token works only on the domain it was issued on (`ec88a532`).
- **App passwords** for podcast sync are made on the same page: named, shown once,
  revoked like any app, and good for `/api/2` alone (ruling G1, `796fe990`). A
  podcast app's sign-in never takes the account password.
- **A private instance answers a few routes logged out**, the ones an app needs
  before anyone signs in: app registration and the token endpoint, OAuth's
  metadata, PeerTube's config and local client, Lemmy's site document and login,
  and Pixelfed's `/api/v2.1/config`. Every other new route checks its own token,
  and a token passes only for its own person.
- **Nodeinfo answers by agent.** Jerboa refuses a server whose nodeinfo does not
  say `lemmy`, so its agents (`Jerboa`, `LemmyKotlinApi`) are told Lemmy 0.19.11
  (ruling D3, `daf11055`). PixelDroid (`PixelDroid`) is told Pixelfed 0.15.2, with
  Pixelfed's configuration as `metadata.config` (ruling S6, `c0e007ea`), and
  Pixelfed's own path `/api/nodeinfo/2.0.json` says Pixelfed to anyone (ruling X1,
  `d141223a`). Every other caller, crawler or server is told PieFed, and the
  answers are cached and `Vary`-ed apart.
- **Chat requests.** A conversation someone starts with a local member who does
  not follow them is a request: it notifies nobody until the member accepts it or
  answers. The web chat lists requests apart, with Accept, and a member can mute or
  hide a conversation; a muted one notifies nobody who muted it (`e84dc5fb`,
  `85ad13ac`). Conversations from moderation, admin contact and the bot challenge
  are never requests.
- **Pictures in chat.** A message may carry up to four pictures. They federate as
  a post's attachments do and arrive the same way, and the web chat shows them
  (`a22c9518`, `5b87b982`, `bdd2a7ea`). The web form does not send them yet; apps
  do.
- **Local boosts and mutes** exist for apps (rulings of 2026-11-08). A boost is an
  Announce from the member's own actor (`f0e49765`); a mute hides an account from
  timelines, and optionally its notifications, for a while or for good
  (`32948b64`). Neither has a web button yet.
- **Push notifications** reach Mastodon apps through Web Push, on the clearnet
  only (`8aa72e3c`, `7937f335`). The VAPID key is made on first use and kept in the
  settings table.
- **Stories** in the Pixelfed apps are a member's microblog posts with a picture
  from the last 24 hours. Who saw one is recorded for that viewer alone; its
  author is shown no viewers (rulings X3, S1 to S5, `c9aadf19`, `40878b92`).
- **PeerTube app uploads** become video posts in video communities whose
  moderators may upload there, as on the web. "Internal" makes a local-only post
  (ruling U1, `88bac4d8`).
- **gpodder sync joins communities.** Adding a PieFed community's own feed in a
  podcast app joins that community, and removing it leaves; playing an episode
  that is a PieFed post marks it read (rulings G2 and G3, `35f5053a`, `03f0b400`).
- **Sidebar order.** At `/admin/sidebar` an admin orders the home page's boxes
  (new and active communities, upcoming events, recent tags, about, new
  instances) and the community page's (actions, upcoming events, servers, about,
  related communities, feeds) with up and down buttons, and hides any of them. A
  domain can have its own order at `/admin/domains/<id>/sidebar`, or follow the
  site's. The dillo theme follows the order for the boxes it has. Boxes are now
  spaced evenly rather than by margins fitted to the old fixed order (rulings S1
  to S4, `5c424327`).
- **Footer links.** The footer's source, bug-report and get-involved links come
  from the site profile (2.2), in the default theme and dillo. The translated
  footer sentence keeps its translation; only its URLs are replaced (rulings P1
  and P2, `b65b4fd6`).
- **Social login that is not configured.** The Google, Mastodon and Discord
  login, connect and callback routes are 404s where that provider has no
  credentials; they raised a 500 before (`d44682c8`).
- **The community report page** (`/community/community/<id>/report`) renders. Its
  template had never existed, so it was a 500. It shows a community only to
  someone who may see the community's own page: a banned community is a 404, a
  private one a 403 to non-members (`4ccf385f`).
- **Quick post and untitled microblog posts.** The "Create post" chooser
  (`/add_post`) opens with a quick post box for the local microblogs community:
  up to 250 characters, a Post button, and a link to that community's full
  compose form ("Additional Microblogging Options"). Microblogs is no longer
  listed among the communities below it. A post in the local microblogs
  community made without a title (every quick post, and the full form, where the
  title is now optional) is a microblog post as a Mastodon one is: stored with
  `microblog` set and a title taken from its text by the rule used for incoming
  Notes, re-taken on each edit, and federated as a Note of its text alone. A
  post given a title there is unchanged.
- **Moving an account here (Mastodon migration).** Settings → Account aliases
  (`/user/settings/aliases`) lets a user name an old account on another server
  by its handle or actor URL (an address on a server blocked here, or off the
  allowlist, is refused with that reason rather than "no account was found");
  the actor document then lists it in `alsoKnownAs`, the
  back-reference Mastodon requires before it will move an account here. Secure
  mode's minimal actor document keeps `alsoKnownAs`, since Mastodon's first
  fetch is unsigned. An account `Move` received (`actor` and `object` the old
  account, `target` the new) now moves each local follower of the old account
  to the new one, only when the target names the old account in `alsoKnownAs`
  (a remote target's document is fetched to check). It used to reach Lemmy's
  post-Move branch and fail with `KeyError: 'origin'`.
- **`/.well-known/security.txt` names the instance's own contact.** It used to
  give upstream's fixed address on every instance, with no `Expires` field. It
  now gives the domain's own Site page contact email (as a `mailto:` URI; an
  `https:` URL is taken as it is), an `Expires` 180 days ahead and a
  `Canonical` URL on the requesting domain, as RFC 9116 asks. A domain with no
  contact of its own, including a sister domain that set none, answers 404
  rather than naming someone else. Operators: set the contact email on the
  Site page to publish the file.
- **Every video post gets a picture of its own.** A YouTube link with no
  picture gets the video's thumbnail from `img.youtube.com`, and a link straight
  to a video file (a Mastodon attachment, say) gets a frame of the file's head
  (at most 10 MiB, fetched with a `Range` request, and the last 10 MiB too for
  a file that keeps its index at its end; probed and validated as an upload
  is, and decoded in the upload sandbox). A picture a peer sent for a
  video post (PeerTube's, Loops' preview, the one Lemmy sends), which used to be
  loaded from the peer, is copied here, and a loops.video link, whose picture
  is the video file the player plays, gets a frame as its thumbnail. Every
  picture is copied here at an uploaded video's sizes, so feeds, tube cards and
  apps show it from this server. It runs in a background task once the post is
  saved, never on the inbox path, and only while `cache_remote_images_locally`
  is on. Operators: `flask video-thumbnails` does the same for the video posts
  already stored, newest first, one at a time (spec `2026-12-12-video-post-thumbnails-design.md`).
  Where the server cannot fetch the file (some hosts refuse servers), a modern
  UI Tube card shows the video's first frame, read by the reader's browser as
  the post's player would; low-bandwidth mode and audio keep the placeholder.
- **The example plugin no longer loads.** `app/plugins/example_plugin` is now
  `app/plugins/_example_plugin`, which the loader skips as it skips every folder
  whose name starts with `_`. It used to load on every instance, list itself on
  the admin home page and, with `FLASK_DEBUG` on, print user names, post titles
  and every webhook's payload to the log. It stays in the tree as the file
  plugin authors copy from: copy it to a folder without the underscore to try it.

**NSFW and NSFL per domain.** A domain whose `enable_nsfw` or `enable_nsfl` is off now shows no content so marked, whatever
its reader prefers: not in lists, search, feeds, profiles, RSS, the sitemap, the APIs or the news server. Before, the
switch was asked only when a community or feed was made and on the communities page, so posts still showed. **Check each
domain's two switches on Admin > Misc before upgrading:** both are off on a new site. A link to such a post or community
answers a 404 that says why. Authors still open their own posts and find them on their profile; moderation, federation and
what is stored are unchanged (`app.local_only.switched_off`).

While a switch is off no mark can be set, and one set before is cleared only by unticking it. Saving any other change
to a community or feed, or an edit by a moderator on another server, used to drop it (the form's box was disabled, so
it posted nothing), which would have shown what the switch hides. When a switch goes
off, on a domain's own page or through the default domain it inherits from, the owners of each community it hides are
told (`app/shared/switch_notices.py`).

**`edit domain settings`**, a permission that can be limited to a domain: its holder changes how that domain behaves on
Admin > Misc (downvotes, comment filters, NSFW and NSFL, who may create communities, feeds, language, the public modlog)
and opens or closes registration. The page shows somebody with this permission alone nothing else, and it never reaches the default domain. No existing role is given it (`DOMAIN_SETTINGS` in `app/admin/routes.py`).

A moderation log entry is public only when the domain it is about publishes its log, or the default domain does for an
entry about none of ours. It used to follow the domain the moderator was on, so one domain's setting could publish what
was done on another (`add_to_modlog` in `app/utils.py`). Entries already written keep what they have.

**An offer's sign-up domain** (2026-12-28, migration `a6d2e8c4f1b9`, `offer.signup_domain_id`, empty on every offer until
an admin sets it): an account made by choosing the offer belongs to that domain, whichever domain the form is on. The
name has to be free there, and the form, the page before paying and the verification mail show the full address. A gift
code for the offer does the same. A referral code admits to the domain it is used on, so it neither gives such a tier nor
takes money off it. The admin pages refuse a domain where the account would never lapse; while the domain takes nobody,
the offer is not offered elsewhere and Admin > Payments says why (`app/payments/signup_domain.py`).

An unfinished registration is now paid for on the account's home domain, whichever one it logs in on. If that domain no
longer sells the tier chosen, the payment is refused; the domain's own tier used to be charged in its place.

Whether a member must prove their email address, and whether an admin accepts a new account, now follow the member's own
domain (`checks_addresses` in `app/domain_config.py`). They used to follow the domain a request came in on, so where one
domain asks and another does not, logging in, changing an address or joining with a code on the other skipped the check.
The pages only an accepted account may use (`approval_required` in `app/utils.py`) follow it too. Somebody waiting for an
admin's approval is no longer logged in by an OAuth provider, as the password form never did.

**`silence users`**, a permission that can be limited to a domain and that no existing role is given: its holder
silences an account from its profile and lifts it, with the silence that admins and the admin APIs already used. Holders
of `administer all users` get the same control there. Somebody who holds only the first also gets "Report to the admins",
on the profile and in the menus of the account's posts and comments: an ordinary report on the account, escalated from
the start. They are told when it is closed, not how or by whom (`app/shared/site_moderation.py`).

A role that comes with a subscription no longer protects its holder from somebody who holds a permission on one domain;
a role an admin gave still does (`holds_given_grant` in `app/permissions.py`). Where tiers carry roles, a domain's own
staff could until now not ban, edit, delete or act on the reports of any paying member there. They still cannot reset
the password of one, as the link would sign them in with the member's roles (`may_reset_password`).

**Member sites** (2026-12-29, migration `c3f8a5d1e7b4`: the table `member_site`, and `offer.includes_site`, off on every
offer until an admin sets it). An offer can include a site: on Admin > Domains an admin links a hosted domain to a member
who subscribes to it, and the member administers that domain and no other (`app/member_sites.py`). Linking makes a role
with fixed powers, which comes and goes with the subscription, grace included. It cannot be edited, deleted, granted to
somebody else or put on an offer. A linked domain can be neither deleted nor made the default domain until it is
unlinked. Somebody who runs a site is protected as staff are from others who hold a permission on one domain
(`holds_staff_grant`), but may still be blocked by other members.

When that member's subscription ends, their site is frozen (2026-12-30, migration `d7b1f4a9c2e6`: `member_site.last_day`
and `told`, `member_subscription.cancelled_at`; `app/member_site_states.py`, run by `flask send-queue`). They stop
administering it, nobody new can join it, and its members carry on. Subscribing again within `member_site_freeze_days`
(30, set on Admin > Domains) gives it back. After that a site that was not paid for is kept, and the admins run it; one
whose member cancelled, or brought the name, stays frozen, and those who manage domains are told whose the name is. The
member is told by notification and email when it freezes, 7 days before the end and at the end, and sees the dates on
their Subscription page. Admin > Domains shows each site's state, and corrects the reason where it was recorded wrongly.
A cancellation made in Stripe's billing portal or at PayPal counts as the member's own (`SubscriptionEnded.by_member`,
from what the provider says); it was recorded as a failed payment, which would have cost them the name.

A domain's description (the "Tagline" on Admin > Site) keeps only the formatting a post may have (`current_branding`).
Pages wrote whatever was in it, so somebody who could only edit one domain's branding could run a script on its pages
or send its visitors elsewhere.

An offer that includes a site is for admins alone to change or hand out, as is one that carries a role a payments manager
does not hold (`may_manage_offer`).

The HTML filter for posts, comments, messages and profiles drops CDATA sections, comments, doctypes and processing
instructions (`allowlist_html`). A browser ends a CDATA section sooner than the parser does, so a tag inside one reached
the page unfiltered, from any server that federates with this one. The content policy kept it from running a script, but
not from adding a form or a redirect.

The admin home page shows the server's load, disk, plugins and usage only to somebody an admin gave a role, no longer to
members who hold one through a subscription.

Such a role makes nobody staff to other members either. A member can block a paying member through the client APIs and a
shared blocklist, which refuse only somebody an admin gave a role, and a community's moderators can act on a report about
one. A blocklist someone already follows blocks such a member once they are added to it again, or it is joined again.

### 2.4 API contract changes (for client developers)

- **The C2S outbox.** `POST /u/<name>/outbox` (`application/activity+json` or `application/ld+json`) with a
  bearer token from `/oauth/token`: 201 and `Location` on success; 401 a bad token, 403 another's outbox, another
  actor in the body or a scope that does not cover the activity, 415 another media type, 422 an unknown object or
  an unsupported activity. A `GET` of the same outbox with the owner's token (`read:statuses`) is never cached and
  lists their followers-only microblog posts too; any other token reads the public outbox (spec
  `2026-12-18-c2s-api-design.md`).
- **The C2S inbox read.** `GET /u/<name>/inbox` with the owner's bearer token (`read:statuses`): an
  `OrderedCollection` whose `first` is `?page=true`; each page lists up to 50 `Create` activities, newest first,
  and its `next` continues by `max_id` (a Mastodon status id). It holds the posts and comments of the people the
  owner follows, the posts of hashtags they follow and the posts of communities they joined, under their blocks,
  mutes and visibility, never their own. A followers-only object is addressed to followers, never Public. 401 no
  token or a bad one, 403 another's token or one without the scope; never cached. The owner's outbox read also
  lists their comments under their followers-only posts (spec `2026-12-19-c2s-inbox-read-design.md`).
- **The C2S liked read.** `GET /u/<name>/liked` with the owner's bearer token (`read:favourites`): an
  `OrderedCollection` whose pages list up to 50 `Like` activities (`actor`, `object`, `published`: when the vote
  was cast), newest first, by an opaque keyset `max_id`. It holds every post and comment the owner upvoted and has
  not undone, private votes and local-only content included, never a downvote or a deleted object. Without a token
  the count stays as it was; 401 a bad token, 403 another's or one without the scope; never cached (spec
  `2026-12-19-c2s-liked-read-design.md`).
- **Secure mode's minimal person document names `liked`.** The actor document served to an unsigned or
  unentitled fetch keeps the `liked` link, so a C2S client can find the owner's liked collection under
  secure mode; the collection itself still refuses without the owner's token.
- **The C2S following read.** `GET /u/<name>/following` with the owner's bearer token (`read:follows`): an
  `OrderedCollection` whose pages list up to 50 actor ids, the people the owner follows (accepted follows, newest
  first) then the communities they belong to, by an opaque keyset `max_id`; local-only ones included, never a
  pending request, a banned or deleted actor, or a community the owner is banned from. Without a token the count
  stays as it was; 401 a bad token, 403 another's or one without the scope; never cached. Secure mode's minimal
  actor document keeps the `following` address (spec `2026-12-19-c2s-following-read-design.md`).
- **The consent page labels the vote and follow scopes.** `read:favourites`, `write:favourites` and
  `write:follows` get plain-language descriptions like the other scopes, so every scope a C2S app needs is
  described rather than shown by its code alone (a test keeps it so).
- **The consent page says when an app reaches private messages.** The descriptions of `read`, `write`,
  `read:statuses` and `write:statuses` name them, as those scopes read, send, edit and delete them; `read:follows`
  is described too: the people, communities and hashtags one follows, the follow requests, and the blocks, mutes
  and private notes that the Mastodon API's relationships answer.
- **The C2S notifications read.** A local person's actor document names `notifications` (also listed in
  `streams`), `GET /u/<name>/notifications` with the owner's bearer token (`read:notifications`): an
  `OrderedCollection` whose pages hold up to 50 notifications, newest first by notification id: replies and mentions
  as the `Create` of the comment or post, new followers and follow requests as a `Follow`, unread ones marked
  `unread: true`. The same gate as the Mastodon API's notifications decides what is listed; reading marks nothing
  read. 401 without a usable token, 403 another's or one without the scope; never cached. Secure mode's minimal actor
  document keeps the `notifications` address; the consent page labels `read:notifications` (spec
  `2026-12-19-c2s-notifications-read-design.md`).
- **The C2S community reads.** A local person's actor document names `communities` and `communityDirectory` (both
  also in `streams`). With the owner's bearer token: `GET /u/<name>/communities` (`read:follows`) lists the
  communities they joined by title; `GET /u/<name>/communities/all` (`read:follows`) lists every community this
  server knows that they may see, most members first, by the alpha API's community-list gates, and `?q=` searches
  name, title and id; each item is a `Group` with its name, title, description, icon, `joined` and `posts`, the
  address of `GET /u/<name>/communities/<id>` (`read:statuses`): the community's posts as this server shows them to
  the owner, newest first, joined or not (the list timeline's source), 404 for one they may not see. Pages of 50
  by keyset `max_id`; 401 without a usable token, 403 another's or one without the scope; never cached. Secure
  mode's minimal actor document keeps both addresses. Joining and posting stay the outbox's (spec
  `2026-12-20-c2s-communities-read-design.md`).
- **The owner's outbox lists their local-only posts and comments.** Read with the owner's token, `GET
  /u/<name>/outbox` also lists what the public view leaves out for being local-only: stamped local-only, under a post
  stamped so, or in a local-only or private community, unless this storefront hides it from a signed-in reader, and
  in a private community only while the owner is a member there who is not banned. Every owner read (the outbox, the
  inbox, a community's posts) addresses an open object that stays on this server to its community alone, never to
  Public, with only its author approving a quote. The public view and server-to-server answers are unchanged (spec
  `2026-12-20-c2s-outbox-local-only-design.md`, L1-L4).
- **The C2S comment read.** Every post and comment an owner read lists (the owner's view of the outbox, the inbox,
  notifications, a community's posts) names `comments`, the address of `GET /u/<name>/posts/<post id>/comments`
  (`read:statuses`): the post's comments as this server shows them to the owner, the thread the Mastodon API's
  context gives (depth first, each level oldest first; deleted comments, those the owner may not view and everything
  below them left out; at most 2000), each the `Create` of the comment, in numbered pages of 50. A post they may not
  open is 404; 401 without a usable token, 403 another's or one without the scope; never cached. Replying and liking
  stay the outbox's (spec `2026-12-20-c2s-comments-read-design.md`, C1-C6).
- **The C2S notifications read state.** Each notifications item names `notification`, the address
  `<notifications>#<id>` of its row. An outbox POST of `{"type": "Read", "object": "<that address>"}` with
  `write:statuses` (the scope Mastodon's markers ask for) marks read every reply, mention and follow notification of
  the owner up to that row, as Mastodon's "read up to here" marker, and sets the unread count. Anything but the
  owner's own row is 422 `unknown object`; an `Undo` of a `Read` is unsupported. The Read is logged without
  addressing, so served to no one, and never delivered (spec `2026-12-20-c2s-notifications-read-state-design.md`,
  R1-R4).
- **C2S link posts.** An outbox `Create` that makes a post whose object names a link, Lemmy's
  `attachment: [{"type": "Link", "href": ...}]` or a plain `url`, makes a link post with that URL, through the
  shared action the alpha API's link posts use (http or https only; its preview is read as for any link post). A link
  post may have no body; one with neither a `name` nor body text is 422 "Title can't be blank". Replies and direct
  messages share no link (spec `2026-12-20-c2s-link-posts-design.md`, P1-P4).
- **C2S edits.** An outbox `Update` of an embedded `Note`, `Article` or `Page` naming one of the owner's posts,
  comments or direct messages edits it, as a partial update (the C2S rule): each field it names (text, a post's
  `name` and link, `summary`, `sensitive`) replaces the stored one, and the rest are kept. Posts and comments go through
  the shared edit actions, direct messages through the alpha API's steps, and each federates as before. A link can be
  set or changed on a text or link post, but not removed, as with the website's edit (spec
  `2026-12-20-c2s-edit-design.md`, E1-E5).
- **C2S direct messages.** An owner's client reads their conversations with their token (`read:statuses`): the actor
  names `conversations`, a collection of conversations, each with the other person, the last message and whether it is
  unread or a message request, and each a collection of its messages, newest first; `?with=<actor id>` finds the one
  with a person. In the outbox, a `Read` of a message marks its conversation read up to it, an `Accept` of a
  conversation accepts a message request, an `Ignore` hides it until its next message, and a `Delete` deletes one of
  the owner's own messages (spec `2026-12-20-c2s-messages-design.md`, M1-M10).
- **C2S blocking and reporting.** An owner's client blocks a person with an outbox `Block` and unblocks them with its
  `Undo` (`write:blocks`), reads whom they block from the actor's `blocked` (FEP-c648, `read:blocks`, the owner's
  alone), and reports a post, comment, person, community or conversation with a `Flag` (`write:reports`): the reasons in
  `summary`, a note in `content`, and the reported person's server told only when the `Flag` is addressed to them
  (spec `2026-12-20-c2s-block-report-design.md`, B1-B7). With it, two fixes: the website's report of a person now
  tells their server when asked to, which it offered and did not do, as does the Mastodon API's `forward`; and a
  comment reported through an API for minor abuse alerts the administrators, as a post does.
- **The C2S timeline and Tube reads.** An owner's client reads the website's lists apart, with its token
  (`read:statuses`): the actor names `followingTimeline`, `localTimeline`, `federatedTimeline` and
  `communitiesTimeline` (the posts of the joined communities on the owner's front page), and `tubeTrending`,
  `tubeRecent`, `tubeSubscriptions` and `tubeLocal`, each built from the same read as its page. A boost is the
  booster's `Announce` holding the post; a Tube item's object carries `duration` when known and `preview` when this
  server stores its picture. 401 without a usable token, 403 another's or one without the scope; never cached. Secure
  mode's minimal actor document keeps the addresses. The inbox is unchanged (spec
  `2026-12-21-c2s-timelines-read-design.md`, T1-T9).
- **C2S reads name only this server's pictures, authors inline, and unread counts.** In what an owner reads with a
  token (the inbox, the timelines and Tube, notifications, community lists, comments, conversations), a picture is
  this server's copy on the owner's domain or is left out: a post's `image`, an image post's, a gallery's and a
  message's pictures (alt text and size kept), avatars, community icons and an episode's cover art. It fails closed:
  an attachment other than a `Link` is a file whatever its type says, and one that does not pair with the post's
  files is kept only when it is plainly our own media. A post's or comment's `attributedTo`, and
  a boost's `actor`, are an embedded `Person` (or `Service`) with `id`, `preferredUsername`, `name` when set and only
  our copy of the avatar; a deleted author stays an address. A video or audio upload stored here also carries a
  `Document` with its file, size and `duration`. The notifications and conversations collections' first documents
  carry `unreadItems`: the unread notifications their pages list, and the conversations with an unread message. The
  outbox, the actor document, pages and federation are unchanged (spec `2026-12-21-c2s-media-design.md`, M1-M7).
- **C2S reads offer a copy of another server's video.** With `VIDEO_COPY_DIR` set, a video post whose file is
  another server's (a video file, or a fediverse `Video` such as PeerTube's; not a video site's page) also carries,
  in what an owner reads with a token, a `Document` (`video/mp4`) at
  `/c2s/video/<post id>/<reader id>.<expires>.<signature>` on the owner's domain, an HMAC of the post, the reader and the time it expires: a day
  after it is given, rounded up to the hour (`VIDEO_COPY_ADDRESS_SECONDS`), 404 after. Playing it answers 503 with
  `Retry-After` while this server fetches a copy of at most 480p (a file of that size when the other server offers
  one, else a transcode to H.264 and AAC in MP4), then the file itself; 404 for anyone else, a reader who may no
  longer read the post, or a copy that failed within the hour. A copy is kept 7 days after its last play and deleted
  with its post, or when its url or type changes; it is served only while the post's url is the one it was made
  from. A file is kept as it is only when it has one video stream (H.264 in yuv420p, Baseline to High); a transcode
  that passes `VIDEO_COPY_MAX_BYTES` is stopped and refused. A fediverse video's own files come before its HLS
  playlist's, and a playlist file without sound is never kept. Web pages and federation are unchanged (spec
  `2026-12-22-c2s-video-copies-design.md`, V1-V7).
- **C2S people's profiles.** A local person's actor document names `person`, the owner's read of anyone's profile
  with what they posted and commented on this server, and the outbox takes an `Update` of the owner's own Person
  (name and about text) with `write:accounts` (spec `2026-12-23-c2s-profiles-design.md`).
- **C2S pictures.** A local person's actor document names `endpoints.uploadMedia` (also in the minimal document
  unsigned fetchers get). With `write:media`, a multipart POST of `file` (and an optional `object` part: an Image
  with its alt text as `name`) stores a picture as the Mastodon API's media upload does and answers 201 with its
  `Location`; `GET` of that endpoint gives the limits (count, bytes, side, alt text, types), and of an upload its
  `Image`. A post's `attachment` may then name up to the site's album limit of the owner's uploads: one makes an
  image post, more a gallery, and a reply carries them in its body; a direct message takes none. The Person
  `Update` takes `icon`, an upload, as the new avatar. Readers' copies of comments list this server's pictures in
  them as `attachment` (spec `2026-12-23-c2s-media-upload-design.md`).
- **C2S downvotes, boosts and saves.** Every item of the owner's reads says whether the owner may downvote it and
  did (`downvotable`, `downvoted`), whether a post may be boosted and was (`boostable`, `boosted`), and whether it
  is saved (`saved`). The outbox takes an `Announce` of a post (`write:statuses`) and its `Undo`, boosting as the
  website does, and an `Add` or `Remove` of a post or comment with the actor's new `bookmarks` as `target`
  (`write:bookmarks`): a save, logged without addressing so that nobody is served it. `GET` of `bookmarks` with
  `read:bookmarks` lists the saved posts and comments, newest saved first, in pages (spec
  `2026-12-24-c2s-votes-boosts-saves-design.md`). The consent page has labels for `read:bookmarks`,
  `write:bookmarks`, `write:accounts` and `write:media`. In secure mode the minimal actor document keeps `bookmarks`,
  and the owner reads it with a Bearer token unsigned, as the other owner reads.
- **C2S sorting and search.** A community's posts and the joined communities' posts take `sort`, one of the
  website's ten post sorts (`hot`, `active`, `new`, `old`, `top_12h`, `top`, `top_1w`, `top_1m`, `top_1y`,
  `top_all`), in numbered pages; a post's comments take `hot`, `top`, `new` or `old`. Each read names the sorts it
  takes (`sorts`), and the comments read the owner's own comment sort setting (`defaultSort`). Without `sort` every
  read is as before. The actor's new `search`, with `read:statuses`, finds posts (the most relevant first) or people
  (`type`), among what this server holds, as the website's search does (so not the posts of a community the
  owner is banned from); it fetches nothing from other servers. Secure
  mode's minimal actor document keeps `search` (spec `2026-12-24-c2s-sort-search-design.md`).
- **C2S notifications of every kind.** The owner's notifications collection now lists every kind the website shows,
  not only replies, mentions, follows, follow requests and votes: each item names its kind (`notificationKind`:
  `comment`, `reply`, `mention`, `follow`, `follow_request`, `post_by_person`, `post_in_community`,
  `post_in_topic`, `message`, `ban`, `unban`, `new_moderator`, `moderation`, `answer`, `reminder`, `report`,
  `report_escalation`, `registration`, `post_to_approve`, or `other`). A watched person's, community's, topic's or
  feed's new post is its `Create`; any other kind is an `Object` with the website's text as `name`, its link as
  an absolute `url`, `published`, `unread` and its read position. The unread count counts what the list lists.
  A Web Push subscription whose alerts include `piefed: true` is pushed every kind, the payload naming its kind
  (`piefed_kind`); one without is pushed the Mastodon kinds as before, and the subscription answers name
  `piefed` only once it was set (spec `2026-12-24-c2s-notification-kinds-design.md`).
- **A pushed direct message names its conversation.** A Web Push payload for a direct message also carries
  `piefed_conversation`, the conversation's address as the owner's conversations collection names it, and
  `piefed_message`, the message's read position there, so an app can answer or mark it read from the notification
  without guessing the conversation; every other payload is as before (spec
  `2026-12-31-c2s-push-conversation-design.md`).
- **C2S notifications embed the follower.** A new follower's or follow request's `Follow` in the owner's
  notifications collection now embeds its `actor` as a post's author is embedded (`id`, `preferredUsername`, `name`
  when they have one, `icon`), so an app can name them as Web Push does (spec
  `2026-12-19-c2s-notifications-read-design.md` N4).
- **C2S `proxyUrl` and a tag's posts.** The owner's actor names `endpoints.proxyUrl` (`POST /u/<name>/proxy`, a
  form body with one `https` `id`, the owner's token with `read:statuses`): what the address names, a post, comment,
  person or community, as the owner's reads show it (a comment as its post's `Create` with `highlight`), from what
  this server holds or else fetched once from its own server through the guarded fetch; anything the owner may not
  see, or on a banned server, answers 404 like an address that names nothing. 30 requests a minute per account
  (429 with `Retry-After`). `tagPosts` (`GET /u/<name>/tag?name=`) lists a hashtag's posts as the website's tag page
  shows them, newest first in numbered pages. Secure mode's minimal actor document keeps both (spec
  `2026-12-25-c2s-links-design.md`).
- **C2S blocks of communities, servers and websites, mutes and keyword filters.** The owner's outbox takes a
  `Block` of a community (its address), a server (its root address, `https://host/`) or a website (a `Link` whose
  `href` is on it), as the website's blocks, never delivered, and its `Undo`; an `Ignore` of a person mutes them
  until unmuted, their notifications too, and its `Undo` unmutes (`write:mutes`; an `Ignore` of anything else still
  hides a conversation); a `Create`, `Update` or `Delete` of a `Filter` (`name`, `keywords`, `places` of home, posts
  and comments, `action` warn or hide, `endTime`) makes, replaces or deletes one of the website's keyword filters,
  with its checks (`write:filters`). The actor names `blockedCommunities`, `blockedServers`, `blockedWebsites`,
  `muted` and `filters`, the owner's lists in numbered pages (`read:blocks`, `read:mutes`, `read:filters`; secure
  mode's minimal document keeps them, and the owner reads them, and each filter, unsigned with the token). A community, server, website or person hidden on the side of the server the request comes to is answered
  as one never known, by a block, an undo and the lists alike. The owner's timelines, search, a community's posts, a tag's posts, Tube and a
  thread's comments apply the filters the website applies to that page: a post caught by a "hide completely" filter
  is left out, any other caught item is marked `filtered` with the filter's name (a comment is always marked, as the
  website collapses it). The consent page describes the new scopes, and `read:blocks`/`write:blocks` now name
  communities and websites too (spec `2026-12-26-c2s-mutes-filters-design.md`).
- **C2S polls.** Each poll an owner reads carries `voted` (the choices they voted for), `votable` and `localOnly`.
  The outbox takes a vote as FEP-9967 has it, a `Create` of a `Note` with `name` (a choice) and `inReplyTo` (the
  poll) and no `content`, one per choice in a poll of several answers, through the shared vote, answered with the
  poll as the owner now reads it as `result`; and a `Create` of a `Question` to one community makes a poll with the
  website's limits (2 to 15 choices of up to 200 characters, `oneOf` or `anyOf`, `duration` one of its seven,
  `localOnly`). Both under `write:statuses` (spec `2026-12-26-c2s-polls-design.md`).
- **C2S feeds and topics.** The owner's actor names `feeds` (the feeds they made or subscribed to),
  `feedDirectory` (the public feeds of the domain they read) and `topics` (the website's topic tree, each node an
  `OrderedCollection` with its communities and `children`); each feed is a `Feed` with its communities, `subscribed`,
  `owned`, `public`, `sensitive` and `nsfl`, and a feed's or a topic's `posts` page lists its posts as the website's
  feed and topic pages do. The outbox subscribes to a feed with a `Follow` (`join_feed`, as the website's Subscribe;
  `Undo` leaves), makes one with a `Create` of a `Feed` (or a bare `Feed`) through `make_feed`, edits it with an
  `Update` (fields left out keep their value), deletes the owner's own with a `Delete`, and puts a community into a
  feed or takes it out with an `Add` or `Remove` whose `target` is the feed. Follow under `write:follows`, the rest
  under `write:statuses`; secure mode's minimal actor keeps the three addresses (spec
  `2026-12-26-c2s-feeds-topics-design.md`).
- **C2S flair and events.** A community's item names its flairs under `lemmy:tagsForPosts`, as its `Group` actor
  does, and its posts read takes `flair=<a flair's id>` for that flair's posts. A post's `tag` may name the
  community's flairs (`lemmy:CommunityTag`) on a `Create` and an `Update`, and an `Update` without `tag` keeps the
  post's flair and hashtags, which an outbox edit used to remove. The outbox makes and edits event posts from an
  `Event` (times with an offset, kept in UTC; zone, online link or address, cost as `joinMode`, attendee limit, a
  'More info' link, a picture as banner) with the website's event form's checks and words, refused where the
  community's server takes no events. The reads leave out posts of flairs the owner hid, but in a read of that flair,
  and the community, feed, topic and joined reads now list event posts, which the Mastodon API still leaves out (spec
  `2026-12-27-c2s-flair-events-design.md`). An event's links, on the website, the C2S outbox and the alpha API alike,
  now pass the checks every stored post link passes (a host a browser reads as written, a domain not refused, at most
  1024 characters), in the shared post code and in the event form, which names the field.
- **C2S moderation.** A community's moderators and owner, and holders of the site permissions the website asks for,
  moderate through the outbox with the activities peers already send: a `Delete` of someone else's post or comment
  with the reason in `summary` removes it (its `Undo` restores it), `Lock` locks a thread or one comment's answers,
  `Add`/`Remove` with the community's featured collection as `target` pins and unpins, `Block` of a person with the
  community as `target` bans them (`summary` the reason, `endTime`, `removePosts`, `removeComments`; its `Undo`
  unbans), `Accept` of a held post approves it, and on one of a community's open reports `Accept` resolves,
  `Reject` ignores and `Flag` escalates. Read items carry `moderation`, the acts the reader may take; a community
  item names its `reports` and `bans` to whoever may work them; every actor names a `reviewQueue`, read only by those
  who may approve. Each act keeps the website's permission check and goes through the code the website uses: its ban
  and unban, approve and escalate moved into `app/shared/community_bans.py`, `app/shared/post_review.py` and
  `app/shared/report.py` (spec `2026-12-28-c2s-moderation-design.md`). In secure mode the three moderation reads
  (reports, bans, the review queue) take the owner's Bearer token as the other owner reads do, and the minimal actor
  names `reviewQueue`; a test holds every owner read under an actor to that list.
- **C2S account settings.** Every actor names `settings`, the owner's account settings, read under `write:accounts`:
  what is shown (NSFW, NSFL, bot, reposter and AI-generated posts, low-quality communities, posts already read,
  followed hashtags in Home, content languages, a community-name filter), the default sorts and home filter, the
  reply thresholds, privacy and discovery (the user list, search, approving followers, federating votes, who may send
  private messages, what the profile shows, microblog privacy) and the two mails, with the content languages to
  choose from and the website's pages for the password and email address, two-factor sign-in, export and deleting the
  account, which stay on the website. An `Update` of the `Settings` in the outbox changes what it names, with the
  website's choices and side effects (posts' `indexable`, the restricted-country rule for NSFW, the caches), all or
  nothing; the log keeps only its address (spec `2026-12-28-c2s-settings-design.md`).
- **C2S emoji reactions.** A read post or comment carries its `reactions` (each emoji, its count, a custom one's
  image), `reacted` (the reader's own) and `reactable`; a `Like` with the emoji in `content` reacts, as the website's
  reaction does (the member's upvote carrying it: set over a plain upvote, replaced by another, over a downvote the
  upvote), and its `Undo` takes the reaction and the vote back. Only one Unicode emoji (the `emoji` package) or a
  custom emoji this server holds an allowed https image of is taken; a `Dislike` with one is refused. Every actor
  names `reactionEmoji`, the owner's picker under `read:favourites`: the website's popular emoji (one list for both),
  the owner's favourites and the website's search; the settings' `accountPages` names the favourites page. Also fixed:
  a vote taken back without an emoji left its reaction shown; a custom emoji's reaction went out without its `Emoji`
  tag, so peers without it showed the bare `:token:`; the classic interface never marked the member's own reaction
  (spec `2026-12-28-c2s-reactions-design.md`).
- **C2S: running a community.** Every actor names `communityForm`, what making a community takes for the owner
  (under `read:follows`): whether they may now, with the website's words when not, the languages and joining
  processes to choose from, whether NSFW and NSFL may be chosen, the limits and the announce tick's first value. A
  community item names `management` (`edit`, `moderators`, `flair`, `delete`, as the website allows each), and with
  them `communitySettings` (its editable settings) and `moderatorList` (its moderators, each with `isOwner` and what
  the owner may do to them, and its `owners` address). In the outbox, a `Create` of a `Group` (or a bare `Group`)
  makes a community through the website's own create code, pictures from the owner's uploads, announced only when
  `publicize` is true; a `Delete` of one deletes it for good as the website's Delete does; `Add` and `Remove` of a
  person with its moderators collection as `target` add and remove a moderator (notified, logged, federated), and
  with the owner's `owners` address make and unmake an owner; `Create`, `Update` and `Delete` of a
  `lemmy:CommunityTag` make, change and delete a flair. The website's create page, its address checks, its Remove
  owner button and its flair pages now call shared functions (`create_local_community`, `refuse_community_address`,
  `remove_owner`, `save_flair`, `delete_flair`), unchanged. An `Update` of a `Group` edits a community through the
  website's `edit_community`: what it names changes and the rest stays; an NSFW or NSFL mark can be cleared but not
  set while the site's switch is off, as on the website (and a `Create` never sets one then); the title and
  description are its moderators' alone; pictures as on Create, `null` removing one; the answer is the settings read.
  For an owner who may add moderators, the moderators read names `search`, `<moderators>?q={query}`, which finds the
  people to add as the website's Add moderator page does (`potential_moderators_query`, now shared with that page):
  any account by name (taken literally on both: `%` and `_` are no longer wildcards), unsearchable ones included, or a remote one by its address, never a banned or
  deleted one, an account hidden here, nor a local-only one for a community that is not; each offered `add` unless
  they moderate it already; a blank query finds nobody; paged as the people search is, 50 a page. **Co-owners may not remove each other** (the Owner,
  2026-12-29): removing a moderator who owns the community is now only for that owner themselves or a site admin
  (`moderate all communities`), on the website, in the alpha API and through C2S alike, all through
  `remove_mod_from_community`; another owner is told "Only a site admin, or the owner themselves, can remove an owner
  of this community." The last owner still cannot go, and the alpha API's ban no longer bans a moderator of the
  community, as the website's and C2S's never did. Whether a member may make a community is asked of their home
  domain's email and approval rules (spec `2026-12-28-c2s-communities-design.md`).
- **A banned author may not restore their content.** An author banned from a community may no longer restore a post
  or comment they deleted there (website, API, or a federated Undo); a ban that removes content now leaves what is
  deleted already instead of overwriting who deleted it. Over federation, an author's Undo no longer restores a
  moderator's removal, and an admin of the author's instance undoes only a delete from that instance.
- **Polls are listed, and close for every caller.** The shared keyset listing lists polls, so the C2S reads, a
  Mastodon app's timelines and the website's lists show them; only the alpha API's `get_post_list2` still leaves
  them out, and events stay out (the Owner, 2026-12-26). A poll that has ended takes no vote from the website's
  route or the alpha API either: it says "This poll has ended." (only the Mastodon API's route checked before). A
  poll's `votersCount` counts people: its votes in a poll of one answer, the people who voted in a local poll of
  several, and none for a remote poll of several, whose voters are not known here.
- **Web Push deliveries are logged.** Each queueing of pushes is logged at INFO with the notification ids, and each
  delivery with what became of the person's subscriptions: sent (the push service answered 2xx), refused (any other
  answer but 404 and 410, with its statuses, such as a rate limit's 429: until 2026-12-26 these were logged as sent),
  failed (no answer), forgotten (the push service's 404 or 410), or skipped as unusable (a revoked, unusable or onion token), unwanted (its alerts or policy) or hidden on its
  domain; or that the notification was not found or its kind is not pushed. Ids and counts only, never a title,
  body, person or endpoint, so a notification that was never pushed can be traced.
- **Private messages past a block, and edits of muted ones.** The alpha API's `POST /private_message` and `PUT
  /private_message` now refuse a message or an edit when either person blocked the other ("You cannot message this
  account."), as the web chat does, and an edit needs what sending needs. An edited message no longer notifies a
  local recipient who muted the conversation or has not accepted it, as a new one does not. Editing a message with no
  recipient is not found, instead of saved and then an error.
- **`notif_type` 15, a moderation notice.** `GET /api/alpha/user/notifications`
  now returns it. `notif_subtype` is the modlog action, such as
  `delete_post`; `notif_body` is the notice; `reason`, `post_id` and sometimes
  `comment_id` come with it. `author` is the recipient, because the moderator is
  not named. A client that lists unknown types should show `notif_body`.
- **Internal errors are a generic 500.** Any exception that is not a
  deliberate refusal is logged in full and answered
  `{"code": 500, "message": "internal error"}` instead of echoing its text.
  Deliberate validation errors keep their message and status 400 (D895,
  `31e842fa`; earlier `d2d269d7` for `activity_result`, D187). Invalid client
  input such as an unparseable `page_cursor` stays a 400 (`f8353ce6`).
- **`resolve_object` needs a token** (see above, `c092b039`).
- **No session fallback for a bad token.** An image upload or delete with an
  invalid bearer token is refused instead of falling back to the browser
  session (D880, `68a0f066`). The alpha API keeps answering bad credentials
  with its 400 `incorrect_login`, not 401.
- **Logout** with a token that has no `jti` is a 400 instead of a false
  success (D1182, `da94895c`).
- **Comment views gain `filtered`**, mirroring the post API's flag: true when
  a "hide completely" reply filter matched (`43512918`).
- **Poll votes**: a vote is accepted only from a user who may reply in the
  poll's community (PERM-2, `530d06e8`). A single-choice vote for a
  non-integer or unknown choice is a 400 (D415, `9991ec20`).
- **Post and event URLs** submitted through the API must use `http` or
  `https` (`baf0e5cd`).
- **Distinguish**: a comment's distinguished flag is honoured only for users
  who pass `can_moderate`; otherwise it is ignored (D551, `80de7f08`).
- **Moderation**: an author restoring a moderator-removed post gets 403
  (`758367a5`); banning an admin requires admin, and user 1 cannot be banned
  (`9dcaa2e9`).
- **`image_alt_text`** is always applied to the post's image (D856,
  `63e81deb`).
- **Community edit**: the shared `edit_community` now sets every setting the
  web form sets, so an API edit can change them (D641, `5cbe9c0a`).
- **Feeds**: renaming a subscribed feed is refused (`b9ff5cd5`); NSFW/NSFL
  feed creation follows site policy (`31374f29`).
- **Leaving a community** you are not in is an idempotent success, not a 500
  (D598, `d1bcf6eb`). Repeating a post delete or restore is a no-op
  (`b021f31c`).
- **Upload size**: bodies over `MAX_CONTENT_LENGTH` get a JSON 413
  (`82301ada`).
- **Many "id nobody holds" 500s are now 400 or 404**, for example six view
  helpers (`50e941ff`) and nine query-string integer sites (`856361e2`).
- **Permission refusals** are logged at info level without a stack trace or
  Sentry event (D537, `76b12379`); this is server-side only.
- **Followers-only content** is "not found" to a caller who may not see it,
  including in `resolve_object` (`9620ffcc`, `5b82c286`). In a thread, a
  hidden reply is a stub with neutral creator, community, post and count
  objects, never nulls (`453b1d08`). The user API obeys the same predicate
  (`f7ed8cd4`).
- **New `extensions` fields** on posts and replies: `content_warning`
  (`4bfd238c`), the gallery's images (`2e8ba47f`; every picture of a gallery
  post, or the images beside a link) and, for podcast episodes,
  `podcast.credits`, listing only verified credits (`dcfa5b5b`).
- **Gallery posts.** On create and edit, `gallery` ([{url, alt_text}], two
  to `max_album_images`) is every picture and makes the post a gallery; `url`
  is not used beside it. On edit, leaving it out keeps the pictures; fewer
  than two is refused. A gallery post's `url` is its own page, as v1.8.10 gives
  it, and its `gallery` (v1.8.10's url list) and `extensions.gallery` list
  every picture.
- **Quotes.** Posts and comments show the id they quote, except when deleted
  (`3ee7755c`, `18c4b541`).
- **Language variants.** Posts and comments return their language variants
  (`0f652577`).

**New client APIs.** Each follows its own platform's shapes and errors, with
PieFed's visibility rules (blocks, bans, NSFW and NSFL settings, private
communities, local-only content, the domain's rules) and writes through
`app/shared/`, as the web and `/api/alpha` do. The specs give every mapping.

- **OAuth 2** (W0.2, `bd9e7096`): `POST /api/v1/apps`, `/oauth/authorize` (a
  CSRF-protected, frame-denied consent page), `/oauth/token` (authorization code
  with PKCE for public clients, refresh, client credentials), `/oauth/revoke` and
  `/.well-known/oauth-authorization-server`. Redirects are matched exactly; codes
  are single-use and last ten minutes; tokens are stored hashed. Mastodon's scopes
  are known; `admin:*` map to a role (2.2), Pixelfed's `security:*` grant nothing.
  The consent page names each scope once: its label and code, or its code alone when it has no label;
  `read:statuses` and `write:statuses`, which a C2S client asks for, have labels.
  Every answer sent to an app's redirect, a code or an error, names the server in `iss` (RFC 9207), as the metadata's
  `authorization_response_iss_parameter_supported` says, so an app can refuse a code another server gave.
- **Mastodon `/api/v1` and `/api/v2`** (W1, spec
  `2026-11-07-mastodon-client-api-design.md`, rulings M2 to M8): accounts,
  instance, timelines (home is people followed; each joined community is a list),
  statuses and threads, notifications, search, media, favourites (upvotes),
  boosts, bookmarks, follows, blocks, mutes, follow requests, markers, filters and
  push. A titled post shows its title in bold; a status naming a community is a
  post there, otherwise a microblog post. A status id is a snowflake over posts
  and comments (`a2a3b65d`, `5c531097`). Not served: emoji reactions, admin
  routes, reblogs as entries in home.
- **Pixelfed** (W1.4, spec `2026-11-10-pixelfed-app-design.md`): `/api/v1.1`,
  `/api/v1.2`, `/api/pixelfed/v1` and `/api/v2.1/config` for its official app,
  PixelDroid and Fedilab: its account and status extras, direct messages on
  PieFed's chat (`/api/v1.1/direct/*`, one to one; group chats refused), and
  stories. Uploads named without an extension are known by their declared
  picture type (`d10266d2`).
- **PeerTube `/api/v1`** (W2, specs `2026-11-09-peertube-read-api-design.md`,
  `2026-11-09-peertube-login-design.md`, `2026-11-10-peertube-upload-design.md`):
  config, videos with `files[]` per resolution, channels (communities), accounts,
  comments, search, subscriptions (joins), ratings (votes), watch history (read
  marks), notifications (four kinds), the local client with the password grant
  (rulings P1 to P5), and resumable uploads (rulings U1 to U3). TubeLab is left out
  (P4).
- **Lemmy `/api/v3`** (W3, spec `2026-11-10-lemmy-v3-design.md`, rulings L1 to
  L4), over `/api/alpha`'s handlers, for any caller: login, site, feeds, posts,
  comments, votes, saves, read and hidden marks, follows, blocks, search, inbox,
  settings, reports and pict-rs-style image uploads. Moderation and admin
  endpoints answer `not_found` and the report count is zero (L2; W3b later).
  Polls, galleries and events show as the nearest Lemmy post.
- **gpodder.net `/api/2`** (W4, spec `2026-11-12-gpodder-sync-design.md`, rulings
  G1 to G4): sign-in by HTTP Basic with an app password, or the `sessionid` cookie
  `login.json` sets; devices; one subscription list per person shared by their
  devices; episode actions. Failed sign-ins are counted per address and account
  and refused with 429 past 20 an hour, before any password is tried.
- **PeerTube additions for P2Play** (`c9683362`): `GET /api/v1/users/me/videos`
  lists the signed-in person's own videos, and `POST /api/v1/videos/<id>/abuse`
  (PeerTube's older report endpoint) reports a video through PieFed's report
  queue and answers `{abuse: {id}}`. While HLS is on (2.2), a video's
  `streamingPlaylists` lists its HLS master playlist (`8e94a322`).
- **Mastodon `source_url`.** `/api/v2/instance` reports the site's source URL
  (2.2, `b65b4fd6`); it was upstream PieFed's repository whatever the site ran.

**Errors under each API's prefix** (route-fuzzing track, section 4). Each API
now answers its own error format wherever a request lands under its prefix:

- A path under a prefix that names no route is that API's 404, not the site's
  HTML page: `{"error": ...}` for Lemmy `/api/v3` and OAuth `/oauth/`, alpha's
  `{code, message, status, error}` for `/api/alpha/`, Pixelfed's `{"error":
  "Record not found"}` for `/api/v1.1/` and `/api/pixelfed/`, and a
  problem+json body for `/api/v1/` and `/api/v2/` (`4ea9d208`). A method a route
  does not take is that API's 405 the same way (`5b9800bf`). `/oauth/authorize`
  is a web page and keeps the site's pages.
- Every PeerTube error is `application/problem+json` with `type`, `title`,
  `detail`, `status` and `code`, keeping `error` for older clients
  (`5bcbe96d`).
- alpha's 28 placeholder routes (not yet implemented, or renamed) answer alpha's
  `{code, message, status}` and keep `error` (ruling FR4, `33099b72`).

**`/api/alpha` changes from the shared read layer** (W0.1). Moving alpha's reads
into `app/reads/` found five places where it told a reader more than the web does:

- A private community's comments were answered to anyone through
  `/post/replies` and `/comment/list` (`b997abfa`).
- A person's `moderates` named private communities to non-members (`e5b5a86f`),
  and a community's moderators were named when they are private (`9b069476`).
- The person list and search listed accounts that opted out of it (`d68b6871`).
- A person's post and comment counts included what the viewer could not list
  (`69ce7d90`).

Also: the unread private-message count counts messages, notified or not
(`abc4b9a2`), and CORS allows `PATCH` for a browser app's profile update
(`bd140a63`).

**`/api/alpha/suggest_completion`.** `q` is required: without it the call was a
500 (`558b029a`). `post_id` is in the schema, so the people who replied to that
post come first, as the code always meant; before, the field was dropped as
unknown. A post the caller may not see, or one hidden here, answers as one nobody
holds, and so is a post in a private community the caller is no member of;
deleted replies, and followers-only ones the caller may not see, do not count.

### 2.5 Federation and wire-format changes (for other implementers)

**Responses this instance serves**

- **A person's actor names the OAuth endpoints.** `endpoints` gains `oauthAuthorizationEndpoint` and
  `oauthTokenEndpoint` on the person's home domain (C2S, spec `2026-12-18-c2s-api-design.md` §1), kept in the
  minimal document secure mode serves an unsigned fetch, since a client fetches unsigned before it has a token. The
  minimal document also keeps `followers` (its address only), so a C2S client can address a followers-only post. A person's outbox
  now answers `Vary: Accept, Authorization`, and a Create in it of a followers-only object is addressed as the object
  is, not to Public. Under secure mode the owner's bearer-token read of their outbox is served (spec §3): secure mode
  leaves an outbox GET with a bearer credential to the route, which refuses any token but the owner's with secure
  mode's own 401.
- **410 Tombstones.** A deleted local post is served as 410 with an
  ActivityPub `Tombstone`; private, local-only and unpublished posts are 403.
  (The 401 when the author blocks the requesting instance was dropped after
  the rebase, as v1.8.10 dropped it.) Visibility is checked
  first, so a Tombstone never confirms the existence of something the caller
  may not see. `post_ap`, `post_replies_ap` and the post context share this
  gate (D189, D199, D190, `dfcfea20`, `500378d2`). A remote reply's URL
  redirects to its origin and a deleted local reply is a Tombstone (D191,
  `d8649293`).
- **Cache-Control policy.** Every ActivityPub endpoint takes its
  `Cache-Control` from one table: actor profiles 300 s, content objects
  120 s, collections 60 s; 404 and 410 responses are `no-store`
  (D160, D180, D195, `2a0c102a`; D196, `c61e282f`). Feed profiles now send
  `Vary: Accept` (D161, `bc7de449`).
- **Outbox paging.** User, community and feed outboxes keep `totalItems`
  (now a real count, `c51b6ef0`) and their first page inline, and add `first`
  and `last`. `?page=N` serves an `OrderedCollectionPage` of 50 items with
  `partOf`, `next` and `prev`; any value other than a positive integer is a
  400 (D173, `ec61f68e`).
- **Collections.** Feed collections list moderators by `public_url()`, use
  the lowercase id, and the feed outbox is an `OrderedCollection`
  (D183-D185, `4fd38284`). The moderators collection lists real moderator
  rows only, with no synthesised owner (D174, `edb48a79`). A community's
  featured collection lists only published posts (D179, `72310e40`).
  A followers collection hides followers the user has blocked (D182,
  `5da948fd`). A browser asking for an ActivityPub collection is redirected to
  the HTML page (D177, `04bab86a`).
- **Webfinger is stricter.** A resource for another domain is 404 instead of
  serving the same-named local actor (D145, `f19b7f85`); a resource is parsed
  as `acct:` only when it starts with `acct:` (D146, `c90b8e9f`); malformed
  resources are 400 (`a1a5cc48`); private, banned and deleted feeds and
  communities are no longer advertised (`f466144d`, `b34eba8d`); a user's
  private-voting `alt_user_name` no longer resolves (D166, `1997fa7f`); feed
  names match case-insensitively (D148, `6ce23f2a`).
- An ActivityPub request for a remote user's profile, `/u/<user@host>`, is a
  400, as it already was for remote communities (D156, `b804d904`). An HTML
  request by a signed-in user resolves the remote handle instead
  (`0254fdec`).
- An ActivityPub GET no longer creates an `Instance` row for its caller
  (D193, `8c90ca20`).
- **Gallery posts** (type 7) carry every picture, in order, as a `Document`
  (a WebP, AVIF or HEIC as its JPEG rendition); the `Page` form adds a `Link`
  to the post's page, the `Note` form does not. `image` is the thumbnail. An
  incoming post with two or more image attachments is stored as a gallery.
- `/quote_boost_auth` vouches only for quotes this instance recorded accepting
  and answers 404 for anything else (R205, `35abcf19`).
- **JSON-LD content type.** A peer asking for `application/ld+json` gets
  documents served under that type (`91f13054`).
- **Followers-only objects** are served only to a signed fetch by an entitled
  requester, or by anyone they were pushed to. Answers that depend on the
  signer send `Vary: Signature` (`140a090f`, `9cc4b7bc`, `f1506ff8`).
- **Secure mode** (`require_signed_fetch`, see 2.2) refuses unsigned
  ActivityPub GETs. Actor documents fall back to a minimal form (`89cad496`,
  `7705d2f1`). The instance actor, WebFinger, NodeInfo and the site root
  (exactly `/`, a site ban's `target`) stay open.
- **New and completed collections.**
  - A Person names count-only `followers`, `following` and `liked`
    collections (`2d3e2beb`, `acc5900a`).
  - A Group names a count-only `following` collection (`b92b1191`).
  - A user's outbox lists their public posts and comments, and is refused to
    an instance the user blocked (`2d856085`, `eeacf388`).
  - Local posts embed count-only `likes`, `dislikes` and `shares`
    collections, and local comments `likes` and `dislikes`. These are also
    served at their ids (`7775f2bd`, `4760d6ea`,
    `498c295f`).
  - `liked` counts only votes whose last federated activity was a Like
    (`097ff04f`).
- **Private communities.** A private or local-only community's outbox, and
  its featured, moderators and followers collections, are refused
  (`7469b48a`, `63bb5879`).
- **Tombstones.** A deleted local user answers 410 with a Tombstone
  (`96571bc3`). A deleted post's Tombstone carries the type it was federated
  as (`b403c3a0`).
- **New endpoints.** `/private_message/<id>` is served to the parties to a
  DM and is 404 to everyone else (`485b12db`). `/actor/inbox` and
  `/actor/outbox`, which the instance actor advertises, now exist
  (`cf83adf6`, `5930ed07`). `/activities` serves a logged activity only to
  someone its addressing entitles (`67ebc10a`).
- **Discovery links.** Post, profile, community and feed pages advertise
  their ActivityPub id as `rel="alternate"`, in a `<link>` tag and a `Link`
  header, but only when the id is a clean ASCII URL (`c3b48d36`, `19ea9a87`, `e4bd70dc`).
- The instance actor has a name, so Castopod can store it and accept its
  Follow (`e44ff591`).

**Activities this instance sends**

- **Flag shape for chat reports.** Reporting a conversation with "report
  remote" ticked sends the reported member's instance a `Flag` whose object
  lists the reported account's actor first, then the message ids, as Mastodon
  and Lemmy expect (D761, `9390ec0a`, `dbc61619`).
- **Events.** A federated Event omits optional properties it does not have
  instead of sending `null` (D306, `36447ab8`). An event post's URL is
  attached as a `Link` on both send paths (D300, `8f5cc333`), and the new
  "More info" URL is an extra attachment `{type: Link, href, name: "More
  info"}`, read back on ingest (R223, `d8f7a9f5`). A null timezone is
  localised to UTC (D307, `b81a5347`).
- **Announce batches capped at 100.** Our batched Announces carry at most 100
  objects (D54, `63de70d3`). The limit is `ANNOUNCE_MAX_OBJECTS`.
- **Accept re-send.** A re-sent Follow for an already-accepted relationship
  gets the Accept again; one for a pending relationship is logged and ignored
  (D66, `8117d043`).
- An Undo of a Follow carries the original join request's id for every peer,
  not only ovo.st (D89, `2db1e1f4`).
- **Retry policy.** An outbound activity whose connection fails (refused,
  DNS, timeout) is queued for retry on the same exponential backoff as a 429
  or 5xx (D767, `72f23dd6`). Inbox processing never retries in-line (D775).
- **Outbound DNS pinning.** All outbound HTTP through the shared httpx client
  (and the Stripe client) resolves a host once, refuses it if any address
  fails the SSRF guard, and connects only to a checked address. The URL is
  unchanged, so the `Host` header and TLS SNI still carry the hostname, and
  each redirect to a new origin is checked again (R162, `ea802274`). The
  LibreTranslate client is deliberately left unpinned because its endpoint is
  the admin's own, often on a private network.
- Private and local-only communities no longer federate deletes, bans, edits,
  votes, locks, reports, moves, chosen answers or replies to other instances
  (for example `3fc0c331`, `c9929705`, `b80564c6`, `315313d7`, `7db42dca`).
- **RFC 9421 double-knock.** Outbound deliveries and signed GETs are signed
  in the format the peer is known to accept, cavage by default. A 401 gets
  exactly one retry in the other format (RFC 9421 HTTP message signatures),
  and the format that succeeded is recorded in `instance.signature_format`
  (`c0219bec`, `e64c7afc`).
- **Followers-only posts** written here federate to the author's followers
  (and anyone mentioned) only, never through the community. The same goes for
  their replies and Deletes (`0361f082`, `40eb0c78`, `c3692897`). Activities
  about a followers-only object (votes, moderation, poll votes) are not
  relayed to a community's followers (`02d768da`, `0b9c0622`, `c2daf129`).
- **Relay subscriptions.** The instance actor sends Follows to relays. A
  Mastodon-style relay Follow is addressed to nobody, as Activity-Relay
  requires (`6d1c89bb`, `fc40cac3`).
- **Discovery sync.** The instance actor follows and unfollows synced PeerTube
  channels and Castopod podcasts. A Follow that a peer refuses outright is
  shown as "Could not deliver" and is retried after a week (`34e755db`,
  `3ec16fd5`).
- **Moderator edits of a local community** are relayed as the community's own
  Update, carrying only what was applied (`8c9f5dfa`, `0f91cd1c`).
- **Capped responses.** A federation delivery reads at most a capped response
  body, and a delivery that cannot be sent is not requeued (`c9e1b9c6`,
  `acf8e6f7`).

**Activities this instance accepts**

- **A community's `theme` is stored only when it names a shipped theme** (or
  `piefed` or `disabled`). Any other value, including a non-string, is
  ignored and the stored theme kept. Previously any string was stored and
  later used to build a stylesheet path. A local community in a custom theme
  federates its base theme's name, never the `custom:<id>` it stores
  (`d400bb62`).
- Followers-only and direct content is refused at ingest rather than stored
  as if public (`65c524b1`). Direct messages are unaffected.
- An inbound Announce of a list refuses nested lists and processes at most
  100 objects (D54, `63de70d3`).
- Content fetched outside the inbox (resolve, search, outbox backfill) must
  pass the same author gates as an inbound Create; a refused item is skipped
  and logged (PERM-3, PERM-4, PERM-5: `14d1aa32`, `aad727a4`, `f9636a51`,
  `655c22ec`). Backfill requires the moderators collection to be on the
  community's own host (`e698f32d`) and walks a paged outbox from `first`
  along `next` until 50 items or 10 pages (`055e0937`).
- An inbound edit to an existing post is refused when the editor may not
  post in the community, as reply edits already were (D141, `cf9ff80a`).
  Federated reply Updates follow the post rules (D249-D253, `3a556482`).
- A reply Create carrying `repliesEnabled` stores it (D269, `a7258221`).
- A second vote in a single-choice poll replaces the earlier one (D120,
  `d8ac9d2a`).
- Boosts of microblog posts by followed accounts are ingested and surface in
  the feed, and an Undo of such a boost is handled (`f1d8cb26`, `a1f5eb35`,
  `b8bcd7ce`).
- Many malformed inputs that used to raise are now refused and logged: an
  Announce with no id, type or actor (`4ede2bc1`, `07ebcdd7`), an
  Accept/Reject of an untyped object (`4e12249d`), a `name: null` post
  (treated as untitled, D258, `69fe67ae`), an empty `contentMap`
  (`ec09c177`, `3bbd157d`), a nameless Hashtag (D246, `409b03f2`).

Since the register closed:

- **Signatures.** RFC 9421 signatures are accepted inbound (`466beb8a`). For
  LD signatures:
  - every signature option is hashed, as Mastodon does (`c9d97c6d`);
  - an expired signature is refused (`3eaa085f`);
  - an LD signature is honoured only for documents whose JSON it actually
    covers (`239c756b`);
  - an LD-accepted activity takes its content from the origin (`8fb40d77`);
  - the standard JSON-LD contexts are served locally, and a context named by
    an incoming document is never fetched (`e8b9fc38`, `6e4db969`).

  A signature whose keyId names another host is refused (`c7a8ea9f`). A
  signer's key is refetched once when a new key could cure the failure
  (`e54fa275`, `3b267a61`). Signatures that leave required headers unsigned
  are logged, or refused under `SIG_REQUIRED_HEADERS_ENFORCE` (`d3e67c06`).
- **Dedupe.** An activity id is remembered only after its signature verifies
  and its hand-off succeeds, and dedupe keys are namespaced by actor host
  (`9f904476`, `de44a796`, `e98705d2`).
- **Announced activities.**
  - An Announced Create or Update is always refetched and must match the id
    and author it names (`0b153432`).
  - An Announced activity from another host must name an actor on that host
    (`540e7a91`).
  - A cross-origin Announced Delete needs a community moderator and waits
    `cross_origin_delete_delay` unless the origin confirms the deletion
    (`59a6cbec`, `38b61625`).
- **Trust of hosts and inboxes.**
  - A remote actor's or instance's inbox is trusted only on its own host
    (`616949e1`, `c0b51cda`).
  - An actor found by WebFinger is stored under the handle its own server
    confirms (`72287130`, `5dcbeb53`).
  - A lookalike host is no longer taken for this instance (`027398b3`).
- **New activity handling.**
  - A remote actor's Update of itself refreshes its profile, key and inbox
    (`699f1c2f`).
  - An Undo of an EmojiReact takes the reaction back (`adb84a5d`).
  - An Undo of a Flag withdraws the report while moderators have not acted on
    it (`47f461b2`).
  - An Undo of an Add or Remove reverses the sticky, moderator or feed change
    (`459cb5fd`).
  - A Group that deletes itself becomes read-only (`f81c43ef`).
  - A federated Remove may not leave a local community with no moderators
    (`7b20d125`, `7edbaae8`).
- **New object types.** An activity with an array-valued `type` is dispatched
  (`edcb3580`). A Castopod Podcast actor is accepted as an author
  (`4c55f937`). An Application actor is a bot user unless it stands for a
  whole server (`7b67e5d7`). A Create of `Audio`, `Image`, `Document` or
  `Video` becomes a post (`cc3d0292`). `quote` ids and `contentMap` language
  variants are stored (`3b824624`, `aad1aa31`).
- **Relayed content.** A relay's Announces are stored as relayed posts.
  When a forward from an accepted relay has no verifiable LD signature, the
  object is fetched from its origin instead of being refused (`027478a3`,
  `3700c887`).
- **Fixes.** `process_delete_request` is a Celery task again, so a remote
  account deletion no longer crashes `/inbox` (`c23b1261`). Create and
  Announce ids up to 255 characters are kept (`49f3bf17`). A peer's published
  date is clamped to now (`5ddb3ddd`).

**From the client-app APIs**

- **Local boosts.** A member's boost is an `Announce` from their own actor to
  Public, cc their followers and the post's author, delivered to every instance
  holding an accepted follower of theirs and to a remote author's inbox; an
  `Undo` naming the same id takes it back, and goes whatever the post later became
  (`f0e49765`, `832ba895`). Only an open post outside a private or local-only
  community may be boosted, and not by someone its community banned or its author
  blocked.
- **Pictures in chat messages.** A message's `Create` and its object carry its
  pictures as `attachment`, one `Document` each; WebP, AVIF and HEIC go out as
  JPEG (`a22c9518`). An incoming message keeps up to four `Image`s, or
  `Document`s of an image type, over https, as links to the picture, fetching
  nothing (`5b87b982`); a peer cannot have an address of ours shown as its picture
  (`f16d7ae9`).
- **Video renditions.** A published `Video`'s `url` lists the 480p and 360p
  copies once they are made, and is updated then (`23d94091`).
- **Internal videos stay home.** A PeerTube app upload marked Internal is
  local-only: the outbound gate refuses any activity naming it (ruling U1).
- **Nodeinfo by agent.** Only Jerboa's and PixelDroid's agents, and Pixelfed's
  own path, are told another software's name (2.3). Servers and crawlers are told
  PieFed, as before.
- **Nodeinfo names this server's source.** nodeinfo 2.1's `software.repository`
  and 2.0's `software.repo` (which PixelDroid reads) are the site's source URL,
  upstream PieFed's unless an admin sets another; `software.homepage` stays
  PieFed's (ruling P1, `b65b4fd6`).

---

### Payments

- Stripe keeps working from the environment until imported, and existing plans and donors
  carry over. Add `PAYMENT_SECRETS_KEY`, then use Import on Admin > Payments.
- Add `invoice.paid`, `charge.refunded` and `checkout.session.async_payment_succeeded` to
  the Stripe webhook, or renewals and refunds won't appear in the ledger.
- `/plan_unsubscribe` and `/stripe_redirect/<plan>` are gone, replaced by POST routes under
  `/donations`. `/stripe_webhook` still answers.
- Deleting an account now cancels its subscriptions at the provider.

## 3. Security fixes

These are the fixes with a security impact, grouped by kind. Twelve carry the
`security:` prefix; the rest were found by the campaign and committed as
`fix:`.

**SSRF and DNS rebinding**
- DNS rebinding past the SSRF guard closed by connection pinning (R162,
  `ea802274`); the NNTP server's image fetch now goes through it
  (`024d0736`).
- The SSRF guard allowed every IPv6 literal, including `[::1]` (`ee3491b8`).
- Anonymous callers could drive outbound fetches through `resolve_object`
  (PERM-1, `c092b039`) and an unauthenticated outbound request in the post
  fragments (`135e5d37`).

**XSS and unsafe markup**
- A remote community's posting warning was rendered unescaped (`|safe`) on
  every post page (`cef41575`).
- A post's teaser paragraph decoded entities and re-rendered them as live
  markup in the feed (`d6a2b164`).
- URL scheme checks: `is_image_url` accepted `javascript:` (`e3136380`);
  three more URL predicates (`a931b8aa`); a peer's post URL (`493fa8f3`) and
  Event links (`01d9c1c3`); API post and event URLs (`baf0e5cd`);
  `File.source_url` (`eca953ae`); object ids on every path (`ad8126e7`).
- SVG uploads that cannot be sanitised are refused (`c0ac3305`).

**Open redirects**
- One origin check for every user-influenced redirect target, replacing a
  substring test (`0c923ae2`, `c0f01c47`), with the admin-configurable policy
  (`5f531bf7`).
- Open redirects on the remote-follow form (`f853cd62`), the share button
  (`d6105784`) and the anti-bot interstitial (`90857103`).

**CSRF on GET**
- Join, leave, join-then-post, feed add/join/leave and all notification bells
  converted to POST with CSRF (see 2.3). A ratchet test now fails on any new
  mutating GET (`e2de0f5c`, extended in `7e38e67d`).
- A GET cleared a post's flair (`da73ba92`); loading an image could make an
  admin sticky a post instance-wide (`7882c145`).

**Authorisation gaps**
- The permission call-site audit's five deferred items, resolved: anonymous
  `resolve_object` (PERM-1, `c092b039`), poll voting with no permission check
  (PERM-2, `530d06e8`), fetched content stored without ban or allowlist gates
  (PERM-3/4, `14d1aa32`, `aad727a4`, `f9636a51`), outbox backfill attributing
  posts to any instance (PERM-5, `e698f32d`, `655c22ec`). Earlier audit
  findings F5, F7, F10, F12 and F13 were fixed (`cf9ff80a`, `1cd3fea6`,
  `4fd3a07e`, `5ec4e845`, `d665128a`); `choose_answer` / `unchoose_answer`
  gained a check (`e4518954`).
- Anyone could silence anyone's post, and a post could be moved into a
  private community (`ff55d3b1`).
- A moderator of any community could undo another community's moderation
  (`f27f6ec1`), or repoint or delete another community's RSS importer
  (`9b9cbf89`).
- An unban anyone could trigger (`c44c0b3b`); a community ban that did not
  stop joining (`3e7a3d29`); a banned account could file reports
  (`00bdbe1e`).
- Any account could put any private conversation in front of the admins
  (`083b71a9`).
- The OAuth signup path bypassed every user-name rule (`d73859e7`).
- `invite_with_chat` and `invite_with_email` now check `can_invite`
  themselves (D632, `8e552fcd`).
- Five form `validate()` overrides discarded `super()`'s verdict
  (`0236e3fc`).
- A username with regex metacharacters could claim feed URLs in another
  user's namespace (`6dcec45b`).

**File and storage safety**
- A peer could delete any file on this server by naming it in a post's image
  URL (`2066742c`), or any object in the S3 bucket (`e85bfd43`).
- Imported ban lists are no longer written into the served media directory
  (D930, `00987ce7`).

**Private community and private instance leaks**
- A private community's page refused to non-members (`b64fd1a2`); private
  communities no longer offered as a post destination (`862c1520`); the
  private-community filter applied for every feed viewer (`2b06afeb`).
- Leaks through the author's RSS feed (`fcfc2823`), the cross-post form
  (`3a79dfd0`), the front page (`5d7d5303`), a profile tab (`1fa1e33b`), the
  embed pages (`da73ba92`), the ical, tag and topic routes (`135e5d37`,
  `17a6dbdb`, `d3583b9e`) and several more (`d6105784`).
- Private feeds hidden from every route that takes their id (`5a6c5289`,
  `ee09d6c8`).
- ActivityPub post and reply endpoints enumerated replies of private,
  local-only, unpublished and deleted posts (`dfcfea20`).
- The private-instance gate extended as listed in 2.3.

**Information disclosure**
- Every uploaded file's URL was enumerable by id (`8e28770c`).
- Internal exception text is no longer returned by the API (`31e842fa`,
  `d2d269d7`) or leaked from a peer's refusal (`915f584e`).
- Passkey endpoints no longer reveal whether a username exists or has
  passkeys (`db2bb045`, `70cde35b`).
- The feed cache key is scoped to the user, not a client-supplied result id
  (`cb35ea12`).

**Token and session revocation**
- A password reset by any route revokes API tokens (`09ded49e`).
- An RSS token kept working after the account was banned or deleted
  (`731b535f`).
- An invalid bearer token no longer falls back to the session (`68a0f066`).

**Client IP and rate limits**
- The client IP was read from client-controlled headers (`6acda199`); the
  rate-limit exemption was a substring test (`0228d697`).
- The registration honeypot was a bypass (`620c8e5e`, `10500e84`).

**Signatures and replay**
- The admin replay refuses an activity that originally failed signature
  verification (D45, `9ad310bb`); a value-truncating Signature header parser
  was fixed (`5e4df446`) and the two parsers merged (D768, `69ced92a`).

### 3.1 Since the register closed

The ActivityPub security track and the fuzzing track found the following. All
were committed as `fix:`.

**Forged or replayed federation**
- **LD signatures.**
  - An expired signature was accepted, and its expiry was not read from what
    was signed (`3eaa085f`, `7e411523`).
  - A signature was honoured for JSON it did not cover (`239c756b`).
  - An LD-signed actor Update could replace a key without a fetch
    (`c7152a45`).
- **Announces.** A cross-origin Announce could inject a Create, Update or
  Delete for another server's content (`06e88459`, `0b153432`, `59a6cbec`).
- **Signer identity.**
  - A signature made for another instance verified here (`67765836`).
  - A keyId could name a different host from its actor (`c7a8ea9f`).
  - An unsigned ChatMessage could claim the fediseer actor (`0f3c49d8`).
- **Stored inboxes.** A remote actor or instance could point its stored inbox
  at another host (`616949e1`, `c0b51cda`).
- **Local communities.** A moderator's Update of a local community could
  replace its key or ids (`361b7b10`).

**SSRF and resource exhaustion**
- A JSON-LD context named by an incoming document was fetched (`6e4db969`).
- Outbound GETs and POST responses had no size or time cap. Every fetch is now
  capped at the transport, with compressed bodies counted and decoded within
  the cap (`f03bb7be` to `cf48b4b2`).
- LD verification normalised arbitrarily nested JSON-LD, whose cost is cubic
  in the nesting. Nesting past 32 levels is now refused (`45d4887a`).
- Fifteen markdown and HTML sanitiser regexes backtracked catastrophically on
  unclosed input, a ReDoS. Each was fixed to run in linear time (`ac6849fa` to
  `26924027`).

- Images up to 179 MP, a few KB on the wire, were decoded at full size.
  Images are now capped at 50 MP, and remote link thumbnails and federated
  images at 16 MP, counting every frame (`4522e3f5`, `cc511621`,
  `a22ffc64`).
- markdown2 constructs with quadratic cost could hold a request for minutes;
  they are neutralised and rendering is capped at 25,000 characters
  (`cd0ffb7d`).
- The NNTP server buffered a line without limit before refusing it, and its
  range commands looked up every number in a client-supplied range
  (`535eefee`, `6587c304`). An API JSON body nested deeply enough to exhaust
  the decoder was a 500 (`f42e2dc0`).

**Ban bypasses**
- `url_is_storable` read a host differently from a browser, so a banned
  domain could pass:
  - written with an ideographic full stop (U+3002) (`c6a023f6`);
  - as a shorthand IPv4 address such as `127.1` (`8732cc39`);
  - with a space or another character no hostname holds (`b7532ce0`,
    `e3d817fa`).
- An IPv6 address in a spelling other than the one banned passed domain,
  instance and discovery bans (`826e9783`, `1743d55f`, `3055db7f`).
- `is_refused_address` allowed IPv6 site-local addresses, `fec0::/10`
  (`115b4a58`).
- Discovery's host check accepted a last label that a browser reads as an
  IPv4 address, all digits or hex (`b42bd82c`, `a826c497`), and a URL
  holding a backslash, which browsers read as `/` (`c0e0f404`,
  `253d9abb`).

**Information disclosure**
- "View source" gave any signed-in member the text of an unpublished post (a
  draft, a scheduled or a held one), and so did translating it; its options
  menu named it. A signed-out link to an NSFW one asked for a login, which told
  that it exists. `refuse_unseen` and `post_refusal` now refuse it first. The
  "more comments" fragment also refuses what its page refuses: removed posts
  and comments, and banned communities.
- The cross-posts of a post, on its page and in the API, named an unpublished
  post with the same link: its community, the words of its title and its
  comments. They list published posts only.
- Stored AVIF images kept the uploader's EXIF and XMP, including GPS
  position (`d3c06d7b`).
- `/activities` served any logged activity to anyone (`67ebc10a`).
- Followers-only content leaked through moderator acknowledgements, the
  modlog, notifications, cross-posts and the purge page (`6805d599`,
  `caad8d68`, `c277b0dc`, `7f1f8c3a`).
- `.env` files, with their secrets, were copied into the Docker image
  (`0c8d8d37`).

**Other**
- A crafted Signature header 500'd a public ActivityPub GET (`5257b848`).
- `is_local()` took a lookalike host for this instance (`027398b3`).
- A peer URL whose browser-visible host differed from the host the ban check
  read could pass a domain ban (`ea159eaf`, `166d491b`).
- A comment's translation was swapped into the page unsanitised (`4ff01d58`).
- The actor-link filters linked handles inside links and code spans
  (`f9065067`), and rewrote handles inside tag attributes such as `alt`
  (`213bead8`).
- A peer's title or name holding a CR or LF, or a body line of whitespace and
  a dot, could end an NNTP reply early and inject lines into it (`5a8c50f5`,
  `412f7f63`).
- `links_with_parens` turned an HTML comment after a link into visible text
  (`bad2a3d3`).

### 3.2 In the client-app API tracks

Each phase had a security review before it merged, and an automated reviewer read
every commit. What they found, in code that never shipped without the fix unless
noted:

**OAuth and sign-in**
- A password change ended an API JWT only if it was issued in an earlier whole second, so a token from the same
  second survived it; tokens carry their issue time to the microsecond now (feat/inapp-features).
- The web's Security page removed a second factor with no check; it asks the password and a code now (R2).
- `/admin/instances` listed a local-only domain's instance on every other domain; it is hidden there, to admins too (F6).
- On a private instance the login gate let any OAuth token through to all of
  `/api/`, where `/api/alpha`, which does not read OAuth tokens, served the caller
  as nobody: a token with no read scope could read the instance. The gate no longer
  reads OAuth tokens; each `require_oauth` route checks its own (`517ddfd0`).
- A stolen refresh token worked without the app's secret; a refresh now needs
  it, and two refreshes at once yield one pair (`e8ec0c93`). An authorization
  error is sent only to a registered redirect
  (`fa6ff997`); a registered redirect may not hold whitespace (`5dbb6c75`).
- PeerTube's password grant counts its guesses in one bucket, whatever endpoint or
  form the request takes (`dc199b6d`, `5371836f`).
- gpodder: failed sign-ins are limited before a password is tried (`736918d3`),
  counted per address and account so that cookieless onion clients, who share one
  address key, cannot lock each other out (`36b00122`); a wrong password is refused
  even beside a good session cookie (`e9cefd7b`).

**What a reader is told**
- A Mastodon status id kept 15 bits of the row id, which a remote server's chosen
  `published` time could collide; it now holds the whole id (`5c531097`).
- A paging bound naming a status the viewer may not read revealed that it exists
  and when it was posted (`c94f0dcf`).
- Status and media writes echoed exception text in their errors (`be4539d5`,
  `bfa18fd4`).
- A push told an app more than the notifications list would, or for another domain
  (`a0c98295`). A push resolved its endpoint's name again to connect, so a name
  that answered differently after the check (DNS rebinding) could reach a private
  address; pushes now go through the pinned client, under a deadline
  (`c686ceb8`).
- PeerTube's `users/me` gave the email to any token; now only to the login the
  password was given to (`06174e55`).

**Writes and limits**
- A member banned from a community, or blocked by a post's author, could boost it;
  a boost's Undo was gated like the boost, so it never left once the post changed
  (`832ba895`).
- A person banned from a community could rejoin it through PeerTube's subscribe:
  only the alpha route checked the ban. The shared join now refuses a banned person
  and a deleted Group for every caller, before any row is written (`7376cef2`).
- Choosing Public in the PeerTube app could unstamp a local-only domain's video
  (`7625c6a2`), and uploads no post came of escaped the upload limits (`ed35c3b7`).
- Lemmy's hide-posts took any number of ids, of any type (`0515117f`).
- gpodder: removed subscriptions, kept so that `since` can report them, were not
  counted against the cap (`c33c60d1`); episode actions are capped from the start.
- A chat peer could have an address of ours shown as its picture, a request with
  the viewer's cookies (`f16d7ae9`).
- A story's self-expire took its id under a name the hidden-row gate did not check
  (`979c7107`).

### 3.3 From an external baseline scan

A passive web scan of a test instance found:
- **No Content-Security-Policy for signed-out readers.** The nonce policy was set
  only for signed-in ones. Every page now has it. The embed and embed-code pages
  loaded their scripts without the nonce, so under the policy their theme script
  and copy button were blocked (for signed-in readers before this, too). The
  instance chooser's inline `onerror` became a listener.
- **The embed code page could be framed.** The `X-Frame-Options` exemption tested
  for `/embed` anywhere in the path, which also matched `/post/<id>/embed_code`.
  It now names the embed route.
- **The Mastodon share.** The post title went into the share URL unencoded, so an
  `&` or `#` cut it short. The `mastodon_share` cookie is now `HttpOnly` and
  `SameSite=Lax`.
- **New headers.** `Permissions-Policy` turns off camera, microphone, geolocation,
  payment and device APIs (fullscreen and the clipboard stay on), and
  `Cross-Origin-Opener-Policy: same-origin` on pages.
- **Static files had no `X-Content-Type-Options`.** Every security header was
  skipped under `/static/`, uploads included. They are now sent with `nosniff`.

### 3.4 In a dependency

- **The fast JSON library is now `meteorjson`, a fork of `orjson`.** `orjson` up to 3.13.0 has no fixed release for
  four published bugs. Serializing a crafted list could write past the output buffer (PYSEC-2026-4404 and -4406), a
  released memoryview was read (PYSEC-2026-4405), and an object's value could go to another key whose hash collides
  (PYSEC-2026-4403). Here it serialized the API's responses and the archives of old posts, and parsed those archives
  and an admin's topic import. The fork keeps `orjson`'s interface. Its makers maintain it until 2027-05-31, so it
  must be replaced before then.

---

### 3.5 From a review of what a signed-out visitor can learn

- **The password reset page told which addresses have accounts.** Its message was the same either way, but a known
  address went on to the login page and an unknown one stayed on the form. Both go to the login page now.
- **Signing up told which addresses have accounts**, on the web and in every API. Where the site checks email
  addresses, a sign-up with a taken address now answers as any other does, and the account that has the address is
  told by email. The new account is made without an address, so it can never be verified or used; admins see it as an
  unverified account with no address. The form refuses the address where addresses are not checked, on a domain with a
  paid membership (the fee comes first), in Pixelfed's sign-up by code and in a sign-up with a connected account. It
  says only "This email address cannot be registered at this time", as it does for a blocked or a role address. For
  the same reason an account whose address is still to be checked logs in by its name only, not by the address, on the
  web, in the APIs and over NNTP, and it is written to an LDAP directory at its first login instead of when it signs
  up.
- **The profile settings told a member which addresses other accounts have.** Where the site checks email addresses,
  a changed address is now answered the same way for any address, and the account that has it is told by email. An
  account keeps its address, and stays verified, until the member, signed in, opens the link sent to the new one within
  24 hours and confirms it. Before, the new address was stored at once and the account had to be verified again, so a
  mistyped one locked its owner out.
- **`/api/is_ip_banned` and `/api/is_email_banned` told anyone which addresses are banned here.** They are gone. Other
  servers that list this one under "Warn if new account banned from these instances" get a 404, which they read as no
  answer; this server can still ask others.
- **`/testredis` answered anyone.** It is for admins now, so an uptime monitor that asks it must use `/health`.

### 3.6 From a review of the code's quality

- **Two feeds that were each other's parent hung a web worker for every visit.** A member could make them, because the
  edit form and the API offered a feed its own child as its parent, and so could a remote server, whose feed could list
  itself as its child. A feed is no longer offered any feed below it, a remote feed's claim that would close a loop is
  ignored, and `Feed.path`, a feed's page and the list of the feeds below one end where a loop is stored already.
- **A remote feed could take any feed as its child**, a member's here or a third server's, which then showed under it in
  paths and on its page. A child is now taken only from the server of the feed that lists it, as a local feed's tree
  lives on one domain.
- **A picture address that cannot be parsed stopped a purge.** A remote account whose avatar was at an address such as
  `https://[abc/x.png` could not be purged: the error left its content up. Such an address now names no file of ours.
- **A member of this site could comment and vote in a private community they had not joined**, if they knew a post's
  address. Comments and poll votes now need the membership that posts already did, and a ban from the community's whole
  server refuses them at once.
- **A private community whose settings ask for an invitation could be joined without one** by sending the join request
  directly, through an app, a feed or a settings import. Joining now takes an invitation there, except for an admin of
  all communities; one set to "Anyone can join" stays open, and nobody who is a member already loses that.
- **A working server could be marked gone for good.** A server that had been offline and came back kept the date its old
  wait ended, so the next time it went offline the health check took it for one that had been away for more than five
  days, and nothing was sent to it until it contacted this one. Coming back now clears that date, and so does the first
  step of a new outage.
- **A moderator's removal of a post did not reach the author's followers**, whose servers kept the post: without a
  reason it was sent to the moderator's followers, and with one to nobody's. It now goes to the author's followers'
  servers in the author's name, and so does undoing it. The moderator's reason is left out. A remote author's own server
  tells their followers.
- **A private community's posts and comments were shown to people who are not in it**, signed out or in, by search, a
  server's page, the share page, the "already posted" check and the comments and list of a post's cross-posts (in
  the API too). The pages now ask `in_readable_community_clause()`
  (`app/community_access.py`). So could anyone who knew a post's or comment's number, on the pages and in the API
  actions that take one (reply, report, share, bookmark, vote and others) and from the news server; and people who had
  left, or followed the author, a topic or a feed, in notifications, reminders, and their own bookmarks, alerts, hidden,
  read and upvoted lists. Someone who left can still delete what they wrote there, and leaving or a ban now takes effect
  at once instead of within 100 seconds.
- **Some public microblogs were missing** from the home feeds, search, tag, domain and server pages. Upstream's
  `Post.private`, set from how the delivering activity was addressed, hid them there although the post was public.
  `Post.visibility` alone now decides, and the column is no longer read or written.
- **Anyone could read a private community's comment by its number** through the alpha API's `/comment` and its Lemmy v3
  and v4 twins, signed out too. The builders of the API's answers now ask `can_read()` themselves. Someone who wrote a
  post in a private community and left can delete it, and no longer opens the pages about it.
- **A private community's wiki could be read by anyone with its address**, and edited by them when the page's "Who can
  edit" setting let everyone in. It is its members' now, like the posts.
- **The public moderation log named a private community's removed posts and their authors** to anyone, on the page and in
  the API. Its entries are shown to its members, and to staff who may see the whole log or their own domain's.
- **Another community's server could vote in anyone's name**, or take their vote back, by passing on a made-up vote in
  an `Announce`. A vote, poll vote or Undo passed on is taken from the post's own community only
  (`announced_from_elsewhere()`, `app/activitypub/routes.py`), as a chosen answer is.
- **Another community's server could speak for anyone** in an `Announce`: ban a person from their whole site in its
  admin's name, block, unfollow or take back a boost for someone, move a post, report one or withdraw a report. What
  a person or a site says for itself is refused there (`only_its_actor_may_send()`), and a move or a report is taken
  from the post's community.
- A deleted private community's entries in the public moderation log stay with the staff.
- **A banned moderator could still delete a community's wiki pages.** Adding, editing and reverting one already refused
  a banned account; deleting does now. Someone banned from the community alone could do all of these on a page whose
  "Who can edit" setting let them in; `can_edit()` now refuses them.
- **Another server could choose, or take back, the answer to a question without the right to.** An incoming
  `ChooseAnswer` was judged by who wrote the reply, not by who sent it, and its Undo by nothing. Both now ask of the
  sender what the website asks, being the question's author or a moderator (`may_choose_answer()`, `app/utils.py`), or an
  admin of the community's server. A question's author on another server, refused before, can now choose. One passed on
  in an `Announce` is taken from the question's own community only, as a lock is.
- **A picture in a post could mark a reader's notification read, or delete it, switch a topic's bell, or put a wiki page
  back to an old version**, as each was done by a GET. The last three are now POST-only with a CSRF token. Opening a
  notification is still a link, but marks it read only when it is opened as a page (`opened_as_a_page()`,
  `app/utils.py`).
- **An OAuth sign-up whose name was taken** could be given a random name that was taken as well; it is checked now.
- **An administrator's posting-warning override was stored unsanitised**, though the post page renders it as HTML. It is
  now sanitised like the warning it replaces, when the community is next saved.
- **Deleting a post that is federated to nobody** (a private or local-only community's, or an offline server's) left the
  notifications about it behind. They go with the post now.
- **A banned member who pressed Join was shown Leave**, as if they had joined. The Join button now stays as it is.
- **Your own low-scoring comments are no longer folded in the modern UI**, as in the classic one.
- **The community sidebar's Settings button** is shown to everyone the settings page admits, staff who moderate all
  communities included.
- **Restoring a comment failed** on a post whose cross-posted comment count was never set.
- **A followed feed from another server got each of its communities again** at every refresh. Rows already stored twice
  are left as they are.
- **Another server's odd data no longer raises an error**: a flair name that is not text, a hashtag with no name, an
  incomplete nodeinfo in the remote instance scan.
- **Admin pages**: the overdue-task warning names the schedule and survives a task that never ran; a failed vote analysis
  is tried again on the next visit, not after an hour; replacing a domain's Bluesky key says what it does before it asks;
  the instance chooser page has its own title; a theme token holding a huge number is refused, not an error.

## 4. Other fixes by area

The 1,103 `fix` commits are summarised here by theme. The counts below are
by the application module each commit changed most, and cover the fix,
security, feat and perf commits together:

| Module | Commits |
|---|---|
| `app/activitypub` | 431 |
| `app/shared` (shared actions and background tasks) | 160 |
| `app/utils.py` | 98 |
| `app/discovery` | 93 |
| `app/models.py` | 64 |
| `app/api` | 56 |
| `app/community` | 55 |
| templates | 39 |
| `app/post` | 29 |
| `app/admin` | 24 |
| `app/user`, `app/relays`, `app/main` | 22 each |
| `app/feed` | 20 |
| `app/auth` | 15 |
| smaller modules | the rest |

Another 37 touched only tests or tooling.

**ActivityPub inbox.** The largest group. Typical defects were activities
that raised on unexpected shapes (single embedded `attributedTo`, D38,
`db7e1dff`; host differing only in case or port, D21/D24, `1f768fef`,
`8eddc7af`), counters left wrong (a Reject or unfollow lowering follow counts
for a follow that was never accepted, D75/D557, `7bb1189a`, `f02e62ce`),
rejecting a follow that accepted it (`8e28770c`), and federated posts that
were never created at all (any post mentioning a local user, `2b3ad317`; every
post when there was no `Site` row, `e41a1a66`). A flagged domain silently
discarded posts; moderators are now notified instead (`5baf490a`), local
moderators only (D288). Logging was corrected so that each outcome is
recorded under its real type (D63, D68, `c07f0ac1`, `f56adbdb`).

**Outbound federation.** Sends that crashed on missing data now federate (a
post whose Poll or Event row is missing, D490, `fb949b43`; a send with no
body, D768, `fc7f8018`); a delete's follower fan-out skips dormant instances
(D335, `5eb1fa26`); sticky no longer federates a change it refused to make
(`8f4d78a3`); a delete that never left the instance (`50152622`); the
private-community send gates listed in 2.5.

**Content ingest and display.** A post could be missing from every page of a
sort (`43a98a7f`); an unpublished post was public (`2505e58b`); an Update
whose URL cannot be stored keeps the existing one (R213, `2d691b70`); a peer
Event was lost unless it carried all fourteen optional fields (`05e2db73`);
`rewrite_href` now rewrites a URL that matches a local post (`c69fb4d4`);
attachment pre-checks scan every attachment, not only the first (R202,
`1915c642`); a stored post URL that 500'd every listing (`a5fa2527`).

**Moderation and reports.** One moderation predicate (`a8075d70`); reports
name the right source instance (D440, D550, D553, `03a5a71c`, `60bbd960`);
the minor-abuse escalation actually fires (`921bf4fb`); a retransmitted
instance Block is a no-op (D205, D94, `497a29f3`); bans decrement cross-post
reply counts (D206, `aae9e9ef`); an admin or staff member with several roles
can no longer be blocked (D558, `f4fd81da`); local communities gain an NSFL
control (R203, `327fcddd`).

**Communities.** Leaving as a non-member is idempotent (`d1bcf6eb`); the web
edit form goes through the shared `edit_community` (D641, `251eaedf`);
community refresh skips malformed featured or moderator entries (D219,
`73b350b7`) and creates unseen actors only on the collection owner's host
(D226, `d958242c`); a ban window measured against the wrong clock
(`0d51f74c`).

**Feeds.** Every private feed was a 500 for its owner (`b0fbe483`); taken URLs
on create and copy are refused with a message (D681, `3273e200`, `e9174180`);
copying redirects to the owner's list (D721, `5b927bbf`); a failed remote feed
join leaves no membership behind (D682, `41995584`); a feed with a null owner
publishes an empty moderators collection (D170, `cf2fa862`).

**Users and authentication.** Malformed password hashes are a failed login,
not a 500 (`b93da714`); an ipinfo.io outage no longer fails logins
(`b4f6805d`); messaging someone again reuses the conversation (D748,
`4af2baa5`); user 1 cannot delete itself (`00bdbe1e`); NULL `verified` is
treated as unverified (`7cec275d`).

**API.** Besides the contract changes in 2.4: three reply verbs refused
unauthorised callers (`a6f8f081`); API image alt text (`63e81deb`); many
missing-id 500s replaced by 4xx.

**Admin.** The permissions page could delete a permission for good
(`84e7c4d3`); a Save that closed the instance (`d665128a`); the admin reports
search box did nothing (`18a3b754`); role names spelled once as constants and
matched by name (D965, D481, `c7b5c457`, `53b7d247`); a domain entered on the
federation page is normalised once (D929, `3440fe0a`); blocking an unknown
domain or this instance's own domain is refused (D581, `ba8b6f20`).

**Background tasks.** Tasks use their own sessions (D312, `636fe0c6`); a
community with no instance is treated as undeliverable (D331, `f3f30b4a`);
`refresh_instance_chooser` uses a SAVEPOINT per domain (D364, `7d636cfe`);
stats tasks commit per row with consistent lock order (D342/D343,
`cf429976`); a retried new-post fan-out skips users already notified (D278,
`7bbc9df0`); S3 clients are closed on failure (D363, `39913095`).

**Uploads and media.** Besides the size and format changes in 2.3: uploads no
longer reset Pillow's process-wide pixel ceiling (D467, `9a1af51a`); an SVG
banner was a 500 (`d5bcb0f0`); no post image was ever purged from the CDN
(`1d0f9c2d`); thumbnails on a URL change obey the remote-image caching setting
(D289, `902a24de`); the PeerTube embed rewrite is anchored (R251,
`9dc5c90a`).

**Search.** Logged-out search never returns NSFW (`986c32ce`); a URL search
searched nothing (`5d7d5303`); a searched reply reordered its thread
(`f1297dea`).

**NNTP.** The NNTP server's image fetch goes through the SSRF guard and the
pinned client (`024d0736`); NNTP login goes through `User.check_password`, so it strips
passwords like every other path (`6cbc0f7b`).

**Plugins.** A `before_post_create` plugin's returned title and content are
now used, and a handler returning `None` no longer nulls the data (D811,
`ed5d20a5`); `load_plugins` hands out a copy of the registry (D812,
`82291609`); `FLASK_DEBUG=true` stopped every plugin from loading
(`b5e941a8`); `/webhook` requires `WEBHOOK_SECRET` (see 2.2, `5a912e27`).

### Late fixes

Residues of earlier fixes, found after the register was closed:

- **/about named subscribers as moderators.** "It is moderated by" and the admins in the API's site document listed
  the holders of every role listed publicly, the setting that puts a role's name on profiles. A badge role that a
  subscription tier carries therefore named every subscriber as a moderator, and as a site admin in apps. A role now
  has a separate setting, "Name those who hold it as the site's moderators" (`role.listed_on_about`), and only that
  one lists its holders there; migration `e7b3c9a1d5f2` turns it on for the listed roles no tier carries (found
  2026-12-19).
- **"You're caught up" on a Microblog timeline named the wrong time.** The divider gave the time of the current visit,
  because the timeline recorded the visit before rendering the page. It now names the previous visit (found during
  the calm reading work, 2026-12-17).
- **A Mention reached other servers as plain text.** PieFed links an `@name@host` handle only when showing it on its
  own pages (the `person_links` template filter), so the HTML it federated carried every Mention unlinked: Mastodon
  showed `@bob@mastodon.example` as text, though the Mention tag still delivered and notified. Every outgoing body (a
  pushed Page or comment, a microblog Note, a fetched Page or comment) now links the handles of the users it carries
  Mention tags for, to the same href, in Mastodon's `h-card` / `u-url mention` markup, keeping the spelling typed
  (`link_mentions`). A local-only account and a handle nobody resolved stay text; a fetch links only stored actors.
  The Markdown `source` is unchanged. Found by the conformance work, 2026-12-17. No migration.
- **A remote Blocklist whose `endpoints` named no inline sharedInbox could not be copied.** Its branch of
  `actor_json_to_model` indexed `endpoints['sharedInbox']`, so an `endpoints` without one raised KeyError and a URI
  `endpoints` raised TypeError. It now reads the shared inbox through `shared_inbox_of`, as a Person, Group or Feed
  does: a URI on the list's own host is fetched, a shared inbox on another host is not used, and otherwise the list's
  own inbox is. The instance row gets the same shared inbox. Found re-checking `docs/MYFEDI_GAPS.md`, 2026-12-17. No
  migration.
- **The onion media cache's directory in the Caddyfile.** It was fixed at
  `/srv/media_proxy`. `MEDIA_PROXY_ROOT` now names another, with that as the
  default, so a deployment can mount the cache's parent and let Caddy start
  while the cache is absent. No migration.
- **A profile pin in the Mastodon API.** A status's `pinned` said only whether
  its community's moderators had pinned it, so a post the viewer pinned to their
  own profile (modern UI P4) read as unpinned, in the pin's own answer as well.
  It now says either. No migration.
- **Custom theme entries in the moderation log.** Their links were stored as
  `/admin/domains/<id>/themes`, and the log writes `/` before every link, so
  they pointed at a host named `admin`. They are relative now, as every other
  entry's is, and migration `a9d2e6f4c8b1` corrects the stored ones.
- **Adding a moderator.** The find-moderator page's "Add" button was a link to
  a route made POST-only by D1018, so adding a moderator answered 405. It is a
  POST form with the CSRF token now, and a test scans every template for a link
  to a POST-only route (one posting through htmx passes).
- A defederation-list download that fails (unreachable, not 200, not a
  usable list) is logged and leaves that subscription's bans untouched;
  only a genuinely empty list clears them (D378 residue, `21d6d112`).
- A remote feed join that fails after its Follow was sent also sends the
  Undo{Follow}, so the peer does not keep us subscribed (D682 residue,
  `b2ba3b4b`).
- Following a user you already follow, or have asked to follow, is a no-op:
  no second row, count or Follow (R265 residue, `cb9baeff`).
- On a private instance a member with no RSS token gets one wherever a
  page renders its RSS link, not only on the front page (R219 residue,
  `7ba5dde3`).
- A moderator or feed owner listed after the 50th collection entry keeps
  the role on refresh; already correct, now pinned by tests (D225 residue,
  `866ba051`).
- Passkey login options give an unknown name, or an account with no
  passkey, one stable decoy credential, so they cannot be told apart from
  an account with one (D888 residue, `0cf94243`).
- The community page and `do_subscribe` check bans through
  `user_banned_from_community` alone; the bulk-import result reports every
  ban as `user_banned` (D995 residue, `b0dad48a`).
- Inbound activity log labels: a Page arriving through the chat fallback is
  logged as Create (D130 residue, `4f13d90f`); a Mastodon-style Block is
  logged as User Block, a new `APLOG_USERBLOCK` (D83 residue, `df34f48d`).
- Closed, not a defect: R223 residue (an Update omitting the More info Link
  clears it), because an Update replaces the object.
- `app.shared.user` imports first in a fresh interpreter again:
  `app.activitypub.routes` took `move_account_followers` by name while the
  module was still loading, and now looks it up when an account Move arrives
  (`8ce9a39c`).
- `flask daily-maintenance` runs each step on its own: a step that raises is
  logged with its traceback and the remaining steps still run; the command
  then exits 1 naming the failed steps and is not logged as a completed run.
  Before, one exception ended the command, skipping every later step for
  the day (subscription expiry and unbans among them).
- The content-retention sweep (`remove_old_community_content`) tries a post
  deletion again, up to three times, when Postgres stops it to break a
  deadlock with incoming activity on the same community (SQLSTATE 40P01).
- **H.264 videos whose colour labels hold reserved values.** Some encoders
  write 3, a value the standard reserves, as a stream's colour primaries,
  transfer and matrix. ffmpeg 7.1 then refuses to decode it ("Invalid color
  space"), so such a video got no frame, no cover and no rendition, whether
  uploaded or a peer's. ffmpeg is now run once more with the three labels
  rewritten to "unspecified" before decoding (the `h264_metadata` bitstream
  filter), as newer ffmpeg reads them. Only after that failure, so a correct
  label is never dropped.
- **Hashtags on a peer's new post, in a Celery worker.** A task's session
  autoflushes, so each hashtag lookup in `Post.new` flushed the post before it
  was in the session, and an existing tag's `posts` backref then logged
  SAWarning "Object of type <Post> not in session, add operation along
  'Tag.posts' won't proceed" for every post with two or more hashtags. No link
  was lost (the post's own side wrote it at commit). The tag loop runs under
  `no_autoflush` now, and skips a second spelling of a hashtag (`#Sport`,
  `#sport`) by name, as without a flush its lookup could not find the tag the
  first one just made and would make it twice. No migration.

- **A site-wide ban never reached Lemmy under secure mode.** A site ban's Block names the site root as its `target`,
  and Lemmy fetches that unsigned to check the ban; secure mode answered the root with an empty 401, so Lemmy refused
  every one ("Failed to parse object"). The root is exempt now, exactly (not as a prefix): like `/actor`, it only
  describes the site (2026-12-18).
- **An account made under a test address kept it.** `flask init-db` builds the first admin's ActivityPub URLs from
  `SERVER_NAME`, and the RSS job builds `feed_bot`'s on its first run. An instance set up on a test address (the
  install guide's `127.0.0.1:8030`) and renamed later kept that address in those accounts, and every Lemmy server
  refused what they sent ("URL failed verification: Domains do not match"), each copy naming the internal address.
  Three guards now (2026-12-18):
  - `flask init-db` refuses a `SERVER_NAME` that is localhost, under `.localhost` or an IP address, unless run with
    `--local-address` (a test instance that never federates).
  - Nothing is sent whose `actor` is not on a domain of ours: `post_request` logs it as a failure ("actor not on a
    domain of ours, not sent"), and the vote channel (`publish_async_posts`) drops it with a warning.
  - `flask audit-cross-host-actors` also lists local users, communities and feeds with a URL on no domain of ours
    (`find_unhosted_local_actors`); before, it skipped local rows, which have no `ap_domain`.
  An existing database is fixed by hand: rewrite the reported rows' `ap_profile_id`, `ap_public_url` and
  `ap_inbox_url` to the domain they are homed on.

- **Modern UI, what fits where.** The menu's unread badge was cut off at the rail's
  edge; it shows the number alone, and screen readers still hear "unread". A long
  community name no longer runs out of its box among a profile's favourites. On a
  phone the post editor scrolls under the tab bar, not over it.

- **Removing a user's content without purging the CDN purged it all the same**, for the avatar, the cover and the
  pictures of posts and replies, one request each. It purges nothing now, and with the purge asked for it makes one
  for all of it. A ban through the API or the mass ban page, where there is no choice to make, always purges.
- **Removing a community's icon or banner deleted its file twice**, and purged the CDN twice.
- **Counts, filters and feeds** (2026-12-28, migration `b5d1f7a3c9e2`):
  - A keyword filter made in a Mastodon app with `whole_word` false now matches inside longer words, on the website and
    in both APIs too (`Filter.anywhere_keywords`, `app/keyword_filters.py`). Every other keyword still matches whole
    words, and the Mastodon API says so: it answered `whole_word: false` for all of them, and marked statuses by
    substrings the website did not filter. A blank line among a filter's keywords no longer catches nearly any text.
  - A feed lists a community once: `feed_item` has a unique constraint, the migration removes the copies that
    subscribing to a remote feed stored, and `feed.num_communities` is counted afresh and then kept by
    `Feed.list_community`.
  - Subscriber counts are right after an account is deleted, a remote community is deleted or its moderators are read
    again, a peer refuses a community's posts, and a Lemmy import (`recount_subscribers`, which the nightly job uses
    too). Bots are left out when they join, as the nightly count already left them out.
  - `flask lemmy-import` no longer stops at a moderator who also follows the community.
- **A round of small fixes** (2026-12-28):
  - Subscriber counts drifted. Joining by an app, a topic, "join then post", an ownership transfer or being made a
    moderator, and leaving by an app or being removed, did not change them; a follower on another server was added to
    the count of subscribers here and never taken off; leaving took one from a total that joining had not added to,
    and withdrawing a join request took one too. The count of subscribers here no longer includes remote followers.
  - A post or reply was sent to the server of a person it mentions even when that server was offline, had no inbox, or
    was blocked by the author. It now follows the rule the author's followers' servers do.
  - In an NSFL community the new-post form locked the NSFW box instead of the NSFL one.
  - One damaged picture stopped a gallery's thumbnail, with an error; it is now left out.
  - Next and previous links lost the search or filter: domains, tags, their banned lists, search results, the community
    list's favourites, the admin lists of communities, and the flair or hashtag of a community, feed or topic.
  - The tag cloud and its list put tags used equally often in no fixed order; they now go by name.
  - The modern UI's own pages say that a theme is being previewed, as the others do.
  - "Everyone" and "Galleries" on the Interesting people page led nowhere, and an empty list of people named no server.
  - A theme look removed and made again kept the address of the old one, so browsers could show the old look.
  - Joining a community that does not exist, or was deleted on its server, turned the button into Leave.
  - Adding a remote community by its address refused one that starts with `HTTPS://` in capitals.
  - A Bluesky account whose server address does not parse was an error (500); it is now not found.
  - The admin Mastodon scan asked a banned server what it runs before refusing it.
  - The admin page of accounts that post links to few sites left the number of posts and the reposter mark empty.
- **A peer's image over the pixel cap no longer counts as a failed task.** The
  resizer still refuses it undecoded and marks it, so feeds stop loading the
  original, but it logs one line instead of raising. Other errors still raise.
- **A good picture with damaged EXIF is taken.** Turning a picture upright
  raised on EXIF Pillow cannot read, so a PNG or WebP carrying it was refused
  as an upload, and a peer's lost its preview. `app.utils.upright` drops such
  EXIF, keeping a readable orientation; every path uses it.

### Fixes in the feature tracks

The feature tracks after 2026-10-01 were built test-first, so most of their
`fix` commits correct a new feature during review. These are listed with
their features in 2.3 and 2.5. Fixes to code that predates the tracks:

- **Request-path sleeps.** Resolvers, inbox processing and relay detection no
  longer sleep and retry in-line. Only housekeeping tasks retry (`7bb92a8a`,
  `b5cf4322`, `267a483c`, `140c4cae`). Background image processing keeps its
  retry (`848977cb`).
- **Celery.** Background work runs in its own worker, so it can never starve
  the inbox (`0346d103`). Each task starts without the previous task's
  `g.site` (`6bbfea07`). The sync tasks use the background queue
  (`3ca3befc`).
- **Backfill.** An entry that cannot be stored is skipped instead of ending
  the whole backfill (`ff261f9e`). A community with no outbox still gets its
  featured posts and reply counts (`01ce65c8`).
- **Nodeinfo.** A host whose nodeinfo fails is asked once a day, with a
  5-second cap. A nodeinfo 2.x href is followed only when it is https on the
  instance's own host (`1a0c7fc0`, `f95d3e44`).
- **Translations.** Stale fuzzy suggestions whose placeholders belong to
  another string were cleared (`54c61620`, `a8428597`).
- **`fastapi_server`** starts and stops with a lifespan handler, not
  `@app.on_event` (`d5a225d6`).
- **Orphan sweep.** `remove_orphan_files` read `File` once per file under
  `media/users`, about an hour on a large instance, which ran the weekly job past
  its timeout; it now reads the names once (`2332dbc5`). It also sweeps pictures
  in `media/posts` that deleted posts leave behind (`f2182a54`).
- **The web container's start** no longer depends on data.lemmyverse.net
  (`b0f9a296`, 2.2.1).
- **Test suite.** Tests that named a real domain (`mastodon.cloud`) resolved it
  on every run, and hung when the test host's DNS stalled; they use a reserved
  name, which the suite answers itself (`4877bacf`). A crashed parallel worker
  reruns the whole run, and heavy tests run alone after the parallel phase
  (`674f03b6`, `bd5644c5`).

### Fuzzing track

Atheris now fuzzes every external input surface: 72 targets on 12 surfaces,
run in seven tiers. The tiers are signatures and transport, ActivityPub JSON,
markdown with ReDoS checks, URLs and discovery, NNTP, the API and imports, and
image decoding (`2026-10-13-fuzz-all-input-surfaces-design.md`). Each finding
was fixed test-first, one commit per defect, with its minimised input kept in
the corpus the suite replays. Where a fix needed a choice about behaviour, the
owner ruled; those rulings are the limits listed in 2.3. Typical fixes:

- malformed Signature, Content-Length and Accept headers are a format error
  rather than an exception (`efe47bf3`, `ffdbcdff`, `22d7436c`, `48b76c87`);
- out-of-range dates are refused (`68899f82`, `0c609fc5`, `0cffcb2f`);
- a shared-inbox body that is not a JSON object is refused (`f664facd`);
- a host longer than 253 characters is refused before IDNA (`f76370bd`);
- a gallery reads at most 20 attachment entries (`9a05d2bc`);
- markdown nested past markdown2's recursion limit renders nothing
  (`0d9b6da6`);
- the linear-time regex rewrites listed in 3.1;
- a URL, User-Agent or webfinger resource that furl or urlparse cannot read
  is refused instead of raising (`89430186`, `25d16561`, `50fbcf28`);
- `links_with_parens` moves a `)` without flattening the link's markup
  (`0d34a942`), and `shorten_url` honours its `max_length` (`872a81c1`);
- sixteen NNTP handler fixes: wrong argument counts and malformed dates get
  `501`, a line that is not UTF-8 closes with `205`, AUTHINFO with a NUL is a
  failed login, and the handler returns when the client closes the
  connection (`c15a67d0` to `05f491f0`);
- a compressed body in an encoding the capped reader does not decode is
  refused as such whatever length it declares (`1b82883b`).
- a banner refused on the community edit form, by its owner or an admin, no
  longer leaves the community naming an old icon (or, on the admin form, an
  old banner) whose files were already deleted: the old files go only once
  the new images are committed (`5eef3f16`, `ed938962`).

### Route-fuzzing track

The parser targets above take no request. From 2026-11-13 every rule in
`app.url_map`, 905 of them, is fuzzed through Flask as a request from outside
reaches it (spec `2026-11-13-fuzz-every-route-design.md`). Each request is
made as nobody, a member, a moderator, an admin or a banned account, with
each API credential (alpha JWT, OAuth bearer, PeerTube token, gpodder app
password, a session with and without CSRF), and through the onion. A finding
is any 500 or unhandled exception, a response over its time budget, or an API
4xx outside that API's error format (ruling FR1). The tiers ran in order:
before login, the client APIs, the web pages, then admin, dev and payments;
each ended with a clean campaign. 21 findings were fixed test-first, one
commit each:

- **Forms.** A web form posted a JSON body that is not an object was a 500 from
  every form of the site; it is a 400 (`963879b6`). A JSON object fills a form
  with text, as a browser posts it, not with JSON's own nulls, numbers and
  lists (`c3b8d205`). A text field a submission leaves out reads as empty text
  again, as under WTForms 2, including a submission with no form data at all,
  which about 50 places calling `.strip()` on optional fields depended on
  (`a285cdf8`, `f8bfc4ad`, `d9b70798`).
- **Unknown records are 404s:** a community's wiki pages, revisions and flair
  page for a community that does not exist (`e7e8ddf9`); a wiki revision id
  that is not a number (`fd340b3d`); a vote in a direction that is none of
  upvote, downvote or reversal (`e488601a`); subscribing to a feed that does not
  exist, which failed because `join_feed` removed the request's session and left
  the view's objects detached (`c29e5f3f`); an alerts page of an unknown kind (`bd9b9922`); blocking an
  instance that does not exist from a chat (`5af26282`); a domain id beyond
  PostgreSQL's integer range or in non-ASCII digits (`579274a9`).
- **Malformed input is a 400 or the form's refusal:** a passkey credential
  that is not one, at registration and at login, where it is refused before
  any account is looked up (`b12a84cb`); a blocked image's hash that is not 256
  bits, or an add with neither a URL nor a hash (`8167e1b7`).
- **Other 500s:** an emoji reaction on a post or comment that had none
  (`37ed95aa`); the community report page and social login (2.3); the API
  error formats (2.4).

---

### Test-audit track

On 2026-12-12 the suite itself was audited for coverage gaps, spurious tests,
unrealistic tests and tests that disagree with the specs they exercise (the
HTTP Signatures drafts, RFC 9110, RFC 7033, NodeInfo, ActivityPub and AS2, the
Podcast Namespace, RFC 3977 and 5536, RFC 5322, RFC 6749, 6750 and 7636,
RFC 3339). Several tests turned out to pin a defect as the expected behaviour.
Each fix below began with a failing test; where the behaviour was a policy
choice, the owner ruled.

- **Security and federation.** A Group vouches only for activities whose actor
  is on its own host; before, a community server could attribute votes, blocks
  and locks to any account anywhere (`8de20d8b`). draft-cavage verification
  refuses expired and future-dated signatures, a listed header the request does
  not carry, and empty header lists; it applies the draft's defaults when
  `algorithm` or `headers` is absent, accepts hs2019 with RSASSA-PSS, reads
  Digest per RFC 3230 and builds `(request-target)` from the raw path; the
  outbound Host keeps a non-default port (`ca53bcc5`). Feed suggestions no
  longer list a local-only domain's feeds, and suggestion prefixes take `%`
  and `_` literally (`2d755291`). The tag cloud shows tag names as text
  (`c322cd6b`).
- **Delivery outcomes.** Any 2xx counts as delivered; an HTML error page from
  a proxy (429 or 5xx) is retried like any other; a 410 marks only that inbox
  gone, not the whole instance (owner ruling 2026-12-12; 418 still marks the
  instance) (`ca53bcc5`).
- **Federation shapes.** An Undo may name the undone activity by its id, for
  as long as the inbox remembers activity ids (`9fca3877`); an Accept or Reject
  may name a member's Follow by its id (`cdd207de`); embedded `moderators`
  collections and Block objects are read by their id (`a16283dd`, `3d50c37e`);
  GoToSocial's instance-actor keyId is recognised under secure mode
  (`f99a1f33`); relayed activities keep their own context (`2d7a1e86`).
- **HTTP.** NodeInfo 2.0 carries `services` and `metadata` and both versions
  are checked against their schemas; ETags are quoted and If-None-Match is read
  as RFC 9110 §13.1.2 says; the WebFinger subject is the stored name, a URL
  resource must be the entity's own, and another port is another server
  (`70290698`).
- **Formats.** `<podcast:guid>` appears once, on the channel (`6c45c10d`).
  NNTP OVER sends exactly the advertised fields, articles carry Path, and only
  RFC 3977 ranges are read (`6ea00b88`). Every From header is built with
  `formataddr` (`401c3de4`). The Bearer scheme is read in any case and a 403
  for scope carries `insufficient_scope` (`4c99f51f`). Every hand-built RFC
  3339 time goes through one helper, and the site document's dates now carry a
  zone (`226e57fb`).
- **Jobs.** A scheduled post that fails no longer stops the rest of that
  minute's queue run, and a scheduled poll keeps the duration its author chose
  (`336b02b2`); bounce reports match addresses case-insensitively, and email
  still turns off at the 4th bounce (owner ruling) (`ff7695b2`); reply
  backfill sets the real root (`50920eb1`); a failed S3 upload keeps the local
  file (`fa62e900`).
- **The suite.** Tests that asserted nothing, asserted only a status on a write
  route, mocked a user that cannot exist or raced midnight now check what they
  claim; duplicates and a committed probe are gone; branches pinned by reading
  source text were deleted as dead code. Every module now has a coverage floor
  (`d7def7f4`); CI fails a push that adds untested lines (`e4f9dca4`), and a
  weekly workflow runs the expensive SVG and BTCPay tests (`c0f9c434`).

## 5. New features

- **ActivityPub client-to-server API, stage 1** (spec `2026-12-18-c2s-api-design.md`): a person's actor names
  `oauthAuthorizationEndpoint` and `oauthTokenEndpoint`; `POST /u/<name>/outbox` with an OAuth bearer token takes a
  bare Note, Article or Page (wrapped in a Create) or a Create of one, which is a comment (`inReplyTo`), a post in the
  community it is addressed to, a microblog post (to Public or the person's followers) or a direct message (to one
  person), and Like, Dislike, Follow (a community or a person), Undo of those, and Delete of the person's own post or
  comment. Each runs through the shared action the web and the other APIs use, answers 201 with the activity's id in
  `Location`, and needs the Mastodon scope of the same action. Nothing a client names is fetched. The owner's `GET`
  of their outbox with a token adds their followers-only microblog posts. Inbox GET, Update, Announce, `uploadMedia`
  and `proxyUrl` are not part of it (`docs/MYFEDI_GAPS.md` §1).
  - **Client ID Metadata Documents** (§8; draft-ietf-oauth-client-id-metadata-document-03, the SWICG Basic Profile's
    way for a client to identify itself; migration `c4e8b2d6f1a9`): a `client_id` that is an `https` URL names a
    client whose registration is the JSON document served there, fetched with the SSRF guard, no redirects and at most
    5 KB, kept 5 minutes to 24 hours by its `Cache-Control`. Such a client has no secret, authenticates with `none`,
    uses only the authorization code grant with PKCE, gets no refresh token, and is shown on the consent page with its
    host. The server metadata says `client_id_metadata_document_supported`. Mastodon registration is unchanged.
  - **The signed-in actor:** a person's token answer adds `activitypub_actor_id`, their actor id.
- **Calm reading (modern UI)** (spec `2026-12-17-calm-reading-design.md`, owner rulings CR1-CR4; migration
  `c8e4a2f6d1b9`):
  - **Subscription levels.** Each joined community is Front page, Quiet or Saved (`community_member.feed_level`). The
    Joined home feed and its Live view draw only from Front page communities. A Quiet home view, in both interfaces
    and offered only once the member has a Quiet community, shows the Quiet ones; Saved communities stay joined but
    appear in neither. Settings -> Your communities (`/user/settings/communities`) sets each one. "Show less from
    <community>" in a post's More menu moves a community to Quiet, with Undo. Membership, federation, the bell and
    moderation do not change. RSS and the APIs do not change either (CR3).
  - **Share to join.** When a link shared to the installed app (`/share`) names a community, feed or person this site
    already knows, the page leads with it: Join, or "You are a member", or a link to open it. Finding it is a
    database lookup, never a fetch. An unknown `/c/` or `/m/` address on another server links to Add a remote
    community, which now reads `?address=` to fill in its form. The empty home feed mentions the share sheet, but
    only inside the installed app.
  - **Where you stopped, and what is new.** On a post page, `reading.js` keeps in the browser only (localStorage
    `m-reading`, 30 days, newest 500 posts: CR2) where the reader stopped and when they last opened the post. Back on
    the post, a "Continue where you left off" button scrolls there; it never jumps by itself. Comments posted since
    the last visit are marked New, with a line counting them. Comments now carry `data-posted`.
  - **Reading style.** Settings -> Appearance on the modern settings page offers Standard (as before) or Calm. Calm
    has no Live anywhere: no Live sort or link, and a Live URL serves New. It also starts the home page's side cards
    closed, all but About.
  - **Home side cards fold.** Each card on the modern home page opens and closes from its heading (a `<details>`), and
    the browser remembers each card's state (localStorage `m-side-cards`).
- **Feedback form in settings.** A new settings page, Feedback (`/user/settings/feedback`, in the classic and modern
  settings navs), lets a signed-in member report a bug, request a feature or suggest an improvement. It is sent as a
  direct message to the longest-standing admin who is not the sender, deleted or banned, and has not blocked the
  sender (`app/user/feedback.py`); the pair's conversation is reused if there is one, and the admin is notified as
  for any message rather than sent a request. The member is thanked and told that an admin will message them if more
  information is needed, and that no one from the site (its domain's name) will ever ask for their password; the
  page warns against putting a password in feedback. Feedback every admin has blocked the sender from is dropped
  (logged), with the same thanks. An account that cannot send messages (banned, unverified, or with messaging
  turned off by an admin) cannot send feedback either. At most 10 a member an hour. No migration.
- **Usage counts on the admin home.** Beside resource usage, the admin home shows how many local accounts were
  active in the last 24 hours (`user.last_seen`) and how many anonymous visitors there were: unique client addresses
  served an HTML page while signed out that did not sign in from the same address in the window, with the pages
  served to them and a table of the browser or app families they used (`ua-parser`, e.g. "Chrome 131 / Windows",
  "Mastodon (fediverse)", "curl"), each with its unique addresses, pages and pages per address, so that crawlers
  rotating through proxy addresses stand out. Crawlers that name themselves, error responses and non-page answers are
  not counted; neither are onion visitors, who have no address. Addresses are never stored: each is an HMAC of the
  address (an IPv6 one's /64) under `SECRET_KEY`, counted in hourly Redis HyperLogLogs (about ±1%, at most 12 KB an
  hour each) that expire after 25 hours, at most 50 families an hour (`app/usage_stats.py`). The counts are the whole
  instance's, so only holders of `change instance settings` (which can't be limited to some domains) see them. No
  migration.
  Only a signed-out GET answered 200 with HTML counts as a page: redirects did, and so did other servers' POSTs to
  the inbox, which pyfedi answers 200 with an empty `text/html` body (they made Lemmy and PeerTube the largest
  "visitors"). To tell people from crawlers, a page that counts as a visit loads `usage_beacon.js`, which POSTs to
  `/usage/script` at most once an hour per browser: the addresses that did are shown as having run the page's script,
  in total and per family. One rule (`usage_stats.is_visit`, asked by the page frames as `usage_beacon`) decides both
  whether a page loads the script and whether it counts; error handlers and views that answer a page with an error
  status call `mark_error_page()` before rendering it, and a page that loaded the script but answered other than 200
  raises a `BeaconOnErrorPage` warning, so the suite catches a view that forgets. The script used to load on every
  signed-out page (a sign-in form sent back with its errors, a 404), so more addresses had run it than were counted
  as visitors. With the bot challenge on, addresses served the challenge page that got no page in the
  window are shown as turned away. Classifier signals recorded before they were kept under their class are listed
  under a heading of their own, where they had read as the last class's. Each family in the browsers table also
  lists the kinds of page it fetched (Flask endpoints, the most first), from hourly hashes per family under the
  table's own caps (`AGENT_PAGES_KEY`: families past `AGENTS_PER_HOUR` and kinds past `PAGES_PER_HOUR` count under
  Other), so one page per address on the sign-in page tells apart from one on the home page.
  Fediverse software sent to the login page is counted too, by family and the endpoint it asked for: another server
  fetching a page that needs an account (a `login_required` view, or any page of a storefront that requires login to
  browse) for a link preview gets redirected there, and only its next request, for the login page itself, showed up
  as an `auth.login` page view. Signed-out GET and HEAD requests from a fediverse family answered with a redirect to
  `auth.login` are kept in hourly hashes (`LOGIN_REDIRECTS_KEY`, at most `LOGIN_REDIRECTS_PER_HOUR` pairs, further
  endpoints under Other), with no URL and no address, and the admin home lists the most redirected.
  Solved bot challenges are listed by who solved them: a crawler that names itself and runs scripts solved thousands,
  and as crawlers that name themselves are not visitors, nothing on the page said which it was. Each solve is counted
  under the name the client gives itself, bots apart from browsers (`usage_stats.solver`), with its addresses, in
  hourly keys (`SOLVES_KEY`, `SOLVER_KEY`, at most `SOLVERS_PER_HOUR` names, further ones under Other).
- **The admin home counts the maintenance pages served.** The reverse proxy serves its maintenance page while the
  app is down, restarting or in planned maintenance, so the app never sees those requests. With `MAINTENANCE_LOG`
  set to a file the proxy writes one JSON line to per maintenance page (`ts` and `status`, no client data), the usage
  counts add "Maintenance page served" for the last 24 hours, by status (`app/maintenance_log.py`, which also reads
  the files the proxy rolled the log into, and describes a Caddy access log that does this). Unset, nothing is shown;
  a log directory that cannot be read shows as unavailable. A line may also carry the request's `method` and its
  `kind` (a short name the proxy gives it, such as `inbox` or `page`); the admin home then lists the pages by method
  and kind, with those logged without them as "not recorded", so a federation delivery its sender retries is told
  apart from a person who saw the page.
- **Fewer 502s while the app restarts.** gunicorn resets the requests it has accepted but not begun when it stops,
  and Caddy resent only a request whose dial failed, so every restart cost a few POSTs a 502. The `Caddyfile` now lets
  Caddy resend a request whose round trip failed when that does no harm: GET and HEAD, and a POST to an inbox, which
  ignores an activity it already has (`request_buffers 1MiB` so the body can be sent again). A form or API POST is
  never resent. It also drops idle connections to the app after 15 s, before gunicorn's 20 s keepalive does, so it
  never sends a request on a connection the app is closing. Measured with gunicorn 27.0.1 and Caddy 2.11.9, one of two
  app copies stopped under keep-alive POST load: 13-15 502s for inbox POSTs before, none after.
- **The event streams wait for their service while it restarts.** `/notifications/stream`, `/live/stream` and
  `/api/v1/streaming` had no retries in the `Caddyfile`, so a browser reconnecting while the notifications or
  streaming service restarted got an instant 502 (and the proxy's error page, if it has one). Their dials are now
  retried for 30 s, as for the app. Measured with Caddy 2.11.9 under GET load while the upstream restarted: 1386 502s
  without, none with.
- **Fediverse servers get a link preview on a members-only domain.** A signed-out GET for a community page
  (`/c/<name>`) or a profile (`/u/<name>`) from fediverse software (`usage_stats.agent_family`), with a browser's
  Accept header, on a domain that requires login to browse and federates, is answered 200 with a page of Open Graph
  tags instead of the login redirect: the actor's handle (`!name@host`, `@name@host`) and "A community on" or "An
  account on" the site's name, no script and `noindex`, with `Cache-Control: no-store` and `Vary: Accept,
  User-Agent`. Anyone can send such a User-Agent, so it shows only what an unsigned ActivityPub fetch of the actor
  shows under secure mode: no display name, summary or icon. An actor that fetch refuses (local-only, private,
  another hosted domain's, remote, deleted or banned) and a domain that does not federate keep the login page (spec
  `2026-12-20-fediverse-link-preview-design.md`).
- **The bot challenge checks its proof.** `ANOOBIS`'s challenge page solved a puzzle nobody checked and set
  `anoobis3=ok` itself, and `check_anoobis` only asked whether the cookie existed, so any client could skip it. Now
  the page gets a challenge signed by the server (the onion forms' proof-of-work: `sha256("salt:nonce")` with leading
  zero bits, solved by `onion_pow.js`'s `solve` through `anoobis.js`), `/anoobis/pass` checks the answer and sets the
  cookie to a signed pass good for 30 days (HttpOnly, SameSite=Lax), and only a pass signed here lets a browser
  through. The server picks the difficulty from the user agent (phone or not). Onion visitors are not challenged
  (Tor Browser's safer modes run no script), the allowlist of link previewers and search engines grows (Misskey,
  Sharkey, Akkoma, GoToSocial, Bluesky, Slack, Telegram, WhatsApp and others), and the page says what to do without
  JavaScript (`app/anoobis.py`).
- **The bot challenge offers the onion.** On a site with an onion domain, the challenge page links to the requested page
  there, for a visitor without JavaScript or whose browser fails the check (Tor Browser's safest mode runs no script).
  That link and the Caddyfile's `Onion-Location` header write a bare community, account or feed name in full
  (`/c/art` as `/c/art@<this domain>`), since the onion would look for one of its own; the header offers the page behind
  the challenge, and nothing where the onion's copy could be another page. A second domain's site block offers it too, and
  its challenge page's link stays on the onion, though links to our other hosts move onto the domain shown
  (`data-onion-offer`).
- **Bluesky comes back after a long stop.** Jetstream refuses a cursor older than it keeps, and the consumer asked with
  the same one for ever. It now starts at the present and reads each followed account's latest posts.
  Members' own accounts that bring their posts in are caught up too: the latest posts written there since the member
  switched that on (`social_connection.import_since`, migration `b8f3d6a2e9c4`; an import already on counts from the
  upgrade), oldest first. Both happen whenever there is no cursor to resume from, a restart included. A post that the
  stream and a catch-up carry at once is brought in once, and one whose post was purged here does not come back, even
  if Bluesky would not delete it (`atproto_own_post` keeps the keys, as long as the connection). Nor does a purged post or reply of another
  account, even when a new reply or repost asks for it (`atproto_actor_post`); that reply or repost is dropped.
- **The bot challenge can ask a classifier, and send crawlers to a tarpit.** Optional: with
  `ANOOBIS_CLASSIFIER_URL` set, each signed-out request to a guarded page is classed by an external service as
  likely-human (challenged), likely-legitimate-bot (served) or likely-malicious (redirected to `ANOOBIS_TARPIT_URL`,
  or challenged when that is unset), in place of the user-agent allowlist. The service is told when the challenge is
  served and solved, and when the challenge page's hidden link `/anoobis/more` (disallowed in robots.txt) is followed,
  so it can list clients that never solve it. Any failure falls back to the allowlist. The admin home counts
  requests per class, and under each class per signal (a request can carry several), and solved challenges, and names each class by what is done with it
  (likely-human is "not identified: sent to the challenge"). PieFed also sends the headers a classifier needs to
  check a browser's headers against each other (Sec-Fetch-Site/Dest, Sec-CH-UA-Platform/Mobile, Accept,
  Accept-Encoding), whether robots.txt disallows the requested path for the client's user agent, and tells it when
  robots.txt is served to a signed-out client. The admin home also counts anonymous page views by kind of page.
  A CMS page, which matches no route and so has no endpoint, counts as `cms_page` (and so does a members-only
  one's redirect to the login page), not as `(none)`.
  The honeypot link `/honey` tells the classifier too, on the first visit rather than the honeypot's third (crawler
  fleets fetch it once per address), and sends the client to the tarpit; its requests are counted on a line of their
  own, not as anonymous visitors and pages, which they had come to dominate.
  The uptime endpoints `/health` and `/health2` are not counted as pages either, and Friendica's user agent
  (`Friendica 'Codename' version; url`, without a slash) groups as fediverse software like the others.
  Misskey's forks, which name themselves in its place (Catodon, CherryPick, Foundkey, Cutiekey, Meisskey,
  Calckey, Iceshrimp.NET), group as fediverse software too and are not challenged; before, a Catodon server's
  link previews were counted among the browsers.
  What the challenge leaves open (signing in, the about and privacy pages, the APIs, federation) and any request but
  a GET or HEAD asks the classifier's `/v1/ancient` for a signed-out browser user agent (`Mozilla/`) with no pass and
  no token: a browser it calls ancient goes to the tarpit there too (a 303 for a POST), counted as a likely-malicious
  `ancient-browser` verdict. Static files and the hidden link are not asked about; a failure lets the request through.
  On the sign-in and sign-up pages it is asked of every user agent, and any signal the classifier answers with
  (`signals`, for a client that does not say what it is, say) sends the client to the tarpit, counted under that signal.
  Protocol: `docs/anoobis-classifier.md`.
- **Certificates for hosted domains.** `GET /tls-check?domain=<name>` tells the web server whether a name is a hosted
  domain or its `www.`, so Caddy's on-demand TLS can fetch certificates for domains added in the admin with no change to
  its configuration. `GET /tls-check/names` lists them, for a copy to use while the app is down. Both are 404 to everybody
  but the addresses in `TLS_CHECK_CALLERS` (new, empty by default), and to any request with `X-Forwarded-For`. Nothing
  changes until a web server is set up to ask: `docs/hosted-domain-certificates.md`.
- **Hosted domains are checked** (2027-01-01, migration `f2b7d9c4a1e8`: table `domain_check`), where the new setting
  `SITE_ADDRESSES` says what they must point to; nothing changes without it. Every minute `flask send-queue` queues a
  look at each domain: its own name servers are asked for its addresses, its CAA records and, for a name a member
  brought, a TXT record with a code of theirs; then it is visited over HTTPS. Admin, Domains shows each one's state and
  what is wrong, and the member who runs one sees on their Subscription page which records to set. They are told, by
  notification and email ("A member's site: it works", which an admin may reword), when it first works; holders of
  `manage domains` are told when it does not after 20 minutes. `/tls-check` is a yes for a new domain only once its DNS
  has been right. A member who brought the name administers it only once their code was seen (migration `c4e8a1d7b3f6`).
  Needs dnspython, until now installed for another package. `docs/hosted-domain-certificates.md`.
- **`compose.yaml` opens port 8030 to the machine itself only** (`127.0.0.1:8030:5000`). It used to be open to every
  machine that could reach the host, past the reverse proxy. **If your reverse proxy or tunnel runs on another machine,
  change that line back to `8030:5000` before you update, and let only that machine through your firewall.**
- **The bot challenge guards every page.** It used to guard only the views carrying `check_anoobis` (posts,
  communities, profiles, domains, topics, feeds, the modlog), so crawlers read the home page and its paging, the
  community and topic lists and CMS pages unchallenged. A `before_request` gate (`app/anoobis_gate.py`) now sends
  every signed-out GET or HEAD through it, except what is not a page for a browser: what the login gate opens on
  every storefront (signing up and in, about, privacy, the challenge, robots.txt, health checks, webhooks), ActivityPub,
  the APIs and app blueprints, RSS feeds and other views with their own token, `/.well-known/`. The challenge returns
  to the page with its query; htmx requests get `HX-Redirect`.
- **A CMS page can be open to every visitor.** A box on the admin CMS page form (both interfaces), "Open to every
  visitor, with no bot check", lets signed-out visitors read the page at exactly its URL without the bot challenge, as
  they read the privacy page: for pages outside services must reach, such as a data-deletion page an app store's
  reviewers fetch. An ancient browser still goes to the tarpit. A page cannot be both members-only and open (the form
  and `flask cms import` refuse it; members-only prevails in a row that is). The open URLs are memoised and forgotten
  whenever a page is saved, deleted or imported. The login gate already let CMS pages through. Migration
  `d4a8c2e6f1b3`; spec `docs/superpowers/specs/2027-01-01-cms-open-page-design.md`.
- **Mastodon streaming.** Apps signed in through the Mastodon API get live updates: the ten
  `/api/v1/streaming/*` operations and the WebSocket, from a separate uvicorn process fed by Redis, each event
  checked against the REST read it stands for. Off until `STREAMING_URL` is set. The Mastodon API now reports
  4.3.0 with API level 2 (spec 2026-11-07-mastodon-client-api-design §9, §10).
- **Payments.** Admins connect Stripe, define offers and read a payment ledger at
  Admin > Payments, with the `manage monetization` permission. Credentials are encrypted in
  the database under `PAYMENT_SECRETS_KEY`. Members pay and cancel at `/donations`, and a
  member can hold several subscriptions, one per group. Admins can also add links to
  Patreon, Ko-fi or anywhere else, and logged-out visitors can make one-off donations. See
  `INSTALL.md`. Spec
  `docs/superpowers/specs/2026-11-05-monetization-infrastructure-design.md`.
- **BTCPay Server.** Admins connect their own server at Admin > Payments and take crypto for
  donations and prepaid periods, which members renew by paying again. It can be offered on an
  onion domain if it has an `.onion` address of its own. See `INSTALL.md`.
  Checkouts are screened against sanctions by the payer's location: a payer whose address (or the operator's
  `COUNTRY_SOURCE_HEADER`) puts them in a country on the list at Admin > Payments > BTCPay Server is refused with
  451 before any invoice is made, at `/donations` and at paid registration. The list starts as BY, CU, IR, KP, RU,
  VE until an admin saves their own; an empty list turns the screening off. A payer whose country cannot be told
  (an onion request, a private address, no `GEOIP_COUNTRY_DB`) goes on, and the log says so. Stripe and PayPal
  checkouts are not screened: those providers screen their own side.
- **PayPal.** Admins connect it at Admin > Payments, for subscriptions and one-off donations. It
  hasn't been run against PayPal yet, so try the sandbox first. See `INSTALL.md`.
- **Private and paid domains.** "Require login to browse" is now per domain, and refuses everything
  not on a short list, so a private site no longer answers logged-out API calls. **An integration
  that reads a private instance's API without logging in must now log in.** A domain can charge a
  first subscription fee at registration, and restrict a member whose subscription has lapsed. See
  `INSTALL.md`.
- **The Donate page is a CMS page.** `/donate` is seeded and edited at `/admin/pages`, and any
  CMS page can opt in to a header link, a footer link and the sidebar. Spec
  `docs/superpowers/specs/2026-11-05-cms-donate-page-design.md`.
- **A media cap.** Local copies of remote posts' images last `remote_image_cache_days`
  from the post's arrival; relay expiry runs hourly so its backlog drains. Both run in
  `expire_old_media.sh` (2.2.1).
- **Third-party client apps** (plan `docs/superpowers/plans/2026-11-07-api-completeness.md`).
  Members can use, against a PieFed account:
  - Mastodon apps: Tusky, Mastodon's own, Phanpy, Elk and others;
  - Pixelfed's official app, PixelDroid and Fedilab, with direct messages and stories;
  - NewPipe, and PeerTube's own app with uploads;
  - Jerboa;
  - AntennaPod, which syncs subscriptions and listening through gpodder.net sync;
    Kasts and gPodder speak the same API but have not been tried.

  Members manage the apps and app passwords at `/user/settings/apps` (2.3, 2.4). The
  harness `interop/apps/` drives 21 apps; every one that can reach PieFed logs in, reads
  and posts, as its matrix expects.
- **Chat requests, muting, hiding and pictures**, for the web chat and apps alike (2.3).
- **Local boosts, mutes and Web Push**, for apps (2.3).
- **Sidebar order.** Admins order and hide the home and community sidebars' boxes, per
  site and per domain (2.3).
- **Footer links.** The source-code, bug-report and get-involved links are set on the site
  profile (2.2, 2.3).
- **HLS video.** An admin can offer videos as HLS streams too, for HLS-only players such
  as P2Play. Uploads are repackaged with ffmpeg's stream copy into one fragmented MP4 and
  playlist per resolution, with a master playlist, on disk or in S3. Off by default
  (2.2; rulings H4, HL1 to HL3).
- **Connected accounts.** Members connect their accounts on other services at
  `/user/settings/connections`, and their public posts are published there too, reshaped
  for each. Bluesky is the first (atproto OAuth, a handle or server to sign in at): text cut
  to 300 characters with the link back, hashtags and links as facets, up to four pictures
  with their alt text, NSFW and NSFL as self-labels. The post form has "Also post to" boxes,
  ticked by each account's default, and the alpha API takes `crosspost_to`; the author sees
  on the post where it went, with Retry for a failed copy. Deleting or removing a post
  deletes its copies; restoring sends them again. Nothing leaves a private or local-only
  community, a private instance or an onion domain, and only public posts go. Admins switch
  each service on at Admin > Connected accounts once its credentials are set (2.2).
  Facebook Pages came next: a member signs in with Facebook and picks a Page they post to;
  posts become Page posts with the text and link back, a link card, one photo or up to ten,
  and edits change the message. Facebook does not allow posting to personal profiles (ruling
  C1). Instagram followed, two ways in (ruling C6): through Facebook, for an account linked to
  a Page, which can delete copies, or directly with Instagram's own sign-in, whose copies are
  deleted by hand. Posts with pictures become a photo or a carousel of up to ten, with the
  text, hashtags and link as the caption; Instagram fetches each picture from a signed
  address on the main domain that works for an hour. Last, YouTube: a post's uploaded video
  goes to the member's channel, public, with the title, the text and link as its
  description, and the tags; edits change those, and deletes delete. The instance shares
  the Google project's 100 uploads a day, and uploads past it wait for the next day.
  From Mixpost's posting engine (ruling C7, `e527654d`): Meta's usage headers and rate-limit
  errors pause sending to that app or Page until the window passes, without spending
  retries, and Facebook Pages take a post's uploaded video, sent in chunks.
  Per domain (rulings C8 to C12): a domain's admins, with the new domain-scopable permission
  "manage domain connected accounts", set the domain's own Meta, Instagram and Google apps
  and its own Bluesky key at Admin > Domains > Connected accounts, so its members' Pages and
  channels stay theirs under the domain's own app; members use their home domain's app where
  it has one, else the instance's, and sign in on their home domain. Each domain may switch a
  service off, or on only when it has an app. A different app, or going back to the
  instance's, asks the members who connected with the old one to connect again; a new secret
  for the same app does not. Admin > Connected accounts lists the redirect addresses each
  domain needs registered in the instance's apps (`a960a103`). The settings page says what
  Facebook and Instagram need of the member, and links the site's own guide when it has a
  CMS page at `/help/connected-accounts`.
  From Postiz's posting engine (ruling C13): a copy is never sent twice because an answer was
  lost. A network failure after a request went out is told apart from one before it; Bluesky
  copies are made under a record key chosen first, which a retry looks up, and YouTube uploads
  resume where they stopped; a Facebook or Instagram post whose publishing call got no answer
  is shown to its author as "Maybe posted", with Retry, and never retried by itself.
  Instagram copies keep their id when their link cannot be read. Work a service finishes later
  waits as "processing" and is asked after each half minute, for up to half an hour: Instagram
  publishes a post once Meta says its pictures are ready, as Meta asks. Bluesky gets a post's
  uploaded MP4 as its video (up to 300 MB, uploaded to the member's own server, no new
  permission), and text and link when the server will not take it. Each service takes a few
  copies at once (YouTube two, the others four), and the rest wait their turn. A copy is checked
  again just before it goes, so a post made private or removed meanwhile is not sent, and a copy
  made for a post deleted while it went is deleted in turn (`fe0187c3`). Spec
  `docs/superpowers/specs/2026-11-13-connected-accounts-design.md` (rulings C1 to C13;
  `83aa1637`, `5f5f2e77`, `23529744`, `6516ec15`, `c16d585b`, `e527654d`).
- **Bluesky accounts made here.** A member creates `@name.<their home domain>` in one click
  on the connected accounts page, on a Bluesky PDS run beside PieFed: their microblog posts
  go there whole and are ticked on the post form, while a post in any other community goes as
  a link card only when ticked (a new Bluesky connection starts unticked for those). The
  handle is the member's own name, never another's; a taken one offers the next (`alice-2`). Their profile
  (name, bio with a link back, avatar, banner) goes with it, and so do their latest 50
  microblog posts, with their own times. They can turn the account off (it keeps its name
  and reads as deactivated), on again, rename it, get an app password for Bluesky apps, or
  delete it; deleting a PieFed account deletes its Bluesky account (a deletion the server has not
  confirmed is asked again daily). Accounts get an address that receives no mail. A new PDS may hold 100
  accounts on Bluesky's relay, so a member past the cap waits on a list ordered by followers,
  told when their place is ready; the daily maintenance frees places by the slot policy and
  fills them, and admins can give or keep a place at Admin > Connected accounts, where they
  also switch creation on. Each domain may switch it off, or on, at Admin > Domains >
  Connected accounts. Every write from the PDS takes its turn in a budget kept under the
  relay's event limits, deletes first and backfill last. Spec
  `docs/superpowers/specs/2026-11-23-atproto-federation-design.md` (rulings A1 to A10).
- **Bluesky into PieFed.** A member follows a Bluesky account by its handle or DID (`/u/alice.bsky.social`); the follow
  is accepted at once and sends nothing, and the account's latest 20 posts are read from its server. From then on its
  posts arrive in the microblogs, its replies under the posts they answer (missing parents are fetched toward the root),
  its reposts as boosts, and its deletes delete, through Jetstream: `flask atproto-jetstream`
  (`entrypoint_jetstream.sh`), a long-lived service of its own, hands each event to Celery. Self-labels mark posts
  NSFW or NSFL, and an account or post that asks to be hidden from logged-out readers is. Bluesky accounts are remote
  users on the `bsky.app` instance, so blocking that instance blocks the network.
- **A member's Bluesky identity.** A member's Bluesky account here, or an own account they let PieFed use ("Use for
  follows and replies", a second sign-in for the wider permission), is their identity: an upvote of a Bluesky post or
  reply is a like there, a boost a repost, a reply in a Bluesky thread a reply there, and following or blocking a
  Bluesky account follows or blocks it there. Undoing any of them deletes it, and private votes send nothing. A
  microblog post linking a Bluesky post quotes it. What comes back: replies, likes and reposts of members' copies and
  replies, follows of their accounts (a follower here, and a notification), mentions (a Mention), and quote posts,
  shown as quotes. Bluesky notifications are read every two minutes (by `flask send-queue`) for what Jetstream does
  not carry. On a Bluesky post, a member with no Bluesky account is offered one; what they did meanwhile goes out once
  it is ready. Bluesky authors show as `@handle` with a Bluesky badge.
- **Bluesky accounts coming and going.** A Bluesky account that is deactivated, suspended or taken down has its
  posts and replies hidden until it is back; a deleted one's are purged. A member's own Bluesky account that Bluesky
  suspends, deletes, renames or that moves to another server is shown as such on the connected accounts page, the
  member is told, and a moved one can be connected again. Posts a member writes in Bluesky apps become their
  microblog posts here ("Bring in posts I write on Bluesky", on for accounts made here), never copied back; deleting
  one on either side deletes the other. Blocking the `bsky.app` instance stops the network coming in.

There are 146 `feat` commits. The first twelve came during the coverage
campaign:

| Commit | Feature |
|---|---|
| `2bf6c3cb`, `61c1acff`, `a5885033` | Helpers for reading Announce activities, boost cache entries, and boost recording and removal |
| `f1d8cb26` | Ingest boosts of microblog posts from followed accounts |
| `a1f5eb35` | Handle Undo of microblog boosts (boost counts could previously only rise) |
| `b8bcd7ce` | Posts boosted by followed accounts appear in the feed |
| `f4d35ce9` | An ActivityPub visibility classifier |
| `65c524b1` | Refuse followers-only and direct content at ingest |
| `0254fdec` | Resolve unknown remote handles at `/u/<user@host>` for signed-in HTML requests |
| `6659cdd4` | Admin tool to follow accounts from a Mastodon server's directory |
| `5f531bf7` | Configurable redirect policy |
| `df3d3236` | A read-only report of actor rows whose profile host disagrees with their domain |

Features finished or added through `fix` commits under owner rulings:

- Event "More info" link: stored, rendered, federated and ingested (R223,
  `d8f7a9f5`).
- Reply keyword filtering, with the comment API `filtered` flag (R168,
  `43512918`).
- Outbox paging (D173, `ec61f68e`), with paged backfill (`055e0937`).
- Chat reports federated as a `Flag` (D761, `9390ec0a`, `dbc61619`).
- Quote authorisation records (R205, `35abcf19`).
- Private-instance RSS by member token (R219, `619de402`, `c1f96cb0`).
- "Request declined" state for refused follows (R265, `9d488574`).
- NSFL control for local communities (R203, `327fcddd`).

The other 134 came from the feature tracks after 2026-10-01. Their behaviour
is described in 2.3 to 2.5:

| Track | Spec | Features |
|---|---|---|
| Visibility | `2026-10-01-activitypub-interop-design.md` | Followers-only posts and replies, stored, enforced, accepted and created locally; hidden-reply placeholders; signed-fetch entitlement |
| Rich content | same | Content warnings, multi-image galleries, sensitive-image blur, Castopod episode audio and covers |
| Discovery (D24) | `2026-10-03-discovery-seeding-design.md`, `2026-10-05-proactive-discovery-sync-design.md` | Directory refresh, search fallback, podcast communities and credits, proactive sync, Media tab, wider-network video search |
| Live | `2026-10-07-microblog-live-feed-design.md` | Live view on microblogs and home tabs, `/live/stream` |
| Relays | `2026-10-08-activitypub-relays-design.md`, `2026-10-13-relay-forward-origin-fetch-design.md` | Relay subscriptions, relayed-post storage and expiry, origin fetch of unverifiable forwards |
| Server views | `2026-10-08-microblog-instance-views-design.md`, `2026-10-08-server-views-in-community-list-design.md`, `2026-10-13-server-view-join-design.md` | `/c/microblogs@<host>`, listing in `/communities`, joining |
| Security | `2026-10-10-ap-security-track-design.md` | RFC 9421 inbound and double-knock, key refetch, secure mode, followers-only posts in local microblogs |
| Interop C1 | `2026-10-11-ap-interop-c1-design.md` | JSON-LD content type, actor Update, Undo of EmojiReact, Flag, Add and Remove, Group self-Delete, Person collections, user outbox, `rel="alternate"` links, WebFinger-confirmed handles |
| Interop C2 to C5 | `2026-10-12-ap-interop-c2-quote-posts-design.md` and C3 to C5 | Quote posts on input, multi-language variants, media-type objects, count-only likes, shares, liked and following collections |
| Interface | | Italian, Korean and Russian translations offered (`15dc82fc`) |
| Media cap | | Remote post images evicted by age, hourly relay expiry, orphan sweep of `media/posts` |
| OAuth and read layer (W0) | `2026-11-07-mastodon-client-api-design.md` §3.1, plan W0 | OAuth 2 server, Authorised apps page, `app/reads/` under `/api/alpha` |
| Mastodon (W1) | `2026-11-07-mastodon-client-api-design.md` | Accounts, timelines, statuses, notifications, search, media, follows, local boosts, mutes, Web Push, admin scopes |
| Pixelfed (W1.4) | `2026-11-10-pixelfed-app-design.md` | Pixelfed's routes for its three apps, direct messages on chat (requests, mute, hide, pictures), stories |
| PeerTube (W2) | `2026-11-09-peertube-read-api-design.md`, `2026-11-09-peertube-login-design.md`, `2026-11-10-peertube-upload-design.md` | Read API, 480p and 360p renditions, login, subscriptions, ratings, history, notifications, resumable upload |
| Lemmy (W3) | `2026-11-10-lemmy-v3-design.md` | `/api/v3` for Jerboa, member endpoints |
| gpodder (W4) | `2026-11-12-gpodder-sync-design.md` | App passwords, devices, subscriptions that join communities, episode actions that mark posts read |
| Sidebar | | Box order and hiding per site and domain (`5c424327`) |
| Custom themes | `2026-11-18-custom-themes-design.md` | A domain's theme holders copy a shipped theme, rename it, edit its CSS, add images and fonts, preview it and retire it; it is offered in every theme picker on that domain only. Shipped themes stay read-only (`cfa0caf5`..`1d59b744`) |
| Theme code | `2026-11-18-theme-code-import-export-design.md` | Export a custom theme as one zip and import one; holders of the new `manage theme code` permission (domain-scoped, admin-equivalent) give a theme Jinja template overrides of any app template and its own `scripts.js`. A page that fails in theme code renders again without it. Archives are checked whole before anything is stored, and fuzzed (`theme_archive`) (`a21ccbca`..`e553d453`) |
| Closed domains and referral codes | `2026-10-31-referral-codes-design.md` RC11a | In referral-code mode a valid code opened signup on every closed domain (RC11). Each domain's settings page now has "Referral codes open a closed domain", on by default; off, the domain shows "Registration is closed" and refuses every signup, by form or API, code or not (`33812c3b`) |
| Plain community names | `2026-11-19-plain-community-names-design.md` | A user setting, "Enable FediVerse instance details", off by default and for logged-out visitors. Off, the web view names communities by name alone (no `@domain`), and `/c/<name>`, community links, `!name` mentions, the communities menu and the All communities list (each name once), post destinations and community themes resolve a name to the local community, else one the reader joined, else the most subscribed one. API, ActivityPub, stored text and action URLs are unchanged. **Behaviour change:** existing users see plain names until they turn the setting on |
| Deleting gift codes | `2026-11-15-paid-membership-design.md` D3 | An admin (Admin → Payments → Codes) and the member a gift code was made for (their referral page) can delete it. It stops working at once; whoever used it keeps what it gave |
| Codes on every paid domain | `2026-11-15-paid-membership-design.md` D3 | An admin's gift or discount code admits at signup on any domain that charges for joining and sells its tier (was: the primary domain only, where any gift was taken); the link to join with a code made for a member names the domain they are on when it works there |
| Referral codes on paid domains | `2026-10-31-referral-codes-design.md` RC9, RC10 | A domain where joining is paid for takes a referral code when its "Referral codes open a closed domain" switch is on (was: the primary domain alone), admitting with what the code gives there; a member's referral link names that domain when they view it there |
| Saying what a referral code gives | `2026-11-15-paid-membership-design.md` D3 | On a paid domain, a registration form opened from a referral link says what the code gives: a discount with the first and later price of each tier it covers (and that it covers no others, if so), or a gift's length and tier, with nothing to pay now. A code that would be refused gets no note. The page before paying calls the discount "Referral discount", not by the discount code's own name, which the visitor never saw, and says that later payments are at the full price |
| Tier, period and payment method at sign-up | | Registering on a paid domain asks three short questions (tier, monthly or annual, card, PayPal or bitcoin) instead of listing every offer, with the domain's own tier by card chosen at first. A tier's offers are those whose titles are alike up to the first comma or bracket (`Gold, monthly (Card)`). Offers this can't tell apart, or whose price depends on the payment method, stay one list |
| Domain scheme | | Admin → Domains no longer offers http: a new domain is https (a hidden field, and nothing else is accepted); an onion host is stored as http, since Tor encrypts it |
| Project links | | Source, bug-report and get-involved URLs; nodeinfo and Mastodon source (`b65b4fd6`) |
| HLS | | Optional HLS copies, backfill and delete, PeerTube streaming playlists (`8e94a322`) |
| PeerTube for P2Play | | My videos, video reports (`c9683362`) |
| Domains as tenants (phase 1 of 3) | `2026-11-20-multitenant-domain-config-design.md` MT1, MT3 | Each domain's configuration is one `domain_config` row, the default domain's included (the row with no domain): `Site`'s per-domain columns, `domain_branding` and `site_domain`'s storefront columns moved into it (migration `b9e4d2a7c1f6`). A sister's blank value is the default domain's. `g.site` is the request's domain's view; `Site` and `SiteDomain` still read and write the moved names. A commit writing a domain's configuration clears its memo, so a change (privatising the instance, say) applies on the next request rather than up to a minute later. The `settings` keys that are a domain's (announcement, signup checks, referral limits, upload limits, redirect policy, the chooser listing and others) are `domain_config` columns too (migration `c3f7a1e9d5b8`): `get_setting` reads the request's domain and `set_setting` writes the default domain's |
| Domains as tenants (phase 2 of 3): one admin page per setting, for the picked domain | `2026-11-20-multitenant-domain-config-design.md` MT4 | The admin domain picker also chooses which domain a settings page edits, and keeps the choice the list pages use. The Site page edits the picked domain's profile and look (name, tagline, logos, sidebar, announcement, about, legal information, links, contact address, default theme, additional CSS): the Branding page folded into it (its address opens it with the domain picked), and the default domain's theme and CSS moved there from Misc. A sister's blank field shows the default domain's value. `edit domain branding` on a sister changes its branding fields; the rest take `change instance settings`. Replacing the default domain's logo removes only files a logo upload wrote, as a sister's always did. The Misc page edits the picked domain too: each of its settings on a sister may be the default domain's (a yes/no box becomes "the default domain's", yes or no; a number may be left blank) or its own; the instance-wide ones are shown on a sister's page and changed on the default domain's; and a sister's own registration, paid tier, grace days, referral codes and login, from the old Domain settings page (whose address opens it), are there for `manage domains`. The default domain's configuration row holds each setting's value rather than NULL (migration `e4a9c7d2b6f1`), so what the page shows is what is in effect. The Sidebar page orders the picked domain's boxes (the per-domain sidebar address opens it), the Chooser page sets the picked domain's chooser entry (the list it comes from and whether this server publishes one stay instance-wide), and a Themes tab opens the picked domain's themes |
| Domains as tenants (phase 3a): what one server stores for every domain | `2026-11-20-multitenant-domain-config-design.md`, the storage rule | Content settings that also decide what is stored take the most permissive domain's value for storage, and each domain's own for what it shows: a peer's NSFW or NSFL community, feed or podcast is taken in (and backfilled) when any domain shows them, a peer's downvote is stored when any domain counts downvotes, an incoming reply is dropped by the gif or "this" filter only when every domain has it on, and admins are alerted about a peer's chan image when any domain asks. A local reply or upload is held to the filters of the domain it is made on, a local community's NSFW and NSFL to its own domain's switches, and registration declines the referrers the request's domain names |
| Domains as tenants (phase 3b): one way of saying who may register, one of who may read | `2026-11-20-multitenant-domain-config-design.md` MT6, MT7 | Each domain has a registration mode (Open, Require application, Closed, Referral code) and a private-instance switch; a sister left blank has the default domain's. A sister's separate "who may register" (anyone, closed, paid) and "require login" settings are gone: whether a domain's members pay is a switch of its own (never inherited), and a paid domain can be closed while its members go on paying. Migration `f5b1d8e3a7c9` writes out each domain's current behaviour: a closed sister is Closed, or Referral code where a code opened it; a sister's login setting is its own private instance. A new domain is readable without login until it says otherwise, and a federating domain cannot come to require login by inheriting it. The Misc page shows a sister's registration mode and login as settings that may be the default domain's (changed with `manage domains`), the domains list shows each domain's mode and whether its members pay, and a paid sister in referral-code mode now offers itself to Lemmy clients as taking an application, as a paid default domain did |
| Domains as tenants (phase 3c): what a domain publishes is its own | `2026-11-20-multitenant-domain-config-design.md`, Read path | What a domain tells other servers and apps as its own (its name, tagline, about, contact address, logo) is read from one place, the row it stores its own values in, the default domain's being the first row; the per-module primary-domain branches are gone. A sister publishes its own contact address where it set one (it published none). The default domain's site actor shows its own logo as its icon, as a sister's does (it showed PieFed's), and an unnamed default domain goes by its host name, as an unnamed sister does |
| Domains as tenants: one domain picker on every admin page | `2026-11-20-multitenant-domain-config-design.md` MT4 | The domain picker is on every admin page with the admin tabs, with one choice kept for them all: a settings page edits the picked domain, a list shows its rows, and an instance-wide page (Federation, Emoji, Instances and the rest) says its settings apply to every domain. Picking applies at once (the Show button remains without scripts), the label is Domain everywhere, and a page with one domain to offer names it. The Registration and Referrals tabs follow the picked domain's registration mode. A local-only domain is still offered only on itself, or once picked from the Domains page. The Payments page lists the offers on the picked domain (an offer on no domain in particular is on every one), with a Domains column saying where each is offered; a local-only domain there is counted, never named off its own domain |
| The role form, easier to work through | `2026-11-03-rbac-design.md` | Each permission group folds, its heading counting what the role grants (groups that grant something start open), with Grant all and Grant none. A permission's domains are one dropdown (All domains, Selected domains) shown only while it is granted, with a toggle per domain shown only for Selected domains. A search box, a Granted only switch, Expand all and Collapse all narrow the list, and the role-wide domains can be applied to every granted permission at once. Without scripts every control shows, as before; the form posts what it did |
| A deployment's own maintenance page | `Caddyfile` | Every PieFed site imports any Caddyfile snippets a deployment mounts in `/etc/caddy/maintenance/`, ahead of its routes, so it can show a maintenance page: for planned work (`error 503`) and when the app cannot answer (`handle_errors 502 503 504`). With nothing there, Caddy logs that the pattern matched nothing and the sites are unchanged |
| Microblog feed | `2026-11-21-microblog-feed-setting-design.md` | A user setting, "Shown in Microblog Feed": Microblog posts only (the default), Community + microblog posts, or All activity (includes comments & replies). It decides what Mastodon and other microblog software see of the person: their ActivityPub outbox, the Mastodon client API's account statuses and home timeline (for a local author), and whether their followers' servers are sent their community posts and, at All activity, their public comments (newly). Followers-only posts and comments, and anything sent to people they mention or to a community's followers, are unaffected. Migration `9c1e42dfcd53`. **Behaviour change:** existing users' outboxes and Mastodon feeds show their microblog posts only, and their followers stop receiving their community posts, until they choose a wider setting |
| Private microblog posts | `2026-11-22-private-microblogs-design.md` | A user setting, "My microblog posts": Public and federated (the default) or Private: this server only, not federated. A private post is stamped local-only: never sent to other servers, seen only by people signed in here, and its replies follow it. The microblog compose form ("Privacy"), the alpha API (`local_only`) and the Mastodon API (`local_only`, glitch-soc's name) choose per post, defaulting to the setting; the quick post box uses the setting. Fixed at creation, like visibility: changing the setting affects new posts only. A private post is never prefilled into a cross-post where it would federate. Migration `2daa520cdaa7` |
| Profile privacy | `2026-11-26-profile-privacy-design.md` | Three user settings decide what other people see on a local user's profile: their microblog posts always, their community posts ("Show my posts in communities on my profile") and their comments ("Show my comments on my profile") only when opted in, and their followers as a list (the default), a count or not at all ("My followers"). They apply to the web profile and its post and comment counts, the profile's RSS feed, the alpha API's person listings and counts, the Mastodon API's follower count and `hide_collections`, and the ActivityPub followers collection's count. The person and staff who may view user details see everything; a remote person's profile is unchanged. The outbox and Mastodon account statuses stay with the microblog feed setting. Migration `f2b7c9d4e1a6`. **Behaviour change:** existing users' profiles show only their microblog posts until they opt in |
| A user's own sidebar order | `2026-11-22-user-sidebar-order-design.md` | Settings, Sidebar: a signed-in user chooses which of the home page's and community pages' sidebar boxes they see and in what order, each sidebar separately, with the same up, down and hide buttons as the admins' page, and can go back to the site's order. Only the boxes the domain shows are offered: a box the admins hide stays hidden. Migration `5b7e0c3d9a41` |
| Sidebar live feed box | `2026-11-22-sidebar-live-feed-design.md` | A "Live feed" box for the home and community sidebars: the newest posts, kept current like the Live tabs. Off by default; an optional box, offered to every user whatever the domain chose (an admin who shows it shows it to everyone who has not hidden it). All posts by default, microblogs included (which the All tab leaves out), or (Settings, Sidebar) only from the people and communities the user follows. Signed-in readers only; its fragment `/sidebar/live_posts` has its own 12/minute budget. A post the teaser would blur or fade is left out. Migration `8d2f6a1c4e70` |
| Tag page sorts | | `/tag/<name>` takes the front page's sorts as `?sort=`: Hot, Top (1 hour to all time), New, Live, Active, Scaled and Old, with the front page's sort buttons and, at narrow widths, its dropdown. A category filter is kept across sorts. Live is offered to a logged-in reader on the first page without a category filter, and polls `/tag/<name>/live_posts` (no SSE wake-up key). **Behaviour change:** with no `?sort=` the page uses the reader's default sort, as the front page does, so Hot for logged-out visitors (was: always newest first) |
| Organizer referral reward | `2026-12-17-organizer-referral-reward-design.md`, plans `2026-12-17-organizer-reward-p1.md` and `-p2.md` | Off until an admin chooses its tiers. Admin → Payments → Codes gains "Organizer reward" (`manage monetization`): the qualifying tiers (active subscriptions, never the complimentary one; a tier giving a role the manager could not attach is admins' alone), the number of paying referred members that will make the tier free (default 10), the signups a qualifying member's code takes (default 110, more than the site's cap per code) and their lifetime referrals (default the same; 0 for unlimited). A member holding a qualifying tier gets those caps, which only ever raise the site's; a member who stops qualifying falls back, keeping the signups made. Their referral page shows "Referred members paying: N of T", never who; the admin Referrals list shows each referrer's paying count to instance-wide holders. Paying means an active, paid-for btcpay, Stripe or PayPal subscription, refunds ending it at their cancelled end; gifts and complimentary membership do not count. Pixelfed's invite check still reports the site's cap. Phase 2, the free periods: 10 days before what a qualifying member holds in the tier runs out, the daily task (`app/payments/rewards.py`, before the reminders) gives them the next billing period of their tier free (provider `reward`, a year for a yearly tier) while at least T of the members they referred are paying, stopping a Stripe or PayPal renewal at its period end first; a banned member, or one below T, gets none, and is told once (`renewal_noticed_at`) that the period will not be followed. A member who holds the tier through a gift qualifies; one on complimentary membership, or who moved to a dearer tier, does not. Each grant and ending is told by a notification (subtypes `organizer_reward_granted`, `organizer_reward_ended`) and an email in the member's language, both emails editable in the mail templates. Reminders skip a prepaid period another follows in its group. The billing panel says "Free until DATE: a referral reward", with no cancel; the referral page says until when it is free; the admin Referrals list gains "Free until" (instance-wide holders) and /admin/users "free until DATE (referral reward)". The organizer settings warn when T referred members at the cheapest price a referral could be paying (a month at a time, one currency) cost no more than a qualifying tier. A renewal the reward stopped (`reward_stopped_at`) that the member turns back on in Stripe's billing portal is stopped again while a reward period follows, the member told why, and renews as before when none does; the expiry sweep also cancels such a renewal at its provider when it ends, and Stripe's cancel takes one already cancelled as done. A stop no reward period followed is told and reminded of like any period that does not renew. A refund that ends a period ends the reward periods following it, and the member is told. A banned member is not told about referrals and gets the ordinary reminders. **Upgrade:** add `customer.subscription.updated` to the Stripe webhook's events, or a renewal turned back on is not seen (the sweep's cancel is then the only stop). Migration `a3d7f2c9e1b4` (`member_subscription.renewal_noticed_at`, `reward_stopped_at`) |

| Modern UI, foundations (P0) | `2026-11-29-modern-ui-design.md`, plan `2026-11-30-modern-ui-p0.md` | Off by default: nothing changes until an admin turns it on. The Site page gains "Default interface" (Classic or Modern) and "Offer the modern interface to members"; a sister domain may leave either to the default domain. Where it is offered, Settings has an "Interface" choice and the classic account menu "Try the modern interface"; every modern page has "Switch to classic" (a `ui` cookie for the browser session, and the member's setting). Modern pages render `app/templates/ui/modern/<name>` where one exists, and otherwise the classic page inside modern chrome (a compatibility shell); classic theme overrides, theme code and a domain's additional CSS and JS never apply to them. Design tokens: a DTCG-format token set per domain, community, profile or user, validated for WCAG 2.2 AA contrast in light and dark (coloraide), compiled to CSS from checked numbers only, and served at `/tokens/<kind>/<id>.css` to those who may see the owner; `flask tokens set-domain` installs a domain's. A style guide at `/ui/styleguide`. Browser checks with Playwright and axe (`run_ui_tests.sh`). They found two classic defects, now fixed in both UIs: a post's comment link is named by the count it shows, and profile tab panels use `aria-labelledby` (was the invalid `aria-labelled-by`). Migrations `a3f7c1e9d2b4`, `b4e8d2f0a3c5`, `c5f9e3a1b7d2` |
| Modern UI, Community mode (P1) | `2026-11-29-modern-ui-design.md`, plan `2026-11-30-modern-ui-p1.md` | Still off by default. The home page, communities, posts and their comments, profiles, compose (create and edit a post, choose a community, reply), search, notifications, settings and the profile editor have modern templates; every other page stays in the compatibility shell. Each works without JavaScript: votes, bookmarks, toggles and menu actions are real forms (a modern form posts `back=1` and is sent back to the page; htmx and classic requests are answered as before). htmx fragments follow the page that asked: a modern page sends `X-PF-UI: modern`, a shell page gets the classic fragment. A domain setting, "Scores in the modern interface" (always, or after the member votes; authors and moderators always see them; the API is unchanged). Also on modern pages: quote cards, emoji reactions with a picker, flair and labels from the menu, translate, the AI check and markdown source, person hover cards, admins' posting and voting patterns (CSS, no Chart.js), Find a setting and text size buttons, and Insert image and the markdown editor on the compose form. The translate and AI check routes render through templates (classic markup unchanged). Fixes: an inline reply whose language id names no language was a 500; every page said `lang="None"` for a member with no interface language; the comment AI check put the detector's answer into HTML unescaped, and an answer of another shape was a 500; an emoji over 50 characters was a 500 (web and alpha API, now 400); `set_flair` with a field like `flair-abc` was a 500. Migration `d6a0f4b2c8e3` |
| Modern UI, Microblog mode (P2) | `2026-11-29-modern-ui-design.md`, plan `2026-11-30-modern-ui-p2.md` | Still off by default. `/timeline` (people you follow: their notes, their replies folded per conversation, and what they boosted, Group discussions included), `/timeline/local` and `/timeline/federated`, with a "You're caught up" divider and Show older posts; a quiet friends lane. A composer with a content warning, followers-only and this-server-only (`/timeline/post`, through the shared post path). Boost and unboost from the web (`/post/<id>/boost`, `/unboost`); a like is the upvote. A microblog post opens as a conversation in Microblog mode; profiles in Microblog mode lead with notes; the microblogs community and server views read as timelines. The mode pill remembers the last mode (a session cookie). Classic viewers of the new pages are sent to the closest classic page. Migration `e7b1c5d3a9f4` |
| Modern UI, Tube mode (P3) | `2026-11-29-modern-ui-design.md`, plan `2026-11-30-modern-ui-p3.md` | Still off by default. `/tube` with Trending, Recent, Subscriptions and This server: a grid of videos and podcast episodes with durations. A video or an episode in a video channel or a podcast (or from PeerTube or Castopod) opens on a watch page: the player (the upload and its renditions, caption tracks, no autoplay), chapters, a transcript from the captions, and times in the text and comments that start the player there; up next from the channels and shows you joined. Channels show a grid, shows a list of episodes with players. Captions (cleaned WebVTT) and chapters are edited at `/post/<id>/captions` by the author and moderators; the PeerTube API now lists captions and keeps chapters (it discarded them). Fix: on a page shorter than the window the modern header grew. Migration `f1a8c3e6b2d9` |
| Modern UI, profile customization (P4) | `2026-11-29-modern-ui-design.md`, plan `2026-12-01-modern-ui-p4.md` | Pin up to five of your public posts (the post's More menu; also through the Mastodon API), federated as your actor's `featured` collection; a remote person's pins are read when their profile refreshes. Profile fields keep their order, allow 255 and 1024 characters everywhere and a Markdown link, go out as `<a rel="me">` links, and a link that links back with `rel="me"` shows "Checked by this site" (checked on change and weekly). A featured shelf of headings, posts, communities, feeds and links; the layout (feed, grid, media wall, with a viewer override in Settings), the picture's shape, focal points and the banner's description. A profile change now sends an `Update` of the Person to followers' servers (nothing was sent before). Migration `a2c4e6b8d1f3` |
| Modern UI, community theming (P5) | `2026-11-29-modern-ui-design.md`, plan `2026-12-01-modern-ui-p5.md` | Token sets get drafts (types and bounds checked), publishing (WCAG AA contrast checked, failing pairs named), ten kept versions with restore, and moderation log entries for a community's. A plain-form editor for a community's, a profile's, a person's own and the domain's theme. A community's moderators set its header style, banner description and focal point, sidebar order, default sort, layout and mode (`/community/<id>/appearance`). Flair chips keep their own colours only when they are hex colours meeting 4.5:1, otherwise a palette slot. Shipped classic themes have token counterparts, used for remote communities when the new instance-wide setting allows. Migration `b3d5f7a9c2e4` |
| Modern UI, customizer support (P6) | `2026-11-29-modern-ui-design.md`, plan `2026-12-01-modern-ui-p6.md` | An instance-wide admin setting on the admin Themes page (`change instance settings` only; on Misc until moved) names a theme customizer (an https origin), beside the link to the domain's modern UI theme; 'Edit with a live preview' links go to it. OAuth scopes `tokens`, `tokens:read`, `tokens:write` (not covered by `read`/`write`) and a token set API at `/api/tokens/v1/` (owners, sets, drafts, the server's check, publish, rollback, remove, preview links). A signed 15-minute preview renders the owner's page with the draft, as nobody (cookies dropped), framed only by the customizer; a bridge script talks to it over postMessage, applies live patches compiled by the server, reports themable elements and runs axe-core (vendored, MPL-2.0). No migration |
| Modern UI, merged views' theme and post chooser (P7) | `2026-11-29-modern-ui-design.md`, plan `2026-12-01-modern-ui-p7.md` | A merged community page takes its representative's theme by default; an admin may pick another member's, or none, per domain, from the page's members disclosure. 'New post' on a merged page asks which community, listing those the reader may post in. Migration `c4e6a8b0d2f5` |
| The merged community page as one community (phase 1) | `2026-12-30-merged-community-page-design.md`, plan `2026-12-30-merged-community-page-p1.md` | For a reader without instance details, the sidebar of a page showing several same-named communities covers all of them, in both UIs: the local community's rules, then a "Rules on <host>" link for each other one; every community's moderators by host, a person in several listed once; and counts of distinct people, a cross-post counted once. `GET /community/<handle>/rules` shows one community's rules, another server's fetched from it when asked for, kept an hour (a failure five minutes), limited for signed-out readers, and replaced by the stored copy when that server cannot be reached or is not federated with. A post's page links its community's rules. **Behaviour change:** member counts on a merged page fall, since other servers' totals are no longer shown. No migration Figures leave out posts and comments a reader like this one is never shown, a community marked with what the domain does not show is no member, and a remote actor whose id is not an http(s) address is refused |
| Modern UI, the remaining items (P8) | `2026-11-29-modern-ui-design.md`, plan `2026-12-01-modern-ui-p8.md` | The modern community page follows a viewer's own sidebar arrangement. Customizer previews work on a private instance (each link renders once there). Remote people's profile links are checked by this site too. Token sets can use uploaded WOFF2 fonts and a banner picture (fonts re-saved by fontTools in a limited child process, pictures re-encoded to WebP; served publicly only once published). New dependency `fonttools[woff]`. Migration `d5f7b9c1e3a6` |
| Modern UI, chrome and wide windows | `2026-11-29-modern-ui-design.md` | A colour scheme button beside the mode pill steps through system, light and dark; the choice is the classic UI's `theme` key in localStorage, so it holds in both UIs, and is applied before paint (`js/modern_prefs.js`, a plain script, which the onion policy allows). The footer's links, the switch to classic and the source link move to a site menu (a `<details>`, working without JavaScript) beside the scheme button; the footer is gone. On wide screens the rail collapses to its icons (names kept as visually hidden text and tooltips, the unread count a dot), remembered per browser. In Community and Microblog modes the home feed, community pages and timelines widen with the window (container queries on the main area): a wider column and side, then up to three columns of cards. Both buttons are drawn hidden and shown by `js/modern_chrome.js`. No migration |
| Custom themes in the modern UI | `2026-12-05-custom-theme-tokens-design.md` | Every custom theme has a modern look: a token set of the new owner kind `theme`, seeded from its base theme's counterpart (or its source's look, uploads copied, when copied from a custom theme; or an archive's new `tokens.json`), edited by the theme's holders at `/admin/themes/<id>/look` or in the customizer, logged for admins, removed with the theme or its domain. Each token layer now falls back to its owner's theme choice: the domain's default theme, a local community's theme and the viewer's theme give their counterpart (shipped or custom) when the owner has no published set of its own, so one theme choice holds in both interfaces; a theme holder's preview shows in the modern UI too. The modern UI shows no classic theme picker: the settings and a community's Appearance page offer themes as radio cards with a colour swatch each, and the compatibility shell's community edit and create forms leave the theme out. The admin default theme field is labelled for both interfaces. Migrations `f3a7c1e9d5b2`, `a9d2e6f4c8b1` |
| The default domain, chosen by the admin | `2026-12-05-default-domain-design.md` | The domain whose settings every other domain's blank ones are, called the first domain, is the default domain, and the admin chooses it: Admin > Domains marks the default and the primary domain (the one the site federates as, which does not move) and offers "Make default" on the others to an admin with `manage domains` and `change instance settings`. A page says first which settings change where; the new default keeps what it shows, the old one keeps its values as its own, and every other domain's blank settings become the new default's. Refused for an onion domain, and where a federating domain would come to require login (MT7). The default domain cannot be deleted. `site_domain.is_default` is `is_primary`; code and text say primary for the federating domain and default for the inherited one. Migrations `e4b8c2d6a1f3`, `b2d6f8a4c1e7` |
| A microblogs community on each domain | `2026-12-09-per-domain-microblogs-design.md` | Each federating hosted domain has its own `microblogs` community (its own actor, keys and URLs); the onion uses the primary domain's. A member's microblog is filed in their home domain's, one from another server in the primary domain's as before. Every domain's microblogs page, its RSS, the timelines and Live list all of them as one pool; the Local tab leaves all of them out. Fixes `GET /api/alpha/community?name=microblogs` (400 "unknown community") and `/c/microblogs` on a sister domain. `microblogs` is reserved for users, communities and feeds on every domain. A domain's microblogs community does not keep the domain from being deleted or its federation setting from changing while nothing was posted in it. Migration `f7c3a9e5b1d4` |
| Modern UI, Join and the account menu | `2026-11-29-modern-ui-design.md` | Visitors get a Join button in the header; the site menu starts with Log in and Join, or "Signed in as" and Log out. A new per-domain Site setting, "Join link", sends Join to a page on this site (a CMS page such as `/subscribe`) or another http(s) address; blank is the instance chooser, as before. The site menu has class names of its own, apart from the post and comment action menus (it had reused theirs, and on a phone a post's menu ran off the screen). Each stylesheet modern.css imports is versioned by its own modification time (static files are cached immutable, and stale imported sheets stacked the colour scheme button's icons). Migration `c7e2a9f4b1d3` |
| Local feeds across domains | `2026-11-20-multitenant-domain-config-design.md` | A new per-domain Misc setting, "This server's feeds include every domain on the server", decides what a domain's Local ("This server") feeds list: off (the default), its own communities and people only; on, every hosted domain's. It applies to the web home page's Local and its Live, the Local RSS feed (whose ETag now names the domains it spans), the alpha and Lemmy APIs' Local post and comment lists, the Mastodon API's local public timeline, Microblog mode's This server, Tube mode's Local and the PeerTube API's `isLocal`. A sister domain's blank setting is the default domain's. Another local-only domain's content is never listed off that domain. Behaviour change: Microblog mode's This server, Tube mode's Local and the PeerTube API's `isLocal` listed every hosted domain's posts, the onion's included; now, like the other Local feeds, they list the domain's own unless the setting is on. The community and people directories' Local filters are unchanged (this domain's own). Migration `e8b4d2f6a1c9` |
| Modern UI, header taglines | `2026-11-29-modern-ui-design.md` | A new per-domain Site setting, "Header taglines", one per line: the modern header shows one at random after the site's name on each page, as a fortune program picks one, cut short with an ellipsis when it is long (its full text is the tooltip). It shows on windows 72rem (about 1150 px) wide and up; narrower ones have no room for it. Blank shows none; a sister domain's blank taglines are the default domain's. The search moves to the far end of the header, beside the mode pill, with or without a tagline. Migration `f2c6a8e1b4d7` |
| Modern UI, every page | `2026-11-29-modern-ui-design.md` | Pages that were always classic because their module called Flask's `render_template` now follow the visitor's interface (the modern shell where it is on): CMS pages at their own addresses and the not found page (the 404 handler), the 401 and 413 pages, the admin role pages and the OAuth sign-up pages. Before the request is set up, or if the modern render fails (logged), the error handlers answer with the classic page. The 429 page and the 500 page stay as they were: standalone, and off the database. No migration |
| Modern UI, Translate on the card | `2026-11-29-modern-ui-design.md` | Fix: in Microblog mode Translate did nothing. A note's More menu sent the translation to a Community card's title (`#post_title_<id>`) or a post page's body id, neither of which a note has. Now a note or a comment in a language other than the viewer's (or in a community that always translates) shows Translate on the card itself, under its text; the translation replaces the text and the button, in that card alone. It follows the menu's rule (`app.ui.translatable`), needs scripts (hidden by `@media (scripting: none)`), and a note's translation leaves the page heading alone (`?card=note`). A note's More menu no longer offers its broken Translate; a Community card's and a post page's menus are unchanged. No migration |
| Modern UI, the composer's connected accounts | `2026-11-29-modern-ui-design.md` | Fix: a note written in the modern composer (Microblog mode's timeline and Write a post) went to none of the author's connected accounts, Bluesky included: the composer sent no `crosspost_to`, which a web form reads as none ticked. It now offers them under "Also post to", ticked as the full compose form ticks them (a microblog post always to Bluesky, ATProto spec A5), and sends those ticked; only the author's own count. Also: modern checkboxes and radio buttons are 24 px (WCAG 2.5.8; they were 20). No migration |
| Messaging | `2026-11-24-admin-messaging-design.md` | `/admin/messaging` replaces the Newsletter page. It lists every email the site sends, when each is sent and to whom. Holders of the new `edit email templates` permission can reword the welcome, verification, password reset, subscription expiring, unread notifications and community invite emails, with placeholders such as `{name}` and `{renew_url}`, then preview them, send a test, or reset to the default. Holders of `send newsletter` write messages to all members, to members matching domain, role and subscription filters, or to accounts picked by name, and send them at once or at a set time. A message honours the newsletter opt-out unless it is marked a service notice. |
| In-app account security (R1) | `2026-11-30-peertube-pixelfed-completion-design.md` §11.5 | Any app may change the password, turn two-factor login on or off, or delete the account, by a request that carries the current password and, on a two-factor account, a current code (`app.shared.account.reauthenticate`): PeerTube, Pixelfed (change-password, `remove/permanent`, now served) and Lemmy alike. Lemmy's `totp/generate` and `totp/update` carry no password and are refused. |
| Removing two-factor on the web asks the password and a code (R2) | §11.7 O14 | The Security page's removal is a form asking both. |
| Remove a follower (R3) | §12.1 | Mastodon's `remove_from_followers`, and a Remove on the profile's followers tab for its owner; a remote follower's server gets a Reject of its Follow. |
| Mute a thread (R4) | §12.2 | A per-person mute of a post's thread: no reply in it, nor a mention in one, notifies. Mastodon's statuses mute, Lemmy v4's post notifications `mute`, a web toggle beside the replies bell. New table `thread_mute`. |
| Pixelfed in-app sign-up (R5) | §12.3 | A six-digit code mailed by PieFed, then an account made under the web form's rules; a token only to an account that may sign in. |
| Notification settings for PeerTube's app (R6) | §12.4 | PeerTube's per-event settings report what PieFed does; the email bits set the unread digest. |
| Followed and featured hashtags, featured accounts (R7) | §12.5 | Mastodon's followed tags (their posts join the Mastodon home timeline), featured tags and endorsements, kept on this server. New tables `followed_tag`, `featured_tag`, `endorsement`. |
| Outage resend (`flask resend-outage`) | — | Outage recovery: lists, then with `--apply` queues again, the posts, comments, federated votes and follows local members made in a window (`--since`, `--until`), optionally only those meant for peers on one software (`--software lemmy`), each through the task that first sent it. Nothing retries a refused delivery, so this is how a window of refused activity reaches peers. `app/outage_resend.py`. |
| Outbound delivery alert (`flask check-deliveries`, `check_deliveries.sh` every 15 minutes) | `2026-12-10-outbound-delivery-alert-design.md` | Every outbound POST, on the Celery path and the `piefed_notifs` path, is counted per hour, host and status. The check tells the admins (a notification, and a mail to `ERRORS_TO`) when one kind of software refuses at least half of 20 or more answers over 6 hours, or a host that accepted in the week before refuses everything; once per episode, with a recovery note. `--report` prints the counts. Also fixes `piefed_notifs`, whose `except httpx.TimeoutError` (no such name) turned every failed POST into an AttributeError. `app/delivery_health.py`. |
| Federation interop contracts, phase 1 (Lemmy) | `2026-12-11-federation-interop-contracts-design.md` | Lemmy 0.19.22's serde types, read from its source by `interop/rust_models.py` into `tests/fixtures/ap_contracts/lemmy.json`, and a checker (`tests/ap_peer_contract.py`) proved against Lemmy's own test verdicts. Every ActivityPub document we serve is checked as the type Lemmy reads it into, with secure mode off and on, signed and unsigned; a guard places every ActivityPub GET route. The same on a sister federating domain, with feeds, WebFinger and the NodeInfo Lemmy follows (2.0; 2.1's array-valued `metadata.capabilities` is one Lemmy could not read, pinned as found). Every activity we send, driven through the real senders and captured where both transports sign, is read the way Lemmy's shared inbox reads it (both stages). Found: pinning a post in a local community sent an `Add`/`Remove` with `"target": null` (no creation path stores `ap_featured_url`; the API's no `ap_moderators_url`), which every peer refuses; the target is now the collection id the Group publishes (`community_target`). Lemmy's own sample activities go through our inbox, each with the outcome and effect it must have. Found: a repeated Like or Dislike took the vote away (`Post.vote` toggles); only an Undo does now, and a repeat logs `Vote already cast`. An Accept matching no follow request was dropped unlogged; it is logged as ignored. A remote moderator's edit of a remote community, Announced by it, was refused by the S4 content check; it is taken now, as the community's own server serves the Group. Mbin's 111 snapshots of what it sends go through our inbox too. Found: a report with a null reason (Mbin's, when none is given) crashed the task; a moderator change in a community made through the API was 'Unknown target'; an Announced Delete of something not held here went unlogged. All fixed. Mastodon's and PeerTube's activities, recorded in the interop harness, go through our inbox the same way. Found: Mastodon's report (its Flag names a list) and its unblock (an Undo of a Block with no target) crashed the task; a Mastodon status mentioning someone on another server became a link post to their profile; a boost of a post held here went unlogged; PeerTube's Undo of a Like, sent after the Dislike that replaces it, took the dislike away (from PeerTube an Undo now takes back only a vote that way; Lemmy names every undone vote a Like, so elsewhere it takes back the vote). All fixed. Mbin 1.11.2's inbox rules, read by hand from its handlers into `tests/fixtures/ap_contracts/mbin.json` (`interop/mbin_rules.py`, each rule with its source line) and proved against Mbin's own 111 snapshots, check what we serve and send it: all readable; what Mbin has no use for (an Undo of a Delete, a deleted private message, a community's Accept or Reject, an undone boost) is pinned. Found: `/actor` lacked `published`, which Lemmy's `Instance` requires; both instance actors now carry the site's creation date, and leave out a date a never-saved site lacks instead of answering 500. Mastodon 4.5.19's and PeerTube 8.3.1's inbox rules, read by hand the same way (`interop/mastodon_rules.py`, `interop/peertube_rules.py`, `tests/mastodon_inbox.py`, `tests/peertube_inbox.py`) and proved against what each sent in the harness, check what we serve and send them. Found: a report carried its reason only in `summary` (PeerTube refuses a Flag without `content`; Mastodon reads the comment there, and files a report only against an account the Flag names); a comment in a local community reached Mastodon as an Announce of its Create, which is not served, so it never arrived; a removal in a local community reached Mastodon as an Announce of the Delete, which it drops. Every Flag now carries `content`, and Mastodon's names the author first; microblog servers get a comment's id announced, its edit as the author's Update, and a removal as the author's own Delete. What they have no use for (Mastodon: dislikes, restores, the community's Announces of votes and moderation; PeerTube: our ordinary communities, comment edits, restores, private messages, votes on comments, a person's boost) is pinned. What our communities relay of other servers' members (Lemmy's samples, Mastodon's recording and Mbin's snapshots, sent to a community of ours) is checked against each follower's rules. Found: a remote moderator's lock, pin, moderator change or ban in one of our communities was applied but relayed to no follower; it is relayed now, as a local moderator's is announced. `interop/contract_versions.py` says which peer contracts are older than the peer's newest release; the Mastodon and PeerTube contracts were brought from 4.5.19 and 8.3.1 to 5.0.1 and 9.0.0 (an HTTP signature now verifies on Mastodon only by a key id the actor publishes, checked for every delivery; PeerTube now takes a fetched document only of an ActivityPub type, checked for what we serve): nothing we send or serve is refused by either. A monthly CI job runs the version check; the interop harness runs Mastodon 5.0.1 and PeerTube 9.0.0, recorded again on them. The scheduled refresh of a remote user, community or feed asks again signed when the peer answers 401 (Mastodon 5 serves actors only to signed fetches by default); before, such profiles were never refreshed. |
| Custom emoji from Mastodon and other microblog servers | `2026-12-10-mastodon-custom-emoji-design.md` | The `Emoji` tags on incoming posts, comments, edits, private messages, reactions and actors (Mastodon, Misskey, Akkoma, Pleroma, GoToSocial, PieFed) are learned under the sender's instance (`app/activitypub/custom_emoji.py`: https icons only, at most 64 an object, honouring the ban list, the allowlist and the emoji filter); before, only Lemmy and PieFed peers' site documents taught us any. Remote content is drawn with its own instance's emoji only, never another server's that shares a shortcode; local content as before. The image is `img.custom-emoji` with the shortcode as its alt and title text, its URL escaped, 1.5em high (it was an unlabelled 30×30). A remote person's emoji show in their name (author lines, profile heading; Jinja filter `name_emoji`) and bio, and a custom reaction shows the reactor's server's image. The Mastodon API fills `emojis` on statuses and accounts and gives the shortcode back in `content` and `note`. Our own Emoji tags name each token once (ours first) and allow shortcodes up to 48 characters (was 20). Content stored before keeps its HTML until edited or fetched again. No migration |
| Favourite emoji and emoji search | `2026-12-10-favourite-emoji-design.md` | A member keeps up to 20 favourite custom emoji, from any the site knows, in their own order (settings page **Favourite emoji**, `/user/settings/emoji`, in both settings navs; table `user_favourite_emoji`, migration `51a3708a9c99`). The reaction picker shows them first, then the standard Unicode set, with a search box over every custom emoji (`GET /emoji/search`, signed-in members, 120 a minute): every term must appear in the shortcode, aliases or category; the whole shortcode, then its start, then a word's start rank first, then ours, trusted instances' and others'. The picker's old "custom" tab of every emoji is gone. A local reaction with another server's emoji now shows that emoji's image (the reactor's instance's, then ours, then any server's the emoji filter allows; for members of hosted domains only, so a remote reactor never gets a third server's image), not its shortcode. The settings page works without scripts |
| Fix: a post's reaction picker answered 404 wherever anything is hidden | `2026-12-10-favourite-emoji-design.md` | `/post/<id>/emoji_list` named its id `comment_id`, so the hidden-routes gate (`app/hidden_routes.py`) looked the post up as a reply and answered 404 on every storefront that hides anything (a site with a local-only domain), since the gate came in (2026-10-26). The picker then showed only what its page carried (the popular set in the modern UI; nothing in classic): no favourites and, before them, no custom emoji. The post and comment URLs are now their own views (`post.post_emoji_list(post_id)`, `post.comment_emoji_list(comment_id)`), so each id is checked against its own table |
| Fix: a remote member's custom reaction in a community on another server showed as text | `2026-12-10-mastodon-custom-emoji-design.md` | A community passes its members' votes on in Announces, and a relayed reaction taught no emoji (the relay could plant its own image), so a remote reactor's custom emoji was drawn as its shortcode unless their server had sent us that emoji some other way. When the reactor's instance has no image for the emoji, the reaction is now fetched by its id from the reactor's own server (only an https id on the same host and port as their actor id is fetched) and learned from that copy, if it is the same reaction: same id, a `Like` or `EmojiReact` by the reactor, with that emoji (`learn_relayed_reaction_emoji`). A known emoji is not fetched again; a failed fetch leaves the text and backs off that relay and the reactor's instance as a pair (another relay is unaffected) as outbound delivery retries do (1 minute doubling, at most 15360 s; a match clears it) |
| Fix: the modern reaction picker's favourites replaced the picker | `2026-12-10-favourite-emoji-design.md` | In the modern UI the element that loads the member's favourites when the picker opens had no `hx-target`, so htmx used its form's (the whole reactions block) and the favourites replaced the block: a column of favourites, no search box, no popular set, no reactions. It now targets itself (`hx-target="this"`). A test fails on a modern post page where any `hx-get` would inherit an ancestor's target |
| Modern UI, finding and following hashtags and servers | `2026-12-12-tag-and-server-discovery-design.md` | Microblog mode's side column adds **Hashtags you follow** (the newest 5, or how to follow one), **Trending hashtags** (the week's 5 the most people used, microblog posts counted, less those followed, each with Follow) and **Servers to explore** (servers of people the member follows first, by how many, then the week's most active by distinct authors; none local, banned, blocked, joined or without a server view; each with Follow, which joins its server view: in this card and its list the server view's Join and Leave read Follow and Unfollow, swap included, owner 2026-12-13), each with See more. `/timeline/servers` lists them all, 100 a page. Visitors see the trends and servers without buttons. Following's timeline shows the microblog posts carrying a followed hashtag, saying which, when "Show posts with the hashtags I follow in my home feed and Following timeline" is on (one setting for both feeds). The modern tag page is its own, with Follow and Feature up front, the sorts, Live, microblog notes as notes (the classic page and RSS still leave notes out), RSS and the ban in the side column. Modern `/tags` puts the member's followed hashtags and the week's 20 trending ones above a search and the full list. The rail has **Hashtags** for everyone and the member's 5 newest followed under it. The follow and feature buttons answer htmx with the new button and go back to the page they were on otherwise (a safe referrer only). `app/reads/discovery.py`. No migration |
| Search box for the content languages | — | Settings' Content language list, well over a hundred checkboxes, becomes a search box in both interfaces (`checklist_search.js`, any `MultiCheckboxField` marked `data-checklist-search`): the chosen languages are chips that untick them, typing shows only the matching languages (case and accents ignored), Enter ticks the first match, Down moves to it, Escape empties the box, and "Show all languages" opens the whole list. The checkboxes stay the form's own, so what is saved is unchanged; without scripts, or with no languages, the plain list is shown. The modern page also gains the classic page's hint for the field. |
| Modern UI, settings across the whole window | — | The modern settings page is no longer held to the 40rem reading column: it takes the full width, and its five sections flow into as many columns as fit (26rem each, each section kept whole, read and tabbed down the first column, then the next). One column on a phone, as before. On a wide window Save settings no longer stretches across the page. |
| Modern UI, every settings page ported, at one width | — | The settings tabs were three widths: Settings took the window, Profile the 40rem reading column, and the rest were classic pages in the compatibility shell. All of them, and the pages under them (block by name, keyword filters, two-factor setup and removal), are now modern pages in one frame across the whole window (`ui/modern/user/_settings_page.html`), their sections in columns. Every action classic has is there as a plain form, so they work without scripts and what cannot be undone asks first in the page; only adding a passkey needs one (`passkey_add.js`), which reports a failure in the page instead of an alert. Lists of blocks follow one another instead of sitting behind tabs. The classic pages are unchanged. |
| Modern UI, the pages for finding things | — | Communities, topics, feeds, servers, linked sites and hashtags, and the pages under them, are modern pages instead of classic ones in the compatibility shell. They are plain links and forms, so filtering, sorting, joining and blocking work without scripts. A topic's or feed's notifications button sends a browser without scripts back to the page. The tag cloud is a list of links sized by their posts, where classic draws one in 3D with a script; Tile and Wide tile keep working from their addresses but, as on a community's page, have no buttons. |
| Modern UI, a member's own pages | — | Bookmarks, voting history, a member's feeds, reports and bans of a member, chat, and shared block lists are modern pages. Chat opens at the newest message and picks up new ones by itself (`chat_live.js`); leaving a conversation and subscribing to a block list ask first. The way out to a member's own server is a link, where classic moves on by itself after five seconds. |
| Modern UI, getting in and one-off pages | — | Signing in and up, password and email pages, the server chooser, the content warning, About, privacy, admin-written pages, the moderation log, sharing, keyboard shortcuts and most error pages are modern. The sign-in forms work without scripts; signing in with a passkey asks for the user name in the page instead of a pop-up. The privacy text is one file both interfaces include (`_privacy_policy.html`). The server error page stays outside the modern UI on purpose: it must work when anything else fails. |
| Modern UI, running a community and a post's own pages | — | Community settings, moderation, wiki, flair, RSS feeds, invitations and finding a community by address are modern pages, and so are reporting, moving, cross-posting, embedding and the votes of a post. What cannot be undone asks first in the page. Also fixed on modern pages: new posts arriving live are modern cards, the post menu has Mute thread again, and a new link post says when the link was already shared and fills in its title. |
| Modern UI, the admin area | — | Every admin page is modern: the menu and the domain picker are the classic ones' (`app/admin/navigation.py`, `app/admin/picker.py`), tables scroll in their own box, and filters are plain forms with a button. Reports are cards, one shape for all five kinds. Deleting, banning and the like ask first in the page. With this no page is left in the compatibility shell, which stays for plugins' pages. The classic pages are unchanged. |
| Fix: the audio captcha could take minutes, and the registration page waited for it | — | Its background noise took a system call per sound sample, each handing the interpreter to another thread: 0.15 s alone, 290 s beside three busy threads. It is now one read of random bytes (`captcha_noise`, `app/utils.py`): the same noise, 4 s in the same test |
| Modern UI, actions classic had and it lacked | — | Found by comparing every page pair. Removing a follower and featuring a followed person (with the Featured box) on the profile; choosing a question's answer, in the comment's menu, for those who may; Hide from the whole site in the post's menu; the Bluesky account offer and the author's crossposts with Retry on a post's page; turning a community's theme off and on; the upcoming events' iCal feed; and the Live feed box a member can add in Settings, Sidebar |
| Fix: a post's More actions menu opened half off the window | — | The panel lines up with the button's end edge and is at least 20rem wide, so where the button sits near a card's start (a note's footer, the home feed, a narrow window) it ran off the window's left edge. `menu_fit.js` moves an open panel sideways just enough to keep it 8px inside the window: on the next frame after it opens, again once its actions have loaded (htmx's afterSettle), and on resize. Also fixed: the settings change above narrowed Save profile on the edit-profile page too; the narrower button is now the settings page's alone. |
| Fix: some wide tables could not be scrolled by keyboard | — | A table wider than its place is made a tab stop, measured when the page starts. A web font that arrived after that could widen a table past its place, and the keyboard could not reach it. Tables are now measured again when a font arrives (`prose.js`). |
| Refunds end a plan at once; a cancelled yearly plan is owed the rest of its year | — | A whole refund at the provider (Stripe, PayPal, an invalid BTCPay invoice) now ends the subscription at once, and the provider is told to stop charging even where it was set to stop at a period end; it ran to the end of its subscription month before (B6), which left a member refunded for a renewal the month just begun. A partial refund still changes nothing. Cancelling a yearly plan still runs it to the end of the current subscription month (B6), and the unused rest of the year is worked out pro rata (`app/payments/refunds.py`: what was last paid for it, a first payment's discount included, or the offer's price) and told to the admins and the holders of `manage monetization` instance-wide or on the member's domain, by a notification (subtype `yearly_refund_due`) linking to the member in /admin/users; the member is told the amount when they cancel. The refund itself is made by hand at the provider. |
| Moving between tiers | `2026-11-15-paid-membership-design.md` D5 | A member who moved to a higher tier had the days left on the lower one free on it. Now a higher tier starts and is charged at once: unused paid time on the lower one comes off its first payment, free time ends, and what the payment can't take off is refunded by hand, with a notification as for a cancelled year (PayPal: all of it). A lower tier is first charged when the higher one's time runs out; until then both are held. The same tier carries over as before. The page before paying says which. Migration `e3a9c5d1f7b2` (`tier_credit`). **PayPal webhooks need the event `BILLING.SUBSCRIPTION.ACTIVATED`.** |
| Fix: a checkout opened before cancelling gave the new plan free | — | A plan bought while time is held is first charged when that time runs out. The date was set when the checkout was opened, so a member could open one, cancel the yearly plan for its refund, and then finish the checkout: the new plan ran free for the time refunded. The date is now checked again when the plan starts (`waits_too_long`). One that waits for time no longer held grants nothing, is kept as a mismatch for the admin to see, and is cancelled at the provider. |
| Fix: refunding a second period ended the first as well | — | A period bought while time is held takes over what it follows, which ended there and then. Refunding it left nothing, though the earlier time was paid for or given on its own. What a subscription takes over now names it (`member_subscription.replaced_by_id`, migration `b7e1c4f9a2d6`), and a whole refund gives that back for the time it still has: an earlier prepaid period, a gift, or a card plan, which runs out at the end of what was paid. A plan that waits for time still paid for is no longer ended by an older period's refund. Periods replaced before the migration name nothing, and are not given back; nor is an organizer reward whose own period was refunded. |
| Fix: cancelling a plan before its first charge lost time already paid for | — | A card plan bought while time is held is first charged when that runs out, and takes that time over. Cancelled before then, it ended with its month, and the rest of the time went with it. It now ends at once and gives back what it had taken over, which runs to its own end; the member is told until when. The same where it ends at the provider. |
| Fix: cancelling with time bought ahead refunded at most one year | — | A bitcoin period bought while another runs follows it. Cancelled, the membership ends with its month, and only what was left of a last year was worked out as owed. Every year paid for is now counted, each by its own payment, with a card year that a bitcoin one took over, and so is every bitcoin month bought ahead: one notification ("Plan cancelled: refund …") and one message to the member for each currency. What is owed for a period is no longer held, so neither a refund of the later one nor a move to a higher tier counts it again. |
| Fix: a card year followed by a bitcoin one was left out of a move up | — | The bitcoin period took the card plan over, and a move to a higher tier then took only the bitcoin time off its price. The card plan's unused time counts as well. |
| A gift code for a higher tier lasts as long as the gift | `2026-11-15-paid-membership-design.md` D3 | Used while a lower tier was held, it gave the higher tier until the lower one's time ran out and then the gift's length. It now starts at once and ends after its own length, and the lower tier runs on beside it; the member is told what they go back to. On the same or a higher tier it still follows what is held. |
| Ending a plan refunded where the provider does not say | — | Admin > Users > Edit gains Paid plans (`manage monetization`): each active btcpay, Stripe or PayPal subscription of a local account, with "End this plan now" behind a required "Its payment was refunded in full" box. For a refund the app does not see, such as a bitcoin refund made outside its invoice, it does what a reported whole refund does: the plan's settled payment is marked refunded, the organizer reward periods following it end and the member is told, the plan ends at once, and a provider that renews it is told to stop charging. The row is locked, so a second request finds it ended. Gifts, rewards and complimentary membership are not listed (`/admin/payments/subscriptions/<id>/end`). |
| Deleting an account deletes its referral records | — | `User.delete_dependencies` (every account deletion: a member's own, an admin's purge) now deletes the record that the account joined with a referral code, clears its name from the records of those it referred, and clears its own code, although the account's row stays. The referrer's lifetime referral count falls by one, so it gets that slot back; the organizer reward already ignored deleted accounts. |
---

## 6. Internal and developer changes

**Soft-deleted replies are cleaned up once.** `delete_old_soft_deleted_content` took every soft-deleted reply older than 7 days each night. One that stays because it has replies was taken again every night and ran `delete_dependencies` again (with an image, the file-retention lookups too), and its cleanup was committed only if a later reply happened to be deleted. Now the select takes a kept reply only while it still has an image, a report, a reminder or a mod-log link (`KEPT_REPLY_WORK`), its cleanup is committed, and it lets go of its image's File (the row goes unless another post or reply uses it). Rounds repeat while one removed replies, so a deleted thread goes in one night instead of a level a night.

**Discovery: unresolvable entries rested, and per-part timings.** `sync_discovery` fetched every directory entry that does not resolve to a community again each night, twice (the canonical-id pre-check, then `find_actor_or_create`), because a failed add does not count against the per-run caps. Now the failure is stamped on the entry (`discovery_entry.unresolved_at`, migration `e4c8a1f7b3d2`) and the entry is skipped until `UNRESOLVED_RETRY_DAYS` (7) have passed; one that then resolves loses the stamp. An entry whose pre-check fetch fails is stamped there and then: `find_actor_or_create` would GET the same URL the same way (unsigned, signed on a 401, no redirects), so the second fetch only doubled the time a dead entry cost. After its rest an entry is tried only on its own night (`UNRESOLVED_RETRY_SLOTS`: entry id mod 7 = day number mod 7), so the entries found dead on one night come due over the following week rather than together; each rests 7 to 13 days. The nightly run also logs how long each part took (`discovery: refresh <source> took N.Ns`, and for `sync_discovery` the channels, their polls, people and their polls), as daily-maintenance logs its steps.

**Instance chooser asked in parallel.** `refresh_instance_chooser` asked each listed instance for its `/api/alpha/site/instance_chooser` in turn, so every slow or dead peer added its 10 s timeout and 20 s retry to the daily job (7 minutes on one production database). Now `INSTANCE_CHOOSER_FETCHES` (default 4) are asked at once in a thread pool, each request in a copy of the task's context (app, acting domain); the answers are written in the shuffled order on the task's own session, which the pool never touches. A domain listed twice is asked once, and a run that fails cancels the requests still queued. The row writing moved, unchanged, into `refresh_chooser_rows`.

**Hashtag counts in one pass.** `update_hashtag_counts` set every tag's `post_count` from a correlated count per tag; `post_tag`'s key is `(post_id, tag_id)`, so each count scanned the whole table, and the step grew with tags × tagged posts (42 of the daily job's 52 minutes on one production database). It is now one grouped count joined back to `tag`, and only a tag whose count changed is written (`IS DISTINCT FROM`, so a NULL count is set). On 60,000 post_tag rows and 2,000 tags: 4.9 s before, 0.02 s after.

**Only posts anyone may read are archived.** An archive (`ARCHIVE_POSTS`) is a public file named `post_<id>.json.gz`. Replies that are not public were already left out of it, but a followers-only post's own text was written to it. Such a post now stays in the database, as a local-only one does. An archive written before this is not taken back.

**An incoming event's link is held to the domain ban.** The ban was checked on the first attachment with a url, but an event is stored with its first `Link`, so a peer that attached a harmless file first got a banned link through. The link is now chosen once, before the check, and the post is counted under the link's domain; a banned domain in either place refuses the event.

**What another server says of its own post.** `stickied` pinned an incoming post whoever sent it; it now counts only from a moderator of the community or an account on the community's own server (a community's pins still arrive by its featured collection and by Add). The name of an `Audio` attachment replaced the title after the blocked phrases were looked for; it is now held to them and cut to 255 characters. An edit that changes a post's link is held to `block_pages_dev`, as a new post is.

**Edits from other servers are held to what a new post is.** An edit of a post or a reply that holds a blocked phrase
is ignored whole: it is logged as refused, the post stays as it was, and it is not relayed to the community's followers.
An edit whose link is on a refused domain keeps the link the post had, also when the link is in the text's heading; until
now that one was stored before the check. An admin's "fix up from remote" puts the link and image back when the remote
copy is refused.

**Soft-deleted posts are deleted a batch to a commit.** `delete_old_soft_deleted_content` loaded, deleted and committed each post on its own, and queued one CDN purge per post. Now 100 posts go to a commit (`POST_BATCH`) and the CDN is asked once a batch (D1350). Each post has its own savepoint, because its files leave the disk before the commit: one that fails rolls back alone and is logged, the rest of its batch is kept, the replies still run, and the step then fails naming it. A post whose image another post uses is left out by the select, instead of being loaded every night only to be skipped.

**Daily maintenance step timings.** `flask daily-maintenance` logs each step's start and how long it took (`daily-maintenance: <step> started`, `... took <s>s`, at INFO), and its numbered checkpoints are flushed as they are printed. Before, the checkpoints sat in the pipe's buffer until the command ended, so a long run showed nothing of where it was, and a run that was stopped left no record of its steps.

**The shared objects moved to `app/extensions.py`.** `db`, `cache`, `celery`, `limiter`, `login`, the redis clients and the others are made there, and app/'s own modules import them from there. `app` imports every blueprint, so taking `db` from it put 415 of 516 modules in one import cycle; the largest was then 122, or 14 counting only the imports that run at load (was 162). `from app import db` still works, for plugins and merged code, and so does replacing `app.redis_client`, `app.httpx_client` or `app.get_ip_address`, which is passed on to `app/extensions.py`. `tests/test_import_cycles.py` holds the cycles to these sizes and refuses a new import of `app` itself inside app/; `python -m tests.import_graph` shows what is left.

**`task_selector` finds tasks by name.** It imported every task module when called, and each of those imports nearly everything, so whatever queued a task was in one import cycle with them all. It now looks a task up in Celery's registry through `TASKS` (key → module and function; a new task needs a line there), and `app/__init__.py` imports the task modules so that every process has them registered. The names the tasks are queued under did not change. The largest import cycle went from 122 modules to 101.

**The models no longer import what imports them.** `app/models.py` read `app.utils`, `app.activitypub.util`, `app.community.util`, `app.shared.blocklist` and the maintenance tasks from inside its functions, and each of them imports the models, so most of the app was one cycle. Nothing below the models does now, and the largest import cycle went from 101 modules to 19. What moved:

- `Post.new` and `PostReply.new` are the functions `new_post` and `new_reply` in `app/shared/new_content.py`, with the same arguments and bodies. **When merging upstream, port its changes to either method there**: git reports them as a conflict in, or silently re-adds the methods to, `app/models.py`. `tests/test_new_content.py` fails if a model has a `new` again.
- Helpers that read no model (`html_to_text`, `has_unsafe_url_scheme`, `recently_upvoted_posts`, `humanize_number` and others) are in `app/model_helpers.py`; those that do (`blocked_users`, `blocked_instances`, `blocklist_membership`, `rss_token_user`, `get_community_theme_allowed`, `remove_blocklist_locally`) are at the foot of `app/models.py`; the active-user counts are in `app/local_only.py`. Each can still be imported from the module it was in.
- `archive_post` is in `app/shared/archive.py`, `delete_from_s3` in `app/shared/tasks/s3.py` and the ATProto `backfill_task` in `app/atproto/ingest.py`. Both tasks keep the names they were queued under, so nothing queued before an update is lost.

**An address is ours only by its host.** `find_actor_by_url`, which every inbound activity's actor goes through, took an address as one of this site's own when this site's name followed by `/u/`, `/c/`, `/f/` or `/b/` appeared anywhere in it. An address on another server that only mentioned ours, in its path or query, was looked up among our own accounts, and a user address then matched any local member whose alternate name was its last segment: another server could name one of our members as its actor. A remote community, feed or user whose address mentioned ours could not be found at all. Now an address is looked up here only when its host is a domain this site hosts, and by how its path begins.

**A community's server can no longer name moderators or video authors on other servers.** When a remote community is first found, its moderators are read from its moderators collection, and only the community's own server may serve that collection, but each entry in it was taken as it came: the collection could make a user on any server a moderator here. A PeerTube channel's videos are credited to its moderator, and that was the last one listed, wherever they were. Now each entry must be on the community's own server, and so must the account it resolves to, which must be a remote user: the lookup finds a local address anywhere in an entry, so one on the community's server could still name one of our own users, and it can answer with a community or feed. A video is credited to the moderator only when it is on that same server, and the moderator is the last one listed that this instance found. Any other video needs an author its own server vouches for, as any other post does.

**A community's own server can no longer speak for others when its posts are copied here.** When a remote community is first found, or polled, its outbox, the comments under each post and its featured collection are read from the community's server, and none of that passed the checks the inbox applies. A post or comment is now taken only when its author is on the server of its id, and one listed by a server other than its own is read again from its id, keeping the copy that server answers with; when it does not answer with that id, the post or comment is skipped. A comment by one of our own members is skipped, as such a post already was, since it is a row here already. A featured collection pins only posts in its own community, in the backfill and in the community refresh. Before, the community's server could store comments here under our members' names, posts under any other server's users' names, and pin posts in any community here.

**Shared code no longer imports route modules.** `app/shared/feed.py`, `app/reads/posts.py`, `app/shared/auth.py`, `app/shared/community.py` and `app/shared/post.py` each imported a route or view module, or `app/community/util.py`, for one or two functions, which put them in import cycles with the routes that import them. Those functions now live where both sides can reach them, unchanged:

- `do_subscribe` is in `app/community/subscribe.py`; the task keeps the name it was queued under.
- `get_all_child_feed_ids` is in `app/shared/feed.py`, `is_trusted_request` in `app/trusted_request.py`, `get_comm_flair_list` in `app/shared/community_flair.py`.
- `tags_from_string_old`, `end_poll_date`, `flair_from_form` and `flairs_from_string` are in `app/shared/post_fields.py`.

The cycle of ten modules around the community, feed and timeline routes is gone, and modules in an import cycle go from 110 to 97 (101 to 91 counting only the imports that run at load). Most of what is left is each blueprint's package importing its route modules, which import `bp` back. **When merging upstream, port its changes to any of these functions to the new module.**

**Federation helpers that ask no other server sit below the rest.** `app/activitypub/util.py` was imported by 14 of the 19 modules in the largest import cycle, and imported 9 of them, mostly for small helpers that need nothing in the cycle. Those helpers now live in lower modules. The federation cycle went from 19 modules to 8, plus a pair, `app/community/util.py` and `app/shared/post.py`; the largest is now the 14 admin modules. What moved, unchanged:

- `host_of`, `extract_domain_and_actor`, `normalise_actor_string`, `post_count_collections`, `find_hashtag_or_create`, `record_boost` and `remove_boost` are in `app/activitypub/objects.py`, which fetches nothing.
- `remote_object_to_json` and `fetch_object_capped` are in `app/activitypub/fetch.py`.
- `find_actor_by_url`, `validate_remote_actor` and the lookups of stored local actors they use are in `app/activitypub/actor_lookup.py`. `find_actor_or_create` stays in `app/activitypub/util.py`.
- `make_image_sizes` and its task are in `app/shared/post_images.py`; `notify_about_post`, `notify_about_post_reply` and their task are in `app/shared/post_notices.py`.
- `retrieve_mods_and_backfill` and the outbox walk are in `app/community/backfill.py`.
- `process_banned_message` is in `app/activitypub/signature.py`, its only caller. It now looks the named account up among the stored ones and does not schedule a refresh of it: it never created one, and a refresh is a fetch from the server that refused our delivery.

The three tasks keep the names they were queued under, so nothing queued before an update is lost, and the backfill still goes to the background queue. **When merging upstream, port its changes to any of these functions to the new module.** `tests/test_import_cycles.py` now holds the largest cycle to 14 modules and all of them to 110 (101 counting only the imports that run at load).

**Import cycles.** The circular import between `community.routes` and
`activitypub.routes` was broken (`5ab17738`), then six further cycles
(`a3f0ee6c`, `c09958a4`, `8e980532`, `ad9ec615`, `16e931a3`, `92b20374`) and
the cycles under `app.shared` and `config` (`8060d1c6`, `9f03cc02`). The test
conftest no longer pre-imports `app.activitypub` to hide them (`2ecb78b9`).
`tests/test_import_order.py` imports every module under `app/` first in a
fresh interpreter, so a new cycle fails the suite.

**Inline-import ratchet.** Of 216 function-level imports in `app/`, 131 were
hoisted to module level (the `refactor: hoist inline imports` series) and 85
were kept with a tag explaining why: 69 `# cycle:` and 16 `# lazy:`.
`tests/test_no_inline_imports.py` fails on an untagged function-level import
and on any increase in the kept count (`e5182371`).

**Mutating-GET ratchet.** `tests/test_mutating_get_routes.py` fails when a GET
route writes, directly or through a shared helper (`e2de0f5c`, `7e38e67d`).

**This fork's code in the largest files is in modules of its own** (2026-12-26). Upstream's code stayed where it is, so
its merges still apply. No route, task name or database table changed, and the old modules import what they still use.

- From `app/utils.py`: `capped_fetch`, `url_checks`, `markdown_limits`, `svg_guard`, `followed_sql`, `user_names`,
  `s3_files`, `media_ranges` and `emoji_html` in `app/`.
- From `app/models.py`: the readers of a peer's values (`app/ap_values.py`), the names of stored media
  (`app/media_paths.py`) and this fork's own tables (`app/tables/`), which `app.models` imports so that the metadata is
  whole.
- From `app/activitypub/util.py`: `ids`, `dedupe`, `inboxes`, `handles`, `type_names`, `addressing`, `content_fields`,
  `galleries` and `castopod_episodes` in `app/activitypub/`; from `c2s.py`, what a client reads (`c2s_reading.py`).
- From `app/admin/routes.py`: `theme_routes`, `logos` and `branding_checks`; from `app/storefront.py`: `storefront_links`.
- A test that patches a moved name patches it in the module that uses it.

**One moderation predicate.** `can_moderate` in `app/utils.py` states the
moderation rule once; `can_mod_post` delegates to it (`a8075d70`). Similarly,
one helper decides community bans (`ab8d9ade`), one names the user-1 ban
exemption (`8ab7ee7a`), one parses the Signature header (`69ced92a`), and one
decides redirect safety (`0c923ae2`).

**Other refactors.** 841 call sites moved off SQLAlchemy's legacy
`Query.get()` (`c71d66b9`); request wiring moved into the app factory
(`7288fa13`); dead code and debugger stubs removed (for example `3761c054`,
`2373e85d`).

**Test harness.**
- `run_tests.sh` runs the suite against disposable database containers
  (`24a92f74`, `5a591d79`); `compose.test.yaml` builds the Dockerfile's
  `test` stage.
- `tests/factories.py` provides model factories (`24a92f74` onward).
- The suite runs on four pytest-xdist workers, each with its own database and
  Redis databases (`5b9b0fe1`), with `xdist_group` load groups honoured even
  for plain `-n` runs (`e3754d15`). Tables are cleared by deleting rows rather
  than truncating (`89052561`).
- Per-module coverage floors in `coverage_floors.ini`, checked by
  `tests/test_coverage_floors.py`, only move up.
- The test database runs with `jit=off`. The suite's tables are never
  analysed, so the planner JIT-compiled small queries at about 2.7 s each
  (`compose.test.yaml`).
- `scripts/run_tests.sh --affected [BASE]` runs only the test modules a change affects, chosen from what earlier local runs
  recorded (tests/README.md)
- `run_tests.sh` also runs the client-side tests for `live_feed.js` with node
  when it is installed, and fails below 100% coverage.
- `tests/fuzz/` holds the atheris targets (`tests/fuzz/targets/`, one module
  per surface, collected into `REGISTRY`) and the manifest of input surfaces
  (`tests/fuzz/surfaces.py`). Three gates run in the suite:
  - a registry test fails when a surface has no target or a target has no
    corpus;
  - the corpus replay fails an input that runs over its target's CPU-time
    budget, scaled to the machine's measured speed;
  - the smoke script's own test.
  `python -m tests.fuzz.smoke --seconds N` runs every target as a campaign.
  `tests/README.md` describes it all (`fa97931e`).
- Route targets (`tests/fuzz/routes.py`, one `routes_<family>` target per group of
  blueprints) build each request from its rule, against a seeded world restored
  after every input, with outbound sockets refused. Two more gates:
  `tests/test_fuzz_routes_registry.py` fails when a rule in `url_map` has no family
  or no seed, and `tests/test_fuzz_routes_corpus.py` replays each family's corpus.
  `./run_tests.sh --fuzz <target> -max_total_time=N` runs a campaign in the test
  stack (`07b9e98f`, `70be7b77`).
- Linear-time checks (`tests/linear_time.py`) compare inputs 8 times apart against
  a bound of 24, not 4 times apart against 8: a scan under a millisecond read
  ratios up to 10 for linear code with the suite's workers beside it. Quadratic
  code still reads near 64 (`c93f3f82`).
- The app harness (`interop/apps/`) snapshots PieFed's database, Redis and media
  before the run and restores them before and after every test, checking each
  restore; every app it lists is driven, not only probed (rulings H1 to H3).
- The suite collects 23,526 tests.

**The findings register.**
`docs/superpowers/specs/2026-08-25-coverage-campaign-findings.md` records
every defect found, with reproduction evidence and, for each fixed row,
"FIXED at `<sha>`". Its closing section lists the prose findings, closures
and lifted deferrals. The companion
`docs/superpowers/specs/2026-08-25-permission-callsite-audit.md` records the
inverse permission audit; its Status section records the resolution of
PERM-1 to PERM-5.

**Browser checks in CI.** `run_ui_tests.sh` runs on every push, and the final
`tests` check needs it. The screenshots had gone out of date unseen: pages had
changed, and the seeded members' fixed join date had passed the week of "New
here". The seed's ages are now relative to the day it runs
(`tests/test_ui_seed.py`), `--update-snapshots` re-records every screenshot and
not only those that fail, and `tests/ui/layout.spec.mjs` checks what fits where.

---

## 7. Known remaining items

- **v1.8.10's code is covered to the floors.** After the rebase 22 modules were
  below their floor in `coverage_floors.ini`; the tests added since
  (`7a48c72a` and the fixes above) bring all 125 back, and every line and
  branch added since `2aaea7e2` is executed.
- **v1.8.10's admin analytics follow the onion rule (owner ruling
  2026-11-01).** `/admin/votes`, `/admin/votes_for_noone`,
  `/admin/serial_downvoters`, `/admin/high_posts_per_day`,
  `/admin/no_link_diversity` and an account's `/u/<actor>/voting_patterns`
  leave out every row naming an account hidden here, as voter or target
  (`accounts_shown_here_sql`, a `/* shown here: <alias> */` marker in each
  SQL file); the onion still sees its own. `/admin/votes`' hour-long cache is
  kept per set of hidden accounts, so the onion's is never served on the
  clearnet; its refresh clears every storefront's.
- **D354 stays deliberate.** Per-row commits inside loops are kept as ruled;
  this is the only item the register still lists as deliberate.
- **Closed as not defects:** D203 (restore's cross-post recompute from NULL
  is correct) and D599 (nothing memoizes community notification
  subscriptions).
- **Won't-fix, recorded:** D157 (confirmed unreachable over ActivityPub since
  D156, pinned by `f9e55630`), D450 (dead guard removed, `098cada5`).
- **`SIG_REQUIRED_HEADERS_ENFORCE` defaults to off.** The code default stays
  `0`, so that an operator can review the logged warnings before refusing
  under-signed requests.
- **Domain bans match one spelling only.** A ban on `bücher.example` does not
  match `xn--bcher-kva.example`, or the reverse.
- **A GIF with many frames is not capped.** The 50 MP limit applies to each
  frame, not their total. A local icon upload of 400 frames at 2000x2000
  costs about 30 s and 3.3 GB. The owner chose not to add a frame cap. Remote
  thumbnails and federated images are bounded by the 16 MP cap, which counts
  every frame.
- **What the client APIs do not serve yet.**
  - Mastodon: emoji reactions; admin routes, though the admin scopes exist;
    reblogs as entries in followers' home timelines.
  - Lemmy: moderation and admin endpoints (W3b, ruling L2).
  - Pixelfed: group chats.
  - PeerTube: the Private and Password-protected privacies (ruling U1). TubeLab is
    unsupported (P4): its login needs nodeinfo to say `peertube`, and it sends a
    user agent other apps share. Registration (`POST /api/v1/users/register`) is
    not served, so P2Play's sign-up fails; whether to serve it is the owner's
    decision.
- **No web buttons for boosts or mutes, and no pictures from the web chat's form.**
  Apps can do all three.
- **A gpodder lockout is per account.** Someone who knows an account name can lock
  it out of podcast sync for up to an hour from an address it shares, such as the
  onion's common bucket: the price of checking the limit before any password.
- **Converted form buttons are not browser-verified.** The Join, Leave,
  notification-bell and feed buttons that changed from links to POST forms
  are covered by tests but have not been checked by hand in a browser.
  Reviewers should exercise them, with and without JavaScript, before
  release.
