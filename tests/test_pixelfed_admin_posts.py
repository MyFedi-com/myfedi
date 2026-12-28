"""Pixelfed's admin API, the rest: the posts screens, a post's moderation (removal, labels, unlisting, marking its
author a spammer), an instance's counts and the week's graphs. tests/test_pixelfed_admin.py covers the other screens.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest

from app import db
from app.constants import REPORT_STATE_NEW, REPORT_TYPE_POST
from app.mastodon import ids
from app.models import Instance, ModLog, Post, Report, SiteDomain, utcnow
from app.oauth_server import admin_scopes
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, limit_role, make_admin, make_community, make_instance, make_post, \
    make_post_reply, make_user
from app.models import RolePermission, RolePermissionDomain
from app.shared import admin as shared_admin
from app.shared.post import unlist_post
from app.oauth_server import tokens
from tests.test_pixelfed_admin import ADMIN_SCOPES, EVERYTHING, _get, _post, _role

CONTENT = ('administer communities pages', 'moderate all communities', 'remove and restore content')


@pytest.fixture
def world(app, api_baseline):
    """As in tests/test_pixelfed_admin.py, but the mapped role also holds the content page's permissions."""
    staff = _role('Staff', *EVERYTHING, *CONTENT)
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Pixelfed', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'staffer', local=True)
    grant_role(staffer, staff)
    nobody = make_user(None, 'plainperson', local=True)
    member = make_user(None, 'member', local=True)

    def token(person, scope=ADMIN_SCOPES):
        return tokens.issue_token(registered, person, scope)[0]

    return {'staff': staff, 'staffer': staffer, 'nobody': nobody, 'member': member, 'token': token,
            'admin_token': token(staffer), 'client': app.test_client()}


@pytest.fixture
def posts(world):
    """33 posts by the member, just over the page of 30. Number 3 is NSFW, 4 is unlisted and 5 has a body to search
    for. Also a remote post and a followers-only one.
    """
    community = make_community('pfposts')
    rows = [make_post(community, world['member'], ap_id=f'https://test.piefed.local/post/pfp{n}', title=f'Pic {n}')
            for n in range(33)]
    for post in rows:
        post.instance_id = 1
    rows[3].nsfw = True
    rows[4].visibility = 'unlisted'
    rows[5].body = 'a sunset over the sea'
    far = make_instance('far.example.test')
    remote = make_user(far, 'pfremoteauthor')
    stranger = make_post(community, remote, ap_id='https://far.example.test/p/1', title='From afar')
    stranger.instance_id = far.id
    followers = make_post(community, world['member'], ap_id='https://test.piefed.local/post/pff', title='Secret')
    followers.visibility = 'followers'
    db.session.commit()
    return {'community': community, 'rows': rows, 'remote': stranger, 'followers': followers}


def _ids(body) -> list:
    return [status['id'] for status in body['data']]


def test_the_posts_list_pages_by_position(world, posts):
    first = _get(world, '/api/admin/posts/list').get_json()
    assert len(first['data']) == 30 and first['meta']['per_page'] == 30
    rows = posts['rows']
    assert _ids(first)[0] == ids.status_id(rows[-1])   # newest first
    second = _get(world, f"/api/admin/posts/list?cursor={first['meta']['next_cursor']}").get_json()
    assert _ids(second)[:3] == [ids.status_id(row) for row in reversed(rows[:3])]
    assert not set(_ids(first)) & set(_ids(second))
    oldest = _get(world, '/api/admin/posts/list?sort=asc').get_json()
    row_ids = [int(status) & (2 ** 31 - 1) for status in _ids(oldest)]   # a status id's low bits are its row's
    assert row_ids == sorted(row_ids) and rows[0].id in row_ids
    assert _get(world, '/api/admin/posts/list?cursor=junk').status_code == 400


@pytest.mark.parametrize('query, expected', [
    ('filter=nsfw', [3]), ('filter=unlisted', [4]), ('filter=private', []), ('q=sunset', [5]), ('q=Pic%2032', [32])])
def test_the_posts_list_filters(world, posts, query, expected):
    body = _get(world, f'/api/admin/posts/list?{query}').get_json()
    assert _ids(body) == [ids.status_id(posts['rows'][n]) for n in expected]


