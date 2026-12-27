"""What a Lemmy server sends us: Lemmy 0.19.22's own sample activities
(tests/fixtures/ap_documents/lemmy-0.19.22) go through our inbox. Each must be acted on, except one sample
Like, whose author has already voted.

They run in an order where each one's subject exists. Most activities in a community arrive Announced by that
community, which a local member follows; the rest arrive as they are. `as_received` moves the samples' hosts
under .example, makes every url https, and names our side where a document is addressed to it (`OURS`).
"""
import json
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from app import db
from app.activitypub.routes import process_delete_request, process_inbox_request
from app.activitypub.util import find_actor_or_create
from app.models import ActivityPubLog, ChatMessage, Community, CommunityBan, CommunityJoinRequest, \
    CommunityMember, Post, PostReply, PostReplyVote, PostVote, User
from app.utils import utcnow
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user
from tests.test_actor_profiles import seed_actors


DOCUMENTS = Path(__file__).parent / 'fixtures' / 'ap_documents' / 'lemmy-0.19.22'
SERVER = 'https://test.piefed.local'
DS9, ENTERPRISE = 'ds9.lemmy.example', 'enterprise.lemmy.example'
MAIN = f'https://{ENTERPRISE}/c/main'       # the community most samples are in; a local member follows it
DS9_MAIN = f'https://{DS9}/c/main'
ALPHA, BETA = f'https://{DS9}/u/lemmy_alpha', f'https://{ENTERPRISE}/u/lemmy_beta'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'

# document -> the party in it that is on our side, and who that is here
OURS = {
    'activities/following/follow.json': {MAIN: f'{SERVER}/c/main'},
    'activities/following/undo_follow.json': {MAIN: f'{SERVER}/c/main'},
    'activities/following/accept.json': {ALPHA: f'{SERVER}/u/alice'},
    'activities/create_or_update/create_private_message.json': {ALPHA: f'{SERVER}/u/alice'},
    'activities/deletion/delete_private_message.json': {ALPHA: f'{SERVER}/u/alice'},
    'activities/deletion/undo_delete_private_message.json': {ALPHA: f'{SERVER}/u/alice'},
}

# In order: (document, the community that Announces it, or None when it arrives as it is)
DELIVERIES = [
    ('activities/following/follow.json', None),
    ('activities/following/undo_follow.json', None),
    ('activities/following/accept.json', None),
    ('activities/create_or_update/create_page.json', MAIN),
    ('activities/create_or_update/update_page.json', MAIN),
    ('activities/create_or_update/create_note.json', MAIN),
    ('activities/voting/like_note.json', MAIN),
    ('activities/voting/dislike_page.json', MAIN),
    ('activities/voting/undo_dislike_page.json', MAIN),
    ('activities/voting/undo_like_note.json', MAIN),
    ('activities/community/announce_create_page.json', None),
    ('activities/community/report_page.json', None),
    ('activities/community/add_mod.json', MAIN),
    ('activities/community/update_community.json', MAIN),
    ('activities/community/remove_mod.json', MAIN),
    ('activities/community/add_featured_post.json', DS9_MAIN),
    ('activities/community/remove_featured_post.json', DS9_MAIN),
    ('activities/community/lock_page.json', DS9_MAIN),
    ('activities/community/undo_lock_page.json', DS9_MAIN),
    ('activities/deletion/remove_note.json', MAIN),
    ('activities/deletion/undo_remove_note.json', MAIN),
    ('activities/deletion/delete_page.json', MAIN),
    ('activities/deletion/undo_delete_page.json', MAIN),
    ('activities/block/block_user.json', MAIN),
    ('activities/block/undo_block_user.json', MAIN),
    ('activities/create_or_update/create_private_message.json', None),
    ('activities/deletion/delete_private_message.json', None),
    ('activities/deletion/undo_delete_private_message.json', None),
    ('activities/deletion/delete_user.json', None),
]


