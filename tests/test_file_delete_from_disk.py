"""Deleting a File, and which local files, bucket objects and CDN copies may go with it (`File.delete_from_disk` and
`File.local_path_for_url` in app/models.py, `s3_key_from_url` in app/media_paths.py).

`file_path` and `thumbnail_path` are copies this server wrote. `source_url` says where the image came from, and a peer
chooses it for anything federated in, so it may take a file or object of ours with it only when our own upload code
wrote that file. Most names used here have 12 characters or more before the extension, as a shorter one is never looked
up nor removed.
"""
import os

import pytest
from flask import current_app, g
from sqlalchemy import text

from app import db
from app.models import File, Site, _records_naming, s3_object_is_referenced_elsewhere
from app.media_paths import s3_key_from_url
from app.shared.upload import process_file_delete
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_site, make_user


@pytest.fixture
def env(app, api_baseline, tmp_path):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, tmp_path=tmp_path,
                           server_url=current_app.config['SERVER_URL'],
                           server_name=current_app.config['SERVER_NAME'],
                           baseline=api_baseline)


def a_file(**columns):
    file = File(**columns)
    db.session.add(file)
    db.session.commit()
    return file


def gone(file, **kwargs):
    """A File deleted as its callers delete one: its files, then its row."""
    file.delete_from_disk(purge_cdn=False, **kwargs)
    db.session.delete(file)
    db.session.commit()


def an_upload(name, **columns):
    """The record our upload code makes of a file it wrote: named by its URL, with the name it gave the file."""
    return a_file(source_url=f"{current_app.config['SERVER_URL']}/static/media/{name}", file_name=name, **columns)


def a_media_file(name='probe.png', directory='app/static/media'):
    """A real file where this instance keeps its media, cleaned up by the caller."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, 'wb') as handle:
        handle.write(b'not really a png')
    return path


class TestWhatAUrlIsAllowedToName:
    """`local_path_for_url` alone: the only defence between a peer's URL and a local path."""

    def test_a_url_on_this_server(self, env):
        path = File().local_path_for_url(
            f'{env.server_url}/static/media/probe_longname.png')
        assert path == os.path.realpath('app/static/media/probe_longname.png')

    def test_a_url_on_another_server(self, env):
        assert File().local_path_for_url(
            'https://peer.test/static/media/probe_longname.png') is None

    def test_a_host_that_merely_contains_this_one(self, env):
        assert File().local_path_for_url(
            f'https://evil.test/{env.server_name}/probe.png') is None

    def test_this_host_as_a_subdomain_of_another(self, env):
        assert File().local_path_for_url(
            f'https://{env.server_name}.evil.test/probe.png') is None

    def test_this_host_in_the_query_string(self, env):
        assert File().local_path_for_url(
            f'https://peer.test/probe.png?from={env.server_name}') is None

    def test_this_host_in_the_userinfo(self, env):
        """In `https://user@host/` the host is what follows the @."""
        assert File().local_path_for_url(
            f'https://{env.server_name}@evil.test/probe.png') is None

    @pytest.mark.parametrize('path', [
        '/../../tmp/target',
        '/static/media/../../../tmp/target',
        '/static/../../etc/passwd',
        '/..%2f..%2ftmp%2ftarget',
        '/%2e%2e/%2e%2e/tmp/target',
        '/static/media/%2e%2e%2f%2e%2e%2f%2e%2e%2ftmp%2ftarget',
    ])
    def test_a_path_that_climbs_out_of_app(self, env, path):
        """The path is unquoted before it is resolved, so the encoded spellings are the same climb."""
        assert File().local_path_for_url(f'{env.server_url}{path}') is None

    def test_a_sibling_directory_whose_name_starts_with_app(self, env):
        """A containment check without the trailing separator would take these."""
        assert File().local_path_for_url(
            f'{env.server_url}/../appendix/probe.png') is None
        assert File().local_path_for_url(
            f'{env.server_url}/../app.evil/probe.png') is None

    def test_the_app_directory_itself_is_not_a_file(self, env):
        assert File().local_path_for_url(f'{env.server_url}/../app') is None

    @pytest.mark.parametrize('path', [
        '/models.py',
        '/static/../models.py',
        '/static/media/../../models.py',
        '/static/media/%2e%2e/%2e%2e/models.py',
        '/static/media/..%2f..%2fmodels.py',
        '/static/js/piefed.js',
        '/static/media',
        '/static/mediaevil/probe.png',
    ])
    def test_a_path_inside_app_but_outside_the_media_folders(self, env, path):
        """Otherwise a peer could name a post's image `https://<our host>/models.py` and have our code deleted with the
        post.
        """
        assert File().local_path_for_url(f'{env.server_url}{path}') is None

    def test_a_path_that_stays_inside_app(self, env):
        assert File().local_path_for_url(
            f'{env.server_url}/static/media/ab/cd/probe.png') == \
            os.path.realpath('app/static/media/ab/cd/probe.png')

    def test_a_path_that_climbs_and_comes_back(self, env):
        """What counts is where the path lands, not whether it has a `..` in it."""
        assert File().local_path_for_url(
            f'{env.server_url}/static/../static/media/probe_longname.png') == \
            os.path.realpath('app/static/media/probe_longname.png')

    def test_no_path_at_all(self, env):
        assert File().local_path_for_url(env.server_url) is None
        assert File().local_path_for_url(f'{env.server_url}/') is None

    def test_something_that_is_not_a_url(self, env):
        assert File().local_path_for_url('probe.png') is None
        assert File().local_path_for_url('') is None

    def test_the_server_name_with_its_scheme_missing(self, env):
        """`urlparse` finds no host in it."""
        assert File().local_path_for_url(f'{env.server_name}/probe.png') is None


