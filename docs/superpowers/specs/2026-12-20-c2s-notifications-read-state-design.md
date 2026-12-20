# C2S stage 8: the owner marks their notifications read

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-19-c2s-notifications-read-design.md` (stage 5, the read-only
notifications collection, whose decision 3 left marking read to the web) and `2026-12-18-c2s-api-design.md` (the
outbox POST this adds an activity to).

## 1. The gap

A C2S client lists the owner's notifications with `unread: true` on the ones not yet read, but cannot mark any of
them read: they stay unread until the owner opens the web's notifications page. A client that shows "New" on them
shows it on every visit.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) | No read state. Issue w3c/activitypub#353 ("Mark posts as read?") asks for it; nothing was specified. | Recommendation |
| ActivityStreams 2.0 Vocabulary | Defines the activity type `Read`: the actor has read the object. | Recommendation |
| FEP-34ec, Notification Collection Endpoint | A read notification is removed from its collection; batch removal through FEP-db70 (`RemoveAll`). Disputed on SocialHub; no implementation found (stage 5 §2). | Draft FEP |
| SocialHub "NextGen ActivityPub Social API" thread | Discusses "mark as read" for the inbox; FEP-c4ad is mentioned and criticised there. Nothing settled. | Discussion |
| Mastodon markers API (`POST /api/v1/markers`, since 3.0) | One read position per timeline: `notifications[last_read_id]`, "read up to here". Scope `write:statuses` to set it. Friendica and Pleroma implement it. | Implemented |
| Lemmy, PieFed alpha API (`/user/notification_state`, `/user/mark_all_notifications_read`) | One notification, or all at once. | Implemented |

**Libraries:** none is needed. The rows and their `read` flag exist, and the outbox POST (stage 1) has the
handler table an activity is added to.

## 3. Options

- **A. An outbox `Read` naming a read position. Chosen.** The vocabulary's own activity, posted like Like and
  Follow. Its object is the address of the newest notification the client showed; everything up to it is read, as
  Mastodon's marker. One request, and a notification that arrived after the client's read stays unread.
- **B. A `Read` of each item.** One request per item, or a list as the object; reply and mention items carry the id
  of their `Create`, which several notifications may share, so the server would have to map them back.
- **C. A separate endpoint, as Mastodon's markers.** Outside the outbox; a client needs a second, non-standard way to
  write.

## 4. Decisions (the Owner, 2026-12-20)

1. **When:** the client marks notifications read when the owner sees them (its Notifications tab); the server only
   needs "read up to here" (option A). A "Mark all read" button or per-item marking were not chosen.
2. **Wire format:** an outbox `Read` (option A), staying on this server: never delivered to another.

The scope is `write:statuses`, the one Mastodon's markers ask for, which C2S clients already hold; no new scope or
consent (a technical choice made with the design, recorded here).

## 5. Behaviour

- **R1, the read position.** Each item of the notifications collection (N4) also names `notification`, the address
  `<notifications>#<id>` of the notification row it shows: for a Follow the same as its `id`, for a reply or mention
  alongside the `Create`'s. The `c2s` terms gain `notification` (`@type: @id`). Nothing else in the item changes.
- **R2, Read.** A POST to the owner's outbox of `{"type": "Read", "object": "<notifications>#<N>"}` (the object a
  string or a linked object's `id`), with a token covering `write:statuses`, marks read every notification of the
  owner of a kind the collection lists (replies, mentions, new followers, follow requests: N2) whose id is at most N.
  Rows of other kinds, and the owner's later rows, are unchanged. The owner's unread count (`unread_notifications`)
  is set to the number of their notifications still unread, of every kind.
- **R3, refusals.** An object that is not the owner's own notifications address with a fragment of digits naming one
  of the owner's notification rows of those kinds is 422 `unknown object` (another account's notifications, a row
  that does not exist, a malformed one: one answer, as spec §2.4). An `Undo` of a `Read` is 422 `unsupported
  activity`: read state goes one way here. Without a token, with another account's, or without the scope: as every
  outbox POST (401; 403 "This outbox is not yours"; 403 `insufficient_scope` naming `write:statuses`).
- **R4, the answer.** 201 with the logged activity, its new id in `Location`: `type`, `actor` and `object` (the
  address), with no addressing: any `to`, `cc`, `audience`, `bto` or `bcc` the client sent is dropped, so
  `/activities/read/<id>` serves it to no one, and it is never delivered. A repeated Read is answered the same way.

## 6. Tests

`tests/test_c2s_notifications_read_state.py`: R1 (the item names its row, the term is defined); R2 (rows up to N
read, later rows and other kinds untouched, the unread count); R3 (each refusal, the Undo); R4 (the answer, no
addressing, `/activities` refuses it, the Read the only activity logged).
