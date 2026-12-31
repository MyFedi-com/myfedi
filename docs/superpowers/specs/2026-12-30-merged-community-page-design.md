# The merged community page as one community

Date: 2026-12-30. Status: approved by the Owner, 2026-12-30, with all six proposals; phase 1 built 2026-12-30. The Owner's rulings are in §3;
what this spec proposed and the Owner then approved is marked **P1** to **P6** and listed in §10. Extends "The merged
view" in `2026-11-19-plain-community-names-design.md`, whose row "Header, sidebar, moderators, rules, events, actions:
the first member's" this replaces.

## 1. The gap

For a reader without instance details, a bare `/c/<name>` shows the posts and comments of up to 20 same-named
communities (the *members*) together. Everything around them is the first member's: banner, icon, description,
moderators, counts, flair, tags, events, search, RSS, Leave. So the page looks like one community but names only some of
its moderators, shows one community's rules as if they covered every post, and drops the reader out of the merged page
when they click a flair.

**The principle:** the page is one community. An instance is named only where the reader needs it to act or to judge:
who moderates, which rules apply, where a post will go, and which communities the page is made of.

Unchanged: readers with instance details on, a handle (`/c/<name>@<host>`), the microblogs community, a page with one
member, the REST and C2S APIs, and everything federated.

## 2. Prior art (checked 2026-12-30, in each project's source)

| Software | Combining communities | Rules |
|---|---|---|
| Lemmy 0.19 | None | No field; rules are written in the sidebar text, federated as `summary` and `source` |
| Lemmy 1.0 (development) | Multi-communities: a list somebody curates, with a description of its own (issue 818, closed 2025-06-17). Not by name, and no moderators or rules gathered from the members | No field: `sidebar` and a one-line `summary` |
| Mbin | None found in the files read | A `rules` field, federated only as text: the description with `### Rules` and the rules appended |
| PieFed (upstream) | Topics and feeds: curated lists of posts | A `rules` column its model calls unused; not federated |

A web search found requests to merge duplicate communities and no FEP for it. The objection raised most is ours too:
who moderates what, and whose rules apply. Hence the grouped lists in §4.2 and §4.3.

Taken from them: Mbin's convention, a heading that says "Rules", is the only machine-readable sign of rules that any
peer sends, and people write the same heading by hand on the others. No peer offers a list of a community's rules.

## 3. The Owner's rulings (2026-12-30)

- **R1. Rules:** the sidebar shows our local rules, if there are any, then one link per instance which fetches the
  original server's rules and shows them to the reader. "Local" is the local community of that name, if one exists.
- **R2. Counts:** nobody is counted twice.
- **R3. Banner and icon:** an admin setting, per domain: *local or first* (the default) or *random pick*. A random pick
  holds for an hour.
- **R4. Leave:** one Leave for every member, as Join has.
- **R5. Moderators:** the sidebar shows all the members' moderators.
- **R6.** Instance details only where necessary; one unified page everywhere else.

## 4. Behaviour

The members are `merged_view_members(name)`, which already leaves out what this reader may not see. Every part below
starts from that list and no other, so no moderator, rule, count or picture can reveal a hidden, blocked or private
community.

### 4.1 Header

- **Name:** the first member's title, as now.
- **Banner and icon (R3).** *Local or first*: the first member's; the first member is the local community whenever
  there is one. *Random pick*: one member's, the same for every reader who can see it, changing on the hour.
  - **P1:** a member without a banner is passed over for the next one in order, so the page has a banner if any member
    has one. The icon is chosen the same way, on its own.
  - The random order ranks members by a hash of (UTC hour, domain, `name_key`, community id). Nothing is stored, every
    worker agrees, and a reader who cannot see the winner gets the next one.
  - **Themes.** A member's own theme banner counts as that member's banner. If an admin chose this page's theme
    (`MergedViewTheme`), that theme's banner wins under both settings, as the more specific choice.
  - The page's preview picture (`og:image`) is the banner shown.
