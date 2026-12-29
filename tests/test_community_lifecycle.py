"""The community lifecycle in app/community/routes.py: creating one here (`add_local`), finding a remote one
(`add_remote`), editing, deleting, and asking for a remote one to be moved here (`community_move`).

`creator`, `searcher`, `owner_client` and `remote_community` give a signed-in client and a CSRF token for each part.
`_add` and `_edit` submit the two big forms with the template and Celery tasks patched out.
"""
import io
from unittest.mock import patch

import pytest
from slugify import slugify

from app import db
from app.models import Community, CommunityMember, File, Language, Site, User
from tests.factories import (make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made if it is missing."""
    from app.models import Instance

    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def able_to_create(user):
    """Pass every gate in front of `add_local`. Each one redirects, and a 302 from the wrong gate looks like the
    refusal a test is asking about:

    * validation_required wants `verified`;
    * approval_required wants a `private_key` while registration is closed or by application;
    * aged_account_required wants an account that is not brand new.
    """
    from datetime import timedelta

    from app.models import utcnow

    user.verified = True
    user.private_key = 'a private key'
    user.created = utcnow() - timedelta(days=30)
    db.session.commit()
    assert not user.created_very_recently()
    return user


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid token, with its raw half put into the client's session."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def url(app, endpoint, **values):
    from flask import url_for

    with app.test_request_context():
        return url_for(endpoint, **values)


@pytest.fixture
def creator(app, db_session):
    """User 1, an admin, past every gate of `add_local`, on a site where anybody may create communities."""
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    able_to_create(founder)
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.add(Language(code='en', name='English'))
    site = db.session.get(Site, 1)
    site.community_creation_admin_only = False
    db.session.commit()

    client = app.test_client()
    login(client, founder)
    return client, csrf(app, client), founder


def _add_payload(token, **overrides):
    data = {'community_name': 'A New Community', 'url': 'brandnew',
            'description': '', 'posting_warning': '', 'theme': 'disabled',
            'invitations': '0', 'submit': 'Create', 'csrf_token': token,
            'icon_file': (io.BytesIO(b''), ''),
            'banner_file': (io.BytesIO(b''), '')}
    data.update(overrides)
    return data


def _add(app, client, token, **overrides):
    """Submit the create form and return the response and the render mock. `languages` is left out and not sent as
    `[]`: werkzeug's multipart builder makes a body the server cannot parse from an empty list, and the request arrives
    with no fields at all.
    """
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        with patch('app.community.routes.task_selector'):
            response = client.post(url(app, 'community.add_local'),
                                   data=_add_payload(token, **overrides),
                                   content_type='multipart/form-data')
    return response, render


@pytest.mark.parametrize('typed, stored', [
    ('__general__', 'general'),
    ('test__name', 'test_name'),
    ('Test_Name', 'test_name'),
    ('plain', 'plain'),
])
def test_slugify_changes_strings_the_validator_accepts(typed, stored):
    """Why the form has to normalise a name before it checks that the name is free: these all pass its pattern, but
    most are stored as something else.
    """
    assert slugify(typed.strip(), separator='_').lower() == stored


def test_a_name_that_slugifies_onto_an_existing_one_is_refused(app, creator):
    """`__general__` is stored as `general`. Unless that is what the form checks, the duplicate is only found by the
    INSERT, as a 500.
    """
    client, token, founder = creator
    make_community('general')
    db.session.commit()

    response, render = _add(app, client, token, url='__general__')

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].url.errors == [
        'A community with this url already exists.']
    assert Community.query.count() == 1


def test_a_name_that_slugifies_to_nothing_is_refused(app, creator):
    """`___` normalises to the empty string, a name no URL can reach."""
    client, token, founder = creator

    response, render = _add(app, client, token, url='___')

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].url.errors == ['Url is required.']
    assert Community.query.count() == 0


def test_a_name_is_stored_exactly_as_the_validator_approved_it(app, creator):
    client, token, founder = creator

    response, _render = _add(app, client, token, url='Test__Name',
                             community_name='Test Name')

    assert response.status_code == 302
    community = Community.query.one()
    assert community.name == 'test_name'
    assert community.ap_profile_id.endswith('/c/test_name')
    assert community.title == 'Test Name'


def test_a_url_typed_with_a_c_prefix_is_accepted(app, creator):
    """People paste the path rather than the name."""
    client, token, founder = creator

    response, _render = _add(app, client, token, url='/c/pasted')

    assert response.status_code == 302
    assert Community.query.one().name == 'pasted'


@pytest.mark.parametrize('typed, message', [
    ('has-a-hyphen', '- cannot be in Url. Use _ instead?'),
    ('has a space', 'Community urls can only contain letters, numbers, and underscores.'),
    ('', 'Url is required.'),
])
def test_the_url_rules_are_reported_as_field_errors(app, creator, typed,
                                                    message):
    client, token, founder = creator

    response, render = _add(app, client, token, url=typed)

    assert response.status_code == 200
    assert str(render.call_args.kwargs['form'].url.errors[0]) == message


def test_a_name_taken_by_a_user_is_refused(app, creator):
    """Communities and local users share one namespace."""
    client, token, founder = creator
    make_user(instance(), 'takenname', local=True)
    db.session.commit()

    response, render = _add(app, client, token, url='takenname')

    assert response.status_code == 200
    assert str(render.call_args.kwargs['form'].url.errors[0]) == \
        'This name is in use already.'


def test_a_name_taken_by_a_deleted_user_says_so(app, creator):
    """The name is spent for good rather than in use, so the message is another one."""
    client, token, founder = creator
    gone = make_user(instance(), 'goneuser', local=True)
    gone.deleted = True
    db.session.commit()

    response, render = _add(app, client, token, url='goneuser')

    assert str(render.call_args.kwargs['form'].url.errors[0]) == \
        'This name was used in the past and cannot be reused.'


def test_creating_a_community_makes_the_creator_its_owner(app, creator):
    """Without an owner only the instance's staff could administer it."""
    client, token, founder = creator

    _add(app, client, token, url='mine')

    community = Community.query.one()
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=founder.id).one()
    assert (membership.is_owner, membership.is_moderator) == (True, True)


