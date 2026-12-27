"""Profile customization: a profile's look, fields, pins and featured items (app/profiles.py), the routes and pages that
edit them, the actor document and `Update` that tell other servers, remote people's pins, and the check that a profile's
links point back to it.
"""
from itertools import count
from unittest.mock import patch

from datetime import datetime

import pytest

import app.shared.tasks.people as people
from app import db
from app.activitypub.person import person_document
from app.constants import VISIBILITY_FOLLOWERS
from app.models import ProfileFeature, ProfilePin, UserExtraField, UserFollower
from app import profiles
from tests.factories import make_community, make_instance, make_post, make_user

_SERIAL = count()


@pytest.fixture
def world(app, api_baseline):
    """A local owner with one accepted and one pending remote follower, and a community."""
    owner = make_user(None, 'owner', local=True, with_keys=True)
    far = make_instance('far.example')
    far.inbox = 'https://far.example/inbox'
    follower = make_user(far, 'farfollower')
    db.session.add(UserFollower(local_user_id=owner.id, remote_user_id=follower.id, is_inward=True, is_accepted=True))
    pending_home = make_instance('pending.example')
    pending_home.inbox = 'https://pending.example/inbox'
    pending = make_user(pending_home, 'pending')
    db.session.add(UserFollower(local_user_id=owner.id, remote_user_id=pending.id, is_inward=True, is_accepted=None))
    community = make_community('profiled')
    db.session.commit()
    return {'owner': owner, 'community': community, 'far': far}


def a_post(world, **columns):
    """A post by the owner in the community, with `columns` set on it."""
    post = make_post(world['community'], world['owner'], f"https://test.piefed.local/post/{next(_SERIAL)}")
    for name, value in columns.items():
        setattr(post, name, value)
    db.session.commit()
    return post


class TestStyle:
    """How a profile looks: its layout, avatar shape, image focus and banner text."""
    def test_defaults_and_defensive_reading(self, world):
        owner = world['owner']
        assert profiles.style_of(owner) == profiles.DEFAULT_STYLE
        owner.profile_style = {'layout': 'nonsense', 'avatar_shape': 3, 'avatar_focus': [10, 200],
                               'banner_focus': [True, 5], 'banner_alt': 7}
        assert profiles.style_of(owner) == profiles.DEFAULT_STYLE
        owner.profile_style = 'not a dict'
        assert profiles.style_of(owner) == profiles.DEFAULT_STYLE

    def test_changes_are_checked(self, world):
        owner = world['owner']
        profiles.with_style(owner, layout='grid', avatar_shape='square', avatar_focus=[20, 80], banner_alt='  a bench ')
        assert profiles.style_of(owner) == {'layout': 'grid', 'avatar_shape': 'square', 'avatar_focus': [20, 80],
                                            'banner_focus': [50, 50], 'banner_alt': 'a bench'}
        for bad in ({'layout': 'tiles'}, {'avatar_shape': 'star'}, {'avatar_focus': [101, 0]},
                    {'banner_focus': [1]}, {'banner_alt': 'x' * 501}, {'colour': 'red'}, {'banner_focus': None}):
            with pytest.raises(ValueError):
                profiles.with_style(owner, **bad)

    def test_the_viewers_override_wins(self, world):
        owner = world['owner']
        profiles.with_style(owner, layout='media')
        viewer = make_user(None, 'viewer', local=True)
        assert profiles.layout_for(owner, None) == 'media'
        assert profiles.layout_for(owner, viewer) == 'media'
        viewer.profiles_layout = 'grid'
        assert profiles.layout_for(owner, viewer) == 'grid'
        viewer.profiles_layout = 'bogus'
        assert profiles.layout_for(owner, viewer) == 'media'


class TestFields:
    """A profile field's value, as a link or as escaped text."""
    @pytest.mark.parametrize('value, link', [
        ('[my shop](https://shop.example/ana)', ('https://shop.example/ana', 'my shop')),
        ('https://anaruiz.example/', ('https://anaruiz.example/', 'anaruiz.example')),
        ('Valencia', None), ('', None), (None, None), ('javascript:alert(1)', None),
        ('[x](javascript:alert(1))', None), ('https://a.example/ b', None), ('[a](https://a.example) trailing', None),
        ('https://bank.example@evil.example/', None), ('[bank.example](https://bank.example@evil.example)', None),
        ('https://u:p@evil.example', None), ('https://b\u0430nk.example', None), ('https://bank.example\u200e/', None),
        ('[x](https:///nohost)', None), ('https://[::1/x', None),
    ])
    def test_a_link_is_a_markdown_link_or_a_bare_url(self, value, link):
        assert profiles.field_link(value) == link

    def test_html_is_a_rel_me_link_or_escaped_text(self):
        assert str(profiles.field_html('<b>Valencia</b>')) == '&lt;b&gt;Valencia&lt;/b&gt;'
        assert str(profiles.field_html('[a "quote"](https://a.example/?x=1&y=2)')) == \
            '<a href="https://a.example/?x=1&amp;y=2" rel="me nofollow noopener noreferrer" target="_blank">a &#34;quote&#34;</a>'


class TestActorDocument:
    """What the Person document says about a customized profile."""
    def test_fields_featured_and_a_silenced_person(self, world):
        owner = world['owner']
        owner.extra_fields.append(UserExtraField(label='Site', text='https://owner.example', position=1))
        owner.extra_fields.append(UserExtraField(label='Based in', text='Valencia', position=0))
        db.session.commit()
        document = person_document(owner)
        assert document['featured'] == f'{owner.public_url()}/featured'
        assert [field['name'] for field in document['attachment']] == ['Based in', 'Site']   # the owner's order
        assert document['attachment'][1]['value'].startswith('<a href="https://owner.example"')
        owner.ban_posts = True
        owner.about_html = '<p>hi</p>'
        db.session.commit()
        document = person_document(owner)
        assert 'attachment' not in document and 'summary' not in document

    def test_images_relative_or_absolute(self, world):
        from app.activitypub.person import image_object
        assert image_object('https://cdn.example/a.png', 'https://b.example') == {'type': 'Image', 'url': 'https://cdn.example/a.png'}
        assert image_object('/static/a.png', 'https://b.example') == {'type': 'Image', 'url': 'https://b.example/static/a.png'}


