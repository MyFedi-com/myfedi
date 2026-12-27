"""The settings pages in the modern UI: every tab is a modern page in the same full-width frame, and each offers every
action and every field classic's does, in every state it can be in."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

import app.oauth_server.routes as oauth_routes
import app.payments.routes as payments_routes
import app.user.connections as connections_routes
import app.user.favourite_emoji as emoji_routes
import app.user.referrals as referrals_routes
import app.user.routes as user_routes
from app import db
from app.connections import SERVICES
from app.models import (CommunityBlock, CommunityFlair, CommunityFlairBlock, Domain, DomainBlock, Filter, InstanceBlock, Passkey,
                        UserBlock, UserTotpSecret, UserTrustedDevice)
from tests.conftest import forget_login
from tests.factories import make_community, make_instance, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui import configure
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')
WHEN = datetime(2026, 11, 30, 9, 12)
SETTINGS = '/user/settings'
# Each page, and the settings tab it is under
PAGES = {
    SETTINGS: 'Settings', '/u/{link}/profile': 'Profile', f'{SETTINGS}/filters': 'Blocks & Filters',
    f'{SETTINGS}/filters/add': 'Blocks & Filters', f'{SETTINGS}/block/user': 'Blocks & Filters',
    f'{SETTINGS}/block/community': 'Blocks & Filters', f'{SETTINGS}/block/domain': 'Blocks & Filters',
    f'{SETTINGS}/block/instance': 'Blocks & Filters', f'{SETTINGS}/sidebar': 'Sidebar',
    f'{SETTINGS}/communities': 'Your communities', f'{SETTINGS}/import_export': 'Import & Export',
    f'{SETTINGS}/aliases': 'Account aliases', '/user/passkeys': 'Security', '/user/totp/setup': 'Security',
    f'{SETTINGS}/apps': 'Authorised apps', f'{SETTINGS}/subscription': None, f'{SETTINGS}/connections': None,
    f'{SETTINGS}/emoji': 'Favourite emoji', f'{SETTINGS}/feedback': 'Feedback', '/user/connect_oauth': 'Connect OAuth',
}


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`build_world`, with the forms' tokens rendered."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # classic's forms render their own token
    return build_world()


def actions(soup) -> set:
    """What the page can do: each form's address with each button's and hidden field's name and value, and each address
    classic's scripts post to. Where to come back to (`redirect`) and the token are left out."""
    found = set()
    main = soup.find('main', class_='main_pane') or soup.find('main', id='m-main')
    for form in main.find_all('form'):
        address = urlsplit(form.get('action') or '').path
        if address in ('/user/connect_oauth', SETTINGS + '/emoji'):
            address = ''
        hidden = tuple(sorted((i['name'], i.get('value') or '') for i in form.find_all('input', type='hidden')
                              if i['name'] != 'csrf_token'))
        found.add((address, hidden))
        found |= {(address, b['name'], b.get('value') or '', b.has_attr('disabled'))
                  for b in form.select('button, input[type=submit]') if b.get('name') and b.get('value')}
    found |= {(urlsplit(a.get('data-url') or a['hx-post']).path, ()) for a in main.select('a[data-url], a[hx-post]')}
    return found


def fields(soup) -> set:
    """The names of the page's fields."""
    main = soup.find('main', class_='main_pane') or soup.find('main', id='m-main')
    return {c['name'] for c in main.find_all(['input', 'select', 'textarea'])
            if c.get('name') and c.get('type') != 'submit'} - {'csrf_token'}


def links(soup) -> set:
    """Where the page's own links go, without its navigation."""
    main = soup.find('main', class_='main_pane') or soup.find('main', id='m-main')
    skip = main.find_all('nav') + main.find_all(class_='d-md-block')
    return {a['href'] for a in main.find_all('a', href=True)
            if a['href'] != '#' and not any(a in nav.descendants for nav in skip)}


def both(app, path, user):
    """(classic, modern) parsed pages at `path` for `user`, who must be let in by both."""
    configure(default_ui='classic', offer_modern_ui=True)
    response, classic = fetch(app, path, user)
    assert response.status_code == 200
    configure(default_ui='modern')
    response, modern = fetch(app, path, user)
    assert response.status_code == 200 and is_ported(modern)
    return classic, modern


