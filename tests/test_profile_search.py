"""A member's "Allow my profile in search" (app/profile_search.py): robots.txt allows search engines their profile
page, and the sitemap lists it, while every other profile stays disallowed.

The rules first (who is listed), then the surfaces: robots.txt, the bot challenge's reading of it, the sitemap, the
settings page and the migration."""
import importlib.util
from pathlib import Path

import pytest
from flask import g
from sqlalchemy import inspect

from app import cache, db
from app.anoobis import disallowed_by, parse_robots
from app.models import Site, SiteDomain
from app.profile_search import listed_profile_names
from app.storefront import clear_domain_cache
from tests.factories import make_instance, make_user
from tests.test_user_settings import csrf, settings_payload

MIGRATION = Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / 'e5d2a7c41b93_user_profile_in_search.py'
HOST = 'test.piefed.local'
SISTER = 'sister.example'
ONION = 'abc.onion'
GOOGLEBOT = 'Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)'
GPTBOT = 'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)'

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def local(app, db_session):
    db.session.get(Site, 1).private_instance = False
    db.session.commit()
    return make_instance(HOST, software='piefed')


def opted_in(instance, name, **columns):
    user = make_user(instance, name, local=True)
    user.profile_in_search = True
    for key, value in columns.items():
        setattr(user, key, value)
    db.session.commit()
    return user


def fetch(app, path, base_url=f'https://{HOST}'):
    g.pop('_login_user', None)   # the suite's requests share the fixture's app context, and flask.g with it
    cache.clear()
    return app.test_client().get(path, base_url=base_url)


def robots(app, base_url=f'https://{HOST}'):
    return fetch(app, '/robots.txt', base_url).get_data(as_text=True)


