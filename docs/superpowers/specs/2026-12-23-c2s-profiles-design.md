# C2S stage 19: people's profiles, and the owner's own

**Status:** accepted design (the Owner's decisions and approval of 2026-12-23, §4); behaviour in §5.
**Date:** 2026-12-23. **Follows:** `2026-12-20-c2s-communities-read-design.md` (stage 6, whose option A and collection
shape this repeats), `2026-12-21-c2s-media-design.md` (M2's picture rule, M3's inline people) and
`2026-12-20-c2s-edit-design.md` (an `Update` through the outbox).

## 1. The gap

A C2S client sees people only as the authors embedded in what it reads (M3: `id`, `name`, `preferredUsername`, `icon`)
and as conversation participants. It cannot show a person's profile (their about text, cover, posts and comments),
and the owner cannot change their own display name or about text through the C2S API:

- A person's actor document is a server-to-server route: under secure mode an unsigned GET is refused, a remote
  person's actor is on another server, and neither outbox holds what this server holds and lets its members act on.
- The outbox's `Update` edits posts, comments and direct messages only (E1); an `Update` of a `Person` is refused.

## 2. Prior art (checked 2026-12-23)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub (W3C Recommendation, 2018) §6.3.1 | A client's `Update` is a partial update: the properties it names replace the stored ones, the rest stay. Removing a property by `null` is described | Recommendation |
| w3c/activitypub#477 | Removing a property through a C2S partial update cannot work as written and should be deprecated | Open issue (2024; flagged for discussion, 2026-02) |
| SWICG ActivityPub API task force, "Basic Profile for ActivityPub API Servers" | Initial draft (2026-05-19) with very few requirements; whether it covers profile edits was not checked | Draft |
| ActivityPub §4.1 `endpoints.proxyUrl` | The client asks its server to fetch a remote object | In the spec, rarely built; a later stage here (stage 6 §4) |
| Mastodon API (pyfedi serves it) | `GET /api/v1/accounts/:id` and `/statuses`; `PATCH /api/v1/accounts/update_credentials` (scope `write:accounts`) sets the display name and note | Shipping |
| Lemmy, PieFed alpha API | A person's details with their posts and comments in one read (`user` / `GetPersonDetails`) | Shipping, not C2S |
| pyfedi's own website | The profile page lists a person's posts and comments under the viewer's gates (`app/user/utils.py`) | Ours |

**Libraries:** none is needed. The profile page's gates, the Mastodon API's `set_profile_text` and `federate_profile`,
the rendering of a post as a `Create` (stage 2 I4) and of a comment (stage 7's comments read), and M2/M3 all exist.

## 3. Options

- **A. The server's own view, as stage 6: owner reads with the token, built from what this server holds. Chosen.**
  What is listed can be liked and replied to through the outbox, and the server's rules decide what is shown.
- **B. `proxyUrl`.** A later stage, as for communities.
- **C. The client fetches the person's actor and outbox itself.** Refused by secure mode, impossible for remote people.

## 4. Decisions (the Owner, 2026-12-23)

1. A profile shows the person's picture, name, handle and about text, with two lists: their posts and their comments.
2. Remote people: what this server holds (option A); `proxyUrl` stays a later stage.
3. The owner edits their display name and about text from a client now; the picture waits for a C2S upload stage.
4. The client offers Follow, Message, Block and Report on a profile, each through the existing outbox activities.
5. The longest about text an `Update` may set is 1,000 characters, as the website's profile form allows (rather than
   the Mastodon API's 5,000), so what a client writes can always be edited on the website too.
6. A deleted or banned account answers 404 (P2), unlike the website's profile page, which shows it to signed-in
   people with a warning: approved as drafted.

Technical choices made while designing (no policy values introduced): the lists' page size is the outbox's (50),
newest first, with stage 6's keyset paging; a person is named by the address the client already has (`?id=`), so no
internal number is exposed; the display name's limit is 255, as both the website and the Mastodon API have it; the
scope for the edit is `write:accounts`, which `update_credentials` already uses, rather than widening
`write:statuses`.

## 5. Behaviour

- **P1, discovery.** A local person's actor document names `person` (`<actor id>/person`), and its `@context`
  (stage 5's `c2s` namespace) defines `person`, and `posts` and `comments` (`@type: @id`). Secure mode's minimal
  document keeps `person` (its address only), as it keeps `communities`.
- **P2, a person.** A GET of `person?id=<actor id>`, asking for ActivityStreams with the owner's usable token, answers
  the person this server knows by that id (local or remote, as `known_actor` finds them; the owner's own id included)
  as a `Person` (or `Service` for a bot): `id`, `preferredUsername`, `name` when set, `summary` (their about text as
  HTML, when they have one and their posts are not silenced, as the actor document gives it), `icon` and `image`
  under M2's rule (this server's copies, else left out), `url` (their profile page on the owner's domain), `posts`
  (P3's address for them) and `comments` (P4's). For the owner's own id it also carries `source` (`content`, the
  about text as Markdown; `mediaType` `text/markdown`), as their actor document does. An id this server does not
  know, a deleted or banned person, a local-only account the owner may not see, or no `id`, answers 404, as for one
  that does not exist. Scope `read:statuses`.
- **P3, their posts.** `person/posts?id=<actor id>` is a collection of the person's posts as this server shows them to
  the owner, newest first: stage 6's collection and page shape (K3), items each the `Create` of a post rendered as the
  owner's other reads render it (I4, with M2 and M3). It holds what the shared listing of a person's posts holds
  (`Listing(person_id=…, profile_privacy=True)`, which the API reads use): not deleted, readable by the owner (its
  audience; no role exempts anyone from that, D19), local-only and private-community posts only as the owner may see
  them, and only what the person's profile privacy shows, from which, as on the website's profile, the person
  themselves and those whose role lets them view user details are exempt. `next` is `?id=…&page=true&max_id=<post id>`.
  P2's 404s apply. Scope `read:statuses`.
- **P4, their comments.** `person/comments?id=<actor id>`, as P3 for the person's comments
  (`CommentListing(person_id=…, profile_privacy=True)`), each rendered as the comments read renders a comment (stage 7), newest
  first.
- **P5, who may read.** As stage 6's K6: no Bearer token or an unusable one, 401 `invalid_token`; without the scope,
  403 `insufficient_scope`; another person's token or an app's alone, 403. Secure mode lets a Bearer through to the
  three routes (`BEARER_READ_ENDPOINTS`). Every answer carries `Cache-Control: private, no-store` and `Vary: Accept,
  Authorization`; a browser is sent to the owner's page.
- **P6, the owner edits their profile.** The outbox accepts an `Update` whose `object` is a `Person` (or `Service`)
  with the owner's own id; any other actor's id is refused (403), as E1 refuses another's post. It is a partial update
  (ActivityPub §6.3.1): `name`, when present, replaces the display name (text; blank clears it, so their user name
  shows); the about text, when given, replaces theirs: `source.content` when `source.mediaType` is `text/markdown`,
  else `summary` read as HTML into text (`html_text`). Other properties are ignored (the cover, fields and
  flags stay the website's and the Mastodon API's; the picture is taken since stage 20 as U9 of
  `2026-12-23-c2s-media-upload-design` says). No property is removed by `null` (w3c/activitypub#477): a `null`
  value is refused (400). Limits: the name at most 255 characters, the about text at most 1,000 (§4.5); longer is
  refused (400 `Validation failed: …`), and nothing changes. Saved through `set_profile_text`, then `federate_profile`,
  as `update_credentials` does. The answer is the served `Update` with the owner's person as P2 renders it. Scope
  `write:accounts`.

## 6. Not in this stage

`proxyUrl`; changing the picture or cover (a C2S upload stage); profile fields, pronouns, flags; a person's followers,
following, moderated communities or counts; a list of the owner's own deleted posts.
