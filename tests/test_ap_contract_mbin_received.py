"""Mbin 1.11.2's snapshots of every activity it sends (tests/fixtures/ap_documents/mbin-1.11.2, from its own
tests) go through our inbox. Each is acted on, or refused for the reason `OUTCOMES` gives.

Each runs in a world of its own where its subject exists, the way it would reach us:
- what a magazine or a user Announces, with everything on the Mbin server;
- what an Mbin user sends a magazine's server, the magazine being our community;
- what is addressed to a person (a message, a Follow, its Accept or Reject), with our side named.

Mbin's snapshot driver blanks ids, urls, dates and keys; `filled()` puts them back by Mbin's URL patterns.
"""
import json
import re
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from app import db
from app.activitypub.routes import process_delete_request, process_inbox_request
from app.models import ActivityPubLog, ChatMessage, CommunityBan, CommunityJoinRequest, CommunityMember, Post, \
    PostBoost, PostReply, PostReplyVote, PostVote, Report, User, UserFollower, UserFollowRequest
from app.utils import utcnow
from tests.factories import a_keypair, make_community, make_community_member, make_instance, make_post, \
    make_post_reply, make_user
from tests.test_actor_profiles import seed_actors

DOCUMENTS = Path(__file__).parent / 'fixtures' / 'ap_documents' / 'mbin-1.11.2'
SERVER = 'https://test.piefed.local'
MBIN = 'kbin.test'
K = f'https://{MBIN}'
MAGAZINE = f'{K}/m/test'
OURS = f'{SERVER}/c/test'
ALICE = f'{SERVER}/u/alice'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
DATE = '2026-12-01T12:00:00+00:00'

SNAPSHOTS = sorted(path.name for path in DOCUMENTS.glob('*.json'))


def snapshot_name(snapshot: str) -> str:
    """'AnnounceTest__testAnnounceCreateEntry__1.json' -> 'AnnounceCreateEntry'."""
    return re.match(r'\w+Test__test(\w+)__\d+\.json$', snapshot).group(1)


# What reaches us how: 'relayed' (a magazine's or a user's Announce of Mbin's own content), 'to us' (sent to the
# magazine's server, the magazine being ours), 'to alice' (addressed to alice, ours), 'answer' (the Accept or
# Reject of alice's Follow), 'account' (an account's Delete of itself, which every server gets).
def route(name: str) -> str:
    if name.startswith(('Announce', 'MagazineBoost', 'UserBoost')) or name in ('UpdateUser', 'UpdateMagazine'):
        return 'relayed'
    if name == 'DeleteUser':
        return 'account'
    if name.startswith(('Accept', 'Reject')):
        return 'answer'
    if name in ('CreateMessage', 'FollowUser', 'UndoFollowUser'):
        return 'to alice'
    return 'to us'


# the content an activity is about, by the kinds in Mbin's test names, longest first
KINDS = ('NestedEntryComment', 'EntryComment', 'NestedPostComment', 'PostComment', 'PinnedPost', 'Entry', 'Post',
         'Message', 'Moderator', 'Magazine', 'User')


def kind_of(name: str) -> str:
    return next(kind for kind in KINDS if kind in name)


def url_of(kind: str, n: int = 1) -> str:
    return {'Entry': f'{MAGAZINE}/t/{n}', 'PinnedPost': f'{MAGAZINE}/t/{n}',
            'EntryComment': f'{MAGAZINE}/t/1/-/comment/{n}', 'NestedEntryComment': f'{MAGAZINE}/t/1/-/comment/{n + 1}',
            'Post': f'{MAGAZINE}/p/{n}', 'PostComment': f'{MAGAZINE}/p/1/-/reply/{n}',
            'NestedPostComment': f'{MAGAZINE}/p/1/-/reply/{n + 1}', 'Message': f'{K}/messages/{n}'}[kind]


def parent_of(kind: str) -> str | None:
    return {'EntryComment': url_of('Entry'), 'NestedEntryComment': url_of('EntryComment'),
            'PostComment': url_of('Post'), 'NestedPostComment': url_of('PostComment')}.get(kind)


