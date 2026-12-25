"""PieFed's notifications that have a Mastodon form, and its name for each (plan W1.2): read by the notifications list
(app.mastodon.notifications) and by Web Push (app.push_delivery). Imports nothing of the API's routes.

KINDS names every kind the website's notifications page lists (C2S stage 24, spec 2026-12-24-c2s-notification-kinds-design
W1): what the owner's C2S notifications collection calls each, and what a Web Push payload names as `piefed_kind`."""
from app.constants import NOTIF_ANSWER, NOTIF_BAN, NOTIF_COMMUNITY, NOTIF_DEFAULT, NOTIF_FEED, NOTIF_FOLLOW, \
    NOTIF_FOLLOW_REQUEST, NOTIF_MENTION, NOTIF_MESSAGE, NOTIF_MODERATION, NOTIF_NEW_MOD, NOTIF_NEW_POST, NOTIF_POST, \
    NOTIF_REGISTRATION, NOTIF_REMINDER, NOTIF_REPLY, NOTIF_REPORT, NOTIF_REPORT_ESCALATION, NOTIF_TOPIC, NOTIF_UNBAN, \
    NOTIF_USER

POST_TYPES = (NOTIF_USER, NOTIF_COMMUNITY, NOTIF_TOPIC, NOTIF_FEED)
COMMENT_TYPES = (NOTIF_POST, NOTIF_REPLY)
TYPES = {**{kind: 'status' for kind in POST_TYPES}, **{kind: 'mention' for kind in COMMENT_TYPES},
         NOTIF_MENTION: 'mention', NOTIF_FOLLOW: 'follow', NOTIF_FOLLOW_REQUEST: 'follow_request',
         NOTIF_MESSAGE: 'mention'}   # a chat message, a direct status to the app (app.mastodon.chats)

KINDS = {NOTIF_POST: 'comment', NOTIF_REPLY: 'reply', NOTIF_MENTION: 'mention', NOTIF_FOLLOW: 'follow',
         NOTIF_FOLLOW_REQUEST: 'follow_request', NOTIF_USER: 'post_by_person', NOTIF_COMMUNITY: 'post_in_community',
         NOTIF_TOPIC: 'post_in_topic', NOTIF_FEED: 'post_in_topic', NOTIF_MESSAGE: 'message', NOTIF_BAN: 'ban',
         NOTIF_UNBAN: 'unban', NOTIF_NEW_MOD: 'new_moderator', NOTIF_MODERATION: 'moderation', NOTIF_ANSWER: 'answer',
         NOTIF_REMINDER: 'reminder', NOTIF_REPORT: 'report', NOTIF_REPORT_ESCALATION: 'report_escalation',
         NOTIF_REGISTRATION: 'registration', NOTIF_NEW_POST: 'post_to_approve',
         NOTIF_DEFAULT: 'other'}   # a row of no kind, which the website lists by its text and link
