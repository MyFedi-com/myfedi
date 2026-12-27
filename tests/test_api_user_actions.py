"""The user API's actions (app/api/alpha/utils/user.py): flair, notes, banning, verifying credentials, blocking,
following, subscribing and logging out.
"""
import jwt
import pytest
from flask import current_app, g
from unittest.mock import patch

from app import db
from app.models import (Role, RolePermission, RevokedToken, Site, User,
                        UserBlock, UserFlair, UserNote, role_grant)
from tests.factories import make_community, make_user


def token(user):
    return f'Bearer {user.encode_jwt_token()}'


def give(user, permission):
    """Give `user` a role that holds `permission` alone."""
    role = Role(name=f'role-{user.id}-{permission}')
    db.session.add(role)
    db.session.commit()
    db.session.add(RolePermission(role_id=role.id, permission=permission))
    db.session.execute(role_grant.insert().values(user_id=user.id,
                                                 role_id=role.id))
    db.session.commit()
    return user


@pytest.fixture
def env(app, api_baseline):
    """`actor` acts and `target` is acted upon. Neither is user 1, who passes every permission check."""
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    actor = api_baseline.user2
    target = api_baseline.user3
    return actor, target


def test_flair_is_set_for_a_community(app, env):
    from app.api.alpha.utils.user import post_user_set_flair

    actor, target = env
    community = make_community('general')
    db.session.commit()

    post_user_set_flair(token(actor), {'community_id': community.id,
                                       'flair_text': 'regular'})

    assert UserFlair.query.filter_by(user_id=actor.id,
                                     community_id=community.id).one().flair \
        == 'regular'


def test_flair_is_replaced_when_it_is_set_again(app, env):
    from app.api.alpha.utils.user import post_user_set_flair

    actor, target = env
    community = make_community('general')
    db.session.commit()
    post_user_set_flair(token(actor), {'community_id': community.id,
                                       'flair_text': 'regular'})

    post_user_set_flair(token(actor), {'community_id': community.id,
                                       'flair_text': 'veteran'})

    assert UserFlair.query.filter_by(user_id=actor.id,
                                     community_id=community.id).one().flair \
        == 'veteran'


def test_flair_is_removed_when_none_is_sent(app, env):
    from app.api.alpha.utils.user import post_user_set_flair

    actor, target = env
    community = make_community('general')
    db.session.commit()
    post_user_set_flair(token(actor), {'community_id': community.id,
                                       'flair_text': 'regular'})

    post_user_set_flair(token(actor), {'community_id': community.id})

    assert UserFlair.query.filter_by(user_id=actor.id,
                                     community_id=community.id).first() is None


def test_removing_flair_nobody_set_is_not_an_error(app, env):
    from app.api.alpha.utils.user import post_user_set_flair

    actor, target = env
    community = make_community('general')
    db.session.commit()

    post_user_set_flair(token(actor), {'community_id': community.id})

    assert UserFlair.query.count() == 0


def test_flair_longer_than_the_column_is_refused(app, env):
    from app.api.alpha.utils.user import post_user_set_flair

    actor, target = env
    community = make_community('general')
    db.session.commit()

    with pytest.raises(Exception) as refused:
        post_user_set_flair(token(actor), {'community_id': community.id,
                                           'flair_text': 'x' * 51})

    # The exact message: the column refuses an over-long flair too, and its error also says "too long".
    assert str(refused.value) == 'Flair text is too long (50 chars max)'
    assert UserFlair.query.count() == 0


def test_flair_for_a_community_that_does_not_exist(app, env):
    """Refused by name, not with the foreign key's error."""
    from app.api.alpha.utils.user import post_user_set_flair

    actor, target = env

    with pytest.raises(Exception) as refused:
        post_user_set_flair(token(actor), {'community_id': 999999,
                                           'flair_text': 'hello'})

    assert str(refused.value) == 'community not found'


def test_a_note_is_written_about_somebody(app, env):
    from app.api.alpha.utils.user import post_user_set_note

    actor, target = env

    post_user_set_note(token(actor), {'person_id': target.id,
                                      'note': '  a reminder  '})

    assert UserNote.query.filter_by(user_id=actor.id,
                                    target_id=target.id).one().body == \
        'a reminder'


