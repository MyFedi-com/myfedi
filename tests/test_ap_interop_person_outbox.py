"""Interop C1 item 7 (spec 2026-10-11): `/u/<name>/outbox` lists the user's own posts and comments, newest first,
as the Create activities the community outbox already wraps them in, 50 to a page.

Only what a logged-out viewer could see is listed: public, not deleted, published, and not in a private or
local-only community. Private messages are ChatMessage rows, a separate table, so they can never appear. The gates
are item 6's: a deleted user is 410, a banned, unknown or remote one 404.
"""
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app import db
from app.activitypub import routes as activitypub_routes
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_STATUS_REVIEWING, VISIBILITY_FOLLOWERS, VISIBILITY_UNLISTED
from app.models import Community, Post, PostReply, User, utcnow
from tests.factories import make_chat_message, make_community, make_instance, make_instance_block, make_post, \
    make_post_reply, make_user
from tests.test_actor_profiles import seed_actors
from tests.test_ap_content_objects import ap_get

SERVER = 'https://test.piefed.local'
OUTBOX = f'{SERVER}/u/alice/outbox'


def _world():
    """Alice's microblog feed carries all she does, so every row these tests write is the outbox's to judge
    (test_microblog_feed.py covers the narrower settings)."""
    seed_actors()
    alice = make_user(None, 'alice', local=True)
    alice.microblog_feed = 'all'
    return alice, make_community(name='books')


def _post(community, author, minutes_ago, **columns):
    post = make_post(community, author, None)
    post.ap_id = f'{SERVER}/post/{post.id}'
    post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
    for name, value in columns.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def _reply(post, author, minutes_ago, **columns):
    reply = make_post_reply(post, author)
    reply.ap_id = f'{SERVER}/comment/{reply.id}'
    reply.posted_at = utcnow() - timedelta(minutes=minutes_ago)
    for name, value in columns.items():
        setattr(reply, name, value)
    db.session.commit()
    return reply


def _hidden_community(flag):
    community = make_community(name=f'hidden_{flag}')
    setattr(community, flag, True)
    db.session.commit()
    return community


def _someone_elses_post(community, deleted=False):
    return _post(community, make_user(None, 'other', local=True), 500, deleted=deleted)


def _object_ids(document):
    return [item['object']['id'] for item in document['orderedItems']]


def test_posts_and_comments_are_listed_newest_first_as_creates(app, db_session):
    author, community = _world()
    old = _post(community, author, 30)
    middle = _reply(old, author, 20)
    new = _post(community, author, 10)

    response = ap_get(app, '/u/alice/outbox')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['id'] == OUTBOX
    assert response.json['totalItems'] == 3
    assert _object_ids(response.json) == [new.ap_id, middle.ap_id, old.ap_id]
    items = response.json['orderedItems']
    assert [item['type'] for item in items] == ['Create', 'Create', 'Create']
    assert [item['object']['type'] for item in items] == ['Page', 'Note', 'Page']
    assert {item['actor'] for item in items} == {f'{SERVER}/u/alice'}
    assert {item['audience'] for item in items} == {community.public_url()}
    assert all(item['id'].startswith(f'{SERVER}/activities/create/') for item in items)


def test_the_outbox_is_paged_with_the_first_page_inline(app, db_session, monkeypatch):
    monkeypatch.setattr(activitypub_routes, 'OUTBOX_PAGE_SIZE', 2)
    author, community = _world()
    oldest = _post(community, author, 30)
    middle = _reply(oldest, author, 20)
    newest = _post(community, author, 10)

    root = ap_get(app, '/u/alice/outbox').json
    first = ap_get(app, '/u/alice/outbox?page=1').json
    second = ap_get(app, '/u/alice/outbox?page=2').json

    assert (root['totalItems'], root['first'], root['last']) == (3, f'{OUTBOX}?page=1', f'{OUTBOX}?page=2')
    assert _object_ids(root) == [newest.ap_id, middle.ap_id]
    assert _object_ids(first) == [newest.ap_id, middle.ap_id]
    assert (first['type'], first['partOf'], first['next']) == ('OrderedCollectionPage', OUTBOX, f'{OUTBOX}?page=2')
    assert _object_ids(second) == [oldest.ap_id]
    assert (second['totalItems'], second['prev']) == (3, f'{OUTBOX}?page=1')
    assert 'next' not in second


