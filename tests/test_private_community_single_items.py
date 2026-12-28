"""What a private community holds, reached one post or comment at a time: every page, API action, notification and news
article that takes an id, and the lists a person keeps of their own. Only members are shown any of it; someone who left
may still delete what they wrote there. tests/test_private_community_listings.py has the pages that gather posts.
"""
import contextlib
from types import SimpleNamespace

import pytest
from flask import g

import app as app_pkg
from app import db
from app.api.alpha.utils import post as api_post, reply as api_reply, user as api_user
from app.community_access import can_read, may_read_community, readable_title
from app.constants import NOTIF_POST, NOTIF_REPLY, NOTIF_USER, POST_STATUS_PUBLISHED, SRC_API
from app.models import Community, CommunityMember, Notification, Post, PostBookmark, PostReply, Site
from app.nntp import server as nntp
from app.reads.inbox import hidden_posts_of, read_posts_of
from app.shared.community import leave_community
from app.shared.post_notices import notify_about_post_reply, notify_about_post_task
from app.shared.tasks.notes import send_reply
from app.shared.tasks.pages import send_post
from app.utils import community_membership_private
from tests.factories import (ban_user_from_community, hide_post, make_community, make_community_member, make_instance,
                             make_notification_subscription, make_post, make_post_reply, make_post_reply_bookmark,
                             make_post_vote, make_user, mark_post_read)

pytestmark = pytest.mark.usefixtures('site')

TITLE, BODY, REMARK = 'secret zebrafinch title', 'secret zebrafinch body', 'secret zebrafinch remark'
PHRASE = 'secret zebrafinch'


@pytest.fixture
def world(app, db_session, monkeypatch):
    """A post and a comment in a private community, with a member, an outsider, and someone who left after writing a
    post and a comment of their own."""
    # fakeredis cannot release a lock
    monkeypatch.setattr(app_pkg.redis_client, 'lock', lambda *args, **kwargs: contextlib.nullcontext(), raising=False)
    server = make_instance('test.piefed.local', software='piefed')
    make_user(server, 'founder', local=True)    # user 1 is an admin
    author, member, outsider, leaver = (make_user(server, name, local=True, with_keys=True)
                                        for name in ('author', 'member', 'outsider', 'leaver'))
    for person in (member, leaver):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    secretly = make_community('secretplace')
    secretly.private = True
    db.session.get(Site, 1).private_instance = False
    for person in (author, member):
        make_community_member(person, secretly)
    post = make_post(secretly, author, 'https://test.piefed.local/post/1', title=TITLE)
    own_post = make_post(secretly, leaver, 'https://test.piefed.local/post/2', title='what the leaver wrote')
    for row in (post, own_post):
        row.status = POST_STATUS_PUBLISHED
        row.ap_id = None
    post.body, post.body_html = BODY, f'<p>{BODY}</p>'
    comment = make_post_reply(post, author, body=REMARK)
    own_comment = make_post_reply(post, leaver, body='a remark by the leaver')
    db.session.commit()
    # login_required's own token check, which WTF_CSRF_ENABLED does not turn off
    monkeypatch.setattr('app.utils.validate_csrf', lambda token: None)
    return SimpleNamespace(app=app, community=secretly, author=author, member=member, outsider=outsider, leaver=leaver,
                           post=post, own_post=own_post, comment=comment, own_comment=own_comment)


def _client(world, person):
    client = world.app.test_client()
    if person is not None:
        with client.session_transaction() as session:
            session['_user_id'] = str(person.id)
            session['_fresh'] = True
    return client


@contextlib.contextmanager
def _as_api(world, person):
    """A request of the API by `person`, and the header that names them."""
    with world.app.test_request_context('/', base_url='https://test.piefed.local'):
        g.site = db.session.get(Site, 1)
        g.admin_ids = [1]
        yield f'Bearer {person.encode_jwt_token()}'


# -- web pages ---------------------------------------------------------------