def same(classic, modern):
    """Fail unless the modern page has classic's actions and fields, and at least its links."""
    assert actions(classic) == actions(modern)
    assert fields(classic) == fields(modern)
    assert links(classic) <= links(modern)


def showing(monkeypatch, module, **changes):
    """The module's pages, with `changes` in what they are given: states that take a service's answer to reach."""
    real = module.render_template
    monkeypatch.setattr(module, 'render_template', lambda name, **given: real(name, **{**given, **changes}))


class TestEveryTab:
    """What holds for every tab of the settings."""
    @pytest.mark.parametrize('path', PAGES)
    def test_it_is_in_the_shared_full_width_frame(self, app, world, path):
        response, soup = fetch(app, path.format(link=world['member'].link()), world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert 'm-column-full' in soup.find('h1').parent['class'] and len(soup.find_all('h1')) == 1
        assert soup.find('h1').get_text(strip=True)
        assert soup.find(class_='m-settings-sections').find('section', recursive=False)
        current = soup.find('nav', attrs={'aria-label': 'Settings pages'}).find_all('a', attrs={'aria-current': 'page'})
        assert [a.get_text() for a in current] == ([PAGES[path]] if PAGES[path] else [])
        ids = [tag['id'] for tag in soup.find_all(id=True) if tag['id'] != 'submit']   # the profile's three WTForms
        assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]

    def test_every_tab_in_the_navigation_is_modern(self, app, world):
        _response, soup = fetch(app, SETTINGS, world['member'])
        for tab in soup.find('nav', attrs={'aria-label': 'Settings pages'}).find_all('a'):
            _response, page = fetch(app, tab['href'], world['member'])
            assert is_ported(page) and page.find(class_='m-column-full'), tab['href']

    @pytest.mark.parametrize('path', [p for p in PAGES if p not in (
        SETTINGS, '/u/{link}/profile', f'{SETTINGS}/import_export', '/user/passkeys')])   # each has tests of its own
    def test_it_offers_all_that_classic_does(self, app, world, path):
        same(*both(app, path, world['member']))

    def test_importing_and_exporting_are_forms_of_their_own(self, app, world):
        _response, soup = fetch(app, f'{SETTINGS}/import_export', world['member'])
        importing, exporting = soup.find('section', id='import').form, soup.find('section', id='export').form
        assert importing['enctype'] == 'multipart/form-data' and importing.find('input', attrs={'name': 'import_file'})
        assert importing.find('button')['name'] == 'submit' and exporting.find('button')['name'] == 'export_settings'

    def test_exporting_answers_the_file(self, app, world):
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        response = client.post(f'{SETTINGS}/import_export', data={'csrf_token': token, 'export_settings': 'Export'})
        assert response.status_code == 200 and 'attachment' in response.headers['Content-Disposition']


