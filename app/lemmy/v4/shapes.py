"""Lemmy 1.0's types (lemmy-js-client 1.0), mostly from /api/alpha's dicts. A v4 type that is a v3 type renamed is made
from v3's shape (app.lemmy.shapes). Lemmy 1.0 leaves out what it has no value for, so answers go through `clean`;
what Lemmy requires and PieFed lacks gets the value that says "not here". The tests check answers against the
client's types (tests/lemmy_v4_contract.py)."""
from flask import request
from sqlalchemy import select

from app.extensions import db
from app.constants import DOWNVOTE_ACCEPT_ALL, DOWNVOTE_ACCEPT_INSTANCE, DOWNVOTE_ACCEPT_MEMBERS, \
    DOWNVOTE_ACCEPT_NONE, DOWNVOTE_ACCEPT_TRUSTED
from app.lemmy import shapes as v3
from app.lemmy.v4 import names
from app.models import Community, Post, ThreadMute, User, hidden_posts
from app.utils import authorise_api_user, can_moderate_at_all

EPOCH = v3.EPOCH  # stands for a time PieFed does not keep
VOTE_SETTINGS = {DOWNVOTE_ACCEPT_ALL: 'all', DOWNVOTE_ACCEPT_INSTANCE: 'local', DOWNVOTE_ACCEPT_MEMBERS: 'subscribed',
                 DOWNVOTE_ACCEPT_TRUSTED: 'subscribed', DOWNVOTE_ACCEPT_NONE: 'disable'}
TAG_COLORS = {'color01': '#dc3545', 'color02': '#fd7e14', 'color03': '#ffc107', 'color04': '#198754',
              'color05': '#20c997', 'color06': '#0dcaf0', 'color07': '#0d6efd', 'color08': '#6610f2',
              'color09': '#d63384', 'color10': '#6c757d'}


def clean(value):
    """`value` with every None in it left out, as Lemmy's server leaves out a field it has no value for."""
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [clean(item) for item in value]
    return value


def viewer_id() -> int | None:
    """Whoever the request's token names, once per request (kept with the request, not the app context, which a test
    may keep across requests); None for none. A shape is made after alpha's handler took the token, so a token here
    is a good one."""
    if 'lemmy_v4.viewer' not in request.environ:
        request.environ['lemmy_v4.viewer'] = authorise_api_user(request.headers.get('Authorization')) \
            if request.headers.get('Authorization') else None
    return request.environ['lemmy_v4.viewer']


def can_mod(community_id: int) -> bool:
    """Whether the viewer may moderate the community (alpha's test for its moderation), once per community."""
    memo = request.environ.setdefault('lemmy_v4.can_mod', {})
    if community_id not in memo:
        viewer, community = viewer_id(), db.session.get(Community, community_id)
        memo[community_id] = bool(viewer and community is not None and
                                  can_moderate_at_all(community, db.session.get(User, viewer)))
    return memo[community_id]


def hidden_post_ids() -> set:
    """The posts the viewer hid, once per request: alpha's post view does not say (its `hidden` is always false)."""
    if 'lemmy_v4.hidden' not in request.environ:
        viewer = viewer_id()
        request.environ['lemmy_v4.hidden'] = set(db.session.execute(
            select(hidden_posts.c.hidden_post_id).where(hidden_posts.c.user_id == viewer)).scalars()) if viewer \
            else set()
    return request.environ['lemmy_v4.hidden']


def muted_post_ids() -> set:
    """The posts whose threads the viewer muted, once per request: PostNotificationsMode `mute`."""
    if 'lemmy_v4.muted' not in request.environ:
        viewer = viewer_id()
        request.environ['lemmy_v4.muted'] = set(db.session.execute(
            select(ThreadMute.post_id).where(ThreadMute.user_id == viewer)).scalars()) if viewer else set()
    return request.environ['lemmy_v4.muted']


def _notifications(alpha: dict) -> str | None:
    """PostNotificationsMode of the viewer for a post, or None for the default."""
    if alpha['post']['id'] in muted_post_ids():
        return 'mute'
    return 'all_comments' if alpha.get('activity_alert') else None


