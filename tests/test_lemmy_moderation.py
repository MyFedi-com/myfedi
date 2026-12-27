"""A moderator's and an admin's part of Lemmy's API: the counts the Jerboa app asks for on every start, the report
queues, removing, locking and featuring, vote lists, bans and the modlog. Most requests go through the alpha API's
handlers and their permission checks; they answer in Lemmy 0.19.11's model.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import cache, db
from app.models import ChatMessage, CommunityBan, CommunityMember, Conversation, ModLog, PostReplyVote, PostVote, \
    Report, User
from app.utils import set_setting
from tests import lemmy_app_contract as contract
from tests.factories import grant_permission, make_admin, make_community, make_post, make_post_reply, make_user


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A signed-in person who moderates nothing."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    person = make_user(None, 'lemmymoderator', local=True)
    return {'client': app.test_client(), 'headers': {'Authorization': f'Bearer {person.encode_jwt_token()}'}}


def _bearer(user) -> dict:
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.mark.parametrize('path,model', [('/api/v3/user/report_count', 'GetReportCountResponse'),
                                        ('/api/v3/admin/registration_application/count',
                                         'GetUnreadRegistrationApplicationCountResponse')])
def test_the_counts_are_zero_for_someone_who_moderates_nothing_and_need_a_login(world, path, model):
    response = world['client'].get(path, headers=world['headers'])
    body = response.get_json()
    assert response.status_code == 200 and contract.problems(body, model) == []
    assert not any(value for key, value in body.items() if key != 'community_id')
    refused = world['client'].get(path)
    assert refused.status_code == 401 and refused.get_json() == {'error': 'incorrect_login'}


def test_a_token_is_validated(world):
    response = world['client'].get('/api/v3/user/validate_auth', headers=world['headers'])
    assert response.status_code == 200 and response.get_json() == {'success': True}
    refused = world['client'].get('/api/v3/user/validate_auth', headers={'Authorization': 'Bearer nonsense'})
    assert refused.status_code == 401 and refused.get_json() == {'error': 'incorrect_login'}


@pytest.fixture
def moderated(app, api_baseline, monkeypatch):
    """A community with a moderator, whose headers are the default, a member who wrote a post and a comment (`theirs`),
    and someone to report them (`reporters`).
    """
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    moderator, author = make_user(None, 'lemmymod', local=True), make_user(None, 'lemmymodded', local=True)
    reporter = make_user(None, 'lemmyreporter', local=True)
    community = make_community('lemmymodded')
    db.session.add(CommunityMember(user_id=moderator.id, community_id=community.id, is_moderator=True))
    db.session.add(CommunityMember(user_id=author.id, community_id=community.id))
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    reply = make_post_reply(post, author, body='a comment')
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return {'post': post, 'reply': reply, 'author': author, 'moderator': moderator, 'reporter': reporter,
            'community': community, 'client': app.test_client(), 'headers': _bearer(moderator),
            'theirs': _bearer(author), 'reporters': _bearer(reporter)}


def _moderate(world, path, body, model, headers=None, method='post'):
    """Make a change that must work, check the answer against Lemmy's `model`, and return its JSON."""
    response = getattr(world['client'], method)(path, json=body, headers=headers or world['headers'])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert (found := contract.problems(response.get_json(), model)) == [], found
    return response.get_json()


def _get(world, path, query, model, headers=None):
    """Read something that must be served, check the answer against Lemmy's `model`, and return its JSON."""
    response = world['client'].get(path, query_string=query, headers=headers or world['headers'])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert (found := contract.problems(response.get_json(), model)) == [], found
    return response.get_json()


def test_a_moderator_removes_and_restores_a_post(moderated):
    post = moderated['post']
    removed = _moderate(moderated, '/api/v3/post/remove', {'post_id': post.id, 'removed': True, 'reason': 'Spam'},
                        'PostResponse')
    assert removed['post_view']['post']['removed'] is True and post.deleted is True
    restored = _moderate(moderated, '/api/v3/post/remove', {'post_id': post.id, 'removed': False}, 'PostResponse')
    assert restored['post_view']['post']['removed'] is False and post.deleted is False


