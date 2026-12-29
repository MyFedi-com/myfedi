"""Running a community through the C2S API (docs/superpowers/specs/2026-12-28-c2s-communities-design.md): what making
one takes (R1), what a member may do to a community (R2), its settings (R3) and moderators (R4); making one (W1),
deleting one (W3), its moderators (W4) and owners (W5), and its flairs (W6), each through the website's own code.
"""
import json
from datetime import timedelta
from itertools import count

import pytest
from flask import current_app
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import BadRequest

import app.activitypub.actor as activitypub_actor
import app.shared.community as shared_community
from app import db
from app.activitypub import c2s, c2s_communities, c2s_media, routes
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.models import ActivityPubLog, Blocklist, Community, CommunityFlair, CommunityFlairBlock, CommunityMember, \
    File, Instance, Language, ModLog, Notification, Post, Role, RolePermission, Site, User, role_grant, utcnow
from app.oauth_server import tokens
from tests.factories import admin_role, grant_role, make_community, make_community_member, make_local_feed, \
    make_post, make_user

_SERIAL = count()
AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'
BASE = 'https://test.piefed.local'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """`me` owns community `club`, which `mod` moderates and `member` belongs to; `admin` holds the Admin role;
    `stranger` has nothing to do with it. Everyone is a week old. `tasks` records what would tell other servers, and
    `deleted` the deletions queued; any fetch of a URL fails the test."""
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    tasks, deleted = [], []
    for module in (shared_community, c2s_communities):
        monkeypatch.setattr(module, 'task_selector', lambda name, **kwargs: tasks.append((name, kwargs)))
    monkeypatch.setattr(c2s_communities.delete_community_task, 'delay',
                        lambda community_id, user_id: deleted.append((community_id, user_id)))
    for code, name in (('und', 'Undetermined'), ('en', 'English'), ('fr', 'French')):
        if Language.query.filter_by(code=code).first() is None:
            db.session.add(Language(code=code, name=name))
    site = db.session.get(Site, 1)
    site.community_creation_admin_only = False
    site.enable_nsfw = site.enable_nsfl = True
    db.session.commit()
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    people = {name: make_user(None, f'run34{name}', local=True, with_keys=True)
              for name in ('me', 'mod', 'member', 'admin', 'stranger')}
    for person in people.values():
        person.ap_profile_id = f'{BASE}/u/{person.user_name}'
        person.created = utcnow() - timedelta(days=7)
    grant_role(people['admin'], admin_role())
    club = make_community('club34')
    db.session.commit()
    _owner(people['me'], club)
    make_community_member(people['mod'], club, is_moderator=True)
    make_community_member(people['member'], club)
    tokens_by = {name: tokens.issue_token(registered, person, 'read write follow')[0] for name, person in people.items()}
    return {**people, 'club': club, 'app': registered, 'tokens': tokens_by, 'client': app.test_client(),
            'tasks': tasks, 'deleted': deleted, 'site': site}


def _owner(person, community):
    member = make_community_member(person, community, is_moderator=True)
    member.is_owner = True
    db.session.commit()


def _with_permission(person, permission):
    role = Role(name=f'role34-{person.id}-{permission}')
    db.session.add(role)
    db.session.commit()
    db.session.add(RolePermission(role_id=role.id, permission=permission))
    db.session.execute(role_grant.insert().values(user_id=person.id, role_id=role.id))
    db.session.commit()


