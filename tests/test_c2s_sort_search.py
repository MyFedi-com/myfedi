"""C2S stage 23 (spec docs/superpowers/specs/2026-12-24-c2s-sort-search-design.md): sorted community posts and joined
posts (R1), sorted comments (R2), search of posts and people (R3), what each read takes (R4), and secure mode (R5)."""
from datetime import timedelta
from itertools import count
from urllib.parse import quote

import pytest

import app.activitypub.actor as activitypub_actor
from app import db
from app.activitypub import c2s
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.feed_levels import QUIET
from app.models import CommunityMember, Site
from app.oauth_server import tokens
from app.utils import utcnow
from tests.factories import make_community, make_community_ban, make_community_member, make_post, make_post_reply, \
    make_user
from app.activitypub import c2s_reading

_SERIAL = count()
AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'c2s23me', local=True, with_keys=True)
    other = make_user(None, 'c2s23other', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    group = make_community('sorting23')
    db.session.commit()
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    return {'me': me, 'other': other, 'group': group, 'app': registered, 'token': statuses,
            'client': app.test_client()}


def _get(world, path, token=None):
    headers = {'Accept': AS}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _json(world, path, token=None) -> dict:
    response = _get(world, path, token or world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _path(url: str) -> str:
    return url.replace('https://test.piefed.local', '')


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _post(world, community=None, *, hours_ago=1.0, ranking=0, score=0, replies=0, active_ago=None, **columns):
    number = next(_SERIAL)
    post = make_post(community or world['group'], world['other'], f'https://test.piefed.local/post/c2s23-{number}',
                     title=f'item {number}')
    post.posted_at = utcnow() - timedelta(hours=hours_ago)
    post.ranking, post.score, post.reply_count = ranking, score, replies
    post.last_active = utcnow() - timedelta(hours=active_ago) if active_ago is not None else post.posted_at
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def _community(world, community=None) -> str:
    return f"/u/{world['me'].user_name}/communities/{(community or world['group']).id}"


def _joined(world) -> str:
    return f"/u/{world['me'].user_name}/timelines/communities"


def _walk(world, path: str) -> list[dict]:
    """Every item of the read at `path`, from its collection's `first` through each `next`."""
    url = _json(world, path)['first']
    items = []
    while url:
        page = _json(world, _path(url))
        items += page['orderedItems']
        url = page.get('next')
    return items


def _ids(items) -> list[str]:
    return [item['object']['id'] for item in items]


# ------------------------------------------------------------------------------------------------------------ R1


@pytest.fixture
def ranked(world):
    """Six posts whose ages, rankings, scores, replies and activity give each sort its own order."""
    return {
        'a': _post(world, hours_ago=2, ranking=50, score=5, replies=1, active_ago=10 / 60),
        'b': _post(world, hours_ago=72, ranking=90, score=20),
        'c': _post(world, hours_ago=240, ranking=10, score=30, replies=2, active_ago=1 / 60),
        'd': _post(world, hours_ago=960, ranking=5, score=40),
        'e': _post(world, hours_ago=9600, ranking=1, score=50),
        'f': _post(world, hours_ago=0.5, ranking=70, score=1),
    }


SORTED = {'hot': 'bfacde', 'new': 'fabcde', 'old': 'edcbaf', 'active': 'ca', 'top_12h': 'af', 'top': 'af',
          'top_1w': 'baf', 'top_1m': 'cbaf', 'top_1y': 'dcbaf', 'top_all': 'edcbaf'}


@pytest.mark.parametrize('sort', list(c2s_reading.POST_SORTS))
def test_each_sort_orders_a_communitys_posts_as_the_website_names_it(world, ranked, sort):
    items = _walk(world, f"{_community(world)}?sort={sort}")
    assert _ids(items) == [ranked[name].public_url() for name in SORTED[sort]]


def test_the_sorts_are_the_websites_ten_in_order():
    assert list(c2s_reading.POST_SORTS) == ['hot', 'active', 'new', 'old', 'top_12h', 'top', 'top_1w', 'top_1m', 'top_1y',
                                    'top_all']
    assert set(c2s_reading.POST_SORTS) == set(SORTED)


def test_a_sorted_read_pages_by_number_and_names_the_next(world, ranked, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 4)
    base = f"https://test.piefed.local{_community(world)}?sort=hot"
    collection = _json(world, f"{_community(world)}?sort=hot")
    assert (collection['type'], collection['id'], collection['first']) == ('OrderedCollection', base, f'{base}&page=1')
    assert collection['sorts'] == list(c2s_reading.POST_SORTS)
    first = _json(world, f"{_community(world)}?sort=hot&page=1")
    assert (first['id'], first['partOf'], first['next']) == (f'{base}&page=1', base, f'{base}&page=2')
    assert _ids(first['orderedItems']) == [ranked[name].public_url() for name in 'bfac']
    second = _json(world, f"{_community(world)}?sort=hot&page=2")
    assert 'next' not in second and _ids(second['orderedItems']) == [ranked[name].public_url() for name in 'de']
    for odd in ('0', 'x', '²', '99999', '-1'):   # not a page it takes: the first
        assert _json(world, f"{_community(world)}?sort=hot&page={odd}")['id'] == f'{base}&page=1'
    assert _json(world, f"{_community(world)}?sort=hot&page=7")['orderedItems'] == []


def test_the_last_numbered_page_names_no_next(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    monkeypatch.setattr('app.activitypub.c2s_reading.TUBE_LAST_PAGE', 2)
    for hours in (1, 2, 3):
        _post(world, hours_ago=hours)
    assert 'next' in _json(world, f"{_community(world)}?sort=new&page=1")
    assert 'next' not in _json(world, f"{_community(world)}?sort=new&page=2")


def test_pinned_posts_come_first(world, ranked):
    pinned = _post(world, hours_ago=5000, ranking=0, score=0, sticky=True)
    for sort in ('hot', 'new', 'old'):
        assert _ids(_walk(world, f"{_community(world)}?sort={sort}"))[0] == pinned.public_url()


def test_without_a_sort_the_read_is_as_before_and_names_the_sorts(world, ranked):
    collection = _json(world, _community(world))
    assert collection['first'] == f"https://test.piefed.local{_community(world)}?page=true"
    assert collection['sorts'] == list(c2s_reading.POST_SORTS)
    assert _ids(_walk(world, _community(world))) == [ranked[name].public_url() for name in 'fabcde']


def test_an_unknown_sort_is_refused(world):
    for odd in ('Hot', 'scaled', 'live', ''):
        _refused(_get(world, f"{_community(world)}?sort={odd}", world['token']), 400, 'unknown sort')
        _refused(_get(world, f"{_joined(world)}?sort={odd}", world['token']), 400, 'unknown sort')


def test_the_joined_posts_sort_over_the_front_page_communities_only(world):
    make_community_member(world['me'], world['group'])
    quiet = make_community('quiet23')
    db.session.commit()
    make_community_member(world['me'], quiet)
    member = CommunityMember.query.filter_by(user_id=world['me'].id, community_id=quiet.id).one()
    member.feed_level = QUIET
    db.session.commit()
    low = _post(world, hours_ago=1, ranking=1)
    high = _post(world, hours_ago=2, ranking=9)
    _post(world, quiet, hours_ago=1, ranking=50)
    _post(world, make_community('elsewhere23'), hours_ago=1, ranking=60)
    collection = _json(world, _joined(world))
    assert collection['sorts'] == list(c2s_reading.POST_SORTS)
    assert _ids(_walk(world, f"{_joined(world)}?sort=hot")) == [high.public_url(), low.public_url()]
    assert _ids(_walk(world, f"{_joined(world)}?sort=new")) == [low.public_url(), high.public_url()]


def test_the_timelines_take_no_sort_and_name_none(world):
    for name in ('following', 'local', 'federated'):
        path = f"/u/{world['me'].user_name}/timelines/{name}"
        assert 'sorts' not in _json(world, path)
        assert _json(world, f"{path}?sort=hot")['type'] == 'OrderedCollection'   # ignored: newest first, as before
        assert _json(world, f"{path}?sort=bogus")['first'] == f"https://test.piefed.local{path}?page=true"


def test_a_sorted_read_is_refused_as_the_read_is(world, ranked):
    stranger, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    follows, _refresh = tokens.issue_token(world['app'], world['me'], 'read:follows')
    assert _get(world, f"{_community(world)}?sort=hot&page=1", stranger).status_code == 403
    assert _get(world, f"{_community(world)}?sort=hot&page=1").status_code == 401
    assert _get(world, f"{_community(world)}?sort=hot&page=1", follows).status_code == 403


# ------------------------------------------------------------------------------------------------------------ R2


def _comment(post, author, *, hours_ago, ranking=0, score=0, parent=None):
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://test.piefed.local/comment/c2s23-{next(_SERIAL)}'
    if parent is not None:
        reply.parent_id, reply.depth = parent.id, (parent.depth or 0) + 1
    reply.posted_at = utcnow() - timedelta(hours=hours_ago)
    reply.ranking, reply.score = ranking, score
    db.session.commit()
    return reply


@pytest.fixture
def thread(world):
    post = _post(world, hours_ago=10)
    early = _comment(post, world['other'], hours_ago=5, ranking=10, score=1)
    answer = _comment(post, world['me'], hours_ago=4, parent=early)
    late = _comment(post, world['other'], hours_ago=1, ranking=2, score=5)
    return {'post': post, 'early': early, 'answer': answer, 'late': late}


def _comments(world, post) -> str:
    return f"/u/{world['me'].user_name}/posts/{post.id}/comments"


@pytest.mark.parametrize('sort, order', [('hot', ['early', 'answer', 'late']), ('top', ['late', 'early', 'answer']),
                                         ('new', ['late', 'early', 'answer']), ('old', ['early', 'answer', 'late'])])
def test_each_comment_sort_orders_each_level_depth_first(world, thread, sort, order):
    items = _walk(world, f"{_comments(world, thread['post'])}?sort={sort}")
    assert _ids(items) == [thread[name].public_url() for name in order]


def test_a_sorted_comments_read_keeps_its_sort_in_every_page(world, thread, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    base = f"https://test.piefed.local{_comments(world, thread['post'])}"
    collection = _json(world, f"{_comments(world, thread['post'])}?sort=top")
    assert (collection['id'], collection['first']) == (f'{base}?sort=top', f'{base}?page=1&sort=top')
    first = _json(world, _path(collection['first']))
    assert (first['id'], first['next']) == (f'{base}?page=1&sort=top', f'{base}?page=2&sort=top')
    second = _json(world, _path(first['next']))
    assert second['prev'] == f'{base}?page=1&sort=top'
    beyond = _json(world, f"{_comments(world, thread['post'])}?page=9&sort=top")
    assert (beyond['orderedItems'], beyond['prev']) == ([], f'{base}?page=2&sort=top')


def test_without_a_sort_comments_are_as_before(world, thread):
    collection = _json(world, _comments(world, thread['post']))
    assert collection['first'] == f"https://test.piefed.local{_comments(world, thread['post'])}?page=1"
    assert _ids(_walk(world, _comments(world, thread['post']))) == \
        [thread[name].public_url() for name in ('early', 'answer', 'late')]


def test_the_comments_read_names_its_sorts_and_the_owners_setting(world, thread):
    collection = _json(world, _comments(world, thread['post']))
    assert collection['sorts'] == ['hot', 'top', 'new', 'old']
    for setting, given in (('top', 'top'), ('old', 'old'), (None, 'hot'), ('scaled', 'hot')):
        world['me'].default_comment_sort = setting
        db.session.commit()
        assert _json(world, _comments(world, thread['post']))['defaultSort'] == given


def test_an_unknown_comment_sort_is_refused(world, thread):
    for odd in ('active', 'top_1w', 'Hot', ''):
        _refused(_get(world, f"{_comments(world, thread['post'])}?sort={odd}", world['token']), 400, 'unknown sort')


# ------------------------------------------------------------------------------------------------------------ R3


def _search(world, query: str) -> str:
    return f"/u/{world['me'].user_name}/search?{query}"


def _found(world, query: str) -> list[dict]:
    return _walk(world, _search(world, query))


def test_the_actor_names_the_search_and_the_terms(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['search'] == f"{document['id']}/search"
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['search'] == {'@id': 'c2s:search', '@type': '@id'}
    assert terms['sorts'] == {'@id': 'c2s:sorts'} and terms['defaultSort'] == {'@id': 'c2s:defaultSort'}


def test_search_finds_posts_here_the_most_relevant_first(world):
    once = _post(world, title='zucchini bread', indexable=True)
    twice = _post(world, title='zucchini zucchini zucchini', body='zucchini fritters', indexable=True)
    _post(world, title='pumpkin bread', indexable=True)
    _post(world, title='zucchini unlisted', indexable=False)
    _post(world, title='zucchini gone', indexable=True, deleted=True)
    found = _found(world, 'type=posts&q=zucchini')
    assert _ids(found) == [twice.public_url(), once.public_url()]
    assert found[0]['type'] == 'Create' and 'saved' in found[0]['object']   # as the timelines list it, with its state


def test_search_leaves_out_the_posts_of_a_community_the_owner_is_banned_from(world):
    """As the website's search does (search.run_search): a ban keeps the community's posts out of what is found."""
    kept = _post(world, title='zqbanned here', indexable=True)
    elsewhere = make_community('banned23')
    db.session.commit()
    _post(world, elsewhere, title='zqbanned there', indexable=True)
    make_community_ban(world['me'], elsewhere)
    assert _ids(_found(world, 'type=posts&q=zqbanned')) == [kept.public_url()]


def test_search_finds_people_here_in_the_websites_order(world):
    quiet = make_user(None, 'zqpersonquiet', local=True)
    busy = make_user(None, 'zqpersonbusy', local=True)
    hidden = make_user(None, 'zqpersonhidden', local=True)
    for person, posts, searchable in ((quiet, 1, True), (busy, 9, True), (hidden, 20, False)):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
        person.searchable, person.post_count = searchable, posts
    db.session.commit()
    found = _found(world, 'type=people&q=zqperson')
    assert [item['id'] for item in found] == [busy.public_url(), quiet.public_url()]
    assert found[0] == c2s_reading.person_item(world['me'], busy)


def test_search_tells_the_directory_the_owner_is_signed_in(world, monkeypatch):
    """A token's request has no web session, so the directory is told who reads: the signed-in owner, who may see
    local-only accounts (what `signed_in` hides is without_local_only_actors' own matter and tests)."""
    person = make_user(None, 'zqsignedin', local=True)
    person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    person.searchable = True
    db.session.commit()
    seen = []
    original = c2s_reading.directory_people

    def watched(*args, **kwargs):
        seen.append(kwargs.get('signed_in'))
        return original(*args, **kwargs)
    monkeypatch.setattr(c2s_reading, 'directory_people', watched)
    assert [item['id'] for item in _found(world, 'type=people&q=zqsignedin')] == [person.public_url()]
    assert seen == [True]


def test_search_pages_by_number(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    # as relevant to the search as each other (the rank ties): the newest first, whatever the rows' stored order
    second = _post(world, title='zqpaged', indexable=True, hours_ago=2)
    first = _post(world, title='zqpaged', indexable=True, hours_ago=1)
    base = f"https://test.piefed.local{_search(world, 'type=posts&q=zqpaged')}"
    collection = _json(world, _search(world, 'type=posts&q=zqpaged'))
    assert (collection['id'], collection['first']) == (base, f'{base}&page=1')
    page = _json(world, _search(world, 'type=posts&q=zqpaged&page=1'))
    assert (page['id'], page['partOf'], page['next']) == (f'{base}&page=1', base, f'{base}&page=2')
    assert _ids(page['orderedItems']) == [first.public_url()]
    last = _json(world, _search(world, 'type=posts&q=zqpaged&page=2'))
    assert 'next' not in last and _ids(last['orderedItems']) == [second.public_url()]


def test_an_empty_query_finds_nothing_and_a_long_one_is_cut(world):
    _post(world, title='zqlong', indexable=True)
    for kind in ('posts', 'people'):
        assert _json(world, _search(world, f'type={kind}&q=%20%20&page=1'))['orderedItems'] == []
        assert _json(world, _search(world, f'type={kind}&page=1'))['orderedItems'] == []
    cut = _json(world, _search(world, f"type=posts&q={quote(' ' + 'x' * 101)}"))
    assert cut['id'].endswith('q=' + 'x' * 99)   # cut to 100 characters, then trimmed


def test_an_unknown_search_type_is_refused(world):
    for odd in ('comments', 'communities', 'Posts', ''):
        _refused(_get(world, _search(world, f'type={odd}&q=x'), world['token']), 400, 'unknown type')
    _refused(_get(world, _search(world, 'q=x'), world['token']), 400, 'unknown type')


def test_search_is_refused_as_the_other_owner_reads_are(world):
    stranger, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    follows, _refresh = tokens.issue_token(world['app'], world['me'], 'read:follows')
    assert _get(world, _search(world, 'type=posts&q=x')).status_code == 401
    assert _get(world, _search(world, 'type=posts&q=x'), 'not-a-token').status_code == 401
    response = _get(world, _search(world, 'type=posts&q=x'), stranger)
    assert response.status_code == 403 and 'search' in response.get_json()['error']
    response = _get(world, _search(world, 'type=posts&q=x'), follows)
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']


def test_a_browser_goes_to_the_websites_search(world):
    response = world['client'].get(_search(world, 'type=posts&q=x'), headers={'Accept': 'text/html'})
    assert response.status_code == 302 and response.headers['Location'].endswith('/search')


# ------------------------------------------------------------------------------------------------------------ R5


def test_secure_modes_minimal_document_names_the_search_and_the_owner_reads_it(world):
    assert 'search' in MINIMAL_ACTOR_FIELDS and 'activitypub.user_search' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}", world['token']).get_json()
    assert document['search'] == f"{world['me'].public_url()}/search"
    post = _post(world, title='zqsecure', indexable=True)
    assert _ids(_found(world, 'type=posts&q=zqsecure')) == [post.public_url()]
    stranger, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    for token in (stranger, None):
        response = _get(world, _search(world, 'type=posts&q=zqsecure&page=1'), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'
