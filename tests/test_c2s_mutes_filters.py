"""C2S stage 27, blocks of communities, servers and websites, mutes and keyword filters (spec
docs/superpowers/specs/2026-12-26-c2s-mutes-filters-design.md §5): the owner's lists of them, what the outbox does with
a Block, an Ignore, a filter's Create, Update and Delete and their Undo, and the filters applied to the owner's lists."""
import itertools
import json
import logging
from datetime import date, timedelta

import pytest

import app.activitypub.routes as ap_routes
from app import db
from app.activitypub import c2s_mutes
from app.models import ActivityPubLog, CommunityBlock, DomainBlock, Filter, InstanceBlock, Site, UserMute, utcnow
from app.oauth_server import tokens
from tests.factories import make_community, make_community_block, make_community_member, make_domain, \
    make_domain_block, make_instance, make_instance_block, make_post, make_post_reply, make_user

AS = 'application/activity+json'
ALL = 'read:statuses write:statuses read:blocks write:blocks read:mutes write:mutes read:filters write:filters'
_SERIAL = itertools.count(1)


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    people = {name: make_user(None, f'mf{name}', local=True, with_keys=True) for name in ('me', 'other')}
    for person in people.values():
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    peer = make_instance('mfpeer.example')
    far = make_user(peer, 'mffar')
    community = make_community('mfcommunity')
    news = make_domain('news.example')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, people['me'], ALL)
    return {**people, 'peer': peer, 'far': far, 'community': community, 'news': news, 'app': registered,
            'token': access, 'client': app.test_client()}


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path.replace('https://test.piefed.local', ''), headers=headers)


