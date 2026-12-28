"""`get_post_list`, the post API's offset-paged listing, and the three prefetch helpers that feed it.

The listing has two query paths: raw SQL for the unnarrowed listings (All, Local, Popular, Subscribed, Moderating), and
a sqlalchemy query for a text search, a liked or saved list, or a request narrowed to a community, feed, topic or
person. Both must answer alike, so several cases here are asked twice, the second time with a `community_id`.
`test_api_post_list2.py` covers the keyset-paged listing.
"""
import pytest
from flask import current_app, g

from app import db
from app.api.alpha.utils.post import (get_post_interacted_at, get_post_list,
                                      get_post_unread_counts,
                                      get_post_votes_for_posts)
from app.constants import NOTIF_POST, POST_STATUS_REVIEWING
from app.models import (Community, Domain, Filter, Language, Post, Site, Topic,
                        User, read_posts, utcnow)
from tests.factories import (make_community, make_community_block,
                             make_community_member, make_domain,
                             make_domain_block, make_feed_item,
                             make_instance_block, make_local_feed, make_post,
                             make_post_vote, make_user, make_user_block)

MISSING = 999999


def token(user):
    return f'Bearer {user.encode_jwt_token()}'


def names(res):
    return sorted(entry['post']['title'] for entry in res['posts'])


@pytest.fixture
def env(app, api_baseline):
    """A local community listed on the front page, with three posts in it. The communities of `api_baseline` are taken
    off the front page; a test that wants their posts asks for them by community.
    """
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    for other in Community.query.all():
        other.show_all = False
    community = make_community('probeland')
    community.show_all = True
    # Not api_baseline.user2: a `person_id` listing ignores `show_all`, so that account's baseline posts would enter
    # every by-person count.
    author = make_user(api_baseline.instance_local, 'writer', local=True)
    author.profile_community_posts = author.profile_comments = True  # shows everything on its profile
    make_community_member(author, community)
    posts = []
    from datetime import timedelta
    now = utcnow()
    for index, title in enumerate(['first', 'second', 'third'], start=1):
        post = make_post(community, author,
                         ap_id=f'https://test.piefed.local/p/{index}')
        post.title = title
        # make_post gives every post the same instant, and a tie in `posted_at` makes the order arbitrary.
        post.posted_at = now - timedelta(minutes=index)
        post.last_active = now - timedelta(minutes=index)
        posts.append(post)
    db.session.commit()
    return SimpleNamespace(community=community, author=author, posts=posts,
                           reader=api_baseline.user3,
                           baseline=api_baseline)


def test_api_post_list(app, api_baseline):
    """A smoke test on the baseline's own rows, without `env`: a signed-in caller gets some posts of a remote community.
    """
    from sqlalchemy import desc

    from app.api.alpha.utils.post import get_post_list

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    high_post_community = Community.query.filter(Community.instance_id != 1).order_by(
        desc(Community.post_count)).first()
    assert high_post_community is not None and hasattr(high_post_community, 'id')

    g.admin_ids = [1]
    data = {"community_id": high_post_community.id}
    response = get_post_list(auth, data)
    assert 'posts' in response and len(response['posts']) > 0



