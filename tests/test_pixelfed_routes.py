"""Pixelfed's own routes for its official app: its config and compose limits, explore's trending photos and hashtags,
an account by name, mutual followers and reports; and the answers for what PieFed has none of, such as collections and
Pixelfed's push relay. Stories are in tests/test_pixelfed_stories.py.
"""
import uuid
from datetime import datetime

from unittest.mock import patch

import pytest

from app import db
from app.constants import POST_TYPE_IMAGE, REPORT_TYPE_USER
from app.mastodon import ids
from app.models import File, Report, Tag, UserFollower
from app.oauth_server import tokens
from tests.factories import make_community, make_file, make_instance, make_post, make_post_reply, make_user
from tests import test_login_gate as gate_tests



@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Pixelfed', ['https://app.example/cb'], 'read write follow push', None)
    me, author = make_user(None, 'pfme', local=True), make_user(None, 'pfauthor', local=True)
    community = make_community('pfphotos')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow push')
    return {'me': me, 'author': author, 'community': community, 'client': app.test_client(),
            'headers': {'Authorization': f'Bearer {access}'}}


def _get(world, path, **query):
    return world['client'].get(path, headers=world['headers'], query_string=query)


def _photo(world, title='A photo', votes=1):
    """An image post by the author with this many upvotes."""
    picture = make_file(file_path=f'app/static/media/posts/aa/{uuid.uuid4().hex[:8]}.webp')
    post = make_post(world['community'], world['author'], ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex}',
                     title=title)
    post.type, post.image_id, post.up_votes, post.score = POST_TYPE_IMAGE, picture.id, votes, votes
    db.session.commit()
    return post


def test_the_v2_1_config_says_a_pixelfed_the_app_takes(world):
    """Pixelfed's app reads this before login and refuses a server whose version is below 0.14.4."""
    config = world['client'].get('/api/v2.1/config').get_json()
    assert config['version'] == '0.15.2' and config['oauth'] is True
    assert config['limits']['account']['max_bio_length'] == 1000
    assert config['limits']['media']['max_album_limit'] >= 1 and config['features']['video'] is True
    assert config['limits']['media']['image_size_limit'] == 10 * 1024 * 1024
    assert config['limits']['account']['max_avatar_size'] == 10 * 1024


def test_the_config_and_compose_limits(world):
    config = _get(world, '/api/v2/config').get_json()
    assert config['version'] == '0.15.2' and config['account']['max_bio_length'] == 1000
    assert config['uploader']['max_photo_size'] == config['account']['max_avatar_size'] == 10 * 1024
    assert config['uploader']['album_limit'] >= 1 and 'image/jpeg' in config['uploader']['mime_types']
    compose = _get(world, '/api/v1.1/compose/settings').get_json()
    assert compose['max_media_attachments'] >= 1 and compose['max_altext_length'] == 1500


@pytest.mark.parametrize('path,query', [('/api/v1.1/discover/posts/trending', {'range': 'daily'}),
                                        ('/api/v1.1/discover/posts/trending', {'range': 'yearly'}),
                                        ('/api/v1.1/discover/posts/trending', {'range': 'nonsense'}),
                                        ('/api/v1.1/discover/posts/network/trending', {})])
def test_trending_is_the_most_voted_photos_as_pixelfeds_statuses(world, path, query):
    _photo(world, 'Liked', votes=5)
    text = make_post(world['community'], world['author'], ap_id=f'https://test.piefed.local/post/{uuid.uuid4()}',
                     title='Words only')
    text.up_votes = 9
    db.session.commit()
    listed = _get(world, path, _pe=1, **query).get_json()
    assert [status['pf_type'] for status in listed] == ['photo']


@pytest.mark.parametrize('path', ['/api/v1.1/discover/accounts/popular',
                                  '/api/v1.2/discover/accounts/popular',  # the app itself reads v1.2
                                  '/api/v1.1/collections/self'])
def test_what_is_not_kept_here_is_an_empty_list(world, path):
    assert _get(world, path).get_json() == []


@pytest.mark.parametrize('path', ['/api/v1.1/discover/posts/hashtags', '/api/pixelfed/v1/discover/posts/hashtags'])
def test_the_trending_hashtags_are_the_weeks(world, path):
    """The hashtags come from app.reads.trends, which Mastodon's trends read too: the first twenty, as this reader may
    see them.
    """
    pie = Tag(name='pie', display_as='Pie')
    db.session.add(pie)
    db.session.commit()
    history = [{'day': '1', 'uses': '2', 'accounts': '2'}, {'day': '0', 'uses': '1', 'accounts': '1'}]
    with patch('app.mastodon.pixelfed.trends.tags', return_value=[(pie, history)]) as read:
        body = _get(world, path).get_json()
    assert read.call_args.args[0].id == world['me'].id and read.call_args.args[1:] == (0, 20)
    assert body == [{'id': pie.id, 'total': 3, 'name': '#Pie', 'hashtag': 'Pie', 'url': body[0]['url']}]
    assert body[0]['url'].endswith('/tag/pie')


def test_no_stories_and_no_pixelfed_push(world):
    assert _get(world, '/api/v1.2/stories/carousel').get_json() == {'nodes': []}
    assert _get(world, '/api/v1.1/nag/state').get_json() == {'active': False}
    assert _get(world, '/api/v1.1/push/state').status_code == 404
    pushed = world['client'].post('/api/v1.1/push/update', headers=world['headers'], json={})
    assert pushed.status_code == 404


@pytest.mark.parametrize('name', ['pfauthor', '@pfauthor', 'pfauthor@test.piefed.local'])
def test_an_account_by_its_name(world, name):
    assert _get(world, f'/api/v1.1/accounts/username/{name}').get_json()['username'] == 'pfauthor'


