"""The C2S community reads, stage 6 (spec docs/superpowers/specs/2026-12-20-c2s-communities-read-design.md §5): the
owner lists the communities they joined, browses the ones this server knows, and reads a community's posts."""
from itertools import count

import pytest

from app import cache, db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
import app.activitypub.c2s as c2s
from app.activitypub import reader_media
from app.activitypub.util import create_activity_of
from app.models import CommunityBan, CommunityBlock, File, Instance, InstanceBlock, Site
from app.oauth_server import tokens
from app.utils import blocked_communities, blocked_or_banned_instances, communities_banned_from
from tests.factories import make_community, make_community_member, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'groupsme', local=True, with_keys=True)
    other = make_user(None, 'groupsother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    db.session.commit()
    follows, _refresh = tokens.issue_token(registered, me, 'read:follows')
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    return {'me': me, 'other': other, 'app': registered, 'follows': follows, 'statuses': statuses,
            'client': app.test_client()}


def _community(name, title=None, members=0, **columns):
    community = make_community(name)
    community.title = title or name
    community.total_subscriptions_count = members
    for column, value in columns.items():
        setattr(community, column, value)
    db.session.commit()
    return community


def _join(world, community, banned=False):
    member = make_community_member(world['me'], community)
    member.is_banned = banned
    db.session.commit()


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _base(world) -> str:
    return world['me'].public_url()


def _path(world, suffix) -> str:
    return f"/u/{world['me'].user_name}/{suffix}"


def _all(world, suffix, token, query='?page=true') -> list[dict]:
    seen = []
    while True:
        response = _get(world, _path(world, suffix) + query, token)
        assert response.status_code == 200, response.get_data(as_text=True)
        page = response.get_json()
        seen += page['orderedItems']
        if 'next' not in page:
            return seen
        query = page['next'].replace(f"{_base(world)}/{suffix}", '')


def _names(items) -> list[str]:
    """This file's communities among `items` (the baseline fixture makes its own), in order."""
    return [item['preferredUsername'] for item in items if item['preferredUsername'].startswith('gr')]


def _uncache(user):
    for helper in (communities_banned_from, blocked_communities, blocked_or_banned_instances):
        cache.delete_memoized(helper, user.id)


def _post(community, author, **columns):
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/gr{next(_SERIAL)}')
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


# ------------------------------------------------------------------------------------------------------- K1 and K2


def test_the_person_names_both_reads_lists_them_in_streams_and_defines_the_terms(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['communities'] == f"{document['id']}/communities"
    assert document['communityDirectory'] == f"{document['id']}/communities/all"
    assert document['streams'] == [f"{document['id']}/notifications", document['communities'],
                                   document['communityDirectory'], document['conversations'], document['feeds'],
                                   document['feedDirectory'], document['topics']]
    terms = document['@context'][-1] if 'c2s' in document['@context'][-1] else \
        next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['communities']['@type'] == terms['communityDirectory']['@type'] == terms['posts']['@type'] == '@id'
    assert terms['joined'] == {'@id': 'c2s:joined', '@type': 'xsd:boolean'}


def test_a_community_item_names_it_as_everywhere_with_its_posts_and_joined(world):
    plain = _community('grplain', title='Plain')
    dressed = _community('grdressed', title='Dressed', description_html='<p>About</p>')
    icon = File(file_path='/static/media/communities/gr.png')
    db.session.add(icon)
    db.session.commit()
    dressed.icon_id = icon.id
    db.session.commit()
    for community in (plain, dressed):
        _join(world, community)
    items = {item['preferredUsername']: item for item in _all(world, 'communities', world['follows'])}
    item = items['grplain']
    assert item == {'type': 'Group', 'id': plain.public_url(), 'preferredUsername': 'grplain', 'name': 'Plain',
                    'url': plain.local_url(), 'posts': f"{_base(world)}/communities/{plain.id}", 'joined': True}
    assert items['grdressed']['summary'] == '<p>About</p>'
    assert items['grdressed']['icon']['type'] == 'Image'
    assert items['grdressed']['icon']['url'].startswith('http') and items['grdressed']['icon']['url'].endswith('gr.png')


# ------------------------------------------------------------------------------------------------------------- K3


def test_the_joined_list_is_by_title_case_ignored_and_pages_by_a_cursor(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    for name, title in (('grc', 'charlie'), ('gra', 'Alpha'), ('grb', 'bravo'), ('grd', 'Delta')):
        _join(world, _community(name, title=title))
    first = _get(world, _path(world, 'communities?page=true'), world['follows']).get_json()
    assert _names(first['orderedItems']) == ['gra', 'grb'] and 'next' in first
    assert _names(_all(world, 'communities', world['follows'])) == ['gra', 'grb', 'grc', 'grd']
    collection = _get(world, _path(world, 'communities'), world['follows']).get_json()
    assert collection['type'] == 'OrderedCollection' and collection['first'] == f"{_base(world)}/communities?page=true"
    assert 'totalItems' not in collection


def test_the_joined_list_holds_what_following_holds_of_communities(world):
    kept = _community('grkept')
    banned_from = _community('grbannedfrom')
    banned = _community('grbanned', banned=True)
    gone = _community('grgone')
    _community('grnotjoined')
    for community in (kept, banned, gone):
        _join(world, community)
    _join(world, banned_from, banned=True)
    from datetime import datetime
    gone.ap_deleted_at = datetime(2026, 12, 1)
    db.session.commit()
    assert _names(_all(world, 'communities', world['follows'])) == ['grkept']


def test_a_cursor_that_does_not_name_a_joined_community_is_the_first_page(world):
    _join(world, _community('grone'))
    stranger = _community('grstranger')
    for cursor in ('x', '0', '99999999999', str(stranger.id)):
        page = _get(world, _path(world, f'communities?page=true&max_id={cursor}'), world['follows']).get_json()
        assert _names(page['orderedItems']) == ['grone'] and page['id'].endswith('?page=true')


# ------------------------------------------------------------------------------------------------------------- K4


def test_the_directory_is_most_members_first_marks_joined_and_pages(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    small = _community('grsmall', members=1)
    _community('grbig', members=30)
    _community('grnone', members=None)
    tie_a = _community('grtiea', members=5)
    tie_b = _community('grtieb', members=5)
    _join(world, small)
    items = _all(world, 'communities/all', world['follows'])
    assert _names(items) == ['grbig', tie_b.name, tie_a.name, 'grsmall', 'grnone']
    assert [item['joined'] for item in items if item['preferredUsername'].startswith('gr')] == \
        [False, False, False, True, False]


def test_the_directory_keeps_the_alpha_apis_gates(world):
    other_instance = Instance(domain='blocked.example', software='lemmy')
    db.session.add(other_instance)
    db.session.commit()
    _community('grshown')
    _community('grprivate', private=True)
    member_private = _community('grmemberprivate', private=True)
    _join(world, member_private)
    _community('grbannedc', banned=True)
    banned_from = _community('grbannedfromc')
    db.session.add(CommunityBan(user_id=world['me'].id, community_id=banned_from.id))
    blocked = _community('grblockedc')
    db.session.add(CommunityBlock(user_id=world['me'].id, community_id=blocked.id))
    _community('grblockedinstance', instance_id=other_instance.id)
    db.session.add(InstanceBlock(user_id=world['me'].id, instance_id=other_instance.id))
    _community('grnsfw', nsfw=True)
    _community('grnsfl', nsfl=True)
    _community('grgenai', ai_generated=True)
    world['me'].hide_nsfw, world['me'].hide_nsfl, world['me'].hide_gen_ai = 0, 0, 0   # Show (new accounts hide)
    db.session.commit()
    _uncache(world['me'])
    assert sorted(_names(_all(world, 'communities/all', world['follows']))) == \
        ['grgenai', 'grmemberprivate', 'grnsfl', 'grnsfw', 'grshown']
    world['me'].hide_nsfw, world['me'].hide_nsfl, world['me'].hide_gen_ai = 1, 1, 1
    db.session.commit()
    assert sorted(_names(_all(world, 'communities/all', world['follows']))) == ['grmemberprivate', 'grshown']
    world['me'].hide_nsfw, world['me'].hide_nsfl, world['me'].hide_gen_ai = 2, 3, 2   # blur and the like still show
    db.session.commit()
    assert sorted(_names(_all(world, 'communities/all', world['follows']))) == \
        ['grgenai', 'grmemberprivate', 'grnsfl', 'grnsfw', 'grshown']


def test_the_directory_searches_name_title_and_id_and_keeps_q_in_its_links(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    _community('grcooking', title='Kitchen', members=2)
    _community('grgarden', title='Cooking outdoors', members=1)
    _community('grremote', title='Elsewhere', ap_id='bakery@cooking.example')
    _community('grliteral', title='100% real_name')
    _community('grother', title='Other')
    assert sorted(_names(_all(world, 'communities/all', world['follows'], '?page=true&q=COOKING'))) == \
        ['grcooking', 'grgarden', 'grremote']
    first = _get(world, _path(world, 'communities/all?page=true&q=cooking'), world['follows']).get_json()
    assert first['id'].endswith('?page=true&q=cooking') and '&q=cooking&max_id=' in first['next']
    collection = _get(world, _path(world, 'communities/all?q=cooking'), world['follows']).get_json()
    assert collection['id'].endswith('/communities/all?q=cooking')
    assert collection['first'].endswith('/communities/all?page=true&q=cooking')
    assert _names(_all(world, 'communities/all', world['follows'], '?page=true&q=0%25%20r')) == ['grliteral']
    assert _names(_all(world, 'communities/all', world['follows'], '?page=true&q=grl_teral')) == []   # _ is literal
    _community('grlong', title='w' * 100)
    assert _names(_all(world, 'communities/all', world['follows'], '?page=true&q=' + 'w' * 150)) == ['grlong']   # cut


# ------------------------------------------------------------------------------------------------------------- K5


def test_a_communitys_posts_newest_first_joined_or_not_without_comments(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    community = _community('grposts')
    posts = [_post(community, world['other']) for _ in range(3)]
    make_post_reply(posts[0], world['other'])
    _post(community, world['other'], deleted=True)
    db.session.commit()
    suffix = f'communities/{community.id}'
    collection = _get(world, _path(world, suffix), world['statuses']).get_json()
    assert collection['type'] == 'OrderedCollection' and collection['first'] == f"{_base(world)}/{suffix}?page=true"
    first = _get(world, _path(world, suffix + '?page=true'), world['statuses']).get_json()
    assert first['partOf'] == f"{_base(world)}/{suffix}" and 'next' in first
    items = _all(world, suffix, world['statuses'])
    assert [item['object']['id'] for item in items] == [post.ap_id for post in reversed(posts)]
    expected = create_activity_of(posts[2])
    expected['object']['comments'] = f"{_base(world)}/posts/{posts[2].id}/comments"   # stage 7's C1
    expected['object']['attributedTo'] = reader_media.person_inline(posts[2].author, 'https://test.piefed.local')   # media M3
    expected['object'].update(c2s.reader_state(posts[2], world['me']))   # stage 22's V1, B3, S1
    assert items[0] == expected


def test_a_community_they_may_not_see_or_that_does_not_exist_is_404(world):
    hidden = _community('grhiddenposts', private=True)
    for community_id in (hidden.id, 99999999, 2 ** 40):
        assert _get(world, _path(world, f'communities/{community_id}?page=true'), world['statuses']).status_code == 404


# ------------------------------------------------------------------------------------------------------------- K6


@pytest.mark.parametrize('suffix, scope', [('communities', 'read:follows'), ('communities/all', 'read:follows'),
                                           ('communities/{id}', 'read:statuses')])
def test_who_may_read(world, suffix, scope):
    community = _community('grwho')
    path = _path(world, suffix.format(id=community.id) + '?page=true')
    for token in (None, 'nonsense'):
        response = _get(world, path, token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], scope)
    apps, _refresh = tokens.issue_token(world['app'], None, scope)
    for token in (theirs, apps):
        assert _get(world, path, token).status_code == 403
    wrong = world['statuses'] if scope == 'read:follows' else world['follows']
    response = _get(world, path, wrong)
    assert response.status_code == 403 and scope in response.headers['WWW-Authenticate']
    right = world['follows'] if scope == 'read:follows' else world['statuses']
    response = _get(world, path, right)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['Vary'].startswith('Accept, Authorization')
    browser = _get(world, path, right, accept='text/html')
    assert browser.status_code == 302 and browser.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    for endpoint in ('user_communities', 'user_community_directory', 'user_community_posts'):
        assert f'activitypub.{endpoint}' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    _join(world, _community('grsecure'))
    assert _names(_all(world, 'communities', world['follows'])) == ['grsecure']
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:follows')
    for token in (theirs, None):
        response = _get(world, _path(world, 'communities'), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


def test_secure_modes_minimal_person_document_names_both(world):
    assert 'communities' in MINIMAL_ACTOR_FIELDS and 'communityDirectory' in MINIMAL_ACTOR_FIELDS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['communities'] == f"{document['id']}/communities"
    assert document['communityDirectory'] == f"{document['id']}/communities/all"
    assert 'streams' not in document
