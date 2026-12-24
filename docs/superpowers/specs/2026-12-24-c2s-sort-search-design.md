# C2S stage 23: sorted community posts and comments, and search

**Status:** accepted design (the Owner's decisions and approval of 2026-12-24, §4); behaviour in §5.
**Date:** 2026-12-24. **Follows:** `2026-12-20-c2s-communities-read-design.md` (K5: a community's posts),
`2026-12-20-c2s-comments-read-design.md` (C2: a post's comments), `2026-12-21-c2s-timelines-read-design.md` (T5:
the joined communities' posts; T6: Tube's numbered pages) and `2026-12-23-c2s-profiles-design.md` (P2: a person).

## 1. The gap

A C2S client reads a community's posts and the joined communities' posts newest first only, and a post's comments
oldest first only; the website sorts both (Hot, Active, New, Old and Top over six periods for posts; Hot, Top, New
and Old for comments). A client can search the community directory (`q`), but not posts or people, which the
website's search finds among what this server holds.

## 2. Prior art (checked 2026-12-24)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §5.1 | An `OrderedCollection` is reverse chronological; nothing on other orders or on search | Recommendation |
| w3c/activitypub issue 376 | Relax "always reverse chronological" to the collections the spec defines | Open erratum |
| FEP-5bf0 | Sort and filter rules on collection views (SHACL paths, `fep:order`) | Draft |
| FEP-1985 | `orderType`: a collection says how it is ordered | Draft |
| FEP-6606 | Query parameters to filter a C2S client's collections | Draft |
| FEP-34c1 | A filter endpoint taking a TREE `FilterRequest` | Draft |
| FEP-f011 | Full-text search query syntax for ActivityPub | Withdrawn |
| Lemmy API, PieFed alpha API | `sort` on post and comment lists (`Hot`, `Active`, `New`, `Old`, `Top…`); `/search` with `q` and `type_` (`Posts`, `Comments`, `Communities`, `Users`) | Shipping, not C2S |
| Mastodon API (pyfedi serves it) | `GET /api/v2/search` with `q` and `type` (`accounts`, `statuses`, `hashtags`), `resolve` to fetch from other servers | Shipping, not C2S |
| pyfedi's own website | The sorts above (`community/routes.py`, `reads/replies.thread_replies`); search of posts (relevance first) and people (`search/routes.py`, `instance_people`), with no fetch from other servers | Ours |

No draft is settled enough to adopt, and none defines search; the choices below follow the website's own sorts and
words, as query parameters on the existing reads, which the reads name for a client to find (§5, R4).

**Libraries:** none needed. The website's sort orders, its posts search (`Post.search`) and its people search exist;
the alpha API's `get_post_list` and `get_search` show the same orders behind an API.

## 3. Options

- **A. A `sort` query parameter on the existing reads, numbered pages for a sorted read, and one new owner read,
  `search`. Chosen.** The reads a client has stay as they are when it sends no `sort`.
- **B. One collection per sort** (`posts/hot`, `posts/top_1w`, …). Eleven collections per community for a client to
  be told about, and the same again for the joined list.
- **C. The client uses the alpha API for these.** Two APIs and two kinds of identifier in one client.

## 4. Decisions (the Owner, 2026-12-24)

1. Posts sort as the website does: Hot, Active, New, Old, Top 12 hours, Top Day, Top Week, Top Month, Top Year and
   Top All Time (the website's Live is a live feed, not an order, and is left out).
2. The sorts apply to a community's posts and the joined communities' posts; the timelines stay newest first.
3. A client keeps the chosen sort per list (the client's matter); comments start from the owner's own comment sort
   setting on the website.
4. Search finds posts and people among what this server holds; nothing is fetched from other servers.

Technical choices made while designing (no policy values introduced): the website's sort names as the parameter's
values; a sorted read pages by number, as Tube's lists (T6), since a ranking moves between pages; `read:statuses`
for search (the scope the community, person and timeline reads already use), so no client needs to sign in again;
search's query at most 100 characters, as the directory's.

## 5. Behaviour

- **R1, sorted posts.** A GET of a community's posts (K5) or of the joined communities' posts (T5) with `sort` one
  of `hot`, `active`, `new`, `old`, `top_12h`, `top`, `top_1w`, `top_1m`, `top_1y` or `top_all` lists the posts the
  read lists today, in the order the shared post listing gives that sort (`reads.posts.post_listing`, which the
  alpha and Mastodon APIs read; Hot by its ranking, then time, as a community's page orders it, without the
  storefront's domain boost), pinned posts first as the website shows them, in numbered pages (`page`, from 1, at most `TUBE_LAST_PAGE`, of the read's usual size; another value
  is page 1), each page's `next` the following number while posts remain. Without `sort` the read is as before
  (newest first, `max_id`). Any other `sort` is refused (400, "unknown sort").
- **R2, sorted comments.** A GET of a post's comments (C2) with `sort` one of `hot`, `top`, `new` or `old` gives
  them depth first, each level in that order (`thread_replies`), paged as before. Without `sort` they are as before
  (each level oldest first). Any other `sort` is refused (400, "unknown sort").
- **R3, search.** A local person's actor document names `search` (`<actor id>/search`, `@type: @id` in the `c2s`
  namespace). A GET of it with the owner's token covering `read:statuses`, `q` (trimmed, at most 100 characters;
  empty gives an empty list) and `type` either `posts` or `people` gives an `OrderedCollection` in numbered pages:
  - `posts`: the posts the website's search finds for the owner among what this server holds (its filters for the
    owner: not deleted, published, not private, not local-only, the owner's hidden NSFW, NSFL, bots and reposters),
    the most relevant first, each as its `Create` as the timelines list them (T4), with stage 22's state;
  - `people`: the people the website's people search finds (local or known here, not deleted or banned, searchable),
    in its order, each as the `Person` the person read gives (P2), so a client can open their profile.
  Any other `type` is refused (400, "unknown type"). Nothing is fetched from another server. Anyone else's token, or
  none, is refused as the other owner reads refuse it; without the scope, 403 naming it.
- **R4, what a read takes.** The community posts read, the joined posts read and the comments read carry
  `sorts`: the values R1 or R2 takes, in the order above, and the comments read `defaultSort`: the owner's comment
  sort setting (`hot` when unset), as terms of stage 5's `c2s` namespace. A client offers sorting only where a read
  names `sorts`.
- **R5, secure mode.** The minimal actor document secure mode serves keeps `search`, and the search read is among
  the reads an owner's token may make unsigned (`BEARER_READ_ENDPOINTS`), as stage 22's saves since `27b403b76`.

## 6. Tests

R1 for each of the ten sorts on both reads, against the website's order for the same posts; numbered pages, their
`next`, the last page and an out-of-range page; no `sort` unchanged; an unknown `sort`. R2 for each of the four
sorts and depth first; no `sort` unchanged; an unknown `sort`. R3 for both types, relevance order, each filter, the
empty and the 101-character query, an unknown type, and the four refusals; that nothing is fetched (no outbound
request). R4's terms and `defaultSort` from the setting. R5 in secure mode, as `test_c2s_votes_boosts_saves`'s.
