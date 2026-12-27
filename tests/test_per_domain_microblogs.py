"""Each federating hosted domain has its own microblogs community (spec 2026-12-09-per-domain-microblogs-design.md).

The primary domain (FIRST), a federating sister (SHOP) and the onion: the sister gets its own `microblogs` Group, named
on its own base URL; the onion has none and uses the primary's."""
import logging
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask_login import login_user
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import app.activitypub.util as util
import app.community.routes as community_routes
from app import cache, db
from app.storefront import clear_domain_cache
from app.activitypub.util import find_microblogging_community, microblogs_home
import app.shared.community as shared_community
from app.community.forms import AddCommunityForm
from app.constants import COMMUNITY_KIND_MICROBLOGS, MICROBLOGS_COMMUNITY_NAME, SRC_WEB
from app.local_only import domain_has_owners, empty_microblogs
from app.models import Community, CommunityMember, Instance, InstanceBlock, SiteDomain
from app.utils import apply_feed_url_rules
from app.user_names import is_reserved_local_name, user_name_is_taken
from tests.factories import INSTANCE_SETTINGS, grant_permissions, make_instance, make_post, make_user
from tests.schema_history import load_revision
from tests.test_admin_site_profile import csrf, login
from tests.test_per_domain_name_creation import _community_form
import app.main.routes as main_routes
import app.reads.timeline as timeline
import app.timeline_routes as timeline_routes
from app.community.live import live_feed_key, live_feed_keys
from tests.three_domains import FIRST, ONION, PEER, SHOP, ap_get, get

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def domains(app, three_domains, monkeypatch):
    """The three domains, the alpha API on, and user 1, the microblogs communities' owner."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    assert make_user(None, 'admin', local=True).id == 1
    return three_domains


def microblogs_rows():
    return db.session.query(Community).filter(Community.kind == COMMUNITY_KIND_MICROBLOGS,
                                              Community.ap_id.is_(None)).order_by(Community.id).all()


def test_api_community_by_bare_name_on_a_sister_domain(app, domains):
    """The reported bug: `?name=microblogs` on a sister domain was a 400, as the name is resolved on that domain."""
    find_microblogging_community()   # the primary's exists, as on any running server
    response = get(app, f'/api/alpha/community?name={MICROBLOGS_COMMUNITY_NAME}', SHOP)
    assert response.status_code == 200, response.get_data(as_text=True)
    community = response.get_json()['community_view']['community']
    assert community['actor_id'] == f'https://{SHOP}/c/{MICROBLOGS_COMMUNITY_NAME}'


def test_api_community_by_bare_name_on_the_onion_is_the_primary_domains(app, domains):
    response = get(app, f'/api/alpha/community?name={MICROBLOGS_COMMUNITY_NAME.upper()}', ONION)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['community_view']['community']['id'] == find_microblogging_community().id
    assert len(microblogs_rows()) == 1


def test_each_federating_domain_has_its_own(app, domains):
    primary = find_microblogging_community()
    shop = find_microblogging_community(domains.shop)
    assert primary.id != shop.id
    assert (shop.name, shop.kind, shop.site_domain_id, shop.instance_id, shop.user_id) == \
        (MICROBLOGS_COMMUNITY_NAME, COMMUNITY_KIND_MICROBLOGS, domains.shop.id, domains.shop.instance_id, 1)
    base = f'https://{SHOP}/c/{MICROBLOGS_COMMUNITY_NAME}'
    assert (shop.ap_profile_id, shop.ap_public_url, shop.ap_followers_url, shop.ap_moderators_url, shop.ap_domain) == \
        (base, base, f'{base}/followers', f'{base}/moderators', SHOP)
    assert shop.private_key and shop.public_key and shop.public_key != primary.public_key
    assert find_microblogging_community(domains.shop).id == shop.id          # found again, not made twice
    assert find_microblogging_community(domains.first).id == primary.id
    assert find_microblogging_community(domains.onion).id == primary.id      # PM2
    assert [row.id for row in microblogs_rows()] == [primary.id, shop.id]


def test_microblogs_home(domains):
    assert microblogs_home(None) == domains.first
    assert microblogs_home(domains.first) == domains.first
    assert microblogs_home(domains.shop) == domains.shop
    assert microblogs_home(domains.onion) == domains.first


def test_a_clashing_local_community_keeps_its_name_and_the_domain_uses_the_primarys(app, domains, caplog):
    """PM7: a sister's own community of another kind named microblogs is left alone, with a warning."""
    clash = domains.local_community(MICROBLOGS_COMMUNITY_NAME, domains.shop)
    primary = find_microblogging_community()
    with caplog.at_level(logging.WARNING):
        assert find_microblogging_community(domains.shop).id == primary.id
    assert f'{SHOP} has a local community named {MICROBLOGS_COMMUNITY_NAME}' in caplog.text
    assert db.session.get(Community, clash.id).kind != COMMUNITY_KIND_MICROBLOGS
    assert [row.id for row in microblogs_rows()] == [primary.id]