# Each builder makes one object of alice's that a logged-out viewer may not see, and returns its ap_id.
EXCLUDED = {
    'followers-only post': lambda author, community: _post(community, author, 5, visibility=VISIBILITY_FOLLOWERS).ap_id,
    'unlisted post': lambda author, community: _post(community, author, 5, visibility=VISIBILITY_UNLISTED).ap_id,
    'deleted post': lambda author, community: _post(community, author, 5, deleted=True).ap_id,
    'post under review': lambda author, community: _post(community, author, 5, status=POST_STATUS_REVIEWING).ap_id,
    'post in a private community': lambda author, community: _post(_hidden_community('private'), author, 5).ap_id,
    'post in a local-only community': lambda author, community: _post(_hidden_community('local_only'), author, 5).ap_id,
    'deleted comment': lambda author, community: _reply(_someone_elses_post(community), author, 5, deleted=True).ap_id,
    'followers-only comment': lambda author, community: _reply(_someone_elses_post(community), author, 5,
                                                              visibility=VISIBILITY_FOLLOWERS).ap_id,
    'comment in a private community': lambda author, community: _reply(
        _someone_elses_post(_hidden_community('private')), author, 5).ap_id,
    'comment in a local-only community': lambda author, community: _reply(
        _someone_elses_post(_hidden_community('local_only')), author, 5).ap_id,
    'comment under a deleted post': lambda author, community: _reply(
        _someone_elses_post(community, deleted=True), author, 5).ap_id,
    # Beyond the brief: a logged-out viewer is answered 404 for these too (show_post, the comment page)
    'post in a banned community': lambda author, community: _post(_hidden_community('banned'), author, 5).ap_id,
    'comment in a banned community': lambda author, community: _reply(
        _someone_elses_post(_hidden_community('banned')), author, 5).ap_id,
    'comment under a followers-only post': lambda author, community: _reply(
        _post(community, make_user(None, 'other', local=True), 500, visibility=VISIBILITY_FOLLOWERS), author, 5).ap_id,
    'comment under a post under review': lambda author, community: _reply(
        _post(community, make_user(None, 'other', local=True), 500, status=POST_STATUS_REVIEWING), author, 5).ap_id,
}


@pytest.mark.parametrize('label', EXCLUDED)
def test_what_a_logged_out_viewer_cannot_see_is_not_listed(app, db_session, label):
    author, community = _world()
    shown = _post(community, author, 60)
    hidden = EXCLUDED[label](author, community)

    response = ap_get(app, '/u/alice/outbox')

    assert response.json['totalItems'] == 1
    assert _object_ids(response.json) == [shown.ap_id]
    assert hidden not in response.get_data(as_text=True)


def test_a_private_message_is_never_listed(app, db_session):
    author, community = _world()
    message_id = make_chat_message(author, make_user(None, 'bob', local=True), f'{SERVER}/private_message/1').ap_id

    response = ap_get(app, '/u/alice/outbox')

    assert response.json['totalItems'] == 0
    assert message_id not in response.get_data(as_text=True)


def test_the_lookup_ignores_case_and_answers_the_canonical_id(app, db_session):
    _world()

    assert ap_get(app, '/u/ALICE/outbox').json['id'] == OUTBOX


def test_the_outbox_uses_the_collection_cache_policy(app, db_session):
    _world()

    response = ap_get(app, '/u/alice/outbox')

    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'public, max-age=60'
    assert 'Accept' in [part.strip() for part in response.headers['Vary'].split(',')]


def test_a_deleted_user_is_gone(app, db_session):
    author, community = _world()
    author.deleted = True
    author.banned = True
    db.session.commit()

    assert ap_get(app, '/u/alice/outbox').status_code == 410


def test_a_banned_user_stays_404(app, db_session):
    author, community = _world()
    author.banned = True
    db.session.commit()

    assert ap_get(app, '/u/alice/outbox').status_code == 404


