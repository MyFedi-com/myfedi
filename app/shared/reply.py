from __future__ import annotations

from flask import current_app, flash, abort
from flask_babel import _, force_locale, gettext
from flask_login import current_user
from sqlalchemy import text
from sqlalchemy.orm.exc import NoResultFound

from app.permissions import user_access
import app.extensions as app_pkg
from app.extensions import db, limiter
from app.atproto import identity as atproto_identity
from app.constants import *
from app.federation_urls import object_base, owner_base
from app.models import Notification, NotificationSubscription, Post, PostReply, PostReplyBookmark, PostReplyVote, \
    Report, Site, User, utcnow, Instance, votes_cast_today
from app.onion import apply_audit
from app.onion_account import audit_ip
from app.shared.new_content import new_reply
from app.shared.tasks import task_selector
from app.visibility import post_title_for
from app.utils import recipients_for
from app.utils import render_template, authorise_api_user, shorten_string, \
    piefed_markdown_to_lemmy_markdown, markdown_to_html, add_to_modlog, can_create_post_reply, \
    can_upvote, can_downvote, get_recipient_language, user_ip_banned, ip_address, can_moderate


def vote_for_reply(reply_id: int, vote_direction, federate: bool, emoji: str | None, src, auth=None):
    if emoji is not None and len(emoji) > EMOJI_MAX_LENGTH:
        abort(400)
    if src == SRC_API:
        reply = db.session.query(PostReply).filter_by(id=reply_id).one()
        user = authorise_api_user(auth, return_type='model')
        if vote_direction == 'upvote' and not can_upvote(user, reply.community):
            return user.id
        elif vote_direction == 'downvote' and not can_downvote(user, reply.community):
            return user.id
        elif vote_direction == 'reversal':
            # 'reversal' names no permission of its own -- it undoes whichever vote
            # already exists -- so the gate is the permission that would have cast
            # that vote. Without this arm both tests above are false for a reversal
            # and the call reaches reply.vote() with no permission check at all, which
            # let a user the community had banned from voting withdraw an existing
            # vote (and, with an emoji, rewrite it) through the API.
            existing_vote = db.session.query(PostReplyVote).filter_by(
                user_id=user.id, post_reply_id=reply_id).first()
            if existing_vote:
                if existing_vote.effect > 0 and not can_upvote(user, reply.community):
                    return user.id
                if existing_vote.effect < 0 and not can_downvote(user, reply.community):
                    return user.id
    else:
        reply = db.session.get(PostReply, reply_id) or abort(404)
        user = current_user

    if user.banned or user_ip_banned():
        abort(403)

    # D1306. `vote_for_post` gates its web path with these two and this function
    # gated only its API path, so every permission they carry was enforced on
    # posts and unenforced on comments for anybody using the site in a browser:
    # a community that accepts no downvotes took them, a voter the community had
    # banned kept voting, and so did a user whose reputation or attitude had put
    # voting out of reach.
    #
    # It sits BELOW the ban refusal, where `vote_for_post` has it above: a
    # banned user is refused with 403 rather than handed the buttons back
    # unchanged, which says what happened, and `can_upvote` is false for them
    # too so the order is what decides which answer they get.
    if src == SRC_WEB:
        refused = (vote_direction == 'upvote' and not can_upvote(user, reply.community)) or (
                vote_direction == 'downvote' and not can_downvote(user, reply.community))
        if vote_direction == 'reversal':
            # The API arm's reversal gate above, for the URL's direction segment (D408).
            existing_vote = db.session.query(PostReplyVote).filter_by(
                user_id=user.id, post_reply_id=reply_id).first()
            if existing_vote:
                refused = (existing_vote.effect > 0 and not can_upvote(user, reply.community)) or (
                        existing_vote.effect < 0 and not can_downvote(user, reply.community))
        if refused:
            return render_template('post/_comment_voting_buttons.html', comment=reply,
                                   recently_upvoted_replies=[], recently_downvoted_replies=[],
                                   community=reply.community)

    if votes_cast_today(user.id) >= current_app.config['VOTE_QUOTA']:
        abort(429)

    undo = reply.vote(user, vote_direction, emoji)

    task_selector('vote_for_reply', user_id=user.id, reply_id=reply_id, vote_to_undo=undo,
                  vote_direction=vote_direction, federate=federate, emoji=emoji)
    atproto_identity.voted(user.id, reply, public=federate)   # a public upvote of an ATProto reply is a like there

    if src == SRC_API:
        return user.id
    else:
        recently_upvoted = []
        recently_downvoted = []
        if vote_direction == 'upvote' and undo is None:
            recently_upvoted = [reply_id]
        elif vote_direction == 'downvote' and undo is None:
            recently_downvoted = [reply_id]

        return render_template('post/_comment_voting_buttons.html', comment=reply,
                               recently_upvoted_replies=recently_upvoted,
                               recently_downvoted_replies=recently_downvoted,
                               community=reply.community)