def test_a_concurrent_creation_is_found_again(app, domains, monkeypatch):
    """Another request made the row between the lookup and the insert: the insert fails and the second lookup finds it."""
    made = find_microblogging_community(domains.shop)
    real, calls = util._local_microblogs, []

    def missing_once(home):
        calls.append(home)
        return None if len(calls) == 1 else real(home)

    monkeypatch.setattr(util, '_local_microblogs', missing_once)
    assert find_microblogging_community(domains.shop).id == made.id
    assert len(calls) == 2
    assert [row.id for row in microblogs_rows()].count(made.id) == 1


def test_an_integrity_error_that_is_not_a_concurrent_creation_is_raised(app, domains, monkeypatch):
    find_microblogging_community(domains.shop)
    monkeypatch.setattr(util, '_local_microblogs', lambda home: None)
    with pytest.raises(IntegrityError):
        find_microblogging_community(domains.shop)


# --------------------------------------------------------------------------
# the domain's own microblogs community does not make the domain owned
# --------------------------------------------------------------------------

def test_an_empty_microblogs_community_does_not_own_its_domain(app, domains):
    find_microblogging_community()
    shop = find_microblogging_community(domains.shop)
    assert not domain_has_owners(domains.shop.id)
    assert [row.id for row in empty_microblogs(domains.shop.id)] == [shop.id]
    author = domains.account('writer', domains.first)
    make_post(shop, author, None, microblog=True)
    assert domain_has_owners(domains.shop.id)
    assert empty_microblogs(domains.shop.id) == []


def test_any_other_community_still_owns_its_domain(app, domains):
    domains.local_community('books', domains.shop)
    assert domain_has_owners(domains.shop.id)


def _delete_domain(app, row_id):
    admin = make_user(db.session.get(Instance, 1), 'domainadmin', local=True)
    admin.verified = True
    db.session.commit()
    grant_permissions(admin, *INSTANCE_SETTINGS)
    client = app.test_client()
    login(client, admin)
    return client.post(f'/admin/domains/{row_id}/delete', data={'csrf_token': csrf(app, client)})


def test_deleting_a_domain_deletes_its_empty_microblogs_community(app, domains):
    shop = find_microblogging_community(domains.shop)
    shop_id = shop.id
    assert _delete_domain(app, domains.shop.id).status_code == 302
    db.session.expire_all()
    assert db.session.get(SiteDomain, domains.shop.id) is None
    assert db.session.get(Community, shop_id) is None


def test_a_domain_whose_microblogs_community_is_used_is_kept(app, domains):
    """A member of the empty community refers to it: it, and the domain, stay."""
    shop = find_microblogging_community(domains.shop)
    member = domains.account('joiner', domains.first)
    db.session.add(CommunityMember(user_id=member.id, community_id=shop.id))
    db.session.commit()
    shop_id = shop.id
    assert _delete_domain(app, domains.shop.id).status_code == 302
    db.session.expire_all()
    assert db.session.get(SiteDomain, domains.shop.id) is not None
    assert db.session.get(Community, shop_id) is not None


def test_a_domain_whose_instance_row_is_referenced_keeps_its_microblogs_community(app, domains):
    shop = find_microblogging_community(domains.shop)
    blocker = domains.account('blocker', domains.first)
    db.session.add(InstanceBlock(user_id=blocker.id, instance_id=domains.shop.instance_id))
    db.session.commit()
    shop_id = shop.id
    _delete_domain(app, domains.shop.id)
    db.session.expire_all()
    assert db.session.get(SiteDomain, domains.shop.id) is not None
    assert db.session.get(Community, shop_id) is not None


