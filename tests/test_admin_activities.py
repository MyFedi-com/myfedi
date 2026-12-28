"""`admin_activities` and `activity_json`: the federation log an admin reads. What came in is a peer's text.

`activity_json` shows the stored body in `<pre><code>`, pretty-printed when it is JSON and as it is when it is not. The
template does not escape it, so the view must: otherwise a peer could put an image or a link of its own on this page.
"""
import json
from datetime import timedelta

import pytest
from flask import g

from app import db
from app.models import ActivityPubLog, Site, utcnow
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def admin_client(app, db_session):
    """A client signed in as user 1, who passes every permission check."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local')
    admin = make_user(local, 'theadmin', local=True)
    assert admin.id == 1
    db.session.commit()
    g.admin_ids = [admin.id]
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(admin.id)
        sess['_fresh'] = True
    return client


def json_block(response) -> bytes:
    """Just the rendered JSON. The rest of the page has headings and images of its own, so asserting on all of
    `response.data` that a tag is absent would fail against a safe page."""
    data = response.data
    if b'<pre><code>' in data:
        start = data.index(b'<pre><code>')
        return data[start:data.index(b'</code></pre>', start)]
    marker = b'<div class="codehilite">'
    assert marker in data, data[:400]
    start = data.index(marker)
    return data[start:data.index(b'</pre>', start)]


def logged(body, result='success', direction='in', age_days=0):
    row = ActivityPubLog(direction=direction, activity_type='Create',
                         result=result, activity_id='https://peer.example/a/1',
                         exception_message='', activity_json=body)
    row.created_at = utcnow() - timedelta(days=age_days)
    db.session.add(row)
    db.session.commit()
    return row


class TestABodyThatIsNotJson:
    """Shown as it came and escaped, tried with bodies that would break out of a markdown delimiter."""

    # Every entry must fail to parse, or it takes the valid-JSON branch and proves nothing about this one.
    BREAKOUTS = [
        '{"a": ` <img src=x> `}',
        '` ![x](https://evil.test/track.png) `',
        'not json at all ` [click](https://evil.test) `',
        '`\n\n# PWNED\n\n`',
        '``` <img src=x> ```',
        "`<script>alert(1)</script>`",
    ]

    @pytest.mark.parametrize('body', BREAKOUTS)
    def test_the_payload_really_does_not_parse(self, body):
        with pytest.raises(Exception):
            json.loads(body)

    @pytest.mark.parametrize('body', BREAKOUTS)
    def test_no_markup_of_the_peers_reaches_the_page(self, app, admin_client,
                                                     body):
        row = logged(body)

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        assert response.status_code == 200
        block = json_block(response).lower()
        assert b'<img' not in block
        assert b'<strong>' not in block
        assert b'<h1' not in block
        assert b'<a ' not in block
        assert b'<script' not in block

    @pytest.mark.parametrize('body', BREAKOUTS)
    def test_the_body_is_still_shown(self, app, admin_client, body):
        """An admin inspecting a malformed activity needs to see exactly what arrived."""
        row = logged(body)

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        assert b'<pre><code>' in response.data
        assert json_block(response).strip() != b'<pre><code>'

    def test_the_angle_brackets_are_escaped_not_removed(self, app, admin_client):
        row = logged('{"a": "` <img src=x> `"}')

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        assert b'&lt;img src=x&gt;' in response.data

    def test_a_plain_unparseable_body_is_shown_verbatim(self, app, admin_client):
        row = logged('this is not json')

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        assert b'this is not json' in response.data

    def test_an_empty_body_does_not_crash(self, app, admin_client):
        row = logged('')

        assert admin_client.get(
            f'/admin/activity_json/{row.id}').status_code == 200

    def test_a_null_body_does_not_crash(self, app, admin_client):
        """The column is nullable, and `json.loads(None)` raises."""
        row = logged(None)

        assert admin_client.get(
            f'/admin/activity_json/{row.id}').status_code == 200


class TestABodyThatIsJson:
    """A body that is JSON is pretty-printed, and its markup is escaped."""

    def test_it_is_pretty_printed(self, app, admin_client):
        row = logged(json.dumps({'type': 'Create', 'id': 'https://peer/1'}))

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        assert b'&quot;type&quot;' in response.data or b'&#34;type&#34;' in response.data or b'"type"' in response.data

    def test_a_backtick_run_inside_a_string_cannot_open_a_fence(self, app,
                                                               admin_client):
        """The body is escaped and never read as markdown, so nothing in it becomes a heading or an image."""
        row = logged(json.dumps({'content': '```\n\n# PWNED\n\n![x](https://evil.test/t.png)'}))

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        block = json_block(response).lower()
        assert b'<h1' not in block
        assert b'<img' not in block

    def test_a_backtick_run_as_a_key_cannot_open_a_fence(self, app, admin_client):
        row = logged(json.dumps({'```': 'x', 'type': 'Create'}))

        response = admin_client.get(f'/admin/activity_json/{row.id}')

        assert response.status_code == 200
        assert b'<h1' not in json_block(response).lower()

    def test_an_unknown_activity_is_a_404(self, app, admin_client):
        assert admin_client.get('/admin/activity_json/999999').status_code == 404


class TestTheActivitiesListing:
    """/admin/activities: its rows, its filters and its pruning."""

    def test_it_lists_a_logged_activity(self, app, admin_client):
        logged(json.dumps({'type': 'Create'}))

        response = admin_client.get('/admin/activities')

        assert response.status_code == 200
        assert b'https://peer.example/a/1' in response.data

    def test_rows_older_than_three_days_are_deleted(self, app, admin_client):
        """The listing prunes as a side effect of being viewed, so the table is checked, not the page."""
        old = logged(json.dumps({'type': 'Old'}), age_days=4)
        recent = logged(json.dumps({'type': 'New'}), age_days=1)
        old_id, recent_id = old.id, recent.id

        admin_client.get('/admin/activities')

        db.session.expire_all()
        assert db.session.get(ActivityPubLog, old_id) is None
        assert db.session.get(ActivityPubLog, recent_id) is not None

    @pytest.mark.parametrize('result', ['success', 'failure', 'ignored'])
    def test_the_result_filter(self, app, admin_client, result):
        for outcome in ('success', 'failure'):
            logged(json.dumps({'type': 'A'}), result=outcome).activity_id = f'https://peer.example/a/{outcome}'
        db.session.commit()

        response = admin_client.get('/admin/activities',
                                    query_string={'result': result})

        assert response.status_code == 200
        for outcome in ('success', 'failure'):
            listed = f'<td>https://peer.example/a/{outcome}</td>'.encode() in response.data
            assert listed == (outcome == result)

    def test_the_result_filter_excludes_other_results(self, app, admin_client):
        logged(json.dumps({'type': 'A'}), result='failure')

        shown = admin_client.get('/admin/activities',
                                 query_string={'result': 'failure'}).data
        hidden = admin_client.get('/admin/activities',
                                  query_string={'result': 'success'}).data

        assert b'https://peer.example/a/1' in shown
        assert b'https://peer.example/a/1' not in hidden

    def test_the_direction_filter(self, app, admin_client):
        logged(json.dumps({'type': 'A'}), direction='in')

        shown = admin_client.get('/admin/activities',
                                 query_string={'direction': 'in'}).data
        hidden = admin_client.get('/admin/activities',
                                  query_string={'direction': 'out'}).data

        assert b'https://peer.example/a/1' in shown
        assert b'https://peer.example/a/1' not in hidden

    def test_no_filter_shows_everything(self, app, admin_client):
        logged(json.dumps({'type': 'A'}), result='failure', direction='out')

        response = admin_client.get('/admin/activities')

        assert b'https://peer.example/a/1' in response.data

    def test_the_off_switch_is_announced(self, app, admin_client, monkeypatch):
        """With `LOG_ACTIVITYPUB_TO_DB` off the page is always empty, so it says so rather than looking as if federation
        had stopped."""
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', False)

        response = admin_client.get('/admin/activities')

        assert b'LOG_ACTIVITYPUB_TO_DB' in response.data


class TestWhoMaySeeThem:
    @pytest.mark.parametrize('path', ['/admin/activities',
                                      '/admin/activity_json/1'])
    def test_an_anonymous_visitor_may_not(self, app, admin_client, path):
        assert app.test_client().get(path).status_code in (302, 401, 403)

    @pytest.mark.parametrize('path', ['/admin/activities',
                                      '/admin/activity_json/1'])
    def test_an_ordinary_user_may_not(self, app, admin_client, path):
        local = make_instance('other.piefed.local')
        ordinary = make_user(local, 'ordinaryperson', local=True)
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(ordinary.id)
            sess['_fresh'] = True

        assert client.get(path).status_code in (302, 401, 403)
