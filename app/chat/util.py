from flask import flash, json
from flask_babel import _
from flask_login import current_user

from app.rfc3339 import utc_z
from app.extensions import db
from app.chat import membership
from app.activitypub.serializers.microblog import image_document
from app.activitypub.signature import send_post_request
from app.constants import NOTIF_MESSAGE, NOTIF_REPORT, REPORT_TYPE_MESSAGE, SRC_WEB
from app.federation_urls import activity_id, owner_base
from app.models import User, ChatMessage, File, Notification, Report, utcnow, Conversation, \
    chat_message_file, is_hosted_url, storable_alt_text
from app.shared.tasks import task_selector
from app.storefront_links import canonicalise_text
from app.utils import shorten_string, markdown_to_html, publish_sse_event, recipients_for


MAX_MESSAGE_PICTURES = 4   # /api/v2.1/config's direct_messages.max_media_attachments says so too


def attach_files(reply: ChatMessage, files: list | None) -> None:
    """`files` as the message's pictures, in that order."""
    if not files:
        return
    db.session.add_all(file for file in files if file.id is None)
    db.session.flush()
    db.session.execute(chat_message_file.insert(), [{'chat_message_id': reply.id, 'file_id': file.id,
                                                     'weight': weight} for weight, file in enumerate(files)])
    db.session.commit()
    db.session.refresh(reply)


def incoming_pictures(attachment) -> list[File]:
    """An incoming message's pictures (W1.4b2): its image attachments (an Image, or a Document of an image type),
    at most MAX_MESSAGE_PICTURES and over https only, as new Files naming them by address, with their alt text.
    Nothing is fetched here."""
    items = attachment if isinstance(attachment, list) else [attachment] if isinstance(attachment, dict) else []
    pictures = []
    for item in items:
        if not isinstance(item, dict):
            continue
        media = item.get('mediaType')
        if not (media.startswith('image/') if isinstance(media, str) else item.get('type') == 'Image'):
            continue
        url = item.get('url')
        url = url.get('href') if isinstance(url, dict) else url
        if not isinstance(url, str) or not url.startswith('https://') or len(url) > 1024 or is_hosted_url(url):
            continue   # a peer names its own pictures, never an address of ours (it would be shown as ours)
        pictures.append(File(source_url=url, alt_text=storable_alt_text(item.get('name'))))
        if len(pictures) == MAX_MESSAGE_PICTURES:
            break
    return pictures


def message_attachments(reply: ChatMessage) -> list[dict]:
    """A message's pictures as the object's attachment, one Document each, as a post's pictures go (W1.4b2)."""
    return [image_document(file, owner_base(reply.sender)) for file in reply.files if file.source_url]


def pm_warnings(user: User, recipients) -> list:
    # Warnings to show when composing a message
    warnings = []
    for recipient in recipients:
        if recipient.id == user.id:
            continue
        if not user.accepts_pm_from(recipient):
            warnings.append(_('You will not receive a reply from %(name)s while your "Accept private messages from" setting does not allow messages from them. You can change this in your settings.',
                              name=recipient.display_name()))
        # a remote recipient's "this instance" (1) is THEIR instance, which never includes us, while accepts_pm_from
        # reads 1 from this instance's side and would say a local sender is accepted
        if not recipient.is_local() and (recipient.accept_private_messages == 1 or
                                         not recipient.accepts_pm_from(user)):
            warnings.append(_('%(name)s will not receive your messages because they do not allow messages from your instance.',
                              name=recipient.display_name()))
    return warnings


def send_message(message: str, conversation_id: int, user: User = current_user, src=SRC_WEB,
                 files: list | None = None) -> ChatMessage:
    """`files`: the message's pictures, in order (W1.4b2), already the sender's uploads."""
    conversation = db.session.get(Conversation, conversation_id)
    base = owner_base(user)   # stored and federated: a local-only host's link names the sender's federating base
    message = canonicalise_text(message, base)
    reply = ChatMessage(sender_id=user.id, conversation_id=conversation.id,
                        body=message, body_html=markdown_to_html(message, link_base=base))
    conversation.updated_at = utcnow()
    db.session.add(reply)
    db.session.commit()
    attach_files(reply, files)
    membership.message_sent(conversation.id, user.id)
    for recipient in conversation.members:
        if recipient.id != user.id:
            reply.recipient_id = recipient.id
            reply.ap_id = f"{owner_base(reply)}/private_message/{reply.id}"   # the sender's domain (plan C3)
            db.session.commit()
            if recipient.is_local():
                publish_sse_event(f"messages:{recipient.id}", json.dumps({'conversation': conversation.id}))
                if not membership.notifies(conversation.id, recipient.id):   # a request of theirs, or muted
                    continue

                # Notify local recipient
                targets_data = {'gen': '0', 'conversation_id': conversation.id, 'message_id': reply.id}
                notify = Notification(title=shorten_string('New message from ' + user.display_name()),
                                      url=f'/chat/{conversation_id}#message_{reply.id}',
                                      user_id=recipient.id,
                                      author_id=user.id,
                                      notif_type=NOTIF_MESSAGE,
                                      subtype='chat_message',
                                      targets=targets_data)
                db.session.add(notify)
                recipient.unread_notifications += 1
                db.session.commit()
            else:
                if recipient.instance.software == "lemmy" or recipient.instance.software == "mbin":
                    ap_type = "ChatMessage"
                else:
                    ap_type = "Note"
                # Federate reply
                reply_json = {
                    "actor": user.public_url(),
                    "id": activity_id('create', user),
                    "object": {
                        "attributedTo": user.public_url(),
                        "content": reply.body_html,
                        "id": reply.ap_id,
                        "inReplyTo": conversation.last_ap_id(recipient.id),
                        "mediaType": "text/html",
                        "published": utc_z(utcnow()),  # Lemmy is inconsistent with the date format they use
                        "to": [
                            recipient.public_url()
                        ],
                        "type": ap_type
                    },
                    "to": [
                        recipient.public_url()
                    ],
                    "type": "Create"
                }
                if recipient.instance.software != "lemmy" and recipient.instance.software != "piefed":
                    reply_json['object']['tag'] = [
                        {
                            "href": recipient.public_url(),
                            "name": recipient.mention_tag(),
                            "type": "Mention"
                        }
                    ]
                attachments = message_attachments(reply)
                if attachments:
                    reply_json['object']['attachment'] = attachments
                send_post_request(recipient.ap_inbox_url, reply_json, user.private_key,
                                  user.public_url() + '#main-key')

    return reply


