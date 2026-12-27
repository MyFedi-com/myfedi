"""An activity a Group Announces from another host must have its id and actor on one host, and a Create, Update or
Delete is also checked at its origin. Spec: docs/superpowers/specs/2026-10-10-ap-security-track-design.md, "Phase S4".

verify_announced_inner is tested directly. The dispatcher tests prove that it runs before the inner actor is looked
up, and that every element of an Announced list gets the same check.
"""
import copy
import uuid

import httpx
import pytest
from sqlalchemy import inspect as sa_inspect

import app.activitypub.routes as activitypub_routes
from app import db
from app.activitypub.signature import LDSignature, VerificationFormatError, default_context
from app.activitypub.util import ANNOUNCED_DELETE_DEFERRED, cross_origin_delete_delay, verify_announced_inner, \
    verify_ld_accepted_activity
from app.constants import VISIBILITY_DIRECT, VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC, VISIBILITY_UNLISTED
from app.models import ActivityPubLog, InstanceRole, Post, User, utcnow
from app.utils import set_setting
from tests.factories import AS_PUBLIC_URI, a_keypair, make_community, make_community_member, make_instance, \
    make_post, make_post_reply, make_user, note_document, seed_signing_site, serve_remote_object
from tests.test_inbox_dispatch_announce import _seed_announcing_community
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch

GROUP = 'https://peer.example/c/microblogs'


def _announce(inner, group=GROUP):
    return {'id': f'{group}/activities/announce/{uuid.uuid4().hex}', 'type': 'Announce', 'actor': group,
            'object': inner}


def _like(activity_id, actor, object_uri='https://peer.example/post/1'):
    return {'id': activity_id, 'type': 'Like', 'actor': actor, 'object': object_uri}


def _messages(activity):
    return [log.exception_message for log in ActivityPubLog.query.filter_by(activity_id=activity['id']).all()]


def test_a_same_origin_inner_activity_by_the_groups_own_member_is_trusted_on_the_groups_signature():
    """Lemmy and Mbin: a community announces its own users' activities, whose ids its own server gave them."""
    inner = _like('https://peer.example/activities/like/1', 'https://peer.example/u/bob')

    assert verify_announced_inner(_announce(inner)) == (inner, None)


@pytest.mark.parametrize('actor', ['https://elsewhere.example/u/bob',
                                   {'id': 'https://elsewhere.example/u/bob', 'type': 'Person'},
                                   42, {'type': 'Person'}, 'not a url'])
def test_an_inner_activity_on_the_groups_host_by_an_actor_elsewhere_is_dropped(actor):
    """The Group's host may vouch only for activities of actors on that host. No peer gives an activity an id on the
    Group's host and an actor on another (Lemmy and Mbin keep the id the author's server gave it), so this shape is a
    Group attributing a vote, an Add or a Block to an account it does not host.
    """
    inner = _like('https://peer.example/activities/like/1', actor)

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced activity host does not match its actor')


def test_a_remote_users_activity_whose_id_is_on_that_users_host_is_still_trusted():
    """Lemmy and Mbin: a community announces a remote member's activity with the id that member's server gave it."""
    inner = _like('https://other.example/activities/like/1', 'https://other.example/u/bob')

    assert verify_announced_inner(_announce(inner)) == (inner, None)


@pytest.mark.parametrize('group, inner_id, actor', [
    ('https://Peer.Example:443/c/microblogs', 'https://peer.example/activities/like/1', 'https://peer.example/u/bob'),
    ('https://peer.example/c/microblogs', 'https://PEER.example:443/activities/like/1', 'https://peer.example/u/bob'),
    ('https://peer.example/c/microblogs', 'https://peer.example/activities/like/1', 'https://Peer.EXAMPLE:443/u/bob'),
])
def test_hosts_differing_only_by_case_or_port_are_the_same_origin(group, inner_id, actor):
    inner = _like(inner_id, actor)

    assert verify_announced_inner(_announce(inner, group=group)) == (inner, None)


def test_an_inner_activity_on_the_groups_host_by_an_actor_elsewhere_is_dropped_even_ld_signed():
    inner = _like('https://peer.example/activities/like/1', 'https://elsewhere.example/u/bob')

    assert verify_announced_inner(_announce(inner), ld_signed=True) == \
        (None, 'Announced activity host does not match its actor')


def test_a_cross_origin_inner_activity_whose_actor_is_on_another_host_is_dropped():
    inner = _like('https://other.example/activities/like/1', 'https://third.example/u/mallory')

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced activity host does not match its actor')


@pytest.mark.parametrize('actor', ['https://Other.Example:443/u/bob',
                                   {'id': 'https://other.example/u/bob', 'type': 'Person'}])
def test_a_cross_origin_vote_with_a_consistent_actor_is_trusted(actor):
    """The accepted residual: votes and other small activities get host consistency only."""
    inner = _like('https://other.example/activities/like/1', actor)

    assert verify_announced_inner(_announce(inner)) == (inner, None)


@pytest.mark.parametrize('actor', [42, {'type': 'Person'}, 'not a url'])
def test_a_cross_origin_inner_activity_with_no_usable_actor_is_dropped(actor):
    inner = _like('https://other.example/activities/like/1', actor)

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced activity host does not match its actor')


def test_a_cross_origin_inner_object_with_no_actor_is_dropped_for_that_reason():
    """A bare object naming only attributedTo has no actor to be consistent with; say so, not 'does not match'."""
    inner = {'id': 'https://other.example/post/1', 'type': 'Page', 'attributedTo': 'https://other.example/u/bob'}

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced activity from another host has no actor')


