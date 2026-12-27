"""Uploaded fonts and banner images in token sets (modern UI plan P8 tasks 4, 5): checking and re-encoding, storing,
serving with the owner's visibility, removal, the set's references, compiling, the banner on pages, the editor and
the API."""
import io
import os

import pytest
from bs4 import BeautifulSoup
from PIL import Image

from app import db
from app.tables.themes import TokenAsset
from app.tokens import assets as token_assets
from app.tokens import sets, store
from app.tokens.validate import parse
from tests import test_token_sets
from tests.test_profile_customization import signed_in

pytestmark = pytest.mark.usefixtures('site')


def woff2(family='Test Sans', names=True) -> bytes:
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(['.notdef', 'A'])
    builder.setupCharacterMap({0x41: 'A'})
    pen = TTGlyphPen(None)
    pen.moveTo((0, 0))
    pen.lineTo((500, 700))
    pen.lineTo((1000, 0))
    pen.closePath()
    glyph = pen.glyph()
    builder.setupGlyf({'.notdef': glyph, 'A': glyph})
    builder.setupHorizontalMetrics({'.notdef': (1000, 0), 'A': (1000, 0)})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupOS2()
    builder.setupPost()
    if names:
        builder.setupNameTable({'familyName': family, 'styleName': 'Regular'})
    builder.font.flavor = 'woff2'
    out = io.BytesIO()
    builder.save(out)
    return out.getvalue()


def picture(fmt='PNG', size=(40, 20), mode='RGB') -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, (200, 100, 50) if mode == 'RGB' else 0).save(out, format=fmt)
    return out.getvalue()


@pytest.fixture
def world(app, db_session):
    import app as app_package
    for key in app_package.redis_client.scan_iter('token-asset-uploads:*'):   # the attempts counter, per test
        app_package.redis_client.delete(key)
    made = test_token_sets.world.__wrapped__(app, db_session)
    yield made
    for row in db.session.query(TokenAsset).all():   # their stored files, which live in the working tree
        token_assets._unlink(row.path)


def banner_set(asset_id, **value):
    return {'imagery': {'banner': {'$type': 'image', '$value': {'asset': asset_id, 'alt': 'Shavings', **value}}}}


def font_set(asset_id):
    return {'type': {'heading': {'$type': 'fontFamily', '$value': f'asset:{asset_id}'}}}


