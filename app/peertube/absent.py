"""Every PeerTube operation PieFed has no form of, answered as PeerTube answers for nothing there (spec
2026-11-30-peertube-pixelfed-completion §3.4, O4, O5): an empty list where none is true, 404 for an id of something
never kept, 403 with the reason for a write PieFed cannot do or a feature that is off, and PeerTube's remaining
administration refused to everyone. The two writes accepted are ones whose end state already holds.

Each route asks for the token PeerTube's does: a read of the instance takes one optionally (so a private domain still
asks first), a person's or an admin's needs one, and a runner's or a client log's none.
"""
import re

from flask import jsonify, request

from app.peertube import bp, entities
from app.peertube.actors import find_community, find_person
from app.peertube.auth import signed_in
from app.peertube.entities import find_video, not_found, problem

ADMIN, REFUSED, MISSING, EMPTY, ACCEPTED = 'admin', 'refused', 'missing', 'empty', 'accepted'
OPEN, OPTIONAL, PERSON = 'open', 'optional', 'person'   # who may ask: anyone, anyone (a token read if sent), a token
ADMINISTERED = 'PieFed is administered on its web pages, not through this API'
WEB = 'This is done on the web here'
LIVE = 'Live is not enabled on this instance'
IMPORTS = 'Video imports are not enabled on this instance'
SYNCS = 'Channel synchronisation is not enabled on this instance'
CAPTIONS = 'Captions are not kept on this instance'
FILES = 'Replacing a video file is not enabled on this instance'
STUDIO = 'Video studio is not enabled on this instance'
PASSWORDS = 'Password-protected videos are not offered on this instance'
PLAYLISTS = 'Playlists are not kept on this instance'
RUNNERS = 'Remote runners are not used by this instance'
WORDS = "Watched words and automatic tags are the server's alone here, kept by its admins"
LANGUAGE = 'The interface language is a setting on the web here'

