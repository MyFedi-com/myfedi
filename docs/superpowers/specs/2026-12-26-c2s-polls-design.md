# C2S stage 28: polls, read, voted in and made

**Status:** accepted design (the Owner's decisions and approval of 2026-12-26, §4); behaviour in §5.
**Date:** 2026-12-26. **Follows:** `2026-12-18-c2s-api-design.md` (the outbox), `2026-12-19-c2s-inbox-read-design.md`
(`readers_create`), `2026-12-24-c2s-votes-boosts-saves-design.md` (V1's reader state in stage 5's `c2s` namespace).

## 1. The gap

- A poll post an owner reads is already a `Question` (`post_to_page`: `oneOf` or `anyOf`, each choice's count,
  `endTime`, `votersCount`), but nothing tells the client whether the owner has voted, for which choices, or may vote.
- The outbox refuses a vote: a `Create` takes a `Note`, `Article` or `Page`, and a `Note` answering the poll is
  taken as a comment. The website, the alpha API and the Mastodon API all vote through `shared.post.vote_for_poll`.
- The outbox refuses a `Question`, so a client cannot make a poll; the website, the alpha API and the Mastodon API
  make one through the shared post.
- `vote_for_poll` takes a vote in a poll that has ended: only the Mastodon API's route checks the end (`app/mastodon/
  polls.py`); the website's form is hidden once a poll ends, but its route takes a late POST, and so does the alpha API.
- `votersCount` is the sum of all choices' votes, so a poll that takes several answers counts a voter once per choice;
  FEP-9967 and Mastodon mean the number of people.

## 2. Prior art (checked 2026-12-26)

| Source | What it says or does | Status |
|---|---|---|
| FEP-9967 "Polls" (silverpill) | A poll is a `Question` made with `Create`, its choices `oneOf` or `anyOf` `Note`s with a unique `name` and `replies.totalItems`; `endTime` (or `closed`); `votersCount` the number of people. A vote is a `Create` of a `Note` with `name` (the choice) and `inReplyTo` (the poll) and no `content`; in a poll of several answers each choice is its own activity | Draft; documents what Mastodon, Pleroma, Misskey and others federate |
| ActivityStreams vocabulary §5.7 | `Question` as an intransitive activity with `oneOf`/`anyOf`; `duration` (xsd:duration) on any object; `result` on an activity | Recommendation; the poll shape is superseded in practice by FEP-9967 |
| Mastodon API `POST /api/v1/polls/:id/votes` | Choices by index, all at once; refused once ended or once voted; `voted`, `own_votes` on the poll | Shipping; pyfedi serves it |
| pyfedi's website | 2 to 15 choices of up to 200 characters; one answer or several; ends in 30 minutes, 1 or 6 or 12 hours, 1, 3 or 7 days; "Accept votes from this instance only" (the post does not federate); the ballot with "View results" before voting, the results after voting or once ended; no change of vote | Ours |
| SocialHub "Votes on Question activities", FEP-9967 thread | A vote looks like a reply; a `Respond` activity is discussed instead | Discussion, nothing settled |

No C2S server found that takes a client's vote or poll (searched 2026-12-26). The choices below take FEP-9967's
shapes, so a vote is the same activity whether a client or a server sends it.

**Libraries:** none needed. `vote_for_poll`, `end_poll_date`, the shared post's poll input, `post_to_page`'s
`Question`, `reader_state` and the `c2s` namespace all exist.

## 3. Options

- **A. FEP-9967's shapes through the outbox, the owner's poll state on each poll they read. Chosen.** One way in, as
  every stage before; a vote is the activity the server federates anyway.
- **B. A `Respond`-style activity.** Not settled anywhere; nothing else would read it.
- **C. The client votes through the Mastodon API.** Two APIs and two kinds of identifier in one client.

## 4. Decisions (the Owner, 2026-12-26)

1. A client reads polls, votes, and makes polls.
2. Results as the website shows them: the client may show them before a vote; a vote is not changed or withdrawn.
3. Making a poll offers what the website offers: 2 to 15 choices of up to 200 characters, one answer or several,
   the website's seven durations and its local-only option.
4. The existing scopes: reading under `read:statuses`, voting and making under `write:statuses`.
5. Found while building: the shared keyset listing left every poll out, and serves the C2S reads, the Mastodon API's
   timelines and the website's lists. Polls are listed in all three; only the alpha API's `get_post_list2`, whose
   clients show no polls, keeps leaving them out, and events stay out as before (Q6).

Technical choices made while designing (no policy values introduced): the duration as AS2's `duration`, so a
phone's clock cannot move a poll's end and the seven are the website's own (`end_poll_date`); a poll goes to one
community, as the website makes them; the vote's answer carries the poll as the owner now reads it, as `result`.

## 5. Behaviour

- **Q1, the owner's poll state.** Each poll post an owner read gives (every read through `readers_create`) carries,
  besides FEP-9967's `Question`, three terms of the `c2s` namespace: `voted`, the names of the choices the owner
  voted for (empty when none); `votable`, `true` when the owner may vote now (`can_create_post_reply` in its
  community, the poll not ended, and no vote of theirs in it yet), else `false`; `localOnly`, `true` when the poll
  takes votes from this server only.
- **Q2, a vote.** A `Create` (scope `write:statuses`) of a `Note` with `name` and `inReplyTo` a poll the owner can
  see, and no `content`, is a vote for the choice of that name (the first in the poll's order, should two share it).
  It votes through `vote_for_poll`, which checks who may vote and federates the vote as the website's does. A
  `Note` with `content` stays a comment. Refused: a poll that has ended (422, "The poll has ended"); a name that is
  no choice of the poll (422); a second vote in a poll of one answer (422, "You have already voted"); an owner who
  may not reply there (403). In a poll of several answers each choice is its own `Create`, as FEP-9967; a choice
  the owner has already voted for changes nothing. The answer is 201 with the `Create`, whose `result` is the poll
  as the owner now reads it (Q1's terms included).
- **Q3, no vote after the end.** `vote_for_poll` refuses a poll whose end has passed, for every caller: the website
  says "This poll has ended." and records nothing; the alpha API and C2S refuse as above.
- **Q4, making a poll.** A `Create` (scope `write:statuses`) of a `Question`, or a bare `Question`, which the outbox
  wraps in one as it does a bare post (§6.2.1; added 2026-12-26 after the app's live test sent one), addressed to one community, as a post
  is (P1 of the outbox): `name` the question (required, as a post's title), `content` optional text; `oneOf` for one
  answer or `anyOf` for several (not both), 2 to 15 `Note`s whose `name`s, trimmed, are 1 to 200 characters and all
  different; `duration` one of `PT30M`, `PT1H`, `PT6H`, `PT12H`, `P1D`, `P3D`, `P7D`; `localOnly` optional, `true`
  for votes from here only (the post then does not federate, as the website's). A content warning, `sensitive` and
  a language are taken as for a post; a link or pictures are refused (400), as is a poll to no community or to
  followers or a person (400, "A poll goes to a community"). Each refusal names the rule (400). The answer is 201
  with the poll's `Create`.
- **Q5, the count of voters.** `votersCount` is the number of people who voted, wherever a poll is rendered (C2S
  and federation alike): in a poll of one answer, its votes; in a local poll of several answers, the people its votes
  name. A remote poll of several answers leaves it out (FEP-9967 makes it optional): this server holds that poll's
  counts, not who voted, so the sum it used to give overstated the people.

- **Q6, polls are listed.** The shared keyset listing (`KEYSET_PAGES`) lists polls; it still leaves events out.
  `get_post_list2` keeps its own spelling (`ALPHA_KEYSET_PAGES`) that leaves polls out too. So a poll shows in every
  C2S read, in a Mastodon app's timelines (with its poll, as statuses already carried) and in the website's lists.
- **Q7, an ended poll says so.** A poll whose end has passed carries `closed` (ActivityStreams' own term, FEP-9967),
  its end as a date, wherever it is rendered; an open poll has none. A client then needs no clock of its own to tell
  an ended poll from an open one.

## 6. Not in this stage

- A poll with no end (the alpha API can make one) is still rendered as a plain post, as before; nothing here makes one.
- Editing a poll's choices; closing a poll early.

## 7. Tests

Every rule of §5 with its refusals; Q3 for the website, the alpha API and C2S, each failing without the change; Q5
with a poll of several answers; the fuzz seed for any new route (none planned: the outbox and reads exist).