def test_a_federating_community_gets_a_keypair(app, creator):
    """It signs its activities."""
    client, token, founder = creator

    _add(app, client, token, url='federated')

    community = Community.query.one()
    assert community.private_key and community.public_key


def test_a_local_only_community_gets_no_keypair(app, creator):
    """It has nothing to sign. It may also restrict who can invite, which a federating community may not."""
    client, token, founder = creator

    _add(app, client, token, url='localonly', local_only='y', invitations='2')

    community = Community.query.one()
    assert (community.private_key, community.public_key) == (None, None)
    assert community.local_only is True
    assert community.invitations == 2


def test_a_private_community_is_local_only_and_hidden(app, creator):
    """`private` forces the other three settings."""
    client, token, founder = creator

    _add(app, client, token, url='secret', private='y')

    community = Community.query.one()
    assert (community.private, community.local_only) == (True, True)
    assert (community.show_popular, community.show_all) == (False, False)


def test_a_public_community_shows_in_the_listings(app, creator):
    """`invitations` is reset too, because a public community cannot restrict them."""
    client, token, founder = creator

    _add(app, client, token, url='public', invitations='4')

    community = Community.query.one()
    assert (community.private, community.show_popular, community.show_all) == \
        (False, True, True)
    assert community.invitations == 0


def test_creation_is_refused_when_restricted_to_admins(app, db_session):
    local = instance()
    make_user(local, 'founder', local=True)
    ordinary = make_user(local, 'ordinary', local=True)
    able_to_create(ordinary)
    site = db.session.get(Site, 1)
    site.community_creation_admin_only = True
    db.session.commit()
    client = app.test_client()
    login(client, ordinary)
    csrf(app, client)

    with patch('app.community.routes.flash') as flashed:
        response = client.get(url(app, 'community.add_local'))

    assert response.status_code == 302
    assert 'restricted to admins' in flashed.call_args.args[0]
    assert Community.query.count() == 0


def test_a_banned_user_cannot_create_a_community(app, db_session):
    local = instance()
    make_user(local, 'founder', local=True)
    banned = make_user(local, 'banned', local=True)
    able_to_create(banned)
    banned.banned = True
    site = db.session.get(Site, 1)
    site.community_creation_admin_only = False
    db.session.commit()
    client = app.test_client()
    login(client, banned)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.task_selector'):
            client.post(url(app, 'community.add_local'),
                        data=_add_payload(token, url='spam'),
                        content_type='multipart/form-data')

    assert Community.query.count() == 0


@pytest.mark.parametrize('enable_nsfl, expected', [(True, True), (False, False)])
def test_a_local_community_can_be_created_nsfl_where_the_site_allows_it(app, creator, enable_nsfl, expected):
    """The site's switch has to win on the server, because the box is only disabled in the browser."""
    client, token, founder = creator
    site = db.session.get(Site, 1)
    site.enable_nsfl = enable_nsfl
    db.session.commit()

    _add(app, client, token, url='gory', nsfl='y')

    assert Community.query.one().nsfl is expected


def test_the_add_form_renders_on_a_get(app, creator):
    client, token, founder = creator

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.add_local'))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


@pytest.fixture
def owned_community(app, db_session):
    """A community with an owner, an ordinary user who is not in it, and English."""
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    owner = make_user(local, 'owner', local=True)
    ordinary = make_user(local, 'ordinary', local=True)
    community = make_community('general')
    db.session.add(Language(code='und', name='Undetermined'))
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    membership = make_community_member(owner, community, is_moderator=True)
    membership.is_owner = True
    db.session.commit()
    return community, owner, ordinary, english


@pytest.fixture
def owner_client(app, owned_community):
    community, owner, ordinary, english = owned_community
    client = app.test_client()
    login(client, owner)
    return client, csrf(app, client)


def _edit_payload(token, english, **overrides):
    # `topic` is left out: with no Topic in the database its only choice is none, and '0' is refused
    data = {'title': 'General', 'description': '', 'theme': 'disabled',
            'posting_warning': '', 'invitations': '0',
            'languages': str(english.id), 'default_layout': '',
            'default_post_type': 'link', 'downvote_accept_mode': '0',
            'post_url_type': 'friendly', 'submit': 'Save',
            'csrf_token': token, 'icon_file': (io.BytesIO(b''), ''),
            'banner_file': (io.BytesIO(b''), '')}
    data.update(overrides)
    return data


def _edit(app, client, token, community, english, **overrides):
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        with patch('app.shared.community.task_selector'):
            response = client.post(url(app, 'community.community_edit', community_id=community.id),
                                   data=_edit_payload(token, english, **overrides),
                                   content_type='multipart/form-data')
    return response, render


@pytest.mark.parametrize('mark', ['nsfw', 'nsfl'])
@pytest.mark.parametrize('switch, stored, submitted, expected', [
    (True, False, 'y', True), (True, True, None, False),
    (False, False, 'y', False), (False, True, None, False), (False, True, 'y', True)])