def test_a_note_is_replaced_when_it_is_written_again(app, env):
    from app.api.alpha.utils.user import post_user_set_note

    actor, target = env
    post_user_set_note(token(actor), {'person_id': target.id, 'note': 'first'})

    post_user_set_note(token(actor), {'person_id': target.id, 'note': 'second'})

    assert UserNote.query.filter_by(user_id=actor.id,
                                    target_id=target.id).one().body == 'second'


def test_a_note_is_removed_when_none_is_sent(app, env):
    from app.api.alpha.utils.user import post_user_set_note

    actor, target = env
    post_user_set_note(token(actor), {'person_id': target.id, 'note': 'first'})

    post_user_set_note(token(actor), {'person_id': target.id})

    assert UserNote.query.count() == 0


def test_removing_a_note_nobody_wrote_is_not_an_error(app, env):
    from app.api.alpha.utils.user import post_user_set_note

    actor, target = env

    post_user_set_note(token(actor), {'person_id': target.id})

    assert UserNote.query.count() == 0


def test_a_note_about_somebody_who_does_not_exist(app, env):
    """Refused by name, not with the foreign key's error."""
    from app.api.alpha.utils.user import post_user_set_note

    actor, target = env

    with pytest.raises(Exception) as refused:
        post_user_set_note(token(actor), {'person_id': 999999, 'note': 'x'})

    assert str(refused.value) == 'person not found'


def test_somebody_with_the_permission_bans_an_account(app, env):
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(actor, 'ban users')

    post_user_ban(token(actor), {'person_id': target.id, 'reason': 'spam'})

    assert target.banned is True


def test_manage_users_also_allows_a_ban(app, env):
    """Either permission is enough: `ban users` or `manage users`."""
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(actor, 'manage users')

    post_user_ban(token(actor), {'person_id': target.id, 'reason': 'spam'})

    assert target.banned is True


def test_somebody_without_the_permission_may_not_ban(app, env):
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env

    with pytest.raises(Exception):
        post_user_ban(token(actor), {'person_id': target.id, 'reason': 'x'})

    assert target.banned is False


def test_nobody_bans_themselves(app, env):
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(actor, 'ban users')

    with pytest.raises(Exception) as refused:
        post_user_ban(token(actor), {'person_id': actor.id, 'reason': 'x'})

    assert str(refused.value) == 'cannot_ban_self'
    assert actor.banned is False


def test_banning_somebody_who_does_not_exist(app, env):
    """Refused by name, not with an AttributeError on the missing row."""
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(actor, 'ban users')

    with pytest.raises(Exception) as refused:
        post_user_ban(token(actor), {'person_id': 999999, 'reason': 'x'})

    assert str(refused.value) == 'person not found'


def test_an_account_is_unbanned(app, env):
    from app.api.alpha.utils.user import post_user_ban, post_user_unban

    actor, target = env
    give(actor, 'ban users')
    post_user_ban(token(actor), {'person_id': target.id, 'reason': 'spam'})

    post_user_unban(token(actor), {'person_id': target.id})

    assert target.banned is False


def test_somebody_without_the_permission_may_not_unban(app, env):
    from app.api.alpha.utils.user import post_user_unban

    actor, target = env
    target.banned = True
    db.session.commit()

    with pytest.raises(Exception):
        post_user_unban(token(actor), {'person_id': target.id})

    assert target.banned is True


def test_manage_users_alone_does_not_unban_as_the_web_refuses_it(app, env):
    """The web's profile page asks for 'ban users' to unban (app.permissions.unban_refusal), and the API must not be
    looser.
    """
    from app.api.alpha.utils.user import post_user_unban

    actor, target = env
    give(actor, 'manage users')
    target.banned = True
    db.session.commit()

    with pytest.raises(Exception):
        post_user_unban(token(actor), {'person_id': target.id})

    assert target.banned is True


def test_nobody_unbans_themselves(app, env):
    from app.api.alpha.utils.user import post_user_unban

    actor, target = env
    give(actor, 'ban users')

    with pytest.raises(Exception) as refused:
        post_user_unban(token(actor), {'person_id': actor.id})

    assert str(refused.value) == 'cannot_unban_self'


def test_unbanning_somebody_who_does_not_exist(app, env):
    from app.api.alpha.utils.user import post_user_unban

    actor, target = env
    give(actor, 'ban users')

    with pytest.raises(Exception) as refused:
        post_user_unban(token(actor), {'person_id': 999999})

    assert str(refused.value) == 'person not found'


