"""Builders shared by the whole suite: database rows, a peer's ActivityPub documents, and signed inbox requests.

Each row builder sets the minimum needed for a valid row and commits, so the object has an id. If Postgres rejects an
insert for a missing NOT NULL column, add that column here rather than in the test. A builder should only make rows
the product can make: a test on an impossible row proves nothing.
"""

import itertools
import json
import uuid
from collections.abc import Iterable
from datetime import datetime

from unittest.mock import patch

from bs4 import BeautifulSoup
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from flask import current_app
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from flask_login import login_user

from app import db, storefront
from app.storefront import DomainInfo
from app.activitypub import signature_rfc9421
from app.activitypub.signature import HttpSignature, RsaKeys, http_date
from app.constants import NOTIF_POST, NOTIF_REPORT
from app.utils import markdown_to_html
from app.models import (ActivityPubLog, BannedInstances, ChatMessage, Community, CommunityBan, CommunityBlock,
                        CommunityFlair, CommunityFlairBlock, CommunityJoinRequest, CommunityMember, Conversation,
                        Domain, DomainBlock, Feed, FeedItem, FeedJoinRequest, FeedMember, File, Instance, InstanceBan,
                        InstanceBlock, Notification, NotificationSubscription, Poll, PollChoice, Post, PostReply,
                        PostReplyBookmark, PostReplyVote, PostVote, Role, RolePermission, RolePermissionDomain, Site, SiteDomain, User, DomainConfig,
                        UserBlock, UserFollower, UserFollowRequest, UserRegistration, hidden_posts, read_posts,
                        role_grant, utcnow)
from app.utils import get_deduped_post_ids


from app.permissions import STAFF_PERMISSIONS
def config_of(domain) -> DomainConfig:
    """The configuration row domain `domain` (a DomainInfo or a SiteDomain row) writes to: a sister's own, made empty
    the first time; the default domain's is the row with no domain (app.domain_config)."""
    return db.session.get(SiteDomain, domain.id).config()


def configure(domain, **values) -> DomainConfig:
    """Set `values` on domain `domain`'s configuration row (`config_of`); the caller commits."""
    row = config_of(domain)
    for name, value in values.items():
        setattr(row, name, value)
    return row


def make_instance(domain: str, software: str = 'mastodon') -> Instance:
    """A new Instance row, or the hosted domain's row when a SiteDomain already names `domain`: a domain row makes
    its own instance row on insert, and a test that adds the primary domain before its instance gets that row back
    rather than a second one the unique domain index refuses."""
    instance = db.session.query(Instance).join(SiteDomain, SiteDomain.instance_id == Instance.id) \
        .filter(Instance.domain == domain).first()
    if instance is None:
        instance = Instance(domain=domain)
        db.session.add(instance)
    instance.software = software
    db.session.commit()
    return instance


# Generating an RSA keypair is slow, so keyed actors share a pool, handed out in rotation. A test gets a different key
# for each of up to _KEYPAIR_POOL_SIZE actors, which the signature tests need.
_KEYPAIR_POOL_SIZE = 16
_KEYPAIR_POOL = []
_KEYPAIR_TURN = itertools.count()


def a_keypair() -> tuple[str, str]:
    """One of the session's pre-generated RSA keypairs."""
    if not _KEYPAIR_POOL:
        _KEYPAIR_POOL.extend(RsaKeys.generate_keypair()
                             for _ in range(_KEYPAIR_POOL_SIZE))
    return _KEYPAIR_POOL[next(_KEYPAIR_TURN) % _KEYPAIR_POOL_SIZE]


def make_user(instance, name: str, local: bool = False, with_keys: bool = False) -> User:
    """A User. A local one has ap_id None; a remote one has a full actor URI and its instance's domain as ap_domain, as
    find_actor_or_create stores it.

    Pass with_keys=True for a user that sends a signed activity: signing fails on a user without a private key, before
    any HTTP request is attempted.
    """
    private_key, public_key = a_keypair() if with_keys else (None, None)
    user = User(
        user_name=name,
        email=f'{name}@example.com',
        instance_id=instance.id if instance else 1,
        verified=True,
        banned=False,
        private_key=private_key,
        public_key=public_key,
        ap_id=None if local else f'{name}@{instance.domain}',
        ap_domain=None if local else instance.domain,
        ap_profile_id=None if local else f'https://{instance.domain}/users/{name}',
        ap_public_url=None if local else f'https://{instance.domain}/users/{name}',
        ap_inbox_url=None if local else f'https://{instance.domain}/users/{name}/inbox',
        # Stored at creation; a test of an older row, made before the column existed, sets it to None.
        ap_own_inbox_url=None if local else f'https://{instance.domain}/users/{name}/inbox',
    )
    db.session.add(user)
    db.session.commit()
    return user


def make_feed_viewer(instance, name: str, local: bool = False, with_keys: bool = False) -> User:
    """make_user with hide_nsfw and hide_nsfl zeroed, for a User passed as `current_user` into a feed query.

    Both columns default to 1, so a plain make_user viewer filters NSFW and NSFL posts in tests that are not about
    those preferences. A test of the preferences themselves sets them on its own viewer instead. Use make_user for an
    author, booster or other non-viewing actor.
    """
    viewer = make_user(instance, name, local=local, with_keys=with_keys)
    viewer.hide_nsfw = 0
    viewer.hide_nsfl = 0
    db.session.commit()
    return viewer


