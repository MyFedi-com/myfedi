"""`find_community` decides which Community an incoming activity belongs to, by three strategies in order, the
first hit winning:

- addressing: `audience`, `cc`, `to` and `target`, on the activity and then on its object. The Public
  collection and any `/followers` url are never looked up;
- `inReplyTo`: the community of the parent Post, else of the parent PostReply;
- a PeerTube Video's `attributedTo` list: a bare string or a Group.

The string and list forms of an address go through separate code, so each rule is tested in both.
`seed_community_owner()` comes before every `make_community`, which hardcodes instance 1 and user 1.
"""
from app import db
from app.activitypub.util import find_community
from tests.factories import (make_community, make_post, make_post_reply, make_user,
                            seed_community_owner)


class TestAddressingStrategy:
    def test_audience_string_matching_a_community_is_found(self, app, db_session):
        seed_community_owner()
        community = make_community('audiencematch')
        assert find_community({'audience': community.ap_profile_id}) == community

    def test_cc_list_containing_a_matching_id_is_found(self, app, db_session):
        seed_community_owner()
        community = make_community('ccmatch')
        result = find_community({'cc': ['https://peer.example/u/someone', community.ap_profile_id]})
        assert result == community

    def test_outer_has_no_addressing_but_object_does(self, app, db_session):
        seed_community_owner()
        community = make_community('innermatch')
        result = find_community({'type': 'Create', 'object': {'to': community.ap_profile_id}})
        assert result == community

    def test_outer_wins_over_inner_when_they_name_different_communities(self, app, db_session):
        """The order is a rule: the sender's own addressing counts before the object's."""
        seed_community_owner()
        outer_community = make_community('outerwins')
        inner_community = make_community('innerloses')
        result = find_community({
            'to': outer_community.ap_profile_id,
            'object': {'to': inner_community.ap_profile_id},
        })
        assert result == outer_community

    def test_audience_string_matching_nothing_falls_through_to_the_next_strategy(self, app, db_session):
        instance = seed_community_owner()
        owner = make_user(instance, 'replyauthor')
        community = make_community('replytarget')
        post = make_post(community, owner, ap_id='https://peer.example/post/1')
        result = find_community({
            'audience': 'https://peer.example/c/doesnotexist',
            'inReplyTo': post.ap_id,
        })
        assert result == community

    def test_a_non_matching_addressing_value_does_not_prevent_a_video_match(self, app, db_session):
        seed_community_owner()
        community = make_community('videoafteraudiencemiss')
        result = find_community({
            'audience': 'https://peer.example/c/doesnotexist',
            'type': 'Video',
            'attributedTo': [community.ap_profile_id],
        })
        assert result == community

    def test_the_public_collection_is_never_looked_up_via_the_string_branch(self, app, db_session):
        """A Community whose ap_profile_id is the Public collection's url: an ordinary lookup would find it, so
        only the exclusion makes this None.
        """
        seed_community_owner()
        community = make_community('publiclookalike')
        community.ap_profile_id = 'https://www.w3.org/ns/activitystreams#Public'
        db.session.commit()
        assert find_community({'type': 'Note', 'to': 'https://www.w3.org/ns/activitystreams#Public'}) is None

    def test_the_public_collection_is_never_looked_up_via_the_list_branch(self, app, db_session):
        seed_community_owner()
        community = make_community('publiclistlookalike')
        community.ap_profile_id = 'https://www.w3.org/ns/activitystreams#Public'
        db.session.commit()
        assert find_community({'type': 'Note', 'cc': ['https://www.w3.org/ns/activitystreams#Public']}) is None

    def test_a_url_ending_followers_is_never_looked_up_via_the_list_branch(self, app, db_session):
        """A Community whose own ap_profile_id ends in '/followers', which an ordinary lookup would find."""
        seed_community_owner()
        community = make_community('followerslookalike')
        community.ap_profile_id = 'https://peer.example/c/followerslookalike/followers'
        db.session.commit()
        assert find_community({'type': 'Note', 'cc': [community.ap_profile_id]}) is None

    def test_a_url_ending_followers_is_never_looked_up_via_the_string_branch(self, app, db_session):
        seed_community_owner()
        community = make_community('followersstringlookalike')
        community.ap_profile_id = 'https://peer.example/c/followersstringlookalike/followers'
        db.session.commit()
        assert find_community({'type': 'Note', 'to': community.ap_profile_id}) is None

    def test_in_reply_to_present_but_explicitly_none_is_not_treated_as_a_lookup_key(self, app, db_session):
        """The decoy post has a null ap_id, so a lookup of None would find its community instead of the Video's."""
        instance = seed_community_owner()
        owner = make_user(instance, 'nonemarker')
        wrong_community = make_community('wrongvianone')
        decoy_post = make_post(wrong_community, owner, ap_id='https://peer.example/post/decoy')
        decoy_post.ap_id = None
        db.session.commit()
        right_community = make_community('rightvianone')
        result = find_community({
            'type': 'Video',
            'inReplyTo': None,
            'attributedTo': [right_community.ap_profile_id],
        })
        assert result == right_community


