"""A person's channels from PeerTube's app. A channel is a community, made as a video community and edited through the
alpha API's code with its rules, and deleted through the shared delete (by its owner, or a holder of 'administer all
communities').

Its collaborators are its moderators other than its owner, read-only: moderators are appointed on the web. Its followers
are its members, listed only to those who may moderate it.
"""
from flask import g, jsonify, request
from sqlalchemy import desc

from app.extensions import db, limiter
from app.api.alpha.routes import COMMUNITY_LIMIT, COMMUNITY_SCOPE, UPLOAD_LIMIT, UPLOAD_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.utils.community import post_community, put_community
from app.api.alpha.utils.upload import post_upload_image
from app.constants import COMMUNITY_KIND_VIDEO_CHANNEL, SRC_API
from app.local_only import without_hidden_here, without_switched_off
from app.models import Community, CommunityMember, User
from app.peertube import bp, entities
from app.peertube.actors import find_community
from app.peertube.auth import failure, signed_in
from app.peertube.entities import not_found, problem
from app.shared import community as shared_community
from app.utils import Authorised, can_moderate

MAX_DISPLAY_NAME, MAX_DESCRIPTION = 120, 1000   # PeerTube's own limits
IMAGES = {'avatar': ('icon_url', 'avatarfile', 'avatars'), 'banner': ('banner_url', 'bannerfile', 'banners')}
ACCEPTED = {'id': 2, 'label': 'Accepted'}


def _fields() -> dict:
    """The request's JSON object, or its form when it sent none."""
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else request.form.to_dict()


def _text(fields: dict, name: str, limit: int) -> str | None:
    """`fields[name]` when it is text within `limit`; None when absent; ValueError otherwise."""
    value = fields.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(name)
    return value


@bp.route('/api/v1/video-channels')
@signed_in(optional=True)
def list_channels():
    """Every channel this request's reader may open here, the most followed first (`-createdAt` newest first)."""
    query = Community.query.filter(Community.banned == False, Community.private == False)
    query = without_switched_off(without_hidden_here(query, Community, entities.viewer() is not None), Community)
    order = (desc(Community.created_at),) if request.args.get('sort') == '-createdAt' else \
        (desc(Community.total_subscriptions_count),)
    return entities.paged(query.order_by(*order, Community.id), entities.channel)


@bp.route('/api/v1/video-channels', methods=['POST'])
@signed_in('write')
def create_channel():
    """Make a video community, under the alpha API's rules and shared rate limit."""
    fields = _fields()
    try:
        name = _text(fields, 'name', 50)
        title = _text(fields, 'displayName', MAX_DISPLAY_NAME)
        description = _text(fields, 'description', MAX_DESCRIPTION) or ''
    except ValueError as invalid:
        return problem(400, 'invalid_request', f'{invalid} is too long or not text')
    if not name or not title:
        return problem(400, 'invalid_request', 'name and displayName are required')
    with limiter.shared_limit(COMMUNITY_LIMIT, scope=COMMUNITY_SCOPE, exempt_when=is_trusted_request):
        try:
            made = post_community(Authorised(g.oauth_user), {'name': name, 'title': title, 'description': description,
                                                             'kind': COMMUNITY_KIND_VIDEO_CHANNEL})
        except Exception as error:
            return failure(error)
    return jsonify({'videoChannel': {'id': made['community_view']['community']['id']}})


def _moderated(handle: str):
    """The channel `handle` names and the person may edit, or the refusal."""
    community = find_community(handle)
    if community is None:
        return None, not_found()
    if not can_moderate(community, g.oauth_user):
        return None, problem(403, 'forbidden', "Only the channel's moderators can change it")
    return community, None


def _edit(community: Community, data: dict):
    """Edit the community through the alpha API's code; None, or the refusal's answer."""
    try:
        put_community(Authorised(g.oauth_user), {'community_id': community.id, **data})
    except Exception as error:
        return failure(error)
    return None


@bp.route('/api/v1/video-channels/<handle>', methods=['PUT'])
@signed_in('write')
def update_channel(handle):
    """The title and description; `support` and the sync settings are taken and not kept, as PieFed has none."""
    community, refusal = _moderated(handle)
    if refusal is not None:
        return refusal
    fields = _fields()
    try:
        data = {key: value for key, value in (('title', _text(fields, 'displayName', MAX_DISPLAY_NAME)),
                                              ('description', _text(fields, 'description', MAX_DESCRIPTION)))
                if value is not None}
    except ValueError as invalid:
        return problem(400, 'invalid_request', f'{invalid} is too long or not text')
    if 'title' in data and not data['title'].strip():
        return problem(400, 'invalid_request', 'displayName may not be empty')
    return _edit(community, data) or ('', 204)


