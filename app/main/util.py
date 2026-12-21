from datetime import timedelta
from typing import List

from flask import g, request
from flask_login import current_user
from sqlalchemy import desc, text

from app.extensions import cache, db, shaped_memo_name
from app.constants import POST_STATUS_REVIEWING, SUBSCRIPTION_PENDING, SUBSCRIPTION_MEMBER, SUBSCRIPTION_OWNER, \
    SUBSCRIPTION_MODERATOR
from app.local_only import federating_clause
from app.models import Community, utcnow, BannedInstances, Instance
from app.storefront import hosted_instance_ids
from app.utils import blocked_communities, communities_banned_from, blocked_or_banned_instances, get_setting, \
    joined_or_modding_communities, pending_communities


from app.permissions import here, user_access
@cache.memoize(timeout=10, make_name=shaped_memo_name)
def sidebar_active_communities(user_id: int) -> List:
    if not user_id:   # a logged-out visitor (get_id() is None): no local-only community (owner ruling 2026-10-21)
        return Community.query.filter_by(banned=False, nsfw=False, nsfl=False, private=False, show_all=True).filter(federating_clause(Community)).order_by(desc(Community.last_active)).limit(5).all()
    q = Community.query.filter_by(banned=False, nsfw=False, nsfl=False, private=False, show_all=True)
    banned = communities_banned_from(user_id)
    if banned:
        q = q.filter(Community.id.not_in(banned))
    blocked = blocked_communities(user_id)
    if blocked:
        q = q.filter(Community.id.not_in(blocked))
    blocked_instances = blocked_or_banned_instances(user_id)
    if blocked_instances:
        q = q.filter(Community.instance_id.not_in(blocked_instances))
    return q.order_by(desc(Community.last_active)).limit(5).all()


@cache.memoize(timeout=60, make_name=shaped_memo_name)
def sidebar_new_communities(user_id: int) -> List:
    cutoff = utcnow() - timedelta(days=30)
    if not user_id:   # a logged-out visitor (get_id() is None): no local-only community (owner ruling 2026-10-21)
        return Community.query.filter_by(banned=False, nsfw=False, nsfl=False, private=False, show_all=True).filter(Community.created_at > cutoff, federating_clause(Community)).order_by(desc(Community.first_federated_at)).order_by(desc(Community.created_at)).limit(5).all()
    q = Community.query.filter_by(banned=False, nsfw=False, nsfl=False, private=False, show_all=True).filter(Community.created_at > cutoff)
    banned = communities_banned_from(user_id)
    if banned:
        q = q.filter(Community.id.not_in(banned))
    blocked = blocked_communities(user_id)
    if blocked:
        q = q.filter(Community.id.not_in(blocked))
    blocked_instances = blocked_or_banned_instances(user_id)
    if blocked_instances:
        q = q.filter(Community.instance_id.not_in(blocked_instances))
    return q.order_by(desc(Community.first_federated_at)).order_by(desc(Community.created_at)).limit(5).all()


@cache.memoize(timeout=300)
def sidebar_new_instances() -> List:
    return db.session.query(Instance).\
        outerjoin(BannedInstances, BannedInstances.domain == Instance.domain).\
        filter(Instance.gone_forever == False, Instance.dormant == False,
               BannedInstances.id == None, Instance.software == 'piefed',
               Instance.id.not_in(hosted_instance_ids())).\
        order_by(desc(Instance.created_at)).limit(5).all()


@cache.memoize(timeout=60)
def sidebar_upcoming_events(hidden: str) -> List:
    """`hidden` is this request's `hidden_here_sql('p', Post)`: the posts its reader is not shown (spec §3.4, follow-up
    F6). It is an argument so that the memo keeps one entry per answer."""
    return db.session.execute(text(f"""SELECT e.start, p.title, p.id FROM "event" e
                                     INNER JOIN post p on e.post_id = p.id
                                     WHERE e.start > now() AND p.deleted is false
                                     AND p.status > :reviewing AND NOT {hidden}
                                     ORDER BY e.start LIMIT 5"""),
                              {'reviewing': POST_STATUS_REVIEWING}).all()


def community_adding_rights() -> dict:
    """Whether the current user may create a local community here when only some may, and add a remote one when
    ordinary users may not: what the community lists and menus show."""
    user_id = current_user.get_id()
    return {'can_create_local': user_access('create local communities', user_id, on=here()),
            'can_add_remote': user_access('add remote communities', user_id)}


def _base_list_communities_context():
    create_admin_only = g.site.community_creation_admin_only
    default_user_add_remote = get_setting("allow_default_user_add_remote_community", True)

    return {
        "SUBSCRIPTION_PENDING": SUBSCRIPTION_PENDING,
        "SUBSCRIPTION_MEMBER": SUBSCRIPTION_MEMBER,
        "SUBSCRIPTION_OWNER": SUBSCRIPTION_OWNER,
        "SUBSCRIPTION_MODERATOR": SUBSCRIPTION_MODERATOR,
        "current_user": current_user,
        **community_adding_rights(),
        "create_admin_only": create_admin_only,
        "default_user_add_remote": default_user_add_remote,
        "joined_communities": joined_or_modding_communities(current_user.get_id()),
        "pending_communities": pending_communities(current_user.get_id())
    }


def reload_url(sort, view_filter):
    if current_user.is_authenticated and 'page' not in request.args:
        if sort == 'new' or sort.startswith('top'):
            return f'/home/{sort}/{view_filter}?fragment=1'
    return ''
