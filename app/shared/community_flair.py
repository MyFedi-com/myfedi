"""A community's post flair."""
from sqlalchemy import func

from app.activitypub.objects import normalise_actor_string
from app.extensions import db
from app.models import Community, CommunityFlair


def get_comm_flair_list(community: Community | int | str) -> list:
    if isinstance(community, int):
        community_id = community
        community = db.session.query(Community).filter_by(id=community).one()
    elif isinstance(community, Community):
        community_id = community.id
    elif isinstance(community, str):
        name, ap_domain = normalise_actor_string(community)
        if not name or not ap_domain:
            raise Exception('invalid_request')
        community = db.session.query(Community).filter_by(name=name, ap_domain=ap_domain).first()
        if community is None:
            community = db.session.query(Community).filter(func.lower(Community.name) == name.lower(),
                                               func.lower(Community.ap_domain) == ap_domain.lower()).one()
        community_id = community.id
    else:
        raise TypeError(f'get_comm_flair_list expects a Community, int or str, not {type(community).__name__}')

    return CommunityFlair.query.filter_by(community_id=community_id).order_by(CommunityFlair.flair).all()
