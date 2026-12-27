"""Two optional things in a peer's document: the markdown in `source`, read by `markdown_source`, and the `published`
and `updated` timestamps, read by `parse_ap_timestamp` and `parse_ap_published`.

Their shape is the peer's choice. An unreadable `source` falls back to the HTML; an unreadable timestamp falls back to
now. Given to a column as it is, it would be a DataError at commit, and the actor or post could never be created.
"""
from datetime import datetime

import pytest

from app import db
from app.models import Community, Feed, Site, User, markdown_source
from app.shared.new_content import new_post
from tests.app_source import app_trees


class TestTheMarkdownAPeerOffers:
    """`markdown_source` called directly."""

    def test_a_proper_source(self):
        assert markdown_source({'source': {'mediaType': 'text/markdown',
                                           'content': '**hi**'}}) == '**hi**'

    @pytest.mark.parametrize('source', [
        {},
        {'content': 'x'},
        {'mediaType': 'text/markdown'},
        {'mediaType': 'text/html', 'content': 'x'},
        {'mediaType': 'text/markdown', 'content': None},
        {'mediaType': 'text/markdown', 'content': 5},
        {'mediaType': 'text/markdown', 'content': {'a': 1}},
        {'mediaType': 'text/markdown', 'content': ['x']},
        {'mediaType': ['text/markdown'], 'content': 'x'},
        {'mediaType': 5, 'content': 'x'},
        'a string',
        ['a list'],
        5,
        None,
    ])
    def test_what_offers_no_usable_markdown(self, source):
        assert markdown_source({'content': '<p>html</p>', 'source': source}) is None

    def test_an_object_with_no_source_at_all(self):
        assert markdown_source({'content': '<p>html</p>'}) is None

    @pytest.mark.parametrize('document', ['a string', ['a list'], 5, None])
    def test_something_that_is_not_an_object(self, document):
        assert markdown_source(document) is None

    def test_an_empty_string_is_markdown_the_peer_sent(self):
        """Not the same as absent: the peer said the body is empty, and None would make the caller fall back to the
        HTML.
        """
        assert markdown_source({'source': {'mediaType': 'text/markdown',
                                           'content': ''}}) == ''

    def test_a_missing_media_type_can_be_accepted_where_there_is_no_fallback(self):
        """A Feed's description has no HTML to fall back to, so its caller accepts a `source` with no `mediaType`."""
        document = {'source': {'content': 'the *source* only'}}

        assert markdown_source(document) is None
        assert markdown_source(document, require_media_type=False) == 'the *source* only'

    def test_the_relaxation_still_refuses_a_stated_other_type(self):
        """`require_media_type=False` means "unstated is fine", not "any type is
        markdown"."""
        document = {'source': {'mediaType': 'text/html', 'content': '<p>x</p>'}}

        assert markdown_source(document, require_media_type=False) is None

    def test_the_relaxation_still_refuses_a_content_that_is_not_a_string(self):
        document = {'source': {'content': 5}}

        assert markdown_source(document, require_media_type=False) is None


@pytest.fixture
def env(app, api_baseline):
    """The baseline rows, with the site and admin ids that a request would set."""
    from flask import g

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return api_baseline


class TestAPostWhoseSourceIsUnusable:
    """Through `new_post`: the post must arrive, with the HTML in `content` as its body."""

    AUTHOR = 'https://remote.test/u/someone'
    PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'

    @pytest.fixture
    def author_and_community(self, env):
        from types import SimpleNamespace

        from tests.factories import (make_community, make_community_member,
                                     make_user)

        community = make_community('sourceland')
        author = make_user(env.instance_remote, 'sourcer')
        author.ap_id = 'sourcer@remote.test'
        author.ap_profile_id = self.AUTHOR
        author.ap_public_url = self.AUTHOR
        db.session.commit()
        make_community_member(author, community)
        return SimpleNamespace(community=community, author=author)

    def post(self, author_and_community, source, counter=[0]):
        """Receive a Page with this `source`, or none for None. `counter` gives each post its own id."""
        from app.models import Post

        counter[0] += 1
        document = {'id': f'https://remote.test/p/{counter[0]}', 'type': 'Page',
                    'name': 'a post', 'attributedTo': self.AUTHOR,
                    'to': [self.PUBLIC], 'published': '2026-01-01T00:00:00Z',
                    'content': '<p>the html body</p>'}
        if source is not None:
            document['source'] = source
        return new_post(author_and_community.author, author_and_community.community,
                        {'id': 'https://remote.test/c/1', 'type': 'Create',
                         'to': [self.PUBLIC], 'object': document})

    @pytest.mark.parametrize('source', [
        {},
        {'content': 'x'},
        {'mediaType': 'text/markdown'},
        {'mediaType': 'text/markdown', 'content': 5},
        {'mediaType': 'text/markdown', 'content': {'a': 1}},
        'a string',
        5,
    ])
    def test_the_post_arrives_with_the_html_body(self, app, author_and_community,
                                                 source):
        post = self.post(author_and_community, source)

        assert post is not None
        assert post.body == 'the html body'
        assert post.body_html == '<p>the html body</p>'

    def test_a_usable_source_is_still_preferred(self, app, author_and_community):
        post = self.post(author_and_community,
                         {'mediaType': 'text/markdown', 'content': 'the **markdown**'})

        assert post.body == 'the **markdown**'
        assert '<strong>markdown</strong>' in post.body_html

    def test_no_source_at_all(self, app, author_and_community):
        post = self.post(author_and_community, None)

        assert post.body == 'the html body'


