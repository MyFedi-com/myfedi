"""Communities in Lemmy 1.0's API: reading, listing, editing, following and running them, their tags (PieFed's flair),
over v3's code or alpha's handlers with their permission checks, and reports of a community, over app/shared's. Lemmy's
visibility and vote settings are taken where PieFed has the same thing, and refused where it has not."""
import random

from flask import current_app, request
from marshmallow import EXCLUDE

from app.extensions import db, limiter
from app.admin.scope import Scope
from app.api.alpha.routes import COMMUNITY_LIMIT, COMMUNITY_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import CreateCommunityRequest, DeleteCommunityRequest, EditCommunityRequest, \
    FollowCommunityRequest, ListCommunitiesRequest, ModCommunityRequest
from app.api.alpha.utils.community import get_community, get_community_list, post_community, post_community_delete, \
    post_community_flair_create, post_community_flair_delete, post_community_follow, post_community_mod, \
    put_community, put_community_flair_edit, put_community_subscribe
from app.api.alpha.utils.feed import get_feed
from app.api.alpha.views import community_view, flair_view, user_view
from app.constants import DOWNVOTE_ACCEPT_ALL, DOWNVOTE_ACCEPT_INSTANCE, DOWNVOTE_ACCEPT_MEMBERS, \
    DOWNVOTE_ACCEPT_NONE, REPORT_STATE_ESCALATED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_COMMUNITY
from app.lemmy import arguments, pictrs
from app.lemmy.communities import community_removed, community_transferred
from app.lemmy.v4 import bp, names, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.local_only import found_here
from app.models import Community, CommunityFlair, Report, User
from app.permissions import domains_for
from app.shared.community import report_community
from app.shared.report import reopen_report, resolve_report
from app.utils import authorise_api_user, can_moderate, community_membership_private

LISTINGS = {'all': 'All', 'local': 'Local', 'subscribed': 'Subscribed', 'moderator_view': 'ModeratorView',
            'suggested': 'All'}  # `suggested` has no match among communities: all of them
DOWNVOTES = {'all': DOWNVOTE_ACCEPT_ALL, 'local': DOWNVOTE_ACCEPT_INSTANCE, 'subscribed': DOWNVOTE_ACCEPT_MEMBERS,
             'disable': DOWNVOTE_ACCEPT_NONE}
VOTE_FIELDS = ('post_upvotes', 'post_downvotes', 'comment_upvotes', 'comment_downvotes')
DEFAULT_LIMIT = 20
REASON_LENGTH = 256  # the column's


def _integer(fields: dict, name: str) -> int:
    """A required integer field; raises invalid_request for one missing or of another type, true and false included."""
    value = fields.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Exception('invalid_request')
    return value


def _community_response(alpha: dict):
    """CommunityResponse, from alpha's."""
    return answer({'community_view': shapes.community_view(alpha['community_view']), 'discussion_languages': []})


def _visibility(fields: dict, editing: bool) -> dict:
    """Lemmy's visibility as PieFed's settings: public, and local-only (federating nowhere), and on an edit PieFed's
    private (members only, which is local-only too). A private community that federates, or an unlisted one, PieFed has
    not, so those are refused with not_supported."""
    visibility = fields.get('visibility')
    if visibility is None:
        return {}
    if visibility == 'public':
        return {'local_only': False, **({'private': False} if editing else {})}
    if visibility == 'local_only_public':
        return {'local_only': True, **({'private': False} if editing else {})}
    if visibility == 'local_only_private' and editing:
        return {'private': True}
    if visibility in ('private', 'unlisted', 'local_only_private'):
        raise Exception('not_supported')
    raise Exception('invalid_request')


def _votes(fields: dict, current: int) -> dict:
    """Lemmy's vote settings as PieFed's one downvote setting, for posts and comments alike: every upvote is taken, so
    only `all` is; downvotes for posts and comments must agree. A value that reads as the current setting changes
    nothing (PieFed's trusted instances read as `subscribed`)."""
    if any(fields.get(name, 'all') != 'all' for name in ('post_upvotes', 'comment_upvotes')):
        raise Exception('not_supported')
    given = {fields[name] for name in ('post_downvotes', 'comment_downvotes') if name in fields}
    if any(value not in DOWNVOTES for value in given):
        raise Exception('invalid_request')
    if len(given) > 1:
        raise Exception('not_supported')
    if not given or given == {shapes.VOTE_SETTINGS.get(current, 'all')}:
        return {}
    return {'downvote_accept_mode': DOWNVOTES[given.pop()]}