class TestTypes:
    """What `type_` lists, and who may ask for it."""
    def test_the_default_listing_is_every_community_that_asks_to_be_seen(
            self, env):
        assert names(get_post_list(None, {})) == ['first', 'second', 'third']

    @pytest.mark.parametrize('type_', ['Subscribed', 'Moderating',
                                       'ModeratorView'])
    def test_a_listing_of_your_own_needs_an_account(self, env, type_):
        with pytest.raises(Exception, match='incorrect login'):
            get_post_list(None, {'type_': type_})

    def test_the_local_listing_is_only_this_instance(self, env):
        # community1 is remote and asks to be seen, so it is in the All listing.
        env.baseline.community1.show_all = True
        db.session.commit()
        assert 'post one' in names(get_post_list(None, {}))
        listed = names(get_post_list(None, {'type_': 'Local'}))
        assert 'first' in listed
        assert 'post one' not in listed

    def test_the_popular_listing_wants_a_score_and_a_willing_community(
            self, env):
        assert get_post_list(None, {'type_': 'Popular'})['posts'] == []
        env.community.show_popular = True
        env.posts[0].score = 101
        db.session.commit()
        assert names(get_post_list(None, {'type_': 'Popular'})) == ['first']

    def test_the_subscribed_listing_is_what_you_joined(self, env):
        assert get_post_list(token(env.reader),
                             {'type_': 'Subscribed'})['posts'] == []
        make_community_member(env.reader, env.community)
        assert names(get_post_list(token(env.reader),
                                   {'type_': 'Subscribed'})) == \
            ['first', 'second', 'third']

    def test_a_banned_membership_does_not_subscribe_you(self, env):
        membership = make_community_member(env.reader, env.community)
        membership.is_banned = True
        db.session.commit()
        assert get_post_list(token(env.reader),
                             {'type_': 'Subscribed'})['posts'] == []

    @pytest.mark.parametrize('type_', ['Moderating', 'ModeratorView'])
    def test_the_moderating_listing_is_what_you_moderate(self, env, type_):
        assert get_post_list(token(env.reader), {'type_': type_})['posts'] == []
        make_community_member(env.reader, env.community, is_moderator=True)
        assert names(get_post_list(token(env.reader),
                                   {'type_': type_})) == \
            ['first', 'second', 'third']


class TestNarrowing:
    """Listings narrowed to a community, a person, a feed or a topic."""
    def test_one_community_by_id(self, env):
        other = make_community('elsewhere')
        other.show_all = True
        make_post(other, env.author, ap_id='https://test.piefed.local/p/9')
        db.session.commit()
        assert names(get_post_list(None,
                                   {'community_id': env.community.id})) == \
            ['first', 'second', 'third']

    def test_one_community_by_bare_name(self, env):
        env.community.ap_domain = current_app.config['SERVER_NAME']
        db.session.commit()
        assert names(get_post_list(None,
                                   {'community_name': 'probeland'})) == \
            ['first', 'second', 'third']

    def test_one_community_by_full_handle(self, env):
        assert names(get_post_list(
            None, {'community_name': 'probeland@test.piefed.local'})) == \
            ['first', 'second', 'third']

    def test_a_community_nobody_holds_lists_nothing(self, env):
        assert get_post_list(None, {'community_id': MISSING})['posts'] == []
        assert get_post_list(None, {'community_name': 'nowhere'})['posts'] == []

    def test_one_person(self, env):
        stranger = make_user(env.baseline.instance_local, 'stranger',
                             local=True)
        make_post(env.community, stranger,
                  ap_id='https://test.piefed.local/p/9')
        db.session.commit()
        assert names(get_post_list(None,
                                   {'person_id': env.author.id})) == \
            ['first', 'second', 'third']

    def test_one_feed(self, env):
        feed = make_local_feed('newsfeed', public=True)
        make_feed_item(feed, env.community)
        db.session.commit()
        assert names(get_post_list(None, {'feed_id': feed.id})) == \
            ['first', 'second', 'third']

    def test_a_feed_that_carries_its_children(self, env):
        parent = make_local_feed('parent', public=True)
        parent.show_posts_in_children = True
        child = make_local_feed('child', public=True)
        child.parent_feed_id = parent.id
        make_feed_item(child, env.community)
        db.session.commit()
        assert names(get_post_list(None, {'feed_id': parent.id})) == \
            ['first', 'second', 'third']

    def test_a_feed_that_does_not_carry_its_children(self, env):
        parent = make_local_feed('parent', public=True)
        parent.show_posts_in_children = False
        child = make_local_feed('child', public=True)
        child.parent_feed_id = parent.id
        make_feed_item(child, env.community)
        db.session.commit()
        assert get_post_list(None, {'feed_id': parent.id})['posts'] == []

    def test_a_feed_nobody_holds_is_refused_by_name(self, env):
        with pytest.raises(Exception, match='feed not found'):
            get_post_list(None, {'feed_id': MISSING})

    def test_one_topic(self, env):
        topic = Topic(name='news', machine_name='news')
        db.session.add(topic)
        db.session.commit()
        env.community.topic_id = topic.id
        db.session.commit()
        assert names(get_post_list(None, {'topic_id': topic.id})) == \
            ['first', 'second', 'third']

    def test_a_topic_that_carries_its_children(self, env):
        parent = Topic(name='all', machine_name='all',
                       show_posts_in_children=True)
        db.session.add(parent)
        db.session.commit()
        child = Topic(name='news', machine_name='news', parent_id=parent.id)
        db.session.add(child)
        db.session.commit()
        env.community.topic_id = child.id
        db.session.commit()
        assert names(get_post_list(None, {'topic_id': parent.id})) == \
            ['first', 'second', 'third']

    def test_a_topic_that_does_not_carry_its_children(self, env):
        parent = Topic(name='all', machine_name='all',
                       show_posts_in_children=False)
        db.session.add(parent)
        db.session.commit()
        child = Topic(name='news', machine_name='news', parent_id=parent.id)
        db.session.add(child)
        db.session.commit()
        env.community.topic_id = child.id
        db.session.commit()
        assert get_post_list(None, {'topic_id': parent.id})['posts'] == []

    def test_a_topic_nobody_holds_is_refused_by_name(self, env):
        with pytest.raises(Exception, match='topic not found'):
            get_post_list(None, {'topic_id': MISSING})