def _since(flag) -> str | None:
    """An action's time, for one taken: PieFed keeps whether, not when, so it is EPOCH."""
    return EPOCH if flag else None


def person(alpha: dict, counts: dict | None = None) -> dict:
    """Person, from alpha's (views.user_view variant 1). Its counts are the viewer's (PersonView's) when given, else
    0."""
    lemmy = v3.person(alpha)
    counts = counts or {}
    return {'id': lemmy['id'], 'name': lemmy['name'], 'display_name': lemmy['display_name'],
            'avatar': lemmy['avatar'], 'published_at': lemmy['published'], 'ap_id': lemmy['actor_id'],
            'bio': lemmy['bio'], 'local': lemmy['local'], 'last_refreshed_at': lemmy['published'],
            'banner': lemmy['banner'], 'deleted': lemmy['deleted'], 'matrix_user_id': lemmy['matrix_user_id'],
            'bot_account': lemmy['bot_account'], 'instance_id': lemmy['instance_id'],
            'post_count': counts.get('post_count') or 0, 'comment_count': counts.get('comment_count') or 0}


def person_view(alpha: dict) -> dict:
    """PersonView, from alpha's (variant 2): the person's note on them is the viewer's own (alpha's user note)."""
    note = alpha['person'].get('note')
    return {'person': person(alpha['person'], alpha['counts']), 'is_admin': bool(alpha['is_admin']),
            'banned': bool(alpha['person']['banned']),
            'person_actions': {'noted_at': EPOCH, 'note': note} if note else None}


def _visibility(community: Community) -> str:
    """CommunityVisibility, from PieFed's two flags."""
    if community.local_only:
        return 'local_only_private' if community.private else 'local_only_public'
    return 'private' if community.private else 'public'


def community(alpha: dict) -> dict:
    """Community, from alpha's (views.community_view variant 1), with its counts, which Lemmy 1.0 carries in every
    Community, read from the community itself (no more than a row the request already has)."""
    lemmy = v3.community(alpha)
    row = db.session.get(Community, lemmy['id'])
    downvotes = VOTE_SETTINGS.get(row.downvote_accept_mode, 'all')

    def count(name: str) -> int:
        return getattr(row, name) or 0
    return {'id': lemmy['id'], 'name': lemmy['name'], 'title': lemmy['title'], 'sidebar': lemmy['description'],
            'removed': lemmy['removed'], 'published_at': lemmy['published'], 'updated_at': lemmy['updated'],
            'deleted': lemmy['deleted'], 'nsfw': lemmy['nsfw'], 'ap_id': lemmy['actor_id'], 'local': lemmy['local'],
            'last_refreshed_at': lemmy['updated'] or lemmy['published'], 'icon': lemmy['icon'],
            'banner': lemmy['banner'], 'posting_restricted_to_mods': lemmy['posting_restricted_to_mods'],
            'instance_id': lemmy['instance_id'], 'visibility': _visibility(row),
            'subscribers': count('total_subscriptions_count') or count('subscriptions_count'),
            'posts': count('post_count'), 'comments': count('post_reply_count'),
            'users_active_day': count('active_daily'), 'users_active_week': count('active_weekly'),
            'users_active_month': count('active_monthly'), 'users_active_half_year': count('active_6monthly'),
            'subscribers_local': count('subscriptions_count'), 'report_count': 0, 'unresolved_report_count': 0,
            'local_removed': False, 'post_upvotes': 'all', 'post_downvotes': downvotes, 'comment_upvotes': 'all',
            'comment_downvotes': downvotes}


def tag(alpha: dict) -> dict:
    """CommunityTag, from alpha's flair (views.flair_view): a colour of Lemmy's ten by its background, color01 for
    another. PieFed keeps no date for a flair."""
    color = next((name for name, background in TAG_COLORS.items()
                  if background == (alpha.get('background_color') or '').lower()), 'color01')
    return {'id': alpha['id'], 'ap_id': alpha.get('ap_id') or '', 'name': alpha['flair_title'],
            'display_name': alpha['flair_title'], 'community_id': alpha['community_id'], 'published_at': EPOCH,
            'deleted': False, 'color': color}


