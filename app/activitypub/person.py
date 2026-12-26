"""A local person's actor document (modern UI plan P4 task 2; spec §6, MU19), built in one place for the actor route
and for the `Update` a profile change sends, so the two can never disagree.

Fields go out as Mastodon writes them: a link as an <a> with rel="me", text escaped. Pinned posts are the `featured`
collection; featured hashtags and accounts (ruling R7) are `featuredTags` and `endorsements`, as Mastodon names them
(app.activitypub.featured_collections). A person banned from posting shows no bio and no fields, as on their HTML
profile."""
from __future__ import annotations

from urllib.parse import quote

from app.activitypub import featured_collections
from app.activitypub.signature import default_context
from app.federation_urls import owner_domain
from app.storefront import domain_authority, domain_base_url
from app.utils import ap_datetime
from app.profiles import field_html


# The owner's lists as the website sorts them, each actor property and its name in the address (spec
# 2026-12-21-c2s-timelines-read-design T1)
TIMELINE_TERMS = {'followingTimeline': 'following', 'localTimeline': 'local', 'federatedTimeline': 'federated',
                  'communitiesTimeline': 'communities'}
TUBE_TERMS = {'tubeTrending': 'trending', 'tubeRecent': 'recent', 'tubeSubscriptions': 'subscriptions',
              'tubeLocal': 'local'}


