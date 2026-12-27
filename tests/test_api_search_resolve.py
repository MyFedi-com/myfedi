"""The search, resolve-object and suggestion endpoints of app/api/alpha/utils/misc.py.

`get_resolve_object` tries in turn: something already here by its ActivityPub id, a local url or a `!`, `@` or `~` name,
then a fetch from the other server. A test that gets as far as a fetch or a name search patches it, so nothing leaves
the test. The `api_search_resolve_env` fixture gives `user`, who wrote the post, and `author`, who wrote the comment.
"""
from unittest.mock import patch

import pytest
from flask import current_app, g

from app import db
from app.models import BannedInstances, Community, Feed, Post, PostReply, Site, User
from tests.factories import (make_community, make_local_feed, make_post,
                             make_post_reply, make_user)


def token(user):
    return f'Bearer {user.encode_jwt_token()}'


def local_url(path):
    return f"https://{current_app.config['SERVER_NAME']}{path}"


def test_a_search_needs_both_a_query_and_a_type(app, api_search_resolve_env):
    """Either one alone is refused by name, not with a KeyError."""
    from app.api.alpha.utils.misc import get_search

    user, author, community, post, reply, baseline = api_search_resolve_env

    for data in ({'q': 'anything'}, {'type_': 'Posts'}, {}, None):
        with pytest.raises(Exception) as refused:
            get_search(token(user), data)
        assert str(refused.value) == 'missing parameters for search'


@pytest.mark.parametrize('type_,key', [('Communities', 'communities'),
                                       ('Posts', 'posts'),
                                       ('Url', 'posts'),
                                       ('Users', 'users'),
                                       ('Comments', 'comments')])
def test_a_search_answers_under_the_key_for_its_type(app, api_search_resolve_env, type_, key):
    from app.api.alpha.utils.misc import get_search

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_search(token(user), {'q': '', 'type_': type_})

    assert key in answer
    assert answer['type_'] == ('Posts' if type_ == 'Url' else type_)


def test_the_listing_type_is_passed_on_as_the_type(app, api_search_resolve_env):
    """The list endpoints read `type_` as the listing type, not as the search type."""
    from app.api.alpha.utils.misc import get_search

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.get_post_list',
               return_value={'posts': []}) as listed:
        get_search(token(user), {'q': 'x', 'type_': 'Posts',
                                 'listing_type': 'Local'})

    assert listed.call_args.args[1]['type_'] == 'Local'


