"""A private feed is closed to everyone but its owner and members, at the routes below.

They ask `feed_readable_by(feed, user_id)` in app/utils.py, except the ActivityPub endpoints, whose callers are
peers with no session. Covered: the community browser and /health2, the three tag routes, the feed page, its RSS, the
submit page, copying a feed, the API's post lists and the ActivityPub collections.

A feed the reader may not read is answered as one that does not exist: a 404, or an empty list where the id only
filters. A pending join request and a banned member are not membership, though `feed.subscribed()` is truthy for both.

`make_local_feed` makes a private feed unless told otherwise, so a test with an anonymous reader passes `public=True`.
"""
import pytest
from unittest.mock import patch

from flask import current_app, g, session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import SUBSCRIPTION_BANNED, SUBSCRIPTION_MEMBER, \
    SUBSCRIPTION_NONMEMBER, SUBSCRIPTION_PENDING
from app.models import FeedMember, Language, Site, Tag, post_tag
from app.utils import feed_readable_by
from tests.factories import (a_keypair, make_community, make_community_member,
                             make_feed_item, make_feed_join_request,
                             make_feed_member, make_instance, make_local_feed,
                             make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'

# Neither name is part of the other, so a page that shows one cannot be taken for a page that shows both.
INSIDE = 'feedonlycomm'
OUTSIDE = 'unrelatedcomm'


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


@pytest.fixture
def env(app, db_session):
    """A private feed and a public one holding the same community, their owner, and a stranger who is a member of the
    community but of neither feed.

    The site is open, as on a private one the login redirect would look like a refusal.
    """
    from types import SimpleNamespace
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    instance = make_instance(HOST, software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1
    owner = make_user(instance, 'feedowner', local=True)
    stranger = make_user(instance, 'stranger', local=True)
    for user in (owner, stranger):
        user.verified = True
        user.private_key = 'a-key'
        # make_user leaves it unset for a local account, and /f/<name>/moderators answers with it
        user.ap_profile_id = f'https://{HOST}/u/{user.user_name}'
    secret = make_local_feed('secretfeed', public=False)
    secret.user_id = owner.id
    open_feed = make_local_feed('openfeed', public=True)
    open_feed.user_id = owner.id
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    inside = make_community(INSIDE)
    outside = make_community(OUTSIDE)
    make_feed_item(secret, inside)
    make_feed_item(open_feed, inside)
    make_community_member(stranger, inside)
    g.admin_ids = []
    return SimpleNamespace(instance=instance, owner=owner, stranger=stranger,
                           secret=secret, open_feed=open_feed,
                           inside=inside, outside=outside)


def _tagged(tag, community, author, title):
    post = make_post(community, author,
                     ap_id=f'https://{HOST}/post/{title}', title=title)
    db.session.execute(post_tag.insert().values(post_id=post.id, tag_id=tag.id))
    db.session.commit()
    return post


@pytest.fixture
def tagged(env):
    """A tag on a post inside the feeds and on a post outside them."""
    tag = Tag(name='solarstorm', display_as='solarstorm', banned=False,
              post_count=0)
    db.session.add(tag)
    db.session.commit()
    _tagged(tag, env.inside, env.owner, 'insidepost')
    _tagged(tag, env.outside, env.owner, 'outsidepost')
    return tag


class TestTheRule:
    """feed_readable_by itself."""
    def test_a_public_feed_is_readable_by_anybody(self, app, env):
        assert feed_readable_by(env.open_feed, None) is True

    def test_a_private_feed_is_not_readable_anonymously(self, app, env):
        assert feed_readable_by(env.secret, None) is False

    def test_a_private_feed_is_not_readable_by_a_stranger(self, app, env):
        assert feed_readable_by(env.secret, env.stranger.id) is False

    def test_a_private_feed_is_readable_by_its_owner(self, app, env):
        assert feed_readable_by(env.secret, env.owner.id) is True

    def test_a_private_feed_is_readable_by_a_member(self, app, env):
        make_feed_member(env.stranger, env.secret)
        assert env.secret.subscribed(env.stranger.id) == SUBSCRIPTION_MEMBER
        assert feed_readable_by(env.secret, env.stranger.id) is True

    def test_an_unapproved_join_request_is_not_membership(self, app, env):
        """SUBSCRIPTION_PENDING is -1, so a test for truth would let in anybody who asks to join."""
        make_feed_join_request(env.stranger, env.secret)
        assert env.secret.subscribed(env.stranger.id) == SUBSCRIPTION_PENDING
        assert feed_readable_by(env.secret, env.stranger.id) is False

    def test_a_banned_member_is_not_a_member(self, app, env):
        """SUBSCRIPTION_BANNED is -2, truthy too."""
        member = make_feed_member(env.stranger, env.secret)
        member.is_banned = True
        db.session.commit()
        assert env.secret.subscribed(env.stranger.id) == SUBSCRIPTION_BANNED
        assert feed_readable_by(env.secret, env.stranger.id) is False

    def test_a_non_member_answers_zero_and_is_refused(self, app, env):
        """The ordinary refusal, next to the two negative values above."""
        assert env.secret.subscribed(env.stranger.id) == SUBSCRIPTION_NONMEMBER
        assert feed_readable_by(env.secret, env.stranger.id) is False

    def test_no_feed_at_all(self, app, env):
        """A caller passes on what its lookup found, so None must be refused and not raise."""
        assert feed_readable_by(None, env.owner.id) is False

    def test_a_public_feed_stays_readable_by_a_banned_member(self, app, env):
        """A feed ban is not a site ban, so `public` is asked first."""
        member = make_feed_member(env.stranger, env.open_feed)
        member.is_banned = True
        db.session.commit()
        assert feed_readable_by(env.open_feed, env.stranger.id) is True


class TestTheCommunityBrowser:
    """/communities?feed_id= lists a feed's communities, so it shows exactly what a private feed holds. /health2 takes
    the same parameter.
    """
    def _browse(self, app, env, feed, user=None):
        client = app.test_client()
        if user is not None:
            login(client, user)
        response = client.get(f'/communities?feed_id={feed.id}')
        assert response.status_code == 200
        return response.get_data(as_text=True)

    def test_an_anonymous_visitor_is_told_nothing(self, app, env):
        body = self._browse(app, env, env.secret)
        assert INSIDE not in body

    def test_a_stranger_with_an_account_is_told_nothing(self, app, env):
        body = self._browse(app, env, env.secret, env.stranger)
        assert INSIDE not in body

    def test_the_owner_still_sees_their_own_feed(self, app, env):
        """Without this, a filter that is empty for everybody would pass."""
        body = self._browse(app, env, env.secret, env.owner)
        assert INSIDE in body
        assert OUTSIDE not in body

    def test_a_member_still_sees_the_feed_they_joined(self, app, env):
        make_feed_member(env.stranger, env.secret)
        body = self._browse(app, env, env.secret, env.stranger)
        assert INSIDE in body
        assert OUTSIDE not in body

    def test_a_public_feed_filters_for_anybody(self, app, env):
        body = self._browse(app, env, env.open_feed)
        assert INSIDE in body
        assert OUTSIDE not in body

    def test_without_a_feed_id_every_community_is_listed(self, app, env):
        response = app.test_client().get('/communities')
        body = response.get_data(as_text=True)
        assert INSIDE in body and OUTSIDE in body

    def test_an_id_naming_no_feed_lists_nothing(self, app, env):
        """A private feed gives the same empty list."""
        response = app.test_client().get('/communities?feed_id=999999')
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert INSIDE not in body and OUTSIDE not in body

    def test_the_health_probe_takes_the_same_parameter_and_still_answers(
            self, app, env):
        """/health2 does the work of the community browser and returns nothing."""
        response = app.test_client().get(f'/health2?feed_id={env.secret.id}')
        assert response.status_code == 200
        assert response.get_data(as_text=True) == ''

    def test_the_health_probe_asks_the_question_even_though_it_answers_nothing(
            self, app, env):
        """Asserts the call, as the empty response cannot show a missing check. A later version that returned its rows
        would leak them.
        """
        with patch('app.main.routes.feed_readable_by',
                   return_value=False) as asked:
            response = app.test_client().get(
                f'/health2?feed_id={env.secret.id}')

        assert response.status_code == 200
        assert asked.call_count == 1
        feed, user_id = asked.call_args.args
        assert feed.id == env.secret.id and user_id is None


class TestTheTagRoutes:
    """The tag page, tag cloud and tag posts, each narrowed to a feed."""
    def _paths(self, feed, tag):
        return [f'/tag/{tag.name}?category=feed&category_id={feed.id}',
                f'/tags/cloud/feed/{feed.id}',
                f'/tags/posts/{tag.id}?feed_id={feed.id}']

    @pytest.mark.parametrize('index', [0, 1, 2])
    def test_a_private_feed_is_a_404_anonymously(self, app, env, tagged, index):
        path = self._paths(env.secret, tagged)[index]
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(path)
        assert response.status_code == 404

    @pytest.mark.parametrize('index', [0, 1, 2])
    def test_a_private_feed_is_a_404_for_a_stranger(self, app, env, tagged,
                                                   index):
        path = self._paths(env.secret, tagged)[index]
        client = app.test_client()
        login(client, env.stranger)
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = client.get(path)
        assert response.status_code == 404

    @pytest.mark.parametrize('index', [0, 1, 2])
    def test_the_owner_is_served(self, app, env, tagged, index):
        path = self._paths(env.secret, tagged)[index]
        client = app.test_client()
        login(client, env.owner)
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = client.get(path)
        assert response.status_code == 200

    @pytest.mark.parametrize('index', [0, 1, 2])
    def test_a_public_feed_is_served_anonymously(self, app, env, tagged, index):
        path = self._paths(env.open_feed, tagged)[index]
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(path)
        assert response.status_code == 200

    def test_the_posts_a_readable_feed_selects_are_still_its_own(self, app, env,
                                                                tagged):
        """The filter still has to work once the reader is let in."""
        client = app.test_client()
        login(client, env.owner)
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            client.get(f'/tags/posts/{tagged.id}?feed_id={env.secret.id}')
        titles = [post.title for post in fl.render_template.call_args.kwargs['posts']]
        assert titles == ['insidepost']


class TestTheRssTwin:
    """/f/<name>.rss."""
    def test_a_private_feed_is_a_404(self, app, env):
        response = app.test_client().get('/f/secretfeed.rss')
        assert response.status_code == 404

    def test_a_stranger_gets_the_same_404(self, app, env):
        client = app.test_client()
        login(client, env.stranger)
        assert client.get('/f/secretfeed.rss').status_code == 404

    def test_the_owner_is_served(self, app, env):
        """By the owner's RSS token: an RSS view reads the token's account, never the session (as_rss_reader)."""
        env.owner.rss_token = 'owner-rss-token'
        db.session.commit()
        response = app.test_client().get('/f/secretfeed.rss?token=owner-rss-token')
        assert response.status_code == 200
        assert response.headers['Content-Type'].startswith('application/rss+xml')

    def test_the_owners_session_is_not_enough(self, app, env):
        client = app.test_client()
        login(client, env.owner)
        assert client.get('/f/secretfeed.rss').status_code == 404

    def test_a_public_feed_is_served_anonymously(self, app, env):
        response = app.test_client().get('/f/openfeed.rss')
        assert response.status_code == 200


class TestTheSubmitPage:
    """/f/<name>/submit, whose picker lists the feed's communities."""
    def test_a_private_feed_is_a_404_for_a_stranger(self, app, env):
        client = app.test_client()
        login(client, env.stranger)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get('/f/secretfeed/submit')
        assert response.status_code == 404

    def test_the_owner_is_served_and_the_picker_holds_the_feed(self, app, env):
        client = app.test_client()
        login(client, env.owner)
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return 'rendered'

        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/secretfeed/submit')
        assert response.status_code == 200
        assert [c.name for c in captured['communities']] == [INSIDE]

    def test_a_public_feed_is_served_to_a_stranger(self, app, env):
        client = app.test_client()
        login(client, env.stranger)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get('/f/openfeed/submit')
        assert response.status_code == 200


class TestCopyingAFeed:
    """/feed/<id>/copy."""
    def test_a_stranger_may_not_copy_a_private_feed(self, app, env):
        """Copying is a read: the copy holds the feed's title, description and communities, and belongs to the caller.
        """
        client = app.test_client()
        login(client, env.stranger)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get(f'/feed/{env.secret.id}/copy')
        assert response.status_code == 404

    def test_the_owner_may_copy_their_own(self, app, env):
        client = app.test_client()
        login(client, env.owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get(f'/feed/{env.secret.id}/copy')
        assert response.status_code == 200

    def test_anybody_may_copy_a_public_feed(self, app, env):
        client = app.test_client()
        login(client, env.stranger)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get(f'/feed/{env.open_feed.id}/copy')
        assert response.status_code == 200


class TestShowFeedItself:
    """The feed page, /f/<name>."""
    def _get(self, app, user=None):
        client = app.test_client()
        if user is not None:
            login(client, user)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            return client.get('/f/secretfeed')

    def test_a_stranger_gets_the_missing_feeds_404(self, app, env):
        response = self._get(app, env.stranger)
        assert response.status_code == 404

    def test_the_owner_is_still_served(self, app, env):
        assert self._get(app, env.owner).status_code == 200

    def test_a_member_is_still_served(self, app, env):
        make_feed_member(env.stranger, env.secret)
        assert self._get(app, env.stranger).status_code == 200

    def test_an_unapproved_join_request_no_longer_admits(self, app, env):
        make_feed_join_request(env.stranger, env.secret)
        response = self._get(app, env.stranger)
        assert response.status_code == 404

    def test_a_banned_member_no_longer_admits(self, app, env):
        member = make_feed_member(env.stranger, env.secret)
        member.is_banned = True
        db.session.commit()
        response = self._get(app, env.stranger)
        assert response.status_code == 404

    def test_the_owner_is_served_even_when_banned_from_their_own_feed(
            self, app, env):
        """Ownership is asked before membership, so a stray member row does not lock an owner out."""
        member = FeedMember(feed_id=env.secret.id, user_id=env.owner.id,
                            is_banned=True)
        db.session.add(member)
        db.session.commit()
        assert self._get(app, env.owner).status_code == 200


def auth(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def api(app, env, monkeypatch):
    """A client with the alpha API on and a post in the feed's community."""
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    g.site = db.session.get(Site, 1)
    site = db.session.get(Site, 1)
    site.language_id = Language.query.filter_by(code='und').one().id
    for user in (env.owner, env.stranger):
        user.private_key, user.public_key = a_keypair()
    db.session.commit()
    make_post(env.inside, env.owner, ap_id=f'https://{HOST}/post/apilisted',
              title='apilisted')
    db.session.commit()
    return app.test_client()


@pytest.mark.parametrize('endpoint', ['list', 'list2'])
class TestTheAlphaPostListing:
    """/api/alpha/post/list and /list2 with a feed_id."""
    def test_a_private_feed_is_refused_anonymously(self, app, env, api,
                                                   endpoint):
        response = api.get(f'/api/alpha/post/{endpoint}?feed_id={env.secret.id}')
        assert response.status_code == 400
        assert response.get_json()['message'] == 'feed not found'

    def test_a_private_feed_is_refused_to_a_stranger(self, app, env, api,
                                                    endpoint):
        response = api.get(f'/api/alpha/post/{endpoint}?feed_id={env.secret.id}',
                           headers=auth(env.stranger))
        assert response.status_code == 400
        assert response.get_json()['message'] == 'feed not found'

    def test_the_owner_is_answered(self, app, env, api, endpoint):
        response = api.get(f'/api/alpha/post/{endpoint}?feed_id={env.secret.id}',
                           headers=auth(env.owner))
        assert response.status_code == 200
        titles = [post['post']['title'] for post in response.get_json()['posts']]
        assert titles == ['apilisted']

    def test_a_public_feed_is_answered_anonymously(self, app, env, api,
                                                  endpoint):
        response = api.get(
            f'/api/alpha/post/{endpoint}?feed_id={env.open_feed.id}')
        assert response.status_code == 200

    def test_an_id_naming_no_feed_says_so(self, app, env, api, endpoint):
        """The message a private feed gets too."""
        response = api.get(f'/api/alpha/post/{endpoint}?feed_id=999999')
        assert response.status_code == 400
        assert response.get_json()['message'] == 'feed not found'


AP = {'Accept': 'application/activity+json'}


class TestTheActivityPubEndpoints:
    """The feed's actor and its four collections. Peers fetch them without signing in, so only `public` is asked, and a
    private feed is a 404 as one that does not exist.
    """

    @pytest.mark.parametrize('suffix', ['', '/outbox', '/following',
                                        '/moderators', '/followers'])
    def test_a_private_feed_is_not_found_at_all_five(self, app, env, suffix):
        response = app.test_client().get(f'/f/secretfeed{suffix}', headers=AP)
        assert response.status_code == 404

    @pytest.mark.parametrize('suffix', ['', '/outbox', '/following',
                                        '/moderators', '/followers'])
    def test_a_public_feed_is_served_at_all_five(self, app, env, suffix):
        response = app.test_client().get(f'/f/openfeed{suffix}', headers=AP)
        assert response.status_code == 200
        assert response.content_type.startswith('application/activity+json')

    @pytest.mark.parametrize('suffix', ['/outbox', '/following', '/moderators',
                                        '/followers'])
    def test_a_name_naming_no_feed_is_still_a_404(self, app, env, suffix):
        response = app.test_client().get(f'/f/nosuchfeed{suffix}', headers=AP)
        assert response.status_code == 404

    def test_the_owners_profile_is_not_named_for_a_private_feed(self, app, env):
        """/moderators names the feed's owner."""
        response = app.test_client().get('/f/secretfeed/moderators', headers=AP)
        assert response.status_code == 404
        assert env.owner.ap_profile_id not in response.get_data(as_text=True)

    def test_a_private_feeds_membership_is_not_counted(self, app, env):
        """/followers gives the number of members."""
        make_feed_member(env.stranger, env.secret)
        response = app.test_client().get('/f/secretfeed/followers', headers=AP)
        assert response.status_code == 404

    def test_a_public_feeds_membership_is_still_counted(self, app, env):
        make_feed_member(env.stranger, env.open_feed)
        response = app.test_client().get('/f/openfeed/followers', headers=AP)
        assert response.get_json()['totalItems'] == 1

    def test_a_public_feeds_communities_are_listed_once_each(self, app, env):
        """The other feeds would multiply the rows if a query joined Feed without a condition between the tables, and
        `totalItems` is whatever the query returned.
        """
        make_local_feed('decoy1', public=True)
        make_local_feed('decoy2', public=True)
        for suffix in ('/outbox', '/following'):
            response = app.test_client().get(f'/f/openfeed{suffix}',
                                             headers=AP)
            assert response.get_json()['totalItems'] == 1, suffix


def test_a_feeds_items_are_counted_once_per_item(app, env):
    """Shows why the app filters FeedItem by feed_id and does not join Feed on a constant. That join gives one row for
    each (item, feed) pair. `Query.all()` hides it by dropping duplicates of an entity, and `session.execute()` does
    not.
    """
    from app.models import Feed, FeedItem
    make_feed_item(env.secret, env.outside)
    make_local_feed('decoy1', public=True)
    make_local_feed('decoy2', public=True)
    assert Feed.query.count() == 4

    crossed = FeedItem.query.join(Feed, FeedItem.feed_id == env.secret.id)
    assert len(db.session.execute(crossed.statement).all()) == 8
    assert len(crossed.all()) == 2
    assert len(FeedItem.query.filter_by(feed_id=env.secret.id).all()) == 2


def test_the_communities_a_feed_holds_are_listed_once_each(app, env):
    """Asserts the paginated rows, as the page links each community more than once by design."""
    make_local_feed('decoy1', public=True)
    make_local_feed('decoy2', public=True)
    captured = {}

    def fake_render(template, **kwargs):
        captured.update(kwargs)
        return 'rendered'

    with patch('app.main.routes.render_template', side_effect=fake_render):
        response = app.test_client().get(
            f'/communities?feed_id={env.open_feed.id}')

    assert response.status_code == 200
    assert [c.name for c in captured['communities'].items] == [INSIDE]
