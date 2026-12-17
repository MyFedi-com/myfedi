# Organizer referral reward P2: reward periods, notices and the price warning, implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** phase 2 of the organizer referral reward: the free tier as **reward periods** (D4, OR3, OR6, OR7, OR9,
OR12, OR13), the rest of what members and admins see (D5), the notification and email (OR10), and the settings
form's price warning (D6).

**Spec:** `docs/superpowers/specs/2026-12-17-organizer-referral-reward-design.md` (approved 2026-12-17, OR1-OR13).
P1 (settings, the count, the quota) is merged: `app/organizer_reward.py`, plan `2026-12-17-organizer-reward-p1.md`.

**Branch:** `feat/organizer-reward-p2` in a worktree under `.claude/worktrees/`.

## Owner ruling for this phase (2026-12-17)

- **OR13: when a reward period is decided.** Each reward period, the first included, is decided **10 days before
  what the member holds runs out** (`REMINDER_DAYS`, the window of the existing renewal reminders), and on each
  daily run after that until it runs out. This replaces D4's "first grant at once, then the day before each end".
  It leaves time to stop a renewing provider subscription, with a retry on each daily run. A member who stops
  qualifying gets the usual notice before the end. Nobody is granted a period long before it starts. Recorded in
  the spec with this plan.

## Decisions (owner may overrule)

- **Provider kind `reward`.** `RewardAdapter` in `app/payments/adapters/reward_adapter.py`, like `GiftAdapter`:
  prepaid, never available at checkout, no webhook, `cancel` and `cancel_at_period_end` do nothing but answer.
  It's registered in `_ADAPTERS`. A reward period is a `MemberSubscription` with `provider_kind='reward'`,
  `provider_reference='reward:<uuid>'`, `status='active'`, of the member's rewarded offer, with
  `current_period_end = held_until(user, group) + period_days(offer, 1)` (OR12). No `Payment` row, so the ledger is
  unchanged. Like a gift, it grants tier roles and donor status. Members can't cancel it (`NOT_CANCELLED`).
- **The rewarded subscription.** Among the member's active subscriptions to a qualifying offer of a provider in
  `PAYING_PROVIDERS`, `gift` or `reward` (never `complimentary`, OR9), it is the one whose held time runs out last
  (newest on a tie). Its offer and group are what a new period is of. That is the offer held at the moment of the
  decision (OR12: monthly to yearly takes effect at the next period). A member with none, or holding a complimentary
  subscription in that group, gets nothing.
- **Who is granted** (`qualifies_for_reward(user)`): has a rewarded subscription, `paying_referrals(user) >=
  threshold()`, and is not banned or deleted. A banned organizer keeps any period already granted (PM8) but gets
  no new one. *Owner may overrule.*
