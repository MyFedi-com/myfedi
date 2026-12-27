"""`make_post` in app/shared/post.py: which field it takes the link from, who and what it refuses, and what it stores,
counts and undoes.

`make_post` checks the link's domain and the file's type, then passes the same input to `edit_post`, which checks
both again with the same messages. `edit_post` really runs in many tests. Where it could hide a missing check in
`make_post`, a test replaces it with a function that returns the post, or records whether it was called.

The builders for the API's dict and the web form come from tests/test_shared_post_edit.py.
"""

import os
from datetime import datetime
from types import SimpleNamespace

import time

import pytest

from flask import g

from app import db
from app.constants import (
    COMMUNITY_KIND_MICROBLOGS,
    COMMUNITY_KIND_VIDEO_CHANNEL,
    POST_TYPE_ARTICLE,
    POST_TYPE_LINK,
    POST_TYPE_VIDEO,
    POST_STATUS_PUBLISHED,
    POST_STATUS_SCHEDULED,
    SRC_API,
    SRC_WEB,
)
from app.models import Community, Domain, Post, PostVote, User, utcnow
from tests.factories import (
    bearer,
    make_community,
    make_community_member,
    make_domain,
    make_instance,
    make_site,
    make_user,
    web_ctx,
)
from tests.test_shared_post_edit import _OMIT, _Field, _api_input, _web_form
from app.utils import get_setting, set_setting, site_last_active

import app.shared.post as post_module
from app.shared.post import make_post


def seed_make_context(community_name='making'):
    """An instance, a site, a local author and a community. The author needs a private key, or `can_create_post`
    refuses them; making one is slow, so there is only one such user. `g.site` is set here because no request runs
    to set it.
    """
    instance = make_instance('local.example', software='piefed')
    site = make_site()
    author = make_user(instance, 'maker', local=True, with_keys=True)
    community = make_community(community_name, kind=COMMUNITY_KIND_MICROBLOGS if community_name == 'microblogs' else None)
    db.session.commit()
    g.site = site
    return SimpleNamespace(instance=instance, site=site, author=author,
                            community=community)


@pytest.fixture
def stub_notify(monkeypatch):
    """Replace `notify_about_post` with a recorder, and return the list of posts it was called with."""
    calls = []

    def _fake_notify_about_post(post):
        calls.append(post)

    monkeypatch.setattr(post_module, 'notify_about_post', _fake_notify_about_post)
    return calls


def test_an_article_post_is_created_through_the_web_arm(db_session, app):
    """The slug is checked because only `make_post` makes it: `edit_post` sets the title again, but never the slug."""
    s = seed_make_context()

    with web_ctx(app, s.author):
        result = make_post(_web_form(), s.community, POST_TYPE_ARTICLE, SRC_WEB)

    assert result is not None
    rows = db.session.query(Post).filter_by(community_id=s.community.id).all()
    assert len(rows) == 1
    assert rows[0].user_id == s.author.id
    assert rows[0].title == 'a title'
    assert result is rows[0]
    assert rows[0].slug.endswith('/a-title')


def test_the_api_arm_returns_the_user_id_and_the_post(db_session):
    """Another post comes first, so that the new post's id differs from the author's and the two cannot be mixed up.
    The slug shows which title `make_post` read, because `edit_post` never changes it.
    """
    s = seed_make_context()

    make_post(_api_input(title='seed post'), s.community, POST_TYPE_ARTICLE,
              SRC_API, auth=bearer(s.author))

    result = make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                        auth=bearer(s.author))

    assert isinstance(result, tuple)
    user_id, post = result
    assert user_id == s.author.id
    assert user_id != post.id
    assert post.title == 'a title'
    assert post.slug.endswith('/a-title')


def test_the_web_arm_strips_the_title_and_the_api_arm_does_not(db_session, app):
    """`edit_post` strips the title on both branches, so it is replaced here to show what `make_post` itself stored."""
    s = seed_make_context()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        api_result = make_post(_api_input(title='  spaced  '), s.community,
                                POST_TYPE_ARTICLE, SRC_API, auth=bearer(s.author))
        with web_ctx(app, s.author):
            web_post = make_post(_web_form(title='  spaced  '), s.community,
                                  POST_TYPE_ARTICLE, SRC_WEB)
    finally:
        post_module.edit_post = original_edit_post

    assert api_result[1].title == '  spaced  '
    assert web_post.title == 'spaced'