class TestWhenAPeerSaysItWasCreated:
    """What the constructors in `actor_json_to_model` are handed, and what a column does with a raw string instead."""

    def a_user(self, published):
        return User(user_name='someone', email='someone@remote.test',
                    created=published, ap_id='someone@remote.test')

    @pytest.mark.parametrize('published, expected', [
        ('2024-01-01T00:00:00Z', datetime(2024, 1, 1, 0, 0)),
        ('2024-01-01T00:00:00+05:00', datetime(2023, 12, 31, 19, 0)),
        ('2024-01-01T00:00:00-05:00', datetime(2024, 1, 1, 5, 0)),
    ])
    def test_a_readable_published_is_stored_as_utc(self, app, published, expected):
        from app.ap_values import parse_ap_timestamp

        assert parse_ap_timestamp(published) == expected

    @pytest.mark.parametrize('published', ['whenever', '', '2024-13-45T99:99:99Z',
                                           5, [], {}, None, True])
    def test_an_unreadable_published_falls_back_to_now(self, app, published):
        """The constructors use `parse_ap_timestamp(...) or utcnow()`."""
        from app.models import utcnow
        from app.ap_values import parse_ap_timestamp

        before = utcnow()
        value = parse_ap_timestamp(published) or utcnow()

        assert value >= before

    @pytest.mark.parametrize('published', ['0001-01-01T00:00+05:00', '9999-12-31T23:59-05:00'])
    def test_a_published_whose_utc_instant_is_past_the_calendar_is_unreadable(self, app, published):
        """fromisoformat reads both, but their UTC instants fall before year 1 and after year 9999, so converting them
        raises OverflowError.
        """
        from app.ap_values import parse_ap_published, parse_ap_timestamp

        assert parse_ap_timestamp(published) is None
        assert parse_ap_published(published) is None

    def test_the_column_refuses_the_raw_string_which_is_the_defect(self, app,
                                                                   db_session):
        """Why the value has to be parsed: a raw string reaches the database and fails there."""
        import sqlalchemy.exc

        db.session.add(self.a_user('whenever'))
        with pytest.raises(sqlalchemy.exc.DataError):
            db.session.commit()
        db.session.rollback()

    def test_a_readable_string_is_accepted_by_the_column_but_loses_its_offset(
            self, app, db_session):
        """The other reason to parse: PostgreSQL drops the offset when it casts such a string to `timestamp without
        time zone`, so a peer in +05:00 would get a row five hours wrong.
        """
        user = self.a_user('2024-01-01T00:00:00+05:00')
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)

        assert user.created == datetime(2024, 1, 1, 0, 0)  # the offset is gone

        from app.ap_values import parse_ap_timestamp
        assert parse_ap_timestamp('2024-01-01T00:00:00+05:00') == \
            datetime(2023, 12, 31, 19, 0)


def code_lines(source, tree):
    """The (number, line) pairs of a source file, without lines that carry a comment or any part of a string literal,
    so that prose quoting a forbidden pattern is not counted.

    A subscript's key is a string literal too: a line holding `document['published']` is left out as well.
    """
    import ast
    import io
    import tokenize

    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            skip.update(range(node.lineno, node.end_lineno + 1))
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            skip.add(token.start[0])
    return [(number, line) for number, line in enumerate(source.splitlines(), 1)
            if number not in skip]