def _fields(fields: dict, editing: bool, current_downvotes: int = DOWNVOTE_ACCEPT_ALL) -> dict:
    """CreateCommunity's or EditCommunity's fields under alpha's names: the sidebar (or summary) is the description."""
    raw = {name: fields[name] for name in ('name', 'title', 'nsfw') if name in fields}
    if 'posting_restricted_to_mods' in fields:
        raw['restricted_to_mods'] = fields['posting_restricted_to_mods']
    description = fields.get('sidebar', fields.get('summary'))
    if description is not None:
        raw['description'] = description
    raw.update(_visibility(fields, editing))
    raw.update(_votes(fields, current_downvotes))
    return raw


@bp.route('/community')
def get_community_details():
    """GetCommunityResponse: the community, as alpha shows it to the person, and its moderators."""
    data = {name: request.args[name] for name in ('id', 'name') if request.args.get(name)}
    alpha = get_community(arguments.auth(), data)
    return answer({'community_view': shapes.community_view(alpha['community_view']),
                   'moderators': [shapes.moderator_view(row) for row in alpha['moderators']],
                   'discussion_languages': []})


def _viewer() -> int | None:
    """The signed-in person's id; None for a request without a token."""
    auth = arguments.auth()
    return authorise_api_user(auth) if auth else None


def _feed_communities() -> list:
    """The communities of the feed `multi_community_id` names, by alpha's feed rules, as CommunityViews."""
    given = request.args['multi_community_id']
    if not given.isdigit():
        raise Exception('invalid_request')
    feed = get_feed(arguments.auth(), {'id': int(given)})
    viewer = _viewer()
    return [shapes.community_view(community_view(community=row['id'], variant=2, user_id=viewer))
            for row in feed['communities']]


@bp.route('/community/list')
def list_communities():
    """PagedResponse<CommunityView>: alpha's community list for the person, or a feed's communities."""
    if request.args.get('multi_community_id'):
        communities = _feed_communities()
        page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
        return answer(paging.paged(communities[(page - 1) * limit:page * limit], len(communities) > page * limit))
    raw = {'type_': names.chosen(LISTINGS, request.args.get('type_')),
           'sort': names.chosen(names.COMMUNITY_SORTS, request.args.get('sort')),
           **paging.arguments(DEFAULT_LIMIT)}
    if request.args.get('show_nsfw'):
        raw['show_nsfw'] = request.args['show_nsfw']
    data = ListCommunitiesRequest().load({name: value for name, value in raw.items() if value is not None},
                                         unknown=EXCLUDE)
    if request.args.get('search_term'):
        data['q'] = request.args['search_term']
    alpha = get_community_list(arguments.auth(), data)
    return answer(paging.paged([shapes.community_view(view) for view in alpha['communities']],
                               alpha['next_page'] is not None))


