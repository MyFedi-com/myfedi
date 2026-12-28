"""The three refresh tasks, for a user, a community and a feed: fetching the actor document, applying it, and reading
the collections it names (moderators, followers, featured, owners, following).

The tasks are called directly. `http_mock` fails a test that leaves a registered route unused, and a collection fetched
without a route. The task swallows an error from the fetch of the actor document, so a test that this fetch did not
happen watches `get_request` instead.

The legacy flair loop is tested in tests/test_ap_refresh_community_profile.py. PEER must not end in `.local`, because
get_request refuses such hosts.
"""

import httpx
import pytest

from app import db
from app.activitypub import util as ap_util
from app.constants import AP_FETCH_ACCEPT
from app.activitypub.util import (refresh_community_profile_task,
                                  refresh_feed_profile_task,
                                  refresh_user_profile_task)
from app.models import (Community, CommunityMember, Feed, FeedItem, FeedMember, Instance,
                        Post, User, utcnow)
from tests.factories import (make_community, make_feed, make_feed_member, make_instance,
                             make_local_feed, make_post, make_user, seed_community_owner,
                             seed_signing_site)

PEER = 'peer.example'


def _remote_user(name='wakko'):
    """A remote user on an online instance, with the urls the task fetches."""
    instance = seed_community_owner(PEER)
    user = make_user(instance, name)
    user.ap_public_url = f'https://{PEER}/u/{name}'
    user.ap_profile_id = f'https://{PEER}/u/{name}'
    db.session.commit()
    return user


def _remote_community(name='memes'):
    """A remote community with nothing to fetch beyond the actor: make_community sets a followers url, which is
    cleared.

    `ap_id` is set because a community without one counts as local, and the task applies only presentation fields to a
    local one.
    """
    seed_community_owner(PEER)
    community = make_community(name, host=PEER)
    community.ap_id = f'{name}@{PEER}'
    community.ap_public_url = f'https://{PEER}/c/{name}'
    community.ap_followers_url = None
    db.session.commit()
    return community


def _remote_feed(name='news'):
    """A remote feed. The task does nothing for a local one, which is what make_local_feed gives."""
    instance = seed_community_owner(PEER)
    feed = make_feed(instance, name)
    feed.ap_public_url = f'https://{PEER}/f/{name}'
    feed.ap_followers_url = None
    db.session.commit()
    return feed


def _following_community(name='memes'):
    """A community that the feed task's following loop finds without a fetch, by its `ap_profile_id`.

    `ap_fetched_at` is set because finding an actor that was never fetched, or not for a day, schedules a refresh of
    it, which is an outbound request. Call this after `_remote_feed()`, which creates the instance and owner that
    make_community needs.
    """
    community = make_community(name, host=PEER)
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return community


def _person_document(name='wakko', fields=None):
    """The peer's Person document, with only the keys the refresh needs; `fields` adds others."""
    document = {
        'type': 'Person',
        'id': f'https://{PEER}/u/{name}',
        'preferredUsername': name,
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
    }
    if fields:
        document.update(fields)
    return document


def _group_document(name='memes', fields=None):
    """The peer's Group document; `fields` adds keys or replaces them."""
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


def _feed_document(name='news', fields=None):
    """The peer's Feed document; `fields` adds keys or replaces them."""
    document = {
        'type': 'Feed',
        'id': f'https://{PEER}/f/{name}',
        'preferredUsername': name,
        'name': 'News, refreshed',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
    }
    if fields:
        document.update(fields)
    return document


def _serve(http_mock, url, document=None, status=200, text=None):
    """Register one route and return it. `text` serves a raw body in place of JSON."""
    if text is not None:
        return http_mock.get(url).mock(
            return_value=httpx.Response(status, text=text))
    return http_mock.get(url).mock(
        return_value=httpx.Response(status, json=document))


def test_refreshing_a_user_applies_the_peers_document(app, db_session, http_mock):
    """The user name starts out different, because the factory's own name already equals the document's."""
    user = _remote_user()
    user.user_name = 'stale'
    db.session.commit()
    _serve(http_mock, user.ap_public_url,
           _person_document(fields={'name': 'Wakko Warner'}))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.user_name == 'wakko'
    assert user.title == 'Wakko Warner'


def test_refreshing_an_unknown_user_id_does_nothing(app, db_session, monkeypatch):
    """The fetch is spied on, because the task swallows most fetch errors: a blocked request would look the same as
    none.
    """
    _remote_user()
    calls = []

    def _spy(*a, **kw):
        calls.append(a)
        return httpx.Response(200, json=_person_document())

    monkeypatch.setattr(ap_util, 'get_request', _spy)

    refresh_user_profile_task(999999)

    assert calls == []


def test_refreshing_a_user_with_no_instance_does_nothing(app, db_session, monkeypatch):
    """`instance_id` is nullable. The fetch is spied on for the reason given in the test above."""
    user = _remote_user()
    user.instance_id = None
    db.session.commit()
    calls = []

    def _spy(*a, **kw):
        calls.append(a)
        return httpx.Response(200, json=_person_document())

    monkeypatch.setattr(ap_util, 'get_request', _spy)

    refresh_user_profile_task(user.id)

    assert calls == []


def test_refreshing_a_user_on_a_dormant_instance_does_nothing(app, db_session, monkeypatch):
    """The spy answers with a usable document, so a task that did fetch would run to its end and fail on `calls`."""
    user = _remote_user()
    user.instance.dormant = True
    db.session.commit()
    calls = []

    def _spy(*a, **kw):
        calls.append(a)
        return httpx.Response(200, json=_person_document())

    monkeypatch.setattr(ap_util, 'get_request', _spy)

    refresh_user_profile_task(user.id)

    assert calls == []


def test_a_failed_fetch_is_not_retried(app, db_session, http_mock, no_real_sleeping):
    """The two calls are get_request's own attempts. The task adds no retry of its own."""
    user = _remote_user()
    user.title = 'Before'
    db.session.commit()
    route = http_mock.get(user.ap_public_url).mock(side_effect=httpx.ConnectError('boom'))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert route.call_count == 2
    assert user.title == 'Before'


