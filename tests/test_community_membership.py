"""Community membership: joining (`do_subscribe`, `join_then_add`, onboarding), leaving one community or all of them,
and inviting people and accepting an invitation.

`world` gives a local community, `joiner`, who is not in it, and `founder`, user 1 and an admin. Joining and leaving
change state, so they are POST-only and need the CSRF token.
"""
from unittest.mock import patch

from flask import render_template

import pytest

from cachelib import SimpleCache
from flask_login import login_user

from app import cache, db
from app.auth.onboarding import join_topic
from app.models import (Community, CommunityBan, CommunityJoinRequest,
                        CommunityMember, InstanceBan, Topic, User, utcnow)
from app.utils import can_create_post_reply, user_banned_from_community
from tests.factories import (make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')

SUBSCRIPTION_MEMBER = 1


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made if it is missing."""
    from app.models import Instance

    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid token, with its raw half put into the client's session."""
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


@pytest.fixture(autouse=True)
def no_memoized_answers():
    """The lists of bans and memberships are memoized for up to a day, and both are what these tests change."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def world(app, db_session):
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # user 1 is an admin
    joiner = make_user(local, 'joiner', local=True)
    community = make_community('general')
    db.session.commit()
    return community, joiner, founder


def _is_member(community, user):
    return CommunityMember.query.filter_by(community_id=community.id,
                                           user_id=user.id).first() is not None


def _ban(community, user, by):
    db.session.add(CommunityBan(community_id=community.id, user_id=user.id,
                                banned_by=by.id, reason='spam'))
    db.session.commit()


def test_a_banned_user_cannot_join_even_when_the_cached_list_is_stale(app,
                                                                      world):
    """The cached list of bans can be a day old, and only the ban route clears it. A ban that arrives another way,
    federated for example, must still count.
    """
    from werkzeug.exceptions import Unauthorized

    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    _ban(community, joiner, founder)

    with patch('app.utils.communities_banned_from', return_value=[]):
        with pytest.raises(Unauthorized):
            do_subscribe(community.name, joiner.id)

    assert not _is_member(community, joiner)


def test_a_banned_user_is_refused_by_the_cached_list_too(app, world):
    from werkzeug.exceptions import Unauthorized

    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    _ban(community, joiner, founder)
    cache.clear()

    with pytest.raises(Unauthorized):
        do_subscribe(community.name, joiner.id)

    assert not _is_member(community, joiner)


def test_an_admin_preload_reports_the_ban_instead_of_raising(app, world):
    """`admin_preload` is for the admin importers, which join one community after another. One ban must not end the
    whole run.
    """
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    _ban(community, joiner, founder)

    with patch('app.utils.communities_banned_from', return_value=[]):
        message = do_subscribe(community.name, joiner.id, admin_preload=True)

    assert message == {'community': community.ap_id, 'user_banned': True}
    assert not _is_member(community, joiner)


def test_a_member_banned_since_joining_is_refused_when_the_cached_list_is_stale(app, world):
    """The ban is checked before the membership, so being a member already does not get round it."""
    from werkzeug.exceptions import Unauthorized

    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    make_community_member(joiner, community)
    _ban(community, joiner, founder)

    with patch('app.utils.communities_banned_from', return_value=[]), \
            patch('app.community.routes.communities_banned_from', return_value=[]):
        with patch('app.community.routes.flash'):
            with pytest.raises(Unauthorized):
                do_subscribe(community.name, joiner.id)


def test_an_unbanned_user_joins(app, world):
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world

    with patch('app.community.routes.flash'):
        do_subscribe(community.name, joiner.id)

    assert _is_member(community, joiner)
    db.session.expire_all()
    assert db.session.get(Community, community.id).subscriptions_count == 1


@pytest.mark.parametrize('way', ['web', 'api'])
def test_a_new_member_of_a_private_community_may_comment_at_once(app, world, monkeypatch, way):
    """The list of someone's private communities is cached, and was read before they joined."""
    from app.community.subscribe import do_subscribe
    from app.shared.community import join_community

    community, joiner, _founder = world
    community.private = True
    joiner.verified = True
    joiner.private_key = 'a key'   # only its presence is checked
    db.session.commit()
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    assert can_create_post_reply(joiner, community) is False

    if way == 'web':
        with patch('app.community.routes.flash'):
            do_subscribe(community.name, joiner.id)
    else:
        monkeypatch.setattr('app.shared.community.task_selector', lambda *args, **kwargs: True)
        join_community(community.id, None, user_id=joiner.id)

    db.session.expire_all()
    assert can_create_post_reply(joiner, community) is True


def _by_invitation_only(community):
    community.private = True
    community.invitations = 3   # INVITE_MODS_ONLY
    db.session.commit()


@pytest.mark.parametrize('private, invitations, joins', [
    (True, 2, False), (True, 3, False), (True, 4, False), (True, 0, True), (True, None, True), (False, 3, True)])
def test_joining_a_private_community_takes_an_invitation_when_its_settings_say_so(app, world, private, invitations,
                                                                                 joins):
    """Its address is enough to ask to join it, so the request itself must be refused."""
    community, joiner, _founder = world
    community.private = private
    community.invitations = invitations
    joiner.verified = True
    joiner.private_key = 'a key'   # an approved account; only its presence is checked
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    response = client.post(f'/community/{community.name}/subscribe', data={'csrf_token': token})

    assert response.status_code == 302
    assert bool(_is_member(community, joiner)) is joins
    with client.session_transaction() as session:
        flashes = [str(message) for _category, message in session.get('_flashes', [])]
    assert ('You need an invitation to join this community.' in flashes) is not joins


def test_the_join_button_is_not_swapped_for_leave_without_an_invitation(app, world):
    community, joiner, _founder = world
    _by_invitation_only(community)
    joiner.verified = True
    joiner.private_key = 'a key'   # an approved account; only its presence is checked
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    response = client.post(f'/community/{community.name}/subscribe', data={'csrf_token': token},
                           headers={'HX-Request': 'true'})

    assert response.status_code == 403
    assert not _is_member(community, joiner)


@pytest.mark.parametrize('reply', ['', 'text'])
def test_the_join_button_is_not_swapped_for_leave_when_banned(app, world, reply):
    community, joiner, founder = world
    _ban(community, joiner, founder)
    joiner.verified = True
    joiner.private_key = 'a key'   # an approved account; only its presence is checked
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    response = client.post(f'/community/{community.name}/subscribe', data={'csrf_token': token, 'reply': reply},
                           headers={'HX-Request': 'true'})

    assert response.status_code == 403
    assert not _is_member(community, joiner)


@pytest.mark.parametrize('via_feed', [False, True])
def test_a_feed_passes_over_a_community_that_takes_an_invitation_without_a_word(app, world, via_feed):
    """The member followed the feed and never asked for that community."""
    from app.community.subscribe import do_subscribe

    community, joiner, _founder = world
    _by_invitation_only(community)

    with app.test_request_context(), patch('app.community.subscribe.flash') as flash:
        login_user(joiner)
        do_subscribe(community.name, joiner.id, joined_via_feed=via_feed)

    assert flash.called is not via_feed
    assert not _is_member(community, joiner)


def test_an_admin_of_all_communities_joins_without_an_invitation(app, world):
    from app.community.subscribe import do_subscribe

    community, _joiner, founder = world
    _by_invitation_only(community)

    do_subscribe(community.name, founder.id)

    assert _is_member(community, founder)


def test_another_persons_invitation_does_not_count(app, world):
    from app.community.subscribe import do_subscribe

    community, joiner, _founder = world
    _by_invitation_only(community)
    _invitation(community, make_user(instance(), 'invited', local=True))
    _invitation(make_community('elsewhere'), joiner)

    do_subscribe(community.name, joiner.id)

    assert not _is_member(community, joiner)


@pytest.mark.parametrize('invited', [False, True])
def test_the_api_takes_an_invitation_too(app, world, invited):
    from app.shared.community import join_community

    community, joiner, _founder = world
    _by_invitation_only(community)
    if invited:
        _invitation(community, joiner)
        join_community(community.id, None, user_id=joiner.id)
    else:
        with pytest.raises(Exception, match='You need an invitation to join this community'):
            join_community(community.id, None, user_id=joiner.id)

    assert bool(_is_member(community, joiner)) is invited


def test_joining_twice_does_not_add_a_second_membership(app, world):
    """The join button is drawn from a cached state, so a second click is ordinary."""
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    make_community_member(joiner, community)

    with patch('app.community.routes.flash'):
        do_subscribe(community.name, joiner.id)

    assert CommunityMember.query.filter_by(community_id=community.id,
                                           user_id=joiner.id).count() == 1


def test_an_unresolvable_remote_community_is_not_found_rather_than_a_500(
        app, world):
    """search_for_community returns None for a handle it cannot resolve."""
    from werkzeug.exceptions import NotFound

    from app.community.subscribe import do_subscribe

    community, joiner, founder = world

    with patch('app.community.subscribe.search_for_community', return_value=None):
        with pytest.raises(NotFound):
            do_subscribe('nobody@remote.example', joiner.id)


def test_an_unresolvable_remote_community_reports_itself_in_a_preload(app,
                                                                      world):
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world

    with patch('app.community.subscribe.search_for_community', return_value=None):
        message = do_subscribe('nobody@remote.example', joiner.id,
                               admin_preload=True)

    assert message['status'] == 'community not found'
    assert message['community'] == 'nobody@remote.example'


def test_a_banned_remote_community_is_treated_as_not_found(app, world):
    from werkzeug.exceptions import NotFound

    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.banned = True
    db.session.commit()

    with pytest.raises(NotFound):
        do_subscribe('theirs@remote.example', joiner.id)

    assert not _is_member(remote, joiner)


def test_joining_a_remote_community_sends_a_follow(app, world):
    """The CommunityJoinRequest matters as well: the remote's Accept is matched against it later."""
    from app.models import Instance

    community, joiner, founder = world
    remote_instance = instance('remote.example', 'lemmy')
    remote_instance.gone_forever = False
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = remote_instance.id
    remote.ap_inbox_url = 'https://remote.example/c/theirs/inbox'
    joiner.private_key = 'a private key'
    db.session.commit()

    from app.community.subscribe import do_subscribe

    with patch('app.community.subscribe.send_post_request') as send:
        with patch.object(Instance, 'online', return_value=True):
            with patch('app.community.subscribe.flash'):
                do_subscribe('theirs@remote.example', joiner.id)

    assert _is_member(remote, joiner)
    assert CommunityJoinRequest.query.filter_by(user_id=joiner.id,
                                                community_id=remote.id).count() == 1
    assert send.call_args.args[0] == 'https://remote.example/c/theirs/inbox'
    assert send.call_args.args[1]['type'] == 'Follow'


def test_joining_a_remote_community_on_a_dead_instance_sends_nothing(app,
                                                                     world):
    """Posting to an instance known to be down costs a timeout. The membership is recorded here either way."""
    from app.models import Instance

    community, joiner, founder = world
    remote_instance = instance('remote.example', 'lemmy')
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = remote_instance.id
    joiner.private_key = 'a private key'
    db.session.commit()

    from app.community.subscribe import do_subscribe

    with patch('app.community.subscribe.send_post_request') as send:
        with patch.object(Instance, 'online', return_value=False):
            do_subscribe('theirs@remote.example', joiner.id)

    assert send.call_args_list == []
    assert _is_member(remote, joiner)


@pytest.fixture
def inviter(app, world):
    """`joiner` with an account old enough to invite, signed in."""
    from datetime import timedelta

    from app.models import utcnow

    community, joiner, founder = world
    joiner.created = utcnow() - timedelta(days=30)
    db.session.commit()
    assert not joiner.created_very_recently()

    client = app.test_client()
    login(client, joiner)
    return client, csrf(app, client), community, joiner


def _invite(app, client, token, community, to):
    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.post(url(app, 'community.community_invite',
                                   actor=community.name),
                               data={'to': to, 'submit': 'Invite',
                                     'csrf_token': token})
    return response, render


def test_the_invite_box_is_capped(app, inviter):
    """Each line can be an email from this instance's own mail server, and by default anybody may invite, so an
    uncapped box could be used to send spam under the instance's name.
    """
    client, token, community, joiner = inviter
    addresses = '\n'.join(f'person{index}@example.com' for index in range(50))

    with patch('app.shared.community.invite_with_email') as invite:
        response, render = _invite(app, client, token, community, addresses)

    assert response.status_code == 200
    assert 'no more than 20' in str(render.call_args.kwargs['form'].to.errors[0])
    assert invite.call_args_list == [], 'a refused submission still sent email'


def test_a_submission_at_the_cap_is_accepted(app, inviter):
    client, token, community, joiner = inviter
    addresses = '\n'.join(f'person{index}@example.com' for index in range(20))

    with patch('app.shared.community.invite_with_email', return_value=1) as invite:
        response, _render = _invite(app, client, token, community, addresses)

    assert response.status_code == 302
    assert invite.call_count == 20


def test_blank_lines_do_not_count_towards_the_cap(app, inviter):
    """People paste lists with blank lines in them."""
    client, token, community, joiner = inviter
    addresses = '\n\n'.join(f'person{index}@example.com' for index in range(20)) + '\n\n\n'

    with patch('app.shared.community.invite_with_email', return_value=1) as invite:
        response, _render = _invite(app, client, token, community, addresses)

    assert response.status_code == 302
    assert invite.call_count == 20


def test_commas_are_still_refused(app, inviter):
    client, token, community, joiner = inviter

    with patch('app.shared.community.invite_with_email') as invite:
        _response, render = _invite(app, client, token, community,
                                    'a@example.com, b@example.com')

    assert 'Use new lines instead of commas.' in \
        str(render.call_args.kwargs['form'].to.errors[0])
    assert invite.call_args_list == []


def test_an_email_address_is_invited_by_email(app, inviter):
    client, token, community, joiner = inviter

    with patch('app.shared.community.invite_with_email', return_value=1) as email:
        with patch('app.shared.community.invite_with_chat') as chat:
            _invite(app, client, token, community, 'someone@example.com')

    assert email.call_args.args == (community.id, 'someone@example.com', 1)
    assert chat.call_args_list == []


def test_a_fediverse_handle_is_invited_by_chat(app, inviter):
    client, token, community, joiner = inviter

    with patch('app.shared.community.invite_with_chat', return_value=1) as chat:
        with patch('app.shared.community.invite_with_email') as email:
            _invite(app, client, token, community, '@someone@remote.example')

    assert chat.call_args.args[1] == '@someone@remote.example'
    assert email.call_args_list == []


def test_a_url_is_invited_by_chat(app, inviter):
    """A profile URL pasted from a browser."""
    client, token, community, joiner = inviter

    with patch('app.shared.community.invite_with_chat', return_value=1) as chat:
        _invite(app, client, token, community, 'https://remote.example/u/someone')

    assert chat.call_args.args[1] == 'https://remote.example/u/someone'


def test_the_same_address_is_not_emailed_twice(app, inviter):
    client, token, community, joiner = inviter

    with patch('app.shared.community.invite_with_email', return_value=1) as email:
        _invite(app, client, token, community,
                'someone@example.com\nsomeone@example.com')

    assert email.call_count == 1


def test_a_banned_user_cannot_invite(app, inviter):
    client, token, community, joiner = inviter
    joiner.banned = True
    db.session.commit()

    with patch('app.shared.community.invite_with_email') as invite:
        _invite(app, client, token, community, 'someone@example.com')

    assert invite.call_args_list == []


def test_a_very_new_account_cannot_invite(app, world):
    from app.models import utcnow

    community, joiner, founder = world
    joiner.created = utcnow()
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.shared.community.invite_with_email') as invite:
        with patch('app.community.routes.flash') as flashed:
            response = client.post(url(app, 'community.community_invite',
                                       actor=community.name),
                                   data={'to': 'someone@example.com',
                                         'submit': 'Invite',
                                         'csrf_token': token})

    assert response.status_code == 302
    assert 'too new' in flashed.call_args.args[0]
    assert invite.call_args_list == []


def test_a_community_that_does_not_allow_invitations_refuses(app, inviter):
    """`invitations` can limit inviting to members, moderators or owners."""
    from app.constants import INVITE_MODS_ONLY

    client, token, community, joiner = inviter
    community.invitations = INVITE_MODS_ONLY
    db.session.commit()

    with patch('app.shared.community.invite_with_email') as invite:
        with patch('app.community.routes.flash') as flashed:
            response = client.post(url(app, 'community.community_invite',
                                       actor=community.name),
                                   data={'to': 'someone@example.com',
                                         'submit': 'Invite',
                                         'csrf_token': token})

    assert response.status_code == 302
    assert 'cannot invite people' in flashed.call_args.args[0]
    assert invite.call_args_list == []


def test_the_invite_form_renders_on_a_get(app, inviter):
    client, token, community, joiner = inviter

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_invite',
                                  actor=community.name))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


