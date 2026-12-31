# Organizer referral reward: a bigger code quota and a free tier while referrals keep paying

Status: APPROVED 2026-12-17 (rulings OR1-OR12; OR13 added 2026-12-17 with the phase 2 plan). Phase 1 merged
2026-12-17 (plan `2026-12-17-organizer-reward-p1.md`); phase 2 planned (`2026-12-17-organizer-reward-p2.md`).

## Why

Referral codes reward only the person who joins: a code gives them a gift or a discount (referral codes RC1-RC13;
paid membership D3). A member who brings many paying members in gets nothing for it. The owner wants members who
organize communities to be able to keep bringing people in, and to stop paying for their own membership while the
people they brought keep paying.

## Owner rulings (2026-12-17)

| # | Ruling |
|---|---|
| OR1 | The reward is for members of **qualifying tiers**, chosen by an admin (one or more subscription offers). |
| OR2 | **Quota.** When such a member has used up the site's per-code quota (`referral_max_per_code`, e.g. 10), their code's quota rises to a larger **organizer quota** (e.g. 110). |
| OR3 | **Free tier.** They get a **100% discount** on their qualifying subscription for as long as at least a **threshold** (e.g. 10) of the members they referred are active subscribers. |
| OR4 | **Who counts:** a referred member counts only while they hold a **paid, current** subscription. A gift period (referral or admin gift), a complimentary membership or a reward period of their own does not count. |
| OR5 | **Which referrals:** members referred through **any code the member has had** count (all `Referral` rows with their `referrer_id`), so regenerating a code never costs the reward. |
| OR6 | **Below the threshold:** the discount stops **at the next renewal**. The period already held is kept (PM8: we never short anybody), and the next period is paid for unless the count is back up by then. |
| OR7 | (was Q1) **Only qualifying offers are discounted.** A member who moves to an offer that does not qualify loses the reward: it is not carried over or turned into a discount on the other offer. |
| OR8 | (was Q2) The **lifetime cap** rises too, to at least the organizer quota; an admin may set it higher. |
| OR9 | (was Q3) A member whose qualifying tier is a **gift** is rewarded (the reward period starts after the gift ends). A **complimentary** member is not. |
| OR10 | (was Q4) The member is told when a reward period is granted and when one is not renewed, by **notification and email**. |
| OR11 | (was Q5) The settings are **site-wide**, like the other referral settings (codes already work across storefronts, RC10). |
| OR12 | (was Q6) The reward is **the next billing interval free**: one interval of the offer the member holds (a month for a monthly offer, a year for a yearly one), decided at each renewal while the condition is met. |
| OR13 | (2026-12-17, with the phase 2 plan) Each reward period, **the first included**, is decided **10 days before** what the member holds runs out (the window of the renewal reminders), and on each daily run after that until it runs out. Replaces D4's first grant at once and extension the day before. |

## What exists to build on

- **Referral codes** (2026-10-31 spec): `User.referral_code`, `Referral` (`referrer_id`, `referred_id`, `code`).
  Caps are site settings `referral_max_per_code` (counts the current code, resets on regenerate) and
  `referral_max_per_user` (lifetime), both 0 = unlimited; admins are exempt (`remaining_signups` in `app/referral.py`).
- **Holding periods** (PM8): `held_until(user, group)` in `app/payments/holding.py` counts only time paid for or
  given, and `first_charge_after` defers a renewing tier's first charge to the end of what is held (Stripe
  `trial_end`). A deferred first charge counts for nothing until paid, so deferrals cannot stack.
- **Gift periods**: `start_gift` makes a prepaid `MemberSubscription` with provider `gift` starting at `held_until`;
  it runs out through the expiry sweep (`end_expired_subscriptions`), with the reminders before the end, then lapsing
  and locking (PM4, D4).
- **Complimentary membership**: provider `complimentary`, admin-given, no end date.
- **Cancelling at period end**: every adapter has `cancel_at_period_end`; Stripe and PayPal stop renewing and the row
  keeps `ends_at`.

## Design

### D1 Settings

Site settings in the key-value `settings` table, on Admin → Payments, next to the referral benefit:

- `organizer_reward_offers`: the qualifying offer ids (OR1). Empty, the reward is off and nothing below runs.
- `organizer_reward_threshold`: paying referred members needed (OR3). Default 10.
- `organizer_reward_code_quota`: the organizer quota (OR2). Default 110.
- `organizer_reward_lifetime_cap`: the lifetime cap for a member who qualifies for the quota (OR8); 0 = unlimited.
  Never below the organizer quota: the form refuses a lower value. Defaults to the organizer quota.

A member **qualifies for the quota** while they hold an active subscription to a qualifying offer (paid, gift,
complimentary or reward). A member **qualifies for the free tier** while, in addition, their count (D2) is at least
the threshold and the qualifying subscription they hold is paid or a gift, not complimentary (OR9).

### D2 The count