class TestPrivateCommunities:
    """A private community's posts reach its members only, on both query paths."""
    @pytest.fixture
    def private(self, env):
        env.community.private = True
        db.session.commit()
        return env.community

    def test_an_anonymous_reader_is_refused(self, env, private):
        with pytest.raises(Exception, match='authentication required'):
            get_post_list(None, {'community_id': private.id})

    def test_a_reader_who_is_not_a_member_is_refused(self, env, private):
        with pytest.raises(Exception, match='membership required'):
            get_post_list(token(env.reader), {'community_id': private.id})

    def test_a_member_is_answered(self, env, private):
        make_community_member(env.reader, private)
        assert len(get_post_list(token(env.reader),
                                 {'community_id': private.id})['posts']) == 3

    def test_the_same_by_name(self, env, private):
        with pytest.raises(Exception, match='authentication required'):
            get_post_list(None, {'community_name': 'probeland@test.piefed.local'})

    def test_a_private_community_is_absent_from_the_open_listing(self, env,
                                                                 private):
        assert get_post_list(None, {})['posts'] == []

    def test_a_member_still_sees_it_in_the_open_listing(self, env, private):
        make_community_member(env.reader, private)
        assert len(get_post_list(token(env.reader), {})['posts']) == 3

    def test_a_private_community_is_absent_from_a_feed_listing(self, env,
                                                               private):
        """Narrowing by feed turns the raw SQL off, so here the sqlalchemy filter has to keep the community out."""
        feed = make_local_feed('newsfeed', public=True)
        make_feed_item(feed, private)
        db.session.commit()
        assert get_post_list(None, {'feed_id': feed.id})['posts'] == []

    def test_a_member_sees_it_in_a_feed_listing(self, env, private):
        feed = make_local_feed('newsfeed', public=True)
        make_feed_item(feed, private)
        make_community_member(env.reader, private)
        db.session.commit()
        assert len(get_post_list(token(env.reader),
                                 {'feed_id': feed.id})['posts']) == 3


class TestBlocks:
    """What the reader blocked, or filtered out by language or keyword, is left out."""
    def test_a_person_you_blocked_is_left_out(self, env):
        make_user_block(env.reader, env.author)
        assert get_post_list(token(env.reader), {})['posts'] == []

    def test_a_community_you_blocked_is_left_out(self, env):
        make_community_block(env.reader, env.community)
        assert get_post_list(token(env.reader), {})['posts'] == []

    def test_an_instance_you_blocked_is_left_out(self, env):
        env.community.instance_id = env.baseline.instance_remote.id
        db.session.commit()
        make_instance_block(env.reader, env.baseline.instance_remote)
        assert get_post_list(token(env.reader), {})['posts'] == []

    def test_a_domain_you_blocked_is_left_out(self, env):
        domain = make_domain('example.test')
        env.posts[0].domain_id = domain.id
        db.session.commit()
        make_domain_block(env.reader, domain)
        assert names(get_post_list(token(env.reader), {})) == \
            ['second', 'third']

    def test_a_language_you_do_not_read_is_left_out(self, env):
        english = Language(code='en', name='English')
        french = Language(code='fr', name='French')
        db.session.add_all([english, french])
        db.session.commit()
        env.posts[0].language_id = french.id
        env.posts[1].language_id = english.id
        db.session.commit()
        env.reader.read_language_ids = [english.id]
        db.session.commit()
        listed = names(get_post_list(token(env.reader), {}))
        assert 'second' in listed
        assert 'third' in listed  # its language_id is null, which is always kept
        assert 'first' not in listed

    def test_your_own_posts_are_not_filtered_against_your_own_blocks(self, env):
        """A reader looking at their own posts is exempt from their own blocks."""
        make_user_block(env.author, env.author)
        assert len(get_post_list(token(env.author),
                                 {'person_id': env.author.id})['posts']) == 3

    def test_a_community_your_keyword_filter_matches_is_left_out(self, env):
        env.reader.community_keyword_filter = 'probe'
        db.session.commit()
        assert get_post_list(token(env.reader), {})['posts'] == []


