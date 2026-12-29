"""Saving the feed edit form unchanged changes nothing, on any storefront.

The form names each community by its own home domain, so a shop feed's shop community is `cats@shop`, never the primary
domain's `cats`. Saving it must not drop the shop community, swap in a namesake, send an Add or Remove, or subscribe the
owner to anything.
"""
from unittest.mock import MagicMock

import pytest

import app.shared.feed as shared_feed
from app import db
from app.models import FeedItem, Site
from tests.test_feed_lifecycle_routes import _capture_form
from tests.test_feed_local_only_contents import public_site  # noqa: F401
from tests.test_per_domain_html_routes import Visitor
from tests.three_domains import FIRST, ONION, SHOP

pytestmark = pytest.mark.usefixtures('site')


def _holds(feed):
    """The ids of the communities in the feed."""
    return {item.community_id for item in FeedItem.query.filter_by(feed_id=feed.id)}


@pytest.mark.parametrize('host, owner_on, community_on', [
    (SHOP, 'shop', 'shop'),      # a shop feed holding a shop community, and the primary domain has a namesake
    (ONION, 'onion', 'onion'),   # an onion feed holding an onion community
    (FIRST, 'first', 'shop'),    # a primary-domain feed holding a shop community
])
def test_saving_the_edit_form_unchanged_changes_nothing(app, three_domains, monkeypatch, host, owner_on, community_on):
    d = three_domains
    domains = {'first': d.first, 'shop': d.shop, 'onion': d.onion}
    owner = d.account('editor', domains[owner_on])
    held = d.local_community('cats', domains[community_on])
    namesakes = [d.local_community('cats', domain) for key, domain in domains.items() if key != community_on]
    feed = d.local_feed('mine', domains[owner_on], owner)
    db.session.add(FeedItem(feed_id=feed.id, community_id=held.id))
    feed.num_communities = 1
    db.session.commit()
    announce, subscribe = MagicMock(), MagicMock()
    monkeypatch.setattr(shared_feed, 'announce_feed_add_remove_to_subscribers', announce)
    monkeypatch.setattr('app.community.subscribe.do_subscribe', subscribe)
    owner.feed_auto_follow = True
    db.session.commit()

    visitor = Visitor(app, owner, host)
    captured, fake_render = _capture_form()   # the test config has no CSRF field, so the page itself cannot render
    monkeypatch.setattr('app.feed.routes.render_template', fake_render)
    visitor.get(f'/feed/{feed.id}/edit')
    text = captured['form'].communities.data
    monkeypatch.undo()
    monkeypatch.setattr(shared_feed, 'announce_feed_add_remove_to_subscribers', announce)
    monkeypatch.setattr('app.community.subscribe.do_subscribe', subscribe)
    assert text == f'cats@{domains[community_on].domain}'
    response = visitor.post(f'/feed/{feed.id}/edit', {'title': feed.title, 'url': feed.name, 'communities': text, 'description': '',
                                                       'public': 'y', 'parent_feed_id': '0'})

    assert response.status_code == 302
    assert _holds(feed) == {held.id}
    assert not {c.id for c in namesakes} & _holds(feed)
    assert not announce.called and not announce.delay.called and not subscribe.called and not subscribe.delay.called


@pytest.mark.parametrize('switch, stored, ticked, usable', [
    (True, True, True, True), (True, False, False, True), (False, True, True, True), (False, False, False, False)])
def test_a_feeds_mark_stays_ticked_where_the_switch_is_off(app, three_domains, monkeypatch, switch, stored, ticked, usable):
    """A disabled box posts nothing, so saving another change would clear the mark and show a feed the switch hides."""
    d = three_domains
    owner = d.account('editor', d.first)
    feed = d.local_feed('mine', d.first, owner)
    feed.nsfw = feed.nsfl = stored
    site = db.session.get(Site, 1)
    site.enable_nsfw = site.enable_nsfl = switch
    db.session.commit()
    captured, fake_render = _capture_form()
    monkeypatch.setattr('app.feed.routes.render_template', fake_render)

    Visitor(app, owner, FIRST).get(f'/feed/{feed.id}/edit')

    for box in (captured['form'].nsfw, captured['form'].nsfl):
        assert bool(box.data) is ticked and ('disabled' not in (box.render_kw or {})) is usable
