"""The registration check an admin picks: the image captcha (the default) or a proof-of-work, for people who can neither
read nor hear a captcha.

The proof is the onion forms' (app/onion_guard.py): the browser solves a puzzle in the background
(app/static/js/onion_pow.js), or, without JavaScript, waits 15 seconds on the wait step. On clearnet it is bound to a
`proof_sid` the registration page mints in the session, and spent in the main Redis. Clearnet login never asks for it,
and the app API always gives the image: an app cannot solve a form's puzzle.
"""
import importlib.util
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import text

from app import db
from app.models import Site, SiteDomain
from app.utils import captcha_kind, registration_check, set_setting
from tests.conftest import forget_login
from tests.factories import make_instance, make_user
from tests.test_onion_pow import PASSWORD, T0, challenge, clock, refused, register_data, solve, value, \
    wait_token_from  # noqa: F401 (clock is a fixture)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def web(app, site, monkeypatch, redis_double, onion_redis):
    """Open clearnet registration with the proof picked at difficulty 8, and the registration itself stubbed. Gives the
    client, the forms registered, the main Redis and the onion store. The check for an abandoned open instance is
    stubbed too: it is not under test.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    monkeypatch.setattr('app.auth.routes.handle_abandoned_open_instance', lambda: None)
    site.registration_mode = 'Open'
    site.private_instance = False
    site.tos_url = None
    db.session.commit()
    set_setting('captcha_enabled', True)
    set_setting('captcha_kind', 'proof')
    set_setting('onion_pow_difficulty', 8)
    registered = []
    monkeypatch.setattr('app.auth.routes.process_registration_form',
                        lambda form: registered.append(form) or 'registered')
    forget_login()
    return app.test_client(), registered, redis_double, onion_redis


def page(client, path='/auth/register'):
    response = client.get(path)
    assert response.status_code == 200
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


def post(client, **data):
    return client.post('/auth/register', data=data)


@pytest.mark.parametrize('enabled, kind, check', [
    (True, None, 'image'), (True, 'image', 'image'), (True, 'proof', 'proof'), (True, 'riddle', 'image'),
    (False, 'proof', None), (False, 'image', None)])
def test_the_check_registration_asks_for(app, site, enabled, kind, check):
    set_setting('captcha_enabled', enabled)
    set_setting('captcha_kind', kind)
    assert registration_check() == check
    assert captcha_kind() == (kind if kind in ('image', 'proof') else 'image')


def test_the_page_asks_for_the_proof_not_the_image(web):
    client, *_ = web
    soup = page(client)
    assert soup.find(id='registration_captcha') is None and soup.find('input', attrs={'name': 'captcha'}) is None
    assert 'captcha-image' not in str(soup)
    proof = challenge(soup)
    assert proof.token and proof.bits == 8 and len(proof.salt) == 32
    assert soup.find('noscript').find('a')['href'] == '/auth/onion_wait?form=register'
    assert any('js/onion_pow.js' in script['src'] for script in soup.find_all('script', src=True))
    with client.session_transaction() as stored:
        assert len(stored['proof_sid']) == 32 and 'onion_sid' not in stored


def test_a_solved_proof_registers_once(web):
    client, registered, redis, onion = web
    proof = challenge(page(client))
    response = post(client, **register_data(proof.csrf, pow_token=proof.token, pow_nonce=solve(proof.salt, 8)))
    assert response.get_data(as_text=True) == 'registered' and len(registered) == 1
    assert [key for key in redis.keys('*') if key.startswith('onion_pow_used:')] == [f'onion_pow_used:{proof.salt}']
    assert onion.keys('*') == []   # clearnet's proofs are in the main Redis, not the onion store
    again = post(client, **register_data(value(page(client), 'csrf_token'), pow_token=proof.token,
                                         pow_nonce=solve(proof.salt, 8)))
    assert refused(again) and len(registered) == 1


def test_no_proof_or_a_wrong_one_is_refused_before_the_form_is_checked(web, monkeypatch):
    client, registered, *_ = web
    monkeypatch.setattr('app.auth.forms.RegistrationForm.validate_real_email',
                        lambda self, field: pytest.fail('email looked up'))
    proof = challenge(page(client))
    assert refused(post(client, **register_data(proof.csrf)))
    assert refused(post(client, **register_data(proof.csrf, pow_token=proof.token, pow_nonce='zz-')))
    assert registered == []


def test_a_refused_proof_offers_the_wait_step_openly(web):
    client, *_ = web
    proof = challenge(page(client))
    soup = BeautifulSoup(post(client, **register_data(proof.csrf)).get_data(as_text=True), 'html.parser')
    link = soup.find('a', href='/auth/onion_wait?form=register')
    assert link is not None and link.find_parent('noscript') is None


def test_a_proof_from_another_browser_is_refused(web, app):
    client, registered, *_ = web
    proof = challenge(page(client))
    other = app.test_client()
    other_page = page(other)
    response = post(other, **register_data(value(other_page, 'csrf_token'), pow_token=proof.token,
                                           pow_nonce=solve(proof.salt, 8)))
    assert refused(response) and registered == []


def test_a_proof_without_the_session_that_asked_for_it_is_refused(web, app):
    client, registered, *_ = web
    proof = challenge(page(client))
    client.delete_cookie(app.config['SESSION_COOKIE_NAME'], domain=app.config['SERVER_NAME'])
    assert client.get_cookie(app.config['SESSION_COOKIE_NAME'], domain=app.config['SERVER_NAME']) is None
    response = post(client, **register_data(proof.csrf, pow_token=proof.token, pow_nonce=solve(proof.salt, 8)))
    assert refused(response) and registered == []


def test_without_javascript_the_wait_step_does_instead(web, clock):  # noqa: F811 (the fixture)
    client, registered, redis, onion = web
    seconds, url = wait_token_from(page(client, '/auth/onion_wait?form=register'))
    assert seconds == 15 and url.startswith('/auth/register?wait_token=')
    soup = page(client, url)
    token = value(soup, 'wait_token')
    assert token
    data = register_data(value(soup, 'csrf_token'), wait_token=token)
    assert refused(post(client, **data)) and registered == []   # too early
    clock.t = T0 + 15
    assert post(client, **data).get_data(as_text=True) == 'registered'
    assert any(key.startswith('onion_wait_used:') for key in redis.keys('*')) and onion.keys('*') == []


def test_the_wait_step_is_only_for_a_form_that_asks(web):
    client, *_ = web
    assert client.get('/auth/onion_wait?form=login').status_code == 404       # clearnet login asks nothing
    assert client.get('/auth/onion_wait?form=elsewhere').status_code == 404   # which is any other form
    set_setting('captcha_kind', 'image')
    assert client.get('/auth/onion_wait?form=register').status_code == 404


def test_login_on_clearnet_is_never_asked(web, app):
    client, _registered, redis, _onion = web
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'founder', local=True)
    user = make_user(local, 'alice', local=True)
    user.verified = True
    user.set_password(PASSWORD)
    db.session.commit()
    soup = page(client, '/auth/login')
    assert soup.find('input', attrs={'name': 'pow_nonce'}) is None and 'onion_pow' not in str(soup)
    response = client.post('/auth/login', data={'user_name': 'alice', 'password': PASSWORD, 'timezone': 'UTC',
                                                'submit': 'Log In', 'csrf_token': value(soup, 'csrf_token')})
    assert response.status_code == 302
    with client.session_transaction() as stored:
        assert str(stored['_user_id']) == str(user.id) and 'proof_sid' not in stored


def test_the_image_is_still_the_default(web):
    client, *_ = web
    set_setting('captcha_kind', None)
    soup = page(client)
    assert soup.find(id='registration_captcha') is not None and soup.find(id='captcha-image') is not None
    assert soup.find('input', attrs={'name': 'pow_nonce'}) is None
    with client.session_transaction() as stored:
        assert 'proof_sid' not in stored


def test_with_the_check_off_nothing_is_asked(web):
    client, registered, *_ = web
    set_setting('captcha_enabled', False)
    soup = page(client)
    assert soup.find(id='registration_captcha') is None and soup.find('input', attrs={'name': 'pow_nonce'}) is None
    assert post(client, **register_data(value(soup, 'csrf_token'))).get_data(as_text=True) == 'registered'


def test_the_app_api_is_given_the_image_either_way(web, app, monkeypatch):
    client, *_ = web
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    body = client.get('/api/alpha/user/get_captcha').get_json()['ok']
    assert set(body) == {'png', 'wav', 'uuid'}


def test_misc_offers_the_choice_under_the_captcha_switch(app):
    from app.admin.forms import SiteMiscForm
    with app.test_request_context():
        field = SiteMiscForm(meta={'csrf': False}).captcha_kind
        assert [choice.value for choice in field.choices] == ['image', 'proof']
        assert str(field.label.text) == 'Registration check'
    misc = (ROOT / 'app' / 'templates' / 'admin' / 'misc.html').read_text()
    assert '{{ f(form.captcha_enabled) }}\n            {{ f(form.captcha_kind) }}' in misc


def test_misc_saves_the_choice(app, db_session):
    from unittest.mock import patch
    from tests.test_admin_routes_entry import _language, _seed, _settings_admin, _valid_misc_payload, csrf, login
    instance, _ordinary = _seed()
    admin = _settings_admin(instance)
    language = _language()
    client = app.test_client()
    login(client, admin)
    data = _valid_misc_payload(language)
    data.update({'submit': 'Save', 'csrf_token': csrf(app, client), 'captcha_kind': 'proof'})
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data=data)
    db.session.expire_all()
    assert captcha_kind() == 'proof'


def test_a_sister_domain_inherits_the_choice(app, site):
    from app.storefront import clear_domain_cache
    db.session.add(SiteDomain(domain='sister.example', scheme='https'))
    db.session.commit()
    clear_domain_cache()
    set_setting('captcha_kind', 'proof')
    sister = SiteDomain.query.filter_by(domain='sister.example').one().config()
    db.session.commit()
    assert sister.captcha_kind is None   # NULL: the default domain's
    with app.test_request_context('/', base_url='https://sister.example'):
        assert captcha_kind() == 'proof'
    clear_domain_cache()


def test_the_migration_gives_the_default_domain_the_image(app, db_session, monkeypatch):
    """The column's DDL is recorded, not run: the test database already has the column. The UPDATE runs for real."""
    path = ROOT / 'migrations' / 'versions' / 'd5e8b3f1a7c4_domain_config_captcha_kind.py'
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ('d5e8b3f1a7c4', 'b7d2e4a6c813')
    db.session.add(SiteDomain(domain='sister.example', scheme='https'))
    db.session.commit()
    SiteDomain.query.filter_by(domain='sister.example').one().config()
    db.session.commit()
    db.session.execute(text('UPDATE domain_config SET captcha_kind = NULL'))
    connection = db.session.connection()
    ddl = []
    monkeypatch.setattr(migration.op, 'add_column', lambda table, column: ddl.append(('add', table, column)),
                        raising=False)
    monkeypatch.setattr(migration.op, 'drop_column', lambda table, name: ddl.append(('drop', table, name)),
                        raising=False)
    monkeypatch.setattr(migration.op, 'get_bind', lambda: connection, raising=False)
    migration.upgrade()
    (kind, table, column), = ddl
    assert (kind, table, column.name, column.type.length, column.nullable) == ('add', 'domain_config', 'captcha_kind',
                                                                              20, True)
    kinds = connection.execute(text('SELECT site_domain_id IS NULL, captcha_kind FROM domain_config')).all()
    assert sorted(kinds) == [(False, None), (True, 'image')]   # the default domain's 'image'; a sister inherits it
    migration.downgrade()
    assert ddl[1] == ('drop', 'domain_config', 'captcha_kind')
    db.session.rollback()