def _send(world, body, who='me', token=None):
    return world['client'].post(f"/u/{world[who].user_name}/outbox", data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {token or world['tokens'][who]}"}, content_type=AS)


def _get(world, path, who='me', token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not False:
        headers['Authorization'] = f"Bearer {token or world['tokens'][who]}"
    return world['client'].get(path.replace(BASE, ''), headers=headers)


def _ok(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error}), response.get_data(as_text=True)


def _token(world, who, scope):
    return tokens.issue_token(world['app'], world[who], scope)[0]


def _fresh(model, key):
    db.session.expire_all()
    return db.session.get(model, key)


def _language(code) -> Language:
    return Language.query.filter_by(code=code).one()


# R1 -------------------------------------------------------------------------------------------------------------------

def _form(world, who='me', **kwargs):
    return _get(world, f"/u/{world[who].user_name}/communities/form", who, **kwargs)


def test_every_actor_names_the_form_and_its_terms_also_in_secure_modes_minimal_document(world):
    document = _get(world, f"/u/{world['me'].user_name}", token=False).get_json()
    assert document['communityForm'] == f"{BASE}/u/{world['me'].user_name}/communities/form"
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    for term in ('communityForm', 'communitySettings', 'moderatorList', 'owners'):
        assert terms[term] == {'@id': f'c2s:{term}', '@type': '@id'}
    assert terms['isOwner'] == {'@id': 'c2s:isOwner', '@type': 'xsd:boolean'}
    assert terms['postingRestrictedToMods']['@id'] == 'https://join-lemmy.org/ns#postingRestrictedToMods'
    assert terms['CommunityForm'] == 'c2s:CommunityForm' and terms['management'] == {'@id': 'c2s:management'}
    assert 'owner' not in terms, "a boolean `owner` would redefine publicKey's"
    assert 'communityForm' in MINIMAL_ACTOR_FIELDS
    for endpoint in ('user_community_form', 'user_community_settings', 'user_community_moderators'):
        assert f'activitypub.{endpoint}' in BEARER_READ_ENDPOINTS


def test_the_form_for_a_member_who_may_make_one(world):
    response = _form(world)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    document = response.get_json()
    assert document['@context'][-1]['mayCreate'] == {'@id': 'c2s:mayCreate', '@type': 'xsd:boolean'}
    del document['@context']
    languages = document.pop('languages')
    assert {'id': _language('en').id, 'name': 'English'} in languages
    assert _language('und').id not in [entry['id'] for entry in languages]
    assert document == {
        'type': 'CommunityForm', 'id': f"{BASE}/u/{world['me'].user_name}/communities/form", 'mayCreate': True,
        'joiningProcesses': [{'value': 0, 'name': 'Anyone can join'},
                             {'value': 2, 'name': 'Invitation by a member required'},
                             {'value': 3, 'name': 'Invitation by moderator required'},
                             {'value': 4, 'name': 'Invitation by owner required'}],
        'nsfwAllowed': True, 'nsflAllowed': True, 'nameMax': 256, 'addressMax': 50, 'descriptionMax': 10000,
        'postingWarningMax': 512, 'flairMax': 50,
        'publicizeDefault': not current_app.debug and not current_app.config['CONTENT_WARNING']}


def test_the_languages_are_the_create_forms_for_the_owner(world):
    world['me'].read_language_ids = [_language('fr').id]
    db.session.commit()
    assert _form(world).get_json()['languages'][0] == {'id': _language('fr').id, 'name': 'French'}


def test_the_site_switches_say_whether_nsfw_and_nsfl_may_be_chosen(world):
    world['site'].enable_nsfw = False
    world['site'].enable_nsfl = False
    db.session.commit()
    document = _form(world).get_json()
    assert (document['nsfwAllowed'], document['nsflAllowed']) == (False, False)


def _unapproved(world):
    world['me'].private_key = None
    world['site'].registration_mode = 'RequireApplication'


def _new(world):
    world['me'].created = utcnow()


def _restricted(world):
    world['site'].community_creation_admin_only = True


@pytest.mark.parametrize('change, notice', [
    (_unapproved, "You can't create a community until your account is verified."),
    (_new, 'Your account is too new to create a community'),
    (_restricted, 'Community creation has been restricted to admins on this site'),
], ids=['unapproved', 'too_new', 'restricted'])
def test_a_member_who_may_not_make_one_is_told_why(world, change, notice):
    change(world)
    db.session.commit()
    document = _form(world).get_json()
    assert (document['mayCreate'], document['notice']) == (False, notice)
    _refused(_send(world, {'type': 'Group', 'name': 'Nope', 'preferredUsername': 'nope34'}), 400, notice)
    assert Community.query.filter_by(name='nope34').first() is None


def test_an_unverified_account_may_not_make_one_unless_the_site_skips_verification(app, world):
    """Such an account holds no working token, so the check is the function's own."""
    world['me'].verified = False
    db.session.commit()
    with app.test_request_context():
        assert c2s_communities.creation_refusal(world['me']) == \
            "You can't create a community until your account is verified."
        from app.utils import set_setting
        set_setting('email_verification', False)
        assert c2s_communities.creation_refusal(world['me']) is None


def test_the_email_and_approval_checks_are_the_members_home_domains(app, world, monkeypatch):
    """Asked of the domain the request is on, a laxer one would be a way round its members' own sign-up rules."""
    asked = []
    monkeypatch.setattr(c2s_communities.domain_config, 'checks_addresses',
                        lambda domain: asked.append(('email', domain)) or True)
    monkeypatch.setattr(c2s_communities.domain_config, 'effective',
                        lambda domain: asked.append(('mode', domain)) or {'registration_mode': 'RequireApplication'})
    world['me'].verified = True
    world['me'].private_key = None
    db.session.commit()
    with app.test_request_context():
        assert c2s_communities.creation_refusal(world['me']) == \
            "You can't create a community until your account is verified."
        home = world['me'].home_domain()
    assert asked == [('mode', home)]
    world['me'].verified = False
    db.session.commit()
    asked.clear()
    with app.test_request_context():
        c2s_communities.creation_refusal(world['me'])
    assert asked == [('email', home)]


def test_an_address_banned_member_may_not_make_one(world, monkeypatch):
    monkeypatch.setattr(c2s_communities, 'user_ip_banned', lambda: True)
    assert _form(world).get_json()['notice'] == 'You have been banned.'


def test_the_gates_that_let_someone_through(world):
    world['site'].community_creation_admin_only = True
    db.session.commit()
    _with_permission(world['me'], 'create local communities')
    assert _form(world).get_json()['mayCreate'] is True
    world['me'].created = utcnow()
    db.session.commit()
    _with_permission(world['me'], 'exempt from account limits')
    assert _form(world).get_json()['mayCreate'] is True


def test_the_form_is_the_owners_alone(world):
    path = f"/u/{world['me'].user_name}/communities/form"
    assert _get(world, path, token=False).status_code == 401
    assert _get(world, path, 'stranger').status_code == 403
    assert _get(world, path, token=_token(world, 'me', 'write')).status_code == 403
    assert _get(world, path, accept='text/html', token=False).status_code == 302


# R2 -------------------------------------------------------------------------------------------------------------------

def _item(world, who, community=None) -> dict:
    community = community or world['club']
    found = _get(world, f"/u/{world[who].user_name}/communities/all?page=true", who).get_json()['orderedItems']
    return next(item for item in found if item['id'] == community.public_url())


def test_an_owner_may_do_everything_to_their_community(world):
    item = _item(world, 'me')
    me, club = world['me'].user_name, world['club'].id
    assert item['management'] == ['edit', 'moderators', 'flair', 'delete']
    assert item['communitySettings'] == f'{BASE}/u/{me}/communities/{club}/settings'
    assert item['moderatorList'] == f'{BASE}/u/{me}/communities/{club}/moderators'


def test_a_moderator_edits_and_runs_flair_and_sees_the_moderators(world):
    item = _item(world, 'mod')
    assert item['management'] == ['edit', 'flair']
    assert 'communitySettings' in item and 'moderatorList' in item


def test_a_member_may_do_nothing_to_it(world):
    assert not {'management', 'communitySettings', 'moderatorList'} & set(_item(world, 'member'))


@pytest.mark.parametrize('permission, acts', [
    ('moderate all communities', ['edit', 'moderators']),
    ('administer all communities', ['flair', 'delete']),
])
def test_an_instance_role_may_what_its_permission_covers(world, permission, acts):
    _with_permission(world['stranger'], permission)
    item = _item(world, 'stranger')
    assert item['management'] == acts
    assert ('communitySettings' in item) is ('edit' in acts)
    assert 'moderatorList' in item


def test_an_admin_may_everything_and_nobody_deletes_a_remote_community(world, app):
    assert _item(world, 'admin')['management'] == ['edit', 'moderators', 'flair', 'delete']
    remote = make_community('away34', host='peer.example')
    remote.ap_id = 'away34@peer.example'
    db.session.commit()
    _owner(world['me'], remote)
    with app.test_request_context():
        assert c2s_communities.management(remote, world['me']) == ['edit', 'moderators', 'flair']


# R3 -------------------------------------------------------------------------------------------------------------------

def _settings(world, who='me', community=None):
    community = community or world['club']
    return _get(world, f"/u/{world[who].user_name}/communities/{community.id}/settings", who)


def test_a_communitys_settings_as_the_edit_form_holds_them(world):
    club = world['club']
    club.description, club.description_html = 'About *us*', '<p>About <em>us</em></p>'
    club.posting_warning, club.nsfw, club.nsfl, club.private, club.local_only = 'Be kind', True, True, True, True
    club.invitations, club.question_answer, club.restricted_to_mods, club.new_mods_wanted = 3, True, True, True
    club.languages.append(_language('en'))
    club.languages.append(_language('und'))
    icon = File(file_path='/static/media/communities/ru/n3/icon.png')
    db.session.add(icon)
    db.session.commit()
    club.icon_id = icon.id
    db.session.commit()
    response = _settings(world)
    assert response.headers['Cache-Control'] == 'private, no-store'
    document = response.get_json()
    del document['@context']
    assert document == {'type': 'Group', 'id': club.public_url(), 'preferredUsername': 'club34', 'name': 'club34',
                        'summary': '<p>About <em>us</em></p>',
                        'source': {'content': 'About *us*', 'mediaType': 'text/markdown'},
                        'postingWarning': 'Be kind', 'sensitive': True, 'nsfl': True, 'localOnly': True,
                        'private': True, 'joiningProcess': 3, 'languages': [_language('en').id],
                        'questionAnswer': True, 'postingRestrictedToMods': True, 'newModsWanted': True,
                        'textForModeratorsOnly': False,
                        'icon': {'type': 'Image', 'url': f'{BASE}/static/media/communities/ru/n3/icon.png'}}


def test_a_bare_communitys_settings(world):
    document = _settings(world).get_json()
    assert (document['summary'], document['source']['content'], document['postingWarning'],
            document['joiningProcess'], document['languages']) == ('', '', '', 0, [])
    assert not {'icon', 'image'} & set(document)


def test_the_stored_nsfw_and_nsfl_marks_are_given_whatever_the_sites_switches_say(world):
    """So an owner can see, and later clear, a mark set before the switch went off."""
    world['club'].nsfw = world['club'].nsfl = True
    world['site'].enable_nsfw = world['site'].enable_nsfl = False
    db.session.commit()
    document = _settings(world).get_json()
    assert (document['sensitive'], document['nsfl']) == (True, True)


def test_the_text_is_for_moderators_only_for_an_instance_role(world):
    _with_permission(world['stranger'], 'moderate all communities')
    assert _settings(world, 'stranger').get_json()['textForModeratorsOnly'] is True


def test_settings_are_refused_to_a_member_and_unknown_for_one_unseen(world):
    _refused(_settings(world, 'member'), 403, 'You are not a moderator of this community')
    secret = make_community('secret34')
    secret.private = True
    db.session.commit()
    assert _settings(world, 'stranger', secret).status_code == 404
    assert _get(world, f"/u/{world['me'].user_name}/communities/999999/settings").status_code == 404
    world['club'].banned = True
    db.session.commit()
    assert _settings(world).status_code == 404


def test_a_moderator_who_hides_nsfw_still_runs_their_nsfw_community(world):
    world['club'].nsfw = True
    world['me'].hide_nsfw = 1
    db.session.commit()
    assert _settings(world).status_code == 200


# R4 -------------------------------------------------------------------------------------------------------------------

def _moderators(world, who='me', collection='moderators', community=None):
    community = community or world['club']
    return _get(world, f"/u/{world[who].user_name}/communities/{community.id}/{collection}", who)


def test_the_moderators_in_id_order_with_what_the_owner_may_do_to_each(world):
    document = _moderators(world).get_json()
    me, club = world['me'].user_name, world['club'].id
    assert document['id'] == f'{BASE}/u/{me}/communities/{club}/moderators'
    assert document['owners'] == f'{BASE}/u/{me}/communities/{club}/owners'
    assert document['totalItems'] == 2
    first, second = document['orderedItems']
    assert (first['id'], first['preferredUsername'], first['isOwner'], first['management']) == \
        (world['me'].public_url(), world['me'].user_name, True, ['removeOwner'])
    assert (second['id'], second['isOwner'], second['management']) == \
        (world['mod'].public_url(), False, ['remove', 'makeOwner'])


def test_the_owners_read_and_another_owners_view(world):
    _owner(world['mod'], world['club'])
    document = _moderators(world, collection='owners').get_json()
    assert document['id'].endswith('/owners')
    assert [item['isOwner'] for item in document['orderedItems']] == [True, True]
    mod_view = _moderators(world, 'mod').get_json()['orderedItems']
    assert [item.get('management') for item in mod_view] == [None, ['removeOwner']]


def test_a_moderator_sees_them_and_may_do_nothing_to_them(world):
    items = _moderators(world, 'mod').get_json()['orderedItems']
    assert [item.get('management') for item in items] == [None, None]


def test_an_instance_moderator_may_remove_owners(world):
    _with_permission(world['stranger'], 'moderate all communities')
    _with_permission(world['stranger'], 'administer all communities')
    items = _moderators(world, 'stranger').get_json()['orderedItems']
    assert [item['management'] for item in items] == [['removeOwner'], ['remove', 'makeOwner']]


def test_banned_and_local_only_moderators_are_left_out(world, monkeypatch):
    world['mod'].banned = True
    db.session.commit()
    assert [item['id'] for item in _moderators(world).get_json()['orderedItems']] == [world['me'].public_url()]
    world['mod'].banned = False
    db.session.commit()
    hidden = world['mod'].id
    real = c2s_communities.without_local_only_actors
    monkeypatch.setattr(c2s_communities, 'without_local_only_actors',
                        lambda query, model: real(query, model).filter(User.id != hidden))
    assert [item['id'] for item in _moderators(world).get_json()['orderedItems']] == [world['me'].public_url()]


def test_the_moderators_are_refused_to_a_member_and_unknown_for_one_unseen(world):
    _refused(_moderators(world, 'member'), 403, 'You are not a moderator of this community')
    secret = make_community('hidden34')
    secret.private = True
    db.session.commit()
    assert _moderators(world, 'stranger', community=secret).status_code == 404


def test_the_runs_reads_are_the_owners_alone(world):
    me, club = world['me'].user_name, world['club'].id
    for path in (f'/u/{me}/communities/{club}/settings', f'/u/{me}/communities/{club}/moderators'):
        assert _get(world, path, token=False).status_code == 401
        assert _get(world, path, 'stranger').status_code == 403
        assert _get(world, path, token=_token(world, 'me', 'read:statuses')).status_code == 403
        assert _get(world, path, accept='text/html', token=False).status_code == 302


# R4's moderator search -------------------------------------------------------------------------------------------------

def _candidates(world, query, who='me', community=None, page=1):
    community = community or world['club']
    return world['client'].get(f"/u/{world[who].user_name}/communities/{community.id}/moderators",
                               query_string={'q': query} if page is None else {'q': query, 'page': page},
                               headers={'Accept': AS, 'Authorization': f"Bearer {world['tokens'][who]}"})


def _found(world, query, who='me') -> list[str]:
    response = _candidates(world, query, who)
    assert response.status_code == 200, response.get_data(as_text=True)
    return [item['id'] for item in response.get_json()['orderedItems']]


def _candidate(name, reputation=0, instance=None) -> User:
    person = make_user(instance, name, local=instance is None)
    if instance is None:
        person.ap_profile_id = f'{BASE}/u/{name}'
    person.reputation = reputation
    db.session.commit()
    return person


def test_the_search_is_offered_to_who_may_add_moderators_as_a_template(world):
    me, club = world['me'].user_name, world['club'].id
    assert _moderators(world).get_json()['search'] == f'{BASE}/u/{me}/communities/{club}/moderators?q={{query}}'
    assert 'search' not in _moderators(world, collection='owners').get_json()
    assert 'search' not in _moderators(world, 'mod').get_json()


def test_it_finds_by_name_an_account_the_people_search_leaves_out(world):
    hermit = _candidate('cand34hermit')
    hermit.searchable = False
    db.session.commit()
    me, club = world['me'].user_name, world['club'].id
    address = f'{BASE}/u/{me}/communities/{club}/moderators?q=D34HERM'
    collection = _candidates(world, 'D34HERM', page=None)
    assert collection.headers['Cache-Control'] == 'private, no-store'
    assert {key: value for key, value in collection.get_json().items() if key != '@context'} == \
        {'type': 'OrderedCollection', 'id': address, 'first': f'{address}&page=1'}
    response = _candidates(world, 'D34HERM')
    assert response.headers['Cache-Control'] == 'private, no-store'
    document = response.get_json()
    assert (document['type'], document['id'], document['partOf']) == \
        ('OrderedCollectionPage', f'{address}&page=1', address)
    assert 'next' not in document
    (item,) = document['orderedItems']
    assert (item['id'], item['preferredUsername'], item['management']) == \
        (hermit.public_url(), 'cand34hermit', ['add'])
    assert item['posts'].startswith(f'{BASE}/u/{me}/')


def test_the_best_reputation_comes_first_and_a_moderator_is_not_offered_again(world):
    low, high = _candidate('cand34low', 1), _candidate('cand34high', 50)
    assert _found(world, 'cand34') == [high.public_url(), low.public_url()]
    items = _candidates(world, 'run34mod').get_json()['orderedItems']
    assert [(item['id'], item.get('management')) for item in items] == [(world['mod'].public_url(), None)]


def test_banned_and_deleted_accounts_are_not_found(world):
    banned, deleted, kept = _candidate('cand34banned'), _candidate('cand34deleted'), _candidate('cand34kept')
    banned.banned = True
    deleted.deleted = True
    db.session.commit()
    assert _found(world, 'cand34') == [kept.public_url()]


def test_an_address_finds_the_remote_account_as_the_websites_does(world):
    instance = Instance.query.filter_by(domain='remote.piefed.test').one()
    far = _candidate('cand34far', instance=instance)
    assert _found(world, 'Cand34Far@Remote.Piefed.Test') == [far.public_url()]
    assert _found(world, 'nobody34@remote.piefed.test') == []


def test_the_search_is_paged_as_the_people_search_is(world, monkeypatch):
    """The Owner, 2026-12-29: paginated, in the people search's numbered pages of OUTBOX_PAGE_SIZE."""
    monkeypatch.setattr(routes, 'OUTBOX_PAGE_SIZE', 2)
    people = [_candidate(f'cand34page{n}', reputation=10 - n) for n in range(5)]
    me, club = world['me'].user_name, world['club'].id
    address = f'{BASE}/u/{me}/communities/{club}/moderators?q=cand34page'
    pages = [_candidates(world, 'cand34page', page=number).get_json() for number in (1, 2, 3)]
    assert [[item['id'] for item in page['orderedItems']] for page in pages] == \
        [[people[0].public_url(), people[1].public_url()], [people[2].public_url(), people[3].public_url()],
         [people[4].public_url()]]
    assert [page.get('next') for page in pages] == [f'{address}&page=2', f'{address}&page=3', None]
    assert _candidates(world, 'cand34page', page='nonsense').get_json()['id'] == f'{address}&page=1'
    assert _candidates(world, '', page=4).get_json()['id'] == \
        f'{BASE}/u/{me}/communities/{club}/moderators?q=&page=4'


@pytest.mark.parametrize('query', ['%', '_', 'cand34%', 'cand_4'])
def test_a_wildcard_in_the_query_is_taken_literally(world, query):
    """Unescaped, `%` would list every account on the server, the unsearchable ones too."""
    _candidate('cand34plain')
    assert _found(world, query) == []


def test_a_name_with_an_underscore_is_still_found(world):
    named = _candidate('cand34_under')
    _candidate('cand34xunder')
    assert _found(world, '34_under') == [named.public_url()]


@pytest.mark.parametrize('query', ['', '   '])
def test_a_blank_query_finds_nobody(world, query):
    _candidate('cand34blank')
    document = _candidates(world, query).get_json()
    assert (document['orderedItems'], 'next' in document) == ([], False)


def test_the_search_is_refused_to_who_may_not_add_moderators(world):
    for who in ('mod', 'member', 'stranger'):
        _refused(_candidates(world, 'run34', who), 403, "You are not allowed to change this community's moderators.")
    _with_permission(world['stranger'], 'moderate all communities')
    assert world['member'].public_url() in _found(world, 'run34', 'stranger')


def test_the_owners_address_ignores_a_query(world):
    response = world['client'].get(f"/u/{world['me'].user_name}/communities/{world['club'].id}/owners",
                                   query_string={'q': 'run34'},
                                   headers={'Accept': AS, 'Authorization': f"Bearer {world['tokens']['me']}"})
    assert [item['id'] for item in response.get_json()['orderedItems']] == [world['me'].public_url()]


def test_an_account_hidden_here_is_not_found(world, monkeypatch):
    hidden = _candidate('cand34hidden')
    kept = _candidate('cand34shown')
    real = c2s_communities.without_local_only_actors
    seen = []

    def hiding(query, model, visible=None):
        seen.append(visible)
        return real(query, model, visible).filter(User.id != hidden.id)
    monkeypatch.setattr(c2s_communities, 'without_local_only_actors', hiding)
    assert _found(world, 'cand34') == [kept.public_url()]
    assert seen == [True], "W4 asks hidden_here for a signed-in owner"


def test_a_local_only_account_is_offered_only_for_a_local_only_community(world, monkeypatch):
    closed, open_ = _candidate('cand34closed'), _candidate('cand34open')
    monkeypatch.setattr(c2s_communities, 'federating_clause', lambda model: model.id != closed.id)
    monkeypatch.setattr(shared_community, 'user_local_only', lambda person: person.id == closed.id)
    assert _found(world, 'cand34') == [open_.public_url()]
    _refused(_send(world, {'type': 'Add', 'object': closed.public_url(), 'target': _moderators_target(world)}), 400,
             'That account is not visible to other servers, so it cannot moderate a community they follow.')
    monkeypatch.setattr(c2s_communities, 'community_local_only', lambda community: True)
    monkeypatch.setattr(shared_community, 'community_local_only', lambda community: True)
    assert sorted(_found(world, 'cand34')) == sorted([closed.public_url(), open_.public_url()])
    _ok(_send(world, {'type': 'Add', 'object': closed.public_url(), 'target': _moderators_target(world)}))


def test_a_query_with_a_nul_finds_nobody(world):
    _candidate('cand34nul')
    response = _candidates(world, 'cand\x0034')
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['orderedItems'] == []


# W1 -------------------------------------------------------------------------------------------------------------------

def _make(world, who='me', wrap=True, **fields):
    group = {'type': 'Group', 'name': 'Bakers', 'preferredUsername': 'bakers34', **fields}
    return _send(world, {'type': 'Create', 'object': group} if wrap else group, who)


def test_a_group_makes_a_community_as_the_website_does(world):
    english = _language('en').id
    done = _ok(_make(world, source={'content': 'We *bake*', 'mediaType': 'text/markdown'},
                     postingWarning='No spam', questionAnswer=True, postingRestrictedToMods=True,
                     newModsWanted=True, languages=[english, english]))
    community = Community.query.filter_by(name='bakers34').one()
    assert done['type'] == 'Create' and done['id'].startswith(f'{BASE}/activities/create/')
    item = done['object']
    assert (item['type'], item['id'], item['name'], item['joined']) == \
        ('Group', community.public_url(), 'Bakers', True)
    assert item['management'] == ['edit', 'moderators', 'flair', 'delete']
    assert (community.title, community.description, community.description_html, community.posting_warning) == \
        ('Bakers', 'We *bake*', '<p>We <em>bake</em></p>\n', 'No spam')
    assert (community.question_answer, community.restricted_to_mods, community.new_mods_wanted) == (True, True, True)
    assert (community.nsfw, community.nsfl, community.local_only, community.private) == (False, False, False, False)
    assert community.private_key and community.public_key and community.user_id == world['me'].id
    assert community.ap_moderators_url == f'{BASE}/c/bakers34/moderators'
    assert sorted(language.code for language in community.languages) == ['en', 'und']
    member = CommunityMember.query.filter_by(community_id=community.id, user_id=world['me'].id).one()
    assert member.is_owner and member.is_moderator
    assert world['tasks'] == []
    logged = ActivityPubLog.query.filter_by(activity_id=done['id']).one()
    assert 'to' not in json.loads(logged.activity_json)


def test_a_bare_group_is_wrapped_and_another_maker_refused(world):
    _ok(_make(world, wrap=False))
    assert Community.query.filter_by(name='bakers34').count() == 1
    _refused(_make(world, wrap=False, preferredUsername='other34', attributedTo=world['mod'].public_url()), 403,
             'the activity names another actor')


def test_a_private_community_is_local_only_kept_off_the_lists_and_keeps_its_joining_process(world):
    _ok(_make(world, private=True, joiningProcess=4))
    community = Community.query.filter_by(name='bakers34').one()
    assert (community.private, community.local_only, community.show_popular, community.show_all) == \
        (True, True, False, False)
    assert (community.invitations, community.private_key) == (4, None)


def test_a_local_only_community_has_no_keys_and_an_open_one_no_joining_process(world):
    _ok(_make(world, localOnly=True, joiningProcess=2))
    community = Community.query.filter_by(name='bakers34').one()
    assert (community.local_only, community.private_key, community.invitations) == (True, None, 2)
    _ok(_make(world, preferredUsername='open34', joiningProcess=3))
    assert Community.query.filter_by(name='open34').one().invitations == 0


def test_nsfw_and_nsfl_where_the_site_allows_them(world):
    _ok(_make(world, sensitive=True, nsfl=True))
    community = Community.query.filter_by(name='bakers34').one()
    assert (community.nsfw, community.nsfl) == (True, True)
    world['site'].enable_nsfw = world['site'].enable_nsfl = False
    db.session.commit()
    _ok(_make(world, preferredUsername='plain34', sensitive=True, nsfl=True))
    community = Community.query.filter_by(name='plain34').one()
    assert (community.nsfw, community.nsfl) == (False, False)


def test_nsfl_is_never_set_while_its_switch_is_off_as_the_websites_create_page(world):
    """The create page's NSFL box is disabled then, so it posts nothing; NSFW, whose switch is on, is set."""
    world['site'].enable_nsfl = False
    db.session.commit()
    assert _form(world).get_json()['nsflAllowed'] is False
    _ok(_make(world, sensitive=True, nsfl=True))
    community = Community.query.filter_by(name='bakers34').one()
    assert (community.nsfw, community.nsfl) == (True, False)


def test_nsfw_is_never_set_while_its_switch_is_off_and_nsfl_still_is(world):
    world['site'].enable_nsfw = False
    db.session.commit()
    _ok(_make(world, sensitive=True, nsfl=True))
    community = Community.query.filter_by(name='bakers34').one()
    assert (community.nsfw, community.nsfl) == (False, True)


def test_a_meme_name_is_low_quality_where_the_site_says(world):
    from app.utils import set_setting
    set_setting('meme_comms_low_quality', True)
    _ok(_make(world, preferredUsername='dankmemes34'))
    assert Community.query.filter_by(name='dankmemes34').one().low_quality is True


def test_the_slash_c_prefix_and_capitals_are_taken_off(world):
    _ok(_make(world, preferredUsername='/c/Big_Bakers'))
    assert Community.query.filter_by(name='big_bakers').count() == 1


@pytest.mark.parametrize('typed, words', [
    ('/c/', 'Url is required.'),
    ('   ', "Validation failed: Url can't be blank"),
    ('my-bakers', '- cannot be in Url. Use _ instead?'),
    ('bakers!', 'Community urls can only contain letters, numbers, and underscores.'),
    ('bakers\n', 'Community urls can only contain letters, numbers, and underscores.'),
    ('___', 'Url is required.'),
    ('microblogs', 'This name is reserved.'),
    ('club34', 'A community with this url already exists.'),
    ('listed34', 'A blocklist with this url already exists.'),
    ('run34stranger', 'This name is in use already.'),
    ('gone34', 'This name was used in the past and cannot be reused.'),
    ('feed34', 'This name is in use already.'),
    ('x' * 51, 'Validation failed: Url is longer than 50 characters'),
], ids=['prefix_only', 'blank', 'hyphen', 'punctuation', 'newline', 'slugified_away', 'reserved', 'community',
        'blocklist', 'person', 'deleted_person', 'feed', 'too_long'])
def test_every_address_rule_is_the_websites(world, typed, words):
    db.session.add(Blocklist(machine_name='listed34', title='Listed'))
    gone = make_user(None, 'gone34', local=True)
    gone.deleted = True
    db.session.commit()
    make_local_feed('feed34')
    before = Community.query.count()
    _refused(_make(world, preferredUsername=typed), 400, words)
    assert Community.query.count() == before


@pytest.mark.parametrize('fields, words', [
    ({'name': ''}, "Validation failed: Name can't be blank"),
    ({'name': 'x' * 257}, 'Validation failed: Name is longer than 256 characters'),
    ({'name': 7}, 'Validation failed: Name must be text'),
    ({'preferredUsername': None}, 'Validation failed: Url must be text'),
    ({'source': 'text'}, 'Validation failed: source must be an object'),
    ({'source': {'content': 'x' * 10001}}, 'Validation failed: Description is longer than 10000 characters'),
    ({'postingWarning': 'x' * 513}, 'Validation failed: Posting warning is longer than 512 characters'),
    ({'sensitive': 'yes'}, 'Validation failed: sensitive must be true or false'),
    ({'publicize': 1}, 'Validation failed: publicize must be true or false'),
    ({'joiningProcess': 1}, 'Validation failed: joiningProcess must be one of 0, 2, 3, 4'),
    ({'joiningProcess': True}, 'Validation failed: joiningProcess must be one of 0, 2, 3, 4'),
    ({'languages': 'en'}, 'Validation failed: languages must name languages the form offers'),
    ({'languages': [999999]}, 'Validation failed: languages must name languages the form offers'),
    ({'icon': {'type': 'Document', 'id': 'x'}}, 'Validation failed: icon must be an Image'),
    ({'image': f'{BASE}/u/run34me/media/999999'}, 'Validation failed: a picture is not yours or not there'),
], ids=['blank_name', 'long_name', 'name_not_text', 'address_not_text', 'source_not_object', 'long_description',
        'long_warning', 'flag_not_boolean', 'publicize_not_boolean', 'joining_not_offered', 'joining_boolean',
        'languages_not_list', 'language_not_offered', 'icon_not_image', 'picture_not_yours'])
def test_every_field_refusal_makes_nothing(world, fields, words):
    _refused(_make(world, **fields), 400, words)
    assert Community.query.filter_by(name='bakers34').first() is None


def test_und_is_not_offered_so_cannot_be_chosen(world):
    _refused(_make(world, languages=[_language('und').id]), 400,
             'Validation failed: languages must name languages the form offers')


@pytest.fixture
def pictures(world, monkeypatch):
    """Two uploads of `me`'s and one of `mod`'s; the website's savers, recording what they store, and the uploads'
    deletion recorded."""
    uploads = {}
    for name, owner in (('icon', 'me'), ('banner', 'me'), ('theirs', 'mod')):
        file = File(source_url=f'{BASE}/static/media/posts/{name}.png', file_name=f'{name}.png')
        db.session.add(file)
        db.session.commit()
        uploads[name] = (file, owner)

    def own_upload(user, named):
        for file, owner in uploads.values():
            if named == {'type': 'Image', 'id': f'{BASE}/u/{world[owner].user_name}/media/{file.id}'} and \
                    user.id == world[owner].id:
                return file
        return None

    stored, removed, gone = [], [], []

    def saver(what):
        def save(upload):
            stored.append((what, upload.filename))
            if upload.filename.startswith(world.get('refuse', '-')):
                raise BadRequest()
            if upload.filename.startswith(world.get('nothing', '-')):
                return None
            file = File(file_path=f'/static/media/communities/{what}.png')
            db.session.add(file)
            db.session.commit()
            return file
        return save
    monkeypatch.setattr(c2s_media, 'own_upload', own_upload)
    monkeypatch.setattr(c2s_media, 'as_upload', lambda file: FileStorage(filename=file.file_name))
    monkeypatch.setattr(c2s_communities, 'save_icon_file', saver('icon'))
    monkeypatch.setattr(c2s_communities, 'save_banner_file', saver('banner'))
    monkeypatch.setattr(c2s_communities, 'process_file_delete', lambda url, user_id: removed.append((url, user_id)))
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, purge_cdn=True: gone.append((self.file_path, purge_cdn)))
    named = {name: {'type': 'Image', 'id': f'{BASE}/u/{world[owner].user_name}/media/{file.id}'}
             for name, (file, owner) in uploads.items()}
    return {'named': named, 'stored': stored, 'removed': removed, 'gone': gone, 'uploads': uploads}


