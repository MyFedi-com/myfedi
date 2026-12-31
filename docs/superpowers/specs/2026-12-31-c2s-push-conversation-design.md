# A pushed direct message names its conversation (2026-12-31)

## 1. Why

A C2S app shows a pushed direct message as a notification with a Reply box and "Mark as read". The payload says
which notification it is (`notification_id`), its kind (`piefed_kind`, 2026-12-24-c2s-notification-kinds-design.md)
and who wrote it, but not where it was written. An app that wants to answer from the notification, mark that
conversation read, or offer a shortcut to it has to guess from the conversations list, and a guess can pick the wrong
conversation. The notification row already knows: its message belongs to one conversation.

## 2. Prior art

- **Mastodon's Web Push payload** (`access_token`, `preferred_locale`, `notification_id`, `notification_type`, `icon`,
  `title`, `body`) names no status or conversation either; its apps fetch the notification by id to learn more. A C2S
  app answering within Android's ten seconds for a notification's action cannot afford that fetch and a second one.
- **The C2S conversations** (stage 11) already give each conversation an address, `{conversations}/{id}`, and each
  message its read position, `{conversations}/{id}#{message}`, which a `Read` takes (C2S stage 8's read positions).

So the payload names the same two addresses; nothing new is invented.

## 3. What changes

- **P1.** A pushed notification of a direct message whose message is found gains `piefed_conversation`, the address
  of its conversation as the person's conversations collection names it, and `piefed_message`, that message's read
  position, as the conversation's items give it (`message`).
- **P2.** Every other payload, and a message notification whose message is not found, stays as it is. The fields go
  to every subscription, as `piefed_kind` does: a Mastodon app ignores fields it does not know.
- **P3.** Nothing else changes: who is pushed what, the gate that leaves out what the person may not read (a message
  hidden or deleted is not pushed at all), the website and the Mastodon API.

The addresses name only the person's own conversation and are sent encrypted to their own subscription, so they tell
no one anything new.

## 4. Tests

One per P, each failing without the change: a pushed message carries both addresses, equal to the collection's; a
reply and a message whose message row is gone carry neither; a subscription without `piefed` gets them too. Every
changed line and branch covered, floors only rising.
