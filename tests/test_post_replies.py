"""Comment threads, and the routes that act on a single reply: delete, restore, reply, options, report and edit.

Two rules are tested on routes under `/post/<post_id>/comment/<comment_id>`. The comment must belong to the post,
because permissions are tested against the post's community: without that, a moderator of any community could act on a
reply in another one. And a private community's conversation is refused to non-members, as it is on the post page.
"""
from unittest.mock import patch

import pytest

from app import db
from app.constants import POST_TYPE_EVENT, POST_TYPE_POLL
from app.models import (Event, Instance, Language, PostReplyBookmark, Report,
                        Site, User, UserFlair)
from app.utils import utcnow
from tests.factories import (make_community, make_community_member,
                             make_instance, make_poll, make_poll_choice,
                             make_post, make_post_reply, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made on first use."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def csrf(app, client):
    """A CSRF token that `client`'s session accepts."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def rendered(app):
    """A stand-in for `render_template` in the views that set headers on its result, which a plain string has none of.
    """
    return app.response_class('rendered')


def as_user(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def a_reply(post, user, body='a reply', **columns):
    """A reply with `body_html` set. `make_post_reply` leaves it unset, and the reply teaser template fails on None."""
    reply = make_post_reply(post, user, body=body)
    reply.body_html = f'<p>{body}</p>'
    for column, value in columns.items():
        setattr(reply, column, value)
    db.session.commit()
    return reply


def elsewhere(app, name='elsewhere'):
    """A second community with its own post and author, for requests that pair ids from two conversations."""
    community = make_community(name)
    db.session.commit()
    author = make_user(instance(), f'{name}_author', local=True)
    db.session.commit()
    make_community_member(author, community)
    post = make_post(community, author, f'https://test.piefed.local/p/{name}',
                     title=f'a post in {name}')
    db.session.commit()
    return community, post, author


def private_community(app, name='secret'):
    """`elsewhere`, with the community made private."""
    community, post, author = elsewhere(app, name)
    community.private = True
    db.session.commit()
    return community, post, author


def test_a_private_communitys_thread_is_refused_to_a_non_member(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    secret, secret_post, member = private_community(app)
    reply = a_reply(secret_post, member, body='PRIVATEBODY')

    response = as_user(app, outsider).get(
        f'/post/{secret_post.id}/comment/{reply.id}')

    assert response.status_code == 403
    assert b'PRIVATEBODY' not in response.data


def test_a_private_communitys_thread_is_refused_to_an_anonymous_reader(app,
                                                                       post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    secret, secret_post, member = private_community(app)
    reply = a_reply(secret_post, member, body='PRIVATEBODY')

    response = app.test_client().get(
        f'/post/{secret_post.id}/comment/{reply.id}')

    assert response.status_code == 403
    assert b'PRIVATEBODY' not in response.data


def test_a_member_still_reads_their_private_communitys_thread(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    secret, secret_post, member = private_community(app)
    reply = a_reply(secret_post, member, body='PRIVATEBODY')

    response = as_user(app, member).get(
        f'/post/{secret_post.id}/comment/{reply.id}')

    assert response.status_code == 200
    assert b'PRIVATEBODY' in response.data


def test_the_ajax_thread_refuses_a_private_community(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    secret, secret_post, member = private_community(app)
    reply = a_reply(secret_post, member, body='PRIVATEBODY')
    stranger = as_user(app, outsider)

    response = stranger.post(
        f'/post/{secret_post.id}/comment/{reply.id}/ajax/abc',
        data={'csrf_token': csrf(app, stranger)})

    assert response.status_code == 403
    assert b'PRIVATEBODY' not in response.data


def test_the_reply_options_page_refuses_a_private_community(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    secret, secret_post, member = private_community(app)
    reply = a_reply(secret_post, member)

    response = as_user(app, outsider).get(
        f'/post/{secret_post.id}/comment/{reply.id}/options_menu')

    assert response.status_code == 403


def test_the_report_form_refuses_a_private_community(app, post_replies_env):
    """The report page names the post it is about, so it would tell a non-member the title."""
    client, community, post, mod, author, outsider = post_replies_env
    secret, secret_post, member = private_community(app)
    reply = a_reply(secret_post, member)

    response = as_user(app, outsider).get(
        f'/post/{secret_post.id}/comment/{reply.id}/report')

    assert response.status_code == 403
    assert b'a post in secret' not in response.data


def test_a_public_communitys_thread_is_not_refused(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    a_reply(post, author, body='a public reply')

    response = app.test_client().get(
        f'/post/{post.id}/comment/{post.replies[0].id}')

    assert response.status_code == 200
    assert b'a public reply' in response.data


def test_a_comment_from_another_post_is_not_found(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author, body='somewhere else')

    response = client.get(f'/post/{post.id}/comment/{other_reply.id}')

    assert response.status_code == 404
    assert b'somewhere else' not in response.data


def test_a_polls_thread_carries_the_poll(app, post_replies_env):
    """The thread page renders the post above the comment, so a poll post has
    to arrive with its choices and its totals -- and whether the reader has
    already voted."""
    client, community, post, mod, author, outsider = post_replies_env
    post.type = POST_TYPE_POLL
    db.session.commit()
    make_poll(post)
    # Inserted out of order, so that only the query's ordering can put them right.
    make_poll_choice(post, 'no', sort_order=1)
    make_poll_choice(post, 'yes', sort_order=0)
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{reply.id}')

    kwargs = render.call_args.kwargs
    assert [choice.choice_text for choice in kwargs['poll_choices']] == \
        ['yes', 'no']
    assert kwargs['poll_total_votes'] == 0
    assert kwargs['has_voted'] is False


def test_a_poll_post_with_no_poll_row_still_renders(app, post_replies_env):
    """`post.type` and the `Poll` row are separate, so a post that claims to
    be a poll and has no row must not be an exception on the thread page."""
    client, community, post, mod, author, outsider = post_replies_env
    post.type = POST_TYPE_POLL
    db.session.commit()
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        response = client.get(f'/post/{post.id}/comment/{reply.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['poll_choices'] == []


def test_an_events_thread_carries_the_event(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    post.type = POST_TYPE_EVENT
    db.session.add(Event(post_id=post.id, start=utcnow(), end=utcnow(),
                         timezone='UTC'))
    db.session.commit()
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{reply.id}')

    assert render.call_args.kwargs['event'].post_id == post.id


def test_a_nested_comment_carries_its_parent(app, post_replies_env):
    """`parent_id` is what the page uses to offer the way back up the thread."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='parent')
    child = a_reply(post, author, body='child', parent_id=parent.id)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{child.id}')

    assert render.call_args.kwargs['parent_id'] == parent.id


def test_a_deleted_parent_is_not_offered(app, post_replies_env):
    """A removed comment is not a place to navigate to, so the link up is
    dropped rather than pointing at a 404."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='parent', deleted=True)
    child = a_reply(post, author, body='child', parent_id=parent.id)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{child.id}')

    assert render.call_args.kwargs['parent_id'] is None


def test_the_thread_carries_the_communitys_user_flair(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    db.session.add(UserFlair(user_id=author.id, community_id=community.id,
                             flair='bronze'))
    db.session.commit()
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{reply.id}')

    assert render.call_args.kwargs['user_flair'] == {author.id: 'bronze'}


def test_a_deleted_comment_is_hidden_from_ordinary_readers(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True)

    response = as_user(app, outsider).get(
        f'/post/{post.id}/comment/{reply.id}')

    assert response.status_code == 404


def test_a_deleted_comment_is_visible_to_an_admin_with_a_warning(app, post_replies_env):
    """Staff need the page to see what was removed, and the flash says the
    page is not what an ordinary reader sees."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True)
    admin = as_user(app, db.session.get(User, 1))

    with patch('app.post.routes.flash') as flashed:
        response = admin.get(f'/post/{post.id}/comment/{reply.id}')

    assert response.status_code == 200
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'only visible to staff and admins' in messages


@pytest.mark.parametrize('deleted_by_author, expected', [
    (True, 'deleted by the author'),
    (False, 'has been deleted and is only visible'),
])
def test_a_deleted_post_says_who_deleted_it(app, post_replies_env, deleted_by_author,
                                            expected):
    """Two messages, and which one an admin sees is the difference between an
    author withdrawing a post and a moderator removing it."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    post.deleted = True
    post.deleted_by = author.id if deleted_by_author else mod.id
    db.session.commit()
    admin = as_user(app, db.session.get(User, 1))

    with patch('app.post.routes.flash') as flashed:
        admin.get(f'/post/{post.id}/comment/{reply.id}')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert expected in messages


def test_a_banned_communitys_thread_is_not_found(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    community.banned = True
    db.session.commit()

    response = as_user(app, outsider).get(
        f'/post/{post.id}/comment/{reply.id}')

    assert response.status_code == 404


def test_an_unknown_post_or_comment_is_not_found(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    assert client.get(f'/post/9999/comment/{reply.id}').status_code == 404
    assert client.get(f'/post/{post.id}/comment/9999').status_code == 404


def test_the_thread_names_the_moderators(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{reply.id}')

    assert [user.user_name for user in render.call_args.kwargs['mods']] == \
        ['mod']


def test_private_mods_are_not_named(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    community.private_mods = True
    db.session.commit()

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.get(f'/post/{post.id}/comment/{reply.id}')

    assert render.call_args.kwargs['mods'] == []


def test_the_ajax_thread_refuses_a_foreign_comment(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author, body='somewhere else')

    response = client.post(
        f'/post/{post.id}/comment/{other_reply.id}/ajax/abc',
        data={'csrf_token': csrf(app, client)})

    assert response.status_code == 404


def test_the_ajax_thread_renders_the_branch(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, body='the conversation')

    response = client.post(f'/post/{post.id}/comment/{reply.id}/ajax/abc',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 200
    assert b'the conversation' in response.data


def test_the_ajax_thread_hides_private_mods(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    community.private_mods = True
    db.session.commit()

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.post(f'/post/{post.id}/comment/{reply.id}/ajax/abc',
                    data={'csrf_token': csrf(app, client)})

    assert render.call_args.kwargs['mods'] == []


def test_the_ajax_thread_carries_the_user_flair(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    db.session.add(UserFlair(user_id=author.id, community_id=community.id,
                             flair='bronze'))
    db.session.commit()
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        client.post(f'/post/{post.id}/comment/{reply.id}/ajax/abc',
                    data={'csrf_token': csrf(app, client)})

    assert render.call_args.kwargs['user_flair'] == {author.id: 'bronze'}


def test_an_anonymous_ajax_thread_has_no_voting_history(app, post_replies_env):
    """An anonymous reader has no votes to mark and no collapse setting, so
    the branch substitutes empty lists and a fixed threshold."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value=rendered(app)) as render:
        response = app.test_client().post(
            f'/post/{post.id}/comment/{reply.id}/ajax/abc')

    assert response.status_code == 200
    kwargs = render.call_args.kwargs
    assert kwargs['recently_upvoted_replies'] == []
    assert kwargs['recently_downvoted_replies'] == []
    assert kwargs['reply_collapse_threshold'] == -10


def test_an_author_can_delete_their_own_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    token = csrf(app, client)

    with patch('app.post.routes.delete_reply') as deleted:
        response = client.post(
            f'/post/{post.id}/comment/{reply.id}/delete',
            data={'submit': 'Yes', 'csrf_token': token})

    assert response.status_code == 302
    assert deleted.call_args.args[0] == reply.id


def test_a_moderator_removing_a_reply_records_a_reason(app, post_replies_env):
    """A moderator's removal goes through `mod_remove_reply`, not
    `delete_reply`, and carries the reason into the mod log."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    moderator = as_user(app, mod)
    token = csrf(app, moderator)

    with patch('app.post.routes.mod_remove_reply') as removed:
        response = moderator.post(
            f'/post/{post.id}/comment/{reply.id}/delete',
            data={'submit': 'Yes', 'reason': 'off topic',
                  'csrf_token': token})

    assert response.status_code == 302
    assert removed.call_args.args[1] == 'Deleted by mod: off topic'


def test_a_moderator_removing_a_reply_without_a_reason(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    moderator = as_user(app, mod)
    token = csrf(app, moderator)

    with patch('app.post.routes.mod_remove_reply') as removed:
        moderator.post(f'/post/{post.id}/comment/{reply.id}/delete',
                       data={'submit': 'Yes', 'csrf_token': token})

    assert removed.call_args.args[1] == 'Deleted by mod'


def test_deleting_a_chain_takes_the_replies_too(app, post_replies_env):
    """`also_delete_replies` walks `path @> ARRAY[:parent_path]`, which
    matches the reply itself as well as its children."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='parent')
    parent.path = [0, parent.id]
    child = a_reply(post, author, body='child', parent_id=parent.id)
    child.path = [0, parent.id, child.id]
    db.session.commit()
    token = csrf(app, client)

    with patch('app.post.routes.delete_reply') as deleted:
        client.post(f'/post/{post.id}/comment/{parent.id}/delete',
                    data={'submit': 'Yes', 'also_delete_replies': 'y',
                          'csrf_token': token})

    assert sorted(call.args[0] for call in deleted.call_args_list) == \
        sorted([parent.id, child.id])


def test_an_author_deleting_a_chain_leaves_other_peoples_replies(app, post_replies_env):
    """Without moderating, "Delete all my comments in this chain" takes only the author's own: someone else's reply
    under it is neither deleted nor removed."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='parent')
    parent.path = [0, parent.id]
    child = a_reply(post, outsider, body='child', parent_id=parent.id)
    child.path = [0, parent.id, child.id]
    db.session.commit()
    token = csrf(app, client)

    with patch('app.post.routes.delete_reply') as deleted:
        with patch('app.post.routes.mod_remove_reply') as removed:
            client.post(f'/post/{post.id}/comment/{parent.id}/delete',
                        data={'submit': 'Yes', 'also_delete_replies': 'y', 'csrf_token': token})

    assert [call.args[0] for call in deleted.call_args_list] == [parent.id]
    removed.assert_not_called()


def test_a_moderator_deleting_a_chain_removes_other_peoples_replies(app, post_replies_env):
    """The author's own go through `delete_reply`; everyone else's go through
    `mod_remove_reply` with the reason, in the same walk."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, mod, body='parent')
    parent.path = [0, parent.id]
    child = a_reply(post, author, body='child', parent_id=parent.id)
    child.path = [0, parent.id, child.id]
    db.session.commit()
    moderator = as_user(app, mod)
    token = csrf(app, moderator)

    with patch('app.post.routes.delete_reply') as deleted:
        with patch('app.post.routes.mod_remove_reply') as removed:
            moderator.post(
                f'/post/{post.id}/comment/{parent.id}/delete',
                data={'submit': 'Yes', 'also_delete_replies': 'y',
                      'reason': 'off topic', 'csrf_token': token})

    assert [call.args[0] for call in deleted.call_args_list] == [parent.id]
    assert removed.call_args.args[0] == child.id
    assert removed.call_args.args[1] == 'Deleted by mod: off topic'


def test_a_moderator_deleting_a_chain_without_a_reason(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, mod, body='parent')
    parent.path = [0, parent.id]
    child = a_reply(post, author, body='child', parent_id=parent.id)
    child.path = [0, parent.id, child.id]
    db.session.commit()
    moderator = as_user(app, mod)
    token = csrf(app, moderator)

    with patch('app.post.routes.delete_reply'):
        with patch('app.post.routes.mod_remove_reply') as removed:
            moderator.post(
                f'/post/{post.id}/comment/{parent.id}/delete',
                data={'submit': 'Yes', 'also_delete_replies': 'y',
                      'csrf_token': token})

    assert removed.call_args.args[1] == 'Deleted by mod'


def test_a_stranger_cannot_delete_a_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    stranger = as_user(app, outsider)
    token = csrf(app, stranger)

    with patch('app.post.routes.delete_reply') as deleted:
        response = stranger.post(
            f'/post/{post.id}/comment/{reply.id}/delete',
            data={'submit': 'Yes', 'csrf_token': token})

    assert response.status_code == 403
    assert deleted.call_args is None


def test_a_reply_from_another_post_cannot_be_deleted(app, post_replies_env):
    """The user moderates the community of the post in the URL, not the community of the reply."""
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author)
    moderator = as_user(app, mod)
    token = csrf(app, moderator)

    with patch('app.post.routes.delete_reply') as deleted:
        with patch('app.post.routes.mod_remove_reply') as removed:
            response = moderator.post(
                f'/post/{post.id}/comment/{other_reply.id}/delete',
                data={'submit': 'Yes', 'csrf_token': token})

    assert response.status_code == 404
    assert deleted.call_args is None
    assert removed.call_args is None


