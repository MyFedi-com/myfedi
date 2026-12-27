"""What a refresh takes from a peer's document for the display name and for `default_post_type`.

A refresh task that raises leaves the actor stale, its key included, so an unusable value must not stop it. A community
or feed title has no sensible default, so an unusable `name` leaves the one held here. `default_post_type` falls back to
'link', like the other settings a refresh resets when the peer names none.
"""
import pytest

from app import db
from app.activitypub.util import (refresh_community_profile_task,
                                  refresh_feed_profile_task)
from app.models import Community, Feed
from tests.test_ap_refresh_profiles import (PEER, _feed_document, _group_document,
                                            _remote_community, _remote_feed, _serve)

UNUSABLE = [None, 5, [], {}, True, ['Memes'], '', '   ']


def _refresh_community(http_mock, fields=None, omit=()):
    """Refresh a remote community from its usual document, changed by `fields` and without the keys in `omit`."""
    community = _remote_community()
    cid = community.id
    document = _group_document()
    for key in omit:
        document.pop(key, None)
    if fields:
        document.update(fields)
    _serve(http_mock, f'https://{PEER}/c/memes', document)
    refresh_community_profile_task(cid, None)
    db.session.expire_all()
    return db.session.get(Community, cid)


def _refresh_feed(http_mock, fields=None, omit=()):
    """Refresh a remote feed from its usual document, changed by `fields` and without the keys in `omit`."""
    feed = _remote_feed()
    fid = feed.id
    document = _feed_document()
    for key in omit:
        document.pop(key, None)
    if fields:
        document.update(fields)
    _serve(http_mock, f'https://{PEER}/f/news', document)
    refresh_feed_profile_task(fid)
    db.session.expire_all()
    return db.session.get(Feed, fid)


class TestACommunitysTitle:
    """`Community.title`, from the document's `name`."""
    @pytest.mark.parametrize('value', UNUSABLE)
    def test_an_unusable_name_does_not_abort_the_refresh(self, app, db_session,
                                                         http_mock, value):
        assert _refresh_community(http_mock, {'name': value}) is not None

    def test_an_absent_name_does_not_abort_the_refresh(self, app, db_session,
                                                       http_mock):
        assert _refresh_community(http_mock, omit=('name',)) is not None

    @pytest.mark.parametrize('value', UNUSABLE)
    def test_the_title_this_instance_holds_is_kept(self, app, db_session,
                                                   http_mock, value):
        """Not blanked, and not the string 'None' or '5'."""
        assert _refresh_community(http_mock, {'name': value}).title == 'memes'

    def test_a_name_wider_than_the_column_is_cut(self, app, db_session, http_mock):
        """`Community.title` is String(256). A longer value would be a DataError at commit and roll back the whole
        refresh.
        """
        assert _refresh_community(http_mock, {'name': 'M' * 300}).title == 'M' * 256

    def test_a_usable_name_is_applied_and_stripped(self, app, db_session,
                                                   http_mock):
        """The write still happens -- a fix that only ever kept the old title
        would pass every row above."""
        assert _refresh_community(http_mock, {'name': '  Dank Memes  '}).title \
            == 'Dank Memes'

    def test_the_rest_of_the_document_is_still_applied(self, app, db_session,
                                                      http_mock):
        """An unusable name must not keep the key and the other settings from being applied."""
        community = _refresh_community(http_mock, {'name': None,
                                                   'sensitive': True,
                                                   'postingRestrictedToMods': True})

        assert community.nsfw is True
        assert community.restricted_to_mods is True
        assert community.public_key == '-----BEGIN PUBLIC KEY-----refreshed'


