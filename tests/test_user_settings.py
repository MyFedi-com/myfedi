"""The settings page, the daily usage limit it keeps in cookies, and the forms that block a user, a community, a domain
or an instance (app/user/routes.py).

`env` gives a client signed in as `viewer`, `viewer` itself and a second account, `other`.
"""
import re
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from app import db
from app.models import (Community, CommunityBlock, Domain, DomainBlock,
                        Instance, InstanceBlock, Language, Site, User,
                        UserBlock)
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The row for `domain`, made once and then reused."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def csrf(app, client):
    """A CSRF token for `client`'s session; without one a POST is a 400."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def as_user(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


@pytest.fixture
def env(app, db_session):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # User id 1 is an admin whatever its roles, so the founder takes it
    viewer = make_user(local, 'viewer', local=True)
    other = make_user(local, 'other', local=True)
    db.session.add(Language(code='en', name='English'))
    db.session.commit()
    for user in (viewer, other):
        user.ap_profile_id = f'https://test.piefed.local/u/{user.user_name}'
    db.session.commit()
    return as_user(app, viewer), viewer, other


def settings_payload(token, **overrides):
    """A complete submission of the settings form: every field it refuses to do without, with `overrides` on top."""
    data = {'theme': 'piefed', 'interface_language': 'en',
            'default_sort': 'hot', 'default_comment_sort': 'hot',
            'default_filter': 'subscribed', 'font': '',
            'code_style': 'fruity', 'additional_css': '',
            'page_length': '20', 'compaction': '',
            'max_hours_per_day': '', 'max_hours_change_restriction': 'anytime',
            'accept_private_messages': '3', 'microblog_feed': 'microblog', 'microblog_privacy': 'public',
            'profile_followers': 'list',
            'submit': 'Save',
            'csrf_token': token}
    data.update(overrides)
    return data


def save_settings(app, client, **overrides):
    """Posts the settings form; returns the response and the `render_template` mock."""
    token = csrf(app, client)
    with patch('app.user.routes.render_template', return_value='rendered') as render:
        response = client.post('/user/settings',
                               data=settings_payload(token, **overrides))
    return response, render


def test_the_settings_form_opens_on_the_stored_values(app, env):
    client, viewer, other = env
    viewer.default_sort = 'new'
    viewer.theme = 'piefed'
    viewer.markdown_editor = True
    viewer.indexable = False
    viewer.page_length = 15
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get('/user/settings')

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    assert form.default_sort.data == 'new'
    assert form.theme.data == 'piefed'
    assert form.markdown_editor.data is True
    assert form.indexable.data is False
    assert form.page_length.data == 15


def test_saving_the_settings(app, env):
    client, viewer, other = env

    response, _render = save_settings(app, client, default_sort='new',
                                      markdown_editor='y', page_length='15')

    assert response.status_code == 302
    db.session.refresh(viewer)
    assert viewer.default_sort == 'new'
    assert viewer.markdown_editor is True
    assert viewer.page_length == 15


def test_instance_details_are_off_until_enabled(app, env):
    """Communities go by their plain names until a member asks for the instance details."""
    client, viewer, other = env
    assert viewer.show_instance_details is False

    token = csrf(app, client)
    with patch('app.user.routes.render_template', return_value='rendered') as render:
        client.post('/user/settings', data=settings_payload(token, show_instance_details='y'))
        db.session.refresh(viewer)
        assert viewer.show_instance_details is True

        client.get('/user/settings')
        assert render.call_args.kwargs['form'].show_instance_details.data is True

        client.post('/user/settings', data=settings_payload(token))
    db.session.refresh(viewer)
    assert viewer.show_instance_details is False


def test_the_page_length_is_capped_by_the_instance(app, env):
    """The preference may shorten the page, never lengthen it past what the instance is willing to render."""
    client, viewer, other = env

    save_settings(app, client, page_length='9999')

    db.session.refresh(viewer)
    assert viewer.page_length == app.config['PAGE_LENGTH']


def test_turning_off_indexing_rewrites_the_existing_posts(app, env):
    """The setting is stored on every post as well as on the account."""
    from tests.factories import make_post

    client, viewer, other = env
    community = make_community('general')
    db.session.commit()
    post = make_post(community, viewer, 'https://test.piefed.local/p/1',
                     title='a post')
    post.indexable = True
    viewer.indexable = True
    db.session.commit()

    save_settings(app, client)  # indexable unchecked == False

    db.session.refresh(post)
    db.session.refresh(viewer)
    assert viewer.indexable is False
    assert post.indexable is False


def test_leaving_indexing_alone_does_not_rewrite_the_posts(app, env):
    """An UPDATE over every post the account has ever made must wait for a change of the setting."""
    client, viewer, other = env
    viewer.indexable = False
    db.session.commit()

    with patch('app.user.routes.db.session.execute') as execute:
        save_settings(app, client)

    statements = [str(call.args[0]) for call in execute.call_args_list]
    assert not any('post' in statement and 'indexable' in statement
                   for statement in statements)


def test_the_interface_language_is_remembered_in_the_session(app, env):
    client, viewer, other = env

    save_settings(app, client, interface_language='fr')

    with client.session_transaction() as session:
        assert session['ui_language'] == 'fr'


def test_federating_votes_is_stored_inverted(app, env):
    """The form asks "federate votes" and the column stores "vote privately". Both directions, because an inversion that
    went one way only would look right half the time.
    """
    client, viewer, other = env
    # One token for both saves: `generate_csrf` caches in `g`, so a second
    # call inside a fresh request context does not re-populate the session and
    # `flask_session['csrf_token']` raises KeyError.
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings',
                    data=settings_payload(token, federate_votes='y'))
    db.session.refresh(viewer)
    assert viewer.vote_privately is False

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings', data=settings_payload(token))
    db.session.refresh(viewer)
    assert viewer.vote_privately is True


def test_changing_the_content_languages_clears_the_filter_cache(app, env):
    client, viewer, other = env
    english = Language.query.filter_by(code='en').one()

    with patch('app.user.routes.cache.delete_memoized') as cleared:
        save_settings(app, client, read_languages=[str(english.id)])

    db.session.refresh(viewer)
    assert viewer.read_language_ids == [english.id]
    assert cleared.call_args_list != []


@pytest.mark.parametrize('cookie, value, expected', [
    ('compact_level', 'compaction', 'compact-min'),
    ('low_bandwidth', 'low_bandwidth_mode', '1'),
])
def test_the_display_settings_are_cookies(app, env, cookie, value, expected):
    """Cookies rather than columns, because one account can be read on two devices."""
    client, viewer, other = env
    payload = {value: 'y'} if value == 'low_bandwidth_mode' else {value: expected}

    response, _render = save_settings(app, client, **payload)

    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert f'{cookie}={expected}' in cookies


def test_a_deleted_account_has_no_settings_page(app, env):
    client, viewer, other = env
    viewer.deleted = True
    db.session.commit()

    response = client.get('/user/settings')

    assert response.status_code == 404


def test_setting_a_daily_limit(app, env):
    client, viewer, other = env

    response, _render = save_settings(app, client, max_hours_per_day='3')

    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=3' in cookies


def test_clearing_the_daily_limit_clears_its_cookies(app, env):
    client, viewer, other = env
    client.set_cookie('max_hours_per_day', '3', domain='test.piefed.local')

    response, _render = save_settings(app, client, max_hours_per_day='')

    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=;' in cookies
    assert 'max_hours_restriction_date=;' in cookies
    assert 'max_hours_change_restriction=;' in cookies


def test_a_limit_with_a_restriction_cannot_be_changed_early(app, env):
    """An account that asked to be held to a limit for a month cannot raise it the next day."""
    client, viewer, other = env
    client.set_cookie('max_hours_per_day', '2', domain='test.piefed.local')
    client.set_cookie('max_hours_restriction_date',
                      (datetime.now() + timedelta(days=20)).isoformat(),
                      domain='test.piefed.local')

    response, _render = save_settings(app, client, max_hours_per_day='9')

    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=2' in cookies


def test_a_limit_can_be_changed_once_the_restriction_has_passed(app, env):
    client, viewer, other = env
    client.set_cookie('max_hours_per_day', '2', domain='test.piefed.local')
    client.set_cookie('max_hours_restriction_date',
                      (datetime.now() - timedelta(days=1)).isoformat(),
                      domain='test.piefed.local')

    response, _render = save_settings(app, client, max_hours_per_day='9',
                                      max_hours_change_restriction='1day')

    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=9' in cookies
    assert 'max_hours_restriction_date=' in cookies


def test_a_corrupt_restriction_date_is_not_a_500(app, env):
    """The cookie expires in 2099, so one unreadable value would lock the member out of saving these settings for good.
    """
    client, viewer, other = env
    client.set_cookie('max_hours_per_day', '3', domain='test.piefed.local')
    client.set_cookie('max_hours_restriction_date', 'not-a-date',
                      domain='test.piefed.local')

    response, _render = save_settings(app, client, max_hours_per_day='5')

    assert response.status_code == 302
    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=5' in cookies


def test_a_corrupt_hours_cookie_is_not_a_500(app, env):
    """The hours are parsed only when the restriction cookie is there too, so the test sets both."""
    client, viewer, other = env
    client.set_cookie('max_hours_per_day', 'abc', domain='test.piefed.local')
    client.set_cookie('max_hours_restriction_date',
                      (datetime.now() + timedelta(days=20)).isoformat(),
                      domain='test.piefed.local')

    response, _render = save_settings(app, client, max_hours_per_day='5')

    assert response.status_code == 302
    # An unreadable value counts as no limit: a cookie nobody can parse must not hold the account to a restriction it
    # cannot see.
    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=5' in cookies


@pytest.mark.parametrize('setting, days', [
    ('1day', 1), ('1month', 28), ('2months', 55),
])
def test_the_restriction_periods(app, env, setting, days):
    from app.user.routes import _calculate_future_date

    future = _calculate_future_date(setting)

    assert future > datetime.now() + timedelta(days=days - 1)


def test_a_december_restriction_rolls_into_next_year(app, env):
    from app.user import routes

    with patch.object(routes, 'datetime') as fake:
        fake.now.return_value = datetime(2026, 12, 15, 10, 0)
        future = routes._calculate_future_date('1month')

    assert (future.year, future.month) == (2027, 1)


@pytest.mark.parametrize('now, setting, expected', [
    (datetime(2026, 10, 31, 9, 30), '1month', datetime(2026, 11, 30, 9, 30)),
    (datetime(2027, 1, 31, 9, 30), '1month', datetime(2027, 2, 28, 9, 30)),
    (datetime(2028, 1, 31, 9, 30), '1month', datetime(2028, 2, 29, 9, 30)),
    (datetime(2026, 12, 31, 9, 30), '1month', datetime(2027, 1, 31, 9, 30)),
    (datetime(2026, 12, 31, 9, 30), '2months', datetime(2027, 2, 28, 9, 30)),
    (datetime(2026, 7, 31, 9, 30), '2months', datetime(2026, 9, 30, 9, 30)),
    (datetime(2026, 3, 15, 9, 30), '2months', datetime(2026, 5, 15, 9, 30)),
])
def test_a_month_restriction_from_a_long_month_ends_on_the_target_months_last_day(app, env, now, setting, expected):
    """There is no 31 November: the day is cut to the target month's length, so a restriction can be saved on the last
    days of a long month.
    """
    from app.user import routes

    with patch.object(routes, 'datetime') as fake:
        fake.now.return_value = now
        assert routes._calculate_future_date(setting) == expected


def test_a_november_two_month_restriction_rolls_over(app, env):
    from app.user import routes

    with patch.object(routes, 'datetime') as fake:
        fake.now.return_value = datetime(2026, 11, 15, 10, 0)
        future = routes._calculate_future_date('2months')

    assert (future.year, future.month) == (2027, 1)


def test_blocking_a_local_user_by_name(app, env):
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings/block/user',
                    data={'username': 'other', 'submit': 'Block user',
                          'csrf_token': token})

    assert UserBlock.query.filter_by(blocker_id=viewer.id,
                                     blocked_id=other.id).count() == 1


def test_blocking_an_unknown_user_says_so(app, env):
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/user',
                        data={'username': 'nobody', 'submit': 'Block user',
                              'csrf_token': token})

    assert UserBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'User not found' in messages


def test_you_cannot_block_yourself_from_the_settings(app, env):
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/user',
                        data={'username': 'viewer', 'submit': 'Block user',
                              'csrf_token': token})

    assert UserBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot block yourself' in messages


def test_blocking_someone_already_blocked_says_so(app, env):
    client, viewer, other = env
    db.session.add(UserBlock(blocker_id=viewer.id, blocked_id=other.id))
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/user',
                        data={'username': 'other', 'submit': 'Block user',
                              'csrf_token': token})

    assert UserBlock.query.count() == 1
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'already blocked' in messages


def test_blocking_a_local_community_by_name(app, env):
    client, viewer, other = env
    community = make_community('general')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings/block/community',
                    data={'community_name': 'general',
                          'submit': 'Block community', 'csrf_token': token})

    assert CommunityBlock.query.filter_by(user_id=viewer.id,
                                          community_id=community.id).count() == 1


def test_blocking_an_unknown_community_says_so(app, env):
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/community',
                        data={'community_name': 'nowhere',
                              'submit': 'Block community',
                              'csrf_token': token})

    assert CommunityBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'not found' in messages.lower()


def test_blocking_a_remote_community_by_handle(app, env):
    """Looked up without fetching: a block form must not be a way to make this server fetch any actor."""
    client, viewer, other = env
    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.search_for_community',
               return_value=remote) as search:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/community',
                        data={'community_name': 'remote@other.example',
                              'submit': 'Block community',
                              'csrf_token': token})

    assert search.call_args.args == ('!remote@other.example',)
    assert search.call_args.kwargs == {'allow_fetch': False}
    assert CommunityBlock.query.filter_by(user_id=viewer.id,
                                          community_id=remote.id).count() == 1


def test_blocking_a_domain(app, env):
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings/block/domain',
                    data={'domain_name': 'Example.COM/',
                          'submit': 'Block domain', 'csrf_token': token})

    domain = Domain.query.filter_by(name='example.com').one()
    assert DomainBlock.query.filter_by(user_id=viewer.id,
                                       domain_id=domain.id).count() == 1


@pytest.mark.parametrize('typed', ['https://example.com', 'http://example.com',
                                   'example.com/'])
def test_a_domain_is_normalised_before_it_is_blocked(app, env, typed):
    """People paste URLs, and one site must not become three rows."""
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings/block/domain',
                    data={'domain_name': typed, 'submit': 'Block domain',
                          'csrf_token': token})

    assert Domain.query.filter_by(name='example.com').count() == 1


@pytest.mark.parametrize('typed', ['[0:0::1]', 'https://[::1]/', '0:0:0:0:0:0:0:1'])
def test_an_ipv6_domain_is_stored_in_one_form(app, env, typed):
    """canonical_host's spelling, the one domain_from_url gives a link, so the block reaches its posts however it was
    typed.
    """
    client, viewer, other = env
    db.session.add(Domain(name='::1'))
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post('/user/settings/block/domain',
                    data={'domain_name': typed, 'submit': 'Block domain', 'csrf_token': token})

    domain = Domain.query.one()
    assert domain.name == '::1'
    assert DomainBlock.query.filter_by(user_id=viewer.id, domain_id=domain.id).count() == 1


def test_blocking_a_domain_twice_says_so(app, env):
    client, viewer, other = env
    domain = Domain(name='example.com')
    db.session.add(domain)
    db.session.commit()
    db.session.add(DomainBlock(user_id=viewer.id, domain_id=domain.id))
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/domain',
                        data={'domain_name': 'example.com',
                              'submit': 'Block domain', 'csrf_token': token})

    assert DomainBlock.query.count() == 1
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'already blocked' in messages


def test_you_cannot_block_your_own_domain_from_the_settings(app, env):
    """It would hide every local link from the caller."""
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/domain',
                        data={'domain_name': 'https://Test.PieFed.local/',
                              'submit': 'Block domain', 'csrf_token': token})

    assert DomainBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert "cannot block this instance's own domain" in messages


def test_blocking_an_instance_from_the_settings(app, env):
    client, viewer, other = env
    make_instance('other.example', software='piefed')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance') as block:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/instance',
                        data={'instance_domain': 'https://Other.example/',
                              'submit': 'Block instance',
                              'csrf_token': token})

    assert block.call_args is not None


def test_blocking_an_unknown_instance_says_so(app, env):
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance') as block:
        with patch('app.user.routes.flash') as flashed:
            with patch('app.user.routes.render_template',
                       return_value='rendered'):
                client.post('/user/settings/block/instance',
                            data={'instance_domain': 'nowhere.example',
                                  'submit': 'Block instance',
                                  'csrf_token': token})

    assert block.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Instance not found' in messages


def test_you_cannot_block_your_own_instance_from_the_settings(app, env):
    """It would hide every local post, comment and community from the caller, with no obvious way back."""
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance') as block:
        with patch('app.user.routes.flash') as flashed:
            with patch('app.user.routes.render_template',
                       return_value='rendered'):
                client.post('/user/settings/block/instance',
                            data={'instance_domain': 'test.piefed.local',
                                  'submit': 'Block instance',
                                  'csrf_token': token})

    assert block.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot block this instance' in messages


def test_a_failure_to_block_an_instance_is_reported(app, env):
    """The shared helper does the blocking, and a failure there must not be a 500 on the settings page."""
    client, viewer, other = env
    make_instance('other.example', software='piefed')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance',
               side_effect=RuntimeError('could not block')):
        with patch('app.user.routes.flash') as flashed:
            with patch('app.user.routes.render_template',
                       return_value='rendered'):
                response = client.post('/user/settings/block/instance',
                                       data={'instance_domain': 'other.example',
                                             'submit': 'Block instance',
                                             'csrf_token': token})

    assert response.status_code in (200, 302)
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Error blocking instance' in messages


def test_a_restriction_set_when_there_was_no_limit_before(app, env):
    """With no limit to be held to, setting one starts the clock."""
    client, viewer, other = env

    response, _render = save_settings(app, client, max_hours_per_day='4',
                                      max_hours_change_restriction='1month')

    cookies = ' '.join(response.headers.getlist('Set-Cookie'))
    assert 'max_hours_per_day=4' in cookies
    assert 'max_hours_restriction_date=20' in cookies


def test_an_unknown_restriction_period_is_now(app, env):
    """An unknown period restricts nothing."""
    from app.user.routes import _calculate_future_date

    before = datetime.now()
    future = _calculate_future_date('nonsense')

    assert before <= future <= datetime.now()


def test_a_mixed_protocol_instance_opens_most_compact(app, env):
    client, viewer, other = env
    app.config['HTTP_PROTOCOL'] = 'mixed'
    try:
        with patch('app.user.routes.render_template',
                   return_value='rendered') as render:
            client.get('/user/settings')
    finally:
        app.config['HTTP_PROTOCOL'] = 'https'

    assert render.call_args.kwargs['form'].compaction.data == 'compact-min compact-max'


def test_blocking_a_remote_user_by_handle(app, env):
    client, viewer, other = env
    remote = make_user(make_instance('other.example', software='piefed'),
                       'remote')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.find_actor_or_create', return_value=remote):
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/user',
                        data={'username': 'remote@other.example',
                              'submit': 'Block user', 'csrf_token': token})

    assert UserBlock.query.filter_by(blocker_id=viewer.id,
                                     blocked_id=remote.id).count() == 1


def test_a_community_typed_into_the_user_box_is_refused(app, env):
    """`find_actor_or_create` also answers communities and feeds, whose ids would be taken for a user's."""
    client, viewer, other = env
    community = make_community('general')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.find_actor_or_create', return_value=community):
        with patch('app.user.routes.flash') as flashed:
            with patch('app.user.routes.render_template',
                       return_value='rendered'):
                client.post('/user/settings/block/user',
                            data={'username': 'general@other.example',
                                  'submit': 'Block user',
                                  'csrf_token': token})

    assert UserBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'User not found' in messages


