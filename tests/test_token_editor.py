"""The plain-form token editor (modern UI plan P5 task 3): the form's conversions, and the four pages: who may open
them, saving a draft, publishing with contrast failures named, discarding, restoring and removing."""
import pytest
from bs4 import BeautifulSoup

from app import db
from app.models import ModLog
from app.tables.themes import TokenSet
from app.tokens import default_tokens, store
from app.tokens import editor, sets
from app.tokens.schema import ROLES, SCHEMES
from tests.test_modern_ui_tokens import colour, default_data
from tests.test_profile_customization import signed_in
from tests import test_token_sets

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    return test_token_sets.world.__wrapped__(app, db_session)


def form_of(data) -> dict:
    """What the editor's form posts for set `data`."""
    values = editor.form_values(data, default_tokens())
    posted = {key: value for key, value in values.items() if not isinstance(value, bool)}
    posted.update({key: '1' for key, value in values.items() if value is True})
    return posted


class TestConversions:
    def test_the_defaults_go_round_the_form_unchanged(self):
        data, failures = editor.data_from(form_of(default_data()))
        assert failures == []
        expected = default_tokens()
        # an unticked box cannot say "explicitly not reduced", and it need not: motion only ever reduces (§5.1)
        assert sets.parse(data)[0] == type(expected)(**{**expected.__dict__, 'flags': {}})

    def test_an_empty_set_shows_blank_fields_and_the_colours_beneath(self):
        values = editor.form_values({}, default_tokens())
        assert values['colours'] is False and values['type-body'] == '' and values['density'] == ''
        assert values['color-text-light'] == '#1b1c1f'
        assert editor.data_from(form_of({})) == ({}, [])

    def test_no_set_and_a_set_no_longer_valid_show_what_is_beneath(self):
        assert editor.form_values(None, default_tokens())['colours'] is False
        assert editor.form_values({'colour': 1}, default_tokens())['colours'] is False
        sparse = editor.form_values({'color': {}}, editor.overlaid(default_tokens(), None))
        assert sparse['color-flair-8-dark'].startswith('#')

    def test_a_colour_missing_from_beneath_shows_black(self):
        from app.tokens.validate import ParsedTokens
        assert editor.form_values(None, ParsedTokens())['color-text-light'] == '#000000'

    def test_what_cannot_be_read_is_named(self):
        posted = form_of(default_data())
        posted.update({'color-text-light': 'red', 'type-scale': 'big', 'shape-radius': '1e999x'})
        data, failures = editor.data_from(posted)
        assert failures == ['color.text.light: not a colour', 'type.scale: not a number', 'shape.radius: not a number']

    def test_bounds_and_unknown_fonts_are_left_to_validation(self):
        data, failures = editor.data_from({'type-body': 'comic-sans', 'density': '3', 'shape-border': '0.5',
                                           'motion-reduce': '1'})
        assert failures == []
        assert data['shape']['border'] == {'$type': 'dimension', '$value': {'value': 0.5, 'unit': 'px'}}
        assert data['motion']['reduce']['$value'] == 1
        assert sorted(sets.parse(data)[1]) == ['density: must be a number from 0.85 to 1.15',
                                               'type.body: must be one of fraunces, inter, source-serif, '
                                               'system-sans, system-serif, or a font uploaded for this theme']

    def test_readable_failures_use_the_labels(self):
        from app.theme_routes import readable
        assert readable('light: text-muted on surface-raised is 2.00:1, needs 4.5:1') == \
            'light: Quieter text on Card background is 2.00:1, needs 4.5:1'
        assert readable('color.flair-3.dark: not a colour') == 'Flair 3.dark: not a colour'


