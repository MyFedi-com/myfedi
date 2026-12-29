"""A local person's actor document, built in one place for the actor route and for the `Update` a profile change sends,
and the addresses of the owner's C2S collections it names.

Fields go out as Mastodon writes them: a link as an <a> with rel="me", text escaped. Pinned posts are the `featured`
collection. A person banned from posting shows no bio and no fields, as on their HTML profile.
"""
from __future__ import annotations

from urllib.parse import quote

from app.activitypub import featured_collections
from app.activitypub.signature import default_context
from app.federation_urls import owner_domain
from app.storefront import domain_authority, domain_base_url
from app.utils import ap_datetime
from app.profiles import field_html


TIMELINE_TERMS = {'followingTimeline': 'following', 'localTimeline': 'local', 'federatedTimeline': 'federated',
                  'communitiesTimeline': 'communities'}
TUBE_TERMS = {'tubeTrending': 'trending', 'tubeRecent': 'recent', 'tubeSubscriptions': 'subscriptions',
              'tubeLocal': 'local'}


def c2s_terms(user) -> dict:
    """The JSON-LD terms of the owner's C2S reads. ActivityStreams has none of them and no extension is settled
    (FEP-34ec is disputed), so they live in a namespace under the account's own domain."""
    base = domain_base_url(owner_domain(user))
    return {'c2s': f'{base}/ns#', 'notifications': {'@id': 'c2s:notifications', '@type': '@id'},
            'unread': {'@id': 'c2s:unread', '@type': 'xsd:boolean'},
            'communities': {'@id': 'c2s:communities', '@type': '@id'},
            'communityDirectory': {'@id': 'c2s:communityDirectory', '@type': '@id'},
            'posts': {'@id': 'c2s:posts', '@type': '@id'},
            'joined': {'@id': 'c2s:joined', '@type': 'xsd:boolean'},
            'comments': {'@id': 'c2s:comments', '@type': '@id'},
            'notification': {'@id': 'c2s:notification', '@type': '@id'},
            'notificationKind': {'@id': 'c2s:notificationKind'},
            'person': {'@id': 'c2s:person', '@type': '@id'},
            'conversations': {'@id': 'c2s:conversations', '@type': '@id'},
            'participants': {'@id': 'c2s:participants'},
            'latest': {'@id': 'c2s:latest'},
            'request': {'@id': 'c2s:request', '@type': 'xsd:boolean'},
            'message': {'@id': 'c2s:message', '@type': '@id'},
            # FEP-c648's own term
            'blocked': {'@id': 'https://purl.archive.org/socialweb/blocked#blocked', '@type': '@id'},
            **{term: {'@id': f'c2s:{term}', '@type': '@id'} for term in (*TIMELINE_TERMS, *TUBE_TERMS)},
            'bookmarks': {'@id': 'c2s:bookmarks', '@type': '@id'},
            'search': {'@id': 'c2s:search', '@type': '@id'},
            'sorts': {'@id': 'c2s:sorts'},
            'defaultSort': {'@id': 'c2s:defaultSort'},
            'tagPosts': {'@id': 'c2s:tagPosts', '@type': '@id'},
            'highlight': {'@id': 'c2s:highlight', '@type': '@id'},
            **{term: {'@id': f'c2s:{term}', '@type': 'xsd:boolean'} for term in READER_STATE_TERMS},
            **{term: {'@id': f'c2s:{term}', '@type': '@id'} for term in MUTES_TERMS},
            'Filter': 'c2s:Filter', 'keywords': {'@id': 'c2s:keywords'}, 'places': {'@id': 'c2s:places'},
            'action': {'@id': 'c2s:action'}, 'filtered': {'@id': 'c2s:filtered'},
            'votable': {'@id': 'c2s:votable', '@type': 'xsd:boolean'},
            'localOnly': {'@id': 'c2s:localOnly', '@type': 'xsd:boolean'}, 'voted': {'@id': 'c2s:voted'},
            'feeds': {'@id': 'c2s:feeds', '@type': '@id'}, 'feedDirectory': {'@id': 'c2s:feedDirectory', '@type': '@id'},
            'topics': {'@id': 'c2s:topics', '@type': '@id'}, 'Feed': 'c2s:Feed', 'children': {'@id': 'c2s:children'},
            **{term: {'@id': f'c2s:{term}', '@type': 'xsd:boolean'} for term in ('subscribed', 'owned', 'public', 'nsfl')},
            'moderation': {'@id': 'c2s:moderation'}, 'reportKind': {'@id': 'c2s:reportKind'},
            **{term: {'@id': f'c2s:{term}', '@type': '@id'} for term in ('reports', 'bans', 'reviewQueue')},
            **{term: {'@id': f'c2s:{term}', '@type': 'xsd:boolean'}
               for term in ('removePosts', 'removeComments', 'alsoResolveOthers')},
            'settings': {'@id': 'c2s:settings', '@type': '@id'}, 'Settings': 'c2s:Settings',
            'reactionEmoji': {'@id': 'c2s:reactionEmoji', '@type': '@id'},
            **{term: {'@id': f'c2s:{term}'} for term in REACTION_TERMS},
            **{term: {'@id': f'c2s:{term}'} for term in SETTINGS_TERMS},
            **{term: {'@id': f'c2s:{term}', '@type': '@id'} for term in COMMUNITY_LINK_TERMS},
            'CommunityForm': 'c2s:CommunityForm',
            **{term: {'@id': f'c2s:{term}', '@type': 'xsd:boolean'} for term in COMMUNITY_BOOLEAN_TERMS},
            # Lemmy's own term, which the Group it federates carries
            'postingRestrictedToMods': {'@id': 'https://join-lemmy.org/ns#postingRestrictedToMods',
                                        '@type': 'xsd:boolean'},
            **{term: {'@id': f'c2s:{term}'} for term in COMMUNITY_TERMS}}


