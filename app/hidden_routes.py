"""One gate, in front of every view, for the routes that name an account, community, feed, post or reply (follow-up
F6; feeds from per-domain feeds Task 7).

Off its own domain a local-only domain's rows are hidden from every reader (`hidden_here`). A route whose arguments
name one must answer exactly as a route naming a row nobody holds, or the difference tells a clearnet reader what
exists on the onion. So the answer for both is decided here, before any view runs, and is the same `abort(404)`:

- an id argument (`ID_ARGUMENTS`) that names a hidden row, or no row at all, is 404. This is intended: a view that
  answered an id nobody holds with a flash, a redirect or an htmx fragment answers 404 while anything is hidden on its
  storefront, since a different answer for the two would be the oracle (re-review N-m9);
- a name argument that is a handle on a hidden domain (`bob@<onion>`), or a host argument that is a hidden domain,
  is 404 whether or not the name is held there, so a lookup tells nothing either;
- a bare `/u/<name>` on the primary domain also finds an account by its alternate name, on any domain, so that one
  is looked up, and 404 when it is hidden here.

It asks only the storefront's part of the rule (`signed_in=True`): what a logged-out reader is refused (plan C2) is each
view's own answer. When nothing is hidden on this storefront it asks nothing at all, so a site with no local-only
domain, and the onion itself, keep every answer they had. Any string argument holding a NUL is 404 everywhere, on
every route: it names no row, and Postgres refuses it in a string; so is a host argument that names no host.

A feed name is judged by its host alone, as an account's or a community's is: whether a bare name is held is the
view's to answer, through the one resolver (`actor_to_feed`), which answers a hidden feed as one nobody holds.

Every argument of every route is either in the table or on `NON_OBJECT_ARGUMENTS`, the arguments that name nothing a
reader could be hidden from; tests/test_hidden_routes_table.py walks the URL map and fails on any other."""
from collections import Counter
from urllib.parse import urlsplit

from flask import abort, current_app, request
from sqlalchemy import func, select
from werkzeug.exceptions import HTTPException

from app.extensions import db
from app.local_names import actor_to_blocklist, primary_domain_user, primary_domain_users
from app.local_only import conversation_hidden_here, hidden_conversation_clause, hidden_primary_domain, hidden_here, \
    hidden_here_clause, hidden_message_clause, hides_anything_here, keep_for_request, message_hidden_here
from app.models import Blocklist, ChatMessage, Community, Conversation, Feed, Instance, Notification, Post, PostReply, User
from app.storefront import current_storefront, primary_domain, domain_for_host, host_hidden_here, instance_visible_here, \
    normalise_host, on_domain

_PG_INT_MAX = 2 ** 31 - 1   # a larger id names no row, and Postgres refuses it as an integer


def _host_hidden(host: str) -> bool:
    """Whether `host`, as a path spells it (any case, a port, a trailing dot), is a domain hidden here."""
    return host_hidden_here(normalise_host(host) or host)


def _handle_hidden(name: str) -> bool:
    """Whether the name or handle `name` is on a domain hidden here: `bob@<onion>`, `!art@<onion>`."""
    return any(_host_hidden(part) for part in name.split('@')[1:])


def _feed_path_hidden(path: str) -> bool:
    """`_handle_hidden` for each segment of a feed's path (`parent/child@<onion>.rss`): a feed of a hidden domain is
    named by any of them."""
    return any(_handle_hidden(segment) for segment in path.split('/'))


def _user_name_hidden(name: str) -> bool:
    """`_handle_hidden`, and for a bare name on the primary domain, the account it finds by its alternate name too
    (as the `/u/<actor>` views find it)."""
    if _handle_hidden(name):
        return True
    if '@' in name or not current_storefront().is_primary:
        return False   # a bare name elsewhere is that storefront's own account, which is never hidden on it
    user = primary_domain_user(name, allow_banned=True)
    return user is not None and hidden_here(user, True)


def _row_hidden(row) -> bool:
    return hidden_here(row, True)


def _blocklist_hidden(blocklist) -> bool:
    """A blocklist is its owner's: hidden here when its owner is (a local-only account's, off its own domain)."""
    owner = db.session.get(User, blocklist.user_id) if blocklist.user_id else None
    return owner is not None and hidden_here(owner, True)