def test_every_domain_config_column_migration_is_undone_and_redone_by_the_schema_history_step():
    """Older migrations' tests undo and redo domain_config through tests/schema_history.py; a column migration it leaves
    out is missing for every test after them.
    """
    from tests.schema_history import DomainConfigMigrations
    step = DomainConfigMigrations()
    covered = {Path(migration.__file__).name for migration in
               (step.table, step.settings, step.registration, *step.later)}
    adding = {path.name for path in (ROOT / 'migrations' / 'versions').glob('*.py')
              if "add_column('domain_config'" in path.read_text() or "create_table('domain_config'" in path.read_text()}
    assert adding <= covered, adding - covered


def test_the_image_comes_with_a_new_code_button_the_script_shows(web):
    client, *_ = web
    set_setting('captcha_kind', 'image')
    soup = page(client)
    button = soup.find('button', id='captcha-refresh-button')
    assert button.has_attr('hidden') and button.get_text(strip=True) == 'New code'
    assert button['data-url'] == '/auth/captcha' and button['data-done'] and button['data-failed']
    assert soup.find(id='captcha-status')['aria-live'] == 'polite'
    assert any('js/captcha_refresh.js' in script['src'] for script in soup.find_all('script', src=True))


def test_a_new_code_is_answered_like_the_first(web):
    client, *_ = web
    set_setting('captcha_kind', 'image')
    response = client.get('/auth/captcha')
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
    body = response.get_json()
    assert set(body) == {'uuid', 'image', 'audio'} and len(body['uuid']) == 24
    assert body['image'].startswith('data:image/jpeg;base64,') and body['audio'].startswith('data:audio/wav;base64,')
    from app.utils import captcha_store, decode_captcha
    code = captcha_store().get('captcha_' + body['uuid'])
    with app_request(client):
        assert decode_captcha(body['uuid'], code)


def app_request(client):
    return client.application.test_request_context('/')


@pytest.mark.parametrize('kind, enabled', [('proof', True), ('image', False)])
def test_no_new_code_where_no_image_is_asked(web, kind, enabled):
    client, *_ = web
    set_setting('captcha_kind', kind)
    set_setting('captcha_enabled', enabled)
    assert client.get('/auth/captcha').status_code == 404


def test_no_new_code_for_someone_logged_in(web):
    client, *_ = web
    set_setting('captcha_kind', 'image')
    local = make_instance('test.piefed.local', software='piefed')
    user = make_user(local, 'already', local=True)
    with client.session_transaction() as stored:
        stored['_user_id'] = str(user.id)
        stored['_fresh'] = True
    assert client.get('/auth/captcha').status_code == 404
