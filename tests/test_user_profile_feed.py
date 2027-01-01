"""A member's RSS feed at /u/<name>/feed, and the page where they upload files.

The feed is public, so it must leave out whatever the profile page would not show. The upload page must hold its quota
and its limits on the POST itself, not only when it is shown.
"""
from unittest.mock import patch

import pytest

from app import db
from app.models import Community, File, Instance, Site, User
from tests.factories import (make_community, make_community_member,
                             make_instance, make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The row for `domain`, made once and then reused."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def csrf(app, client):
    """A CSRF token for `client`'s session; without one a POST is a 400."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def as_user(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


@pytest.fixture
def env(app, db_session):
    """A public instance: an anonymous client, an author who is a member of a community, and the community."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # User id 1 is an admin whatever its roles, so the founder takes it
    author = make_user(local, 'author', local=True)
    author.ap_profile_id = 'https://test.piefed.local/u/author'
    # community posts are in the feed only when the author shows them on the profile
    author.profile_community_posts = True
    db.session.commit()
    community = make_community('general')
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return app.test_client(), author, community


def a_post(community, author, number=1, title=None, body='the body',
           **columns):
    """A post with `columns` set on it; `body` None leaves it without one."""
    post = make_post(community, author,
                     f'https://test.piefed.local/p/{number}',
                     title=title or f'post {number}')
    if body is not None:
        post.body_html = f'<p>{body}</p>'
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def a_private_community(name='secret'):
    community = make_community(name)
    community.private = True
    db.session.commit()
    return community


def test_the_feed_lists_the_authors_posts(app, env):
    client, author, community = env
    a_post(community, author, 1, title='a post of mine')

    response = client.get('/u/author/feed')

    assert response.status_code == 200
    assert response.headers['Content-Type'] == 'application/rss+xml'
    assert b'a post of mine' in response.data


def test_the_feed_is_about_the_user_not_a_community(app, env):
    """Its links must be the user's, not /c/<name>, which would name a community."""
    client, author, community = env
    a_post(community, author, 1)

    response = client.get('/u/author/feed')
    body = response.data.decode()

    assert '/u/author' in body
    assert '/c/author' not in body


def test_a_deleted_accounts_feed_is_not_served(app, env):
    """The account lookup leaves out banned accounts but not deleted ones, so the route must check that itself."""
    client, author, community = env
    a_post(community, author, 1, title='a post by a deleted user')
    author.deleted = True
    db.session.commit()

    response = client.get('/u/author/feed')

    assert response.status_code == 404
    assert b'a post by a deleted user' not in response.data


def test_a_banned_accounts_feed_is_not_served(app, env):
    client, author, community = env
    a_post(community, author, 1)
    author.banned = True
    db.session.commit()

    response = client.get('/u/author/feed')

    assert response.status_code == 404


def test_an_unknown_account_has_no_feed(app, env):
    client, author, community = env

    response = client.get('/u/nobody/feed')

    assert response.status_code == 404


def test_a_private_communitys_posts_stay_out_of_the_feed(app, env):
    """`user.posts` holds every post of the account, whatever community it is in, and the feed is public."""
    client, author, community = env
    private = a_private_community()
    make_community_member(author, private)
    db.session.commit()
    a_post(community, author, 1, title='a public post')
    a_post(private, author, 2, title='a post in a private community')

    response = client.get('/u/author/feed')

    assert b'a public post' in response.data
    assert b'a post in a private community' not in response.data


def test_a_banned_communitys_posts_stay_out_of_the_feed(app, env):
    """Its own feed is a 404, so its posts must not come out through an author's."""
    client, author, community = env
    banned = make_community('banned_community')
    banned.banned = True
    db.session.commit()
    make_community_member(author, banned)
    db.session.commit()
    a_post(community, author, 1, title='a public post')
    a_post(banned, author, 2, title='a post in a banned community')

    response = client.get('/u/author/feed')

    assert b'a public post' in response.data
    assert b'a post in a banned community' not in response.data


def test_a_post_with_no_body_is_still_listed(app, env):
    """Most link and image posts have no body."""
    client, author, community = env
    a_post(community, author, 1, title='has a body')
    a_post(community, author, 2, title='a link post with no body', body=None)

    response = client.get('/u/author/feed')

    assert b'has a body' in response.data
    assert b'a link post with no body' in response.data


def test_a_post_whose_body_cannot_be_encoded_is_skipped(app, env):
    """One such entry would make the whole document unreadable."""
    client, author, community = env
    a_post(community, author, 1, title='fine')
    bad = a_post(community, author, 2, title='unencodable')
    bad.body_html = '<p>bad</p>'
    db.session.commit()

    with patch('app.rss_extras._is_valid_xml_utf8',
               side_effect=lambda text: 'bad' not in text):
        response = client.get('/u/author/feed')

    assert b'fine' in response.data
    assert b'unencodable' not in response.data


def test_a_post_whose_title_cannot_be_encoded_is_skipped(app, env):
    client, author, community = env
    a_post(community, author, 1, title='fine')
    a_post(community, author, 2, title='unencodable title')

    with patch('app.rss_extras._is_valid_xml_utf8',
               side_effect=lambda text: 'unencodable' not in text):
        response = client.get('/u/author/feed')

    assert b'fine' in response.data
    assert b'unencodable title' not in response.data


@pytest.mark.parametrize('columns', [
    {'deleted': True},
    {'from_bot': True},
])
def test_the_feed_omits_what_the_profile_omits(app, env, columns):
    client, author, community = env
    a_post(community, author, 1, title='visible')
    a_post(community, author, 2, title='hidden', **columns)

    response = client.get('/u/author/feed')

    assert b'visible' in response.data
    assert b'hidden' not in response.data


def test_an_unchanged_feed_is_a_304(app, env):
    client, author, community = env
    a_post(community, author, 1)
    first = client.get('/u/author/feed')

    second = client.get('/u/author/feed',
                        headers={'If-None-Match': first.headers['ETag']})

    assert second.status_code == 304


def test_the_feed_carries_the_avatar_and_bio(app, env):
    client, author, community = env
    avatar = File(source_url='https://test.piefed.local/avatar.png',
                  file_path='app/static/media/avatar.png')
    db.session.add(avatar)
    db.session.commit()
    author.avatar_id = avatar.id
    author.about = 'what I write about'
    db.session.commit()
    a_post(community, author, 1)

    response = client.get('/u/author/feed')

    assert b'avatar.png' in response.data
    assert b'what I write about' in response.data


def test_a_feed_without_an_avatar_or_bio_still_works(app, env):
    """feedgen refuses an empty subtitle, so the feed must have a fallback."""
    client, author, community = env
    author.about = None
    author.avatar_id = None
    db.session.commit()
    a_post(community, author, 1)

    response = client.get('/u/author/feed')

    assert response.status_code == 200
    assert b'apple-touch-icon.png' in response.data


def test_a_media_url_becomes_media_content(app, env):
    client, author, community = env
    a_post(community, author, 1, url='https://example.com/audio.mp3')

    response = client.get('/u/author/feed')

    assert b'<media:content' in response.data
    assert b'type="audio/mpeg"' in response.data


def test_two_posts_sharing_a_url_each_carry_it(app, env):
    """media:content belongs to its entry, so neither post loses it."""
    client, author, community = env
    a_post(community, author, 1, title='first', url='https://example.com/a.mp3')
    a_post(community, author, 2, title='second', url='https://example.com/a.mp3')

    response = client.get('/u/author/feed')

    assert b'first' in response.data
    assert b'second' in response.data
    assert response.data.count(b'<media:content') == 2


def test_a_post_with_a_slug_is_linked_by_it(app, env):
    client, author, community = env
    post = a_post(community, author, 1)
    post.slug = '/post/1/a-nice-title'
    db.session.commit()

    response = client.get('/u/author/feed')

    assert b'/post/1/a-nice-title' in response.data


def test_a_post_without_a_slug_falls_back_to_its_id(app, env):
    client, author, community = env
    post = a_post(community, author, 1)
    post.slug = None
    db.session.commit()

    response = client.get('/u/author/feed')

    assert f'/post/{post.id}'.encode() in response.data


def test_a_remote_account_is_found_by_handle(app, env):
    client, author, community = env
    remote = make_user(make_instance('other.example', software='piefed'),
                       'remote')
    db.session.commit()
    a_post(community, remote, 1, title='a remote post')

    response = client.get('/u/remote@other.example/feed')

    assert response.status_code == 200


def upload_payload(token, **overrides):
    """A complete submission of the upload form, with no files."""
    data = {'urls': '', 'referrer': '', 'submit': 'Upload',
            'csrf_token': token}
    data.update(overrides)
    return data


def used_quota(user, size):
    """Give `user` a file of `size` bytes already counted against their quota."""
    file = File(source_url='https://example.com/existing.png')
    db.session.add(file)
    db.session.commit()
    db.session.execute(
        db.text('INSERT INTO "user_file" (file_id, user_id, size) '
                'VALUES (:f, :u, :s)'),
        {'f': file.id, 'u': user.id, 's': size})
    db.session.commit()
    return file


def test_adding_files_by_url(app, env):
    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    response = uploader.post('/user/files/upload',
                             data=upload_payload(token,
                                                 urls='https://example.com/one.png\n'
                                                      'https://example.com/two.png'),
                             content_type='multipart/form-data')

    assert response.status_code == 302
    assert File.query.filter_by(source_url='https://example.com/one.png').count() == 1
    assert File.query.filter_by(source_url='https://example.com/two.png').count() == 1


def test_blank_lines_in_the_url_box_are_ignored(app, env):
    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    # The blank lines are between two urls: leading and trailing ones are stripped before the text is split.
    uploader.post('/user/files/upload',
                  data=upload_payload(token,
                                      urls='https://example.com/one.png\n\n   \n'
                                           'https://example.com/two.png'),
                  content_type='multipart/form-data')

    assert File.query.count() == 2
    assert File.query.filter_by(source_url='').count() == 0


def test_the_url_box_is_capped(app, env):
    """Each line becomes a File row that does not count towards the quota, and the box holds many."""
    from app.user.routes import FILE_URLS_PER_UPLOAD

    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)
    urls = '\n'.join(f'https://example.com/{n}.png'
                     for n in range(FILE_URLS_PER_UPLOAD + 10))

    uploader.post('/user/files/upload', data=upload_payload(token, urls=urls),
                  content_type='multipart/form-data')

    assert File.query.count() == FILE_URLS_PER_UPLOAD


