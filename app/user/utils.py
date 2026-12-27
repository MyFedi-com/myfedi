import random
import time

from flask import current_app
from flask_login import current_user
from sqlalchemy import text, desc, or_, func, exists

from app.extensions import celery, db
from app.payments.core import end_subscriptions_of
from app.activitypub.signature import signed_get_request, send_post_request
from app.activitypub.util import actor_json_to_model, find_actor_or_create, is_user_actor
from app.activitypub.handles import canonical_handle, webfinger_self_link_allowed
from app.constants import AP_FETCH_ACCEPT, COMMUNITY_KIND_MICROBLOGS, POST_STATUS_REVIEWING
from app.federation_urls import MissingInstanceKey, activity_id, instance_actor_signing
from app.local_names import primary_domain_user, local_named, split_local_name
from app.mentions import stored_user, user_address_parts
from app.onion import has_real_ip
from app.models import User, CommunityMember, Community, BannedInstances, Post, \
    PostVote, ArchivedPostReply, PostReply, UserNote
from app.connections.dispatch import purge_user as purge_crossposts
from app.shared.tasks import task_selector
from app.storefront import acting_domain, current_storefront, domain_for_host
from app.utils import get_request, get_task_session, patch_db_session, \
    intlist_to_strlist, community_membership_private, paginate_post_ids, post_ids_to_models
from app.local_only import hidden_here_sql, without_local_only, without_local_only_actors
from app.visibility import visible_to_clause, visible_to_sql

from app.permissions import user_access
import httpx
import app.extensions as app_pkg
import app.profile_privacy as profile_privacy


def user_for_actor(actor: str, allow_banned: bool = False) -> User | None:
    """The user a `/u/<actor>` page acts on, banned ones only with `allow_banned`. A handle is found as
    find_actor_or_create finds it: a hosted domain's own account, else a stored remote one. A bare name is the
    storefront's account: on the primary domain by the actor URL SERVER_URL builds, as it always was (which also
    finds an alternate name); on any other domain by its name there."""
    actor = actor.strip()
    if '@' in actor:
        return find_actor_or_create(actor, create_if_not_found=False, allow_banned=allow_banned)
    if current_storefront().is_primary:
        return primary_domain_user(actor, allow_banned)   # the route gate asks the same (follow-up F6)
    split = split_local_name(actor)
    if split is None:
        return None
    query = User.query.filter(local_named(User, *split))
    return (query if allow_banned else query.filter(User.banned.is_(False))).first()


def purge_user_then_delete(user_id, flush=True):
    if current_app.debug:
        purge_user_then_delete_task(user_id, flush)
    else:
        purge_user_then_delete_task.delay(user_id, flush)


@celery.task
def purge_user_then_delete_task(user_id, flush):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user = session.get(User, user_id)
                if user:
                    purge_crossposts(user)   # connected accounts: copies deleted, connections revoked (spec §7)
                    end_subscriptions_of(user)
                    # posts
                    for post in user.posts:
                        task_selector('delete_post', user_id=user.id, post_id=post.id)
                    for reply in user.post_replies:
                        task_selector('delete_reply', user_id=user.id, reply_id=reply.id)

                    # unsubscribe
                    communities = session.query(CommunityMember).filter_by(user_id=user_id).all()
                    for membership in communities:
                        community = session.get(Community, membership.community_id)
                        unsubscribe_from_community(community, user)

                    user.delete_dependencies(purge_cdn=flush)  # D1348
                    # `flush` is the CDN flag. Passed positionally it landed
                    # in `soft`, so a deletion with the CDN purge turned OFF
                    # hard-deleted every post and reply instead of soft-deleting
                    # them, and purged the CDN anyway.
                    user.purge_content(flush=flush)
                    with app_pkg.redis_client.lock(f"lock:user:{user.id}", timeout=10, blocking_timeout=6):
                        user = session.get(User, user_id)
                        user.deleted = True
                        session.commit()

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def purge_remote_user_then_delete(user_id, flush=True):
    if current_app.debug:
        purge_remote_user_then_delete_task(user_id, flush)
    else:
        purge_remote_user_then_delete_task.delay(user_id, flush)