class TestNoPeerStringReachesADateTimeColumnUnparsed:
    """A scan of app/ for a peer's timestamp key subscripted without `parse_ap_timestamp` on the same line. It sees
    only the lines `code_lines` returns.
    """

    TIMESTAMP_KEYS = ('published', 'updated', 'endTime', 'startTime')
    SOURCES = ('activity_json', 'request_json', 'post_data', 'reply_data',
               'document')


    def test_nothing_assigns_a_peer_timestamp_without_parsing_it(self):
        from pathlib import Path

        offenders = []
        for path, source, tree in app_trees():
            for number, line in code_lines(source, tree):
                if 'parse_ap_timestamp' in line:
                    continue
                for name in self.SOURCES:
                    for key in self.TIMESTAMP_KEYS:
                        if f"{name}['{key}']" in line:
                            offenders.append(f'{path}:{number}: {line.strip()}')
        assert offenders == []


class TestNoPeerSourceIsSubscriptedDirectly:
    """The same kind of scan for `['source'][...]`."""

    def test_nothing_reads_a_source_content_by_subscript(self):
        from pathlib import Path

        offenders = []
        for path, source, tree in app_trees():
            for number, line in code_lines(source, tree):
                if "['source'][" not in line:
                    continue
                # Writing into our own outgoing document is not reading a peer's: `comment_model_to_json` builds
                # `source` itself.
                if line.strip().startswith("reply_data['source']['content'] ="):
                    continue
                offenders.append(f'{path}:{number}: {line.strip()}')
        assert offenders == []


class TestACommunityAndAFeedGetTheSameTreatment:
    """Each row has two timestamps, and an unreadable one falls back to now without touching the other. The tests build
    the rows with the expressions actor_json_to_model uses; they do not call it.
    """

    def test_a_community_takes_both(self, app, db_session):
        from app.models import utcnow
        from app.ap_values import parse_ap_timestamp

        before = utcnow()
        community = Community(
            name='news', title='News',
            created_at=parse_ap_timestamp('2024-01-01T00:00:00Z') or utcnow(),
            last_active=parse_ap_timestamp('whenever') or utcnow(),
            ap_id='news@remote.test')
        db.session.add(community)
        db.session.commit()

        assert community.created_at == datetime(2024, 1, 1, 0, 0)
        assert community.last_active >= before

    def test_a_feed_takes_both(self, app, db_session, api_baseline):
        from app.models import utcnow
        from app.ap_values import parse_ap_timestamp

        before = utcnow()
        feed = Feed(name='newsfeed', title='News', machine_name='newsfeed',
                    user_id=api_baseline.user1.id, num_communities=0,
                    created_at=parse_ap_timestamp('not a date') or utcnow(),
                    last_edit=parse_ap_timestamp('2024-01-01T00:00:00Z') or utcnow(),
                    ap_id='newsfeed@remote.test')
        db.session.add(feed)
        db.session.commit()

        assert feed.created_at >= before
        assert feed.last_edit == datetime(2024, 1, 1, 0, 0)


