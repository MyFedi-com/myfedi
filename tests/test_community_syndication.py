"""A community's syndication: RSS out, iCal out, and the RSS feeds it imports from.

The import routes are served under /community/community/<id>/feed/<id>, doubled because the blueprint's prefix is
/community. Their `feed_id` and `community_id` both come from the URL, so they must check that the feed belongs to the
community.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest

from app import db
from app.constants import POST_STATUS_REVIEWING, POST_TYPE_EVENT
from app.models import (Community, CommunityFlair, Event, Instance, Language,
                        Post, RssFeed, Site)
from app.utils import utcnow
from tests.factories import (make_community, make_community_member,
                             make_instance, make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid CSRF token for a form post, with its raw value put in the client's session."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


@pytest.fixture
def env(app, db_session, monkeypatch):
    """Two communities on a public instance. The client is logged in as a moderator of the first who has no standing in
    the second.
    """
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # user 1 passes every permission check
    mod = make_user(local, 'mod', local=True)
    mod.verified = True
    mod.private_key = 'a private key'
    mine = make_community('mine')
    theirs = make_community('theirs')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    membership = make_community_member(mod, mine)
    membership.is_moderator = True
    db.session.commit()
    monkeypatch.setitem(app.config, 'RSS_FEEDS', True)
    client = app.test_client()
    login(client, mod)
    return client, mine, theirs, mod


def a_feed(community, title='a feed', url='https://example.com/feed.xml'):
    feed = RssFeed(title=title, url=url, community_id=community.id,
                   check_frequency=60)
    db.session.add(feed)
    db.session.commit()
    return feed


def a_post(community, author, number=1, **columns):
    post = make_post(community, author,
                     f'https://test.piefed.local/p/{number}',
                     title=f'post {number}')
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def feed_payload(token, **overrides):
    data = {'name': 'A feed', 'url': 'https://example.com/feed.xml',
            'flair': '-1', 'check_frequency': '60', 'submit': 'Save',
            'csrf_token': token}
    data.update(overrides)
    return data


def test_the_rss_feed_lists_the_communitys_posts(app, env):
    client, mine, theirs, mod = env
    a_post(mine, mod, 1)

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert response.status_code == 200
    assert response.headers['Content-Type'] == 'application/rss+xml'
    assert b'post 1' in response.data


def test_a_remote_communitys_page_links_to_a_feed_that_resolves(app, env):
    """The page's link must use the `name@host` handle, which is what the feed route takes."""
    client, mine, theirs, mod = env
    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()
    a_post(remote, mod, 5)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get('/c/remote@other.example')
    link = render.call_args.kwargs['rss_feed']
    assert link.endswith('/community/remote@other.example/feed'), link

    assert app.test_client().get(link.removeprefix(app.config['SERVER_URL'])).status_code == 200


def test_a_remote_community_is_found_by_its_handle(app, env):
    client, mine, theirs, mod = env
    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()
    a_post(remote, mod, 5)

    response = app.test_client().get('/community/remote@other.example/feed')

    assert response.status_code == 200


def test_an_unknown_community_has_no_feed(app, env):
    response = app.test_client().get('/community/nonexistent/feed')

    assert response.status_code == 404


def test_a_banned_communitys_feed_is_not_served(app, env):
    """404 and not 403: a banned community is not found at all."""
    client, mine, theirs, mod = env
    mine.banned = True
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert response.status_code == 404


def test_a_private_communitys_feed_is_refused(app, env):
    client, mine, theirs, mod = env
    mine.private = True
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert response.status_code == 403


def test_a_private_community_is_refused_even_with_a_matching_etag(app, env):
    """The access check must come before the 304. A client holding an ETag from before the community was made private
    must be refused, and a guessed ETag must not confirm the community's `last_active`.
    """
    client, mine, theirs, mod = env
    a_post(mine, mod, 1)
    anonymous = app.test_client()
    first = anonymous.get(f'/community/{mine.name}/feed')
    etag = first.headers['ETag']

    mine.private = True
    db.session.commit()

    response = anonymous.get(f'/community/{mine.name}/feed',
                             headers={'If-None-Match': etag})

    assert response.status_code == 403


