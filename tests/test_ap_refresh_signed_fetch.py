"""A profile refresh of a peer that serves actors only to a signed fetch, such as Mastodon in authorized-fetch mode.

When the plain fetch is answered 401 the refresh asks again, signed by our instance actor, as the first fetch of an
actor does.
"""
import httpx
import pytest

from app import db
from app.activitypub.util import refresh_community_profile_task, refresh_feed_profile_task, refresh_user_profile_task
from tests.factories import seed_signing_site
from tests.test_ap_refresh_profiles import (_feed_document, _group_document, _person_document, _remote_community,
                                            _remote_feed, _remote_user)


def _answers_signed_only(http_mock, url, document):
    """401 to a fetch without a Signature header, the document to one with it."""
    asked = []

    def answer(request):
        asked.append('Signature' in request.headers)
        if 'Signature' not in request.headers:
            return httpx.Response(401)
        return httpx.Response(200, json=document, headers={'Content-Type': 'application/activity+json'})
    http_mock.get(url).mock(side_effect=answer)
    return asked


def test_a_user_on_a_server_that_requires_signed_fetches_is_refreshed(app, db_session, http_mock):
    seed_signing_site()
    user = _remote_user()
    user.title = 'Before'
    db.session.commit()
    asked = _answers_signed_only(http_mock, user.ap_public_url, _person_document(fields={'name': 'After'}))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.title == 'After'
    assert asked == [False, True]


def test_a_community_on_a_server_that_requires_signed_fetches_is_refreshed(app, db_session, http_mock):
    seed_signing_site()
    community = _remote_community()
    asked = _answers_signed_only(http_mock, community.ap_public_url, _group_document())

    refresh_community_profile_task(community.id, None)

    db.session.refresh(community)
    assert community.title == 'Memes, refreshed'
    assert asked == [False, True]


def test_a_feed_on_a_server_that_requires_signed_fetches_is_refreshed(app, db_session, http_mock):
    seed_signing_site()
    feed = _remote_feed()
    feed.title = 'Before'
    db.session.commit()
    asked = _answers_signed_only(http_mock, feed.ap_public_url, _feed_document())

    refresh_feed_profile_task(feed.id)

    db.session.refresh(feed)
    assert feed.title != 'Before'
    assert asked == [False, True]


@pytest.mark.parametrize('status', [403, 404, 410])
def test_only_a_401_is_asked_again_signed(app, db_session, http_mock, status):
    """Another refusal is the answer: signing would not change a 404, and a 403 refuses us, not an anonymous reader.
    """
    seed_signing_site()
    user = _remote_user()
    user.title = 'Before'
    db.session.commit()
    route = http_mock.get(user.ap_public_url).mock(return_value=httpx.Response(status))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.title == 'Before'
    assert route.call_count == 1


def test_a_401_with_no_key_to_sign_with_leaves_the_profile_as_it_was(app, db_session, http_mock, monkeypatch):
    """The signed retry failing (here: our instance actor has no key) ends the refresh quietly."""
    from app.activitypub import util as ap_util
    from app.federation_urls import MissingInstanceKey

    def no_key(_domain):
        raise MissingInstanceKey('no key')
    monkeypatch.setattr(ap_util, 'instance_actor_signing', no_key)
    user = _remote_user()
    user.title = 'Before'
    db.session.commit()
    route = http_mock.get(user.ap_public_url).mock(return_value=httpx.Response(401))

    refresh_user_profile_task(user.id)

    db.session.refresh(user)
    assert user.title == 'Before'
    assert route.call_count == 1
