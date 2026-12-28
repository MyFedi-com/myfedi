"""What `refresh_feed_profile_task` does with a remote feed's document: the description, and the icon and cover, where a
changed url in the peer's document deletes the old file from this disk. Its guards are covered in
tests/test_ap_refresh_profiles.py.
"""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from flask import g

from app import db
from app.activitypub.util import refresh_feed_profile_task
from app.models import Feed, File, Site, utcnow
from tests.factories import make_feed, seed_community_owner

PEER = 'peer.example'


@pytest.fixture
def env(app, db_session):
    g.admin_ids = []
    instance = seed_community_owner(PEER)
    feed = make_feed(instance, 'news')
    feed.ap_public_url = f'https://{PEER}/f/news'
    feed.ap_followers_url = None
    db.session.commit()
    return SimpleNamespace(app=app, instance=instance, feed=feed)


def feed_document(fields=None):
    """The peer's Feed document, with only the fields the task always reads. `fields` adds to it."""
    document = {
        'type': 'Feed',
        'id': f'https://{PEER}/f/news',
        'preferredUsername': 'news',
        'name': 'News, refreshed',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
    }
    if fields:
        document.update(fields)
    return document


def serve(http_mock, url, document=None, status=200):
    return http_mock.get(url).mock(
        return_value=httpx.Response(status, json=document))


def reread(feed_id):
    """Load the feed again: the task commits in its own session, so this one still holds the old row."""
    db.session.expire_all()
    return db.session.get(Feed, feed_id)


class TestWhenThePeerDoesNotAnswerTheFirstTime:
    """`refresh_feed_profile_task` when the fetch fails."""

    def test_a_failed_fetch_is_not_retried(self, env, http_mock, no_real_sleeping):
        """The task returns quietly without fetching again. The two calls are `get_request`'s own attempts."""
        route = http_mock.get(env.feed.ap_public_url).mock(
            side_effect=httpx.ConnectError('refused'))
        before = env.feed.title

        refresh_feed_profile_task(env.feed.id)

        assert route.call_count == 2
        assert reread(env.feed.id).title == before


class TestTheDescriptionAFeedPublishes:
    """How `refresh_feed_profile_task` stores the description in a feed's document."""

    def _refresh(self, env, http_mock, fields):
        serve(http_mock, env.feed.ap_public_url, feed_document(fields))
        refresh_feed_profile_task(env.feed.id)
        return reread(env.feed.id)

    def test_a_summary_that_is_not_html_is_wrapped_in_a_paragraph(self, env, http_mock):
        """PeerTube sends plain text, and the value is rendered as HTML."""
        feed = self._refresh(env, http_mock, {'summary': 'a plain sentence'})

        assert feed.description_html == '<p>a plain sentence</p>'

    def test_html_is_left_as_html_and_sanitised(self, env, http_mock):
        """The value comes from a peer and is rendered here."""
        feed = self._refresh(env, http_mock,
                             {'summary': '<p>hello <script>alert(1)</script></p>'})

        assert '<script>' not in feed.description_html
        assert 'hello' in feed.description_html

    def test_html_is_not_wrapped_a_second_time(self, env, http_mock):
        """Compares the whole value: the sanitiser tidies a double wrap, so looking for the text alone would pass."""
        feed = self._refresh(env, http_mock, {'summary': '<p>already markup</p>'})

        assert feed.description_html == '<p>already markup</p>'

    def test_the_peers_own_markdown_is_preferred(self, env, http_mock):
        """Stored as markdown, so an edit here starts from the peer's own source."""
        feed = self._refresh(env, http_mock, {
            'summary': '<p>rendered by them</p>',
            'source': {'content': 'written **by them**', 'mediaType': 'text/markdown'}})

        assert feed.description == 'written **by them**'
        assert '<strong>by them</strong>' in feed.description_html

    def test_without_a_source_the_text_is_derived_from_the_html(self, env, http_mock):
        """The description fills an edit box, so the tags go and the words stay."""
        feed = self._refresh(env, http_mock, {'summary': '<p>rendered <strong>only</strong></p>'})

        assert feed.description == 'rendered only'
        assert feed.description_html == '<p>rendered <strong>only</strong></p>'

    def test_the_words_inside_a_tag_the_sanitiser_refuses_are_lost(self, env, http_mock):
        """The present behaviour, and a fault: allowlist_html drops a tag it does not know with what is in it, and `b`
        is one of those, so a peer's bold words go missing.
        """
        feed = self._refresh(env, http_mock, {'summary': '<p>rendered <b>only</b></p>'})

        assert feed.description == 'rendered '

    def test_a_feed_with_no_summary_keeps_an_empty_description(self, env, http_mock):
        feed = self._refresh(env, http_mock, {})

        assert not feed.description_html


