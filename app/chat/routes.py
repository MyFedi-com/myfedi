from flask import request, flash, url_for, redirect, abort, make_response
from flask_babel import _
from flask_login import current_user
from sqlalchemy import desc, or_, select, text

from app.extensions import db
from app.chat import bp, membership
from app.chat.forms import AddReply, ReportConversationForm
from app.chat.util import send_message, pm_warnings
from app.constants import NOTIF_REPORT, SRC_WEB, REPORT_TYPE_MESSAGE
from app.local_only import refuses_remote_contact, remote_contact_refusal_message, without_hidden_conversations
from app.models import Site, User, Report, ChatMessage, Notification, Conversation, conversation_member, \
    Community, CommunityBan, ModLog, Instance
from app.shared.site import block_remote_instance
from app.shared.tasks import task_selector
from app.utils import recipients_for
from app.utils import render_template, login_required, trustworthy_account_required


from app.permissions import user_access
@bp.route('/chat', methods=['GET', 'POST'])
@bp.route('/chat/<int:conversation_id>', methods=['GET', 'POST'])
@login_required
def chat_home(conversation_id=None):
    form = AddReply()
    if form.validate_on_submit():
        if conversation_id is None:
            # this view is registered on /chat as well as /chat/<id>, and send_message
            # cannot look up a conversation that was never named
            return redirect(url_for('chat.empty'))
        if current_user.banned or not current_user.verified or not current_user.can_send_pm:
            return redirect(url_for('chat.denied'))
        conversation = db.session.get(Conversation, conversation_id) or abort(404)
        if not conversation.is_member(current_user):
            # unlike the GET path below, an admin may not write into a conversation
            # they are not part of
            abort(400)
        if any(refuses_remote_contact(current_user, member) for member in conversation.members):   # spec 3.4
            flash(remote_contact_refusal_message(), 'error')
            return redirect(url_for('chat.chat_home', conversation_id=conversation_id))
        send_message(form.message.data, conversation_id)
        return redirect(url_for('chat.chat_home', conversation_id=conversation_id, _anchor='message'))
    else:
        conversations = Conversation.query.join(conversation_member,
                                                conversation_member.c.conversation_id == Conversation.id). \
            filter(conversation_member.c.user_id == current_user.id). \
            filter(conversation_member.c.joined == True)
        conversations = without_hidden_conversations(conversations, Conversation.id). \
            order_by(desc(Conversation.updated_at)).limit(50).all()
        if conversation_id is None:
            if conversations:
                return redirect(url_for('chat.chat_home', conversation_id=conversations[0].id))
            else:
                return redirect(url_for('chat.empty'))
        else:
            conversation = db.session.get(Conversation, conversation_id) or abort(404)
            conversation.read = True
            if not user_access('read private messages', current_user.get_id()) and not conversation.is_member(current_user):
                abort(400)
            if conversations:
                messages = conversation.messages.order_by(ChatMessage.created_at).all()
                for message in messages:
                    if message.recipient_id == current_user.id:
                        message.read = True
            else:
                messages = []

            members = db.session.execute(text("SELECT user_id FROM conversation_member WHERE joined = :state AND conversation_id = :conversation_id"),
                                         {"state": True, "conversation_id": conversation_id}).all()
            
            if len(members) == 1:
                alone = True
            else:
                alone = False

            sql = f"UPDATE notification SET read = true WHERE url LIKE '/chat/{conversation_id}%' AND user_id = {current_user.id}"
            db.session.execute(text(sql))
            db.session.commit()
            current_user.unread_notifications = Notification.query.filter_by(user_id=current_user.id, read=False).count()
            db.session.commit()

            # each member's own state (spec 2026-11-10-pixelfed-app-design §6): requests listed apart, with Accept
            requests = set(db.session.execute(
                select(conversation_member.c.conversation_id).where(
                    conversation_member.c.user_id == current_user.id,
                    conversation_member.c.state == membership.REQUEST,
                    conversation_member.c.conversation_id.in_([c.id for c in conversations]))).scalars())
            mine = membership.member(conversation_id, current_user.id)
            for warning in pm_warnings(current_user, conversation.members):
                flash(warning, 'warning')

            return render_template('chat/conversation.html',
                                   title=_('Chat with %(name)s', name=conversation.member_names(current_user.id)),
                                   conversations=conversations, messages=messages, form=form, alone=alone,
                                   current_conversation=conversation_id, conversation=conversation,
                                   requests=requests, request_pending=bool(mine and mine.state == membership.REQUEST),
                                   muted=bool(mine and mine.muted))