def test_a_link_post_picks_link_url_not_video_url(db_session, app):
    """Both hosts are banned, so the message names the field that was read. The post's own url would not show it,
    because `edit_post` sets that.
    """
    s = seed_make_context()
    for host in ('linkhost.example', 'videohost.example'):
        d = make_domain(host)
        d.banned = True
    db.session.commit()
    form = _web_form(link_url='https://linkhost.example/page',
                      video_url='https://videohost.example/v.mp4')

    with web_ctx(app, s.author):
        with pytest.raises(Exception, match='linkhost.example is blocked by admin'):
            make_post(form, s.community, POST_TYPE_LINK, SRC_WEB)

    assert db.session.query(Post).count() == 0


def test_a_video_post_picks_video_url_not_link_url(db_session, app):
    """The same form and hosts as the test above, with the other type."""
    s = seed_make_context()
    for host in ('linkhost.example', 'videohost.example'):
        d = make_domain(host)
        d.banned = True
    db.session.commit()
    form = _web_form(link_url='https://linkhost.example/page',
                      video_url='https://videohost.example/v.mp4')

    with web_ctx(app, s.author):
        with pytest.raises(Exception, match='videohost.example is blocked by admin'):
            make_post(form, s.community, POST_TYPE_VIDEO, SRC_WEB)

    assert db.session.query(Post).count() == 0


def test_an_article_post_reads_neither_url_field(db_session, app, stub_notify):
    """Both hosts are banned here too, so reading either field would raise."""
    s = seed_make_context()
    for host in ('linkhost.example', 'videohost.example'):
        d = make_domain(host)
        d.banned = True
    db.session.commit()
    form = _web_form(link_url='https://linkhost.example/page',
                      video_url='https://videohost.example/v.mp4')

    with web_ctx(app, s.author):
        post = make_post(form, s.community, POST_TYPE_ARTICLE, SRC_WEB)

    assert post is not None
    assert db.session.query(Post).count() == 1


def test_a_rate_limited_api_user_is_refused(db_session):
    """`extra_rate_limit_check` always returns False for now, so replacing it is the only way to reach the refusal."""
    s = seed_make_context()

    original = post_module.extra_rate_limit_check
    post_module.extra_rate_limit_check = lambda user: True
    try:
        with pytest.raises(Exception, match='rate_limited'):
            make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                      auth=bearer(s.author))
    finally:
        post_module.extra_rate_limit_check = original

    assert db.session.query(Post).count() == 0


def test_an_unverified_user_cannot_make_a_post(db_session, app):
    """Only the web branch can show this: the API refuses an unverified user's token before `make_post` checks
    anything.
    """
    s = seed_make_context()
    s.author.verified = False
    db.session.commit()

    with web_ctx(app, s.author):
        with pytest.raises(Exception, match='not permitted'):
            make_post(_web_form(), s.community, POST_TYPE_ARTICLE, SRC_WEB)

    assert db.session.query(Post).count() == 0


def test_an_ip_banned_user_cannot_make_a_post(db_session):
    """The author may otherwise post, so only the IP ban can refuse. The function is replaced in app.shared.post, which
    imported it by name.
    """
    s = seed_make_context()

    original = post_module.user_ip_banned
    post_module.user_ip_banned = lambda: True
    try:
        with pytest.raises(Exception, match='not permitted'):
            make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                      auth=bearer(s.author))
    finally:
        post_module.user_ip_banned = original

    assert db.session.query(Post).count() == 0


def test_a_post_with_no_url_skips_the_domain_check(db_session):
    """Looking a domain up creates its row, so an unchanged count shows that there was no lookup."""
    s = seed_make_context()
    before = db.session.query(Domain).count()

    make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
              auth=bearer(s.author))

    assert db.session.query(Domain).count() == before


