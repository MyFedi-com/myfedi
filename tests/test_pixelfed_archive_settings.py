"""Pixelfed's archive, and its app and web settings, mapped onto what PieFed has.

Archiving a post is its author's own delete, which PieFed keeps restorable; the archive lists the posts so deleted,
and unarchiving is the author's restore. The app's settings carry the one PieFed keeps (`media.always_show_cw`, the
NSFW filter's Show). A setting PieFed does not keep is accepted and left at Pixelfed's default.
"""
import uuid
from unittest.mock import patch

import pytest

from app import db
from app.mastodon import ids
from app.models import Post, User, utcnow
from app.oauth_server import tokens
from app.shared import post as shared_post
from app.utils import Authorised
from app.constants import SRC_API
from tests.factories import make_community, make_post, make_post_reply, make_user

SCOPES = 'read write'
PREFIXES = ['/api/v1.1', '/api/pixelfed/v1']


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Pixelfed', ['https://app.example/cb'], SCOPES, None)
    me, other = make_user(None, 'pfame', local=True), make_user(None, 'pfaother', local=True)
    community = make_community('pfaphotos')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, SCOPES)
    reader, _refresh = tokens.issue_token(registered, me, 'read')
    return {'me': me, 'other': other, 'community': community, 'client': app.test_client(),
            'headers': {'Authorization': f'Bearer {access}'}, 'read_only': {'Authorization': f'Bearer {reader}'}}


def _call(world, method, path, headers=None, **kwargs):
    return getattr(world['client'], method)(path, headers=headers or world['headers'], **kwargs)


def _post(world, author=None):
    return make_post(world['community'], author or world['me'], ap_id=f'https://piefed.example/post/{uuid.uuid4().hex}')


def _fresh(model, row_id):
    """The row as the database has it now, not as the session cached it."""
    db.session.expire_all()
    return db.session.get(model, row_id)


@pytest.mark.parametrize('prefix', PREFIXES)
def test_archiving_is_the_authors_restorable_delete_and_unarchiving_restores(world, prefix):
    post = _post(world)
    status = ids.status_id(post)
    assert _call(world, 'post', f'{prefix}/archive/add/{status}').get_json() == [200]
    archived = _fresh(Post, post.id)
    assert archived.deleted and archived.deleted_by == world['me'].id
    assert _call(world, 'get', f'/api/v1/statuses/{status}').status_code == 404   # gone for everyone else
    listed = _call(world, 'get', f'{prefix}/archive/list').get_json()
    assert [entry['id'] for entry in listed['data']] == [status]
    assert listed['meta']['per_page'] == 10 and listed['links']['next'] is None
    assert _call(world, 'post', f'{prefix}/archive/add/{status}').get_json() == [200]   # once is enough
    assert _call(world, 'post', f'{prefix}/archive/remove/{status}').get_json() == [200]
    assert not _fresh(Post, post.id).deleted
    assert _call(world, 'get', f'{prefix}/archive/list').get_json()['data'] == []
    assert _call(world, 'post', f'{prefix}/archive/remove/{status}').get_json() == [200]  # not archived: nothing to do


def test_only_ones_own_post_is_archived(world):
    theirs = _post(world, world['other'])
    comment = make_post_reply(_post(world), world['me'])
    for target in (theirs, comment):
        assert _call(world, 'post', f'/api/v1.1/archive/add/{ids.status_id(target)}').status_code == 404
    assert not _fresh(Post, theirs.id).deleted
    for raw in ('999999999999', 'nonsense'):
        assert _call(world, 'post', f'/api/v1.1/archive/add/{raw}').status_code == 404
        assert _call(world, 'post', f'/api/v1.1/archive/remove/{raw}').status_code == 404


