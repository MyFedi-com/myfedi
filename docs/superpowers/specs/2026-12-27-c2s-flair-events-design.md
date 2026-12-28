# C2S stage 30: post flair and event posts

Status: approved by the Owner, 2026-12-27 ("approve both designs, build the server first"). Builds on the outbox (2026-12-18-c2s-api-design), the community reads
(2026-12-20-c2s-communities-read-design, K1–K7) and the shared post code (`app/shared/post.py`).

## 1. The gap

A community's moderators give it flair (a short label with colours, some of which blur a post's pictures), and a
member picks any number of those flairs when writing or editing a post; anyone can show a community's posts of one
flair. On some servers a post can be an event (a start and an end, a place or an online link, a cost, an attendee
limit). The website and the alpha API do all of this. A client of the C2S API can read it but not write it:

- every C2S read already builds posts with `post_to_page`, so a post carries its flair as `tag` entries of type
  `lemmy:CommunityTag` and a dated event as an `Event` with `startTime` and the other fields (`app/activitypub/util.py`);
- but no C2S read names a community's flairs: they are only in the public `Group` actor (`lemmy:tagsForPosts`), which
  `community_item` leaves out;
- no read shows a community's posts of one flair (the website's `?flair=`);
- the outbox never reads `tag`, so a post cannot be given flair, and refuses an `Event` on Create and on Update
  ("a Create needs a Note, Article or Page"), so an event cannot be made, nor edited from the object a read gave;
- **a bug:** an outbox `Update` of a post calls `shared_post.edit_post` with no flair and no hashtags, and that code
  clears both (`post.tags.clear()`, `post.flair.clear()`), so every C2S edit removes the post's flair and hashtags.
- a member's flair blocks (made on the website) are applied to the website's lists but not to the C2S reads.

## 2. Prior art (checked 2026-12-27)

| Source | What it says or does | Status |
|---|---|---|
| PieFed's flair federation (join.piefed.social admin note; this repo's `Community.flair_for_ap`) | The `Group` lists its flairs in `lemmy:tagsForPosts` as `lemmy:CommunityTag` objects (`id`, `display_name`, `text_color`, `background_color`, `blur_images`); a post names its flairs in `tag` by those objects. A newer form (`CommunityPostTag`) is also served in the Group's `tag`. | Shipping, PieFed |
| Lemmy post tags (RFC, v0.19.15 notes) | Posts carry `lemmy:CommunityPostTag` objects in `tag` (id under the community, a display name); listed as a feature with its interface still to come. | Partly shipping |
| FEP-8a8e (events, draft) | An `Event` with `startTime`, `endTime`, `timezone` (a zone name, for wall times), a location; `startTime` may be missing for a postponed event. Implemented by Mobilizon, Gancio, WordPress. | Draft |
| Mobilizon extensions | `joinMode` (free, restricted, external, invite), `externalParticipationUrl`, `isOnline` with a link, `participantCount`, `maximumAttendeeCapacity`; a location as `Place` with a `PostalAddress`. Gancio uses a plain string address. | Shipping, Mobilizon |
| ActivityPub §6.2–6.3 | The outbox's `Create` and `Update` of an object. | Recommendation |
| Alpha API (pyfedi) | `post/assign_flair`, a post's `flair_id`, `input['event']` on post creation. | Shipping, not C2S |

**Libraries:** none needed. `flair_for_form`, `find_flair_id`, `Community.flair_for_ap`, `community_post_query`'s
flair filter and block handling (`app/community/routes.py`), `CreateEventForm`'s checks
(`app/community/forms.py`), `get_timezones` (`app/utils.py`), `Instance.can_event` and the shared post code.

**A difference to keep, not fix:** pyfedi's `joinMode` carries the website's "Cost" (free, donation, paid), not
Mobilizon's participation modes. The reads already send it so; this stage accepts the same values and changes
nothing in federation. *To verify:* whether upstream means it.

## 3. Options

- **A. The existing vocabulary. Proposed.** The community item names its flairs as the `Group` does; a post's flairs
  are `tag` entries naming them; an event is an `Event` object in the outbox's `Create` and `Update`, with the fields
  the reads already send. Each write goes through the shared post code the website uses.
- **B. Flair through the alpha API's shape.** Refused: the app speaks C2S only.

## 4. Decisions (the Owner, 2026-12-27)

1. **Flair:** shown on posts (with `blur_images` covering pictures), a community's posts shown by one flair, and any
   number of the community's flairs chosen when writing or editing. Hiding a flair and member flair stay on the
   website.
2. **Events:** shown, handed to the phone's calendar, and written in the app with the website's event form.
3. **Times:** the app shows them in the phone's zone and adds the event's own wall time when its zone differs (an
   app matter; the server sends times with their offset and the zone name, as it does).
4. No RSVP: pyfedi has none (`event_user` is unused).

**For approval:**
- The existing scopes: `write:statuses` for posts with flair and events (as every post); no new sign-in.
- **F6:** the C2S reads leave out posts of flairs the member has hidden on the website, as the website's lists do.

## 5. Behaviour

- **F1, a community's flairs.** `community_item` (and so the community reads and the proxy's answer for a
  community) names `lemmy:tagsForPosts` (the key the `Group` actor uses): the community's flairs as `lemmy:CommunityTag` objects (`id`, `display_name`,
  `text_color`, `background_color`, `blur_images`), ordered by name, as `Community.flair_for_ap(version=1)` builds
  them; left out when the community has none.