# --------------------------------------------------------------------------
# the name is reserved on every domain (PM7)
# --------------------------------------------------------------------------

@pytest.mark.parametrize('name', ['microblogs', 'Microblogs', ' MICROBLOGS '])
def test_the_name_is_reserved(name):
    assert is_reserved_local_name(name)


@pytest.mark.parametrize('name', ['microblog', 'microblogs2', '', None])
def test_other_names_are_not(name):
    assert not is_reserved_local_name(name)


def test_no_account_may_take_the_name(app, domains):
    assert user_name_is_taken('Microblogs', domains.shop.id)
    assert user_name_is_taken('microblogs', None)


def test_no_community_may_be_made_with_the_name(app, domains):
    creator = domains.account('maker', domains.shop)
    field = lambda value: SimpleNamespace(data=value)  # noqa: E731
    form = SimpleNamespace(url=field('/c/MicroBlogs'), community_name=field('Microblogs'), nsfw=field(False),
                           restricted_to_mods=field(False), local_only=field(False), languages=field([]),
                           question_answer=field(False), ai_generated=field(False))
    with app.test_request_context(base_url=f'https://{SHOP}'), pytest.raises(Exception, match='That name is reserved'):
        login_user(creator)
        shared_community.make_community(form, SRC_WEB)


def test_the_create_community_form_refuses_the_name(app, domains):
    creator = domains.account('former', domains.shop)
    accepted, errors = _community_form(app, creator, 'Microblogs', domains.shop)
    assert not accepted and errors == ['This name is reserved.']


def _feed_form(url, feed_id=None):
    form = SimpleNamespace(url=SimpleNamespace(data=url, errors=[]), public=SimpleNamespace(data=True))
    if feed_id is not None:
        form.feed_id = feed_id
    return form


def test_no_new_feed_may_take_the_name(app, domains):
    owner = domains.account('feeder', domains.shop)
    with app.test_request_context(base_url=f'https://{SHOP}'):
        login_user(owner)
        form = _feed_form('microblogs')
        assert not apply_feed_url_rules(form)
        assert form.url.errors == ['This name is reserved.']
        other = domains.local_feed('news', domains.shop, owner)
        renamed = _feed_form('Microblogs', other.id)
        assert not apply_feed_url_rules(renamed) and renamed.url.errors == ['This name is reserved.']
        assert apply_feed_url_rules(_feed_form('news', other.id))


def test_a_feed_named_so_before_keeps_its_name(app, domains):
    owner = domains.account('keeper', domains.shop)
    kept = domains.local_feed('microblogs', domains.shop, owner)
    with app.test_request_context(base_url=f'https://{SHOP}'):
        login_user(owner)
        assert apply_feed_url_rules(_feed_form('microblogs', kept.id))
        assert apply_feed_url_rules(_feed_form('microblogs', 999999)) is False   # no such feed: a new name


# --------------------------------------------------------------------------
# the migration
# --------------------------------------------------------------------------

def _run(step):
    migration = load_revision('f7c3a9e5b1d4_per_domain_microblogs.py')
    db.session.close()
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, step)()
        connection.commit()


def test_the_migration_gives_each_federating_sister_its_own(app, domains, capsys):
    primary = find_microblogging_community()
    primary.title, primary.banned, primary.post_count = 'Notes', False, 7
    db.session.commit()
    primary_id = primary.id
    _run('upgrade')
    rows = microblogs_rows()
    assert [row.id for row in rows][0] == primary_id and len(rows) == 2
    shop = rows[1]
    base = f'https://{SHOP}/c/{MICROBLOGS_COMMUNITY_NAME}'
    assert (shop.name, shop.title, shop.kind, shop.site_domain_id, shop.instance_id, shop.user_id) == \
        (MICROBLOGS_COMMUNITY_NAME, 'Notes', COMMUNITY_KIND_MICROBLOGS, domains.shop.id, domains.shop.instance_id, 1)
    assert (shop.ap_profile_id, shop.ap_public_url, shop.ap_followers_url, shop.ap_moderators_url, shop.ap_domain) == \
        (base, base, f'{base}/followers', f'{base}/moderators', SHOP)
    assert shop.banned is False and shop.show_all is False and shop.post_count == 0 and shop.ap_id is None
    assert shop.public_key and shop.private_key and shop.public_key != rows[0].public_key
    assert find_microblogging_community(domains.shop).id == shop.id       # the finder takes it
    _run('upgrade')                                                     # again: nothing new
    assert len(microblogs_rows()) == 2
    assert capsys.readouterr().out == ''
    _run('downgrade')
    assert [row.id for row in microblogs_rows()] == [primary_id]


