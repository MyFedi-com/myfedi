# C2S stage 6: the owner reads communities

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-19-c2s-notifications-read-design.md` (stage 5, whose shape this repeats),
`2026-12-19-c2s-following-read-design.md` (stage 4: joined communities are already in `following`, as ids) and
`2026-12-19-c2s-inbox-read-design.md` (stage 2, whose rendering of a post this reuses).

## 1. The gap

A C2S client can join and leave a community (a `Follow` of the `Group` through the outbox, and its `Undo`), post into
one (a `Create` addressed to it), and find the communities its owner belongs to as bare ids in `following`. It
cannot show those communities by name, read a community's posts, or find communities to join:

- `following` items are ids only (F4), so a client cannot tell a community from a person, nor name it, without
  fetching each actor, and a remote community's actor lives on its own server.
- A community's outbox is a server-to-server route: under secure mode an unsigned GET of it is refused, and a remote
  community's outbox is on another server, which the client has no credentials for. Both outboxes hold only what that
  community announced, not the posts this server holds, shows and lets its members act on.
- Nothing lists the communities this server knows.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §4.1 `streams`, §5 collections | A `Group` is an actor with an outbox; no client reading of groups is described. `streams` lists supplementary collections. | Recommendation |
| ActivityPub §4.1 `endpoints.proxyUrl` | The client asks its own server to fetch a remote object with the server's credentials. Little documentation; Fedify exposes the property, ActivityPods implements it (a POST with the object's id). | In the spec, rarely built |
| SWICG groups task force | Whether a `Group` has an outbox for reading, and how membership is listed, are open questions. | Open |
| Lemmy, PieFed (S2S) | A community's outbox lists its recent announced posts; a community list and per-community post list exist only in their own client APIs (PieFed serves Lemmy's alpha API: `get_community_list`, posts by `community_id`). | Shipping, not C2S |
| Mastodon API (pyfedi serves it) | A joined community is a list (`/api/v1/lists`, M2); its timeline is the community's posts (`timelines.list_sources`). | Shipping |

**Libraries:** none is needed. The community listing's gates (`app/api/alpha/utils/community.py`
`get_community_list`: banned, private, local-only, banned from, blocked instance or community, the account's NSFW
setting), the per-community post listing (`timelines` `Listing(community_id=…)`) and the rendering of a post as a
`Create` (`readers_create`, stage 2 I4) all exist.

## 3. Options

- **A. The server's own view: owner reads with the token, built from what this server holds. Chosen for this
  stage.** Every community and post listed is one the server knows, so a client can join it, like it and reply to it
  through the outbox, and the server's own rules (bans, blocks, local-only, private communities) decide what is shown.
- **B. `proxyUrl`.** General and in the spec, but what it fetches may be unknown to this server (a Like or reply to it
  could fail), the server's moderation does not filter it, and it opens a fetch-anything surface to bound. **A later
  stage** (the Owner, 2026-12-20).
- **C. The client fetches each community's actor and outbox itself.** Refused by secure mode here, and impossible
  for remote communities without credentials.

## 4. Decisions (the Owner, 2026-12-20)

1. **Approach:** option A now; `proxyUrl` in a later stage for anything outside it.
2. **What a client can do with it:** list the communities its owner joined, open a community to read its posts, post
   into a joined community (the outbox already accepts it), and browse the communities this server knows to join
   them.

Technical choices made while designing (no policy values introduced): the page size is the outbox's (50); the
directory is ordered by members, most first (PieFed's and Lemmy's "Top"), then by id; the joined list by name. The
new JSON-LD terms use stage 5's namespace (`<domain>/ns#`).

## 5. Behaviour

- **K1, discovery.** A local person's actor document names `communities` (`<actor id>/communities`, the communities
  they joined) and `communityDirectory` (`<actor id>/communities/all`, the communities this server knows), and lists
  both in `streams`. Its `@context` (stage 5's `c2s` namespace) defines `communities`, `communityDirectory` and
  `posts` (`@type: @id`) and `joined` (`xsd:boolean`). Secure mode's minimal document keeps `communities` and
  `communityDirectory` (their addresses only), as it keeps `notifications`.
- **K2, a community as an item.** Each listed community is a `Group` object: `id` (its id as this server names it
  everywhere, as F4, so it matches a post's `audience` and an item of `following`), `preferredUsername` (its name),
  `name` (its title), `summary` (its description as HTML, when it has one), `icon` (an `Image` with its `url`, when
  it has one), `url` (its page), `posts` (K5's address for it) and `joined` (`true` when the owner belongs to it,
  else `false`).
- **K3, the joined list.** A GET of `communities` asking for ActivityStreams with the owner's usable token answers an
  `OrderedCollection` (`id`, `first`, no `totalItems`); `?page=true` is the first `OrderedCollectionPage` (`id`,
  `partOf`) of at most 50 items, ordered by title (case ignored), then id; `next` is `?page=true&max_id=<cursor>`
  (keyset on that order), present while more remain. It holds what F3 holds of communities: every community the owner
  belongs to, local-only or not, not banned or deleted on its home server, not one the owner is banned from. A join still waiting for approval is not in it. Scope `read:follows` (as `following`).
- **K4, the directory.** A GET of `communityDirectory`, as K3 but scope `read:follows`, ordered by members (most
  first), then id; `next` is a keyset on that order. It holds every community this server knows (local or remote)
  that the owner may see, by the alpha API's community-list gates for a signed-in person: not banned; a private one
  only when the owner is a member; local-only ones as the owner may see them; not one the owner is banned from, nor
  one on an instance or of a community the owner blocked; an NSFW, NSFL or AI-generated community only when the
  owner's setting shows it (`hide_nsfw`, `hide_nsfl`, `hide_gen_ai` not 1). Members are its total subscriptions
  (`total_subscriptions_count`, the alpha API's "TopSubscribers"; none counts as 0). `?q=<text>` keeps those whose
  name, title or id contains the text, case ignored (at most 100 characters; a longer one is cut); the page's `id` and `next` keep `q`.
- **K5, a community's posts.** `<actor id>/communities/<community id>` (the address K2 gives) is a collection of the
  community's posts as this server shows them to the owner, newest first: K3's collection and page shape, items each
  the `Create` of a post rendered as the owner's other reads render it (stage 2 I4), comments not included. It holds
  the posts the Mastodon API's list timeline holds for the community (`Listing(community_id=…)`: not deleted, readable
  by the owner, not from a muted author), whether or not the owner joined it; `next` is `?page=true&max_id=<post id>`
  past the page's last post. A community the owner may not see (K4's gates), or an id that names none, answers 404,
  as for one that does not exist. Scope `read:statuses`.
- **K6, who may read.** As stage 5's N5, with each read's scope: no Bearer token or an unusable one, 401
  `invalid_token`; the owner's token without the scope, 403 `insufficient_scope`; another person's token or an app's
  alone, 403, or under secure mode its own signature refusal. Secure mode lets a Bearer through to the three routes
  (`BEARER_READ_ENDPOINTS`). Every answer carries `Cache-Control: private, no-store` and `Vary: Accept,
  Authorization`; a browser is sent to the person's page (D177).
- **K7, acting.** Joining, leaving and posting into a community stay the outbox's (stage 1): a `Follow` of the
  `Group`'s id, its `Undo`, a `Create` addressed to it. Nothing new is written by this stage.

## 6. Not in this stage

`proxyUrl`; a community's comments, moderators, rules or sidebar; creating or moderating a community; pending join
requests as a list; sorts other than K3's and K4's.