def c2s_terms(user) -> dict:
    """The JSON-LD terms of the owner's C2S reads: `notifications`, the actor's link to that collection, and `unread`,
    on an item not yet read (spec 2026-12-19-c2s-notifications-read-design N1, N4); `communities`,
    `communityDirectory`, `posts` and `joined` (spec 2026-12-20-c2s-communities-read-design K1, K2); `comments` (spec
    2026-12-20-c2s-comments-read-design C1); `notification`, an item's read position (spec
    2026-12-20-c2s-notifications-read-state-design R1). ActivityStreams
    has none of them and no extension is settled (FEP-34ec is disputed and unimplemented), so they live in a
    namespace under the account's own domain, which needs no registry; a client reads the compacted names."""
    base = domain_base_url(owner_domain(user))
    return {'c2s': f'{base}/ns#', 'notifications': {'@id': 'c2s:notifications', '@type': '@id'},
            'unread': {'@id': 'c2s:unread', '@type': 'xsd:boolean'},
            # the owner's community reads (spec 2026-12-20-c2s-communities-read-design K1, K2)
            'communities': {'@id': 'c2s:communities', '@type': '@id'},
            'communityDirectory': {'@id': 'c2s:communityDirectory', '@type': '@id'},
            'posts': {'@id': 'c2s:posts', '@type': '@id'},
            'joined': {'@id': 'c2s:joined', '@type': 'xsd:boolean'},
            # a post's comments as the owner is shown them (spec 2026-12-20-c2s-comments-read-design C1)
            'comments': {'@id': 'c2s:comments', '@type': '@id'},
            # the notification row an item shows, what a Read names (spec 2026-12-20-c2s-notifications-read-state-design R1)
            'notification': {'@id': 'c2s:notification', '@type': '@id'},
            # each notification's kind, as the website's page lists it (spec 2026-12-24-c2s-notification-kinds-design W1)
            'notificationKind': {'@id': 'c2s:notificationKind'},
            # the owner's read of a person (spec 2026-12-23-c2s-profiles-design P1)
            'person': {'@id': 'c2s:person', '@type': '@id'},
            # the owner's direct messages (spec 2026-12-20-c2s-messages-design M1, M3, M5)
            'conversations': {'@id': 'c2s:conversations', '@type': '@id'},
            'participants': {'@id': 'c2s:participants'},
            'latest': {'@id': 'c2s:latest'},
            'request': {'@id': 'c2s:request', '@type': 'xsd:boolean'},
            'message': {'@id': 'c2s:message', '@type': '@id'},
            # the people the owner blocks, under FEP-c648's own term (spec 2026-12-20-c2s-block-report-design B1)
            'blocked': {'@id': 'https://purl.archive.org/socialweb/blocked#blocked', '@type': '@id'},
            # the website's timelines and Tube's lists (spec 2026-12-21-c2s-timelines-read-design T1)
            **{term: {'@id': f'c2s:{term}', '@type': '@id'} for term in (*TIMELINE_TERMS, *TUBE_TERMS)},
            # the owner's saves, and what the owner may do with an item and has done (spec
            # 2026-12-24-c2s-votes-boosts-saves-design S2, V1, B3, S1)
            'bookmarks': {'@id': 'c2s:bookmarks', '@type': '@id'},
            # the owner's search, and the sorts a read takes (spec 2026-12-24-c2s-sort-search-design R3, R4)
            'search': {'@id': 'c2s:search', '@type': '@id'},
            'sorts': {'@id': 'c2s:sorts'},
            'defaultSort': {'@id': 'c2s:defaultSort'},
            # a tag's posts, and the comment an address named (spec 2026-12-25-c2s-links-design L2, L5)
            'tagPosts': {'@id': 'c2s:tagPosts', '@type': '@id'},
            'highlight': {'@id': 'c2s:highlight', '@type': '@id'},
            **{term: {'@id': f'c2s:{term}', '@type': 'xsd:boolean'} for term in READER_STATE_TERMS},
            # the owner's blocks of communities, servers and websites, mutes and keyword filters, and the filter an
            # item is marked by (spec 2026-12-26-c2s-mutes-filters-design F1, F6, F8)
            **{term: {'@id': f'c2s:{term}', '@type': '@id'} for term in MUTES_TERMS},
            'Filter': 'c2s:Filter', 'keywords': {'@id': 'c2s:keywords'}, 'places': {'@id': 'c2s:places'},
            'action': {'@id': 'c2s:action'}, 'filtered': {'@id': 'c2s:filtered'},
            # the owner's state on a poll they read (spec 2026-12-26-c2s-polls-design Q1)
            'votable': {'@id': 'c2s:votable', '@type': 'xsd:boolean'},
            'localOnly': {'@id': 'c2s:localOnly', '@type': 'xsd:boolean'}, 'voted': {'@id': 'c2s:voted'},
            # the owner's feeds and topics (spec 2026-12-26-c2s-feeds-topics-design G1, G2, G5)
            'feeds': {'@id': 'c2s:feeds', '@type': '@id'}, 'feedDirectory': {'@id': 'c2s:feedDirectory', '@type': '@id'},
            'topics': {'@id': 'c2s:topics', '@type': '@id'}, 'Feed': 'c2s:Feed', 'children': {'@id': 'c2s:children'},
            **{term: {'@id': f'c2s:{term}', '@type': 'xsd:boolean'} for term in ('subscribed', 'owned', 'public', 'nsfl')}}


# F1: the actor's names for the owner's lists of blocks, mutes and filters, and the path of each under the actor
MUTES_TERMS = {'blockedCommunities': 'blocked/communities', 'blockedServers': 'blocked/servers',
               'blockedWebsites': 'blocked/websites', 'muted': 'muted', 'filters': 'filters'}


def mutes_url(user, term: str) -> str:
    """One of the owner's lists of blocks, mutes or filters (F1, F2, F6)."""
    return f'{user.public_url()}/{MUTES_TERMS[term]}'


READER_STATE_TERMS = ('downvotable', 'downvoted', 'boostable', 'boosted', 'saved')


def proxy_url(user) -> str:
    """The owner's `proxyUrl` (spec 2026-12-25-c2s-links-design L1)."""
    return f'{user.public_url()}/proxy'


def tag_posts_url(user) -> str:
    """The owner's read of a tag's posts, named by `?name=` (L5)."""
    return f'{user.public_url()}/tag'


def search_url(user) -> str:
    """The owner's search (spec 2026-12-24-c2s-sort-search-design R3)."""
    return f'{user.public_url()}/search'


def bookmarks_url(user) -> str:
    """The owner's saves (spec 2026-12-24-c2s-votes-boosts-saves-design S2), which an Add or Remove names as `target`."""
    return f'{user.public_url()}/bookmarks'


