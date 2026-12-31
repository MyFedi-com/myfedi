# Member sites: a subscription that brings a hosted domain and its administration

Status: design, for approval. Builds on per-domain identity (2026-10-19), domains as tenants (2026-11-20), paid
membership (2026-11-15) and roles carried by tiers (`app/tier_roles.py`).

## 1. The gap

A site can host many domains and sell subscription tiers. It cannot sell a tier whose member runs one of those domains:

- a sign-up always belongs to the domain it is made on, whatever tier is chosen;
- a tier gives every member the same roles, and a role's domains are the role's own, so no tier can give each member
  the administration of a different domain;
- most of a domain's settings need `change instance settings` or `manage domains`, which reach every domain;
- a role granted by hand outlives the subscription, and its holder is never locked for lapsing
  (`User.access_has_lapsed` spares anyone holding a role).

- a domain's NSFW switch does not decide what that domain shows (§7a).

**In this phase:** the points above, and what happens when the subscription ends.
**Not in it:** buying names, DNS and certificates, checkout consent, closing a domain, moving an account between
domains. Each has its own spec. Until then staff add the domain and link it to the member.

## 2. Prior art (checked 2026-12-28)

| Source | What it does | Use here |
|---|---|---|
| `app/tier_roles.py` | Grants a tier's roles and ends them with access, grace included | Extended, not copied |
| `RolePermissionDomain` | Limits a role's permission to chosen domains | Used as it is: one role per member site |
| `DomainConfig` | Per-domain settings with inheritance | Used as it is |
| Hosted Ghost and Discourse | Sell a site on the customer's own name. One web search found no public description of how they model a lapsed customer's administration | Nothing to reuse |

**Libraries:** none needed.

## 3. Rules

| # | Rule |
|---|---|
| MS1 | An offer may name a **sign-up domain**: an account made by choosing it belongs to that domain, whichever domain the form is on. |
| MS2 | An offer may **include a site**. While a member holds such an offer, they administer the hosted domain linked to them. |
| MS3 | A member has at most one member site, and a domain at most one owner. |
| MS4 | The owner's powers are a fixed list (§6), on that domain only. They never include running code, other domains, payments, or the accounts of paying members. |
| MS5 | When the offer ends, administration lasts for the member's grace, then the site is **frozen** for a set number of days. Holding the offer again within them restores it. |
| MS6 | A freeze does not touch the domain's other members: they read, post and renew as before. Nobody new may join. |
| MS7 | After the freeze an unpaid site is **kept**: the instance's admins run it, and paying again does not give it back by itself. |
| MS8 | The primary and the default domain, and an onion domain, can never be a member site. |
| MS9 | An owner may **silence** an account of their site, with the existing silence, and **report** it to the instance's admins, who alone ban. |
| MS10 | **NSFW is each domain's own setting**: it decides what that domain shows, and changes nothing on another domain. |

## 4. Schema

- `offer.signup_domain_id`: nullable FK to `site_domain`, `ON DELETE SET NULL`.
- `offer.includes_site`: boolean, default false.
- `member_site`: `id`; `owner_id` (FK `user`, `SET NULL`, unique); `site_domain_id` (FK, `CASCADE`, unique, not null);
  `role_id` (FK `role`, not null); `state`; `ended_because` (`cancelled`, `unpaid`, null); `own_name` (the member brought
  the name, so the instance does not hold it); `created_at`; `frozen_at`; `kept_at`.
- Setting `member_site_freeze_days`, instance-wide, default 30.
- One migration with a tested downgrade.

## 5. The sign-up domain (MS1)

**Choosing it.** `/register` works out the tier first, then its sign-up domain, and uses that one domain for: the
uniqueness check on the name (users, communities and feeds), `site_domain_id` and `instance_id`, and the address shown
before paying ("You will be `name@example.com`"). A gift code for the offer does the same.

