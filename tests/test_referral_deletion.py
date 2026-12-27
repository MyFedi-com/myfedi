"""Deleting an account deletes its referral records, although the account's row stays: the record that it joined with a
code, its name on the records of those it referred, and its own code.
"""
import pytest

from app import db
from app.models import User
from app.tables.payments import Referral
from app.referral import lifetime_referrals
from app.user.routes import delete_own_account
from tests.factories import make_instance, make_user


@pytest.fixture
def people(app, db_session):
    """(referrer, member, invited, other): the referrer brought in member and other, and member brought in invited."""
    local = make_instance('referrals.example', software='piefed')
    referrer = make_user(local, 'referrer', local=True)
    member = make_user(local, 'member', local=True)
    invited = make_user(local, 'invited', local=True)
    other = make_user(local, 'other', local=True)
    member.referral_code = 'code-member'
    referrer.referral_code = 'code-referrer'
    db.session.add_all([Referral(referrer_id=referrer.id, referred_id=member.id, code='code-referrer'),
                        Referral(referrer_id=member.id, referred_id=invited.id, code='code-member'),
                        Referral(referrer_id=referrer.id, referred_id=other.id, code='code-referrer')])
    db.session.commit()
    return referrer, member, invited, other


def test_delete_dependencies_removes_the_accounts_referral_records(people):
    referrer, member, invited, other = people
    member.delete_dependencies(purge_cdn=False)
    db.session.commit()
    assert Referral.query.filter_by(referred_id=member.id).first() is None
    [kept] = Referral.query.filter_by(referred_id=invited.id).all()
    assert kept.referrer_id is None and kept.code == 'code-member'
    assert db.session.get(User, member.id).referral_code is None


def test_others_records_are_untouched_and_the_referrer_gets_a_slot_back(people):
    referrer, member, invited, other = people
    assert lifetime_referrals(referrer) == 2
    member.delete_dependencies(purge_cdn=False)
    db.session.commit()
    assert lifetime_referrals(referrer) == 1
    assert Referral.query.filter_by(referred_id=other.id, referrer_id=referrer.id).count() == 1
    assert db.session.get(User, referrer.id).referral_code == 'code-referrer'


def test_an_account_with_no_referrals_is_deleted_as_before(people):
    referrer, member, invited, other = people
    loner = make_user(referrer.instance, 'loner', local=True)
    db.session.commit()
    loner.delete_dependencies(purge_cdn=False)
    db.session.commit()
    assert Referral.query.count() == 3 and loner.referral_code is None


def test_deleting_ones_own_account_removes_them(people, monkeypatch):
    referrer, member, invited, other = people
    monkeypatch.setattr('app.user.routes.send_deletion_requests.delay', lambda *args, **kwargs: None)
    delete_own_account(member)
    db.session.commit()
    assert db.session.get(User, member.id) is not None   # the row stays
    assert Referral.query.filter_by(referred_id=member.id).first() is None
    assert Referral.query.filter_by(referrer_id=member.id).first() is None
