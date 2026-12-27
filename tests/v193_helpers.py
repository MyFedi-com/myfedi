"""Helpers for tests of signed-in web pages: a signed-in client, its CSRF token and the messages flashed to it."""
from flask import g, session
from flask_wtf.csrf import generate_csrf


def csrf(app, client):
    """Give the client's session a CSRF token and return it: `login_required` checks a POST's token whatever
    WTF_CSRF_ENABLED says.

    The app fixture keeps one app context pushed. A `g.csrf_token` left by an earlier request would make generate_csrf
    skip writing the session, so it is dropped first.
    """
    with app.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def logged_in(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


def flashes(client):
    with client.session_transaction() as sess:
        return list(sess.get('_flashes', []))