def _community_actions(subscribed: str | None, blocked: bool = False) -> dict | None:
    """CommunityActions for the viewer, from alpha's `subscribed` (Subscribed, Pending, NotSubscribed) and block."""
    following = subscribed in ('Subscribed', 'Pending')
    if not following and not blocked:
        return None
    return {'followed_at': _since(following), 'blocked_at': _since(blocked),
            'follow_state': ('accepted' if subscribed == 'Subscribed' else 'pending') if following else None}


def community_view(alpha: dict) -> dict:
    """CommunityView, from alpha's (variant 2), its tags the community's flair."""
    lemmy = community(alpha['community'])
    return {'community': lemmy, 'community_actions': _community_actions(alpha['subscribed'], bool(alpha['blocked'])),
            'can_mod': can_mod(lemmy['id']), 'tags': [tag(flair) for flair in alpha.get('flair_list', [])]}


def moderator_view(alpha: dict) -> dict:
    """CommunityModeratorView."""
    return {'community': community(alpha['community']), 'moderator': person(alpha['moderator'])}


def instance(alpha: dict) -> dict:
    """Instance, from alpha's."""
    return {'id': alpha['id'], 'domain': alpha['domain'], 'published_at': alpha['published'],
            'updated_at': alpha.get('updated'), 'software': alpha.get('software'), 'version': alpha.get('version')}


def post(alpha: dict) -> dict:
    """Post, from alpha's (views.post_view variant 1), as v3 makes it, with its counts, which Lemmy 1.0
    carries in every Post, read from the post itself; a neutral post's are 0."""
    lemmy = v3.post(alpha)
    # alpha's stand-in for a post the viewer may not see has no author, and its counts must not leak either
    row = db.session.get(Post, lemmy['id']) if alpha.get('user_id') else None
    up, down = (row.up_votes or 0, row.down_votes or 0) if row is not None else (0, 0)
    newest = row.last_active if row is not None and row.reply_count else None
    return {'id': lemmy['id'], 'name': lemmy['name'], 'url': lemmy['url'], 'body': lemmy['body'],
            'creator_id': lemmy['creator_id'], 'community_id': lemmy['community_id'], 'removed': lemmy['removed'],
            'locked': lemmy['locked'], 'published_at': lemmy['published'], 'updated_at': lemmy['updated'],
            'deleted': lemmy['deleted'], 'nsfw': lemmy['nsfw'], 'thumbnail_url': lemmy['thumbnail_url'],
            'ap_id': lemmy['ap_id'], 'local': lemmy['local'], 'language_id': lemmy['language_id'],
            'featured_community': lemmy['featured_community'], 'featured_local': lemmy['featured_local'],
            'alt_text': lemmy['alt_text'],
            'newest_comment_time_at': v3.timestamp(newest) if newest else None,
            'comments': (row.reply_count or 0) if row is not None else 0, 'score': up - down, 'upvotes': up,
            'downvotes': down, 'report_count': 0, 'unresolved_report_count': 0, 'federation_pending': False}


def _post_actions(alpha: dict) -> dict | None:
    """PostActions: what the viewer did with a post, or None for nothing."""
    actions = {'read_at': _since(alpha.get('read')), 'saved_at': _since(alpha.get('saved')),
               'hidden_at': _since(alpha.get('hidden') or alpha['post']['id'] in hidden_post_ids()), 'voted_at': _since(alpha.get('my_vote')),
               'vote_is_upvote': (alpha['my_vote'] > 0) if alpha.get('my_vote') else None,
               'notifications': _notifications(alpha)}
    return actions if any(value is not None for value in actions.values()) else None