def test_a_same_origin_inner_object_with_no_actor_is_left_to_the_dispatcher():
    inner = {'id': 'https://peer.example/post/1', 'type': 'Page', 'attributedTo': 'https://peer.example/u/bob'}

    assert verify_announced_inner(_announce(inner)) == (inner, None)


UNUSABLE_IDS = [None, 42, {}, '']


def test_an_inner_activity_without_an_id_is_dropped_with_the_d127_message():
    """Refused here, before the actor lookup, with the same text the dispatcher logs for it."""
    inner = {'type': 'Like', 'actor': 'https://third.example/u/mallory', 'object': 'https://peer.example/post/1'}

    assert verify_announced_inner(_announce(inner)) == (None, 'Announce object has no id or type')


@pytest.mark.parametrize('inner_id', UNUSABLE_IDS)
def test_an_inner_activity_whose_id_is_not_a_non_empty_string_is_dropped(inner_id):
    """The dispatcher's own checks test only that the key is present, so {'id': None} would get past them."""
    inner = _like(inner_id, 'https://third.example/u/mallory')

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced activity id is not a non-empty string')


def test_an_inner_activity_whose_id_has_no_host_is_dropped():
    inner = _like('urn:uuid:1234', 'https://other.example/u/bob')

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced activity id has no host')


