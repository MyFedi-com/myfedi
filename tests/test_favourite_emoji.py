"""Favourite emoji and the emoji search: a member keeps up to 20 favourites in settings, shown first in the reaction
picker, and the picker and the settings page share one search of the custom emoji the site knows.
"""
import pytest
from bs4 import BeautifulSoup
from flask import g

from app import db
from app.emoji_favourites import EMOJI_SEARCH_LIMIT, FAVOURITE_EMOJI_MAX, _token_rank, add_favourite, \
    favourite_emoji, move_favourite, remove_favourite, search_emoji, search_terms
from app.models import Emoji, PostReply, PostVote, User, UserFavouriteEmoji
from app.utils import forget_emoji, set_setting
from tests.conftest import forget_login
from tests.factories import make_community, make_instance, make_post, make_user
from tests.test_account_migration import login
from tests.test_modern_ui import configure
from tests.test_user_feedback import csrf

pytestmark = pytest.mark.usefixtures('site')

PEER = 'toot.example'
MODERN = {'HX-Request': 'true', 'X-PF-UI': 'modern'}


def png(host, name):
    return f'https://{host}/emoji/{name}.png'


@pytest.fixture
def world(app, db_session):
    """Custom emoji of this site, a peer and a trusted instance (one without an image, one with an alias, one with a
    category), and a verified local member.
    """
    forget_emoji()
    ours = make_instance(app.config['SERVER_NAME'], software='piefed')   # row 1: this site's
    assert ours.id == 1
    peer, trusted = make_instance(PEER), make_instance('trusted.example')
    trusted.trusted = True
    make_user(None, 'founder', local=True)
    member = make_user(None, 'member', local=True, with_keys=True)   # keys: an approved account
    member.verified = True
    rows = {}
    for instance, token in ((ours, ':blobcat:'), (peer, ':blobcat_happy:'), (peer, ':happy_blobcat:'),
                            (trusted, ':blobcatheart:'), (peer, ':catjam:'), (peer, ':party_parrot:'),
                            (peer, ':nourl:')):
        host = 'cdn.example' if instance is ours else instance.domain
        rows[token] = Emoji(instance_id=instance.id, token=token, url=None if token == ':nourl:' else png(host, token.strip(':')))
        db.session.add(rows[token])
    rows[':party_parrot:'].aliases = 'celebrate'
    rows[':catjam:'].category = 'Dance'
    db.session.commit()
    yield {'member': member, 'peer': peer, 'trusted': trusted, 'emoji': rows}
    forget_emoji()


def inherited_targets(page):
    """The hx-get elements on `page` with no hx-target of their own but one on an ancestor, which htmx would use."""
    return [str(element)[:120] for element in page.find_all(attrs={'hx-get': True})
            if not element.has_attr('hx-target') and element.find_parent(attrs={'hx-target': True})]


def tokens(found):
    return [emoji.token for emoji in found]


def client_as(app, user):
    """A client signed in as `user`, whoever was signed in before."""
    forget_login()
    g.pop('_login_user', None)
    client = app.test_client()
    login(client, user)
    return client


