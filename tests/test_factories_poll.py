"""The poll factories write what the code reads."""
from app.models import Poll, PollChoice
from tests.factories import (make_poll, make_poll_choice, make_post, make_user,
                             seed_community_owner, make_community)


def test_make_poll_is_keyed_by_its_post_and_finds_its_choices(app, db_session):
    """A poll's primary key is its post's id, and the inbox looks it up by that. A vote is matched by `choice_text`, so
    the two choices differ.
    """
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    author = make_user(instance, 'author')
    post = make_post(community, author, 'https://peer.example/post/1')

    poll = make_poll(post, mode='multiple')
    make_poll_choice(post, 'yes', sort_order=0)
    make_poll_choice(post, 'no', sort_order=1)

    assert db_session.get(Poll, post.id) is poll
    assert poll.mode == 'multiple'  # passed, not the default
    assert poll.local_only is False

    texts = {c.choice_text for c in db_session.query(PollChoice).filter_by(post_id=post.id)}
    assert texts == {'yes', 'no'}
