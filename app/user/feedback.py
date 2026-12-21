"""The feedback form in a member's settings: a bug report, a feature request or a suggestion, sent as a one-way direct
message to the site's admin. The member is thanked and told that an admin will message them if more is needed: no
reply is expected, though the message stays in the member's own chats as a record, where an admin can answer it."""
from flask import current_app, flash, redirect, url_for
from flask_babel import _
from flask_login import current_user
from sqlalchemy import text

from app.extensions import db, limiter
from app.branding import current_branding
from app.chat.util import send_message
from app.models import Conversation, Site, User
from app.user import bp
from app.user.forms import FeedbackForm
from app.utils import login_required, render_template

KIND_HEADINGS = {
    'bug': 'Bug report',
    'feature': 'Feature request',
    'improvement': 'Suggested improvement',
}


def feedback_recipients(sender: User) -> list[User]:
    """The admins who could receive `sender`'s feedback, the longest-standing first: every admin but the sender, and
    but a deleted or banned account (g.admin_ids always names user 1, whatever became of it)."""
    return sorted((admin for admin in Site.admins() if admin.id != sender.id and not admin.deleted and not admin.banned),
                  key=lambda admin: admin.id)


def feedback_text(kind: str, message: str) -> str:
    """The direct message the admin receives. In English, as other messages the site sends admins are: the admin
    reads it, whatever language the sender uses the site in."""
    return (f"**Feedback: {KIND_HEADINGS[kind]}**\n\n{message.strip()}\n\n---\n\n"
            "*Sent with the feedback form in settings. The sender was told that an admin will message them if more "
            "information is needed.*")


def _conversation_with(sender: User, admin: User) -> Conversation:
    """The pair's conversation, both members rejoined (one thread per pair, D748), or a new one. Made as the bot challenge's are, active for both, so the admin is notified rather than sent a request."""
    existing = Conversation.find_existing_conversation(recipient=admin, sender=sender)
    if existing:
        db.session.execute(text("UPDATE conversation_member SET joined = true WHERE conversation_id = :conversation_id "
                                "AND user_id IN (:sender_id, :admin_id)"),
                           {'conversation_id': existing.id, 'sender_id': sender.id, 'admin_id': admin.id})
        db.session.commit()
        return existing
    conversation = Conversation(user_id=sender.id)
    conversation.members.append(admin)
    conversation.members.append(sender)
    db.session.add(conversation)
    db.session.commit()
    return conversation


def send_feedback(sender: User, kind: str, message: str) -> bool:
    """Send `sender`'s feedback to the first admin who has not blocked them. False when the site has no admin to
    send it to but the sender. Feedback every admin has blocked the sender from is dropped (and logged), and is
    still True, so the form never tells a member that they are blocked."""
    admins = feedback_recipients(sender)
    if not admins:
        return False
    admin = next((admin for admin in admins if not admin.has_blocked_user(sender.id)), None)
    if admin is None:
        current_app.logger.info('feedback from user %s dropped: every admin has blocked them', sender.id)
        return True
    send_message(feedback_text(kind, message), _conversation_with(sender, admin).id, sender)
    return True


@bp.route('/user/settings/feedback', methods=['GET', 'POST'])
@login_required
@limiter.limit('10 per hour', methods=['POST'], key_func=lambda: f'feedback:{current_user.id}')
def user_feedback():
    form = FeedbackForm()
    if form.validate_on_submit():
        if current_user.banned or not current_user.verified or not current_user.can_send_pm:
            # the chat's own gate (chat_home): an admin's "no messages" for this member holds here too
            flash(_('Your account cannot send messages, so it cannot send feedback.'), 'error')
            return redirect(url_for('user.user_feedback'))
        if send_feedback(current_user, form.kind.data, form.message.data):
            flash(_('Thank you for your feedback. Your feedback is a gift. If we need more information, an admin will '
                    'direct message you. No one from %(site_name)s will ever ask you for your password.',
                    site_name=current_branding().name))
            return redirect(url_for('user.user_feedback'))
        flash(_('There is no admin to send feedback to.'), 'error')
    return render_template('user/feedback.html', title=_('Feedback'), form=form)