class TestPersonUpdate:
    """The `Update` sent to followers' servers when a profile changes."""
    def sent(self, world):
        """Send the owner's `Update` and answer {inbox: activity}."""
        with patch.object(people, 'send_post_request') as send:
            people.update_person(send_async=False, user_id=world['owner'].id)
        return {call.args[0]: call.args[1] for call in send.call_args_list}

    def test_an_update_goes_to_accepted_followers_instances(self, world):
        sent = self.sent(world)
        assert set(sent) == {'https://far.example/inbox'}   # a pending follower's instance gets nothing
        update = sent['https://far.example/inbox']
        assert update['type'] == 'Update' and update['actor'] == world['owner'].public_url()
        assert update['object']['id'] == world['owner'].public_url() and '@context' not in update['object']
        assert update['object']['updated'] and update['cc'] == [world['owner'].followers_url()]
        assert '/activities/update/' in update['id']

    @pytest.mark.parametrize('state', ['deleted', 'banned', 'remote', 'keyless', 'gone'])
    def test_nothing_is_sent_for_an_account_that_does_not_federate(self, world, state):
        owner = world['owner']
        if state == 'gone':
            with patch.object(people, 'send_post_request') as send:
                people.update_person(send_async=False, user_id=999999)
            assert not send.called
            return
        if state == 'remote':
            owner.ap_id = 'https://elsewhere.example/u/owner'
        elif state == 'keyless':
            owner.private_key = None
        else:
            setattr(owner, state, True)
        db.session.commit()
        assert self.sent(world) == {}

    def test_an_offline_or_refused_instance_is_skipped(self, world):
        with patch.object(people, 'refused_outbound', return_value=True):
            assert self.sent(world) == {}
        world['far'].inbox = None
        db.session.commit()
        assert self.sent(world) == {}

    def test_a_failure_rolls_back_and_raises(self, world):
        with patch.object(people, 'person_update', side_effect=RuntimeError('boom')), pytest.raises(RuntimeError):
            people.update_person(send_async=False, user_id=world['owner'].id)

    def test_federate_profile_queues_for_a_local_person_only(self, world):
        with patch('app.shared.tasks.people.queue_person_update') as update, \
                patch('app.shared.tasks.people.queue_link_check') as links:
            people.federate_profile(world['owner'])
            remote = make_user(world['far'], 'someoneelse')
            people.federate_profile(remote)
        assert [call.args for call in update.call_args_list] == [(world['owner'],)]
        assert [call.args for call in links.call_args_list] == [(world['owner'],)]   # its links checked again too

    def test_the_update_is_queued_once_per_gap_with_the_latest_state(self, world, app, monkeypatch):
        """Pinning in a loop must send one Update after the gap, not one each."""
        import app as app_package
        owner = world['owner']
        app_package.redis_client.delete(f'profile-update:{owner.id}')
        monkeypatch.setattr(app, 'debug', False)
        with patch.object(people.update_person, 'apply_async') as later:
            assert people.queue_person_update(owner) is True
            assert people.queue_person_update(owner) is False
        assert later.call_args.kwargs == {'kwargs': {'send_async': True, 'user_id': owner.id},
                                          'countdown': people.UPDATE_GAP_SECONDS}
        assert people.queue_person_update(make_user(world['far'], 'remoteupdate')) is False

    def test_without_redis_or_in_debug_it_is_sent_at_once(self, world, monkeypatch):
        import app as app_package
        monkeypatch.setattr(app_package, 'redis_client', None)
        with patch('app.shared.tasks.task_selector') as select:
            assert people.queue_person_update(world['owner']) is True
        assert select.call_args.kwargs == {'user_id': world['owner'].id}


class TestPins:
    """Which posts can be pinned, who sees a pin, and their order."""
    def test_what_may_be_pinned(self, world):
        owner = world['owner']
        assert profiles.pinnable(a_post(world), owner)
        assert not profiles.pinnable(None, owner)
        assert not profiles.pinnable(a_post(world, deleted=True), owner)
        assert not profiles.pinnable(a_post(world, status=0), owner)
        assert not profiles.pinnable(a_post(world, visibility=VISIBILITY_FOLLOWERS), owner)
        assert not profiles.pinnable(a_post(world, local_only=True), owner)
        other = make_user(None, 'other', local=True)
        assert not profiles.pinnable(a_post(world, user_id=other.id), owner)
        assert not profiles.pinnable(a_post(world, visibility='unlisted'), owner)   # it would be republished as public
        world['community'].private = True
        db.session.commit()
        assert not profiles.pinnable(a_post(world), owner)
        world['community'].private, world['community'].local_only = False, True
        db.session.commit()
        assert not profiles.pinnable(a_post(world), owner)
        world['community'].local_only, world['community'].banned = False, True
        db.session.commit()
        assert not profiles.pinnable(a_post(world), owner)   # a banned community's post

    def test_pins_shown_to_a_viewer_in_order(self, world):
        owner = world['owner']
        first, second, hidden = a_post(world), a_post(world), a_post(world)
        for position, post in enumerate((second, first, hidden)):
            db.session.add(ProfilePin(user_id=owner.id, post_id=post.id, position=position))
        hidden.visibility = VISIBILITY_FOLLOWERS   # made followers-only after it was pinned
        db.session.commit()
        assert profiles.pinned_posts_for(owner, None) == [second, first]
        assert profiles.pinned_posts_for(owner, owner) == [second, first, hidden]

    def test_move(self, world):
        class Row:
            def __init__(self, id):
                self.id, self.position = id, 0
        rows = [Row(1), Row(2), Row(3)]
        assert profiles.move(rows, 3, -1) and [r.id for r in rows] == [1, 3, 2] and [r.position for r in rows] == [0, 1, 2]
        assert not profiles.move(rows, 1, -1) and not profiles.move(rows, 2, 1) and not profiles.move(rows, 9, 1)


class TestFeatures:
    """The featured items as a viewer sees them."""
    def test_shown_items_leave_out_what_the_viewer_may_not_see(self, world, app):
        from app.models import Feed
        owner = world['owner']
        post, hidden_post = a_post(world), a_post(world, visibility=VISIBILITY_FOLLOWERS)
        private = make_community('secret')
        private.private = True
        feed = Feed(user_id=owner.id, title='Mine', name='mine', machine_name='mine', public=True, is_instance_feed=False)
        db.session.add(feed)
        db.session.commit()
        items = [('heading', None, None, 'Favourites'), ('post', post.id, None, None), ('post', hidden_post.id, None, None),
                 ('post', 999999, None, None), ('community', world['community'].id, None, None),
                 ('community', private.id, None, None), ('feed', feed.id, None, None), ('feed', 999999, None, None),
                 ('link', None, 'https://shop.example', 'Shop'), ('link', None, 'javascript:x', 'Bad'),
                 ('heading', None, None, 'Empty'), ('mystery', 1, None, None)]
        for position, (kind, target, url, title) in enumerate(items):
            db.session.add(ProfileFeature(user_id=owner.id, position=position, kind=kind, target_id=target, url=url,
                                          title=title))
        db.session.commit()
        with app.test_request_context('/'):
            shown = profiles.features_for(owner, None)
        assert [entry['kind'] for entry in shown] == ['heading', 'post', 'community', 'feed', 'link']   # no private community
        assert shown[1]['post'] == post and shown[4]['url'] == 'https://shop.example'