def _blocklist_name_hidden(name: str) -> bool:
    """`_handle_hidden`, and for one of ours, whether the blocklist the `/b/<actor>` and `/blocklist/<actor>/...` views
    find by it (`actor_to_blocklist`) is hidden here, so a hidden account's list answers as a name nobody holds."""
    if _handle_hidden(name):
        return True

    blocklist = actor_to_blocklist(name)
    return blocklist is not None and _blocklist_hidden(blocklist)


# An id argument: the model it names, and whether that row is hidden here
_IDS = {
    'user_id': (User, _row_hidden), 'to': (User, _row_hidden), 'new_owner': (User, _row_hidden),
    'account_id': (User, _row_hidden),   # Mastodon's API (plan W1)
    'community_id': (Community, _row_hidden),
    'feed_id': (Feed, _row_hidden),   # with its home domain and its owner (per-domain feeds Task 7)
    'post_id': (Post, _row_hidden),
    'comment_id': (PostReply, _row_hidden), 'post_reply_id': (PostReply, _row_hidden),
    'conversation_id': (Conversation, conversation_hidden_here),   # it names its members: the onion side, off the onion
    'message_id': (ChatMessage, message_hidden_here),   # with its conversation's members (m4)
    'instance_id': (Instance, lambda row: not instance_visible_here(row.id)),
    'blocklist_id': (Blocklist, _blocklist_hidden),   # v1.9.3's blocklists: hidden with their owner
}
# A name or host argument: whether its value is hidden here
_NAMES = {
    'person': _handle_hidden, 'community': _handle_hidden, 'community_name': _handle_hidden,
    'feed_owner': _handle_hidden, 'feed_name': _handle_hidden, 'feedname': _handle_hidden,
    'feed_path': _feed_path_hidden,
    'domain': _host_hidden, 'instance_domain': _host_hidden,
}
_HOSTS = frozenset({'domain', 'instance_domain'})
# `actor` names a different kind of row by where it is: the rule's first path segment
_ACTORS = {'/u/': _user_name_hidden, '/c/': _handle_hidden, '/community/': _handle_hidden, '/f/': _handle_hidden,
           '/feed/': _handle_hidden, '/b/': _blocklist_name_hidden, '/blocklist/': _blocklist_name_hidden}

CONTENT_ID_ARGUMENTS = frozenset({'post_id', 'comment_id', 'post_reply_id'})
ID_ARGUMENTS = frozenset(_IDS)   # each an `int:` argument wherever it is used (tests/test_hidden_routes_table.py)
OBJECT_ARGUMENTS = ID_ARGUMENTS | frozenset(_NAMES)

