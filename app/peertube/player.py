"""PeerTube's player settings: a player theme for a video and for a channel. PieFed's player has one look, so a video's
theme is always its channel's and a channel's the instance's; an owner or a channel's moderator may set what already
holds (`channel-default`, `instance-default`), and any other theme PeerTube names is refused, not taken and dropped.
Reading them is app.peertube.absent's."""
from flask import g, jsonify, request

from app.peertube import bp
from app.peertube.actors import find_community
from app.peertube.auth import signed_in
from app.peertube.entities import find_video, not_found, problem
from app.utils import can_moderate

VIDEO_THEMES = ('channel-default', 'instance-default', 'galaxy', 'lucide')   # PeerTube's PlayerThemeVideoSetting
CHANNEL_THEMES = ('instance-default', 'galaxy', 'lucide')   # PeerTube's PlayerThemeChannelSetting
VIDEO_THEME, CHANNEL_THEME = 'channel-default', 'instance-default'


def _theme(choices: tuple, kept: str):
    """The answer to a request to set a theme: `kept` when it asks for that, else a 400."""
    body = request.get_json(silent=True)
    theme = body.get('theme') if isinstance(body, dict) else None
    if theme not in choices:
        return problem(400, 'invalid_request', f"theme is one of {', '.join(choices)}")
    if theme != kept:
        return problem(400, 'invalid_request', f'theme: the player here has one look, so only {kept} is kept')
    return jsonify({'theme': kept})


@bp.route('/api/v1/player-settings/videos/<video_id>', methods=['PUT'])
@signed_in('write')
def update_video_player_settings(video_id):
    """A video's player theme, for its author."""
    post = find_video(video_id)
    if post is None:
        return not_found()
    if post.user_id != g.oauth_user.id:
        return problem(403, 'forbidden', "Only the owner of a video can change its player settings")
    return _theme(VIDEO_THEMES, VIDEO_THEME)


@bp.route('/api/v1/player-settings/video-channels/<handle>', methods=['PUT'])
@signed_in('write')
def update_channel_player_settings(handle):
    """A channel's player theme, for its moderators."""
    community = find_community(handle)
    if community is None:
        return not_found()
    if not can_moderate(community, g.oauth_user):
        return problem(403, 'forbidden', "Only the channel's moderators can change its player settings")
    return _theme(CHANNEL_THEMES, CHANNEL_THEME)
