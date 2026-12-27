"""A person's channels from PeerTube's app: made, edited and deleted as communities are on the web, their images, their
moderators other than the owner as read-only collaborators, their followers shown to their moderators alone, and the
list of channels, private ones left out.
"""
import io
from datetime import timedelta
from unittest.mock import patch

import pytest

from app import db
from app.constants import COMMUNITY_KIND_VIDEO_CHANNEL
from app.models import Community, CommunityMember, Language, Site, utcnow
from tests.factories import make_community, make_user
from tests.peertube_world import build, call, token_for


@pytest.fixture
def world(app, api_baseline):
    for code, name in [('en', 'English'), ('und', 'Undetermined')]:
        if Language.query.filter_by(code=code).first() is None:
            db.session.add(Language(code=code, name=name))
    built = build(app, 'ptch')
    for person in (built['person'], built['author']):
        person.created = utcnow() - timedelta(days=2)   # old enough to make a community
    db.session.add(CommunityMember(user_id=built['person'].id, community_id=built['community'].id, is_moderator=True,
                                   is_owner=True))
    db.session.commit()
    return built


def _create(world, **body):
    return call(world, 'post', '/api/v1/video-channels', json={'name': 'ptchnew', 'displayName': 'New one', **body})


def test_a_channel_is_made_as_a_video_community_owned_by_its_maker(world):
    response = _create(world, description='All about it', support='ignored')
    assert response.status_code == 200, response.get_data(as_text=True)
    made = db.session.get(Community, response.get_json()['videoChannel']['id'])
    assert made.name == 'ptchnew' and made.title == 'New one' and made.description == 'All about it'
    assert made.kind == COMMUNITY_KIND_VIDEO_CHANNEL and made.is_owner(world['person'])


@pytest.mark.parametrize('body', [{'name': ''}, {'displayName': ''}, {'name': 7}, {'displayName': 'x' * 121},
                                  {'description': 'x' * 1001}],
                         ids=['no-name', 'no-title', 'name-not-text', 'long-title', 'long-description'])
def test_a_channel_needs_a_name_and_a_title_within_limits(world, body):
    response = _create(world, **body)
    assert response.status_code == 400 and response.get_json()['code'] == 'invalid_request'


def test_making_a_channel_follows_the_web_rules(world):
    db.session.get(Site, 1).community_creation_admin_only = True
    db.session.commit()
    refused = _create(world)
    assert refused.status_code == 400 and 'restricted to admins' in refused.get_json()['detail']
    assert Community.query.filter_by(name='ptchnew').first() is None


def test_a_taken_name_is_refused(world):
    assert _create(world, name='ptch').status_code == 400


def test_a_channel_is_edited_by_its_moderators(world):
    path = f"/api/v1/video-channels/{world['community'].name}"
    assert call(world, 'put', path, json={'displayName': 'Renamed', 'description': 'New words',
                                          'support': 'x'}).status_code == 204
    community = db.session.get(Community, world['community'].id)
    assert community.title == 'Renamed' and community.description == 'New words'
    assert call(world, 'put', path, json={}).status_code == 204
    assert call(world, 'put', path, json={'displayName': '  '}).status_code == 400
    assert call(world, 'put', path, json={'description': 5}).status_code == 400
    stranger = call(world, 'put', path, headers=token_for(world['author']), json={'displayName': 'Mine'})
    assert stranger.status_code == 403
    assert call(world, 'put', '/api/v1/video-channels/nobodyhere', json={}).status_code == 404


def test_an_edit_the_shared_edit_refuses_is_a_400(world, monkeypatch):
    def refuse(*args, **kwargs):
        raise Exception('community_text_is_for_moderators')
    monkeypatch.setattr('app.peertube.channels.put_community', refuse)
    response = call(world, 'put', f"/api/v1/video-channels/{world['community'].name}", json={'displayName': 'x'})
    assert response.status_code == 400 and response.get_json()['detail'] == 'community_text_is_for_moderators'


def test_a_channel_is_deleted_by_its_owner_alone(world):
    community = make_community('ptchowned')
    db.session.add(CommunityMember(user_id=world['author'].id, community_id=community.id, is_moderator=True,
                                   is_owner=True))
    db.session.commit()
    assert call(world, 'delete', '/api/v1/video-channels/ptchowned').status_code == 403
    with patch('app.shared.community.task_selector'):
        assert call(world, 'delete', '/api/v1/video-channels/ptchowned',
                    headers=token_for(world['author'])).status_code == 204
    assert call(world, 'delete', '/api/v1/video-channels/nobodyhere').status_code == 404


def test_a_delete_the_shared_delete_refuses_otherwise_is_a_400(world, monkeypatch):
    def refuse(*args, **kwargs):
        raise Exception('Only local communities can be deleted')
    monkeypatch.setattr('app.peertube.channels.shared_community.delete_community', refuse)
    response = call(world, 'delete', f"/api/v1/video-channels/{world['community'].name}")
    assert response.status_code == 400 and 'local' in response.get_json()['detail']


@pytest.mark.parametrize('image, field, answer, column', [('avatar', 'avatarfile', 'avatars', 'icon_url'),
                                                          ('banner', 'bannerfile', 'banners', 'banner_url')])