def test_the_dispatcher_drops_and_logs_an_inconsistent_announced_activity(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    activity = _announce(_like('https://other.example/activities/like/1', 'https://third.example/u/mallory'),
                         group=community.ap_profile_id)

    dispatch(activity)

    assert _messages(activity) == ['Announced activity host does not match its actor']
    # The check runs before the inner actor is looked up: the spoofed actor was neither fetched (block_outbound_http
    # would have raised) nor stored.
    assert User.query.filter_by(ap_profile_id='https://third.example/u/mallory').first() is None


def test_every_element_of_an_announced_list_gets_the_same_check(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    activity = _announce([_like('https://other.example/activities/like/1', 'https://third.example/u/mallory'),
                          _like('https://other.example/activities/like/2', 'https://fourth.example/u/trent')],
                         group=community.ap_profile_id)

    dispatch(activity)

    assert _messages(activity) == ['Announced activity host does not match its actor'] * 2


def _record_actor_lookups(monkeypatch):
    looked_up = []
    real = activitypub_routes.find_actor_or_create_cached

    def recording(actor, *args, **kwargs):
        looked_up.append(actor)
        return real(actor, *args, **kwargs)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', recording)
    return looked_up


MALLORY = 'https://third.example/u/mallory'


@pytest.mark.parametrize('inner_id', ['MISSING'] + UNUSABLE_IDS)
def test_the_dispatcher_drops_an_inner_activity_without_a_usable_id_before_looking_up_its_actor(
        app, db_session, monkeypatch, inner_id):
    """Without this check a forged vote such as {'id': None, 'actor': mallory} would reach process_upvote."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    inner = _like(inner_id, MALLORY)
    if inner_id == 'MISSING':
        del inner['id']
    activity = _announce(inner, group=community.ap_profile_id)
    looked_up = _record_actor_lookups(monkeypatch)

    dispatch(activity)

    expected = 'Announce object has no id or type' if inner_id == 'MISSING' \
        else 'Announced activity id is not a non-empty string'
    assert _messages(activity) == [expected]
    assert MALLORY not in looked_up
    assert User.query.filter_by(ap_profile_id=MALLORY).first() is None


def test_the_dispatcher_drops_an_announced_list_element_without_a_usable_id_before_looking_up_its_actor(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    no_id = _like('unused', MALLORY)
    del no_id['id']
    activity = _announce([_like(None, MALLORY), _like(42, MALLORY), _like({}, MALLORY), no_id],
                         group=community.ap_profile_id)
    looked_up = _record_actor_lookups(monkeypatch)

    dispatch(activity)

    assert sorted(_messages(activity)) == sorted(['Announced activity id is not a non-empty string'] * 3
                                                 + ['Announce object has no id or type'])
    assert MALLORY not in looked_up
    assert User.query.filter_by(ap_profile_id=MALLORY).first() is None


CAROL = 'https://other.example/users/carol'
OBJECT_ID = 'https://other.example/objects/1'


def _carol():
    """A remote author stored here with a real keypair; ap_fetched_at stops an inline profile refresh."""
    author = make_user(make_instance('other.example'), 'carol', with_keys=True)
    author.ap_fetched_at = utcnow()
    db.session.commit()
    assert author.ap_profile_id == CAROL
    return author


def _create(actor=CAROL, obj=None, activity_type='Create'):
    return {'@context': default_context(), 'id': f'https://other.example/activities/{activity_type.lower()}/1',
            'type': activity_type, 'actor': actor,
            'object': obj if obj is not None else note_document(attributed_to=actor, uri=OBJECT_ID)}


def _ld_sign(inner, private_key, actor=CAROL):
    inner['signature'] = LDSignature.create_signature(inner, private_key, f'{actor}#main-key')
    return inner


def _origin_copy(http_mock, attributed_to=CAROL, uri=OBJECT_ID, fields=None):
    return serve_remote_object(http_mock, uri=OBJECT_ID, document=note_document(
        attributed_to=attributed_to, uri=uri, fields={'content': 'what the origin says', **(fields or {})}))


@pytest.mark.parametrize('activity_type', ['Create', 'Update'])
def test_a_valid_inner_ld_signature_is_no_shortcut_the_origin_copy_is_used(app, db_session, http_mock,
                                                                            no_network_ld_signing, activity_type):
    """An LD signature binds the normalized graph, not the JSON the app reads, so even a valid one by the stored actor
    is not trusted: the object is always replaced by the copy its origin serves.
    """
    carol = _carol()
    inner = _ld_sign(_create(activity_type=activity_type), carol.private_key)
    served = _origin_copy(http_mock)

    result, reason = verify_announced_inner(_announce(inner))

    assert reason is None
    assert result['object'] == served
    assert result['id'] == inner['id']
    assert result['type'] == activity_type


def test_a_bad_inner_ld_signature_is_refetched_like_any_other(app, db_session, http_mock, no_network_ld_signing):
    _carol()
    wrong_key, _public = a_keypair()
    inner = _ld_sign(_create(), wrong_key)
    served = _origin_copy(http_mock)

    result, reason = verify_announced_inner(_announce(inner))

    assert reason is None
    assert result['object'] == served


def test_a_signature_by_an_actor_not_stored_here_fetches_no_actor(app, db_session, http_mock, no_network_ld_signing):
    """http_mock serves only the object: a fetch of the stranger's actor document would be an unmatched request."""
    stranger = 'https://other.example/users/nobody'
    key, _public = a_keypair()
    inner = _ld_sign(_create(actor=stranger), key, actor=stranger)
    served = _origin_copy(http_mock, attributed_to=stranger)

    result, reason = verify_announced_inner(_announce(inner))

    assert reason is None
    assert result['object'] == served
    assert User.query.filter_by(ap_profile_id=stranger).first() is None


@pytest.mark.parametrize('signature', ['garbage', 42, None, {}, [],
                                       {'type': 'RsaSignature2017', 'creator': f'{CAROL}#main-key',
                                        'created': '2026-10-10T00:00:00Z', 'signatureValue': '!!not base64!!'}])
def test_an_attacker_shaped_signature_field_is_ignored_and_the_object_refetched(app, db_session, http_mock,
                                                                                signature):
    _carol()
    inner = {**_create(), 'signature': signature}
    served = _origin_copy(http_mock)

    result, reason = verify_announced_inner(_announce(inner))

    assert reason is None
    assert result['object'] == served


def _tamper_with_inline_context_remap(inner):
    """Keeps the signed graph: 'content' becomes an ignored blank-node term carrying the forgery, and
    'realcontent' carries the signed text under as:content."""
    note = inner['object']
    note['@context'] = {'content': '_:ignored', 'realcontent': 'https://www.w3.org/ns/activitystreams#content'}
    note['realcontent'] = note['content']
    note['content'] = 'forged by the announcing group'
    return inner


def _tamper_with_an_unmapped_term(inner):
    """A term no context maps is dropped from the graph, so adding it leaves the signature valid."""
    inner['object']['piefedForgedFlag'] = True
    return inner


@pytest.mark.parametrize('tamper', [_tamper_with_inline_context_remap, _tamper_with_an_unmapped_term])
def test_a_tampered_ld_signed_create_is_refused_and_the_origin_copy_is_used(app, db_session, http_mock,
                                                                            no_network_ld_signing, tamper):
    """The tampering keeps the signed graph, yet LD verification refuses it, and the origin copy is used either way."""
    carol = _carol()
    inner = tamper(_ld_sign(_create(), carol.private_key))
    with pytest.raises(VerificationFormatError, match='Signature does not cover the document'):
        LDSignature.verify_signature(copy.deepcopy(inner), carol.public_key)
    served = _origin_copy(http_mock)

    result, reason = verify_announced_inner(_announce(inner))

    assert reason is None
    assert result['object'] == served


def test_the_dispatcher_stores_the_origin_content_not_an_ld_signed_forgery(app, db_session, monkeypatch, http_mock,
                                                                         no_network_ld_signing):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    carol = _carol()
    addressing = {'to': [AS_PUBLIC_URI], 'audience': community.ap_profile_id}
    inner = _ld_sign(_create(obj=note_document(attributed_to=CAROL, uri=OBJECT_ID, fields=addressing)),
                     carol.private_key)
    inner = _tamper_with_inline_context_remap(inner)
    _origin_copy(http_mock, fields=addressing)

    dispatch(_announce(inner, group=community.ap_profile_id))

    post = Post.query.filter_by(ap_id=OBJECT_ID).one()
    assert 'what the origin says' in post.body_html
    assert 'forged' not in post.body_html
    assert post.user_id == carol.id


@pytest.mark.parametrize('attributed_to', [{'id': CAROL, 'type': 'Person'},
                                           ['https://other.example/users/dave', {'id': CAROL, 'type': 'Person'}],
                                           ['https://other.example/users/dave', CAROL]])
def test_an_origin_copy_attributed_to_the_activitys_actor_in_any_form_is_accepted(app, db_session, http_mock,
                                                                                  attributed_to):
    served = _origin_copy(http_mock, attributed_to=attributed_to)

    result, reason = verify_announced_inner(_announce(_create()))

    assert reason is None
    assert result['object'] == served


@pytest.mark.parametrize('attributed_to', ['https://other.example/users/dave',
                                           {'id': 'https://other.example/users/dave', 'type': 'Person'},
                                           ['https://other.example/users/dave', {'type': 'Person'}, 42]])
def test_an_origin_copy_by_another_author_on_the_same_host_is_dropped(app, db_session, http_mock, attributed_to):
    """The origin vouches for the host, not for the author the announcing Group names."""
    _origin_copy(http_mock, attributed_to=attributed_to)

    assert verify_announced_inner(_announce(_create())) == (
        None, 'the fetched object is not attributed to the Announced activity actor')


@pytest.mark.parametrize('served_id', ['https://elsewhere.example/objects/1', 'https://other.example/objects/2'])
def test_an_origin_copy_with_a_different_id_is_dropped(app, db_session, http_mock, served_id):
    """The id the origin serves must be the one asked for, or the host check is bypassed."""
    _origin_copy(http_mock, uri=served_id)

    assert verify_announced_inner(_announce(_create())) == (
        None, 'the fetched object id does not match the Announced object id')


def test_an_unsigned_inner_activity_naming_its_object_by_uri_is_checked_against_the_origin(app, db_session, http_mock):
    served = serve_remote_object(http_mock, uri=OBJECT_ID, document=note_document(attributed_to=CAROL, uri=OBJECT_ID))

    result, reason = verify_announced_inner(_announce(_create(obj=OBJECT_ID)))

    assert reason is None
    assert result['object'] == served


def test_an_object_on_another_host_than_its_activity_is_dropped(app, db_session):
    inner = _create(obj=note_document(attributed_to=CAROL, uri='https://elsewhere.example/objects/1'))

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced object is on a different host than its activity')


GROUP_DOCUMENT = {'id': GROUP, 'type': 'Group', 'preferredUsername': 'microblogs', 'name': 'As its server has it'}


def _group_update(group_object=None):
    return _create(obj=group_object if group_object is not None else {**GROUP_DOCUMENT, 'name': 'As the mod sent it'},
                   activity_type='Update')


@pytest.mark.parametrize('by_uri', [False, True], ids=['embedded', 'by URI'])
def test_an_update_of_the_announcing_group_takes_the_group_from_its_own_server(app, db_session, http_mock, by_uri):
    """The Update's id is on the moderator's server, its object on the Group's: the object is replaced by the copy
    the Group's server serves, so nothing the moderator's server says about the Group is taken."""
    serve_remote_object(http_mock, uri=GROUP, document=GROUP_DOCUMENT)
    inner = _group_update(GROUP if by_uri else None)

    result, reason = verify_announced_inner(_announce(inner))

    assert reason is None
    assert result['object'] == GROUP_DOCUMENT
    assert {key: value for key, value in result.items() if key != 'object'} == {
        key: value for key, value in inner.items() if key != 'object'}


@pytest.mark.parametrize('status, document, reason', [
    (404, {}, 'the object fetch returned HTTP 404'),
    (200, {**GROUP_DOCUMENT, 'id': 'https://peer.example/c/another'},
     'the fetched Group is not the Group that Announced its Update'),
    (200, {'type': 'Group', 'name': 'no id'}, 'the fetched Group is not the Group that Announced its Update'),
    (200, {**GROUP_DOCUMENT, 'type': ['Group', 7, 'Note']}, 'the fetched object has no single usable type'),
])
def test_an_update_of_the_announcing_group_its_server_disowns_is_dropped(app, db_session, http_mock, status, document,
                                                                          reason):
    serve_remote_object(http_mock, uri=GROUP, document=document, status=status)

    assert verify_announced_inner(_announce(_group_update())) == (None, reason)


def test_an_update_of_another_group_on_the_announcers_host_is_still_dropped(app, db_session):
    """Only the Group that Announces it vouches for its own document."""
    inner = _group_update({**GROUP_DOCUMENT, 'id': 'https://peer.example/c/another'})

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced object is on a different host than its activity')


def test_a_create_of_the_announcing_group_is_still_dropped(app, db_session):
    inner = _create(obj=dict(GROUP_DOCUMENT))

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced object is on a different host than its activity')


@pytest.mark.parametrize('obj', [{'type': 'Note', 'content': 'no id'}, 42])
def test_an_inner_activity_whose_object_has_no_id_is_dropped(app, db_session, obj):
    assert verify_announced_inner(_announce(_create(obj=obj))) == (None, 'Announced object has no id')


def test_an_origin_copy_attributed_to_another_host_is_dropped(app, db_session, http_mock):
    serve_remote_object(http_mock, uri=OBJECT_ID,
                        document=note_document(attributed_to='https://elsewhere.example/u/x', uri=OBJECT_ID))

    assert verify_announced_inner(_announce(_create())) == (
        None, 'the fetched object is attributed to a different host than its URI')


def test_an_unreachable_origin_drops_the_activity(app, db_session, http_mock):
    http_mock.get(OBJECT_ID).mock(side_effect=httpx.ConnectError('down'))

    assert verify_announced_inner(_announce(_create())) == (None, 'the object could not be fetched')


def test_the_dispatcher_drops_and_logs_a_cross_origin_create_its_origin_disowns(app, db_session, monkeypatch, http_mock):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    serve_remote_object(http_mock, uri=OBJECT_ID, document={}, status=404)
    activity = _announce(_create(), group=community.ap_profile_id)

    dispatch(activity)

    assert _messages(activity) == ['the object fetch returned HTTP 404']
    assert Post.query.count() == 0


def test_a_refetched_object_naming_its_author_only_by_attributed_to_keeps_the_activitys_actor(
        app, db_session, monkeypatch, http_mock):
    """The dispatcher's own check of the object's 'actor' runs before the object is replaced, and it reads
    request_json['object']['actor'] next. The origin's document has no 'actor', only 'attributedTo', so the activity
    must keep its own actor. The post is stored from the origin's copy.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    _carol()
    served = serve_remote_object(http_mock, uri=OBJECT_ID, document=note_document(
        attributed_to=CAROL, uri=OBJECT_ID,
        fields={'content': 'what the origin says', 'to': [AS_PUBLIC_URI], 'audience': community.ap_profile_id}))
    assert 'actor' not in served
    inner = _create(obj=note_document(attributed_to=CAROL, uri=OBJECT_ID, fields={'content': 'forged'}))

    result, reason = verify_announced_inner(_announce(inner))
    assert reason is None
    assert result['actor'] == CAROL
    assert result['type'] == 'Create'
    assert result['object'] == served

    activity = _announce(inner, group=community.ap_profile_id)
    dispatch(activity)

    post = Post.query.filter_by(ap_id=OBJECT_ID).one()
    assert 'what the origin says' in post.body_html


DELETED_ID = 'https://other.example/objects/1'
MOD_DELETE_ID = 'https://mods.example/activities/delete/1'


def _delete(obj=DELETED_ID):
    return {'id': 'https://other.example/activities/delete/1', 'type': 'Delete', 'actor': CAROL, 'object': obj}


def _mod_delete(actor, obj=DELETED_ID):
    return {'id': MOD_DELETE_ID, 'type': 'Delete', 'actor': actor, 'object': obj, 'summary': 'rule violation'}


def _remote(domain, name):
    """A remote user stored here; ap_fetched_at stops an inline profile refresh."""
    user = make_user(make_instance(domain), name)
    user.ap_fetched_at = utcnow()
    db.session.commit()
    return user


def _moderated_community(role='moderator'):
    """The announcing community (peer.example) with dave, on a third host, as a moderator or owner."""
    _instance, community = _seed_announcing_community()
    dave = _remote('mods.example', 'dave')
    member = make_community_member(dave, community, is_moderator=(role == 'moderator'))
    member.is_owner = role == 'owner'
    db.session.commit()
    return community, dave


@pytest.mark.parametrize('status', [404, 410])
def test_an_announced_delete_is_processed_once_the_origin_no_longer_serves_the_object(app, db_session, http_mock,
                                                                                     status):
    http_mock.get(DELETED_ID).respond(status)
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)


def test_an_announced_delete_may_name_its_object_by_tombstone(app, db_session, http_mock):
    http_mock.get(DELETED_ID).respond(410)
    inner = _delete(obj={'id': DELETED_ID, 'type': 'Tombstone'})

    assert verify_announced_inner(_announce(inner)) == (inner, None)


def test_an_announced_delete_of_an_object_the_origin_still_serves_is_dropped(app, db_session, http_mock):
    http_mock.get(DELETED_ID).respond(200, json=note_document(attributed_to=CAROL, uri=DELETED_ID))

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete of an object that still exists')


@pytest.mark.parametrize('status', [500, 302])
def test_any_other_origin_answer_drops_the_delete(app, db_session, http_mock, status):
    http_mock.get(DELETED_ID).respond(status)

    assert verify_announced_inner(_announce(_delete())) == (None, f'Announced Delete: the object answers HTTP {status}')


def _signed_or_not(unsigned_status, signed_responses):
    """A respx side effect answering an unsigned GET with `unsigned_status` and each signed GET (it carries a
    Signature header, cavage or RFC 9421) with the next status from `signed_responses`."""
    signed = iter(signed_responses)

    def answer(request):
        if 'signature' not in request.headers:
            return httpx.Response(unsigned_status)
        status = next(signed)
        if status == 200:
            return httpx.Response(200, json=note_document(attributed_to=CAROL, uri=DELETED_ID))
        return httpx.Response(status)
    return answer


@pytest.mark.parametrize('unsigned_status', [401, 403])
@pytest.mark.parametrize('signed_status', [404, 410])
def test_an_origin_refusing_unsigned_fetches_is_asked_again_signed(app, db_session, http_mock, unsigned_status,
                                                                  signed_status):
    """GoToSocial and authorized-fetch Mastodon/Akkoma answer 401/403 to every unsigned GET, deleted object or not.
    There is one signed retry as the instance actor, with no sleep.
    """
    seed_signing_site()
    route = http_mock.get(DELETED_ID).mock(side_effect=_signed_or_not(unsigned_status, [signed_status]))
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)
    assert route.call_count == 2
    assert 'signature' not in route.calls[0].request.headers
    assert 'signature' in route.calls[1].request.headers


def test_an_object_the_origin_still_serves_to_a_signed_fetch_is_not_deleted(app, db_session, http_mock):
    seed_signing_site()
    route = http_mock.get(DELETED_ID).mock(side_effect=_signed_or_not(401, [200]))

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete of an object that still exists')
    assert route.call_count == 2


@pytest.mark.parametrize('signed_status', [401, 403, 500])
def test_an_origin_refusing_the_signed_fetch_too_drops_the_delete(app, db_session, http_mock, signed_status):
    """A signed 401 is retried once in the other signature format (double_knock, the sanctioned single extra
    attempt); any other answer is final."""
    seed_signing_site()
    route = http_mock.get(DELETED_ID).mock(side_effect=_signed_or_not(401, [signed_status, signed_status]))

    assert verify_announced_inner(_announce(_delete())) == (
        None, f'Announced Delete: the object answers HTTP {signed_status} to a signed fetch')
    assert route.call_count == (3 if signed_status == 401 else 2)


def test_an_unreachable_origin_on_the_signed_retry_drops_the_delete(app, db_session, http_mock):
    seed_signing_site()
    calls = iter([httpx.Response(403), httpx.ConnectError('down')])

    def answer(request):
        outcome = next(calls)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    route = http_mock.get(DELETED_ID).mock(side_effect=answer)

    assert verify_announced_inner(_announce(_delete())) == (
        None, 'Announced Delete: the object could not be fetched with a signed request')
    assert route.call_count == 2


def test_the_signed_delete_check_reads_the_status_only(app, db_session, http_mock):
    """A hostile origin answering the signed fetch with an endless body is not read: the status decides."""
    seed_signing_site()
    pulled = []

    def endless():
        while True:
            pulled.append(1)
            yield b'x' * 65536

    route = http_mock.get(DELETED_ID).mock(side_effect=[httpx.Response(401), httpx.Response(404, content=endless())])
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)
    assert route.call_count == 2 and len(pulled) <= 1


def test_a_signed_delete_check_does_not_follow_a_redirect(app, db_session, http_mock):
    """No route serves the Location, so following it would error the test."""
    seed_signing_site()
    http_mock.get(DELETED_ID).mock(side_effect=[
        httpx.Response(401), httpx.Response(301, headers={'Location': 'https://elsewhere.example/gone'})])

    assert verify_announced_inner(_announce(_delete())) == (
        None, 'Announced Delete: the object answers HTTP 301 to a signed fetch')


def test_with_no_site_key_an_origin_refusing_unsigned_fetches_drops_the_delete(app, db_session, http_mock):
    route = http_mock.get(DELETED_ID).respond(401)

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete: the object answers HTTP 401')
    assert route.call_count == 1


def test_an_unreachable_origin_drops_the_delete_without_a_retry(app, db_session, http_mock):
    """Inbox processing does not retry."""
    route = http_mock.get(DELETED_ID).mock(side_effect=httpx.ConnectError('down'))

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete: the object could not be fetched')
    assert route.call_count == 1


@pytest.mark.parametrize('obj', ['MISSING', {'type': 'Tombstone'}, 42])
def test_an_announced_delete_naming_no_object_is_dropped(app, db_session, obj):
    inner = _delete()
    if obj == 'MISSING':
        del inner['object']
    else:
        inner['object'] = obj

    assert verify_announced_inner(_announce(inner)) == (None, 'Announced Delete names no object')


def test_a_same_origin_delete_is_not_fetched(app, db_session, http_mock):
    """http_mock has no routes: a fetch would be an unmatched request."""
    inner = _delete()

    assert verify_announced_inner(_announce(inner, group='https://other.example/c/news')) == (inner, None)


@pytest.mark.parametrize('role', ['moderator', 'owner'])
def test_a_moderators_cross_origin_delete_is_deferred_not_fetched(app, db_session, http_mock, role):
    """http_mock has no routes: a fetch would be an unmatched request."""
    community, dave = _moderated_community(role)
    announce = _announce(_mod_delete(dave.ap_profile_id), group=community.ap_profile_id)

    assert verify_announced_inner(announce, community) == (None, ANNOUNCED_DELETE_DEFERRED)


def test_an_admin_of_the_communitys_host_is_deferred(app, db_session, http_mock):
    """What counts is an InstanceRole admin row for the community's own instance (Community.is_instance_admin)."""
    _instance, community = _seed_announcing_community()
    erin = _remote('mods.example', 'erin')
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=erin.id, role='admin'))
    db.session.commit()
    announce = _announce(_mod_delete(erin.ap_profile_id), group=community.ap_profile_id)

    assert verify_announced_inner(announce, community) == (None, ANNOUNCED_DELETE_DEFERRED)


