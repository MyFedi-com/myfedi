"""A person's followed hashtags, featured hashtags and featured accounts: Mastodon's followed tags, featured tags and
endorsements (account pins). A followed tag's posts join the person's Mastodon home timeline (and their web home, when
they ask for it); the featured ones are shown on their profile, and federate both ways as the actor's `featuredTags` and
`endorsements` (app.activitypub.featured_collections).

Callers pass a hashtag already known here: none is made up from a name, and a banned one is not listed. A local person
features only an account they follow, and one whose follow has gone is not shown.
"""
from sqlalchemy import and_, func

from app.extensions import db
from app.constants import POST_STATUS_REVIEWING, VISIBILITY_PUBLIC
from app.local_only import without_hidden_here
from app.microblog_feed import microblog_community_ids
from app.models import Community, Endorsement, FeaturedTag, FollowedTag, Post, Tag, User, UserBlock, UserFollower, post_tag

MAX_FOLLOWED_TAGS = 500     # the home timeline's tag source stays one bounded IN list
MAX_FEATURED_TAGS = 10      # Mastodon's
MAX_ENDORSEMENTS = 100
SUGGESTIONS = 10


class TooMany(Exception):
    """Raised when the person already follows or features as many as they may, so that a caller can tell that refusal
    from a failure."""


def follow_tag(user_id: int, tag: Tag) -> None:
    """Follow a hashtag. Raises TooMany('too_many') at MAX_FOLLOWED_TAGS. Following again changes nothing."""
    if db.session.get(FollowedTag, (user_id, tag.id)) is not None:
        return
    if db.session.query(func.count()).select_from(FollowedTag).filter(FollowedTag.user_id == user_id).scalar() \
            >= MAX_FOLLOWED_TAGS:
        raise TooMany('too_many')
    db.session.add(FollowedTag(user_id=user_id, tag_id=tag.id))
    db.session.commit()


def unfollow_tag(user_id: int, tag: Tag) -> None:
    """Stop following a hashtag; nothing happens when it is not followed."""
    FollowedTag.query.filter_by(user_id=user_id, tag_id=tag.id).delete()
    db.session.commit()


def followed_tag_ids(user_id: int) -> list[int]:
    """The hashtags `user_id` follows that are not banned."""
    return [tag_id for tag_id, in db.session.query(FollowedTag.tag_id).join(Tag, Tag.id == FollowedTag.tag_id).filter(
        FollowedTag.user_id == user_id, Tag.banned.is_(False))]


def feature_tag(user_id: int, tag: Tag) -> FeaturedTag:
    """The featured tag, made unless it is already. Raises TooMany('too_many') at MAX_FEATURED_TAGS."""
    existing = FeaturedTag.query.filter_by(user_id=user_id, tag_id=tag.id).first()
    if existing is not None:
        return existing
    if FeaturedTag.query.filter_by(user_id=user_id).count() >= MAX_FEATURED_TAGS:
        raise TooMany('too_many')
    featured = FeaturedTag(user_id=user_id, tag_id=tag.id)
    db.session.add(featured)
    db.session.commit()
    return featured


def unfeature_tag(user_id: int, tag: Tag) -> None:
    """Take a hashtag off the person's profile; nothing happens when it is not featured."""
    FeaturedTag.query.filter_by(user_id=user_id, tag_id=tag.id).delete()
    db.session.commit()


def featured_tags_of(user_id: int) -> list[FeaturedTag]:
    """`user_id`'s featured hashtags that are not banned, oldest first, as Mastodon lists them."""
    return FeaturedTag.query.join(Tag, Tag.id == FeaturedTag.tag_id).filter(
        FeaturedTag.user_id == user_id, Tag.banned.is_(False)).order_by(FeaturedTag.id).all()


def tag_use(user: User, tag_id: int) -> tuple[int, object]:
    """How many of `user`'s posts carry the hashtag, and when the newest was posted (None for none), counting only what
    anyone may list of theirs: public, published, not in a private community, and of a local person's community posts
    only if their profile shows them. A featured tag's numbers are public."""
    shown = [Post.user_id == user.id, Post.deleted.is_(False), Post.status > POST_STATUS_REVIEWING,
             Post.visibility == VISIBILITY_PUBLIC, Community.private.is_(False)]
    if user.is_local() and not user.profile_community_posts:
        shown.append(Post.community_id.in_(microblog_community_ids()))
    count, newest = db.session.query(func.count(Post.id), func.max(Post.posted_at)).join(
        post_tag, post_tag.c.post_id == Post.id).join(Community, Community.id == Post.community_id).filter(
        post_tag.c.tag_id == tag_id, *shown).one()
    return count, newest


