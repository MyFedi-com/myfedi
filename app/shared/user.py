from datetime import timedelta

from flask import abort, flash, current_app
from flask_babel import _
from flask_login import current_user
from sqlalchemy import text

from app import plugins
from app.extensions import db, cache
from app.atproto import actors as atproto_actors
from app.atproto import identity as atproto_identity
from app.constants import *
from app.local_only import REMOTE_CONTACT_REFUSAL, found_here, hidden_here, refuses_remote_contact
from app.onion import has_real_ip
from app.models import UserBlock, NotificationSubscription, User, UserFollower, Notification, BotChallenge, \
    Conversation, UserMute, utcnow, Instance, Report
from app.shared.tasks import task_selector
from app.user.utils import purge_user_then_delete, purge_remote_user_then_delete
from app.utils import authorise_api_user, record_ip_ban, blocked_users, render_template, add_to_modlog, gibberish, user_access, \
    recipients_for
from app.permissions import holds_any_grant, may_ban
import app.activitypub.signature as ap_signature   # the modules: app.activitypub.util reaches this one (cycle)
import app.activitypub.util as ap_util
import app.chat.util as chat_util
import app.federation_urls as federation_urls
import app.extensions as app_pkg
from app.activitypub import inboxes


# only called from API for now, but can be called from web using [un]block_another_user(user.id, SRC_WEB)

# user_id: the local, logged-in user
# person_id: the person they want to block

