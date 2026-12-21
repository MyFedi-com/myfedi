from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import timedelta, date
import random
import re
import os
import time

import httpx
import boto3
import meteorjson as orjson
from botocore.exceptions import ClientError
from flask import current_app
from sqlalchemy import text, select, func, or_
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.extensions import celery, cache
from app.activitypub.util import find_actor_or_create, find_language_or_create, find_instance_id
from app.constants import NOTIF_UNBAN, SRC_WEB
from app.models import Notification, SendQueue, CommunityBan, CommunityMember, User, Community, Post, PostReply, \
    DefederationSubscription, Instance, ActivityPubLog, InstanceRole, utcnow, InstanceChooser, \
    InstanceBan, Emoji, RevokedToken, BotChallenge, File
from app.shared.post import delete_post, delete_rss_feed_post
from app.local_names import local_named
from app.storefront import acting_as_primary, primary_domain, hosted_instance_ids, is_local_host
from app.utils import _capped_request, get_task_session, download_defeds, instance_banned, get_request_instance, get_request, \
    shorten_string, patch_db_session, archive_post, get_setting, set_setting, communities_banned_from_all_users, \
    banned_instances, blocked_or_banned_instances, forget_emoji, store_files_in_s3, ensure_directory_exists
from app.utils import communities_banned_from, joined_communities, moderating_communities
from app.models import flush_cdn_cache
from app.onion import ONION_ACCOUNT_IP
from app.activitypub.util import extract_domain_and_actor
from app.community.util import search_for_community
from app.discovery.podcast import unban_podcast_twins_of_expired_bans


IP_RETENTION_DAYS = 365   # the privacy policy's promise (2026-11-16)


@celery.task
def clear_old_ip_addresses() -> int:
    """Clear an account's IP address, and the country it gave, a year after it was recorded. A banned account keeps
    its own while the ban lasts, to stop ban evasion (privacy policy section 7), and an onion account's shared
    sentinel is no address. How many were cleared."""
    session = get_task_session()
    try:
        cleared = session.query(User).filter(
            User.ip_address_at < utcnow() - timedelta(days=IP_RETENTION_DAYS),
            User.ip_address.isnot(None), User.ip_address != ONION_ACCOUNT_IP, User.banned.isnot(True)) \
            .update({User.ip_address: None, User.ip_address_country: None, User.ip_address_at: None},
                    synchronize_session=False)
        # The onion accounts' sentinel is no address and keeps no date (onion unlinkability)
        session.query(User).filter(User.ip_address == ONION_ACCOUNT_IP, User.ip_address_at.isnot(None)) \
            .update({User.ip_address_at: None}, synchronize_session=False)
        session.commit()
        return cleared
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def cleanup_old_notifications():
    """Remove notifications older than 90 days"""
    session = get_task_session()
    try:
        cutoff = utcnow() - timedelta(days=90)
        session.query(Notification).filter(Notification.created_at < cutoff).delete()

        # Also remove old revoked API tokens
        cutoff2 = utcnow() - timedelta(days=365)
        session.query(RevokedToken).filter(RevokedToken.revoked_at < cutoff2).delete()

        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def cleanup_old_read_posts():
    """Remove read_posts entries older than 180 days"""
    session = get_task_session()
    try:
        with patch_db_session(session):
            cutoff = utcnow() - timedelta(days=get_setting('read_posts_cutoff', 180))
            session.execute(text("DELETE FROM read_posts WHERE interacted_at < :cutoff"), {"cutoff": cutoff})
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def cleanup_send_queue():
    """Remove SendQueue entries older than 7 days"""
    session = get_task_session()
    try:
        cutoff = utcnow() - timedelta(days=7)
        session.query(SendQueue).filter(SendQueue.created < cutoff).delete()
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def process_expired_bans():
    """Handle expired community bans"""
    session = get_task_session()
    try:
        expired_bans = session.query(CommunityBan).filter(CommunityBan.ban_until < utcnow()).all()

        for expired_ban in expired_bans:
            community_membership_record = session.query(CommunityMember).filter_by(
                community_id=expired_ban.community_id,
                user_id=expired_ban.user_id
            ).first()

            if community_membership_record:
                community_membership_record.is_banned = False

            blocked = session.get(User, expired_ban.user_id)
            community = session.get(Community, expired_ban.community_id)

            if blocked and blocked.is_local():
                # Notify unbanned person
                targets_data = {'gen': '0', 'community_id': community.id}
                notify = Notification(
                    title=shorten_string('You have been unbanned from ' + community.display_name()),
                    url=f'/chat/ban_from_mod/{blocked.id}/{community.id}',
                    user_id=blocked.id,
                    author_id=1,
                    notif_type=NOTIF_UNBAN,
                    subtype='user_unbanned_from_community',
                    targets=targets_data
                )
                session.add(notify)
                blocked.unread_notifications += 1

                # Clear relevant caches
                cache.delete_memoized(communities_banned_from, blocked.id)
                cache.delete_memoized(communities_banned_from_all_users)
                cache.delete_memoized(joined_communities, blocked.id)
                cache.delete_memoized(moderating_communities, blocked.id)

            session.delete(expired_ban)
            session.commit()

        expired_instance_bans = session.query(InstanceBan).filter(InstanceBan.banned_until != None, InstanceBan.banned_until < utcnow()).all()
        for expired_ban in expired_instance_bans:
            if expired_ban.auto_ban:    # only auto-bans set user.banned, other instance_ban rows just record bans by remote instances
                session.execute(text('UPDATE "user" SET banned = false, banned_until = null WHERE id = :user_id'), {'user_id': expired_ban.user_id})
            cache.delete_memoized(banned_instances, expired_ban.user_id)
            cache.delete_memoized(blocked_or_banned_instances, expired_ban.user_id)
            session.delete(expired_ban)

        session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


DEADLOCK_ATTEMPTS = 3


def is_deadlock(exc: OperationalError) -> bool:
    """Postgres stopped this transaction to break a deadlock (SQLSTATE 40P01); trying it again is safe."""
    orig = getattr(exc, 'orig', None)
    return (getattr(orig, 'pgcode', None) or getattr(orig, 'sqlstate', None)) == '40P01'   # psycopg2, psycopg 3


def retry_on_deadlock(session, work, *args):
    """Run `work(*args)`, which commits on its own, again after a rollback when Postgres picks it to break a
    deadlock with live traffic (an incoming activity updating the same community's counts), up to
    DEADLOCK_ATTEMPTS times in all. Any other error, or a deadlock on the last attempt, is raised."""
    attempt = 1
    while True:   # every pass returns or raises, or tries again
        try:
            return work(*args)
        except OperationalError as exc:
            if not is_deadlock(exc) or attempt == DEADLOCK_ATTEMPTS:
                raise
            session.rollback()
            current_app.logger.warning(f'{getattr(work, "__name__", work)}{args[:1]}: deadlock, trying again ({attempt}/{DEADLOCK_ATTEMPTS})')
            time.sleep(attempt)
            attempt += 1