MUTES_TERMS = {'blockedCommunities': 'blocked/communities', 'blockedServers': 'blocked/servers',
               'blockedWebsites': 'blocked/websites', 'muted': 'muted', 'filters': 'filters'}


def mutes_url(user, term: str) -> str:
    """One of the owner's lists of blocks, mutes or filters."""
    return f'{user.public_url()}/{MUTES_TERMS[term]}'


READER_STATE_TERMS = ('downvotable', 'downvoted', 'boostable', 'boosted', 'saved')


def proxy_url(user) -> str:
    """The owner's `proxyUrl`."""
    return f'{user.public_url()}/proxy'


def tag_posts_url(user) -> str:
    """The owner's read of a tag's posts, named by `?name=`."""
    return f'{user.public_url()}/tag'


def search_url(user) -> str:
    """The owner's search."""
    return f'{user.public_url()}/search'


def bookmarks_url(user) -> str:
    """The owner's saves, which an Add or Remove names as `target`."""
    return f'{user.public_url()}/bookmarks'


def notifications_url(user) -> str:
    """The owner's notifications."""
    return f'{user.public_url()}/notifications'


def notification_url(user, notification_id: int) -> str:
    """One notification row's address, the read position a Read names."""
    return f'{notifications_url(user)}#{notification_id}'


# The settings document's own terms (C2S stage 32), the fields app.activitypub.c2s_settings reads and changes that the
# context names nowhere else: defaultSort, indexable and manuallyApprovesFollowers already mean the same there
SETTINGS_TERMS = ('nsfwPosts', 'nsflPosts', 'botPosts', 'reposterPosts', 'aiGeneratedPosts', 'hideLowQuality',
                  'communityKeywordFilter',
                  'hideReadPosts', 'followedTagsInHome', 'defaultCommentSort', 'defaultFilter',
                  'replyCollapseThreshold', 'replyHideThreshold', 'searchable', 'profileInSearch',
                  'federateVotes', 'acceptPrivateMessages', 'showJoinedCommunities',
                  'profileCommunityPosts', 'profileComments', 'profileFollowers', 'microblogPrivacy', 'emailUnread',
                  'newsletter', 'contentLanguages', 'languages', 'accountPages', 'notice')


# A read item's reaction terms and the picker's (C2S stage 33), from app.activitypub.c2s_reactions
REACTION_TERMS = ('reactions', 'reactable', 'reacted', 'emoji', 'count', 'popular', 'favourites', 'results',
                  'favouritesPage')


# Running a community (C2S stage 34), from app.activitypub.c2s_communities: the addresses, the booleans and the rest
COMMUNITY_LINK_TERMS = ('communityForm', 'communitySettings', 'moderatorList', 'owners')
COMMUNITY_BOOLEAN_TERMS = ('mayCreate', 'nsfwAllowed', 'nsflAllowed', 'isOwner', 'private', 'questionAnswer',
                           'newModsWanted', 'textForModeratorsOnly', 'publicize', 'publicizeDefault')
COMMUNITY_TERMS = ('management', 'postingWarning', 'joiningProcess', 'joiningProcesses', 'nameMax', 'addressMax',
                   'descriptionMax', 'postingWarningMax', 'flairMax')


def community_form_url(user) -> str:
    """The owner's read of what making a community takes (C2S stage 34, R1). Every actor names it, as naming it tells
    nothing; the read refuses everyone but the owner."""
    return f'{user.public_url()}/communities/form'


def settings_url(user) -> str:
    """The owner's settings document (C2S stage 32). Every actor names it, as naming it tells nothing; the read refuses
    everyone but the owner."""
    return f'{user.public_url()}/settings'


def reaction_emoji_url(user) -> str:
    """The owner's reaction picker (C2S stage 33, E4). Every actor names it, as naming it tells nothing; the read
    refuses everyone but the owner."""
    return f'{user.public_url()}/emoji'