class TestDeletingTheFileItself:
    """Which local files go with a File."""
    def test_a_local_file_path_is_unlinked(self, env):
        path = a_media_file('probe_longname_local.png')
        file = a_file(file_path=path, file_name='probe_longname_local.png')  # our upload's record
        file.delete_from_disk(purge_cdn=False)
        assert not os.path.exists(path)

    def test_a_thumbnail_is_unlinked_too(self, env):
        path = a_media_file('probe_longname_thumb.png')
        file = a_file(thumbnail_path=path, file_name='probe_longname_thumb.png')
        file.delete_from_disk(purge_cdn=False)
        assert not os.path.exists(path)

    def test_both_at_once(self, env):
        first = a_media_file('probe_longname_both_1.png')
        second = a_media_file('probe_longname_both_2.png')
        file = a_file(file_path=first, thumbnail_path=second, file_name='probe_longname_both_1.png')
        file.delete_from_disk(purge_cdn=False)
        assert not os.path.exists(first)
        assert not os.path.exists(second)

    def test_a_file_that_is_already_gone(self, env, monkeypatch):
        unlinked = []
        monkeypatch.setattr(os, 'unlink', unlinked.append)
        file = a_file(file_path='app/static/media/probe_longname_absent.png')
        file.delete_from_disk(purge_cdn=False)
        assert unlinked == []

    def test_a_source_url_of_ours_is_unlinked(self, env):
        path = a_media_file('probe_longname_source.png')
        an_upload('probe_longname_source.png').delete_from_disk(purge_cdn=False)
        assert not os.path.exists(path)

    def test_a_source_url_pointing_outside_app_deletes_nothing(self, env):
        target = env.tmp_path / 'target'
        target.write_text('do not delete me')
        relative = os.path.relpath(str(target), os.path.realpath('app'))
        file = a_file(source_url=f'{env.server_url}/{relative}')
        file.delete_from_disk(purge_cdn=False)
        assert target.exists()

    def test_a_source_url_naming_application_code_deletes_nothing(self, env):
        target = os.path.join('app', 'probe_longname_not_media.py')
        with open(target, 'w') as handle:
            handle.write('# do not delete me')
        try:
            for url in (f'{env.server_url}/probe_longname_not_media.py',
                        f'{env.server_url}/static/media/../../probe_longname_not_media.py',
                        f'{env.server_url}/static/media/%2e%2e/%2e%2e/probe_longname_not_media.py'):
                a_file(source_url=url).delete_from_disk(purge_cdn=False)
                assert os.path.exists(target), url
        finally:
            os.unlink(target)

    def test_a_source_url_on_a_peer_deletes_nothing(self, env):
        path = a_media_file('probe_longname_peer.png')
        try:
            file = a_file(source_url='https://peer.test/static/media/probe_longname_peer.png')
            file.delete_from_disk(purge_cdn=False)
            assert os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_a_source_url_that_is_not_http_is_left_alone(self, env):
        path = a_media_file('probe_longname_bare.png')
        try:
            file = a_file(source_url='app/static/media/probe_longname_bare.png')
            file.delete_from_disk(purge_cdn=False)
            assert os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_a_file_with_nothing_set_at_all(self, env, monkeypatch):
        unlinked, purged = [], []
        monkeypatch.setattr(os, 'unlink', unlinked.append)
        monkeypatch.setattr('app.models.flush_cdn_cache', purged.append)
        a_file().delete_from_disk()
        assert (unlinked, purged) == ([], [])


class TestWhatIsPurgedFromTheCdn:
    """Which URLs are sent to the CDN to be dropped."""
    def purged(self, env, monkeypatch, file):
        seen = []
        monkeypatch.setattr('app.models.flush_cdn_cache',
                            lambda urls: seen.append(urls))
        file.delete_from_disk()
        return seen[0] if seen else []

    def test_a_local_file_is_purged_by_its_url(self, env, monkeypatch):
        path = a_media_file('probe_longname_purge.png')
        file = a_file(file_path=path, file_name='probe_longname_purge.png')
        assert self.purged(env, monkeypatch, file) == \
            [f'{env.server_url}/static/media/probe_longname_purge.png']

    def test_a_source_url_of_ours_is_purged(self, env, monkeypatch):
        a_media_file('probe_longname_purge_src.png')
        url = f'{env.server_url}/static/media/probe_longname_purge_src.png'
        assert self.purged(env, monkeypatch, an_upload('probe_longname_purge_src.png')) == [url]

    def test_a_peer_s_url_is_not_purged(self, env, monkeypatch):
        file = a_file(source_url='https://peer.test/media/probe_longname.png')
        assert self.purged(env, monkeypatch, file) == []

    def test_a_traversing_url_is_not_purged_either(self, env, monkeypatch):
        file = a_file(source_url=f'{env.server_url}/../../tmp/target')
        assert self.purged(env, monkeypatch, file) == []

    def test_nothing_is_purged_when_the_caller_says_not_to(self, env, monkeypatch):
        path = a_media_file('probe_longname_nopurge.png')
        file = a_file(file_path=path, file_name='probe_longname_nopurge.png')
        seen = []
        monkeypatch.setattr('app.models.flush_cdn_cache',
                            lambda urls: seen.append(urls))
        file.delete_from_disk(purge_cdn=False)
        assert seen == []


class TestFilesKeptInS3:
    """With S3 storage, a File's objects are handed to the delete task by key."""
    @pytest.fixture(autouse=True)
    def in_s3(self, monkeypatch):
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
        monkeypatch.setattr('app.models._store_files_in_s3', lambda: True)

    def deleted_keys(self, monkeypatch, file):
        seen = []
        monkeypatch.setattr(
            'app.shared.tasks.s3.delete_from_s3',
            type('_Task', (), {'delay': staticmethod(lambda keys: seen.append(keys)),
                               '__call__': staticmethod(lambda keys: seen.append(keys))})())
        monkeypatch.setattr('app.models.flush_cdn_cache', lambda urls: None)
        file.delete_from_disk()
        return seen[0] if seen else []

    def test_an_s3_file_is_handed_to_the_task(self, env, monkeypatch):
        file = a_file(file_path='https://cdn.example/media/probe_longname.png',
                      file_name='probe_longname.png')   # our upload's record
        assert self.deleted_keys(monkeypatch, file) == ['media/probe_longname.png']

    def test_the_thumbnail_and_the_source_go_too(self, env, monkeypatch):
        file = a_file(file_path='https://cdn.example/media/aaaaaaaaaaaa.png',
                      thumbnail_path='https://cdn.example/media/bbbbbbbbbbbb.png',
                      source_url='https://cdn.example/media/cccccccccccc.png', file_name='cccccccccccc.png')
        assert self.deleted_keys(monkeypatch, file) == \
            ['media/aaaaaaaaaaaa.png', 'media/bbbbbbbbbbbb.png', 'media/cccccccccccc.png']

    def test_a_url_on_another_host_is_not_treated_as_s3(self, env, monkeypatch):
        file = a_file(file_path='https://peer.test/media/probe_longname.png')
        assert self.deleted_keys(monkeypatch, file) == []


