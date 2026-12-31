"""Getting in, and the pages that stand alone, in the modern UI: signing in, registering, choosing a server, the
pages an admin writes, the moderation log, sharing, and paying. Each offers every field and link classic's does."""
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from flask import g

from app import db
from app.auth import routes as auth_routes, util as auth_util
from app.main import app_signup, routes as main_routes
from app.models import CmsPage, InstanceChooser, Language, ModLog, Topic, UserTotpSecret
from app.utils import set_setting
from app.payments.credits import TierMove
from tests.conftest import forget_login
from tests.factories import make_admin, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui_pages import build_world, fetch, is_ported
from tests.test_modern_ui_settings import actions, both, fields, links, same, showing

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, site, monkeypatch, redis_double, onion_redis):
    """`build_world` with registration open, an admin, and the topics, servers, page and log entry the pages show. The
    app is in debug mode, which /dev/tools needs.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    monkeypatch.setattr('app.auth.routes.handle_abandoned_open_instance', lambda: None)
    app.debug, was = True, app.debug
    world = build_world()
    site.registration_mode = 'Open'
    site.tos_url = 'https://test.piefed.local/terms'
    set_setting('enable_instance_chooser', True)
    community, member = world['community'], world['member']
    boss = make_admin(make_user(community.instance, 'boss', local=True, with_keys=True))
    boss.verified = True
    english = Language(code='en', name='English')
    crafts = Topic(name='Crafts', machine_name='crafts', num_communities=1)
    db.session.add_all([english, crafts])
    db.session.flush()
    db.session.add_all([
        Topic(name='Joinery', machine_name='joinery', parent_id=crafts.id, num_communities=1),
        InstanceChooser(domain='far.example', language_id=english.id, data={'name': 'Far away', 'elevator_pitch': '<b>Quiet</b>'}),
        InstanceChooser(domain='shut.example', language_id=english.id, data={'registration_mode': 'Closed'}),
        CmsPage(url='/rules', title='House rules', body='x', body_html='<p>BE <a href="/c/woodworking">KIND</a></p>', show_sidebar=True),
        ModLog(user_id=boss.id, community_id=community.id, type='mod', action='delete_post', reason='OFF TOPIC', link='post/1', link_text='A POST', public=True)])
    db.session.commit()
    yield {**world, 'boss': boss, 'member': member}
    app.debug = was


PAGES = {
    'log in': (None, '/auth/login'), 'register': (None, '/auth/register'), 'check email': (None, '/auth/check_email'),
    'please wait': (None, '/auth/please_wait'), 'validate': (None, '/auth/validation_required'),
    'refused': (None, '/auth/permission_denied'), 'resend': (None, '/auth/resend_email'),
    'forgot': (None, '/auth/reset_password_request'), 'servers': (None, '/auth/instance_chooser'),
    'not trusted': (None, '/auth/not_trustworthy'), 'filters': ('member', '/auth/filter_selection'),
    'topics': ('member', '/auth/choose_topics'), 'app': (None, '/i/app-email-verify'), 'about': (None, '/about'),
    'privacy': (None, '/privacy'), 'written': (None, '/rules'), 'warning': (None, '/content_warning'),
    'keys': (None, '/keyboard_shortcuts'), 'own keys': ('member', '/keyboard_shortcuts'),
    'links': ('member', '/protocol_handler'), 'share': ('member', '/share?url=https%3A%2F%2Fnews.example%2Fa&title=News'),
    'share a community': ('member', '/share?url=https%3A%2F%2Ftest.piefed.local%2Fc%2Fwoodworking&title=Wood'),
    'log': (None, '/modlog'), 'staff log': ('boss', '/modlog'), 'dev': ('boss', '/dev/tools'),
}
# classic's own server search, passwords' eye links and the details window only scripts fill
SERVER_WINDOW = {'', '#'}


@pytest.mark.parametrize('name', PAGES)
def test_every_page_is_modern(app, world, name):
    who, path = PAGES[name]
    response, soup = fetch(app, path, world.get(who))
    assert response.status_code == 200 and is_ported(soup)
    main = soup.find('main', id='m-main')
    assert len(main.find_all('h1')) == 1 and main.h1.get_text(strip=True)
    ids = [tag['id'] for tag in soup.find_all(id=True)]
    assert len(ids) == len(set(ids))
    assert not soup.select('main [onclick], main [data-bs-toggle]')


def content(soup):
    """The page's own content, whichever UI drew it."""
    return soup.find('main', class_='main_pane') or soup.find(class_='col-login') or soup.find(id='outer_container') \
        or soup.find('main', id='m-main')


def named(soup):
    """The names of the page's fields."""
    return {c['name'] for c in content(soup).find_all(['input', 'select', 'textarea'])
            if c.get('name') and c.get('type') != 'submit'} - {'csrf_token'}


