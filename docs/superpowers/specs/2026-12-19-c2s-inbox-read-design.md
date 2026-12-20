# C2S stage 2: the owner reads their inbox

**Status:** accepted design (the Owner's decisions of 2026-12-19, §4); behaviour in §5; not built yet.
**Date:** 2026-12-19. **Follows:** `2026-12-18-c2s-api-design.md` (stage 1, its open item "Inbox GET", §7 and C4).

## 1. The gap

ActivityPub §5.2 lets the owner GET their inbox to read what was sent to them. The stage 1 spec left this out: PieFed
keeps no inbox per recipient (an incoming activity becomes a post, comment, vote or membership row, not an item
addressed to a person), so `/u/<name>/inbox` answers POST only. An ActivityPub client therefore has nothing to show
but the owner's own outbox: no home timeline, no community posts, no replies from others.

## 2. Prior art (checked 2026-12-19)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §5.2 | The inbox stream holds all activities received by the actor; the server SHOULD filter by the requester's permission; the owner is likely to see all of it; the server MUST de-duplicate by `id`. The inbox MUST be an `OrderedCollection` (reverse chronological). | Recommendation |
| SWICG Basic Profile for Social API Servers (ActivityPub API task force, initial draft May 2026) | Servers SHOULD provide an inbox that accepts GET and SHOULD let actors read their own inbox. Its draft scope list has `…/scopes#readinbox` ("Read the actor's inbox collection and collection pages, and any activities in that collection, including activities from remote servers"); the scopes are a first draft, not consensus. | Draft |
| Pleroma `ActivityPubController.read_inbox` (read in the source of its fork Rebased; Akkoma, another fork, not checked) | Owner only (any other signed-in user: 403 "can't read inbox of X as Y"), authenticated. Pleroma keeps no per-recipient inbox either: the page is **built on request** from the activities of the owner and everyone they follow (`fetch_activities([user.ap_id | User.following(user)])`), with the owner's blocks applied, i.e. its home timeline, paged as an `OrderedCollectionPage`. | Shipping |
| ActivityPub for WordPress 8.1.0 (April 2026) | C2S support; an actor inbox GET for the owner only (`verify_authentication`), paged (`per_page`), from **stored** inbox items (a custom post type filled as activities arrive); new inbox and outbox items also streamed over Server-Sent Events. | Shipping |
| FEP-34c1 Collection Filtering using TREE (February 2026) | Clients POST a filter request to get a filtered, paged view of a collection; its motivation is that a home timeline otherwise means fetching the whole inbox and filtering locally. | Draft FEP, no implementations found |
| FEP-5bf0 Collection sorting and filtering | SHACL shapes for filtered views. | Old discussion, not adopted |
| Mastodon, GoToSocial, Lemmy | No C2S; no inbox GET. | n/a |

**Libraries:** none is needed. pyfedi already renders its posts and comments as ActivityStreams `Create`
activities for the outbox (`user_outbox_page`, `OUTBOX_PAGE_SIZE` 50), and already assembles a home timeline for
the Mastodon API (`app/mastodon/timelines.home_sources`: posts and comments of people followed, followed hashtags'
posts, mutes removed). A Python ActivityPub framework (bovine and the like) would bring its own storage model and
duplicate both.

## 3. Options

- **A. Build the page on request (the Pleroma model). Recommended.** The inbox GET pages the owner's feed sources,
  newest first, rendered as the outbox renders them (`Create` of each post or comment), with the stage 1 outbox's
  paging. No new tables, no write on every incoming activity; what the owner sees matches what the Mastodon API's
  home timeline and the web feed already show, filtered by the same blocks, mutes and visibility rules.
- **B. Store an inbox per recipient (the WordPress model).** Every incoming activity is also written once per local
  recipient. Faithful to "all activities received", but a new table growing with every delivery to every member,
  a second copy of data PieFed already holds, and its own retention policy. Rejected unless the Owner wants the
  raw activity stream.
- **C. A filter endpoint (FEP-34c1).** Draft only, no implementation to interoperate with. Not now; it could sit on
  top of A later.

## 4. Decisions (the Owner, 2026-12-19)

Option A (§3). The questions put to the Owner, and the answers:

1. **What the inbox holds.** The Mastodon home timeline holds people followed and followed hashtags; joined
   communities are separate lists. In ActivityPub, a community's `Announce` of each post is delivered to its
   members' inboxes, and a PieFed member's main feed is their communities. Options: (a) the home timeline only;
   (b) the home timeline plus posts in joined communities (closest to ActivityPub and to the web feed); (c) (b)
   plus replies to the owner's posts and comments and mentions of them (notifications). **Decided: (b).**
2. **How a community post is shown.** A `Create` of the post with its `audience` the community (what the app
   already reads), or the community's `Announce` of it (what federation delivers). **Decided: the `Create`, with
   `audience` the community.**
3. **The scope.** `read:statuses`, as the Mastodon home timeline and the stage 1 outbox GET use; or a new name for
   the Basic Profile's `readinbox`. **Decided: `read:statuses`.**
4. **The owner's own comments on followers-only posts.** The outbox leaves them out even for the owner (it is built
   for logged-out viewers). Whether the owner's reads, outbox and inbox, include them. **Decided: yes, for the
   owner's own token only.**

