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
from app.utils import community_link_markup, community_membership, get_task_session, joined_communities, \
    patch_db_session, user_banned_from_community


# Separate from the subscribe route so the admin preload form and the feed subscription use it too.
# The name it always had: a task queued before an update is run after it.
@celery.task(name='app.community.routes.do_subscribe')
def do_subscribe(actor, user_id, admin_preload=False, joined_via_feed=False):
    actor = actor.strip()
    local = split_local_name(actor)   # here: the app context below hides the request's storefront, a bare name's domain
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                remote = False
                user = db.session.get(User, user_id)
                pre_load_message = {}
                if local is None and '@' in actor:   # a handle on a domain this site does not host
                    community = Community.query.filter_by(ap_id=actor).first()
                    if community is None:
                        community = search_for_community(f'!{actor}' if '!' not in actor else actor)
                    # `community is not None and`: search_for_community returns
                    # None for a handle it cannot resolve, and this line used to
                    # dereference it -- `AttributeError: 'NoneType' object has
                    # no attribute 'banned'`. The "community not found" path at
                    # the bottom of this function is where that belongs, and it
                    # was never reached.
                    if community is not None and (community.banned or community.is_gone()):   # interop C1 item 10
                        community = None
                    remote = True
                else:
                    community = None if local is None else \
                        Community.query.filter(local_named(Community, *local), Community.banned.is_(False)).first()

                if community is not None:
                    pre_load_message['community'] = community.ap_id
                    # One gate (D995): a community or instance ban, through the cached
                    # list, or a fresh CommunityBan row the cached list has not seen yet
                    # (D991). It RETURNs: both arms used to record the refusal and fall
                    # through into the join.
                    if user_banned_from_community(user.id, community.id):
                        if not admin_preload:
                            if current_user and current_user.is_authenticated and current_user.id == user_id:
                                flash(_('You cannot join this community'))
                            abort(401)
                        else:
                            pre_load_message['user_banned'] = True
                            return pre_load_message
                    if community_membership(user, community) != SUBSCRIPTION_MEMBER and community_membership(user, community) != SUBSCRIPTION_PENDING:
                        # for local communities, joining is instant
                        existing_membership = CommunityMember.query.filter_by(user_id=user.id, community_id=community.id).first()
                        if not existing_membership:
                            member = CommunityMember(user_id=user.id, community_id=community.id, joined_via_feed=joined_via_feed)
                            db.session.add(member)
                            community.subscriptions_count += 1
                            db.session.commit()
                            cache.delete_memoized(community_membership, user, community)

                        if remote:
                            # send ActivityPub message to remote community, asking to follow. Accept message will be sent to our shared inbox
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
                                flash(Markup(_('You joined %(community_name)s',  # noqa: S704 - community_link_markup escapes the name and link (D1376)
                                               community_name=community_link_markup(community))))
                        else:
                            pre_load_message['status'] = 'joined'
                    else:
                        if admin_preload:
                            pre_load_message['status'] = 'already subscribed, or subscription pending'

                    cache.delete_memoized(community_membership, user, community)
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