# The arguments that name no account, community, feed, post or reply, or name one that an argument above already names
# (a page of a community, a revision of its wiki page). A value is None, or the rule prefixes it is allowed under.
NON_OBJECT_ARGUMENTS = {
    # what to show, and how
    'mode': None, 'sort': None, 'type': None, 'state': None, 'view_filter': None, 'filter': None, 'year': None,
    'vote_direction': None, 'federate': None, 'emoji': None, 'collection': None, 'feed_type': None, 'result': None,
    'offer_markdown_source': None, 'whatever': None,
    'action': ('/tag/', '/user/'),   # R7's web actions: follow, feature or endorse (the tag or the account is gated)
    'software': ('/statistics/',),   # v1.8.10's statistics page: a fediverse software name, not a row
    # secrets and one-time values: a token, a nonce, a signature
    'token': None, 'nonce': None, 'sig': None, 'key': None, 'uuid': None,
    # rows that are not an account, community, feed, post or reply
    'offer_id': None, 'subscription_id': None,
    # a payment provider's webhook; which of Mastodon's admin lists PieFed keeps none of (app.mastodon.admin); or a
    # token set's owner kind (modern UI P6), whose API answers an owner the token's person may not edit, hidden or
    # not, with the same 404 (app.tokens.api._owner)
    'kind': ('/payments/webhook/', '/api/v1/admin/', '/admin/sign_up_blocks/', '/api/v1/trends/', '/api/tokens/v1/sets/'),
    'owner_id': ('/api/tokens/v1/sets/',),
    # modern UI P4-P8: the signed-in person's own pins and featured items, and which way one moves; a caption of a
    # post its post_id names (gated); a Tube kiosk by name; a token set's upload, file type and preview signature,
    # each route deciding itself who may see the owner, with one 404 for every refusal (app.tokens.routes)
    'pin_id': ('/user/pins/',), 'feature_id': ('/user/features/',), 'direction': ('/user/pins/', '/user/features/'),
    'caption_id': ('/post/',), 'kiosk': ('/tube/',),
    'asset_id': ('/tokens/assets/', '/tokens/preview/', '/api/tokens/v1/sets/'), 'extension': ('/tokens/',),
    'signed': ('/tokens/preview/',),
    'tag': None, 'tag_id': None, 'topic_id': None, 'topic_path': None, 'topic_name': None, 'flair_id': None,
    'emoji_id': None, 'filter_id': None, 'rss_feed_id': None,   # an RssFeed: its community_id is gated
    'mutes_list': ('/u/',),   # which of the owner's own C2S lists of blocks, mutes and filters (C2S stage 27)
    'image_id': None, 'file_id': None, 'passkey_id': None,
    'fid': ('/post_image/',),   # a File, as file_id: a teaser's image measured in the browser
    # v1.9.3's second factors: the signed-in person's own authenticator app or trusted device (anyone else's is
    # answered as none: app.user.passkeys)
    'totp_id': ('/user/totp/delete/',), 'entry_id': None, 'category_id': None,
    'activity_id': None, 'page_id': None, 'revision_id': None, 'slug': None,
    'domain_id': None,   # a link domain (/d/) or, for an admin, a hosted domain's settings
    'role_id': ('/admin/',), 'grant_id': ('/admin/',),   # a role and a grant (RBAC), Admin's pages alone
    # a gift or referral code (paid membership G6), monetization's page; or one made for the signed-in member to hand
    # out, whose QR code is answered to that member alone (owner 2026-11-16)
    'code_id': ('/admin/payments/codes/', '/user/settings/referrals/codes/'),
    'app_id': ('/user/settings/apps/',),   # an OAuth app; revoking touches the signed-in person's own tokens alone
    # connected accounts: a service by name, and the signed-in person's own connection or post copy (404 for anyone
    # else's: app.user.connections)
    'service_name': ('/user/settings/connections/',),
    'connection_id': ('/user/settings/connections/',), 'crosspost_id': ('/user/settings/crossposts/',),
    # Mastodon's API (plan W1.2): a status id is a snowflake naming a post or comment, a list id a joined community;
    # their routes answer a hidden one as one nobody holds themselves (app.mastodon.readable, _joined)
    'status_id': ('/api/v1/statuses/', '/api/admin/moderate/post/', '/api/v1.1/archive/', '/api/pixelfed/v1/archive/'),
    'list_id': ('/api/v1/timelines/list/', '/api/v1/lists/', '/api/v1/watched-words/server/lists/'),
    'media_id': ('/api/v1/media/',),   # the viewer's own upload: anyone else's is answered as one nobody holds
    # a poll is its post's (answered as nobody's when the viewer may not read it: app.mastodon.polls); a filter's
    # keywords are the viewer's own (anyone else's as nobody's: app.mastodon.filters); the site's announcement and a
    # hashtag name nobody's row
    'poll_id': ('/api/v1/polls/',),
    'keyword_id': ('/api/v2/filters/keywords/', '/api/v1/filters/'), 'announcement_id': ('/api/v1/announcements/',),
    # the rest of Mastodon's API (its completion): a status quoting another, a notification group (one notification,
    # the viewer's own), a scheduled status (the viewer's own post, anyone else's answered as none), a date of the
    # terms; and what PieFed keeps none of, every id answered alike (app.mastodon.absent, grouped, discover)
    'quoting_status_id': ('/api/v1/statuses/',), 'group_key': ('/api/v2/notifications/',),
    'scheduled_id': ('/api/v1/scheduled_statuses/',), 'date': ('/api/v1/instance/terms_of_service/',),
    'request_id': ('/api/v1/notifications/requests/',), 'featured_id': ('/api/v1/featured_tags/',),
    'collection_id': ('/api/v1/collections/', '/api/v1.1/collections/', '/api/pixelfed/v1/collections/'),
    'item_id': ('/api/v1/collections/',),
    'refresh_id': ('/api/v1_alpha/async_refreshes/',), 'emoji_name': ('/api/v1/announcements/',),
    'filter_status_id': ('/api/v2/filters/statuses/',),
    # PeerTube's API (plans W2.1, W2.2): a video id names a post, a thread id a comment of it, a handle a person or a
    # community; their routes answer a hidden one as one nobody holds (app.peertube.entities.find_video, actors,
    # subscriptions._named)
    'video_id': ('/api/v1/videos/', '/videos/watch/', '/w/', '/api/v1/users/me/videos/',
                 '/api/v1/users/me/history/videos/', '/download/videos/generate/', '/api/v1/player-settings/videos/'),
    'thread_id': ('/api/v1/videos/',),
    'handle': ('/api/v1/accounts/', '/api/v1/video-channels/', '/api/v1/users/me/subscriptions/',
               '/api/v1/player-settings/video-channels/', '/api/v1/watched-words/accounts/',
               '/api/v1/automatic-tags/'),
    # what PeerTube keeps and PieFed does not: each is answered alike whatever it names (app.peertube.absent)
    '_kind': ('/api/v1/', '/feeds/', '/api/v1.1/', '/api/pixelfed/v1/'), '_ref': ('/api/v1/', '/feeds/'),
    '_change': ('/api/v1/admin/trends/',),   # a trend review PieFed refuses
    '_video': ('/api/v1/runners/',),
    # and Pixelfed's (app.mastodon.pixelfed_more): its groups and administration, a collection, a place, a token of
    # the person's own (anyone else's answered as none), an instance ban
    '_rest': ('/api/v0/groups/', '/api/admin/'),
    'place_id': ('/api/v1.1/places/', '/api/pixelfed/v1/places/'), 'token_id': ('/api/v1.1/accounts/',),
    # Mastodon's admin API (app.mastodon.admin): a block or allow on the federation page's lists, which name no row of
    # a domain of ours; a report's id is the admin queue's, answered as none when hidden here (app.shared.admin)
    # a post hidden from the whole site, which every gate above answers as one nobody holds: its own list shows it
    # again, to who may (app.shared.site_hidden.hidden_post: any other id is one 404)
    'hidden_post_id': ('/admin/hidden_posts/',),
    'words_list_id': ('/admin/watched_words/',),   # a list of the server's watched words: no row of a domain
    'block_id': ('/api/v1/admin/', '/admin/sign_up_blocks/'),   # a domain, IP or e-mail block: no account's row
    'allow_id': ('/api/v1/admin/domain_allows/',),
    # PeerTube's blocked account, named, which app.peertube.admin looks up through found_here (none when hidden here)
    'account_name': ('/api/v1/server/blocklist/accounts/',),
    'playlist_id': ('/api/v1/video-playlists/',),
    # its sign-up's application, whose account the check refuses when hidden here (app.peertube.signup)
    'registration_id': ('/api/v1/users/registrations/',),
    # the person's own report and its (never kept) messages: anyone else's is answered as none (app.peertube.abuses)
    # a channel's image by kind, a moderator of it (anyone else's is not found: app.peertube.channels) and an answer
    'image': ('/api/v1/video-channels/',), 'collaborator_id': ('/api/v1/video-channels/',),
    'answer': ('/api/v1/video-channels/',),
    'session_id': ('/api/v1/users/',),   # one of the person's own tokens (anyone else's: app.peertube.personal)
    'abuse_id': ('/api/v1/abuses/',), 'abuse_message_id': ('/api/v1/abuses/',),
    'metric': ('/api/v1/videos/',),   # a statistic's name
    'locale': ('/client/locales/',),   # a language code: PeerTube's server translations name no row
    # Pixelfed's account by name (plan W1.4a): a hidden account is answered as one nobody holds, Pixelfed's []
    # and gpodder sync's (plan W4): the person signed in, whose own rows alone a call reaches (app.gpodder.auth)
    'username': ('/api/v1.1/accounts/username/', '/api/2/'),
    # a device of the person signed in, made by its first call; or (v1.9.3) one they trusted at a second-factor login
    'device_id': ('/api/2/', '/user/trusted_device/delete/'),
    '_anything': ('/api/v3/', '/api/v4/'),   # Lemmy's API's endpoints not served: each answers not_found alike (app.lemmy)
    # the reader's own rows, which show a hidden target as text with a note (app/local_names.py)
    'notification_id': None, 'report_id': None,
    # an activity: the result of one sent here, for its sender, and this storefront's own logged outbound ones, which
    # never name local-only content (it is never sent)
    'id': ('/activity_result/', '/activities/'),
    'filename': ('/static/', '/bootstrap/static/', '/theme/'),   # a static file, or a custom theme's image or font
    # a domain's custom themes (custom themes spec): a theme, a shipped theme's name and what to do to one
    'theme_id': ('/admin/domains/', '/theme/', '/admin/themes/'),   # and a custom theme's modern look's editor
    'name': ('/admin/domains/', '/api/v1/tags/', '/tokens/classic/'),   # and a shipped theme's token counterpart (P5)
    'change': ('/admin/domains/', '/api/v1/admin/', '/admin/report/'),   # what to do: a theme's, or an admin API's undo of a state
}