- **The decision** (`decide_rewards()`, the first step of the daily `end_expired_subscriptions`, before the reminders
  and the expiry sweep):
  - It looks at each member whose rewarded subscription's group has `held_until(user, group) <= now +
    REMINDER_DAYS`, counted with one `paying_referrals_by` query.
  - It takes each member under a row lock (`User` FOR UPDATE, as `referrer_for` does) and commits each on its own,
    so one failure leaves the others done.
  - **Qualifies:** first, every renewing subscription in the group that would charge again is stopped at its
    period end: an active row whose adapter is not prepaid and whose `ends_at` is NULL. That's Stripe, PayPal, and
    a deferred first charge too. `adapter_for(kind).cancel_at_period_end(reference)` is called, and its answer is
    stored as `ends_at`. Then the reward period is added, starting at `held_until` (which is now that end), and the
    member is told (*granted*).
  - **A provider refuses:** no period that day. It's logged as an error, so it reaches the admin error mail, and
    the next daily run tries again. If the renewal is charged in the end, that paid period stands (PM8) and the
    reward is decided again before it runs out.
  - **Doesn't qualify:** nothing is added. If what runs out is a reward period, the member is told once
    (*not renewed*): `MemberSubscription.renewal_noticed_at` is set on that reward row, and so is its
    `reminded_at`, so the day's renewal reminder isn't a second mail.
  - **Qualifies again** before the end, after a *not renewed*: the next daily run grants the period (OR6: "unless
    the count is back up by then") and tells them *granted*.
  - Once a period is added, `held_until` lies beyond the window, so a second run that day does nothing.
  - No payment event hooks: with OR13 the daily run is the only place a period is decided.
- **One migration:** `member_subscription.renewal_noticed_at` (nullable timestamp), with a downgrade, and a row in
  the migrations table of `docs/CHANGES-since-v1.8.10.md`.
- **Reminders** (`remind_expiring_prepaid`) skip a period when something already held in its group runs past its
  end (`held_until(user, group) > current_period_end`). So a reward period followed by the next one, or any paid
  period followed by another, is not mailed "renew it". The existing reminders still follow a reward period that
  will not be renewed.
- **Tier changes (OR7)** need no code of their own:
  - A member who buys another tier while a reward period is held starts paying when the reward period ends: a
    deferred first charge, or a prepaid start, as for gifts. M7's ending of other rows in the group is as for gifts.
  - A non-qualifying offer is never a rewarded subscription.
  - Tests pin all of this.
- **Notification and email (OR10):**
  - The notification is `NOTIF_DEFAULT` with subtype `organizer_reward_granted` or `organizer_reward_ended`. The
    recipient is the author, as for the delivery alerts. It links to the member's subscription page.
  - The email has new catalog entries `organizer_reward_granted` and `organizer_reward_ended`, editable like
    `subscription_expiring`, with placeholders name, site_name, plan, free_until, threshold and renew_url. Their
    templates are `email/organizer_reward_granted.{txt,html}` and `email/organizer_reward_ended.{txt,html}`.
  - Mail is sent through the member's home storefront and in their language, as `send_prepaid_reminder` is.
  - Mail goes after the member's commit, with one try. A failure is logged, and the notification stands. Like the
    renewal reminder, this is account mail, not something members can turn off.
  - *Granted* is sent for each period added. *Not renewed* is sent once per reward period.
- **Displays (D5):**
  - **Billing panel:** a reward row reads "Free until DATE: a referral reward, while enough of the members you
    referred keep paying", with no cancel button.
  - **Referral page:** while a reward row is held, "Your membership is free until DATE while T of the members you
    referred keep paying".
  - **Admin Referrals list:** gains "Free until", the end of each referrer's reward periods. It's shown to
    instance-wide holders only, like the paying column, and fetched with one more query for the page.
  - **Admin:** wherever an admin page names a subscription's provider, `reward` reads "Referral reward".
- **D6 price warning** on the organizer section of Admin → Payments → Codes. It shows when the threshold times the
  cheapest monthly-equivalent price is not more than the dearest qualifying offer's monthly-equivalent price:
  - The cheapest price is taken among active subscription offers of paying providers. A year counts as 12 months.
  - Offers are compared in the same currency only.
  - It's a warning: saving is still allowed. It's shown on the page and after a save.

## Tasks

### 1. The `reward` provider kind and the migration

**Files:** create `app/payments/adapters/reward_adapter.py`; `app/payments/adapters/__init__.py`;
`app/payments/routes.py` (`NOT_CANCELLED`); `app/models.py` (`renewal_noticed_at`); a migration; the spec (OR13);
tests in `tests/test_organizer_reward_periods.py`.

- [x] Spec: add OR13 to the rulings table and replace D4's grant and extend timing with it (done with this plan).
- [ ] Tests first: the adapter answers like the gift adapter (unavailable, no checkout, no webhook, cancels are
  no-ops); `adapter_for('reward')` finds it; a member cannot cancel a reward row (the route refuses, the panel
  offers no button); the migration adds and drops the column.
- [ ] Implement; run the payments adapter, routes and migration tests.

### 2. Who is granted, and of what

**Files:** `app/organizer_reward.py`; `tests/test_organizer_reward_periods.py`.

- [ ] Tests first for `rewarded_subscription(user)`:
  - it picks among paid, gift and reward rows of qualifying offers, never a complimentary row, and returns None
    when the member holds complimentary in the group;
  - it ignores ended rows, rows of offers that do not qualify, and everything when the reward is off;
  - it picks the latest-ending row, and the newest on a tie.
- [ ] Tests first for `qualifies_for_reward(user)`: true at exactly the threshold and false one below it; false
  for banned, deleted, complimentary and non-qualifying members; a member on a gift qualifies (OR9).
- [ ] Implement.

### 3. Deciding reward periods (D4, OR6, OR13)

**Files:** `app/organizer_reward.py` (`decide_rewards`); `app/payments/retention.py`; tests.

- [ ] Tests first:
  - **The window:** a member whose held time ends 11 days out is not looked at, one at 10 days is, and so is one
    whose time has already run out.
  - **Granting:** the period starts at `held_until`, for one billing period of the offer held (a month for monthly,
    a year for yearly, OR12), and what they paid for is kept whole (PM8).
  - **Stopping renewals:** per adapter, with Stripe and PayPal mocked. Stripe's `cancel_at_period_end` answer
    becomes `ends_at`; PayPal's next billing date does too. A deferred first charge with no payment is stopped as
    well. BTCPay and gift rows are left alone.
  - **A provider refusing:** no period is added, an error is logged, and the next run tries again and succeeds.
  - **Idempotency:** a second run the same day does nothing.
  - **One member failing** leaves the others granted.
  - **Not qualifying:** no period. A reward row's end gets one *not renewed*, with `renewal_noticed_at` and
    `reminded_at` set, and no second notice on the next run. A member who qualifies again before the end is granted.
  - **Gifts (OR9):** a gift holder is granted a period starting at the gift's end.
  - **Tier changes (OR7):** buying a non-qualifying tier while a reward period is held defers its first charge to
    the reward's end, and no further period follows. Moving from monthly to yearly makes the next period a year.
  - **Ban and delete:** a banned organizer is not granted, and a deleted one's reward rows end with the account
    (`end_subscriptions_of`).
  - **Lapsing:** after the last period, access lapses on the domain's usual path (`refresh_access`).
  - **Order:** `end_expired_subscriptions` decides before it reminds or ends anything.
  - **Queries:** the number of queries doesn't grow with the count query per member (one `paying_referrals_by`).
- [ ] Implement; run the new tests and the existing payments sweep tests (`tests/test_payments_*`).

### 4. Reminders that know what follows

**Files:** `app/payments/core.py` (`remind_expiring_prepaid`); tests beside the existing reminder tests.

- [ ] Tests first:
  - no reminder for a period followed by another in its group (a reward after a reward, a reward after a paid
    period, a paid period after a gift);
  - the reminders still come for a lone period;
  - the existing reminder tests still pass.
- [ ] Implement.

### 5. Notification and email (OR10)

**Files:** `app/messaging/catalog.py`; `app/email.py`; `app/templates/email/organizer_reward_*.{txt,html}`;
`app/organizer_reward.py`; tests.

- [ ] Tests first:
  - *granted* and *not renewed* each make one notification, with the subtype and a link to the subscription page,
    and send one email with the plan, date and threshold, in the member's language;
  - an admin's rewording (catalog override) is used;
  - a mail failure is logged and the notification and period stand;
  - the catalog test sees the two new entries and their placeholders;
  - the notification renders in the notifications list and in the alpha API's list without error.
- [ ] Implement.

### 6. What members and admins see (D5)

**Files:** `app/templates/payments/_subscription_panel.html`; `app/user/referrals.py` and its template;
`app/admin/routes.py` (`admin_referrals`) and its template; wherever an admin page names a provider; tests.

- [ ] Tests first:
  - the billing panel's reward line, with no cancel button;
  - the referral page's "free until" line, only while a reward row is held, and no names (RC13);
  - the admin list's "Free until" column, for instance-wide holders only and with one query for the page;
  - "Referral reward" wherever a provider is named.
- [ ] Implement; check the modern UI's templates for a copy of any of these pages.

### 7. The price warning (D6)

**Files:** `app/admin/payments_routes.py`; `app/templates/admin/payments_codes.html`; tests in
`tests/test_organizer_reward_admin.py`.

- [ ] Tests first:
  - the warning shows when threshold times the cheapest monthly equivalent is at most the dearest qualifying
    offer's, and not when it is more;
  - yearly offers count as a twelfth;
  - other currencies are left out;
  - there's no warning with the reward off;
  - saving is still allowed.
- [ ] Implement.

### 8. Docs, full suite, review

- [ ] `docs/CHANGES-since-v1.8.10.md`: phase 2 in the organizer reward's row, and the migration.
- [ ] `coverage_floors.ini`: the new adapter module at 100%; raise any module that reached a higher figure.
- [ ] `ruff`; full suite with `PYTEST_WORKERS=6` (or the remote runner if it is back): 0 failures, 0 warnings, every
  floor met, every added line and branch covered (`tests/check_changed_line_coverage.py --branches`).
- [ ] A code review of the branch; fix what it finds; "As built" notes here; then ask the owner before merging.

## As built (2026-12-17)

Tasks 1-8 as planned, with these differences:

- **Refund fix first.** `held_until` and `prepaid_start` read past a cancelled end (`ends_at`); fixed on its own branch
  and merged before the reward periods, which start where held time ends (`capped` in `app/payments/holding.py`).
- **Security reviews during the work:** only rows holding time now are candidates; `_held_end` capped at `ends_at`
  and, after the code review, the same rule as `held_until`; a second lock and look after renewals are stopped, so two
  runs of the daily task cannot both grant.
- **Admin "Referral reward" label:** no admin page names a subscription's provider, so it appears only in /admin/users'
  "free until DATE (referral reward)".
- **Code review of the branch, and the owner's rulings on its money findings (2026-12-17):**
  - A Stripe renewal stopped at its period end can be turned back on in the billing portal, which nothing heard. Now
    the adapter reads `customer.subscription.updated` (only a period-end cancel taken back, from
    `previous_attributes`) as `RenewalResumed`; core stops it again (task `stop_renewal_again_task`) while a reward
    period follows, telling the member (notification `organizer_reward_restopped`), and with none lets it renew. As a
    backstop the expiry sweep cancels at its provider a renewal the reward stopped when it ends, and Stripe's `cancel`
    takes one already cancelled as done. Marked by a new column, `member_subscription.reward_stopped_at`, in the same
    migration. The Stripe webhook needs the event added (CHANGES, Upgrade).
  - A stop no reward period followed (the grant failed after it, then the count fell) was neither told nor reminded:
    such a row is now told once ("not free after", the ended notice now worded so for both cases) and reminded to its
    cancelled end.
  - A refund that ends a period ends the reward periods following it in its group (`withdraw_rewards`), told by
    notification `organizer_reward_withdrawn`.
  - Telling is guarded per member, and the reward step in the daily task cannot hold up the reminders and the sweep.
  - A banned or deleted member is not told about referrals; they get the ordinary reminders.
  - Tests that built states `_started` (M7) makes impossible now use a lone renewing row; a deferred first charge alone
    earns nothing and is left to charge (PM8), as the security review decided.
- The restopped and withdrawn notices are notifications only, not emails.
- **Merged with `main` (upstream v1.9.6 and the rest), 2026-12-17:** the migration `a3d7f2c9e1b4` now revises
  v1.9.6's merge migration `f2b7d9a4c6e8`, which both chains had branched from `b6e1f4a8d2c7` beside, so there is one
  head; the changes file is now `docs/CHANGES-since-v1.9.6.md`, which carries the reward's row.
- **Merged with `main` again (calm reading), 2026-12-17:** calm reading's migration `c8e4a2f6d1b9`, already deployed,
  also revises `f2b7d9a4c6e8`, so `a3d7f2c9e1b4` now revises `c8e4a2f6d1b9`, leaving one head; the changes file's
  migrations table gains its row (62).

## Before the reward is turned on (outside this repository)

Turning the reward on is an admin choosing its tiers. It moves real money: renewals stopped at Stripe and PayPal,
and periods given free. So before then, on the deployment's side:
- how the books record a reward period;
- the terms of service;
- the deployment's own management-system records;
- the threshold chosen with D6's warning in view.