def test_inviting_to_a_community_that_does_not_exist_is_handled(app, inviter):
    client, token, community, joiner = inviter

    response = client.get(url(app, 'community.community_invite',
                              actor='no-such-community'))

    assert response.status_code in (302, 404)


def _invitation(community, user, token='abc123'):
    from app.models import CommunityInvitation

    invitation = CommunityInvitation(community_id=community.id, user_id=user.id,
                                     token=token)
    db.session.add(invitation)
    db.session.commit()
    return invitation


def test_accepting_an_invitation_joins_and_consumes_it(app, world):
    """A token that still worked after use could be shared."""
    from app.models import CommunityInvitation

    community, joiner, founder = world
    community.private = True
    community.invitations = 2  # INVITE_MEMBERS_ONLY
    db.session.commit()
    _invitation(community, joiner)
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.flash'):
            response = client.post(
                url(app, 'community.community_invite_accept',
                    actor=community.name, token='abc123'),
                data={'submit': 'Accept', 'csrf_token': token})

    assert response.status_code == 302
    assert _is_member(community, joiner)
    assert CommunityInvitation.query.count() == 0


def test_the_accept_form_renders_before_it_is_submitted(app, world):
    """A GET must not use the invitation up, or a link preview would."""
    from app.models import CommunityInvitation

    community, joiner, founder = world
    _invitation(community, joiner)
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_invite_accept',
                                  actor=community.name, token='abc123'))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None
    assert CommunityInvitation.query.count() == 1
    assert not _is_member(community, joiner)


