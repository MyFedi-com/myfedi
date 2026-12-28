"""The `redirect_policy` setting: which hosts `app.utils.is_safe_redirect_target` accepts.

  same_origin        this server only; the default
  trusted_servers    also instances that an admin marked `trusted`
  federated_servers  also every instance we federate with
  all_referrers      any host at all; the admin page calls it dangerous

Only all_referrers accepts an instance that is banned or gone for good, even one marked `trusted`.

The policy decides only which hosts are accepted. How a URL is parsed, and which host it really names, must not depend
on it: TestParsingDefencesHoldInEveryMode and TestTheRealHostIsWhatIsMatched check that in every mode.
"""

import pytest
from cachelib import SimpleCache
from flask import session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import event

from app import cache, db
from app.admin.forms import SiteMiscForm
from app.models import BannedInstances, Instance, Language, Settings, User
from app.utils import (
    REDIRECT_POLICY_ALL_REFERRERS,
    REDIRECT_POLICY_FEDERATED_SERVERS,
    REDIRECT_POLICY_SAME_ORIGIN,
    REDIRECT_POLICY_SETTING,
    REDIRECT_POLICY_TRUSTED_SERVERS,
    back,
    get_setting,
    instance_redirect_allowed,
    is_safe_redirect_target,
    set_setting,
)
from tests.factories import make_instance

pytestmark = pytest.mark.usefixtures('site')

# SERVER_NAME under test is 'test.piefed.local' (.env.test).

ALL_FOUR_MODES = [
    REDIRECT_POLICY_SAME_ORIGIN,
    REDIRECT_POLICY_TRUSTED_SERVERS,
    REDIRECT_POLICY_FEDERATED_SERVERS,
    REDIRECT_POLICY_ALL_REFERRERS,
]


@pytest.fixture
def policy(db_session):
    """Store a redirect policy for one test, then put the old value back: a leaked one would change where later tests'
    redirects go.
    """
    original = get_setting(REDIRECT_POLICY_SETTING, None)

    def set_policy(value):
        set_setting(REDIRECT_POLICY_SETTING, value)

    try:
        yield set_policy
    finally:
        set_setting(REDIRECT_POLICY_SETTING, original)   # the default domain's; None is no policy, as no key was


@pytest.fixture
def peers(db_session):
    """One instance of each kind that the policy tells apart. `unknown.example` is left out on purpose: only
    `all_referrers` may accept it.
    """
    trusted = make_instance('trusted.example')
    trusted.trusted = True
    make_instance('federated.example')
    make_instance('banned.example')
    db.session.add(BannedInstances(domain='banned.example'))
    gone = make_instance('gone.example')
    gone.gone_forever = True
    banned_and_trusted = make_instance('banned-but-trusted.example')
    banned_and_trusted.trusted = True
    db.session.add(BannedInstances(domain='banned-but-trusted.example'))
    gone_and_trusted = make_instance('gone-but-trusted.example')
    gone_and_trusted.trusted = True
    gone_and_trusted.gone_forever = True
    db.session.commit()


class TestTheDefaultIsSameOrigin:
    """An install with no stored policy accepts only its own host."""

    def test_with_no_setting_stored_a_known_instance_is_still_rejected(self, app, peers):
        assert db.session.query(Settings).filter_by(name=REDIRECT_POLICY_SETTING).first() is None
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://federated.example/x') is False

    def test_with_no_setting_stored_a_trusted_instance_is_still_rejected(self, app, peers):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://trusted.example/x') is False

    def test_with_no_setting_stored_our_own_host_is_still_accepted(self, app, peers):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local/x') is True

    def test_with_no_setting_stored_a_relative_url_is_still_accepted(self, app, peers):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('/foo') is True

    def test_an_unrecognised_stored_value_falls_back_to_same_origin(self, app, peers, policy):
        """A typo or a value from another version must not widen anything."""
        policy('let-anyone-in-please')
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://federated.example/x') is False
            assert is_safe_redirect_target('https://test.piefed.local/x') is True


