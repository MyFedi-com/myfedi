# A CMS page open to every visitor (2027-01-01)

## 1. Why

App stores ask for a page, outside the app, that tells people how to have their data deleted, and their reviewers and
automated checkers fetch it with no account. A site writes such a page in the CMS (`/data-deletion`, say). The bot
challenge (`app/anoobis_gate.py`) guards every signed-out GET, CMS pages included, and a checker that runs no
JavaScript never gets past it: it sees the challenge page, not the text it was sent to read. The privacy page is open
in both gates for the same reason; a data-deletion page has no route of its own to list beside it.

## 2. Prior art

- **The privacy page** (`main.privacy`, in login_gate `OPEN`): open to every signed-out visitor in both gates, with
  the ancient-browser tarpit rule applied as to every exempt request.
- **`CmsPage.members_only`** (2026-11-13): a per-page flag that the 404 handler, the nav links and the sitemap read.
  The new flag is its opposite and lives beside it.
- **`UNROUTED_OPEN`**: the only way an unrouted path (what a CMS page is to the router) is exempt today, by prefix.
  A prefix cannot name an admin's page, so the exemption is by exact path, from the pages themselves.

## 3. What changes

- **O1.** `CmsPage.open_to_all` (NOT NULL, default false; migration `d4a8c2e6f1b3`). Every existing page stays
  behind the challenge.
- **O2.** The admin CMS page form has a checkbox "Open to every visitor, with no bot check", in both interfaces, with
  the hint "Signed-out visitors read it without the bot check, as they do the privacy page. For pages that outside
  services must reach, such as a data-deletion page."
- **O3.** A page cannot be both members-only and open to every visitor. The form refuses to save both ticked
  (the error is on the new box); `flask cms import` refuses such a page. Should a row hold both anyway, members-only
  prevails: the gate does not open it, and the 404 handler sends the visitor to log in as before.
- **O4.** A signed-out GET or HEAD whose path is exactly the URL of a page with the flag on (and not members-only) is
  exempt from the challenge, as the privacy page is. The match is the 404 handler's: `request.path`, so a query
  string does not matter and a trailing slash is another path (which serves no page). Only a request no route matches
  is looked up: a routed path is never a CMS page.
- **O5.** An exempt request from an ancient browser still goes to the tarpit (`anoobis.ancient_elsewhere`), as any
  other exempt request does.
- **O6.** The open paths are one memoised set (`app.cms.open_page_urls`), so the gate asks the database at most once an
  hour; `cms_nav_links_changed`, which every save, delete and import already calls, forgets it.
- **O7.** The login gate needs no change: it already lets every unrouted request through to the 404 handler, which
  serves a CMS page to anybody unless it is members-only. So on a site that requires login, an open page is as
  readable signed-out as any other non-members-only page.
- **O8.** `flask cms export` gives `open_to_all`; `flask cms import` takes it, optional: a page given without it keeps
  the value it has (false for a new page), so files written before this change still import without switching it off.

## 4. Tests

The migration (up keeps existing pages closed, down drops the column); the form in both interfaces (the box renders
with its hint, saving it on add and edit, refusing it with members-only); the gate (on and off, members-only
interplay, a non-CMS path unaffected, HEAD, a query string, a trailing slash, the decision not asked); the ancient
browser sent to the tarpit from an open page; the memoised set forgotten when a page changes, with a real cache; the
login gate serving an open page on a site that requires login; export and import of the flag, its absence, and the
refusal of both flags.
