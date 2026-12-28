"""Moderation through the C2S API (docs/superpowers/specs/2026-12-28-c2s-moderation-design.md): what a member may do,
on items and communities (M1); removal and restore (M2), lock (M3), pin (M4), community bans (M5), approving held
posts (M6), and a community's reports (M7), each refused to a member the website would refuse (M8), under the existing
scopes (M9).
"""
import json
from datetime import timedelta
from itertools import count

import pytest
from flask import g

import app.activitypub.actor as activitypub_actor
import app.activitypub.routes as ap_routes
import app.shared.community_bans as community_bans
import app.shared.post as shared_post
import app.shared.post_review as post_review
import app.shared.reply as shared_reply
from app import db
from app.activitypub import c2s
from app.constants import NOTIF_BAN, NOTIF_REPORT_ESCALATION, NOTIF_UNBAN, POST_STATUS_PUBLISHED, \
    POST_STATUS_REVIEWING, REPORT_STATE_DISCARDED, REPORT_STATE_ESCALATED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, \
    REPORT_TYPE_POST, REPORT_TYPE_REPLY, REPORT_TYPE_USER
from app.models import CommunityBan, CommunityMember, ModLog, Notification, Post, PostReply, Report, Role, \
    RolePermission, role_grant, utcnow
from app.oauth_server import tokens
from app.shared.report import escalation_reason, escalation_refusal
from tests.factories import admin_role, grant_role, make_community, make_community_ban, make_community_member, \
    make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'
BASE = 'https://test.piefed.local'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """`me` moderates a community `other` posts in; `member` belongs to it and moderates nothing; `admin` holds the
    Admin role; a second community nobody here moderates. `tasks` records what would tell other servers, and `fetches`
    any fetch of a URL, which fails the test."""
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    tasks = []
    for module in (shared_post, shared_reply, community_bans, post_review):
        monkeypatch.setattr(module, 'task_selector', lambda name, **kwargs: tasks.append((name, kwargs)))
    deleted = []
    monkeypatch.setattr(community_bans, 'delete_post_from_community', lambda *args: deleted.append(('post', args)))
    monkeypatch.setattr(community_bans, 'delete_post_reply_from_community',
                        lambda *args: deleted.append(('comment', args)))
    published = []
    monkeypatch.setattr(post_review, 'notify_about_post', lambda post: published.append(('notified', post.id)))
    monkeypatch.setattr(post_review, 'post_published', lambda post: published.append(('connected', post.id)))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    people = {name: make_user(None, f'mod31{name}', local=True, with_keys=True)
              for name in ('me', 'other', 'member', 'admin')}
    for person in people.values():
        person.ap_profile_id = f'{BASE}/u/{person.user_name}'
    grant_role(people['admin'], admin_role())
    community = make_community('modded31')
    elsewhere = make_community('elsewhere31')
    db.session.commit()
    make_community_member(people['me'], community, is_moderator=True)
    for name in ('other', 'member', 'admin'):
        make_community_member(people[name], community)
        make_community_member(people[name], elsewhere)
    make_community_member(people['me'], elsewhere)
    tokens_by = {name: tokens.issue_token(registered, person, 'read write follow')[0] for name, person in people.items()}
    return {**people, 'community': community, 'elsewhere': elsewhere, 'app': registered, 'tokens': tokens_by,
            'client': app.test_client(), 'tasks': tasks, 'deleted': deleted, 'published': published}


def _post(world, author='other', community='community', **values) -> Post:
    post = make_post(world[community], world[author], f'{BASE}/post/m31-{next(_SERIAL)}', title='Moderated')
    for name, value in values.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def _comment(world, post, author='other') -> PostReply:
    reply = make_post_reply(post, world[author], 'a comment')
    reply.ap_id = f'{BASE}/comment/m31-{next(_SERIAL)}'
    reply.community_id = post.community_id
    db.session.commit()
    return reply


def _send(world, body, who='me', token=None):
    person = world[who]
    return world['client'].post(f'/u/{person.user_name}/outbox', data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {token or world['tokens'][who]}"}, content_type=AS)


def _get(world, path, who='me', token=None):
    return world['client'].get(path.replace(BASE, ''), headers={'Accept': AS,
                               'Authorization': f"Bearer {token or world['tokens'][who]}"})


def _ok(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error}), response.get_data(as_text=True)