@bp.route('/api/v1/video-channels/<handle>', methods=['DELETE'])
@signed_in('write')
def delete_channel(handle):
    """Delete the community through the shared delete, which only its owner may do."""
    community = find_community(handle)
    if community is None:
        return not_found()
    try:
        shared_community.delete_community(community.id, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        if str(error) == 'incorrect_login':
            return problem(403, 'forbidden', 'Only the owner of a channel can delete it')
        return failure(error)
    return '', 204


@bp.route('/api/v1/video-channels/<handle>/<any(avatar, banner):image>/pick', methods=['POST'])
@signed_in('write')
def pick_channel_image(handle, image):
    """Set the avatar or banner from an upload, under the alpha API's upload limit."""
    column, field, answer = IMAGES[image]
    community, refusal = _moderated(handle)
    if refusal is not None:
        return refusal
    upload = request.files.get(field)
    if upload is None or not upload.filename:
        return problem(400, 'invalid_request', f'{field} is required')
    with limiter.shared_limit(UPLOAD_LIMIT, scope=UPLOAD_SCOPE, exempt_when=is_trusted_request):
        try:
            url = post_upload_image(Authorised(g.oauth_user), upload)['url']
        except Exception as error:
            return failure(error)
    refused = _edit(community, {column: url})
    if refused is not None:
        return refused
    db.session.refresh(community)
    url = community.icon_image() if image == 'avatar' else community.header_image()
    return jsonify({answer: entities.images(url, community.created_at)})


@bp.route('/api/v1/video-channels/<handle>/<any(avatar, banner):image>', methods=['DELETE'])
@signed_in('write')
def delete_channel_image(handle, image):
    """Remove the avatar or banner."""
    community, refusal = _moderated(handle)
    if refusal is not None:
        return refusal
    return _edit(community, {IMAGES[image][0]: None}) or ('', 204)


def _collaborator(member: CommunityMember) -> dict:
    """A moderator as PeerTube's accepted collaborator."""
    person = db.session.get(User, member.user_id)
    when = entities.timestamp(member.created_at or entities.EPOCH)
    return {'id': person.id, 'account': entities.account(person), 'state': ACCEPTED, 'createdAt': when,
            'updatedAt': when}


@bp.route('/api/v1/video-channels/<handle>/collaborators')
@signed_in(optional=True)
def channel_collaborators(handle):
    """The moderators other than the owner, as the community's page lists its moderators."""
    community = find_community(handle)
    if community is None:
        return not_found()
    query = CommunityMember.query.join(User, User.id == CommunityMember.user_id).filter(
        CommunityMember.community_id == community.id, CommunityMember.is_moderator == True,
        CommunityMember.is_owner == False, CommunityMember.is_banned == False, User.deleted == False,
        User.banned == False)
    query = without_hidden_here(query, User, entities.viewer() is not None)
    return entities.paged(query.order_by(CommunityMember.created_at, CommunityMember.user_id), _collaborator)


@bp.route('/api/v1/video-channels/<handle>/collaborators/invite', methods=['POST'])
@signed_in('write')
def invite_collaborator(handle):
    """Always refused: moderators are appointed on the web."""
    community, refusal = _moderated(handle)
    return refusal or problem(403, 'forbidden', "A channel's moderators are appointed on the web here")


@bp.route('/api/v1/video-channels/<handle>/collaborators/<int:collaborator_id>/<any(accept, reject):answer>',
          methods=['POST'])
@signed_in('write')
def answer_collaboration(handle, collaborator_id, answer):
    """Always 404: no invitation is ever pending."""
    return not_found()


@bp.route('/api/v1/video-channels/<handle>/collaborators/<int:collaborator_id>', methods=['DELETE'])
@signed_in('write')
def remove_collaborator(handle, collaborator_id):
    """Always refused: moderators are removed on the web."""
    community, refusal = _moderated(handle)
    return refusal or problem(403, 'forbidden', "A channel's moderators are removed on the web here")


@bp.route('/api/v1/video-channels/<handle>/activities')
@signed_in()
def channel_activities(handle):
    """PeerTube's log of who did what in a channel: PieFed keeps a moderation log, not this one."""
    community, refusal = _moderated(handle)
    return refusal or entities.empty()


def _follow(member: CommunityMember) -> dict:
    """A membership as PeerTube's follow of the channel."""
    person = db.session.get(User, member.user_id)
    community = db.session.get(Community, member.community_id)
    when = entities.timestamp(member.created_at or entities.EPOCH)
    return {'id': member.user_id, 'follower': entities.account(person), 'following': entities.channel(community),
            'score': 1000, 'state': 'accepted', 'createdAt': when, 'updatedAt': when}


@bp.route('/api/v1/video-channels/<handle>/followers')
@signed_in()
def channel_followers(handle):
    """The members, to the channel's moderators alone, as the web's subscribers page; newest first."""
    community, refusal = _moderated(handle)
    if refusal is not None:
        return refusal
    query = CommunityMember.query.join(User, User.id == CommunityMember.user_id).filter(
        CommunityMember.community_id == community.id, CommunityMember.is_banned == False, User.deleted == False)
    query = without_hidden_here(query, User, True)
    order = CommunityMember.created_at if request.args.get('sort') == 'createdAt' else desc(CommunityMember.created_at)
    return entities.paged(query.order_by(order, CommunityMember.user_id), _follow)