@celery.task
def remove_old_community_content():
    """Remove old content from communities with content retention policies"""
    session = get_task_session()
    try:
        communities = session.query(Community).filter(Community.content_retention > 0).all()
        reduce_post_count = defaultdict(int)

        with patch_db_session(session):
            # the primary domain's feed bot: user names are per hosted domain, so a bare name can match another's
            feed_bot = session.query(User).filter(local_named(User, 'feed_bot', primary_domain())).first()
            for community in communities:
                cut_off = utcnow() - timedelta(days=community.content_retention)
                posts = session.query(Post.id, Post.user_id).filter_by(
                    deleted=False,
                    sticky=False,
                    community_id=community.id
                ).filter(Post.posted_at < cut_off).all()

                for post_id, post_author_id in posts:
                    if feed_bot and post_author_id == feed_bot.id:
                        # rss feed posts are deleted by their author, to avoid polluting the modlog with irrellivent entries
                        retry_on_deadlock(session, delete_rss_feed_post, post_id, post_author_id)
                        reduce_post_count[community.id] += 1
                    else:
                        retry_on_deadlock(session, delete_post, post_id, community.is_local(), SRC_WEB, None)

        for community_id, reduce_post_count_by in reduce_post_count.items():
            session.execute(text('UPDATE "community" SET post_count = post_count - :reduce_post_count_by WHERE id = :community_id'),
                            {'reduce_post_count_by': reduce_post_count_by, 'community_id': community_id})
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def remove_old_bot_content():
    """Remove old posts by bots with no replies. Also microblogs"""
    session = get_task_session()
    try:

        with patch_db_session(session):
            bot_retention = current_app.config['BOT_CONTENT_RETENTION']
            if bot_retention > 0:
                cut_off = utcnow() - timedelta(days=28 * bot_retention)
                # First, fetch just the post IDs (lightweight query)
                post_ids = [p[0] for p in session.query(Post.id).filter_by(
                    deleted=False,
                    sticky=False,
                    from_bot=True,
                    reply_count=0
                ).filter(Post.posted_at < cut_off).all()]

                # Process posts in batches of 100
                batch_size = 100
                for i in range(0, len(post_ids), batch_size):
                    batch_ids = post_ids[i:i + batch_size]
                    posts = session.query(Post).filter(Post.id.in_(batch_ids)).all()

                    for post in posts:
                        delete_post(post.id, post.author.is_local(), SRC_WEB, None)

            microblog_retention = current_app.config['MICROBLOG_CONTENT_RETENTION']
            if microblog_retention > 0:
                cut_off = utcnow() - timedelta(days=28 * microblog_retention)
                # First, fetch just the post IDs (lightweight query)
                post_ids = [p[0] for p in session.query(Post.id).filter_by(
                    deleted=False,
                    sticky=False,
                    microblog=True,
                    reply_count=0
                ).filter(Post.posted_at < cut_off).all()]

                # Process posts in batches of 100
                batch_size = 100
                for i in range(0, len(post_ids), batch_size):
                    batch_ids = post_ids[i:i + batch_size]
                    posts = session.query(Post).filter(Post.id.in_(batch_ids)).all()

                    for post in posts:
                        delete_post(post.id, post.author.is_local(), SRC_WEB, None)

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def update_hashtag_counts():
    """Ensure accurate count of posts associated with each hashtag"""
    session = get_task_session()
    try:
        # One grouped count over post_tag, rather than a correlated count per tag: post_tag's key is
        # (post_id, tag_id), so each per-tag count scanned the whole table, which took most of the daily job.
        # Only a tag whose count changed is written, so the nightly run no longer rewrites every tag row.
        session.execute(text('''
            UPDATE tag
            SET post_count = counted.n
            FROM (
                SELECT t.id, COALESCE(c.n, 0) AS n
                FROM tag t
                LEFT JOIN (
                    SELECT post_tag.tag_id, COUNT(*) AS n
                    FROM post_tag
                    JOIN "post" ON "post".id = post_tag.post_id AND "post".deleted = false
                    GROUP BY post_tag.tag_id
                ) c ON c.tag_id = t.id
            ) counted
            WHERE tag.id = counted.id AND tag.post_count IS DISTINCT FROM counted.n
        '''))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


POST_BATCH = 100   # soft-deleted posts hard-deleted per commit, as recalculate_user_attitudes batches its users


# What a soft-deleted reply that stays (it has replies) can still hold that `PostReply.delete_dependencies` removes:
# an image, a report, a reminder, a mod-log link. Once none is left there is nothing more to do for it (SQL over `pr`).
KEPT_REPLY_WORK = ('pr.image_id IS NOT NULL '
                   'OR EXISTS (SELECT 1 FROM report r WHERE r.suspect_post_reply_id = pr.id) '
                   'OR EXISTS (SELECT 1 FROM reminder m WHERE m.reminder_type = 2 AND m.reminder_destination = pr.id) '
                   'OR EXISTS (SELECT 1 FROM mod_log l WHERE l.reply_id = pr.id)')


def drop_kept_reply_image(session, post_reply):
    """After `delete_dependencies` has removed a kept reply's image from disk, the reply lets go of its File, and the
    File row goes too unless another post or reply still uses it; so the reply has nothing left to clean up."""
    image_id = post_reply.image_id
    if image_id is None:
        return
    post_reply.image_id = None
    session.flush()
    still_used = session.execute(text('SELECT EXISTS (SELECT 1 FROM post_reply WHERE image_id = :id) '
                                      'OR EXISTS (SELECT 1 FROM post WHERE image_id = :id)'), {'id': image_id}).scalar()
    if not still_used:
        image = session.get(File, image_id)
        if image is not None:
            session.delete(image)