def test_a_malformed_actor_document_counts_an_instance_failure(
        app, db_session, http_mock):
    """The count starts at 5, so an increment cannot be confused with an assignment."""
    user = _remote_user()
    user.instance.failures = 5
    db.session.commit()
    _serve(http_mock, user.ap_public_url, text='<html>not json</html>')

    refresh_user_profile_task(user.id)

    db.session.refresh(user.instance)
    assert user.instance.failures == 6
    assert user.title is None


def test_a_non_200_actor_response_applies_nothing(app, db_session, http_mock):
    """The 404 carries a document that would change both fields if it were applied."""
    user = _remote_user()
    user.title = 'Before'
    user.user_name = 'before'
    db.session.commit()
    _serve(http_mock, user.ap_public_url,
           _person_document(fields={'name': 'After'}), status=404)

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.title == 'Before'
    assert user.user_name == 'before'


def test_a_changed_indexable_flag_rewrites_the_users_posts(app, db_session, http_mock):
    """The post is what shows the UPDATE ran: `user.indexable` is assigned whether or not it does."""
    user = _remote_user()
    user.indexable = False
    db.session.commit()
    community = make_community('memes', host=PEER)
    db.session.commit()
    post = make_post(community, user, f'https://{PEER}/p/indexed')
    post.indexable = False
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document())

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    db.session.refresh(post)
    assert post.indexable is True
    assert user.indexable is True


def test_a_wordpress_style_ap_id_is_rewritten(app, db_session, http_mock):
    """WordPress actors arrive with a leading '@'."""
    user = _remote_user()
    user.ap_id = f'@wakko@{PEER}'
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document())

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert not user.ap_id.startswith('@')
    assert user.ap_id == f'wakko@{PEER}'


def test_optional_profile_fields_are_applied_when_present(app, db_session, http_mock):
    user = _remote_user()
    _serve(http_mock, user.ap_public_url, _person_document(fields={
        'name': 'Wakko Warner',
        'summary': '<p>Faboo</p>',
    }))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.title == 'Wakko Warner'
    assert 'Faboo' in user.about_html


def test_an_absent_summary_clears_the_users_about_html(app, db_session, http_mock):
    """The bio starts out set, so a reset can be told from no change."""
    user = _remote_user()
    user.about_html = '<p>Existing bio</p>'
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document())

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.about_html == ''


def test_a_markdown_source_is_preferred_over_summary_html(app, db_session, http_mock):
    """The two texts differ, so the test shows which one was used."""
    user = _remote_user()
    _serve(http_mock, user.ap_public_url, _person_document(fields={
        'summary': '<p>Rendered bio</p>',
        'source': {'mediaType': 'text/markdown', 'content': 'Markdown bio'},
    }))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.about == 'Markdown bio'
    assert 'Markdown bio' in user.about_html
    assert 'Rendered bio' not in user.about_html


def test_an_absent_markdown_source_derives_about_from_the_rendered_html(app, db_session, http_mock):
    """The plain text starts out stale, so the derivation can be told from no change."""
    user = _remote_user()
    user.about = 'stale plaintext'
    user.about_html = '<p>stale html</p>'
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document(fields={
        'summary': '<p>Faboo bio</p>',
    }))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.about == 'Faboo bio'


def test_attachment_property_values_become_extra_fields(app, db_session, http_mock):
    user = _remote_user()
    _serve(http_mock, user.ap_public_url, _person_document(fields={
        'attachment': [
            {'type': 'PropertyValue', 'name': 'Pronouns', 'value': 'they/them'},
            {'type': 'PropertyValue', 'name': 'Website', 'value': 'https://example.com'},
        ],
    }))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    fields = {f.label: f.text for f in user.extra_fields.all()}
    assert fields == {'Pronouns': 'they/them', 'Website': 'https://example.com'}


def test_a_service_actor_type_marks_the_user_as_a_bot(app, db_session, http_mock):
    user = _remote_user()
    user.bot = False
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document(fields={'type': 'Service'}))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.bot is True


def test_a_non_service_actor_type_leaves_the_user_not_a_bot(app, db_session, http_mock):
    """The flag starts out True, so the test does not rest on the column's default."""
    user = _remote_user()
    user.bot = True
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document())

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.bot is False


def test_an_absent_accept_private_messages_falls_back_to_all_instances(app, db_session, http_mock):
    """3 is 'All instances'. The column starts out as 1, so a reset can be told from no change."""
    user = _remote_user()
    user.accept_private_messages = 1
    db.session.commit()
    _serve(http_mock, user.ap_public_url, _person_document())

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.accept_private_messages == 3


def test_an_icon_sets_the_users_avatar(app, db_session, http_mock):
    user = _remote_user()
    assert user.avatar_id is None
    _serve(http_mock, user.ap_public_url, _person_document(fields={
        'icon': {'type': 'Image', 'url': f'https://{PEER}/avatar.png'},
    }))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.avatar_id is not None
    assert user.avatar.source_url == f'https://{PEER}/avatar.png'


def test_an_image_sets_the_users_cover(app, db_session, http_mock):
    user = _remote_user()
    assert user.cover_id is None
    _serve(http_mock, user.ap_public_url, _person_document(fields={
        'image': {'type': 'Image', 'url': f'https://{PEER}/cover.png'},
    }))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.cover_id is not None
    assert user.cover.source_url == f'https://{PEER}/cover.png'


def test_refreshing_a_community_applies_a_fetched_document(app, db_session, http_mock):
    community = _remote_community()
    _serve(http_mock, community.ap_public_url, _group_document())

    refresh_community_profile_task(community.id, None)

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'


def test_refreshing_a_community_applies_a_supplied_document(app, db_session, http_mock):
    """No route is registered, so a fetch would fail the test."""
    community = _remote_community()

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'


def test_refreshing_a_user_applies_a_supplied_document(app, db_session, http_mock):
    """A caller that already holds the document does not pay for a second fetch, which may return a different one. No
    route is registered.
    """
    user = _remote_user()

    refresh_user_profile_task(user.id, _person_document(fields={'name': 'Supplied'}))

    db.session.refresh(user)
    assert user.title == 'Supplied'


