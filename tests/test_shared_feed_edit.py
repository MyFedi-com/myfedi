"""`edit_feed` in app/shared/feed.py, through its API and web branches.

Two setup rules. The function reads `g.site`, which nothing sets in a bare test request context, so tests set it, most
of them through `_site_ctx` or `_api_ctx`. The factory called make_feed is imported as `make_feed_factory`, to keep it
apart from the production function of that name.
"""
import pytest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from flask import g

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import (Community, Feed, FeedItem, FeedJoinRequest, FeedMember, File,
                        Role, Site, SiteDomain, User, role_grant)
from app.shared.feed import edit_feed
from app.storefront import clear_domain_cache, domain_for_host
from tests.factories import (make_community, make_feed_item, make_feed_join_request,
                             make_feed_member, make_instance, make_site, make_user,
                             web_ctx)
from tests.factories import make_feed as make_feed_factory


@contextmanager
def _site_ctx(app, user):
    """`web_ctx` plus `g.site`. The Site row must exist already; `_seed` makes it."""
    with web_ctx(app, user):
        g.site = db.session.get(Site, 1)
        yield


def _burn_a_seed():
    """Use up user id 1, which `User.is_admin()` treats as an admin whatever its roles. An accidental admin would pass
    two of edit_feed's guards.
    """
    instance = make_instance('burn.piefed.local')
    burn = make_user(instance, 'burnseat')
    assert burn.id == 1
    return instance


def _make_admin(user: User) -> Role:
    """Make `user` a site admin through the built-in Admin role."""
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def _seed():
    """Two feeds with two owners, and the Site row. The second feed is there to catch a write that reaches beyond the
    edited feed. No feed id equals a user id, so a swapped id cannot pass.
    """
    instance = _burn_a_seed()
    owner = make_user(instance, 'feedowner')
    member = make_user(instance, 'feedmember')
    stranger = make_user(instance, 'stranger')
    # Four throwaway feeds, because the users take ids 1-4 in their own sequence.
    for n in range(1, 5):
        make_feed_factory(instance, name=f'idparitybreaker{n}')
    feed = make_feed_factory(instance, name='editablefeed', public=True)
    feed.user_id = owner.id
    other_feed = make_feed_factory(instance, name='someoneelsesfeed', public=True)
    other_feed.user_id = stranger.id
    make_site()
    db.session.commit()

    assert len({feed.id, other_feed.id, owner.id, member.id, stranger.id}) == 5
    return SimpleNamespace(instance=instance, owner=owner, member=member,
                           stranger=stranger, feed=feed, other_feed=other_feed)


def _form(**overrides):
    """What edit_feed's web branch reads off the form: only `.data` of each field. Uploads are separate arguments."""
    fields = {'url': 'editablefeed', 'title': 'Edited', 'public': True, 'description': '',
              'nsfw': False, 'nsfl': False, 'communities': '', 'is_instance_feed': False,
              'show_child_posts': False, 'parent_feed_id': None}
    fields.update(overrides)
    return SimpleNamespace(**{k: SimpleNamespace(data=v) for k, v in fields.items()})



def test_going_private_unsubscribes_only_this_feeds_members(app, db_session):
    """The second feed is the control: with one feed, a delete that hits every feed looks the same as one that hits
    this feed only.
    """
    s = _seed()
    make_feed_member(s.owner, s.feed, is_owner=True)
    make_feed_member(s.member, s.feed)
    make_feed_member(s.stranger, s.other_feed, is_owner=True)
    make_feed_member(s.member, s.other_feed)
    db.session.commit()
    feed_id, other_feed_id = s.feed.id, s.other_feed.id

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(public=False), s.feed, SRC_WEB)

    assert FeedMember.query.filter_by(feed_id=other_feed_id, is_owner=False).count() == 1
    assert FeedMember.query.filter_by(feed_id=other_feed_id, is_owner=True).count() == 1
    assert FeedMember.query.filter_by(feed_id=feed_id, is_owner=False).count() == 0
    assert FeedMember.query.filter_by(feed_id=feed_id, is_owner=True).count() == 1


