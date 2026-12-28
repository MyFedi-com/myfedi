"""`find_flair_or_create` resolves a peer's flair dict to a CommunityFlair, or creates one in the community.

It looks up by `id` (the ap_id) in any community, then by name in the one given: `preferredUsername`, or `display_name`
when there is none. A row found is updated from the dict; otherwise a new one is built from it, named by `display_name`
first.

Colours and blur come in snake_case or camelCase. The update and the create read them in separate code, so each spelling
is tested alone in both: with both present the second would never be read.
"""
import pytest

from app import db
from app.activitypub.util import find_flair_or_create, remote_flair_color
from app.models import CommunityFlair
from app.utils import get_task_session
from tests.factories import make_community, make_community_flair, seed_community_owner


class TestApIdLookup:
    def test_found_by_ap_id_returns_existing_row_without_creating_a_second(self, app, db_session):
        seed_community_owner()
        community = make_community('apidlookup')
        existing = make_community_flair(community, name='spoiler', ap_id='https://peer.example/tag/1')
        result = find_flair_or_create({'id': existing.ap_id}, community.id)
        db.session.commit()
        assert result.id == existing.id
        rows = CommunityFlair.query.filter_by(community_id=community.id).all()
        assert len(rows) == 1


class TestPreferredUsernameLookup:
    def test_found_by_preferred_username_when_no_id_key_present(self, app, db_session):
        """The row has an ap_id already, so the backfill (TestMissingIdKeyOnTheBackfill) stays out of the way."""
        seed_community_owner()
        community = make_community('usernamelookup')
        existing = make_community_flair(community, name='nsfw', ap_id='https://peer.example/tag/2')
        result = find_flair_or_create({'preferredUsername': 'nsfw'}, community.id)
        assert result.id == existing.id


class TestDisplayNameLookup:
    def test_found_by_display_name_when_no_id_or_preferred_username_present(self, app, db_session):
        seed_community_owner()
        community = make_community('displaynamelookup')
        existing = make_community_flair(community, name='meta', ap_id='https://peer.example/tag/3')
        result = find_flair_or_create({'display_name': 'meta'}, community.id)
        assert result.id == existing.id


class TestLookupPriority:
    def test_ap_id_lookup_wins_over_preferred_username_when_both_would_match(self, app, db_session):
        seed_community_owner()
        community = make_community('apidwins')
        by_id = make_community_flair(community, name='decoy', ap_id='https://peer.example/tag/byid')
        by_username = make_community_flair(community, name='usernamematch', ap_id='https://peer.example/tag/byusername')
        result = find_flair_or_create({'id': by_id.ap_id, 'preferredUsername': 'usernamematch'}, community.id)
        assert result.id == by_id.id
        assert result.id != by_username.id

    def test_preferred_username_lookup_wins_over_display_name_when_both_would_match(self, app, db_session):
        seed_community_owner()
        community = make_community('usernamewins')
        by_username = make_community_flair(community, name='usernamematch2', ap_id='https://peer.example/tag/u2')
        by_displayname = make_community_flair(community, name='displaymatch2', ap_id='https://peer.example/tag/d2')
        result = find_flair_or_create(
            {'preferredUsername': 'usernamematch2', 'display_name': 'displaymatch2'}, community.id)
        assert result.id == by_username.id
        assert result.id != by_displayname.id


class TestNotFoundCreatesNewFlair:
    def test_no_match_creates_new_flair_from_display_name(self, app, db_session):
        seed_community_owner()
        community = make_community('createfromdisplay')
        result = find_flair_or_create({'display_name': 'brand new'}, community.id)
        db.session.commit()
        assert result is not None
        assert result.flair == 'brand new'
        assert result.community_id == community.id
        persisted = CommunityFlair.query.filter_by(community_id=community.id).one()
        assert persisted.id == result.id

    def test_no_match_creates_new_flair_from_preferred_username_alone(self, app, db_session):
        seed_community_owner()
        community = make_community('createfromusername')
        result = find_flair_or_create({'preferredUsername': 'username only'}, community.id)
        db.session.commit()
        assert result is not None
        assert result.flair == 'username only'
        assert result.community_id == community.id

    def test_display_name_takes_priority_over_preferred_username_for_new_flair_text(self, app, db_session):
        seed_community_owner()
        community = make_community('createpriority')
        result = find_flair_or_create(
            {'display_name': 'display wins', 'preferredUsername': 'username loses'}, community.id)
        assert result.flair == 'display wins'

    def test_neither_display_name_nor_preferred_username_present_returns_none_and_creates_nothing(self, app, db_session):
        seed_community_owner()
        community = make_community('createnothing')
        result = find_flair_or_create({'text_color': 'red'}, community.id)
        assert result is None
        assert CommunityFlair.query.filter_by(community_id=community.id).count() == 0


