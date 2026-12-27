"""A quote post's status in the Mastodon API (Mastodon 4.5's `quote`). The quoted post is `accepted` with its status
when the web would show it to the viewer (app.quotes.quote_state) and the API would let them read it. Otherwise the
answer is `unauthorized` for hidden, deleted and unknown posts alike, so a quote reveals nothing. The quoted status's
own quote is shallow (its id), as Mastodon's is.
"""
from itertools import count

import pytest

from app import db
from app.mastodon import ids
from app.oauth_server import tokens
from tests.factories import make_community, make_instance, make_post, make_user

_SERIAL = count(1)


def _remote_post(community, author, quote=None):
    post = make_post(community, author, ap_id=f'https://far.example/post/{next(_SERIAL)}')
    post.quote_ap_id = quote
    db.session.commit()
    return post


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Elk', ['https://app.example/cb'], 'read', None)
    me = make_user(None, 'quotereader', local=True)
    far = make_instance('far.example')
    author = make_user(far, 'farquoter')
    community = make_community('quotes')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read')
    return {'me': me, 'author': author, 'community': community, 'token': access, 'client': app.test_client()}


def _status(world, post):
    response = world['client'].get(f'/api/v1/statuses/{ids.status_id(post)}',
                                   headers={'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def test_a_quote_post_carries_the_status_it_quotes(world):
    quoted = _remote_post(world['community'], world['author'])
    quoting = _remote_post(world['community'], world['author'], quote=quoted.ap_id)
    quote = _status(world, quoting)['quote']
    assert quote['state'] == 'accepted' and quote['quoted_status']['id'] == ids.status_id(quoted)
    assert quote['quoted_status']['quote'] is None


def test_a_quote_of_a_quote_is_shallow(world):
    first = _remote_post(world['community'], world['author'])
    second = _remote_post(world['community'], world['author'], quote=first.ap_id)
    third = _remote_post(world['community'], world['author'], quote=second.ap_id)
    inner = _status(world, third)['quote']['quoted_status']['quote']
    assert inner == {'state': 'accepted', 'quoted_status_id': ids.status_id(first)}


def test_a_quote_not_here_or_deleted_is_unauthorized_as_a_hidden_one_is(world):
    unknown = _remote_post(world['community'], world['author'], quote='https://elsewhere.example/note/1')
    assert _status(world, unknown)['quote'] == {'state': 'unauthorized', 'quoted_status': None}
    gone = _remote_post(world['community'], world['author'])
    gone.deleted = True
    quoting = _remote_post(world['community'], world['author'], quote=gone.ap_id)
    assert _status(world, quoting)['quote'] == {'state': 'unauthorized', 'quoted_status': None}


def test_a_quote_the_viewer_may_not_see_is_unauthorized(world):
    private = make_community('quotesprivate')
    private.private = True
    hidden = _remote_post(private, world['author'])
    quoting = _remote_post(world['community'], world['author'], quote=hidden.ap_id)
    assert _status(world, quoting)['quote'] == {'state': 'unauthorized', 'quoted_status': None}


def test_a_post_that_quotes_nothing_has_no_quote(world):
    assert _status(world, _remote_post(world['community'], world['author']))['quote'] is None


def test_a_quoted_comment_whose_post_is_deleted_is_unauthorized_and_a_hidden_inner_quote_is_shallow(world):
    from tests.factories import make_post_reply
    post = _remote_post(world['community'], world['author'])
    comment = make_post_reply(post, world['author'])
    comment.ap_id = f'https://far.example/comment/{next(_SERIAL)}'
    post.deleted = True
    quoting = _remote_post(world['community'], world['author'], quote=comment.ap_id)
    assert _status(world, quoting)['quote'] == {'state': 'unauthorized', 'quoted_status': None}
    private = make_community('quotesprivate2')
    private.private = True
    hidden = _remote_post(private, world['author'])
    middle = _remote_post(world['community'], world['author'], quote=hidden.ap_id)
    outer = _remote_post(world['community'], world['author'], quote=middle.ap_id)
    inner = _status(world, outer)['quote']['quoted_status']['quote']
    assert inner == {'state': 'unauthorized', 'quoted_status_id': None}


def test_a_quoted_post_the_api_would_not_let_the_viewer_read_is_not_embedded(world, monkeypatch):
    """The web's card rules and the API's read check both gate it. Here only the API's refuses."""
    quoted = _remote_post(world['community'], world['author'])
    quoting = _remote_post(world['community'], world['author'], quote=quoted.ap_id)
    import app.mastodon.statuses as statuses
    real = statuses.readable
    monkeypatch.setattr(statuses, 'readable', lambda row, viewer_id: row.id != quoted.id and real(row, viewer_id))
    assert _status(world, quoting)['quote'] == {'state': 'unauthorized', 'quoted_status': None}