def _with_permission(person, permission):
    role = Role(name=f'role31-{person.id}-{permission}')
    db.session.add(role)
    db.session.commit()
    db.session.add(RolePermission(role_id=role.id, permission=permission))
    db.session.execute(role_grant.insert().values(user_id=person.id, role_id=role.id))
    db.session.commit()


def _acts(world, obj, who='me') -> list[str]:
    """What `who` reads as the item's `moderation` (absent: none)."""
    db.session.refresh(obj)
    g.pop('c2s_moderation_grants', None)
    return c2s.reader_state(obj, world[who]).get('moderation', [])


def _report(world, kind=REPORT_TYPE_POST, community='community', **values) -> Report:
    report = Report(reasons='Spam', description='Selling things', type=kind, reporter_id=world['member'].id,
                    in_community_id=world[community].id, **values)
    db.session.add(report)
    db.session.commit()
    return report


def _report_url(world, report, who='me') -> str:
    return f"{world[who].public_url()}/reports/{report.id}"


# M1: who may do what

def test_a_moderator_may_remove_lock_pin_and_ban_on_someone_elses_post_and_comment(world):
    post = _post(world)
    assert _acts(world, post) == ['remove', 'lock', 'pin', 'ban']
    assert _acts(world, _comment(world, post)) == ['remove', 'lock', 'ban']


def test_the_lists_follow_the_items_state(world):
    post = _post(world, comments_enabled=False, sticky=True)
    assert _acts(world, post) == ['remove', 'unlock', 'unpin', 'ban']
    reply = _comment(world, post)
    reply.replies_enabled = False
    make_community_ban(world['other'], world['community'], world['me'])
    assert _acts(world, reply) == ['remove', 'unlock']


def test_a_moderator_neither_removes_nor_bans_on_their_own_or_a_fellow_moderators_post(world):
    assert _acts(world, _post(world, author='me')) == ['lock', 'pin']
    make_community_member(world['other'], world['community'], is_moderator=True)
    assert _acts(world, _post(world)) == ['remove', 'lock', 'pin']


def test_a_member_who_moderates_nothing_gets_no_moderation(world):
    post = _post(world)
    assert _acts(world, post, 'member') == [] and 'moderation' not in c2s.reader_state(post, world['member'])
    assert _acts(world, _post(world, community='elsewhere')) == []


def test_a_split_permission_gives_only_its_own_acts(world):
    _with_permission(world['member'], 'remove and restore content')
    assert _acts(world, _post(world), 'member') == ['remove']
    _with_permission(world['other'], 'turn comments off')
    assert _acts(world, _post(world, author='member'), 'other') == ['lock']


def test_an_admin_may_all_of_it_and_approve_a_held_post_which_a_moderator_may_not(world):
    held = _post(world, status=POST_STATUS_REVIEWING)
    assert _acts(world, held, 'admin') == ['remove', 'lock', 'pin', 'ban', 'approve']
    assert 'approve' not in _acts(world, held)


def test_the_moderation_list_reaches_the_reads(world):
    _post(world)
    response = _get(world, f"/u/{world['me'].user_name}/communities/{world['community'].id}?page=true")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['orderedItems'][0]['object']['moderation'] == ['remove', 'lock', 'pin', 'ban']
    terms = next(part for part in response.get_json()['@context'] if isinstance(part, dict) and 'moderation' in part)
    assert terms['reports'] == {'@id': 'c2s:reports', '@type': '@id'}


def _item(world, community, who='me') -> dict:
    response = _get(world, f"/u/{world[who].user_name}/communities?page=true", who)
    assert response.status_code == 200, response.get_data(as_text=True)
    return next(item for item in response.get_json()['orderedItems'] if item['preferredUsername'] == community.name)


def test_a_community_item_names_its_reports_and_bans_to_whoever_may_work_them(world):
    mine = _item(world, world['community'])
    assert mine['reports'] == f"{world['me'].public_url()}/communities/{world['community'].id}/reports"
    assert mine['bans'] == f"{world['me'].public_url()}/communities/{world['community'].id}/bans"
    assert {'reports', 'bans'}.isdisjoint(_item(world, world['elsewhere']))
    assert {'reports', 'bans'}.isdisjoint(_item(world, world['community'], 'member'))
    assert {'reports', 'bans'} <= set(_item(world, world['elsewhere'], 'admin'))