def test_refreshing_a_feed_applies_a_supplied_document(app, db_session, http_mock):
    """As for a user: no route is registered."""
    feed = _remote_feed()

    refresh_feed_profile_task(feed.id, _feed_document())

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'


def test_a_community_with_no_instance_is_skipped(app, db_session, http_mock):
    """`instance_id` is nullable. The document would replace the title if the task ran."""
    community = _remote_community()
    community.instance_id = None
    community.title = 'Before'
    db.session.commit()

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(community)
    assert community.title == 'Before'


def test_a_malformed_community_document_counts_an_instance_failure(
        app, db_session, http_mock):
    """The peer chooses the body. The count starts at 5, so an increment cannot be confused with an assignment."""
    community = _remote_community()
    community.instance.failures = 5
    community.title = 'Before'
    db.session.commit()
    _serve(http_mock, community.ap_public_url, text='<html>not json</html>')

    refresh_community_profile_task(community.id, None)

    db.session.refresh(community)
    db.session.refresh(community.instance)
    assert community.instance.failures == 6
    assert community.title == 'Before'


def test_the_moderators_url_is_taken_from_attributed_to(app, db_session, http_mock):
    """A string `attributedTo` is the spelling Lemmy and Mbin use. The moderator is already stored and freshly
    fetched, so finding them makes no request.
    """
    community = _remote_community()
    mod = make_user(community.instance, 'fauxmod')
    mod.ap_fetched_at = utcnow()
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url,
           {'type': 'OrderedCollection', 'orderedItems': [mod.ap_profile_id]})

    refresh_community_profile_task(
        community.id, _group_document(fields={'attributedTo': mods_url}))

    membership = db.session.query(CommunityMember).filter_by(
        community_id=community.id, user_id=mod.id).first()
    assert membership is not None
    assert membership.is_moderator is True


def test_a_malformed_moderator_entry_is_skipped(app, db_session, http_mock):
    """The bad entries come first and the moderator is already stored, so both loops must pass over them: the one that
    adds moderators and the one that removes those no longer listed.
    """
    community = _remote_community()
    mod = make_user(community.instance, 'fauxmod')
    mod.ap_fetched_at = utcnow()
    db.session.add(CommunityMember(community_id=community.id, user_id=mod.id, is_moderator=True))
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'type': 'OrderedCollection',
                                 'orderedItems': [{'type': 'Person'}, 42, mod.ap_profile_id]})

    refresh_community_profile_task(
        community.id, _group_document(fields={'attributedTo': mods_url}))

    db.session.refresh(community)
    membership = db.session.query(CommunityMember).filter_by(
        community_id=community.id, user_id=mod.id).one()
    assert membership.is_moderator is True
    assert community.title == 'Memes, refreshed'


def test_a_typeless_moderators_document_is_skipped(app, db_session, http_mock):
    """The list is usable and only `type` is missing, so the type check is what stops it. The title shows that only
    the collection was skipped.
    """
    community = _remote_community()
    mod = make_user(community.instance, 'fauxmod')
    mod.ap_fetched_at = utcnow()
    community.title = 'Before'
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'orderedItems': [mod.ap_profile_id]})

    refresh_community_profile_task(
        community.id, _group_document(fields={'attributedTo': mods_url}))

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'
    assert db.session.query(CommunityMember).filter_by(
        community_id=community.id).count() == 0


def test_the_moderators_url_falls_back_to_the_kbin_spelling(app, db_session, http_mock):
    community = _remote_community()
    mod = make_user(community.instance, 'otherfauxmod')
    mod.ap_fetched_at = utcnow()
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url,
           {'type': 'OrderedCollection', 'orderedItems': [mod.ap_profile_id]})

    refresh_community_profile_task(
        community.id, _group_document(fields={'moderators': mods_url}))

    membership = db.session.query(CommunityMember).filter_by(
        community_id=community.id, user_id=mod.id).first()
    assert membership is not None
    assert membership.is_moderator is True


def test_a_moderators_object_is_read_by_its_id(app, db_session, http_mock):
    """An embedded collection object stands for its `id` (ActivityStreams 2.0 Core §4.1)."""
    community = _remote_community()
    mod = make_user(community.instance, 'objmod')
    mod.ap_fetched_at = utcnow()
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': [mod.ap_profile_id]})

    refresh_community_profile_task(community.id, _group_document(
        fields={'moderators': {'type': 'OrderedCollection', 'id': mods_url}}))

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'
    assert community.ap_moderators_url == mods_url
    membership = db.session.query(CommunityMember).filter_by(community_id=community.id, user_id=mod.id).first()
    assert membership is not None and membership.is_moderator is True


def test_a_moderators_object_with_no_id_is_not_stored_as_the_moderators_url(app, db_session, http_mock):
    community = _remote_community()

    refresh_community_profile_task(community.id, _group_document(fields={'moderators': {'type': 'OrderedCollection'}}))

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'
    assert community.ap_moderators_url is None


def test_the_sensitive_flag_sets_nsfw(app, db_session, http_mock):
    """An absent key resets the flag."""
    community = _remote_community()
    community.nsfw = True
    db.session.commit()

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(community)
    assert community.nsfw is False


def test_a_sensitive_document_sets_nsfw(app, db_session, http_mock):
    community = _remote_community()
    community.nsfw = False
    db.session.commit()

    refresh_community_profile_task(
        community.id, _group_document(fields={'sensitive': True}))

    db.session.refresh(community)
    assert community.nsfw is True


def test_a_followers_url_is_fetched_and_counted(app, db_session, http_mock):
    """The count is `total_subscriptions_count`, local and remote together; `subscriptions_count` is not touched."""
    community = _remote_community()
    followers_url = f'https://{PEER}/c/memes/followers'
    community.ap_followers_url = followers_url
    db.session.commit()
    _serve(http_mock, followers_url,
           {'type': 'Collection', 'totalItems': 42})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(community)
    assert community.total_subscriptions_count == 42