- **Counts (R2).** "N members here" is the number of distinct people with an account here who belong to at least one
  member, counted as `recount_subscribers` counts them (no bots, nobody banned). "N here this week" is the distinct
  people who posted, replied or voted in any member, counting the same activity the nightly job counts. The job fills
  a temporary table for every community, so the page has a query of its own, and a test holds the two equal.
  - Other servers report totals only, which cannot be checked for overlap, so they are not shown or added.
  - The counts are kept by the set of members and by what the reader may be shown, and counted again once they are an
    hour old (**P2**). Counting reads every comment in the communities, which took seconds on a large page, so a
    worker does it: the page shows the last counts, up to a day old, while new ones are counted, and leaves the
    figures out until there are some (§6).
  - Posts, comments and activity leave out what a reader like this one is never shown: followers-only and local-only
    content, and what the domain or a signed-out visit keeps out. A reader's own blocks and filters change no figure.
- **Join and Leave (R4).** In none: Join, as now. In some: "Join the other N", as now, and Leave. In all: Leave.
  - Leave leaves every member the reader is in and withdraws requests still waiting, with one Undo per remote member.
  - **P3:** it skips a community the reader moderates or owns, as leaving a single one already refuses, and the message
    names those skipped. If one of the members is private, a page asks first, as coming back needs approval.
  - Membership still handles each community on its own.
- **Notifications:** the toggle sets every member the reader is in; it reads as on only when all are.
- **Favourite:** unchanged. The menus already list a name once.

### 4.2 Moderators (R5)

- One "Moderators" section. Each member with moderators to show is a group headed by its instance's host, in the page's
  order, the local one first.
- Somebody who moderates several members appears once, in the first group they belong to, with the other hosts beside
  the name.
- The first three groups are open and the rest are behind "Show N more" (a `<details>`, so no script is needed).
- Each group carries its own Modlog link, and, where they apply now, its own "needs more moderators" and "have not been
  active recently".
- A member with `private_mods` shows "This community keeps its moderators private", and no names. A signed-out reader
  sees no local-only moderator, as now.

### 4.3 Rules (R1)

- A "Rules" section above Moderators, starting with one sentence: "Each post follows the rules of the community it was
  posted in."
- **Local rules** come first and in full: the local member's `rules` when that column has text, else the rules section
  of its description. No local member, or none written: this part is left out.
- **Then one link per other member:** "Rules on <host>".

**The rules page.** The link opens `/community/<handle>/rules`, a page of ours with the community's name and host, its
rules, and a link to the original page. With scripts it opens in place, under the link (htmx, as elsewhere); without, it
is an ordinary page.

- It fetches the community's actor document from its own server with `fetch_object_capped` (guarded against private
  addresses, capped in size and time, no redirects, signed only if the server demands it). The request names our server
  and never the reader.
- The answer is used only if it is a `Group` whose `id` is the community's stored `ap_profile_id`, letter case aside:
  that column is lower-cased, so the request goes to `ap_public_url`, the same id as its server wrote it. A server this
  site blocks, or has not allowed, is not asked. Its text (Markdown
  `source` first, else `summary`) goes through the same cleaning as a refreshed description.
- The page writes nothing to the database: refreshing a community stays the refresh task's work.
- The cleaned text is cached for an hour per community, and a failure for five minutes (**P4**), so readers cannot make
  us flood a server. Signed-out readers are also limited as search limits them (100 a day, 20 in 5 minutes).
- When the fetch fails, is refused, or is over the limit, the page shows the rules from the description we hold and
  says so: "We could not reach <host>. This is our last copy, from <date>."
- The same visibility gates as the community's own page (`visible_community_or_abort` and its NSFW gate). It is
  `noindex`, and its links are `nofollow`.

**Finding the rules in a description.** A pure function over the cleaned HTML:

1. A heading (`h1` to `h6`), or a paragraph that is only bold text, whose words include "rules" or "rule", or the word
   for it in a language the interface ships.
2. The section runs to the next heading of the same or a higher level, or to the end. A bold paragraph ranks below
   every heading and ends at the next bold paragraph or heading.