def test_the_edit_form_sets_and_clears_a_mark(app, owned_community, owner_client, mark, switch, stored, submitted,
                                              expected):
    """Where the site's switch is off a mark cannot be set. One set before stays ticked in a box that still works, so
    that saving anything else keeps it: a disabled box posts nothing, which would show a community the switch hides."""
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    site = db.session.get(Site, 1)
    setattr(site, f'enable_{mark}', switch)
    setattr(community, mark, stored)
    db.session.commit()
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_edit', community_id=community.id))
    box = render.call_args.kwargs['form'][mark]
    assert box.data is stored and bool((box.render_kw or {}).get('disabled')) is not (switch or stored)

    overrides = {mark: submitted} if submitted else {}
    _edit(app, client, token, community, english, **overrides)

    db.session.expire_all()
    assert getattr(db.session.get(Community, community.id), mark) is expected
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_edit', community_id=community.id))
    assert render.call_args.kwargs['form'][mark].data is expected


def test_a_refused_edit_keeps_what_the_owner_typed(app, owned_community,
                                                   owner_client):
    """Only a GET may fill the form in from the database. Doing it for a refused POST would throw away what was typed.
    """
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    community.title = 'Stored title'
    db.session.commit()

    _response, render = _edit(app, client, token, community, english,
                              title='what the owner typed',
                              default_layout='not-a-real-choice')

    form = render.call_args.kwargs['form']
    assert 'default_layout' in form.errors
    assert form.title.data == 'what the owner typed'
    db.session.expire_all()
    assert db.session.get(Community, community.id).title == 'Stored title'


def test_the_edit_form_is_prefilled_on_a_get(app, owned_community,
                                             owner_client):
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    community.title = 'Stored title'
    community.posting_warning = 'be nice'
    community.nsfw = True
    community.restricted_to_mods = True
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_edit', community_id=community.id))

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    assert form.title.data == 'Stored title'
    assert form.posting_warning.data == 'be nice'
    assert (form.nsfw.data, form.restricted_to_mods.data) == (True, True)


@pytest.mark.usefixtures('nsfw_shown')
def test_an_edit_saves_the_settings(app, owned_community, owner_client):
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    response, _render = _edit(app, client, token, community, english,
                              title='Renamed', description='# about us',
                              posting_warning='read the rules', nsfw='y',
                              restricted_to_mods='y', new_mods_wanted='y')

    if _render.call_args:
        assert _render.call_args.kwargs['form'].errors == {}
    assert response.status_code == 302
    db.session.expire_all()
    updated = db.session.get(Community, community.id)
    assert updated.title == 'Renamed'
    assert '<h1>about us</h1>' in updated.description_html
    assert updated.posting_warning == 'read the rules'
    assert (updated.nsfw, updated.restricted_to_mods, updated.new_mods_wanted) == \
        (True, True, True)


def test_an_edit_saves_every_field_the_form_carries(app, owned_community,
                                                   owner_client):
    """What the form does not carry, the rules and the images, is left alone. Links in the description open in the same
    tab.
    """
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    icon = File(source_url='https://example.com/icon.png', file_path='icon.png')
    db.session.add(icon)
    db.session.commit()
    community.icon_id = icon.id
    community.rules = 'stored rules'
    community.invitations = 3
    db.session.commit()

    response, _render = _edit(app, client, token, community, english,
                              title='Everything', description='see [here](https://example.com)',
                              theme='dillo', ai_generated='y', local_only='y',
                              question_answer='y', invitations='3', default_layout='masonry',
                              default_post_type='discussion', downvote_accept_mode='2',
                              post_url_type='post_id')

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/c/general')
    with client.session_transaction() as session:
        assert ('message', 'Saved') in session['_flashes']
    db.session.expire_all()
    updated = db.session.get(Community, community.id)
    assert updated.title == 'Everything'
    assert updated.description == 'see [here](https://example.com)'
    assert 'target="_blank"' not in updated.description_html
    assert 'href="https://example.com"' in updated.description_html
    assert (updated.theme, updated.ai_generated, updated.local_only,
            updated.question_answer) == ('dillo', True, True, True)
    assert (updated.default_layout, updated.default_post_type,
            updated.downvote_accept_mode, updated.post_url_type) == \
        ('masonry', 'discussion', 2, 'post_id')
    assert (updated.private, updated.invitations) == (False, 0)
    assert updated.rules == 'stored rules'
    assert updated.icon_id == icon.id


def test_making_a_community_private_forces_local_only(app, owned_community,
                                                      owner_client):
    """A community made private later must stop federating and leave the listings too."""
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    _edit(app, client, token, community, english, private='y')

    db.session.expire_all()
    updated = db.session.get(Community, community.id)
    assert (updated.private, updated.local_only) == (True, True)
    assert (updated.show_popular, updated.show_all) == (False, False)


def test_an_edit_replaces_the_language_list(app, owned_community,
                                            owner_client):
    """The undetermined language is always added back. Without it the community would refuse a post that names no
    language.
    """
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    _edit(app, client, token, community, english)

    db.session.expire_all()
    codes = sorted(language.code
                   for language in db.session.get(Community, community.id).languages)
    assert codes == ['en', 'und']


def test_an_ordinary_member_cannot_edit_the_community(app, owned_community):
    community, owner, ordinary, english = owned_community
    client = app.test_client()
    login(client, ordinary)
    token = csrf(app, client)

    response, _render = _edit(app, client, token, community, english,
                              title='hijacked')

    assert response.status_code == 401
    db.session.expire_all()
    assert db.session.get(Community, community.id).title != 'hijacked'


def test_a_moderator_can_edit_the_community(app, owned_community):
    """Editing is open to any moderator, but deleting and ownership are not."""
    community, owner, ordinary, english = owned_community
    moderator = make_user(instance(), 'moderator', local=True)
    db.session.commit()
    make_community_member(moderator, community, is_moderator=True)
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    response, _render = _edit(app, client, token, community, english,
                              title='moderator renamed it')

    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(Community, community.id).title == 'moderator renamed it'


