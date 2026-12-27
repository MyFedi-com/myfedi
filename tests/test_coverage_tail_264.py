"""`refresh_user_profile_task` when the fetch or the update fails and when an image changes, and how it stores a bio and
a title; and the Announce (`post_to_activity`) and Page (`post_to_page`) an outbox publishes. More of reading the
Person document is covered in tests/test_ap_refresh_profiles.py.
"""
from unittest.mock import patch

import httpx
import pytest

from app import db
from app.activitypub import util as ap_util
from app.activitypub.util import post_to_activity, post_to_page, refresh_user_profile_task
from app.models import File, Language, User, utcnow
from tests.factories import (make_community, make_post, make_user, seed_community_owner,
                             seed_signing_site)
from tests.app_source import app_trees

PEER = 'peer.example'


@pytest.fixture
def remote_user(db_session):
    """A remote account on an online instance, ready to refresh. The Site row holds the keys the signed fallback request
    needs.
    """
    seed_signing_site()
    instance = seed_community_owner(PEER)
    user = make_user(instance, 'wakko')
    user.ap_public_url = f'https://{PEER}/u/wakko'
    user.ap_profile_id = f'https://{PEER}/u/wakko'
    db.session.commit()
    return user


def person_document(**fields):
    """The peer's Person document, with only the keys the task always reads. `fields` adds to it."""
    document = {
        'type': 'Person',
        'id': f'https://{PEER}/u/wakko',
        'preferredUsername': 'wakko',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
    }
    document.update(fields)
    return document


def answered_with(*responses):
    """Script the task's fetches, one response or exception each. `get_request` is patched, not the transport, because
    it turns every transport failure into the `httpx.HTTPError` the task handles.
    """
    return patch.object(ap_util, 'get_request', side_effect=list(responses))


def a_document(**fields):
    return httpx.Response(200, json=person_document(**fields))


@pytest.fixture(autouse=True)
def no_sleeping():
    """Record any sleep in the task, which must not park a worker."""
    with patch.object(ap_util.time, 'sleep') as sleeping:
        yield sleeping


class TestWhenTheFirstFetchFails:
    """`refresh_user_profile_task` when the peer does not answer."""

    def test_one_failure_leaves_the_profile_alone(self, remote_user, no_sleeping):
        """The task returns instead of raising, and does not fetch again: `get_request` has already retried."""
        remote_user.public_key = '-----BEGIN PUBLIC KEY-----the one we hold'
        remote_user.ap_fetched_at = None
        db.session.commit()

        with answered_with(httpx.HTTPError('first attempt timed out'),
                           a_document()) as fetching:
            refresh_user_profile_task(remote_user.id)

        assert fetching.call_count == 1
        assert not no_sleeping.called
        db.session.expire_all()
        refreshed = db.session.get(User, remote_user.id)
        assert refreshed.public_key == '-----BEGIN PUBLIC KEY-----the one we hold'
        assert refreshed.ap_fetched_at is None

    def test_a_peer_whose_instance_is_offline_is_not_fetched_at_all(self, remote_user):
        remote_user.instance.gone_forever = True
        db.session.commit()

        with answered_with(a_document()) as fetching:
            refresh_user_profile_task(remote_user.id)

        assert fetching.call_count == 0


class TestWhenSomethingRaisesMidRefresh:
    """A failure inside `refresh_user_profile_task`."""

    def test_the_session_is_rolled_back_and_the_error_re_raised(self, remote_user):
        """A half-applied profile must not be saved, and Celery must see the failure."""
        remote_user.title = 'the title we hold'
        db.session.commit()

        with answered_with(a_document(name='A new title', summary='a bio')), \
                patch.object(ap_util, 'allowlist_html',
                             side_effect=RuntimeError('rendering blew up')):
            with pytest.raises(RuntimeError, match='rendering blew up'):
                refresh_user_profile_task(remote_user.id)

        db.session.expire_all()
        assert db.session.get(User, remote_user.id).title == 'the title we hold'