- **F2, posts of one flair.** A community's posts read (`/u/<a>/communities/<id>`) takes `flair=<a flair's id>`: only
  posts with that flair, in the same order and pages, the page links keeping the parameter. A flair of another
  community, or none known, answers an empty page (as the website shows no posts). Amended 2026-12-27 while
  building: a value that does not look like a flair's id answers the same empty page, not 400, since an id is an
  opaque string and no line between "malformed" and "unknown" holds (a flair's stored `ap_id` may have any shape).
  Only that one parameter value is added; the sorts work as before.
- **F3, flair on Create.** A post's `tag` may name flairs: entries of type `lemmy:CommunityTag` with the `id` of one of
  the target community's flairs (as F1 names them). Entries of other types are ignored as now. An id of no flair of
  that community is refused: "{id} is not a flair of {community}" (400), nothing made. Duplicates count once.
- **F4, flair on Update, and the bug.** An `Update` of a post keeps its flair and its hashtags unless the object names
  them: with `tag` naming flairs (F3's rules), the post's flair becomes exactly those; with `tag` present and naming
  none, the flair is removed; with no `tag`, it stays. Hashtags are kept as they are in every case (the app does not
  edit them). A test fails without the fix.
- **F5, events.** The outbox's `Create` and `Update` take an `Event` object (as a `Page` with these fields):
  - `startTime` and `endTime` (required, ISO 8601 with an offset), `timezone` (a zone name `get_timezones` lists;
    required), `isOnline` (a boolean), `onlineLink` (http or https; required when online), `location`
    (`{"address", "city", "country"}`, each text, all required when not online; other keys refused), `joinMode`
    (`free`, `donation` or `paid`; `free` when left out), `maximumAttendeeCapacity` (a whole number from 0; 0 or left
    out is no limit), and an `attachment` `Link` for more information (http or https).
  - The checks are `CreateEventForm`'s, with its words: a time in the past ("This time is in the past."), a start
    after the end ("Start must be less than end."), an online event without a link, a place without its address,
    city or country, and (amended 2026-12-27 after a security review) a link no post may store or link to: one that
    cannot be parsed or whose host a browser reads otherwise (`url_is_storable`), or whose domain is refused
    (`link_refused`: banned, or `*.pages.dev` while that setting is on; "Links to {domain} are not allowed."), or
    longer than its 1024-character column ("Links can be at most 1024 characters."). The same check runs in the
    shared post code (`refuse_event_links`, in `edit_post` before anything changes) for every path that makes or
    edits an event, and in the website's event form (amended 2026-12-27 after two more security reviews). Each is refused (400) with that reason, nothing made.
  - Times are kept in UTC as the website's form keeps them; the reads send them as they do now.
  - Refused (400, "Events cannot be posted to {community}") where `Instance.can_event` is false.
  - A picture (`image` or an `Image` attachment, as stage 20's posts) is the event's banner, as the website's form.
  - An `Update` of an event post may send the `Event` the reads gave; an `Update` of a post that is not an event
    refuses an `Event` ("This post is not an event"), and an event post's `Update` as a `Page` keeps its event.
- **F6, hidden flair.** The C2S post reads (timelines, community posts, a feed's or topic's posts) leave out posts
  with a flair the owner has hidden (`CommunityFlairBlock`), as `get_deduped_post_ids` and `community_post_query`
  do, except a community read filtered (F2) by that very flair, as the website.

- **F7, event posts in the reads (amendment, 2026-12-27, found while building).** The C2S reads of a community's
  posts (newest and sorted), a feed's, a topic's and the joined communities' left event posts out: they list through
  `KEYSET_PAGES`, whose `hides_events` is set ("change when events are supported", `app/reads/posts.py`). They now
  list them, as the website's community, feed and front pages do. The Mastodon API keeps leaving them out (its clients
  have no event), and Timeline and Tube stay as the website's own Timeline and Tube, which hide them too. A spelling
  `C2S_KEYSET_PAGES` (`KEYSET_PAGES` with events shown) is passed down; nothing else in a listing changes.
- **F8, a bare event (amendment, 2026-12-27, found by a client's live test).** An outbox wraps a bare object in a
  Create (ActivityPub C2S §6.2.1), but only a `Note`, `Article`, `Page`, `Question` or `Feed`: a bare `Event` was
  refused as "unsupported activity", though a `Create` of the same Event was made. `as_activity` now wraps an `Event`
  too, with the same check that its `attributedTo` is the owner.

## 6. Tests

Each behaviour with its edges and failures, in `tests/test_c2s_flair_events.py`: F1 present and absent and its order;
F2 with a flair, another community's, unknown and odd values, the page links; F3 good, foreign and repeated ids; F4 the
bug (fails without the fix), replace, clear, keep, hashtags kept; F5 each field, each refusal with its words, the
UTC storing, the instance gate, the banner, the Update rules; F6 each read and the F2 exception. Fuzz seeds for any
new route argument. Coverage stays at 100%.

## 7. Not in this stage

Hiding and unhiding flair, member flair, moderators' flair lists, RSVP, fees and tickets (the website's form does
not ask them), a `CommunityPostTag` write.
