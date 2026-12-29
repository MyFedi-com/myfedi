"""The APIs' report resolve does what the web's report queues do.

Alpha's post, comment and private-message report resolve, which Lemmy v3 and v4 call, go through `app.shared.report`
(`resolve_report`, `reopen_report`): they write the queue's modlog entry, and reopening an ignored report lifts the
ignore on its suspect. A moderator may not act on a report about themselves or someone above them (`moderator_refusal`),
in the web's community queue too.
"""
import uuid

import pytest
from flask import url_for

from app import cache, db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_ESCALATED, REPORT_STATE_NEW, \
    REPORT_STATE_RESOLVED, REPORT_TYPE_MESSAGE, REPORT_TYPE_POST, REPORT_TYPE_REPLY
from app.models import ChatMessage, CommunityMember, Conversation, ModLog, Post, PostReply, Report, RoleGrant
from app.shared.report import ABOVE_REFUSAL, SELF_REFUSAL, ignore_report, moderator_refusal
from tests.factories import grant_permission, make_admin, make_community, make_post, make_post_reply, make_user, staff_role
from tests.v193_helpers import csrf, logged_in

SURFACES = {'alpha': '/api/alpha', 'v3': '/api/v3', 'v4': '/api/v4'}
KINDS = {'post': ('/post/report/resolve', 'post_report_view', 'post_report'),
         'comment': ('/comment/report/resolve', 'comment_report_view', 'comment_report')}


def _bearer(user) -> dict:
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A community with an owner and a moderator, and an author and a reporter outside its staff."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    owner, moderator = make_user(None, 'rpowner', local=True), make_user(None, 'rpmoderator', local=True)
    author, reporter = make_user(None, 'rpauthor', local=True), make_user(None, 'rpreporter', local=True)
    community = make_community('rpcommunity')
    db.session.add(CommunityMember(user_id=owner.id, community_id=community.id, is_moderator=True, is_owner=True))
    db.session.add(CommunityMember(user_id=moderator.id, community_id=community.id, is_moderator=True))
    db.session.commit()
    return {'owner': owner, 'moderator': moderator, 'author': author, 'reporter': reporter, 'community': community,
            'client': app.test_client(), 'app': app}


def _content(world, author):
    post = make_post(world['community'], author, ap_id=f'https://piefed.example/post/{uuid.uuid4().hex}')
    reply = make_post_reply(post, author, body='a comment')
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return post, reply


def _report(world, kind, author=None, status=REPORT_STATE_NEW) -> Report:
    """A report as app.shared.post.report_post and app.shared.reply.report_reply file one, its suspect counted."""
    author = author or world['author']
    post, reply = _content(world, author)
    suspect = post if kind == 'post' else reply
    suspect.reports = 1
    report = Report(reasons='spam', description='', type=REPORT_TYPE_POST if kind == 'post' else REPORT_TYPE_REPLY,
                    reporter_id=world['reporter'].id, suspect_post_id=post.id,
                    suspect_post_reply_id=reply.id if kind == 'comment' else None,
                    suspect_community_id=world['community'].id, suspect_user_id=author.id,
                    in_community_id=world['community'].id, status=status)
    db.session.add(report)
    db.session.commit()
    return report


def _resolve(world, surface, kind, report_id, resolved, actor):
    path, _view, _key = KINDS[kind]
    return world['client'].put(SURFACES[surface] + path, json={'report_id': report_id, 'resolved': resolved},
                               headers=_bearer(actor))


def _suspect(report: Report):
    """The reported post or reply, reread."""
    db.session.expire_all()
    if report.suspect_post_reply_id:
        return db.session.get(PostReply, report.suspect_post_reply_id)
    return db.session.get(Post, report.suspect_post_id)


def _error(response) -> str:
    """The refusal's code: Lemmy's `error`, alpha's `message`."""
    body = response.get_json()
    return body.get('error') or body.get('message')