def test_every_actor_names_its_review_queue(world):
    document = world['client'].get(f"/u/{world['member'].user_name}", headers={'Accept': AS}).get_json()
    assert document['reviewQueue'] == f"{world['member'].public_url()}/review"


# M2: removal and restore

def test_a_moderator_removes_a_post_with_a_reason_and_restores_it_with_the_undo(world):
    post = _post(world)
    removed = _ok(_send(world, {'type': 'Delete', 'object': post.ap_id, 'summary': '<p>Off  topic</p>',
                                'to': [world['community'].public_url()]}))
    assert (removed['object'], removed['summary'], removed['to']) == (post.ap_id, 'Off topic',
                                                                     [world['community'].public_url()])
    db.session.refresh(post)
    assert post.deleted and post.deleted_by == world['me'].id
    assert ('delete_post', {'user_id': world['me'].id, 'post_id': post.id, 'reason': 'Off topic'}) in world['tasks']
    assert ModLog.query.filter_by(action='delete_post', post_id=post.id).first().reason == 'Off topic'
    restored = _ok(_send(world, {'type': 'Undo', 'object': removed['id']}))
    assert restored['object']['object'] == post.ap_id
    db.session.refresh(post)
    assert not post.deleted and post.deleted_by is None
    assert any(name == 'restore_post' for name, _kwargs in world['tasks'])


def test_a_comment_is_removed_and_restored_by_an_embedded_undo(world):
    reply = _comment(world, _post(world))
    _ok(_send(world, {'type': 'Delete', 'object': reply.ap_id, 'summary': 'Rude'}))
    db.session.refresh(reply)
    assert reply.deleted and reply.deleted_by == world['me'].id
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': reply.ap_id, 'summary': 'Fine'}}))
    db.session.refresh(reply)
    assert not reply.deleted


def test_a_removal_needs_a_reason_and_the_permission(world):
    post = _post(world)
    _refused(_send(world, {'type': 'Delete', 'object': post.ap_id}), 422, 'Give the reason in summary')
    _with_permission(world['member'], 'turn comments off')
    _refused(_send(world, {'type': 'Delete', 'object': post.ap_id, 'summary': 'x'}, 'member'), 403,
             c2s.c2s_moderation.NOT_A_MODERATOR)
    db.session.refresh(post)
    assert not post.deleted


def test_someone_who_moderates_nothing_is_refused_as_before(world):
    post = _post(world)
    _refused(_send(world, {'type': 'Delete', 'object': post.ap_id, 'summary': 'x'}, 'member'), 403,
             'This action is not allowed')
    db.session.refresh(post)
    assert not post.deleted


def test_a_moderators_own_post_is_deleted_as_their_own(world):
    post = _post(world, author='me')
    _ok(_send(world, {'type': 'Delete', 'object': post.ap_id}))
    db.session.refresh(post)
    assert post.deleted and post.deleted_by == world['me'].id
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': post.ap_id}}), 422, 'unknown object')


def test_only_a_removal_is_restored(world):
    post = _post(world)
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': post.ap_id}}), 422, 'unknown object')
    post.deleted, post.deleted_by = True, world['other'].id
    db.session.commit()
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': post.ap_id}}), 422, 'unknown object')
    post.deleted_by = world['me'].id
    db.session.commit()
    _with_permission(world['member'], 'turn comments off')
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': post.ap_id}}, 'member'), 403,
             c2s.c2s_moderation.NOT_A_MODERATOR)


# M3: lock

def test_a_moderator_locks_and_unlocks_a_thread_and_a_comments_answers(world):
    post = _post(world)
    locked = _ok(_send(world, {'type': 'Lock', 'object': post.ap_id}))
    db.session.refresh(post)
    assert not post.comments_enabled and ('lock_post', {'user_id': world['me'].id, 'post_id': post.id}) in world['tasks']
    _ok(_send(world, {'type': 'Undo', 'object': locked['id']}))
    db.session.refresh(post)
    assert post.comments_enabled
    reply = _comment(world, post)
    _ok(_send(world, {'type': 'Lock', 'object': reply.ap_id}))
    db.session.refresh(reply)
    assert reply.replies_enabled is False
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Lock', 'object': reply.ap_id}}))
    db.session.refresh(reply)
    assert reply.replies_enabled is True