def test_an_unchanged_feed_is_a_304(app, env):
    client, mine, theirs, mod = env
    a_post(mine, mod, 1)
    anonymous = app.test_client()
    first = anonymous.get(f'/community/{mine.name}/feed')

    response = anonymous.get(f'/community/{mine.name}/feed',
                             headers={'If-None-Match': first.headers['ETag']})

    assert response.status_code == 304


@pytest.mark.parametrize('columns', [
    {'deleted': True},
    {'status': POST_STATUS_REVIEWING},
    {'from_bot': True},
])
def test_the_feed_omits_what_the_page_omits(app, env, columns):
    client, mine, theirs, mod = env
    a_post(mine, mod, 1)
    a_post(mine, mod, 2, **columns)

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert b'post 1' in response.data
    assert b'post 2' not in response.data


def test_a_score_filter_narrows_the_feed(app, env):
    """The response is cached by query string, so the filter must come from the query."""
    client, mine, theirs, mod = env
    a_post(mine, mod, 1, score=10)
    a_post(mine, mod, 2, score=1)

    response = app.test_client().get(f'/community/{mine.name}/feed?score=5')

    assert b'post 1' in response.data
    assert b'post 2' not in response.data


def test_the_feed_carries_the_communitys_icon_and_description(app, env):
    from app.models import File

    client, mine, theirs, mod = env
    a_post(mine, mod, 1)
    icon = File(source_url='https://test.piefed.local/icon.png')
    db.session.add(icon)
    db.session.commit()
    mine.image_id = icon.id
    mine.description = 'What this community is for'
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert b'https://test.piefed.local/icon.png' in response.data
    assert b'What this community is for' in response.data


def test_a_community_without_an_icon_or_description_still_has_a_feed(app, env):
    """feedgen refuses an empty subtitle, so the fallback is a space."""
    client, mine, theirs, mod = env
    a_post(mine, mod, 1)
    mine.description = None
    mine.image_id = None
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert response.status_code == 200
    assert b'apple-touch-icon.png' in response.data


def test_a_post_with_a_media_url_carries_media_content(app, env):
    client, mine, theirs, mod = env
    a_post(mine, mod, 1, url='https://example.com/audio.mp3')

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert b'audio.mp3' in response.data
    assert b'<media:content' in response.data
    assert b'type="audio/mpeg"' in response.data


def test_a_post_with_a_page_url_is_media_content_typed_as_html(app, env):
    client, mine, theirs, mod = env
    a_post(mine, mod, 1, url='https://example.com/article.html')

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert b'<enclosure' not in response.data
    assert b'type="text/html"' in response.data


def test_a_post_with_a_slug_is_linked_by_it(app, env):
    """The factory leaves `slug` None, so a slug has to be set here."""
    client, mine, theirs, mod = env
    post = a_post(mine, mod, 1)
    post.slug = '/post/1/a-nice-title'
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert b'/post/1/a-nice-title' in response.data


def test_a_post_without_a_slug_falls_back_to_its_id(app, env):
    client, mine, theirs, mod = env
    post = a_post(mine, mod, 1)
    post.slug = None
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/feed')

    assert f'/post/{post.id}'.encode() in response.data


def an_event(community, author, number, start=None, end=None):
    post = a_post(community, author, number, type=POST_TYPE_EVENT)
    db.session.add(Event(post_id=post.id,
                         start=start or utcnow() + timedelta(days=1),
                         end=end or utcnow() + timedelta(days=2)))
    db.session.commit()
    return post


