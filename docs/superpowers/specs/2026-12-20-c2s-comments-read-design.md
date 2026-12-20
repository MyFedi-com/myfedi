# C2S stage 7: the owner reads a post's comments

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-20-c2s-communities-read-design.md` (stage 6, whose shape this repeats)
and `2026-12-19-c2s-inbox-read-design.md` (stage 2, whose rendering of a post or comment this reuses).

## 1. The gap

A C2S client lists posts (the owner's outbox, inbox, notifications and a community's posts), replies to them and
likes them, but cannot show a post's comments:

- A post's `replies` collection is a server-to-server route. Here it lists only a local post's open comments and
  refuses a post that stays on this server (local-only, or in a local-only or private community), and under secure
  mode an unsigned GET is refused.
- A remote post's `replies` lives on its own server, which the client has no credentials for, and holds what that
  server shows, not what this server holds, shows and lets the owner act on.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityStreams 2.0 vocabulary `replies` | A collection of the responses to an object. Says nothing of order, depth or who may read. | Recommendation |
| FEP-7888 (`context`) and FEP-f228 (backfilling conversations) | An object's `context` names a collection of the whole conversation, which a server can read without walking `inReplyTo` recursively; Mastodon is listed as implementing f228; this server already serves `/post/<id>/context` (S2S, ids only). | Drafts |
| Mastodon API `GET /api/v1/statuses/:id/context` (this server serves it) | Ancestors and descendants, descendants depth first, each level oldest first, leaving out what the viewer may not read with everything below it (`app/mastodon/timelines.py` `status_context`). | Shipping |
| Lemmy and PieFed client APIs (`comment/list` by `post_id`; PieFed's alpha `get_post_replies`) | A post's comments as a tree, sorted by hot, top, new or old. | Shipping, not C2S |
| ActivityPub §4.1 `endpoints.proxyUrl` | The client asks its server to fetch any remote object. A later stage (the Owner, stage 6). | In the spec, rarely built |

**Libraries:** none is needed. The thread as the web shows it to a signed-in viewer (`app/reads/replies.py`
`thread_replies`, `WHOLE_THREAD`, sort `old`; `reply_tree`), the "may the viewer open this post" gate
(`app/mastodon/readable.py` `readable`) and the rendering of a comment as a `Create` (`readers_create`, stage 2 I4)
all exist.

## 3. Options

- **A. The server's own view: the owner reads a post's thread with the token, as this server holds and shows it.
  Chosen.** Every comment listed is one the server knows, so the client can reply to it and like it through the
  outbox, and the server's rules (blocks, the owner's hide threshold and languages, local-only, followers-only,
  private communities) decide what is shown. It works for remote posts and for posts that stay here.
- **B. The post's public `replies`.** No server change, but no comments for posts that stay here, and often none for
  remote posts (another server, secure mode).
- **C. `proxyUrl`.** As stage 6: a later stage.

## 4. Decisions (the Owner, 2026-12-20)

1. **Approach:** option A.
2. **Layout:** threaded: each comment under the one it answers (the client indents by depth).
3. **Order:** oldest first, top level and within each thread.
4. **Acting:** reply to and like a comment, through the outbox as for posts (nothing new is written by this stage).

Technical choices made while designing (no policy values introduced): the thread is the one the Mastodon API's
context gives (§5 C3), so the two client APIs agree; its size bound is the web's (`WHOLE_THREAD`, 2000 comments);
pages are the outbox's size (50) and numbered as its pages are, since a thread has no keyset order; the new JSON-LD
term lives in stage 5's namespace.

## 5. Behaviour

- **C1, discovery.** Every post and comment an owner read lists (the owner's view of the outbox, the inbox,
  notifications, a community's posts) carries `comments` on its object: the address of C2 for the post it is, or
  belongs to (`<actor id>/posts/<post id>/comments`, the post's id on this server). The public view of the outbox
  carries none. The owner reads' `@context` defines `comments` (`@type: @id`) in stage 5's `c2s` namespace.
- **C2, the collection.** A GET of that address asking for ActivityStreams with the owner's usable token answers an
  `OrderedCollection` (`id`, `totalItems`, `first`); `?page=<n>` is page n, an `OrderedCollectionPage` (`id`,
  `partOf`, `totalItems`) of at most 50 items, `next` while more remain and `prev` after the first. `page` takes
  ASCII digits only (at most 15), 1 or more, else 400; a page past the last is empty. Each item is the `Create` of
  a comment rendered as the owner's other reads render it (stage 2 I4, with C1's `comments`), in thread order:
  depth first, each level oldest first, so every comment comes after the one it answers (its `inReplyTo`).
- **C3, which comments.** Those the Mastodon API's context lists for the owner: the post's thread as the web shows
  it to them (`thread_replies`, sort `old`, at most 2000: their blocks, bots when they ignore bots, their hide
  threshold unless they moderate the post, their languages, nothing hidden here), less deleted comments and those
  they may not view; a comment whose parent is left out is left out, with everything below it.
- **C4, which posts.** A post the owner may open (`readable`: not deleted, not hidden here, published, visible to
  them, not in a private community they do not belong to), local or remote. Any other id, or one that names no
  post, answers 404, as for one that does not exist.
- **C5, who may read.** As stage 6's K6, scope `read:statuses`: no Bearer token or an unusable one, 401
  `invalid_token`; the owner's token without the scope, 403 `insufficient_scope`; another person's token or an app's
  alone, 403, or under secure mode its own signature refusal. Secure mode lets a Bearer through to the route
  (`BEARER_READ_ENDPOINTS`). Every answer carries `Cache-Control: private, no-store` and `Vary: Accept,
  Authorization`; a browser is sent to the post's page.
- **C6, acting.** Replying to a comment (a `Create` whose object's `inReplyTo` is the comment's id) and liking or
  unliking it (`Like`, its `Undo`) stay the outbox's (stages 1 and 4).

## 6. Not in this stage

Ancestors of a comment (a client opens a comment's thread through its post); sorts other than oldest first; a
thread past 2000 comments; `proxyUrl`; marking which comments the owner liked (the `liked` collection says so).