def test_a_typeless_followers_document_is_skipped(app, db_session, http_mock):
    """The document has a usable `totalItems` and only `type` is missing, so the type check is what stops it. The
    title shows that only the collection was skipped.
    """
    community = _remote_community()
    followers_url = f'https://{PEER}/c/memes/followers'
    community.ap_followers_url = followers_url
    community.total_subscriptions_count = 7
    community.title = 'Before'
    db.session.commit()
    _serve(http_mock, followers_url, {'totalItems': 42})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'
    assert community.total_subscriptions_count == 7


def test_no_followers_url_means_no_followers_fetch(app, db_session, http_mock):
    """No route is registered, so a fetch would fail the test."""
    community = _remote_community()
    community.total_subscriptions_count = 7
    db.session.commit()

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(community)
    assert community.total_subscriptions_count == 7


def test_a_featured_url_is_fetched_and_restickied(app, db_session, http_mock):
    """The collection replaces the stickies: one it does not name is cleared, one it names is set, and an entry for a
    post this instance does not have is passed over.
    """
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    stale_sticky = make_post(community, poster, f'https://{PEER}/p/stale')
    stale_sticky.sticky = True
    newly_featured = make_post(community, poster, f'https://{PEER}/p/new')
    newly_featured.sticky = False
    db.session.commit()
    _serve(http_mock, featured_url, {
        'type': 'OrderedCollection',
        'orderedItems': [
            {'id': newly_featured.ap_id},
            {'id': f'https://{PEER}/p/unknown'},
        ],
    })

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(stale_sticky)
    db.session.refresh(newly_featured)
    assert stale_sticky.sticky is False
    assert newly_featured.sticky is True


def test_a_featured_collection_cannot_pin_another_communitys_post(app, db_session, http_mock):
    """An id is looked up among all stored posts, so without a community check a peer could pin a post in another
    community here, a local one included.
    """
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    elsewhere = make_post(make_community('ourown'), poster, 'https://test.piefed.local/post/8')
    own = make_post(community, poster, f'https://{PEER}/p/new')
    db.session.commit()
    _serve(http_mock, featured_url, {'type': 'OrderedCollection',
                                     'orderedItems': [{'id': elsewhere.ap_id}, {'id': own.ap_id}]})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(elsewhere)
    db.session.refresh(own)
    assert elsewhere.sticky is False
    assert own.sticky is True


def test_a_malformed_featured_item_is_skipped_and_the_rest_restickied(
        app, db_session, http_mock):
    """Every sticky is cleared before the entries are walked, so an exception on a bad one would leave the community
    with none.
    """
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    featured = make_post(community, poster, f'https://{PEER}/p/new')
    featured.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url, {
        'type': 'OrderedCollection',
        'orderedItems': [{'type': 'Page'}, f'https://{PEER}/p/bare', {'id': 42},
                         {'id': featured.ap_id}],
    })

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(featured)
    assert featured.sticky is True


def test_no_featured_url_means_no_featured_fetch(app, db_session, http_mock):
    """No route is registered, so a fetch would fail the test."""
    community = _remote_community()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    post = make_post(community, poster, f'https://{PEER}/p/stale')
    post.sticky = True
    db.session.commit()

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(post)
    assert post.sticky is True


def test_a_non_200_featured_response_does_nothing(app, db_session, http_mock):
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    post = make_post(community, poster, f'https://{PEER}/p/stale')
    post.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url,
           {'type': 'OrderedCollection', 'orderedItems': []}, status=500)

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(post)
    assert post.sticky is True


def test_a_null_featured_document_does_nothing(app, db_session, http_mock):
    """A JSON `null` decodes to None, which has no keys to look for."""
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    post = make_post(community, poster, f'https://{PEER}/p/stale')
    post.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url, text='null')

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(post)
    assert post.sticky is True


def test_a_typeless_featured_document_does_nothing(app, db_session, http_mock):
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    post = make_post(community, poster, f'https://{PEER}/p/stale')
    post.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url, {'orderedItems': []})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(post)
    assert post.sticky is True


def test_a_wrong_typed_featured_document_does_nothing(app, db_session, http_mock):
    """The list is empty, so reading this document would clear the sticky post."""
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    post = make_post(community, poster, f'https://{PEER}/p/stale')
    post.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url,
           {'type': 'Collection', 'orderedItems': []})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(post)
    assert post.sticky is True


def test_an_itemless_featured_document_does_nothing(app, db_session, http_mock):
    """Without the list there is nothing to restore the sticky posts from after clearing them."""
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    post = make_post(community, poster, f'https://{PEER}/p/stale')
    post.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url, {'type': 'OrderedCollection'})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(post)
    assert post.sticky is True


