"""Finding people and things: the profile directory (the web's people page's list), suggestions, hashtags followed and
featured, the link timeline, and oEmbed for a post's link.
"""
from datetime import timedelta
from itertools import count

import pytest

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.mastodon import ids
from app.models import Tag, utcnow
from app.oauth_server import tokens
from tests.factories import make_community, make_instance, make_post, make_user

_SERIAL = count()


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'findme', local=True)
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    api_baseline.site.private_instance = False
    db.session.commit()
    return {'me': me, 'token': access, 'client': app.test_client(), 'site': api_baseline.site}


def _call(world, method, path, token=True, **kwargs):
    headers = {'Authorization': f"Bearer {world['token']}"} if token else {}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def _ok(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def test_the_directory_lists_who_chose_to_be_found(world):
    far = make_instance('far.example')
    busy, quiet, hidden = (make_user(None, name, local=True) for name in ('dirbusy', 'dirquiet', 'dirhidden'))
    remote = make_user(far, 'dirremote')
    busy.post_count, quiet.post_count = 50, 1
    quiet.created = utcnow() + timedelta(days=1)
    hidden.searchable = False
    db.session.commit()
    listed = [account['id'] for account in _ok(_call(world, 'get', '/api/v1/directory', token=False))]
    assert str(hidden.id) not in listed and str(remote.id) in listed
    assert listed.index(str(busy.id)) < listed.index(str(quiet.id))
    newest = _ok(_call(world, 'get', '/api/v1/directory', query_string={'order': 'new', 'limit': 1}))
    assert [account['id'] for account in newest] == [str(quiet.id)]
    local = [account['id'] for account in _ok(_call(world, 'get', '/api/v1/directory',
                                                    query_string={'local': 'true', 'limit': 'x'}))]
    assert str(remote.id) not in local and str(busy.id) in local
    offset = _ok(_call(world, 'get', '/api/v1/directory', query_string={'offset': 1, 'limit': 1}))
    assert [account['id'] for account in offset] == listed[1:2]


def test_nobody_is_suggested_and_dismissing_one_is_so_already(world):
    assert _ok(_call(world, 'get', '/api/v1/suggestions')) == []
    assert _ok(_call(world, 'delete', f'/api/v1/suggestions/{world["me"].id}')) == {}


def test_a_hashtag_is_followed_and_featured(world):
    """A banned or unknown one is a 404. The rest is in tests/test_mastodon_featured.py."""
    tag = Tag(name='fedi', display_as='Fedi')
    db.session.add_all([tag, Tag(name='gone', banned=True)])
    db.session.commit()
    for action, field in (('follow', 'following'), ('feature', 'featuring')):
        assert _ok(_call(world, 'post', f'/api/v1/tags/Fedi/{action}'))[field] is True
        assert _call(world, 'post', f'/api/v1/tags/gone/{action}').status_code == 404
    for action in ('unfollow', 'unfeature'):
        entity = _ok(_call(world, 'post', f'/api/v1/tags/fedi/{action}'))
        assert entity['id'] == str(tag.id) and entity['name'] == 'Fedi'
        assert _call(world, 'post', f'/api/v1/tags/nothing/{action}').status_code == 404
    assert entity == {'id': str(tag.id), 'name': 'Fedi', 'url': entity['url'], 'history': [],
                      'following': False, 'featuring': False}
    assert _call(world, 'delete', '/api/v1/featured_tags/5').status_code == 404


def test_the_link_timeline_is_the_posts_linking_it(world):
    community = make_community('links')
    author = make_user(None, 'linker', local=True)
    linking = make_post(community, author, ap_id=f'https://test.piefed.local/post/l{next(_SERIAL)}')
    linking.url = 'https://news.example/story'
    other = make_post(community, author, ap_id=f'https://test.piefed.local/post/l{next(_SERIAL)}')
    other.url = 'https://news.example/other'
    db.session.commit()
    listed = _ok(_call(world, 'get', '/api/v1/timelines/link', query_string={'url': 'https://news.example/story'}))
    assert [status['id'] for status in listed] == [ids.status_id(linking)]
    assert _call(world, 'get', '/api/v1/timelines/link').status_code == 422


def test_oembed_describes_a_post_on_this_domain(world):
    community = make_community('embeds')
    post = make_post(community, make_user(None, 'embedder', local=True), ap_id='https://test.piefed.local/post/e1')
    base = f"https://{world['client'].application.config['SERVER_NAME']}"
    document = _ok(_call(world, 'get', '/api/oembed', token=False, query_string={'url': f'{base}/post/{post.id}'}))
    assert document['type'] == 'rich' and document['title'] == post.title and document['cache_age'] == 86400
    assert document['author_url'] == post.author.public_url()
    for url in ('https://elsewhere.example/post/1', f'{base}/no/such/page', f'{base}/u/embedder', 'ftp://x',
                f'{base}/post/99999999', 'http://[bad'):
        assert _call(world, 'get', '/api/oembed', token=False, query_string={'url': url}).status_code == 404
    post.visibility = VISIBILITY_FOLLOWERS   # its page refuses a reader who may not see it
    db.session.commit()
    assert _call(world, 'get', '/api/oembed', token=False, query_string={'url': f'{base}/post/{post.id}'}) \
        .status_code == 404