`paying_referrals(user)`: the number of distinct accounts in `Referral` rows with `referrer_id == user.id` (OR5) whose
account is not deleted or banned and that hold, now, an active `MemberSubscription` with a provider that takes money
(not `gift`, `complimentary` or `reward`) that is paid for: a prepaid one before its `current_period_end`, or a
renewing one with a settled payment (`_paid_for`) and not past `ends_at` (OR4). Any tier counts, not only qualifying
ones. One query, used by D3, D4 and the displays.

### D3 The quota (OR2)

`caps()` gains the member: for a member who qualifies for the quota, the per-code cap is `organizer_reward_code_quota`,
and the lifetime cap is `organizer_reward_lifetime_cap` (OR8). Computed when asked, nothing stored: the settings page then reads
"10 of 110" once the member qualifies. Before the site cap is used up the quota is the site's, so "after the first 10"
(OR2) holds without tracking when it was reached. A member who stops qualifying falls back to the site caps; signups
already made stay.

### D4 The free tier (OR3, OR6): reward periods

The discount is given as **reward periods**, not as a coupon on the provider's charge, so it works the same for
every provider (BTCPay renewals are invoices the member starts; Stripe and PayPal renew by themselves; PayPal has no
coupons for subscriptions, paid membership Q3).

- A new provider kind `reward` (adapter like `gift`: never at checkout, no webhook, prepaid). A reward period is a
  `MemberSubscription` of the member's qualifying offer, `provider_kind='reward'`, starting at
  `held_until(user, group)` and lasting **one billing period of that offer** (`period_days(offer, 1)`).
- **Granting** (as amended by OR13). The daily sweep looks at members whose held time runs out within the next 10
  days: one who qualifies for the free tier gets one reward period starting when what they hold runs out. What they already paid for is kept, not refunded (PM8). A renewing provider
  subscription to the qualifying offer is set to cancel at its period end (`cancel_at_period_end`), so it is not
  charged for time the reward period covers.
- **Extending** (as amended by OR13). The same look 10 days before a reward period ends: if the member still
  qualifies, it adds the next reward period; if not, it adds nothing (OR6) and tells them, and the daily runs until
  the end grant it after all if the count is back up. That window is "the next renewal".
- **After the reward stops.** The last reward period runs out like a gift: the existing reminders, then lapsing after
  the domain's grace, then locking (PM4) until the member pays again. Paying again while a reward period is still held
  starts the paid period when it ends (PM8, deferred first charge).
- **Tier changes** (OR7): reward periods are only ever of a qualifying offer. A member who moves to an offer that
  does not qualify keeps the reward period already granted (PM8) but gets no further one; what they pay for the
  other offer starts when it ends (deferred first charge), unless that offer is a higher tier: then the reward
  period ends as it starts (owner 2026-12-30, paid membership D5). Moving between qualifying offers (monthly to yearly) takes
  effect at the next renewal: the next reward period is one interval of the offer held then (OR12).
- **Gifts** (OR9): a member on a gift of a qualifying offer is granted their first reward period starting when the gift
  ends. A complimentary member gets none: they pay nothing to discount.
- Reward periods are listed like gifts in the member's billing page and in the admin subscription list
  (provider "Referral reward"), so the ledger shows what was given and why.

### D5 What people see

- **The member's referral panel** (user settings): the quota as today; when qualifying offers exist and the member holds
  one, "N of T referred members are paying" and, while rewarded, "Your membership is free until DATE while T of the
  members you referred keep paying". No names: who referred whom stays admin-only (RC13).
- **Admin referral list** (`/admin/referrals`): a column with each referrer's paying count and whether they are
  rewarded now.
- **Notification and email** (OR10), in the member's language, each once per event:
  - *granted*: "Your membership is free until DATE, because T of the members you referred are paying";
  - *not renewed*: "Fewer than T of the members you referred are paying, so your membership is no longer free after
    DATE", with a link to renew. The existing reminders before the end of a period still follow.
  The email honours the member's mail settings as other account mail does; the notification is always shown.

### D6 Abuse

- A member could refer accounts they pay for themselves. They pay full price for each counted account; the admin
  should set the threshold so that T times the cheapest counted price is more than the qualifying tier's price (shown
  as a warning on the settings form when it is not).
- Refunded or charged-back payments stop counting when the provider reports them (they no longer settle `_paid_for`).
- Admins are exempt from the caps already (RC4) and gain nothing more here.

## Phases

1. D1-D3 and D5's quota display: settings, the count, the quota. No money involved.
2. D4 reward periods and the rest of D5 (notification and email), with D6's settings warning.

Each phase: tests first (the count's every inclusion and exclusion, the cap arithmetic, granting, extending and stopping
at the boundary, cancel-at-period-end per adapter, PM8 never shortening a paid period), full suite with 100% coverage,
a fuzz seed for any new route, then the owner's go-ahead to merge and deploy.
