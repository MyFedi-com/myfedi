"""The flash messages that carry a link to a community: `community_link_markup` and the four places that use it.

The messages are `Markup`, which Jinja renders as it is, and a remote community's title and handle come from the peer
with no character restricted. So the helper escapes both values, while the link itself stays real markup.
"""
import pytest
from flask import g, render_template_string, session
from flask_wtf.csrf import generate_csrf
from unittest.mock import patch

from app import db
from app.models import Site
from app.utils import community_link_markup
from tests.factories import make_community, make_instance, make_user

PAYLOADS = [
    '</a><img src=x onerror=alert(1)>',
    '<script>alert(1)</script>',
    '" onmouseover="alert(1)',
    "' onmouseover='alert(1)",
    '<b>bold</b>',
]


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    return site


def rendered(message):
    """What base.html's `{{ message }}` puts in the page."""
    return render_template_string('{{ m }}', m=message)


class TestCommunityLinkMarkup:
    """The helper itself."""
    @pytest.mark.parametrize('payload', PAYLOADS)
    def test_a_remote_title_cannot_leave_the_element(self, app, env, payload):
        instance = make_instance('peer.flash.test')
        community = make_community(name='memes', host='peer.flash.test')
        community.title = payload
        community.ap_domain = 'peer.flash.test'
        community.ap_id = 'memes@peer.flash.test'
        community.instance_id = instance.id
        db.session.commit()

        html = rendered(community_link_markup(community))

        assert '<img' not in html
        assert '<script' not in html
        assert '<b>' not in html
        # one anchor, opened and closed: a payload that closes it early shows in the count
        assert html.count('<a ') == 1 and html.count('</a>') == 1

    @pytest.mark.parametrize('payload', PAYLOADS)
    def test_a_remote_name_in_the_href_cannot_leave_the_attribute(self, app, env,
                                                                  payload):
        """The handle holds the peer's `preferredUsername` and lands inside `href="..."`, where a `"` is enough to get
        out.
        """
        instance = make_instance('peer.flash.test')
        community = make_community(name='memes', host='peer.flash.test')
        community.ap_id = f'{payload}@peer.flash.test'.lower()
        community.ap_domain = 'peer.flash.test'
        community.instance_id = instance.id
        db.session.commit()

        html = rendered(community_link_markup(community))

        assert html.count('"') == 2, html  # exactly the href's own pair
        assert '<img' not in html and '<script' not in html

    def test_a_local_title_is_escaped_too(self, app, env):
        community = make_community(name='localmemes')
        community.title = '</a><img src=x onerror=alert(1)>'
        db.session.commit()

        html = rendered(community_link_markup(community))

        assert '<img' not in html

    def test_an_ordinary_community_still_gets_a_working_link(self, app, env):
        """Escaping the link as well would show the reader raw `<a href=...>` text."""
        community = make_community(name='ordinarymemes')
        community.title = 'Ordinary Memes'
        db.session.commit()

        html = rendered(community_link_markup(community))

        assert html == '<a href="/c/ordinarymemes">Ordinary Memes</a>'

    def test_a_remote_community_is_linked_by_its_handle(self, app, env):
        instance = make_instance('peer.flash.test')
        community = make_community(name='memes', host='peer.flash.test')
        community.title = 'Memes'
        community.ap_id = 'memes@peer.flash.test'
        community.ap_domain = 'peer.flash.test'
        community.instance_id = instance.id
        db.session.commit()

        html = rendered(community_link_markup(community))

        assert html == ('<a href="/c/memes@peer.flash.test">'
                        'Memes@peer.flash.test</a>')

    def test_an_ampersand_is_escaped_without_being_doubled(self, app, env):
        community = make_community(name='ampmemes')
        community.title = 'Cats & Dogs'
        db.session.commit()

        assert rendered(community_link_markup(community)) == \
            '<a href="/c/ampmemes">Cats &amp; Dogs</a>'


def _payload_community(local=False):
    """A community whose title closes the link and adds an image; remote unless `local`."""
    payload = '</a><img src=x onerror=alert(1)>'
    if local:
        community = make_community(name='localmemes')
        community.title = payload
        db.session.commit()
        return community
    instance = make_instance('peer.flash.test')
    community = make_community(name='memes', host='peer.flash.test')
    community.title = payload
    community.ap_domain = 'peer.flash.test'
    community.ap_id = 'memes@peer.flash.test'
    community.instance_id = instance.id
    db.session.commit()
    return community


def _flashes(app, user, call):
    """The messages `call` flashes with `user` signed in, rendered as base.html would."""
    from flask_login import login_user

    with app.test_request_context('/'):
        login_user(user)
        with patch('app.community.subscribe.flash') as flash, \
                patch('app.community.subscribe.send_post_request'):
            call()
        return [rendered(c.args[0]) for c in flash.call_args_list]