def page(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestTheCommunityEditor:
    def url(self, world):
        return f"/community/{world['community'].id}/appearance/theme"

    def test_only_those_who_may_edit_see_it(self, app, world):
        client, _token = signed_in(app, world['member'])
        assert client.get(self.url(world)).status_code == 404
        assert client.get(f"/community/{world['remote'].id}/appearance/theme").status_code == 404
        assert client.get('/community/999999/appearance/theme').status_code == 404
        assert client.get('/community/99999999999/appearance/theme').status_code == 404
        assert client.get('/admin/appearance/theme').status_code == 404
        forbidden = client.post(self.url(world), data={'csrf_token': _token, 'action': 'publish'})
        assert forbidden.status_code == 404
        from tests.conftest import forget_login
        forget_login()
        assert app.test_client().get(self.url(world)).status_code in (302, 401)

    def test_a_draft_then_a_failing_publish_then_a_passing_one(self, app, world):
        client, token = signed_in(app, world['mod'])
        shown = page(client.get(self.url(world)))
        assert 'Nothing published yet' in shown.find(id='theme-status').get_text()
        assert shown.find(id='color-text-light')['value'] == '#1b1c1f'
        posted = dict(form_of(default_data()), csrf_token=token)
        posted['color-text-muted-light'] = '#cccccc'
        response = client.post(self.url(world), data=dict(posted, action='save'))
        assert response.status_code == 302
        row = sets.row_of('community', world['community'].id)
        assert row.published is None and row.draft['color']['text-muted']['light']['$value']['hex'] == '#cccccc'
        failed = page(client.post(self.url(world), data=dict(posted, action='publish')))
        items = [item.get_text() for item in failed.find(id='theme-failures').find_all('li')]
        assert items and all(item.startswith('light: Quieter text on') for item in items)
        assert failed.find(id='color-text-muted-light')['value'] == '#cccccc'   # what was posted, not the store
        db.session.expire_all()
        assert sets.row_of('community', world['community'].id).published is None
        posted['color-text-muted-light'] = '#5d6068'
        assert client.post(self.url(world), data=dict(posted, action='publish')).status_code == 302
        db.session.expire_all()
        row = sets.row_of('community', world['community'].id)
        assert row.published['color']['text-muted']['light']['$value']['hex'] == '#5d6068' and row.draft is None
        assert [entry.action for entry in ModLog.query] == ['publish_community_look']
        shown = page(client.get(self.url(world)))
        assert 'version 1' in shown.find(id='theme-status').get_text()
        assert shown.find(id='theme-history').find('span', class_='m-mark')

    def test_a_publish_that_cannot_be_read_keeps_nothing(self, app, world):
        client, token = signed_in(app, world['mod'])
        posted = dict(form_of(default_data()), csrf_token=token, action='publish')
        posted['color-text-light'] = 'nope'
        failed = page(client.post(self.url(world), data=posted))
        assert 'Text.light: not a colour' in failed.find(id='theme-failures').get_text()
        assert sets.row_of('community', world['community'].id) is None
        posted = {'csrf_token': token, 'action': 'save', 'density': '9'}
        failed = page(client.post(self.url(world), data=posted))
        assert 'density: must be a number' in failed.find(id='theme-failures').get_text()

    def test_discard_restore_and_remove(self, app, world):
        cid = world['community'].id
        with app.test_request_context():
            store('community', cid, {})
            store('community', cid, default_data())
            sets.save_draft('community', cid, {})
            db.session.commit()
        client, token = signed_in(app, world['mod'])
        shown = page(client.get(self.url(world)))
        assert 'A draft was saved' in shown.find(id='theme-status').get_text() and shown.find(id='discard-draft')
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'discard'}).status_code == 302
        db.session.expire_all()
        assert sets.row_of('community', cid).draft is None
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'restore', 'version': '1'}) \
            .status_code == 302
        db.session.expire_all()
        assert sets.row_of('community', cid).published == {} and sets.row_of('community', cid).version == 3
        for bad in ('x', ''):
            assert client.post(self.url(world), data={'csrf_token': token, 'action': 'restore', 'version': bad}) \
                .status_code == 400
        missing = page(client.post(self.url(world), data={'csrf_token': token, 'action': 'restore', 'version': '77'}))
        assert 'there is no such version' in missing.find(id='theme-failures').get_text()
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'paint'}).status_code == 400
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'remove'}).status_code == 302
        assert db.session.query(TokenSet).count() == 0


