"""Community moderation authority (app/community/routes.py): who may ban, unban, promote and demote, what an
instance-banned moderator can still do, and what a ban deletes. A member's own block of a community is here as well.

`community_world` has one community with `moderator` (also its owner), `second` (a plain moderator) and `member`.
`moderator_client` is signed in as `moderator`.
"""
import re
from unittest.mock import patch

import pytest

from app import db
from app.permissions import user_access
from app.models import (Community, CommunityBan, CommunityBlock,
                        CommunityMember, User)
from tests.factories import (staff_role, make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made if it is missing. make_instance always inserts, and domains are unique."""
    from app.models import Instance

    existing = Instance.query.filter_by(domain=domain).first()
    if existing is not None:
        return existing
    return make_instance(domain, software=software)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid token, with its raw half put into the client's session. login_required checks it on every POST, whatever
    WTF_CSRF_ENABLED says.
    """
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def url(app, endpoint, **values):
    from flask import url_for

    with app.test_request_context():
        return url_for(endpoint, **values)


@pytest.fixture
def community_world(app, db_session):
    """One community, its owner, a second moderator and an ordinary member. User 1, an admin, is made first."""
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # user 1 is an admin
    moderator = make_user(local, 'themod', local=True)
    second = make_user(local, 'secondmod', local=True)
    member = make_user(local, 'member', local=True)
    community = make_community('general')
    db.session.commit()

    owner_membership = make_community_member(moderator, community, is_moderator=True)
    owner_membership.is_owner = True
    make_community_member(second, community, is_moderator=True)
    make_community_member(member, community)
    db.session.commit()

    return community, moderator, second, member


@pytest.fixture
def moderator_client(app, community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, moderator)
    return client, csrf(app, client)


def _ban(community, user, by, flag_membership=True):
    """Ban `user` from `community`. `flag_membership=False` leaves their CommunityMember row alone, for a banned person
    who has to stay a moderator: `Community.moderators()` leaves out memberships flagged `is_banned`.
    """
    row = CommunityBan(community_id=community.id, user_id=user.id,
                       banned_by=by.id, reason='spam')
    db.session.add(row)
    if flag_membership:
        membership = CommunityMember.query.filter_by(community_id=community.id,
                                                     user_id=user.id).first()
        if membership:
            membership.is_banned = True
    db.session.commit()
    return row


# The tables this blueprint writes, compared by content because its routes update as much as they insert. `user` is left
# out, because every request sets the visitor's last_seen.
_WATCHED_TABLES = (
    'community', 'community_member', 'community_ban', 'community_block',
    'community_wiki_page', 'community_wiki_page_revision', 'community_flair',
    'community_flair_block', 'community_join_request', 'report', 'modlog',
    'post', 'post_reply', 'post_flair', 'notification', 'rss_feed',
)


def _state_fingerprint():
    """Every row of every table this blueprint can write, as comparable text."""
    from sqlalchemy import inspect as sa_inspect, text

    fingerprint = {}
    existing = set(sa_inspect(db.engine).get_table_names())
    for table in _WATCHED_TABLES:
        if table not in existing:
            continue
        rows = db.session.execute(
            text(f'SELECT * FROM "{table}" ORDER BY 1')).mappings().all()
        fingerprint[table] = [tuple(sorted((k, str(v)) for k, v in row.items()))
                              for row in rows]
    return fingerprint


def _is_banned(community, user):
    return CommunityBan.query.filter_by(community_id=community.id,
                                        user_id=user.id).first() is not None


def _is_owner(community, user):
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=user.id).first()
    return bool(membership and membership.is_owner)


def test_an_unban_cannot_be_driven_by_a_bare_get(app, community_world,
                                                 moderator_client):
    """login_required checks the CSRF token only on a POST. With a GET, an `<img>` on any page could make a moderator
    unban somebody.
    """
    community, moderator, second, member = community_world
    client, token = moderator_client
    _ban(community, member, moderator)

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=member.id)
    with patch('app.shared.community_bans.task_selector'):
        response = client.get(target)

    assert response.status_code == 405, 'the unban still answers a GET'
    assert _is_banned(community, member), 'a bare GET removed the ban'


def test_a_post_without_a_csrf_token_is_refused(app, community_world,
                                                moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client
    _ban(community, member, moderator)

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=member.id)
    with patch('app.shared.community_bans.task_selector'):
        response = client.post(target, data={})

    assert response.status_code == 400
    assert _is_banned(community, member)