def test_refreshing_a_feed_applies_the_peers_document(app, db_session, http_mock):
    """The peer sent a `following` url. The collection is empty, to keep that loop out of this test."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': []})

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'


def test_a_feed_moderators_object_is_read_by_its_id(app, db_session, http_mock):
    """As for a community: the embedded object stands for its `id`."""
    feed = _remote_feed()
    mods_url = f'https://{PEER}/f/news/moderators'
    _serve(http_mock, feed.ap_public_url, _feed_document(
        fields={'moderators': {'type': 'OrderedCollection', 'id': mods_url}}))
    _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': []})

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert feed.ap_moderators_url == mods_url


def test_a_feed_moderators_object_with_no_id_is_not_stored_as_the_moderators_url(app, db_session, http_mock):
    feed = _remote_feed()
    _serve(http_mock, feed.ap_public_url, _feed_document(fields={'moderators': {'type': 'OrderedCollection'}}))

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert feed.ap_moderators_url is None


def test_refreshing_a_local_feed_does_nothing(
        app, db_session, no_real_sleeping, monkeypatch):
    """The fetch is spied on because get_request refuses a `.local` host with an error the task swallows, so a blocked
    request would show nothing. The spy answers with a usable document, which would also change the columns below.
    """
    seed_community_owner(PEER)
    feed = make_local_feed('localnews')
    feed.title = 'Before'
    db.session.commit()
    calls = []

    def _spy(*a, **kw):
        calls.append(a)
        return httpx.Response(200, json=_feed_document())

    monkeypatch.setattr(ap_util, 'get_request', _spy)

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert calls == []
    assert feed.title == 'Before'
    assert feed.public_key is None
    assert feed.ap_fetched_at is None


def test_a_feed_with_no_instance_is_skipped(app, db_session, http_mock):
    """`instance_id` is nullable. No route is registered either, so a fetch would fail the test."""
    feed = _remote_feed()
    feed.instance_id = None
    feed.title = 'Before'
    db.session.commit()

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'Before'


def test_a_malformed_feed_document_counts_an_instance_failure(
        app, db_session, http_mock):
    """The count starts at 5, so an increment cannot be confused with an assignment."""
    feed = _remote_feed()
    feed.instance.failures = 5
    feed.title = 'Before'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, text='<html>not json</html>')

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    db.session.refresh(feed.instance)
    assert feed.instance.failures == 6
    assert feed.title == 'Before'


def test_a_feed_with_no_following_url_is_skipped(app, db_session, http_mock):
    """A peer need not send `following`. Only that fetch is skipped: the document itself must still be applied."""
    feed = _remote_feed()
    feed.ap_following_url = None
    feed.title = 'Before'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert feed.public_key == '-----BEGIN PUBLIC KEY-----refreshed'


def test_a_non_200_following_response_creates_no_feed_items(app, db_session, http_mock):
    """The 502 carries a usable collection, so only the status check can stop it. The title shows that only the
    collection was skipped.
    """
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    feed.title = 'Before'
    db.session.commit()
    community = _following_community()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url,
           {'type': 'Collection', 'items': [community.ap_profile_id]}, status=502)

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert db.session.query(FeedItem).filter_by(feed_id=feed.id).count() == 0


def test_a_malformed_following_collection_creates_no_feed_items(
        app, db_session, http_mock):
    """`failures` is not raised here, unlike for a malformed actor document: the same instance has just served a good
    one, so it is not failing.
    """
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    feed.title = 'Before'
    feed.instance.failures = 5
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, text='<html>not json</html>')

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    db.session.refresh(feed.instance)
    assert feed.title == 'News, refreshed'
    assert db.session.query(FeedItem).filter_by(feed_id=feed.id).count() == 0
    assert feed.instance.failures == 5


def test_a_feed_owners_url_is_fetched_and_recorded(app, db_session, http_mock):
    """The owner is already stored and freshly fetched, so finding them makes no request."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    owner = make_user(feed.instance, 'fauxowner')
    owner.ap_fetched_at = utcnow()
    db.session.commit()
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url,
           _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url,
           {'type': 'OrderedCollection', 'orderedItems': [owner.ap_profile_id]})
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': []})

    refresh_feed_profile_task(feed.id)

    membership = db.session.query(FeedMember).filter_by(
        feed_id=feed.id, user_id=owner.id).first()
    assert membership is not None
    assert membership.is_owner is True


def test_a_malformed_feed_owner_entry_is_skipped(app, db_session, http_mock):
    """As for a community's moderators: neither the loop that adds owners nor the one that removes them may stop at a
    bad entry.
    """
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    owner = make_user(feed.instance, 'fauxowner')
    owner.ap_fetched_at = utcnow()
    db.session.commit()
    db.session.add(FeedMember(feed_id=feed.id, user_id=owner.id, is_owner=True))
    db.session.commit()
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url,
           _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url,
           {'type': 'OrderedCollection', 'orderedItems': [{'type': 'Person'}, 42, owner.ap_profile_id]})
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': []})

    refresh_feed_profile_task(feed.id)

    membership = db.session.query(FeedMember).filter_by(
        feed_id=feed.id, user_id=owner.id).one()
    assert membership.is_owner is True
    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'


def test_a_typeless_owners_document_is_skipped(app, db_session, http_mock):
    """The list is usable and only `type` is missing, so the type check is what stops it."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    feed.title = 'Before'
    db.session.commit()
    owner = make_user(feed.instance, 'fauxowner')
    owner.ap_fetched_at = utcnow()
    db.session.commit()
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url,
           _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url, {'orderedItems': [owner.ap_profile_id]})
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': []})

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert db.session.query(FeedMember).filter_by(feed_id=feed.id).count() == 0


def test_no_feed_owners_url_means_no_owners_fetch(app, db_session, http_mock):
    """No route is registered for the owners, so a fetch would fail the test."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    filler = make_user(feed.instance, 'fillerowner')
    db.session.commit()
    existing_membership = make_feed_member(filler, feed, is_owner=True)
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': []})

    refresh_feed_profile_task(feed.id)

    db.session.refresh(existing_membership)
    assert existing_membership.is_owner is True
    assert db.session.query(FeedMember).filter_by(feed_id=feed.id).count() == 1


def test_object_shaped_owners_entries_are_unwrapped_before_comparison(
        app, db_session, http_mock):
    """Two loops read the entries: one adds owners, the other removes those no longer listed. Both must accept an
    object. `stale` is not listed, so the test fails if nobody is removed as well as if everybody is.
    """
    feed = _remote_feed()
    owner = make_user(feed.instance, 'fauxowner')
    owner.ap_fetched_at = utcnow()
    stale = make_user(feed.instance, 'staleowner')
    db.session.commit()
    make_feed_member(stale, feed, is_owner=True)
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url,
           _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url,
           {'type': 'OrderedCollection',
            'orderedItems': [{'type': 'Person', 'id': owner.ap_profile_id}]})

    refresh_feed_profile_task(feed.id)

    kept = db.session.query(FeedMember).filter_by(
        feed_id=feed.id, user_id=owner.id).one()
    assert kept.is_owner is True
    assert db.session.query(FeedMember).filter_by(
        feed_id=feed.id, user_id=stale.id).count() == 0


