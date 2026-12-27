"""`flask resend-outage` and app/outage_resend.py: after an outage of outbound federation, find what local members
posted, commented, voted and followed in the window, and queue each again through the task that first sent it.

A delivery refused with a 4xx other than 429 is not retried, so without this the window's activity would never reach
the peers that refused it.
"""
import itertools
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import cli, db, outage_resend
from app.constants import SRC_API
from app.models import CommunityMember, PostVote, UserFollower
from app.outage_resend import KINDS, Resend, plan
from app.shared.tasks.follows import follow_user, join_community
from app.shared.tasks.likes import vote_for_post, vote_for_reply
from app.shared.tasks.notes import make_reply
from app.shared.tasks.pages import make_post as make_post_task
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_post_reply_vote, \
    make_user

SINCE = datetime(2026, 1, 10)
UNTIL = datetime(2026, 1, 20)
DURING = datetime(2026, 1, 15)
_SERIAL = itertools.count(1)


@pytest.fixture
def world(app, db_session):
    """Our instance with alice on it, and a Lemmy and a PieFed peer with an account each."""
    local_instance = make_instance(app.config['SERVER_NAME'], software='piefed')
    lemmy = make_instance('lemmy.example', software='lemmy')
    piefed = make_instance('piefed.example', software='piefed')
    member = make_user(local_instance, 'alice', local=True)
    return SimpleNamespace(local=local_instance, lemmy=lemmy, piefed=piefed, member=member,
                           lemmy_user=make_user(lemmy, 'larry'), piefed_user=make_user(piefed, 'pat'))


def remote_community(name, instance):
    """A community hosted on `instance`."""
    community = make_community(name, host=instance.domain)
    community.ap_id = f'{name}@{instance.domain}'
    community.instance_id = instance.id
    db.session.commit()
    return community


def post_at(community, user, when=DURING, **columns):
    """A post by `user`, dated `when`, with any other columns set."""
    post = make_post(community, user, ap_id=None if user.is_local() else f'https://x.example/p/{next(_SERIAL)}')
    post.posted_at = when
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def reply_at(post, user, when=DURING, **columns):
    """A comment by `user`, dated `when`, with any other columns set."""
    reply = make_post_reply(post, user)
    reply.posted_at = when
    for column, value in columns.items():
        setattr(reply, column, value)
    db.session.commit()
    return reply


def post_vote(user, post, effect, federated_like, when=DURING):
    vote = PostVote(user_id=user.id, author_id=post.user_id, post_id=post.id, effect=effect,
                    federated_like=federated_like, created_at=when)
    db.session.add(vote)
    db.session.commit()
    return vote


def found(kind='post', **kwargs):
    """The (task, arguments) pairs that `plan` finds in the window for one kind."""
    return [(r.task, r.args) for r in plan(SINCE, UNTIL, kinds=(kind,), **kwargs)]


def test_a_post_in_a_remote_lemmy_community_in_the_window_is_resent(world):
    post = post_at(remote_community('tech', world.lemmy), world.member)

    resends = plan(SINCE, UNTIL, 'lemmy', kinds=('post',))

    assert [(r.kind, r.task, r.args) for r in resends] == [('post', make_post_task, (True, post.id))]
    assert resends[0].label == f'post {post.id} by alice in {post.community.link()}'


@pytest.mark.parametrize('when, resent', [(SINCE - timedelta(seconds=1), False), (SINCE, True),
                                          (UNTIL - timedelta(seconds=1), True), (UNTIL, False)])
def test_the_window_includes_since_and_excludes_until(world, when, resent):
    post = post_at(remote_community('tech', world.lemmy), world.member, when)

    assert found() == ([(make_post_task, (True, post.id))] if resent else [])


def test_without_until_the_window_runs_to_now(world):
    post = post_at(remote_community('tech', world.lemmy), world.member, datetime(2099, 1, 1))

    assert [r.args for r in plan(SINCE, kinds=('post',))] == [(True, post.id)]