class TestTheBioAsThePeerSentIt:
    """How a remote account's summary and title are stored."""

    def test_a_summary_with_no_markup_is_wrapped_in_a_paragraph(self, remote_user):
        """PeerTube sends plain text."""
        with answered_with(a_document(summary='just some plain text')):
            refresh_user_profile_task(remote_user.id)

        db.session.expire_all()
        refreshed = db.session.get(User, remote_user.id)
        assert refreshed.about_html == '<p>just some plain text</p>'
        assert refreshed.about == 'just some plain text'

    def test_a_summary_that_is_already_markup_is_left_as_it_is(self, remote_user):
        """Wrapping it again would nest one paragraph in another."""
        with answered_with(a_document(summary='<p>already a paragraph</p>')):
            refresh_user_profile_task(remote_user.id)

        db.session.expire_all()
        assert db.session.get(User, remote_user.id).about_html == \
            '<p>already a paragraph</p>'

    def test_a_deleted_title_is_stored_as_empty(self, remote_user):
        """Lemmy publishes `[deleted]` as the name of a deleted account, which would otherwise be shown as somebody's
        name.
        """
        with answered_with(a_document(name=' [DELETED] ')):
            refresh_user_profile_task(remote_user.id)

        db.session.expire_all()
        assert db.session.get(User, remote_user.id).title == ''

    def test_an_ordinary_title_survives(self, remote_user):
        with answered_with(a_document(name='Wakko Warner')):
            refresh_user_profile_task(remote_user.id)

        db.session.expire_all()
        assert db.session.get(User, remote_user.id).title == 'Wakko Warner'


class TestWhatHappensToTheOldImage:
    """If the old file were not deleted, each changed avatar would leave bytes on disk that no row names."""

    def _with_avatar(self, user, url):
        avatar = File(source_url=url, file_path='app/static/media/users/ab/cd/old-avatar.png')
        db.session.add(avatar)
        user.avatar = avatar
        db.session.commit()
        return avatar

    def _with_cover(self, user, url):
        cover = File(source_url=url, file_path='app/static/media/users/ab/cd/old-cover.png')
        db.session.add(cover)
        user.cover = cover
        db.session.commit()
        return cover

    def test_a_changed_avatar_deletes_the_bytes_it_replaces(self, remote_user):
        old = self._with_avatar(remote_user, f'https://{PEER}/avatars/one.png')
        old_id = old.id
        deleted = []

        with patch.object(File, 'delete_from_disk',
                          side_effect=lambda self=None: deleted.append('called')), \
                answered_with(a_document(icon={'type': 'Image',
                                               'url': f'https://{PEER}/avatars/two.png'})):
            refresh_user_profile_task(remote_user.id)

        assert deleted != []
        db.session.expire_all()
        refreshed = db.session.get(User, remote_user.id)
        assert refreshed.avatar_id != old_id
        assert db.session.get(File, refreshed.avatar_id).source_url == \
            f'https://{PEER}/avatars/two.png'

    def test_an_unchanged_avatar_is_neither_deleted_nor_replaced(self, remote_user):
        """The same url must not be downloaded again on every refresh."""
        old = self._with_avatar(remote_user, f'https://{PEER}/avatars/one.png')
        old_id = old.id
        deleted = []

        with patch.object(File, 'delete_from_disk',
                          side_effect=lambda self=None: deleted.append('called')), \
                answered_with(a_document(icon={'type': 'Image',
                                               'url': f'https://{PEER}/avatars/one.png'})):
            refresh_user_profile_task(remote_user.id)

        assert deleted == []
        db.session.expire_all()
        assert db.session.get(User, remote_user.id).avatar_id == old_id

    def test_a_changed_cover_deletes_the_bytes_it_replaces(self, remote_user):
        """A separate copy of the avatar code."""
        old = self._with_cover(remote_user, f'https://{PEER}/covers/one.png')
        old_id = old.id
        deleted = []

        with patch.object(File, 'delete_from_disk',
                          side_effect=lambda self=None: deleted.append('called')), \
                answered_with(a_document(image={'type': 'Image',
                                                'url': f'https://{PEER}/covers/two.png'})):
            refresh_user_profile_task(remote_user.id)

        assert deleted != []
        db.session.expire_all()
        assert db.session.get(User, remote_user.id).cover_id != old_id

    def test_an_actor_with_no_avatar_yet_just_gets_one(self, remote_user):
        deleted = []

        with patch.object(File, 'delete_from_disk',
                          side_effect=lambda self=None: deleted.append('called')), \
                answered_with(a_document(icon={'type': 'Image',
                                               'url': f'https://{PEER}/avatars/first.png'})):
            refresh_user_profile_task(remote_user.id)

        assert deleted == []
        db.session.expire_all()
        refreshed = db.session.get(User, remote_user.id)
        assert refreshed.avatar_id is not None


class TestNothingShellsOutToOpensslForAKey:
    """Keys are generated in the process and stored in the database. A key written to the working directory would lie
    beside the code and the static files.
    """

    def test_no_module_under_app_shells_out_to_openssl(self):
        import ast
        import pathlib

        offenders = []
        for path, _source, tree in app_trees():
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = ast.unparse(node.func)
                if name not in ('os.system', 'subprocess.run', 'subprocess.call',
                                'subprocess.Popen', 'subprocess.check_output'):
                    continue
                rendered = ast.unparse(node)
                if 'openssl' in rendered:
                    offenders.append(f'{path}:{node.lineno}: {rendered[:60]}')
        assert offenders == [], f'openssl shelled out: {offenders}'

    def test_the_dead_public_key_helper_is_gone(self):
        """`app/activitypub/util.py` once had an unused `public_key()` that ran openssl and wrote the keys to files."""
        import app.activitypub.util as util

        assert not hasattr(util, 'public_key')


