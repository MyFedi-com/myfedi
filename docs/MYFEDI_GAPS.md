# MyFedi ActivityPub gaps

What MyFedi still lacks or does differently from the specifications it federates under. Checked against the code
at `498978cfa` (2026-12-17). The sources are:

- the W3C ActivityPub Recommendation,
- the Activity Streams 2.0 (AS2) vocabulary,
- the SWICG task-force reports (https://github.com/swicg, https://www.w3.org/community/socialcg/,
  https://activitypub.rocks/).

This file began as the read-only audit of upstream pyfedi at `02dc4c10f` (2026-10-10), named `PYFEDI_GAPS.md`.
Everything since fixed is gone from the sections below and listed in §4. Code is cited by function, not line, so the
citations stay true as files change.

## 1. Core ActivityPub (W3C Recommendation)

### Client-to-server API (§6)

Stage 1 is implemented (spec `docs/superpowers/specs/2026-12-18-c2s-api-design.md`), and the later stages (to stage
27, 2026-12-26, each with its spec in `docs/superpowers/specs/`) build on it. A person's actor names
`oauthAuthorizationEndpoint` and `oauthTokenEndpoint` (the OAuth server the Mastodon client API uses; a client
registers through `app_registration_endpoint` in `/.well-known/oauth-authorization-server`), `uploadMedia` and
`proxyUrl`, and the owner's own reads (their inbox, notifications, communities, timelines, conversations, blocks,
mutes, filters and more). `POST /u/<name>/outbox` takes Create, Update, Delete, Like, Dislike, Announce, Follow,
Accept, Ignore, Read, Block, Flag, Add, Remove and Undo, with a bearer token whose Mastodon scope covers the activity.
What stays a gap:

- Of the inbox routes, only a person's own `GET /u/<name>/inbox` with their token reads anything; `/inbox`,
  `/site_inbox`, `/actor/inbox` and the `/c/`, `/f/` and `/b/<actor>/inbox` routes are POST-only.
- Outbox POST takes no poll, and no activity type outside those above (422 `unsupported activity`).
- A community, feed, blocklist or the instance actor has no writable outbox.
- Neither `provideClientKey` nor `signClientKey` exists.
- Of the SWICG Basic Profile's OAuth parts, Client ID Metadata Documents and `activitypub_actor_id` are done; its scope
  URIs, RFC 9457 error bodies, refresh tokens for public clients and FEP-d8c2 client ids are not.
- An object, community or person an activity names must already be known here: the server fetches one for a client
  only through `proxyUrl` (spec `2026-12-25-c2s-links-design.md`).
- HTML `content` without a Markdown or plain-text `source` keeps its text and paragraphs only.

The `activitypub-testing` outbox-POST rows of the conformance baseline below were recorded before stage 1 and still
read "C2S not implemented"; they are to be re-run (*To verify*).

### Actors and collections (§4–5)

| Item | Status |
|---|---|
| Person `followers` and `following` | Count-only: an OrderedCollection with `totalItems` and no items (`user_followers`, `user_following`) |
| Group `followers` | Count-only, by design (D175) |
| Group and Feed `following` | Count-only, always 0 (`community_following`): a community follows nothing |
| Person `liked` | Count-only (`user_liked`) |
| `liked` on a Group, a Feed or the instance actor | Missing |
| `likes`, `dislikes`, `shares` on a post; `likes`, `dislikes` on a comment | Count-only (`post_count_collections`, `comment_count_collection_ap`). No actor has `likes` or `shares` |
| Instance actor (`/actor`) `followers` and `following` | Missing. Its outbox and the site outbox are served empty |
| `streams` | Missing on every actor |
| `endpoints` | `sharedInbox` only |

### Delivery (§7)

- There is no general inbox forwarding (§7.1.2). Only a local Group re-Announces to its followers. A reply to a local
  user's followers-only post is not forwarded to that user's followers.
- Duplicate detection lasts 24 hours (`claim_activity`, `ACTIVITY_DEDUPE_SECONDS`). After that, a replayed activity is
  caught only if the handler for its type is idempotent.
- Votes sent through `piefed_notifs` (when `NOTIF_SERVER` is set) are not retried. Every other failed POST is queued
  and retried with backoff, up to 40 times; an entry older than 7 days is dropped.

### Handling received activities (§7.2–7.12)

- **Create:** only Page, Article, Link, Note, Question, Event, Audio, Document, Image and Video objects
  (`NEW_CONTENT_TYPES`). Any other type is refused as "Unacceptable type". An Update of a media object MyFedi does not
  hold is ignored.
- **Block:** handled only as a site or community ban. A Block from one actor to another is not modelled.
- **Undo:** handled for Follow, Delete, Like, Dislike, EmojiReact, Announce, Lock, Block, ChooseAnswer, Add, Remove and
  Flag. Any other inner type has no handler.
