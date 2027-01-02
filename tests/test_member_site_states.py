"""What becomes of a member site when its owner stops paying (app/member_site_states.py): the freeze, its notices, the
site given back or kept, joining while it is frozen, and the pages that show it."""
# ruff: noqa: F811  (the fixtures imported from tests.test_member_sites are arguments here)
import datetime as dt
from datetime import timedelta
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g
from sqlalchemy import inspect

import app.member_site_states as states
from app import db
from app.cli import register
from app.domain_config import site_view
from app.email import send_member_site_email
from app.member_site_states import (ENDED, ENDING, FREEZE_SETTING, RESTORED, STARTED, advance_member_sites,
                                    correct_reason, freeze_days, own_site)
from app.member_sites import link_site, offer_site_changed, unlink_site
from app.models import ModLog, Notification, RoleGrant, utcnow
from app.payments.core import apply_event, cancel_subscription, end_expired_prepaid, end_refunded
from app.payments.events import Paid, Refunded, SubscriptionEnded
from app.payments.gifts import sold_on
from app.roles import remove_expired_grants
from app.storefront import (clear_domain_cache, domain_by_id, nodeinfo_open_registrations, open_registrations,
                            public_registration_open, registration_mode_of, registration_mode_on, signup_open_to)
from app.tables.admin_messages import EmailTemplate
from app.tables.member_sites import ACTIVE, CANCELLED, FROZEN, KEPT, UNPAID, MemberSite, SiteRefused
from app.tables.payments import MemberSubscription, PromoCode
from app.utils import set_setting
from tests.factories import grant_permission
from tests.test_branding import load_migration
from tests.test_member_sites import (SITE, actions, browser, end, env, owner, runs, start,  # noqa: F401  (fixtures)
                                     text_of, use)

UIS = pytest.mark.parametrize('ui', ['classic', 'modern'])


@pytest.fixture(autouse=True)
def mails():
    """The emails sent: (account, subject, paragraphs)."""
    sent = []

    def send(user, domain, subject, paragraphs, last_day):
        sent.append((user.id, subject, paragraphs))
    with patch('app.member_site_states.send_member_site_email', side_effect=send):
        yield sent


@pytest.fixture
def later(monkeypatch):
    """`later(days)`: run the job as it would run that many days from now."""
    def run(days=0):
        moment = utcnow() + timedelta(days=days)
        g.pop('admin_ids', None)   # a request's list of admins, which no job has
        with monkeypatch.context() as patched:
            patched.setattr(states, 'utcnow', lambda: moment)
            changed = advance_member_sites()
        db.session.expire_all()
        return changed
    return run


def site():
    return MemberSite.query.one()


def ended_title(user):
    return Notification.query.filter_by(user_id=user.id, subtype='member_site_ended').one().title


def told(user):
    return [row.subtype.removeprefix('member_site_') for row in
            Notification.query.filter(Notification.user_id == user.id, Notification.subtype.like('member_site%'))
            .order_by(Notification.id)]


def cancel(user):
    """The member uses Cancel, and what they paid for runs out."""
    row = MemberSubscription.query.filter_by(user_id=user.id, status='active').one()
    with patch('app.payments.core.adapter_for'):
        cancel_subscription(row)
    row.ends_at = utcnow() - timedelta(minutes=1)
    db.session.commit()
    end_expired_prepaid()