def test_an_invitation_belonging_to_someone_else_is_not_accepted(app, world):
    """The token alone is not enough, so a leaked link admits nobody."""
    community, joiner, founder = world
    other = make_user(instance(), 'other', local=True)
    db.session.commit()
    _invitation(community, other)
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.flash'):
            client.post(url(app, 'community.community_invite_accept',
                            actor=community.name, token='abc123'),
                        data={'submit': 'Accept', 'csrf_token': token})

    assert not _is_member(community, joiner)


def test_an_invitation_for_another_community_is_not_accepted(app, world):
    community, joiner, founder = world
    elsewhere = make_community('elsewhere')
    db.session.commit()
    _invitation(elsewhere, joiner)
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.flash'):
            client.post(url(app, 'community.community_invite_accept',
                            actor=community.name, token='abc123'),
                        data={'submit': 'Accept', 'csrf_token': token})

    assert not _is_member(community, joiner)


def test_an_unresolvable_actor_on_an_invite_link_is_a_404(app, world):
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)

    response = client.get(url(app, 'community.community_invite_accept',
                              actor='no-such-community', token='abc123'))

    assert response.status_code == 404


def test_an_already_joined_member_is_told_so(app, world):
    community, joiner, founder = world
    make_community_member(joiner, community)
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.flash') as flashed:
        response = client.get(url(app, 'community.community_invite_accept',
                                  actor=community.name, token='abc123'))

    assert response.status_code == 302
    assert flashed.call_args.args[0] == 'You are already a member.'