class TestWhitespaceInThePeersFlairName:
    """Peers pad names; each place that reads one strips it, in the lookup, the update and the create."""

    def test_a_padded_preferred_username_finds_the_unpadded_row(self, app, db_session):
        """Without the strip the lookup would miss, and a second row would be added."""
        seed_community_owner()
        community = make_community('paddedusernamelookup')
        existing = make_community_flair(community, name='spoiler', ap_id='https://peer.example/tag/pad1')
        result = find_flair_or_create({'preferredUsername': ' spoiler '}, community.id)
        db.session.commit()
        assert result.id == existing.id
        assert CommunityFlair.query.filter_by(community_id=community.id).count() == 1

    def test_a_padded_display_name_finds_the_unpadded_row(self, app, db_session):
        seed_community_owner()
        community = make_community('paddeddisplaylookup')
        existing = make_community_flair(community, name='meta', ap_id='https://peer.example/tag/pad2')
        result = find_flair_or_create({'display_name': '  meta\t'}, community.id)
        db.session.commit()
        assert result.id == existing.id
        assert CommunityFlair.query.filter_by(community_id=community.id).count() == 1

    def test_a_new_flair_is_created_with_its_name_stripped(self, app, db_session):
        seed_community_owner()
        community = make_community('paddedcreate')
        result = find_flair_or_create({'display_name': ' brand new '}, community.id)
        db.session.commit()
        assert result.flair == 'brand new'
        persisted = CommunityFlair.query.filter_by(community_id=community.id).one()
        assert persisted.flair == 'brand new'

    def test_the_update_path_writes_the_name_back_stripped(self, app, db_session):
        """A second delivery of the same padded name must not change the stored one back to ' spoiler '."""
        seed_community_owner()
        community = make_community('unstrippedupdate')
        created = find_flair_or_create({'display_name': ' spoiler '}, community.id)
        db.session.commit()
        assert created.flair == 'spoiler', 'the create path strips'

        updated = find_flair_or_create(
            {'display_name': ' spoiler ', 'id': 'https://peer.example/tag/pad3'}, community.id)
        db.session.commit()
        assert updated.id == created.id, 'the lookup strips, so the same row is found'
        assert updated.flair == 'spoiler', 'the update path strips'
        assert CommunityFlair.query.filter_by(community_id=community.id).one().flair == 'spoiler'

    def test_the_update_paths_preferred_username_arm_is_stripped_too(self, app, db_session):
        """Without a `display_name`, the update takes the name from `preferredUsername`."""
        seed_community_owner()
        community = make_community('unstrippedusernameupdate')
        existing = make_community_flair(community, name='nsfw', ap_id='https://peer.example/tag/pad4')
        result = find_flair_or_create({'id': existing.ap_id, 'preferredUsername': ' nsfw '}, community.id)
        db.session.commit()
        assert result.id == existing.id
        assert result.flair == 'nsfw'


class TestSessionParameter:
    def test_session_parameter_passed_explicitly_works_same_as_default(self, app, db_session):
        seed_community_owner()
        community = make_community('explicitsession')
        result = find_flair_or_create({'display_name': 'viaexplicitsession'}, community.id, session=db.session)
        db.session.commit()
        assert result is not None
        assert result.flair == 'viaexplicitsession'
        assert CommunityFlair.query.filter_by(community_id=community.id, flair='viaexplicitsession').count() == 1


class TestSpellingPairsOnTheUpdateBlock:
    """The row found takes its colours and blur from whichever spelling is present."""

    def test_snake_case_spellings_update_the_existing_flair(self, app, db_session):
        seed_community_owner()
        community = make_community('snakeupdate')
        existing = make_community_flair(community, name='snaketarget', ap_id='https://peer.example/tag/snake')
        result = find_flair_or_create({
            'id': existing.ap_id,
            'text_color': '#111111',
            'background_color': '#222222',
            'blur_images': True,
        }, community.id)
        assert result.text_color == '#111111'
        assert result.background_color == '#222222'
        assert result.blur_images is True

    def test_camel_case_spellings_update_the_existing_flair(self, app, db_session):
        seed_community_owner()
        community = make_community('camelupdate')
        existing = make_community_flair(community, name='cameltarget', ap_id='https://peer.example/tag/camel')
        result = find_flair_or_create({
            'id': existing.ap_id,
            'textColor': '#333333',
            'backgroundColor': '#444444',
            'blurImages': True,
        }, community.id)
        assert result.text_color == '#333333'
        assert result.background_color == '#444444'
        assert result.blur_images is True


