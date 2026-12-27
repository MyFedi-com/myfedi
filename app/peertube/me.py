"""The signed-in person's own account in PeerTube's API: read and changed (users/me), deleted, its two-factor login, its
notification settings and the quota used. A setting PieFed has not got is answered with a fixed value, the welcome and
setup prompts as already seen."""
import hashlib

from flask import g, jsonify, request
from sqlalchemy import and_, desc, or_
from werkzeug.exceptions import HTTPException

from app.extensions import db
from app.constants import COMMUNITY_KIND_VIDEO_CHANNEL
from app.models import Community, CommunityMember, User
from app.oauth_server import tokens
from app.peertube import bp, entities
from app.peertube.auth import problem, signed_in
from app.peertube.videos import UNLIMITED, listable_communities
from app.shared.media import can_upload_media
from app.user.profile_text import set_profile_text
import app.shared.account as shared_account

PASSWORD_REFUSALS = {'incorrect_login': 'The current password is not right',
                     'invalid_password': 'The new password must be 8 to 129 characters long',
                     'missing_totp_token': 'A two-factor code is needed (x-peertube-otp or otpToken)',
                     'incorrect_totp_token': 'That code is not right',
                     'missing_totp_secret': 'No two-factor request is waiting',
                     'totp_already_enabled': 'Two-factor authentication is already on',
                     'couldnt_update_user': 'The first account cannot be deleted'}
# Refusals that mean the request was not re-authenticated: a 403
REAUTHENTICATION_REFUSALS = ('incorrect_login', 'missing_totp_token', 'incorrect_totp_token')

MAX_DISPLAY_NAME, MAX_DESCRIPTION = 120, 5000
NSFW_POLICIES = {0: 'display', 1: 'do_not_list'}   # PieFed's hide_nsfw; its blur and fade are PeerTube's blur
# The events PieFed makes a notification of, then those it never does
NOTIFIED_EVENTS = ('newCommentOnMyVideo', 'commentMention', 'newFollow', 'abuseAsModerator',
                   'videoAutoBlacklistAsModerator', 'newUserRegistration')
SILENT_EVENTS = ('newVideoFromSubscription', 'blacklistOnMyVideo', 'myVideoPublished', 'myVideoImportFinished',
                 'newInstanceFollower', 'autoInstanceFollowing', 'abuseStateChange', 'abuseNewMessage',
                 'newPeerTubeVersion', 'newPluginVersion', 'myVideoStudioEditionFinished',
                 'myVideoTranscriptionGenerated')
WEB, EMAIL = 1, 2


def notification_settings(user: User) -> dict:
    """PeerTube's notification settings from PieFed's: a kind PieFed notifies of is on, and emailed when the person's
    unread digest is on, the one switch there is; the rest are off."""
    notified = WEB | (EMAIL if user.email_unread else 0)
    return {**dict.fromkeys(NOTIFIED_EVENTS, notified), **dict.fromkeys(SILENT_EVENTS, 0)}

def owned_channels(user: User) -> list[Community]:
    """The person's channels in PeerTube's terms: the communities they own, and the video communities they may upload
    to as a moderator (app.shared.media.can_upload_media), so the app offers each one an upload goes to."""
    mine = db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id).filter(
        CommunityMember.user_id == user.id, CommunityMember.is_banned == False,
        or_(CommunityMember.is_owner == True,
            and_(CommunityMember.is_moderator == True, Community.kind == COMMUNITY_KIND_VIDEO_CHANNEL))) \
        .order_by(desc(Community.total_subscriptions_count), Community.id).limit(1000)
    return [community for community in listable_communities(mine)
            if community.is_owner(user) or can_upload_media(user, community)]


def _role(user: User) -> dict:
    """PeerTube's role: Administrator for an admin, else User."""
    return {'id': 0, 'label': 'Administrator'} if user.is_admin() else {'id': 2, 'label': 'User'}