class TestJoiningACommunity:
    """do_subscribe's messages, for a remote and a local community."""
    def test_the_remote_join_message_carries_no_tag(self, app, env):
        from app.community.subscribe import do_subscribe

        community = _payload_community()
        alice = make_user(make_instance('local.flash.test'), 'alice', local=True)
        db.session.commit()

        messages = _flashes(app, alice,
                            lambda: do_subscribe(community.ap_id, alice.id))

        assert messages, 'no flash at all -- the harness, not the fix'
        assert all('<img' not in m for m in messages), messages
        assert any('You joined' in m for m in messages), messages

    def test_the_local_join_message_carries_no_tag(self, app, env):
        from app.community.subscribe import do_subscribe

        _payload_community(local=True)
        alice = make_user(make_instance('local.flash.test'), 'alice2', local=True)
        db.session.commit()

        messages = _flashes(app, alice,
                            lambda: do_subscribe('localmemes', alice.id))

        assert messages, 'no flash at all -- the harness, not the fix'
        assert all('<img' not in m for m in messages), messages

    def test_the_escaped_form_is_what_the_user_sees(self, app, env):
        """Without this, leaving the community's name out would pass."""
        from app.community.subscribe import do_subscribe

        _payload_community(local=True)
        alice = make_user(make_instance('local.flash.test'), 'alice3', local=True)
        db.session.commit()

        messages = _flashes(app, alice,
                            lambda: do_subscribe('localmemes', alice.id))

        assert any('&lt;img' in m for m in messages), messages


class TestTheOtherThreeCallSites:
    """unsubscribe, join_then_add and the join_community task, each reached on its own."""

    def _signed_in(self, app, user):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['_fresh'] = True
        return client

    def _token(self, app, client):
        """A CSRF token: both routes are POST-only, and login_required checks it."""
        with app.test_request_context():
            token = generate_csrf()
            raw = session['csrf_token']
        with client.session_transaction() as sess:
            sess['csrf_token'] = raw
        return token

    def test_leaving_a_community(self, app, env, api_baseline):
        """The arm without htmx, which flashes the message. The member is not a fresh user: `make_community` sets
        `user_id=1`, so the first user made would own the community, and an owner cannot leave.
        """
        from app.models import CommunityMember

        community = _payload_community(local=True)
        member = api_baseline.user2
        db.session.add(CommunityMember(user_id=member.id,
                                       community_id=community.id))
        db.session.commit()

        client = self._signed_in(app, member)
        response = client.post('/community/localmemes/unsubscribe',
                               data={'csrf_token': self._token(app, client)},
                               follow_redirects=True)

        assert response.status_code == 200
        assert b'You left' in response.data, 'the flash never fired'
        assert b'<img src=x' not in response.data
        assert b'&lt;img' in response.data

    def test_join_then_add(self, app, env, api_baseline):
        """Posting to a community one has not joined: the route joins it, then redirects to the compose form."""
        _payload_community(local=True)
        joiner = api_baseline.user2
        # without these, validation_required and approval_required answer before the route runs
        joiner.verified = True
        joiner.private_key = 'a-local-key'
        db.session.commit()

        client = self._signed_in(app, joiner)

        # Not followed, as the compose form cannot be rendered without CSRF switched on; the message waits in the
        # session.
        response = client.post('/community/localmemes/join_then_add',
                               data={'csrf_token': self._token(app, client)})

        assert response.status_code == 302
        with client.session_transaction() as sess:
            messages = [str(m) for _, m in sess.get('_flashes', [])]
        assert messages, 'the flash never fired'
        assert any('You joined' in m for m in messages), messages
        assert all('<img src=x' not in m for m in messages), messages
        assert any('&lt;img' in m for m in messages), messages

    def test_the_join_task(self, app, env):
        from app.constants import SRC_WEB
        from app.shared.tasks.follows import join_community

        community = _payload_community(local=True)
        alice = make_user(make_instance('local.flash.test'), 'alicetask',
                          local=True)
        db.session.commit()
        cid, uid = community.id, alice.id

        with app.test_request_context('/'):
            from flask_login import login_user
            login_user(db.session.get(type(alice), uid))
            with patch('app.shared.tasks.follows.flash') as flash:
                join_community(None, uid, cid, SRC_WEB)

        messages = [rendered(c.args[0]) for c in flash.call_args_list]
        assert messages, 'the flash never fired'
        assert all('<img src=x' not in m for m in messages), messages
        assert any('&lt;img' in m for m in messages), messages