def test_the_delete_page_asks_first(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.delete_reply') as deleted:
        response = client.get(f'/post/{post.id}/comment/{reply.id}/delete')

    assert response.status_code == 200
    assert deleted.call_args is None


def test_the_delete_page_relabels_the_chain_box_for_an_ordinary_author(app,
                                                                      post_replies_env):
    """A moderator's `also_delete_replies` deletes everyone's replies in the
    chain; an author's deletes only their own, so the label has to say so."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    response = client.get(f'/post/{post.id}/comment/{reply.id}/delete')

    assert b'Delete all my comments in this chain' in response.data
    # bootstrap-flask takes `for` from `field.id`, so the `field_id` that the view gives `Label()` has no effect.
    assert b'for="also_delete_replies"' in response.data


def test_an_author_can_restore_their_own_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=author.id)
    token = csrf(app, client)

    response = client.post(f'/post/{post.id}/comment/{reply.id}/restore',
                           data={'csrf_token': token})

    assert response.status_code == 302
    db.session.refresh(reply)
    assert reply.deleted is False
    assert reply.deleted_by is None


def test_restoring_a_reply_puts_the_counts_back(app, post_replies_env):
    """The counters are maintained by hand on both sides of a delete, so a
    restore that does not raise them leaves the post claiming fewer replies
    than it shows."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=author.id)
    post.reply_count = 0
    author.post_reply_count = 0
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/post/{post.id}/comment/{reply.id}/restore',
                data={'csrf_token': token})

    db.session.refresh(post)
    db.session.refresh(author)
    assert post.reply_count == 1
    assert author.post_reply_count == 1