3. Several such sections: all of them, in order.
4. **P5:** none found: the whole description, under "<host> does not list this community's rules separately. This is
   its full description." An empty description says that no rules are published.

### 4.4 About

- The first member's description, without the section §4.3 shows as rules when it is the local one. When the first
  member is remote, the description is headed "From <host>", since it speaks for that community alone.
- Counts: "Members here", "Active this month" (distinct people, as above), "Posts" (a cross-post once, as the feed
  lists it) and "Comments" (a comment belongs to one community, so these add up).
- "Which communities" stays: the members by handle, now each with "View on original server".
- "Move community", "Retrieve a post" and "Refresh community information" leave this page. They act on one community and
  stay on that community's own page, one click away under "Which communities".
- "Posts older than N days will be removed" is shown only when it is true of every member, else beside the member it is
  about under "Which communities".

### 4.5 Reading

- **Cards:** unchanged; the page's cards already name no community.
- **Flair:** the sidebar lists the members' flair once per text, with the first member's colours. A flair clicked in
  the sidebar or on a card keeps the bare name, so the reader stays on the merged page. The filter already matches by
  text.
- **Tags:** those of all the members (`hashtags_used_in_communities`), with links that keep the bare name.
- **Events and Galleries:** upcoming events, and whether the Events tab is shown, cover all the members.
- **Search this community** searches all of them: a `merged=<name>` parameter that the search page resolves for its own
  reader, never a list of ids from the URL.
- **RSS and iCal:** `?merged=1` on the bare name's feed. Without it a feed answers as it does today, so nobody's
  subscription changes. These answers are cached and shared, so members are resolved as for a signed-out reader
  whoever asks.
- **Breadcrumbs, related communities and feeds** stay the first member's.

### 4.6 Posting

- "New post" asks which community in both UIs (today the classic one posts to the first without asking). Each choice
  shows its host, its members here, whether the reader has joined, and its rules link.
- It is offered when the reader may post in at least one member. Today a ban from the first member, or its being closed
  to all but moderators, hides the button even when others would take the post.
- One postable member: the button goes straight there. A signed-out reader is sent to log in, then back to the page.
- A ban message names the community it is about.
- The composer says "Posting to <title> on <host>" and links that community's rules, beside its posting warning.

### 4.7 A post's own page

A post belongs to one community. Its sidebar keeps that community's own moderators and gains its rules link. When the
name is shared, the moderators' heading names the host.

## 5. Structure

- **`app/merged_page.py`** (new): builds one object with what the templates need (pictures, counts, moderator groups,
  rules, flair, tags, events, join state). `show_community` calls it when `merged` is set, and both UIs read the same
  object, so they cannot disagree.
- **`app/community_rules.py`** (new): finding the rules (pure), and fetching and caching them.
- **Templates:** a merged version of the about box per UI, inside the existing `about_community` box, so each domain's
  and each reader's arrangement of the sidebar still holds.
- **Leaving** goes through `leave_community(..., bulk_leave=True)`, which sends each Undo from a task. It leaves waiting
  join requests alone, so withdrawing those is added beside it.
- **Setting:** `merged_pictures` on `DomainConfig` (`first` or `random`), in `SETTING_COLUMNS`, default `first`, on the
  admin's Misc page. A sister domain that leaves it blank has the default domain's. One migration, one nullable column.
- **No new import cycles** (the import ratchet).

## 6. Caching and speed

- The ETag for signed-out readers gains the picked pictures' ids and a digest of the sidebar (moderators, local rules,
  counts), so a new hour's pick, a new moderator or a changed rule is not answered with 304.
- With 20 members the page makes a fixed number of queries: one each for moderators (with their users), counts, flair,
  tags and events, never one per member. A test holds the number equal for 2 and for 20 members.
- No page view waits on another server. Only following a rules link fetches.
- No page view waits for the counts. A reader who finds none, or old ones, asks a worker for new ones, at most once in
  five minutes per page and kind of reader.

## 7. Security and privacy