**Which offers may have one.** The admin form refuses a sign-up domain that does not federate, is an onion, does not
charge its members, or whose registration offer is in another group. Otherwise its accounts would never lapse, since
lapsing follows the home domain (`_registration_group`).

**When it no longer holds** (the domain later closes sign-up or stops charging), the offer is not offered at
registration, with a warning on the Payments page. It never falls back to another domain without saying so.

**On an onion** the sign-up domain is ignored and the offer is not offered: an account made there is local-only, and must
not silently become one that federates.

**Resuming a payment.** `registration_checkout` looks for the pending tier among the tiers of the *current* storefront,
and takes that storefront's own offer when it isn't there. With accounts on another domain that could charge for the
wrong tier. It must look on the account's home domain, and refuse rather than substitute.

**Logging in.** A bare name means this domain's account (2026-10-19). The payment result page and the verification mail
therefore give the full handle and link to the home domain.

**As built** (`app/payments/signup_domain.py`, migration `a6d2e8c4f1b9`):

- With a code typed, the name is checked once the code is known, since the code may give another tier than the one chosen
  and must not be tried before the captcha.
- A referral code admits to the domain it is used on. It never gives a tier whose sign-up domain is another one, and its
  discount cannot be used for such a tier.
- Only a subscription may have a sign-up domain, and it must be sold there. A domain that is one cannot be deleted.
- A country is declined when either domain declines it.
- The provider sends the browser back to the home domain, except from an onion.

## 6. The owner's role (MS2, MS4)

Linking a domain to a member makes a role for it from one constant, `SITE_OWNER_PERMISSIONS`, each limited to that domain.
The role is not listed publicly and cannot be put on an offer (`may_attach` refuses it).

| Given | Why |
|---|---|
| edit domain branding | Name, logos, look, sidebar |
| **edit domain settings** (new, §7) | Its behaviour |
| create local communities, administer all communities, administer communities pages | Running its communities |
| moderate all communities, remove and restore content, turn comments off, view modlog | Moderating |
| **silence users** (new permission, §6a) | Uses the existing silence on the site's own accounts |
| shown as admin | Members see who runs it |

| Refused | Why |
|---|---|
| manage theme code | Templates run on the server with its secrets: full instance admin |
| administer all users | Adds accounts that never pay, and shows email addresses |
| ban users, manage users | Locks out or deletes an account whose holder pays the instance. The owner silences and reports; the instance's admins ban after reviewing the report |
| manage domains, change instance settings, manage monetization, and every other permission that cannot be limited | They reach every domain |

A test fails when a permission is added to the catalogue without being placed in one of these tables.

**Granting.** `_wanted` in `app/tier_roles.py` also yields the member site's role while the owner has an active
subscription to an offer that includes a site and the site is `active` or `frozen`. The grant is `via_tier`, so ending
it, the grace, the modlog entry and the permission cache all work as they do for any tier's role, and a lapsed owner is
locked like anyone else.

**As built** (`app/member_sites.py`, `app/admin/member_site_routes.py`, migration `c3f8a5d1e7b4`):

- Three more permissions are refused, which the tables above did not name: `manage domain connected accounts` (it holds
  the secrets of apps that members sign in to), `approve registrations` and `view user details` (email and IP
  addresses). The test that places every permission is in `tests/test_member_sites.py`.
- The role is "Owner of <domain>", or numbered where that is too long or taken. Nobody can edit, delete or grant it. It
  is left out of the names in a page's footer, which would tell one owner of the others.
- The owner counts as staff to others who hold a permission on one domain (`holds_staff_grant`), and as a member to
  everybody else.
- Linking locks the member's subscription until it commits, so one that ends at the same moment leaves no role behind.
- A site whose owner's account is gone can be linked to somebody else, which makes it afresh.
- The hostile input test of §10 found that a domain's description was written to its pages as it was typed. It now
  keeps only the formatting a post may have (`app/branding.py`).
- The admin home page no longer shows how the server is doing to somebody whose only role comes with a subscription.
- The Domains page names each site's owner, and since step 6 its state and the reason while frozen (§8).