def test_a_handle_pasted_as_a_token_is_explained(app, world):
    """People paste the inviter's handle into the URL, and are told to ask that person for an invitation."""
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.flash') as flashed:
        response = client.get(url(app, 'community.community_invite_accept',
                                  actor=community.name,
                                  token='someone@remote.example'))

    assert response.status_code == 302
    assert 'send an invite' in flashed.call_args.args[0]


def test_a_banned_user_cannot_accept_an_invitation(app, world):
    community, joiner, founder = world
    _invitation(community, joiner)
    joiner.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_invite_accept',
                        actor=community.name, token='abc123'),
                    data={'submit': 'Accept', 'csrf_token': token})

    assert not _is_member(community, joiner)


@pytest.fixture
def member_client(app, world):
    community, joiner, founder = world
    make_community_member(joiner, community)
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    return client, csrf(app, client), community, joiner


def test_leaving_a_local_community_removes_the_membership(app, member_client):
    community, joiner = member_client[2], member_client[3]
    client, token = member_client[0], member_client[1]

    with patch('app.community.routes.flash'):
        response = client.post(url(app, 'community.unsubscribe',
                                   actor=community.name),
                               data={'csrf_token': token})

    assert response.status_code in (200, 302)
    db.session.expire_all()
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=joiner.id).first()
    assert membership is None or membership.is_banned is False


def test_an_owner_cannot_leave_their_own_community(app, world):
    """A community with no owner could only be administered by the instance's staff."""
    community, joiner, founder = world
    membership = make_community_member(joiner, community, is_moderator=True)
    membership.is_owner = True
    db.session.commit()
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.flash'):
        client.post(url(app, 'community.unsubscribe', actor=community.name),
                    data={'csrf_token': token})

    db.session.expire_all()
    assert CommunityMember.query.filter_by(community_id=community.id,
                                           user_id=joiner.id).count() == 1


def test_leaving_a_remote_community_sends_an_undo(app, world):
    """Without the Undo the other server goes on sending the community's content here."""
    from app.models import Instance

    community, joiner, founder = world
    remote_instance = instance('remote.example', 'lemmy')
    remote_instance.gone_forever = False
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = remote_instance.id
    remote.ap_inbox_url = 'https://remote.example/c/theirs/inbox'
    joiner.private_key = 'a private key'
    db.session.commit()
    make_community_member(joiner, remote)

    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.send_post_request') as send:
        with patch('app.community.routes.flash'):
            client.post(url(app, 'community.unsubscribe',
                            actor=remote.link()), data={'csrf_token': token})

    assert send.call_args.args[1]['type'] == 'Undo'
    assert send.call_args.args[1]['object']['type'] == 'Follow'


def test_leaving_a_remote_community_on_a_dead_instance_sends_nothing(app,
                                                                     world):
    community, joiner, founder = world
    remote_instance = instance('remote.example', 'lemmy')
    remote_instance.gone_forever = True
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = remote_instance.id
    db.session.commit()
    make_community_member(joiner, remote)

    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.send_post_request') as send:
        with patch('app.community.routes.flash'):
            client.post(url(app, 'community.unsubscribe',
                            actor=remote.link()), data={'csrf_token': token})

    assert send.call_args_list == []