class TestTheKeyAUrlNames:
    """`s3_key_from_url` alone: the only defence between a peer's `source_url` and a bucket key."""

    @pytest.fixture(autouse=True)
    def public_url(self, monkeypatch):
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')

    def test_an_object_in_our_bucket(self):
        assert s3_key_from_url('https://cdn.example/media/a/b.png') == 'media/a/b.png'

    def test_a_host_that_merely_starts_with_ours(self):
        """A prefix test on the URL would take this one."""
        assert s3_key_from_url('https://cdn.example.evil.test/media/aaaaaaaaaaaa.png') is None

    def test_a_host_that_merely_contains_ours(self):
        assert s3_key_from_url('https://evil.test/cdn.example/a.png') is None

    def test_a_key_climbing_out_of_the_bucket(self):
        assert s3_key_from_url('https://cdn.example/../../secret.png') is None

    def test_a_key_climbing_out_under_escaping(self):
        """`%2e%2e` is `..`: the path is unquoted before it is read."""
        assert s3_key_from_url('https://cdn.example/%2e%2e/secret.png') is None

    def test_a_single_dot_segment(self):
        assert s3_key_from_url('https://cdn.example/media/./a.png') is None

    def test_a_doubled_separator(self):
        assert s3_key_from_url('https://cdn.example/media//a.png') is None

    def test_the_bucket_root(self):
        """An empty key must not reach `delete_objects`."""
        assert s3_key_from_url('https://cdn.example/') is None

    def test_a_url_with_no_path(self):
        assert s3_key_from_url('https://cdn.example') is None

    def test_a_query_string_is_not_part_of_the_key(self):
        assert s3_key_from_url('https://cdn.example/media/aaaaaaaaaaaa.png?v=2') == 'media/aaaaaaaaaaaa.png'

    @pytest.mark.parametrize('url', ['ftp://cdn.example/media/aaaaaaaaaaaa.png',
                                     'file:///etc/passwd',
                                     'not a url', '', None, 5, [],
                                     'https://peer.test/media/aaaaaaaaaaaa.png'])
    def test_what_names_no_object_of_ours(self, url):
        assert s3_key_from_url(url) is None

    def test_http_as_well_as_https(self):
        """We publish https URLs, but a peer may echo one back over http, and it names the same object."""
        assert s3_key_from_url('http://cdn.example/media/aaaaaaaaaaaa.png') == 'media/aaaaaaaaaaaa.png'

    def test_the_host_is_matched_without_regard_to_case(self):
        assert s3_key_from_url('https://CDN.Example/media/aaaaaaaaaaaa.png') == 'media/aaaaaaaaaaaa.png'

    def test_the_key_keeps_its_case(self):
        """An S3 key is case-sensitive, unlike the host."""
        assert s3_key_from_url('https://cdn.example/Media/A.PNG') == 'Media/A.PNG'

    def test_a_public_url_carrying_a_path_prefix(self, monkeypatch):
        """`S3_PUBLIC_URL` may hold a path. That prefix belongs to the bucket, not to the key."""
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example/bucket')

        assert s3_key_from_url('https://cdn.example/bucket/media/aaaaaaaaaaaa.png') == 'media/aaaaaaaaaaaa.png'
        assert s3_key_from_url('https://cdn.example/other/media/aaaaaaaaaaaa.png') is None
        assert s3_key_from_url('https://cdn.example/bucketing/a.png') is None
        assert s3_key_from_url('https://cdn.example/bucket/') is None

    def test_no_public_url_configured(self, monkeypatch):
        """Without S3 the setting is empty, and `https:///...` must not match it."""
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', '')

        assert s3_key_from_url('https:///media/aaaaaaaaaaaa.png') is None
        assert s3_key_from_url('https://cdn.example/media/aaaaaaaaaaaa.png') is None