def _read(world, path) -> dict:
    response = _get(world, path, world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.mimetype == AS and response.headers['Cache-Control'] == 'private, no-store'
    return response.get_json()


def _list(world, path) -> list[dict]:
    return _read(world, f"/u/{world['me'].user_name}/{path}?page=1")['orderedItems']


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {token or world['token']}"})


def _ok(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _filter(world, **fields) -> dict:
    return {'type': 'Filter', 'name': 'Spoilers', 'keywords': ['finale'], 'places': ['home', 'posts', 'comments'],
            'action': 'warn', **fields}


def _row(world, **columns) -> Filter:
    row = Filter(user_id=world['me'].id, title='Spoilers', keywords='finale', filter_home=True, filter_posts=True,
                 filter_replies=True, hide_type=0)
    for column, value in columns.items():
        setattr(row, column, value)
    db.session.add(row)
    db.session.commit()
    return row


def _post(world, title, author=None, minutes_ago=0):
    post = make_post(world['community'], author or world['other'], f'https://test.piefed.local/post/mf{next(_SERIAL)}',
                     title=title)
    post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
    db.session.commit()
    return post


# ----------------------------------------------------------------------------------------------------- F1, F2


def test_the_actor_names_each_list_and_its_term(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    base = world['me'].public_url()
    assert {term: document[term] for term in ('blockedCommunities', 'blockedServers', 'blockedWebsites', 'muted',
                                              'filters')} == \
        {'blockedCommunities': f'{base}/blocked/communities', 'blockedServers': f'{base}/blocked/servers',
         'blockedWebsites': f'{base}/blocked/websites', 'muted': f'{base}/muted', 'filters': f'{base}/filters'}
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['muted'] == {'@id': 'c2s:muted', '@type': '@id'} and terms['Filter'] == 'c2s:Filter'
    assert terms['filtered'] == {'@id': 'c2s:filtered'}


def test_secure_modes_minimal_document_names_them_too(world):
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['filters'] == f"{world['me'].public_url()}/filters"
    assert document['blockedWebsites'] == f"{world['me'].public_url()}/blocked/websites"
    # and the owner reads each with a token, unsigned
    for path in ('blocked/communities', 'blocked/servers', 'blocked/websites', 'muted', 'filters'):
        assert _list(world, path) == [], path
    row = _row(world)
    assert _read(world, f"/u/{world['me'].user_name}/filters/{row.id}")['type'] == 'Filter'


def test_each_list_lists_the_owners_own_latest_first_in_numbered_pages(world, monkeypatch):
    monkeypatch.setattr(ap_routes, 'OUTBOX_PAGE_SIZE', 1)
    me = world['me']
    second_community = make_community('mfsecond')
    for row in (CommunityBlock(user_id=me.id, community_id=world['community'].id, created_at=utcnow() - timedelta(1)),
                CommunityBlock(user_id=me.id, community_id=second_community.id, created_at=utcnow()),
                CommunityBlock(user_id=world['other'].id, community_id=world['community'].id)):
        db.session.add(row)
    db.session.commit()
    collection = _read(world, f'/u/{me.user_name}/blocked/communities')
    assert collection == {'@context': collection['@context'], 'type': 'OrderedCollection',
                          'id': f'{me.public_url()}/blocked/communities',
                          'first': f'{me.public_url()}/blocked/communities?page=1'}
    page = _read(world, collection['first'])
    [item] = page['orderedItems']
    assert (item['type'], item['id'], item['joined']) == ('Group', second_community.public_url(), False)
    assert page['next'] == f'{me.public_url()}/blocked/communities?page=2'
    page = _read(world, page['next'])
    assert [row['id'] for row in page['orderedItems']] == [world['community'].public_url()] and 'next' not in page
    assert _read(world, f'/u/{me.user_name}/blocked/communities?page=nonsense')['id'].endswith('?page=1')


def test_servers_websites_and_muted_people_are_listed_as_named(world):
    me = world['me']
    make_instance_block(me, world['peer'])
    make_domain_block(me, world['news'])
    db.session.add(UserMute(muter_id=me.id, muted_id=world['far'].id))
    db.session.add(UserMute(muter_id=me.id, muted_id=world['other'].id, expires_at=utcnow() - timedelta(1)))
    db.session.commit()
    assert _list(world, 'blocked/servers') == [{'type': 'Application', 'id': 'https://mfpeer.example/',
                                                'name': 'mfpeer.example'}]
    assert _list(world, 'blocked/websites') == [{'type': 'Link', 'href': 'https://news.example/',
                                                 'name': 'news.example'}]
    [person] = _list(world, 'muted')   # an expired mute is none
    assert (person['type'], person['id'], person['preferredUsername']) == ('Person', world['far'].public_url(), 'mffar')


def test_only_the_owner_reads_each_with_its_scope(world):
    other, _ = tokens.issue_token(world['app'], world['other'], ALL)
    blocks, _ = tokens.issue_token(world['app'], world['me'], 'read:blocks')
    for path, scope_ok in (('blocked/communities', True), ('blocked/servers', True), ('blocked/websites', True),
                           ('muted', False), ('filters', False)):
        address = f"/u/{world['me'].user_name}/{path}"
        assert _get(world, address).status_code == _get(world, address, 'nonsense').status_code == 401
        assert _get(world, address, other).status_code == 403
        assert _get(world, address, blocks).status_code == (200 if scope_ok else 403)
    assert _get(world, f"/u/{world['me'].user_name}/filters/1").status_code == 401


def test_a_browser_goes_to_the_websites_filter_page(world):
    for path in ('blocked/servers', 'muted', 'filters', 'filters/3'):
        response = _get(world, f"/u/{world['me'].user_name}/{path}", accept='text/html')
        assert response.status_code == 302 and response.headers['Location'].endswith('/user/settings/filters')


# ------------------------------------------------------------------------------------------------- F3, F4


def test_a_community_is_blocked_and_unblocked(world):
    community = world['community']
    done = _ok(_send(world, {'type': 'Block', 'object': community.public_url()}))
    assert (done['type'], done['object']) == ('Block', community.public_url()) and 'to' not in done
    assert CommunityBlock.query.filter_by(user_id=world['me'].id, community_id=community.id).count() == 1
    _ok(_send(world, {'type': 'Block', 'object': {'type': 'Group', 'id': community.public_url()}}))   # again: no change
    assert CommunityBlock.query.filter_by(user_id=world['me'].id).count() == 1
    undone = _ok(_send(world, {'type': 'Undo', 'object': done['id']}))
    assert undone['object'] == {'type': 'Block', 'actor': world['me'].public_url(), 'object': community.public_url()}
    assert CommunityBlock.query.filter_by(user_id=world['me'].id).count() == 0
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': community.public_url()}}))   # lifted already


def test_a_community_not_blocked_is_unblocked_already(world):
    undone = _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': world['community'].public_url()}}))
    assert undone['object']['object'] == world['community'].public_url()
    assert CommunityBlock.query.count() == 0


def test_a_community_banned_since_is_still_the_owners_to_unblock(world):
    community = world['community']
    make_community_block(world['me'], community)
    community.banned = True
    db.session.commit()
    _refused(_send(world, {'type': 'Block', 'object': community.public_url()}), 422, 'unknown object')
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': community.public_url()}}))
    assert CommunityBlock.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_server_is_blocked_by_its_root_address(world):
    done = _ok(_send(world, {'type': 'Block', 'object': 'https://mfpeer.example/'}))
    assert done['object'] == {'type': 'Application', 'id': 'https://mfpeer.example/', 'name': 'mfpeer.example'}
    assert InstanceBlock.query.filter_by(user_id=world['me'].id, instance_id=world['peer'].id).count() == 1
    _ok(_send(world, {'type': 'Undo', 'object': done['id']}))
    assert InstanceBlock.query.filter_by(user_id=world['me'].id).count() == 0
    _ok(_send(world, {'type': 'Block', 'object': {'type': 'Application', 'id': 'https://mfpeer.example'}}))
    assert InstanceBlock.query.filter_by(user_id=world['me'].id).count() == 1


def test_the_owners_own_server_and_one_unknown_here_are_refused(world):
    _refused(_send(world, {'type': 'Block', 'object': 'https://test.piefed.local/'}), 403,
             'You cannot block your own server')
    _refused(_send(world, {'type': 'Block', 'object': 'https://nowhere.example/'}), 422, 'unknown object')
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': 'https://nowhere.example/'}}), 422,
             'unknown object')
    for address in ('http://mfpeer.example/', 'https://mfpeer.example/about', 'https://mfpeer.example/?q=1',
                    'https://[mfpeer.example/', None):
        _refused(_send(world, {'type': 'Block', 'object': address}), 422, 'unknown object')
    for kind in ('Block', 'Ignore'):   # an Undo naming nothing
        assert _send(world, {'type': 'Undo', 'object': {'type': kind}}).status_code == 422
    assert InstanceBlock.query.count() == 0


def test_a_website_is_blocked_by_a_link(world):
    done = _ok(_send(world, {'type': 'Block', 'object': {'type': 'Link', 'href': 'https://News.example/story/1'}}))
    assert done['object'] == {'type': 'Link', 'href': 'https://news.example/', 'name': 'news.example'}
    assert DomainBlock.query.filter_by(user_id=world['me'].id, domain_id=world['news'].id).count() == 1
    _ok(_send(world, {'type': 'Undo', 'object': done['id']}))
    assert DomainBlock.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_website_no_post_links_to_or_this_servers_own_is_refused(world):
    _refused(_send(world, {'type': 'Block', 'object': {'type': 'Link', 'href': 'https://unlinked.example/'}}), 422,
             'unknown object')
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Block',
                                                       'object': {'type': 'Link', 'href': 'https://unlinked.example/'}}}),
             422, 'unknown object')
    make_domain('test.piefed.local')
    _refused(_send(world, {'type': 'Block', 'object': {'type': 'Link', 'href': 'https://test.piefed.local/x'}}), 403,
             "You cannot block this server's own website")
    for link in ({'type': 'Link', 'href': 'https://[bad'}, {'type': 'Link', 'href': 'mailto:'}, {'type': 'Link'}):
        _refused(_send(world, {'type': 'Block', 'object': link}), 422, 'unknown object')


