"""refresh_community_profile_task's loop over the legacy `lemmy:tagsForPosts` list, which turns it into community
flair, and the commit that precedes it.

The task is called directly with the actor document as `activity_json`, so it fetches nothing. The document and the
community name no moderators, followers or featured collection either; `block_outbound_http` fails any request made.

The task commits the refreshed profile before it reads the tag list, so an exception in the loop would leave the
profile updated and the flair missing. That is why the tests assert the title as well as the flair.
"""

from app import db
from app.activitypub.util import refresh_community_profile_task
from app.models import Community, CommunityFlair
from tests.factories import make_community, make_community_flair, seed_community_owner

PEER = 'peer.example'


def _community_awaiting_refresh(name='memes'):
    """A remote community on an online instance, with no flair and nothing the task would fetch.

    `ap_id` is set because a community without one counts as local, and a local one never reaches the flair loop.
    `ap_followers_url`, which make_community sets, is cleared so that the collection is not fetched.
    """
    seed_community_owner(PEER)
    community = make_community(name, host=PEER)
    community.ap_id = f'{name}@{PEER}'
    community.ap_followers_url = None
    db.session.commit()
    return community


def _actor_document(name='memes', fields=None):
    """The peer's Group document, with only the keys the refresh needs; `fields` adds others.

    It has no `tag`: a document with one takes update_community_flair_from_tags instead of the legacy loop.
    """
    document = {
        'type': 'Group',
        'id': f'https://{PEER}/c/{name}',
        'preferredUsername': name,
        'name': 'Memes, refreshed',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
    }
    if fields:
        document.update(fields)
    return document