@celery.task
def purge_remote_user_then_delete_task(user_id, flush):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user = session.get(User, user_id)
                if user:
                    user.purge_content(flush=flush)

                    with app_pkg.redis_client.lock(f"lock:user:{user.id}", timeout=10, blocking_timeout=6):
                        session.refresh(user) # often the removal of content will take a long time so get a fresh copy of the user to be sure the setting of the delete flag succeeds.
                        user.deleted = True
                        session.commit()

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def unsubscribe_from_community(community, user):
    if community.instance.gone_forever or community.instance.dormant:
        return
    if community.is_local():
        return   # one of our own domains: its membership row goes, no Leave is sent to ourselves
    if not user.is_local():
        return   # a remote account follows from its own server: no Follow of ours to undo

    undo_id = activity_id('undo', user)
    follow = {
        "actor": user.public_url(),
        "to": [community.public_url()],
        "object": community.public_url(),
        "type": "Follow",
        "id": activity_id('follow', user)
    }
    undo = {
        'actor': user.public_url(),
        'to': [community.public_url()],
        'type': 'Undo',
        'id': undo_id,
        'object': follow
    }
    send_post_request(community.ap_inbox_url, undo, user.private_key, user.public_url() + '#main-key')


def search_for_user(address: str, allow_fetch: bool = True, retry: bool = False, home=None):
    """The user `address` names, fetched through WebFinger when it is not known yet. Only a Celery caller passes
    retry: a request path makes one attempt at each URL and never sleeps (D738/D775)."""
    already_exists = stored_user(address, home)   # raises for a banned server
    if already_exists:
        return already_exists
    elif not allow_fetch:
        return None

    parts = user_address_parts(address)
    if parts is None or not parts[1] or domain_for_host(parts[1]):   # a hosted domain's users are all stored
        return None
    name, server = parts
    if address.startswith('@'):
        address = address[1:]

    # Look up the profile address of the user using WebFinger
    # todo: try, except block around every get_request
    webfinger_data = get_request(f"https://{server}/.well-known/webfinger",
                                 params={'resource': f"acct:{address}"}, retry=retry)
    if webfinger_data.status_code == 200:
        try:
            webfinger_json = webfinger_data.json()
            webfinger_data.close()
        except:
            webfinger_data.close()
            return None
        links = webfinger_json['links'] if 'links' in webfinger_json else []
        if not isinstance(links, list):
            return None
        for links in links:
            if not isinstance(links, dict):
                continue
            if 'rel' in links and links['rel'] == 'self' and 'href' in links:  # this contains the URL of the activitypub profile
                if not webfinger_self_link_allowed(links['href'], name, server):
                    return None
                type = links['type'] if 'type' in links else AP_FETCH_ACCEPT
                # retrieve the activitypub profile
                object_request = None
                for attempt in [1,2]:
                    try:
                        object_request = get_request(links['href'], headers={'Accept': type}, retry=retry)
                        break           # without this, a request that SUCCEEDED was made a second time
                    except httpx.HTTPError:
                        if not retry:
                            break
                        if attempt == 1:
                            time.sleep(3 + random.randrange(3))
                if object_request is None:
                    return None
                if object_request.status_code == 401:
                    try:   # as the account searching, whose fetch this is (plan C3)
                        private_key, key_id = instance_actor_signing(acting_domain())
                    except MissingInstanceKey:   # no key, no signed fetch: the account is not found
                        return None
                    object_request = None
                    for attempt in [1,2]:
                        try:
                            object_request = signed_get_request(links['href'], private_key, key_id)
                            break
                        except httpx.HTTPError:
                            if not retry:
                                break
                            if attempt == 1:
                                time.sleep(3)
                    if object_request is None:
                        return None
                if object_request.status_code == 200:
                    try:
                        object = object_request.json()
                        object_request.close()
                    except:
                        object_request.close()
                        return None
                else:
                    return None

                if is_user_actor(object):
                    handle = canonical_handle(object, name, server)   # interop C1 item 9 (Amendment A)
                    if handle is None:
                        return None
                    name, server, object = handle   # the origin's document, never an alias's copy
                    user = actor_json_to_model(object, name, server)
                    return user

    return None


class SimplePagination:
    """Lightweight pagination object compatible with Flask-SQLAlchemy's Pagination interface."""
    def __init__(self, items, page, per_page, has_next, has_prev):
        self.items = items
        self.page = page
        self.per_page = per_page
        self.has_next = has_next
        self.has_prev = has_prev
        self.next_num = page + 1 if has_next else None
        self.prev_num = page - 1 if has_prev else None
        self.total = len(items)
    
    def __iter__(self):
        return iter(self.items)


