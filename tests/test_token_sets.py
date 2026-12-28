"""Token sets as people edit them: drafts, publishing, history, rollback, removal, the moderation log, and who may edit
each kind of set.
"""
import copy

import pytest

from app import db
from app.models import ModLog
from app.tables.themes import TokenSet, TokenSetVersion
from app.tokens import find, store, token_stylesheets
from app.tokens import sets
from tests.factories import make_community, make_instance, make_user
from tests.test_modern_ui_tokens import colour, default_data

pytestmark = pytest.mark.usefixtures('site')


def failing_contrast() -> dict:
    data = default_data()
    data['color']['text-muted']['light'] = colour('#cccccc')   # on a white surface: far under 4.5:1
    return data


@pytest.fixture
def world(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    mod = make_user(instance, 'mod', local=True)
    member = make_user(instance, 'member', local=True)
    for user in (mod, member):
        user.verified = True
    community = make_community('woodworking')
    community.ap_id, community.instance_id = None, 1
    remote = make_community('elsewhere', host='remote.example')
    remote.ap_id = 'https://remote.example/c/elsewhere'
    db.session.commit()
    from app.models import CommunityMember
    db.session.add(CommunityMember(user_id=mod.id, community_id=community.id, is_moderator=True))
    db.session.commit()
    return {'mod': mod, 'member': member, 'community': community, 'remote': remote, 'instance': instance}


class TestDraftsAndPublishing:
    def test_a_draft_skips_contrast_and_publishing_checks_it(self, app, world):
        with app.test_request_context():
            cid = world['community'].id
            assert sets.save_draft('community', cid, {'colour': 1}) == ['colour: unknown group']
            assert sets.row_of('community', cid) is None
            assert sets.save_draft('community', cid, failing_contrast()) == []
            db.session.commit()
            row = find('community', cid)
            assert row.published is None and row.draft is not None and row.draft_updated_at
            assert token_stylesheets(('community', cid)) == []   # a draft alone is never linked
            failures = sets.publish('community', cid, world['mod'])
            assert failures and all('needs 4.5:1' in failure for failure in failures)
            assert sets.row_of('community', cid).published is None   # nothing changed
            assert sets.save_draft('community', cid, default_data()) == []
            assert sets.publish('community', cid, world['mod']) == []
            db.session.commit()
            row = sets.row_of('community', cid)
            assert row.published == default_data() and row.draft is None and row.version == 1
            assert row.published_by_id == world['mod'].id
            assert [kept.version for kept in sets.history('community', cid)] == [1]

    def test_nothing_to_publish(self, app, world):
        with app.test_request_context():
            assert sets.publish('community', world['community'].id, world['mod']) == ['there is no draft to publish']
            store('community', world['community'].id, {})
            assert sets.publish('community', world['community'].id, world['mod']) == ['there is no draft to publish']

    def test_discarding_a_draft(self, app, world):
        with app.test_request_context():
            cid = world['community'].id
            sets.discard_draft('community', cid)   # nothing there: nothing happens
            sets.save_draft('community', cid, {})
            sets.discard_draft('community', cid)   # only a draft: the row goes
            db.session.commit()
            assert sets.row_of('community', cid) is None
            store('community', cid, {})
            sets.save_draft('community', cid, default_data())
            sets.discard_draft('community', cid)
            db.session.commit()
            row = sets.row_of('community', cid)
            assert row.published == {} and row.draft is None

    def test_the_history_keeps_the_last_ten_and_rolls_back(self, app, world):
        with app.test_request_context():
            cid = world['community'].id
            for step in range(12):
                data = {'density': {'$type': 'number', '$value': 0.85 + step / 100}}
                assert sets.publish('community', cid, world['mod'], data=data) == []
            db.session.commit()
            kept = sets.history('community', cid)
            assert [version.version for version in kept] == list(range(12, 2, -1))
            assert db.session.query(TokenSetVersion).count() == 10
            assert sets.rollback('community', cid, 5, world['mod']) == []
            db.session.commit()
            row = sets.row_of('community', cid)
            assert row.version == 13 and row.published == {'density': {'$type': 'number', '$value': 0.89}}
            assert sets.rollback('community', cid, 1, world['mod']) == ['there is no such version']
            assert sets.rollback('community', cid, '5', world['mod']) == ['there is no such version']
            assert sets.rollback('community', 999999, 5, world['mod']) == ['there is no such version']
            assert sets.history('community', 999999) == []

    def test_a_kept_version_that_no_longer_passes_is_not_restored(self, app, world):
        with app.test_request_context():
            cid = world['community'].id
            store('community', cid, default_data())
            db.session.commit()
            kept = sets.history('community', cid)[0]
            kept.data = failing_contrast()
            db.session.commit()
            assert sets.rollback('community', cid, kept.version, world['mod'])[0].startswith('light: text-muted')

    def test_removing(self, app, world):
        with app.test_request_context():
            cid = world['community'].id
            assert sets.remove('community', cid, world['mod']) is False
            store('community', cid, default_data())
            db.session.commit()
            assert sets.remove('community', cid, world['mod']) is True
            db.session.commit()
            assert db.session.query(TokenSet).count() == 0 and db.session.query(TokenSetVersion).count() == 0

    def test_a_communitys_changes_are_in_its_moderation_log(self, app, world):
        with app.test_request_context():
            cid = world['community'].id
            sets.publish('community', cid, world['mod'], data={})
            sets.publish('community', cid, world['mod'], data=default_data())
            sets.rollback('community', cid, 1, world['mod'])
            sets.remove('community', cid, world['mod'])
            sets.publish('profile', world['mod'].id, world['mod'], data={})   # a person's: not moderation
            db.session.commit()
            entries = ModLog.query.order_by(ModLog.id).all()
            assert [entry.action for entry in entries] == ['publish_community_look', 'publish_community_look',
                                                           'rollback_community_look', 'remove_community_look']
            assert all(entry.community_id == cid and entry.user_id == world['mod'].id for entry in entries)
            assert entries[0].action_to_str() == 'Published community theme'

    def test_a_community_gone_is_logged_nowhere(self, app, world):
        with app.test_request_context():
            row = TokenSet(owner_kind='community', owner_id=987654, published={}, version=1)
            sets._logged(row, world['mod'], 'remove')
            assert ModLog.query.count() == 0

    def test_owners_take_their_sets_with_them(self, app, world):
        with app.test_request_context():
            store('community', world['community'].id, {})
            store('profile', world['member'].id, {})
            store('user', world['member'].id, {})
            store('user', world['mod'].id, {})
            db.session.commit()
            world['community'].delete_dependencies()
            world['member'].delete_dependencies()
            db.session.commit()
            assert [(row.owner_kind, row.owner_id) for row in db.session.query(TokenSet)] == [('user', world['mod'].id)]


class TestWhoMayEdit:
    def test_each_kind(self, app, world):
        from flask_login import AnonymousUserMixin
        with app.test_request_context():
            cid, mod, member = world['community'].id, world['mod'], world['member']
            assert sets.may_edit('community', cid, mod)
            assert not sets.may_edit('community', cid, member)
            assert not sets.may_edit('community', world['remote'].id, mod)   # remote: never themed here
            assert not sets.may_edit('community', 999999, mod)
            assert sets.may_edit('profile', member.id, member) and sets.may_edit('user', member.id, member)
            assert not sets.may_edit('profile', mod.id, member) and not sets.may_edit('user', mod.id, member)
            assert not sets.may_edit('domain', 1, member)
            for owner in ('1', True, None):
                assert not sets.may_edit('community', owner, mod)
            assert not sets.may_edit('team', 1, mod)
            assert not sets.may_edit('community', cid, None)
            assert not sets.may_edit('community', cid, AnonymousUserMixin())
            world['community'].banned = True
            assert not sets.may_edit('community', cid, mod)
            world['community'].banned = False
            mod.banned = True
            assert not sets.may_edit('community', cid, mod) and not sets.may_edit('user', mod.id, mod)

    def test_an_admin_may_edit_the_domain_and_any_local_community(self, app, world):
        from app.storefront import current_storefront
        admin = db.session.get(type(world['mod']), 1)
        with app.test_request_context():
            assert admin.is_admin()
            assert sets.may_edit('domain', current_storefront().instance_id, admin)
            assert not sets.may_edit('domain', current_storefront().instance_id + 1000, admin)
            assert sets.may_edit('community', world['community'].id, admin)


def test_a_deep_copy_of_the_defaults_is_what_is_kept(app, world):
    """Changing the caller's dict afterwards changes nothing kept."""
    data = copy.deepcopy(default_data())
    with app.test_request_context():
        sets.save_draft('user', world['member'].id, data)
        db.session.commit()
        data['density'] = {'$type': 'number', '$value': 1.1}
        db.session.expire_all()
        assert 'density' not in sets.row_of('user', world['member'].id).draft or \
            sets.row_of('user', world['member'].id).draft['density'] != data['density']


class TestSecurityReviewP5:
    """Races between edits, the order of the removal log, and what a public moderation log shows."""

    def test_two_first_saves_make_one_row(self, app, world):
        with app.test_request_context():
            first = sets.row_of('user', world['member'].id, create=True)
            again = sets.row_of('user', world['member'].id, create=True)
            assert first is again and db.session.query(TokenSet).count() == 1

    def test_a_locked_row_is_read_afresh(self, app, world):
        from sqlalchemy import text
        with app.test_request_context():
            store('community', world['community'].id, {})
            db.session.commit()
            row = sets.row_of('community', world['community'].id)
            db.session.execute(text('UPDATE token_set SET version = 7 WHERE id = :id'), {'id': row.id})
            assert sets.row_of('community', world['community'].id, lock=True).version == 7

    def test_removal_is_logged_after_it_is_done(self, app, world):
        from unittest.mock import patch
        import app.tokens.sets as utils   # where sets reads add_to_modlog from
        real = utils.add_to_modlog
        seen = []

        def logging(*args, **kwargs):
            db.session.flush()
            seen.append(db.session.query(TokenSet).count())
            return real(*args, **kwargs)
        with app.test_request_context():
            store('community', world['community'].id, {})
            db.session.commit()
            with patch.object(utils, 'add_to_modlog', side_effect=logging):
                assert sets.remove('community', world['community'].id, world['mod'])
        assert seen == [0]

    def test_a_private_communitys_theme_stays_out_of_a_public_modlog(self, app, world):
        from app.utils import set_setting
        set_setting('public_modlog', True)
        with app.test_request_context():
            sets.publish('community', world['community'].id, world['mod'], data={})
            world['community'].private = True
            sets.publish('community', world['community'].id, world['mod'], data={})
            db.session.commit()
        assert [entry.public for entry in ModLog.query.order_by(ModLog.id)] == [True, False]

    def test_a_set_made_again_has_an_address_of_its_own(self, app, world):
        """Its first version is version 1 again, and a browser keeps what it fetched for a year."""
        cid = world['community'].id
        addresses = []
        with app.test_request_context():
            for size in (1, 1.1):
                assert sets.publish('community', cid, world['mod'],
                                    data={'density': {'$type': 'number', '$value': size}}) == []
                db.session.commit()
                assert sets.row_of('community', cid).version == 1
                addresses += token_stylesheets(('community', cid))
                if size == 1:
                    assert sets.remove('community', cid, world['mod']) is True
                    db.session.commit()
        old, new = addresses

        assert old != new
        assert app.test_client().get(old).headers['Location'].endswith(new)
        assert app.test_client().get(new).status_code == 200
