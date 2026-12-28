# C2S stage 31: moderation

Status: approved by the Owner, 2026-12-28 ("Approve both"; existing scopes). Server part of the client's stage 31; the client design is the
client's own `spec/designs/2026-12-28-moderation-design.md`.

## 1. The gap

A member who moderates a community, and a site admin, can act on the website: remove and restore a post or comment,
lock a thread or one comment's answers, pin a post, ban a person from the community (and unban), approve a post held
for review, and work the community's reports (resolve, ignore, escalate). The C2S API has none of it: its outbox
knows a member's own acts only, and its reads do not say who may moderate what. A client must send the member to the
website.

## 2. Prior art (checked 2026-12-28)

- **FEP-1b12 (Group federation, final):** moderators are the actors in the group's `attributedTo`; moderation
  activities are left to implementations, with `Add`/`Remove` (the moderators or featured collections), `Block` (a
  ban), `Update` of the group as examples; the group `Announce`s them. Server to server only.
- **Lemmy's federation:** a moderator's removal is a `Delete` (or `Remove`) with a `summary` reason and its `Undo`;
  `Lock` and `Undo`/`Lock` for a post; `Block` with the community as `target`, an `endTime` and `removeData`, and its
  `Undo`, for a community ban; `Add`/`Remove` of a post on the community's `featured` collection for a pin. This
  server already takes all of these from peers (`app/activitypub/routes.py`, `util.py`).
- **FEP-5219 (Groups and permissions, draft)** and **FEP-400e:** roles and group walls, no client vocabulary yet.
- **swicg/activitypub-trust-and-safety:** reports (`Flag`) and their handling between servers; nothing for a client
  working a queue.
- **Mastodon's admin API** works site-wide reports and accounts over REST with `admin:*` scopes; it has no community
  moderators. **Lemmy's REST API** (here the alpha API) has `post/remove`, `post/lock`, `post/feature`,
  `community/ban_user` and report resolve calls, which a C2S client does not speak.
- **No FEP or draft covers moderation from a client to its server.** The nearest thing is to send, in the outbox,
  the same activities the server already understands from peers.

## 3. Options

1. **The federation vocabulary in the outbox (chosen):** a moderator sends `Delete`, `Undo`, `Lock`, `Add`/`Remove`
   (featured), `Block` (target the community); reports are worked with `Accept`, `Reject` and `Flag` on a report.
   One vocabulary on both sides, and the client keeps speaking C2S only.
2. **Have the client call the alpha API:** a second API, token and error model in the client; refused.
3. **New REST endpoints:** invents what the vocabulary already names; refused.

## 4. Decisions (the Owner, 2026-12-28)

