"""A moderator's and an admin's part of Lemmy 1.0's API: removing, locking and featuring, reports and their one queue,
warnings, vote lists, bans and the modlog. Most requests go through the /api/v3 code and the alpha API's handlers, with
their permission checks; they answer in lemmy-js-client 1.0's type.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import db
from app.lemmy.v4 import moderation
from app.models import AccountWarning, ChatMessage, CommunityBan, CommunityMember, Conversation, ModLog, PostReplyVote, \
    PostVote, Report, User
from app.shared.community import report_community
from app.utils import set_setting
from app.models import utcnow
from tests.factories import grant_permission, make_admin, make_community, make_instance, make_post, make_post_reply, \
    make_user
from tests.lemmy_v4_client import bearer, call, refused


@pytest.fixture
def moderated(lemmy_v4):
    """A community with a moderator, whose headers are the default, a member who wrote a post and a comment (`theirs`),
    and someone to report them (`reporters`).
    """
    moderator, author = make_user(None, 'lemmyfourmod', local=True), make_user(None, 'lemmyfourmodded', local=True)
    reporter = make_user(None, 'lemmyfourreporter', local=True)
    community = make_community('lemmyfourmodded')
    db.session.add(CommunityMember(user_id=moderator.id, community_id=community.id, is_moderator=True))
    db.session.add(CommunityMember(user_id=author.id, community_id=community.id))
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    reply = make_post_reply(post, author, body='a comment')
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return {**lemmy_v4, 'post': post, 'reply': reply, 'author': author, 'moderator': moderator,
            'reporter': reporter, 'community': community, 'headers': bearer(moderator), 'theirs': bearer(author),
            'reporters': bearer(reporter)}


def test_a_moderator_removes_locks_and_features_a_post(moderated):
    post = moderated['post']
    removed = call(moderated, 'post', '/post/remove', {'post_id': post.id, 'removed': True, 'reason': 'Spam'},
                   'PostResponse')
    assert removed['post_view']['post']['removed'] is True and post.deleted is True
    call(moderated, 'post', '/post/remove', {'post_id': post.id, 'removed': False, 'reason': ''}, 'PostResponse')
    locked = call(moderated, 'post', '/post/lock', {'post_id': post.id, 'locked': True, 'reason': 'Heated'},
                  'PostResponse')
    assert locked['post_view']['post']['locked'] is True
    featured = call(moderated, 'post', '/post/feature', {'post_id': post.id, 'featured': True,
                                                        'feature_type': 'community'}, 'PostResponse')
    assert featured['post_view']['post']['featured_community'] is True and post.sticky is True


def test_featuring_on_the_site_is_for_who_may_feature_instance_wide(moderated):
    post = moderated['post']
    assert refused(moderated, 'post', '/post/feature', {'post_id': post.id, 'featured': True,
                                                       'feature_type': 'local'}) == 'unknown'
    admin = make_admin(make_user(None, 'lemmyfourfeature', local=True))
    featured = call(moderated, 'post', '/post/feature', {'post_id': post.id, 'featured': True,
                                                        'feature_type': 'local'}, 'PostResponse',
                    headers=bearer(admin))
    assert featured['post_view']['post']['featured_local'] is True
    assert refused(moderated, 'post', '/post/feature', {'post_id': post.id, 'featured': True,
                                                       'feature_type': 'sideways'}) == 'invalid_request'


def test_a_moderator_removes_a_comment(moderated):
    reply = moderated['reply']
    removed = call(moderated, 'post', '/comment/remove', {'comment_id': reply.id, 'removed': True, 'reason': 'x'},
                   'CommentResponse')
    assert removed['comment_view']['comment']['removed'] is True and reply.deleted is True


@pytest.mark.parametrize('path, key', [('/post/remove', 'post_id'), ('/comment/remove', 'comment_id')])
def test_removing_the_replies_with_it_is_refused(moderated, path, key):
    target = moderated['post'] if key == 'post_id' else moderated['reply']
    assert refused(moderated, 'post', path, {key: target.id, 'removed': True, 'reason': 'x',
                                             'remove_children': True}) == 'not_supported'
    assert target.deleted is False


@pytest.mark.parametrize('path, body', [('/post/remove', {'removed': True}), ('/post/lock', {'locked': True}),
                                        ('/post/feature', {'featured': True, 'feature_type': 'community'})])
def test_only_a_moderator_moderates(moderated, path, body):
    refused(moderated, 'post', path, {**body, 'post_id': moderated['post'].id, 'reason': 'x'},
            headers=moderated['theirs'])
    assert moderated['post'].deleted is False and moderated['post'].sticky is not True


def _report_both(moderated):
    """Report the post and the comment as the reporter, and return both report views."""
    post_report = call(moderated, 'post', '/post/report', {'post_id': moderated['post'].id, 'reason': 'Spam'},
                       'PostReportResponse', headers=moderated['reporters'])
    comment_report = call(moderated, 'post', '/comment/report', {'comment_id': moderated['reply'].id,
                                                                 'reason': 'Rude'},
                          'CommentReportResponse', headers=moderated['reporters'])
    return post_report['post_report_view'], comment_report['comment_report_view']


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


def test_reports_name_the_reporter_and_are_resolved(moderated):
    post_view, comment_view = _report_both(moderated)
    assert post_view['creator']['id'] == moderated['reporter'].id
    assert post_view['post_creator']['id'] == moderated['author'].id
    assert comment_view['comment_creator']['id'] == moderated['author'].id
    resolved = call(moderated, 'put', '/post/report/resolve', {'report_id': post_view['post_report']['id'],
                                                               'resolved': True}, 'PostReportResponse')
    assert resolved['post_report_view']['post_report']['resolved'] is True
    resolved = call(moderated, 'put', '/comment/report/resolve', {'report_id': comment_view['comment_report']['id'],
                                                                  'resolved': True}, 'CommentReportResponse')
    assert resolved['comment_report_view']['comment_report']['resolved'] is True


@pytest.mark.parametrize('path, body', [
    ('/post/report/resolve', {'resolved': True, 'conclusion': 'Done'}),
    ('/comment/report/resolve', {'resolved': True, 'conclusion': 'Done'}),
    ('/private_message/report/resolve', {'resolved': True, 'conclusion': 'Done'})])
def test_a_conclusion_is_refused_rather_than_dropped(moderated, path, body):
    assert refused(moderated, 'put', path, {**body, 'report_id': 1}) == 'not_supported'


@pytest.mark.parametrize('path, key', [('/post/report', 'post_id'), ('/comment/report', 'comment_id')])
def test_a_report_for_the_admins_alone_is_refused(moderated, path, key):
    target = moderated['post'] if key == 'post_id' else moderated['reply']
    assert refused(moderated, 'post', path, {key: target.id, 'reason': 'x', 'violates_instance_rules': True},
                   headers=moderated['reporters']) == 'not_supported'
    assert Report.query.count() == 0


def test_the_one_report_queue(moderated):
    _report_both(moderated)
    message = _a_message(moderated['author'], moderated['reporter'])
    call(moderated, 'post', '/private_message/report', {'private_message_id': message.id, 'reason': 'Spam'},
         'PrivateMessageReportResponse', headers=moderated['reporters'])
    model = 'PagedResponse<ReportCombinedView>'
    listed = call(moderated, 'get', '/report/list', {}, model)
    assert sorted(item['type_'] for item in listed['items']) == ['comment', 'post']  # a message report is for admins
    admin = make_admin(make_user(None, 'lemmyfourreports', local=True))
    everything = call(moderated, 'get', '/report/list', {'unresolved_only': 'true'}, model, headers=bearer(admin))
    assert [item['type_'] for item in everything['items']] == ['private_message', 'comment', 'post']
    oldest = call(moderated, 'get', '/report/list', {'sort': 'old', 'limit': '1'}, model, headers=bearer(admin))
    assert [item['type_'] for item in oldest['items']] == ['post'] and oldest['next_page'] == '2'
    second = call(moderated, 'get', '/report/list', {'sort': 'old', 'limit': '1', 'page_cursor': '2'}, model,
                  headers=bearer(admin))
    assert [item['type_'] for item in second['items']] == ['comment'] and second['prev_page'] == '1'
    for kind, expected in (('posts', ['post']), ('comments', ['comment']), ('private_messages', ['private_message']),
                           ('communities', [])):
        found = call(moderated, 'get', '/report/list', {'type_': kind}, model, headers=bearer(admin))
        assert [item['type_'] for item in found['items']] == expected
    in_post = call(moderated, 'get', '/report/list', {'post_id': moderated['post'].id}, model, headers=bearer(admin))
    assert sorted(item['type_'] for item in in_post['items']) == ['comment', 'post']
    in_community = call(moderated, 'get', '/report/list', {'community_id': moderated['community'].id}, model)
    assert len(in_community['items']) == 2
    assert call(moderated, 'get', '/report/list', {'my_reports_only': 'true'}, model)['items'] == []
    theirs = call(moderated, 'get', '/report/list', {}, model, headers=moderated['theirs'])
    assert theirs['items'] == []
    for query in ({'type_': 'nonsense'}, {'sort': 'sideways'}, {'post_id': 'x'}):
        assert refused(moderated, 'get', '/report/list', query) == 'invalid_request'
    report = Report.query.filter(Report.suspect_post_reply_id.is_(None), Report.suspect_post_id.isnot(None)).one()
    report.status = 3
    db.session.commit()
    unresolved = call(moderated, 'get', '/report/list', {'unresolved_only': 'true'}, model)
    assert [item['type_'] for item in unresolved['items']] == ['comment']
    assert refused(moderated, 'get', '/report/list', headers={}, status=401) == 'incorrect_login'


def test_a_message_report_is_resolved_by_an_admin(moderated):
    message = _a_message(moderated['author'], moderated['reporter'])
    reported = call(moderated, 'post', '/private_message/report', {'private_message_id': message.id,
                                                                   'reason': 'Spam'},
                    'PrivateMessageReportResponse', headers=moderated['reporters'])
    report_id = reported['private_message_report_view']['private_message_report']['id']
    admin = make_admin(make_user(None, 'lemmyfourpmadmin', local=True))
    resolved = call(moderated, 'put', '/private_message/report/resolve', {'report_id': report_id, 'resolved': True},
                    'PrivateMessageReportResponse', headers=bearer(admin))
    view = resolved['private_message_report_view']
    assert view['private_message_report']['resolved'] is True and view['creator']['id'] == moderated['reporter'].id
    assert view['creator_is_admin'] is False


WARNED = {'/post/warn': ('post_id', 'post', 'PostResponse'), '/comment/warn': ('comment_id', 'reply', 'CommentResponse')}


@pytest.mark.parametrize('path', list(WARNED))
def test_a_warning_is_the_admins_account_warning(moderated, path):
    """Lemmy 1.0's warning of an author is PieFed's account warning, which only who administers the account may give: a
    community's moderator may not.
    """
    field, target, model = WARNED[path]
    body = {field: moderated[target].id, 'reason': 'Mind the rules'}
    assert refused(moderated, 'post', path, body) == 'not_an_admin'
    assert AccountWarning.query.count() == 0
    admin = make_admin(make_user(None, 'lemmyfourwarner', local=True))
    answered = call(moderated, 'post', path, body, model, headers=bearer(admin))
    assert answered[f"{'post' if target == 'post' else 'comment'}_view"]['creator']['id'] == moderated['author'].id
    warning = AccountWarning.query.one()
    assert (warning.target_user_id, warning.account_id, warning.action, warning.text) == \
        (moderated['author'].id, admin.id, 'none', 'Mind the rules')
    assert db.session.get(User, moderated['author'].id).unread_notifications >= 1
    assert refused(moderated, 'post', path, {field: moderated[target].id, 'reason': '  '},
                   headers=bearer(admin)) == 'invalid_request'
    assert refused(moderated, 'post', path, {field: 999999, 'reason': 'x'}, headers=bearer(admin),
                   status=404) == 'not_found'
    assert refused(moderated, 'post', path, {'reason': 'x'}, headers=bearer(admin)) == 'invalid_request'
    assert refused(moderated, 'post', path, body, headers={}, status=401) == 'incorrect_login'


@pytest.mark.parametrize('path', list(WARNED))
def test_a_warning_reaches_no_remote_author_and_nothing_unreadable(moderated, path):
    field, target, _model = WARNED[path]
    admin = make_admin(make_user(None, 'lemmyfourwarnremote', local=True))
    author = moderated['author']
    author.instance_id = make_instance('lemmyfourwarn.example').id
    author.ap_id = 'lemmyfourmodded@lemmyfourwarn.example'
    db.session.commit()
    assert refused(moderated, 'post', path, {field: moderated[target].id, 'reason': 'x'},
                   headers=bearer(admin)) == 'not_supported'
    hidden = moderated['post']
    hidden.site_hidden_at = utcnow()
    db.session.commit()
    assert refused(moderated, 'post', path, {field: moderated[target].id, 'reason': 'x'}, headers=bearer(admin),
                   status=404) == 'not_found'
    assert AccountWarning.query.count() == 0


def test_a_community_s_reports_are_listed_to_who_administers_users(moderated):
    report_community(moderated['community'], moderated['reporter'], 'Bad place', '')
    elsewhere = make_community('lemmyfourelsewhere')
    report_community(elsewhere, moderated['reporter'], 'Also bad', '')
    model = 'PagedResponse<ReportCombinedView>'
    admin = make_admin(make_user(None, 'lemmyfourcommunityreports', local=True))
    listed = call(moderated, 'get', '/report/list', {'type_': 'communities'}, model, headers=bearer(admin))
    assert sorted(item['community']['id'] for item in listed['items']) == \
        sorted([moderated['community'].id, elsewhere.id])
    one = call(moderated, 'get', '/report/list', {'type_': 'communities', 'community_id': elsewhere.id,
                                                  'unresolved_only': 'true'}, model, headers=bearer(admin))
    assert [item['community']['id'] for item in one['items']] == [elsewhere.id]
    everything = call(moderated, 'get', '/report/list', {}, model, headers=bearer(admin))
    assert [item['type_'] for item in everything['items']] == ['community', 'community']
    assert call(moderated, 'get', '/report/list', {'type_': 'communities'}, model)['items'] == []
    assert call(moderated, 'get', '/report/list', {'type_': 'communities', 'post_id': moderated['post'].id}, model,
                headers=bearer(admin))['items'] == []


def test_a_moderator_lists_the_votes(moderated):
    voter = make_user(None, 'lemmyfourvoter', local=True)
    db.session.add(PostVote(user_id=voter.id, author_id=moderated['author'].id, post_id=moderated['post'].id,
                            effect=1))
    db.session.add(PostReplyVote(user_id=voter.id, author_id=moderated['author'].id,
                                 post_reply_id=moderated['reply'].id, effect=-1))
    db.session.commit()
    posts = call(moderated, 'get', '/post/like/list', {'post_id': moderated['post'].id}, 'PagedResponse<VoteView>')
    assert [(vote['creator']['id'], vote['is_upvote']) for vote in posts['items']] == [(voter.id, True)]
    comments = call(moderated, 'get', '/comment/like/list', {'comment_id': moderated['reply'].id, 'limit': '5'},
                    'PagedResponse<VoteView>')
    assert [(vote['creator']['id'], vote['is_upvote']) for vote in comments['items']] == [(voter.id, False)]
    assert refused(moderated, 'get', '/post/like/list', {'post_id': moderated['post'].id},
                   headers=moderated['theirs']) == 'unknown'
    assert refused(moderated, 'get', '/comment/like/list', {}) == 'unknown'


def test_a_moderator_bans_from_the_community_for_a_time_and_lifts_it(moderated):
    author, community = moderated['author'], moderated['community']
    until = int((datetime.now(timezone.utc) + timedelta(days=3)).timestamp())
    banned = call(moderated, 'post', '/community/ban_user', {'community_id': community.id, 'person_id': author.id,
                                                            'ban': True, 'reason': 'Rude', 'expires_at': until},
                  'PersonResponse')
    ban = CommunityBan.query.filter_by(user_id=author.id, community_id=community.id).one()
    assert banned['person_view']['person']['id'] == author.id and abs(ban.ban_until.timestamp() - until) < 2
    call(moderated, 'post', '/community/ban_user', {'community_id': community.id, 'person_id': author.id,
                                                   'ban': False, 'reason': ''}, 'PersonResponse')
    assert CommunityBan.query.filter_by(user_id=author.id).count() == 0
    assert refused(moderated, 'post', '/community/ban_user', {
        'community_id': community.id, 'person_id': author.id, 'ban': True, 'reason': 'x',
        'remove_or_restore_data': True}) == 'not_supported'


def test_an_admin_bans_from_the_site_without_an_end(moderated):
    admin = make_admin(make_user(None, 'lemmyfourbanadmin', local=True))
    author = moderated['author']
    banned = call(moderated, 'post', '/admin/ban', {'person_id': author.id, 'ban': True, 'reason': 'Spam'},
                  'PersonResponse', headers=bearer(admin))
    assert banned['person_view']['banned'] is True and db.session.get(User, author.id).banned is True
    call(moderated, 'post', '/admin/ban', {'person_id': author.id, 'ban': False, 'reason': ''}, 'PersonResponse',
         headers=bearer(admin))
    assert db.session.get(User, author.id).banned is False
    assert refused(moderated, 'post', '/admin/ban', {'person_id': author.id, 'ban': True, 'reason': 'x',
                                                    'expires_at': 4102444800}, headers=bearer(admin)) == \
        'not_supported'


def test_the_modlog_is_one_list_of_lemmy_1_s_kinds(moderated):
    set_setting('public_modlog', True)
    post, reply = moderated['post'], moderated['reply']
    call(moderated, 'post', '/post/remove', {'post_id': post.id, 'removed': True, 'reason': 'Spam'}, 'PostResponse')
    call(moderated, 'post', '/post/remove', {'post_id': post.id, 'removed': False, 'reason': ''}, 'PostResponse')
    call(moderated, 'post', '/post/lock', {'post_id': post.id, 'locked': True, 'reason': ''}, 'PostResponse')
    call(moderated, 'post', '/comment/remove', {'comment_id': reply.id, 'removed': True, 'reason': 'Rude'},
         'CommentResponse')
    db.session.add(ModLog(user_id=moderated['moderator'].id, type='mod', action='ban_user', public=True,
                          target_user_id=None, reason='gone'))  # a site ban whose person was since deleted
    db.session.commit()
    model = 'PagedResponse<ModlogView>'
    body = call(moderated, 'get', '/modlog', {}, model, headers={})
    kinds = [(entry['modlog']['kind'], entry['modlog']['is_revert']) for entry in body['items']]
    assert kinds == [('mod_remove_comment', False), ('mod_lock_post', False), ('mod_remove_post', True),
                     ('mod_remove_post', False)]
    comment_entry = body['items'][0]
    assert comment_entry['target_comment']['id'] == reply.id and comment_entry['target_person']['id'] == \
        moderated['author'].id and comment_entry['modlog']['reason'] == 'Rude'
    walked, cursor = [], None  # five entries, one of them left out because its person is gone
    for _ in range(3):
        paged = call(moderated, 'get', '/modlog', {'limit': '2', **({'page_cursor': cursor} if cursor else {})},
                     model, headers={})
        walked.append([(entry['modlog']['kind'], entry['modlog']['is_revert']) for entry in paged['items']])
        cursor = paged.get('next_page')
    assert walked == [kinds[:1], kinds[1:3], kinds[3:]] and cursor is None and 'prev_page' not in paged
    assert refused(moderated, 'get', '/modlog', {'page_cursor': 'x'}, headers={}) == 'couldnt_parse_pagination_token'
    only = call(moderated, 'get', '/modlog', {'type_': 'mod_lock_post', 'post_id': post.id}, model, headers={})
    assert [entry['target_post']['id'] for entry in only['items']] == [post.id]
    assert call(moderated, 'get', '/modlog', {'type_': 'admin_purge_post'}, model, headers={}) == {'items': []}
    assert refused(moderated, 'get', '/modlog', {'type_': 'Nonsense'}, headers={}) == 'invalid_request'
    assert refused(moderated, 'get', '/modlog', {'post_id': 'x'}, headers={}) == 'invalid_request'


def test_a_modlog_comment_the_reader_may_not_see_carries_no_counts(moderated, app):
    with app.test_request_context('/api/v4/modlog'):
        assert moderation._comment_counts({'id': 5, 'user_id': 0})['score'] == 0


def test_each_modlog_kind_alpha_records(moderated):
    set_setting('public_modlog', True)
    admin = make_admin(make_user(None, 'lemmyfourlogadmin', local=True))
    community, author = moderated['community'], moderated['author']
    entries = [('featured_post', {'post_id': moderated['post'].id, 'community_id': community.id}),
               ('delete_community', {'community_id': community.id}),
               ('ban_user', {'target_user_id': author.id, 'community_id': community.id}),
               ('unban_user', {'target_user_id': author.id}),
               ('add_mod', {'target_user_id': author.id, 'community_id': community.id}),
               ('remove_mod', {'target_user_id': author.id})]
    for action, targets in entries:
        db.session.add(ModLog(user_id=admin.id, type='mod', action=action, public=True, reason='r', **targets))
    db.session.commit()
    body = call(moderated, 'get', '/modlog', {}, 'PagedResponse<ModlogView>', headers={})
    kinds = sorted((entry['modlog']['kind'], entry['modlog']['is_revert']) for entry in body['items'])
    assert kinds == [('admin_add', True), ('admin_ban', True), ('admin_remove_community', False),
                     ('mod_add_to_community', False), ('mod_ban_from_community', False),
                     ('mod_feature_post_community', False)]


def test_a_holder_of_moderate_all_communities_sees_every_community_queue(moderated):
    _report_both(moderated)
    staff = make_user(None, 'lemmyfourstaff', local=True)
    grant_permission(staff, 'moderate all communities')
    listed = call(moderated, 'get', '/report/list', {}, 'PagedResponse<ReportCombinedView>', headers=bearer(staff))
    assert len(listed['items']) == 2