def bookmark_reply(reply_id: int, src, auth=None):
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id

    # D1125. Its post-level twin wrote to `read_posts` before checking, and
    # answered a foreign-key violation for an id that does not resolve; this
    # one simply inserted a bookmark pointing at nothing. Both ends now raise
    # what the web routes already catch.
    if db.session.get(PostReply, reply_id) is None:
        raise NoResultFound

    existing_bookmark = PostReplyBookmark.query.filter_by(post_reply_id=reply_id, user_id=user_id).first()
    if not existing_bookmark:
        db.session.add(PostReplyBookmark(post_reply_id=reply_id, user_id=user_id))
        db.session.commit()
    else:
        msg = 'This comment has already been bookmarked.'
        if src == SRC_API:
            raise Exception(msg)
        else:
            flash(_(msg))

    if src == SRC_API:
        return user_id


def remove_bookmark_reply(reply_id: int, src, auth=None):
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id

    if db.session.get(PostReply, reply_id) is None:  # D1125
        raise NoResultFound

    existing_bookmark = PostReplyBookmark.query.filter_by(post_reply_id=reply_id, user_id=user_id).first()
    if existing_bookmark:
        db.session.delete(existing_bookmark)
        db.session.commit()
    else:
        msg = 'This comment was not bookmarked.'
        if src == SRC_API:
            raise Exception(msg)
        else:
            flash(_(msg))

    if src == SRC_API:
        return user_id


def subscribe_reply(reply_id: int, subscribe, src, auth=None):
    reply = db.session.query(PostReply).filter_by(id=reply_id, deleted=False).join(Post, Post.id == PostReply.post_id).filter_by(deleted=False).one()
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id

    if src == SRC_WEB:
        subscribe = False if reply.notify_new_replies(user_id) else True

    existing_notification = NotificationSubscription.query.filter_by(entity_id=reply_id, user_id=user_id,
                                                                     type=NOTIF_REPLY).first()
    if subscribe == False:
        if existing_notification:
            db.session.delete(existing_notification)
            db.session.commit()
        else:
            msg = 'A subscription for this comment did not exist.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))

    else:
        if existing_notification:
            msg = 'A subscription for this comment already existed.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))
        else:
            new_notification = NotificationSubscription(name=shorten_string(_('Replies to my comment on %(post_title)s',
                                                                              post_title=post_title_for(reply.post, user_id))),
                                                        user_id=user_id, entity_id=reply_id,
                                                        type=NOTIF_REPLY)
            db.session.add(new_notification)
            db.session.commit()

    if src == SRC_API:
        return user_id
    else:
        return render_template('post/_reply_notification_toggle.html', comment={'comment': reply})


def extra_rate_limit_check(user):
    """
    The plan for this function is to do some extra limiting for an author who passes the rate limit for the route
    but who's comments are really unpopular and are probably spam
    """
    return False