class TestTheAnnounceACommunityPublishes:
    """What `/c/<name>/outbox` returns for each post. Other tests replace this function, so its shape is checked here:
    peers read who posted, and on whose authority.
    """

    @pytest.fixture
    def a_post(self, db_session):
        seed_signing_site()
        instance = seed_community_owner(PEER)
        author = make_user(instance, 'poster')
        community = make_community('announceland')
        db.session.commit()
        post = make_post(community, author, ap_id=f'https://{PEER}/post/1')
        db.session.commit()
        return post

    def test_the_envelope_is_an_announce_from_the_community(self, a_post):
        """The community is the actor of the Announce and the author is the actor of the Create inside it. Swapped, the
        community would claim to have written the post.
        """
        activity = post_to_activity(a_post, a_post.community)

        assert activity['type'] == 'Announce'
        assert activity['actor'] == a_post.community.public_url()
        assert activity['object']['type'] == 'Create'
        assert activity['object']['actor'] == a_post.author.public_url()

    def test_both_layers_are_addressed_to_the_public_collection(self, a_post):
        public = 'https://www.w3.org/ns/activitystreams#Public'
        activity = post_to_activity(a_post, a_post.community)

        assert activity['to'] == [public]
        assert activity['object']['to'] == [public]
        assert activity['cc'] == [f'{a_post.community.public_url()}/followers']
        assert activity['object']['cc'] == [a_post.community.public_url()]

    def test_the_post_itself_is_the_inner_object(self, a_post):
        activity = post_to_activity(a_post, a_post.community)

        assert activity['object']['object'] == post_to_page(a_post)
        assert activity['object']['object']['id'] == a_post.ap_id

    def test_a_remote_posts_own_ids_are_reused(self, a_post):
        """New ids would make this copy a different activity from everybody else's."""
        a_post.ap_create_id = f'https://{PEER}/activities/create/1'
        a_post.ap_announce_id = f'https://{PEER}/activities/announce/1'
        db.session.commit()

        activity = post_to_activity(a_post, a_post.community)

        assert activity['id'] == f'https://{PEER}/activities/announce/1'
        assert activity['object']['id'] == f'https://{PEER}/activities/create/1'

    def test_a_local_post_gets_ids_on_this_instance(self, a_post):
        """Peers dereference these ids, so they must be on this instance."""
        a_post.ap_create_id = None
        a_post.ap_announce_id = None
        db.session.commit()
        server_url = ap_util.current_app.config['SERVER_URL']

        activity = post_to_activity(a_post, a_post.community)

        assert activity['id'].startswith(f'{server_url}/activities/announce/')
        assert activity['object']['id'].startswith(f'{server_url}/activities/create/')

    def test_two_calls_for_a_local_post_do_not_agree(self, a_post):
        """The ids are random and not stored, so a peer sees the same post announced twice as two activities."""
        a_post.ap_create_id = None
        a_post.ap_announce_id = None
        db.session.commit()

        first = post_to_activity(a_post, a_post.community)
        second = post_to_activity(a_post, a_post.community)

        assert first['id'] != second['id']


class TestWhatThePagePublishesAboutItself:
    """Optional fields of `post_to_page`."""

    @pytest.fixture
    def a_post(self, db_session):
        seed_signing_site()
        instance = seed_community_owner(PEER)
        author = make_user(instance, 'poster')
        community = make_community('pageland')
        db.session.commit()
        post = make_post(community, author, ap_id=f'https://{PEER}/post/2')
        db.session.commit()
        return post

    def test_a_language_adds_a_content_map(self, a_post):
        """`contentMap` tells a peer the language of the body."""
        language = Language(code='en', name='English')
        db.session.add(language)
        db.session.commit()
        a_post.language_id = language.id
        db.session.commit()

        page = post_to_page(a_post)
        assert page['contentMap'] == {a_post.language_code(): page['content']}

    def test_no_language_publishes_no_content_map(self, a_post):
        a_post.language_id = None
        db.session.commit()

        assert 'contentMap' not in post_to_page(a_post)

    def test_an_edited_post_publishes_its_edit_time(self, a_post):
        """`updated` tells a peer to replace the copy it holds."""
        edited = utcnow()
        a_post.edited_at = edited
        db.session.commit()

        page = post_to_page(a_post)

        assert page['updated'] == ap_util.ap_datetime(edited)

    def test_an_unedited_post_publishes_no_edit_time(self, a_post):
        assert a_post.edited_at is None
        assert 'updated' not in post_to_page(a_post)
