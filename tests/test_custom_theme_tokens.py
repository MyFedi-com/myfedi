"""Custom themes in the modern UI: each custom theme can have a token set of its own, its "look". Covers who sees and
edits it, its stylesheet and where that is linked, the swatch in a picker, seeding a look from the theme's base,
archives, the editor, the API and the migration.
"""
import io
import json
import zipfile

import pytest
from flask import g
from flask_login import login_user

from app import db
from app.custom_themes import THEME_PREVIEW, custom_identifier
from app.models import Community, SiteDomain, ModLog, Site
from app.tables.themes import CustomTheme, TokenAsset, TokenSet, TokenSetVersion
from app.storefront import clear_domain_cache
from app.theme_code import ThemeCodeError, read_archive, write_archive
from app.tokens import (KINDS, classic_set, counterpart_href, default_tokens, find, own_set_shown, theme_swatch,
                        token_stylesheets)
from app.tokens import sets
from app.tokens.access import owner_visible
from app.tokens.seed import base_data, remove_theme_looks, seed_theme
from tests.factories import config_of, grant_permission
from tests.test_custom_themes_admin import BASE, themes_url
from tests.test_modern_ui_tokens import colour, default_data
from tests.two_domains import primary_request, onion_request

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(custom_themes_admin_world):
    return custom_themes_admin_world


def forest() -> dict:
    return base_data('forest')


def published(theme_id: int, data=None) -> TokenSet:
    assert sets.publish('theme', theme_id, None, data=data or forest()) == []
    db.session.commit()
    return sets.row_of('theme', theme_id)


def theme_default(domain, value):
    config_of(domain).default_theme = value
    db.session.commit()
    clear_domain_cache()


class TestTheOwnerKind:
    """A theme as the owner of a token set: who sees it, who edits it, and what is logged."""

    def test_a_theme_is_a_kind_of_owner(self):
        assert 'theme' in KINDS

    def test_its_set_is_seen_only_on_its_own_domain(self, app, world):
        with primary_request(app):
            assert owner_visible('theme', world['day'].id) is True
            assert owner_visible('theme', world['night'].id) is False
            assert owner_visible('theme', 999999) is False
        with onion_request(app):
            assert owner_visible('theme', world['night'].id) is True
            assert owner_visible('theme', world['day'].id) is False

    def test_its_holders_edit_it_from_any_domain(self, app, world):
        holder, admin = world['holder'].user, world['admin'].user
        with primary_request(app):
            assert sets.may_edit('theme', world['night'].id, holder) is True    # the onion's holder
            assert sets.may_edit('theme', world['day'].id, holder) is False     # not the default domain's
            assert sets.may_edit('theme', world['day'].id, admin) is True
            assert sets.may_edit('theme', 999999, admin) is False

    def test_publishing_rollback_and_removal_are_logged_for_admins(self, app, world):
        admin, night = world['admin'].user, world['night']
        with primary_request(app):
            assert sets.publish('theme', night.id, admin, data=forest()) == []
            assert sets.publish('theme', night.id, admin, data=default_data()) == []
            assert sets.rollback('theme', night.id, 1, admin) == []
            assert sets.remove('theme', night.id, admin) is True
            db.session.commit()
        entries = db.session.query(ModLog).filter(ModLog.action.like('%theme_look')).order_by(ModLog.id).all()
        assert [entry.action for entry in entries] == ['publish_theme_look', 'publish_theme_look',
                                                       'rollback_theme_look', 'remove_theme_look']
        assert {entry.link for entry in entries} == {f'admin/domains/{night.site_domain_id}/themes'}
        assert {entry.link_text for entry in entries} == {'Night'}
        assert all(entry.action in ModLog.admin_only_actions for entry in entries)

    def test_a_theme_gone_is_not_logged(self, app, world):
        night = world['night']
        published(night.id)
        row = sets.row_of('theme', night.id)
        db.session.delete(night)
        db.session.commit()
        sets._logged(row, world['admin'].user, 'remove')
        assert db.session.query(ModLog).filter_by(action='remove_theme_look').count() == 0


