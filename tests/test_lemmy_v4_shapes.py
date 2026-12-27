"""Lemmy 1.0's types made from the alpha API's. What a viewer may not see carries nothing of itself, its counts
included.
"""
from app.api.alpha.views import _neutral_post
from app.lemmy.v4 import shapes
from tests import lemmy_v4_contract as contract
from tests.factories import make_community, make_community_member, make_post, make_post_vote, make_user


def test_a_neutral_post_carries_no_counts(app, api_baseline):
    author, voter = make_user(None, 'lemmyfourneutral', local=True), make_user(None, 'lemmyfourvoter', local=True)
    post = make_post(make_community('lemmyfourneutral'), author, ap_id='https://test.piefed.local/post/fourneutral')
    make_post_vote(voter, post, 1)
    post.up_votes, post.reply_count = 5, 3
    with app.test_request_context('/api/v4/comment/list'):
        neutral = shapes.post(_neutral_post(post))
    assert (neutral['score'], neutral['upvotes'], neutral['comments']) == (0, 0, 0)
    assert contract.problems(shapes.clean(neutral), 'Post') == []


def test_whether_the_viewer_moderates_is_asked_once_a_request(app, api_baseline):
    moderator = make_user(None, 'lemmyfourmod', local=True)
    theirs, other = make_community('lemmyfourtheirs'), make_community('lemmyfourother')
    make_community_member(moderator, theirs, is_moderator=True)
    with app.test_request_context('/api/v4/community', headers={'Authorization':
                                                                 f'Bearer {moderator.encode_jwt_token()}'}):
        assert (shapes.can_mod(theirs.id), shapes.can_mod(other.id), shapes.can_mod(theirs.id)) == (True, False, True)
    with app.test_request_context('/api/v4/community'):
        assert shapes.can_mod(theirs.id) is False