def feed_ids(app, viewer, community_ids, sort='new', **kwargs):
    """The post ids get_deduped_post_ids returns for `viewer`, logged in.

    A fresh result_id on every call bypasses the Redis cache, so each call runs the query again instead of replaying an
    earlier answer.
    """
    with app.test_request_context('/'):
        login_user(viewer)
        return get_deduped_post_ids(uuid.uuid4().hex, community_ids, sort, **kwargs)


def make_community(name: str = 'microblogs', host: str = 'test.piefed.local', kind: str = None) -> Community:
    """A Community whose ActivityPub identity is published on `host`.

    Its instance and owner are the rows with id 1, which must exist (`seed_community_owner`). Pass another `host` when
    a test compares the community's host with a post's, or fetches from it: get_request refuses '.local' hosts.
    """
    community = Community(
        name=name,
        title=name,
        instance_id=1,
        user_id=1,
        ap_profile_id=f'https://{host}/c/{name}',
        ap_public_url=f'https://{host}/c/{name}',
        ap_followers_url=f'https://{host}/c/{name}/followers',
        ap_domain=host,
        subscriptions_count=0,
        local_only=False,
        nsfw=False,
    )
    if kind is not None:
        community.kind = kind
    db.session.add(community)
    db.session.commit()
    return community


def make_feed(instance, name: str = 'peerfeed', public: bool = False,
              local: bool = False, with_keys: bool = False) -> Feed:
    """A Feed as another server's, or as a local one that still has an ap_id. `ap_profile_id` contains '/f/', which
    the remote actor lookup branches on.

    With `local=True` the feed is local only through its profile URL, never through a missing ap_id: use
    `make_local_feed` for a lookup that filters on ap_id None, as webfinger's does.
    """
    host = 'test.piefed.local' if local else instance.domain
    feed = Feed(name=name, title=name, instance_id=instance.id,
                public=public,
                ap_id=f'{name}@{host}', ap_domain=host,
                ap_profile_id=f'https://{host}/f/{name}',
                ap_public_url=f'https://{host}/f/{name}',
                ap_fetched_at=utcnow())
    if with_keys:
        private_key, public_key = a_keypair()
        feed.private_key = private_key
        feed.public_key = public_key
    db.session.add(feed)
    db.session.commit()
    return feed


def make_local_feed(name: str = 'localfeed', public: bool = False, domain: DomainInfo | None = None,
                    user=None) -> Feed:
    """A local Feed as the product makes one: ap_id None, a machine_name and all its URLs, on `domain` or else the
    primary domain. webfinger, /f/<name> and its RSS can find it, which they cannot for a `make_feed` row.
    """
    if domain is None:
        base, instance_id, authority, domain_id = (f"https://test.piefed.local/f/{name}", 1, 'test.piefed.local',
                                                   storefront.primary_domain().id)
    else:
        base, instance_id, authority, domain_id = (f"{storefront.domain_base_url(domain)}/f/{name}",
                                                   storefront.instance_id_of(domain),
                                                   storefront.domain_authority(domain), domain.id)
    feed = Feed(name=name, machine_name=name, title=name, instance_id=instance_id,
                public=public, site_domain_id=domain_id, user_id=user.id if user else None,
                ap_profile_id=base,
                ap_public_url=base,
                ap_followers_url=f"{base}/followers",
                ap_following_url=f"{base}/following",
                ap_outbox_url=f"{base}/outbox",
                ap_domain=authority)
    db.session.add(feed)
    db.session.commit()
    return feed


def make_feed_item(feed: Feed, community: Community) -> FeedItem:
    """One community's membership of a feed. Add creates these; Remove deletes them."""
    item = FeedItem(feed_id=feed.id, community_id=community.id)
    db.session.add(item)
    db.session.commit()
    return item


def make_feed_member(user: User, feed: Feed, is_owner: bool = False) -> FeedMember:
    """A user's subscription to a feed; Feed.subscribed() reads is_owner and is_banned, both False by default."""
    member = FeedMember(feed_id=feed.id, user_id=user.id, is_owner=is_owner)
    db.session.add(member)
    db.session.commit()
    return member


def make_community_join_request(user: User, community: Community,
                                joined_via_feed: bool = False) -> CommunityJoinRequest:
    """The row Accept and Reject consume. The a.gup.pe Accept path looks it up by the last path segment of the
    activity's string object, so a test builds that string from this row's uuid."""
    jr = CommunityJoinRequest(user_id=user.id, community_id=community.id,
                              joined_via_feed=joined_via_feed)
    db.session.add(jr)
    db.session.commit()
    return jr


def make_feed_join_request(user: User, feed: Feed) -> FeedJoinRequest:
    jr = FeedJoinRequest(user_id=user.id, feed_id=feed.id)
    db.session.add(jr)
    db.session.commit()
    return jr


