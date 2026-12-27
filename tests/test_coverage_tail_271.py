"""Small answers in `app/utils.py`, `app/models.py` and `app/activitypub/util.py`: who may post in a community on a
banned instance, resolving an embedded actor, reusing a licence or a hashtag, undoing a boost, what a deletion takes out
of a cross-post list, and a few readers of text, types and ids.
"""
from unittest.mock import patch

import httpx
import pytest
from flask import current_app, g

from app import db
from app.activitypub.util import find_actor_or_create_cached, find_licence_or_create, undo_boost
from app.activitypub.objects import find_hashtag_or_create
from app.models import Licence, Passkey, Post, Site, Tag, User
from app.utils import (can_create_post, markdown_to_text, mime_type_using_head,
                       pending_communities)
from tests.factories import (make_community, make_community_member, make_instance, make_post,
                             make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('lastland')
    author = make_user(api_baseline.instance_local, 'lastauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


class TestWhoMayPostInACommunity:
    """`can_create_post` for a community on an instance the account is banned from."""

    def test_somebody_who_banned_the_communitys_instance_may_not_post(self, env):
        """Two checks in `can_create_post` refuse this: the account's banned communities already include every community
        on a banned instance, and the instance is then checked by itself. The test cannot tell which one answered.
        """
        from app import cache
        from app.models import InstanceBan
        from app.utils import banned_instances

        peer = make_instance('banned-by-me.example')
        db.session.commit()
        remote_community = make_community('faraway', host='banned-by-me.example')
        remote_community.instance_id = peer.id
        db.session.commit()
        # `InstanceBan` is one account's list. `BannedInstances` is the instance-wide one that an admin keeps.
        db.session.add(InstanceBan(user_id=env.author.id, instance_id=peer.id))
        env.author.verified = True
        env.author.private_key = '-----BEGIN PRIVATE KEY-----x'
        db.session.commit()
        cache.delete_memoized(banned_instances, env.author.id)

        assert can_create_post(env.author, remote_community) is False

    def test_somebody_with_no_ban_may_post(self, env):
        """The control: the refusal above is for the ban, not for the community being remote."""
        peer = make_instance('fine-by-me.example')
        db.session.commit()
        remote_community = make_community('friendly', host='fine-by-me.example')
        remote_community.instance_id = peer.id
        # A local account is refused earlier unless it is verified and has a signing key.
        env.author.verified = True
        env.author.private_key = '-----BEGIN PRIVATE KEY-----x'
        db.session.commit()

        assert can_create_post(env.author, remote_community) is True


class TestResolvingAnActorAPeerEmbedded:
    """`find_actor_or_create_cached` given an actor object, or a url."""

    def test_an_embedded_actor_object_is_read_by_its_id(self, env):
        """A peer may put the whole actor document where a url is expected, and the code below works on strings."""
        remote = make_user(env.baseline.instance_remote, 'embedded')
        remote.ap_profile_id = 'https://remote.piefed.test/u/embedded'
        remote.ap_public_url = 'https://remote.piefed.test/u/embedded'
        db.session.commit()

        found = find_actor_or_create_cached(
            {'type': 'Person', 'id': 'https://remote.piefed.test/u/embedded'},
            create_if_not_found=False)

        assert found is not None
        assert found.id == remote.id

    def test_a_plain_url_still_resolves(self, env):
        remote = make_user(env.baseline.instance_remote, 'plainurl')
        remote.ap_profile_id = 'https://remote.piefed.test/u/plainurl'
        remote.ap_public_url = 'https://remote.piefed.test/u/plainurl'
        db.session.commit()

        found = find_actor_or_create_cached('https://remote.piefed.test/u/plainurl',
                                            create_if_not_found=False)

        assert found is not None
        assert found.id == remote.id


class TestFindingWhatAlreadyExists:
    """The helpers run for each licence or hashtag a post names, so one that always created would add a duplicate every
    time.
    """

    def test_an_existing_licence_is_reused(self, env):
        first = find_licence_or_create('CC BY-SA 4.0')
        db.session.commit()

        second = find_licence_or_create('CC BY-SA 4.0')
        db.session.commit()

        assert second.id == first.id
        assert Licence.query.filter_by(name='CC BY-SA 4.0').count() == 1

    def test_a_licence_name_is_matched_after_stripping(self, env):
        first = find_licence_or_create('CC BY 4.0')
        db.session.commit()

        assert find_licence_or_create('  CC BY 4.0  ').id == first.id

    def test_an_existing_hashtag_is_reused(self, env):
        first = find_hashtag_or_create('#Photography')
        db.session.commit()

        second = find_hashtag_or_create('#photography')
        db.session.commit()

        assert second.id == first.id
        assert Tag.query.filter_by(name='photography').count() == 1

    def test_the_hash_is_optional_and_the_display_form_is_kept(self, env):
        """Lookups ignore case. The display form is what a page shows."""
        tag = find_hashtag_or_create('Photography')
        db.session.commit()

        assert tag.name == 'photography'
        assert tag.display_as == 'Photography'


class TestUndoingABoost:
    """`undo_boost`."""

    def test_a_boost_with_no_target_is_refused_before_any_lookup(self, env):
        """`Post.ap_id` is nullable. Without the guard, an Undo naming nothing would find a post with no `ap_id` and
        remove a boost from it, so such a post is seeded here.
        """
        orphan = make_post(env.community, env.author, ap_id='https://test.piefed.local/o/1')
        db.session.commit()
        orphan.ap_id = None
        db.session.commit()
        removed = []

        with patch('app.activitypub.util.remove_boost',
                   side_effect=lambda p, u: removed.append(p.id)):
            assert undo_boost(None, env.author) is None
            assert undo_boost('', env.author) is None

        assert removed == []

    def test_a_boost_of_a_post_that_is_not_here_is_refused(self, env):
        assert undo_boost('https://peer.example/statuses/never-seen', env.author) is None

    def test_a_boost_of_a_post_that_is_here_is_undone(self, env):
        """The control for the refusals above. The caller logs the outcome, and the returned post is all it has to go
        on.
        """
        post = make_post(env.community, env.author, ap_id='https://peer.example/statuses/1')
        db.session.commit()
        removed = []

        with patch('app.activitypub.util.remove_boost',
                   side_effect=lambda p, u: removed.append((p.id, u.id))):
            answer = undo_boost('https://peer.example/statuses/1', env.author)

        assert answer is not None
        assert answer.id == post.id
        assert removed == [(post.id, env.author.id)]


class TestWhatADeleteTakesOutOfItsSiblings:
    """The cross-post lists of other posts after a deletion."""

    def test_a_deleted_post_is_removed_from_its_cross_posts(self, env):
        """The list is rendered as "also posted in", so a deleted post left in it is a dead link."""
        from app.activitypub.util import delete_post_or_comment

        first = make_post(env.community, env.author, ap_id='https://test.piefed.local/c/1')
        first.url = 'https://news.example/story'
        db.session.commit()
        first.calculate_cross_posts()
        db.session.commit()
        second = make_post(env.community, env.author, ap_id='https://test.piefed.local/c/2')
        second.url = 'https://news.example/story'
        db.session.commit()
        second.calculate_cross_posts()
        db.session.commit()
        db.session.expire_all()
        assert db.session.get(Post, first.id).cross_posts == [second.id]

        delete_post_or_comment(env.author, second, False,
                               {'id': 'https://test.piefed.local/activities/delete/1',
                                'type': 'Delete'}, None)
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, first.id).cross_posts == []


class TestTurningMarkdownIntoText:
    """`markdown_to_text`."""

    def test_an_empty_body_is_empty_text(self, env):
        """`Post.body` is NULL for a link post."""
        assert markdown_to_text(None) == ''
        assert markdown_to_text('') == ''

    def test_a_heading_marker_is_removed(self, env):
        assert markdown_to_text('# A heading') == 'A heading'


class TestTheCommunitiesSomebodyIsWaitingOn:
    """`pending_communities`."""

    def test_a_pending_join_request_is_listed(self, env):
        """Draws the "pending" state of a community's button."""
        from app.models import CommunityJoinRequest

        other = make_community('waitingland')
        db.session.commit()
        db.session.add(CommunityJoinRequest(user_id=env.author.id, community_id=other.id))
        db.session.commit()

        assert pending_communities(env.author.id) == [other.id]

    def test_an_anonymous_visitor_is_waiting_on_nothing(self, env):
        """`User.get_id()` answers 0 for an anonymous visitor. The guard only saves a query: no row can have either id.
        """
        assert pending_communities(None) == []
        assert pending_communities(0) == []


def _answer(url, headers):
    """A 200 answer to a HEAD request. `raise_for_status` needs the response to carry its request."""
    return httpx.Response(200, headers=headers,
                          request=httpx.Request('HEAD', url))


class TestWhatAHeadRequestAnswers:
    """`mime_type_using_head`."""

    def test_a_response_with_no_content_type_is_no_type(self, env):
        """Callers read the empty string as "no answer"."""
        from app import cache

        cache.delete_memoized(mime_type_using_head)
        with patch('app.utils.httpx_client.head',
                   return_value=_answer('https://peer.example/mystery', {})):
            assert mime_type_using_head('https://peer.example/mystery') == ''

    def test_octet_stream_is_treated_as_no_type_too(self, env):
        """Such a server has not identified the file, so the caller should fall back to the extension."""
        from app import cache

        cache.delete_memoized(mime_type_using_head)
        with patch('app.utils.httpx_client.head',
                   return_value=_answer('https://peer.example/bytes',
                                        {'content-type': 'application/octet-stream'})):
            assert mime_type_using_head('https://peer.example/bytes') == ''

    def test_a_named_type_is_returned(self, env):
        from app import cache

        cache.delete_memoized(mime_type_using_head)
        with patch('app.utils.httpx_client.head',
                   return_value=_answer('https://peer.example/x.png',
                                        {'content-type': 'image/png'})):
            assert mime_type_using_head('https://peer.example/x.png') == 'image/png'


class TestTwoSmallModelReaders:
    """`User.get_id`, `User.get_by_email` and the text form of a `Passkey`."""

    def test_an_anonymous_visitor_has_the_id_zero(self, env):
        """`pending_communities` is one of the readers that test for 0."""
        anonymous = User()
        anonymous.id = 7

        with patch.object(User, 'is_authenticated', False):
            assert anonymous.get_id() == 0

    def test_an_account_is_found_by_email_after_stripping(self, env):
        """This is the password reset lookup, and an address is often pasted with a space."""
        env.author.email = 'last@example.test'
        db.session.commit()

        assert User.get_by_email('  last@example.test  ').id == env.author.id
        assert User.get_by_email('nobody@example.test') is None

    def test_a_passkey_describes_itself(self, env):
        """The device name is what tells a person's keys apart in a traceback or a shell."""
        passkey = Passkey(user_id=env.author.id, device='A phone',
                          passkey_id='a-passkey-id', public_key=b'y')
        db.session.add(passkey)
        db.session.commit()

        assert repr(passkey) == f'<Passkey {passkey.id} A phone>'