def as_received(name: str) -> dict:
    """The sample `name`, as this server would receive it."""
    text = (DOCUMENTS / name).read_text()
    text = text.replace('http://', 'https://').replace('https://lemmy-alpha:8541', f'https://{DS9}')
    text = text.replace('.lemmy.ml', '.lemmy.example').replace('https://lemmy.ml/', 'https://lemmy.example/')
    for theirs, ours in OURS.get(name, {}).items():
        text = text.replace(f'"{theirs}"', f'"{ours}"')
    return json.loads(text)


def announced(activity: dict, community: str, n: int) -> dict:
    """`activity` in the Announce `community` relays it with; `n` makes the id unique."""
    return {'@context': 'https://www.w3.org/ns/activitystreams', 'id': f'{community}/activities/announce/{n}',
            'type': 'Announce', 'actor': community, 'to': [PUBLIC], 'cc': [f'{community}/followers'],
            'object': activity}


class LemmyServers:
    """The two Lemmy servers: they answer a fetch with the object as its latest activity carried it, 410 for a
    deleted one and 404 for anything else, and accept what we deliver (202).

    Call `publish` with each activity before delivering it, so that a fetch finds its object.
    """

    def __init__(self):
        self.objects, self.gone, self.delivered = {}, set(), []

    def publish(self, activity: dict):
        """Hold what `activity` creates, updates, deletes or restores, as its server would."""
        inner = activity.get('object')
        if isinstance(inner, dict) and activity.get('type') in ('Create', 'Update') and 'id' in inner:
            self.objects[inner['id']] = inner
        elif activity.get('type') == 'Delete' and isinstance(inner, str):
            self.gone.add(inner)
        elif activity.get('type') == 'Undo' and isinstance(inner, dict) and inner.get('type') == 'Delete':
            self.gone.discard(inner['object'])
        if isinstance(inner, dict) and activity.get('type') == 'Announce':
            self.publish(inner)

    def answer(self, request: httpx.Request) -> httpx.Response:
        """Answer one request; the respx side effect."""
        if request.method == 'POST':
            self.delivered.append((str(request.url), json.loads(request.content)))
            return httpx.Response(202)
        if str(request.url) in self.gone:
            return httpx.Response(410)
        document = self.objects.get(str(request.url))
        if document is None:
            return httpx.Response(404)
        return httpx.Response(200, json={'@context': 'https://www.w3.org/ns/activitystreams', **document},
                              headers={'Content-Type': 'application/activity+json'})


@pytest.fixture
def lemmy():
    """The two Lemmy servers, answering every request to their hosts."""
    servers = LemmyServers()
    with respx.mock(assert_all_called=False) as router:
        for host in (DS9, ENTERPRISE, 'lemmy.example'):  # the last holds a post's image
            router.route(host=host).mock(side_effect=servers.answer)
        yield servers