@bp.route('/chat/<int:to>/new', methods=['GET', 'POST'])
@login_required
@trustworthy_account_required
def new_message(to):
    recipient = db.session.get(User, to) or abort(404)

    if refuses_remote_contact(current_user, recipient):   # spec 3.4: said here, not sent into the void
        flash(remote_contact_refusal_message(), 'error')
        return redirect(url_for('activitypub.user_profile', actor=recipient.link()))
    if not current_user.can_send_pm_to(recipient):
        return redirect(url_for('chat.denied'))
    
    if recipient.has_blocked_user(current_user.id) or current_user.has_blocked_user(recipient.id):
        return redirect(url_for('chat.blocked'))
    existing_conversation = Conversation.find_existing_conversation(recipient=recipient, sender=current_user)
    if existing_conversation:
        members = list(db.session.execute(text("SELECT user_id FROM conversation_member WHERE joined = :state AND conversation_id = :conversation_id"),
                                         {"state": True, "conversation_id": existing_conversation.id}).scalars())
        if current_user.id in members and recipient.id in members:
            return redirect(url_for('chat.chat_home', conversation_id=existing_conversation.id, _anchor='message'))
    form = AddReply()
    form.submit.label.text = _('Send')
    if form.validate_on_submit():
        if existing_conversation:
            # D748: one thread per pair - whoever left rejoins it, and its history is kept
            db.session.execute(text("UPDATE conversation_member SET joined = :state WHERE conversation_id = :conversation_id "
                                    "AND user_id IN (:sender_id, :recipient_id)"),
                               {"state": True, "conversation_id": existing_conversation.id,
                                "sender_id": current_user.id, "recipient_id": recipient.id})
            db.session.commit()
            conversation = existing_conversation
        else:   # a request, unless the recipient follows the sender (spec 2026-11-10-pixelfed-app-design §6)
            conversation = membership.start_conversation(current_user, recipient)
        send_message(form.message.data, conversation.id)
        return redirect(url_for('chat.chat_home', conversation_id=conversation.id, _anchor='message'))
    else:
        for warning in pm_warnings(current_user, [recipient]):
            flash(warning, 'warning')
        return render_template('chat/new_message.html', form=form,
                               title=_('New message to "%(recipient_name)s"', recipient_name=recipient.link()),
                               recipient=recipient,
                               )


@bp.route('/chat/denied', methods=['GET'])
@login_required
def denied():
    return render_template('chat/denied.html')


@bp.route('/chat/blocked', methods=['GET'])
@login_required
def blocked():
    return render_template('chat/blocked.html')


@bp.route('/chat/empty', methods=['GET'])
@login_required
def empty():
    return render_template('chat/empty.html')


@bp.route('/chat/ban_from_mod/<int:user_id>/<int:community_id>', methods=['GET'])
@login_required
def ban_from_mod(user_id, community_id):
    community = db.session.get(Community, community_id) or abort(404)
    if not (community.is_moderator() or community.is_owner() or
            user_access('administer all communities', current_user.get_id(), on=community)):
        abort(401)
    banned_user = db.session.get(User, user_id) or abort(404)
    active_ban = CommunityBan.query.filter_by(user_id=user_id, community_id=community_id).order_by(
        desc(CommunityBan.created_at)).first()
    user_link = 'u/' + banned_user.user_name
    past_bans = ModLog.query.filter(ModLog.community_id == community_id, ModLog.link == user_link,
                                    or_(ModLog.action == 'ban_user', ModLog.action == 'unban_user')).order_by(
        desc(ModLog.created_at))
    if active_ban:
        past_bans = past_bans.offset(1)
    # if active_ban and len(past_bans) > 1:
    # past_bans = past_bans
    return render_template('chat/ban_from_mod.html', active_ban=active_ban, past_bans=past_bans)


@bp.route('/chat/<int:conversation_id>/options', methods=['GET', 'POST'])
@login_required
def chat_options(conversation_id):
    conversation = db.session.get(Conversation, conversation_id) or abort(404)
    if not (user_access('read private messages', current_user.get_id()) or conversation.is_member(current_user)):
        abort(400)
    mine = membership.member(conversation.id, current_user.id)
    return render_template('chat/chat_options.html', conversation=conversation, muted=bool(mine and mine.muted))


def _set_own(conversation_id, **values):
    """The signed-in member's own state in a conversation they are in (spec 2026-11-10-pixelfed-app-design §6)."""
    mine = membership.member(conversation_id, current_user.id)
    if mine is None or not mine.joined:
        abort(404)
    membership.update_member(conversation_id, current_user.id, **values)
    return redirect(url_for('chat.chat_home', conversation_id=conversation_id))


@bp.route('/chat/<int:conversation_id>/accept', methods=['POST'])
@login_required
def chat_accept(conversation_id):
    """A message request accepted: its messages notify from now on, as answering it does."""
    return _set_own(conversation_id, state=membership.ACTIVE)


@bp.route('/chat/<int:conversation_id>/mute', methods=['POST'])
@login_required
def chat_mute(conversation_id):
    return _set_own(conversation_id, muted=True)


@bp.route('/chat/<int:conversation_id>/unmute', methods=['POST'])
@login_required
def chat_unmute(conversation_id):
    return _set_own(conversation_id, muted=False)