def test_the_migration_skips_a_clash_and_says_so(app, domains, capsys):
    find_microblogging_community()
    domains.local_community(MICROBLOGS_COMMUNITY_NAME, domains.shop)
    _run('upgrade')
    assert len(microblogs_rows()) == 1
    assert f'{SHOP} has a local community named microblogs' in capsys.readouterr().out


def test_the_migration_needs_the_primarys_row(app, domains):
    _run('upgrade')
    assert microblogs_rows() == []


def test_the_downgrade_keeps_a_used_one(app, domains):
    find_microblogging_community()
    _run('upgrade')
    shop = find_microblogging_community(domains.shop)
    make_post(shop, domains.account('poster', domains.shop), None, microblog=True)
    _run('downgrade')
    assert len(microblogs_rows()) == 2


# --------------------------------------------------------------------------
# where a member's microblog is filed (PM3)
# --------------------------------------------------------------------------

@pytest.mark.parametrize('chooser', [timeline_routes._microblogs, main_routes.quick_post_community])
def test_a_members_composer_posts_in_their_home_domains_community(app, domains, chooser):
    find_microblogging_community()
    for home, expected in ((domains.shop, domains.shop), (domains.first, domains.first), (domains.onion, domains.first)):
        member = domains.account(f'm{home.id}{chooser.__name__}', home)
        with app.test_request_context(base_url=f'{home.scheme}://{home.domain}'):
            login_user(member)
            assert chooser().id == find_microblogging_community(expected).id


# --------------------------------------------------------------------------
# each domain's page, and the one shared pool (PM5)
# --------------------------------------------------------------------------

@pytest.fixture
def pool(domains):
    """A microblog in the primary's community from a remote server, and one by a sister member in the sister's."""
    primary, shop = find_microblogging_community(), find_microblogging_community(domains.shop)
    peer = make_instance(PEER, software='mastodon')
    remote = make_user(peer, 'tooter')
    member = domains.account('sisterwriter', domains.shop)
    far = make_post(primary, remote, f'https://{PEER}/notes/1', title='From afar about tea')
    near = make_post(shop, member, None, title='From the sister about cake')
    for post in (far, near):
        post.body_html = f'<p>{post.title}</p>'
    db.session.commit()
    return SimpleNamespace(primary=primary, shop=shop, far=far, near=near)


@pytest.mark.parametrize('host', [FIRST, SHOP, ONION])
def test_every_domains_page_lists_the_whole_pool(app, pool, host):
    response = get(app, f'/c/{MICROBLOGS_COMMUNITY_NAME}', host)
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'From afar about tea' in page and 'From the sister about cake' in page


def test_a_sister_domains_page_is_made_on_first_visit(app, domains):
    find_microblogging_community()
    assert get(app, f'/c/{MICROBLOGS_COMMUNITY_NAME}', SHOP).status_code == 200
    assert [row.site_domain_id for row in microblogs_rows()][1:] == [domains.shop.id]


def test_a_sister_domains_actor_is_its_own(app, domains):
    find_microblogging_community()
    response = ap_get(app, f'/c/{MICROBLOGS_COMMUNITY_NAME}', SHOP)
    assert response.status_code == 200
    assert response.get_json()['id'] == f'https://{SHOP}/c/{MICROBLOGS_COMMUNITY_NAME}'
    assert ap_get(app, f'/c/{MICROBLOGS_COMMUNITY_NAME}', FIRST).get_json()['id'] == \
        find_microblogging_community().ap_profile_id
    assert ap_get(app, f'/c/{MICROBLOGS_COMMUNITY_NAME}', ONION).status_code == 404   # the primary's: not served there


