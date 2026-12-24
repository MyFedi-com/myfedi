# C2S stage 20: pictures uploaded by the owner, in posts, replies and their profile picture

**Status:** accepted design (the Owner's decisions and approval of 2026-12-23, §4); behaviour in §5.
**Date:** 2026-12-23. **Follows:** `2026-12-21-c2s-media-design.md` (M2: a reader sees only this server's pictures),
`2026-12-20-c2s-link-posts-design.md` (what a post's object may carry), `2026-12-23-c2s-profiles-design.md` (P6, the
owner's `Update` of their Person) and the Mastodon API's media (`app/mastodon/media.py`, `app/mastodon/compose.py`),
whose storage and post kinds this reuses.

## 1. The gap

A C2S client can write text and a link, but no picture: the outbox takes no file, and nothing tells a client where to
send one or how large it may be. The owner's own profile picture cannot be changed (P6 leaves it to the website). A
comment's pictures sit in its body as Markdown images, which the C2S reads render as HTML only, so a client that shows
pictures from `attachment` (M2) shows a reply's pictures as nothing.

## 2. Prior art (checked 2026-12-23)

| Source | What it says or does | Status |
|---|---|---|
| SocialCG ActivityPub MediaUpload report (W3C wiki, last edited 2017-10-24) | A `multipart/form-data` POST to the actor's `endpoints.uploadMedia`, not to the outbox, with two parts: `file` and `object`, "a shell of an ActivityStreams object, which will be finalized by the server". 201 Created when the object is available at once, 202 Accepted while it is processed; a `Location` header names the object's `id`. The server adds `id` and `url`, and MAY wrap the shell in a `Create`. | Community report; ActivityPub 1.1 leaves upload out of scope and points to it |
| SWICG Basic Profile for Social API Servers | Servers SHOULD support it; `uploadMedia` MUST be advertised in the actor's `endpoints` and be `https:`; OAuth 2.0 Bearer; the `object` part `application/activity+json` (or the ld+json profile), SHOULD be a `Create`; 201, or 202 in the background, `Location` the `Create`'s id; errors as RFC 9457 Problem Details; "The uploaded file MUST have the same authorization as the ActivityPub object that represents it"; a scope `uploadfiles`; 429 with `Retry-After`. Nothing on alt text, sizes or attaching to a Note. | Draft |
| Fedify 2.4 `setMediaUploader()` (issue #754, opened 2026-05-03, shipped 2026-07-09) | The same request; 201 with `Location` the object's id, or 202 with an empty body; 415 for a body that is not multipart, 400 without `file` or `object`, 401 unauthorised. Does not wrap the upload in a `Create` ("doing so silently would surprise users"); one file a request. | Shipping |
| Mastodon API `POST /api/v2/media` (`write:media`) | An upload with a `description` (alt text) answers a media id; a status names up to 4 by `media_ids`. `/api/v2/instance` publishes `max_media_attachments` and image size limits. | Shipping; this server implements it (`app/mastodon/media.py`) |

No source says how a client names an uploaded object in the Note it then posts. Mastodon names uploads by id; the
ActivityStreams way is an `attachment` whose `id` is the upload's.

## 3. Options

- **A, `uploadMedia` without publishing (chosen).** The MediaUpload request; the server stores the picture and
  answers its `Image`, published nowhere; a later `Create` names it in `attachment`. As Fedify ships it, and the only
  way to write text and alt text together with several pictures.
- **B, the MediaUpload `Create`.** Each upload published as its own post at once: one picture a post, no text with it,
  which is not how members post here.
- **C, the Mastodon API.** Already here, but a second API with its own ids and tokens for a C2S client to speak.

## 4. Decisions (the Owner, 2026-12-23)

1. Stage 20 is pictures in posts.
2. Pictures go in posts and replies only; a direct message stays text (the website's messages take none, and a
   stored picture's address opens for anyone who has it).
3. A client asks for alt text and lets the member go on without it (the usability guide); the server takes it,
   optional, as the website does.
4. The app shrinks a picture to the server's own largest size before sending it; the server still re-encodes it and
   strips its metadata.
5. The app takes pictures from the system photo picker and the camera.
6. No rate limit on uploads, as on the existing upload routes (U10).
7. This design approved as drafted.

Matched to existing policy, not new: how many pictures a post holds is the site's `max_album_images` (4 unless an
admin sets otherwise, at most 9); each picture at most 10 MB (`MAX_IMAGE_UPLOAD_BYTES`, R207); alt text at most 1,500
characters (`ALT_TEXT_MAX`); the largest side `MEDIA_IMAGE_MAX_DIMENSION`; the types the shared upload takes.

## 5. Behaviour

- **U1, discovery.** A local person's actor document names `endpoints.uploadMedia`, `<actor id>/media` (`https`),
  a term the ActivityStreams context already defines.
- **U2, the limits.** A GET of `uploadMedia`, asking for JSON with the owner's usable token, answers what an upload
  and a post may be: `{"maxAttachments": max_album_images(), "maxBytes": MAX_IMAGE_UPLOAD_BYTES, "maxDimension":
  MEDIA_IMAGE_MAX_DIMENSION, "maxDescription": ALT_TEXT_MAX, "mediaTypes": [the image types the shared upload
  takes]}`. No convention exists (§2); the names are this server's.
- **U3, an upload.** A POST of `multipart/form-data` to `uploadMedia`, with a `file` part (its `Content-Type` an
  image type U2 names) and an optional `object` part (`application/activity+json` or the ld+json profile): an
  `Image`, a `Document` of an `image/` type, or a `Create` of one. Its `name`, when text, is the alt text (trimmed;
  longer than `maxDescription` is refused, 400). Stored as the Mastodon API's uploads are (`store_upload`: the shared upload re-encodes
  the picture, strips its EXIF and XMP, records the owner in `user_file`); published nowhere. The answer is 201 with
  `Location` the upload's id, `<actor id>/media/<n>`, and the `Image`: `id`, `type`, `mediaType`, `url` (this
  server's copy), `name` when it has alt text, `width` and `height` when known. Refused, with nothing stored: a body
  that is not multipart, 415; no `file`, or an `object` of another type or not JSON, 400; a file over `maxBytes`, 413
  (and a whole body over `maxBytes` and 1 MiB for the form fields, 413 by its length, before it is parsed);
  an owner whose uploads already pass `FILE_UPLOAD_QUOTA`, 422 `Validation failed: your storage quota is used up`, as
  the website's media library refuses them (the Owner, 2026-12-23; the Mastodon API's media endpoint too);
  a type the shared upload does not take, or a file that is not that picture, 422 (`is_refused_upload`). The
  picture is stored by the type its part declares, whatever its file name.
- **U4, reading an upload.** A GET of an upload's id with its uploader's token answers its `Image` as U3 does; with
  anyone else's token, or for an upload deleted on the website, 404 (Mastodon's `own_uploads`). An upload is a file
  the server's upload code wrote (`File.wrote_its_source`): a URL typed into the website's media library is linked
  to its owner too, but it is no upload, here or in U5, U6 and U9, nor in the Mastodon API's `media_ids` (a
  security review, 2026-12-23: its address is whatever was typed).