@pytest.mark.parametrize('columns', [{'deleted': True}, {'visibility': 'followers'}, {'local_only': True}])
def test_a_deleted_followers_only_or_local_only_post_is_not_resent(world, columns):
    post_at(remote_community('tech', world.lemmy), world.member, **columns)

    assert found() == []


def test_an_unlisted_post_is_resent(world):
    post = post_at(remote_community('tech', world.lemmy), world.member, visibility='unlisted')

    assert found() == [(make_post_task, (True, post.id))]


def test_a_remote_authors_post_is_not_ours_to_resend(world):
    post_at(remote_community('tech', world.lemmy), world.lemmy_user)

    assert found() == []


@pytest.mark.parametrize('columns', [{'deleted': True}, {'banned': True}])
def test_a_deleted_or_banned_members_post_is_not_resent(world, columns):
    for column, value in columns.items():
        setattr(world.member, column, value)
    db.session.commit()
    post_at(remote_community('tech', world.lemmy), world.member)

    assert found() == []


def test_software_narrows_to_the_peers_that_refused(world):
    on_lemmy = post_at(remote_community('tech', world.lemmy), world.member)
    on_piefed = post_at(remote_community('cats', world.piefed), world.member)

    assert found(software='lemmy') == [(make_post_task, (True, on_lemmy.id))]
    assert found(software='LEMMY') == [(make_post_task, (True, on_lemmy.id))]
    assert sorted(found()) == sorted([(make_post_task, (True, on_lemmy.id)), (make_post_task, (True, on_piefed.id))])


def test_a_remote_community_with_no_instance_row_is_skipped(world):
    community = remote_community('tech', world.lemmy)
    post_at(community, world.member)
    community.instance_id = None
    db.session.commit()

    assert found() == []


def test_a_post_with_no_community_is_skipped(world):
    post = post_at(remote_community('tech', world.lemmy), world.member)
    post.community_id = None
    db.session.commit()

    assert found() == []


@pytest.mark.parametrize('columns', [{'local_only': True}, {'private': True},
                                     {'ap_deleted_at': datetime(2026, 1, 16)}])
def test_a_community_that_does_not_federate_is_skipped(world, columns):
    community = remote_community('tech', world.lemmy)
    post_at(community, world.member)
    for column, value in columns.items():
        setattr(community, column, value)
    db.session.commit()

    assert found() == []


def follow_from(community, user):
    """Make `user` a member of `community`."""
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id, is_banned=False))
    db.session.commit()


def test_a_post_in_our_own_community_with_a_lemmy_follower_is_resent(world):
    community = make_community('local')
    follow_from(community, world.lemmy_user)
    post = post_at(community, world.member)

    assert found(software='lemmy') == [(make_post_task, (True, post.id))]


def test_a_post_in_our_own_community_with_no_follower_on_that_software_is_skipped(world):
    community = make_community('local')
    follow_from(community, world.piefed_user)
    post_at(community, world.member)
    lonely = post_at(make_community('lonely'), world.member)

    assert found(software='lemmy') == []
    assert (make_post_task, (True, lonely.id)) not in found()


def test_a_comment_is_resent_with_its_parent(world):
    post = post_at(remote_community('tech', world.lemmy), world.lemmy_user)
    top = reply_at(post, world.member)
    answer = reply_at(post, world.member)
    answer.parent_id = top.id
    db.session.commit()

    resends = plan(SINCE, UNTIL, 'lemmy', kinds=('reply',))

    assert [(r.task, r.args) for r in resends] == [(make_reply, (True, top.id, None)),
                                                   (make_reply, (True, answer.id, top.id))]
    assert resends[0].label == f'comment {top.id} by alice in {post.community.link()}'


def test_a_followers_only_comment_is_not_resent(world):
    post = post_at(remote_community('tech', world.lemmy), world.lemmy_user)
    reply_at(post, world.member, visibility='followers')

    assert found('reply') == []