def test_going_private_clears_this_feeds_pending_requests(app, db_session):
    """Every pending request on this feed goes, the editor's own included; a request on another feed stays."""
    s = _seed()
    make_feed_member(s.owner, s.feed, is_owner=True)
    make_feed_join_request(s.member, s.feed)
    make_feed_join_request(s.owner, s.feed)
    make_feed_join_request(s.member, s.other_feed)
    db.session.commit()
    feed_id, other_feed_id = s.feed.id, s.other_feed.id

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(public=False), s.feed, SRC_WEB)

    assert FeedJoinRequest.query.filter_by(feed_id=feed_id).count() == 0
    assert FeedJoinRequest.query.filter_by(user_id=s.member.id,
                                           feed_id=other_feed_id).count() == 1


def test_going_private_counts_only_this_feeds_members(app, db_session):
    """The owner still counts, so the answer is 1. Counting every feed would give 2 or more, and leaving owners out
    would give 0.
    """
    s = _seed()
    make_feed_member(s.owner, s.feed, is_owner=True)
    make_feed_member(s.member, s.feed)
    make_feed_member(s.stranger, s.other_feed, is_owner=True)
    make_feed_member(s.member, s.other_feed)
    db.session.commit()

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(public=False), s.feed, SRC_WEB)

    assert db.session.get(Feed, s.feed.id).subscriptions_count == 1
    assert FeedMember.query.filter_by(feed_id=s.other_feed.id).count() == 2



def test_edit_feed_refuses_a_stranger_without_writing_anything(app, db_session):
    """The commit after the refusal is the point: a check made after the fields were assigned would also raise, but the
    next commit would store the rejected values. The API route has no ownership check of its own.
    """
    s = _seed()
    stored_title = db.session.get(Feed, s.feed.id).title

    with _site_ctx(app, s.stranger):
        with pytest.raises(Exception, match='incorrect_login'):
            edit_feed(_form(title='Hijacked'), s.feed, SRC_WEB)
        assert s.feed.title == stored_title
        db.session.commit()

    assert db.session.get(Feed, s.feed.id).title == stored_title


def test_edit_feed_lets_the_owner_through(app, db_session):
    s = _seed()
    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(title='Owner edit'), s.feed, SRC_WEB)

    assert db.session.get(Feed, s.feed.id).title == 'Owner edit'


def test_edit_feed_lets_an_admin_through(app, db_session):
    s = _seed()
    _make_admin(s.stranger)
    assert s.stranger.is_admin() and s.feed.user_id != s.stranger.id

    with _site_ctx(app, s.stranger):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(title='Admin edit'), s.feed, SRC_WEB)

    assert db.session.get(Feed, s.feed.id).title == 'Admin edit'


def test_edit_feed_keeps_a_private_feed_from_an_admin(app, db_session):
    s = _seed()
    _make_admin(s.stranger)
    s.feed.public = False
    db.session.commit()
    original_title = s.feed.title

    with _site_ctx(app, s.stranger):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            with pytest.raises(Exception, match='incorrect_login'):
                edit_feed(_form(title='Admin edit', public=False), s.feed, SRC_WEB)

    db.session.rollback()
    assert db.session.get(Feed, s.feed.id).title == original_title


def test_edit_feed_from_scratch_still_checks_ownership(app, db_session):
    s = _seed()
    original_title = s.feed.title
    with _site_ctx(app, s.stranger):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            with pytest.raises(Exception, match='incorrect_login'):
                edit_feed(_form(title='No check at all'), s.feed, SRC_WEB, from_scratch=True)

    db.session.rollback()
    assert db.session.get(Feed, s.feed.id).title == original_title



def _api_payload(**overrides):
    """The dict edit_feed's API branch reads. Every key is read by index, so a missing one is a KeyError."""
    payload = {'url': 'editablefeed', 'title': 'Edited', 'public': True, 'description': '',
               'icon_url': None, 'banner_url': None, 'nsfw': False, 'nsfl': False,
               'communities': '', 'is_instance_feed': False, 'show_child_posts': False,
               'parent_feed_id': None}
    payload.update(overrides)
    return payload