def test_editing_a_community_that_does_not_exist_is_a_404(app, owned_community,
                                                          owner_client):
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    assert client.get(url(app, 'community.community_edit', community_id=999999)).status_code == 404


def test_creating_a_community_saves_its_icon_and_banner(app, creator):
    client, token, founder = creator
    icon = File(source_url='https://example.com/i.png', file_path='i.png')
    banner = File(source_url='https://example.com/b.png', file_path='b.png')
    db.session.add_all([icon, banner])
    db.session.commit()

    with patch('app.community.routes.save_icon_file', return_value=icon) as save_icon:
        with patch('app.community.routes.save_banner_file', return_value=banner):
            _add(app, client, token, url='withimages',
                 icon_file=(io.BytesIO(b'icon bytes'), 'icon.png'),
                 banner_file=(io.BytesIO(b'banner bytes'), 'banner.png'))

    community = Community.query.one()
    assert save_icon.call_count == 1
    assert (community.icon_id, community.image_id) == (icon.id, banner.id)


def test_an_upload_the_saver_rejects_leaves_the_community_without_one(app,
                                                                      creator):
    client, token, founder = creator

    with patch('app.community.routes.save_icon_file', return_value=None):
        _add(app, client, token, url='noicon',
             icon_file=(io.BytesIO(b'not an image'), 'icon.png'))

    assert Community.query.one().icon_id is None


def test_creating_a_community_stores_the_chosen_languages(app, creator):
    """The undetermined language is always added."""
    client, token, founder = creator
    english = Language.query.filter_by(code='en').one()

    _add(app, client, token, url='multilingual', languages=str(english.id))

    codes = sorted(language.code for language in Community.query.one().languages)
    assert codes == ['en', 'und']


def test_announcing_a_new_community_is_optional(app, creator):
    """`publicize` posts the new community to another community that lists them."""
    client, token, founder = creator

    with patch('app.community.routes.publicize_community') as publicize:
        _add(app, client, token, url='quiet')
    assert publicize.call_args_list == []

    with patch('app.community.routes.publicize_community') as publicize:
        _add(app, client, token, url='loud', publicize='y')
    assert publicize.call_args.args[0].name == 'loud'


@pytest.fixture
def searcher(app, db_session):
    local = instance()
    founder = make_user(local, 'founder', local=True)
    able_to_create(founder)
    db.session.commit()
    client = app.test_client()
    login(client, founder)
    return client, csrf(app, client), founder


def _search(app, client, token, address, **patches):
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.post(url(app, 'community.add_remote'),
                               data={'address': address, 'submit': 'Search',
                                     'csrf_token': token})
    return response, render


@pytest.mark.parametrize('address, expected_handle', [
    ('!books@remote.example', '!books@remote.example'),
    ('https://remote.example/c/books', '!books@remote.example'),
])
def test_each_reachable_address_format_resolves_to_a_handle(app, searcher,
                                                            address,
                                                            expected_handle):
    """The form lets only `!name@host` and URLs through to the route."""
    client, token, founder = searcher
    found = make_community('books', host='remote.example')
    db.session.commit()

    with patch('app.community.routes.search_for_community',
               return_value=found) as search:
        _search(app, client, token, address)

    assert search.call_args.args == (expected_handle,)


@pytest.mark.parametrize('address, message', [
    ('books@remote.example', 'Address must start with !'),
    ('nonsense', 'Address must start with !'),
    ('!noatsign', 'Address must include @'),
    ('!has/slash@remote.example', '/ cannot be in address'),
])
def test_the_form_refuses_an_address_it_cannot_parse(app, searcher, address,
                                                     message):
    client, token, founder = searcher

    with patch('app.community.routes.search_for_community') as search:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            response = client.post(url(app, 'community.add_remote'),
                                   data={'address': address, 'submit': 'Search',
                                         'csrf_token': token})

    assert response.status_code == 200
    assert str(render.call_args.kwargs['form'].address.errors[0]) == message
    assert search.call_args_list == [], 'a refused address still reached the lookup'


def test_the_search_page_renders_on_a_get(app, searcher):
    client, token, founder = searcher

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.add_remote'))

    assert response.status_code == 200
    assert render.call_args.kwargs['new_community'] is None


def test_a_blocked_instance_says_so(app, searcher):
    """search_for_community raises for an instance this one has blocked, and that must not look like a failed lookup.
    """
    client, token, founder = searcher

    with patch('app.community.routes.search_for_community',
               side_effect=Exception('that instance is blocked.')):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client.post(url(app, 'community.add_remote'),
                            data={'address': '!x@blocked.example',
                                  'submit': 'Search', 'csrf_token': token})

    assert 'that instance is blocked' in str(flashed.call_args_list[0].args[0])


@pytest.mark.parametrize('error, expected', [
    ('connection refused', "Couldn't reach that server, try again later."),
    ('that instance is blocked.', 'Sorry, that instance is blocked'),
])
def test_a_search_that_fails_says_why_and_not_also_not_found(app, searcher, error, expected):
    client, token, founder = searcher

    with patch('app.community.routes.search_for_community', side_effect=Exception(error)):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client.post(url(app, 'community.add_remote'),
                            data={'address': '!x@far.example',
                                  'submit': 'Search', 'csrf_token': token})

    assert len(flashed.call_args_list) == 1
    assert expected in str(flashed.call_args.args[0])


