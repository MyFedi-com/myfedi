"""`edit_community`, which announces an edited local community as an ActivityPub Update of its Group.

The tests read the JSON body that respx captured. A delivery needs a moderator (`_seed`), an online community instance
(`_make_deliverable`), and a follower: an instance with an inbox and a member of the community (`_follower`). Most tests
that expect nothing to be sent still create a follower, but no route, because `http_mock` fails when a registered route
is never called. They count `ActivityPubLog` rows: `post_request` writes one for every delivery it attempts.
"""

import json
import socket
from types import SimpleNamespace

import pytest
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.models import ActivityPubLog, Language
from app.shared.tasks.groups import edit_community
from tests.factories import (
    make_community, make_community_member, make_file, make_instance, make_user,
)

PEER_INBOX = 'https://peer.example/inbox'
OTHER_INBOX = 'https://other.example/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


def _peer(domain='peer.example', software='lemmy'):
    """A remote Instance. Call it after `_seed()`, which needs instance id 1."""
    return make_instance(domain, software=software)


def _getaddrinfo_without_the_network(host, *args, **kwargs):
    """`socket.getaddrinfo`, answering for `.example` hosts without a resolver."""
    if isinstance(host, str) and (host == 'example' or host.endswith('.example')):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '',
                 (_EXAMPLE_TLD_ADDRESS, 0))]
    return _REAL_GETADDRINFO(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def _peer_example_resolves_without_a_resolver(monkeypatch):
    """Keep signing off the machine's DNS resolver. Signing resolves the inbox host, and a resolver that answers unknown
    names with a wildcard address would make these tests fail.
    """
    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo_without_the_network)


def _make_deliverable(s, online=True):
    """Move the community onto a new peer Instance, online or not, and return that instance. Nothing is sent for a
    community whose own instance is offline.
    """
    peer = _peer()
    if not online:
        peer.dormant = True
        peer.gone_forever = True
    s.community.instance_id = peer.id
    db.session.commit()
    return peer


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def _delivered_inboxes(*routes):
    """The set of inboxes that received a request: the followers come from an unordered query."""
    return {str(r.calls[i].request.url) for r in routes for i in range(len(r.calls))}


def _key_id_of(route, index=-1):
    """The `keyId` the captured request was signed under. It shows whether the community or the user signed, which
    nothing else in the request does: respx verifies no signature.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def _recording_task_session(monkeypatch):
    """Make `get_task_session` return a real Session that records `rollback` and `close`, in order, in the returned
    object's `calls`.

    The patch is on the groups module, which imports the name: a patch of `app.utils` would record nothing.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.groups as groups_module

    record = SimpleNamespace(calls=[])

    def _make():
        session = _Session(bind=_db.engine)
        real_rollback, real_close = session.rollback, session.close

        def rollback():
            record.calls.append('rollback')
            return real_rollback()

        def close():
            record.calls.append('close')
            return real_close()

        session.rollback = rollback
        session.close = close
        return session

    monkeypatch.setattr(groups_module, 'get_task_session', _make)
    return record


def _seed(local_community=True, with_keys=False):
    """An instance, a community and its moderator (`user`), committed.

    The local instance is created first because `make_community` hardcodes `instance_id=1`. `local_community=False` sets
    `ap_profile_id` as well as `ap_id`: with `ap_id` alone, `Community.is_local()` stays true.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'themod', local=True, with_keys=with_keys)
    community = make_community('c1')
    if with_keys:
        community.private_key = user.private_key
        community.public_key = user.public_key
    make_community_member(user, community, is_moderator=True)
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_inbox_url = PEER_INBOX
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community)


def _follower(s, http_mock, inbox=PEER_INBOX, domain='follower.example'):
    """Add a remote instance that follows the community and return (route, instance). `following_instances()` finds it
    only because one of its users is a member.
    """
    inst = make_instance(domain, software='lemmy')
    inst.inbox = inbox
    member_user = make_user(inst, f'member_{domain.split(".")[0]}')
    make_community_member(member_user, s.community)
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), inst


def test_edit_community_announces_an_update_to_a_following_instance(
        db_session, http_mock):
    """The inner Update must have no `@context`. Only the inner object is checked, because `post_request` adds a missing
    one to the outer Announce.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    edit_community(None, s.user.id, s.community.id)

    announce = _sent_activity(route)
    assert announce['type'] == 'Announce'
    assert announce['object']['type'] == 'Update'
    assert '@context' not in announce['object']
    assert announce['object']['object']['type'] == 'Group'
    assert announce['object']['object']['preferredUsername'] == s.community.name
    assert _key_id_of(route) == s.community.public_url() + '#main-key'