@pytest.mark.parametrize('path', ['/u/nosuch/outbox', '/u/bob/outbox', '/u/bob@remote.example/outbox'])
def test_an_unknown_or_remote_user_outbox_is_not_served(app, db_session, path):
    _world()
    bob = make_user(make_instance('remote.example'), 'bob')
    _post(make_community(name='elsewhere'), bob, 5)

    assert ap_get(app, path).status_code == 404


@pytest.mark.parametrize('page', ['²', '1234567890123456', '99999999999999999999999'])
def test_a_malformed_page_is_a_400(app, db_session, page):
    """Every local user's outbox now reaches the database, so a page that could make it raise is refused first:
    a non-ASCII digit, or more than 15 digits, which could overflow OFFSET."""
    author, community = _world()
    _post(community, author, 5)

    assert ap_get(app, f'/u/alice/outbox?page={page}').status_code == 400


@pytest.mark.parametrize('page', ['2', '999999999999999'])
def test_a_page_past_the_end_is_empty_and_loads_nothing(app, db_session, monkeypatch, page):
    """No page query is made for it: OFFSET is never past the rows there are."""
    author, community = _world()
    _post(community, author, 5)

    def no_page_query(*args):
        raise AssertionError('a page past the end was queried')

    monkeypatch.setattr(activitypub_routes, 'user_outbox_page', no_page_query)

    document = ap_get(app, f'/u/alice/outbox?page={page}').json

    assert (document['type'], document['id'], document['partOf']) == ('OrderedCollectionPage', f'{OUTBOX}?page={page}',
                                                                      OUTBOX)
    assert (document['totalItems'], document['orderedItems'], document['prev']) == (1, [], f'{OUTBOX}?page=1')
    assert 'next' not in document


def _statements_for(app, path):
    """How many SQL statements one request runs. The session is closed first, so both measurements start from an
    empty identity map and neither is cheaper for objects an earlier request left loaded."""
    db.session.close()
    seen = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(db.engine, 'before_cursor_execute', record)
    try:
        response = ap_get(app, path)
    finally:
        event.remove(db.engine, 'before_cursor_execute', record)
    assert response.status_code == 200
    return len(seen)


def test_a_page_costs_the_same_queries_however_much_the_user_has_written(app, db_session, monkeypatch):
    """The page query is bounded: LIMIT/OFFSET over one union, then one load per kind. Page 1 shows the same two
    objects both times; only the older history behind it grows."""
    monkeypatch.setattr(activitypub_routes, 'OUTBOX_PAGE_SIZE', 2)
    author, community = _world()
    author_id, community_id = author.id, community.id
    base_id = _someone_elses_post(community).id

    def write(count, start):
        author, community = db.session.get(User, author_id), db.session.get(Community, community_id)
        for i in range(count):
            if i % 2:
                _reply(db.session.get(Post, base_id), author, start + i)
            else:
                _post(community, author, start + i)

    write(4, 0)
    _statements_for(app, '/u/alice/outbox?page=1')    # warms the per-process caches (admin ids, settings rows)
    small = _statements_for(app, '/u/alice/outbox?page=1')
    write(20, 100)
    large = _statements_for(app, '/u/alice/outbox?page=1')

    assert small == large


def _blocking(author):
    """alice blocks blocked.example; peer2.example is a known instance she has not blocked."""
    make_instance_block(author, make_instance('blocked.example'))
    make_instance('peer2.example')


def test_an_instance_the_user_blocked_reads_the_outbox(app, db_session):
    """The outbox refused a blocked instance only because the user's posts and comments did, one at a time (D194);
    with that refusal gone (v1.8.10, 449ffac0d) so is this one, and the outbox varies on Accept, and on Authorization
    since its owner reads it widened with a token (C2S, spec 2026-12-18-c2s-api-design §3), never on who asks."""
    author, community = _world()
    shown = _post(community, author, 5)
    _blocking(author)

    response = ap_get(app, '/u/alice/outbox', user_agent='Test (+https://blocked.example)')

    assert response.status_code == 200
    assert _object_ids(response.json) == [shown.ap_id]
    assert [part.strip() for part in response.headers['Vary'].split(',')] == ['Accept', 'Authorization',
                                                                              'Accept-Encoding']


# --- Task 10 review ---

