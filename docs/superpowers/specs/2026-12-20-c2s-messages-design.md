# C2S stage 11: the owner's direct messages

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-18-c2s-api-design.md` (sending a direct message),
`2026-12-20-c2s-edit-design.md` (editing one), `2026-12-20-c2s-communities-read-design.md` (whose collections this
repeats) and `2026-12-20-c2s-notifications-read-state-design.md` (whose `Read` this extends).

## 1. The gap

A C2S client can send and edit its owner's direct messages, but not list or read any, mark them read, delete one, or
answer a message request. The outbox and inbox leave them out, since a direct message is a chat message here and not
a post.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) | A direct message is an object addressed to people only; it arrives in the inbox. No collection of messages or conversations. | Recommendation |
| SWICG ActivityPub API task force | No user story about direct messages or conversations found in its issues. | Nothing found |
| Messaging Layer Security in ActivityPub (SWICG draft, revised 2026-07-28) | An actor's `messages`, an `OrderedCollection` of the MLS activities it received, newest first; an object's `conversation`, an `OrderedCollection` of its group's messages. Both are defined for MLS-encrypted messages only. | Draft |
| FEP-7888, FEP-f228 (`context`) | An object's `context` may be a collection of its conversation. About public threads; nothing lists a person's own. | Draft FEPs |
| Mastodon API (served here, `app/mastodon/chats.py`) | `GET /api/v1/conversations`: conversations, newest first, with the other people, the last message and `unread`. Scope `read:statuses`. | Shipping |
| Pixelfed's direct messages (served here, `app/mastodon/direct.py`) | Conversations with messages, read, accept a request, hide. | Shipping |

**Libraries:** none is needed. The list (`listed_conversations`), who may read (`_in`, `readable_chat`), marking read
(`mark_read`), a member's own state (`app.chat.membership`) and the delete task all exist.

## 3. Options

- **A. A collection of conversations, each a collection of its messages. Chosen.** What the website and the Mastodon
  API list; opening an old conversation is one request.
- **B. One flat collection of messages**, as the MLS draft's `messages`. A client must group them itself, and an old
  conversation may be many pages down. The draft's terms mean encrypted messages, so they could not be reused as is.

## 4. Decisions (the Owner, 2026-12-20)

1. **Shape:** option A.
2. **Scope:** `read:statuses`, as the Mastodon API's conversations here; a token with it can read them already.
3. **Read:** a client marks a conversation's messages read when its owner opens it.
4. **Actions:** start a conversation from a post, edit and delete own messages, accept or hide a message request.

Technical choices recorded here: the writes take `write:statuses`, as every outbox write that is not a vote or a
follow; the page size is the outbox's; accepting is an `Accept` and hiding an `Ignore` ("the actor is ignoring the
object"), both ActivityStreams types; the new terms use stage 5's namespace.

## 5. Behaviour

- **M1, discovery.** A local person's actor document names `conversations`, `<actor id>/conversations`, and lists it
  in `streams`; secure mode's minimal document keeps it. The `c2s` terms gain `conversations`, `message` (`@type:
  @id`), `participants`, `latest` and `request` (`xsd:boolean`).
- **M2, the list.** A GET of `conversations` answers an `OrderedCollection` (`id`, `first`), and `?page=true` an
  `OrderedCollectionPage` (`id`, `partOf`, `next` while more remain, `?page=true&max_id=<conversation id>`), the
  newest activity first. It holds what the Mastodon API's list holds: conversations the owner is in, not hidden by
  them or here, holding a message; message requests included.
- **M3, a conversation as an item.** An `OrderedCollection`: `id` (`<conversations>/<n>`), `first` (M4), `participants`
  (each other person: `type`, `id`, `preferredUsername`, `name`, `url`, and `icon` when they have one), `latest` (its
  last message, as M5), `unread: true` when a message to the owner is unread, `request: true` while it is a request
  of the owner's.
- **M4, its messages.** A GET of a conversation's `id` answers M3's document with `@context`; `?page=true` its
  messages, newest first, `next` by `max_id=<message id>`. Deleted messages are left out. A conversation the owner is
  not in, that is hidden here, or that does not exist is 404.
- **M5, a message as an item.** A `Create`: `actor` the sender, `to` the recipient, `published`, `object` a `Note`
  (`id`, `attributedTo`, `to`, `content`, `published`, `attachment` for pictures), with `source` (Markdown) on the
  owner's own, `message` (`<conversation id>#<message id>`, its read position), and `unread: true` on one to the
  owner not yet read. The `Create` has no `id`: none was kept for it.
- **M6, with a person.** `<conversations>?page=true&with=<actor id>` holds the owner's conversation with that person,
  or nothing. It includes one the owner hid, since they asked for it. It has no `next`.
- **M7, who may read.** As the other owner reads (K6), with `read:statuses`; every answer is `private, no-store`. A
  browser is sent to the website's chat.
- **M8, Read.** An outbox `Read` whose object is a message's read position marks read the messages to the owner in
  that conversation up to it, with their notifications. Answered and logged as stage 8's R4. A position in no
  conversation of the owner's, or naming no message of that conversation, is 422 `unknown object`.
- **M9, Accept and Ignore.** An `Accept` of a conversation's `id` makes a request an ordinary conversation; an
  `Ignore` hides the conversation until its next message. Either may be repeated. Both stay on this server, logged
  without addressing. Any other object is 422 `unknown object`; an `Undo` of either is `unsupported activity`.
- **M10, Delete.** A `Delete` of one of the owner's own direct messages deletes it and tells the recipient's server,
  as the website does. The logged activity is addressed to the recipient alone, whatever the client sent. Another
  person's message is 422 `unknown object`.

## 6. Not in this stage

Sending pictures; group conversations; muting or leaving a conversation; reporting a message; push delivery.