def test_restoring_a_nested_reply_puts_its_parents_child_count_back(app, post_replies_env):
    """`path` holds every ancestor, and each of them counts this reply among
    its children -- so a restore has to raise all of them, not just the post."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='parent')
    parent.path = [0, parent.id]
    parent.child_count = 0
    child = a_reply(post, author, body='child', parent_id=parent.id,
                    deleted=True, deleted_by=author.id)
    child.path = [0, parent.id, child.id]
    db.session.commit()

    client.post(f'/post/{post.id}/comment/{child.id}/restore',
                data={'csrf_token': csrf(app, client)})

    db.session.refresh(parent)
    assert parent.child_count == 1


def test_restoring_a_top_level_reply_touches_no_parent(app, post_replies_env):
    """A top-level reply's `path` is `[0]` -- the sentinel and nothing else --
    so there is no ancestor whose `child_count` to raise, and the UPDATE is
    skipped rather than run against an empty tuple."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=author.id)
    reply.path = [0]
    db.session.commit()

    response = client.post(f'/post/{post.id}/comment/{reply.id}/restore',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    db.session.refresh(reply)
    assert reply.deleted is False


def test_a_bots_restored_reply_is_not_counted_on_the_post(app, post_replies_env):
    """A bot's replies are kept out of `post.reply_count`, so restoring one
    must not raise a count the delete never lowered."""
    client, community, post, mod, author, outsider = post_replies_env
    author.bot = True
    reply = a_reply(post, author, deleted=True, deleted_by=author.id)
    post.reply_count = 0
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/post/{post.id}/comment/{reply.id}/restore',
                data={'csrf_token': token})

    db.session.refresh(post)
    assert post.reply_count == 0


