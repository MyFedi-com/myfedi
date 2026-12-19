"""A local person's actor document (modern UI plan P4 task 2; spec §6, MU19), built in one place for the actor route
and for the `Update` a profile change sends, so the two can never disagree.

Fields go out as Mastodon writes them: a link as an <a> with rel="me", text escaped. Pinned posts are the `featured`
collection; featured hashtags and accounts (ruling R7) are `featuredTags` and `endorsements`, as Mastodon names them
(app.activitypub.featured_collections). A person banned from posting shows no bio and no fields, as on their HTML
profile."""
from __future__ import annotations

from app.activitypub import featured_collections
from app.activitypub.signature import default_context
from app.federation_urls import owner_domain
from app.storefront import domain_authority, domain_base_url
from app.utils import ap_datetime
from app.profiles import field_html


def c2s_terms(user) -> dict:
    """The JSON-LD terms of the owner's notifications collection (spec 2026-12-19-c2s-notifications-read-design N1,
    N4): `notifications`, the actor's link to it, and `unread`, on an item not yet read. ActivityStreams has neither
    and no extension is settled (FEP-34ec is disputed and unimplemented), so they live in a namespace under the
    account's own domain, which needs no registry; a client reads the compacted names."""
    base = domain_base_url(owner_domain(user))
    return {'c2s': f'{base}/ns#', 'notifications': {'@id': 'c2s:notifications', '@type': '@id'},
            'unread': {'@id': 'c2s:unread', '@type': 'xsd:boolean'}}


def notifications_url(user) -> str:
    return f'{user.public_url()}/notifications'


def _image(url: str, base: str) -> dict:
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
                           'oauthTokenEndpoint': f'{base}/oauth/token'},
             'published': ap_datetime(user.created),
             'attributionDomains': [domain_authority(home)]}
    actor['@context'].append(featured_collections.FEATURED_CONTEXT_TERMS)
    actor['@context'].append(c2s_terms(user))
    # N1: the owner's notifications, under its own term and in ActivityStreams' `streams`, the supplementary
    # collections a client without the term can still find
    actor['notifications'] = notifications_url(user)
    actor['streams'] = [notifications_url(user)]
    if user.also_known_as:
        # Account migration: Mastodon moves an account only to one that names it here (a back-reference)
        actor['alsoKnownAs'] = list(user.also_known_as)
        actor['@context'].append({'alsoKnownAs': {'@id': 'as:alsoKnownAs', '@type': '@id'}})
    if user.avatar_id is not None:
        actor['icon'] = _image(user.avatar_image(), base)
    if user.cover_id is not None:
        actor['image'] = _image(user.cover_image(), base)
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
