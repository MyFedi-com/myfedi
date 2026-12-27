r"""A redirect target that a user can influence (`?next=`, `?redirect=`, `?return_to=`, a posted `referrer` field) goes
through `is_safe_redirect_target`, except at the sites in DOCUMENTED_EXEMPTIONS. `app.utils.safe_redirect_target` is the
one-line form, which answers a default for a target that is refused.

A few routes are tested end to end. The rest are covered by a scan of the source at the end of the file, which fails for
a site that reads such a value with no check close by. That is weaker than a test of each route.

tests/test_safe_redirect_target.py tests the check itself, and tests/test_redirect_back.py tests `back()`.
"""

import re
from pathlib import Path
from typing import NamedTuple

import pytest
from flask import session
from flask_login import login_user
from flask_wtf.csrf import generate_csrf

from app import db
from app.auth.util import determine_next_page, redirect_next_page
from app.models import CommunityFlair, Instance, InstanceBlock
from app.utils import safe_redirect_target
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


# Each one is off-origin to a browser, or not navigable.
OFF_ORIGIN = [
    '//evil.example/x',
    '///evil.example/x',
    '/\\evil.example/x',
    '\\\\evil.example/x',
    'https://evil.example/x',
    'https://evil.example/?x=test.piefed.local',
    'javascript:alert(1)',
]

# urlsplit reports no netloc for these, so a guard that looks at `urlsplit(x).netloc` accepts them. A browser reads the
# second slash or backslash as the start of a host, and leaves the site.
OLD_GUARD_BYPASSES = ['///evil.example/x', '/\\evil.example/x', '\\\\evil.example/x']

# url_for('main.index') under the test app.
INDEX = '/home'

ON_ORIGIN = [
    '/somewhere',
    '/somewhere?x=1#f',
    'https://test.piefed.local/somewhere',
]


def local_user(name):
    """A local user, with the Instance row (id 1) that make_user expects and the `site` fixture does not create."""
    if not db.session.get(Instance, 1):
        make_instance('test.piefed.local', software='piefed')
    return make_user(None, name, local=True)


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    """Put a CSRF token in the client's session and return it. app.utils.login_required calls flask_wtf's validate_csrf
    itself on every POST, whatever WTF_CSRF_ENABLED says.
    """
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def from_a_fresh_ip(n):
    """A different client address for each request, as each stands for a client of its own."""
    return {'REMOTE_ADDR': f'198.51.100.{n % 254 + 1}'}


def location(response):
    return response.headers.get('Location', '')


def assert_not_off_site(response):
    assert 'evil.example' not in location(response), location(response)
    assert not location(response).startswith('javascript:'), location(response)


class TestSafeRedirectTargetPicksTheFallback:
    """The shared helper, which most sites call."""

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_an_off_origin_candidate_is_replaced_by_the_default(self, app, candidate):
        with app.test_request_context('/'):
            assert safe_redirect_target(candidate, '/fallback') == '/fallback'

    @pytest.mark.parametrize('candidate', OLD_GUARD_BYPASSES)
    def test_the_spellings_the_old_guard_accepted_are_replaced(self, app, candidate):
        with app.test_request_context('/'):
            assert safe_redirect_target(candidate, '/fallback') == '/fallback'

    @pytest.mark.parametrize('candidate', ON_ORIGIN)
    def test_an_on_origin_candidate_is_used(self, app, candidate):
        with app.test_request_context('/'):
            assert safe_redirect_target(candidate, '/fallback') == candidate

    @pytest.mark.parametrize('candidate', [None, '', '   '])
    def test_a_missing_candidate_is_replaced_by_the_default(self, app, candidate):
        with app.test_request_context('/'):
            assert safe_redirect_target(candidate, '/fallback') == '/fallback'

    def test_a_non_string_candidate_is_replaced_by_the_default(self, app):
        with app.test_request_context('/'):
            assert safe_redirect_target(['/x'], '/fallback') == '/fallback'