def make_admin(user):
    """`User.is_admin()` looks for a role named 'Admin', not for a permission."""
    role = Role.query.filter_by(name='Admin').first() or Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return user


def test_an_administrator_cannot_be_banned_by_staff(app, env):
    """Only an admin may ban an admin, whatever permission the caller holds."""
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(actor, 'ban users')
    make_admin(target)

    with pytest.raises(Exception) as refused:
        post_user_ban(token(actor), {'person_id': target.id, 'reason': 'because'})

    assert str(refused.value) == 'cannot_ban_admin'
    assert target.banned is False


def test_an_administrator_can_be_banned_by_another(app, env):
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(make_admin(actor), 'ban users')  # a real Admin role carries it
    make_admin(target)

    post_user_ban(token(actor), {'person_id': target.id, 'reason': 'because'})

    assert target.banned is True


def test_nobody_bans_user_1(app, env, api_baseline):
    """Not even another admin may ban the founder."""
    from app.api.alpha.utils.user import post_user_ban

    actor, target = env
    give(make_admin(actor), 'ban users')
    founder = api_baseline.user1

    with pytest.raises(Exception) as refused:
        post_user_ban(token(actor), {'person_id': founder.id, 'reason': 'because'})

    assert str(refused.value) == 'cannot_ban_admin'
    assert founder.banned is False


def test_good_credentials_verify(app, env):
    from app.api.alpha.utils.user import post_user_verify_credentials

    actor, target = env
    target.set_password('a-good-password')
    db.session.commit()

    assert post_user_verify_credentials({'username': target.user_name,
                                         'password': 'a-good-password'}) == {}


def test_an_email_address_verifies_too(app, env):
    from app.api.alpha.utils.user import post_user_verify_credentials

    actor, target = env
    target.email = 'target@example.com'
    target.set_password('a-good-password')
    db.session.commit()

    assert post_user_verify_credentials({'username': 'Target@Example.com',
                                         'password': 'a-good-password'}) == {}


def test_a_wrong_password_does_not_verify(app, env):
    from app.api.alpha.utils.user import post_user_verify_credentials

    actor, target = env
    target.set_password('a-good-password')
    db.session.commit()

    with pytest.raises(BlockingIOError):
        post_user_verify_credentials({'username': target.user_name,
                                      'password': 'the-wrong-password'})


def test_a_name_nobody_holds_does_not_verify(app, env):
    from app.api.alpha.utils.user import post_user_verify_credentials

    actor, target = env

    with pytest.raises(BlockingIOError):
        post_user_verify_credentials({'username': 'nobody',
                                      'password': 'a-good-password'})


def test_a_banned_account_does_not_verify(app, env):
    """The API's login refuses a banned account in the same words as a wrong password, so this endpoint must not tell
    the two apart.
    """
    from app.api.alpha.utils.user import post_user_verify_credentials

    actor, target = env
    target.set_password('a-good-password')
    target.banned = True
    db.session.commit()

    with pytest.raises(BlockingIOError):
        post_user_verify_credentials({'username': target.user_name,
                                      'password': 'a-good-password'})


def test_the_founder_still_verifies_when_banned(app, env):
    """The login makes the same exception: whoever set the instance up keeps a way back in."""
    from app.api.alpha.utils.user import post_user_verify_credentials

    actor, target = env
    founder = db.session.get(User, 1)
    founder.set_password('a-good-password')
    founder.banned = True
    db.session.commit()

    assert post_user_verify_credentials({'username': founder.user_name,
                                         'password': 'a-good-password'}) == {}


def test_an_account_is_blocked_and_unblocked(app, env):
    from app.api.alpha.utils.user import post_user_block

    actor, target = env

    blocked = post_user_block(token(actor), {'person_id': target.id,
                                             'block': True})
    assert blocked['person_view']['person']['id'] == target.id
    assert UserBlock.query.filter_by(blocker_id=actor.id,
                                     blocked_id=target.id).first() is not None

    post_user_block(token(actor), {'person_id': target.id, 'block': False})
    assert UserBlock.query.filter_by(blocker_id=actor.id,
                                     blocked_id=target.id).first() is None