def make_user_follow_request(requestor: User, target: User) -> UserFollowRequest:
    """user_id is the requestor; follow_id is who they asked to follow."""
    jr = UserFollowRequest(user_id=requestor.id, follow_id=target.id)
    db.session.add(jr)
    db.session.commit()
    return jr


def peer_instance(domain: str = 'peer.example') -> Instance:
    """The Instance row of a peer, created before the call under test so that find_instance_id finds it, instead of
    inserting a sparse row and fetching the peer's nodeinfo."""
    return make_instance(domain)


def seed_community_owner(domain: str = 'peer.example') -> Instance:
    """The Instance and the local User with id 1, which make_community's hardcoded instance_id and user_id need. Call it
    before any other row is made. Returns the Instance, to hang a remote actor off."""
    instance = make_instance(domain)
    make_user(None, 'communityowner', local=True)
    return instance


def make_post(community, user, ap_id: str, title: str = 'a post', private: bool = False,
              microblog: bool = False) -> Post:
    """A published Post.

    Use microblog=True in a test of how ingested content shows in feeds: it sets the columns new_post() sets for a
    Mastodon Note with no 'name' (empty title, private, microblog, a body_html). Passing private= alone sets the column
    without the rest of that shape. body_html is set because the RSS route needs a title or a description, and the
    product always stores one of them.

    Post.private marks a microblog; it does not mean followers-only, since create_post() refuses such objects. It hides
    the post from search, tags, domains and profiles, but not from its own community's listing or RSS.
    PostReply.private is the one that means followers-only.
    """
    body_html = None
    if microblog:
        private = True
        title = ''
        body_html = '<p>a short toot</p>'
    post = Post(
        community_id=community.id,
        user_id=user.id,
        title=title,
        body_html=body_html,
        ap_id=ap_id,
        instance_id=user.instance_id,
        posted_at=utcnow(),
        last_active=utcnow(),
        from_bot=False,
        nsfw=False,
        deleted=False,
        private=private,
        microblog=microblog,
    )
    db.session.add(post)
    db.session.commit()
    return post


def make_site() -> Site:
    """The Site row with id 1, which new_post() and most pages look up. db_session does not create it, so a test that
    reaches either calls this first.
    """
    private_key, public_key = a_keypair()   # get_site_as_dict generates a pair for a keyless row, which is slow
    site = Site(name='Test Site', blocked_phrases='', private_key=private_key, public_key=public_key, private_instance=False)
    db.session.add(site)
    db.session.commit()
    return site


def grant_permission(user: User, permission: str) -> Role:
    """Create a Role carrying `permission`, and grant it to `user` instance-wide.

    `user_access(permission, user.id)` reads role_permission joined to `role_grant`. The role is named after the
    permission, so a second grant of the same permission reuses it (role names are unique).
    """
    role = Role.query.filter_by(name=f'role-{permission}').first()
    if role is None:
        role = Role(name=f'role-{permission}')
        db.session.add(role)
        db.session.commit()
        db.session.add(RolePermission(role_id=role.id, permission=permission))
    grant_role(user, role)
    return role


# Every permission that was split from the legacy 'administer all communities', so what a role holding that one has
# after the migration (migrations/versions/c5f9e3b7a2d1_split_permissions.py).
COMMUNITY_ADMINISTRATION = ('moderate all communities', 'remove and restore content', 'turn comments off',
                            'manage topics', 'manage blocklists', 'view vote analytics',
                            'manage media', 'manage remote instances', 'administer communities pages')


# The same for the legacy 'change instance settings'.
INSTANCE_SETTINGS = ('change instance settings', 'manage domains', 'masquerade', 'send newsletter',
                     'manage remote instances', 'edit domain branding')


def grant_permissions(user: User, *permissions: str) -> None:
    """`grant_permission` for each of `permissions`."""
    for permission in permissions:
        grant_permission(user, permission)


def staff_role() -> Role:
    """A Staff role for a test with no domains of its own: what the seeded one holds, reaching every domain, without
    user administration, which seeds on the primary domain alone. A test of the seeded role itself uses
    app.roles.seed_default_roles. Staff is an ordinary role found by its permissions, never by its name."""
    role = Role.query.filter_by(name='Staff').first()
    if role is None:
        role = Role(name='Staff', listed_publicly=True, listed_on_about=True)
        for permission in STAFF_PERMISSIONS:
            if permission != 'administer all users':
                role.permissions.append(RolePermission(permission=permission))
        db.session.add(role)
        db.session.commit()
    return role


def admin_role() -> Role:
    """The built-in Admin role, made if this test has none yet."""
    role = Role.admin()
    if role is None:
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
    return role


def grant_role(user: User, role: Role) -> None:
    """Grant `role` to `user`; granting it again changes nothing. `limit_role` says which domains it reaches."""
    db.session.execute(postgresql_insert(role_grant).values(user_id=user.id, role_id=role.id).on_conflict_do_nothing())
    db.session.commit()


def limit_role(role: Role, *domains) -> Role:
    """Limit every permission `role` holds to `domains` (rows or ids), as the role form's "Selected domains" does."""
    ids = [getattr(domain, 'id', domain) for domain in domains]
    for row in RolePermission.query.filter_by(role_id=role.id):
        row.all_domains = False
        row.domains = [RolePermissionDomain(role_id=role.id, permission=row.permission, site_domain_id=domain_id)
                       for domain_id in ids]
    db.session.commit()
    return role


