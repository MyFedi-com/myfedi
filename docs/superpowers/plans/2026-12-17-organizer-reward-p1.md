# Organizer referral reward P1: settings, the count and the quota, implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** phase 1 of the organizer referral reward: the site settings (D1), the count of paying referred members
(D2), the larger code quota and lifetime cap (D3, OR2, OR8), and what members and admins see of them (D5's quota
part). No money moves in this phase: reward periods, notifications and email are P2.

**Spec:** `docs/superpowers/specs/2026-12-17-organizer-referral-reward-design.md` (approved 2026-12-17, OR1-OR12).

**Branch:** `feat/organizer-reward` in a worktree under `.claude/worktrees/`. Tests run on the host checkout's rules
where the worktree cannot (worktree git tests, see tests/README.md).

## Decisions (owner may overrule)

- **One new module, `app/organizer_reward.py`,** holding the settings readers, the count and the qualification
  checks, so `app/referral.py` and the admin and user pages ask one place. It imports models and
  `app.payments.holding` only (no import of `app.referral`, which would cycle through `app.payments.gifts`).
- **Paying providers** are those that take money: `btcpay`, `stripe`, `paypal`. Kept as one tuple
  (`PAYING_PROVIDERS`), so a provider added later is counted only once someone adds it there, on purpose. `gift`,
  `complimentary` and (P2) `reward` never count (OR4).
- **Migrated subscriptions** (`offer_id` NULL, group "legacy") count when they are of a paying provider and paid for
  now, like any other: they were paid for. *Owner may overrule.*
- **"Paid for now"** in SQL, so the count is one query and the admin list can count many referrers at once: a
  prepaid row with `current_period_end > now`; a renewing row (`current_period_end` NULL) with a settled `Payment`
  for its offer and provider since `created_at - SAME_CHECKOUT` (the rule `_paid_for` uses), and `ends_at` NULL or
  in the future. A test pins the SQL to `_paid_for`'s answer for the same rows.
- **Referred accounts** count when not deleted and not banned. A referred account that has itself been deleted is
  already gone from `Referral` (`ondelete='CASCADE'` on `referred_id`).
- **Settings** live in the key-value settings table: `organizer_reward_offers` (list of offer ids),
  `organizer_reward_threshold` (default 10), `organizer_reward_code_quota` (default 110),
  `organizer_reward_lifetime_cap` (default: the code quota; 0 = unlimited). An offer id that no longer exists or is
  no longer a subscription is ignored when read, and dropped the next time the form is saved.
- **The form** is a section "Organizer reward" on Admin → Payments → Codes, below the default referral benefit, saved
  by its own POST route (`/admin/payments/codes/organizer`, permission 'manage monetization'), which needs a
  committed fuzz seed. The offers are a multi-select of active subscription offers. Validation: threshold at least 1;
  code quota at least 1 and greater than the site's per-code cap when that cap is set; lifetime cap 0 or at least the
  code quota (OR8). D6's price warning is P2, with reward periods.
- **Caps** become per member: `caps(user=None)`. Without a user, or for one who does not qualify for the quota, it is
  the site's pair as today. For a qualifying member it is `(code_quota, lifetime_cap)`. `remaining_signups` and
  `under_caps` pass the member, so the lock in `referrer_for` covers the larger quota too. The Pixelfed invite check
  (`app/mastodon/pixelfed_signup.py`, `max_uses`) reports the referrer's own cap.
- **Displays:** the member's referral page shows "N of T referred members are paying" when the reward is on and the
  member holds a qualifying offer; the quota figures already shown change by themselves. The admin referral list
  gains "Paying referrals" for each referrer row's referrer, counted for the page's referrers in one query.

## Tasks

### 1. Settings readers and qualification

**Files:** create `app/organizer_reward.py`; create `tests/test_organizer_reward.py`.

- [ ] Tests first: `reward_offers()` returns the configured ids that are existing subscription offers (unknown,
  deleted and one-off offers dropped); `threshold()`, `code_quota()`, `lifetime_cap()` return their defaults when
  unset, and `lifetime_cap()` follows `code_quota()` until set; `reward_on()` is false with no offers.
- [ ] Tests: `qualifies_for_quota(user)` is true for an active subscription to a qualifying offer of any provider
  (paid, gift, complimentary), false for an ended one, one of another offer, none, and when the reward is off.
- [ ] Implement; run `./run_tests.sh tests/test_organizer_reward.py`.

### 2. The count of paying referred members (D2)

**Files:** `app/organizer_reward.py`; `tests/test_organizer_reward.py`.

- [ ] Tests first, one per inclusion and exclusion for `paying_referrals(user)`:
  - counts: a prepaid paying row before its end; a renewing row with a settled payment; referrals made with an
    earlier code (OR5); a referred member holding a non-qualifying tier (any tier counts);
  - does not count: a gift, complimentary row; a prepaid row past its end; a renewing row with no settled payment
    (a deferred first charge, PM8); one past `ends_at`; an ended row; a banned or deleted referred account; another
    member's referrals; the same referred member twice (two paying rows count once);
  - a migrated row (`offer_id` NULL) of a paying provider counts.
