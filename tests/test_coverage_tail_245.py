"""Small checks in `app/utils.py` made before talking to a peer or showing a page: whether a peer is reachable
(`instance_online`, `instance_gone_forever`), the IP ban list, the ban cookie, the type a stored file is served as, and
a viewer's keyword filters for replies.
"""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import Filter, Instance, IpBan, Site, utcnow
from app.utils import (banned_ip_addresses, guess_mime_type, instance_gone_forever,
                       instance_online, user_cookie_banned, user_filters_replies)
from tests.factories import make_instance, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, site=g.site, baseline=api_baseline)


class TestWhetherAPeerIsReachable:
    """Both take a domain, not an Instance. For a domain with no Instance row they lean the same way: not online, and
    gone.
    """

    @pytest.fixture
    def seeded(self, env):
        live = make_instance('live.example')
        live.dormant = False
        live.gone_forever = False
        dead = make_instance('dead.example')
        dead.dormant = True
        dead.gone_forever = True
        db.session.commit()
        env.live = live
        env.dead = dead
        return env

    def test_a_live_peer_is_online(self, seeded):
        assert instance_online('live.example') is True

    def test_a_dormant_peer_is_not(self, seeded):
        assert instance_online('dead.example') is False

    def test_a_domain_this_instance_has_never_seen_is_not_online(self, seeded):
        """A peer with no Instance row has never been delivered to."""
        assert instance_online('stranger.example') is False

    def test_an_empty_domain_is_not_online(self, seeded):
        assert instance_online('') is False
        assert instance_online(None) is False

    def test_a_peer_marked_gone_is_gone(self, seeded):
        assert instance_gone_forever('dead.example') is True

    def test_a_live_peer_is_not_gone(self, seeded):
        assert instance_gone_forever('live.example') is False

    def test_an_unknown_domain_is_treated_as_gone(self, seeded):
        """Treating a domain with no row as gone stops this instance retrying it forever."""
        assert instance_gone_forever('stranger.example') is True

    def test_an_empty_domain_is_not_gone(self, seeded):
        """An empty string is no peer at all, so it does not get the answer for an unknown domain."""
        assert instance_gone_forever('') is False
        assert instance_gone_forever(None) is False

    def test_a_url_is_reduced_to_its_inbox_domain(self, seeded):
        """Callers pass whatever they hold, including a full inbox URL."""
        assert instance_online('  live.example  ') is True
        assert instance_online('https://live.example/inbox') is True


class TestTheIpBanList:
    """`banned_ip_addresses`."""

    def test_every_banned_address_is_listed(self, env):
        db.session.add_all([IpBan(ip_address='198.51.100.4', notes='a scraper'),
                            IpBan(ip_address='203.0.113.7', notes='another')])
        db.session.commit()

        listed = banned_ip_addresses()

        assert '198.51.100.4' in listed
        assert '203.0.113.7' in listed

    def test_an_empty_ban_list_is_an_empty_list(self, env):
        """It must not be None: callers write `ip in banned_ip_addresses()`."""
        assert banned_ip_addresses() == []


class TestTheBannedBrowserCookie:
    """The ban cookie is named `sesion`, misspelt on purpose so it does not collide with the session cookie. Its
    presence is the ban; the value is never read.
    """

    def test_a_browser_carrying_the_cookie_is_banned(self, env):
        with env.app.test_request_context('/', headers={'Cookie': 'sesion=anything'}):
            assert user_cookie_banned() is True

    def test_a_browser_without_it_is_not(self, env):
        with env.app.test_request_context('/'):
            assert user_cookie_banned() is False

    def test_the_value_is_not_read(self, env):
        with env.app.test_request_context('/', headers={'Cookie': 'sesion='}):
            assert user_cookie_banned() is True

    def test_the_session_cookie_is_not_it(self, env):
        """Every signed-in browser carries a correctly spelt `session` cookie."""
        with env.app.test_request_context('/', headers={'Cookie': 'session=abc'}):
            assert user_cookie_banned() is False


class TestGuessingAStoredFilesType:
    """The answer becomes a `Content-Type`, so an upload guessed as `text/html` would be a stored XSS."""

    @pytest.mark.parametrize('path,expected', [
        ('photo.png', 'image/png'),
        ('photo.jpg', 'image/jpeg'),
        ('clip.mp4', 'video/mp4'),
    ])
    def test_a_known_extension_gets_its_real_type(self, env, path, expected):
        assert guess_mime_type(path) == expected

    def test_an_unknown_extension_is_assumed_to_be_an_image(self, env):
        """The guess stays under `image/`, which a browser will not execute."""
        assert guess_mime_type('photo.notatype') == 'image/notatype'

    def test_a_file_with_no_extension_is_a_byte_stream(self, env):
        """A browser downloads `application/octet-stream` instead of rendering it."""
        assert guess_mime_type('justaname') == 'application/octet-stream'

    def test_a_path_with_a_trailing_dot_is_a_byte_stream_too(self, env):
        """The extension is empty here, and `image/` alone is not a media type."""
        assert guess_mime_type('justaname.') == 'application/octet-stream'

    def test_an_unparseable_url_falls_back_to_its_extension(self, env):
        """`mimetypes` raises ValueError on an unbalanced IPv6 bracket. A peer's custom emoji can carry such a url, and
        every local post using that emoji asks for its type while it is serialised.
        """
        assert guess_mime_type('https://[x/emoji.png') == 'image/png'
        assert guess_mime_type('https://[x') == 'application/octet-stream'


