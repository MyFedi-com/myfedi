"""An admin's part of Lemmy 1.0's API: admins, purging, registration applications, the accounts list, the federation's
block and allow lists, and the custom emoji. Each needs what its web page needs (RBAC, app/permissions.py) and writes
through the code that page runs, as v3's (app.lemmy.admin). Taglines and OAuth providers PieFed has no such thing for,
or sets in its configuration: listed empty, refused to write."""
from flask import request
from sqlalchemy import asc, desc, func

from app.admin.audit import allowlist_text, blocklist_text, parse_list, sync_allowlist, sync_blocklist
from app.api.alpha.views import registration_view, user_view
from app.lemmy import admin as v3
from app.lemmy import arguments
from app.lemmy import shapes as v3_shapes
from app.lemmy.v4 import bp, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.local_only import without_local_only_actors
from app.models import Emoji, User
from app.permissions import domain_clause, domains_for
from app.shared.site import save_emoji
from app.utils import authorise_api_user, user_access

DEFAULT_LIMIT = 20
USER_SORTS = {'new': desc, 'old': asc}


def application_view(alpha: dict, registration, user, creator: dict, approver: dict | None,
                     deny_reason: str | None = None) -> dict:
    """RegistrationApplicationView, from v3's parts (app.lemmy.admin.application_parts)."""
    lemmy = v3_shapes.registration_application_view(alpha, registration, user, creator, approver)
    application = lemmy['registration_application']
    return {'registration_application': {'id': application['id'], 'local_user_id': application['local_user_id'],
                                         'answer': application['answer'], 'admin_id': application['admin_id'],
                                         'deny_reason': deny_reason, 'published_at': application['published']},
            'creator_local_user': shapes.local_user(user), 'creator': shapes.person(creator),
            'admin': shapes.person(approver) if approver else None}


@bp.route('/admin/add', methods=['POST'])
def add_admin():
    """v3's: the Admin role granted or revoked as the admin roles page does. AddAdminResponse: every admin now."""
    user = v3.admin_changed()
    return answer({'admins': [shapes.person_view(view) for view in v3.admins_now(user.id)]})


@bp.route('/admin/purge/person', methods=['POST'])
def purge_person():
    """Deletes a person's account (v3's rules)."""
    v3.person_purged()
    return success()


@bp.route('/admin/purge/community', methods=['POST'])
def purge_community():
    """Deletes a community, after the grace period (v3's rules)."""
    v3.community_purged()
    return success()


@bp.route('/admin/purge/post', methods=['POST'])
def purge_post():
    """Purges a post already deleted (v3's rules)."""
    v3.post_purged()
    return success()


@bp.route('/admin/purge/comment', methods=['POST'])
def purge_comment():
    """Purges a comment already deleted and without replies (v3's rules)."""
    v3.comment_purged()
    return success()


@bp.route('/admin/registration_application')
def registration_application():
    """One person's latest application, for someone who may approve it."""
    registration = v3.application_of_person()
    alpha = registration_view(registration)
    return answer({'registration_application': application_view(*v3.application_parts(alpha, registration))})


@bp.route('/admin/registration_application/list')
def registration_applications():
    """PagedResponse<RegistrationApplicationView>: alpha's list, its permission check with it."""
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    query = {'page': str(page), 'limit': str(limit)}
    if request.args.get('unread_only'):
        query['unread_only'] = request.args['unread_only']
    rows = v3.applications(query)
    return answer(paging.paged([application_view(*v3.application_parts(*row)) for row in rows], len(rows) == limit))


@bp.route('/admin/registration_application/approve', methods=['PUT'])
def approve_registration_application():
    """Approves or denies an application. PieFed stores no reason for a denial, so the one given is only echoed."""
    parts, deny_reason = v3.application_decided()
    return answer({'registration_application': application_view(*parts, deny_reason=deny_reason)})


@bp.route('/admin/users')
def list_users():
    """PagedResponse<LocalUserView>: the local accounts the admin users page shows the person ('administer all users',
    on the domains they hold it on), none hidden here, the banned only if asked; newest first unless `old`."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    domains = domains_for('administer all users', user.id)
    if domains is not None and not domains:
        raise Exception('not_an_admin')
    order = USER_SORTS.get(request.args.get('sort') or 'new')
    if order is None:
        raise Exception('invalid_request')
    people = without_local_only_actors(User.query.filter(User.ap_id.is_(None), User.deleted.is_(False))
                                       .filter(domain_clause(User.site_domain_id, domains)), User)
    if request.args.get('banned_only') == 'true':
        people = people.filter(User.banned.is_(True))
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    rows = people.order_by(order(User.created), order(User.id)).offset((page - 1) * limit).limit(limit + 1).all()
    views = [{'local_user': shapes.local_user(person), 'person': shapes.person(user_view(user=person, variant=1)),
              'banned': bool(person.banned)} for person in rows[:limit]]
    return answer(paging.paged(views, len(rows) > limit))


def _federation_list(listed_text: str, fields: dict, flag: str) -> tuple[dict, str, bool]:
    """The federation page's list (`listed_text`), the domain a request names and whether to list it, for someone who
    may change the instance's settings (the federation page's permission)."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if not user_access('change instance settings', user.id):
        raise Exception('not_an_admin')
    named = parse_list(fields.get('instance') if isinstance(fields.get('instance'), str) else '')
    if len(named) != 1 or not isinstance(fields.get(flag), bool):
        raise Exception('invalid_request')
    return parse_list(listed_text), next(iter(named)), fields[flag]