def notifications_url(user) -> str:
    return f'{user.public_url()}/notifications'


def notification_url(user, notification_id: int) -> str:
    """One notification row's address, the read position a Read names (spec
    2026-12-20-c2s-notifications-read-state-design R1)."""
    return f'{notifications_url(user)}#{notification_id}'


def communities_url(user) -> str:
    """The communities the owner joined (K1, K3)."""
    return f'{user.public_url()}/communities'


def directory_url(user) -> str:
    """The communities this server knows, for the owner (K1, K4)."""
    return f'{user.public_url()}/communities/all'


def feeds_url(user) -> str:
    """The feeds the owner made or subscribed to (spec 2026-12-26-c2s-feeds-topics-design G1, G3)."""
    return f'{user.public_url()}/feeds/own'


def feed_directory_url(user) -> str:
    """The feeds this server lists, for the owner (G1, G3)."""
    return f'{user.public_url()}/feeds/all'


def feed_posts_url(user, feed) -> str:
    """A feed's posts as the owner is shown them (G2, G4)."""
    return f'{user.public_url()}/feeds/{feed.id}'


def topics_url(user) -> str:
    """The topic tree (G1, G5)."""
    return f'{user.public_url()}/topics'


def topic_posts_url(user, topic) -> str:
    """A topic's posts as the owner is shown them (G5, G6)."""
    return f'{user.public_url()}/topics/{topic.id}'


def community_posts_url(user, community) -> str:
    """A community's posts as the owner is shown them (K2, K5)."""
    return f'{user.public_url()}/communities/{community.id}'


def person_url(user) -> str:
    """The owner's read of a person, named by `?id=` (spec 2026-12-23-c2s-profiles-design P1, P2)."""
    return f'{user.public_url()}/person'


def person_posts_url(user, person) -> str:
    """`person`'s posts as the owner is shown them (P3)."""
    return f'{person_url(user)}/posts?id={quote(person.public_url(), safe="")}'


def person_comments_url(user, person) -> str:
    """`person`'s comments as the owner is shown them (P4)."""
    return f'{person_url(user)}/comments?id={quote(person.public_url(), safe="")}'


def comments_url(user, post) -> str:
    """A post's comments as the owner is shown them (spec 2026-12-20-c2s-comments-read-design C1, C2)."""
    return f'{user.public_url()}/posts/{post.id}/comments'


def conversations_url(user) -> str:
    """The owner's direct message conversations (spec 2026-12-20-c2s-messages-design M1, M2)."""
    return f'{user.public_url()}/conversations'


def conversation_url(user, conversation_id: int) -> str:
    """One conversation's messages (M3, M4)."""
    return f'{conversations_url(user)}/{conversation_id}'


def blocked_url(user) -> str:
    """The people the owner blocks (spec 2026-12-20-c2s-block-report-design B1, B2)."""
    return f'{user.public_url()}/blocked'


def timeline_url(user, name: str) -> str:
    """One of the owner's timelines (spec 2026-12-21-c2s-timelines-read-design T1)."""
    return f'{user.public_url()}/timelines/{name}'


def tube_url(user, name: str) -> str:
    """One of Tube's lists, for the owner (T1)."""
    return f'{user.public_url()}/tube/{name}'


def image_object(url: str, base: str) -> dict:
    """An Image with its absolute url (`url` may be a path on `base`)."""
    return {'type': 'Image', 'url': url if url.startswith('http') else f'{base}{url}'}