def test_blocks_need_write_blocks(world):
    narrow, _ = tokens.issue_token(world['app'], world['me'], 'write:statuses')
    response = _send(world, {'type': 'Block', 'object': 'https://mfpeer.example/'}, narrow)
    assert response.status_code == 403 and InstanceBlock.query.count() == 0


def test_a_blocked_community_leaves_the_owners_lists(world):
    post = _post(world, 'in the community')
    make_community_member(world['me'], world['community'])
    path = f"/u/{world['me'].user_name}/timelines/communities?page=true"
    assert post.ap_id in [item['object']['id'] for item in _read(world, path)['orderedItems']]
    _ok(_send(world, {'type': 'Block', 'object': world['community'].public_url()}))
    assert post.ap_id not in [item['object']['id'] for item in _read(world, path)['orderedItems']]


# ------------------------------------------------------------------------------------------------------ F5


def test_a_person_is_muted_with_their_notifications_until_unmuted(world):
    done = _ok(_send(world, {'type': 'Ignore', 'object': world['far'].public_url()}))
    assert (done['type'], done['object']) == ('Ignore', world['far'].public_url())
    mute = UserMute.query.filter_by(muter_id=world['me'].id, muted_id=world['far'].id).one()
    assert (mute.notifications, mute.expires_at) == (True, None)
    undone = _ok(_send(world, {'type': 'Undo', 'object': done['id']}))
    assert undone['object']['type'] == 'Ignore' and UserMute.query.count() == 0
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': world['far'].public_url()}}))


