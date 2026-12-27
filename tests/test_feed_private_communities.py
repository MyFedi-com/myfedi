"""Private communities in get_deduped_post_ids, for every viewer.

`Community.private` means invite-only: only members may see its posts. It is not `Post.private`, the microblog marker.
Membership widens the restriction, so an empty membership list means "no exceptions" and not "no filter", unlike the
block lists filtered beside it. The tests read the "All" feed (`community_ids=[-1]`), the widest one, which selects on
`show_all` alone.
"""
import uuid

from flask_login import login_user

from app import db
from app.utils import get_deduped_post_ids
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user


def feed_ids(app, viewer):
    """The "All" feed as `viewer`, signed in. A fresh result_id per call keeps the cached list of an earlier call out.
    """
    with app.test_request_context('/'):
        login_user(viewer)
        return get_deduped_post_ids(uuid.uuid4().hex, [-1], 'new')


def anon_feed_ids(app):
    """The same feed for a signed-out reader."""
    with app.test_request_context('/'):
        return get_deduped_post_ids(uuid.uuid4().hex, [-1], 'new')


def make_private_community(name: str):
    """A private community that keeps `show_all`. Without `show_all` the "All" feed would leave it out for a reason that
    has nothing to do with privacy.
    """
    community = make_community(name)
    community.private = True
    db.session.commit()
    assert community.show_all is True, 'show_all must stay True or the -1 feed excludes this for the wrong reason'
    return community


def test_a_viewer_in_no_private_community_does_not_see_a_private_communitys_post(
        app, db_session, redis_double):
    """The public post shows that the query returns something, so the private post's absence is not vacuous."""
    make_instance('privcomm1.example')
    bob = make_user(None, 'privcomm1bob', local=True)
    author = make_user(None, 'privcomm1author', local=True)
    private_community = make_private_community('privcomm1private')
    public_community = make_community('privcomm1public')
    private_post = make_post(private_community, author, 'https://privcomm1.example/posts/1')
    public_post = make_post(public_community, author, 'https://privcomm1.example/posts/2')

    ids = feed_ids(app, bob)

    assert public_post.id in ids, (
        f'the public community post should be in the All feed; got {ids!r}'
    )
    assert private_post.id not in ids, (
        f'LEAK: a viewer belonging to no private community was shown post '
        f'{private_post.id} from private community {private_community.id}; got {ids!r}'
    )


def test_an_anonymous_viewer_does_not_see_a_private_communitys_post(
        app, db_session, redis_double):
    make_instance('privcomm2.example')
    author = make_user(None, 'privcomm2author', local=True)
    private_community = make_private_community('privcomm2private')
    public_community = make_community('privcomm2public')
    private_post = make_post(private_community, author, 'https://privcomm2.example/posts/1')
    public_post = make_post(public_community, author, 'https://privcomm2.example/posts/2')

    ids = anon_feed_ids(app)

    assert public_post.id in ids, (
        f'the public community post should be in the anonymous All feed; got {ids!r}'
    )
    assert private_post.id not in ids, (
        f'LEAK: an anonymous viewer was shown post {private_post.id} from private '
        f'community {private_community.id}; got {ids!r}'
    )


def test_a_member_of_the_private_community_still_sees_its_posts(
        app, db_session, redis_double):
    """Refuses an over-broad filter: hiding private communities from everyone would pass the absence tests here."""
    make_instance('privcomm3.example')
    alice = make_user(None, 'privcomm3alice', local=True)
    author = make_user(None, 'privcomm3author', local=True)
    private_community = make_private_community('privcomm3private')
    make_community_member(alice, private_community)
    private_post = make_post(private_community, author, 'https://privcomm3.example/posts/1')

    ids = feed_ids(app, alice)

    assert private_post.id in ids, (
        f'a member of private community {private_community.id} must still see its '
        f'post {private_post.id}; got {ids!r} -- the fix is over-broad'
    )


def test_a_member_of_one_private_community_does_not_see_anothers_posts(
        app, db_session, redis_double):
    """Membership opens only the communities the viewer is in, not every private one."""
    make_instance('privcomm4.example')
    carol = make_user(None, 'privcomm4carol', local=True)
    author = make_user(None, 'privcomm4author', local=True)
    community_a = make_private_community('privcomm4privatea')
    community_b = make_private_community('privcomm4privateb')
    make_community_member(carol, community_a)
    post_a = make_post(community_a, author, 'https://privcomm4.example/posts/1')
    post_b = make_post(community_b, author, 'https://privcomm4.example/posts/2')

    ids = feed_ids(app, carol)

    assert post_a.id in ids, (
        f'Carol is a member of community {community_a.id} and must see its post; got {ids!r}'
    )
    assert post_b.id not in ids, (
        f'LEAK: Carol was shown post {post_b.id} from private community '
        f'{community_b.id}, which she is not a member of; got {ids!r}'
    )
