"""Microblog mode's timelines (app/reads/timeline.py): Following, Local and Federated, their live updates, quiet
friends, self-threads and a reply's ancestors.

Only posts in microblogs communities are listed; a post in another group arrives only as a boost.
"""
from datetime import timedelta

import pytest

from app import db
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_STATUS_REVIEWING, VISIBILITY_FOLLOWERS
from app.models import PostBoost, UserMute, utcnow
from app.reads import timeline
from tests.factories import (make_community, make_community_member, make_follow, make_instance, make_instance_block,
                             make_post, make_post_reply, make_user, make_user_block)

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    """A viewer who follows a remote friend and a local neighbour, a stranger they do not follow, a microblogs community
    and a group. `note` makes a post, in the microblogs community by default.
    """
    local = make_instance('test.piefed.local', software='piefed')
    remote = make_instance('remote.example', software='mastodon')
    make_user(local, 'founder', local=True)
    viewer = make_user(local, 'viewer', local=True)
    friend = make_user(remote, 'friend')
    neighbour = make_user(local, 'neighbour', local=True)
    stranger = make_user(remote, 'stranger')
    microblogs = make_community('microblogs', kind=COMMUNITY_KIND_MICROBLOGS)
    group = make_community('woodworking')
    for person in (viewer, friend, neighbour, stranger):
        make_community_member(person, microblogs)
        make_community_member(person, group)
    make_follow(viewer, friend)
    make_follow(viewer, neighbour)
    counter = iter(range(1, 1000))

    def note(author, minutes_ago, community=None, **columns):
        post = make_post(community or microblogs, author, f'https://{author.ap_domain or "test.piefed.local"}/p/{next(counter)}',
                         title='', microblog=community is None)
        post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
        for name, value in columns.items():
            setattr(post, name, value)
        db.session.commit()
        return post

    return {'viewer': viewer, 'friend': friend, 'neighbour': neighbour, 'stranger': stranger,
            'microblogs': microblogs, 'group': group, 'note': note}


def ids(result):
    return [(entry.kind, entry.post.id) for entry in result.entries]


def boost(person, post, minutes_ago):
    row = PostBoost(user_id=person.id, post_id=post.id, created_at=utcnow() - timedelta(minutes=minutes_ago))
    db.session.add(row)
    db.session.commit()
    return row