def test_the_pictures_are_stored_by_the_websites_savers_and_the_uploads_deleted(world, pictures):
    _ok(_make(world, icon=pictures['named']['icon'], image=pictures['named']['banner']))
    community = Community.query.filter_by(name='bakers34').one()
    assert community.icon.file_path == '/static/media/communities/icon.png'
    assert community.image.file_path == '/static/media/communities/banner.png'
    assert pictures['stored'] == [('icon', 'icon.png'), ('banner', 'banner.png')]
    assert pictures['removed'] == [(f'{BASE}/static/media/posts/icon.png', world['me'].id),
                                   (f'{BASE}/static/media/posts/banner.png', world['me'].id)]


def test_another_persons_upload_is_refused(world, pictures):
    _refused(_make(world, icon=pictures['named']['theirs']), 400, 'Validation failed: a picture is not yours or not there')
    assert pictures['stored'] == []


def test_a_refused_banner_deletes_the_icon_stored_for_it(world, pictures):
    world['refuse'] = 'banner'
    _refused(_make(world, icon=pictures['named']['icon'], image=pictures['named']['banner']), 400,
             'Validation failed: the banner could not be stored')
    assert pictures['gone'] == [('/static/media/communities/icon.png', False)]
    assert Community.query.filter_by(name='bakers34').first() is None


