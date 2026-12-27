import re

from urllib.parse import urlparse

from flask import current_app, g
from sqlalchemy import and_, desc, not_, or_

from app.rfc3339 import utc_z
from app.activitypub.util import actor_json_to_model, create_resolved_object, find_actor_or_create, find_community, \
    find_microblogging_community, is_user_actor
from app.activitypub.content_fields import NEW_CONTENT_TYPES
from app.activitypub.fetch import remote_object_to_json
from app.activitypub.objects import host_of, normalise_actor_string
from app.api.alpha.utils.community import get_community_list
from app.api.alpha.utils.found import a_post
import app.reads.post as reads_post   # the module, as post.py imports it (import cycle)
from app.api.alpha.utils.post import get_post_list
from app.api.alpha.utils.user import get_user_list
from app.api.alpha.utils.reply import get_reply_list
from app.api.alpha.views import search_view, post_view, reply_view, user_view, community_view, feed_view, \
    neutral_person, reply_removal_ack_view
from app.community.util import search_for_community
from app.discovery.podcast import PODCAST_DROP, podcast_route_for, podcast_twin_named_by_other
from app.models import Post, PostReply, User, Community, BannedInstances, Feed, ModLog
from app.post.util import post_refusal
from app.storefront import current_storefront, primary_domain, domain_authority, domain_for_host, is_local_host, \
    link_host
from app.user.utils import search_for_user
from app.feed_domains import feed_shown_here
from app.local_only import hidden_here, without_hidden_here, without_local_only_actors
from app.visibility import can_view, is_open, modlog_domain_clause, modlog_local_only_clause, modlog_open_clause, \
    visible_to_clause
from app.feed.util import search_for_feed
from app.utils import authorise_api_user, gibberish, subscribed_feeds, communities_banned_from, \
    moderating_communities_ids, joined_or_modding_communities, blocked_communities, blocked_or_banned_instances, \
    community_membership_private
from app.extensions import db


from app.permissions import domains_for, user_access
def get_search(auth, data):
    # D1189. The guard was `'q' not in data and 'type_' not in data`, so
    # EITHER key satisfied it -- and `data['type_']` is read on the next line.
    # A search carrying only `q` was `KeyError: 'type_'`, measured as PROBE
    # bj1. The route's schema marks both required, so this is what a direct
    # caller hits; the guard now asks for what the function uses.
    if not data or 'q' not in data or 'type_' not in data:
        raise Exception('missing parameters for search')

    type = data['type_']
    listing_type = data['listing_type'] if 'listing_type' in data else 'All'

    data['type_'] = listing_type

    search_type = 'Posts' if type == 'Url' else type
    search_json = search_view(search_type)
    if type == 'Communities':
        data['show_nsfw'] = data.get('nsfw') in ('Include', 'Only')
        search_json['communities'] = get_community_list(auth, data)['communities']
    elif type == 'Posts' or type == 'Url':
        search_json['posts'] = get_post_list(auth, data, search_type=type)['posts']
    elif type == 'Users':
        search_json['users'] = get_user_list(auth, data)['users']
    elif type == 'Comments':
        search_json['comments'] = get_reply_list(auth, data)['comments']

    return search_json


def feed_view_arguments(user_id):
    """Everything `feed_view` needs beyond the feed itself.

    D1192. This was built inline, and only when the QUERY looked like a feed
    (`/f/` in it, or a leading `~`) -- while three `feed_view(feed=object,
    **feed_dict)` calls below can be reached by a query of any shape, because
    what a lookup ANSWERS with is not decided by how it was addressed. A
    `/m/` url that resolves to a feed was `TypeError: feed_view() argument
    after ** must be a mapping, not NoneType`, measured as PROBE bl1. The
    arguments depend on the caller, not the query, so they are built where
    they are needed.
    """
    arguments = {"variant": 2, "user_id": user_id, "include_communities": False}
    if user_id:
        g.user = db.session.get(User, user_id)
        arguments["blocked_community_ids"] = blocked_communities(user_id)
        arguments["blocked_instance_ids"] = blocked_or_banned_instances(user_id)
        arguments["subscribed"] = subscribed_feeds(user_id)
        arguments["banned_from"] = communities_banned_from(user_id)
        arguments["communities_moderating"] = moderating_communities_ids(user_id)
        arguments["communities_joined"] = joined_or_modding_communities(user_id)
    else:
        arguments["subscribed"] = []
        arguments["banned_from"] = []
        arguments["communities_moderating"] = []
        arguments["communities_joined"] = []
        arguments["blocked_community_ids"] = []
        arguments["blocked_instance_ids"] = []
    return arguments