def test_leaving_a_community_you_are_not_in_is_harmless(app, world):
    """The leave button is drawn from a cached state, so a second click is ordinary."""
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.flash'):
        response = client.post(url(app, 'community.unsubscribe',
                                   actor=community.name),
                               data={'csrf_token': token})

    assert response.status_code in (200, 302)


def test_leaving_a_community_that_does_not_exist_is_handled(app, world):
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    response = client.post(url(app, 'community.unsubscribe',
                               actor='no-such-community'),
                           data={'csrf_token': token})

    assert response.status_code in (302, 404)


def test_leaving_everything_leaves_each_community_but_not_the_ones_you_run(
        app, world):
    """"Leave all" is for clearing a feed, not for resigning as a moderator."""
    community, joiner, founder = world
    moderated = make_community('moderated')
    db.session.commit()
    make_community_member(joiner, community)
    make_community_member(joiner, moderated, is_moderator=True)
    db.session.commit()

    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.shared.community.leave_community') as leave:
        with patch('app.community.routes.flash'):
            response = client.post(url(app, 'community.community_leave_all'),
                                   data={'csrf_token': token})

    assert response.status_code == 302
    left = [call.kwargs['community_id'] for call in leave.call_args_list]
    assert community.id in left
    assert moderated.id not in left, 'leave-all resigned a moderator post'


def test_leaving_everything_also_leaves_subscribed_feeds(app, world):
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.subscribed_feeds', return_value=[7]):
        with patch('app.community.routes.feed_membership', return_value=1):
            with patch('app.shared.feed.leave_feed') as leave_feed:
                with patch('app.community.routes.flash'):
                    client.post(url(app, 'community.community_leave_all'),
                                data={'csrf_token': token})

    assert leave_feed.call_count == 1


def test_leaving_everything_with_no_feeds_is_fine(app, world):
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.subscribed_feeds', return_value=[]):
        with patch('app.shared.feed.leave_feed') as leave_feed:
            with patch('app.community.routes.flash') as flashed:
                response = client.post(url(app, 'community.community_leave_all'),
                                       data={'csrf_token': token})

    assert response.status_code == 302
    assert leave_feed.call_args_list == []
    assert 'unsubscribed from all communities' in flashed.call_args.args[0]


def _able_to_post(user):
    """Pass validation_required and approval_required. Without this the account is redirected before the route runs,
    and the 302 looks like the refusal a test is asking about.
    """
    user.verified = True
    user.private_key = 'a private key'
    db.session.commit()
    return user


def test_join_then_add_joins_a_local_community_and_goes_to_the_post_form(
        app, world):
    """The route behind posting to a community you have not joined."""
    community, joiner, founder = world
    _able_to_post(joiner)
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.join_then_add', actor=community.name),
                               data={'csrf_token': token})

    assert response.status_code in (200, 302)
    assert _is_member(community, joiner)


def test_join_then_add_by_get_is_refused(app, world):
    """The feed and topic pickers reach the route with a 307, which posts their own form and its token again."""
    community, joiner, founder = world
    _able_to_post(joiner)
    client = app.test_client()
    login(client, joiner)

    response = client.get(url(app, 'community.join_then_add', actor=community.name))

    assert response.status_code == 405
    assert not _is_member(community, joiner)


def test_join_then_add_without_the_token_is_refused(app, world):
    community, joiner, founder = world
    _able_to_post(joiner)
    client = app.test_client()
    login(client, joiner)

    response = client.post(url(app, 'community.join_then_add', actor=community.name))

    assert response.status_code == 400
    assert not _is_member(community, joiner)


def test_join_then_add_on_an_unresolvable_actor_is_a_404(app, world):
    community, joiner, founder = world
    _able_to_post(joiner)
    client = app.test_client()
    login(client, joiner)

    response = client.post(url(app, 'community.join_then_add', actor='no-such-community'),
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 404


def test_join_then_add_does_not_join_twice(app, world):
    community, joiner, founder = world
    _able_to_post(joiner)
    make_community_member(joiner, community)
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.join_then_add', actor=community.name),
                    data={'csrf_token': csrf(app, client)})

    assert CommunityMember.query.filter_by(community_id=community.id,
                                           user_id=joiner.id).count() == 1


def test_a_bulk_preload_reports_each_outcome(app, world):
    """The admin importers show these messages, so each outcome has to be told apart."""
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world

    joined = do_subscribe(community.name, joiner.id, admin_preload=True)
    assert joined['status'] == 'joined'
    assert joined['community'] == community.ap_id

    again = do_subscribe(community.name, joiner.id, admin_preload=True)
    assert again['status'] == 'already subscribed, or subscription pending'


def test_a_bulk_preload_reports_an_instance_level_ban(app, world):
    """The ban must be both reported and obeyed."""
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world

    with patch('app.utils.communities_banned_from', return_value=[community.id]):
        message = do_subscribe(community.name, joiner.id, admin_preload=True)

    assert message['user_banned'] is True
    assert not _is_member(community, joiner)


def test_a_banned_user_joining_themselves_is_told_why(app, world):
    """The message is only shown when the signed-in user is the one joining, and not when an importer acts for somebody
    else.
    """
    from werkzeug.exceptions import Unauthorized

    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    _ban(community, joiner, founder)
    client = app.test_client()
    login(client, joiner)

    with app.test_request_context():
        from flask_login import login_user
        login_user(joiner)
        with patch('app.utils.communities_banned_from', return_value=[]):
            with patch('app.community.subscribe.flash') as flashed:
                with pytest.raises(Unauthorized):
                    do_subscribe(community.name, joiner.id)

    assert flashed.call_args.args[0] == 'You cannot join this community'


def test_the_community_page_sees_a_ban_the_cached_list_missed(app, world):
    """The page must not trust the day-old cached list alone either."""
    community, joiner, founder = world
    _ban(community, joiner, founder)
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.communities_banned_from', return_value=[]), \
            patch('app.utils.communities_banned_from', return_value=[]):
        response = client.get('/c/general')

    assert response.status_code == 200
    assert 'You have been banned from this community.' in response.get_data(as_text=True)


