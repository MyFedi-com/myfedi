"""A domain's NSFW and NSFL switches decide what that domain shows (app.local_only.switched_off).

Two domains share one database: `open` has both switches on, `shut` both off. The same content is asked for on each:
the open one shows it to a reader who wants it, the shut one shows it to nobody but, on their own profile and by its
link, its author. The three forms of the rule are compared over every kind of row, and federation, moderation and
background tasks are not bound by it.
"""
import pytest
from flask_login import login_user
from sqlalchemy import text

from app import cache, db
from app.constants import POST_STATUS_PUBLISHED
from app.local_only import hidden_here, marks_off, shown_here, switched_off, switched_off_clause, switched_off_sql, \
    unlisted_sql, without_local_only, without_switched_off
from app.mastodon.readable import readable
from app.models import Community, Feed, Post, PostReply, SiteDomain, default_config
from app.nntp.server import PieFedNNTPConnectionHandler, PieFedNNTPServer, _readable, _reading
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.viewer import Restrictions
from app.storefront import clear_domain_cache, domain_for_host
from app.utils import get_instance_stickies
from tests.conftest import forget_login
from tests.factories import bearer, make_community, make_feed, make_instance, make_post, make_post_reply, make_user
from tests.two_domains import FIRST, request_on

SHUT = 'shut.example.org'


@pytest.fixture
def world(app, db_session, site):
    """The open and the shut domain, an author, a reader who hides nothing, and content marked in each way there is."""
    if db.session.query(SiteDomain).filter_by(is_primary=True).first() is None:
        db.session.add(SiteDomain(domain=FIRST, scheme='https', is_primary=True))
    shut = SiteDomain(domain=SHUT, scheme='https', federates=True)
    db.session.add(shut)
    default_config().enable_nsfw = default_config().enable_nsfl = True
    db.session.flush()
    config = shut.config()
    config.enable_nsfw = config.enable_nsfl = False
    db.session.commit()
    clear_domain_cache()

    instance = make_instance(FIRST)
    author, reader = make_user(instance, 'author', local=True), make_user(instance, 'reader', local=True)
    reader.hide_nsfw = reader.hide_nsfl = 0
    author.hide_nsfw = author.hide_nsfl = 0
    author.profile_community_posts = author.profile_comments = True
    staff = make_user(instance, 'staff', local=True)
    plain, marked = make_community('plain'), make_community('marked')
    marked.nsfw = True

    class World:
        domains = {'open': domain_for_host(FIRST), 'shut': domain_for_host(SHUT)}
        posts = {'clean': make_post(plain, author, f'https://{FIRST}/post/1', 'clean post'),
                 'nsfw': make_post(plain, author, f'https://{FIRST}/post/2', 'nsfw post'),
                 'nsfl': make_post(plain, author, f'https://{FIRST}/post/3', 'nsfl post'),
                 'inside': make_post(marked, author, f'https://{FIRST}/post/4', 'inside post')}
    World.author, World.reader, World.staff, World.plain, World.marked = author, reader, staff, plain, marked
    World.posts['nsfw'].nsfw = True
    World.posts['nsfl'].nsfl = True
    World.replies = {name: make_post_reply(post, reader, f'under {name}') for name, post in World.posts.items()}
    World.replies['itself'] = make_post_reply(World.posts['clean'], reader, 'itself marked')
    World.replies['itself'].nsfw = True
    db.session.commit()
    yield World
    clear_domain_cache()


def shown_names(rows, named: dict) -> set:
    ids = {row.id for row in rows}
    return {name for name, row in named.items() if row.id in ids}


def test_outside_a_request_nothing_is_switched_off(world):
    assert marks_off() == ()
    assert not switched_off(world.posts['nsfw'])
    assert switched_off_sql('p', Post) == 'false'


def test_each_domain_has_its_own_switches(app, world):
    with request_on(app, world.domains['open']):
        assert marks_off() == ()
    with request_on(app, world.domains['shut']):
        assert marks_off() == ('nsfw', 'nsfl')


def test_one_switch_leaves_the_other_mark_shown(app, world):
    db.session.query(SiteDomain).filter_by(domain=SHUT).one().config().enable_nsfl = True
    db.session.commit()
    clear_domain_cache()
    with request_on(app, world.domains['shut']):
        assert marks_off() == ('nsfw',)
        assert shown_names(without_switched_off(Post.query, Post), world.posts) == {'clean', 'nsfl'}


@pytest.mark.parametrize('model, kind, kept', [
    (Post, 'posts', {'clean'}), (PostReply, 'replies', {'clean'})])