def test_a_hostless_url_skips_the_domain_check(db_session):
    """'https:///not-a-url' passes the http(s) check but has no host. `edit_post` is replaced because it would go on to
    request the url.
    """
    s = seed_make_context()
    before = db.session.query(Domain).count()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        result = make_post(_api_input(url='https:///not-a-url'), s.community,
                            POST_TYPE_LINK, SRC_API, auth=bearer(s.author))
    finally:
        post_module.edit_post = original_edit_post

    assert result is not None
    assert db.session.query(Domain).count() == before


def test_a_banned_domain_is_refused(db_session):
    """`edit_post` is replaced because it would refuse the domain with the same message."""
    s = seed_make_context()
    domain = make_domain('banned.example')
    domain.banned = True
    db.session.commit()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        with pytest.raises(Exception, match='blocked by admin'):
            make_post(_api_input(url='https://banned.example/thing'), s.community,
                      POST_TYPE_LINK, SRC_API, auth=bearer(s.author))
    finally:
        post_module.edit_post = original_edit_post

    assert db.session.query(Post).count() == 0


def test_a_pages_dev_domain_is_refused_even_when_not_banned(db_session):
    """The setting that refuses these sites is on by default, so nobody has to ban the domain. `edit_post` is replaced
    because it would refuse the domain with the same message.
    """
    s = seed_make_context()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        with pytest.raises(Exception, match='blocked by admin'):
            make_post(_api_input(url='https://someone.pages.dev/thing'),
                      s.community, POST_TYPE_LINK, SRC_API, auth=bearer(s.author))
    finally:
        post_module.edit_post = original_edit_post

    assert db.session.query(Post).count() == 0


def test_an_ordinary_domain_is_allowed(db_session, http_mock):
    """The control for the two refusals above. `edit_post` runs, so the link is requested twice: a HEAD to see whether
    it is an image, and a GET for its preview.
    """
    s = seed_make_context()
    http_mock.head('https://clean.example/thing').respond(200, headers={'Content-Type': 'text/html'})
    http_mock.get('https://clean.example/thing').respond(200, html='<html></html>')

    user_id, post = make_post(_api_input(url='https://clean.example/thing'),
                              s.community, POST_TYPE_LINK, SRC_API,
                              auth=bearer(s.author))

    assert db.session.query(Post).count() == 1
    assert post.up_votes == 1


def test_no_uploaded_file_skips_the_extension_check(db_session):
    s = seed_make_context()

    user_id, post = make_post(_api_input(), s.community, POST_TYPE_ARTICLE,
                              SRC_API, auth=bearer(s.author))

    assert post.title == 'a title'


def test_an_uploaded_file_with_an_empty_filename_is_ignored(db_session):
    """Browsers send this for a file field left empty."""
    s = seed_make_context()

    user_id, post = make_post(_api_input(), s.community, POST_TYPE_ARTICLE,
                              SRC_API, auth=bearer(s.author),
                              uploaded_file=SimpleNamespace(filename=''))

    assert post.title == 'a title'


def test_a_disallowed_extension_is_refused(db_session):
    """`edit_post` is replaced because it would refuse the file with the same message."""
    s = seed_make_context()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        with pytest.raises(Exception, match='filetype not allowed'):
            make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                      auth=bearer(s.author),
                      uploaded_file=SimpleNamespace(filename='payload.exe'))
    finally:
        post_module.edit_post = original_edit_post

    assert db.session.query(Post).count() == 0


def test_an_allowed_image_extension_passes(db_session):
    """The control for the test above; the capitals show that case does not matter. `edit_post` is replaced because the
    stand-in for the file has no content to read.
    """
    s = seed_make_context()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        user_id, post = make_post(_api_input(), s.community, POST_TYPE_ARTICLE,
                                  SRC_API, auth=bearer(s.author),
                                  uploaded_file=SimpleNamespace(filename='pic.PNG'))
    finally:
        post_module.edit_post = original_edit_post

    assert post.title == 'a title'