# Routes that answer every id alike, so they tell nothing, and that an onion account must still reach wherever the link
# was built: the unsubscribe links of an email, which a task builds on the primary domain for every account. And a
# modern UI token stylesheet, named by its owner's kind and id: it decides itself who may see that owner, hidden-here
# included, and answers every refusal with the same 404 (app.tokens.access)
EXEMPT_ENDPOINTS = frozenset({'user.user_newsletter_unsubscribe', 'user.user_email_notifs_unsubscribe', 'tokens.stylesheet'})


def _junk(name: str, value) -> bool:
    """Whether a string argument, any of them, holds a NUL, which names no row and which Postgres refuses in a string,
    or a host argument names no host at all."""
    if not isinstance(value, str):
        return False
    return '\x00' in value or (name in _HOSTS and not normalise_host(value))


def actor_kind(rule: str):
    """What tells whether the `actor` of the route `rule` is hidden here, or None when the rule names no kind."""
    return next((hidden for prefix, hidden in _ACTORS.items() if rule.startswith(prefix)), None)


def _value_hidden(name: str, value, rule: str, missing: bool = True) -> bool:
    """Whether the argument `name`'s `value` in the route `rule` names a row hidden here; an id nobody holds counts
    as hidden when `missing` says so (the gate's answer for both is one)."""
    if name in _IDS:
        if not isinstance(value, int) or not 0 < value <= _PG_INT_MAX:
            return False   # no row can have it: the view answers as for any id nobody holds
        model, hidden = _IDS[name]
        row = db.session.get(model, value)
        return missing if row is None else hidden(row)
    if name == 'actor':
        return actor_kind(rule)(value)
    return _NAMES[name](value)


