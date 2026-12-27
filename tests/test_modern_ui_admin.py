"""The admin area in the modern UI: every page is a modern one, offers every action and field classic's does, and asks before
an action a slip should not do. Each such action is a plain form, so all of it works without scripts."""
import pytest

from app import db
from app.constants import POST_STATUS_PUBLISHED, POST_STATUS_REVIEWING
from app.models import Report
from app.ui import has_modern
from tests.conftest import forget_login
from tests.factories import (make_activitypub_log, make_banned_instance, make_conversation, make_domain,
                             make_instance, make_post_reply, make_user, make_user_registration)
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui import configure
from tests.test_modern_ui_pages import build_world, fetch, is_ported
from tests.test_modern_ui_community_pages import named, posting, press

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`build_world` with one of everything the admin pages list: a registration waiting, a remote server and user, a
    ban, an activity log and a report of each kind.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    world = build_world()
    community, member, post = world['community'], world['member'], world['post']
    boss = db.session.get(type(member), 1)   # user 1 may do everything
    boss.verified = True
    asking = make_user(community.instance, 'asking', local=True, with_keys=True)
    asking.verified = True
    make_user_registration(asking, answer='I MAKE STOOLS')
    far = make_instance('far.example', software='lemmy')
    stranger = make_user(far, 'stranger')
    make_banned_instance('awful.example')
    make_domain('news.example')
    log = make_activitypub_log('https://far.example/activities/1')
    reply = make_post_reply(post, member, 'SAND IT FIRST')
    talk = make_conversation(member, stranger)
    about = {'source_instance_id': community.instance_id, 'reporter_id': member.id, 'reasons': 'Spam', 'description': 'LOOK AT THIS'}
    db.session.add_all([Report(type=0, suspect_user_id=stranger.id, **about), Report(type=1, suspect_post_id=post.id, **about),
                        Report(type=2, suspect_post_id=post.id, suspect_post_reply_id=reply.id, **about),
                        Report(type=3, suspect_community_id=community.id, **about),
                        Report(type=4, suspect_conversation_id=talk.id, suspect_user_id=stranger.id, **about)])
    db.session.commit()
    return {**world, 'boss': boss, 'asking': asking, 'far': far, 'stranger': stranger, 'log': log}


PAGES = [
    '/admin/', '/admin/site', '/admin/domains', '/admin/themes', '/admin/misc', '/admin/instance_chooser', '/admin/sidebar',
    '/admin/video_hls', '/admin/connections', '/admin/messaging', '/admin/messaging/new', '/admin/payments',
    '/admin/payments/codes', '/admin/payments/ledger', '/admin/payments/links/add', '/admin/payments/offers/add',
    '/admin/payments/paypal/offers/add', '/admin/payments/btcpay/offers/add', '/admin/roles', '/admin/roles/new',
    '/admin/federation', '/admin/federation/preload', '/admin/federation/remote_scan', '/admin/federation/mastodon_scan',
    '/admin/federation/ban_lists', '/admin/federation/relays', '/admin/federation/discovery', '/admin/activities',
    '/admin/activity_json/{log.id}', '/admin/communities', '/admin/communities/no-topic', '/admin/communities/low-quality',
    '/admin/communities/un-moderated', '/admin/community/{community.id}/edit', '/admin/community/{community.id}/delete',
    '/admin/topics', '/admin/topics/import', '/admin/topic/add', '/admin/referrals', '/admin/users', '/admin/content',
    '/admin/approve_registrations', '/admin/user/{member.id}/edit', '/admin/users/add', '/admin/users/mass_ban',
    '/admin/users/auto_ban', '/admin/reports', '/admin/sign_up_blocks', '/admin/instances', '/admin/instance/{far.id}/edit',
    '/admin/instance/create_offline', '/admin/blocked_images', '/admin/blocked_image/add', '/admin/pages', '/admin/pages/add',
    '/admin/emoji', '/admin/emoji/add', '/admin/emoji/filter', '/admin/media', '/admin/votes', '/admin/votes_for_noone',
    '/admin/serial_downvoters', '/admin/votes_without_posting', '/admin/high_posts_per_day', '/admin/no_link_diversity',
    '/admin/old_silent_voters', '/admin/hidden_posts', '/admin/watched_words',
]