def test_a_search_finds_a_post(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_search

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_search(token(user), {'q': post.title, 'type_': 'Posts'})

    assert post.id in [p['post']['id'] for p in answer['posts']]


def test_a_comment_url_that_names_its_community_resolves_to_the_comment(app,
                                                                        api_search_resolve_env):
    """PieFed's own permalinks have this shape. The `/comment/` part must win over the `/c/` part."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(token(user),
                                {'q': local_url(f'/c/general/comment/{reply.id}')})

    assert 'comment' in answer
    assert answer['comment']['comment']['id'] == reply.id


def test_a_community_url_still_resolves_to_the_community(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(token(user), {'q': local_url('/c/general')})

    assert answer['community']['community']['id'] == community.id


def test_a_comment_url_without_a_community_resolves_too(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(
        token(user), {'q': local_url(f'/post/{post.id}/comment/{reply.id}')})

    assert answer['comment']['comment']['id'] == reply.id


def test_a_query_that_is_already_a_known_comment(app, api_search_resolve_env):
    """By its ActivityPub id, which is looked up first."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(token(user), {'q': reply.ap_id})

    assert answer['comment']['comment']['id'] == reply.id


def test_a_deleted_comment_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    reply.deleted = True
    db.session.commit()

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': reply.ap_id})

    assert str(refused.value) == 'No object found.'


def test_a_query_that_is_already_a_known_post(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(token(user), {'q': post.ap_id})

    assert answer['post']['post']['id'] == post.id


def test_a_deleted_post_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    post.user_id = author.id  # its author is still shown a deleted post
    post.deleted = True
    db.session.commit()

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': post.ap_id})

    assert str(refused.value) == 'No object found.'


def test_a_banned_community_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    community.banned = True
    db.session.commit()

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': community.ap_profile_id})

    assert str(refused.value) == 'No object found.'


def test_a_query_that_is_already_a_known_account(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    author.ap_profile_id = local_url(f'/u/{author.user_name}')
    db.session.commit()

    answer = get_resolve_object(token(user), {'q': author.ap_profile_id})

    assert answer['person']['person']['id'] == author.id


@pytest.mark.parametrize('column', ['deleted', 'banned'])
def test_an_account_that_is_gone_is_not_found(app, api_search_resolve_env, column):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    author.ap_profile_id = local_url(f'/u/{author.user_name}')
    setattr(author, column, True)
    db.session.commit()

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': author.ap_profile_id})

    assert str(refused.value) == 'No object found.'


def test_a_query_that_is_already_a_known_feed(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.ap_profile_id = local_url('/f/newsfeed')
    feed.user_id = user.id
    db.session.commit()

    answer = get_resolve_object(token(user), {'q': feed.ap_profile_id})

    assert answer['feed']['id'] == feed.id


def test_a_banned_feed_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.ap_profile_id = local_url('/f/newsfeed')
    feed.user_id = user.id
    feed.banned = True
    db.session.commit()

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': feed.ap_profile_id})

    assert str(refused.value) == 'No object found.'


def test_a_resolve_needs_something_to_resolve(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    for data in ({}, None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), data)
        assert 'missing q parameter' in str(refused.value)


def test_a_query_that_names_no_server_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': 'just some words'})

    assert str(refused.value) == 'No object found.'


@pytest.mark.parametrize('remote', [True, False])
def test_an_anonymous_caller_may_not_resolve_anything(app, api_search_resolve_env, remote):
    """Resolving can fetch and store remote content, so it needs an account, for a local lookup as well as a remote one.
    """
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(None, {'q': 'https://remote.example/c/general' if remote
                                  else local_url('/c/general')})

    assert str(refused.value) == 'incorrect_login'


def test_a_banned_instance_is_not_resolved_from(app, api_search_resolve_env):
    """However the query is addressed, a banned server is not fetched from."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    db.session.add(BannedInstances(domain='nasty.example'))
    db.session.commit()

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': 'https://nasty.example/c/x'})

    assert str(refused.value) == 'No object found.'


def test_a_community_in_bang_notation(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"!general@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_community',
               return_value=community) as searched:
        answer = get_resolve_object(token(user), {'q': name})

    assert answer['community']['community']['id'] == community.id
    assert searched.call_args.args[0] == name


def test_a_person_in_at_notation(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"@{author.user_name}@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_user',
               return_value=author) as searched:
        answer = get_resolve_object(token(user), {'q': name})

    assert answer['person']['person']['id'] == author.id
    assert searched.call_args.args[0] == name.lower()  # the whole handle, so it is looked up on its own domain


def test_a_feed_in_tilde_notation(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    db.session.commit()
    name = f"~newsfeed@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_feed', return_value=feed):
        answer = get_resolve_object(token(user), {'q': name})

    assert answer['feed']['id'] == feed.id


def test_a_name_nobody_answers_to_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"!nosuch@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_community',
               return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': name})

    assert str(refused.value) == 'No object found.'


def test_a_local_post_by_its_url(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(token(user),
                                {'q': local_url(f'/post/{post.id}')})

    assert answer['post']['post']['id'] == post.id


@pytest.mark.parametrize('prefix', ['/post/', '/p/', '/t/'])
def test_every_post_url_shape_this_instance_knows(app, api_search_resolve_env, prefix):
    """Lemmy writes /post/, recent PieFed /p/, and mbin /t/."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_resolve_object(token(user),
                                {'q': local_url(f'{prefix}{post.id}')})

    assert answer['post']['post']['id'] == post.id


def test_a_post_url_with_no_id_in_it(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': local_url('/post/')})

    assert str(refused.value) == 'No object found.'


def test_a_post_that_is_not_here(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': local_url('/post/999999')})

    assert str(refused.value) == 'No object found.'


def test_a_comment_that_is_not_here(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': local_url('/comment/999999')})

    assert str(refused.value) == 'No object found.'


def test_a_local_feed_by_its_url(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_feed', return_value=feed):
        answer = get_resolve_object(token(user), {'q': local_url('/f/newsfeed')})

    assert answer['feed']['id'] == feed.id


def test_a_feed_url_that_names_no_feed(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_feed', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/f/nosuch')})

    assert str(refused.value) == 'No object found.'


def test_a_community_url_that_names_no_community(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_community',
               return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/c/nosuch')})

    assert str(refused.value) == 'No object found.'


def test_a_local_account_by_its_url(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_user',
               return_value=author):
        answer = get_resolve_object(token(user),
                                    {'q': local_url(f'/u/{author.user_name}')})

    assert answer['person']['person']['id'] == author.id


def test_a_user_url_that_names_nobody(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_user', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/u/nosuch')})

    assert str(refused.value) == 'No object found.'


def test_a_person_suggestion_prefers_people_in_the_thread(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_suggestion({'q': f'@{author.user_name[:3]}',
                             'post_id': post.id})

    assert author.lemmy_link() in answer['result']


def test_the_api_passes_post_id_so_people_in_the_thread_come_first(app, api_search_resolve_env, monkeypatch):
    """The request schema drops unknown fields, so `post_id` has to be declared there."""
    user, author, community, post, reply, baseline = api_search_resolve_env
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    prefix = author.user_name[:3]
    for number in range(8):  # better known than the author: without the thread they fill all seven places
        make_user(baseline.instance_local, f'{prefix}busy{number}', local=True).reputation = 100
    db.session.commit()

    def suggested(**extra):
        response = app.test_client().get('/api/alpha/suggest_completion', headers={'Authorization': token(user)},
                                         query_string={'q': f'@{prefix}', **extra})
        assert response.status_code == 200
        return response.get_json()['result']

    assert author.lemmy_link() not in suggested()
    assert author.lemmy_link() in suggested(post_id=post.id)


def _a_thread_replier_under_seven_namesakes(baseline, post, prefix):
    """A replier to `post` whom seven better-known users with the same prefix keep off the list without the thread."""
    for number in range(7):
        make_user(baseline.instance_local, f'{prefix}known{number}', local=True).reputation = 100
    replier = make_user(baseline.instance_local, f'{prefix}replier', local=True)
    reply = make_post_reply(post, replier, body='in the thread')
    db.session.commit()
    return replier, reply


def test_a_post_the_caller_may_not_see_puts_nobody_first(app, api_search_resolve_env):
    """A followers-only post answers as one nobody holds: its repliers are not named for being in it."""
    from app.api.alpha.utils.misc import get_suggestion
    from app.constants import VISIBILITY_FOLLOWERS

    user, author, community, post, reply, baseline = api_search_resolve_env   # user wrote the post, so the caller is author
    replier, _ = _a_thread_replier_under_seven_namesakes(baseline, post, 'seen')
    post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()

    assert replier.lemmy_link() not in get_suggestion({'q': '@seen', 'post_id': post.id}, token(author))['result']
    assert get_suggestion({'q': '@seen', 'post_id': post.id}, token(author)) == \
        get_suggestion({'q': '@seen', 'post_id': 2 ** 31 - 1}, token(author))


def test_a_private_community_post_puts_nobody_first_for_a_non_member(app, api_search_resolve_env):
    """Its comments are its members', so who wrote them is too."""
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env   # author is no member of the post's community
    replier, _ = _a_thread_replier_under_seven_namesakes(baseline, post, 'inner')
    assert replier.lemmy_link() in get_suggestion({'q': '@inner', 'post_id': post.id}, token(author))['result']
    post.community.private = True
    db.session.commit()

    assert get_suggestion({'q': '@inner', 'post_id': post.id}, token(author)) == \
        get_suggestion({'q': '@inner', 'post_id': 2 ** 31 - 1}, token(author))


def test_a_thread_lookup_failure_that_is_no_refusal_is_not_hidden(app, api_search_resolve_env):
    """Only 'not found' and the private-community refusals mean no thread; anything else is a real error."""
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env
    with patch('app.api.alpha.utils.misc.a_post', side_effect=Exception('database is down')):
        with pytest.raises(Exception, match='database is down'):
            get_suggestion({'q': '@anyone', 'post_id': post.id}, token(author))


def test_a_deleted_reply_puts_nobody_first(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env
    replier, gone = _a_thread_replier_under_seven_namesakes(baseline, post, 'gone')
    gone.deleted = True
    db.session.commit()

    assert replier.lemmy_link() not in get_suggestion({'q': '@gone', 'post_id': post.id}, token(author))['result']


def test_a_followers_only_reply_the_caller_may_not_see_puts_nobody_first(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion
    from app.constants import VISIBILITY_FOLLOWERS

    user, author, community, post, reply, baseline = api_search_resolve_env   # user wrote the post and sees what answers it
    replier, hidden = _a_thread_replier_under_seven_namesakes(baseline, post, 'quiet')
    assert replier.lemmy_link() in get_suggestion({'q': '@quiet', 'post_id': post.id}, token(author))['result']
    hidden.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()

    assert replier.lemmy_link() not in get_suggestion({'q': '@quiet', 'post_id': post.id}, token(author))['result']


def test_a_person_suggestion_without_a_thread(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_suggestion({'q': f'@{author.user_name[:3]}'})

    assert author.lemmy_link() in answer['result']


def test_a_person_suggestion_falls_back_to_a_looser_match(app, api_search_resolve_env):
    """The prefix search first, then `%name%` when that finds fewer than seven."""
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env
    somebody = make_user(baseline.instance_local, 'xx_findme_xx', local=True)
    db.session.commit()

    answer = get_suggestion({'q': '@findme'})

    assert somebody.lemmy_link() in answer['result']


def test_a_person_suggestion_stops_at_seven(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env
    for number in range(9):
        make_user(baseline.instance_local, f'samename{number}', local=True)
    db.session.commit()

    answer = get_suggestion({'q': '@samename'})

    assert len(answer['result']) == 7


def test_a_community_suggestion(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_suggestion({'q': '!gen'})

    assert community.lemmy_link()[1:] in answer['result']


def test_a_suggestion_about_neither(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env

    assert get_suggestion({'q': 'general'}) == {'result': []}


def remote(name='faraway', profile_id=None):
    """A community on another server, as the fetch would leave it. Unless `profile_id` is given it matches no url under
    test, because `get_resolve_object` first looks for `ap_profile_id == query` and would never reach the fetch.
    """
    community = make_community(name, host='remote.example')
    community.ap_id = f'{name}@remote.example'
    community.ap_profile_id = profile_id or f'https://remote.example/other/{name}'
    db.session.commit()
    return community


def test_a_remote_community_already_federated_is_answered_locally(app, api_search_resolve_env):
    """Something already federated is not fetched again."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote(profile_id='https://remote.example/c/faraway')

    with patch('app.api.alpha.utils.misc.search_for_community',
               return_value=theirs):
        answer = get_resolve_object(token(user), {'q': '!faraway@remote.example'})

    assert answer['community']['community']['id'] == theirs.id


def test_a_remote_person_already_federated(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = make_user(baseline.instance_remote, 'faraway')
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_user', return_value=theirs):
        answer = get_resolve_object(token(user),
                                    {'q': '@faraway@remote.example'})

    assert answer['person']['person']['id'] == theirs.id


def test_a_remote_feed_already_federated(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_feed', return_value=feed):
        answer = get_resolve_object(token(user), {'q': '~newsfeed@remote.example'})

    assert answer['feed']['id'] == feed.id


def test_a_url_hint_sends_a_community_to_the_actor_fetch(app, api_search_resolve_env):
    """`find_actor_or_create` asks the other server."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.find_actor_or_create',
               return_value=theirs) as fetched:
        answer = get_resolve_object(token(user),
                                    {'q': 'https://remote.example/c/faraway'})

    assert answer['community']['community']['id'] == theirs.id
    fetched.assert_called_once()


def test_a_url_hint_sends_a_person_to_the_actor_fetch(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = make_user(baseline.instance_remote, 'faraway')
    db.session.commit()

    with patch('app.api.alpha.utils.misc.find_actor_or_create',
               return_value=theirs):
        answer = get_resolve_object(token(user),
                                    {'q': 'https://remote.example/u/faraway'})

    assert answer['person']['person']['id'] == theirs.id


def test_a_remote_feed_document_becomes_a_feed(app, api_search_resolve_env):
    """A feed url has none of the `/u/`, `/c/` or `/m/` hints, so the document is fetched rather than the actor."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    feed.ap_profile_id = 'https://remote.example/other/newsfeed'
    db.session.commit()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/f/newsfeed',
                             'type': 'Feed', 'preferredUsername': 'Newsfeed'}):
        with patch('app.api.alpha.utils.misc.actor_json_to_model',
                   return_value=feed):
            answer = get_resolve_object(token(user),
                                        {'q': 'https://remote.example/f/newsfeed'})

    assert answer['feed']['id'] == feed.id


def test_a_document_the_other_server_will_not_hand_over(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user),
                               {'q': 'https://remote.example/thing/1'})

    assert str(refused.value) == 'No object found.'


@pytest.mark.parametrize('document', [{}, {'type': 'Note'},
                                      {'id': 'https://remote.example/x'}])
def test_a_document_missing_what_it_needs(app, api_search_resolve_env, document):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value=document):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert str(refused.value) == 'No object found.'


def test_a_document_that_names_another_url_is_followed(app, api_search_resolve_env):
    """The document's own id is the canonical one, so it is resolved in place of the query."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': post.ap_id}):
        answer = get_resolve_object(token(user),
                                    {'q': 'https://remote.example/thing/1'})

    assert answer['post']['post']['id'] == post.id


@pytest.mark.parametrize('actor_type', ['Person', 'Service', 'Application', 'Group'])
def test_an_actor_document_becomes_an_actor(app, api_search_resolve_env, actor_type):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = make_user(baseline.instance_remote, f'faraway{actor_type}')
    db.session.commit()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x',
                             'type': actor_type,
                             'preferredUsername': 'Faraway'}):
        with patch('app.api.alpha.utils.misc.actor_json_to_model',
                   return_value=theirs) as built:
            answer = get_resolve_object(token(user),
                                        {'q': 'https://remote.example/x'})

    assert answer['person']['person']['id'] == theirs.id
    assert built.call_args.args[1] == 'faraway'


def test_an_actor_document_that_is_a_community(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Group',
                             'preferredUsername': 'Faraway'}):
        with patch('app.api.alpha.utils.misc.actor_json_to_model',
                   return_value=theirs):
            answer = get_resolve_object(token(user),
                                        {'q': 'https://remote.example/x'})

    assert answer['community']['community']['id'] == theirs.id


def test_a_post_document_is_created_in_its_community(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Page'}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=theirs):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=post) as created:
                answer = get_resolve_object(token(user),
                                            {'q': 'https://remote.example/x'})

    assert answer['post']['post']['id'] == post.id
    assert created.call_args.args[3] is theirs


def test_a_comment_document_is_created_too(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Note'}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=theirs):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=reply):
                answer = get_resolve_object(token(user),
                                            {'q': 'https://remote.example/x'})

    assert answer['comment']['comment']['id'] == reply.id


def test_a_document_whose_community_is_named_in_its_audience(app, api_search_resolve_env):
    """With no community known, the audience, cc and to fields are tried in turn until one names a community."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Page',
                             'audience': community.ap_profile_id}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=post) as created:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert created.call_args.args[3].id == community.id


def test_a_document_whose_community_is_in_a_list(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Page',
                             'cc': ['https://www.w3.org/ns#Public',
                                    community.ap_profile_id]}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=post) as created:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert created.call_args.args[3].id == community.id


def test_a_reply_takes_its_community_from_what_it_answers(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Note',
                             'inReplyTo': post.ap_id}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=reply) as created:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert created.call_args.args[3].id == post.community_id


def test_a_reply_to_a_comment_takes_its_community_too(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Note',
                             'inReplyTo': reply.ap_id}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=reply) as created:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert created.call_args.args[3].id == reply.community_id


def test_a_document_with_no_community_anywhere(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Page'}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with pytest.raises(Exception) as refused:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert str(refused.value) == 'No object found.'


def test_a_document_that_cannot_be_created_at_all(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Page'}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=theirs):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=None):
                with pytest.raises(Exception) as refused:
                    get_resolve_object(token(user),
                                       {'q': 'https://remote.example/x'})

    assert str(refused.value) == 'No object found.'


def test_a_reply_whose_parent_is_fetched_first(app, api_search_resolve_env):
    """The parent is resolved and the creation tried once more."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Note',
                             'inReplyTo': post.ap_id}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=theirs):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       side_effect=[None, reply]) as created:
                answer = get_resolve_object(token(user),
                                            {'q': 'https://remote.example/x'})

    assert answer['comment']['comment']['id'] == reply.id
    assert created.call_count == 2


def test_an_actor_document_with_no_name_is_not_found(app, api_search_resolve_env):
    """Every actor type needs a `preferredUsername`, not only a Feed."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x',
                             'type': 'Person'}):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert str(refused.value) == 'No object found.'


def test_a_local_person_addressed_with_this_instances_domain(app, api_search_resolve_env):
    """The whole handle is searched for: a bare name would match that name on every domain."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"@{author.user_name}@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_user',
               return_value=author) as searched:
        get_resolve_object(token(user), {'q': name})

    assert all(call.args[0] == name.lower()
               for call in searched.call_args_list)


def test_a_community_url_with_no_name_in_it(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_community', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/m/')})

    assert str(refused.value) == 'No object found.'


def test_a_community_url_carrying_its_domain(app, api_search_resolve_env):
    """A name that already gives its instance is not given ours as well."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_community',
               return_value=community) as searched:
        get_resolve_object(token(user),
                           {'q': local_url('/c/general@elsewhere.example')})

    assert searched.call_args.args[0] == '!general@elsewhere.example'


def test_a_person_url_carrying_this_instances_domain(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"{author.user_name}@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_user',
               return_value=author) as searched:
        get_resolve_object(token(user), {'q': local_url(f'/u/{name}')})

    assert searched.call_args.args[0] == name.lower()  # `/u/name@host` names its own domain


def test_a_person_url_with_no_name_in_it(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_user', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/u/')})

    assert str(refused.value) == 'No object found.'


def test_a_feed_url_with_no_name_in_it(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.search_for_feed', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/f/')})

    assert str(refused.value) == 'No object found.'


def test_a_feed_in_tilde_notation_that_names_no_feed(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"~nosuch@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_feed', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': name})

    assert str(refused.value) == 'No object found.'


def test_a_feed_url_carrying_its_domain(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_feed',
               return_value=feed) as searched:
        get_resolve_object(token(user),
                           {'q': local_url('/f/newsfeed@elsewhere.example')})

    assert searched.call_args.args[0] == '~newsfeed@elsewhere.example'


def test_a_bang_query_with_no_local_match_is_fetched(app, api_search_resolve_env):
    """The name is searched for here first, then fetched."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = remote()

    with patch('app.api.alpha.utils.misc.search_for_community',
               side_effect=[None, theirs]):
        answer = get_resolve_object(token(user), {'q': '!faraway@remote.example'})

    assert answer['community']['community']['id'] == theirs.id


def test_an_at_query_with_no_local_match_is_fetched(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    theirs = make_user(baseline.instance_remote, 'faraway')
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_user',
               side_effect=[None, theirs]):
        answer = get_resolve_object(token(user), {'q': '@faraway@remote.example'})

    assert answer['person']['person']['id'] == theirs.id


def test_a_tilde_query_with_no_local_match_is_fetched(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    feed.ap_profile_id = 'https://remote.example/other/newsfeed'
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_feed',
               side_effect=[None, feed]):
        answer = get_resolve_object(token(user), {'q': '~newsfeed@remote.example'})

    assert answer['feed']['id'] == feed.id


def test_an_actor_fetch_that_answers_a_feed(app, api_search_resolve_env):
    """`/m/` is mbin's community url, and the fetch can answer with any of the three actor kinds."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    db.session.commit()

    with patch('app.api.alpha.utils.misc.find_actor_or_create',
               return_value=feed):
        answer = get_resolve_object(token(user),
                                    {'q': 'https://remote.example/m/newsfeed'})

    assert answer['feed']['id'] == feed.id


def test_an_actor_fetch_that_finds_nothing_falls_through(app, api_search_resolve_env):
    """The document fetch still runs after it."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.find_actor_or_create',
               return_value=None):
        with patch('app.api.alpha.utils.misc.remote_object_to_json',
                   return_value=None):
            with pytest.raises(Exception) as refused:
                get_resolve_object(token(user),
                                   {'q': 'https://remote.example/c/faraway'})

    assert str(refused.value) == 'No object found.'


def test_a_reply_whose_parent_is_itself_fetched(app, api_search_resolve_env):
    """The parent is not here, so it is resolved first and its community used."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    def fetched(query, retry_delay=3):
        if query == 'https://remote.example/x':
            return {'id': query, 'type': 'Note',
                    'inReplyTo': 'https://remote.example/parent'}
        return {'id': 'https://remote.example/parent', 'type': 'Note'}

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               side_effect=fetched):
        with patch('app.api.alpha.utils.misc.find_community',
                   side_effect=[None, community]):
            with patch('app.api.alpha.utils.misc.create_resolved_object',
                       return_value=reply):
                answer = get_resolve_object(token(user),
                                            {'q': 'https://remote.example/x'})

    assert answer['comment']['comment']['id'] == reply.id


def test_a_suggestion_for_a_name_nobody_has(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env

    assert get_suggestion({'q': '@nobodyatall'}) == {'result': []}


def test_an_anonymous_feed_lookup_carries_empty_lists(app, api_search_resolve_env):
    """Without a caller nothing is subscribed and nothing is blocked."""
    from app.api.alpha.utils.misc import feed_view_arguments

    user, author, community, post, reply, baseline = api_search_resolve_env

    arguments = feed_view_arguments(None)

    assert arguments['user_id'] is None
    assert arguments['subscribed'] == []
    assert arguments['blocked_instance_ids'] == []


def test_a_bare_name_with_no_server_in_it(app, api_search_resolve_env):
    """With no `@server` there is no instance to ask."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': '!general'})

    assert str(refused.value) == 'No object found.'


def test_a_post_url_the_regex_cannot_read(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': local_url('/p/notanumber')})

    assert str(refused.value) == 'No object found.'


def test_a_comment_url_the_regex_cannot_read(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        get_resolve_object(token(user), {'q': local_url('/comment/notanumber')})

    assert str(refused.value) == 'No object found.'


def test_a_local_url_that_is_none_of_the_shapes(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': local_url('/something/else')})

    assert str(refused.value) == 'No object found.'


def test_a_local_feed_already_known_by_its_profile_id(app, api_search_resolve_env):
    """The first lookup answers a feed even when its url does not look like one."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.ap_profile_id = local_url('/other/newsfeed')
    feed.user_id = user.id
    db.session.commit()

    answer = get_resolve_object(token(user), {'q': feed.ap_profile_id})

    assert answer['feed']['id'] == feed.id


def test_a_document_whose_audience_names_nothing_useful(app, api_search_resolve_env):
    """The public address and a followers collection are both skipped."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': 'https://remote.example/x', 'type': 'Page',
                             'to': ['https://www.w3.org/ns#Public',
                                    'https://remote.example/c/x/followers'],
                             'audience': 'https://www.w3.org/ns#Public'}):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with pytest.raises(Exception) as refused:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert str(refused.value) == 'No object found.'


def test_a_reply_whose_parent_cannot_be_resolved_either(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    def fetched(query, retry_delay=3):
        if query == 'https://remote.example/x':
            return {'id': query, 'type': 'Note',
                    'inReplyTo': 'https://remote.example/parent'}
        return None

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               side_effect=fetched):
        with patch('app.api.alpha.utils.misc.find_community',
                   return_value=None):
            with pytest.raises(Exception) as refused:
                get_resolve_object(token(user), {'q': 'https://remote.example/x'})

    assert str(refused.value) == 'No object found.'


def test_a_suggestion_does_not_repeat_somebody(app, api_search_resolve_env):
    """The author is found both in the thread and by the name search."""
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env

    answer = get_suggestion({'q': f'@{author.user_name}', 'post_id': post.id})

    assert answer['result'].count(author.lemmy_link()) == 1


def test_a_remote_comment_url_that_names_its_community(app, api_search_resolve_env):
    """A remote comment permalink must not be fetched as an actor because of its `/c/` part."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.find_actor_or_create') as fetched:
        with patch('app.api.alpha.utils.misc.remote_object_to_json',
                   return_value=None):
            with pytest.raises(Exception):
                get_resolve_object(
                    token(user),
                    {'q': 'https://remote.example/c/faraway/comment/7'})

    fetched.assert_not_called()


def test_a_bare_feed_url_is_given_this_instances_domain(app, api_search_resolve_env):
    """With no `@` it names a feed here, and the lookup is made with the full address."""
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = user.id
    # Not the url under test, which the first lookup would answer.
    feed.ap_profile_id = local_url('/other/newsfeed')
    db.session.commit()

    with patch('app.api.alpha.utils.misc.search_for_feed',
               return_value=feed) as searched:
        get_resolve_object(token(user), {'q': local_url('/f/newsfeed')})

    assert searched.call_args.args[0] == \
        f"~newsfeed@{current_app.config['SERVER_NAME']}"


def test_seven_suggestions_even_when_the_thread_fills_them(app, api_search_resolve_env):
    """The people in the thread are added first, and the cap holds for the name search after them."""
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env
    # Seven from the thread fill the list, so the name search must stop at its first candidate.
    for number in range(7):
        somebody = make_user(baseline.instance_local, f'samename{number}',
                             local=True)
        make_post_reply(post, somebody, body=f'reply {number}')
    for number in range(7, 12):
        make_user(baseline.instance_local, f'samename{number}', local=True)
    db.session.commit()

    answer = get_suggestion({'q': '@samename', 'post_id': post.id})

    assert len(answer['result']) == 7


def test_a_lookalike_domain_is_not_this_instance(app, api_search_resolve_env):
    """`@name@sub.<server>` ends with our domain but is another server, so it is asked for whole, not cut down to our
    own account.
    """
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"@{author.user_name}@sub.{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_user',
               return_value=author) as searched:
        answer = get_resolve_object(token(user), {'q': name})

    assert answer['person']['person']['id'] == author.id
    assert searched.call_args_list[0].args[0] == name.lower()


def test_seven_suggestions_from_the_looser_search_too(app, api_search_resolve_env):
    """The looser search stops at seven too."""
    from app.api.alpha.utils.misc import get_suggestion

    user, author, community, post, reply, baseline = api_search_resolve_env
    # Six names start with the query, which leaves one place. The two that only the looser search finds have the
    # reputation to sort first there, so it fills the place with its first candidate and must stop at the second.
    for number in range(6):
        make_user(baseline.instance_local, f'findme{number}', local=True)
    for number in range(2):
        somebody = make_user(baseline.instance_local, f'xx_findme{number}',
                             local=True)
        somebody.reputation = 100
    db.session.commit()

    answer = get_suggestion({'q': '@findme'})

    assert len(answer['result']) == 7


def test_an_at_query_that_names_nobody_here(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env
    name = f"@nosuch@{current_app.config['SERVER_NAME']}"

    with patch('app.api.alpha.utils.misc.search_for_user',
               return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': name})

    assert str(refused.value) == 'No object found.'


REMOTE_X = 'https://remote.example/x'


def resolve_document(user, document, *, community=None, **patches):
    """Resolve REMOTE_X as `document`, with find_community answering `community`. `patches` replaces any other name in
    app.api.alpha.utils.misc.
    """
    from app.api.alpha.utils.misc import get_resolve_object

    patches.setdefault('remote_object_to_json', lambda query, retry_delay=3: document)
    patches.setdefault('find_community', lambda *a, **k: community)
    with patch.multiple('app.api.alpha.utils.misc', **patches):
        return get_resolve_object(token(user), {'q': REMOTE_X})


@pytest.mark.parametrize('attributed_to', [
    {'id': 'https://remote.example/users/author', 'type': 'Person'},
    [{'id': 'https://remote.example/users/author', 'type': 'Person'}],
    ['https://remote.example/users/author'],
])
def test_an_object_attributed_to_an_actor_on_its_own_host_names_that_author(app, attributed_to):
    """`attributedTo` may be one actor object, a list of them or a list of ids."""
    from app.api.alpha.utils.misc import _own_host_author

    assert _own_host_author({'id': REMOTE_X, 'attributedTo': attributed_to}) == 'https://remote.example/users/author'


def test_an_author_on_another_host_is_not_the_object_s_author(app):
    from app.api.alpha.utils.misc import _own_host_author

    assert _own_host_author({'id': REMOTE_X, 'attributedTo': {'id': 'https://elsewhere.example/u/a',
                                                              'type': 'Person'}}) is None


def test_a_banned_podcasts_episode_is_dropped(app, api_search_resolve_env):
    """A top-level episode whose podcast community is banned is not resolved as a microblog post instead."""
    user, author, community, post, reply, baseline = api_search_resolve_env
    from app.models import Instance
    instance = Instance.query.filter_by(domain='remote.example').first()
    if instance is None:
        instance = Instance(domain='remote.example')
        db.session.add(instance)
        db.session.commit()
    podcast = make_user(instance, 'thepodcast')
    twin = make_community('thepodcast', host='remote.example')
    twin.ap_profile_id = podcast.ap_profile_id
    twin.banned = True
    db.session.commit()

    with pytest.raises(Exception) as refused:
        resolve_document(user, {'id': REMOTE_X, 'type': 'Note', 'attributedTo': podcast.ap_profile_id})

    assert str(refused.value) == 'No object found.'


def test_an_audience_that_is_not_a_community_is_not_taken_for_one(app, api_search_resolve_env):
    """The audience is a post here, so it cannot be the community, and there is no other source."""
    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        resolve_document(user, {'id': REMOTE_X, 'type': 'Page', 'audience': post.ap_id})

    assert str(refused.value) == 'No object found.'


def test_a_parent_that_resolves_to_nothing_gives_no_community(app, api_search_resolve_env):
    from app.api.alpha.utils import misc

    user, author, community, post, reply, baseline = api_search_resolve_env
    real = misc.get_resolve_object

    def only_the_outer_call(auth, data, user_id=None, recursive=False):
        return None if recursive else real(auth, data, user_id, recursive)

    with patch.object(misc, 'get_resolve_object', only_the_outer_call):
        with pytest.raises(Exception) as refused:
            resolve_document(user, {'id': REMOTE_X, 'type': 'Note',
                                    'inReplyTo': 'https://remote.example/parent'})

    assert str(refused.value) == 'No object found.'


def test_an_object_the_caller_may_not_view_is_not_found(app, api_search_resolve_env):
    user, author, community, post, reply, baseline = api_search_resolve_env

    with pytest.raises(Exception) as refused:
        resolve_document(user, {'id': REMOTE_X, 'type': 'Page'}, community=community,
                         create_resolved_object=lambda *a, **k: post, post_refusal=lambda *a, **k: 404)

    assert str(refused.value) == 'No object found.'


def test_a_created_object_that_is_neither_post_nor_reply_is_not_found(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.remote_object_to_json',
               return_value={'id': REMOTE_X, 'type': 'Page'}), \
            patch('app.api.alpha.utils.misc.find_community', return_value=community), \
            patch('app.api.alpha.utils.misc.create_resolved_object', return_value=object()):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': REMOTE_X}, recursive=True)

    assert str(refused.value) == 'No object found.'


@pytest.mark.parametrize('query,finder', [
    ('!faraway@remote.example', 'search_for_community'),
    ('@someone@remote.example', 'search_for_user'),
    ('~somefeed@remote.example', 'search_for_feed'),
])
def test_a_hint_that_finds_nothing_falls_through_to_the_fetch(app, api_search_resolve_env, query, finder):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch(f'app.api.alpha.utils.misc.{finder}', return_value=None), \
            patch('app.api.alpha.utils.misc.find_actor_or_create', return_value=None), \
            patch('app.api.alpha.utils.misc.remote_object_to_json', return_value=None) as asked:
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': query})

    assert str(refused.value) == 'No object found.'
    asked.assert_called_once()


def test_an_actor_fetch_that_answers_something_unexpected_falls_through(app, api_search_resolve_env):
    from app.api.alpha.utils.misc import get_resolve_object

    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.find_actor_or_create', return_value=object()), \
            patch('app.api.alpha.utils.misc.remote_object_to_json', return_value=None):
        with pytest.raises(Exception) as refused:
            get_resolve_object(token(user), {'q': 'https://remote.example/c/faraway'})

    assert str(refused.value) == 'No object found.'


@pytest.mark.parametrize('model', [None, object()])
def test_an_actor_document_that_makes_no_known_actor_falls_through(app, api_search_resolve_env, model):
    """The document is then left with no community to be posted into."""
    user, author, community, post, reply, baseline = api_search_resolve_env

    with patch('app.api.alpha.utils.misc.actor_json_to_model', return_value=model):
        with pytest.raises(Exception) as refused:
            resolve_document(user, {'id': REMOTE_X, 'type': 'Group', 'preferredUsername': 'Faraway'})

    assert str(refused.value) == 'No object found.'


def test_a_suggestion_lists_a_person_once(app, api_search_resolve_env):
    """Two accounts that print as the same handle are one suggestion, not two."""
    from app.api.alpha.utils.misc import get_suggestion
    from app.models import Instance

    user, author, community, post, reply, baseline = api_search_resolve_env
    instance = Instance.query.filter_by(domain='remote.example').first()
    if instance is None:
        instance = Instance(domain='remote.example')
        db.session.add(instance)
        db.session.commit()
    twins = [make_user(instance, 'dupname'), make_user(instance, 'dupname2')]
    for twin in twins:
        twin.ap_id = 'dupname@remote.example'
        make_post_reply(post, twin, body='hi')
    db.session.commit()

    answer = get_suggestion({'q': '@dupname', 'post_id': post.id})

    assert answer['result'].count('dupname@remote.example') == 1