def test_an_account_over_quota_cannot_upload(app, env):
    """Refused before anything is stored. `process_upload` has no quota check of its own."""
    client, author, community = env
    used_quota(author, app.config['FILE_UPLOAD_QUOTA'] + 1)
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    with patch('app.user.routes.process_upload') as upload:
        with patch('app.user.routes.flash') as flashed:
            response = uploader.post(
                '/user/files/upload',
                data=upload_payload(token, urls='https://example.com/one.png'),
                content_type='multipart/form-data')

    assert response.status_code == 302
    assert File.query.filter_by(source_url='https://example.com/one.png').count() == 0
    assert upload.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'exceeded your storage quota' in messages


def test_an_account_inside_its_quota_can_upload(app, env):
    """A refusal that always fired would pass the test above."""
    client, author, community = env
    used_quota(author, 1)
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    uploader.post('/user/files/upload',
                  data=upload_payload(token, urls='https://example.com/one.png'),
                  content_type='multipart/form-data')

    assert File.query.filter_by(source_url='https://example.com/one.png').count() == 1


def test_an_account_over_quota_is_refused_the_page(app, env):
    client, author, community = env
    used_quota(author, app.config['FILE_UPLOAD_QUOTA'] + 1)
    uploader = as_user(app, author)

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template',
                   return_value='rendered') as render:
            response = uploader.get('/user/files/upload')

    assert response.status_code == 302
    assert render.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'exceeded your storage quota' in messages


