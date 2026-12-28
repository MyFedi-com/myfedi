"""Communities in Lemmy 1.0's API: reading, making, editing, listing, moderating and reporting them, each with the
permission check of the code it shares. Lemmy's visibility and vote settings are taken where PieFed has the same and
refused where it does not, and Lemmy's tags are PieFed's flair. Answers are in lemmy-js-client 1.0's types.
"""
from datetime import timedelta

from unittest.mock import patch

import pytest

from app.models import utcnow
from app import db, limiter
from app.constants import DOWNVOTE_ACCEPT_INSTANCE, DOWNVOTE_ACCEPT_TRUSTED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED
from app.models import Community, CommunityDeletion, CommunityFlair, CommunityMember, File, NotificationSubscription, \
    ModLog, Report
from tests.factories import a_keypair, grant_permission, make_community, make_community_flair, make_feed_item, make_file, \
    make_local_feed, make_user
from tests.lemmy_v4_client import bearer, call, refused


@pytest.fixture
def world(lemmy_v4):
    """The shared world, whose person owns a community, with an ordinary member of it (`theirs`)."""
    owner, member = lemmy_v4['person'], make_user(None, 'lemmyfourmember', local=True)
    owner.private_key, owner.public_key = a_keypair()  # a community's owner signs its activities
    owner.created = utcnow() - timedelta(days=2)  # creating a community needs an account a day old
    community = make_community('lemmyfourowned')
    db.session.add(CommunityMember(user_id=owner.id, community_id=community.id, is_moderator=True, is_owner=True))
    db.session.add(CommunityMember(user_id=member.id, community_id=community.id))
    db.session.commit()
    return {**lemmy_v4, 'owner': owner, 'member': member, 'community': community, 'theirs': bearer(member)}


def test_a_community_is_read_by_id_or_name(world):
    for query in ({'id': world['community'].id}, {'name': 'lemmyfourowned'}):
        body = call(world, 'get', '/community', query, 'GetCommunityResponse')
        assert body['community_view']['community']['id'] == world['community'].id
        assert body['community_view']['can_mod'] is True
        assert [row['moderator']['id'] for row in body['moderators']] == [world['owner'].id]
    assert refused(world, 'get', '/community', {}) == 'unknown'


def test_a_member_may_not_moderate_it(world):
    assert call(world, 'get', '/community', {'id': world['community'].id}, 'GetCommunityResponse',
                headers=world['theirs'])['community_view']['can_mod'] is False


def test_a_community_is_made_edited_and_deleted_under_lemmy_1_s_names(world):
    made = call(world, 'post', '/community', {'name': 'lemmyfourmade', 'sidebar': 'About it.',
                                             'posting_restricted_to_mods': True, 'visibility': 'local_only_public',
                                             'post_downvotes': 'local', 'comment_downvotes': 'local'},
                'CommunityResponse')
    community = made['community_view']['community']
    stored = db.session.get(Community, community['id'])
    assert (community['title'], community['sidebar'], community['visibility']) == \
        ('lemmyfourmade', 'About it.', 'local_only_public')
    assert stored.local_only is True and stored.restricted_to_mods is True
    assert stored.downvote_accept_mode == DOWNVOTE_ACCEPT_INSTANCE
    edited = call(world, 'put', '/community', {'community_id': stored.id, 'title': 'Renamed', 'summary': 'Short.',
                                               'visibility': 'public', 'post_downvotes': 'local',
                                               'post_upvotes': 'all'}, 'CommunityResponse')
    assert edited['community_view']['community']['title'] == 'Renamed' and stored.local_only is False
    assert stored.description == 'Short.'
    call(world, 'put', '/community', {'community_id': stored.id, 'visibility': 'local_only_private'},
         'CommunityResponse')
    assert stored.private is True and stored.local_only is True
    deleted = call(world, 'delete', '/community', {'community_id': stored.id, 'deleted': True}, 'CommunityResponse')
    assert deleted['community_view']['community']['deleted'] is True and stored.banned is True


def test_a_setting_piefed_has_not_is_refused_and_changes_nothing(world):
    community = world['community']
    for body in ({'visibility': 'private'}, {'visibility': 'unlisted'}, {'post_upvotes': 'local'},
                 {'post_downvotes': 'local', 'comment_downvotes': 'disable'}):
        assert refused(world, 'put', '/community', {'community_id': community.id, **body}) == 'not_supported'
    assert refused(world, 'post', '/community', {'name': 'lemmyfourprivate', 'visibility': 'local_only_private'}) == \
        'not_supported'
    for body in ({'visibility': 'sideways'}, {'post_downvotes': 'some'}):
        assert refused(world, 'put', '/community', {'community_id': community.id, **body}) == 'invalid_request'
    assert refused(world, 'put', '/community', {'community_id': 'x'}) == 'invalid_request'
    assert refused(world, 'put', '/community', {'community_id': 999999}, status=404) == 'not_found'
    assert community.local_only is False and community.private is False