@pytest.mark.parametrize('domain', ['open', 'shut'])
def test_the_three_forms_agree(app, world, model, kind, kept, domain):
    named = getattr(world, kind)
    kept = set(named) if domain == 'open' else kept
    table = model.__tablename__
    with request_on(app, world.domains[domain]):
        assert {name for name, row in named.items() if not switched_off(row)} == kept
        assert shown_names(without_switched_off(model.query, model), named) == kept
        ids = db.session.execute(text(f'SELECT r.id FROM {table} r WHERE NOT {switched_off_sql("r", model)}')).scalars()  # noqa: S608 (fixed names only)
        assert {name for name, row in named.items() if row.id in set(ids)} == kept or kept == set(named)
        assert shown_names(model.query.filter(~switched_off_clause(model)), named) == kept


def test_a_row_with_null_marks_is_shown_by_every_form(app, world):
    post = world.posts['clean']
    db.session.execute(text('UPDATE post SET nsfw = NULL, nsfl = NULL WHERE id = :id'), {'id': post.id})
    db.session.execute(text('UPDATE community SET nsfw = NULL, nsfl = NULL WHERE id = :id'), {'id': world.plain.id})
    db.session.commit()
    with request_on(app, world.domains['shut']):
        assert not switched_off(post)
        assert shown_names(without_switched_off(Post.query, Post), world.posts) == {'clean'}
        shown = db.session.execute(text(f'SELECT p.id FROM post p WHERE NOT {switched_off_sql("p", Post)}')).scalars()  # noqa: S608 (fixed names only)
        assert list(shown) == [post.id]


def test_the_author_exception_in_every_form(app, world):
    own, other = world.author.id, world.reader.id
    with request_on(app, world.domains['shut']):
        assert not switched_off(world.posts['nsfw'], own) and not switched_off(world.posts['nsfw'], str(own))
        assert switched_off(world.posts['nsfw'], other)
        assert shown_names(without_switched_off(Post.query, Post, own), world.posts) == set(world.posts)
        assert shown_names(without_switched_off(Post.query, Post, other), world.posts) == {'clean'}
        shown = db.session.execute(text(f'SELECT p.id FROM post p WHERE NOT {switched_off_sql("p", Post, own)}'))  # noqa: S608 (fixed names only)
        assert len(shown.all()) == len(world.posts)


def test_nothing_and_a_row_in_no_community(app, world):
    with request_on(app, world.domains['shut']):
        assert not switched_off(None)
        assert not switched_off(PostReply(user_id=1, nsfw=False))
        assert not switched_off(Post(user_id=1, nsfw=False, nsfl=False))


def test_communities_and_feeds(app, world):
    instance = make_instance('peer.example')
    feed, racy = make_feed(instance, 'tame', public=True), make_feed(instance, 'racy', public=True)
    racy.nsfw = True
    db.session.commit()
    with request_on(app, world.domains['shut']):
        assert switched_off(world.marked) and not switched_off(world.plain)
        assert [c.name for c in without_switched_off(Community.query, Community).order_by(Community.name)] == ['plain']
        assert without_switched_off(Feed.query, Feed).all() == [feed]
        assert shown_here([world.marked, world.plain, racy, feed], True) == [world.plain, feed]
    with request_on(app, world.domains['open']):
        assert shown_here([world.marked, world.plain, racy, feed], True) == [world.marked, world.plain, racy, feed]


def test_lists_ask_both_rules_and_the_gate_only_the_first(app, world):
    """`hidden_here` guards federation, moderation and the route gate, so an NSFW post is not hidden by it."""
    with request_on(app, world.domains['shut']):
        assert not hidden_here(world.posts['nsfw'], True)
        assert shown_names(without_local_only(Post.query, Post, True), world.posts) == {'clean'}
        ids = db.session.execute(text(f'SELECT p.id FROM post p WHERE NOT {unlisted_sql("p", Post, True)}')).scalars()  # noqa: S608 (fixed names only)
        assert list(ids) == [world.posts['clean'].id]


@pytest.mark.parametrize('domain, names', [('open', {'clean', 'nsfw', 'nsfl', 'inside'}), ('shut', {'clean'})])
def test_post_listing_for_a_reader_who_hides_nothing(app, world, domain, names):
    with request_on(app, world.domains[domain]):
        listed = post_listing(world.reader, Restrictions(world.reader.id), Listing(sort='New'), KEYSET_PAGES).posts
        assert shown_names(listed, world.posts) == names


def test_post_listing_of_ones_own_posts(app, world):
    listing = Listing(sort='New', person_id=world.author.id)
    with request_on(app, world.domains['shut']):
        own = post_listing(world.author, Restrictions(world.author.id), listing, KEYSET_PAGES).posts
        assert shown_names(own, world.posts) == set(world.posts)
        seen = post_listing(world.reader, Restrictions(world.reader.id), listing, KEYSET_PAGES).posts
        assert shown_names(seen, world.posts) == {'clean'}



