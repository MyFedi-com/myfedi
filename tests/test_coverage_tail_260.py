"""Keeping a community's flair in step with the tag list its own server sends (`update_community_flair_from_tags`,
`remove_outdated_community_flair`, `find_flair_or_create`). Removing a flair row takes the label off its posts.

A row with an `ap_id` survives if that id is still listed; a row without one survives if its name is.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.activitypub.util import (find_flair_or_create, remove_outdated_community_flair,
                                  update_community_flair_from_tags)
from app.models import CommunityFlair, Post, Site
from tests.factories import (make_community, make_community_flair, make_community_member,
                             make_post, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('flairland')
    author = make_user(api_baseline.instance_local, 'flairauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


def tag(name, ap_id=None, **extra):
    """One entry of the peer's tag list, in the newer camelCase spelling."""
    entry = {'type': 'CommunityPostTag', 'preferredUsername': name}
    if ap_id is not None:
        entry['id'] = ap_id
    entry.update(extra)
    return entry


def flair_names(community):
    db.session.expire_all()
    return sorted(f.flair for f in community.flair)


class TestWhatATagListAdds:
    """Flair that `update_community_flair_from_tags` creates from a community's document."""

    def test_a_new_tag_becomes_flair(self, env):
        update_community_flair_from_tags(env.community, [tag('Spoilers')])
        db.session.commit()

        assert flair_names(env.community) == ['Spoilers']

    def test_the_colours_and_the_blur_flag_are_taken_from_the_tag(self, env):
        """`blur_images` hides images, so it is a moderation setting from another server."""
        update_community_flair_from_tags(env.community, [
            tag('Spoilers', textColor='#ffffff', backgroundColor='#000000',
                blurImages=True)])
        db.session.commit()

        flair = CommunityFlair.query.filter_by(community_id=env.community.id).one()
        assert flair.text_color == '#ffffff'
        assert flair.background_color == '#000000'
        assert flair.blur_images is True

    def test_a_tag_with_no_name_stops_the_reconciliation(self, env):
        """A tag without a name means the list cannot be trusted, so nothing is removed on its word."""
        make_community_flair(env.community, 'Existing')
        db.session.commit()

        update_community_flair_from_tags(env.community, [tag('Spoilers'), {'type': 'x'}])
        db.session.commit()

        assert 'Existing' in flair_names(env.community)

    def test_the_name_is_stripped(self, env):
        update_community_flair_from_tags(env.community, [tag('  Spoilers  ')])
        db.session.commit()

        assert flair_names(env.community) == ['Spoilers']