def test_an_admin_of_an_unrelated_instance_takes_the_refetch_path(app, db_session, http_mock):
    _instance, community = _seed_announcing_community()
    erin = _remote('mods.example', 'erin')
    db.session.add(InstanceRole(instance_id=erin.instance_id, user_id=erin.id, role='admin'))
    db.session.commit()
    http_mock.get(DELETED_ID).respond(200, json=note_document(attributed_to=CAROL, uri=DELETED_ID))
    announce = _announce(_mod_delete(erin.ap_profile_id), group=community.ap_profile_id)

    assert verify_announced_inner(announce, community) == (None, 'Announced Delete of an object that still exists')


def test_a_moderator_announced_by_a_feed_takes_the_refetch_path(app, db_session, http_mock):
    """No announcing community (a feed, or a podcast twin): nobody's moderator status can apply."""
    _community, dave = _moderated_community()
    http_mock.get(DELETED_ID).respond(410)
    inner = _mod_delete(dave.ap_profile_id)

    assert verify_announced_inner(_announce(inner)) == (inner, None)


def test_an_actor_not_stored_here_is_never_fetched_and_takes_the_refetch_path(app, db_session, http_mock):
    """Only the object is fetched: an unknown actor is looked up, never created."""
    _instance, community = _seed_announcing_community()
    http_mock.get(DELETED_ID).respond(410)
    inner = _mod_delete('https://mods.example/users/nobody')

    assert verify_announced_inner(_announce(inner, group=community.ap_profile_id), community) == (inner, None)
    assert User.query.filter_by(ap_profile_id='https://mods.example/users/nobody').first() is None


