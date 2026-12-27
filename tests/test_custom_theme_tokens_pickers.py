"""The modern UI's theme choice: radio cards with swatches in the settings and on a community's Appearance page, and no
classic theme picker in the settings or in the community forms.
"""
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

from app import db
from app.models import Community, SiteDomain
from app.tables.themes import CustomTheme
from app.tokens import sets
from tests import test_token_sets
from tests.test_community_lifecycle import _add, _edit, creator, owned_community, owner_client  # noqa: F401 (fixtures, asked for below)
from tests.test_modern_ui import configure
from tests.test_modern_ui_tokens import default_data
from tests.test_profile_customization import signed_in

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    made = test_token_sets.world.__wrapped__(app, db_session)
    configure(default_ui='modern')
    return made


@pytest.fixture
def edited(request):
    """test_community_lifecycle's owned community and its owner's client and CSRF token."""
    return request.getfixturevalue('owned_community'), request.getfixturevalue('owner_client')


@pytest.fixture
def maker(request):
    """test_community_lifecycle's account that may create a community: its client, CSRF token and itself."""
    return request.getfixturevalue('creator')


def page(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


def cards(soup):
    group = soup.find('fieldset', id='theme')
    return group, {radio['value']: radio for radio in group.find_all('input', type='radio')}


class TestTheSettings:
    """The theme choice in a member's own settings."""

    def test_radio_cards_with_swatches_and_no_classic_picker(self, app, world):
        member = world['member']
        member.theme = 'forest'
        db.session.commit()
        client, _token = signed_in(app, member)
        soup = page(client.get('/user/settings'))
        assert soup.find('select', attrs={'name': 'theme'}) is None
        group, radios = cards(soup)
        assert group.find('legend').get_text() == 'Theme'
        assert {'piefed', 'forest', 'pyroclast'} <= set(radios)
        assert radios['forest'].has_attr('checked') and not radios['piefed'].has_attr('checked')
        card = radios['forest'].find_parent('label', class_='m-theme-card')
        assert card.find(class_='m-theme-name').get_text() == 'Forest'
        swatches = card.find_all('svg', attrs={'aria-hidden': 'true'})
        assert [svg['class'][1] for svg in swatches] == ['m-theme-swatch-light', 'm-theme-swatch-dark']
        assert all(len(svg.find_all('rect')) == 3 for svg in swatches)
        assert 'in this interface and the classic one' in group.find(class_='m-hint').get_text()
        assert soup.find(id='own-theme-link')

    def test_the_hint_says_when_their_own_theme_wins(self, app, world):
        member = world['member']
        assert sets.publish('user', member.id, None, data=default_data()) == []
        db.session.commit()
        client, _token = signed_in(app, member)
        group, _radios = cards(page(client.get('/user/settings')))
        assert group.find(class_='m-hint').get_text() == 'Your own theme is in use and replaces the theme picked here.'


class TestTheAppearancePage:
    """The theme choice on a community's Appearance page."""

    def url(self, world):
        return f"/community/{world['community'].id}/appearance"

    def post(self, client, token, world, **values):
        data = {'csrf_token': token, 'header': 'banner', 'banner_focus_x': '50', 'banner_focus_y': '50', **values}
        with patch('app.theme_routes.task_selector') as task:
            response = client.post(self.url(world), data=data)
        return response, task

    def test_the_theme_as_radio_cards(self, app, world):
        world['community'].theme = 'forest'
        db.session.commit()
        client, _token = signed_in(app, world['mod'])
        group, radios = cards(page(client.get(self.url(world))))
        assert 'disabled' in radios and radios['forest'].has_attr('checked')
        assert "this community's pages" in group.find(class_='m-hint').get_text()

    def test_saving_a_theme_federates_it(self, app, world):
        client, token = signed_in(app, world['mod'])
        response, task = self.post(client, token, world, theme='forest')
        assert response.status_code == 302
        db.session.expire_all()
        community = db.session.get(Community, world['community'].id)
        assert community.theme == 'forest'
        task.assert_called_once_with('edit_community', user_id=world['mod'].id, community_id=community.id)
        _response, task = self.post(client, token, world, theme='forest')
        task.assert_not_called()  # unchanged: nothing to federate

    def test_none_picked_keeps_it(self, app, world):
        world['community'].theme = 'retired-long-ago'  # not offered now, kept while nobody picks another
        db.session.commit()
        client, token = signed_in(app, world['mod'])
        for values in ({}, {'theme': ''}, {'theme': 'retired-long-ago'}):
            response, task = self.post(client, token, world, **values)
            assert response.status_code == 302
            task.assert_not_called()
        db.session.expire_all()
        assert db.session.get(Community, world['community'].id).theme == 'retired-long-ago'

    def test_a_theme_not_offered_is_refused(self, app, world):
        elsewhere = SiteDomain(domain='elsewhere.example', scheme='https')
        db.session.add(elsewhere)
        db.session.commit()
        other = CustomTheme(site_domain_id=elsewhere.id, name='Elsewhere', base_theme='forest', css='')
        db.session.add(other)
        db.session.commit()
        client, token = signed_in(app, world['mod'])
        for theme in ('nonesuch', f'custom:{other.id}'):
            response, _task = self.post(client, token, world, theme=theme)
            assert response.status_code == 400
            soup = page(response)
            assert 'Choose one of the themes.' in soup.find(class_='m-error-summary').get_text()
            group, _radios = cards(soup)
            assert group.find('ul', class_='m-error').get_text() == 'Choose one of the themes.'
            assert group['aria-describedby'] == 'theme-hint theme-errors'

    def test_the_hint_says_when_its_own_set_wins(self, app, world):
        assert sets.publish('community', world['community'].id, None, data=default_data()) == []
        db.session.commit()
        client, _token = signed_in(app, world['mod'])
        group, _radios = cards(page(client.get(self.url(world))))
        assert 'are in use and replace the theme picked here' in group.find(class_='m-hint').get_text()


class TestTheCompatibilityShell:
    """Classic community forms: inside the modern UI they offer no theme and leave the stored one alone."""

    def test_the_edit_form_has_no_theme_and_keeps_it(self, app, edited):
        (community, _owner, _ordinary, english), (client, token) = edited
        community.theme = 'forest'
        db.session.commit()
        configure(default_ui='modern')
        response, _render = _edit(app, client, token, community, english, theme='pyroclast', title='Renamed')
        assert response.status_code == 302
        db.session.expire_all()
        saved = db.session.get(Community, community.id)
        assert (saved.title, saved.theme) == ('Renamed', 'forest')
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.get(f'/community/{community.id}/edit')
        assert 'theme' not in render.call_args.kwargs['form']

    def test_the_classic_edit_form_still_sets_it(self, app, edited):
        (community, _owner, _ordinary, english), (client, token) = edited
        _edit(app, client, token, community, english, theme='pyroclast')
        db.session.expire_all()
        assert db.session.get(Community, community.id).theme == 'pyroclast'

    def test_a_new_community_in_the_modern_ui_has_no_theme(self, app, maker):
        configure(default_ui='modern')
        client, token, _founder = maker
        response, _render = _add(app, client, token, theme='pyroclast')
        assert response.status_code == 302
        assert db.session.query(Community).filter_by(name='brandnew').one().theme == ''  # the column's default