def test_a_downvote_setting_read_back_unchanged_changes_nothing(world):
    community = world['community']
    community.downvote_accept_mode = DOWNVOTE_ACCEPT_TRUSTED  # Lemmy's name for it is `subscribed`
    db.session.commit()
    call(world, 'put', '/community', {'community_id': community.id, 'post_downvotes': 'subscribed',
                                      'comment_downvotes': 'subscribed'}, 'CommunityResponse')
    assert community.downvote_accept_mode == DOWNVOTE_ACCEPT_TRUSTED


def test_a_member_does_not_edit_someone_elses_community(world):
    assert refused(world, 'put', '/community', {'community_id': world['community'].id, 'title': 'Mine now'},
                   headers=world['theirs'], status=401) == 'incorrect_login'
    assert world['community'].title == 'lemmyfourowned'


@pytest.mark.parametrize('query', [{}, {'type_': 'local', 'sort': 'subscribers'}, {'sort': 'active_daily'},
                                   {'search_term': 'fourown', 'show_nsfw': 'true'}, {'type_': 'subscribed'}])
def test_communities_are_listed(world, query):
    body = call(world, 'get', '/community/list', query, 'PagedResponse<CommunityView>')
    assert world['community'].id in [view['community']['id'] for view in body['items']]


def test_a_listing_lemmy_has_not_is_refused(world):
    assert refused(world, 'get', '/community/list', {'type_': 'popular'}) == 'invalid_request'


def test_a_feeds_communities_are_listed(world):
    feed = make_local_feed('lemmyfourfeed', public=True, user=world['owner'])
    make_feed_item(feed, world['community'])
    body = call(world, 'get', '/community/list', {'multi_community_id': feed.id, 'limit': 1},
                'PagedResponse<CommunityView>')
    assert [view['community']['id'] for view in body['items']] == [world['community'].id] and 'next_page' not in body
    assert refused(world, 'get', '/community/list', {'multi_community_id': 'x'}) == 'invalid_request'


def test_a_random_community_is_one_the_person_may_see(world, monkeypatch):
    body = call(world, 'get', '/community/random', {'type_': 'subscribed', 'show_nsfw': 'false'}, 'CommunityResponse')
    assert body['community_view']['community']['id'] == world['community'].id
    monkeypatch.setattr('app.lemmy.v4.communities.random.randint', lambda low, high: high + 5)  # past the last page
    assert call(world, 'get', '/community/random', {'type_': 'subscribed'}, 'CommunityResponse')
    db.session.query(CommunityMember).filter_by(user_id=world['owner'].id).delete()
    db.session.commit()
    assert refused(world, 'get', '/community/random', {'type_': 'subscribed'}, status=404) == 'not_found'


def test_following_and_moderators(world):
    other = make_community('lemmyfourother')
    body = call(world, 'post', '/community/follow', {'community_id': other.id, 'follow': True}, 'CommunityResponse')
    assert body['community_view']['community_actions']['follow_state'] == 'accepted'
    added = call(world, 'post', '/community/mod', {'community_id': world['community'].id,
                                                   'person_id': world['member'].id, 'added': True},
                 'AddModToCommunityResponse')
    assert world['member'].id in [row['moderator']['id'] for row in added['moderators']]


def test_an_owner_makes_a_moderator_an_owner(world):
    CommunityMember.query.filter_by(user_id=world['member'].id).one().is_moderator = True
    db.session.commit()
    body = call(world, 'post', '/community/transfer', {'community_id': world['community'].id,
                                                       'person_id': world['member'].id}, 'GetCommunityResponse')
    assert body['community_view']['community']['id'] == world['community'].id
    assert world['community'].is_owner(world['member'])


def test_an_admin_removes_a_community(world):
    admin = make_user(None, 'lemmyfourcommunityadmin', local=True)
    grant_permission(admin, 'administer communities pages')
    community = world['community']
    call(world, 'post', '/community/remove', {'community_id': community.id, 'removed': True, 'reason': 'Spam'},
         'CommunityResponse', headers=bearer(admin))
    assert community.banned is True and db.session.get(CommunityDeletion, community.id).reason == 'Spam'
    assert refused(world, 'post', '/community/remove', {'community_id': community.id, 'removed': False}) == \
        'not_an_admin'