def chat_message_ap_object(reply: ChatMessage, recipient: User) -> dict:
    """The ActivityPub object a DM is federated as in an Update: what update_message pushes and what
    /private_message/<id> serves (S3.5), so a fetched message and an edited one cannot differ. send_message keeps
    its own builder for the original Create."""
    ap_type = "ChatMessage" if recipient.instance.software in ("lemmy", "mbin") else "Note"
    obj = {
        "attributedTo": reply.sender.public_url(),
        "content": reply.body_html,
        "id": reply.ap_id,
        "mediaType": "text/html",
        "published": utc_z(reply.created_at),
        "to": [recipient.public_url()],
        "type": ap_type
    }
    if recipient.instance.software != "lemmy" and recipient.instance.software != "piefed":
        obj['tag'] = [
            {
                "href": recipient.public_url(),
                "name": recipient.mention_tag(),
                "type": "Mention"
            }
        ]
    attachments = message_attachments(reply)
    if attachments:
        obj['attachment'] = attachments
    return obj


def update_message(reply: ChatMessage):
    user = reply.sender
    recipient = db.session.get(User, reply.recipient_id) if reply.recipient_id else None
    if recipient is None:  # D761: recipient_id is nullable; nobody to tell
        return
    conversation_id = reply.conversation_id

    if recipient.is_local():
        if not membership.notifies(conversation_id, recipient.id):   # a request of theirs, or muted: as send_message
            return
        # Notify local recipient
        targets_data = {'gen': '0', 'conversation_id': conversation_id, 'message_id': reply.id}
        notify = Notification(title=shorten_string('Updated message from ' + user.display_name()),
                              url=f'/chat/{conversation_id}#message_{reply.id}',
                              user_id=recipient.id,
                              author_id=user.id,
                              notif_type=NOTIF_MESSAGE,
                              subtype='chat_message',
                              targets=targets_data)
        db.session.add(notify)
        recipient.unread_notifications += 1
        db.session.commit()
    else:
        # Federate reply
        reply_json = {
            "actor": user.public_url(),
            "id": activity_id('update', user),
            "object": {**chat_message_ap_object(reply, recipient), "updated": utc_z(reply.edited_at)},
            "to": [recipient.public_url()],
            # an edit is an Update, as app/shared/tasks/notes.py:187 and
            # app/shared/tasks/pages.py:252 both have it
            "type": "Update"
        }
        send_post_request(recipient.ap_inbox_url, reply_json, user.private_key,
                                  user.public_url() + '#main-key')


def report_conversation(conversation: Conversation, reporter: User, reasons: str, description: str,
                        forward: bool) -> Report:
    """A report of `conversation` by `reporter`, one of its members, to the site's user administrators. `forward` also
    flags the reported member's own messages to their server (D761)."""
    targets_data = {'gen': '0', 'suspect_conversation_id': conversation.id, 'reporter_id': reporter.id}
    # D761: the source is the reported member's instance -- the member who is not the reporter -- None-safe
    reported = next((member for member in sorted(conversation.members, key=lambda m: m.id)
                     if member.id != reporter.id), None)
    report = Report(reasons=reasons, description=description, type=REPORT_TYPE_MESSAGE, reporter_id=reporter.id,
                    suspect_conversation_id=conversation.id,
                    source_instance_id=reported.instance_id if reported else None, targets=targets_data)
    db.session.add(report)
    db.session.commit()  # Need to commit to get an id

    report.targets = {**targets_data, 'report_id': report.id}
    for admin in recipients_for('administer all users'):   # a conversation has no domain
        db.session.add(Notification(title='Reported conversation with user', url='/admin/reports', user_id=admin.id,
                                    author_id=reporter.id, notif_type=NOTIF_REPORT,
                                    subtype='chat_conversation_reported', targets=report.targets))
        admin.unread_notifications += 1
    db.session.commit()

    if forward and reported is not None and not reported.is_local():
        summary = f'{reasons} - {description}' if description else reasons
        message_ap_ids = [message.ap_id for message in conversation.messages.order_by(ChatMessage.id)
                          if message.sender_id == reported.id and message.ap_id]
        task_selector('report_chat', user_id=reporter.id, reported_id=reported.id, message_ap_ids=message_ap_ids,
                      summary=summary)
    return report
