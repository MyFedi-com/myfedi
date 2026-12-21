# C2S stage 12: blocking people and reporting

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-18-c2s-api-design.md` (the outbox) and
`2026-12-19-c2s-following-read-design.md` (an owner's collection of actors).

## 1. The gap

A C2S client can neither block a person nor report anything, though the website, the alpha API and the Mastodon API
can do both. App stores ask for both of an app that shows what its members write.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub §6.9 (W3C Recommendation, 2018) | A client posts a `Block` whose `object` is an actor. The server should keep the blocked person from interacting with what the actor posts, and should not deliver the `Block` to its object. (Read in summary, not quoted.) | Recommendation |
| ActivityStreams vocabulary, `Flag` | "Flagging is defined in the sense common to many social platforms as reporting content as being inappropriate". ActivityPub itself gives it no client-to-server meaning. | Recommendation |
| FEP-c648, Blocked Collection | An actor's `blocked`, an `OrderedCollection` of the actors it blocks, and `blocks`, of its `Block` activities. "Very sensitive": they should not be readable by any actor but their owner. An `Undo` takes one out. | Draft |
| FEP-070c, Block synchronization across servers | Between servers, not from a client. | Draft |
| FEPs on `Flag` or reports | None by title. | Nothing found |
| Mastodon API (served here) | `POST /api/v1/reports` (`write:reports`), with `forward`; `POST /api/v1/accounts/:id/block` (`write:blocks`); `GET /api/v1/blocks` (`read:blocks`). | Shipping |
| Mastodon, Lemmy, PeerTube between servers | A `Flag` whose reason is in `content` or `summary`. | Shipping |
| Apple App Review Guidelines 1.2; Google Play's User Generated Content policy | An app with members' content needs a way to report content and people, and to block people. | In force |

## 3. Options

- **Blocked list:** FEP-c648's `blocked` (chosen: actors are what a client lists and unblocks), its `blocks`, or both.
- **Whose server hears a report:** a flag of our own, as Mastodon's `forward`, or the report's addressing (chosen:
  who an activity goes to is what addressing means).
- **Reasons:** a term of our own for a list, or text in `summary` with the note in `content` (chosen: what this
  server and its peers already send in a `Flag`).

## 4. Decisions (the Owner, 2026-12-20)

- Reports of posts and comments, conversations, people and communities.
- The website's reasons, with an optional note.
- Whether the reported person's server is told is asked, and on unless turned off.
- The blocked people are listed in the app, with a way to unblock each.

## 5. Behaviour

- **B1, discovery.** A local person's actor document names `blocked`, `<actor id>/blocked`, in secure mode's minimal
  document too, under FEP-c648's term. It is an address only, and is not in `streams`.
- **B2, the list.** A GET of `blocked` answers an `OrderedCollection` (`id`, `first`), and `?page=true` an
  `OrderedCollectionPage` of the people the owner blocks, the latest block first, each as M3's participants are
  (`id`, `type`, `name`, `preferredUsername`, `url`, `icon`), with `next` when more remain. People deleted or hidden
  here are left out; a banned one is listed. Its owner alone reads it, with `read:blocks`; every answer is
  `private, no-store`. A browser goes to the website's settings.
- **B3, Block.** An outbox `Block` whose object is a person blocks them, as the website does. Scope `write:blocks`.
  Blocking someone already blocked changes nothing. Admins and staff cannot be blocked (403). It is logged without
  addressing, so nobody is served it, and it is never delivered.
- **B4, Undo.** An `Undo` of a `Block`, embedded or by its id, unblocks a person B2 lists, one banned since included.
- **B5, Flag.** An outbox `Flag` whose object is one post or comment the owner may read, a person, a community, or one
  of the owner's conversations (its M3 `id`) makes the report the website makes, to the same moderators or
  administrators. Scope `write:reports`. Anything else, the owner included, is `unknown object`. A person the
  moderators already assessed is answered the same and makes no report. It is logged without addressing.
- **B6, reasons.** `summary` holds the reasons and is required; `content` is an optional note of at most 255
  characters. Both are read as text. Reasons past 255 characters are cut, as the website cuts them.
- **B7, their server.** The reported person's server is told only when the `Flag` is addressed to that person: a
  post's or comment's author, the other person of a conversation, or the person reported. A post's or comment's
  remote moderators elsewhere are told either way, as from the website. A community's server is never told.

Two gaps in the shared code are closed with it:

- The website's report of a person offered to tell their server and did nothing. It now sends a `Flag` naming the
  person; so do the Mastodon API's `forward` and B7.
- A comment reported through an API as "Minor abuse or sexualization" did not alert the administrators, as a post
  did. It does now.

## 6. Not in this stage

Muting; blocking a community, a domain or a server; the list of one's own reports; several things in one report;
telling a community's server of a report on it (the website offers it and does nothing).