def me(user: User, with_email: bool) -> dict:
    """`with_email` only for a token from this domain's PeerTube local client, which the person gave their password to:
    another app's token reads users/me too but was never trusted with the address."""
    when = entities.timestamp(user.created or entities.EPOCH)
    return {
        'id': user.id, 'username': user.user_name, 'email': (user.email or '') if with_email else '',
        'emailVerified': True,
        'pendingEmail': None, 'createdAt': when, 'lastLoginDate': entities.timestamp(user.last_seen or user.created
                                                                                     or entities.EPOCH),
        'account': entities.account(user), 'role': _role(user), 'blocked': False, 'blockedReason': None,
        'nsfwPolicy': NSFW_POLICIES.get(user.hide_nsfw, 'blur'), 'p2pEnabled': False, 'videosHistoryEnabled': True,
        'autoPlayVideo': True, 'autoPlayNextVideo': True, 'autoPlayNextVideoPlaylist': True, 'videoLanguages': None,
        'theme': 'instance-default', 'noInstanceConfigWarningModal': True, 'noAccountSetupWarningModal': True,
        'noWelcomeModal': True, 'videoQuota': UNLIMITED, 'videoQuotaDaily': UNLIMITED,
        'videoChannels': [entities.channel(community) for community in owned_channels(user)],
        'notificationSettings': notification_settings(user),
        'pluginAuth': None, 'twoFactorEnabled': bool(user.totp_secrets.count()),
    }


@bp.route('/api/v1/users/me')
@signed_in()
def get_me():
    """The person as the app sees them, with their address only for PeerTube's own local client."""
    return jsonify(me(g.oauth_user, g.oauth_token.app.client_id == tokens.local_client_id()))


def _text(fields: dict, name: str, limit: int) -> str | None:
    """`fields[name]` trimmed, None when absent; ValueError when it is not text within `limit`."""
    value = fields.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(name)
    return value.strip()


@bp.route('/api/v1/users/me', methods=['PUT'])
@signed_in('write')
def update_me():
    """The display name and description change; PeerTube's player and modal settings, which PieFed has not got, are
    taken and left as they are, as PeerTube leaves a field it does not know. A new password needs the current one, and
    the two-factor code when that is on."""
    fields = _fields()
    try:
        display_name = _text(fields, 'displayName', MAX_DISPLAY_NAME)
        description = _text(fields, 'description', MAX_DESCRIPTION)
    except ValueError as invalid:
        return problem(400, 'invalid_request', f'{invalid} is too long or not text')
    if 'password' in fields:
        try:
            shared_account.change_password(g.oauth_user, fields.get('currentPassword'), fields.get('password'),
                                           code=_otp(fields))
        except Exception as refused:
            return _refusal(refused)
    if display_name is not None or description is not None:
        set_profile_text(g.oauth_user, display_name, description)
    return '', 204


@bp.route('/api/v1/users/me', methods=['DELETE'])
@signed_in('write')
def delete_me():
    """The person's own account deleted, as its settings page deletes it (app.shared.account.delete_account), only by a
    request that re-authenticates: `currentPassword` and, with two-factor login on, its code (`x-peertube-otp` or
    `otpToken`). PeerTube's own form sends no password, so it is refused (403) and the account stays; the first account
    is never deleted."""
    fields = _fields()
    try:
        shared_account.delete_account(g.oauth_user, fields.get('currentPassword'), _otp(fields))
    except Exception as refused:
        return _refusal(refused)
    return '', 204


def _otp(fields: dict):
    """The second factor's code: PeerTube's own header for it (its login's `x-peertube-otp`), or `otpToken`."""
    return request.headers.get('x-peertube-otp') or fields.get('otpToken')


def _refusal(refused: Exception):
    """A refusal in PeerTube's problem shape: 403 when the request was not re-authenticated, 400 otherwise. A rate
    limit's 429 is raised again as itself."""
    if isinstance(refused, HTTPException):
        raise refused
    reason = str(refused)
    status, code = (403, 'forbidden') if reason in REAUTHENTICATION_REFUSALS + ('couldnt_update_user',) \
        else (400, 'invalid_request')
    return problem(status, code, PASSWORD_REFUSALS.get(reason, reason))


def _own(user_id: int):
    """Two-factor login is set up for oneself alone, by any app the request re-authenticates."""
    if user_id != g.oauth_user.id:
        return problem(403, 'forbidden', 'You can only change your own account')
    return None


def _request_token(secret: str) -> str:
    """What names a pending secret to its confirmation: a digest of it, sent to the one who was given the secret."""
    return hashlib.sha256(secret.encode()).hexdigest()[:32]