class TestTheStylesheet:
    """The stylesheet compiled from a theme's look."""

    def test_served_on_its_domain_in_the_layer_it_is_linked_into(self, app, world):
        row = published(world['day'].id)
        client = app.test_client()
        path = f'/tokens/theme/{world["day"].id}.css?v={row.id}-{row.version}'
        response = client.get(path, base_url=BASE)
        assert response.status_code == 200 and response.headers['Cache-Control'] == 'public, max-age=31536000, immutable'
        assert '@layer tokens.context' in response.get_data(as_text=True)
        for layer in ('domain', 'user', 'context'):
            assert f'@layer tokens.{layer}' in client.get(f'{path}&layer={layer}', base_url=BASE).get_data(as_text=True)
        assert client.get(f'{path}&layer=default', base_url=BASE).status_code == 404
        assert client.get(f'{path}&layer=viewer', base_url=BASE).status_code == 404

    def test_an_old_version_redirects_keeping_its_layer(self, app, world):
        row = published(world['day'].id)
        client = app.test_client()
        moved = client.get(f'/tokens/theme/{world["day"].id}.css?v=0&layer=user', base_url=BASE)
        assert moved.headers['Location'].endswith(f'v={row.id}-{row.version}&layer=user')
        plain = client.get(f'/tokens/theme/{world["day"].id}.css?v=0', base_url=BASE)
        assert plain.headers['Location'].endswith(f'v={row.id}-{row.version}')

    def test_another_domains_is_a_404(self, app, world):
        row = published(world['night'].id)
        response = app.test_client().get(f'/tokens/theme/{world["night"].id}.css?v={row.id}-{row.version}', base_url=BASE)
        assert response.status_code == 404

    def test_a_shipped_counterpart_in_any_layer(self, app, world):
        version = classic_set('forest')[1]
        client = app.test_client()
        assert '@layer tokens.domain' in client.get(f'/tokens/classic/forest.css?v={version}&layer=domain') \
            .get_data(as_text=True)
        assert client.get('/tokens/classic/forest.css?v=old&layer=user').headers['Location'] \
            .endswith(f'v={version}&layer=user')
        assert client.get(f'/tokens/classic/forest.css?v={version}&layer=nonesuch').status_code == 404

    def test_a_shared_upload_of_a_theme_is_cached_for_good(self, app, world, monkeypatch):
        from app.tokens.routes import _asset_response
        monkeypatch.setattr('app.tokens.routes.read', lambda row: b'x')
        asset = TokenAsset(owner_kind='theme', owner_id=world['day'].id, kind='image', mime_type='image/webp')
        with primary_request(app):
            assert _asset_response(asset, cached=True).headers['Cache-Control'] == \
                'public, max-age=31536000, immutable'


