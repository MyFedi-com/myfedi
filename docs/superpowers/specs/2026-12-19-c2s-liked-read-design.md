# C2S stage 3: the owner reads their liked collection

**Status:** accepted design (the Owner's decisions of 2026-12-19, §4); behaviour in §5; not built yet.
**Date:** 2026-12-19. **Follows:** `2026-12-19-c2s-inbox-read-design.md` (stage 2) and
`2026-12-18-c2s-api-design.md` (stage 1, whose Undo of a Like this makes usable from a client).

## 1. The gap

A client can Like a post through the outbox and Undo that Like (stage 1), but it cannot tell which posts its owner
already likes: the inbox items carry no per-reader state, and `/u/<name>/liked` answers only a count (interop C5),
to everyone alike. A client therefore cannot offer "Unlike" for any like it did not make itself in the same run.

## 2. Prior art (checked 2026-12-19)

- **ActivityPub §5.5:** every actor MAY have a `liked` collection, "a list of every object from all of the actor's
  `Like` activities", an `OrderedCollection` or `Collection` that "MAY be filtered on privileges of an authenticated
  user or as appropriate when no authentication is given". §6.8: a Like received in the outbox SHOULD add its object
  to it. The note under §5.7 calls the same collection "a collection of `Like` activities performed by the actor":
  the spec allows either items.
- **ActivityPub §6.10:** Undo undoes a previous activity; both MUST have the same actor. pyfedi's C2S Undo already
  accepts the Like embedded (`{type: Like, actor, object}`) as well as by id (stage 1, `c2s._undone`).
- **Pleroma** (read through its fork Rebased, `activity_pub_controller.ex` and `router.ex`, main branch): no `liked`
  route; the owner reads only the inbox (`read_inbox`). **Mastodon** (`config/routes.rb`, main): no `liked` route;
  its own API carries `favourited` on each status instead. **Akkoma:** not checked (its forge refused the fetch).
- **pyfedi today:** `/u/<name>/liked` is a count-only collection (`count_only_collection`, `user_liked_count`):
  federated upvotes on open, non-local-only content, 0 for a person who votes privately. The scope
  `read:favourites` (Mastodon's) is already defined (`app/oauth_scopes.py`).

## 3. Options

1. **Per-reader state on inbox items** (a `liked` flag): not in ActivityStreams; every client would need our
   extension. Rejected.
2. **The owner reads `liked` with a Bearer token** (§5.5's filtering on privileges), as the owner reads the inbox
   (stage 2): standard, and the public answer stays as it is. Chosen.
3. **A client remembers only its own likes:** no server change, but likes made elsewhere or before a restart cannot
   be undone from the client. Offered; not chosen.

## 4. Decisions (the Owner, 2026-12-19)

- Option 2: the server serves the owner's liked list.
- **Scope:** `read:favourites`.
- **Contents:** all the owner's current likes, posts and comments, including private votes and local-only content;
  only the owner can read it, and everyone else keeps the count.
- **Items:** the Like activities, each with its time, newest first, so a client pages only until likes are older
  than the oldest post it shows (a like is always cast after its post exists), with no fixed page limit.

## 5. Behaviour

- **L1, the collection.** A GET of `/u/<name>/liked` asking for ActivityStreams, with the Bearer token of `<name>`
  holding `read:favourites` on this domain (stage 1 §3's usable token), answers 200 with an `OrderedCollection`:
  its `id` the liked URL and `first` the first page. No `totalItems` (as the inbox, I1). `Cache-Control: private,
  no-store` and `Vary: Accept, Authorization`, as the owner's inbox and outbox reads.
- **L2, pages.** `?page=true` is the first page, an `OrderedCollectionPage` (`id`, `partOf`), its `orderedItems`
  newest first, at most the outbox's page size (50). `next` is `?page=true&max_id=<cursor>`, a keyset over the
  vote's time and row (not an offset), present only while older items remain. A cursor that does not parse is no
  cursor (the first page).
- **L3, what it holds.** Every post and comment the owner upvoted and has not undone (a vote with a positive
  effect), whatever the community, local-only or not, and whether or not the owner votes privately; not a post or
  comment that is deleted, nor a comment on a deleted post (which no one can open, so its like cannot be undone
  either). Downvotes are not here.
- **L4, items.** Each item is `{"type": "Like", "actor": <the owner>, "object": <the post's or comment's id>,
  "published": <when the vote was cast>}`. The vote row keeps the time it was first cast: a vote undone and cast
  again keeps its first time, which is still after the post existed, so L2's order serves a client's stop rule.
  The item has no `id` (a vote keeps no activity id of its own).
- **L5, who may read.** No Bearer token: the count-only collection as today (interop C5), unchanged. A Bearer token
  that is unusable here (revoked, expired, another domain's): 401 `WWW-Authenticate: Bearer error="invalid_token"`.
  The owner's token without `read:favourites`: 403 with the `insufficient_scope` challenge. A usable token of
  another person or of an app alone: 403. Secure mode lets a Bearer read through to the route (stage 1's
  `BEARER_READ_ENDPOINTS` gains `liked`), with secure mode's own refusal for a token not the owner's, as on the
  inbox and outbox. A browser asking is sent to the person's page, as now (D177).

## 6. Not in this stage

Dislikes (no `disliked` collection in ActivityStreams), emoji reactions, a `liked` flag on inbox items, and the
count for the owner (the public count stays as interop C5 has it).