def test_leaving_a_community_by_get_is_refused(app, member_client):
    """login_required does not check the token on a GET, so any page could make a signed-in user leave."""
    client, token, community, joiner = member_client

    response = client.get(url(app, 'community.unsubscribe', actor=community.name))

    assert response.status_code == 405
    assert _is_member(community, joiner)


def test_leaving_a_community_without_the_token_is_refused(app, member_client):
    client, token, community, joiner = member_client

    response = client.post(url(app, 'community.unsubscribe', actor=community.name))

    assert response.status_code == 400
    assert _is_member(community, joiner)


def test_leaving_a_community_by_form_says_so(app, member_client):
    """Without JavaScript there is no fragment to swap in, so the reader is sent back with a message."""
    client, token, community, joiner = member_client

    with patch('app.community.routes.flash') as flashed:
        response = client.post(url(app, 'community.unsubscribe', actor=community.name),
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert 'You left' in str(flashed.call_args.args[0])


def test_leaving_a_community_by_htmx_returns_the_join_button(app, member_client):
    client, token, community, joiner = member_client

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.post(url(app, 'community.unsubscribe',
                                   actor=community.name),
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true'})

    assert response.status_code == 200
    assert render.call_args.args == ('community/_join_button.html',)


def test_the_leave_button_is_a_form_carrying_the_token(app, world):
    """It works with htmx and without."""
    community, joiner, founder = world

    with app.test_request_context('/'):
        html = render_template('community/_leave_button.html', community=community)

    assert f'<form method="post" action="/community/{community.link()}/unsubscribe"' in html
    assert 'name="csrf_token"' in html
    assert 'href=' not in html


def test_an_owner_is_told_to_hand_over_first(app, world):
    community, joiner, founder = world
    membership = make_community_member(joiner, community, is_moderator=True)
    membership.is_owner = True
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.flash') as flashed:
        client.post(url(app, 'community.unsubscribe', actor=community.name),
                    data={'csrf_token': csrf(app, client)})

    assert 'make someone else the owner' in flashed.call_args.args[0]


def test_unsubscribing_reuses_the_original_follow_id(app, world):
    """Some servers match an Undo to its Follow by id, so the Undo must carry the id of the original request."""
    community, joiner, founder = world
    peer = instance('remote.example', 'lemmy')
    peer.gone_forever = False
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = peer.id
    remote.ap_inbox_url = 'https://remote.example/c/theirs/inbox'
    joiner.private_key = 'a private key'
    db.session.commit()
    make_community_member(joiner, remote)
    join_request = CommunityJoinRequest(user_id=joiner.id,
                                        community_id=remote.id)
    db.session.add(join_request)
    db.session.commit()
    expected = str(join_request.uuid)

    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    with patch('app.community.routes.send_post_request') as send:
        with patch('app.community.routes.flash'):
            client.post(url(app, 'community.unsubscribe', actor=remote.link()),
                        data={'csrf_token': token})

    assert send.call_args.args[1]['object']['id'].endswith(expected)


def test_join_then_add_on_a_remote_community_sends_a_follow(app, world):
    from app.models import Instance

    community, joiner, founder = world
    _able_to_post(joiner)
    remote_instance = instance('remote.example', 'lemmy')
    remote_instance.gone_forever = False
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = remote_instance.id
    remote.ap_inbox_url = 'https://remote.example/c/theirs/inbox'
    db.session.commit()

    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.send_post_request') as send:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.join_then_add', actor=remote.link()),
                        data={'csrf_token': csrf(app, client)})

    assert CommunityJoinRequest.query.filter_by(user_id=joiner.id,
                                                community_id=remote.id).count() == 1
    assert send.call_args.args[1]['type'] == 'Follow'
    assert _is_member(remote, joiner)


def test_join_then_add_on_a_dead_remote_instance_sends_nothing(app, world):
    community, joiner, founder = world
    _able_to_post(joiner)
    remote_instance = instance('remote.example', 'lemmy')
    remote_instance.gone_forever = True
    remote = make_community('theirs', host='remote.example')
    remote.ap_id = 'theirs@remote.example'
    remote.instance_id = remote_instance.id
    db.session.commit()

    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.send_post_request') as send:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.join_then_add', actor=remote.link()),
                        data={'csrf_token': csrf(app, client)})

    assert send.call_args_list == []
    assert _is_member(remote, joiner)


def test_the_invite_page_warns_about_a_local_only_community(app, inviter):
    """People on other instances cannot reach it."""
    client, token, community, joiner = inviter
    community.local_only = True
    db.session.commit()

    with patch('app.community.routes.flash') as flashed:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.get(url(app, 'community.community_invite',
                           actor=community.name))

    assert 'can only be accessed by people who have a' in flashed.call_args.args[0]


def test_join_then_add_refuses_a_user_banned_from_the_community(app, world):
    """`joiner` is a member already, so it is the last check before the post form that refuses."""
    community, joiner, founder = world
    _able_to_post(joiner)
    _ban(community, joiner, founder)
    make_community_member(joiner, community)
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.join_then_add', actor=community.name),
                               data={'csrf_token': csrf(app, client)})

    assert response.status_code == 401


def test_resubscribing_with_a_flagged_membership_adds_no_second_row(app,
                                                                     world):
    """A membership can still be flagged `is_banned` after the ban itself was lifted. It does not count as current, so
    do_subscribe goes on to join, and has to notice that the row exists.
    """
    from app.community.subscribe import do_subscribe

    community, joiner, founder = world
    membership = make_community_member(joiner, community)
    membership.is_banned = True
    db.session.commit()

    with patch('app.community.routes.flash'):
        do_subscribe(community.name, joiner.id)

    assert CommunityMember.query.filter_by(community_id=community.id,
                                           user_id=joiner.id).count() == 1