def as_user(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


# --------------------------------------------------------------------------
# Who is listed
# --------------------------------------------------------------------------


def test_a_new_account_is_not_listed(app, local):
    user = make_user(local, 'quiet', local=True)
    db.session.commit()
    assert user.profile_in_search is False
    assert 'quiet' not in robots(app)


def test_an_opted_in_account_is_allowed_and_nothing_else_of_theirs(app, local):
    opted_in(local, 'alice')
    make_user(local, 'bob', local=True)
    db.session.commit()
    body = robots(app)
    assert 'Allow: /u/alice$\n' in body
    groups = parse_robots(body)
    assert not disallowed_by(groups, GOOGLEBOT, '/u/alice')
    for path in ('/u/alice/feed', '/u/alice?post_page=2', '/u/alice2', '/u/bob', '/u/'):
        assert disallowed_by(groups, GOOGLEBOT, path), path
    assert disallowed_by(groups, GPTBOT, '/u/alice')   # a crawler refused the whole site stays refused


def test_names_are_listed_in_order(app, local):
    for name in ('carol', 'alice', 'bob'):
        opted_in(local, name)
    with app.test_request_context('/', base_url=f'https://{HOST}'):
        g.site = db.session.get(Site, 1)
        assert listed_profile_names() == ['alice', 'bob', 'carol']


@pytest.mark.parametrize('columns', [
    {'indexable': False}, {'indexable': None}, {'deleted': True}, {'banned': True}, {'verified': False},
    {'requires_login': True},
], ids=lambda columns: '-'.join(f'{k}={v}' for k, v in columns.items()))
def test_an_account_search_engines_cannot_index_is_not_listed(app, local, columns):
    opted_in(local, 'hidden', **columns)
    assert 'hidden' not in robots(app)


def test_an_account_waiting_on_a_paid_signup_is_not_listed(app, local):
    from datetime import datetime
    opted_in(local, 'pending', registration_pending_since=datetime(2026, 1, 1))
    assert 'pending' not in robots(app)


def test_a_null_deleted_or_banned_reads_as_not_set(app, local):
    opted_in(local, 'legacy', deleted=None, banned=None)
    assert 'Allow: /u/legacy$' in robots(app)


def test_a_remote_account_is_never_listed(app, local):
    remote = make_user(make_instance('peer.example'), 'faraway')
    remote.profile_in_search = True
    db.session.commit()
    assert 'faraway' not in robots(app)


@pytest.mark.parametrize('name', ['star*name', 'dollar$', 'new\nline', 'Disallow: /'])
def test_a_name_robots_txt_would_misread_is_left_out(app, local, name):
    opted_in(local, name)
    body = robots(app)
    assert body.count('Allow: /u/') == 0
    assert 'Disallow: /\nAllow' not in body


@pytest.fixture
def members_only(local):
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    return local


def test_a_members_only_domain_still_allows_an_opted_in_profile(app, members_only):
    opted_in(members_only, 'alice')
    make_user(members_only, 'bob', local=True)
    db.session.commit()
    body = robots(app)
    assert 'Allow: /u/alice$' in body and 'bob' not in body


def test_a_members_only_domain_shows_an_opted_in_profile_signed_out(app, members_only):
    opted_in(members_only, 'alice')
    response = fetch(app, '/u/alice')
    assert response.status_code == 200
    assert 'Posts by alice' in response.get_data(as_text=True)


def test_a_signed_out_reader_sees_only_what_the_member_shows_everyone(app, members_only):
    from tests.factories import make_community, make_post
    alice = opted_in(members_only, 'alice', profile_community_posts=True)
    books = make_community('books')
    shown = make_post(books, alice, f'https://{HOST}/post/901', title='an open post')
    private = make_post(books, alice, f'https://{HOST}/post/902', title='a members only post')
    for post in (shown, private):
        post.instance_id = 1
    private.local_only = True   # what a private microblog post is stamped (spec 2026-11-22-private-microblogs)
    db.session.commit()
    page = fetch(app, '/u/alice').get_data(as_text=True)
    assert 'an open post' in page
    assert 'a members only post' not in page


@pytest.mark.parametrize('columns', [{'profile_in_search': False}, {'indexable': False}, {'verified': False}],
                         ids=lambda columns: '-'.join(f'{k}={v}' for k, v in columns.items()))
def test_a_members_only_domain_asks_for_a_login_for_any_other_profile(app, members_only, columns):
    opted_in(members_only, 'carol', **columns)
    response = fetch(app, '/u/carol')
    assert response.status_code == 302 and '/auth/login' in response.headers['Location']


def test_a_members_only_domain_keeps_what_an_opted_in_profile_links_to_closed(app, members_only):
    opted_in(members_only, 'alice')
    assert fetch(app, '/u/alice/feed').status_code == 404   # the profile's RSS feed refuses a logged-out reader
    assert fetch(app, '/communities').status_code == 302   # and the pages it links to ask for a login


def test_a_content_warning_still_comes_first(app, members_only, monkeypatch):
    opted_in(members_only, 'alice')
    monkeypatch.setitem(app.config, 'CONTENT_WARNING', True)
    response = fetch(app, '/u/alice')
    assert response.status_code == 302 and '/content_warning' in response.headers['Location']


def test_a_member_sees_any_profile_on_a_members_only_domain(app, members_only):
    member = make_user(members_only, 'member', local=True)
    make_user(members_only, 'carol', local=True)
    db.session.commit()
    g.pop('_login_user', None)
    assert as_user(app, member).get('/u/carol', base_url=f'https://{HOST}').status_code == 200


@pytest.fixture
def connected(members_only):
    """Alice lists her profile; the members around her did not: one she follows, one following her, one she
    endorses, a community she moderates, and another member's post she commented on."""
    from app.models import Endorsement
    from tests.factories import make_community, make_community_member, make_follow, make_post, make_post_reply
    alice = opted_in(members_only, 'alice', profile_comments=True, profile_community_posts=True,
                     show_subscribed_communities=True)
    followed = make_user(members_only, 'followedmember', local=True)
    follower = make_user(members_only, 'followingmember', local=True)
    endorsed = make_user(members_only, 'endorsedmember', local=True)
    poster = make_user(members_only, 'postermember', local=True)
    club = make_community('secretclub')
    db.session.commit()
    make_follow(alice, followed)
    make_follow(alice, follower, is_inward=True)
    db.session.add(Endorsement(user_id=alice.id, target_id=endorsed.id))
    make_community_member(alice, club, is_moderator=True)
    thread = make_post(club, poster, f'https://{HOST}/post/950', title='a thread among members')
    thread.instance_id = 1
    make_post_reply(thread, alice, body='my reply among members')
    db.session.commit()
    return alice


OTHER_MEMBERS = ('followedmember', 'followingmember', 'endorsedmember', 'postermember', 'secretclub',
                 'a thread among members', 'my reply among members')


def test_a_signed_out_reader_is_shown_no_other_member(app, connected):
    page = fetch(app, '/u/alice').get_data(as_text=True)
    assert 'Posts by alice' in page
    assert [name for name in OTHER_MEMBERS if name in page] == []


def test_a_member_still_sees_who_a_listed_profile_names(app, members_only, connected):
    member = make_user(members_only, 'member', local=True)
    db.session.commit()
    g.pop('_login_user', None)
    cache.clear()
    page = as_user(app, member).get('/u/alice', base_url=f'https://{HOST}').get_data(as_text=True)
    assert 'followedmember' in page and 'my reply among members' in page


def test_the_privacy_rules_for_a_signed_out_reader_on_a_members_only_domain(app, connected):
    import app.profile_privacy as profile_privacy
    with app.test_request_context('/', base_url=f'https://{HOST}'):
        assert profile_privacy.members_only_outsider(None) is False   # no site loaded: not a page request
        g.site = db.session.get(Site, 1)
        assert profile_privacy.members_only_outsider(None) is True
        assert profile_privacy.members_only_outsider(connected.id) is False
        assert profile_privacy.shows_comments(connected, None) is False
        assert profile_privacy.followers_shown(connected, None) == profile_privacy.FOLLOWERS_COUNT
        connected.profile_followers = profile_privacy.FOLLOWERS_NONE
        assert profile_privacy.followers_shown(connected, None) == profile_privacy.FOLLOWERS_NONE
        g.site.private_instance = False
        assert profile_privacy.shows_comments(connected, None) is True   # a public domain: the person's own choice
        assert profile_privacy.members_only_outsider(None) is False


def test_a_members_only_sitemap_lists_only_what_a_signed_out_reader_may_open(app, connected):
    body = fetch(app, '/sitemap.xml').get_data(as_text=True)
    assert sorted(line.strip() for line in body.splitlines() if '<loc>' in line) == [
        f'<loc>https://{HOST}/about</loc>', f'<loc>https://{HOST}/u/alice</loc>']


def test_a_members_only_about_page_is_left_out_of_the_sitemap(app, members_only):
    from app.models import CmsPage
    opted_in(members_only, 'alice')
    db.session.add(CmsPage(url='/about', title='About', body='', body_html='', members_only=True))
    db.session.commit()
    body = fetch(app, '/sitemap.xml').get_data(as_text=True)
    assert '/about<' not in body and '/u/alice<' in body


def test_the_sitemap_answers_for_the_domains_state_at_once(app, local, monkeypatch):
    from cachelib import SimpleCache
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())   # the suite's NullCache caches nothing
    opted_in(local, 'alice')
    client = app.test_client()
    assert '/communities</loc>' in client.get('/sitemap.xml', base_url=f'https://{HOST}').get_data(as_text=True)
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    g.pop('_login_user', None)
    assert '/communities</loc>' not in client.get('/sitemap.xml', base_url=f'https://{HOST}').get_data(as_text=True)