def test_notifications_of_a_communitys_posts(world):
    community = world['community']

    def subscribed():
        return NotificationSubscription.query.filter_by(user_id=world['owner'].id, entity_id=community.id).count()
    call(world, 'put', '/community/notifications', {'community_id': community.id, 'mode': 'all_posts'})
    assert subscribed() == 1
    call(world, 'put', '/community/notifications', {'community_id': community.id, 'mode': 'replies_and_mentions'})
    assert subscribed() == 0
    assert refused(world, 'put', '/community/notifications', {'community_id': community.id, 'mode': 'mute'}) == \
        'not_supported'
    assert refused(world, 'put', '/community/notifications', {'community_id': community.id, 'mode': 'loud'}) == \
        'invalid_request'
    assert refused(world, 'put', '/community/notifications', {'mode': 'all_posts'}) == 'invalid_request'


def test_tags_are_the_communitys_flair(world):
    community = world['community']
    tag = call(world, 'post', '/community/tag', {'community_id': community.id, 'name': 'news', 'display_name': 'News',
                                                 'color': 'color04'}, 'CommunityTag')
    flair = db.session.get(CommunityFlair, tag['id'])
    assert (tag['name'], tag['color'], flair.flair, flair.background_color) == ('News', 'color04', 'News', '#198754')
    edited = call(world, 'put', '/community/tag', {'tag_id': flair.id, 'display_name': 'Updates', 'color': 'color07'},
                  'CommunityTag')
    assert (edited['name'], edited['color'], flair.flair) == ('Updates', 'color07', 'Updates')
    listed = call(world, 'get', '/community', {'id': community.id}, 'GetCommunityResponse')
    assert [row['id'] for row in listed['community_view']['tags']] == [flair.id]
    assert refused(world, 'delete', '/community/tag', {'tag_id': flair.id, 'delete': False}) == 'not_supported'
    assert refused(world, 'delete', '/community/tag', {'tag_id': flair.id}) == 'invalid_request'
    deleted = call(world, 'delete', '/community/tag', {'tag_id': flair.id, 'delete': True}, 'CommunityTag')
    assert deleted['deleted'] is True and db.session.get(CommunityFlair, flair.id) is None


def test_a_tag_is_refused_to_someone_who_does_not_moderate(world):
    community = world['community']
    flair = make_community_flair(community, 'kept', background_color='#123456')
    for method, body in (('post', {'community_id': community.id, 'name': 'x'}), ('put', {'tag_id': flair.id}),
                         ('delete', {'tag_id': flair.id, 'delete': True})):
        assert refused(world, method, '/community/tag', body, headers=world['theirs']) == 'not_a_mod_or_admin'
    assert db.session.get(CommunityFlair, flair.id).flair == 'kept'
    assert refused(world, 'post', '/community/tag', {'community_id': community.id}) == 'invalid_request'
    assert refused(world, 'post', '/community/tag', {'community_id': community.id, 'name': 'x',
                                                     'color': 'blue'}) == 'invalid_request'
    assert refused(world, 'delete', '/community/tag', {'tag_id': 999999, 'delete': True}) == 'unknown'
    body = call(world, 'get', '/community', {'id': community.id}, 'GetCommunityResponse')
    assert body['community_view']['tags'][0]['color'] == 'color01'  # the default: '#123456' is none of Lemmy's ten


@pytest.mark.parametrize('path, field', [('/community/icon', 'icon_url'), ('/community/banner', 'banner_url')])
def test_the_icon_and_banner_are_set_and_removed(world, path, field, monkeypatch):
    url = 'https://test.piefed.local/static/media/face.png'
    monkeypatch.setattr('app.lemmy.pictrs.post_upload_image', lambda auth, image: {'url': url})
    community = world['community']
    with patch('app.lemmy.v4.communities.put_community') as edited:
        response = world['client'].post(f'/api/v4{path}?id={community.id}', headers=world['headers'],
                                        data={'images[]': (open(__file__, 'rb'), 'face.png')},
                                        content_type='multipart/form-data')
        assert response.status_code == 200, response.get_data(as_text=True)
        assert edited.call_args.args[1] == {'community_id': community.id, field: url}
        call(world, 'delete', path, {'id': community.id})
        assert edited.call_args.args[1] == {'community_id': community.id, field: None}
    response = world['client'].post(f'/api/v4{path}?id={community.id}', headers=world['theirs'],
                                    data={'images[]': (open(__file__, 'rb'), 'face.png')},
                                    content_type='multipart/form-data')
    assert response.get_json() == {'error': 'not_a_mod_or_admin'}
    assert refused(world, 'post', f'{path}?id={community.id}') == 'invalid_request'
    assert refused(world, 'delete', path, {'id': 'x'}) == 'invalid_request'
    assert refused(world, 'delete', path, {'id': 999999}, status=404) == 'not_found'


