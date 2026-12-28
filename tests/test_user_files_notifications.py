"""The signed-in member's own things: uploaded files, single notifications, unsubscribe links, bookmarks
and follow requests. Many of the routes take an id from the URL, so their tests also ask for somebody else's.

The `user_files_notifications_env` fixture gives a client signed in as `owner`, and `owner` and `other`.
"""
from unittest.mock import patch

import pytest

from app import db
from app.models import (File, Instance, Notification, Post, PostBookmark,
                        PostReply, PostReplyBookmark, Site, User, UserFollower,
                        user_file)
from tests.factories import (make_community, make_instance, make_post,
                             make_post_reply, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The row for `domain`, made once and then reused."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def csrf(app, client):
    """A CSRF token for `client`'s session; without one a POST is a 400."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def as_user(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def a_file(user, name='mine.png', size=10):
    """An uploaded file belonging to `user`."""
    file = File(source_url=f'https://test.piefed.local/media/{name}',
                file_path=f'app/static/media/{name}')
    db.session.add(file)
    db.session.commit()
    db.session.execute(
        db.text('INSERT INTO "user_file" (file_id, user_id, size) '
                'VALUES (:f, :u, :s)'),
        {'f': file.id, 'u': user.id, 's': size})
    db.session.commit()
    return file


def a_notification(user, read=False, url='/somewhere'):
    """A notification for `user`."""
    notification = Notification(user_id=user.id, title='a notification',
                                url=url, author_id=user.id, read=read,
                                notif_type=0)
    db.session.add(notification)
    db.session.commit()
    return notification


def test_the_file_list_shows_your_files(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    mine = a_file(owner, 'mine.png')
    a_file(other, 'theirs.png')

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get('/user/files')

    assert response.status_code == 200
    assert [f.id for f in render.call_args.kwargs['files'].items] == [mine.id]


def test_the_file_list_totals_your_usage(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    a_file(owner, 'one.png', size=100)
    a_file(owner, 'two.png', size=250)
    a_file(other, 'theirs.png', size=9999)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get('/user/files')

    assert render.call_args.kwargs['total_size'] == 350


def test_the_file_list_pages(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    for number in range(120):
        a_file(owner, f'file{number}.png')

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get('/user/files')

    assert render.call_args.kwargs['next_url'] is not None
    assert render.call_args.kwargs['prev_url'] is None


def test_deleting_your_own_file(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    mine = a_file(owner)
    token = csrf(app, client)

    with patch('app.user.routes.process_file_delete') as deleted:
        response = client.post(f'/user/files/delete/{mine.id}',
                               data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 302
    assert deleted.call_args.args == (mine.source_url, owner.id)


def test_the_delete_page_asks_first(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    mine = a_file(owner)

    with patch('app.user.routes.process_file_delete') as deleted:
        with patch('app.user.routes.render_template',
                   return_value='rendered') as render:
            response = client.get(f'/user/files/delete/{mine.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['file'].id == mine.id
    assert deleted.call_args is None


def test_you_cannot_see_somebody_elses_file(app, user_files_notifications_env):
    """The page shows the file by its URL, so walking the ids would disclose every upload on the instance, even those
    never posted.
    """
    client, owner, other = user_files_notifications_env
    theirs = a_file(other, 'secret.png')

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/user/files/delete/{theirs.id}')

    assert response.status_code == 403
    assert render.call_args is None


def test_you_cannot_delete_somebody_elses_file(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    theirs = a_file(other, 'secret.png')
    token = csrf(app, client)

    with patch('app.user.routes.process_file_delete') as deleted:
        response = client.post(f'/user/files/delete/{theirs.id}',
                               data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 403
    assert deleted.call_args is None


def test_deleting_an_unknown_file_is_a_404(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env

    response = client.get('/user/files/delete/9999')

    assert response.status_code == 404


def test_a_file_delete_lands_back_where_it_started(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    mine = a_file(owner)
    token = csrf(app, client)

    with patch('app.user.routes.process_file_delete'):
        response = client.post(f'/user/files/delete/{mine.id}',
                               data={'submit': 'Delete',
                                     'referrer': 'https://evil.example/',
                                     'csrf_token': token})

    assert 'evil.example' not in response.headers['Location']


def test_following_a_notification_marks_it_read(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, url='/post/7')
    owner.unread_notifications = 1
    db.session.commit()

    response = client.get(f'/notification/{notification.id}/goto')

    assert response.status_code == 302
    assert response.headers['Location'] == '/post/7'
    db.session.refresh(notification)
    db.session.refresh(owner)
    assert notification.read is True
    assert owner.unread_notifications == 0


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Site': 'same-origin'},   # a click, in this tab or a new one
    {'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Site': 'cross-site'},    # the link in a mail read on the web
    {'Accept': 'text/html,application/xhtml+xml,*/*;q=0.8'},           # a browser that sends no Sec-Fetch-Dest
], ids=['click', 'mail', 'old browser'])
def test_opening_a_notification_as_a_page_marks_it_read(app, user_files_notifications_env, headers):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, url='/post/7')
    owner.unread_notifications = 1
    db.session.commit()

    response = client.get(f'/notification/{notification.id}/goto', headers=headers)

    assert (response.status_code, response.headers['Location']) == (302, '/post/7')
    db.session.refresh(notification)
    db.session.refresh(owner)
    assert notification.read is True
    assert owner.unread_notifications == 0


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Dest': 'image', 'Sec-Fetch-Site': 'same-origin'},   # a picture in somebody's post
    {'Sec-Fetch-Dest': 'iframe'}, {'Sec-Fetch-Dest': 'empty'},
    {'Accept': 'image/webp,image/png,image/*;q=0.8,*/*;q=0.5'},     # a picture, in a browser without Sec-Fetch-Dest
], ids=['image', 'iframe', 'script', 'old browser image'])
def test_a_page_that_loads_a_notifications_address_does_not_mark_it_read(app, user_files_notifications_env, headers):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, url='/post/7')
    owner.unread_notifications = 1
    db.session.commit()

    response = client.get(f'/notification/{notification.id}/goto', headers=headers)

    assert (response.status_code, response.headers['Location']) == (302, '/post/7')
    db.session.refresh(notification)
    db.session.refresh(owner)
    assert notification.read is False
    assert owner.unread_notifications == 1


def test_a_posted_goto_marks_it_read_whatever_sent_it(app, user_files_notifications_env):
    """A POST carries the CSRF token, so a script's counts as the member's own."""
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, url='/post/7')

    response = client.post(f'/notification/{notification.id}/goto', data={'csrf_token': csrf(app, client)},
                           headers={'Sec-Fetch-Dest': 'empty'})

    assert (response.status_code, response.headers['Location']) == (302, '/post/7')
    db.session.refresh(notification)
    assert notification.read is True


def test_following_an_already_read_notification_does_not_go_negative(app, user_files_notifications_env):
    """The unread counter is kept by hand, so following the same link twice must not take two off."""
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, read=True)
    owner.unread_notifications = 0
    db.session.commit()

    client.get(f'/notification/{notification.id}/goto')

    db.session.refresh(owner)
    assert owner.unread_notifications == 0


def test_you_cannot_follow_somebody_elses_notification(app, user_files_notifications_env):
    """The redirect would disclose where their notification points."""
    client, owner, other = user_files_notifications_env
    theirs = a_notification(other)

    response = client.get(f'/notification/{theirs.id}/goto')

    assert response.status_code == 403


def test_deleting_a_notification(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner)
    owner.unread_notifications = 1
    db.session.commit()

    response = client.post(f'/notification/{notification.id}/delete', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert Notification.query.count() == 0
    db.session.refresh(owner)
    assert owner.unread_notifications == 0


def test_deleting_a_notification_from_htmx_returns_nothing(app, user_files_notifications_env):
    """htmx swaps the row for the body, so an empty one removes it."""
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner)

    response = client.post(f'/notification/{notification.id}/delete',
                           headers={'HX-Request': 'true', 'X-CSRFToken': csrf(app, client)})

    assert response.status_code == 200
    assert response.data == b''


def test_you_cannot_delete_somebody_elses_notification(app, user_files_notifications_env):
    """This route redirects as usual rather than aborting, so only the surviving row shows the refusal."""
    client, owner, other = user_files_notifications_env
    theirs = a_notification(other)

    response = client.post(f'/notification/{theirs.id}/delete', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert Notification.query.count() == 1


def test_deleting_a_notification_by_get_or_without_a_token_is_refused(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner)

    assert client.get(f'/notification/{notification.id}/delete').status_code == 405
    assert client.post(f'/notification/{notification.id}/delete').status_code == 400
    assert Notification.query.count() == 1


def test_marking_one_notification_read(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner)
    owner.unread_notifications = 1
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.post(f'/notification/{notification.id}/read',
                               data={'csrf_token': token})

    assert response.status_code == 200
    db.session.refresh(notification)
    db.session.refresh(owner)
    assert notification.read is True
    assert owner.unread_notifications == 0
    assert render.call_args.args[0].startswith('user/notifs/')


def test_marking_one_notification_unread(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, read=True)
    owner.unread_notifications = 0
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post(f'/notification/{notification.id}/unread',
                    data={'csrf_token': token})

    db.session.refresh(notification)
    db.session.refresh(owner)
    assert notification.read is False
    assert owner.unread_notifications == 1


@pytest.mark.parametrize('action', ['read', 'unread'])
def test_you_cannot_change_somebody_elses_notification(app, user_files_notifications_env, action):
    client, owner, other = user_files_notifications_env
    theirs = a_notification(other, read=(action == 'unread'))
    token = csrf(app, client)

    response = client.post(f'/notification/{theirs.id}/{action}',
                           data={'csrf_token': token})

    assert response.status_code == 403
    db.session.refresh(theirs)
    assert theirs.read is (action == 'unread')


@pytest.mark.parametrize('action', ['read', 'unread'])
def test_changing_an_unknown_notification_is_a_404(app, user_files_notifications_env, action):
    client, owner, other = user_files_notifications_env
    token = csrf(app, client)

    response = client.post(f'/notification/9999/{action}',
                           data={'csrf_token': token})

    assert response.status_code == 404


def test_marking_a_read_notification_read_again_changes_no_count(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    notification = a_notification(owner, read=True)
    owner.unread_notifications = 5
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        client.post(f'/notification/{notification.id}/read',
                    data={'csrf_token': token})

    db.session.refresh(owner)
    assert owner.unread_notifications == 5


@pytest.mark.parametrize('path, column', [
    ('newsletter', 'newsletter'),
    ('email_notifs', 'email_unread'),
])
def test_an_unsubscribe_link_turns_the_setting_off(app, user_files_notifications_env, path, column):
    """The link carries the account's verification token instead of a session. A GET only asks, because mail scanners
    follow every link; tests/test_email_unsubscribe_links.py covers both.
    """
    client, owner, other = user_files_notifications_env
    owner.verification_token = 'a-token'
    setattr(owner, column, True)
    db.session.commit()

    response = app.test_client().post(
        f'/user/{path}/{owner.id}/a-token/unsubscribe')

    assert response.status_code == 200
    db.session.refresh(owner)
    assert getattr(owner, column) is False


@pytest.mark.parametrize('path, column', [
    ('newsletter', 'newsletter'),
    ('email_notifs', 'email_unread'),
])
def test_an_unsubscribe_link_with_the_wrong_token_changes_nothing(app, user_files_notifications_env,
                                                                  path,
                                                                  column):
    """The token is the whole authentication: without it anyone could unsubscribe anyone by walking the ids."""
    client, owner, other = user_files_notifications_env
    owner.verification_token = 'a-token'
    setattr(owner, column, True)
    db.session.commit()

    response = app.test_client().post(
        f'/user/{path}/{owner.id}/the-wrong-token/unsubscribe')

    assert response.status_code == 200
    db.session.refresh(owner)
    assert getattr(owner, column) is True


def test_the_bookmark_list(app, user_files_notifications_env):
    from app.constants import POST_STATUS_REVIEWING

    client, owner, other = user_files_notifications_env
    community = make_community('general')
    db.session.commit()
    kept = make_post(community, owner, 'https://test.piefed.local/p/1',
                     title='a bookmarked post')
    pending = make_post(community, owner, 'https://test.piefed.local/p/2',
                        title='a post in review')
    pending.status = POST_STATUS_REVIEWING
    db.session.add_all([
        PostBookmark(user_id=owner.id, post_id=kept.id),
        PostBookmark(user_id=owner.id, post_id=pending.id),
    ])
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get('/bookmarks')

    assert response.status_code == 200
    assert [p.title for p in render.call_args.kwargs['posts'].items] == [
        'a bookmarked post']


def test_the_bookmark_list_shows_nobody_elses(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    community = make_community('general')
    db.session.commit()
    post = make_post(community, other, 'https://test.piefed.local/p/1',
                     title='their bookmark')
    db.session.add(PostBookmark(user_id=other.id, post_id=post.id))
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get('/bookmarks')

    assert render.call_args.kwargs['posts'].items == []


def test_the_comment_bookmark_list(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    community = make_community('general')
    db.session.commit()
    post = make_post(community, owner, 'https://test.piefed.local/p/1',
                     title='a post')
    reply = make_post_reply(post, owner, body='a bookmarked reply')
    db.session.add(PostReplyBookmark(user_id=owner.id,
                                     post_reply_id=reply.id))
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get('/bookmarks/comments')

    assert response.status_code == 200
    assert [r.body for r in render.call_args.kwargs['post_replies'].items] == [
        'a bookmarked reply']


def test_the_comment_bookmark_list_shows_nobody_elses(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    community = make_community('general')
    db.session.commit()
    post = make_post(community, other, 'https://test.piefed.local/p/1',
                     title='a post')
    reply = make_post_reply(post, other, body='their bookmark')
    db.session.add(PostReplyBookmark(user_id=other.id,
                                     post_reply_id=reply.id))
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get('/bookmarks/comments')

    assert render.call_args.kwargs['post_replies'].items == []


def a_follow_request(target, follower, accepted=None):
    """`follower` asks to follow `target`; `accepted` None means still waiting."""
    request_row = UserFollower(local_user_id=target.id,
                               remote_user_id=follower.id,
                               is_inward=True, is_accepted=accepted)
    db.session.add(request_row)
    db.session.commit()
    return request_row


def test_the_follow_request_list(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    a_follow_request(owner, other)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get('/user/follow_requests')

    assert response.status_code == 200
    assert [u.id for u in render.call_args.kwargs['follow_requests']] == [other.id]


def test_an_accepted_request_is_not_in_the_list(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    a_follow_request(owner, other, accepted=True)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get('/user/follow_requests')

    assert render.call_args.kwargs['follow_requests'] == []


def test_accepting_a_follow_request(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    request_row = a_follow_request(owner, other)
    token = csrf(app, client)

    response = client.post(f'/user/follow_request/{other.id}/accept',
                           data={'csrf_token': token})

    assert response.status_code in (200, 302)
    db.session.refresh(request_row)
    assert request_row.is_accepted is True


def test_accepting_a_remote_follow_request_sends_an_accept(app, user_files_notifications_env):
    """A remote follower's server waits for an Accept activity; a local one needs none."""
    client, owner, other = user_files_notifications_env
    remote = make_user(make_instance('other.example', software='piefed'),
                       'remote')
    remote.ap_inbox_url = 'https://other.example/u/remote/inbox'
    remote.ap_own_inbox_url = remote.ap_inbox_url   # where a follow is answered
    db.session.commit()
    a_follow_request(owner, remote)
    token = csrf(app, client)

    with patch('app.activitypub.signature.send_post_request') as send:
        client.post(f'/user/follow_request/{remote.id}/accept',
                    data={'csrf_token': token})

    assert send.call_args.args[0] == 'https://other.example/u/remote/inbox'
    assert send.call_args.args[1]['type'] == 'Accept'


def test_accepting_a_local_follow_request_sends_nothing(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    a_follow_request(owner, other)
    token = csrf(app, client)

    with patch('app.activitypub.signature.send_post_request') as send:
        client.post(f'/user/follow_request/{other.id}/accept',
                    data={'csrf_token': token})

    assert send.call_args is None


def test_rejecting_a_follow_request(app, user_files_notifications_env):
    """False is "rejected"; None is "still waiting" and True is "accepted"."""
    client, owner, other = user_files_notifications_env
    request_row = a_follow_request(owner, other)
    token = csrf(app, client)

    response = client.post(f'/user/follow_request/{other.id}/reject',
                           data={'csrf_token': token})

    assert response.status_code in (200, 302)
    db.session.refresh(request_row)
    assert request_row.is_accepted is False


def test_a_rejected_follower_is_not_in_the_followers_list(app, user_files_notifications_env):
    """`show_profile` lists the followers whose `is_accepted` is True."""
    client, owner, other = user_files_notifications_env
    a_follow_request(owner, other)
    token = csrf(app, client)

    client.post(f'/user/follow_request/{other.id}/reject',
                data={'csrf_token': token})

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/user/{owner.id}')

    assert render.call_args.kwargs['followers'] == []


def test_rejecting_a_remote_follow_request_sends_a_reject(app, user_files_notifications_env):
    client, owner, other = user_files_notifications_env
    remote = make_user(make_instance('other.example', software='piefed'),
                       'remote')
    remote.ap_inbox_url = 'https://other.example/u/remote/inbox'
    remote.ap_own_inbox_url = remote.ap_inbox_url   # where a follow is answered
    db.session.commit()
    a_follow_request(owner, remote)
    token = csrf(app, client)

    with patch('app.activitypub.signature.send_post_request') as send:
        client.post(f'/user/follow_request/{remote.id}/reject',
                    data={'csrf_token': token})

    assert send.call_args.args[1]['type'] == 'Reject'


def test_you_cannot_accept_a_request_that_is_not_yours(app, user_files_notifications_env):
    """The lookup is by the signed-in user's own id, so another account's request is not found."""
    client, owner, other = user_files_notifications_env
    third = make_user(instance(), 'third', local=True)
    db.session.commit()
    request_row = a_follow_request(other, third)
    token = csrf(app, client)

    client.post(f'/user/follow_request/{third.id}/accept',
                data={'csrf_token': token})

    db.session.refresh(request_row)
    assert request_row.is_accepted is None
