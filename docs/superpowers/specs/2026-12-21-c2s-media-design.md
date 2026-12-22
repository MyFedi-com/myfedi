# C2S stage 17: pictures from this server, authors inline, unread counts, our own videos

**Status:** accepted design (the Owner, 2026-12-21); behaviour in §5.
**Date:** 2026-12-21. **Follows:** `2026-12-21-c2s-timelines-read-design.md` (stage 16, whose T7 `preview` this
generalises), `2026-12-19-c2s-inbox-read-design.md` (I4, how a read renders a post),
`2026-12-19-c2s-notifications-read-design.md` and `2026-12-20-c2s-messages-design.md` (the collections that get a
count).

## 1. The gap

A client that loads a picture from another server tells that server the reader's address. The C2S reads name such
pictures freely: a post's `image` and image `attachment`, a gallery's Documents and a message's pictures carry the
original's `source_url`, and an avatar or community icon falls back to it when this server holds no copy. Only Tube's
`preview` (T7) is limited to this server's copies. A client that refuses other servers' pictures, as it should, shows
almost none.

A post names its author by address alone (`attributedTo`), so a client must fetch the author's actor, from the
author's server, to show a name or picture. Neither the notifications nor the conversations say how many are unread,
so a client must page through both to show a count. And a video or episode uploaded here is offered as a link to its
page, not as the file this server already serves.

## 2. Prior art (checked 2026-12-21)

| Source | What it says or does | Status |
|---|---|---|
| ActivityStreams 2.0 §4 (`attributedTo`, `icon`, `image`) | Each may be a link or an embedded object. A reader must accept both. | Recommendation |
| Mastodon | Fetches remote media and avatars and serves them from the reader's own server; the API hands clients only those copies. Retention is an admin setting. | Shipping |
| Lemmy `image_mode` | `ProxyAllImages` (the default since 0.19.8) passes every image through the reader's server so readers "don't expose their IP", at a cost in bandwidth. | Shipping |
| Mastodon API `/api/v1/markers`, Lemmy `/api/v3/user/unread_count` | A count of what is unread, on its own route. | Shipping, not C2S |
| SWICG ActivityPub API | No count or media-proxy convention yet. | Open |

**Libraries:** none is needed. `File.poster_url()` already gives this server's copy of a picture or nothing, never a
video file; `unread_shown`, `notification_badge` and `unread_messages` already count what the website shows.

## 3. Options

- **A. One step over every C2S read: each picture becomes this server's copy or is left out. Chosen.** The
  federation renderer stays as other servers need it; the rule lives in one place and every read passes through it.
- **B. A media proxy route** (as Lemmy's). Serves pictures this server never copied, but sends this server to other
  servers on every view, costs bandwidth, and a copy exists for most pictures already.
- **C. Leave it to the client.** It cannot know which address is a copy.

For counts: **a number on the owner's own collections. Chosen.** The actor document is public and is read without
a token, so a count there would publish it; a new route would duplicate what the collections already know.

## 4. Decisions

The Owner, 2026-12-21 (the client's design): pictures, avatars and icons only from the account's own server; names and
pictures of people lead; counts on Notifications and Messages only; videos and episodes play from this server.
Copies of other servers' videos (fetched on first play; 480p at most, 500 MB a video; kept 7 days after the last play;
20 GB in all) are the next stage, with their own spec (§6).

Technical choices made while designing (no policy values introduced): the count's name `unreadItems` and the media
step live in stage 5's namespace until a standard names them; a count is not capped here (the client caps what it
shows).

## 5. Behaviour

- **M1, which answers.** M2 to M5 apply to what an owner reads with a token: the inbox, the eight timelines and Tube
  lists, the notifications, the community collections, a post's comments, the conversations and their messages. The
  outbox, the actor document, every page and everything sent to other servers are unchanged.
- **M2, pictures.** In those answers a picture's address is this server's copy (`File.poster_url()`), named on the
  owner's domain (as T7's `preview` is), or the picture is left out: a post's `image` loses the key; an `Image` or
  `Document` attachment (an image post, a gallery, a microblog Note, a message) is dropped from the list, the rest
  kept in order; `width`, `height` and `name` (the alt text) stay with a kept one. Link attachments are unchanged. T7's
  `preview` is unchanged. The rule fails closed (2026-12-21, after a security review): every attachment that is not
  a `Link` names a file, whatever its `type` or `mediaType` says (an address without an extension is guessed
  `application/octet-stream`); when they do not pair with the post's files, one is kept only when it is plainly our
  own media, and an entry that is no object is dropped. An object's `icon`, and the `icon`, `image` and `preview` of
  a kept attachment (an episode's cover art), become our copy of the post's picture or are removed.
- **M3, authors inline.** A post's or comment's `attributedTo`, and an `Announce`'s `actor`, become an embedded object:
  `type`, `id` (the address they were), `name` when set, `preferredUsername`, and `icon` under M2's rule (an `Image`
  with this server's copy of the avatar, else no `icon`). A deleted or unknown author stays an address.
- **M4, people and communities.** A conversation's `participants` and a community list's `Group`s keep their `icon`
  and `image` only as this server's copies, under M2's rule.
- **M5, our own videos and episodes.** A video or audio post whose file this server stores (an upload here, once
  ready) carries, besides its Link, a `Document` attachment: `mediaType` (`video/mp4` or the audio's type), `url` the
  file on the owner's domain, and `width`, `height` and `duration` when known. Other video posts are unchanged.
- **M6, counts.** The notifications collection's first document (no `page`) carries `unreadItems`: the number of
  unread notifications its pages list (replies, mentions, new followers and follow requests; those hidden on this
  domain left out, as `unread_shown` does). The conversations collection's carries `unreadItems`: the number of its
  conversations with an unread message (M-rules of the messages spec; hidden ones left out). Both are whole numbers,
  0 when none; their `@context` defines the term.
- **M7, who may read.** Unchanged: each collection's own rules (owner only, its scope, `Cache-Control: private,
  no-store`).

## 6. Not in this stage

Copies of other servers' videos (C2S stage 18, its own spec, with the Owner's values in §4); the HLS this server makes
for its uploads; captions and chapters; a picture proxy for pictures never copied; a count for the bells' new posts,
which the notifications collection does not list.