def test_nobody_by_that_name_is_an_empty_list(world):
    assert _get(world, '/api/v1.1/accounts/username/nobodyhere').get_json() == []


def test_mutual_followers_are_whom_i_follow_who_follow_them(world):
    friend, stranger = make_user(None, 'pffriend', local=True), make_user(None, 'pfstranger', local=True)
    for follower, followed in ((world['me'], friend), (friend, world['author']), (stranger, world['author'])):
        db.session.add(UserFollower(local_user_id=follower.id, remote_user_id=followed.id, is_inward=False,
                                    is_accepted=True))
    db.session.commit()
    mutuals = _get(world, f"/api/v1.1/accounts/mutuals/{world['author'].id}").get_json()
    assert [person['username'] for person in mutuals] == ['pffriend']
    assert _get(world, f'/api/v1.1/accounts/mutuals/{2 ** 31}').get_json() == []


def _report(world, **fields):
    return world['client'].post('/api/v1.1/report', headers=world['headers'], json=fields)


def test_a_post_is_reported_by_the_status_id_its_app_was_given(world):
    """The app knows a post only by the id this API gave its status (ids.status_id), not by the post's row."""
    post = _photo(world)
    response = _report(world, object_id=ids.status_id(post), object_type='post', report_type='sensitive')
    assert response.status_code == 200 and response.get_json()['code'] == 200
    [report] = Report.query.filter_by(reporter_id=world['me'].id, suspect_post_id=post.id).all()
    assert report.reasons == 'Sensitive content'


def test_a_comment_and_a_profile_are_reported(world):
    reply = make_post_reply(_photo(world), world['author'])
    assert _report(world, object_id=ids.status_id(reply), object_type='post', report_type='spam').status_code == 200
    assert Report.query.filter_by(reporter_id=world['me'].id, suspect_post_reply_id=reply.id).count() == 1
    profile = _report(world, object_id=str(world['author'].id), object_type='user', report_type='impersonation')
    assert profile.status_code == 200, profile.get_data(as_text=True)
    [report] = Report.query.filter_by(reporter_id=world['me'].id, type=REPORT_TYPE_USER).all()
    assert report.suspect_user_id == world['author'].id and report.reasons == 'Impersonation'


def test_reports_that_are_not_to_be_had(world, monkeypatch):
    assert _report(world, object_id=str(world['author'].id), object_type='story').status_code == 400
    assert _report(world, object_id='999999', object_type='post').status_code == 404
    assert _report(world, object_id='x', object_type='post').status_code == 404
    assert _report(world, object_id='999999999', object_type='user').status_code == 404
    assert _report(world, object_id='x', object_type='user').status_code == 404
    own = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/{uuid.uuid4()}')
    assert _report(world, object_id=ids.status_id(own), object_type='post').get_json()['error_code'] == \
        'ERROR_NO_SELF_REPORTS'
    assert _report(world, object_id=str(world['me'].id), object_type='user').get_json()['error_code'] == \
        'ERROR_NO_SELF_REPORTS'

    def refused(*_args, **_kwargs):
        raise Exception('Already reported')
    monkeypatch.setattr('app.mastodon.pixelfed.shared_post.report_post', refused)
    response = _report(world, object_id=ids.status_id(_photo(world)), object_type='post', report_type='spam')
    assert response.status_code == 400 and response.get_json()['error'] == 'Already reported'


def test_the_avatar_is_removed(world):
    picture = make_file(file_path='app/static/media/users/aa/avatar.webp')
    world['me'].avatar_id = picture.id
    db.session.commit()
    deleting = world['client'].delete('/api/v1.1/accounts/avatar', headers=world['headers'])
    assert deleting.status_code == 200 and deleting.get_json()['username'] == 'pfme'
    assert world['me'].avatar_id is None and db.session.get(File, picture.id) is None
    again = world['client'].delete('/api/v1.1/accounts/avatar', headers=world['headers'])
    assert again.status_code == 200


def test_writes_need_a_token(world):
    assert world['client'].post('/api/v1.1/report', json={}).status_code == 401
    assert world['client'].get('/api/v1.1/compose/settings').status_code == 401


def test_a_hidden_account_is_answered_as_nobody(world, monkeypatch):
    monkeypatch.setattr('app.mastodon.pixelfed.reads_users.refuse_hidden_person', lambda *_args: (_ for _ in ()).throw(
        Exception('hidden here')))
    assert _get(world, '/api/v1.1/accounts/username/pfauthor').get_json() == []


def test_the_app_reads_its_config_from_a_private_instance_before_it_signs_in(private, app):
    response = app.test_client().get('/api/v2.1/config')
    assert response.status_code == 200 and response.get_json()['version'] == '0.15.2'


def test_an_extended_account_says_whether_it_is_local(world):
    """Pixelfed's app badges an account "Remote" unless its `_pe=1` form says `local`; a remote one says when it was
    last fetched.
    """
    remote = make_user(make_instance('pixels.example'), 'pfremote')
    remote.ap_fetched_at = datetime(2026, 11, 1, 12, 0)
    db.session.commit()
    mine = _get(world, f"/api/v1/accounts/{world['author'].id}", _pe=1).get_json()
    theirs = _get(world, f'/api/v1/accounts/{remote.id}', _pe=1).get_json()
    assert (mine['local'], mine['last_fetched_at']) == (True, None)
    assert theirs['local'] is False and theirs['last_fetched_at'].startswith('2026-11-01T12:00')
    assert 'local' not in _get(world, f"/api/v1/accounts/{world['author'].id}").get_json()
    remote.ap_fetched_at = None  # never fetched again since it was made
    db.session.commit()
    assert _get(world, f'/api/v1/accounts/{remote.id}', _pe=1).get_json()['last_fetched_at'] is None