class TestBlocksAndFilters:
    """The tab of blocked people, communities, flairs, sites and servers, and of keyword filters."""
    @pytest.fixture
    def blocking(self, world):
        """One of everything a member can block or filter."""
        member = world['member']
        other = make_user(make_instance('peer.example'), 'pest')
        community = make_community('noise')
        domain = Domain(name='spam.example')
        flair = CommunityFlair(community_id=world['community'].id, flair='Rant')
        word = Filter(title='No sport', keywords='football\nrugby', user_id=member.id, hide_type=1, expire_after=WHEN.date())
        faint = Filter(title='Less news', keywords='news', user_id=member.id, hide_type=0)
        db.session.add_all([domain, flair, word, faint])
        db.session.flush()
        db.session.add_all([
            UserBlock(blocker_id=member.id, blocked_id=other.id),
            CommunityBlock(user_id=member.id, community_id=community.id),
            DomainBlock(user_id=member.id, domain_id=domain.id),
            InstanceBlock(user_id=member.id, instance_id=other.instance_id),
            CommunityFlairBlock(user_id=member.id, community_id=world['community'].id, community_flair_id=flair.id)])
        db.session.commit()
        return SimpleNamespace(word=word, domain=domain)

    def test_it_offers_all_that_classic_does(self, app, world, blocking):
        classic, modern = both(app, f'{SETTINGS}/filters', world['member'])
        assert actions(classic) == actions(modern) and fields(classic) == fields(modern)
        assert len([a for a in actions(modern) if a[0].endswith('/unblock')]) == 5
        assert 'Invisible' in modern.find(id='keywords-filters').get_text()
        assert 'Semi-transparent' in modern.find(id='keywords-filters').get_text()

    def test_every_unblock_asks_first_and_comes_back_here_without_scripts(self, app, world, blocking):
        client = app.test_client()
        forget_login()
        login(client, world['member'])
        token = csrf(app, client)   # before any page is fetched: a page leaves its own token on this context's g
        _response, soup = fetch(app, f'{SETTINGS}/filters', world['member'])
        forms = [form for form in soup.find_all('form') if '/unblock' in (form.get('action') or '')]
        assert len(forms) == 5 and all(form.find_parent('details', class_='m-confirm') for form in forms)
        for form in forms:
            forget_login()
            response = client.post(form['action'], data={'csrf_token': token})
            assert (response.status_code, response.location) == (302, f'{SETTINGS}/filters'), form['action']
        _response, soup = fetch(app, f'{SETTINGS}/filters', world['member'])
        assert not [form for form in soup.find_all('form') if '/unblock' in (form.get('action') or '')]

    def test_editing_a_filter(self, app, world, blocking):
        classic, modern = both(app, f'{SETTINGS}/filters/{blocking.word.id}/edit', world['member'])
        same(classic, modern)
        assert modern.find('h1').get_text() == 'Filter No sport'
        assert modern.find('input', attrs={'name': 'hide_type', 'checked': True})['value'] == '1'

    def test_a_refused_filter_says_why(self, app, world):
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        answer = client.post(f'{SETTINGS}/filters/add', data={'csrf_token': token, 'hide_type': '9'}).get_data(as_text=True)
        assert 'm-error-summary' in answer and 'id="hide_type-errors"' in answer


class TestSecurity:
    """Passkeys and two-factor authentication."""
    def test_it_offers_all_that_classic_does(self, app, world):
        member = world['member']
        secret = UserTotpSecret(user_id=member.id, created_at=WHEN, last_used_at=WHEN)
        secret.set_secret('JBSWY3DPEHPK3PXP')
        db.session.add_all([
            secret, Passkey(user_id=member.id, passkey_id='x', device='Phone', used=WHEN, counter=3),
            Passkey(user_id=member.id, passkey_id='y', device='', used=None),
            UserTrustedDevice(user_id=member.id, created_at=WHEN, last_used_at=WHEN, expires_at=WHEN + timedelta(30),
                              user_agent='Firefox')])
        db.session.commit()
        classic, modern = both(app, '/user/passkeys', member)
        assert actions(classic) == actions(modern) - {('', ())} and links(classic) <= links(modern)
        same(*both(app, f'/user/totp/delete/{secret.id}', member))

    def test_adding_a_passkey_is_shown_by_its_script(self, app, world):
        _response, soup = fetch(app, '/user/passkeys', world['member'])
        form = soup.find('form', id='add_passkey')
        assert form.has_attr('hidden') and form['data-options'] == '/user/passkeys/registration/options'
        assert form['data-verify'] == '/user/passkeys/registration/verification'
        sources = [s['src'] for s in soup.find_all('script', src=True)]
        assert [s for s in sources if 'simplewebauthn14' in s] and [s for s in sources if 'passkey_add.js' in s]