def test_a_moderator_can_unban(app, community_world, moderator_client):
    """The CommunityBan row and the membership's flag both have to go. The flag is what keeps the community out of the
    person's feed.
    """
    community, moderator, second, member = community_world
    client, token = moderator_client
    _ban(community, member, moderator)

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=member.id)
    with patch('app.shared.community_bans.task_selector') as task:
        response = client.post(target, data={'csrf_token': token})

    assert response.status_code == 302
    assert not _is_banned(community, member)
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=member.id).first()
    assert membership.is_banned is False
    assert task.call_args.args == ('unban_from_community',)


def test_an_unban_notifies_a_local_user(app, community_world, moderator_client):
    """A remote user learns of it from the federated activity instead."""
    from app.models import Notification

    community, moderator, second, member = community_world
    client, token = moderator_client
    _ban(community, member, moderator)
    before = member.unread_notifications or 0

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=member.id)
    with patch('app.shared.community_bans.task_selector'):
        client.post(target, data={'csrf_token': token})

    db.session.expire_all()
    notification = Notification.query.filter_by(user_id=member.id).one()
    assert 'un-banned' in notification.title
    assert db.session.get(User, member.id).unread_notifications == before + 1


def test_an_unban_of_a_remote_user_creates_no_local_notification(
        app, community_world, moderator_client):
    from app.models import Notification

    community, moderator, second, member = community_world
    client, token = moderator_client
    remote = make_user(instance('remote.example', 'lemmy'), 'theirs', local=False)
    db.session.commit()
    make_community_member(remote, community)
    _ban(community, remote, moderator)

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=remote.id)
    with patch('app.shared.community_bans.task_selector'):
        client.post(target, data={'csrf_token': token})

    assert Notification.query.filter_by(user_id=remote.id).count() == 0


def test_unbanning_someone_who_is_not_banned_is_harmless(
        app, community_world, moderator_client):
    """The list with the button on it may be out of date."""
    community, moderator, second, member = community_world
    client, token = moderator_client

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=member.id)
    with patch('app.shared.community_bans.task_selector'):
        response = client.post(target, data={'csrf_token': token})

    assert response.status_code == 302
    assert CommunityBan.query.filter_by(community_id=community.id, user_id=member.id).count() == 0
    membership = CommunityMember.query.filter_by(community_id=community.id, user_id=member.id).one()
    assert membership.is_banned is False


def test_a_moderator_cannot_be_unbanned_through_this_route(
        app, community_world, moderator_client):
    """One moderator may not act on another."""
    community, moderator, second, member = community_world
    client, token = moderator_client
    _ban(community, second, moderator, flag_membership=False)

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=second.id)
    response = client.post(target, data={'csrf_token': token})

    assert response.status_code == 403
    assert _is_banned(community, second)


def test_an_ordinary_member_cannot_unban(app, community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)
    _ban(community, member, moderator)

    target = url(app, 'community.community_unban_user',
                 community_id=community.id, user_id=member.id)
    response = client.post(target, data={'csrf_token': token})

    assert response.status_code == 403
    assert _is_banned(community, member)


@pytest.mark.parametrize('endpoint, extra, target', [
    ('community.community_ban_user',
     {'reason': 'because', 'ban_until': '', 'submit': 'Ban'}, 'member'),
    ('community.community_unban_user', {}, 'banned_member'),
    ('community.community_make_owner', {}, 'second'),
    ('community.community_remove_owner', {}, 'self_standing_down'),
])
def test_a_banned_moderator_cannot_use_its_authority(app, community_world,
                                                     endpoint, extra, target):
    """A ban from the instance must take away the power over other accounts too, and not only posting."""
    community, moderator, second, member = community_world

    # Each case starts from a state the action would change. Otherwise it would pass without the check.
    if target == 'member':
        subject, before = member, lambda: _is_banned(community, member)
    elif target == 'banned_member':
        _ban(community, member, moderator)
        subject, before = member, lambda: not _is_banned(community, member)
    elif target == 'second':
        subject, before = second, lambda: _is_owner(community, second)
    else:
        # A banned owner stands down, the only removal an owner may do. `second` becomes an owner too, or the check on
        # the last owner would refuse it instead.
        membership = CommunityMember.query.filter_by(community_id=community.id,
                                                     user_id=second.id).first()
        membership.is_owner = True
        db.session.commit()
        subject, before = moderator, lambda: not _is_owner(community, moderator)

    assert not before(), 'the row is set up so the action would be a no-op'

    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    with patch('app.community.routes.task_selector'):
        client.post(url(app, endpoint, community_id=community.id,
                        user_id=subject.id),
                    data={'csrf_token': token, **extra})

    assert not before(), f'a banned moderator completed {endpoint}'