def refuse_hidden_route() -> None:
    """The app's before_request: 404 when a view argument names a row hidden here, or, for an id, no row at all, so
    both answers are one (see the module's docstring)."""
    args, rule = request.view_args, request.url_rule
    if not args or rule is None:
        return
    if any(_junk(name, value) for name, value in args.items()):
        abort(404)
    if request.endpoint in EXEMPT_ENDPOINTS:
        return
    named = [(name, value) for name, value in args.items() if name == 'actor' or name in OBJECT_ARGUMENTS]
    if not named:
        return
    if not hides_anything_here():
        # a post hidden from the whole site (app.shared.site_hidden) is hidden on every storefront: only its id, and
        # only when it names a row, so an id nobody holds is still the view's own answer here
        if any(name in CONTENT_ID_ARGUMENTS and _value_hidden(name, value, rule.rule, missing=False)
               for name, value in named):
            abort(404)
        return
    if any(_value_hidden(name, value, rule.rule) for name, value in named):
        abort(404)


def off_this_host(url: str | None) -> bool:
    """Whether `url` is absolute and on a host other than this request's: never redirected to from here."""
    try:
        host = urlsplit(url or '').netloc
    except ValueError:
        return True
    return bool(host) and normalise_host(host) != normalise_host(request.host)


class _Plan:
    """What one link or notification names, gathered without a query, so a page's worth resolve in one query per
    model: `hidden` when that is already known (a hidden host or handle, a hidden instance row), else the rows and the
    bare `/u/` names that decide it."""
    __slots__ = ('hidden', 'rows', 'names', 'stored')

    def __init__(self):
        self.hidden, self.rows, self.names, self.stored = False, [], [], []