def test_a_mute_needs_write_mutes_and_a_conversation_ignore_does_not(world):
    narrow, _ = tokens.issue_token(world['app'], world['me'], 'write:statuses write:blocks')
    response = _send(world, {'type': 'Ignore', 'object': world['far'].public_url()}, narrow)
    assert response.status_code == 403 and UserMute.query.count() == 0
    response = _send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': world['far'].public_url()}}, narrow)
    assert response.status_code == 403
    # an Ignore of anything that is not a person is still stage 11's, of a conversation
    response = _send(world, {'type': 'Ignore', 'object': f"{world['me'].public_url()}/conversations/999999"}, narrow)
    assert response.status_code == 422


def test_oneself_or_no_one_is_not_muted(world):
    _send(world, {'type': 'Ignore', 'object': world['me'].public_url()})
    _send(world, {'type': 'Ignore', 'object': 'https://nobody.example/u/x'})
    assert UserMute.query.count() == 0
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': world['community'].public_url()}}),
             422, 'unsupported activity')


def test_a_muted_person_deleted_since_is_still_the_owners_to_unmute(world):
    db.session.add(UserMute(muter_id=world['me'].id, muted_id=world['far'].id))
    world['far'].deleted = True
    db.session.commit()
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': world['far'].public_url()}}), 422,
             'unsupported activity')
    world['far'].deleted, world['far'].banned = False, True
    db.session.commit()
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': world['far'].ap_profile_id}}))


# --------------------------------------------------------------------------------------------------- F6, F7


def test_a_filter_is_made_read_changed_and_deleted(world):
    end = (date.today() + timedelta(days=7)).isoformat()
    done = _ok(_send(world, {'type': 'Create', 'object': _filter(world, keywords=[' finale ', 'the twist'],
                                                                 places=['posts'], action='hide', endTime=end)}))
    row = Filter.query.filter_by(user_id=world['me'].id).one()
    address = f"{world['me'].public_url()}/filters/{row.id}"
    assert done['object'] == {'type': 'Filter', 'id': address, 'name': 'Spoilers', 'keywords': ['finale', 'the twist'],
                              'places': ['posts'], 'action': 'hide', 'endTime': end}
    assert (row.keywords, row.filter_home, row.filter_posts, row.filter_replies, row.hide_type) == \
        ('finale\nthe twist', False, True, False, 1)
    assert _list(world, 'filters') == [done['object']]
    read = _read(world, address)
    assert {key: value for key, value in read.items() if key != '@context'} == done['object']
    changed = _ok(_send(world, {'type': 'Update', 'object': _filter(world, id=address, name='Show')}))
    assert changed['object'] == {'type': 'Filter', 'id': address, 'name': 'Show', 'keywords': ['finale'],
                                 'places': ['home', 'posts', 'comments'], 'action': 'warn'}
    assert db.session.get(Filter, row.id).expire_after is None
    gone = _ok(_send(world, {'type': 'Delete', 'object': address}))
    assert gone['object'] == address and Filter.query.count() == 0
    assert _get(world, address, world['token']).status_code == 404


def test_an_expired_filter_is_still_listed_with_its_end(world):
    row = _row(world, expire_after=date.today() - timedelta(days=1))
    [item] = _list(world, 'filters')
    assert item['endTime'] == row.expire_after.isoformat()