def signed_in(app, user):
    """A client signed in as `user`, and a CSRF token for it."""
    from flask import g
    from tests.conftest import forget_login
    from tests.test_admin_site_profile import csrf, login
    forget_login()
    client = app.test_client()
    login(client, user)
    g.pop('csrf_token', None)
    return client, csrf(app, client)


MODERN = {'HX-Request': 'true', 'X-PF-UI': 'modern'}
AP = {'Accept': 'application/activity+json'}


class TestPinRoutes:
    """The routes that pin, unpin and reorder, and the `featured` collection."""
    @pytest.fixture(autouse=True)
    def quiet(self, world):
        """The modern UI, with the federation of profile changes replaced by a spy."""
        from tests.test_modern_ui import configure
        world['owner'].verified = True
        db.session.commit()
        configure(default_ui='modern')
        with patch('app.profile_routes.federate_profile') as federated:
            self.federated = federated
            yield

    def test_pin_unpin_and_the_collection(self, app, world):
        post = a_post(world)
        client, token = signed_in(app, world['owner'])
        soup = client.post(f'/post/{post.id}/pin', data={'csrf_token': token}, headers=MODERN).get_data(as_text=True)
        assert f'/post/{post.id}/unpin' in soup and 'Unpin from my profile' in soup
        assert client.post(f'/post/{post.id}/pin', data={'csrf_token': token}, headers=MODERN).status_code == 200   # again
        assert ProfilePin.query.count() == 1
        collection = app.test_client().get(f"/u/{world['owner'].user_name}/featured", headers=AP).get_json()
        assert collection['type'] == 'OrderedCollection' and collection['totalItems'] == 1
        assert collection['orderedItems'][0]['id'] == post.ap_id
        post.visibility = VISIBILITY_FOLLOWERS   # no longer open: no longer named
        db.session.commit()
        assert app.test_client().get(f"/u/{world['owner'].user_name}/featured", headers=AP).get_json()['totalItems'] == 0
        html = app.test_client().get(f"/u/{world['owner'].user_name}/featured")
        assert html.status_code == 302 and html.headers['Location'].endswith(f"/u/{world['owner'].user_name}")
        soup = client.post(f'/post/{post.id}/unpin', data={'csrf_token': token}, headers=MODERN).get_data(as_text=True)
        assert 'Pin to my profile' in soup and ProfilePin.query.count() == 0
        assert client.post(f'/post/{post.id}/unpin', data={'csrf_token': token}, headers=MODERN).status_code == 200   # again
        assert self.federated.call_count == 2   # once for the pin, once for the unpin

    def test_refused_and_capped(self, app, world):
        from app.profiles import PINS_MAX
        other = make_user(None, 'notmine', local=True)
        client, token = signed_in(app, world['owner'])
        theirs = a_post(world, user_id=other.id)
        assert client.post(f'/post/{theirs.id}/pin', data={'csrf_token': token}).status_code == 403
        assert client.post('/post/99999999999/pin', data={'csrf_token': token}).status_code == 404
        posts = [a_post(world) for _ in range(PINS_MAX + 1)]
        for post in posts[:PINS_MAX]:
            assert client.post(f'/post/{post.id}/pin', data={'csrf_token': token}, headers=MODERN).status_code == 200
        assert client.post(f'/post/{posts[-1].id}/pin', data={'csrf_token': token}, headers=MODERN).status_code == 409
        assert [pin.position for pin in ProfilePin.query.order_by(ProfilePin.position)] == list(range(PINS_MAX))

    def test_a_plain_form_goes_back(self, app, world):
        post = a_post(world)
        client, token = signed_in(app, world['owner'])
        response = client.post(f'/post/{post.id}/pin', data={'csrf_token': token, 'back': '1'},
                               headers={'Referer': f'http://test.piefed.local/post/{post.id}'})
        assert response.status_code == 302 and response.headers['Location'].endswith(f'/post/{post.id}')

    def test_reorder(self, app, world):
        first, second = a_post(world), a_post(world)
        for position, post in enumerate((first, second)):
            db.session.add(ProfilePin(user_id=world['owner'].id, post_id=post.id, position=position))
        db.session.commit()
        pins = ProfilePin.query.order_by(ProfilePin.position).all()
        client, token = signed_in(app, world['owner'])
        response = client.post(f'/user/pins/{pins[1].id}/up', data={'csrf_token': token})
        assert response.status_code == 302 and response.headers['Location'].endswith('#pins')
        assert [p.post_id for p in ProfilePin.query.order_by(ProfilePin.position)] == [second.id, first.id]
        assert client.post(f'/user/pins/{pins[1].id}/up', data={'csrf_token': token}).status_code == 302   # cannot: a message
        assert client.post(f'/user/pins/{pins[1].id}/sideways', data={'csrf_token': token}).status_code == 404
        assert self.federated.call_count == 1

    def test_the_menu_offers_pinning_to_the_author_alone(self, app, world):
        post = a_post(world)
        client, _token = signed_in(app, world['owner'])
        html = client.get(f'/post/{post.id}/options_menu', headers=MODERN).get_data(as_text=True)
        assert 'Pin to my profile' in html
        db.session.add(ProfilePin(user_id=world['owner'].id, post_id=post.id))
        db.session.commit()
        assert 'Unpin from my profile' in client.get(f'/post/{post.id}/options_menu', headers=MODERN).get_data(as_text=True)
        closed = a_post(world, visibility=VISIBILITY_FOLLOWERS)
        assert 'Pin to my profile' not in client.get(f'/post/{closed.id}/options_menu', headers=MODERN).get_data(as_text=True)

    def test_the_classic_fragment(self, app, world):
        from tests.test_modern_ui import configure
        configure(default_ui='classic')
        post = a_post(world)
        client, token = signed_in(app, world['owner'])
        html = client.post(f'/post/{post.id}/pin', data={'csrf_token': token}, headers={'HX-Request': 'true'})
        assert '<span class="pin_state">Pinned</span>' in html.get_data(as_text=True)


