"""/f/<feed>/submit: picking a community of a feed to post in.

The community id comes from the form, so it can be anything. One that is not a number names no community, and gets the
same 404 as an unknown one. Every POST carries a CSRF token: without one the answer is 400 whatever the id.
"""
import pytest
from flask import g

from app import db
from app.models import Community, FeedItem, InstanceBan, Language, Site, User
from tests.factories import (make_community, make_community_member,
                             make_instance, make_local_feed, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'


@pytest.fixture
def env(app, db_session):
    """Alice may post: she is verified, approved (she has a private key, which `approval_required` reads) and a member
    of a community in the feed.
    """
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance(HOST)
    make_user(local, 'founder', local=True)
    alice = make_user(local, 'alice', local=True)
    alice.verified = True
    alice.private_key = 'a-key'
    in_feed = make_community('general')
    outside = make_community('elsewhere')
    feed = make_local_feed('newsfeed', public=True)
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    make_community_member(alice, in_feed)
    db.session.add(FeedItem(feed_id=feed.id, community_id=in_feed.id))
    db.session.commit()
    g.admin_ids = []
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(alice.id)
        sess['_fresh'] = True
    return client, in_feed, outside


def submit(app, client, community_id=None):
    """Post to the picker with a CSRF token and, if given, a community id."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    data = {'csrf_token': token}
    if community_id is not None:
        data['community_id'] = community_id
    return client.post('/f/newsfeed/submit', data=data)


class TestACommunityIdThatIsNotANumber:
    """An id that names no community."""
    @pytest.mark.parametrize('community_id', ['abc', '1.5', 'null', 'NaN',
                                              '0x2', '1;2', ' ', '-1', '1e3'])
    def test_it_is_a_404_rather_than_a_500(self, app, env, community_id):
        client, in_feed, outside = env

        assert submit(app, client, community_id).status_code == 404

    @pytest.mark.parametrize('community_id', ['999999', '0'])
    def test_an_id_naming_no_community_is_still_a_404(self, app, env,
                                                     community_id):
        client, in_feed, outside = env

        assert submit(app, client, community_id).status_code == 404

    def test_a_padded_id_is_accepted(self, app, env):
        """int() accepts it too."""
        client, in_feed, outside = env

        response = submit(app, client, f'  {in_feed.id}  ')

        assert response.status_code == 307  # 307 re-posts the token to join_then_add
        assert response.headers['Location'] == '/community/general/join_then_add'


class TestACommunityIdThatResolves:
    """An id that names one goes on to the compose form."""
    def test_it_redirects_to_that_communitys_compose_form(self, app, env):
        client, in_feed, outside = env

        response = submit(app, client, str(in_feed.id))

        assert response.status_code == 307  # 307 re-posts the token to join_then_add
        assert response.headers['Location'] == '/community/general/join_then_add'

    def test_a_community_outside_the_feed_is_still_accepted(self, app, env):
        """The id is not checked against the feed's own communities; join_then_add decides whether the user may post
        there. Records what the route does, not a requirement.
        """
        client, in_feed, outside = env

        response = submit(app, client, str(outside.id))

        assert response.status_code == 307  # 307 re-posts the token to join_then_add
        assert response.headers['Location'] == '/community/elsewhere/join_then_add'


class TestNoCommunityId:
    """Without an id the picker is shown."""
    @pytest.mark.parametrize('community_id', ['', None])
    def test_the_picker_is_rendered(self, app, env, community_id):
        """An empty field and a missing one both mean that nothing is chosen yet."""
        client, in_feed, outside = env

        response = submit(app, client, community_id)

        assert response.status_code == 200
        assert b'general' in response.data

    def test_a_get_renders_the_picker_too(self, app, env):
        client, in_feed, outside = env

        response = client.get('/f/newsfeed/submit')

        assert response.status_code == 200
        assert b'general' in response.data


    def test_the_picker_leaves_out_a_community_on_an_instance_the_user_is_banned_from(
            self, app, env):
        """The ban is on the community's instance, not on the community itself."""
        client, in_feed, outside = env
        alice = User.query.filter_by(user_name='alice').one()
        db.session.add(InstanceBan(user_id=alice.id, instance_id=in_feed.instance_id))
        db.session.commit()

        response = client.get('/f/newsfeed/submit')

        assert response.status_code == 200
        assert f'/community/{in_feed.link()}/submit'.encode() not in response.data


class TestTheFeedItself:
    """Which feed the url names, and who may open it."""
    def test_an_unknown_feed_is_a_404(self, app, env):
        client, in_feed, outside = env

        assert client.get('/f/nosuchfeed/submit').status_code == 404

    def test_the_feed_name_is_matched_case_insensitively(self, app, env):
        client, in_feed, outside = env

        assert client.get('/f/NewsFeed/submit').status_code == 200

    def test_an_anonymous_visitor_is_sent_to_the_login(self, app, env):
        response = app.test_client().get('/f/newsfeed/submit')

        assert response.status_code in (302, 401)
