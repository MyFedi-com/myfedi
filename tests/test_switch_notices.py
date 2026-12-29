"""A community's owners are told when their domain stops showing it, because an NSFW or NSFL switch went off."""
import pytest
from flask import g

from app import db
from app.api.alpha.utils.user import get_user_notifications
from app.constants import NOTIF_MODERATION
from app.models import Notification, Site, SiteDomain, User, default_config
from app.shared.switch_notices import switches, tell_owners
from app.storefront import clear_domain_cache
from tests.conftest import forget_login
from tests.factories import bearer, make_community, make_community_member, make_user
from tests.test_admin_misc_tenant import english, post  # noqa: F401 (english is a fixture)
from tests.test_admin_routes_entry import _valid_misc_payload
from tests.two_domains import request_on

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(admin_domain_branding_domains):
    """The default domain shows both marks and the others inherit that. The shop has a marked and a plain community."""
    default_config().enable_nsfw = default_config().enable_nsfl = True
    db.session.commit()
    shop, instance = admin_domain_branding_domains['shop'], admin_domain_branding_domains['instance']

    class World:
        domains = admin_domain_branding_domains
        founder = db.session.get(User, 1)

        @staticmethod
        def person(name, **columns):
            person = make_user(instance, name, local=columns.pop('local', True))
            for column, value in columns.items():
                setattr(person, column, value)
            return person

        @staticmethod
        def community(name, owners, domain=shop, **columns):
            community = make_community(name)
            community.title, community.site_domain_id = name.title(), domain.id
            for column, value in columns.items():
                setattr(community, column, value)
            for owner in owners:
                make_community_member(owner, community, is_moderator=True).is_owner = True
            db.session.commit()
            return community
    World.owner = World.person('owner')
    World.marked = World.community('marked', [World.owner], nsfw=True)
    World.plain = World.community('plain', [World.owner])
    return World


def switch(domain, **values):
    """Set `domain`'s own switches as an admin's page does, telling owners."""
    before = switches()
    config = db.session.get(SiteDomain, domain.id).config()
    for name, value in values.items():
        setattr(config, name, value)
    db.session.commit()
    tell_owners(before, db.session.get(User, 1))


def told(*people) -> list[str]:
    """The titles these people were told, by community."""
    return [row.title for row in Notification.query.filter(
        Notification.user_id.in_([person.id for person in people])).order_by(Notification.id)]


def test_the_owner_is_told_once_and_of_the_marked_community_alone(world):
    switch(world.domains['shop'], enable_nsfw=False)
    notice, = Notification.query.all()
    assert notice.title == 'Your community Marked is hidden on shop.example.org, which no longer shows NSFW content'
    assert (notice.user_id, notice.author_id, notice.notif_type, notice.subtype) == \
        (world.owner.id, None, NOTIF_MODERATION, 'community_switched_off')
    assert notice.url == f'/c/{world.marked.link()}' and world.owner.unread_notifications == 1
    switch(world.domains['shop'], enable_downvotes=False)
    switch(world.domains['shop'], enable_nsfw=True)
    assert len(told(world.owner)) == 1


def test_only_what_the_domain_showed_until_now(world):
    """A community already hidden by the other switch is not hidden again."""
    world.community('both', [world.owner], nsfw=True, nsfl=True)
    switch(world.domains['shop'], enable_nsfl=False)
    assert told(world.owner) == ['Your community Both is hidden on shop.example.org, which no longer shows NSFL content']
    switch(world.domains['shop'], enable_nsfw=False)
    assert ['Marked' in title for title in told(world.owner)] == [False, True]


def test_both_switches_at_once_make_one_notice(world):
    world.community('both', [world.owner], nsfw=True, nsfl=True)
    switch(world.domains['shop'], enable_nsfw=False, enable_nsfl=False)
    assert len(told(world.owner)) == 2 and 'NSFW / NSFL' in told(world.owner)[1] + told(world.owner)[0]


def test_who_is_not_told(world):
    away, gone = world.person('away', local=False), world.person('gone', deleted=True)
    moderator = world.person('moderator')
    make_community_member(moderator, world.marked, is_moderator=True)
    second = world.person('second')
    for owner in (world.founder, away, gone, second):
        make_community_member(owner, world.marked, is_moderator=True).is_owner = True
    world.community('removed', [world.owner], nsfw=True, banned=True)
    world.community('elsewhere', [world.owner], domain=world.domains['first'], nsfw=True)
    switch(world.domains['shop'], enable_nsfw=False)
    assert {row.user_id for row in Notification.query} == {world.owner.id, second.id}
    assert len(told(world.owner)) == 1


def test_a_domain_that_inherits_the_switch_is_covered(admin_domain_branding_admin, world, english):  # noqa: F811
    """Saved on the default domain's page: the shop has no value of its own."""
    client, token = admin_domain_branding_admin
    payload = {**_valid_misc_payload(english), 'csrf_token': token}
    payload.pop('enable_nsfw', None)
    forget_login()
    response = client.post('/admin/misc', data=payload)
    assert response.status_code == 200 and not default_config().enable_nsfw
    assert told(world.owner) == ['Your community Marked is hidden on shop.example.org, which no longer shows NSFW content']


def test_the_settings_page_tells_them(admin_domain_branding_admin, world, english):  # noqa: F811
    post(admin_domain_branding_admin, world.domains['shop'], enable_nsfw='n')
    assert len(told(world.owner)) == 1


def test_a_domain_added_since_has_nothing_to_tell(world):
    before = switches()
    del before[world.domains['shop'].id]
    db.session.get(SiteDomain, world.domains['shop'].id).config().enable_nsfw = False
    db.session.commit()
    clear_domain_cache()
    tell_owners(before, world.founder)
    assert told(world.owner) == []


def test_the_api_lists_the_notice_without_a_post(app, world):
    switch(world.domains['shop'], enable_nsfw=False)
    with request_on(app, world.domains['shop']):   # it does not federate, so only its own site tells of it
        g.site, g.admin_ids = db.session.get(Site, 1), []
        item, = get_user_notifications(bearer(world.owner), {'status': 'All'})['items']
    assert item['notif_subtype'] == 'community_switched_off' and 'Marked' in item['notif_body']
    assert 'post_id' not in item and item['reason'] == ''