def test_the_ical_feed_lists_the_communitys_events(app, env):
    client, mine, theirs, mod = env
    an_event(mine, mod, 1)

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert response.status_code == 200
    assert response.mimetype == 'text/calendar'
    assert b'BEGIN:VEVENT' in response.data
    assert b'post 1' in response.data


def test_the_ical_feed_names_the_community(app, env):
    """X-WR-CALNAME is spliced into the serialized calendar by hand, not written by the library."""
    client, mine, theirs, mod = env
    an_event(mine, mod, 1)

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert b'X-WR-CALNAME:mine' in response.data
    assert 'filename="Events in mine.ics"' in response.headers['Content-Disposition']


def test_the_ical_feed_omits_ordinary_posts(app, env):
    client, mine, theirs, mod = env
    a_post(mine, mod, 1)
    an_event(mine, mod, 2)

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert b'post 2' in response.data
    assert b'post 1' not in response.data


@pytest.mark.parametrize('columns', [
    {'deleted': True},
    {'status': POST_STATUS_REVIEWING},
    {'from_bot': True},
])
def test_the_ical_feed_omits_what_the_page_omits(app, env, columns):
    client, mine, theirs, mod = env
    an_event(mine, mod, 1)
    hidden = an_event(mine, mod, 2)
    for column, value in columns.items():
        setattr(hidden, column, value)
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert b'post 1' in response.data
    assert b'post 2' not in response.data


def test_an_event_post_with_no_event_row_is_skipped(app, env):
    """One event post without an Event row must not fail the whole calendar."""
    client, mine, theirs, mod = env
    an_event(mine, mod, 1)
    a_post(mine, mod, 2, type=POST_TYPE_EVENT)

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert response.status_code == 200
    assert b'post 1' in response.data
    assert b'post 2' not in response.data


def test_a_private_communitys_calendar_is_refused(app, env):
    client, mine, theirs, mod = env
    mine.private = True
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert response.status_code == 403


def test_an_unknown_community_has_no_calendar(app, env):
    response = app.test_client().get('/community/nonexistent/ical')

    assert response.status_code == 404


def test_a_remote_communitys_calendar_is_found_by_handle(app, env):
    client, mine, theirs, mod = env
    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()
    an_event(remote, mod, 5)

    response = app.test_client().get('/community/remote@other.example/ical')

    assert response.status_code == 200


def test_a_moderator_sees_the_communitys_feeds(app, env):
    client, mine, theirs, mod = env
    a_feed(mine, title='Mine')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/community/{mine.name}/rss_feeds')

    assert response.status_code == 200
    assert [feed.title for feed in render.call_args.kwargs['rss_feeds']] == ['Mine']


def test_only_this_communitys_feeds_are_listed(app, env):
    client, mine, theirs, mod = env
    a_feed(mine, title='Mine')
    a_feed(theirs, title='Theirs')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{mine.name}/rss_feeds')

    assert [feed.title for feed in render.call_args.kwargs['rss_feeds']] == ['Mine']


def test_a_non_moderator_is_refused_the_feed_list(app, env):
    """A refusal must be a 403: a view that returns nothing is a 500."""
    client, mine, theirs, mod = env
    stranger = make_user(instance(), 'stranger', local=True)
    db.session.commit()
    other = app.test_client()
    login(other, stranger)

    response = other.get(f'/community/{mine.name}/rss_feeds')

    assert response.status_code == 403


def test_an_unknown_community_has_no_feed_list(app, env):
    client, mine, theirs, mod = env

    response = client.get('/community/nonexistent/rss_feeds')

    assert response.status_code == 404


def test_an_admin_sees_any_communitys_feeds(app, env):
    """An admin moderates nothing here and still reaches the page."""
    client, mine, theirs, mod = env
    a_feed(theirs, title='Theirs')
    admin = app.test_client()
    login(admin, db.session.get(type(mod), 1))

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = admin.get(f'/community/{theirs.name}/rss_feeds')

    assert response.status_code == 200
    assert [feed.title for feed in render.call_args.kwargs['rss_feeds']] == ['Theirs']


