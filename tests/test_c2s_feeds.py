"""The C2S feed and topic reads, stage 29 (spec docs/superpowers/specs/2026-12-26-c2s-feeds-topics-design.md G1-G6,
G12): the owner lists their feeds and the server's, reads a feed's or a topic's posts, and reads the topic tree."""
import json
from itertools import count

import pytest

from app import db
import app.activitypub.actor as activitypub_actor
import app.shared.feed as shared_feed
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.models import CommunityBan, Feed, FeedItem, FeedMember, File, Topic
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_feed, make_feed_item, make_feed_member, \
    make_instance, make_local_feed, make_post, make_user

_SERIAL = count()
AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'feedsme', local=True, with_keys=True)
    other = make_user(None, 'feedsother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    db.session.commit()
    follows, _refresh = tokens.issue_token(registered, me, 'read:follows')
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    theirs, _refresh = tokens.issue_token(registered, other, 'read:follows read:statuses')
    return {'me': me, 'other': other, 'follows': follows, 'statuses': statuses, 'theirs': theirs,
            'client': app.test_client()}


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
    """This file's feeds among `items`, in order."""
    return [item['preferredUsername'] for item in items if item['preferredUsername'].startswith('fd')]


def _feed(name, owner=None, public=True, title=None, **columns):
    feed = make_local_feed(name, public=public, user=owner)
    feed.title = title or name
    for column, value in columns.items():
        setattr(feed, column, value)
    db.session.commit()
    if owner is not None:
        make_feed_member(owner, feed, is_owner=True)
    return feed


def _community(name, **columns):
    community = make_community(name)
    community.title = name
    for column, value in columns.items():
        setattr(community, column, value)
    db.session.commit()
    return community


def _post(community, author):
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/fd{next(_SERIAL)}')
    db.session.commit()
    return post


# ------------------------------------------------------------------------------------------------------------- G1


def test_the_person_names_the_three_reads_in_streams_and_defines_the_terms(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['feeds'] == f"{document['id']}/feeds/own"
    assert document['feedDirectory'] == f"{document['id']}/feeds/all"
    assert document['topics'] == f"{document['id']}/topics"
    assert document['streams'][-3:] == [document['feeds'], document['feedDirectory'], document['topics']]
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['feeds']['@type'] == terms['feedDirectory']['@type'] == terms['topics']['@type'] == '@id'
    assert terms['Feed'] == 'c2s:Feed' and terms['children'] == {'@id': 'c2s:children'}
    for term in ('subscribed', 'owned', 'public', 'nsfl'):
        assert terms[term] == {'@id': f'c2s:{term}', '@type': 'xsd:boolean'}


def test_secure_mode_keeps_the_addresses_and_lets_a_bearer_read_them(world):
    assert {'feeds', 'feedDirectory', 'topics'} <= set(MINIMAL_ACTOR_FIELDS)
    for endpoint in ('user_feeds', 'user_feed_directory', 'user_feed_posts', 'user_topics', 'user_topic_posts'):
        assert f'activitypub.{endpoint}' in BEARER_READ_ENDPOINTS


# ------------------------------------------------------------------------------------------------------------- G2


def test_a_feed_item_names_it_with_its_flags_posts_and_the_communities_the_owner_may_see(world):
    shown = _community('fdshown')
    hidden = _community('fdhidden', banned=True)
    plain = _feed('fdplain', owner=world['me'], public=False)
    for community in (shown, hidden):
        make_feed_item(plain, community)
    make_community_member(world['me'], shown)
    item = next(item for item in _all(world, 'feeds/own', world['follows']) if item['preferredUsername'] == 'fdplain')
    community = item.pop('communities')
    assert item == {'type': 'Feed', 'id': plain.public_url(), 'preferredUsername': 'fdplain', 'name': 'fdplain',
                    'url': plain.local_url(), 'sensitive': False, 'nsfl': False, 'public': False,
                    'posts': f"{_base(world)}/feeds/{plain.id}", 'subscribed': True, 'owned': True}
    assert [entry['preferredUsername'] for entry in community] == ['fdshown'] and community[0]['joined'] is True


def test_a_dressed_feed_has_its_summary_icon_and_sensitivity_and_another_s_feed_is_not_owned(world):
    icon = File(file_path='/static/media/feeds/fd.png')
    db.session.add(icon)
    db.session.commit()
    dressed = _feed('fddressed', owner=world['other'], description='About', description_html='<p>About</p>', nsfl=True, icon_id=icon.id)
    make_feed_member(world['me'], dressed)
    item = next(item for item in _all(world, 'feeds/own', world['follows']) if item['preferredUsername'] == 'fddressed')
    assert item['summary'] == '<p>About</p>' and item['icon']['type'] == 'Image'
    assert item['source'] == {'content': 'About', 'mediaType': 'text/markdown'}
    assert item['icon']['url'].endswith('fd.png')
    assert item['sensitive'] is False and item['nsfl'] is True and item['public'] is True   # NSFW alone, as G8 writes it
    assert item['subscribed'] is True and item['owned'] is False and item['communities'] == []


def test_an_untitled_feed_is_named_by_its_name(world):
    _feed('fduntitled', owner=world['me'])
    feed = next(item for item in _all(world, 'feeds/own', world['follows']) if item['preferredUsername'] == 'fduntitled')
    db.session.execute(db.text("UPDATE feed SET title = NULL WHERE name = 'fduntitled'"))
    db.session.commit()
    again = next(item for item in _all(world, 'feeds/own', world['follows']) if item['preferredUsername'] == 'fduntitled')
    assert feed['name'] == 'fduntitled' and again['name'] == 'fduntitled'
    assert 'summary' not in feed and 'source' not in feed


# ------------------------------------------------------------------------------------------------------------- G3


def test_the_own_list_holds_feeds_made_or_subscribed_to_by_title_and_pages(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    _feed('fdc', owner=world['me'], title='charlie')
    _feed('fda', owner=world['me'], title='Alpha', public=False)
    subscribed = _feed('fdb', owner=world['other'], title='bravo')
    make_feed_member(world['me'], subscribed)
    banned = _feed('fdbanned', owner=world['other'], title='banned')
    member = make_feed_member(world['me'], banned)
    member.is_banned = True
    _feed('fdtheirs', owner=world['other'], title='theirs')
    db.session.commit()
    first = _get(world, _path(world, 'feeds/own?page=true'), world['follows']).get_json()
    assert _names(first['orderedItems']) == ['fda', 'fdb'] and first['next'].endswith('&max_id=' + str(subscribed.id))
    assert _names(_all(world, 'feeds/own', world['follows'])) == ['fda', 'fdb', 'fdc']
    second = _get(world, _path(world, f'feeds/own?page=true&max_id={subscribed.id}'), world['follows']).get_json()
    assert second['id'] == f"{_base(world)}/feeds/own?page=true&max_id={subscribed.id}" and 'next' not in second
    collection = _get(world, _path(world, 'feeds/own'), world['follows']).get_json()
    assert collection['type'] == 'OrderedCollection' and collection['first'] == f"{_base(world)}/feeds/own?page=true"


def test_the_directory_holds_public_feeds_here_and_remote_ones_by_title(world):
    _feed('fdpub', owner=world['other'], title='Public')
    _feed('fdpriv', owner=world['other'], title='Private', public=False)
    _feed('fdmine', owner=world['me'], title='Mine private', public=False)
    remote = make_feed(make_instance('fdhost.example'), name='fdremote', public=True)
    remote.title = 'Remote'
    db.session.commit()
    assert _names(_all(world, 'feeds/all', world['follows'])) == ['fdpub', 'fdremote']


def test_a_cursor_naming_no_listed_feed_starts_at_the_first(world):
    _feed('fdone', owner=world['me'])
    assert _names(_all(world, 'feeds/own', world['follows'], '?page=true&max_id=999999')) == ['fdone']
    assert _names(_all(world, 'feeds/own', world['follows'], '?page=true&max_id=x')) == ['fdone']


# ------------------------------------------------------------------------------------------------------------- G4


def test_a_feed_s_posts_are_its_communities_posts_newest_first(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    inside, outside = _community('fdinside'), _community('fdoutside')
    feed = _feed('fdposts', owner=world['me'])
    make_feed_item(feed, inside)
    older, newer = _post(inside, world['other']), _post(inside, world['other'])
    _post(outside, world['other'])
    collection = _get(world, _path(world, f'feeds/{feed.id}'), world['statuses']).get_json()
    assert collection == {'@context': collection['@context'], 'type': 'OrderedCollection',
                          'id': f"{_base(world)}/feeds/{feed.id}", 'first': f"{_base(world)}/feeds/{feed.id}?page=true"}
    items = _all(world, f'feeds/{feed.id}', world['statuses'])
    assert [item['object']['id'] for item in items] == [newer.ap_id, older.ap_id]


def test_a_private_feed_of_another_and_an_unknown_one_answer_404(world):
    private = _feed('fdsecret', owner=world['other'], public=False)
    for feed_id in (private.id, 999999, 2147483648, 0):
        assert _get(world, _path(world, f'feeds/{feed_id}'), world['statuses']).status_code == 404


# ------------------------------------------------------------------------------------------------------- G5 and G6


def test_the_topic_tree_nests_sub_topics_with_the_communities_the_owner_may_see(world):
    parent = Topic(name='fdParent', machine_name='fdparent')
    db.session.add(parent)
    db.session.commit()
    child = Topic(name='fdChild', machine_name='fdchild', parent_id=parent.id)
    db.session.add(child)
    db.session.commit()
    _community('fdzeta', topic_id=parent.id)
    _community('fdalpha', topic_id=parent.id)
    banned = _community('fdbannedfrom', topic_id=child.id)
    db.session.add(CommunityBan(community_id=banned.id, user_id=world['me'].id))
    db.session.commit()
    document = _get(world, _path(world, 'topics'), world['follows']).get_json()
    assert document['type'] == 'OrderedCollection' and document['id'] == f"{_base(world)}/topics"
    node = next(item for item in document['orderedItems'] if item['preferredUsername'] == 'fdparent')
    assert node['id'] == f"{_base(world)}/topics/{parent.id}" and node['name'] == 'fdParent'
    assert [community['preferredUsername'] for community in node['communities']] == ['fdalpha', 'fdzeta']
    assert node['children'] == [{'type': 'OrderedCollection', 'id': f"{_base(world)}/topics/{child.id}",
                                 'name': 'fdChild', 'preferredUsername': 'fdchild', 'communities': [],
                                 'children': []}]


def test_a_topic_s_posts_are_its_communities_posts_and_an_unknown_one_answers_404(world):
    topic = Topic(name='fdPosts', machine_name='fdposts')
    db.session.add(topic)
    db.session.commit()
    community = _community('fdtopical', topic_id=topic.id)
    post = _post(community, world['other'])
    _post(_community('fdelsewhere'), world['other'])
    items = _all(world, f'topics/{topic.id}', world['statuses'])
    assert [item['object']['id'] for item in items] == [post.ap_id]
    for topic_id in (999999, 2147483648):
        assert _get(world, _path(world, f'topics/{topic_id}'), world['statuses']).status_code == 404


# ------------------------------------------------------------------------------------------------------------ G12


@pytest.mark.parametrize('suffix, scope', [('feeds/own', 'follows'), ('feeds/all', 'follows'), ('topics', 'follows'),
                                           ('feeds/{feed}', 'statuses'), ('topics/{topic}', 'statuses')])
def test_each_read_refuses_no_token_another_s_token_and_a_token_without_its_scope(world, suffix, scope):
    feed = _feed('fdguarded', owner=world['me'])
    topic = Topic(name='fdGuarded', machine_name='fdguarded')
    db.session.add(topic)
    db.session.commit()
    path = _path(world, suffix.format(feed=feed.id, topic=topic.id))
    assert _get(world, path).status_code == 401
    assert _get(world, path, 'not-a-token').status_code == 401
    assert _get(world, path, world['theirs']).status_code == 403
    wrong = world['statuses'] if scope == 'follows' else world['follows']
    refused = _get(world, path, wrong)
    needed = 'read:follows' if scope == 'follows' else 'read:statuses'
    assert refused.status_code == 403 and needed in refused.headers['WWW-Authenticate']
    right = _get(world, path, world[scope])
    assert right.status_code == 200
    assert right.headers['Cache-Control'] == 'private, no-store'
    assert {'Accept', 'Authorization'} <= {part.strip() for part in right.headers['Vary'].split(',')}


@pytest.mark.parametrize('suffix', ['feeds/own', 'feeds/all', 'topics', 'feeds/1', 'topics/1'])
def test_a_browser_is_sent_to_the_person_s_page(world, suffix):
    response = _get(world, _path(world, suffix), world['follows'], accept='text/html')
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


# ------------------------------------------------------------------------------------------------- G7-G11, the writes

CONTEXT = 'https://www.w3.org/ns/activitystreams'


@pytest.fixture
def writer(world, monkeypatch):
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    registered, _secret = tokens.register_app('MyWriter', ['https://app.example/cb'], 'read write follow', None)
    world['token'], _refresh = tokens.issue_token(registered, world['me'], 'read write follow')
    world['bookmarks'], _refresh = tokens.issue_token(registered, world['me'], 'write:bookmarks')
    world['statuses_only'], _refresh = tokens.issue_token(registered, world['me'], 'write:statuses')
    return world


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {token or world['token']}"}, content_type=AS)


def _done(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _member(world, feed) -> bool:
    return FeedMember.query.filter_by(user_id=world['me'].id, feed_id=feed.id).first() is not None


def _items(feed) -> list[int]:
    return sorted(item.community_id for item in FeedItem.query.filter_by(feed_id=feed.id))


def test_a_follow_of_a_feed_subscribes_once_and_its_undo_leaves(writer):
    feed = _feed('fdfollow', owner=writer['other'])
    follow = _done(_send(writer, {'type': 'Follow', 'object': feed.public_url()}))
    assert follow['object'] == feed.public_url() and _member(writer, feed)
    _done(_send(writer, {'type': 'Follow', 'object': feed.public_url()}))
    assert FeedMember.query.filter_by(user_id=writer['me'].id, feed_id=feed.id).count() == 1
    undo = _done(_send(writer, {'type': 'Undo', 'object': {'type': 'Follow', 'actor': writer['me'].public_url(),
                                                            'object': feed.public_url()}}))
    assert undo['object']['object'] == feed.public_url() and not _member(writer, feed)


def test_the_maker_cannot_leave_their_own_feed(writer):
    feed = _feed('fdmade', owner=writer['me'])
    _refused(_send(writer, {'type': 'Undo', 'object': {'type': 'Follow', 'actor': writer['me'].public_url(),
                                                        'object': feed.public_url()}}), 422,
             'You cannot leave your own feed')
    assert _member(writer, feed)


def test_a_follow_of_a_feed_the_owner_may_not_read_is_an_unknown_object(writer):
    private = _feed('fdclosed', owner=writer['other'], public=False)
    _refused(_send(writer, {'type': 'Follow', 'object': private.public_url()}), 422, 'unknown object')
    assert not _member(writer, private)


def test_a_create_of_a_feed_makes_it_with_the_fields_given(writer):
    one, two = _community('fdone1'), _community('fdtwo2')
    answer = _done(_send(writer, {'type': 'Create', 'object': {
        'type': 'Feed', 'name': 'Cooking feeds', 'preferredUsername': 'fdcooking', 'summary': '<p>ignored</p>',
        'source': {'content': 'All about **food**', 'mediaType': 'text/markdown'}, 'public': True,
        'sensitive': True, 'nsfl': False, 'communities': [one.public_url(), {'id': two.public_url()}]}}))
    feed = Feed.query.filter_by(name='fdcooking').one()
    assert (feed.title, feed.public, feed.nsfw, feed.nsfl, feed.user_id) == ('Cooking feeds', True, True, False,
                                                                            writer['me'].id)
    assert 'food' in feed.description and '<strong>food</strong>' in feed.description_html
    assert _items(feed) == sorted([one.id, two.id]) and _member(writer, feed)
    assert answer['object'] == {'type': 'Feed', 'id': feed.public_url(), 'name': 'Cooking feeds',
                                'preferredUsername': 'fdcooking', 'url': feed.local_url(),
                                'posts': f"{_base(writer)}/feeds/{feed.id}"}


def test_a_bare_feed_is_wrapped_and_takes_the_website_s_defaults(writer):
    community = _community('fdbare1')
    _done(_send(writer, {'type': 'Feed', 'name': 'fdbaretitle', 'communities': [community.public_url()]}))
    feed = Feed.query.filter_by(title='fdbaretitle').one()
    assert feed.name == 'fdbaretitle' and feed.public is True and not feed.nsfw and not feed.nsfl
    assert feed.icon_id is None and feed.parent_feed_id is None and not feed.is_instance_feed


@pytest.mark.parametrize('fields, status, error', [
    ({}, 400, 'A feed needs a title'),
    ({'name': '   '}, 400, 'A feed needs a title'),
    ({'name': 7}, 400, 'name must be text'),
    ({'name': 'fdx', 'public': 'yes'}, 400, 'public must be true or false'),
    ({'name': 'fdx', 'communities': []}, 400, 'A feed needs a community'),
    ({'name': 'fdx', 'communities': 'one'}, 400, 'communities must be a list'),
    ({'name': 'fdx', 'communities': ['https://nowhere.example/c/none']}, 422, 'unknown object'),
    ({'name': 'fdx', 'communities': [7]}, 422, 'unknown object'),
])
def test_a_create_of_a_feed_refuses_what_is_missing_or_wrong(writer, fields, status, error):
    _refused(_send(writer, {'type': 'Create', 'object': {'type': 'Feed', **fields}}), status, error)
    assert Feed.query.filter_by(title='fdx').first() is None


def test_a_create_of_a_feed_refuses_a_hidden_community_and_a_taken_address(writer):
    hidden = _community('fdhid', banned=True)
    _refused(_send(writer, {'type': 'Feed', 'name': 'fdh', 'communities': [hidden.public_url()]}), 422,
             'unknown object')
    community = _community('fdtaken1')
    _feed('fdtaken', owner=writer['other'])
    _refused(_send(writer, {'type': 'Feed', 'name': 'Taken', 'preferredUsername': 'fdtaken',
                            'communities': [community.public_url()]}), 400, 'A feed with that url already exists')
    assert Feed.query.filter_by(title='Taken').first() is None


def test_an_update_changes_only_what_it_names(writer):
    one, two = _community('fdup1'), _community('fdup2')
    feed = _feed('fdedit', owner=writer['me'], title='Before', description='old words', nsfw=True)
    make_feed_item(feed, one)
    answer = _done(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': feed.public_url(),
                                                                'summary': 'new words'}}))
    db.session.refresh(feed)
    assert (feed.title, feed.description, feed.nsfw, _items(feed)) == ('Before', 'new words', True, [one.id])
    assert answer['object']['name'] == 'Before'
    _done(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': feed.public_url(), 'name': 'After',
                                                      'sensitive': False, 'communities': [two.public_url()]}}))
    db.session.refresh(feed)
    assert (feed.title, feed.description, feed.nsfw, _items(feed)) == ('After', 'new words', False, [two.id])