def test_a_user_typed_into_the_community_box_is_refused(app, env):
    """The community form has a check of its own."""
    client, viewer, other = env
    token = csrf(app, client)

    with patch('app.user.routes.find_actor_or_create', return_value=other):
        with patch('app.user.routes.flash') as flashed:
            with patch('app.user.routes.render_template',
                       return_value='rendered'):
                client.post('/user/settings/block/community',
                            data={'community_name': 'https://other.example/c/x',
                                  'submit': 'Block community',
                                  'csrf_token': token})

    assert CommunityBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'not found' in messages.lower()


def test_blocking_a_community_twice_says_so(app, env):
    client, viewer, other = env
    community = make_community('general')
    db.session.commit()
    db.session.add(CommunityBlock(user_id=viewer.id,
                                  community_id=community.id))
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.post('/user/settings/block/community',
                        data={'community_name': 'general',
                              'submit': 'Block community',
                              'csrf_token': token})

    assert CommunityBlock.query.count() == 1
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'already blocked' in messages


@pytest.mark.parametrize('path, template', [
    ('user', 'user/block_user.html'),
    ('community', 'user/block_community.html'),
    ('domain', 'user/block_domain.html'),
    ('instance', 'user/block_instance.html'),
])
def test_each_block_form_renders(app, env, path, template):
    """A copied route that rendered another form's template would look right from its status alone."""
    client, viewer, other = env

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/user/settings/block/{path}')

    assert response.status_code == 200
    assert render.call_args.args[0] == template