@pytest.mark.parametrize('enable_nsfw, expected', [
    (True, 'Community not found.'),
    (False, 'Community not found. If you are searching for a nsfw community '
            'it is blocked by this instance.'),
])
def test_a_community_that_cannot_be_found_says_why(app, searcher, enable_nsfw,
                                                   expected):
    """Where NSFW is off, "not found" often means "refused". The test compares whole messages because the longer one
    begins with the shorter one.
    """
    client, token, founder = searcher
    site = db.session.get(Site, 1)
    site.enable_nsfw = enable_nsfw
    db.session.commit()

    with patch('app.community.routes.search_for_community', return_value=None):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client.post(url(app, 'community.add_remote'),
                            data={'address': '!x@remote.example',
                                  'submit': 'Search', 'csrf_token': token})

    assert str(flashed.call_args_list[0].args[0]) == expected


def test_a_banned_community_is_flagged_when_found(app, searcher):
    """The search succeeds, but the community cannot be used."""
    client, token, founder = searcher
    found = make_community('banned_one', host='remote.example')
    found.banned = True
    db.session.commit()

    with patch('app.community.routes.search_for_community', return_value=found):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client.post(url(app, 'community.add_remote'),
                            data={'address': '!banned_one@remote.example',
                                  'submit': 'Search', 'csrf_token': token})

    assert 'is banned from' in str(flashed.call_args_list[0].args[0])


def test_adding_remote_communities_can_be_restricted(app, db_session):
    """The setting `allow_default_user_add_remote_community`."""
    from app.utils import set_setting

    local = instance()
    make_user(local, 'founder', local=True)
    ordinary = make_user(local, 'ordinary', local=True)
    able_to_create(ordinary)
    set_setting('allow_default_user_add_remote_community', False)
    client = app.test_client()
    login(client, ordinary)

    with patch('app.community.routes.flash') as flashed:
        response = client.get(url(app, 'community.add_remote'))

    assert response.status_code == 302
    assert 'restricted to admin and staff' in flashed.call_args.args[0]


def test_a_banned_user_cannot_search_for_remote_communities(app, db_session):
    local = instance()
    make_user(local, 'founder', local=True)
    banned = make_user(local, 'banned', local=True)
    able_to_create(banned)
    banned.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, banned)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_remote'))

    assert render.call_args_list == []


def test_deleting_a_local_community_bans_it_and_records_the_reason(
        app, owned_community, owner_client):
    """Deleting a community destroys everybody's posts in it, so the modlog has to say who did it."""
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    with patch('app.community.util.add_to_modlog') as modlog:
        response = client.post(
            url(app, 'community.community_delete', community_id=community.id),
            data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 302
    assert modlog.call_args.args == ('delete_community',)
    assert owner.user_name in modlog.call_args.kwargs['reason']
    community_id = community.id
    db.session.expire_all()   # the delete ran in the task's own session
    assert db.session.get(Community, community_id) is None


def test_the_delete_form_renders_on_a_get(app, owned_community, owner_client):
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_delete',
                                  community_id=community.id))

    assert response.status_code == 200
    assert render.call_args.kwargs['community'].id == community.id
    assert db.session.get(Community, community.id) is not None


def test_an_ordinary_member_cannot_delete_the_community(app, owned_community):
    community, owner, ordinary, english = owned_community
    client = app.test_client()
    login(client, ordinary)
    token = csrf(app, client)

    response = client.post(
        url(app, 'community.community_delete', community_id=community.id),
        data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 401
    assert db.session.get(Community, community.id) is not None


def test_a_plain_moderator_cannot_delete_the_community(app, owned_community):
    """Unlike editing, deleting needs an owner."""
    community, owner, ordinary, english = owned_community
    moderator = make_user(instance(), 'moderator', local=True)
    db.session.commit()
    make_community_member(moderator, community, is_moderator=True)
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    response = client.post(
        url(app, 'community.community_delete', community_id=community.id),
        data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 401
    assert db.session.get(Community, community.id) is not None


def test_a_banned_owner_cannot_delete_the_community(app, owned_community):
    community, owner, ordinary, english = owned_community
    owner.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, owner)
    token = csrf(app, client)

    client.post(url(app, 'community.community_delete', community_id=community.id),
                data={'submit': 'Delete', 'csrf_token': token})

    assert db.session.get(Community, community.id) is not None


def test_deleting_a_community_that_does_not_exist_is_a_404(app,
                                                           owned_community,
                                                           owner_client):
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    assert client.get(url(app, 'community.community_delete',
                          community_id=999999)).status_code == 404


def test_a_banned_owner_cannot_edit_the_community(app, owned_community):
    community, owner, ordinary, english = owned_community
    community.title = 'Stored title'
    owner.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, owner)
    token = csrf(app, client)

    _edit(app, client, token, community, english, title='changed anyway')

    db.session.expire_all()
    assert db.session.get(Community, community.id).title == 'Stored title'


@pytest.mark.parametrize('field, column, saver', [
    ('icon_file', 'icon_id', 'save_icon_file'),
    ('banner_file', 'image_id', 'save_banner_file'),
])
def test_replacing_an_image_removes_the_old_one(app, owned_community,
                                                owner_client, field, column,
                                                saver):
    """Both its row and its files go."""
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    old = File(source_url='https://example.com/old.png', file_path='old.png')
    new = File(source_url='https://example.com/new.png', file_path='new.png')
    db.session.add_all([old, new])
    db.session.commit()
    setattr(community, column, old.id)
    db.session.commit()
    old_id = old.id

    with patch.object(File, 'delete_from_disk') as delete_from_disk:
        with patch(f'app.shared.community.{saver}', return_value=new):
            _edit(app, client, token, community, english,
                  **{field: (io.BytesIO(b'bytes'), 'new.png')})

    assert delete_from_disk.call_count == 1
    db.session.expire_all()
    assert getattr(db.session.get(Community, community.id), column) == new.id
    assert db.session.get(File, old_id) is None


