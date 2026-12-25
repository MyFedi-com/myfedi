# C2S stage 5: the owner reads their notifications

**Status:** accepted design (the Owner's decisions of 2026-12-19, §4); behaviour in §5.
**Date:** 2026-12-19. **Follows:** `2026-12-19-c2s-following-read-design.md` (stage 4, whose shape this repeats) and
`2026-12-19-c2s-inbox-read-design.md` (stage 2, whose rendering of a post or comment this reuses).

## 1. The gap

A C2S client can read its owner's outbox, inbox, likes and follows, but not what happened *to* the owner: a reply
to one of their posts or comments, a mention of them, a new follower. The inbox (stage 2) holds the posts and comments
of people and communities the owner follows, and leaves the owner's own conversation out. PieFed already keeps the
owner's notifications (the `Notification` table, which the web's bell, the alpha API and the Mastodon API read), but
no ActivityPub route serves them.

## 2. Prior art (checked 2026-12-19)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) | No notifications collection. §4.1 defines `streams`, "a list of supplementary Collections which may be of interest". The W3C primer on `streams` says it is little implemented, that finding a collection in it by heuristics is inexact, and that a well-defined extension property on the actor is preferable, with the collection also listed in `streams` for clients without the extension. | Recommendation |
| SWICG ActivityPub API task force, user story "Separate notifications and home feed" (issue #21) | Asks for a "notifications" collection for incoming activities like Like, Follow and Update, apart from a home feed of Create, Question and Announce. A user story; no draft. The Basic Profile draft (May 2026) defines no notifications collection. | User story |
| FEP-34ec, Notification Collection Endpoint (merged 2026-03-16) | A `notifications` link under the actor's `endpoints`, listing new `Notification` objects; a read notification is removed from the collection. Disputed on SocialHub (March 2026): `endpoints` is for server-wide endpoints, not one actor's; activities are already notifications, so a new type is not needed; read state wants its own marker. No implementation found. | Draft FEP, disputed |
| Mastodon, Pleroma, GoToSocial, Misskey | Notifications through their own client APIs only (pyfedi serves Mastodon's, `app/mastodon/notifications.py`, scope `read:notifications`). | n/a |
| FEP-34c1 (collection filtering) | Could filter an inbox down to notifications; draft, no implementation. | Draft FEP |

**Libraries:** none is needed. The rows, the gate on which ones a viewer may be told of (hidden here, muted author,
deleted author, a subject no longer readable: `app.mastodon.notifications.shown`) and the rendering of a post or
comment as a `Create` (`readers_create`, stage 2 I4) all exist.

## 3. Options

- **A. A collection of ordinary activities, linked by an actor property and listed in `streams`. Chosen.** Each
  notification is the activity it reports: the `Create` of the reply or mentioning post, the `Follow` of the new
  follower. Any C2S client can read it as activities.
- **B. FEP-34ec.** Its `Notification` objects and "read means removed" do not fit a read-only list, its discovery
  through `endpoints` is disputed, and nothing implements it.
- **C. The client derives notifications from other collections.** It would have to scan the replies of every one of
  the owner's posts, and would still miss mentions and followers.

## 4. Decisions (the Owner, 2026-12-19)

1. **Source:** an owner-only notifications collection built from PieFed's own notification rows (option A).
2. **What it holds:** replies (a comment on a post the owner is subscribed to, which is their own by default, and a
   reply to a comment of theirs), mentions, new followers and follow requests. Not new posts of people or
   communities the owner watches, chats, bans, moderation or reports. PieFed records no notification of a vote, so
   likes of the owner's posts are not available.
3. **Read state:** read-only. The list shows which items are unread; marking them read stays with the web.
4. **Scope:** `read:notifications`, the Mastodon API's.
5. **Wire format:** plain activities, linked from the actor by a `notifications` property and listed in `streams`,
   unread ones marked `unread: true` (option A).

The page size is the outbox's (50); nothing new is introduced. The JSON-LD namespace of the two new terms is the
account's own domain's `/ns#`, so that the fork names no host of its own and needs no registry; clients read the
compacted names (a technical choice made while building, recorded here).

## 5. Behaviour

- **N1, discovery and the collection.** A local person's actor document names `notifications`,
  `<actor id>/notifications`, and lists the same address in `streams`; its `@context` defines `notifications`
  (`@type: @id`) and `unread` (`xsd:boolean`) under the namespace `<domain>/ns#`. A GET of the address asking for
  ActivityStreams with the owner's usable token answers 200 with an `OrderedCollection`: `id`, `first` (the first
  page), no `totalItems`. `Cache-Control: private, no-store`; `Vary: Accept, Authorization`. A browser is sent to the
  person's page (D177).
- **N2, pages.** `?page=true` is the first page, an `OrderedCollectionPage` (`id`, `partOf`) of at most 50 rows read,
  newest first by notification id. `next` is `?page=true&max_id=<id>` with the id of the page's last row read,
  present while older rows remain. Rows are cut before the gate (N3) leaves any out, as the Mastodon API's are, so a
  page may hold fewer items, or none, and still lead on. A `max_id` that is not a positive notification id is the
  first page.
- **N3, what it holds.** The owner's notifications of the kinds in §4.2, each one the Mastodon API's gate
  (`shown`) lets the owner be told of on this domain: not hidden here, its author there, not deleted and not muted
  with their notifications, and its post or comment still readable by the owner. Another person's notifications are
  never listed.
- **N4, items.** A new follower or follow request is a `Follow` (`id` `<collection>#<notification id>`, `actor` the
  follower, embedded as a post's author is (stage 4 M3: `id`, `preferredUsername`, `name` when they have one, `icon`;
  its address alone once deleted; since 2026-12-25, so an app can name them as Web Push does), `object` the owner, `published` the notification's time). A reply or mention is the `Create` of the
  comment or post, rendered as the owner's other reads render it (stage 2 I4). An unread notification's item carries
  `unread: true`; a read one carries no `unread`. A comment both replying and mentioning is one item on its page.
  Reading the collection marks nothing read.
- **N5, who may read.** No Bearer token, or one that is unusable here: 401 `WWW-Authenticate: Bearer
  error="invalid_token"`. The owner's token without `read:notifications`: 403 with the `insufficient_scope`
  challenge. Another person's token, or an app's alone: 403, or under secure mode its own signature refusal. Secure
  mode lets a Bearer through to the route (`BEARER_READ_ENDPOINTS`); an unsigned request without one gets secure
  mode's refusal first.
- **N6, secure mode's minimal document.** It keeps `notifications` (its address only), as it keeps `liked` and
  `following`, so a client reading its person unsigned finds the collection; `streams` is left out.
- **N7, the consent page** labels `read:notifications` ("See your notifications").

## 6. Not in this stage

Marking notifications read or deleting them from a client; likes of the owner's posts (no such notification is
recorded); new posts of watched people and communities; chats; push delivery.