def make_admin(user: User) -> User:
    """Give `user` the built-in Admin role."""
    grant_role(user, admin_role())
    return user


def make_community_member(user: User, community: Community, is_moderator: bool = False) -> CommunityMember:
    """Make `user` a member of `community`, or give the membership they have already the role asked for."""
    member = CommunityMember.query.filter_by(user_id=user.id, community_id=community.id).first()
    if member is None:
        member = CommunityMember(user_id=user.id, community_id=community.id)
        db.session.add(member)
    member.is_moderator = is_moderator
    member.is_owner = False
    member.is_banned = False
    db.session.commit()
    return member


def ban_user_from_community(user: User, community: Community) -> CommunityBan:
    """A CommunityBan with no banner. For the row `ban_user` makes, which names one, use make_community_ban; for a ban
    from a whole instance, make_instance_ban."""
    ban = CommunityBan(
        user_id=user.id,
        community_id=community.id,
        banned_by=None,
        reason='test ban',
    )
    db.session.add(ban)
    db.session.commit()
    return ban


def make_community_ban(user: User, community: Community, banned_by: User = None,
                       reason: str = '', ban_until=None) -> CommunityBan:
    """The row `ban_user` checks for before creating its own, and the row `unban_user` deletes.

    CommunityBan's primary key is user_id and community_id together, so a test that asserts the row is gone queries by
    both. `banned_by` defaults to the community's owner, since `ban_user` never leaves it NULL.
    """
    ban = CommunityBan(
        user_id=user.id,
        community_id=community.id,
        banned_by=banned_by.id if banned_by else community.user_id,
        reason=reason,
        ban_until=ban_until,
    )
    db.session.add(ban)
    db.session.commit()
    return ban


def make_instance_ban(user: User, instance: Instance) -> InstanceBan:
    """A ban of `user` from `instance`, which banned_instances() and communities_banned_from() read. Its primary key is
    (user_id, instance_id)."""
    ban = InstanceBan(user_id=user.id, instance_id=instance.id)
    db.session.add(ban)
    db.session.commit()
    return ban


def make_post_reply(post: Post, user: User, body: str = 'a reply') -> PostReply:
    """A PostReply under `post`, authored by `user`.

    `body_html` is always set, as in the product: the reply teaser cannot render None. `path` and `root_id` are left
    unset, because some tests need a parent without a path to reach new_reply's branch for it; a test that needs a real
    path sets it itself.
    """
    reply = PostReply(
        user_id=user.id,
        post_id=post.id,
        community_id=post.community_id,
        instance_id=user.instance_id,
        body=body,
        body_html=markdown_to_html(body),
        posted_at=utcnow(),
        deleted=False,
    )
    db.session.add(reply)
    db.session.commit()
    return reply


def make_post_reply_bookmark(user: User, reply: PostReply) -> PostReplyBookmark:
    bookmark = PostReplyBookmark(user_id=user.id, post_reply_id=reply.id)
    db.session.add(bookmark)
    db.session.commit()
    return bookmark


def make_post_reply_vote(user: User, reply: PostReply, effect: float) -> PostReplyVote:
    """A vote by `user` on `reply`: effect=1.0 for an upvote, -1.0 for a downvote."""
    vote = PostReplyVote(user_id=user.id, author_id=reply.user_id, post_reply_id=reply.id,
                         effect=effect)
    db.session.add(vote)
    db.session.commit()
    return vote


def make_notification_subscription(user: User, entity_id: int, type_: int,
                                   name: str = 'sub') -> NotificationSubscription:
    """A subscription of `user` to entity `entity_id` of kind `type_`, such as NOTIF_REPLY for a reply."""
    subscription = NotificationSubscription(name=name, type=type_, entity_id=entity_id,
                                            user_id=user.id)
    db.session.add(subscription)
    db.session.commit()
    return subscription


def make_notification(user: User, post: Post, notif_type: int = NOTIF_POST,
                      title: str = 'a notification') -> Notification:
    """A Notification whose `targets` names `post`, which is how `delete_object`'s cleanup finds it. The cleanup skips
    the report kinds (NOTIF_REPORT, NOTIF_REPORT_ESCALATION), so `notif_type` decides whether the row survives.
    """
    notification = Notification(
        title=title,
        user_id=user.id,
        author_id=user.id,
        notif_type=notif_type,
        targets={'post_id': post.id},
    )
    db.session.add(notification)
    db.session.commit()
    return notification


def make_user_block(blocker: User, blocked: User) -> UserBlock:
    block = UserBlock(blocker_id=blocker.id, blocked_id=blocked.id)
    db.session.add(block)
    db.session.commit()
    return block


def make_follow(local_user, remote_user, is_accepted=True, is_inward=False) -> UserFollower:
    """local_user follows remote_user, or with is_inward=True remote_user follows local_user, which must not open feed
    visibility of what remote_user posts or boosts.

    is_accepted: None = request sent (pending), True = accepted, False = rejected. An accepted outward follow also bumps
    `local_user.num_following`, as production does: get_deduped_post_ids reads that counter, not the rows, to decide
    whether to look at follows at all.
    """
    follow = UserFollower(
        local_user_id=local_user.id,
        remote_user_id=remote_user.id,
        is_accepted=is_accepted,
        is_inward=is_inward,
    )
    db.session.add(follow)
    if is_accepted is True and not is_inward:
        local_user.num_following = (local_user.num_following or 0) + 1
    db.session.commit()
    return follow