@pytest.mark.parametrize('field, column, saver', [
    ('icon_file', 'icon_id', 'save_icon_file'),
    ('banner_file', 'image_id', 'save_banner_file'),
])
def test_an_upload_the_saver_rejects_leaves_the_old_image_alone(
        app, owned_community, owner_client, field, column, saver):
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    old = File(source_url='https://example.com/old.png', file_path='old.png')
    db.session.add(old)
    db.session.commit()
    setattr(community, column, old.id)
    db.session.commit()

    with patch.object(File, 'delete_from_disk') as delete_from_disk:
        with patch(f'app.shared.community.{saver}', return_value=None):
            _edit(app, client, token, community, english,
                  **{field: (io.BytesIO(b'not an image'), 'new.png')})

    assert delete_from_disk.call_args_list == []
    db.session.expire_all()
    assert getattr(db.session.get(Community, community.id), column) == old.id


@pytest.mark.parametrize('field, column, saver', [
    ('icon_file', 'icon_id', 'save_icon_file'),
    ('banner_file', 'image_id', 'save_banner_file'),
])
def test_adding_a_first_image_deletes_nothing(app, owned_community,
                                              owner_client, field, column,
                                              saver):
    community, owner, ordinary, english = owned_community
    client, token = owner_client
    new = File(source_url='https://example.com/new.png', file_path='new.png')
    db.session.add(new)
    db.session.commit()

    with patch.object(File, 'delete_from_disk') as delete_from_disk:
        with patch(f'app.shared.community.{saver}', return_value=new):
            _edit(app, client, token, community, english,
                  **{field: (io.BytesIO(b'bytes'), 'new.png')})

    assert delete_from_disk.call_args_list == []
    db.session.expire_all()
    assert getattr(db.session.get(Community, community.id), column) == new.id


def test_changing_the_topic_updates_both_counts(app, owned_community,
                                                owner_client):
    """The stored counts start out wrong, so only a real recount gives the right ones."""
    from app.models import Topic

    community, owner, ordinary, english = owned_community
    client, token = owner_client
    old_topic = Topic(name='Old', machine_name='old', num_communities=99)
    new_topic = Topic(name='New', machine_name='new', num_communities=99)
    db.session.add_all([old_topic, new_topic])
    db.session.commit()
    community.topic_id = old_topic.id
    db.session.commit()

    _edit(app, client, token, community, english, topic=str(new_topic.id))

    db.session.expire_all()
    assert db.session.get(Community, community.id).topic_id == new_topic.id
    assert db.session.get(Topic, new_topic.id).num_communities == 1
    assert db.session.get(Topic, old_topic.id).num_communities == 0


def test_clearing_the_topic_updates_the_old_count(app, owned_community,
                                                  owner_client):
    """The form offers -1 for no topic, which is stored as None."""
    from app.models import Topic

    community, owner, ordinary, english = owned_community
    client, token = owner_client
    old_topic = Topic(name='Old', machine_name='old', num_communities=99)
    db.session.add(old_topic)
    db.session.commit()
    community.topic_id = old_topic.id
    db.session.commit()

    _edit(app, client, token, community, english, topic='-1')

    db.session.expire_all()
    assert db.session.get(Community, community.id).topic_id is None
    assert db.session.get(Topic, old_topic.id).num_communities == 0


def test_an_edit_that_does_not_move_the_community_leaves_the_counts(
        app, owned_community, owner_client):
    """The stored count is wrong on purpose, so a recount would show."""
    from app.models import Topic

    community, owner, ordinary, english = owned_community
    client, token = owner_client
    topic = Topic(name='Same', machine_name='same', num_communities=99)
    db.session.add(topic)
    db.session.commit()
    community.topic_id = topic.id
    db.session.commit()

    _edit(app, client, token, community, english, topic=str(topic.id))

    db.session.expire_all()
    assert db.session.get(Topic, topic.id).num_communities == 99


def test_an_edit_federates_and_clears_the_membership_caches(app,
                                                            owned_community,
                                                            owner_client):
    """The task is how other servers learn of the change. The caches decide what the owner's own sidebar shows."""
    community, owner, ordinary, english = owned_community
    client, token = owner_client

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.shared.community.task_selector') as task:
            with patch('app.shared.community.cache.delete_memoized') as delete_memoized:
                client.post(url(app, 'community.community_edit',
                                community_id=community.id),
                            data=_edit_payload(token, english, title='Renamed'),
                            content_type='multipart/form-data')

    assert task.call_args.args == ('edit_community',)
    assert task.call_args.kwargs['community_id'] == community.id
    assert delete_memoized.call_count >= 3


@pytest.fixture
def remote_community(app, db_session):
    """`community_move` asks this instance's admins to take over a community hosted elsewhere, so it needs a remote
    one.
    """
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    requester = make_user(local, 'requester', local=True)
    requester.email = 'requester@example.com'
    remote = make_community('elsewhere', host='remote.example')
    # a community with an ap_id that is not ours is remote
    remote.ap_id = 'elsewhere@remote.example'
    remote.instance_id = instance('remote.example', 'lemmy').id
    site = db.session.get(Site, 1)
    site.contact_email = 'admin@test.piefed.local'
    db.session.commit()
    assert not remote.is_local()
    # a remote community is only found by its full handle, which link() returns
    assert '@' in remote.link()

    client = app.test_client()
    login(client, requester)
    return client, csrf(app, client), remote, requester