class TestLegacyFlairOnRefresh:
    """The loop runs only for a list, only without `tag`, and only when the community has no flair yet. Unlike
    actor_json_to_model's copy of the loop, it does not copy the peer's 'id'.
    """

    def test_a_well_formed_tag_list_becomes_community_flair(self, app, db_session):
        """The baseline: the profile and the flair both land."""
        community = _community_awaiting_refresh()
        document = _actor_document(fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            {'display_name': 'Meta'},
        ]})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'Memes, refreshed'
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

    def test_every_optional_key_is_copied_onto_the_flair(self, app, db_session):
        """The peer's 'id' does not survive: the loop copies four keys and 'id' is not one of them.
        find_flair_or_create therefore inserts a row with no ap_id.
        """
        community = _community_awaiting_refresh()
        document = _actor_document(fields={'lemmy:tagsForPosts': [{
            'display_name': 'Discussion',
            'text_color': '#ffffff',
            'background_color': '#000000',
            'blur_images': True,
            'id': f'https://{PEER}/c/memes/tag/1',
        }]})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        stored = db.session.query(CommunityFlair).one()
        assert stored.flair == 'Discussion'
        assert stored.text_color == '#ffffff'
        assert stored.background_color == '#000000'
        assert stored.blur_images is True
        assert stored.ap_id is None
        assert [f.id for f in community.flair] == [stored.id]

    def test_a_tag_list_is_ignored_when_the_community_already_has_flair(self, app, db_session):
        """`if len(community.flair) == 0`. A community that already has flair
        keeps exactly what it had; the peer's list is not merged in."""
        community = _community_awaiting_refresh()
        make_community_flair(community, name='Existing')
        community.flair.append(db.session.query(CommunityFlair).one())
        db.session.commit()
        document = _actor_document(fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
        ]})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'Memes, refreshed'
        assert [f.flair for f in community.flair] == ['Existing']
        assert db.session.query(CommunityFlair).count() == 1

    def test_a_document_carrying_tag_as_well_never_reaches_the_legacy_loop(self, app, db_session):
        """With both keys present the new-style `tag` is used and the legacy list is not read."""
        community = _community_awaiting_refresh()
        document = _actor_document(fields={
            'lemmy:tagsForPosts': [{'display_name': 'Legacy'}],
            'tag': [{'type': 'CommunityPostTag',
                     'id': f'https://{PEER}/c/memes/tag/1',
                     'preferredUsername': 'NewStyle'}],
        })

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert [f.flair for f in community.flair] == ['NewStyle']
        assert db.session.query(CommunityFlair).count() == 1

    def test_a_tags_for_posts_that_is_not_a_list_is_ignored(self, app, db_session):
        """A mapping is iterable too: the loop would read its keys as entries."""
        community = _community_awaiting_refresh()
        document = _actor_document(fields={
            'lemmy:tagsForPosts': {'display_name': 'Discussion'}})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'Memes, refreshed'
        assert community.flair == []
        assert db.session.query(CommunityFlair).count() == 0

    def test_an_entry_without_a_display_name_is_skipped_and_the_rest_ingest(self, app, db_session, caplog):
        """The bad entry is in the middle of the list, so the test can tell skipping that entry from giving up on the
        list.
        """
        community = _community_awaiting_refresh()
        document = _actor_document(fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            {'text_color': '#ffffff'},
            {'display_name': 'Meta'},
        ]})

        with caplog.at_level('WARNING'):
            refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'Memes, refreshed'
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2
        assert db.session.query(Community).count() == 1

        skips = [r for r in caplog.records
                 if 'refresh_community_profile_task' in r.getMessage()]
        assert len(skips) == 1
        assert skips[0].levelname == 'WARNING'
        assert "lemmy:tagsForPosts" in skips[0].getMessage()
        assert "{'text_color': '#ffffff'}" in skips[0].getMessage()
        assert "display_name" in skips[0].getMessage()

    def test_an_entry_that_is_not_an_object_is_skipped_and_the_rest_ingest(self, app, db_session, caplog):
        """The two bad entries need the type check. The string contains 'display_name', so a substring test would let
        it through, and on an integer the `in` test itself raises. Each is logged by name, so an operator can tell
        which of the peer's entries was lost.
        """
        community = _community_awaiting_refresh()
        document = _actor_document(fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            '{"display_name": "Discussion"}',
            5,
            {'display_name': 'Meta'},
        ]})

        with caplog.at_level('WARNING'):
            refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'Memes, refreshed'
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

        skips = [r.getMessage() for r in caplog.records
                 if 'refresh_community_profile_task' in r.getMessage()]
        assert len(skips) == 2
        assert any('{"display_name": "Discussion"}' in message for message in skips)
        assert any(' 5 ' in message for message in skips)
        assert all("lemmy:tagsForPosts" in message for message in skips)
        assert all('not an object carrying' in message for message in skips)

    def test_a_list_of_only_malformed_entries_leaves_the_profile_refreshed(self, app, db_session):
        community = _community_awaiting_refresh()
        document = _actor_document(fields={'lemmy:tagsForPosts': ['x', {}, None]})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'Memes, refreshed'
        assert community.flair == []
        assert db.session.query(CommunityFlair).count() == 0

    def test_two_entries_sharing_a_display_name_collapse_into_one_flair(self, app, db_session):
        """find_flair_or_create sees the flair the first entry added, though it is not committed yet."""
        community = _community_awaiting_refresh()
        document = _actor_document(fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            {'display_name': 'Discussion'},
            {'display_name': 'Meta'},
        ]})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert db.session.query(CommunityFlair).count() == 2
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']


class TestTheCommitBeforeTheLoop:
    """The profile is committed before the flair loop, so a problem in the loop cannot undo the refresh."""

    def test_the_refreshed_profile_is_committed_before_the_flair_loop_runs(self, app, db_session):
        """A well-formed list: the profile and the flair both land. The tests of malformed entries above show the
        profile landing without them.
        """
        community = _community_awaiting_refresh()
        document = _actor_document(fields={
            'sensitive': True,
            'summary': '<p>refreshed description</p>',
            'lemmy:tagsForPosts': [{'display_name': 'Discussion'}],
        })

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        stored = db.session.query(Community).one()
        assert stored.title == 'Memes, refreshed'
        assert stored.nsfw is True
        assert stored.description_html == '<p>refreshed description</p>'
        assert stored.public_key == '-----BEGIN PUBLIC KEY-----refreshed'
        assert [f.flair for f in stored.flair] == ['Discussion']


class TestTheGatesAboveTheProfileUpdate:
    """The task does nothing for an unknown community or one whose instance is not online."""

    def test_an_unknown_community_id_is_a_no_op(self, app, db_session):
        refresh_community_profile_task(999999, _actor_document())
        assert db.session.query(Community).count() == 0

    def test_a_dormant_instance_is_skipped(self, app, db_session):
        community = _community_awaiting_refresh()
        community.instance.dormant = True
        db.session.commit()
        document = _actor_document(fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'}]})

        refresh_community_profile_task(community.id, document)

        db.session.expire_all()
        assert community.title == 'memes'
        assert db.session.query(CommunityFlair).count() == 0
