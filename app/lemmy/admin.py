"""An admin's part of Lemmy's API: registration applications, admins, purging, every upload and the custom emoji. Each
needs what its web page needs (RBAC, app/permissions.py), and writes through the code that page runs: alpha's
registration handlers, the roles module, the admin pages' deletions, the post page's purges and the emoji page's save.
Lemmy 1.0's admin routes (app.lemmy.v4.admin) call the same functions."""
from flask import jsonify
from marshmallow import EXCLUDE
from sqlalchemy import desc, or_

from app.extensions import db
from app.activitypub.util import custom_emoji_view
from app.admin.community_deletion import schedule_deletion
from app.admin.routes import delete_user_account
from app.api.alpha.schema import GetRegistrationList, RegistrationApproveRequest
from app.api.alpha.utils.admin import get_registration_list, put_registration_approve
from app.api.alpha.utils.found import a_community, a_person, a_post, a_reply
from app.api.alpha.views import registration_view, user_view
from app.lemmy import arguments, bp, shapes
from app.lemmy.account import media_view
from app.local_only import found_here, without_local_only_actors
from app.models import Emoji, File, Role, RoleGrant, Site, User, UserRegistration, user_file
from app.permissions import domain_clause, domains_for, may_act_on_user
from app.roles import RoleError, grant_role, revoke_grant
from app.shared.post import may_purge_post, purge_post
from app.shared.reply import may_purge_reply, purge_reply
from app.shared.site import delete_emoji, save_emoji
from app.federation_urls import federating_storefront
from app.storefront import domain_base_url
from app.utils import authorise_api_user, user_access

MEDIA_LISTED = 100
EMOJI_LENGTHS = {'token': 20, 'url': 1024, 'aliases': 100, 'category': 20}  # the emoji page's (EmojiForm)


def _integer(fields: dict, name: str) -> int:
    """A required integer field; raises invalid_request for one missing or of another type, true and false included."""
    value = fields.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Exception('invalid_request')
    return value


def _registrations(user):
    """The pending applications `user` approves (alpha's rule: 'approve registrations', on the domains of the
    applicants' homes), none hidden here; None for someone who approves none."""
    domains = domains_for('approve registrations', user.id)
    if domains is not None and not domains:
        return None
    return without_local_only_actors(UserRegistration.query.join(User, User.id == UserRegistration.user_id)
                                     .filter(domain_clause(User.site_domain_id, domains)), User, True)


def pending_application_count(user) -> int:
    """The applications waiting for `user` to approve them: zero for someone who approves none, so a badge never
    errs."""
    pending = _registrations(user)
    return 0 if pending is None else pending.filter(UserRegistration.status == 0).count()


