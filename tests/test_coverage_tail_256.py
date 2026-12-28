"""What `refresh_community_profile_task` takes over from the Group document a community's own server sends: settings and
content labels, the description, the images (a changed url deletes a file from this disk) and the moderator list. The
flair and the task's guards are covered in tests/test_ap_refresh_community_profile.py.
"""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from flask import g

from app import db
from app.activitypub.util import refresh_community_profile_task
from app.models import Community, CommunityMember, File, Site, User, utcnow
from tests.factories import make_community, make_user, seed_community_owner

PEER = 'peer.example'


@pytest.fixture
def env(app, db_session):
    g.admin_ids = []
    instance = seed_community_owner(PEER)
    community = make_community('memes', host=PEER)
    community.ap_id = f'memes@{PEER}'  # else is_local() is True, and the task applies only presentation fields
    community.ap_public_url = f'https://{PEER}/c/memes'
    community.ap_followers_url = None
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return SimpleNamespace(app=app, instance=instance, community=community)


def group_document(fields=None):
    document = {
        'type': 'Group',
        'id': f'https://{PEER}/c/memes',
        'preferredUsername': 'memes',
        'name': 'Memes, refreshed',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
    }
    if fields:
        document.update(fields)
    return document


def serve(http_mock, url, document=None, status=200):
    return http_mock.get(url).mock(
        return_value=httpx.Response(status, json=document))


def reread(community_id):
    """Load the community again: the task commits in its own session, so this one still holds the old row."""
    db.session.expire_all()
    return db.session.get(Community, community_id)


def refresh(env, fields):
    """Apply a Group document directly. The task fetches only when it is given no document, so this makes no request."""
    refresh_community_profile_task(env.community.id, group_document(fields))
    return reread(env.community.id)


class TestTheSettingsTheirServerSends:
    """Community settings that a refresh takes from the peer's document."""

    def test_the_post_url_shape_is_taken_from_them(self, env):
        """The URL shape of every post made here afterwards."""
        community = refresh(env, {'postUrlType': 'legacy'})

        assert community.post_url_type == 'legacy'

    def test_a_restricted_community_stops_accepting_local_posts(self, env):
        """The key is `postingRestrictedToMods`, not `restrictedToMods`. It stops local accounts posting in the
        community.
        """
        community = refresh(env, {'postingRestrictedToMods': True})

        assert community.restricted_to_mods is True

    def test_a_peertube_community_is_restricted_whatever_it_says(self, env):
        """A PeerTube channel is a broadcast. The instance's software decides, whatever the document says."""
        env.instance.software = 'peertube'
        db.session.commit()

        community = refresh(env, {'postingRestrictedToMods': False})

        assert community.restricted_to_mods is True

    def test_the_ai_label_is_taken_from_them(self, env):
        """Viewers filter on this label."""
        community = refresh(env, {'genAI': True})

        assert community.ai_generated is True

    @pytest.mark.usefixtures('nsfw_shown')
    @pytest.mark.parametrize('key,column', [('sensitive', 'nsfw'), ('nsfl', 'nsfl')])
    def test_the_content_labels_are_taken_from_them(self, env, key, column):
        community = refresh(env, {key: True})

        assert getattr(community, column) is True

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_absent_sensitive_flag_clears_the_label(self, env):
        """A missing `sensitive` clears `nsfw`, but a missing `nsfl` leaves `nsfl` as it was."""
        env.community.nsfw = True
        env.community.nsfl = True
        db.session.commit()

        community = refresh(env, {})

        assert community.nsfw is False
        assert community.nsfl is True

    def test_the_collection_urls_are_recorded(self, env, http_mock):
        """Recording either url makes the task fetch it: the followers for their count, and the featured collection for
        pinned posts. So both are served here.
        """
        http_mock.get(f'https://{PEER}/c/memes/followers').mock(
            return_value=httpx.Response(200, json={'type': 'OrderedCollection',
                                                   'totalItems': 7}))
        http_mock.get(f'https://{PEER}/c/memes/featured').mock(
            return_value=httpx.Response(200, json={'type': 'OrderedCollection',
                                                   'orderedItems': [], 'totalItems': 0}))

        community = refresh(env, {
            'followers': f'https://{PEER}/c/memes/followers',
            'featured': f'https://{PEER}/c/memes/featured'})

        assert community.ap_followers_url == f'https://{PEER}/c/memes/followers'
        assert community.ap_featured_url == f'https://{PEER}/c/memes/featured'

    def test_a_theme_is_recorded(self, env):
        community = refresh(env, {'theme': 'high_contrast'})

        assert community.theme == 'high_contrast'

    def test_a_document_with_none_of_them_changes_none_of_them(self, env):
        env.community.post_url_type = 'friendly'
        env.community.theme = 'existing'
        db.session.commit()

        community = refresh(env, {})

        assert community.post_url_type == 'friendly'
        assert community.theme == 'existing'
        assert community.restricted_to_mods is not True