def test_a_lock_is_refused_without_the_permission_and_of_what_is_gone(world):
    post = _post(world)
    _refused(_send(world, {'type': 'Lock', 'object': post.ap_id}, 'member'), 422, 'unknown object')
    _with_permission(world['member'], 'remove and restore content')
    _refused(_send(world, {'type': 'Lock', 'object': post.ap_id}, 'member'), 403, c2s.c2s_moderation.NOT_A_MODERATOR)
    gone = _post(world, deleted=True)
    _refused(_send(world, {'type': 'Lock', 'object': gone.ap_id}), 422, 'unknown object')
    _refused(_send(world, {'type': 'Lock', 'object': f'{BASE}/post/nothing'}), 422, 'unknown object')


# M4: pin

def test_a_moderator_pins_and_unpins_on_the_featured_collection(world):
    post = _post(world)
    featured = f"{world['community'].public_url()}/featured"
    pinned = _ok(_send(world, {'type': 'Add', 'object': post.ap_id, 'target': featured}))
    assert pinned['target'] == featured
    db.session.refresh(post)
    assert post.sticky and any(name == 'sticky_post' for name, _kwargs in world['tasks'])
    _ok(_send(world, {'type': 'Remove', 'object': post.ap_id, 'target': {'id': featured}}))
    db.session.refresh(post)
    assert not post.sticky


def test_a_pin_is_refused_to_a_member_and_of_another_communitys_collection(world):
    post = _post(world)
    _refused(_send(world, {'type': 'Add', 'object': post.ap_id, 'target': f"{world['community'].public_url()}/featured"},
                   'member'), 422, 'unknown object')
    _with_permission(world['member'], 'turn comments off')
    _refused(_send(world, {'type': 'Add', 'object': post.ap_id, 'target': f"{world['community'].public_url()}/featured"},
                   'member'), 403, c2s.c2s_moderation.NOT_A_MODERATOR)
    response = _send(world, {'type': 'Add', 'object': post.ap_id, 'target': f"{world['elsewhere'].public_url()}/featured"})
    assert response.status_code == 422
    db.session.refresh(post)
    assert not post.sticky


def test_a_pin_of_a_removed_post_is_refused_and_a_save_is_still_a_save(world):
    gone = _post(world)
    gone.deleted = True
    db.session.commit()
    _refused(_send(world, {'type': 'Add', 'object': gone.ap_id, 'target': f"{world['community'].public_url()}/featured"}),
             422, 'unknown object')
    post = _post(world)
    _ok(_send(world, {'type': 'Add', 'object': post.ap_id, 'target': f"{world['me'].public_url()}/bookmarks"}))
    db.session.refresh(post)
    assert not post.sticky and c2s.reader_state(post, world['me'])['saved']


# M5: bans

def _ban(world, who='me', person='other', community='community', **more):
    return _send(world, {'type': 'Block', 'object': world[person].public_url(),
                         'target': world[community].public_url(), 'summary': 'Spamming', **more}, who)