def test_a_video_upload_is_refused_when_video_uploads_are_off(db_session):
    """A video is only taken as media, which this ordinary community does not hold, so it is judged as an image and
    refused. Here `allow_video_file_uploads` has its default, 'no'; the next test turns it on.
    """
    s = seed_make_context()

    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        with pytest.raises(Exception, match='filetype not allowed'):
            make_post(_api_input(), s.community, POST_TYPE_VIDEO, SRC_API,
                      auth=bearer(s.author),
                      uploaded_file=SimpleNamespace(filename='clip.mp4'))
    finally:
        post_module.edit_post = original_edit_post

    assert db.session.query(Post).count() == 0


def test_a_video_file_outside_a_video_channel_is_refused_even_with_uploads_on(db_session):
    """Uploads are on for everyone, but only a moderator of a video channel may send a video."""
    s = seed_make_context()

    set_setting('allow_video_file_uploads', 'yes')
    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        with pytest.raises(Exception, match='filetype not allowed'):
            make_post(_api_input(), s.community, POST_TYPE_VIDEO, SRC_API, auth=bearer(s.author),
                      uploaded_file=SimpleNamespace(filename='clip.mp4'))
    finally:
        post_module.edit_post = original_edit_post

    assert db.session.query(Post).count() == 0

def test_a_video_upload_is_judged_against_the_api_caller(db_session):
    """The permission asked for is that of the token's owner. There is no request here, so `current_user` could not
    give it.
    """
    s = seed_make_context()
    s.community.kind = COMMUNITY_KIND_VIDEO_CHANNEL
    make_community_member(s.author, s.community, is_moderator=True)

    set_setting('allow_video_file_uploads', 'users')
    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        make_post(_api_input(), s.community, POST_TYPE_VIDEO, SRC_API, auth=bearer(s.author),
                  uploaded_file=SimpleNamespace(filename='clip.mp4'))
    finally:
        post_module.edit_post = original_edit_post

    assert db.session.query(Post).count() == 1

def test_a_media_upload_is_not_judged_by_its_extension(db_session):
    """A media file is checked by its bytes, not by its name."""
    s = seed_make_context()
    s.community.kind = COMMUNITY_KIND_VIDEO_CHANNEL
    make_community_member(s.author, s.community, is_moderator=True)

    set_setting('allow_video_file_uploads', 'users')
    original_edit_post = post_module.edit_post
    post_module.edit_post = lambda *args, **kwargs: args[1]
    try:
        user_id, post = make_post(_api_input(), s.community, POST_TYPE_VIDEO, SRC_API, auth=bearer(s.author),
                                  uploaded_file=SimpleNamespace(filename='clip.bin'))
    finally:
        post_module.edit_post = original_edit_post

    assert post.title == 'a title'
    assert db.session.query(Post).count() == 1

def test_a_bot_authors_post_is_flagged_from_bot(db_session):
    s = seed_make_context()
    s.author.bot = True
    db.session.commit()

    user_id, post = make_post(_api_input(), s.community, POST_TYPE_ARTICLE,
                              SRC_API, auth=bearer(s.author))

    assert post.from_bot is True


def test_creating_a_post_seeds_its_author_upvote(db_session):
    """A new post starts with its author's upvote, and the vote row must back the count. The ranking depends on the
    time, so the expected value is worked out from the stored post.
    """
    s = seed_make_context()

    user_id, post = make_post(_api_input(), s.community, POST_TYPE_ARTICLE,
                              SRC_API, auth=bearer(s.author))

    assert post.up_votes == 1
    assert post.score == 1
    assert post.ranking == post.post_ranking(post.score, post.posted_at)
    assert post.ranking_scaled == int(post.ranking + s.community.scale_by())
    votes = db.session.query(PostVote).filter_by(post_id=post.id).all()
    assert len(votes) == 1
    assert votes[0].user_id == s.author.id
    assert votes[0].effect == 1


