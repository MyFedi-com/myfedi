"""Who moderates a community, who owns it, and what a member can set there: the sidebar fragment, the moderator and
owner pages, kicking, the membership form and a member's own flair (app/community/routes.py).

`login_required` checks the CSRF token only on a POST, so every route that changes something must refuse a GET. The
sticky and vote routes of the post blueprint are here for the same reason.

`env` gives a client signed in as `owner`. Tests that act as somebody else use `as_user`.
"""
from unittest.mock import patch

import pytest

from app import db
from app.constants import SRC_WEB
from app.models import (Community, CommunityFlair, CommunityFlairBlock,
                        CommunityMember, Instance, Language, Post, Site, User,
                        UserFlair)
from tests.factories import (make_community, make_community_member,
                             make_instance, make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made if it is missing."""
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


@pytest.fixture
def env(app, db_session):
    """`owner` owns `first` and `member` belongs to it. `second` is there to ask what one community's page does with
    another's data.
    """
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # user 1 is an admin
    owner = make_user(local, 'owner', local=True)
    member = make_user(local, 'member', local=True)
    first = make_community('first')
    second = make_community('second')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    ownership = make_community_member(owner, first)
    ownership.is_moderator = True
    ownership.is_owner = True
    make_community_member(member, first)
    make_community_member(member, second)
    db.session.commit()
    client = app.test_client()
    login(client, owner)
    return client, first, second, owner, member


def as_user(app, user):
    client = app.test_client()
    login(client, user)
    return client


def flair_in(community, name):
    flair = CommunityFlair(community_id=community.id, flair=name,
                           text_color='#000000', background_color='#ffffff')
    db.session.add(flair)
    db.session.commit()
    return flair


def moderates(user, community):
    membership = CommunityMember.query.filter_by(user_id=user.id,
                                                 community_id=community.id).first()
    return membership is not None and membership.is_moderator


def test_the_sidebar_renders_a_public_community(app, env):
    client, first, second, owner, member = env
    first.description_html = '<p>Everyone welcome</p>'
    db.session.commit()

    response = app.test_client().get(f'/community/get_sidebar/{first.id}')

    assert response.status_code == 200
    assert b'Everyone welcome' in response.data


def test_the_sidebar_of_a_private_community_is_refused(app, env):
    """The fragment holds the title and description, so it needs the same check as the community page."""
    client, first, second, owner, member = env
    first.private = True
    first.title = 'Secret Community'
    first.description_html = '<p>Members only, please</p>'
    db.session.commit()

    response = app.test_client().get(f'/community/get_sidebar/{first.id}')

    assert response.status_code == 403
    assert b'Members only' not in response.data
    assert b'Secret Community' not in response.data


def test_a_member_still_sees_a_private_communitys_sidebar(app, env):
    client, first, second, owner, member = env
    first.private = True
    first.description_html = '<p>Members only, please</p>'
    db.session.commit()

    response = as_user(app, member).get(f'/community/get_sidebar/{first.id}')

    assert response.status_code == 200
    assert b'Members only' in response.data


def test_the_sidebar_of_a_banned_community_is_not_found(app, env):
    client, first, second, owner, member = env
    first.banned = True
    db.session.commit()

    response = app.test_client().get(f'/community/get_sidebar/{first.id}')

    assert response.status_code == 404


def test_the_sidebar_of_an_unknown_community_is_not_found(app, env):
    response = app.test_client().get('/community/get_sidebar/9999')

    assert response.status_code == 404


def test_the_owner_sees_the_moderator_list(app, env):
    client, first, second, owner, member = env

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/community/community/{first.id}/moderators')

    assert response.status_code == 200
    assert [m.id for m in render.call_args.kwargs['moderators']] == [owner.id]
    assert render.call_args.kwargs['is_owner'] is True


def test_an_owner_who_is_not_a_moderator_still_sees_the_list(app, env):
    """`Community.is_moderator()` counts owners too, whether or not their `is_moderator` column is set. Nothing else
    here builds an owner without it.
    """
    client, first, second, owner, member = env
    ownership = CommunityMember.query.filter_by(user_id=owner.id,
                                                community_id=first.id).first()
    ownership.is_moderator = False
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/community/community/{first.id}/moderators')

    assert response.status_code == 200
    assert render.call_args.kwargs['is_owner'] is True


def test_a_moderator_sees_the_list_without_being_the_owner(app, env):
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = as_user(app, member).get(
            f'/community/community/{first.id}/moderators')

    assert response.status_code == 200
    assert render.call_args.kwargs['is_owner'] is False


def test_an_ordinary_member_is_refused_the_moderator_list(app, env):
    client, first, second, owner, member = env

    response = as_user(app, member).get(
        f'/community/community/{first.id}/moderators')

    assert response.status_code == 401


def test_a_banned_moderator_is_not_listed(app, env):
    """Banned from the instance, that is."""
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    member.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/community/{first.id}/moderators')

    assert member.id not in [m.id for m in render.call_args.kwargs['moderators']]


def test_an_unknown_community_has_no_moderator_list(app, env):
    client, first, second, owner, member = env

    response = client.get('/community/community/9999/moderators')

    assert response.status_code == 404


def test_a_banned_user_cannot_read_the_moderator_list(app, env):
    client, first, second, owner, member = env
    owner.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/community/{first.id}/moderators')

    assert render.call_args is None


def test_the_owner_can_add_a_moderator(app, env):
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/moderators/add/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 302
    assert moderates(member, first)


def test_adding_a_moderator_is_not_a_get(app, env):
    """With a GET, an owner who loaded `<img src=".../moderators/add/123">` would promote account 123."""
    client, first, second, owner, member = env

    response = client.get(
        f'/community/community/{first.id}/moderators/add/{member.id}')

    assert response.status_code == 405
    assert not moderates(member, first)


def test_the_find_page_adds_a_moderator_with_a_post_form(app, env):
    """The route accepts only POST, so a plain link to it would answer 405. The test submits the form the page offers.
    """
    import re
    client, first, second, owner, member = env
    token = csrf(app, client)   # first: rendering a page caches a token on g, which generate_csrf then reuses

    html = client.post(f'/community/community/{first.id}/moderators/find',
                       data={'user_name': member.user_name, 'csrf_token': token}).get_data(as_text=True)

    add_url = f'/community/community/{first.id}/moderators/add/{member.id}'
    assert f'href="{add_url}"' not in html
    form = re.search(rf'<form method="post" action="{re.escape(add_url)}".*?</form>', html, re.DOTALL)
    assert form and 'name="csrf_token"' in form.group(0)

    response = client.post(add_url, data={'csrf_token': token})

    assert response.status_code == 302
    assert moderates(member, first)


def test_a_non_owner_cannot_add_a_moderator(app, env):
    """`add_mod_to_community` raises Exception('no_permission'), which the route has to turn into a 401."""
    client, first, second, owner, member = env
    outsider = make_user(instance(), 'outsider', local=True)
    db.session.commit()
    other = as_user(app, outsider)
    token = csrf(app, other)

    response = other.post(
        f'/community/community/{first.id}/moderators/add/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 401
    assert not moderates(member, first)


def test_adding_a_moderator_to_an_unknown_community_is_a_404(app, env):
    """The shared function raises NoResultFound here, not the exception it raises for a refusal."""
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post(
        f'/community/community/9999/moderators/add/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 404


def test_adding_an_unknown_user_as_a_moderator_is_a_404(app, env):
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/moderators/add/9999',
        data={'csrf_token': token})

    assert response.status_code == 404


def test_a_banned_user_cannot_add_a_moderator(app, env):
    client, first, second, owner, member = env
    owner.banned = True
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{first.id}/moderators/add/{member.id}',
                data={'csrf_token': token})

    assert not moderates(member, first)


def test_the_new_moderator_is_told(app, env):
    from app.models import Notification

    client, first, second, owner, member = env
    token = csrf(app, client)

    client.post(f'/community/community/{first.id}/moderators/add/{member.id}',
                data={'csrf_token': token})

    notifications = Notification.query.filter_by(user_id=member.id).all()
    assert len(notifications) == 1
    assert 'moderator' in notifications[0].title


def test_the_owner_can_remove_a_moderator(app, env):
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    db.session.commit()
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/moderators/remove/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 302
    assert not moderates(member, first)


def test_a_non_owner_cannot_remove_a_moderator(app, env):
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    db.session.commit()
    outsider = make_user(instance(), 'outsider', local=True)
    db.session.commit()
    other = as_user(app, outsider)
    token = csrf(app, other)

    response = other.post(
        f'/community/community/{first.id}/moderators/remove/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 401
    assert moderates(member, first)


def test_the_last_owner_cannot_be_removed(app, env):
    """For a web caller the shared function flashes and returns, so the route redirects as it does after a removal.
    Only the message tells the two apart.
    """
    client, first, second, owner, member = env
    token = csrf(app, client)

    with patch('app.shared.community.flash') as flashed:
        response = client.post(
            f'/community/community/{first.id}/moderators/remove/{owner.id}',
            data={'csrf_token': token})

    assert response.status_code == 302
    assert moderates(owner, first)
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'must have one or more owners' in messages


def test_removing_someone_who_is_not_a_moderator_says_so(app, env):
    """Another refusal that looks like a success but for the message."""
    client, first, second, owner, member = env
    token = csrf(app, client)

    with patch('app.shared.community.flash') as flashed:
        response = client.post(
            f'/community/community/{first.id}/moderators/remove/{member.id}',
            data={'csrf_token': token})

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'not a moderator of this community' in messages


def test_the_owner_can_promote_a_moderator_to_owner(app, env):
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    db.session.commit()
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/make_owner/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 302
    db.session.refresh(membership)
    assert membership.is_owner is True


def test_someone_who_is_not_a_moderator_cannot_be_made_owner(app, env):
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/make_owner/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 401


def test_a_non_owner_cannot_grant_ownership(app, env):
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    db.session.commit()
    other = as_user(app, member)
    token = csrf(app, other)

    response = other.post(
        f'/community/community/{first.id}/make_owner/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 401
    db.session.refresh(membership)
    assert membership.is_owner is False


def test_the_owner_can_search_for_a_moderator(app, env):
    client, first, second, owner, member = env
    token = csrf(app, client)

    with patch('app.community.routes.find_potential_moderators',
               return_value=[member]) as find:
        with patch('app.community.routes.render_template',
                   return_value='rendered') as render:
            response = client.post(
                f'/community/community/{first.id}/moderators/find',
                data={'user_name': 'member', 'submit': 'Find',
                      'csrf_token': token})

    assert response.status_code == 200
    assert find.call_args.args == ('member',)
    assert render.call_args.kwargs['potential_moderators'] == [member]


def test_the_search_page_opens_empty(app, env):
    """It must not open with a list of everybody."""
    client, first, second, owner, member = env

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/community/{first.id}/moderators/find')

    assert render.call_args.kwargs['potential_moderators'] is None


def test_a_non_owner_cannot_search_for_a_moderator(app, env):
    """The search looks up accounts, so the refusal has to come before it."""
    client, first, second, owner, member = env
    other = as_user(app, member)

    response = other.get(f'/community/community/{first.id}/moderators/find')

    assert response.status_code == 401


def test_an_unknown_community_has_no_moderator_search(app, env):
    client, first, second, owner, member = env

    response = client.get('/community/community/9999/moderators/find')

    assert response.status_code == 404


def test_an_admin_can_kick_a_member(app, env):
    client, first, second, owner, member = env
    admin = as_user(app, db.session.get(User, 1))
    token = csrf(app, admin)

    response = admin.post(f'/community/community/{first.id}/{member.id}/kick_user_community',
                          data={'csrf_token': token})

    assert response.status_code == 302
    assert CommunityMember.query.filter_by(user_id=member.id,
                                           community_id=first.id).first() is None


def test_an_owner_cannot_kick_a_member(app, env):
    """Kicking undoes a membership the user chose, which is not the same as banning them. Only a role that administers
    all communities may do it, not an owner or a moderator.
    """
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post(f'/community/community/{first.id}/{member.id}/kick_user_community',
                           data={'csrf_token': token})

    assert response.status_code == 401
    assert CommunityMember.query.filter_by(user_id=member.id,
                                           community_id=first.id).first() is not None


def test_kicking_from_an_unknown_community_is_a_404(app, env):
    client, first, second, owner, member = env
    admin = as_user(app, db.session.get(User, 1))
    token = csrf(app, admin)

    response = admin.post(f'/community/community/9999/{member.id}/kick_user_community',
                          data={'csrf_token': token})

    assert response.status_code == 404


def test_kicking_an_unknown_user_is_a_404(app, env):
    client, first, second, owner, member = env
    admin = as_user(app, db.session.get(User, 1))
    token = csrf(app, admin)

    response = admin.post(f'/community/community/{first.id}/9999/kick_user_community',
                          data={'csrf_token': token})

    assert response.status_code == 404


def test_the_membership_form_offers_this_communitys_flair(app, env):
    client, first, second, owner, member = env
    mine = flair_in(first, 'Question')
    flair_in(second, 'Meta')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = as_user(app, member).get(
            f'/community/{first.id}/membership')

    assert response.status_code == 200
    assert [(choice.value, choice.label) for choice in render.call_args.kwargs['form'].block_flair.choices] == \
        [(mine.id, 'Question')]


def test_the_membership_form_shows_only_this_communitys_blocks(app, env):
    """A flair id from another community is not among this form's choices, so a form filled in with one could not be
    saved.
    """
    client, first, second, owner, member = env
    elsewhere = flair_in(second, 'Meta')
    flair_in(first, 'Question')
    db.session.add(CommunityFlairBlock(user_id=member.id,
                                       community_id=second.id,
                                       community_flair_id=elsewhere.id))
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        as_user(app, member).get(f'/community/{first.id}/membership')

    assert render.call_args.kwargs['form'].block_flair.data == []


def test_the_membership_form_shows_the_blocks_that_are_this_communitys(app,
                                                                        env):
    client, first, second, owner, member = env
    mine = flair_in(first, 'Question')
    db.session.add(CommunityFlairBlock(user_id=member.id,
                                       community_id=first.id,
                                       community_flair_id=mine.id))
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        as_user(app, member).get(f'/community/{first.id}/membership')

    assert render.call_args.kwargs['form'].block_flair.data == [mine.id]


def test_saving_the_membership_form_replaces_this_communitys_blocks(app, env):
    client, first, second, owner, member = env
    mine = flair_in(first, 'Question')
    other = flair_in(first, 'Discussion')
    db.session.add(CommunityFlairBlock(user_id=member.id,
                                       community_id=first.id,
                                       community_flair_id=mine.id))
    db.session.commit()
    client = as_user(app, member)
    token = csrf(app, client)

    response = client.post(f'/community/{first.id}/membership',
                           data={'block_flair': [str(other.id)],
                                 'submit': 'Save', 'csrf_token': token})

    assert response.status_code == 302
    blocks = CommunityFlairBlock.query.filter_by(user_id=member.id).all()
    assert [b.community_flair_id for b in blocks] == [other.id]


def test_saving_does_not_touch_another_communitys_blocks(app, env):
    client, first, second, owner, member = env
    flair_in(first, 'Question')
    elsewhere = flair_in(second, 'Meta')
    db.session.add(CommunityFlairBlock(user_id=member.id,
                                       community_id=second.id,
                                       community_flair_id=elsewhere.id))
    db.session.commit()
    client = as_user(app, member)
    token = csrf(app, client)

    client.post(f'/community/{first.id}/membership',
                data={'submit': 'Save', 'csrf_token': token})

    remaining = CommunityFlairBlock.query.filter_by(user_id=member.id).all()
    assert [(b.community_id, b.community_flair_id) for b in remaining] == [
        (second.id, elsewhere.id)]


def test_the_membership_page_of_an_unknown_community_is_a_404(app, env):
    client, first, second, owner, member = env

    response = client.get('/community/9999/membership')

    assert response.status_code == 404


def test_a_member_can_set_their_flair(app, env):
    client, first, second, owner, member = env
    client = as_user(app, member)
    token = csrf(app, client)

    response = client.post(f'/community/{first.name}/my_flair',
                           data={'my_flair': 'Regular', 'submit': 'Save',
                                 'csrf_token': token})

    assert response.status_code == 302
    flair = UserFlair.query.filter_by(user_id=member.id,
                                      community_id=first.id).one()
    assert flair.flair == 'Regular'


def test_setting_flair_again_replaces_it(app, env):
    client, first, second, owner, member = env
    db.session.add(UserFlair(user_id=member.id, community_id=first.id,
                             flair='Old'))
    db.session.commit()
    client = as_user(app, member)
    token = csrf(app, client)

    client.post(f'/community/{first.name}/my_flair',
                data={'my_flair': 'New', 'submit': 'Save',
                      'csrf_token': token})

    flair = UserFlair.query.filter_by(user_id=member.id,
                                      community_id=first.id).one()
    assert flair.flair == 'New'


def test_clearing_flair_deletes_the_row(app, env):
    """A blank flair would be shown as an empty badge next to the name."""
    client, first, second, owner, member = env
    db.session.add(UserFlair(user_id=member.id, community_id=first.id,
                             flair='Old'))
    db.session.commit()
    client = as_user(app, member)
    token = csrf(app, client)

    client.post(f'/community/{first.name}/my_flair',
                data={'my_flair': '   ', 'submit': 'Save',
                      'csrf_token': token})

    assert UserFlair.query.filter_by(user_id=member.id,
                                     community_id=first.id).first() is None


def test_the_flair_form_opens_on_the_stored_value(app, env):
    client, first, second, owner, member = env
    db.session.add(UserFlair(user_id=member.id, community_id=first.id,
                             flair='Regular'))
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        as_user(app, member).get(f'/community/{first.name}/my_flair')

    assert render.call_args.kwargs['form'].my_flair.data == 'Regular'


def test_the_flair_form_opens_empty_for_someone_with_none(app, env):
    client, first, second, owner, member = env

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        as_user(app, member).get(f'/community/{first.name}/my_flair')

    assert render.call_args.kwargs['form'].my_flair.data is None


def test_flair_in_an_unknown_community_is_a_404(app, env):
    client, first, second, owner, member = env

    response = client.get('/community/nonexistent/my_flair')

    assert response.status_code == 404


@pytest.fixture
def a_post(app, env):
    client, first, second, owner, member = env
    post = make_post(first, owner, 'https://test.piefed.local/p/1',
                     title='a post')
    db.session.commit()
    return post


def test_stickying_a_post_is_not_a_get(app, env, a_post):
    """With a GET, a moderator who loaded `<img src="/post/1/sticky/yes">` would sticky that post."""
    client, first, second, owner, member = env

    response = client.get(f'/post/{a_post.id}/sticky/yes')

    assert response.status_code == 405
    db.session.refresh(a_post)
    assert a_post.sticky is False


def test_a_moderator_can_still_sticky_a_post(app, env, a_post):
    client, first, second, owner, member = env
    token = csrf(app, client)

    with patch('app.shared.post.sticky_post') as sticky:
        response = client.post(f'/post/{a_post.id}/sticky/yes',
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert sticky.call_args.args == (a_post.id, True, SRC_WEB)


def test_voting_is_not_a_get(app, env, a_post):
    """With a GET, `<img src="/post/1/upvote/default">` on any page would cast the vote of whoever loaded it."""
    client, first, second, owner, member = env

    response = as_user(app, member).get(f'/post/{a_post.id}/upvote/default')

    assert response.status_code == 405


def test_voting_by_post_still_works(app, env, a_post):
    client, first, second, owner, member = env
    # validation_required and approval_required redirect an unverified account before the route runs
    member.verified = True
    member.private_key = 'a private key'
    db.session.commit()
    voter = as_user(app, member)
    token = csrf(app, voter)

    with patch('app.shared.post.vote_for_post',
               return_value='voted') as vote:
        response = voter.post(f'/post/{a_post.id}/upvote/default',
                              data={'csrf_token': token})

    assert response.status_code == 200
    assert vote.call_args.args[0] == a_post.id
    assert vote.call_args.args[1] == 'upvote'


def owner_of(user, community):
    membership = CommunityMember.query.filter_by(user_id=user.id,
                                                 community_id=community.id).first()
    return membership is not None and membership.is_owner


def make_owner(user, community):
    membership = CommunityMember.query.filter_by(user_id=user.id,
                                                 community_id=community.id).first()
    membership.is_moderator = True
    membership.is_owner = True
    db.session.commit()
    return membership


def test_an_owner_can_stand_down_when_someone_else_owns_it_too(app, env):
    client, first, second, owner, member = env
    make_owner(member, first)
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/remove_owner/{owner.id}',
        data={'csrf_token': token})

    assert response.status_code == 302
    assert not owner_of(owner, first)
    assert owner_of(member, first)


def test_an_owner_cannot_remove_a_co_owner(app, env):
    """The Owner, 2026-12-29: co-owners may not remove each other. The shared function flashes the refusal and the
    route redirects, as for the last owner."""
    client, first, second, owner, member = env
    make_owner(member, first)
    token = csrf(app, client)

    with patch('app.shared.community.flash') as flashed:
        response = client.post(f'/community/community/{first.id}/moderators/remove/{member.id}',
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert moderates(member, first) and owner_of(member, first)
    assert [call.args for call in flashed.call_args_list] == \
        [('Only a site admin, or the owner themselves, can remove an owner of this community.', 'error')]


def test_an_owner_steps_down_as_a_moderator_while_another_owns_it(app, env):
    client, first, second, owner, member = env
    make_owner(member, first)
    token = csrf(app, client)

    response = client.post(f'/community/community/{first.id}/moderators/remove/{owner.id}',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert not moderates(owner, first) and not owner_of(owner, first)
    assert owner_of(member, first)


def test_the_last_owner_cannot_stand_down(app, env):
    """A community with no owner has nobody who can appoint one."""
    client, first, second, owner, member = env
    token = csrf(app, client)

    with patch('app.community.routes.flash') as flashed:
        response = client.post(
            f'/community/community/{first.id}/remove_owner/{owner.id}',
            data={'csrf_token': token})

    assert response.status_code == 302
    assert owner_of(owner, first)
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'must have one or more owners' in messages


def test_an_owner_cannot_remove_another_owner(app, env):
    """An ordinary owner may only remove themselves."""
    client, first, second, owner, member = env
    make_owner(member, first)
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/remove_owner/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 401
    assert owner_of(member, first)


def test_an_admin_can_remove_an_owner(app, env):
    client, first, second, owner, member = env
    make_owner(member, first)
    admin = as_user(app, db.session.get(User, 1))
    token = csrf(app, admin)

    response = admin.post(
        f'/community/community/{first.id}/remove_owner/{member.id}',
        data={'csrf_token': token})

    assert response.status_code == 302
    assert not owner_of(member, first)


def test_a_stranger_cannot_remove_an_owner(app, env):
    client, first, second, owner, member = env
    outsider = make_user(instance(), 'outsider', local=True)
    db.session.commit()
    other = as_user(app, outsider)
    token = csrf(app, other)

    response = other.post(
        f'/community/community/{first.id}/remove_owner/{owner.id}',
        data={'csrf_token': token})

    assert response.status_code == 401
    assert owner_of(owner, first)


def test_removing_the_owner_of_an_unknown_community_is_a_404(app, env):
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post('/community/community/9999/remove_owner/1',
                           data={'csrf_token': token})

    assert response.status_code == 404


def test_removing_an_unknown_owner_is_a_404(app, env):
    client, first, second, owner, member = env
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{first.id}/remove_owner/9999',
        data={'csrf_token': token})

    assert response.status_code == 404


def test_a_banned_user_cannot_grant_ownership(app, env):
    """`member` is made a moderator first, so that without the ban check the request would succeed."""
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    owner.banned = True
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{first.id}/make_owner/{member.id}',
                data={'csrf_token': token})

    assert not owner_of(member, first)


def test_a_banned_owner_cannot_stand_down(app, env):
    """The owner acts on their own account, because a request aimed at another owner is refused with or without the ban
    check.
    """
    client, first, second, owner, member = env
    make_owner(member, first)  # a second owner, so standing down is allowed
    owner.banned = True
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{first.id}/remove_owner/{owner.id}',
                data={'csrf_token': token})

    assert owner_of(owner, first)


def test_a_banned_user_cannot_search_for_a_moderator(app, env):
    client, first, second, owner, member = env
    owner.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/community/{first.id}/moderators/find')

    assert render.call_args is None


def test_a_banned_user_cannot_remove_a_moderator(app, env):
    client, first, second, owner, member = env
    membership = CommunityMember.query.filter_by(user_id=member.id,
                                                 community_id=first.id).first()
    membership.is_moderator = True
    owner.banned = True
    db.session.commit()
    token = csrf(app, client)

    client.post(
        f'/community/community/{first.id}/moderators/remove/{member.id}',
        data={'csrf_token': token})

    assert moderates(member, first)
