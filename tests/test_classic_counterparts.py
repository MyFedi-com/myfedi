"""Remote communities' themes in the modern UI: each shipped classic theme but the default has a token counterpart,
served at /tokens/classic/<name>.css. A remote community's pages link it only when the admin allows it and the
community's federated theme names one.
"""
import json
import os
from unittest.mock import patch

import pytest

from app import db
from app.custom_themes import shipped_themes
from app.tokens import CLASSIC_DIR, classic_names, classic_set, remote_theme, token_stylesheets
from app.tokens.validate import parse
from app.utils import set_setting
from tests import test_token_sets
from tests.test_modern_ui import configure

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    """test_token_sets' world, with its remote community themed `forest` and the modern UI on."""
    made = test_token_sets.world.__wrapped__(app, db_session)
    made['remote'].theme = 'forest'
    db.session.commit()
    configure(default_ui='modern')
    return made


class TestTheCounterparts:
    """The token sets that ship."""
    def test_one_for_each_shipped_theme(self):
        assert classic_names() == frozenset(shipped_themes()) - {'piefed'}   # piefed is the plain default

    @pytest.mark.parametrize('name', sorted(os.listdir(CLASSIC_DIR)))
    def test_each_passes_publication(self, name):
        with open(os.path.join(CLASSIC_DIR, name), encoding='utf-8') as handle:
            data = json.load(handle)
        assert parse(data)[1] == []
        assert data['$description'].startswith('Token counterpart of the shipped classic theme')

    def test_one_that_does_not_pass_never_serves(self, tmp_path, monkeypatch):
        (tmp_path / 'broken.tokens.json').write_text('{"colour": 1}')
        monkeypatch.setattr('app.tokens.CLASSIC_DIR', str(tmp_path))
        classic_names.cache_clear()
        classic_set.cache_clear()
        try:
            assert classic_set('broken')[0] is None and classic_set('forest') == (None, '')
        finally:
            classic_names.cache_clear()
            classic_set.cache_clear()


class TestTheRoute:
    """/tokens/classic/<name>.css."""
    def test_served_for_good_under_its_digest(self, app, world):
        client = app.test_client()
        version = classic_set('forest')[1]
        response = client.get(f'/tokens/classic/forest.css?v={version}')
        assert response.status_code == 200 and response.mimetype == 'text/css'
        assert response.headers['Cache-Control'] == 'public, max-age=31536000, immutable'
        assert '@layer tokens.context' in response.get_data(as_text=True)
        assert client.get('/tokens/classic/forest.css?v=old').headers['Location'].endswith(f'v={version}')
        assert client.get('/tokens/classic/nonesuch.css').status_code == 404


class TestWhereItIsLinked:
    """Which community pages link a counterpart, and for whom."""
    def test_only_when_the_admin_allows_it(self, app, world):
        context = ('community', world['remote'].id)
        with app.test_request_context('/'):
            assert not any('classic' in href for href in token_stylesheets(context))
            set_setting('remote_community_themes', True)
            assert any(href.startswith('/tokens/classic/forest.css?v=') for href in token_stylesheets(context))

    def test_never_for_a_theme_not_shipped_or_a_community_not_shown(self, app, world):
        set_setting('remote_community_themes', True)
        remote = world['remote']
        with app.test_request_context('/'):
            assert remote_theme(remote.id) == 'forest'
            for theme in ('piefed', 'disabled', 'nonesuch', None):
                remote.theme = theme
                assert remote_theme(remote.id) is None
            remote.theme = 'forest'
            remote.banned = True
            assert remote_theme(remote.id) is None
            remote.banned = False
            remote.private = True
            assert remote_theme(remote.id) is None   # private, and this visitor is no member
            remote.private = False
            assert remote_theme(world['community'].id) is None   # a local community has its own set
            assert remote_theme(999999) is None

    def test_a_member_of_a_private_one_sees_it(self, app, world):
        set_setting('remote_community_themes', True)
        world['remote'].private = True
        db.session.commit()
        from flask_login import login_user
        with app.test_request_context('/'), \
                patch('app.tokens.community_membership_private', return_value={world['remote'].id}):
            login_user(world['member'])
            assert remote_theme(world['remote'].id) == 'forest'

    def test_the_viewer_may_turn_it_off(self, app, world):
        set_setting('remote_community_themes', True)
        world['member'].allow_community_themes = False
        db.session.commit()
        from flask_login import login_user
        with app.test_request_context('/'):
            login_user(world['member'])
            assert not any('classic' in href for href in token_stylesheets(('community', world['remote'].id)))
            assert token_stylesheets(('community', True)) == token_stylesheets(None)


def test_the_admin_setting(app, db_session):
    from tests.test_media_cap import _misc_client
    from app.utils import get_setting
    client = _misc_client(app)
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data=dict(client.misc_payload, remote_community_themes='y'))
    assert get_setting('remote_community_themes', False) is True
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/misc')
    assert render.call_args.kwargs['form'].remote_community_themes.data is True
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data=client.misc_payload)
    assert get_setting('remote_community_themes', True) is False