def test_a_moderator_delete_naming_no_object_is_dropped_before_any_role_check(app, db_session):
    community, dave = _moderated_community()
    inner = _mod_delete(dave.ap_profile_id, obj=42)

    assert verify_announced_inner(_announce(inner, group=community.ap_profile_id), community) == (
        None, 'Announced Delete names no object')


def test_the_dispatcher_drops_and_logs_a_delete_of_an_object_still_served(app, db_session, monkeypatch, http_mock):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _instance, community = _seed_announcing_community()
    http_mock.get(DELETED_ID).respond(200, json=note_document(attributed_to=CAROL, uri=DELETED_ID))
    activity = _announce(_delete(), group=community.ap_profile_id)

    dispatch(activity)

    assert _messages(activity) == ['Announced Delete of an object that still exists']


def test_the_dispatcher_schedules_a_moderators_delete_with_the_configured_delay(app, db_session, monkeypatch,
                                                                               http_mock):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, dave = _moderated_community()
    post = make_post(community, _carol(), ap_id=DELETED_ID)
    set_setting('cross_origin_delete_delay', 45)
    scheduled = []
    monkeypatch.setattr(activitypub_routes.apply_delayed_delete, 'apply_async',
                        lambda args=None, kwargs=None, countdown=None, **options: scheduled.append((args, countdown)))
    activity = _announce(_mod_delete(dave.ap_profile_id), group=community.ap_profile_id)

    dispatch(activity)

    assert scheduled == [((activity, True, community.id), 45)]
    assert _messages(activity) == [
        'Announced Delete by a moderator: applied after 45 seconds unless its home server deletes it first']
    db.session.refresh(post)
    assert post.deleted is False