class TestTheLayersFallBack:
    """Which look fills each layer of a page when its owner has no set of its own."""

    def test_the_domain_default_themes_counterpart_fills_the_domain_layer(self, app, world):
        row = published(world['day'].id)
        theme_default(world['default'], custom_identifier(world['day'].id))
        with primary_request(app):
            assert token_stylesheets(None) == [f'/tokens/theme/{world["day"].id}.css?v={row.id}-{row.version}&layer=domain']

    def test_a_shipped_default_theme_and_piefed(self, app, world):
        theme_default(world['default'], 'forest')
        with primary_request(app):
            assert token_stylesheets(None) == [f'/tokens/classic/forest.css?v={classic_set("forest")[1]}&layer=domain']
        theme_default(world['default'], 'piefed')
        with primary_request(app):
            assert token_stylesheets(None) == []

    def test_the_domains_own_set_wins(self, app, world):
        theme_default(world['default'], 'forest')
        with primary_request(app):
            instance_id = world['default'].instance_id
            assert sets.publish('domain', instance_id, None, data=default_data()) == []
            db.session.commit()
            assert [href.split('?')[0] for href in token_stylesheets(None)] == [f'/tokens/domain/{instance_id}.css']

    def test_a_custom_theme_without_a_published_set_gives_nothing(self, app, world):
        theme_default(world['default'], custom_identifier(world['day'].id))
        with primary_request(app):
            assert token_stylesheets(None) == []
            assert counterpart_href(None, 'user') is None and counterpart_href('', 'user') is None
            assert counterpart_href('nonesuch', 'user') is None

    def test_another_domains_custom_theme_counts_nowhere_here(self, app, world):
        published(world['night'].id)
        with primary_request(app):
            assert counterpart_href(custom_identifier(world['night'].id), 'domain') is None

    def test_a_local_communitys_theme_fills_the_context_layer(self, app, world):
        row = published(world['day'].id)
        community = world['two_domains'].local_community('woodworking', world['default'])
        community.theme = custom_identifier(world['day'].id)
        db.session.commit()
        with primary_request(app):
            assert token_stylesheets(('community', community.id)) == \
                [f'/tokens/theme/{world["day"].id}.css?v={row.id}-{row.version}']
            community.theme = 'forest'
            assert token_stylesheets(('community', community.id)) == \
                [f'/tokens/classic/forest.css?v={classic_set("forest")[1]}']
            assert sets.publish('community', community.id, None, data=default_data()) == []
            db.session.commit()
            assert [href.split('?')[0] for href in token_stylesheets(('community', community.id))] == \
                [f'/tokens/community/{community.id}.css']   # its own set wins

    def test_a_profile_has_no_theme_choice_of_its_own(self, app, world):
        user = world['holder'].user
        user.theme = 'forest'
        db.session.commit()
        with primary_request(app):
            assert token_stylesheets(('profile', user.id)) == []

    def test_the_viewers_theme_fills_their_layer(self, app, world):
        row = published(world['day'].id)
        user = world['admin'].user
        user.theme = custom_identifier(world['day'].id)
        db.session.commit()
        with primary_request(app):
            login_user(user)
            assert token_stylesheets(None) == [f'/tokens/theme/{world["day"].id}.css?v={row.id}-{row.version}&layer=user']
            assert sets.publish('user', user.id, None, data=default_data()) == []
            db.session.commit()
            assert [href.split('?')[0] for href in token_stylesheets(None)] == [f'/tokens/user/{user.id}.css']

    def test_a_theme_holders_preview_shows_over_their_own(self, app, world):
        row = published(world['day'].id)
        admin = world['admin'].user
        with primary_request(app):
            login_user(admin)
            from flask import session
            session[THEME_PREVIEW] = {'domain_id': world['default'].id, 'theme': custom_identifier(world['day'].id)}
            assert token_stylesheets(None) == [f'/tokens/theme/{world["day"].id}.css?v={row.id}-{row.version}&layer=user']
            admin.theme = custom_identifier(world['day'].id)   # the same theme: linked once
            assert token_stylesheets(None) == [f'/tokens/theme/{world["day"].id}.css?v={row.id}-{row.version}&layer=user']


class TestTheSwatch:
    """The colours a picker shows for a theme."""

    def test_a_shipped_theme_a_custom_one_and_piefed(self, app, world):
        defaults = default_tokens().colors
        hexed = '#%02x%02x%02x' % defaults['surface']['light']
        with primary_request(app):
            assert theme_swatch('piefed')['light'][0] == hexed
            assert theme_swatch(None)['light'][0] == hexed
            forest_colours = classic_set('forest')[0].colors
            assert theme_swatch('forest')['dark'][2] == '#%02x%02x%02x' % forest_colours['accent']['dark']
            assert theme_swatch(custom_identifier(world['day'].id))['light'][0] == hexed   # nothing published yet
            data = default_data()
            data['color']['surface']['light'] = colour('#fafafa')
            published(world['day'].id, data)
            assert theme_swatch(custom_identifier(world['day'].id))['light'][0] == '#fafafa'
            assert theme_swatch(custom_identifier(world['night'].id))['light'][0] == hexed   # not this domain's

    def test_whether_an_owner_has_its_own_set(self, app, world):
        with primary_request(app):
            assert own_set_shown('theme', world['day'].id) is False
            published(world['day'].id)
            assert own_set_shown('theme', world['day'].id) is True
            assert own_set_shown('theme', True) is False and own_set_shown('theme', 'x') is False


