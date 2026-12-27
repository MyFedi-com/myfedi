"""Lemmy 1.0's enums, in snake case, as alpha names them and back. A Lemmy value PieFed has no match for takes its
nearest, as v3's do; one that is no Lemmy value is refused."""
from flask import request

POST_SORTS = {'active': 'Active', 'hot': 'Hot', 'new': 'New', 'old': 'Old', 'top': 'Top', 'scaled': 'Scaled',
              'most_comments': 'Active', 'new_comments': 'Active', 'controversial': 'Hot'}
TOP_SPANS = ((3600, 'TopHour'), (6 * 3600, 'TopSixHour'), (12 * 3600, 'TopTwelveHour'), (86400, 'TopDay'),
             (7 * 86400, 'TopWeek'), (31 * 86400, 'TopMonth'), (92 * 86400, 'TopThreeMonths'),
             (183 * 86400, 'TopSixMonths'), (275 * 86400, 'TopNineMonths'), (366 * 86400, 'TopYear'))
COMMENT_SORTS = {'hot': 'Hot', 'top': 'Top', 'new': 'New', 'old': 'Old', 'controversial': 'Controversial'}
LISTINGS = {'all': 'All', 'local': 'Local', 'subscribed': 'Subscribed', 'moderator_view': 'ModeratorView',
            'suggested': 'Popular'}
COMMUNITY_SORTS = {'active_six_months': 'Active', 'active_monthly': 'Active', 'active_weekly': 'Active',
                   'active_daily': 'Active', 'hot': 'Hot', 'new': 'New', 'old': 'Old', 'name_asc': 'Hot',
                   'name_desc': 'Hot', 'comments': 'TopPosts', 'posts': 'TopPosts', 'subscribers': 'TopSubscribers',
                   'subscribers_local': 'TopSubscribers'}

STORED_SORTS = {'hot': 'hot', 'top': 'top', 'new': 'new', 'active': 'active', 'old': 'old', 'scaled': 'scaled'}
STORED_LISTINGS = {'subscribed': 'subscribed', 'local': 'local', 'popular': 'all', 'all': 'all',
                   'moderating': 'moderator_view'}
STORED_COMMENT_SORTS = {'hot': 'hot', 'top': 'top', 'new': 'new', 'old': 'old', 'controversial': 'controversial'}


def chosen(table: dict, given: str | None) -> str | None:
    """`given` as alpha names it, None for none given; one that is no Lemmy value is refused."""
    if given in (None, ''):
        return None
    if given not in table:
        raise Exception('invalid_request')
    return table[given]


def post_sort(given: str | None = None, seconds: str | None = None) -> str | None:
    """A PostSortType (the query's `sort`, unless given) as alpha's sort, `top` narrowed to the shortest of TOP_SPANS
    that covers the time range."""
    given = request.args.get('sort') if given is None else given
    sort = chosen(POST_SORTS, given)
    seconds = request.args.get('time_range_seconds') if seconds is None else seconds
    if sort == 'Top' and seconds and seconds.isdigit() and int(seconds) > 0:
        return next((name for span, name in TOP_SPANS if int(seconds) <= span), 'TopAll')
    return sort
