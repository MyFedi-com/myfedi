# Link previews for fediverse servers on a members-only domain

**Status:** accepted design (the Owner's decision of 2026-12-20: the handle-only form, §4).
**Date:** 2026-12-20. **Follows:** `app/usage_stats.py` ("Fediverse servers sent to the login page"), secure mode
(`app/activitypub/entitlement.py`, `MINIMAL_ACTOR_FIELDS`).

## 1. The gap

On a domain that requires login to browse (`private_instance`), a signed-out request for a community page (`/c/<name>`)
or a profile (`/u/<name>`) with a browser's Accept header is redirected to the login page. Fediverse servers fetch
these pages that way to build a link preview when one of their members posts the link, or to check a profile. They
then show their members the login page in place of the page linked: the admin home page's usage table counts these
redirects by fediverse software and endpoint.

## 2. Prior art (checked 2026-12-20)

| Source | What it says or does | Status |
|---|---|---|
| Lemmy, Mastodon, Friendica link previews | Fetch the linked page signed out, without an HTTP signature, and read its Open Graph tags (`og:title`, `og:description`, `og:site_name`). | Shipping |
| Discourse (private site) | A page behind login is not previewed: the fetcher gets the login page. | Shipping |
| Mastodon authorized fetch ("secure mode") | Unsigned ActivityPub fetches are refused; actor documents are served in a minimal form so signatures can be checked. | Shipping |
| Signed link previews (Mastodon proposal, renchap's gist) | Previews generated once, by trusted sources, and signed. | Proposal |

No server found serves a reduced preview of a page behind login. The fetch is unsigned, so nothing in it identifies
the server beyond its User-Agent, which anyone can send.

## 3. The rule: a preview reveals nothing an unsigned fetch does not

Anyone can send a fediverse User-Agent, so whatever the preview shows is in effect public. It may show only what an
unsigned ActivityPub fetch of the same actor on the same domain already shows:

- the domain must federate (on a domain that does not, that fetch is a 404 and the actor does not exist to others);
- the actor must be one that fetch serves: a local community that is not local-only, private or another hosted
  domain's, a local user who is not local-only, deleted, banned or another hosted domain's. Anything else keeps
  today's answer (the login page, or the page's own 404);
- under secure mode the unsigned fetch gets the minimal document (`preferredUsername`, no name, summary or icon). The
  site's name is public in NodeInfo (`metadata.nodeName`).

## 4. The Owner's decision

Of three options (handle-only; name, summary and icon despite secure mode; none) the Owner chose the handle-only
preview: the same form whether or not secure mode is on, as the actor's display name, summary and icon are what secure
mode withholds.

## 5. Behaviour

F1. A GET for `activitypub.community_profile` or `activitypub.user_profile` that is signed out, not an ActivityPub
request, on a domain that requires login to browse and federates, from a User-Agent that `usage_stats.agent_family`
names as fediverse software, for an actor §3 allows, is answered 200 with a preview page instead of the login redirect.

F2. The page has `og:title` the actor's handle (`!name@host` for a community, `@name@host` for a user), `og:description`
"A community on <site name>" or "An account on <site name>", `og:site_name` the site's name, `og:url` the page's
canonical URL, `og:type` `website`, `robots` `noindex`, and a body naming the handle with a link to log in. No script,
no stylesheet from the site, nothing else of the actor.

F3. The response carries `Vary: Accept, User-Agent` and `Cache-Control: no-store`: the same URL answers a browser with
the login redirect.

F4. Everything else is unchanged: a browser, a signed-in member, an open domain, an ActivityPub request, a domain that
does not federate, an actor §3 does not allow, a remote actor's handle, a HEAD request.