def test_a_deferred_delete_of_a_live_post_is_applied_as_a_moderator_removal(app, db_session, monkeypatch):
    community, dave = _moderated_community()
    post = make_post(community, _carol(), ap_id=DELETED_ID)
    calls = record_moderation(monkeypatch, 'delete_post_or_comment', 'announce_activity_to_followers')
    announce = _announce(_mod_delete(dave.ap_profile_id), group=community.ap_profile_id)

    activitypub_routes.apply_delayed_delete(announce, True, community.id)

    assert len(calls['delete_post_or_comment']) == 1
    user_arg, to_delete_arg, store_ap_json_arg, _request_json, reason_arg = calls['delete_post_or_comment'][0][0]
    assert sa_inspect(user_arg).identity[0] == dave.id
    assert sa_inspect(to_delete_arg).identity[0] == post.id
    assert store_ap_json_arg is True
    assert reason_arg == 'rule violation'
    assert calls['announce_activity_to_followers'] == []


@pytest.mark.parametrize('by_tombstone', [False, True])
def test_a_deferred_delete_of_a_live_reply_goes_back_through_the_dispatcher(app, db_session, monkeypatch,
                                                                            by_tombstone):
    community, dave = _moderated_community()
    post = make_post(community, _carol(), ap_id=DELETED_ID)
    reply = make_post_reply(post, post.author)
    reply.ap_id = 'https://other.example/comment/1'
    db.session.commit()
    processed = []
    monkeypatch.setattr(activitypub_routes, 'process_inbox_request', lambda *a, **k: processed.append((a, k)))
    obj = {'id': reply.ap_id, 'type': 'Tombstone'} if by_tombstone else reply.ap_id
    announce = _announce(_mod_delete(dave.ap_profile_id, obj=obj), group=community.ap_profile_id)

    activitypub_routes.apply_delayed_delete(announce, False, community.id)

    assert processed == [((announce, False), {'announce_verified': True})]


