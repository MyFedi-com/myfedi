# The bot challenge's classifier protocol

The bot challenge (`ANOOBIS`, `app/anoobis.py`) can ask an external service, the *classifier*, what each signed-out
request to a guarded page is. It is optional: without `ANOOBIS_CLASSIFIER_URL` the challenge decides by user agent
alone (`ALLOWED_AGENTS`), as before.

| Setting | Meaning |
|---|---|
| `ANOOBIS_CLASSIFIER_URL` | The classifier's base URL, e.g. `http://classifier:8080`. Reachable only on a private network. |
| `ANOOBIS_CLASSIFIER_TOKEN` | Sent as `Authorization: Bearer <token>` on every call. |
| `ANOOBIS_TARPIT_URL` | Where `likely-malicious` clients are redirected, e.g. `/maze/` (served by other software). Unset: they get the challenge. Also added to robots.txt's `Disallow` lines. |

## What PieFed sends

Every call is a `POST` with a JSON body describing the current request:

```json
{"address": "203.0.113.5", "user_agent": "...", "sec_fetch_mode": "navigate", "sec_ch_ua": "...",
 "accept_language": "en", "secure": true, "sec_fetch_site": "none", "sec_fetch_dest": "document",
 "sec_ch_ua_platform": "\"Windows\"", "sec_ch_ua_mobile": "?0", "accept": "text/html,...",
 "accept_encoding": "gzip, deflate, br", "disallowed": false, "sign_in": false}
```

`secure` is whether the site is served over HTTPS (`SESSION_COOKIE_SECURE` and the request's storefront). Each other
field is the request header of that name, or an empty string when it was not sent; the user agent is cut to 1024
characters and each header to 512. The last six (`sec_fetch_site` to `accept_encoding`) let a classifier check that
a request's headers agree with each other and with the browser its user agent names; a classifier may ignore them.
`disallowed` is whether this site's robots.txt disallows the requested path for the client's user agent (RFC 9309
matching: the group with the longest user-agent token found in the user agent, else `*`; the longest matching rule,
Allow on a tie), from the same template `/robots.txt` serves, parsed at most every five minutes.
`sign_in` is whether the request is for the sign-in or sign-up page (`auth.login`, `auth.register`).

| Call | When | Answer used |
|---|---|---|
| `/v1/verdict` | a signed-out visitor without a pass asks for a guarded page | `{"class": "likely-human" \| "likely-legitimate-bot" \| "likely-malicious", "signals": ["..."]}` |
| `/v1/challenged` | the challenge page is served to a signed-out visitor | ignored |
| `/v1/passed` | a signed-out visitor solves the challenge | ignored (counted on the admin home, see Counts) |
| `/v1/trap` | `/anoobis/more`, the challenge page's hidden link, is followed; or `/honey`, the honeypot link hidden in pages, unless a person's browser may have been made to ask: a visitor with a pass, a request another site caused (`Sec-Fetch-Site: cross-site` or `same-site`), or a link on this site the user clicked (`same-origin` with `Sec-Fetch-User: ?1`) | `{"listed": bool}`: false means do not trap (a 404 for `/anoobis/more`, the honeypot's gibberish for `/honey`) |
| `/v1/robots` | `/robots.txt` is served to a signed-out client | ignored (a classifier may list a program that reads it and then asks for a page it disallows) |
| `/v1/ancient` | a signed-out client with no pass and no `Authorization` header, whose user agent starts `Mozilla/` (any user agent on the sign-in and sign-up pages), asks for something that gets no verdict: a page open to every client (signing in, about, privacy), an API or federation endpoint, or anything with a method other than GET or HEAD (static files and `/anoobis/more` excepted); only with a tarpit set | `{"ancient": bool, "signals": ["..."]}`: `ancient` true sends the client to `ANOOBIS_TARPIT_URL` (a 303 for a POST) and counts as a `likely-malicious` verdict with the signal `ancient-browser`; where `sign_in` is true, a non-empty `signals` does the same and counts under those signals (elsewhere, and when missing, `signals` is ignored); a classifier should answer from the user agent alone, keeping nothing |

## What PieFed does with the verdict

| Class | Response |
|---|---|
| `likely-legitimate-bot` | the page |
| `likely-human` | the challenge |
| `likely-malicious` | a redirect to `ANOOBIS_TARPIT_URL`, or the challenge when it is unset |

Every signed-out GET or HEAD is a guarded page except what `app/anoobis_gate.py` exempts (federation, APIs, feeds,
signing in, the challenge itself, robots.txt). There, a browser the classifier calls ancient (`/v1/ancient`) is sent to the tarpit all the
same, and on the sign-in and sign-up pages so is a client it answers any signal for; anything else gets what it asked for, and so does every client when that call fails. Signed-in members, onion visitors and visitors with a valid pass never
reach the classifier, and it is asked once per request. Any failure (no answer
within 0.25 s, a status other than 200, an answer of the wrong shape) falls back to `ALLOWED_AGENTS`, and is logged at
most once a minute. A `/v1/trap` call that fails still sends the client to the tarpit: only a crawler that ignores
robots.txt and reads links hidden from people follows that link.

A classifier should not call a client malicious only for being Tor Browser: it follows an older Firefox release, and its
users share exit addresses and one user agent. When the site has an onion domain, the challenge page links to the same
page there, for a visitor without JavaScript or whose browser fails the check; onion visitors are not challenged.

The hidden link appears only when both `ANOOBIS_CLASSIFIER_URL` and `ANOOBIS_TARPIT_URL` are set; otherwise
`/anoobis/more` is a 404.

## Counts

Each verdict is counted in the admin home's usage statistics: requests per class and per signal, and addresses per
class (`app/usage_stats.py`, `record_verdict`). Beside them, solved challenges and their addresses
(`record_challenge_passed`). The admin home names each class by what PieFed does with it: `likely-human` means only
that the classifier did not identify the client, so crawlers that rotate through residential addresses are counted
there too. Solving the challenge proves only that a client runs scripts, which some crawlers do.

Solved challenges are also listed by the name each client gives itself (`usage_stats.solver`): a browser and its version,
or a bot, which is a client that names itself one, links to its operator or does not claim to be a browser. So a crawler
that says what it is and still gets through the challenge can be found and dealt with. At most 50 names an hour are kept,
the rest as "Other", each with its solves and a count of its addresses. No address or full user agent is stored.

The admin home also counts the pages served to anonymous visitors by kind of page (the Flask endpoint, never the URL;
at most 50 kinds an hour, the rest as "Other"), so it shows which pages the challenge does not guard are being read. Requests to the honeypot
link `/honey` are not counted as pages or visitors but on a line of their own, with their addresses; a honeypot visit
the classifier listed is counted as a `likely-malicious` verdict with the signal `honeypot`. Signal names must match `[a-z][a-z-]{0,39}`; at most eight are kept
per verdict and forty names an hour.