- [ ] Test: for a set of renewing rows, the SQL's answer equals `app.payments.holding._paid_for` row by row.
- [ ] Test: `paying_referrals_by(ids)` returns the same numbers as `paying_referrals` for each, in one query
  (assert the query count).
- [ ] Implement with an EXISTS subquery for the settled payment; run the file's tests.

### 3. Per-member caps (D3, OR2, OR8)

**Files:** `app/referral.py`; `app/mastodon/pixelfed_signup.py`; `tests/test_referral_codes.py`;
`tests/test_organizer_reward.py`.

- [ ] Tests first: `caps()` unchanged with no user and for a non-qualifying member; `(110, 110)` by default for a
  qualifying one; the lifetime cap 0 (unlimited) and a higher one when set; `remaining_signups` gives "10 used of 110"
  arithmetic for a qualifying member who has used the site's 10; a member who stops qualifying falls back and their
  code is refused once over the site cap (signups already made stay); admins exempt as before (RC4).
- [ ] Test: two simultaneous signups at the organizer quota's last place cannot both pass (the existing lock test,
  with the larger quota).
- [ ] Test: the Pixelfed invite check's `max_uses` is the referrer's cap.
- [ ] Implement `caps(user=None)` and pass the member from `remaining_signups`, `under_caps` and the invite check;
  run `tests/test_referral_codes.py`, the Pixelfed signup tests and the new file.

### 4. The admin form

**Files:** `app/admin/payments_routes.py`; `app/admin/forms.py` (beside `DefaultBenefitForm`);
`app/templates/admin/payments_codes.html` (rendered by `_codes_page`); `tests/test_organizer_reward_admin.py`;
`tests/fuzz/corpus/...` seed for the new route.

- [ ] Tests first: the section renders with the current values; saving stores the four settings; each validation
  refuses with its message (threshold 0, quota not above the site cap, lifetime cap below the quota); unknown offer
  ids are dropped; the route refuses without 'manage monetization' and without CSRF.
- [ ] Add the route, form and template section; add the fuzz seed so `tests/test_fuzz_routes_registry.py` passes.
- [ ] Run the new tests and `tests/test_fuzz_routes_registry.py`.

### 5. What members and admins see (D5, quota part)

**Files:** `app/user/referrals.py`; `app/templates/user/referrals.html`; `app/admin/routes.py`
(`admin_referrals`); `app/templates/admin/referrals.html`; tests in `tests/test_organizer_reward.py` and the
existing referral page tests.

- [ ] Tests first: the referral page shows "N of T referred members are paying" only when the reward is on and the
  member holds a qualifying offer; it shows the organizer quota in the quota line; no referred member's name appears
  (RC13). The admin list shows each referrer's paying count; one query for the page.
- [ ] Implement; check both themes' templates if the page has a modern-UI variant.

### 6. Docs, full suite, review

- [ ] `docs/CHANGES-since-v1.8.10.md`: the organizer quota and the admin settings.
- [ ] Translations: new strings wrapped in `_()`/`_l()`; run the project's extraction if the repo keeps the catalogue
  current.
- [ ] Raise `coverage_floors.ini` for any module that reached a higher figure; never lower one.
- [ ] `ruff`; full suite with `PYTEST_WORKERS=6` (or the remote runner if it is back) with 0 failures, 0 warnings and
  100% coverage; check the exit code and for "Interrupted".
- [ ] A code review of the branch; fix what it finds; then ask the owner before merging into the deployment branch.

## As built (2026-12-17)

Where the build departs from the tasks above, each with a test:

- **Caps only rise.** `caps(user)` takes the organizer quota and lifetime cap only where they raise the site's: a cap
  the site leaves unlimited stays unlimited, and one already above them is kept. As planned, a site with no cap per
  code would have lowered organizers from unlimited to the quota.
- **Pixelfed's invite check reports the site's cap**, not the referrer's (task 3 said the referrer's). It answers
  anyone holding a code, and an organizer's larger quota would tell them which tier its owner pays for. Signups are
  still limited by the referrer's own caps, in `referrer_for`.
- **Refunds.** A refund leaves a prepaid subscription active with `ends_at` at its month's end (payments B6), so the
  paying count honours `ends_at` for prepaid rows too, not only renewing ones.
- **The qualifying tiers go through T6.** Choosing a tier, or no longer choosing one, that gives a role the manager
  could not attach is refused them (`_admins_alone`), as on every other route that reaches a tier; a tier an admin
  chose does not stop a manager saving the rest.
- **A qualifying tier taken off sale stays on the form**, marked "no longer sold": it still qualifies its members,
  and the form offering only tiers on sale would have dropped it on the next save of anything.
- **The admin paying column is for instance-wide holders only.** A referrer's count spans every domain, so a holder
  on one domain (or one who has picked a domain) is not shown it.
- **Translations** were not regenerated, as with the fork's other features; the new strings fall back to English.
