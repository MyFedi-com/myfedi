"""How a quoted post or comment is shown (app/quotes.py, post/_quote_card.html): as a card when the viewer may see it,
or else as a line with its link only. Covers finding the quoted item, the card-or-line decision, the queries that a page
of cards costs, and the pages, teasers and styles that show them.
"""
import re
from collections import Counter
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from flask import g, render_template_string
from sqlalchemy import event

from app import cache, db
from app.constants import VISIBILITY_FOLLOWERS
from app.models import BannedInstances, QuoteAuthorization
from app.quotes import quote_state, quote_target, resolve_quotes
from app.storefront import primary_domain
from tests.factories import (make_community, make_community_ban, make_community_block, make_community_member,
                             make_follow, make_instance, make_post, make_post_reply, make_user, make_user_block)

PEER = 'remote.test'


@pytest.fixture
def world(app, db_session):
    """A post on another server that quotes a second one, both in a community here, and a local viewer."""
    local = make_instance(app.config['SERVER_NAME'], software='piefed')
    cache.clear()
    remote = make_instance(PEER)
    quoted_author = make_user(remote, 'quoted')
    quoter = make_user(remote, 'quoter')
    viewer = make_user(local, 'viewer', local=True)
    community = make_community('cards')  # after the users: it is owned by user 1
    for u in (quoted_author, quoter):
        make_community_member(u, community)
    target = make_post(community, quoted_author, ap_id=f'https://{PEER}/post/9')
    target.body = 'the quoted words'
    quoting = make_post(community, quoter, ap_id=f'https://{PEER}/post/10')
    quoting.quote_ap_id = target.ap_id
    db.session.commit()
    g.pop('quote_targets', None)
    return locals()


def test_no_quote_is_none(world):
    assert quote_state(world['target'], world['viewer']) is None


def test_known_remote_target_is_a_card(world):
    state = quote_state(world['quoting'], world['viewer'])
    assert state['kind'] == 'card' and state['target'] is world['target'] and state['href'] == f"/post/{world['target'].id}"


def test_unknown_target_is_a_line(world):
    world['quoting'].quote_ap_id = 'https://nowhere.test/1'
    state = quote_state(world['quoting'], world['viewer'])
    assert state == {'kind': 'line', 'url': 'https://nowhere.test/1', 'target': None, 'href': None,
                     'author': None, 'community': None, 'text': None, 'posted_at': None}


def test_quoted_comment_links_to_its_anchor(world):
    reply = make_post_reply(world['target'], world['quoted_author'], body='a comment')
    reply.ap_id = f'https://{PEER}/comment/3'
    world['quoting'].quote_ap_id = reply.ap_id
    db.session.commit()
    state = quote_state(world['quoting'], world['viewer'])
    assert state['href'] == f"/post/{world['target'].id}#comment_{reply.id}"


def test_local_post_slug_form_resolves_by_id(world, app):
    world['quoting'].quote_ap_id = f"{app.config['SERVER_URL']}/post/{world['target'].id}"
    assert quote_target(world['quoting']) is world['target']


def test_deleted_target_is_a_line(world):
    world['target'].deleted = True
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_followers_only_quoted_post_is_a_line_for_a_stranger(world):
    world['target'].visibility = VISIBILITY_FOLLOWERS
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_blocked_author_is_a_line(world):
    make_user_block(world['viewer'], world['quoted_author'])
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_blocked_community_is_a_line(world):
    make_community_block(world['viewer'], world['community'])
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_banned_from_community_is_a_line(world):
    make_community_ban(world['viewer'], world['community'])
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_gone_community_is_a_line(world):
    from app.models import utcnow
    world['community'].ap_deleted_at = utcnow()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_site_banned_instance_is_a_line(world):
    db.session.add(BannedInstances(domain=PEER))
    db.session.commit()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


@pytest.mark.usefixtures('nsfw_shown')
@pytest.mark.parametrize('flag,setting,kind', [('nsfw', 0, 'card'), ('nsfw', 1, 'line'), ('nsfw', 2, 'line'),
                                               ('nsfl', 0, 'card'), ('nsfl', 1, 'line')])