def test_the_upload_page_renders_inside_the_quota(app, env):
    client, author, community = env
    uploader = as_user(app, author)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = uploader.get('/user/files/upload')

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


@pytest.mark.parametrize('field', [f'file{n}' for n in range(1, 11)])
def test_each_file_field_is_processed(app, env, field):
    """Ten fields: one that was left out, or read twice, would go unnoticed."""
    import io

    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)
    payload = upload_payload(token)
    payload[field] = (io.BytesIO(b'an image'), f'{field}.png')

    with patch('app.user.routes.process_upload') as upload:
        uploader.post('/user/files/upload', data=payload,
                      content_type='multipart/form-data')

    assert upload.call_args is not None
    assert upload.call_args.args[0].filename == f'{field}.png'


def test_an_upload_lands_back_where_it_started(app, env):
    """The form carries the page to return to, which must not lead off the site."""
    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    response = uploader.post(
        '/user/files/upload',
        data=upload_payload(token, referrer='https://evil.example/'),
        content_type='multipart/form-data')

    assert 'evil.example' not in response.headers['Location']


def test_a_page_url_is_media_content_typed_as_html(app, env):
    """A link post's url is a web page, so it is typed as one and a reader does not treat it as a download."""
    client, author, community = env
    a_post(community, author, 1, url='https://example.com/article.html')

    response = client.get('/u/author/feed')

    assert b'<enclosure' not in response.data
    assert b'<media:content' in response.data
    assert b'type="text/html"' in response.data