def test_listed_here_refuses_what_is_not_a_listed_account(app, local):
    from types import SimpleNamespace
    from app.profile_search import listed_here
    alice = opted_in(local, 'alice')
    odd = opted_in(local, 'odd$name')
    with app.test_request_context('/', base_url=f'https://{HOST}'):
        assert listed_here(alice) is True
        assert listed_here(None) is False
        assert listed_here(SimpleNamespace(id=None, user_name='alice')) is False   # not saved yet
        assert listed_here(odd) is False


def test_outside_a_loaded_site_no_one_is_listed(app, local):
    opted_in(local, 'alice')
    with app.test_request_context('/', base_url=f'https://{HOST}'):
        assert listed_profile_names() == []


# --------------------------------------------------------------------------
# Each domain lists its own members
# --------------------------------------------------------------------------


@pytest.fixture
def domains(local):
    if SiteDomain.query.filter_by(domain=HOST).first() is None:
        db.session.add(SiteDomain(domain=HOST, scheme='https', is_primary=True))
    sister = SiteDomain(domain=SISTER, scheme='https', federates=True)
    onion = SiteDomain(domain=ONION, scheme='http', federates=False)
    db.session.add_all([sister, onion])
    db.session.commit()
    clear_domain_cache()
    primary_member = opted_in(local, 'alice')
    sister_member = opted_in(local, 'sam', site_domain_id=sister.id)
    onion_member = opted_in(local, 'olly', site_domain_id=onion.id)
    yield primary_member, sister_member, onion_member
    clear_domain_cache()


def test_each_domain_allows_only_its_own_members(app, domains):
    primary = robots(app)
    assert 'Allow: /u/alice$' in primary and 'sam' not in primary
    sister = robots(app, f'https://{SISTER}')
    assert 'Allow: /u/sam$' in sister and 'alice' not in sister