def test_the_rss_feed_lists_the_whole_pool(app, pool):
    body = get(app, f'/community/{MICROBLOGS_COMMUNITY_NAME}/feed', FIRST).get_data(as_text=True)
    assert 'From afar about tea' in body and 'From the sister about cake' in body


def test_the_timeline_lists_the_whole_pool(app, pool, domains):
    viewer = domains.account('reader', domains.first)
    listed = {post.id for post in timeline._public_posts(viewer, local=False)}
    assert {pool.far.id, pool.near.id} <= listed
    assert timeline._microblogs_ids() == (pool.primary.id, pool.shop.id)


def test_the_pool_is_empty_without_a_microblogs_community(app, domains):
    assert timeline._microblogs_ids() == ()
    assert timeline._public_posts(None, local=False) is None


def test_the_live_key_of_a_page(app, pool, domains):
    other = domains.local_community('books', domains.shop)
    assert live_feed_key(pool.shop) == live_feed_key(pool.primary) == 'microblog'
    assert live_feed_key(other) == f'community:{other.id}'
    assert live_feed_key(pool.primary, SimpleNamespace(id=42)) == 'instance:42'
    assert 'microblog' in live_feed_keys(pool.near, pool.shop, backfill=False)


def test_the_local_tab_leaves_out_every_domains_microblogs(app, pool, domains, monkeypatch):
    """Local is the domain's own communities, never a microblogs community: the sister's as well as the primary's."""
    books = domains.local_community('books', domains.shop)
    make_post(books, domains.account('bookish', domains.shop), None, title='A book club post')
    page = get(app, '/home/new/local', SHOP).get_data(as_text=True)
    assert 'A book club post' in page
    assert 'From the sister about cake' not in page


# --------------------------------------------------------------------------
# the pool holds only what the reader may see (security review 2026-12-09)
# --------------------------------------------------------------------------

def _shop_page(app, path='/c/microblogs', host=FIRST, user=None):
    if user is None:
        return get(app, path, host).get_data(as_text=True)
    from tests.test_per_domain_html_routes import signed_in
    return signed_in(app, user, host).get(path).get_data(as_text=True)


def test_a_private_sisters_microblogs_are_not_in_anothers_page_or_feed(app, pool, domains):
    pool.shop.private = True
    db.session.commit()
    outsider, member = domains.account('outsider', domains.first), domains.account('insider', domains.first)
    db.session.add(CommunityMember(user_id=member.id, community_id=pool.shop.id))
    db.session.commit()
    cache.clear()
    for page in (_shop_page(app), _shop_page(app, user=outsider),
                 _shop_page(app, f'/community/{MICROBLOGS_COMMUNITY_NAME}/feed')):
        assert 'From afar about tea' in page and 'From the sister about cake' not in page
    assert 'From the sister about cake' in _shop_page(app, user=member)


@pytest.mark.parametrize('change', ['banned', 'stopped federating'])
def test_a_sister_whose_microblogs_are_hidden_here_is_left_out(app, pool, domains, change):
    if change == 'banned':
        pool.shop.banned = True
    else:
        # as a domain that never had members would (the model refuses one that has: domain_has_owners)
        db.session.execute(text('UPDATE site_domain SET federates = false WHERE id = :id'), {'id': domains.shop.id})
    db.session.commit()
    clear_domain_cache()
    cache.clear()
    with app.test_request_context(base_url=f'https://{FIRST}'):
        app.preprocess_request()
        assert community_routes.microblogs_pool(pool.primary) == (pool.primary.id,)
    page = _shop_page(app)
    assert 'From afar about tea' in page and 'From the sister about cake' not in page


def test_the_pool_starts_with_the_page_own_community(app, pool):
    with app.test_request_context(base_url=f'https://{SHOP}'):
        app.preprocess_request()
        assert community_routes.microblogs_pool(pool.shop) == (pool.shop.id, pool.primary.id)
        assert community_routes.microblogs_pool(pool.shop, rss=True) == (pool.shop.id, pool.primary.id)
