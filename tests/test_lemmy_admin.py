"""An admin's part of Lemmy's API: registration applications, admins, purging, every upload and the custom emoji. Each
needs the permission its web page needs, and answers in Lemmy 0.19.11's model.
"""
import uuid
from unittest.mock import patch

import pytest

from app import cache, db
from app.models import CommunityDeletion, Emoji, File, Post, PostReply, RoleGrant, User, UserRegistration, user_file
from tests import lemmy_app_contract as contract
from tests.factories import admin_role, grant_permission, make_admin, make_community, make_post, make_post_reply, \
    make_user


def _bearer(user) -> dict:
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """An admin, whose headers are the default, and an ordinary person (`theirs`)."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    admin_role()
    admin = make_admin(make_user(None, 'lemmyadmin', local=True))
    person = make_user(None, 'lemmyperson', local=True)
    return {'admin': admin, 'person': person, 'client': app.test_client(), 'headers': _bearer(admin),
            'theirs': _bearer(person)}


def _call(world, method, path, body=None, model=None, headers=None, query=None):
    """Make a request that must work, check the answer against Lemmy's `model`, and return its JSON."""
    kwargs = {'json': body} if method != 'get' else {'query_string': query or {}}
    response = getattr(world['client'], method)(path, headers=world['headers'] if headers is None else headers,
                                                **kwargs)
    assert response.status_code == 200, response.get_data(as_text=True)
    if model:
        assert (found := contract.problems(response.get_json(), model)) == [], found
    return response.get_json()


def _refused(world, method, path, body=None, headers=None, query=None):
    """Make a request that must be refused, and return the error it names."""
    kwargs = {'json': body} if method != 'get' else {'query_string': query or {}}
    response = getattr(world['client'], method)(path, headers=world['headers'] if headers is None else headers,
                                                **kwargs)
    assert response.status_code in (400, 401, 403, 404), response.get_data(as_text=True)
    return response.get_json()['error']


@pytest.fixture
def applied(world):
    """The world with a registration application waiting."""
    applicant = make_user(None, 'lemmyapplicant', local=True)
    registration = UserRegistration(user_id=applicant.id, answer='Let me in', status=0)
    db.session.add(registration)
    db.session.commit()
    return {**world, 'applicant': applicant, 'registration': registration}


def test_an_admin_counts_lists_and_reads_the_applications(applied):
    assert _call(applied, 'get', '/api/v3/admin/registration_application/count',
                 model='GetUnreadRegistrationApplicationCountResponse') == {'registration_applications': 1}
    listed = _call(applied, 'get', '/api/v3/admin/registration_application/list', query={'unread_only': 'true'},
                   model='ListRegistrationApplicationsResponse')
    views = listed['registration_applications']
    assert [view['registration_application']['id'] for view in views] == [applied['registration'].id]
    assert views[0]['creator']['id'] == applied['applicant'].id and views[0]['registration_application'][
        'answer'] == 'Let me in'
    one = _call(applied, 'get', '/api/v3/admin/registration_application', query={'person_id': applied['applicant'].id},
                model='RegistrationApplicationResponse')
    assert one['registration_application']['creator_local_user']['id'] == applied['applicant'].id


def test_someone_who_approves_nothing_sees_no_application(applied):
    assert _call(applied, 'get', '/api/v3/admin/registration_application/count', headers=applied['theirs']) == \
        {'registration_applications': 0}
    assert _refused(applied, 'get', '/api/v3/admin/registration_application/list', headers=applied['theirs'])
    assert _refused(applied, 'get', '/api/v3/admin/registration_application', headers=applied['theirs'],
                    query={'person_id': applied['applicant'].id}) == 'not_an_admin'
    assert _refused(applied, 'get', '/api/v3/admin/registration_application', query={'person_id': 'x'}) == \
        'couldnt_find_registration_application'


def test_an_application_is_approved(applied):
    with patch('app.shared.registration.send_registration_approved_email'), \
            patch('app.shared.registration.finalize_user_setup'):
        body = _call(applied, 'put', '/api/v3/admin/registration_application/approve',
                     {'id': applied['registration'].id, 'approve': True}, 'RegistrationApplicationResponse')
    assert body['registration_application']['registration_application']['admin_id'] == applied['admin'].id
    assert body['registration_application']['admin']['id'] == applied['admin'].id
    assert db.session.get(UserRegistration, applied['registration'].id).status == 1


def test_an_application_is_denied_and_the_account_goes(applied):
    applicant_id = applied['applicant'].id
    body = _call(applied, 'put', '/api/v3/admin/registration_application/approve',
                 {'id': applied['registration'].id, 'approve': False, 'deny_reason': 'No'},
                 'RegistrationApplicationResponse')
    assert body['registration_application']['registration_application']['deny_reason'] == 'No'
    assert db.session.get(User, applicant_id) is None