def soup(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestSearchTerms:
    """How a query is split into terms, and how a token ranks for one."""
    @pytest.mark.parametrize('query, terms', [
        (':BlobCat:', ['blobcat']), ('blob cat', ['blob', 'cat']), ('blob_cat-x', ['blob', 'cat', 'x']),
        ('  ', []), (None, []), ('::', []), ('a' * 60, ['a' * 48]),
    ])
    def test_terms(self, query, terms):
        assert search_terms(query) == terms

    @pytest.mark.parametrize('token, term, rank', [
        ('blobcat', 'blobcat', 0), ('blobcat_happy', 'blob', 1), ('happy_blobcat', 'blob', 2),
        ('happy+blobcat', 'blob', 2), ('catjam', 'jam', 3), ('catjam', 'zzz', 4),
    ])
    def test_token_rank(self, token, term, rank):
        assert _token_rank(token, term) == rank


class TestSearch:
    """Which emoji a search finds, and in what order."""
    def test_nothing_without_terms(self, world):
        assert search_emoji('') == [] and search_emoji(':') == []

    def test_ranked_exact_then_prefix_then_word_then_anywhere(self, world):
        # among prefix matches the trusted instance's comes before a shorter one of another server's
        assert tokens(search_emoji('blobcat')) == [':blobcat:', ':blobcatheart:', ':blobcat_happy:',
                                                   ':happy_blobcat:']
        assert tokens(search_emoji('happy')) == [':happy_blobcat:', ':blobcat_happy:']

    def test_ours_then_trusted_then_others_among_equals(self, app, world):
        peer_copy = Emoji(instance_id=world['peer'].id, token=':blobcatheart:', url=png(PEER, 'heart'))
        ours_copy = Emoji(instance_id=1, token=':blobcatheart:', url=png('cdn.example', 'heart'))
        db.session.add_all([peer_copy, ours_copy])
        db.session.commit()
        found = [e for e in search_emoji('blobcatheart')]
        assert [e.url for e in found] == [png('cdn.example', 'heart'), png('trusted.example', 'blobcatheart'),
                                          png(PEER, 'heart')]

    def test_case_insensitive_and_colons_ignored(self, world):
        assert tokens(search_emoji(':CATJAM:')) == [':catjam:']

    def test_every_term_must_match(self, world):
        assert tokens(search_emoji('blob happy')) == [':blobcat_happy:', ':happy_blobcat:']
        assert search_emoji('blob parrot') == []

    def test_aliases_and_category_match_after_tokens(self, world):
        assert tokens(search_emoji('celebrate')) == [':party_parrot:']
        assert tokens(search_emoji('dance')) == [':catjam:']
        db.session.add(Emoji(instance_id=world['peer'].id, token=':dancer:', url=png(PEER, 'dancer')))
        db.session.commit()
        assert tokens(search_emoji('dance')) == [':dancer:', ':catjam:']

    def test_like_wildcards_are_literal(self, world):
        assert search_emoji('%') == [] and search_emoji('b%t') == []
        assert search_emoji('\\') == []

    def test_no_image_and_filtered_left_out(self, world):
        assert search_emoji('nourl') == []
        set_setting('emoji_filter', PEER)
        forget_emoji()
        assert tokens(search_emoji('blobcat')) == [':blobcat:', ':blobcatheart:']

    def test_the_same_token_and_image_once(self, world):
        db.session.add(Emoji(instance_id=world['trusted'].id, token=':CatJam:', url=png(PEER, 'catjam')))
        db.session.commit()
        assert tokens(search_emoji('catjam')) == [':CatJam:']   # the trusted instance's copy

    def test_limited(self, world):
        db.session.add_all(Emoji(instance_id=world['peer'].id, token=f':many{n}:', url=png(PEER, f'm{n}'))
                           for n in range(EMOJI_SEARCH_LIMIT + 5))
        db.session.commit()
        assert len(search_emoji('many')) == EMOJI_SEARCH_LIMIT
        assert len(search_emoji('many', limit=3)) == 3


class TestFavourites:
    """Adding, ordering and removing a member's favourites."""
    def test_add_in_order_and_refusals(self, world):
        member, emoji = world['member'], world['emoji']
        assert add_favourite(member.id, emoji[':catjam:'].id) == 'added'
        assert add_favourite(member.id, emoji[':blobcat:'].id) == 'added'
        assert add_favourite(member.id, emoji[':catjam:'].id) == 'already'
        assert add_favourite(member.id, emoji[':nourl:'].id) == 'missing'
        assert add_favourite(member.id, 999999) == 'missing'
        assert tokens(favourite_emoji(member.id)) == [':catjam:', ':blobcat:']

    def test_at_most_twenty(self, world):
        member = world['member']
        extra = [Emoji(instance_id=world['peer'].id, token=f':e{n}:', url=png(PEER, f'e{n}'))
                 for n in range(FAVOURITE_EMOJI_MAX + 1)]
        db.session.add_all(extra)
        db.session.commit()
        outcomes = [add_favourite(member.id, emoji.id) for emoji in extra]
        assert outcomes == ['added'] * FAVOURITE_EMOJI_MAX + ['full']
        assert len(favourite_emoji(member.id)) == FAVOURITE_EMOJI_MAX

    def test_filtered_ones_are_kept_but_not_shown_nor_added(self, world):
        member, emoji = world['member'], world['emoji']
        add_favourite(member.id, emoji[':catjam:'].id)
        set_setting('emoji_filter', PEER)
        assert favourite_emoji(member.id) == []
        assert add_favourite(member.id, emoji[':party_parrot:'].id) == 'missing'
        assert UserFavouriteEmoji.query.filter_by(user_id=member.id).count() == 1

    def test_remove_and_move(self, world):
        member, emoji = world['member'], world['emoji']
        for token in (':blobcat:', ':catjam:', ':party_parrot:'):
            add_favourite(member.id, emoji[token].id)
        assert move_favourite(member.id, emoji[':party_parrot:'].id, -1)
        assert tokens(favourite_emoji(member.id)) == [':blobcat:', ':party_parrot:', ':catjam:']
        assert not move_favourite(member.id, emoji[':blobcat:'].id, -1)
        assert not move_favourite(member.id, emoji[':catjam:'].id, 1)
        assert not move_favourite(member.id, 999999, 1)
        assert remove_favourite(member.id, emoji[':party_parrot:'].id)
        assert not remove_favourite(member.id, emoji[':party_parrot:'].id)
        rows = UserFavouriteEmoji.query.filter_by(user_id=member.id).order_by(UserFavouriteEmoji.position).all()
        assert [row.position for row in rows] == [0, 1]
        assert move_favourite(member.id, emoji[':blobcat:'].id, 1)
        assert tokens(favourite_emoji(member.id)) == [':catjam:', ':blobcat:']

    def test_a_removed_emoji_or_account_takes_its_rows(self, world):
        member, emoji = world['member'], world['emoji']
        add_favourite(member.id, emoji[':catjam:'].id)
        add_favourite(member.id, emoji[':blobcat:'].id)
        db.session.execute(Emoji.__table__.delete().where(Emoji.id == emoji[':catjam:'].id))
        db.session.commit()
        assert UserFavouriteEmoji.query.count() == 1
        db.session.execute(User.__table__.delete().where(User.id == member.id))
        db.session.commit()
        assert UserFavouriteEmoji.query.count() == 0


class TestSettingsPage:
    """The settings page: the list, the search box and the form behind their buttons."""
    def test_empty_list_and_the_search_box(self, app, world):
        page = soup(client_as(app, world['member']).get('/user/settings/emoji'))
        assert 'You have no favourite emoji yet' in page.text
        assert 'Your favourites (0 of 20)' in page.text
        box = page.find('input', id='emoji_q')
        assert box['hx-get'] == '/user/settings/emoji' and box['name'] == 'q'
        assert page.find(id='emoji_search_results').find('li') is None
        assert page.find('a', href='/user/settings/emoji')   # the settings nav

    def test_search_results_with_sources_and_states(self, app, world):
        member, emoji = world['member'], world['emoji']
        add_favourite(member.id, emoji[':blobcat:'].id)
        page = soup(client_as(app, member).get('/user/settings/emoji?q=blobcat'))
        results = page.find(id='emoji_search_results')
        rows = {li.find('img')['alt']: li for li in results.find_all('li')}
        assert list(rows) == [':blobcat:', ':blobcatheart:', ':blobcat_happy:', ':happy_blobcat:']
        assert 'In your favourites' in rows[':blobcat:'].text and 'this site' in rows[':blobcat:'].text
        assert rows[':blobcat_happy:'].find('button', value='add') and PEER in rows[':blobcat_happy:'].text
        assert rows[':blobcatheart:'].find('img')['referrerpolicy'] == 'no-referrer'
        favourites = page.find('ol', class_='favourite_emoji_list').find_all('li')
        assert len(favourites) == 1
        buttons = {b['value']: b for b in favourites[0].find_all('button')}
        assert 'disabled' in buttons['up'].attrs and 'disabled' in buttons['down'].attrs

    def test_no_match_and_a_full_list(self, app, world):
        member = world['member']
        assert 'No emoji match “zzz”.' in soup(client_as(app, member).get('/user/settings/emoji?q=zzz')).text
        extra = [Emoji(instance_id=world['peer'].id, token=f':e{n}:', url=png(PEER, f'e{n}'))
                 for n in range(FAVOURITE_EMOJI_MAX)]
        db.session.add_all(extra)
        db.session.commit()
        for row in extra:
            add_favourite(member.id, row.id)
        page = soup(client_as(app, member).get('/user/settings/emoji?q=catjam'))
        assert 'Favourites full' in page.text and page.find('button', value='add') is None

    def post(self, app, user, follow=True, **form):
        """Submit the page's form as `user`, with a CSRF token."""
        client = client_as(app, user)
        g.pop('csrf_token', None)
        form['csrf_token'] = csrf(app, client)
        return client.post('/user/settings/emoji', data=form, follow_redirects=follow)

    def test_add_remove_and_move_through_the_form(self, app, world):
        member, emoji = world['member'], world['emoji']
        response = self.post(app, member, follow=False, action='add', emoji_id=emoji[':catjam:'].id, q='cat')
        assert response.status_code == 302 and response.headers['Location'].endswith('/user/settings/emoji?q=cat')
        assert 'Added to your favourite emoji.' in self.post(app, member, action='add',
                                                             emoji_id=emoji[':blobcat:'].id).get_data(as_text=True)
        assert 'already one of your favourites' in self.post(app, member, action='add',
                                                             emoji_id=emoji[':blobcat:'].id).get_data(as_text=True)
        self.post(app, member, action='up', emoji_id=emoji[':blobcat:'].id)
        assert tokens(favourite_emoji(member.id)) == [':blobcat:', ':catjam:']
        self.post(app, member, action='down', emoji_id=emoji[':blobcat:'].id)
        assert tokens(favourite_emoji(member.id)) == [':catjam:', ':blobcat:']
        assert 'Removed from your favourite emoji.' in self.post(app, member, action='remove',
                                                                 emoji_id=emoji[':catjam:'].id).get_data(as_text=True)
        body = self.post(app, member, action='remove', emoji_id=emoji[':catjam:'].id).get_data(as_text=True)
        assert 'Removed from' not in body
        assert tokens(favourite_emoji(member.id)) == [':blobcat:']
        response = self.post(app, member, follow=False, action='add', emoji_id=emoji[':catjam:'].id)
        assert response.headers['Location'].endswith('/user/settings/emoji')

    @pytest.mark.parametrize('emoji_id', ['', 'x', '0', '-3', str(10 ** 30)])
    @pytest.mark.parametrize('action', ['add', 'remove', 'up', 'down', 'nonsense'])
    def test_a_bad_id_or_action_changes_nothing(self, app, world, emoji_id, action):
        body = self.post(app, world['member'], action=action, emoji_id=emoji_id).get_data(as_text=True)
        assert UserFavouriteEmoji.query.count() == 0
        assert ('That emoji is no longer available.' in body) == (action == 'add')

    def test_a_full_list_says_so(self, app, world, monkeypatch):
        monkeypatch.setattr('app.user.favourite_emoji.add_favourite', lambda *_: 'full')
        body = self.post(app, world['member'], action='add', emoji_id=world['emoji'][':catjam:'].id)
        assert 'the most you can have' in body.get_data(as_text=True)

    def test_csrf_and_sign_in_required(self, app, world):
        client = client_as(app, world['member'])
        assert client.post('/user/settings/emoji', data={'action': 'add', 'emoji_id': 1}).status_code == 400
        forget_login()
        assert app.test_client().get('/user/settings/emoji').status_code == 302

    def test_modern_page_has_it_in_the_nav(self, app, world):
        configure(default_ui='modern')
        response = client_as(app, world['member']).get('/user/settings/emoji')
        assert response.status_code == 200
        page = soup(response)
        assert page.find('html')['class'] == ['m-ui']
        assert page.find('a', href='/user/settings/emoji')


@pytest.fixture
def post(world):
    community = make_community('woodworking')
    return make_post(community, world['member'], 'https://piefed.example/post/1', title='a post')


class TestPicker:
    """The favourites and the search box in the reaction picker, in the classic and the modern interface."""
    def test_classic_shows_favourites_first_the_standard_set_and_the_search(self, app, world, post):
        member, emoji = world['member'], world['emoji']
        add_favourite(member.id, emoji[':catjam:'].id)
        page = soup(client_as(app, member).get(f'/post/{post.id}/emoji_list'))
        categories = [b['data-category'] for b in page.find_all('button', class_='emoji-category')]
        assert categories[:2] == ['favourites', 'popular'] and 'custom' not in categories
        assert page.find('button', class_='emoji-category active')['data-category'] == 'favourites'
        favourites = page.find('div', attrs={'data-category': 'favourites'})
        assert [b['data-emoji'] for b in favourites.find_all('button')] == [':catjam:']
        assert page.find('input', id='emoji_picker_search')['data-url'] == '/emoji/search'
        assert page.find('div', attrs={'data-category': 'search'}) is not None
        assert ':blobcat:' not in page.text  # every other custom emoji is found by search, not listed

    def test_classic_without_favourites_opens_on_popular(self, app, world, post):
        page = soup(client_as(app, world['member']).get(f'/comment/{post.id}/emoji_list'))
        assert page.find('button', class_='emoji-category active')['data-category'] == 'popular'
        assert page.find('div', attrs={'data-category': 'favourites'}) is None
        assert page.find('a', href='/user/settings/emoji')

    def test_modern_fragment_and_panel(self, app, world, post):
        member, emoji = world['member'], world['emoji']
        add_favourite(member.id, emoji[':catjam:'].id)
        configure(default_ui='modern')
        client = client_as(app, member)
        fragment = soup(client.get(f'/post/{post.id}/emoji_list', headers=MODERN))
        assert [b['value'] for b in fragment.find_all('button')] == [':catjam:']
        assert fragment.find('a', href='/user/settings/emoji')
        page = soup(client.get(f'/post/{post.id}'))
        box = page.find('input', class_='m-emoji-search')
        assert box['hx-get'] == '/emoji/search' and box['form'] == f'm-emoji-search-post-{post.id}'
        assert page.find(id=box['form']) is None    # owned by no form: Enter sends nothing
        favourites = page.find('div', class_='m-emoji-favourites')
        assert favourites['hx-target'] == 'this'  # else it uses the form's and replaces the picker
        assert favourites.find_previous_sibling('div', class_='m-emoji-search-results')
        assert favourites.find_next_sibling('div', attrs={'aria-label': 'Popular emoji'})
        assert inherited_targets(page) == []

    def test_no_lazy_load_on_a_modern_post_page_inherits_a_target(self, app, world, post):
        """htmx gives an element without hx-target its nearest ancestor's: a lazy load inside a form that targets its
        whole block would replace that block. Every hx-get on the page names its own target or has none above it."""
        configure(default_ui='modern')
        db.session.add(PostReply(post_id=post.id, user_id=world['member'].id, community_id=post.community_id,
                                 body='a reply', body_html='<p>a reply</p>', depth=0))
        db.session.commit()
        page = soup(client_as(app, world['member']).get(f'/post/{post.id}'))
        assert page.find_all(attrs={'hx-get': True})
        assert inherited_targets(page) == []

    def test_modern_fragment_without_favourites(self, app, world, post):
        configure(default_ui='modern')
        fragment = soup(client_as(app, world['member']).get(f'/post/{post.id}/emoji_list', headers=MODERN))
        assert fragment.find('button') is None and fragment.find('a', href='/user/settings/emoji')


class TestSearchRoute:
    """/emoji/search, which both pickers call."""
    def test_classic_results(self, app, world):
        page = soup(client_as(app, world['member']).get('/emoji/search?q=blobcat'))
        buttons = page.find_all('button', class_='emoji-item')
        assert [b['data-emoji'] for b in buttons][:2] == [':blobcat:', ':blobcatheart:']
        assert buttons[0].find('img')['referrerpolicy'] == 'no-referrer'

    def test_modern_results(self, app, world):
        configure(default_ui='modern')
        page = soup(client_as(app, world['member']).get('/emoji/search?q=catjam', headers=MODERN))
        assert [b['value'] for b in page.find_all('button', attrs={'type': 'submit'})] == [':catjam:']
        assert 'No emoji match' in client_as(app, world['member']).get('/emoji/search?q=zzz', headers=MODERN) \
            .get_data(as_text=True)

    @pytest.mark.parametrize('query', ['', 'zzz'])
    def test_nothing_found(self, app, world, query):
        body = client_as(app, world['member']).get(f'/emoji/search?q={query}').get_data(as_text=True)
        assert 'emoji-item' not in body
        assert ('No emoji match' in body) == bool(query)

    def test_signed_in_and_verified_only(self, app, world):
        forget_login()
        assert app.test_client().get('/emoji/search?q=cat').status_code == 302
        world['member'].verified = False
        db.session.commit()
        assert client_as(app, world['member']).get('/emoji/search?q=cat').status_code == 302


def test_a_local_reaction_with_another_servers_emoji_shows_its_image(world, post):
    db.session.add(PostVote(user_id=world['member'].id, post_id=post.id, author_id=post.user_id, effect=1.0,
                            emoji=':catjam:'))
    db.session.commit()
    post.update_reaction_cache()
    assert [(r['token'], r['url']) for r in post.emoji_reactions] == [(':catjam:', png(PEER, 'catjam'))]


def _react(user, post, emoji=':catjam:'):
    """Store the user's reaction and return the reactions the post then shows."""
    db.session.add(PostVote(user_id=user.id, post_id=post.id, author_id=post.user_id, effect=1.0, emoji=emoji))
    db.session.commit()
    post.update_reaction_cache()
    return [(r['token'], r['url']) for r in post.emoji_reactions]


def test_a_remote_reaction_never_takes_a_third_servers_image(world, post):
    """Only a member here picks from the search. A remote reactor's :catjam: is their own server's, whose image is not
    known.
    """
    remote = make_user(make_instance('elsewhere.example'), 'remote_reactor')
    assert _react(remote, post) == [(':catjam:', '')]


def test_a_local_reaction_skips_a_filtered_image(world, post):
    set_setting('emoji_filter', 'toot.exa')
    assert _react(world['member'], post) == [(':catjam:', '')]


@pytest.mark.parametrize('stored', ['not json', '42', '"cdn.example\\n\\n"'])
def test_a_stored_filter_that_is_not_text_lines_filters_nothing_odd(world, post, stored):
    from app.models import Settings
    db.session.merge(Settings(name='emoji_filter', value=stored))
    db.session.commit()
    assert _react(world['member'], post) == [(':catjam:', png(PEER, 'catjam'))]