@pytest.mark.parametrize('effect, federated_like, direction', [(1.0, True, 'upvote'), (-1.0, False, 'downvote')])
def test_a_federated_vote_is_resent_in_its_direction(world, effect, federated_like, direction):
    post = post_at(remote_community('tech', world.lemmy), world.lemmy_user)
    post_vote(world.member, post, effect, federated_like)

    resends = plan(SINCE, UNTIL, 'lemmy', kinds=('vote',))

    assert [(r.task, r.args) for r in resends] == [
        (vote_for_post, (True, world.member.id, post.id, None, direction, True, None))]
    assert resends[0].label == f'{direction} by alice on post {post.id}'


@pytest.mark.parametrize('effect, federated_like', [(1.0, None), (1.0, False), (-1.0, True), (0.0, True), (None, True)])
def test_a_private_or_unreadable_vote_is_not_resent(world, effect, federated_like):
    """None was never sent (a private vote). The others do not say which way peers were told."""
    post = post_at(remote_community('tech', world.lemmy), world.lemmy_user)
    post_vote(world.member, post, effect, federated_like)

    assert found('vote') == []


def test_a_vote_on_a_deleted_post_or_outside_the_window_is_not_resent(world):
    community = remote_community('tech', world.lemmy)
    gone = post_at(community, world.lemmy_user, deleted=True)
    post_vote(world.member, gone, 1.0, True)
    old = post_at(community, world.lemmy_user)
    post_vote(world.member, old, 1.0, True, when=SINCE - timedelta(days=1))

    assert found('vote') == []


def test_a_vote_on_a_piefed_community_is_left_out_for_lemmy(world):
    post = post_at(remote_community('cats', world.piefed), world.piefed_user)
    post_vote(world.member, post, 1.0, True)

    assert found('vote', software='lemmy') == []


def test_a_remote_voters_vote_is_not_ours_to_resend(world):
    post = post_at(remote_community('tech', world.lemmy), world.member)
    post_vote(world.lemmy_user, post, 1.0, True)

    assert found('vote') == []


def test_a_comment_vote_is_resent_with_its_emoji(world):
    post = post_at(remote_community('tech', world.lemmy), world.lemmy_user)
    reply = reply_at(post, world.lemmy_user)
    vote = make_post_reply_vote(world.member, reply, 1.0)
    vote.federated_like = True
    vote.created_at = DURING
    vote.emoji = '🎉'
    db.session.commit()

    resends = plan(SINCE, UNTIL, 'lemmy', kinds=('vote',))

    assert [(r.task, r.args) for r in resends] == [
        (vote_for_reply, (True, world.member.id, reply.id, None, 'upvote', True, '🎉'))]
    assert resends[0].label == f'upvote by alice on comment {reply.id}'


def joined(user, community, when=DURING, banned=False):
    """Record that `user` joined `community` at `when`."""
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id, is_banned=banned, created_at=when))
    db.session.commit()


def test_joining_a_remote_lemmy_community_is_resent(world):
    community = remote_community('tech', world.lemmy)
    joined(world.member, community)

    resends = plan(SINCE, UNTIL, 'lemmy', kinds=('follow',))

    assert [(r.task, r.args) for r in resends] == [(join_community, (True, world.member.id, community.id, SRC_API))]
    assert resends[0].label == f'alice joins {community.link()}'


def test_joins_that_need_no_resend_are_skipped(world):
    joined(world.member, remote_community('tech', world.lemmy), when=SINCE - timedelta(days=1))
    joined(world.member, remote_community('news', world.lemmy), banned=True)
    joined(world.member, remote_community('cats', world.piefed))
    joined(world.lemmy_user, remote_community('memes', world.lemmy))
    joined(world.member, make_community('local'))
    legacy = make_community('legacy')   # a default-domain row with an ap_id is local by its URL
    legacy.ap_id = 'legacy@' + world.local.domain
    db.session.commit()
    joined(world.member, legacy)

    assert found('follow', software='lemmy') == []


def follow(local_user, remote_user, is_accepted=None, is_inward=False, when=DURING):
    db.session.add(UserFollower(local_user_id=local_user.id, remote_user_id=remote_user.id, is_accepted=is_accepted,
                                is_inward=is_inward, created_at=when))
    db.session.commit()


