# C2S stage 29: feeds and topics, read, subscribed to and made

Status: design, for approval. Builds on the community reads (spec 2026-12-20-c2s-communities-read-design, K1–K7),
the outbox (2026-12-18-c2s-api-design) and the shared feed code (`app/shared/feed.py`).

## 1. The gap

A feed (PieFed's grouping of communities, federated as a `Feed` actor) and a topic (the admins' nested grouping of
communities, local to the server) can be browsed, read and, for feeds, subscribed to, made and edited on the website
and through the alpha API. A client of the C2S API can do none of it:

- no read lists the feeds or topics the server knows, or the feeds its owner made or subscribed to;
- no read gives a feed's or a topic's posts, though the shared listing reads both (`Listing(feed_id=…)`,
  `Listing(topic_id=…)`, `app/reads/posts.py`);
- the outbox's `Follow` takes only a community or a person (`_follow_target`), so a feed cannot be subscribed to;
- nothing in the outbox makes, edits or deletes a feed, or adds a community to one or takes it out.

## 2. Prior art (checked 2026-12-26)

| Source | What it says or does | Status |
|---|---|---|
| ActivityStreams 2.0 vocabulary | `Add` and `Remove` with `object` and `target` ("added the object to the target"); `Create`, `Update`, `Delete` of any object. | Recommendation |
| ActivityPub §6.2–6.5, §6.7–6.8 | The outbox's Create, Update, Delete; `Add` and `Remove` to a collection the actor may change. | Recommendation |
| PieFed, `docs/activitypub_examples/feeds.md` | A feed is an actor of type `Feed` (with inbox, outbox, `followers`, `following`, `moderators`); following it joins its communities; its owner's additions are announced to subscribers as `Add`/`Remove`. | Shipping, PieFed only |
| FEP index (codeberg.org/fediverse/fep, read 2026-12-26) | No FEP describes a feed or multi-community actor. A third-party page named "FEP-1d80" for it; the index has no such FEP. | None |
| Lemmy | Multi-communities are announced for a later Lemmy release (a user comment only); no Lemmy release federates them today. | Not shipping; nothing here relies on it |
| Alpha API (pyfedi serves it) | `GET /feed/list` (`mine_only`), `GET /feed`, `POST/PUT /feed`, `POST /feed/delete`, `PUT /feed/subscribe`; `GET /topic/list`. | Shipping, not C2S |

**Libraries:** none needed. The gates and writes exist: `feed_tree_public`, `feed_tree`, `feed_readable_by`,
`make_feed`, `edit_feed`, `may_edit_feed`, `delete_feed`, `join_feed`/`leave_feed`,
`_feed_add_community`/`_feed_remove_community` (`app/shared/feed.py`), `topic_tree` (`app/utils.py`).

## 3. Options

- **A. Owner reads and outbox activities with the existing vocabulary. Proposed.** Feeds and topics are listed as
  the community reads list communities (K1–K5); a feed is subscribed to with the outbox's `Follow`, made, edited and
  deleted with `Create`, `Update` and `Delete` of a `Feed`, and filled with `Add` and `Remove` of a community to it,
  each through the shared feed code the website uses.
- **B. A JSON endpoint beside the alpha API's.** Refused: the app speaks C2S only, and a second shape for the same
  data would drift.

## 4. Decisions (the Owner, 2026-12-26)

1. **Feeds:** read, subscribe, make and edit, and delete one's own, asking first.
2. **The feed form:** the core fields: title, address, description, communities, public, NSFW, NSFL. The icon and
   banner, the parent feed and its child posts, and the admins' "Add to main menu" stay on the website.
3. **Adding communities:** in the form, and also from a community ("Add to feed"); taken out from inside the feed.
4. **Topics:** browse and read; no notifications.
5. **Scopes:** the existing ones, so no new sign-in.

Technical choices made while designing (no policy values introduced): the page size is the outbox's (50); the JSON-LD
terms use stage 5's namespace; lists are ordered as the website orders them. **For approval:** the scope of each
write: `write:follows` for subscribing (as joining a community), and `write:statuses` for making, editing, deleting
and filling a feed (the scope the outbox's other writes of the owner's own objects use).

## 5. Behaviour