def test_a_banned_moderator_cannot_reach_the_subscriber_list(app,
                                                             community_world):
    community, moderator, second, member = community_world
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_moderate_subscribers',
                       actor=community.name))

    assert render.call_args_list == []


def test_no_state_changing_route_answers_a_banned_user(app, community_world):
    """Requests every rule of the community blueprint that changes something, as an instance-banned moderator, and
    compares the tables the blueprint writes before and after. It is there to notice a new route that nobody wrote a
    test for.

    It is a floor and not a proof. A bare POST with a plausible id does nothing on a route that needs a valid form, a
    real slug or an actor it can resolve, so a missing check there does not show.
    tests/test_community_wiki_flair_reports.py covers those one by one.

    Routes that only read, or only change the caller's own relationship to a community, are listed by name, so whoever
    adds a route has to decide which kind it is.
    """
    community, moderator, second, member = community_world
    moderator.banned = True
    db.session.commit()

    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    # routes that only read: a banned user can see all of this while logged out too
    read_only = {
        'community.show_community', 'community.show_community_rss',
        'community.show_community_ical', 'community.community_mod_list',
        'community.community_modlog', 'community.community_wiki_list',
        'community.community_wiki_view', 'community.community_wiki_revisions',
        'community.community_wiki_view_revision', 'community.community_flair',
        'community.community_moderate', 'community.community_moderate_comments',
        'community.community_rss_feeds', 'community.lookup',
        'community.check_url_already_posted', 'community.community_changed',
        'community.community_name_search', 'community.retrieve_metadata_of_url',
        'community.communities', 'community.list_local_communities',
        'community.list_subscribed_communities', 'community.list_not_subscribed_communities',
        'community.community_invite_accept', 'community.get_sidebar',
    }

    # routes that only change the caller's own relationship to a community: refusing these would trap a banned account
    # in a community it can no longer take part in
    self_service = {
        'community.unsubscribe', 'community.community_block',
        'community.community_unblock', 'community.community_leave_all',
        'community.community_notification', 'community.community_my_flair',
        'community.community_membership_manage',
    }

    answered = []
    before = _state_fingerprint()
    for rule in app.url_map.iter_rules():
        if not rule.endpoint.startswith('community.'):
            continue
        if rule.endpoint in read_only or rule.endpoint in self_service:
            continue
        methods = rule.methods - {'HEAD', 'OPTIONS'}
        path = rule.rule
        for argument in rule.arguments:
            replacement = {'community_id': str(community.id),
                           'user_id': str(member.id),
                           'actor': community.name}.get(argument, '1')
            path = path.replace(f'<int:{argument}>', replacement)
            path = path.replace(f'<{argument}>', replacement)
        if '<' in path:
            continue

        method = 'post' if 'POST' in methods else 'get'
        try:
            with patch('app.community.routes.task_selector'):
                with patch('app.community.routes.render_template',
                           return_value='rendered'):
                    getattr(client, method)(
                        path, data={'csrf_token': token})
        except Exception:
            # a route that raises has not quietly done the work
            continue

        # The status says nothing, because these routes redirect both on success and on refusal. What counts is whether
        # anything changed.
        after = _state_fingerprint()
        if after != before:
            changed = sorted(k for k in set(before) | set(after)
                             if before.get(k) != after.get(k))
            answered.append(f'{method.upper()} {path} ({rule.endpoint}) '
                            f'changed {changed}')
        before = after

    assert answered == [], (
        'these state-changing community routes did work for an '
        'instance-banned moderator:\n  ' + '\n  '.join(answered))


def test_a_non_moderator_cannot_make_the_server_fetch_an_actor(app,
                                                               community_world):
    """The find-and-ban form resolves a handle its sender chose, which can fetch from another server. So the
    authorization check has to come before the form.
    """
    community, moderator, second, member = community_world
    nobody = make_user(instance('elsewhere.example'), 'nobody', local=True)
    db.session.commit()
    client = app.test_client()
    login(client, nobody)
    token = csrf(app, client)

    with patch('app.community.routes.find_actor_or_create') as find:
        with patch('app.community.routes.render_template', return_value='rendered'):
            response = client.post(
                url(app, 'community.community_moderate_subscribers',
                    actor=community.name),
                data={'user_name': 'victim@attacker.example',
                      'submit': 'Find and ban', 'csrf_token': token})

    assert response.status_code == 401
    assert find.call_args_list == [], 'a non-moderator drove an outbound fetch'


