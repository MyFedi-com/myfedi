# Finding and following hashtags and servers in the modern UI — design

Date: 2026-12-12. Status: approved (owner 2026-12-12; TD7's rail count is applied by analogy to TD3 and awaits
confirmation; TD9's Mastodon API question is open).

## Why

In the modern UI it is hard to find a hashtag and follow it, and Microblog mode's side column offers no way to
discover new hashtags or servers:

- Following a hashtag works (`FollowedTag`, `POST /tag/<name>/follow`, ruling R7), but nothing in the modern UI lists
  the hashtags a member follows. The tag page is the classic one inside the modern shell, and its Follow button needs
  the classic `send_post` script.
- Microblog mode's Following timeline never shows posts with a followed hashtag. The setting "Show posts with the
  hashtags I follow in my home feed" (`User.home_followed_tags`) applies only to the classic home feed.
- The side column has "Quiet friends" and "Servers you follow", the server views (`/c/microblogs@<host>`) the member
  already joined. Nothing in it suggests a hashtag or a server the member does not know yet.
- `/tags` lists every hashtag the server knows, alphabetically, 100 per page. That is a dump, not a way to find one.

## Rulings (owner 2026-12-12)

| # | Ruling |
|---|---|
| TD1 | Following's posts include microblog posts carrying a hashtag the member follows, when `home_followed_tags` is on. The one setting governs both feeds; its label and hint say so. |
| TD2 | "Servers to explore" suggests servers of people the member follows first, ranked by how many of them live there, then fills from the servers most active in the past week, ranked by distinct authors of microblog posts the member may list. The week is the trends' (`app.reads.trends`). |
| TD3 | Each discovery card in the side column (Trending hashtags, Servers to explore) shows 5, with a "See more" link to a full list. |
| TD4 | The tag page gets a modern template, with a prominent Follow / Unfollow and Feature / Remove button. |
| TD5 | `/tags` in the modern UI becomes a directory: the hashtags the member follows, this week's trending hashtags, and search, above the alphabetical list. |
| TD6 | The rail (the main navigation) lists the hashtags the member follows. |
| TD7 | The rail shows the 5 most recently followed, then "All hashtags", a link to `/tags`. (By analogy to TD3; *owner to confirm*.) |
| TD8 | The modern tag page lists microblog notes (`Post.private`, their marker) with the other posts, as notes. The classic page and the RSS feed still leave them out. |
| TD9 | Trending hashtags in the modern UI count microblog posts, which the All listing (and so `app.reads.trends`) leaves out: a hashtag found in Microblog mode is one its notes use. The Mastodon API's trends are unchanged (*owner to decide*). |
| TD10 | In Servers to explore and its list (`/timeline/servers`) the server view's button says Follow and Unfollow, not Join and Leave (owner 2026-12-13). The form sends `wording=follow` so the htmx swap says the same; the server view's own page keeps Join and Leave. |

## Design

### Following timeline (TD1)

- `app.reads.timeline` gains `_tagged_posts(user, restrictions, muted)`: microblog posts (`_microblog_posts()`,
  `feed_posts_clause()`) the member may list, carrying a tag in the member's `FollowedTag` rows (bounded at
  `MAX_FOLLOWED_TAGS`), not by a muted author, not banned tags. It is empty unless `user.home_followed_tags`.
- `following()` and `live_following()` take it as a fourth source. A post that two sources bring (an author the member
  follows, and a followed tag) appears once: the author's entry wins. It uses the posts' keyset (kind 0), so the
  cursor and "You're caught up" need no change.
- An entry brought only by a hashtag says why: "#tag", the first followed hashtag it carries, linked to the tag page.
- The setting's label becomes "Show posts with the hashtags I follow in my home feed and Following timeline"; the
  modern settings hint names Following.

### Side column (TD2, TD3)

