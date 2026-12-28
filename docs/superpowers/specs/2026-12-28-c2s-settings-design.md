# C2S stage 32: account settings

Status: approved by the Owner, 2026-12-28 ("approve both designs, build the server first"; S5 as recommended). Server part of the client's stage 32; the client design is the
client's own `spec/designs/2026-12-28-settings-design.md`.

## 1. The gap

A member changes how the site treats them on the website's two settings pages: `/user/settings` (what is shown,
default sorts, privacy, email) and `/user/settings/filters` (NSFW, NSFL, bots, reposters, AI-generated posts, low
quality communities, the reply thresholds). The C2S API reads and writes none of it: the actor names only
`discoverable`, `indexable` and `manuallyApprovesFollowers`, and nothing changes them. A client must send the member
to the website for every setting.

## 2. Prior art (checked 2026-12-28)

- **ActivityPub and the FEPs:** no specification or FEP covers a client reading or changing its member's settings.
  FEP-5e53 (opt-out preference signals) says servers should let members set them, but defines no client API; the
  SWICG ActivityPub API task force's basic profile (draft, 2026-05) defines scopes for reading and writing activities,
  not a settings store.
- **Mastodon:** `GET /api/v1/preferences` (read:accounts) gives the member's posting and reading defaults as keys and
  values; `PATCH /api/v1/accounts/update_credentials` (write:accounts) changes the profile and `source[privacy]`,
  `source[sensitive]`, `source[language]`, `locked`, `discoverable`, `indexable`.
- **Lemmy:** `PUT /user/save_user_settings` takes optional fields (show NSFW, bot accounts, read posts, default sort
  and listing, discussion languages, …); a field left out is kept.
- **This server's own Lemmy-style API:** `put_user_save_user_settings` (`app/api/alpha/utils/user.py`) saves about 30
  of the same columns, each optional.