@bp.route('/chat/<int:conversation_id>/delete', methods=['POST'])
@login_required
def chat_delete(conversation_id):
    conversation = db.session.get(Conversation, conversation_id) or abort(404)
    if not (user_access('read private messages', current_user.get_id()) or conversation.is_member(current_user)):
        abort(403)  # D761: not a silent no-op that answers like a delete
    Report.query.filter(Report.suspect_conversation_id == conversation.id).delete()
    db.session.delete(conversation)
    db.session.commit()
    flash(_('Conversation deleted'))
    return redirect(url_for('chat.chat_home'))


@bp.route('/chat/<int:conversation_id>/leave', methods=['POST'])
@login_required
def chat_leave(conversation_id):
    conversation = db.session.get(Conversation, conversation_id) or abort(404)
    if conversation.is_member(current_user):
        # Leave conversation
        db.session.execute(text("UPDATE conversation_member SET joined = :state WHERE user_id = :person_id AND conversation_id = :conversation_id"),
                           {"state": False, "person_id": current_user.id, "conversation_id": conversation_id})
        db.session.commit()

        conversation.delete_if_abandoned()

    return redirect(url_for('chat.chat_home'))


@bp.route('/chat/<int:instance_id>/block_instance', methods=['POST'])
@login_required
def block_instance(instance_id):
    db.session.get(Instance, instance_id) or abort(404)   # as /instance/<id>/block: no instance, no block to add
    block_remote_instance(instance_id, SRC_WEB)
    if instance_id != current_user.instance_id:  # the viewer's own instance was refused with its own flash
        flash(_('Instance blocked.'))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url')

        # HX-Current-Url is optional; a caller who did not say where they are
        # cannot be sent back there
        if curr_url is None or "/chat/" in curr_url:
            resp.headers["HX-Redirect"] = url_for("main.index")
        else:
            resp.headers["HX-Redirect"] = curr_url

        return resp

    return redirect(url_for('chat.chat_home'))


@bp.route('/chat/<int:conversation_id>/report', methods=['GET', 'POST'])
@login_required
def chat_report(conversation_id):
    conversation = db.session.get(Conversation, conversation_id) or abort(404)
    if not (user_access('read private messages', current_user.get_id()) or conversation.is_member(current_user)):
        abort(400)
    form = ReportConversationForm()

    if form.validate_on_submit():
        targets_data = {'gen': '0', 'suspect_conversation_id': conversation.id, 'reporter_id': current_user.id}
        # D761: the source is the reported member's instance -- the member who is not the reporter -- None-safe
        reported = next((member for member in sorted(conversation.members, key=lambda m: m.id)
                         if member.id != current_user.id), None)
        report = Report(reasons=form.reasons_to_string(form.reasons.data),
                        description=form.description.data,
                        type=REPORT_TYPE_MESSAGE,
                        reporter_id=current_user.id,
                        suspect_conversation_id=conversation_id,
                        source_instance_id=reported.instance_id if reported else None,
                        targets=targets_data)
        db.session.add(report)
        db.session.commit()  # Need to commit to get an id

        # Add the report id to the targets data
        targets_data['report_id'] = report.id
        report.targets = targets_data

        # Notify site admin
        already_notified = set()
        for admin in recipients_for('administer all users'):   # a conversation has no domain
            if admin.id not in already_notified:
                notify = Notification(title='Reported conversation with user', url='/admin/reports',
                                      user_id=admin.id,
                                      author_id=current_user.id, notif_type=NOTIF_REPORT,
                                      subtype='chat_conversation_reported',
                                      targets=targets_data)
                db.session.add(notify)
                admin.unread_notifications += 1
        db.session.commit()

        # D761: flag the reported member's own messages to their instance
        if form.report_remote.data and reported is not None and not reported.is_local():
            summary = report.reasons
            if report.description:
                summary += ' - ' + report.description
            message_ap_ids = [message.ap_id for message in conversation.messages.order_by(ChatMessage.id)
                              if message.sender_id == reported.id and message.ap_id]
            task_selector('report_chat', user_id=current_user.id, reported_id=reported.id,
                          message_ap_ids=message_ap_ids, summary=summary)

        flash(_('This conversation has been reported, thank you!'))
        return redirect(url_for('chat.chat_home', conversation_id=conversation_id))
    elif request.method == 'GET':
        form.report_remote.data = True

    return render_template('chat/report.html', title=_('Report conversation'), form=form, conversation=conversation,

                           )


@bp.route('/chat/refresh-conversation/<int:conversation_id>')
@login_required
def chat_conversation(conversation_id):
    # reload a conversation when an SSE message arrives. See notifs.js
    conversation = db.session.get(Conversation, conversation_id) or abort(404)
    if user_access('read private messages', current_user.get_id()) or conversation.is_member(current_user):
        messages = conversation.messages.order_by(ChatMessage.created_at).all()
        for message in messages:
            if message.recipient_id == current_user.id:
                message.read = True
        # chat_home gets away without this because the notification sweep below it
        # commits; here nothing else does, and the marks would be discarded
        db.session.commit()

        return render_template('chat/_messages.html', messages=messages, current_user=current_user)
    else:
        return ''
