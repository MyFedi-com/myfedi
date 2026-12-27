"""A federated link post and a reply. A new post loses the "cross-posted from" line Lemmy adds, and one that links to a
flagged domain notifies the moderators, the admins or both. A reply sent out names what it answers and is addressed to
its author.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.activitypub.util import create_post
from app.constants import NOTIF_REPORT
from app.models import (Domain, Notification, Post, PostReply, Site, User, utcnow)
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_site, make_user)

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


@pytest.fixture
def ingest(db_session, http_mock):
    """An author, a community and the Site row.

    Storing a link post fetches the link, and respx refuses any request that is not mocked, so the link's host is
    served here. Not every test gets as far as the fetch, so an unused route is allowed.
    """
    http_mock.head('https://news.example/story').respond(
        200, headers={'Content-Type': 'text/html'})
    http_mock.get('https://news.example/story').respond(
        200, headers={'Content-Type': 'text/html'}, text='<html></html>')
    http_mock._assert_all_called = False
    author = make_user(make_instance('m.example'), 'alice')
    community = make_community()
    make_site()
    return SimpleNamespace(author=author, community=community)


def a_link_create(url, body='a shared story', title='A shared link'):
    """A Create of a Page with a link, which becomes a link post. `body` has a default because an object with no
    content at all is refused.
    """
    obj = {
        'id': 'https://m.example/users/alice/statuses/1',
        'type': 'Page',
        'name': title,
        'attributedTo': 'https://m.example/users/alice',
        'to': [PUBLIC],
        # the link is an attachment, as Lemmy sent it before 0.19.4
        'attachment': [{'type': 'Link', 'href': url}],
    }
    if body is not None:
        # `source` makes the ingest take the peer's own markdown rather than the HTML
        obj['content'] = f'<p>{body}</p>'
        obj['source'] = {'content': body, 'mediaType': 'text/markdown'}
    return {
        'id': 'https://m.example/users/alice/statuses/1/activity',
        'type': 'Create',
        'to': [PUBLIC],
        'object': obj,
    }


class TestTheCrossPostedFromLine:
    """Lemmy writes `cross-posted from: https://...` into the body of a link post. PieFed shows cross-posts in its own
    UI, so the line is dropped and the HTML is rendered again from what is left.
    """

    def test_the_line_is_removed_and_the_html_rebuilt(self, ingest):
        body = ('cross-posted from: https://lemmy.example/post/99\n'
                '\n'
                'the part a reader wrote')

        post = create_post(False, ingest.community,
                           a_link_create('https://news.example/story', body=body),
                           ingest.author)

        assert post is not None
        assert 'cross-posted from' not in post.body
        assert 'the part a reader wrote' in post.body
        # the HTML is what a reader sees
        assert 'cross-posted from' not in post.body_html

    def test_the_double_spaced_spelling_is_removed_too(self, ingest):
        """Lemmy has written it with one space and with two."""
        body = ('cross-posted from:  https://lemmy.example/post/99\n'
                '\n'
                'the part a reader wrote')

        post = create_post(False, ingest.community,
                           a_link_create('https://news.example/story', body=body),
                           ingest.author)

        assert 'cross-posted from' not in post.body

    def test_a_body_without_the_line_is_left_alone(self, ingest):
        """Rendering every body again would rewrite other people's content without a reason."""
        body = 'just an ordinary body with a link to https://news.example/story in it'

        post = create_post(False, ingest.community,
                           a_link_create('https://news.example/story', body=body),
                           ingest.author)

        assert post.body == body

    def test_an_html_body_is_not_re_rendered_as_markdown(self, ingest):
        """The body of a peer that sends HTML is only a text version of it. Rendering the HTML again from that would
        lose the markup, so with no cross-post line the link must survive.
        """
        activity = a_link_create('https://news.example/story', body=None)
        activity['object']['content'] = (
            '<p>an <a href="https://news.example/story">ordinary</a> body</p>')
        activity['object']['mediaType'] = 'text/html'

        post = create_post(False, ingest.community, activity, ingest.author)

        assert '<a href="https://news.example/story"' in post.body_html

    def test_only_the_offending_lines_go(self, ingest):
        """A line that merely mentions the same server stays."""
        body = ('cross-posted from: https://lemmy.example/post/99\n'
                'see also https://lemmy.example/post/12\n'
                'and the rest')

        post = create_post(False, ingest.community,
                           a_link_create('https://news.example/story', body=body),
                           ingest.author)

        assert 'see also https://lemmy.example/post/12' in post.body
        assert 'and the rest' in post.body
        assert 'cross-posted from' not in post.body