def test_an_account_is_subscribed_to_and_away_from(app, env):
    from app.api.alpha.utils.user import put_user_subscribe

    actor, target = env

    subscribed = put_user_subscribe(token(actor), {'person_id': target.id,
                                                   'subscribe': True})
    assert subscribed['subscribed'] is True

    unsubscribed = put_user_subscribe(token(actor), {'person_id': target.id,
                                                     'subscribe': False})
    assert unsubscribed['subscribed'] is False


def test_an_account_is_followed_and_unfollowed(app, env):
    from app.api.alpha.utils.user import post_user_follow, post_user_unfollow

    actor, target = env

    assert post_user_follow(token(actor), {'user_id': target.id}) == \
        {'ok': 'ok'}
    assert post_user_unfollow(token(actor), {'user_id': target.id}) == \
        {'ok': 'ok'}


def test_logging_out_revokes_the_token(app, env):
    from app.api.alpha.utils.user import post_user_logout

    actor, target = env
    auth = token(actor)

    assert post_user_logout(auth) == {'success': True}

    jti = jwt.decode(auth[7:], current_app.config['SECRET_KEY'],
                     algorithms=['HS256'])['jti']
    assert RevokedToken.query.filter_by(jti=jti).first() is not None


def test_logging_out_twice_revokes_it_once(app, env):
    from app.api.alpha.utils.user import post_user_logout

    actor, target = env
    auth = token(actor)

    post_user_logout(auth)
    post_user_logout(auth)

    assert RevokedToken.query.count() == 1


@pytest.mark.parametrize('auth', [None, '', 'not-a-bearer-token',
                                  'Bearer not-a-jwt'])
def test_logging_out_without_a_usable_token(app, env, auth):
    from app.api.alpha.utils.user import post_user_logout

    actor, target = env

    with pytest.raises(Exception) as refused:
        post_user_logout(auth)

    assert str(refused.value) == 'incorrect_login'


def test_a_token_with_no_jti_is_refused_at_logout(app, env):
    """A token without a `jti` cannot be revoked, so logout refuses it rather than claim success."""
    from app.api.alpha.utils.user import post_user_logout

    actor, target = env
    without_jti = jwt.encode({'sub': str(actor.id), 'iss': 'test'},
                             current_app.config['SECRET_KEY'],
                             algorithm='HS256')

    with pytest.raises(Exception) as refused:
        post_user_logout(f'Bearer {without_jti}')

    assert str(refused.value) == 'incorrect_login'
    assert RevokedToken.query.count() == 0


def test_every_login_token_carries_a_jti(app, env):
    """`encode_jwt_token` makes every login token, so all of them can be revoked at logout."""
    actor, target = env

    decoded = jwt.decode(actor.encode_jwt_token(), current_app.config['SECRET_KEY'],
                         algorithms=['HS256'])

    assert decoded['jti']


@pytest.mark.parametrize('path,method', [('/api/alpha/user/register', 'post'),
                                         ('/api/alpha/user/get_captcha', 'get')])
def test_the_documented_path_resolves(app, env, path, method):
    """Routes here are registered relative to the blueprint's prefix, so one that repeats `/api/alpha` would be 404 at
    its documented path.
    """
    actor, target = env
    client = app.test_client()

    with patch('app.api.alpha.routes.enable_api', return_value=True):
        response = getattr(client, method)(path, json={})

    assert response.status_code != 404


@pytest.mark.parametrize('path,method',
                         [('/api/alpha/api/alpha/user/register', 'post'),
                          ('/api/alpha/api/alpha/user/get_captcha', 'get')])
def test_the_doubled_path_is_gone(app, env, path, method):
    actor, target = env
    client = app.test_client()

    with patch('app.api.alpha.routes.enable_api', return_value=True):
        response = getattr(client, method)(path, json={})

    assert response.status_code == 404


def test_a_note_is_mine_alone(app, env):
    from app.api.alpha.utils.user import post_user_set_note

    actor, target = env
    somebody_else = db.session.get(User, 1)
    post_user_set_note(token(somebody_else), {'person_id': target.id,
                                              'note': 'their note'})

    post_user_set_note(token(actor), {'person_id': target.id,
                                      'note': 'my note'})

    assert UserNote.query.filter_by(user_id=somebody_else.id,
                                    target_id=target.id).one().body == \
        'their note'
    assert UserNote.query.filter_by(user_id=actor.id,
                                    target_id=target.id).one().body == 'my note'