class TestAPeerNamingSomeoneElsesObject:
    """A peer can name any object of our bucket as its own post's image. Naming an object is not owning it, so an object
    another row still points at is never deleted.
    """

    @pytest.fixture(autouse=True)
    def in_s3(self, monkeypatch):
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
        monkeypatch.setattr('app.models._store_files_in_s3', lambda: True)

    def deleted_keys(self, monkeypatch, file):
        seen = []
        monkeypatch.setattr(
            'app.shared.tasks.s3.delete_from_s3',
            type('_Task', (), {'delay': staticmethod(lambda keys: seen.append(keys)),
                               '__call__': staticmethod(lambda keys: seen.append(keys))})())
        monkeypatch.setattr('app.models.flush_cdn_cache', lambda urls: None)
        file.delete_from_disk()
        return seen[0] if seen else []

    def test_an_avatar_another_file_row_still_uses(self, env, monkeypatch):
        victim = 'https://cdn.example/users/aa/bb/avatar_of_the_victim.webp'
        a_file(file_path=victim)
        peers_post_image = a_file(source_url=victim)

        assert self.deleted_keys(monkeypatch, peers_post_image) == []

    @pytest.mark.parametrize('column', ['file_path', 'thumbnail_path', 'source_url'])
    def test_whichever_column_the_other_row_uses(self, env, monkeypatch, column):
        victim = 'https://cdn.example/users/aa/bb/avatar_of_the_victim.webp'
        a_file(**{column: victim})
        peers_post_image = a_file(source_url=victim)

        assert self.deleted_keys(monkeypatch, peers_post_image) == []

    def test_an_object_a_post_still_serves(self, env, monkeypatch):
        video = 'https://cdn.example/posts/aa/bb/clip.mp4'
        env.baseline.post1.url = video
        db.session.commit()
        peers_post_image = a_file(source_url=video)

        assert self.deleted_keys(monkeypatch, peers_post_image) == []

    def test_an_object_only_this_row_points_at_is_still_deleted(self, env, monkeypatch):
        """The delete this rule must still allow: our own upload, with no other reference."""
        file = a_file(source_url='https://cdn.example/posts/aa/bb/original_upload.png', file_name='original_upload.png')

        assert self.deleted_keys(monkeypatch, file) == \
            ['posts/aa/bb/original_upload.png']

    def test_the_rows_own_other_columns_do_not_block_it(self, env, monkeypatch):
        """The row being deleted is left out of the search for references, or nothing would ever go."""
        url = 'https://cdn.example/posts/aa/bb/one_of_three_x.png'
        file = a_file(file_path=url, thumbnail_path=url, source_url=url, file_name='one_of_three_x.png')

        assert self.deleted_keys(monkeypatch, file) == \
            ['posts/aa/bb/one_of_three_x.png', 'posts/aa/bb/one_of_three_x.png', 'posts/aa/bb/one_of_three_x.png']

    @pytest.mark.parametrize('source_url', [
        'https://cdn.example/../../secret.png',
        'https://cdn.example/%2e%2e/secret.png',
        'https://cdn.example/',
        'https://cdn.example.evil.test/anything.png',
    ])
    def test_the_shapes_that_used_to_reach_the_task(self, env, monkeypatch, source_url):
        file = a_file(source_url=source_url)

        assert self.deleted_keys(monkeypatch, file) == []

    def test_an_instance_not_using_s3(self, env, monkeypatch):
        """An instance without S3 has no credentials, so nothing may be handed to the delete task."""
        monkeypatch.setattr('app.models._store_files_in_s3', lambda: False)
        file = a_file(source_url='https://cdn.example/posts/aa/bb/original_upload.png')

        assert self.deleted_keys(monkeypatch, file) == []

    def test_a_peer_url_still_takes_the_on_disk_branch(self, env, monkeypatch):
        file = a_file(source_url=f'{env.server_url}/static/media/gone.png')

        assert self.deleted_keys(monkeypatch, file) == []


class TestOnlyWhatWeWroteIsUnlinked:
    """A local file named by `source_url` goes only when our upload code wrote it, which the record's `file_name` shows.
    A peer or a user may have chosen any other `source_url` (a media-library URL row has a `user_file` link and is no
    upload), so those Files unlink nothing, however the URL is spelt, purge or not.

    A locally owned record that names the same path keeps the file, except from a moderation purge; a peer's record
    never does. The CDN copy goes either way.
    """

    @pytest.fixture
    def owned(self, env):
        path = a_media_file('probe_longname_owned.png')
        yield path
        if os.path.exists(path):
            os.unlink(path)

    @pytest.mark.parametrize('spelt', [
        '{base}/static/media/probe_longname_owned.png',
        '{upper}/static/media/probe_longname_owned.png',
        '{base}//static//media/probe_longname_owned.png',
        '{base}/static/./media/./probe_longname_owned.png',
        '{base}/static/media/%2e/probe_longname_owned.png',
        '{base}/static/media/probe%5flongname_owned.png',
        '{base}/static/media/x/../probe_longname_owned.png',
    ])
    @pytest.mark.parametrize('purge', [False, True])
    def test_a_peers_file_never_unlinks_ours_however_it_is_spelt(self, env, owned, spelt, purge):
        url = spelt.format(base=env.server_url, upper=env.server_url.upper())
        gone(a_file(source_url=url), purge=purge)
        assert os.path.exists(owned), url

    @pytest.mark.parametrize('purge', [False, True])
    def test_a_media_library_url_row_never_unlinks_another_users_file(self, env, owned, purge):
        """The media library's URL box records any URL a user types. Pasting someone's avatar URL and deleting the row,
        or an admin purging that user's media, must leave the owner's file.
        """
        url = f'{env.server_url}/static/media/probe_longname_owned.png'
        victim = env.baseline.user2
        victim.avatar = a_file(source_url=url)  # as set through the API, with no file name of ours
        db.session.commit()
        attacker = env.baseline.user1
        pasted = a_file(source_url=url)
        db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 0)'),
                           {'f': pasted.id, 'u': attacker.id})
        db.session.commit()
        process_file_delete(url, attacker.id, purge=purge)
        assert os.path.exists(owned)
        assert db.session.get(File, pasted.id) is None

    @pytest.mark.parametrize('owner', ['avatar', 'cover', 'icon', 'banner', 'post image', 'comment image'])
    def test_an_unmarked_local_record_keeps_the_file_however_it_spells_it(self, env, owned, owner):
        """These records carry no name of ours, but a local account, community or post owns them. They are matched by
        the path the URL resolves to.
        """
        spelt = f'{env.server_url}/static/./media//probe_longname_owned.png'
        held = a_file(source_url=spelt)
        if owner in ('avatar', 'cover'):
            setattr(env.baseline.user2, 'avatar_id' if owner == 'avatar' else 'cover_id', held.id)
        elif owner in ('icon', 'banner'):
            community = make_community('localart')
            setattr(community, 'icon_id' if owner == 'icon' else 'image_id', held.id)
        else:  # or a comment's image
            post = make_post(env.baseline.community1, env.baseline.user1, ap_id=f'{env.server_url}/post/held')
            target = post if owner == 'post image' else make_post_reply(post, env.baseline.user1)
            target.image_id = held.id
        db.session.commit()
        gone(an_upload('probe_longname_owned.png'))
        assert os.path.exists(owned)

    @pytest.mark.parametrize('column', ['file_path', 'thumbnail_path'])
    def test_a_path_the_server_wrote_on_another_record_keeps_the_file(self, env, owned, column):
        a_file(**{column: 'app/static/media/./probe_longname_owned.png'})
        gone(an_upload('probe_longname_owned.png'))
        assert os.path.exists(owned)

    def test_a_peers_unmarked_record_does_not_keep_our_upload(self, env, owned):
        peer = make_user(make_instance('peer.test'), 'peerowner')
        peer.avatar = a_file(source_url=f'{env.server_url}/static/media/probe_longname_owned.png')
        db.session.commit()
        gone(an_upload('probe_longname_owned.png'))
        assert not os.path.exists(owned)

    def test_our_upload_another_of_our_records_names_is_kept_but_purged_from_the_cdn(self, env, owned):
        an_upload('probe_longname_owned.png')
        purged = []
        an_upload('probe_longname_owned.png').delete_from_disk(cache_urls=purged)
        assert os.path.exists(owned)
        assert purged == [f'{env.server_url}/static/media/probe_longname_owned.png']

    def test_a_peers_record_naming_our_upload_does_not_keep_it(self, env, owned):
        a_file(source_url=f'{env.server_url}/static/media/probe_longname_owned.png')
        an_upload('probe_longname_owned.png').delete_from_disk(purge_cdn=False)
        assert not os.path.exists(owned)

    def test_a_local_authors_post_linking_our_upload_keeps_it_and_a_peers_does_not(self, env, owned):
        url = f'{env.server_url}/static/media/probe_longname_owned.png'
        peer = make_user(make_instance('peer.test'), 'peerauthor')
        remote = make_post(env.baseline.community1, peer, ap_id='https://peer.test/post/1')
        remote.url = url
        db.session.commit()
        local = make_post(env.baseline.community1, env.baseline.user1, ap_id=f'{env.server_url}/post/linker')
        local.url = url
        own = an_upload('probe_longname_owned.png')
        db.session.commit()
        gone(an_upload('probe_longname_owned.png'))
        assert os.path.exists(owned)
        local.image_id = own.id  # its own image is no other reference
        db.session.commit()
        own.delete_from_disk(purge_cdn=False)
        assert not os.path.exists(owned)

    def test_a_moderation_purge_removes_our_upload_whatever_still_names_it(self, env, owned):
        local = make_post(env.baseline.community1, env.baseline.user1, ap_id=f'{env.server_url}/post/linker')
        local.url = f'{env.server_url}/static/media/probe_longname_owned.png'
        an_upload('probe_longname_owned.png')
        db.session.commit()
        purged = []
        an_upload('probe_longname_owned.png').delete_from_disk(cache_urls=purged, purge=True)
        assert not os.path.exists(owned)
        assert purged == [local.url]


