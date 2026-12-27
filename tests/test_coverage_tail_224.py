"""Refusals in several places: three of the API's schema validators, the page of an unknown topic, looking up a banned
community, a mention that cannot be resolved while a post or reply is sent, and a flair with no community.
"""
import pytest
from marshmallow import ValidationError

from app import db
from app.models import CommunityFlair, Site
from app.shared.community import comm_flair_ap_format
from tests.factories import (make_community, make_instance, make_site, make_user,
                             seed_community_owner)


HOST = 'test.piefed.local'
PEER = 'peer.example'


class TestTheSchemaValidators:
    """Each validator returns True for a good value and raises for a bad one."""

    def test_a_datetime_that_is_not_the_lemmy_format_is_refused(self):
        from app.api.alpha.schema import validate_datetime_string

        assert validate_datetime_string('2026-01-01T00:00:00.000000Z') is True
        with pytest.raises(ValidationError, match='Bad datetime string'):
            validate_datetime_string('2026-01-01 00:00:00')

    @pytest.mark.parametrize('value', ['#ff', 'ff0000', '#gggggg', '#1234567', '', 'red',
                                       'red; background-image: url(https://tracker.example/p)',
                                       '#abcdef\n', '#abc\n'])
    def test_a_colour_that_is_not_a_hex_code_is_refused(self, value):
        """Only a raise refuses: marshmallow ignores what a validator returns. A colour that loaded would be stored on
        the flair, written into its style attribute and federated. The values ending in a newline catch a `$` anchor,
        which matches just before a final newline.
        """
        from app.api.alpha.schema import CommunityFlairCreateRequest, validate_color_code

        with pytest.raises(ValidationError, match='Bad hex color code string'):
            validate_color_code(value)
        with pytest.raises(ValidationError):
            CommunityFlairCreateRequest().load({'community_id': 1, 'flair_title': 'x',
                                                'text_color': value})

    @pytest.mark.parametrize('value', ['#abc', '#ABCDEF', '#0f0f0f'])
    def test_a_hex_colour_loads(self, value):
        from app.api.alpha.schema import CommunityFlairCreateRequest

        loaded = CommunityFlairCreateRequest().load({'community_id': 1, 'flair_title': 'x',
                                                     'text_color': value})
        assert loaded['text_color'] == value

    def test_a_colour_that_is_not_a_string_raises(self):
        """A non-string is refused too, not passed on to a regular expression as a TypeError."""
        from app.api.alpha.schema import validate_color_code

        assert validate_color_code('#abc') is True
        with pytest.raises(ValidationError, match='Bad hex color code string'):
            validate_color_code(None)

    @pytest.mark.parametrize('value', ['', '   ', '\t\n', ' '])
    def test_a_string_of_only_whitespace_is_refused(self, value):
        """Non-breaking spaces are whitespace too."""
        from app.api.alpha.schema import validate_non_empty_string

        with pytest.raises(ValidationError, match='Non-empty string required'):
            validate_non_empty_string(value)

    def test_a_string_with_one_real_character_is_accepted(self):
        from app.api.alpha.schema import validate_non_empty_string

        assert validate_non_empty_string('  x  ') is True


@pytest.fixture
def public(app, db_session):
    """A public instance, so an anonymous visitor reaches the routes."""
    from types import SimpleNamespace

    make_site()
    site = db.session.get(Site, 1)
    site.private_instance = False
    instance = make_instance(HOST, software='piefed')
    user = make_user(instance, 'author', local=True)
    community = make_community('general')
    db.session.commit()
    return SimpleNamespace(site=site, user=user, community=community, instance=instance)


def test_an_unknown_topic_is_a_404(app, public):
    response = app.test_client().get('/topic/no-such-topic')

    assert response.status_code == 404


class TestFindingABannedCommunity:
    """`find_remote_actor` and `find_actor_by_url` refuse a banned community. Neither looks for an unbanned copy,
    because `Community.ap_profile_id` is unique; the last test here holds that constraint in place.
    """

    @pytest.fixture
    def banned(self, app, db_session):
        # make_community sets user_id=1 and instance_id=1, so a user and an instance must hold those ids first
        make_site()
        seed_community_owner(PEER)
        community = make_community('bannedcomm', host=PEER)
        community.banned = True
        db.session.commit()
        return community

    def test_a_banned_community_resolves_to_nothing(self, banned):
        from app.activitypub.actor_lookup import find_remote_actor

        assert find_remote_actor(banned.ap_profile_id) is None

    def test_the_other_lookup_refuses_it_too(self, banned):
        from app.activitypub.actor_lookup import find_actor_by_url

        assert find_actor_by_url(banned.ap_profile_id) is None

    def test_an_unbanned_community_still_resolves(self, app, db_session):
        """The lookup does not answer None for every `/c/` URL."""
        from app.activitypub.actor_lookup import find_remote_actor

        make_site()
        seed_community_owner(PEER)
        community = make_community('okcomm', host=PEER)
        db.session.commit()

        assert find_remote_actor(community.ap_profile_id) is community


    def test_two_communities_cannot_share_an_ap_profile_id(self, banned):
        """The database refuses a second row with the same id."""
        import sqlalchemy

        from app.models import Community

        twin = Community(name='twin', title='twin', instance_id=1, user_id=1,
                         ap_profile_id=banned.ap_profile_id, banned=False)
        db.session.add(twin)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()


class TestAnUnresolvableMention:
    """A mention that cannot be resolved must not stop the post or reply from being sent.

    A mention that was skipped and one that raised and was swallowed look the same from outside, so the patched
    `search_for_user` records its calls: the call proves the lookup was made, and the finished send proves its
    exception did not escape.

    `_seed` and `_send` are the send tests' own. Their seeds make the instance before the community and give the sender
    real keys.
    """

    @staticmethod
    def _raising_spy(calls):
        def _spy(name, **kwargs):
            calls.append(name)
            raise Exception('no such user')

        return _spy

    def test_a_reply_still_sends_when_the_mention_cannot_be_resolved(self, db_session,
                                                                    monkeypatch):
        import app.shared.tasks.pages as pages
        from tests.test_shared_tasks_send_reply import _seed, _send

        calls = []
        # This server's own host: a local name and a remote one are looked up in separate branches
        s = _seed(body='hello @someone@test.piefed.local')
        monkeypatch.setattr(pages, 'search_for_user', self._raising_spy(calls))

        _send(s)

        assert calls == ['someone'], \
            'search_for_user was not reached, so the except arm decided nothing'

    def test_a_post_still_sends_when_the_mention_cannot_be_resolved(self, db_session,
                                                                   monkeypatch):
        import app.shared.tasks.pages as pages
        from tests.test_shared_tasks_send_post import _seed, _send

        calls = []
        s = _seed(body='hello @someone@test.piefed.local')   # this server's own host, as above
        monkeypatch.setattr(pages, 'search_for_user', self._raising_spy(calls))

        _send(s.post)

        assert calls == ['someone'], \
            'search_for_user was not reached, so the except arm decided nothing'


def test_a_flair_with_no_community_has_no_ap_id(db_session):
    """With no community there is nothing to build an id from, so the flair is left out of the federated list."""
    flair = CommunityFlair(community_id=None, flair='orphan')
    db.session.add(flair)
    db.session.commit()

    assert flair.get_ap_id() is None
    assert db.session.get(CommunityFlair, flair.id).ap_id is None
    assert comm_flair_ap_format(flair) is None