@pytest.fixture
def pages(app, world, monkeypatch):
    """GET a path on a domain as somebody (None: nobody signed in), by session for a page and by token for an API."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # a signed-in post page renders its forms' tokens
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')

    def get(domain, path, user=None, **headers):
        forget_login()
        client, base = app.test_client(), f'https://{FIRST if domain == "open" else SHUT}'
        if user is not None and path.startswith('/api/'):
            headers['Authorization'] = bearer(user)
        elif user is not None:
            with client.session_transaction(base_url=base) as session:
                session['_user_id'], session['_fresh'] = str(user.id), True
        return client.get(path, base_url=base, headers=headers)
    return get


@pytest.mark.parametrize('name', ['nsfw', 'nsfl', 'inside'])
def test_a_direct_link(pages, world, name):
    path = f'/post/{world.posts[name].id}'
    assert pages('open', path, world.reader).status_code == 200
    assert pages('shut', path, world.reader).status_code == 404
    assert pages('shut', path).status_code == 404
    assert pages('shut', path, world.author).status_code == 200


def test_another_server_still_fetches_the_post(app, pages, world):
    """The author's own domain turns its switches off: a page of the post is refused, its document is not."""
    default_config().enable_nsfw = default_config().enable_nsfl = False
    db.session.commit()
    clear_domain_cache()
    path = f'/post/{world.posts["nsfw"].id}'
    assert pages('open', path, world.reader).status_code == 404
    answer = pages('open', path, Accept='application/activity+json')
    assert answer.status_code == 200 and answer.get_json(force=True)['type'] == 'Page'


@pytest.mark.parametrize('path', [f'/c/marked@{FIRST}', f'/community/marked@{FIRST}/feed',
                                  f'/community/marked@{FIRST}/ical', '/r/randnsfw'])
def test_marked_community_pages(pages, world, path):
    assert pages('open', path, world.reader).status_code != 404
    assert pages('shut', path, world.reader).status_code == 404


TITLES = ('nsfw post', 'nsfl post', 'inside post', '/c/marked')


def named(body: str, titles=TITLES) -> set:
    return {title for title in titles if title in body}


@pytest.mark.parametrize('path', ['/home/hot/all', '/home/new/all', f'/c/plain@{FIRST}', '/communities', f'/u/author@{FIRST}',
                                  '/search?q=post', f'/community/plain@{FIRST}/feed'])
def test_a_page_names_it_only_where_it_is_shown(pages, world, path):
    assert named(pages('open', path, world.reader).get_data(as_text=True))
    answer = pages('shut', path, world.reader)
    assert answer.status_code == 200
    assert named(answer.get_data(as_text=True)) == set()


def test_ones_own_profile_lists_it(pages, world):
    body = pages('shut', f'/u/author@{FIRST}', world.author).get_data(as_text=True)
    assert named(body) >= {'nsfw post', 'nsfl post', 'inside post'}


@pytest.mark.parametrize('path, titles', [
    ('/api/alpha/post/list?sort=New', TITLES), ('/api/alpha/post/list2?sort=New', TITLES),
    ('/api/alpha/search?q=post&type_=Posts', TITLES),
    ('/api/alpha/community/list?show_nsfw=true', ('"marked"',)),
    ('/api/alpha/comment/list', ('under nsfw', 'under inside', 'itself marked'))])
def test_an_api_names_it_only_where_it_is_shown(pages, world, path, titles):
    assert named(pages('open', path, world.reader).get_data(as_text=True), titles)
    answer = pages('shut', path, world.reader)
    assert answer.status_code == 200, answer.get_data(as_text=True)
    assert named(answer.get_data(as_text=True), titles) == set()


@pytest.mark.parametrize('path', ['/api/alpha/post?id={post}', '/api/alpha/community?id={community}'])
def test_the_api_refuses_it_by_id(pages, world, path):
    path = path.format(post=world.posts['nsfw'].id, community=world.marked.id)
    assert pages('open', path, world.reader).status_code == 200
    assert pages('shut', path, world.reader).status_code >= 400


def test_a_direct_link_says_why(pages, world):
    for path in (f'/post/{world.posts["nsfw"].id}', f'/c/marked@{FIRST}'):
        answer = pages('shut', path, world.reader)
        assert answer.status_code == 404
        assert 'This site does not show NSFW content.' in answer.get_data(as_text=True), path


def test_a_comment_page_says_why_too(pages, world):
    path = f'/post/{world.posts["nsfw"].id}/comment/{world.replies["nsfw"].id}'
    assert 'This site does not show NSFW content.' in pages('shut', path, world.reader).get_data(as_text=True)


