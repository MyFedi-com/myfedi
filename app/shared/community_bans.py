"""Banning a person from a community, and lifting the ban: who may, and what it does.

The website's ban and unban routes and the C2S outbox's `Block` of a person with a community as `target` (and its
`Undo`) act through these functions, so both record, federate and notify alike.
"""
from datetime import date

from app.community.util import delete_post_from_community, delete_post_reply_from_community
from app.constants import NOTIF_BAN, NOTIF_COMMUNITY, NOTIF_UNBAN
from app.extensions import cache, db
from app.models import Community, CommunityBan, CommunityMember, Notification, NotificationSubscription, Post, \
    PostReply, User, utcnow
from app.permissions import user_access
from app.shared.tasks import task_selector
from app.utils import add_to_modlog, communities_banned_from, communities_banned_from_all_users, \
    community_membership_private, joined_communities, moderating_communities, shorten_string


def may_ban(community: Community, mod: User, person: User) -> bool:
    """Whether `mod` may ban `person` from `community`, or lift their ban: a moderator of it, or a holder of 'moderate
    all communities'; never of one of its moderators. The website asks it before its forms, the C2S before acting."""
    return (community.is_moderator(mod) or user_access('moderate all communities', mod.id, on=community)) and \
        not community.is_moderator(person)


def is_banned(community: Community, person: User) -> bool:
    """Whether `person` has a ban from `community`."""
    return db.session.query(CommunityBan.user_id).filter_by(community_id=community.id, user_id=person.id).first() is not None


def ban_from_community(community: Community, person: User, mod: User, reason: str, ban_until: date | None,
                       delete_posts: bool, delete_comments: bool) -> tuple[bool, bool]:
    """Bans `person` from `community` as `mod` (the caller has asked `may_ban`): the ban, with `ban_until` kept only
    when after today; their membership marked banned; with `delete_posts` or `delete_comments`, their posts or comments
    there deleted (only those not deleted already, so that an author's own delete, or
    content hidden for another reason, keeps its marker and a restore never brings it back); the ban federated; a local person notified; the caches and their notification subscription
    cleared; the modlog. A second ban keeps the first ban's reason and end. Returns whether posts and whether comments
    were deleted, which the website tells."""
    if not is_banned(community, person):
        ban = CommunityBan(community_id=community.id, user_id=person.id, banned_by=mod.id, reason=reason)
        if ban_until is not None and ban_until > utcnow().date():
            ban.ban_until = ban_until
        db.session.add(ban)
        db.session.commit()
    membership = CommunityMember.query.filter_by(community_id=community.id, user_id=person.id).first()
    if membership:
        membership.is_banned = True
        db.session.commit()
        cache.delete_memoized(community_membership_private, person.id)
    posts = Post.query.filter(Post.user_id == person.id, Post.community_id == community.id,
                              Post.deleted.is_(False)).all() \
        if delete_posts else []
    for post in posts:
        delete_post_from_community(post.id, mod.id)
    comments = PostReply.query.filter(PostReply.user_id == person.id, PostReply.community_id == community.id,
                                     PostReply.deleted.is_(False)).all() \
        if delete_comments else []
    for comment in comments:
        delete_post_reply_from_community(comment.id, mod.id)
    task_selector('ban_from_community', user_id=person.id, mod_id=mod.id, community_id=community.id,
                  expiry=ban_until, reason=reason)
    _notify(person, community, 'You have been banned from ', NOTIF_BAN, 'user_banned_from_community')
    db.session.query(NotificationSubscription).filter(NotificationSubscription.entity_id == community.id,
                                                      NotificationSubscription.user_id == person.id,
                                                      NotificationSubscription.type == NOTIF_COMMUNITY).delete()
    add_to_modlog('ban_user', actor=mod, target_user=person, community=community, link_text=person.display_name(),
                  link=person.link())
    return bool(posts), bool(comments)


def unban_from_community(community: Community, person: User, mod: User) -> None:
    """Lifts `person`'s ban from `community` as `mod` (the caller has asked `may_ban`): the ban removed, their
    membership no longer banned, the unban federated, a local person notified, the caches cleared, the modlog. One not
    banned is unbanned all the same, as the website does."""
    CommunityBan.query.filter_by(community_id=community.id, user_id=person.id).delete()
    db.session.commit()
    membership = CommunityMember.query.filter_by(community_id=community.id, user_id=person.id).first()
    if membership:
        membership.is_banned = False
        db.session.commit()
    task_selector('unban_from_community', user_id=person.id, mod_id=mod.id, community_id=community.id,
                  expiry=utcnow(), reason='Un-banned')
    _notify(person, community, 'You have been un-banned from ', NOTIF_UNBAN, 'user_unbanned_from_community')
    add_to_modlog('unban_user', actor=mod, target_user=person, community=community, link_text=person.display_name(),
                  link=person.link())


def _notify(person: User, community: Community, title: str, kind: int, subtype: str) -> None:
    """Tells a local `person` of a ban or unban, and clears the cached lists a ban changes."""
    if person.is_local():
        cache.delete_memoized(joined_communities, person.id)
        cache.delete_memoized(moderating_communities, person.id)
        db.session.add(Notification(title=shorten_string(title + community.title), url='/notifications',
                                    user_id=person.id, author_id=1, notif_type=kind, subtype=subtype,
                                    targets={'gen': '0', 'community_id': community.id}))
        person.unread_notifications += 1
        db.session.commit()
    cache.delete_memoized(communities_banned_from, person.id)
    cache.delete_memoized(communities_banned_from_all_users)