def test_sensitive_target_follows_the_viewer_setting(world, flag, setting, kind):
    setattr(world['target'], flag, True)
    setattr(world['viewer'], 'hide_' + flag, setting)
    assert quote_state(world['quoting'], world['viewer'])['kind'] == kind


@pytest.mark.usefixtures('nsfw_shown')
def test_sensitive_target_is_a_line_for_anonymous(world, app):
    from flask_login import AnonymousUserMixin
    world['target'].nsfw = True
    assert quote_state(world['quoting'], AnonymousUserMixin())['kind'] == 'line'


def test_local_open_target_is_a_card(world):
    world['quoted_author'].instance_id = world['local'].id
    world['quoted_author'].ap_id = None
    world['target'].ap_id = None
    world['quoting'].quote_ap_id = f"https://{world['local'].domain}/post/{world['target'].id}"
    db.session.commit()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'


def test_local_followers_only_target_needs_an_authorization(world):
    world['quoted_author'].instance_id = world['local'].id
    world['quoted_author'].ap_id = None
    world['target'].ap_id = None
    world['target'].visibility = VISIBILITY_FOLLOWERS
    world['quoting'].quote_ap_id = f"https://{world['local'].domain}/post/{world['target'].id}"
    # the viewer follows the author, so `can_view` passes and only the authorization decides
    make_follow(world['viewer'], world['quoted_author'])
    db.session.commit()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'
    db.session.add(QuoteAuthorization(post_id=world['target'].id, quoting_uri=world['quoting'].ap_id))
    db.session.commit()
    g.pop('quote_targets', None)
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'


def test_resolve_quotes_with_no_ids_queries_nothing(world):
    assert resolve_quotes(set()) == {}


def test_priming_resolves_a_page_in_one_query_per_table(world, app):
    posts = []
    for n in range(20):
        p = make_post(world['community'], world['quoter'], ap_id=f'https://{PEER}/post/q{n}')
        p.quote_ap_id = f'https://{PEER}/post/target{n}'
        posts.append(p)
    db.session.commit()
    statements = []
    def listener(*args):
        return statements.append(args[2])
    event.listen(db.engine, 'before_cursor_execute', listener)
    try:
        with app.test_request_context('/'):
            render_template_string('{% for p in posts %}{{ quote_state(p).kind }}{% endfor %}', posts=posts)
    finally:
        event.remove(db.engine, 'before_cursor_execute', listener)
    lookups = [s for s in statements if '.ap_id IN' in s]  # resolve_quotes' batch selects, one per table
    assert len(lookups) <= 2


def test_priming_scan_matched_the_batch_select_it_counts(world, app):
    """The test above counts the batch select by its text. Without this one it could pass by matching nothing."""
    statements = []
    def listener(*args):
        return statements.append(args[2])
    event.listen(db.engine, 'before_cursor_execute', listener)
    try:
        with app.test_request_context('/'):
            render_template_string('{{ quote_state(p).kind }}', p=world['quoting'])
    finally:
        event.remove(db.engine, 'before_cursor_execute', listener)
    assert [s for s in statements if 'post.ap_id IN' in s]


def test_scan_walks_lists_tuples_pagination_and_comment_trees(world):
    from app.quotes import _quoting_rows
    quoting, target = world['quoting'], world['target']
    reply = make_post_reply(target, world['quoter'])
    reply.quote_ap_id = 'https://elsewhere.test/c/1'
    nested = make_post_reply(target, world['quoter'])
    nested.quote_ap_id = 'https://elsewhere.test/c/2'
    shared = [quoting]

    class Page:
        items = [reply]

    context = {'a': (quoting,), 'b': Page(), 'c': {'comment': target, 'replies': [{'comment': nested, 'replies': []}]},
               'd': {'comment': target, 'replies': None}, 'e': {'unrelated': quoting}, 'f': shared, 'g': shared,
               'h': 'text', 'i': target}
    rows = _quoting_rows(context)
    assert sorted(r.quote_ap_id for r in rows) == sorted([quoting.quote_ap_id] * 3 + [reply.quote_ap_id, nested.quote_ap_id])