def test_a_refused_banner_alone_deletes_nothing_and_an_icon_saved_as_nothing_is_refused(world, pictures):
    world['refuse'] = 'banner'
    _refused(_make(world, image=pictures['named']['banner']), 400, 'Validation failed: the banner could not be stored')
    assert pictures['gone'] == []
    world['refuse'], world['nothing'] = '-', 'icon'
    _refused(_make(world, icon=pictures['named']['icon']), 400, 'Validation failed: the icon could not be stored')
    assert Community.query.filter_by(name='bakers34').first() is None


@pytest.fixture
def announced(world, monkeypatch):
    calls = []

    def publicize(community):
        from flask_login import current_user
        calls.append((community.name, current_user.id))
    monkeypatch.setattr(c2s_communities, 'publicize_community', publicize)
    return calls


def test_a_community_is_announced_only_when_asked(world, announced):
    _ok(_make(world))
    _ok(_make(world, preferredUsername='quiet34', publicize=False))
    assert announced == []
    _ok(_make(world, preferredUsername='loud34', publicize=True))
    assert announced == [('loud34', world['me'].id)]


def test_never_a_local_only_one_nor_a_test(world, announced):
    _ok(_make(world, localOnly=True, publicize=True))
    _ok(_make(world, name='My Test Kitchen', preferredUsername='kitchen34', publicize=True))
    assert announced == []