class TestTheFreeze:
    def test_a_site_that_is_paid_for_stays_as_it_is(self, owner, later, mails):
        assert later(400) == 0 and site().state == ACTIVE and mails == [] and told(owner) == []

    def test_an_unpaid_one_freezes_and_everyone_concerned_is_told(self, env, owner, later, mails):
        end()
        assert later() == 1
        row = site()
        assert (row.state, row.ended_because, row.owner_id, row.told) == (FROZEN, UNPAID, owner.id, STARTED)
        assert row.last_day == row.frozen_at.date() + timedelta(days=30)
        assert not runs(owner, env.club)
        assert told(owner) == told(env.admin) == [STARTED]
        assert owner.unread_notifications == 1
        (account, subject, paragraphs), = mails
        assert account == owner.id and SITE in subject and row.last_day.isoformat() in subject
        assert 'was not paid' in ' '.join(paragraphs) and 'we keep the name' in ' '.join(paragraphs)
        assert actions('freeze_site') == [(None, owner.id, f'{SITE}: unpaid')]

    def test_running_it_twice_tells_nobody_twice(self, env, owner, later, mails):
        end()
        assert [later(), later(), later(5)] == [1, 0, 0]
        assert len(mails) == 1 and told(owner) == told(env.admin) == [STARTED]

    def test_it_waits_for_the_grace(self, env, owner, later):
        env.home.paid_membership, env.home.registration_offer_id, env.home.lapse_grace_days = True, env.gold.id, 3
        db.session.commit()
        clear_domain_cache()
        end()
        assert later() == 0 and site().state == ACTIVE and own_site(owner).ends is not None
        assert later(4) == 1 and site().state == FROZEN

    def test_it_freezes_after_the_job_removed_the_role(self, owner, later):
        end()
        remove_expired_grants()
        assert later() == 1 and site().state == FROZEN

    def test_one_failure_leaves_the_others(self, env, owner, later, monkeypatch, caplog):
        second = env.person('second')
        start(second, env.gold, 'sub_2')
        link_site(env.admin, second, env.other)
        end()
        end('sub_2')
        real, site_id = states._move, MemberSite.query.filter_by(owner_id=owner.id).one().id

        def move(row, *args):
            if row.id == site_id:
                raise RuntimeError('broken')
            return real(row, *args)
        monkeypatch.setattr(states, '_move', move)
        assert later() == 1
        assert {row.owner_id: row.state for row in MemberSite.query} == {owner.id: ACTIVE, second.id: FROZEN}
        assert f'member site {site_id} not advanced: RuntimeError' in caplog.text

    def test_a_site_unlinked_meanwhile_is_passed_over(self, env, owner):
        site_id = site().id
        unlink_site(env.admin, site())
        assert states.advance_site(site_id) is False

    def test_a_mail_that_fails_undoes_nothing(self, owner, later, caplog):
        end()
        with patch('app.member_site_states.send_member_site_email', side_effect=OSError('down')):
            assert later() == 1
        assert site().state == FROZEN and told(owner) == [STARTED] and 'no mail for account' in caplog.text

    def test_an_owner_without_an_address_is_told_on_the_site(self, owner, later, mails):
        owner.email = None
        db.session.commit()
        end()
        later()
        assert told(owner) == [STARTED] and mails == []

    def test_an_owner_who_manages_domains_is_told_once(self, env, owner, later):
        end()
        with patch('app.member_site_states.recipients_for', return_value=[owner]):
            later()
        assert told(owner) == [STARTED]

    def test_the_cron_job_runs_it(self, app, owner):
        end()
        if 'send-queue' not in app.cli.commands:
            register(app)
        with patch('app.cli.sleep'):
            app.test_cli_runner().invoke(args=['send-queue'])
        db.session.expire_all()
        assert site().state == FROZEN


class TestTheReason:
    def test_the_member_cancelled(self, owner, later, mails):
        cancel(owner)
        later()
        assert site().ended_because == CANCELLED and 'hand the name over to you' in ' '.join(mails[0][2])

    @pytest.mark.parametrize('by_member, reason', [(True, CANCELLED), (False, UNPAID)], ids=['asked', 'unpaid'])
    def test_what_ends_at_the_provider_is_what_the_provider_says(self, owner, later, by_member, reason):
        apply_event('btcpay', 'evt_gone', [SubscriptionEnded('sub_1', by_member=by_member)])
        later()
        assert site().ended_because == reason

    def test_a_prepaid_period_that_ran_out_is_not_a_cancellation(self, owner, later):
        MemberSubscription.query.one().current_period_end = utcnow() - timedelta(minutes=1)
        db.session.commit()
        end_expired_prepaid()
        later()
        assert site().ended_because == UNPAID

    def test_a_tier_without_a_site_is(self, env, owner, later):
        start(owner, env.basic, 'sub_2')
        later()
        assert site().ended_because == CANCELLED

    def test_a_refund_is(self, env, owner, later):
        apply_event('btcpay', 'pay', [Paid('sub_1', 500, 'usd', owner.id, env.gold.id)])
        apply_event('btcpay', 'refund', [Refunded('sub_1')])
        later()
        assert site().ended_because == CANCELLED

    def test_a_refund_an_admin_records_is(self, owner, later):
        with patch('app.payments.core.cancel_at_provider'):
            end_refunded(MemberSubscription.query.one())
        later()
        assert site().ended_because == CANCELLED

    def test_an_offer_that_lost_its_site_is_no_fault_of_the_members(self, env, owner, later):
        env.gold.includes_site = False
        offer_site_changed(env.admin, env.gold)
        later()
        assert site().ended_because == CANCELLED

    def test_the_last_subscription_decides(self, env, owner, later):
        cancel(owner)
        start(owner, env.gold, 'sub_2')
        end('sub_2')
        later()
        assert site().ended_because == UNPAID

    def test_a_ban_ends_it_at_once_as_unpaid(self, env, owner, later, mails):
        owner.banned, owner.deleted_by = True, env.admin.id
        db.session.commit()
        assert later() == 1
        assert site().ended_because == UNPAID and RoleGrant.query.filter_by(user_id=owner.id).count() == 0
        assert 'banned' in mails[0][1] and told(env.admin) == [STARTED]
        owner.banned = False
        db.session.commit()
        assert later(1) == 1
        assert site().state == ACTIVE and runs(owner, env.club)

    def test_closing_their_own_account_is_cancelling_and_mails_nobody(self, env, owner, later, mails):
        owner.banned, owner.deleted, owner.deleted_by = True, True, owner.id
        db.session.commit()
        later()
        assert site().ended_because == CANCELLED and mails == [] and told(env.admin) == [STARTED]

    def test_an_account_that_is_gone(self, env, owner, later, mails):
        site().owner_id = None
        db.session.commit()
        later()
        assert (site().state, site().ended_because, mails) == (FROZEN, UNPAID, [])
        assert later(31) == 1 and site().state == KEPT
        assert 'account is gone' in Notification.query.filter_by(user_id=env.admin.id).first().title


