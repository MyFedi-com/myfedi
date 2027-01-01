"""The web server's question about certificates (app/tls_check.py): which names are a yes, and that nothing a visitor's
request goes through changes the answer.
"""
import re
from pathlib import Path

import pytest
import yaml
from cachelib import SimpleCache
from sqlalchemy import event

from app import db
from app.extensions import cache
from app.models import Site, SiteDomain, User
from app.storefront import clear_domain_cache
from app.tls_check import certificate_names
from config import Config
from tests.factories import make_instance, make_user
from tests.test_anoobis import on  # noqa: F401 - the fixture

ASK, NAMES = '/tls-check', '/tls-check/names'
INTERNAL = 'http://web:5000'   # what the web server calls the app: no hosted domain
CALLER = '127.0.0.1'   # the test client's own address
DOC = Path(__file__).resolve().parent.parent / 'docs' / 'hosted-domain-certificates.md'


def add_domain(name, **columns):
    """A hosted domain, committed."""
    row = SiteDomain(domain=name, scheme='http' if name.endswith('.onion') else 'https',
                     **{'federates': False, **columns})
    db.session.add(row)
    db.session.commit()
    clear_domain_cache()
    return row


@pytest.fixture
def hosted(app, site, monkeypatch):
    """The primary domain, two others, one of them international, an onion, and two names no authority certifies. The test
    client may ask. With a cache, as in production: the suite has none."""
    monkeypatch.setitem(app.config, 'TLS_CHECK_CALLERS', CALLER)
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    add_domain(app.config['SERVER_NAME'], federates=True, is_primary=True)
    for name in ('sister.example', 'xn--mnchen-3ya.example', 'abc.onion', 'localhost', '192.0.2.7'):
        add_domain(name)
    yield app
    clear_domain_cache()


def ask(app, name, client=None, **kwargs):
    return (client or app.test_client()).get(ASK, base_url=INTERNAL, query_string={'domain': name}, **kwargs)


@pytest.mark.parametrize('name', [
    'test.piefed.local', 'www.test.piefed.local', 'sister.example', 'www.sister.example', 'SISTER.Example',
    'sister.example.', 'xn--mnchen-3ya.example', 'www.xn--mnchen-3ya.example'])
def test_a_hosted_domain_and_its_www_are_a_yes(hosted, name):
    response = ask(hosted, name)
    assert response.status_code == 200 and response.mimetype == 'text/plain'


@pytest.mark.parametrize('name', [
    'stranger.example', 'alice.sister.example', 'www.www.sister.example', 'example', 'abc.onion', 'www.abc.onion',
    'localhost', 'www.localhost', '192.0.2.7', 'www.192.0.2.7', '::1', 'sister.example:443', 'sister.example/x',
    'x@sister.example', ' sister.example', 'sister.example\n', 'sister.example\x00', 'münchen.example', '.', '..'])
def test_anything_else_is_a_no(hosted, name):
    response = ask(hosted, name)
    assert response.status_code == 404 and response.get_data(as_text=True) == 'Not hosted here\n'


@pytest.mark.parametrize('query', ['', '?domain=', '?name=sister.example'])
def test_a_question_without_a_domain_is_malformed(hosted, query):
    assert hosted.test_client().get(ASK + query, base_url=INTERNAL).status_code == 400


def test_the_list_is_every_name_that_is_a_yes(hosted):
    response = hosted.test_client().get(NAMES, base_url=INTERNAL)
    assert response.status_code == 200 and response.mimetype == 'text/plain'
    listed = response.get_data(as_text=True).splitlines()
    assert listed == ['test.piefed.local', 'www.test.piefed.local', 'sister.example', 'www.sister.example',
                      'xn--mnchen-3ya.example', 'www.xn--mnchen-3ya.example']
    assert [ask(hosted, name).status_code for name in listed] == [200] * len(listed)


def test_a_www_domain_hosted_itself_is_listed_once(hosted):
    add_domain('www.sister.example')
    assert certificate_names().count('www.sister.example') == 1


@pytest.mark.parametrize('forwarded', ['203.0.113.5', '', '203.0.113.5, 10.0.0.1'])
@pytest.mark.parametrize('path', [f'{ASK}?domain=sister.example', ASK, NAMES])
@pytest.mark.parametrize('base', [INTERNAL, 'https://sister.example'])
def test_a_request_through_a_proxy_learns_nothing(hosted, forwarded, path, base):
    response = hosted.test_client().get(path, base_url=base, headers={'X-Forwarded-For': forwarded})
    assert response.status_code == 404 and response.get_data(as_text=True) == 'Not found\n'


@pytest.mark.parametrize('callers', [None, '', ' ', ',', '10.89.0.2', '127.0.0.0/8', 'localhost', '127.0.0.1 10.89.0.2'])
@pytest.mark.parametrize('path', [f'{ASK}?domain=sister.example', ASK, NAMES])
def test_an_address_that_is_not_named_learns_nothing(hosted, monkeypatch, callers, path):
    monkeypatch.setitem(hosted.config, 'TLS_CHECK_CALLERS', callers)
    response = hosted.test_client().get(path, base_url=INTERNAL)
    assert response.status_code == 404 and response.get_data(as_text=True) == 'Not found\n'