def make_domain(name: str) -> Domain:
    """A Domain row, which DomainBlock and Post.domain_id refer to."""
    domain = Domain(name=name)
    db.session.add(domain)
    db.session.commit()
    return domain


def make_domain_block(user: User, domain: Domain) -> DomainBlock:
    block = DomainBlock(user_id=user.id, domain_id=domain.id)
    db.session.add(block)
    db.session.commit()
    return block


def make_instance_block(user: User, instance: Instance) -> InstanceBlock:
    block = InstanceBlock(user_id=user.id, instance_id=instance.id)
    db.session.add(block)
    db.session.commit()
    return block


def make_community_block(user: User, community: Community) -> CommunityBlock:
    block = CommunityBlock(user_id=user.id, community_id=community.id)
    db.session.add(block)
    db.session.commit()
    return block


def make_chat_message(sender: User, recipient: User, ap_id: str, *,
                      body: str = 'a message', deleted: bool = False) -> ChatMessage:
    """A private message, for the Undo and Delete tests, which find it by `ap_id` and `sender_id`. It belongs to no
    conversation: set conversation_id (`make_conversation`) when the code under test reads it.
    """
    message = ChatMessage(
        sender_id=sender.id,
        recipient_id=recipient.id,
        body=body,
        ap_id=ap_id,
        deleted=deleted,
    )
    db.session.add(message)
    db.session.commit()
    return message


def make_conversation(sender: User, recipient: User) -> Conversation:
    """A two-party conversation, as process_chat builds one. Both are appended as members because
    Conversation.find_existing_conversation looks only at membership; `user_id` just records who began it.
    """
    conversation = Conversation(user_id=sender.id)
    conversation.members.append(sender)
    conversation.members.append(recipient)
    db.session.add(conversation)
    db.session.commit()
    return conversation


def mark_post_read(user: User, post: Post) -> None:
    """Record that `user` read `post`. Feeds leave it out when the viewer's hide_read_posts is set."""
    db.session.execute(read_posts.insert().values(user_id=user.id, read_post_id=post.id))
    db.session.commit()


def hide_post(user: User, post: Post) -> None:
    """Record that `user` hid `post`. Feeds always leave such a post out for that viewer."""
    db.session.execute(hidden_posts.insert().values(user_id=user.id, hidden_post_id=post.id))
    db.session.commit()


def make_community_flair(community: Community, name: str = 'flair', ap_id: str = None,
                         text_color: str = '#000000',
                         background_color: str = '#DEDDDA') -> CommunityFlair:
    """A CommunityFlair of `community`, on no post. The colours default to those the API gives a new flair: no path in
    the product leaves them NULL, and a flair without one fails the response schema.
    """
    flair = CommunityFlair(community_id=community.id, flair=name, ap_id=ap_id,
                           text_color=text_color,
                           background_color=background_color)
    db.session.add(flair)
    db.session.commit()
    return flair


def make_post_flair(post: Post, name: str = 'flair') -> CommunityFlair:
    """A CommunityFlair of `post`'s community, attached to `post`: a flair belongs to a community, and posts share it
    through the `post_flair` table."""
    flair = make_community_flair(post.community, name)
    post.flair.append(flair)
    db.session.commit()
    return flair


def make_flair_block(user: User, flair: CommunityFlair) -> CommunityFlairBlock:
    """A block by `user` of `flair`, in the flair's own community. Feeds then leave out that community's posts that
    carry it."""
    block = CommunityFlairBlock(user_id=user.id, community_id=flair.community_id,
                                community_flair_id=flair.id)
    db.session.add(block)
    db.session.commit()
    return block


def make_activitypub_log(activity_id: str, *, direction: str = 'in',
                         activity_type: str = 'Create', activity_json: str = None,
                         result: str = 'success', exception_message: str = None) -> ActivityPubLog:
    """The row `activities_json` and `activity_result` read.

    `activity_id` is the full URI both endpoints match on: `<domain base URL>/activities/{type}/{id}` for the first,
    `https://{id}` for the second. `activity_json` is a JSON string, not a dict.
    """
    log = ActivityPubLog(
        direction=direction,
        activity_id=activity_id,
        activity_type=activity_type,
        activity_json=activity_json,
        result=result,
        exception_message=exception_message,
        created_at=utcnow(),
    )
    db.session.add(log)
    db.session.commit()
    return log


def make_post_vote(user: User, post: Post, effect: float) -> PostVote:
    """A vote by `user` on `post`. Post's score and ranking columns are only recalculated when the product casts a vote,
    so a test of sort order sets those on the post instead."""
    vote = PostVote(user_id=user.id, author_id=post.user_id, post_id=post.id, effect=effect)
    db.session.add(vote)
    db.session.commit()
    return vote


