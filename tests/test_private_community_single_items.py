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
from app.api.alpha.views import post_view, reply_view
from app.community_access import can_read, may_read_community, readable_title
from app.constants import NOTIF_POST, NOTIF_REPLY, NOTIF_USER, POST_STATUS_PUBLISHED, SRC_API, VISIBILITY_FOLLOWERS
from app.models import Community, CommunityMember, CommunityWikiPage, CommunityWikiPageRevision, Notification, Post, PostBookmark, PostReply, Site, User
from app.nntp import server as nntp
from app.reads.inbox import hidden_posts_of, read_posts_of
from app.shared.community import leave_community
from app.shared.post_notices import notify_about_post_reply, notify_about_post_task
from app.shared.tasks.notes import send_reply
from app.shared.tasks.pages import send_post
from app.utils import add_to_modlog, community_membership_private, set_setting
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


def test_someone_who_left_is_shown_nothing_others_wrote_under_their_own_post(world):
    """Being its author lets them delete the post, and opens no page about it."""
    world.post, world.comment = world.own_post, make_post_reply(world.own_post, world.member, body=REMARK)
    db.session.commit()
    opened = []
    for method, path in dict.fromkeys(_requests(world)):
        response = _client(world, world.leaver).open(path, method=method, headers={'HX-Request': 'true'})
        assert REMARK not in response.get_data(as_text=True), path
        if response.status_code == 200:
            opened.append((method, path))
        db.session.rollback()

    assert ('GET', f'/post/{world.own_post.id}/delete') in opened
    assert ('GET', f'/post/{world.own_post.id}/edit') not in opened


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


def test_the_api_does_not_let_someone_who_left_edit_or_reopen_their_own_post(world):
    with _as_api(world, world.leaver) as auth:
        for refused in (api_post.put_post_subscribe, api_post.post_post_hide, api_post.put_post_save):
            with pytest.raises(Exception, match='Private community - membership required'):
                refused(auth, {'post_id': world.own_post.id, 'subscribe': True, 'hidden': True, 'save': True})


@pytest.mark.parametrize('action, data', [
    (api_post.post_post_lock, {'locked': True}), (api_post.post_post_remove, {'removed': True, 'reason': 'spam'})])
def test_a_moderation_answer_tells_an_admin_who_is_no_member_nothing_of_the_post(world, action, data):
    """User 1, the site's admin, may act on it, and has not joined."""
    with _as_api(world, db.session.get(User, 1)) as auth:
        answer = action(auth, {'post_id': world.post.id, **data})

    assert answer['post_view']['post']['id'] == world.post.id
    assert PHRASE not in str(answer)


@pytest.mark.parametrize('action, data', [
    (api_reply.post_reply_lock, {'locked': True}), (api_reply.post_reply_remove, {'removed': True, 'reason': 'spam'})])
def test_nor_of_the_comment(world, action, data):
    with _as_api(world, db.session.get(User, 1)) as auth:
        answer = action(auth, {'comment_id': world.comment.id, **data})

    assert answer['comment_view']['comment']['id'] == world.comment.id
    assert PHRASE not in str(answer)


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


# -- reading through the APIs ------------------------------------------------

# each API's addresses, and whether its token is a JWT or an OAuth token
APIS = {'alpha': ('/api/alpha/', 'jwt'), 'lemmy3': ('/api/v3/', 'jwt'), 'lemmy4': ('/api/v4/', 'jwt'),
        'mastodon': (('/api/v1/', '/api/v2/', '/api/v1.1/', '/api/pixelfed/'), 'oauth'),
        'activitypub': (('/post/', '/comment/', '/u/', '/c/', '/activities/'), 'oauth')}


def _api_reads(world, api):
    """Every GET address of `api`, asked with each way of naming the private post, its comment, author or
    community, or of searching for its words."""
    from app.mastodon import ids
    post, comment = world.post, world.comment
    starts = APIS[api][0]
    numbers = (post.id, comment.id)   # each id is also a community's and a person's here
    queries = [{}, {'id': post.id}, {'id': comment.id}, {'post_id': post.id}, {'comment_id': comment.id},
               {'parent_id': comment.id}, {'community_id': world.community.id}, {'person_id': world.author.id},
               {'q': PHRASE}, {'q': PHRASE, 'type_': 'Posts'}, {'q': PHRASE, 'type_': 'Comments'}]
    if api == 'mastodon':   # its own ids, and no such arguments
        numbers = (ids.status_id(post), ids.status_id(comment), world.author.id)
        queries = [query for query in queries if not query or 'q' in query]
    adapter = world.app.url_map.bind('test.piefed.local')
    for rule in world.app.url_map.iter_rules():
        if 'GET' not in rule.methods or not rule.rule.startswith(starts):
            continue
        for number in numbers if rule.arguments else (None,):
            values = {name: number if name.endswith('_id') else OTHER_ARGS.get(name, 'author') for name in rule.arguments}
            try:
                path = adapter.build(rule.endpoint, values, method='GET')
            except Exception:   # noqa: BLE001, S112  a converter that takes none of these values
                continue
            for query in ({},) if rule.arguments else queries:
                yield path, tuple(query.items())


def _api_answers(world, api, person):
    """{(path, query): (status, whether the answer holds the private words)} of each of _api_reads asked by `person`."""
    from app.oauth_server import tokens
    headers = {'Accept': 'application/activity+json'} if api == 'activitypub' else {}
    if person is not None:
        token = person.encode_jwt_token()
        if APIS[api][1] == 'oauth':
            registered, _secret = tokens.register_app('Reader', ['https://app.example/cb'], 'read write follow', None)
            token, _refresh = tokens.issue_token(registered, person, 'read')
        headers['Authorization'] = f'Bearer {token}'
    db.session.commit()
    answers = {}
    for path, query in dict.fromkeys(_api_reads(world, api)):
        response = world.app.test_client().get(path, query_string=dict(query), headers=headers)
        told = response.get_data(as_text=True)
        answers[path, query] = response.status_code, any(words in told for words in (TITLE, BODY, REMARK))
        db.session.rollback()
    return answers


