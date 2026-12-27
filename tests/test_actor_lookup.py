"""`validate_remote_actor` with the actor already in hand (app/activitypub/actor_lookup.py).

A podcast's Community shares its ActivityPub id with a User. The Community is refused when that User is banned or
deleted, so a ban of the podcast hides both, whether or not the Community's own row records it. A caller that passes
`allow_banned` still sees it.
"""
import pytest
from sqlalchemy import text

from app import db
from app.activitypub.actor_lookup import validate_remote_actor
from app.models import Community
from tests.factories import make_site, make_user, peer_instance

PEER = 'casts.example'


@pytest.fixture
def podcast(app, db_session):
    """A podcast's User and the Community of the same ActivityPub id."""
    make_site()
    owner = make_user(peer_instance(PEER), 'show')
    community = Community(name='show', title='The Show', ap_id=f'show@{PEER}', ap_profile_id=owner.ap_profile_id,
                          ap_domain=PEER, user_id=owner.id, instance_id=owner.instance_id)
    db.session.add(community)
    db.session.commit()
    return owner, community


def test_a_podcast_community_whose_user_is_in_good_standing_passes(podcast):
    _, community = podcast
    assert validate_remote_actor(community.ap_profile_id, community) is True


@pytest.mark.parametrize('refusal', ['banned', 'deleted'])
def test_a_podcast_community_whose_user_is_refused_is_refused_too(podcast, refusal):
    """Through the ORM the refusal is mirrored onto the Community's own `banned` flag (app/discovery/podcast.py)."""
    owner, community = podcast
    setattr(owner, refusal, True)
    db.session.commit()

    assert community.banned is True
    assert validate_remote_actor(community.ap_profile_id, community) is False


@pytest.mark.parametrize('refusal', ['UPDATE "user" SET banned = true WHERE id = :id',
                                     'UPDATE "user" SET deleted = true WHERE id = :id'], ids=['banned', 'deleted'])
def test_a_refusal_written_past_the_orm_still_hides_the_community(podcast, refusal):
    """A raw-SQL write skips the attribute events that mirror the flag, so the Community's own row still reads unbanned:
    its User has to be checked as well."""
    owner, community = podcast
    db.session.execute(text(refusal), {'id': owner.id})
    db.session.commit()
    db.session.expire_all()

    assert community.banned is False
    assert validate_remote_actor(community.ap_profile_id, community) is False


def test_allow_banned_lets_a_caller_see_it_anyway(podcast):
    """`allow_banned` is for the paths that must still read a refused actor, such as an Undo of its Follow."""
    owner, community = podcast
    owner.banned = True
    db.session.commit()

    assert validate_remote_actor(community.ap_profile_id, community, allow_banned=True) is True

