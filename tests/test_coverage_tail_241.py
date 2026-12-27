"""Helpers in app/models.py: whether an instance's votes are public, an instance's counts and when it is given up on,
how much an account has posted and stored, its flair in a community, and which instances a conversation reaches.
"""
import os
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import (Conversation, File, Instance, Site, User, UserFlair,
                        conversation_member, utcnow)
from tests.factories import (make_community, make_community_flair, make_instance,
                             make_post, make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    return SimpleNamespace(app=app, site=site, baseline=api_baseline)


class TestWhetherAPeerSeesWhoVoted:
    """`Instance.votes_are_public` is true for four kinds of software, unless an admin has marked the instance as
    trusted.
    """

    def _instance(self, domain, software, trusted=False):
        instance = make_instance(domain)
        instance.software = software
        instance.trusted = trusted
        db.session.commit()
        return instance

    @pytest.mark.parametrize('software', ['lemmy', 'mbin', 'kbin', 'guppe groups'])
    def test_an_untrusted_peer_running_one_of_the_four_gets_public_votes(self, env,
                                                                        software):
        assert self._instance(f'{software.replace(" ", "")}.example',
                              software).votes_are_public() is True

    @pytest.mark.parametrize('software', ['LEMMY', 'Mbin', 'Guppe Groups'])
    def test_the_software_name_is_compared_in_lower_case(self, env, software):
        """A peer's nodeinfo may write its name in any case."""
        assert self._instance('cased.example', software).votes_are_public() is True

    @pytest.mark.parametrize('software', ['piefed', 'mastodon', 'sublinks', ''])
    def test_any_other_software_gets_private_votes(self, env, software):
        """Anything not on the list is private, another PieFed included."""
        assert self._instance('other.example', software).votes_are_public() is False

    @pytest.mark.parametrize('software', ['lemmy', 'piefed'])
    def test_a_trusted_peer_always_gets_private_votes(self, env, software):
        """Both a peer on the list and one that is not, so this is about trust and not about the list."""
        assert self._instance('trusted.example', software,
                              trusted=True).votes_are_public() is False

    def test_trust_is_an_identity_test(self, env):
        """The column is nullable, and a peer whose trust was never set is not trusted."""
        instance = self._instance('untouched.example', 'lemmy')
        instance.trusted = None
        db.session.commit()

        assert instance.votes_are_public() is True


class TestWhatAnInstancePageCounts:

    @pytest.fixture
    def seeded(self, env):
        peer = make_instance('counted.example')
        other = make_instance('ignored.example')
        author = make_user(peer, 'peerauthor')
        # A second account on the peer, so its count of users differs from its count of communities. With one of each,
        # a query on the wrong table would give the same answer.
        make_user(peer, 'peerreader')
        make_user(other, 'otherauthor')
        community = make_community('countedland', host='counted.example')
        community.instance_id = peer.id
        elsewhere = make_community('ignoredland', host='ignored.example')
        elsewhere.instance_id = other.id
        db.session.commit()
        post = make_post(community, author, ap_id='https://counted.example/p/1')
        post.instance_id = peer.id
        reply = make_post_reply(post, author, body='a reply')
        reply.instance_id = peer.id
        db.session.commit()
        env.peer = peer
        env.other = other
        env.community = community
        env.post = post
        return env

    def test_each_count_counts_only_this_instances_rows(self, seeded):
        """The second instance shows that each count is limited to its own instance's rows."""
        assert seeded.peer.post_count() == 1
        assert seeded.peer.post_replies_count() == 1
        assert seeded.peer.known_communities_count() == 1
        assert seeded.peer.known_users_count() == 2

        assert seeded.other.post_count() == 0
        assert seeded.other.post_replies_count() == 0
        assert seeded.other.known_communities_count() == 1
        assert seeded.other.known_users_count() == 1

    def test_the_repr_names_the_domain(self, seeded):
        """The repr goes into the keys of memoized functions as well as into logs."""
        assert repr(seeded.peer) == '<Instance counted.example>'


class TestWhenAPeerStopsBeingPolled:
    """A live peer goes dormant after more than 2 failures. A dormant one is given up on for good after more than 7."""

    def _instance(self, failures, dormant):
        instance = make_instance('flaky.example')
        instance.failures = failures
        instance.dormant = dormant
        instance.gone_forever = False
        db.session.commit()
        return instance

    @pytest.mark.parametrize('failures,expected', [(2, False), (3, True)])
    def test_a_live_peer_goes_dormant_after_more_than_two_failures(self, env, failures,
                                                                  expected):
        instance = self._instance(failures, dormant=False)

        instance.update_dormant_gone()

        assert instance.dormant is expected
        assert instance.gone_forever is False

    @pytest.mark.parametrize('failures,expected', [(7, False), (8, True)])
    def test_a_dormant_peer_is_given_up_on_after_more_than_seven(self, env, failures,
                                                                expected):
        instance = self._instance(failures, dormant=True)

        instance.update_dormant_gone()

        assert instance.gone_forever is expected
        assert instance.dormant is True

    def test_a_live_peer_is_never_given_up_on_directly(self, env):
        """One long outage must not discard a peer in one step."""
        instance = self._instance(100, dormant=False)

        instance.update_dormant_gone()

        assert instance.gone_forever is False
        assert instance.dormant is True

    @pytest.mark.parametrize('method', ['can_poll', 'can_event'])
    def test_lemmy_is_not_polled_or_sent_events(self, env, method):
        lemmy = make_instance('lemmy.example')
        lemmy.software = 'lemmy'
        piefed = make_instance('piefed.example')
        piefed.software = 'piefed'
        db.session.commit()

        assert getattr(lemmy, method)() is False
        assert getattr(piefed, method)() is True


class TestHowMuchAUserHasPosted:

    def test_posts_and_replies_are_added_together(self, env):
        """An account that has never replied would not show a missing half."""
        community = make_community('contentland')
        author = make_user(env.baseline.instance_local, 'prolific', local=True)
        quiet = make_user(env.baseline.instance_local, 'quiet', local=True)
        db.session.commit()
        first = make_post(community, author, ap_id='https://test.piefed.local/c/1')
        make_post(community, author, ap_id='https://test.piefed.local/c/2')
        make_post_reply(first, author, body='mine')
        make_post_reply(first, quiet, body='theirs')
        db.session.commit()

        assert author.num_content() == 3
        assert quiet.num_content() == 1


class TestMeasuringStoredFiles:

    def _file(self, tmp_path, name, size, thumbnail_size=None):
        path = tmp_path / name
        path.write_bytes(b'x' * size)
        thumbnail = None
        if thumbnail_size is not None:
            thumbnail = tmp_path / f'thumb_{name}'
            thumbnail.write_bytes(b'x' * thumbnail_size)
        row = File(file_path=str(path),
                   thumbnail_path=str(thumbnail) if thumbnail else None,
                   source_url=f'https://test.piefed.local/{name}')
        db.session.add(row)
        db.session.commit()
        return row

    def test_a_files_size_is_itself_plus_its_thumbnail(self, env, tmp_path):
        """The two sizes differ, so counting one of them twice would show."""
        row = self._file(tmp_path, 'image.png', 100, thumbnail_size=7)

        assert row.filesize() == 107

    def test_a_file_with_no_thumbnail_is_just_itself(self, env, tmp_path):
        assert self._file(tmp_path, 'plain.png', 40).filesize() == 40

    def test_a_path_that_is_not_on_disk_counts_as_nothing(self, env):
        """`delete_from_disk` leaves the File row, so a row without its file is normal."""
        row = File(file_path='app/static/media/nothing-here.png',
                   thumbnail_path='app/static/media/nothing-here_thumb.png',
                   source_url='https://test.piefed.local/gone.png')
        db.session.add(row)
        db.session.commit()

        assert row.filesize() == 0

    def test_a_row_with_no_paths_at_all_counts_as_nothing(self, env):
        """A File may name only a remote address."""
        row = File(source_url='https://test.piefed.local/remote-only.png')
        db.session.add(row)
        db.session.commit()

        assert row.filesize() == 0

    def test_a_users_size_is_their_avatar_plus_their_cover(self, env, tmp_path):
        """Each image counts with its thumbnail."""
        avatar = self._file(tmp_path, 'avatar.png', 10, thumbnail_size=1)
        cover = self._file(tmp_path, 'cover.png', 100, thumbnail_size=2)
        user = make_user(env.baseline.instance_local, 'decorated', local=True)
        user.avatar_id = avatar.id
        user.cover_id = cover.id
        db.session.commit()

        assert user.filesize() == 113

    def test_an_account_with_no_images_measures_zero(self, env):
        user = make_user(env.baseline.instance_local, 'plainuser', local=True)
        db.session.commit()

        assert user.filesize() == 0

    def test_an_account_with_only_an_avatar_counts_only_that(self, env, tmp_path):
        avatar = self._file(tmp_path, 'avatar.png', 10)
        user = make_user(env.baseline.instance_local, 'halfdecorated', local=True)
        user.avatar_id = avatar.id
        db.session.commit()

        assert user.filesize() == 10


class TestAUsersFlairInACommunity:

    def test_the_flair_is_scoped_to_the_community(self, env):
        """The same account can have different flair in two communities."""
        first = make_community('flairland')
        second = make_community('otherland')
        user = make_user(env.baseline.instance_local, 'flaired', local=True)
        db.session.commit()
        db.session.add_all([
            UserFlair(user_id=user.id, community_id=first.id, flair='  a regular  '),
            UserFlair(user_id=user.id, community_id=second.id, flair='newcomer'),
        ])
        db.session.commit()

        assert user.community_flair(first.id) == 'a regular'
        assert user.community_flair(second.id) == 'newcomer'

    def test_no_flair_is_an_empty_string(self, env):
        """It is shown beside the username, where None would print as a word."""
        community = make_community('flairland')
        user = make_user(env.baseline.instance_local, 'unflaired', local=True)
        db.session.commit()

        assert user.community_flair(community.id) == ''


class TestWhichInstancesAConversationTouches:
    """Where a private message is delivered: every remote instance with a member in the conversation, once each. Local
    members need no delivery.
    """

    @pytest.fixture
    def seeded(self, env):
        peer = make_instance('dm.example')
        another = make_instance('dm2.example')
        local = make_user(env.baseline.instance_local, 'localtalker', local=True)
        first = make_user(peer, 'peertalker')
        second = make_user(peer, 'peertalker2')
        third = make_user(another, 'othertalker')
        conversation = Conversation(user_id=local.id)
        db.session.add(conversation)
        db.session.commit()
        # conversation_member is an association table with no model, so the rows are inserted through the table
        for user in (local, first, second, third):
            db.session.execute(conversation_member.insert().values(
                conversation_id=conversation.id, user_id=user.id))
        db.session.commit()
        env.conversation = conversation
        env.peer = peer
        env.another = another
        return env

    def test_each_remote_instance_appears_once(self, seeded):
        domains = sorted(instance.domain for instance in seeded.conversation.instances())

        assert domains == ['dm.example', 'dm2.example']

    def test_this_instance_is_never_in_the_list(self, seeded):
        """It would deliver to its own inbox."""
        assert all(instance.id != 1
                   for instance in seeded.conversation.instances())

    def test_a_conversation_with_only_local_members_touches_nothing(self, env):
        local = make_user(env.baseline.instance_local, 'localtalker', local=True)
        other = make_user(env.baseline.instance_local, 'localtalker2', local=True)
        conversation = Conversation(user_id=local.id)
        db.session.add(conversation)
        db.session.commit()
        for user in (local, other):
            db.session.execute(conversation_member.insert().values(
                conversation_id=conversation.id, user_id=user.id))
        db.session.commit()

        assert conversation.instances() == []