@pytest.mark.parametrize('state', ['already deleted', 'never stored'])
def test_a_deferred_delete_the_home_server_beat_is_superseded(app, db_session, monkeypatch, state):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, dave = _moderated_community()
    if state == 'already deleted':
        post = make_post(community, _carol(), ap_id=DELETED_ID)
        post.deleted = True
        db.session.commit()
    processed = []
    monkeypatch.setattr(activitypub_routes, 'process_inbox_request', lambda *a, **k: processed.append((a, k)))
    announce = _announce(_mod_delete(dave.ap_profile_id), group=community.ap_profile_id)

    activitypub_routes.apply_delayed_delete(announce, True, community.id)

    assert processed == []
    assert _messages(announce) == ["Delete superseded by the home server's"]


def _cross_community_attack():
    """peer.example names carol a moderator of its community A; carol's post is stored here in community B."""
    _instance, community_a = _seed_announcing_community()
    community_b = make_community('elsewhere', host='peer.example')
    carol = _carol()
    make_community_member(carol, community_a, is_moderator=True)
    post = make_post(community_b, carol, ap_id=DELETED_ID)
    activity = _announce(_delete(), group=community_a.ap_profile_id)
    return community_a, post, activity


def test_a_moderators_delete_of_a_post_in_another_community_is_not_deferred_but_refetched(app, db_session,
                                                                                         http_mock):
    community_a, _post, activity = _cross_community_attack()
    http_mock.get(DELETED_ID).respond(200, json=note_document(attributed_to=CAROL, uri=DELETED_ID))

    assert verify_announced_inner(activity, community_a) == (None, 'Announced Delete of an object that still exists')


def test_the_dispatcher_keeps_a_post_in_another_community_its_origin_still_serves(app, db_session, monkeypatch,
                                                                                 http_mock):
    """The attack end to end, delete_post_or_comment unstubbed: nothing is scheduled and the post survives."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _community_a, post, activity = _cross_community_attack()
    http_mock.get(DELETED_ID).respond(200, json=note_document(attributed_to=CAROL, uri=DELETED_ID))
    scheduled = []
    monkeypatch.setattr(activitypub_routes.apply_delayed_delete, 'apply_async',
                        lambda *a, **k: scheduled.append((a, k)))

    dispatch(activity)

    assert scheduled == []
    assert _messages(activity) == ['Announced Delete of an object that still exists']
    db.session.refresh(post)
    assert post.deleted is False


def test_the_dispatcher_applies_a_delete_in_another_community_once_its_origin_drops_it(app, db_session,
                                                                                     monkeypatch, http_mock):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _community_a, post, activity = _cross_community_attack()
    http_mock.get(DELETED_ID).respond(410)
    scheduled = []
    monkeypatch.setattr(activitypub_routes.apply_delayed_delete, 'apply_async',
                        lambda *a, **k: scheduled.append((a, k)))

    dispatch(activity)

    assert scheduled == []
    db.session.refresh(post)
    assert post.deleted is True


def test_a_deferred_delete_of_a_post_now_in_another_community_is_dropped(app, db_session, monkeypatch):
    """Apply time re-checks: deferred while the post was not stored (or was in A), it is in B when the delay ends."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community_a, post, activity = _cross_community_attack()

    activitypub_routes.apply_delayed_delete(activity, True, community_a.id)

    assert _messages(activity) == ['Announced Delete by a moderator: the object is not in the announcing community']
    db.session.refresh(post)
    assert post.deleted is False