class TestAViewersReplyFilters:
    """`user_filters_replies` returns `{title: {keywords}}`. Keywords of filters that hide completely are collected
    under the key `'-1'`, so the caller can tell "hide with a warning" from "do not show at all".
    """

    @pytest.fixture
    def viewer(self, env):
        user = make_user(env.baseline.instance_local, 'filterer', local=True)
        db.session.commit()
        env.viewer = user
        return env

    def _filter(self, viewer, title, keywords, hide_type=0, filter_replies=True,
                expire_after=None):
        row = Filter(title=title, user_id=viewer.id, keywords=keywords,
                     hide_type=hide_type, filter_replies=filter_replies,
                     expire_after=expire_after)
        db.session.add(row)
        db.session.commit()
        return row

    def test_a_filters_keywords_are_grouped_under_its_title(self, viewer):
        self._filter(viewer.viewer, 'Sport', 'football\ncricket')

        assert user_filters_replies(viewer.viewer.id) == {'Sport': {'football',
                                                                   'cricket'}}

    def test_keywords_are_lower_cased_and_stripped(self, viewer):
        """They are later compared with lower-cased text."""
        self._filter(viewer.viewer, 'Sport', '  FootBall  \n CRICKET')

        assert user_filters_replies(viewer.viewer.id) == {'Sport': {'football',
                                                                   'cricket'}}

    def test_a_hide_completely_filter_goes_under_minus_one(self, viewer):
        """`hide_type` 1 means hide without a warning."""
        self._filter(viewer.viewer, 'Sport', 'football', hide_type=0)
        self._filter(viewer.viewer, 'Spoilers', 'ending', hide_type=1)

        result = user_filters_replies(viewer.viewer.id)

        assert result['Sport'] == {'football'}
        assert result['-1'] == {'ending'}

    def test_a_filter_that_does_not_apply_to_replies_is_left_out(self, viewer):
        """A filter can apply to the home feed, posts, replies or any mix; this function answers for replies only."""
        self._filter(viewer.viewer, 'Sport', 'football', filter_replies=False)

        assert user_filters_replies(viewer.viewer.id) == {}

    def test_an_expired_filter_is_left_out(self, viewer):
        self._filter(viewer.viewer, 'Sport', 'football',
                     expire_after=date.today() - timedelta(days=1))

        assert user_filters_replies(viewer.viewer.id) == {}

    def test_a_filter_expiring_in_the_future_still_applies(self, viewer):
        self._filter(viewer.viewer, 'Sport', 'football',
                     expire_after=date.today() + timedelta(days=1))

        assert user_filters_replies(viewer.viewer.id) == {'Sport': {'football'}}

    def test_another_viewers_filters_are_not_returned(self, viewer):
        other = make_user(viewer.baseline.instance_local, 'otherfilterer', local=True)
        db.session.commit()
        self._filter(other, 'Theirs', 'something')

        assert user_filters_replies(viewer.viewer.id) == {}


class TestWhenTheDatabaseFailsUnderThesePredicates:
    """A database error must roll back and close the helper's own session, and still propagate. Answering "not banned"
    or "online" after an error would let a check fail open.
    """

    @pytest.fixture
    def broken_session(self, monkeypatch):
        class Broken:
            def __init__(self):
                self.rolled_back = False
                self.closed = False

            def query(self, *args, **kwargs):
                raise RuntimeError('the connection went away')

            def rollback(self):
                self.rolled_back = True

            def close(self):
                self.closed = True

        broken = Broken()
        monkeypatch.setattr('app.utils.get_task_session', lambda: broken)
        return broken

    @pytest.mark.parametrize('call', [
        lambda: instance_online('live.example'),
        lambda: instance_gone_forever('live.example'),
        lambda: banned_ip_addresses(),
    ])
    def test_the_failure_is_raised_after_the_session_is_cleaned_up(self, env,
                                                                  broken_session, call):
        with pytest.raises(RuntimeError, match='connection went away'):
            call()

        assert broken_session.rolled_back is True
        assert broken_session.closed is True


class TestTheUnreachableMimeFallback:
    """What `mimetypes.guess_type` answers, which the MIME fallback relies on."""

    def test_guess_type_always_returns_a_tuple(self, env):
        """`guess_mime_type` takes the first item of this answer without checking it, so it relies on the library
        returning a pair even when it knows nothing.
        """
        import mimetypes

        for path in ['photo.png', 'justaname', 'photo.notatype', '']:
            answer = mimetypes.guess_type(path)
            assert isinstance(answer, tuple) and len(answer) == 2