def test_acting_as_puts_back_whoever_was_signed_in(app, world):
    with app.test_request_context():
        from flask import g
        g._login_user = world['mod']
        with c2s_communities.acting_as(world['me']):
            assert g._login_user is world['me']
        assert g._login_user is world['mod']


def test_making_one_needs_write_statuses(world):
    response = _send(world, {'type': 'Group', 'name': 'Bakers', 'preferredUsername': 'bakers34'},
                     token=_token(world, 'me', 'write:follows'))
    assert response.status_code == 403
    assert Community.query.filter_by(name='bakers34').first() is None


# W2 -------------------------------------------------------------------------------------------------------------------

def _edit(world, who='me', **fields):
    return _send(world, {'type': 'Update', 'object': {'type': 'Group', 'id': world['club'].public_url(), **fields}},
                 who)


def _stored_picture(name) -> File:
    file = File(file_path=f'/static/media/communities/{name}.png')
    db.session.add(file)
    db.session.commit()
    return file


@pytest.fixture
def furnished(world):
    """`club` with every setting the Update can name away from its default, an icon and a banner."""
    club = world['club']
    club.title, club.description, club.description_html = 'Club Title', 'About us', '<p>About us</p>'
    club.posting_warning, club.nsfw, club.nsfl, club.local_only = 'Be kind', True, True, True
    club.private, club.invitations = True, 3
    club.question_answer = club.restricted_to_mods = club.new_mods_wanted = True
    club.languages.append(_language('en'))
    db.session.commit()
    club.icon_id, club.image_id = _stored_picture('old-icon').id, _stored_picture('old-banner').id
    db.session.commit()
    return club


def _state(community_id) -> dict:
    """What an Update can change, as stored; the languages without `und`, which every save adds, as the website's does."""
    community = _fresh(Community, community_id)
    return {'nsfw': community.nsfw, 'nsfl': community.nsfl, 'title': community.title,
            'description': community.description, 'posting_warning': community.posting_warning,
            'local_only': community.local_only, 'private': community.private, 'invitations': community.invitations,
            'question_answer': community.question_answer, 'restricted_to_mods': community.restricted_to_mods,
            'new_mods_wanted': community.new_mods_wanted,
            'languages': sorted(language.code for language in community.languages if language.code != 'und'),
            'icon_id': community.icon_id, 'image_id': community.image_id}


@pytest.mark.parametrize('kept', ['nsfw', 'nsfl', 'title', 'description', 'posting_warning', 'local_only', 'private',
                                  'invitations', 'question_answer', 'restricted_to_mods', 'new_mods_wanted',
                                  'languages', 'icon_id', 'image_id'])
def test_leaving_a_field_out_keeps_it(world, furnished, kept):
    before = _state(furnished.id)
    other = {'name': 'Renamed'} if kept == 'posting_warning' else {'postingWarning': 'Changed'}
    _ok(_edit(world, **other))
    after = _state(furnished.id)
    assert after[kept] == before[kept]
    assert after['posting_warning' if kept != 'posting_warning' else 'title'] != \
        before['posting_warning' if kept != 'posting_warning' else 'title']


def test_an_update_changes_what_it_names_through_the_website_and_answers_the_settings(world):
    french = _language('fr').id
    done = _ok(_edit(world, name='New Title', source={'content': 'New *words*', 'mediaType': 'text/markdown'},
                     postingWarning='Mind', sensitive=True, nsfl=True, localOnly=True, questionAnswer=True,
                     postingRestrictedToMods=True, newModsWanted=True, languages=[french],
                     preferredUsername='club34'))
    community = _fresh(Community, world['club'].id)
    assert (community.title, community.description, community.description_html, community.posting_warning) == \
        ('New Title', 'New *words*', '<p>New <em>words</em></p>\n', 'Mind')
    assert (community.nsfw, community.nsfl, community.local_only, community.question_answer,
            community.restricted_to_mods, community.new_mods_wanted) == (True, True, True, True, True, True)
    assert sorted(language.code for language in community.languages) == ['fr', 'und']
    assert done['type'] == 'Update'
    answer = done['object']
    assert (answer['type'], answer['id'], answer['name'], answer['languages']) == \
        ('Group', community.public_url(), 'New Title', [french])
    assert world['tasks'] == [('edit_community', {'user_id': world['me'].id, 'community_id': community.id})]
    assert 'to' not in json.loads(ActivityPubLog.query.filter_by(activity_id=done['id']).one().activity_json)


