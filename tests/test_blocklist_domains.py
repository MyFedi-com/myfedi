"""Blocklists on a site that serves several domains. A blocklist is named on the primary domain whoever owns it, and so
is everything the Blocklist actor sends. What an account sends about a blocklist (its Follow, its Undo, its owner's
Delete) is named on the account's own domain.

Also here: accounts that hold a grant are never blocked through a blocklist, an admin's report names their home domain,
and the instances that follow a community leave out our own domains.
"""
import re
from types import SimpleNamespace

import pytest

import app.admin.util as admin_util
import app.shared.blocklist as shared_blocklist
from app import db
from app.constants import SRC_API
from app.models import Blocklist, BlocklistItem, BlocklistJoinRequest, BlocklistMember, UserBlock, \
    RoleGrant, _community_following_instance_ids
from app.permissions import holds_given_grant, holds_given_grant_sql
from tests.factories import admin_role, grant_role, make_community_member, make_user, staff_role
from tests.test_per_domain_object_ids import FIRST_BASE, SHOP, SHOP_BASE, TOKEN, captured
from tests.two_domains import FIRST, request_on

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def acting(monkeypatch):
    """Set `user` to choose whom the API token names. Reading a remote list is stubbed."""
    who = SimpleNamespace(user=None)
    monkeypatch.setattr(shared_blocklist, 'authorise_api_user',
                        lambda auth, return_type=None: who.user if return_type == 'model' else who.user.id)
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist', lambda *args, **kwargs: None)
    return who


def a_remote_blocklist(sites) -> Blocklist:
    """A blocklist on the peer instance."""
    blocklist = Blocklist(user_id=sites.rem.id, title='Theirs', machine_name='theirs', ap_id='theirs@peer.example',
                          ap_profile_id='https://peer.example/b/theirs', ap_public_url='https://peer.example/b/theirs',
                          ap_inbox_url='https://peer.example/b/theirs/inbox', ap_domain='peer.example',
                          instance_id=sites.peer.id, subscriptions_count=0, num_blocked=0)
    db.session.add(blocklist)
    db.session.commit()
    return blocklist


def test_a_sister_domain_accounts_blocklist_is_named_on_the_primary_domain(app, sites, acting):
    acting.user = sites.sam
    blocklist, unresolved = shared_blocklist.make_blocklist({'url': 'SamList', 'title': 'Sam'}, SRC_API, 'token')
    assert unresolved == []
    assert blocklist.ap_profile_id == blocklist.ap_public_url == f'{FIRST_BASE}/b/samlist'
    assert (blocklist.ap_inbox_url, blocklist.ap_following_url) == (f'{FIRST_BASE}/b/samlist/inbox',
                                                                    f'{FIRST_BASE}/b/samlist/following')
    assert blocklist.ap_domain == FIRST
    assert blocklist.instance_id == sites.first.instance_id
    assert BlocklistMember.query.filter_by(blocklist_id=blocklist.id, user_id=sites.sam.id, is_owner=True).count() == 1


def test_a_blocklists_own_urls_name_the_primary_domain_when_none_is_stored(app, sites):
    blocklist = Blocklist(user_id=sites.sam.id, title='Sam', machine_name='samlist')
    db.session.add(blocklist)
    db.session.commit()
    with request_on(app, sites.shop):
        assert blocklist.profile_id() == blocklist.public_url() == f'{FIRST_BASE}/b/samlist'
        assert blocklist.lemmy_link() == f'%samlist@{FIRST}'
        assert blocklist.creator() == 'sam'  # its owner's bare name, on their own domain
    with request_on(app, sites.first):
        assert blocklist.creator() == f'sam@{SHOP}'
    hal_list = Blocklist(user_id=sites.hal.id, title='Hal', machine_name='hallist')
    db.session.add(hal_list)
    db.session.commit()
    with request_on(app, sites.first):
        assert hal_list.creator() == 'hal'


def test_a_sister_domain_accounts_follow_and_undo_are_named_on_its_domain(app, sites, acting, monkeypatch):
    sent = captured(monkeypatch, shared_blocklist)
    acting.user = sites.sam
    blocklist = a_remote_blocklist(sites)
    shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    join_request = BlocklistJoinRequest.query.filter_by(user_id=sites.sam.id, blocklist_id=blocklist.id).one()
    assert sent[-1][1]['id'] == f'{SHOP_BASE}/activities/follow/{join_request.uuid}'

    shared_blocklist.leave_blocklist(blocklist, SRC_API, 'token')
    undo = sent[-1][1]
    assert re.fullmatch(f'{re.escape(SHOP_BASE)}/activities/undo/{TOKEN}', undo['id'])
    assert undo['object']['id'] == f'{SHOP_BASE}/activities/follow/{join_request.uuid}'


def test_an_undo_with_no_join_request_names_a_fresh_follow_on_its_domain(app, sites, acting, monkeypatch):
    sent = captured(monkeypatch, shared_blocklist)
    acting.user = sites.sam
    blocklist = a_remote_blocklist(sites)
    db.session.add(BlocklistMember(user_id=sites.sam.id, blocklist_id=blocklist.id))
    db.session.commit()
    shared_blocklist.leave_blocklist(blocklist, SRC_API, 'token')
    assert re.fullmatch(f'{re.escape(SHOP_BASE)}/activities/follow/{TOKEN}', sent[-1][1]['object']['id'])