class TestAFeedsTitle:
    """`Feed.title`, as for a community."""
    @pytest.mark.parametrize('value', UNUSABLE)
    def test_an_unusable_name_does_not_abort_the_refresh(self, app, db_session,
                                                         http_mock, value):
        assert _refresh_feed(http_mock, {'name': value}) is not None

    def test_an_absent_name_does_not_abort_the_refresh(self, app, db_session,
                                                       http_mock):
        assert _refresh_feed(http_mock, omit=('name',)) is not None

    @pytest.mark.parametrize('value', UNUSABLE)
    def test_the_title_this_instance_holds_is_kept(self, app, db_session,
                                                   http_mock, value):
        assert _refresh_feed(http_mock, {'name': value}).title == 'news'

    def test_a_name_wider_than_the_column_is_cut(self, app, db_session, http_mock):
        assert _refresh_feed(http_mock, {'name': 'N' * 300}).title == 'N' * 256

    def test_a_usable_name_is_applied_and_stripped(self, app, db_session,
                                                   http_mock):
        assert _refresh_feed(http_mock, {'name': '  The News  '}).title == 'The News'


class TestTheDefaultPostTypeAPeerPublishes:
    """The key is `defaultPostType`, the spelling this instance publishes too."""

    def _with_setting(self, http_mock, fields, held='image'):
        """Refresh a remote community whose setting is `held`, from a document with these fields."""
        community = _remote_community()
        community.default_post_type = held
        db.session.commit()
        cid = community.id
        document = _group_document()
        document.update(fields)
        _serve(http_mock, f'https://{PEER}/c/memes', document)
        refresh_community_profile_task(cid, None)
        db.session.expire_all()
        return db.session.get(Community, cid)

    def test_the_key_this_instance_publishes_is_read(self, app, db_session,
                                                     http_mock):
        """A refresh between two instances of this software must not lose the remote community's setting."""
        assert self._with_setting(http_mock,
                                  {'defaultPostType': 'image'}).default_post_type \
            == 'image'

    def test_the_snake_case_spelling_no_longer_aborts_the_refresh(
            self, app, db_session, http_mock):
        """An unrecognised key is ignored."""
        community = self._with_setting(http_mock,
                                       {'default_post_type': 'video'})

        assert community is not None
        assert community.default_post_type == 'link'

    def test_a_document_publishing_neither_takes_the_default(self, app, db_session,
                                                             http_mock):
        """A remote community on software with no such setting has no default post type."""
        assert self._with_setting(http_mock, {}).default_post_type == 'link'

    @pytest.mark.parametrize('value', [None, 5, [], {}, True, ''])
    def test_an_unusable_value_takes_the_default(self, app, db_session, http_mock,
                                                 value):
        assert self._with_setting(
            http_mock, {'defaultPostType': value}).default_post_type == 'link'

    def test_a_value_wider_than_the_column_is_cut(self, app, db_session,
                                                 http_mock):
        """The column is String(15). A longer value would be a DataError."""
        community = self._with_setting(http_mock,
                                      {'defaultPostType': 'i' * 40})

        assert community.default_post_type == 'i' * 15

    @pytest.mark.parametrize('value', ['link', 'image', 'discussion', 'video',
                                       'poll'])
    def test_each_type_the_form_offers_survives_a_refresh(self, app, db_session,
                                                          http_mock, value):
        """The types the community form offers."""
        assert self._with_setting(
            http_mock, {'defaultPostType': value}).default_post_type == value


class TestCreationReadsItTheSameWay:
    """`actor_json_to_model` must read the key as the refresh does. Otherwise a community arrives with one setting and
    gets another on its first refresh.
    """

    @pytest.mark.parametrize('value', [None, 5, [], {}, True, '', 'i' * 40])
    def test_an_unusable_value_does_not_refuse_the_community(self, app, db_session,
                                                             value):
        from app.activitypub.util import actor_json_to_model
        from tests.factories import peer_actor_json, peer_instance

        peer_instance(PEER)
        document = peer_actor_json('Group', name='memes', server=PEER,
                                   fields={'defaultPostType': value})

        community = actor_json_to_model(document, '!memes', PEER)

        assert community is not None
        assert community.default_post_type in ('link', 'i' * 15)

    def test_a_usable_value_is_kept(self, app, db_session):
        from app.activitypub.util import actor_json_to_model
        from tests.factories import peer_actor_json, peer_instance

        peer_instance(PEER)
        document = peer_actor_json('Group', name='memes', server=PEER,
                                   fields={'defaultPostType': 'image'})

        assert actor_json_to_model(document, '!memes',
                                   PEER).default_post_type == 'image'
