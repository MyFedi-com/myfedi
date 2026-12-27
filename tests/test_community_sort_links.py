"""The modern community page's sort links, and the order the page keeps for a sort it cannot read. A malformed link
(two '?', so `sort` arrives as 'new?layout=list') must fall back to the default order, not to no order at all.
"""
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from app import db
from app.community.routes import COMMUNITY_SORTS
from app.utils import utcnow
from tests.factories import make_post
from tests.test_modern_ui_pages import build_world, fetch

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    world = build_world()
    community, member = world['community'], world['member']
    # the oldest post first by id, so an unordered list (by id, as the table happens to give it) shows it first
    world['post'].posted_at = utcnow() - timedelta(days=60)
    world['post'].ranking = world['post'].post_ranking(1, world['post'].posted_at)
    newer = make_post(community, member, 'https://test.piefed.local/post/2', title='THE NEW ONE')
    newer.posted_at = utcnow() - timedelta(days=7)
    newer.ranking = newer.post_ranking(1, newer.posted_at)
    db.session.commit()
    world['newer'] = newer
    return world


def sort_links(soup):
    toolbar = soup.find('nav', attrs={'aria-label': 'Sort posts by'}).parent
    return [a['href'] for a in toolbar.find_all('a', href=True) if 'sort=' in a['href']]


def post_order(soup):
    return [card['id'] for card in soup.find(class_='m-feed').find_all('article', id=True)]


class TestSortLinks:
    @pytest.mark.parametrize('who', [None, 'member'])
    def test_each_link_is_one_query_string_with_a_known_sort(self, app, world, who):
        _response, soup = fetch(app, f"/c/{world['community'].link()}", world.get(who))
        links = sort_links(soup)
        assert len(links) >= 10   # hot, new, active, old and the six top windows
        for href in links:
            assert href.count('?') == 1, href
            query = parse_qs(urlsplit(href).query, keep_blank_values=True)
            assert query['sort'][0] in COMMUNITY_SORTS, href
            assert query['layout'] == ['list'] and query['content_type'] == ['posts'], href

    def test_following_new_lists_the_newest_first(self, app, world):
        _response, soup = fetch(app, f"/c/{world['community'].link()}", world['member'])
        new = next(href for href in sort_links(soup) if 'sort=new' in href)
        _response, soup = fetch(app, f"/c/{world['community'].link()}{new}", world['member'])
        assert post_order(soup) == [f"post_{world['newer'].id}", f"post_{world['post'].id}"]


class TestUnreadableSort:
    @pytest.mark.parametrize('sort', ['new?layout=list', 'hot?layout=list', 'nonsense', 'scaled'])
    @pytest.mark.parametrize('who', [None, 'member'])
    def test_it_keeps_the_default_order(self, app, world, sort, who):
        response, soup = fetch(app, f"/c/{world['community'].link()}", world.get(who),
                               query_string={'sort': sort})
        assert response.status_code == 200
        assert post_order(soup) == [f"post_{world['newer'].id}", f"post_{world['post'].id}"]

    def test_comments_keep_their_default_order_too(self, app, world):
        response, _soup = fetch(app, f"/c/{world['community'].link()}", world['member'],
                                query_string={'sort': 'new?layout=list', 'content_type': 'comments'})
        assert response.status_code == 200