class TestTheEnd:
    def test_renewing_in_time_gives_it_back(self, env, owner, later, mails):
        end()
        later()
        start(owner, env.gold, 'sub_2')
        assert later(30) == 1
        row = site()
        assert (row.state, row.ended_because, row.frozen_at, row.last_day, row.told) == (ACTIVE, None, None, None, None)
        assert runs(owner, env.club) and told(env.admin) == [STARTED, RESTORED] and told(owner) == [STARTED]
        assert actions('restore_site') == [(None, owner.id, SITE)]

    def test_an_unpaid_one_is_warned_about_then_kept(self, env, owner, later, mails):
        end()
        later()
        assert [later(22), later(23), later(30)] == [0, 1, 0]
        assert site().told == ENDING and told(env.admin) == [STARTED]
        assert later(31) == 1
        row = site()
        assert (row.state, row.owner_id) == (KEPT, None) and row.kept_at is not None
        assert told(owner) == [STARTED, ENDING, ENDED] and told(env.admin) == [STARTED, ENDED] and len(mails) == 3
        assert 'last day' in mails[1][1] and 'We keep the name' in ' '.join(mails[2][2])
        assert actions('keep_site') == [(None, owner.id, f'{SITE}: unpaid')]
        assert later(90) == 0

    def test_a_kept_one_does_not_come_back_by_paying_but_by_an_admin(self, env, owner, later):
        end()
        later()
        later(31)
        start(owner, env.gold, 'sub_2')
        assert later(32) == 0 and not runs(owner, env.club)
        link_site(env.admin, owner, env.club)
        assert site().state == ACTIVE and runs(owner, env.club)

    def test_a_cancelled_one_is_never_kept(self, env, owner, later, mails):
        cancel(owner)
        later()
        assert [later(31), later(60)] == [1, 0]
        assert site().state == FROZEN and site().owner_id == owner.id
        assert 'handed over to you' in ' '.join(mails[-1][2])
        assert 'handed over to member' in ended_title(env.admin)

    def test_nor_is_one_whose_name_the_member_brought(self, env, owner, later, mails):
        site().own_name = True
        db.session.commit()
        end()
        later()
        assert 'The name stays yours' in ' '.join(mails[0][2])
        later(31)
        assert site().state == FROZEN and 'The name stays yours' in ' '.join(mails[-1][2])
        assert 'belongs to member' in ended_title(env.admin)
        start(owner, env.gold, 'sub_2')
        assert later(300) == 1 and runs(owner, env.club)


class TestHowLong:
    @pytest.mark.parametrize('stored, days', [(None, 30), (10, 10), (0, 30), ('soon', 30)])
    def test_the_setting(self, env, stored, days):
        if stored is not None:
            set_setting(FREEZE_SETTING, stored)
        assert freeze_days() == days

    def test_a_change_moves_no_date_already_told(self, owner, later):
        end()
        later()
        before = site().last_day
        set_setting(FREEZE_SETTING, 2)
        assert later(5) == 0 and site().last_day == before

    def test_a_short_freeze_has_no_second_warning(self, owner, later):
        set_setting(FREEZE_SETTING, 7)
        end()
        later()
        assert [later(3), later(7), later(8)] == [0, 0, 1]
        assert told(owner) == [STARTED, ENDED]