POST_ARGS = {'post_id'}
COMMENT_ARGS = {'comment_id', 'post_reply_id', 'reply_id'}
OTHER_ARGS = {'nonce': 'n', 'vote_direction': 'upvote', 'federate': 'default', 'mode': 'yes', 'state': 'show',
              'sort': 'new', 'caption_id': 1, 'collection': 'likes', 'slug': 'x', 'community_name': 'secretplace',
              'actor': 'author', 'reason': 'x'}


def _requests(world):
    """(method, path) of every route of the web pages that names a post or a comment."""
    adapter = world.app.url_map.bind('test.piefed.local')
    for rule in world.app.url_map.iter_rules():
        if not rule.arguments & (POST_ARGS | COMMENT_ARGS) or rule.rule.startswith('/api/'):
            continue
        values = {name: world.post.id if name in POST_ARGS else world.comment.id if name in COMMENT_ARGS
                  else OTHER_ARGS.get(name, 'x') for name in rule.arguments}
        for method in sorted(rule.methods & {'GET', 'POST'}):
            try:
                yield method, adapter.build(rule.endpoint, values, method=method)
            except Exception:   # noqa: BLE001, S112  a converter that takes none of these values names no post
                continue


@pytest.mark.parametrize('who', [None, 'outsider', 'leaver'])
def test_no_page_of_one_post_or_comment_serves_someone_who_is_no_member(world, who):
    """Every route that takes the id of a post or comment, so a new one cannot leave the check out."""
    person = who and getattr(world, who)
    answers, served = [], []
    for method, path in dict.fromkeys(_requests(world)):
        response = _client(world, person).open(path, method=method, headers={'HX-Request': 'true'})
        location = response.headers.get('Location', '')
        answers.append('login' if '/auth/login' in location else response.status_code)
        if response.status_code >= 500 or PHRASE in response.get_data(as_text=True) + location.replace('+', ' '):
            served.append((method, path, response.status_code))
        db.session.rollback()

    assert served == []
    assert len(answers) > 100
    assert ('login' in answers) == (who is None)
    assert answers.count(400) < 10   # a request refused as malformed proves nothing of the page


@pytest.mark.parametrize('path', ['/post/{post}/report', '/post/{post}/comment/{comment}/reply', '/post/{post}/reminder',
                                  '/post/{post}/cross_posts', '/post/{post}/share_mastodon',
                                  '/post/{post}/comment/{comment}/report'])
def test_a_page_about_a_private_post_is_forbidden_to_an_outsider(world, path):
    path = path.format(post=world.post.id, comment=world.comment.id)

    assert _client(world, world.outsider).get(path).status_code == 403


def test_a_member_still_reports_and_replies(world, monkeypatch):
    monkeypatch.setitem(world.app.config, 'WTF_CSRF_ENABLED', True)   # the reply form prints its token
    client = _client(world, world.member)

    assert TITLE in client.get(f'/post/{world.post.id}/report').get_data(as_text=True)
    assert BODY in client.get(f'/post/{world.post.id}/comment/{world.comment.id}/reply').get_data(as_text=True)


def test_someone_who_left_deletes_what_they_wrote(world):
    client = _client(world, world.leaver)
    post_id, comment_id = world.own_post.id, world.own_comment.id

    assert client.post(f'/post/{post_id}/delete', data={'submit': 'y'}).status_code == 302
    assert client.post(f'/post/{world.post.id}/comment/{comment_id}/delete', data={'submit': 'y'}).status_code == 302

    db.session.expire_all()
    assert db.session.get(Post, post_id).deleted and db.session.get(PostReply, comment_id).deleted


def test_someone_who_left_deletes_nobody_elses(world):
    client = _client(world, world.leaver)

    assert client.post(f'/post/{world.post.id}/delete', data={'submit': 'y'}).status_code == 403
    assert client.post(f'/post/{world.post.id}/comment/{world.comment.id}/delete',
                       data={'submit': 'y'}).status_code == 403


# -- the API -----------------------------------------------------------------

