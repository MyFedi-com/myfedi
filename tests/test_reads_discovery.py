"""Finding hashtags and servers to follow: followed hashtags in the Following timeline (app.reads.timeline), and the
servers, trending hashtags and followed hashtags of app.reads.discovery.
"""
from datetime import timedelta

import pytest

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.models import BannedInstances, FollowedTag, ServerViewMember, Tag, UserMute, utcnow
from app.reads import discovery, timeline
from tests.discovery_fixtures import fresh_cache  # noqa: F401
from tests.factories import make_community, make_follow, make_instance, make_instance_block, make_user, make_user_block
from tests import test_reads_timeline
from tests.test_reads_timeline import ids

world = test_reads_timeline.world   # the timelines' world, as a fixture here

pytestmark = pytest.mark.usefixtures('site', 'fresh_cache')


def tag(name, display_as=None, banned=False):
    row = Tag(name=name, display_as=display_as or name.capitalize(), banned=banned)
    db.session.add(row)
    db.session.commit()
    return row


def carrying(post, *tags):
    """`post`, with `tags` on it."""
    post.tags.extend(tags)
    db.session.commit()
    return post


def follow_tag(user, row, minutes_ago=0):
    db.session.add(FollowedTag(user_id=user.id, tag_id=row.id, created_at=utcnow() - timedelta(minutes=minutes_ago)))
    db.session.commit()


@pytest.fixture
def tagged(world):
    """The viewer follows #knit and asked for followed hashtags in their feed; a stranger wrote a note carrying it."""
    world['viewer'].home_followed_tags = True
    knit = tag('knit', 'Knit')
    follow_tag(world['viewer'], knit)
    world['knit'] = knit
    world['knitted'] = carrying(world['note'](world['stranger'], 2), knit)
    return world


class TestFollowingHashtags:
    """Following with the setting on: notes with a followed hashtag join those of followed people, by the same rules on
    who may see what.
    """
    def test_a_followed_hashtags_note_joins_following_and_names_it(self, tagged):
        theirs = tagged['note'](tagged['friend'], 5)
        result = timeline.following(tagged['viewer'])
        assert ids(result) == [('post', tagged['knitted'].id), ('post', theirs.id)]
        assert result.entries[0].tag.id == tagged['knit'].id
        assert result.entries[1].tag is None

    def test_none_while_the_setting_is_off(self, tagged):
        tagged['viewer'].home_followed_tags = False
        db.session.commit()
        assert timeline.following(tagged['viewer']).entries == []

    def test_none_without_followed_hashtags(self, world):
        world['viewer'].home_followed_tags = True
        db.session.commit()
        carrying(world['note'](world['stranger'], 1), tag('knit'))
        assert timeline.following(world['viewer']).entries == []

    def test_a_followed_authors_note_comes_once_as_theirs(self, tagged):
        both = carrying(tagged['note'](tagged['friend'], 1), tagged['knit'])
        result = timeline.following(tagged['viewer'])
        assert [entry.post.id for entry in result.entries].count(both.id) == 1
        assert next(entry for entry in result.entries if entry.post.id == both.id).tag is None

    def test_the_first_followed_hashtag_by_name_is_the_one_named(self, tagged):
        art = tag('art')
        follow_tag(tagged['viewer'], art)
        carrying(tagged['knitted'], art, tag('unfollowed'))
        assert timeline.following(tagged['viewer']).entries[0].tag.name == 'art'

    def test_a_group_post_with_the_hashtag_is_not_in_the_lens(self, tagged):
        carrying(tagged['note'](tagged['stranger'], 1, community=tagged['group']), tagged['knit'])
        assert ids(timeline.following(tagged['viewer'])) == [('post', tagged['knitted'].id)]

    def test_a_banned_hashtag_brings_nothing(self, tagged):
        tagged['knit'].banned = True
        db.session.commit()
        assert timeline.following(tagged['viewer']).entries == []

    @pytest.mark.parametrize('how', ['mute', 'block', 'instance'])
    def test_muted_blocked_and_blocked_servers_authors_are_left_out(self, tagged, how):
        viewer, stranger = tagged['viewer'], tagged['stranger']
        if how == 'mute':
            db.session.add(UserMute(muter_id=viewer.id, muted_id=stranger.id))
            db.session.commit()
        elif how == 'block':
            make_user_block(viewer, stranger)
        else:
            make_instance_block(viewer, stranger.instance)
        assert timeline.following(viewer).entries == []

    def test_a_followers_only_note_of_someone_not_followed_is_left_out(self, tagged):
        tagged['knitted'].visibility = VISIBILITY_FOLLOWERS
        db.session.commit()
        assert timeline.following(tagged['viewer']).entries == []

    def test_paging_crosses_the_hashtag_source(self, tagged):
        older = carrying(tagged['note'](tagged['stranger'], 9), tagged['knit'])
        middle = tagged['note'](tagged['friend'], 5)
        first = timeline.following(tagged['viewer'], limit=2)
        assert ids(first) == [('post', tagged['knitted'].id), ('post', middle.id)]
        second = timeline.following(tagged['viewer'], timeline.parse_cursor(first.older), limit=2)
        assert ids(second) == [('post', older.id)] and second.entries[0].tag.id == tagged['knit'].id

    def test_live_brings_hashtag_notes_and_moves_the_cursor(self, tagged):
        start = timeline.following_cursor(tagged['viewer'])
        assert start == (tagged['knitted'].id, 0)
        fresh = carrying(tagged['note'](tagged['stranger'], 1), tagged['knit'])
        friends = tagged['note'](tagged['friend'], 0)
        entries, cursor = timeline.live_following(tagged['viewer'], start, utcnow() - timedelta(hours=1), 40)
        assert [entry.post.id for entry in entries] == [friends.id, fresh.id]
        assert entries[1].tag.id == tagged['knit'].id and entries[0].tag is None
        assert cursor == (max(fresh.id, friends.id), 0)

    def test_live_keeps_to_its_limit_across_both_sources(self, tagged):
        start = timeline.following_cursor(tagged['viewer'])
        carrying(tagged['note'](tagged['stranger'], 3), tagged['knit'])
        newest = tagged['note'](tagged['friend'], 1)
        entries, _cursor = timeline.live_following(tagged['viewer'], start, utcnow() - timedelta(hours=1), 1)
        assert [entry.post.id for entry in entries] == [newest.id]

    def test_live_without_followed_hashtags_is_the_authors_alone(self, world):
        start = timeline.following_cursor(world['viewer'])
        assert start == (0, 0)
        post = world['note'](world['friend'], 1)
        entries, cursor = timeline.live_following(world['viewer'], start, utcnow() - timedelta(hours=1), 40)
        assert [entry.post.id for entry in entries] == [post.id] and cursor == (post.id, 0)