def test_creating_a_post_increments_both_counters(db_session):
    """The counters start above zero, so that setting them to 1 would fail. The author's address is '' because there is
    no request; None would mean that it was never set.
    """
    s = seed_make_context()
    s.community.post_count = 5
    s.author.post_count = 7
    db.session.commit()

    before, before_ms = utcnow(), time.time() * 1000
    make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
              auth=bearer(s.author))
    after, after_ms = utcnow(), time.time() * 1000

    db.session.refresh(s.community)
    db.session.refresh(s.author)
    assert s.community.post_count == 6
    assert s.author.post_count == 8
    assert before <= s.community.last_active <= after
    # the time the site was last active is kept in Redis, where the ETags read it
    assert before_ms - 1 <= int(site_last_active()) <= after_ms + 1
    assert before <= s.author.last_seen <= after
    assert s.author.ip_address == ''


def test_a_failing_edit_post_rolls_back_the_post_and_the_vote(db_session):
    """The post and its vote are committed before `edit_post` runs, so they have to be deleted when it fails."""
    s = seed_make_context()

    original = post_module.edit_post

    def exploding_edit_post(*args, **kwargs):
        raise Exception('edit blew up')

    post_module.edit_post = exploding_edit_post
    try:
        with pytest.raises(Exception, match='edit blew up'):
            make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                      auth=bearer(s.author))
    finally:
        post_module.edit_post = original

    assert db.session.query(Post).count() == 0
    assert db.session.query(PostVote).count() == 0


def test_a_failing_edit_post_restores_the_post_counts(db_session):
    """Otherwise every failed upload would count a post that does not exist."""
    s = seed_make_context()
    community_before = s.community.post_count
    author_before = s.author.post_count

    original = post_module.edit_post

    def exploding_edit_post(*args, **kwargs):
        raise Exception('edit blew up')

    post_module.edit_post = exploding_edit_post
    try:
        with pytest.raises(Exception, match='edit blew up'):
            make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                      auth=bearer(s.author))
    finally:
        post_module.edit_post = original

    db.session.expire_all()
    assert db.session.get(Community, s.community.id).post_count == community_before
    assert db.session.get(User, s.author.id).post_count == author_before


def test_a_failing_edit_post_re_raises_the_original_exception(db_session):
    """The caller needs the real reason, not only the clean-up."""
    s = seed_make_context()

    original = post_module.edit_post

    def exploding_edit_post(*args, **kwargs):
        raise ValueError('the specific cause')

    post_module.edit_post = exploding_edit_post
    try:
        with pytest.raises(ValueError, match='the specific cause'):
            make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                      auth=bearer(s.author))
    finally:
        post_module.edit_post = original


def test_a_published_post_notifies(db_session):
    """Compares the post itself, because the post and its author both have id 1."""
    calls = []
    s = seed_make_context()

    original = post_module.notify_about_post
    post_module.notify_about_post = lambda post: calls.append(post)
    try:
        user_id, post = make_post(_api_input(), s.community, POST_TYPE_ARTICLE,
                                  SRC_API, auth=bearer(s.author))
    finally:
        post_module.notify_about_post = original

    assert calls == [post]


def test_an_unpublished_post_does_not_notify(db_session, app, stub_notify):
    """A post scheduled for later is not published yet."""
    s = seed_make_context()
    form = _web_form(scheduled_for=datetime(2030, 1, 1, 9, 0))

    with web_ctx(app, s.author):
        post = make_post(form, s.community, POST_TYPE_ARTICLE, SRC_WEB)

    assert post.status == POST_STATUS_SCHEDULED
    assert stub_notify == []