@celery.task
def delete_old_soft_deleted_content():
    """Delete soft-deleted content after 7 days"""
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                cutoff = utcnow() - timedelta(days=7)

                # Delete old posts only when no replies, mod-deleted or forced by community retention policy (deleted_by = 1).
                # When a scheduled post re-occurs, it reuses the old image_id, resulting in there being > 1 post refering to one file.
                # This makes deleting the post record fail when the image relationship tries to cascade the delete.
                # Rather than fix this properly (cascade='all, delete-orphan' ??), let's just not hard delete those kinds of posts - there are not many.
                # I'll come back to this later when I have the spoons for it.
                # (The select leaves them out, so they are not loaded again every night only to be skipped.)
                post_ids = list(
                    session.execute(
                        text("""SELECT id FROM post p 
                                WHERE p.deleted = true AND p.posted_at < :cutoff AND (p.deleted_by <> p.user_id OR p.deleted_by = 1 OR p.reply_count = 0) 
                                  AND NOT EXISTS (
                                      SELECT 1
                                      FROM post_bookmark pb
                                      WHERE pb.post_id = p.id
                                  )
                                  AND (p.image_id IS NULL OR NOT EXISTS (
                                      SELECT 1 FROM post other WHERE other.image_id = p.image_id AND other.id <> p.id
                                  ))
                                ORDER BY p.id"""),
                        {'cutoff': cutoff}
                    ).scalars()
                )

                # A commit per POST_BATCH posts, not per post; each post in a savepoint of its own, because its files
                # leave the disk before the commit: one that fails rolls back alone, is logged, and the rest of the
                # batch still goes. The step then fails, after the replies have had their turn. The CDN is asked once
                # a batch (D1350).
                failed_posts = []
                for start in range(0, len(post_ids), POST_BATCH):
                    cache_urls = []
                    for post_id in post_ids[start:start + POST_BATCH]:
                        try:
                            with session.begin_nested():
                                post = session.get(Post, post_id)
                                if post:
                                    post.delete_dependencies(cache_urls=cache_urls)
                                    session.delete(post)
                        except Exception:
                            current_app.logger.exception(f'delete_old_soft_deleted_content: post {post_id} not deleted')
                            failed_posts.append(post_id)
                    session.commit()
                    if cache_urls:
                        flush_cdn_cache(cache_urls)

                # Delete old post replies. A reply that still has replies under it stays, as the thread's placeholder:
                # its dependencies are removed once and it is left alone after that. The select takes only replies
                # with something left to do (KEPT_REPLY_WORK), so a kept reply is not picked up again every night.
                # Each round removes the replies nothing replies to; a round that removed any is followed by another,
                # which finds their parents, so a deleted thread goes in one night rather than a level a night.
                removed_any = True
                while removed_any:
                    removed_any = False
                    post_reply_ids = list(
                        session.execute(
                            text(f'SELECT id FROM post_reply pr WHERE pr.deleted = true AND pr.posted_at < :cutoff '  # noqa: S608 KEPT_REPLY_WORK is a module constant; the cutoff is bound
                                 f'AND (NOT EXISTS (SELECT 1 FROM post_reply c WHERE c.parent_id = pr.id) '
                                 f'OR {KEPT_REPLY_WORK}) ORDER BY pr.id'),
                            {'cutoff': cutoff}
                        ).scalars()
                    )

                    for post_reply_id in post_reply_ids:
                        post_reply = session.get(PostReply, post_reply_id)
                        if post_reply:  # Check if still exists
                            post_reply.delete_dependencies()
                            if post_reply.has_replies(include_deleted=True):
                                drop_kept_reply_image(session, post_reply)
                            else:
                                session.delete(post_reply)
                                removed_any = True
                            session.commit()   # a kept reply's cleanup too: it used to wait on the next delete's commit

                if failed_posts:
                    raise RuntimeError(f'{len(failed_posts)} soft-deleted post(s) not deleted, first: {failed_posts[:10]}')

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def update_community_stats():
    """Ensure accurate community statistics"""
    session = get_task_session()
    # D342: a commit per community, so one failing community does not starve the rest and at most one
    # community row is locked at a time; nothing is expired by it, so no row is re-read. Taken in id
    # order, as calculate_community_activity_stats takes them.
    session.expire_on_commit = False
    try:
        communities = session.query(Community).filter(
            Community.banned == False,
            Community.last_active > utcnow() - timedelta(days=3)
        ).order_by(Community.id).all()

        for community in communities:
            # Count local users only (ap_id == None) for subscriptions_count
            stmt_local = (
                select(func.count())
                .select_from(CommunityMember)
                .join(User, User.id == CommunityMember.user_id)
                .where(
                    CommunityMember.community_id == community.id,
                    CommunityMember.is_banned == False,
                    User.bot == False,
                    User.ap_id == None,
                    User.banned == False
                )
            )
            community.subscriptions_count = session.execute(stmt_local).scalar()
            
            # For local communities, count all users (local + remote) for total_subscriptions_count
            if community.is_local():
                stmt_total = (
                    select(func.count())
                    .select_from(CommunityMember)
                    .join(User, User.id == CommunityMember.user_id)
                    .where(
                        CommunityMember.community_id == community.id,
                        CommunityMember.is_banned == False,
                        User.bot == False,
                        User.banned == False
                    )
                )
                print(f'local community updated id {community.id}')
                community.total_subscriptions_count = session.execute(stmt_total).scalar()

            community.post_count = session.execute(text(
                'SELECT COUNT(*) as c FROM post WHERE deleted is false and community_id = :community_id'
            ), {'community_id': community.id}).scalar()

            # bot replies are not counted, as at creation (D552)
            community.post_reply_count = session.execute(text(
                'SELECT COUNT(*) as c FROM post_reply pr JOIN "user" u ON u.id = pr.user_id '
                'WHERE pr.deleted is false and pr.community_id = :community_id and u.bot is not true'
            ), {'community_id': community.id}).scalar()
            session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def cleanup_old_voting_data():
    """Delete voting data after configured time"""
    session = get_task_session()
    try:
        local_months = current_app.config['KEEP_LOCAL_VOTE_DATA_TIME']
        remote_months = current_app.config['KEEP_REMOTE_VOTE_DATA_TIME']
        hosted = tuple(sorted(hosted_instance_ids()))   # a voter on any of our domains is local

        if local_months != -1:
            cutoff_local = utcnow() - timedelta(days=28 * local_months)

            # Delete local user post votes
            session.execute(text('''
                DELETE FROM "post_vote"
                WHERE user_id IN (
                    SELECT id FROM "user" WHERE instance_id IN :hosted
                )
                AND created_at < :cutoff
            '''), {'cutoff': cutoff_local, 'hosted': hosted})

            session.commit()

            # Delete local user post reply votes
            session.execute(text('''
                DELETE FROM "post_reply_vote"
                WHERE user_id IN (
                    SELECT id FROM "user" WHERE instance_id IN :hosted
                )
                AND created_at < :cutoff
            '''), {'cutoff': cutoff_local, 'hosted': hosted})

            session.commit()

        if remote_months != -1:
            cutoff_remote = utcnow() - timedelta(days=28 * remote_months)

            # Delete remote user post votes
            session.execute(text('''
                DELETE FROM "post_vote"
                WHERE user_id IN (
                    SELECT id FROM "user" WHERE instance_id NOT IN :hosted
                )
                AND created_at < :cutoff
            '''), {'cutoff': cutoff_remote, 'hosted': hosted})

            session.commit()

            # Delete remote user post reply votes
            session.execute(text('''
                DELETE FROM "post_reply_vote"
                WHERE user_id IN (
                    SELECT id FROM "user" WHERE instance_id NOT IN :hosted
                )
                AND created_at < :cutoff
            '''), {'cutoff': cutoff_remote, 'hosted': hosted})

            session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def unban_expired_users():
    """Unban users after ban expires"""
    session = get_task_session()
    try:
        cutoff = utcnow()
        unban_podcast_twins_of_expired_bans(session, cutoff)  # D24 R3
        session.execute(text(
            'UPDATE "user" SET banned = false WHERE banned is true AND banned_until < :cutoff AND banned_until is not null'
        ), {'cutoff': cutoff})
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def sync_defederation_subscriptions():
    """Update and sync defederation subscriptions"""
    session = get_task_session()
    try:
        # each download replaces its own subscription's bans in one transaction
        for defederation_sub in session.query(DefederationSubscription).all():
            download_defeds(defederation_sub.id, defederation_sub.domain, replace=True)

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def check_instance_health():
    """Check for dormant or dead instances"""
    session = get_task_session()
    try:
        with patch_db_session(session):
            HEADERS = {'Accept': 'application/activity+json'}

            # Mark dormant instances as gone_forever after 5 days
            five_days_ago = utcnow() - timedelta(days=5)
            dormant_instances = session.query(Instance).filter(
                Instance.dormant == True,
                Instance.start_trying_again < five_days_ago
            ).all()

            for instance in dormant_instances:
                instance.gone_forever = True
            session.commit()

            # Re-check dormant instances that are not gone_forever
            dormant_to_recheck = session.query(Instance).filter(
                Instance.dormant == True,
                Instance.gone_forever == False,
                Instance.id.not_in(hosted_instance_ids())
            ).all()

            for instance in dormant_to_recheck:
                if instance_banned(instance.domain) or instance.domain == 'flipboard.com':
                    continue

                try:
                    # Try the nodeinfo endpoint first
                    if instance.nodeinfo_href:
                        node = get_request_instance(instance.nodeinfo_href, headers=HEADERS, instance=instance, retry=True)
                        if node.status_code == 200:
                            try:
                                node_json = node.json()
                                if 'software' in node_json:
                                    instance.software = node_json['software']['name'].lower()[:50]
                                    instance.version = node_json['software']['version'][:50]
                                    instance.failures = 0
                                    instance.dormant = False
                                    current_app.logger.info(f"Dormant instance {instance.domain} is back online")
                            finally:
                                node.close()
                    else:
                        # Try to discover nodeinfo
                        nodeinfo = get_request_instance(
                            f"https://{instance.domain}/.well-known/nodeinfo",
                            headers=HEADERS,
                            instance=instance, retry=True
                        )
                        if nodeinfo.status_code == 200:
                            try:
                                nodeinfo_json = nodeinfo.json()
                                for links in nodeinfo_json['links']:
                                    if isinstance(links, dict) and 'rel' in links and links['rel'] in [
                                        'http://nodeinfo.diaspora.software/ns/schema/2.0',
                                        'https://nodeinfo.diaspora.software/ns/schema/2.0',
                                        'http://nodeinfo.diaspora.software/ns/schema/2.1'
                                    ]:
                                        instance.nodeinfo_href = links['href']
                                        instance.failures = 0
                                        instance.dormant = False
                                        current_app.logger.info(f"Dormant instance {instance.domain} is back online")
                                        break
                            finally:
                                nodeinfo.close()
                except Exception as e:
                    session.rollback()
                    instance.failures += 1
                    current_app.logger.warning(f"Error rechecking dormant instance {instance.domain}: {e}")

                session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _version_at_least(version: str, minimum: str) -> bool:
    """Compare dotted numeric versions numerically rather than lexically.

    `'0.19.10' >= '0.19.4'` is False as strings, which is backwards for every
    caller that means "this release or newer". A segment's leading digit run
    is kept, not folded to 0: `_version_at_least('1.2.3-rc1', '1.2.3')` is True.
    """
    def _parts(value):
        parts = []
        for chunk in value.split('.'):
            digits = ''
            for char in chunk:
                if not char.isdigit():
                    break
                digits += char
            parts.append(int(digits) if digits else 0)
        return parts

    left, right = _parts(version), _parts(minimum)
    width = max(len(left), len(right))
    left += [0] * (width - len(left))
    right += [0] * (width - len(right))
    return left >= right


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def monitor_healthy_instances():
    """Check healthy instances to see if still healthy"""
    session = get_task_session()
    try:
        HEADERS = {'Accept': 'application/activity+json'}

        instances = session.query(Instance).filter(
            Instance.gone_forever == False,
            Instance.dormant == False,
            Instance.id.not_in(hosted_instance_ids()),
            or_(Instance.software.is_(None), Instance.software != 'atproto')   # no nodeinfo: ATProto, spec 2026-11-23
        ).all()

        for instance in instances:
            domain = instance.domain
            if instance_banned(domain) or domain == 'flipboard.com':
                continue

            nodeinfo_href = instance.nodeinfo_href
            if (instance.software == 'lemmy' and instance.version is not None and
                    _version_at_least(instance.version, '0.19.4') and instance.nodeinfo_href and
                    instance.nodeinfo_href.endswith('nodeinfo/2.0.json')):
                nodeinfo_href = None

            if not nodeinfo_href:
                nodeinfo = None
                try:
                    nodeinfo = get_request_instance(
                        f"https://{instance.domain}/.well-known/nodeinfo",
                        headers=HEADERS,
                        instance=instance, retry=True
                    )

                    if nodeinfo.status_code == 200:
                        nodeinfo_json = nodeinfo.json()
                        matched = False
                        for links in nodeinfo_json['links']:
                            if isinstance(links, dict) and 'rel' in links and links['rel'] in [
                                'http://nodeinfo.diaspora.software/ns/schema/2.0',
                                'https://nodeinfo.diaspora.software/ns/schema/2.0',
                                'http://nodeinfo.diaspora.software/ns/schema/2.1'
                            ]:
                                instance.nodeinfo_href = links['href']
                                instance.failures = 0
                                instance.dormant = False
                                instance.gone_forever = False
                                matched = True
                                break
                        if not matched:
                            instance.failures += 1
                    elif nodeinfo.status_code >= 300:
                        current_app.logger.info(f"{instance.domain} has no well-known/nodeinfo response")
                        instance.failures += 1
                except Exception:
                    session.rollback()
                    instance.failures += 1
                finally:
                    if nodeinfo is not None:
                        nodeinfo.close()
                session.commit()

            if instance.nodeinfo_href:
                node = None
                try:
                    node = get_request_instance(instance.nodeinfo_href, headers=HEADERS, instance=instance, retry=True)
                    if node.status_code == 200:
                        node_json = node.json()
                        if 'software' in node_json:
                            instance.software = node_json['software']['name'].lower()[:50]
                            instance.version = node_json['software']['version'][:50]
                            # usage is optional in nodeinfo: a document without it still records the software above
                            users = ((node_json.get('usage') or {}).get('users') or {}) if isinstance(node_json, dict) else {}
                            instance.active_1mo = users.get('activeMonth') if isinstance(users.get('activeMonth'), int) else instance.active_1mo
                            instance.active_6mo = users.get('activeHalfyear') if isinstance(users.get('activeHalfyear'), int) else instance.active_6mo
                            instance.failures = 0
                            instance.dormant = False
                            instance.gone_forever = False
                    elif node.status_code >= 300:
                        instance.nodeinfo_href = None
                        instance.failures += 1
                        instance.most_recent_attempt = utcnow()
                        if instance.failures > 5:
                            instance.dormant = True
                            instance.start_trying_again = utcnow() + timedelta(days=5)
                        if instance.failures > 12:
                            instance.gone_forever = True
                except Exception:
                    session.rollback()
                    instance.failures += 1
                    instance.most_recent_attempt = utcnow()
                    if instance.failures > 5:
                        instance.dormant = True
                        instance.start_trying_again = utcnow() + timedelta(days=5)
                    if instance.failures > 12:
                        instance.gone_forever = True
                finally:
                    if node is not None:
                        node.close()

                session.commit()
            else:
                instance.failures += 1
                instance.most_recent_attempt = utcnow()
                if instance.failures > 5:
                    instance.dormant = True
                    instance.start_trying_again = utcnow() + timedelta(days=5)
                if instance.failures > 12:
                    instance.gone_forever = True
                session.commit()

            # Handle admin roles for Lemmy/PieFed instances
            if instance.online() and (instance.software == 'lemmy' or instance.software == 'piefed' or instance.software == 'pylova' or instance.software == 'catodon'):
                response = None
                try:
                    response = get_request(f'https://{instance.domain}/api/v3/site', retry=True)
                    if response and response.status_code == 200:
                        instance_data = response.json()
                        admin_profile_ids = []

                        for admin in instance_data['admins']:
                            profile_id = admin['person']['actor_id']
                            if profile_id.startswith('https://') or profile_id.startswith('http://'):
                                admin_profile_ids.append(profile_id.lower())
                                user = find_actor_or_create(profile_id, retry=True)
                                if user and not instance.user_is_admin(user.id):
                                    new_instance_role = InstanceRole(
                                        instance_id=instance.id,
                                        user_id=user.id,
                                        role='admin'
                                    )
                                    session.add(new_instance_role)

                        # Remove old admin roles
                        stale_roles = [
                            instance_admin for instance_admin
                            in session.query(InstanceRole).filter_by(instance_id=instance.id)
                            if instance_admin.user.profile_id() not in admin_profile_ids
                        ]
                        for instance_admin in stale_roles:
                            session.query(InstanceRole).filter(
                                InstanceRole.user_id == instance_admin.user_id,
                                InstanceRole.instance_id == instance.id,
                                InstanceRole.role == 'admin'
                            ).delete()

                        # refresh custom emoji
                        if not instance_banned(instance.domain):
                            for emoji in instance_data['custom_emojis']:
                                token = emoji['custom_emoji']['shortcode']
                                aliases = [keyword['keyword'] for keyword in emoji['keywords']]
                                existing_emoji = session.query(Emoji).filter(Emoji.instance_id == instance.id,
                                                                             Emoji.token == f":{token}:").first()
                                if existing_emoji:
                                    existing_emoji.url = emoji['custom_emoji']['image_url']
                                    existing_emoji.category = emoji['custom_emoji']['category']
                                    existing_emoji.aliases = ' '.join(aliases)
                                else:
                                    new_emoji = Emoji(instance_id=instance.id, token=f':{token}:',
                                                      url=emoji['custom_emoji']['image_url'],
                                                      category=emoji['custom_emoji']['category'],
                                                      aliases=' '.join(aliases))
                                    session.add(new_emoji)
                            session.commit()

                        # determine if they're a liability - open registration with no captcha makes them a source of problems
                        # (.get: a peer's document without these keys is not a liability, and must not undo the roles
                        # and emoji above by raising into the handler below)
                        local_site = (instance_data.get('site_view') or {}).get('local_site') or {}
                        instance.liability = local_site.get('registration_mode') == 'Open' \
                                             and local_site.get('captcha_enabled') is False \
                                             and local_site.get('require_email_verification') is False

                        forget_emoji()
                except Exception:
                    # An identity-endpoint failure is counted but deliberately not escalated to dormant (D391)
                    session.rollback()
                    instance.failures += 1
                finally:
                    if response is not None:
                        response.close()
                session.commit()

            # Handle admin roles for MBIN instances
            """
            (unlike Lemmy / PieFed, API response for this endpoint doesn't give enough info to create User,
            only add instance role info to Users that the DB is already aware of)
            """
            if instance.online() and instance.software == 'mbin':
                response = None
                try:
                    response = get_request(f'https://{instance.domain}/api/users/admins', retry=True)
                    if response and response.status_code == 200:
                        instance_data = response.json()
                        admin_user_ids = []

                        for item in instance_data['items']:
                            username = item['username'] if 'username' in item else None
                            if username and (item.get('isAdmin') or item.get('isGlobalModerator')):
                                user = session.query(User).filter_by(user_name=username, instance_id=instance.id).first()
                                if user:
                                    admin_user_ids.append(user.id)
                                    if not instance.user_is_admin(user.id):
                                        new_instance_role = InstanceRole(
                                            instance_id=instance.id,
                                            user_id=user.id,
                                            role='admin'
                                        )
                                        session.add(new_instance_role)

                        # Remove old admin roles
                        stale_roles = [
                            instance_admin for instance_admin
                            in session.query(InstanceRole).filter_by(instance_id=instance.id)
                            if instance_admin.user_id not in admin_user_ids
                        ]
                        for instance_admin in stale_roles:
                            session.query(InstanceRole).filter(
                                InstanceRole.user_id == instance_admin.user_id,
                                InstanceRole.instance_id == instance.id,
                                InstanceRole.role == 'admin'
                            ).delete()
                except Exception:
                    session.rollback()
                    instance.failures += 1  # not escalated to dormant, as for Lemmy/PieFed above (D391)
                finally:
                    if response is not None:
                        response.close()
                session.commit()


    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def recalculate_user_attitudes():
    """Recalculate recent active user attitudes"""
    session = get_task_session()
    batch_size = 100

    try:
        with patch_db_session(session):
            # First, fetch just the user IDs (lightweight query)
            user_ids = [u[0] for u in session.query(User.id).filter(
                User.last_seen > utcnow() - timedelta(days=1)
            ).all()]

            total_users = len(user_ids)

            # Process users in batches
            for i in range(0, total_users, batch_size):
                batch_ids = user_ids[i:i + batch_size]

                # Fetch users for this batch
                users = session.query(User).filter(User.id.in_(batch_ids)).all()

                for user in users:
                    user.recalculate_attitude()
                    user.recalculate_post_stats()

                # Commit after each batch
                session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def calculate_community_activity_stats():
    """Calculate active users for day/week/month/half year for communities"""
    session = get_task_session()

    try:
        # Timing settings
        day = utcnow() - timedelta(hours=24)
        week = utcnow() - timedelta(days=7)
        month = utcnow() - timedelta(weeks=4)
        half_year = utcnow() - timedelta(weeks=26)

        # print("Creating temporary table for community activity...")

        # Create a temporary table with all activity data
        # This collects all user activity in one pass
        session.execute(text('''
            CREATE TEMPORARY TABLE temp_community_activity (
                user_id INTEGER,
                community_id INTEGER,
                activity_date TIMESTAMP
            ) ON COMMIT DROP
        '''))

        # print("Collecting activity data from posts...")
        session.execute(text('''
            INSERT INTO temp_community_activity (user_id, community_id, activity_date)
            SELECT p.user_id, p.community_id, p.posted_at
            FROM "post" p
            WHERE p.posted_at > :half_year
                AND p.from_bot = False
                AND p.community_id IS NOT NULL
        '''), {'half_year': half_year})

        # print("Collecting activity data from post replies...")
        session.execute(text('''
            INSERT INTO temp_community_activity (user_id, community_id, activity_date)
            SELECT pr.user_id, pr.community_id, pr.posted_at
            FROM "post_reply" pr
            WHERE pr.posted_at > :half_year
                AND pr.from_bot = False
                AND pr.community_id IS NOT NULL
        '''), {'half_year': half_year})

        # print("Collecting activity data from post votes...")
        session.execute(text('''
            INSERT INTO temp_community_activity (user_id, community_id, activity_date)
            SELECT pv.user_id, p.community_id, pv.created_at
            FROM "post_vote" pv
            INNER JOIN "user" u ON pv.user_id = u.id
            INNER JOIN "post" p ON pv.post_id = p.id
            WHERE pv.created_at > :half_year
                AND u.bot = False
                AND p.community_id IS NOT NULL
        '''), {'half_year': half_year})

        # print("Collecting activity data from post reply votes...")
        session.execute(text('''
            INSERT INTO temp_community_activity (user_id, community_id, activity_date)
            SELECT prv.user_id, p.community_id, prv.created_at
            FROM "post_reply_vote" prv
            INNER JOIN "user" u ON prv.user_id = u.id
            INNER JOIN "post_reply" pr ON prv.post_reply_id = pr.id
            INNER JOIN "post" p ON pr.post_id = p.id
            WHERE prv.created_at > :half_year
                AND u.bot = False
                AND p.community_id IS NOT NULL
        '''), {'half_year': half_year})

        # print("Creating index on temporary table...")
        session.execute(text('''
            CREATE INDEX idx_temp_activity ON temp_community_activity(community_id, activity_date)
        '''))

        # print("Calculating activity stats for recently active communities...")

        # Now calculate all stats in a single query and update communities
        # This aggregates the data for each community and time interval
        stats_results = session.execute(text('''
            SELECT
                c.id AS community_id,
                COUNT(DISTINCT CASE WHEN tca.activity_date > :day THEN tca.user_id END) as active_daily,
                COUNT(DISTINCT CASE WHEN tca.activity_date > :week THEN tca.user_id END) as active_weekly,
                COUNT(DISTINCT CASE WHEN tca.activity_date > :month THEN tca.user_id END) as active_monthly,
                COUNT(DISTINCT CASE WHEN tca.activity_date > :half_year THEN tca.user_id END) as active_6monthly
            FROM "community" c
            LEFT JOIN temp_community_activity tca ON c.id = tca.community_id
            WHERE c.banned = FALSE
                AND c.last_active > :half_year
            GROUP BY c.id
            ORDER BY c.id
        '''), {'day': day, 'week': week, 'month': month, 'half_year': half_year})

        # Update communities with the calculated stats
        # print("Updating community statistics...")
        updated_count = 0
        for row in stats_results:
            session.execute(text('''
                UPDATE "community"
                SET active_daily = :daily,
                    active_weekly = :weekly,
                    active_monthly = :monthly,
                    active_6monthly = :six_monthly
                WHERE id = :community_id
            '''), {
                'community_id': row.community_id,
                'daily': row.active_daily,
                'weekly': row.active_weekly,
                'monthly': row.active_monthly,
                'six_monthly': row.active_6monthly
            })
            updated_count += 1

        # D343: a community the counting above leaves out (banned, or inactive half a year) reads zero
        session.execute(text('''
            UPDATE "community"
            SET active_daily = 0, active_weekly = 0, active_monthly = 0, active_6monthly = 0
            WHERE (banned = TRUE OR last_active IS NULL OR last_active <= :half_year)
                AND (active_daily != 0 OR active_weekly != 0 OR active_monthly != 0 OR active_6monthly != 0)
        '''), {'half_year': half_year})

        session.commit()
        # print(f"Completed: Updated stats for {updated_count} communities")

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def cleanup_old_activitypub_logs():
    """Clean up old ActivityPub logs (older than 3 days)"""
    session = get_task_session()
    try:
        cutoff = utcnow() - timedelta(days=3)
        session.query(ActivityPubLog).filter(ActivityPubLog.created_at < cutoff).delete()
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def archive_old_posts():
    """Archive old posts to reduce DB size"""
    if current_app.config['ARCHIVE_POSTS'] > 0:
        session = get_task_session()
        s3 = None
        try:
            cutoff = utcnow() - timedelta(days=current_app.config['ARCHIVE_POSTS'] * 28)
            sql = '''
                SELECT p.id 
                FROM "post" p
                JOIN "community" c ON c.id = p.community_id
                WHERE p.archived IS NULL 
                  AND p.created_at < :cutoff
                  AND p.sticky = false
                  AND c.can_be_archived = true
                  AND c.private = false
                  -- archive_post keeps local-only threads in the database and leaves them unarchived (spec §3.4),
                  -- so selecting them would hand them over again on every run
                  AND p.local_only = false
                  AND NOT EXISTS (SELECT 1 FROM "post_reply" pr WHERE pr.post_id = p.id AND pr.local_only)
                  AND p.id NOT IN (
                      SELECT p2.id 
                      FROM "post" p2 
                      WHERE p2.community_id = p.community_id 
                      ORDER BY p2.created_at DESC 
                      LIMIT 100
                  )
            '''
            post_ids = session.execute(text(sql), {'cutoff': cutoff}).scalars()
            if store_files_in_s3():
                boto3_session = boto3.session.Session()
                s3 = boto3_session.client(
                    service_name='s3',
                    region_name=current_app.config['S3_REGION'],
                    endpoint_url=current_app.config['S3_ENDPOINT'],
                    aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                    aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                )
            for post_id in post_ids:
                try:
                    archive_post(post_id, s3)
                except ClientError:  # s3 randomly fails sometimes
                    continue

        except Exception:
            session.rollback()
            raise
        finally:
            if s3:
                s3.close()
            session.close()