class TestAppsAndCodes:
    """Authorised apps, app passwords, aliases, sign-in services and favourite emoji."""
    def test_apps(self, app, world, monkeypatch):
        client = SimpleNamespace(id=7, name='Tusky', website='https://tusky.example')
        plain = SimpleNamespace(id=8, name='AntennaPod', website=None)
        showing(monkeypatch, oauth_routes, apps=[
            SimpleNamespace(app=client, scopes={'read', 'write'}, since=WHEN, last_used=WHEN),
            SimpleNamespace(app=plain, scopes={'read'}, since=WHEN, last_used=None)])
        classic, modern = both(app, f'{SETTINGS}/apps', world['member'])
        same(classic, modern)
        assert [t['datetime'] for t in modern.find('section', id='apps').find_all('time')] == ['2026-11-30'] * 3

    def test_a_new_app_password_is_shown_once(self, app, world):
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        response = client.post(f'{SETTINGS}/apps/passwords', data={'csrf_token': token, 'name': 'My phone'})
        page = response.get_data(as_text=True)
        assert response.headers['Cache-Control'] == 'no-store' and 'm-notice-success' in page and 'My phone' in page

    def test_aliases(self, app, world, monkeypatch):
        showing(monkeypatch, user_routes, aliases=['https://old.example/@ana'])
        same(*both(app, f'{SETTINGS}/aliases', world['member']))

    def test_signing_in_with_other_services(self, app, world, monkeypatch):
        everything = dict.fromkeys(('google', 'mastodon', 'discord'), True)
        for connected in (everything, dict.fromkeys(everything, False)):
            with monkeypatch.context() as patched:
                showing(patched, user_routes, oauth_providers=everything, oauth_connections=connected)
                same(*both(app, '/user/connect_oauth', world['member']))

    def test_emoji(self, app, world, monkeypatch):
        a, b, c = (SimpleNamespace(id=n, token=f':e{n}:', url=f'/static/{n}.png', instance_id=1) for n in (1, 2, 3))
        for most in (20, 2):
            with monkeypatch.context() as patched:
                showing(patched, emoji_routes, favourites=[a, b], favourite_ids={1, 2}, results=[a, c], query='e', most=most)
                classic, modern = both(app, f'{SETTINGS}/emoji?q=e', world['member'])
                same(classic, modern)
                assert ('Favourites full' in modern.get_text()) == (most == 2)
        with monkeypatch.context() as patched:
            showing(patched, emoji_routes, query='zz', results=[])
            assert 'No emoji match' in both(app, f'{SETTINGS}/emoji?q=zz', world['member'])[1].get_text()


class TestReferrals:
    """The referrals tab, for the member's own code and for codes they were given."""
    OWN = {'own': True, 'link': 'https://a.example/register?code=X', 'qr_svg': '<svg></svg>', 'domain': 'a.example', 'uses': 1,
           'lifetime': 2, 'per_code': 5, 'per_user': 9, 'code_left': 4, 'lifetime_left': None, 'paying': 1, 'paying_goal': 3,
           'free_until': WHEN, 'exempt': False, 'charges': False, 'gives': None, 'assigned': []}
    ROW = SimpleNamespace(id=4, code='GIFT', max_uses=3, expires_at=WHEN)
    ITEM = {'row': ROW, 'gives': 'a month', 'usable': True, 'uses': 1, 'link': 'https://a.example/r', 'qr_svg': '<svg></svg>',
            'deletable': True}

    @pytest.mark.parametrize('changes, words', [
        ({}, 'Signups left in total: unlimited'), ({'link': None}, 'Generate referral code'),
        ({'exempt': True}, 'Admins have no limit'), ({'charges': True, 'gives': 'a month'}, 'gives them a month'),
        ({'charges': True}, 'nothing to give'),
        ({'own': False, 'assigned': [ITEM]}, 'It gives a month'),
        ({'own': False, 'assigned': [{**ITEM, 'link': None, 'usable': False, 'deletable': False}]}, 'cannot be used at the moment'),
    ])
    def test_every_state(self, app, world, monkeypatch, changes, words):
        monkeypatch.setattr(referrals_routes, 'referral_page_available', lambda user: True)
        showing(monkeypatch, referrals_routes, **{**self.OWN, **changes})
        classic, modern = both(app, f'{SETTINGS}/referrals', world['member'])
        same(classic, modern)
        assert words in modern.get_text() and words in classic.get_text()