def _own_host_author(ap_json):
    """The object's attributedTo actor id when it is on the host the object was fetched from -- the author
    resolve_remote_post hands find_community (D24 R2) -- or None. The attributedTo walk is create_resolved_object's."""
    attributed_to = ap_json.get('attributedTo')
    if isinstance(attributed_to, dict):
        attributed_to = [attributed_to]
    if isinstance(attributed_to, list):
        first = next((a for a in attributed_to if isinstance(a, str) or
                      (isinstance(a, dict) and a.get('type') in ('Person', 'Podcast'))), None)
        attributed_to = first.get('id') if isinstance(first, dict) else first
    if isinstance(attributed_to, str) and host_of(attributed_to) and host_of(attributed_to) == host_of(ap_json['id']):
        return attributed_to
    return None


def _owning_authority(server: str) -> str:
    """The host a bare name in a URL on `server` belongs to: that URL's own domain, so `shop.example/c/den` is shop's
    den and not the primary domain's. The primary domain's for a host that is none of ours."""
    domain = domain_for_host(server)
    return domain_authority(domain or primary_domain())


def _post_open_to(post: Post, user_id: int) -> bool:
    """Whether the post page would show `post` to the user `user_id` (follow-up F2)."""
    return post_refusal(post, db.session.get(User, user_id)) is None


NOT_FOUND = 'No object found.'


def _reply_open_to(reply: PostReply, user_id: int) -> bool:
    """Whether the reader may open `reply`: it is not deleted, they may see it, and the post page would show them
    its post (so a reply in a private or banned community, or under a draft, is as unknown as one nobody holds). A
    reply stays visible under a followers-only post, whose title the views withhold, so the post's own visibility is
    not asked."""
    return not reply.deleted and not hidden_here(reply, user_id is not None) and can_view(reply, user_id) and \
        post_refusal(reply.post, db.session.get(User, user_id), check_visibility=False) is None


def _community_open_to(community: Community, user_id: int | None) -> bool:
    """The gates the community page applies: not banned, not hidden here (`hidden_here`: local-only for a logged-out
    reader, and off its own domain for everyone), and a private community only for its members."""
    if community.banned or hidden_here(community, user_id is not None):
        return False
    return not community.private or community.id in community_membership_private(user_id)


def _user_open_to(user: User, user_id: int | None) -> bool:
    """A deleted or banned account, or one hidden here (`hidden_here`), is not shown."""
    return not (user.deleted or user.banned or hidden_here(user, user_id is not None))


def _feed_open_to(feed: Feed, user_id: int | None) -> bool:
    """A banned feed is not shown, nor one hidden here (`feed_shown_here`: an onion feed, off the onion, to everyone,
    an admin too), whichever way the query found it; a private feed is its owner's and an admin's alone (as
    `feed_view` has it)."""
    if feed.banned or not feed_shown_here(feed, user_id is not None):
        return False
    return feed.public or user_id == feed.user_id or user_access('manage instance feeds', user_id)


def _post_result(post: Post, user_id: int, recursive: bool = False):
    """The post as the API shows it, or the object itself for a recursive call, once the viewer gate passes. A post
    that is hidden answers with the text of a post that does not exist."""
    if not _post_open_to(post, user_id):
        raise Exception(NOT_FOUND)
    return post_view(post=post, variant=5, user_id=user_id) if not recursive else post


def _reply_result(reply: PostReply, user_id: int, recursive: bool = False):
    if not _reply_open_to(reply, user_id):
        raise Exception(NOT_FOUND)
    return reply_view(reply=reply, variant=5, user_id=user_id) if not recursive else reply


def _community_result(community: Community, user_id: int, recursive: bool = False):
    if not _community_open_to(community, user_id):
        raise Exception(NOT_FOUND)
    return community_view(community=community, variant=6, user_id=user_id) if not recursive else community


def _user_result(user: User, user_id: int, recursive: bool = False):
    if not _user_open_to(user, user_id):
        raise Exception(NOT_FOUND)
    return user_view(user=user, variant=7, user_id=user_id) if not recursive else user


def _feed_result(feed: Feed, feed_dict: dict | None, user_id: int, recursive: bool = False):
    if not _feed_open_to(feed, user_id):
        raise Exception(NOT_FOUND)
    return feed_view(feed=feed, **(feed_dict or feed_view_arguments(user_id))) if not recursive else feed


def _fetch_inner(ap_id: str, user_id: int, required: bool = True):
    """Resolve `ap_id` on the way to resolving something else, which keeps its own gates. What the caller may not
    open still lands in the database, so a hidden target is read back from there: the child resolves if its own
    gates allow it (which include the parent's, bar its followers-only visibility) and is refused as a missing
    object if they do not. A target that cannot be had at all raises as before."""
    try:
        return get_resolve_object(None, {"q": ap_id}, user_id, True)
    except Exception as error:
        if str(error) != NOT_FOUND:
            raise
        stored = Post.get_by_ap_id(ap_id) or PostReply.get_by_ap_id(ap_id)
        for model in (Community, User, Feed):
            stored = stored or db.session.query(model).filter_by(ap_profile_id=ap_id.lower()).first()
        if stored is None and required:
            raise
        return stored


