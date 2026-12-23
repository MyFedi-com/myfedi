# C2S stage 9: link posts through the outbox

**Status:** accepted design (the Owner's decisions of 2026-12-20, §4); behaviour in §5.
**Date:** 2026-12-20. **Follows:** `2026-12-18-c2s-api-design.md` (the outbox POST, whose §2.3 makes every post a text
post).

## 1. The gap

A C2S client can post into a community with a title (the object's `name`) and a body, but not a link: the outbox
makes every post a text post with no URL, and refuses one without body text. A forum community's posts are often
links, and a client that offers a link field has no way to send it.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| ActivityStreams 2.0 | `url`: "one or more links to representations of the object"; `attachment`: resources attached to the object; `Link` with `href`. Neither is defined as "the link a post shares". | Recommendation |
| Lemmy (0.19) | A link post federates as a `Page` with `name` and `attachment: [{"type": "Link", "href": <url>}]`; older versions also sent `url`. | Implemented |
| PieFed (this code) | Serves a link post the same way (`post_to_page`: `attachment` with one `Link`), and reads both shapes from other servers. | Implemented |
| FEP-1b12 (group federation) | Posts in groups as `Page` or other objects with `audience`; says nothing about links. | Final FEP |
| Mastodon | No link posts: a link is part of the text, with a preview card the server makes. | n/a |

**Libraries:** none is needed. The shared action that makes a post (`app.shared.post.make_post`) takes a URL, checks
that it is `http` or `https`, and is what the alpha API's link posts use.

## 3. Options

- **A. Lemmy's shape, the server also reading `url`. Chosen.** What PieFed and Lemmy already federate and serve, so a
  client reads and writes one shape; a generic client's `url` is accepted too.
- **B. `url` only.** Generic, but not what the server serves back, so a client would write one shape and read
  another.

## 4. Decisions (the Owner, 2026-12-20)

1. **Wire shape:** a `Page` (or `Note`, `Article`) whose `attachment` holds a `Link` with an `href`; a plain `url`
   (a string or a `Link`) is accepted when there is no such attachment (option A).
2. The mobile app's choices (a title required when posting into a community, a post's link shown and opened in the
   browser) are its own; the server keeps accepting an untitled post, titled from its first sentence, as before.

## 5. Behaviour

- **P1, a link post.** An outbox `Create` that makes a post (not a reply, not a direct message) whose object names a
  link makes a link post with that URL: the `href` of the first `Link` in `attachment` (a list or one object), else
  `url` (a string, or a `Link`'s `href`). The shared action's rules apply as for the alpha API: a URL that is not
  `http` or `https` is refused (422 with its message), and so is anything else it refuses. As for any link post made here,
  the server reads the page's preview (its OpenGraph image) and checks whether the URL is an image.
- **P2, its text.** A link post may have no body. One with neither a `name` nor body text is 422 "Validation failed:
  Title can't be blank". A post without a link keeps today's rule (422 "Validation failed: Text can't be blank").
- **Since stage 20** (`2026-12-23-c2s-media-upload-design`, U5) an `attachment` item that is not a `Link` names one of
  the owner's uploaded pictures, and anything else there is refused (400) rather than ignored.
- **P3, not for replies or direct messages.** A link named in a reply or a direct message is ignored, as before.
- **P4, the answer.** 201 with the `Create` of the post as the outbox serves it: the object carries the link as
  `attachment: [{"type": "Link", "href": <url>}]`.

## 6. Tests

`tests/test_c2s_link_posts.py`: P1 (attachment as a list and as one object, `url` as a string and as a Link, the
attachment winning over `url`, a non-http URL refused); P2 (no body, neither name nor body); P3 (reply, direct
message); P4 (the answer's attachment).