@bp.route('/api/v1/users/<int:user_id>/two-factor/request', methods=['POST'])
@signed_in('write')
def two_factor_request(user_id):
    """A new secret, after the current password (PeerTube's rule; app.shared.account keeps it until a code)."""
    refusal = _own(user_id)
    if refusal:
        return refusal
    fields = _fields()
    try:
        secret, uri = shared_account.totp_begin(g.oauth_user, fields.get('currentPassword'))
    except Exception as refused:
        return _refusal(refused)
    return jsonify({'otpRequest': {'requestToken': _request_token(secret), 'secret': secret, 'uri': uri}})


@bp.route('/api/v1/users/<int:user_id>/two-factor/confirm-request', methods=['POST'])
@signed_in('write')
def two_factor_confirm(user_id):
    """Two-factor login on, by a code from the secret just requested, which `requestToken` names."""
    refusal = _own(user_id)
    if refusal:
        return refusal
    fields = _fields()
    pending = shared_account.totp_pending(g.oauth_user)
    if pending is None or fields.get('requestToken') != _request_token(pending):
        return problem(400, 'invalid_request', 'No two-factor request of that token is waiting')
    try:
        shared_account.totp_enable(g.oauth_user, fields.get('otpToken'))
    except HTTPException:
        raise
    except Exception as refused:
        return problem(400, 'invalid_request', PASSWORD_REFUSALS.get(str(refused), str(refused)))
    return '', 204


@bp.route('/api/v1/users/<int:user_id>/two-factor/disable', methods=['POST'])
@signed_in('write')
def two_factor_disable(user_id):
    """Two-factor login off, after the current password (PeerTube's rule) and a code from the person's own secret
    (`x-peertube-otp` or `otpToken`, which PeerTube's form does not send: stricter, so a stolen password alone cannot
    take it away)."""
    refusal = _own(user_id)
    if refusal:
        return refusal
    try:
        fields = _fields()
        shared_account.totp_disable(g.oauth_user, fields.get('currentPassword'), _otp(fields))
    except Exception as refused:
        return _refusal(refused)
    return '', 204


def _fields() -> dict:
    """The request's JSON object, or its form when it sent none."""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else request.form.to_dict()


@bp.route('/api/v1/users/me/notification-settings')
@signed_in()
def get_notification_settings():
    """The settings as `users/me` reports them (PeerTube has only the PUT; this answers what it would set)."""
    return jsonify(notification_settings(g.oauth_user))


def _bitmask(value) -> int | None:
    """A setting's value as its bits, or None when it is not one."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= WEB | EMAIL else None


@bp.route('/api/v1/users/me/notification-settings', methods=['PUT'])
@signed_in('write')
def update_notification_settings():
    """Only what a switch changes: the email bit of the notified events, all together, sets `email_unread`. Anything
    else is refused, and nothing changes."""
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        fields = body
    elif not request.is_json:
        fields = {name: int(value) if value.isdigit() else value for name, value in request.form.to_dict().items()}
    else:
        fields = None
    if fields is None:
        return problem(400, 'invalid_request', 'The settings are an object of the events and their values')
    asked = {name: fields[name] for name in NOTIFIED_EVENTS + SILENT_EVENTS if name in fields}
    if any(_bitmask(value) is None for value in asked.values()):
        return problem(400, 'invalid_request', 'Each setting is 0 to 3 (1: the web, 2: email)')
    current = notification_settings(g.oauth_user)
    emails = set()
    for name, value in ((name, _bitmask(value)) for name, value in asked.items()):
        if value & WEB != current[name] & WEB:
            return problem(422, 'unprocessable_entity', f'{name}: PieFed has no switch for whether this notifies')
        if not value & WEB and value & EMAIL:
            return problem(422, 'unprocessable_entity', f'{name}: PieFed makes no such notification to email')
        if value & WEB:
            emails.add(bool(value & EMAIL))
    if len(emails) > 1:
        return problem(422, 'unprocessable_entity', 'Every notification is emailed or none is: one switch, the unread '
                                                    'digest, decides it for all of them')
    if emails:
        g.oauth_user.email_unread = emails.pop()
        db.session.commit()
    return '', 204


@bp.route('/api/v1/users/me/video-quota-used')
@signed_in()
def video_quota_used():
    """PieFed meters no uploads (the quota is UNLIMITED), so nothing of it is used."""
    return jsonify({'videoQuotaUsed': 0, 'videoQuotaUsedDaily': 0})