def test_a_moderator_can_still_find_and_ban(app, community_world,
                                            moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client

    with patch('app.community.routes.find_actor_or_create',
               return_value=member) as find:
        response = client.post(
            url(app, 'community.community_moderate_subscribers',
                actor=community.name),
            data={'user_name': 'member', 'submit': 'Find and ban',
                  'csrf_token': token})

    assert find.call_args.args == ('member',)
    assert response.status_code == 302
    assert f'/{member.id}/ban_user_community' in response.headers['Location']


def test_a_handle_that_resolves_to_nothing_says_so(app, community_world,
                                                   moderator_client):
    """The handle is passed to gettext as a parameter. Formatted into the string first, no translation could match it.
    """
    community, moderator, second, member = community_world
    client, token = moderator_client
    asked = []

    def recording_gettext(message, **params):
        asked.append(message)
        return message % params if params else message

    with patch('app.community.routes.find_actor_or_create', return_value=None):
        with patch('app.community.routes.flash') as flashed, \
                patch('app.community.routes._', side_effect=recording_gettext):
            response = client.post(
                url(app, 'community.community_moderate_subscribers',
                    actor=community.name),
                data={'user_name': 'nobody@nowhere.example',
                      'submit': 'Find and ban', 'csrf_token': token})

    assert 'User: %(name)s unable to be found' in asked
    assert flashed.call_args.args[0] == 'User: nobody@nowhere.example unable to be found'
    assert response.status_code == 302


def test_the_subscriber_list_shows_members_and_hides_the_banned(
        app, community_world, moderator_client):
    """Moderators act from this list. Banned members are listed separately, and deleted accounts not at all."""
    community, moderator, second, member = community_world
    client, token = moderator_client
    gone = make_user(instance(), 'gone', local=True)
    gone.deleted = True
    db.session.commit()
    make_community_member(gone, community)
    _ban(community, member, moderator)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_moderate_subscribers',
                       actor=community.name))

    kwargs = render.call_args.kwargs
    listed = {row[0].user_name for row in kwargs['subscribers']}
    assert 'member' not in listed, 'a banned member is still in the subscriber list'
    assert 'gone' not in listed, 'a deleted account is in the subscriber list'
    assert 'secondmod' in listed


def test_an_ordinary_member_cannot_read_the_subscriber_list(app,
                                                            community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_moderate_subscribers',
                                  actor=community.name))

    assert response.status_code == 401
    assert render.call_args_list == []


def test_staff_can_read_the_subscriber_list(app, community_world):
    """Staff who moderate nothing here may see it, as on the other moderation routes."""
    community, moderator, second, member = community_world
    staffer = _staff()
    client = app.test_client()
    login(client, staffer)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_moderate_subscribers',
                                  actor=community.name))

    assert response.status_code == 200
    assert render.call_args_list != []


def test_an_owner_can_promote_a_moderator(app, community_world, moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client

    response = client.post(url(app, 'community.community_make_owner',
                               community_id=community.id, user_id=second.id),
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert _is_owner(community, second)


def test_a_non_moderator_cannot_be_promoted_to_owner(app, community_world,
                                                     moderator_client):
    """Only a moderator can be made an owner."""
    community, moderator, second, member = community_world
    client, token = moderator_client

    response = client.post(url(app, 'community.community_make_owner',
                               community_id=community.id, user_id=member.id),
                           data={'csrf_token': token})

    assert response.status_code == 401
    assert not _is_owner(community, member)


def test_an_ordinary_moderator_cannot_promote(app, community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, second)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_make_owner',
                               community_id=community.id, user_id=second.id),
                           data={'csrf_token': token})

    assert response.status_code == 401
    assert not _is_owner(community, second)


def _staff(name='staffer'):
    """A user with the Staff role, which holds `moderate all communities`."""
    from app.models import Role, role_grant

    user = make_user(instance(), name, local=True)
    db.session.commit()
    role = Role.query.filter_by(name='Staff').first()
    if role is None:
        role = staff_role()
        db.session.add(role)
        db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    assert user_access('moderate all communities', user.id)
    return user