class TestSeeding:
    """The look a new theme starts with, and what removing it takes along."""

    def test_a_copy_of_a_shipped_theme_starts_with_its_counterpart(self, app, world):
        response = world['admin'].post(themes_url(world['default'], '/copy'), source='forest')
        assert response.status_code == 302
        theme = db.session.query(CustomTheme).filter_by(name='Copy of Forest').one()
        row = sets.row_of('theme', theme.id)
        assert row.published == forest() and row.version == 1 and row.published_by_id is None
        assert db.session.query(ModLog).filter_by(action='publish_theme_look').count() == 0   # part of the creation

    def test_a_copy_of_piefed_starts_with_the_defaults(self, app, world):
        world['admin'].post(themes_url(world['default'], '/copy'), source='piefed')
        theme = db.session.query(CustomTheme).filter(CustomTheme.base_theme == 'piefed').one()
        assert sets.row_of('theme', theme.id).published == base_data(None) == base_data('nonesuch')

    def test_a_copy_of_a_custom_theme_copies_its_look_and_its_uploads(self, app, world, tmp_path, monkeypatch):
        day = world['day']
        image = TokenAsset(owner_kind='theme', owner_id=day.id, kind='image', name='banner.webp',
                           path='/static/media/tokens/source.bin', mime_type='image/webp', size=3, digest='b' * 64,
                           width=10, height=5, created_at=db.func.now())
        gone = TokenAsset(owner_kind='theme', owner_id=day.id, kind='font', name='f.woff2',
                          path='/static/media/tokens/gone.bin', mime_type='font/woff2', size=3, digest='c' * 64,
                          created_at=db.func.now())
        db.session.add_all([image, gone])
        db.session.commit()
        data = default_data()
        data['imagery'] = {'banner': {'$type': 'image', '$value': {'asset': image.id, 'alt': 'Hills'}}}
        with primary_request(app):
            published(day.id, data)
        monkeypatch.setattr('app.tokens.assets.read',
                            lambda asset: b'img' if asset.id == image.id else (_ for _ in ()).throw(OSError()))
        monkeypatch.setattr('app.tokens.assets._store', lambda stored: '/static/media/tokens/copy.bin')
        world['admin'].post(themes_url(world['default'], '/copy'), source=custom_identifier(day.id))
        copy = db.session.query(CustomTheme).filter_by(name='Copy of Daylight').one()
        copies = db.session.query(TokenAsset).filter_by(owner_kind='theme', owner_id=copy.id).all()
        assert [(asset.name, asset.path, asset.digest) for asset in copies] == \
            [('banner.webp', '/static/media/tokens/copy.bin', 'b' * 64)]   # the missing font is left out
        look = sets.row_of('theme', copy.id).published
        assert look['imagery']['banner']['$value']['asset'] == copies[0].id

    def test_a_copied_font_is_named_by_its_copy(self, app, world, monkeypatch):
        day = world['day']
        font = TokenAsset(owner_kind='theme', owner_id=day.id, kind='font', name='Display.woff2',
                          path='/static/media/tokens/font.bin', mime_type='font/woff2', size=3, digest='e' * 64,
                          created_at=db.func.now())
        db.session.add(font)
        db.session.commit()
        data = default_data()
        data['type']['heading'] = {'$type': 'fontFamily', '$value': f'asset:{font.id}'}
        data['type']['body'] = {'$type': 'fontFamily', '$value': 'asset:999999'}   # none such: left as it was
        monkeypatch.setattr('app.tokens.assets.read', lambda asset: b'wOF2')
        monkeypatch.setattr('app.tokens.assets._store', lambda stored: '/static/media/tokens/copy.bin')
        from app.tokens.seed import _copied_uploads, _remapped
        with primary_request(app):
            moved = _copied_uploads(day.id, world['night'].id)
            remapped = _remapped(data, moved)
        assert remapped['type']['heading']['$value'] == f'asset:{moved[font.id]}' and moved[font.id] != font.id
        assert remapped['type']['body']['$value'] == 'asset:999999'
        assert data['type']['heading']['$value'] == f'asset:{font.id}'   # the source's own set is untouched

    def test_nothing_is_published_when_nothing_passes(self, app, world, monkeypatch):
        monkeypatch.setattr('app.tokens.seed.base_data', lambda base_theme: {'colour': 1})
        with primary_request(app):
            seed_theme(world['day'])
            assert sets.row_of('theme', world['day'].id) is None

    def test_a_source_whose_look_fails_seeds_from_the_base(self, app, world):
        day = world['day']
        db.session.add(TokenSet(owner_kind='theme', owner_id=day.id, published={'colour': 1}, version=1,
                                updated_at=db.func.now()))
        db.session.commit()
        world['admin'].post(themes_url(world['default'], '/copy'), source=custom_identifier(day.id))
        copy = db.session.query(CustomTheme).filter_by(name='Copy of Daylight').one()
        assert sets.row_of('theme', copy.id).published == forest()

    def test_a_theme_with_a_look_keeps_it(self, app, world):
        with primary_request(app):
            published(world['day'].id, default_data())
            seed_theme(world['day'], data=forest())
            assert sets.row_of('theme', world['day'].id).published == default_data()

    def test_an_archives_look_when_it_passes_else_the_base(self, app, world):
        with primary_request(app):
            seed_theme(world['day'], data=default_data())
            assert sets.row_of('theme', world['day'].id).published == default_data()
            seed_theme(world['night'], data={'colour': 1})
            assert sets.row_of('theme', world['night'].id).published == forest()

    def test_removing_looks_takes_their_sets_history_and_uploads(self, app, world):
        day = world['day']
        published(day.id)
        db.session.add(TokenAsset(owner_kind='theme', owner_id=day.id, kind='image', name='a.webp', path='/x',
                                  mime_type='image/webp', size=1, digest='d' * 64, created_at=db.func.now()))
        db.session.commit()
        with primary_request(app):
            remove_theme_looks([])
            remove_theme_looks([day.id])
            db.session.commit()
            assert find('theme', day.id) is None
        assert db.session.query(TokenSetVersion).count() == 0
        assert db.session.query(TokenAsset).count() == 0

    def test_deleting_a_theme_removes_its_look(self, app, world):
        world['admin'].post(themes_url(world['default'], '/copy'), source='forest')
        theme = db.session.query(CustomTheme).filter_by(name='Copy of Forest').one()
        assert world['admin'].post(themes_url(world['default'], f'/{theme.id}/delete')).status_code == 302
        assert db.session.query(TokenSet).filter_by(owner_kind='theme', owner_id=theme.id).count() == 0

    def test_deleting_a_domain_removes_its_themes_looks(self, app, world):
        spare = SiteDomain(domain='spare.example', scheme='https')
        db.session.add(spare)
        db.session.commit()
        theme = CustomTheme(site_domain_id=spare.id, name='Spare', base_theme='forest', css='')
        db.session.add(theme)
        db.session.commit()
        published(theme.id)
        published(world['day'].id)
        grant_permission(world['admin'].user, 'manage domains')
        assert world['admin'].post(f'/admin/domains/{spare.id}/delete').status_code == 302
        assert db.session.get(SiteDomain, spare.id) is None
        assert [row.owner_id for row in db.session.query(TokenSet).filter_by(owner_kind='theme')] == [world['day'].id]