## 6a. Silencing and reporting (MS9)

**The existing silence is reused** (`app/shared/account_state.py`, `set_silenced`): the same columns, effects, refusals,
warning and modlog entry. There is no second mute and no new table (owner 2026-12-28).

What is new is only who may use it. Today it comes with `administer all users`, which an owner is not given. A
permission `silence users`, which can be limited to a domain, allows silencing and lifting it, and the warning that goes
with it. `administer all users` goes on allowing both.

- An owner reaches only accounts whose home is their domain (`may_act_on_user`), never the instance's admins or staff.
- **Tier roles must not shield an account.** `may_act_on_user` refuses a holder on one domain any act on somebody who
  holds a role, to protect staff. Where tiers carry roles, that protects every paying member, so an owner could silence
  nobody. For a holder on one domain, a grant made by a tier (`via_tier`) no longer counts, unless it is a member site's
  own role. An admin's grant still does. This also changes what other holders on one domain may do to paying members,
  so the tests cover each caller of `may_act_on_user`.
  A password reset is the exception (`may_reset_password`): its link signs in as the account, with every role it has,
  so there a tier's role protects its holder too.
- **What silence does to a local account:** comments are refused, and posts are held for review. Whoever holds `moderate
  all communities` for a held post may approve it, the owner included, and approving one lifts the hold on posts, as
  today.
- **Silence belongs to the account, not to a site:** a silenced member is silenced on every domain. The instance's admins
  can lift it.
- For visitors from other domains and remote accounts, an owner uses community bans, as any moderator does.
- The owner needs a page that offers silence without the rest of the user pages: a control on the member's profile. It
  shows no email or IP address.

**Report.** "Report to the admins" on an account or its content makes an ordinary report on the account, already
escalated, with the owner's words. It goes to those holding `administer all users` for the account. The owner is told
when it is resolved, not what was found out about the account. Banning stays where it is (`ban_refusal`).

**As built** (`app/shared/site_moderation.py`, `app/user/site_moderation_routes.py`, no migration):

- The silence page takes an optional message to the member, who is told either way, as with a silence through the admin
  APIs. Lifting tells them nothing, also as there.
- "Lift silence" shows while comments are refused. Approving a held post lifts only the hold on posts, so the rest of
  the silence can still be lifted; and a new account waiting for its first approval is not a silenced one.
- An owner can lift a silence that an admin of the instance set, because there is one silence and it does not say who may
  lift it.
- "Report to the admins" is offered to whoever may silence the account and does not already administer it. The post or
  comment it is made from is linked in the admin queue. Where the admins chose to ignore reports on the account, this
  one is refused too, and says so.
- The reporter gets the same notice when the report is resolved, ignored or deleted, naming nobody.
- Until step 5 gives owners a role of their own, an admin gives them one with this permission, and that protects them as
  it does staff.

## 7. `edit domain settings`