def test_a_moderator_removes_a_comment(moderated):
    reply = moderated['reply']
    removed = _moderate(moderated, '/api/v3/comment/remove', {'comment_id': reply.id, 'removed': True},
                        'CommentResponse')
    assert removed['comment_view']['comment']['removed'] is True and reply.deleted is True


def test_a_moderator_locks_and_features_a_post(moderated):
    post = moderated['post']
    locked = _moderate(moderated, '/api/v3/post/lock', {'post_id': post.id, 'locked': True}, 'PostResponse')
    assert locked['post_view']['post']['locked'] is True and post.comments_enabled is False
    featured = _moderate(moderated, '/api/v3/post/feature', {'post_id': post.id, 'featured': True,
                                                             'feature_type': 'Community'}, 'PostResponse')
    assert featured['post_view']['post']['featured_community'] is True and post.sticky is True


@pytest.mark.parametrize('path, body', [('/api/v3/post/remove', {'removed': True}),
                                        ('/api/v3/comment/remove', {'removed': True}),
                                        ('/api/v3/post/lock', {'locked': True}),
                                        ('/api/v3/post/feature', {'featured': True, 'feature_type': 'Community'})])
def test_only_a_moderator_moderates(moderated, path, body):
    key = 'comment_id' if 'comment' in path else 'post_id'
    body = {**body, key: (moderated['reply'] if key == 'comment_id' else moderated['post']).id}
    response = moderated['client'].post(path, json=body, headers=moderated['theirs'])
    assert response.status_code == 400 and moderated['post'].deleted is False and moderated['reply'].deleted is False
    assert moderated['client'].post(path, json=body).status_code == 401


def _report_both(moderated):
    """Report the post and the comment as the reporter."""
    client, headers = moderated['client'], moderated['reporters']
    assert client.post('/api/v3/post/report', json={'post_id': moderated['post'].id, 'reason': 'Spam'},
                       headers=headers).status_code == 200
    assert client.post('/api/v3/comment/report', json={'comment_id': moderated['reply'].id, 'reason': 'Rude'},
                       headers=headers).status_code == 200


def test_a_moderators_report_count_counts_their_communities_reports(moderated):
    _report_both(moderated)
    body = _get(moderated, '/api/v3/user/report_count', {}, 'GetReportCountResponse')
    assert (body['post_reports'], body['comment_reports'], body['private_message_reports']) == (1, 1, 0)
    other = _get(moderated, '/api/v3/user/report_count', {'community_id': moderated['community'].id + 100},
                 'GetReportCountResponse')
    assert (other['community_id'], other['post_reports'], other['comment_reports']) == \
        (moderated['community'].id + 100, 0, 0)
    assert _get(moderated, '/api/v3/user/report_count', {'community_id': 'x'}, 'GetReportCountResponse')[
        'community_id'] is None
    theirs = _get(moderated, '/api/v3/user/report_count', {}, 'GetReportCountResponse', moderated['theirs'])
    assert (theirs['post_reports'], theirs['comment_reports']) == (0, 0)


def test_the_post_report_queue_is_listed_and_resolved(moderated):
    _report_both(moderated)
    listed = _get(moderated, '/api/v3/post/report/list', {'unresolved_only': 'true'}, 'ListPostReportsResponse')
    assert [view['post']['id'] for view in listed['post_reports']] == [moderated['post'].id]
    assert listed['post_reports'][0]['creator']['id'] == moderated['reporter'].id
    report_id = listed['post_reports'][0]['post_report']['id']
    resolved = _moderate(moderated, '/api/v3/post/report/resolve', {'report_id': report_id, 'resolved': True},
                         'PostReportResponse', method='put')
    assert resolved['post_report_view']['post_report']['resolved'] is True
    assert _get(moderated, '/api/v3/post/report/list', {}, 'ListPostReportsResponse')['post_reports'] == []
    refused = moderated['client'].put('/api/v3/post/report/resolve', json={'report_id': report_id, 'resolved': False},
                                      headers=moderated['theirs'])
    assert refused.status_code == 400 and db.session.get(Report, report_id).status == 3