def test_a_missed_row_falls_back_to_one_memoised_lookup(world, app):
    with app.test_request_context('/'):
        assert quote_target(world['quoting']) is world['target']
        statements = []
        def listener(*args):
            return statements.append(args[2])
        event.listen(db.engine, 'before_cursor_execute', listener)
        try:
            assert quote_target(world['quoting']) is world['target']
        finally:
            event.remove(db.engine, 'before_cursor_execute', listener)
    assert statements == []


def test_local_comment_url_form_resolves_by_id(world, app):
    reply = make_post_reply(world['target'], world['quoted_author'])
    for url, expected in ((f"{app.config['SERVER_URL']}/comment/{reply.id}", reply),
                          (f"{app.config['SERVER_URL']}/comment/999999", None),
                          (f"{app.config['SERVER_URL']}/u/someone", None)):
        world['quoting'].quote_ap_id = url
        g.pop('quote_targets', None)
        assert quote_target(world['quoting']) is expected


@pytest.mark.usefixtures('nsfw_shown')
def test_a_quoted_comment_on_a_sensitive_post_follows_the_setting(world):
    reply = make_post_reply(world['target'], world['quoted_author'])
    reply.ap_id = f'https://{PEER}/comment/4'
    world['quoting'].quote_ap_id = reply.ap_id
    world['target'].nsfw = True
    db.session.commit()
    assert quote_target(world['quoting']) is reply
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'
    world['viewer'].hide_nsfw = 0
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'


def test_local_comment_target_needs_an_authorization(world):
    world['quoted_author'].instance_id = world['local'].id
    world['quoted_author'].ap_id = None
    reply = make_post_reply(world['target'], world['quoted_author'])
    reply.visibility = VISIBILITY_FOLLOWERS
    make_follow(world['viewer'], world['quoted_author'])
    world['quoting'].quote_ap_id = f'https://{PEER}/comment/77'
    reply.ap_id = world['quoting'].quote_ap_id
    db.session.commit()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'
    db.session.add(QuoteAuthorization(post_reply_id=reply.id, quoting_uri=world['quoting'].ap_id))
    db.session.commit()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'


def test_default_viewer_is_the_request_user_and_titleless_text_is_the_body(world, app):
    world['target'].title = ''
    with app.test_request_context('/'):
        state = quote_state(world['quoting'])
    assert state['kind'] == 'card' and state['text'] == 'the quoted words'


@pytest.mark.parametrize('status', [-2, -1, 0])
def test_unpublished_target_is_a_line_unless_the_viewer_is_its_author(world, status):
    world['target'].status = status
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'
    assert quote_state(world['quoting'], world['quoted_author'])['kind'] == 'card'


def test_private_community_target_is_a_card_only_for_a_member(world):
    from flask_login import AnonymousUserMixin
    world['community'].private = True
    db.session.commit()
    assert quote_state(world['quoting'], AnonymousUserMixin())['kind'] == 'line'
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'
    make_community_member(world['viewer'], world['community'])
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'


def test_banned_community_target_is_a_line(world):
    world['community'].banned = True
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


@pytest.mark.parametrize('change', [{'deleted': True}, {'visibility': VISIBILITY_FOLLOWERS}, {'status': 0}])
def test_a_quoted_comment_is_a_line_when_its_post_is_not_viewable(world, change):
    reply = make_post_reply(world['target'], world['quoted_author'])
    reply.ap_id = f'https://{PEER}/comment/5'
    world['quoting'].quote_ap_id = reply.ap_id
    db.session.commit()
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'
    for name, value in change.items():
        setattr(world['target'], name, value)
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