def test_a_banned_user_cannot_reach_the_feed_list(app, env):
    client, mine, theirs, mod = env
    mod.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{mine.name}/rss_feeds')

    assert render.call_args is None


def test_a_moderator_can_edit_their_own_communitys_feed(app, env):
    client, mine, theirs, mod = env
    feed = a_feed(mine, title='Before')
    token = csrf(app, client)

    response = client.post(f'/community/community/{mine.id}/feed/{feed.id}',
                           data=feed_payload(token, name='After',
                                             url='https://example.com/new.xml'))

    assert response.status_code == 302
    db.session.refresh(feed)
    assert feed.title == 'After'
    assert feed.url == 'https://example.com/new.xml'


def test_a_moderator_cannot_edit_another_communitys_feed(app, env):
    """The feed's URL is what the background fetcher polls to create posts in the other community, so rewriting it
    would be a cross-community takeover.
    """
    client, mine, theirs, mod = env
    feed = a_feed(theirs, title='Theirs')
    token = csrf(app, client)

    response = client.post(f'/community/community/{mine.id}/feed/{feed.id}',
                           data=feed_payload(token, name='Taken over',
                                             url='https://attacker.example/feed.xml'))

    assert response.status_code == 404
    db.session.refresh(feed)
    assert feed.title == 'Theirs'
    assert feed.url == 'https://example.com/feed.xml'


def test_a_moderator_cannot_delete_another_communitys_feed(app, env):
    """Deleting a feed also deletes every post it created."""
    client, mine, theirs, mod = env
    feed = a_feed(theirs, title='Theirs')
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{mine.id}/feed/{feed.id}/delete',
        data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 404
    assert db.session.get(RssFeed, feed.id) is not None


def test_a_caller_who_moderates_nothing_there_is_refused_with_a_403(app, env):
    """A refusal must be a 403: a view that returns nothing is a 500."""
    client, mine, theirs, mod = env
    feed = a_feed(theirs, title='Theirs')
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{theirs.id}/feed/{feed.id}/delete',
        data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 403
    assert db.session.get(RssFeed, feed.id) is not None


def test_a_moderator_can_delete_their_own_communitys_feed(app, env):
    client, mine, theirs, mod = env
    feed = a_feed(mine, title='Mine')
    token = csrf(app, client)

    response = client.post(
        f'/community/community/{mine.id}/feed/{feed.id}/delete',
        data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 302
    assert db.session.get(RssFeed, feed.id) is None


def test_the_delete_form_asks_first(app, env):
    """A GET renders the confirmation and deletes nothing."""
    client, mine, theirs, mod = env
    feed = a_feed(mine, title='Mine')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(
            f'/community/community/{mine.id}/feed/{feed.id}/delete')

    assert response.status_code == 200
    assert render.call_args.kwargs['title'] == 'Are you sure?'
    assert db.session.get(RssFeed, feed.id) is not None


def test_an_unknown_feed_id_is_a_404(app, env):
    client, mine, theirs, mod = env
    token = csrf(app, client)

    response = client.post(f'/community/community/{mine.id}/feed/9999',
                           data=feed_payload(token))

    assert response.status_code == 404


def test_an_unknown_community_id_is_a_404(app, env):
    client, mine, theirs, mod = env

    response = client.get('/community/community/9999/feed/new')

    assert response.status_code == 404


def test_a_new_feed_is_created(app, env):
    client, mine, theirs, mod = env
    token = csrf(app, client)

    response = client.post(f'/community/community/{mine.id}/feed/new',
                           data=feed_payload(token, name='A new feed',
                                             check_frequency='360'))

    assert response.status_code == 302
    created = RssFeed.query.filter_by(community_id=mine.id).one()
    assert created.title == 'A new feed'
    assert created.check_frequency == 360
    assert created.flair_id is None


def test_a_feed_can_carry_flair(app, env):
    """The form sends -1 for no flair and an id otherwise."""
    client, mine, theirs, mod = env
    flair = CommunityFlair(community_id=mine.id, flair='Imported',
                           text_color='#000000', background_color='#ffffff')
    db.session.add(flair)
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{mine.id}/feed/new',
                data=feed_payload(token, flair=str(flair.id)))

    created = RssFeed.query.filter_by(community_id=mine.id).one()
    assert created.flair_id == flair.id