class TestSpellingPairsOnTheCreateBlock:
    """A new row takes its colours and blur from whichever spelling is present."""

    def test_snake_case_spellings_are_used_for_the_new_flair(self, app, db_session):
        seed_community_owner()
        community = make_community('snakecreate')
        result = find_flair_or_create({
            'display_name': 'snakenew',
            'text_color': '#555555',
            'background_color': '#666666',
            'blur_images': True,
        }, community.id)
        db.session.commit()
        assert result.text_color == '#555555'
        assert result.background_color == '#666666'
        assert result.blur_images is True

    def test_camel_case_spellings_are_used_for_the_new_flair(self, app, db_session):
        seed_community_owner()
        community = make_community('camelcreate')
        result = find_flair_or_create({
            'display_name': 'camelnew',
            'textColor': '#777777',
            'backgroundColor': '#888888',
            'blurImages': True,
        }, community.id)
        db.session.commit()
        assert result.text_color == '#777777'
        assert result.background_color == '#888888'
        assert result.blur_images is True


class TestApIdBackfill:
    """Runs only for a row that was found and has no ap_id yet, so one found by name."""

    def test_ap_id_is_set_from_flairs_id_when_the_existing_flair_has_none(self, app, db_session):
        seed_community_owner()
        community = make_community('apidbackfill')
        existing = make_community_flair(community, name='backfillme', ap_id=None)
        result = find_flair_or_create(
            {'id': 'https://peer.example/tag/backfilled', 'preferredUsername': 'backfillme'}, community.id)
        assert result.id == existing.id
        assert result.ap_id == 'https://peer.example/tag/backfilled'

    def test_ap_id_is_derived_via_get_ap_id_when_flairs_id_is_falsy(self, app, db_session):
        seed_community_owner()
        community = make_community('apidderived')
        existing = make_community_flair(community, name='deriveme', ap_id=None)
        result = find_flair_or_create({'id': '', 'preferredUsername': 'deriveme'}, community.id)
        assert result.id == existing.id
        assert result.ap_id == community.local_url() + f"/tag/{existing.id}"


class TestMissingIdKeyOnTheBackfill:
    """An entry without an `id` that matches a row without an ap_id: the ap_id is derived here, and logged, and
    the flair is kept.

    Lemmy's legacy `lemmy:tagsForPosts` entries carry no id, and `refresh_community_profile_task` commits the
    community before it reads them, so an exception here would leave a half-applied refresh.
    """

    def test_an_entry_with_no_id_key_derives_the_ap_id_instead_of_raising(self, app, db_session, caplog):
        """The log level is INFO on purpose: nothing the peer sent is dropped, only its missing id replaced."""
        seed_community_owner()
        community = make_community('missingidbackfill')
        existing = make_community_flair(community, name='noidkey', ap_id=None)
        with caplog.at_level('INFO'):
            result = find_flair_or_create({'preferredUsername': 'noidkey'}, community.id)
        db.session.commit()
        assert result.id == existing.id
        assert result.ap_id == community.local_url() + f"/tag/{existing.id}"
        assert CommunityFlair.query.filter_by(community_id=community.id).count() == 1

        substitutions = [r for r in caplog.records
                         if 'find_flair_or_create' in r.getMessage()]
        assert len(substitutions) == 1
        assert substitutions[0].levelname == 'INFO'
        assert "'noidkey'" in substitutions[0].getMessage()
        assert f'community {community.id}' in substitutions[0].getMessage()
        assert "supplies no usable 'id'" in substitutions[0].getMessage()
        assert 'deriving a local ap_id instead' in substitutions[0].getMessage()

    def test_two_entries_sharing_a_name_under_autoflush_derive_a_local_ap_id(self, app, db_session):
        """The session `refresh_community_profile_task` uses has autoflush on, so the second 'Discussion' finds
        the row the first one added, which has no ap_id. Two rows are left: neither lost, nor duplicated.
        """
        seed_community_owner()
        community = make_community('autoflushbackfill')
        entries = [{'display_name': 'Discussion'},
                   {'display_name': 'Discussion'},
                   {'display_name': 'Meta'}]

        session = get_task_session()
        try:
            returned = [find_flair_or_create(entry, community.id, session) for entry in entries]
            session.commit()
        finally:
            session.close()

        assert all(flair is not None for flair in returned)
        db.session.rollback()
        rows = CommunityFlair.query.filter_by(community_id=community.id) \
            .order_by(CommunityFlair.flair).all()
        assert [row.flair for row in rows] == ['Discussion', 'Meta']
        discussion, meta = rows
        # The entry that created its own row never reaches the backfill, so its ap_id stays null.
        assert discussion.ap_id == community.local_url() + f"/tag/{discussion.id}"
        assert meta.ap_id is None

    def test_the_same_two_entries_under_autoflush_off_create_one_row(self, app, db_session):
        """On the default session autoflush is off, so the first entry's row is pending and a query cannot see
        it. The lookup also searches the session's pending rows, or a second 'Discussion' would be created. A
        pending row has no database id to derive an ap_id from, so its ap_id stays null.
        """
        seed_community_owner()
        community = make_community('noautoflushbackfill')
        entries = [{'display_name': 'Discussion'},
                   {'display_name': 'Discussion'},
                   {'display_name': 'Meta'}]

        returned = [find_flair_or_create(entry, community.id) for entry in entries]
        db.session.commit()

        assert all(flair is not None for flair in returned)
        assert returned[0] is returned[1]
        rows = CommunityFlair.query.filter_by(community_id=community.id).all()
        assert sorted(row.flair for row in rows) == ['Discussion', 'Meta']
        assert all(row.ap_id is None for row in rows)


