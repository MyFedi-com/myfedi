# Certificates for hosted domains

PieFed can serve several domains (Admin, Domains). The web server in front of it needs a certificate for each. It can
fetch one at the first visit, if it can first ask whether the name is one of yours. PieFed answers that.

| Address | Answer |
|---|---|
| `GET /tls-check?domain=<name>` | 200 for a hosted domain, and for `www.` before one. 404 for anything else, onion domains included. 400 with no `domain`. |
| `GET /tls-check/names` | The same names as plain text, one a line. |

Both answer on any host name, so the web server can use its internal one (`web:5000`).

## Who may ask

**Nobody, until you set `TLS_CHECK_CALLERS`** in PieFed's environment: the addresses that may ask, separated by commas.
Everybody else gets 404 with the body `Not found`, so the list of your domains stays yours.

```
TLS_CHECK_CALLERS='10.89.0.2'
```

- Name the address PieFed sees the web server connect from. In containers, give the web server a fixed address on the
  network they share. Networks (`10.89.0.0/24`) and host names are ignored.
- Add the address the timer below asks from, if it is another one.
- Do not name the container network's gateway while PieFed's port is open to other machines: their requests can arrive
  from that address. `compose.yaml` opens the port to the machine itself only.
- A request with an `X-Forwarded-For` header gets 404 from any address. Visitors reach PieFed from the web server's
  address too, and that header tells them apart. **Your proxy must add it to visitors' requests**, as Caddy and the
  nginx example do; PieFed needs it for their addresses too.

## Domains whose DNS is not ready

Each failed attempt counts toward your certificate authority's limits: Let's Encrypt allows 5 an hour for a name. Tell
PieFed what your domains must point to, and a new one is a yes only once its DNS has been seen to be right:

```
SITE_ADDRESSES='203.0.113.5,2001:db8::5'
SITE_HTTPS_ADDRESS='caddy:443'
```

- `SITE_ADDRESSES` has every public address of your server. A domain with any other address, or a `www.` that has one, is
  not right. An entry that is no address stops PieFed from starting. **Leave it unset behind a CDN**, whose addresses
  your domains have instead.
- PieFed then checks every domain once a minute, through `flask send-queue`, and shows what it found under Admin, Domains.
  It must be able to reach name servers on port 53.
- `SITE_HTTPS_ADDRESS` is where it visits them to see that they answer. Without it that is the first of `SITE_ADDRESSES`,
  which a container often cannot reach.
- `CERTIFICATE_AUTHORITIES` has the authorities your web server uses, as CAA records name them. The default is
  `letsencrypt.org`.
- Domains hosted when you update to this version count as right. So does each from its first right check until you
  remove it, whatever becomes of its DNS: a no would take a working certificate away.

A member who brought their own name gets a code for a TXT record, and administers the domain once PieFed has seen it there.
Without `SITE_ADDRESSES` that is at once.

Without `SITE_ADDRESSES` nothing is checked and every hosted domain is a yes, so set up the DNS before you add a domain.

## Caddy

The shortest form, in Caddy's global options:

```
on_demand_tls {
	ask http://web:5000/tls-check
}
```

and a site for the domains that are not named elsewhere:

```
https:// {
	tls {
		on_demand
	}
	import piefed_routes
}
```

**With only this, hosted domains depend on PieFed being up.** Caddy asks again when it loads a stored certificate after
a restart, and when it renews one. With no answer, visitors get a broken connection instead of your maintenance page.

## When PieFed is down

Keep a copy of the names where Caddy can read it, as one empty file for each name, and let Caddy ask itself:

```
on_demand_tls {
	ask http://127.0.0.1:9080/tls-check
}
```

```
http://127.0.0.1:9080 {
	reverse_proxy web:5000 {
		header_up -X-Forwarded-For
		lb_try_duration 5s
		lb_try_interval 250ms
		@failed status 5xx
		handle_response @failed {
			error 503
		}
	}
	handle_errors {
		root * /srv/hosted-names
		@hosted file /{query.domain}
		respond @hosted 200
		respond 404
	}
}
```

- `header_up -X-Forwarded-For` is needed: this request comes through a proxy, and PieFed would refuse it.
- Caddy gives up on an answer after 10 seconds, so keep `lb_try_duration` well below that.
- PieFed's no (404) is passed on as it is. The copy is read only when PieFed gives no answer or a server error.

Refresh the copy from a timer, every few minutes, asking from an address in `TLS_CHECK_CALLERS`. This replaces it only when PieFed answered with at least one name:

```sh
set -eu
names=$(curl -fsS -m 10 http://web:5000/tls-check/names)
[ -n "$names" ]
cd /path/to/hosted-names
for name in $names; do : > "$name"; done
for file in *; do
    printf '%s\n' "$names" | grep -qxF -- "$file" || rm -f -- "$file"
done
```
