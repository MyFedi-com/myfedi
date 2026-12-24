# C2S stage 22: downvotes where allowed, boosts and saves

**Status:** accepted design (the Owner's decisions and approval of 2026-12-24, §4); behaviour in §5.
**Date:** 2026-12-24. **Follows:** `2026-12-18-c2s-api-design.md` (the outbox, §2.3's Undo), `2026-12-19-c2s-liked-read-design.md`
(an owner read with its scope, L2's keyset paging), `2026-12-19-c2s-notifications-read-design.md` (stage 5's `c2s`
namespace) and `2026-12-21-c2s-timelines-read-design.md` (T4: a timeline's boost as an `Announce`).

## 1. The gap

A C2S client can like and unlike, and send a `Dislike`, but:

- it cannot tell where the owner may downvote: a `Dislike` in a community that takes none is refused only after it
  is sent (403, "This vote is not allowed here"), and it cannot tell which items the owner has downvoted;
- it cannot boost a post: the outbox refuses `Announce`, although the website and the Mastodon API boost through
  `shared.post.boost_post`, which federates the `Announce`;
- it cannot save a post or comment, nor list what was saved: the website and the Mastodon API's bookmarks do both
  (`bookmark_post`, `bookmark_reply` and their removals), the C2S API neither.

## 2. Prior art (checked 2026-12-24)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §6.6, §6.7 | A client's `Add` puts an object in a collection its `target` names, `Remove` takes it out; the server should check the collection is the actor's | Recommendation |
| ActivityPub §7.11 | `Announce` is a share; the receiving server adds it to the object's `shares` | Recommendation (server to server) |
| W3C ActivityPub primer, "Add activity" | Typically only a collection's owner adds to it | Wiki |
| SocialHub "Bookmarks" thread | A per-user bookmarks collection filled by `Add`; exploratory, nothing settled | Discussion |
| FEP-400e | `Add` to collections someone else owns (publicly appendable) | Final; not this case |
| Mastodon API (pyfedi serves it) | `POST /api/v1/statuses/:id/reblog` (`write:statuses`) and `/unreblog`; `/bookmark`, `/unbookmark` (`write:bookmarks`), `GET /api/v1/bookmarks` (`read:bookmarks`) | Shipping |
| Lemmy, PieFed alpha API | `SavePost` and `SaveComment`; a post's `my_vote`; the site's `enable_downvotes` | Shipping, not C2S |
| pyfedi's own website | Boosts posts only (owner ruling 2026-11-08); saves posts and comments; offers the downvote button only where `can_downvote` allows | Ours |

No C2S server found that takes a client's `Announce` or keeps saves in a collection (searched 2026-12-24); the
choices below follow ActivityPub's own activities and the Mastodon API's scopes.

**Libraries:** none needed. `can_downvote`, `boost_post`, `unboost_post`, `boosts.boostable`, the four bookmark
actions, stage 2's rendering of an item for its reader (`readers_create`) and the liked read's paging all exist.

## 3. Options

- **A. ActivityPub's activities through the outbox (`Announce`, `Add`/`Remove` with a `bookmarks` target), the
  reader's state on each item it reads, and the saves as an owner read. Chosen.** One way in, as every earlier stage.
- **B. A collection per state (`shares` by the owner, `disliked`), walked like `liked`.** More reads for the client at
  every sign-in, and a downvote's permission cannot be a collection.
- **C. The client uses the Mastodon API for these.** Two APIs and two kinds of identifier in one client.

## 4. Decisions (the Owner, 2026-12-24)

1. Downvote is offered only where the owner may downvote: the server says so on each item (V1).
2. Posts and comments can be saved, and a client can list both, newest saved first (S1, S2).
3. A boost goes out at once; the client offers an Undo (the client's matter, not the server's).

Technical choices made while designing (no policy values introduced): boosts of posts only, as the website; the
scopes are the Mastodon API's (`write:statuses` for a boost, `write:bookmarks` and `read:bookmarks` for saves); the
saves read pages as the liked read (50 a page, newest first, keyset); a save is private and is never federated.

## 5. Behaviour

- **V1, where the owner may downvote.** Each post and comment an owner read gives (every read that renders through
  `readers_create`) carries `downvotable`: `true` when `can_downvote` allows the owner in its community, else
  `false`; and `downvoted`: `true` when the owner's vote on it is a downvote. Both are terms of stage 5's `c2s`
  namespace (`xsd:boolean`). A `Dislike` where `downvotable` is false is refused as before (403).
- **B1, boost.** The outbox takes an `Announce` whose `object` names a post the owner may open (as a `Like`'s), under
  `write:statuses`: `boost_post`, which records it once and federates the `Announce`. A comment is refused (422,
  "Only posts can be boosted"); a post `boost_post` refuses (the community bans the owner, its author blocks them, it
  cannot leave this server) answers 403, "This post cannot be boosted". A second boost changes nothing.
- **B2, undo a boost.** `Announce` joins the activities an `Undo` may take back (§2.3: embedded, or the id this
  outbox returned): `unboost_post`; nothing to take back changes nothing.
- **B3, what the owner boosted.** Each post a read gives carries `boosted` (`xsd:boolean`, the owner's own boost)
  and `boostable`: `true` when a boost from the owner would be taken (B1's checks), else `false`. Comments carry
  neither.
- **S1, save and unsave.** The outbox takes an `Add` whose `object` names a post or comment the owner may open and
  whose `target` is the owner's `bookmarks` (S2), under `write:bookmarks`: saved, once; and a `Remove` of the same
  shape: no longer saved; either a second time changes nothing. Any other `target` is refused (422, "unsupported
  target"). Nothing is federated or delivered. Each post and comment a read gives carries `saved` (`xsd:boolean`).
- **S2, the saves read.** A local person's actor document names `bookmarks` (`<actor id>/bookmarks`, `@type: @id` in
  the `c2s` namespace). A GET of it with the owner's token covering `read:bookmarks` gives an `OrderedCollection` whose
  pages list the saved posts and comments as the timelines list them (each as its `Create`, T4), newest saved first,
  50 a page, keyset-paged as the liked read (L2); a deleted item, or a comment on a deleted post, is left out. Anyone
  else's token, or none, is refused as the liked read refuses it (L5); without the scope, 403 naming it.
- **S3, the scopes.** `write:bookmarks` and `read:bookmarks` are among the scopes a client may ask for, with their
  plain-language words on the consent page (they exist already for the Mastodon API; to verify they are offered to a
  C2S client).

## 6. Tests

Each of V1, B1–B3 and S1–S3 with its refusals; a `Dislike` where `downvotable` is false still refused; an `Announce`
of a comment, of a post in a community that bans the owner, and of one by an author who blocks them; an `Undo` of
an `Announce` by embedded activity and by id; `Add` and `Remove` twice; `Add` with another `target`; the saves read's
paging, order, deleted items and the four refusals; the actor document's `bookmarks` and its terms.
