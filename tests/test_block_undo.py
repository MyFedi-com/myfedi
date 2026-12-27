"""Blocking an author, community, domain or instance from a post's or comment's menu acts at once. The message that
confirms it carries an Undo button, which posts to the matching unblock route and comes back to the same page.
"""
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest

from app import db
from app.models import CommunityBlock, DomainBlock, InstanceBlock, Site, UserBlock
from tests.factories import make_community, make_domain, make_instance, make_post, make_post_reply, make_user
from tests.test_user_moderation import csrf, login

pytestmark = pytest.mark.usefixtures('site')

PAGE = 'https://test.piefed.local/post/'


@pytest.fixture
def world(app, db_session):
    """A signed-in viewer, and a post with a comment, by an author on another instance, in a community, linking to a
    domain: everything the menus can block.
    """
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local', software='piefed')
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    viewer = make_user(local, 'viewer', local=True)
    viewer.verified = True
    remote = make_instance('far.example', software='lemmy')
    author = make_user(remote, 'farauthor')
    community = make_community('blockable')
    domain = make_domain('links.example')
    db.session.commit()
    post = make_post(community, author, 'https://far.example/post/1')
    post.instance_id = remote.id
    post.domain_id = domain.id
    db.session.commit()
    reply = make_post_reply(post, author, 'a far reply')
    reply.instance_id = remote.id
    db.session.commit()
    client = app.test_client()
    login(client, viewer)
    token = csrf(app, client)
    return type('World', (), dict(app=app, client=client, token=token, viewer=viewer, author=author, remote=remote,
                                  community=community, domain=domain, post=post, reply=reply))


def _flashes(client):
    with client.session_transaction() as session:
        return [str(message) for _category, message in session.get('_flashes', [])]


def _block(w, path, current_url=None):
    """Block something as htmx does from the page `current_url`, and return the message shown."""
    headers = {'HX-Request': 'true'}
    if current_url:
        headers['HX-Current-Url'] = current_url
    response = w.client.post(path, data={'csrf_token': w.token}, headers=headers)
    assert response.status_code == 200
    return _flashes(w.client)[-1]


def _undo_form(message):
    """The action and CSRF token of the Undo form in a message."""
    form = re.search(r'<form method="post" action="([^"]+)" class="d-inline"><input type="hidden" name="csrf_token" '
                     r'value="([^"]+)"><button type="submit" class="btn btn-link p-0 align-baseline">Undo</button>'
                     r'</form>', message)
    assert form, message
    return unescape(form.group(1)), form.group(2)


CASES = {
    'author': ('/post/{post}/block_user', 'farauthor has been blocked.', '/u/farauthor@far.example/unblock',
               lambda w: UserBlock.query.filter_by(blocker_id=w.viewer.id, blocked_id=w.author.id).count()),
    'community': ('/post/{post}/block_community', 'Posts in {community} will be hidden.',
                  '/user/community/{community_id}/unblock',
                  lambda w: CommunityBlock.query.filter_by(user_id=w.viewer.id, community_id=w.community.id).count()),
    'domain': ('/post/{post}/block_domain', 'Posts linking to links.example will be hidden.',
               '/d/{domain_id}/unblock',
               lambda w: DomainBlock.query.filter_by(user_id=w.viewer.id, domain_id=w.domain.id).count()),
    'instance': ('/post/{post}/block_instance', 'Content from far.example will be hidden.',
                 '/instance/{instance_id}/unblock',
                 lambda w: InstanceBlock.query.filter_by(user_id=w.viewer.id, instance_id=w.remote.id).count()),
    'comment author': ('/post/{post}/comment/{reply}/block_user', 'farauthor has been blocked.',
                       '/u/farauthor@far.example/unblock',
                       lambda w: UserBlock.query.filter_by(blocker_id=w.viewer.id, blocked_id=w.author.id).count()),
    'comment instance': ('/post/{post}/comment/{reply}/block_instance', 'Content from far.example will be hidden.',
                         '/instance/{instance_id}/unblock',
                         lambda w: InstanceBlock.query.filter_by(user_id=w.viewer.id,
                                                                 instance_id=w.remote.id).count()),
}


def _fill(template, w):
    return template.format(post=w.post.id, reply=w.reply.id, community=w.community.display_name(),
                           community_id=w.community.id, domain_id=w.domain.id, instance_id=w.remote.id)


@pytest.mark.parametrize('case', list(CASES))
def test_the_confirmation_offers_an_undo_that_comes_back(world, case):
    path, words, unblock, count = CASES[case]
    here = PAGE + str(world.post.id)

    message = _block(world, _fill(path, world), current_url=here)

    assert message.startswith(_fill(words, world))
    action, token = _undo_form(message)
    assert urlsplit(action).path == _fill(unblock, world)
    assert parse_qs(urlsplit(action).query) == {'redirect': [here]}
    assert count(world) == 1

    undone = world.client.post(action, data={'csrf_token': token})

    assert undone.status_code == 302
    assert undone.headers['Location'] == here
    db.session.expire_all()
    assert count(world) == 0


def test_with_no_page_to_return_to_the_undo_has_no_redirect(world):
    message = _block(world, f'/post/{world.post.id}/block_community')

    action, token = _undo_form(message)
    assert action == f'/user/community/{world.community.id}/unblock'


def test_the_referrer_is_used_when_htmx_names_no_page(world):
    response = world.client.post(f'/post/{world.post.id}/block_domain', data={'csrf_token': world.token},
                                 headers={'Referer': PAGE + '9'})
    assert response.status_code == 302

    action, token = _undo_form(_flashes(world.client)[-1])
    assert parse_qs(urlsplit(action).query) == {'redirect': [PAGE + '9']}


def test_a_name_in_the_message_is_escaped(world):
    world.community.title = '<b>loud</b>'
    db.session.commit()

    message = _block(world, f'/post/{world.post.id}/block_community', current_url=PAGE + '1')

    assert '<b>loud</b>' not in message
    assert '&lt;b&gt;loud&lt;/b&gt;' in message


def test_an_undo_aimed_off_site_comes_back_to_the_domain_page(world):
    """`redirect` comes from the URL, so it must stay on this site."""
    _block(world, f'/post/{world.post.id}/block_domain', current_url=PAGE + '1')

    response = world.client.post(f'/d/{world.domain.id}/unblock?redirect=https://evil.example/',
                                 data={'csrf_token': world.token})

    assert response.status_code == 302
    assert response.headers['Location'] == f'/d/{world.domain.id}'