class TestInReplyToStrategy:
    def test_in_reply_to_naming_a_known_post_returns_its_community(self, app, db_session):
        instance = seed_community_owner()
        author = make_user(instance, 'postauthor')
        community = make_community('postcommunity')
        post = make_post(community, author, ap_id='https://peer.example/post/2')
        assert find_community({'inReplyTo': post.ap_id}) == community

    def test_in_reply_to_naming_a_known_post_reply_returns_its_community(self, app, db_session):
        instance = seed_community_owner()
        author = make_user(instance, 'replyauthor2')
        community = make_community('replycommunity')
        post = make_post(community, author, ap_id='https://peer.example/post/3')
        reply = make_post_reply(post, author)
        reply.ap_id = 'https://peer.example/comment/1'
        db.session.commit()
        assert find_community({'inReplyTo': reply.ap_id}) == community

    def test_in_reply_to_naming_nothing_known_returns_none(self, app, db_session):
        assert find_community({'type': 'Note', 'inReplyTo': 'https://peer.example/post/unknown'}) is None


class TestPeerTubeVideoStrategy:
    def test_attributed_to_a_group_dict_returns_its_community(self, app, db_session):
        seed_community_owner()
        community = make_community('videogroupcommunity')
        result = find_community({
            'type': 'Video',
            'attributedTo': [
                {'type': 'Person', 'id': 'https://peer.example/u/creator'},
                {'type': 'Group', 'id': community.ap_profile_id},
            ],
        })
        assert result == community

    def test_attributed_to_a_bare_string_returns_its_community(self, app, db_session):
        seed_community_owner()
        community = make_community('videostringcommunity')
        result = find_community({'type': 'Video', 'attributedTo': [community.ap_profile_id]})
        assert result == community

    def test_a_non_matching_string_in_attributed_to_continues_the_loop_to_none(self, app, db_session):
        result = find_community({'type': 'Video', 'attributedTo': ['https://peer.example/u/nonmatch']})
        assert result is None

    def test_a_non_matching_group_dict_in_attributed_to_continues_the_loop_to_none(self, app, db_session):
        result = find_community({
            'type': 'Video',
            'attributedTo': [{'type': 'Group', 'id': 'https://peer.example/c/nonexistent'}],
        })
        assert result is None

    def test_video_with_no_attributed_to_key_returns_none(self, app, db_session):
        assert find_community({'type': 'Video'}) is None

    def test_video_with_an_empty_attributed_to_list_returns_none(self, app, db_session):
        assert find_community({'type': 'Video', 'attributedTo': []}) is None

    def test_video_with_a_non_list_attributed_to_value_returns_none(self, app, db_session):
        """Present but not a list, which must not be iterated."""
        assert find_community({'type': 'Video', 'attributedTo': None}) is None