@pytest.mark.parametrize('post_in_hidden', [True, False], ids=['post-hidden', 'comment-row-hidden'])
def test_a_comment_is_judged_by_its_posts_community(app, db_session, post_in_hidden):
    """Task 10 review M2. Every view route judges a comment by post.community; the outbox joined the comment's own
    community_id. Post.move_to keeps the two equal, so this pins the structure, not a live leak."""
    author, community = _world()
    hidden = _hidden_community('private')
    post = _someone_elses_post(hidden if post_in_hidden else community)
    reply = _reply(post, author, 5, community_id=(community if post_in_hidden else hidden).id)

    listed = _object_ids(ap_get(app, '/u/alice/outbox').json)

    assert listed == ([] if post_in_hidden else [reply.ap_id])


def test_a_row_purged_between_the_page_and_its_load_is_left_out(app, db_session, monkeypatch):
    """Task 10 review M3. The page's rows are chosen in one query and loaded in two more; a hard purge in between
    made posts[row.id] a KeyError and the page a 500."""
    author, community = _world()
    post = _post(community, author, 10)
    _reply(post, author, 5)
    rows = activitypub_routes.user_outbox_rows(author)
    vanished = SimpleNamespace(id=PostReply.id, query=SimpleNamespace(filter=lambda *criteria: []))
    monkeypatch.setattr(activitypub_routes, 'PostReply', vanished)

    page = activitypub_routes.user_outbox_page(rows, 0, 50)

    assert [item['object']['id'] for item in page] == [post.ap_id]


def test_a_create_id_is_the_same_on_every_request_and_in_the_community_outbox(app, db_session):
    """Task 10 review M4. A local object has no stored Create id, and each request minted a new random one: the same
    item had a new id on every poll, and another on the root than on ?page=1. It is now derived from the object, in
    the community outbox's shape (create_activity_of serves both)."""
    author, community = _world()
    post = _post(community, author, 10)
    reply = _reply(post, author, 5)

    root = ap_get(app, '/u/alice/outbox').json['orderedItems']
    again = ap_get(app, '/u/alice/outbox?page=1').json['orderedItems']
    group = ap_get(app, '/c/books/outbox').json['orderedItems']

    ids = [item['id'] for item in root]
    assert ids == [item['id'] for item in again]
    assert len(set(ids)) == 2
    assert all(re.fullmatch(rf'{SERVER}/activities/create/[0-9A-Za-z]{{15}}', create_id) for create_id in ids)
    [announce] = group
    assert (announce['object']['object']['id'], announce['object']['id']) == (post.ap_id, root[1]['id'])
    assert root[0]['object']['id'] == reply.ap_id


def test_a_stored_create_id_is_still_used(app, db_session):
    author, community = _world()
    _post(community, author, 10, ap_create_id='https://elsewhere.example/activities/create/1')

    assert [item['id'] for item in ap_get(app, '/u/alice/outbox').json['orderedItems']] == \
        ['https://elsewhere.example/activities/create/1']


# --------------------------------------------------------------------------
# The microblog feed setting (app.microblog_feed, spec 2026-11-21-microblog-feed-setting)
# --------------------------------------------------------------------------


@pytest.mark.parametrize('feed, listed', [('microblog', ('note',)), ('community', ('page', 'note')),
                                          ('all', ('comment', 'page', 'note'))])
def test_the_outbox_lists_what_the_users_feed_carries(app, db_session, feed, listed):
    author, community = _world()
    author.microblog_feed = feed
    microblogs = make_community(name='notes', kind=COMMUNITY_KIND_MICROBLOGS)
    rows = {'note': _post(microblogs, author, 30), 'page': _post(community, author, 20)}
    rows['comment'] = _reply(rows['page'], author, 10)

    document = ap_get(app, '/u/alice/outbox').json

    assert document['totalItems'] == len(listed)
    assert _object_ids(document) == [rows[name].ap_id for name in listed]


def test_a_new_user_lists_their_microblog_posts_only(app, db_session):
    """The column default is the setting's default, and a row it never named keeps it."""
    seed_actors()
    author = make_user(None, 'alice', local=True)
    assert author.microblog_feed == 'microblog'
    _post(make_community(name='books'), author, 20)

    assert ap_get(app, '/u/alice/outbox').json['totalItems'] == 0