def test_a_moderator_bans_with_the_websites_fields_and_lifts_it_with_the_undo(world):
    _post(world)
    end = (utcnow() + timedelta(days=10)).date().isoformat()
    banned = _ok(_ban(world, endTime=end, removePosts=True, removeComments=True,
                      to=[world['other'].public_url()]))
    assert (banned['object'], banned['target'], banned['summary'], banned['endTime'], banned['to']) == \
        (world['other'].public_url(), world['community'].public_url(), 'Spamming', end, [world['other'].public_url()])
    row = CommunityBan.query.filter_by(user_id=world['other'].id, community_id=world['community'].id).one()
    assert (row.reason, row.banned_by, row.ban_until.date().isoformat()) == ('Spamming', world['me'].id, end)
    assert CommunityMember.query.filter_by(user_id=world['other'].id, community_id=world['community'].id).one().is_banned
    assert [kind for kind, _args in world['deleted']] == ['post']
    assert any(name == 'ban_from_community' for name, _kwargs in world['tasks'])
    assert Notification.query.filter_by(user_id=world['other'].id, notif_type=NOTIF_BAN).count() == 1
    listed = _get(world, f"{world['me'].public_url()}/communities/{world['community'].id}/bans").get_json()
    assert listed['orderedItems'] == [{'type': 'Block', 'target': world['community'].public_url(), 'summary': 'Spamming',
                                       'endTime': end, 'object': {'type': 'Person', 'id': world['other'].public_url(),
                                                                  'preferredUsername': world['other'].user_name,
                                                                  'name': world['other'].display_name()}}]
    _ok(_send(world, {'type': 'Undo', 'object': banned['id']}))
    assert CommunityBan.query.filter_by(user_id=world['other'].id).count() == 0
    assert not CommunityMember.query.filter_by(user_id=world['other'].id,
                                               community_id=world['community'].id).one().is_banned
    assert Notification.query.filter_by(user_id=world['other'].id, notif_type=NOTIF_UNBAN).count() == 1
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': world['other'].public_url(),
                                                 'target': world['community'].public_url()}}))
    assert Notification.query.filter_by(user_id=world['other'].id, notif_type=NOTIF_UNBAN).count() == 1


def test_a_ban_with_no_end_and_a_date_time_end(world):
    _ok(_ban(world))
    assert CommunityBan.query.filter_by(user_id=world['other'].id).one().ban_until is None
    assert world['deleted'] == []
    end = utcnow() + timedelta(days=3)
    _ok(_ban(world, person='member', endTime=end.strftime('%Y-%m-%dT%H:%M:%SZ')))
    assert CommunityBan.query.filter_by(user_id=world['member'].id).one().ban_until.date() == end.date()


@pytest.mark.parametrize('more, error', [({'summary': ' '}, 'Reason is required.'),
                                         ({'endTime': 'soon'}, 'endTime is not a date'),
                                         ({'endTime': '2027-02-30'}, 'endTime is not a date'),
                                         ({'endTime': 5}, 'endTime is not a date'),
                                         ({'removePosts': 'yes'}, 'removePosts is not true or false')])
def test_a_bans_fields_are_checked(world, more, error):
    _refused(_ban(world, **more), 422, error)
    assert CommunityBan.query.filter_by(community_id=world['community'].id).count() == 0


def test_a_ban_is_refused_to_a_member_of_a_moderator_and_of_the_unknown(world):
    _refused(_ban(world, who='member'), 403, c2s.c2s_moderation.NOT_A_MODERATOR)
    make_community_member(world['other'], world['community'], is_moderator=True)
    _refused(_ban(world), 403, 'A moderator of this community cannot be banned from it')
    _refused(_send(world, {'type': 'Block', 'object': world['member'].public_url(), 'target': f'{BASE}/c/nowhere',
                           'summary': 'x'}), 422, 'unknown object')
    _refused(_send(world, {'type': 'Block', 'object': f'{BASE}/u/nobody', 'target': world['community'].public_url(),
                           'summary': 'x'}), 422, 'unknown object')
    assert CommunityBan.query.filter_by(community_id=world['community'].id).count() == 0


def test_an_admin_bans_where_they_moderate_nothing(world):
    _ok(_ban(world, who='admin', person='member', community='elsewhere'))
    assert CommunityBan.query.filter_by(user_id=world['member'].id, community_id=world['elsewhere'].id).count() == 1


def test_the_bans_read_is_the_moderators_alone(world):
    address = f"/u/{world['member'].user_name}/communities/{world['community'].id}/bans"
    assert _get(world, address, 'member').status_code == 404
    assert _get(world, f"/u/{world['me'].user_name}/communities/999999/bans").status_code == 404
    assert _get(world, f"/u/{world['me'].user_name}/communities/{world['community'].id}/bans",
                token=world['tokens']['member']).status_code in (401, 403)


# M6: approve