def suggested_tags(user_id: int) -> list[Tag]:
    """The hashtags `user_id` has used most and not featured (Mastodon's suggestions), at most SUGGESTIONS."""
    featured = db.session.query(FeaturedTag.tag_id).filter(FeaturedTag.user_id == user_id)
    rows = db.session.query(Tag, func.count(Post.id).label('uses')).join(post_tag, post_tag.c.tag_id == Tag.id).join(
        Post, Post.id == post_tag.c.post_id).filter(Post.user_id == user_id, Post.deleted.is_(False),
                                                    Tag.banned.is_(False), Tag.id.not_in(featured)).group_by(
        Tag.id).order_by(func.count(Post.id).desc(), Tag.id).limit(SUGGESTIONS).all()
    return [tag for tag, _uses in rows]


def _follows(user_id: int, target_id: int) -> bool:
    """Whether `user_id` follows `target_id` (an accepted follow)."""
    return db.session.query(UserFollower.id).filter(
        UserFollower.local_user_id == user_id, UserFollower.remote_user_id == target_id,
        UserFollower.is_inward.is_(False), UserFollower.is_accepted.is_(True)).first() is not None


def endorse(user: User, target: User) -> None:
    """Feature `target` on `user`'s profile. Raises Exception('cannot_endorse_self') or ('not_following'), or
    TooMany('too_many'). Featuring again changes nothing."""
    if target.id == user.id:
        raise Exception('cannot_endorse_self')
    if not _follows(user.id, target.id):
        raise Exception('not_following')
    if Endorsement.query.filter_by(user_id=user.id, target_id=target.id).first() is not None:
        return
    if Endorsement.query.filter_by(user_id=user.id).count() >= MAX_ENDORSEMENTS:
        raise TooMany('too_many')
    db.session.add(Endorsement(user_id=user.id, target_id=target.id))
    db.session.commit()


def unendorse(user_id: int, target_id: int) -> None:
    """Take an account off the person's profile; nothing happens when it is not featured."""
    Endorsement.query.filter_by(user_id=user_id, target_id=target_id).delete()
    db.session.commit()


def endorsed_ids(user_id: int):
    """The accounts `user_id` features and still follows, as a subquery of ids. A remote person's are what their own
    server's collection says (app.activitypub.featured_collections): it, not this one, holds whom they follow."""
    owner = db.session.get(User, user_id)
    if owner is not None and not owner.is_local():
        return db.session.query(Endorsement.target_id).filter(Endorsement.user_id == user_id)
    followed = db.session.query(UserFollower.remote_user_id).filter(
        UserFollower.local_user_id == user_id, UserFollower.is_inward.is_(False), UserFollower.is_accepted.is_(True))
    return db.session.query(Endorsement.target_id).filter(Endorsement.user_id == user_id,
                                                          Endorsement.target_id.in_(followed))


def endorsed(user_id: int, target_id: int) -> bool:
    """Whether `user_id`'s profile features `target_id` now (`endorsed_ids`)."""
    return endorsed_ids(user_id).filter(Endorsement.target_id == target_id).first() is not None


def endorsed_people(user: User, limit: int = MAX_ENDORSEMENTS) -> list[User]:
    """The accounts `user` features, as their web profile shows them to this request's reader: none banned, deleted,
    blocked by `user` or hidden here, in the order they were featured."""
    blocked = db.session.query(UserBlock.blocked_id).filter(UserBlock.blocker_id == user.id)
    query = User.query.join(Endorsement, and_(Endorsement.target_id == User.id, Endorsement.user_id == user.id)).filter(
        User.id.in_(endorsed_ids(user.id)), User.banned.is_(False), User.deleted.is_(False), User.id.not_in(blocked))
    return without_hidden_here(query, User).order_by(Endorsement.id).limit(limit).all()