class TestFollowedTags:
    """The hashtags that a person follows."""
    def test_most_recently_followed_first_banned_left_out_and_a_limit(self, world):
        viewer = world['viewer']
        old, new, gone = tag('old'), tag('new'), tag('gone', banned=True)
        follow_tag(viewer, old, minutes_ago=10)
        follow_tag(viewer, new, minutes_ago=1)
        follow_tag(viewer, gone)
        assert [row.name for row in discovery.followed_tags(viewer)] == ['new', 'old']
        assert [row.name for row in discovery.followed_tags(viewer, 1)] == ['new']

    def test_followed_tag_ids_set(self, world):
        knit = tag('knit')
        follow_tag(world['viewer'], knit)
        assert discovery.followed_tag_ids_set(world['viewer']) == {knit.id}
        assert discovery.followed_tag_ids_set(None) == set()


class TestTrendingTags:
    """Hashtags by the number of people who used them lately, less those the viewer follows. The side card caches the
    ids, so it checks them again.
    """
    @pytest.fixture
    def trending(self, world):
        knit, art, cats = tag('knit'), tag('art'), tag('cats')
        for minutes, author in enumerate((world['friend'], world['stranger'], world['neighbour'])):
            carrying(world['note'](author, minutes + 1), knit)
        for minutes, author in enumerate((world['friend'], world['stranger'])):
            carrying(world['note'](author, minutes + 1), art)
        carrying(world['note'](world['friend'], 1), cats)
        return world, knit, art, cats

    def test_by_people_less_the_followed(self, trending):
        world, knit, art, cats = trending
        assert [row.name for row in discovery.trending_tags(world['viewer'], 0, 5)] == ['knit', 'art', 'cats']
        follow_tag(world['viewer'], knit)
        assert [row.name for row in discovery.trending_tags(world['viewer'], 0, 2)] == ['art', 'cats']
        assert [row.name for row in discovery.trending_tags(None, 0, 1)] == ['knit']

    def test_the_side_card_drops_what_is_followed_or_banned_since(self, trending):
        world, knit, art, cats = trending
        assert [row.name for row in discovery.side_trending_tags(world['viewer'])] == ['knit', 'art', 'cats']
        follow_tag(world['viewer'], knit)   # after the ids were cached
        art.banned = True
        db.session.commit()
        assert [row.name for row in discovery.side_trending_tags(world['viewer'])] == ['cats']
        assert [row.name for row in discovery.side_trending_tags(None)][:1] == ['knit']

    def test_the_side_card_shows_five(self, world):
        for number in range(7):
            carrying(world['note'](world['friend'], number + 1), tag(f'tag{number}'))
        assert len(discovery.side_trending_tags(world['viewer'])) == discovery.SIDE_SHOWN

    def test_none_trending(self, world):
        assert discovery.side_trending_tags(world['viewer']) == []
        assert discovery.trending_tags(world['viewer'], 0, 5) == []