- **AS2 activity types handled in neither direction:** Arrive, Ignore, Invite, Join, Leave, Listen, Offer, Read,
  TentativeAccept, TentativeReject, Travel and View. `Question` is handled only as a poll or post object, not as an
  activity.
- **AS2 object types not supported:** Place, Profile and Relationship.

### JSON-LD and properties

- Payloads are processed as plain JSON with fixed key names. Prefixed terms such as `as:content`, and terms aliased by
  a custom `@context`, are not recognised. pyld is used only to normalize documents for LD-signature checks.
- MyFedi emits `contentMap` in a single language. (It reads every `contentMap`, `nameMap` and `summaryMap` entry on
  input.)
- `generator` and `preview` are ignored. Of several `icon` entries only the last is used. `location` is kept only on
  Events. An incoming `replies` collection is read only for poll vote counts.

### Verification

- ed25519 keys are verify-only: MyFedi signs with RSA (cavage `rsa-sha256` or RFC 9421 `rsa-v1_5-sha256`).
- FEP-8b32 object-integrity proofs are not supported.
- LD Signatures (`RsaSignature2017`) remain a fallback when the HTTP signature check fails. Content accepted on one is
  refetched from its origin rather than taken from the body.

## 2. SWICG task-force reports

All of these reports are still drafts or living documents. The test-suite task force has no tests or results yet.

### Account migration (data-portability report)

- Moving an account to MyFedi works (aliases at `/user/settings/aliases`, published as `alsoKnownAs`, and an inbound
  `Move` is honoured). Moving an account away does not: MyFedi never sends a `Move` or writes `movedTo`.
- A remote account's `alsoKnownAs` is not stored; it is fetched when a Move is checked.
- Export uses a PieFed-specific settings format, not the report's following-list CSV. Import also accepts a Mastodon
  follows CSV. LOLA is not supported.

### HTTP Signatures report

- A valid signature that leaves `(request-target)`, `host`, `date` or `digest` (POST) unsigned is only logged, not
  refused, unless `SIG_REQUIRED_HEADERS_ENFORCE=1` (default off; `_check_required`).
- Fetches must be signed only when the admin turns on secure mode (`require_signed_fetch`).

### Trust and safety report

- `Flag` works in both directions but carries no categories or evidence. The report has not defined those yet.

### Groups report (threadiverse)

- FEP-1b12, FEP-7888 `context`, moderators and `featured` are supported.
- The draft's `Member` records and Join/Leave membership model are not. Membership is based on Follow.

### Other reports

- E2EE / MLS: not supported.
- Geosocial: only an Event's `location`. `Place` is not supported.
- Handles: only WebFinger handles.

### External conformance suites

`interop/run.sh conformance` runs three third-party suites against the interop stack and diffs every non-pass against
`interop/conformance/baseline.json` (see `interop/README.md`, "Conformance suites"). Each entry there is an expected
failure, error or skip, and each carries the reason below. A test that is not in the table passes. Every row is a
gap in this document and points at its §1 section; all are `activitypub-testing` checks that do not apply. FediTest's
system2 tests all pass since 2026-12-17: they drive Mastodon through
`interop/conformance/feditest/nodedrivers/mastodon_text.py`, the stock Mastodon driver with its two wrong answers
fixed (a note's HTML where the tests compare text, and a follow asked about from the leader's side).