def test_the_comment_report_queue_names_the_reporter_not_the_moderator_reading_it(moderated):
    """The report's creator is who filed it. If the view named the reader instead, a moderator would see every report
    as their own.
    """
    _report_both(moderated)
    listed = _get(moderated, '/api/v3/comment/report/list', {}, 'ListCommentReportsResponse')
    assert [view['comment']['id'] for view in listed['comment_reports']] == [moderated['reply'].id]
    assert listed['comment_reports'][0]['creator']['id'] == moderated['reporter'].id
    alpha = moderated['client'].get('/api/alpha/comment/report/list', headers=moderated['headers']).get_json()
    assert alpha['comment_reports'][0]['creator']['id'] == moderated['reporter'].id
    report_id = listed['comment_reports'][0]['comment_report']['id']
    resolved = _moderate(moderated, '/api/v3/comment/report/resolve', {'report_id': report_id, 'resolved': True},
                         'CommentReportResponse', method='put')
    assert resolved['comment_report_view']['comment_report']['resolved'] is True
    refused = moderated['client'].get('/api/v3/comment/report/list', query_string={
        'community_id': moderated['community'].id}, headers=moderated['theirs'])
    assert refused.status_code == 400


def _a_message(sender, recipient) -> ChatMessage:
    conversation = Conversation(user_id=sender.id)
    conversation.members.extend([sender, recipient])
    db.session.add(conversation)
    db.session.commit()
    message = ChatMessage(sender_id=sender.id, recipient_id=recipient.id, conversation_id=conversation.id,
                          body='hello', body_html='<p>hello</p>')
    db.session.add(message)
    db.session.commit()
    return message


def test_a_message_is_reported_and_an_admin_lists_and_resolves_it(moderated):
    message = _a_message(moderated['author'], moderated['reporter'])
    reported = _moderate(moderated, '/api/v3/private_message/report', {'private_message_id': message.id,
                                                                      'reason': 'Spam'},
                         'PrivateMessageReportResponse', moderated['reporters'])
    assert reported['private_message_report_view']['private_message']['id'] == message.id
    admin = make_admin(make_user(None, 'lemmyreportadmin', local=True))
    listed = _get(moderated, '/api/v3/private_message/report/list', {}, 'ListPrivateMessageReportsResponse',
                  _bearer(admin))
    assert [view['private_message']['id'] for view in listed['private_message_reports']] == [message.id]
    counted = _get(moderated, '/api/v3/user/report_count', {}, 'GetReportCountResponse', _bearer(admin))
    assert counted['private_message_reports'] == 1
    report_id = listed['private_message_reports'][0]['private_message_report']['id']
    resolved = _moderate(moderated, '/api/v3/private_message/report/resolve', {'report_id': report_id,
                                                                              'resolved': True},
                         'PrivateMessageReportResponse', _bearer(admin), method='put')
    assert resolved['private_message_report_view']['private_message_report']['resolved'] is True
    assert moderated['client'].get('/api/v3/private_message/report/list',
                                   headers=moderated['headers']).status_code == 400
    assert moderated['client'].post('/api/v3/private_message/report', json={'private_message_id': message.id},
                                    headers=moderated['reporters']).status_code == 400