class Filler:
    """Puts back what Mbin's snapshot driver scrubbed."""

    def __init__(self, name: str):
        self.name, self.kind, self.n = name, kind_of(name), 0
        self.route = route(name)
        created = 'Create' in name and route(name) != 'relayed' or name.startswith('AnnounceCreate')
        self.subject = None if self.kind in ('Moderator', 'Magazine', 'User') else url_of(self.kind, 9 if created
                                                                                          else 1)

    def activity_id(self) -> str:
        self.n += 1
        return f'{K}/f/object/{self.name.lower()}-{self.n}'

    def fill(self, value, holder_type: str | None = None):
        if isinstance(value, list):
            return [self.fill(item, holder_type) for item in value]
        if not isinstance(value, dict):
            return value
        kind = value.get('type')
        out = {}
        for key, item in value.items():
            if item == 'SCRUBBED_ID':
                item = self.scrubbed(key, kind)
            elif item == 'SCRUBBED_DATE':
                item = DATE
            elif item == 'SCRUBBED_KEY':
                item = {'id': f"{value['id']}#main-key", 'owner': value['id'], 'publicKeyPem': a_keypair()[1]}
            else:
                item = self.fill(item, kind)
            out[key] = item
        return out

    def scrubbed(self, key: str, kind: str):
        if key == 'id':
            if kind == 'Person':
                return f'{K}/u/user'
            if kind == 'Group':
                return MAGAZINE
            return self.subject if kind in ('Page', 'Note', 'ChatMessage', 'Question', 'Tombstone', 'Article') \
                else self.activity_id()
        if key == 'url':
            return self.subject
        if key == 'inReplyTo':
            return parent_of(self.kind)
        assert key == 'object', (key, kind)
        if kind in ('Follow',):
            if self.kind == 'Magazine':
                return OURS if self.route == 'to us' else MAGAZINE
            return ALICE if self.route == 'to alice' else f'{K}/u/user'
        if kind in ('Add', 'Remove') and self.kind == 'Moderator':
            return f'{K}/u/user2' if kind == 'Add' else f'{K}/u/moderator'
        if kind in ('Block',):
            return f'{K}/u/user2'
        if kind == 'Delete' and self.kind == 'User':
            return f'{K}/u/user'
        return self.subject


def filled(snapshot: str) -> dict:
    name = snapshot_name(snapshot)
    text = (DOCUMENTS / snapshot).read_text()
    how = route(name)
    if how == 'to us':   # the magazine is ours; its content keeps its Mbin ids
        for suffix in ('', '/moderators', '/followers'):
            text = text.replace(f'"{MAGAZINE}{suffix}"', f'"{OURS}{suffix}"')
        # Mbin's own featured collection is /pinned; a remote magazine's is the `featured` its Group names
        text = text.replace(f'"{MAGAZINE}/pinned"', f'"{OURS}/featured"')
    document = Filler(name).fill(json.loads(text))
    if how == 'answer' or name == 'CreateMessage':   # the person on our side: the follower, the recipient
        document = json.loads(json.dumps(document).replace(f'"{K}/u/user2"', f'"{ALICE}"'))
    return document


class MbinServer:
    """kbin.test, answering what we fetch from it: what the world seeded, as Mbin serves it; 404 otherwise."""

    def __init__(self):
        self.objects, self.delivered = {}, []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.method == 'POST':
            self.delivered.append((str(request.url), json.loads(request.content)))
            return httpx.Response(202)
        document = self.objects.get(str(request.url))
        if document is None:
            return httpx.Response(404)
        return httpx.Response(200, json={'@context': 'https://www.w3.org/ns/activitystreams', **document},
                              headers={'Content-Type': 'application/activity+json'})


@pytest.fixture
def mbin():
    server = MbinServer()
    with respx.mock(assert_all_called=False) as router:
        for host in (MBIN, 'joinmbin.org'):   # the second, a link an entry shares
            router.route(host=host).mock(side_effect=server.answer)
        yield server


def _mbin_user(instance, name):
    user = make_user(instance, name, with_keys=True)
    user.ap_public_url = f'{K}/u/{name}'
    user.ap_profile_id = user.ap_public_url.lower()   # as find_actor_or_create stores it
    user.ap_inbox_url = user.ap_own_inbox_url = f'{K}/u/{name}/inbox'
    user.created, user.ap_fetched_at = utcnow() - timedelta(days=30), utcnow()
    return user