class TestFollowing:
    """Posts, boosts and replies of the people the viewer follows, and the viewer's own posts."""
    def test_followed_peoples_and_own_microblog_posts_newest_first(self, world):
        note = world['note']
        mine = note(world['viewer'], 1)
        theirs = note(world['friend'], 5)
        neighbours = note(world['neighbour'], 3)
        note(world['stranger'], 2)   # not followed
        note(world['friend'], 4, community=world['group'])   # a Group post: not in the lens
        result = timeline.following(world['viewer'])
        assert ids(result) == [('post', mine.id), ('post', neighbours.id), ('post', theirs.id)]
        assert result.older is None

    def test_a_followers_only_post_reaches_followers_only(self, world):
        hidden = world['note'](world['stranger'], 1, visibility=VISIBILITY_FOLLOWERS)
        shown = world['note'](world['friend'], 2, visibility=VISIBILITY_FOLLOWERS)
        assert ids(timeline.following(world['viewer'])) == [('post', shown.id)]
        assert hidden.id not in [e.post.id for e in timeline.federated(world['viewer']).entries]

    def test_a_pending_follow_is_no_follow(self, world):
        pending = make_user(world['stranger'].instance, 'pending')
        make_follow(world['viewer'], pending, is_accepted=None)
        world['note'](pending, 1)
        assert timeline.following(world['viewer']).entries == []

    def test_a_boost_of_a_group_post_shows_as_a_boost_at_the_boost_time(self, world):
        note = world['note']
        group_post = note(world['stranger'], 60, community=world['group'])
        recent = note(world['friend'], 10)
        row = boost(world['friend'], group_post, 5)
        result = timeline.following(world['viewer'])
        assert ids(result) == [('boost', group_post.id), ('post', recent.id)]
        entry = result.entries[0]
        assert entry.booster.id == world['friend'].id and entry.row_id == row.id

    def test_boosts_by_strangers_blocked_or_muted_people_are_left_out(self, world):
        group_post = world['note'](world['stranger'], 60, community=world['group'])
        boost(world['stranger'], group_post, 5)
        assert timeline.following(world['viewer']).entries == []
        boost(world['friend'], group_post, 4)
        make_user_block(world['viewer'], world['friend'])
        assert timeline.following(world['viewer']).entries == []

    def test_a_muted_person_leaves_the_timeline(self, world):
        world['note'](world['friend'], 1)
        reply_host = world['note'](world['stranger'], 9)
        make_post_reply(reply_host, world['friend'], 'hi')
        boost(world['friend'], world['note'](world['stranger'], 60, community=world['group']), 5)
        db.session.add(UserMute(muter_id=world['viewer'].id, muted_id=world['friend'].id))
        db.session.commit()
        assert timeline.following(world['viewer']).entries == []

    def test_a_boost_of_a_post_by_a_blocked_author_is_left_out(self, world):
        group_post = world['note'](world['stranger'], 60, community=world['group'])
        boost(world['friend'], group_post, 5)
        make_user_block(world['viewer'], world['stranger'])
        assert timeline.following(world['viewer']).entries == []

    def test_replies_fold_into_one_conversation_entry(self, world):
        world['neighbour'].microblog_feed = 'all'   # a local person's replies reach timelines when their feed carries them
        note = world['note']
        root = note(world['stranger'], 60)
        first = make_post_reply(root, world['friend'], 'one')
        second = make_post_reply(root, world['neighbour'], 'two')
        first.posted_at = utcnow() - timedelta(minutes=10)
        second.posted_at = utcnow() - timedelta(minutes=5)
        group_post = note(world['stranger'], 60, community=world['group'])
        make_post_reply(group_post, world['friend'], 'not in the lens')
        db.session.commit()
        result = timeline.following(world['viewer'])
        assert ids(result) == [('reply', root.id)]
        entry = result.entries[0]
        assert entry.reply.id == second.id and entry.more == [first]

    @pytest.mark.parametrize('root_state', ['followers_only', 'deleted', 'blocked_author', 'reviewing'])
    def test_a_reply_never_shows_a_root_the_viewer_may_not_see(self, world, root_state):
        """The entry of a reply shows the post it answers, so that post must pass the viewer's rules too."""
        root = world['note'](world['stranger'], 60)
        make_post_reply(root, world['friend'], 'replying to something you may not see')
        assert ids(timeline.following(world['viewer'])) == [('reply', root.id)]   # visible, it shows
        if root_state == 'followers_only':
            root.visibility = VISIBILITY_FOLLOWERS
        elif root_state == 'deleted':
            root.deleted = True
        elif root_state == 'reviewing':
            root.status = 0
        else:
            make_user_block(world['viewer'], world['stranger'])
        db.session.commit()
        assert timeline.following(world['viewer']).entries == []

    def test_without_a_microblogs_community_there_are_no_conversations(self, world):
        root = world['note'](world['stranger'], 60)
        make_post_reply(root, world['friend'], 'hi')
        world['microblogs'].kind = 'normal'
        db.session.commit()
        assert timeline.following(world['viewer']).entries == []

    def test_a_local_persons_replies_follow_their_feed_setting(self, world):
        root = world['note'](world['stranger'], 60)
        make_post_reply(root, world['neighbour'], 'their feed carries microblog posts only')
        assert timeline.following(world['viewer']).entries == []
        world['neighbour'].microblog_feed = 'all'
        db.session.commit()
        assert ids(timeline.following(world['viewer'])) == [('reply', root.id)]

    def test_a_post_on_the_page_takes_its_replies(self, world):
        world['neighbour'].microblog_feed = 'all'
        root = world['note'](world['friend'], 20)
        reply = make_post_reply(root, world['neighbour'], 'hi')
        result = timeline.following(world['viewer'])
        assert ids(result) == [('post', root.id)] and result.entries[0].more == [reply]

    def test_paging_is_exact_across_equal_times(self, world):
        note = world['note']
        posts = [note(world['friend'], 5) for _ in range(5)]
        same = posts[0].posted_at
        for post in posts:
            post.posted_at = same
        db.session.commit()
        first = timeline.following(world['viewer'], limit=2)
        assert len(first.entries) == 2 and first.older == first.entries[-1].cursor
        second = timeline.following(world['viewer'], before=timeline.parse_cursor(first.older), limit=2)
        third = timeline.following(world['viewer'], before=timeline.parse_cursor(second.older), limit=2)
        seen = [e.post.id for page in (first, second, third) for e in page.entries]
        assert seen == sorted((p.id for p in posts), reverse=True) and third.older is None

    def test_paging_across_kinds(self, world):
        note = world['note']
        post = note(world['friend'], 5)
        group_post = note(world['stranger'], 60, community=world['group'])
        boost(world['friend'], group_post, 5).created_at = post.posted_at
        root = note(world['stranger'], 60)
        reply = make_post_reply(root, world['friend'], 'hi')
        reply.posted_at = post.posted_at
        db.session.commit()
        first = timeline.following(world['viewer'], limit=1)
        assert ids(first) == [('boost', group_post.id)]
        second = timeline.following(world['viewer'], before=timeline.parse_cursor(first.older), limit=1)
        assert ids(second) == [('reply', root.id)]
        third = timeline.following(world['viewer'], before=timeline.parse_cursor(second.older), limit=1)
        assert ids(third) == [('post', post.id)] and third.older is None


