"""Acting on reports from the admin queue (Resolve and Ignore), and its status filter, order and paging.

The queue covers reports about accounts and chats, which belong to no community. The actions' effects live in
app/shared/report.py, shared with each community's moderation queue."""
import re
from datetime import timedelta

import pytest

from app import db
from app.constants import (REPORT_STATE_DISCARDED, REPORT_STATE_ESCALATED, REPORT_STATE_NEW,
                           REPORT_STATE_RESOLVED)
from app.models import Post, Report, User
from app.utils import utcnow
from tests.factories import make_community, make_post, make_user
from tests.test_admin_reports import a_report, page

pytestmark = pytest.mark.usefixtures('site')


def _post_reports(local, count=2, status=REPORT_STATE_NEW):
    """`count` reports about one post, which has counted them."""
    author = make_user(local, 'postauthor', local=True)
    community = make_community('reported')
    post = make_post(community, author, 'https://test.piefed.local/p/reported')
    post.reports = count
    reports = [Report(reasons='spam', description=f'about the post {n}', status=status, type=1,
                      source_instance_id=1, reporter_id=1, suspect_post_id=post.id, suspect_user_id=author.id,
                      in_community_id=community.id) for n in range(count)]
    db.session.add_all(reports)
    db.session.commit()
    return post, reports


def _user_report(local):
    suspect = make_user(local, 'suspect', local=True)
    suspect.reports = 1
    report = Report(reasons='harassment', description='about the account', status=REPORT_STATE_NEW, type=0,
                    source_instance_id=1, reporter_id=1, suspect_user_id=suspect.id)
    db.session.add(report)
    db.session.commit()
    return suspect, report


def _status(report_id):
    db.session.expire_all()
    return db.session.get(Report, report_id).status


def _csrf(app, client):
    from tests.test_admin_community_edit import csrf
    return csrf(app, client)


def test_resolving_closes_the_report_and_its_siblings(app, admin_client):
    client, local, remote = admin_client
    post, (first, second) = _post_reports(local)

    response = client.post(f'/admin/report/{first.id}/resolve',
                           data={'csrf_token': _csrf(app, client), 'also_resolve_others': '1'})

    assert response.status_code == 302
    assert (_status(first.id), _status(second.id)) == (REPORT_STATE_RESOLVED, REPORT_STATE_RESOLVED)
    assert db.session.get(Post, post.id).reports == 0


def test_resolving_without_the_others_closes_only_that_report(app, admin_client):
    client, local, remote = admin_client
    post, (first, second) = _post_reports(local)

    client.post(f'/admin/report/{first.id}/resolve', data={'csrf_token': _csrf(app, client)})

    assert (_status(first.id), _status(second.id)) == (REPORT_STATE_RESOLVED, REPORT_STATE_NEW)


def test_ignoring_a_report_about_an_account_closes_it_and_ignores_future_ones(app, admin_client):
    """Such a report has no siblings to sweep, so it has to be marked itself."""
    client, local, remote = admin_client
    suspect, report = _user_report(local)

    response = client.post(f'/admin/report/{report.id}/ignore', data={'csrf_token': _csrf(app, client)})

    assert response.status_code == 302
    assert _status(report.id) == REPORT_STATE_DISCARDED
    assert db.session.get(User, suspect.id).reports == -1


def test_ignoring_a_post_report_discards_its_siblings(app, admin_client):
    client, local, remote = admin_client
    post, (first, second) = _post_reports(local)

    client.post(f'/admin/report/{first.id}/ignore', data={'csrf_token': _csrf(app, client)})

    assert (_status(first.id), _status(second.id)) == (REPORT_STATE_DISCARDED, REPORT_STATE_DISCARDED)
    assert db.session.get(Post, post.id).reports == -1


def test_a_chat_report_can_be_resolved_though_it_has_no_counter(app, admin_client):
    client, local, remote = admin_client
    report = a_report(type=4)

    client.post(f'/admin/report/{report.id}/resolve', data={'csrf_token': _csrf(app, client)})

    assert _status(report.id) == REPORT_STATE_RESOLVED


