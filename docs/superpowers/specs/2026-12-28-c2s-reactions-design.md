# C2S stage 33: emoji reactions

Status: approved by the Owner, 2026-12-28 ("continue", after the approval request for both designs, server first; E2's emoji check, E3, E5 and E6 as proposed). Server part of the client's stage 33; the client design is the client's own
`spec/designs/2026-12-28-reactions-design.md`.

## 1. The gap

On the website a member reacts to a post or comment with an emoji (`/post/<id>/emoji_set`,
`/comment/<id>/emoji_set`), from a picker of 24 popular Unicode emoji, their favourites (`UserFavouriteEmoji`, at
most 20) and a search that also finds custom emoji (`search_emoji`). A reaction is the member's upvote carrying the
emoji (`PostVote.emoji`, `PostReplyVote.emoji`): one a member per item; another emoji replaces it; undoing the upvote
takes it away. Each item keeps the reactions so far in `emoji_reactions` (`update_reaction_cache`), and the reaction
federates as a `Like` with the emoji in `content` (`send_vote`).

The C2S API has none of it. A read item carries no reactions; a `Like` with `content` becomes a plain upvote, and on
an item already upvoted changes nothing (`_vote` is idempotent), so its emoji is never set; nothing lists the
favourites or searches emoji as JSON (the picker routes answer HTML).

## 2. Prior art (checked 2026-12-28)

- **FEP-c0e0 (emoji reactions, draft):** an `EmojiReact` activity (LitePub's term) with the emoji in `content`; a
  custom emoji also carries a `tag` with one `Emoji` object (FEP-9098) whose `name` is the `:token:`; taken back by
  an `Undo`. An object may list its reactions as `emojiReactions` (Fedibird's term). Misskey sends a `Like` with the
  emoji instead (one reaction a member per post); the FEP's discussion notes the two coexist. This server already
  takes both (`process_upvote`, `undo_reaction`) and sends the `Like` form.
- **Pleroma/Akkoma's API:** `PUT` and `DELETE /api/v1/pleroma/statuses/:id/reactions/:emoji` (a Unicode RGI emoji or
  a regional indicator, or a custom one's name); `GET …/reactions` lists `{name, count, me, accounts}` per emoji.
- **Mastodon:** no reactions on statuses (only on announcements); `GET /api/v1/custom_emojis` lists the server's own
  custom emoji, which this server also serves (`app/mastodon/extras.py`).
- **This server's REST API:** `POST /api/alpha/post/like` and `/comment/like` take `emoji` with the score;
  `emoji_reactions` on a post or comment is the cache as stored (`url`, `token`, `authors`, `count`).

Taken from them: the `Like` with `content` this server already sends (one way in, the way peers already speak); a
reader's view of each item's reactions with "me" (Pleroma's `me`), but without the accounts (S2).

## 3. Options

1. **A `Like` with the emoji in `content`** (chosen): what this server sends peers; the outbox learns one field.
2. **Also `EmojiReact`:** FEP-c0e0's type; a second way to do the same act.
3. **A Pleroma-style REST route:** another API; the client speaks C2S only.

## 4. Decisions (the Owner, 2026-12-28)

- Stage 33 is emoji reactions, over making a community and the rest of moderation.
- A client reacts with a `Like` carrying the emoji in `content` (and a custom emoji's `tag`); no `EmojiReact` in the
  outbox.
- The picker offers what the website's does: the popular Unicode emoji, the member's favourites and a search that
  finds custom emoji. The server gains a C2S read for them.
- Taking back a reaction takes back the upvote it rides on, as on the website; the server's vote storage is
  unchanged.
- A C2S reaction is always an upvote; a `Dislike` with `content` is refused. The older website and REST routes that
  allow an emoji on a downvote stay as they are.

## 5. Behaviour

### E1. Reading an item's reactions

- `reader_state` (what the owner may do with an item and has done) gains `reactions` and `reacted`, so they reach
  every C2S read item and nothing peers fetch changes:
  - `reactions`: the item's `emoji_reactions`, most first, each `{"emoji": token, "count": n}` plus `"icon": url`
    for a custom emoji with an `https` image; an item with none gives `[]`. The cache's `authors` are bare user
    names, ambiguous across servers, so they are left out (section 7).
  - `reacted`: the owner's own emoji on the item (their vote's `emoji`), absent when they have none.
- `reactable`: true when the owner may react here: `can_upvote` (banned users, bots, members banned from the
  community, gone communities, `ban_votes`), as the website's picker shows only then (`can_react`).

### E2. Reacting

- A `Like` in the outbox with `content` a string reacts: it is the owner's upvote carrying that emoji, through the
  shared `vote_for_post` / `vote_for_reply` with `emoji`, so the website's rules, quota, cache and federation apply:
  - No vote yet: an upvote with the emoji. A plain upvote already: the emoji is set (no Undo is sent, as the
    website). Another emoji already: replaced. The same emoji: nothing changes (as a repeated `Like` does now).
  - A downvote: becomes the upvote with the emoji, as on the website.
- The emoji (proposed: the Owner, to approve with this design): either **one Unicode emoji** (one RGI emoji sequence
  or a regional-indicator pair, as Pleroma takes; checked with the `emoji` package, latest release, a new
  dependency: *To verify* its version when building) or **a custom `:token:`** that an `Emoji` row of this server
  holds with an `https` image the admin's `emoji_filter` allows. Anything else, or longer than `EMOJI_MAX_LENGTH`
  (50): 400 "Not an emoji this server knows". The website accepts any string up to 50; it is not changed here.
- A `tag` on the `Like` is not needed and is ignored: the token names the emoji, and the image is the server's (as
  `reaction_rows` picks it).
- A `Like` with no `content` is the plain like it is today (a reaction already there stays).
- A `Dislike` with `content`: 400 "A reaction is an upvote".
- Scope: `write:favourites`, as a `Like`'s. Answer: 201 with the activity, as a `Like`'s.

### E3. Taking a reaction back

- The `Undo` of the `Like` (`_unvote`) takes back the vote, emoji and all, as now. Its federation is the shared
  code's: the `Undo` of the `Like` with its `content`.
- **Found:** a vote that is taken back without an emoji named (the website's upvote clicked again, the C2S `Undo`)
  deletes an emoji-carrying vote but does not rebuild `emoji_reactions` (`Post.vote` and `PostReply.vote` rebuild only
  when the new emoji is set), so the reaction stays shown. Fixed in the models: the cache is rebuilt whenever the vote
  removed or changed carried an emoji. The inbound `Undo` already rebuilds it.

### E4. The picker

- Every local actor names `reactionEmoji`, `{actor}/emoji`, in its full and minimal documents (as `settings`), and
  the route is in `BEARER_READ_ENDPOINTS`; the read refuses everyone but the owner, as the other owner reads (401, 403,
  410, 404 as `local_actor_user`), under `read:favourites`. `Cache-Control: private, no-store`.
- `GET {actor}/emoji` answers `{"popular": [24 Unicode emoji], "favourites": [{"emoji": ":token:", "icon": url},
  …], "search": "{actor}/emoji?q={query}"}`. `popular` is the website's list, moved from the template into one
  Python constant both use, so they never differ. `favourites` are the owner's, in their order (`favourite_emoji`).
- `GET {actor}/emoji?q=…` answers `{"results": [{"emoji", "icon"}, …]}` from `search_emoji` (at most 48, ranked and
  filtered as the website's search), the query cut to the website's `QUERY_MAX` and an empty one finding nothing, as
  the website's `_query`; limited as the website's search (120 a minute, the same key, so the two share it).
- Choosing favourites stays on the website's emoji settings page (`/user/settings/emoji`); the settings document's
  `accountPages` gains `emoji`, that page's address, so the client can open it.
- **Amendment (2026-12-28, found while building the client's rows):** the client does not keep the settings document
  (it loads it when Settings opens), so the picker document also names the page, as `favouritesPage`.

### E5. Federation

- Unchanged for a Unicode emoji: the shared code's `Like` with `content`.
- **Found:** a custom emoji's `Like` carries no `tag`, so a peer that does not already hold the emoji shows the bare
  `:token:` (FEP-c0e0 says a custom reaction carries its `Emoji`). Proposed fix: `send_vote` adds the `tag` with the
  `Emoji` object (`name`, `icon`, `id`) for a custom token this server holds with an image, for the website's
  reactions too.

### E6. Found on the website

- The classic interface marks a reaction as the member's own by comparing `lemmy_link()` with the cache's bare user
  names, which never match a local member's; it uses the user name, as the modern interface does.

## 6. Tests

`tests/test_c2s_reactions.py`: E1's fields for each state (none, plain upvote, own reaction, others', custom with and
without an image, filtered) on posts and comments, `reactable` for each refusal; E2's paths (new, over a plain
upvote, replace, repeat, over a downvote), each refusal (not an emoji, too long, unknown or filtered token, Dislike
with content, not reactable), the quota, and the federation sent (content, and E5's tag); E3's Undo and the rebuilt
cache, for the website's toggle too; E4's reads, refusals, the search's limits and the rate limit, the minimal actor
under secure mode, the shared popular list; E6. Coverage 100% for the new and changed code.

## 7. Not in this stage

Who reacted (the cache's names are not addresses; a later stage could store and serve actor ids), several reactions
a member per item, reactions on downvotes, choosing favourites in the client, `EmojiReact` in the outbox, and
`emojiReactions` on the documents peers fetch.