A new permission that can be limited to a domain. It opens the Misc page for that domain with these fields and
no others (owner 2026-12-28: the rest would show a customer the spam defences and the instance's roles): `enable_downvotes`, `enable_gif_reply_rep_decrease`, `enable_chan_image_filter`,
`enable_this_comment_filter`, `allow_local_image_posts`, `community_creation_admin_only`, `show_inoculation_block`,
`default_filter`, `local_feed_all_domains`, `language_id`, `meme_comms_low_quality`, `public_modlog`, `choose_topics`,
`filter_selection`, `enable_nsfw`, `enable_nsfl` (once §7a is built), and `registration_mode`, as Open or Closed only.

Deliberately not in it:

- `additional_js` runs in every visitor's browser, the instance's admins included.
- Upload permissions and limits, and `allow_default_user_add_remote_community`: they spend shared storage and traffic.
- `redirect_policy`: its loosest choice lets a link that starts on the site land anywhere (owner 2026-12-28).
- `private_instance`, email verification, captcha, and everything about payment and referrals.

The allowed list is checked when saving, not only in the form: a posted field outside it changes nothing.

It never reaches the default domain, even when held on every domain, because the others inherit that one's settings. A
registration mode other than Open or Closed that staff have set stays until the holder picks one of those two.

## 7a. NSFW as each domain's own setting (MS10)

**Today:** the switch is checked when a community or feed is made and on the communities page. Lists of posts
(`app/reads/posts.py`), search and the popular lists look only at the *member's* `hide_nsfw`. And a peer's NSFW community
is taken in when any domain has the switch on. So one domain turning it on lets NSFW posts reach members of a domain that
has it off. This is a defect today wherever two domains differ, member sites or not.

**What a domain shows.** On a domain with the switch off, no NSFW post, comment, community or feed appears, whatever the
member prefers: lists, search, popular and random, profiles, notifications' previews, RSS, sitemaps, link previews, live
updates and every API. A direct link to one says that this site does not show it. With the switch on, the member's own
`hide_nsfw` decides, as today. One clause in one place (`nsfw_clause`), used by every query, so that no page can forget it.

**One exception:** authors always reach their own posts, to edit or delete them.

**What is stored does not change** (owner 2026-12-28). A remote community or feed marked NSFW is taken in when any domain
has the switch on, and refused when none has; an NSFW post in any other community is always stored. The switch hides,
and never drops: a dropped post cannot be had back, and would leave gaps for a domain that turns the switch on later.

**Turning it off** hides what is there and deletes nothing. Local NSFW communities on
that domain cannot be opened there; their owners are told. Domains that inherit the setting follow the default domain's.

**Unchanged:** the country restriction, the content warning page, and the rule that a local community cannot be marked
where its domain's switch is off. A mark it already has stays until somebody unticks it on the edit form, whose box
still works then; no other save, and no edit by a moderator elsewhere, clears it, which would show what the switch hides.

`enable_nsfl` is treated the same way in every point.

## 8. States

| From | When | To |
|---|---|---|
| (none) | Staff link a domain to a member holding an offer that includes a site | `active` |
| `active` | The role's grant has ended (the grace is over) | `frozen`; `frozen_at` set |
| `frozen` | The owner holds such an offer again | `active`; `frozen_at`, `ended_because` cleared |
| `frozen`, unpaid | `member_site_freeze_days` have passed | `kept`; `kept_at` set, `owner_id` cleared |
| `frozen`, cancelled | The same | Stays `frozen`, and staff are told that the name is to be handed over |
| `kept` | Staff link it to a member again | `active` |

**Cancelled or unpaid.** `cancelled` when the member used Cancel here, cancelled at the provider, was refunded in full, or
moved to an offer without a site. `unpaid` when a prepaid period ran out or the provider ended the subscription because
payments failed. The provider says which (`SubscriptionEnded.by_member`): Stripe by the reason
`cancellation_requested`, PayPal by its CANCELLED event, where failed payments give SUSPENDED. An ending with no reason
counts as `unpaid`, and cancelling what had already ended unpaid changes nothing. Staff can still correct the reason
while the site is frozen, since a wrong `unpaid` would cost the member their name: the notice sent on freezing says
which was recorded.

**An own name** (`own_name`) is never `kept`, since the instance does not hold it. After the freeze the instance's admins run it while the name points here (Q2).

**Who moves it.** `advance_member_sites` runs in the frequent job beside `remove_expired_grants`, not only daily. It locks
each row, is safe to run twice, and one site's failure does not stop the others.

**Joining a frozen or kept site.** One predicate, `joining_stopped(domain)`, makes `registration_mode_of` answer Closed
without overwriting the owner's stored choice, so it comes back on unfreezing. Every way in asks it: the form, OAuth, the
alpha, Lemmy, Mastodon and PeerTube APIs, codes and gifts, and an offer's sign-up domain. Existing members' renewals do
not: those are sold as before (MS6).

**An owner who is banned or deleted** loses the grant at once. The site is frozen as `unpaid` for a ban, and staff are
told in both cases.

**Notices**, by the site's notifications and email: to the owner on freezing (reason, last day to pay), 7 days before the
end, and at the end; to the holders of `manage domains` at each change. The domain's other members are told nothing on a
freeze, since nothing changes for them.

**As built** (`app/member_site_states.py`, migration `d7b1f4a9c2e6`):

- The last day to renew is fixed when the site freezes (`member_site.last_day`), so changing `member_site_freeze_days`
  moves nobody's date. It lasts to the end of that day, UTC. A freeze of 7 days or fewer has no second warning.
- `member_site.told` holds the last stage the owner was told of, so nothing is sent twice. The notification is made in
  the transaction that changes the site; the email follows, and one that fails is logged and not tried again.
- Why a subscription ended is recorded on it: `member_subscription.cancelled_at` is set when its member cancels, is
  refunded in full or moves to another tier. A site whose offer stopped including one counts as cancelled, since that
  is not the member's doing.
- Somebody who closes their own account counts as having cancelled; an account that an admin deletes or bans, as unpaid.
  A ban ends the role on the next run of the job, and lifting it while the subscription runs gives the site back. Its
  notice says that the account is banned.
- Correcting the reason sends the owner their notice again. Corrected to unpaid after the last day, the site is kept.
- `DomainInfo.joining_stopped` closes registration, and the request's `g.site` says Closed with it. An admin can still
  add an account there. Unlinking a kept or frozen site opens it again as its settings say.
- The Domains page has the days, for holders of `change instance settings`.
- The email is one of the texts an admin may reword (Admin > Messaging).

## 9. Admin pages

- **Payments, an offer:** the sign-up domain, and "includes a site".
- **Domains:** the owner and state of each; "Link to a member" (refused by MS3, MS8, or when the member holds no such
  offer), "Unlink", and the reason while frozen. All need `manage domains`; linking also needs Admin, because it grants a
  role.
- **Site** and **Misc** open for the owner, on their domain only. Every other admin page refuses them.
- **The member's Subscription settings:** their site, its state and dates, and a link to administer it.

## 10. Security

- An owner's request that names another domain (`?domain=`, a posted field, a kept session choice, an object's id) is
  refused. Tested over every admin route, not a sample.
