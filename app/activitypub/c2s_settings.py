"""The owner's account settings over C2S (stage 32): the settings document a client reads at the actor's `settings`
address, and the outbox's Update of it. Each field is a column the website's two settings pages save
(`/user/settings`, `/user/settings/filters`), with the website's own choices, and a change does what their save does.
The account actions (password, email address, two-factor sign-in, export, deleting the account) stay on the website:
the document names their pages."""
import app.api.alpha.views as alpha_views
from app.extensions import cache, db
from app.activitypub.person import SETTINGS_TERMS, settings_url
from app.models import Language, User
from app.federation_urls import owner_domain
from app.storefront import domain_base_url
from app.user.profile_text import set_indexable
from app.utils import filtered_out_communities, user_filters_languages, user_in_restricted_country

RESTRICTED_NOTICE = 'NSFW content will be hidden due to legal restrictions in your country.'
INT_MIN, INT_MAX = -2 ** 31, 2 ** 31 - 1
KEYWORD_FILTER_MAX = 150

_WAYS = (0, 1, 2, 3)


class Field:
    """One setting: its column, the values it takes (a tuple of choices, `bool`, `int` or `str`), what an unset column
    reads as (how the site treats it), whether it is a filter-page field (whose save clears the filtered-communities
    cache), and how a C2S value maps to the column and back when they differ."""

    def __init__(self, column, values, unset, filters=False, to_column=None, from_column=None):
        self.column, self.values, self.unset, self.filters = column, values, unset, filters
        self.to_column = to_column or (lambda value: value)
        self.from_column = from_column or (lambda value: value)

    def read(self, user: User):
        """The field's value for `user`, as the site treats an unset column."""
        stored = getattr(user, self.column)
        return self.from_column(stored) if stored is not None else self.unset

    def refusal(self, value) -> str | None:
        """Why `value` is not one this field takes, or None."""
        if self.values is bool:
            return None if type(value) is bool else 'must be true or false'
        if self.values is int:
            return None if type(value) is int and INT_MIN <= value <= INT_MAX else 'must be a whole number'
        if self.values is str:
            if not isinstance(value, str):
                return 'must be text'
            return None if len(value) <= KEYWORD_FILTER_MAX else f'must be at most {KEYWORD_FILTER_MAX} characters'
        return None if type(value) is type(self.values[0]) and value in self.values else \
            f"must be one of {', '.join(str(choice) for choice in self.values)}"


FIELDS = {
    'nsfwPosts': Field('hide_nsfw', _WAYS, 0, filters=True),
    'nsflPosts': Field('hide_nsfl', _WAYS, 0, filters=True),
    'botPosts': Field('ignore_bots', _WAYS, 0, filters=True),
    'reposterPosts': Field('ignore_reposters', _WAYS, 0, filters=True),
    'aiGeneratedPosts': Field('hide_gen_ai', _WAYS, 0, filters=True),
    'hideLowQuality': Field('hide_low_quality', bool, False, filters=True),
    'communityKeywordFilter': Field('community_keyword_filter', str, '', filters=True),
    'hideReadPosts': Field('hide_read_posts', bool, False),
    'followedTagsInHome': Field('home_followed_tags', bool, False),
    'defaultSort': Field('default_sort', ('hot', 'top', 'new', 'old', 'active', 'scaled'), 'hot'),
    'defaultCommentSort': Field('default_comment_sort', ('hot', 'top', 'new', 'old'), 'hot'),
    'defaultFilter': Field('default_filter', ('subscribed', 'moderating', 'local', 'popular', 'all'), 'subscribed'),
    'replyCollapseThreshold': Field('reply_collapse_threshold', int, -10, filters=True),
    'replyHideThreshold': Field('reply_hide_threshold', int, -20, filters=True),
    'searchable': Field('searchable', bool, False),
    'indexable': Field('indexable', bool, False),
    'profileInSearch': Field('profile_in_search', bool, False),
    'manuallyApprovesFollowers': Field('ap_manually_approves_followers', bool, False),
    'federateVotes': Field('vote_privately', bool, True, to_column=lambda value: not value,
                           from_column=lambda stored: not stored),
    'acceptPrivateMessages': Field('accept_private_messages', _WAYS, 0),
    'showJoinedCommunities': Field('show_subscribed_communities', bool, False),
    'profileCommunityPosts': Field('profile_community_posts', bool, False),
    'profileComments': Field('profile_comments', bool, False),
    'profileFollowers': Field('profile_followers', ('list', 'count', 'none'), 'list'),
    'microblogPrivacy': Field('microblogs_private', ('public', 'private'), 'public',
                              to_column=lambda value: value == 'private',
                              from_column=lambda stored: 'private' if stored else 'public'),
    'emailUnread': Field('email_unread', bool, False),
    'newsletter': Field('newsletter', bool, False),
}
LANGUAGES_FIELD = 'contentLanguages'