class TestChecking:
    def test_a_font_is_parsed_and_saved_again(self):
        stored = token_assets.font_bytes(woff2())
        assert stored.startswith(b'wOF2')

    @pytest.mark.parametrize('data, message', [
        (b'OTTO' + b'\0' * 40, 'A font must be a WOFF2 file.'),
        (b'wOF2' + b'\0' * 40, 'A font must be a WOFF2 file.'),   # too short for a header
        (b'wOF2' + b'\0' * 60, 'That font could not be read.'),
        (b'wOF2ttcf' + b'\0' * 60, 'A font collection cannot be used'),
        (b'wOF2' + b'\0' * 12 + (5 * 1024 * 1024).to_bytes(4, 'big') + b'\0' * 40, 'too large once unpacked'),
    ])
    def test_what_is_not_a_woff2_font(self, data, message):
        with pytest.raises(token_assets.AssetError, match=message):
            token_assets.font_bytes(data)

    def test_a_font_with_no_names(self):
        with pytest.raises(token_assets.AssetError, match='no names'):
            token_assets.font_bytes(woff2(names=False))

    def test_the_child_is_limited(self, monkeypatch):
        """Security review: fontTools runs in a child with memory and CPU limits, and a time limit."""
        import subprocess
        monkeypatch.setattr(token_assets, '_FONT_CHILD', 'import time; time.sleep(5)')
        monkeypatch.setitem(token_assets.FONT_LIMITS, 'timeout', 0.5)
        with pytest.raises(token_assets.AssetError, match='could not be read'):
            token_assets.font_bytes(woff2())
        monkeypatch.setattr(token_assets, '_FONT_CHILD', "import sys; sys.stdout.buffer.write(b'not a font')")
        with pytest.raises(token_assets.AssetError, match='could not be read'):
            token_assets.font_bytes(woff2())
        monkeypatch.setattr(token_assets, '_FONT_CHILD', 'import resource\nresource.setrlimit(resource.RLIMIT_AS, '
                            '(MEMORY, MEMORY))\nprint(resource.getrlimit(resource.RLIMIT_AS)[0], SECONDS, end=\'\')')
        child = subprocess.run([__import__('sys').executable, '-I', '-c', token_assets._child_code()], input=b'',
                               capture_output=True)
        assert child.stdout.decode() == f"{token_assets.FONT_LIMITS['memory']} {token_assets.FONT_LIMITS['seconds']}"


    def test_an_image_is_re_encoded_as_webp_and_shrunk(self):
        stored, width, height = token_assets.image_bytes(picture('JPEG', (3000, 1000)))
        assert stored[8:12] == b'WEBP' and (width, height) == (2400, 800)
        assert token_assets.image_bytes(picture('PNG', (10, 10), 'P'))[1:] == (10, 10)
        assert token_assets.image_bytes(picture('WEBP'))[1:] == (40, 20)

    @pytest.mark.parametrize('data', [picture('GIF'), b'not an image', picture('BMP')])
    def test_what_is_not_an_image_it_takes(self, data):
        with pytest.raises(token_assets.AssetError):
            token_assets.image_bytes(data)

    def test_names(self):
        assert token_assets.clean_name('../../etc/Pass wd!.woff2') == 'Pass wd'
        assert token_assets.clean_name('C:\\fonts\\My Font.woff2') == 'My Font'
        assert token_assets.clean_name('') == 'upload' and len(token_assets.clean_name('x' * 300)) == 100