@pytest.mark.parametrize('is_accepted', [None, True])
def test_following_a_remote_person_is_resent_unless_rejected(world, is_accepted):
    follow(world.member, world.lemmy_user, is_accepted)

    resends = plan(SINCE, UNTIL, 'lemmy', kinds=('follow',))

    assert [(r.task, r.args) for r in resends] == [(follow_user, (world.lemmy_user.id, world.member.id))]
    assert resends[0].label == f'alice follows {world.lemmy_user.ap_id}'


def test_follows_that_need_no_resend_are_skipped(world):
    other = make_user(world.local, 'bob', local=True)
    follow(world.member, world.lemmy_user, is_accepted=False)                 # rejected
    follow(world.member, world.lemmy_user, is_inward=True)                    # they follow us
    follow(world.member, world.piefed_user)                                   # not on lemmy
    follow(world.member, other)                                               # a local person
    follow(world.member, world.lemmy_user, when=UNTIL + timedelta(days=1))    # after the window

    assert found('follow', software='lemmy') == []


def test_plan_lists_posts_then_comments_then_votes_then_follows(world):
    community = remote_community('tech', world.lemmy)
    joined(world.member, community)
    post = post_at(community, world.member)
    post_vote(world.member, post, 1.0, True)
    reply_at(post, world.member)

    assert [r.kind for r in plan(SINCE, UNTIL)] == ['post', 'reply', 'vote', 'follow']
    assert [r.kind for r in plan(SINCE, UNTIL, kinds=('vote', 'post'))] == ['post', 'vote']


@pytest.mark.parametrize('kwargs, message', [({'until': SINCE}, 'until must be after since'),
                                             ({'kinds': ('post', 'boost')}, 'unknown kinds: boost')])
def test_plan_refuses_a_bad_window_or_kind(world, kwargs, message):
    with pytest.raises(ValueError, match=message):
        plan(SINCE, **kwargs)


def test_apply_queues_each_resend_with_its_arguments():
    task = SimpleNamespace(delay=Mock())
    resends = [Resend('post', 'one', task, (True, 1)), Resend('vote', 'two', task, (True, 2, 3))]

    assert outage_resend.apply(resends) == 2
    assert [c.args for c in task.delay.call_args_list] == [(True, 1), (True, 2, 3)]


def test_the_kinds_are_pinned():
    assert KINDS == ('post', 'reply', 'vote', 'follow')


@pytest.fixture
def commands(app, world):
    cli.register(app)   # pyfedi.py registers the commands; the test app has none
    return app.test_cli_runner()


def test_the_command_lists_and_queues_nothing_without_apply(commands, world, monkeypatch):
    post = post_at(remote_community('tech', world.lemmy), world.member)
    queued = Mock()
    monkeypatch.setattr(Resend, 'queue', queued)

    result = commands.invoke(args=['resend-outage', '--since', '2026-01-10', '--until', '2026-01-20T00:00',
                                   '--software', 'lemmy'])

    assert result.exit_code == 0, result.output
    assert f'post: post {post.id} by alice' in result.output
    assert 'Would resend 1: 1 post, 0 reply, 0 vote, 0 follow. Nothing was queued; run again with --apply.' \
        in result.output
    queued.assert_not_called()


def test_the_command_queues_with_apply(commands, world, monkeypatch):
    post = post_at(remote_community('tech', world.lemmy), world.member)
    delay = Mock()
    monkeypatch.setattr(make_post_task, 'delay', delay)

    result = commands.invoke(args=['resend-outage', '--since', '2026-01-10T00:00:00', '--kind', 'post', '--apply'])

    assert result.exit_code == 0, result.output
    assert 'Queued 1: 1 post.' in result.output
    delay.assert_called_once_with(True, post.id)


def test_the_command_refuses_an_until_before_since(commands):
    result = commands.invoke(args=['resend-outage', '--since', '2026-01-20', '--until', '2026-01-10'])

    assert result.exit_code == 2
    assert 'until must be after since' in result.output


def test_the_command_refuses_an_unknown_kind(commands):
    result = commands.invoke(args=['resend-outage', '--since', '2026-01-10', '--kind', 'boost'])

    assert result.exit_code == 2
