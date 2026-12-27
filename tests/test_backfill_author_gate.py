"""What `retrieve_mods_and_backfill` (app/community/backfill.py) accepts from a remote community's collections. A
backfilled post or reply passes the same author checks as one that is delivered, and its author's own server must answer
for it. One that is refused is skipped, and the rest is still read.

The real task runs. Only the network (`remote_object_to_json`) and actor lookup (`find_actor_or_create`) are replaced.
"""
import pytest

from app import db
from app.community.backfill import retrieve_mods_and_backfill
from app.models import BannedInstances, Post, PostReply
from tests.factories import make_community, make_instance, make_post, make_site, make_user

OUTBOX = 'https://remote.example/c/microblogs/outbox'
REPLIES = 'https://remote.example/posts/1/replies'


def a_remote_user(instance, name):
    """A remote user with `ap_domain` set. make_user leaves it empty, which `instance_banned` refuses outright."""
    user = make_user(instance, name)
    user.ap_domain = instance.domain
    db.session.commit()
    return user


@pytest.fixture
def env(app, db_session):
    """A remote community with only an outbox, its instance, and alice, a remote user who may post."""
    make_site()
    instance = make_instance('remote.example')
    alice = a_remote_user(instance, 'alice')  # user 1, whom make_community names as owner
    community = make_community('microblogs', host='remote.example')
    community.ap_id = 'microblogs@remote.example'  # a local community is never backfilled
    community.ap_moderators_url = None
    community.ap_outbox_url = OUTBOX
    community.ap_featured_url = None
    community.nsfw = community.nsfl = False
    db.session.commit()
    return community, instance, alice


def an_announce(number, author, replies=None):
    """An outbox entry announcing a post by `author`, optionally with a `replies` collection."""
    note = {'id': f'https://remote.example/posts/{number}', 'type': 'Note',
            'attributedTo': author.ap_profile_id, 'content': f'<p>post {number}</p>',
            'to': ['https://www.w3.org/ns/activitystreams#Public'],
            'published': '2026-08-20T12:00:00Z'}
    if replies:
        note['replies'] = replies
    return {'id': f'https://remote.example/activities/announce/{number}', 'type': 'Announce',
            'object': {'id': f'https://remote.example/activities/create/{number}', 'type': 'Create',
                       'actor': author.ap_profile_id, 'object': note}}


def run_backfill(community, answers, authors, monkeypatch):
    """Run the backfill with `answers` as the network (URL to document) and `authors` as the known actors."""
    monkeypatch.setattr('app.community.backfill.remote_object_to_json', lambda uri, *a, **k: answers.get(uri))
    monkeypatch.setattr('app.community.backfill.find_actor_or_create',
                        lambda uri, *a, **k: authors.get(uri))
    retrieve_mods_and_backfill(community.id, 'remote.example', 'microblogs', None)


def test_a_post_whose_author_may_not_post_is_skipped_and_the_next_one_kept(env, monkeypatch, caplog):
    community, instance, allowed = env
    gagged = a_remote_user(instance, 'mallory')
    gagged.ban_posts = True
    db.session.commit()
    outbox = {'type': 'OrderedCollection', 'totalItems': 2,
              'orderedItems': [an_announce(1, gagged), an_announce(2, allowed)]}

    run_backfill(community, {OUTBOX: outbox},
                 {allowed.ap_profile_id: allowed, gagged.ap_profile_id: gagged}, monkeypatch)

    assert [p.ap_id for p in Post.query.all()] == ['https://remote.example/posts/2']
    assert 'https://remote.example/posts/1' in caplog.text


def test_a_post_from_a_banned_instance_is_skipped(env, monkeypatch):
    community, instance, alice = env
    author = a_remote_user(make_instance('banned.example'), 'eve')
    db.session.add(BannedInstances(domain='banned.example'))
    db.session.commit()
    outbox = {'type': 'OrderedCollection', 'totalItems': 1, 'orderedItems': [an_announce(1, author)]}

    run_backfill(community, {OUTBOX: outbox}, {author.ap_profile_id: author}, monkeypatch)

    assert Post.query.count() == 0


def test_a_reply_from_a_banned_instance_is_skipped(env, monkeypatch, caplog):
    """The author's instance is banned, because `new_reply` already refuses someone with only `ban_comments`."""
    community, instance, author = env
    gagged = a_remote_user(make_instance('banned.example'), 'mallory')
    db.session.add(BannedInstances(domain='banned.example'))
    db.session.commit()
    # Each comment is on its author's own server, so only the instance ban can refuse mallory's.
    comments = [{'id': f'https://{who.ap_domain}/comments/{name}', 'type': 'Note',
                 'attributedTo': who.ap_profile_id, 'content': f'<p>from {name}</p>',
                 'inReplyTo': 'https://remote.example/posts/1',
                 'to': ['https://www.w3.org/ns/activitystreams#Public']}
                for name, who in (('mallory', gagged), ('alice', author))]
    replies = {'type': 'OrderedCollection', 'orderedItems': comments}
    outbox = {'type': 'OrderedCollection', 'totalItems': 1,
              'orderedItems': [an_announce(1, author, replies=REPLIES)]}

    run_backfill(community, {OUTBOX: outbox, REPLIES: replies, comments[0]['id']: comments[0]},
                 {author.ap_profile_id: author, gagged.ap_profile_id: gagged}, monkeypatch)

    assert [r.ap_id for r in PostReply.query.all()] == ['https://remote.example/comments/alice']
    assert 'https://banned.example/comments/mallory' in caplog.text