def get_resolve_object(auth, data, user_id=None, recursive=False):
    if not data or 'q' not in data:
        raise Exception('missing q parameter for resolve_object')
    if auth:
        user_id = authorise_api_user(auth)
    elif user_id is None:
        # PERM-1: resolving can fetch and store remote content, so the API
        # requires an authenticated caller; in-app callers pass user_id.
        raise Exception('incorrect_login')

    query = data['q']

    # Check if this is a request for a feed, then define some boilerplate for all subsequent feed_view calls
    if "/f/" in query or query.startswith("~"):
        feed_dict = feed_view_arguments(user_id)
    else:
        feed_dict = None

    # Check to see if the query parameter is already federated and is the canonical ap url
    object = db.session.query(PostReply).filter_by(ap_id=query).first()
    if object:
        return _reply_result(object, user_id, recursive)
    object = db.session.query(Post).filter_by(ap_id=query).first()
    if object:
        return _post_result(object, user_id, recursive)
    object = db.session.query(Community).filter_by(ap_profile_id=query.lower()).first()
    if object:
        return _community_result(object, user_id, recursive)
    object = db.session.query(User).filter_by(ap_profile_id=query.lower()).first()
    if object:
        return _user_result(object, user_id, recursive)
    object = db.session.query(Feed).filter_by(ap_profile_id=query.lower()).first()
    if object:
        return _feed_result(object, feed_dict, user_id, recursive)

    # if not found and user is logged in, fetch the object if it's not hosted on a banned instance
    # note: accommodating !, @, and ~ queries for communities, people, and feeds is different from lemmy's v3 api

    server = None
    if query.startswith('https://') or query.startswith('http://'):
        try:
            parsed_url = urlparse(query)
        except ValueError:   # an unbalanced bracket in the host: a URL that names nothing, not a server error
            raise Exception(NOT_FOUND)
        server = parsed_url.netloc.lower()
    elif query.startswith('!') or query.startswith('@') or query.startswith('~'):
        name, server = normalise_actor_string(query)

    if not server:  # can't find server
        raise Exception(NOT_FOUND)
    
    if is_local_host(server):   # a link on any of this site's domains
        local_request = True
    else:
        if query.startswith('!'):
            # Check if this community is already federated
            local_request = bool(search_for_community(query.lower(), allow_fetch=False))
        elif query.startswith('@'):
            # Check if this user is already federated
            local_request = bool(search_for_user(query.lower(), allow_fetch=False))
        elif query.startswith('~'):
            # Check if this feed is already federated
            local_request = bool(search_for_feed(query.lower(), allow_fetch=False, signed_in=user_id is not None))
        else:
            local_request = False
    
    if not user_id and not local_request:  # not logged in
        raise Exception(NOT_FOUND)

    banned = db.session.query(BannedInstances).filter_by(domain=server).first()
    if banned:
        raise Exception(NOT_FOUND)
    
    # Request for something on the local instance already, check local db instead of fetching remote info
    if local_request:

        # Communities
        # D1190. This read
        #
        #     (query.startswith('!')) or
        #     (('/c/' in query) and ('/p/' not in query)) or
        #     (('/m/' in query) and ('/t/' not in query)) and
        #     ('/comment/' not in query)
        #
        # and `and` binds tighter than `or`, so the comment exclusion applied
        # to the THIRD disjunct alone. A comment url that names its community
        # -- `https://<server>/c/<name>/comment/<id>`, which is the shape
        # PieFed's own comment permalinks take -- was resolved as the
        # COMMUNITY. Measured: `PROBE bj2 outcome: ['community']`, against
        # `PROBE bj3 outcome: ['comment']` for the same comment addressed
        # without one.
        if ('/comment/' not in query) and (
            (query.startswith('!')) or
            (('/c/' in query) and ('/p/' not in query)) or
            (('/m/' in query) and ('/t/' not in query))):
            # This is a community specified using !communtiy@instance.tld notation
            if query.startswith('!'):
                object = search_for_community(query.lower(), allow_fetch=bool(user_id))
                if object:
                    return _community_result(object, user_id)
                else:
                    raise Exception(NOT_FOUND)
            
            # This is a community specified by url
            # D1193. A `try: ... except: comm_name = None` and an
            # `if not comm_name: raise` stood here, and neither could be
            # taken: this branch is reached only when `/c/` or `/m/` is in
            # the query, and `r"/[cm]/(.*?)(/|$)"` always matches such a
            # query -- the group can be empty, so `"!" + group(1)` is at
            # worst `"!"`, which is truthy. The same pair stood in the user
            # and feed branches below, on the same reasoning.
            comm_pattern = re.compile(r"/[cm]/(.*?)(/|$)")
            matches = re.search(comm_pattern, query)
            comm_name = "!" + matches.group(1)

            if "@" not in comm_name:
                comm_name = comm_name + "@" + _owning_authority(server)

            object = search_for_community(comm_name.lower(), allow_fetch=bool(user_id))

            if object:
                return _community_result(object, user_id)
            else:
                raise Exception(NOT_FOUND)

        # Users
        if query.startswith("@") or "/u/" in query:

            # This is a user specified using the @user@instance.tld notation
            # The handle whole: a hosted host's account is looked up on that domain alone (stored_user), never
            # fetched. Stripping the host left a bare name, which matched that name on every domain
            if query.startswith("@"):
                object = search_for_user(query.lower(), allow_fetch=bool(user_id))
                if object:
                    return _user_result(object, user_id)
                else:
                    raise Exception(NOT_FOUND)
            
            # This is a user specified by url
            user_pattern = re.compile(r"/u/(.*?)(/|$)")  # D1193, as above
            matches = re.search(user_pattern, query)
            user_name = matches.group(1)

            # `/u/name@host` names its own domain; a bare `/u/name` is on the domain the URL is on
            object = search_for_user(user_name.lower(), allow_fetch=bool(user_id),
                                     home=None if '@' in user_name else domain_for_host(server))
            if object:
                return _user_result(object, user_id)
            else:
                raise Exception(NOT_FOUND)
        
        # Posts
        post_patterns = ["/post/", "/p/", "/t/"]
        if any(pattern in query for pattern in post_patterns) and "/comment/" not in query:

            if "/post/" in query:
                # Post url from lemmy or older piefed url format
                post_pattern = re.compile(r"/post/(\d*)(/|$)")
            elif "/p/" in query:
                # Post url from more recent piefed versions
                post_pattern = re.compile(r"/p/(\d*)(/|$)")
            else:
                # Post url from mbin; the enclosing any(...) guarantees one of /post/, /p/ or /t/ is present
                post_pattern = re.compile(r"/t/(\d*)(/|$)")

            # D1193's fourth site: an `else: post_pattern = None` with an
            # `if not post_pattern: raise` under it, where this branch is
            # reached only when one of the three patterns is in the query.
            # The `except` below it IS reachable -- `/post/notanumber` does
            # not match -- and stays.

            # Do the regex
            matches = re.search(post_pattern, query)
            try:
                post_id = matches.group(1)
            except:
                post_id = None
                
            if not post_id:
                raise Exception(NOT_FOUND)
            
            # Since this is a local request, just search for the post by id
            object = db.session.get(Post, post_id)

            # A post this caller may not open (followers-only, unpublished, in a private or banned community, ...) is
            # as unknown to them as an id nobody holds: the gates the post page applies
            if not object:
                raise Exception(NOT_FOUND)
            return _post_result(object, user_id)
        
        # Comments
        if "/comment/" in query:
            # Do the regex
            comment_pattern = re.compile(r"/comment/(\d*)(/|$)")
            matches = re.search(comment_pattern, query)
            try:
                comment_id = matches.group(1)
            except:
                comment_id = None
            
            if not comment_id:
                raise Exception(NOT_FOUND)
            
            # Since this is a local request, just search for the comment by id
            object = db.session.get(PostReply, comment_id)

            if not object:
                raise Exception(NOT_FOUND)
            return _reply_result(object, user_id)
        
        # Feeds
        if "/f/" in query or query.startswith("~"):
            if query.startswith("~"):
                # This feed is specified using ~ notation
                object = search_for_feed(query.lower(), allow_fetch=False, signed_in=user_id is not None)

                if object and feed_dict:
                    return _feed_result(object, feed_dict, user_id)
                else:
                    raise Exception(NOT_FOUND)
            
            # This is a feed specified by url
            feed_pattern = re.compile(r"/[f]/(.*?)($)")  # D1193, as above
            matches = re.search(feed_pattern, query)
            feed_name = "~" + matches.group(1)

            if "@" not in feed_name:   # a bare `/f/name` is on the domain the URL is on, as `/u/` and `/c/` are
                feed_name = feed_name + "@" + link_host(domain_for_host(server) or current_storefront())

            object = search_for_feed(feed_name, allow_fetch=bool(user_id), signed_in=user_id is not None)

            if object and feed_dict:
                return _feed_result(object, feed_dict, user_id)
            else:
                raise Exception(NOT_FOUND)

    # use hints first in query first
    # assume that queries starting with ! are for a community
    if not recursive and query.startswith('!'):
        object = search_for_community(query.lower())
        if object:
            return _community_result(object, user_id)
    # assume that queries starting with @ are for a user
    if not recursive and query.startswith('@'):
        object = search_for_user(query.lower())
        if object:
            return _user_result(object, user_id)
    # assume that queries starting with ~ are for a feed
    if not recursive and query.startswith('~'):
        object = search_for_feed(query.lower(), signed_in=user_id is not None)
        if object and feed_dict:
            return _feed_result(object, feed_dict, user_id)
    # if the instance is following the lemmy convention, a '/u/' means user and '/c/' means community
    if '/u/' in query or (('/comment/' not in query) and (  # D1190's twin
        (query.startswith('!')) or
        (('/c/' in query) and ('/p/' not in query)) or
        (('/m/' in query) and ('/t/' not in query)))):
        object = find_actor_or_create(query.lower())
        if object:
            if isinstance(object, User):
                return _user_result(object, user_id, recursive)
            elif isinstance(object, Community):
                return _community_result(object, user_id, recursive)
            elif isinstance(object, Feed):
                return _feed_result(object, feed_dict, user_id)

    # no more hints from query
    ap_json = remote_object_to_json(query, retry_delay=0)   # a request path: no sleep, no retry (D738)
    if not ap_json:
        raise Exception(NOT_FOUND)
    if not 'id' in ap_json:
        raise Exception(NOT_FOUND)
    if query != ap_json['id']:
        # query URL doesn't match original author's URL, so call this function with that URL instead
        # 'recursive' is (incorrectly) set to False to get the view, not the object
        return get_resolve_object(None, {"q": ap_json['id']}, user_id, False)

    # a user or a community
    if not 'type' in ap_json:
        raise Exception(NOT_FOUND)

    # D1191. This read `... == 'Person' or ... == 'Service' or ... == 'Group'
    # or ... == 'Feed' and 'preferredUsername' in ap_json`, and `and` binds
    # tighter than `or`, so the membership test guarded the **Feed** arm
    # alone -- while the line below reads the key for all four. An actor
    # document of any other type carrying no `preferredUsername` was
    # `KeyError: 'preferredUsername'`, measured as PROBE bk1. D1190's shape,
    # second instance in this file.
    if ((is_user_actor(ap_json) or ap_json['type'] in ('Group', 'Feed'))
            and 'preferredUsername' in ap_json):
        name = ap_json['preferredUsername'].lower()
        object = actor_json_to_model(ap_json, name, server)
        if object:
            if isinstance(object, User):
                return _user_result(object, user_id, recursive)
            elif isinstance(object, Community):
                return _community_result(object, user_id, recursive)
            elif isinstance(object, Feed):
                return _feed_result(object, feed_dict, user_id)

    # a post or a reply
    author = _own_host_author(ap_json)
    community = find_community(ap_json, author=author)  # D24 R2: a podcast's own episode names its twin community
    if not community and not ap_json.get('inReplyTo') and author:
        # D24: a top-level episode from a Castopod podcast belongs in the podcast's community, as in the inbox
        route = podcast_route_for(db.session.query(User).filter_by(ap_profile_id=author.lower()).first())
        if route is PODCAST_DROP:   # a banned podcast's episode is dropped
            raise Exception(NOT_FOUND)
        community = route
    # if community doesn't already exist, call this function recursively to create it
    if not community:
        locations = ['audience', 'cc', 'to']
        for location in locations:
            if location in ap_json:
                potential_id = ap_json[location]
                if isinstance(potential_id, str):
                    if not potential_id.startswith('https://www.w3.org') and not potential_id.endswith('/followers'):
                        potential_community = _fetch_inner(potential_id, user_id, required=False)
                        if isinstance(potential_community, Community) and \
                                not podcast_twin_named_by_other(potential_community, author):  # D24 R2
                            community = potential_community
                            break
                if isinstance(potential_id, list):
                    for c in potential_id:
                        if not c.startswith('https://www.w3.org') and not c.endswith('/followers'):
                            potential_community = _fetch_inner(c, user_id, required=False)
                            if isinstance(potential_community, Community) and \
                                    not podcast_twin_named_by_other(potential_community, author):  # D24 R2
                                community = potential_community
                                break

        if not community and 'inReplyTo' in ap_json and ap_json['inReplyTo'] is not None:
            comment_being_replied_to = None
            post_being_replied_to = Post.get_by_ap_id(ap_json['inReplyTo'])
            if post_being_replied_to:
                community = post_being_replied_to.community
            else:
                comment_being_replied_to = PostReply.get_by_ap_id(ap_json['inReplyTo'])
                if comment_being_replied_to:
                    community = comment_being_replied_to.community
            # if parent doesn't already exist, call this function recursively to create it, and use parent's community
            if not post_being_replied_to and not comment_being_replied_to:
                object = _fetch_inner(ap_json['inReplyTo'], user_id)
                if isinstance(object, (Post, PostReply)):   # not an account, community or feed, nor a view
                    community = object.community

        if not community and not ap_json.get('inReplyTo') and ap_json['type'] in NEW_CONTENT_TYPES:
            community = find_microblogging_community()   # a note from a microblogging platform, as the inbox files it

        if not community:
            raise Exception(NOT_FOUND)

    # pretend this was Announced in, so an existing function can be re-used
    announce_id = f"https://{server}/activities/announce/{gibberish(15)}"
    object = create_resolved_object(query, ap_json, server, community, announce_id, False)
    # if object can't be created due to missing a parent post or reply, call this function recursively to create it.
    if not object:
        if 'inReplyTo' in ap_json and ap_json['inReplyTo'] is not None:
            _fetch_inner(ap_json['inReplyTo'], user_id)
            object = create_resolved_object(query, ap_json, server, community, announce_id, False)

    if object:   # a hidden one is refused as one that could not be resolved
        if isinstance(object, Post):
            return _post_result(object, user_id, recursive)
        elif isinstance(object, PostReply):
            return _reply_result(object, user_id, recursive)

    # failed to resolve if here.
    raise Exception(NOT_FOUND)


