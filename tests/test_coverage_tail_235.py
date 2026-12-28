"""A downvote from a peer (`process_downvote`), a poll answer whose object is a dict, and small federation endpoints: a
post's replies and context collections, and a feed's inbox, outbox and following. tests/test_inbox_dispatch_votes.py
covers upvotes, and where the two differ.
"""
import pytest
from flask import g

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.routes import process_downvote, process_question_answer
from app.models import ActivityPubLog, PostReply, PostVote, Site, utcnow
from tests.factories import (make_community, make_instance, make_post, make_post_reply,
                             make_site, make_user)


def _seed_vote_scenario(host='peer.example'):
    """A remote community, a voter and a post in it. Returns the voter and the post. The community's owner is made
    first because make_community sets user_id=1.
    """
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    voter = make_user(instance, 'voter')
    post = make_post(community, author, ap_id=f'https://{host}/objects/1')
    db.session.commit()
    return voter, post


class TestADownvoteFromAPeer:

    def test_it_records_the_vote_logs_and_announces(self, app, db_session, monkeypatch):
        """The effect is -1: the log would look the same if the downvote were cast as an upvote."""
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        voter, post = _seed_vote_scenario()
        calls = []
        monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                            lambda *args, **kwargs: calls.append((args, kwargs)))

        request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

        process_downvote(voter, True, request_json, False)

        vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
        assert vote.effect == -1
        assert ActivityPubLog.query.one().result == 'success'
        args, kwargs = calls[0]
        assert args[0].id == post.community_id
        assert args[1].id == voter.id
        assert kwargs == {'can_batch': True}

    def test_an_announced_downvote_is_not_announced_again(self, app, db_session,
                                                          monkeypatch):
        """The community's own server has already sent it to everybody, so announcing it again would send each follower
        a second copy.
        """
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        voter, post = _seed_vote_scenario()
        calls = []
        monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                            lambda *args, **kwargs: calls.append(args))

        request_json = {'id': 'https://peer.example/activities/1',
                        'object': {'object': post.ap_id}}

        process_downvote(voter, True, request_json, True, community=post.community)

        assert PostVote.query.filter_by(user_id=voter.id).one().effect == -1
        assert calls == []

    def test_a_dict_object_is_unwrapped_to_its_id(self, app, db_session, monkeypatch):
        """Some servers send `object` as an object rather than a string. A dict would match no post, so the vote shows
        that it was unwrapped.
        """
        voter, post = _seed_vote_scenario()
        monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                            lambda *a, **k: None)

        request_json = {'id': 'https://peer.example/activities/1',
                        'object': {'id': post.ap_id}}

        process_downvote(voter, True, request_json, False)

        assert PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one().effect \
            == -1

    def test_a_downvote_of_something_that_is_not_here_is_logged_and_dropped(
            self, app, db_session, monkeypatch):
        """The log names the missing object, so an operator can tell which it was."""
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        voter, _post = _seed_vote_scenario()

        ap_id = 'https://peer.example/objects/does-not-exist'
        request_json = {'id': 'https://peer.example/activities/1', 'object': ap_id}

        process_downvote(voter, True, request_json, False)

        row = ActivityPubLog.query.one()
        assert row.result == 'failure'
        assert row.exception_message == f'Unfound object {ap_id}'
        assert PostVote.query.count() == 0


class TestAQuestionAnswerWithADictObject:

    def test_a_dict_object_is_unwrapped_to_its_id(self, app, db_session, monkeypatch):
        """The log names the id: a dict could not be joined to the message."""
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        voter, _post = _seed_vote_scenario()

        ap_id = 'https://peer.example/comments/nothing-here'
        request_json = {'id': 'https://peer.example/activities/1',
                        'object': {'id': ap_id}}

        process_question_answer(voter, True, request_json, False)

        assert ActivityPubLog.query.one().exception_message == f'Unfound object {ap_id}'


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    community = make_community('collectionland')
    author = make_user(api_baseline.instance_local, 'collectionauthor', local=True)
    post = make_post(community, author, ap_id='https://test.piefed.local/x/1')
    db.session.commit()
    return SimpleNamespace(app=app, site=site, client=app.test_client(), post=post,
                           community=community, author=author, baseline=api_baseline)