def test_the_delay_defaults_to_90_seconds(app, db_session):
    assert cross_origin_delete_delay() == 90


@pytest.mark.parametrize('stored, expected', [
    (0, 0), (45, 45), (3600, 3600), ('120', 120),
    ('soon', 90), (None, 90), (-5, 90), (3601, 90),
])
def test_the_delay_setting_is_coerced_and_bounded(app, db_session, stored, expected):
    set_setting('cross_origin_delete_delay', stored)

    assert cross_origin_delete_delay() == expected


# Mastodon and others answer 404 to a fetch they may not show, so for a stored followers-only or direct object only
# 410, or a 200 serving a Tombstone, counts as deleted.

PRIVATE_404 = 'Announced Delete: origin 404 does not prove a private object deleted'


def _stored(visibility, reply=False):
    _instance, community = _seed_announcing_community()
    carol = _carol()
    post = make_post(community, carol, ap_id='https://other.example/objects/parent' if reply else DELETED_ID)
    target = make_post_reply(post, carol) if reply else post
    if reply:
        target.ap_id = DELETED_ID
    target.visibility = visibility
    db.session.commit()
    return target


@pytest.mark.parametrize('visibility', [VISIBILITY_FOLLOWERS, VISIBILITY_DIRECT])
@pytest.mark.parametrize('reply', [False, True])
def test_a_404_does_not_delete_a_stored_private_object(app, db_session, http_mock, visibility, reply):
    _stored(visibility, reply)
    http_mock.get(DELETED_ID).respond(404)

    assert verify_announced_inner(_announce(_delete())) == (None, PRIVATE_404)


@pytest.mark.parametrize('reply', [False, True])
def test_a_410_deletes_a_stored_private_object(app, db_session, http_mock, reply):
    _stored(VISIBILITY_FOLLOWERS, reply)
    http_mock.get(DELETED_ID).respond(410)
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)


def test_a_200_tombstone_deletes_a_stored_private_object(app, db_session, http_mock):
    _stored(VISIBILITY_FOLLOWERS)
    http_mock.get(DELETED_ID).respond(200, json={'id': DELETED_ID, 'type': 'Tombstone'})
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)


@pytest.mark.parametrize('body', [b'{"type": "Note"}', b'not json', b'["Tombstone"]', b'\xff'])
def test_a_200_that_is_not_a_tombstone_keeps_a_stored_private_object(app, db_session, http_mock, body):
    _stored(VISIBILITY_FOLLOWERS)
    http_mock.get(DELETED_ID).respond(200, content=body)

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete of an object that still exists')


def test_an_oversized_200_keeps_a_stored_private_object(app, db_session, http_mock):
    _stored(VISIBILITY_FOLLOWERS)
    http_mock.get(DELETED_ID).respond(200, content=b'{}', headers={'Content-Length': str(10 * 1024 * 1024)})

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete of an object that still exists')


def test_a_signed_404_does_not_delete_a_stored_private_object(app, db_session, http_mock):
    seed_signing_site()
    _stored(VISIBILITY_FOLLOWERS)
    route = http_mock.get(DELETED_ID).mock(side_effect=_signed_or_not(401, [404]))

    assert verify_announced_inner(_announce(_delete())) == (None, PRIVATE_404)
    assert route.call_count == 2


def test_a_signed_200_tombstone_deletes_a_stored_private_object(app, db_session, http_mock):
    seed_signing_site()
    _stored(VISIBILITY_FOLLOWERS)
    http_mock.get(DELETED_ID).mock(side_effect=[
        httpx.Response(403), httpx.Response(200, json={'id': DELETED_ID, 'type': 'Tombstone'})])
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)


@pytest.mark.parametrize('visibility', [VISIBILITY_PUBLIC, VISIBILITY_UNLISTED])
def test_a_404_still_deletes_a_stored_open_object(app, db_session, http_mock, visibility):
    _stored(visibility)
    http_mock.get(DELETED_ID).respond(404)
    inner = _delete()

    assert verify_announced_inner(_announce(inner)) == (inner, None)


def test_an_open_object_still_reads_the_status_only(app, db_session, http_mock):
    """A 200 Tombstone counts only for a private object; an open one is still served, so the Delete is dropped."""
    _stored(VISIBILITY_PUBLIC)
    http_mock.get(DELETED_ID).respond(200, json={'id': DELETED_ID, 'type': 'Tombstone'})

    assert verify_announced_inner(_announce(_delete())) == (None, 'Announced Delete of an object that still exists')


def test_the_ld_signed_delete_path_keeps_a_stored_private_object_on_a_404(app, db_session, http_mock):
    _stored(VISIBILITY_FOLLOWERS)
    http_mock.get(DELETED_ID).respond(404)

    assert verify_ld_accepted_activity(_delete()) == (
        None, 'LD-signed Delete: origin 404 does not prove a private object deleted')


def test_the_ld_signed_announced_delete_path_keeps_a_stored_private_object_on_a_404(app, db_session, http_mock):
    _stored(VISIBILITY_FOLLOWERS)
    http_mock.get(DELETED_ID).respond(404)

    assert verify_announced_inner(_announce(_delete()), ld_signed=True) == (None, PRIVATE_404)


def test_the_ld_signed_delete_path_still_deletes_an_unstored_object_on_a_404(app, db_session, http_mock):
    http_mock.get(DELETED_ID).respond(404)
    inner = _delete()

    assert verify_ld_accepted_activity(inner) == (inner, None)