class TestRemotePins:
    """A remote person's pins, read from their `featured` collection."""
    def person(self, world):
        """A remote person on the same server as the collection's url."""
        remote = make_user(world['far'], 'farposter')
        remote.ap_profile_id = 'https://far.example/u/farposter'
        db.session.commit()
        return remote

    def answer(self, body, status=200):
        """A stand-in for the response of `get_request`."""
        class Answer:
            status_code = status

            def json(self):
                return body

            def close(self):
                pass
        return Answer()

    def test_known_posts_of_theirs_become_pins(self, world):
        from app.activitypub.util import refresh_person_pins
        remote = self.person(world)
        theirs = [make_post(world['community'], remote, f'https://far.example/p/{n}') for n in range(3)]
        stranger = make_post(world['community'], world['owner'], 'https://test.piefed.local/p/not-theirs')
        items = [theirs[2].ap_id, {'id': theirs[0].ap_id}, stranger.ap_id, 'https://far.example/p/unknown', 7, {'id': 8}]
        with patch('app.activitypub.util.get_request', return_value=self.answer({'type': 'OrderedCollection', 'orderedItems': items})):
            refresh_person_pins(remote, 'https://far.example/u/farposter/featured', db.session)
        db.session.commit()
        assert [pin.post_id for pin in ProfilePin.query.order_by(ProfilePin.position)] == [theirs[2].id, theirs[0].id]

    @pytest.mark.parametrize('url, answer', [
        ('https://elsewhere.example/featured', {'type': 'OrderedCollection', 'orderedItems': []}),
        ('https://[::1/featured', None), ('https://far.example/f', 'not json'), ('https://far.example/f', {'type': 'Note'}),
        ('https://far.example/f', {'type': 'Collection', 'items': 'x'}),
    ])
    def test_anything_else_changes_nothing(self, world, url, answer):
        from app.activitypub.util import refresh_person_pins
        remote = self.person(world)
        kept = make_post(world['community'], remote, 'https://far.example/p/kept')
        db.session.add(ProfilePin(user_id=remote.id, post_id=kept.id))
        db.session.commit()
        with patch('app.activitypub.util.get_request', return_value=self.answer(answer)):
            refresh_person_pins(remote, url, db.session)
        assert ProfilePin.query.filter_by(user_id=remote.id).count() == 1

    def test_a_failed_or_refused_fetch_changes_nothing(self, world):
        from app.activitypub.util import refresh_person_pins
        remote = self.person(world)
        with patch('app.activitypub.util.get_request', side_effect=ConnectionError('down')):
            refresh_person_pins(remote, 'https://far.example/f', db.session)
        with patch('app.activitypub.util.get_request', return_value=self.answer({}, status=404)):
            refresh_person_pins(remote, 'https://far.example/f', db.session)
        assert ProfilePin.query.count() == 0

    def test_at_most_the_cap(self, world):
        from app.activitypub.util import refresh_person_pins
        from app.profiles import PINS_MAX
        remote = self.person(world)
        theirs = [make_post(world['community'], remote, f'https://far.example/q/{n}') for n in range(PINS_MAX + 2)]
        body = {'type': 'Collection', 'items': [post.ap_id for post in theirs] + [theirs[0].ap_id]}
        with patch('app.activitypub.util.get_request', return_value=self.answer(body)):
            refresh_person_pins(remote, 'https://far.example/f', db.session)
        db.session.commit()
        assert ProfilePin.query.count() == PINS_MAX


class TestLinkVerification:
    """A link is verified when the page it names links back with rel="me"."""
    def page(self, html, status=200, content_type='text/html; charset=utf-8'):
        """A stand-in for a fetched web page."""
        class Answer:
            status_code = status
            headers = {'content-type': content_type}
            text = html
            closed = False

            def close(self):
                Answer.closed = True
        return Answer()

    def test_urls_are_compared_normalised(self):
        assert people._normal('HTTPS://Example.COM/u/ana/') == 'https://example.com/u/ana'
        assert people._normal('https://example.com:8443/a#frag') == 'https://example.com:8443/a'
        for bad in ('', 'ftp://example.com', 'javascript:alert(1)', 'https://', 'https://[::1/x', None):
            assert people._normal(bad) is None

    def test_profile_urls_cover_each_domain(self, world):
        urls = people.profile_urls(world['owner'])
        assert people._normal(world['owner'].public_url()) in urls
        assert 'https://test.piefed.local/@owner' in urls and 'https://test.piefed.local/u/owner' in urls

    @pytest.mark.parametrize('html, verified', [
        ('<a rel="me" href="https://test.piefed.local/u/owner">me</a>', True),
        ('<link rel="ME nofollow" href="https://TEST.piefed.local/@owner/">', True),
        ('<a rel="nofollow" href="https://test.piefed.local/u/owner">not me</a>', False),
        ('<a rel="me" href="https://elsewhere.example/u/owner">someone else</a>', False),
        ('<a rel="me">no href</a>', False), ('', False),
    ])
    def test_a_page_links_back_with_rel_me(self, world, html, verified):
        assert people.links_back(html, people.profile_urls(world['owner'])) is verified

    def test_fetch_failures_are_no_verification(self, world):
        targets = people.profile_urls(world['owner'])
        good = '<a rel="me" href="https://test.piefed.local/u/owner">me</a>'
        with patch.object(people, 'get_request', return_value=self.page(good)):
            assert people.check_link('https://owner.example', targets)
        with patch.object(people, 'get_request', return_value=self.page(good, status=404)):
            assert not people.check_link('https://owner.example', targets)
        with patch.object(people, 'get_request', return_value=self.page(good, content_type='application/json')):
            assert not people.check_link('https://owner.example', targets)
        with patch.object(people, 'get_request', side_effect=ConnectionError('down')):
            assert not people.check_link('https://owner.example', targets)

    def test_the_task_sets_and_clears_verified(self, world):
        owner = world['owner']
        owner.extra_fields.append(UserExtraField(label='Site', text='[owner.example](https://owner.example)'))
        owner.extra_fields.append(UserExtraField(label='Town', text='Valencia'))
        db.session.commit()
        with patch.object(people, 'check_link', return_value=True) as checked:
            people.verify_links(send_async=False, user_id=owner.id)
        assert checked.call_args.args[0] == 'https://owner.example'
        db.session.expire_all()
        site, town = owner.extra_fields.order_by(UserExtraField.id).all()
        assert site.verified_at and site.checked_at and town.verified_at is None and town.checked_at
        with patch.object(people, 'check_link', return_value=False):
            people.verify_links(send_async=False, user_id=owner.id)
        db.session.expire_all()
        assert owner.extra_fields.order_by(UserExtraField.id).first().verified_at is None

    @pytest.mark.parametrize('state', ['remote', 'deleted', 'gone'])
    def test_the_task_skips_who_is_not_ours(self, world, state):
        owner = world['owner']
        if state == 'remote':
            owner.ap_id = 'https://elsewhere.example/u/owner'
        elif state == 'deleted':
            owner.deleted = True
        db.session.commit()
        with patch.object(people, 'check_link') as checked:
            people.verify_links(send_async=False, user_id=999999 if state == 'gone' else owner.id)
        assert not checked.called

    def test_the_task_rolls_back_on_failure(self, world):
        with patch.object(people, 'profile_urls', side_effect=RuntimeError('boom')), pytest.raises(RuntimeError):
            people.verify_links(send_async=False, user_id=world['owner'].id)

    def test_queued_at_most_once_a_minute(self, world, app):
        import app as app_package
        with patch('app.shared.tasks.task_selector') as select:
            app_package.redis_client.delete(f"profile-links:{world['owner'].id}")
            assert people.queue_link_check(world['owner']) is True
            assert people.queue_link_check(world['owner']) is False
        assert select.call_count == 1   # a remote person's is queued once a day: TestRemotePeoplesLinks

    def test_queued_without_redis_too(self, world, monkeypatch):
        import app as app_package
        monkeypatch.setattr(app_package, 'redis_client', None)
        with patch('app.shared.tasks.task_selector') as select:
            assert people.queue_link_check(world['owner']) is True
        assert select.called

    def test_the_daily_recheck_takes_whom_it_is_due(self, world, monkeypatch):
        from datetime import timedelta
        from app.models import utcnow
        owner = world['owner']
        fresh = make_user(None, 'fresh', local=True)
        remote = make_user(world['far'], 'remotelinks')
        owner.extra_fields.append(UserExtraField(label='Site', text='https://owner.example',
                                                 checked_at=utcnow() - timedelta(days=8)))
        fresh.extra_fields.append(UserExtraField(label='Site', text='https://fresh.example', checked_at=utcnow()))
        remote.extra_fields.append(UserExtraField(label='Site', text='https://remote.example'))
        db.session.commit()
        with patch('app.shared.tasks.task_selector') as select:
            people.recheck_profile_links()
        # a remote person's links are rechecked too, in a budget of their own
        assert [call.kwargs['user_id'] for call in select.call_args_list] == [owner.id, remote.id]
        monkeypatch.setattr(people, 'RECHECK_DAILY', 0)
        with patch('app.shared.tasks.task_selector') as select:
            people.recheck_profile_links()
        assert not select.called