def person_document(user) -> dict:
    home = owner_domain(user)   # a sister domain's account names none of the primary domain's URLs
    base = domain_base_url(home)
    actor = {'@context': default_context(),
             'type': 'Person' if not user.bot else 'Service',
             'id': user.public_url(),
             'preferredUsername': user.user_name,
             'name': user.title if user.title else user.user_name,
             'inbox': f'{user.public_url()}/inbox',
             'outbox': f'{user.public_url()}/outbox',
             'followers': user.followers_url(),
             'following': f'{user.public_url()}/following',
             'liked': f'{user.public_url()}/liked',
             'featured': f'{user.public_url()}/featured',
             'featuredTags': featured_collections.collection_url(user, featured_collections.TAGS_COLLECTION),
             'endorsements': featured_collections.collection_url(user, featured_collections.ENDORSEMENTS_COLLECTION),
             'discoverable': user.searchable,
             'indexable': user.indexable,
             'acceptPrivateMessages': user.accept_private_messages,
             'manuallyApprovesFollowers': False if not user.ap_manually_approves_followers else user.ap_manually_approves_followers,
             'reposter': user.reposter,
             'publicKey': {'id': f'{user.public_url()}#main-key', 'owner': user.public_url(),
                           'publicKeyPem': user.public_key},
             # the C2S API (spec 2026-12-18-c2s-api-design §1): the OAuth server of the domain whose tokens work here
             'endpoints': {'sharedInbox': f'{base}/inbox', 'oauthAuthorizationEndpoint': f'{base}/oauth/authorize',
                           'oauthTokenEndpoint': f'{base}/oauth/token',
                           # where the owner's client uploads a picture (spec 2026-12-23-c2s-media-upload-design U1)
                           'uploadMedia': f'{user.public_url()}/media',
                           # where the owner's client opens what an address names (spec 2026-12-25-c2s-links-design L1)
                           'proxyUrl': proxy_url(user)},
             'published': ap_datetime(user.created),
             'attributionDomains': [domain_authority(home)]}
    actor['@context'].append(featured_collections.FEATURED_CONTEXT_TERMS)
    actor['@context'].append(c2s_terms(user))
    # N1: the owner's notifications, under its own term and in ActivityStreams' `streams`, the supplementary
    # collections a client without the term can still find
    actor['notifications'] = notifications_url(user)
    # K1: the owner's community reads, likewise
    actor['communities'] = communities_url(user)
    actor['communityDirectory'] = directory_url(user)
    actor['conversations'] = conversations_url(user)   # M1: their direct messages, likewise
    actor['blocked'] = blocked_url(user)   # B1: the people they block (FEP-c648)
    actor['person'] = person_url(user)   # P1: a person as the owner is shown them
    actor['bookmarks'] = bookmarks_url(user)   # S2: the owner's saves
    actor['search'] = search_url(user)   # R3: the owner's search
    actor['tagPosts'] = tag_posts_url(user)   # L5: a tag's posts
    actor.update({term: mutes_url(user, term) for term in MUTES_TERMS})   # F1: blocks, mutes and filters
    actor.update({term: timeline_url(user, name) for term, name in TIMELINE_TERMS.items()})   # T1
    actor.update({term: tube_url(user, name) for term, name in TUBE_TERMS.items()})
    actor['feeds'] = feeds_url(user)   # G1: the owner's feeds and topics
    actor['feedDirectory'] = feed_directory_url(user)
    actor['topics'] = topics_url(user)
    actor['streams'] = [notifications_url(user), communities_url(user), directory_url(user), conversations_url(user),
                        feeds_url(user), feed_directory_url(user), topics_url(user)]
    if user.also_known_as:
        # Account migration: Mastodon moves an account only to one that names it here (a back-reference)
        actor['alsoKnownAs'] = list(user.also_known_as)
        actor['@context'].append({'alsoKnownAs': {'@id': 'as:alsoKnownAs', '@type': '@id'}})
    if user.avatar_id is not None:
        actor['icon'] = image_object(user.avatar_image(), base)
    if user.cover_id is not None:
        actor['image'] = image_object(user.cover_image(), base)
    silenced = user.is_local() and user.ban_posts
    if user.about_html and not silenced:
        actor['summary'] = user.about_html
        actor['source'] = {'content': user.about, 'mediaType': 'text/markdown'}
    if user.matrix_user_id:
        actor['matrixUserId'] = user.matrix_user_id
    fields = [] if silenced else list(user.extra_fields)
    if fields:
        actor['attachment'] = [{'type': 'PropertyValue', 'name': field.label, 'value': str(field_html(field.text))}
                               for field in fields]
    return actor