class TestCorrecting:
    def test_it_decides_whose_the_name_is_and_the_owner_is_told_again(self, env, owner, later, mails):
        end()
        later()
        correct_reason(env.admin, site(), CANCELLED)
        assert actions('correct_site_reason') == [(env.admin.id, owner.id, f'{SITE}: cancelled')]
        assert later(1) == 1 and 'you cancelled' in ' '.join(mails[-1][2])
        later(31)
        assert site().state == FROZEN
        correct_reason(env.admin, site(), UNPAID)
        assert later(32) == 1 and site().state == KEPT

    def test_the_same_reason_changes_nothing(self, env, owner, later):
        end()
        later()
        correct_reason(env.admin, site(), UNPAID)
        assert later() == 0 and actions('correct_site_reason') == []

    def test_an_ownerless_one(self, env, owner, later):
        end()
        later()
        site().owner_id = None
        db.session.commit()
        correct_reason(env.admin, site(), CANCELLED)
        assert actions('correct_site_reason') == [(env.admin.id, None, f'{SITE}: cancelled')]

    def test_who_may_and_when(self, env, owner):
        for actor, why in ((env.admin, 'not frozen'), (owner, 'may not change')):
            with pytest.raises(SiteRefused, match=why):
                correct_reason(actor, site(), CANCELLED)


class TestJoining:
    """Nobody new joins a frozen or kept site, and its own choice of who may comes back with it."""

    def ways_in(self, env):
        club = domain_by_id(env.club.id)
        return (registration_mode_of(club), site_view({}, club).registration_mode, public_registration_open(club),
                signup_open_to(club, True), registration_mode_on(club), open_registrations(club),
                nodeinfo_open_registrations(club))

    def test_every_way_in_closes_and_opens_again(self, env, owner, later):
        env.club.registration_mode = 'Open'
        db.session.commit()
        opened = ('Open', 'Open', True, True, 'Open', True, True)
        closed = ('Closed', 'Closed', False, False, 'Closed', False, False)
        assert self.ways_in(env) == opened
        end()
        later()
        assert self.ways_in(env) == closed and env.club.registration_mode == 'Open'
        start(owner, env.gold, 'sub_2')
        later(1)
        assert self.ways_in(env) == opened
        end('sub_2')
        later()
        later(31)
        assert site().state == KEPT and self.ways_in(env) == closed
        unlink_site(env.admin, site())
        assert self.ways_in(env) == opened

    def test_a_code_admits_nobody_where_members_pay(self, env, owner, later):
        env.club.paid_membership, env.club.registration_offer_id = True, env.basic.id
        db.session.commit()
        clear_domain_cache()
        code = PromoCode(kind='percent', offer_id=None)
        assert sold_on(code, domain_by_id(env.club.id))
        end()
        later()
        assert not sold_on(code, domain_by_id(env.club.id))

    @UIS
    def test_the_form_is_closed_there(self, env, owner, later, ui):
        use(ui)
        env.club.registration_mode = 'Open'
        db.session.commit()
        client = env.app.test_client()

        def offers_form():
            with patch.dict(env.app.config, WTF_CSRF_ENABLED=True):
                return b'name="user_name"' in client.get('/auth/register', base_url=f'https://{SITE}').data
        assert offers_form()
        end()
        later()
        assert not offers_form()


@UIS
class TestThePages:
    def test_the_domains_page_shows_a_freeze_and_corrects_the_reason(self, env, owner, later, browser, ui):
        use(ui)
        admin = browser(env.admin)
        end()
        later()
        page = text_of(admin.get('/admin/domains'))
        assert f'not paid , last day {site().last_day}' in page.replace('paid,', 'paid ,') and 'Record as cancelled' in page
        path = f'/admin/domains/{env.club.id}/member/reason'
        assert admin.post(f'{path}/cancelled').status_code == 302
        db.session.expire_all()
        assert site().ended_because == CANCELLED
        assert 'Record as not paid' in text_of(admin.get('/admin/domains'))
        assert admin.post(f'{path}/whim').status_code == 404

    def test_a_kept_one_is_the_admins(self, env, owner, later, browser, ui):
        use(ui)
        end()
        later()
        later(31)
        page = text_of(browser(env.admin).get('/admin/domains'))
        assert f'The admins, since {site().kept_at:%Y-%m-%d}' in page and 'Link to a member' in page

    def test_the_members_own_page(self, env, owner, later, browser, ui):
        use(ui)
        member = browser(owner)
        page = member.get('/user/settings/subscription')
        assert f'You run {SITE}.' in text_of(page) and f'/admin/site?domain={env.club.id}' in page.get_data(as_text=True)
        RoleGrant.query.filter_by(user_id=owner.id).update({'expires_at': utcnow() + timedelta(days=2)})
        db.session.commit()
        assert 'you administer it until' in text_of(member.get('/user/settings/subscription'))
        end()
        RoleGrant.query.filter_by(user_id=owner.id).delete()
        db.session.commit()
        later()
        page = text_of(member.get('/user/settings/subscription'))
        assert f'{SITE} is frozen' in page and f'Subscribe again by {site().last_day}' in page and 'You run' not in page
        site().last_day = dt.date(2026, 1, 1)
        db.session.commit()
        assert '2026-01-01 was the last day' in text_of(member.get('/user/settings/subscription'))
        assert 'Your site' not in text_of(browser(env.person('other')).get('/user/settings/subscription'))

    def test_how_long_a_freeze_lasts(self, env, browser, ui):
        use(ui)
        admin = browser(env.admin)
        assert 'Days a member site stays frozen' in text_of(admin.get('/admin/domains'))
        admin.post('/admin/domains/member-sites', freeze_days='45')
        assert freeze_days() == 45
        assert FREEZE_SETTING in ModLog.query.filter_by(action='edit_settings').one().reason
        admin.post('/admin/domains/member-sites', freeze_days='0')
        assert freeze_days() == 45