def make_poll(post: Post, *, mode: str = 'single', local_only: bool = False,
              end_poll: datetime = None) -> Poll:
    """The poll of `post`, which has at most one: post_id is the primary key."""
    poll = Poll(post_id=post.id, mode=mode, local_only=local_only, end_poll=end_poll)
    db.session.add(poll)
    db.session.commit()
    return poll


def make_poll_choice(post: Post, choice_text: str, *, sort_order: int = 0) -> PollChoice:
    """One option on `post`'s poll. An incoming vote names it by `choice_text`: use the exact text it carries."""
    choice = PollChoice(post_id=post.id, choice_text=choice_text, sort_order=sort_order)
    db.session.add(choice)
    db.session.commit()
    return choice


# The public key every peer actor document below carries. actor_json_to_model stores it without parsing it, so a marker
# string is enough.
PEER_ACTOR_PUBLIC_KEY_PEM = '-----BEGIN PUBLIC KEY-----\nnot-a-real-key\n-----END PUBLIC KEY-----\n'

# Where each actor type's id lives on a peer, following the Lemmy/PieFed URL convention.
_PEER_ACTOR_PATH = {'Person': 'u', 'Service': 'u', 'Application': 'u', 'Group': 'c', 'Feed': 'f'}


def peer_actor_json(actor_type: str = 'Person', name: str = 'alice',
                    server: str = 'peer.example',
                    fields: dict = None,
                    omit: Iterable[str] = ()) -> dict:
    """A peer's actor document, shaped as actor_json_to_model receives it.

    The baseline holds only the keys that function reads without a default for the type, plus `inbox`, so a test meets
    the defaults unless it opts in to more. A Feed without `attributedTo` or `moderators` is refused: a Feed test names
    its owners itself.

    `fields` is a mapping merged over the baseline: several keys, such as 'lemmy:tagsForPosts' and '@context', are not
    Python identifiers, so keyword arguments would not do. `omit` then deletes top-level keys, because absence and None
    differ to that code; a key the document does not carry raises KeyError, so a misspelling cannot pass silently.

    `name` is both the preferredUsername and the last path segment of the id; pass fields={'id': ...} to break that.
    """
    path = _PEER_ACTOR_PATH.get(actor_type, 'u')
    actor_id = f'https://{server}/{path}/{name}'
    document = {
        'type': actor_type,
        'id': actor_id,
        'preferredUsername': name,
        'publicKey': {'id': f'{actor_id}#main-key', 'owner': actor_id,
                      'publicKeyPem': PEER_ACTOR_PUBLIC_KEY_PEM},
    }
    if actor_type in ('Group', 'Feed'):
        document['name'] = name.replace('_', ' ').title()
        document['inbox'] = f'{actor_id}/inbox'
        document['outbox'] = f'{actor_id}/outbox'
    if actor_type == 'Feed':
        document['following'] = f'{actor_id}/following'
    if fields:
        document.update(fields)
    for key in omit:
        if key not in document:
            raise KeyError(
                f'peer_actor_json: cannot omit {key!r}, this {actor_type} document '
                f'has no such key. It carries: {sorted(document)}')
        del document[key]
    return document


# The host every activity envelope below is published from, and the two URIs derived from it.
PEER_OBJECT_HOST = 'remote.example'
PEER_ACTOR_URI = f'https://{PEER_OBJECT_HOST}/u/alice'
PEER_OBJECT_URI = f'https://{PEER_OBJECT_HOST}/objects/1'


def announce_activity(object_uri: str = PEER_OBJECT_URI, actor: str = PEER_ACTOR_URI,
                      host: str = PEER_OBJECT_HOST) -> dict:
    """The smallest well-formed Announce naming `object_uri`, as the inbox receives it. `actor` and `object_uri` are
    separate because the guards it feeds are about the two naming different hosts.
    """
    return {'id': f'https://{host}/activities/1', 'type': 'Announce',
            'actor': actor, 'object': object_uri}


def note_document(attributed_to: str = PEER_ACTOR_URI, uri: str = PEER_OBJECT_URI,
                  fields: dict = None) -> dict:
    """The Note an announce_activity's 'object' URI dereferences to; `fields` is merged over it.

    It carries no addressing on purpose: activitypub_visibility calls such an object 'direct' and create_post refuses
    it, so a test that wants a Post says so with fields={'to': [AS_PUBLIC_URI]}.
    """
    document = {'id': uri, 'type': 'Note', 'content': 'hello', 'attributedTo': attributed_to}
    if fields:
        document.update(fields)
    return document


# The canonical spelling of public addressing; the app also accepts 'as:Public' and 'Public'.
AS_PUBLIC_URI = 'https://www.w3.org/ns/activitystreams#Public'
AS_CONTEXT = 'https://www.w3.org/ns/activitystreams'


def give_site_a_key() -> Site:
    """A keypair on Site row 1, the primary domain's instance actor. A test whose code signs as the instance actor needs
    one: `federation_urls.instance_actor_signing` raises MissingInstanceKey for a row with none."""
    site = db.session.get(Site, 1)
    site.private_key, site.public_key = a_keypair()
    db.session.commit()
    return site