def test_a_remote_community_is_sent_no_update(db_session, http_mock):
    """The Group belongs to its home server: our copy may be stale, and an Update of it could undo its own moderators'
    changes.
    """
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = OTHER_INBOX
    make_community_member(make_user(inst, 'member_follower'), s.community)

    edit_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_non_moderator_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    outsider = make_user(s.instance, 'outsider', local=True)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    edit_community(None, outsider.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_local_only_community_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.local_only = True
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.private = True
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_offline_community_instance_sends_nothing(db_session, http_mock):
    """The community's own instance, not a follower's."""
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_description_html_becomes_the_summary(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.description_html = '<p>hello</p>'
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['summary'] == '<p>hello</p>'


def test_no_description_html_omits_the_summary(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert 'summary' not in group


def test_a_description_becomes_the_markdown_source(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.description = 'hello'
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['source'] == {'content': 'hello', 'mediaType': 'text/markdown'}


def test_no_description_omits_the_source(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert 'source' not in group


def test_an_absolute_icon_url_is_sent_unchanged(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.icon_id = make_file(file_path='https://cdn.example/icon.png').id
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['icon'] == {'type': 'Image',
                             'url': 'https://cdn.example/icon.png'}


def test_a_relative_icon_url_is_prefixed_with_the_server_url(
        db_session, http_mock):
    """A locally stored icon needs the server's address before a peer can fetch it."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.icon_id = make_file(file_path='/static/icon.png').id
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['icon']['url'].endswith('/static/icon.png')
    assert group['icon']['url'].startswith('https://test.piefed.local')


def test_an_absolute_header_url_is_sent_unchanged(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.image_id = make_file(file_path='https://cdn.example/hdr.png').id
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['image'] == {'type': 'Image',
                              'url': 'https://cdn.example/hdr.png'}


def test_a_relative_header_url_is_prefixed_with_the_server_url(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.image_id = make_file(file_path='/static/hdr.png').id
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['image']['url'].endswith('/static/hdr.png')
    assert group['image']['url'].startswith('https://test.piefed.local')


def test_no_icon_or_header_omits_both_keys(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert 'icon' not in group
    assert 'image' not in group


def test_a_community_with_no_languages_sends_an_empty_language_list(
        db_session, http_mock):
    """Unlike the optional fields, `language` is sent even when it is empty."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert group['language'] == []


def test_each_community_language_becomes_an_identifier_and_name(
        db_session, http_mock):
    """Compared as a set: the relationship has no fixed order."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    en = Language(name='English', code='en')
    de = Language(name='German', code='de')
    db.session.add_all([en, de])
    db.session.commit()
    s.community.languages.append(en)
    s.community.languages.append(de)
    db.session.commit()

    edit_community(None, s.user.id, s.community.id)

    group = _sent_activity(route)['object']['object']
    assert {(language['identifier'], language['name']) for language in group['language']} == {
        ('en', 'English'), ('de', 'German')}


def test_a_follower_without_an_inbox_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """The row count shows that the instance was skipped: a send to a missing inbox makes no request, but it does write
    a row.

    The skipped instance is created first, so that a loop which stopped at it would deliver nothing. That relies on
    Postgres returning a small result in id order: if it does not, this test misses that bug but never fails wrongly.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    dud = make_instance('inboxless.example', software='lemmy')
    dud.inbox = None
    dud_member = make_user(dud, 'member_inboxless')
    make_community_member(dud_member, s.community)
    db.session.commit()
    route, _good = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='good.example')

    edit_community(None, s.user.id, s.community.id)

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_missing_community_raises_NoResultFound_and_rolls_back(
        db_session, monkeypatch):
    """The recorded order shows that the session is rolled back and then closed."""
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        edit_community(None, s.user.id, s.community.id + 1000)

    assert record.calls == ['rollback', 'close']