def test_a_post_its_moderators_removed_is_neither_listed_nor_restored(world):
    """An author must not undo a moderator's removal, here as on the web."""
    post = _post(world)
    post.deleted, post.deleted_by = True, world['other'].id
    db.session.commit()
    status = ids.status_id(post)
    assert _call(world, 'get', '/api/v1.1/archive/list').get_json()['data'] == []
    assert _call(world, 'post', f'/api/v1.1/archive/remove/{status}').status_code == 404
    assert _fresh(Post, post.id).deleted


def test_a_post_hidden_from_the_whole_site_is_not_archived_listed_or_restored(world):
    """Site-hidden is hidden from its author too, so the archive answers as if there were no such post."""
    post = _post(world)
    post.site_hidden_at = utcnow()
    db.session.commit()
    status = ids.status_id(post)
    assert _call(world, 'post', f'/api/v1.1/archive/add/{status}').status_code == 404
    post = _fresh(Post, post.id)
    post.deleted, post.deleted_by = True, world['me'].id
    db.session.commit()
    assert _call(world, 'get', '/api/v1.1/archive/list').get_json()['data'] == []
    assert _call(world, 'post', f'/api/v1.1/archive/remove/{status}').status_code == 404
    assert _fresh(Post, post.id).deleted


def test_another_persons_deleted_post_is_not_in_ones_archive(world):
    theirs = _post(world, world['other'])
    shared_post.delete_post(theirs.id, False, SRC_API, Authorised(world['other']))
    assert _call(world, 'get', '/api/v1.1/archive/list').get_json()['data'] == []
    assert _call(world, 'post', f'/api/v1.1/archive/remove/{ids.status_id(theirs)}').status_code == 404


def test_the_archive_pages_by_position(world, monkeypatch):
    monkeypatch.setattr('app.mastodon.pixelfed_own.ARCHIVE_PAGE', 1)
    first_post, second_post = _post(world), _post(world)
    for post in (first_post, second_post):
        assert _call(world, 'post', f'/api/v1.1/archive/add/{ids.status_id(post)}').status_code == 200
    first = _call(world, 'get', '/api/v1.1/archive/list').get_json()
    assert [entry['id'] for entry in first['data']] == [ids.status_id(second_post)]
    cursor = first['meta']['next_cursor']
    assert first['links']['next'].endswith(f'cursor={cursor}')
    second = _call(world, 'get', f'/api/v1.1/archive/list?cursor={cursor}').get_json()
    assert [entry['id'] for entry in second['data']] == [ids.status_id(first_post)]
    assert second['meta']['next_cursor'] is None
    assert _call(world, 'get', '/api/v1.1/archive/list?cursor=abc').status_code == 400


def test_archiving_needs_write_and_listing_read(world):
    post = _post(world)
    status = ids.status_id(post)
    assert _call(world, 'post', f'/api/v1.1/archive/add/{status}', headers=world['read_only']).status_code == 403
    assert _call(world, 'get', '/api/v1.1/archive/list', headers=world['read_only']).status_code == 200
    assert world['client'].get('/api/v1.1/archive/list').status_code == 401


def test_a_refused_delete_or_restore_is_answered_not_raised(world):
    post = _post(world)
    status = ids.status_id(post)
    with patch('app.mastodon.pixelfed_own.shared_post.delete_post', side_effect=Exception('Does not have permission')):
        assert _call(world, 'post', f'/api/v1.1/archive/add/{status}').status_code == 422
    _call(world, 'post', f'/api/v1.1/archive/add/{status}')
    with patch('app.mastodon.pixelfed_own.shared_post.restore_post', side_effect=Exception('Does not have permission')):
        assert _call(world, 'post', f'/api/v1.1/archive/remove/{status}').status_code == 422


DEFAULTS = {'timelines': {'show_public': False, 'show_network': False, 'hide_likes_shares': False},
            'media': {'hide_public_behind_cw': True, 'always_show_cw': False, 'show_alt_text': False},
            'appearance': {'links_use_in_app_browser': True, 'theme': 'system'}}