@celery.task
def archive_old_users():
    """Remove images from old remote users to reduce image storage"""
    if current_app.config['ARCHIVE_POSTS'] > 0:
        session = get_task_session()
        try:
            cutoff = utcnow() - timedelta(days=current_app.config['ARCHIVE_POSTS'] * 28)
            sql = '''
                    SELECT u.id
                    FROM "user" u
                    WHERE (u.avatar_id IS NOT NULL OR u.cover_id IS NOT NULL) AND u.ap_id IS NOT NULL
                      AND u.last_seen < :cutoff
                      
                '''
            user_ids = session.execute(text(sql), {'cutoff': cutoff}).scalars()
            for user_id in user_ids:
                archive_user(user_id, session)

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def archive_user(user_id, session):
    user = session.get(User, user_id)
    # D1350. Both of these passed `purge_cdn=False`, so an archived user's avatar
    # and cover went from disk and stayed at the edge. One flush for the two.
    cache_urls = []
    if user.avatar_id:
        avatar_file = user.avatar
        avatar_file.delete_from_disk(cache_urls=cache_urls)   # while it is the avatar: that makes it ours to remove
        user.avatar_id = None
        session.delete(avatar_file)
    if user.cover_id:
        cover_file = user.cover
        cover_file.delete_from_disk(cache_urls=cache_urls)
        user.cover_id = None
        session.delete(cover_file)
    if cache_urls:
        flush_cdn_cache(cache_urls)

    session.commit()


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def refresh_instance_chooser():
    main_list = get_setting('main_instance_list', 'piefed.social')

    session = get_task_session()
    try:
        # Make request to main instance list
        try:
            response = get_request(f'https://{main_list}/static/media/known_instances.json?cache_bust={date.today()}')
        except Exception:
            current_app.logger.error(f'{main_list} API is down')
            return

        if response.status_code != 200:
            current_app.logger.error(f"{main_list} API returned {response.status_code}")
            if get_setting('crawl_known_instances', False) and main_list == current_app.config['SERVER_NAME']:
                build_instance_list.delay()
            return
            
        # An answer that is not a list of nodes keeps the rows the last good run left, as an unreachable list
        # does: neither says anything about the instances, and neither may stop the rest of the maintenance
        try:
            response_data = response.json()
        except ValueError:
            response_data = None
        if not response_data or not isinstance(response_data, list):
            current_app.logger.error(f"Invalid response from {main_list} API")
            return
            
        observer_domains = set()
        
        # Shuffle the nodes list so instances are processed in random order each time
        random.shuffle(response_data)

        nodes = []
        for node in response_data:
            domain = node.get('domain') if isinstance(node, dict) else None
            if not isinstance(domain, str) or not domain:
                continue   # a node with no usable domain is skipped, not a KeyError that ends the run
            # One of our own domains: never asked over HTTP (plan C4), and its row is pruned below
            if is_local_host(domain):
                continue
            if domain not in observer_domains:
                observer_domains.add(domain)
                nodes.append((node, domain))

        # The peers are asked INSTANCE_CHOOSER_FETCHES at a time, not one after another: asked in turn, each slow or
        # dead peer (10 s, then a 20 s retry) added to the step. Only the requests run in the pool, each in a copy of
        # this context (app, acting domain); the session is used only here, the answers taken in the shuffled order.
        def ask(domain):
            try:
                return get_request(f'https://{domain}/api/alpha/site/instance_chooser', retry=True), None
            except Exception as e:
                return None, e

        pool = ThreadPoolExecutor(max_workers=current_app.config['INSTANCE_CHOOSER_FETCHES'],
                                  thread_name_prefix='instance-chooser')
        try:
            futures = [pool.submit(copy_context().run, ask, domain) for _, domain in nodes]
            refresh_chooser_rows(session, nodes, futures)
        finally:
            pool.shutdown(cancel_futures=True)   # all taken by now, unless the run failed: then no more asked

        # Remove InstanceChooser records for domains not in main list
        existing_records = session.query(InstanceChooser).all()
        for record in existing_records:
            if record.domain not in observer_domains:
                session.delete(record)
        
        session.commit()
        
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    if get_setting('crawl_known_instances', False):
        build_instance_list.delay()