def post_view(alpha: dict) -> dict:
    """PostView, from alpha's (variant 2), its tags the post's flair."""
    return {'post': post(alpha['post']), 'creator': person(alpha['creator']), 'community': community(alpha['community']),
            'community_actions': _community_actions(alpha.get('subscribed')), 'post_actions': _post_actions(alpha),
            'creator_is_admin': bool(alpha['creator_is_admin']),
            'tags': [tag(flair) for flair in alpha.get('flair_list', [])],
            'can_mod': bool(alpha.get('can_auth_user_moderate')), 'creator_banned': bool(alpha['creator']['banned']),
            'creator_is_moderator': bool(alpha['creator_is_moderator']),
            'creator_banned_from_community': bool(alpha['creator_banned_from_community'])}


def get_post_response(alpha: dict) -> dict:
    """GetPostResponse, from alpha's (views.post_view variant 3)."""
    return {'post_view': post_view(alpha['post_view']), 'community_view': community_view(alpha['community_view']),
            'cross_posts': [post_view(row) for row in alpha['cross_posts']],
            'moderators': [moderator_view(row) for row in alpha['moderators']]}


def comment(alpha: dict, counts: dict) -> dict:
    """Comment, from alpha's (views.reply_view variant 1) as v3 makes it, a stub's included, with its counts."""
    lemmy = v3.comment(alpha)
    aggregates = v3.comment_aggregates(counts)
    return {'id': lemmy['id'], 'creator_id': lemmy['creator_id'], 'post_id': lemmy['post_id'],
            'content': lemmy['content'], 'removed': lemmy['removed'], 'published_at': lemmy['published'],
            'updated_at': lemmy['updated'], 'deleted': lemmy['deleted'], 'ap_id': lemmy['ap_id'],
            'local': lemmy['local'], 'path': lemmy['path'], 'distinguished': lemmy['distinguished'],
            'language_id': lemmy['language_id'], 'score': aggregates['score'], 'upvotes': aggregates['upvotes'],
            'downvotes': aggregates['downvotes'], 'child_count': aggregates['child_count'], 'report_count': 0,
            'unresolved_report_count': 0, 'federation_pending': False, 'locked': bool(alpha.get('locked'))}


def _comment_actions(alpha: dict) -> dict | None:
    """CommentActions: what the viewer did with a comment, or None for nothing."""
    actions = {'saved_at': _since(alpha.get('saved')), 'voted_at': _since(alpha.get('my_vote')),
               'vote_is_upvote': (alpha['my_vote'] > 0) if alpha.get('my_vote') else None}
    return actions if any(value is not None for value in actions.values()) else None


def comment_view(alpha: dict) -> dict:
    """CommentView, from alpha's (variant 3, or a stub). Its post's tags are not carried by alpha's comment."""
    return {'comment': comment(alpha['comment'], alpha['counts']), 'creator': person(alpha['creator']),
            'post': post(alpha['post']), 'community': community(alpha['community']),
            'community_actions': _community_actions(alpha.get('subscribed')),
            'comment_actions': _comment_actions(alpha),
            'person_actions': {'blocked_at': EPOCH} if alpha.get('creator_blocked') else None,
            'creator_is_admin': bool(alpha['creator_is_admin']), 'tags': [],
            'can_mod': bool(alpha.get('can_auth_user_moderate')), 'creator_banned': bool(alpha['creator']['banned']),
            'creator_is_moderator': bool(alpha['creator_is_moderator']),
            'creator_banned_from_community': bool(alpha['creator_banned_from_community'])}


def comment_slim_view(alpha: dict) -> dict:
    """CommentSlimView: a CommentView without its post and community."""
    view = comment_view(alpha)
    return {key: view[key] for key in ('comment', 'creator', 'comment_actions', 'person_actions', 'creator_is_admin',
                                       'can_mod', 'creator_banned', 'creator_is_moderator',
                                       'creator_banned_from_community')}