@pytest.mark.usefixtures('nsfw_shown')
def test_sensitive_target_is_a_line_in_a_restricted_country(world):
    world['target'].nsfw = True
    world['viewer'].hide_nsfw = 0
    assert quote_state(world['quoting'], world['viewer'])['kind'] == 'card'
    with patch('app.quotes.user_in_restricted_country', return_value=True):
        assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_without_a_request_nothing_is_cached_in_g(world):
    g.pop('quote_targets', None)
    assert quote_target(world['quoting']) is world['target']
    assert 'quote_targets' not in g


def test_local_url_with_a_trailing_newline_is_not_an_id(world, app):
    world['quoting'].quote_ap_id = f"{app.config['SERVER_URL']}/post/{world['target'].id}\n"
    assert quote_target(world['quoting']) is None


TEMPLATE = "{% from 'post/_quote_card.html' import render_quote %}{{ render_quote(item) }}"


def logged_in_client(app, user):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


def test_card_renders_author_text_and_link(world, app):
    with app.test_request_context('/'):
        html = render_template_string(TEMPLATE, item=world['quoting'])
    assert 'class="quote_card"' in html and 'the quoted words' not in html  # a titled post shows its title
    assert world['target'].title in html and f"/post/{world['target'].id}" in html


def test_the_line_escapes_the_url(world, app):
    world['quoting'].quote_ap_id = 'https://nowhere.test/a?b=<x>&c="d"'
    with app.test_request_context('/'):
        html = render_template_string(TEMPLATE, item=world['quoting'])
    assert '<x>' not in html and '&lt;x&gt;' in html and 'rel="nofollow ugc"' in html


def test_nothing_renders_without_a_quote(world, app):
    with app.test_request_context('/'):
        assert render_template_string(TEMPLATE, item=world['target']).strip() == ''


def test_card_does_not_nest(world, app):
    world['target'].quote_ap_id = world['quoting'].ap_id  # the quoted post itself quotes something
    db.session.commit()
    with app.test_request_context('/'):
        html = render_template_string(TEMPLATE, item=world['quoting'])
    assert html.count('<blockquote class="quote_card"') == 1 and world['quoting'].quote_ap_id not in html