def test_a_failed_community_fetch_is_not_retried(
        app, db_session, http_mock, no_real_sleeping):
    """The two calls are get_request's own attempts. The task adds no retry of its own."""
    community = _remote_community()
    community.title = 'Before'
    db.session.commit()
    route = http_mock.get(community.ap_public_url).mock(side_effect=httpx.ConnectError('boom'))

    refresh_community_profile_task(community.id, None)

    db.session.refresh(community)
    assert route.call_count == 2  # get_request's own two attempts
    assert community.title == 'Before'


def test_a_failed_feed_fetch_is_not_retried(
        app, db_session, http_mock, no_real_sleeping):
    feed = _remote_feed()
    feed.title = 'Before'
    db.session.commit()
    route = http_mock.get(feed.ap_public_url).mock(side_effect=httpx.ConnectError('boom'))

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert route.call_count == 2  # get_request's own two attempts
    assert feed.title == 'Before'


def test_a_user_fetch_failing_outside_httpx_falls_back_to_a_signed_get(
        app, db_session, http_mock, no_real_sleeping, monkeypatch):
    """A peer that requires signed fetches can still be refreshed. An httpx error is different: it ends the refresh.
    """
    site = seed_signing_site()
    user = _remote_user()
    calls = []

    def exploding_get_request(uri, params=None, headers=None):
        raise RuntimeError('not an httpx error')

    def fake_signed_get(uri, private_key, key_id, **kwargs):
        calls.append((uri, private_key))
        return httpx.Response(200, json=_person_document(fields={'name': 'Signed'}))

    monkeypatch.setattr(ap_util, 'get_request', exploding_get_request)
    monkeypatch.setattr(ap_util, 'signed_get_request', fake_signed_get)

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert calls and calls[0][0] == user.ap_public_url
    assert calls[0][1] == site.private_key
    assert user.title == 'Signed'


def test_a_worker_shutdown_during_a_user_fetch_propagates(
        app, db_session, http_mock, monkeypatch):
    """A bare `except:` around the fetch would swallow the SystemExit of a worker being stopped."""
    seed_signing_site()
    user = _remote_user()
    calls = []

    def stopping_get_request(uri, params=None, headers=None, **kwargs):
        raise SystemExit(1)

    def fake_signed_get(uri, private_key, key_id, **kwargs):
        calls.append(uri)
        return httpx.Response(200, json=_person_document())

    monkeypatch.setattr(ap_util, 'get_request', stopping_get_request)
    monkeypatch.setattr(ap_util, 'signed_get_request', fake_signed_get)

    with pytest.raises(SystemExit):
        refresh_user_profile_task(user.id)

    assert calls == []


def test_a_community_fetch_failing_outside_httpx_falls_back_to_a_signed_get(
        app, db_session, http_mock, monkeypatch):
    """As for a user."""
    site = seed_signing_site()
    community = _remote_community()
    calls = []

    def exploding_get_request(uri, params=None, headers=None):
        raise RuntimeError('not an httpx error')

    def fake_signed_get(uri, private_key, key_id, **kwargs):
        calls.append((uri, private_key))
        return httpx.Response(200, json=_group_document())

    monkeypatch.setattr(ap_util, 'get_request', exploding_get_request)
    monkeypatch.setattr(ap_util, 'signed_get_request', fake_signed_get)

    refresh_community_profile_task(community.id, None)

    db.session.refresh(community)
    assert calls == [(community.ap_public_url, site.private_key)]
    assert community.title == 'Memes, refreshed'


def test_a_feed_fetch_failing_outside_httpx_falls_back_to_a_signed_get(
        app, db_session, http_mock, monkeypatch):
    """As for a user."""
    site = seed_signing_site()
    feed = _remote_feed()
    calls = []

    def exploding_get_request(uri, params=None, headers=None):
        raise RuntimeError('not an httpx error')

    def fake_signed_get(uri, private_key, key_id, **kwargs):
        calls.append((uri, private_key))
        return httpx.Response(200, json=_feed_document())

    monkeypatch.setattr(ap_util, 'get_request', exploding_get_request)
    monkeypatch.setattr(ap_util, 'signed_get_request', fake_signed_get)

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert calls == [(feed.ap_public_url, site.private_key)]
    assert feed.title == 'News, refreshed'


def _fail_midway(*args, **kwargs):
    """Stands in for public_key_pem, which the tasks call while applying a document."""
    raise RuntimeError('midway')


def test_a_community_refresh_failing_midway_propagates(
        app, db_session, http_mock, monkeypatch):
    """A failure outside the fetch is not swallowed, and leaves nothing half applied."""
    community = _remote_community()
    community.title = 'Before'
    db.session.commit()
    _serve(http_mock, community.ap_public_url, _group_document())
    monkeypatch.setattr(ap_util, 'public_key_pem', _fail_midway)

    with pytest.raises(RuntimeError, match='midway'):
        refresh_community_profile_task(community.id, None)

    db.session.refresh(community)
    assert community.title == 'Before'


def test_a_feed_refresh_failing_midway_propagates(
        app, db_session, http_mock, monkeypatch):
    feed = _remote_feed()
    feed.title = 'Before'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    monkeypatch.setattr(ap_util, 'public_key_pem', _fail_midway)

    with pytest.raises(RuntimeError, match='midway'):
        refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'Before'


def test_a_following_collection_entry_becomes_a_feed_item(app, db_session, http_mock):
    """`.one()` also checks that one entry makes one row."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    community = _following_community()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url,
           {'type': 'Collection', 'items': [community.ap_profile_id]})

    refresh_feed_profile_task(feed.id)

    feed_item = db.session.query(FeedItem).one()
    assert feed_item.feed_id == feed.id
    assert feed_item.community_id == community.id


def test_a_second_refresh_adds_no_second_feed_item(app, db_session, http_mock):
    """Nor does a community the collection lists twice."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    community = _following_community()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url,
           {'type': 'Collection', 'items': [community.ap_profile_id, community.ap_profile_id]})

    refresh_feed_profile_task(feed.id)
    refresh_feed_profile_task(feed.id)

    assert db.session.query(FeedItem).filter_by(feed_id=feed.id, community_id=community.id).count() == 1