class TestStoring:
    def test_add_list_serve_remove(self, app, world):
        cid = world['community'].id
        with app.test_request_context('/'):
            font = token_assets.add('community', cid, 'Display.woff2', woff2())
            image = token_assets.add('community', cid, 'banner.png', picture())
            db.session.commit()
            assert [row.kind for row in token_assets.assets_of('community', cid)] == ['font', 'image']
            assert token_assets.asset_kinds('community', cid) == {font.id: 'font', image.id: 'image'}
            url = token_assets.asset_url(image)
            assert url == f'/tokens/assets/{image.id}.webp?v={image.digest[:12]}'
            assert os.path.isfile(f'app{image.path}')
        client = app.test_client()
        assert client.get(url).status_code == 404   # unpublished: its editors' alone (security review)
        editor, _token = signed_in(app, world['mod'])
        unpublished = editor.get(url)
        assert unpublished.status_code == 200 and unpublished.headers['Cache-Control'] == 'no-store'
        with app.test_request_context('/'):
            store('community', cid, banner_set(image.id))
            db.session.commit()
        from tests.conftest import forget_login
        forget_login()
        client = app.test_client()
        served = client.get(url)
        assert served.status_code == 200 and served.mimetype == 'image/webp'
        assert served.headers['Content-Security-Policy'] == "default-src 'none'"
        assert served.headers['Cache-Control'].startswith('private')
        assert client.get(f'/tokens/assets/{image.id}.webp?v=old').status_code == 404   # no hint to the right one
        assert client.get(f'/tokens/assets/{image.id}.woff2?v={image.digest[:12]}').status_code == 404
        assert client.get('/tokens/assets/99999999999.webp').status_code == 404
        world['community'].private = True
        db.session.commit()
        assert client.get(url).status_code == 404   # as the owner's stylesheet: members only
        with app.test_request_context('/'):
            store('community', cid, {})   # a set that no longer uses it, so it may go
            token_assets.remove(image)
            db.session.commit()
            assert not os.path.isfile(f'app{image.path}')

    def test_the_limits(self, app, world, monkeypatch):
        cid = world['community'].id
        with app.test_request_context('/'):
            with pytest.raises(token_assets.AssetError, match='A font is at most'):
                token_assets.add('community', cid, 'big.woff2', b'wOF2' + b'\0' * token_assets.FONT_BYTES)
            with pytest.raises(token_assets.AssetError, match='An image is at most'):
                token_assets.add('community', cid, 'big.png', b'\0' * (token_assets.IMAGE_BYTES + 1))
            monkeypatch.setattr(token_assets, 'ASSETS_MAX', 1)
            token_assets.add('community', cid, 'one.png', picture())
            with pytest.raises(token_assets.AssetError, match='at most 1 uploads'):
                token_assets.add('community', cid, 'two.png', picture())
            monkeypatch.setattr(token_assets, 'ASSETS_MAX', 8)
            monkeypatch.setattr(token_assets, 'OWNER_BYTES', 10)
            with pytest.raises(token_assets.AssetError, match='together'):
                token_assets.add('community', cid, 'two.png', picture())

    def test_one_the_published_set_uses_stays(self, app, world):
        cid = world['community'].id
        with app.test_request_context('/'):
            font = token_assets.add('community', cid, 'f.woff2', woff2())
            assert store('community', cid, font_set(font.id)) == []
            db.session.commit()
            with pytest.raises(token_assets.AssetError, match='published theme uses'):
                token_assets.remove(font)
        from tests.conftest import forget_login
        forget_login()
        served = app.test_client().get(token_assets.asset_url(font))   # a font the published set uses: public
        assert served.status_code == 200 and served.mimetype == 'font/woff2'

    def test_the_owner_takes_them_with_it(self, app, world):
        with app.test_request_context('/'):
            row = token_assets.add('community', world['community'].id, 'b.png', picture())
            mine = token_assets.add('user', world['member'].id, 'b.png', picture())
            db.session.commit()
            world['community'].delete_dependencies()
            world['member'].delete_dependencies()
            db.session.commit()
            assert db.session.query(TokenAsset).count() == 0
            assert not os.path.isfile(f'app{row.path}') and not os.path.isfile(f'app{mine.path}')

    def test_unlink_touches_only_stored_names(self, app, tmp_path):
        outside = tmp_path / 'keep.bin'
        outside.write_bytes(b'x')
        with app.test_request_context('/'):
            token_assets._unlink(str(outside))
            token_assets._unlink('/static/media/tokens/../../../etc/passwd')
            os.makedirs(token_assets.MEDIA, exist_ok=True)
            link = os.path.join(token_assets.MEDIA, 'a' * 32 + '.bin')
            os.symlink(str(outside), link)
            try:
                token_assets._unlink('/static/media/tokens/' + 'a' * 32 + '.bin')
            finally:
                os.unlink(link)
        assert outside.exists()


