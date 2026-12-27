"""Who may set Community.kind, to what and when: `apply_kind` itself, then the web add and edit forms, then the API.
Only a local community with no posts can change kind, and microblogs is never a choice.
"""
import io
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import current_app, g, url_for
from flask import session as flask_session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import (COMMUNITY_KIND_DISCUSSION, COMMUNITY_KIND_MICROBLOGS, COMMUNITY_KIND_PODCAST,
                           COMMUNITY_KIND_VIDEO_CHANNEL)
from app.models import Community, CommunityMember, Language, Site, utcnow
from app.shared.community import apply_kind
from tests.factories import (a_keypair, make_community, make_community_member, make_instance, make_post,
                             make_user)

OWN_REFUSAL = 'kind can change only while the community has no posts'
KIND_REFUSAL = 'kind must be one of discussion, video_channel, podcast'


@pytest.fixture
def owner(app, db_session, site):
    make_instance('test.piefed.local')
    return make_user(None, 'alice', local=True)


def test_an_empty_community_takes_any_offered_kind(owner):
    community = make_community('vc')
    for kind in (COMMUNITY_KIND_VIDEO_CHANNEL, COMMUNITY_KIND_PODCAST, COMMUNITY_KIND_DISCUSSION):
        assert apply_kind(community, kind, owner) is None
        assert community.kind == kind


def test_microblogs_is_never_a_choice(owner):
    community = make_community('vc')
    assert apply_kind(community, COMMUNITY_KIND_MICROBLOGS, owner) == KIND_REFUSAL
    assert community.kind == COMMUNITY_KIND_DISCUSSION


def test_the_microblogs_community_keeps_its_kind(owner):
    community = make_community('microblogs')
    community.kind = COMMUNITY_KIND_MICROBLOGS
    assert apply_kind(community, COMMUNITY_KIND_VIDEO_CHANNEL, owner) == 'the microblogs community keeps its kind'
    assert community.kind == COMMUNITY_KIND_MICROBLOGS


def test_a_community_with_a_post_keeps_its_kind(owner):
    community = make_community('vc')
    post = make_post(community, owner, ap_id='https://test.piefed.local/post/1')
    post.deleted = True                       # deleted posts count too
    db.session.commit()
    assert apply_kind(community, COMMUNITY_KIND_VIDEO_CHANNEL, owner) == OWN_REFUSAL
    assert community.kind == COMMUNITY_KIND_DISCUSSION
    assert apply_kind(community, COMMUNITY_KIND_DISCUSSION, owner) is None  # unchanged is always fine


def _remote(name='far'):
    community = make_community(name, host='remote.example')
    community.ap_id = f'{name}@remote.example'
    db.session.commit()
    assert not community.is_local()
    return community


def test_a_remote_community_keeps_its_kind(owner):
    community = _remote()
    assert apply_kind(community, COMMUNITY_KIND_VIDEO_CHANNEL, owner) == 'only a local community has a kind'
    assert community.kind == COMMUNITY_KIND_DISCUSSION
    assert apply_kind(community, COMMUNITY_KIND_DISCUSSION, owner) is None   # unchanged is always fine


def test_a_new_video_channel_without_an_owner_takes_its_owner_member(owner):
    community = make_community('vc')
    community.user_id = None
    other = make_user(None, 'bob', local=True)
    db.session.add_all([CommunityMember(user_id=owner.id, community_id=community.id, is_moderator=True, is_owner=True,
                                        created_at=utcnow() - timedelta(days=1)),
                        CommunityMember(user_id=other.id, community_id=community.id, is_moderator=True, is_owner=True)])
    db.session.commit()
    assert apply_kind(community, COMMUNITY_KIND_VIDEO_CHANNEL, other) is None
    assert community.user_id == owner.id      # the earliest owner membership, not the editor


def test_with_no_owner_member_the_editor_becomes_the_owner(owner):
    community = make_community('vc')
    community.user_id = None
    db.session.commit()
    assert apply_kind(community, COMMUNITY_KIND_VIDEO_CHANNEL, owner) is None
    assert community.user_id == owner.id