def test_a_moderator_lists_the_votes(moderated):
    voter = make_user(None, 'lemmyvoter', local=True)
    db.session.add(PostVote(user_id=voter.id, author_id=moderated['author'].id, post_id=moderated['post'].id,
                            effect=1))
    db.session.add(PostReplyVote(user_id=voter.id, author_id=moderated['author'].id,
                                 post_reply_id=moderated['reply'].id, effect=-1))
    db.session.commit()
    posts = _get(moderated, '/api/v3/post/like/list', {'post_id': moderated['post'].id}, 'ListPostLikesResponse')
    assert [(vote['creator']['id'], vote['score']) for vote in posts['post_likes']] == [(voter.id, 1)]
    comments = _get(moderated, '/api/v3/comment/like/list', {'comment_id': moderated['reply'].id},
                    'ListCommentLikesResponse')
    assert [(vote['creator']['id'], vote['score']) for vote in comments['comment_likes']] == [(voter.id, -1)]
    for path, key in (('/api/v3/post/like/list', 'post_id'), ('/api/v3/comment/like/list', 'comment_id')):
        target = moderated['post'] if key == 'post_id' else moderated['reply']
        refused = moderated['client'].get(path, query_string={key: target.id}, headers=moderated['theirs'])
        assert refused.status_code == 400
        assert moderated['client'].get(path, headers=moderated['headers']).status_code == 400


def test_a_moderator_bans_from_the_community_for_a_time_and_lifts_it(moderated):
    author, community = moderated['author'], moderated['community']
    until = int((datetime.now(timezone.utc) + timedelta(days=3)).timestamp())
    banned = _moderate(moderated, '/api/v3/community/ban_user', {'community_id': community.id,
                                                                 'person_id': author.id, 'ban': True,
                                                                 'reason': 'Rude', 'expires': until},
                       'BanFromCommunityResponse')
    ban = CommunityBan.query.filter_by(user_id=author.id, community_id=community.id).one()
    assert banned['banned'] is True and banned['person_view']['person']['id'] == author.id
    assert ban.reason == 'Rude' and abs(ban.ban_until.timestamp() - until) < 2
    lifted = _moderate(moderated, '/api/v3/community/ban_user', {'community_id': community.id,
                                                                 'person_id': author.id, 'ban': False},
                       'BanFromCommunityResponse')
    assert lifted['banned'] is False and CommunityBan.query.filter_by(user_id=author.id).count() == 0


def test_a_community_ban_without_an_end_is_for_good(moderated):
    _moderate(moderated, '/api/v3/community/ban_user', {'community_id': moderated['community'].id,
                                                        'person_id': moderated['author'].id, 'ban': True},
              'BanFromCommunityResponse')
    assert CommunityBan.query.filter_by(user_id=moderated['author'].id).one().ban_until is None


@pytest.mark.parametrize('body,error', [({'ban': 'yes'}, 'invalid_request'), ({}, 'invalid_request'),
                                        ({'ban': True, 'remove_data': True}, 'not_supported'),
                                        ({'ban': True, 'expires': 'soon'}, 'invalid_unix_time'),
                                        ({'ban': True, 'expires': True}, 'invalid_unix_time'),
                                        ({'ban': True, 'expires': 10 ** 20}, 'invalid_unix_time')])
def test_a_community_ban_lemmy_cannot_mean_is_refused(moderated, body, error):
    body = {'community_id': moderated['community'].id, 'person_id': moderated['author'].id, **body}
    response = moderated['client'].post('/api/v3/community/ban_user', json=body, headers=moderated['headers'])
    assert response.status_code == 400 and response.get_json() == {'error': error}
    assert CommunityBan.query.filter_by(community_id=moderated['community'].id).count() == 0


def test_only_a_moderator_bans_from_a_community(moderated):
    response = moderated['client'].post('/api/v3/community/ban_user', json={
        'community_id': moderated['community'].id, 'person_id': moderated['moderator'].id, 'ban': True},
        headers=moderated['theirs'])
    assert response.status_code == 400
    assert CommunityBan.query.filter_by(community_id=moderated['community'].id).count() == 0


