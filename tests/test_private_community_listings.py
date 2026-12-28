"""Pages that gather posts from several communities show a private community's posts and comments to its members only:
search, a server's posts, the share page, the "already posted" check and a post's cross-posts.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.api.alpha.views import post_view
from app.constants import POST_STATUS_PUBLISHED
from app.models import PostReply, Site, utcnow
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')

URL = 'https://news.example/story'
READERS = ['nobody', 'outsider', 'banned member', 'member']


def _publish(post):
    post.status = POST_STATUS_PUBLISHED
    post.indexable = True
    post.url = URL


def _comment(post, author, body):
    db.session.add(PostReply(user_id=author.id, post_id=post.id, community_id=post.community_id, body=body,
                             body_html=f'<p>{body}</p>', from_bot=False, nsfw=False, deleted=False, indexable=True,
                             instance_id=author.instance_id, posted_at=utcnow(), path=[0], depth=0, up_votes=1,
                             ap_id=f'{post.ap_id}/comment'))
    post.reply_count = 1


@pytest.fixture
def world(app, db_session, monkeypatch):
    """One link posted to an open and to a private community, each post with a comment and the other as its cross-post."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the post page's comment form prints its token
    server = make_instance('test.piefed.local', software='piefed')
    make_user(server, 'founder', local=True)    # user 1 is an admin
    author = make_user(server, 'author', local=True)
    people = {name: make_user(server, name.replace(' ', ''), local=True) for name in READERS[1:]}
    openly, secretly = make_community('openplace'), make_community('secretplace')
    secretly.private = True
    db.session.get(Site, 1).private_instance = False
    open_post = make_post(openly, author, 'https://test.piefed.local/post/1', title='open zebrafinch')
    secret_post = make_post(secretly, author, 'https://test.piefed.local/post/2', title='secret zebrafinch')
    for post in (open_post, secret_post):
        _publish(post)
    open_post.cross_posts, secret_post.cross_posts = [secret_post.id], [open_post.id]
    _comment(open_post, author, 'open remark zebrafinch')
    _comment(secret_post, author, 'secret remark zebrafinch')
    make_community_member(author, secretly)
    make_community_member(people['member'], secretly)
    make_community_member(people['banned member'], secretly).is_banned = True
    db.session.commit()
    return SimpleNamespace(app=app, server=server, people=people, post=open_post)


def _page(world, reader, path):
    client = world.app.test_client()
    if reader in world.people:
        with client.session_transaction() as session:
            session['_user_id'] = str(world.people[reader].id)
            session['_fresh'] = True
    response = client.get(path)
    assert response.status_code == 200
    return response.get_data(as_text=True)


@pytest.mark.parametrize('reader', READERS)
@pytest.mark.parametrize('path, shown, secret', [
    ('/search?q=zebrafinch', 'open zebrafinch', 'secret zebrafinch'),
    ('/search?q=zebrafinch&search_for=comments', 'open remark', 'secret remark'),
    ('/instance/test.piefed.local/posts', 'open zebrafinch', 'secret zebrafinch'),
    (f'/share?url={URL}', 'openplace', 'secretplace'),
    ('/post/{post}', 'open remark', 'secret remark'),
    ('/post/{post}/lazy_replies/nonce', 'open remark', 'secret remark'),
])
def test_only_members_are_shown_a_private_communitys_content(world, reader, path, shown, secret):
    body = _page(world, reader, path.format(post=world.post.id))

    assert shown in body
    assert (secret in body) == (reader == 'member')


@pytest.mark.parametrize('reader', READERS)
def test_a_posts_cross_posts_name_a_private_community_to_members_only(world, reader):
    assert ('secretplace' in _page(world, reader, f'/post/{world.post.id}/cross_posts')) == (reader == 'member')


@pytest.mark.parametrize('reader', READERS[1:])
def test_the_already_posted_check_finds_a_private_communitys_post_for_members_only(world, reader):
    with patch('app.community.routes.retrieve_metadata_of_url', return_value=('', '', '')):
        body = _page(world, reader, f'/community/check_url_already_posted?link_url={URL}')

    assert 'open zebrafinch' in body
    assert ('secret zebrafinch' in body) == (reader == 'member')


@pytest.mark.parametrize('reader', READERS)
@pytest.mark.parametrize('variant', [1, 3])
def test_the_api_lists_a_private_communitys_cross_post_to_members_only(world, reader, variant):
    """Variant 1 is a post in a list, and 3 the page of one post."""
    viewer = world.people.get(reader)
    with world.app.test_request_context('/'):
        g.admin_ids = [1]
        view = post_view(post=world.post, variant=variant, user_id=viewer.id if viewer else None)

    assert len(view['cross_posts']) == (1 if reader == 'member' else 0)