class TestTheThreeConstructorsThemselves:
    """Through `actor_json_to_model`, which builds the User, Community and Feed. An unreadable timestamp would fail
    its commit, and the actor would never be created here.
    """

    PEER = 'peer.example'

    @pytest.fixture
    def peer(self, app, db_session, http_mock):
        from tests.factories import peer_instance

        peer_instance(self.PEER)
        return self.PEER

    def person(self, published=None, **fields):
        from tests.factories import peer_actor_json

        merged = {'inbox': f'https://{self.PEER}/u/alice/inbox'}
        if published is not None:
            merged['published'] = published
        merged.update(fields)
        return peer_actor_json('Person', name='alice', server=self.PEER,
                               fields=merged)

    def group(self, published=None, updated=None, **fields):
        from tests.factories import peer_actor_json

        merged = {}
        if published is not None:
            merged['published'] = published
        if updated is not None:
            merged['updated'] = updated
        merged.update(fields)
        return peer_actor_json('Group', name='memes', server=self.PEER,
                               fields=merged)

    @pytest.mark.parametrize('published', ['whenever', '', '2024-13-45T99:99:99Z',
                                           5, [], {}, None])
    def test_an_actor_whose_published_is_unreadable_is_still_created(
            self, peer, http_mock, published):
        from app.activitypub.util import actor_json_to_model

        document = self.person()
        document['published'] = published

        user = actor_json_to_model(document, 'alice', self.PEER)

        assert isinstance(user, User)
        assert user.created is not None

    def test_an_actors_readable_published_is_converted_to_utc(self, peer, http_mock):
        from app.activitypub.util import actor_json_to_model

        user = actor_json_to_model(self.person(published='2024-01-01T00:00:00+05:00'),
                                   'alice', self.PEER)

        assert user.created == datetime(2023, 12, 31, 19, 0)

    @pytest.mark.parametrize('published, updated', [
        ('whenever', '2024-01-01T00:00:00Z'),
        ('2024-01-01T00:00:00Z', 'whenever'),
        ('whenever', 'whenever'),
        (5, []),
    ])
    def test_a_community_survives_either_timestamp_being_unreadable(
            self, peer, http_mock, published, updated):
        """`last_active` is NOT NULL and orders every listing."""
        from app.activitypub.util import actor_json_to_model

        community = actor_json_to_model(self.group(published=published,
                                                   updated=updated),
                                        'memes', self.PEER)

        assert isinstance(community, Community)
        assert community.created_at is not None
        assert community.last_active is not None

    def test_a_communitys_readable_timestamps_are_converted(self, peer, http_mock):
        from app.activitypub.util import actor_json_to_model

        community = actor_json_to_model(
            self.group(published='2024-01-01T00:00:00+05:00',
                       updated='2024-06-01T12:00:00+02:00'),
            'memes', self.PEER)

        assert community.created_at == datetime(2023, 12, 31, 19, 0)
        assert community.last_active == datetime(2024, 6, 1, 10, 0)

    def test_an_actors_source_markdown_wins_over_its_summary_html(self, peer,
                                                                 http_mock):
        """A peer may send both. The markdown is what this instance edits and serves again, so it is preferred."""
        from app.activitypub.util import actor_json_to_model

        document = self.person(summary='<p>the html</p>',
                               source={'mediaType': 'text/markdown',
                                       'content': 'the **markdown**'})

        user = actor_json_to_model(document, 'alice', self.PEER)

        assert user.about == 'the **markdown**'
        assert '<strong>markdown</strong>' in user.about_html

    @pytest.mark.parametrize('source', [
        {},
        {'content': 'x'},
        {'mediaType': 'text/markdown'},
        {'mediaType': 'text/markdown', 'content': 5},
        'a string',
    ])
    def test_an_actor_whose_source_is_unusable_keeps_the_summary(self, peer,
                                                                http_mock, source):
        from app.activitypub.util import actor_json_to_model

        document = self.person(summary='<p>the html</p>', source=source)

        user = actor_json_to_model(document, 'alice', self.PEER)

        assert isinstance(user, User)
        assert user.about_html == '<p>the html</p>'
        assert user.about == 'the html'

    def test_a_communitys_source_markdown_wins_over_its_summary_html(self, peer,
                                                                    http_mock):
        from app.activitypub.util import actor_json_to_model

        document = self.group(summary='<p>the html</p>',
                              source={'mediaType': 'text/markdown',
                                      'content': 'the **markdown**'})

        community = actor_json_to_model(document, 'memes', self.PEER)

        assert community.description == 'the **markdown**'

    @pytest.mark.parametrize('source', [{}, {'content': 'x'},
                                        {'mediaType': 'text/markdown'},
                                        {'mediaType': 'text/markdown', 'content': 5}])
    def test_a_community_whose_source_is_unusable_keeps_the_summary(self, peer,
                                                                   http_mock, source):
        from app.activitypub.util import actor_json_to_model

        document = self.group(summary='<p>the html</p>', source=source)

        community = actor_json_to_model(document, 'memes', self.PEER)

        assert isinstance(community, Community)
        assert community.description_html == '<p>the html</p>'


class TestAPublishedDateIsNeverInTheFuture:
    """`posted_at` feeds the hot sort's `ranking`, so a far-future `published` would pin a post to the top of every
    feed. `parse_ap_published` clamps it to now. An end time or an expiry may be in the future and keeps
    `parse_ap_timestamp`.
    """

    def test_a_past_date_is_kept(self, app):
        from datetime import datetime
        from app.ap_values import parse_ap_published
        assert parse_ap_published('2020-06-01T12:00:00Z') == datetime(2020, 6, 1, 12, 0, 0)

    def test_a_future_date_is_now(self, app):
        from datetime import timedelta
        from app.models import utcnow
        from app.ap_values import parse_ap_published
        before = utcnow()
        clamped = parse_ap_published('2999-01-01T00:00:00Z')
        assert before <= clamped <= utcnow() + timedelta(seconds=1)

    def test_an_unreadable_date_is_none(self, app):
        from app.ap_values import parse_ap_published
        assert parse_ap_published('not a date') is None