def test_restoring_in_a_local_community_announces_to_its_remote_members(app,
                                                                        post_replies_env):
    """A local community announces the Undo to every instance with a member
    in it. `following_instances` is that list, and an instance with no inbox
    is skipped rather than queued."""
    client, community, post, mod, author, outsider = post_replies_env
    remote = make_instance('remote.example', software='lemmy')
    remote.inbox = 'https://remote.example/inbox'
    silent = make_instance('silent.example', software='lemmy')
    silent.inbox = None
    db.session.commit()
    subscriber = make_user(remote, 'subscriber')
    quiet = make_user(silent, 'quiet')
    db.session.commit()
    make_community_member(subscriber, community)
    make_community_member(quiet, community)
    reply = a_reply(post, author, deleted=True, deleted_by=author.id)

    with patch('app.post.routes.send_to_remote_instance') as announced:
        client.post(f'/post/{post.id}/comment/{reply.id}/restore',
                    data={'csrf_token': csrf(app, client)})

    assert [call.args[0] for call in announced.call_args_list] == [remote.id]


def test_a_reply_in_another_community_cannot_be_restored(app, post_replies_env):
    """Otherwise a moderator of any community could undo another community's removal, by pairing their own post id with
    its comment id.
    """
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author, deleted=True,
                          deleted_by=other_author.id)
    moderator = as_user(app, mod)
    token = csrf(app, moderator)

    response = moderator.post(
        f'/post/{post.id}/comment/{other_reply.id}/restore',
        data={'csrf_token': token})

    assert response.status_code == 404
    db.session.refresh(other_reply)
    assert other_reply.deleted is True