@pytest.mark.parametrize('fields, error', [
    ({'name': 'ab'}, 'Validation failed: a name is 3 to 50 characters'),
    ({'name': 'x' * 51}, 'Validation failed: a name is 3 to 50 characters'),
    ({'name': 5}, 'Validation failed: a name is 3 to 50 characters'),
    ({'keywords': []}, 'Validation failed: keywords is a list of words or phrases'),
    ({'keywords': 'finale'}, 'Validation failed: keywords is a list of words or phrases'),
    ({'keywords': [3]}, 'Validation failed: keywords is a list of words or phrases'),
    ({'keywords': ['a\nb']}, 'Validation failed: a keyword is one line of text'),
    ({'keywords': ['  ']}, 'Validation failed: a keyword is one line of text'),
    ({'keywords': ['ab']}, 'Validation failed: the keywords are 3 to 500 characters'),
    ({'keywords': ['x' * 501]}, 'Validation failed: the keywords are 3 to 500 characters'),
    ({'places': []}, 'Validation failed: places is a list of home, posts and comments'),
    ({'places': ['notifications']}, 'Validation failed: places is a list of home, posts and comments'),
    ({'action': 'blur'}, 'Validation failed: action is warn or hide'),
    ({'endTime': 'soon'}, 'Validation failed: endTime is a date, YYYY-MM-DD'),
    ({'endTime': '2026-02-30'}, 'Validation failed: endTime is a date, YYYY-MM-DD'),
    ({'endTime': date.today().isoformat()}, 'Validation failed: endTime is after today'),
])
def test_the_websites_checks_refuse_a_filter(world, fields, error):
    _refused(_send(world, {'type': 'Create', 'object': _filter(world, **fields)}), 400, error)
    assert Filter.query.count() == 0


def test_another_persons_filter_or_none_is_unknown(world):
    theirs = Filter(user_id=world['other'].id, title='Theirs', keywords='word', filter_home=True, hide_type=0)
    db.session.add(theirs)
    db.session.commit()
    mine = _row(world)
    for address in (f"{world['me'].public_url()}/filters/{theirs.id}", f"{world['me'].public_url()}/filters/99999999999",
                    f"{world['other'].public_url()}/filters/{theirs.id}"):
        _refused(_send(world, {'type': 'Update', 'object': _filter(world, id=address)}), 422, 'unknown object')
        assert _get(world, address, world['token']).status_code in (403, 404)
    assert _get(world, f"/u/{world['me'].user_name}/filters/{theirs.id}", world['token']).status_code == 404
    assert c2s_mutes.own_filter(world['me'], f"{world['me'].public_url()}/filters/{mine.id}") == mine
    assert c2s_mutes.own_filter(world['me'], f"{world['me'].public_url()}/filters/x") is None
    assert db.session.get(Filter, theirs.id).title == 'Theirs'


def test_filters_need_their_scopes(world):
    narrow, _ = tokens.issue_token(world['app'], world['me'], 'write:statuses read:blocks')
    assert _send(world, {'type': 'Create', 'object': _filter(world)}, narrow).status_code == 403
    row = _row(world)
    assert _send(world, {'type': 'Delete', 'object': f"{world['me'].public_url()}/filters/{row.id}"},
                 narrow).status_code == 403
    assert _get(world, f"/u/{world['me'].user_name}/filters/{row.id}", narrow).status_code == 403


# ------------------------------------------------------------------------------------------------------- F8


def _items(world, path) -> dict:
    return {item['object']['id']: item['object'] for item in _read(world, path)['orderedItems']}


def test_a_warn_filter_marks_and_a_hide_filter_leaves_out_in_a_communitys_posts(world):
    caught = _post(world, 'The finale tonight', minutes_ago=2)
    hidden = _post(world, 'The twist revealed', minutes_ago=1)
    kept = _post(world, 'A classic passage')
    mine = _post(world, 'My finale', author=world['me'])
    _row(world, keywords='finale')
    _row(world, title='Twists', keywords='twist', hide_type=1)
    path = f"/u/{world['me'].user_name}/communities/{world['community'].id}?page=true"
    items = _items(world, path)
    assert items[caught.ap_id]['filtered'] == 'Spoilers'
    assert hidden.ap_id not in items
    assert 'filtered' not in items[kept.ap_id] and 'filtered' not in items[mine.ap_id]   # never one's own
    items = _items(world, f"/u/{world['me'].user_name}/communities/{world['community'].id}?sort=new&page=1")
    assert items[caught.ap_id]['filtered'] == 'Spoilers' and hidden.ap_id not in items