def _queue(app, action: str, community_id: int, report_id: int) -> str:
    """The URL of the web community queue's `action` on a report."""
    with app.test_request_context():
        return url_for(f'community.community_moderate_report_{action}', community_id=community_id,
                       report_id=report_id)


def _logged(action: str) -> list[ModLog]:
    return ModLog.query.filter_by(action=action).all()


@pytest.mark.parametrize('surface', SURFACES)
@pytest.mark.parametrize('kind', KINDS)
def test_resolving_writes_the_queues_modlog_entry(world, surface, kind):
    report = _report(world, kind)
    response = _resolve(world, surface, kind, report.id, True, world['moderator'])
    assert response.status_code == 200, response.get_data(as_text=True)
    _path, view, key = KINDS[kind]
    assert response.get_json()[view][key]['resolved'] is True
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert _suspect(report).reports == 0
    [entry] = _logged('resolve_report')
    assert (entry.user_id, entry.target_user_id, entry.community_id, entry.post_id) == \
        (world['moderator'].id, world['author'].id, world['community'].id, report.suspect_post_id)
    assert entry.reply_id == report.suspect_post_reply_id


@pytest.mark.parametrize('kind', KINDS)
def test_resolving_a_resolved_report_logs_nothing_more(world, kind):
    report = _report(world, kind, status=REPORT_STATE_RESOLVED)
    assert _resolve(world, 'alpha', kind, report.id, True, world['moderator']).status_code == 200
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert _logged('resolve_report') == []


@pytest.mark.parametrize('kind', KINDS)
def test_resolving_an_ignored_report_resolves_it_as_the_web_queue_does(world, kind):
    report = _report(world, kind)
    ignore_report(report, world['owner'])
    assert _resolve(world, 'alpha', kind, report.id, True, world['moderator']).status_code == 200
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert _suspect(report).reports == 0
    assert len(_logged('resolve_report')) == 1


@pytest.mark.parametrize('surface', SURFACES)
@pytest.mark.parametrize('kind', KINDS)
def test_reopening_an_ignored_report_lifts_the_ignore(world, surface, kind):
    report = _report(world, kind)
    ignore_report(report, world['owner'])   # the web queue's Ignore: the suspect's future reports are ignored
    assert _suspect(report).reports == -1
    response = _resolve(world, surface, kind, report.id, False, world['moderator'])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW
    assert _suspect(report).reports == 0
    [entry] = _logged('reopen_report')
    assert entry.user_id == world['moderator'].id


@pytest.mark.parametrize('kind', KINDS)
def test_reopening_an_open_report_changes_and_logs_nothing(world, kind):
    escalated = _report(world, kind, status=REPORT_STATE_ESCALATED)
    assert _resolve(world, 'alpha', kind, escalated.id, False, world['moderator']).status_code == 200
    assert db.session.get(Report, escalated.id).status == REPORT_STATE_ESCALATED   # still the admins'
    assert _logged('reopen_report') == []


@pytest.mark.parametrize('surface', SURFACES)
@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('resolved', [True, False])
def test_a_moderator_may_not_act_on_a_report_about_themselves(world, surface, kind, resolved):
    report = _report(world, kind, author=world['moderator'],
                     status=REPORT_STATE_NEW if resolved else REPORT_STATE_DISCARDED)
    before = report.status
    response = _resolve(world, surface, kind, report.id, resolved, world['moderator'])
    assert response.status_code == 400 and _error(response) == 'not_higher_mod'
    assert db.session.get(Report, report.id).status == before
    assert ModLog.query.count() == 0


@pytest.mark.parametrize('surface', SURFACES)
@pytest.mark.parametrize('kind', KINDS)
def test_a_moderator_may_not_act_on_a_report_about_someone_above_them(world, surface, kind):
    admin = make_admin(make_user(None, 'rpadmin', local=True))
    staff = make_user(None, 'rpstaff', local=True)
    grant_permission(staff, 'ban users')
    for above in (world['owner'], admin, staff):
        report = _report(world, kind, author=above)
        response = _resolve(world, surface, kind, report.id, True, world['moderator'])
        assert response.status_code == 400 and _error(response) == 'not_higher_mod'
        assert db.session.get(Report, report.id).status == REPORT_STATE_NEW
    assert ModLog.query.count() == 0