class TestCursor:
    """The cursor of a page, "time.kind.id". Anything malformed is the newest page."""
    @pytest.mark.parametrize('raw', [None, '', 'x', '1.2', '1.2.3.4', '-1.0.1', '1.9.1', '1.0.0', '1.0.2147483648',
                                     '٣.0.1', '1e5.0.1', str(2 ** 63) + '.0.1', '1' * 25 + '.0.1'])
    def test_anything_else_is_the_newest_page(self, raw):
        assert timeline.parse_cursor(raw) is None

    def test_a_cursor_round_trips(self, world):
        post = world['note'](world['friend'], 3)
        entry = timeline.Entry('post', post.posted_at, post.id, post)
        assert timeline.parse_cursor(entry.cursor) == (post.posted_at, 0, post.id)


class TestPublic:
    """The Local and Federated timelines."""
    def test_local_is_this_sites_people_and_federated_everyone(self, world):
        note = world['note']
        neighbours = note(world['neighbour'], 1)
        strangers = note(world['stranger'], 2)
        note(world['stranger'], 3, community=world['group'])
        assert ids(timeline.local(world['viewer'])) == [('post', neighbours.id)]
        assert ids(timeline.federated(world['viewer'])) == [('post', neighbours.id), ('post', strangers.id)]
        assert ids(timeline.federated(None)) == [('post', neighbours.id), ('post', strangers.id)]

    def test_a_muted_person_leaves_them(self, world):
        world['note'](world['stranger'], 2)
        db.session.add(UserMute(muter_id=world['viewer'].id, muted_id=world['stranger'].id))
        db.session.commit()
        assert timeline.federated(world['viewer']).entries == []

    def test_no_microblogs_community_is_an_empty_timeline(self, world):
        world['microblogs'].kind = 'normal'
        db.session.commit()
        assert timeline.federated(None).entries == [] and timeline.federated(None).older is None

    def test_paging(self, world):
        posts = [world['note'](world['stranger'], minutes) for minutes in (1, 2, 3)]
        first = timeline.federated(None, limit=2)
        assert ids(first) == [('post', posts[0].id), ('post', posts[1].id)]
        assert ids(timeline.federated(None, before=timeline.parse_cursor(first.older), limit=2)) == [('post', posts[2].id)]