Taken from them: one settings document, read whole; a change names only the fields it changes, the rest kept (Lemmy,
Mastodon's PATCH); the write is the member's own act under `write:accounts`, as Mastodon's is.

## 3. Options

1. **An `Update` of a `Settings` object in the outbox** (chosen): the C2S API's own way to change something of the
   member's, as stage 19's `Update` of the `Person` changes the profile. One read address, named by the actor.
2. **A Mastodon-style `PATCH` route:** not the outbox's way; a client of this API would need a second kind of write.
3. **The Lemmy-style API:** another API, another token; the client speaks C2S only.

## 4. Decisions (the Owner, 2026-12-28)

- Stage 32 is account settings, over emoji reactions and making a community.
- Four groups: what is shown, defaults, privacy and discovery, email.
- Account actions (password, email address, two-factor sign-in, export, deleting the account) stay on the website:
  the settings document names their pages, and the client opens them in the browser, where the website asks as it
  does. No token can change the password or delete the account.
- Reading and changing settings take the existing `write:accounts`, which the client already holds: no new scope, no
  new sign-in.

## 5. Behaviour

### S1. The settings document

- Every local actor names `settings`, `{actor}/settings`, in its full document and in the minimal one secure mode
  serves (as `reviewQueue` is), and the route is in `BEARER_READ_ENDPOINTS`. Every actor names it, so naming it tells
  nothing; the read refuses everyone but the owner.
- `GET {actor}/settings` with the owner's token covering `write:accounts` answers 200, `Cache-Control: private,
  no-store`, a `Settings` object: `@context` (the C2S context, with the new terms), `type`, `id`, the fields of S2,
  `languages` (every language the content languages may name: `{"id": n, "name": "…"}`, by name, as the website's
  checklist lists them) and `accountPages` (S4). No token: 401; another person's token: secure mode's refusal or 403;
  the owner's without the scope: 403 `insufficient_scope`. A deleted account: 410, a banned one 404, as the other
  owner reads (`local_actor_user`). A browser is sent to the profile.

### S2. The fields

Each is the website's column, its name in the C2S context, its values exactly the website's choices.

| Group | Field | Values | Column (page) |
|---|---|---|---|
| What is shown | `nsfwPosts`, `nsflPosts`, `botPosts`, `reposterPosts` | 0 show, 1 hide, 2 blur thumbnail, 3 semi-transparent | `hide_nsfw`, `hide_nsfl`, `ignore_bots`, `ignore_reposters` (filters) |
| | `aiGeneratedPosts` | 0 show, 1 hide, 2 label as AI, 3 semi-transparent | `hide_gen_ai` (filters) |
| | `hideLowQuality` | boolean | `hide_low_quality` (filters) |
| | `communityKeywordFilter` | text, at most the column's length | `community_keyword_filter` (filters) |
| | `hideReadPosts` | boolean | `hide_read_posts` |
| | `followedTagsInHome` | boolean | `home_followed_tags` |
| | `contentLanguages` | ids from `languages`; empty for every language | `read_language_ids` |
| Defaults | `defaultSort` | hot, top, new, old, active, scaled | `default_sort` |
| | `defaultCommentSort` | hot, top, new, old | `default_comment_sort` |
| | `defaultFilter` | subscribed, moderating, local, popular, all | `default_filter` |
| | `replyCollapseThreshold`, `replyHideThreshold` | integers | (filters) |
| Privacy and discovery | `searchable` | boolean: profile in the user list | `searchable` |
| | `indexable` | boolean: posts in search results | `set_indexable` |
| | `profileInSearch` | boolean | `profile_in_search` |
| | `manuallyApprovesFollowers` | boolean | `ap_manually_approves_followers` |
| | `federateVotes` | boolean | `not vote_privately` |
| | `acceptPrivateMessages` | 0 none, 1 this server, 2 trusted servers, 3 all | `accept_private_messages` |
| | `showJoinedCommunities`, `profileCommunityPosts`, `profileComments` | booleans | the profile's columns |
| | `profileFollowers` | list, count, none | `profile_followers` |
| | `microblogPrivacy` | public, private | `microblogs_private` |
| Email | `emailUnread`, `newsletter` | booleans | `email_unread`, `newsletter` |

An unset column reads as the site treats it (`hide_nsfw` unset shows NSFW posts; `vote_privately` unset federates
votes). The new terms are those the context names nowhere else: `defaultSort`, `indexable` and ActivityStreams'
`manuallyApprovesFollowers` keep their existing meaning, and `nsfl` (a feed's boolean) is why the content fields end
in `Posts`.

Left out, as website-only or outside the four groups: the interface language, theme, interface, compaction, font,
code style, keyboard shortcuts, community themes, instance details, additional CSS, the Markdown editor, low
bandwidth mode, page length, profile layout, reading style, the microblog feed, feed auto-follow and auto-leave, the
daily usage limit (cookies of the browser's own).

### S3. Changing settings

- The outbox takes `{"type": "Update", "object": {"type": "Settings", "id": <the owner's settings address>, <fields>}}`
  under `write:accounts`. Only the fields named change; an unknown field, a value outside S2's, a wrong type or an
  id other than the owner's own settings address: 400 naming the field, nothing changed (all or nothing).
- Each change does what the website's save does: `set_indexable`; the caches the website clears
  (`alpha_views.user_view`, `user_filters_languages` when the languages change, `filtered_out_communities` when a
  filter field changes). In a country with legal restrictions (`user_in_restricted_country`), `nsfw` and `nsfl` stay
  1 whatever is sent, as on the website, and the answer says so.
- Accepted: 201 with the `Update`, as the outbox answers every activity, its `object` the settings document as S1 reads
  it after the change (the activity log keeps only the object's type and address, never the settings), and `notice`
  when the restriction held
  (`"NSFW content will be hidden due to legal restrictions in your country."`, the website's words). Nothing is
  federated: the website's save federates nothing either; peers read `discoverable`, `indexable` and
  `manuallyApprovesFollowers` when they next fetch the actor.
- An `Undo` of such an `Update`: 422, as for any `Update` (only the outbox's undoable kinds are undone).

### S4. Account pages

`accountPages` names the website's pages, each an absolute URL on the member's own domain:
`profile` (`/u/<name>/profile`: the password and email address), `twoFactor` (`/user/totp/setup`), `export`
(`/user/settings/import_export`), `delete` (`/delete_account`). The client opens them; they ask the member to sign in
as the website does.

### S5. Where the defaults apply (the Owner, 2026-12-28)

A post's comments already follow `defaultCommentSort` when the client names no sort (`default_comment_sort`). A
community's posts named with no sort come newest first, whatever `defaultSort`; and `defaultFilter` is the website's
home page filter, which the client's Timeline tabs stand in for. They stay so: `defaultSort` and `defaultFilter` are the
website's, and the client says so; no list a client reads changes its order.

## 6. Tests

- The read: the owner's document (every S2 field, `languages`, `accountPages` on the member's domain), 401, 403 for
  another's token and without the scope, 404 for a deleted account, secure mode letting the owner's Bearer read
  through (the guard test of stage 31 covers the endpoint list) and the minimal actor naming `settings`.
- The write: each field set and read back, against the website's own save of the same value (the same columns); every
  refusal (unknown field, each wrong value, another's id); all or nothing; the restricted-country rule and its
  `notice`; the caches cleared; `Undo` refused; the log keeping only the address; nothing federated.
- The golden actor copies and the Lemmy route accounting updated for the new field and route.

## 7. Not in this stage

The account actions themselves (S4 only names their pages), the left-out settings of S2, and a federated `Update` of
the actor after a privacy change.