def test_an_admin_approves_a_held_post_listed_in_their_review_queue(world):
    held = _post(world, status=POST_STATUS_REVIEWING)
    world['other'].ban_posts = True
    db.session.commit()
    queue = _get(world, f"{world['admin'].public_url()}/review", 'admin')
    assert queue.status_code == 200 and queue.get_json()['first'].endswith('/review?page=true')
    page = _get(world, f"{world['admin'].public_url()}/review?page=true", 'admin').get_json()
    assert [item['object']['id'] for item in page['orderedItems']] == [held.ap_id]
    assert 'approve' in page['orderedItems'][0]['object']['moderation']
    approved = _ok(_send(world, {'type': 'Accept', 'object': held.ap_id}, 'admin'))
    assert approved['object'] == held.ap_id
    db.session.refresh(held)
    assert held.status == POST_STATUS_PUBLISHED and not world['other'].ban_posts
    assert ('make_post', {'post_id': held.id}) in world['tasks']
    assert world['published'] == [('notified', held.id), ('connected', held.id)]
    assert _get(world, f"{world['admin'].public_url()}/review?page=true", 'admin').get_json()['orderedItems'] == []


def test_the_review_queue_pages_oldest_first(world, monkeypatch):
    monkeypatch.setattr(ap_routes, 'OUTBOX_PAGE_SIZE', 1)
    first, second = _post(world, status=POST_STATUS_REVIEWING), _post(world, status=POST_STATUS_REVIEWING)
    page = _get(world, f"{world['admin'].public_url()}/review?page=true", 'admin').get_json()
    assert [item['object']['id'] for item in page['orderedItems']] == [first.ap_id]
    page = _get(world, page['next'], 'admin').get_json()
    assert [item['object']['id'] for item in page['orderedItems']] == [second.ap_id] and 'next' not in page


def test_a_moderator_may_neither_approve_nor_read_the_queue(world):
    held = _post(world, status=POST_STATUS_REVIEWING)
    _refused(_send(world, {'type': 'Accept', 'object': held.ap_id}), 422, 'unknown object')
    _refused(_get(world, f"{world['me'].public_url()}/review"), 403, 'You may not approve posts')
    published = _post(world)
    _refused(_send(world, {'type': 'Accept', 'object': published.ap_id}, 'admin'), 422, 'unknown object')
    db.session.refresh(held)
    assert held.status == POST_STATUS_REVIEWING


# M7: reports

def test_a_moderator_reads_the_open_reports_without_the_reporter(world):
    post = _post(world)
    reply = _comment(world, post)
    about_post = _report(world, suspect_post_id=post.id, suspect_user_id=world['other'].id)
    about_reply = _report(world, REPORT_TYPE_REPLY, suspect_post_id=post.id, suspect_post_reply_id=reply.id)
    about_person = _report(world, REPORT_TYPE_USER, suspect_user_id=world['other'].id)
    _report(world, status=REPORT_STATE_RESOLVED, suspect_post_id=post.id)
    _report(world, community='elsewhere', suspect_post_id=post.id)
    address = f"{world['me'].public_url()}/communities/{world['community'].id}/reports"
    assert _get(world, address).get_json()['first'] == f'{address}?page=true'
    items = _get(world, f'{address}?page=true').get_json()['orderedItems']
    assert [item['id'] for item in items] == [_report_url(world, row) for row in (about_person, about_reply, about_post)]
    assert (items[0]['object'], items[0]['reportKind']) == (world['other'].public_url(), 'person')
    assert (items[1]['object'], items[1]['inReplyTo'], items[1]['reportKind']) == (reply.ap_id, post.ap_id, 'comment')
    assert (items[2]['object'], items[2]['summary'], items[2]['content']) == (post.ap_id, 'Spam', 'Selling things')
    assert all('actor' not in item and world['member'].public_url() not in json.dumps(item) for item in items)


def test_the_reports_read_pages_and_is_refused_to_a_member(world, monkeypatch):
    monkeypatch.setattr(ap_routes, 'OUTBOX_PAGE_SIZE', 1)
    older, newer = _report(world), _report(world)
    address = f"{world['me'].public_url()}/communities/{world['community'].id}/reports"
    page = _get(world, f'{address}?page=true').get_json()
    assert [item['id'] for item in page['orderedItems']] == [_report_url(world, newer)]
    page = _get(world, page['next']).get_json()
    assert [item['id'] for item in page['orderedItems']] == [_report_url(world, older)] and 'next' not in page
    assert _get(world, f"/u/{world['member'].user_name}/communities/{world['community'].id}/reports",
                'member').status_code == 404