@pytest.mark.parametrize('kind', KINDS)
def test_who_ranks_above_a_report_about_a_moderator_acts_on_it(world, kind):
    """An owner on a plain moderator; an instance-wide holder of 'moderate all communities' on an owner; an admin on
    another admin."""
    holder = make_user(None, 'rpholder', local=True)
    grant_permission(holder, 'moderate all communities')
    admin, other_admin = (make_admin(make_user(None, name, local=True)) for name in ('rpadmina', 'rpadminb'))
    for actor, suspect in ((world['owner'], world['moderator']), (holder, world['owner']), (admin, other_admin)):
        report = _report(world, kind, author=suspect)
        assert _resolve(world, 'alpha', kind, report.id, True, actor).status_code == 200
        assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert len(_logged('resolve_report')) == 3


def test_the_web_queues_own_permission_ranks_above_an_owner(world):
    """The web community queue lets in 'administer all communities'; held instance-wide, it outranks the owner."""
    holder = make_user(None, 'rpwebholder', local=True)
    grant_permission(holder, 'administer all communities')
    report = _report(world, 'post', author=world['owner'])
    assert moderator_refusal(holder, report, world['community']) is None
    assert moderator_refusal(holder, _report(world, 'post', author=holder), world['community']) == SELF_REFUSAL


def test_a_moderator_acts_on_a_report_about_a_paying_member(world):
    """A role that came with a subscription ranks nobody above a community's moderators; owning the community still does,
    and so does a role an admin gave."""
    moderator, community = world['moderator'], world['community']
    payer = make_user(None, 'rppayer', local=True)
    for person in (payer, world['owner']):
        db.session.add(RoleGrant(user_id=person.id, role_id=staff_role().id, via_tier=True))
    db.session.commit()
    report = _report(world, 'post', author=payer)
    assert moderator_refusal(moderator, report, community) is None
    assert moderator_refusal(moderator, _report(world, 'post', author=world['owner']), community) == ABOVE_REFUSAL
    grant_permission(payer, 'ban users')
    assert moderator_refusal(moderator, report, community) == ABOVE_REFUSAL


def test_the_refusal_names_why(world):
    report = _report(world, 'post', author=world['moderator'])
    assert moderator_refusal(world['moderator'], report, world['community']) == SELF_REFUSAL
    assert moderator_refusal(world['owner'], report, world['community']) is None
    above = _report(world, 'post', author=world['owner'])
    assert moderator_refusal(world['moderator'], above, world['community']) == ABOVE_REFUSAL
    about_nobody = Report(reasons='spam', type=REPORT_TYPE_POST, reporter_id=world['reporter'].id,
                          in_community_id=world['community'].id)
    assert moderator_refusal(world['moderator'], about_nobody, world['community']) is None
    about_someone_gone = Report(reasons='spam', type=REPORT_TYPE_POST, reporter_id=world['reporter'].id,
                                in_community_id=world['community'].id, suspect_user_id=999999)
    assert moderator_refusal(world['moderator'], about_someone_gone, world['community']) is None


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
def test_the_web_queue_refuses_a_moderator_a_report_about_themselves_or_above_them(world, action):
    app = world['app']
    for suspect in (world['moderator'], world['owner']):
        report = _report(world, 'post', author=suspect)
        client = logged_in(app, world['moderator'])
        token = csrf(app, client)
        response = client.post(_queue(app, action, world['community'].id, report.id),
                               data={'submit': 'Go', 'csrf_token': token})
        assert response.status_code == 403
        assert db.session.get(Report, report.id).status == REPORT_STATE_NEW
    assert ModLog.query.count() == 0


