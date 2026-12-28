"""A community's and an instance's `posting_warning`, which the post page renders with `|safe`.

`|safe` is there so that a moderator can format the warning. So every writer has to sanitise it: the community and admin
forms, and the two ActivityPub paths, where the value is whatever a peer published as `postingWarning`. An awkward value
from a peer must not abort the refresh task either, or the community would never be refreshed again.
"""
import pytest
from flask import g

from app import db
from app.activitypub.util import actor_json_to_model, refresh_community_profile_task
from app.models import Community, Language, Site
from app.utils import sanitise_posting_warning
from tests.factories import make_community, peer_actor_json, peer_instance
from tests.test_admin_federation import csrf, login
from tests.test_ap_refresh_profiles import (PEER, _group_document,
                                            _remote_community, _serve)

SCRIPTS = [
    '<img src=x onerror=alert(1)>',
    '<script>alert(1)</script>',
    '<a href="javascript:alert(1)">click</a>',
    '<div onclick="alert(1)">click</div>',
    '<iframe src="https://evil.test"></iframe>',
    '<svg onload=alert(1)>',
]


@pytest.fixture
def env(app, api_baseline):
    """A public instance; answers its Site row."""
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    return site


class TestSanitisePostingWarning:
    @pytest.mark.parametrize('payload', SCRIPTS)
    def test_nothing_that_executes_survives(self, app, payload):
        cleaned = sanitise_posting_warning(payload)

        assert '<script' not in cleaned
        assert 'onerror' not in cleaned
        assert 'onclick' not in cleaned
        assert 'onload' not in cleaned
        assert '<iframe' not in cleaned
        assert 'javascript:' not in cleaned

    @pytest.mark.parametrize('payload', ['<strong>Read the rules</strong>',
                                         '<em>please</em>',
                                         '<p>Be nice</p>',
                                         'Plain text is fine'])
    def test_the_formatting_a_moderator_wants_survives(self, app, payload):
        """Escaping everything would pass the test above and take this away."""
        cleaned = sanitise_posting_warning(payload)

        assert '&lt;' not in cleaned
        for tag in ('strong', 'em', 'p'):
            if f'<{tag}>' in payload:
                assert f'<{tag}>' in cleaned

    def test_a_link_survives_with_its_href(self, app):
        cleaned = sanitise_posting_warning('<a href="https://example.com">rules</a>')

        assert 'https://example.com' in cleaned and 'rules' in cleaned

    @pytest.mark.parametrize('value', ['', None])
    def test_nothing_in_nothing_out(self, app, value):
        assert sanitise_posting_warning(value) == ''

    def test_the_result_fits_the_column(self, app):
        """Sanitising can lengthen a string (`&` becomes `&amp;`), so the cut has to come after it."""
        cleaned = sanitise_posting_warning('&' * 400)

        assert len(cleaned) <= 512

    def test_a_long_warning_is_cut(self, app):
        assert len(sanitise_posting_warning('w' * 900)) <= 512


def _refresh_with(http_mock, value):
    """Refresh a remote community whose document publishes `value` as its warning, and answer the stored community."""
    community = _remote_community()
    cid = community.id
    document = _group_document()
    document['postingWarning'] = value
    _serve(http_mock, f'https://{PEER}/c/memes', document)
    refresh_community_profile_task(cid, None)
    db.session.expire_all()
    return db.session.get(Community, cid)


def _created_with(value, name='memes2'):
    """Create a remote community from a document that publishes `value` as its warning."""
    peer_instance(PEER)
    document = peer_actor_json('Group', name=name, server=PEER,
                               fields={'postingWarning': value})
    return actor_json_to_model(document, f'!{name}', PEER)


