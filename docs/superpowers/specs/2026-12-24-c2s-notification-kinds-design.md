# C2S stage 24: every notification kind, in the list and in Web Push

**Status:** accepted (the Owner's approval of 2026-12-24). **Date:** 2026-12-24. **Follows:** `2026-12-19-c2s-notifications-read-design.md`
(stage 5, whose collection this widens) and `2026-12-20-c2s-notifications-read-state-design.md` (stage 8, the read
position). Web Push itself is the Mastodon API's (`app/mastodon/push.py`, `app/push_delivery.py`; the owner ruling
of 2026-11-09).

## 1. The gap

A C2S client that tells its person of new notifications while it is closed (a phone app's notifications) has two
sources, and each holds only some of what the website's notifications page lists:

- **The owner's notifications collection** (stage 5, N3) lists five kinds: a comment on a post the owner is
  subscribed to, a reply to a comment of theirs, a mention, a new follower and a follow request. The website lists
  every notification: also new posts of people, communities and topics or feeds the owner watches, chat messages,
  bans and unbans, being made a moderator, a moderator's action on the owner's post or comment, an accepted answer,
  a reminder, and for moderators and admins reports, escalated reports, sign-ups and posts awaiting approval.
- **Web Push** sends only the kinds that have a Mastodon name (`app.mastodon.kinds.TYPES`): the five above, new
  posts of watched people, communities and topics, and chat messages. Bans, moderation, answers, reminders, reports
  and the rest are never pushed.

## 2. Prior art (checked 2026-12-24)

| Source | What it says or does | Status |
|---|---|---|
| FEP-34ec, Notification Collection Endpoint | `Notification` objects in a collection under `endpoints`; a read one is removed. Stage 5 chose plain activities instead (its §3 B). | Merged FEP, no server implementation found |
| Mastodon's Web Push (`/api/v1/push/subscription`) | `data[alerts][<name>]` for Mastodon's notification names; a payload of `notification_id`, `notification_type`, `title`, `body`, `icon`. Unknown alert names are ignored by Mastodon; unknown payload fields are ignored by its apps. | Served here since 2026-11-09 |
| UnifiedPush (Android) | Hands an app an RFC 8030 endpoint and keys; ntfy, NextPush and Sunup accept exactly the request a browser push service accepts. A message is at most 4,096 bytes encrypted. | Spec, used by Tusky, Fedilab, Moshidon, Pachli |
| Lemmy, PieFed's alpha API | No push; apps poll the notification lists. | n/a |

**Libraries:** none is needed. The gate (`app.mastodon.notifications.shown`), the payload (`push_delivery.message`)
and RFC 8291 encryption (`app/webpush.py`) exist. A payload here is under 1 KB (a display name and a notification
title of at most 150 characters), well inside UnifiedPush's 4,096 bytes.

## 3. Options

- **A. Widen both to every kind, naming each kind. Proposed.** The collection lists every notification the website
  lists, each item naming its kind; Web Push sends the other kinds too, but only to subscriptions that ask for them
  by an alert name Mastodon apps never send, so Mastodon's apps see no change.
- **B. Push only.** The collection stays at five kinds and the client relies on push for the rest: a client without
  a push service (polling) would never see them, and its notifications list would disagree with what it showed.
- **C. A separate collection for the other kinds.** Two reads where one does, and a client would have to merge them
  in order.

## 4. Decisions (the Owner, 2026-12-24)

1. A phone app shows **all the kinds the website's notifications page shows**, with one notification channel per
   kind of the website's groups (the mobile spec, stage 24).
2. Delivery is Web Push through UnifiedPush where the phone has a distributor, otherwise the app reads the
   notifications collection every 15 minutes. Either way the source must hold every kind (option A).

*Superseded:* stage 5's decision 2 (what the collection holds), for the kinds it left out.

## 5. Behaviour

- **W1, every kind listed.** The owner's notifications collection lists every notification the website's page
  lists for its owner, newest first, through the same gate as now (hidden on this domain, a muted or deleted author,
  a subject no longer readable). Every item gains `notificationKind`, one of: `comment` (a comment on a subscribed
  post), `reply`, `mention`, `follow`, `follow_request`, `post_by_person`, `post_in_community`, `post_in_topic`
  (a topic or a feed), `message`, `ban`, `unban`, `new_moderator`, `moderation`, `answer`, `reminder`, `report`,
  `report_escalation`, `registration`, `post_to_approve`, and `other` for a row of no kind (the default type,
  which the website lists by its text and link; found while building). Its `@context` defines `notificationKind` under the
  namespace of stage 5's terms.
- **W2, the items.** The five kinds stage 5 lists keep their form (the `Create` of the comment or mentioning post,
  the `Follow`). A new post of a watched person, community, topic or feed is the post's `Create`, as the inbox
  renders it. Every other kind (a message among them: its conversation is the owner's messages read's, stage 14)
  is an `Object` with `name`, the website's text of the notification, `url`, the website's link for it, `published`
  and the item's existing `unread` and `notification` terms. Nothing the owner may not read is named: the gate
  leaves the item out first.
- **W3, the unread count.** The actor's unread count of notifications (stage 17's counts) counts what W1 lists.
- **W4, push of every kind.** A Web Push subscription whose `data[alerts]` holds `piefed: true` is sent every
  notification W1 lists, under the same policy, gate and token checks as now; one without it is sent only what it
  is sent today. Every payload gains `piefed_kind`, W1's name for its kind. GET and PUT of the subscription answer
  `alerts.piefed` once it has been set, and leave it out until then, so a Mastodon app's subscription answers exactly
  as before (a detail settled while building).
- **W5, nothing else changes.** The website, the Mastodon API's notification list and Mastodon apps' pushes answer
  as before; a subscription is still one per token, never on an onion, and needs the `push` scope.

## 6. Tests

One test per W, each failing without the change; the pinned copies of the actor document (the golden actor, the
local-only invisible bytes) recaptured for the new term; every changed line and branch covered, floors only rising.

## 7. Out of scope

Marking notifications read from a C2S client (still the website's, stage 8 aside); a push of a vote (PieFed
records no notification of one); iOS (Apple's push service would need a relay).