def _suggestion_thread(post_id, user_id):
    """The post whose repliers a person suggestion puts first, or None. A post hidden here, one the caller may not
    see, and one in a private community they are no member of (its comments are its members') are None as one nobody
    holds is: the suggestions never tell them apart (follow-up F6)."""
    if post_id is None:
        return None
    try:
        post = a_post(post_id)
        reads_post.refuse_private_thread(post.community, user_id)
    except Exception as refused:
        if not (str(refused) == 'post not found' or str(refused).startswith('Private community - ')):
            raise
        return None
    return post if can_view(post, user_id) else None


def get_suggestion(data, auth=None):
    query = data['q']
    result = []
    try:   # a logged-out caller sees no local-only row; a token that fails to authorise is logged out, not an error
        user_id = authorise_api_user(auth) if auth else None
    except Exception as refused:
        if str(refused) != 'incorrect_login':
            raise
        user_id = None
    visible = user_id is not None
    prefix = query[1:]   # matched literally: autoescape makes LIKE's % and _ plain characters
    if query.startswith('@'):
        thread = _suggestion_thread(data.get('post_id'), user_id)
        if thread is not None:
            replies = without_hidden_here(PostReply.query.filter(PostReply.post_id == thread.id,
                                                                  PostReply.deleted.is_(False),
                                                                  visible_to_clause(PostReply, user_id)),
                                          PostReply, visible).with_entities(PostReply.user_id)
            people_from_post = without_local_only_actors(User.query.filter(User.id.in_(replies)).
                                                         filter(User.user_name.istartswith(prefix, autoescape=True)),
                                                         User, visible)

            for person in people_from_post.all():
                person_text = person.lemmy_link()
                if person_text not in result:
                    result.append(person_text)

        other_people = without_local_only_actors(User.query.filter(User.user_name.istartswith(prefix, autoescape=True)),
                                                 User, visible).order_by(desc(User.reputation)).limit(7).all()
        for other_person in other_people:
            if len(result) >= 7:
                break
            person_text = other_person.lemmy_link()
            if person_text not in result:
                result.append(person_text)
        if len(result) < 7:
            other_people = without_local_only_actors(User.query.filter(User.user_name.icontains(prefix, autoescape=True)),
                                                     User, visible).order_by(desc(User.reputation)).limit(7).all()
            for other_person in other_people:
                if len(result) >= 7:
                    break
                person_text = other_person.lemmy_link()
                if person_text not in result:
                    result.append(person_text)
    elif query.startswith('!'):
        communities = without_local_only_actors(Community.query.filter(Community.name.istartswith(prefix, autoescape=True)),
                                                Community, visible)
        for community in communities.order_by(desc(Community.active_monthly)).limit(7).all():
            result.append(community.lemmy_link()[1:])
    elif query.startswith('~'):
        feeds = without_hidden_here(Feed.query.filter(Feed.public.is_(True), Feed.name.istartswith(prefix, autoescape=True)),
                                    Feed, visible)   # a local-only domain's feeds, as its accounts (audit H1, F6)
        for feed in feeds.order_by(desc(Feed.subscriptions_count)).limit(7).all():
            result.append(feed.lemmy_link()[1:])
    return {'result': result}