def _not_in_ids(column, ids):
    """`column NOT IN ids` that keeps a row whose column is NULL: NULL NOT IN (a non-empty set) is NULL, not true."""
    return or_(column.is_(None), column.not_in(ids))


def _outside_private_communities(model, viewer_id):
    """Rows in no private community, save the private communities the viewer belongs to (and is not banned from),
    as the API's person listings allow (D5). NOT EXISTS keeps a row that has no community at all (D10)."""
    hidden = [Community.id == model.community_id, Community.private.is_(True)]
    member_of = community_membership_private(viewer_id) if viewer_id else []
    if member_of:
        hidden.append(Community.id.not_in(member_of))
    return ~exists().where(*hidden)


def _get_user_posts(user, post_page):
    """Get posts for a user based on current user's permissions."""
    # no role exempts the viewer from the audience of a post (D19)
    viewer_id = current_user.get_id()
    base_query = without_local_only(Post.query.filter_by(user_id=user.id).filter(visible_to_clause(Post, viewer_id)),
                                    Post)

    if current_user.is_authenticated and user_access('view user details', current_user.id, on=user):
        # Admins see everything
        query = base_query.filter(_not_in_ids(Post.community_id, community_membership_private(user.id))).order_by(
            desc(Post.posted_at))
    elif current_user.is_authenticated and current_user.id == user.id:
        # Users see their own posts including soft-deleted ones they deleted
        query = base_query.filter(
            _not_in_ids(Post.community_id, community_membership_private(user.id)),
            or_(Post.deleted == False, Post.status > POST_STATUS_REVIEWING, Post.deleted_by == user.id)
        ).order_by(desc(Post.posted_at))
    else:
        # Everyone else sees only non-deleted posts, and none in a private community they do not belong to
        query = base_query.filter(Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
                                  _outside_private_communities(Post, viewer_id)).order_by(desc(Post.posted_at))
    
    if (hidden := profile_privacy.hidden_posts_clause(user, viewer_id)) is not None:
        query = query.filter(hidden)   # community posts only when the person shows them (spec 2026-11-26)

    # Get all post IDs (capped at 1000)
    all_post_ids = query.with_entities(Post.id).limit(1000).all()
    all_post_ids = [pid[0] for pid in all_post_ids]
    
    # Paginate IDs (paginate_post_ids uses 0-indexed pages)
    paginated_ids = paginate_post_ids(all_post_ids, post_page - 1, page_length=20)
    
    # Get full post models
    posts_query = post_ids_to_models(paginated_ids, 'new')
    posts_list = posts_query.all()
    
    # Create pagination info - has_next means there are more results after this page
    has_next = len(all_post_ids) > post_page * 20
    has_prev = post_page > 1
    
    return SimplePagination(posts_list, post_page, 20, has_next, has_prev)


def _get_user_post_replies(user, replies_page):
    """Get post replies for a user based on current user's permissions."""
    # no role exempts the viewer from the audience of a reply (D19)
    viewer_id = current_user.get_id()
    base_query = without_local_only(PostReply.query.filter_by(user_id=user.id).filter(
        visible_to_clause(PostReply, viewer_id)), PostReply)

    if current_user.is_authenticated and user_access('view user details', current_user.id, on=user):
        # Admins see everything
        query = base_query.filter(_not_in_ids(PostReply.community_id, community_membership_private(user.id))).order_by(
            desc(PostReply.posted_at))
    elif current_user.is_authenticated and current_user.id == user.id:
        # Users see their own replies including soft-deleted ones they deleted
        query = base_query.filter(_not_in_ids(PostReply.community_id, community_membership_private(user.id)),
                                  or_(PostReply.deleted == False, PostReply.deleted_by == user.id)).order_by(
            desc(PostReply.posted_at))
    else:
        # Everyone else sees only non-deleted replies, and none in a private community they do not belong to
        query = base_query.filter(PostReply.deleted == False,
                                  _outside_private_communities(PostReply, viewer_id)).order_by(desc(PostReply.posted_at))
    
    if (hidden := profile_privacy.hidden_replies_clause(user, viewer_id)) is not None:
        query = query.filter(hidden)   # comments only when the person shows them (spec 2026-11-26)

    # Get all reply IDs (capped at 1000)
    all_reply_ids = query.with_entities(PostReply.id).limit(1000).all()
    all_reply_ids = [rid[0] for rid in all_reply_ids]
    
    # Paginate IDs (paginate_post_ids uses 0-indexed pages)
    paginated_ids = paginate_post_ids(all_reply_ids, replies_page - 1, page_length=20)
    
    # Get full reply models
    replies_list = PostReply.query.filter(PostReply.id.in_(paginated_ids)).order_by(desc(PostReply.posted_at)).all()
    
    # Create pagination info
    has_next = len(all_reply_ids) > replies_page * 20
    has_prev = replies_page > 1
    
    return SimplePagination(replies_list, replies_page, 20, has_next, has_prev)