def test_a_chat_report_can_be_ignored_though_it_has_no_counter(app, admin_client):
    client, local, remote = admin_client
    report = a_report(type=4)

    client.post(f'/admin/report/{report.id}/ignore', data={'csrf_token': _csrf(app, client)})

    assert _status(report.id) == REPORT_STATE_DISCARDED


def test_an_escalated_report_can_be_resolved(app, admin_client):
    client, local, remote = admin_client
    report = a_report(status=REPORT_STATE_ESCALATED)

    client.post(f'/admin/report/{report.id}/resolve', data={'csrf_token': _csrf(app, client)})

    assert _status(report.id) == REPORT_STATE_RESOLVED


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
@pytest.mark.parametrize('status', [REPORT_STATE_RESOLVED, REPORT_STATE_DISCARDED])
def test_a_closed_report_is_not_acted_on_again(app, admin_client, action, status):
    """Another admin got there first: the report keeps the state they gave it."""
    client, local, remote = admin_client
    report = a_report(status=status)

    response = client.post(f'/admin/report/{report.id}/{action}', data={'csrf_token': _csrf(app, client)})

    assert response.status_code == 404
    assert _status(report.id) == status


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
def test_an_unknown_report_is_a_404(app, admin_client, action):
    client = admin_client[0]

    response = client.post(f'/admin/report/999999/{action}', data={'csrf_token': _csrf(app, client)})

    assert response.status_code == 404


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
def test_the_actions_are_post_only(app, admin_client, action):
    client = admin_client[0]
    report = a_report()

    response = client.get(f'/admin/report/{report.id}/{action}')

    assert response.status_code == 405
    assert _status(report.id) == REPORT_STATE_NEW


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
def test_an_ordinary_user_may_not_act(app, admin_client, action):
    client, local, remote = admin_client
    report = a_report()
    ordinary = make_user(local, 'ordinary', local=True)
    from tests.conftest import forget_login
    forget_login()
    other = app.test_client()
    with other.session_transaction() as sess:
        sess['_user_id'] = str(ordinary.id)
        sess['_fresh'] = True

    response = other.post(f'/admin/report/{report.id}/{action}', data={'csrf_token': _csrf(app, other)})

    assert response.status_code in (302, 401, 403)
    assert _status(report.id) == REPORT_STATE_NEW


def test_the_queue_offers_the_actions_on_open_reports(app, admin_client):
    client = admin_client[0]
    report = a_report()

    body = page(client).get_data(as_text=True)

    assert f'action="/admin/report/{report.id}/resolve"' in body
    assert f'action="/admin/report/{report.id}/ignore"' in body
    assert 'data-confirm="Ignore this report? New reports about the same thing will be ignored too."' in body


def test_closed_reports_are_listed_without_actions(app, admin_client):
    client = admin_client[0]
    report = a_report(status=REPORT_STATE_RESOLVED, description='CLOSEDONE')

    body = page(client, status='resolved').get_data(as_text=True)

    assert 'CLOSEDONE' in body
    assert f'/admin/report/{report.id}/resolve' not in body


@pytest.mark.parametrize('status, shown', [
    ('open', {'NEWONE', 'ESCONE'}),
    ('escalated', {'ESCONE'}),
    ('resolved', {'RESONE'}),
    ('ignored', {'IGNONE'}),
    ('sideways', {'NEWONE', 'ESCONE'}),
])
def test_the_status_filter(app, admin_client, status, shown):
    client = admin_client[0]
    a_report(description='NEWONE')
    a_report(description='ESCONE', status=REPORT_STATE_ESCALATED)
    a_report(description='RESONE', status=REPORT_STATE_RESOLVED)
    a_report(description='IGNONE', status=REPORT_STATE_DISCARDED)

    body = page(client, status=status).get_data(as_text=True)

    assert {word for word in ('NEWONE', 'ESCONE', 'RESONE', 'IGNONE') if word in body} == shown


@pytest.mark.parametrize('sort, order', [('newest', ['LATER', 'EARLIER']), ('oldest', ['EARLIER', 'LATER']),
                                         ('nonsense', ['LATER', 'EARLIER'])])
