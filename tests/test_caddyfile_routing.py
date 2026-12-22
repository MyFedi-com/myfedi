"""The Caddyfile sends only the paths FastAPI serves to the notifications service.

`handle /notifications/*` sent every path under /notifications to
fastapi_server.py, which serves only /notifications/stream. Flask's
POST /notifications/all_read ("Mark all as read") therefore reached FastAPI and
came back as `{"detail":"Not Found"}`. Each `handle` path in the Caddyfile must
name a route FastAPI really serves, and must not cover any Flask route.
"""
import pathlib
import re

import fastapi_server
from app.mastodon.streaming.server import Settings, build_app

CADDYFILE = pathlib.Path(__file__).resolve().parent.parent / 'Caddyfile'

# The Caddyfile names its host, ACME email and onion host as {$PIEFED_DOMAIN}, {$ACME_EMAIL} and {$PIEFED_ONION};
# Caddy fills them from the environment when it loads the file, and these tests do the same with test values.
ENV = {'PIEFED_DOMAIN': 'piefed.example', 'ACME_EMAIL': 'admin@piefed.example',
       'PIEFED_ONION': 'testonionaddress.onion'}


def caddyfile_lines():
    """The Caddyfile's lines with its {$NAME} placeholders replaced by the test values."""
    text = CADDYFILE.read_text()
    for name, value in ENV.items():
        text = text.replace('{$' + name + '}', value)
    return text.splitlines()


def handled_blocks():
    """(path matcher, upstream) of every `handle <path> {` block, comments ignored."""
    blocks, path = [], None
    for line in caddyfile_lines():
        line = line.split('#', 1)[0].strip()
        match = re.match(r'^handle\s+(/\S*)\s*\{$', line)
        if match:
            path = match.group(1)
        upstream = re.match(r'^reverse_proxy\s+(\S+)', line)
        if upstream and path is not None:
            blocks.append((path, upstream.group(1)))
            path = None
    return blocks


def handled_paths():
    """The path matchers of every `handle <path> {` block."""
    return [path for path, _upstream in handled_blocks()]


def caddy_matches(matcher, path):
    """Caddy's path matcher: exact, unless it ends in `*`, which is a prefix match."""
    if matcher.endswith('*'):
        return path.startswith(matcher[:-1])
    return path == matcher


def test_the_caddyfile_hands_fastapi_only_paths_it_serves():
    fastapi_paths = {route.path for route in fastapi_server.app.routes}

    assert handled_paths(), 'expected at least the notifications stream block'
    for matcher, upstream in handled_blocks():
        if upstream == 'piefednotifs:8000':
            assert matcher in fastapi_paths, f'{matcher} is proxied to FastAPI, which does not serve it'
        else:
            assert (matcher, upstream) == ('/api/v1/streaming*', 'streaming:4000')


def test_mastodon_streaming_goes_to_the_streaming_process_and_covers_all_it_serves():
    """Every route of the streaming app is under the one prefix Caddy sends it, and the port is the entrypoint's."""
    built = build_app(None, Settings(), None, None)
    assert {route.path for route in built.routes} == \
        {'/api/v1/streaming/health', '/api/v1/streaming/{path:path}', '/api/v1/streaming'}
    assert all(caddy_matches('/api/v1/streaming*', route.path) for route in built.routes)
    assert '--port 4000' in (CADDYFILE.parent / 'scripts' / 'entrypoint_streaming.sh').read_text()


def test_no_flask_route_is_shadowed_by_a_caddy_handle_block(app):
    for rule in app.url_map.iter_rules():
        # A rule's static prefix is enough: a path under a Caddy prefix matcher is
        # shadowed whatever its variable parts are.
        static_path = rule.rule.split('<', 1)[0]
        for matcher in handled_paths():
            assert not caddy_matches(matcher, static_path), \
                f'Caddy sends {rule.rule} ({rule.endpoint}) to FastAPI via `handle {matcher}`'


