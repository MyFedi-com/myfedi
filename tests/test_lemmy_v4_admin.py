"""An admin's part of Lemmy 1.0's API: admins, purging, registration applications, the accounts list, the federation's
block and allow lists and the custom emoji. Each needs the permission its web page needs, and answers in
lemmy-js-client 1.0's type. What PieFed does not have (taglines, OAuth providers) is empty or refused.
"""
import uuid
from unittest.mock import patch

import pytest

from app import db
from app.models import AllowedInstances, BannedInstances, CommunityDeletion, Emoji, ModLog, Post, PostReply, \
    RoleGrant, User, UserRegistration
from tests.factories import admin_role, grant_permission, make_admin, make_community, make_post, make_post_reply, \
    make_user
from tests.lemmy_v4_client import bearer, call, refused


@pytest.fixture
def world(lemmy_v4):
    """The shared world with an admin, whose headers are the default, and an ordinary person (`theirs`)."""
    admin_role()
    admin = make_admin(make_user(None, 'lemmyfouradmin', local=True))
    person = make_user(None, 'lemmyfourperson', local=True)
    return {**lemmy_v4, 'admin': admin, 'person': person, 'headers': bearer(admin), 'theirs': bearer(person)}


@pytest.fixture
def applied(world):
    """The world with a registration application waiting."""
    applicant = make_user(None, 'lemmyfourapplicant', local=True)
    registration = UserRegistration(user_id=applicant.id, answer='Let me in', status=0)
    db.session.add(registration)
    db.session.commit()
    return {**world, 'applicant': applicant, 'registration': registration}


def test_an_admin_lists_and_reads_the_applications(applied):
    model = 'PagedResponse<RegistrationApplicationView>'
    listed = call(applied, 'get', '/admin/registration_application/list', {'unread_only': 'true'}, model)
    assert [view['registration_application']['id'] for view in listed['items']] == [applied['registration'].id]
    assert listed['items'][0]['creator']['id'] == applied['applicant'].id and 'next_page' not in listed
    full = call(applied, 'get', '/admin/registration_application/list', {'limit': '1'}, model)
    assert full['next_page'] == '2'
    one = call(applied, 'get', '/admin/registration_application', {'person_id': applied['applicant'].id},
               'RegistrationApplicationResponse')
    assert one['registration_application']['creator_local_user']['id'] == applied['applicant'].id
    assert refused(applied, 'get', '/admin/registration_application', {'person_id': 'x'}, status=404) == \
        'not_found'
    assert refused(applied, 'get', '/admin/registration_application', {'person_id': applied['applicant'].id},
                   headers=applied['theirs']) == 'not_an_admin'


def test_an_application_is_approved_or_denied(applied):
    with patch('app.shared.registration.send_registration_approved_email'), \
            patch('app.shared.registration.finalize_user_setup'):
        body = call(applied, 'put', '/admin/registration_application/approve',
                    {'id': applied['registration'].id, 'approve': True}, 'RegistrationApplicationResponse')
    assert body['registration_application']['admin']['id'] == applied['admin'].id
    other = make_user(None, 'lemmyfourdenied', local=True)
    registration = UserRegistration(user_id=other.id, answer='Me too', status=0)
    db.session.add(registration)
    db.session.commit()
    other_id = other.id
    body = call(applied, 'put', '/admin/registration_application/approve',
                {'id': registration.id, 'approve': False, 'deny_reason': 'No'}, 'RegistrationApplicationResponse')
    assert body['registration_application']['registration_application']['deny_reason'] == 'No'
    assert db.session.get(User, other_id) is None
    assert refused(applied, 'put', '/admin/registration_application/approve', {'id': 999999, 'approve': True},
                   status=404) == 'not_found'


def test_an_admin_adds_and_removes_an_admin(world):
    added = call(world, 'post', '/admin/add', {'person_id': world['person'].id, 'added': True}, 'AddAdminResponse')
    assert world['person'].id in [view['person']['id'] for view in added['admins']]
    removed = call(world, 'post', '/admin/add', {'person_id': world['person'].id, 'added': False},
                   'AddAdminResponse')
    assert world['person'].id not in [view['person']['id'] for view in removed['admins']]
    assert refused(world, 'post', '/admin/add', {'person_id': world['admin'].id, 'added': True},
                   headers=world['theirs']) == 'not_an_admin'
    assert RoleGrant.query.filter_by(user_id=world['person'].id).count() == 0


@pytest.fixture
def content(world):
    """The world with a post and one comment to purge, by someone else."""
    author = make_user(None, 'lemmyfourpurged', local=True)
    community = make_community('lemmyfourpurged')
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    reply = make_post_reply(post, author, body='a comment')
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return {**world, 'author': author, 'community': community, 'post': post, 'reply': reply}


def test_an_admin_purges(content):
    post_id, reply_id = content['post'].id, content['reply'].id
    content['reply'].deleted = True
    content['post'].deleted = True
    db.session.commit()
    call(content, 'post', '/admin/purge/comment', {'comment_id': reply_id, 'reason': 'x'})
    assert db.session.get(PostReply, reply_id) is None
    call(content, 'post', '/admin/purge/post', {'post_id': post_id, 'reason': 'x'})
    assert db.session.get(Post, post_id) is None
    call(content, 'post', '/admin/purge/community', {'community_id': content['community'].id, 'reason': 'Spam'})
    assert db.session.get(CommunityDeletion, content['community'].id) is not None
    with patch('app.admin.routes.admin_user_delete_task'):
        call(content, 'post', '/admin/purge/person', {'person_id': content['author'].id, 'reason': 'Spam'})
    assert content['author'].banned is True
    assert refused(content, 'post', '/admin/purge/person', {'person_id': 1, 'reason': 'x'}) == 'not_an_admin'