def _settings(**media):
    """A full settings body at Pixelfed's defaults, with `media` changes."""
    common = {name: dict(values) for name, values in DEFAULTS.items()}
    common['media'].update(media)
    return common


def test_the_app_settings_are_pixelfeds_defaults_with_the_nsfw_filter(world):
    body = _call(world, 'get', '/api/pixelfed/v1/app/settings').get_json()
    assert body == {'id': str(world['me'].id), 'username': 'pfame', 'updated_at': None, 'common': DEFAULTS}
    world['me'].hide_nsfw = 0
    db.session.commit()
    assert _call(world, 'get', '/api/pixelfed/v1/app/settings').get_json()['common']['media']['always_show_cw'] is True


def test_always_showing_sensitive_media_is_the_nsfw_filters_show(world):
    shown = _call(world, 'post', '/api/pixelfed/v1/app/settings', json={'common': _settings(always_show_cw=1)})
    assert shown.status_code == 200 and shown.get_json()['common']['media']['always_show_cw'] is True
    assert _fresh(User, world['me'].id).hide_nsfw == 0
    assert _call(world, 'post', '/api/pixelfed/v1/app/settings',
                 json={'common': _settings(always_show_cw=False)}).status_code == 200
    assert _fresh(User, world['me'].id).hide_nsfw == 2   # behind a warning: blurred
    hidden = _fresh(User, world['me'].id)
    hidden.hide_nsfw = 1
    db.session.commit()
    assert _call(world, 'post', '/api/pixelfed/v1/app/settings',
                 json={'common': _settings(always_show_cw='0')}).status_code == 200
    assert _fresh(User, world['me'].id).hide_nsfw == 1   # already not shown: hidden stays hidden


def test_sensitive_media_stays_hidden_where_the_law_hides_it(world):
    with patch('app.mastodon.pixelfed_own.user_in_restricted_country', return_value=True):
        refused = _call(world, 'post', '/api/pixelfed/v1/app/settings', json={'common': _settings(always_show_cw=True)})
    assert refused.status_code == 422 and 'common.media.always_show_cw' in refused.get_json()['errors']
    assert _fresh(User, world['me'].id).hide_nsfw == 1


UNSUPPORTED = [{'timelines': {'show_public': True}}, {'media': {'show_alt_text': 'true'}},
               {'appearance': {'theme': 'dark'}},
               {'timelines': {'show_network': 1, 'hide_likes_shares': 'on'},
                'media': {'hide_public_behind_cw': False}, 'appearance': {'links_use_in_app_browser': '0'}}]


def _changed(change, **media):
    """`_settings` with a change from UNSUPPORTED laid over it."""
    common = _settings(**media)
    for section, values in change.items():
        common[section].update(values)
    return common


@pytest.mark.parametrize('change', UNSUPPORTED)
def test_a_setting_piefed_does_not_keep_is_taken_and_left_at_its_default(world, change):
    """The app sends every setting on each save, so refusing one would refuse the whole save. The answer shows
    Pixelfed's default, so the app sees that the change did not hold.
    """
    taken = _call(world, 'post', '/api/pixelfed/v1/app/settings', json={'common': _changed(change)})
    assert taken.status_code == 200 and taken.get_json()['common'] == DEFAULTS
    assert _call(world, 'get', '/api/pixelfed/v1/app/settings').get_json()['common'] == DEFAULTS
    assert _fresh(User, world['me'].id).hide_nsfw == 1


@pytest.mark.parametrize('change', UNSUPPORTED)
def test_the_nsfw_filter_is_taken_beside_a_setting_piefed_does_not_keep(world, change):
    taken = _call(world, 'post', '/api/pixelfed/v1/app/settings',
                  json={'common': _changed(change, always_show_cw=True)})
    assert taken.status_code == 200
    assert taken.get_json()['common'] == _settings(always_show_cw=True)
    assert _fresh(User, world['me'].id).hide_nsfw == 0
    assert _call(world, 'get', '/api/pixelfed/v1/app/settings').get_json()['common'] == _settings(always_show_cw=True)
    hidden = _call(world, 'post', '/api/pixelfed/v1/app/settings',
                   json={'common': _changed(change, always_show_cw=False)})
    assert hidden.status_code == 200 and hidden.get_json()['common'] == DEFAULTS
    assert _fresh(User, world['me'].id).hide_nsfw == 2