class TestWhoMayUseThem:
    def test_a_domain_manager_corrects_but_does_not_set_the_days(self, env, owner, later, browser):
        manager = env.person('manager')
        grant_permission(manager, 'manage domains')
        end()
        later()
        there = browser(manager)
        assert 'Days a member site stays frozen' not in text_of(there.get('/admin/domains'))
        assert 'permission_denied' in there.post('/admin/domains/member-sites', freeze_days='45').location
        assert freeze_days() == 30
        there.post(f'/admin/domains/{env.club.id}/member/reason/cancelled')
        db.session.expire_all()
        assert site().ended_because == CANCELLED

    def test_the_owner_does_neither(self, env, owner, browser):
        there = browser(owner)
        for path in ('/admin/domains/member-sites', f'/admin/domains/{env.club.id}/member/reason/cancelled'):
            assert 'permission_denied' in there.post(path, freeze_days='45').location
        assert freeze_days() == 30

    def test_refusals_and_a_missing_token(self, env, owner, later, browser):
        admin, path = browser(env.admin), f'/admin/domains/{env.club.id}/member/reason/cancelled'
        admin.post(path)
        assert 'not frozen' in text_of(admin.get('/admin/domains')) and site().ended_because is None
        assert admin.post(f'/admin/domains/{env.other.id}/member/reason/cancelled').status_code == 404
        end()
        later()
        with patch.dict(env.app.config, WTF_CSRF_ENABLED=True):
            admin.post(path, csrf_token='')
        db.session.expire_all()
        assert site().ended_because == UNPAID


class TestTheEmail:
    @pytest.fixture
    def sent(self, env):
        with patch('app.email.send_email') as mail:
            yield lambda: (send_member_site_email(env.member, SITE, 'Frozen', ['One & two.', 'Three.'],
                                                  dt.date(2027, 1, 29)), mail.call_args)[1]

    def test_its_own_text(self, env, sent):
        call = sent()
        assert call.args == ('Frozen',) and call.kwargs['recipients'] == [env.member.email]
        assert 'One & two.' in call.kwargs['text_body'] and '<p>One &amp; two.</p>' in call.kwargs['html_body']

    def test_an_admins_text(self, env, sent):
        db.session.add(EmailTemplate(key='member_site', subject='About {domain}', body='{news} By {last_day}.'))
        db.session.commit()
        call = sent()
        assert call.args == (f'About {SITE}',) and 'One & two. Three. By 2027-01-29.' in call.kwargs['text_body']


def test_the_migration_goes_up_and_down(env, owner):
    migration = load_migration('d7b1f4a9c2e6_*.py')
    now = utcnow()
    db.session.add_all([
        MemberSubscription(user_id=owner.id, provider_kind='stripe', provider_reference=name, status='active',
                           ends_at=ends, reward_stopped_at=stopped)
        for name, ends, stopped in (('cancelled', now, None), ('rewarded', now, now), ('going', None, None))])
    db.session.flush()
    connection = db.session.connection()

    def columns():
        found = inspect(connection)
        return {(table, column['name']) for table in ('member_site', 'member_subscription')
                for column in found.get_columns(table)}
    ours = {('member_site', 'last_day'), ('member_site', 'told'), ('member_subscription', 'cancelled_at')}
    before = columns()
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        assert columns() == before - ours
        migration.upgrade()
        assert columns() == before
    marked = connection.exec_driver_sql(
        'SELECT provider_reference FROM member_subscription WHERE cancelled_at IS NOT NULL').scalars().all()
    assert marked == ['cancelled']
    db.session.rollback()