def refresh_chooser_rows(session, nodes, futures):
    """Each peer's answer from `refresh_instance_chooser`'s pool into its InstanceChooser row, in the shuffled order."""
    for (node, domain), future in zip(nodes, futures):
        fetched, failure = future.result()
        try:
            # A SAVEPOINT per domain, so a database failure drops only this domain and the
            # rest of the run, including the prune below, still happens (D364)
            with session.begin_nested():
                try:
                    # The instance_chooser API endpoint's answer, asked for above
                    if failure is not None:
                        current_app.logger.warning(f"Failed to connect to {domain}: {str(failure)}")
                        # Remove existing record if API call failed
                        existing = session.query(InstanceChooser).filter_by(domain=domain).first()
                        if existing:
                            session.delete(existing)
                        continue
                    chooser_response = fetched

                    if chooser_response.status_code == 200:
                        chooser_data = chooser_response.json()

                        uptime = node.get('uptime_alltime')
                        chooser_data['uptime'] = str(uptime) if uptime else ''

                        # Update or create InstanceChooser record
                        instance_chooser = session.query(InstanceChooser).filter_by(domain=domain).first()
                        if not instance_chooser:
                            instance_chooser = InstanceChooser(domain=domain)
                            session.add(instance_chooser)

                        # Map API response to InstanceChooser fields
                        if 'language' in chooser_data and 'id' in chooser_data['language']:
                            instance_chooser.language_id = find_language_or_create(chooser_data['language']['code'], chooser_data['language']['name']).id

                        instance_chooser.nsfw = chooser_data.get('nsfw', False)
                        instance_chooser.newbie_friendly = chooser_data.get('newbie_friendly', True)

                        # Store the full response in the data field
                        instance_chooser.data = chooser_data

                    else:
                        # 404 or other error - remove existing record if it exists
                        existing = session.query(InstanceChooser).filter_by(domain=domain).first()
                        if existing:
                            session.delete(existing)

                except Exception as e:
                    current_app.logger.warning(f"Error processing domain {domain}: {str(e)}")
                    # Remove existing record if API call failed
                    existing = session.query(InstanceChooser).filter_by(domain=domain).first()
                    if existing:
                        session.delete(existing)
        except SQLAlchemyError as e:
            current_app.logger.warning(f"Database error for domain {domain}: {str(e)}")
        session.commit()