@pytest.mark.parametrize('action, data', [
    (api_post.post_post_like, {'score': 1}), (api_post.put_post_save, {'save': True}),
    (api_post.put_post_subscribe, {'subscribe': True}), (api_post.post_post_hide, {'hidden': True}),
    (api_post.post_post_report, {'reason': 'spam'}), (api_post.post_post_mark_as_read, {'read': True}),
    (api_post.post_post_delete, {'deleted': True}),
])
def test_an_api_action_on_a_private_post_refuses_an_outsider(world, action, data):
    with _as_api(world, world.outsider) as auth, pytest.raises(Exception, match='^Private community - membership required$'):
        action(auth, {'post_id': world.post.id, **data})


@pytest.mark.parametrize('action, data', [
    (api_reply.post_reply_like, {'score': 1}), (api_reply.put_reply_save, {'save': True}),
    (api_reply.put_reply_subscribe, {'subscribe': True}), (api_reply.post_reply_report, {'reason': 'spam'}),
    (api_reply.post_reply_delete, {'deleted': True}),
])
def test_an_api_action_on_a_private_comment_refuses_an_outsider(world, action, data):
    with _as_api(world, world.outsider) as auth, pytest.raises(Exception, match='^Private community - membership required$'):
        action(auth, {'comment_id': world.comment.id, **data})


def test_the_api_serves_a_member(world):
    with _as_api(world, world.member) as auth:
        assert api_post.put_post_save(auth, {'post_id': world.post.id, 'save': True})['post_view']['post']['title'] == TITLE
        assert api_reply.put_reply_save(auth, {'comment_id': world.comment.id,
                                               'save': True})['comment_view']['comment']['body'] == REMARK


def test_a_batch_marked_read_skips_a_private_post(world):
    with _as_api(world, world.outsider) as auth:
        assert api_post.post_post_mark_as_read(auth, {'post_ids': [world.post.id], 'read': True}) == {'success': True}

    assert world.outsider.has_read_post(world.post) is False


def test_the_api_lets_someone_who_left_delete_their_own_without_showing_them_the_thread(world):
    with _as_api(world, world.leaver) as auth:
        deleted = api_reply.post_reply_delete(auth, {'comment_id': world.own_comment.id, 'deleted': True})
        api_post.post_post_delete(auth, {'post_id': world.own_post.id, 'deleted': True})

    assert PHRASE not in str(deleted)
    assert deleted['comment_view']['comment']['id'] == world.own_comment.id
    assert world.own_comment.deleted and world.own_post.deleted


# -- a person's own lists ----------------------------------------------------

def _keep(world, person):
    """`person` bookmarks, follows, hides, reads and upvotes the private post, and bookmarks and follows its comment."""
    db.session.add(PostBookmark(post_id=world.post.id, user_id=person.id))
    make_post_reply_bookmark(person, world.comment)
    make_notification_subscription(person, world.post.id, NOTIF_POST)
    make_notification_subscription(person, world.comment.id, NOTIF_REPLY)
    make_post_vote(person, world.post, 1.0)
    hide_post(person, world.post)
    mark_post_read(person, world.post)
    db.session.commit()


OWN_LISTS = ['/u/{name}/upvotes', '/bookmarks', '/bookmarks/comments', '/alerts/posts/all', '/alerts/comments/all', '/hidden_posts',
             '/read-posts']


@pytest.mark.parametrize('who, shown', [('member', True), ('leaver', False)])
@pytest.mark.parametrize('path', OWN_LISTS)
def test_a_persons_own_lists_keep_a_private_communitys_content_for_members_only(world, who, shown, path):
    person = getattr(world, who)
    _keep(world, person)

    response = _client(world, person).get(path.format(name=person.user_name))

    assert response.status_code == 200
    assert (PHRASE in response.get_data(as_text=True)) == shown


@pytest.mark.parametrize('who, shown', [('member', True), ('leaver', False)])
def test_the_apis_own_lists_do_too(world, who, shown):
    person = getattr(world, who)
    _keep(world, person)
    db.session.add(Notification(title='x', url='/x', user_id=person.id, author_id=world.author.id,
                                notif_type=NOTIF_POST, subtype='top_level_comment_on_followed_post',
                                targets={'gen': '0', 'comment_id': world.comment.id}))
    db.session.commit()

    with _as_api(world, person) as auth:
        lists = [api_user.get_user_activity_alerts(auth, {'type_': 'Posts'}),
                 api_user.get_user_activity_alerts(auth, {'type_': 'Comments'}),
                 api_user.get_user_replies(auth, {})]
        assert [PHRASE in str(found) for found in lists] == [shown] * 3
        assert [query.count() for query in (read_posts_of(person.id), hidden_posts_of(person.id))] == [int(shown)] * 2