class TestALegacyRecord:
    """A record from before our upload code named its files (no `file_name`) cannot prove that we wrote the file its
    `source_url` names, so that file is never unlinked through it, purge or not. Its CDN copy is purged. The copies the
    server wrote for it (`file_path`, `thumbnail_path`) go, unless any other record of any kind names them.
    """

    @pytest.fixture
    def owned(self, env):
        path = a_media_file('probe_longname_legacy.png')
        yield path
        if os.path.exists(path):
            os.unlink(path)

    @pytest.fixture
    def url(self, env):
        return f'{env.server_url}/static/media/probe_longname_legacy.png'

    def post_image(self, env, author, **columns):
        """The image of a new post by `author`, which gives the File an owner."""
        post = make_post(env.baseline.community1, author, ap_id=f'{env.server_url}/post/{author.user_name}')
        post.image = a_file(**columns)
        db.session.commit()
        return post.image

    def test_its_cdn_copy_is_purged_when_it_goes(self, env, owned, url):
        purged = []
        a_file(source_url=url).delete_from_disk(cache_urls=purged)
        assert purged == [url]
        assert os.path.exists(owned)

    @pytest.mark.parametrize('purge', [False, True])
    def test_its_source_is_never_unlinked_but_its_cdn_copy_is_purged(self, env, owned, url, purge):
        purged = []
        self.post_image(env, env.baseline.user1, source_url=url).delete_from_disk(cache_urls=purged, purge=purge)
        assert os.path.exists(owned)
        assert purged == [url]

    @pytest.mark.parametrize('naming', ['ownerless', 'peer'])
    def test_purging_an_attackers_row_naming_a_victims_legacy_file_leaves_it(self, env, owned, url, naming):
        """One user pastes another's file URL into their media library and is purged by an admin. The owner's own row
        may have no owner we can resolve, or a peer's: either way the file stays.
        """
        if naming == 'ownerless':
            a_file(source_url=url)
        else:
            self.post_image(env, make_user(make_instance('peer.test'), 'peerowner'), source_url=url)
        pasted = a_file(source_url=url)
        db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 0)'),
                           {'f': pasted.id, 'u': env.baseline.user2.id})
        db.session.commit()
        process_file_delete(url, env.baseline.user2.id, purge=True)
        assert os.path.exists(owned)

    @pytest.mark.parametrize('column', ['file_path', 'thumbnail_path'])
    def test_a_copy_the_server_wrote_and_nothing_else_names_goes_on_purge(self, env, column):
        copy = a_media_file('probe_longname_copy.webp')
        image = self.post_image(env, env.baseline.user1, source_url=f'{env.server_url}/static/media/gone.png',
                                **{column: 'app/static/media/probe_longname_copy.webp'})
        image.delete_from_disk(purge_cdn=False, purge=True)
        assert not os.path.exists(copy)

    @pytest.mark.parametrize('other', ['ownerless url', 'peer post link'])
    def test_a_copy_another_record_names_is_kept(self, env, other):
        copy = a_media_file('probe_longname_copy.webp')
        try:
            copy_url = f'{env.server_url}/static/media/probe_longname_copy.webp'
            if other == 'ownerless url':
                a_file(source_url=copy_url)
            else:
                peer = make_user(make_instance('peer.test'), 'peerlinker')
                make_post(env.baseline.community1, peer, ap_id='https://peer.test/post/link').url = copy_url
                db.session.commit()
            image = self.post_image(env, env.baseline.user1, file_path='app/static/media/probe_longname_copy.webp')
            image.delete_from_disk(purge_cdn=False, purge=True)
            assert os.path.exists(copy)
        finally:
            if os.path.exists(copy):
                os.unlink(copy)


MIGRATION = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'migrations', 'versions',
                         'e5b9c3d7a1f4_upload_file_names.py')