def test_edit_feed_api_arm_writes_every_derived_field(app, db_session):
    """The description has a CRLF, so the markdown conversion shows. The three flags are not all the same, so a
    constant or a swap would show too.
    """
    from app.utils import piefed_markdown_to_lemmy_markdown
    s = _seed()
    raw = 'first line\r\nsecond line'

    with app.test_request_context('/'):
        g.site = db.session.get(Site, 1)
        # Both site switches default to off, and setting either flag needs its switch on.
        g.site.enable_nsfw = g.site.enable_nsfl = True
        with patch('app.shared.feed.authorise_api_user', return_value=s.owner), \
                patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_api_payload(title='API edit', description=raw, nsfw=True,
                                   show_child_posts=False), s.feed, SRC_API, auth='Bearer x')

    edited = db.session.get(Feed, s.feed.id)
    assert edited.title == 'API edit'
    assert edited.description == piefed_markdown_to_lemmy_markdown(raw) != raw
    # The HTML is built from the submitted text, not the converted one, and the two differ here.
    from app.utils import markdown_to_html
    assert edited.description_html == markdown_to_html(raw)
    assert markdown_to_html(raw) != markdown_to_html(edited.description)
    assert edited.show_posts_in_children is False
    assert edited.nsfw is True and edited.nsfl is False


@pytest.mark.parametrize('url_value, public, expected_name, rewritten', [
    ('RenamedFeed', True, 'renamedfeed', True),
    ('Renamed/ignored', True, 'renamed', True),
    ('RenamedFeed', False, 'renamedfeed/feedowner', True),
    ('', True, 'editablefeed', False),
    (None, True, 'editablefeed', False),
])
def test_edit_feed_slugifies_the_url_and_only_when_one_is_given(app, db_session, url_value,
                                                                public, expected_name,
                                                                rewritten):
    """The name is lowercased and slugified, and cut at the first '/', so re-editing a private feed does not add its
    owner suffix twice. With no url the name stays, which the web route relies on when it disables the field.
    """
    s = _seed()
    assert 'feedowner' not in 'renamedfeed'

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(url=url_value, public=public), s.feed, SRC_WEB)

    edited = db.session.get(Feed, s.feed.id)
    assert edited.name == expected_name
    # The factory never sets machine_name, so None means it was left alone.
    assert edited.machine_name == (expected_name if rewritten else None)


@pytest.mark.parametrize('parent_given', [True, False, 'zero'])
def test_edit_feed_sets_parent_feed_id_only_when_one_is_given(app, db_session, parent_given):
    """A parent id of 0 means "no parent" and must be stored as None, not 0."""
    s = _seed()
    parent = s.other_feed if parent_given is True else None
    given = parent.id if parent else (0 if parent_given == 'zero' else None)

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(parent_feed_id=given), s.feed, SRC_WEB)

    edited = db.session.get(Feed, s.feed.id)
    if parent_given is True:
        assert edited.parent_feed_id == parent.id != edited.id
    else:
        assert edited.parent_feed_id is None


def test_edit_feed_renaming_leaves_the_activitypub_identity_behind(app, db_session):
    """The seeded feed is a remote one (its host is not this server), and a remote feed's URLs are its own server's.
    tests/test_shared_feed_identity.py covers the local feed, whose URLs follow the rename.
    """
    s = _seed()
    before = (s.feed.ap_profile_id, s.feed.ap_public_url, s.feed.ap_followers_url)

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(url='renamedfeed'), s.feed, SRC_WEB)

    edited = db.session.get(Feed, s.feed.id)
    assert edited.name == 'renamedfeed'
    assert edited.ap_profile_id == before[0]
    assert edited.ap_public_url == before[1]
    assert edited.ap_followers_url == before[2]
    assert 'editablefeed' in edited.ap_profile_id