def test_the_order(app, admin_client, sort, order):
    client = admin_client[0]
    earlier = a_report(description='EARLIER')
    later = a_report(description='LATER')
    earlier.created_at = utcnow() - timedelta(days=2)
    later.created_at = utcnow() - timedelta(days=1)
    db.session.commit()

    body = page(client, sort=sort).get_data(as_text=True)

    assert sorted(order, key=body.index) == order


def test_the_queue_pages_by_fifty_and_the_links_keep_the_filters(app, admin_client):
    client = admin_client[0]
    for n in range(51):
        a_report(reasons='flood', description=f'R{n:02d}', status=REPORT_STATE_ESCALATED, source_instance_id=1)

    body = page(client, search='flood', local_remote='local', status='escalated', sort='oldest',
                report_types='1').get_data(as_text=True)

    assert len(re.findall(r'id="report_\d+"', body)) == 50
    link = re.search(r'<a href="([^"]+)" class="btn btn-primary">\s*Next page', body).group(1)
    for part in ('page=2', 'search=flood', 'local_remote=local', 'status=escalated', 'sort=oldest',
                 'report_types=1'):
        assert part in link
    second = client.get(link.replace('&amp;', '&')).get_data(as_text=True)
    assert len(re.findall(r'id="report_\d+"', second)) == 1
    previous = re.search(r'<a href="([^"]+)" class="btn btn-primary">\s*<span aria-hidden="true">&larr;', second)
    assert 'status=escalated' in previous.group(1)


def test_the_default_filters_stay_out_of_the_page_links(app, admin_client):
    client = admin_client[0]
    for n in range(51):
        a_report(description=f'D{n:02d}')

    body = page(client).get_data(as_text=True)

    link = re.search(r'<a href="([^"]+)" class="btn btn-primary">\s*Next page', body).group(1)
    assert link == '/admin/reports?page=2'


@pytest.mark.parametrize('params, words', [
    ({}, 'No open reports.'),
    ({'search': 'zzz'}, 'No reports match these filters.'),
    ({'status': 'resolved'}, 'No reports match these filters.'),
    ({'local_remote': 'remote'}, 'No reports match these filters.'),
    ({'report_types': '2'}, 'No reports match these filters.'),
])
def test_an_empty_queue_says_why(app, admin_client, params, words):
    client = admin_client[0]

    body = page(client, **params).get_data(as_text=True)

    assert words in body


def test_the_filter_controls_are_labelled_and_keep_their_values(app, admin_client):
    client = admin_client[0]

    body = page(client, status='ignored', sort='oldest').get_data(as_text=True)

    for control in ('report_search', 'report_status', 'report_sort', 'report_types'):
        assert f'<label for="{control}" class="visually-hidden">' in body
    assert '<option value="ignored" selected>' in body
    assert '<option value="oldest" selected>' in body
    assert re.search(r'id="local_remote_all" checked', body)


@pytest.mark.parametrize('public', [True, False])
def test_acting_from_the_queue_is_logged_for_admins_only(app, admin_client, public):
    """That something was reported is not public, even where the modlog is."""
    from app.models import ModLog
    from app.utils import set_setting
    client, local, remote = admin_client
    set_setting('public_modlog', public)
    suspect, user_report = _user_report(local)
    chat_report = a_report(type=4)

    token = _csrf(app, client)  # once: a second token in the same test answers from g and saves nothing
    client.post(f'/admin/report/{user_report.id}/ignore', data={'csrf_token': token})
    client.post(f'/admin/report/{chat_report.id}/resolve', data={'csrf_token': token})

    ignored = ModLog.query.filter_by(action='ignore_report').one()
    resolved = ModLog.query.filter_by(action='resolve_report').one()
    assert (ignored.user_id, ignored.target_user_id, ignored.public) == (1, suspect.id, False)
    assert (resolved.user_id, resolved.target_user_id, resolved.community_id, resolved.public) == (1, None, None, False)
    assert ignored.type == resolved.type == 'admin'