def make_reply(input, post, parent_id, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
        if extra_rate_limit_check(user):
            raise Exception('rate_limited')
        content = input['body']
        notify_author = input['notify_author']
        language_id = input['language_id']
        distinguished = input['distinguished'] if 'distinguished' in input else False
        answer = False
    else:
        user = current_user
        content = input.body.data
        notify_author = input.notify_author.data
        language_id = input.language_id.data
        distinguished = input.distinguished.data
        answer = False

    if user.banned or user_ip_banned():
        raise Exception('You are not permitted to comment in this community')

    # D551: the same predicate edit_reply asks before applying distinguished
    if not can_moderate(post.community, user):
        distinguished = False

    if parent_id:
        parent_reply = db.session.query(PostReply).filter_by(id=parent_id).one()
        if parent_reply.author.has_blocked_user(user.id) or parent_reply.author.has_blocked_instance(user.instance_id):
            raise Exception('The author of the parent reply has blocked the author or instance of the new reply.')
        if not parent_reply.replies_enabled:
            raise Exception('This comment cannot be replied to.')
    else:
        parent_reply = None

    if post.author.has_blocked_user(user.id) or post.author.has_blocked_instance(user.instance_id):
        raise Exception('The author of the parent post has blocked the author or instance of the new reply.')

    if not can_create_post_reply(user, post.community):
        raise Exception('You are not permitted to comment in this community')

    # WEBFORM would call 'make_reply' in a try block, so any exception from 'new' would bubble-up for it to handle
    base = owner_base(user)   # the author's domain names the comment (plan C3)
    reply = new_reply(user, post, in_reply_to=parent_reply, body=piefed_markdown_to_lemmy_markdown(content, base),
                          body_html=markdown_to_html(content, link_base=base), notify_author=notify_author,
                          language_id=language_id, distinguished=distinguished, answer=answer)
    if src == SRC_API and input.get('content_warning'):   # before it federates (Mastodon's spoiler_text, plan W1.3)
        reply.content_warning = input['content_warning'].strip()[:CONTENT_WARNING_MAX] or None   # the APIs refuse longer

    user.language_id = language_id
    apply_audit(user, 'ip_address', audit_ip(user, ip_address()))
    reply.ap_id = reply.profile_id()
    db.session.commit()
    if src == SRC_WEB:
        input.body.data = ''
        flash(_('Your comment has been added.'))

    task_selector('make_reply', reply_id=reply.id, parent_id=parent_id)
    atproto_identity.replied(reply)   # a reply in a thread on Bluesky is a record of the author's identity there

    if src == SRC_API:
        return user.id, reply
    else:
        return reply


def edit_reply(input, reply, post, src, auth=None, in_line=False):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model', id_match=reply.user_id)
        content = input['body']
        notify_author = input['notify_author']
        language_id = input['language_id']
        distinguished = input['distinguished']
    else:
        user = current_user
        content = input.body.data
        notify_author = input.notify_author.data
        language_id = input.language_id.data
        distinguished = input.distinguished.data

    if reply.community.is_gone():   # interop C1 item 10: a Group deleted on its home server is read-only
        msg = 'This community was deleted on its home server'
        if src == SRC_API:
            raise Exception(msg)
        flash(_(msg), 'error')
        return

    reply.body = piefed_markdown_to_lemmy_markdown(content, object_base(reply))
    reply.body_html = markdown_to_html(content, link_base=object_base(reply))
    reply.notify_author = notify_author
    if src == SRC_API and 'content_warning' in input:   # an API that has one (Mastodon's spoiler_text, plan W1.3)
        reply.content_warning = (input['content_warning'] or '').strip()[:CONTENT_WARNING_MAX] or None
    reply.community.last_active = utcnow()
    reply.edited_at = utcnow()
    reply.language_id = language_id
    # D551: on both arms a non-moderator's distinguished value is ignored and the existing one kept
    if can_moderate(reply.community, user):
        reply.distinguished = distinguished
    db.session.commit()

    if src == SRC_WEB and not in_line:
        flash(_('Your changes have been saved.'), 'success')

    task_selector('edit_reply', reply_id=reply.id, parent_id=reply.parent_id)

    if src == SRC_API:
        return user.id, reply
    else:
        return


# just for deletes by owner (mod deletes are classed as 'remove')
def delete_reply(reply_id, src, auth):
    reply = db.session.get(PostReply, reply_id) or abort(404)
    if src == SRC_API:
        user_id = authorise_api_user(auth, id_match=reply.user_id)
    else:
        user_id = current_user.id
        if reply.user_id != user_id:
            abort(403)

    if reply.deleted:  # already deleted: nothing to undo or federate
        return (user_id, reply) if src == SRC_API else None

    reply.deleted = True
    reply.deleted_by = user_id

    if not reply.author.bot:
        reply.post.reply_count -= 1
        if reply.post.reply_count_cross_posted:  # floor and NULL guard, as delete_post_or_comment has
            reply.post.reply_count_cross_posted -= 1
        reply.community.post_reply_count -= 1
    reply.author.post_reply_count -= 1
    if reply.path and len(reply.path) > 1:
        db.session.execute(text('update post_reply set child_count = child_count - 1 where id in :parents'),
                           {'parents': tuple(reply.path[:-1])})
    db.session.commit()

    task_selector('delete_reply', user_id=user_id, reply_id=reply.id)
    atproto_identity.replied(reply)

    if src == SRC_API:
        return user_id, reply
    else:
        return


def restore_reply(reply_id, src, auth):
    reply = db.session.get(PostReply, reply_id) or abort(404)
    if src == SRC_API:
        user_id = authorise_api_user(auth, id_match=reply.user_id)
    else:
        user_id = current_user.id
        if reply.user_id != user_id:
            abort(403)

    if not reply.deleted:  # not deleted: nothing to restore or federate
        return (user_id, reply) if src == SRC_API else None

    if reply.deleted_by != reply.user_id:  # D421: an author may not undo a moderator's removal
        if src == SRC_API:
            raise Exception('Does not have permission')
        abort(403)

    reply.deleted = False
    reply.deleted_by = None

    if not reply.author.bot:
        reply.post.reply_count += 1
        reply.post.reply_count_cross_posted += 1
        reply.community.post_reply_count += 1
    reply.author.post_reply_count += 1
    if reply.path and len(reply.path) > 1:
        db.session.execute(text('update post_reply set child_count = child_count + 1 where id in :parents'),
                           {'parents': tuple(reply.path[:-1])})
    db.session.commit()
    if src == SRC_WEB:
        flash(_('Comment restored.'))

    task_selector('restore_reply', user_id=user_id, reply_id=reply.id)
    atproto_identity.replied(reply)

    if src == SRC_API:
        return user_id, reply
    else:
        return


def report_reply(reply, input, src, auth=None):
    if src == SRC_API:
        reporter_user = authorise_api_user(auth, return_type='model')
        suspect_user = User.query.filter_by(id=reply.user_id).one()
        reason = input['reason']
        description = input['description']
        # 'minor abuse' is the web form's own wording, which report_post reads too
        serious = ('csam', 'dox', 'minor abuse')
        notify_admins = any(x in reason.lower() or x in description.lower() for x in serious)
        report_remote = input['report_remote']
    else:
        reporter_user = current_user
        suspect_user = db.session.get(User, reply.user_id)
        reason = input.reasons_to_string(input.reasons.data)
        description = input.description.data
        notify_admins = ('5' in input.reasons.data or '6' in input.reasons.data)
        report_remote = input.report_remote.data

    # both arms name the author's instance, which a moved reply's own instance_id no longer is
    source_instance = db.session.get(Instance, suspect_user.instance_id) if suspect_user.instance_id else None

    targets_data = {
        'gen': '0',
        'suspect_comment_id': reply.id,
        'suspect_user_id': reply.user_id,
        'suspect_user_user_name': suspect_user.stored_link(),
        'source_instance_id': source_instance.id if source_instance else None,
        'source_instance_domain': source_instance.domain if source_instance else None,
        'reporter_id': reporter_user.id,
        'reporter_user_name': reporter_user.stored_link(),
        'orig_comment_body': reply.body
    }
    # report.type 2 = 'reply'
    report = Report(reasons=reason,
                    description=description,
                    type=REPORT_TYPE_REPLY,
                    reporter_id=reporter_user.id,
                    suspect_post_id=reply.post_id,
                    suspect_community_id=reply.community_id,
                    suspect_user_id=reply.user_id,
                    suspect_post_reply_id=reply.id,
                    in_community_id=reply.community_id,
                    source_instance_id=reporter_user.instance_id,
                    targets=targets_data)
    db.session.add(report)
    db.session.commit()  # Need to commit to get an id

    # Add the report id to the targets data
    targets_data['report_id'] = report.id
    report.targets = targets_data

    # Notify local moderators, and send Flag to remote moderators
    # if user has not selected 'report_remote', just send to remote mods not on community's or suspect_users's instances
    already_notified = set()
    remote_instance_ids = set()
    for mod in reply.community.moderators():
        moderator = db.session.get(User, mod.user_id)
        if moderator:
            if moderator.is_local():
                with force_locale(get_recipient_language(moderator.id)):
                    notification = Notification(user_id=mod.user_id, title=gettext('A comment has been reported'),
                                                url=f"{current_app.config['SERVER_URL']}/comment/{reply.id}",
                                                author_id=reporter_user.id, notif_type=NOTIF_REPORT,
                                                subtype='comment_reported',
                                                targets=targets_data)
                    db.session.add(notification)
                    moderator.unread_notifications += 1
                    already_notified.add(mod.user_id)
            else:
                if not report_remote:
                    if moderator.instance_id != suspect_user.instance_id and moderator.instance_id != reply.community.instance_id:
                        remote_instance_ids.add(moderator.instance_id)
                else:
                    remote_instance_ids.add(moderator.instance_id)

    if notify_admins:
        for admin in recipients_for('moderate all communities', on=reply):
            if admin.id not in already_notified:
                notify = Notification(title='Suspicious content', url='/admin/reports', user_id=admin.id,
                                      author_id=reporter_user.id, notif_type=NOTIF_REPORT,
                                      subtype='comment_reported',
                                      targets=targets_data)
                db.session.add(notify)
                admin.unread_notifications += 1

    # Lemmy doesn't process or generate Announce / Flag, so Flags also have to be sent from here to user's and community's instances
    if report_remote:
        if not reply.community.is_local():
            if reply.community.instance_id not in remote_instance_ids: # very unlikely, since it will typically have mods on same instance.
                remote_instance_ids.add(reply.community.instance_id)
        if not suspect_user.is_local():
            if suspect_user.instance_id not in remote_instance_ids:
                remote_instance_ids.add(suspect_user.instance_id)

    reply.reports += 1
    db.session.commit()

    if len(remote_instance_ids):
        summary = reason
        if description:
            summary += ' - ' + description

        task_selector('report_reply', user_id=reporter_user.id, reply_id=reply.id, summary=summary, instance_ids=list(remote_instance_ids))

    if src == SRC_API:
        return reporter_user.id, report
    else:
        return


# mod deletes
def mod_remove_reply(reply_id, reason, src, auth):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    reply = db.session.query(PostReply).filter_by(id=reply_id, deleted=False).one()
    if not can_moderate(reply.community, user, 'remove and restore content'):
        raise Exception('Does not have permission')

    reply.deleted = True
    # set deleted_by to -1 if a mod is removing their own reply as part of a mod action, so it's shows as 'removed' rather than 'deleted'
    reply.deleted_by = user.id if user.id != reply.user_id else -1
    if not reply.author.bot:
        reply.post.reply_count -= 1
        if reply.post.reply_count_cross_posted:  # floor and NULL guard, as delete_post_or_comment has
            reply.post.reply_count_cross_posted -= 1
        reply.community.post_reply_count -= 1
    reply.author.post_reply_count -= 1
    if reply.path and len(reply.path) > 1:
        db.session.execute(text('update post_reply set child_count = child_count - 1 where id in :parents'),
                           {'parents': tuple(reply.path[:-1])})
    db.session.commit()
    if src == SRC_WEB:
        flash(_('Comment deleted.'))

    add_to_modlog('delete_post_reply', actor=user, target_user=reply.author, reason=reason,
                  community=reply.community, post=reply.post, reply=reply,
                  link_text=shorten_string(f'comment on {shorten_string(reply.post.title)}'),
                  link=f'post/{reply.post_id}#comment_{reply.id}')

    task_selector('delete_reply', user_id=user.id, reply_id=reply.id, reason=reason)
    atproto_identity.replied(reply)

    if src == SRC_API:
        return user.id, reply
    else:
        return


def mod_restore_reply(reply_id, reason, src, auth):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    reply = db.session.query(PostReply).filter_by(id=reply_id, deleted=True).one()
    if not can_moderate(reply.community, user, 'remove and restore content'):
        raise Exception('Does not have permission')

    reply.deleted = False
    reply.deleted_by = None
    if not reply.author.bot:
        reply.post.reply_count += 1
        reply.post.reply_count_cross_posted += 1
        reply.community.post_reply_count += 1
    reply.author.post_reply_count += 1
    if reply.path and len(reply.path) > 1:
        db.session.execute(text('update post_reply set child_count = child_count + 1 where id in :parents'),
                           {'parents': tuple(reply.path[:-1])})

    db.session.commit()
    if src == SRC_WEB:
        flash(_('Comment restored.'))

    add_to_modlog('restore_post_reply', actor=user, target_user=reply.author, reason=reason,
                  community=reply.community, post=reply.post, reply=reply,
                  link_text=shorten_string(f'comment on {shorten_string(reply.post.title)}'),
                  link=f'post/{reply.post_id}#comment_{reply.id}')

    task_selector('restore_reply', user_id=user.id, reply_id=reply.id, reason=reason)
    atproto_identity.replied(reply)

    if src == SRC_API:
        return user.id, reply
    else:
        return


def lock_post_reply(post_reply_id, locked, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
        post_reply = db.session.query(PostReply).filter_by(id=post_reply_id).one()
    else:
        user = current_user
        post_reply = db.session.get(PostReply, post_reply_id) or abort(404)

    if locked:
        replies_enabled = False
        modlog_type = 'lock_post_reply'
    else:
        replies_enabled = True
        modlog_type = 'unlock_post_reply'

    if can_moderate(post_reply.community, user, 'turn comments off'):
        post_reply.replies_enabled = replies_enabled
        db.session.execute(text('update post_reply set replies_enabled = :replies_enabled where path @> ARRAY[:parent_id]'),
                           {'parent_id': post_reply.id, 'replies_enabled': replies_enabled})
        db.session.commit()
        add_to_modlog(modlog_type, actor=user, target_user=post_reply.author, reason='',
                      community=post_reply.community, reply=post_reply,
                      link_text=shorten_string(post_reply.body), link=f'post/{post_reply.post_id}#comment_{post_reply.id}')

        if locked:
            if src == SRC_WEB:
                flash(_('Comment has been locked.'))
            task_selector('lock_post_reply', user_id=user.id, post_reply_id=post_reply_id)
        else:
            if src == SRC_WEB:
                flash(_('Comment has been unlocked.'))
            task_selector('unlock_post_reply', user_id=user.id, post_reply_id=post_reply_id)
    elif src == SRC_API:
        raise Exception('Does not have permission')
    else:
        abort(403)

    if src == SRC_API:
        return user.id, post_reply


def set_collapse_post_reply(post_reply_id, collapsible, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
        post_reply = db.session.query(PostReply).filter_by(id=post_reply_id).one()
    else:
        user = current_user
        post_reply = db.session.get(PostReply, post_reply_id) or abort(404)

    if can_moderate(post_reply.community, user):
        post_reply.collapsible = collapsible
        db.session.commit()

        if collapsible:
            if src == SRC_WEB:
                flash(_('Comment is collapsible.'))
            #task_selector('lock_post_reply', user_id=user.id, post_reply_id=post_reply_id)
        else:
            if src == SRC_WEB:
                flash(_('Comment will not be collapsed when loading the post.'))
            #task_selector('unlock_post_reply', user_id=user.id, post_reply_id=post_reply_id)
    elif src == SRC_API:
        raise Exception('Does not have permission')
    else:
        abort(403)

    if src == SRC_API:
        return user.id, post_reply


def _refuse_unless_answer_chooser(post_reply, user, src):
    # The question's author or a moderator chooses its answer, not the reply's author (owner ruling)
    if post_reply.post.user_id == user.id or can_moderate(post_reply.community, user):
        return
    if src == SRC_API:
        raise Exception('Does not have permission')
    abort(403)


def choose_answer(post_reply_id, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)
    _refuse_unless_answer_chooser(post_reply, user, src)
    post_reply.answer = True
    with force_locale(get_recipient_language(post_reply.user_id)):
        post_title = shorten_string(post_title_for(post_reply.post, post_reply.user_id), 100)
        title = _('Your answer was chosen as an answer to %(post_title)s', post_title=post_title)
    targets_data = {'gen': '0',
                    'post_id': post_reply.post_id,
                    'requestor_id': user.id,
                    'author_user_name': post_reply.author.display_name(),
                    'post_title': post_title}
    notify = Notification(title=title, url=post_reply.post.slug,
                          user_id=post_reply.user_id,
                          author_id=user.id, notif_type=NOTIF_ANSWER,
                          subtype='answer_chosen',
                          targets=targets_data)
    post_reply.author.unread_notifications += 1
    db.session.add(notify)
    db.session.commit()

    task_selector('choose_answer', user_id=user.id, post_reply_id=post_reply_id)

    if src == SRC_API:
        return user.id, post_reply


def unchoose_answer(post_reply_id, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)
    _refuse_unless_answer_chooser(post_reply, user, src)
    post_reply.answer = False
    db.session.commit()

    task_selector('unchoose_answer', user_id=user.id, post_reply_id=post_reply_id)

    if src == SRC_API:
        return user.id, post_reply

def may_purge_reply(reply, user) -> bool:
    """Whether `user` may purge `reply` (once deleted): whoever deleted it, a moderator of its community, or a holder
    of 'remove and restore content' that reaches its post. The post page's and Lemmy's purge."""
    return reply.deleted_by == user.id or reply.post.community.is_moderator(user) \
        or user_access('remove and restore content', user.id, on=reply.post)


def purge_reply(reply) -> None:
    """Delete `reply` for good, under its lock; the caller has asked may_purge_reply and that it has no replies."""
    with app_pkg.redis_client.lock(f"lock:post_reply:{reply.id}", timeout=10, blocking_timeout=6):
        reply.delete_dependencies()
        db.session.delete(reply)
        db.session.commit()