def going(soup):
    """Where the page's links go."""
    return {a['href'] for a in content(soup).find_all('a', href=True)} - SERVER_WINDOW


@pytest.mark.parametrize('name', PAGES)
def test_nothing_classic_offers_is_missing(app, world, name):
    who, path = PAGES[name]
    classic, modern = both(app, path, world.get(who))
    assert named(classic) <= named(modern)
    assert going(classic) <= going(modern)


def modern(app, path, user=None):
    """The parsed page, which must answer 200 and be a modern template."""
    response, soup = fetch(app, path, user)
    assert response.status_code == 200 and is_ported(soup)
    return soup


def test_signing_in_needs_no_script(app, world, monkeypatch):
    soup = modern(app, '/auth/login?next=/c/woodworking')
    form = soup.find('main').find('form')
    assert form.get('action') is None and form.find('input', id='password')['type'] == 'password'
    assert 'm-needs-script' in soup.find('button', attrs={'data-reveal': 'password'})['class']
    assert 'm-needs-script' in soup.find(id='passkey_login')['class']
    client = app.test_client()
    forget_login()
    world['member'].set_password('correct horse')
    db.session.commit()
    g.pop('csrf_token', None)   # the page above's, whose session is not this client's
    token = csrf(app, client)
    answer = client.post('/auth/login?next=/c/woodworking', data={'csrf_token': token, 'user_name': 'member', 'password': 'correct horse'})
    assert answer.status_code == 302, BeautifulSoup(answer.get_data(as_text=True), 'html.parser').main.get_text(' ', strip=True)[:300]


def test_a_mistake_is_tied_to_its_field(app, world):
    forget_login()
    client = app.test_client()
    page = BeautifulSoup(client.post('/auth/login', data={'csrf_token': csrf(app, client)}).get_data(as_text=True), 'html.parser')
    assert page.find(class_='m-error-summary')['role'] == 'alert'
    assert page.find(id='user_name')['aria-invalid'] == 'true'


def test_the_other_services_are_offered_when_set_up(app, world, monkeypatch):
    showing(monkeypatch, auth_util, google_oauth='x', mastodon_oauth='x', discord_oauth='x')
    for path in ('/auth/login', '/auth/register'):
        assert {f'/auth/{name}_login' for name in ('google', 'mastodon', 'discord')} <= going(modern(app, path))


def test_the_trap_for_robots_is_kept_from_people(app, world):
    for path in ('/auth/register', '/i/app-email-verify'):
        trap = modern(app, path).find('input', attrs={'name': 'hp_field'})
        assert trap['tabindex'] == '-1' and trap.find_parent(attrs={'aria-hidden': 'true'})['class'] == ['m-visually-hidden']


def test_the_documents_open_beside_the_form(app, world):
    label = modern(app, '/auth/register').find('label', attrs={'for': 'terms'})
    assert [(a['href'], a['target']) for a in label.find_all('a')] == [('https://test.piefed.local/terms', '_blank'), ('/privacy', '_blank')]


def test_an_application_is_asked_its_question(app, world, site):
    site.registration_mode = 'RequireApplication'
    site.application_question = 'Why **here**?'
    db.session.commit()
    soup = modern(app, '/auth/register')
    question = soup.find('textarea', id='question') or soup.find(id='question')
    assert soup.find(id=question['aria-labelledby']).get_text(strip=True)


@pytest.mark.parametrize('chooser, address', [(True, '/auth/instance_chooser'), (False, 'https://redirect.piefed.social')])
def test_closed_registration_points_elsewhere(app, world, site, monkeypatch, chooser, address):
    site.registration_mode = 'Closed'
    db.session.commit()
    set_setting('enable_instance_chooser', chooser)
    soup = modern(app, '/auth/register')
    assert address in going(soup) and not named(soup)


def test_a_paid_domain_lists_its_tiers(app, world, monkeypatch):
    def tiers(form):
        form.tier.choices = [(1, 'Monthly'), (2, 'Yearly')]
        return form
    real = auth_util.render_template
    offer = SimpleNamespace(title='Monthly')
    monkeypatch.setattr(auth_util, 'render_template', lambda name, **given: real(name, **{
        **given, 'form': tiers(given['form']), 'paid_offer': offer, 'tiers': [offer, offer], 'paid_price': '$5'}))
    soup = modern(app, '/auth/register')
    assert [radio['value'] for radio in soup.find('fieldset', id='tier').find_all('input')] == ['1', '2']


@pytest.mark.parametrize('kind', ['image', 'proof'])
def test_the_captcha_comes_with_its_script(app, world, kind):
    set_setting('captcha_enabled', True)
    set_setting('captcha_kind', kind)
    soup = modern(app, '/auth/register')
    assert bool(soup.find(id='registration_captcha')) == (kind == 'image')
    assert bool(soup.find('script', src=lambda src: src and 'captcha_refresh.js' in src)) == (kind == 'image')
    assert bool(soup.find('input', attrs={'name': 'pow_nonce'})) == (kind == 'proof')