def seed_signing_site() -> Site:
    """A Site row (id 1) with a private key of its own, for a test of a fetch signed as the instance actor."""
    site = make_site()
    private_key, _public_key = a_keypair()
    site.private_key = private_key
    db.session.commit()
    return site


def serve_remote_object(http_mock, uri: str = PEER_OBJECT_URI, document: dict = None,
                        status: int = 200, content: bytes = None):
    """Register the one respx route a resolver's fetch of `uri` will hit, and return the document it serves.

    Pair it with `resolvable_remote_author` to test the functions that fetch a remote object and store it. Any other
    request the code makes is unmatched and raises, and a route that is never fetched fails the test at teardown.

    `document` defaults to a Note by an author on PEER_OBJECT_HOST, the default uri's own host, which passes
    create_resolved_object's author-host check. `{}` and `[]` are served as given. `content` replaces the body with raw
    bytes, to reach the parse failure, and makes this return None.
    """
    if content is not None:
        http_mock.get(uri).respond(status, content=content,
                                   headers={'content-type': 'application/json'})
        return None
    if document is None:
        document = note_document(uri=uri)
    http_mock.get(uri).respond(status, json=document)
    return document


def resolvable_remote_author(instance: Instance, name: str = 'alice') -> User:
    """A remote User row that find_actor_or_create resolves without any HTTP: a fresh `ap_fetched_at` stops
    schedule_actor_refresh from fetching the profile. For create_resolved_object to accept a document as this user's,
    its 'attributedTo' must be https://{instance.domain}/users/{name}.
    """
    user = make_user(instance, name)
    user.ap_fetched_at = utcnow()
    # What can_create_post and can_create_post_reply check for an instance ban.
    user.ap_domain = instance.domain
    db.session.commit()
    return user


def inbox_activity(actor, *, activity_type: str = 'Like', object_uri: str = None, **fields) -> dict:
    """The least an activity needs to get past shared_inbox's field check: a test that wants a field missing deletes it.

    `id` is unique per call because shared_inbox remembers it in Redis to suppress duplicates, so a fixed one would make
    tests interfere. `to` and `cc` are left to the caller, since no single default is a real shape: Lemmy's votes carry
    neither, and Mastodon addresses by visibility. The recorded documents (tests/fixtures/ap_documents/) are the tests
    of realistic whole activities.
    """
    activity = {
        '@context': AS_CONTEXT,
        'id': f'{actor.ap_profile_id}/activities/{uuid.uuid4().hex}',
        'type': activity_type,
        'actor': actor.ap_profile_id,
        'object': object_uri or f'https://{actor.instance.domain}/objects/1',
    }
    activity.update(fields)
    return activity


def rfc9421_inbox_post(client, activity: dict, sender, *, path: str = '/inbox', key_id: str = None,
                       date: bool = False):
    """POST `activity` to `path` with a real RFC 9421 signature made by `sender` (production's signer).

    No Date header unless `date`: an RFC 9421 signature carries its own `created` time."""
    host = current_app.config['SERVER_NAME']
    body = json.dumps(activity).encode('utf8')
    headers = signature_rfc9421.sign('post', f'https://{host}{path}', body, sender.private_key,
                                     key_id or f'{sender.ap_profile_id}#main-key')
    headers['Host'] = host
    if date:
        headers['Date'] = http_date()
    return client.post(path, data=body, headers=headers, content_type='application/activity+json')


def signed_inbox_post(client, activity: dict, sender, *, path: str = '/inbox',
                      body: bytes = None):
    """POST `activity` to `path` with a real HTTP signature made by `sender`, by production's own signer.

    `sender` must have been built with `make_user(..., with_keys=True)`. `body` replaces the bytes sent but not the
    signature, for a digest that does not match. For a Host that does not match, change the header after signing: this
    signs and sends the same one.
    """
    from app.activitypub.signature import HttpSignature
    host = current_app.config['SERVER_NAME']
    _uri, headers, body_bytes = HttpSignature.signed_request(
        f'https://{host}{path}', activity, sender.private_key,
        f'{sender.ap_profile_id}#main-key', send_via_async=True)
    return client.post(path, data=body if body is not None else body_bytes,
                       headers=headers, content_type='application/activity+json')


def cavage_signed_headers(private_key: str, key_id: str, *, method: str = 'post', path: str = '/inbox',
                          body: bytes = b'', signed=('(request-target)', 'host', 'date', 'digest'),
                          host: str = None) -> dict:
    """Headers for a draft-cavage signature over exactly the header names in `signed`.

    HttpSignature.signed_request always signs its own fixed set, so a test that needs a signature leaving a required
    header out builds it here. Host, Date and Digest are always sent, but only the names in `signed` are covered. The
    key loading, padding and hash are production's.
    """
    host = host or current_app.config['SERVER_NAME']
    values = {'(request-target)': f'{method} {path}', 'host': host, 'date': http_date(),
              'digest': HttpSignature.calculate_digest(body)}
    signed_string = '\n'.join(f'{name}: {values[name]}' for name in signed)
    key = HttpSignature._get_private_key_instance(private_key)
    signature = key.sign(signed_string.encode('ascii'), padding.PKCS1v15(), hashes.SHA256())
    return {'Host': host, 'Date': values['date'], 'Digest': values['digest'],
            'Signature': HttpSignature.compile_signature({'keyid': key_id, 'headers': list(signed),
                                                          'signature': signature, 'algorithm': 'rsa-sha256'})}