def _attach_icon(feed, source_url='https://example.test/old-icon.png'):
    """Give `feed` a real File as its icon and return it. edit_feed reads the file's URLs, so a bare id will not do."""
    file = File(source_url=source_url, file_path='app/static/media/feeds/old-icon.png')
    db.session.add(file)
    db.session.commit()
    feed.icon_id = file.id
    db.session.commit()
    return file


def _attach_banner(feed, source_url='https://example.test/old-banner.png'):
    """The banner twin of `_attach_icon`."""
    file = File(source_url=source_url, file_path='app/static/media/feeds/old-banner.png')
    db.session.add(file)
    db.session.commit()
    feed.image_id = file.id
    db.session.commit()
    return file


@contextmanager
def _api_ctx(app, user):
    """A request context for the API branch, with `user` as the caller and both NSFW switches on. The image tests use
    this branch because it takes image URLs from the payload; the web branch only takes uploads.
    """
    with app.test_request_context('/'):
        g.site = db.session.get(Site, 1)
        g.site.enable_nsfw = g.site.enable_nsfl = True
        with patch('app.shared.feed.authorise_api_user', return_value=user):
            yield


def test_edit_feed_api_refuses_to_rename_a_feed_with_subscribers(app, db_session):
    """The refusal comes before anything is written."""
    s = _seed()
    s.feed.subscriptions_count = 2
    db.session.commit()

    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            with pytest.raises(Exception, match='feed_has_subscribers'):
                edit_feed(_api_payload(url='renamedfeed', title='Not saved'), s.feed, SRC_API, auth='Bearer x')

    db.session.expire_all()
    edited = db.session.get(Feed, s.feed.id)
    assert edited.name == 'editablefeed'
    assert edited.title != 'Not saved'


def test_edit_feed_keeping_the_name_of_a_feed_with_subscribers_is_allowed(app, db_session):
    s = _seed()
    s.feed.subscriptions_count = 2
    db.session.commit()

    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_api_payload(title='Saved'), s.feed, SRC_API, auth='Bearer x')

    assert db.session.get(Feed, s.feed.id).title == 'Saved'


@pytest.mark.parametrize('attach, incoming, expect_replaced', [
    (None, 'https://example.test/new-icon.png', True),
    ('source', 'https://example.test/old-icon.png', False),
    ('medium', 'MEDIUM', False),
    ('source', 'https://example.test/new-icon.png', True),
])
def test_edit_feed_replaces_the_icon_only_when_the_url_really_changed(
        app, db_session, attach, incoming, expect_replaced):
    """The icon counts as unchanged when the URL matches its source or its medium size: a client sends back whichever
    one it was shown. The size arguments are asserted because they are what tells the icon's block from the
    banner's.
    """
    s = _seed()
    existing = _attach_icon(s.feed) if attach else None
    if incoming == 'MEDIUM':
        incoming = existing.medium_url()
    before_icon_id = s.feed.icon_id

    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=True), \
                patch('app.shared.feed.make_image_sizes') as sizer, \
                patch('app.models.File.delete_from_disk') as unlink:
            edit_feed(_api_payload(icon_url=incoming), s.feed, SRC_API, auth='Bearer x')

    edited = db.session.get(Feed, s.feed.id)
    if expect_replaced:
        # The feed keeps the icon it was given, and the old row and file go.
        assert edited.icon_id == File.query.filter_by(source_url=incoming).one().id
        assert sizer.call_args.args == (edited.icon_id, 40, 250, 'feeds', False)
        assert unlink.call_count == (1 if attach else 0)
        if attach:
            assert db.session.get(File, before_icon_id) is None
    else:
        assert edited.icon_id == before_icon_id
        assert sizer.call_count == 0
        assert unlink.call_count == 0