class TestSubscription:
    """The subscription tab, for each kind and state of subscription."""
    def subscription(self, **changes):
        """A subscription as the page's route gives it; `changes` replaces any of it."""
        return SimpleNamespace(**{'id': 3, 'offer_id': 1, 'provider_kind': 'stripe', 'ends_at': None, 'current_period_end': None,
                                  'renews_at': None, **changes})

    @pytest.mark.parametrize('changes, words', [
        ({'provider_kind': 'complimentary'}, 'Complimentary'), ({'provider_kind': 'reward', 'current_period_end': WHEN}, 'Free until'),
        ({'ends_at': WHEN}, 'It runs until'), ({'current_period_end': WHEN}, 'Paid until'), ({'renews_at': WHEN}, 'Renews on'),
    ])
    @pytest.mark.parametrize('member', [True, False])
    def test_every_state(self, app, world, monkeypatch, changes, words, member):
        world['member'].stripe_customer_id = 'cus_1'
        db.session.commit()
        paid = [SimpleNamespace(created_at=WHEN, offer_id=1, amount_minor=500, currency='usd', status=status)
                for status in ('paid', 'refunded', 'held')]
        showing(monkeypatch, payments_routes, subscriptions=[self.subscription(**changes)], titles={1: 'Supporter'}, member=member,
                lapsed=True, payments=paid, held_code=SimpleNamespace(code='TEN', kind='percent', percent=10))
        classic, modern = both(app, f'{SETTINGS}/subscription', world['member'])
        same(classic, modern)
        for text in (words, 'Supporter', 'has ended', '10%', 'Under review', 'Refunded'):
            assert text in modern.get_text(), text


class TestConnections:
    """The connections tab, for each service and state."""
    def connection(self, **changes):
        """A connection as the page's route gives it; `changes` replaces any of it."""
        return SimpleNamespace(**{'id': 5, 'service': 'bluesky', 'variant': 'oauth', 'remote_name': 'ana.example', 'state': 'ok',
                                  'remote_id': 'did:plc:abc', 'slot_state': None, 'is_identity': False, 'last_error': None,
                                  'reauth_at': None, 'default_on': True, 'import_own': False, 'account': None, **changes})

    @pytest.mark.parametrize('changes, on, words', [
        ({}, True, 'Working'), ({'default_on': False, 'import_own': True, 'is_identity': True}, True, 'Follows and replies'),
        ({}, False, 'Switched off by the admins'),
        ({'state': 'reauth', 'last_error': 'Token ended', 'reauth_at': WHEN}, True, 'Token ended'),
        ({'service': 'youtube', 'variant': None, 'remote_id': 'UC1', 'state': 'reauth', 'reauth_at': WHEN}, True, 'removed from here'),
        ({'service': 'gone', 'variant': None, 'remote_id': '1'}, False, 'gone'),
        *[({'variant': connections_routes.hosted.HOSTED, 'slot_state': getattr(connections_routes.hosted, name)}, True, words) for name, words in (
            ('ACTIVE', 'Change handle'), ('WAITING', 'number 2'), ('DELETING', 'Being deleted'), ('DEACTIVATED', 'Turned off'),
            ('SUSPENDED', 'Suspended by Bluesky'), ('MOVED', 'Moved to another server'))],
    ])
    @pytest.mark.parametrize('at_home', [True, False])
    def test_every_state(self, app, world, monkeypatch, changes, on, words, at_home):
        row = self.connection(**changes)
        showing(monkeypatch, connections_routes, connections=[(row, SERVICES.get(row.service), on)], on_main_domain=at_home,
                place=2, identity=None)
        classic, modern = both(app, f'{SETTINGS}/connections', world['member'])
        same(classic, modern)
        if at_home:
            assert words in modern.get_text()

    def test_what_can_be_connected(self, app, world, monkeypatch):
        offers = [(service, variant) for service in SERVICES.values() for variant in (service.variants or (None,))]
        showing(monkeypatch, connections_routes, offers=offers, on_main_domain=True, help_url='/help',
                create={'label': 'ana', 'handle': 'ana.a.example'})
        classic, modern = both(app, f'{SETTINGS}/connections', world['member'])
        same(classic, modern)
        assert 'Create @ana.a.example' in modern.get_text()