def test_each_list_takes_the_websites_place(world):
    post = _post(world, 'The finale tonight')
    _row(world, keywords='finale', filter_home=False, filter_posts=True, filter_replies=False)
    community = f"/u/{world['me'].user_name}/communities/{world['community'].id}?page=true"
    make_community_member(world['me'], world['community'])
    timeline = f"/u/{world['me'].user_name}/timelines/communities?page=true"
    assert _items(world, community)[post.ap_id]['filtered'] == 'Spoilers'
    assert 'filtered' not in _items(world, timeline)[post.ap_id]   # the timelines take home's
    Filter.query.update({'filter_home': True, 'filter_posts': False})
    db.session.commit()
    assert 'filtered' not in _items(world, community)[post.ap_id]
    assert _items(world, timeline)[post.ap_id]['filtered'] == 'Spoilers'


def test_an_expired_filter_applies_nowhere(world):
    post = _post(world, 'The finale tonight')
    _row(world, expire_after=date.today())
    path = f"/u/{world['me'].user_name}/communities/{world['community'].id}?page=true"
    assert 'filtered' not in _items(world, path)[post.ap_id]


def test_a_comment_is_marked_even_by_a_hide_filter(world):
    post = _post(world, 'A thread')
    comment = make_post_reply(post, world['other'], body='after the finale')
    plain = make_post_reply(post, world['other'], body='nothing here')
    for reply in (comment, plain):
        reply.ap_id = f'https://test.piefed.local/comment/mf{reply.id}'
    db.session.commit()
    _row(world, keywords='finale', hide_type=1)
    page = _read(world, f"/u/{world['me'].user_name}/posts/{post.id}/comments?page=1")
    marks = {item['object']['id']: item['object'].get('filtered') for item in page['orderedItems']}
    assert marks == {comment.ap_id: 'Spoilers', plain.ap_id: None}


def test_the_screen_passes_items_through_when_no_filter_applies(world, app):
    with app.test_request_context():
        items = [{'object': {'id': 'x'}}]
        assert c2s_mutes.screened(world['me'], 'home', [None], items) is items
        _row(world)
        assert c2s_mutes.screened(world['me'], 'posts', [None], items) == items   # nothing a filter can match


def test_each_change_is_logged_without_what_it_names(world, caplog):
    caplog.set_level(logging.INFO)
    _ok(_send(world, {'type': 'Create', 'object': _filter(world, keywords=['secretword'])}))
    _ok(_send(world, {'type': 'Block', 'object': 'https://mfpeer.example/'}))
    _ok(_send(world, {'type': 'Ignore', 'object': world['far'].public_url()}))
    logged = '\n'.join(record.getMessage() for record in caplog.records if 'C2S' in record.getMessage())
    assert f"C2S filter made by account {world['me'].id}" in logged and 'server block' in logged and 'mute' in logged
    assert 'secretword' not in logged and 'mfpeer' not in logged and 'mffar' not in logged
    assert ActivityPubLog.query.filter_by(activity_type='Create').one().activity_json.count('secretword') == 1


