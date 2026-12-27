"""The feed functions of the API (app/api/alpha/utils/feed.py): listing, reading, following, creating, editing and
deleting feeds, and who may do each. They are called directly with a bearer token.
"""
import pytest
from flask import g

from app import db
from app.api.alpha.utils.feed import get_feed, put_feed
from app.models import Feed, FeedItem, FeedMember, Site, SiteDomain, User
from app.storefront import clear_domain_cache
from tests.factories import (make_community, make_community_member,
                             make_instance, make_local_feed, make_user)


def token(user):
    return f'Bearer {user.encode_jwt_token()}'


def a_feed(owner, name='afeed', public=True, **columns):
    feed = make_local_feed(name, public=public)
    feed.user_id = owner.id
    feed.ap_domain = 'test.piefed.local'
    for column, value in columns.items():
        setattr(feed, column, value)
    db.session.commit()
    return feed


def in_feed(feed, community):
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    feed.num_communities = (feed.num_communities or 0) + 1
    db.session.commit()
    return community


@pytest.fixture
def env(app, api_baseline):
    """`owner` has a public feed and a private one; `stranger` has neither."""
    g.admin_ids = []
    g.site = db.session.get(Site, 1)  # edit_feed reads it
    # `edit_feed` leaves the NSFW and NSFL flags unset on a site that doesn't allow them
    g.site.enable_nsfw = True
    g.site.enable_nsfl = True
    db.session.commit()
    owner = api_baseline.user2
    stranger = api_baseline.user3
    public = a_feed(owner, 'publicfeed', public=True)
    # A private feed is named `<url>/<owner>`, by `post_feed` and by an edit that makes a feed private
    private = a_feed(owner, f'secretfeed/{owner.user_name.lower()}',
                     public=False)
    return owner, stranger, public, private


def test_a_stranger_may_not_read_a_private_feed(app, env):
    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        get_feed(token(stranger), {'id': private.id})

    assert str(refused.value) == 'feed_not_found'  # as for a feed that does not exist


def test_a_stranger_may_not_follow_a_private_feed(app, env):
    """Following by id must not get around the refusal to show it."""
    from app.api.alpha.utils.feed import post_feed_follow

    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        post_feed_follow(token(stranger), {'feed_id': private.id,
                                           'follow': True})

    assert str(refused.value) == 'could not find feed'  # as for a feed that does not exist
    assert FeedMember.query.filter_by(user_id=stranger.id,
                                      feed_id=private.id).first() is None


def test_following_does_not_make_a_private_feed_readable(app, env):
    from app.api.alpha.utils.feed import post_feed_follow

    owner, stranger, public, private = env

    with pytest.raises(Exception):
        post_feed_follow(token(stranger), {'feed_id': private.id,
                                           'follow': True})

    assert private.subscribed(stranger.id) == 0


def test_the_owner_may_follow_their_own_private_feed(app, env):
    from app.api.alpha.utils.feed import post_feed_follow

    owner, stranger, public, private = env

    post_feed_follow(token(owner), {'feed_id': private.id, 'follow': True})

    assert private.subscribed(owner.id) != 0


def test_anybody_may_follow_a_public_feed(app, env):
    from app.api.alpha.utils.feed import post_feed_follow

    owner, stranger, public, private = env

    post_feed_follow(token(stranger), {'feed_id': public.id, 'follow': True})

    assert FeedMember.query.filter_by(user_id=stranger.id,
                                      feed_id=public.id).first() is not None


def test_somebody_may_always_leave_a_feed(app, env):
    """A feed may be made private after somebody joined it."""
    from app.api.alpha.utils.feed import post_feed_follow

    owner, stranger, public, private = env
    post_feed_follow(token(stranger), {'feed_id': public.id, 'follow': True})
    # An UPDATE, as `join_feed` commits in the call above and an attribute set afterwards did not reach the row that
    # the endpoint reads again
    db.session.query(Feed).filter_by(id=public.id).update({'public': False})
    db.session.commit()
    assert db.session.get(Feed, public.id).public is False

    post_feed_follow(token(stranger), {'feed_id': public.id, 'follow': False})

    assert FeedMember.query.filter_by(user_id=stranger.id,
                                      feed_id=public.id).first() is None