class SettingsRefused(Exception):
    """A change the outbox refuses with 400, naming the field."""


def is_settings(obj) -> bool:
    """Whether an Update's object is a settings document."""
    return isinstance(obj, dict) and obj.get('type') == 'Settings'


def account_pages(user: User) -> dict:
    """The website's pages for what stays there, on the owner's own domain."""
    base = domain_base_url(owner_domain(user))
    return {'profile': f'{base}/u/{user.user_name}/profile', 'twoFactor': f'{base}/user/totp/setup',
            'export': f'{base}/user/settings/import_export', 'delete': f'{base}/delete_account',
            'emoji': f'{base}/user/settings/emoji'}


def _languages() -> list[dict]:
    """Every language the content languages may name, by name, as the website's checklist lists them."""
    return [{'id': language.id, 'name': language.name} for language in Language.query.order_by(Language.name)]


def document(user: User) -> dict:
    """The owner's settings: every field, the languages to choose from and the account pages."""
    found = {'type': 'Settings', 'id': settings_url(user)}
    found.update({name: field.read(user) for name, field in FIELDS.items()})
    found[LANGUAGES_FIELD] = list(user.read_language_ids or [])
    found['languages'] = _languages()
    found['accountPages'] = account_pages(user)
    return found


def _refusal(name: str, why: str) -> SettingsRefused:
    return SettingsRefused(f'Validation failed: {name} {why}')


def _checked(obj: dict, user: User) -> dict:
    """The fields `obj` changes, each checked; the first one refused raises, before anything changes."""
    if obj.get('id') != settings_url(user):
        raise SettingsRefused('This is not your settings document')
    changes = {}
    for name, value in obj.items():
        if name in ('@context', 'type', 'id'):
            continue
        if name == LANGUAGES_FIELD:
            if not isinstance(value, list) or any(type(item) is not int for item in value) \
                    or len(set(value)) != len(value):
                raise _refusal(name, 'must be a list of different language ids')
            known = {row.id for row in Language.query.filter(Language.id.in_(value))} if value else set()
            if known != set(value):
                raise _refusal(name, 'names a language this server does not have')
            changes[name] = value
            continue
        field = FIELDS.get(name)
        if field is None:
            raise _refusal(name, 'is not a setting')
        if (why := field.refusal(value)) is not None:
            raise _refusal(name, why)
        changes[name] = value
    return changes


def update(obj: dict, user: User) -> dict:
    """Saves what `obj` names, as the website's settings pages save it, and answers the settings document after it,
    with `notice` when the restricted-country rule kept NSFW and NSFL hidden. All or nothing: a refused field raises
    SettingsRefused before any column changes. Commits."""
    changes = _checked(obj, user)
    old_languages = list(user.read_language_ids or [])
    filters = False
    for name, value in changes.items():
        if name == LANGUAGES_FIELD:
            user.read_language_ids = value
        elif name == 'indexable':
            set_indexable(user, value)
        else:
            field = FIELDS[name]
            setattr(user, field.column, field.to_column(value))
            filters = filters or field.filters
    notice = None
    if user.ip_address_country and user_in_restricted_country(user):
        if any(changes.get(name, 1) != 1 for name in ('nsfwPosts', 'nsflPosts')):
            notice = RESTRICTED_NOTICE
        user.hide_nsfw = 1
        user.hide_nsfl = 1
    db.session.commit()
    _forget(user, filters, old_languages)
    answer = document(user)
    if notice is not None:
        answer['notice'] = notice
    return answer


def _forget(user: User, filters: bool, old_languages: list) -> None:
    """The caches the website's saves clear after a change."""
    cache.delete_memoized(alpha_views.user_view)
    if filters:
        cache.delete_memoized(filtered_out_communities, user)
    if old_languages != list(user.read_language_ids or []):
        cache.delete_memoized(user_filters_languages, user.id)