# -- notifications -----------------------------------------------------------

def _told(person):
    return Notification.query.filter_by(user_id=person.id).count()


def test_a_new_private_post_is_announced_to_members_only(world):
    for person in (world.member, world.outsider):
        make_notification_subscription(person, world.author.id, NOTIF_USER)

    notify_about_post_task(world.post.id)

    assert (_told(world.member), _told(world.outsider)) == (1, 0)


def test_a_new_private_comment_is_announced_to_members_only(world):
    for person in (world.member, world.leaver):
        make_notification_subscription(person, world.post.id, NOTIF_POST)
        make_notification_subscription(person, world.comment.id, NOTIF_REPLY)
    nested = make_post_reply(world.post, world.author, body='another')
    nested.parent_id = world.comment.id
    db.session.commit()

    notify_about_post_reply(None, world.comment)
    notify_about_post_reply(world.comment, nested)

    assert (_told(world.member), _told(world.leaver)) == (2, 0)


def test_a_mention_in_a_private_community_reaches_members_only(world):
    names = '@member@test.piefed.local @outsider@test.piefed.local'
    world.post.body = f'{BODY} {names}'
    comment = make_post_reply(world.post, world.author, body=f'{REMARK} {names}')
    comment.parent_id = world.own_comment.id
    db.session.commit()

    send_post(world.post.id, session=db.session)
    send_reply(comment.id, world.own_comment.id, session=db.session)

    assert (_told(world.member), _told(world.outsider)) == (2, 0)


# -- the news server ---------------------------------------------------------

def test_the_news_server_serves_no_private_article(world):
    server = nntp.PieFedNNTPServer(world.app, ('127.0.0.1', 0), nntp.PieFedNNTPConnectionHandler)
    try:
        for name in (f'post-{world.post.id}', f'reply-{world.comment.id}'):
            with pytest.raises(nntp.NNTPArticleNotFound):
                server.article(f'<{name}@test.piefed.local>')
        world.community.private = False
        db.session.commit()
        assert BODY in server.article(f'<post-{world.post.id}@test.piefed.local>').body
    finally:
        server.server_close()


# -- the rule itself, and membership that ends --------------------------------

def test_the_rule(world):
    ban_user_from_community(world.member, world.community)
    CommunityMember.query.filter_by(user_id=world.member.id).one().is_banned = True
    db.session.commit()

    assert [may_read_community(world.community, viewer and viewer.id)
            for viewer in (None, world.outsider, world.member, world.author)] == [False, False, False, True]
    assert may_read_community(None, None) and may_read_community(Community(private=False), None)
    assert can_read(world.post, world.author.id) and not can_read(world.post, world.outsider.id)


def test_a_title_is_told_to_members_only(world):
    with world.app.test_request_context('/'):
        assert [readable_title(world.post, viewer.id) for viewer in (world.member, world.leaver)] == [TITLE, 'a private post']


def test_someone_who_left_is_not_reminded_of_the_post_above_their_comment(world):
    page = _client(world, world.leaver).get('/u/leaver').get_data(as_text=True)

    assert 'a remark by the leaver' in page and 'a private post' in page and PHRASE not in page


def test_leaving_ends_the_reading_at_once(world, monkeypatch):
    cleared = []
    monkeypatch.setattr('app.shared.community.cache.delete_memoized', lambda *args: cleared.append(args))
    monkeypatch.setattr('app.shared.community.task_selector', lambda *args, **kwargs: None)

    with _as_api(world, world.member) as auth:
        leave_community(world.community.id, SRC_API, auth)

    assert (community_membership_private, world.member.id) in cleared