`ui/modern/timeline/timeline.html`'s side column, for members, in this order: Quiet friends, **Hashtags you follow**,
**Trending hashtags**, Servers you follow, **Servers to explore**. Visitors see Trending hashtags and Servers to
explore (the "active this week" part only) without buttons, with a "Log in to follow" hint. The rail has
**Hashtags** (`/tags`) for everyone.

- **Hashtags you follow**: the 5 most recently followed (`FollowedTag.created_at`), links to the tag pages, and
  "All hashtags" (`/tags`). With none: "Follow a hashtag from its page, or from Trending hashtags below."
- **Trending hashtags**: `trends.tags(viewer, 0, 5, microblogs=True)` (TD9), the member's followed ones left out, each a link and a Follow
  button; "See more" goes to `/tags#trending`.
- **Servers to explore**: `app.reads.discovery.servers(viewer, offset, limit)` (new): the TD2 order, only instances
  with a server view (`server_view_instance`), none local, banned, blocked by the member or already joined. Each is a
  link to `/c/microblogs@<host>` and the existing join button (`community/_server_view_button.html`); "See more" goes
  to `/timeline/servers`.

### Follow buttons

- `ui/modern/tag/_follow_button.html`: a form posting to `tag.tag_follow_or_feature`, with htmx (`hx-swap=outerHTML`)
  and without (a plain POST).
- `tag_follow_or_feature` answers an htmx request with the swapped button, else goes `back()` to the page it came
  from (the tag page by default). The "too many" refusal is a flash, as now; on htmx, the button unchanged with the
  same message beside it (`role=alert`). The htmx answer is the modern UI's only; classic keeps its redirect.

### Pages

- **Tag page** (`ui/modern/tag/tag.html`, TD4, TD8): "#display_as", the follow and feature buttons (members), a
  hint to the setting while not followed, the RSS link and (for `manage blocklists`) the ban in the side column, the
  posts with notes as notes (`tag_post_query(..., notes=True)`, also for Live from a modern page), the sort tabs and post teasers as the modern community page lists them, the
  pager. Live keeps working as on the classic page.
- **Tags directory** (`ui/modern/tag/tags.html`, TD5): sections "Hashtags you follow" (every one, with Unfollow),
  "Trending this week" (`id="trending"`, `trends.tags(viewer, 0, 20)`, Mastodon's most), search, then the existing
  alphabetical paged list. The classic `/tags` is unchanged.
- **Servers to explore** (`/timeline/servers`, `ui/modern/timeline/servers.html`): the full TD2 list, 100 per page
  (as `/tags`), with join buttons. Modern UI only; classic redirects to `/timeline`.

### Rail (TD6, TD7)

`_chrome.html`, for members with followed hashtags: a "Hashtags" group after Explore, the 5 most recent, then "All
hashtags". `app.reads.discovery.followed_tags(viewer, 5)`: one query on `followed_tag`'s primary key, not cached,
so a follow or unfollow shows on the next page. In the collapsed rail the group shows its icon only and links to
`/tags`.

## Not in scope

- Federating hashtag follows (Mastodon keeps them local; so does R7).
- Suggesting people.
- A new setting for TD1.

## Tests

- `reads.timeline`: tagged posts in Following when on, absent when off; deduplicated with an author's post; muted
  authors, blocked people and instances, private communities, banned tags and unreadable posts left out; Live brings
  them; the keyset cursor still pages across them.
- `reads.discovery.servers`: follows-first order and counts, the week's fill, deduplication between the two, every
  exclusion (local, banned, blocked, joined, no server view, a real `microblogs@host` community), paging, the visitor
  case.
- Routes: the side cards for members and visitors, empty states; follow and unfollow with and without htmx, `back()`
  to a safe referrer only, the too-many refusal; the modern tag page and directory; `/timeline/servers` and its
  classic redirect; the rail group, updated by the next page after a follow.
- Accessibility: every button names its hashtag or server to screen readers, as the join button does.
