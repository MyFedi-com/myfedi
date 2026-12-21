"""An admin's decision on a registration application, for the web's queue, its bulk actions and every API that
decides one (alpha's, Lemmy's, and the apps' admin APIs): the same writes and the same modlog entry, whoever asks.
Apart from app.shared.admin, which reaches the admin pages' package: alpha's API, loaded early, calls these."""
from sqlalchemy import delete

from app.extensions import db
from app.email import send_registration_approved_email
from app.models import Notification, User, UserRegistration, utcnow
from app.permissions import home_domain_id
from app.utils import add_to_modlog, decrement_unread_counts, finalize_user_setup


def approve_registration(applicant: User, actor: User) -> bool:
    """Approve `applicant`'s waiting application as `actor`; False when none is waiting. The caller checks that
    `actor` may (user_access('approve registrations', on=applicant))."""
    registration = UserRegistration.query.filter_by(status=0, user_id=applicant.id).first()
    if not registration:
        return False
    registration.status = 1
    registration.approved_at = utcnow()
    registration.approved_by = actor.id
    db.session.commit()
    add_to_modlog('approve_registration', actor=actor, target_user=applicant, link=f'u/{applicant.link()}',
                  link_text=applicant.user_name)
    if applicant.verified:
        finalize_user_setup(applicant)
        send_registration_approved_email(applicant)   # renders under the applicant's home domain
    return True


def deny_registration(applicant: User, actor: User) -> bool:
    """Deny `applicant`'s waiting application as `actor` and remove the account; False when none is waiting."""
    registration = UserRegistration.query.filter_by(status=0, user_id=applicant.id).first()
    if not registration:
        return False
    # the account is deleted below, so the entry names it rather than pointing at it
    add_to_modlog('deny_registration', actor=actor, link_text=applicant.user_name,
                  site_domain_id=home_domain_id(applicant))
    db.session.delete(registration)
    # the notifications the application caused go with it, and each admin's unread count with them (D1360)
    notifications = db.session.execute(
        delete(Notification)
        .where(Notification.author_id == applicant.id)
        .returning(Notification.user_id, Notification.read)
    ).all()
    decrement_unread_counts([n.user_id for n in notifications if not n.read])
    # the account goes, so the name is free again
    applicant.deleted = True
    applicant.delete_dependencies()
    db.session.delete(applicant)
    db.session.commit()
    return True


def pending_application(applicant: User) -> bool:
    """Whether `applicant`'s registration application still waits for a decision."""
    return UserRegistration.query.filter_by(status=0, user_id=applicant.id).first() is not None