def test_a_url_with_no_recognisable_type_is_attached_untyped(app, env):
    """No type attribute, rather than an empty one."""
    client, author, community = env
    a_post(community, author, 1, url='https://example.com/whatever')

    with patch('app.rss_extras.mimetype_from_url', return_value=None):
        response = client.get('/u/author/feed')

    assert b'<media:content url="https://example.com/whatever"' in response.data
    assert b'type=""' not in response.data


def test_a_blank_url_line_creates_no_file(app, env):
    """A File row with an empty source_url is one that nothing can serve."""
    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    uploader.post('/user/files/upload',
                  data=upload_payload(token, urls='   \n\n  \n'),
                  content_type='multipart/form-data')

    assert File.query.count() == 0


def test_a_file_over_the_size_cap_is_named_too_large(app, env):
    import io

    from app.image_cap import MAX_IMAGE_UPLOAD_BYTES

    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)
    big = (io.BytesIO(b'x' * (MAX_IMAGE_UPLOAD_BYTES + 1)), 'big.png')
    with patch('app.user.routes.flash') as flashed:
        response = uploader.post('/user/files/upload',
                                 data=upload_payload(token, file1=big, urls='https://example.com/one.png'),
                                 content_type='multipart/form-data')
    assert response.status_code == 302
    assert [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list] == \
        [('big.png was not uploaded: it is too large.', 'error')]
    assert [file.source_url for file in File.query.all()] == ['https://example.com/one.png']


@pytest.mark.parametrize('content,name', [(b'not an image at all', 'photo.png'), (b'BM whatever', 'photo.bmp')],
                         ids=['undecodable', 'extension_not_allowed'])
def test_a_file_that_is_not_an_accepted_image_is_flashed_not_a_500(app, env, monkeypatch, content, name):
    """process_upload raises for an extension it does not accept, and for bytes that are not the image they claim to be.
    The member is told which file was refused, the others are still processed, and nothing of the refused one is left on
    disk.
    """
    import io
    import os

    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: 'refusedupload00')

    with patch('app.user.routes.flash') as flashed:
        response = uploader.post('/user/files/upload',
                                 data=upload_payload(token, file1=(io.BytesIO(content), name),
                                                     urls='https://example.com/one.png'),
                                 content_type='multipart/form-data')

    assert response.status_code == 302
    messages = [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list]
    assert messages == [(f'{name} was not uploaded: it is not an image of a type this site accepts.', 'error')]
    assert [file.source_url for file in File.query.all()] == ['https://example.com/one.png']
    assert not any(os.path.exists(f'app/static/media/posts/re/fu/refusedupload00{ext}') for ext in ('.png', '.bmp'))


def test_another_upload_failure_is_not_swallowed(app, env):
    """Only the refusal becomes a message."""
    import io

    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)

    with patch('app.user.routes.process_upload', side_effect=Exception('something else')):
        with pytest.raises(Exception, match='something else'):    # TESTING propagates it
            uploader.post('/user/files/upload',
                          data=upload_payload(token, file1=(io.BytesIO(b'<svg/>'), 'a.svg')),
                          content_type='multipart/form-data')


UNSANITIZABLE_SVG = (b'<!DOCTYPE svg [<!ENTITY xxe "pwned">]>'
                     b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8"/></svg>')


def test_an_svg_that_cannot_be_sanitized_is_flashed_not_a_500(app, env, monkeypatch):
    """The same message as for any refused file, for an SVG that `sanitize_svg` refuses."""
    import io
    import os

    client, author, community = env
    uploader = as_user(app, author)
    token = csrf(app, uploader)
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: 'refusedupload00')

    with patch('app.user.routes.flash') as flashed:
        response = uploader.post('/user/files/upload',
                                 data=upload_payload(token, file1=(io.BytesIO(UNSANITIZABLE_SVG), 'drawing.svg'),
                                                     urls='https://example.com/one.png'),
                                 content_type='multipart/form-data')

    assert response.status_code == 302
    messages = [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list]
    assert messages == [('drawing.svg was not uploaded: it is not an image of a type this site accepts.', 'error')]
    assert [file.source_url for file in File.query.all()] == ['https://example.com/one.png']
    assert not os.path.exists('app/static/media/posts/re/fu/refusedupload00.svg')