def test_an_existing_owner_is_kept(owner):
    community = make_community('vc')
    first = make_user(None, 'carol', local=True)
    community.user_id = first.id
    db.session.commit()
    assert apply_kind(community, COMMUNITY_KIND_VIDEO_CHANNEL, owner) is None
    assert community.user_id == first.id


def test_a_podcast_does_not_set_an_owner(owner):
    community = make_community('pod')
    community.user_id = None
    db.session.commit()
    assert apply_kind(community, COMMUNITY_KIND_PODCAST, owner) is None
    assert community.user_id is None


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def url(app, endpoint, **values):
    with app.test_request_context():
        return url_for(endpoint, **values)


def _post(web, endpoint, payload, **values):
    """POST a community form, with the template and Celery tasks patched out. Returns the response and the render mock,
    which holds the form and its errors.
    """
    payload = {'csrf_token': web.token, 'icon_file': (io.BytesIO(b''), ''), 'banner_file': (io.BytesIO(b''), ''),
               **payload}
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        with patch('app.community.routes.task_selector'), patch('app.shared.community.task_selector'):
            response = web.client.post(url(web.app, endpoint, **values), data=payload,
                                       content_type='multipart/form-data')
    return response, render


def _add(web, **overrides):
    payload = {'community_name': 'A New Community', 'url': 'brandnew', 'description': '', 'posting_warning': '',
               'theme': 'disabled', 'invitations': '0', 'submit': 'Create', **overrides}
    return _post(web, 'community.add_local', payload)


def _edit(web, **overrides):
    payload = {'title': 'General', 'description': '', 'theme': 'disabled', 'posting_warning': '',
               'invitations': '0', 'languages': str(web.english.id), 'default_layout': '',
               'default_post_type': 'link', 'downvote_accept_mode': '0', 'post_url_type': 'friendly',
               'submit': 'Save', **overrides}
    return _post(web, 'community.community_edit', payload, community_id=web.community.id)


def _stored(community_id):
    db.session.expire_all()
    return db.session.get(Community, community_id)


def test_the_add_form_creates_a_video_channel_owned_by_its_creator(community_kind_rules_web):
    _add(community_kind_rules_web, kind='video_channel')

    community = Community.query.filter_by(name='brandnew').one()
    assert community.kind == COMMUNITY_KIND_VIDEO_CHANNEL
    assert community.user_id == community_kind_rules_web.founder.id


def test_the_add_form_defaults_to_discussion(community_kind_rules_web):
    _add(community_kind_rules_web)

    community = Community.query.filter_by(name='brandnew').one()
    assert community.kind == COMMUNITY_KIND_DISCUSSION
    assert community.user_id == community_kind_rules_web.founder.id


def test_the_add_form_refuses_microblogs(community_kind_rules_web):
    _response, render = _add(community_kind_rules_web, kind='microblogs')

    assert 'kind' in render.call_args.kwargs['form'].errors
    assert Community.query.filter_by(name='brandnew').count() == 0


def _get_form(web, endpoint, **values):
    """The form a GET hands its template (the templates need a CSRF token these tests leave off)."""
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        web.client.get(url(web.app, endpoint, **values))
    return render.call_args.kwargs['form']


def _kind_select(web, form):
    """The opening tag of the form's kind select, and its whole HTML."""
    with web.app.test_request_context():
        html = str(form.kind())
    return html[:html.index('>')], html


def test_the_add_page_offers_the_three_kinds(community_kind_rules_web):
    _opening, html = _kind_select(community_kind_rules_web, _get_form(community_kind_rules_web, 'community.add_local'))

    assert 'Video channel' in html and 'Podcast' in html and 'Discussion' in html
    assert 'microblogs' not in html


def test_the_edit_form_sets_the_kind_of_an_empty_community(community_kind_rules_web):
    _edit(community_kind_rules_web, kind='podcast')

    assert _stored(community_kind_rules_web.community.id).kind == COMMUNITY_KIND_PODCAST