def version_at_least(version, minimum: str) -> bool:
    """Whether the dotted `version` a peer reports is `minimum` or later, compared number by number: as strings
    '1.10.0' sorted below '1.6.0'. Each part counts by its leading digits ('0-dev' is 0); a version with none at all,
    or none given, is not known to be anything."""
    def numbers(text):
        parts = []
        for part in str(text).split('.'):
            digits = re.match(r'\d*', part.strip()).group()
            parts.append(int(digits) if digits else 0)
        return parts
    if not version or not re.match(r'\s*\d', str(version)):
        return False
    have, want = numbers(version), numbers(minimum)
    width = max(len(have), len(want))
    return have + [0] * (width - len(have)) >= want + [0] * (width - len(want))


@celery.task
def build_instance_list():
    """ Generate a json file at /static/media/known_instances.json for other instances to populate their instance chooser with """

    session = get_task_session()
    try:
        min_version = '1.6.0'
        result = [{
            'domain': current_app.config['SERVER_NAME'],
            'uptime_alltime': ''    # One day we will have real values for this. Must be a string, e.g. '98.5'
        }]
        already_seen = {current_app.config['SERVER_NAME']}

        # Initially, get the list of instances we already know about, from previous federation traffic. monitor_healthy_instances() keeps this up to date.
        locally_known_instances = session.query(Instance).filter(Instance.software == 'piefed',
                                                                 Instance.dormant == False, Instance.gone_forever == False)
        for instance in locally_known_instances:
            if not version_at_least(instance.version, min_version):   # by number, not as text ('1.10' < '1.6')
                continue
            result.append({
                'domain': instance.domain,
                'uptime_alltime': ''
            })
            already_seen.add(instance.domain)

            # For each of the already known instances, ask them which instances they know about.
            try:
                federated_instances_response = get_request(f'https://{instance.domain}/api/v3/federated_instances')
            except Exception as e:
                current_app.logger.warning(f"Failed to get federated_instances from {instance.domain}: {str(e)}")
                continue

            if federated_instances_response.status_code == 200:
                try:
                    federated_instances_data = federated_instances_response.json()
                    linked = federated_instances_data['federated_instances']['linked']
                except (ValueError, KeyError, TypeError) as e:
                    current_app.logger.warning(f"Bad federated_instances response from {instance.domain}: {str(e)}")
                    continue
                if not isinstance(linked, list):
                    current_app.logger.warning(f"Bad federated_instances response from {instance.domain}: linked "
                                               f"is not a list")
                    continue

                for federated_instance in linked:
                    # one peer's malformed entry costs only that entry, not the list for everyone
                    if not isinstance(federated_instance, dict) or not isinstance(federated_instance.get('domain'), str):
                        continue
                    domain = federated_instance['domain']
                    software = federated_instance.get('software') or ''
                    version = federated_instance.get('version') or ''
                    if domain not in already_seen and software == 'piefed' and version_at_least(version, min_version):
                        result.append({
                            'domain': domain,
                            'uptime_alltime': ''
                        })
                        already_seen.add(domain)

        # Save result to file
        ensure_directory_exists('app/static/media')
        with open("app/static/media/known_instances.json", "wb") as f:
            f.write(orjson.dumps(result))


    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def add_remote_communities():
    try:
        response = get_request('https://lemmy.world/api/v3/post/list', params={
            'community_name': 'newcommunities@lemmy.world',
            'sort': 'New',
            'limit': '50'
        }, retry=True)
    except httpx.HTTPError:
        return

    if response.status_code == 200:
        new_communities_data = response.json()
        response.close()

        # track the post IDs so we know when we hit old posts that we've already processed
        last_successful_import = get_setting('last_successful_import', 0)

        for post in reversed(new_communities_data['posts']):
            post_data = post['post']
            if post_data['featured_community']:  # skip sticky posts
                continue

            if post_data['id'] <= last_successful_import:
                continue

            add_remote_community_from_post(post_data)

            last_successful_import = post_data['id']
            set_setting('last_successful_import', last_successful_import)


