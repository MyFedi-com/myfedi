# C2S stage 10: editing posts, comments and direct messages through the outbox

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-18-c2s-api-design.md` (the outbox POST), `2026-12-20-c2s-link-posts-design.md`
(a post's link).

## 1. The gap

A C2S client can make and delete its owner's posts, comments and direct messages, but not change them: the outbox
refuses `Update` as an unsupported activity. The website, the alpha API and the Mastodon API can all edit them, through
the shared actions (`app.shared.post.edit_post`, `app.shared.reply.edit_reply`) and, for a direct message, the alpha
API's `put_private_message`.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub §6.3 (client to server) | An `Update` in the outbox is a partial update: each top-level property the object names replaces the stored one; properties it leaves out are kept. A property set to `null` is removed. | Recommendation |
| ActivityPub errata, SocialHub "C2S/S2S Update issues" | The `null` rule does not survive JSON-LD processing, which drops null values; open, not settled. | Errata |
| ActivityPub §7.3 (server to server) | An `Update` carries the whole object, which replaces the copy the receiver holds. | Recommendation |
| Lemmy (0.19), PieFed (this code) | Federate an edit as an `Update` of the whole `Page` or `Note`; only its creator may edit it. A private message edit is an `Update` of its `Note`. | Implemented |
| Mastodon API | `PUT /api/v1/statuses/:id` replaces the status (its text, warning, media); this code implements it through the shared actions. No edit of a direct message. | Implemented |
| PieFed alpha API | `PUT /api/alpha/post`, `/comment`, `/private_message`, through the shared actions and `put_private_message`. | Implemented |

**Libraries:** none is needed. The shared actions check the editor, refuse a community deleted on its home server,
check a URL, and federate the edit as an `Update` of the whole object (S2S); `put_private_message`'s steps do the same
for a direct message (`app.chat.util.update_message`).

## 3. Options

- **A. Partial, as the C2S rule. Chosen.** Each field the `Update` names replaces the stored one; what it leaves out is
  kept.
- **B. The whole object, as server to server.** Simpler for a server, but a client that sends only the changed text
  would clear the title or the link.

## 4. Decisions (the Owner, 2026-12-20)

1. **Semantics:** partial, as the C2S rule (option A).
2. **What can be edited:** the owner's posts (title, text, link), comments (text) and direct messages (text).
3. The mobile app edits in its draft box (its own choice; nothing the server needs to know).

## 5. Behaviour

- **E1, what is named.** An outbox `Update` whose `object` is an embedded `Note`, `Article` or `Page` with an `id`.
  The `id` names a post or comment known here that the owner may read, or one of the owner's own direct messages
  (by its `ap_id`, not deleted). Anything else, or no `id`, is refused as an unknown object (422 "unknown object", spec §2.4); a post or
  comment someone else wrote is 403 "This action is not allowed", as a `Delete` of it is. Scope `write:statuses`.
- **E2, partial.** A field the object leaves out keeps its stored value:
  - **text**, from `source` (Markdown or plain text), `content` or a single `contentMap` entry, read as a `Create`'s
    is (spec §2.3), when any of them is present; a `contentMap` with one entry also sets the language;
  - **title** (posts only), from `name`, which must then be a non-blank string, else 422 "Validation failed: Title
    can't be blank"; with no `name`, a post in a microblog community (whose title is its text's) is titled from the
    new text, as the Mastodon API's edit does, and any other post keeps its title;
  - **link** (posts only), from `attachment` when it is present (the first `Link`'s `href`, or none when it holds no
    `Link`), else from `url` when it is present (none when `null` or blank). Only a text or link post's link can be
    set or changed; on any other post a change of link is 422 "Validation failed: This post's link can't be changed".
    Setting a link on a text post makes it a link post. A link cannot be removed (422 "Validation failed: This post's
    link can't be removed"): the shared edit action keeps a link it is not given, as the website's and the alpha
    API's edits do, and removing one would also have to undo its domain, preview image and cross-posts;
  - **summary** (posts and comments): the content warning, a blank one removing it, one over `CONTENT_WARNING_MAX`
    (100) characters refused (422) with nothing changed; **sensitive** (posts): NSFW.
  - A comment's or direct message's `name`, `attachment` and `url` are ignored.
- **E3, the result must still be whole.** After the change, a post with no link needs text and a comment or direct
  message needs text (422 "Validation failed: Text can't be blank"); text over the Mastodon API's limit is 422 as for
  a `Create`. Everything the shared actions refuse (a community deleted on its home server, a URL that is not `http`
  or `https`, a banned domain) is refused with their message, and nothing is changed.
  A direct message is edited only while its sender may still message its recipient (the rule for sending one,
  `may_message`: a block either way is 403 "You cannot message this account."), since its edit notifies the
  recipient as a message does.
- **E4, delivery.** The shared actions and the direct-message steps federate the edit as an `Update` of the whole
  object, as the website's edit does; nothing new is federated.
- **E5, the answer.** 201 with the `Update` as kept in the activity log, served under its addressing (spec §2.5): its
  addressing is the object's (a post's or comment's as `create_activity_of` gives it, a direct message's recipient
  alone), never what the client sent, since it embeds the edited text; its `object` is the edited object as the
  outbox serves it (a post or comment as `create_activity_of` gives it, a direct
  message as the `Create` of one gives it), with `updated`.

## 6. Tests

`tests/test_c2s_edit.py`: E1 (own post, comment, direct message; another's post 403; unknown, deleted, no id and a
direct message of someone else's 404; the wrong object type 422; scope); E2 (each field alone, others kept; `name`
blank refused; microblog retitled; link set and changed; a link change
on an image post refused; removing a link refused; a comment's link ignored; language and warning); E3 (blank text refused, a link post
emptied of text kept, nothing changed on refusal); E4 (the shared action's federation called); E5 (the answer).