class TestVerifiedLinksShowTheirAddress:
    """Only a link whose visible text is its own address may be verified, or a verified mark could vouch for a disguised
    link.
    """

    @pytest.mark.parametrize('value, shown', [
        ('https://owner.example/', True), ('[owner.example](https://owner.example)', True),
        ('[OWNER.example/me/](https://owner.example/me)', True), ('[https://owner.example](https://owner.example)', True),
        ('[bank.example](https://owner.example)', False), ('[my site](https://owner.example)', False),
        ('[owner.example](https://owner.example:8443)', False), ('[owner.example:8443](https://owner.example:8443)', True),
    ])
    def test_shows_its_address(self, value, shown):
        assert profiles.shows_its_address(profiles.field_link(value)) is shown

    def test_a_disguised_link_is_never_verified(self, world):
        owner = world['owner']
        owner.extra_fields.append(UserExtraField(label='Bank', text='[bank.example](https://owner.example)'))
        db.session.commit()
        with patch.object(people, 'check_link', return_value=True) as checked:
            people.verify_links(send_async=False, user_id=owner.id)
        assert not checked.called
        db.session.expire_all()
        assert owner.extra_fields.first().verified_at is None


class TestEditingAndShowing:
    """The profile edit page, the featured items' routes, and the profile page that shows it all."""
    @pytest.fixture(autouse=True)
    def modern(self, world):
        """The modern UI and a verified owner, with federation switched off."""
        from tests.test_modern_ui import configure
        owner = world['owner']
        owner.verified, owner.email = True, 'owner@example.com'
        db.session.commit()
        configure(default_ui='modern')
        with patch('app.shared.tasks.people.federate_profile'), patch('app.user.routes.federate_profile'):
            yield

    def profile_form(self, owner, **overrides):
        """The edit page's form, with `overrides` on top."""
        data = {'email': owner.email, 'password': '', 'title': 'Owner', 'about': 'my bio', 'timezone': 'Europe/London',
                'extra_label_1': 'Town', 'extra_text_1': 'Valencia', 'extra_label_2': '', 'extra_text_2': '',
                'extra_label_3': 'Site', 'extra_text_3': 'https://owner.example', 'extra_label_4': '', 'extra_text_4': '',
                'matrixuserid': '', 'profile_layout': 'grid', 'avatar_shape': 'rounded', 'avatar_focus_x': '20',
                'avatar_focus_y': '80', 'banner_focus_x': '50', 'banner_focus_y': '10', 'banner_alt': 'A workbench'}
        data.update(overrides)
        return data

    def test_the_edit_page_saves_fields_in_order_and_the_look(self, app, world):
        owner = world['owner']
        client, token = signed_in(app, owner)
        page = client.get(f'/u/{owner.user_name}/profile').get_data(as_text=True)
        assert 'id="look"' in page and 'id="pins"' in page and 'id="featured"' in page
        response = client.post(f'/u/{owner.user_name}/profile', data=dict(self.profile_form(owner), csrf_token=token))
        assert response.status_code == 302
        db.session.expire_all()
        assert [(f.label, f.position) for f in owner.extra_fields] == [('Town', 1), ('Site', 3)]
        assert profiles.style_of(owner) == {'layout': 'grid', 'avatar_shape': 'rounded', 'avatar_focus': [20, 80],
                                            'banner_focus': [50, 10], 'banner_alt': 'A workbench'}
        page = client.get(f'/u/{owner.user_name}/profile').get_data(as_text=True)
        assert 'value="A workbench"' in page

    def test_the_classic_page_leaves_the_look_alone(self, app, world):
        owner = world['owner']
        profiles.with_style(owner, layout='media')
        db.session.commit()
        client, token = signed_in(app, owner)
        form = {k: v for k, v in self.profile_form(owner).items() if not k.startswith(('profile_layout', 'avatar_', 'banner_'))}
        assert client.post(f'/u/{owner.user_name}/profile', data=dict(form, csrf_token=token)).status_code == 302
        db.session.expire_all()
        assert profiles.style_of(owner)['layout'] == 'media'

    def test_a_long_field_is_now_allowed_and_a_bad_focus_is_refused(self, app, world):
        owner = world['owner']
        client, token = signed_in(app, owner)
        response = client.post(f'/u/{owner.user_name}/profile',
                               data=dict(self.profile_form(owner, extra_text_1='x' * 1000), csrf_token=token))
        assert response.status_code == 302
        response = client.post(f'/u/{owner.user_name}/profile',
                               data=dict(self.profile_form(owner, avatar_focus_x='101'), csrf_token=token))
        assert response.status_code == 200 and profiles.style_of(owner)['avatar_focus'] != [101, 80]

    def test_the_viewers_layout_override_in_settings(self, app, world):
        owner = world['owner']
        client, _token = signed_in(app, owner)
        page = client.get('/user/settings').get_data(as_text=True)
        assert 'name="profiles_layout"' in page

    def test_featured_items_are_added_moved_and_removed(self, app, world):
        owner = world['owner']
        post = a_post(world, title='A bench')
        client, token = signed_in(app, owner)
        for data in ({'kind': 'heading', 'title': 'Best of'}, {'kind': 'post', 'value': f'https://test.piefed.local/post/{post.id}'},
                     {'kind': 'community', 'value': f"!{world['community'].name}"},
                     {'kind': 'link', 'value': 'https://shop.example', 'title': 'Shop'}):
            assert client.post('/user/features', data=dict(data, csrf_token=token)).status_code == 302
        items = profiles.features_of(owner)
        assert [i.kind for i in items] == ['heading', 'post', 'community', 'link'] and items[1].target_id == post.id
        assert client.post(f'/user/features/{items[3].id}/up', data={'csrf_token': token}).status_code == 302
        assert [i.kind for i in profiles.features_of(owner)] == ['heading', 'post', 'link', 'community']
        assert client.post(f'/user/features/{items[0].id}/delete', data={'csrf_token': token}).status_code == 302
        assert len(profiles.features_of(owner)) == 3

    @pytest.mark.parametrize('data', [{'kind': 'post', 'value': '99999999'}, {'kind': 'post', 'value': 'nonsense'},
                                      {'kind': 'community', 'value': 'nowhere'}, {'kind': 'feed', 'value': 'nofeed'},
                                      {'kind': 'link', 'value': 'javascript:alert(1)', 'title': 'x'},
                                      {'kind': 'link', 'value': 'https://a.example'}, {'kind': 'heading'},
                                      {'kind': 'community', 'value': 'x' * 300}])
    def test_what_names_nothing_is_refused_with_a_message(self, app, world, data):
        client, token = signed_in(app, world['owner'])
        assert client.post('/user/features', data=dict(data, csrf_token=token)).status_code == 302
        assert profiles.features_of(world['owner']) == []

    def test_a_bad_kind_someone_elses_item_and_the_cap(self, app, world, monkeypatch):
        owner = world['owner']
        other = make_user(None, 'featureother', local=True)
        theirs = ProfileFeature(user_id=other.id, kind='heading', title='Theirs')
        db.session.add(theirs)
        db.session.commit()
        client, token = signed_in(app, owner)
        assert client.post('/user/features', data={'csrf_token': token, 'kind': 'script'}).status_code == 400
        assert client.post(f'/user/features/{theirs.id}/delete', data={'csrf_token': token}).status_code == 404
        assert client.post(f'/user/features/{theirs.id}/up', data={'csrf_token': token}).status_code == 404
        assert client.post('/user/features/99999999999/up', data={'csrf_token': token}).status_code == 404
        mine = ProfileFeature(user_id=owner.id, kind='heading', title='Mine')
        db.session.add(mine)
        db.session.commit()
        assert client.post(f'/user/features/{mine.id}/sideways', data={'csrf_token': token}).status_code == 404
        monkeypatch.setattr('app.profile_routes.FEATURES_MAX', 1)
        client.post('/user/features', data={'csrf_token': token, 'kind': 'heading', 'title': 'Two'})
        assert len(profiles.features_of(owner)) == 1

    def test_the_profile_shows_it_all(self, app, world):
        from app.models import File
        from datetime import datetime
        owner = world['owner']
        owner.about_html = '<p>bio</p>'
        owner.profile_community_posts = True   # show their posts in communities on their profile
        owner.cover = File(source_url='https://cdn.example/banner.jpg')
        owner.created = datetime(2020, 1, 1)
        profiles.with_style(owner, avatar_shape='square', banner_focus=[10, 90], banner_alt='A workbench', layout='media')
        owner.extra_fields.append(UserExtraField(label='Site', text='https://owner.example', verified_at=datetime(2026, 1, 1)))
        owner.extra_fields.append(UserExtraField(label='Shop', text='[shop.example](https://shop.example)'))
        post = a_post(world, title='Pinned one')
        db.session.add(ProfilePin(user_id=owner.id, post_id=post.id))
        db.session.add(ProfileFeature(user_id=owner.id, kind='heading', title='Best of', position=0))
        db.session.add(ProfileFeature(user_id=owner.id, kind='link', url='https://shop.example', title='Shop', position=1))
        db.session.commit()
        from bs4 import BeautifulSoup
        client, _token = signed_in(app, make_user(None, 'looker', local=True))
        soup = BeautifulSoup(client.get(f'/u/{owner.user_name}').get_data(as_text=True), 'html.parser')
        banner = soup.find('img', class_='m-front-banner')
        assert banner['alt'] == 'A workbench' and banner['style'] == 'object-position: 10% 90%'
        assert 'm-shape-square' in soup.find('span', class_='m-profile-avatar')['class']
        fields = soup.find('dl', class_='m-fields')
        assert fields.find('a', href='https://owner.example')['rel'] == ['me', 'nofollow', 'noopener', 'noreferrer']
        assert fields.find(class_='m-mark-verified').get_text() == 'Checked by this site'
        assert len(fields.find_all(class_='m-mark-verified')) == 1
        featured = soup.find('section', class_='m-featured')
        assert featured.find('h3').get_text() == 'Best of' and featured.find('a', href='https://shop.example')
        assert soup.find('section', class_='m-pinned').find('article', id=f'post_{post.id}')
        assert soup.find('p', class_='m-empty', string='No pictures or videos on this page.')   # the media wall