def block_another_user(person_id, src, auth=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
    else:
        user_id = current_user.id

    if user_id == person_id:
        if src == SRC_API:
            raise Exception('cannot_block_self')
        else:
            flash(_('You cannot block yourself.'), 'error')
            return

    # Every role counts: reading one user_role row let a multi-role admin be blocked
    person = db.session.get(User, person_id)
    if person is not None and holds_any_grant(person.id):
        if src == SRC_API:
            raise Exception('cannot_block_admin_or_staff')
        else:
            flash(_('You cannot block admin or staff.'), 'error')
            return

    existing_block = db.session.query(UserBlock).filter_by(blocker_id=user_id, blocked_id=person_id).first()
    if not existing_block:
        block = UserBlock(blocker_id=user_id, blocked_id=person_id)
        db.session.add(block)
        db.session.execute(
            text('DELETE FROM "notification_subscription" WHERE entity_id = :current_user AND user_id = :user_id'),
            {'current_user': user_id, 'user_id': person_id})
        db.session.commit()

        cache.delete_memoized(blocked_users, user_id)
        atproto_identity.blocked(user_id, person)   # an ATProto account is blocked on Bluesky too, by the identity

    # Nothing to fed? (Lemmy doesn't federate anything to the blocked person)

    if src == SRC_API:
        return user_id
    else:
        return  # let calling function handle confirmation flash message and redirect


def unblock_another_user(person_id, src, auth=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
    else:
        user_id = current_user.id

    if user_id == person_id:
        if src == SRC_API:
            raise Exception('cannot_unblock_self')
        else:
            flash(_('You cannot unblock yourself.'), 'error')
            return

    existing_block = db.session.query(UserBlock).filter_by(blocker_id=user_id, blocked_id=person_id).first()
    if existing_block:
        db.session.delete(existing_block)
        db.session.commit()

        cache.delete_memoized(blocked_users, user_id)
        atproto_identity.blocked(user_id, db.session.get(User, person_id))

    # Nothing to fed? (Lemmy doesn't federate anything to the unblocked person)

    if src == SRC_API:
        return user_id
    else:
        return  # let calling function handle confirmation flash message and redirect


def subscribe_user(person_id: int, subscribe, src, auth=None):
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id
    person = db.session.query(User).filter_by(id=person_id, banned=False).first()
    if person is None or hidden_here(person, True):   # an account hidden here is as one nobody holds
        abort(404)

    if src == SRC_WEB:
        subscribe = False if person.notify_new_posts(user_id) else True

    existing_notification = NotificationSubscription.query.filter_by(entity_id=person_id, user_id=user_id,
                                                                     type=NOTIF_USER).first()
    if subscribe == False:
        if existing_notification:
            db.session.delete(existing_notification)
            db.session.commit()
        else:
            msg = 'A subscription for this user did not exist.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))

    else:
        if existing_notification:
            msg = 'A subscription for this user already existed.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))
        else:
            if person.id == user_id:
                msg = 'Target must be a another user.'
                if src == SRC_API:
                    raise Exception(msg)
                else:
                    flash(_(msg))
            elif person.has_blocked_user(user_id):
                msg = 'This user has blocked you.'
                if src == SRC_API:
                    raise Exception(msg)
                else:
                    flash(_(msg))
            else:
                new_notification = NotificationSubscription(name=person.display_name(), user_id=user_id,
                                                            entity_id=person_id, type=NOTIF_USER)
                db.session.add(new_notification)
                db.session.commit()

    if src == SRC_API:
        return user_id
    else:
        return render_template('user/_notification_toggle.html', user=person)


def ban_user(input, src, auth=None, quiet=False):
    """Ban an account, from the website or an API, and delete its content when asked to; 403 unless the banner may.
    Only the website's ban form asks whether to purge the CDN too. Every other caller must have it purged, or an edge
    goes on serving what was deleted. `quiet`: no flash per account, for a bulk ban that sums them up itself."""
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
        to_ban: User = db.session.get(User, input['person_id'])
        purge_content = input['purge_content']
        ban_ip_address = input['ban_ip_address']
        reason = input['reason']
        expires_at = input.get('expires_at', None)
        flush_cdn = True
    else:
        user = current_user
        to_ban = db.session.get(User, input.person_id)
        purge_content = input.purge.data
        ban_ip_address = input.ip_address.data
        reason = input.reason.data
        expires_at = getattr(input, 'expires_at', None)
        flush_cdn = input.flush.data
    if to_ban is None or not may_ban(user, to_ban):
        abort(403)
    to_ban.deleted_by = user.id
    to_ban.banned = True
    to_ban.banned_until = expires_at  # null == permanent ban
    db.session.commit()

    flashing = src == SRC_WEB and not quiet
    # Purge content
    if purge_content:
        if flashing:
            if to_ban.is_instance_admin():
                flash(_('Purged user was a remote instance admin.'), 'warning')
            if holds_any_grant(to_ban.id):
                flash(_('Purged user with role permissions.'), 'warning')

        # federate deletion
        if to_ban.is_local():
            purge_user_then_delete(to_ban.id, flush=flush_cdn)
            if flashing:
                flash(_('%(actor)s has been banned, deleted and all their content deleted. This might take a few minutes.',
                        actor=to_ban.display_name()))
        else:
            purge_remote_user_then_delete(to_ban.id, flush=flush_cdn)
            if flashing:
                flash(_('%(actor)s has been banned, deleted and all their content deleted.', actor=to_ban.display_name()))

        add_to_modlog('delete_user', actor=user, target_user=to_ban, reason=reason,
                      link_text=to_ban.display_name(), link=to_ban.link(), remove_data=True)
    else:
        add_to_modlog('ban_user', actor=user, target_user=to_ban, reason=reason,
                      link_text=to_ban.display_name(), link=to_ban.link(), remove_data=False)

        if flashing:
            if to_ban.is_instance_admin():
                flash(_('Banned user was a remote instance admin.'), 'warning')
            if holds_any_grant(to_ban.id):
                flash(_('Banned user with role permissions.'), 'warning')
            else:
                flash(_('%(actor)s has been banned.', actor=to_ban.display_name()))

    # IP address ban
    if ban_ip_address and has_real_ip(to_ban):
        record_ip_ban(to_ban.ip_address, reason)   # a blocklist's row for it becomes the ban's

    task_selector('ban_from_site', user_id=to_ban.id, mod_id=user.id, expiry=expires_at, reason=reason, remove_data=purge_content)

    # Fire plugin hook for ban
    plugins.fire_hook("ban_user", to_ban)


def unban_user(input, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
        to_unban: User = db.session.get(User, input['person_id'])
    else:
        user = current_user
        to_unban: User = db.session.get(User, input['person_id'])

    to_unban.banned = False
    to_unban.deleted = False
    to_unban.banned_until = None
    db.session.commit()

    task_selector('unban_from_site', user_id=to_unban.id, mod_id=user.id, expiry=None,
                  reason='')

    add_to_modlog('unban_user', actor=user, target_user=to_unban, link_text=to_unban.display_name(), link=to_unban.link())


def follow_user(follow_id: int, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    to_follow: User = found_here(User, follow_id)
    if to_follow is None:   # nobody's, or hidden here: one answer
        raise Exception('user not found')
    follow_user_as(user, to_follow)


def follow_user_as(user: User, to_follow: User):
    """`user` (local) follows `to_follow`: the row, the counts, a local target's notification, a remote one's Follow.
    Also called with no request user, for an account move (move_account_followers)."""
    if refuses_remote_contact(user, to_follow):
        raise Exception(REMOTE_CONTACT_REFUSAL)
    follow_id = to_follow.id

    already = db.session.query(UserFollower).filter(UserFollower.local_user_id == user.id,
                                                    UserFollower.remote_user_id == follow_id,
                                                    UserFollower.is_inward == False,
                                                    UserFollower.is_accepted.is_not(False)).first()
    if already:
        return

    # pending is None, as the column says: a remote follow until its Accept arrives, or a manual approval
    is_accepted = None
    atproto = atproto_actors.is_atproto(to_follow)   # a Bluesky follow is accepted here at once (no ActivityPub)
    if atproto or (to_follow.is_local() and to_follow.ap_manually_approves_followers is not True):
        is_accepted = True
        user.num_following += 1
        to_follow.num_followers += 1

    # A refused follow may be retried; the new request replaces the refusal
    db.session.query(UserFollower).filter_by(local_user_id=user.id, remote_user_id=follow_id, is_inward=False,
                                             is_accepted=False).delete()
    db.session.add(UserFollower(local_user_id=user.id, remote_user_id=follow_id, is_accepted=is_accepted, is_inward=False))
    db.session.commit()

    if to_follow.is_local():
        if is_accepted is None:
            targets_data = {'gen': '0',
                            'author_id': user.id,
                            'author_user_name': user.stored_link()}
            new_notification = Notification(title=_('Someone wants to follow you'), url=f"/user/{user.id}",
                                            user_id=to_follow.id, author_id=user.id,
                                            notif_type=NOTIF_FOLLOW,
                                            subtype='new_follower',
                                            targets=targets_data)
        else:
            targets_data = {'gen': '0',
                            'author_id': user.id,
                            'author_user_name': user.stored_link()}
            new_notification = Notification(title=_('You have a new follower'), url=f"/user/{user.id}",
                                            user_id=to_follow.id, author_id=user.id,
                                            notif_type=NOTIF_FOLLOW,
                                            subtype='new_follower',
                                            targets=targets_data)
        db.session.add(new_notification)
        to_follow.unread_notifications += 1
        db.session.commit()

    elif atproto:
        atproto_actors.followed(user.id, follow_id)
        atproto_identity.followed(user.id, to_follow)   # with an identity, a follow on Bluesky too
    else:
        task_selector('follow_user', to_follow_id=follow_id, user_id=user.id)


def unfollow_user(follow_id: int, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    to_unfollow: User = found_here(User, follow_id)
    if to_unfollow is None:   # nobody's, or hidden here: one answer
        raise Exception('user not found')
    unfollow_user_as(user, to_unfollow)


def unfollow_user_as(user: User, to_unfollow: User):
    """`user` (local) stops following `to_unfollow`: the row, the counts, and a remote one's Undo."""
    follow_id = to_unfollow.id
    removed = db.session.execute(text(
        'DELETE FROM "user_follower" WHERE local_user_id = :local_user_id AND remote_user_id = :remote_user_id AND is_inward is false RETURNING is_accepted'),
            {'local_user_id': user.id, 'remote_user_id': to_unfollow.id}).scalars().all()
    if any(removed):  # only an accepted follow was counted
        user.num_following -= 1
        to_unfollow.num_followers -= 1
    db.session.commit()

    if atproto_actors.is_atproto(to_unfollow):
        atproto_identity.followed(user.id, to_unfollow)   # the identity's follow, if it made one, goes
    elif not to_unfollow.is_local():
        task_selector('unfollow_user', to_follow_id=follow_id, user_id=user.id)
    else:
        db.session.execute(text(
            'DELETE FROM "user_follow_request" WHERE user_id = :user_id AND follow_id = :follow_id'),
                {'user_id': user.id, 'follow_id': to_unfollow.id})
        db.session.commit()


def move_account_followers(old: User, new: User) -> int:
    """An account moved from `old` to `new` (an ActivityPub Move, verified by the caller): each local user who followed
    `old` follows `new` instead. Returns how many follows moved. A follower `new` refuses contact with keeps neither
    follow; one who already follows `new` just drops `old`.

    As in Mastodon's own move, a block is never overridden: a follower who blocks `new` or its server, or whom `new`
    blocks, still follows `old`, and a banned or deleted `new` moves nobody.
    """
    if new.banned or new.deleted:
        return 0
    followers = db.session.query(User).join(UserFollower, UserFollower.local_user_id == User.id).filter(
        UserFollower.remote_user_id == old.id, UserFollower.is_inward == False,
        UserFollower.is_accepted.is_not(False), User.deleted == False, User.banned == False).all()
    moved = 0
    for follower in followers:
        if follower.id == new.id:
            continue
        if follower.has_blocked_user(new.id) or follower.has_blocked_instance(new.instance_id) or \
                new.has_blocked_user(follower.id):
            continue
        try:
            follow_user_as(follower, new)
            moved += 1
        except Exception as refusal:   # e.g. REMOTE_CONTACT_REFUSAL: the old follow still goes
            current_app.logger.info('account move: %s not moved to %s: %s', follower.id, new.id, refusal)
        unfollow_user_as(follower, old)
    return moved


def bot_challenge_user(user_id: int, src, auth=None):

    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    recipient = db.session.get(User, user_id)
    existing_challenge = BotChallenge.query.filter(BotChallenge.user_id == user_id).first()
    if existing_challenge:
        if existing_challenge.is_a_bot is False:
            raise Exception('This person has already responded to the challenge')
        uuid = existing_challenge.uuid
    else:
        uuid = gibberish(49)

    conversation = Conversation(user_id=user.id)
    conversation.members.append(recipient)
    conversation.members.append(user)
    db.session.add(conversation)
    db.session.commit()

    challenge_text = """Hi there,

We noticed some unusual behaviour coming from your account and are starting to wonder if it is a bot or a human or a mixture.

If you are NOT using scripts, LLMs or other automation to create posts, please visit this link:

"""
    challenge_text += f"{current_app.config['SERVER_URL']}/botchallenge/{uuid}\n\n"
    challenge_text += "If this account is run by a bot, in part or fully, do nothing and we will automatically flag it as a reposter / bot. If you'd rather not click the link, just reply to this message and I'll do it for you.\n\nThank you"
    chat_util.send_message(challenge_text, conversation.id, user)

    if existing_challenge is None:
        db.session.add(BotChallenge(user_id=recipient.id, sent_by=user.id, uuid=uuid))
        db.session.commit()


def follow_requests_of(user: User) -> list:
    """The people asking to follow `user` whose request is still open, but those who blocked `user` (the web follow
    requests page's list)."""
    return db.session.query(User).join(UserFollower, User.id == UserFollower.remote_user_id) \
        .outerjoin(UserBlock, (User.id == UserBlock.blocker_id) & (UserFollower.local_user_id == UserBlock.blocked_id)) \
        .filter((UserFollower.local_user_id == user.id) & (UserBlock.id == None)) \
        .filter(UserFollower.is_accepted == None, UserFollower.is_inward == True) \
        .all()


def answer_follow_request(user: User, requester_id: int, accept: bool) -> bool:
    """Accept or reject `requester_id`'s request to follow `user`, telling a remote requester's server (Accept or
    Reject). False when there is no such request. What the web follow requests page and the Mastodon API both do."""
    requester = db.session.get(User, requester_id)
    follow_request = UserFollower.query.filter(UserFollower.local_user_id == user.id,
                                               UserFollower.remote_user_id == requester_id,
                                               UserFollower.is_inward == True).first()
    if follow_request is None or requester is None:
        return False
    # a rejection is False, as the column says ("None = request sent. True = accepted. False = Rejected")
    follow_request.is_accepted = accept
    db.session.commit()
    _answer_follow(user, requester, accept)
    return True


def _answer_follow(user: User, requester: User, accept: bool) -> None:
    """A remote requester's server told of `user`'s Accept or Reject of its Follow; Bluesky asks no answer, and a local
    requester has none to get."""
    if not requester.is_local() and not atproto_actors.is_atproto(requester):
        answer = {"@context": ap_signature.default_context(),
                  "actor": user.public_url(),
                  "to": [requester.public_url()],
                  "object": {"actor": requester.public_url(), "to": None, "object": user.public_url(),
                             "type": "Follow", "id": federation_urls.activity_id('follow', user, gibberish(32))},
                  "type": "Accept" if accept else "Reject",
                  "id": federation_urls.activity_id('accept' if accept else 'reject', user, gibberish(32))}
        ap_signature.send_post_request(inboxes.follow_answer_inbox(requester), answer, user.private_key,
                                       f"{user.public_url()}#main-key")


def remove_follower(user: User, follower_id: int) -> bool:
    """`follower_id` no longer follows `user` (Mastodon's remove_from_followers): the row of their follow goes, whether
    accepted or still asked, and the counts with it. A remote follower's server is told by a Reject of the Follow, as
    for a refused request (`_answer_follow`). False when they do not follow `user`, or are nobody here (hidden here: one
    answer)."""
    follower = found_here(User, follower_id)
    if follower is None or follower.id == user.id:
        return False
    outward = UserFollower.query.filter(UserFollower.local_user_id == follower.id,
                                        UserFollower.remote_user_id == user.id, UserFollower.is_inward == False,
                                        UserFollower.is_accepted.is_not(False)).all()
    inward = UserFollower.query.filter(UserFollower.local_user_id == user.id,
                                       UserFollower.remote_user_id == follower.id, UserFollower.is_inward == True,
                                       UserFollower.is_accepted.is_not(False)).all()
    if not outward and not inward:
        return False
    for row in outward:   # a local follower's follow: counted only once accepted, as unfollow_user_as uncounts it
        if row.is_accepted:
            follower.num_following -= 1
            user.num_followers -= 1
        db.session.delete(row)
    for row in inward:
        db.session.delete(row)
    if outward:
        db.session.execute(text('DELETE FROM "user_follow_request" WHERE user_id = :user_id AND follow_id = :follow_id'),
                           {'user_id': follower.id, 'follow_id': user.id})
    db.session.commit()
    if inward:
        _answer_follow(user, follower, False)
    return True


def muted_ids(user_id: int, notifications_only: bool = False) -> list[int]:
    """The accounts `user_id` has muted now (an expired mute counts no more), only those whose notifications they
    muted too when `notifications_only` says so."""
    mutes = db.session.query(UserMute.muted_id).filter(UserMute.muter_id == user_id).filter(
        (UserMute.expires_at == None) | (UserMute.expires_at > utcnow()))
    if notifications_only:
        mutes = mutes.filter(UserMute.notifications == True)
    return [muted for muted, in mutes]


def mute_user(person_id: int, notifications: bool, duration_seconds: int, src, auth=None):
    """Mute `person_id` for `auth`'s person: their content leaves the muter's timelines (and, with `notifications`,
    their notifications), for `duration_seconds` (0: until unmuted). Muting again replaces the mute."""
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id
    if user_id == person_id:
        raise Exception('cannot_mute_self')
    if found_here(User, person_id) is None:
        raise Exception('user not found')
    expires = utcnow() + timedelta(seconds=duration_seconds) if duration_seconds else None
    mute = UserMute.query.filter_by(muter_id=user_id, muted_id=person_id).first()
    if mute is None:
        mute = UserMute(muter_id=user_id, muted_id=person_id)
        db.session.add(mute)
    mute.notifications, mute.expires_at = notifications, expires
    db.session.commit()
    return user_id


def unmute_user(person_id: int, src, auth=None):
    """Take back `mute_user`'s mute of `person_id`; nothing to take back changes nothing. Returns the muter's id."""
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id
    UserMute.query.filter_by(muter_id=user_id, muted_id=person_id).delete()
    db.session.commit()
    return user_id


def file_user_report(reporter: User, person: User, reasons: str, description: str, title: str = 'Reported user',
                     status: int = REPORT_STATE_NEW, more: dict | None = None) -> Report:
    """Record a report by `reporter` on the account `person` and tell the site's user administrators, whose notice shows
    a `title` other than the default. `more` joins the report's targets. The caller has checked that it may be made:
    `report_user` for an app, app.shared.site_moderation for a domain's own admin."""
    source_instance = db.session.get(Instance, person.instance_id) if person.instance_id else None
    targets_data = {'gen': '0', 'suspect_user_id': person.id, 'suspect_user_user_name': person.stored_link(),
               'source_instance_id': person.instance_id,
               'source_instance_domain': source_instance.domain if source_instance else None,
               'reporter_id': reporter.id, 'reporter_user_name': reporter.stored_link(),
               'reasons': reasons, 'description': description, **(more or {})}
    report = Report(reasons=reasons[:255], description=description[:255], type=REPORT_TYPE_USER,
                    reporter_id=reporter.id, suspect_user_id=person.id, source_instance_id=reporter.instance_id,
                    targets=targets_data, status=status)
    db.session.add(report)
    db.session.commit()   # its id, for the targets
    report.targets = {**targets_data, 'report_id': report.id}
    for admin in recipients_for('administer all users', on=person):
        db.session.add(Notification(title=title, url='/admin/reports', user_id=admin.id,
                                    author_id=reporter.id, notif_type=NOTIF_REPORT, subtype='user_reported',
                                    targets=report.targets))
        admin.unread_notifications += 1
    person.reports += 1
    db.session.commit()
    return report


def report_user(person: User, reasons: str, description: str, src, auth=None, forward: bool = False) -> Report:
    """A report on `person` (not on a post or comment of theirs) from an app, as the web's report form makes one
    (app.user.routes.report_profile): the site's user administrators are told. Refused: oneself, someone banned, and
    someone the moderators already assessed (their `reports` is -1). `forward` tells a remote person's server too."""
    reporter = authorise_api_user(auth, return_type='model')
    if person.id == reporter.id:
        raise Exception('cannot_report_self')
    if person.banned:
        raise Exception('user_banned')
    if person.reports == -1:
        raise Exception('already_assessed')
    report = file_user_report(reporter, person, reasons, description)
    if forward:
        forward_person_report(report, person)
    return report


def forward_person_report(report: Report, person: User) -> None:
    """Tells a remote person's server of a report on them, as the reporter asked; nothing for a local person."""
    if not person.is_local():
        summary = f'{report.reasons} - {report.description}' if report.description else report.reasons
        task_selector('report_person', user_id=report.reporter_id, reported_id=person.id, summary=summary)


def delete_notifications(user: User, notifications) -> None:
    """`user`'s own `notifications` deleted, their unread count kept with them: the web's delete of one notification
    (app.user.routes.notification_delete), and a Mastodon app's dismiss and clear."""
    for notification in notifications:
        if not notification.read:
            user.unread_notifications -= 1
        db.session.delete(notification)
    db.session.commit()