# path, methods, answer, who may ask, the refusal's reason (or the empty answer's body), what the path names
TABLE = [
    # the instance's administration
    ('/api/v1/config/custom', ['PUT', 'DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/config/instance-banner/pick', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/config/instance-banner', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/config/instance-avatar/pick', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/config/instance-avatar', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/config/instance-logo/<_kind>/pick', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/config/instance-logo/<_kind>', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/custom-pages/homepage/instance', ['PUT'], ADMIN, PERSON, None, None),
    ('/api/v1/jobs/pause', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/jobs/resume', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/jobs/<_kind>/<_ref>/cancel', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/server/followers/<_ref>', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/server/followers/<_ref>/<any(accept, reject):_kind>', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/server/following', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/server/following/<_ref>', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/videos/<video_id>/<any(hls, "web-videos"):_kind>', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/videos/<video_id>/transcoding', ['POST'], ADMIN, PERSON, None, None),
    # servers: app.peertube.admin, as the federation page's blocklist
    ('/api/v1/server/redundancy/<_ref>', ['PUT'], ADMIN, PERSON, None, None),
    ('/api/v1/server/redundancy/videos', ['GET', 'POST'], ADMIN, PERSON, None, None),
    ('/api/v1/server/redundancy/videos/<_ref>', ['DELETE'], ADMIN, PERSON, None, None),
    ('/api/v1/server/debug', ['GET'], ADMIN, PERSON, None, None),
    ('/api/v1/server/debug/run-command', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/plugins/<any(install, update, uninstall):_kind>', ['POST'], ADMIN, PERSON, None, None),
    ('/api/v1/plugins/<_ref>/settings', ['PUT'], ADMIN, PERSON, None, None),
    ('/api/v1/watched-words/server/<any(subscriptions):_kind>', ['GET', 'POST'], ADMIN, PERSON, None, None),
    ('/api/v1/watched-words/server/subscriptions/<_ref>', ['DELETE'], ADMIN, PERSON, None, None),
    # writes PieFed cannot do, or does on the web alone (O5), and features its config says are off
    ('/api/v1/users/<int:user_id>/reset-password', ['POST'], REFUSED, OPEN,
     'Reset the password from the emailed link', None),
    ('/api/v1/users/<int:user_id>/imports/import-resumable', ['POST', 'PUT', 'DELETE'], REFUSED, PERSON,
     'Account imports are not offered through this API', None),
    ('/api/v1/users/<int:user_id>/exports/request', ['POST'], REFUSED, PERSON,
     "An account's data is exported from its settings on the web", None),
    ('/api/v1/videos/<video_id>/give-ownership', ['POST'], REFUSED, PERSON, "A video's author cannot be changed",
     None),
    ('/api/v1/video-channels/<handle>/give-ownership', ['POST'], REFUSED, PERSON,
     "A channel's owner is changed on the web here", None),
    ('/api/v1/videos/<video_id>/studio/edit', ['POST'], REFUSED, PERSON, STUDIO, None),
    ('/api/v1/videos/imports', ['POST'], REFUSED, PERSON, IMPORTS, None),
    ('/api/v1/videos/live', ['POST'], REFUSED, PERSON, LIVE, None),
    ('/api/v1/videos/<video_id>/source/file', ['DELETE'], REFUSED, PERSON, FILES, None),
    ('/api/v1/videos/<video_id>/source/replace-resumable', ['POST', 'PUT', 'DELETE'], REFUSED, PERSON, FILES, None),
    ('/api/v1/videos/<video_id>/captions/generate', ['POST'], REFUSED, PERSON, CAPTIONS, None),
    ('/api/v1/videos/<video_id>/captions/<_kind>', ['PUT', 'DELETE'], REFUSED, PERSON, CAPTIONS, None),
    ('/api/v1/videos/<video_id>/passwords', ['POST', 'PUT'], REFUSED, PERSON, PASSWORDS, None),
    ('/api/v1/video-channels/<handle>/video-playlists/reorder', ['POST'], REFUSED, PERSON, PLAYLISTS, None),
    ('/api/v1/video-channels/<handle>/import-videos', ['POST'], REFUSED, PERSON, SYNCS, None),
    ('/api/v1/video-channel-syncs', ['POST'], REFUSED, PERSON, SYNCS, None),
    ('/api/v1/video-playlists', ['POST'], REFUSED, PERSON, PLAYLISTS, None),
    ('/api/v1/server/contact', ['POST'], REFUSED, OPEN, 'The contact form is not offered through this API', None),
    ('/api/v1/server/logs/client', ['POST'], REFUSED, OPEN, 'Client logs are not taken', None),
    ('/api/v1/client-config/update-language', ['POST'], REFUSED, OPEN, LANGUAGE, None),
    ('/api/v1/client-config/update-interface-language', ['POST'], REFUSED, OPEN, LANGUAGE, None),
    ('/api/v1/runners/<any(register, unregister):_kind>', ['POST'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners', ['GET'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/<_ref>', ['DELETE'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/registration-tokens', ['GET'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/registration-tokens/generate', ['POST'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/registration-tokens/<_ref>', ['DELETE'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/jobs', ['GET'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/jobs/request', ['POST'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/jobs/<_ref>', ['DELETE'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/runners/jobs/<_ref>/<any(accept, abort, update, error, success, cancel):_kind>', ['POST'], REFUSED,
     OPEN, RUNNERS, None),
    ('/api/v1/runners/jobs/<_ref>/files/videos/<_video>/<path:_kind>', ['POST'], REFUSED, OPEN, RUNNERS, None),
    ('/api/v1/automatic-tags/policies/accounts/<handle>/comments', ['PUT'], REFUSED, PERSON, WORDS, None),
    ('/api/v1/watched-words/accounts/<handle>/<any(lists, subscriptions):_kind>', ['POST'], REFUSED, PERSON, WORDS,
     None),
    ('/api/v1/watched-words/accounts/<handle>/lists/<_ref>', ['PUT', 'DELETE'], REFUSED, PERSON, WORDS, None),
    ('/api/v1/watched-words/accounts/<handle>/subscriptions/<_ref>', ['DELETE'], REFUSED, PERSON, WORDS, None),
    # ids of things never kept here
    ('/api/v1/custom-pages/homepage/instance', ['GET'], MISSING, OPTIONAL, None, None),
    ('/api/v1/users/<int:user_id>/imports/latest', ['GET'], MISSING, PERSON, None, None),
    ('/api/v1/users/<int:user_id>/exports', ['GET'], MISSING, PERSON, None, None),
    ('/api/v1/users/<int:user_id>/exports/<_ref>', ['DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/videos/ownership/<_ref>/<any(accept, refuse):_kind>', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/videos/ownership/<_ref>', ['DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/video-channels/ownership/<_ref>/<any(accept, refuse):_kind>', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/video-channels/ownership/<_ref>', ['DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/videos/imports/<_ref>/<any(cancel, retry):_kind>', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/videos/imports/<_ref>', ['DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/videos/live/<_ref>', ['GET', 'PUT'], MISSING, OPTIONAL, None, None),
    ('/api/v1/videos/live/<_ref>/sessions', ['GET'], MISSING, PERSON, None, None),
    ('/api/v1/videos/<video_id>/live-session', ['GET'], MISSING, OPTIONAL, None, None),
    ('/api/v1/videos/<video_id>/source', ['GET'], MISSING, PERSON, None, None),
    ('/api/v1/videos/<video_id>/embed-privacy', ['GET', 'PUT'], MISSING, OPTIONAL, None, None),
    ('/api/v1/videos/<video_id>/embed-privacy/allowed', ['GET'], MISSING, OPTIONAL, None, None),
    ('/api/v1/videos/<video_id>/passwords/<_ref>', ['DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/video-channel-syncs/<_ref>', ['DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/video-channel-syncs/<_ref>/sync', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/video-playlists/<playlist_id>', ['PUT', 'DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/video-playlists/<playlist_id>/videos', ['GET'], MISSING, OPTIONAL, None, None),
    ('/api/v1/video-playlists/<playlist_id>/videos', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/video-playlists/<playlist_id>/videos/reorder', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/video-playlists/<playlist_id>/videos/<_ref>', ['PUT', 'DELETE'], MISSING, PERSON, None, None),
    ('/api/v1/videos/<video_id>/comments/<int:comment_id>/approve', ['POST'], MISSING, PERSON, None, None),
    ('/api/v1/server/blocklist/public-log', ['GET'], MISSING, OPTIONAL, None, None),
    ('/api/v1/plugins/<_ref>/public-settings', ['GET'], MISSING, OPTIONAL, None, None),
    # no plugin is installed or offered: the lists are empty and any one named is not found
    ('/api/v1/plugins/<_ref>', ['GET'], MISSING, PERSON, None, None),
    ('/api/v1/plugins/<_ref>/registered-settings', ['GET'], MISSING, PERSON, None, None),
    ('/feeds/<any(videos, "video-comments", subscriptions):_kind>.<_ref>', ['GET'], MISSING, OPTIONAL, None,
     None),
    ('/feeds/podcast/videos.xml', ['GET'], MISSING, OPTIONAL, None, None),
    # none: an empty answer, of something that exists when the path names it
    ('/api/v1/server/followers', ['GET'], EMPTY, OPTIONAL, None, None),
    ('/api/v1/users/me/videos/imports', ['GET'], EMPTY, PERSON, None, None),
    ('/api/v1/videos/ownership', ['GET'], EMPTY, PERSON, None, None),
    ('/api/v1/plugins', ['GET'], EMPTY, PERSON, None, None),
    ('/api/v1/plugins/available', ['GET'], EMPTY, PERSON, None, None),
    ('/api/v1/video-channels/ownership', ['GET'], EMPTY, PERSON, None, None),
    ('/api/v1/videos/<video_id>/ownership', ['GET'], EMPTY, PERSON, None, 'video'),
    ('/api/v1/video-channels/<handle>/ownership', ['GET'], EMPTY, PERSON, None, 'channel'),
    ('/api/v1/videos/<video_id>/passwords', ['GET'], EMPTY, PERSON, None, 'video'),
    ('/api/v1/accounts/<handle>/video-channel-syncs', ['GET'], EMPTY, PERSON, None, 'person'),
    ('/api/v1/watched-words/accounts/<handle>/<any(lists, subscriptions):_kind>', ['GET'], EMPTY, PERSON, None,
     'person'),
    ('/api/v1/automatic-tags/policies/accounts/<handle>/comments', ['GET'], EMPTY, PERSON, {'review': []}, 'person'),
    ('/api/v1/automatic-tags/accounts/<handle>/available', ['GET'], EMPTY, PERSON, {'available': []}, 'person'),
    ('/api/v1/player-settings/videos/<video_id>', ['GET'], EMPTY, OPTIONAL, {'theme': 'channel-default'}, 'video'),
    ('/api/v1/player-settings/video-channels/<handle>', ['GET'], EMPTY, OPTIONAL, {'theme': 'instance-default'},
     'channel'),
    ('/api/v1/video-playlists/privacies', ['GET'], EMPTY, OPTIONAL, {'1': 'Public', '2': 'Unlisted', '3': 'Private'},
     None),
    # accepted: the state asked for already holds
    ('/api/v1/users/me/new-feature-info/read', ['POST'], ACCEPTED, PERSON, None, None),   # none is shown
    ('/api/v1/metrics/playback', ['POST'], ACCEPTED, OPEN, None, None),   # kept nowhere, as views (W2.2)
]

FINDERS = {'video': lambda kwargs: find_video(kwargs['video_id']),
           'channel': lambda kwargs: find_community(kwargs['handle']),
           'person': lambda kwargs: find_person(kwargs['handle'])}


def answer(kind: str, detail, names):
    def view(**kwargs):
        if names is not None and FINDERS[names](kwargs) is None:
            return not_found()
        if kind == ADMIN:
            return problem(403, 'forbidden', ADMINISTERED)
        if kind == REFUSED:
            return problem(403, 'forbidden', detail)
        if kind == MISSING:
            return not_found()
        if kind == ACCEPTED:
            return '', 204
        return jsonify(detail) if detail is not None else entities.empty()
    return view


def endpoint_of(path: str, methods: list) -> str:
    return 'absent_' + re.sub(r'\W+', '_', path).strip('_') + '_' + '_'.join(method.lower() for method in methods)


for _path, _methods, _kind, _who, _detail, _names in TABLE:
    _view = answer(_kind, _detail, _names)
    if _who == PERSON:
        _view = signed_in('write' if _methods != ['GET'] else 'read')(_view)
    elif _who == OPTIONAL:
        _view = signed_in(optional=True)(_view)
    _view.__name__ = endpoint_of(_path, _methods)
    bp.add_url_rule(_path, endpoint=_view.__name__, view_func=_view, methods=_methods)


@bp.route('/api/v1/users/me/video-playlists/videos-exist')
@signed_in()
def videos_exist():
    """Each video asked for in no playlist, as no playlist is kept."""
    asked = request.args.getlist('videoIds') + request.args.getlist('videoIds[]')
    named = [key.strip() for raw in asked for key in raw.split(',') if key.strip()][:100]
    return jsonify({key: [] for key in named})