@pytest.mark.parametrize('attach, incoming, expect_replaced', [
    (None, 'https://example.test/new-banner.png', True),
    ('source', 'https://example.test/old-banner.png', False),
    ('medium', 'MEDIUM', False),
    ('source', 'https://example.test/new-banner.png', True),
])
def test_edit_feed_replaces_the_banner_only_when_the_url_really_changed(
        app, db_session, attach, incoming, expect_replaced):
    """The banner twin, kept separate because the two blocks clean up the old file differently."""
    s = _seed()
    existing = _attach_banner(s.feed) if attach else None
    if incoming == 'MEDIUM':
        incoming = existing.medium_url()
    before_image_id = s.feed.image_id

    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=True), \
                patch('app.shared.feed.make_image_sizes') as sizer, \
                patch('app.models.File.delete_from_disk') as unlink:
            edit_feed(_api_payload(banner_url=incoming), s.feed, SRC_API, auth='Bearer x')

    edited = db.session.get(Feed, s.feed.id)
    if expect_replaced:
        assert edited.image_id != before_image_id
        assert db.session.get(File, edited.image_id).source_url == incoming
        assert sizer.call_args.args == (edited.image_id, 878, 1600, 'feeds', False)
        assert unlink.call_count == (1 if attach else 0)
        if attach:
            assert db.session.get(File, before_image_id) is None
    else:
        assert edited.image_id == before_image_id
        assert sizer.call_count == 0
        assert unlink.call_count == 0


@pytest.mark.parametrize('is_image', [True, False])
def test_edit_feed_stores_an_icon_only_when_the_url_is_one(app, db_session, is_image):
    s = _seed()
    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=is_image), \
                patch('app.shared.feed.make_image_sizes'), \
                patch('app.models.File.delete_from_disk'):
            edit_feed(_api_payload(icon_url='https://example.test/thing'), s.feed,
                      SRC_API, auth='Bearer x')

    assert (db.session.get(Feed, s.feed.id).icon_id is not None) is is_image


def test_edit_feed_from_scratch_stores_the_icon_without_consulting_the_detector(app, db_session):
    """With `from_scratch` the change detection is skipped, so the image is stored because of the flag alone. The old
    row and its file are removed as well, or nothing would refer to the file any more.
    """
    s = _seed()
    existing = _attach_icon(s.feed)
    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=True), \
                patch('app.shared.feed.make_image_sizes'), \
                patch('app.models.File.delete_from_disk') as unlink:
            edit_feed(_api_payload(icon_url='https://example.test/scratch.png'), s.feed,
                      SRC_API, auth='Bearer x', from_scratch=True)

    edited = db.session.get(Feed, s.feed.id)
    assert edited.icon_id != existing.id
    assert db.session.get(File, existing.id) is None
    assert unlink.call_count == 1


def test_edit_feed_cannot_be_given_an_old_file_id_whose_row_has_vanished(app, db_session):
    """Shows why edit_feed's `if remove_file:` check on the old banner cannot be made to fail. Deleting the icon's File
    clears the feed's icon_id through the ORM, and the database refuses to delete a banner's File that is still in
    use, so an image id without a row cannot be set up.
    """
    from sqlalchemy.exc import IntegrityError
    s = _seed()

    icon = _attach_icon(s.feed)
    icon_id = icon.id
    db.session.delete(icon)
    db.session.commit()
    assert db.session.get(File, icon_id) is None
    assert db.session.get(Feed, s.feed.id).icon_id is None

    banner = _attach_banner(s.feed)
    banner_id = banner.id
    db.session.delete(banner)
    with pytest.raises(IntegrityError, match='feed_image_id_fkey'):
        db.session.commit()
    db.session.rollback()
    assert db.session.get(File, banner_id) is not None



@pytest.mark.parametrize('site_nsfw, site_nsfl', [(True, True), (False, False)])
def test_edit_feed_clears_the_nsfw_flags_whatever_the_site_allows(
        app, db_session, site_nsfw, site_nsfl):
    """Clearing a flag is always allowed; only setting it needs the site's switch. Otherwise an owner could not clear a
    feed flagged before the switch was turned off.
    """
    s = _seed()
    s.feed.nsfw = True
    s.feed.nsfl = True
    db.session.commit()

    with _site_ctx(app, s.owner):
        g.site.enable_nsfw = site_nsfw
        g.site.enable_nsfl = site_nsfl
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(nsfw=False, nsfl=False), s.feed, SRC_WEB)

    edited = db.session.get(Feed, s.feed.id)
    assert edited.nsfw is False
    assert edited.nsfl is False