class TestInASet:
    def test_references_must_be_the_owners(self, app, world):
        cid = world['community'].id
        with app.test_request_context('/'):
            font = token_assets.add('community', cid, 'f.woff2', woff2())
            image = token_assets.add('community', cid, 'b.png', picture())
            kinds = token_assets.asset_kinds('community', cid)
            assert parse(font_set(font.id), assets=kinds)[1] == []
            assert parse(font_set(font.id))[1][0].startswith('type.heading: must be one of')   # no owner: none
            assert parse(font_set(image.id), assets=kinds)[1]   # an image is not a font
            assert parse(font_set('x'), assets=kinds)[1]
            tokens, failures = parse(banner_set(image.id, focus=[10, 90]), assets=kinds)
            assert failures == [] and tokens.banner == {'asset': image.id, 'alt': 'Shavings', 'decorative': False,
                                                        'focus': [10, 90]}
            assert parse(banner_set(image.id, alt='', decorative=True), assets=kinds)[1] == []

    @pytest.mark.parametrize('value, message', [
        ('not an object', 'not an image'), ({'asset': 1, 'colour': 'red'}, 'not an image'),
        ({'asset': 'x', 'alt': 'a'}, 'uploaded for this theme'), ({'asset': True, 'alt': 'a'}, 'uploaded for this theme'),
        ({'asset': 'IMAGE', 'alt': ''}, 'describe the banner'), ({'asset': 'IMAGE', 'alt': 'a' * 501}, 'describe'),
        ({'asset': 'IMAGE', 'alt': 'a', 'decorative': 'yes'}, 'true or false'),
        ({'asset': 'IMAGE', 'alt': 'a', 'focus': [1]}, 'focus'), ({'asset': 'IMAGE', 'alt': 'a', 'focus': [1, 101]}, 'focus'),
        ({'asset': 'IMAGE', 'alt': 'a', 'focus': [True, 1]}, 'focus'),
    ])
    def test_a_bad_banner_is_named(self, app, world, value, message):
        with app.test_request_context('/'):
            image = token_assets.add('community', world['community'].id, 'b.png', picture())
            if isinstance(value, dict) and value.get('asset') == 'IMAGE':
                value = dict(value, asset=image.id)
            data = {'imagery': {'banner': {'$type': 'image', '$value': value}}}
            failures = parse(data, assets={image.id: 'image'})[1]
            assert failures and message in failures[0]

    def test_compiled_with_its_font_face(self, app, world):
        cid = world['community'].id
        with app.test_request_context('/'):
            font = token_assets.add('community', cid, 'f.woff2', woff2())
            store('community', cid, font_set(font.id))
            db.session.commit()
            from app.tokens import find, stylesheet
            css = stylesheet(find('community', cid))
            url = token_assets.asset_url(font)
            assert css.startswith(f"@font-face {{ font-family: 'pf-font-{font.id}'; src: url('{url}') format('woff2');")
            assert f"--m-font-heading: 'pf-font-{font.id}', system-ui, sans-serif;" in css
            from app.tokens.compile import compile_css, declarations, font_faces
            tokens = parse(font_set(font.id), assets={font.id: 'font'})[0]
            assert font_faces(tokens, {font.id: 'https://evil.example/x.woff2'}) == []   # only the site's own shape
            assert declarations(tokens, {}) == []   # a font with no address is no family
            assert 'pf-font' not in compile_css(tokens, 'context')

    def test_referenced(self):
        assert token_assets.referenced({'type': {'body': {'$value': 'asset:3'}, 'heading': {'$value': 'inter'}},
                                        'imagery': {'banner': {'$value': {'asset': 4}}}}) == {3, 4}
        for data in (None, {'type': 'x', 'imagery': 'y'}, {'type': {'body': 'x'}},
                     {'imagery': {'banner': {'$value': {'asset': True}}}}, {'type': {'body': {'$value': 'asset:x'}}}):
            assert token_assets.referenced(data) == set()