def test_requesting_a_move_emails_the_admins_and_notifies_them(
        app, remote_community):
    """User 1's unread counter is raised with raw SQL, separately from the Notification."""
    from app.models import Notification

    client, token, remote, requester = remote_community
    before = db.session.get(User, 1).unread_notifications or 0

    with patch('app.community.routes.send_email') as send_email:
        with patch('app.community.routes.render_template', return_value='rendered'):
            response = client.post(
                url(app, 'community.community_move', actor=remote.link()),
                data={'post_link': 'https://remote.example/post/1',
                      # DataRequired on a BooleanField means it must be ticked
                      'old_community_locked': 'y',
                      'submit': 'Request', 'csrf_token': token})

    assert response.status_code == 200
    assert send_email.call_count == 1
    assert send_email.call_args.args[2] == 'admin@test.piefed.local'
    assert send_email.call_args.args[5] == 'requester@example.com'
    notification = Notification.query.filter_by(user_id=1).one()
    assert notification.subtype == 'community_move_request'
    assert notification.url == f'/admin/community/{remote.id}/move/{requester.id}'
    db.session.expire_all()
    assert db.session.get(User, 1).unread_notifications == before + 1


def test_the_move_form_renders_on_a_get(app, remote_community):
    client, token, remote, requester = remote_community

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_move',
                                  actor=remote.link()))

    assert response.status_code == 200
    assert render.call_args.kwargs['community'].id == remote.id
    from app.models import Notification
    assert Notification.query.count() == 0


def test_a_local_community_cannot_be_moved(app, remote_community):
    """There is nothing to move, and the request would email the admins about their own instance."""
    client, token, remote, requester = remote_community
    local_community = make_community('ourown')
    db.session.commit()

    with patch('app.community.routes.send_email') as send_email:
        response = client.get(url(app, 'community.community_move',
                                  actor=local_community.name))

    assert response.status_code == 404
    assert send_email.call_args_list == []


def test_moving_a_community_that_does_not_exist_is_a_404(app,
                                                          remote_community):
    client, token, remote, requester = remote_community

    assert client.get(url(app, 'community.community_move',
                          actor='no-such-community')).status_code == 404


def test_a_banned_user_cannot_request_a_move(app, remote_community):
    client, token, remote, requester = remote_community
    requester.banned = True
    db.session.commit()

    with patch('app.community.routes.send_email') as send_email:
        client.post(url(app, 'community.community_move', actor=remote.link()),
                    data={'post_link': 'https://remote.example/post/1',
                          'old_community_locked': 'y',
                          'submit': 'Request', 'csrf_token': token})

    assert send_email.call_args_list == []


def test_add_local_falls_back_when_the_request_hook_has_not_set_g_site(
        app, creator):
    """The route reads site 1 itself when `g.site` is missing. `g` is patched only in the route's module, because
    removing the attribute from the real one would break the rest of the request too.
    """
    from types import SimpleNamespace

    client, token, founder = creator

    with patch('app.community.routes.g', SimpleNamespace()):
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            response = client.get(url(app, 'community.add_local'))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


@pytest.mark.parametrize('field', ['icon_file', 'banner_file'])
def test_an_image_that_is_not_accepted_is_a_400_not_a_500(app, creator, monkeypatch, field):
    """The upload is removed, and no community is made."""
    import os

    client, token, founder = creator
    monkeypatch.setattr('app.community.util.gibberish', lambda length: 'refusedupload00')
    response, render = _add(app, client, token, **{field: (io.BytesIO(b'not an image at all'), 'picture.png')})

    assert response.status_code == 400
    assert Community.query.filter_by(name='brandnew').count() == 0
    assert not os.path.exists('app/static/media/communities/re/fu/refusedupload00.png')


def _a_png():
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 20, 30)).save(buffer, format='PNG')
    buffer.seek(0)
    return buffer


def _use_s3(app, monkeypatch, bucket):
    """The S3 settings that storing and deleting files read, pointed at the moto bucket."""
    for key, value in (('S3_ACCESS_KEY', 'test-key'), ('S3_ACCESS_SECRET', 'test-secret'),
                       ('S3_ENDPOINT', 'https://s3.amazonaws.com'), ('S3_REGION', 'us-east-1'),
                       ('S3_BUCKET', bucket), ('S3_PUBLIC_URL', 'cdn.example.test')):
        monkeypatch.setitem(app.config, key, value)


def _stored_anywhere(name, directory='communities'):
    """Every file written for the random name `name`, in its media directory or left in app/static/tmp on the way to
    S3. The directories are exact because app/static/media is too big to walk.
    """
    import glob

    return (glob.glob(f'app/static/media/{directory}/{name[0:2]}/{name[2:4]}/{name}*')
            + glob.glob(f'app/static/tmp/{name}*'))


@pytest.mark.parametrize('storage', ['local', 's3'])
def test_an_icon_stored_before_its_banner_is_refused_is_removed(app, creator, monkeypatch, request, storage):
    """The icon is stored first. When the banner is then refused no community is made and nothing refers to the icon,
    so all its sizes have to go again.
    """
    import boto3

    client, token, founder = creator
    if storage == 's3':
        bucket = request.getfixturevalue('s3_bucket')
        _use_s3(app, monkeypatch, bucket)
    names = iter(['storediconfile', 'refusedbanner0'])
    monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')

    response, render = _add(app, client, token, icon_file=(_a_png(), 'icon.png'),
                            banner_file=(io.BytesIO(b'not an image at all'), 'banner.png'))

    assert response.status_code == 400
    assert Community.query.filter_by(name='brandnew').count() == 0
    assert _stored_anywhere('storediconfile0') == _stored_anywhere('refusedbanner00') == []
    if storage == 's3':
        assert boto3.client('s3', region_name='us-east-1').list_objects_v2(Bucket=bucket).get('Contents', []) == []