def test_an_admin_bans_and_unbans_from_the_site(moderated):
    admin = make_admin(make_user(None, 'lemmybanadmin', local=True))
    author = moderated['author']
    banned = _moderate(moderated, '/api/v3/user/ban', {'person_id': author.id, 'ban': True, 'reason': 'Spam'},
                       'BanPersonResponse', _bearer(admin))
    assert banned['banned'] is True and db.session.get(User, author.id).banned is True
    listed = _get(moderated, '/api/v3/user/banned', {}, 'BannedPersonsResponse', _bearer(admin))
    assert author.id in [view['person']['id'] for view in listed['banned']]
    unbanned = _moderate(moderated, '/api/v3/user/ban', {'person_id': author.id, 'ban': False},
                         'BanPersonResponse', _bearer(admin))
    assert unbanned['banned'] is False and db.session.get(User, author.id).banned is False


@pytest.mark.parametrize('body,error', [({'ban': None}, 'invalid_request'),
                                        ({'ban': True, 'expires': 4102444800}, 'not_supported')])
def test_a_site_ban_lemmy_cannot_mean_is_refused(moderated, body, error):
    admin = make_admin(make_user(None, 'lemmybanadmin2', local=True))
    response = moderated['client'].post('/api/v3/user/ban', json={'person_id': moderated['author'].id, **body},
                                        headers=_bearer(admin))
    assert response.status_code == 400 and response.get_json() == {'error': error}
    assert moderated['author'].banned is False


def test_only_who_may_ban_bans_and_lists_the_banned(moderated):
    response = moderated['client'].post('/api/v3/user/ban', json={'person_id': moderated['author'].id, 'ban': True},
                                        headers=moderated['headers'])
    assert response.status_code == 400 and moderated['author'].banned is False  # alpha's 403, as Lemmy's 400
    refused = moderated['client'].get('/api/v3/user/banned', headers=moderated['headers'])
    assert refused.status_code == 400 and refused.get_json() == {'error': 'not_an_admin'}
    assert moderated['client'].get('/api/v3/user/banned').status_code == 401


def test_a_domain_holder_lists_the_banned_of_their_domains(moderated):
    holder = make_user(None, 'lemmybanholder', local=True)
    grant_permission(holder, 'administer all users')
    moderated['author'].banned = True
    db.session.commit()
    listed = _get(moderated, '/api/v3/user/banned', {}, 'BannedPersonsResponse', _bearer(holder))
    assert moderated['author'].id in [view['person']['id'] for view in listed['banned']]


def test_the_modlog_is_lemmys_and_leaves_out_an_entry_it_cannot_show(moderated):
    set_setting('public_modlog', True)
    _moderate(moderated, '/api/v3/post/remove', {'post_id': moderated['post'].id, 'removed': True, 'reason': 'Spam'},
              'PostResponse')
    _moderate(moderated, '/api/v3/post/lock', {'post_id': moderated['post'].id, 'locked': True}, 'PostResponse')
    db.session.add(ModLog(user_id=moderated['moderator'].id, type='mod', action='ban_user', public=True,
                          target_user_id=None, reason='gone'))  # a site ban whose person was since deleted
    db.session.commit()
    body = _get(moderated, '/api/v3/modlog', {}, 'GetModlogResponse', {})
    assert [entry['post']['id'] for entry in body['removed_posts']] == [moderated['post'].id]
    assert body['removed_posts'][0]['mod_remove_post']['reason'] == 'Spam'
    assert [entry['post']['id'] for entry in body['locked_posts']] == [moderated['post'].id]
    assert body['banned'] == [] and body['admin_purged_posts'] == [] and body['hidden_communities'] == []
    only = _get(moderated, '/api/v3/modlog', {'type_': 'ModLockPost'}, 'GetModlogResponse', {})
    assert only['removed_posts'] == [] and len(only['locked_posts']) == 1
    assert moderated['client'].get('/api/v3/modlog', query_string={'type_': 'Nonsense'}).status_code == 400