def test_mark_all_as_read_is_a_flask_route_the_old_matcher_would_have_shadowed(app):
    """Pins the regression: the old wildcard covered this path, the new matcher does not."""
    assert any(rule.rule == '/notifications/all_read' for rule in app.url_map.iter_rules())
    assert caddy_matches('/notifications/*', '/notifications/all_read')
    assert not any(caddy_matches(m, '/notifications/all_read') for m in handled_paths())


def test_the_live_stream_is_proxied_to_fastapi():
    assert '/live/stream' in handled_paths()


def web_proxy_block():
    """The directives directly inside the `reverse_proxy web:5000 { ... }` block, comments ignored. Nested
    blocks (the `handle_response` that serves cached onion media) are skipped."""
    lines = [line.split('#', 1)[0].strip() for line in caddyfile_lines()]
    start = lines.index('reverse_proxy web:5000 {')
    top_level, depth = [], 1
    for line in lines[start + 1:]:
        depth += line.endswith('{') - (line == '}')
        if depth == 0:
            return top_level
        if depth == 1 and line != '}':
            top_level.append(line)


def caddy_seconds(value):
    match = re.fullmatch(r'(\d+)(ms|s)', value)
    assert match, f'unsupported Caddy duration {value}'
    return int(match.group(1)) / (1000 if match.group(2) == 'ms' else 1)


def test_requests_wait_for_the_app_while_it_restarts():
    """While gunicorn restarts (migrations, preload), dials to web:5000 are refused and Caddy answered
    every inbox delivery with 502; a sender that does not retry lost the activity. Caddy retries a
    refused dial for any method, POST included, because nothing was sent upstream yet."""
    options = dict(line.split(None, 1) for line in web_proxy_block() if line)

    # A restart took about 10 s (502s from 14:33:04, gunicorn listening at 14:33:12).
    assert caddy_seconds(options['lb_try_duration']) >= 30
    assert caddy_seconds(options['lb_try_interval']) <= 1


def proxy_blocks(upstream):
    """The top-level directives of every `reverse_proxy <upstream> { ... }` block, comments ignored."""
    lines = [line.split('#', 1)[0].strip() for line in caddyfile_lines()]
    blocks = []
    for start, line in enumerate(lines):
        if line != f'reverse_proxy {upstream} {{':
            continue
        top_level, depth = [], 1
        for inner in lines[start + 1:]:
            depth += inner.endswith('{') - (inner == '}')
            if depth == 0:
                break
            if depth == 1 and inner:
                top_level.append(inner)
        blocks.append(top_level)
    return blocks


def test_event_streams_wait_for_their_service_while_it_restarts():
    """A deploy restarts the notifications service (and streaming) with web. Their routes had no retries, so a
    browser reconnecting its event stream in those seconds got an instant 502, which the maintenance log counted as
    a page. A refused dial is now retried as for web; nothing reached the service yet, so retrying is safe."""
    web = dict(line.split(None, 1) for line in web_proxy_block() if line)
    blocks = proxy_blocks('piefednotifs:8000') + proxy_blocks('streaming:4000')
    assert len(blocks) == 3, 'expected /notifications/stream, /live/stream and /api/v1/streaming'
    for block in blocks:
        options = dict(line.split(None, 1) for line in block)
        assert options['lb_try_duration'] == web['lb_try_duration']
        assert options['lb_try_interval'] == web['lb_try_interval']
        assert options['flush_interval'] == '-1'          # still unbuffered
        assert 'lb_retry_match' not in options             # only refused dials (and Caddy's default GET retry)


