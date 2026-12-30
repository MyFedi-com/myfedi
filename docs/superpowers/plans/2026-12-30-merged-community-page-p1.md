# Merged community page P1: moderators, rules and About, implementation plan

**Goal:** phase 1 of the spec: on a merged page, every member's moderators grouped by host (§4.2), our local rules and
a link per instance that fetches the others' (§4.3), and an About box that speaks for the whole page, with distinct
counts (§4.4). Banner, icon, Leave, posting, flair, search and feeds are P2 and P3.

**Spec:** `docs/superpowers/specs/2026-12-30-merged-community-page-design.md` (approved by the Owner 2026-12-30, R1 to
R6 and P1 to P6).

**Branch:** `feat/merged-community-ux`, in a worktree under `.claude/worktrees/`. No migration in this phase.

## Decisions

- **Three modules, no Flask in the first:** `app/rules_text.py` finds rules in cleaned HTML (pure);
  `app/community_rules.py` fetches, checks and caches them; `app/merged_page.py` gathers what the merged page shows.
  `app/plain_names.py` stays the only place that decides who the members are.
- **Header counts move into this phase** from P2. They read the same numbers as About, and a page that gave two
  different member counts would be wrong in between.
- **The words for "rules"** are a fixed table in `rules_text.py`, one entry per language in `app/translations`, taken
  from the catalogues' own "Rules" where translated. Not `_('Rules')` at run time: the description's language has
  nothing to do with the reader's.
- **Parsing** is BeautifulSoup (already required), over top-level blocks only, so a heading quoted inside a list or a
  blockquote is not taken for the community's own.
- **What is cached** is the cleaned HTML of the rules, or the fact of a failure, under the community's id. Never
  anything about the reader.
- **`community_moderators` is not reused** for the members: it is one query per community. One query loads all.

## Tasks

Each task starts with its tests, seen to fail, and ends with `./scripts/run_tests.sh <its test files>` and `ruff check`.

### 1. Finding rules in a description

**Files:** `app/rules_text.py`, `tests/test_rules_text_no_db.py`, a target in `tests/fuzz/`.

- [ ] Tests: each of `h1` to `h6`; "Rules", "Community rules:", "The Rules", "Rule list"; not "Ruler" or "Unruly"; a
  bold-only paragraph, and a paragraph that is only partly bold (not a heading).
- [ ] Tests: the section ends at the next heading of the same or a higher level, keeps deeper ones, or runs to the end;
  a bold paragraph's section ends at the next bold paragraph or heading; several sections come back in order.
- [ ] Tests: Mbin's exact form (`### Rules` appended to a description, through `markdown_to_html`); every language in
  the table; every directory of `app/translations` has an entry.
- [ ] Tests: none found gives None; empty input gives None; the description without its rules section
  (`without_rules`) loses that section and nothing else.
- [ ] Test: time grows linearly up to `FETCH_MAX_BYTES` (thousands of headings, deep nesting).
- [ ] Implement `rules_section(html) -> str | None` and `without_rules(html) -> str`.

### 2. Local rules, and fetching the others'

**Files:** `app/community_rules.py`, `tests/test_community_rules.py`.

- [ ] Tests, `local_rules(community)`: the `rules` column when it has text (as cleaned HTML), else the description's
  section, else None.
- [ ] Tests, `fetched_rules(community)`: Markdown `source` preferred over `summary`; plain text wrapped as a refreshed
  description is; hostile HTML cleaned; no section gives the whole description and says so (P5); an empty one says so.
- [ ] Tests, refused answers: a different `id`, not a `Group`, not JSON, 404, a timeout, over the size limit, a hosted
  domain. A 401 is asked again signed. Each refusal falls back to the stored description, with `ap_fetched_at`.
- [ ] Tests, caching (P4): a second call within the hour makes no request; a failure is remembered for five minutes; a
  Redis failure means a fetch, not an error. Nothing is written to the database.
- [ ] Implement, with `fetch_object_capped` and the stored `ap_public_url` only (`ap_profile_id` is lower-cased). Take the step that turns an actor
  document into a description out of `refresh_community_profile_task` if it can be shared without an import cycle;
  otherwise pin the two together with a test.

### 3. The rules page