def _get_user_posts_and_replies(user, page):
    """Get list of posts and replies in reverse chronological order based on current user's permissions"""
    returned_list = []
    user_id = user.id
    per_page = 20
    offset_val = (page - 1) * per_page
    next_page = False

    private = ','.join(intlist_to_strlist(community_membership_private(user_id)))
    # no role exempts the viewer from the audience of a post or reply (D19)
    viewer_id = current_user.get_id() or None
    if current_user.is_authenticated and user_access('view user details', current_user.id, on=user):
        # Admins see everything
        post_select = f"SELECT id, posted_at, 'post' AS type FROM post WHERE user_id = {user_id}"
        reply_select = f"SELECT id, posted_at, 'reply' AS type FROM post_reply WHERE user_id = {user_id}"
        if private:  # IS NULL: a row with no community is in no private one (D10)
            post_select += f" AND (community_id IS NULL OR community_id NOT IN ({private}))"
            reply_select += f" AND (community_id IS NULL OR community_id NOT IN ({private}))"
    elif current_user.is_authenticated and current_user.id == user_id:
        # Users see their own posts/replies including soft-deleted ones they deleted
        post_select = f"SELECT id, posted_at, 'post' AS type FROM post WHERE user_id = {user_id} AND (deleted = 'False' OR deleted_by = {user_id})"
        reply_select = f"SELECT id, posted_at, 'reply' AS type FROM post_reply WHERE user_id={user_id} AND (deleted = 'False' OR deleted_by = {user_id})"
        if private:
            post_select += f" AND (community_id IS NULL OR community_id NOT IN ({private}))"
            reply_select += f" AND (community_id IS NULL OR community_id NOT IN ({private}))"
    else:
        # Everyone else sees only non-deleted posts/replies, and none in a private community they do not belong
        # to (D5, as _outside_private_communities). NOT EXISTS keeps a row with no community (D10). Post.private is
        # only the microblog marker (see tests/test_post_private_is_only_the_microblog_marker.py), so audience is
        # decided by the visibility predicate appended below.
        member_of = ','.join(intlist_to_strlist(community_membership_private(viewer_id))) if viewer_id else ''
        carve_out = f" AND pc.id NOT IN ({member_of})" if member_of else ''
        hidden = "NOT EXISTS (SELECT 1 FROM community pc WHERE pc.id = {table}.community_id AND pc.private" + carve_out + ")"
        post_select = f"SELECT id, posted_at, 'post' AS type FROM post WHERE user_id = {user_id} AND deleted = 'False' and status > {POST_STATUS_REVIEWING} AND {hidden.format(table='post')}"
        reply_select = f"SELECT id, posted_at, 'reply' AS type FROM post_reply WHERE user_id={user_id} AND deleted = 'False' AND {hidden.format(table='post_reply')}"

    post_select += f" AND {visible_to_sql('post')}"
    reply_select += f" AND {visible_to_sql('post_reply', reply=True)}"
    post_select += f" AND NOT {hidden_here_sql('post', Post)}"   # spec §3.4, follow-up F6
    reply_select += f" AND NOT {hidden_here_sql('post_reply', PostReply)}"
    # what the person shows on their profile (spec 2026-11-26-profile-privacy)
    if not profile_privacy.shows_community_posts(user, viewer_id):
        post_select += " AND community_id IN (SELECT id FROM community WHERE kind = :microblogs_kind AND ap_id IS NULL)"
    if not profile_privacy.shows_comments(user, viewer_id):
        reply_select += " AND FALSE"

    full_query = post_select + " UNION " + reply_select + f" ORDER BY posted_at DESC LIMIT {per_page + 1} OFFSET {offset_val};"
    query_result = db.session.execute(text(full_query), {'visibility_viewer_id': viewer_id,
                                                         'microblogs_kind': COMMUNITY_KIND_MICROBLOGS})

    for row in query_result:
        if row.type == "post":      # the query selects these two literals and
            returned_list.append(db.session.get(Post, row.id))
        else:                       # nothing else, so there is no third case
            returned_list.append(db.session.get(PostReply, row.id))

    if len(returned_list) > per_page:
        next_page = True
        returned_list = returned_list[:-1]

    return (returned_list, next_page)


