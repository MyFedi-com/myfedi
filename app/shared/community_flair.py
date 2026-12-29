"""The flair a community offers its posts, for the web's pages, the alpha API's views and federation; and its making,
editing and deleting, which the website's flair pages and the C2S API share. Telling other servers of a change is the
caller's: `task_selector('edit_community')`, as the website's pages queue it."""
from sqlalchemy import func, text

from app.activitypub.objects import normalise_actor_string
from app.extensions import db
from app.models import Community, CommunityFlair, CommunityFlairBlock


def get_comm_flair_list(community: Community | int | str) -> list:
    """The flair a community offers, by name. `community` is a row, an id or a name@domain; raises
    Exception('invalid_request') for a malformed name and NoResultFound for a community nobody holds."""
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


def save_flair(community: Community, flair: CommunityFlair | None, name: str, text_color: str, background_color: str,
               blur_images: bool) -> CommunityFlair:
    """`flair` of `community` given these values, or a new one when it is None, with its `ap_id` built from its row's
    id, as the website's flair page saves it. The caller has checked the values and asked who may."""
    if flair is None:
        flair = CommunityFlair(community_id=community.id)
        db.session.add(flair)
        # Need to commit here so that an id is generated before we make the ap_id
        db.session.commit()
        flair.ap_id = community.local_url() + f"/tag/{flair.id}"
        db.session.commit()
    flair.flair = name
    flair.text_color = text_color
    flair.background_color = background_color
    flair.blur_images = blur_images
    if not flair.ap_id:
        flair.ap_id = flair.get_ap_id()
    db.session.commit()
    return flair


def delete_flair(flair_id: int) -> None:
    """The flair `flair_id` deleted for good, as the website's flair page deletes it: its posts lose it, the community's
    RSS feeds that chose it choose none, and members' blocks of it go. The caller has checked it is the community's
    and asked who may."""
    db.session.execute(text('DELETE FROM "post_flair" WHERE flair_id = :flair_id'), {'flair_id': flair_id})
    db.session.execute(text('UPDATE "rss_feed" SET flair_id=null WHERE flair_id = :flair_id'), {'flair_id': flair_id})
    db.session.query(CommunityFlairBlock).filter(CommunityFlairBlock.community_flair_id == flair_id).delete()
    db.session.query(CommunityFlair).filter(CommunityFlair.id == flair_id).delete()
    db.session.commit()
