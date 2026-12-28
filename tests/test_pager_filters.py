"""The next and previous links of the paged lists keep the search and filters of the page they are on, or the second
page would show something else than the first.

Each view is asked for a middle page of a long list: paging is patched to believe there are more rows than there are,
and render_template to keep the links the view made.
"""
from importlib import import_module
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from flask_sqlalchemy.query import Query

from app import db
from app.community.server_view_list import paginate_union
from app.models import CommunityFlair, Site, Topic
from tests.factories import make_community, make_feed_item, make_instance, make_local_feed, make_user

pytestmark = pytest.mark.usefixtures('site')

MANY = 10 ** 6

LISTS = [
    ('app.domain.routes', '/domains', {'search': 'news'}),
    ('app.domain.routes', '/domains/banned', {'search': 'news'}),
    ('app.tag.routes', '/tags', {'search': 'news'}),
    ('app.tag.routes', '/tags/banned', {'search': 'news'}),
    ('app.admin.routes', '/admin/communities/no-topic', {'search': 'news'}),
    ('app.admin.routes', '/admin/communities/low-quality', {'search': 'news'}),
    ('app.admin.routes', '/admin/communities/un-moderated', {'search': 'news'}),
    ('app.main.routes', '/communities', {'search': 'news', 'faves': 'yes', 'sort_by': 'title asc'}),
    ('app.community.routes', '/c/news', {'flair': 'Question', 'tag': 'storm', 'sort': 'top'}),
    ('app.feed.routes', '/f/news', {'tag': 'storm', 'sort': 'top'}),
    ('app.topic.routes', '/topic/news', {'tag': 'storm', 'sort': 'top'}),
    *(('app.search.routes', '/search',
       {'q': 'storm', 'type': '1', 'language': '7', 'software': 'lemmy', 'sort_by': 'top', 'user_id': '3',
        'community': '!news@test.piefed.local', 'community_id': '1', **more})
      for more in ({'nsfw': 'exclude', 'minimum_upvote': '-2', 'media': '1', 'external': '1'},
                   {'search_for': 'comments'})),
]


@pytest.fixture
def reader(app, db_session):
    """A client signed in as user 1, an admin, on a site with something of each kind named `news`."""
    admin = make_user(make_instance('test.piefed.local', software='piefed'), 'founder', local=True)
    admin.private_key = 'a private key'
    db.session.get(Site, 1).private_instance = False
    community = make_community('news')
    topic = Topic(name='News', machine_name='news', num_communities=1, show_posts_in_children=False)
    feed = make_local_feed('news', public=True, user=admin)
    db.session.add_all([topic, CommunityFlair(community_id=community.id, flair='Question')])
    db.session.commit()
    make_feed_item(feed, community)
    community.topic_id = topic.id
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'], session['_fresh'] = str(admin.id), True
    return client


@pytest.fixture
def long_lists(monkeypatch):
    """Every list has another page after the one asked for."""
    def longer(paginate):
        def paginated(*args, **kwargs):
            page = paginate(*args, **kwargs)
            page.total = MANY
            return page
        return paginated
    monkeypatch.setattr(Query, 'paginate', longer(Query.paginate))
    monkeypatch.setattr('app.community.server_view_list.paginate_union', longer(paginate_union))
    for module in ('app.feed.routes', 'app.topic.routes'):
        monkeypatch.setattr(f'{module}.get_deduped_post_ids', lambda *args, **kwargs: list(range(MANY, MANY + 2000)))


def links(client, module, path, asked):
    """The query arguments of the previous and the next link on page 2 of the list."""
    with patch.object(import_module(module), 'render_template', return_value='rendered') as render:
        response = client.get(path, query_string={'page': 2, **asked})
    assert response.status_code == 200
    return [{name: value for name, [value] in parse_qs(urlsplit(render.call_args.kwargs[link]).query).items()}
            for link in ('prev_url', 'next_url')]


@pytest.mark.parametrize('module, path, asked', LISTS)
def test_both_links_keep_what_was_asked_for(reader, long_lists, module, path, asked):
    before, after = links(reader, module, path, asked)

    assert (before['page'], after['page']) == ('1', '3')
    assert {name: before.get(name) for name in asked} == asked
    assert {name: after.get(name) for name in asked} == asked


@pytest.mark.parametrize('module, path, asked', LISTS)
def test_a_filter_not_asked_for_is_not_added(reader, long_lists, module, path, asked):
    asked = {name: value for name, value in asked.items() if name in ('q', 'search_for')}

    for link in links(reader, module, path, asked):
        assert not {'flair', 'tag', 'faves', 'type', 'language', 'software', 'user_id', 'community', 'community_id',
                    'minimum_upvote', 'media', 'external'} & set(link)