class TestReplacingAFeedsImages:
    """`delete_from_disk` is replaced with a recorder: these tests are about which File is deleted and when."""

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
        setattr(env.feed, f'{field}_id', row.id)
        db.session.commit()
        return row

    def _refresh(self, env, http_mock, fields):
        serve(http_mock, env.feed.ap_public_url, feed_document(fields))
        refresh_feed_profile_task(env.feed.id)
        return reread(env.feed.id)

    def test_a_first_icon_is_attached_without_deleting_anything(self, env, http_mock,
                                                               deletions):
        feed = self._refresh(env, http_mock,
                             {'icon': {'type': 'Image',
                                       'url': f'https://{PEER}/icon.png'}})

        assert feed.icon.source_url == f'https://{PEER}/icon.png'
        assert deletions == []

    def test_a_changed_icon_replaces_the_old_one_and_deletes_it(self, env, http_mock,
                                                               deletions):
        """The old file is only our copy of the peer's old image."""
        self._existing(env, 'icon', f'https://{PEER}/old-icon.png')

        feed = self._refresh(env, http_mock,
                             {'icon': {'type': 'Image',
                                       'url': f'https://{PEER}/new-icon.png'}})

        assert deletions == [f'https://{PEER}/old-icon.png']
        assert feed.icon.source_url == f'https://{PEER}/new-icon.png'

    def test_an_unchanged_icon_is_left_completely_alone(self, env, http_mock, deletions):
        """The refresh repeats, and must not delete and download the same icon every time."""
        existing = self._existing(env, 'icon', f'https://{PEER}/icon.png')

        feed = self._refresh(env, http_mock,
                             {'icon': {'type': 'Image',
                                       'url': f'https://{PEER}/icon.png'}})

        assert deletions == []
        assert feed.icon_id == existing.id

    def test_the_cover_is_handled_the_same_way(self, env, http_mock, deletions):
        """A separate copy of the icon code, so this also checks that the icon is untouched."""
        self._existing(env, 'icon', f'https://{PEER}/icon.png')
        self._existing(env, 'image', f'https://{PEER}/old-cover.png')

        feed = self._refresh(env, http_mock, {
            'icon': {'type': 'Image', 'url': f'https://{PEER}/icon.png'},
            'image': {'type': 'Image', 'url': f'https://{PEER}/new-cover.png'}})

        assert deletions == [f'https://{PEER}/old-cover.png']
        assert feed.image.source_url == f'https://{PEER}/new-cover.png'
        assert feed.icon.source_url == f'https://{PEER}/icon.png'

    def test_a_document_with_no_images_changes_neither(self, env, http_mock, deletions):
        """Both keys are optional, and leaving one out does not clear what is already here."""
        existing = self._existing(env, 'icon', f'https://{PEER}/icon.png')

        feed = self._refresh(env, http_mock, {})

        assert deletions == []
        assert feed.icon_id == existing.id

    def test_an_unreadable_image_entry_is_ignored(self, env, http_mock, deletions):
        """Otherwise the feed would get a File row pointing at nothing."""
        existing = self._existing(env, 'icon', f'https://{PEER}/icon.png')

        feed = self._refresh(env, http_mock, {'icon': {'type': 'Image'}})

        assert deletions == []
        assert feed.icon_id == existing.id