class TestSameOriginMode:
    """`same_origin`, stored explicitly."""
    def test_our_own_host_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_SAME_ORIGIN)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local/x') is True

    def test_a_trusted_instance_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_SAME_ORIGIN)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://trusted.example/x') is False


class TestTrustedServersMode:
    """`trusted_servers`: marked instances, unless they are banned or gone."""
    def test_a_trusted_instance_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://trusted.example/x') is True

    def test_a_known_but_untrusted_instance_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://federated.example/x') is False

    def test_an_unknown_host_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://unknown.example/x') is False

    def test_our_own_host_still_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local/x') is True
            assert is_safe_redirect_target('/foo') is True

    def test_a_trusted_instance_that_is_also_banned_does_not_pass(self, app, peers, policy):
        """When the two contradict each other, the ban wins, as the safer one."""
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://banned-but-trusted.example/x') is False

    def test_a_trusted_instance_that_is_gone_forever_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://gone-but-trusted.example/x') is False

    def test_the_host_is_matched_case_insensitively(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://TRUSTED.Example/x') is True


class TestFederatedServersMode:
    """`federated_servers`: every instance we know, unless it is banned or gone."""
    def test_a_known_instance_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://federated.example/x') is True

    def test_a_trusted_instance_also_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://trusted.example/x') is True

    def test_an_unknown_host_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://unknown.example/x') is False

    def test_a_banned_instance_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://banned.example/x') is False

    def test_a_gone_forever_instance_does_not_pass(self, app, peers, policy):
        """The domain of a server that is gone may lapse and be registered by anyone, so the row no longer says who
        answers there.
        """
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://gone.example/x') is False

    def test_a_dormant_instance_still_passes(self, app, peers, policy):
        """Dormant is a passing failure to deliver, and says nothing about who owns the domain."""
        dormant = make_instance('dormant.example')
        dormant.dormant = True
        db.session.commit()
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://dormant.example/x') is True

    def test_our_own_host_still_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local/x') is True
            assert is_safe_redirect_target('/foo') is True


class TestAllReferrersMode:
    """`all_referrers`: any host, but still a host."""
    def test_a_host_we_have_never_heard_of_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_ALL_REFERRERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://unknown.example/x') is True

    def test_a_banned_instance_passes_too(self, app, peers, policy):
        """This is the danger of the mode."""
        policy(REDIRECT_POLICY_ALL_REFERRERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://banned.example/x') is True

    def test_our_own_host_still_passes(self, app, peers, policy):
        policy(REDIRECT_POLICY_ALL_REFERRERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local/x') is True
            assert is_safe_redirect_target('/foo') is True

    def test_something_that_is_not_a_host_at_all_still_does_not_pass(self, app, peers, policy):
        policy(REDIRECT_POLICY_ALL_REFERRERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://') is False


class TestParsingDefencesHoldInEveryMode:
    """URLs that are refused for a reason other than their host, so no policy may let them through."""

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('url', [
        'javascript:alert(1)',
        'JavaScript:alert(1)',
        'javascript:alert(document.domain)',
        'javascript://trusted.example/%0aalert(1)',
    ])
    def test_javascript_is_never_a_redirect_target(self, app, peers, policy, mode, url):
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('url', [
        'data:text/html,<script>alert(1)</script>',
        'file:///etc/passwd',
        'ftp://trusted.example/x',
        'vbscript:msgbox(1)',
    ])
    def test_no_other_scheme_becomes_a_redirect_target_either(self, app, peers, policy, mode, url):
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('url', [
        '/foo\x00bar',
        'https://trusted.example/\x00',
        'https://trusted.example/a\x1fb',
        'https://trusted.example/\x7f',
        'https://trusted\x00.example/x',
        'https://trusted\x1f.example/x',
    ])
    def test_a_control_character_url_is_rejected(self, app, peers, policy, mode, url):
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('char', ['\x1c', '\x1d', '\x1e', '\x1f'])
    def test_a_trailing_separator_character_is_stripped_rather_than_rejected(self, app, peers,
                                                                            policy, mode, char):
        """Python's `str.strip()` counts the ASCII separators 0x1c to 0x1f as whitespace, so one at either end is gone
        before the check for control characters. That is safe, because it can't change the host: the URL is then judged
        on the host it always named. One inside the URL is refused, as tested above.
        """
        policy(mode)
        with app.test_request_context('/'):
            expected = mode != REDIRECT_POLICY_SAME_ORIGIN
            assert is_safe_redirect_target(f'https://trusted.example/x{char}') is expected

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('url', [
        'http://[::1',
        'https://trusted.example:notaport/x',
        'https://trusted.example:99999/x',
    ])
    def test_an_unparseable_url_is_rejected_and_does_not_raise(self, app, peers, policy, mode, url):
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('url', [
        '//trusted.example/x',
        '///trusted.example/x',
        '/\\trusted.example',
        '\\\\trusted.example',
    ])
    def test_an_authority_with_no_scheme_is_rejected(self, app, peers, policy, mode, url):
        """These spellings are parsing tricks rather than a host that an admin chose to allow."""
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('mode', ALL_FOUR_MODES)
    @pytest.mark.parametrize('url', ['', '   ', None, 42])
    def test_nothing_and_non_strings_are_rejected(self, app, peers, policy, mode, url):
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False


class TestTheRealHostIsWhatIsMatched:
    """`https://a.example@b.example/` is a URL for b.example: a browser takes everything before the `@` as user
    information. The check has to agree in every mode.
    """

    def test_a_trusted_host_in_the_userinfo_does_not_make_the_url_trusted(self, app, peers, policy):
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://trusted.example@unknown.example/x') is False

    def test_but_a_trusted_host_in_the_authority_does(self, app, peers, policy):
        """The mirror image of the test above."""
        policy(REDIRECT_POLICY_TRUSTED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://unknown.example@trusted.example/x') is True

    def test_a_known_host_in_the_userinfo_does_not_make_the_url_federated(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://federated.example@unknown.example/x') is False

    def test_our_own_host_in_the_userinfo_does_not_make_the_url_same_origin(self, app, peers, policy):
        policy(REDIRECT_POLICY_SAME_ORIGIN)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local@evil.example/x') is False

    def test_under_all_referrers_it_passes_for_the_host_rule_not_the_smuggling(self, app, peers, policy):
        """It passes because this mode accepts evil.example, which the plain URL of that host shows, and not because our
        own name is in front of the `@`.
        """
        policy(REDIRECT_POLICY_ALL_REFERRERS)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local@evil.example/x') is True
            assert is_safe_redirect_target('https://evil.example/x') is True


class TestBackHonoursThePolicyEndToEnd:
    """The setting reaches a real `Location` header through `back()`, not only the check."""

    def test_a_federated_referer_is_followed_under_federated_mode(self, app, peers, policy):
        policy(REDIRECT_POLICY_FEDERATED_SERVERS)
        with app.test_request_context('/somewhere', headers={'Referer': 'https://federated.example/x'}):
            assert back('/fallback').headers['Location'] == 'https://federated.example/x'

    def test_the_same_referer_is_not_followed_under_the_default(self, app, peers):
        with app.test_request_context('/somewhere', headers={'Referer': 'https://federated.example/x'}):
            assert back('/fallback').headers['Location'] == '/fallback'

    def test_a_javascript_referer_is_never_followed(self, app, peers, policy):
        policy(REDIRECT_POLICY_ALL_REFERRERS)
        with app.test_request_context('/somewhere', headers={'Referer': 'javascript:alert(1)'}):
            assert back('/fallback').headers['Location'] == '/fallback'


@pytest.fixture
def csrf_enabled(app):
    """admin/misc.html renders `form.csrf_token()`, a field that exists only when WTF_CSRF_ENABLED is on, and the test
    config turns it off.
    """
    original = app.config['WTF_CSRF_ENABLED']
    app.config['WTF_CSRF_ENABLED'] = True
    try:
        yield
    finally:
        app.config['WTF_CSRF_ENABLED'] = original


class TestAdminFormRoundTrip:
    """The setting on the /admin/misc form."""

    def test_saving_the_policy_persists_it_and_it_loads_back(self, app, policy, csrf_enabled):
        instance = make_instance('test.piefed.local', software='piefed')
        admin = User(user_name='admin', email='admin@test.piefed.local', instance_id=instance.id,
                     ap_profile_id='https://test.piefed.local/u/admin', verified=True, banned=False)
        db.session.add(admin)
        db.session.add(Language(id=2, code='en', name='English'))
        db.session.commit()
        # user id 1 holds every permission
        assert admin.id == 1

        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(admin.id)
            sess['_fresh'] = True

        # login_required calls validate_csrf itself on every POST, so this needs a real token.
        with app.test_request_context():
            token = generate_csrf()
            raw = session['csrf_token']
        with client.session_transaction() as sess:
            sess['csrf_token'] = raw

        # No 'submit' key: CloseInstanceForm names its submit field so too, and the route would try that form first.
        post = client.post('/admin/misc', data={
            'csrf_token': token,
            'redirect_policy': REDIRECT_POLICY_TRUSTED_SERVERS,
            'captcha_kind': 'image',
            'allow_video_file_uploads': 'no',
            'allow_audio_file_uploads': 'no',
            'default_filter': 'popular',
            'default_theme': 'piefed',
            'registration_mode': 'Open',
            'language_id': '2',
            'read_posts_cutoff': '180',
            'max_album_images': '4',
            'nsfw_country_restriction': '',
            'auto_decline_countries': '',
            'application_question': '',
            'auto_decline_referrers': '',
            'ban_check_servers': '',
            'registration_approved_email': '',
            'additional_css': '',
            'additional_js': '',
        }, follow_redirects=False)
        assert post.status_code == 200

        assert get_setting(REDIRECT_POLICY_SETTING) == REDIRECT_POLICY_TRUSTED_SERVERS

        page = client.get('/admin/misc')
        assert page.status_code == 200
        body = page.get_data(as_text=True)
        assert f'<option selected value="{REDIRECT_POLICY_TRUSTED_SERVERS}">' in body

    def test_the_dangerous_option_says_so_in_the_rendered_field(self, app, db_session):
        """The admin who chooses it has to see the risk."""
        with app.test_request_context('/'):
            markup = str(SiteMiscForm().redirect_policy)
        assert f'value="{REDIRECT_POLICY_ALL_REFERRERS}"' in markup
        assert 'DANGEROUS' in markup


class TestTheHelperIsMemoized:
    """The look-up of a host in the instances table."""
    def test_the_instance_lookup_goes_through_the_cache(self, app, peers, policy, monkeypatch):
        """With a real cache, a host asked about again costs no query. The two policies keep separate answers."""
        monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
        queries = []

        def count(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        event.listen(db.engine, 'before_cursor_execute', count)
        try:
            with app.test_request_context('/'):
                for _again in range(2):
                    assert instance_redirect_allowed('trusted.example', True) is True
                    assert instance_redirect_allowed('federated.example', True) is False
                    assert instance_redirect_allowed('federated.example', False) is True
                    assert instance_redirect_allowed('unknown.example', False) is False
        finally:
            event.remove(db.engine, 'before_cursor_execute', count)
        assert len([statement for statement in queries if 'FROM instance' in statement]) == 4


class TestNoInstanceRowsAtAll:
    """A new install knows no other server, and a wider policy must not then accept everything."""

    @pytest.mark.parametrize('mode', [REDIRECT_POLICY_TRUSTED_SERVERS,
                                      REDIRECT_POLICY_FEDERATED_SERVERS])
    def test_nothing_off_site_passes(self, app, db_session, policy, mode):
        assert db.session.query(Instance).count() == 0
        policy(mode)
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://anywhere.example/x') is False
            assert is_safe_redirect_target('/foo') is True