@pytest.fixture
def world(app, db_session, monkeypatch, lemmy, redis_double):
    """alice, a local member, with the accounts, communities and post that the samples need to exist already."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(redis_double, 'lock', lambda *args, **kwargs: nullcontext())   # tests/README.md: fakeredis locks
    seed_actors()
    ds9, enterprise = make_instance(DS9, 'lemmy'), make_instance(ENTERPRISE, 'lemmy')
    alice = make_user(None, 'alice', local=True, with_keys=True)
    alice.ap_profile_id = alice.ap_public_url = f'{SERVER}/u/alice'
    alpha, beta = make_user(ds9, 'lemmy_alpha'), make_user(enterprise, 'lemmy_beta')
    for user in (alpha, beta):  # known for a while, as a new account meets the anti-spam limits
        user.ap_profile_id = user.ap_public_url = f'https://{user.ap_domain}/u/{user.user_name}'
        user.ap_inbox_url = user.ap_own_inbox_url = f'{user.ap_profile_id}/inbox'
        user.created = utcnow() - timedelta(days=30)
        user.ap_fetched_at = utcnow()  # fetched lately, so no lookup refreshes it
    ours = make_community(name='main')
    ours.public_key, ours.private_key = alice.public_key, alice.private_key
    main = make_community(name='main', host=ENTERPRISE)
    ds9_main = make_community(name='main', host=DS9)
    for community, instance in ((main, enterprise), (ds9_main, ds9)):
        community.instance_id, community.ap_id = instance.id, f'main@{instance.domain}'
        community.ap_inbox_url = f'https://{instance.domain}/inbox'
        community.ap_moderators_url = f'{community.ap_profile_id}/moderators'
        community.ap_featured_url = f'{community.ap_profile_id}/featured'
        community.ap_fetched_at = utcnow()
    db.session.add(CommunityJoinRequest(user_id=alice.id, community_id=main.id))   # Lemmy's Accept answers it
    make_community_member(alice, ds9_main)
    make_community_member(alice, ours, is_moderator=True)
    make_community_member(beta, main, is_moderator=True)
    make_community_member(alpha, ds9_main, is_moderator=True)
    make_post(ds9_main, alpha, f'https://{DS9}/post/2', title='pinned and locked')
    db.session.commit()
    return alice


def outcome(activity_id: str) -> list[tuple[str, str | None]]:
    """The (result, message) of each row the incoming-activity log holds for `activity_id`."""
    rows = db.session.query(ActivityPubLog).filter_by(direction='in', activity_id=activity_id).order_by(
        ActivityPubLog.id)
    return [(row.result, row.exception_message) for row in rows]


def _one(model, **by):
    return db.session.query(model).filter_by(**by).one_or_none()


def _user(url):
    return _one(User, ap_profile_id=url)


def _community(url):
    return _one(Community, ap_profile_id=url)


def _post(n, host=DS9):
    return _one(Post, ap_id=f'https://{host}/post/{n}')


def _comment():
    return _one(PostReply, ap_id=f'https://{DS9}/comment/1')


def _member(user_url, community_url, **flags):
    return _one(CommunityMember, user_id=_user(user_url).id, community_id=_community(community_url).id, **flags)


def _vote(model, voted, user_url):
    column = 'post_id' if model is PostVote else 'post_reply_id'
    vote = _one(model, user_id=_user(user_url).id, **{column: voted.id})
    return vote and vote.effect


def _message():
    return _one(ChatMessage, ap_id=f'https://{ENTERPRISE}/private_message/1')


OURS_MAIN, ALICE = f'{SERVER}/c/main', f'{SERVER}/u/alice'
# document -> its rows in the incoming-activity log, for those that log more than a plain success
REFUSED = {
    # Lemmy's samples have the author Like their own comment, which they upvoted by writing it: nothing to change
    'activities/voting/like_note.json': [('ignored', 'Vote already cast')],
    'activities/deletion/delete_private_message.json': [
        ('success', f'Delete: PM https://{ENTERPRISE}/private_message/1 deleted')],
    'activities/deletion/undo_delete_private_message.json': [
        ('success', f'Delete: PM https://{ENTERPRISE}/private_message/1 restored')],
}
EFFECTS = {
    'activities/following/follow.json': lambda: _member(ALPHA, OURS_MAIN),
    'activities/following/undo_follow.json': lambda: not _member(ALPHA, OURS_MAIN),
    'activities/following/accept.json': lambda: _member(ALICE, MAIN),
    'activities/create_or_update/create_page.json': lambda: _post(1).title == 'test post',
    'activities/create_or_update/update_page.json': lambda: _post(1).title == 'test post 1',
    'activities/create_or_update/create_note.json': lambda: _comment().post_id == _post(1).id,
    'activities/voting/like_note.json': lambda: _vote(PostReplyVote, _comment(), ALPHA) == 1,
    'activities/voting/dislike_page.json': lambda: _vote(PostVote, _post(1), BETA) == -1,
    'activities/voting/undo_dislike_page.json': lambda: _vote(PostVote, _post(1), BETA) is None,
    'activities/voting/undo_like_note.json': lambda: _vote(PostReplyVote, _comment(), ALPHA) is None,
    'activities/community/announce_create_page.json': lambda: _post(7, ENTERPRISE) is not None,
    'activities/community/report_page.json': lambda: _post(7, ENTERPRISE).reports == 1,
    'activities/community/add_mod.json': lambda: _member(ALPHA, MAIN, is_moderator=True),
    # a moderator on another server edited it: taken as the community's own server serves it (verify_announced_inner)
    'activities/community/update_community.json': lambda: _community(MAIN).title == 'The Updated Community',
    'activities/community/remove_mod.json': lambda: not _member(ALPHA, MAIN, is_moderator=True),
    'activities/community/add_featured_post.json': lambda: _post(2).sticky,
    'activities/community/remove_featured_post.json': lambda: not _post(2).sticky,
    'activities/community/lock_page.json': lambda: not _post(2).comments_enabled,
    'activities/community/undo_lock_page.json': lambda: _post(2).comments_enabled,
    'activities/deletion/remove_note.json': lambda: _comment().deleted,
    'activities/deletion/undo_remove_note.json': lambda: not _comment().deleted,
    'activities/deletion/delete_page.json': lambda: _post(1).deleted,
    'activities/deletion/undo_delete_page.json': lambda: not _post(1).deleted,
    # the sample carries removeData, so the banned user's content in the community goes too
    'activities/block/block_user.json': lambda: _one(CommunityBan, user_id=_user(ALPHA).id,
                                                     community_id=_community(MAIN).id) and _post(1).deleted,
    'activities/block/undo_block_user.json': lambda: not _one(CommunityBan, user_id=_user(ALPHA).id,
                                                              community_id=_community(MAIN).id),
    'activities/create_or_update/create_private_message.json': lambda: _message().recipient_id == _user(ALICE).id,
    'activities/deletion/delete_private_message.json': lambda: _message().deleted,
    'activities/deletion/undo_delete_private_message.json': lambda: not _message().deleted,
    'activities/deletion/delete_user.json': lambda: _user(ALPHA).deleted,
}


def test_every_sample_is_one_this_test_delivers():
    samples = {str(path.relative_to(DOCUMENTS)) for path in DOCUMENTS.glob('activities/**/*.json')}
    assert samples == {name for name, _ in DELIVERIES} == set(EFFECTS)


def test_we_act_on_what_lemmy_sends(world, lemmy):
    for n, (name, community) in enumerate(DELIVERIES):
        activity = as_received(name)
        lemmy.publish(activity)
        delivered = announced(activity, community, n) if community else activity
        if name.endswith('delete_user.json'):   # the shared inbox hands an account's Delete of itself here
            process_delete_request(delivered, store_ap_json=False)
        else:
            process_inbox_request(delivered, store_ap_json=False)
        db.session.expire_all()
        assert outcome(delivered['id']) == REFUSED.get(name, [('success', None)]), name
        assert EFFECTS[name](), name


def _served(lemmy, name: str) -> dict:
    """Have the Lemmy servers serve the sample `name`, and return it."""
    document = as_received(name)
    lemmy.objects[document['id']] = document
    return document


def test_we_store_a_lemmy_person_we_fetch(world, lemmy):
    person = _served(lemmy, 'objects/person.json')
    stored = find_actor_or_create(person['id'])
    assert isinstance(stored, User)
    assert (stored.user_name, stored.title, stored.ap_inbox_url, stored.ap_own_inbox_url, stored.instance.domain) == (
        'picard', 'Jean-Luc Picard', person['endpoints']['sharedInbox'], person['inbox'], ENTERPRISE)
    assert stored.public_key == person['publicKey']['publicKeyPem']


def test_we_store_a_lemmy_group_we_fetch(world, lemmy):
    group = _served(lemmy, 'objects/group.json')
    stored = find_actor_or_create(group['id'])
    assert isinstance(stored, Community)
    assert (stored.name, stored.title, stored.ap_followers_url, stored.ap_featured_url, stored.ap_moderators_url) == (
        'tenforward', 'Ten Forward', group['followers'], group['featured'], group['attributedTo'])
    assert stored.public_key == group['publicKey']['publicKeyPem']
