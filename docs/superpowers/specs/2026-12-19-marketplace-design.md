# Marketplace: classifieds and member shops, federated as FEP-0837 listings — design

Date: 2026-12-19. Status: DRAFT, awaiting the owner's approval (rulings MK1–MK12 are the owner's, 2026-12-19; the
questions in §Q are open).

## Why

The owner wants members to be able to sell: individuals selling their own things (classifieds), and members on
chosen paid tiers (artists, small businesses) running a shop. The site itself sells too. flohmarkt
(codeberg.org/flohmarkt/flohmarkt, AGPL-3.0) shows that classifieds federate well over ActivityPub. We take its ideas,
not its code. flohmarkt is a separate Python/CouchDB app, built around one locality with a radius and face-to-face
trades. We build the same capability into PieFed, location-agnostic, so that members sell under the accounts they
already have.

## Owner rulings (2026-12-19)

| # | Ruling |
|---|---|
| MK1 | Build it **into this application**, inspired by flohmarkt; do not deploy flohmarkt. |
| MK2 | **Both classifieds and shops.** Shops are for members holding chosen **shop offers** (subscription offers an admin selects) and for the site itself. |
| MK3 | **Location agnostic**: no community coordinates, radius or distance. |
| MK4 | **Only local members** may list. Remote users can see listings and contact sellers. |
| MK5 | **Payments are seller payment links.** A listing may carry the seller's own payment link (Stripe, PayPal, Ko-fi, …). The site never takes payment for a listing. |
| MK6 | **Every local member may post classifieds.** |
| MK7 | **Listings federate.** |
| MK8 | **Physical goods, digital goods and services** may all be listed. |
| MK9 | **Approval for new sellers.** A member's listings wait for staff approval until staff approve that member as a seller; after that their listings publish directly. |
| MK10 | **Delist on downgrade.** When a member stops holding a shop offer, their shop listings are delisted. Delisting **federates as a `Delete`**, and the listings **come back** (federated anew) when the member holds a shop offer again. |
| MK11 | **Prohibited items:** any item or service that is unlawful to sell or transact in the seller's, the buyer's or the site operator's legal jurisdiction. |
| MK12 | **Seller approval can be withdrawn**; withdrawal takes down the seller's listings. |

## Prior art (researched 2026-12-19)

