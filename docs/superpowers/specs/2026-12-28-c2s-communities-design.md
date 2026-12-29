# C2S stage 34: running a community (make, edit, moderators, flairs, delete)

Status: Approved by the Owner, 2026-12-28 ("Approve, server first"), with the answers recorded in Decisions. Server part of the client's stage 34; the client design is the client's own
`spec/designs/2026-12-28-run-community-design.md`. Builds on the community reads (2026-12-20-c2s-communities-read-design,
K1–K7), the outbox (2026-12-18-c2s-api-design), media uploads (2026-12-23-c2s-media-upload-design), flair (stage 30,
F1) and moderation (stage 31, M1–M9).

## 1. The gap

On the website a member makes a community (`/communities/add_local`, `AddCommunityForm`), and its moderators and
the site's admins edit it (`community_edit`, `EditCommunityForm`), change its moderators and owners (the Moderators
page: `community_mod_list`, `community_find_moderator`, `community_add_moderator`, `community_remove_moderator`,
`community_make_owner`, `community_remove_owner`), make, edit and delete its flairs (`community_flair`,
`community_flair_edit`, `community_flair_delete`) and delete it (`community_delete`). The C2S API has none of it:

- the outbox takes no `Group`: a `Create`, `Update` or `Delete` of one is refused ("a Create needs a Note, Article or
  Page"), and a bare `Group` is not wrapped in a `Create` (`as_activity` wraps only `Note`, `Article`, `Page`,
  `Question`, `Feed` and `Event`, as stages 28 and 30 found for `Question` and `Event`);
- `Add` and `Remove` take bookmarks, feeds and the featured collection (pins), not a community's moderators;
- no read gives a community's editable settings (the Markdown of its description, its posting warning, its switches,
  its languages), its moderators and owners, or what the member may do to it;
- flairs are read (F1, the community item's `lemmy:tagsForPosts`) but nothing makes, changes or deletes one.

## 2. Prior art (checked 2026-12-28)

| Source | What it says or does | Status |
|---|---|---|
| ActivityPub §6.2–6.5, §6.7–6.8 | The outbox's `Create`, `Update`, `Delete`; `Add` and `Remove` to a collection the actor may change. | Recommendation |
| FEP-1b12 (Group federation) | Moderators are listed in the Group's `attributedTo` (a collection); moderation activities (`Add`/`Remove` of a moderator, `Update` of the Group) are left to implementations, accepted from the community's own server. Server to server only. | Final |
| Lemmy's federation | The creator first, then the moderators, in `attributedTo`; `Add`/`Remove` of a person with the community's moderators collection as `target`; `Update` of the `Group` for its settings; `Delete` of the `Group`. | Shipping |
| This server's federation (`app/shared/tasks/groups.py`, `adds.py`, `removes.py`, `deletes.py`) | `Update` of the `Group` (title, `preferredUsername`, `sensitive`, `summary`, `source`, `icon`, `image`, `language`, `postingRestrictedToMods`, flairs in `tag`) announced by the community; `Add`/`Remove` with `object` the person and `target` `community_target(community, 'moderators')`; `Delete` of the Group (`delete_object`). | Shipping |
| FEP index (codeberg.org/fediverse/fep, read 2026-12-28) | No FEP covers making or running a community from a client. | None |
| Lemmy apps | Thunder: some mod tools (ban, appoint moderators); Voyager: mod tools on posts and comments. No community creation found in either. | Shipping, partial |
| Lemmy's REST API (this server's alpha API) | `post_community`, `put_community`, `post_community_delete`, `post_community_mod`, `post_community_flair_create`/`_edit`/`_delete`; `community/transfer` is a placeholder (`not_yet_implemented`). | Shipping, not C2S |