class TestAPostFromAFlaggedDomain:
    """An admin can flag a domain, so that a post linking to it notifies the community's moderators, the admins, or
    both.
    """

    @pytest.fixture
    def flagged(self, ingest):
        domain = Domain(name='news.example', post_count=0, notify_mods=False,
                        notify_admins=False)
        db.session.add(domain)
        moderator = make_user(None, 'themod', local=True)
        make_community_member(moderator, ingest.community, is_moderator=True)
        db.session.commit()
        ingest.domain = domain
        ingest.moderator = moderator
        return ingest

    def _ingest(self, env):
        return create_post(False, env.community,
                           a_link_create('https://news.example/story'), env.author)

    def _notified(self):
        return {(n.user_id, n.subtype) for n in Notification.query.all()}

    def test_nothing_is_raised_for_an_unflagged_domain(self, flagged):
        self._ingest(flagged)

        assert self._notified() == set()

    def test_the_communitys_moderators_are_told(self, flagged):
        flagged.domain.notify_mods = True
        db.session.commit()

        post = self._ingest(flagged)

        assert (flagged.moderator.id, 'post_from_suspicious_domain') in self._notified()
        notification = Notification.query.filter_by(
            user_id=flagged.moderator.id).one()
        assert notification.notif_type == NOTIF_REPORT
        assert notification.url == post.ap_id

    def test_a_remote_moderator_is_not_told(self, flagged):
        """A remote moderator can never see a notification on this instance."""
        remote_mod = make_user(flagged.author.instance, 'remotemod')
        make_community_member(remote_mod, flagged.community, is_moderator=True)
        flagged.domain.notify_mods = True
        db.session.commit()
        assert remote_mod.ap_id is not None

        self._ingest(flagged)

        assert {user_id for user_id, _ in self._notified()} == {flagged.moderator.id}

    def test_the_admins_are_told(self, flagged):
        """The admins have a flag of their own, so a domain can be watched without telling every moderator. The account
        is named an admin through `g.admin_ids`.
        """
        admin = make_user(None, 'siteadmin', local=True)
        db.session.commit()
        g.admin_ids = [admin.id]
        flagged.domain.notify_admins = True
        db.session.commit()

        self._ingest(flagged)

        assert (admin.id, 'post_from_suspicious_domain') in self._notified()

    def test_nobody_is_told_twice(self, flagged):
        """An admin who also moderates the community is on both lists."""
        g.admin_ids = [flagged.moderator.id]
        flagged.domain.notify_mods = True
        flagged.domain.notify_admins = True
        db.session.commit()

        self._ingest(flagged)

        assert Notification.query.filter_by(user_id=flagged.moderator.id).count() == 1

    def test_a_banned_domain_refuses_the_post_outright(self, flagged):
        flagged.domain.banned = True
        flagged.domain.notify_mods = True
        db.session.commit()

        post = self._ingest(flagged)

        assert post is None

    def test_an_accepted_post_counts_towards_the_domains_total(self, flagged):
        """The total counts posts that were kept."""
        before = flagged.domain.post_count

        self._ingest(flagged)

        db.session.refresh(flagged.domain)
        assert flagged.domain.post_count == before + 1


class TestWhatAReplyPointsAt:
    """A top-level reply answers the post, and a nested one the reply above it. A mistake would thread the reply under
    the wrong object, or address it to the wrong person.
    """

    @pytest.fixture
    def seeded(self, db_session):
        make_site()
        peer = make_instance('reply.example')
        author = make_user(peer, 'postauthor')
        replier = make_user(peer, 'firstreplier')
        nested_author = make_user(peer, 'secondreplier')
        community = make_community('replyland')
        db.session.commit()
        post = make_post(community, author, ap_id='https://reply.example/p/1')
        parent = make_post_reply(post, replier, body='the first reply')
        parent.ap_id = 'https://reply.example/c/1'
        child = make_post_reply(post, nested_author, body='a nested reply')
        child.ap_id = 'https://reply.example/c/2'
        child.parent_id = parent.id
        db.session.commit()
        return SimpleNamespace(post=post, parent=parent, child=child, author=author,
                               replier=replier, nested_author=nested_author)

    def test_a_top_level_reply_points_at_the_post(self, seeded):
        assert seeded.parent.in_reply_to() == seeded.post.ap_id

    def test_a_nested_reply_points_at_the_reply_above_it(self, seeded):
        """Other software threads by `inReplyTo`, so naming the post would flatten the thread for everybody who
        receives it.
        """
        assert seeded.child.in_reply_to() == seeded.parent.ap_id

    def test_a_top_level_reply_is_addressed_to_the_posts_author(self, seeded):
        assert seeded.parent.to() == seeded.author.public_url()

    def test_a_nested_reply_is_addressed_to_the_parent_replys_author(self, seeded):
        """The person answered is not the post's author."""
        assert seeded.child.to() == seeded.replier.public_url()
        assert seeded.child.to() != seeded.post.author.public_url()

    def test_the_relative_time_falls_back_to_english_for_an_unknown_locale(self, seeded):
        """The locale comes from the request, and pendulum raises a ValueError for one it does not know."""
        assert seeded.parent.posted_at_localized('en') != ''
        assert seeded.parent.posted_at_localized('not-a-locale') == \
            seeded.parent.posted_at_localized('en')
