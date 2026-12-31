"""Web Push delivery, clearnet only: a new notification added through a SQLAlchemy session, whatever made it, is pushed
to its person's subscriptions (app.mastodon.push).

Session listeners note the new notifications at a flush, queue a task for them after the commit and drop them on a
rollback. The task sends each to the subscriptions that want it, where the notifications list would show it on the
token's domain (app.mastodon.notifications.shown), and forgets a subscription its push service answers 404 or 410 for.
What became of each is logged at INFO: ids, kinds, counts and HTTP statuses, never a title, body, person or endpoint.
"""
import json

from flask import current_app, g
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app import webpush
from app.activitypub.person import conversation_url
from app.constants import NOTIF_MESSAGE
from app.extensions import celery, db
import app.mastodon.notifications as notifications_gate
from app.mastodon.chats import find_chat
from app.mastodon.kinds import KINDS, TYPES
from app.models import Notification, OAuthToken, PushSubscription, User, UserFollower
from app.oauth_server.tokens import usable_token
from app.storefront import domain_base_url, domain_for_host
from app.utils import get_task_session, patch_db_session

_PENDING = 'push_notification_ids'


@event.listens_for(Session, 'after_flush')
def _note_new_notifications(session, flush_context):
    """At a flush, keep the ids of the new notifications to push. They are not queued yet: the transaction may still
    roll back.
    """
    new = [row for row in session.new if isinstance(row, Notification) and row.notif_type in KINDS]
    if not new:
        return
    subscribed = set(session.execute(select(PushSubscription.user_id).where(
        PushSubscription.user_id.in_({row.user_id for row in new}))).scalars())
    if subscribed:
        session.info.setdefault(_PENDING, set()).update(row.id for row in new if row.user_id in subscribed)


@event.listens_for(Session, 'after_commit')
def _push_after_commit(session):
    """Once the notifications are committed, and so a worker can read them, queue their delivery."""
    ids = session.info.pop(_PENDING, None)
    if ids:
        queue_push(sorted(ids))


@event.listens_for(Session, 'after_rollback')
def _forget_on_rollback(session):
    """Drop the ids of notifications that will never exist."""
    session.info.pop(_PENDING, None)


def queue_push(notification_ids: list[int]) -> None:
    """Always a Celery task, never the work itself: this runs inside the commit that made the notifications, whose
    session can emit no more SQL, and the delivery reads through the session (app.utils.patch_db_session)."""
    current_app.logger.info('web push queued for notifications %s', notification_ids)
    push_task.delay(notification_ids)


@celery.task
def push_task(notification_ids: list[int]):
    """`deliver`, in the background."""
    with current_app.app_context():
        deliver(notification_ids)


def _follows(follower_id: int, followed_id: int) -> bool:
    """Whether one account follows the other, by an accepted follow."""
    return UserFollower.query.filter(UserFollower.local_user_id == follower_id,
                                     UserFollower.remote_user_id == followed_id, UserFollower.is_inward == False,
                                     UserFollower.is_accepted == True).first() is not None


def _wanted(subscription: PushSubscription, notification: Notification) -> bool:
    """Whether the subscription asked for this kind of notification, from this author. One that asked for `piefed` wants
    every kind; any other, the kinds with a Mastodon name whose alert it set.
    """
    if not subscription.alerts.get('piefed') and not subscription.alerts.get(TYPES.get(notification.notif_type)):
        return False
    policy, author_id = subscription.policy, notification.author_id
    if policy == 'none':
        return False
    if policy == 'followed':
        return author_id is not None and _follows(notification.user_id, author_id)
    if policy == 'follower':
        return author_id is not None and _follows(author_id, notification.user_id)
    return True


def _clearnet_domain(token: OAuthToken | None):
    """The domain a token was issued on, if it may push: unrevoked, still its person's, and not an onion."""
    if token is None or token.revoked_at is not None or not usable_token(token):
        return None
    domain = domain_for_host(token.domain)
    return domain if domain is not None and not domain.is_onion else None