def test_accept_resolves_with_a_note_and_the_others_tick(world):
    post = _post(world)
    report, sibling = _report(world, suspect_post_id=post.id), _report(world, suspect_post_id=post.id)
    _ok(_send(world, {'type': 'Accept', 'object': _report_url(world, report), 'content': 'Removed it',
                      'alsoResolveOthers': True}))
    db.session.refresh(report)
    db.session.refresh(sibling)
    assert (report.status, sibling.status) == (REPORT_STATE_RESOLVED, REPORT_STATE_RESOLVED)
    assert ModLog.query.filter_by(action='resolve_report').one().reason == 'Removed it'


def test_reject_ignores_and_flag_escalates(world):
    ignored, escalated = _report(world), _report(world)
    _ok(_send(world, {'type': 'Reject', 'object': _report_url(world, ignored)}))
    db.session.refresh(ignored)
    assert ignored.status == REPORT_STATE_DISCARDED
    _refused(_send(world, {'type': 'Flag', 'object': _report_url(world, escalated)}), 422,
             'Give the reason for the admins in content')
    _ok(_send(world, {'type': 'Flag', 'object': _report_url(world, escalated), 'content': 'Needs an admin'}))
    db.session.refresh(escalated)
    assert (escalated.status, escalated.description) == (REPORT_STATE_ESCALATED, 'Selling things\n\nNeeds an admin')
    assert Notification.query.filter_by(notif_type=NOTIF_REPORT_ESCALATION, author_id=world['me'].id).count() == 1


def test_a_report_act_is_refused_on_a_closed_another_communitys_or_unknown_report(world):
    closed = _report(world, status=REPORT_STATE_RESOLVED)
    theirs = _report(world, community='elsewhere')
    for report in (closed, theirs):
        _refused(_send(world, {'type': 'Accept', 'object': _report_url(world, report)}), 422, 'unknown object')
    _refused(_send(world, {'type': 'Reject', 'object': f"{world['me'].public_url()}/reports/9999999999"}), 422,
             'unknown object')
    _refused(_send(world, {'type': 'Reject', 'object': world['other'].public_url()}), 422, 'unsupported activity')
    assert db.session.get(Report, theirs.id).status == REPORT_STATE_NEW


def test_a_report_about_the_moderator_is_not_theirs_to_close(world):
    about_me = _report(world, REPORT_TYPE_USER, suspect_user_id=world['me'].id)
    for kind in ('Accept', 'Reject', 'Flag'):
        _refused(_send(world, {'type': kind, 'object': _report_url(world, about_me), 'content': 'Not me'}), 403,
                 'A report about yourself is for someone else to handle')
    assert db.session.get(Report, about_me.id).status == REPORT_STATE_NEW


def test_a_resolve_note_is_limited_and_the_tick_is_a_boolean(world):
    report = _report(world)
    _refused(_send(world, {'type': 'Accept', 'object': _report_url(world, report), 'content': 'x' * 256}), 422,
             'The note is over 255 characters')
    _refused(_send(world, {'type': 'Accept', 'object': _report_url(world, report), 'alsoResolveOthers': 1}), 422,
             'alsoResolveOthers is not true or false')


# M9: scopes

def test_working_reports_takes_write_reports_and_a_ban_write_blocks(world):
    report = _report(world)
    statuses, _refresh = tokens.issue_token(world['app'], world['me'], 'read write:statuses')
    for body in ({'type': 'Accept', 'object': _report_url(world, report)},
                 {'type': 'Reject', 'object': _report_url(world, report)},
                 {'type': 'Block', 'object': world['other'].public_url(), 'target': world['community'].public_url(),
                  'summary': 'x'}):
        response = _send(world, body, token=statuses)
        assert response.status_code == 403 and 'insufficient_scope' in response.headers['WWW-Authenticate']
    reports, _refresh = tokens.issue_token(world['app'], world['me'], 'write:reports')
    _ok(_send(world, {'type': 'Accept', 'object': _report_url(world, report)}, token=reports))


