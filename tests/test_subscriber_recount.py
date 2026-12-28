"""A community's subscriber counts after the changes that touch many memberships at once, or that a peer makes: an
account's deletion, a peer that refuses a community's posts, and a moderator list read again."""
import pytest

from app import db
from app.activitypub.signature import fix_local_community_membership
from app.models import Community, CommunityMember, recount_subscribers
from app.utils import get_task_session
from tests.factories import make_community, make_community_member, make_instance, make_user


@pytest.fixture
def people(app, db_session):
    """A local community with two local members, two from remote.example, a bot and a banned person."""
    make_instance('test.piefed.local', software='piefed')
    remote = make_instance('remote.example', software='lemmy')
    admin = make_user(None, 'admin', local=True)
    community = make_community('counted')
    here = [admin, make_user(None, 'second', local=True)]
    there = [make_user(remote, name) for name in ('third', 'fourth')]
    bot, banned = make_user(None, 'robot', local=True), make_user(None, 'banned', local=True)
    bot.bot, banned.banned = True, True
    for person in (*here, *there, bot, banned):
        make_community_member(person, community)
    db.session.commit()
    recount_subscribers([community], db.session)
    db.session.commit()
    return {'community': community, 'here': here, 'there': there, 'bot': bot, 'banned': banned}


def counts(community):
    """(local, total) as the database has them."""
    db.session.expire_all()
    row = db.session.get(Community, community.id)
    return row.subscriptions_count, row.total_subscriptions_count


def test_a_recount_leaves_out_bots_and_banned_people(people):
    assert counts(people['community']) == (2, 4)


def test_a_recount_of_nothing_asks_nothing(app, db_session):
    recount_subscribers([], None)


def test_a_remote_communitys_total_is_its_own_servers(people):
    away = make_community('away', host='remote.example')
    away.ap_id, away.total_subscriptions_count = 'away@remote.example', 900
    make_community_member(people['here'][0], away)
    db.session.commit()
    recount_subscribers([away], db.session)
    db.session.commit()
    assert counts(away) == (1, 900)


@pytest.mark.parametrize('who, left', [('here', (1, 3)), ('there', (2, 3)), ('bot', (2, 4)), ('banned', (2, 4))])
def test_a_deleted_account_is_no_longer_counted(people, who, left):
    """One already left out of the count does not lower it."""
    person = people[who][1] if who in ('here', 'there') else people[who]
    person.delete_dependencies()
    db.session.commit()
    assert counts(people['community']) == left


def test_a_bot_that_joins_or_leaves_is_not_counted(people):
    community = people['community']
    for change in (1, -1):
        community.count_subscriber(people['bot'], change)
        db.session.commit()
        assert counts(community) == (2, 4)


def test_members_dropped_for_a_peer_that_refuses_the_community_are_uncounted(people):
    community = people['community']
    community.private_key = 'a-key'
    db.session.commit()
    session = get_task_session()
    try:
        fix_local_community_membership('https://remote.example/inbox', 'a-key', session)
        session.commit()
    finally:
        session.close()
    assert CommunityMember.query.filter_by(community_id=community.id).count() == 4
    assert counts(community) == (2, 2)