def signed_get_headers(path: str, signer, *, key_id: str = None) -> dict:
    """Headers for a GET of `path` on this instance, signed with `signer`'s private key by production's own signer, as a
    peer doing an authorized fetch would send them.

    The signer's outbound-URI guard refuses '.local' hosts such as this one, so it is doubled for that call only.
    `key_id` overrides the keyId, for GoToSocial-style '/main-key' ids or a mixed-case host.
    """
    from app.activitypub.signature import HttpSignature
    host = current_app.config['SERVER_NAME']
    with patch('app.activitypub.signature.is_invalid_get_request_uri', return_value=False):
        _uri, headers, _body = HttpSignature.signed_request(
            f'https://{host}{path}', None, signer.private_key,
            key_id or f'{signer.ap_profile_id}#main-key', method='get', send_via_async=True)
    return headers


def make_user_registration(user: User, answer: str = 'why', status: int = 0) -> UserRegistration:
    """A pending application (status 0). `warning` starts empty: app/shared/tasks/users.py writes it."""
    application = UserRegistration(user_id=user.id, answer=answer, status=status)
    db.session.add(application)
    db.session.commit()
    return application


def make_file(file_path: str = None, source_url: str = None) -> File:
    """A File row, for controlling what `Community.icon_image()` or `Community.header_image()` returns.

    Assign it to `community.icon` for the first and `community.image` for the second: they are different columns. Both
    prefer `file_path` over `source_url`. Pass an absolute URL or a '/static/...' path to choose which kind they return;
    one that starts with `app/` is rewritten.
    """
    f = File(file_path=file_path, source_url=source_url)
    db.session.add(f)
    db.session.commit()
    return f


def make_banned_instance(domain: str) -> BannedInstances:
    """A row that makes `instance_banned(domain)` True, by exact domain."""
    banned = BannedInstances(domain=domain)
    db.session.add(banned)
    db.session.commit()
    return banned


from contextlib import contextmanager
from types import SimpleNamespace


def seed_post_context(*, private=True, community_name='interactions'):
    """One instance, one site, one community, an author, a voter and a post.

    Call it before any other row is made: make_community's instance is the one with id 1. `private=True` makes the
    federation tasks return at their first guard, so no test sends anything; the author and the voter are its members,
    or they could not comment or vote in polls there. Both are local, or authorise_api_user would refuse their tokens.
    """
    instance = make_instance('local.example', software='piefed')
    site = make_site()
    author = make_user(instance, 'author', local=True)
    voter = make_user(instance, 'voter', local=True)
    community = make_community(community_name)
    community.private = private
    db.session.commit()
    if private:
        make_community_member(author, community)
        make_community_member(voter, community)
    post = make_post(community, author, 'https://local.example/p/1')
    return SimpleNamespace(instance=instance, site=site, author=author,
                           voter=voter, community=community, post=post)


@contextmanager
def web_ctx(app, user, query_string=''):
    """A request context with `user` logged in, for the SRC_WEB arms; `query_string` feeds `request.args`."""
    with app.test_request_context('/?' + query_string):
        login_user(user)
        yield


def bearer(user):
    """The Authorization header value the SRC_API arms authorise from."""
    return f'Bearer {user.encode_jwt_token()}'


def make_visibility_world():
    """Readers in every relation to an author, with a followers-only post and reply by that author. Instance 1 is
    local."""
    local = make_instance('piefed.test')
    remote = make_instance('m.example')
    make_site()
    author = make_user(remote, 'alice')
    follower = make_user(local, 'fran', local=True)
    pending = make_user(local, 'pat', local=True)
    stranger = make_user(local, 'sam', local=True)
    followed = make_user(local, 'fay', local=True)   # the author follows her; she does not follow back
    make_follow(follower, author)
    make_follow(pending, author, is_accepted=None)
    make_follow(followed, author, is_inward=True)
    community = make_community()
    post = make_post(community, author, 'https://m.example/s/1', title='', microblog=True)
    post.visibility = 'followers'
    public_post = make_post(community, author, 'https://m.example/s/2')
    reply = make_post_reply(public_post, author, 'secret reply')
    reply.visibility = 'followers'
    reply.path, reply.root_id = [0, reply.id], reply.id   # as new_reply sets them, so mark_restricted takes the
    db.session.commit()                                      # branch production takes
    public_child = make_post_reply(public_post, stranger, 'public child')
    public_child.parent_id = reply.id
    public_child.depth = 1
    public_child.path, public_child.root_id = [0, reply.id, public_child.id], reply.id
    db.session.commit()
    return SimpleNamespace(author=author, follower=follower, pending=pending, stranger=stranger, followed=followed,
                           community=community, post=post, reply=reply,
                           public_post=public_post, public_child=public_child)


def pay_link(response) -> str | None:
    """The address of the Pay button on a checkout's summary page, or None if the response is no summary."""
    link = BeautifulSoup(response.get_data(as_text=True), 'html.parser').find('a', string='Pay')
    return link['href'] if link is not None else None