def test_a_banned_domain_is_refused_before_any_row_is_created(db_session, app):
    """`edit_post` would refuse the domain too, but only after the post and its vote had been stored. Recording the
    calls shows that the refusal came first; an empty table does not, because a failed post is deleted again.
    """
    calls = []
    s = seed_make_context()
    d = make_domain('banned.example')
    d.banned = True
    db.session.commit()

    original = post_module.edit_post

    def recorder(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    post_module.edit_post = recorder
    try:
        with pytest.raises(Exception, match='banned.example is blocked by admin'):
            make_post(_api_input(url='https://banned.example/x'), s.community,
                      POST_TYPE_LINK, SRC_API, auth=bearer(s.author))
    finally:
        post_module.edit_post = original

    assert calls == []
    assert db.session.query(Post).count() == 0


def test_an_unbanned_domain_lets_edit_post_run(db_session, http_mock):
    """The control for the test above, with the same recorder."""
    calls = []
    s = seed_make_context()
    http_mock.head('https://ok-unbanned.example/x').respond(200, headers={'Content-Type': 'text/html'})
    http_mock.get('https://ok-unbanned.example/x').respond(200, html='<html></html>')

    original = post_module.edit_post

    def recorder(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    post_module.edit_post = recorder
    try:
        user_id, post = make_post(_api_input(url='https://ok-unbanned.example/x'),
                                  s.community, POST_TYPE_LINK, SRC_API,
                                  auth=bearer(s.author))
    finally:
        post_module.edit_post = original

    assert calls == [True]
    assert db.session.query(Post).count() == 1


def test_an_api_call_is_authorised_against_its_own_bearer_token(db_session):
    """Every other API test posts as the only user there is. The second user's token is valid, but they have no private
    key, so `can_create_post` refuses them; if the token were ignored, the author's post would go through.
    """
    s = seed_make_context()
    intruder = make_user(s.instance, 'intruder', local=True)
    db.session.commit()

    with pytest.raises(Exception, match='not permitted'):
        make_post(_api_input(), s.community, POST_TYPE_ARTICLE, SRC_API,
                  auth=bearer(intruder))

    assert db.session.query(Post).count() == 0


def test_a_video_posts_own_url_is_checked_before_edit_post_runs(db_session, app):
    """Recording the calls shows that `make_post` itself read the video's url: `edit_post` would give the same message
    later.
    """
    calls = []
    s = seed_make_context()
    for host, banned in (('okvideohost.example', False), ('badvideohost.example', True)):
        d = make_domain(host)
        d.banned = banned
    db.session.commit()
    form = _web_form(link_url='https://okvideohost.example/page',
                      video_url='https://badvideohost.example/v.mp4')

    original = post_module.edit_post

    def recorder(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    post_module.edit_post = recorder
    try:
        with web_ctx(app, s.author):
            with pytest.raises(Exception, match='badvideohost.example is blocked by admin'):
                make_post(form, s.community, POST_TYPE_VIDEO, SRC_WEB)
    finally:
        post_module.edit_post = original

    assert calls == []
    assert db.session.query(Post).count() == 0


def test_an_unbanned_video_url_lets_edit_post_run(db_session, app, http_mock):
    """The control for the test above, with the same recorder."""
    calls = []
    s = seed_make_context()
    http_mock.head('https://ok-video.example/v.mp4').respond(200, headers={'Content-Type': 'video/mp4'})
    http_mock.get('https://ok-video.example/v.mp4').respond(200, html='<html></html>')
    form = _web_form(link_url='https://unused.example/page',
                      video_url='https://ok-video.example/v.mp4')

    original = post_module.edit_post

    def recorder(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    post_module.edit_post = recorder
    try:
        with web_ctx(app, s.author):
            make_post(form, s.community, POST_TYPE_VIDEO, SRC_WEB)
    finally:
        post_module.edit_post = original

    assert calls == [True]
    assert db.session.query(Post).count() == 1


def test_a_link_posts_own_url_is_checked_before_edit_post_runs(db_session, app):
    """The same as the video test above, for a link post."""
    calls = []
    s = seed_make_context()
    for host, banned in (('badlinkhost.example', True), ('oklinkvideohost.example', False)):
        d = make_domain(host)
        d.banned = banned
    db.session.commit()
    form = _web_form(link_url='https://badlinkhost.example/page',
                      video_url='https://oklinkvideohost.example/v.mp4')

    original = post_module.edit_post

    def recorder(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    post_module.edit_post = recorder
    try:
        with web_ctx(app, s.author):
            with pytest.raises(Exception, match='badlinkhost.example is blocked by admin'):
                make_post(form, s.community, POST_TYPE_LINK, SRC_WEB)
    finally:
        post_module.edit_post = original

    assert calls == []
    assert db.session.query(Post).count() == 0