def message(notification: Notification, base: str) -> bytes:
    """The payload Mastodon's apps read, its icon an absolute URL on `base`, the token's domain, and `piefed_kind`,
    every kind's own name: a kind with no Mastodon name, sent only where `piefed` was asked, goes by it. Such a kind
    names nobody, as the notifications collection's Object for it does: not the moderator who banned, nor the person who
    reported.
    """
    named = notification.author_id and notification.notif_type in TYPES
    author = db.session.get(User, notification.author_id) if named else None
    icon = (author.avatar_image() or '') if author is not None else ''
    payload = {'access_token': '', 'preferred_locale': 'en', 'notification_id': str(notification.id),
               'notification_type': TYPES.get(notification.notif_type, KINDS[notification.notif_type]),
               'piefed_kind': KINDS[notification.notif_type],
               'title': author.display_name() if author is not None else '', 'body': notification.title or '',
               'icon': base + icon if icon.startswith('/') else icon}
    return json.dumps(payload | _conversation(notification)).encode()


def _conversation(notification: Notification) -> dict:
    """For a direct message's notification, where it was written: `piefed_conversation`, its conversation's address as
    the person's conversations collection names it, and `piefed_message`, the message's read position there, as the
    conversation's items give it. Empty for any other kind, or a message not found (docs/superpowers/specs/
    2026-12-31-c2s-push-conversation-design.md)."""
    if notification.notif_type != NOTIF_MESSAGE:
        return {}
    message = find_chat((notification.targets or {}).get('message_id'))
    person = db.session.get(User, notification.user_id)
    if message is None or message.conversation_id is None or person is None:
        return {}
    address = conversation_url(person, message.conversation_id)
    return {'piefed_conversation': address, 'piefed_message': f'{address}#{message.id}'}


def _told_on(domain, notification: Notification) -> bool:
    """Whether the notifications list would tell its person of `notification` on `domain` (the same gate,
    app.mastodon.notifications.shown, asked in a request to that domain: what is hidden, readable and muted there)."""
    with current_app.test_request_context(base_url=domain_base_url(domain)):
        g.storefront = domain
        return bool(notifications_gate.shown([notification], notification.user_id))


def deliver(notification_ids: list[int]) -> None:
    """Push the notifications now, each to the subscriptions that want it. For `push_task`: it makes network requests
    and commits.
    """
    session = get_task_session()
    try:
        with patch_db_session(session):
            for notification_id in notification_ids:
                notification = session.get(Notification, notification_id)
                if notification is None:
                    _log(notification_id, 'not found')
                    continue
                if notification.notif_type not in KINDS:
                    _log(notification_id, f'kind {notification.notif_type} is not pushed')
                    continue
                _deliver(session, notification)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _log(notification_id: int, outcome: str) -> None:
    """One INFO line on what became of a notification: an id and an outcome, never its content."""
    current_app.logger.info('web push for notification %s: %s', notification_id, outcome)


def _deliver(session, notification: Notification) -> None:
    """Sends `notification` to the subscriptions that want it, and logs what became of each."""
    counts = dict.fromkeys(('sent', 'refused', 'failed', 'forgotten', 'unusable', 'unwanted', 'hidden'), 0)
    refusals = []
    by_domain = {}   # each token's own domain decides what may be told there
    subscriptions = session.query(PushSubscription).filter_by(user_id=notification.user_id).all()
    for subscription in subscriptions:
        domain = _clearnet_domain(session.get(OAuthToken, subscription.token_id))
        if domain is None:
            counts['unusable'] += 1
        elif not _wanted(subscription, notification):
            counts['unwanted'] += 1
        else:
            by_domain.setdefault(domain.domain, (domain, []))[1].append(subscription)
    for domain, wanting in by_domain.values():
        if not _told_on(domain, notification):
            counts['hidden'] += len(wanting)
            continue
        base = domain_base_url(domain)
        for subscription in wanting:
            try:
                status = webpush.send(subscription.endpoint, subscription.p256dh, subscription.auth,
                                      message(notification, base), base)
            except Exception:   # one push service down must not keep the rest from theirs
                current_app.logger.warning('web push to a subscription failed', exc_info=True)
                counts['failed'] += 1
                continue
            if status in (404, 410):
                counts['forgotten'] += 1
                session.delete(subscription)
                session.commit()
            elif 200 <= status < 300:
                counts['sent'] += 1
            else:   # no delivery: a push service accepts with 201 (RFC 8030 §5)
                counts['refused'] += 1
                refusals.append(status)
    statuses = f" (HTTP {', '.join(str(status) for status in sorted(set(refusals)))})" if refusals else ''
    told = ', '.join(f'{count} {what}{statuses if what == "refused" else ""}' for what, count in counts.items() if count)
    _log(notification.id, f'{KINDS[notification.notif_type]}, {len(subscriptions)} subscriptions: {told or "none"}')