class TestTheOtherEditors:
    def test_a_persons_profile_and_own_theme(self, app, world):
        client, token = signed_in(app, world['member'])
        for url, kind in (('/user/appearance/profile', 'profile'), ('/user/appearance/theme', 'user')):
            assert client.get(url).status_code == 200
            assert client.post(url, data={'csrf_token': token, 'action': 'publish', 'density': '1.1'}).status_code == 302
            assert sets.row_of(kind, world['member'].id).published == {'density': {'$type': 'number', '$value': 1.1}}

    def test_the_domains_beneath_a_communitys(self, app, world):
        with app.test_request_context():
            data = default_data()
            data['color']['text']['light'] = colour('#000000')
            store('domain', 1, data)
            db.session.commit()
        client, _token = signed_in(app, world['mod'])
        shown = page(client.get(f"/community/{world['community'].id}/appearance/theme"))
        assert shown.find(id='color-text-light')['value'] == '#000000'

    def test_an_admin_edits_the_domains(self, app, world):
        admin = db.session.get(type(world['mod']), 1)
        admin.verified = True
        db.session.commit()
        client, token = signed_in(app, admin)
        assert client.get('/admin/appearance/theme').status_code == 200
        assert client.post('/admin/appearance/theme', data={'csrf_token': token, 'action': 'publish',
                                                            'shape-radius': '4'}).status_code == 302
        assert sets.row_of('domain', 1).published['shape']['radius']['$value'] == {'value': 4, 'unit': 'px'}


def test_every_colour_has_a_label():
    assert set(editor.ROLE_LABELS) == set(ROLES) and set(editor.SCHEME_LABELS) == set(SCHEMES)
    assert {path for path in editor.FIELD_LABELS} >= {('density',), ('motion', 'reduce')}


def test_the_profile_and_settings_pages_link_the_editors(app, world):
    from tests.test_modern_ui import configure
    configure(default_ui='modern')
    client, _token = signed_in(app, world['member'])
    name = world['member'].user_name
    assert page(client.get(f'/u/{name}/profile')).find(id='profile-theme-link')['href'] == '/user/appearance/profile'
    assert page(client.get('/user/settings')).find(id='own-theme-link')['href'] == '/user/appearance/theme'


def test_may_edit_theme_outside_a_request(app):
    from app.modern_globals import may_edit_theme
    with app.app_context():
        assert may_edit_theme('user', 1) is False


def test_an_admin_publisher_is_named_to_admins_only(app, world):
    admin = db.session.get(type(world['mod']), 1)
    admin.verified = True
    cid = world['community'].id
    with app.test_request_context():
        sets.publish('community', cid, admin, data={})
        sets.publish('community', cid, world['mod'], data={})
        db.session.commit()
    url = f'/community/{cid}/appearance/theme'
    client, _token = signed_in(app, world['mod'])
    names = [item.get_text(' ', strip=True) for item in page(client.get(url)).find(id='theme-history').find_all('li')]
    assert world['mod'].display_name() in names[0] and 'An admin' in names[1]
    client, _token = signed_in(app, admin)
    names = [item.get_text(' ', strip=True) for item in page(client.get(url)).find(id='theme-history').find_all('li')]
    assert admin.display_name() in names[1]
    world['mod'].delete_dependencies()   # a version whose publisher is gone names nobody
    from app.tables.themes import TokenSetVersion
    db.session.query(TokenSetVersion).update({'published_by_id': None})
    db.session.commit()
    names = [item.get_text(' ', strip=True) for item in page(client.get(url)).find(id='theme-history').find_all('li')]
    assert all('·' not in name for name in names)