def add_remote_community_from_post(post_data):
    if 'url' in post_data:
        server, community = extract_domain_and_actor(post_data['url'])
        community_lookup = ['!' + community + '@' + server]
    else:
        if 'body' not in post_data:  # posts without a body have no community link in them, e.g. https://lemmy.world/post/52957269
            return
        pattern = r'![A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
        community_lookup = re.findall(pattern, post_data.get('body') or '')   # Lemmy omits an empty body

    if len(community_lookup):
        for cl in set(community_lookup):
            if f"@{current_app.config['SERVER_NAME']}" not in cl:
                try:
                    search_for_community(cl, retry=True)   # a Celery task: it may wait (D738)
                except Exception:
                    pass


@celery.task
def delete_from_s3(s3_files_to_delete):
    delete_payload = {
        'Objects': [{'Key': key} for key in s3_files_to_delete],
        'Quiet': True  # Optional: if True, successful deletions are not returned
    }
    boto3_session = boto3.session.Session()
    s3 = boto3_session.client(
        service_name='s3',
        region_name=current_app.config['S3_REGION'],
        endpoint_url=current_app.config['S3_ENDPOINT'],
        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
    )
    try:
        s3.delete_objects(Bucket=current_app.config['S3_BUCKET'], Delete=delete_payload)
    finally:
        s3.close()