- **Fetching:** only actor ids already stored (`ap_public_url`), never an address from the request; the guarded client; bounded by
  the hourly cache and the signed-out limit.
- **What comes back is hostile input:** size-capped, parsed as JSON, cleaned by `allowlist_html`, as stored
  descriptions are. The rules finder runs on the cleaned output and must take linear time on the largest answer
  the fetch allows.
- **The reader is not disclosed** to the other server. Pictures in fetched rules are treated as those in any
  description shown here.
- **Leave** is a POST with a CSRF token; the GET rules page changes nothing.
- **No script address:** an actor whose id is not an http(s) address is refused, and no page links to one stored before
  that: every link to an account or a community on its own server goes through `public_url()`.
- **No oracle:** a private or hidden member changes no count, group, message or picture for a reader who cannot see it.

## 8. Usability and accessibility

- Checked against H4 (the page behaves as one community, and both UIs alike), H5 (ask before posting; say who was
  skipped) and H8 (more groups on demand).
- WCAG 2.2 AA: section and group headings in order; links that make sense alone ("Rules on example.org"); rules opened
  in place are announced through a status region, and focus stays on the link; targets of at least 24 px.
- Works without scripts, on a phone 320 px wide, and in low-bandwidth mode (no banner).
- All new text is translatable, with plural forms.

## 9. Tests

- **Pure:** the rules finder (each heading level, bold paragraphs, several sections, none, other languages, Mbin's
  form, nested and hostile HTML, its running time); the hourly pick (the same for every worker, changes on the hour,
  falls to the next member, skips those without a picture).
- **Counts:** somebody in three members counts once; bots and banned people never; a private member the reader is not in
  adds nothing.
- **Moderators:** grouped, listed once, private lists, local-only moderators, signed-out readers.
- **Rules page:** a real answer, a wrong `id`, not a `Group`, 401 then signed, 404, timeout, oversized, a cached answer,
  a remembered failure, the limit, and every visibility gate.
- **Leave:** in all, in some, a waiting request, a moderator, an owner, a private member, a remote member whose server
  is gone.
- **Both UIs:** each row of §4, signed in and out, instance details on (nothing changes), one member (nothing changes).
- **Feeds:** a signed-in reader's private community never reaches the shared cache; a feed without `merged` is
  unchanged.
- Fuzz seeds for the new routes, and browser checks of the layout with a local and two remote communities of one name.
- Coverage stays at 100%.

## 10. Proposals, approved by the Owner 2026-12-30

| | Proposal | Why |
|---|---|---|
| P1 | A member without a banner or icon is passed over for the next | A blank header when another member has a picture serves nobody |
| P2 | Counts kept for an hour | The weekly count reads posts, replies and votes; an hour matches the banner |
| P3 | Leave skips communities the reader moderates or owns and says so, and asks first if one is private | Neither can be undone by joining again |
| P4 | Fetched rules kept for an hour, a failure for five minutes; signed-out readers limited as in search | Protects other servers and ours, with limits already in use where there are any |
| P5 | No rules heading found: show the whole description, and say so | Lemmy and PieFed send nothing more exact; guessing could show the wrong text as rules |
| P6 | Build in the order of §11 | Each phase is useful alone |

## 11. Phases

1. **Moderators, rules and About** (§4.2 to §4.4), with the rules page and distinct counts.
2. **Header and Leave** (§4.1), with the admin setting and its migration.
3. **Posting and reading** (§4.5 to §4.7): the classic chooser, flair, tags, events, search, feeds, the composer.

Each phase ships with its tests, updates `2026-11-19-plain-community-names-design.md` and
`docs/CHANGES-since-v1.9.6.md`, and has a security review before it merges.

## 12. Not in this spec

- Site-wide rules of other servers (a server's own rules, beside a community's). R1 is about the community.
- A separate Rules field in a community's settings. Moderators write rules in the description today, and §4.3 reads
  them there.
- The mobile app and the C2S API. The app would need this grouping from the server to match.
- Merging communities whose names differ, or by title.