def test_making_it_private_makes_it_local_only_and_keeps_its_joining_process(world):
    _ok(_edit(world, private=True, joiningProcess=4))
    community = _fresh(Community, world['club'].id)
    assert (community.private, community.local_only, community.invitations, community.show_all) == \
        (True, True, 4, False)
    _ok(_edit(world, private=False))
    assert _fresh(Community, world['club'].id).invitations == 0


def test_a_private_community_stays_local_only_when_an_edit_names_only_local_only(world):
    """An edit naming neither `private` nor `joiningProcess` must not open a private community to other servers."""
    _ok(_edit(world, private=True, joiningProcess=4))
    _ok(_edit(world, localOnly=False))
    community = _fresh(Community, world['club'].id)
    assert (community.private, community.local_only) == (True, True)


def test_with_the_switches_off_a_mark_is_not_set(world):
    world['site'].enable_nsfw = world['site'].enable_nsfl = False
    db.session.commit()
    _ok(_edit(world, sensitive=True, nsfl=True))
    community = _fresh(Community, world['club'].id)
    assert (community.nsfw, community.nsfl) == (False, False)


def test_with_the_switches_off_a_stored_mark_is_kept_or_cleared_on_purpose(world, furnished):
    world['site'].enable_nsfw = world['site'].enable_nsfl = False
    db.session.commit()
    _ok(_edit(world, sensitive=True, nsfl=True))
    assert (_state(furnished.id)['nsfw'], _state(furnished.id)['nsfl']) == (True, True)
    _ok(_edit(world, postingWarning='Changed'))
    assert (_state(furnished.id)['nsfw'], _state(furnished.id)['nsfl']) == (True, True)
    _ok(_edit(world, sensitive=False, nsfl=False))
    assert (_state(furnished.id)['nsfw'], _state(furnished.id)['nsfl']) == (False, False)


def test_an_instance_moderator_may_change_the_settings_but_not_the_text(world, furnished):
    _with_permission(world['stranger'], 'moderate all communities')
    _refused(_edit(world, 'stranger', name='Taken over'), 403, "Only this community's moderators can change this.")
    _refused(_edit(world, 'stranger', source={'content': 'Ours now'}), 403,
             "Only this community's moderators can change this.")
    _ok(_edit(world, 'stranger', name='Club Title', source={'content': 'About us'}, postingWarning='Changed'))
    state = _state(furnished.id)
    assert (state['title'], state['description'], state['posting_warning']) == ('Club Title', 'About us', 'Changed')


@pytest.mark.parametrize('fields, status, words', [
    ({'preferredUsername': 'renamed34'}, 400, "Validation failed: a community's address cannot be changed"),
    ({'publicize': False}, 400, 'Validation failed: publicize is only for a new community'),
    ({'name': ''}, 400, "Validation failed: Name can't be blank"),
    ({'postingWarning': 'x' * 513}, 400, 'Validation failed: Posting warning is longer than 512 characters'),
    ({'sensitive': 'yes'}, 400, 'Validation failed: sensitive must be true or false'),
    ({'nsfl': 1}, 400, 'Validation failed: nsfl must be true or false'),
    ({'joiningProcess': 1}, 400, 'Validation failed: joiningProcess must be one of 0, 2, 3, 4'),
    ({'languages': [999999]}, 400, 'Validation failed: languages must name languages the form offers'),
    ({'icon': {'type': 'Document', 'id': 'x'}}, 400, 'Validation failed: icon must be an Image'),
], ids=['address', 'publicize', 'blank_name', 'long_warning', 'nsfw_not_boolean', 'nsfl_not_boolean',
        'joining_not_offered', 'language_not_offered', 'icon_not_image'])
def test_every_update_refusal_changes_nothing(world, furnished, fields, status, words):
    before = _state(furnished.id)
    _refused(_edit(world, postingWarning='Changed', **fields) if 'postingWarning' not in fields
             else _edit(world, **fields), status, words)
    assert _state(furnished.id) == before
    assert world['tasks'] == []


def test_who_may_edit_and_what_is_unknown(world):
    _refused(_edit(world, 'member', postingWarning='x'), 403, 'You are not a moderator of this community')
    _ok(_edit(world, 'mod', postingWarning='x'))
    _refused(_send(world, {'type': 'Update', 'object': {'type': 'Group', 'id': f'{BASE}/c/nowhere34'}}), 422,
             'unknown object')
    _refused(_send(world, {'type': 'Update', 'object': {'type': 'Group'}}), 422, 'unknown object')
    _refused(_send(world, {'type': 'Update', 'object': {'type': 'Group', 'id': world['member'].public_url()}}), 422,
             'unknown object')


def test_new_pictures_replace_the_old_ones(world, furnished, pictures):
    old_icon, old_banner = furnished.icon_id, furnished.image_id
    _ok(_edit(world, icon=pictures['named']['icon'], image=pictures['named']['banner']))
    community = _fresh(Community, furnished.id)
    assert community.icon.file_path == '/static/media/communities/icon.png'
    assert community.image.file_path == '/static/media/communities/banner.png'
    assert db.session.get(File, old_icon) is None and db.session.get(File, old_banner) is None
    assert pictures['gone'] == [('/static/media/communities/old-icon.png', True),
                                ('/static/media/communities/old-banner.png', True)]
    assert pictures['removed'] == [(f'{BASE}/static/media/posts/icon.png', world['me'].id),
                                   (f'{BASE}/static/media/posts/banner.png', world['me'].id)]


def test_a_new_picture_where_there_was_none(world, pictures):
    _ok(_edit(world, icon=pictures['named']['icon']))
    community = _fresh(Community, world['club'].id)
    assert community.icon.file_path == '/static/media/communities/icon.png' and community.image_id is None
    assert pictures['gone'] == []


def test_null_removes_a_picture(world, furnished, pictures):
    _ok(_edit(world, icon=None))
    state = _state(furnished.id)
    assert state['icon_id'] is None and state['image_id'] is not None
    _ok(_edit(world, image=None))
    assert _state(furnished.id)['image_id'] is None
    assert [path for path, _purge in pictures['gone']] == ['/static/media/communities/old-icon.png',
                                                          '/static/media/communities/old-banner.png']
    _ok(_edit(world, icon=None, image=None))


def test_a_refused_picture_changes_nothing(world, furnished, pictures):
    before = _state(furnished.id)
    world['refuse'] = 'banner'
    _refused(_edit(world, icon=pictures['named']['icon'], image=pictures['named']['banner'], postingWarning='x'), 400,
             'Validation failed: the banner could not be stored')
    assert _state(furnished.id) == before
    _refused(_edit(world, icon=pictures['named']['theirs']), 400,
             'Validation failed: a picture is not yours or not there')


# W3 -------------------------------------------------------------------------------------------------------------------

def _delete(world, url, who='me'):
    return _send(world, {'type': 'Delete', 'object': url}, who)


def test_an_owner_deletes_their_community(world):
    club = world['club']
    done = _ok(_delete(world, club.public_url()))
    assert done['object'] == club.public_url()
    assert world['deleted'] == [(club.id, world['me'].id)]
    assert 'to' not in json.loads(ActivityPubLog.query.filter_by(activity_id=done['id']).one().activity_json)


def test_the_task_deletes_it_for_good_and_logs_it(app, world, monkeypatch):
    monkeypatch.setitem(app.config, 'DEBUG', True)
    club_id = world['club'].id
    make_post(world['club'], world['member'], f'{BASE}/post/run34-{next(_SERIAL)}')
    _ok(_delete(world, world['club'].public_url()))
    db.session.expire_all()
    assert db.session.get(Community, club_id) is None
    assert Post.query.filter_by(community_id=club_id).count() == 0
    assert ModLog.query.filter_by(action='delete_community').count() == 1


def test_an_administrator_may_delete_it_and_a_moderator_or_member_may_not(world):
    for who in ('mod', 'member'):
        _refused(_delete(world, world['club'].public_url(), who), 403, 'This action is not allowed')
    _with_permission(world['stranger'], 'administer all communities')
    _ok(_delete(world, world['club'].public_url(), 'stranger'))
    assert world['deleted'] == [(world['club'].id, world['stranger'].id)]


def test_a_remote_community_is_not_deleted_here_and_an_unseen_one_is_unknown(world):
    remote = make_community('away34', host='peer.example')
    remote.ap_id = 'away34@peer.example'
    db.session.commit()
    _owner(world['me'], remote)
    _refused(_delete(world, remote.public_url()), 403, 'This action is not allowed')
    secret = make_community('secret34')
    secret.private = True
    db.session.commit()
    _refused(_delete(world, secret.public_url(), 'stranger'), 422, 'unknown object')
    assert world['deleted'] == []