@pytest.fixture
def csrf_on(app, monkeypatch):
    """The post page renders a reply form whose csrf_token only exists when CSRF is on."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)


@pytest.mark.usefixtures('site', 'csrf_on')
def test_post_page_shows_the_card(world, app):
    response = logged_in_client(app, world['viewer']).get(f"/post/{world['quoting'].id}")
    assert response.status_code == 200 and b'quote_card' in response.data


@pytest.mark.usefixtures('site', 'csrf_on')
def test_post_page_shows_the_card_on_a_comment(world, app):
    reply = make_post_reply(world['target'], world['quoter'], body='replying')
    reply.quote_ap_id = world['target'].ap_id
    db.session.commit()
    response = logged_in_client(app, world['viewer']).get(f"/post/{world['target'].id}")
    assert response.status_code == 200
    comment = BeautifulSoup(response.data, 'html.parser').select_one(f'#comment_{reply.id}')
    assert comment is not None and comment.select_one('.comment_body .quote_card') is not None


@pytest.mark.usefixtures('site')
def test_community_listing_shows_the_card(world, app):
    world['quoting'].body_html = '<p>my take</p>'
    db.session.commit()
    response = logged_in_client(app, world['viewer']).get(f"/c/{world['community'].name}")
    assert response.status_code == 200 and b'quote_card' in response.data


@pytest.mark.usefixtures('site')
def test_a_quote_with_no_body_still_shows_in_the_listing(world, app):
    world['quoting'].body_html = ''
    db.session.commit()
    response = logged_in_client(app, world['viewer']).get(f"/c/{world['community'].name}")
    assert b'quote_card' in response.data


DILLO_EVENT = ("{% from 'themes/dillo/post/post_teaser/_macros.html' import render_event %}"
               "{{ render_event(post, current_user=current_user, locale='en', request=request, user_pronouns={}, reported_posts=[], admin_ids=[], user_flair={}, user_notes={}, moderated_community_ids=[], joined_communities=[], communities_banned_from_list=[]) }}")


def test_dillo_event_teaser_shows_the_quote_of_a_post_with_no_body(world, app):
    world['quoting'].body_html = ''
    db.session.commit()
    with app.test_request_context('/'):
        html = render_template_string(DILLO_EVENT, post=world['quoting'])
    assert 'quote_card' in html and 'post_teaser_article_preview' not in html


def test_a_quoted_comment_with_a_content_warning_shows_the_warning_not_the_body(world):
    reply = make_post_reply(world['target'], world['quoted_author'], body='the hidden words')
    reply.ap_id = f'https://{PEER}/comment/6'
    reply.content_warning = 'spoilers ' * 40
    world['quoting'].quote_ap_id = reply.ap_id
    db.session.commit()
    state = quote_state(world['quoting'], world['viewer'])
    assert state['kind'] == 'card' and 'hidden' not in state['text']
    assert state['text'].startswith('spoilers') and len(state['text']) <= 200


def test_a_titleless_quoted_post_with_a_content_warning_shows_the_warning(world):
    world['target'].title = ''
    world['target'].content_warning = 'gore'
    state = quote_state(world['quoting'], world['viewer'])
    assert state['text'] == 'gore'


TEASER = ("{% from '{theme}post/post_teaser/_macros.html' import render_{kind} %}"
          "{{ render_{kind}(post, blur_content=blur, current_user=current_user, locale='en', request=request, user_pronouns={}, reported_posts=[], admin_ids=[], user_flair={}, user_notes={}, moderated_community_ids=[], joined_communities=[], communities_banned_from_list=[]) }}")
TEASER_KINDS = ['article', 'event', 'link', 'poll', 'image']


def render_teaser(app, theme, kind, post, blur=False):
    source = TEASER.replace('{theme}', theme).replace('{kind}', kind)
    with app.test_request_context('/'):
        return BeautifulSoup(render_template_string(source, post=post, blur=blur), 'html.parser')


@pytest.mark.parametrize('theme', ['', 'themes/dillo/'])
@pytest.mark.parametrize('kind', TEASER_KINDS)
def test_a_teaser_hides_the_card_behind_the_quoting_posts_content_warning(world, app, theme, kind):
    world['quoting'].body_html = '<p>my take</p>'
    assert render_teaser(app, theme, kind, world['quoting']).select_one('.quote_card') is not None
    world['quoting'].content_warning = 'politics'
    assert render_teaser(app, theme, kind, world['quoting']).select_one('.quote_card') is None


@pytest.mark.parametrize('theme', ['', 'themes/dillo/'])
@pytest.mark.parametrize('kind', TEASER_KINDS)
def test_a_teaser_blurs_the_card_with_the_body(world, app, theme, kind):
    world['quoting'].body_html = '<p>my take</p>'
    assert 'blur' not in render_teaser(app, theme, kind, world['quoting']).select_one('.quote_card')['class']
    assert 'blur' in render_teaser(app, theme, kind, world['quoting'], blur=True).select_one('.quote_card')['class']


@pytest.mark.parametrize('theme', ['', 'themes/dillo/'])
def test_a_teaser_blurs_the_line_too(world, app, theme):
    world['quoting'].quote_ap_id = 'https://nowhere.test/1'
    assert 'blur' in render_teaser(app, theme, 'article', world['quoting'], blur=True).select_one('.quote_line')['class']


@pytest.mark.usefixtures('site', 'csrf_on')
def test_a_comments_card_sits_inside_its_content_warning(world, app):
    reply = make_post_reply(world['target'], world['quoter'], body='replying')
    reply.quote_ap_id = world['target'].ap_id
    reply.content_warning = 'politics'
    db.session.commit()
    response = logged_in_client(app, world['viewer']).get(f"/post/{world['target'].id}")
    comment = BeautifulSoup(response.data, 'html.parser').select_one(f'#comment_{reply.id}')
    assert comment.select_one('details.content_warning .quote_card') is not None


def test_a_page_of_cards_costs_a_constant_number_of_queries(world, app):
    from flask_login import login_user
    posts = []
    for n in range(20):
        target = make_post(world['community'], world['quoted_author'], ap_id=f'https://{PEER}/post/t{n}')
        reply = make_post_reply(target, world['quoted_author'], body=f'comment {n}')
        reply.ap_id = f'https://{PEER}/comment/t{n}'
        p = make_post(world['community'], world['quoter'], ap_id=f'https://{PEER}/post/q{n}')
        p.quote_ap_id = target.ap_id if n % 2 else reply.ap_id
        posts.append(p)
    db.session.commit()
    db.session.expire_all()
    posts = [db.session.get(type(p), p.id) for p in posts]
    statements = []
    def listener(*args):
        return statements.append(args[2])
    with app.test_request_context('/'):
        g.storefront = primary_domain()   # a real request has its storefront from before_request, once
        login_user(world['viewer'])
        event.listen(db.engine, 'before_cursor_execute', listener)
        try:
            html = render_template_string("{% from 'post/_quote_card.html' import render_quote %}"
                                          "{% for p in posts %}{{ render_quote(p) }}{% endfor %}", posts=posts)
        finally:
            event.remove(db.engine, 'before_cursor_execute', listener)
    assert html.count('<blockquote class="quote_card"') == 20
    tables = Counter(re.search(r'FROM\s+"?(\w+)', s).group(1) for s in statements)
    assert len(statements) <= 10, f'{len(statements)} statements: {dict(tables)}'


def test_a_requests_viewer_cache_is_kept_per_viewer(world, app):
    world['community'].private = True
    db.session.add(BannedInstances(domain='elsewhere.test'))
    db.session.commit()
    with app.test_request_context('/'):
        assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'
        assert quote_state(world['quoting'], world['quoter'])['kind'] == 'card'  # a member
        assert quote_state(world['quoting'], world['viewer'])['kind'] == 'line'


def test_scan_descends_plain_dicts_but_not_dict_like_objects(world):
    from collections import defaultdict
    from flask import Config
    from app.quotes import _quoting_rows
    quoting = world['quoting']
    reply = make_post_reply(world['target'], world['quoter'])
    reply.quote_ap_id = 'https://elsewhere.test/c/3'
    more_replies = defaultdict(list)
    more_replies[world['community']].append({'comment': reply, 'replies': []})
    config = Config('.')
    config['ROW'] = quoting
    rows = _quoting_rows({'more_replies': more_replies, 'plain': {'key': quoting}, 'config': config})
    assert sorted(r.quote_ap_id for r in rows) == sorted([reply.quote_ap_id, quoting.quote_ap_id])


def test_the_card_style_outranks_the_body_blockquote_style_and_precedes_the_source_map():
    """The specificity of `.post_body blockquote` is (0,1,1), so a bare `.quote_card` (0,1,0) would lose its margin and
    border to it.
    """
    from pathlib import Path
    static = Path(__file__).resolve().parent.parent / 'app' / 'static'
    css = (static / 'styles.css').read_text()
    assert '.quote_card, blockquote.quote_card {' in css and 'blockquote.quote_card .quote_card_meta' in css
    assert 'blockquote.quote_card {' in (static / 'styles.scss').read_text()
    assert css.rstrip().endswith('/*# sourceMappingURL=styles.css.map */')


def test_a_blurred_card_or_line_is_blurred_by_a_style_rule():
    """A teaser puts `blur` on the card inside an item that the viewer blurs. Without a rule for it, the card would show
    plainly.
    """
    import re
    from pathlib import Path
    static = Path(__file__).resolve().parent.parent / 'app' / 'static'
    for name in ('styles.scss', 'styles.css'):
        text = (static / name).read_text()
        rule = re.search(r'\.quote_card\.blur,\s*\.quote_line\.blur\s*\{([^}]*)\}', text)
        assert rule, name
        assert 'filter: blur(var(--spacing-4));' in rule.group(1) and 'user-select: none;' in rule.group(1), name
    assert (static / 'styles.css').read_text().rstrip().endswith('/*# sourceMappingURL=styles.css.map */')