Remove and restore, lock and pin, ban and unban (the website's fields), approve waiting posts; the reports queue with
Resolve, Ignore and Escalate; for a community's moderators and owner, and also site admins; the mod log stays on the
website.

Found while designing, and matched rather than changed (the Owner sets policy): each act keeps the website's own
permission check. Approving a held post needs the admin permission `moderate all communities` (the website's
`post_approve`; community moderators cannot approve: posts are held by the site's review, not by the community).
A ban takes a moderator or `moderate all communities`; escalate, resolve and ignore take a moderator or
`administer all communities`. Restoring later, from a list of removed content, stays on the website: there only
site roles (`may_see_removed`) can find removed content; the client restores with the `Undo` of its own removal.

## 5. Behaviour

- **M1, who may do what.** In the owner reads, each post and comment a member may moderate carries
  `moderation`: the acts the server allows this member on it, from `remove`, `restore`, `lock`, `unlock`, `pin`,
  `unpin`, `ban` (its author, not when the author moderates the community, as the website refuses) and `approve`
  (a post held for review). Each comes from the same check the website's button uses; a member who may do nothing
  gets no `moderation`. A community item carries `moderation` too: `reports` and `bans` (the addresses of the
  community's open reports and its banned people, M7 and M5) when the member moderates it or holds the admin
  permission the website asks for. The owner's actor names `reviewQueue` (M6) only for a member with
  `moderate all communities`. Posts and comments also show `commentsEnabled` (false when locked) and `stickied`, as
  the federation document already does.
- **M2, remove and restore.** A `Delete` in the outbox of a post or comment that is not the member's own, with a
  `summary` (the reason; the website's moderator delete asks one), is the moderator's removal: `mod_remove_post` or
  `mod_remove_reply`, federated and logged as the website does. Without `remove` in M1 it is refused 403 ("You are
  not a moderator of this community"). An `Undo` of that `Delete` (embedded, or the id this outbox returned) is
  `mod_restore_post` or `mod_restore_reply`. A member's own post or comment is deleted as now.
- **M3, lock.** `Lock` of a post locks the thread (`lock_post`), of a comment locks its answers (`lock_post_reply`);
  `Undo` of the `Lock` unlocks. Federated and logged as the website does.
- **M4, pin.** `Add` with `target` the community's `featured` collection pins the post (`sticky_post`), `Remove` with
  that target unpins it. `Add`/`Remove` with the member's bookmarks as `target` stay bookmarks; any other target is
  refused as now.
- **M5, ban.** `Block` of a person with `target` the community bans them from it: `summary` the reason (required,
  "Reason is required."), `endTime` an optional date after today (the website's `ban_until`; a date not after today
  is no end, as there), `removePosts` and `removeComments` (booleans, the website's two ticks). The website's ban
  route's work moves to a shared function, `app/shared/community_bans.py` `ban_from_community`, which the route
  then calls (its behaviour and tests unchanged): the CommunityBan, the membership's `is_banned`, the optional
  deletions, the federation, the banned person's notification, the caches, the notification subscription, the mod
  log. `Undo` of the `Block` unbans through the same file's `unban_from_community` (the route's work moved alike). A
  ban of a community's moderator is refused 403, as on the website. The community's `bans` read (M1) lists the
  banned people as the subscribers page lists them (without local-only actors), each with its reason and end.
- **M6, approve.** `Accept` of a post held for review (`POST_STATUS_REVIEWING`) publishes it as the website's
  `post_approve` does (moved to `app/shared/post_review.py` `approve_post`, which the route calls). Only with
  `moderate all communities`; a post not held, or deleted, is 404 as there. The actor's `reviewQueue` lists the held
  posts the website's admin content page lists.
- **M7, reports.** A community's `reports` read lists its open reports (status new) newest first, as the moderate
  page does: each a `Flag` with its own address as `id`, `object` the reported post, comment, person or
  conversation's address, `content` its reasons and description, `published`, and its kind. The reporter is not
  named, as the page does not. `Accept` of a report resolves it (`resolve_report`; `content` the note,
  `alsoResolveOthers` the website's tick), `Reject` ignores it (`ignore_report`), and `Flag` of a report with
  `content` (the reason) escalates it to the admins (moved to `app/shared/report.py` `escalate_report`, which the
  route calls, with its notification). Each takes the website's check, `moderator_refusal` included.
- **M8, refusals.** A banned member, an object that is not found or not visible, an act M1 does not list, and a
  wrong `target` are refused as the outbox refuses today, with the website's words where it has them. Nothing is
  changed by a refused act.
- **M9, scopes (proposed).** Remove, restore, lock, pin and approve take `write:statuses`; ban and unban
  `write:blocks`; working reports `write:reports`; the reads take the scope of the read they are part of
  (`read:statuses`). No new scope, so signed-in clients keep their tokens (the Owner, 2026-12-28).

- **Amendments (2026-12-28, found while building).**
  - The actor document is public, so it names `reviewQueue` for every member, never only for those who may approve
    (that would tell everyone who they are); the read answers 403 "You may not approve posts" to the others.
  - A community item names `reports` and `bans` directly (two terms), not inside a `moderation` object: `moderation`
    is the items' list of acts, and one term may not mean both.
  - `restore` is not in an item's list: the reads never list removed content, so a client restores with the `Undo`
    of its own removal, as the design's section 4 says.
  - The report acts take open reports only (status new), the ones the read lists; the website's resolve and ignore
    also take a closed one, which a client never sees.
  - The bans read takes `read:blocks`, the scope of the owner's own blocked list.
  - The website's tests of the moved ban, unban and approve code patch the shared modules' names now; their
    behaviour is unchanged.
  - From the security review of the first commit: a ban with `removePosts` or `removeComments` takes
    `write:statuses` besides `write:blocks` (it removes content); an `Undo` restores only a moderator's removal
    (`deleted_by` someone other than the author, or -1), never content hidden under another negative marker, such as
    the posts of a Bluesky account gone inactive (-2). A ban that removes content leaves what is deleted already, so that it never
    overwrites such a marker (the website's ban did; fixed in the shared code, so for both). In its place, an author banned from the
    community may not restore their own post or comment there (the website's, the API's and a federated Undo), as a
    ban had made sure by overwriting the marker; a moderator's restore is unchanged. A federated Undo of a Delete now follows one rule: a moderator or the
    community's instance admin may; else nothing while the author or the restorer is banned; the author undoes only
    their own delete and the author's instance admin only a delete from that instance, never a community moderator's
    removal (both had been allowed). Final rule, after two more reviews: the author undoes only a delete recorded
    as their own, the author's instance admin only one recorded as the author's or their own; a row with no recorded
    deleter (a site-wide purge records none) stays deleted; no current role is taken as evidence of who removed it.
  - From the review of the push: an Escalate (outbox and website) is refused for a report about the moderator
    themselves; a report about someone above them, such as the owner, may still go to the admins. The outbox's reason
    follows the reporter's description (the website's form starts from it), cut to the column's 256 characters. The ban check also reads instance bans directly, not only the day-long cache. The website's restore has no such check: a pre-existing gap, left
    to the Owner.
  - Found by the live test, in secure mode (`cb1aeef98`): the three moderation reads (reports, bans, the review
    queue) answered 401 to a client's unsigned Bearer read, and the minimal actor document left `reviewQueue` out, so
    a client could not find it. The reads now take the owner's Bearer token as the other owner reads do, the minimal
    actor names `reviewQueue`, and a test holds every owner read an actor names to that list.

## 6. Tests

`tests/test_c2s_moderation.py`: each act by a moderator, an owner, an admin with the website's permission, and a
member without it (refused, nothing changed); the federation each sends (as the website's tests check theirs); M1's
lists for each role and state (locked, pinned, held, banned author, a moderator author); bookmarks' `Add`/`Remove`
unchanged; the ban's fields and their refusals; the report acts and `moderator_refusal`; the moved shared functions
through the website routes' existing tests, unchanged. Coverage 100% for the new module and the moved code.

## 7. Not in this stage

The mod log, restoring from a list of removed content, adding and removing moderators, community settings and
flairs, subscribers, wiki pages, site-wide (admin) reports and bans.