class TestFeatureNamesConfirmNothing:
    """Adding a featured item by name, or listing it, never reveals a private community or feed."""

    def test_a_private_community_or_feed_cannot_be_added_by_name(self, app, world):
        from app.models import Feed
        from tests.test_modern_ui import configure
        configure(default_ui='modern')
        secret = make_community('secretclub')
        secret.private = True
        stranger = make_user(None, 'feedowner', local=True)
        feed = Feed(user_id=stranger.id, title='Hidden feed', name='hiddenfeed', machine_name='hiddenfeed', public=False,
                    is_instance_feed=False)
        db.session.add(feed)
        db.session.commit()
        world['owner'].verified = True
        db.session.commit()
        client, token = signed_in(app, world['owner'])
        for kind, name in (('community', 'secretclub'), ('feed', 'hiddenfeed'), ('community', 'nosuchthing')):
            response = client.post('/user/features', data={'csrf_token': token, 'kind': kind, 'value': name},
                                   follow_redirects=True)
            assert 'That names nothing you can feature.' in response.get_data(as_text=True)
        assert profiles.features_of(world['owner']) == []

    def test_the_edit_page_names_a_target_gone_private_no_more(self, app, world):
        from tests.test_modern_ui import configure
        configure(default_ui='modern')
        world['owner'].verified = True
        db.session.add(ProfileFeature(user_id=world['owner'].id, kind='community', target_id=world['community'].id))
        world['community'].private, world['community'].title = True, 'Now private'
        db.session.commit()
        client, _token = signed_in(app, world['owner'])
        page = client.get(f"/u/{world['owner'].user_name}/profile").get_data(as_text=True)
        assert 'Now private' not in page and 'Gone' in page

    def test_visible_target_for_each_kind(self, world, app):
        with app.test_request_context('/'):
            assert not profiles.visible_target('post', None, None)
            assert not profiles.visible_target('mystery', world['community'], None)
            assert profiles.visible_target('community', world['community'], None)