@pytest.mark.parametrize('address', PAGES)
def test_each_page_is_modern_and_offers_what_classic_does(app, world, address):
    address = address.format(**world)
    configure(default_ui='classic', offer_modern_ui=True)
    response, classic = fetch(app, address, world['boss'], follow_redirects=True)
    assert response.status_code == 200
    configure(default_ui='modern')
    response, modern = fetch(app, address, world['boss'], follow_redirects=True)
    assert response.status_code == 200 and is_ported(modern)
    assert modern.find('h1').get_text(strip=True)
    assert {n for n in named(classic) if not n.endswith('-csrf_token')} <= named(modern) and posting(classic) <= posting(modern) | {address.split('?')[0], ''}
    ids = [tag['id'] for tag in modern.find_all(id=True)]
    assert len(ids) == len(set(ids))


def test_every_admin_page_has_a_modern_template(app):
    """A classic admin page with no modern one would show in the compatibility shell."""
    import re
    from pathlib import Path
    code = ''.join(path.read_text() for path in Path(app.root_path).rglob('*.py'))
    names = set(re.findall(r"""render_template\(\s*['"](admin/[\w/]+\.html)""", code))
    assert len(names) > 70 and [name for name in sorted(names) if not has_modern(name)] == []


def test_every_kind_of_report_has_a_card(app, world):
    configure(default_ui='modern')
    _response, soup = fetch(app, '/admin/reports', world['boss'])
    assert soup.get_text().count('LOOK AT THIS') == 5


@pytest.mark.parametrize('address, button', [('/admin/users', 'Delete'), ('/admin/topics', 'Delete')])
def test_a_delete_asks_first(app, world, address, button):
    configure(default_ui='modern')
    _response, soup = fetch(app, address, world['boss'])
    for found in soup.find_all('button', string=button):
        assert found.find_parent('details', class_='m-confirm')


def test_a_visitor_and_a_member_get_no_admin_page(app, world):
    configure(default_ui='modern')
    for user in (None, world['member']):
        response, soup = fetch(app, '/admin/users', user)
        assert response.status_code != 200 or not soup.find(class_='m-admin')


def test_a_form_saves_as_classics_does(app, world):
    configure(default_ui='modern')
    forget_login()
    client = app.test_client()
    login(client, world['boss'])
    response = client.post('/admin/blocked_image/add', data={'csrf_token': csrf(app, client), 'hash': '0' * 256, 'file_name': 'x.png',
                                                             'note': 'A NOTE'})
    assert response.status_code == 302
    assert 'A NOTE' in client.get('/admin/blocked_images').get_data(as_text=True)


def test_a_post_held_for_review_is_approved_from_the_queue(app, world, monkeypatch):
    """The card of a held post has Approve wherever it is shown, as classic's has; without scripts it comes back."""
    monkeypatch.setattr('app.post.routes.task_selector', lambda *a, **k: None)
    post = world['post']
    post.status = POST_STATUS_REVIEWING
    db.session.commit()
    configure(default_ui='modern')
    _response, soup = fetch(app, '/admin/content?show=approval', world['boss'])
    form = soup.find('form', action=f'/post/{post.id}/approve')
    assert form.find('input', attrs={'name': 'back'})['value'] == '1'
    response = press(app, world['boss'], form['action'], back='1')
    assert response.status_code == 302 and post.status == POST_STATUS_PUBLISHED
    post.status = POST_STATUS_REVIEWING
    db.session.commit()
    _response, soup = fetch(app, f'/post/{post.id}', world['member'])
    assert not soup.find('form', action=f'/post/{post.id}/approve')