class TestArchives:
    """A theme's look in an exported or imported archive."""

    def test_an_export_holds_the_published_look(self, app, world):
        published(world['day'].id)
        response = world['admin'].post(themes_url(world['default'], f'/{world["day"].id}/export'))
        archive = zipfile.ZipFile(io.BytesIO(response.get_data()))
        assert json.loads(archive.read('tokens.json')) == forest()
        found = read_archive(response.get_data())
        assert found.tokens == forest()

    def test_a_theme_without_a_look_exports_none(self, app, world):
        response = world['admin'].post(themes_url(world['default'], f'/{world["day"].id}/export'))
        assert 'tokens.json' not in zipfile.ZipFile(io.BytesIO(response.get_data())).namelist()

    @pytest.mark.parametrize('content, error', [(b'{', 'tokens.json: not valid JSON.'),
                                                (b'[]', 'tokens.json: not a JSON object.'),
                                                (b'\xff', 'tokens.json: not valid JSON.')])
    def test_a_look_that_is_not_an_object_is_refused(self, app, world, content, error):
        data, _missing = write_archive(world['day'])
        buffer = io.BytesIO(data)
        with zipfile.ZipFile(buffer, 'a') as archive:
            archive.writestr('tokens.json', content)
        with pytest.raises(ThemeCodeError) as raised:
            read_archive(buffer.getvalue())
        assert str(raised.value) == error

    def test_an_import_takes_the_archives_look(self, app, world):
        with primary_request(app):
            data, _missing = write_archive(world['day'], default_data())
        from tests.test_theme_code_import import post as import_post
        response = import_post(world['admin'], world['default'], data)
        assert response.status_code == 302
        imported = db.session.query(CustomTheme).filter(CustomTheme.id != world['day'].id,
                                                        CustomTheme.site_domain_id == world['default'].id).one()
        assert sets.row_of('theme', imported.id).published == default_data()