@pytest.mark.parametrize('body,error', [({'id': 999999, 'approve': True}, 'couldnt_find_registration_application'),
                                        ({'id': 'x', 'approve': True}, 'invalid_request')])
def test_an_approval_that_names_nothing_is_refused(applied, body, error):
    assert _refused(applied, 'put', '/api/v3/admin/registration_application/approve', body) == error


def test_only_an_approver_approves(applied):
    assert _refused(applied, 'put', '/api/v3/admin/registration_application/approve',
                    {'id': applied['registration'].id, 'approve': False}, applied['theirs'])
    assert db.session.get(User, applied['applicant'].id) is not None
    assert _refused(applied, 'put', '/api/v3/admin/registration_application/approve',
                    {'id': applied['registration'].id})


def test_an_admin_adds_and_removes_an_admin(world):
    added = _call(world, 'post', '/api/v3/admin/add', {'person_id': world['person'].id, 'added': True},
                  'AddAdminResponse')
    assert world['person'].id in [view['person']['id'] for view in added['admins']]
    assert _refused(world, 'post', '/api/v3/admin/add', {'person_id': world['person'].id, 'added': True}) == \
        'couldnt_update_user'
    removed = _call(world, 'post', '/api/v3/admin/add', {'person_id': world['person'].id, 'added': False},
                    'AddAdminResponse')
    assert world['person'].id not in [view['person']['id'] for view in removed['admins']]
    assert _refused(world, 'post', '/api/v3/admin/add', {'person_id': world['person'].id, 'added': False}) == \
        'couldnt_update_user'


@pytest.mark.parametrize('body,error,theirs', [({'added': True}, 'not_an_admin', True),
                                               ({'added': 'yes'}, 'invalid_request', False),
                                               ({'person_id': 'x', 'added': True}, 'invalid_request', False)])
def test_only_an_admin_adds_an_admin(world, body, error, theirs):
    body = {'person_id': world['person'].id, **body}
    assert _refused(world, 'post', '/api/v3/admin/add', body, world['theirs'] if theirs else None) == error
    assert RoleGrant.query.filter_by(user_id=world['person'].id).count() == 0


def test_an_admin_purges_a_person(world):
    with patch('app.admin.routes.admin_user_delete_task') as task:
        assert _call(world, 'post', '/api/v3/admin/purge/person', {'person_id': world['person'].id,
                                                                   'reason': 'Spam'}) == {'success': True}
    assert world['person'].banned is True and world['person'].deleted_by == world['admin'].id
    assert task.delay.call_args.args == (world['person'].id, world['admin'].id)


def test_the_first_account_and_an_admin_are_not_purged_by_just_anyone(world, api_baseline):
    assert _refused(world, 'post', '/api/v3/admin/purge/person', {'person_id': 1}) == 'not_an_admin'
    assert _refused(world, 'post', '/api/v3/admin/purge/person', {'person_id': world['admin'].id},
                    world['theirs']) == 'not_an_admin'
    assert world['admin'].banned is False and api_baseline.user1.banned is False


@pytest.fixture
def content(world):
    """The world with a post and one comment to purge, by someone else."""
    author = make_user(None, 'lemmypurged', local=True)
    community = make_community('lemmypurged')
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    reply = make_post_reply(post, author, body='a comment')
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return {**world, 'author': author, 'community': community, 'post': post, 'reply': reply}


def test_an_admin_purges_a_deleted_comment_then_its_post(content):
    post_id, reply_id = content['post'].id, content['reply'].id
    assert _refused(content, 'post', '/api/v3/admin/purge/comment', {'comment_id': reply_id}) == \
        'couldnt_update_comment'
    content['reply'].deleted = True
    db.session.commit()
    assert _refused(content, 'post', '/api/v3/admin/purge/comment', {'comment_id': reply_id},
                    content['theirs']) == 'not_a_mod_or_admin'
    assert _call(content, 'post', '/api/v3/admin/purge/comment', {'comment_id': reply_id}) == {'success': True}
    assert db.session.get(PostReply, reply_id) is None
    assert _refused(content, 'post', '/api/v3/admin/purge/post', {'post_id': post_id}) == 'couldnt_update_post'
    content['post'].deleted = True
    db.session.commit()
    assert _refused(content, 'post', '/api/v3/admin/purge/post', {'post_id': post_id},
                    content['theirs']) == 'not_a_mod_or_admin'
    assert _call(content, 'post', '/api/v3/admin/purge/post', {'post_id': post_id}) == {'success': True}
    assert db.session.get(Post, post_id) is None


def test_a_comment_with_replies_is_not_purged(content):
    answer = make_post_reply(content['post'], content['author'], body='an answer')
    answer.parent_id, answer.path, answer.depth = content['reply'].id, [0, content['reply'].id, answer.id], 1
    content['reply'].child_count, content['reply'].deleted = 1, True
    db.session.commit()
    assert _refused(content, 'post', '/api/v3/admin/purge/comment', {'comment_id': content['reply'].id}) == \
        'couldnt_update_comment'
    assert db.session.get(PostReply, content['reply'].id) is not None