def private_message(alpha: dict) -> dict:
    """PrivateMessage, from alpha's."""
    lemmy = v3.private_message(alpha)
    return {'id': lemmy['id'], 'creator_id': lemmy['creator_id'], 'recipient_id': lemmy['recipient_id'],
            'content': lemmy['content'], 'deleted': lemmy['deleted'], 'published_at': lemmy['published'],
            'updated_at': lemmy.get('updated'), 'ap_id': lemmy['ap_id'], 'local': bool(lemmy['local']),
            'removed': False, 'deleted_by_recipient': False}


def private_message_view(alpha: dict) -> dict:
    """PrivateMessageView, from alpha's."""
    return {'private_message': private_message(alpha['private_message']), 'creator': person(alpha['creator']),
            'recipient': person(alpha['recipient'])}


def vote_view(alpha: dict) -> dict:
    """VoteView, from an entry of alpha's post or comment vote list."""
    return {'creator': person(alpha['creator']), 'creator_banned': bool(alpha['creator']['banned']),
            'creator_banned_from_community': bool(alpha['creator_banned_from_community']),
            'is_upvote': alpha['score'] > 0}


def local_user(user) -> dict:
    """LocalUser: v3's settings (v3 shapes.local_user) under Lemmy 1.0's names and enums."""
    lemmy = v3.local_user(user)
    return {'id': lemmy['id'], 'person_id': lemmy['person_id'], 'email': lemmy['email'],
            'show_nsfw': lemmy['show_nsfw'], 'theme': lemmy['theme'],
            'default_post_sort_type': names.STORED_SORTS.get((user.default_sort or 'hot').lower(), 'hot'),
            'default_listing_type': names.STORED_LISTINGS.get((user.default_filter or 'subscribed').lower(),
                                                              'subscribed'),
            'interface_language': lemmy['interface_language'], 'show_avatars': True,
            'send_notifications_to_email': lemmy['send_notifications_to_email'],
            'show_bot_accounts': lemmy['show_bot_accounts'], 'show_read_posts': lemmy['show_read_posts'],
            'email_verified': lemmy['email_verified'], 'accepted_application': True,
            'open_links_in_new_tab': False, 'blur_nsfw': lemmy['blur_nsfw'], 'infinite_scroll_enabled': True,
            'admin': lemmy['admin'], 'post_listing_mode': 'list', 'totp_2fa_enabled': lemmy['totp_2fa_enabled'],
            'animated_images_enabled': True, 'collapse_bot_comments': False,
            'last_donation_notification_at': lemmy['last_donation_notification'], 'private_messages_enabled': True,
            'default_comment_sort_type': names.STORED_COMMENT_SORTS.get(
                (user.default_comment_sort or 'hot').lower(), 'hot'),
            'auto_mark_fetched_posts_as_read': False, 'hide_posts_with_media': False, 'show_score': True,
            'show_upvotes': True, 'show_downvotes': 'show', 'show_upvote_percentage': False,
            'show_person_votes': False, 'default_items_per_page': 20, 'show_media': True,
            'low_bandwidth_mode': 'never'}


def my_user(alpha: dict, user, feeds: list | None = None) -> dict:
    """MyUserInfo, from alpha's (views.user_view variant 6), the person's own settings and the feeds they follow, as
    MultiCommunityViews. PieFed's instance block blocks an instance's communities and persons both, so a
    blocked instance is in both lists."""
    view = alpha['local_user_view']
    instances = [instance(row['instance']) for row in alpha['instance_blocks']]
    return {'local_user_view': {'local_user': local_user(user), 'person': person(view['person'], view['counts']),
                                'banned': bool(view['person']['banned'])},
            'follows': [{'community': community(row['community']), 'follower': person(row['follower'])}
                        for row in alpha['follows']],
            'moderates': [moderator_view(row) for row in alpha['moderates']],
            'multi_community_follows': feeds or [],
            'community_blocks': [community(row['community']) for row in alpha['community_blocks']],
            'instance_communities_blocks': instances, 'instance_persons_blocks': instances,
            'person_blocks': [person(row['target']) for row in alpha['person_blocks']],
            'keyword_blocks': [], 'discussion_languages': []}