def test_staff_can_promote_without_being_a_moderator(app, community_world):
    """Staff can repair a community whose owners have gone."""
    community, moderator, second, member = community_world
    staffer = _staff()
    client = app.test_client()
    login(client, staffer)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_make_owner',
                               community_id=community.id, user_id=second.id),
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert _is_owner(community, second)


def test_an_owner_can_stand_down(app, community_world, moderator_client):
    """An owner can only be removed by themselves or by staff."""
    community, moderator, second, member = community_world
    client, token = moderator_client
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=second.id).first()
    membership.is_owner = True
    db.session.commit()

    response = client.post(url(app, 'community.community_remove_owner',
                               community_id=community.id, user_id=moderator.id),
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert not _is_owner(community, moderator)


def test_the_last_owner_cannot_stand_down(app, community_world,
                                          moderator_client):
    """A community with no owner could only be administered by the instance's staff."""
    community, moderator, second, member = community_world
    client, token = moderator_client

    with patch('app.community.routes.flash') as flashed:
        response = client.post(url(app, 'community.community_remove_owner',
                                   community_id=community.id,
                                   user_id=moderator.id),
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert _is_owner(community, moderator), 'the last owner removed themselves'
    assert 'one or more owners' in flashed.call_args.args[0]


def test_an_owner_cannot_remove_another_owner(app, community_world,
                                              moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=second.id).first()
    membership.is_owner = True
    db.session.commit()

    response = client.post(url(app, 'community.community_remove_owner',
                               community_id=community.id, user_id=second.id),
                           data={'csrf_token': token})

    assert response.status_code == 401
    assert _is_owner(community, second)


def test_staff_can_remove_an_owner(app, community_world):
    community, moderator, second, member = community_world
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=second.id).first()
    membership.is_owner = True
    db.session.commit()
    staffer = _staff()
    client = app.test_client()
    login(client, staffer)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_remove_owner',
                               community_id=community.id, user_id=second.id),
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert not _is_owner(community, second)


@pytest.mark.parametrize('endpoint', ['community.community_make_owner',
                                      'community.community_remove_owner'])
def test_the_ownership_routes_are_404_for_things_that_do_not_exist(
        app, community_world, moderator_client, endpoint):
    community, moderator, second, member = community_world
    client, token = moderator_client

    missing_community = client.post(
        url(app, endpoint, community_id=999999, user_id=member.id),
        data={'csrf_token': token})
    missing_user = client.post(
        url(app, endpoint, community_id=community.id, user_id=999999),
        data={'csrf_token': token})

    assert missing_community.status_code == 404
    assert missing_user.status_code == 404


def test_a_moderator_can_ban_a_member(app, community_world, moderator_client):
    """Two rows again: the CommunityBan, and the membership's `is_banned`, which keeps the community out of the
    person's home feed.
    """
    community, moderator, second, member = community_world
    client, token = moderator_client

    with patch('app.shared.community_bans.task_selector') as task:
        with patch('app.community.routes.render_template', return_value='rendered'):
            response = client.post(
                url(app, 'community.community_ban_user',
                    community_id=community.id, user_id=member.id),
                data={'reason': 'spamming', 'ban_until': '', 'submit': 'Ban',
                      'csrf_token': token})

    assert response.status_code == 302
    ban = CommunityBan.query.filter_by(community_id=community.id,
                                       user_id=member.id).one()
    assert ban.reason == 'spamming'
    assert ban.banned_by == moderator.id
    assert ban.ban_until is None
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=member.id).first()
    assert membership.is_banned is True
    assert task.call_args.args == ('ban_from_community',)


def test_a_ban_until_a_future_date_is_stored(app, community_world,
                                             moderator_client):
    from datetime import timedelta

    from app.models import utcnow

    community, moderator, second, member = community_world
    client, token = moderator_client
    expiry = (utcnow() + timedelta(days=30)).date()

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_ban_user',
                            community_id=community.id, user_id=member.id),
                        data={'reason': 'spamming', 'ban_until': expiry.isoformat(),
                              'submit': 'Ban', 'csrf_token': token})

    stored = CommunityBan.query.filter_by(user_id=member.id).one().ban_until
    assert (stored.date() if hasattr(stored, 'date') else stored) == expiry