| Test id | Outcome | Reason |
|---|---|---|
| `aptest/alice/create-then-update-modifies-object-checked-by-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox POST answers 405 |
| `aptest/alice/inbox-must-be-an-orderedcollection` | inapplicable | Inapplicable: every inbox route is POST-only and answers GET with 405 (404 on a feed); MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/alice/likes-collection-must-be-a-collection` | inapplicable | Inapplicable: no `likes` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/alice/outbox-post-must-accept-non-activity-object` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox answers POST with 405 |
| `aptest/alice/outbox-post-server-adds-to-outbox-collection-checked-by-outbox-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/alice/outbox-post-servers-must-return-a-201-created-http-code` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/alice/outbox-wraps-object-with-create-checked-using-get-location` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/alice/post-outbox-server-overwrites-id-property` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/alice/shares-collection-must-be-a-collection` | inapplicable | Inapplicable: no `shares` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/conf-feed/actor-objects-must-have-inbox-outbox-properties` | inapplicable | Inapplicable: the test does not recognise the PieFed `Feed` actor type; `isActorObject` accepts only Application, Group, Organization, Person and Service (activitypub-testing@0.16.1 src/activitypub-tests/actor-objects-must-have-inbox-outbox-properties/actor-objects-must-have-inbox-outbox-properties.js:122 and :131-139) and answers inapplicable at :80-85; a limit of the test, not a PieFed defect |
| `aptest/conf-feed/create-then-update-modifies-object-checked-by-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox POST answers 405 |
| `aptest/conf-feed/inbox-must-be-an-orderedcollection` | inapplicable | Inapplicable: every inbox route is POST-only and answers GET with 405 (404 on a feed); MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/conf-feed/liked-collection-must-be-a-collection` | inapplicable | Inapplicable: no `liked` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `liked` on a Group, Feed or the instance actor |
| `aptest/conf-feed/likes-collection-must-be-a-collection` | inapplicable | Inapplicable: no `likes` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/conf-feed/outbox-post-must-accept-non-activity-object` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox answers POST with 405 |
| `aptest/conf-feed/outbox-post-server-adds-to-outbox-collection-checked-by-outbox-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/conf-feed/outbox-post-servers-must-return-a-201-created-http-code` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/conf-feed/outbox-wraps-object-with-create-checked-using-get-location` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/conf-feed/post-outbox-server-overwrites-id-property` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/conf-feed/shares-collection-must-be-a-collection` | inapplicable | Inapplicable: no `shares` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/instance/create-then-update-modifies-object-checked-by-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox POST answers 405 |
| `aptest/instance/followers-collection-must-be-a-collection` | inapplicable | Inapplicable: the instance actor advertises no `followers`; MYFEDI_GAPS §1 Actors and collections (§4-5) |
| `aptest/instance/following-collection-must-be-a-collection` | inapplicable | Inapplicable: the instance actor advertises no `following`; MYFEDI_GAPS §1 Actors and collections (§4-5) |
| `aptest/instance/inbox-must-be-an-orderedcollection` | inapplicable | Inapplicable: every inbox route is POST-only and answers GET with 405 (404 on a feed); MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/instance/liked-collection-must-be-a-collection` | inapplicable | Inapplicable: no `liked` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `liked` on a Group, Feed or the instance actor |
| `aptest/instance/likes-collection-must-be-a-collection` | inapplicable | Inapplicable: no `likes` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/instance/outbox-post-must-accept-non-activity-object` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox answers POST with 405 |
| `aptest/instance/outbox-post-server-adds-to-outbox-collection-checked-by-outbox-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/instance/outbox-post-servers-must-return-a-201-created-http-code` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/instance/outbox-wraps-object-with-create-checked-using-get-location` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/instance/post-outbox-server-overwrites-id-property` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/instance/shares-collection-must-be-a-collection` | inapplicable | Inapplicable: no `shares` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/microblogs/create-then-update-modifies-object-checked-by-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox POST answers 405 |
| `aptest/microblogs/inbox-must-be-an-orderedcollection` | inapplicable | Inapplicable: every inbox route is POST-only and answers GET with 405 (404 on a feed); MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/microblogs/liked-collection-must-be-a-collection` | inapplicable | Inapplicable: no `liked` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `liked` on a Group, Feed or the instance actor |
| `aptest/microblogs/likes-collection-must-be-a-collection` | inapplicable | Inapplicable: no `likes` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |
| `aptest/microblogs/outbox-post-must-accept-non-activity-object` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); the outbox answers POST with 405 |
| `aptest/microblogs/outbox-post-server-adds-to-outbox-collection-checked-by-outbox-get` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/microblogs/outbox-post-servers-must-return-a-201-created-http-code` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6) |
| `aptest/microblogs/outbox-wraps-object-with-create-checked-using-get-location` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/microblogs/post-outbox-server-overwrites-id-property` | inapplicable | C2S not implemented: MYFEDI_GAPS §1 Client-to-server API (§6); no outbox POST, so no Location header |
| `aptest/microblogs/shares-collection-must-be-a-collection` | inapplicable | Inapplicable: no `shares` property; MYFEDI_GAPS §1 Actors and collections (§4-5): no `likes` or `shares` on an actor |

## 3. Known bugs

None known.

## 4. Closed since the 2026-10-10 audit

- Person outbox, `followers`, `following` and `liked`; object `likes`, `dislikes` and `shares`; Group and Feed
  `following`; an outbox for the instance actor and the site.
- Followers-only content and logged activities served to an entitled signer; Tombstones with `formerType`; the
  `ld+json` media type in both directions; blind addressing stripped before re-Announce.
- Delivery to an actor's own inbox, retries with backoff, Update of actors by their owner, Group Delete authority and
  Announce inner-activity checks; array-valued `type`.
- HTTP Signatures: RFC 9421 verification and signing, double-knocking, the `keyId` host checked against the actor, the
  Date window enforced, and a failed signature refetching the key once.
- Account Move received, and `alsoKnownAs` published.
- HTML discovery: `<link rel="alternate">` and `Link` headers on post, user and community pages, and the
  `fediverse:creator` meta tag.
- WebFinger: reverse discovery (`canonical_handle`) and host-meta as JSON (`/.well-known/host-meta.json`).
- Quote posts: the legacy `quoteUrl`, `quoteUri` and `_misskey_quote` properties are read.
- Bugs: a pending follow request can be withdrawn; a Person, Group, Feed or Blocklist whose `endpoints` lacks
  `sharedInbox` or is a URI is created.