def a_comment(comment_id, author, content='<p>a comment</p>'):
    return {'id': comment_id, 'type': 'Note', 'attributedTo': author.ap_profile_id, 'content': content,
            'inReplyTo': 'https://remote.example/posts/1', 'to': ['https://www.w3.org/ns/activitystreams#Public']}


def test_a_comment_claiming_one_of_our_members_is_not_stored(env, monkeypatch):
    """A comment's author is taken only from the server of the comment's id. The community's server cannot speak for our
    member, and a comment under our own address would already be stored here.
    """
    community, instance, alice = env
    member = make_user(None, 'ourmember', local=True)
    member.ap_profile_id = 'https://test.piefed.local/u/ourmember'
    db.session.commit()
    # Let the member reply there, so that no other check hides the one under test.
    monkeypatch.setattr('app.community.backfill.can_create_post_reply', lambda *a, **k: True)
    ours = a_comment('https://test.piefed.local/comment/1', member)
    claimed = a_comment('https://remote.example/comments/forged', member)
    replies = {'type': 'OrderedCollection', 'orderedItems': [claimed, ours]}
    outbox = {'type': 'OrderedCollection', 'totalItems': 1, 'orderedItems': [an_announce(1, alice, replies=REPLIES)]}

    run_backfill(community, {OUTBOX: outbox, REPLIES: replies, ours['id']: ours},
                 {member.ap_profile_id: member, alice.ap_profile_id: alice}, monkeypatch)

    assert Post.query.count() == 1
    assert PostReply.query.count() == 0


def test_a_post_naming_an_author_on_another_server_is_not_stored(env, monkeypatch):
    community, instance, alice = env
    elsewhere = a_remote_user(make_instance('other.example'), 'bob')
    outbox = {'type': 'OrderedCollection', 'totalItems': 1, 'orderedItems': [an_announce(1, elsewhere)]}

    run_backfill(community, {OUTBOX: outbox}, {elsewhere.ap_profile_id: elsewhere}, monkeypatch)

    assert Post.query.count() == 0


def test_a_post_from_another_server_is_stored_as_that_server_serves_it(env, monkeypatch):
    """A community lists posts made on other servers. Each is read again from its own id, and that copy is stored, not
    the one listed.
    """
    community, instance, alice = env
    bob = a_remote_user(make_instance('other.example'), 'bob')
    listed = an_announce(1, bob)
    note = listed['object']['object']
    note['id'] = 'https://other.example/posts/1'
    note['content'] = '<p>words bob never wrote</p>'
    served = dict(note, content='<p>what bob wrote</p>')
    outbox = {'type': 'OrderedCollection', 'totalItems': 1, 'orderedItems': [listed]}

    run_backfill(community, {OUTBOX: outbox, served['id']: served}, {bob.ap_profile_id: bob}, monkeypatch)

    post, = Post.query.all()
    assert post.ap_id == 'https://other.example/posts/1'
    assert 'what bob wrote' in post.body_html and 'never wrote' not in post.body_html


@pytest.mark.parametrize('answer', [None, {'id': 'https://other.example/posts/2', 'type': 'Note'}],
                         ids=['no_answer', 'another_id'])
def test_a_post_its_own_server_does_not_answer_for_is_not_stored(env, monkeypatch, answer):
    community, instance, alice = env
    bob = a_remote_user(make_instance('other.example'), 'bob')
    listed = an_announce(1, bob)
    listed['object']['object']['id'] = 'https://other.example/posts/1'
    outbox = {'type': 'OrderedCollection', 'totalItems': 1, 'orderedItems': [listed]}

    run_backfill(community, {OUTBOX: outbox, 'https://other.example/posts/1': answer}, {bob.ap_profile_id: bob},
                 monkeypatch)

    assert Post.query.count() == 0


FEATURED = 'https://remote.example/c/microblogs/featured'


def test_the_featured_collection_pins_only_the_communitys_own_posts(env, monkeypatch):
    community, instance, alice = env
    community.ap_outbox_url = None
    community.ap_featured_url = FEATURED
    db.session.commit()
    own = make_post(community, alice, 'https://remote.example/posts/7')
    other_community = make_community('elsewhere')
    someone_elses = make_post(other_community, alice, 'https://test.piefed.local/post/8')
    featured = {'type': 'OrderedCollection', 'orderedItems': [{'id': own.ap_id}, {'id': someone_elses.ap_id}]}

    run_backfill(community, {FEATURED: featured}, {}, monkeypatch)

    db.session.expire_all()
    assert db.session.get(Post, own.id).sticky is True
    assert db.session.get(Post, someone_elses.id).sticky is False