def test_the_second_step_of_signing_in(app, world):
    member = world['member']
    secret = UserTotpSecret(user_id=member.id)
    secret.set_secret('A' * 32)
    db.session.add(secret)
    db.session.commit()
    forget_login()
    client = app.test_client()
    with client.session_transaction() as session:
        session['totp_login_user_id'] = member.id
    soup = BeautifulSoup(client.get('/auth/login/totp').get_data(as_text=True), 'html.parser')
    assert is_ported(soup) and named(soup) == {'code', 'trust_device'}


def test_a_new_password_is_set(app, world, monkeypatch):
    monkeypatch.setattr(auth_routes.User, 'verify_reset_password_token', staticmethod(lambda token: world['member']))
    soup = modern(app, '/auth/reset_password/x')
    assert named(soup) == {'password', 'password2'}


def test_the_app_is_given_its_way_back(app, world, monkeypatch):
    showing(monkeypatch, app_signup, sent_to='a@b.example', app_link='myapp://back?x=1', minutes=10)
    assert modern(app, '/i/app-email-verify').find(id='app_return')['href'] == 'myapp://back?x=1'


def test_topics_are_ticked_under_their_parent(app, world):
    tree = modern(app, '/auth/choose_topics', world['member']).find('ul', class_='m-topic-tree')
    assert tree.li.ul.find('span').get_text() == 'Joinery'


def test_the_servers_are_listed_without_scripts(app, world):
    soup = modern(app, '/auth/instance_chooser')
    servers = soup.find(id='search-results')
    assert [h.get_text() for h in servers.find_all('h2')] == ['Far away'] and not servers.find('b')
    assert servers.a['href'] == 'https://far.example/auth/register'
    assert soup.find(id='server-card').name == 'template'


def test_the_privacy_policy_is_classics_word_for_word(app, world):
    classic, new = both(app, '/privacy', None)
    policy = [p.get_text(' ', strip=True) for p in classic.find('main', class_='main_pane').find_all('p')]
    assert policy and policy == [p.get_text(' ', strip=True) for p in new.find('main', id='m-main').find_all('p')]


def test_the_warning_goes_on_to_where_they_were(app, world):
    forget_login()
    response, soup = fetch(app, '/content_warning', headers={'Referer': f"http://{app.config['SERVER_NAME']}/c/woodworking"})
    assert soup.find(id='content_warning_continue')['data-next'].endswith('/c/woodworking')


def test_the_log_is_filtered(app, world):
    soup = modern(app, '/modlog?mod_action=delete_post&user_name=boss', world['boss'])
    assert 'OFF TOPIC' in soup.find('table').get_text()
    assert soup.find('option', value='delete_post').has_attr('selected')
    assert modern(app, '/modlog?mod_action=ban_user').find(class_='m-empty')


def test_only_staff_are_told_who_did_it(app, world):
    assert 'boss' not in modern(app, '/modlog').find('table').get_text()
    assert 'boss' in modern(app, '/modlog', world['boss']).find('table').get_text()


@pytest.mark.parametrize('path, status', [('/no/such/page', 404)])
def test_an_error_is_modern(app, world, path, status):
    response, soup = fetch(app, path)
    assert response.status_code == status and is_ported(soup)


def test_a_question_with_one_form_is_modern(app, world):
    """generic_form.html, through one of the pages that use it, posts what classic's does."""
    path = f"/post/{world['post'].id}/delete"
    classic, new = both(app, path, world['member'])
    assert named(classic) == named(new)


def test_a_summary_names_the_price_and_the_way_to_pay(app, world):
    from app.utils import render_template
    offer = SimpleNamespace(title='Monthly', kind='subscription', interval='month', currency='usd')
    summary = SimpleNamespace(offer=offer, lapsed=SimpleNamespace(reason='inactive', code='OLD'), ends=None, starts=None,
                              price_minor=500, discount=SimpleNamespace(code='TEN', kind='percent', percent=10), off_minor=50,
                              total_minor=450, btc=None, rate=None, move=TierMove())
    seen = {}

    def shown():
        seen['page'] = render_template('payments/summary.html', title='Before you pay', summary=summary,
                                       pay_url='https://pay.example/1', back_url='/donate')
        return seen['page']
    from unittest.mock import patch
    with patch.dict(app.view_functions, {'main.keyboard_shortcuts': shown}):
        soup = modern(app, '/keyboard_shortcuts')
    assert {'https://pay.example/1', '/donate'} <= going(soup)
    assert '4.50' in soup.find('table').get_text() and 'OLD' in soup.find(role='alert').get_text()