- **FEP-0837 Federated Marketplace** (codeberg.org/fediverse/fep, `fep/0837/fep-0837.md`, DRAFT, 2023-08-17). This
  is ValueFlows over ActivityStreams:
  - A `Proposal` (REQUIRED: `id`, `type`, `purpose` `offer`|`request`, `attributedTo`, `publishes`, `to`; OPTIONAL:
    `name`, `content`, `location`, `reciprocal`, `unitBased`) publishes an `Intent` (REQUIRED: `id`, `type`,
    `action` `transfer`|`deliverService`, `resourceConformsTo` (any URI), `resourceQuantity {hasUnit,
    hasNumericalValue}`; OPTIONAL: `availableQuantity`, `minimumQuantity`).
  - The price is the `reciprocal` Intent, with unit `currencyAmount`. Intent ids are the fragments `#primary` and
    `#reciprocal`.
  - The type SHOULD be `Proposal`, but implementations MAY use `Note` for interoperability. Software without
    marketplace support MAY show a proposal as a `Note`.
  - Negotiation (`OfferAgreement`, `AcceptAgreement`, `RejectAgreement`) is optional for us: the trade happens
    outside the protocol.
  - Implementations: flohmarkt 0.18+, Mitra 4.11 (paid subscriptions), Fedify (PR #579), Menuverse.
- **flohmarkt** (HEAD c425593, `routes/activitypub.py::item_to_note`, `routes/fep0837.py`):
  - **Listing:** a public `Note` (name, description and "Price: X CUR" in `content`; images and the FEP-0837
    Proposal in `attachment`; hashtags in `tag`), addressed to Public with followers in cc.
  - **Buyer contact:** a **direct `Note`** to the seller, `inReplyTo` the listing, with a `Mention` of the seller.
  - Inbound listings outside the instance's radius are rejected (`enforce_perimeter`); MK3 drops that.
  - Mistakes not to copy: the price carries unit `one` instead of `currencyAmount`, `resourceConformsTo` is
    hard-coded to Wikidata Q35120, and the reciprocal route is mounted on `/primary`.
- **Mitra** (`FEDERATION.md`): links Proposals from actors with FEP-0ea0 payment links (crypto only).
- **Bonfire** (`bonfire_valueflows`): its marketplace is "in development". **WordPress ActivityPub / WooCommerce,
  Ghost, Pixelfed, Funkwhale:** no federated product listings found. Smithereen and Gancio: not checked.
- **flohmarkt's compatibility chart:** Mastodon, Misskey forks and Mitra interoperate fully. Lemmy 0.18 "doesn't
  work at all". This application receives Mastodon-style `Create`/`Note` direct messages already
  (`app/activitypub/routes.py`, `process_chat`).

**Consequence:** we emit listings the way flohmarkt does, but with a correct FEP-0837 Proposal, and take buyer
contact as a direct message. Peers without marketplace support then show a readable post with images and the
price, and flohmarkt peers can parse the Proposal.

## What exists to build on

- **Community kinds** (`Community.kind`, `COMMUNITY_KIND_*`). A local `microblogs` community on each federating
  domain (spec 2026-12-09-per-domain-microblogs-design.md) files posts that are Notes rather than Pages, with their
  own serializer (`app/activitypub/serializers/microblog.py`, chosen in `post_to_page`).
- **Post status** `POST_STATUS_REVIEWING` (0): stored, but hidden from listings and outboxes (`Post.status >
  POST_STATUS_REVIEWING` filters). Deletion federates through `delete_post` (`app/shared/tasks/deletes.py`).
- **Offers and holdings**: `Offer` (subscription offers in `offer_group`s), `MemberSubscription`, and
  `holds_offer(user, offer)` (`app/payments/core.py`). `refresh_access(user)` is called wherever what a member holds
  changes (payment events, the expiry sweep, cancellation, gifts).
- **Reports** (`Report`, types user/post/reply/community/conversation), with local reports handled by staff.
- **Site settings**: `get_setting` / `set_setting`.
- **Conversations** (`Conversation`, `ChatMessage`), which take inbound `Create`/`Note` DMs.

## Design

### D1 Terms

- A **listing** is a post in a marketplace community (D3) with a `Listing` row (D2).
- A **classified** is a listing of kind `classified` (MK6). A **shop listing** is of kind `shop` (MK2).
- A **seller** is a local member with a `MarketplaceSeller` row. Its status is `pending`, `approved` or `withdrawn`.
- The **site shop** is the shop that admins run (MK2: the site sells). Admins may post shop listings without holding
  a shop offer, as admins are exempt elsewhere (referral caps). The listings are attributed to the admin's account,
  or to an account an admin chooses for the shop (Q3).
- **Shop offers** are the `Offer` ids in the setting `marketplace_shop_offers` (MK2).

### D2 Data

New tables (an additive migration):

- `listing`:
  - `post_id` (PK, FK `post.id`, `ON DELETE CASCADE`), `kind` (`classified`|`shop`).
  - `category` (`physical`|`digital`|`service`, MK8).
  - `price_minor` (BigInteger, ≥ 0; 0 = free), `currency` (ISO 4217, one of `marketplace_currencies`).
  - `quantity` (Integer, NULL = not stated), `payment_url` (≤ 1024, NULL = none).
  - `delisted_at` (DateTime), `delisted_reason` (`downgrade`|`withdrawn`|`expired`|NULL).
  - `ap_generation` (Integer, default 0, D7).
- `marketplace_seller`: `user_id` (PK, FK `user.id`, `ON DELETE CASCADE`), `status`, `created_at`, `decided_at`,
  `decided_by` (FK `user.id`, `SET NULL`), `reason` (≤ 256, shown to the member on withdrawal).

There is no location column (MK3).

### D3 Where listings live

- Each federating domain gets a local community of a new kind, `COMMUNITY_KIND_MARKETPLACE` (`marketplace`), named
  `marketplace`. It is made the way the microblogs communities are (PM1, PM2 of the 2026-12-09 spec), and it is
  made only while the marketplace is enabled (`marketplace_enabled`, default off).
- A domain that does not federate uses the primary's. `marketplace` becomes reserved for communities, users and
  feeds. An existing local community of that name keeps it and logs a warning (as PM7).
- A member's listings are filed in their home domain's marketplace. Each domain's marketplace page lists the
  listings of every local marketplace: one pool (as PM5).
- Members do not join a marketplace community as members, and only listings can be posted to it: the ordinary post
  form refuses it, and the listing form (D4) is the only way in.

### D4 Posting a listing

The form is **New listing**: on the marketplace page, and on the member's own shop page (D9) when they may run a
shop. Its fields:

- title and description (markdown), and up to the site's gallery limit of images (as gallery posts);
- kind: `classified`, or `shop` (offered only to a member who holds a shop offer, and to admins);
- category (MK8);
- price and currency (`marketplace_currencies`, a site setting listing ISO 4217 codes; the first is the default);
- quantity (optional);
- payment link (optional, D6);
- a required tick: "I confirm this listing is lawful to sell where I am, where the buyer is, and where this site
  operates" (MK11), with a link to the site's prohibited-items page (`marketplace_rules_url`, a site setting).

Who may submit:

- **Classified:** any local member who is not banned, whose access has not lapsed (`access_lapsed_at`), and whose
  seller status is not `withdrawn` (MK6, MK12).
- **Shop:** the same, plus they hold a shop offer, or are an admin (MK2).

What happens on submit:

- A member with no `marketplace_seller` row gets one with status `pending`.
- A `pending` seller's listing is saved with `POST_STATUS_REVIEWING`. It is visible only to the seller and to staff,
  is not federated, and staff are notified (MK9).
- An `approved` seller's listing is published at once and federated (D7).

Comments on a listing are **off** (`comments_enabled = False`): buyers contact the seller privately, as flohmarkt
does (D8).

Editing a published listing federates an `Update`. Deleting one federates a `Delete`, as for any post.

### D5 Seller approval and withdrawal

There is a new admin screen, **Admin → Marketplace**, listing pending sellers with their pending listings. An admin
or staff member may:

- **Approve** the seller. The status becomes `approved`, every `POST_STATUS_REVIEWING` listing of theirs is
  published and federated, and the seller is notified by notification and email.
- **Reject** a single pending listing. The post is deleted (never federated, so nothing goes out), and the seller is
  told why.
- **Withdraw** an approved seller, giving a reason (MK12). The status becomes `withdrawn`. Every published listing
  of theirs is delisted with reason `withdrawn`, which federates a `Delete` (D7). The seller is notified and can no
  longer list.
- **Reinstate** a withdrawn seller. The status goes back to `approved`. Whether their withdrawn listings come back is
  Q4.

Every decision is written to the moderation log (`ModLog`) with the actor and the reason.

### D6 Payment links

- `payment_url` must be an absolute `https://` URL of at most 1024 characters, with no credentials in it. Whether
  any host is allowed or only an admin-kept list is Q2.
- On the listing page it is a button, "Pay the seller". It carries `rel="nofollow noopener noreferrer ugc"` and has
  a line under it: "Payment goes directly to the seller. This site does not process or guarantee payments" (MK5).
  The site keeps no record of payments for listings.
- **Federated:** an FEP-0ea0 payment `Link` in the Note's `attachment`, with `href` set to the seller's URL and
  `rel` including `payment`. The exact `rel` and `mediaType` values are *To verify* against FEP-0ea0 before the plan.
  (FEP-0837's own 0ea0 rule applies to links that point *at a Proposal*, so it does not apply here.)

### D7 Federation out

A published listing is a **`Note`**, sent from the seller's actor in a `Create` to Public, cc the seller's
followers, as microblog posts are. A new serializer, `app/activitypub/serializers/listing.py`, is chosen in
`post_to_page` and in the send path, as the microblog one is. The Note contains:

- `id` and `url`: the listing's AP id (below). `name`: the title.
- `content`: the description as HTML, followed by a line with the price ("Price: 12.00 USD", or "Free") and the
  category. Peers that ignore the Proposal still show what it costs.
- `attachment`: the images (`Document`s, as gallery posts), the FEP-0837 `Proposal` (below), and the payment
  `Link` (D6) if there is one.
- `tag`: the post's hashtags. `commentsEnabled`: false.

The Proposal is:

```json
{
  "type": "Proposal",
  "id": "<listing ap id>#proposal",
  "purpose": "offer",
  "attributedTo": "<seller actor>",
  "name": "<title>",
  "content": "<description html>",
  "published": "<published>",
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "publishes": {
    "type": "Intent",
    "id": "<listing ap id>#primary",
    "action": "transfer | deliverService",
    "resourceConformsTo": "<category URI>",
    "resourceQuantity": {"hasUnit": "one", "hasNumericalValue": "1"},
    "availableQuantity": {"hasUnit": "one", "hasNumericalValue": "<quantity>"}
  },
  "reciprocal": {
    "type": "Intent",
    "id": "<listing ap id>#reciprocal",
    "action": "transfer",
    "resourceConformsTo": "<currency URI>",
    "resourceQuantity": {"hasUnit": "currencyAmount", "hasNumericalValue": "<major units, e.g. 12.00>"}
  },
  "unitBased": true
}
```

Notes on the Proposal:

- `action` is `deliverService` for the `service` category and `transfer` otherwise.
- `availableQuantity` is left out when no quantity is stated. `reciprocal` is left out when the price is 0 (a gift,
  as in the FEP).
- The **category URI** and **currency URI** are Wikidata entity URIs from a fixed table in code: physical good,
  digital good, service, and the ISO 4217 currencies. The table and its entries are *To verify* against Wikidata
  before the plan.
- The JSON-LD `@context` gains `https://w3id.org/fep/0837` on listing objects only.

**Listing ids and the generations.** A `Delete` makes peers keep a tombstone for that id, and Mastodon will not
re-create a deleted id. So a listing that comes back (MK10) must federate under a **new id**:

- A listing's AP id is `<post ap_id>` while `ap_generation` is 0, and `<post ap_id>/g/<n>` after that.
- Relisting increments `ap_generation` and sends a `Create` with the new id.
- Fetching an old generation's id answers 410 with a `Tombstone`. The local page URL never changes.

**Delisting** (MK10, MK12, Q5) sets `delisted_at` and `delisted_reason`, hides the listing from every page and API
except the seller's own "Delisted" list, and federates a `Delete` of the current generation's id. **Relisting**
clears both fields, increments `ap_generation`, publishes and federates.

### D8 Federation in

- **Buyer messages.** A direct `Create`/`Note` from a remote actor to a seller arrives through `process_chat`, as
  today. If it is `inReplyTo` a listing (any generation's id), the conversation records the listing (a nullable
  `conversation.listing_post_id`, FK `post.id`, `SET NULL`), and the conversation shows "About: <listing title>".
  Local members contact a seller with a **Message the seller** button. It opens a local conversation carrying the
  listing (every seller is local, MK4).
- **Public replies** to a listing are refused (`commentsEnabled` is false, and the refusal is logged in the AP log),
  as for any post with comments off.
- **`OfferAgreement`** to a listing is not supported (MK5: trades happen outside the site). It is logged as ignored.
- **Remote listings** (Notes from other servers that carry a Proposal) are stored and shown as they are today, as
  microblog posts. Showing them in the marketplace is Q1.

### D9 Pages and APIs

- **Marketplace page** `/market`, and the community page of the `marketplace` community, which redirects to it.
  - A grid of published listings, newest first, with photo, title, price, kind and seller.
  - Filters: kind, category, currency, price range, a search box (the post search, narrowed to listings), and the
    seller.
  - Signed-out visitors see it if the site lets them browse.
- **Listing page**: the post page with a listing panel (price, category, quantity, "Message the seller", "Pay the
  seller", "Report") in place of comments.
- **Shop page** `/u/<name>/shop`: a seller's published shop listings and their classifieds. Its "New listing" button
  appears for the seller.
- **Seller's own page** `/market/mine`: their listings in four groups: pending, published, delisted and withdrawn.
- **Lemmy/PieFed API**: listings come out as ordinary posts of their community, with the price line in `body`, so
  existing clients degrade gracefully. A listing-aware API (and C2S) is out of scope.

### D10 Reports and prohibited items

- Every listing has **Report**. A new reason, "Prohibited item or service (unlawful where the seller, buyer or this
  site is)", is added to the post report reasons and shown only on listings. Reports on listings are local and go to
  staff, as reports on local posts do.
- Staff act on a report by deleting the listing (a federated `Delete`), withdrawing the seller (D5), or both.
- Inbound `Flag`s on a listing land as post reports, as today.
- The prohibited-items text itself is the site operator's, published at `marketplace_rules_url`. The application
  ships no legal text. MK11's rule is enforced by the seller's tick (D4), the rules page, reports and staff
  takedown. Nothing checks it automatically: the buyer's jurisdiction is unknown when an item is listed.

### D11 Shop offers: delisting and relisting (MK10)

- A new function, `sync_shop_listings(user)` (`app/marketplace/shop.py`), is called wherever `refresh_access(user)`
  is (every place where what a member holds can change), after the commit. It does two things:
  - If the member is not an admin and holds no shop offer: each published shop listing is delisted with reason
    `downgrade` (D7).
  - If they hold one again and their seller status is `approved`: each listing delisted for `downgrade` is relisted.
- Listings delisted for another reason (`withdrawn`, `expired`) are not touched. Classifieds are never touched by
  this.
- An admin removing an offer from `marketplace_shop_offers` runs the sync for every member holding that offer, in a
  Celery task.
- The member is notified when their shop listings are delisted and when they come back.

### D12 Settings

These are site settings on Admin → Marketplace. Their defaults are placeholders for the owner to set (no policy is
chosen here):

- `marketplace_enabled` (off).
- `marketplace_shop_offers` (empty; while empty, only admins may post shop listings).
- `marketplace_currencies` (`USD`).
- `marketplace_rules_url` (empty; while empty, the form refuses listings and tells admins to set it).
- `marketplace_payment_hosts` (Q2).
- `marketplace_listing_days` (Q5).

### D13 Privacy and data

- No location is collected (MK3).
- The seller's payment URL is public by choice.
- Deleting an account deletes its listings (cascade), and the existing account deletion federates their `Delete`s.
- Data export includes the member's listings and seller status.

### D14 Legal notes for the operator (facts, not legal advice; *To verify* with counsel)

- The US INFORM Consumers Act (15 U.S.C. 45f) obliges marketplaces to verify "high-volume third party sellers": 200+
  sales and $5,000+ in 12 months. Only sales whose payment the marketplace processed count. Under MK5 the site
  processes none.
- Its requirement of a way for consumers to report suspicious activity on a listing is met by D10.
- Some US states' marketplace-facilitator sales-tax laws reach platforms that do not process payment (for example
  Washington).
- These notes shape the design (MK5, D10) but are the operator's to confirm. Nothing in the application depends on
  them.

## Testing

- Unit tests for every rule in D4–D11, with edge cases and failure paths:
  - who may list each kind, the `pending` → `approved` → `withdrawn` → reinstated transitions, payment URL
    validation, the price edge cases (0, the maximum, currency precision);
  - delisting and relisting under each reason, `sync_shop_listings` called from every `refresh_access` site, and the
    admin removing an offer from the setting.
- **Federation contract tests** (spec 2026-12-11-federation-interop-contracts-design.md):
  - Our listing Note validates against FEP-0837's required fields.
  - flohmarkt's `create_item_from_proposal` input shape, taken from its source as a fixture, parses our output.
  - A Mastodon-style DM `inReplyTo` a listing links the conversation.
  - A fetch of a past generation answers 410 `Tombstone`.
- Template and route tests for every page in D9, signed in and signed out. New routes get their committed fuzz seed.
- Coverage stays at 100%, and floors only rise.

## Phasing (one plan each)

1. **P1:** data, settings, the marketplace communities, posting, seller approval and withdrawal, pages, reports
   (D2–D5, D9, D10, D12, D13). Nothing federates yet: listings are
   not sent to other servers until P2.
2. **P2:** federation out and in (D6 federated part, D7, D8), with the contract tests.
3. **P3:** shop offers: delisting and relisting (D11), and the generations (D7).
4. **P4 (only if Q1 is yes):** remote listings in the marketplace.

## Questions for the owner (§Q)

| # | Question | Recommendation |
|---|---|---|
| Q1 | Show **remote listings** (Notes with an FEP-0837 Proposal from flohmarkt and others) in the marketplace, read-only, with "Message the seller"? | Yes, as P4, once our own listings are live: it makes the marketplace bigger than our membership. |
| Q2 | **Payment links:** any `https` host, or only hosts on an admin-kept list (`marketplace_payment_hosts`, e.g. Stripe, PayPal, Ko-fi)? | An admin-kept list. Unknown hosts are the usual phishing vector, and the list is cheap to extend. |
| Q3 | **The site shop:** post under each admin's own account, or under one account an admin designates (e.g. a shop or brand account)? | One designated account, so the site's listings have one seller identity that doesn't change with staff. |
| Q4 | **Reinstated seller:** do listings taken down on withdrawal come back, or does the seller relist by hand? | By hand: withdrawal usually follows a problem, so each listing should be looked at again. |
| Q5 | **Listing expiry:** should listings expire after a set number of days (`marketplace_listing_days`, delisted as `expired`, relistable by the seller), and if so after how many? | The owner's call (a policy value). 0 means never. |
| Q6 | **Requests** (`purpose: request`, "wanted" posts), or offers only? | Offers only for now: flohmarkt has only offers, and requests can come later without changing the data model. |
