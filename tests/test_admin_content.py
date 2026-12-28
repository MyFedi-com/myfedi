"""`admin_content`: the moderation listing of bad, spammy and deleted content, of the last `days` days unless that is 0.

  trash    down_votes > 1 and score < 10, worst score first; the default unless new accounts' posts need approval
  spammy   score <= 0, and with `days` set only by accounts created in that window
  deleted  deleted content, newest first, posts still in review included

The tests assert which content appears and not only the status code.
"""
import html
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import g

from app import db
from app.constants import POST_STATUS_REVIEWING
from app.models import Language, Site, utcnow
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_user)

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def env(app, db_session):
    """An admin, a community, and the posts and replies that the views tell apart. User id 1 passes every permission
    check."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local')
    admin = make_user(local, 'theadmin', local=True)
    assert admin.id == 1
    author = make_user(local, 'author', local=True)
    community = make_community('general')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    make_community_member(author, community)

    def a_post(title, **columns):
        post = make_post(community, author, f'https://test.piefed.local/p/{title}',
                         title=title)
        for column, value in columns.items():
            setattr(post, column, value)
        return post

    # No name may be inside another, because the assertions search the whole page.
    downvoted = a_post('TRASHPOST', down_votes=5, score=-4)
    spammy = a_post('SPAMPOST', down_votes=0, score=0)
    deleted = a_post('GONEPOST', deleted=True, down_votes=0, score=5)
    ordinary = a_post('FINEPOST', down_votes=0, score=20)
    # A popular post with no replies, since a reply shown on the page brings its parent's title with it.
    quiet = a_post('QUIETPOST', down_votes=0, score=20)
    # Plenty of downvotes but a high score, which `Post.score < 10` excludes.
    a_post('ARGUEDPOST', down_votes=9, score=50)
    db.session.commit()

    # Both replies hang off FINEPOST, which no view lists as a post. A reply teaser renders its parent's title, so a
    # reply to TRASHPOST would put 'TRASHPOST' on the page whenever the reply was shown.
    downvoted_reply = make_post_reply(ordinary, author, body='TRASHCOMMENT')
    downvoted_reply.down_votes = 5
    downvoted_reply.score = -4
    deleted_reply = make_post_reply(ordinary, author, body='GONECOMMENT')
    deleted_reply.deleted = True
    # A poor score but no downvotes, which `PostReply.down_votes > 1` excludes.
    unloved_reply = make_post_reply(ordinary, author, body='UNLOVEDCOMMENT')
    unloved_reply.down_votes = 0
    unloved_reply.score = -4
    db.session.commit()

    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(admin.id)
        sess['_fresh'] = True
    g.admin_ids = [admin.id]
    return client, downvoted, spammy, deleted, ordinary, quiet


def page(client, **params):
    return client.get('/admin/content', query_string=params)


class TestAnUnrecognisedShow:
    """A `show` that names no view."""

    @pytest.mark.parametrize('show', ['bogus', '', 'TRASH', 'Deleted', 'trash ',
                                      '../../etc/passwd', '0'])
    def test_it_answers_rather_than_raising(self, app, env, show):
        client = env[0]

        assert page(client, show=show).status_code == 200

    @pytest.mark.parametrize('show', ['bogus', '', 'TRASH'])
    def test_it_falls_back_to_the_default_view(self, app, env, show):
        """The default is `trash`, which holds the downvoted post and not the deleted one."""
        client = env[0]

        body = page(client, show=show).data

        assert b'TRASHPOST' in body
        assert b'GONEPOST' not in body

    @pytest.mark.parametrize('show', ['bogus', 'TRASH'])
    def test_the_pagination_links_do_not_carry_it(self, app, env, show):
        """The links are built from the view shown, not from the value in the address. Enough downvoted posts and replies
        are added for a second page of each."""
        client, downvoted = env[0], env[1]
        for number in range(101):
            post = make_post(downvoted.community, downvoted.author, f'https://test.piefed.local/p/more{number}',
                             title=f'MORE{number}')
            post.down_votes, post.score = 5, -4
            reply = make_post_reply(downvoted, downvoted.author, body=f'MOREREPLY{number}')
            reply.down_votes, reply.score = 5, -4
        db.session.commit()

        body = page(client, show=show).get_data(as_text=True)

        links = [html.unescape(link) for link in re.findall(r'href="(/admin/content\?[^"]*)"', body)]
        links = [link for link in links if 'page=2' in link]
        assert len(links) == 2, links
        for link in links:
            assert parse_qs(urlsplit(link).query)['show'] == ['trash']


class TestTheTrashView:
    """Content with downvotes and a low score."""

    def test_it_shows_downvoted_content(self, app, env):
        client = env[0]

        body = page(client, show='trash').data

        assert b'TRASHPOST' in body

    def test_it_hides_content_that_is_merely_unpopular(self, app, env):
        """A low score with no downvotes is not enough."""
        client = env[0]

        body = page(client, show='trash').data

        assert b'SPAMPOST' not in body

    def test_it_hides_popular_content(self, app, env):
        client = env[0]

        assert b'QUIETPOST' not in page(client, show='trash').data

    def test_a_downvoted_post_with_a_high_score_is_not_trash(self, app, env):
        """It is contested but well liked."""
        client = env[0]

        assert b'ARGUEDPOST' not in page(client, show='trash').data

    def test_a_low_scoring_reply_with_no_downvotes_is_not_trash(self, app, env):
        client = env[0]

        assert b'UNLOVEDCOMMENT' not in page(client, show='trash').data

    def test_it_hides_deleted_content(self, app, env):
        client = env[0]

        assert b'GONEPOST' not in page(client, show='trash').data

    def test_the_replies_are_listed_too(self, app, env):
        client = env[0]

        assert b'TRASHCOMMENT' in page(client, show='trash').data


class TestTheSpammyView:
    """Content with no score, by new accounts when `days` is set."""

    def test_it_shows_content_with_no_score(self, app, env):
        client = env[0]

        assert b'SPAMPOST' in page(client, show='spammy', days=0).data

    def test_it_hides_content_with_a_score(self, app, env):
        client = env[0]

        assert b'QUIETPOST' not in page(client, show='spammy', days=0).data

    def test_days_restricts_it_to_new_accounts(self, app, env):
        """Only this view filters on when the author's account was created, and only when `days` is above 0."""
        client, downvoted, spammy, deleted, ordinary, quiet = env
        from app.models import User

        author = User.query.filter_by(user_name='author').one()
        author.created = utcnow() - timedelta(days=30)
        db.session.commit()

        assert b'SPAMPOST' not in page(client, show='spammy', days=3).data
        assert b'SPAMPOST' in page(client, show='spammy', days=0).data