def web_proxy_subblocks(name):
    """The directives of each `<name> {` block directly inside the web proxy block, in order, comments ignored."""
    lines = [line.split('#', 1)[0].strip() for line in caddyfile_lines()]
    start = lines.index('reverse_proxy web:5000 {')
    blocks, depth, current = [], 1, None
    for line in lines[start + 1:]:
        if depth == 1 and line == name + ' {':
            current = []
        elif current is not None and line == '}' and depth == 2:
            blocks.append(current)
            current = None
        elif current is not None and line:
            current.append(line)
        depth += line.endswith('{') - (line == '}')
        if depth == 0:
            return blocks


def caddy_path_matches(pattern, path):
    """Caddy's `path` matcher for the forms the Caddyfile uses: exact, or a suffix after a leading `*`."""
    return path.endswith(pattern[1:]) if pattern.startswith('*') else path == pattern


def retried_post_paths():
    (post,) = [block for block in web_proxy_subblocks('lb_retry_match') if 'method POST' in block]
    (paths,) = [line for line in post if line.startswith('path ')]
    return paths.split()[1:]


def test_only_requests_safe_to_send_again_are_retried():
    """gunicorn resets the requests it has accepted but not begun when it stops, so each restart cost a few POSTs a
    502 (about 85 a day, 2026-12-21). Caddy resends a request whose round trip failed only when that does no harm:
    GET and HEAD, and an inbox POST, which the inbox ignores the second time. Its body is buffered so it can be sent
    again."""
    assert web_proxy_subblocks('lb_retry_match') == [['method GET HEAD'],
                                                      ['method POST', 'path /inbox /site_inbox */inbox']]
    options = dict(line.split(None, 1) for line in web_proxy_block() if line)
    assert options['request_buffers'] == '1MiB'


def test_every_inbox_is_retried_and_no_other_post(app):
    """The retried paths cover every inbox the app serves, and no other POST route: a form or an API call sent twice
    could act twice."""
    patterns = retried_post_paths()
    posts = [rule for rule in app.url_map.iter_rules() if 'POST' in (rule.methods or ())]
    sample = {rule.rule: re.sub(r'<[^>]+>', 'someone', rule.rule) for rule in posts}
    retried = {rule.rule for rule in posts if any(caddy_path_matches(p, sample[rule.rule]) for p in patterns)}
    inboxes = {rule.rule for rule in posts if rule.endpoint.startswith('activitypub.')
               and (rule.rule.endswith('/inbox') or rule.rule == '/site_inbox')}
    assert '/u/<actor>/inbox' in inboxes and '/site_inbox' in inboxes
    assert retried == inboxes


def test_idle_connections_close_before_gunicorn_closes_them():
    """Caddy drops an idle connection before gunicorn's keepalive does, so it never sends a request on a connection
    the app is closing."""
    (transport,) = web_proxy_subblocks('transport http')
    caddy = caddy_seconds(dict(line.split(None, 1) for line in transport)['keepalive'])
    conf = (CADDYFILE.parent / 'gunicorn.conf.py').read_text()
    gunicorn = int(re.search(r'^keepalive = (\d+)$', conf, re.MULTILINE).group(1))
    assert 0 < caddy < gunicorn


def accel_block():
    """The directives of the `handle_response @accel { ... }` block that serves cached onion media, comments ignored."""
    lines = [line.split('#', 1)[0].strip() for line in caddyfile_lines()]
    start = lines.index('handle_response @accel {')
    return lines[start + 1:lines.index('}', start)]


def accel_headers():
    """{name: value} for each `header` directive in the accel block, any matcher token dropped."""
    headers = {}
    for line in accel_block():
        if line.startswith('header '):
            words = line.split(None, 1)[1]
            if words.startswith('@'):
                words = words.split(None, 1)[1]
            name, value = words.split(None, 1)
            headers[name] = value
    return headers


def test_cached_onion_media_stays_in_the_browser_cache():
    """A signed URL names fixed content, so a visitor's browser keeps the file for a week without asking again.
    `handle_response` copies no upstream header, so Caddy must set it."""
    assert accel_headers()['Cache-Control'] == '"public, max-age=604800, immutable"'