def test_a_moderator_can_restore_a_reply_in_their_own_community(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=mod.id)
    moderator = as_user(app, mod)

    moderator.post(f'/post/{post.id}/comment/{reply.id}/restore',
                   data={'csrf_token': csrf(app, moderator)})

    db.session.refresh(reply)
    assert reply.deleted is False


def remote_community(app, name='faraway'):
    """A community this instance does not host, so the restore route takes the
    `send_post_request` branch rather than the announce loop."""
    community = make_community(name, host='remote.example')
    community.ap_id = f'{name}@remote.example'
    community.ap_inbox_url = f'https://remote.example/c/{name}/inbox'
    db.session.commit()
    return community


def test_a_moderator_undoing_a_mod_removal_says_so_to_the_remote_community(
        app, post_replies_env):
    """`was_mod_deletion` is read from `deleted_by` -- a removal by anyone
    other than the author -- and it puts `summary: "Deleted by mod"` on the
    Undo. Without that the remote community cannot tell an author's change of
    mind from a moderation decision being reversed."""
    client, community, post, mod, author, outsider = post_replies_env
    faraway = remote_community(app)
    make_community_member(mod, faraway, is_moderator=True)
    remote_post = make_post(faraway, author, 'https://remote.example/p/1',
                            title='a remote post')
    db.session.commit()
    reply = a_reply(remote_post, author, deleted=True, deleted_by=mod.id)
    moderator = as_user(app, mod)

    with patch('app.post.routes.send_post_request') as sent:
        moderator.post(
            f'/post/{remote_post.id}/comment/{reply.id}/restore',
            data={'csrf_token': csrf(app, moderator)})

    assert sent.call_args.args[1]['object']['summary'] == 'Deleted by mod'