def test_nothing_is_told_of_a_private_community(pages, world):
    world.marked.private = True
    db.session.commit()
    assert pages('shut', f'/c/marked@{FIRST}', world.reader).status_code == 403
    answer = pages('shut', f'/post/{world.posts["inside"].id}', world.reader)
    assert answer.status_code == 404 and 'does not show' not in answer.get_data(as_text=True)


def test_a_moderator_reads_what_the_domain_does_not_show(app, world):
    with request_on(app, world.domains['shut']):
        for row in (world.posts['nsfw'], world.replies['nsfw'], world.replies['itself']):
            assert not readable(row, world.staff.id)
            assert readable(row, world.staff.id, moderating=True)


@pytest.mark.parametrize('shown', [True, False])
def test_the_news_server_follows_the_primary_domain(app, world, shown):
    default_config().enable_nsfw = default_config().enable_nsfl = shown
    db.session.commit()
    clear_domain_cache()
    server = PieFedNNTPServer(app, ('127.0.0.1', 0), PieFedNNTPConnectionHandler)
    try:
        groups = {name.rpartition('.')[2] for name in server._load_groups()}
        assert 'plain' in groups and ('marked' in groups) is shown
        articles = server._get_index(world.plain.id).count
    finally:
        server.server_close()
    assert articles == (len(world.posts) + len(world.replies) - 2 if shown else 2)   # less the marked community's two
    with _reading(app):
        assert (_readable(Post, world.posts['nsfw'].id) is not None) is shown
        assert _readable(Post, world.posts['clean'].id) is not None


@pytest.mark.parametrize('kept', ['a draft', 'a deleted post', 'a deleted comment', 'a banned community', 'a private community'])
def test_the_reason_is_not_given_for_what_nobody_could_open(pages, world, kept):
    """The page that says why would confirm that it exists."""
    post, comment = world.posts['nsfw'], world.replies['nsfw']
    paths = [f'/post/{post.id}/comment/{comment.id}', f'/post/{post.id}']
    for path in paths:
        assert 'does not show' in pages('shut', path, world.reader).get_data(as_text=True), path
    if kept == 'a draft':
        post.status = POST_STATUS_PUBLISHED - 1
    elif kept == 'a deleted post':
        post.deleted, post.deleted_by = True, post.user_id
    elif kept == 'a deleted comment':
        comment.deleted, comment.deleted_by = True, comment.user_id
        paths = paths[:1]
    elif kept == 'a banned community':
        world.plain.banned = True
    else:
        world.plain.private = True
    db.session.commit()
    for path in paths:
        answer = pages('shut', path, world.reader)
        refused = 403 if kept == 'a private community' and 'comment' in path else 404   # as where the post is shown
        assert answer.status_code == refused and 'does not show' not in answer.get_data(as_text=True), path


def test_the_page_of_a_comment_marked_itself(pages, world):
    path = f'/post/{world.posts["clean"].id}/comment/{world.replies["itself"].id}'
    assert 'itself marked' in pages('open', path, world.staff).get_data(as_text=True)
    assert 'itself marked' not in pages('shut', path, world.staff).get_data(as_text=True)


def test_view_source(pages, world):
    """The fragment behind "view source" answers for a marked post or comment as for one that does not exist."""
    post = world.posts['nsfw']
    post.body = 'the source of it'
    db.session.commit()
    itself = world.replies['itself']
    for path, words in ((f'/post/{post.id}/source/show', 'the source of it'),
                        (f'/post/{itself.post_id}/comment/{itself.id}/source/show', 'itself marked')):
        shown, refused = (pages(domain, path, world.staff, **{'HX-Request': 'true'}).get_data(as_text=True)
                          for domain in ('open', 'shut'))
        assert words in shown and words not in refused, path


@pytest.mark.parametrize('signed_in', [True, False])
def test_an_instance_sticky(app, world, monkeypatch, signed_in):
    """Pinned to the top of every list, so it asks for itself. A reader who hides nothing still does not get it."""
    monkeypatch.setitem(app.config, 'CONTENT_WARNING', True)   # else a visitor is shown no marked post anywhere
    for name in ('clean', 'nsfw'):
        world.posts[name].instance_sticky = True
    db.session.commit()

    def shown(domain):
        cache.clear()
        with request_on(app, world.domains[domain]):
            if signed_in:
                login_user(world.reader)
            return {post.id for post in get_instance_stickies([world.plain.id], 'hot')}
    assert shown('open') == {world.posts['clean'].id, world.posts['nsfw'].id}
    assert shown('shut') == {world.posts['clean'].id}