def test_a_channels_images_are_set_and_removed(world, image, field, answer, column):
    path = f"/api/v1/video-channels/{world['community'].name}/{image}"
    with patch('app.peertube.channels.post_upload_image', return_value={'url': 'https://x.example/i.png'}), \
            patch('app.peertube.channels.put_community') as edited:
        response = call(world, 'post', f'{path}/pick', data={field: (io.BytesIO(b'png'), 'i.png')},
                        content_type='multipart/form-data')
        assert response.status_code == 200, response.get_data(as_text=True)
        assert isinstance(response.get_json()[answer], list)
        assert edited.call_args.args[1] == {'community_id': world['community'].id, column: 'https://x.example/i.png'}
        assert call(world, 'delete', path).status_code == 204
        assert edited.call_args.args[1] == {'community_id': world['community'].id, column: None}
    assert call(world, 'post', f'{path}/pick', data={}, content_type='multipart/form-data').status_code == 400
    stranger = call(world, 'delete', path, headers=token_for(world['author']))
    assert stranger.status_code == 403
    picked = call(world, 'post', f'{path}/pick', headers=token_for(world['author']),
                  data={field: (io.BytesIO(b'png'), 'i.png')}, content_type='multipart/form-data')
    assert picked.status_code == 403


def test_an_image_that_is_not_one_is_refused(world):
    def refuse(*args, **kwargs):
        raise Exception('Invalid image')
    with patch('app.peertube.channels.post_upload_image', refuse):
        response = call(world, 'post', f"/api/v1/video-channels/{world['community'].name}/avatar/pick",
                        data={'avatarfile': (io.BytesIO(b'no'), 'i.png')}, content_type='multipart/form-data')
    assert response.status_code == 400


def test_a_refused_image_edit_is_a_400(world, monkeypatch):
    def refuse(*args, **kwargs):
        raise Exception('icon_url must be an http:// or https:// url')
    monkeypatch.setattr('app.peertube.channels.put_community', refuse)
    with patch('app.peertube.channels.post_upload_image', return_value={'url': 'https://x.example/i.png'}):
        response = call(world, 'post', f"/api/v1/video-channels/{world['community'].name}/banner/pick",
                        data={'bannerfile': (io.BytesIO(b'png'), 'i.png')}, content_type='multipart/form-data')
    assert response.status_code == 400


def test_collaborators_are_the_moderators_but_the_owner(world):
    db.session.add(CommunityMember(user_id=world['author'].id, community_id=world['community'].id, is_moderator=True))
    gone = make_user(None, 'ptchgone', local=True)
    gone.deleted = True
    db.session.add(CommunityMember(user_id=gone.id, community_id=world['community'].id, is_moderator=True))
    db.session.commit()
    body = call(world, 'get', f"/api/v1/video-channels/{world['community'].name}/collaborators", headers=None)
    assert body.get_json()['total'] == 1
    collaborator = body.get_json()['data'][0]
    assert collaborator['id'] == world['author'].id and collaborator['state'] == {'id': 2, 'label': 'Accepted'}
    assert call(world, 'get', '/api/v1/video-channels/nobodyhere/collaborators').status_code == 404


def test_collaborators_are_appointed_on_the_web(world):
    base = f"/api/v1/video-channels/{world['community'].name}/collaborators"
    invited = call(world, 'post', f'{base}/invite', json={'accountHandle': 'ptchauthor'})
    assert invited.status_code == 403 and 'web' in invited.get_json()['detail']
    removed = call(world, 'delete', f"{base}/{world['author'].id}")
    assert removed.status_code == 403
    assert call(world, 'post', f'{base}/invite', headers=token_for(world['author'])).status_code == 403
    for answer in ('accept', 'reject'):
        assert call(world, 'post', f'{base}/1/{answer}').status_code == 404


def test_activities_are_none_and_the_moderators_own(world):
    path = f"/api/v1/video-channels/{world['community'].name}/activities"
    assert call(world, 'get', path).get_json() == {'total': 0, 'data': []}
    assert call(world, 'get', path, headers=token_for(world['author'])).status_code == 403


def test_followers_are_the_members_to_the_moderators_alone(world):
    db.session.add(CommunityMember(user_id=world['author'].id, community_id=world['community'].id))
    db.session.commit()
    path = f"/api/v1/video-channels/{world['community'].name}/followers"
    body = call(world, 'get', path).get_json()
    assert {row['follower']['id'] for row in body['data']} == {world['person'].id, world['author'].id}
    assert body['data'][0]['state'] == 'accepted'
    oldest = call(world, 'get', f'{path}?sort=createdAt').get_json()['data']
    assert [row['follower']['id'] for row in oldest] == [row['follower']['id'] for row in body['data']][::-1]
    assert call(world, 'get', path, headers=token_for(world['author'])).status_code == 403


def test_every_channel_is_listed_but_private_ones(world):
    secret = make_community('ptchsecret')
    secret.private = True
    db.session.commit()
    names = [row['name'] for row in call(world, 'get', '/api/v1/video-channels?count=100', headers=None)
             .get_json()['data']]
    assert world['community'].name in names and 'ptchsecret' not in names
    newest = call(world, 'get', '/api/v1/video-channels?sort=-createdAt&count=1', headers=None).get_json()
    assert newest['total'] == len(names)
