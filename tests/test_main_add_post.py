"""`main.add_post`, the "Create post" button outside any community. It lists the user's communities as the main menu
does and preselects none, because the compose form's post types depend on the community. `?community=<id>` goes on to
that community's form and keeps `&type=`. A quick post box for microblogs sits above the list.

`client.set_cookie` defaults to the domain `localhost`, so a cookie needs `domain=HOST` to be sent.
"""
import re
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.activitypub.util import find_microblogging_community
from app.models import Community, CommunityFavorite, CommunityMember, Language, Post, Role, Site, User
from tests.factories import (make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'


@pytest.fixture
def env(app, db_session):
    """alice, signed in, has joined `general` but not `elsewhere`."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.community_creation_admin_only = False
    db.session.commit()
    local = make_instance(HOST)
    make_user(local, 'founder', local=True)  # id 1 counts as an admin
    alice = make_user(local, 'alice', local=True)
    alice.verified = True
    joined = make_community('general')
    elsewhere = make_community('elsewhere')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    make_community_member(alice, joined)
    g.admin_ids = []
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(alice.id)
        sess['_fresh'] = True
    return client, joined, elsewhere


def picks(html):
    return [int(found) for found in re.findall(r'href="/add_post\?community=(\d+)', html)]


def sections(html):
    return re.findall(r'data-community-section="(\w+)"', html)


class TestTheChooser:
    """The list of communities, and the links to find or create another."""
    def test_the_button_shows_the_joined_communities_instead_of_opening_one(self, app, env):
        client, joined, elsewhere = env

        response = client.get('/add_post')

        assert response.status_code == 200
        assert picks(response.get_data(as_text=True)) == [joined.id]

    def test_the_communities_are_grouped_like_the_main_menu(self, app, env):
        client, joined, elsewhere = env
        alice = User.query.filter_by(user_name='alice').one()
        alice.show_instance_details = True  # without them each name is listed once
        modded = make_community('modded')
        make_community_member(alice, modded, is_moderator=True)
        db.session.add(CommunityFavorite(user_id=alice.id, community_id=joined.id))
        db.session.commit()

        html = client.get('/add_post').get_data(as_text=True)

        assert sections(html) == ['favorites', 'moderating', 'joined']
        assert picks(html) == [joined.id, modded.id, joined.id]

    def test_without_instance_details_a_favorite_is_not_listed_again(self, app, env):
        client, joined, elsewhere = env
        alice = User.query.filter_by(user_name='alice').one()
        modded = make_community('modded')
        make_community_member(alice, modded, is_moderator=True)
        db.session.add(CommunityFavorite(user_id=alice.id, community_id=joined.id))
        db.session.commit()

        html = client.get('/add_post').get_data(as_text=True)

        assert sections(html) == ['favorites', 'moderating']
        assert picks(html) == [joined.id, modded.id]

    def test_it_has_the_main_menus_search_box(self, app, env):
        client, joined, elsewhere = env

        html = client.get('/add_post').get_data(as_text=True)

        assert 'id="community-picker-filter"' in html
        assert f'data-community-name="{joined.title.lower()}"' in html

    def test_no_community_is_preselected(self, app, env):
        """A stale guess could send a post to the wrong place."""
        client, joined, elsewhere = env
        client.set_cookie('cross_post_community_id', str(joined.id), domain=HOST)

        html = client.get('/add_post').get_data(as_text=True)

        assert 'dropdown-item active' not in html

    def test_it_links_to_finding_a_community_that_is_not_listed(self, app, env):
        client, joined, elsewhere = env

        html = client.get('/add_post').get_data(as_text=True)

        assert 'href="/communities"' in html

    def test_it_offers_to_create_a_community(self, app, env):
        client, joined, elsewhere = env

        html = client.get('/add_post').get_data(as_text=True)

        assert 'href="/community/add_local"' in html

    def test_it_does_not_offer_creation_when_only_admins_may_create(self, app, env):
        client, joined, elsewhere = env
        db.session.get(Site, 1).community_creation_admin_only = True
        db.session.commit()

        html = client.get('/add_post').get_data(as_text=True)

        assert 'href="/community/add_local"' not in html

    def test_an_admin_is_offered_creation_when_only_admins_may_create(self, app, env):
        client, joined, elsewhere = env
        db.session.get(Site, 1).community_creation_admin_only = True
        db.session.commit()
        User.query.filter_by(user_name='alice').one().roles.append(Role(name='Admin', built_in=True))
        db.session.commit()

        html = client.get('/add_post').get_data(as_text=True)

        assert 'href="/community/add_local"' in html

    def test_a_user_who_has_joined_nothing_is_offered_finding_or_creating_one(self, app, env):
        """An empty answer would look as if the button did nothing."""
        client, joined, elsewhere = env
        CommunityMember.query.delete()
        db.session.commit()

        response = client.get('/add_post')

        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert picks(html) == [] and 'id="community_picker"' not in html
        assert 'href="/communities"' in html and 'href="/community/add_local"' in html


class TestChoosingACommunity:
    """`?community=<id>`, which goes on to that community's form or back to the list."""
    def test_a_chosen_community_opens_its_compose_form(self, app, env):
        client, joined, elsewhere = env

        response = client.get(f'/add_post?community={elsewhere.id}')

        assert response.status_code == 302
        assert response.headers['Location'] == '/community/elsewhere/submit'

    @pytest.mark.parametrize('kind', ['link', 'discussion', 'image', 'video', 'audio', 'poll', 'event'])
    def test_the_type_the_compose_form_was_on_is_kept(self, app, env, kind):
        """The compose form's community select comes back through here and sends its current type."""
        client, joined, elsewhere = env

        response = client.get(f'/add_post?community={elsewhere.id}&type={kind}')

        assert response.status_code == 302
        assert response.headers['Location'] == f'/community/elsewhere/submit/{kind}'

    def test_a_type_the_compose_form_does_not_have_is_dropped(self, app, env):
        client, joined, elsewhere = env

        response = client.get(f'/add_post?community={elsewhere.id}&type=../../admin')

        assert response.status_code == 302
        assert response.headers['Location'] == '/community/elsewhere/submit'

    @pytest.mark.parametrize('value', ['', 'abc', '1.5', '-1', '0', '999999', '٢', ' '])
    def test_a_value_naming_no_community_shows_the_chooser_again(self, app, env, value):
        """`'٢'` is an Arabic-Indic digit, which str.isdigit() accepts."""
        client, joined, elsewhere = env

        response = client.get('/add_post', query_string={'community': value})

        assert response.status_code == 200
        assert picks(response.get_data(as_text=True)) == [joined.id]

    def test_a_private_community_the_user_is_not_in_is_not_a_destination(self, app, env):
        """The list leaves it out, so its id must not reach it either."""
        client, joined, elsewhere = env
        secret = make_community('secret')
        secret.private = True
        db.session.commit()

        response = client.get(f'/add_post?community={secret.id}')

        assert response.status_code == 200
        assert secret.id not in picks(response.get_data(as_text=True))


class TestWhoMayUseIt:
    """The route needs an account."""
    def test_an_anonymous_visitor_is_sent_to_the_login(self, app, env):
        response = app.test_client().get('/add_post')

        assert response.status_code in (302, 401)
        if response.status_code == 302:
            assert '/auth/login' in response.headers['Location']


@pytest.fixture
def poster(app, env):
    """alice with a key, so that she may post, and a member of the local microblogs community, so that the picker would
    otherwise list it.
    """
    client, joined, elsewhere = env
    alice = User.query.filter_by(user_name='alice').one()
    alice.private_key = 'a private key'
    db.session.commit()
    microblogs = find_microblogging_community()
    make_community_member(alice, microblogs)
    return client, joined, microblogs


def csrf(app, client):
    """The app's login_required checks a POST's CSRF token itself, even with WTF_CSRF_ENABLED off."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def quick_post(app, client, body):
    with patch('app.shared.post.notify_about_post'):
        return client.post('/add_post/quick', data={'body': body, 'csrf_token': csrf(app, client)})


class TestQuickPost:
    """The box posts to the local microblogs community, so microblogs leaves the picker."""

    def test_the_box_is_above_the_chooser_and_microblogs_leaves_it(self, app, poster):
        client, joined, microblogs = poster

        html = client.get('/add_post').get_data(as_text=True)

        assert html.index('id="quick_post"') < html.index('Choose the community to post in.')
        assert 'action="/add_post/quick"' in html
        assert 'maxlength="250"' in html
        assert html.index('value="Post"') < html.index('Additional Microblogging Options')
        assert 'href="/community/microblogs/submit">Additional Microblogging Options</a>' in html
        assert picks(html) == [joined.id]

    def test_a_user_who_may_not_post_there_gets_no_box(self, app, env):
        """`env`'s alice has no key, so can_create_post refuses her."""
        client, joined, elsewhere = env

        html = client.get('/add_post').get_data(as_text=True)

        assert 'id="quick_post"' not in html

    def test_a_quick_post_is_a_microblog_post_as_a_mastodon_one_is(self, app, poster):
        """It is stored as an incoming Note is, with a title made from its text, after '[Microblog] ' when that is
        short.
        """
        client, joined, microblogs = poster
        alice = User.query.filter_by(user_name='alice').one()

        response = quick_post(app, client, 'Hello fediverse.\n\nA second paragraph.')

        post = Post.query.filter_by(user_id=alice.id).one()
        assert response.status_code == 302 and response.headers['Location'].endswith(post.slug)
        assert post.community_id == microblogs.id
        assert post.microblog is True and post.is_microblog()
        assert post.title == '[Microblog] Hello fediverse'  # the rule for Notes drops the full stop
        assert 'A second paragraph.' in post.body

    def test_a_longer_first_sentence_is_the_title_alone(self, app, poster):
        client, joined, microblogs = poster

        quick_post(app, client, 'This first sentence is long enough to stand alone. Then more.')

        assert Post.query.one().title == 'This first sentence is long enough to stand alone'

    def test_its_note_is_its_text_alone(self, app, poster):
        """A Mastodon post has no title, so the one made from the text is not sent."""
        from app.activitypub.serializers.microblog import note_content
        client, joined, microblogs = poster

        quick_post(app, client, 'Hi')

        content = note_content(Post.query.one())
        assert '[Microblog]' not in content and 'Hi' in content

    def test_a_before_post_create_plugin_sees_and_can_rewrite_it(self, app, poster):
        """Otherwise posting through the box would bypass a content-filter plugin."""
        client, joined, microblogs = poster
        seen = []

        def rewrite(hook_name, data=None, **kwargs):
            if hook_name != 'before_post_create':
                return data
            seen.append(data)
            return {**data, 'content': 'filtered text'}

        with patch('app.plugins.fire_hook', side_effect=rewrite):
            quick_post(app, client, 'original text')

        assert seen and seen[0]['content'] == 'original text' and seen[0]['community_id'] == microblogs.id
        assert Post.query.one().body == 'filtered text'

    @pytest.mark.parametrize('body', ['   ', 'x' * 251])
    def test_an_empty_or_overlong_post_is_refused_on_the_chooser(self, app, poster, body):
        client, joined, microblogs = poster

        response = quick_post(app, client, body)

        assert response.status_code == 200
        assert 'id="quick_post"' in response.get_data(as_text=True)
        assert Post.query.count() == 0

    def test_a_user_who_may_not_post_there_is_refused(self, app, env):
        """`env`'s alice has no key. The box is not shown to her, and posting to it anyway is refused."""
        client, joined, elsewhere = env

        response = quick_post(app, client, 'hello')

        assert response.status_code in (302, 403) and '/post/' not in response.headers.get('Location', '')
        assert Post.query.count() == 0


class TestAQuickPostRefused:
    """Refusals made by the view itself, after its decorators."""

    def test_a_banned_poster_gets_the_ban_message(self, app, poster):
        client, joined, microblogs = poster
        with patch('app.main.routes.user_ip_banned', return_value=True), \
                patch('app.main.routes.show_ban_message', return_value='banned') as ban:
            response = quick_post(app, client, 'hello')
        assert ban.called and response.get_data(as_text=True) == 'banned'
        assert Post.query.count() == 0

    def test_one_who_may_not_post_in_microblogs_is_forbidden(self, app, poster):
        client, joined, microblogs = poster
        with patch('app.main.routes.can_create_post', return_value=False):
            response = quick_post(app, client, 'hello')
        assert response.status_code == 403
        assert Post.query.count() == 0

    def test_a_post_that_cannot_be_made_is_logged_not_shown(self, app, poster, caplog):
        """The error text can name internals, so it goes to the log only."""
        client, joined, microblogs = poster
        with patch('app.shared.post.make_post', side_effect=RuntimeError('internal detail')):
            response = quick_post(app, client, 'hello')
        html = response.get_data(as_text=True)
        assert response.status_code == 200 and 'id="quick_post"' in html
        assert 'was not accepted' in html and 'internal detail' not in html
        assert 'quick post failed' in caplog.text
        assert Post.query.count() == 0


class TestTheMicroblogsComposeForm:
    """The full compose form for microblogs. Its title is optional, and a post without one is a microblog post, as a
    quick post is.
    """

    def payload(self, app, client, microblogs, **overrides):
        english = Language.query.filter_by(code='en').first()
        if english is None:  # languages_for_form does not offer 'und'
            english = Language(code='en', name='English')
            db.session.add(english)
            db.session.commit()
        data = {'title': '', 'body': 'Composed in full.', 'communities': str(microblogs.id),
                'language_id': str(english.id), 'notify_author': 'y', 'timezone': 'Europe/London',
                'submit': 'Publish', 'csrf_token': csrf(app, client)}
        data.update(overrides)
        return data

    def post(self, app, client, microblogs, actor='microblogs', **overrides):
        """The form as it would be shown again, or None when the post was made. render_template is patched because the
        page needs a CSRF token field, which the test config turns off.
        """
        with patch('app.shared.post.notify_about_post'), \
                patch('app.community.routes.render_template', return_value='rendered') as rendered:
            client.post(f'/community/{actor}/submit/discussion', data=self.payload(app, client, microblogs, **overrides))
        return rendered.call_args.kwargs['form'] if rendered.called else None

    def test_the_title_is_optional_there(self, app, poster):
        client, joined, microblogs = poster

        with patch('app.community.routes.render_template', return_value='rendered') as rendered:
            client.get('/community/microblogs/submit/discussion')

        title = rendered.call_args.kwargs['form'].title
        assert title.label.text == 'Title (optional)' and not title.flags.required

    def test_an_untitled_post_is_a_microblog_post(self, app, poster):
        client, joined, microblogs = poster

        redisplayed = self.post(app, client, microblogs)

        assert redisplayed is None, redisplayed and redisplayed.errors
        post = Post.query.one()
        assert post.microblog is True and post.title == '[Microblog] Composed in full'

    def test_a_titled_post_keeps_its_title(self, app, poster):
        client, joined, microblogs = poster

        assert self.post(app, client, microblogs, title='A titled post') is None

        post = Post.query.one()
        assert post.microblog is False and post.title == 'A titled post'

    def test_an_untitled_post_with_no_text_is_refused(self, app, poster):
        client, joined, microblogs = poster

        redisplayed = self.post(app, client, microblogs, body='')

        assert redisplayed.body.errors and Post.query.count() == 0

    def test_another_community_still_requires_a_title(self, app, poster):
        client, joined, microblogs = poster
        redisplayed = self.post(app, client, joined, actor=joined.name)

        assert redisplayed.title.errors and Post.query.count() == 0


class TestAQuickPostsConnectedAccounts:
    """The quick post box has no ticks of its own, so its post goes to the connected accounts that the full form would
    have ticked.
    """

    def connect(self, alice, default_on):
        from app.connections.tokens import seal_tokens
        from app.tables.connections import SocialConnection
        connection = SocialConnection(user_id=alice.id, service='fake', remote_id='acct-1', remote_name='@me@fake',
                                      default_on=default_on,
                                      sealed_tokens=seal_tokens({'access': 'tok-1', 'expires_at': None}))
        db.session.add(connection)
        db.session.commit()
        return connection

    def copies(self, alice):
        from app.tables.connections import SocialCrosspost
        post = Post.query.filter_by(user_id=alice.id).one()
        return [row.connection_id for row in SocialCrosspost.query.filter_by(post_id=post.id)]

    def test_it_goes_to_an_account_ticked_by_default(self, app, poster, fake_service):
        client, _joined, _microblogs = poster
        alice = User.query.filter_by(user_name='alice').one()
        connection = self.connect(alice, default_on=True)

        quick_post(app, client, 'Hello fediverse.')

        assert self.copies(alice) == [connection.id]

    def test_it_skips_an_account_the_author_unticked(self, app, poster, fake_service):
        client, _joined, _microblogs = poster
        alice = User.query.filter_by(user_name='alice').one()
        self.connect(alice, default_on=False)

        quick_post(app, client, 'Hello fediverse.')

        assert self.copies(alice) == []

    def test_it_goes_where_a_microblog_post_is_always_ticked(self, app, poster, fake_service, monkeypatch):
        """Some services, such as Bluesky, are ticked on every local microblog post whatever the connection's default.
        """
        client, _joined, _microblogs = poster
        alice = User.query.filter_by(user_name='alice').one()
        monkeypatch.setattr(fake_service, 'ticks_microblog', True, raising=False)
        connection = self.connect(alice, default_on=False)

        quick_post(app, client, 'Hello fediverse.')

        assert self.copies(alice) == [connection.id]