def test_a_refused_banner_alone_deletes_nothing_else(app, creator, monkeypatch):
    client, token, founder = creator
    monkeypatch.setattr('app.community.util.gibberish', lambda length: 'refusedbanner00')

    with patch.object(File, 'delete_from_disk') as delete_from_disk:
        response, render = _add(app, client, token, banner_file=(io.BytesIO(b'not an image at all'), 'banner.png'))

    assert response.status_code == 400
    assert delete_from_disk.call_args_list == []


def _an_old_icon(storage, bucket=None):
    """An icon the community already has, both sizes really present on disk or in the moto bucket."""
    import os

    import boto3

    names = ('communities/ol/di/oldiconfile0.png', 'communities/ol/di/oldiconfile0_thumbnail.webp')
    if storage == 's3':
        s3 = boto3.client('s3', region_name='us-east-1')
        for key in names:
            s3.put_object(Bucket=bucket, Key=key, Body=b'old icon')
        paths = [f'https://cdn.example.test/{key}' for key in names]
    else:
        os.makedirs('app/static/media/communities/ol/di', exist_ok=True)
        paths = [f'app/static/media/{key}' for key in names]
        for path in paths:
            with open(path, 'wb') as stored:
                stored.write(b'old icon')
    old = File(file_path=paths[0], thumbnail_path=paths[1], file_name='oldiconfile0.png')
    db.session.add(old)
    db.session.commit()
    return old


def _old_icon_still_stored(storage, bucket=None):
    import os

    import boto3

    if storage == 's3':
        contents = boto3.client('s3', region_name='us-east-1').list_objects_v2(Bucket=bucket).get('Contents', [])
        return sorted(item['Key'] for item in contents) == ['communities/ol/di/oldiconfile0.png',
                                                           'communities/ol/di/oldiconfile0_thumbnail.webp']
    return all(os.path.exists(f'app/static/media/communities/ol/di/oldiconfile0{rest}')
               for rest in ('.png', '_thumbnail.webp'))


@pytest.mark.parametrize('uploads', ['icon and banner', 'banner'])
@pytest.mark.parametrize('storage', ['local', 's3'])
def test_a_refused_banner_leaves_the_edited_communitys_icon_as_it_was(app, owned_community, owner_client,
                                                                      monkeypatch, request, storage, uploads):
    """The old files may only go once both new images are stored. Otherwise a refused banner would roll the community
    back to an icon whose files are gone. The new icon is removed again.
    """
    import os

    community, owner, ordinary, english = owned_community
    client, token = owner_client
    bucket = None
    if storage == 's3':
        bucket = request.getfixturevalue('s3_bucket')
        _use_s3(app, monkeypatch, bucket)
    old = _an_old_icon(storage, bucket)
    community.icon_id = old.id
    db.session.commit()
    old_id = old.id
    names = iter(['storediconfile', 'refusedbanner0'] if uploads == 'icon and banner' else ['refusedbanner0'])
    monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')
    files = {'banner_file': (io.BytesIO(b'not an image at all'), 'banner.png')}
    if uploads == 'icon and banner':
        files['icon_file'] = (_a_png(), 'icon.png')

    try:
        response, render = _edit(app, client, token, community, english, **files)

        assert response.status_code == 400
        db.session.expire_all()
        assert db.session.get(Community, community.id).icon_id == old_id
        assert db.session.get(File, old_id) is not None
        assert _old_icon_still_stored(storage, bucket)
        assert _stored_anywhere('storediconfile0') == _stored_anywhere('refusedbanner00') == []
    finally:
        for rest in ('.png', '_thumbnail.webp'):
            path = f'app/static/media/communities/ol/di/oldiconfile0{rest}'
            if os.path.exists(path):
                os.unlink(path)


@pytest.mark.parametrize('storage', ['local', 's3'])
def test_replacing_both_images_deletes_the_old_ones_once_the_new_ones_are_in(app, owned_community, owner_client,
                                                                             monkeypatch, request, storage):
    import boto3

    community, owner, ordinary, english = owned_community
    client, token = owner_client
    bucket = None
    if storage == 's3':
        bucket = request.getfixturevalue('s3_bucket')
        _use_s3(app, monkeypatch, bucket)
    old_icon = _an_old_icon(storage, bucket)
    old_banner = File(file_path='app/static/media/communities/ol/db/oldbanner.png', file_name='oldbanner.png')
    db.session.add(old_banner)
    db.session.commit()
    community.icon_id, community.image_id = old_icon.id, old_banner.id
    db.session.commit()
    old_ids = (old_icon.id, old_banner.id)
    names = iter(['newiconfile000', 'newbannerfile0'])
    monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')

    response, render = _edit(app, client, token, community, english, icon_file=(_a_png(), 'icon.png'),
                             banner_file=(_a_png(), 'banner.png'))

    assert response.status_code == 302
    db.session.expire_all()
    edited = db.session.get(Community, community.id)
    assert edited.icon.file_name.startswith('newiconfile0000')
    assert edited.image.file_name.startswith('newbannerfile00')
    assert [db.session.get(File, file_id) for file_id in old_ids] == [None, None]
    if storage == 's3':
        contents = boto3.client('s3', region_name='us-east-1').list_objects_v2(Bucket=bucket).get('Contents', [])
        assert not [item['Key'] for item in contents if 'oldiconfile0' in item['Key']]
    else:
        assert _stored_anywhere('oldiconfile0') == []
    edited.icon.delete_from_disk(purge_cdn=False)
    edited.image.delete_from_disk(purge_cdn=False)


def test_an_address_that_does_not_parse_finds_nothing(app, searcher):
    client, token, founder = searcher

    response, render = _search(app, client, token, 'HTTPS://[remote.example/c/books')

    assert response.status_code == 200
    assert render.call_args.kwargs['new_community'] is None