def test_a_ban_until_a_past_date_is_ignored(app, community_world,
                                            moderator_client):
    """The ban would expire as soon as it was made, which would look like a ban that does not work."""
    from datetime import timedelta

    from app.models import utcnow

    community, moderator, second, member = community_world
    client, token = moderator_client
    expiry = (utcnow() - timedelta(days=1)).date()

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_ban_user',
                            community_id=community.id, user_id=member.id),
                        data={'reason': 'spamming', 'ban_until': expiry.isoformat(),
                              'submit': 'Ban', 'csrf_token': token})

    assert CommunityBan.query.filter_by(user_id=member.id).one().ban_until is None


def test_banning_someone_already_banned_does_not_add_a_second_row(
        app, community_world, moderator_client):
    """Two moderators may act on the same report, and an unban removes only one row."""
    community, moderator, second, member = community_world
    client, token = moderator_client
    _ban(community, member, moderator)

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_ban_user',
                            community_id=community.id, user_id=member.id),
                        data={'reason': 'again', 'ban_until': '',
                              'submit': 'Ban', 'csrf_token': token})

    assert CommunityBan.query.filter_by(community_id=community.id,
                                        user_id=member.id).count() == 1


def test_a_moderator_cannot_be_banned_through_this_route(app, community_world,
                                                         moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client

    response = client.post(url(app, 'community.community_ban_user',
                               community_id=community.id, user_id=second.id),
                           data={'reason': 'x', 'ban_until': '',
                                 'submit': 'Ban', 'csrf_token': token})

    assert response.status_code == 403
    assert not _is_banned(community, second)


def test_the_ban_form_renders_for_a_moderator(app, community_world,
                                              moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_ban_user',
                                  community_id=community.id, user_id=member.id))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


def test_an_ordinary_member_cannot_ban(app, community_world):
    """The target is another ordinary member. A moderator would be refused as a target, whoever asked, and the check on
    the caller would not be tested.
    """
    community, moderator, second, member = community_world
    bystander = make_user(instance(), 'bystander', local=True)
    db.session.commit()
    make_community_member(bystander, community)

    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_ban_user',
                               community_id=community.id,
                               user_id=bystander.id),
                           data={'reason': 'x', 'ban_until': '',
                                 'submit': 'Ban', 'csrf_token': token})

    assert response.status_code == 403
    assert not _is_banned(community, bystander)


def test_an_ordinary_member_cannot_ban_a_moderator_either(app, community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_ban_user',
                               community_id=community.id, user_id=second.id),
                           data={'reason': 'x', 'ban_until': '',
                                 'submit': 'Ban', 'csrf_token': token})

    assert response.status_code == 403
    assert not _is_banned(community, second)


def test_staff_cannot_remove_ownership_from_someone_who_is_not_an_owner(
        app, community_world):
    """Going ahead would only clear a flag that is already clear, so the status is the one thing that shows the
    refusal.
    """
    community, moderator, second, member = community_world
    # a second owner, so that the refusal cannot come from the check on the last one
    third = make_user(instance(), 'thirdowner', local=True)
    db.session.commit()
    membership = make_community_member(third, community, is_moderator=True)
    membership.is_owner = True
    db.session.commit()

    staffer = _staff()
    client = app.test_client()
    login(client, staffer)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_remove_owner',
                               community_id=community.id, user_id=second.id),
                           data={'csrf_token': token})

    assert response.status_code == 401
    assert not _is_owner(community, second)


def test_blocking_a_community_hides_it(app, community_world):
    """A block is about the member's own feed and is no moderation, so a banned account may still do it."""
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_block',
                               community_id=community.id),
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert CommunityBlock.query.filter_by(user_id=member.id,
                                          community_id=community.id).count() == 1


def test_blocking_twice_does_not_add_a_second_row(app, community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)
    db.session.add(CommunityBlock(user_id=member.id, community_id=community.id))
    db.session.commit()

    client.post(url(app, 'community.community_block', community_id=community.id),
                data={'csrf_token': token})

    assert CommunityBlock.query.filter_by(user_id=member.id,
                                          community_id=community.id).count() == 1


def test_blocking_from_a_post_page_redirects_the_htmx_caller(app,
                                                             community_world):
    """Despite its name, the request comes from the home page (`HX-Current-Url: /`), and the reader is sent there
    again.
    """
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(
        url(app, 'community.community_block', community_id=community.id),
        data={'csrf_token': token},
        headers={'HX-Request': 'true', 'HX-Current-Url': '/'})

    assert response.headers['HX-Redirect'] == url(app, 'main.index')


