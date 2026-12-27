"""SQL fragments that pick the posts of followed authors, boosters and tags, joined servers, galleries and microblogs."""
from __future__ import annotations

from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_TYPE_GALLERY, POST_TYPE_IMAGE
from app.visibility import listable_sql, visible_to_sql


# The two follow-based sources a post can reach an aggregate feed through, as SQL fragments OR'd into
# get_deduped_post_ids' WHERE clause. All bind :local_user_id; the session twins (FOLLOWED_*_SQL) also bind
# :visibility_viewer_id, the PUBLIC twins do not. Each is ANDed with a predicate on the post, so following a booster
# never grants the author's followers-only audience.
#
# Neither has a `p.private is false` gate: p.private is the microblog marker, and a microblog should appear when you
# follow its author or booster. MICROBLOG_GATE goes on the community source instead.
_FOLLOWED_AUTHOR = """(EXISTS (SELECT 1 FROM user_follower uf
                                  WHERE uf.local_user_id = :local_user_id
                                  AND uf.remote_user_id = p.user_id AND uf.is_inward is false
                                  AND uf.is_accepted is true)
                                  AND """

# A booster the viewer blocked, or one on an instance they blocked or that banned them, brings nothing: following
# someone does not lift a block (Microblog mode's Following has the same rule, app.reads.timeline).
_FOLLOWED_BOOSTER = """(EXISTS (SELECT 1 FROM post_boost pb
                                  INNER JOIN user_follower uf2 ON uf2.remote_user_id = pb.user_id
                                  INNER JOIN "user" ub ON ub.id = pb.user_id
                                  WHERE pb.post_id = p.id
                                  AND uf2.local_user_id = :local_user_id
                                  AND uf2.is_inward is false
                                  AND uf2.is_accepted is true
                                  AND NOT EXISTS (SELECT 1 FROM user_block ubk
                                                  WHERE ubk.blocker_id = :local_user_id AND ubk.blocked_id = pb.user_id)
                                  AND (ub.instance_id IS NULL OR ub.instance_id NOT IN (
                                      SELECT ibk.instance_id FROM instance_block ibk WHERE ibk.user_id = :local_user_id
                                      UNION SELECT ibn.instance_id FROM instance_ban ibn
                                      WHERE ibn.user_id = :local_user_id)))
                                  AND """
FOLLOWED_AUTHOR_SQL = _FOLLOWED_AUTHOR + visible_to_sql('p') + ')'
FOLLOWED_BOOSTER_SQL = _FOLLOWED_BOOSTER + visible_to_sql('p') + ')'

# The RSS twins (get_deduped_post_ids(public_only=True)): only what anyone may list, as a feed's ?token= is a bearer
# secret and reaches whatever reader it was pasted into.
FOLLOWED_AUTHOR_PUBLIC_SQL = _FOLLOWED_AUTHOR + listable_sql('p') + ')'
FOLLOWED_BOOSTER_PUBLIC_SQL = _FOLLOWED_BOOSTER + listable_sql('p') + ')'

# A followed hashtag (ruling R7), for a person who asked for them in their home feed (User.home_followed_tags): the
# posts carrying a tag they follow that is not banned, in any community. Exempt from MICROBLOG_GATE as the follow
# sources are. Binds :local_user_id; the session twin :visibility_viewer_id too.
_FOLLOWED_TAG = """(EXISTS (SELECT 1 FROM post_tag ptf
                              INNER JOIN followed_tag ft ON ft.tag_id = ptf.tag_id
                              INNER JOIN tag tf ON tf.id = ft.tag_id
                              WHERE ptf.post_id = p.id AND ft.user_id = :local_user_id AND tf.banned is false)
                              AND """
FOLLOWED_TAG_SQL = _FOLLOWED_TAG + visible_to_sql('p') + ')'
FOLLOWED_TAG_PUBLIC_SQL = _FOLLOWED_TAG + listable_sql('p') + ')'

# Applied to the community source only: a microblog reaches an aggregate feed because you follow its author or its
# booster, not because you subscribed to a community that carries it.
MICROBLOG_GATE = 'p.private is false'

# A joined server view (spec 2026-10-13-server-view-join-design.md): that server's microblogs in any domain's local
# microblogs community (`c`; is_local_microblogs()'s test, spec 2026-12-09-per-domain-microblogs-design.md PM5), public
# only. Exempt from MICROBLOG_GATE: joining a server is following its authors. Binds :local_user_id.
JOINED_SERVER_SQL = """(EXISTS (SELECT 1 FROM server_view_member svm
                                WHERE svm.user_id = :local_user_id
                                AND svm.instance_id = p.instance_id)
                                AND c.kind = '""" + COMMUNITY_KIND_MICROBLOGS + """' AND c.ap_id IS NULL AND """ + listable_sql('p') + ')'  # noqa: S608  only constants of this app

# The home Media tab's galleries (spec 2026-10-30 G2): image and gallery posts (spec 2026-11-01 G-7) in a community
# shown in All or in the local microblogs community, where relayed Pixelfed posts land. Exempt from MICROBLOG_GATE,
# since a Pixelfed post is a titleless Note.
GALLERY_SQL = (f"p.type IN ({POST_TYPE_IMAGE}, {POST_TYPE_GALLERY}) AND (c.show_all is true OR (c.kind = '{COMMUNITY_KIND_MICROBLOGS}' "
               f"AND c.ap_id IS NULL)) AND {listable_sql('p')}")

# The sidebar's live feed box, set to all posts (spec 2026-11-22-sidebar-live-feed, amendment A): every incoming
# microblog as well, in the same communities. Exempt from MICROBLOG_GATE; every home tab keeps the gate.
MICROBLOG_SQL = (f"p.private is true AND (c.show_all is true OR (c.kind = '{COMMUNITY_KIND_MICROBLOGS}' "
                 f"AND c.ap_id IS NULL)) AND {listable_sql('p')}")