def _plan_path(plan: _Plan, url: str | None) -> None:
    """Add what `url`, one of our own pages, names to `plan`, by the gate's table. An absolute URL on a hidden host is
    hidden whatever its path; a path that is no page of ours, or another site's, names nothing."""
    if not url:
        return
    try:
        parts = urlsplit(url)
    except ValueError:   # a URL nobody can parse names no page of ours
        return
    if parts.netloc and _host_hidden(parts.netloc):
        plan.hidden = True
        return
    if parts.netloc and domain_for_host(parts.netloc) is None:
        return   # another site's page: its path names none of our rows
    try:
        rule, args = current_app.url_map.bind_to_environ(request.environ).match(
            parts.path, method='GET', return_rule=True)
    except HTTPException:   # not a page of ours, or a redirect
        return
    for name, value in args.items():
        if (name != 'actor' and name not in OBJECT_ARGUMENTS) or _junk(name, value):
            continue
        if name in _IDS:
            if isinstance(value, int) and 0 < value <= _PG_INT_MAX:
                plan.rows.append((_IDS[name][0], value))
        elif name == 'actor' and actor_kind(rule.rule) is _user_name_hidden and '@' not in value \
                and current_storefront().is_primary:
            plan.names.append(value)   # found by its alternate name too: looked up with the page's others
        elif (actor_kind(rule.rule) if name == 'actor' else _NAMES[name])(value):
            plan.hidden = True


# The ids a notification's `targets` may hold of what it is about
_NOTIFIED = (('post_id', Post), ('comment_id', PostReply), ('suspect_post_id', Post),
             ('suspect_comment_id', PostReply), ('community_id', Community), ('author_id', User),
             ('suspect_user_id', User), ('feed_id', Feed))   # a feed's notification names the feed (task 7)
# the name-built links a notification stored before follow-up F1: the model, and the targets key of its id
_STORED_LINKS = {'/c/': (Community, 'community_id'), '/u/': (User, 'suspect_user_id')}


def _plan_notification(notification) -> _Plan:
    """`notification`'s plan: its link as stored and as following it resolves it (notification_href), its author,
    and its targets' ids."""
    plan, targets = _Plan(), notification.targets or {}
    if getattr(notification, 'local_only', True) is False:
        return plan   # stamped as naming no local-only row: hidden nowhere (local_only.notification_stamps)
    _plan_path(plan, notification.url)
    stored = _STORED_LINKS.get((notification.url or '')[:3])
    if stored is not None and not isinstance(targets.get(stored[1]), int):
        plan.stored.append((stored[0], notification.url[3:]))   # notification_href finds it by its stored name
    author_id = getattr(notification, 'author_id', None)
    if isinstance(author_id, int):
        plan.rows.append((User, author_id))
    plan.rows.extend((model, targets[key]) for key, model in _NOTIFIED if isinstance(targets.get(key), int))
    return plan


def _hidden_ids(model, ids: set) -> set:
    """The ids of `ids` whose `model` rows are hidden here, in one query. The rows themselves are read in one more, so
    the page's own lookups of them (target_link) find them in the session."""
    ids = {id_ for id_ in ids if 0 < id_ <= _PG_INT_MAX}
    if not ids:
        return set()
    if model is Conversation:
        clause = hidden_conversation_clause(Conversation.id)
    elif model is ChatMessage:
        clause = hidden_message_clause()
    elif model is Instance:
        return {id_ for id_ in ids if not instance_visible_here(id_)}
    else:
        keep_for_request(db.session.scalars(select(model).where(model.id.in_(ids))).unique())   # for target_link
        clause = hidden_here_clause(model, True)   # never false(): the caller has seen that something is hidden
    return set(db.session.scalars(select(model.id).where(model.id.in_(ids), clause)))


def _stored_hidden(model, names: set) -> set:
    """Which bare names a notification stored before follow-up F1 name a row hidden here: the primary domain's
    (stored_name_id), so only when the primary domain itself is hidden here. A handle's host decides it already."""
    bare = {name.lower() for name in names if '@' not in name}
    if not bare or not hidden_primary_domain():
        return {name for name in names if '@' in name and _handle_hidden(name)}
    column = User.user_name if model is User else Community.name
    held = set(db.session.scalars(select(func.lower(column)).where(func.lower(column).in_(bare),
                                                                    model.ap_id.is_(None),
                                                                    on_domain(primary_domain(), model))))
    return {name for name in names if name.lower() in held or ('@' in name and _handle_hidden(name))}