def page(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestOnPages:
    def test_the_communitys_theme_banner(self, app, world):
        from tests.test_modern_ui import configure
        configure(default_ui='modern')
        cid = world['community'].id
        with app.test_request_context('/'):
            image = token_assets.add('community', cid, 'b.png', picture())
            store('community', cid, banner_set(image.id, focus=[20, 30]))
            db.session.commit()
            url = token_assets.asset_url(image)
        client, _token = signed_in(app, world['member'])
        banner = page(client.get(f"/c/{world['community'].name}")).find('img', class_='m-front-banner')
        assert banner['src'] == url and banner['alt'] == 'Shavings' and banner['style'] == 'object-position: 20% 30%'
        world['member'].allow_community_themes = False
        db.session.commit()
        assert page(client.get(f"/c/{world['community'].name}")).find('img', class_='m-front-banner') is None

    def test_a_profiles_decorative_banner(self, app, world):
        from tests.test_modern_ui import configure
        configure(default_ui='modern')
        member = world['member']
        with app.test_request_context('/'):
            image = token_assets.add('profile', member.id, 'b.png', picture())
            store('profile', member.id, banner_set(image.id, alt='', decorative=True))
            db.session.commit()
        client, _token = signed_in(app, world['mod'])
        banner = page(client.get(f'/u/{member.user_name}')).find('img', class_='m-front-banner')
        assert banner['alt'] == '' and banner['src'].startswith(f'/tokens/assets/{image.id}.webp')

    def test_no_banner_without_one(self, app, world):
        from app.tokens import context_banner
        with app.test_request_context('/'):
            store('community', world['community'].id, {})
            db.session.commit()
            for context in (None, ('community', world['community'].id), ('community', True), ('team', 1),
                            ('community', 999999)):
                assert context_banner(context) is None


class TestTheEditor:
    def url(self, world):
        return f"/community/{world['community'].id}/appearance/theme"

    def test_upload_use_and_remove(self, app, world):
        client, token = signed_in(app, world['mod'])
        sent = client.post(self.url(world), data={'csrf_token': token, 'action': 'upload',
                                                  'file': (io.BytesIO(woff2()), 'Display.woff2')},
                           content_type='multipart/form-data')
        assert sent.status_code == 302
        client.post(self.url(world), data={'csrf_token': token, 'action': 'upload',
                                           'file': (io.BytesIO(picture()), 'shavings.png')},
                    content_type='multipart/form-data')
        font, image = token_assets.assets_of('community', world['community'].id)
        shown = page(client.get(self.url(world)))
        assert shown.find('option', value=f'asset:{font.id}').get_text() == 'Uploaded: Display'
        assert shown.find(id='banner-asset').find('option', value=str(image.id))
        posted = {'csrf_token': token, 'action': 'publish', 'type-heading': f'asset:{font.id}',
                  'banner-asset': str(image.id), 'banner-alt': 'Shavings', 'banner-focus-x': '10', 'banner-focus-y': '90'}
        assert client.post(self.url(world), data=posted).status_code == 302
        row = sets.row_of('community', world['community'].id)
        assert row.published['imagery']['banner']['$value'] == {'asset': image.id, 'alt': 'Shavings',
                                                                 'decorative': False, 'focus': [10, 90]}
        shown = page(client.get(self.url(world)))
        assert shown.find(id='banner-alt')['value'] == 'Shavings'
        refused = page(client.post(self.url(world), data={'csrf_token': token, 'action': 'delete_asset',
                                                          'asset': str(font.id)}))
        assert 'published theme uses' in refused.find(id='theme-failures').get_text()
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'publish'}).status_code == 302
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'delete_asset',
                                                  'asset': str(font.id)}).status_code == 302
        assert [row.kind for row in token_assets.assets_of('community', world['community'].id)] == ['image']

    def test_mistakes(self, app, world):
        client, token = signed_in(app, world['mod'])
        none = page(client.post(self.url(world), data={'csrf_token': token, 'action': 'upload'}))
        assert 'Choose a file' in none.find(id='theme-failures').get_text()
        bad = page(client.post(self.url(world), data={'csrf_token': token, 'action': 'upload',
                                                      'file': (io.BytesIO(b'nope'), 'x.png')},
                               content_type='multipart/form-data'))
        assert 'could not be read' in bad.find(id='theme-failures').get_text()
        for asset in ('x', '99999999999', '999999'):
            assert client.post(self.url(world), data={'csrf_token': token, 'action': 'delete_asset',
                                                      'asset': asset}).status_code == 404
        unreadable = page(client.post(self.url(world), data={'csrf_token': token, 'action': 'save', 'banner-asset': 'x'}))
        assert 'imagery.banner: not a number' in unreadable.find(id='theme-failures').get_text()
        with app.test_request_context('/'):
            other = token_assets.add('user', world['mod'].id, 'b.png', picture())
            db.session.commit()
        assert client.post(self.url(world), data={'csrf_token': token, 'action': 'delete_asset',
                                                  'asset': str(other.id)}).status_code == 404


