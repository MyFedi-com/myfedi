# Is a hosted domain working: its DNS, its certificate, and who is told

Status: approved by the owner 2027-01-01; built, see "As built" at the end. Builds on
[certificates for hosted domains](2027-01-01-hosted-domain-certificates-design.md) (HC1 to HC7) and
[member sites](2026-12-28-member-sites-design.md).

## 1. The gap

Adding a domain in the admin says nothing about whether it works. Its DNS may point elsewhere, or not exist yet; its
certificate may be refused. Staff find out by visiting it, and the member who is to run it finds out nothing.

**In this spec:** a check of every hosted domain, what it found in words, on the Domains page and on the owner's page; who
is told and when; and no certificate asked for before the DNS is right.
**Not in it:** the web server's configuration, the metric and its alert (they read §4's record), and setting DNS for
anybody.

## 2. Prior art (checked 2027-01-01)

| Source | Finding | Use here |
|---|---|---|
| [GitHub Pages](https://docs.github.com/en/pages/configuring-a-custom-domain-for-your-github-pages-site/verifying-your-custom-domain-for-github-pages) | Control of a name is proven with a TXT record at a name of its own | DC4 |
| [IETF draft, domain verification](https://datatracker.ietf.org/doc/html/draft-ietf-dnsop-domain-verification-techniques-14) | An underscore label naming the service, and a random value for each account and name | DC4 |
| [Auth0](https://support.auth0.com/center/s/article/troubleshoot-auth0-custom-domains-issues), [Replit](https://docs.replit.com/help/custom-domains-and-dns) | Two usual causes of a failed certificate: a CAA record that leaves the authority out, and an AAAA record beside a right A record | DC2, DC3 |
| [Let's Encrypt, CAA](https://letsencrypt.org/docs/caa/) | Its name in a CAA record is `letsencrypt.org`; parameters after a `;` may narrow it | DC3 |
| [Let's Encrypt, limits](https://letsencrypt.org/docs/rate-limits/) | 5 failed checks for a name an hour | DC5, DC6 |

**Library: dnspython.** The standard library reads addresses only: no TXT, no CAA, no choice of server. aiodns is
asynchronous and needs the C library c-ares; nothing here is asynchronous. dnspython is pure Python and already locked,
as a dependency of email-validator; it becomes a direct one. Tried with 2.9.2 on real zones: it finds the zone, asks the
zone's own servers for A, AAAA, CAA and TXT, and tells a name that does not exist from a server that does not answer. It
does **not** follow a CNAME out of the zone when asked that way: the answer is empty, so the check follows it itself.

## 3. Rules

| # | Rule |
|---|---|
| DC1 | Every hosted domain that is not an onion, `localhost` or an IP address is checked, once a minute, while `SITE_ADDRESSES` is set: the addresses, IPv4 and IPv6, that a hosted domain must point to. Unset, the default, nothing is checked and nothing below applies. |
| DC2 | The name has at least one of those addresses, and no other, in A and AAAA records together. So has its `www.`, unless the domain is a name under somebody's own domain (§5). |
| DC3 | CAA records, where there are any, allow one of `CERTIFICATE_AUTHORITIES` (default `letsencrypt.org`). They are read at the name, then at each parent, and the first set found decides. |
| DC4 | For a name its owner brought, a TXT record at `_piefed-challenge.<name>` holds the code shown to them: random, and different for every link of a member to a domain. The record has to stay for as long as the member runs the site. |
| DC5 | `/tls-check` is a yes for a domain only once DC2 to DC4 have all held at one check. From then on it stays a yes until the domain is removed (HC1, §4 there). Without `SITE_ADDRESSES`, every hosted domain is a yes, as now. |
| DC6 | Once DNS is right, the domain is visited over HTTPS, its `www.` too where DC2 asks for it: a valid certificate for the name, and 200 from `/health`. After a failed visit the next waits 15 minutes, since each may use up one of the authority's 5 failures an hour. |
| DC7 | A domain **works** from the first time DC2 to DC6 all hold. That moment is kept. |
| DC8 | Afterwards DC2 and DC4 are looked at. A domain that has worked and points elsewhere, or nowhere, is **lost** from that check until one where DC2 holds. One whose TXT record is gone goes on working, certificate included (DC5); the missing code is shown as its problem. |
| DC9 | No answer is never "points elsewhere". It is **unknown**, and changes neither "works" nor "lost". |
| DC10 | The domains hosted when this arrives count as having worked: their certificates never depend on the first check. |

## 4. The record

`domain_check`, one row for each domain, made by the check and deleted with the domain:

| Column | Holds |
|---|---|
| `site_domain_id` | Primary key, `ON DELETE CASCADE` |
| `checked_at` | The last check that finished |
| `problem`, `detail` | The first rule that failed, as a short code, and what was seen, such as the address. Null when none did |
| `dns_right_at` | When DC2 to DC4 first held: DC5 |
| `worked_at` | DC7 |
| `lost_since`, `code_missing_since`, `unknown_since` | Null unless it is so now |
| `visited_at` | The last HTTPS visit: DC6 |
| `code` | DC4. Null for a name the instance holds |
| `started_at` | When the 20 minutes of §6 began |
| `staff_told_at` | So that staff are told once |

The migration adds a row for each hosted domain with `dns_right_at` and `worked_at` set (DC10). Linking a member to a
domain that already works changes nothing but the owner; linking one that has not worked starts the clock. `own_name`
with a domain that has not worked makes the code.

## 5. How it looks

**Whom it asks.** The zone's own name servers, so that a change is seen at once and not after the record's TTL. Every one
of them is asked:

- all right: right. All that answered wrong, and none right: wrong;
- some right and some wrong: a change is under way. It is not right yet, and not lost either: shown as such;
- none answered: unknown.

A CNAME that leaves the zone is followed in the same way, 8 steps at most.

**A name under somebody's own domain.** `www.` is asked for when the hosted name is itself the top of a zone. So
`example.com` and `example.co.uk` need it and `forum.example.com` does not, with no list of public suffixes. `/tls-check`
goes on saying yes to the `www.` of both.

**The HTTPS visit** goes to `SITE_HTTPS_ADDRESS` where that is set (`host:port`), as a container often cannot reach its
own host's public address; the certificate is still verified for the real name. Otherwise it goes to the name.

**When.** `flask send-queue`, run every minute, queues one Celery task on the default queue, so that slow name servers
hold up no delivery. A lock keeps two from running at once. 8 domains are looked at together, each for 20 seconds at most.
One domain's failure is logged and leaves the others to go ahead.

## 6. Who sees and hears of it

**Admin, Domains** gets a column: works, waiting (with the reason), lost (since when, and the reason) or unknown, and when
it was last looked at. For holders of `manage domains`.

**The owner's Subscription page**, until the site works: each record to set, with its name, type and value, and the reason
it does not work yet. It says that the TXT record has to stay. Afterwards it shows a problem only when there is one.

| Reason | In words |
|---|---|
| No such name, or no address | "example.com has no address yet" |
| Another address | "example.com points to 203.0.113.5" |
| An IPv6 address that is not ours | "example.com has an IPv6 address that is not this site's: remove the AAAA record" |
| CAA | "A CAA record of example.com does not allow letsencrypt.org" |
| The code | "The TXT record with your code is missing" |
| Servers disagree | "The change has not reached all your name servers" |
| The visit | "The certificate is not ready" or "The site did not answer" |

**Told:**

| When | Who | How |
|---|---|---|
| It works for the first time, and a member runs it | That member | Notification and email, which an admin may reword |
| 20 minutes after `started_at`, and it does not work | Holders of `manage domains`, once | Notification, with the reason |

`started_at` is when the domain is linked to its member. For a name they bring it is `dns_right_at`, since until then it
waits for them. A site linked to nobody tells nobody. **A member is not told when their domain is lost or
their TXT record is gone**: staff are, by the alert that reads §4's record, and the member's page shows it.

## 7. What changes in the code

- New `app/domain_check.py` (the rules, given a way to ask) and `app/dns_lookup.py` (asking: zones, servers, CNAMEs);
  `app/tables/domain_check.py`; one migration.
- `certificate_names()` leaves out the domains DC5 does not allow yet. The domain cache is cleared when one is allowed.
- `link_site` and `unlink_site` keep the code and the clock.
- The Domains and Subscription pages, in both interfaces. The email joins Admin, Messaging.
- `config.py`, `env.sample`: `SITE_ADDRESSES`, `SITE_HTTPS_ADDRESS`, `CERTIFICATE_AUTHORITIES`. An address that is not one
  stops the process at start: a typo must not make every domain look lost.
- `docs/hosted-domain-certificates.md` says how to set them, in place of its warning to set up DNS first.

## 8. Security

- **A name server is chosen by whoever holds the name.** Its address is refused when it is private, loopback or otherwise
  not to be fetched from (`is_refused_address`), before anything is sent. Only DNS is spoken, to port 53.
- Answers are hostile text. Only addresses are shown, in the form `ipaddress` gives them, and the names we asked for. TXT
  and CAA values are compared, never shown or logged.
- The steps, the servers asked for a zone (8) and the time for a domain are bounded, so that one domain cannot hold up
  the rest.
- The code is no secret: it is published in DNS. It is random so that nobody can prepare the record for a name before
  it is linked to them.
- Nothing personal is sent: name servers learn that we asked about a name that points to us.

## 9. Tests

- The rules on made-up answers: every row of DC2 to DC10 and every reason in §6, each with one server, all servers,
  servers that disagree, and none that answers.
- The lookup against a DNS server of the test's own: TCP after a truncated answer, CNAME in and out of the zone, a loop of
  them, a zone with no servers, a server with a private address, one that never answers.
- CAA: none, ours, another's, `;` alone, a parent's, a parameter after the name.
- `/tls-check` before, at and after the first right check; with a domain lost; with the setting unset; after the
  migration, with no check run yet.
- A code removed after the site works: shown, the certificate still a yes, and cleared when it is back.
- The visit: a right certificate, an expired one, one for another name, a 503; not repeated within 15 minutes.
- Each notice once, over two runs and over two workers; none for a site of nobody.
- The owner sees their own domain's records and no other's. Hostile TXT, CAA and CNAME values reach no page and no log.
- No query for each domain on the Domains page.

## 10. Decided (owner 2027-01-01)

| # | Decision |
|---|---|
| Q1 | Every hosted domain is checked each minute for good, not only the names members brought |
| Q2 | A member is not told when their domain is lost. Staff are |
| Q3 | A member may not remove the TXT record once the site works. If they do, staff are alerted after 5 minutes, as for a lost domain, and the site goes on |

## 11. To verify before building

- That the app's containers can reach name servers on port 53, over UDP and TCP.
- That a visit to a name whose certificate was refused makes the web server try again no sooner than asked. If it tries
  by itself, DC6's 15 minutes must allow for that.

**As built** (`app/domain_check.py`, `app/dns_lookup.py`, `app/domain_status.py`, migration `f2b7d9c4a1e8`). Where this
differs from the sections above, this holds:

- The app's containers reach name servers on port 53 over UDP and TCP (checked 2027-01-01).
- **DC4, the code comes before the role:** a member who brought a name administers the domain only once the code has been
  seen (`proved_at`), since a name that still points here from a former customer could otherwise be claimed without proof.
  So linking a name that already works makes a code all the same. Until it is seen the site stays up as it was, the
  member's page shows the records to set, and they are told that it works only afterwards. Once seen, the role stays if
  the record goes: that is DC8. Unlinking forgets the proof. Where domains are not checked, the admin's word is enough.
- **DC6, the 15 minutes** are kept only after a visit that found no valid certificate, or timed out while connecting,
  which is where the web server fetches one. A site that answered wrongly has its certificate, so it is visited again
  the next minute.
- A visit goes to `SITE_HTTPS_ADDRESS`, or else to the first of `SITE_ADDRESSES`, never to what the name resolves to by
  then, and reads no more than the status. It may take 60 seconds for each name in all, apart from the 20 its DNS has.
  It is made from the check after the one that found the DNS right, when `/tls-check` already says yes.
- A domain registered a moment ago is found through the servers of the zone above, which refer to its own, while the
  resolver still says that it does not exist.
- A domain served over plain HTTP is not checked, and stays a yes.
- The record has `code_missing_since`, `problem_name` and `www` besides, and `uncertified_at` in place of `visited_at`.
