# C2S stage 16: the owner reads the timelines and Tube

**Status:** accepted design (the Owner's decision of 2026-12-21, §4); behaviour in §5.
**Date:** 2026-12-21. **Follows:** `2026-12-19-c2s-inbox-read-design.md` (stage 2, whose rendering of a post this
reuses), `2026-12-20-c2s-communities-read-design.md` (stage 6, whose collections this repeats) and
`2026-11-29-modern-ui-design.md` §4.1 (what each mode shows).

## 1. The gap

The website sorts what a member reads into three modes: Microblog (Following, Local, Federated), Community and Tube
(Trending, Recent, Subscriptions, This server). A C2S client has one list, the inbox, which mixes the people its owner
follows with the communities they joined, and cannot take it apart; it cannot show what this server's people post,
what the wider network posts, or videos and episodes as such.

## 2. Prior art (checked 2026-12-21)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (2018) §5.2 inbox, §7.1.3 `sharedInbox` | The inbox is everything received. A `sharedInbox` should be readable as the public posts it received; it is one address per server with no viewer, so no blocks, mutes or filters. | Recommendation; its reading is rarely built |
| SWICG ActivityPub API issues 21 (home feed), 34 (local feed), 42 (federated feed) | The three feeds are wanted by client developers. No names, shape or draft yet; whether `sharedInbox` is the local or the federated feed is disputed. | Open |
| SWICG issue 37 (list collections) | How a client finds such collections. The group's latest leaning (2026-03) is properties directly on the actor, and not `streams`, whose meaning is unclear. | Open |
| Mastodon API (pyfedi serves it) | `/api/v1/timelines/home`, `/public`, `/public?local=true`. | Shipping, not C2S |
| PeerTube API (pyfedi serves it) | Videos by `-trending`, `-publishedAt`, `isLocal`, and the subscriptions feed. | Shipping, not C2S |

**Libraries:** none is needed. `app.reads.timeline` (`following`, `local`, `federated`) and `app.reads.tube.kiosk`
already build every list for the website, with its blocks, mutes, visibility rules and settings.

## 3. Options

- **A. One owner collection for each of the website's lists. Chosen.** The same reads build the page and the
  collection, so the two cannot disagree on what belongs in a mode.
- **B. Filters on the inbox** (`?source=following`). The inbox cannot hold what was never delivered to the owner, so
  it could not give Local, Federated or most of Tube.
- **C. A readable `sharedInbox`.** No viewer, so none of the owner's blocks or settings; and disputed (§2).

## 4. Decisions (the Owner, 2026-12-21)

A client gets distinct lists for the timeline, the communities and Tube, with the website's rules for what belongs in
each, and with the existing permission (`read:statuses`) if possible. It is.

Technical choices made while designing (no policy values introduced): the page size is the outbox's (50), and a Tube
page's number is bounded at the website's 1000. The new names are properties of the actor, as issue 37 leans; they are
not repeated in `streams`. They live in stage 5's namespace until a standard names them.

## 5. Behaviour

- **T1, discovery.** A local person's actor document names eight collections: `followingTimeline`, `localTimeline`,
  `federatedTimeline` and `communitiesTimeline` (`<actor id>/timelines/following`, `/local`, `/federated`,
  `/communities`), and `tubeTrending`, `tubeRecent`, `tubeSubscriptions` and `tubeLocal` (`<actor id>/tube/trending`,
  `/recent`, `/subscriptions`, `/local`). Its `@context` defines each (`@type: @id`). Secure mode's minimal document
  keeps them (their addresses only), as it keeps `communities`.
- **T2, the shape.** Each is an `OrderedCollection` (`id`, `first`, no `totalItems`) whose pages are
  `OrderedCollectionPage`s (`id`, `partOf`) of at most 50 entries, with `next` while more remain.
- **T3, Following, Local and Federated** hold what the website's timelines of those names hold for the owner
  (`app.reads.timeline`), newest first, the owner's own posts included. Pages are `?page=true`, then
  `&max_id=<cursor>`; the cursor is the website's own. One that is not a cursor is the first page.
- **T4, an entry** is the `Create` of its post or comment, rendered as the owner's other reads render it (stage 2 I4),
  or, for a boost, an `Announce`: `actor` the person who boosted, `published` when they did, `object` the post itself
  as that `Create` would hold it, and an `id` under the collection's address. The website folds replies to one post
  into one entry; a collection lists each, in its own place by time, and `next` never skips or repeats one.
- **T5, the communities' posts** hold the posts of the communities the owner joined and keeps on their front page (a
  community they set to Quiet or Saved is left out, as on the website's Joined tab), newest first, the owner's own
  included, a muted author's not. Pages as K5's (`max_id` a status id).
- **T6, Tube's four** hold what the website's kiosks of those names hold for the owner (`app.reads.tube.kiosk`):
  videos and audio only, an upload only once it is ready. Trending is by ranking, so pages are numbered: `?page=1`
  and on, to 1000; anything else is the first page.
- **T7, a Tube item** is the `Create` of its post, whose object also carries `duration` (ActivityStreams'
  `xsd:duration`) when the length is known, and `preview` (ActivityStreams': an `Image`) when this server stores a
  copy of its picture. A picture held only by another server is given no `preview`: loading it would tell that server
  the reader's address, and the object's own `image` still names it for a client that accepts this.
- **T8, who may read.** As K6, with `read:statuses`: no Bearer token or an unusable one, 401 `invalid_token`; the
  owner's token without the scope, 403 `insufficient_scope`; another person's token or an app's alone, 403, or under
  secure mode its own signature refusal. Secure mode lets a Bearer through to both routes (`BEARER_READ_ENDPOINTS`).
  Every answer carries `Cache-Control: private, no-store` and `Vary: Accept, Authorization`. A browser is sent to the
  person's page (D177). A name that is no list answers 404.
- **T9, nothing else changes.** The inbox holds what it held, for the clients that read it.

## 6. Not in this stage

A server's own pages of Federated (`/timeline/servers`); live updates; the quiet friends lane; captions and chapters;
custom feeds and topics; `preview` on items outside Tube.
