# C2S stage 26: opening what a link names, a tag's posts, and suggestions

**Status:** accepted design (the Owner's decisions and approval of 2026-12-25, §4); behaviour in §5.
**Date:** 2026-12-25. **Follows:** `2026-12-23-c2s-profiles-design.md` (P2: a person, never fetched),
`2026-12-20-c2s-communities-read-design.md` (K4: the directory with `q`; K5: a community's posts),
`2026-12-20-c2s-comments-read-design.md` (C1: a post's comments address) and `2026-12-24-c2s-sort-search-design.md`
(R3: search of posts and people among what this server holds).

## 1. The gap

A C2S client can read a person, a community or a post only when this server already holds it, and only by the
server's own address for it: its reads never fetch. A link in a post names a person, community, post or comment by
*its own server's* address, which may be one this server has never seen. The website reaches those through its
search box and "Retrieve a post from the original server", which fetch from the other server; a C2S client has
nothing like them. Nor can a client read the posts with a hashtag (the website's `/tag/<name>`), and nothing offers
people and communities as a member types a name.

## 2. Prior art (checked 2026-12-25)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §4.1, `endpoints.proxyUrl` | "Endpoint URI so this actor's clients may access remote ActivityStreams objects which require authentication to access. To use this endpoint, the client posts an `x-www-form-urlencoded` `id` parameter with the value being the `id` of the requested ActivityStreams object." | Recommendation |
| W3C wiki, *ActivityPub/Primer/proxyUrl endpoint* | The client POSTs the id with its OAuth bearer token; the server fetches with its own server-to-server credentials and returns the object | Informative |
| Bonfire (`ActivityPub.Web.ProxyRemoteObjectController`) | Implements `proxyUrl`: POST `id`, the fetched object as JSON, else not found | Shipping |
| ActivityPods | Extends `proxyUrl` to methods other than GET | Shipping |
| swicg/activitypub-api issue 10 | Remote object access for C2S clients still being discussed | Open |
| Lemmy API `GET /resolve_object` (used by Thunder) | Resolves another server's address to this server's copy, fetching it | Shipping, not C2S |
| Mastodon API `GET /api/v2/search?resolve=true` (pyfedi serves it) | The same, through search | Shipping, not C2S |
| pyfedi's website | `resolve_remote_post_from_search`, `search_for_user`, `search_for_community` (WebFinger and the guarded fetch, one attempt, no sleep); `/tag/<name>` | Ours |

`proxyUrl` is the standard's own answer to exactly this, and is what a C2S client looks for, so it is the endpoint.
The Recommendation does not say what is returned for an object the server holds a copy of; returning *this
server's* view of it (as the owner's reads show it, with the owner's addresses for its comments, posts and so on)
is what lets the client go on to read it, and is what Lemmy's and Mastodon's resolve do.

**Libraries:** none needed. The website's resolvers exist, behind the guarded fetch (`get_request`'s SSRF guard).

## 3. Options

- **A. `proxyUrl` resolving to this server's view, an owner tag read, and the existing search and directory for
  suggestions. Chosen.**
- **B. `proxyUrl` passing the remote document through unchanged.** The client would then hold an object whose
  comments, posts and state it cannot read through this server, and would show what this server may hide (a
  banned server's content, a blocked person).
- **C. `resolve=true` on the owner's search (R3).** Search is a listing of matches; one address is one object, and
  the standard already names the endpoint for it.

## 4. Decisions (the Owner, 2026-12-25)

1. People, communities, posts (and comments) and hashtags named in a post open in the app.
2. What this server does not hold yet is fetched by the server from its own server.
3. Suggestions of people and communities while writing are part of this stage.

Technical choices made while designing: `read:statuses`, the scope of the person, community and search reads, so no
client signs in again; a tag's posts newest first in numbered pages as the website's `/tag/<name>` New; the
suggestions reuse R3's people search and K4's directory unchanged.

4. One account may make at most 30 `proxyUrl` requests a minute (the Owner, 2026-12-25; the website's retrieve page
   has none). A request that misses makes at most two fetches of its address (as a post, then as an actor), as
   the website's search and retrieve page together would.

## 5. Behaviour

- **L1, the endpoint.** The owner's actor document's `endpoints` gains `proxyUrl`, `{actor}/proxy`.
- **L2, a resolve.** A POST to it, by its owner with a Bearer token covering `read:statuses`, with an
  `application/x-www-form-urlencoded` body whose `id` is an `https` URL of at most 2048 characters, answers with
  this server's view of what the URL names:
  - a post or comment: the `Create` the owner's reads list (`readers_create` with the owner), for a comment that of
    its post, with the comment's own id as `c2s:highlight`;
  - a person: the owner's person read's item (P2);
  - a community: the item the owner's community reads list (K3), with its posts address (K5).
  It looks first at what this server holds (a post or comment by its id, else a person or community by theirs; for
  one of this server's own addresses, by the route, as the website does), and only then fetches: as a post or
  comment through `resolve_remote_post_from_search`, else as an actor through the actor fetch, one attempt each
  with no sleep, through the guarded fetch. A person or community held as banned or deleted is never fetched again.
  An address held by another spelling (a Mastodon post's page address rather than its id) is fetched, and the
  fetch finds the copy held under the id it names.
- **L3, what it never answers.** Anything the owner's reads would not show them (a deleted, removed or banned
  object or actor; a banned or blocked server; a person or community the owner blocked; something hidden on this
  storefront; a private community the owner is not in; a local-only object of another community) answers 404 with
  `{"error": "not found"}`, the same answer as an address that names nothing, so the answer never tells which.
  Nothing on a banned server, or one not on the allowlist when the server federates only with those, is answered
  or fetched. It never fetches one of this server's own addresses (as the website, C4); an `http` URL, or one with
  credentials, a port other than 443, or a fragment, is refused (L4).
- **L4, refusals.** As the other owner reads: no or a bad token 401, another account's token or a missing scope
  403, a body without one `https` `id`, or over the length, 400; a GET 405; over 30 requests in a minute by the
  account, 429 with `Retry-After` (§4.4).
- **L5, a tag's posts.** The owner's actor names `tagPosts`, `{actor}/tag`. A GET of it with `name` (a hashtag's
  name without `#`, at most 100 characters, matched case-insensitively as the website does) by its owner with
  `read:statuses` is a collection of the posts with that tag the website's `/tag/<name>` shows the owner, newest
  first, in numbered pages (`page=N`, as T6), each listed as the owner's reads list a post (`readers_create`). A
  tag this server does not have is an empty collection, not a 404. Refusals as L4.
- **L6, suggestions.** No new read: a client suggests people from R3's `type=people` and communities from K4's
  directory `q`, both among what this server holds, nothing fetched.
- **L7, logged.** Each resolve is logged in the app's log with the account and the kind found (or "not found"),
  never the address or the token.

## 6. Tests

Each of L1–L7, with the fetch stubbed (respx), including: a held post by its id and by its `url`; a comment
answering its post with the highlight; a person and a community, held and fetched; each L3 case answering the same
404 and fetching nothing for this server's own address; each refusal; the tag read's pages, case, missing tag and
the owner's blocks; and the c2s-check's new reads.