def test_search_takes_homes_filters_and_tags_and_tube_take_community_posts(world):
    from app.constants import POST_TYPE_VIDEO
    from app.models import Tag
    searched = _post(world, 'zqfinale tonight')
    searched.indexable = True
    tagged = _post(world, 'zqtagged finale')
    tagged.tags.append(Tag(name='zqtag', display_as='zqtag'))
    video = _post(world, 'A finale video')
    video.type, video.url = POST_TYPE_VIDEO, 'https://videos.example/finale.mp4'
    db.session.commit()
    _row(world, keywords='zqfinale', filter_home=True, filter_posts=False, filter_replies=False)
    _row(world, title='Endings', keywords='finale', filter_home=False, filter_posts=True, filter_replies=False,
         hide_type=1)
    me = world['me'].user_name
    assert _items(world, f'/u/{me}/search?type=posts&q=zqfinale&page=1')[searched.ap_id]['filtered'] == 'Spoilers'
    assert tagged.ap_id not in _items(world, f'/u/{me}/tag?name=zqtag&page=1')   # hidden completely
    assert video.ap_id not in _items(world, f'/u/{me}/tube/recent?page=1')
    Filter.query.filter_by(title='Endings').update({'hide_type': 0})
    db.session.commit()
    assert _items(world, f'/u/{me}/tag?name=zqtag&page=1')[tagged.ap_id]['filtered'] == 'Endings'
    assert _items(world, f'/u/{me}/tube/recent?page=1')[video.ap_id]['filtered'] == 'Endings'


# ------------------------------------------------------------------------- hidden here: as never known


def _answer(response) -> tuple:
    return response.status_code, response.get_json()


def test_an_undo_of_a_community_hidden_here_answers_as_an_unknown_one(world, monkeypatch):
    community = world['community']
    monkeypatch.setattr(c2s_mutes, 'hidden_here', lambda obj, signed_in=None: obj.id == community.id)
    unknown = _answer(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': 'https://nowhere.example/c/x'}}))
    hidden = _answer(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': community.public_url()}}))
    assert hidden == unknown and unknown[0] == 422


def test_an_undo_of_a_server_hidden_here_answers_as_an_unknown_one(world, monkeypatch):
    monkeypatch.setattr(c2s_mutes, 'instance_visible_here', lambda instance_id: instance_id != world['peer'].id)
    unknown = _answer(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': 'https://nowhere.example/'}}))
    hidden = _answer(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': 'https://mfpeer.example/'}}))
    assert hidden == unknown and unknown[0] == 422


def test_a_website_hidden_here_answers_as_an_unknown_one_never_as_this_servers_own(world, monkeypatch):
    monkeypatch.setattr(c2s_mutes, 'host_hidden_here', lambda name: name in ('news.example', 'test.piefed.local'))
    for kind in ('Block', 'Undo'):
        def sent(href, kind=kind):
            link = {'type': 'Link', 'href': href}
            body = {'type': 'Block', 'object': link} if kind == 'Block' else \
                {'type': 'Undo', 'object': {'type': 'Block', 'object': link}}
            return _answer(_send(world, body))
        unknown = sent('https://nowhere.example/')
        assert sent('https://news.example/') == sent('https://test.piefed.local/') == unknown and unknown[0] == 422
    assert DomainBlock.query.count() == 0


def test_an_undo_ignore_of_a_person_hidden_here_answers_as_one_of_nobody(world, monkeypatch):
    monkeypatch.setattr(c2s_mutes, 'visible_person', lambda person: None)
    nobody = _answer(_send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': 'https://nowhere.example/u/x'}}))
    hidden = _answer(_send(world, {'type': 'Undo', 'object': {'type': 'Ignore', 'object': world['other'].public_url()}}))
    assert hidden == nobody and nobody[0] == 422


def test_the_lists_leave_out_what_is_hidden_here(world, monkeypatch):
    me = world['me']
    make_community_block(me, world['community'])
    db.session.add_all([InstanceBlock(user_id=me.id, instance_id=world['peer'].id),
                        DomainBlock(user_id=me.id, domain_id=world['news'].id),
                        UserMute(muter_id=me.id, muted_id=world['other'].id)])
    db.session.commit()
    assert all(_list(world, path) for path in ('blocked/communities', 'blocked/servers', 'blocked/websites', 'muted'))
    hidden = {world['community'].id, world['other'].id}
    monkeypatch.setattr(c2s_mutes, 'without_hidden_here',
                        lambda query, model, signed_in=None: query.filter(model.id.not_in(hidden)))
    monkeypatch.setattr(c2s_mutes, 'hidden_instance_ids', lambda: frozenset({world['peer'].id}))
    monkeypatch.setattr(c2s_mutes, 'host_not_hidden_clause', lambda column: column != 'news.example')
    for path in ('blocked/communities', 'blocked/servers', 'blocked/websites', 'muted'):
        assert _list(world, path) == [], path