def _resolve(plans: list) -> list:
    """Whether each of `plans` names something hidden here: one query per model for all of them together."""
    wanted = {}
    for plan in plans:
        for model, id_ in plan.rows:
            wanted.setdefault(model, set()).add(id_)
    hidden = {model: _hidden_ids(model, ids) for model, ids in wanted.items()}
    users = primary_domain_users({name for plan in plans for name in plan.names})
    stored = {}
    for plan in plans:
        for model, name in plan.stored:
            stored.setdefault(model, set()).add(name)
    stored_hidden = {model: _stored_hidden(model, names) for model, names in stored.items()}
    return [plan.hidden
            or any(id_ in hidden[model] for model, id_ in plan.rows)
            or any(users[name] is not None and hidden_here(users[name], True) for name in plan.names)
            or any(name in stored_hidden[model] for model, name in plan.stored)
            for plan in plans]


def path_hidden_here(url: str | None) -> bool:
    """Whether `url`, one of our own pages (a notification's link), names a row hidden here, so it is never followed
    or linked: the redirect would spell the onion's name (follow-up F6). See `_plan_path`. A row that is gone names
    nothing hidden."""
    if not url or not hides_anything_here():
        return False
    plan = _Plan()
    _plan_path(plan, url)
    return _resolve([plan])[0]


def hidden_notifications(notifications) -> list:
    """Whether each of `notifications` is about something hidden here (follow-up F6): its link, as stored or as
    following it resolves it, names a hidden row, or its author, or its targets name a hidden post, reply, community
    or account. Its page then shows only the note (`hidden_note`). A page of them costs one query per model, whatever
    their number (N-m4), and none at all where nothing is hidden."""
    notifications = list(notifications)
    if not notifications or not hides_anything_here():
        return [False] * len(notifications)
    return _resolve([_plan_notification(notification) for notification in notifications])


def notification_hidden(notification) -> bool:
    """`hidden_notifications` for one notification."""
    return hidden_notifications([notification])[0]


def _stamped_notifications(user_id: int, unread_only: bool):
    """The columns `hidden_notifications` reads of the stamped notifications of the account `user_id`, only the unread
    ones when `unread_only` says so. The predicate is the partial index's own, the bare `local_only`: Postgres uses a
    partial index only when the query's WHERE implies the index's, and it does not read `local_only IS TRUE` as
    implying it (re-review 4, M1)."""
    query = select(Notification.url, Notification.targets, Notification.author_id, Notification.read,
                   Notification.notif_type, Notification.subtype).where(Notification.user_id == user_id,
                                                                        Notification.local_only)
    if unread_only:
        query = query.where(Notification.read.is_(False))
    return query


def _hidden_counts(user_id: int, unread_only: bool) -> Counter:
    """The notifications of the account `user_id` hidden here (`hidden_notifications`), only the unread ones when
    `unread_only` says so, counted by `(read, notif_type, subtype)`. Nothing, and no query, where nothing is hidden.
    Elsewhere one query, on the partial index of the stamped ones, reads the columns the batch looks at, of only the
    notifications stamped as naming a local-only row; the batch costs one query per model. So the rows read are the
    onion-related ones, whatever the number of others (re-review 3, I1)."""
    if not hides_anything_here():
        return Counter()
    rows = db.session.execute(_stamped_notifications(user_id, unread_only)).all()
    return Counter((bool(row.read), row.notif_type, row.subtype)
                   for row, hidden in zip(rows, hidden_notifications(rows)) if hidden)


def hidden_unread(user_id: int) -> Counter:
    """The unread notifications of the account `user_id` hidden here, counted by `(notif_type, subtype)`."""
    return Counter({(notif_type, subtype): count
                    for (_, notif_type, subtype), count in _hidden_counts(user_id, True).items()})


def hidden_by_read_state(user_id: int) -> Counter:
    """All the notifications of the account `user_id` hidden here, counted by whether they are read, so a total
    counts none of them, read or not (round 4 security scan)."""
    counts = Counter()
    for (read, _, _), count in _hidden_counts(user_id, False).items():
        counts[read] += count
    return counts


def unread_shown(user) -> int:
    """`user.unread_notifications` less the unread ones hidden here: the count a page or a client shows, so it never
    promises notifications the list leaves out (re-review 2, m1). Computed once per request and count."""
    unread = max(user.unread_notifications or 0, 0)
    if not unread or not hides_anything_here():
        return unread
    shown = request.__dict__.setdefault('_unread_shown', {})   # this request's, which a page asks several times
    if (user.id, unread) not in shown:
        shown[(user.id, unread)] = max(0, unread - sum(hidden_unread(user.id).values()))
    return shown[(user.id, unread)]