def load_migration():
    """The migration that gives old uploads their file names, loaded by path as the versions folder is no package."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('upload_file_names_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_backfill_names_only_what_process_upload_recorded(env):
    """`process_upload` records a file's size, and the media library's URL box records 0. So a size above 0 proves that
    the upload wrote the file, and only that row is given a name.
    """
    migration = load_migration()
    assert (migration.revision, migration.down_revision) == ('e5b9c3d7a1f4', 'd3a7e5c1f9b2')
    rows = {}
    for key, size, source_url, file_name in (
            ('upload', 123, f'{env.server_url}/static/media/posts/ab/cd/abcdefghijklmno.png', None),
            ('bookmark', 0, f'{env.server_url}/static/media/users/xx/yy/victimavatar.png', None),
            ('unsized', None, f'{env.server_url}/static/media/posts/ef/gh/efghijklmnopqrs.png', None),
            ('named', 9, f'{env.server_url}/static/media/posts/ij/kl/ijklmnopqrstuvw.png', 'kept.png')):
        file = a_file(source_url=source_url, file_name=file_name)
        db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, :s)'),
                           {'f': file.id, 'u': env.baseline.user1.id, 's': size})
        rows[key] = file.id
    unlinked = a_file(source_url=f'{env.server_url}/static/media/posts/mn/op/mnopqrstuvwxyza.png')
    db.session.commit()
    migration.backfill_file_names(db.session.connection())
    db.session.expire_all()
    names = {key: db.session.get(File, file_id).file_name for key, file_id in rows.items()}
    assert names == {'upload': 'abcdefghijklmno.png', 'bookmark': None, 'unsized': None, 'named': 'kept.png'}
    assert db.session.get(File, unlinked.id).file_name is None


class TestAnUploadIsItsUploaders:
    """An upload we can prove we wrote is kept only by a record of its uploader's own account, or by a path the server
    wrote. Another account's bookmark, post image or link post naming it does not keep it from its owner's delete.
    """

    @pytest.fixture
    def owned(self, env):
        path = a_media_file('probe_longname_mine.png')
        yield path
        if os.path.exists(path):
            os.unlink(path)

    @pytest.fixture
    def upload(self, env):
        """user1's media-library upload."""
        file = an_upload('probe_longname_mine.png')
        db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 9)'),
                           {'f': file.id, 'u': env.baseline.user1.id})
        db.session.commit()
        return file

    @pytest.mark.parametrize('reference', ['bookmark', 'post image', 'link post'])
    def test_another_accounts_reference_does_not_keep_it(self, env, owned, upload, reference):
        other = env.baseline.user2
        url = upload.source_url
        if reference == 'bookmark':
            bookmark = a_file(source_url=url)
            db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 0)'),
                               {'f': bookmark.id, 'u': other.id})
        else:
            post = make_post(env.baseline.community1, other, ap_id=f'{env.server_url}/post/theirs')
            if reference == 'post image':
                post.image = a_file(source_url=url)
            else:
                post.url = url
        db.session.commit()
        gone(upload)
        assert not os.path.exists(owned)

    @pytest.mark.parametrize('reference', ['avatar', 'link post'])
    def test_its_uploaders_own_other_record_keeps_it(self, env, owned, upload, reference):
        mine = env.baseline.user1
        if reference == 'avatar':
            mine.avatar = a_file(source_url=upload.source_url)
        else:
            make_post(env.baseline.community1, mine, ap_id=f'{env.server_url}/post/mine').url = upload.source_url
        db.session.commit()
        gone(upload)
        assert os.path.exists(owned)


class TestWhatAWrittenPathMayRemove:
    """`file_path` and `thumbnail_path` are unlinked only inside the media folders, and only by a record that is ours:
    our upload's (`file_name`) or one a local account, community or feed owns. A peer's attachment could once set
    `file_path` to any path, and a forged path can name a real file, so a peer post's File never unlinks one.
    """

    def test_a_path_outside_the_media_folders_is_never_unlinked(self, env):
        target = env.tmp_path / 'outside.txt'
        target.write_text('do not delete me')
        relative = os.path.join('app', os.path.relpath(str(target), os.path.realpath('app')))
        inside_app = os.path.join('app', 'probe_longname_not_media.txt')
        with open(inside_app, 'w') as handle:
            handle.write('do not delete me')
        link = os.path.join('app/static/media', 'probe_longname_link.png')
        os.makedirs('app/static/media', exist_ok=True)
        os.symlink(str(target), link)
        try:
            for path in (str(target), relative, inside_app, 'app/static/media/../probe_longname_not_media.txt', link):
                a_file(file_path=path, thumbnail_path=path, file_name='ours.png').delete_from_disk(purge_cdn=False)
            assert target.exists() and os.path.exists(inside_app) and os.path.lexists(link)
        finally:
            os.unlink(inside_app)
            os.unlink(link)

    @pytest.mark.parametrize('column', ['file_path', 'thumbnail_path'])
    def test_a_peer_posts_file_never_unlinks_a_path(self, env, column):
        path = a_media_file('probe_longname_named.png')
        try:
            peer = make_user(make_instance('peer.test'), 'peerpath')
            post = make_post(env.baseline.community1, peer, ap_id='https://peer.test/post/path')
            post.image = a_file(source_url='https://peer.test/i.png', **{column: path})
            db.session.commit()
            post.image.delete_from_disk(purge_cdn=False, purge=True)
            assert os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_an_ownerless_unnamed_record_never_unlinks_a_path(self, env):
        path = a_media_file('probe_longname_orphan.png')
        try:
            a_file(file_path=path).delete_from_disk(purge_cdn=False, purge=True)
            assert os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    @pytest.mark.parametrize('owner', ['avatar', 'post image'])
    def test_a_local_owners_record_unlinks_its_written_copy(self, env, owner):
        path = a_media_file('probe_longname_resized.webp')
        file = a_file(source_url='https://elsewhere.example/a.png', file_path=path)
        if owner == 'avatar':
            env.baseline.user1.avatar_id = file.id
        else:
            own = make_post(env.baseline.community1, env.baseline.user1, ap_id=f'{env.server_url}/post/own')
            own.image_id = file.id
        db.session.commit()
        file.delete_from_disk(purge_cdn=False)
        assert not os.path.exists(path)