@pytest.mark.parametrize('action, status', [('resolve', REPORT_STATE_RESOLVED), ('ignore', REPORT_STATE_DISCARDED)])
def test_the_web_queue_lets_an_owner_act_on_a_moderators_report(world, action, status):
    app = world['app']
    report = _report(world, 'post', author=world['moderator'])
    client = logged_in(app, world['owner'])
    token = csrf(app, client)
    response = client.post(_queue(app, action, world['community'].id, report.id),
                           data={'submit': 'Go', 'csrf_token': token})
    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == status


def _message_report(world, suspect_user=None, status=REPORT_STATE_NEW) -> Report:
    sender, recipient = world['author'], world['reporter']
    conversation = Conversation(user_id=sender.id)
    conversation.members.extend([sender, recipient])
    db.session.add(conversation)
    db.session.commit()
    message = ChatMessage(sender_id=sender.id, recipient_id=recipient.id, conversation_id=conversation.id,
                          body='hello', body_html='<p>hello</p>')
    db.session.add(message)
    db.session.commit()
    report = Report(reasons='spam', description='', type=REPORT_TYPE_MESSAGE, reporter_id=recipient.id,
                    suspect_conversation_id=conversation.id, status=status,
                    suspect_user_id=suspect_user.id if suspect_user else None,
                    targets={'gen': '0', 'suspect_conversation_id': conversation.id, 'reporter_id': recipient.id,
                             'suspect_message_id': message.id})
    db.session.add(report)
    db.session.commit()
    return report


@pytest.mark.parametrize('surface', SURFACES)
def test_resolving_a_message_report_writes_the_queues_modlog_entry(world, surface):
    admin = make_admin(make_user(None, 'rpmsgadmin', local=True))
    report = _message_report(world)
    response = world['client'].put(SURFACES[surface] + '/private_message/report/resolve',
                                   json={'report_id': report.id, 'resolved': True}, headers=_bearer(admin))
    assert response.status_code == 200, response.get_data(as_text=True)
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    [entry] = _logged('resolve_report')
    assert entry.user_id == admin.id
    reopened = world['client'].put(SURFACES[surface] + '/private_message/report/resolve',
                                   json={'report_id': report.id, 'resolved': False}, headers=_bearer(admin))
    assert reopened.status_code == 200
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW
    assert len(_logged('reopen_report')) == 1


def test_a_resolved_message_report_resolved_again_logs_nothing_more(world):
    admin = make_admin(make_user(None, 'rpmsgadmin', local=True))
    report = _message_report(world, status=REPORT_STATE_RESOLVED)
    assert world['client'].put('/api/alpha/private_message/report/resolve',
                               json={'report_id': report.id, 'resolved': True},
                               headers=_bearer(admin)).status_code == 200
    assert _logged('resolve_report') == []


def test_an_admin_may_not_act_on_a_message_report_about_themselves(world):
    admin = make_admin(make_user(None, 'rpmsgadmin', local=True))
    for path in ('/private_message/report/resolve', '/private_message/conversation/report/resolve'):
        report = _message_report(world, suspect_user=admin)
        response = world['client'].put('/api/alpha' + path, json={'report_id': report.id, 'resolved': True},
                                       headers=_bearer(admin))
        assert response.status_code == 400 and _error(response) == 'not_higher_admin'
        assert db.session.get(Report, report.id).status == REPORT_STATE_NEW
    assert ModLog.query.count() == 0


def test_a_conversation_report_is_resolved_and_reopened_through_the_queue(world):
    admin = make_admin(make_user(None, 'rpconvadmin', local=True))
    report = _message_report(world)
    path = '/api/alpha/private_message/conversation/report/resolve'
    assert world['client'].put(path, json={'report_id': report.id, 'resolved': True},
                               headers=_bearer(admin)).status_code == 200
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert world['client'].put(path, json={'report_id': report.id, 'resolved': True},
                               headers=_bearer(admin)).status_code == 200
    assert len(_logged('resolve_report')) == 1
    assert world['client'].put(path, json={'report_id': report.id, 'resolved': False},
                               headers=_bearer(admin)).status_code == 200
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW
    assert len(_logged('reopen_report')) == 1