def test_the_edit_form_refuses_a_kind_change_once_there_are_posts(community_kind_rules_web):
    make_post(community_kind_rules_web.community, community_kind_rules_web.founder, ap_id='https://test.piefed.local/post/1')

    _response, render = _edit(community_kind_rules_web, kind='video_channel', title='Renamed')

    assert OWN_REFUSAL in render.call_args.kwargs['form'].kind.errors
    stored = _stored(community_kind_rules_web.community.id)
    assert (stored.title, stored.kind) == ('general', COMMUNITY_KIND_DISCUSSION)


def test_the_edit_form_without_a_kind_keeps_it_once_there_are_posts(community_kind_rules_web):
    make_post(community_kind_rules_web.community, community_kind_rules_web.founder, ap_id='https://test.piefed.local/post/1')

    _edit(community_kind_rules_web, title='Renamed')

    stored = _stored(community_kind_rules_web.community.id)
    assert (stored.title, stored.kind) == ('Renamed', COMMUNITY_KIND_DISCUSSION)


def test_the_edit_form_refuses_a_kind_on_a_remote_community(community_kind_rules_web):
    remote = _remote()
    make_community_member(community_kind_rules_web.founder, remote, is_moderator=True)

    _response, render = _post(community_kind_rules_web, 'community.community_edit',
                              {'title': 'Far', 'description': '', 'theme': 'disabled', 'posting_warning': '',
                               'invitations': '0', 'languages': str(community_kind_rules_web.english.id), 'default_layout': '',
                               'default_post_type': 'link', 'downvote_accept_mode': '0',
                               'post_url_type': 'friendly', 'submit': 'Save', 'kind': 'video_channel'},
                              community_id=remote.id)

    assert 'only a local community has a kind' in render.call_args.kwargs['form'].kind.errors
    assert _stored(remote.id).kind == COMMUNITY_KIND_DISCUSSION


def test_the_edit_form_without_a_kind_keeps_it_on_a_remote_community(community_kind_rules_web):
    remote = _remote()
    make_community_member(community_kind_rules_web.founder, remote, is_moderator=True)

    form = _get_form(community_kind_rules_web, 'community.community_edit', community_id=remote.id)
    opening, _html = _kind_select(community_kind_rules_web, form)
    assert 'disabled' in opening

    _post(community_kind_rules_web, 'community.community_edit',
          {'title': 'Far2', 'description': '', 'theme': 'disabled', 'posting_warning': '', 'invitations': '0',
           'languages': str(community_kind_rules_web.english.id), 'default_layout': '', 'default_post_type': 'link',
           'downvote_accept_mode': '0', 'post_url_type': 'friendly', 'submit': 'Save'}, community_id=remote.id)
    assert _stored(remote.id).kind == COMMUNITY_KIND_DISCUSSION


def test_the_edit_page_disables_the_kind_once_there_are_posts(community_kind_rules_web):
    make_post(community_kind_rules_web.community, community_kind_rules_web.founder, ap_id='https://test.piefed.local/post/1')

    form = _get_form(community_kind_rules_web, 'community.community_edit', community_id=community_kind_rules_web.community.id)

    opening, _html = _kind_select(community_kind_rules_web, form)
    assert 'disabled' in opening
    assert form.kind.data == COMMUNITY_KIND_DISCUSSION


def test_the_edit_page_leaves_the_kind_open_while_there_are_no_posts(community_kind_rules_web):
    community_kind_rules_web.community.kind = COMMUNITY_KIND_PODCAST
    db.session.commit()

    form = _get_form(community_kind_rules_web, 'community.community_edit', community_id=community_kind_rules_web.community.id)

    opening, _html = _kind_select(community_kind_rules_web, form)
    assert 'disabled' not in opening
    assert form.kind.data == COMMUNITY_KIND_PODCAST


def test_the_edit_page_shows_the_microblogs_kind_read_only(community_kind_rules_web):
    community_kind_rules_web.community.kind = COMMUNITY_KIND_MICROBLOGS
    db.session.commit()

    form = _get_form(community_kind_rules_web, 'community.community_edit', community_id=community_kind_rules_web.community.id)

    opening, html = _kind_select(community_kind_rules_web, form)
    assert 'disabled' in opening
    assert 'Microblogs' in html and 'video_channel' not in html