def test_a_files_other_records_are_found_by_trigram_index(env):
    """`_records_naming` asks `LIKE '%<name>%'`, and no btree serves a leading wildcard. This checks that the trigram
    indexes exist and that the planner can use them for the query the model builds. Sequential scans are priced out, as
    a table this small would never be read by index otherwise.
    """
    from sqlalchemy import or_
    from sqlalchemy.dialects import postgresql
    from app.models import Post
    definitions = dict(db.session.execute(text(
        "SELECT indexname, indexdef FROM pg_indexes WHERE indexname LIKE '%\\_trgm'")).all())
    for name, column in (('ix_file_file_path_trgm', 'file_path'), ('ix_file_thumbnail_path_trgm', 'thumbnail_path'),
                         ('ix_file_source_url_trgm', 'source_url'), ('ix_post_url_trgm', 'url'),
                         ('ix_post_archived_trgm', 'archived')):
        assert 'USING gin' in definitions[name] and f'{column} gin_trgm_ops' in definitions[name], name
    name = '%abcdefghijklmno.png%'
    queries = (db.session.query(File.id).filter(File.id != 1, or_(
                   File.file_path.like(name), File.thumbnail_path.like(name), File.source_url.like(name))),
               db.session.query(Post.id).filter(or_(Post.url.like(name), Post.archived.like(name))))
    db.session.execute(text('SET LOCAL enable_seqscan = off'))
    for query in queries:
        sql = str(query.statement.compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))
        plan = '\n'.join(db.session.execute(text(f'EXPLAIN {sql}')).scalars())
        assert 'Bitmap Index Scan on ix_' in plan and '_trgm' in plan, plan
    db.session.rollback()



class TestTheBucketFollowsTheDiskRule:
    """A bucket object is deleted by the same rule as a local file: a `source_url` key only by our upload's record and
    only when no other record names the same key, and a `file_path` or `thumbnail_path` key only by a record that is
    ours. Otherwise only the CDN copy is purged. Keys are compared as each value resolves (`%61` is `a`, a query string
    is no part of the key), never by the stored spelling.
    """

    VICTIM = 'https://cdn.example/users/aa/bb/avatar_of_the_victim.webp'

    @pytest.fixture(autouse=True)
    def in_s3(self, monkeypatch):
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
        monkeypatch.setattr('app.models._store_files_in_s3', lambda: True)

    def deleted_keys(self, monkeypatch, file, **kwargs):
        seen = []
        monkeypatch.setattr(
            'app.shared.tasks.s3.delete_from_s3',
            type('_Task', (), {'delay': staticmethod(lambda keys: seen.extend(keys)),
                               '__call__': staticmethod(lambda keys: seen.extend(keys))})())
        monkeypatch.setattr('app.models.flush_cdn_cache', lambda urls: None)
        file.delete_from_disk(**kwargs)
        return seen

    @pytest.mark.parametrize('spelt', ['https://cdn.example/users/aa/bb/%61vatar_of_the_victim.webp',
                                       'https://cdn.example/users/aa/bb/avatar_of_the_victim.webp?q=1'])
    @pytest.mark.parametrize('purge', [False, True])
    def test_a_peer_row_spelling_the_victims_url_deletes_no_object(self, env, monkeypatch, spelt, purge):
        env.baseline.user2.avatar = a_file(source_url=self.VICTIM)
        db.session.commit()
        purged = []
        peer = make_post(env.baseline.community1, make_user(make_instance('peer.test'), 'peers3'),
                         ap_id='https://peer.test/post/s3')
        peer.image = a_file(source_url=spelt)
        db.session.commit()
        assert self.deleted_keys(monkeypatch, peer.image, purge=purge, cache_urls=purged) == []
        assert purged == [spelt]

    def test_our_upload_its_uploaders_record_names_by_another_spelling_is_kept(self, env, monkeypatch):
        ours = a_file(source_url=self.VICTIM, file_name='avatar_of_the_victim.webp')
        db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 9)'),
                           {'f': ours.id, 'u': env.baseline.user1.id})
        env.baseline.user1.avatar = a_file(source_url=f'{self.VICTIM}?v=2')  # the same key, by another spelling
        db.session.commit()
        assert self.deleted_keys(monkeypatch, ours) == []

    def test_a_peers_post_naming_a_victims_key_another_way_does_not_free_it(self, env, monkeypatch):
        """`s3_object_is_referenced_elsewhere`, which deleting a video post asks, matches by key too."""
        env.baseline.user2.avatar = a_file(source_url=self.VICTIM)
        db.session.commit()
        assert s3_object_is_referenced_elsewhere('https://cdn.example/users/aa/bb/%61vatar_of_the_victim.webp?x',
                                                 post_id=999)

    @pytest.mark.parametrize('column', ['file_path', 'thumbnail_path'])
    def test_an_unowned_written_key_is_not_deleted(self, env, monkeypatch, column):
        assert self.deleted_keys(monkeypatch, a_file(**{column: self.VICTIM})) == []

    def test_a_local_accounts_written_key_named_nowhere_else_is_deleted(self, env, monkeypatch):
        file = a_file(source_url='https://elsewhere.example/a.png', file_path=self.VICTIM)
        env.baseline.user1.avatar_id = file.id
        db.session.commit()
        assert self.deleted_keys(monkeypatch, file) == ['users/aa/bb/avatar_of_the_victim.webp']


def test_a_delete_that_fails_closed_logs_the_file_it_left(env, caplog):
    """A moderation purge blanks the record of a file it may not unlink. The logged path lets an admin remove an abusive
    original by hand.
    """
    import logging
    path = a_media_file('probe_longname_left.png')
    copy = a_media_file('probe_longname_left_copy.webp')
    try:
        peer = make_user(make_instance('peer.test'), 'peerleft')
        post = make_post(env.baseline.community1, peer, ap_id='https://peer.test/post/left')
        post.image = a_file(source_url=f'{env.server_url}/static/media/probe_longname_left.png',
                            file_path='app/static/media/probe_longname_left_copy.webp')
        db.session.commit()
        with caplog.at_level(logging.INFO):
            post.image.delete_from_disk(purge_cdn=False, purge=True)
        assert os.path.exists(path) and os.path.exists(copy)
        left = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
        assert any(os.path.realpath(path) in message and f'File {post.image_id}' in message for message in left)
        assert any(os.path.realpath(copy) in message for message in left)
    finally:
        for leftover in (path, copy):
            if os.path.exists(leftover):
                os.unlink(leftover)