def test_following_a_feed_that_does_not_exist(app, env):
    from app.api.alpha.utils.feed import post_feed_follow

    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        post_feed_follow(token(stranger), {'feed_id': 999999, 'follow': True})

    assert str(refused.value) == 'could not find feed'


def test_a_feed_can_be_read_by_id(app, env):
    owner, stranger, public, private = env

    answer = get_feed(token(stranger), {'id': public.id})

    assert answer['name'] == 'publicfeed'


def test_a_feed_can_be_read_by_name(app, env):
    owner, stranger, public, private = env

    answer = get_feed(token(stranger), {'name': 'publicfeed@test.piefed.local'})

    assert answer['id'] == public.id


def test_a_bare_feed_name_is_the_storefronts_own_feed(app, env):
    """Without an `@`, the name means a feed of the domain the request is for."""
    owner, stranger, public, private = env

    with app.test_request_context('/'):
        assert get_feed(token(stranger), {'name': 'publicfeed'})['id'] == public.id


def test_a_feed_name_with_two_at_signs_is_a_bad_request_not_a_crash(app, env):
    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        get_feed(token(stranger), {'name': 'publicfeed@test.piefed.local@x'})

    assert str(refused.value) == 'invalid_request'


def test_asking_for_no_feed_at_all_is_a_bad_request(app, env):
    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        get_feed(token(stranger), {})

    assert str(refused.value) == 'invalid_request'


def test_a_feed_that_does_not_exist_is_not_found(app, env):
    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        get_feed(token(stranger), {'id': 999999})

    assert str(refused.value) == 'feed_not_found'


def test_the_owner_reads_their_own_private_feed(app, env):
    owner, stranger, public, private = env

    assert get_feed(token(owner), {'id': private.id})['id'] == private.id


def test_an_anonymous_reader_gets_the_public_feed(app, env):
    """There is no user to look up blocked or subscribed communities for."""
    owner, stranger, public, private = env

    assert get_feed(None, {'id': public.id})['id'] == public.id


def test_an_anonymous_reader_is_refused_a_private_feed(app, env):
    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        get_feed(None, {'id': private.id})

    assert str(refused.value) == 'feed_not_found'  # as for a feed that does not exist


