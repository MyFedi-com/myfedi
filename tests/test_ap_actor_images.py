"""The `icon` and `image` of an actor, in the many shapes peers send: `image_url_from`, and the tasks and
actor_json_to_model that read the two keys through it.

An icon is taken from the last entry of a list and an image from the first. A shape that raised would roll the whole
refresh back, and the refresh is also what picks up a rotated `publicKey`."""
import httpx
import pytest

from app import db
from app.activitypub import util as ap_util
from app.activitypub.util import (image_url_from, refresh_community_profile_task,
                                  refresh_feed_profile_task,
                                  refresh_user_profile_task)
from app.models import Community, Feed, User
from tests.factories import (make_community, make_feed, make_instance, make_user,
                             seed_community_owner)
from tests.app_source import app_trees

PEER = 'peer.example'
A_PNG = 'https://peer.example/media/a.png'
B_PNG = 'https://peer.example/media/b.png'

# (name, value, the url read from the front of a list, the url read from the back)
SHAPES = [
    ('a dict', {'type': 'Image', 'url': A_PNG}, A_PNG, A_PNG),
    ('a dict with no url', {'type': 'Image'}, None, None),
    ('a dict whose url is null', {'url': None}, None, None),
    ('a dict whose url is a number', {'url': 5}, None, None),
    ('a dict whose url is empty', {'url': ''}, None, None),
    ('a one-entry list', [{'url': A_PNG}], A_PNG, A_PNG),
    ('a two-entry list', [{'url': A_PNG}, {'url': B_PNG}], A_PNG, B_PNG),
    ('an empty list', [], None, None),
    ('a list of strings', [A_PNG], A_PNG, A_PNG),
    ('a list of two strings', [A_PNG, B_PNG], A_PNG, B_PNG),
    ('a list of numbers', [5], None, None),
    ('a list of empty dicts', [{}], None, None),
    ('a list whose entry url is a number', [{'url': 5}], None, None),
    ('a list whose entry url is null', [{'url': None}], None, None),
    ('a list whose entry url is empty', [{'url': ''}], None, None),
    ('a list whose other end is usable', [{}, {'url': B_PNG}], None, B_PNG),
    ('a bare string', A_PNG, A_PNG, A_PNG),
    ('an empty string', '', None, None),
    ('a number', 5, None, None),
    ('null', None, None, None),
    ('a nested list', [[{'url': A_PNG}]], None, None),
]


class TestReadingTheUrlOutOfIt:
    """image_url_from reads each shape, from either end of a list, and never raises."""

    @pytest.mark.parametrize('label,value,from_front,_from_back',
                             SHAPES, ids=[shape[0] for shape in SHAPES])
    def test_from_the_front(self, label, value, from_front, _from_back):
        assert image_url_from(value) == from_front

    @pytest.mark.parametrize('label,value,_from_front,from_back',
                             SHAPES, ids=[shape[0] for shape in SHAPES])
    def test_from_the_back(self, label, value, _from_front, from_back):
        assert image_url_from(value, prefer_last=True) == from_back

    def test_the_two_ends_differ_for_a_list(self):
        """The largest icon is conventionally the last entry."""
        value = [{'url': A_PNG}, {'url': B_PNG}]
        assert image_url_from(value) == A_PNG
        assert image_url_from(value, prefer_last=True) == B_PNG

    def test_it_never_raises_whatever_it_is_given(self):
        for _label, value, _front, _back in SHAPES:
            image_url_from(value)
            image_url_from(value, prefer_last=True)
        for value in (object(), (), set(), b'bytes', {'url': ['x']}, [None]):
            assert image_url_from(value) is None
            assert image_url_from(value, prefer_last=True) is None


def _remote_user(name='wakko'):
    instance = seed_community_owner(PEER)
    user = make_user(instance, name)
    user.ap_public_url = f'https://{PEER}/u/{name}'
    user.ap_profile_id = f'https://{PEER}/u/{name}'
    db.session.commit()
    return user


def _person(username='wakko', **fields):
    """`username` is the preferredUsername; a `name=` in `fields` is the display name, which the task stores as the
    title."""
    document = {'type': 'Person', 'id': f'https://{PEER}/u/{username}',
                'preferredUsername': username,
                'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'}}
    document.update(fields)
    return document


def _serve(http_mock, url, document):
    return http_mock.get(url).mock(return_value=httpx.Response(200, json=document))


# Shapes that name no image: a refresh must finish and store nothing.
BROKEN_SHAPES = [
    ('an empty list', []),
    ('a list of numbers', [5]),
    ('a list of empty dicts', [{}]),
    ('a dict with no url', {'type': 'Image'}),
    ('a number', 5),
]