class TestServers:
    """Servers to look at: those of the people the viewer follows, then this week's most active ones."""
    @pytest.fixture
    def servers(self, world):
        """Two people that the viewer follows on far.example and one on remote.example; and this week's notes, by two
        authors on near.example and one on remote.example.
        """
        far, near = make_instance('far.example'), make_instance('near.example')
        for name in ('a', 'b'):
            make_follow(world['viewer'], make_user(far, name))
        for name in ('c', 'd'):
            world['note'](make_user(near, name), 5)
        world['note'](world['stranger'], 5)
        return world, far, near

    def domains(self, viewer, offset=0, limit=10):
        found, more = discovery.servers(viewer, offset, limit)
        return [instance.domain for instance in found], more

    def test_follows_first_then_this_weeks_most_active(self, servers):
        world, _far, _near = servers
        # far: two followed people; remote: friend (followed); then near (2 authors); remote already listed
        assert self.domains(world['viewer']) == (['far.example', 'remote.example', 'near.example'], False)

    def test_a_visitor_gets_the_active_ones(self, servers):
        assert self.domains(None) == (['near.example', 'remote.example'], False)

    def test_paging(self, servers):
        world = servers[0]
        assert self.domains(world['viewer'], 0, 2) == (['far.example', 'remote.example'], True)
        assert self.domains(world['viewer'], 2, 2) == (['near.example'], False)
        assert self.domains(world['viewer'], 9, 2) == ([], False)

    def test_an_old_note_is_not_this_weeks(self, world):
        old = make_instance('old.example')
        world['note'](make_user(old, 'e'), 60 * 24 * 8)
        assert self.domains(None) == ([], False)

    def test_joined_blocked_banned_local_and_real_communities_are_left_out(self, servers):
        world, far, near = servers
        viewer = world['viewer']
        db.session.add(ServerViewMember(user_id=viewer.id, instance_id=far.id))
        db.session.add(BannedInstances(domain='near.example'))
        db.session.commit()
        make_instance_block(viewer, world['stranger'].instance)
        make_follow(viewer, make_user(make_instance('real.example'), 'r'))
        real = make_community('microblogs', host='real.example')   # a remote PieFed's own: a community, not a view
        real.ap_id = 'microblogs@real.example'
        db.session.commit()
        assert self.domains(viewer) == ([], False)

    def test_a_domainless_instance_is_skipped(self, servers):
        world, far, _near = servers
        far.domain = None
        db.session.commit()
        assert self.domains(world['viewer'])[0] == ['remote.example', 'near.example']

    def test_nothing_to_suggest(self, world):
        assert self.domains(make_user(world['friend'].instance, 'lonely')) == ([], False)

    def test_no_microblogs_community_means_no_active_servers(self, app, world, monkeypatch):
        monkeypatch.setattr(timeline, '_microblogs_ids', lambda: ())
        assert discovery._active_servers(None) == []

    def test_the_side_card_drops_what_is_joined_since(self, servers):
        world, far, _near = servers
        viewer = world['viewer']
        assert [i.domain for i in discovery.side_servers(viewer)] == ['far.example', 'remote.example', 'near.example']
        from app.community.live import join_server_view
        join_server_view(viewer.id, far)
        assert [i.domain for i in discovery.side_servers(viewer)] == ['remote.example', 'near.example']
        assert [i.domain for i in discovery.side_servers(None)] == ['near.example', 'remote.example']

    def test_the_side_card_shows_five(self, world):
        for number in range(7):
            world['note'](make_user(make_instance(f's{number}.example'), f'p{number}'), 5)
        assert len(discovery.side_servers(None)) == discovery.SIDE_SHOWN