class TestALocalPostsAlbum:
    """An image of a local author's album (`post_file`) counts as that author's."""

    def album_image(self, env, **columns):
        from app.models import post_file
        post = make_post(env.baseline.community1, env.baseline.user1, ap_id=f'{env.server_url}/post/album')
        image = a_file(**columns)
        db.session.execute(post_file.insert().values(post_id=post.id, file_id=image.id, weight=0))
        db.session.commit()
        return image

    def test_its_written_copy_is_removed_with_it(self, env):
        copy = a_media_file('probe_longname_album_copy.webp')
        try:
            self.album_image(env, source_url='https://elsewhere.example/a.png',
                             file_path='app/static/media/probe_longname_album_copy.webp'
                             ).delete_from_disk(purge_cdn=False)
            assert not os.path.exists(copy)
        finally:
            if os.path.exists(copy):
                os.unlink(copy)

    def test_it_keeps_its_authors_upload(self, env):
        path = a_media_file('probe_longname_album_upload.png')
        try:
            upload = an_upload('probe_longname_album_upload.png')
            db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 9)'),
                               {'f': upload.id, 'u': env.baseline.user1.id})
            db.session.commit()
            self.album_image(env, source_url=upload.source_url)
            gone(upload)
            assert os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)


class TestTheRetentionLookupIsBounded:
    """`LIKE '%<name>%'` with a name like `a`, which a peer may choose, matches most rows, so the lookup is bounded
    against denial of service. A name whose stem is shorter than 12 characters (ours have 15) is never looked up, and a
    lookup that reaches its row limit is unsure. Both keep the file.
    """

    def test_a_short_name_is_never_looked_up_nor_unlinked(self, env):
        from sqlalchemy import event
        path = a_media_file('a.png')
        statements = []

        def seen(conn, cursor, statement, *args):
            statements.append(statement)
        try:
            ours = an_upload('a.png')
            purged = []
            event.listen(db.engine, 'before_cursor_execute', seen)
            try:
                written, by_url, authors, unsure = _records_naming(os.path.realpath(path), ours.id)
                ours.delete_from_disk(cache_urls=purged)
                ours.delete_from_disk(cache_urls=purged, purge=True)
            finally:
                event.remove(db.engine, 'before_cursor_execute', seen)
            assert unsure and not (written or by_url or authors)
            assert not any('LIKE' in statement for statement in statements)
            assert os.path.exists(path)
            assert purged == [ours.source_url] * 2
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_a_lookup_that_reaches_its_bound_keeps_the_file(self, env, monkeypatch):
        monkeypatch.setattr('app.models.RETENTION_CANDIDATES', 3)
        path = a_media_file('probe_longname_bounded_x.png')
        try:
            for number in range(4):  # the same file name in other folders: candidates that do not resolve to the path
                a_file(source_url=f'{env.server_url}/static/media/other{number}/probe_longname_bounded_x.png')
            ours = an_upload('probe_longname_bounded_x.png')
            assert _records_naming(os.path.realpath(path), ours.id)[3] is True
            gone(ours)
            assert os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)


def test_a_written_copy_gone_between_the_check_and_the_unlink_is_no_error(env, monkeypatch):
    """Another worker may remove the copy first."""
    paths = [a_media_file('probe_longname_race_a.webp'), a_media_file('probe_longname_race_b.webp')]
    try:
        file = a_file(file_path=paths[0], thumbnail_path=paths[1], file_name='probe_longname_race_a.webp')
        unlinked = []

        def gone_first(path):
            unlinked.append(path)
            raise FileNotFoundError(path)
        monkeypatch.setattr('app.models.os.unlink', gone_first)
        file.delete_from_disk(purge_cdn=False)
        assert [os.path.basename(path) for path in unlinked] == ['probe_longname_race_a.webp',
                                                                 'probe_longname_race_b.webp']
    finally:
        monkeypatch.undo()
        for path in paths:
            if os.path.exists(path):
                os.unlink(path)


def test_a_url_outside_the_bucket_names_no_object(env, monkeypatch):
    monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
    assert s3_object_is_referenced_elsewhere('https://peer.test/users/aa/bb/somebodys_avatar.webp') is False


def test_a_lookup_whose_posts_reach_the_bound_is_unsure(env, monkeypatch):
    monkeypatch.setattr('app.models.RETENTION_CANDIDATES', 2)
    url = f'{env.server_url}/static/media/elsewhere/probe_longname_posted.png'
    for number in range(3):
        make_post(env.baseline.community1, env.baseline.user1, ap_id=f'{env.server_url}/post/n{number}').url = url
    db.session.commit()
    path = os.path.realpath('app/static/media/probe_longname_posted.png')
    assert _records_naming(path, None)[3] is True


@pytest.mark.parametrize('url', ['https://[abc/x.png', 'https://{host}/static/media/%00.png'])
@pytest.mark.parametrize('in_s3', [False, True])
def test_a_url_that_cannot_be_read_names_no_file_and_stops_no_purge(app, db_session, monkeypatch, url, in_s3):
    """A ValueError here would stop the purge of the whole account, and its content would stay."""
    make_site()
    monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', 'cdn.example.com')
    monkeypatch.setattr('app.models._store_files_in_s3', lambda: in_s3)
    url = url.format(host=app.config['SERVER_NAME'])
    user = make_user(make_instance('peer.example'), 'peer')
    post = make_post(make_community(), user, 'https://peer.example/p/1')
    user.avatar = File(source_url=url)
    db.session.commit()
    assert File.local_path_for_url(url) is None
    assert s3_key_from_url(url) is None
    user.purge_content()
    assert user.avatar_id is None
    assert post.deleted is True