def test_blocking_a_community_that_does_not_exist_is_a_404(app,
                                                           community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_block',
                               community_id=999999),
                           data={'csrf_token': token})

    assert response.status_code == 404


def _post_and_reply(author, community, marker):
    """A post and a reply to it by `author` in `community`. `marker` keeps the ids apart."""
    from app.models import Post, PostReply

    post = Post(user_id=author.id, community_id=community.id, title=f'post {marker}',
                ap_id=f'https://test.piefed.local/post/{marker}')
    db.session.add(post)
    db.session.commit()
    reply = PostReply(user_id=author.id, post_id=post.id, community_id=community.id,
                      body=f'reply {marker}',
                      ap_id=f'https://test.piefed.local/comment/{marker}')
    db.session.add(reply)
    db.session.commit()
    return post, reply


def test_deleting_a_banned_users_replies_stays_in_this_community(
        app, community_world, moderator_client):
    """The member has replied in two communities. A query that fails to join the replies to their posts would match
    both, and a moderator of one community could then delete somebody's replies everywhere.
    """
    community, moderator, second, member = community_world
    elsewhere = make_community('elsewhere')
    db.session.commit()
    _post, here_reply = _post_and_reply(member, community, 'here')
    _post, other_reply = _post_and_reply(member, elsewhere, 'elsewhere')

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.shared.community_bans.delete_post_reply_from_community') as delete:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client, token = moderator_client
                client.post(url(app, 'community.community_ban_user',
                                community_id=community.id, user_id=member.id),
                            data={'reason': 'spam', 'ban_until': '',
                                  'delete_post_replies': 'y', 'submit': 'Ban',
                                  'csrf_token': token})

    deleted = [call.args[0] for call in delete.call_args_list]
    assert deleted == [here_reply.id], (
        'a ban in one community deleted replies from another')


def test_deleting_a_banned_users_posts_stays_in_this_community(
        app, community_world, moderator_client):
    community, moderator, second, member = community_world
    elsewhere = make_community('elsewhere')
    db.session.commit()
    here_post, _reply = _post_and_reply(member, community, 'here')
    other_post, _reply = _post_and_reply(member, elsewhere, 'elsewhere')

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.shared.community_bans.delete_post_from_community') as delete:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client, token = moderator_client
                client.post(url(app, 'community.community_ban_user',
                                community_id=community.id, user_id=member.id),
                            data={'reason': 'spam', 'ban_until': '',
                                  'delete_posts': 'y', 'submit': 'Ban',
                                  'csrf_token': token})

    assert [call.args[0] for call in delete.call_args_list] == [here_post.id]


def test_a_ban_that_deletes_nothing_leaves_the_content_alone(
        app, community_world, moderator_client):
    community, moderator, second, member = community_world
    post, reply = _post_and_reply(member, community, 'here')

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.shared.community_bans.delete_post_from_community') as delete_post:
            with patch('app.shared.community_bans.delete_post_reply_from_community') as delete_reply:
                with patch('app.community.routes.render_template', return_value='rendered'):
                    client, token = moderator_client
                    client.post(url(app, 'community.community_ban_user',
                                    community_id=community.id, user_id=member.id),
                                data={'reason': 'spam', 'ban_until': '',
                                      'submit': 'Ban', 'csrf_token': token})

    assert delete_post.call_args_list == []
    assert delete_reply.call_args_list == []


def test_deleting_when_there_is_nothing_to_delete_says_nothing(
        app, community_world, moderator_client):
    """A moderator who ticks the boxes for somebody with no content must not be told that content was deleted."""
    community, moderator, second, member = community_world

    with patch('app.shared.community_bans.task_selector'):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client, token = moderator_client
                client.post(url(app, 'community.community_ban_user',
                                community_id=community.id, user_id=member.id),
                            data={'reason': 'spam', 'ban_until': '',
                                  'delete_posts': 'y', 'delete_post_replies': 'y',
                                  'submit': 'Ban', 'csrf_token': token})

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'has been banned' in messages
    assert 'have been deleted' not in messages


def _subscribers(app, client, community, query=''):
    """What the subscriber page gives its template."""
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_moderate_subscribers',
                       actor=community.name) + (f'?{query}' if query else ''))
    return render.call_args.kwargs