def get_modlog(auth, data):
    """The modlog, a page of each category. `limit` is at most PAGE_LENGTH, as alpha's other lists take it, so no
    caller reads more than a page of each; `before` (a time and an id, a keyset from the caller's own cursor) starts
    each category after that position, newest first, for a caller that pages several categories together (Lemmy
    1.0's /api/v4/modlog). It names a position, not an entry: no entry is looked up by it, so a cursor says nothing
    of entries the reader may not see."""
    type_ = data['type_'] if 'type_' in data else "All"
    page = int(data['page']) if 'page' in data else 1
    limit = int(data['limit']) if 'limit' in data else 10
    if page < 1 or limit < 1:
        raise Exception('invalid_request')
    limit = min(limit, current_app.config['PAGE_LENGTH'])
    before = data.get('before')
    mod_person_id = int(data['mod_person_id']) if 'mod_person_id' in data else 0
    community_id = int(data['community_id']) if 'community_id' in data else 0
    other_person_id = int(data['other_person_id']) if 'other_person_id' in data else 0
    post_id = int(data['post_id']) if 'post_id' in data else 0
    comment_id = int(data['comment_id']) if 'comment_id' in data else 0

    user = authorise_api_user(auth, return_type='model') if auth else None
    # As the web modlog (RB9): every entry for an instance-wide holder of `view modlog`; for a holder on some
    # domains, those about their domains beside the public ones
    view_domains = domains_for('view modlog', user.id) if user else frozenset()
    is_admin = view_domains is None

    # Build base query with common filters shared by all categories
    base_q = ModLog.query
    if not is_admin:
        base_q = base_q.filter(or_(ModLog.public == True, modlog_domain_clause(view_domains)))
    unhidden = modlog_local_only_clause(user is not None)   # as the web modlog (spec §3.4, F6)
    if mod_person_id:
        base_q = base_q.filter(ModLog.user_id == mod_person_id)
    if community_id:
        base_q = base_q.filter(ModLog.community_id == community_id)
    if other_person_id:
        base_q = base_q.filter(ModLog.target_user_id == other_person_id)
        if not is_admin:   # R3: those entries name no target user to this reader, outside their own domains'
            base_q = base_q.filter(or_(modlog_open_clause(), modlog_domain_clause(view_domains)))
    if post_id:
        base_q = base_q.filter(ModLog.post_id == post_id)
    if comment_id:
        base_q = base_q.filter(ModLog.reply_id == comment_id)
    if unhidden is not None:
        # the entries that name something hidden, read once: the clause is large, and planning it for each of the
        # categories' eighteen queries cost about a second a call (follow-up F6, round 5)
        hidden_ids = [id_ for id_, in base_q.filter(not_(unhidden)).with_entities(ModLog.id)]
        if hidden_ids:
            base_q = base_q.filter(ModLog.id.notin_(hidden_ids))

    # Each category is (action_strings, community_id_required)
    # community_id_required: True = must have community_id, False = must not, None = don't care
    all_categories = {
        'ModRemovePost':       (['delete_post', 'restore_post'],           None),
        'ModLockPost':         (['lock_post', 'unlock_post'],              None),
        'ModFeaturePost':      (['featured_post', 'unfeatured_post'],      None),
        'ModRemoveComment':    (['delete_post_reply', 'restore_post_reply'], None),
        'ModRemoveCommunity':  (['delete_community'],                      None),
        'ModBanFromCommunity': (['ban_user', 'unban_user'],                True),
        'ModBan':              (['ban_user', 'unban_user', 'delete_user'], False),
        'ModAddCommunity':     (['add_mod', 'remove_mod'],                 True),
        'ModAdd':              (['add_mod', 'remove_mod'],                 False),
    }

    if type_ != 'All':
        if type_ not in all_categories:
            return _empty_modlog_response()
        categories_to_fetch = {type_: all_categories[type_]}
    else:
        categories_to_fetch = all_categories

    def fetch_category(actions, comm_required):
        q = base_q.filter(ModLog.action.in_(actions))
        if comm_required is True:
            q = q.filter(ModLog.community_id.isnot(None))
        elif comm_required is False:
            q = q.filter(ModLog.community_id.is_(None))
        if before is not None:
            q = q.filter(or_(ModLog.created_at < before[0], and_(ModLog.created_at == before[0], ModLog.id < before[1])))
        return q.order_by(desc(ModLog.created_at), desc(ModLog.id)).paginate(
            page=page, per_page=limit, error_out=False).items

    fetched = {
        name: fetch_category(actions, comm_required)
        for name, (actions, comm_required) in categories_to_fetch.items()
    }

    viewer_id = user.id if user else None

    def names_hidden_content(entry):
        return any(obj is not None and not is_open(obj)
                   for obj in (entry.post, entry.reply, entry.reply.post if entry.reply else None))

    def build_removed_posts(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_remove_post': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'post_id': entry.post_id,
                    'reason': entry.reason,
                    'removed': entry.action == 'delete_post',
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'post': post_view(entry.post, variant=1, user_id=viewer_id) if entry.post else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
            })
        return result

    def build_locked_posts(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_lock_post': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'post_id': entry.post_id,
                    'locked': entry.action == 'lock_post',
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'post': post_view(entry.post, variant=1, user_id=viewer_id) if entry.post else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
            })
        return result

    def build_featured_posts(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_feature_post': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'post_id': entry.post_id,
                    'featured': entry.action == 'featured_post',
                    'is_featured_community': True,
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'post': post_view(entry.post, variant=1, user_id=viewer_id) if entry.post else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
            })
        return result

    def build_removed_comments(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_remove_comment': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'comment_id': entry.reply_id,
                    'reason': entry.reason,
                    'removed': entry.action == 'delete_post_reply',
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'comment': (reply_view(entry.reply, variant=1) if can_view(entry.reply, viewer_id)
                            else reply_removal_ack_view(entry.reply)['comment']) if entry.reply else None,
                # R3: admins see who; anyone else, not for an entry about content that is not open
                'commenter': (user_view(entry.reply.user_id, variant=1)
                              if is_admin or not names_hidden_content(entry) else neutral_person())
                if entry.reply else None,
                'post': post_view(entry.reply.post_id, variant=1, user_id=viewer_id) if entry.reply else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
            })
        return result

    def build_removed_communities(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_remove_community': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'community_id': entry.community_id,
                    'reason': entry.reason,
                    'removed': True,
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
            })
        return result

    def build_banned_from_community(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_ban_from_community': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'other_person_id': entry.target_user_id,
                    'community_id': entry.community_id,
                    'reason': entry.reason,
                    'banned': entry.action == 'ban_user',
                    'when_': utc_z(entry.created_at, 'microseconds'),
                    'remove_data': entry.remove_data,
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
                'banned_person': user_view(entry.target_user, variant=1) if entry.target_user else None,
            })
        return result

    def build_banned(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_ban': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'other_person_id': entry.target_user_id,
                    'reason': entry.reason,
                    'banned': entry.action in ('ban_user', 'delete_user'),
                    'when_': utc_z(entry.created_at, 'microseconds'),
                    'remove_data': entry.remove_data,
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'banned_person': user_view(entry.target_user, variant=1) if entry.target_user else None,
            })
        return result

    def build_added_to_community(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_add_community': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'other_person_id': entry.target_user_id,
                    'community_id': entry.community_id,
                    'removed': entry.action == 'remove_mod',
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'community': community_view(entry.community, variant=1) if entry.community else None,
                'modded_person': user_view(entry.target_user, variant=1) if entry.target_user else None,
            })
        return result

    def build_added(entries):
        result = []
        for entry in entries:
            result.append({
                'mod_add': {
                    'id': entry.id,
                    'mod_person_id': entry.user_id,
                    'other_person_id': entry.target_user_id,
                    'removed': entry.action == 'remove_mod',
                    'when_': utc_z(entry.created_at, 'microseconds'),
                },
                'moderator': user_view(entry.author, variant=1) if entry.author else None,
                'modded_person': user_view(entry.target_user, variant=1) if entry.target_user else None,
            })
        return result

    return {
        'removed_posts':        build_removed_posts(fetched.get('ModRemovePost', [])),
        'locked_posts':         build_locked_posts(fetched.get('ModLockPost', [])),
        'featured_posts':       build_featured_posts(fetched.get('ModFeaturePost', [])),
        'removed_comments':     build_removed_comments(fetched.get('ModRemoveComment', [])),
        'removed_communities':  build_removed_communities(fetched.get('ModRemoveCommunity', [])),
        'banned_from_community': build_banned_from_community(fetched.get('ModBanFromCommunity', [])),
        'banned':               build_banned(fetched.get('ModBan', [])),
        'added_to_community':   build_added_to_community(fetched.get('ModAddCommunity', [])),
        'transferred_to_community': [],
        'added':                build_added(fetched.get('ModAdd', [])),
        'admin_purged_persons': [],
        'admin_purged_communities': [],
        'admin_purged_posts':   [],
        'admin_purged_comments': [],
        'hidden_communities':   [],
    }


def _empty_modlog_response():
    return {
        'removed_posts': [], 'locked_posts': [], 'featured_posts': [],
        'removed_comments': [], 'removed_communities': [], 'banned_from_community': [],
        'banned': [], 'added_to_community': [], 'transferred_to_community': [],
        'added': [], 'admin_purged_persons': [], 'admin_purged_communities': [],
        'admin_purged_posts': [], 'admin_purged_comments': [], 'hidden_communities': [],
    }