class TestAuthNextPageIsChecked:
    """`redirect_next_page` and `determine_next_page` of app/auth/util.py. An open redirect in the login flow leads to a
    phishing page from a URL that starts with this server's name.
    """

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_redirect_next_page_refuses_an_off_origin_next(self, app, candidate):
        with app.test_request_context('/auth/login', query_string={'next': candidate}):
            response = redirect_next_page()
        assert response.headers['Location'] == INDEX

    @pytest.mark.parametrize('candidate', ON_ORIGIN)
    def test_redirect_next_page_honours_an_on_origin_next(self, app, candidate):
        with app.test_request_context('/auth/login', query_string={'next': candidate}):
            response = redirect_next_page()
        assert response.headers['Location'] == candidate

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_determine_next_page_refuses_an_off_origin_next(self, app, db_session, candidate):
        user = local_user('nextuser')
        user.finished_onboarding = True
        db.session.commit()
        with app.test_request_context('/auth/login', query_string={'next': candidate}):
            login_user(user)
            assert determine_next_page() == INDEX

    @pytest.mark.parametrize('candidate', ON_ORIGIN)
    def test_determine_next_page_honours_an_on_origin_next(self, app, db_session, candidate):
        user = local_user('nextuser')
        user.finished_onboarding = True
        db.session.commit()
        with app.test_request_context('/auth/login', query_string={'next': candidate}):
            login_user(user)
            assert determine_next_page() == candidate


class TestLoginRouteEndToEnd:
    """The same check through a real request to /auth/login."""

    @pytest.mark.parametrize('n,candidate', list(enumerate(OFF_ORIGIN)))
    def test_an_authenticated_user_is_not_sent_off_site(self, app, db_session, n, candidate):
        user = local_user('loginuser')
        client = app.test_client()
        login(client, user)
        response = client.get('/auth/login', query_string={'next': candidate},
                              environ_base=from_a_fresh_ip(n))
        assert response.status_code == 302
        assert_not_off_site(response)

    def test_an_authenticated_user_is_sent_to_an_on_origin_next(self, app, db_session):
        user = local_user('loginuser')
        client = app.test_client()
        login(client, user)
        response = client.get('/auth/login', query_string={'next': '/somewhere'},
                              environ_base=from_a_fresh_ip(200))
        assert response.headers['Location'] == '/somewhere'


class TestRedirectParameterRoutes:
    """`?redirect=` and `?return_to=`. The routes need a login, but a logged-in user can follow a crafted link too."""

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_user_community_unblock_refuses_an_off_origin_redirect(self, app, db_session, candidate):
        user = local_user('blockuser')
        community = make_community('somecommunity')
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post(f'/user/community/{community.id}/unblock',
                               query_string={'redirect': candidate},
                               data={'csrf_token': token})
        assert response.status_code == 302
        assert_not_off_site(response)

    def test_user_community_unblock_honours_an_on_origin_redirect(self, app, db_session):
        user = local_user('blockuser')
        community = make_community('somecommunity')
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post(f'/user/community/{community.id}/unblock',
                               query_string={'redirect': '/somewhere'},
                               data={'csrf_token': token})
        assert response.headers['Location'] == '/somewhere'

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_user_flair_unblock_refuses_an_off_origin_redirect(self, app, db_session, candidate):
        user = local_user('flairuser')
        community = make_community('flaircommunity')
        flair = CommunityFlair(community_id=community.id, flair='a-flair')
        db.session.add(flair)
        db.session.commit()
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post(f'/user/flair/{flair.id}/unblock',
                               query_string={'redirect': candidate},
                               data={'csrf_token': token})
        assert response.status_code == 302
        assert_not_off_site(response)

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_instance_unblock_refuses_an_off_origin_redirect(self, app, db_session, candidate):
        user = local_user('instuser')
        instance = make_instance('remote.example')
        db.session.add(InstanceBlock(user_id=user.id, instance_id=instance.id))
        db.session.commit()
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post(f'/instance/{instance.id}/unblock',
                               query_string={'redirect': candidate},
                               data={'csrf_token': token})
        assert response.status_code == 302
        assert_not_off_site(response)

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_user_follow_refuses_an_off_origin_return_to(self, app, db_session, candidate):
        """Absolute URLs get a 401 here (see TestReturnToAbsoluteUrlsAre401). The spellings with slashes and backslashes
        don't start with 'http', and the origin check stops them.
        """
        user = local_user('me')
        local_user('them')
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post('/u/them/follow', query_string={'return_to': candidate},
                               data={'csrf_token': token})
        assert_not_off_site(response)

    def test_user_follow_honours_an_on_origin_return_to(self, app, db_session):
        user = local_user('me')
        local_user('them')
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post('/u/them/follow', query_string={'return_to': '/somewhere'},
                               data={'csrf_token': token})
        assert response.headers['Location'] == '/somewhere'

    @pytest.mark.parametrize('candidate', OFF_ORIGIN)
    def test_user_unfollow_refuses_an_off_origin_return_to(self, app, db_session, candidate):
        user = local_user('me')
        local_user('them')
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        response = client.post('/u/them/unfollow', query_string={'return_to': candidate},
                               data={'csrf_token': token})
        assert_not_off_site(response)