# Bare urls: a refresh must store the image, as actor_json_to_model does.
BARE_STRING_SHAPES = [
    ('a bare string', A_PNG),
    ('a list of strings', [A_PNG]),
]


class TestRefreshingAUser:
    @pytest.mark.parametrize('label,shape', BROKEN_SHAPES,
                             ids=[shape[0] for shape in BROKEN_SHAPES])
    @pytest.mark.parametrize('key', ['icon', 'image'])
    def test_a_document_that_used_to_raise(self, app, db_session, http_mock,
                                           key, label, shape):
        user = _remote_user()
        user.user_name = 'stale'
        db.session.commit()
        _serve(http_mock, user.ap_public_url,
               _person(**{key: shape, 'name': 'Wakko Warner'}))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.title == 'Wakko Warner'
        assert user.avatar_id is None
        assert user.cover_id is None

    @pytest.mark.parametrize('label,shape', BARE_STRING_SHAPES,
                             ids=[shape[0] for shape in BARE_STRING_SHAPES])
    def test_a_bare_url_is_taken_as_the_avatar(self, app, db_session, http_mock,
                                              label, shape):
        user = _remote_user()
        _serve(http_mock, user.ap_public_url, _person(icon=shape))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.avatar.source_url == A_PNG

    def test_the_public_key_is_still_applied(self, app, db_session, http_mock):
        """Without the key the peer's signatures cannot be verified."""
        user = _remote_user()
        user.public_key = 'stale key'
        db.session.commit()
        _serve(http_mock, user.ap_public_url, _person(image=[]))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.public_key == '-----BEGIN PUBLIC KEY-----refreshed'

    def test_an_avatar_is_taken_from_the_last_entry(self, app, db_session,
                                                   http_mock):
        user = _remote_user()
        _serve(http_mock, user.ap_public_url,
               _person(icon=[{'url': A_PNG}, {'url': B_PNG}]))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.avatar.source_url == B_PNG

    def test_a_cover_is_taken_from_the_first(self, app, db_session, http_mock):
        user = _remote_user()
        _serve(http_mock, user.ap_public_url,
               _person(image=[{'url': A_PNG}, {'url': B_PNG}]))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.cover.source_url == A_PNG

    def test_an_avatar_as_a_plain_dict(self, app, db_session, http_mock):
        user = _remote_user()
        _serve(http_mock, user.ap_public_url, _person(icon={'url': A_PNG}))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.avatar.source_url == A_PNG

    def test_a_cover_as_a_plain_dict(self, app, db_session, http_mock):
        user = _remote_user()
        _serve(http_mock, user.ap_public_url, _person(image={'url': A_PNG}))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.cover.source_url == A_PNG


class TestRefreshingACommunity:
    def _remote_community(self, name='memes'):
        seed_community_owner(PEER)
        community = make_community(name)
        community.ap_id = f'{name}@{PEER}'
        community.ap_profile_id = f'https://{PEER}/c/{name}'
        community.ap_public_url = f'https://{PEER}/c/{name}'
        community.ap_followers_url = None
        db.session.commit()
        return community

    def _group(self, name='memes', **fields):
        document = {'type': 'Group', 'id': f'https://{PEER}/c/{name}',
                    'preferredUsername': name, 'name': 'Memes, refreshed',
                    'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'}}
        document.update(fields)
        return document

    @pytest.mark.parametrize('label,shape', BROKEN_SHAPES,
                             ids=[shape[0] for shape in BROKEN_SHAPES])
    @pytest.mark.parametrize('key', ['icon', 'image'])
    def test_a_document_that_used_to_raise(self, app, db_session, http_mock,
                                          key, label, shape):
        community = self._remote_community()
        refresh_community_profile_task(community.id,
                                       self._group(**{key: shape}))
        db.session.refresh(community)
        assert community.title == 'Memes, refreshed'
        assert community.icon_id is None
        assert community.image_id is None

    def test_an_icon_comes_from_the_last_entry(self, app, db_session, http_mock):
        community = self._remote_community()
        refresh_community_profile_task(
            community.id, self._group(icon=[{'url': A_PNG}, {'url': B_PNG}]))
        db.session.refresh(community)
        assert community.icon.source_url == B_PNG

    def test_an_image_comes_from_the_first(self, app, db_session, http_mock):
        community = self._remote_community()
        refresh_community_profile_task(
            community.id, self._group(image=[{'url': A_PNG}, {'url': B_PNG}]))
        db.session.refresh(community)
        assert community.image.source_url == A_PNG