@celery.task
def clean_up_tmp(directory=None):
    DELETABLE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".mp3", ".mp4", ".avif", ".jxl"}
    ONE_DAY = 24 * 60 * 60

    now = time.time()
    if directory is None:
        directory = os.path.join(current_app.root_path, 'static', 'tmp')

    if not os.path.exists(directory):
        return

    for filename in os.listdir(directory):
        file_path = os.path.join(directory, filename)
        if os.path.isfile(file_path):
            _, ext = os.path.splitext(filename.lower())
            if ext.lower() in DELETABLE_EXTENSIONS:
                mtime = os.path.getmtime(file_path)
                if now - mtime > ONE_DAY:
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass


@celery.task
def pwn_bots():
    """ Everyone who has not responded to a reposter challenge within 24h is assumed to be a reposter"""
    session = get_task_session()
    cut_off = utcnow() - timedelta(days=1)
    try:
        with patch_db_session(session):
            for expired_challenge in BotChallenge.query.filter(BotChallenge.sent_at < cut_off, BotChallenge.is_a_bot == None).all():
                session.execute(text('UPDATE "user" SET reposter = true, reposter_override = true, suppress_crossposts = true WHERE id = :user_id'), {
                    'user_id': expired_challenge.user_id
                })
                session.execute(text('UPDATE "bot_challenge" SET is_a_bot = true WHERE id = :id'),
                                {'id': expired_challenge.id})
        session.commit()

    except Exception:
        session.rollback()
        raise

    finally:
        session.close()