class TestTheDeletedView:
    """Deleted content, whatever its votes."""

    def test_it_shows_deleted_content(self, app, env):
        client = env[0]

        assert b'GONEPOST' in page(client, show='deleted', days=0).data

    def test_it_hides_content_that_is_not_deleted(self, app, env):
        client = env[0]

        body = page(client, show='deleted', days=0).data

        assert b'TRASHPOST' not in body
        assert b'QUIETPOST' not in body

    def test_it_shows_a_deleted_post_still_in_review(self, app, env):
        """The trash and spammy views leave posts in review out. An admin looking at deleted content wants to see
        them."""
        client, downvoted, spammy, deleted, ordinary, quiet = env
        deleted.status = POST_STATUS_REVIEWING
        db.session.commit()

        assert b'GONEPOST' in page(client, show='deleted', days=0).data

    def test_the_deleted_replies_are_listed(self, app, env):
        client = env[0]

        assert b'GONECOMMENT' in page(client, show='deleted', days=0).data


class TestThePostsRepliesFilter:
    """`posts_replies`, which narrows a view to one kind."""

    def test_posts_only_hides_the_replies(self, app, env):
        client = env[0]

        body = page(client, show='trash', posts_replies='posts').data

        assert b'TRASHPOST' in body
        assert b'TRASHCOMMENT' not in body

    def test_replies_only_hides_the_posts(self, app, env):
        client = env[0]

        body = page(client, show='trash', posts_replies='replies').data

        assert b'TRASHCOMMENT' in body
        assert b'TRASHPOST' not in body

    def test_an_unrecognised_value_shows_both(self, app, env):
        client = env[0]

        body = page(client, show='trash', posts_replies='nonsense').data

        assert b'TRASHPOST' in body and b'TRASHCOMMENT' in body


class TestDays:
    """`days`, the time window."""

    def test_zero_removes_the_time_window(self, app, env):
        """0 means all time, not nothing."""
        client, downvoted, spammy, deleted, ordinary, quiet = env
        downvoted.posted_at = utcnow() - timedelta(days=365)
        db.session.commit()

        assert b'TRASHPOST' in page(client, show='trash', days=0).data

    def test_a_window_excludes_older_content(self, app, env):
        client, downvoted, spammy, deleted, ordinary, quiet = env
        downvoted.posted_at = utcnow() - timedelta(days=365)
        db.session.commit()

        assert b'TRASHPOST' not in page(client, show='trash', days=3).data

    def test_a_non_numeric_days_takes_the_default(self, app, env):
        """With `type=int` Flask substitutes the default instead of raising."""
        client = env[0]

        assert page(client, show='trash', days='abc').status_code == 200


class TestWhoMaySeeIt:
    """Only holders of 'administer communities pages'."""

    def test_an_anonymous_visitor_may_not(self, app, env):
        response = app.test_client().get('/admin/content')

        assert response.status_code in (302, 401, 403)

    def test_an_ordinary_user_may_not(self, app, env):
        local = make_instance('other.piefed.local')
        ordinary = make_user(local, 'ordinaryperson', local=True)
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(ordinary.id)
            sess['_fresh'] = True

        assert client.get('/admin/content').status_code in (302, 401, 403)