@pytest.fixture
def world(app, db_session, monkeypatch, mbin, redis_double):
    """kbin.test with its users and magazine, which alice follows; our community `test`, of which alice is a
    moderator, and Mbin's `owner` too (an Mbin moderator's actions there reach us); and the content Mbin's tests act
    on, in the magazine or in our community."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(redis_double, 'lock', lambda *args, **kwargs: nullcontext())   # tests/README.md
    seed_actors()
    instance = make_instance(MBIN, 'mbin')
    alice = make_user(None, 'alice', local=True, with_keys=True)
    alice.ap_profile_id = alice.ap_public_url = ALICE
    users = {name: _mbin_user(instance, name) for name in ('user', 'user2', 'owner', 'reportingUser', 'moderator')}
    magazine = make_community(name='test', host=MBIN)
    magazine.instance_id, magazine.ap_id, magazine.ap_inbox_url = instance.id, f'test@{MBIN}', f'{K}/inbox'
    magazine.ap_moderators_url, magazine.ap_featured_url = f'{MAGAZINE}/moderators', f'{MAGAZINE}/pinned'
    magazine.ap_profile_id = magazine.ap_public_url = MAGAZINE   # an Mbin magazine is /m/
    magazine.ap_followers_url = f'{MAGAZINE}/followers'
    magazine.ap_fetched_at = utcnow()
    ours = make_community(name='test')
    ours.public_key, ours.private_key = alice.public_key, alice.private_key
    make_community_member(alice, magazine)
    make_community_member(alice, ours, is_moderator=True)
    make_community_member(users['owner'], ours, is_moderator=True)
    make_community_member(users['owner'], magazine, is_moderator=True)
    # alice follows Mbin's user: their boosts reach her
    db.session.add(UserFollower(local_user_id=alice.id, remote_user_id=users['user'].id, is_inward=False,
                                is_accepted=True))
    for community in (ours, magazine):   # the moderator a Remove takes away
        make_community_member(users['moderator'], community, is_moderator=True)
    db.session.commit()
    return {'alice': alice, 'users': users, 'magazine': magazine, 'ours': ours, 'instance': instance, 'mbin': mbin}


def seed_content(world, snapshot):
    """The Entry, Post and comments Mbin's tests act on (number 1, and 2 for a nested comment), in the magazine, or in
    our community for what is sent to it."""
    community = world['ours'] if route(snapshot_name(snapshot)) == 'to us' else world['magazine']
    author = world['users']['user']
    entry = make_post(community, author, url_of('Entry'), title='an entry here before')
    post = make_post(community, author, url_of('Post'), title='a microblog post here before')
    comments = []
    for parent_post, kind in ((entry, 'EntryComment'), (post, 'PostComment')):
        comment = make_post_reply(parent_post, author, body='a comment here before')
        comment.ap_id, comment.path = url_of(kind), [0, comment.id]
        nested = make_post_reply(parent_post, author, body='a reply here before')
        nested.ap_id, nested.parent_id, nested.depth = url_of(f'Nested{kind}'), comment.id, 1
        nested.path = [0, comment.id, nested.id]
        comments += [comment, nested]
    db.session.commit()
    serve_content(world['mbin'], community)
    return entry, post, comments


def serve_content(mbin, community):
    """What kbin.test serves for the content seeded: an Entry is a Page, a microblog Post and every comment a Note,
    each in its magazine (our community, for content sent to us)."""
    group = community.ap_profile_id
    for kind in ('Entry', 'Post', 'EntryComment', 'NestedEntryComment', 'PostComment', 'NestedPostComment'):
        document = {'id': url_of(kind), 'type': 'Page' if kind == 'Entry' else 'Note',
                    'attributedTo': f'{K}/u/user', 'to': [group, PUBLIC], 'audience': group,
                    'content': f'<p>{kind} here before</p>', 'mediaType': 'text/html', 'published': DATE}
        if kind == 'Entry':
            document['name'] = 'an entry here before'
        if parent_of(kind):
            document['inReplyTo'] = parent_of(kind)
        mbin.objects[document['id']] = document


def outcome(activity_id: str) -> list[tuple[str, str | None]]:
    rows = db.session.query(ActivityPubLog).filter_by(direction='in', activity_id=activity_id).order_by(
        ActivityPubLog.id)
    return [(row.result, row.exception_message) for row in rows]


def deliver(snapshot: str) -> dict:
    document = filled(snapshot)
    if route(snapshot_name(snapshot)) == 'account':
        process_delete_request(document, store_ap_json=False)
    else:
        process_inbox_request(document, store_ap_json=False)
    db.session.expire_all()
    return document


def _content(url):
    return Post.query.filter_by(ap_id=url).one_or_none() or PostReply.query.filter_by(ap_id=url).one_or_none()


def _vote(content, user):
    model, column = (PostVote, 'post_id') if isinstance(content, Post) else (PostReplyVote, 'post_reply_id')
    vote = model.query.filter_by(user_id=user.id, **{column: content.id}).one_or_none()
    return vote and vote.effect


def _actor(document: dict) -> str:
    """The innermost activity's actor: who did it."""
    inner = document.get('object')
    if document['type'] in ('Announce',) and isinstance(inner, dict) and 'actor' in inner:
        return _actor(inner)
    return document['actor']