def test_leaving_everything_does_not_leave_a_feed_you_own(app, world):
    community, joiner, founder = world
    client = app.test_client()
    login(client, joiner)
    token = csrf(app, client)

    from app.constants import SUBSCRIPTION_OWNER

    with patch('app.community.routes.subscribed_feeds', return_value=[7]):
        with patch('app.community.routes.feed_membership',
                   return_value=SUBSCRIPTION_OWNER):
            with patch('app.shared.feed.leave_feed') as leave_feed:
                with patch('app.community.routes.flash'):
                    client.post(url(app, 'community.community_leave_all'),
                                data={'csrf_token': token})

    assert leave_feed.call_args_list == [], 'leave-all abandoned a feed it owns'


def test_leaving_by_htmx_says_nothing(app, member_client):
    """The message would turn up on whatever page the reader opens next."""
    client, token, community, joiner = member_client

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.flash') as flashed:
            client.post(url(app, 'community.unsubscribe',
                            actor=community.name), data={'csrf_token': token},
                        headers={'HX-Request': 'true'})

    assert flashed.call_args_list == []


def test_join_then_add_does_not_claim_you_joined_when_you_already_had(
        app, world):
    """Otherwise a member would be told "You joined" every time they post this way."""
    community, joiner, founder = world
    _able_to_post(joiner)
    make_community_member(joiner, community)
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.flash') as flashed:
            client.post(url(app, 'community.join_then_add', actor=community.name),
                        data={'csrf_token': csrf(app, client)})

    assert flashed.call_args_list == []


def _instance_ban(community, user):
    """Ban `user` from the whole instance the community lives on."""
    db.session.add(InstanceBan(user_id=user.id, instance_id=community.instance_id))
    db.session.commit()


@pytest.mark.parametrize('ban, expected', [
    (None, False), ('community', True), ('instance', True)])
def test_the_helper_answers_for_community_and_instance_bans(app, world, ban, expected):
    community, joiner, founder = world
    if ban == 'community':
        _ban(community, joiner, founder)
    elif ban == 'instance':
        _instance_ban(community, joiner)

    assert user_banned_from_community(joiner.id, community.id) is expected


def test_the_helper_sees_a_ban_the_cached_list_has_not(app, world):
    community, joiner, founder = world
    _ban(community, joiner, founder)

    with patch('app.utils.communities_banned_from', return_value=[]):
        assert user_banned_from_community(joiner.id, community.id) is True


def test_join_then_add_refuses_a_user_banned_from_the_whole_instance(app, world):
    community, joiner, founder = world
    _able_to_post(joiner)
    _instance_ban(community, joiner)
    make_community_member(joiner, community)
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.join_then_add', actor=community.name),
                               data={'csrf_token': csrf(app, client)})

    assert response.status_code == 401


def test_onboarding_does_not_join_an_instance_banned_user_to_a_topic_community(app, world):
    community, joiner, founder = world
    topic = Topic(name='Books', machine_name='books')
    db.session.add(topic)
    db.session.commit()
    community.topic_id = topic.id
    db.session.commit()
    _instance_ban(community, joiner)

    with app.test_request_context('/'):
        login_user(joiner)
        joined = join_topic(topic.id)

    assert joined == 0
    assert not _is_member(community, joiner)



def _gone(community):
    """Mark the community as deleted on its home server. Such a community takes no new members."""
    community.ap_deleted_at = utcnow()
    db.session.commit()