class TestQuietFriends:
    """Followed people who post now and then."""
    def test_people_who_post_now_and_then_newest_first(self, world):
        note = world['note']
        for minutes in (1, 2, 3, 4):   # four this month: not quiet
            note(world['neighbour'], minutes)
        note(world['friend'], 60 * 24 * 10)
        latest = note(world['friend'], 60 * 24 * 3)
        assert timeline.quiet_friends(world['viewer']) == [(world['friend'], latest)]

    def test_someone_who_left_long_ago_is_not_a_quiet_friend(self, world):
        world['note'](world['friend'], 60 * 24 * 365)
        assert timeline.quiet_friends(world['viewer']) == []

    def test_following_nobody(self, world):
        assert timeline.quiet_friends(world['stranger']) == []

    def test_at_most_shown(self, world):
        world['note'](world['friend'], 60)
        world['note'](world['neighbour'], 30)
        assert [person.id for person, _ in timeline.quiet_friends(world['viewer'], shown=1)] == [world['neighbour'].id]


class TestThreads:
    """The length of an author's thread of replies to their own post."""
    def test_a_self_thread_counts_the_authors_chain(self, world):
        post = world['note'](world['friend'], 30)
        other = world['note'](world['neighbour'], 30)
        first = make_post_reply(post, world['friend'], '2/')
        second = make_post_reply(post, world['friend'], '3/')
        second.parent_id = first.id
        second.depth = 1
        make_post_reply(post, world['stranger'], 'a reply')
        stray = make_post_reply(post, world['friend'], 'a second top-level reply')
        stray.depth = 0
        make_post_reply(other, world['stranger'], 'someone else')
        db.session.commit()
        assert timeline.thread_lengths([post, other]) == {post.id: 3}
        assert timeline.thread_lengths([]) == {}


class TestAncestors:
    """The replies above a reply, from its stored path or by walking the parents."""
    def chain(self, world):
        """Three nested replies with their paths."""
        post = world['note'](world['stranger'], 30)
        top = make_post_reply(post, world['friend'], 'top')
        middle = make_post_reply(post, world['neighbour'], 'middle')
        leaf = make_post_reply(post, world['stranger'], 'leaf')
        middle.parent_id, middle.path, middle.depth = top.id, [0, top.id, middle.id], 1
        leaf.parent_id, leaf.path, leaf.depth = middle.id, [0, top.id, middle.id, leaf.id], 2
        top.path = [0, top.id]
        db.session.commit()
        return top, middle, leaf

    def test_from_the_path(self, world):
        top, middle, leaf = self.chain(world)
        assert timeline.reply_ancestors(leaf, world['viewer'].id) == [top, middle]
        assert timeline.reply_ancestors(top, world['viewer'].id) == []

    def test_a_broken_path_walks_the_parents(self, world):
        top, middle, leaf = self.chain(world)
        leaf.path = [0, 999999, leaf.id]
        db.session.commit()
        assert timeline.reply_ancestors(leaf, world['viewer'].id) == [top, middle]
        leaf.path = None
        middle.parent_id = 888888   # a parent nobody holds ends the walk
        db.session.commit()
        assert timeline.reply_ancestors(leaf, world['viewer'].id) == [middle]

    def test_a_loop_ends(self, world):
        top, middle, leaf = self.chain(world)
        leaf.path, top.parent_id = None, leaf.id
        db.session.commit()
        assert len(timeline.reply_ancestors(leaf, world['viewer'].id)) == 3

    def test_one_the_viewer_may_not_see_is_left_out(self, world):
        top, middle, leaf = self.chain(world)
        middle.visibility, middle.user_id = VISIBILITY_FOLLOWERS, world['stranger'].id   # someone the viewer does not follow
        db.session.commit()
        assert timeline.reply_ancestors(leaf, world['viewer'].id) == [top]


