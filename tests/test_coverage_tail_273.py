"""Small rules across `app/models.py` and `app/utils.py`: a hard and a soft purge of somebody's replies, signing an API
token, which actions the moderation log accepts, how accounts and feeds are addressed, reading a remote page's tags, the
backwards half of the keyset paginator, and readers asked about nobody.
"""
from unittest.mock import patch

import httpx
import pytest
from flask import current_app, g

from app import db
from app.models import (Community, Feed, Post, PostReply, Site, User, UserNote)
from app.utils import add_to_modlog, favorite_communities, following_user_ids, parse_page, user_notes
from app.capped_fetch import FETCH_MAX_BYTES
from tests.factories import (make_community, make_community_member, make_feed, make_instance,
                             make_post, make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('tailend')
    author = make_user(api_baseline.instance_local, 'tailendauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


class TestPurgingSomebodysReplies:
    """`User.purge_content` flags replies by default, so a wrong ban can be undone. With `soft=False` it deletes the
    rows.
    """

    def _reply(self, env, body, suffix='1'):
        """A reply on somebody else's post. On the purged account's own post it would go with the post, whichever way
        the purge treats replies.
        """
        other = make_user(env.baseline.instance_local, f'otherposter{suffix}', local=True)
        db.session.commit()
        post = make_post(env.community, other,
                         ap_id=f'https://test.piefed.local/pc/{suffix}')
        db.session.commit()
        reply = make_post_reply(post, env.author, body=body)
        db.session.commit()
        return reply

    def test_a_hard_purge_removes_the_reply_row(self, env):
        """Nothing is left to undelete."""
        reply = self._reply(env, 'to be removed', suffix='hard')
        reply_id = reply.id

        env.author.purge_content(soft=False)
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(PostReply, reply_id) is None

    def test_a_soft_purge_only_flags_it(self, env):
        """The default: the row survives, so a wrong ban can be undone."""
        reply = self._reply(env, 'to be flagged', suffix='soft')
        reply_id = reply.id

        env.author.purge_content(soft=True)
        db.session.commit()

        db.session.expire_all()
        stored = db.session.get(PostReply, reply_id)
        assert stored is not None
        assert stored.deleted is True


class TestSigningAnApiToken:
    """`User.encode_jwt_token`."""

    def test_an_instance_with_no_secret_key_refuses_to_sign(self, env, monkeypatch):
        """The API accepts this token as an identity. Signed with an empty key, it could be forged by anybody."""
        monkeypatch.setitem(current_app.config, 'SECRET_KEY', '')

        with pytest.raises(Exception, match='SECRET_KEY'):
            env.author.encode_jwt_token()

    def test_a_configured_instance_signs_a_token(self, env):
        """`sub` is the account, `iss` this instance, and `jti` a unique id for the token."""
        import jwt

        token = env.author.encode_jwt_token()
        payload = jwt.decode(token, current_app.config['SECRET_KEY'], algorithms=['HS256'])

        assert payload['sub'] == str(env.author.id)
        assert payload['iss'] == current_app.config['SERVER_NAME']
        assert payload['jti']


class TestWhatTheModerationLogAccepts:
    """`add_to_modlog`."""

    def test_an_action_the_map_does_not_name_is_refused(self, env):
        """The map gives each entry its text, so an action outside it would be a line nobody can read."""
        with pytest.raises(Exception, match='Invalid action'):
            add_to_modlog('invent_a_new_action', actor=env.author)

    def test_a_known_action_is_recorded(self, env):
        from app.models import ModLog

        add_to_modlog('delete_post', actor=env.author, reason='a probe')
        db.session.commit()

        assert ModLog.query.filter_by(action='delete_post').count() == 1


class TestHowAnActorIsAddressed:
    """`User.mention_tag` and `Feed.lemmy_link`, which people copy to address somebody."""

    def test_a_remote_accounts_mention_names_its_own_host(self, env):
        """Naming this instance instead would address an account that does not exist."""
        remote = make_user(env.baseline.instance_remote, 'faraway')

        assert remote.mention_tag() == '@faraway@remote.piefed.test'

    def test_a_local_accounts_mention_names_this_instance(self, env):
        assert env.author.mention_tag() == \
            f'@{env.author.user_name}@{current_app.config["SERVER_NAME"]}'

    def test_a_remote_feeds_link_is_its_own_ap_id(self, env):
        """Lower-cased. `~` marks a feed as `!` marks a community."""
        feed = make_feed(env.baseline.instance_remote, 'remotenews')
        feed.ap_id = 'News@Remote.Piefed.Test'
        db.session.commit()

        assert feed.lemmy_link() == '~news@remote.piefed.test'

    def test_a_local_feeds_link_names_this_instance(self, env):
        feed = make_feed(env.baseline.instance_local, 'localnews')
        feed.ap_id = None
        db.session.commit()

        assert feed.lemmy_link() == \
            f'~{feed.name}@{current_app.config["SERVER_NAME"]}'


class TestAFeedsPath:
    """`Feed.path`."""

    def test_a_child_feed_is_pathed_under_its_parent(self, env):
        """The path is the url a feed is served at, parent first."""
        parent = make_feed(env.baseline.instance_local, 'parentthere')
        parent.machine_name = 'parentthere'
        parent.ap_id = None  # a local feed: a remote one is named by its handle
        child = make_feed(env.baseline.instance_local, 'childthere')
        child.machine_name = 'childthere'
        child.ap_id = None
        db.session.commit()
        child.parent_feed_id = parent.id
        db.session.commit()

        assert child.path() == 'parentthere/childthere'

    def test_a_top_level_feed_is_its_own_path(self, env):
        feed = make_feed(env.baseline.instance_local, 'aloneatthetop')
        feed.machine_name = 'aloneatthetop'
        feed.ap_id = None  # a local feed: a remote one is named by its handle
        feed.parent_feed_id = None
        db.session.commit()

        assert feed.path() == 'aloneatthetop'


class TestReadingARemotePage:
    """`parse_page`, which reads a page's OpenGraph tags."""

    def test_something_that_is_not_html_is_refused(self, env):
        """The url comes from a member or a peer, and may name a PDF or a video. Parsing that as markup is slow and
        finds nothing.
        """
        with patch('app.utils.get_request',
                   return_value=httpx.Response(200, content=b'%PDF-1.4',
                                               headers={'Content-Type': 'application/pdf'},
                                               request=httpx.Request('GET', 'https://x.example/a.pdf'))):
            assert parse_page('https://x.example/a.pdf') is False

    def test_a_page_with_no_content_type_is_refused_too(self, env):
        """A missing header must be a refusal, not an error."""
        with patch('app.utils.get_request',
                   return_value=httpx.Response(200, content=b'<html></html>', headers={},
                                               request=httpx.Request('GET', 'https://x.example/a'))):
            assert parse_page('https://x.example/a') is False

    def test_a_page_that_is_html_is_read(self, env):
        html = (b'<html><head><meta property="og:title" content="A title">'
                b'</head><body></body></html>')

        with patch('app.utils.get_request',
                   return_value=httpx.Response(200, content=html,
                                               headers={'Content-Type': 'text/html'},
                                               request=httpx.Request('GET', 'https://x.example/a'))):
            tags = parse_page('https://x.example/a')

        assert tags['og:title'] == 'A title'

    def test_a_page_over_the_default_cap_is_read_under_its_own(self, env, http_mock):
        """Inline scripts and styles easily take a news page past `get_request`'s default cap, so pages have a larger
        one.
        """
        html = (b'<html><head><meta property="og:title" content="A title"></head><body>'
                + b'x' * FETCH_MAX_BYTES + b'</body></html>')
        http_mock.get('https://x.example/a').respond(200, content=html, headers={'Content-Type': 'text/html'})

        assert parse_page('https://x.example/a')['og:title'] == 'A title'


class TestThePaginatorsBackwardsHalf:
    """`SqlKeysetPagination` makes a `sqlakeyset` page read like Flask's paginator. `has_prev` and `prev_bookmark` drive
    the "previous page" link.

    The tests use real `sqlakeyset` pages, because a hand-made one would only repeat this file's own idea of its
    attribute names.
    """

    @pytest.fixture
    def rows(self, env):
        for index in range(5):
            make_post(env.community, env.author,
                      ap_id=f'https://test.piefed.local/pg/{index}')
        db.session.commit()

    def _page(self, env, bookmark=None):
        from sqlakeyset import get_page

        from app.utils import SqlKeysetPagination

        query = db.session.query(Post).filter_by(community_id=env.community.id) \
            .order_by(Post.id)
        return SqlKeysetPagination(get_page(query, per_page=2, page=bookmark))

    def test_the_first_page_has_no_previous(self, env, rows):
        page = self._page(env)

        assert page.has_next is True
        assert page.has_prev is False
        assert page.prev_bookmark is None

    def test_a_later_page_has_one_that_pages_back(self, env, rows):
        """The bookmark is followed, because a forward one would also be not None."""
        first = self._page(env)
        second = self._page(env, bookmark=first.next_bookmark)

        assert second.has_prev is True
        assert second.prev_bookmark is not None

        back = self._page(env, bookmark=second.prev_bookmark)
        assert [post.id for post in back.items] == [post.id for post in first.items]

    def test_the_last_page_has_no_next_bookmark(self, env, rows):
        page = self._page(env, bookmark=self._page(env, bookmark=self._page(env).next_bookmark).next_bookmark)

        assert page.has_next is False
        assert page.next_bookmark is None


class TestThreeReadersAskedAboutNobody:
    """`user_notes`, `favorite_communities` and `following_user_ids` without an account."""

    def test_notes_for_no_account_are_empty(self, env):
        """A dict, so a template's `.get()` still works. The guards here only save queries: no row can belong to a
        missing or zero id.
        """
        assert user_notes(None) == {}

    def test_a_note_is_keyed_by_the_account_it_is_about(self, env):
        other = make_user(env.baseline.instance_local, 'notedabout', local=True)
        db.session.commit()
        db.session.add(UserNote(user_id=env.author.id, target_id=other.id,
                                body='a private note'))
        db.session.commit()

        assert user_notes(env.author.id) == {other.id: 'a private note'}

    def test_favourites_for_no_account_are_empty(self, env):
        assert favorite_communities(None) == []

    def test_followed_ids_for_an_anonymous_visitor_are_empty(self, env):
        """`User.get_id()` answers 0 for an anonymous visitor."""
        assert following_user_ids(0) == []