class TestTheDescriptionTheirServerSends:
    """Which form of the description a community refresh stores."""

    def test_their_markdown_is_preferred(self, env):
        """Stored as markdown, so a moderator's edit starts from the source."""
        community = refresh(env, {
            'summary': '<p>rendered by them</p>',
            'source': {'content': 'written **by them**', 'mediaType': 'text/markdown'}})

        assert community.description == 'written **by them**'
        assert '<strong>by them</strong>' in community.description_html

    def test_without_a_source_the_text_comes_from_the_html(self, env):
        community = refresh(env, {'summary': '<p>only rendered</p>'})

        assert 'only rendered' in community.description
        assert community.description_html.startswith('<p>')


class TestReplacingACommunitysImages:
    """As for a feed (tests/test_coverage_tail_253.py): a changed url deletes a File from this instance's disk."""

    @pytest.fixture
    def deletions(self, monkeypatch):
        deleted = []
        monkeypatch.setattr(File, 'delete_from_disk',
                            lambda self, *args, **kwargs: deleted.append(self.source_url))
        return deleted

    def _existing(self, env, field, url):
        row = File(source_url=url)
        db.session.add(row)
        db.session.commit()
        setattr(env.community, f'{field}_id', row.id)
        db.session.commit()
        return row

    def test_a_first_icon_is_attached_without_deleting_anything(self, env, deletions):
        community = refresh(env,
                            {'icon': {'type': 'Image', 'url': f'https://{PEER}/i.png'}})

        assert community.icon.source_url == f'https://{PEER}/i.png'
        assert deletions == []

    def test_a_changed_icon_deletes_the_old_file(self, env, deletions):
        self._existing(env, 'icon', f'https://{PEER}/old.png')

        community = refresh(env,
                            {'icon': {'type': 'Image', 'url': f'https://{PEER}/new.png'}})

        assert deletions == [f'https://{PEER}/old.png']
        assert community.icon.source_url == f'https://{PEER}/new.png'

    def test_an_unchanged_icon_is_left_alone(self, env, deletions):
        """Otherwise every refresh would delete and download the icon again."""
        existing = self._existing(env, 'icon', f'https://{PEER}/i.png')

        community = refresh(env,
                            {'icon': {'type': 'Image', 'url': f'https://{PEER}/i.png'}})

        assert deletions == []
        assert community.icon_id == existing.id

    def test_the_banner_is_handled_separately(self, env, deletions):
        """A separate copy of the icon code, so this also checks that the icon is untouched."""
        self._existing(env, 'icon', f'https://{PEER}/i.png')
        self._existing(env, 'image', f'https://{PEER}/old-banner.png')

        community = refresh(env, {
            'icon': {'type': 'Image', 'url': f'https://{PEER}/i.png'},
            'image': {'type': 'Image', 'url': f'https://{PEER}/new-banner.png'}})

        assert deletions == [f'https://{PEER}/old-banner.png']
        assert community.image.source_url == f'https://{PEER}/new-banner.png'
        assert community.icon.source_url == f'https://{PEER}/i.png'


