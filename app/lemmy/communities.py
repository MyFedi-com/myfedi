"""Making, editing, listing and running communities in Lemmy's API: over alpha's handlers where alpha has the path,
otherwise over the shared code the web's own pages call, with their permission checks. An admin's removal of a community
is the admin page's deletion: hidden now and deleted after the grace period unless restored."""
from flask import jsonify
from marshmallow import EXCLUDE

from app.extensions import limiter
from app.admin.community_deletion import restore, schedule_deletion
from app.api.alpha.routes import COMMUNITY_LIMIT, COMMUNITY_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import CreateCommunityRequest, DeleteCommunityRequest, EditCommunityRequest, \
    ListCommunitiesRequest, ModCommunityRequest
from app.api.alpha.utils.community import get_community, get_community_list, post_community, post_community_delete, \
    post_community_mod, put_community
from app.api.alpha.utils.found import a_community, a_person
from app.lemmy import arguments, bp, shapes
from app.shared.community import make_owner, may_make_owner, show_in_all
from app.utils import authorise_api_user, user_access

COMMUNITY_NAMES = {'icon': 'icon_url', 'banner': 'banner_url', 'posting_restricted_to_mods': 'restricted_to_mods'}
LISTED = ('type_', 'sort', 'show_nsfw', 'page', 'limit')


def _community_fields(schema) -> dict:
    """The body under alpha's names; Lemmy's visibility LocalOnly is PieFed's local-only community."""
    fields = arguments.fields()
    data = arguments.body(schema, COMMUNITY_NAMES)
    if fields.get('visibility') in ('Public', 'LocalOnly'):
        data['local_only'] = fields['visibility'] == 'LocalOnly'
    return data


def _community_response(alpha: dict):
    """CommunityResponse, from alpha's."""
    return jsonify(community_view=shapes.community_view(alpha['community_view']), discussion_languages=[])


@bp.route('/api/v3/community', methods=['POST'])
def create_community():
    """A new community, in alpha's rate limit bucket."""
    data = _community_fields(CreateCommunityRequest)
    with limiter.shared_limit(COMMUNITY_LIMIT, scope=COMMUNITY_SCOPE, exempt_when=is_trusted_request):
        return _community_response(post_community(arguments.auth(), data))


@bp.route('/api/v3/community', methods=['PUT'])
def edit_community():
    """A community's moderators change its settings."""
    return _community_response(put_community(arguments.auth(), _community_fields(EditCommunityRequest)))


@bp.route('/api/v3/community/delete', methods=['POST'])
def delete_community():
    """An owner deletes their community (alpha's: the owner or an admin, a local community only)."""
    return _community_response(post_community_delete(arguments.auth(), arguments.body(DeleteCommunityRequest)))


def _sort(lemmy: str) -> str:
    """A Lemmy community sort as alpha's: Top of a span is Top, a comment sort Active, the rest as Hot."""
    if lemmy == 'TopAll' or not lemmy.startswith('Top'):
        return {'MostComments': 'Active', 'NewComments': 'Active', 'Controversial': 'Hot',
                'Scaled': 'Hot'}.get(lemmy, lemmy)
    return 'Top'


@bp.route('/api/v3/community/list')
def list_communities():
    """The communities alpha lists for the person, in the nearest of its sorts."""
    raw = arguments.query(LISTED)
    if 'sort' in raw:
        raw['sort'] = _sort(raw['sort'])
    alpha = get_community_list(arguments.auth(), ListCommunitiesRequest().load(raw, unknown=EXCLUDE))
    return jsonify(communities=[shapes.community_view(view) for view in alpha['communities']])


@bp.route('/api/v3/community/mod', methods=['POST'])
def add_moderator():
    """Makes a person a moderator of a community, or takes that away."""
    alpha = post_community_mod(arguments.auth(), arguments.body(ModCommunityRequest))
    return jsonify(moderators=[shapes.moderator_view(row) for row in alpha['moderators']])


def _integer(fields: dict, name: str) -> int:
    """A required integer field; raises invalid_request for one missing or of another type, true and false included."""
    value = fields.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Exception('invalid_request')
    return value


def community_removed():
    """An admin removes a community (Lemmy's RemoveCommunity, v3's and v4's) as the admin page deletes one ('administer
    communities pages' on it): hidden now and deleted after the grace period. `removed: false` calls that off, and
    raises couldnt_update_community when no deletion waits. Returns the community."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    community = a_community(_integer(fields, 'community_id'))
    if not isinstance(fields.get('removed'), bool):
        raise Exception('invalid_request')
    if not user_access('administer communities pages', user.id, on=community):
        raise Exception('not_an_admin')
    if fields['removed']:
        schedule_deletion(community, user, fields.get('reason') or '')
    elif not restore(community, user):
        raise Exception('couldnt_update_community')
    return community


@bp.route('/api/v3/community/remove', methods=['POST'])
def remove_community():
    """Lemmy's removal of a community by an admin."""
    return _community_response(get_community(arguments.auth(), {'id': community_removed().id}))


@bp.route('/api/v3/community/hide', methods=['PUT'])
def hide_community():
    """An admin hides a community from the All feed (Lemmy's HideCommunity), as the admin page's 'Show in All' does."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    community = a_community(_integer(fields, 'community_id'))
    if not isinstance(fields.get('hidden'), bool):
        raise Exception('invalid_request')
    show_in_all(community, user, not fields['hidden'])
    return jsonify(success=True)


def community_transferred():
    """Lemmy hands a community to one of its moderators (v3's and v4's). PieFed's communities may have several owners,
    so the moderator is made an owner as the community's moderators page does (an owner, or an admin of communities,
    may); the owners there already stay owners. Returns the community."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    community = a_community(_integer(fields, 'community_id'))
    person = a_person(_integer(fields, 'person_id'))
    if not may_make_owner(community, user, person):
        raise Exception('not_a_mod_or_admin')
    make_owner(community, user, person)
    return community


@bp.route('/api/v3/community/transfer', methods=['POST'])
def transfer_community():
    """Lemmy's transfer of a community, answered with its moderators."""
    alpha = get_community(arguments.auth(), {'id': community_transferred().id})
    return jsonify(community_view=shapes.community_view(alpha['community_view']),
                   moderators=[shapes.moderator_view(row) for row in alpha['moderators']], discussion_languages=[])