**Files:** `app/community/routes.py`, `app/templates/community/community_rules.html`,
`app/templates/ui/modern/community/community_rules.html`, `tests/test_community_rules.py`, a fuzz seed.

- [ ] Tests: `GET /community/<handle>/rules` for a local and a remote community; htmx gets the fragment, a browser the
  page; `noindex`; the link to the original; the "last copy, from <date>" notice.
- [ ] Tests: every gate of the community's own page: banned, hidden here, private to a non-member, switched off, NSFW and
  NSFL signed out, a private instance signed out. None of them makes a request to the other server.
- [ ] Tests: signed-out readers get "100 per day;20 per 5 minutes", counted only when a fetch would be made. Over it,
  the page answers with our stored copy, not an error.
- [ ] Implement; add the committed fuzz seed.

### 4. What the merged page gathers

**Files:** `app/merged_page.py`, `tests/test_merged_page.py`.

- [ ] Tests, moderators: groups in the members' order, the local one first; somebody in several listed once with the
  other hosts; `private_mods` gives a group without names; deleted accounts left out; local-only moderators hidden
  signed out; "inactive" and "needs moderators" per group.
- [ ] Tests, counts (R2, P2): one person in three members counts once; bots, banned accounts and banned memberships
  never; weekly and monthly activity counts a person who posted in one member and voted in another once; kept an hour
  by the set of members; a private member unseen by the reader changes no count.
- [ ] Tests, posts and comments: a cross-post among members once; deleted ones never.
- [ ] Test: the number of queries is the same for 2 and for 20 members.
- [ ] Implement `merged_page(members)`, returning one frozen dataclass both UIs read. The nightly job
  (`calculate_community_activity_stats`) fills a temporary table for every community, so the page has a query of its
  own; a test holds the two equal.

### 5. The sidebar, in both UIs

**Files:** `app/community/routes.py`, `app/templates/_side_pane.html`, a new classic partial,
`app/templates/ui/modern/community/community.html`, a new modern partial, `tests/test_plain_names.py`,
`tests/test_merged_page.py`.

- [ ] Tests, both UIs, signed in and out: Rules (the sentence, local rules, a link per other member), then Moderators
  (three groups open, the rest in `<details>`, a Modlog link each), then About.
- [ ] Tests, About: a remote first member's description headed "From <host>"; the local one's without its rules section;
  "Members here", "Active this month", Posts and Comments from `merged_page`; the same members figure in the header.
- [ ] Tests, "Which communities": "View on original server" per member; retention per member unless true of all; Move,
  Retrieve and Refresh gone from the merged page and still on `/c/<name>@<host>`.
- [ ] Tests: nothing changes with instance details on, for a handle, for one member, or for microblogs.
- [ ] Test: the signed-out ETag changes with a moderator, a local rule or a count, and not otherwise.
- [ ] Implement inside the existing `about_community` box, so sidebar arrangements hold.

### 6. A post's own page

- [ ] Tests, both UIs: the community's rules link; the host in the moderators' heading when the reader has instance
  details off and the name is shared; no host otherwise.
- [ ] Implement.

### 7. Verification

- [ ] Browser checks with a local and two remote communities of one name: 320 px, 1280 px, both UIs, no scripts, low
  bandwidth, and the accessibility checks in `tests/ui/`.
- [ ] Security review of the branch: the fetch, the cleaning, the gates, the counts as an oracle.
- [ ] Full suite, once no other suite is running. Coverage 100% for the three new modules, with floors in
  `coverage_floors.ini`. The import ratchet does not rise.
- [ ] Update `2026-11-19-plain-community-names-design.md`, the spec's status and `docs/CHANGES-since-v1.9.6.md`.

## Risks

- **`community.html` and `_side_pane.html` are busy files.** Partials keep the change small, and the branch is rebased
  on `main` before each merge. No other open branch touched them on 2026-12-30.
- **The weekly count is the page's one heavy query.** Measured 2026-12-30 on generated data (200,000 posts, 2,000,000
  votes): 0.2 s for 20 communities, once an hour. If it is
  slow even hourly, show the figure only once the nightly job has filled it.
- **Counts fall visibly** where a remote total used to show. That is R2's intent; say so in the release note.
