# Certificates for hosted domains

PieFed can serve several domains (Admin, Domains). The web server in front of it needs a certificate for each. It can
fetch one at the first visit, if it can first ask whether the name is one of yours. PieFed answers that.

| Address | Answer |
|---|---|
| `GET /tls-check?domain=<name>` | 200 for a hosted domain, and for `www.` before one. 404 for anything else, onion domains included. 400 with no `domain`. |
| `GET /tls-check/names` | The same names as plain text, one a line. |

Both answer on any host name, so the web server can use its internal one (`web:5000`). Both answer 404 to a request with
an `X-Forwarded-For` header, which is how PieFed tells the web server's own question from a visitor's. **Your proxy must
add that header to visitors' requests**, as Caddy and the nginx example do; PieFed needs it for their addresses too.

A domain whose DNS does not point at your server yet is a yes as well. Each failed attempt counts toward your certificate
authority's limits, so set up the DNS before you add the domain.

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

Refresh the copy from a timer, every few minutes. This replaces it only when PieFed answered with at least one name:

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
