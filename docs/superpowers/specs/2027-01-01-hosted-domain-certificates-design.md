# Certificates for hosted domains: the question a web server asks

Status: design, approved by the owner 2027-01-01. Builds on per-domain identity (2026-10-19) and member sites (2026-12-28, whose §1 leaves
certificates to a spec of their own).

## 1. The gap

A hosted domain works in the app as soon as its row exists. The web server in front must be told of it by hand, or it
has no certificate for the name. Web servers can fetch a certificate at the first visit, but must first ask whether the
name is one of ours: without that, anybody could point names here and use up the certificate authority's limits.

**In this spec:** the app's answer to that question, and a list of the names for when the app cannot answer.
**Not in it:** checking a domain's DNS, showing its state, and the web server's own configuration.

## 2. Prior art (checked 2027-01-01)

| Source | Finding | Use here |
|---|---|---|
| [Caddy, `on_demand_tls`](https://caddyserver.com/docs/caddyfile/options) | `ask` sends `?domain=<name>`; any 2xx is yes, anything else no. Wants an answer in milliseconds, with no DNS or network request | The contract |
| Caddy 2.11.9, `caddytls/ondemand.go` | Gives up after 10 seconds, follows no redirect | No redirect may ever be the answer |
| CertMagic 0.25.6, `handshake.go` | It asks for a new certificate, for a renewal, **and before loading a stored one into memory**. A no, or no answer, at renewal drops a certificate that is still valid | §4 |
| Bluesky's PDS, `/tls-check` | The same contract, for handles | The same path name |

**Libraries:** none needed.

## 3. Rules

| # | Rule |
|---|---|
| HC1 | `GET /tls-check?domain=<name>` answers 200 when `<name>` is a hosted domain, or `www.` before one. |
| HC2 | Anything else is 404: an unknown name, a name under a hosted domain, an onion and its `www.`, `localhost`, an IP address. A missing or empty `domain` is 400. |
| HC3 | The name is compared as hosts are everywhere else (`normalise_host`): case and a trailing dot do not count. A name with a port, a path, credentials or a control character is 404. |
| HC4 | It answers only the web server itself: a request straight from an address in `TLS_CHECK_CALLERS`. Any other gets 404, whatever the name, and so does one that came through a proxy, which has `X-Forwarded-For`. With the setting empty, the default, every request does. |
| HC5 | It depends on no session, account, private instance, bot challenge, lapse, secure mode or rate limit, and never redirects. |
| HC6 | `GET /tls-check/names` gives the same names as plain text, one a line, under HC4 and HC5. It is for a copy kept beside the web server (§4). |
| HC7 | The answers carry `Cache-Control: no-store` and set no cookie. |

**Names under a hosted domain** are not the app's to answer: a PDS gives those out as handles. Whoever runs one has the
web server ask it after the app's no.

## 4. When the app does not answer

Certificates of these domains depend on the answer more than those of names listed in the web server's configuration:

- after the web server restarts, a stored certificate is not used until the app has said yes;
- at renewal, about a month before the end, an error drops the working certificate from memory until the app says yes.

So a deploy, a restart or a locked database would show visitors a broken connection instead of the maintenance page. Two
things prevent it, both on the web server's side, which HC6 makes possible:

1. It retries for a few seconds while the app restarts, within Caddy's 10.
2. When the app still gives no answer (not when it says no), it looks in its own copy of the list.

`docs/` gets a short page with the Caddy configuration for both, naming no real domain.

**A domain whose DNS is later wrong stays a yes.** A no would drop a valid certificate and gain nothing. Only a domain
that is removed becomes a no.

## 5. What changes in the code

- New `app/tls_check.py`: the blueprint, with the two routes, and `certificate_names()`, which reads `domain_rows()`. That
  is cached for 5 minutes and cleared when a domain is added or removed, so there is usually no query.
- `resolve_storefront` (`app/storefront.py`) refuses a host it does not know with 421. The web server asks by an internal
  name, so the routes join `HEALTH_ENDPOINTS`, which is renamed for what it now holds.
- They join the lists of endpoints that the login gate and the bot challenge let through, and those not counted as
  visits. They skip `load_site_globals`, which they do not need, as `/inbox` does.
- One setting in the environment, `TLS_CHECK_CALLERS`: the addresses that may ask, comma-separated. Each is compared with
  the TCP peer that ProxyFix recorded, as `ONION_PROXY_IP` is (`app/onion.py`).
- `compose.yaml` publishes the app's port to the machine itself only, as `compose.prod.yaml` does.
- No migration, nothing on a page.

## 6. Later

The domain check (next spec) adds one condition: a domain being set up, and its `www`, is a yes only once its DNS has
been seen to point here. Each failed attempt counts toward Let's Encrypt's
[limit of 5 an hour for a name](https://letsencrypt.org/docs/rate-limits/). Once it has been a yes it stays one (§4).
**Until that exists, a web server should not be pointed at this answer for domains whose DNS is not ready.**

## 7. Tests

- Every row of HC1 to HC3, with a default, a sister, an onion, a frozen and a kept domain, and the punycode form of an
  international name.
- HC4 over both routes: the header present, empty and repeated; the setting unset, empty, another address, a network, a
  host name, and a list.
- HC5: private instance, secure mode, bot challenge on, lapsed member, a logged-in session, `HEAD`; each answers as
  without it. No answer is ever a 3xx.
- A domain added in the admin is a yes at once, and one removed is a no.
- No query on a second call.
- The two routes have fuzz seeds, like every route.
- `tests/test_caddyfile_routing.py`: the documented configuration is valid and asks this address.

## 8. Security

- The answer names nothing that a visit to the domain would not show. HC4 is there so that the list of every hosted
  domain is not public, customers' sites among them, and to keep the address from being used to load the app.
- The caller's address is the proof, and nothing is answered until one is configured. The header is a second condition,
  needed because visitors reach the app from the web server's address as well.
- HC4 trusts the *presence* of that header, not its content. A client can add the header, which only refuses it; it cannot
  remove the one the proxy adds.
- A proxy in `TLS_CHECK_CALLERS` that adds no `X-Forwarded-For` would expose both routes. The app already needs that header to know a visitor's
  address, and the page in `docs/` says so.