def test_an_authors_own_undo_carries_no_moderation_summary(app, post_replies_env):
    """The other side of `was_mod_deletion`: an author restoring what they
    deleted themselves is not reversing a moderation decision."""
    client, community, post, mod, author, outsider = post_replies_env
    faraway = remote_community(app)
    remote_post = make_post(faraway, author, 'https://remote.example/p/1',
                            title='a remote post')
    db.session.commit()
    reply = a_reply(remote_post, author, deleted=True, deleted_by=author.id)

    with patch('app.post.routes.send_post_request') as sent:
        client.post(f'/post/{remote_post.id}/comment/{reply.id}/restore',
                    data={'csrf_token': csrf(app, client)})

    assert 'summary' not in sent.call_args.args[1]['object']


def test_a_stranger_cannot_restore_a_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=mod.id)
    stranger = as_user(app, outsider)

    stranger.post(f'/post/{post.id}/comment/{reply.id}/restore',
                  data={'csrf_token': csrf(app, stranger)})

    db.session.refresh(reply)
    assert reply.deleted is True


def test_the_author_cannot_undo_a_moderators_removal(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=mod.id)
    token = csrf(app, client)

    response = client.post(f'/post/{post.id}/comment/{reply.id}/restore',
                           data={'csrf_token': token})

    assert response.status_code == 403
    db.session.refresh(reply)
    assert reply.deleted is True
    assert reply.deleted_by == mod.id


def test_restoring_is_not_a_get(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True, deleted_by=author.id)

    response = client.get(f'/post/{post.id}/comment/{reply.id}/restore')

    assert response.status_code == 405
    db.session.refresh(reply)
    assert reply.deleted is True


def test_the_reply_form_renders(app, post_replies_env):
    """`add_reply` is the form served when JavaScript is off, so it carries
    the comment being replied to and defaults to notifying its author."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, body='the parent')

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/post/{post.id}/comment/{reply.id}/reply')

    assert response.status_code == 200
    kwargs = render.call_args.kwargs
    assert kwargs['comment'].id == reply.id
    assert kwargs['form'].notify_author.data is True


def test_the_reply_form_refuses_a_parent_from_another_post(app, post_replies_env):
    """Otherwise the new reply would hang from a parent in a different community from the one whose permissions were
    checked.
    """
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author)

    response = client.get(
        f'/post/{post.id}/comment/{other_reply.id}/reply')

    assert response.status_code == 404


def test_a_banned_account_cannot_reach_the_reply_form(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    author.banned = True
    db.session.commit()

    response = client.get(f'/post/{post.id}/comment/{reply.id}/reply')

    assert response.status_code == 302
    assert '/post/' not in response.headers['Location']


def test_an_account_banned_from_commenting_cannot_reach_the_reply_form(app,
                                                                      post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    author.ban_comments = True
    db.session.commit()

    response = client.get(f'/post/{post.id}/comment/{reply.id}/reply')

    assert response.status_code == 302


def test_the_reply_form_is_closed_when_comments_are_disabled(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    post.comments_enabled = False
    db.session.commit()

    with patch('app.post.routes.flash') as flashed:
        response = client.get(f'/post/{post.id}/comment/{reply.id}/reply')

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Comments have been disabled' in messages


def test_the_reply_form_hides_private_mods(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    community.private_mods = True
    db.session.commit()

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/post/{post.id}/comment/{reply.id}/reply')

    assert render.call_args.kwargs['mods'] == []


def test_you_cannot_reply_to_somebody_who_blocked_you(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, mod)
    from app.models import UserBlock
    db.session.add(UserBlock(blocker_id=mod.id, blocked_id=author.id))
    db.session.commit()

    with patch('app.post.routes.flash') as flashed:
        response = client.get(f'/post/{post.id}/comment/{reply.id}/reply')

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'You cannot reply to' in messages


def test_posting_a_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='the parent')
    english = Language.query.filter_by(code='en').one()
    token = csrf(app, client)
    made = a_reply(post, author, body='the new one', parent_id=parent.id)
    made.depth = 1

    with patch('app.post.routes.make_reply', return_value=made) as make:
        response = client.post(
            f'/post/{post.id}/comment/{parent.id}/reply',
            data={'body': 'the new one', 'notify_author': 'y',
                  'language_id': str(english.id), 'submit': 'Comment',
                  'csrf_token': token})

    assert response.status_code == 302
    assert make.call_args.args[2] == parent.id


def test_a_deep_reply_redirects_to_its_own_thread_page(app, post_replies_env):
    """Past `THREAD_CUTOFF_DEPTH` the post page no longer renders the comment,
    so the redirect goes to the continue-discussion page of its parent."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='the parent')
    english = Language.query.filter_by(code='en').one()
    token = csrf(app, client)
    made = a_reply(post, author, body='deep', parent_id=parent.id)
    made.depth = 99

    with patch('app.post.routes.make_reply', return_value=made):
        response = client.post(
            f'/post/{post.id}/comment/{parent.id}/reply',
            data={'body': 'deep', 'notify_author': 'y',
                  'language_id': str(english.id), 'submit': 'Comment',
                  'csrf_token': token})

    assert response.headers['Location'] == \
        f'/post/{post.id}/comment/{parent.id}'