def test_a_domain_that_does_not_federate_lists_no_one(app, domains):
    assert 'Allow: /u/' not in robots(app, f'http://{ONION}')


def test_a_domain_that_does_not_federate_opens_no_profile(app, domains):
    from app.profile_search import listed_here
    with app.test_request_context('/', base_url=f'http://{ONION}'):
        from app.storefront import resolve_storefront
        assert resolve_storefront() is None
        assert listed_here(domains[2]) is False


def test_the_bot_challenge_reads_each_domains_own_robots_txt(app, domains, monkeypatch):
    import app.anoobis as anoobis
    monkeypatch.setattr(anoobis, '_robots', {})
    for base_url, allowed, refused in ((f'https://{HOST}', 'alice', 'sam'), (f'https://{SISTER}', 'sam', 'alice')):
        with app.test_request_context('/', base_url=base_url):
            from app.request_hooks import load_site_globals
            from app.storefront import resolve_storefront
            assert resolve_storefront() is None   # what the first before_request does
            load_site_globals()
            assert not anoobis.robots_disallowed(GOOGLEBOT, f'/u/{allowed}')
            assert anoobis.robots_disallowed(GOOGLEBOT, f'/u/{refused}')
    assert set(anoobis._robots) == {HOST, SISTER}


# --------------------------------------------------------------------------
# The sitemap
# --------------------------------------------------------------------------


def test_the_sitemap_lists_opted_in_profiles(app, local):
    opted_in(local, 'alice')
    make_user(local, 'bob', local=True)
    db.session.commit()
    body = fetch(app, '/sitemap.xml').get_data(as_text=True)
    assert f'<loc>https://{HOST}/u/alice</loc>' in body
    assert '/u/bob' not in body


# --------------------------------------------------------------------------
# The settings page
# --------------------------------------------------------------------------


def test_the_settings_open_on_the_stored_value_and_save(app, local):
    from unittest.mock import patch
    user = make_user(local, 'chooser', local=True)
    db.session.commit()
    client = as_user(app, user)
    with patch('app.user.routes.render_template', return_value='rendered') as render:
        client.get('/user/settings')
        assert render.call_args.kwargs['form'].profile_in_search.data is False
        token = csrf(app, client)
        response = client.post('/user/settings', data=settings_payload(token, indexable='y', profile_in_search='y'))
    assert response.status_code == 302
    db.session.refresh(user)
    assert user.profile_in_search is True

    with patch('app.user.routes.render_template', return_value='rendered') as render:
        client.get('/user/settings')
        assert render.call_args.kwargs['form'].profile_in_search.data is True
        response = client.post('/user/settings', data=settings_payload(token, indexable="y"))
    assert response.status_code == 302
    db.session.refresh(user)
    assert user.profile_in_search is False   # an unticked box turns it off again


def test_the_settings_page_renders_the_field_and_its_hint(app, local, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the template renders the form's token
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    page = as_user(app, user).get('/user/settings').get_data(as_text=True)
    assert 'name="profile_in_search"' in page
    assert 'anyone can open it without signing in' in page


# --------------------------------------------------------------------------
# The migration
# --------------------------------------------------------------------------


def _migration():
    spec = importlib.util.spec_from_file_location('user_profile_in_search_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_chain():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ('e5d2a7c41b93', '51a3708a9c99')


def test_the_column_is_required_and_off_by_default(app, db_session):
    with db.engine.connect() as connection:
        column = {found['name']: found for found in inspect(connection).get_columns('user')}['profile_in_search']
    assert column['nullable'] is False
    assert 'false' in str(column['default'])


@pytest.mark.serial   # it alters the user table every worker reads (run_tests.sh runs these alone)
def test_the_migration_reverses_and_reapplies(app, db_session):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    migration = _migration()
    instance_id = make_instance('pismig.example').id   # committed: the migration's own connection sees it

    def columns(connection):
        return {found['name'] for found in inspect(connection).get_columns('user')}

    with db.engine.connect() as connection:
        connection.execute(text("INSERT INTO \"user\" (user_name, email, instance_id) "
                                "VALUES ('pismig', 'pismig@example.com', :instance)"), {'instance': instance_id})
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'profile_in_search' not in columns(connection)
            migration.upgrade()
        assert 'profile_in_search' in columns(connection)
        row = connection.execute(text("SELECT profile_in_search FROM \"user\" WHERE user_name = 'pismig'")).one()
        assert row[0] is False   # a row from before the column reads the default
        connection.rollback()