@pytest.mark.parametrize('peer', ['10.89.0.2', '10.89.0.9', '::ffff:10.89.0.2', 'fd00::2'])
def test_every_address_named_may_ask(hosted, monkeypatch, peer):
    monkeypatch.setitem(hosted.config, 'TLS_CHECK_CALLERS', '10.89.0.2, nonsense,10.89.0.9 ,fd00::2')
    assert ask(hosted, 'sister.example', environ_base={'REMOTE_ADDR': peer}).status_code == 200
    assert hosted.test_client().get(NAMES, base_url=INTERNAL, environ_base={'REMOTE_ADDR': peer}).status_code == 200


@pytest.mark.parametrize('peer', ['10.89.0.1', '', 'unix:', None])
def test_a_peer_that_is_another_or_no_address_may_not(hosted, monkeypatch, peer):
    monkeypatch.setitem(hosted.config, 'TLS_CHECK_CALLERS', '10.89.0.2,nonsense')
    assert ask(hosted, 'sister.example', environ_overrides={'REMOTE_ADDR': peer}).status_code == 404


def test_without_the_recorded_peer_nobody_may_ask(hosted, monkeypatch):
    monkeypatch.setattr('app.tls_check.PROXY_FIX_ORIG', 'absent')
    assert ask(hosted, 'sister.example').status_code == 404


def test_nobody_may_ask_by_default():
    assert Config.TLS_CHECK_CALLERS == ''


def test_the_compose_file_opens_the_app_to_its_own_machine_only():
    compose = yaml.safe_load((DOC.parent.parent / 'compose.yaml').read_text())
    assert compose['services']['web']['ports'] == ['127.0.0.1:8030:5000']


def test_a_domain_added_or_removed_changes_the_answer_at_once(hosted):
    assert ask(hosted, 'late.example').status_code == 404
    row = SiteDomain(domain='late.example', scheme='https', federates=False)
    db.session.add(row)
    db.session.commit()
    assert ask(hosted, 'late.example').status_code == 200
    db.session.delete(row)
    db.session.commit()
    assert ask(hosted, 'late.example').status_code == 404


def assert_answers_as_ever(app, client=None):
    """Both addresses answer as they do with every gate off: never a redirect, no cookie, nothing kept."""
    for response, status in ((ask(app, 'sister.example', client), 200), (ask(app, 'stranger.example', client), 404),
                             ((client or app.test_client()).get(NAMES, base_url=INTERNAL), 200)):
        assert response.status_code == status
        assert response.headers['Cache-Control'] == 'no-store' and 'Set-Cookie' not in response.headers


def test_a_private_instance_still_answers(hosted):
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    assert_answers_as_ever(hosted)


def test_the_bot_challenge_does_not_ask(hosted, on):  # noqa: F811
    assert_answers_as_ever(hosted)


def test_secure_mode_asks_for_no_signature(hosted, monkeypatch):
    monkeypatch.setattr('app.request_hooks.signed_fetch_refusal', lambda: pytest.fail('asked for a signature'))
    assert_answers_as_ever(hosted)


def test_a_signed_in_member_who_has_lapsed_gets_the_same(hosted, monkeypatch):
    monkeypatch.setattr(User, 'access_has_lapsed', lambda self: True)
    member = make_user(make_instance('here.example'), 'lapsed', local=True)
    db.session.commit()
    client = hosted.test_client()
    with client.session_transaction(base_url=INTERNAL) as session:
        session['_user_id'], session['_fresh'] = str(member.id), False   # as a remembered login's is
    assert_answers_as_ever(hosted, client)


def test_a_head_request_and_a_referer_change_nothing(hosted):
    response = hosted.test_client().head(f'{ASK}?domain=sister.example', base_url=INTERNAL)
    assert response.status_code == 200 and response.get_data() == b''
    response = ask(hosted, 'sister.example', headers={'Referer': 'https://elsewhere.example/'})
    assert response.status_code == 200 and 'Set-Cookie' not in response.headers


def test_a_second_question_makes_no_query(hosted):
    ask(hosted, 'sister.example')
    statements = []

    def note(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(db.engine, 'before_cursor_execute', note)
    try:
        assert ask(hosted, 'www.sister.example').status_code == 200
    finally:
        event.remove(db.engine, 'before_cursor_execute', note)
    assert statements == []


def test_the_documented_configuration_asks_these_addresses(app):
    """Each address the page gives the web server is a route, and its own listener hides that it is a proxy."""
    text = DOC.read_text()
    routes = {rule.rule for rule in app.url_map.iter_rules() if rule.endpoint.startswith('tls_check.')}
    assert set(re.findall(r'https?://[a-z0-9.]+:\d+(/[a-z/-]+)', text)) == routes == {ASK, NAMES}
    assert 'header_up -X-Forwarded-For' in text and "TLS_CHECK_CALLERS='" in text
