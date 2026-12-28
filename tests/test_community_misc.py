"""More of app/community/routes.py: the check for an already posted URL and the page metadata it fetches, the fragments
the post form loads, removing a community's images, a member's own theme setting, the report and comment queues, the mod
log, looking up a remote community, the name search, favourites and notifications, subscribing, and deleting a wiki
page.

`env` gives a client signed in as `mod`. Tests that act as somebody else use `as_user`.
"""
import re
from unittest.mock import patch

import pytest
import respx
from flask import render_template

from app import db
from app.constants import POST_STATUS_REVIEWING
from app.models import (Community, CommunityFlair, CommunityWikiPage, File,
                        Instance, Language, ModLog, Post, PostReply, Report,
                        Site, User)
from app.utils import utcnow
from app.capped_fetch import FETCH_MAX_BYTES, PAGE_MAX_BYTES
from tests.factories import (make_community, make_community_member,
                             make_instance, make_post, make_post_reply,
                             make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made if it is missing."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid token, with its raw half put into the client's session."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def as_user(app, user):
    client = app.test_client()
    login(client, user)
    return client


@pytest.fixture
def env(app, db_session):
    """`mod` moderates `community`, `member` belongs to it, and `outsider` has nothing to do with it."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # user 1 is an admin
    mod = make_user(local, 'mod', local=True)
    member = make_user(local, 'member', local=True)
    outsider = make_user(local, 'outsider', local=True)
    community = make_community('general')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    moderation = make_community_member(mod, community)
    moderation.is_moderator = True
    make_community_member(member, community)
    db.session.commit()
    return as_user(app, mod), community, mod, member, outsider


def an_image(name='icon.png'):
    image = File(source_url=f'https://test.piefed.local/{name}',
                 file_path=f'app/static/media/{name}')
    db.session.add(image)
    db.session.commit()
    return image


def test_the_url_check_needs_a_login(app, env):
    """The server fetches the URL it is given, so an anonymous visitor must not be able to call it."""
    with patch('app.community.routes._capped_get') as fetch:
        response = app.test_client().get(
            '/community/check_url_already_posted?link_url=https://example.com/x')

    assert response.status_code == 302
    assert fetch.call_args is None


def test_a_logged_in_user_can_check_a_url(app, env):
    client, community, mod, member, outsider = env
    posted = make_post(community, mod, 'https://test.piefed.local/p/1',
                       title='already here')
    posted.url = 'https://example.com/x'
    db.session.commit()

    with patch('app.community.routes._capped_get') as fetch:
        fetch.return_value.status_code = 200
        fetch.return_value.content = b'<html><head><title>A page</title></head></html>'
        response = client.get(
            '/community/check_url_already_posted?link_url=https://example.com/x')

    assert response.status_code == 200
    assert b'already here' in response.data


def test_the_url_check_needs_a_url(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/check_url_already_posted')

    assert response.status_code == 404


def test_the_url_check_normalises_the_link_first(app, env):
    """remove_tracking_from_link only rewrites youtu.be links to their youtube.com form, so that is the case where it
    changes the answer.
    """
    client, community, mod, member, outsider = env
    posted = make_post(community, mod, 'https://test.piefed.local/p/1',
                       title='already here')
    posted.url = 'https://youtube.com/watch?v=abc123'
    db.session.commit()

    with patch('app.community.routes._capped_get') as fetch:
        fetch.return_value.status_code = 200
        fetch.return_value.content = b'<html></html>'
        response = client.get('/community/check_url_already_posted'
                              '?link_url=https%3A%2F%2Fyoutu.be%2Fabc123')

    assert b'already here' in response.data


def metadata(app, body=b'', status=200, url='https://example.com/x', headers=None):
    """retrieve_metadata_of_url for one mocked response."""
    from app.community.routes import retrieve_metadata_of_url

    with app.test_request_context():
        with respx.mock(assert_all_called=True) as router:
            router.get(url).respond(status, content=body, headers=headers)
            return retrieve_metadata_of_url(url)


def test_a_page_over_the_default_cap_is_read_under_its_own(app, env):
    """Inline scripts easily take a page past the default cap, so the metadata fetch has a larger one, PAGE_MAX_BYTES.
    """
    title, description, image = metadata(app, b'<html><head><title>Big</title></head><body>'
                                       + b'x' * FETCH_MAX_BYTES + b'</body></html>')

    assert title == 'Big'


def test_a_page_over_its_cap_yields_nothing(app, env):
    """It is refused by its Content-Length, before the body is read."""
    assert metadata(app, b'<html><title>Ignored</title></html>',
                    headers={'Content-Length': str(PAGE_MAX_BYTES + 1)}) == ('', '', '')


def test_a_redirect_is_not_followed(app, env):
    """Nothing is mocked at the Location, so following it would fail the test."""
    assert metadata(app, status=302, headers={'Location': 'https://elsewhere.example/x'}) == ('', '', '')


def test_the_open_graph_title_is_preferred(app, env):
    title, description, image = metadata(app, (
        b'<html><head><meta property="og:title" content=" Social title ">'
        b'<title>HTML title</title></head></html>'))

    assert title == 'Social title'


def test_the_html_title_is_the_fallback(app, env):
    title, description, image = metadata(app, (
        b'<html><head><title> HTML title </title></head></html>'))

    assert title == 'HTML title'


def test_an_empty_open_graph_title_falls_back_too(app, env):
    title, description, image = metadata(app, (
        b'<html><head><meta property="og:title" content="">'
        b'<title>HTML title</title></head></html>'))

    assert title == 'HTML title'


def test_a_page_with_no_title_gives_an_empty_one(app, env):
    title, description, image = metadata(app, b'<html><head></head></html>')

    assert (title, description, image) == ('', '', '')


def test_the_open_graph_image_is_read(app, env):
    title, description, image = metadata(app, (
        b'<html><head><meta property="og:image" content=" https://example.com/i.png "></head></html>'))

    assert image == 'https://example.com/i.png'


def test_the_description_is_read_from_the_meta_tag(app, env):
    title, description, image = metadata(app, (
        b'<html><head><meta name="description" content=" What this is "></head></html>'))

    assert description == 'What this is'


def test_a_non_200_response_yields_nothing(app, env):
    title, description, image = metadata(app, b'<html><title>Ignored</title></html>',
                                  status=404)

    assert (title, description, image) == ('', '', '')


def test_a_refused_uri_is_not_fetched(app, env):
    """The check that keeps the fetch off private addresses has to come before the request."""
    from app.community.routes import retrieve_metadata_of_url

    with app.test_request_context():
        with patch('app.community.routes._capped_get') as fetch:
            with patch('app.community.routes.is_invalid_get_request_uri',
                       return_value=True):
                result = retrieve_metadata_of_url('https://internal.example/x')

    assert result == ('', '', '')
    assert fetch.call_args is None


def test_a_transport_failure_yields_nothing(app, env):
    """A metadata lookup must not be able to fail the page that asked for it."""
    from app.community.routes import retrieve_metadata_of_url

    with app.test_request_context():
        with patch('app.community.routes._capped_get',
                   side_effect=RuntimeError('connection reset')):
            result = retrieve_metadata_of_url('https://example.com/x')

    assert result == ('', '', '')


def test_the_changed_fragment_renders_a_public_community(app, env):
    client, community, mod, member, outsider = env
    db.session.add(CommunityFlair(community_id=community.id, flair='Question',
                                  text_color='#000000',
                                  background_color='#ffffff'))
    db.session.commit()

    response = client.get(
        f'/community/community_changed?communities={community.id}')

    assert response.status_code == 200
    assert b'Question' in response.data


def test_the_changed_fragment_refuses_a_private_community(app, env):
    """The fragment shows the community's flair and side pane, so it needs the same refusals as its page."""
    client, community, mod, member, outsider = env
    community.private = True
    community.title = 'Secret Community'
    db.session.commit()

    response = app.test_client().get(
        f'/community/community_changed?communities={community.id}')

    assert response.status_code == 403
    assert b'Secret Community' not in response.data


def test_a_member_still_gets_the_changed_fragment(app, env):
    client, community, mod, member, outsider = env
    community.private = True
    db.session.commit()

    response = as_user(app, member).get(
        f'/community/community_changed?communities={community.id}')

    assert response.status_code == 200


def test_the_changed_fragment_refuses_a_banned_community(app, env):
    client, community, mod, member, outsider = env
    community.banned = True
    db.session.commit()

    response = client.get(
        f'/community/community_changed?communities={community.id}')

    assert response.status_code == 404


def test_the_changed_fragment_needs_a_community(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/community_changed')

    assert response.status_code == 200
    assert response.data == b''


def test_a_non_numeric_id_is_not_a_500(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/community_changed?communities=abc')

    assert response.status_code == 200
    assert response.data == b''


def test_an_unknown_community_is_not_found(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/community_changed?communities=9999')

    assert response.status_code == 404


@pytest.mark.parametrize('what, column, message', [
    ('remove_icon', 'icon_id', b'Icon removed'),
    ('remove_header', 'image_id', b'Banner removed'),
])
def test_a_moderator_can_remove_the_communitys_images(app, env, what, column,
                                                      message):
    client, community, mod, member, outsider = env
    setattr(community, column, an_image().id)
    db.session.commit()
    token = csrf(app, client)

    with patch('app.models.File.delete_from_disk'):
        response = client.post(f'/community/community/{community.id}/{what}',
                               data={'csrf_token': token})

    assert response.status_code == 200
    assert message in response.data
    db.session.refresh(community)
    assert getattr(community, column) is None


@pytest.mark.parametrize('what, column', [
    ('remove_icon', 'icon_id'), ('remove_header', 'image_id'),
])
def test_a_stranger_cannot_remove_the_communitys_images(app, env, what,
                                                        column):
    """Removing one deletes the file as well as the row."""
    client, community, mod, member, outsider = env
    image = an_image()
    setattr(community, column, image.id)
    db.session.commit()
    attacker = as_user(app, outsider)
    token = csrf(app, attacker)

    with patch('app.models.File.delete_from_disk') as deleted:
        response = attacker.post(
            f'/community/community/{community.id}/{what}',
            data={'csrf_token': token})

    assert response.status_code == 403
    db.session.refresh(community)
    assert getattr(community, column) == image.id
    assert deleted.call_args is None


@pytest.mark.parametrize('what,column,kept,answer', [
    ('remove_icon', 'icon_id', 'image_id', 'Icon removed!'),
    ('remove_header', 'image_id', 'icon_id', 'Banner removed!'),
])
def test_an_admin_can_remove_any_communitys_images(app, env, what, column, kept, answer):
    """An admin moderates nothing here and must still be able to take an image down. Only the one asked for goes: its
    column, its File row and its file.
    """
    client, community, mod, member, outsider = env
    community.icon_id = an_image('icon.png').id
    community.image_id = an_image('header.png').id
    db.session.commit()
    removed, other = getattr(community, column), getattr(community, kept)
    admin = as_user(app, db.session.get(User, 1))
    token = csrf(app, admin)

    with patch('app.models.File.delete_from_disk') as deleted:
        response = admin.post(f'/community/community/{community.id}/{what}',
                              data={'csrf_token': token})

    assert response.status_code == 200
    assert answer in response.get_data(as_text=True)
    db.session.refresh(community)
    assert getattr(community, column) is None
    assert getattr(community, kept) == other
    assert db.session.get(File, removed) is None
    assert db.session.get(File, other) is not None
    assert deleted.call_count == 1


@pytest.mark.parametrize('what,answer', [('remove_icon', 'Icon removed!'),
                                         ('remove_header', 'Banner removed!')])
def test_removing_an_image_a_community_does_not_have(app, env, what, answer):
    """A second press of the button must be harmless."""
    client, community, mod, member, outsider = env
    token = csrf(app, client)

    with patch('app.models.File.delete_from_disk') as deleted:
        response = client.post(f'/community/community/{community.id}/{what}',
                               data={'csrf_token': token})

    assert response.status_code == 200
    assert answer in response.get_data(as_text=True)
    db.session.refresh(community)
    assert (community.icon_id, community.image_id) == (None, None)
    assert deleted.call_args is None


@pytest.mark.parametrize('what', ['remove_icon', 'remove_header'])
def test_removing_an_image_from_an_unknown_community(app, env, what):
    client, community, mod, member, outsider = env
    token = csrf(app, client)

    response = client.post(f'/community/community/9999/{what}',
                           data={'csrf_token': token})

    assert response.status_code == 404


def test_a_user_can_flip_their_own_theme_setting(app, env):
    from app.community.util import get_community_theme_allowed

    client, community, mod, member, outsider = env
    viewer = as_user(app, member)
    token = csrf(app, viewer)

    response = viewer.post(
        f'/community/community/{community.id}/{member.id}/flip_community_theme_allowed',
        data={'csrf_token': token})

    assert response.status_code == 200
    assert response.headers['HX-Refresh'] == 'true'
    assert get_community_theme_allowed(community.id, member.id) is False


def test_flipping_it_back_says_so(app, env):
    """The button is labelled with what it will do and not with the state."""
    from app.community.util import get_community_theme_allowed

    client, community, mod, member, outsider = env
    viewer = as_user(app, member)
    token = csrf(app, viewer)
    first = viewer.post(
        f'/community/community/{community.id}/{member.id}/flip_community_theme_allowed',
        data={'csrf_token': token})

    second = viewer.post(
        f'/community/community/{community.id}/{member.id}/flip_community_theme_allowed',
        data={'csrf_token': token})

    assert first.data != second.data
    assert get_community_theme_allowed(community.id, member.id) is True


def test_nobody_can_flip_somebody_elses_theme_setting(app, env):
    """The user id is in the URL, so the route has to compare it with the signed-in user."""
    from app.community.util import get_community_theme_allowed

    client, community, mod, member, outsider = env
    attacker = as_user(app, outsider)
    token = csrf(app, attacker)

    response = attacker.post(
        f'/community/community/{community.id}/{member.id}/flip_community_theme_allowed',
        data={'csrf_token': token})

    assert response.status_code == 403
    assert get_community_theme_allowed(community.id, member.id) is True


def a_report(community, reporter, description='a report', source_instance=1):
    report = Report(reasons='1', description=description,
                    type=1, reporter_id=reporter.id,
                    in_community_id=community.id, status=0,
                    source_instance_id=source_instance)
    db.session.add(report)
    db.session.commit()
    return report


def test_a_moderator_sees_the_report_queue(app, env):
    client, community, mod, member, outsider = env
    a_report(community, member)

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/community/{community.name}/moderate')

    assert response.status_code == 200
    assert render.call_args.kwargs['reports'].total == 1


@pytest.mark.parametrize('filter_value, kept', [
    ('local', 'local report'), ('remote', 'remote report'),
])
def test_the_queue_can_be_narrowed_by_origin(app, env, filter_value, kept):
    """Reports made here have source instance 1."""
    client, community, mod, member, outsider = env
    other = make_instance('other.example', software='piefed')
    a_report(community, member, 'local report', source_instance=1)
    a_report(community, member, 'remote report', source_instance=other.id)

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate'
                   f'?local_remote={filter_value}')

    descriptions = [r.description for r in render.call_args.kwargs['reports'].items]
    assert descriptions == [kept]


def test_the_queue_pagination_links_name_the_community(app, env):
    """The links are only built when there is more than one page, so a fault in them would only show once the queue is
    long.
    """
    client, community, mod, member, outsider = env

    class Paginated:
        items = []
        total = 0
        has_next = True
        has_prev = True
        next_num = 3
        prev_num = 1

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        with patch('flask_sqlalchemy.query.Query.paginate',
                   return_value=Paginated()):
            response = client.get(
                f'/community/{community.name}/moderate?page=2')

    assert response.status_code == 200
    assert community.name in render.call_args.kwargs['next_url']
    assert community.name in render.call_args.kwargs['prev_url']


@pytest.mark.parametrize('term, kept', [
    ('spam wave', ['a spam wave']),
    ('SPAM', ['a spam wave']),
    ('rule 3', ['breaks rule 3']),
])
def test_the_queue_search_box_searches_the_reports(app, env, term, kept):
    """It searches both the reasons and the description, ignoring case."""
    client, community, mod, member, outsider = env
    a_report(community, member, 'a spam wave')
    other = a_report(community, member, 'nothing to see')
    other.reasons = 'breaks rule 3'
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate?search={term}')

    found = [r.description if 'rule' not in r.reasons else r.reasons for r in render.call_args.kwargs['reports'].items]
    assert found == kept
    assert render.call_args.kwargs['search'] == term


def test_the_queue_page_links_keep_the_filters(app, env):
    client, community, mod, member, outsider = env

    class Paginated:
        items = []
        total = 0
        has_next = True
        has_prev = True
        next_num = 3
        prev_num = 1

    with patch('app.community.routes.render_template', return_value='rendered') as render, \
            patch('flask_sqlalchemy.query.Query.paginate', return_value=Paginated()):
        client.get(f'/community/{community.name}/moderate?page=2&search=spam&local_remote=remote')

    for link in (render.call_args.kwargs['next_url'], render.call_args.kwargs['prev_url']):
        assert 'search=spam' in link and 'local_remote=remote' in link


def test_an_unknown_origin_filter_means_all(app, env):
    client, community, mod, member, outsider = env
    a_report(community, member, 'one')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate?local_remote=sideways')

    assert render.call_args.kwargs['local_remote'] == ''
    assert render.call_args.kwargs['reports'].total == 1


def test_the_queue_pages_by_fifty(app, env):
    client, community, mod, member, outsider = env
    for n in range(51):
        db.session.add(Report(reasons='1', description=f'r{n}', type=1, reporter_id=member.id,
                              in_community_id=community.id, status=0, source_instance_id=1))
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate')

    reports = render.call_args.kwargs['reports']
    assert (len(reports.items), reports.has_next) == (50, True)


def test_the_filters_stay_on_screen_when_nothing_matches(app, env):
    client, community, mod, member, outsider = env
    a_report(community, member, 'a spam wave')

    body = client.get(f'/community/{community.name}/moderate?search=zzz').get_data(as_text=True)

    assert 'id="report_search" value="zzz"' in body
    assert '<label for="report_search" class="visually-hidden">Search reports</label>' in body
    assert 'No open reports match these filters.' in body
    assert f'href="/community/{community.link()}/moderate">Show all open reports</a>' in body
    assert re.search(r'id="local_remote_all" checked', body)


def test_the_queue_page_renders_its_reports(app, env):
    client, community, mod, member, outsider = env
    a_report(community, member, 'a spam wave')

    body = client.get(f'/community/{community.name}/moderate?local_remote=local').get_data(as_text=True)

    assert 'a spam wave' in body
    assert re.search(r'id="local_remote_local" checked', body)
    assert 'No reports yet' not in body


def test_an_empty_queue_says_so(app, env):
    client, community, mod, member, outsider = env

    body = client.get(f'/community/{community.name}/moderate').get_data(as_text=True)

    assert 'No reports yet' in body
    assert 'id="report_search"' not in body


def test_a_non_moderator_is_refused_the_report_queue(app, env):
    client, community, mod, member, outsider = env

    response = as_user(app, outsider).get(
        f'/community/{community.name}/moderate')

    assert response.status_code == 401


def test_an_unknown_community_has_no_report_queue(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/nonexistent/moderate')

    assert response.status_code == 404


def test_a_banned_user_cannot_read_the_report_queue(app, env):
    client, community, mod, member, outsider = env
    mod.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate')

    assert render.call_args is None


def test_a_moderator_sees_the_comment_queue(app, env):
    client, community, mod, member, outsider = env
    post = make_post(community, mod, 'https://test.piefed.local/p/1',
                     title='a post')
    make_post_reply(post, member, body='a reply')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/community/{community.name}/moderate/comments')

    assert response.status_code == 200
    assert [r.body for r in render.call_args.kwargs['post_replies'].items] == ['a reply']


def test_the_comment_queue_omits_deleted_replies(app, env):
    client, community, mod, member, outsider = env
    post = make_post(community, mod, 'https://test.piefed.local/p/1',
                     title='a post')
    make_post_reply(post, member, body='a reply')
    gone = make_post_reply(post, member, body='a deleted reply')
    gone.deleted = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/comments')

    assert [r.body for r in render.call_args.kwargs['post_replies'].items] == ['a reply']


def test_a_non_moderator_is_refused_the_comment_queue(app, env):
    client, community, mod, member, outsider = env

    response = as_user(app, outsider).get(
        f'/community/{community.name}/moderate/comments')

    assert response.status_code == 401


def test_an_unknown_community_has_no_comment_queue(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/nonexistent/moderate/comments')

    assert response.status_code == 404


def test_a_banned_user_cannot_read_the_comment_queue(app, env):
    client, community, mod, member, outsider = env
    mod.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/comments')

    assert render.call_args is None


def test_the_comment_queue_pages(app, env):
    client, community, mod, member, outsider = env
    post = make_post(community, mod, 'https://test.piefed.local/p/1',
                     title='a post')
    for number in range(60):
        make_post_reply(post, member, body=f'reply {number}')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/comments')

    assert render.call_args.kwargs['replies_next_url'] is not None
    assert render.call_args.kwargs['replies_prev_url'] is None


def test_the_second_page_of_comments_links_back(app, env):
    client, community, mod, member, outsider = env
    post = make_post(community, mod, 'https://test.piefed.local/p/1',
                     title='a post')
    for number in range(60):
        make_post_reply(post, member, body=f'reply {number}')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/comments'
                   '?replies_page=2')

    assert render.call_args.kwargs['replies_prev_url'] is not None


def test_a_moderator_sees_the_mod_log(app, env):
    client, community, mod, member, outsider = env
    db.session.add(ModLog(community_id=community.id, user_id=mod.id,
                          action='ban_user', created_at=utcnow(),
                          public=True))
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/community/{community.name}/moderate/modlog')

    assert response.status_code == 200
    assert render.call_args.kwargs['modlog_entries'].total == 1


def test_the_mod_log_shows_only_this_communitys_entries(app, env):
    client, community, mod, member, outsider = env
    elsewhere = make_community('elsewhere')
    db.session.commit()
    db.session.add(ModLog(community_id=elsewhere.id, user_id=mod.id,
                          action='ban_user', created_at=utcnow()))
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/modlog')

    assert render.call_args.kwargs['modlog_entries'].total == 0


def test_a_non_moderator_is_refused_the_mod_log(app, env):
    client, community, mod, member, outsider = env

    response = as_user(app, outsider).get(
        f'/community/{community.name}/moderate/modlog')

    assert response.status_code == 401


def test_an_unknown_community_has_no_mod_log(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/nonexistent/moderate/modlog')

    assert response.status_code == 404


def test_the_mod_log_pages_in_smaller_blocks_on_low_bandwidth(app, env):
    client, community, mod, member, outsider = env
    client.set_cookie('low_bandwidth', '1', domain='test.piefed.local')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/modlog')

    assert render.call_args.kwargs['modlog_entries'].per_page == 50
    assert render.call_args.kwargs['low_bandwidth'] is True


def test_the_mod_logs_pagination_links_name_the_community(app, env):
    client, community, mod, member, outsider = env
    for number in range(120):
        db.session.add(ModLog(community_id=community.id, user_id=mod.id,
                              action='ban_user', created_at=utcnow()))
    db.session.commit()

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/modlog')

    assert community.name in render.call_args.kwargs['next_url']
    assert render.call_args.kwargs['prev_url'] is None


def test_looking_up_a_local_community_redirects_to_it(app, env):
    client, community, mod, member, outsider = env

    response = client.get(
        f'/community/lookup/{community.name}/test.piefed.local')

    assert response.status_code == 302
    assert response.headers['Location'] == f'/c/{community.name}'


def test_looking_up_a_known_remote_community_redirects_to_it(app, env):
    client, community, mod, member, outsider = env
    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()

    response = client.get('/community/lookup/Remote/Other.example')

    assert response.status_code == 302
    assert response.headers['Location'] == '/c/remote@other.example'


def test_looking_up_an_unknown_community_searches_for_it(app, env):
    """The handle asked for has no row here. With one, the route would redirect and never search."""
    client, community, mod, member, outsider = env
    found = make_community('found', host='other.example')
    found.ap_id = 'found@other.example'
    db.session.commit()

    with patch('app.community.routes.search_for_community',
               return_value=found) as search:
        with patch('app.community.routes.render_template',
                   return_value='rendered') as render:
            response = client.get('/community/lookup/seeking/other.example')

    assert response.status_code == 200
    assert search.call_args.args == ('!seeking@other.example',)
    assert render.call_args.kwargs['new_community'] is found


def test_a_search_that_finds_nothing_says_so(app, env):
    client, community, mod, member, outsider = env

    with patch('app.community.routes.search_for_community',
               return_value=None):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template',
                       return_value='rendered'):
                client.get('/community/lookup/missing/other.example')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Community not found' in messages


def test_a_blocked_instance_is_named_in_the_message(app, env):
    client, community, mod, member, outsider = env

    with patch('app.community.routes.search_for_community',
               side_effect=Exception('that instance is blocked.')):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template',
                       return_value='rendered'):
                client.get('/community/lookup/blocked/other.example')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'blocked' in messages


def test_a_lookup_that_cannot_reach_the_server_says_so(app, env):
    """One message each, and never "Community not found" as well."""
    client, community, mod, member, outsider = env

    for error, expected in (('connection refused', "Couldn't reach that server, try again later."),
                            ('that instance is blocked.', 'Sorry, that instance is blocked')):
        with patch('app.community.routes.search_for_community', side_effect=Exception(error)):
            with patch('app.community.routes.flash') as flashed:
                with patch('app.community.routes.render_template', return_value='rendered'):
                    client.get('/community/lookup/somewhere/other.example')

        assert len(flashed.call_args_list) == 1
        assert expected in str(flashed.call_args.args[0])


def test_a_banned_community_that_is_found_is_named_as_banned(app, env):
    client, community, mod, member, outsider = env
    found = make_community('found', host='other.example')
    found.ap_id = 'found@other.example'
    found.banned = True
    db.session.commit()

    with patch('app.community.routes.search_for_community',
               return_value=found):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template',
                       return_value='rendered'):
                client.get('/community/lookup/seeking/other.example')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'banned from' in messages


def write_community_list(app, communities, sfw=False):
    """Write the file the name search reads, which a scheduled task writes in the app. Returns its path, for the test
    to delete.
    """
    import json
    import pathlib

    name = 'all_sfw_communities' if sfw else 'all_communities'
    path = pathlib.Path('app/static/tmp') / f'{name}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({name: communities}))
    return path


def test_the_name_search_offers_matching_communities(app, env):
    client, community, mod, member, outsider = env
    db.session.get(Site, 1).enable_nsfw = True
    db.session.commit()
    path = write_community_list(app, ['news@example.com', 'chat@example.com'])
    try:
        response = client.get('/community/search-names?address=news')
    finally:
        path.unlink()

    assert response.data == b'<option value="news@example.com"></option>'


def test_a_safe_for_work_instance_reads_the_other_file(app, env):
    client, community, mod, member, outsider = env
    db.session.get(Site, 1).enable_nsfw = False
    db.session.commit()
    path = write_community_list(app, ['safe@example.com'], sfw=True)
    try:
        response = client.get('/community/search-names?address=safe')
    finally:
        path.unlink()

    assert b'safe@example.com' in response.data


def test_a_missing_list_is_not_an_error(app, env):
    """There is no file until `flask populate_community_search` has first succeeded."""
    import pathlib

    client, community, mod, member, outsider = env
    db.session.get(Site, 1).enable_nsfw = True
    db.session.commit()
    path = pathlib.Path('app/static/tmp/all_communities.json')
    backup = path.read_bytes() if path.exists() else None
    if path.exists():
        path.unlink()
    try:
        response = client.get('/community/search-names?address=news')
    finally:
        if backup is not None:
            path.write_bytes(backup)

    assert response.status_code == 200
    assert response.data == b''


def test_the_name_search_needs_an_address(app, env):
    client, community, mod, member, outsider = env

    response = client.get('/community/search-names')

    assert response.data == b''


def test_favouriting_a_community(app, env):
    client, community, mod, member, outsider = env
    token = csrf(app, client)

    with patch('app.shared.community.favorite_community',
               return_value='done') as favourite:
        response = client.post(f'/community/{community.id}/fave',
                               data={'csrf_token': token})

    assert response.status_code == 200
    assert favourite.call_args.args[0] == community.id


def test_favouriting_an_unknown_community_is_a_404(app, env):
    from sqlalchemy.orm.exc import NoResultFound

    client, community, mod, member, outsider = env
    token = csrf(app, client)

    with patch('app.shared.community.favorite_community',
               side_effect=NoResultFound):
        response = client.post('/community/9999/fave',
                               data={'csrf_token': token})

    assert response.status_code == 404


def test_toggling_notifications_for_a_community(app, env):
    client, community, mod, member, outsider = env
    token = csrf(app, client)

    with patch('app.shared.community.subscribe_community',
               return_value='done') as subscribe:
        response = client.post(f'/community/{community.id}/notification',
                               data={'csrf_token': token})

    assert response.status_code == 200
    assert subscribe.call_args.args[0] == community.id


def test_toggling_notifications_for_an_unknown_community_is_a_404(app, env):
    from sqlalchemy.orm.exc import NoResultFound

    client, community, mod, member, outsider = env
    token = csrf(app, client)

    with patch('app.shared.community.subscribe_community',
               side_effect=NoResultFound):
        response = client.post('/community/9999/notification',
                               data={'csrf_token': token})

    assert response.status_code == 404


def test_an_admin_can_refresh_a_remote_community(app, env):
    client, community, mod, member, outsider = env
    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()
    admin = as_user(app, db.session.get(User, 1))

    with patch('app.community.routes.schedule_actor_refresh') as refresh:
        response = admin.get('/community/c/remote@other.example/fixup_from_remote')

    assert response.status_code == 302
    assert refresh.call_args.args[0].id == remote.id
    assert refresh.call_args.kwargs == {'override': True}


def test_a_local_community_has_nothing_to_refresh(app, env):
    client, community, mod, member, outsider = env
    admin = as_user(app, db.session.get(User, 1))

    with patch('app.community.routes.schedule_actor_refresh') as refresh:
        with patch('app.community.routes.flash') as flashed:
            response = admin.get(
                f'/community/c/{community.name}/fixup_from_remote')

    assert response.status_code == 302
    assert refresh.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'local community' in messages


def test_an_unknown_remote_community_is_not_refreshed(app, env):
    client, community, mod, member, outsider = env
    admin = as_user(app, db.session.get(User, 1))

    with patch('app.community.routes.schedule_actor_refresh') as refresh:
        response = admin.get('/community/c/missing@other.example/fixup_from_remote')

    assert response.status_code == 302
    assert refresh.call_args is None


def test_a_non_admin_cannot_refresh_a_community(app, env):
    """The route's decorator lets in anybody who may change instance settings. The body then asks for a permission of
    admins, and that second check is tested here.
    """
    from tests.factories import grant_permission

    client, community, mod, member, outsider = env
    grant_permission(mod, 'change instance settings')
    db.session.commit()

    with patch('app.community.routes.schedule_actor_refresh') as refresh:
        with patch('app.community.routes.flash') as flashed:
            response = client.get(
                '/community/c/remote@other.example/fixup_from_remote')

    assert response.status_code == 302
    assert refresh.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'only for admins' in messages


def test_an_anonymous_lookup_is_sent_to_log_in(app, env):
    """A search makes this instance fetch from another server, which an anonymous visitor must not be able to cause."""
    client, community, mod, member, outsider = env

    with patch('app.community.routes.search_for_community') as search:
        with patch('app.community.routes.flash') as flashed:
            response = app.test_client().get(
                '/community/lookup/seeking/other.example')

    assert response.status_code == 302
    assert search.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'requires login' in messages


def test_a_nsfw_instance_does_not_blame_nsfw_for_a_missing_community(app, env):
    """Only an instance with NSFW off says that the community may be missing for that reason."""
    client, community, mod, member, outsider = env
    db.session.get(Site, 1).enable_nsfw = True
    db.session.commit()

    with patch('app.community.routes.search_for_community',
               return_value=None):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template',
                       return_value='rendered'):
                client.get('/community/lookup/seeking/other.example')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert messages.strip() == 'Community not found.'


def able_to_subscribe(user):
    """Pass validation_required and approval_required, which would redirect the account before the route runs."""
    user.verified = True
    user.private_key = 'a private key'
    db.session.commit()
    return user


def test_subscribing_by_htmx_returns_the_leave_button(app, env):
    """`admin_preload` is what keeps do_subscribe from flashing a message, which a fragment has no place for."""
    client, community, mod, member, outsider = env
    viewer = as_user(app, able_to_subscribe(member))
    token = csrf(app, viewer)

    with patch('app.community.routes.do_subscribe', return_value={'status': 'joined'}) as subscribe:
        with patch('app.community.routes.render_template',
                   return_value='rendered') as render:
            response = viewer.post(f'/community/{community.name}/subscribe',
                                   data={'csrf_token': token},
                                   headers={'HX-Request': 'true'})

    assert response.status_code == 200
    assert subscribe.call_args.kwargs == {'admin_preload': True}
    assert render.call_args.args[0] == 'community/_leave_button.html'


def test_subscribing_by_form_sends_the_visitor_back(app, env):
    client, community, mod, member, outsider = env
    viewer = as_user(app, able_to_subscribe(member))
    token = csrf(app, viewer)

    with patch('app.community.routes.do_subscribe') as subscribe:
        response = viewer.post(f'/community/{community.name}/subscribe',
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert subscribe.call_args.kwargs == {'admin_preload': False}


def test_subscribing_by_get_is_refused(app, env):
    """login_required does not check the token on a GET, so any page could make a signed-in user join."""
    client, community, mod, member, outsider = env
    viewer = as_user(app, able_to_subscribe(member))

    with patch('app.community.routes.do_subscribe') as subscribe:
        response = viewer.get(f'/community/{community.name}/subscribe')

    assert response.status_code == 405
    assert subscribe.call_args is None


def test_subscribing_without_the_token_is_refused(app, env):
    client, community, mod, member, outsider = env
    viewer = as_user(app, able_to_subscribe(member))

    with patch('app.community.routes.do_subscribe') as subscribe:
        response = viewer.post(f'/community/{community.name}/subscribe')

    assert response.status_code == 400
    assert subscribe.call_args is None


def test_the_join_button_is_a_form_carrying_the_token(app, env):
    client, community, mod, member, outsider = env

    with app.test_request_context('/'):
        html = render_template('community/_join_button.html', community=community)

    assert f'<form method="post" action="/community/{community.link()}/subscribe"' in html
    assert 'name="csrf_token"' in html
    assert 'href=' not in html


def a_wiki_page(community, author, title='A page'):
    page = CommunityWikiPage(community_id=community.id, title=title,
                             slug=title.lower().replace(' ', '-'),
                             body='the body', body_html='<p>the body</p>',
                             who_can_edit=0)
    db.session.add(page)
    db.session.commit()
    return page


def test_a_moderator_can_delete_a_wiki_page(app, env):
    client, community, mod, member, outsider = env
    page = a_wiki_page(community, mod)

    token = csrf(app, client)
    response = client.post(
        f'/community/{community.name}/moderate/wiki/{page.id}/delete',
        data={'csrf_token': token})

    assert response.status_code == 302
    assert db.session.get(CommunityWikiPage, page.id) is None


def test_someone_who_may_not_edit_cannot_delete_a_wiki_page(app, env):
    client, community, mod, member, outsider = env
    page = a_wiki_page(community, mod)

    attacker = as_user(app, outsider)
    token = csrf(app, attacker)
    response = attacker.post(
        f'/community/{community.name}/moderate/wiki/{page.id}/delete',
        data={'csrf_token': token})

    assert response.status_code == 302
    assert db.session.get(CommunityWikiPage, page.id) is not None


def test_deleting_a_wiki_page_of_an_unknown_community_is_a_404(app, env):
    client, community, mod, member, outsider = env
    page = a_wiki_page(community, mod)

    token = csrf(app, client)
    response = client.post(
        f'/community/nonexistent/moderate/wiki/{page.id}/delete',
        data={'csrf_token': token})

    assert response.status_code == 404


def test_deleting_an_unknown_wiki_page_is_a_404(app, env):
    client, community, mod, member, outsider = env

    token = csrf(app, client)
    response = client.post(
        f'/community/{community.name}/moderate/wiki/9999/delete',
        data={'csrf_token': token})

    assert response.status_code == 404


def test_an_empty_link_is_not_a_url_check(app, env):
    """The form also asks when its field has just been emptied, and that must not look up every post without a URL."""
    client, community, mod, member, outsider = env

    with patch('app.community.routes._capped_get') as fetch:
        response = client.get('/community/check_url_already_posted?link_url=')

    assert response.status_code == 404
    assert fetch.call_args is None


@pytest.mark.parametrize('columns', [
    {'deleted': True},
    {'status': POST_STATUS_REVIEWING},
    {'microblog': True},
    {'from_bot': True},
])
def test_the_url_check_lists_only_posts_anyone_could_see(app, env, columns):
    """A warning that names a removed post, or one still in review, would show something the site otherwise hides."""
    client, community, mod, member, outsider = env
    visible = make_post(community, mod, 'https://test.piefed.local/p/1',
                        title='visible post')
    visible.url = 'https://example.com/x'
    hidden = make_post(community, mod, 'https://test.piefed.local/p/2',
                       title='hidden post')
    hidden.url = 'https://example.com/x'
    for column, value in columns.items():
        setattr(hidden, column, value)
    db.session.commit()

    with patch('app.community.routes._capped_get') as fetch:
        fetch.return_value.status_code = 200
        fetch.return_value.content = b'<html></html>'
        response = client.get(
            '/community/check_url_already_posted?link_url=https://example.com/x')

    assert b'visible post' in response.data
    assert b'hidden post' not in response.data


def test_the_report_queue_shows_only_this_communitys_reports(app, env):
    """A report names who made it and what it is about, which is not for another community's moderators."""
    client, community, mod, member, outsider = env
    elsewhere = make_community('elsewhere')
    db.session.commit()
    a_report(community, member, 'ours')
    a_report(elsewhere, member, 'theirs')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate')

    descriptions = [r.description for r in render.call_args.kwargs['reports'].items]
    assert descriptions == ['ours']


def test_the_comment_queue_shows_only_this_communitys_replies(app, env):
    client, community, mod, member, outsider = env
    elsewhere = make_community('elsewhere')
    db.session.commit()
    ours = make_post(community, mod, 'https://test.piefed.local/p/1',
                     title='ours')
    theirs = make_post(elsewhere, mod, 'https://test.piefed.local/p/2',
                       title='theirs')
    make_post_reply(ours, member, body='our reply')
    make_post_reply(theirs, member, body='their reply')

    with patch('app.community.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/community/{community.name}/moderate/comments')

    assert [r.body for r in render.call_args.kwargs['post_replies'].items] == ['our reply']


def test_a_dict_entry_in_the_community_list_is_skipped(app, env):
    """`in` on a dict asks about its keys, so without a type check such an entry could match and be shown as a Python
    dict.
    """
    client, community, mod, member, outsider = env
    db.session.get(Site, 1).enable_nsfw = True
    db.session.commit()
    path = write_community_list(app, [{'news': 'news@example.com'},
                                      'news@other.example'])
    try:
        response = client.get('/community/search-names?address=news')
    finally:
        path.unlink()

    assert response.data == b'<option value="news@other.example"></option>'
