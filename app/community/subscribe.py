"""Joining a community: the membership row here and the Follow sent to its server."""
from flask import abort, current_app, flash
from flask_babel import _
from flask_login import current_user
from markupsafe import Markup

from app.activitypub.signature import send_post_request
from app.community.util import search_for_community
from app.constants import SUBSCRIPTION_MEMBER, SUBSCRIPTION_PENDING
from app.extensions import cache, celery, db
from app.federation_urls import activity_id
from app.local_names import local_named, split_local_name
from app.models import Community, CommunityJoinRequest, CommunityMember, User
from app.utils import community_link_markup, community_membership, community_membership_private, get_task_session, \
    invitation_needed, joined_communities, patch_db_session, user_banned_from_community


# The task keeps this name so that one queued before an update still runs after it.
@celery.task(name='app.community.routes.do_subscribe')
def do_subscribe(actor, user_id, admin_preload=False, joined_via_feed=False):
    """Joins `user_id` to the community `actor` names: at once for a local one, else a Follow is sent and the join stays
    pending until its server accepts. The subscribe route, the admin preload form and feed subscriptions call it,
    directly or as a Celery task. With `admin_preload` the outcome comes back as a dict instead of being flashed, and a
    banned user is not answered with a 401. A community that takes an invitation the user lacks is not joined."""
    actor = actor.strip()
    local = split_local_name(actor)  # before the app context below, which hides the request's storefront
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                remote = False
                user = db.session.get(User, user_id)
                pre_load_message = {}
                if local is None and '@' in actor:
                    community = Community.query.filter_by(ap_id=actor).first()
                    if community is None:
                        community = search_for_community(f'!{actor}' if '!' not in actor else actor)
                    if community is not None and (community.banned or community.is_gone()):
                        community = None
                    remote = True
                else:
                    community = None if local is None else \
                        Community.query.filter(local_named(Community, *local), Community.banned.is_(False)).first()

                if community is not None:
                    pre_load_message['community'] = community.ap_id
                    # through the cached list, or a fresh CommunityBan row the list has not seen yet
                    if user_banned_from_community(user.id, community.id):
                        if not admin_preload:
                            if current_user and current_user.is_authenticated and current_user.id == user_id:
                                flash(_('You cannot join this community'))
                            abort(401)
                        else:
                            pre_load_message['user_banned'] = True
                            return pre_load_message
                    if invitation_needed(user, community):   # a feed passes over it without a word
                        if admin_preload:
                            pre_load_message['status'] = 'invitation needed'
                            return pre_load_message
                        if not joined_via_feed and current_user and current_user.is_authenticated and current_user.id == user_id:
                            flash(_('You need an invitation to join this community.'), 'warning')
                        return
                    if community_membership(user, community) != SUBSCRIPTION_MEMBER and community_membership(user, community) != SUBSCRIPTION_PENDING:
                        existing_membership = CommunityMember.query.filter_by(user_id=user.id, community_id=community.id).first()
                        if not existing_membership:
                            member = CommunityMember(user_id=user.id, community_id=community.id, joined_via_feed=joined_via_feed)
                            db.session.add(member)
                            community.count_subscriber(user, 1)
                            db.session.commit()
                            cache.delete_memoized(community_membership, user, community)

                        if remote:
                            join_request = CommunityJoinRequest(user_id=user.id, community_id=community.id,
                                                                joined_via_feed=joined_via_feed)

                            db.session.add(join_request)
                            db.session.commit()
                            if community.instance.online():
                                follow = {
                                    "actor": user.public_url(),
                                    "to": [community.public_url()],
                                    "object": community.public_url(),
                                    "type": "Follow",
                                    "id": activity_id('follow', user, join_request.uuid)
                                }
                                send_post_request(community.ap_inbox_url, follow, user.private_key, user.public_url() + '#main-key', timeout=10)

                        if not admin_preload:
                            if current_user and current_user.is_authenticated and current_user.id == user_id:
                                flash(Markup(_('You joined %(community_name)s',  # noqa: S704 - community_link_markup escapes the name and link
                                               community_name=community_link_markup(community))))
                        else:
                            pre_load_message['status'] = 'joined'
                    else:
                        if admin_preload:
                            pre_load_message['status'] = 'already subscribed, or subscription pending'

                    cache.delete_memoized(community_membership, user, community)
                    cache.delete_memoized(community_membership_private, user.id)
                    cache.delete_memoized(joined_communities, user.id)
                    if admin_preload:
                        return pre_load_message
                else:
                    if not admin_preload:
                        abort(404)
                    else:
                        pre_load_message['community'] = actor
                        pre_load_message['status'] = 'community not found'
                        return pre_load_message
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