def test_the_posts_list_by_place_author_and_id(world, posts):
    remote = posts['remote']
    assert _ids(_get(world, '/api/admin/posts/list?filter=remote').get_json()) == [ids.status_id(remote)]
    assert ids.status_id(remote) in _ids(_get(world, '/api/admin/posts/list?filter=all').get_json())
    assert ids.status_id(remote) not in _ids(_get(world, '/api/admin/posts/list').get_json())
    assert _ids(_get(world, f'/api/admin/posts/list?q={ids.status_id(posts["rows"][7])}').get_json()) == \
        [ids.status_id(posts['rows'][7])]
    assert _ids(_get(world, '/api/admin/posts/list?q=99999999999').get_json()) == []
    assert len(_ids(_get(world, '/api/admin/posts/list?q=@member').get_json())) == 30
    assert _ids(_get(world, '/api/admin/posts/list?q=@nobodyhere').get_json()) == []
    assert _ids(_get(world, '/api/admin/posts/list?q=@').get_json()) == []
    assert len(_ids(_get(world, f"/api/admin/posts/list?profile_id={world['member'].id}").get_json())) == 30
    assert _ids(_get(world, '/api/admin/posts/list?profile_id=x').get_json()) == []
    for bad in ('filter=odd', 'sort=up', 'q=' + 'x' * 121):
        assert _get(world, f'/api/admin/posts/list?{bad}').status_code == 422
    assert ids.status_id(posts['followers']) not in _ids(_get(world, '/api/admin/posts/list?q=Secret').get_json())


def test_one_post_with_its_reports_and_its_authors_limits(world, posts):
    post = posts['rows'][3]
    db.session.add(Report(reasons='Spam', type=REPORT_TYPE_POST, reporter_id=world['nobody'].id,
                          suspect_post_id=post.id, suspect_user_id=post.user_id, status=REPORT_STATE_NEW,
                          in_community_id=post.community_id))
    db.session.commit()
    body = _get(world, f'/api/admin/posts/get?id={ids.status_id(post)}').get_json()
    assert body['data']['id'] == ids.status_id(post)
    meta = body['meta']
    assert meta['is_nsfw'] is True and meta['report_count'] == meta['open_report_count'] == 1
    assert meta['scope'] == 'public' and meta['type'] == 'text' and meta['autospam'] is False
    assert meta['profile']['username'] == 'member' and meta['profile']['moderation']['cw'] is False
    unlisted = _get(world, f'/api/admin/posts/get?id={ids.status_id(posts["rows"][4])}').get_json()
    assert unlisted['meta']['scope'] == 'unlisted'
    remote = _get(world, f'/api/admin/posts/get?id={ids.status_id(posts["remote"])}').get_json()
    assert remote['meta']['profile']['user_id'] is None and remote['meta']['is_local'] is False


def test_a_post_out_of_reach_is_not_found(world, posts):
    reply = make_post_reply(posts['rows'][0], world['member'])
    for raw in (ids.status_id(posts['followers']), ids.status_id(reply), 'x', '', '999999999999999'):
        assert _get(world, f'/api/admin/posts/get?id={raw}').status_code == 404
    with patch('app.mastodon.pixelfed_admin.readable', return_value=False):
        assert _get(world, f'/api/admin/posts/get?id={ids.status_id(posts["rows"][0])}').status_code == 404
        assert _get(world, '/api/admin/posts/list').get_json()['data'] == []


def _without(world, *permissions) -> str:
    """A token of someone holding the mapped role, which lacks `permissions`."""
    narrow = _role('Narrower', *(name for name in EVERYTHING + CONTENT if name not in permissions))
    set_setting(admin_scopes.SETTING, narrow.id)
    holder = make_user(None, 'pfnarrower', local=True)
    grant_role(holder, narrow)
    return world['token'](holder)


def test_the_posts_screens_need_the_content_pages_permission(world, posts):
    token = _without(world, 'administer communities pages')
    assert _get(world, '/api/admin/posts/list', token).status_code == 404
    assert _get(world, f'/api/admin/posts/get?id={ids.status_id(posts["rows"][0])}', token).status_code == 404