def test_its_undo_is_refused(world):
    done = _ok(_delete(world, world['club'].public_url()))
    _refused(_send(world, {'type': 'Undo', 'object': done['id']}), 422, 'unknown object')


# W4 -------------------------------------------------------------------------------------------------------------------

def _moderators_target(world, community=None):
    return f"{(community or world['club']).public_url()}/moderators"


def _owners_target(world, who='me', community=None):
    return f"{world[who].public_url()}/communities/{(community or world['club']).id}/owners"


def _change(world, kind, person, target, who='me'):
    return _send(world, {'type': kind, 'object': world[person].public_url(), 'target': target}, who)


def _membership(world, person) -> CommunityMember:
    db.session.expire_all()
    return CommunityMember.query.filter_by(community_id=world['club'].id, user_id=world[person].id).first()


def test_an_owner_adds_a_moderator_who_is_told(world):
    done = _ok(_change(world, 'Add', 'member', _moderators_target(world)))
    assert (done['object'], done['target']) == (world['member'].public_url(), _moderators_target(world))
    assert _membership(world, 'member').is_moderator is True
    assert Notification.query.filter_by(user_id=world['member'].id, subtype='new_moderator').count() == 1
    assert ModLog.query.filter_by(action='add_mod').count() == 1
    assert [name for name, _kwargs in world['tasks']] == ['add_mod']


def test_a_stranger_becomes_a_member_moderator_and_adding_again_changes_nothing(world):
    _ok(_change(world, 'Add', 'stranger', _moderators_target(world)))
    assert _membership(world, 'stranger').is_moderator is True
    _ok(_change(world, 'Add', 'stranger', _moderators_target(world)))
    assert [name for name, _kwargs in world['tasks']] == ['add_mod']


def test_every_address_of_the_collection_is_taken(world):
    club = world['club']
    club.ap_moderators_url = 'https://test.piefed.local/c/club34/mods'
    db.session.commit()
    _ok(_change(world, 'Add', 'member', club.ap_moderators_url))
    _ok(_change(world, 'Add', 'stranger', f'{club.ap_profile_id}/moderators'))
    assert _membership(world, 'stranger').is_moderator


def test_an_owner_removes_a_moderator(world):
    _ok(_change(world, 'Remove', 'mod', _moderators_target(world)))
    assert _membership(world, 'mod').is_moderator is False
    assert [name for name, _kwargs in world['tasks']] == ['remove_mod']


@pytest.mark.parametrize('kind, person, status, words', [
    ('Remove', 'member', 400, 'That user is not a moderator of this community.'),
    ('Remove', 'me', 400, 'A community must have one or more owners. Make someone else an owner before removing this '
                          'owner.'),
])
def test_what_the_websites_moderator_changes_refuse(world, kind, person, status, words):
    _refused(_change(world, kind, person, _moderators_target(world)), status, words)
    assert world['tasks'] == []


def test_an_owner_may_not_remove_a_co_owner_but_may_step_down(world):
    _owner(world['mod'], world['club'])
    _refused(_change(world, 'Remove', 'mod', _moderators_target(world)), 403,
             'Only a site admin, or the owner themselves, can remove an owner of this community.')
    assert (_membership(world, 'mod').is_moderator, _membership(world, 'mod').is_owner) == (True, True)
    assert world['tasks'] == []
    _ok(_change(world, 'Remove', 'mod', _moderators_target(world), 'mod'))
    assert (_membership(world, 'mod').is_moderator, _membership(world, 'mod').is_owner) == (False, False)


def test_an_instance_moderator_removes_an_owner(world):
    _owner(world['mod'], world['club'])
    _with_permission(world['stranger'], 'moderate all communities')
    _ok(_change(world, 'Remove', 'mod', _moderators_target(world), 'stranger'))
    assert _membership(world, 'mod').is_owner is False


def test_a_moderator_or_member_may_not_change_the_moderators(world):
    for who in ('mod', 'member'):
        _refused(_change(world, 'Add', 'stranger', _moderators_target(world), who), 403,
                 "You are not allowed to change this community's moderators.")
    assert _membership(world, 'stranger') is None


def test_an_instance_moderator_may(world):
    _with_permission(world['stranger'], 'moderate all communities')
    _ok(_change(world, 'Add', 'member', _moderators_target(world), 'stranger'))


def test_a_local_only_account_cannot_moderate_a_federated_community(world, monkeypatch):
    monkeypatch.setattr(shared_community, 'user_local_only', lambda person: person.id == world['member'].id)
    _refused(_change(world, 'Add', 'member', _moderators_target(world)), 400,
             'That account is not visible to other servers, so it cannot moderate a community they follow.')
    assert _membership(world, 'member').is_moderator is False


def test_an_unknown_or_banned_person_is_unknown(world):
    _refused(_send(world, {'type': 'Add', 'object': f'{BASE}/u/nobody34', 'target': _moderators_target(world)}), 422,
             'unknown object')
    world['stranger'].banned = True
    db.session.commit()
    _refused(_change(world, 'Add', 'stranger', _moderators_target(world)), 422, 'unknown object')


def test_the_shared_functions_unknown_is_unknown(world, monkeypatch):
    from sqlalchemy.orm.exc import NoResultFound

    def gone(*args):
        raise NoResultFound()
    monkeypatch.setattr(shared_community, 'remove_mod_from_community', gone)
    _refused(_change(world, 'Remove', 'mod', _moderators_target(world)), 422, 'unknown object')


def test_another_failure_is_the_outboxs(world, monkeypatch):
    def broken(*args):
        raise Exception('boom')
    monkeypatch.setattr(shared_community, 'remove_mod_from_community', broken)
    assert _change(world, 'Remove', 'mod', _moderators_target(world)).status_code == 422
    assert _membership(world, 'mod').is_moderator is True


def test_an_unseen_communitys_collection_is_unknown_and_other_targets_are_as_before(world):
    secret = make_community('secret34')
    secret.private = True
    db.session.commit()
    _refused(_change(world, 'Add', 'member', _moderators_target(world, secret), 'stranger'), 422, 'unknown object')
    _refused(_change(world, 'Add', 'member', f'{BASE}/c/nowhere34/moderators'), 422, 'unsupported target')
    _refused(_send(world, {'type': 'Add', 'object': world['member'].public_url(), 'target': 5}), 422,
             'unsupported target')


# W5 -------------------------------------------------------------------------------------------------------------------

def test_an_owner_makes_a_moderator_an_owner_and_nothing_federates(world):
    done = _ok(_change(world, 'Add', 'mod', _owners_target(world)))
    assert done['target'] == _owners_target(world)
    assert _membership(world, 'mod').is_owner is True
    _ok(_change(world, 'Add', 'mod', _owners_target(world)))
    assert world['tasks'] == []


def test_handing_over_is_two_steps_and_the_old_owner_stays_a_moderator(world):
    _ok(_change(world, 'Add', 'mod', _owners_target(world)))
    _ok(_change(world, 'Remove', 'me', _owners_target(world)))
    me = _membership(world, 'me')
    assert (me.is_owner, me.is_moderator, _membership(world, 'mod').is_owner) == (False, True, True)
    assert world['tasks'] == []


def test_the_last_owner_is_kept(world):
    _refused(_change(world, 'Remove', 'me', _owners_target(world)), 400,
             'A community must have one or more owners. Make someone else an owner before removing this owner.')
    assert _membership(world, 'me').is_owner is True


def test_owner_refusals(world):
    _refused(_change(world, 'Add', 'member', _owners_target(world)), 400,
             'That user is not a moderator of this community.')
    _refused(_change(world, 'Add', 'member', _owners_target(world, 'mod'), 'mod'), 403,
             "You are not allowed to change this community's moderators.")
    _refused(_change(world, 'Remove', 'me', _owners_target(world, 'mod'), 'mod'), 403,
             "You are not allowed to change this community's moderators.")
    _refused(_send(world, {'type': 'Add', 'object': world['mod'].public_url(),
                           'target': f"{world['me'].public_url()}/communities/999999/owners"}), 422, 'unknown object')


def test_another_persons_owners_address_is_no_target(world):
    _refused(_change(world, 'Add', 'mod', _owners_target(world, 'mod')), 422, 'unsupported target')


def test_the_owners_shared_functions_keep_the_websites_cases(world, app):
    club, me, mod = world['club'], world['me'], world['mod']
    with app.test_request_context():
        assert shared_community.may_remove_owner(club, me, me) is True
        assert shared_community.may_remove_owner(club, me, mod) is True   # a moderator who is not one
        assert shared_community.may_remove_owner(club, mod, me) is False
        _with_permission(world['stranger'], 'moderate all communities')
        assert shared_community.may_remove_owner(club, world['stranger'], me) is True
        assert shared_community.may_remove_owner(club, world['stranger'], mod) is False


# W6 -------------------------------------------------------------------------------------------------------------------