class TestRemoteFlairColoursAreHexOnly:
    """A peer's flair colour goes into the style attribute of every page that shows the flair. Jinja escapes it
    for HTML, not for CSS, so anything but a #hex colour would let a peer add CSS of its own. Such a colour
    counts as missing.
    """

    INJECTED = 'red; background-image: url(https://tracker.example/p.gif)'

    def test_a_non_hex_colour_creates_the_flair_with_no_colour(self, app, db_session):
        seed_community_owner()
        community = make_community('cssinjectcreate')
        result = find_flair_or_create({
            'display_name': 'injected',
            'text_color': self.INJECTED,
            'backgroundColor': '#abc\n',
        }, community.id)
        db.session.commit()
        assert result.text_color == ''
        assert result.background_color == ''

    def test_a_non_hex_colour_leaves_the_existing_colour_alone(self, app, db_session):
        seed_community_owner()
        community = make_community('cssinjectupdate')
        existing = make_community_flair(community, name='kept', ap_id='https://peer.example/tag/kept',
                                        text_color='#010101', background_color='#020202')
        result = find_flair_or_create({
            'id': existing.ap_id,
            'textColor': self.INJECTED,
            'background_color': 12,
        }, community.id)
        assert result.text_color == '#010101'
        assert result.background_color == '#020202'

    def test_a_valid_snake_case_colour_wins_over_the_camel_case_one(self, app, db_session):
        seed_community_owner()
        community = make_community('cssinjectboth')
        result = find_flair_or_create({
            'display_name': 'both',
            'text_color': '#123',
            'textColor': '#456',
        }, community.id)
        db.session.commit()
        assert result.text_color == '#123'

    def test_an_entry_that_is_not_an_object_has_no_colour(self):
        # update_community_flair_from_tags hands each 'tag' entry over unchecked.
        assert remote_flair_color(['text_color', '#fff'], 'text_color', 'textColor') is None


class TestANameThatIsNotText:
    """The peer's JSON may hold any type under a name key. Such a name is passed over for the other key, or counts as
    none."""

    @pytest.mark.parametrize('name', [5, None, ['spoiler'], {'en': 'spoiler'}])
    @pytest.mark.parametrize('key', ['preferredUsername', 'display_name'])
    def test_alone_it_creates_nothing(self, app, db_session, key, name):
        seed_community_owner()
        community = make_community('oddname')
        assert find_flair_or_create({key: name}, community.id) is None
        assert CommunityFlair.query.count() == 0

    def test_the_other_key_names_the_flair(self, app, db_session):
        seed_community_owner()
        community = make_community('oddnamefallback')
        result = find_flair_or_create({'display_name': 5, 'preferredUsername': ' spoiler '}, community.id)
        assert result.flair == 'spoiler'

    @pytest.mark.parametrize('name', [None, '   '])
    def test_a_flair_found_by_its_id_keeps_its_name(self, app, db_session, name):
        seed_community_owner()
        community = make_community('oddnameupdate')
        existing = make_community_flair(community, name='spoiler', ap_id='https://peer.example/tag/odd')
        result = find_flair_or_create({'id': existing.ap_id, 'display_name': name}, community.id)
        assert result.id == existing.id and result.flair == 'spoiler'