class TestSecurityReviewP4:
    """Cases an attacker would try: a link edited while it is being checked, bad ports, near-matching addresses, and
    pins in banned communities. Also the order of the daily recheck.
    """

    def test_an_edit_during_the_check_earns_no_mark(self, world):
        from sqlalchemy import update
        owner = world['owner']
        field = UserExtraField(label='Site', text='https://owner.example')
        owner.extra_fields.append(field)
        db.session.commit()

        def edited_meanwhile(url, targets):
            db.session.execute(update(UserExtraField).where(UserExtraField.id == field.id).values(text='https://bank.example'))
            db.session.commit()
            return True
        with patch.object(people, 'check_link', side_effect=edited_meanwhile):
            people.verify_links(send_async=False, user_id=owner.id)
        db.session.expire_all()
        assert field.text == 'https://bank.example' and field.verified_at is None and field.checked_at is None

    def test_a_bad_port_is_text_and_never_stops_the_others(self, world):
        owner = world['owner']
        owner.extra_fields.append(UserExtraField(label='Bad', text='https://a.example:99999', position=0))
        owner.extra_fields.append(UserExtraField(label='Good', text='https://owner.example', position=1))
        db.session.commit()
        assert profiles.field_link('https://a.example:99999') is None and profiles.field_link('https://a.example:abc') is None
        assert profiles.shows_its_address(('https://a.example:99999', 'a.example:99999')) is False
        with patch.object(people, 'check_link', return_value=True):
            people.verify_links(send_async=False, user_id=owner.id)
        db.session.expire_all()
        bad, good = owner.extra_fields.all()
        assert bad.checked_at and bad.verified_at is None and good.verified_at

    def test_one_fields_trouble_is_no_verification(self, world):
        owner = world['owner']
        owner.extra_fields.append(UserExtraField(label='Site', text='https://owner.example'))
        db.session.commit()
        with patch.object(people, 'check_link', side_effect=RuntimeError('odd')):
            people.verify_links(send_async=False, user_id=owner.id)
        db.session.expire_all()
        assert owner.extra_fields.first().checked_at and owner.extra_fields.first().verified_at is None

    def test_the_longest_unchecked_are_rechecked_first(self, world, monkeypatch):
        from datetime import timedelta
        from app.models import utcnow
        older = make_user(None, 'older', local=True)
        newer = make_user(None, 'newer', local=True)
        newer.extra_fields.append(UserExtraField(label='a', text='https://n.example', checked_at=utcnow() - timedelta(days=8)))
        older.extra_fields.append(UserExtraField(label='a', text='https://o.example', checked_at=utcnow() - timedelta(days=30)))
        db.session.commit()
        monkeypatch.setattr(people, 'RECHECK_DAILY', 1)
        with patch('app.shared.tasks.task_selector') as select:
            people.recheck_profile_links()
        assert [call.kwargs['user_id'] for call in select.call_args_list] == [older.id]

    def test_the_path_is_compared_exactly(self):
        assert profiles.shows_its_address(('https://site.example/bob', 'SITE.example/bob'))
        assert not profiles.shows_its_address(('https://site.example/bob', 'site.example/Bob'))
        assert not profiles.shows_its_address(('https://site.example/', 'http://site.example'))

    def test_a_pin_in_a_banned_community_or_without_one_is_not_shown(self, world):
        post = a_post(world)
        db.session.add(ProfilePin(user_id=world['owner'].id, post_id=post.id))
        world['community'].banned = True
        db.session.commit()
        assert profiles.pinned_posts_for(world['owner'], None) == []
        assert not profiles.shown_to(None, None)
        post.community_id = None
        db.session.commit()
        assert not profiles.pinnable(post, world['owner']) and not profiles.shown_to(post, None)

    def test_a_featured_link_is_stored_as_its_address(self, app, world):
        from tests.test_modern_ui import configure
        configure(default_ui='modern')
        world['owner'].verified = True
        db.session.commit()
        client, token = signed_in(app, world['owner'])
        client.post('/user/features', data={'csrf_token': token, 'kind': 'link', 'value': '[shop](https://shop.example)',
                                            'title': 'Shop'})
        assert profiles.features_of(world['owner'])[0].url == 'https://shop.example'