def test_the_accounts_list(world):
    world['person'].banned = True
    db.session.commit()
    model = 'PagedResponse<LocalUserView>'
    listed = call(world, 'get', '/admin/users', {}, model)
    names = [view['person']['name'] for view in listed['items']]
    assert 'lemmyfourperson' in names and 'lemmyfouradmin' in names
    banned = call(world, 'get', '/admin/users', {'banned_only': 'true'}, model)
    assert world['person'].id in [view['person']['id'] for view in banned['items']]
    assert all(view['banned'] for view in banned['items'])
    oldest = call(world, 'get', '/admin/users', {'sort': 'old', 'limit': '1'}, model)
    assert len(oldest['items']) == 1 and oldest['next_page'] == '2'
    assert refused(world, 'get', '/admin/users', {'sort': 'sideways'}) == 'invalid_request'
    stranger = make_user(None, 'lemmyfourstranger', local=True)
    assert refused(world, 'get', '/admin/users', headers=bearer(stranger)) == 'not_an_admin'
    holder = make_user(None, 'lemmyfourholder', local=True)
    grant_permission(holder, 'administer all users')
    assert call(world, 'get', '/admin/users', {'banned_only': 'true'}, model, headers=bearer(holder))['items']


def test_the_federation_lists(world):
    call(world, 'post', '/admin/instance/block', {'instance': 'Bad.Example', 'block': True, 'reason': 'Spam'})
    row = BannedInstances.query.filter_by(domain='bad.example').one()
    assert row.reason == 'Spam' and ModLog.query.filter_by(action='defederate').count() == 1
    call(world, 'post', '/admin/instance/block', {'instance': 'other.example', 'block': True, 'reason': ''})
    call(world, 'post', '/admin/instance/block', {'instance': 'bad.example', 'block': False, 'reason': ''})
    assert [row.domain for row in BannedInstances.query] == ['other.example']
    assert refused(world, 'post', '/admin/instance/block', {'instance': 'x.example', 'block': True, 'reason': '',
                                                            'expires_at': 4102444800}) == 'not_supported'
    call(world, 'post', '/admin/instance/allow', {'instance': 'good.example', 'allow': True, 'reason': 'Friends'})
    call(world, 'post', '/admin/instance/allow', {'instance': 'fine.example', 'allow': True, 'reason': ''})
    call(world, 'post', '/admin/instance/allow', {'instance': 'fine.example', 'allow': False, 'reason': ''})
    assert [row.domain for row in AllowedInstances.query] == ['good.example']
    for body in ({'instance': '', 'block': True}, {'instance': 'a.example', 'block': 'yes'},
                 {'instance': 3, 'block': True}):
        assert refused(world, 'post', '/admin/instance/block', body) == 'invalid_request'
    assert refused(world, 'post', '/admin/instance/allow', {'instance': 'a.example', 'allow': True},
                   headers=world['theirs']) == 'not_an_admin'


def test_what_piefed_has_no_such_thing_for(world):
    assert call(world, 'get', '/admin/tagline/list', {}, 'PagedResponse<Tagline>') == {'items': []}
    for method, path in (('post', '/admin/tagline'), ('put', '/admin/tagline'), ('delete', '/admin/tagline'),
                         ('post', '/oauth_provider'), ('put', '/oauth_provider'), ('delete', '/oauth_provider'),
                         ('post', '/oauth/authenticate')):
        assert refused(world, method, path, {}) == 'not_supported'


def test_a_holder_of_instance_settings_makes_lists_edits_and_deletes_an_emoji(world):
    holder = make_user(None, 'lemmyfouremoji', local=True)
    grant_permission(holder, 'change instance settings')
    made = call(world, 'post', '/custom_emoji', {'shortcode': 'party', 'image_url': 'https://example.test/p.png',
                                                 'alt_text': 'a party', 'category': 'fun',
                                                 'keywords': ['party', 'yay']}, 'CustomEmojiResponse',
                headers=bearer(holder))
    emoji = db.session.get(Emoji, made['custom_emoji']['custom_emoji']['id'])
    assert (emoji.token, emoji.aliases) == (':party:', 'party yay')
    edited = call(world, 'put', '/custom_emoji', {'id': emoji.id, 'category': 'more'}, 'CustomEmojiResponse',
                  headers=bearer(holder))
    assert edited['custom_emoji']['custom_emoji']['category'] == 'more' and emoji.aliases == 'party yay'
    listed = call(world, 'get', '/custom_emoji/list', {}, 'ListCustomEmojisResponse')
    assert [view['custom_emoji']['shortcode'] for view in listed['custom_emojis']] == ['party']
    assert call(world, 'get', '/custom_emoji/list', {'category': 'MORE'}, 'ListCustomEmojisResponse') == listed
    assert call(world, 'get', '/custom_emoji/list', {'category': 'fun'}, 'ListCustomEmojisResponse') == \
        {'custom_emojis': []}
    call(world, 'delete', '/custom_emoji', {'id': emoji.id}, headers=bearer(holder))
    assert db.session.get(Emoji, emoji.id) is None
    assert refused(world, 'delete', '/custom_emoji', {'id': emoji.id}, headers=bearer(holder), status=404) == \
        'not_found'
    assert refused(world, 'post', '/custom_emoji', {'shortcode': 'x', 'image_url': 'u', 'category': 'c'},
                   headers=world['theirs']) == 'not_an_admin'