def test_the_community_edit_really_clears_an_icon(world):
    """The request goes through the real edit, which the parametrized test above replaces."""
    community = world['community']
    icon = make_file(source_url='https://example.com/icon.png')
    community.icon_id = icon.id
    db.session.commit()

    call(world, 'delete', '/community/icon', {'id': community.id})

    db.session.refresh(community)
    assert community.icon_id is None
    assert db.session.get(File, icon.id) is None


def test_pending_follows_are_none(world):
    assert call(world, 'get', '/community/pending_follows/list', {}, 'PagedResponse<PendingFollowerView>') == \
        {'items': []}
    assert refused(world, 'post', '/community/pending_follows/approve', {'community_id': world['community'].id,
                                                                         'follower_id': 1, 'approve': True}) == \
        'not_supported'


def test_a_community_is_reported_to_the_admins_and_resolved(world, api_baseline):
    community = world['community']
    with patch('app.shared.community.get_recipient_language', return_value='en'):
        body = call(world, 'post', '/community/report', {'community_id': community.id, 'reason': 'Spam'},
                    'CommunityReportResponse', headers=world['theirs'])
    report = db.session.get(Report, body['community_report_view']['community_report']['id'])
    assert report.suspect_community_id == community.id and report.reasons == 'Spam'
    assert body['community_report_view']['creator']['id'] == world['member'].id
    assert refused(world, 'put', '/community/report/resolve', {'report_id': report.id, 'resolved': True}) == \
        'not_an_admin'
    admin = bearer(api_baseline.user1)
    reopened = call(world, 'put', '/community/report/resolve', {'report_id': report.id, 'resolved': False},
                    'CommunityReportResponse', headers=admin)  # open already: answered as it is
    assert reopened['community_report_view']['community_report']['resolved'] is False
    resolved = call(world, 'put', '/community/report/resolve', {'report_id': report.id, 'resolved': True,
                                                                'conclusion': 'Gone'},
                    'CommunityReportResponse', headers=admin)
    assert resolved['community_report_view']['community_report']['resolved'] is True
    assert report.status == REPORT_STATE_RESOLVED
    call(world, 'put', '/community/report/resolve', {'report_id': report.id, 'resolved': True},
         'CommunityReportResponse', headers=admin)  # closed already: answered as it is
    reopened = call(world, 'put', '/community/report/resolve', {'report_id': report.id, 'resolved': False},
                    'CommunityReportResponse', headers=admin)
    assert reopened['community_report_view']['community_report']['resolved'] is False
    assert report.status == REPORT_STATE_NEW
    assert ModLog.query.filter_by(action='reopen_report').count() == 1
    assert refused(world, 'put', '/community/report/resolve', {'report_id': 999999, 'resolved': True},
                   headers=admin, status=404) == 'not_found'
    assert refused(world, 'put', '/community/report/resolve', {'report_id': report.id}, headers=admin) == \
        'invalid_request'


def test_a_report_the_web_would_refuse_is_refused(world):
    community = world['community']
    assert refused(world, 'post', '/community/report', {'community_id': community.id}) == 'report_reason_required'
    assert refused(world, 'post', '/community/report', {'community_id': community.id, 'reason': 'x' * 257}) == \
        'report_too_long'
    community.private = True
    db.session.commit()
    stranger = make_user(None, 'lemmyfourstranger', local=True)
    assert refused(world, 'post', '/community/report', {'community_id': community.id, 'reason': 'Spam'},
                   headers=bearer(stranger), status=404) == 'not_found'
    assert Report.query.count() == 0


def test_making_communities_shares_alphas_bucket(onion_guard_limits_limited_app, api_baseline, monkeypatch):
    monkeypatch.setitem(onion_guard_limits_limited_app.config, 'ENABLE_ALPHA_API', 'true')
    monkeypatch.setattr('app.lemmy.v4.communities.COMMUNITY_LIMIT', '1/day')
    monkeypatch.setattr('app.lemmy.communities.COMMUNITY_LIMIT', '1/day')
    with onion_guard_limits_limited_app.app_context():
        person = make_user(None, 'lemmyfourcommunitylimit', local=True, with_keys=True)
        person.verified = True
        person.created = utcnow() - timedelta(days=2)  # creating a community needs an account a day old
        db.session.commit()
        headers, away = bearer(person), {'REMOTE_ADDR': '203.0.113.9'}
        client = onion_guard_limits_limited_app.test_client()
        limiter.reset()
        limiter.enabled = True
        try:
            codes = [client.post('/api/v3/community', json={'name': 'lemmyfourlimited0', 'title': 'l'},
                                 headers=headers, environ_base=away).status_code,
                     client.post('/api/v4/community', json={'name': 'lemmyfourlimited1'},
                                 headers=headers, environ_base=away).status_code]
        finally:
            limiter.reset()
            limiter.enabled = False
    assert codes == [200, 429]