class TestWhoTheirServerSaysModeratesIt:
    """The task applies the community's moderators collection here, so a remote server decides who may delete content in
    a community that local accounts use.
    """

    def _moderators(self, http_mock, urls):
        serve(http_mock, f'https://{PEER}/c/memes/moderators',
              {'type': 'OrderedCollection', 'orderedItems': urls, 'totalItems': len(urls)})

    def _refresh_with_mods(self, env, http_mock, urls, fields=None):
        """Refresh with a document naming the moderators collection, which is the only request the task makes."""
        document = group_document(fields or {})
        document['attributedTo'] = f'https://{PEER}/c/memes/moderators'
        self._moderators(http_mock, urls)
        refresh_community_profile_task(env.community.id, document)
        return reread(env.community.id)

    def test_an_account_named_in_their_collection_becomes_a_moderator(self, env,
                                                                     http_mock):
        moderator = make_user(env.instance, 'their_mod')
        moderator.ap_profile_id = f'https://{PEER}/u/their_mod'
        moderator.ap_public_url = f'https://{PEER}/u/their_mod'
        db.session.commit()

        self._refresh_with_mods(env, http_mock, [moderator.ap_profile_id])

        db.session.expire_all()
        membership = CommunityMember.query.filter_by(
            community_id=env.community.id, user_id=moderator.id).one()
        assert membership.is_moderator is True

    def test_an_existing_member_is_promoted_rather_than_duplicated(self, env, http_mock):
        """The table's primary key is the pair, so a second row would raise in the middle of the refresh."""
        moderator = make_user(env.instance, 'their_mod')
        moderator.ap_profile_id = f'https://{PEER}/u/their_mod'
        moderator.ap_public_url = f'https://{PEER}/u/their_mod'
        db.session.add(CommunityMember(community_id=env.community.id,
                                       user_id=moderator.id, is_moderator=False))
        db.session.commit()

        self._refresh_with_mods(env, http_mock, [moderator.ap_profile_id])

        db.session.expire_all()
        rows = CommunityMember.query.filter_by(community_id=env.community.id,
                                               user_id=moderator.id).all()
        assert len(rows) == 1
        assert rows[0].is_moderator is True

    def test_an_account_no_longer_named_stops_moderating(self, env, http_mock):
        """Otherwise a demoted moderator could keep deleting content. Their membership goes with the role; the one the
        collection still names keeps both.
        """
        former, still = make_user(env.instance, 'former_mod'), make_user(env.instance, 'their_mod')
        for user in (former, still):
            user.ap_profile_id = user.ap_public_url = f'https://{PEER}/u/{user.user_name}'
            db.session.add(CommunityMember(community_id=env.community.id, user_id=user.id, is_moderator=True))
        db.session.commit()

        self._refresh_with_mods(env, http_mock, [still.ap_profile_id])

        db.session.expire_all()
        rows = CommunityMember.query.filter_by(community_id=env.community.id).all()
        assert [(row.user_id, row.is_moderator) for row in rows if row.user_id in (former.id, still.id)] == \
            [(still.id, True)]

    def test_an_entry_given_as_an_object_is_read_by_its_id(self, env, http_mock):
        """Some servers send objects instead of strings."""
        moderator = make_user(env.instance, 'their_mod')
        moderator.ap_profile_id = f'https://{PEER}/u/their_mod'
        moderator.ap_public_url = f'https://{PEER}/u/their_mod'
        db.session.commit()

        self._refresh_with_mods(env, http_mock,
                                [{'id': moderator.ap_profile_id, 'type': 'Person'}])

        db.session.expire_all()
        membership = CommunityMember.query.filter_by(
            community_id=env.community.id, user_id=moderator.id).one()
        assert membership.is_moderator is True