def test_edit_feed_cannot_set_the_nsfw_flags_while_the_site_disables_them(app, db_session):
    s = _seed()
    s.feed.nsfw = False
    s.feed.nsfl = False
    db.session.commit()

    with _site_ctx(app, s.owner):
        g.site.enable_nsfw = False
        g.site.enable_nsfl = False
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(nsfw=True, nsfl=True), s.feed, SRC_WEB)

    edited = db.session.get(Feed, s.feed.id)
    assert edited.nsfw is False
    assert edited.nsfl is False


@pytest.mark.parametrize('was_public, now_public, expect_block', [
    (True, False, True),
    (True, True, False),
    (False, True, False),
    (False, False, False),
])
def test_edit_feed_clears_the_members_only_on_the_public_to_private_transition(
        app, db_session, was_public, now_public, expect_block):
    """Only the change from public to private removes members; all four combinations are tried."""
    s = _seed()
    s.feed.public = was_public
    make_feed_member(s.owner, s.feed, is_owner=True)
    make_feed_member(s.member, s.feed)
    db.session.commit()

    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(public=now_public), s.feed, SRC_WEB)

    remaining = FeedMember.query.filter_by(feed_id=s.feed.id, is_owner=False).count()
    assert remaining == (0 if expect_block else 1)
    assert db.session.get(Feed, s.feed.id).public is now_public


@pytest.mark.parametrize('is_admin', [True, False])
def test_edit_feed_lets_only_an_admin_change_the_instance_feed_flag(app, db_session, is_admin):
    """The feed first submits True, then False, because the admin must be able to clear the flag as well as set it. The
    cache clear is asserted as a call: the tests run with a null cache.
    """
    s = _seed()
    editor = s.owner
    if is_admin:
        _make_admin(editor)
    assert editor.is_admin() is is_admin

    with _site_ctx(app, editor):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.cache.delete_memoized') as bust:
            edit_feed(_form(is_instance_feed=True), s.feed, SRC_WEB)

    assert db.session.get(Feed, s.feed.id).is_instance_feed is is_admin
    # Found by its argument, not a call count, because the header image's cache is cleared here too.
    from app.utils import menu_instance_feeds
    busted = [call.args[0] for call in bust.call_args_list]
    assert (menu_instance_feeds in busted) is is_admin

    feed = db.session.get(Feed, s.feed.id)
    feed.is_instance_feed = True
    db.session.commit()
    with _site_ctx(app, editor):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            edit_feed(_form(is_instance_feed=False), feed, SRC_WEB)
    assert db.session.get(Feed, s.feed.id).is_instance_feed is not is_admin


def test_edit_feed_adds_and_removes_communities_by_the_set_difference(app, db_session):
    """Only the dispatch is tested, so both lookups are patched. Id 62 is in both sets and must be neither added nor
    removed.
    """
    s = _seed()
    with _site_ctx(app, s.owner):
        with patch('app.shared.feed.existing_communities', return_value=[61, 62]) as existing, \
                patch('app.shared.feed.form_communities_to_ids',
                      return_value={62, 63}) as resolver, \
                patch('app.shared.feed._feed_add_community') as adder, \
                patch('app.shared.feed._feed_remove_community') as remover:
            edit_feed(_form(communities='!a@b\n!c@d'), s.feed, SRC_WEB)

    assert existing.call_args.args == (s.feed.id,)
    assert resolver.call_args.args == ('!a@b\n!c@d',)
    assert adder.call_count == 1
    assert adder.call_args.args == (63, 0, s.feed.id, s.owner.id)
    assert remover.call_count == 1
    assert remover.call_args.args == (61, s.feed.id)
    assert len({61, 62, 63, s.feed.id, s.owner.id}) == 5


