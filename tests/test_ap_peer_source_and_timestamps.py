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
    def test_an_unreadable_published_is_none(self, app, published):
        """What lets the constructors write `parse_ap_timestamp(...) or utcnow()`; their fallback is tested in
        TestTheThreeConstructorsThemselves."""
        from app.ap_values import parse_ap_timestamp

        assert parse_ap_timestamp(published) is None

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


def outside_the_parsers(tree, parsers=('parse_ap_timestamp', 'parse_ap_published')):
    """The nodes of a tree in source order, without those inside a call to one of `parsers`: what a scan for a
    peer's timestamp must look at. It reads the tree, not the text, so a comment or docstring quoting a forbidden
    pattern is never counted and a string key is.
    """
    import ast

    nodes = [tree]
    while nodes:
        node = nodes.pop()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in parsers:
            continue
        yield node
        nodes.extend(reversed(list(ast.iter_child_nodes(node))))


def key_read(node):
    """(the object read, the key) for `x['key']` being read or `x.get('key', ...)`, else (None, None)."""
    import ast

    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and isinstance(node.slice, ast.Constant):
        return node.value, node.slice.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get' \
            and node.args and isinstance(node.args[0], ast.Constant):
        return node.func.value, node.args[0].value
    return None, None


def root_name(node):
    """The variable a chain of subscripts and attributes starts from, or None."""
    import ast

    while isinstance(node, (ast.Subscript, ast.Attribute)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


class TestNoPeerStringReachesADateTimeColumnUnparsed:
    """A scan of app/ for a peer's timestamp read outside a call to `parse_ap_timestamp` or `parse_ap_published`."""

    TIMESTAMP_KEYS = ('published', 'updated', 'endTime', 'startTime')
    SOURCES = ('activity_json', 'request_json', 'post_data', 'reply_data', 'event_json', 'document')

    def unparsed(self, tree):
        """(line number, key) of every such read in a tree."""
        found = []
        for node in outside_the_parsers(tree):
            read_from, key = key_read(node)
            if key in self.TIMESTAMP_KEYS and root_name(read_from) in self.SOURCES:
                found.append((node.lineno, key))
        return found

    def test_nothing_assigns_a_peer_timestamp_without_parsing_it(self):
        """The four known reads are listed by their text, so any other fails. The two edits parse with
        `datetime.fromisoformat` and catch what it refuses. The two Blocklist columns take the peer's string raw,
        which is a defect of `actor_json_to_model`: take them off this list when it is mended.
        """
        offenders = sorted((path.name, source.splitlines()[number - 1].strip())
                           for path, source, tree in app_trees() for number, _key in self.unparsed(tree))
        assert offenders == [
            ('util.py', "created_at=activity_json['published'] if 'published' in activity_json else utcnow(),"),
            ('util.py', "last_edit=activity_json['updated'] if 'updated' in activity_json else utcnow(),"),
            ('util.py', "post.ap_updated = datetime.fromisoformat(request_json['object']['updated']) "
                        "if 'updated' in request_json['object'] else utcnow()"),
            ('util.py', "reply.ap_updated = datetime.fromisoformat(request_json['object']['updated']) "
                        "if 'updated' in request_json['object'] else utcnow()"),
        ]

    @pytest.mark.parametrize('line, found', [
        ("created = activity_json['published']", ['published']),
        ("created = request_json['object'].get('updated')", ['updated']),
        ("created = parse_ap_timestamp(activity_json['published'])", []),
        ("created = 'published' in activity_json", []),
        ("activity_json['published'] = now", []),
        ("'activity_json[\"published\"]'", []),
    ])
    def test_the_scan_sees_a_read_and_not_prose(self, line, found):
        """A scan that finds nothing anywhere would pass the test above as well."""
        import ast

        assert [key for _number, key in self.unparsed(ast.parse(line))] == found


class TestNoPeerSourceIsSubscriptedDirectly:
    """The same kind of scan for a value read out of `[...]['source']`, which `markdown_source` is for. Writing into
    our own outgoing document (`comment_model_to_json`) is not a read."""

    def test_nothing_reads_a_source_content_by_subscript(self):
        """The Blocklist branch of `actor_json_to_model` is the one known offender, a defect: a peer's `source` that is
        not an object raises there. Take it off this list when it is mended."""
        import ast

        offenders = []
        for path, source, tree in app_trees():
            for node in ast.walk(tree):
                read_from, _key = key_read(node)
                if isinstance(read_from, ast.Subscript) and key_read(read_from)[1] == 'source':
                    offenders.append((path.name, source.splitlines()[node.lineno - 1].strip()))
        assert sorted(offenders) == [
            ('util.py', "blocklist.description = activity_json['source']['content']"),
            ('util.py', "if 'source' in activity_json and activity_json['source'].get('mediaType') == 'text/markdown':"),
        ]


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
                                           5, [], {}, None, True])
    def test_an_actor_whose_published_is_unreadable_is_still_created(
            self, peer, http_mock, published):
        """Dated from now."""
        from app.activitypub.util import actor_json_to_model
        from app.models import utcnow

        document = self.person()
        document['published'] = published
        before = utcnow()

        user = actor_json_to_model(document, 'alice', self.PEER)

        assert isinstance(user, User)
        assert before <= user.created <= utcnow()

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
        """The unreadable one is now, without touching the other. `last_active` is NOT NULL and orders every listing."""
        from app.activitypub.util import actor_json_to_model
        from app.models import utcnow

        before = utcnow()
        community = actor_json_to_model(self.group(published=published,
                                                   updated=updated),
                                        'memes', self.PEER)

        assert isinstance(community, Community)
        for sent, stored in ((published, community.created_at), (updated, community.last_active)):
            if sent == '2024-01-01T00:00:00Z':
                assert stored == datetime(2024, 1, 1, 0, 0)
            else:
                assert before <= stored <= utcnow()

    @pytest.mark.parametrize('published, updated', [
        ('not a date', '2024-01-01T00:00:00Z'),
        ('2024-01-01T00:00:00Z', 'not a date'),
    ])
    def test_a_feed_survives_either_timestamp_being_unreadable(self, peer, http_mock, published, updated):
        """As for a community."""
        from app.activitypub.util import actor_json_to_model
        from app.models import utcnow
        from app.models import Instance
        from tests.factories import make_user, peer_actor_json

        owner = make_user(Instance.query.filter_by(domain=self.PEER).one(), 'alice')
        owner.ap_profile_id = f'https://{self.PEER}/u/alice'
        owner.ap_fetched_at = utcnow()
        db.session.commit()
        document = peer_actor_json('Feed', name='newsfeed', server=self.PEER, fields={
            'attributedTo': f'https://{self.PEER}/f/newsfeed/moderators', 'published': published, 'updated': updated})
        http_mock.get(document['attributedTo']).respond(200, json={'orderedItems': [owner.ap_profile_id]})
        http_mock.get(document['following']).respond(200, json={'type': 'Collection', 'items': []})
        before = utcnow()

        feed = actor_json_to_model(document, 'newsfeed', self.PEER)

        assert isinstance(feed, Feed)
        for sent, stored in ((published, feed.created_at), (updated, feed.last_edit)):
            if sent == '2024-01-01T00:00:00Z':
                assert stored == datetime(2024, 1, 1, 0, 0)
            else:
                assert before <= stored <= utcnow()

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