AP_HEADERS = {'Accept': 'application/activity+json'}


class TestTheReplyCollections:
    """Both collections are for ActivityPub requests. The routes are GET-only, so Flask answers a HEAD by running the
    same view and dropping the body.
    """

    @pytest.mark.parametrize('suffix', ['replies', 'context'])
    def test_a_get_lists_the_replies(self, env, suffix):
        make_post_reply(env.post, env.author, body='a reply')
        db.session.commit()

        response = env.client.get(f'/post/{env.post.id}/{suffix}',
                                  headers=AP_HEADERS)

        assert response.status_code == 200
        assert response.get_json()['totalItems'] >= 1

    @pytest.mark.parametrize('suffix,view', [('replies', 'post_replies_ap'),
                                             ('context', 'post_ap_context')])
    def test_a_head_runs_the_get_view(self, env, suffix, view):
        """Called directly under HEAD, the view builds the same collection as a GET. Flask drops the body on the way
        out.
        """
        import app.activitypub.routes as routes

        make_post_reply(env.post, env.author, body='a reply')
        db.session.commit()

        with env.app.test_request_context(f'/post/{env.post.id}/{suffix}',
                                          method='HEAD', headers=AP_HEADERS):
            response = getattr(routes, view)(env.post.id)

        assert response.status_code == 200
        assert 'totalItems' in response.get_data(as_text=True)

    @pytest.mark.parametrize('suffix,view', [('replies', 'post_replies_ap'),
                                             ('context', 'post_ap_context')])
    def test_a_get_through_the_same_call_does_build_it(self, env, suffix, view):
        import app.activitypub.routes as routes

        make_post_reply(env.post, env.author, body='a reply')
        db.session.commit()

        with env.app.test_request_context(f'/post/{env.post.id}/{suffix}',
                                          method='GET', headers=AP_HEADERS):
            response = getattr(routes, view)(env.post.id)

        assert 'totalItems' in response.get_data(as_text=True)

    @pytest.mark.parametrize('suffix', ['replies', 'context'])
    def test_a_browser_request_is_refused(self, env, suffix):
        response = env.client.get(f'/post/{env.post.id}/{suffix}')

        assert response.status_code >= 400

    def test_a_trailing_slash_redirects_to_the_post(self, env):
        """A peer that appends a slash must not get a 404."""
        response = env.client.get(f'/post/{env.post.id}/')

        assert response.status_code == 302
        assert response.headers['Location'].endswith(f'/post/{env.post.id}')


class TestAFeedsOwnEndpoints:
    """A feed is an ActivityPub actor, with an inbox and two collections. This instance does not answer for a remote
    feed's collections: they belong to the instance that hosts it.
    """

    def test_the_feed_inbox_is_the_shared_inbox(self, env):
        """The shared inbox's refusal of a malformed body shows that it is the one answering."""
        response = env.client.post('/f/anyfeed/inbox', data='not json',
                                   content_type='application/activity+json')

        assert response.status_code == 400

    @pytest.mark.parametrize('suffix', ['outbox', 'following'])
    def test_a_remote_handle_is_refused(self, env, suffix):
        # as a peer asks: a browser is redirected instead
        response = env.client.get(f'/f/somefeed@peer.example/{suffix}', headers=AP_HEADERS)

        assert response.status_code == 400

    @pytest.mark.parametrize('suffix', ['outbox', 'following'])
    def test_a_feed_this_instance_does_not_have_is_a_404(self, env, suffix):
        response = env.client.get(f'/f/nosuchfeed/{suffix}', headers=AP_HEADERS)

        assert response.status_code == 404