def test_the_law_still_refuses_the_nsfw_filter_beside_a_setting_piefed_does_not_keep(world):
    with patch('app.mastodon.pixelfed_own.user_in_restricted_country', return_value=True):
        refused = _call(world, 'post', '/api/pixelfed/v1/app/settings',
                        json={'common': _changed(UNSUPPORTED[0], always_show_cw=True)})
    assert refused.status_code == 422 and 'common.media.always_show_cw' in refused.get_json()['errors']
    assert _fresh(User, world['me'].id).hide_nsfw == 1


@pytest.mark.parametrize('body', [{}, {'common': 'x'}, {'common': {'timelines': 'x'}},
                                  {'common': {**DEFAULTS, 'media': {'always_show_cw': 'maybe'}}},
                                  {'common': _settings(always_show_cw='maybe')}, {'common': _settings(always_show_cw=2)},
                                  {'common': {**DEFAULTS, 'appearance': {'links_use_in_app_browser': True,
                                                                         'theme': 'neon'}}},
                                  {'common': _changed({'timelines': {'show_public': 'maybe'}})},
                                  {'common': _changed({'media': {'show_alt_text': None}}, always_show_cw=True)}])
def test_app_settings_pixelfed_would_not_take_are_refused(world, body):
    refused = _call(world, 'post', '/api/pixelfed/v1/app/settings', json=body)
    assert refused.status_code == 422 and refused.get_json()['errors']


def test_app_settings_need_the_token_pixelfeds_asks(world):
    assert _call(world, 'post', '/api/pixelfed/v1/app/settings', headers=world['read_only'],
                 json={'common': _settings()}).status_code == 403
    assert world['client'].get('/api/pixelfed/v1/app/settings').status_code == 401


def test_the_web_settings_say_the_home_timeline_shows_no_boosts(world):
    assert _call(world, 'get', '/api/pixelfed/v1/web/settings').get_json() == {'enable_reblogs': False}
    assert _call(world, 'post', '/api/pixelfed/v1/web/settings',
                 json={'field': 'enable_reblogs', 'value': False}).get_json() == [200]
    assert _call(world, 'post', '/api/pixelfed/v1/web/settings',
                 data={'field': 'enable_reblogs', 'value': '0'}).get_json() == [200]


@pytest.mark.parametrize('body', [{'field': 'enable_reblogs', 'value': True},
                                  {'field': 'enable_reblogs', 'value': 'on'},
                                  {'field': 'hide_reblog_banner', 'value': True},
                                  {'field': 'hide_reblog_banner', 'value': False}])
def test_a_web_setting_piefed_does_not_keep_is_taken_and_left_as_it_is(world, body):
    assert _call(world, 'post', '/api/pixelfed/v1/web/settings', json=body).get_json() == [200]
    assert _call(world, 'get', '/api/pixelfed/v1/web/settings').get_json() == {'enable_reblogs': False}


@pytest.mark.parametrize('body', [{'field': 'nonsense', 'value': True}, {'field': 'enable_reblogs'},
                                  {'value': True}, {'field': 'enable_reblogs', 'value': 'maybe'},
                                  {'field': 'hide_reblog_banner', 'value': 2},
                                  {'field': 'enable_reblogs', 'value': [True]}])
def test_web_settings_pixelfed_would_not_take_are_refused(world, body):
    refused = _call(world, 'post', '/api/pixelfed/v1/web/settings', json=body)
    assert refused.status_code == 422 and refused.get_json()['errors']