def test_an_admin_purges_a_community_after_the_grace_period(content):
    community = content['community']
    assert _refused(content, 'post', '/api/v3/admin/purge/community', {'community_id': community.id},
                    content['theirs']) == 'not_an_admin'
    assert _call(content, 'post', '/api/v3/admin/purge/community', {'community_id': community.id,
                                                                    'reason': 'Spam'}) == {'success': True}
    assert community.banned is True and db.session.get(CommunityDeletion, community.id) is not None


def test_an_admin_lists_every_upload(world):
    stored = File(file_name='dog.png', source_url='https://test.piefed.local/static/media/dog.png')
    unnamed = File(file_name='lost.png', source_url=None)
    db.session.add_all([stored, unnamed])
    db.session.commit()
    for file in (stored, unnamed):
        db.session.execute(user_file.insert().values(user_id=world['person'].id, file_id=file.id))
    db.session.commit()
    body = _call(world, 'get', '/api/v3/admin/list_all_media', model='ListMediaResponse', query={'page': 1})
    assert [image['person']['id'] for image in body['images']] == [world['person'].id]
    assert _call(world, 'get', '/api/v3/admin/list_all_media', query={'page': 'x'})['images']
    assert _call(world, 'get', '/api/v3/admin/list_all_media', query={'page': 2})['images'] == []
    assert _refused(world, 'get', '/api/v3/admin/list_all_media', headers=world['theirs']) == 'not_an_admin'


def test_a_holder_of_instance_settings_makes_edits_and_deletes_an_emoji(world):
    holder = make_user(None, 'lemmyemoji', local=True)
    grant_permission(holder, 'change instance settings')
    made = _call(world, 'post', '/api/v3/custom_emoji', {'shortcode': 'party', 'image_url': 'https://example.com/p.png',
                                                         'alt_text': 'a party', 'category': 'fun',
                                                         'keywords': ['party', 'yay']}, 'CustomEmojiResponse',
                 _bearer(holder))
    emoji = db.session.get(Emoji, made['custom_emoji']['custom_emoji']['id'])
    assert (emoji.token, emoji.aliases, emoji.category) == (':party:', 'party yay', 'fun')
    assert [keyword['keyword'] for keyword in made['custom_emoji']['keywords']] == ['party', 'yay']
    edited = _call(world, 'put', '/api/v3/custom_emoji', {'id': emoji.id, 'image_url': 'https://example.com/q.png',
                                                          'alt_text': 'x', 'category': 'more', 'keywords': []},
                   'CustomEmojiResponse', _bearer(holder))
    assert edited['custom_emoji']['custom_emoji']['shortcode'] == 'party' and emoji.category == 'more'
    assert emoji.url == 'https://example.com/q.png' and emoji.aliases == ''
    assert _call(world, 'post', '/api/v3/custom_emoji/delete', {'id': emoji.id}, headers=_bearer(holder)) == \
        {'success': True}
    assert db.session.get(Emoji, emoji.id) is None
    assert _refused(world, 'post', '/api/v3/custom_emoji/delete', {'id': emoji.id}, _bearer(holder)) == 'not_found'


@pytest.mark.parametrize('body', [{'image_url': 'https://example.com/p.png', 'category': 'fun'},
                                  {'shortcode': '::', 'image_url': 'u', 'category': 'fun'},
                                  {'shortcode': 'x', 'image_url': 'u', 'category': ' '},
                                  {'shortcode': 'x', 'category': 'fun'},
                                  {'shortcode': 'x', 'image_url': 'u', 'category': 'fun', 'keywords': 'a'},
                                  {'shortcode': 'x', 'image_url': 'u', 'category': 'fun', 'keywords': [1]},
                                  {'shortcode': 'x' * 30, 'image_url': 'u', 'category': 'fun'},
                                  {'shortcode': 'x', 'image_url': 'u', 'category': 'c' * 21}])
def test_an_emoji_the_emoji_page_would_refuse_is_refused(world, body):
    assert _refused(world, 'post', '/api/v3/custom_emoji', body) == 'invalid_request'
    assert Emoji.query.count() == 0


def test_only_a_holder_of_instance_settings_changes_an_emoji(world):
    body = {'shortcode': 'party', 'image_url': 'u', 'category': 'fun'}
    assert _refused(world, 'post', '/api/v3/custom_emoji', body, world['theirs']) == 'not_an_admin'
    assert _refused(world, 'put', '/api/v3/custom_emoji', {**body, 'id': 1}, world['theirs']) == 'not_an_admin'
    assert _refused(world, 'post', '/api/v3/custom_emoji/delete', {'id': 1}, world['theirs']) == 'not_an_admin'
    assert _refused(world, 'post', '/api/v3/custom_emoji', body, {}) == 'incorrect_login'