def review_url(user) -> str:
    """The owner's review queue, the held posts they may approve (C2S stage 31). Every actor names it, as naming it
    only for those who may approve would tell everyone who they are; the read refuses everyone else."""
    return f'{user.public_url()}/review'


def communities_url(user) -> str:
    """The communities the owner joined."""
    return f'{user.public_url()}/communities'


def directory_url(user) -> str:
    """The communities this server knows, for the owner."""
    return f'{user.public_url()}/communities/all'


def feeds_url(user) -> str:
    """The feeds the owner made or subscribed to."""
    return f'{user.public_url()}/feeds/own'


def feed_directory_url(user) -> str:
    """The feeds this server lists, for the owner."""
    return f'{user.public_url()}/feeds/all'


def feed_posts_url(user, feed) -> str:
    """A feed's posts as the owner is shown them."""
    return f'{user.public_url()}/feeds/{feed.id}'


def topics_url(user) -> str:
    """The topic tree."""
    return f'{user.public_url()}/topics'


def topic_posts_url(user, topic) -> str:
    """A topic's posts as the owner is shown them."""
    return f'{user.public_url()}/topics/{topic.id}'


def community_posts_url(user, community) -> str:
    """A community's posts as the owner is shown them."""
    return f'{user.public_url()}/communities/{community.id}'


def person_url(user) -> str:
    """The owner's read of a person, named by `?id=`."""
    return f'{user.public_url()}/person'


def person_posts_url(user, person) -> str:
    """`person`'s posts as the owner is shown them."""
    return f'{person_url(user)}/posts?id={quote(person.public_url(), safe="")}'


def person_comments_url(user, person) -> str:
    """`person`'s comments as the owner is shown them."""
    return f'{person_url(user)}/comments?id={quote(person.public_url(), safe="")}'


def comments_url(user, post) -> str:
    """A post's comments as the owner is shown them."""
    return f'{user.public_url()}/posts/{post.id}/comments'


def conversations_url(user) -> str:
    """The owner's direct message conversations."""
    return f'{user.public_url()}/conversations'


def conversation_url(user, conversation_id: int) -> str:
    """One conversation's messages."""
    return f'{conversations_url(user)}/{conversation_id}'


def blocked_url(user) -> str:
    """The people the owner blocks."""
    return f'{user.public_url()}/blocked'


def timeline_url(user, name: str) -> str:
    """One of the owner's timelines."""
    return f'{user.public_url()}/timelines/{name}'


def tube_url(user, name: str) -> str:
    """One of Tube's lists, for the owner."""
    return f'{user.public_url()}/tube/{name}'


def image_object(url: str, base: str) -> dict:
    """An Image with its absolute url (`url` may be a path on `base`)."""
    return {'type': 'Image', 'url': url if url.startswith('http') else f'{base}{url}'}


def person_document(user) -> dict:
    """The actor document of local `user`, for app.activitypub.entitlement.actor_document to serve or for an `Update`.
    Every address in it is on the account's own domain, never another hosted one's."""
    home = owner_domain(user)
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
             'endpoints': {'sharedInbox': f'{base}/inbox', 'oauthAuthorizationEndpoint': f'{base}/oauth/authorize',
                           'oauthTokenEndpoint': f'{base}/oauth/token',
                           'uploadMedia': f'{user.public_url()}/media',
                           'proxyUrl': proxy_url(user)},
             'published': ap_datetime(user.created),
             'attributionDomains': [domain_authority(home)]}
    actor['@context'].append(featured_collections.FEATURED_CONTEXT_TERMS)
    actor['@context'].append(c2s_terms(user))
    # Also in ActivityStreams' `streams` below, the supplementary collections a client without these terms can still
    # find
    actor['notifications'] = notifications_url(user)
    actor['communities'] = communities_url(user)
    actor['communityDirectory'] = directory_url(user)
    actor['conversations'] = conversations_url(user)
    actor['blocked'] = blocked_url(user)
    actor['person'] = person_url(user)
    actor['bookmarks'] = bookmarks_url(user)
    actor['search'] = search_url(user)
    actor['tagPosts'] = tag_posts_url(user)
    actor.update({term: mutes_url(user, term) for term in MUTES_TERMS})
    actor.update({term: timeline_url(user, name) for term, name in TIMELINE_TERMS.items()})
    actor.update({term: tube_url(user, name) for term, name in TUBE_TERMS.items()})
    actor['feeds'] = feeds_url(user)
    actor['feedDirectory'] = feed_directory_url(user)
    actor['topics'] = topics_url(user)
    actor['reviewQueue'] = review_url(user)
    actor['settings'] = settings_url(user)
    actor['reactionEmoji'] = reaction_emoji_url(user)
    actor['communityForm'] = community_form_url(user)
    actor['streams'] = [notifications_url(user), communities_url(user), directory_url(user), conversations_url(user),
                        feeds_url(user), feed_directory_url(user), topics_url(user)]
    if user.also_known_as:
        # Mastodon moves an account only to one that names it here (a back-reference)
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