@bp.route('/api/v3/admin/registration_application/count')
def registration_application_count():
    """Jerboa's admin badge, on every start."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    return jsonify(registration_applications=pending_application_count(user))


def application_parts(alpha: dict, registration) -> tuple:
    """What a RegistrationApplicationView is made of, in either version: alpha's application, the application itself,
    the applicant's account and alpha's Person, and whoever approved it (alpha's Person, or None)."""
    user = registration.user
    return alpha, registration, user, user_view(user, variant=1), alpha.get('approved_by')


def _application_view(alpha: dict, registration) -> dict:
    """RegistrationApplicationView of one of alpha's applications."""
    return shapes.registration_application_view(*application_parts(alpha, registration))


def latest_application(user_id: int):
    """The account's newest registration application, or None."""
    return UserRegistration.query.filter_by(user_id=user_id).order_by(desc(UserRegistration.id)).first()


def applications(query: dict) -> list:
    """Alpha's list for `query` (`unread_only`, `page`, `limit`), its permission check with it, as (alpha's
    application, the application) each; Lemmy lists every application unless asked for the unread."""
    raw = dict(query)
    raw['pending_only'] = raw.pop('unread_only', 'false')
    alpha = get_registration_list(arguments.auth(), GetRegistrationList().load(raw, unknown=EXCLUDE))
    return [(row, latest_application(row['user_id'])) for row in alpha['registrations']]


@bp.route('/api/v3/admin/registration_application/list')
def registration_applications():
    """The applications the admin may decide, by page."""
    return jsonify(registration_applications=[_application_view(*row) for row in
                                              applications(arguments.query(('unread_only', 'page', 'limit')))])


def application_of_person():
    """A person's latest application, for someone who may approve it (alpha's check for approving it); one outside
    the domains they approve for is none of theirs, the same answer as none at all."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if _registrations(user) is None:
        raise Exception('not_an_admin')
    person_id = arguments.query(('person_id',)).get('person_id', '')
    applicant = found_here(User, int(person_id)) if person_id.isdigit() else None
    registration = latest_application(applicant.id) if applicant is not None else None
    if registration is None or not user_access('approve registrations', user.id, on=applicant):
        raise Exception('couldnt_find_registration_application')
    return registration


@bp.route('/api/v3/admin/registration_application')
def registration_application():
    """One person's latest application."""
    registration = application_of_person()
    return jsonify(registration_application=_application_view(registration_view(registration), registration))


def application_decided() -> tuple:
    """Alpha's approval or denial of the application `id` names: its view's parts, taken before a denial (which
    deletes the account, alpha's), and the reason given for a denial."""
    fields = arguments.fields()
    registration = db.session.get(UserRegistration, _integer(fields, 'id'))
    if registration is None:
        raise Exception('couldnt_find_registration_application')
    data = RegistrationApproveRequest().load({'user_id': registration.user_id, 'approve': fields.get('approve')},
                                             unknown=EXCLUDE)
    if data['approve']:
        put_registration_approve(arguments.auth(), data)
        return application_parts(registration_view(registration), registration), None
    authorise_api_user(arguments.auth())
    parts = application_parts(registration_view(registration), registration)
    put_registration_approve(arguments.auth(), data)
    return parts, fields.get('deny_reason')


@bp.route('/api/v3/admin/registration_application/approve', methods=['PUT'])
def approve_registration_application():
    """Approves or denies an application. PieFed stores no reason for a denial, so the one given is only echoed."""
    parts, deny_reason = application_decided()
    view = shapes.registration_application_view(*parts)
    if deny_reason is not None:
        view['registration_application']['deny_reason'] = deny_reason
    return jsonify(registration_application=view)


def admins_now(viewer_id: int) -> list:
    """Every admin, as alpha's PersonView (variant 2), read now rather than from the request's start (g.admin_ids),
    as a change was just made."""
    admins = User.query.filter_by(deleted=False, banned=False).filter(
        or_(User.roles.any(Role.built_in.is_(True)), User.id == 1)).order_by(User.id)
    return [user_view(user=admin.id, variant=2, user_id=viewer_id) for admin in admins]


def _admins(viewer_id: int) -> list:
    """Every admin as Lemmy's PersonView, the answer to a change of admins."""
    return [shapes.person_view(view) for view in admins_now(viewer_id)]


def admin_changed():
    """The Admin role granted or revoked, as the admin roles page does (only an admin may; nobody revokes their own).
    Returns the admin who changed it."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    person = a_person(_integer(fields, 'person_id'))
    if not isinstance(fields.get('added'), bool):
        raise Exception('invalid_request')
    if not user.is_admin():
        raise Exception('not_an_admin')
    role = Role.query.filter_by(built_in=True).first()
    try:
        if fields['added']:
            grant_role(user, person, role)
        else:
            grant = RoleGrant.query.filter_by(user_id=person.id, role_id=role.id).first()
            if grant is None:
                raise Exception('couldnt_update_user')
            revoke_grant(user, grant)
    except RoleError:
        raise Exception('couldnt_update_user')
    return user


@bp.route('/api/v3/admin/add', methods=['POST'])
def add_admin():
    """Makes a person an admin, or takes the role away."""
    return jsonify(admins=_admins(admin_changed().id))


def person_purged() -> None:
    """Deletes the account as the admin users page does (only by someone who may act on it there; never the first
    account)."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    person = a_person(_integer(arguments.fields(), 'person_id'))
    if person.id == 1 or not may_act_on_user(user, person, 'administer all users'):
        raise Exception('not_an_admin')
    delete_user_account(person, user)


@bp.route('/api/v3/admin/purge/person', methods=['POST'])
def purge_person():
    """Lemmy's purge of a person: their account is deleted."""
    person_purged()
    return jsonify(success=True)


def community_purged() -> None:
    """Deletes the community as its admin page does: hidden now and deleted for good after the grace period."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    community = a_community(_integer(fields, 'community_id'))
    if not user_access('administer communities pages', user.id, on=community):
        raise Exception('not_an_admin')
    schedule_deletion(community, user, fields.get('reason') or '')


@bp.route('/api/v3/admin/purge/community', methods=['POST'])
def purge_community():
    """Lemmy's purge of a community."""
    community_purged()
    return jsonify(success=True)


def post_purged() -> None:
    """Purges a post as its page does: only one already deleted, and only by someone who may."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    post = a_post(_integer(arguments.fields(), 'post_id'))
    if not post.deleted:
        raise Exception('couldnt_update_post')
    if not may_purge_post(post, user):
        raise Exception('not_a_mod_or_admin')
    purge_post(post)


@bp.route('/api/v3/admin/purge/post', methods=['POST'])
def purge_a_post():
    """Lemmy's purge of a post."""
    post_purged()
    return jsonify(success=True)


def comment_purged() -> None:
    """Purges a comment as the post page does: only one already deleted and without replies, and only by someone who
    may."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    reply = a_reply(_integer(arguments.fields(), 'comment_id'))
    if not reply.deleted or reply.has_replies():
        raise Exception('couldnt_update_comment')
    if not may_purge_reply(reply, user):
        raise Exception('not_a_mod_or_admin')
    purge_reply(reply)


@bp.route('/api/v3/admin/purge/comment', methods=['POST'])
def purge_a_comment():
    """Lemmy's purge of a comment."""
    comment_purged()
    return jsonify(success=True)


def all_media(page: int, per_page: int) -> tuple[list, bool]:
    """Every upload, as the admin media page lists them ('manage media'), none of an account hidden here: a page of
    (url, alpha's Person, owner id), and whether there is a page after it."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if not user_access('manage media', user.id):
        raise Exception('not_an_admin')
    files = without_local_only_actors(File.query.join(user_file, user_file.c.file_id == File.id)
                                      .join(User, User.id == user_file.c.user_id), User)
    files = files.with_entities(File, User.id).order_by(desc(File.id)).limit(per_page + 1) \
        .offset((page - 1) * per_page).all()
    return [(file.source_url, user_view(user=owner_id, variant=1), owner_id)
            for file, owner_id in files[:per_page] if file.source_url], len(files) > per_page


@bp.route('/api/v3/admin/list_all_media')
def list_all_media():
    """Every member's uploads, MEDIA_LISTED a page."""
    page = arguments.query(('page',)).get('page', '1')
    page = int(page) if page.isdigit() and int(page) > 0 else 1
    return jsonify(images=[media_view(*row) for row in all_media(page, MEDIA_LISTED)[0]])


def may_change_emoji():
    """Raises not_an_admin unless the person may change the instance's settings, which the emoji page needs too. Call it
    before any write of an emoji."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if not user_access('change instance settings', user.id):
        raise Exception('not_an_admin')


def emoji_values(fields: dict, emoji=None) -> tuple:
    """CreateCustomEmoji's or EditCustomEmoji's fields as the emoji page's: a token is the shortcode between colons,
    the keywords its aliases. PieFed keeps no alt text: an emoji's is its shortcode."""
    shortcode = fields.get('shortcode', emoji.token.strip(':') if emoji is not None else None)
    category, url = fields.get('category'), fields.get('image_url')
    keywords = fields.get('keywords', [])
    if not isinstance(shortcode, str) or not shortcode.strip(': ') or not isinstance(category, str) \
            or not category.strip() or not isinstance(url, str) or not isinstance(keywords, list) \
            or not all(isinstance(keyword, str) for keyword in keywords):
        raise Exception('invalid_request')
    values = {'token': f":{shortcode.strip(': ')}:", 'url': url, 'category': category.strip(),
              'aliases': ' '.join(keyword.strip() for keyword in keywords if keyword.strip())}
    if any(len(values[name]) > length for name, length in EMOJI_LENGTHS.items()):
        raise Exception('invalid_request')
    return values['token'], values['url'], values['category'], values['aliases']


def emoji_view(emoji) -> dict:
    """Lemmy 0.19's CustomEmojiView, as the site document shows the emoji (on the storefront it is read from)."""
    site = db.session.get(Site, 1)
    published = shapes.timestamp(site.created_at if site is not None else None)
    return custom_emoji_view(emoji, domain_base_url(federating_storefront()), published)


@bp.route('/api/v3/custom_emoji', methods=['POST'])
def create_custom_emoji():
    """Adds a custom emoji."""
    may_change_emoji()
    return jsonify(custom_emoji=emoji_view(save_emoji(None, *emoji_values(arguments.fields()))))


def an_emoji(fields: dict):
    """The emoji the request's `id` names; raises not_found for none."""
    emoji = db.session.get(Emoji, _integer(fields, 'id'))
    if emoji is None:
        raise Exception('not_found')
    return emoji


def emoji_edited():
    """Saves the emoji edit a request carries, after its permission check: the emoji."""
    may_change_emoji()
    fields = arguments.fields()
    emoji = an_emoji(fields)
    return save_emoji(emoji, *emoji_values(fields, emoji))


@bp.route('/api/v3/custom_emoji', methods=['PUT'])
def edit_custom_emoji():
    """Changes a custom emoji."""
    return jsonify(custom_emoji=emoji_view(emoji_edited()))


def emoji_deleted() -> None:
    """Deletes the emoji a request names, after its permission check, for v3 and v4."""
    may_change_emoji()
    delete_emoji(an_emoji(arguments.fields()))


@bp.route('/api/v3/custom_emoji/delete', methods=['POST'])
def delete_custom_emoji():
    """Deletes a custom emoji."""
    emoji_deleted()
    return jsonify(success=True)