@pytest.mark.parametrize('is_image', [True, False])
def test_edit_feed_stores_a_banner_only_when_the_url_is_one(app, db_session, is_image):
    s = _seed()
    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=is_image), \
                patch('app.shared.feed.make_image_sizes'), \
                patch('app.models.File.delete_from_disk'):
            edit_feed(_api_payload(banner_url='https://example.test/thing'), s.feed,
                      SRC_API, auth='Bearer x')

    assert (db.session.get(Feed, s.feed.id).image_id is not None) is is_image


def test_edit_feed_from_scratch_removes_the_old_banner_row(app, db_session):
    s = _seed()
    existing = _attach_banner(s.feed)
    old_id = existing.id

    with _api_ctx(app, s.owner):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=True), \
                patch('app.shared.feed.make_image_sizes'), \
                patch('app.models.File.delete_from_disk') as unlink:
            edit_feed(_api_payload(banner_url='https://example.test/scratch-banner.png'),
                      s.feed, SRC_API, auth='Bearer x', from_scratch=True)

    edited = db.session.get(Feed, s.feed.id)
    assert edited.image_id != old_id
    assert db.session.get(File, old_id) is None
    assert unlink.call_count == 1


@contextmanager
def _api_ctx_on(app, user, host):
    """`_api_ctx`, served as the storefront `host`. abc.onion is registered beside the canonical host."""
    if SiteDomain.query.filter_by(domain='test.piefed.local').first() is None:   # the canonical host stays served
        db.session.add(SiteDomain(domain='test.piefed.local', scheme='https', is_primary=True))
    db.session.add(SiteDomain(domain='abc.onion', scheme='http', federates=False))
    db.session.commit()
    clear_domain_cache()
    try:
        with app.test_request_context(base_url=f'http://{host}'):
            g.storefront = domain_for_host(host)
            g.site = db.session.get(Site, 1)
            g.site.enable_nsfw = g.site.enable_nsfl = True
            with patch('app.shared.feed.authorise_api_user', return_value=user):
                yield
    finally:
        clear_domain_cache()


@pytest.mark.parametrize('field', ['icon_url', 'banner_url'])
@pytest.mark.parametrize('request_host, sent_origin', [
    ('abc.onion', 'https://test.piefed.local'),     # read on the clearnet, edited on the onion
    ('test.piefed.local', 'http://abc.onion'),      # read on the onion, edited on the clearnet
])
def test_edit_feed_keeps_an_upload_named_on_another_storefront(app, db_session, field, request_host, sent_origin):
    s = _seed()
    existing = (_attach_icon if field == 'icon_url' else _attach_banner)(s.feed, source_url=None)
    sent = f"{sent_origin}/static/media/feeds/{'old-icon' if field == 'icon_url' else 'old-banner'}.png"

    with _api_ctx_on(app, s.owner, request_host):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', side_effect=lambda url: pytest.fail(f'refetched {url}')), \
                patch('app.models.File.delete_from_disk') as unlink:
            edit_feed(_api_payload(**{field: sent}), s.feed, SRC_API, auth='Bearer x')

    edited = db.session.get(Feed, s.feed.id)
    assert (edited.icon_id if field == 'icon_url' else edited.image_id) == existing.id
    assert unlink.call_count == 0
    assert db.session.get(File, existing.id).source_url is None


def test_edit_feed_stores_a_new_image_named_on_the_onion_canonically(app, db_session):
    s = _seed()
    with _api_ctx_on(app, s.owner, 'abc.onion'):
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.is_image_url', return_value=True), \
                patch('app.shared.feed.make_image_sizes'):
            edit_feed(_api_payload(icon_url='http://abc.onion/static/media/feeds/new.png'), s.feed, SRC_API,
                      auth='Bearer x')

    assert db.session.get(File, db.session.get(Feed, s.feed.id).icon_id).source_url == \
        'https://test.piefed.local/static/media/feeds/new.png'