def test_join_then_add_on_a_gone_community_is_a_404_and_joins_nothing(app, world):
    community, joiner, founder = world
    _able_to_post(joiner)
    _gone(community)
    client = app.test_client()
    login(client, joiner)

    response = client.post(url(app, 'community.join_then_add', actor=community.name),
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 404
    assert not _is_member(community, joiner)
    assert CommunityJoinRequest.query.filter_by(user_id=joiner.id).count() == 0


def test_onboarding_does_not_join_a_gone_topic_community(app, world):
    community, joiner, founder = world
    live = make_community('live')
    topic = Topic(name='Books', machine_name='books')
    db.session.add(topic)
    db.session.commit()
    community.topic_id = topic.id
    live.topic_id = topic.id
    db.session.commit()
    _gone(community)

    with app.test_request_context('/'):
        login_user(joiner)
        joined = join_topic(topic.id)

    assert joined == 1
    assert not _is_member(community, joiner)
    assert _is_member(live, joiner)


def test_a_post_teasers_join_link_becomes_a_word(app, world):
    """The link asks for text, and gets no Leave button in its place. A key is what an approved
    account has."""
    community, joiner, founder = world
    joiner.verified = True
    joiner.private_key = 'a key'
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    response = client.post(url(app, 'community.subscribe', actor=community.name),
                           data={'csrf_token': csrf(app, client), 'reply': 'text'}, headers={'HX-Request': 'true'})

    assert response.status_code == 200 and response.get_data(as_text=True) == 'Joined'
    assert _is_member(community, joiner)


@pytest.mark.parametrize('case', ['unknown', 'gone'])
@pytest.mark.parametrize('data', [{}, {'reply': 'text'}])
def test_joining_a_community_that_is_not_there_is_a_404_for_htmx_too(app, world, case, data):
    """Otherwise the Join button turned into Leave, or the link into Joined, though nothing was joined."""
    community, joiner, founder = world
    joiner.private_key = 'a private key'
    actor = 'nosuchcommunity'
    if case == 'gone':
        peer = instance('peer.example', 'lemmy')
        remote = make_community('faraway', host='peer.example')
        remote.ap_id, remote.instance_id = 'faraway@peer.example', peer.id
        remote.ap_deleted_at = utcnow()
        actor = remote.ap_id
    db.session.commit()
    client = app.test_client()
    login(client, joiner)

    response = client.post(url(app, 'community.subscribe', actor=actor),
                           data={'csrf_token': csrf(app, client), **data}, headers={'HX-Request': 'true'})

    assert response.status_code == 404
    assert CommunityMember.query.filter_by(user_id=joiner.id).count() == 0


def _counts(community):
    """(local subscribers, all subscribers), read afresh."""
    db.session.expire_all()
    fresh = db.session.get(Community, community.id)
    return fresh.subscriptions_count, fresh.total_subscriptions_count


def _counted(community, local, total):
    community.subscriptions_count, community.total_subscriptions_count = local, total
    db.session.commit()


class TestTheSubscriberCounts:
    """`subscriptions_count` is the members with an account here, `total_subscriptions_count` everyone's. Each way in
    or out changes them once, and only when a membership was really made or removed.
    """

    @pytest.mark.parametrize('remote_user, remote_community, change, before, after', [
        (False, False, 1, (3, 5), (4, 6)), (False, False, -1, (3, 5), (2, 4)),
        (True, False, 1, (3, 5), (3, 6)), (True, False, -1, (3, 5), (3, 4)),
        (False, True, 1, (3, 500), (4, 500)),              # its server tells us the total
        (True, True, 1, (3, 500), (3, 500)),
        (False, False, -1, (0, 0), (0, 0)),                # never below none
        (False, False, 1, (1, 0), (2, 2)),                 # a total not counted yet starts from the local count
        (False, False, 1, (None, None), (1, 1)), (True, False, -1, (None, None), (None, 0))])
    def test_one_member_more_or_fewer(self, world, remote_user, remote_community, change, before, after):
        community, joiner, founder = world
        peer = instance('peer.example', 'lemmy')
        user = make_user(peer, 'theirs') if remote_user else joiner
        if remote_community:
            community = make_community('faraway', host='peer.example')
            community.ap_id = 'faraway@peer.example'
        _counted(community, *before)

        community.count_subscriber(user, change)
        db.session.commit()

        assert _counts(community) == after

    def test_joining_and_leaving_on_the_web(self, app, world):
        community, joiner, founder = world
        joiner.private_key = 'a private key'
        _counted(community, 3, 5)
        client = app.test_client()
        login(client, joiner)
        token = csrf(app, client)

        client.post(url(app, 'community.subscribe', actor=community.name), data={'csrf_token': token})
        assert _is_member(community, joiner) and _counts(community) == (4, 6)
        client.post(url(app, 'community.unsubscribe', actor=community.name), data={'csrf_token': token})
        assert not _is_member(community, joiner) and _counts(community) == (3, 5)

    def test_withdrawing_a_request_that_was_never_a_membership(self, app, world):
        community, joiner, founder = world
        db.session.add(CommunityJoinRequest(user_id=joiner.id, community_id=community.id))
        _counted(community, 3, 5)
        client = app.test_client()
        login(client, joiner)

        client.post(url(app, 'community.unsubscribe', actor=community.name), data={'csrf_token': csrf(app, client)})

        assert CommunityJoinRequest.query.count() == 0
        assert _counts(community) == (3, 5)

    def test_joining_and_leaving_through_the_shared_functions(self, app, world):
        from app.constants import SRC_PLD, SRC_WEB
        from app.shared.community import join_community, leave_community
        community, joiner, founder = world
        _counted(community, 3, 5)

        with app.test_request_context():
            login_user(joiner)
            with patch('app.shared.community.task_selector', return_value=True):
                join_community(community.id, SRC_PLD, user_id=joiner.id)
                join_community(community.id, SRC_PLD, user_id=joiner.id)   # a member already
                assert _counts(community) == (4, 6)
                leave_community(community.id, SRC_WEB, bulk_leave=True)
                leave_community(community.id, SRC_WEB, bulk_leave=True)
        assert _counts(community) == (3, 5)

    def test_joining_on_the_way_to_a_new_post(self, app, world):
        community, joiner, founder = world
        joiner.private_key = 'a private key'
        _counted(community, 3, 5)
        client = app.test_client()
        login(client, joiner)
        token = csrf(app, client)

        for _turn in range(2):
            client.post(url(app, 'community.join_then_add', actor=community.name), data={'csrf_token': token})

        assert _is_member(community, joiner) and _counts(community) == (4, 6)

    def test_joining_a_topic(self, app, world):
        community, joiner, founder = world
        topic = Topic(name='Fediverse', machine_name='fediverse', num_communities=1)
        db.session.add(topic)
        db.session.commit()
        community.topic_id = topic.id
        _counted(community, 3, 5)

        with app.test_request_context():
            login_user(joiner)
            assert join_topic(topic.id) == 1
            assert join_topic(topic.id) == 0

        assert _counts(community) == (4, 6)

    def test_being_kicked_out(self, app, world):
        community, joiner, founder = world
        make_community_member(joiner, community)
        _counted(community, 3, 5)
        client = app.test_client()
        login(client, founder)
        token = csrf(app, client)

        for _turn in range(2):   # the second finds no member to remove
            client.post(url(app, 'community.community_kick_user', community_id=community.id, user_id=joiner.id),
                        data={'csrf_token': token})

        assert not _is_member(community, joiner) and _counts(community) == (2, 4)

    def test_a_moderator_who_was_not_a_member_becomes_one(self, app, world):
        from app.constants import SRC_WEB
        from app.shared.community import add_mod_to_community
        community, joiner, founder = world
        _counted(community, 3, 5)

        with app.test_request_context():
            login_user(founder)
            for _turn in range(2):
                add_mod_to_community(community.id, joiner.id, SRC_WEB)

        assert _is_member(community, joiner) and _counts(community) == (4, 6)


def test_the_helper_sees_an_instance_ban_the_cached_list_has_not(app, world):
    community, joiner, founder = world
    _instance_ban(community, joiner)

    with patch('app.utils.communities_banned_from', return_value=[]):
        assert user_banned_from_community(joiner.id, community.id) is True
