"""Which feeds a reader is shown. A list offers the feeds of one domain, the viewer's (`feed_view_domain`), and every
remote feed, less those `hidden_here` hides, so an onion feed is not listed off the onion. It also says which feeds
other servers may see, how many of a feed's communities show here, and whether a feed may join a member to a community.
"""
from flask import has_request_context, request
from flask_login import current_user
from sqlalchemy import and_, func, not_, or_, true

from app.extensions import db
from app.local_only import community_local_only, hidden_here, hidden_here_clause, hides_anything_here, \
    hides_nothing, switched_off, switched_off_clause, without_hidden_here, without_switched_off
from app.models import Community, Feed, FeedItem, User
from app.storefront import DomainInfo, current_storefront, primary_domain, on_domain


def _owns_public_feed(domain: DomainInfo, signed_in: bool) -> bool:
    """Whether `domain` owns a public, unbanned local feed this reader may see (`hidden_here`). Not cached: a feed
    made, banned or made private must change the answer at once, and the answer differs by reader."""
    return Feed.query.filter(Feed.ap_id.is_(None), Feed.public.is_(True), Feed.banned.is_(False),
                             on_domain(domain, Feed), not_(hidden_here_clause(Feed, signed_in))).first() is not None


def feed_view_domain(account=None) -> DomainInfo:
    """The domain whose feeds a viewer's lists show. `account` is the API's token user; else the signed-in local user;
    else none. That is the account's home domain, or the storefront when there is no account. An account homed on a
    local-only domain other than the storefront browses as logged out, so it sees the storefront's feeds. A local-only
    domain that owns no public feed shows the primary domain's."""
    here = current_storefront()
    if account is None and current_user.is_authenticated:
        account = current_user
    domain = here
    if account is not None:
        home = account.home_domain()
        if home.federates or home.id == here.id:
            domain = home
    if not domain.federates and not _owns_public_feed(domain, account is not None):
        return primary_domain()
    return domain


def feeds_on_domain_clause(domain: DomainInfo):
    """The feeds a list on `domain` offers: every remote feed, and the local ones `domain` owns. It does not depend on
    the reader, so a list cached per domain may use it; `listed_feeds_clause` adds the reader's part."""
    return or_(Feed.ap_id.isnot(None), and_(Feed.ap_id.is_(None), on_domain(domain, Feed)))


def listed_feeds_clause(domain: DomainInfo, signed_in: bool | None = None):
    """`feeds_on_domain_clause` without the feeds this storefront hides from its reader (`hidden_here`; `signed_in`
    as there)."""
    return and_(feeds_on_domain_clause(domain), not_(hidden_here_clause(Feed, signed_in)),
                not_(switched_off_clause(Feed)))


def feed_shown_here(feed: Feed, signed_in: bool | None = None) -> bool:
    """Whether this storefront shows `feed` to its reader: `hidden_here`, the shared local-only rule, which hides a
    local feed with its home domain and with its owner. An onion feed is shown on the onion only, to a signed-in reader.
    `signed_in` as in `hidden_here`.
    """
    return not hidden_here(feed, signed_in)


def feeds_shown_here_clause(signed_in: bool | None = None):
    """`feed_shown_here` as a filter on Feed."""
    return not_(hidden_here_clause(Feed, signed_in))


def feed_local_only(feed: Feed) -> bool:
    """True for a local feed that does not exist to other servers: its home domain does not federate (an onion feed), or
    its owner is a local-only account (a legacy row filed under the primary domain). It is the shared rule's answer for
    a reader who is not signed in, which every storefront gives alike, so the federation rule and the display rule share
    their domain test.
    """
    return hidden_here(feed, signed_in=False)


def federating_feed_clause():
    """`feed_local_only` as a filter on Feed: keeps the feeds other servers may see. A plain true, with no subquery,
    while every domain federates."""
    clause = hidden_here_clause(Feed, signed_in=False)
    return true() if hides_nothing(clause) else not_(clause)


def shown_feed_communities(query, signed_in: bool | None = None):
    """`query` over Community (or over rows joined to it) without the communities this storefront hides from its reader,
    `hidden_here` as a filter. A clearnet feed that holds an onion community never shows it off the onion. `signed_in`
    as in `hidden_here`.
    """
    return without_switched_off(without_hidden_here(query, Community, signed_in), Community)


def community_shown_here(community: Community, signed_in: bool | None = None) -> bool:
    """`shown_feed_communities` for one row."""
    return not hidden_here(community, signed_in) and not switched_off(community)


def _hidden_community_counts(signed_in: bool | None) -> dict[int, int]:
    """How many communities each feed holds that this storefront hides from its reader, for the feeds that hold any: one
    grouped query, kept for the rest of the request so a list of feeds costs one, not two per feed."""
    key = f'feed_hidden_community_counts:{signed_in}'
    kept = request.environ if has_request_context() else {}
    if key not in kept:
        rows = db.session.query(FeedItem.feed_id, func.count(FeedItem.id)).join(
            Community, Community.id == FeedItem.community_id).filter(
            or_(hidden_here_clause(Community, signed_in), switched_off_clause(Community))).group_by(FeedItem.feed_id).all()
        kept[key] = dict(rows)
    return kept[key]


def shown_community_count(feed: Feed, signed_in: bool | None = None) -> int:
    """`feed.num_communities` without the communities this storefront hides from its reader, so a count never tells that
    one is there (`signed_in` as in `hidden_here`). The stored count when nothing is hidden here (no query)."""
    if not hides_anything_here():
        return feed.num_communities or 0
    return max(0, (feed.num_communities or 0) - _hidden_community_counts(signed_in).get(feed.id, 0))


def feed_may_join(community: Community, member: User) -> bool:
    """Whether a feed may join `member` to `community` for them. Never a local-only community outside the member's home
    domain: the membership would tie that account to a domain it does not use (an onion community and a clearnet
    account, or the reverse). A worker has no storefront, so it asks the domains and not `hidden_here`."""
    return not community_local_only(community) or community.home_domain().id == member.home_domain().id
