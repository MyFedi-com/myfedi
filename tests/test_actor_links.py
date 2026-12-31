"""The pages that link an account or a community on its own server, in both designs: a stored address that would run
script is never linked, and a web address is."""
import re
from pathlib import Path

import pytest

from app import db
from tests.factories import (make_admin, make_community, make_community_ban, make_community_member, make_instance,
                             make_user)
from tests.test_modern_ui_pages import build_world, fetch
from tests.test_modern_ui import configure

pytestmark = pytest.mark.usefixtures('site')

SCRIPT = 'javascript://peer.example/%0aalert(1)'
TEMPLATES = Path(__file__).parent.parent / 'app' / 'templates'
PAGES = {'profile': '/u/remy@peer.example', 'subscribers': '/community/woodworking/moderate/subscribers',
         'communities': '/admin/communities'}


@pytest.fixture
def world(app, db_session):
    """An admin who owns a community that a peer's account has joined and another is banned from, and a community on
    that peer."""
    world = build_world()
    community, boss, peer = world['community'], world['member'], make_instance('peer.example')
    make_admin(boss)
    make_community_member(boss, community, is_moderator=True).is_owner = True
    remy, rowdy = make_user(peer, 'remy'), make_user(peer, 'rowdy')
    db.session.flush()
    make_community_member(remy, community)
    make_community_ban(rowdy, community, banned_by=boss)
    away = make_community('carving', host='peer.example')
    away.ap_id, away.instance_id = 'carving@peer.example', peer.id
    db.session.commit()
    return {'boss': boss, 'far': [remy, rowdy, away]}


def links(app, world, name):
    return [a['href'] for a in fetch(app, PAGES[name], world['boss'])[1].find_all('a', href=True)]


@pytest.mark.parametrize('design', ['modern', 'classic'])
@pytest.mark.parametrize('name', PAGES)
class TestActorLinks:
    def test_a_script_address_is_never_linked(self, app, world, name, design):
        configure(default_ui=design)
        for number, actor in enumerate(world['far']):
            actor.ap_profile_id = actor.ap_public_url = f'{SCRIPT}{number}'
        db.session.commit()
        assert not [href for href in links(app, world, name) if href.startswith('javascript:')]

    def test_a_web_address_is(self, app, world, name, design):
        configure(default_ui=design)
        shown = {'profile': world['far'][:1], 'subscribers': world['far'][:2], 'communities': world['far'][2:]}[name]
        assert {actor.ap_public_url for actor in shown} <= set(links(app, world, name))


def test_no_template_links_a_stored_address_directly():
    raw = re.compile(r'(?:(?:href|src|action)="|\blink\()[^">]*\.(?:ap_profile_id|ap_public_url)\b')
    assert [str(path.relative_to(TEMPLATES)) for path in TEMPLATES.rglob('*.html') if raw.search(path.read_text())] == []