- **U5, a post with pictures.** The outbox's `Create` of a post (a `Note`, `Article` or `Page` to the public, the
  owner's followers or a community) may carry `attachment`: the owner's uploads, each named by its id (an object
  with that `id`, or the bare id), at most `maxAttachments`, in the order given. An attachment's own `name`, when
  text, replaces its upload's alt text. One picture makes an image post, two or more a gallery post, as the Mastodon
  API's statuses do (`write_status`); the text may then be blank. Refused, and nothing made: more than
  `maxAttachments` (400 `Validation failed: at most N pictures`); an id that is not one of the owner's uploads, or a
  another server's address (400 `Validation failed: a picture is not yours or not there`); one named twice (400
  `Validation failed: a picture is named twice`); pictures with a link (`url`, or an `attachment` `Link`, which stays
  the post's link as stage 12 reads it), since a post is one or the other (400).
- **U6, a reply with pictures.** A `Create` of a reply may carry `attachment` as U5 does; its pictures go in the
  comment's body, after its text, as Markdown images with their alt text (as `_with_pictures` does). Its text may
  then be blank.
- **U7, no pictures in a direct message.** A `Create` of a direct message with any `attachment` is refused (400
  `Validation failed: a direct message has no pictures`), §4.2.
- **U8, a comment's pictures, read.** Wherever a C2S read renders a comment (an inbox, a timeline, an outbox, a
  thread, a person's comments), the Markdown images of its body whose address is this server's own copy are listed
  in its `attachment`, in order, as `Image`s with `url`, and `name` from their alt text; another server's picture in
  a body is never listed (M2). The `content` is unchanged.
- **U9, the owner's profile picture.** P6's `Update` of the owner's Person also takes `icon`: an `Image` naming one
  of the owner's uploads by id (or that bare id), which becomes their avatar as the website's avatar upload makes one
  (`save_icon_file`, the old avatar removed, `federate_profile`), the upload then deleted. The upload is read (from
  this server's disk, else its own address) and made the avatar before the name or about text change, so a picture
  that cannot be read (422) or made an avatar (422) changes nothing. `icon` naming anything else is refused (400), and
  nothing changes; `null` stays refused (P6). The answer is P6's. Scope `write:accounts`, as P6.
- **U10, who may.** As P5: no Bearer token or an unusable one, 401 `invalid_token`; without `write:media`, 403
  `insufficient_scope`; another person's token, or another person's `uploadMedia`, 403. Secure mode lets a Bearer
  through to U2's and U4's GETs (`BEARER_READ_ENDPOINTS`). Every answer carries `Cache-Control: private, no-store`
  and `Vary: Accept, Authorization`. No rate limit, as none limits the Mastodon API's uploads or the outbox's POST
  today. Errors are JSON `{"error": …}`, as the outbox's.

The scope is Mastodon's `write:media`, which this server's OAuth already knows; the Basic Profile's draft name
`uploadfiles` is not used. A client registered before this stage asks for it only once its document does.

## 6. Not in this stage

Video and audio uploads; 202 and background processing; changing an upload's alt text, or deleting one, through the
C2S API (the website's media library does both); adding or removing pictures when editing a post; the cover picture;
pictures in direct messages (§4.2); `proxyUrl`; a quota on what a member stores (none is enforced today).