def test_a_refused_reply_says_why(app, post_replies_env):
    """`make_reply` raises for a refusal -- a banned account, a closed
    community -- and the reason is put in front of the person rather than
    becoming a 500."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='the parent')
    parent.depth = 1
    english = Language.query.filter_by(code='en').one()
    db.session.commit()
    token = csrf(app, client)

    with patch('app.post.routes.make_reply',
               side_effect=Exception('you are banned from this community')):
        with patch('app.post.routes.flash') as flashed:
            response = client.post(
                f'/post/{post.id}/comment/{parent.id}/reply',
                data={'body': 'rejected', 'notify_author': 'y',
                      'language_id': str(english.id), 'submit': 'Comment',
                      'csrf_token': token})

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'you are banned from this community' in messages


def test_a_refused_deep_reply_goes_back_to_the_thread_page(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    grandparent = a_reply(post, author, body='grandparent')
    parent = a_reply(post, author, body='the parent',
                     parent_id=grandparent.id)
    parent.depth = 99
    english = Language.query.filter_by(code='en').one()
    db.session.commit()
    token = csrf(app, client)

    with patch('app.post.routes.make_reply', side_effect=Exception('nope')):
        response = client.post(
            f'/post/{post.id}/comment/{parent.id}/reply',
            data={'body': 'rejected', 'notify_author': 'y',
                  'language_id': str(english.id), 'submit': 'Comment',
                  'csrf_token': token})

    assert response.headers['Location'] == \
        f'/post/{post.id}/comment/{grandparent.id}'


def test_the_reply_options_page(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        response = client.get(
            f'/post/{post.id}/comment/{reply.id}/options_menu')

    assert response.status_code == 200
    assert render.call_args.kwargs['post_reply'].id == reply.id


def test_the_options_page_knows_about_a_bookmark(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    db.session.add(PostReplyBookmark(user_id=author.id,
                                     post_reply_id=reply.id))
    db.session.commit()

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/post/{post.id}/comment/{reply.id}/options_menu')

    assert render.call_args.kwargs['existing_bookmark'] is not None


def test_somebody_elses_bookmark_is_not_shown(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    db.session.add(PostReplyBookmark(user_id=outsider.id,
                                     post_reply_id=reply.id))
    db.session.commit()

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/post/{post.id}/comment/{reply.id}/options_menu')

    assert not render.call_args.kwargs['existing_bookmark']


def test_the_options_page_refuses_a_foreign_comment(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author)

    response = client.get(
        f'/post/{post.id}/comment/{other_reply.id}/options_menu')

    assert response.status_code == 404


def test_a_deleted_reply_has_no_options_for_an_anonymous_visitor(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True)

    response = app.test_client().get(
        f'/post/{post.id}/comment/{reply.id}/options_menu')

    assert response.status_code == 404


def test_a_deleted_reply_still_has_options_for_a_logged_in_reader(app, post_replies_env):
    """Only the anonymous case is refused -- the author and the moderators
    reach the menu because that is where the restore link lives."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, deleted=True)

    response = client.get(f'/post/{post.id}/comment/{reply.id}/options_menu')

    assert response.status_code == 200


def test_reporting_a_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    reporter = as_user(app, outsider)
    token = csrf(app, reporter)

    response = reporter.post(
        f'/post/{post.id}/comment/{reply.id}/report',
        data={'reasons': ['1'], 'description': 'spam', 'submit': 'Report',
              'csrf_token': token})

    assert response.status_code == 302
    report = Report.query.one()
    assert report.suspect_post_reply_id == reply.id
    assert report.reporter_id == outsider.id


