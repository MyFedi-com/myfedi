"""The C2S timeline and Tube reads, stage 16 (spec docs/superpowers/specs/2026-12-21-c2s-timelines-read-design.md §5):
the owner reads the website's Following, Local and Federated, the posts of their front-page communities, and Tube's
four lists, each as its own collection."""
from datetime import timedelta
from itertools import count

import pytest

from app import db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.activitypub.person import TIMELINE_TERMS, TUBE_TERMS
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_TYPE_LINK, POST_TYPE_VIDEO
from app.feed_levels import FRONT_PAGE, QUIET, SAVED
from app.models import CommunityMember, File, PostBoost, Site, UserMute, utcnow
from app.oauth_server import tokens
from app.reads import timeline, tube
from tests.factories import (make_community, make_community_member, make_follow, make_instance, make_post,
                             make_post_reply, make_user, make_user_block)

_SERIAL = count(1)
AS = 'application/activity+json'
TIMELINES = [f'timelines/{name}' for name in TIMELINE_TERMS.values()]
TUBES = [f'tube/{name}' for name in TUBE_TERMS.values()]


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'tlme', local=True, with_keys=True)
    other = make_user(None, 'tlother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    remote = make_instance('tlremote.example', software='mastodon')
    friend = make_user(remote, 'tlfriend')
    stranger = make_user(remote, 'tlstranger')
    make_follow(me, friend)
    microblogs = make_community('tlmicroblogs', kind=COMMUNITY_KIND_MICROBLOGS)
    group = make_community('tlgroup')
    db.session.commit()
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    follows, _refresh = tokens.issue_token(registered, me, 'read:follows')
    return {'me': me, 'other': other, 'friend': friend, 'stranger': stranger, 'microblogs': microblogs,
            'group': group, 'app': registered, 'statuses': statuses, 'follows': follows, 'client': app.test_client()}


def _post(community, author, minutes_ago, **columns):
    number = next(_SERIAL)
    post = make_post(community, author, f'https://{author.ap_domain or "test.piefed.local"}/p/tl{number}',
                     title=f'item {number}', microblog=community.kind == COMMUNITY_KIND_MICROBLOGS)
    post.instance_id = author.instance_id
    post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def _video(world, minutes_ago, **columns):
    return _post(world['group'], columns.pop('author', world['friend']), minutes_ago,
                 **{'type': POST_TYPE_VIDEO, 'url': f'https://videos.example/{next(_SERIAL)}.mp4', **columns})


def _boost(person, post, minutes_ago):
    row = PostBoost(user_id=person.id, post_id=post.id, created_at=utcnow() - timedelta(minutes=minutes_ago))
    db.session.add(row)
    db.session.commit()
    return row


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _base(world) -> str:
    return world['me'].public_url()


def _path(world, suffix) -> str:
    return f"/u/{world['me'].user_name}/{suffix}"


def _page(world, suffix, query) -> dict:
    response = _get(world, _path(world, suffix) + query, world['statuses'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _first(world, suffix) -> str:
    return '?page=1' if suffix.startswith('tube/') else '?page=true'


def _all(world, suffix) -> list[dict]:
    seen, query = [], _first(world, suffix)
    while True:
        page = _page(world, suffix, query)
        assert page['partOf'] == f'{_base(world)}/{suffix}' and page['id'] == f'{_base(world)}/{suffix}{query}'
        seen += page['orderedItems']
        if 'next' not in page:
            return seen
        query = page['next'].removeprefix(f'{_base(world)}/{suffix}')


def _objects(items) -> list[str]:
    return [item['object']['id'] for item in items]


# ------------------------------------------------------------------------------------------------------- T1 and T2


def test_the_person_names_every_list_and_defines_the_terms(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    named = {**{term: f'timelines/{name}' for term, name in TIMELINE_TERMS.items()},
             **{term: f'tube/{name}' for term, name in TUBE_TERMS.items()}}
    assert len(named) == 8
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    for term, suffix in named.items():
        assert document[term] == f"{document['id']}/{suffix}" and document[term] not in document['streams']
        assert terms[term] == {'@id': f'c2s:{term}', '@type': '@id'}


@pytest.mark.parametrize('suffix', TIMELINES + TUBES)
def test_each_is_a_collection_naming_its_first_page_and_an_empty_one_ends(world, suffix):
    collection = _page(world, suffix, '')
    address = f'{_base(world)}/{suffix}'
    assert (collection['type'], collection['id']) == ('OrderedCollection', address)
    assert collection['first'] == address + _first(world, suffix) and 'totalItems' not in collection
    page = _page(world, suffix, _first(world, suffix))
    assert page['type'] == 'OrderedCollectionPage' and page['orderedItems'] == [] and 'next' not in page


def test_a_name_that_is_no_list_is_404(world):
    for suffix in ('timelines/quiet', 'tube/best', 'timelines/trending'):
        assert _get(world, _path(world, suffix), world['statuses']).status_code == 404


# ------------------------------------------------------------------------------------------------------- T3 and T4


def test_following_is_the_websites_people_only_and_the_owners_own(world):
    make_community_member(world['me'], world['group'])
    mine = _post(world['microblogs'], world['me'], 1)
    theirs = _post(world['microblogs'], world['friend'], 2)
    _post(world['microblogs'], world['stranger'], 3)
    _post(world['group'], world['friend'], 4)   # a joined community's post: the communities' list has it
    items = _all(world, 'timelines/following')
    assert _objects(items) == [mine.public_url(), theirs.public_url()]
    assert [item['type'] for item in items] == ['Create', 'Create']
    assert items[1]['object']['comments'] == f"{_base(world)}/posts/{theirs.id}/comments"
    assert [entry.post.id for entry in timeline.following(world['me']).entries] == [mine.id, theirs.id]


def test_local_and_federated(world):
    local = _post(world['microblogs'], world['other'], 1)
    remote = _post(world['microblogs'], world['stranger'], 2)
    _post(world['group'], world['stranger'], 3)
    for suffix, expected in (('local', timeline.local), ('federated', timeline.federated)):
        listed = [entry.post.public_url() for entry in expected(world['me']).entries]
        assert _objects(_all(world, f'timelines/{suffix}')) == listed
    assert _objects(_all(world, 'timelines/federated')) == [local.public_url(), remote.public_url()]
    assert remote.public_url() not in _objects(_all(world, 'timelines/local'))


def test_a_blocked_or_muted_person_is_in_none_of_them(world):
    _post(world['microblogs'], world['friend'], 1)
    _post(world['microblogs'], world['stranger'], 2)
    make_user_block(world['me'], world['stranger'])
    db.session.add(UserMute(muter_id=world['me'].id, muted_id=world['friend'].id))
    db.session.commit()
    for name in ('following', 'local', 'federated'):
        assert _all(world, f'timelines/{name}') == []


def test_a_boost_is_the_boosters_announce_holding_the_post(world):
    boosted = _post(world['group'], world['stranger'], 60)
    row = _boost(world['friend'], boosted, 5)
    item, = _all(world, 'timelines/following')
    assert item['type'] == 'Announce' and item['actor']['id'] == world['friend'].public_url()   # inline (media M3)
    assert item['id'] == f"{_base(world)}/timelines/following#boost-{row.id}"
    assert item['published'].startswith(row.created_at.isoformat()[:19])
    assert item['object']['id'] == boosted.public_url() and item['object']['type'] == 'Page'
    assert item['object']['comments'] == f"{_base(world)}/posts/{boosted.id}/comments"


def test_folded_replies_are_each_listed_in_their_own_place(world):
    host = _post(world['microblogs'], world['friend'], 60)
    replies = []
    for minutes in (30, 10):
        reply = make_post_reply(host, world['friend'], f'reply {minutes}')
        reply.posted_at = utcnow() - timedelta(minutes=minutes)
        replies.append(reply)
    db.session.commit()
    between = _post(world['microblogs'], world['friend'], 20)
    assert len(timeline.following(world['me']).entries) == 2   # the website folds both under the post
    items = _all(world, 'timelines/following')
    assert _objects(items) == [replies[1].ap_id, between.public_url(), replies[0].ap_id, host.public_url()]


def test_pages_continue_past_the_last_entry_whatever_its_kind(world, monkeypatch):
    host = _post(world['microblogs'], world['friend'], 100)
    for minutes in (50, 40, 30):
        reply = make_post_reply(host, world['friend'], f'reply {minutes}')
        reply.posted_at = utcnow() - timedelta(minutes=minutes)
    db.session.commit()
    boosted = _post(world['group'], world['stranger'], 200)
    _boost(world['friend'], boosted, 45)
    same = [_post(world['microblogs'], world['friend'], 35) for _ in range(2)]
    same[0].posted_at = same[1].posted_at
    db.session.commit()
    whole = _all(world, 'timelines/following')
    assert len(whole) == 7   # the post, its three replies, the boost and the two of one time
    for size in (1, 2, 3):
        monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', size)
        assert _all(world, 'timelines/following') == whole


def test_what_is_no_cursor_is_the_first_page(world):
    post = _post(world['microblogs'], world['friend'], 1)
    for cursor in ('x', '1.9.1', '123', ''):
        for name in ('following', 'federated'):
            page = _page(world, f'timelines/{name}', f'?page=true&max_id={cursor}')
            assert _objects(page['orderedItems']) == [post.public_url()] and page['id'].endswith('?page=true')


# ------------------------------------------------------------------------------------------------------------- T5


def test_the_communities_list_is_the_front_page_ones_posts(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    shown = []
    for name, level in (('tlfront', FRONT_PAGE), ('tlquiet', QUIET), ('tlsaved', SAVED), ('tlbanned', FRONT_PAGE),
                        ('tlnotjoined', None)):
        community = make_community(name)
        db.session.commit()
        if level is not None:
            make_community_member(world['me'], community)
            member = CommunityMember.query.filter_by(user_id=world['me'].id, community_id=community.id).one()
            member.feed_level, member.is_banned = level, name == 'tlbanned'
            db.session.commit()
        if name == 'tlfront':
            shown = [_post(community, author, minutes) for minutes, author in
                     ((1, world['me']), (2, world['stranger']), (3, world['stranger']))]
            _post(community, world['friend'], 4)
        else:
            _post(community, world['stranger'], 5)
    db.session.add(UserMute(muter_id=world['me'].id, muted_id=world['friend'].id))
    db.session.commit()
    assert _objects(_all(world, 'timelines/communities')) == [post.public_url() for post in shown]


# ------------------------------------------------------------------------------------------------------- T6 and T7


def test_each_tube_list_is_the_websites_kiosk(world):
    make_community_member(world['me'], world['group'])
    elsewhere = make_community('tlelsewhere')
    old_favourite = _video(world, 50, ranking=90)
    newest = _video(world, 1, ranking=1, author=world['other'])
    _post(elsewhere, world['stranger'], 20, type=POST_TYPE_LINK, url='https://cast.example/ep.mp3', ranking=5)
    _post(world['group'], world['friend'], 2)   # no video
    _video(world, 3, extensions={'media': {'status': 'processing'}})
    listed = {name: _objects(_all(world, f'tube/{name}')) for name in tube.KIOSKS}
    for name in tube.KIOSKS:
        assert listed[name] == [post.public_url() for post in tube.kiosk(world['me'], name).items], name
    assert len(listed['recent']) == 3 and listed['recent'][0] == newest.public_url()
    assert listed['trending'][0] == old_favourite.public_url()
    assert listed['subscriptions'] == [newest.public_url(), old_favourite.public_url()]
    assert set(TUBE_TERMS.values()) == set(tube.KIOSKS)


def test_tube_pages_are_numbered_and_bounded(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    videos = [_video(world, minutes) for minutes in (1, 2, 3)]
    assert _objects(_all(world, 'tube/recent')) == [post.public_url() for post in videos]
    for number in ('0', '-1', 'x', 'true', '1001', '99999', '²', ''):
        page = _page(world, 'tube/recent', f'?page={number}')
        assert page['id'].endswith('?page=1') and _objects(page['orderedItems']) == [videos[0].public_url()]
    monkeypatch.setattr('app.activitypub.c2s_reading.TUBE_LAST_PAGE', 2)
    assert 'next' in _page(world, 'tube/recent', '?page=1') and 'next' not in _page(world, 'tube/recent', '?page=2')
    monkeypatch.undo()
    assert _page(world, 'tube/recent', '?page=1000')['orderedItems'] == []


@pytest.mark.parametrize('media, duration', [({'status': 'ready', 'duration_s': 245}, 'PT245S'),
                                             ({'status': 'ready', 'duration_s': 0}, None),
                                             ({'status': 'ready', 'duration_s': True}, None),
                                             ({'status': 'ready', 'duration_s': '9'}, None),
                                             ({'status': 'ready'}, None), (None, None)])
def test_a_tube_item_says_its_length_when_known(world, media, duration):
    _video(world, 1, extensions={'media': media} if media else {})
    item, = _all(world, 'tube/recent')
    assert item['type'] == 'Create' and item['object'].get('duration') == duration


@pytest.mark.parametrize('columns, preview', [
    ({'thumbnail_path': 'app/static/media/posts/t.webp', 'file_path': 'app/static/media/posts/f.webp',
      'source_url': 'https://videos.example/p.jpg'}, 'https://test.piefed.local/static/media/posts/t.webp'),
    ({'file_path': 'app/static/media/posts/f.webp'}, 'https://test.piefed.local/static/media/posts/f.webp'),
    ({'thumbnail_path': 'https://files.example/t.webp'}, 'https://files.example/t.webp'),
    ({'source_url': 'https://videos.example/p.jpg'}, None),   # only the other server has it
    (None, None)])
def test_a_tube_item_previews_only_a_picture_stored_here(world, columns, preview):
    post = _video(world, 1)
    if columns is not None:
        picture = File(**columns)
        db.session.add(picture)
        db.session.commit()
        post.image_id = picture.id
        db.session.commit()
    item, = _all(world, 'tube/recent')
    assert item['object'].get('preview') == ({'type': 'Image', 'url': preview} if preview else None)


# ------------------------------------------------------------------------------------------------------------- T8


@pytest.mark.parametrize('suffix', TIMELINES + TUBES)
def test_who_may_read(world, suffix):
    path = _path(world, suffix) + _first(world, suffix)
    for token in (None, 'nonsense'):
        response = _get(world, path, token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read:statuses')
    for token in (theirs, apps):
        assert _get(world, path, token).status_code == 403
    response = _get(world, path, world['follows'])
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']
    response = _get(world, path, world['statuses'])
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['Vary'].startswith('Accept, Authorization')
    browser = _get(world, path, world['statuses'], accept='text/html')
    assert browser.status_code == 302 and browser.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_secure_mode_lets_the_owner_read_and_names_the_addresses(world):
    assert {'activitypub.user_timeline', 'activitypub.user_tube'} <= set(BEARER_READ_ENDPOINTS)
    assert {*TIMELINE_TERMS, *TUBE_TERMS} <= set(MINIMAL_ACTOR_FIELDS)
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    for suffix in ('timelines/following', 'tube/trending'):
        assert _get(world, _path(world, suffix), world['statuses']).status_code == 200
        for token in (theirs, None):
            response = _get(world, _path(world, suffix), token)
            assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['followingTimeline'] == f"{document['id']}/timelines/following" and 'streams' not in document