class TestSecurityReview:
    """What a viewer may not see must not show in a count, in the ancestors or as a boost, and the rows read are
    bounded.
    """

    def test_a_thread_counts_only_what_the_viewer_may_see(self, world):
        post = world['note'](world['stranger'], 30)
        open_reply = make_post_reply(post, world['stranger'], '2/')
        hidden = make_post_reply(post, world['stranger'], '3/')
        hidden.parent_id, hidden.depth, hidden.visibility = open_reply.id, 1, VISIBILITY_FOLLOWERS
        db.session.commit()
        assert timeline.thread_lengths([post], world['viewer'].id) == {post.id: 2}   # not 3: the viewer does not follow
        make_follow(world['viewer'], world['stranger'])
        assert timeline.thread_lengths([post], world['viewer'].id) == {post.id: 3}
        hidden.visibility, hidden.local_only = 'public', True
        db.session.commit()
        assert timeline.thread_lengths([post], None) == {post.id: 2}   # this-server-only: not for a visitor

    def test_a_thread_reads_a_bounded_number_of_rows(self, world, monkeypatch):
        monkeypatch.setattr(timeline, 'THREAD_ROWS', 2)
        post = world['note'](world['stranger'], 30)
        parent = None
        for number in range(5):
            reply = make_post_reply(post, world['stranger'], f'{number}/')
            if parent:
                reply.parent_id, reply.depth = parent.id, number
            parent = reply
        db.session.commit()
        assert timeline.thread_lengths([post], None) == {post.id: 3}

    def test_ancestors_leave_out_whom_the_viewer_blocked(self, world):
        top, middle, leaf = TestAncestors().chain(world)
        make_user_block(world['viewer'], world['neighbour'])   # middle's author
        assert timeline.reply_ancestors(leaf, world['viewer'].id) == [top]

    def test_a_muted_authors_post_does_not_come_back_as_a_boost(self, world):
        group_post = world['note'](world['stranger'], 60, community=world['group'])
        boost(world['friend'], group_post, 5)
        db.session.add(UserMute(muter_id=world['viewer'].id, muted_id=world['stranger'].id))
        db.session.commit()
        assert timeline.following(world['viewer']).entries == []

    def test_a_blocked_person_followed_still_leaves_the_timeline_and_the_lane(self, world):
        world['note'](world['friend'], 60 * 24 * 3)
        make_user_block(world['viewer'], world['friend'])
        assert timeline.following(world['viewer']).entries == []
        assert timeline.quiet_friends(world['viewer']) == []

    def test_a_boost_of_a_post_in_a_banned_community_is_left_out(self, world):
        group_post = world['note'](world['stranger'], 60, community=world['group'])
        boost(world['friend'], group_post, 5)
        world['group'].banned = True
        db.session.commit()
        assert timeline.following(world['viewer']).entries == []


class TestLive:
    """timeline.live: the posts a Live update found that the tab's page would list, so that what arrives live meets
    every rule of the page.
    """

    def test_only_the_posts_asked_about(self, world):
        asked = world['note'](world['stranger'], 2)
        world['note'](world['stranger'], 1)
        assert [entry.post.id for entry in timeline.live(world['viewer'], 'federated', [asked.id])] == [asked.id]
        assert timeline.live(world['viewer'], 'federated', []) == []

    def test_a_blocked_or_muted_author_never_arrives(self, world):
        blocked = world['note'](world['friend'], 1)
        muted = world['note'](world['neighbour'], 1)
        stranger = world['note'](world['stranger'], 1)
        make_user_block(world['viewer'], world['friend'])
        make_user_block(world['viewer'], world['stranger'])
        db.session.add(UserMute(muter_id=world['viewer'].id, muted_id=world['neighbour'].id))
        db.session.commit()
        for tab in ('local', 'federated'):
            assert timeline.live(world['viewer'], tab, [blocked.id, muted.id, stranger.id]) == [], tab

    def test_local_is_this_sites_people_and_federated_everyone(self, world):
        note = world['note']
        neighbours = note(world['neighbour'], 2)
        strangers = note(world['stranger'], 1)
        group = note(world['stranger'], 1, community=world['group'])
        hidden = note(world['neighbour'], 1, site_hidden_at=utcnow())
        unpublished = note(world['neighbour'], 1, status=POST_STATUS_REVIEWING)
        asked = [neighbours.id, strangers.id, group.id, hidden.id, unpublished.id]
        assert [entry.post.id for entry in timeline.live(world['viewer'], 'local', asked)] == [neighbours.id]
        assert [entry.post.id for entry in timeline.live(world['viewer'], 'federated', asked)] == \
            [strangers.id, neighbours.id]

    def test_a_followers_only_post_arrives_only_where_its_page_shows_it(self, world):
        hidden = world['note'](world['stranger'], 1, visibility=VISIBILITY_FOLLOWERS)
        assert timeline.live(world['viewer'], 'federated', [hidden.id]) == []
        assert hidden.id not in [entry.post.id for entry in timeline.federated(world['viewer']).entries]

    def test_no_microblogs_community_is_nothing(self, world):
        post = world['note'](world['stranger'], 1)
        world['microblogs'].kind = 'normal'
        db.session.commit()
        assert timeline.live(world['viewer'], 'federated', [post.id]) == []