def test_cached_onion_media_is_served_as_inert_media():
    """The cached file is remote content on the onion origin: the browser must not sniff it into HTML or run it as a
    document. `handle_response` copies none of the route's headers, so the accel block must set each one itself."""
    assert accel_headers() == {'X-Content-Type-Options': 'nosniff',
                               'Content-Security-Policy': '"default-src \'none\'; sandbox"',
                               'Cache-Control': '"public, max-age=604800, immutable"'}
    assert accel_block()[-1] == 'file_server'           # every header is set before the file goes out


def test_a_cached_file_evicted_before_caddy_serves_it_is_not_kept_by_the_browser():
    """Eviction can delete the file between the route's hit and file_server. That 404 must not carry the week-long
    immutable Cache-Control, or the browser keeps a broken image for a week. `header` runs before `rewrite`, so the
    `file` matcher names the accel path itself rather than {path}."""
    block = accel_block()
    assert '@present file {rp.header.X-Accel-Redirect}' in block
    assert 'header @present Cache-Control "public, max-age=604800, immutable"' in block


def site_block_directives(address, lines):
    """The directives directly inside `<address> {`, comments ignored."""
    start = lines.index(f'{address} {{')
    body = []
    for line in lines[start + 1:]:
        if line == '}':
            return body
        body.append(line)


def test_the_federating_domain_template_routes_like_the_main_block_once_uncommented():
    raw = caddyfile_lines()
    live = [line.split('#', 1)[0].strip() for line in raw]
    main = site_block_directives(ENV['PIEFED_DOMAIN'], live)

    template = []
    in_template = False
    for line in raw:
        if line.startswith('# shop.example {'):
            in_template = True
        if in_template:
            template.append(line[2:].split('#', 1)[0].strip())
            if line == '# }':
                break
    assert template, 'expected a commented shop.example block'
    uncommented = site_block_directives('shop.example', template)

    assert 'import piefed_routes' in uncommented and 'import piefed_routes' in main
    assert not any(d.startswith('header Onion-Location') for d in uncommented)
    assert any(d.startswith('header Onion-Location') for d in main)
    assert 'request_header -X-PieFed-Via' in uncommented
    assert [d for d in main if not d.startswith('header Onion-Location') and d] == [d for d in uncommented if d]


def test_the_onion_address_comes_from_the_environment():
    live = [line.split('#', 1)[0].strip() for line in caddyfile_lines()]
    onion = ENV['PIEFED_ONION']
    assert f'header Onion-Location http://{onion}{{uri}}' in site_block_directives(ENV['PIEFED_DOMAIN'], live)
    assert f'http://{onion}:8081 {{' in live
    assert 'request_header X-PieFed-Via onion' in site_block_directives(f'http://{onion}:8081', live)


def test_every_site_imports_a_deployments_maintenance_page_if_it_has_one():
    """piefed_routes imports /etc/caddy/maintenance/*.caddy first, so a deployment's maintenance snippet routes ahead
    of the app in every site that imports the routes. A glob: with no file there Caddy only logs that it matched
    nothing (a plain path would be an error), so a deployment without a page runs as before."""
    lines = [line.split('#', 1)[0].strip() for line in caddyfile_lines()]
    start = lines.index('(piefed_routes) {')
    body = [line for line in lines[start + 1:] if line]
    assert body[0] == 'import /etc/caddy/maintenance/*.caddy'
    assert sum(line.startswith('import /etc/caddy/maintenance/') for line in lines) == 1


def test_the_onion_media_cache_is_where_the_environment_says_or_the_default():
    """Caddy reads MEDIA_PROXY_ROOT for the cache dir, and without it /srv/media_proxy, where the cache was always
    mounted: a deployment that sets nothing serves from the same place as before."""
    assert 'root * {$MEDIA_PROXY_ROOT:/srv/media_proxy}' in accel_block()