def _user(url):
    return User.query.filter_by(ap_profile_id=url.lower()).one_or_none() or \
        User.query.filter_by(ap_profile_id=url).one_or_none()


def _member(user, community, **flags):
    return CommunityMember.query.filter_by(user_id=user.id, community_id=community.id, **flags).one_or_none()


def _banned(user, community):
    return CommunityBan.query.filter_by(user_id=user.id, community_id=community.id).one_or_none() is not None


def _follows_alice(world, user):
    return UserFollower.query.filter_by(local_user_id=world['alice'].id, remote_user_id=user.id,
                                        is_inward=True).one_or_none() is not None


def prepare(world, name: str, community):
    """What must already be so for the snapshot to change something: the vote an Undo takes back, the pin a Remove
    takes down, the ban an Undo lifts, the follow an Undo ends, the request an Accept or Reject answers."""
    users, alice = world['users'], world['alice']
    if name.startswith(('UndoLike', 'AnnounceUndoLike')):
        content = _content(url_of(kind_of(name)))
        content.vote(users['user2'] if name.startswith('UndoLike') else users['user'], 'upvote', None)
    if name.endswith('UpdateMagazine'):
        world['magazine'].title = 'the title before the update'
    if 'RemovePinnedPost' in name:
        _content(url_of('Entry')).sticky = True
    if 'UndoBlockUser' in name:
        db.session.add(CommunityBan(user_id=users['user2'].id, community_id=community.id, banned_by=users['owner'].id))
    if name == 'UndoFollowMagazine':
        make_community_member(users['user2'], world['ours'])
    if name == 'UndoFollowUser':
        db.session.add(UserFollower(local_user_id=alice.id, remote_user_id=users['user2'].id, is_inward=True,
                                    is_accepted=True))
    if name.endswith('FollowMagazine') and name.startswith(('Accept', 'Reject')):
        db.session.add(CommunityJoinRequest(user_id=alice.id, community_id=world['magazine'].id))
        if name.startswith('Reject'):
            make_community_member(alice, world['magazine']) if not _member(alice, world['magazine']) else None
    if name.endswith('FollowUser') and name.startswith(('Accept', 'Reject')):
        db.session.add(UserFollowRequest(user_id=alice.id, follow_id=users['user'].id))
    db.session.commit()


