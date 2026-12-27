"""The alpha API over HTTP: the comment routes. They are driven through the test client, so each route's body runs and
its response is validated against the schema it declares.
"""
import pytest
from flask import current_app, g

from app import db
from app.constants import NOTIF_REPLY, REPORT_STATE_RESOLVED
from app.models import (Language, ModLog, Notification, NotificationSubscription, PostReply,
                        PostReplyBookmark, Report, Site, User)
from tests.factories import (a_keypair, make_community, make_community_member,
                             make_post, make_post_reply,
                             make_post_reply_vote)

MISSING = 999999


def auth(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """The API switched on, and a post with one comment, both by `author`, in a community that `moderator` moderates.
    `reader` is in neither.
    """
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    for code, name in [('en', 'English'), ('und', 'Undetermined')]:
        db.session.add(Language(code=code, name=name))
    db.session.commit()
    db.session.get(Site, 1).language_id = Language.query.filter_by(
        code='en').one().id
    community = make_community('probeland')
    author = api_baseline.user2
    moderator = api_baseline.user4
    reader = api_baseline.user3
    for who in (author, moderator, reader):
        who.private_key, who.public_key = a_keypair()
    db.session.commit()
    make_community_member(author, community)
    make_community_member(moderator, community, is_moderator=True)
    post = make_post(community, author, ap_id='https://test.piefed.local/w/1')
    reply = make_post_reply(post, author, body='a comment')
    reply.body_html = '<p>a comment</p>'
    reply.path = [0, reply.id]
    reply.depth = 0
    db.session.commit()
    return SimpleNamespace(client=app.test_client(), community=community,
                           author=author, moderator=moderator, reader=reader,
                           post=post, reply=reply, admin=api_baseline.user1,
                           baseline=api_baseline)


class TestReadingComments:
    """The listing, one comment, and who voted."""
    def test_the_listing(self, env):
        response = env.client.get('/api/alpha/comment/list',
                                  query_string={'post_id': env.post.id})
        assert response.status_code == 200
        assert len(response.get_json()['comments']) == 1

    def test_one_comment(self, env):
        response = env.client.get('/api/alpha/comment',
                                  query_string={'id': env.reply.id})
        assert response.status_code == 200
        assert response.get_json()['comment_view'][
            'comment']['id'] == env.reply.id

    def test_a_comment_nobody_holds(self, env):
        response = env.client.get('/api/alpha/comment',
                                  query_string={'id': MISSING})
        assert response.status_code == 400

    def test_reading_who_voted(self, env):
        make_post_reply_vote(env.reader, env.reply, 1)
        response = env.client.get('/api/alpha/comment/like/list',
                                  headers=auth(env.moderator),
                                  query_string={'comment_id': env.reply.id})
        assert response.status_code == 200
        assert len(response.get_json()['comment_likes']) == 1


class TestVotingAndSaving:
    """A reader's own marks on a comment: vote, bookmark, subscription and read."""
    def test_voting(self, env):
        response = env.client.post('/api/alpha/comment/like',
                                   headers=auth(env.reader),
                                   json={'comment_id': env.reply.id,
                                         'score': 1})
        assert response.status_code == 200
        assert response.get_json()['comment_view']['my_vote'] == 1

    def test_voting_on_a_comment_nobody_holds(self, env):
        response = env.client.post('/api/alpha/comment/like',
                                   headers=auth(env.reader),
                                   json={'comment_id': MISSING, 'score': 1})
        assert response.status_code == 400

    def test_saving_and_unsaving(self, env):
        for save in (True, False):
            response = env.client.put('/api/alpha/comment/save',
                                      headers=auth(env.reader),
                                      json={'comment_id': env.reply.id,
                                            'save': save})
            assert response.status_code == 200
        assert PostReplyBookmark.query.filter_by(
            user_id=env.reader.id).count() == 0

    def test_subscribing_and_unsubscribing(self, env):
        for subscribe in (True, False):
            response = env.client.put('/api/alpha/comment/subscribe',
                                      headers=auth(env.reader),
                                      json={'comment_id': env.reply.id,
                                            'subscribe': subscribe})
            assert response.status_code == 200
            assert NotificationSubscription.query.filter_by(
                user_id=env.reader.id, entity_id=env.reply.id, type=NOTIF_REPLY).count() == int(subscribe)

    def test_marking_as_read(self, env):
        # Three comment routes, this one included, name the comment `comment_reply_id`. What is marked is the reader's
        # notification about it.
        notification = Notification(title='a reply', url=f'/post/{env.post.id}#comment_{env.reply.id}',
                                    user_id=env.reader.id, author_id=env.author.id)
        db.session.add(notification)
        env.reader.unread_notifications = 1
        db.session.commit()
        response = env.client.post('/api/alpha/comment/mark_as_read',
                                   headers=auth(env.reader),
                                   json={'comment_reply_id': env.reply.id,
                                         'read': True})
        assert response.status_code == 200
        assert db.session.get(Notification, notification.id).read is True
        assert db.session.get(User, env.reader.id).unread_notifications == 0


class TestWritingComments:
    """Writing, editing and deleting."""
    def test_writing_one(self, env):
        response = env.client.post('/api/alpha/comment',
                                   headers=auth(env.author),
                                   json={'post_id': env.post.id,
                                         'body': 'a new comment'})
        assert response.status_code == 200
        assert response.get_json()['comment_view'][
            'comment']['body'] == 'a new comment'

    def test_replying_to_a_comment(self, env):
        response = env.client.post('/api/alpha/comment',
                                   headers=auth(env.author),
                                   json={'post_id': env.post.id,
                                         'parent_id': env.reply.id,
                                         'body': 'a reply to a comment'})
        assert response.status_code == 200
        written = PostReply.query.filter_by(
            body='a reply to a comment').one()
        assert written.parent_id == env.reply.id

    def test_editing_one(self, env):
        response = env.client.put('/api/alpha/comment',
                                  headers=auth(env.author),
                                  json={'comment_id': env.reply.id,
                                        'body': 'an edited comment'})
        assert response.status_code == 200
        assert db.session.get(PostReply,
                              env.reply.id).body == 'an edited comment'

    def test_deleting_and_restoring(self, env):
        for deleted in (True, False):
            response = env.client.post('/api/alpha/comment/delete',
                                       headers=auth(env.author),
                                       json={'comment_id': env.reply.id,
                                             'deleted': deleted})
            assert response.status_code == 200
        assert db.session.get(PostReply, env.reply.id).deleted is False


class TestReporting:
    """Filing, listing and resolving a report."""
    def test_reporting_a_comment(self, env):
        response = env.client.post('/api/alpha/comment/report',
                                   headers=auth(env.reader),
                                   json={'comment_id': env.reply.id,
                                         'reason': 'spam'})
        assert response.status_code == 200
        report = Report.query.filter_by(suspect_post_reply_id=env.reply.id).one()
        assert (report.reporter_id, report.reasons) == (env.reader.id, 'spam')

    def test_reading_the_reports(self, env):
        env.client.post('/api/alpha/comment/report', headers=auth(env.reader),
                        json={'comment_id': env.reply.id, 'reason': 'spam'})
        response = env.client.get('/api/alpha/comment/report/list',
                                  headers=auth(env.moderator),
                                  query_string={'comment_id': env.reply.id})
        assert response.status_code == 200
        assert len(response.get_json()['comment_reports']) == 1

    def test_resolving_a_report(self, env):
        env.client.post('/api/alpha/comment/report', headers=auth(env.reader),
                        json={'comment_id': env.reply.id, 'reason': 'spam'})
        report = Report.query.filter_by(
            suspect_post_reply_id=env.reply.id).one()
        response = env.client.put('/api/alpha/comment/report/resolve',
                                  headers=auth(env.moderator),
                                  json={'report_id': report.id,
                                        'resolved': True})
        assert response.status_code == 200
        assert db.session.get(Report,
                              report.id).status == REPORT_STATE_RESOLVED


class TestModeratingComments:
    """Removing, answering, distinguishing and locking."""
    def test_removing_and_restoring(self, env):
        for removed in (True, False):
            response = env.client.post('/api/alpha/comment/remove',
                                       headers=auth(env.moderator),
                                       json={'comment_id': env.reply.id,
                                             'removed': removed})
            assert response.status_code == 200
        assert db.session.get(PostReply, env.reply.id).deleted is False

    def test_marking_as_the_answer(self, env):
        env.post.question_answer = True
        db.session.commit()
        response = env.client.post('/api/alpha/comment/mark_as_answer',
                                   headers=auth(env.author),
                                   json={'comment_reply_id': env.reply.id,
                                         'answer': True})
        assert response.status_code == 200
        assert db.session.get(PostReply, env.reply.id).answer is True

    def test_the_replys_own_author_may_not_mark_it_as_the_answer(self, env):
        """The post's author or a moderator chooses the answer, not the person who wrote the comment."""
        env.post.question_answer = True
        readers_comment = make_post_reply(env.post, env.reader, body='an answer')
        readers_comment.path = [0, readers_comment.id]
        db.session.commit()
        response = env.client.post('/api/alpha/comment/mark_as_answer',
                                   headers=auth(env.reader),
                                   json={'comment_reply_id': readers_comment.id,
                                         'answer': True})
        assert response.status_code == 400
        assert db.session.get(PostReply, readers_comment.id).answer is False

    def test_the_posts_author_may_mark_anothers_comment(self, env):
        env.post.question_answer = True
        readers_comment = make_post_reply(env.post, env.reader, body='an answer')
        readers_comment.path = [0, readers_comment.id]
        db.session.commit()
        response = env.client.post('/api/alpha/comment/mark_as_answer',
                                   headers=auth(env.author),
                                   json={'comment_reply_id': readers_comment.id,
                                         'answer': True})
        assert response.status_code == 200
        assert db.session.get(PostReply, readers_comment.id).answer is True

    def test_distinguishing_a_comment(self, env):
        moderators_comment = make_post_reply(env.post, env.moderator,
                                             body='from a moderator')
        moderators_comment.path = [0, moderators_comment.id]
        db.session.commit()
        response = env.client.post('/api/alpha/comment/distinguish',
                                   headers=auth(env.moderator),
                                   json={'comment_reply_id':
                                         moderators_comment.id,
                                         'distinguished': True})
        assert response.status_code == 200
        assert db.session.get(PostReply, moderators_comment.id).distinguished is True

    def test_locking_a_comment(self, env):
        response = env.client.post('/api/alpha/comment/lock',
                                   headers=auth(env.moderator),
                                   json={'comment_id': env.reply.id,
                                         'locked': True})
        assert response.status_code == 200
        assert db.session.get(PostReply, env.reply.id).replies_enabled is False
        assert ModLog.query.filter_by(action='lock_post_reply', reply_id=env.reply.id).count() == 1