class TestRemotePeoplesLinks:
    """A remote person's field links are checked by this site too."""

    def remote(self, world):
        """A remote person with both of their addresses set."""
        person = make_user(world['far'], 'farauthor')
        person.ap_profile_id = 'https://far.example/users/farauthor'
        person.ap_public_url = 'https://far.example/@farauthor'
        db.session.commit()
        return person

    def test_their_addresses_and_the_check(self, world):
        person = self.remote(world)
        assert people.profile_urls(person) == {'https://far.example/users/farauthor', 'https://far.example/@farauthor'}
        person.extra_fields.append(UserExtraField(label='Site', text='https://their.example'))
        db.session.commit()
        with patch.object(people, 'check_link', return_value=True) as check:
            people.verify_links(send_async=False, user_id=person.id)
        assert check.call_args.args[1] == people.profile_urls(person)
        db.session.expire_all()
        assert person.extra_fields.first().verified_at is not None

    def test_one_with_no_address_or_banned_is_not_checked(self, world):
        person = self.remote(world)
        person.ap_profile_id = person.ap_public_url = None
        person.extra_fields.append(UserExtraField(label='Site', text='https://their.example'))
        db.session.commit()
        with patch.object(people, 'check_link') as check:
            people.verify_links(send_async=False, user_id=person.id)
            person.ap_profile_id, person.banned = 'https://far.example/users/farauthor', True
            db.session.commit()
            people.verify_links(send_async=False, user_id=person.id)
        assert not check.called

    def test_a_refresh_keeps_an_unchanged_fields_check(self, world):
        person = self.remote(world)
        kept = UserExtraField(label='Site', text='https://their.example', verified_at=datetime(2026, 1, 1))
        person.extra_fields.append(kept)
        db.session.commit()
        assert profiles.received_fields(person, [('Website', 'https://their.example'), ('Pronouns', 'they/them')]) \
            is False   # the one link is unchanged: no check needed
        db.session.commit()
        fields = person.extra_fields.all()
        assert [(f.label, f.position) for f in fields] == [('Website', 0), ('Pronouns', 1)]
        assert fields[0].id == kept.id and fields[0].verified_at == datetime(2026, 1, 1)
        assert profiles.received_fields(person, [('Site', 'https://new.example')]) is True
        db.session.commit()
        assert person.extra_fields.one().verified_at is None
        assert profiles.received_fields(person, [('Note', 'plain text')]) is False   # changed, but nothing to check

    def test_a_remote_person_is_queued_once_a_day(self, world, app):
        import app as app_package
        person = self.remote(world)
        app_package.redis_client.delete(f'profile-links:{person.id}')
        with patch('app.shared.tasks.task_selector') as select:
            assert people.queue_link_check(person) is True
            assert people.queue_link_check(person) is False
        assert select.call_args.kwargs == {'user_id': person.id}
        assert 0 < app_package.redis_client.ttl(f'profile-links:{person.id}') <= people.REMOTE_GAP_SECONDS

    def test_the_daily_recheck_has_a_budget_for_each(self, world, monkeypatch):
        from datetime import timedelta
        from app.models import utcnow
        person = self.remote(world)
        local = make_user(None, 'localchecked', local=True)
        for who in (person, local):
            who.extra_fields.append(UserExtraField(label='a', text='https://x.example',
                                                   checked_at=utcnow() - timedelta(days=9)))
        db.session.commit()
        monkeypatch.setattr(people, 'RECHECK_DAILY', 1)
        with patch('app.shared.tasks.task_selector') as select:
            people.recheck_profile_links()
        assert sorted(call.kwargs['user_id'] for call in select.call_args_list) == sorted([person.id, local.id])

    def test_the_mark_shows_for_them_and_in_the_api(self, world):
        from app.mastodon.entities import _fields
        person = self.remote(world)
        person.extra_fields.append(UserExtraField(label='Site', text='https://their.example',
                                                  verified_at=datetime(2026, 1, 1)))
        db.session.commit()
        assert _fields(person)[0]['verified_at'] is not None


class TestRemoteFieldsOnIngest:
    """What `received_fields` answers for a refreshed actor."""
    def test_a_refreshed_actor_with_a_new_link_is_queued(self, world, app):
        from app.activitypub import util as ap_util
        person = TestRemotePeoplesLinks().remote(world)
        with patch.object(ap_util, 'queue_link_check') as queued:
            changed = ap_util.received_fields(person, [('Site', 'https://their.example')])
        assert changed is True and not queued.called   # received_fields only answers; the ingest queues


def test_only_the_first_four_fields_are_fetched(world):
    """A remote server that sends many fields must not cause as many fetches."""
    person = TestRemotePeoplesLinks().remote(world)
    for number in range(10):
        person.extra_fields.append(UserExtraField(label=f'f{number}', text=f'https://s{number}.example',
                                                  position=number))
    db.session.commit()
    with patch.object(people, 'check_link', return_value=True) as check:
        people.verify_links(send_async=False, user_id=person.id)
    assert check.call_count == profiles.FIELDS_MAX
    db.session.expire_all()
    marks = [field.verified_at is not None for field in person.extra_fields.all()]
    assert marks == [True] * profiles.FIELDS_MAX + [False] * (10 - profiles.FIELDS_MAX)


class TestRemoteLinksAfterTheReview:
    """The limits on checking remote people's links as they arrive: a budget for each server, the web's own ports only,
    and their /@name page counted as an address.
    """

    def test_a_servers_daily_budget(self, world, monkeypatch):
        import app as app_package
        monkeypatch.setattr(people, 'REMOTE_PER_INSTANCE_DAILY', 1)
        first, second = make_user(world['far'], 'budgetone'), make_user(world['far'], 'budgettwo')
        for key in app_package.redis_client.scan_iter('profile-links*'):
            app_package.redis_client.delete(key)
        with patch('app.shared.tasks.task_selector'):
            assert people.queue_link_check(first) is True
            assert people.queue_link_check(second) is False

    def test_no_redis_no_check_on_arrival(self, world, monkeypatch):
        import app as app_package
        monkeypatch.setattr(app_package, 'redis_client', None)
        assert people.queue_link_check(make_user(world['far'], 'noredis')) is False

    def test_other_ports_are_not_fetched_for_remote_people(self, world):
        person = TestRemotePeoplesLinks().remote(world)
        person.extra_fields.append(UserExtraField(label='a', text='https://their.example:8080/x', position=0))
        db.session.commit()
        with patch.object(people, 'check_link', return_value=True) as check:
            people.verify_links(send_async=False, user_id=person.id)
        assert not check.called

    def test_their_at_name_page_counts(self, world):
        person = TestRemotePeoplesLinks().remote(world)
        assert 'https://far.example/@farauthor' in people.profile_urls(person)
        assert people._normal('https://Far.example/@FarAuthor') == 'https://far.example/@farauthor'
        person.ap_profile_id = person.ap_public_url = None
        assert people.profile_urls(person) == set()