def effect(name: str, document: dict, world) -> bool:
    """Whether the snapshot did here what it says."""
    users, alice, ours, magazine = world['users'], world['alice'], world['ours'], world['magazine']
    community = ours if route(name) == 'to us' else magazine
    who = _user(_actor(document))
    kind = kind_of(name)
    bare = name.removeprefix('Announce')
    if bare.startswith('Create'):
        if kind == 'Message':
            message = ChatMessage.query.one_or_none()
            return message is not None and message.recipient_id == alice.id if route(name) == 'to alice' \
                else message is None
        created = _content(url_of(kind, 9))
        return created is not None and created.community_id == community.id
    if bare.startswith('Update'):
        if kind == 'User':   # the user's own Update is taken; a magazine's Announce of it is not
            return (users['user'].title == 'Test User') is (name == 'UpdateUser')
        if kind == 'Magazine':   # the magazine's Announce is taken; a moderator's Update sent past it is not
            return magazine.title == ('test' if name == 'AnnounceUpdateMagazine' else 'the title before the update')
        content = _content(url_of(kind))
        return 'here before' not in (content.title if kind == 'Entry' else content.body)
    if bare.startswith('UndoLike'):
        return _vote(_content(url_of(kind)), who) is None
    if bare.startswith('Like'):
        return _vote(_content(url_of(kind)), who) == 1
    if bare.startswith('Delete'):
        if kind == 'User':
            return name.startswith('Announce') or users['user'].deleted
        return _content(url_of(kind)).deleted
    if bare.startswith('Flag'):
        content = _content(url_of(kind))
        column = Report.suspect_post_id if isinstance(content, Post) else Report.suspect_post_reply_id
        return Report.query.filter(column == content.id).count() == 1
    if bare.startswith('Lock'):
        return _content(url_of(kind)).comments_enabled is ('ByAuthor' in name)
    if bare.startswith('AddPinnedPost'):
        return _content(url_of('Entry')).sticky
    if bare.startswith('RemovePinnedPost'):
        return not _content(url_of('Entry')).sticky
    if bare.startswith('AddModerator'):
        return _member(users['user2'], community, is_moderator=True) is not None
    if bare.startswith('RemoveModerator'):
        return _member(users['moderator'], community, is_moderator=True) is None
    if bare.startswith('UndoBlockUser'):
        return not _banned(users['user2'], community)
    if bare.startswith('BlockUser'):
        return _banned(users['user2'], community)
    if name == 'FollowMagazine':
        return _member(who, ours) is not None
    if name == 'UndoFollowMagazine':
        return _member(who, ours) is None
    if name == 'FollowUser':
        return _follows_alice(world, who)
    if name == 'UndoFollowUser':
        return not _follows_alice(world, who)
    if name.startswith(('Accept', 'Reject')):
        accepted = name.startswith('Accept')
        if kind == 'Magazine':
            return (_member(alice, magazine) is not None) is accepted
        return (UserFollower.query.filter_by(local_user_id=alice.id, remote_user_id=users['user'].id,
                                             is_inward=False, is_accepted=True).count() == 1) is accepted
    if name.startswith('UserBoost'):
        boosted = _content(url_of(kind))
        recorded = PostBoost.query.filter_by(user_id=users['user'].id).count()
        return recorded == (1 if isinstance(boosted, Post) else 0)
    if name.startswith('MagazineBoost'):
        return _content(url_of(kind)) is not None
    raise AssertionError(f'no effect is known for {name}')


SUCCESS = [('success', None)]
_REPLY = [('ignored', 'Boosted object is a reply')]
# snapshot -> its rows in the incoming-activity log (the Announce's and its inner activity's); every one not listed
# logs one plain success
OUTCOMES = {
    # A known limit, kept: PieFed lets only a moderator lock a post, here as in its own UI; Mbin lets the author
    # too.
    'LockEntryByAuthor': [('failure', 'Lock: Does not have permission')],
    'LockPostByAuthor': [('failure', 'Lock: Does not have permission')],
    # A security rule, kept: a profile comes only from the actor itself.
    'AnnounceUpdateUser': [('failure', 'Announced actor Update refused: only the actor itself may send it')],
    # Kept: a remote Group's document comes only from the Group, which signs the Announce of the Update.
    'UpdateMagazine': [('failure', 'Update of another Group refused')],
    # A magazine relays an account's Delete of itself; the account's own Delete (DeleteUser) is what deletes it here
    'AnnounceDeleteUser': [('ignored', f'Delete: cannot find {K}/u/user')],
    # Mbin's test Announces a private message to someone on its own server: never ours to store
    'AnnounceCreateMessage': [('failure', 'ChatMessage target is not local')],
    # PieFed records a boost of a post; a boost of a comment is fetched and left
    'UserBoostEntryComment': _REPLY, 'UserBoostNestedEntryComment': _REPLY, 'UserBoostPostComment': _REPLY,
    'UserBoostNestedPostComment': _REPLY,
}


def test_every_snapshot_is_replayed():
    assert len(SNAPSHOTS) == 111
    assert {route(snapshot_name(snapshot)) for snapshot in SNAPSHOTS} == {'relayed', 'to us', 'to alice', 'answer',
                                                                            'account'}


@pytest.mark.parametrize('snapshot', SNAPSHOTS)
def test_we_act_on_what_mbin_sends(world, snapshot):
    name = snapshot_name(snapshot)
    seed_content(world, snapshot)
    prepare(world, name, world['ours'] if route(name) == 'to us' else world['magazine'])

    document = deliver(snapshot)

    logged = outcome(document['id'])
    inner = document.get('object')
    if document['type'] == 'Announce' and isinstance(inner, dict) and inner.get('id'):
        logged += outcome(inner['id'])
    assert logged == OUTCOMES.get(name, SUCCESS)
    assert effect(name, document, world)