def test_the_edit_form_keeps_the_microblogs_kind_when_none_is_sent(community_kind_rules_web):
    community_kind_rules_web.community.kind = COMMUNITY_KIND_MICROBLOGS
    db.session.commit()

    _edit(community_kind_rules_web, title='Renamed')

    stored = _stored(community_kind_rules_web.community.id)
    assert (stored.title, stored.kind) == ('Renamed', COMMUNITY_KIND_MICROBLOGS)


def auth(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def api(app, api_baseline, monkeypatch):
    """An API client, a community owned by `moderator`, and `maker`, who creates communities."""
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    for code, name in [('en', 'English'), ('und', 'Undetermined')]:
        db.session.add(Language(code=code, name=name))
    db.session.commit()
    community = make_community('probeland')
    moderator = api_baseline.user2
    moderator.private_key, moderator.public_key = a_keypair()
    maker = api_baseline.user1
    maker.private_key, maker.public_key = a_keypair()
    db.session.commit()
    membership = make_community_member(moderator, community, is_moderator=True)
    membership.is_owner = True
    db.session.commit()
    return SimpleNamespace(client=app.test_client(), community=community, moderator=moderator, maker=maker)


def _api_create(api, **fields):
    return api.client.post('/api/alpha/community', headers=auth(api.maker),
                           json={'name': 'newland', 'title': 'new land', **fields})


def _api_edit(api, **fields):
    return api.client.put('/api/alpha/community', headers=auth(api.moderator),
                          json={'community_id': api.community.id, **fields})


def test_the_api_creates_a_video_channel_owned_by_its_creator(api):
    response = _api_create(api, kind='video_channel')

    assert response.status_code == 200, response.get_json()
    community = Community.query.filter_by(name='newland').one()
    assert community.kind == COMMUNITY_KIND_VIDEO_CHANNEL
    assert community.user_id == api.maker.id


def test_the_api_refuses_microblogs_on_create(api):
    response = _api_create(api, kind='microblogs')

    assert response.status_code == 400
    assert Community.query.filter_by(name='newland').count() == 0


def test_the_api_create_defaults_to_discussion(api):
    response = _api_create(api)

    assert response.status_code == 200, response.get_json()
    community = Community.query.filter_by(name='newland').one()
    assert community.kind == COMMUNITY_KIND_DISCUSSION
    assert community.user_id == api.maker.id


def test_the_api_edit_sets_the_kind_of_an_empty_community(api):
    response = _api_edit(api, kind='podcast')

    assert response.status_code == 200, response.get_json()
    assert _stored(api.community.id).kind == COMMUNITY_KIND_PODCAST


def test_the_api_edit_refuses_a_kind_change_once_there_are_posts(api):
    make_post(api.community, api.moderator, ap_id='https://test.piefed.local/post/1')

    response = _api_edit(api, kind='video_channel', title='Renamed')

    assert response.status_code == 400
    assert OWN_REFUSAL in response.get_json()['message']
    stored = _stored(api.community.id)
    assert (stored.title, stored.kind) == ('probeland', COMMUNITY_KIND_DISCUSSION)


def test_the_api_edit_refuses_a_kind_on_a_remote_community(api):
    remote = _remote()
    make_community_member(api.moderator, remote, is_moderator=True)

    response = _api_edit(api, community_id=remote.id, kind='video_channel')

    assert response.status_code == 400
    assert 'only a local community has a kind' in response.get_json()['message']
    assert _stored(remote.id).kind == COMMUNITY_KIND_DISCUSSION


def test_the_api_edit_without_a_kind_keeps_it(api):
    make_post(api.community, api.moderator, ap_id='https://test.piefed.local/post/1')

    response = _api_edit(api, title='Renamed')

    assert response.status_code == 200, response.get_json()
    stored = _stored(api.community.id)
    assert (stored.title, stored.kind) == ('Renamed', COMMUNITY_KIND_DISCUSSION)