- **G1, discovery.** A local person's actor document names `feeds` (`<actor id>/feeds/own`, the feeds they made or
  subscribed to), `feedDirectory` (`<actor id>/feeds/all`, the feeds this server lists) and `topics`
  (`<actor id>/topics`), in `streams` too; secure mode's minimal document keeps the three addresses. Its `@context`
  defines the three, `subscribed`, `owned`, `public` and `nsfl` (`xsd:boolean`), `children`, and the type `Feed`
  (PieFed's S2S documents use the name without defining it); `communities` is K1's.
- **G2, a feed as an item.** A `Feed` object: `id` (its actor id, as S2S names it), `preferredUsername` (its name),
  `name` (its title), `summary` (its description as HTML, when it has one), `icon` (when it has one), `url` (its
  page), `sensitive` (NSFW, as G8 writes it), `nsfl`, `public`, `posts` (G4's address for it), `subscribed` and `owned`
  (the owner made it, or may edit it by `may_edit_feed`), and `communities` (K1's term), the `Group` items (K2's
  shape) of its communities the owner may see (K4's gates).
- **G3, the lists.** `feeds`: every feed the owner made or subscribed to (the alpha API's `mine_only` lists only
  the ones they made), by title then id. `feedDirectory`: the feeds the website's feed list shows the owner
  (`feed_tree_public` for the owner's domain, signed in), by title then id. Both: K3's collection and page shape, at
  most 50 items a page, `next` while more remain; scope `read:follows`.
- **G4, a feed's posts.** `<actor id>/feeds/<feed id>` is the feed's posts as the website shows them to the owner
  (`Listing(feed_id=…)`), K5's shape and paging, newest first; a feed the owner may not read (`feed_readable_by`) or
  an id that names none answers 404. Scope `read:statuses`.
- **G5, the topics.** `topics` answers an `OrderedCollection` of the topic tree (`topic_tree`), each topic an item
  with `id` (G6's address), `name`, `preferredUsername` (its machine name), `communities` (K2 items of its
  communities the owner may see) and `children` (its sub-topics, the same shape). One page; scope `read:follows`.
- **G6, a topic's posts.** `<actor id>/topics/<topic id>` is the topic's posts as the website shows them
  (`Listing(topic_id=…)`, its sub-topics' posts when the topic says so), K5's shape and paging; an id that names
  none answers 404. Scope `read:statuses`.
- **G7, subscribing.** The outbox's `Follow` of a `Feed`'s id subscribes the owner as the website's Subscribe does
  (`join_feed`: a membership, and its communities joined when the owner's setting says so); `Undo` of it unsubscribes
  (`leave_feed`; one not subscribed changes nothing, and the feed's maker is refused, 422 "You cannot leave
  your own feed", as the website refuses it). `subscribe_feed` is the feed's notification bell, not this. A feed the owner may not read, or an id naming none,
  answers as any unknown object does (422 `unknown object`, the outbox's §2.4). Scope `write:follows`.
- **G8, making a feed.** A `Create` of a `Feed` (or a bare `Feed`, wrapped as a bare post is) makes one through
  `make_feed`: `name` its title (required), `preferredUsername` its address, `summary` its description (Markdown in
  `source`, as posts take it), `public`, `sensitive` NSFW, `nsfl`, and `communities` the ids of its communities
  (at least one, each one the owner may see, else 422 `unknown object`); `public` is on unless the object says
  otherwise, and the address is the title's when none is given. The fields the app does not offer take the website's
  defaults (no icon, banner or parent; not on the main menu). The shared code's refusals answer 400 with its message
  (a taken address, no title, no community), nothing kept; the logged `Create` names the feed (`type`, `id`, `name`,
  `preferredUsername`, `url`, `posts`), whose full item a read of `feeds` gives (G2). Scope `write:statuses`.
- **G9, editing.** An `Update` of a `Feed` the owner may edit (`may_edit_feed`) changes the fields G8 takes, through
  `edit_feed`; a field left out keeps its value; another person's feed answers 403. Scope `write:statuses`.
- **G10, deleting.** A `Delete` of a feed the owner made deletes it through `delete_feed` (subscribers elsewhere told,
  as the website does); another's answers 403. Scope `write:statuses`.
- **G11, filling.** An `Add` with `object` a community's id and `target` a feed the owner may edit puts it in the
  feed; a `Remove` takes it out (the shared add and remove, announced to subscribers as the website's are). A
  community the owner may not see answers 422 `unknown object`, as G7; one already in (or not in) changes nothing and answers 200. Scope
  `write:statuses`.
- **G12, who may read and write.** As K6 for the reads; the writes as the outbox's other activities (stage 1).

## 6. Not in this stage

A feed's icon and banner, parent feed and child posts, the main-menu option, copying a feed, a feed's notification
bell, topic notifications, and suggesting a topic.

## 7. Tests

Every row above with its refusals: the reads' shapes, order, paging and gates (a private feed of another person, a
hidden community inside a feed, NSFW settings); the outbox's Follow, Undo, Create, Update, Delete, Add and Remove of
feeds through the shared code, each refusal, and that the website's own feed routes still behave as before; the
golden actor documents for the new terms; 100% coverage of the new module.

## Amendment: the own list's address (2026-12-26)

The website already serves `<actor id>/feeds`: the page of a person's public feeds. A route at the same address took
that page away. The owner's own list therefore lives at `<actor id>/feeds/own`, beside `feeds/all` and
`feeds/<id>`, neither of which the website uses. Clients find every address in the actor document (G1), so nothing
depends on the path.

## Amendment: limits and errors (2026-12-26, security review)

- A title is at most 256 characters, the width of its column. An address is at most 50, as the website's edit form
  and `feed_machine_name` keep it. A longer one is refused with 400 before anything is written, so the database
  never sees it.
- Only the shared code's own refusals are told to the client: plain `Exception`s, as the alpha API reads them, at
  400. Any other error goes to the outbox's `failure`: a logged 500, "Something went wrong", that names nothing (a
  database error would carry its SQL).

## Amendment: the description's Markdown (2026-12-26, the app's feed form)

A feed item with a description carries `source` (`{"content": <the Markdown>, "mediaType": "text/markdown"}`) beside
`summary` (the HTML), as a post does, so that an editor starts from what was written rather than from the HTML.

`sensitive` is the feed's NSFW alone, the field G8 and G9 write, and `nsfl` its NSFL. It was NSFW or NSFL, but then an
editor could not tell the two apart: a feed marked NSFL only would show NSFW too, and saving could set it. A client
labels a feed sensitive when either is true.