def test_the_list_carries_the_public_feeds(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env

    listed = get_feed_list(token(stranger), {})

    assert [f['name'] for f in listed['feeds']] == ['publicfeed']


def test_the_list_leaves_out_somebody_elses_private_feed(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env

    listed = get_feed_list(token(stranger), {})

    assert 'secretfeed' not in ' '.join(f['name'] for f in listed['feeds'])


def test_mine_only_carries_my_own_feeds(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env

    listed = get_feed_list(token(owner), {'mine_only': True})

    assert {f['name'] for f in listed['feeds']} == {
        'publicfeed', f'secretfeed/{owner.user_name.lower()}'}


def test_an_anonymous_reader_sees_the_public_list(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env

    with app.test_request_context('/'):  # no token: the list is the one of the request's domain
        listed = get_feed_list(None, {})

    assert [f['name'] for f in listed['feeds']] == ['publicfeed']


def test_a_child_feed_is_nested_under_its_parent(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env
    a_feed(owner, 'childfeed', public=True, parent_feed_id=public.id)

    listed = get_feed_list(token(stranger), {})

    parent = next(f for f in listed['feeds'] if f['name'] == 'publicfeed')
    assert [c['name'] for c in parent['children']] == ['childfeed']


def test_a_feed_with_no_children_carries_an_empty_list(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env

    listed = get_feed_list(token(stranger), {})

    assert listed['feeds'][0]['children'] == []


def test_the_communities_can_be_left_out_of_the_list(app, env):
    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env
    in_feed(public, make_community('general'))

    with_them = get_feed_list(token(stranger), {})
    without = get_feed_list(token(stranger), {'include_communities': False})

    assert with_them['feeds'][0]['communities'] != []
    assert without['feeds'][0].get('communities', []) == []


def test_a_blocked_community_is_left_out_of_a_feed(app, env):
    from unittest.mock import patch

    from app.api.alpha.utils.feed import get_feed_list

    owner, stranger, public, private = env
    community = in_feed(public, make_community('general'))

    with patch('app.api.alpha.utils.feed.blocked_communities',
               return_value=[community.id]):
        listed = get_feed_list(token(stranger), {})

    assert listed['feeds'][0]['communities'] == []


def test_a_feed_is_created(app, env):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    answer = post_feed(token(stranger), {'name': 'A New Feed',
                                         'title': 'A New Feed'})

    assert answer['name'] == 'a_new_feed'
    assert answer['title'] == 'A New Feed'
    assert Feed.query.filter_by(name='a_new_feed').first().user_id == \
        stranger.id


def test_a_feed_whose_url_is_taken_is_refused_by_name(app, env):
    """`Feed.name` is unique, so without this check the caller would get a database error."""
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    with pytest.raises(Exception, match='A feed with that url already exists'):
        post_feed(token(stranger), {'name': 'publicfeed', 'title': 'Mine now'})

    assert Feed.query.filter_by(name='publicfeed').count() == 1


def test_a_private_feed_is_named_after_its_owner(app, env):
    """Two people may each have a private feed of the same name."""
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    post_feed(token(stranger), {'name': 'mine', 'title': 'Mine',
                                'public': False})

    assert Feed.query.filter_by(
        name=f'mine/{stranger.user_name.lower()}').first() is not None


def test_a_feed_is_created_with_what_it_was_given(app, env):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env
    community = make_community('general')
    db.session.commit()

    answer = post_feed(token(stranger),
                       {'name': 'detailed', 'title': 'Detailed',
                        'description': 'about things', 'nsfw': True,
                        'nsfl': False, 'show_child_posts': True,
                        'communities': community.ap_id or community.name})

    assert answer['description'] == 'about things'
    assert answer['nsfw'] is True
    assert answer['show_posts_from_children'] is True


@pytest.mark.parametrize('flag, switch', [('nsfw', 'enable_nsfw'), ('nsfl', 'enable_nsfl')])
def test_creating_a_flagged_feed_where_the_site_forbids_it_is_refused(app, env, flag, switch):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env
    setattr(g.site, switch, False)

    with pytest.raises(Exception, match=f'{flag}_not_allowed'):
        post_feed(token(stranger), {'name': 'flagged', 'title': 'Flagged', flag: True})

    assert Feed.query.filter_by(name='flagged').first() is None


def test_a_feed_is_edited(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env

    answer = put_feed(token(owner), {'feed_id': public.id,
                                     'title': 'A Better Title'})

    assert answer['title'] == 'A Better Title'


def test_editing_keeps_what_was_not_sent(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    public.description = 'the original description'
    public.nsfw = True
    db.session.commit()

    answer = put_feed(token(owner), {'feed_id': public.id,
                                     'title': 'A Better Title'})

    assert answer['description'] == 'the original description'
    assert answer['nsfw'] is True


def test_editing_keeps_the_communities_that_were_not_sent(app, env):
    """Without this a change of title would empty the feed."""
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    community = in_feed(public, make_community('general'))

    put_feed(token(owner), {'feed_id': public.id, 'title': 'A Better Title'})

    assert FeedItem.query.filter_by(feed_id=public.id,
                                    community_id=community.id).first() \
        is not None


def test_editing_keeps_another_domains_community_not_its_namesake(app, env):
    """Two local domains may each have a community with the same name, so the rebuilt list has to name each by its own
    domain.
    """
    owner, stranger, public, private = env
    if db.session.query(SiteDomain).filter_by(is_primary=True).first() is None:
        db.session.add(SiteDomain(domain='test.piefed.local', scheme='https', is_primary=True))
    onion = SiteDomain(domain='abc.onion', scheme='http', federates=False)
    db.session.add(onion)
    db.session.commit()
    clear_domain_cache()
    first_art = make_community('art')
    onion_art = make_community('art', host='abc.onion')
    onion_art.site_domain_id = onion.id
    db.session.commit()
    in_feed(public, onion_art)

    try:
        put_feed(token(owner), {'feed_id': public.id, 'title': 'A Better Title'})
    finally:
        clear_domain_cache()

    kept = {fi.community_id for fi in FeedItem.query.filter_by(feed_id=public.id)}
    assert onion_art.id in kept
    assert first_art.id not in kept


def test_a_stranger_may_not_edit_a_feed(app, env):
    """The endpoint has no check of its own; `edit_feed` does it."""
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env

    with pytest.raises(Exception):
        put_feed(token(stranger), {'feed_id': public.id, 'title': 'mine now'})

    assert public.title == 'publicfeed'


def test_editing_a_feed_that_does_not_exist(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        put_feed(token(owner), {'feed_id': 999999, 'title': 'x'})

    assert str(refused.value) == 'not_found'


def test_a_feed_is_deleted(app, env):
    from app.api.alpha.utils.feed import post_feed_delete

    owner, stranger, public, private = env

    answer = post_feed_delete(token(owner), {'feed_id': public.id,
                                             'deleted': True})

    assert answer['id'] == public.id
    assert db.session.get(Feed, public.id) is None


def test_a_delete_that_says_false_deletes_nothing(app, env):
    from app.api.alpha.utils.feed import post_feed_delete

    owner, stranger, public, private = env

    post_feed_delete(token(owner), {'feed_id': public.id, 'deleted': False})

    assert db.session.get(Feed, public.id) is not None


def test_a_stranger_may_not_delete_a_feed(app, env):
    from app.api.alpha.utils.feed import post_feed_delete

    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        post_feed_delete(token(stranger), {'feed_id': public.id,
                                           'deleted': True})

    assert str(refused.value) == 'not_found'
    assert db.session.get(Feed, public.id) is not None


def test_deleting_a_feed_that_does_not_exist(app, env):
    from app.api.alpha.utils.feed import post_feed_delete

    owner, stranger, public, private = env

    with pytest.raises(Exception) as refused:
        post_feed_delete(token(owner), {'feed_id': 999999, 'deleted': True})

    assert str(refused.value) == 'not_found'


def test_editing_replaces_the_communities_that_were_sent(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    was_in = in_feed(public, make_community('general'))
    now_in = make_community('elsewhere')
    db.session.commit()

    put_feed(token(owner), {'feed_id': public.id,
                            'communities': now_in.ap_id or now_in.name})

    assert FeedItem.query.filter_by(feed_id=public.id,
                                    community_id=was_in.id).first() is None
    assert FeedItem.query.filter_by(feed_id=public.id,
                                    community_id=now_in.id).first() is not None


def test_creating_a_feed_under_somebody_elses_feed_is_refused(app, env):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    with pytest.raises(Exception, match='parent_feed_not_allowed'):
        post_feed(token(stranger), {'name': 'Sneaky', 'title': 'Sneaky',
                                    'parent_feed_id': public.id})

    assert Feed.query.filter_by(name='sneaky').first() is None
    assert Feed.query.filter_by(parent_feed_id=public.id).count() == 0


def test_creating_a_feed_under_a_feed_that_does_not_exist_is_refused(app, env):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    with pytest.raises(Exception, match='parent_feed_not_allowed'):
        post_feed(token(stranger), {'name': 'Nowhere', 'title': 'Nowhere',
                                    'parent_feed_id': 987654})

    assert Feed.query.filter_by(name='nowhere').first() is None


def test_creating_a_feed_under_ones_own_feed_is_allowed(app, env):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    post_feed(token(owner), {'name': 'Child', 'title': 'Child',
                             'parent_feed_id': public.id})

    assert Feed.query.filter_by(name='child').first().parent_feed_id == \
        public.id


def test_creating_a_feed_with_no_parent_is_allowed(app, env):
    from app.api.alpha.utils.feed import post_feed

    owner, stranger, public, private = env

    post_feed(token(owner), {'name': 'Top', 'title': 'Top',
                             'parent_feed_id': None})

    assert Feed.query.filter_by(name='top').first().parent_feed_id is None


def test_editing_a_feed_under_somebody_elses_feed_is_refused(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    mine = a_feed(stranger, 'strangers')

    with pytest.raises(Exception, match='parent_feed_not_allowed'):
        put_feed(token(stranger), {'feed_id': mine.id,
                                   'parent_feed_id': public.id})

    db.session.expire_all()
    assert db.session.get(Feed, mine.id).parent_feed_id is None
    assert Feed.query.filter_by(parent_feed_id=public.id).count() == 0


def test_a_feed_may_not_be_its_own_parent(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env

    with pytest.raises(Exception, match='parent_feed_not_allowed'):
        put_feed(token(owner), {'feed_id': public.id,
                                'parent_feed_id': public.id})

    db.session.expire_all()
    assert db.session.get(Feed, public.id).parent_feed_id is None


def test_editing_a_feed_under_ones_own_feed_is_allowed(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    mine = a_feed(owner, 'ownchild')

    put_feed(token(owner), {'feed_id': mine.id,
                            'parent_feed_id': public.id})

    db.session.expire_all()
    assert db.session.get(Feed, mine.id).parent_feed_id == public.id


def test_editing_a_feed_to_no_parent_is_allowed(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    mine = a_feed(owner, 'ownchild', parent_feed_id=public.id)

    put_feed(token(owner), {'feed_id': mine.id, 'parent_feed_id': None})

    db.session.expire_all()
    assert db.session.get(Feed, mine.id).parent_feed_id is None


def test_an_admin_editing_somebody_elses_feed_may_put_it_under_the_owners_feed(app, env):
    """The parent must be one of the feed owner's feeds, as in the web form, not one of the admin's."""
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    admin = db.session.get(User, 1)
    assert admin.is_admin()
    mine = a_feed(owner, 'ownchild')
    put_feed(token(admin), {'feed_id': mine.id, 'parent_feed_id': public.id})
    db.session.expire_all()
    assert db.session.get(Feed, mine.id).parent_feed_id == public.id


def test_an_admin_may_not_edit_somebody_elses_private_feed(app, env):
    """Only its owner can read a private feed, so the reply to such an edit would fail after the change was saved."""
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    admin = db.session.get(User, 1)
    assert admin.is_admin() and not private.public and private.user_id == owner.id
    with pytest.raises(Exception, match='incorrect_login|not_found'):
        put_feed(token(admin), {'feed_id': private.id, 'title': 'edited by an admin'})
    db.session.expire_all()
    assert db.session.get(Feed, private.id).title != 'edited by an admin'


def test_an_admin_may_not_put_somebody_elses_feed_under_the_admins_own(app, env):
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    admin = db.session.get(User, 1)
    admins = a_feed(admin, 'adminsfeed')
    mine = a_feed(owner, 'ownchild')
    with pytest.raises(Exception, match='parent_feed_not_allowed'):
        put_feed(token(admin), {'feed_id': mine.id, 'parent_feed_id': admins.id})
    db.session.expire_all()
    assert db.session.get(Feed, mine.id).parent_feed_id is None


def test_a_stranger_naming_the_owners_feed_as_parent_is_refused_as_a_stranger(app, env):
    """The caller is checked before the parent, or the answer would tell a stranger which feed ids are the owner's."""
    from app.api.alpha.utils.feed import put_feed

    owner, stranger, public, private = env
    mine = a_feed(owner, 'ownchild')
    for parent in (public.id, 987654):  # the owner's feed, and one nobody has: the same answer
        with pytest.raises(Exception, match='incorrect_login'):
            put_feed(token(stranger), {'feed_id': mine.id, 'parent_feed_id': parent})
    db.session.expire_all()
    assert db.session.get(Feed, mine.id).parent_feed_id is None