def _get_user_archived_replies(user):
    return ArchivedPostReply.query.filter(ArchivedPostReply.user_id == user.id).\
        order_by(desc(ArchivedPostReply.created_at)).all()


def _get_user_moderates(user):
    """Get communities moderated by user."""

    moderates = Community.query.filter_by(banned=False).join(CommunityMember).filter(
        CommunityMember.user_id == user.id). \
        filter(or_(CommunityMember.is_moderator, CommunityMember.is_owner)). \
        order_by(Community.name)

    # Hide private mod communities unless user is admin or viewing their own profile
    if current_user.is_anonymous or (user.id != current_user.id and not user_access('administer all users', current_user.id, on=user)):
        moderates = moderates.filter(Community.private_mods == False)

    return without_local_only_actors(moderates, Community).all()   # a logged-out visitor: no local-only community


def _get_user_same_ip(user):
    """Get users that have the same IP address as this user"""

    if current_user.is_anonymous or not user_access('view user details', current_user.id, on=user):
        return []       # the template gates this too; the gate belongs here as well
    if not has_real_ip(user):
        return []

    return User.query.filter_by(ip_address=user.ip_address).filter(User.ap_id == None, User.id != user.id).all()


def _get_user_same_name(user):
    """Get users with the same user name"""

    if current_user.is_anonymous:
        return []

    return User.query.filter(func.lower(User.user_name) == user.user_name.lower(), User.id != user.id).all()


def _get_user_upvoted_posts(user):
    """Get posts upvoted by user (only for user themselves or admins)."""
    if current_user.is_authenticated and (user.id == current_user.get_id() or
                                          user_access('administer all users', current_user.id, on=user)):
        sql = """
            SELECT p.id as post_id, pv.created_at as vote_created_at
            FROM "post" p
            JOIN "post_vote" pv ON pv.post_id = p.id
            WHERE pv.effect > 0 AND pv.user_id = :user_id AND pv.author_id != :user_id
            ORDER BY pv.id DESC
            LIMIT 100
        """
        result = db.session.execute(text(sql), {'user_id': user.id}).all()
        
        # Get all post IDs first, then fetch posts and map vote creation times
        post_ids = [row.post_id for row in result]
        posts = without_local_only(Post.query.filter(Post.id.in_(post_ids)), Post).all()   # F6, for admins too
        
        # Create a mapping from post_id to vote_created_at
        vote_time_map = {row.post_id: row.vote_created_at for row in result}
        
        # Add vote_created_at attribute to each post
        for post in posts:
            post.vote_created_at = vote_time_map.get(post.id)
        
        # Return posts in the same order as the SQL results
        # Sort posts by their position in the original post_ids list
        post_id_order = {post_id: idx for idx, post_id in enumerate(post_ids)}
        upvoted_posts = sorted(posts, key=lambda p: post_id_order.get(p.id, 0))
        
        return upvoted_posts
    return []


def _get_user_subscribed_communities(user):
    """Get communities subscribed to by user."""
    if current_user.is_authenticated and (user.id == current_user.get_id()
                                          or user_access('view user details', current_user.id, on=user)
                                          or user.show_subscribed_communities):
        subscribed = Community.query.filter_by(banned=False).join(CommunityMember).filter(CommunityMember.user_id == user.id)
        return without_local_only_actors(subscribed, Community).order_by(Community.name).all()   # follow-up F6
    return []


def insert_or_update_user_note(text, user, owner=None):
    """`owner`'s (the signed-in person's by default) private note on `user`, replaced on each save: the web's note form
    and a Mastodon app's account note (app.mastodon.accounts)."""
    owner = owner or current_user
    usernote = UserNote.query.filter(UserNote.target_id == user.id, UserNote.user_id == owner.id).first()
    if usernote:
        usernote.body = text
    else:
        usernote = UserNote(target_id=user.id, user_id=owner.id, body=text)
        db.session.add(usernote)
    db.session.commit()