class TestReturnToAbsoluteUrlsAre401:
    """The follow and unfollow routes refuse any absolute `?return_to=` with a 401, before the origin check. In the
    other order, an off-origin URL would silently become the fallback and never get its 401. So these tests check the
    status code: "does not go off-site" would hold either way.
    """

    ROUTES = ['/u/them/follow', '/u/them/unfollow']

    def _post(self, app, route, return_to):
        user = local_user('me')
        local_user('them')
        client = app.test_client()
        login(client, user)
        token = csrf(app, client)
        return client.post(route, query_string={'return_to': return_to},
                           data={'csrf_token': token})

    @pytest.mark.parametrize('route', ROUTES)
    def test_an_off_origin_absolute_is_401_not_a_silent_fallback(self, app, db_session, route):
        response = self._post(app, route, 'https://evil.example/x')
        assert response.status_code == 401, (
            f'{route} answered {response.status_code} -> '
            f'{response.headers.get("Location")!r}. An absolute ?return_to= must be '
            f'refused outright; a 302 here means the origin check ran BEFORE the '
            f'startswith("http") guard and swallowed it.')

    @pytest.mark.parametrize('route', ROUTES)
    def test_a_same_origin_absolute_is_also_401(self, app, db_session, route):
        """The rule is about absolute URLs, not about their origin."""
        response = self._post(app, route, 'https://test.piefed.local/x')
        assert response.status_code == 401

    @pytest.mark.parametrize('route', ROUTES)
    def test_a_relative_off_origin_spelling_falls_back_rather_than_401(self, app, db_session, route):
        """It does not start with 'http', so only the origin check sees it."""
        response = self._post(app, route, '///evil.example/x')
        assert response.status_code == 302
        assert response.headers['Location'] == '/u/them'


APP_ROOT = Path(__file__).resolve().parent.parent / 'app'

# Expressions that read such a target out of the request.
USER_SUPPLIED_TARGET = re.compile(
    r"""request\.args\.get\(\s*['"](?:next|redirect|return_to|referrer)['"]"""
    r"""|request\.form\.get\(\s*['"](?:next|redirect|return_to|referrer)['"]"""
    r"""|request\.args\[\s*['"](?:next|redirect|return_to|referrer)['"]\s*\]"""
    # The posted `referrer` field, but only where it is redirected to: `form.referrer.data = referrer(...)` fills the
    # field in for the next request.
    r"""|redirect\([^)]*form\.referrer\.data"""
)

# Matches is_safe_redirect_target too, which some sites call themselves.
GUARDED = re.compile(r'safe_redirect_target\(')

# How many lines below the read the guard may be. Kept small, because a guard far from its read is hard to miss when it
# goes. Three lines fit a read, an `if` that aborts, and then the guard.
GUARD_WINDOW = 3


class Exempt(NamedTuple):
    """One read that is not a redirect target. `line` is the whole stripped source line, not a part of it, so that a new
    line which contains it is still caught. `occurrences` is how often the line is in the file, so that a second copy is
    caught too.
    """
    line: str
    occurrences: int
    reason: str


