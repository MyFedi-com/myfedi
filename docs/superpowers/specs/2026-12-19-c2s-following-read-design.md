# C2S stage 4: the owner reads their following collection

**Status:** accepted design (the Owner's decisions of 2026-12-19, §4); behaviour in §5.
**Date:** 2026-12-19. **Follows:** `2026-12-19-c2s-liked-read-design.md` (stage 3, whose shape this repeats) and
`2026-12-18-c2s-api-design.md` (stage 1, whose Follow and Undo of a Follow this makes usable from a client).

## 1. The gap

A client can Follow a person or a community through the outbox and Undo that Follow (stage 1), but it cannot tell
whom its owner already follows: the inbox items carry no per-reader state, and `/u/<name>/following` answers only a
count (interop C1 item 6), to everyone alike. A client therefore cannot choose between "Follow" and "Unfollow".
Secure mode's minimal actor document also drops `following`, so a client reading it unsigned finds no collection.

## 2. Prior art (checked 2026-12-19)

- **ActivityPub §5.4:** every actor SHOULD have a `following` collection, "a list of everybody that the actor has
  followed", an `OrderedCollection` or `Collection` that "MAY be filtered on privileges of an authenticated user or
  as appropriate when no authentication is given". §6.5: a Follow received in the outbox adds the object to it only
  once an `Accept` arrives. Its items are the actors themselves (their ids).
- **Pleroma** (read through its fork Rebased, `activity_pub_controller.ex`, main branch): `following` serves its
  items to the owner (`for_user == user`) even when the person hides their follows, and to others unless hidden.
- **Mastodon** (`config/routes.rb`, main): serves `following` with items to anyone unless the person hides them;
  its own API carries `following` on a relationship instead.
- **pyfedi today:** `/u/<name>/following` is a count-only collection (`count_only_collection`,
  `user_following_count`): accepted follows of people plus communities joined (a join is a Follow of a Group), not a
  banned or deleted account, a membership the person is banned from, a banned community or one deleted on its home
  server, nor anything local-only. The scope `read:follows` (Mastodon's) is already defined (`app/oauth_scopes.py`).

## 3. Options

1. **The owner reads `following` with a Bearer token** (§5.4's filtering on privileges), as the owner reads `liked`
   (stage 3): standard, and the public count stays as it is. Chosen.
2. **No state, both buttons:** a client offers Follow and Unfollow side by side, both harmless to repeat. Offered;
   not chosen.
3. **A client remembers only its own follows:** wrong after a restart or for follows made elsewhere. Offered; not
   chosen.

## 4. Decisions (the Owner, 2026-12-19)

- Option 1: the server serves the owner's following list.
- **Scope:** `read:follows`.
- **Contents:** people and communities, accepted follows only (matching the public count), and local-only ones
  included, as with likes. Pending requests are not listed.
- **Clients:** follow from a post, both its author and the community it was posted to.
- Secure mode's minimal actor document keeps `following`, as it keeps `liked` (the address only).

## 5. Behaviour

- **F1, the collection.** A GET of `/u/<name>/following` asking for ActivityStreams, with the Bearer token of
  `<name>` holding `read:follows` on this domain, answers 200 with an `OrderedCollection`: its `id` the following
  URL and `first` the first page. No `totalItems`. `Cache-Control: private, no-store` and `Vary: Accept,
  Authorization`, as the owner's liked read.
- **F2, pages.** `?page=true` is the first page, an `OrderedCollectionPage` (`id`, `partOf`), at most the outbox's
  page size (50) items: the people first, newest follow first, then the communities, by community. `next` is
  `?page=true&max_id=<cursor>`, a keyset (`u<follow row>` or `c<community>`, not an offset), present only while
  items remain. A cursor that does not parse is no cursor (the first page). A client reads every page.
- **F3, what it holds.** Every person the owner follows whose follow was accepted, and every community the owner
  belongs to, local-only or not; not a person banned or deleted, a community banned or deleted on its home server,
  nor a community the owner is banned from. Requests still pending (and rejected ones) are not here.
- **F4, items.** Each item is the followed actor's id as this server names it everywhere (`public_url`, the
  `attributedTo` and `audience` of what it serves), so a client can match it against a post's author and community.
- **F5, who may read.** As stage 3's L5, with `read:follows`: no Bearer token, the count-only collection as today;
  an unusable token, 401 `invalid_token`; the owner's token without the scope, 403 `insufficient_scope`; another
  person's or an app's token, 403, or secure mode's own refusal (`BEARER_READ_ENDPOINTS` gains `following`). A
  browser asking is sent to the person's page, as now (D177).
- **F6, the minimal actor document.** Secure mode's minimal person document keeps `following` (its address only).
  The field list is shared, so a community's or feed's minimal document keeps its `following` address too; their
  collections answer as before (a count of 0, or a refusal), so nothing more is revealed.

## 6. Not in this stage

Pending follows marked as such, the followers list for the owner, community `following` collections, and blocks.