def test_a_person_who_never_joined_is_banned_listed_without_an_end_and_unbanned(world):
    stranger = make_user(None, 'mod31stranger', local=True)
    stranger.ap_profile_id = f'{BASE}/u/{stranger.user_name}'
    db.session.commit()
    world['stranger'] = stranger
    banned = _ok(_send(world, {'type': 'Block', 'object': {'id': stranger.public_url()},
                               'target': {'id': world['community'].public_url()}, 'summary': 'Spamming'}))
    assert 'endTime' not in banned
    listed = _get(world, f"{world['me'].public_url()}/communities/{world['community'].id}/bans").get_json()
    assert [(item['object']['id'], 'endTime' in item) for item in listed['orderedItems']] == \
        [(stranger.public_url(), False)]
    _ok(_send(world, {'type': 'Undo', 'object': banned['id']}))
    assert CommunityBan.query.filter_by(user_id=stranger.id).count() == 0
    assert CommunityMember.query.filter_by(user_id=stranger.id).count() == 0


def test_a_pin_takes_the_featured_address_stored_from_the_communitys_actor(world):
    post = _post(world)
    world['community'].ap_featured_url = 'https://test.piefed.local/c/modded31/collections/featured'
    world['community'].ap_profile_id = None
    db.session.commit()
    _ok(_send(world, {'type': 'Add', 'object': post.ap_id, 'target': world['community'].ap_featured_url}))
    db.session.refresh(post)
    assert post.sticky


@pytest.mark.parametrize('path', ['/communities/{id}/reports', '/communities/{id}/bans', '/review'])
def test_the_moderation_reads_redirect_a_browser_and_refuse_a_stranger(world, path):
    address = f"/u/{world['me'].user_name}" + path.format(id=world['community'].id)
    assert world['client'].get(address).status_code == 302
    assert world['client'].get(address, headers={'Accept': AS}).status_code == 401


def test_content_hidden_under_another_marker_is_not_restored(world):
    post = _post(world)
    post.deleted, post.deleted_by = True, -2
    reply = _comment(world, _post(world))
    reply.deleted, reply.deleted_by = True, -1
    db.session.commit()
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': post.ap_id}}), 422, 'unknown object')
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Delete', 'object': reply.ap_id}}))
    db.session.refresh(post)
    db.session.refresh(reply)
    assert post.deleted and not reply.deleted


def test_a_ban_that_removes_content_also_takes_write_statuses(world):
    blocks, _refresh = tokens.issue_token(world['app'], world['me'], 'write:blocks')
    response = _send(
        world, {'type': 'Block', 'object': world['other'].public_url(), 'target': world['community'].public_url(),
                'summary': 'Spamming', 'removeComments': True}, token=blocks)
    assert response.status_code == 403 and 'write:statuses' in response.headers['WWW-Authenticate']
    assert CommunityBan.query.filter_by(community_id=world['community'].id).count() == 0
    _ok(_send(world, {'type': 'Block', 'object': world['other'].public_url(),
                      'target': world['community'].public_url(), 'summary': 'Spamming'}, token=blocks))


def test_a_ban_that_removes_content_leaves_what_is_deleted_already(world):
    own = _post(world, deleted=True, deleted_by=world['other'].id)
    hidden = _post(world, deleted=True, deleted_by=-2)
    reply = _comment(world, _post(world, deleted=True, deleted_by=world['other'].id))
    reply.deleted, reply.deleted_by = True, world['other'].id
    db.session.commit()
    _ok(_ban(world, removePosts=True, removeComments=True))
    assert world['deleted'] == []
    assert [(own.deleted_by, hidden.deleted_by, reply.deleted_by)] == [(world['other'].id, -2, world['other'].id)]


def test_an_escalation_keeps_the_reporters_words_within_the_column():
    plain = Report(description='')
    assert escalation_reason(plain, 'x' * 300) == 'x' * 256
    described = Report(description='Selling things')
    assert escalation_reason(described, 'y' * 300) == ('Selling things\n\n' + 'y' * 300)[:256]


def test_a_report_about_the_communitys_owner_may_go_to_the_admins(world):
    owner_report = _report(world, REPORT_TYPE_USER, suspect_user_id=world['other'].id)
    assert escalation_refusal(world['me'], owner_report) is None
