# C2S stage 27: blocking communities, servers and websites, muting people, and keyword filters

**Status:** accepted design (the Owner's decisions and approval of 2026-12-26, §4); behaviour in §5. **Date:** 2026-12-26.
**Follows:** `2026-12-20-c2s-block-report-design.md` (B1–B4: `blocked`, a person's `Block` and its `Undo`),
`2026-12-20-c2s-communities-read-design.md` (K3: a community as the owner's reads list it) and
`2026-12-21-c2s-timelines-read-design.md` (the lists built on the website's listings).

## 1. The gap

A C2S client can block a person (B3) and nothing else. The website and the Mastodon API this server serves can also
block a community, a server (`InstanceBlock`) and a link's website (`DomainBlock`); the Mastodon API can mute a
person (`UserMute`) and make, change and delete keyword filters (`Filter`, `app/mastodon/filters.py`). The lists a
C2S client reads already leave out what the owner blocked (`app/reads/viewer.py` `Restrictions`), but they apply no
keyword filter: the website applies those only when it draws a page, and the Mastodon API leaves them to its clients.

## 2. Prior art (checked 2026-12-26)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub §6.9 | `Block` of an actor, never delivered to it | Recommendation |
| ActivityStreams vocabulary, `Ignore` | "Indicates that the actor is ignoring the object" | Recommendation |
| FEP-c648, Blocked Collection | `blocked`: the actors one blocks, readable by its owner only | Draft |
| swicg/activitypub-api (pfefferle), user goals | Domain blocking and muting listed as goals ("stay connected while not seeing the muted actor's activities"); nothing specified | Open |
| FEPs on keyword filters, server blocks or mutes | None found | Nothing found |
| Mastodon API (served here): `/api/v2/filters`, `/api/v1/domain_blocks`, `/api/v1/mutes` | Filters matched on the server since 4.0, each status marked `filtered` with the filter's title and action (`warn`, `hide`, `blur`; unknown ones read as `warn`); domain blocks of servers; mutes with a duration and whether notifications are muted | Shipping |
| Lemmy API | Blocks of communities, servers and people; no keyword filters (its apps filter on the device) | Shipping |
| pyfedi's website | Block a community, a server, a website; filters with home, community posts and comments, "hide with a warning" or "hide completely", an end date | Ours |

**Libraries:** none needed. Every action exists in the shared code (`block_community`, `block_remote_instance`,
`block_domain`, `mute_user` and their undoing; `Filter` with the Mastodon API's checks).

## 3. Options

- **Lists:** one collection per kind (chosen: a client lists, and unblocks, one kind at a time, and a website is no
  actor), or every actor in FEP-c648's `blocked` (communities and servers are actors, websites are not; and today's
  clients read `blocked` as people).
- **Muting:** an outbox `Ignore` (chosen: AS2's own term for it, undone by `Undo` as a `Block` is), or a flag on a
  `Block`.
- **Filters:** `Filter` objects in a collection written through the outbox with `Create`, `Update` and `Delete`
  (chosen: the one write path every C2S write here takes), or a REST endpoint of our own.
- **Matching:** on the server, marking each listed item (chosen by the Owner, §4.4), or in the client.

## 4. Decisions (the Owner, 2026-12-26)

1. A member can block a community, a server and a link's website, and mute a person, and lists each with a way to
   undo it.
2. Keyword filters are made, changed and deleted from a client, the same filters as the website's.
3. A filtered item shows as its filter says: one set to warn is listed marked with the filter's name; one set to hide
   completely is left out.
4. Filters are matched on the server, with the website's own matcher (`blocked_by_content_filter`).
5. At approval (the Owner, 2026-12-26): (a) the scopes are Mastodon's own, `read:mutes`/`write:mutes` and
   `read:filters`/`write:filters` (an app signed in before must sign in again for those two; blocks keep
   `read:blocks`/`write:blocks`); (b) a mute lasts until undone and also mutes their notifications, as Mastodon's
   default (`mute_user(notifications=True, duration=0)`).

Technical choices: the filters' limits are the website's (a title of 3 to 50 characters, keywords in 500 characters,
at least one of the three places); a server is named by its root address, `https://{host}/`.

## 5. Behaviour

- **F1, discovery.** The owner's actor document names `blockedCommunities`, `blockedServers`, `blockedWebsites`,
  `muted` and `filters` (`{actor}/blocked/communities`, `…/blocked/servers`, `…/blocked/websites`, `{actor}/muted`,
  `{actor}/filters`), in secure mode's minimal document too, addresses only, beside B1's `blocked`. Their terms, and
  `Filter`, `keywords`, `places`, `action` and `filtered`, are in the owner's `c2s` namespace.
- **F2, the lists.** Each is read by its owner alone (`private, no-store`), with the token and unsigned in secure mode
  as every owner read (`BEARER_READ_ENDPOINTS`), each filter too (F6): the collection names its first page,
  `?page=1`; pages are numbered (to 1000), the latest first, `next` while more remain. A community as K3 lists it
  (with `joined`); a server as `{"type": "Application", "id": "https://{host}/", "name": host}` (one hidden on this
  storefront is not listed); a website as `{"type": "Link", "href": "https://{domain}/", "name": domain}`; a muted
  person as B2's people, an expired mute not listed. Scopes `read:blocks` for the three blocks, `read:mutes` for
  `muted`, `read:filters` for `filters`. Refusals as B2 (no or a bad token 401, another's or a missing scope 403);
  a browser goes to the website's filter page.
- **F3, blocks.** An outbox `Block` whose `object` is a `Link` blocks its `href`'s domain (`block_domain`: one no post
  here links to is `unknown object`, this server's own 403); one whose `object` is `https://{host}/` (or an object
  with that `id`: no path but `/`, no query, no fragment) blocks a server this server knows (`block_remote_instance`:
  the owner's own server 403); one naming a community this server knows, not banned or hidden here, blocks it
  (`block_community`). A person stays B3; anything else is `unknown object` (422, as every outbox refusal of
  something absent). Blocking again changes nothing; nothing is delivered and the activity is logged without
  addressing, so no one is served it. Scope `write:blocks`.
- **F4, unblocking.** An `Undo` of such a `Block`, embedded or by its id, lifts it: a community the owner blocked is
  found even if banned since; one not in force is lifted already; a server or website never known here is
  `unknown object`. A community, server, website or person hidden on the side of the server the request comes to is
  answered as one never known, by a block (F3), an undo (F4, F5) and the lists (F2) alike, never as this server's
  own, so that none tells whether a hidden one exists.
- **F5, muting.** An outbox `Ignore` whose `object` is someone else this server knows and may name mutes them until
  unmuted, their notifications too (§4.5b; admins and staff may be muted, as the Mastodon API allows); `Undo` of it
  unmutes, finding someone muted even if banned since. Scope `write:mutes`, for the `Undo` too. An `Ignore` of
  anything else is stage 11's (M9), hiding a conversation, with its own scope, and its `Undo` is `unsupported
  activity`. The timelines and notifications already leave muted people out.
- **F6, filters read.** `filters` lists the owner's filters, newest first, an expired one included (its `endTime`
  shows it), each `{"type": "Filter", "id": "{actor}/filters/{n}", "name": title, "keywords": [...], "places":
  ["home", "posts", "comments"], "action": "warn" | "hide", "endTime": "YYYY-MM-DD" (absent: no end)}`; a GET of
  one's id answers it, 404 for any other. Scope `read:filters`.
- **F7, filters written.** An outbox `Create` of a `Filter` makes one; `Update` of one with its id replaces every
  field (each as on Create); `Delete` of its id deletes it. The answer is the activity, its `object` the filter as F6
  lists it (the deleted one's address for `Delete`). The website's checks: a name of 3 to 50 characters; keywords a
  non-empty list of one-line words or phrases, 3 to 500 characters together; places a non-empty list of the three;
  action warn (the default) or hide; `endTime` a date after today. A refusal is 400 with why; another's filter or none
  is `unknown object`. The owner's filter caches are cleared, as the website's filter page clears them. Scope
  `write:filters`.
- **F8, filtered items.** The owner's lists apply the filters the website applies to the same page: the timelines
  (Following, Local, Federated, the joined communities' posts, sorted or not) and search take the home feed's; a
  community's posts (sorted or not), a tag's posts and Tube take the community posts'; a thread's comments take the
  comments'. Matching is the website's (`blocked_by_content_filter`: a post's title, a comment's body, whole words or
  phrases, any case), with filters in force today (an `endTime` of today or before is past, as the website's). A post
  caught by a "hide completely" filter is left out; any other caught item is listed with `filtered`, the filter's
  name; a comment is always listed marked, as the website collapses one whatever the filter (R168). The owner's own
  are never filtered. A page left shorter by a hidden post keeps its `next`. The inbox, outbox, notifications, saves,
  a person's posts and `proxyUrl` are not filtered, as the website's profile and saved pages are not.
- **F9, logged.** Each block, mute and filter change in the app's log with the account and the kind, never what it
  names nor a keyword.

## 6. Tests

Each of F1–F9: discovery in both actor documents; each list's pages, order, scope and owner-only refusal; each kind
of `Block` and `Undo`, the own server's refusal, an unknown server or object; `Ignore` and its refusals; filters made,
changed, deleted and refused with the website's checks; each list marking a warn filter and leaving out a hide one,
in each place, an expired filter applying nowhere, the owner's own posts never filtered; the log holding no keyword.