def test_the_microblog_feed_is_microblog_posts_only_until_changed(app, env):
    """Its default, the three choices it saves, and the form opening on the stored one."""
    client, viewer, other = env
    assert viewer.microblog_feed == 'microblog'
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered') as render:
        client.get('/user/settings')
        form = render.call_args.kwargs['form']
        assert form.microblog_feed.data == 'microblog'
        assert [choice.value for choice in form.microblog_feed.choices] == ['microblog', 'community', 'all']
        for feed in ('community', 'all', 'microblog'):
            assert client.post('/user/settings', data=settings_payload(token, microblog_feed=feed)).status_code == 302
            db.session.refresh(viewer)
            assert viewer.microblog_feed == feed
            client.get('/user/settings')
            assert render.call_args.kwargs['form'].microblog_feed.data == feed


@pytest.mark.parametrize('value', ['everything', ''])
def test_a_microblog_feed_outside_the_choices_is_refused(app, env, value):
    client, viewer, other = env
    viewer.microblog_feed = 'community'
    db.session.commit()

    response, render = save_settings(app, client, microblog_feed=value)

    assert response.status_code == 200   # the form again, not the redirect a save gives
    assert render.call_args.kwargs['form'].microblog_feed.errors
    db.session.refresh(viewer)
    assert viewer.microblog_feed == 'community'


def test_the_settings_pages_buttons_wrap_inside_the_page(app, env, monkeypatch):
    """The row of buttons is wider than a narrow page, so it must wrap rather than run over the border."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the template calls form.csrf_token()
    client, _viewer, _other = env
    body = client.get('/user/settings').get_data(as_text=True)
    row = re.search(r'<div class="([^"]*)">\s*<a href="/user/settings" class="btn', body)
    assert row is not None
    assert 'flex-wrap' in row.group(1).split() and 'btn-group' not in row.group(1).split()