def test_a_reply_whose_reports_are_ignored_says_so(app, post_replies_env):
    """`reports == -1` is how a moderator says the reports on this comment
    have been assessed, so a further one is dropped rather than filed."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, reports=-1)
    reporter = as_user(app, outsider)
    token = csrf(app, reporter)

    with patch('app.post.routes.flash') as flashed:
        response = reporter.post(
            f'/post/{post.id}/comment/{reply.id}/report',
            data={'reasons': ['1'], 'description': 'spam',
                  'submit': 'Report', 'csrf_token': token})

    assert response.status_code == 302
    assert Report.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'already been reported' in messages


def test_the_report_page_warns_when_the_reports_are_already_assessed(app,
                                                                    post_replies_env):
    """`reports == -1` is set when a moderator decides to ignore further
    reports on a comment, and the form says so before it is filled in -- not
    only after it is sent."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, reports=-1)

    with patch('app.post.routes.flash') as flashed:
        client.get(f'/post/{post.id}/comment/{reply.id}/report')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Moderators have already assessed reports' in messages


def test_the_report_page_does_not_warn_about_an_ordinary_comment(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.flash') as flashed:
        client.get(f'/post/{post.id}/comment/{reply.id}/report')

    assert flashed.call_args_list == []


def test_the_report_form_defaults_to_reporting_remotely(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/post/{post.id}/comment/{reply.id}/report')

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].report_remote.data is True


def test_the_report_form_refuses_a_foreign_comment(app, post_replies_env):
    """A report is filed against the reply and routed to `post.community`'s
    moderators, so a mismatch sends a community a report about content that is
    not theirs."""
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author)

    response = client.get(f'/post/{post.id}/comment/{other_reply.id}/report')

    assert response.status_code == 404


def test_an_author_can_edit_their_own_reply(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, body='before')

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/post/{post.id}/comment/{reply.id}/edit')

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].body.data == 'before'


def test_nobody_else_can_edit_a_reply(app, post_replies_env):
    """`post_reply.user_id == current_user.id` -- editing is the author's
    alone, even for a moderator, because the text is attributed to them."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)
    moderator = as_user(app, mod)

    response = moderator.get(f'/post/{post.id}/comment/{reply.id}/edit')

    assert response.status_code == 401


def test_the_distinguished_box_is_for_moderators(app, post_replies_env):
    """A distinguished comment is marked as speaking for the moderators, so
    the box is disabled for everyone else."""
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/post/{post.id}/comment/{reply.id}/edit')

    assert render.call_args.kwargs['form'].distinguished.render_kw == {
        'disabled': True}


def test_a_moderator_editing_their_own_reply_may_distinguish_it(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, mod)
    moderator = as_user(app, mod)

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        moderator.get(f'/post/{post.id}/comment/{reply.id}/edit')

    assert render.call_args.kwargs['form'].distinguished.render_kw is None


def test_the_edit_form_carries_the_parent_comment(app, post_replies_env):
    """The page shows what is being replied to, so a nested reply has to
    arrive with its parent."""
    client, community, post, mod, author, outsider = post_replies_env
    parent = a_reply(post, author, body='parent')
    child = a_reply(post, author, body='child', parent_id=parent.id)

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/post/{post.id}/comment/{child.id}/edit')

    assert render.call_args.kwargs['comment'].id == parent.id


def test_a_top_level_reply_has_no_parent_comment(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author)

    with patch('app.post.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/post/{post.id}/comment/{reply.id}/edit')

    assert render.call_args.kwargs['comment'] is None


def test_the_edit_form_refuses_a_foreign_comment(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    other_community, other_post, other_author = elsewhere(app)
    other_reply = a_reply(other_post, other_author)

    response = client.get(f'/post/{post.id}/comment/{other_reply.id}/edit')

    assert response.status_code == 404


def test_saving_an_edit(app, post_replies_env):
    client, community, post, mod, author, outsider = post_replies_env
    reply = a_reply(post, author, body='before')
    token = csrf(app, client)

    english = Language.query.filter_by(code='en').one()

    with patch('app.post.routes.edit_reply') as edited:
        response = client.post(
            f'/post/{post.id}/comment/{reply.id}/edit',
            data={'body': 'after', 'notify_author': 'y',
                  'language_id': str(english.id), 'submit': 'Save',
                  'csrf_token': token})

    assert response.status_code == 302
    assert edited.call_args.args[1].id == reply.id