@pytest.mark.parametrize('api', APIS)
@pytest.mark.parametrize('who', [None, 'outsider', 'leaver'])
def test_no_api_address_tells_someone_who_is_no_member(world, monkeypatch, who, api):
    """Every address that reads, so a new one cannot leave the check out."""
    monkeypatch.setitem(world.app.config, 'ENABLE_ALPHA_API', 'true')
    answers = _api_answers(world, api, who and getattr(world, who))

    assert [asked for asked, (_status, told) in answers.items() if told] == []
    assert len(answers) > 10


@pytest.mark.parametrize('api', APIS)
def test_the_same_api_addresses_tell_a_member(world, monkeypatch, api):
    """Else the test above would pass on requests that never reach the content."""
    monkeypatch.setitem(world.app.config, 'ENABLE_ALPHA_API', 'true')
    telling = {path for (path, _query), (_status, told) in _api_answers(world, api, world.member).items() if told}

    expected = {'alpha': {'/api/alpha/post', '/api/alpha/comment', '/api/alpha/post/list', '/api/alpha/comment/list'},
                'lemmy3': {'/api/v3/post', '/api/v3/comment', '/api/v3/post/list', '/api/v3/comment/list'},
                'lemmy4': {'/api/v4/post', '/api/v4/comment', '/api/v4/post/list', '/api/v4/comment/list'},
                'mastodon': {'/api/v2/search', '/api/v1/timelines/public'}, 'activitypub': set()}
    assert expected[api] <= telling


@pytest.mark.parametrize('variant', [3, 4])
def test_a_view_refuses_a_followers_only_post_as_unknown(world, variant):
    """The API's callers ask first; a view built without asking still tells nothing."""
    world.post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    with _as_api(world, world.member), pytest.raises(Exception, match='^post not found$'):
        post_view(post=world.post, variant=variant, user_id=world.member.id)


def test_a_view_refuses_a_followers_only_comment_as_unknown(world):
    world.comment.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    with _as_api(world, world.member), pytest.raises(Exception, match='^comment not found$'):
        reply_view(reply=world.comment, variant=4, user_id=world.member.id)


# -- its wiki ----------------------------------------------------------------

@pytest.fixture
def wiki(world):
    """A wiki page anyone may edit, with one earlier version. Returns the addresses that show it."""
    page = CommunityWikiPage(community_id=world.community.id, slug='rules', title=TITLE, body=BODY,
                             body_html=f'<p>{BODY}</p>', who_can_edit=3)
    db.session.add(page)
    db.session.commit()
    revision = CommunityWikiPageRevision(wiki_page_id=page.id, user_id=world.author.id, title=TITLE, body=BODY,
                                         community_id=world.community.id, body_html=f'<p>{BODY}</p>')
    db.session.add(revision)
    db.session.commit()
    return ['/community/secretplace/wiki/rules', f'/community/secretplace/wiki/rules/{revision.id}',
            f'/community/secretplace/moderate/wiki/{page.id}/edit',
            f'/community/secretplace/moderate/wiki/{page.id}/revisions']


@pytest.mark.parametrize('who', [None, 'outsider', 'leaver'])
def test_a_private_communitys_wiki_is_not_shown_to_someone_who_is_no_member(world, wiki, who):
    client = _client(world, who and getattr(world, who))

    for path in wiki:
        response = client.get(path)
        assert response.status_code in ((302, 403) if who is None else (401, 403)), path
        assert PHRASE not in response.get_data(as_text=True)


def test_a_member_reads_and_edits_it(world, wiki, monkeypatch):
    monkeypatch.setitem(world.app.config, 'WTF_CSRF_ENABLED', True)   # the edit form prints its token
    client = _client(world, world.member)

    for path in wiki:
        response = client.get(path)
        assert response.status_code == 200, path
        assert PHRASE in response.get_data(as_text=True)


# -- the moderation log ------------------------------------------------------

@pytest.mark.parametrize('who, told', [(None, False), ('outsider', False), ('leaver', False), ('member', True)])
@pytest.mark.parametrize('named', [False, True], ids=['whole log', 'filtered by its author'])
def test_the_public_modlog_tells_only_members_of_a_private_communitys_posts(world, monkeypatch, who, told, named):
    """An entry names the post, and a filter by person would tell who wrote it."""
    monkeypatch.setitem(world.app.config, 'ENABLE_ALPHA_API', 'true')
    set_setting('public_modlog', True)
    person = who and getattr(world, who)
    add_to_modlog('delete_post', actor=world.member, target_user=world.author, reason='spam', community=world.community,
                  post=world.post, link_text=TITLE, link=f'post/{world.post.id}')

    page = _client(world, person).get('/modlog', query_string={'suspect_user_name': 'author'} if named else {})
    headers = {'Authorization': f'Bearer {person.encode_jwt_token()}'} if person else {}
    answer = world.app.test_client().get('/api/alpha/modlog', headers=headers,
                                         query_string={'other_person_id': world.author.id} if named else {})

    assert (page.status_code, answer.status_code) == (200, 200)
    assert (TITLE in page.get_data(as_text=True)) == told
    assert len(answer.get_json()['removed_posts']) == told