class TestLiveFollowing:
    """timeline.live_following: the posts and replies that are newer than a cursor of the newest of each that the viewer
    was shown. following_cursor is where it starts.
    """

    SINCE = timedelta(hours=1)

    def live(self, world, after):
        return timeline.live_following(world['viewer'], after, utcnow() - self.SINCE, 40)

    def test_new_posts_and_replies_newest_first_and_the_cursor_past_them(self, world):
        note = world['note']
        seen = note(world['friend'], 30)
        old_reply = make_post_reply(seen, world['friend'], 'old')   # a remote author's: every feed carries it
        start = timeline.following_cursor(world['viewer'])
        assert start == (seen.id, old_reply.id)
        post = note(world['neighbour'], 3)
        reply = make_post_reply(seen, world['friend'], 'new')
        entries, cursor = self.live(world, start)
        assert [(entry.kind, entry.row_id) for entry in entries] == [('reply', reply.id), ('post', post.id)]
        assert entries[0].reply.id == reply.id and entries[0].post.id == seen.id
        assert cursor == (post.id, reply.id)
        assert self.live(world, cursor) == ([], cursor)

    def test_replies_to_one_post_fold_and_a_post_takes_its_own(self, world):
        note = world['note']
        root = note(world['friend'], 30)
        first = make_post_reply(root, world['friend'], 'one')
        second = make_post_reply(root, world['friend'], 'two')
        fresh = note(world['friend'], 0)
        on_fresh = make_post_reply(fresh, world['friend'], 'three')
        entries, _cursor = self.live(world, (root.id, 0))
        kinds = {(entry.kind, entry.post.id): entry for entry in entries}
        assert set(kinds) == {('post', fresh.id), ('reply', root.id)}
        assert [r.id for r in kinds[('post', fresh.id)].more] == [on_fresh.id]
        assert {kinds[('reply', root.id)].reply.id} | {r.id for r in kinds[('reply', root.id)].more} == \
            {first.id, second.id}

    def test_only_inside_the_window(self, world):
        root = world['note'](world['friend'], 30)
        old = make_post_reply(root, world['friend'], 'old')
        old.posted_at = utcnow() - timedelta(hours=2)
        world['note'](world['friend'], 120)
        db.session.commit()
        entries, cursor = self.live(world, (0, 0))
        assert [(entry.kind, entry.row_id) for entry in entries] == [('post', root.id)]
        assert cursor == (root.id, 0)

    @pytest.mark.parametrize('case', ['stranger', 'blocked', 'muted', 'followers_only', 'deleted', 'group',
                                      'hidden_root', 'unpublished_root', 'deleted_root', 'blocked_root',
                                      'followers_only_root', 'unseen_parent', 'blocked_parent'])
    def test_what_the_page_hides_never_arrives_nor_moves_the_cursor(self, world, case):
        note = world['note']
        root = note(world['friend'], 30)
        start = timeline.following_cursor(world['viewer'])
        author = world['stranger'] if case == 'stranger' else world['friend']
        parent = None
        if case in ('unseen_parent', 'blocked_parent'):
            parent = make_post_reply(root, world['stranger'], 'the parent')
            if case == 'unseen_parent':
                parent.visibility = VISIBILITY_FOLLOWERS   # the viewer does not follow its author
            db.session.commit()
            start = (start[0], parent.id)                   # past the parent whatever it is: only the reply is new
        if case == 'group':
            root = note(world['friend'], 30, community=world['group'])
        if case == 'hidden_root':
            root.site_hidden_at = utcnow()
        if case == 'unpublished_root':
            root.status = POST_STATUS_REVIEWING
        if case == 'deleted_root':
            root.deleted = True
        if case == 'followers_only_root':
            root.user_id, root.visibility = world['stranger'].id, VISIBILITY_FOLLOWERS
        db.session.commit()
        reply = make_post_reply(root, author, 'hidden')
        if parent is not None:
            reply.parent_id, reply.depth, reply.path = parent.id, 1, [0, parent.id, reply.id]
        if case == 'followers_only':
            reply.visibility = VISIBILITY_FOLLOWERS
            reply.user_id = world['stranger'].id
        if case == 'deleted':
            reply.deleted = True
        db.session.commit()
        if case == 'blocked':
            make_user_block(world['viewer'], world['friend'])
        if case in ('blocked_root', 'blocked_parent'):
            make_user_block(world['viewer'], world['stranger'])
            if case == 'blocked_root':
                root.user_id = world['stranger'].id
                db.session.commit()
        if case == 'muted':
            db.session.add(UserMute(muter_id=world['viewer'].id, muted_id=world['friend'].id))
            db.session.commit()
        entries, cursor = self.live(world, start)
        assert reply.id not in [entry.row_id for entry in entries if entry.kind == 'reply']
        assert cursor[1] == start[1]   # a reply the viewer may not see tells them nothing, not even its id

    def test_the_page_leaves_out_a_reply_to_a_parent_the_viewer_cannot_see(self, world):
        root = world['note'](world['friend'], 30)
        parent = make_post_reply(root, world['stranger'], 'the parent')
        parent.visibility = VISIBILITY_FOLLOWERS
        db.session.commit()
        reply = make_post_reply(root, world['friend'], 'to it')
        reply.parent_id, reply.depth, reply.path = parent.id, 1, [0, parent.id, reply.id]
        db.session.commit()
        def shown():   # the reply, as an entry or folded into its root's
            return {row.id for entry in timeline.following(world['viewer']).entries
                    for row in ([entry.reply] if entry.reply else []) + entry.more}
        assert reply.id not in shown()
        parent.visibility = 'public'
        db.session.commit()
        assert reply.id in shown()

    def test_the_cursor_starts_at_nothing(self, world):
        assert timeline.following_cursor(world['viewer']) == (0, 0)


class TestBlockedFollowed:
    """An author or booster on a server that the viewer blocked is left out, even though the viewer follows them."""

    def test_a_boost_by_a_followed_person_on_a_blocked_instance_is_left_out(self, world):
        group_post = world['note'](world['neighbour'], 60, community=world['group'])   # a local author
        boost(world['friend'], group_post, 5)
        assert ids(timeline.following(world['viewer'])) == [('boost', group_post.id)]   # the control
        make_instance_block(world['viewer'], world['friend'].instance)
        assert timeline.following(world['viewer']).entries == []

    def test_a_followed_person_on_a_blocked_instance_leaves_posts_and_replies(self, world):
        world['note'](world['friend'], 1)
        make_post_reply(world['note'](world['neighbour'], 9), world['friend'], 'hi')
        make_instance_block(world['viewer'], world['friend'].instance)
        assert [entry.post.user_id for entry in timeline.following(world['viewer']).entries] == \
            [world['neighbour'].id]