Policy values come from existing settings: the page size is the outbox's (50); nothing new is introduced.

## 5. Behaviour

- **I1, the collection.** A GET of `/u/<name>/inbox` asking for ActivityStreams, with the Bearer token of `<name>`
  holding `read:statuses` on this domain (stage 1 §3's usable token), answers 200 with an `OrderedCollection`: its
  `id` the inbox URL and `first` the first page. No `totalItems` (a count of a whole feed is a full scan, and it is
  optional in ActivityStreams). `Cache-Control: private, no-store` and `Vary: Accept, Authorization`, as the
  owner's outbox read. A browser asking for the inbox is sent to the person's page, as for the outbox (D177).
- **I2, pages.** `?page=true` is the first page, an `OrderedCollectionPage` (`id`, `partOf`), its `orderedItems`
  newest first, at most the outbox's page size (50). `next` is `?page=true&max_id=<id>`: the items older than the
  page's last one, by the Mastodon API's status id and keyset (`max_id`), not an offset, so items arriving between
  two reads neither shift a page nor repeat an item. `next` is present only while older items remain. A `max_id`
  that is no status id is no cursor (the first page); one naming a row the owner may not read pages from the second
  its id holds, as the Mastodon API's `max_id` does, so a page never tells whether that row exists.
- **I3, what it holds.** The owner's feed, each item once: the posts and comments of people they follow, the posts
  carrying hashtags they follow, and the posts in communities they are a member of (not banned there, the community
  not hidden here), under the same visibility, block, mute and filter rules the Mastodon API's home timeline
  applies; the owner's own posts and comments are their outbox, not here.
- **I4, items.** Each item is a `Create` of the post or comment, as the outbox renders it; a post in a community
  names it in `audience`. A comment's `inReplyTo` is its parent. A followers-only post or comment never names
  Public and carries no community `audience` on the object: a local one is addressed as it was pushed (S6's
  `addressed_as_pushed`), a remote one to its author's followers. (Until now a comment was always rendered to
  Public, which only public comments ever reached.)
- **I5, who may read.** No Bearer token, or one that is unusable here (revoked, expired, another domain's): 401
  `WWW-Authenticate: Bearer error="invalid_token"`. The owner's token without `read:statuses`: 403 with the
  `insufficient_scope` challenge. A usable token of another person or of an app alone: 403. Secure mode lets a
  Bearer read through to the route (stage 1's `BEARER_READ_ENDPOINTS` gains the inbox); there a token not the
  owner's gets secure mode's own signature refusal, as on the outbox, and an unsigned request without a Bearer gets
  it before the route, as any other ActivityPub GET.
- **I6, the owner's outbox read.** With the owner's token, the outbox also lists the owner's followers-only comments
  under any followers-only microblog post the owner can still open (their own, or one by someone they follow), as it
  already lists their followers-only posts (stage 1 §3), each addressed as I4 has it; a logged-out reader still sees
  neither. Until 2026-12-19 it listed only those under the owner's own posts, so a comment under someone else's was
  in no list of the owner's and the app could not delete it (the Owner widened it, 2026-12-19). One under a post
  they can no longer open stays out: C2S Delete refuses what the owner cannot open, so listing it would offer a
  delete that fails.

## 6. Not in this stage

Streaming (Server-Sent Events), the filter endpoint, `proxyUrl` for remote objects, and marking items read.
