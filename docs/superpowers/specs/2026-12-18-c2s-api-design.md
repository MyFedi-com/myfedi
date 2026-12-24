# ActivityPub client-to-server API, stage 1

Date: 2026-12-18. Status: implemented on `feat/c2s-api`.

ActivityPub (W3C Recommendation, §6) defines a client-to-server (C2S) API: a client posts activities to its
person's outbox and reads its collections, signed in with OAuth. PieFed had none of it (`docs/MYFEDI_GAPS.md` §1).
This is stage 1: the parts a C2S-only client needs to sign in, read its own outbox and do what a member most often does.

## Decisions

| # | Decision |
|---|---|
| C1 | **Tokens and scopes are the existing OAuth server's** (`app/oauth_server/`, the Mastodon client API's). A C2S client registers through `app_registration_endpoint` in `/.well-known/oauth-authorization-server` and signs in with the authorization code grant and PKCE. No new scopes and no separate token kind: a C2S request needs the Mastodon scope covering the same action (§4). Whether C2S gets scopes or tokens of its own is still open (*Open*, below). |
| C2 | **Every write goes through the shared action layer** (`app/shared/`), with `SRC_API` and `Authorised(person)`, as the Mastodon API's do. C2S adds no permission, ban, rate-limit or moderation rule of its own, and skips none. |
| C3 | **No fetching on a client's behalf.** An object, community or person an activity names must already be known here: C2S never makes the server fetch a URL a client chose (that is `proxyUrl`, out of scope). |
| C5 | **Clients may also be named by a Client ID Metadata Document** (draft-ietf-oauth-client-id-metadata-document-03, the SWICG Basic Profile's SHOULD), beside Mastodon registration, which stays for existing apps (§8). The token answer names the signed-in actor (`activitypub_actor_id`, §8.6). |
| C4 | **Inbox GET, `proxyUrl`, `uploadMedia`, client keys, Update and Announce are not in stage 1** (§7). |

## 1. The actor names the OAuth endpoints

A local person's actor (`app/activitypub/person.py`) gets two more `endpoints`:

- `oauthAuthorizationEndpoint`: `<home domain>/oauth/authorize`
- `oauthTokenEndpoint`: `<home domain>/oauth/token`

These use the person's home domain, because a token works only on the domain that issued it (`app/oauth_server/tokens.py`).
Communities, feeds and the instance actor get neither, because nobody signs in as them.

Under secure mode an unsigned fetch of an actor gets the minimal document (`app/activitypub/entitlement.py`,
`actor_document`). A C2S client fetches unsigned, before it has any token, so the minimal document keeps these two
endpoints beside `sharedInbox`. They name the domain's OAuth server, which
`/.well-known/oauth-authorization-server` already publishes to anyone, and say nothing about the person. Without
them a client finds no way to sign in on a server that has secure mode on (found by the mobile client's first
sign-in, 2026-12-18). The minimal document also keeps `followers` (its address only; the collection stays refused to
an unsigned fetch), so a client can address a followers-only post (owner ruling, 2026-12-19).

## 2. The outbox, POST

`POST /u/<name>/outbox`, with `Authorization: Bearer <token>`.

### 2.1 Who may post

The request is refused if any of these hold. Each case is tested:

| Condition | Answer |
|---|---|
| No token, or a token that is unknown, revoked or held by a person who can no longer sign in | 401, as `require_oauth` answers |
| A token whose scopes do not cover the activity (§4) | 403 `insufficient_scope` |
| An app's own token (no person) | 422, as `require_oauth` answers |
| The outbox is another person's | 403. An outbox nobody holds is 404, as its GET answers |
| The body names an `actor` (or, on an object, `attributedTo`) other than the outbox's owner | 403 |
| The body is not a JSON object, or is not sent as `application/activity+json` or `application/ld+json` | 415 for the wrong media type; 400 for a body that is not an object |

### 2.2 What the server does with the body

- **A bare object** (a `Note`, `Article` or `Page` that is not an activity) is wrapped in a `Create` (§6.2.1). Its
  addressing (`to`, `cc`, `bto`, `bcc`, `audience`) is copied to the Create.
- **`id`s the client sent are ignored**: the server assigns them (§6). So is `published`.
- `actor` is set to the owner. A Create's object gets `attributedTo` set to the owner too.
- `bto` and `bcc` are used to find the recipients and then left out of the stored and served activity (§6, AS2 §7).

### 2.3 The activities

| Activity | Object | What happens (shared action) | Scope |
|---|---|---|---|
| Create | Note, Article or Page with `inReplyTo` a post or comment known here | a comment on it (`make_reply`) | `write:statuses` |
| Create | Note, Article or Page addressed (`to`, `cc` or `audience`) to a community known here (more than one: 422) | a post there (`make_post`). The title is the object's `name`, or for a Note without one, its first sentence, as the Mastodon API titles a status | `write:statuses` |
| Create | Note addressed to Public or to the owner's followers, and to no community | a post in the owner's microblogs. It is public if Public is in `to` or `cc`; otherwise it goes to followers only | `write:statuses` |
| Create | Note addressed only to people (no Public, no followers, no community): exactly one person, known here | a direct message (`send_message`, through the Mastodon API's `may_message` checks) | `write:statuses` |
| Like | a post or comment known here | an upvote (`vote_for_post`, `vote_for_reply`) | `write:favourites` |
| Dislike | a post or comment known here | a downvote | `write:favourites` |
| Follow | a community known here | joining it (`join_community`) | `write:follows` |
| Follow | a person known here | following them (`follow_user`) | `write:follows` |
| Undo | a Like or Dislike | taking the vote back, only if the vote is still the one being undone | `write:favourites` |
| Undo | a Follow | leaving the community (`leave_community`) or unfollowing the person (`unfollow_user`) | `write:follows` |
| Delete | the owner's own post or comment | deleting it (`delete_post`, `delete_reply`) | `write:statuses` |

The object of an `Undo` may be the embedded activity (`{"type": "Like", "object": "<url>"}`) or the `id` of an
activity this outbox returned earlier. The activity log keeps those ids for as long as it keeps outbound activities.

How the content is read: `source.content` is used when `source.mediaType` is `text/markdown` or `text/plain`.
Otherwise `content` is treated as HTML and reduced to its text, keeping a blank line after each block and a line
break for each `<br>`; links and markup are lost, so a client should send `source`. `summary` becomes
the content warning, `sensitive` sets NSFW, and `contentMap` and `content` both count as content. The text limit is the one
the Mastodon API sets (`MAX_CHARACTERS`), and text that is empty is refused. A content warning is at most
`CONTENT_WARNING_MAX` (100) characters once trimmed, as on the website's form; a longer one is refused (422). A post's language is the
`contentMap` key, if there is exactly one, and otherwise the site's.

### 2.4 Answers

- **Success:** 201 Created, with `Location` set to the new activity's `id` and the activity as the body
  (`application/activity+json`).
- **A refusal by a shared action** is answered as the Mastodon API answers it (`app/mastodon/errors.failure`):
  an abort keeps its status (403 a banned person, 429 over the vote quota); a deliberate refusal is 422 with its
  reason; anything else is 500 with no text.
- **An object, community, person or activity not known here** is 422 (C3). One the person may not see is the same
  422, so refused and absent cannot be told apart.
- **An activity type not in §2.3** is 422 `unsupported activity`, with nothing done.
- **A vote that a shared action declines without raising** (its community allows no downvotes, say) is 403. The
  server reads the vote back afterwards to find this out.
- **Repeats:** a Like of something already liked, a Follow of something already followed, or an Undo of something
  not in force changes nothing and still answers 201, as the Mastodon API's actions are idempotent.

### 2.5 Activity ids and `Location`

- **Create:** the id is the one the person's outbox already derives for that post or comment (`create_activity_of`),
  and it is stored on the object (`ap_create_id`). `GET` on it (`/activities/create/<token>`) serves the Create
  for as long as the object is readable by whoever asks. Without a log row, this means only while the object is
  public and not deleted.
- **Every other activity:** the id is `<home domain>/activities/<type>/<random>`, logged in the activity log
  (`ActivityPubLog`, direction `out`). It is served by the existing `/activities/<type>/<id>` route under the same
  addressing rules, and lasts as long as the log keeps rows.
- **The activity log's retention** applies to these activities as to any other. The ids of a Like, Follow, Undo or
  Delete stop resolving when their rows are purged. A Create's id does not, because it is served from the object.

## 3. The outbox, GET, for its owner

`GET /u/<name>/outbox` with a bearer token held by the outbox's owner and covering `read:statuses` returns the same
paged `OrderedCollection` as before, widened for the owner:

- It includes the owner's followers-only microblog posts. Their Create is addressed as the post is, to the owner's
  followers and not to Public (`create_activity_of` takes the object's own addressing when that excludes Public).
- It includes all the owner's posts and comments that the public outbox lists, whatever the owner's microblog feed
  setting.
- It still excludes the things the public outbox excludes for reasons other than that setting: deleted items, items
  under review or removed, unlisted items, local-only items, and items in private, local-only or banned communities.
  Their AS2 form would name them public, and a later stage can add them once their addressing says what they are.
  Direct messages are excluded too, because a direct message is a chat message and not one of these rows.
- It is never cached (`Cache-Control: private, no-store`).

The answer depends on the token:

| Request | Answer |
|---|---|
| A token for another person, or an app's own token | the public outbox, exactly as without a token |
| A token that is invalid | 401, so that a client finds out its token is broken |
| The owner's token without `read:statuses` | 403 |
| No token, or another scheme (a peer's `Authorization: Signature`) | unchanged, the public outbox |

Under secure mode an unsigned ActivityPub fetch is refused before any route runs (`signed_fetch_refusal`), and a
client's read is unsigned. A GET of a person's outbox that carries a bearer credential is therefore left to the route
(`BEARER_READ_ENDPOINTS`): the owner's token gets the widened outbox as above, and an invalid token the 401 above. Any
other token (another person's, or an app's own) gets secure mode's own refusal (401, `WWW-Authenticate: Signature`)
instead of the public outbox, which secure mode keeps from an unsigned fetch. No other route is opened by a token.
Found by the mobile client's first sign-in, 2026-12-18: its token was issued and never accepted.

## 4. Scopes (C1)

The C2S route asks for the same Mastodon scope as the Mastodon route for the same action:

- Create and Delete: `write:statuses`.
- Like, Dislike, and an Undo of either: `write:favourites`.
- Follow, and an Undo of one: `write:follows`.
- The owner's outbox GET: `read:statuses`.

`write`, `read` and `follow` cover their parts, as they already do (`app/oauth_scopes.covers`).

## 5. Security tests

There is at least one test per activity for each of the following:

- A token cannot act through another person's outbox.
- A body cannot name another actor.
- A person banned from a community cannot post, comment or vote there. A site-banned or deleted person's token no
  longer works.
- A post in a community that queues posts for review still goes to the queue.
- Rate limits and the vote quota still apply.
- Nothing is fetched for an unknown URL. The test asserts that no outbound request is made.
- An object the person may not see (a post in a private community they do not belong to) is refused like an absent one.
- A person cannot delete someone else's post or comment.
- A token without the needed scope is refused before anything is written.

## 6. Conformance

The `activitypub-testing` outbox checks that were inapplicable become applicable. These are: the POST answers 201
with a `Location`, a bare object is wrapped in a Create, the id is overwritten, and the new item is added to the outbox.
`docs/MYFEDI_GAPS.md` §1 is updated to say what stage 1 does and what stays a gap.

## 7. Not in stage 1

- **Inbox GET:** PieFed keeps no inbox per recipient; whether this is a permanent gap is *Open*.
- **Update and Announce, and `uploadMedia`:** stage 2, if real clients ask for them.
- **`proxyUrl`:** it would make the server fetch any URL a client names, so it needs its own design (C3).
- **`provideClientKey` / `signClientKey`:** these date from the Linked Data signatures era and are obsolete.
- **Deleting a direct message and creating polls through C2S:** later.

## 8. Client ID Metadata Documents and the signed-in actor

The SWICG task force's "Basic Profile for Social API Servers" (draft read 2026-12-18) asks a server to accept a
Client ID Metadata Document (CIMD) as the way a client identifies itself: the `client_id` is an `https` URL, and the
JSON document served there is the client's registration. A C2S client then needs no registration call per server.
This follows draft-ietf-oauth-client-id-metadata-document-03 (2026-11-02). Authlib (1.9.12, and its main branch on
2026-12-18) has no support for it, so `app/oauth_server/cimd.py` adds it in front of Authlib's client lookup.

### 8.1 Discovery

`/.well-known/oauth-authorization-server` adds `client_id_metadata_document_supported: true` (draft §8).

### 8.2 Which client ids are URLs

A `client_id` beginning `https://` is a Client Identifier URL; registered ids never contain `://`. It is accepted
only if it has a host, no userinfo, a path other than `/`, no `.` or `..` segments, no fragment, no whitespace or
control character, only ASCII characters (an RFC 3986 URL is ASCII; an internationalised host must come as
punycode, which the consent page then shows as such, so one host cannot pass for another), and at most 2,000 characters (the cap on a redirect URI). It is compared as a plain string, never
normalised (draft §3). One whose host is any domain this server hosts (any SiteDomain row, local-only too, or
SERVER_NAME; the same test as `is_hosted_uri`) is refused, not only this domain's issuer (draft §10.1): the consent
page would otherwise say an app identifies itself as one of our own domains, which holds only as long as no route
ever answers member-controlled JSON (the Owner's decision, 2026-12-18). An app's document goes on a host this server
does not serve.

### 8.3 Fetching

- The document is fetched with `get_request`: its SSRF guard (draft §10.7), no redirects followed (§6), the
  standard 10-second timeout with no retry, `Accept: application/json` (§10.7.1), and at most **5 KB** read
  (§10.11; Owner, 2026-12-18). Only a 200 is a document.
- It is fetched on the first authorization or token request that names the URL, and again when its copy is due.
- **Cache (Owner, 2026-12-18):** a valid document is kept for its `Cache-Control: max-age`, but never less than
  **5 minutes** or more than **24 hours**. With no `max-age`, `no-cache` or `no-store`, 5 minutes. An error or
  invalid document is never kept (§6.2).

### 8.4 What a document must say

A JSON object, with:

- `client_id` equal to the URL it was fetched from (§4).
- No `client_secret` or `client_secret_expires_at`, and no shared-secret method in `token_endpoint_auth_method(s)`
  (§4.1). Not both `jwks` and `jwks_uri`.
- The token endpoint authentication method `none`. The methods are read from `token_endpoint_auth_methods_supported`,
  else `token_endpoint_auth_method`, else assumed `none` (§5). A singular method must also be in the list. Key-based
  methods (`private_key_jwt`) are not supported, so a document must include `none`.
- `grant_types` (default `["authorization_code"]`) including `authorization_code`, and `response_types` (default
  `["code"]`) including `code` (§6). These are the only grant and response a public client has here.
- `redirect_uris`: a non-empty list, each checked as at Mastodon registration. Each must match exactly (§4.2).
- `client_name` (at most 255 characters, else the URL's host), `client_uri` (shown as the website, checked as at
  registration) and `scope` (Mastodon scopes, `read` if absent; an unknown scope refuses the document). `logo_uri`
  is ignored: no logo is fetched or shown.

### 8.5 Failures

- **Terminal** (the document was read but is invalid, any status other than 200, 429 or 5xx, or it is over 5 KB):
  the client is unknown. Authorization shows the error page and sends nobody anywhere, and the token endpoint
  answers `invalid_client` (§6.1). The reason is logged at INFO.
- **Transient** (a network error, timeout, 429 or 5xx): a copy already kept is used, even if due (§6.1). Without
  one, authorization shows the error page with status 503, and the token endpoint answers 503
  `temporarily_unavailable`.

### 8.6 The client here

A valid document becomes an `OAuthApp` row whose `client_id` is the URL (the column is widened to 2,000) with no
secret, and `metadata_until` set to when it is due. A re-fetch updates the row, so codes and tokens keep working as
for any app. Such a client:

- authenticates at the token endpoint only with `none`; one that sends a secret is refused `invalid_client` (§5);
- uses only the authorization code grant, with PKCE S256 as every public client here;
- gets no refresh token, because refreshing needs a secret here and access tokens do not expire;
- is shown on the consent page by its name, with its host beside it (§10.6).

A token answer for a person (code or password grant) adds `activitypub_actor_id`, the person's actor id (the
profile's MUST and SHOULD).

### 8.7 Not done

- Refresh tokens for public clients, `private_key_jwt`, FEP-d8c2 actor ids as client ids, and RFC 7591 dynamic
  registration.
- Revoking a client's tokens when its document later fails (§6.1, a SHOULD for refresh tokens, which these clients
  never hold).

## Open

- **Owner:** the profile's scope URIs and RFC 9457 error bodies (the profile's MAY and SHOULD).

- **Owner:** whether C2S gets its own scope names, or its own kind of token, rather than the Mastodon ones (C1).
- **Owner:** whether the inbox GET is a permanent gap or a later stage.