class TestTheEditor:
    """The token editor, opened for a theme."""

    def test_its_holders_edit_it(self, app, world):
        night = world['night']
        assert world['holder'].get(f'/admin/themes/{night.id}/look').status_code == 200
        assert world['holder'].get(f'/admin/themes/{world["day"].id}/look').status_code == 404
        assert world['holder'].get('/admin/themes/999999/look').status_code == 404
        assert world['holder'].get('/admin/themes/0/look').status_code == 404

    def test_the_themes_page_links_each_look(self, app, world):
        page = world['admin'].get(themes_url(world['default'])).get_data(as_text=True)
        assert f'/admin/themes/{world["day"].id}/look' in page
        assert 'theme-customize-link' not in page   # no customizer set


class TestTheApi:
    """The token set API, for a theme."""

    def test_the_owners_list_names_this_domains_themes(self, app, world):
        from tests.test_customizer import api
        owners = api(app, 'get', '/owners', world['admin'].user, base_url=BASE).get_json()
        themes = [owner for owner in owners if owner['kind'] == 'theme']
        assert themes == [{'kind': 'theme', 'owner': world['day'].id, 'name': 'Daylight'}]

    def test_a_looks_draft_previews_as_a_sites_look(self, app, world):
        from urllib.parse import urlsplit
        from app.utils import set_setting
        from tests.test_customizer import api
        set_setting('customizer_url', 'https://customizer.example')
        admin, day = world['admin'].user, world['day']
        draft = {'density': {'$type': 'number', '$value': 1.1}}
        assert api(app, 'put', f'/sets/theme/{day.id}/draft', admin, json=draft, base_url=BASE).status_code == 200
        answer = api(app, 'post', f'/sets/theme/{day.id}/preview', admin, base_url=BASE).get_json()
        path = urlsplit(answer['url']).path
        client = app.test_client()
        response = client.get(path, base_url=BASE)
        assert response.status_code == 200 and path + '/draft.css' in response.get_data(as_text=True)
        css = client.get(path + '/draft.css', base_url=BASE).get_data(as_text=True)
        assert '@layer tokens.domain' in css and '1.1' in css
        assert client.get(path + '/domain.css', base_url=BASE).status_code == 404


class TestTheMigration:
    """The migration that gives each existing theme a look."""

    def test_it_seeds_each_theme_from_its_base(self, app, world, db_session):
        from tests.test_custom_themes import _migration
        migration = _migration('f3a7c1e9d5b2_*.py')
        db.session.add(CustomTheme(site_domain_id=world['default'].id, name='Odd', base_theme='../x', css=''))
        db.session.commit()
        published(world['night'].id, default_data())
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        with db.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
        rows = {row.owner_id: row for row in db.session.query(TokenSet).filter_by(owner_kind='theme')}
        odd = db.session.query(CustomTheme).filter_by(name='Odd').one()
        assert rows[world['day'].id].published == forest()
        assert rows[odd.id].published == base_data(None)
        assert rows[world['night'].id].published == default_data()   # one with a look keeps it
        assert db.session.query(TokenSetVersion).count() == 3
        with db.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
        db.session.expire_all()
        assert db.session.query(TokenSet).filter_by(owner_kind='theme').count() == 0