**Taken from them:** the C2S activities are the ones this server already federates for the same acts (`Update` of
the `Group`, `Add`/`Remove` to the moderators collection, `Delete` of the `Group`), so a client sends what peers
receive. Ownership has no federated shape anywhere (this server's `make_owner` federates nothing), so section 5
proposes one, approved by the Owner on 2026-12-28.

**Libraries:** none needed. The checks and writes exist: `creation_restricted`, `make_community`, `edit_community`,
`hold_community_text`, `delete_community`, `add_mod_to_community`, `remove_mod_from_community`, `may_make_owner`,
`make_owner` (`app/shared/community.py`), `delete_community_task`, `find_potential_moderators`, `save_icon_file`,
`save_banner_file` (`app/community/util.py`), `AddCommunityForm.validate` (`app/community/forms.py`), `can_moderate`
(`app/utils.py`), `c2s_media.own_upload` and `as_upload` (the stage 19 profile picture's path).

## 3. Options

- **A. The federation vocabulary in the outbox, through the website's own code. Proposed.** Each act is the activity
  this server federates for it, carried out by the code the website's route runs; where that code lives only in a
  route (making a community, removing an owner, a flair's save and delete), it moves to a shared function the route
  then calls, behaviour and tests unchanged, as stage 31 moved the ban.
- **B. The alpha API's shared functions as they are.** Refused: they differ from the website (section 4, "found"),
  and the Owner's choice is the website's pages.
- **C. The client calls the alpha API.** Refused: the app speaks C2S only.

## 4. Decisions (the Owner, 2026-12-28)

1. **Acts:** make and edit a community (the website's Add and Edit forms), its moderators (add, remove, and hand over
   ownership, as the Moderators page), its flairs (make, edit, delete: name, colours, blur), and delete one's own
   community, asked first (the client asks).
2. **Fields ("Core, pictures too"):** name (title), address (url), description, posting warning, icon and banner,
   NSFW, NSFL, local only, joining process, languages, Q&A, only moderators post, new moderators wanted; and, the
   Owner's answers of 2026-12-28, **Private** (the joining process only while it is on) and the website's
   **"Announce this community to newcommunities@lemmy.world"** (on making only, ticked at first as the website's form
   is; the website's own string). Theme, layout,
   post defaults (default post type, default hashtag, URL structure), downvote mode, topic, kind, podcast category and
   "Only AI-generated content" stay on the website, as do the wiki, RSS feeds, invites, moving a community and the
   members page.
3. **Scopes:** the existing ones, no new sign-in: `write:statuses` for every write here (as stage 29's feeds); the
   reads under `read:follows`, the community reads' scope.
4. **Live test:** a throwaway local-only community (the client design's Tests).
5. **Answers of 2026-12-28** ("Approve, server first"): Private added; Delete is the website's, permanent (W3);
   Announce offered as the website offers it (W1); the `owners` target of W5 and the new refusal words of W2 and W4
   approved; the server is built first, on the pending `edit_community` change (section 8).

**Found while designing, matched rather than changed (the Owner sets policy):**

- **Who may do what** is the website's, per act: making one: signed in, email verified (`validation_required`),
  approved (`approval_required`), at least a day old unless exempt (`aged_account_required`,
  `created_very_recently`, `exempt from account limits`), not banned, and not refused by `creation_restricted`
  (the site's "community creation by admins only" without `create local communities`). Editing: `can_moderate`
  (a moderator or owner, or `moderate all communities`), with the title and description for its moderators only
  (`hold_community_text`). The Moderators page: seen by an owner, a moderator or `administer all communities`; adding
  and removing a moderator: an owner or `moderate all communities` (`add_mod_to_community`,
  `remove_mod_from_community`); making an owner: `may_make_owner`; removing an owner: the website route's three cases
  (`community_remove_owner`). Flairs: a moderator or `administer all communities` (the alpha API asks
  `moderate all communities` instead; C2S keeps the website's). Deleting: an owner or `administer all communities`.
- **Delete differs between the website and the alpha API.** The website's Delete runs `delete_community_task`: the
  community and everything in it are deleted for good, logged in the mod log, and nothing is federated (its own
  note: "todo: federate deletion"). The alpha API's `delete_community` only marks it `banned`, federates a `Delete`
  and can be undone. C2S follows the website (the Owner, 2026-12-28); the client says so before asking.
- **The joining process only matters for a private community** (`invitation_needed`). The website keeps the joining
  process on create while the community is local only, and on edit only while it is private; C2S keeps both rules.
  "Private" is in the form (the Owner, 2026-12-28).
- The website's add form has no "Only moderators can post" and "New moderators wanted" (its edit form has); the
  Owner listed them for the form, so C2S's Create takes them, applied as the edit form applies them.
- The address cannot be changed after making, on the website: the edit form has no url field. C2S's Update refuses
  `preferredUsername` changes likewise.
- The website's add form ticks "Announce this community to newcommunities@lemmy.world" by default outside debug
  and without `CONTENT_WARNING`, and `add_local` runs `publicize_community` only when it is ticked, the community is
  not local only and its title holds no "test". The edit form has no such field. C2S carries the tick as `publicize`
  on `Create` only (W1); a `Create` without it announces nothing, so no other client announces by accident.

## 5. Behaviour

### R1. Discovery and the form read

- Every local actor names `communityForm`, `{actor}/communities/form`, in its full document and in secure mode's
  minimal one (`MINIMAL_ACTOR_FIELDS`), as `settings` is; the route is in `BEARER_READ_ENDPOINTS`. Every actor names
  it, so naming it tells nothing; the read refuses everyone but the owner (401 without a token, 403 for another's or
  without `read:follows`, 410 and 404 as `local_actor_user`).
- `GET {actor}/communities/form` answers, `Cache-Control: private, no-store`, an object of type `CommunityForm`:
  `mayCreate` (the website's checks of section 4, as they stand for the owner now) and, when false, `notice` (the
  website's words: "Community creation has been restricted to admins on this site", "Your account is too new to create
  a community", "You can't create a community until your account is verified."); `languages` (`{"id", "name"}`, as
  `languages_for_form(all_languages=True)` lists them, the settings document's term); `joiningProcesses`
  (`{"value", "name"}` from `AddCommunityForm.joining_options`, in order: 0 "Anyone can join", 2 "Invitation by a
  member required", 3 "Invitation by moderator required", 4 "Invitation by owner required"); `nsfwAllowed` and
  `nsflAllowed` (the site's `enable_nsfw` and `enable_nsfl` not off); and the limits the website's forms and columns
  set: `nameMax` 256 (`community.title`), `addressMax` 50 (`AddCommunityForm.url`), `descriptionMax` 10000,
  `postingWarningMax` 512, `flairMax` 50 (`community_flair.flair`); and `publicizeDefault`, the website form's first
  value of the announce tick (`not debug and not CONTENT_WARNING`).

### R2. What the member may do to a community

- `community_item` (every community read, K2) names `management`: the acts the website allows the owner on it, from
  `edit` (`can_moderate`), `moderators` (may add and remove moderators: owner or `moderate all communities`), `flair`
  (moderator or `administer all communities`) and `delete` (owner or `administer all communities`, local
  communities only); left out when none. With `edit`, it names `communitySettings` (R3); with `moderators`, or when the
  member may see the Moderators page, `moderatorList` (R4). The two routes are owner reads in
  `BEARER_READ_ENDPOINTS`.

### R3. A community's settings

- `GET {actor}/communities/<id>/settings` (owner token, `read:follows`): a `Group` with `id` (its actor id),
  `preferredUsername`, `name` (title), `summary` (HTML) and `source` (`{"content": <Markdown>, "mediaType":
  "text/markdown"}`), `postingWarning`, `sensitive` (NSFW alone, as stage 29's feeds), `nsfl`, `localOnly`,
  `private`, `joiningProcess` (0–4), `languages` (the ids of its languages, `und` left out as the website's checklist
  shows it), `questionAnswer`, `postingRestrictedToMods`, `newModsWanted`, `icon` and `image` (`Image` with `url`,
  when it has one), and `textForModeratorsOnly` (true when the owner may edit it but not its title and description,
  `hold_community_text`). A community the owner may not see: 404; seen without `edit`: 403 "You are not a moderator of
  this community" (stage 31's words).

### R4. Moderators

- `GET {actor}/communities/<id>/moderators`: an `OrderedCollection`, one page, of the moderators the website's page
  lists (`community_mod_list`: not banned, local-only actors left out), in its order (by user id): each a `Person`
  item as the people reads give one (`id`, `name`, `preferredUsername`, `icon`) with `owner` (boolean) and
  `management` from `remove` (`remove_mod_from_community`'s check), `makeOwner` (`may_make_owner`, not already an
  owner) and `removeOwner` (`community_remove_owner`'s three cases). The document also names `owners`
  (`{actor}/communities/<id>/owners`, R7's target, which a GET answers with only the owners, the same shape). Seen by
  an owner, a moderator or `administer all communities`; else 403, an unseen community 404.

### W1. Making a community

- The outbox takes a `Create` of a `Group`, or a bare `Group` (added to `as_activity`'s wrap list, with the same
  `attributedTo` check: a test fails without it, as F8's). Fields: `name` (the title; required, 1 to 256 characters),
  `preferredUsername` (the address; required, at most 50), `source` (Markdown description, at most 10000),
  `postingWarning` (at most 512), `sensitive` (NSFW), `nsfl`, `localOnly`, `private`, `publicize` (boolean; left out
  is false),
  `joiningProcess`, `languages` (ids R1 lists), `questionAnswer`, `postingRestrictedToMods`, `newModsWanted`, `icon`
  and `image` (`{"type": "Image", "id": <an upload of the owner's>}`, stage 20's uploads).
- `add_local`'s work moves to a shared function, `app/shared/community.py` `create_local_community`, which the route
  calls (its behaviour and tests unchanged), and `AddCommunityForm.validate`'s address rules to
  `refuse_community_address`, which the form calls: the `/c/` prefix taken off, "Url is required.", "- cannot be in
  Url. Use _ instead?", "Community urls can only contain letters, numbers, and underscores.", slugified and lower-cased,
  "This name is reserved.", "A community with this url already exists.", "A blocklist with this url already exists.",
  "This name was used in the past and cannot be reused.", "This name is in use already." (a person or a feed). The
  website's side effects follow: the keys (none for a local-only community), private makes it local only and kept off
  Popular and All, the joining process zeroed as the website zeroes it, NSFW stored false and NSFL refused where the
  site's switch is off (as the disabled box submits nothing), `low_quality` for the meme names, the owner's owner
  membership, the languages plus `und`, the `new_local_community` plugin hook, the caches the route clears; never
  publicized unless `publicize` is `true`, and then exactly as `add_local` decides (`publicize_community`, not for
  a local-only community or a title holding "test").
- The pictures: each upload is the owner's (`own_upload`, else 400 "Validation failed: a picture is not yours or not
  there"), saved through the website's own `save_icon_file` and `save_banner_file` from `as_upload` (as a form upload
  is; a banner refused deletes the icon stored for it, as the route does), the upload then deleted as the profile
  picture's is. A refusal of either: 400, nothing made.
- Every refusal is 400 with the website's words, nothing made. Accepted: 201, the logged `Create` whose `object` is
  the new community's item (K2, with R2's `management`). Nothing federates but the announcement `publicize` asks for.
  Scope `write:statuses`.

### W2. Editing a community

- An `Update` of a `Group` whose `id` is a community the owner may edit (`can_moderate`) changes **only the fields it
  names**; a field left out keeps its stored value and is never taken as false or empty (a test for each field,
  NSFW and NSFL first). It goes through the shared `edit_community` with the fields left out filled from the stored
  community. Depends on the pending change to `edit_community` (section 8): where the site's `enable_nsfw` or
  `enable_nsfl` is off, NSFL cannot be turned on, but can be cleared, and NSFW is not gated; an `Update` that does not
  name them leaves both as they are.
- `name` and `source` by a member who is not its moderator, when they differ from the stored: 403
  "Only this community's moderators can change this." (`hold_community_text`; the API's code
  `community_text_is_for_moderators` read in words). `preferredUsername` other than the stored: 400 "The address of a
  community cannot be changed." (new words, approved 2026-12-28). `publicize` on an `Update`: 400 "publicize is only
  for a new community" (the edit form has none). Lengths as W1.
- Pictures: an upload as W1 replaces the icon or banner, the old file deleted after the new is stored (the website's
  edit); `"icon": null` or `"image": null` removes it as the website's Remove icon and Remove banner buttons do.
- Federation as the website's save: `task_selector('edit_community')`, the `Update` of the `Group` announced by the
  community, skipped for a local-only or private community or a remote one. Accepted: 201, its `object` R3's document
  after the change. Another person's community: 403 "You are not a moderator of this community"; one not seen: 422
  `unknown object`. Scope `write:statuses`.

### W3. Deleting a community

- A `Delete` whose object is a local community the owner may delete (owner or `administer all communities`) runs the
  website's `delete_community_task` (section 4; the Owner, 2026-12-28): deleted with its posts and everything else, logged in
  the mod log, nothing federated. In `_delete` it is tried before the direct-message and post branches. Accepted: 201
  once the task is queued (the community is gone when the task has run). A moderator who is not an owner, or a remote
  community: 403 "This action is not allowed"; not seen: 422 `unknown object`. An `Undo` of it: 422 (not undoable).
  Scope `write:statuses`.

### W4. Adding and removing moderators

- `Add` with `object` a person's address (any person this server knows, `known_actor`) and `target` the community's
  moderators collection (`community_target(community, 'moderators')`, or the addresses that collection goes by, as
  `featured_urls` does for pins): `add_mod_to_community`, with its notification (or chat message to a remote
  person), mod log, caches and federated `Add`. `Remove` with that target: `remove_mod_from_community`, with its
  federated `Remove`. Refusals (403 or 400, nothing changed): not an owner nor `moderate all communities`: "You are not
  allowed to change this community's moderators." (the website answers 401 without words; new words, approved
  2026-12-28);
  a local-only person for a community that is not: "That account is not visible to other servers, so it cannot
  moderate a community they follow."; not a moderator: "That user is not a moderator of this community."; the last
  owner: "A community must have one or more owners. Make someone else an owner before removing this owner.". A person
  not known, or banned: 422 `unknown object`. Adding one who moderates already changes nothing and answers 201.
- `_add` and `_remove` try this target after pins and before feeds. Scope `write:statuses` (`_scope_of` already gives
  it for any target but bookmarks).

### W5. Owners (the shape approved by the Owner, 2026-12-28)

- No federated activity names an owner, so C2S uses `Add`/`Remove` with `target` R4's `owners` address:
  `Add` makes a moderator an owner (`may_make_owner`, `make_owner`); `Remove` takes ownership away, as
  `community_remove_owner`, whose work moves to `app/shared/community.py` `remove_owner` (the route calls it, behaviour
  unchanged), refusing the last owner with the words above. Nothing federates, as on the website.
- **Handing over** ownership is the website's two steps: the new owner made (`Add`), then the member's own ownership
  removed (`Remove` of themselves); they stay a moderator. The client sends both, in that order.

### W6. Flairs

- `Create` of a `lemmy:CommunityTag` with `target` the community's id: `display_name` (required, 1 to 50 characters),
  `text_color` and `background_color` (`#` and six hex digits, or empty; else 400 "Choose a colour.",
  `hex_color_or_empty`), `blur_images` (boolean). `Update` of a `lemmy:CommunityTag` whose `id` is one of that
  community's flairs (F1's ids) changes the fields it names; `Delete` of such an id deletes it. The website's flair
  save and delete move to `app/shared/community_flair.py` (`save_flair`, `delete_flair`: the `ap_id`, the
  `post_flair`, `rss_feed` and `CommunityFlairBlock` rows, `task_selector('edit_community')`), which the routes then
  call. A deleted flair cannot be restored (its posts lose it); the client's Undo is its own (it holds the `Delete`
  back, client design). Duplicate names are allowed, as on the website (the alpha API refuses them). Not a moderator nor
  `administer all communities`: 403 "You are not a moderator of this community"; a flair of another community or none:
  422 `unknown object`. Accepted: 201, its `object` the flair as F1 names it. Scope `write:statuses`.

### W7. Common rules

Refused acts change nothing (`Refused` and a rollback, as now); only the shared code's own refusals are told,
other errors are the outbox's `failure` (a logged 500 that names nothing). A banned owner is refused as the outbox
refuses today.

## 6. What this touches (checklist)

- [x] `app/activitypub/c2s.py`: `as_activity` wraps `Group`; `_create`, `_update`, `_delete`, `_add`, `_remove`
  branches for `Group`, `lemmy:CommunityTag`, the moderators and owners targets; no `SCOPES` change.
- [x] A new module `app/activitypub/c2s_communities.py` (100% coverage) for R1–R4 and W1–W6.
- [x] `app/shared/community.py` (`create_local_community`, `remove_owner`), `app/community/forms.py`
  (`refuse_community_address`, amendment 15) and `app/shared/community_flair.py` (`save_flair`, `delete_flair`), the
  website routes and `AddCommunityForm` calling them, their existing tests unchanged.
- [x] `app/activitypub/routes.py`: `community_item` (`management`, `communitySettings`, `moderatorList`); the routes
  `user_community_form`, `user_community_settings`, `user_community_moderators`, `user_community_owners`.
- [x] `app/activitypub/person.py`: `communityForm` in `person_document`; `c2s_terms`: `communityForm`,
  `communitySettings`, `moderatorList`, `owners` (`@id`), `management`, `CommunityForm`, `mayCreate`, `nsfwAllowed`,
  `nsflAllowed`, `owner`, `private`, `questionAnswer`, `postingRestrictedToMods`, `newModsWanted`,
  `textForModeratorsOnly`, `publicize`, `publicizeDefault` (`xsd:boolean`), `postingWarning`, `joiningProcess`, `joiningProcesses`, `nameMax`,
  `addressMax`, `descriptionMax`, `postingWarningMax`, `flairMax`; `languages`, `notice`, `nsfl`, `localOnly` as they
  are.
- [x] `app/activitypub/entitlement.py`: `communityForm` in `MINIMAL_ACTOR_FIELDS`; the four routes in
  `BEARER_READ_ENDPOINTS` (stage 31's amendment: every owner read an actor names is on that list; its guard test).
- [x] `tests/golden/c3/user.json` (the new address and terms) and `ALICE_ACTOR` in `tests/test_local_only_invisible.py`.
  The S2S `Group` and its golden copies (`community.json`, `community_moderators.json`) do not change.
- [x] `tests/test_ap_contract_lemmy_served.py` `NOT_HERE`: the four routes, "the owner's own C2S read, which Lemmy never
  fetches".
- [x] A committed fuzz seed per new route under `tests/fuzz/corpus/routes_activitypub/`.
- [x] Onion: a community or person off the onion reads as unknown in every read and act here (the shared finders,
  `one_here`); add the routes wherever the onion and local-only walks enumerate C2S routes.
- [x] `tests/test_local_name_links.py` `ALLOWED`, should a URL be built from a name (none is: no entry needed).
- [x] `docs/CHANGES-since-v1.9.6.md`.

## 7. Tests

`tests/test_c2s_communities.py`: R1 for a member who may and each refusal reason with its words, the lists and
limits, the site switches; R2's `management` for an owner, a moderator, an admin with each permission and a member;
R3 and R4 shapes and refusals, local-only moderators left out; W1 every field, every address refusal with its words,
the creation checks, private and local-only effects, the site switches, pictures (own, another's, refused banner),
`publicize` absent, false and true (and the website's local-only and "test" skips), refused on Update, the bare `Group` wrapped (fails without the fix); W2 each field alone with every other field
unchanged (a missing NSFW or NSFL never cleared; the switches' rules after the pending change), the moderators-only
text, the address refused, picture replace and remove, the federated Update and its skips; W3 owner, moderator,
admin, remote, the task run, Undo refused; W4 add, again, remove, local-only refusal, last owner, federation; W5 make
owner, remove owner, handing over in two steps, the last owner; W6 create, edit, delete with the website's side
effects and refusals. The website's routes keep their tests through the moved code. Coverage 100% for the new module
and the moved code.

## 8. Notes

- **Depends on a pending change** (another session, not yet in `main`): `app/shared/community.py` `edit_community`
  where the site's `enable_nsfw` or `enable_nsfl` is off: the website form's disabled box no longer clears the stored
  mark; an API edit cannot turn NSFL on there but can clear it; an API edit's NSFW is not gated. W2 is built on it once
  it lands, and W2's partial `Update` is what keeps a community the switch hides hidden.
- The website's create route does its own work rather than `make_community` (the alpha API's), which differs:
  no blocklist and feed name checks, keys always made, no `ap_moderators_url`. C2S takes the website's.

## 9. Open questions for the Owner

Answered by the Owner on 2026-12-28 (section 4, item 5): Private added; the website's permanent delete; Announce
offered as the website offers it; the owners shape and the new words approved. Still open:

1. **The test server:** the live test needs `apptest` allowed to make a community there (not refused by "creation by
   admins only").

## 10. Amendments while building (2026-12-28)

Built: R1–R4 and W1–W7. W1 and W3–W7 came first; W2 (an `Update` of a `Group`) followed on the `edit_community` fix
(b9fda6cb9, "NSFW marks that a save keeps").

1. **`isOwner`, not `owner`** (R4, terms). `owner` is the security vocabulary's term (`publicKey.owner`, in every
   actor document's context); a boolean `owner` in the C2S terms would redefine it there. The term is `isOwner`.
2. **`postingRestrictedToMods` is Lemmy's term**, `https://join-lemmy.org/ns#postingRestrictedToMods`, with the
   same meaning as in the `Group` this server federates, not a new `c2s:` one.
3. **One route for R4**: `/u/<actor>/communities/<id>/<any(moderators, owners)>`, endpoint
   `activitypub.user_community_moderators`; three new endpoints in `BEARER_READ_ENDPOINTS`, not four.
4. **Which communities the reads and acts find**: one the owner sees (the community reads' gates), or one where they
   may take some act or see its Moderators page, never a banned one nor one hidden on this storefront. So a moderator
   who hides NSFW still runs their NSFW community.
5. **R4's `remove`** is offered for a moderator who is not an owner, as the website's Moderators page offers it; the
   act itself is `remove_mod_from_community`'s, which also removes an owner who is not the last.
6. **R1's `notice`** also has the website's ban words, "You have been banned.", for a member whose address is banned
   (`user_ip_banned`, as the create page checks). The approval check reads as the verification one, as
   `make_community` words it.
7. **Pictures and announcing stay in the website's route**: `create_local_community` takes the stored icon and banner,
   and `publicized(community, wanted)` says whether to announce; the route keeps calling its own `save_icon_file`,
   `save_banner_file` and `publicize_community` (its tests patch them there). C2S stores pictures through the same
   savers; a picture a saver refuses, or stores as nothing, is 400 "Validation failed: the icon (banner) could not be
   stored", nothing made. C2S runs `publicize_community` and the create form's language list as the owner
   (`acting_as`, flask-login's `g._login_user`), as both read `current_user`.
8. **Federating a flair change stays with the callers**: `save_flair` and `delete_flair` do the website's database
   work; the website's pages and C2S each queue `task_selector('edit_community')` (the website's tests patch the
   route's).
9. **The words of field refusals** the website has none for (types, blanks, lengths) are the outbox's own:
   "Validation failed: Name can't be blank", "… is longer than N characters", "… must be true or false",
   "joiningProcess must be one of 0, 2, 3, 4", "languages must name languages the form offers" (the form's own
   choices, `und` not among them), "icon must be an Image". **A Create never sets NSFW or NSFL while that mark's
   switch is off**: the mark is stored false, not refused, each switch on its own. That is the website's create page
   exactly: its box is disabled then and posts nothing, and `create_local_community` (from `add_local`) stores NSFL
   only `and site.enable_nsfl is not False`. The edit fix (b9fda6cb9) likewise ignores the mark rather than refusing
   it, and has no words for a refusal to reuse. R1's `nsfwAllowed` and `nsflAllowed` tell a client beforehand. Two
   tests pin each switch on its own.
10. **A new flair's colours**, when the `Create` names none, are the website's form's first values (`#000000` text,
    `#deddda` background), blur off.
11. **An Undo of a community's Delete** answers 422 `unknown object` (the outbox's Undo of a Delete is a moderator's
    restore, which finds no post or comment by that address).
12. **Tests** are in `tests/test_c2s_running_communities.py`; `tests/test_c2s_communities.py` keeps the community
    reads' (K1–K7).
13. **NSFW and NSFL marks and the site's switches** (from the `edit_community` fix, b9fda6cb9): R3 gives the
    stored `sensitive` and `nsfl` whatever the site's switches say, so an owner sees a mark set before a switch went
    off. W2: a sent `false` clears the mark even with the switch off; a field left out keeps the stored value; a sent
    `true` while the switch is off sets nothing, the stored value staying. A refusal "in the words b9fda6cb9 uses" was
    asked for, but that fix refuses nothing and has no such words: its edit form ignores the box
    (`nsfw = bool(data and (switch on or stored))`, NSFL set only when the switch is on or the box is clear), so W2
    does the same, as W1 does (amendment 9), and its answer, R3's document, shows what was stored. A refusal with new
    words would be a policy choice for the Owner. The app's B-RUN-003 shows a stored mark for clearing on Edit even
    where setting one is not allowed.
14. **W2 goes through `edit_community`'s API path** (`SRC_API`, as the alpha API's `put_community` calls it): every
    field the Update leaves out is filled from the stored community, and the settings it does not name are not
    passed, so they stay. That path does not apply the NSFW switch (it stores `input['nsfw']`), so W2 applies the web
    form's rule before the call. The text hold is asked before anything is stored, by `hold_community_text`'s rule as
    `edit_community` compares it: 403 "Only this community's moderators can change this.". A changed
    `preferredUsername` is 400 "Validation failed: a community's address cannot be changed" (the same one is
    accepted); any `publicize` is 400 "Validation failed: publicize is only for a new community". Pictures come from
    the owner's uploads through the website's savers, as in W1, and replace the stored ones as the web edit does (the
    new ones stored first, the old rows and then files after); `null` removes one, as the Remove buttons do. Both
    happen before `edit_community`, which is given the pictures as they then are, so the `Update` it queues for
    followers (`task_selector('edit_community')`, on every save, as the website's) carries them. Every save adds
    `und` to the languages, as the website's does; R3 does not show it. The log keeps the activity unaddressed, with
    R3's document.
15. **No new import cycle and no new function-level import** (the Owner's ratchets, tests/test_import_cycles.py and
    tests/test_no_inline_imports.py). `refuse_community_address` lives in `app/community/forms.py`, beside the form
    that calls it, not in `app/shared/community.py`, which imports that module (EditCommunityForm): the form calling
    shared code had closed a cycle of forms, community.util and shared.community. The website route's
    `_forget_sidebar_new_communities` became `app.shared.community.forget_sidebar_new_communities`, called by
    `add_remote` and `create_local_community`, so its one kept function-level import (app.main.util) serves both.
16. **R4's moderator search** (the Owner's choice, 2026-12-29: the app's Add moderator finds people as the website's
    Add moderator page does, not through the people search, which leaves out accounts that are not searchable). R4's
    moderators document names `search`, `{actor}/communities/<id>/moderators?q={query}`, as stage 33's
    `reactionEmoji` names its search: the existing `search` term, so no new term and no change to the actor document.
    It is there only for a reader who may add moderators, W4's check (an owner or `moderate all communities`, as
    `add_mod_to_community` asks), and not on the `owners` document, whose address ignores `q`. A `GET` with `q` on the
    moderators address answers an `OrderedCollection` naming its `first` page, and with `page` that
    numbered `OrderedCollectionPage` (`partOf`, and `next` while more follow), of the people the website's
    `find_potential_moderators` finds (its query, now `potential_moderators_query` in `app/community/util.py`, shared
    with the website's page): any account, neither banned nor deleted, whose user name contains the query (taken
    literally: the query had been an unescaped `ilike`, so `%` listed every account, the unsearchable ones too, and
    `_` matched any letter; it is `icontains` with `autoescape` now, for the website's page as well),
    or for one with `@` the remote account with that address, in any case; best reputation first. Each is a person
    item as R4 gives one, with `management` `["add"]` unless they moderate it already (the website's "Already a
    moderator"). Left out are the people W4 would refuse: accounts hidden here (`without_local_only_actors`, as signed
    in, as W4's `_person` asks `hidden_here`), and for a community that is not local-only the local-only accounts
    (`federating_clause`; W4 refuses them with `local_only_moderator`); a local-only community is offered them. A
    blank query (empty or only spaces) finds nobody, as the website's form requires a name, and so does one with a
    NUL, which PostgreSQL refuses. A reader who may not add moderators is refused 403 "You are not allowed to change
    this community's moderators." (W4's words), before the Moderators page's own check. Paged (the Owner,
    2026-12-29, asked whether a cap was wanted) as the people search is: numbered pages of `OUTBOX_PAGE_SIZE` (50),
    the page number read by `page_number`, best reputation first then by account; no rate limit, as the website's
    page has none. The route rule and endpoint are R4's, already in
    every guard list, so no list changes and no new fuzz seed.
17. **Co-owners may not remove each other** (the Owner's decision, 2026-12-29). `remove_mod_from_community`, which
    the website's Moderators page, the alpha API's `community/mod` and W4's `Remove` all call, removes a moderator
    who is an owner only for that owner themselves (stepping down) or a holder of `moderate all communities` (a site
    admin); another owner is refused, nothing changed, logged or federated. The last-owner rule still comes after it
    (`LAST_OWNER`, its words). The website had no words for this, so the refusal is new, `OWNER_REMOVAL` in
    `app/shared/community.py`: "Only a site admin, or the owner themselves, can remove an owner of this community."
    (the Owner kept it, 2026-12-29). Each path refuses in its own form: the website flashes it as an error and redirects
    to the Moderators page, as for the last owner; the API answers 400 with it as `message`; W4 answers 403 with the
    words. An owner who removes themselves as a moderator still drops both roles, as before: the Moderators page
    offers an owner no Remove, only Remove owner (`remove_owner`), which keeps them moderating, so the two acts stay
    distinct (stop owning; stop moderating altogether). R4's `remove` was already offered only for a moderator who is
    not an owner (amendment 5), so it does not change. The alpha API's `community/moderate/ban` now asks the shared
    `community_bans.may_ban`, as the website and C2S already did, so no moderator of a community, an owner least of
    all, can be banned from it there either ("A moderator of this community cannot be banned from it", C2S's words);
    before, an owner could ban a co-owner through the API, undoing this rule.
18. **The make check asks the member's home domain** (2026-12-29, following the per-domain sign-up rules of
    `bf34b8316`). `creation_refusal`'s email-verification and approval checks are those of the member's home domain
    (`domain_config.checks_addresses(user.home_domain())` and its effective `registration_mode`), never of the one
    the request is on, as the website's own checks now are.