class TestTheAPI:
    def test_upload_list_remove(self, app, world):
        from tests.test_customizer import api
        mod, path = world['mod'], f"/sets/community/{world['community'].id}/assets"
        sent = api(app, 'post', path, mod, data={'file': (io.BytesIO(woff2()), 'f.woff2')},
                   content_type='multipart/form-data')
        assert sent.status_code == 201 and sent.get_json()['reference'].startswith('asset:')
        listed = api(app, 'get', path, mod).get_json()
        assert [item['kind'] for item in listed] == ['font']
        assert api(app, 'post', path, mod).get_json() == {'failures': ['send the file as the multipart field "file"']}
        bad = api(app, 'post', path, mod, data={'file': (io.BytesIO(b'x'), 'x.png')}, content_type='multipart/form-data')
        assert bad.status_code == 422
        asset_id = listed[0]['id']
        assert api(app, 'post', f"/sets/community/{world['community'].id}/publish", mod,
                   json=font_set(asset_id)).status_code == 200
        assert api(app, 'delete', f'{path}/{asset_id}', mod).status_code == 409
        api(app, 'post', f"/sets/community/{world['community'].id}/publish", mod, json={})
        assert api(app, 'delete', f'{path}/{asset_id}', mod).status_code == 204
        assert api(app, 'delete', f'{path}/{asset_id}', mod).status_code == 404
        assert api(app, 'delete', f'{path}/99999999999', mod).status_code == 404

    def test_the_check_knows_the_owners_uploads(self, app, world):
        from tests.test_customizer import api
        with app.test_request_context('/'):
            font = token_assets.add('community', world['community'].id, 'f.woff2', woff2())
            db.session.commit()
        checked = api(app, 'post', f"/sets/community/{world['community'].id}/check", world['mod'], json=font_set(font.id))
        assert checked.get_json() == {'failures': []}


def test_the_schema_describes_them():
    from app.tokens.schema import json_schema
    schema = json_schema()
    assert 'banner' in schema['properties']['imagery']['properties']
    assert schema['properties']['type']['properties']['body']['properties']['$value']['anyOf'][1]['pattern']


def test_the_migration(app, monkeypatch):
    from tests.test_modern_ui_tokens import load_migration, record
    migration = load_migration('d5f7b9c1e3a6_token_asset.py')
    assert (migration.revision, migration.down_revision) == ('d5f7b9c1e3a6', 'c4e6a8b0d2f5')
    ddl = record(monkeypatch, migration)
    indexes = []
    monkeypatch.setattr(migration.op, 'create_index', lambda name, *a, **k: indexes.append(name), raising=False)
    monkeypatch.setattr(migration.op, 'drop_index', lambda name, *a, **k: indexes.append(name), raising=False)
    migration.upgrade()
    migration.downgrade()
    assert [(kind, args[0]) for kind, args in ddl] == [('create_table', 'token_asset'), ('drop_table', 'token_asset')]
    assert indexes == ['ix_token_asset_owner', 'ix_token_asset_owner']


def test_a_preview_shows_the_drafts_banner_and_font(app, world):
    from tests.test_customizer import previewed
    with app.test_request_context('/'):
        image = token_assets.add('community', world['community'].id, 'b.png', picture())
        font = token_assets.add('community', world['community'].id, 'f.woff2', woff2())
        db.session.commit()
    path = previewed(app, world, data={**banner_set(image.id), **font_set(font.id)})
    client = app.test_client()
    shown = page(client.get(path))
    src = shown.find('img', class_='m-front-banner')['src']
    assert src.startswith(f'{path}/assets/{image.id}.webp?v=')   # under the preview's signature
    assert client.get(src).status_code == 200 and client.get(src).headers['Cache-Control'] == 'no-store'
    css = client.get(path + '/draft.css').get_data(as_text=True)
    assert f"font-family: 'pf-font-{font.id}'; src: url('{path}/assets/{font.id}.woff2?v=" in css
    live = client.post(path + '/compile', json=font_set(font.id)).get_data(as_text=True)
    assert f"'pf-font-{font.id}'" in live



