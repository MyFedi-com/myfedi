"""Mastodon's entities, built from PieFed's rows (spec 2026-11-07-mastodon-client-api-design §3.2). The fields every
app decodes are always there; Tusky's decoder, the strictest, fails a whole page on one that is missing (plan W1.0)."""
import re

from flask import has_request_context, request

from app.models import User
import app.profile_privacy as profile_privacy
from app.reads.users import listable_counts
from app.storefront import current_storefront, domain_base_url
from app.profiles import field_html
from app.utils import get_emoji_replacements, instance_emoji
from app.emoji_html import emoji_as_text

_SHORTCODE_RE = re.compile(r':[A-Za-z0-9_+-]{1,48}:')
BLANK_IMAGE = '/static/images/1px.gif'   # what an account without an avatar or header shows: nothing, not our logo


def absolute(url: str | None, fallback: str = BLANK_IMAGE) -> str:
    """`url` as an absolute URL on this domain when it is a path of ours, `fallback`'s when there is none."""
    url = url or fallback
    return domain_base_url(current_storefront()) + url if url.startswith('/') else url


def timestamp(moment) -> str:
    """RFC 3339 in UTC with its zone, as every app parses it (Tusky refuses one without)."""
    return moment.strftime('%Y-%m-%dT%H:%M:%S.000Z')


def acct(user: User) -> str:
    """The name an app shows and looks up: bare for an account of the domain asked, name@host for any other."""
    if user.is_local() and user.home_domain() == current_storefront():
        return user.user_name
    return user.lemmy_link()


def _source_fields(user: User) -> list[dict]:
    """The fields as their owner wrote them, for an app's edit form."""
    return [{'name': field.label, 'value': field.text,
             'verified_at': timestamp(field.verified_at) if field.verified_at else None} for field in user.extra_fields]


def _fields(user: User) -> list[dict]:
    """Mastodon's fields: the value as HTML (a link as Mastodon writes one), and when this site verified its link
    (modern UI P4); a remote person's are verified by this site too (P8), never on their server's word."""
    return [{'name': field.label, 'value': str(field_html(field.text)),
             'verified_at': timestamp(field.verified_at) if field.verified_at else None}
            for field in user.extra_fields]


def custom_emojis(texts: list[str], author: User) -> list[dict]:
    """Mastodon's CustomEmoji for each `:shortcode:` in `texts` that `author`'s content is drawn with: a remote
    author's instance's emoji, or every one we know for a local author (allowlist_html's rule; spec
    2026-12-10-mastodon-custom-emoji). In order of first use, once each."""
    known = instance_emoji(author.instance_id) if not author.is_local() and author.instance_id \
        else get_emoji_replacements()
    found = {}
    for text in texts:
        for token in _SHORTCODE_RE.findall(text or ''):
            url = known.get(token.lower())
            if url and token.lower() not in found:
                url = absolute(url)
                found[token.lower()] = {'shortcode': token.strip(':'), 'url': url, 'static_url': url,
                                        'visible_in_picker': False, 'category': None}
    return list(found.values())


def account(user: User, viewer_id: int | None, with_source: bool = False, counts: tuple | None = None) -> dict:
    """Mastodon's Account for `user`, as the viewer `viewer_id` (None: nobody signed in) is told it; with
    `with_source`, the CredentialAccount the person gets of themselves. `counts` is the (posts, comments) the viewer
    could list of theirs, when a page of statuses has counted every author's at once (`listable_counts`)."""
    posts, comments = counts if counts is not None else listable_counts([user], viewer_id)[user.id]
    avatar, header = absolute(user.avatar_image()), absolute(user.cover_image())
    entity = {
        'id': str(user.id), 'username': user.user_name, 'acct': acct(user), 'display_name': user.display_name(),
        'locked': bool(user.ap_manually_approves_followers), 'bot': bool(user.bot or user.bot_override),
        'discoverable': bool(user.searchable), 'indexable': bool(user.indexable), 'group': False,
        'created_at': timestamp(user.created), 'note': emoji_as_text(user.about_html or ''), 'url': user.public_url(),
        'uri': user.profile_id(), 'avatar': avatar, 'avatar_static': avatar, 'header': header,
        'header_static': header,
        'followers_count': profile_privacy.follower_count_shown(user, viewer_id, user.num_followers or 0),
        'following_count': user.num_following or 0, 'statuses_count': (posts or 0) + (comments or 0),
        'last_status_at': None, 'noindex': not user.indexable,
        # unless the person lists their followers (spec 2026-11-26-profile-privacy)
        'hide_collections': profile_privacy.followers_of(user) != profile_privacy.FOLLOWERS_LIST,
        'roles': [], 'fields': _fields(user),
    }
    entity['emojis'] = custom_emojis([entity['display_name'], entity['note']], user)
    if with_source:
        entity['source'] = {'privacy': 'public', 'sensitive': False, 'language': None, 'note': user.about or '',
                            'fields': _source_fields(user), 'follow_requests_count': 0,
                            'hide_collections': entity['hide_collections'], 'discoverable': bool(user.searchable),
                            'indexable': bool(user.indexable)}
    if has_request_context() and request.args.get('_pe') == '1':
        # Pixelfed's extended account: its app badges one "Remote" unless it is `local`
        local = user.is_local()
        fetched = user.ap_fetched_at if not local else None
        entity.update({'local': local, 'last_fetched_at': timestamp(fetched) if fetched else None})
    return entity