class TestRefreshingAFeed:
    def _remote_feed(self, name='news'):
        instance = seed_community_owner(PEER)
        feed = make_feed(instance, name)
        feed.ap_public_url = f'https://{PEER}/f/{name}'
        feed.ap_profile_id = f'https://{PEER}/f/{name}'
        feed.ap_followers_url = None
        db.session.commit()
        return feed

    def _feed_document(self, name='news', **fields):
        document = {'type': 'Feed', 'id': f'https://{PEER}/f/{name}',
                    'preferredUsername': name, 'name': 'News, refreshed',
                    'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'}}
        document.update(fields)
        return document

    @pytest.mark.parametrize('label,shape', BROKEN_SHAPES,
                             ids=[shape[0] for shape in BROKEN_SHAPES])
    @pytest.mark.parametrize('key', ['icon', 'image'])
    def test_a_document_that_used_to_raise(self, app, db_session, http_mock,
                                          key, label, shape):
        feed = self._remote_feed()
        _serve(http_mock, feed.ap_public_url,
               self._feed_document(**{key: shape}))

        refresh_feed_profile_task(feed.id)

        db.session.refresh(feed)
        assert feed.title == 'News, refreshed'
        assert feed.icon_id is None
        assert feed.image_id is None

    def test_an_icon_comes_from_the_last_entry(self, app, db_session, http_mock):
        feed = self._remote_feed()
        _serve(http_mock, feed.ap_public_url,
               self._feed_document(icon=[{'url': A_PNG}, {'url': B_PNG}]))

        refresh_feed_profile_task(feed.id)

        db.session.refresh(feed)
        assert feed.icon.source_url == B_PNG

    def test_an_image_comes_from_the_first(self, app, db_session, http_mock):
        feed = self._remote_feed()
        _serve(http_mock, feed.ap_public_url,
               self._feed_document(image=[{'url': A_PNG}, {'url': B_PNG}]))

        refresh_feed_profile_task(feed.id)

        db.session.refresh(feed)
        assert feed.image.source_url == A_PNG


class TestTheHandReadingIsGone:
    def test_no_code_indexes_into_an_icon_or_image_by_hand(self):
        """Every reader of an actor's icon or image must go through image_url_from. Scans the parsed app/, so prose that
        quotes the pattern is not counted."""
        offenders = [f'{path}:{number}' for path, _source, tree in app_trees() for number in self.by_hand(tree)]
        assert offenders == []

    def by_hand(self, tree):
        """The line of every `x['icon'][...]` or `x['image'][...]` whose index is a number, in a parsed module."""
        import ast

        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Subscript) or not isinstance(node.value, ast.Subscript):
                continue
            key = node.value.slice
            if not isinstance(key, ast.Constant) or key.value not in ('icon', 'image'):
                continue
            try:
                index = ast.literal_eval(node.slice)
            except ValueError:
                continue
            if isinstance(index, int):
                found.append(node.lineno)
        return found

    @pytest.mark.parametrize('line, lines', [
        ("url = actor['icon'][-1]['url']", [1]),
        ("url = actor['image'][0]", [1]),
        ("url = actor['image']['url']", []),
        ("'actor[\"icon\"][-1]'", []),
    ])
    def test_the_scan_sees_an_index_and_not_prose(self, line, lines):
        """A scan that finds nothing anywhere would pass the test above as well."""
        import ast

        assert self.by_hand(ast.parse(line)) == lines


class TestAnActorBecomingARowForTheFirstTime:
    """actor_json_to_model reads the same two keys when an actor is first seen."""

    def test_a_new_user_takes_its_avatar_from_the_last_entry(self, app, db_session):
        from app.activitypub.util import actor_json_to_model
        from tests.factories import peer_actor_json

        make_instance(PEER)
        document = peer_actor_json(name='alice', server=PEER,
                                   fields={'icon': [{'url': A_PNG}, {'url': B_PNG}]})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.avatar.source_url == B_PNG

    def test_a_new_user_takes_its_cover_from_the_first(self, app, db_session):
        from app.activitypub.util import actor_json_to_model
        from tests.factories import peer_actor_json

        make_instance(PEER)
        document = peer_actor_json(name='alice', server=PEER,
                                   fields={'image': [{'url': A_PNG}, {'url': B_PNG}]})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.cover.source_url == A_PNG

    @pytest.mark.parametrize('label,shape', BROKEN_SHAPES,
                             ids=[shape[0] for shape in BROKEN_SHAPES])
    @pytest.mark.parametrize('key', ['icon', 'image'])
    def test_a_document_that_used_to_raise(self, app, db_session, key, label, shape):
        """A peer reaches this path just by being mentioned for the first time."""
        from app.activitypub.util import actor_json_to_model
        from tests.factories import peer_actor_json

        make_instance(PEER)
        document = peer_actor_json(name='alice', server=PEER,
                                   fields={key: shape})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user is not None
        assert user.avatar_id is None
        assert user.cover_id is None