- The owner cannot run script on their domain through branding: the sidebar, about and announcement HTML and the CSS are
  tested with hostile input, with the owner's permissions.
- An NSFW post is asked for on a domain with the switch off through every list, page and API that can return a post: a
  sweep over the routes, so a new one fails until it is covered.
- Personal data: the owner sees no member's email or IP address on any page. Tested.
- Two subscriptions starting at once, a repeated webhook, and a link made during a freeze each leave one owner, one role
  and one grant.

## 11. Tests

Every rule and transition above, each surface in §8 that can make an account, and the time boundaries: the last second of
the grace and of the freeze. The owner's reach is tested against every admin endpoint. Migration up and down. 100%
coverage, as for all code here.

## 12. Build order

1. NSFW per domain (§7a). First, because it mends a defect that exists now.
2. `edit domain settings` and the Misc page.
3. `signup_domain_id`, registration, and resuming a payment on the home domain.
4. `silence users` for owners, and report to the admins.
5. `member_site`, the owner's role, linking, granting.
6. Freeze, keep, notices, the member's page.

Each lands on its own with its tests and works without the next.

## 13. Decided (owner 2026-12-28)

| # | Decision |
|---|---|
| Q1 | An owner silences, with the existing silence, and reports. They do not ban. The instance's admins ban after reviewing the report |
| Q2 | An owner who brought their own name stops paying: after the freeze the instance's admins run the site for its paying members, while the name still points here |
| Q3 | Moving to a tier without a site is a cancellation, so the name is theirs |
| Q4 | NSFW becomes each domain's own setting, which an owner may change |