def test_an_update_keeps_an_empty_description_and_the_feed_s_pictures(writer):
    community = _community('fdpic1')
    icon = File(file_path='/static/media/feeds/fdpic.png', source_url='https://pics.example/fdpic.png')
    db.session.add(icon)
    db.session.commit()
    feed = _feed('fdpic', owner=writer['me'], icon_id=icon.id)
    make_feed_item(feed, community)
    _done(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': feed.public_url(), 'name': 'Renamed'}}))
    db.session.refresh(feed)
    assert feed.title == 'Renamed' and feed.icon_id == icon.id and (feed.description or '') == ''


@pytest.mark.parametrize('fields, error', [({'name': ' '}, 'A feed needs a title'),
                                           ({'communities': []}, 'A feed needs a community'),
                                           ({'nsfl': 1}, 'nsfl must be true or false')])
def test_an_update_refuses_a_blank_title_no_community_and_a_wrong_value(writer, fields, error):
    feed = _feed('fdbadedit', owner=writer['me'], title='Kept')
    _refused(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': feed.public_url(), **fields}}), 400,
             error)
    db.session.refresh(feed)
    assert feed.title == 'Kept'


def test_an_update_of_another_s_feed_or_an_unknown_one_is_refused(writer):
    theirs = _feed('fdtheirsedit', owner=writer['other'], title='Theirs')
    _refused(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': theirs.public_url(), 'name': 'Mine'}}),
             403, 'This action is not allowed')
    _refused(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': 'https://test.piefed.local/f/none'}}),
             422, 'unknown object')
    db.session.refresh(theirs)
    assert theirs.title == 'Theirs'


def test_the_shared_code_s_refusal_of_an_edit_answers_400_with_nothing_kept(writer):
    feed = _feed('fdsubs', owner=writer['me'], title='Subscribed')
    feed.subscriptions_count = 2
    db.session.commit()
    _refused(_send(writer, {'type': 'Update', 'object': {'type': 'Feed', 'id': feed.public_url(),
                                                         'preferredUsername': 'fdrenamed', 'name': 'Changed'}}),
             400, 'feed_has_subscribers')
    db.session.refresh(feed)
    assert (feed.name, feed.title) == ('fdsubs', 'Subscribed')


def test_a_delete_of_the_owner_s_feed_deletes_it_and_another_s_is_refused(writer):
    mine = _feed('fddelete', owner=writer['me'])
    theirs = _feed('fdkeep', owner=writer['other'])
    url = mine.public_url()
    answer = _done(_send(writer, {'type': 'Delete', 'object': url}))
    assert answer['object'] == url and Feed.query.filter_by(name='fddelete').first() is None
    _refused(_send(writer, {'type': 'Delete', 'object': theirs.public_url()}), 403, 'This action is not allowed')
    assert Feed.query.filter_by(name='fdkeep').first() is not None


def test_add_and_remove_fill_the_owner_s_feed_once(writer):
    community = _community('fdfill1')
    feed = _feed('fdfill', owner=writer['me'])
    add = {'type': 'Add', 'object': community.public_url(), 'target': feed.public_url()}
    answer = _done(_send(writer, add))
    assert (answer['object'], answer['target']) == (community.public_url(), feed.public_url())
    _done(_send(writer, add))
    assert _items(feed) == [community.id]
    remove = {**add, 'type': 'Remove'}
    _done(_send(writer, remove))
    _done(_send(writer, remove))
    assert _items(feed) == []


def test_filling_refuses_another_s_feed_and_a_community_the_owner_may_not_see(writer):
    community = _community('fdfill2')
    hidden = _community('fdfillhidden', banned=True)
    theirs = _feed('fdfilltheirs', owner=writer['other'])
    mine = _feed('fdfillmine', owner=writer['me'])
    _refused(_send(writer, {'type': 'Add', 'object': community.public_url(), 'target': theirs.public_url()}), 403,
             'This action is not allowed')
    for named in (hidden.public_url(), 'https://nowhere.example/c/none', 5):
        _refused(_send(writer, {'type': 'Add', 'object': named, 'target': mine.public_url()}), 422, 'unknown object')
    assert _items(theirs) == _items(mine) == []


def test_an_add_whose_target_is_neither_a_feed_nor_the_saves_is_still_refused(writer):
    community = _community('fdfill3')
    _refused(_send(writer, {'type': 'Add', 'object': community.public_url(),
                            'target': 'https://test.piefed.local/f/nofeed'}), 422, 'unsupported target')


def test_filling_a_feed_takes_write_statuses_and_saving_still_takes_write_bookmarks(writer):
    community = _community('fdscope1')
    feed = _feed('fdscope', owner=writer['me'])
    add = {'type': 'Add', 'object': community.public_url(), 'target': feed.public_url()}
    refused = _send(writer, add, writer['bookmarks'])
    assert refused.status_code == 403 and 'write:statuses' in refused.headers['WWW-Authenticate']
    _done(_send(writer, add, writer['statuses_only']))
    assert _items(feed) == [community.id]


def test_the_website_s_page_of_a_person_s_feeds_keeps_its_address(writer):
    """The owner's list lives at `feeds/own`: `/u/<name>/feeds` is still the website's page of a person's feeds."""
    page = writer['client'].get(f"/u/{writer['other'].user_name}/feeds", headers={'Accept': 'text/html'})
    assert page.status_code == 200 and 'text/html' in page.content_type


@pytest.mark.parametrize('fields, error', [
    ({'name': 'x' * 257}, 'name is longer than 256 characters'),
    ({'name': 'fdlong', 'preferredUsername': 'a' * 51}, 'preferredUsername is longer than 50 characters'),
])
def test_a_title_or_address_longer_than_the_website_keeps_is_refused(writer, fields, error):
    community = _community('fdlong1')
    _refused(_send(writer, {'type': 'Feed', 'communities': [community.public_url()], **fields}), 400, error)
    assert Feed.query.filter_by(user_id=writer['me'].id).count() == 0


def test_the_longest_title_and_address_are_kept(writer):
    community = _community('fdlong2')
    _done(_send(writer, {'type': 'Feed', 'name': 't' * 256, 'preferredUsername': 'a' * 50,
                         'communities': [community.public_url()]}))
    assert Feed.query.filter_by(title='t' * 256).one().name == 'a' * 50


def test_an_error_that_is_no_refusal_is_a_bare_500_with_nothing_kept(writer, monkeypatch):
    """Only the shared code's own refusals (plain Exceptions) are told; anything else names nothing (a database error
    would carry its SQL)."""
    community = _community('fdboom1')

    def broken(*args, **kwargs):
        raise ValueError('SELECT secret FROM feed')
    monkeypatch.setattr(shared_feed, 'make_feed', broken)
    answer = _send(writer, {'type': 'Feed', 'name': 'fdboom', 'communities': [community.public_url()]})
    assert (answer.status_code, answer.get_json()) == (500, {'error': 'Something went wrong'})
    assert Feed.query.filter_by(title='fdboom').first() is None


def test_an_nsfw_feed_reads_sensitive_and_not_nsfl(world):
    _feed('fdnsfw', owner=world['me'], nsfw=True)
    item = next(item for item in _all(world, 'feeds/own', world['follows']) if item['preferredUsername'] == 'fdnsfw')
    assert (item['sensitive'], item['nsfl']) == (True, False)