class TestTheWarningAPeerPublishes:
    """A stranger reaches both of these paths: refreshing a remote community, and creating one."""
    @pytest.mark.parametrize('payload', SCRIPTS)
    def test_the_refresh_stores_nothing_that_executes(self, app, env, http_mock,
                                                      payload):
        stored = _refresh_with(http_mock, payload).posting_warning or ''

        assert '<script' not in stored and 'onerror' not in stored
        assert 'onload' not in stored and '<iframe' not in stored
        assert 'javascript:' not in stored

    @pytest.mark.parametrize('payload', SCRIPTS)
    def test_creation_stores_nothing_that_executes(self, app, env, payload):
        stored = _created_with(payload).posting_warning or ''

        assert '<script' not in stored and 'onerror' not in stored
        assert 'onload' not in stored and '<iframe' not in stored
        assert 'javascript:' not in stored

    def test_a_peers_formatting_still_arrives(self, app, env, http_mock):
        """The control: dropping the field would pass the tests above."""
        stored = _refresh_with(http_mock,
                               '<strong>Read the rules</strong>').posting_warning

        assert '<strong>' in stored and 'Read the rules' in stored

    @pytest.mark.parametrize('value', [5, [], {}, True, ['a'], 'w' * 900])
    def test_an_awkward_value_does_not_abort_the_refresh(self, app, env,
                                                        http_mock, value):
        """A dict, or a text longer than the column, is a database error if it is stored as it came."""
        community = _refresh_with(http_mock, value)

        assert community is not None
        assert (community.posting_warning or '') == '' or \
            len(community.posting_warning) <= 512

    @pytest.mark.parametrize('value', [5, [], {}, True, 'w' * 900])
    def test_an_awkward_value_does_not_refuse_the_community(self, app, env,
                                                           value):
        community = _created_with(value)

        assert community is not None

    def test_an_absent_warning_is_none(self, app, env, http_mock):
        community = _remote_community()
        cid = community.id
        document = _group_document()
        assert 'postingWarning' not in document
        _serve(http_mock, f'https://{PEER}/c/memes', document)

        refresh_community_profile_task(cid, None)
        db.session.expire_all()

        assert db.session.get(Community, cid).posting_warning is None


class TestTheLocalWriters:
    """The forms: a community moderator is not a site admin, and every member who opens a post there gets this value."""

    def test_the_helper_is_what_every_writer_calls(self, app, env):
        """A source scan, so that a new assignment to `posting_warning` can't skip the helper."""
        import re
        from pathlib import Path

        offenders = []
        for path in ['app/community/routes.py', 'app/admin/routes.py',
                     'app/activitypub/util.py']:
            for n, line in enumerate(Path(path).read_text().splitlines(), 1):
                if re.search(r'posting_warning(_override)?\s*=(?!=)', line) and \
                        'db.Column' not in line:
                    if not ('sanitise_posting_warning' in line or
                            'posting_warning_from_ap' in line):
                        offenders.append(f'{path}:{n}: {line.strip()}')

        assert not offenders, offenders

    @pytest.mark.parametrize('field', ['posting_warning', 'posting_warning_override'])
    @pytest.mark.parametrize('payload', SCRIPTS)
    def test_the_admin_community_form_sanitises(self, app, env, api_baseline, field, payload):
        """Both warnings are rendered with |safe. The form is posted as an admin would; the text before the script shows
        that the warning was stored. Saving a community needs the undetermined language."""
        db.session.add(Language(code='und', name='Undetermined'))
        community = make_community('warned')
        community.ap_id = None
        db.session.commit()
        client = app.test_client()
        login(client, api_baseline.user1)

        response = client.post(f'/admin/community/{community.id}/edit', data={
            'csrf_token': csrf(app, client), 'url': community.name, 'title': 'A Title', 'description': '', 'rules': '',
            'content_retention': -1, 'topic': -1, 'default_layout': '', 'downvote_accept_mode': 0,
            field: 'Read the rules. ' + payload})

        assert response.status_code == 302
        db.session.refresh(community)
        stored = getattr(community, field)
        assert 'Read the rules.' in stored
        assert '<script' not in stored and 'onerror' not in stored

    def test_the_stored_value_is_what_the_page_would_render(self, app, env,
                                                           http_mock):
        """`|safe` renders the column verbatim, so nothing between the column and the page can remove a script."""
        from flask import render_template_string

        stored = _refresh_with(http_mock,
                               '<img src=x onerror=alert(1)>').posting_warning or ''
        rendered = render_template_string('{{ w|safe }}', w=stored)

        assert rendered == stored
        assert 'onerror' not in rendered