def test_editing_a_feed_resets_its_error_count(app, env):
    """Saving is what revives a feed the fetcher has given up on."""
    client, mine, theirs, mod = env
    feed = a_feed(mine)
    feed.error_count = 12
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{mine.id}/feed/{feed.id}',
                data=feed_payload(token))

    db.session.refresh(feed)
    assert feed.error_count == 0


def test_the_edit_form_opens_on_the_stored_feed(app, env):
    client, mine, theirs, mod = env
    flair = CommunityFlair(community_id=mine.id, flair='Imported',
                           text_color='#000000', background_color='#ffffff')
    db.session.add(flair)
    db.session.commit()
    feed = a_feed(mine, title='Stored', url='https://example.com/stored.xml')
    feed.flair_id = flair.id
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/community/{mine.id}/feed/{feed.id}')

    form = render.call_args.kwargs['form']
    assert form.name.data == 'Stored'
    assert form.url.data == 'https://example.com/stored.xml'
    assert form.check_frequency.data == '60'
    assert form.flair.data == str(flair.id)


def test_the_new_feed_form_opens_empty(app, env):
    client, mine, theirs, mod = env

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/community/{mine.id}/feed/new')

    assert render.call_args.kwargs['form'].name.data is None
    assert render.call_args.kwargs['title'] == 'Add RSS feed'


def test_a_non_moderator_cannot_reach_the_edit_form(app, env):
    client, mine, theirs, mod = env
    stranger = make_user(instance(), 'stranger', local=True)
    db.session.commit()
    other = app.test_client()
    login(other, stranger)

    response = other.get(f'/community/community/{mine.id}/feed/new')

    assert response.status_code == 403


def test_the_feature_can_be_turned_off(app, env, monkeypatch):
    """The setting must refuse the form, not only hide the link to it."""
    client, mine, theirs, mod = env
    monkeypatch.setitem(app.config, 'RSS_FEEDS', False)
    response = client.get(f'/community/community/{mine.id}/feed/new')

    assert response.status_code == 403


def test_a_banned_user_cannot_edit_a_feed(app, env):
    client, mine, theirs, mod = env
    feed = a_feed(mine, title='Before')
    mod.banned = True
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{mine.id}/feed/{feed.id}',
                data=feed_payload(token, name='After'))

    db.session.refresh(feed)
    assert feed.title == 'Before'


def test_a_banned_user_cannot_delete_a_feed(app, env):
    client, mine, theirs, mod = env
    feed = a_feed(mine, title='Mine')
    mod.banned = True
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/community/community/{mine.id}/feed/{feed.id}/delete',
                data={'submit': 'Delete', 'csrf_token': token})

    assert db.session.get(RssFeed, feed.id) is not None


def test_a_non_event_post_that_has_an_event_row_is_still_omitted(app, env):
    """An ordinary post usually has no Event row and would be skipped for that alone, so only a post that has one and
    changed type proves the type filter.
    """
    client, mine, theirs, mod = env
    an_event(mine, mod, 1)
    changed = a_post(mine, mod, 2, type=POST_TYPE_EVENT)
    db.session.add(Event(post_id=changed.id,
                         start=utcnow() + timedelta(days=3),
                         end=utcnow() + timedelta(days=4)))
    db.session.commit()
    changed.type = 1  # POST_TYPE_LINK
    db.session.commit()

    response = app.test_client().get(f'/community/{mine.name}/ical')

    assert b'post 1' in response.data
    assert b'post 2' not in response.data