def test_a_previews_uploads_are_its_owners_only(app, world):
    from tests.test_customizer import previewed
    with app.test_request_context('/'):
        mine = token_assets.add('community', world['community'].id, 'b.png', picture())
        theirs = token_assets.add('user', world['member'].id, 'b.png', picture())
        db.session.commit()
    unused = token_assets.add('community', world['community'].id, 'u.png', picture())
    db.session.commit()
    path = previewed(app, world, data=banner_set(mine.id))
    client = app.test_client()
    good = f'{path}/assets/{mine.id}.webp?v={mine.digest[:12]}'
    assert client.get(good).status_code == 200
    assert client.get(f'{path}/assets/{unused.id}.webp?v={unused.digest[:12]}').status_code == 404   # not named
    for bad in (f'{path}/assets/{theirs.id}.webp?v={theirs.digest[:12]}', f'{path}/assets/{mine.id}.webp?v=old',
                f'{path}/assets/{mine.id}.woff2?v={mine.digest[:12]}', f'{path}/assets/99999999999.webp',
                f'/tokens/preview/nope/assets/{mine.id}.webp?v={mine.digest[:12]}'):
        assert client.get(bad).status_code == 404, bad
    world['community'].private = True   # a visitor could not see it: nor can the preview's uploads be
    db.session.commit()
    assert client.get(good).status_code == 404



class TestTheP8Review:
    def test_attempts_are_counted_refused_ones_too(self, app, world, monkeypatch):
        monkeypatch.setattr(token_assets, 'UPLOADS_PER_WINDOW', (2, 600))
        with app.test_request_context('/'):
            with pytest.raises(token_assets.AssetError, match='could not be read'):
                token_assets.add('user', world['member'].id, 'x.png', b'nope')
            token_assets.add('user', world['member'].id, 'b.png', picture())
            with pytest.raises(token_assets.AssetError, match='a lot of uploads'):
                token_assets.add('user', world['member'].id, 'c.png', picture())

    def test_without_redis_no_uploads(self, app, world, monkeypatch):
        import app as app_package
        monkeypatch.setattr(app_package, 'redis_client', None)
        with app.test_request_context('/'), pytest.raises(token_assets.AssetError, match='not possible'):
            token_assets.add('user', world['member'].id, 'b.png', picture())

    def test_a_picture_claiming_too_many_pixels_is_refused_before_decoding(self, monkeypatch):
        monkeypatch.setattr(token_assets, 'PIXELS_MAX', 100)
        with pytest.raises(token_assets.AssetError, match='too large'):
            token_assets.image_bytes(picture('PNG', (20, 20)))

    def test_a_removal_rolled_back_keeps_its_file(self, app, world):
        with app.test_request_context('/'):
            row = token_assets.add('user', world['member'].id, 'b.png', picture())
            db.session.commit()
            path = row.path
            token_assets.remove(row)
            assert os.path.isfile(f'app{path}')   # not yet: the removal is not committed
            db.session.rollback()
            assert os.path.isfile(f'app{path}')
            row = db.session.get(TokenAsset, row.id)
            token_assets.remove(row)
            db.session.commit()
            assert not os.path.isfile(f'app{path}')

    def test_an_oversized_upload_is_refused_before_it_is_read(self, app, world):
        client, token = signed_in(app, world['member'])
        big = b'x' * (token_assets.IMAGE_BYTES + 200 * 1024)
        sent = client.post('/user/appearance/theme', data={'csrf_token': token, 'action': 'upload',
                                                           'file': (io.BytesIO(big), 'big.png')},
                           content_type='multipart/form-data')
        assert sent.status_code == 413
        from tests.test_customizer import api
        refused = api(app, 'post', f"/sets/user/{world['member'].id}/assets", world['member'],
                      data={'file': (io.BytesIO(big), 'big.png')}, content_type='multipart/form-data')
        assert refused.status_code == 413

    def test_a_banner_whose_upload_went_is_no_banner(self, app, world):
        from app.tokens import context_banner
        with app.test_request_context('/'):
            image = token_assets.add('community', world['community'].id, 'b.png', picture())
            store('community', world['community'].id, banner_set(image.id))
            db.session.commit()
            from unittest.mock import patch
            real = db.session.get
            gone = lambda model, ident, *a, **k: None if model is TokenAsset else real(model, ident, *a, **k)  # noqa: E731
            with patch.object(db.session, 'get', side_effect=gone):   # removed between reading the set and now
                assert context_banner(('community', world['community'].id)) is None