def _as_text(listed: dict) -> str:
    """The list as the federation page's text, one `domain # reason` a line, which the sync functions parse."""
    return '\n'.join(f'{domain}  # {reason}' if reason else domain for domain, reason in listed.items())


@bp.route('/admin/instance/block', methods=['POST'])
def admin_block_instance():
    """An instance added to or taken off the federation page's blocklist, as that page's save does (sync_blocklist),
    with its reason. PieFed's block has no end, so one with `expires_at` is refused rather than made for good."""
    fields = arguments.fields()
    listed, domain, block = _federation_list(blocklist_text(), fields, 'block')
    if fields.get('expires_at') is not None:
        raise Exception('not_supported')
    if block:
        listed[domain] = (fields.get('reason') or '').strip() if isinstance(fields.get('reason'), str) else ''
    else:
        listed.pop(domain, None)
    sync_blocklist(_as_text(listed), authorise_api_user(arguments.auth(), return_type='model'))
    return success()


@bp.route('/admin/instance/allow', methods=['POST'])
def admin_allow_instance():
    """An instance added to or taken off the federation page's allowlist, as that page's save does (sync_allowlist).
    The allowlist keeps no reason, and the instance federates by it only in the allowlist mode the page sets."""
    listed, domain, allow = _federation_list(allowlist_text(), arguments.fields(), 'allow')
    if allow:
        listed[domain] = ''
    else:
        listed.pop(domain, None)
    sync_allowlist(_as_text(listed), authorise_api_user(arguments.auth(), return_type='model'))
    return success()


@bp.route('/admin/tagline/list')
def list_taglines():
    """Always empty: PieFed has no taglines."""
    paging.arguments()
    return answer(paging.paged([], False))


@bp.route('/admin/tagline', methods=['POST', 'PUT', 'DELETE'])
@bp.route('/oauth_provider', methods=['POST', 'PUT', 'DELETE'])
@bp.route('/oauth/authenticate', methods=['POST'])
def admin_not_supported():
    """Not supported: PieFed has no taglines, and its OAuth logins are set in its configuration and run on the web."""
    raise Exception('not_supported')


def emoji_view(emoji) -> dict:
    """CustomEmojiView, from v3's (the site document's)."""
    lemmy = v3.emoji_view(emoji)
    custom = lemmy['custom_emoji']
    return {'custom_emoji': {'id': custom['id'], 'shortcode': custom['shortcode'], 'image_url': custom['image_url'],
                             'alt_text': custom['alt_text'], 'category': custom['category'],
                             'published_at': custom['published']},
            'keywords': lemmy['keywords']}


@bp.route('/custom_emoji/list')
def list_custom_emoji():
    """The site's custom emoji, as the site document lists them, of one category if asked."""
    emoji = Emoji.query.filter_by(instance_id=1)
    if request.args.get('category'):
        emoji = emoji.filter(func.lower(Emoji.category) == request.args['category'].strip().lower())
    return answer({'custom_emojis': [emoji_view(row) for row in emoji.order_by(Emoji.id)]})


@bp.route('/custom_emoji', methods=['POST'])
def create_custom_emoji():
    """Adds a custom emoji, for someone who may change the instance's settings."""
    v3.may_change_emoji()
    return answer({'custom_emoji': emoji_view(save_emoji(None, *v3.emoji_values(arguments.fields())))})


@bp.route('/custom_emoji', methods=['PUT'])
def edit_custom_emoji():
    """v3's edit, the emoji page's rules; what Lemmy 1.0 leaves out of an edit stays as it is."""
    v3.may_change_emoji()
    fields = arguments.fields()
    emoji = v3.an_emoji(fields)
    kept = {'category': emoji.category, 'image_url': emoji.url, 'keywords': (emoji.aliases or '').split()}
    return answer({'custom_emoji': emoji_view(save_emoji(emoji, *v3.emoji_values({**kept, **fields}, emoji)))})


@bp.route('/custom_emoji', methods=['DELETE'])
def delete_custom_emoji():
    """Deletes a custom emoji (v3's rules)."""
    v3.emoji_deleted()
    return success()