@bp.route('/community/random')
def random_community():
    """CommunityResponse: a community picked at random from those alpha's list shows the person; not_found for none."""
    base = {'type_': names.chosen(LISTINGS, request.args.get('type_')) or 'All'}
    if request.args.get('show_nsfw'):
        base['show_nsfw'] = request.args['show_nsfw']
    base = ListCommunitiesRequest().load(base, unknown=EXCLUDE)
    page_length = current_app.config['PAGE_LENGTH']
    pages = max(1, -(-Community.query.count() // page_length))
    listed = get_community_list(arguments.auth(), {**base, 'page': random.randint(1, pages), 'limit': page_length})
    listed = listed['communities'] or get_community_list(arguments.auth(), {**base, 'page': 1,
                                                                            'limit': page_length})['communities']
    if not listed:
        raise Exception('not_found')
    return answer({'community_view': shapes.community_view(random.choice(listed)), 'discussion_languages': []})


@bp.route('/community', methods=['POST'])
def create_community():
    """A community made by alpha's handler, in alpha's bucket; its title is its name unless one is given."""
    fields = arguments.fields()
    raw = _fields(fields, editing=False)
    raw.setdefault('title', fields.get('name'))
    data = CreateCommunityRequest().load(raw, unknown=EXCLUDE)
    with limiter.shared_limit(COMMUNITY_LIMIT, scope=COMMUNITY_SCOPE, exempt_when=is_trusted_request):
        return _community_response(post_community(arguments.auth(), data))


def _a_community(fields: dict, name: str = 'community_id') -> Community:
    """The community a field of the request names; not_found for none, or for one hidden here."""
    community = found_here(Community, _integer(fields, name))
    if community is None:
        raise Exception('not_found')
    return community


@bp.route('/community', methods=['PUT'])
def edit_community():
    """A community edited by alpha's handler (its moderators' and those who administer it)."""
    fields = arguments.fields()
    community = _a_community(fields)
    data = EditCommunityRequest().load({'community_id': community.id,
                                        **_fields(fields, True, community.downvote_accept_mode)}, unknown=EXCLUDE)
    return _community_response(put_community(arguments.auth(), data))


@bp.route('/community', methods=['DELETE'])
def delete_community():
    """An owner deletes their community, or restores it (alpha's)."""
    return _community_response(post_community_delete(arguments.auth(), arguments.body(DeleteCommunityRequest)))


@bp.route('/community/follow', methods=['POST'])
def follow_community():
    """Joins a community, or leaves it."""
    return _community_response(post_community_follow(arguments.auth(), arguments.body(FollowCommunityRequest)))


@bp.route('/community/mod', methods=['POST'])
def add_community_moderator():
    """Makes a person a moderator of a community, or takes that away."""
    alpha = post_community_mod(arguments.auth(), arguments.body(ModCommunityRequest))
    return answer({'moderators': [shapes.moderator_view(row) for row in alpha['moderators']]})


@bp.route('/community/remove', methods=['POST'])
def remove_community():
    """v3's: an admin's removal, the admin page's deletion after its grace period."""
    return _community_response(get_community(arguments.auth(), {'id': community_removed().id}))


@bp.route('/community/transfer', methods=['POST'])
def transfer_community():
    """v3's: the moderator made an owner. GetCommunityResponse."""
    alpha = get_community(arguments.auth(), {'id': community_transferred().id})
    return answer({'community_view': shapes.community_view(alpha['community_view']),
                   'moderators': [shapes.moderator_view(row) for row in alpha['moderators']],
                   'discussion_languages': []})


SUBSCRIBED = {'all_posts': True, 'all_posts_and_comments': True, 'replies_and_mentions': False}


@bp.route('/community/notifications', methods=['PUT'])
def edit_community_notifications():
    """Lemmy's CommunityNotificationsMode as PieFed's subscription to a community's new posts. Replies and mentions are
    notified of anyway, so asking for those alone ends the subscription. `mute` is refused: PieFed cannot mute a
    community's replies to the person."""
    fields = arguments.fields()
    mode = fields.get('mode')
    if mode == 'mute':
        raise Exception('not_supported')
    if mode not in SUBSCRIBED:
        raise Exception('invalid_request')
    put_community_subscribe(arguments.auth(), {'community_id': _integer(fields, 'community_id'),
                                               'subscribe': SUBSCRIBED[mode]})
    return success()


def _color(fields: dict) -> dict:
    """Lemmy's tag colour as the flair's background; nothing when the request names none."""
    if 'color' not in fields:
        return {}
    if fields['color'] not in shapes.TAG_COLORS:
        raise Exception('invalid_request')
    return {'background_color': shapes.TAG_COLORS[fields['color']]}


@bp.route('/community/tag', methods=['POST'])
def create_community_tag():
    """A tag made as the community's flair by alpha's handler (its moderators', or those who moderate every
    community). Its display name is its title; PieFed keeps no summary for a flair."""
    fields = arguments.fields()
    title = fields.get('display_name') or fields.get('name')
    if not isinstance(title, str) or not title.strip():
        raise Exception('invalid_request')
    alpha = post_community_flair_create(arguments.auth(), {'community_id': _integer(fields, 'community_id'),
                                                           'flair_title': title, **_color(fields)})
    return answer(shapes.tag(alpha))


@bp.route('/community/tag', methods=['PUT'])
def edit_community_tag():
    """Changes a tag's display name or colour (alpha's flair edit, with its permission check)."""
    fields = arguments.fields()
    data = {'flair_id': _integer(fields, 'tag_id'), **_color(fields)}
    if isinstance(fields.get('display_name'), str) and fields['display_name'].strip():
        data['flair_title'] = fields['display_name'].strip()
    return answer(shapes.tag(put_community_flair_edit(arguments.auth(), data)))


@bp.route('/community/tag', methods=['DELETE'])
def delete_community_tag():
    """A tag deleted as alpha deletes a flair, for good: PieFed cannot restore one, so `delete: false` is refused."""
    fields = arguments.fields()
    tag_id = _integer(fields, 'tag_id')
    if fields.get('delete') is not True:
        raise Exception('not_supported' if fields.get('delete') is False else 'invalid_request')
    flair = found_here(CommunityFlair, tag_id)
    tag = shapes.tag(flair_view(flair)) if flair is not None else None
    post_community_flair_delete(arguments.auth(), {'flair_id': tag_id})
    return answer({**tag, 'deleted': True})


def _moderated(given) -> Community:
    """The community a request's `id` names, one the person may moderate (as alpha's edit asks, before an upload)."""
    if not isinstance(given, (int, str)) or not str(given).isdigit():
        raise Exception('invalid_request')
    community = found_here(Community, int(given))
    if community is None:
        raise Exception('not_found')
    if not can_moderate(community, authorise_api_user(arguments.auth(), return_type='model')):
        raise Exception('not_a_mod_or_admin')
    return community


def _set_image(field: str):
    """The community's icon or banner set to an image uploaded with the request (`images[]`), through alpha's edit."""
    community = _moderated(request.args.get('id'))
    images = request.files.getlist('images[]')
    if len(images) != 1:
        raise Exception('invalid_request')
    url = pictrs.uploaded(arguments.auth(), images[0])
    put_community(arguments.auth(), {'community_id': community.id, field: url})
    return answer({'image_url': url, 'filename': pictrs.signed(url)})


def _remove_image(field: str):
    """The community's icon or banner removed through alpha's edit (a null removes it)."""
    community = _moderated(arguments.fields().get('id'))
    put_community(arguments.auth(), {'community_id': community.id, field: None})
    return success()


@bp.route('/community/icon', methods=['POST'])
def upload_community_icon():
    """Sets the community's icon."""
    return _set_image('icon_url')


@bp.route('/community/icon', methods=['DELETE'])
def delete_community_icon():
    """Removes the community's icon."""
    return _remove_image('icon_url')


@bp.route('/community/banner', methods=['POST'])
def upload_community_banner():
    """Sets the community's banner."""
    return _set_image('banner_url')


@bp.route('/community/banner', methods=['DELETE'])
def delete_community_banner():
    """Removes the community's banner."""
    return _remove_image('banner_url')


@bp.route('/community/pending_follows/list')
def list_community_pending_follows():
    """Always empty: PieFed asks no approval of a follow from a Lemmy client."""
    authorise_api_user(arguments.auth())
    paging.arguments()
    return answer(paging.paged([], False))


@bp.route('/community/pending_follows/approve', methods=['POST'])
def approve_community_pending_follow():
    """Not supported, as none ever waits (list_community_pending_follows)."""
    authorise_api_user(arguments.auth())
    raise Exception('not_supported')


def community_report_view(report: Report) -> dict:
    """CommunityReportView of a report of a community (the community report page's)."""
    community = db.session.get(Community, report.suspect_community_id)
    reporter = db.session.get(User, report.reporter_id)
    shown = shapes.community(community_view(community=community, variant=1))
    return {'community_report': {'id': report.id, 'creator_id': reporter.id, 'community_id': community.id,
                                 'original_community_name': shown['name'], 'original_community_title': shown['title'],
                                 'reason': report.reasons or '', 'resolved': report.status == REPORT_STATE_RESOLVED,
                                 'published_at': shapes.v3.timestamp(report.created_at),
                                 'updated_at': shapes.v3.timestamp(report.updated) if report.updated else None},
            'community': shown, 'creator': shapes.person(user_view(user=reporter, variant=1)),
            'creator_is_admin': reporter.is_admin(), 'creator_is_moderator': community.is_moderator(reporter),
            'creator_banned': bool(reporter.banned), 'creator_banned_from_community': False}


@bp.route('/community/report', methods=['POST'])
def report_a_community():
    """A community reported to the instance's admins, as its report page reports one: one the person may see."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    community = _a_community(fields)
    if community.banned or (community.private and community.id not in community_membership_private(user.id)):
        raise Exception('not_found')
    reason = fields.get('reason')
    if not isinstance(reason, str) or not reason.strip():
        raise Exception('report_reason_required')
    if len(reason) > REASON_LENGTH:
        raise Exception('report_too_long')
    report = report_community(community, user, reason.strip(), '')
    return answer({'community_report_view': community_report_view(report)})


@bp.route('/community/report/resolve', methods=['PUT'])
def resolve_community_report():
    """A community's report resolved, or reopened, as the admin reports queue resolves and reopens one ('administer
    all users', within its scope); one already as asked is answered as it is."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    report_id = _integer(fields, 'report_id')
    if not isinstance(fields.get('resolved'), bool):
        raise Exception('invalid_request')
    domains = domains_for('administer all users', user.id)
    if domains is not None and not domains:
        raise Exception('not_an_admin')
    report = Report.query.filter(Report.id == report_id, Report.type == REPORT_TYPE_COMMUNITY,
                                 Scope(domains, [], None).report_clause()).first()
    if report is None:
        raise Exception('not_found')
    if not fields['resolved']:
        reopen_report(report, user)
    elif report.status in (REPORT_STATE_NEW, REPORT_STATE_ESCALATED):
        resolve_report(report, also_resolve_others=False, actor=user, note=fields.get('conclusion') or '')
    return answer({'community_report_view': community_report_view(report)})