def test_a_domain_scoped_content_admin_sees_their_domains_posts_alone(world):
    x = SiteDomain(domain='x.pfposts.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    scoped = limit_role(_role('XContent', *CONTENT), x)
    set_setting(admin_scopes.SETTING, scoped.id)
    holder = make_user(None, 'pfxcontent', local=True)
    holder.site_domain_id = x.id
    grant_role(holder, scoped)
    theirs = make_community('pfxplace')
    theirs.site_domain_id = x.id
    ours = make_community('pfdefaultplace')
    in_x = make_post(theirs, world['member'], ap_id='https://test.piefed.local/post/pfx', title='X')
    elsewhere = make_post(ours, world['member'], ap_id='https://test.piefed.local/post/pfo', title='O')
    for post in (in_x, elsewhere):
        post.instance_id = 1
    db.session.commit()
    token = world['token'](holder)
    listed = _get(world, '/api/admin/posts/list?filter=all', token).get_json()
    assert _ids(listed) == [ids.status_id(in_x)]
    assert _get(world, f'/api/admin/posts/get?id={ids.status_id(elsewhere)}', token).status_code == 404
    response = _post(world, f'/api/admin/moderate/post/{ids.status_id(elsewhere)}', {'action': 'cw'}, token)
    assert response.status_code == 400 and elsewhere.nsfw is not True   # out of reach: as one nobody holds


def _moderate(world, post, action, token=None):
    return _post(world, f'/api/admin/moderate/post/{ids.status_id(post)}', {'action': action}, token)


def test_a_warning_toggles_the_posts_sensitive_label(world, posts):
    post = posts['rows'][0]
    with patch('app.shared.post.task_selector') as federated:
        assert _moderate(world, post, 'cw').get_json()['sensitive'] is True
        assert post.nsfw is True and federated.call_args.args == ('edit_post',)
        assert _moderate(world, post, 'cw').get_json()['sensitive'] is False
    assert ModLog.query.filter_by(action='edit_post_labels').count() == 2


def test_unlisting_narrows_and_nothing_widens(world, posts):
    post = posts['rows'][0]
    with patch('app.shared.post.task_selector'):
        assert _moderate(world, post, 'mark-unlisted').status_code == 200
    assert post.visibility == 'unlisted'
    with patch('app.shared.post.task_selector') as federated:
        _moderate(world, post, 'mark-unlisted')   # already narrower: left as it is
        assert federated.call_count == 0
    assert _moderate(world, post, 'mark-public').status_code == 403 and post.visibility == 'unlisted'
    assert _moderate(world, post, 'mark-private').status_code == 403 and post.visibility == 'unlisted'


def test_deleting_is_the_moderators_removal(world, posts):
    post = posts['rows'][0]
    with patch('app.shared.post.task_selector'):
        response = _moderate(world, post, 'delete')
    assert response.status_code == 200 and response.get_json() == []
    assert post.deleted is True and post.deleted_by == world['staffer'].id
    assert db.session.get(Post, post.id) is not None   # kept as evidence
    assert _moderate(world, post, 'delete').status_code == 400  # gone: no post to act on


def test_a_spammer_is_silenced_and_sensitized(world, posts):
    response = _moderate(world, posts['rows'][0], 'mark-spammer')
    member = world['member']
    assert response.status_code == 200 and member.ban_posts and member.ban_comments and member.sensitized
    assert {'silence_user', 'sensitize_user'} <= {entry.action for entry in ModLog.query}


def test_no_post_of_an_admin_or_their_account_is_moderated(world, posts):
    admin = make_admin(make_user(None, 'pfadminposter', local=True))
    theirs = make_post(posts['community'], admin, ap_id='https://test.piefed.local/post/pfadmin', title='Mine')
    for action in ('cw', 'mark-unlisted', 'delete', 'mark-spammer'):
        response = _moderate(world, theirs, action)
        assert response.status_code == 400 and response.get_json()['error'] == 'Cannot moderate admin accounts'
    assert theirs.nsfw is not True and theirs.deleted is not True and admin.sensitized is not True


def test_the_moderation_answers_as_pixelfed(world, posts):
    assert _post(world, f'/api/admin/moderate/post/{ids.status_id(posts["rows"][0])}', {'action': 'odd'}
                 ).status_code == 422
    assert _post(world, '/api/admin/moderate/post/99999999999', {'action': 'cw'}).status_code == 400
    nobody = world['token'](world['nobody'])
    assert _moderate(world, posts['rows'][0], 'cw', nobody).status_code == 403


@pytest.mark.parametrize('action, permission', [('cw', 'moderate all communities'),
                                                ('mark-unlisted', 'moderate all communities'),
                                                ('delete', 'remove and restore content')])
def test_each_action_needs_its_web_permission(world, posts, action, permission):
    post = posts['rows'][0]
    assert _moderate(world, post, action, _without(world, permission)).status_code == 403
    assert post.nsfw is not True and post.visibility == 'public' and post.deleted is not True


def test_an_instances_counts_are_read_afresh(world):
    far = make_instance('far.example.test')
    author = make_user(far, 'pfcounted')
    make_post(make_community('pfcounts'), author, ap_id='https://far.example.test/p/2', title='x').instance_id = far.id
    db.session.commit()
    body = _post(world, '/api/admin/instances/refresh-stats', {'id': far.id}).get_json()
    assert body['user_count'] == 1 and body['status_count'] == 1
    assert _get(world, f'/api/admin/instances/get?id={far.id}').get_json()['user_count'] == 1
    assert _post(world, '/api/admin/instances/refresh-stats', {}).status_code == 422
    assert _post(world, '/api/admin/instances/refresh-stats', {'id': 2147483000}).status_code == 404
    nobody = world['token'](world['nobody'])
    assert _post(world, '/api/admin/instances/refresh-stats', {'id': far.id}, nobody).status_code == 404


def test_the_weeks_graphs(world, posts):
    yesterday = utcnow().replace(hour=12) - timedelta(days=1)
    world['member'].created = yesterday
    posts['rows'][0].posted_at = yesterday
    Instance.query.filter_by(domain='far.example.test').one().created_at = yesterday
    db.session.commit()
    body = _get(world, '/api/admin/instance/stats').get_json()
    for key in ('users', 'posts', 'instances'):
        assert len(body[key]['days']) == 7 and body[key]['days'][0]['count'] >= 1, key
        assert body[key]['change'] == sum(day['count'] for day in body[key]['days'])
        assert body[key]['min'] <= body[key]['max'] <= body[key]['total']
    assert body['users']['days'][0]['label'] == body['users']['days'][0]['label_full'][0]


def test_the_graphs_show_only_what_the_person_may_see(world):
    """The staffer's own graphs come first: they count something, so the zeros after them are a refusal."""
    everything = _get(world, '/api/admin/instance/stats').get_json()
    assert all(everything[graph]['total'] > 0 for graph in ('users', 'posts', 'instances'))
    narrow = _role('Narrow', 'ban users')
    set_setting(admin_scopes.SETTING, narrow.id)
    holder = make_user(None, 'pfnarrow', local=True)
    grant_role(holder, narrow)
    body = _get(world, '/api/admin/instance/stats', world['token'](holder)).get_json()
    assert body['users']['total'] == body['posts']['total'] == body['instances']['total'] == 0
    assert _get(world, '/api/admin/instance/stats', world['token'](world['nobody'])).status_code == 404


def _mapped_to(world, *permissions) -> str:
    """A token of someone who holds every content and users permission through a role of their own, while the admin
    scopes map to a role holding `permissions` alone. The token must reach no further than the mapped role.
    """
    mapped = _role('Mapped', *permissions)
    set_setting(admin_scopes.SETTING, mapped.id)
    holder = make_user(None, 'pfmappedholder', local=True)
    grant_role(holder, mapped)
    grant_role(holder, _role('HeldElsewhere', *CONTENT, 'administer all users'))
    return world['token'](holder)


@pytest.mark.parametrize('action', ['cw', 'mark-unlisted', 'delete', 'mark-spammer'])
def test_one_unrelated_write_permission_moderates_no_post(world, posts, action):
    post = posts['rows'][0]
    response = _moderate(world, post, action, _mapped_to(world, 'ban users'))
    assert response.status_code == 403, response.get_data(as_text=True)
    assert post.nsfw is not True and post.visibility == 'public' and post.deleted is not True
    assert not world['member'].sensitized and not world['member'].ban_posts


def test_a_spammer_needs_the_users_page_in_the_mapped_role(world, posts):
    token = _mapped_to(world, *CONTENT)
    assert _moderate(world, posts['rows'][0], 'mark-spammer', token).status_code == 403
    assert not world['member'].sensitized


@pytest.mark.parametrize('action', ['cw', 'unlist'])
def test_a_reports_action_needs_its_permission_in_the_mapped_role(world, posts, action):
    post = posts['rows'][0]
    report = Report(reasons='Spam', type=REPORT_TYPE_POST, reporter_id=world['nobody'].id, suspect_post_id=post.id,
                    suspect_user_id=post.user_id, status=REPORT_STATE_NEW, in_community_id=post.community_id)
    db.session.add(report)
    db.session.commit()
    token = _mapped_to(world, 'administer all users')
    response = _post(world, '/api/admin/mod-reports/handle', {'action': action, 'id': report.id}, token)
    assert response.status_code == 403 and post.nsfw is not True and post.visibility == 'public'
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


@pytest.mark.parametrize('action', ['cw', 'mark-unlisted', 'delete', 'mark-spammer'])
def test_a_domain_scoped_admin_moderates_nothing_outside_their_domain(world, action):
    x = SiteDomain(domain='x.pfmod.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    scoped = limit_role(_role('XAll', *CONTENT, *EVERYTHING), x)
    set_setting(admin_scopes.SETTING, scoped.id)
    holder = make_user(None, 'pfxmod', local=True)
    holder.site_domain_id = x.id
    grant_role(holder, scoped)
    post = make_post(make_community('pfdefaultmod'), world['member'], ap_id='https://test.piefed.local/post/pfdm',
                     title='Out of reach')
    db.session.commit()
    response = _moderate(world, post, action, world['token'](holder))
    assert response.status_code in (400, 403), response.get_data(as_text=True)
    assert post.nsfw is not True and post.visibility == 'public' and post.deleted is not True
    assert not world['member'].sensitized and not world['member'].ban_posts


def test_a_spammer_out_of_the_profiles_or_oneself_is_refused(world, posts):
    banned = make_user(None, 'pfbannedauthor', local=True)
    theirs = make_post(posts['community'], banned, ap_id='https://test.piefed.local/post/pfban', title='Banned')
    theirs.instance_id = 1
    banned.banned = True   # Pixelfed lists no suspended profile
    mine = make_post(posts['community'], world['staffer'], ap_id='https://test.piefed.local/post/pfmine', title='Me')
    mine.instance_id = 1
    db.session.commit()
    assert _moderate(world, theirs, 'mark-spammer').status_code == 403 and not banned.sensitized
    response = _moderate(world, mine, 'mark-spammer')
    assert response.status_code == 400 and not world['staffer'].sensitized


def test_a_permission_held_on_another_domain_alone_moderates_no_post_here(world, posts):
    x = SiteDomain(domain='x.pfheld.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    row = RolePermission.query.filter_by(role_id=world['staff'].id, permission='moderate all communities').one()
    row.all_domains = False
    row.domains = [RolePermissionDomain(role_id=world['staff'].id, permission=row.permission, site_domain_id=x.id)]
    db.session.commit()
    post = posts['rows'][0]
    assert _moderate(world, post, 'cw').status_code == 403 and post.nsfw is not True


def test_content_posts_are_none_for_someone_who_holds_the_page_nowhere(world):
    assert shared_admin.content_posts(world['nobody']) is None


def test_unlisting_ones_own_post_or_a_draft_logs_and_federates_nothing(world, posts):
    post = posts['rows'][0]
    post.status = 0
    db.session.commit()
    with patch('app.shared.post.task_selector') as federated:
        unlist_post(post, world['member'])
    assert post.visibility == 'unlisted' and federated.call_count == 0
    assert ModLog.query.filter_by(action='edit_post_labels').count() == 0