class TestCaseInsensitiveActorMatching:
    """`ap_profile_id` is stored in lower case, so each lookup lowers the peer's url first. Host and last path
    segment are what a peer varies. There is one test for each of the four places, as they are separate lines
    of code.
    """

    def test_a_mixed_case_audience_string_still_matches_the_stored_community(self, app, db_session):
        seed_community_owner()
        community = make_community('stringcasematch')
        result = find_community({'audience': 'https://Test.PieFed.Local/c/STRINGCASEMATCH'})
        assert result == community

    def test_a_mixed_case_cc_list_entry_still_matches_the_stored_community(self, app, db_session):
        seed_community_owner()
        community = make_community('listcasematch')
        result = find_community({'cc': ['https://Test.PieFed.Local/c/LISTCASEMATCH']})
        assert result == community

    def test_a_mixed_case_bare_string_in_attributed_to_still_matches(self, app, db_session):
        """There is no addressing here, so only the Video lookup can match."""
        seed_community_owner()
        community = make_community('videostringcasematch')
        result = find_community({
            'type': 'Video',
            'attributedTo': ['https://Test.PieFed.Local/c/VIDEOSTRINGCASEMATCH'],
        })
        assert result == community

    def test_a_mixed_case_group_dict_id_in_attributed_to_still_matches(self, app, db_session):
        seed_community_owner()
        community = make_community('videodictcasematch')
        result = find_community({
            'type': 'Video',
            'attributedTo': [
                {'type': 'Person', 'id': 'https://peer.example/u/creator'},
                {'type': 'Group', 'id': 'https://Test.PieFed.Local/c/VIDEODICTCASEMATCH'},
            ],
        })
        assert result == community


class TestNothingMatchesAnywhere:
    def test_an_activity_with_no_addressing_no_reply_and_no_video_match_returns_none(self, app, db_session):
        result = find_community({
            'type': 'Create',
            'to': 'https://peer.example/c/unrelated',
            'object': {'type': 'Note', 'cc': ['https://peer.example/u/nobody']},
        })
        assert result is None


class TestNonStringAddressingElementIsSkipped:
    """ActivityStreams allows an embedded object in `cc`, `to`, `audience` and `target`. A peer sends these
    unchecked, so an entry that is not a string is skipped, not a crash that loses the activity.
    """

    def test_a_non_string_element_in_a_cc_list_is_skipped_and_returns_none(self, app, db_session):
        assert find_community({'cc': [{'type': 'Person', 'id': 'https://peer.example/u/mallory'}]}) is None

    def test_a_non_string_element_followed_by_a_matching_string_still_finds_the_community(self, app, db_session):
        """The bad entry is skipped; the search does not stop at it. The test above cannot tell the two apart."""
        seed_community_owner()
        community = make_community('afterbadentry')
        result = find_community({'cc': [{'type': 'Person', 'id': 'https://peer.example/u/mallory'},
                                        community.ap_profile_id]})
        assert result == community


class TestMissingTypeKeyReturnsNone:
    """Lemmy's Add and Remove, and a post fetched for a search, reach `find_community` with an object whose
    `type` nobody has checked. One without a `type` is not a Video.
    """

    def test_an_object_with_no_type_key_returns_none(self, app, db_session):
        assert find_community({'type': 'Add', 'object': {'id': 'https://peer.example/x'}}) is None


class TestANonDictObject:
    """An `object` may be a url instead of an object: Lemmy's Add and Remove send one."""

    def test_the_outer_addressing_is_still_read_when_object_is_a_string(
            self, app, db_session):
        """The inner object is skipped, and the outer `audience` still matches."""
        seed_community_owner()
        community = make_community('addedto')

        result = find_community({'type': 'Add',
                                 'object': 'https://peer.example/u/alice',
                                 'audience': community.ap_profile_id})

        assert result == community

    def test_the_inner_addressing_is_read_when_object_is_a_dict(self, app,
                                                               db_session):
        """The outer activity has no addressing, so only the inner read can give this answer."""
        seed_community_owner()
        community = make_community('innerobject')

        result = find_community({'type': 'Create',
                                 'object': {'audience': community.ap_profile_id}})

        assert result == community

    def test_a_string_object_naming_nothing_answers_none(self, app, db_session):
        seed_community_owner()
        make_community('unrelated')

        assert find_community({'type': 'Add',
                               'object': 'https://peer.example/u/alice'}) is None