# What the scan can't see: an exempt value that the code around it later starts to redirect to, so read the reasons
# again when you change those functions; a target under another parameter name, or read by a variable name; a value that
# is checked and then changed or ignored; anything outside app/**/*.py.
DOCUMENTED_EXEMPTIONS = {
    'app/main/routes.py': [
        Exempt(
            line="next = request.args.get('next')",
            occurrences=1,
            reason=("/anoobis does not call redirect(). It renders anoobis.html, "
                    "whose script sets location.href once the proof-of-work "
                    "finishes, and it applies its own furl-based host check "
                    "first. Left alone deliberately: routing it through "
                    "safe_redirect_target would turn a raise-on-hostile-host "
                    "into a silent fallback, which is a behaviour change on an "
                    "unauthenticated anti-bot route rather than a security fix. "
                    "Its separate defect -- furl('http://[') raises ValueError, "
                    "so ?next=http://[ is a 500 -- is reported in the final "
                    "review and left for its own change. RE-CHECK THIS REASON "
                    "if anoobis() ever gains a redirect(): the scan cannot."),
        ),
    ],
    'app/onion_guard.py': [
        Exempt(
            line="'wait_url': url_for('auth.onion_wait', form=target, next=request.args.get('next'))}",
            occurrences=1,
            reason=("not a redirect target here: the login page's `next` is carried as a query "
                    "parameter to the onion wait step (url_for builds a relative URL on this "
                    "storefront), which only hands it on to the login form again."),
        ),
        Exempt(
            line="return url_for(endpoint, wait_token=issue_wait_token(), next=request.args.get('next'))",
            occurrences=1,
            reason=("not a redirect target here: the wait step's meta refresh goes to the login or "
                    "register form (a relative url_for), with `next` as a query parameter; login's "
                    "redirect_next_page checks it with safe_redirect_target before redirecting."),
        ),
    ],
    'app/post/routes.py': [
        Exempt(
            line="referrer=request.form.get('referrer')))",
            occurrences=1,
            reason=("not a redirect target here: the value is handed to "
                    "url_for('post.post_block_image_purge_posts') as a query "
                    "parameter, and that route checks it before redirecting."),
        ),
        Exempt(
            line="referrer=request.args.get('referrer'))",
            occurrences=1,
            reason=("render_template keyword. It becomes a hidden field in "
                    "post_block_image_purge_posts.html, Jinja-escaped, and is "
                    "checked when it comes back and reaches redirect()."),
        ),
    ],
    'app/admin/routes.py': [
        Exempt(
            line="form=form, referrer=request.args.get('referrer'),",
            occurrences=1,
            reason=("render_template keyword, same template and same reasoning "
                    "as the app/post/routes.py entry above."),
        ),
    ],
    'app/user/routes.py': [
        Exempt(
            line="return_to = request.args.get('return_to')",
            occurrences=1,
            reason=("user_preview: passed only to render_template. The "
                    "follow/unfollow links it builds land on routes that run "
                    "the value through return_to_or_401 before redirecting."),
        ),
    ],
}


def _relative(path):
    return str(path.relative_to(APP_ROOT.parent))


def unguarded_reads(source, rel_path):
    """Every read of a redirect target in `source` that has no guard and is not exempt. It takes text rather than a path
    so that tests can pass a changed copy of a file.
    """
    exempt_lines = {entry.line for entry in DOCUMENTED_EXEMPTIONS.get(rel_path, [])}
    found = []
    lines = source.splitlines()
    for index, line in enumerate(lines):
        if not USER_SUPPLIED_TARGET.search(line):
            continue
        window = '\n'.join(lines[index:index + GUARD_WINDOW + 1])
        if GUARDED.search(window):
            continue
        if line.strip() in exempt_lines:
            continue
        found.append(f'{rel_path}:{index + 1}: {line.strip()}')
    return found


def exemption_drift(sources=None):
    """Exemptions whose line is not in the file exactly as often as declared. `sources` maps a relative path to text;
    without it, the files on disk are read.
    """
    drift = []
    for rel, entries in DOCUMENTED_EXEMPTIONS.items():
        if sources is not None and rel not in sources:
            continue
        text = sources[rel] if sources is not None else (APP_ROOT.parent / rel).read_text()
        stripped = [line.strip() for line in text.splitlines()]
        for entry in entries:
            actual = stripped.count(entry.line)
            if actual != entry.occurrences:
                drift.append(
                    f'{rel}: {entry.line!r} appears {actual}x, declared {entry.occurrences}x')
    return drift