def test_a_following_entry_that_resolves_to_nothing_is_skipped(app, db_session, http_mock):
    """The bad entry comes first, so the test also shows that the loop goes on after it. It is the ActivityStreams
    Public URI because find_actor_or_create refuses that without a fetch; an unknown community's url would be fetched.
    """
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    community = _following_community()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url,
           {'type': 'Collection', 'items': ['https://www.w3.org/ns/activitystreams#Public',
                      community.ap_profile_id]})

    refresh_feed_profile_task(feed.id)

    assert db.session.query(FeedItem).count() == 1
    assert db.session.query(FeedItem).one().community_id == community.id


def test_a_following_collection_with_no_items_key_is_skipped(app, db_session, http_mock):
    """An empty collection is often published without `items`, and a paged one has `first` in its place."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    feed.title = 'Before'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url,
           {'type': 'Collection', 'totalItems': 0})

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert feed.public_key == '-----BEGIN PUBLIC KEY-----refreshed'
    assert db.session.query(FeedItem).count() == 0


def test_a_typeless_following_collection_is_skipped(app, db_session, http_mock):
    """The list is usable and only `type` is missing, so the type check is what stops it."""
    feed = _remote_feed()
    community = _following_community()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, {'items': [community.ap_profile_id]})

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert db.session.query(FeedItem).count() == 0


def test_a_null_following_collection_is_skipped(app, db_session, http_mock):
    """A JSON `null` decodes to None. Only the collection is skipped, not the refresh."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    feed.title = 'Before'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, text='null')

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title == 'News, refreshed'
    assert feed.public_key == '-----BEGIN PUBLIC KEY-----refreshed'
    assert db.session.query(FeedItem).count() == 0


def test_the_following_collection_fetch_asks_for_ap_fetch_accept(app, db_session, http_mock):
    """Without the header httpx sends `Accept: */*`, and a peer may answer with HTML. That would leave the feed's
    communities unsynced without an error, so the recorded request is checked, not only the outcome.
    """
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    community = _following_community()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    following_route = _serve(http_mock, feed.ap_following_url,
                             {'type': 'Collection', 'items': [community.ap_profile_id]})

    refresh_feed_profile_task(feed.id)

    assert following_route.call_count == 1
    sent = following_route.calls.last.request
    assert sent.headers['accept'] == AP_FETCH_ACCEPT
    assert db.session.query(FeedItem).one().community_id == community.id


def _spy_on_actor_lookups(monkeypatch):
    """Record each collection entry the loops look up, with `create_if_not_found` and `retry`. Nothing is resolved, so
    no fetch or row follows.
    """
    calls = []

    def spy(actor, create_if_not_found=True, **kwargs):
        calls.append((actor, create_if_not_found, kwargs.get('retry')))
        return None

    monkeypatch.setattr(ap_util, 'find_actor_or_create', spy)
    return calls


def test_moderators_on_another_host_are_looked_up_but_not_created(app, db_session, http_mock, monkeypatch):
    """Otherwise a peer's collection could choose how many actors, on which hosts, this instance fetches. An unseen
    actor is created only on the community's own host.
    """
    community = _remote_community()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': [
        f'https://{PEER}/u/samehost', 'https://elsewhere.example/u/otherhost']})
    calls = _spy_on_actor_lookups(monkeypatch)

    refresh_community_profile_task(
        community.id, _group_document(fields={'attributedTo': mods_url}))

    assert calls == [(f'https://{PEER}/u/samehost', True, True),
                     ('https://elsewhere.example/u/otherhost', False, True)]


def test_feed_owners_on_another_host_are_looked_up_but_not_created(app, db_session, http_mock, monkeypatch):
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url,
           _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url, {'type': 'OrderedCollection', 'orderedItems': [
        f'https://{PEER}/u/samehost', 'https://elsewhere.example/u/otherhost']})
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': []})
    calls = _spy_on_actor_lookups(monkeypatch)

    refresh_feed_profile_task(feed.id)

    assert calls == [(f'https://{PEER}/u/samehost', True, True),
                     ('https://elsewhere.example/u/otherhost', False, True)]


def test_followed_communities_on_another_host_are_looked_up_but_not_created(
        app, db_session, http_mock, monkeypatch):
    """A feed gains a community on another host only once this instance already knows that community."""
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': [
        f'https://{PEER}/c/samehost', 'https://elsewhere.example/c/otherhost']})
    calls = _spy_on_actor_lookups(monkeypatch)

    refresh_feed_profile_task(feed.id)

    assert calls == [(f'https://{PEER}/c/samehost', True, True),
                     ('https://elsewhere.example/c/otherhost', False, True)]


# A collection whose list is a string would be read one character at a time. Any value that is not a list skips the
# whole collection, which leaves the existing moderators, owners and stickies alone.

def _spy_on_find_actor_or_create(monkeypatch):
    """Record the entries looked up, resolving nothing."""
    seen = []
    monkeypatch.setattr(ap_util, 'find_actor_or_create', lambda actor, *a, **kw: seen.append(actor))
    return seen


def test_a_string_moderators_collection_is_skipped(app, db_session, http_mock, monkeypatch, no_real_sleeping):
    """No character of the string matches the existing moderator, so the removal loop would remove them."""
    community = _remote_community()
    mod = make_user(community.instance, 'fauxmod')
    db.session.add(CommunityMember(user_id=mod.id, community_id=community.id, is_moderator=True))
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': mod.ap_profile_id})
    seen = _spy_on_find_actor_or_create(monkeypatch)

    refresh_community_profile_task(community.id, _group_document(fields={'attributedTo': mods_url}))

    assert seen == []
    assert db.session.query(CommunityMember).filter_by(
        community_id=community.id, user_id=mod.id, is_moderator=True).count() == 1


def test_a_string_featured_collection_is_skipped(app, db_session, http_mock):
    """Every sticky is cleared before the entries are walked."""
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    sticky = make_post(community, poster, f'https://{PEER}/p/sticky')
    sticky.sticky = True
    db.session.commit()
    _serve(http_mock, featured_url, {'type': 'OrderedCollection', 'orderedItems': sticky.ap_id})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(sticky)
    assert sticky.sticky is True