def test_the_subscriber_search_matches_a_user_name(app, community_world,
                                                   moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client

    listed = {row[0].user_name for row in
              _subscribers(app, client, community, 'search=second')['subscribers']}

    assert listed == {'secondmod'}


@pytest.mark.parametrize('sort_by, first', [
    ('joined DESC', 'member'),
    ('joined ASC', 'themod'),
    ('last_seen DESC', 'member'),
    ('last_seen ASC', 'themod'),
    ('local_remote DESC', None),
    ('local_remote ASC', None),
    ('user_name', None),
])
def test_each_subscriber_sort_orders_the_list(app, community_world,
                                              moderator_client, sort_by, first):
    """`first` is None where the order is not fixed. An unknown sort falls back to last_seen."""
    from datetime import timedelta

    from app.models import utcnow

    community, moderator, second, member = community_world
    client, token = moderator_client
    for offset, user in enumerate((moderator, second, member)):
        user.last_seen = utcnow() - timedelta(days=10 - offset)
    db.session.commit()

    kwargs = _subscribers(app, client, community, f'sort_by={sort_by}')
    names = [row[0].user_name for row in kwargs['subscribers']]

    assert set(names) == {'themod', 'secondmod', 'member'}
    if first is not None:
        assert names[0] == first


def test_the_sort_button_redirects_and_keeps_the_search(app, community_world,
                                                        moderator_client):
    """The button becomes a URL that can be bookmarked."""
    community, moderator, second, member = community_world
    client, token = moderator_client

    response = client.get(url(app, 'community.community_moderate_subscribers',
                              actor=community.name)
                          + '?sort_by_btn=joined DESC&search=mod&page=2')

    assert response.status_code == 302
    location = response.headers['Location']
    assert 'sort_by=joined' in location
    assert 'search=mod' in location


def test_blocking_from_a_post_in_another_community_stays_put(app,
                                                             community_world):
    """The post being read is still visible."""
    from app.models import Post

    community, moderator, second, member = community_world
    elsewhere = make_community('elsewhere')
    db.session.commit()
    post = Post(user_id=member.id, community_id=elsewhere.id, title='over there',
                ap_id='https://test.piefed.local/post/overthere')
    db.session.add(post)
    db.session.commit()

    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(
        url(app, 'community.community_block', community_id=community.id)
        + f'?post_id={post.id}',
        data={'csrf_token': token},
        headers={'HX-Request': 'true',
                 'HX-Current-Url': f'/post/{post.id}'})

    assert response.headers['HX-Redirect'] == f'/post/{post.id}'


def test_blocking_from_a_post_in_the_same_community_does_not_redirect_there(
        app, community_world):
    """That would show the reader what they just asked to hide."""
    from app.models import Post

    community, moderator, second, member = community_world
    post = Post(user_id=member.id, community_id=community.id, title='right here',
                ap_id='https://test.piefed.local/post/righthere')
    db.session.add(post)
    db.session.commit()

    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(
        url(app, 'community.community_block', community_id=community.id)
        + f'?post_id={post.id}',
        data={'csrf_token': token},
        headers={'HX-Request': 'true',
                 'HX-Current-Url': f'/post/{post.id}'})

    assert 'HX-Redirect' not in response.headers


def test_blocking_from_a_post_page_with_no_post_id_does_not_redirect(
        app, community_world):
    community, moderator, second, member = community_world
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)

    response = client.post(
        url(app, 'community.community_block', community_id=community.id),
        data={'csrf_token': token},
        headers={'HX-Request': 'true', 'HX-Current-Url': '/post/999'})

    assert 'HX-Redirect' not in response.headers


def test_banning_a_remote_user_creates_no_local_notification(app,
                                                             community_world,
                                                             moderator_client):
    """A remote account has no notifications page here, and learns of the ban from the federated activity."""
    from app.models import Notification

    community, moderator, second, member = community_world
    client, token = moderator_client
    remote = make_user(instance('remote.example', 'lemmy'), 'theirs', local=False)
    db.session.commit()
    make_community_member(remote, community)

    with patch('app.shared.community_bans.task_selector') as task:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_ban_user',
                            community_id=community.id, user_id=remote.id),
                        data={'reason': 'spam', 'ban_until': '', 'submit': 'Ban',
                              'csrf_token': token})

    assert _is_banned(community, remote)
    assert Notification.query.filter_by(user_id=remote.id).count() == 0
    assert task.call_args.args == ('ban_from_community',)


def test_an_unknown_community_is_a_404(app, community_world, moderator_client):
    community, moderator, second, member = community_world
    client, token = moderator_client

    response = client.get(url(app, 'community.community_moderate_subscribers',
                              actor='no-such-community'))

    assert response.status_code == 404