def test_every_user_supplied_redirect_target_is_checked_or_documented():
    unguarded = []
    for path in sorted(APP_ROOT.rglob('*.py')):
        unguarded.extend(unguarded_reads(path.read_text(), _relative(path)))
    assert not unguarded, (
        'These read a user-supplied redirect target without '
        'safe_redirect_target(). Route each through it, or add it to '
        'DOCUMENTED_EXEMPTIONS in this file with the reason:\n  '
        + '\n  '.join(unguarded))


def test_a_new_unguarded_read_appended_to_an_exempt_file_is_caught():
    """An exemption must match a whole line. If a part were enough, this new route would pass, because its line contains
    the exempt one.
    """
    rel = 'app/user/routes.py'
    clean = (APP_ROOT.parent / rel).read_text()
    assert unguarded_reads(clean, rel) == []

    hostile = (
        "\n\n@bp.route('/u/<actor>/brand_new', methods=['POST'])\n"
        "def brand_new(actor):\n"
        "    return_to = request.args.get('return_to') or f'/u/{actor}'\n"
        "    return redirect(return_to)\n"
    )
    exempt = DOCUMENTED_EXEMPTIONS[rel][0].line
    assert exempt in hostile and f'    {exempt}\n' not in hostile, (
        'this test only discriminates if the hostile line strictly contains the '
        'exempt line')

    found = unguarded_reads(clean + hostile, rel)
    assert len(found) == 1, found
    assert "request.args.get('return_to'" in found[0]


def test_a_second_copy_of_an_exempt_line_is_caught():
    """The scan exempts a line by its text, so only the declared count can notice a copy."""
    rel = 'app/user/routes.py'
    clean = (APP_ROOT.parent / rel).read_text()
    duplicated = (clean + "\n\ndef another(actor):\n"
                          "    return_to = request.args.get('return_to')\n"
                          "    return redirect(return_to)\n")

    # The scan exempts by line text, so it does NOT catch this one...
    assert unguarded_reads(duplicated, rel) == []
    # ...the occurrence count does.
    drift = exemption_drift({rel: duplicated})
    assert len(drift) == 1, drift
    assert 'appears 2x, declared 1x' in drift[0]


def test_a_guard_further_than_the_window_is_caught():
    source = ("def f(actor):\n"
              "    candidate = request.args.get('return_to')\n"
              "    a = 1\n"
              "    b = 2\n"
              "    c = 3\n"
              "    d = 4\n"
              "    return safe_redirect_target(candidate, '/')\n")
    assert len(unguarded_reads(source, 'app/nowhere.py')) == 1

    within = ("def f(actor):\n"
              "    candidate = request.args.get('return_to')\n"
              "    if candidate.startswith('http'):\n"
              "        abort(401)\n"
              "    return safe_redirect_target(candidate, '/')\n")
    assert unguarded_reads(within, 'app/nowhere.py') == []


def test_the_exemption_list_does_not_rot():
    for rel, entries in DOCUMENTED_EXEMPTIONS.items():
        for entry in entries:
            assert entry.reason.strip(), f'{rel}: {entry.line!r} has an empty reason'
            assert entry.occurrences >= 1
    drift = exemption_drift()
    assert not drift, ('DOCUMENTED_EXEMPTIONS has drifted from the code:\n  '
                       + '\n  '.join(drift))


def test_the_bypassable_netloc_guard_is_gone():
    """It accepts the three spellings in OLD_GUARD_BYPASSES."""
    offenders = []
    for path in sorted(APP_ROOT.rglob('*.py')):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if re.search(r'urlsplit\([^)]*\)\.netloc\s*[!=]=', line):
                offenders.append(f'{_relative(path)}:{number}: {line.strip()}')
    assert not offenders, (
        'urlsplit(...).netloc as a redirect guard accepts ///evil.example, '
        '/\\evil.example and \\\\evil.example. Use safe_redirect_target:\n  '
        + '\n  '.join(offenders))