class TestWhatATagListRemoves:
    """Flair that a community's document no longer names, and flair that must survive it."""

    def test_flair_the_document_no_longer_names_is_removed(self, env):
        """Its own server deleted it, so it must no longer be offered here."""
        make_community_flair(env.community, 'Gone')
        db.session.commit()

        update_community_flair_from_tags(env.community, [tag('Kept')])
        db.session.commit()

        assert flair_names(env.community) == ['Kept']

    def test_flair_the_document_still_names_survives(self, env):
        """The control. The matched row is given an `ap_id` on the way, so the removal keeps it by id, not by name."""
        make_community_flair(env.community, 'Kept')
        db.session.commit()

        update_community_flair_from_tags(env.community, [tag('Kept')])
        db.session.commit()

        assert flair_names(env.community) == ['Kept']

    def test_an_ap_id_row_survives_a_rename(self, env):
        """Matched by id, so the row is updated instead of replaced, and its posts keep their label."""
        existing = make_community_flair(env.community, 'Old Name')
        existing.ap_id = 'https://peer.example/c/flairland/tag/1'
        db.session.commit()
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/f/1')
        post.flair.append(existing)
        db.session.commit()
        flair_id = existing.id

        update_community_flair_from_tags(
            env.community, [tag('New Name', ap_id='https://peer.example/c/flairland/tag/1')])
        db.session.commit()

        db.session.expire_all()
        surviving = db.session.get(CommunityFlair, flair_id)
        assert surviving is not None
        assert db.session.get(Post, post.id).flair[0].id == flair_id

    def test_a_reused_name_under_a_new_id_keeps_the_existing_row_and_its_own_id(self, env):
        """The id is looked up first, then the name. A match by name keeps the row's original `ap_id`, and the removal
        goes by the row's id, so its posts keep their label.
        """
        existing = make_community_flair(env.community, 'Spoilers')
        existing.ap_id = 'https://peer.example/c/flairland/tag/1'
        db.session.commit()
        old_id = existing.id

        update_community_flair_from_tags(
            env.community, [tag('Spoilers', ap_id='https://peer.example/c/flairland/tag/2')])
        db.session.commit()

        db.session.expire_all()
        surviving = db.session.get(CommunityFlair, old_id)
        assert surviving is not None
        assert surviving.ap_id == 'https://peer.example/c/flairland/tag/1'

    def test_an_ap_id_row_the_document_drops_entirely_is_removed(self, env):
        """Neither its id nor its name is listed."""
        existing = make_community_flair(env.community, 'Old Label')
        existing.ap_id = 'https://peer.example/c/flairland/tag/1'
        db.session.commit()
        old_id = existing.id

        update_community_flair_from_tags(
            env.community,
            [tag('Brand New', ap_id='https://peer.example/c/flairland/tag/2')])
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(CommunityFlair, old_id) is None
        assert flair_names(env.community) == ['Brand New']

    def test_a_row_with_no_ap_id_is_kept_by_name_alone(self, env):
        """Flair made here has no `ap_id`, so its name is the only key."""
        existing = make_community_flair(env.community, 'Local Flair')
        existing.ap_id = None
        db.session.commit()
        flair_id = existing.id

        update_community_flair_from_tags(
            env.community,
            [tag('Local Flair', ap_id='https://peer.example/c/flairland/tag/9')])
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(CommunityFlair, flair_id) is not None

    def test_an_empty_tag_list_removes_everything(self, env):
        """Its server has deleted all its flair."""
        make_community_flair(env.community, 'One')
        make_community_flair(env.community, 'Two')
        db.session.commit()

        update_community_flair_from_tags(env.community, [])
        db.session.commit()

        assert flair_names(env.community) == []

    def test_the_removal_pass_can_be_called_on_its_own(self, env):
        """Called directly, because after a refresh every kept row has an id and the names no longer matter."""
        keep = make_community_flair(env.community, 'Keep')
        make_community_flair(env.community, 'Drop')
        db.session.commit()

        remove_outdated_community_flair(env.community, set(), {'Keep'})
        db.session.commit()

        assert flair_names(env.community) == ['Keep']
        assert keep.id is not None
        assert CommunityFlair.query.filter_by(community_id=env.community.id).count() == 1

    def test_the_removal_both_detaches_and_deletes(self, env):
        """The row has to leave both the table and the community's collection."""
        make_community_flair(env.community, 'Drop')
        db.session.commit()

        remove_outdated_community_flair(env.community, set(), set())
        db.session.commit()

        db.session.expire_all()
        assert CommunityFlair.query.filter_by(community_id=env.community.id).count() == 0
        assert list(db.session.get(type(env.community), env.community.id).flair) == []


class TestFindFlairOrCreate:
    """Called directly, for cases the refresh does not reach (tests/test_ap_refresh_community_profile.py covers it
    through the refresh).
    """

    def test_an_existing_flair_is_found_by_name(self, env):
        existing = make_community_flair(env.community, 'Spoilers')
        db.session.commit()

        found = find_flair_or_create(tag('Spoilers'), env.community.id)

        assert found.id == existing.id

    def test_a_peer_entry_with_no_id_backfills_a_local_one(self, env):
        """The id is optional in a peer's entry, so one is derived here."""
        existing = make_community_flair(env.community, 'Spoilers')
        existing.ap_id = None
        db.session.commit()

        found = find_flair_or_create(tag('Spoilers'), env.community.id)
        db.session.commit()

        assert found.ap_id == found.get_ap_id()

    def test_an_entry_with_no_name_creates_nothing(self, env):
        """It would show as a blank label beside every post."""
        assert find_flair_or_create({'type': 'CommunityPostTag'}, env.community.id) is None
        assert CommunityFlair.query.filter_by(community_id=env.community.id).count() == 0

    def test_the_older_lemmy_spelling_is_read_too(self, env):
        """Lemmy sends snake_case names; both spellings must give the same row."""
        found = find_flair_or_create(
            {'type': 'lemmy:CommunityTag', 'display_name': 'Spoilers',
             'text_color': '#111111', 'background_color': '#222222',
             'blur_images': True},
            env.community.id)
        db.session.commit()

        assert found.flair == 'Spoilers'
        assert found.text_color == '#111111'
        assert found.background_color == '#222222'
        assert found.blur_images is True
