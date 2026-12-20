# C2S: the owner's outbox lists their local-only posts and comments

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-18-c2s-api-design.md` §3 (the owner's outbox),
`2026-12-19-c2s-inbox-read-design.md` I4 and I6 (`readers_create`, comments under followers-only posts) and
`2026-12-20-c2s-communities-read-design.md` (a client posts into a community, local-only ones included).

## 1. The gap

`user_outbox_rows` leaves out every local-only object, also in the view its owner reads with a token: a post or
comment stamped `local_only` (`content_local_only`: in a local-only community, a private microblog post, anything by
an account whose domain does not federate, or under a local-only parent), and anything in a local-only or private
community. The public view must leave them out: it is what other servers fetch, and `post_to_page` addresses an open
object to Public. But the owner's view leaves them out too, so a C2S client never lists what its owner wrote there:
a member of a domain that does not federate sees none of their own posts, and a post just made into a local-only
community disappears from the client's list of its owner's posts.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §5.1 outbox, §5.6 public addressing | The outbox lists what its actor published; a client may see more than an unauthenticated reader. An object not addressed to `as:Public` is not public. | Recommendation |
| Mastodon forks (glitch-soc, Hometown), Misskey and forks, GoToSocial | Each marks "do not federate" with its own flag, separate from who on the server may see the post; no shared property. | Shipping, incompatible |
| FeatherPub FEP draft ("Local" marker) | Proposes an object marker meaning "do not federate"; notes the existing modes are not compatible. | Draft, status unconfirmed |
| FEP-9f9f (collections) | A collection usually has no audience of its own; access control goes by each item's audience. | Draft |

No shared vocabulary says "on this server only", so this design adds none: the owner's view addresses each such
object to its own audience and never to Public, which is what ActivityPub already defines as "not public".

## 3. Who may see what

The owner's view is answered only to its owner's token (`c2s.reads_own_outbox`, scope `read:statuses`), as
`private, no-store` and varying on `Authorization`; nothing in it is cached or federated. Each object listed was
written by the owner. The rule (the Owner, 2026-12-20): an object is listed only where that leaks nothing to an
audience it was not meant for, so no client may take it for a public object, and nothing may tell the owner more
than the site would show them now.

## 4. Decisions (the Owner, 2026-12-20)

1. The owner's outbox lists their local-only objects only if it leaks nothing to unintended audiences (§3).
2. All of the owner's own local-only posts: in local-only and private communities, private microblog posts, and
   those of an account on a domain that does not federate.
3. Their comments too, only under a post they can still open.

## 5. Behaviour

| Row | Behaviour |
|---|---|
| L1 | The owner's view of their outbox (a token of theirs with `read:statuses`) also lists their posts and comments that the public view leaves out for being local-only: stamped `local_only`, under a post stamped so, or in a local-only or private community. The public view, its count and every server-to-server answer are unchanged. |
| L2 | Such an object keeps the outbox's other gates: not deleted, not under review, its community not banned, and its visibility as the owner's view already allows (public, or followers-only per §3 of the API design and I6). It is left out when this storefront hides it from a signed-in reader (`hidden_here`: a local-only domain's object off that domain); and, in a private community, unless its owner is still a member who is not banned there. A comment is listed only under a post that passes the same tests and that its owner can open (I6). |
| L3 | Every owner read rendered by `readers_create` (the outbox, the inbox, a community's posts) addresses an open object that stays on this server (stamped `local_only`, under a post stamped so, or in a local-only or private community) to its community alone: `to` that community, `cc` empty, no `searchableBy`, its `audience` the community, and only its author approving a quote (`interactionPolicy`, as for a followers-only object); so its Create is addressed the same and names no Public (`create_activity_of`). A followers-only one stays addressed as it was pushed (I4). |
| L4 | The owner's view answers `private, no-store`, `Vary: Accept, Authorization`, as before; a request without the owner's token gets the public view, without these objects. |