def test_its_owners_delete_is_named_on_his_domain_and_its_announces_on_the_default(app, sites, acting, monkeypatch):
    sent = captured(monkeypatch, shared_blocklist)
    monkeypatch.setattr(shared_blocklist, '_remote_subscriber_inboxes', lambda blocklist: ['https://peer.example/inbox'])
    acting.user = sites.sam
    blocklist, _ = shared_blocklist.make_blocklist({'url': 'samlist', 'title': 'Sam'}, SRC_API, 'token')

    shared_blocklist.add_to_blocklist(blocklist, sites.rem.id)
    announce = sent[-1][1]
    assert re.fullmatch(f'{re.escape(FIRST_BASE)}/activities/announce/{TOKEN}', announce['id'])
    assert re.fullmatch(f'{re.escape(FIRST_BASE)}/activities/add/{TOKEN}', announce['object']['id'])

    shared_blocklist.delete_blocklist(blocklist, SRC_API, 'token')
    assert re.fullmatch(f'{re.escape(SHOP_BASE)}/activities/delete/{TOKEN}', sent[-1][1]['id'])


def test_a_privileged_account_on_a_blocklist_is_never_blocked_through_it(app, sites, acting):
    """As with a block made by hand, an account with a grant is left out, both when somebody subscribes to the list and
    when it is added to a list they subscribe to.
    """
    target = make_user(sites.peer, 'boss')
    grant_role(target, admin_role())
    plain = make_user(sites.peer, 'plain')
    acting.user = sites.hal
    blocklist = Blocklist(user_id=sites.rem.id, title='Rems', machine_name='remslist')  # subscribed to, not owned
    db.session.add(blocklist)
    db.session.commit()
    for user in (target, plain):
        db.session.add(BlocklistItem(blocklist_id=blocklist.id, user_id=user.id))
    db.session.commit()

    shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    assert {block.blocked_id for block in UserBlock.query.filter_by(blocker_id=sites.hal.id)} == {plain.id}

    later = make_user(sites.peer, 'later')
    grant_role(later, admin_role())
    shared_blocklist.add_to_blocklist(blocklist, later.id, federate=False)
    newcomer = make_user(sites.peer, 'newcomer')
    shared_blocklist.add_to_blocklist(blocklist, newcomer.id, federate=False)
    assert {block.blocked_id for block in UserBlock.query.filter_by(blocker_id=sites.hal.id)} == {plain.id, newcomer.id}


def test_a_paying_member_on_a_blocklist_is_blocked_through_it(app, sites, acting):
    """A role that came with a subscription is not staff's, both when somebody subscribes and when the list grows."""
    payer, later = _payer(sites, 'payer'), _payer(sites, 'laterpayer')
    acting.user = sites.hal
    blocklist = Blocklist(user_id=sites.rem.id, title='Rems', machine_name='remslist')
    db.session.add(blocklist)
    db.session.commit()
    db.session.add(BlocklistItem(blocklist_id=blocklist.id, user_id=payer.id))
    db.session.commit()

    shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    shared_blocklist.add_to_blocklist(blocklist, later.id, federate=False)
    assert {block.blocked_id for block in UserBlock.query.filter_by(blocker_id=sites.hal.id)} == {payer.id, later.id}


def _payer(sites, name):
    """An account whose role, with a permission, came with a subscription."""
    payer = make_user(sites.peer, name)
    db.session.add(RoleGrant(user_id=payer.id, role_id=staff_role().id, via_tier=True))
    db.session.commit()
    return payer


def test_the_grant_test_in_sql_agrees_with_holds_given_grant(app, sites):
    """The rule exists twice, in SQL and in Python, and the two must agree."""
    admin = make_user(sites.peer, 'boss')
    grant_role(admin, admin_role())
    plain, payer = make_user(sites.peer, 'plain'), _payer(sites, 'payer')
    for user_id in (1, admin.id, plain.id, payer.id):  # user 1 counts whether or not it holds a grant
        in_sql = db.session.execute(db.text(f'SELECT {holds_given_grant_sql("CAST(:id AS integer)")}'),
                                    {'id': user_id}).scalar()
        assert in_sql is holds_given_grant(user_id) is (user_id in (1, admin.id))
    assert holds_given_grant(0) is False


def test_a_communitys_following_instances_leave_out_every_hosted_domain(app, sites):
    make_community_member(sites.sam, sites.pit)
    make_community_member(sites.hal, sites.pit)
    assert _community_following_instance_ids(sites.pit.id, False) == [sites.peer.id]


def test_the_silent_voters_report_names_the_admins_home_domain(app, sites, monkeypatch):
    mails = []
    monkeypatch.setattr(admin_util, 'send_email', lambda *args, **kwargs: mails.append(kwargs))
    sites.sam.email = 'sam@example.com'
    db.session.commit()
    admin_util.email_old_silent_voters_report(sites.sam.id)
    (mail,) = mails
    assert f'requested from {SHOP}' in mail['text_body']
    assert FIRST not in mail['text_body'] + mail['html_body']


def test_the_silent_voters_report_skips_an_account_with_no_email(app, sites, monkeypatch):
    mails = []
    monkeypatch.setattr(admin_util, 'send_email', lambda *args, **kwargs: mails.append(kwargs))
    sites.sam.email = None
    db.session.commit()
    admin_util.email_old_silent_voters_report(sites.sam.id)
    assert mails == []