class TestContentSettings:
    """The reader's content settings, and what the request's `nsfw` says over them."""
    def test_a_bot_is_left_out_when_you_hide_bots(self, env):
        env.posts[0].from_bot = True
        env.reader.ignore_bots = 1
        db.session.commit()
        assert names(get_post_list(token(env.reader), {})) == \
            ['second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_nsfl_is_left_out_when_you_hide_it(self, env):
        env.posts[0].nsfl = True
        env.reader.hide_nsfl = 1
        db.session.commit()
        assert names(get_post_list(token(env.reader), {})) == \
            ['second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_nsfw_is_left_out_when_you_hide_it(self, env):
        env.posts[0].nsfw = True
        env.reader.hide_nsfw = 1
        db.session.commit()
        assert names(get_post_list(token(env.reader), {})) == \
            ['second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_asking_for_nsfw_overrides_the_setting(self, env):
        env.posts[0].nsfw = True
        env.reader.hide_nsfw = 1
        db.session.commit()
        assert names(get_post_list(token(env.reader),
                                   {'nsfw': 'Include'})) == \
            ['first', 'second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_asking_for_only_nsfw(self, env):
        env.posts[0].nsfw = True
        db.session.commit()
        assert names(get_post_list(token(env.reader), {'nsfw': 'Only'})) == \
            ['first']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_asking_to_exclude_nsfw(self, env):
        env.posts[0].nsfw = True
        db.session.commit()
        assert names(get_post_list(token(env.reader),
                                   {'nsfw': 'Exclude'})) == \
            ['second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_reader_gets_no_nsfw_by_default(self, env):
        env.posts[0].nsfw = True
        db.session.commit()
        assert names(get_post_list(None, {})) == ['second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_reader_can_ask_for_only_nsfw(self, env):
        env.posts[0].nsfw = True
        db.session.commit()
        assert names(get_post_list(None, {'nsfw': 'Only'})) == ['first']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_reader_can_ask_to_include_nsfw(self, env):
        env.posts[0].nsfw = True
        db.session.commit()
        assert names(get_post_list(None, {'nsfw': 'Include'})) == \
            ['first', 'second', 'third']

    def test_ai_generated_is_left_out_when_you_hide_it(self, env):
        env.posts[0].ai_generated = True
        env.reader.hide_gen_ai = 1
        db.session.commit()
        assert names(get_post_list(token(env.reader), {})) == \
            ['second', 'third']

    def test_a_post_you_have_read_is_left_out_when_you_hide_those(self, env):
        env.reader.hide_read_posts = True
        db.session.execute(read_posts.insert().values(
            user_id=env.reader.id, read_post_id=env.posts[0].id,
            interacted_at=utcnow()))
        db.session.commit()
        assert names(get_post_list(token(env.reader), {})) == \
            ['second', 'third']

    def test_hiding_read_posts_does_not_apply_to_a_search(self, env):
        env.reader.hide_read_posts = True
        env.posts[0].indexable = True
        db.session.execute(read_posts.insert().values(
            user_id=env.reader.id, read_post_id=env.posts[0].id,
            interacted_at=utcnow()))
        db.session.commit()
        assert 'first' in names(get_post_list(token(env.reader),
                                              {'q': 'first'}))

    @pytest.mark.usefixtures('nsfw_shown')
    def test_nsfl_is_listed_when_you_have_not_hidden_it(self, env):
        env.posts[0].nsfl = True
        env.reader.hide_nsfl = 0
        db.session.commit()
        assert 'first' in names(get_post_list(token(env.reader), {}))

    def test_ai_generated_is_listed_when_you_have_not_hidden_it(self, env):
        env.posts[0].ai_generated = True
        env.reader.hide_gen_ai = 0
        db.session.commit()
        assert 'first' in names(get_post_list(token(env.reader), {}))

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_value_nobody_recognises_filters_nothing(self, env):
        env.posts[0].nsfw = True
        env.reader.hide_nsfw = 0
        db.session.commit()
        assert names(get_post_list(token(env.reader),
                                   {'nsfw': 'Nonsense'})) == \
            ['first', 'second', 'third']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_reader_and_an_nsfw_value_nobody_recognises(self, env):
        env.posts[0].nsfw = True
        db.session.commit()
        assert names(get_post_list(None, {'nsfw': 'Nonsense'})) == \
            ['first', 'second', 'third']

    def test_hiding_read_posts_when_you_have_read_none(self, env):
        env.reader.hide_read_posts = True
        db.session.commit()
        assert names(get_post_list(token(env.reader), {})) == \
            ['first', 'second', 'third']

    def test_a_home_filter_is_passed_to_the_view(self, env):
        db.session.add(Filter(user_id=env.reader.id, title='t',
                              keywords='second', filter_home=True,
                              hide_type=0))
        db.session.commit()
        assert len(get_post_list(token(env.reader), {})['posts']) == 3


class TestLikedAndSaved:
    """The `liked_only` and `saved_only` listings."""
    def test_only_what_you_upvoted(self, env):
        make_post_vote(env.reader, env.posts[0], 1)
        assert names(get_post_list(token(env.reader),
                                   {'liked_only': True})) == ['first']

    def test_your_own_post_is_not_in_your_liked_listing(self, env):
        make_post_vote(env.author, env.posts[0], 1)
        assert get_post_list(token(env.author),
                             {'liked_only': True})['posts'] == []

    def test_only_what_you_saved(self, env):
        from app.models import PostBookmark
        db.session.add(PostBookmark(user_id=env.reader.id,
                                    post_id=env.posts[1].id))
        db.session.commit()
        assert names(get_post_list(token(env.reader),
                                   {'saved_only': True})) == ['second']

    def test_liked_wins_over_saved(self, env):
        from app.models import PostBookmark
        make_post_vote(env.reader, env.posts[0], 1)
        db.session.add(PostBookmark(user_id=env.reader.id,
                                    post_id=env.posts[1].id))
        db.session.commit()
        assert names(get_post_list(token(env.reader),
                                   {'liked_only': True,
                                    'saved_only': True})) == ['first']

    def test_an_anonymous_reader_asking_for_liked_only_is_ignored(self, env):
        assert len(get_post_list(None, {'liked_only': True})['posts']) == 3


class TestScoreAndStickies:
    """`minimum_upvotes`, and where a sticky post is placed."""
    def test_a_minimum_score(self, env):
        env.posts[0].up_votes = 10
        env.posts[0].down_votes = 1
        env.posts[0].score = 9
        db.session.commit()
        assert names(get_post_list(None, {'minimum_upvotes': 5})) == ['first']

    def test_the_minimum_reads_the_score_on_both_paths(self, env):
        """The stored score is what counts, not the vote totals, whichever query path ran: the vote counts here disagree
        with it, and the second request is narrowed to a community to take the slow path.
        """
        env.posts[0].up_votes = 10
        env.posts[0].down_votes = 0
        env.posts[0].score = 0
        db.session.commit()
        assert get_post_list(None, {'minimum_upvotes': 5})['posts'] == []
        assert get_post_list(None, {'minimum_upvotes': 5,
                                    'community_id': env.community.id})[
            'posts'] == []

    def test_a_sticky_post_leads_its_community(self, env):
        env.posts[2].sticky = True
        db.session.commit()
        res = get_post_list(None, {'community_id': env.community.id})
        assert res['posts'][0]['post']['title'] == 'third'

    def test_a_sticky_post_can_be_ignored(self, env):
        env.posts[2].sticky = True
        db.session.commit()
        res = get_post_list(None, {'community_id': env.community.id,
                                   'ignore_sticky': True, 'sort': 'New'})
        assert res['posts'][0]['post']['title'] != 'third'

    def test_an_instance_sticky_is_listed(self, env):
        """First, though it is the oldest of the three."""
        env.posts[2].instance_sticky = True
        db.session.commit()
        res = get_post_list(None, {'sort': 'New'})
        assert [entry['post']['title'] for entry in res['posts']] == ['third', 'first', 'second']


class TestSorts:
    """Each sort's window and order. The unnarrowed listing orders in raw SQL and then sorts the page again in
    `post_ids_to_models`; one narrowed by community orders in sqlalchemy.
    """

    @pytest.fixture
    def spread(self, env):
        """Eleven posts, one for each Top window, so that no two windows list the same posts."""
        from datetime import timedelta
        now = utcnow()
        ages = [timedelta(minutes=30), timedelta(hours=3), timedelta(hours=9),
                timedelta(hours=18), timedelta(days=3), timedelta(days=14),
                timedelta(days=45), timedelta(days=100), timedelta(days=200),
                timedelta(days=300), timedelta(days=400)]
        for post in env.posts:
            db.session.delete(post)
        db.session.commit()
        posts = []
        # `posted_at`, `last_active`, `ranking` and `ranking_scaled` give four different orders, so no sort can pass
        # for another.
        # Created in yet another order, so that a sort which orders nothing cannot pass for 'New' or 'Old'.
        for index in [(n * 5) % 11 for n in range(11)]:
            age = ages[index]
            post = make_post(env.community, env.author,
                             ap_id=f'https://test.piefed.local/s/{index}')
            post.title = f'age{index}'
            post.posted_at = now - age
            post.last_active = now - ages[len(ages) - 1 - index]
            post.score = index
            post.ranking = (index * 3) % 11
            post.ranking_scaled = (index * 7) % 11
            posts.append(post)
        db.session.commit()
        env.posts = posts
        return env

    @pytest.mark.parametrize('sort, count', [
        ('TopHour', 1),
        ('TopSixHour', 2),
        ('TopTwelveHour', 3),
        ('TopDay', 4),
        ('Top', 4),
        ('TopWeek', 5),
        ('TopMonth', 6),
        ('TopThreeMonths', 7),
        ('TopSixMonths', 8),
        ('TopNineMonths', 9),
        ('TopYear', 10),
        ('TopAll', 11),
        ('TopNonsense', 4),  # an unknown Top sort looks back one day
        ('Hot', 11),
        ('New', 11),
        ('Old', 11),
        ('Active', 11),
        ('Scaled', 11),
        ('Nonsense', 11),
    ])
    def test_how_far_back_each_sort_reaches(self, spread, sort, count):
        assert len(get_post_list(None, {'sort': sort})['posts']) == count

    @pytest.mark.parametrize('sort, key', [
        ('Hot', lambda index: -((index * 3) % 11)),
        ('New', lambda index: index),
        ('Old', lambda index: -index),
        ('Active', lambda index: -index),
        ('Scaled', lambda index: -((index * 7) % 11)),
        ('TopAll', lambda index: -index),
    ])
    def test_the_whole_order_of_each_sort(self, spread, sort, key):
        """Checks the whole sequence, because the first row alone could be right by chance if a sort orders nothing.
        Narrowed by community, so the sqlalchemy ordering is what runs.
        """
        res = get_post_list(None, {'sort': sort,
                                   'community_id': spread.community.id,
                                   'ignore_sticky': True, 'limit': 50})
        expected = [f'age{index}' for index in sorted(range(11), key=key)]
        assert [entry['post']['title'] for entry in res['posts']] == expected

    def test_a_sort_nobody_recognises_still_answers(self, spread):
        assert len(get_post_list(None, {'sort': 'Nonsense'})['posts']) == 11

    @pytest.mark.parametrize('sort', ['Nonsense', 'Relevance'])
    def test_a_sort_that_orders_nothing_with_the_stickies_off(self, spread,
                                                             sort):
        """Neither sort adds an ORDER BY term, and `ignore_sticky` removes the others: an empty ORDER BY would be a
        syntax error.
        """
        res = get_post_list(None, {'sort': sort, 'ignore_sticky': True})
        assert len(res['posts']) == 11

    def test_a_url_search_sorted_by_relevance(self, env):
        """The shortest way to an empty ORDER BY: `GET /search?type_=Url&sort=Relevance`."""
        env.posts[0].url = 'https://example.test/thing'
        db.session.commit()
        res = get_post_list(None, {'q': 'example.test', 'sort': 'Relevance'},
                            search_type='Url')
        assert names(res) == ['first']

    def test_a_url_search(self, env):
        """On the raw-SQL path, which needs the url condition too."""
        env.posts[0].url = 'https://example.test/thing'
        db.session.commit()
        assert names(get_post_list(None, {'q': 'example.test'},
                                   search_type='Url')) == ['first']

    def test_a_url_search_narrowed_to_one_community(self, env):
        """The same filter on the other query path."""
        env.posts[0].url = 'https://example.test/thing'
        db.session.commit()
        assert names(get_post_list(None, {'q': 'example.test',
                                          'community_id': env.community.id},
                                   search_type='Url')) == ['first']


class TestSearch:
    """A full-text search, and the posts it must not find."""
    def test_a_search_matches_the_body(self, env):
        env.posts[0].body = 'a needle in here'
        env.posts[0].indexable = True
        db.session.commit()
        assert 'first' in names(get_post_list(None, {'q': 'needle'}))

    def test_an_unindexable_post_is_never_found(self, env):
        env.posts[0].body = 'a needle in here'
        env.posts[0].indexable = False
        db.session.commit()
        assert 'first' not in names(get_post_list(None, {'q': 'needle'}))


class TestPaging:
    """Page numbers, the cursor, and where a listing ends."""
    def test_the_pages_and_where_they_stop(self, env):
        """The last page must not name another one, or a client that scrolls would ask forever."""
        first = get_post_list(None, {'limit': 2})
        assert len(first['posts']) == 2
        assert first['next_page'] == '2'
        second = get_post_list(None, {'limit': 2, 'page': 2})
        assert len(second['posts']) == 1
        assert second['next_page'] is None

    def test_a_page_past_the_end_says_so(self, env):
        """An empty page must not name a next one either."""
        res = get_post_list(None, {'limit': 2, 'page': 3})
        assert res['posts'] == []
        assert res['next_page'] is None

    def test_the_cursor_is_read_in_place_of_the_page(self, env):
        res = get_post_list(None, {'limit': 2, 'page_cursor': '2'})
        assert len(res['posts']) == 1

    @pytest.mark.parametrize('cursor', ['abc', '1.5', ''])
    def test_a_cursor_that_is_not_a_number_is_a_refusal(self, env, cursor):
        """No schema declares `page_cursor`, so it arrives as the caller's raw string. A bad one is the caller's
        mistake: a plain Exception answers 400, where a ValueError would be a 500.
        """
        with pytest.raises(Exception) as refused:
            get_post_list(None, {'limit': 2, 'page_cursor': cursor})

        assert type(refused.value) is Exception
        assert str(refused.value) == 'invalid page_cursor'

    def test_the_pages_of_a_single_community(self, env):
        """The other pagination: a listing narrowed by community is paged by Flask-SQLAlchemy."""
        first = get_post_list(None, {'community_id': env.community.id,
                                     'limit': 2})
        assert len(first['posts']) == 2
        assert first['next_page'] == '2'
        second = get_post_list(None, {'community_id': env.community.id,
                                      'limit': 2, 'page': 2})
        assert len(second['posts']) == 1
        assert second['next_page'] is None

    def test_a_limit_beyond_the_configured_page_length_is_clamped(
            self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'PAGE_LENGTH', 2)
        assert len(get_post_list(None, {'limit': 500})['posts']) == 2


class TestWhatIsLeftOut:
    """Deleted posts, posts in review and banned communities."""
    def test_a_deleted_post_is_not_listed(self, env):
        env.posts[0].deleted = True
        db.session.commit()
        assert names(get_post_list(None, {})) == ['second', 'third']

    def test_a_post_still_in_review_is_not_listed(self, env):
        env.posts[0].status = POST_STATUS_REVIEWING
        db.session.commit()
        assert names(get_post_list(None, {})) == ['second', 'third']

    def test_a_banned_community_is_not_listed(self, env):
        env.community.banned = True
        db.session.commit()
        assert get_post_list(None, {})['posts'] == []


class TestReaderState:
    """What each listed post says of the reader: their vote, unread count, bookmark, subscription and note."""
    def test_your_own_vote_comes_back_with_the_post(self, env):
        make_post_vote(env.reader, env.posts[0], 1)
        res = get_post_list(token(env.reader), {})
        votes = {entry['post']['title']: entry['my_vote']
                 for entry in res['posts']}
        assert votes['first'] == 1
        assert votes['second'] == 0

    def test_the_unread_comment_count_comes_back_with_the_post(self, env):
        from tests.factories import make_post_reply
        make_post_reply(env.posts[0], env.author, body='a reply')
        env.posts[0].reply_count = 1
        db.session.commit()
        res = get_post_list(token(env.reader), {})
        unread = {entry['post']['title']: entry['unread_comments']
                  for entry in res['posts']}
        assert unread['first'] == 1
        assert unread['second'] == 0

    def test_a_bookmark_comes_back_with_the_post(self, env):
        from app.models import PostBookmark
        db.session.add(PostBookmark(user_id=env.reader.id,
                                    post_id=env.posts[0].id))
        db.session.commit()
        res = get_post_list(token(env.reader), {})
        saved = {entry['post']['title']: entry['saved']
                 for entry in res['posts']}
        assert saved['first'] is True
        assert saved['second'] is False

    def test_a_subscription_comes_back_with_the_post(self, env):
        from tests.factories import make_notification_subscription
        make_notification_subscription(env.reader, env.posts[0].id, NOTIF_POST)
        res = get_post_list(token(env.reader), {})
        # On a post view `subscribed` is membership of the community; the post's own subscription is `activity_alert`.
        alerts = {entry['post']['title']: entry['activity_alert']
                  for entry in res['posts']}
        assert alerts['first'] is True
        assert alerts['second'] is False

    def test_a_note_about_an_author_comes_back_with_their_post(self, env):
        db.session.execute(
            db.text('INSERT INTO user_note (user_id, target_id, body) '
                    'VALUES (:user_id, :target_id, :body)'),
            {'user_id': env.reader.id, 'target_id': env.author.id,
             'body': 'a note'})
        db.session.commit()
        res = get_post_list(token(env.reader), {})
        assert res['posts'][0]['creator']['note'] == 'a note'


class TestPrefetchHelpers:
    """The per-page queries for votes, unread counts and last interactions."""
    def test_the_votes_of_several_posts_at_once(self, env):
        make_post_vote(env.reader, env.posts[0], 1)
        make_post_vote(env.reader, env.posts[1], -1)
        votes = get_post_votes_for_posts(
            env.reader.id, [p.id for p in env.posts])
        assert votes == {env.posts[0].id: 1, env.posts[1].id: -1}

    def test_no_reader_and_no_posts_means_no_query(self, env):
        assert get_post_votes_for_posts(None, [1]) == {}
        assert get_post_votes_for_posts(env.reader.id, []) == {}
        assert get_post_unread_counts(None, [1]) == {}
        assert get_post_unread_counts(env.reader.id, []) == {}
        assert get_post_interacted_at(None, [1]) == {}
        assert get_post_interacted_at(env.reader.id, []) == {}

    def test_the_unread_count_of_a_post_never_opened(self, env):
        from tests.factories import make_post_reply
        make_post_reply(env.posts[0], env.author, body='a reply')
        env.posts[0].reply_count = 1
        db.session.commit()
        counts = get_post_unread_counts(env.reader.id, [env.posts[0].id])
        assert counts[env.posts[0].id] == 1

    def test_the_unread_count_of_a_post_already_read(self, env):
        from datetime import timedelta

        from tests.factories import make_post_reply
        old = make_post_reply(env.posts[0], env.author, body='old')
        old.posted_at = utcnow() - timedelta(days=2)
        db.session.execute(read_posts.insert().values(
            user_id=env.reader.id, read_post_id=env.posts[0].id,
            interacted_at=utcnow() - timedelta(days=1)))
        db.session.commit()
        counts = get_post_unread_counts(env.reader.id, [env.posts[0].id])
        assert counts[env.posts[0].id] == 0

    def test_when_a_post_was_last_interacted_with(self, env):
        when = utcnow()
        db.session.execute(read_posts.insert().values(
            user_id=env.reader.id, read_post_id=env.posts[0].id,
            interacted_at=when))
        db.session.commit()
        interacted = get_post_interacted_at(env.reader.id,
                                            [env.posts[0].id])
        assert interacted[env.posts[0].id] == when