def test_a_string_owners_collection_is_skipped(app, db_session, http_mock, monkeypatch, no_real_sleeping):
    feed = _remote_feed()
    owner = make_user(feed.instance, 'fauxowner')
    db.session.commit()
    make_feed_member(owner, feed, is_owner=True)
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url, _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url, {'type': 'OrderedCollection', 'orderedItems': owner.ap_profile_id})
    seen = _spy_on_find_actor_or_create(monkeypatch)

    refresh_feed_profile_task(feed.id)

    assert seen == []
    assert db.session.query(FeedMember).filter_by(feed_id=feed.id, user_id=owner.id, is_owner=True).count() == 1


def test_a_string_following_collection_is_skipped(app, db_session, http_mock, monkeypatch):
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    _serve(http_mock, feed.ap_public_url, _feed_document())
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': f'https://{PEER}/c/memes'})
    seen = _spy_on_find_actor_or_create(monkeypatch)

    refresh_feed_profile_task(feed.id)

    assert seen == []
    assert db.session.query(FeedItem).count() == 0


# The peer chooses how many entries a collection has, so each loop acts on at most 50 and never sleeps between them.

def _sixty(path):
    return [f'https://{PEER}/{path}/{n}' for n in range(60)]


def _record_sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(ap_util.time, 'sleep', lambda seconds: slept.append(seconds))
    return slept


def test_the_moderators_loop_acts_on_fifty_entries_without_sleeping(app, db_session, http_mock, monkeypatch):
    community = _remote_community()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': _sixty('u')})
    calls = _spy_on_actor_lookups(monkeypatch)
    slept = _record_sleeps(monkeypatch)

    refresh_community_profile_task(
        community.id, _group_document(fields={'attributedTo': mods_url}))

    assert [actor for actor, _, _ in calls] == _sixty('u')[:50]
    assert slept == []


def test_the_featured_loop_acts_on_fifty_entries(app, db_session, http_mock):
    community = _remote_community()
    featured_url = f'https://{PEER}/c/memes/featured'
    community.ap_featured_url = featured_url
    db.session.commit()
    poster = make_user(community.instance, 'poster')
    db.session.commit()
    fiftieth = make_post(community, poster, _sixty('p')[49])
    fifty_first = make_post(community, poster, _sixty('p')[50])
    db.session.commit()
    _serve(http_mock, featured_url, {'type': 'OrderedCollection',
                                     'orderedItems': [{'id': url} for url in _sixty('p')]})

    refresh_community_profile_task(community.id, _group_document())

    db.session.refresh(fiftieth)
    db.session.refresh(fifty_first)
    assert fiftieth.sticky is True
    assert fifty_first.sticky is False


def test_the_feed_owners_and_following_loops_act_on_fifty_entries_without_sleeping(
        app, db_session, http_mock, monkeypatch):
    feed = _remote_feed()
    feed.ap_following_url = f'https://{PEER}/f/news/following'
    db.session.commit()
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url, _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url, {'type': 'OrderedCollection', 'orderedItems': _sixty('u')})
    _serve(http_mock, feed.ap_following_url, {'type': 'Collection', 'items': _sixty('c')})
    calls = _spy_on_actor_lookups(monkeypatch)
    slept = _record_sleeps(monkeypatch)

    refresh_feed_profile_task(feed.id)

    assert [actor for actor, _, _ in calls] == _sixty('u')[:50] + _sixty('c')[:50]
    assert slept == []


# The limit is only on adding. The removal loop compares against the peer's whole list, so somebody listed after the
# fiftieth entry keeps the role.

def test_a_moderator_listed_after_the_fiftieth_entry_is_not_removed(app, db_session, http_mock, monkeypatch):
    community = _remote_community()
    mod = make_user(community.instance, 'latemod')
    mod.ap_profile_id = _sixty('u')[55]
    db.session.add(CommunityMember(user_id=mod.id, community_id=community.id, is_moderator=True))
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': _sixty('u')})
    _spy_on_actor_lookups(monkeypatch)

    refresh_community_profile_task(community.id, _group_document(fields={'attributedTo': mods_url}))

    assert db.session.query(CommunityMember).filter_by(
        community_id=community.id, user_id=mod.id, is_moderator=True).count() == 1


def test_a_feed_owner_listed_after_the_fiftieth_entry_is_not_removed(app, db_session, http_mock, monkeypatch):
    feed = _remote_feed()
    owner = make_user(feed.instance, 'lateowner')
    owner.ap_profile_id = _sixty('u')[55]
    db.session.add(FeedMember(user_id=owner.id, feed_id=feed.id, is_owner=True))
    db.session.commit()
    owners_url = f'https://{PEER}/f/news/owners'
    _serve(http_mock, feed.ap_public_url, _feed_document(fields={'attributedTo': owners_url}))
    _serve(http_mock, owners_url, {'type': 'OrderedCollection', 'orderedItems': _sixty('u')})
    _spy_on_actor_lookups(monkeypatch)

    refresh_feed_profile_task(feed.id)

    assert db.session.query(FeedMember).filter_by(feed_id=feed.id, user_id=owner.id, is_owner=True).count() == 1


def test_an_account_here_made_or_dropped_as_a_moderator_is_counted(app, db_session, http_mock):
    """The peer's list can name an account of ours, whose membership this makes and, once it is off the list, drops."""
    community = _remote_community()
    ours = make_user(None, 'ourmod', local=True)
    ours.ap_profile_id = ours.ap_public_url = 'https://test.piefed.local/u/ourmod'
    db.session.commit()
    mods_url = f'https://{PEER}/c/memes/moderators'
    for listed, expected in (([ours.ap_profile_id], 1), ([], 0)):
        http_mock.clear()
        _serve(http_mock, mods_url, {'type': 'OrderedCollection', 'orderedItems': listed})
        refresh_community_profile_task(community.id, _group_document(fields={'attributedTo': mods_url}))
        db.session.expire_all()
        assert CommunityMember.query.filter_by(community_id=community.id).count() == expected
        assert community.subscriptions_count == expected