def _flair(world, name='News', community=None) -> CommunityFlair:
    flair = CommunityFlair(community_id=(community or world['club']).id, flair=name, text_color='#111111',
                           background_color='#eeeeee', blur_images=False)
    db.session.add(flair)
    db.session.commit()
    flair.ap_id = f"{(community or world['club']).ap_profile_id}/tag/{flair.id}"
    db.session.commit()
    return flair


def _flair_id(world, flair) -> str:
    return f"{world['club'].public_url()}/tag/{flair.id}"


def _create_flair(world, who='me', target=None, **fields):
    return _send(world, {'type': 'Create', 'target': target or world['club'].public_url(),
                         'object': {'type': 'lemmy:CommunityTag', 'display_name': 'News', **fields}}, who)


def test_a_moderator_makes_a_flair_as_the_website_does(world):
    done = _ok(_create_flair(world, 'mod', text_color='#abc', background_color='', blur_images=True))
    flair = CommunityFlair.query.filter_by(community_id=world['club'].id).one()
    assert flair.ap_id == f"{world['club'].ap_profile_id}/tag/{flair.id}"
    assert done['object'] == {'type': 'lemmy:CommunityTag', 'id': f"{BASE}/c/club34/tag/{flair.id}",
                              'display_name': 'News', 'text_color': '#abc', 'background_color': '',
                              'blur_images': True}
    assert world['tasks'] == [('edit_community', {'user_id': world['mod'].id, 'community_id': world['club'].id})]


def test_a_new_flair_takes_the_websites_first_colours_and_duplicates_are_allowed(world):
    _ok(_create_flair(world))
    _ok(_create_flair(world))
    flairs = CommunityFlair.query.filter_by(community_id=world['club'].id).all()
    assert [(row.flair, row.text_color, row.background_color, row.blur_images) for row in flairs] == \
        [('News', '#000000', '#deddda', False)] * 2


@pytest.mark.parametrize('fields, words', [
    ({'display_name': ''}, "Validation failed: Flair can't be blank"),
    ({'display_name': 'x' * 51}, 'Validation failed: Flair is longer than 50 characters'),
    ({'text_color': 'red'}, 'Choose a colour.'),
    ({'background_color': '#ffffff\n'}, 'Choose a colour.'),
    ({'text_color': None}, 'Choose a colour.'),
    ({'blur_images': 'yes'}, 'Validation failed: blur_images must be true or false'),
], ids=['blank', 'long', 'named_colour', 'trailing_newline', 'not_text', 'blur_not_boolean'])
def test_flair_refusals_make_nothing(world, fields, words):
    _refused(_create_flair(world, **fields), 400, words)
    assert CommunityFlair.query.count() == 0


def test_a_member_may_not_and_an_unknown_community_is_unknown(world):
    _refused(_create_flair(world, 'member'), 403, 'You are not a moderator of this community')
    _refused(_create_flair(world, target=f'{BASE}/c/nowhere34'), 422, 'unknown object')
    _refused(_send(world, {'type': 'Create', 'object': {'type': 'lemmy:CommunityTag', 'display_name': 'x'}}), 422,
             'unknown object')
    _with_permission(world['stranger'], 'administer all communities')
    _ok(_create_flair(world, 'stranger'))


def test_an_update_changes_only_what_it_names(world):
    flair = _flair(world)
    done = _ok(_send(world, {'type': 'Update', 'object': {'type': 'lemmy:CommunityTag', 'id': _flair_id(world, flair),
                                                          'text_color': '#222222'}}))
    flair = _fresh(CommunityFlair, flair.id)
    assert (flair.flair, flair.text_color, flair.background_color, flair.blur_images) == \
        ('News', '#222222', '#eeeeee', False)
    assert done['object']['text_color'] == '#222222'
    _ok(_send(world, {'type': 'Update', 'object': {'type': 'lemmy:CommunityTag', 'id': flair.ap_id,
                                                   'display_name': 'Renamed', 'blur_images': True}}))
    flair = _fresh(CommunityFlair, flair.id)
    assert (flair.flair, flair.blur_images, flair.text_color) == ('Renamed', True, '#222222')


def test_an_update_of_no_flair_or_another_communitys_is_unknown(world):
    other = make_community('other34')
    theirs = _flair(world, 'Theirs', other)
    for named in (f'{BASE}/c/club34/tag/{theirs.id}', f'{BASE}/c/club34/tag/999999', f'{BASE}/c/club34/tag/x',
                  f'{BASE}/c/club34/tag/9999999999'):
        _refused(_send(world, {'type': 'Update', 'object': {'type': 'lemmy:CommunityTag', 'id': named,
                                                            'display_name': 'Hijacked'}}), 422, 'unknown object')
    _refused(_send(world, {'type': 'Update', 'object': {'type': 'lemmy:CommunityTag', 'id': theirs.ap_id}}), 403,
             'You are not a moderator of this community')
    assert _fresh(CommunityFlair, theirs.id).flair == 'Theirs'


def test_a_delete_takes_the_flair_off_its_posts_feeds_and_blocks(world):
    flair = _flair(world)
    post = make_post(world['club'], world['member'], f'{BASE}/post/run34-{next(_SERIAL)}')
    post.flair.append(flair)
    db.session.add(CommunityFlairBlock(user_id=world['member'].id, community_id=world['club'].id,
                                       community_flair_id=flair.id))
    db.session.commit()
    done = _ok(_delete(world, _flair_id(world, flair), 'mod'))
    assert done['object'] == _flair_id(world, flair)
    db.session.expire_all()
    assert CommunityFlair.query.count() == CommunityFlairBlock.query.count() == 0
    assert db.session.get(Post, post.id).flair == []
    assert world['tasks'] == [('edit_community', {'user_id': world['mod'].id, 'community_id': world['club'].id})]


def test_a_member_may_not_delete_a_flair(world):
    flair = _flair(world)
    _refused(_delete(world, flair.ap_id, 'member'), 403, 'You are not a moderator of this community')
    assert _fresh(CommunityFlair, flair.id) is not None


def test_a_flair_whose_community_is_unseen_is_unknown(world):
    secret = make_community('secret34')
    secret.private = True
    db.session.commit()
    flair = _flair(world, 'Hidden', secret)
    _refused(_delete(world, flair.ap_id, 'stranger'), 422, 'unknown object')


def test_a_delete_of_anything_else_is_as_before(world):
    _refused(_delete(world, f'{BASE}/c/club34/tag/999999'), 422, 'unknown object')
    _refused(_delete(world, world['member'].public_url()), 422, 'unknown object')


def test_flair_at_ignores_what_is_not_text(app, world):
    with app.test_request_context():
        assert c2s_communities._flair_at(None) is None
        assert c2s.as_activity({'type': 'Group'}, world['me'])['type'] == 'Create'


def test_acting_as_with_nobody_signed_in_leaves_nobody(app, world):
    with app.test_request_context():
        from flask import g
        with c2s_communities.acting_as(world['me']):
            assert g._login_user is world['me']
        assert '_login_user' not in g


def test_a_target_given_as_an_object_is_its_id(world):
    _ok(_send(world, {'type': 'Add', 'object': {'id': world['member'].public_url()},
                      'target': {'id': _moderators_target(world)}}))
    assert _membership(world, 'member').is_moderator is True


def test_a_flair_without_a_stored_id_is_found_by_its_number(world):
    flair = CommunityFlair(community_id=world['club'].id, flair='Plain', text_color='#111111',
                           background_color='#eeeeee', blur_images=False)
    db.session.add(flair)
    db.session.commit()
    _ok(_delete(world, f"{BASE}/c/club34/tag/{flair.id}"))
    assert _fresh(CommunityFlair, flair.id) is None


def test_a_community_item_carries_its_description_and_flairs(world):
    world['club'].description_html = '<p>Hi</p>'
    db.session.commit()
    flair = _flair(world)
    item = _item(world, 'me')
    assert item['summary'] == '<p>Hi</p>'
    assert [tag['display_name'] for tag in item['lemmy:tagsForPosts']] == [flair.flair]


def test_a_community_or_person_hidden_on_this_storefront_is_unknown_in_every_read_and_act(world, monkeypatch):
    """As a local-only domain's rows are off every other domain (app.local_only.hidden_here)."""
    hidden = {('community', world['club'].id)}
    monkeypatch.setattr(c2s_communities, 'hidden_here',
                        lambda row, *args: (('community' if isinstance(row, Community) else 'user'), row.id) in hidden)
    assert _settings(world).status_code == 404
    assert _moderators(world).status_code == 404
    _refused(_delete(world, world['club'].public_url()), 422, 'unknown object')
    _refused(_create_flair(world), 422, 'unknown object')
    _refused(_change(world, 'Add', 'member', _owners_target(world)), 422, 'unknown object')
    hidden.clear()
    hidden.add(('user', world['member'].id))
    _refused(_change(world, 'Add', 'member', _moderators_target(world)), 422, 'unknown object')
    assert world['deleted'] == [] and world['tasks'] == []
