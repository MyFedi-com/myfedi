"""The admin navigation, from one list.

Each admin page shows `SECTIONS` as one row and the current section's pages as a second, and the base layout's Admin
dropdown lists the sections. Each page here has its own test of who sees its link.

A page is current by the `active_child` its template sets, or else by the longest path prefix it owns, so an edit page
with no `active_child` of its own still marks its list as current.
"""
from __future__ import annotations

from typing import Callable, NamedTuple

from flask import current_app, request, url_for
from flask_babel import lazy_gettext as _l
from flask_login import current_user

from app.admin import bp
from app.admin.picker import admin_registration_modes
from app.permissions import user_access


def _may(permission, anywhere=False):
    """A page's test: the user holds `permission`, or with `anywhere` holds it on some domain."""
    return lambda user_id: user_access(permission, user_id, anywhere=anywhere)


def _either(*tests):
    """A page's test that passes when any of `tests` does."""
    return lambda user_id: any(test(user_id) for test in tests)


SETTINGS = _may('change instance settings')
BRANDING = _may('edit domain branding', anywhere=True)
DOMAINS = _may('manage domains')
DOMAIN_SETTINGS = _may('edit domain settings', anywhere=True)
COMMUNITIES = _may('administer communities pages', anywhere=True)
USERS = _may('administer all users', anywhere=True)


class Page(NamedTuple):
    """One admin page: its link, the test for who sees it, and what marks it as current. A new page also needs its id in
    LINK_IDS.
    """

    label: object
    endpoint: str
    visible: Callable[[int], bool]
    children: tuple = ()      # the `active_child` values its templates set
    paths: tuple = ()         # the paths it owns, beside its own url's
    args: dict = {}


class Section(NamedTuple):
    """One group of pages in the navigation, shown to whoever may open any of them."""

    key: str
    label: object
    pages: tuple


SECTIONS = (
    Section('moderation', _l('Moderation'), (
        Page(_l('Reports'), 'admin.admin_reports', USERS, ('admin_reports',), ('/admin/report/',)),
        Page(_l('Content and spam'), 'admin.admin_content', COMMUNITIES, ('admin_content',)),
        Page(_l('Modlog'), 'main.modlog', lambda user_id: True, ('modlog',)),
        Page(_l('Blocked images'), 'admin.admin_blocked_images', _may('manage blocklists'), (),
             ('/admin/blocked_image', '/admin/block_image_purge_posts')),
        Page(_l('Hidden posts'), 'admin.admin_hidden_posts', _may('remove and restore content', anywhere=True),
             ('admin_hidden_posts',), ('/admin/hidden_posts/',)),
        Page(_l('Watched words'), 'admin.admin_watched_words', _may('manage blocklists'),
             ('admin_watched_words',), ('/admin/watched_words/',)),
        Page(_l('Sign-up blocks'), 'admin.admin_sign_up_blocks', _may('manage blocklists'),
             ('admin_sign_up_blocks',), ('/admin/sign_up_blocks/',)),
        Page(_l('Votes'), 'admin.admin_votes', _may('view vote analytics'), ('admin_votes',),
             ('/admin/votes_for_noone', '/admin/serial_downvoters', '/admin/high_posts_per_day',
              '/admin/no_link_diversity')),
    )),
    Section('people', _l('People'), (
        Page(_l('Users'), 'admin.admin_users', USERS, ('admin_users',), ('/admin/user/', '/admin/masquerade/')),
        Page(_l('Registration applications'), 'admin.admin_approve_registrations',
             lambda user_id: 'RequireApplication' in admin_registration_modes()
             and user_access('approve registrations', user_id, anywhere=True), ('admin_approve_registrations',)),
        Page(_l('Referrals'), 'admin.admin_referrals',
             lambda user_id: 'ReferralCode' in admin_registration_modes() and USERS(user_id), ('admin_referrals',)),
        Page(_l('Roles'), 'admin.admin_roles', lambda user_id: current_user.is_authenticated and current_user.is_admin(),
             ('admin_permissions',)),
        Page(_l('Messaging'), 'admin.messaging', _may('send newsletter'), ('admin_messaging',)),
    )),
    Section('content', _l('Content'), (
        Page(_l('Communities'), 'admin.admin_communities', COMMUNITIES, ('admin_communities',), ('/admin/community/',)),
        Page(_l('Topics'), 'admin.admin_topics', _may('manage topics'), ('admin_topics',), ('/admin/topic/',)),
        Page(_l('Pages'), 'admin.admin_cms_pages', _may('edit cms pages'), ('admin_cms_pages',)),
        Page(_l('Media'), 'admin.admin_media', _may('manage media'), ('admin_media',)),
        Page(_l('Emoji'), 'admin.admin_emoji', SETTINGS, ('admin_emoji',)),
    )),
    Section('site', _l('Site'), (
        Page(_l('Site profile'), 'admin.admin_site', _either(SETTINGS, BRANDING), ('admin_site',)),
        Page(_l('Themes'), 'admin.admin_themes', _either(SETTINGS, BRANDING), ('admin_themes',),
             ('/admin/theme-preview/',)),
        Page(_l('Domains'), 'admin.admin_domains', _either(DOMAINS, BRANDING), ('admin_domains',)),
        Page(_l('Misc settings'), 'admin.admin_misc', _either(SETTINGS, DOMAINS, DOMAIN_SETTINGS), ('admin_misc',),
             ('/admin/sidebar', '/admin/video_hls')),
        Page(_l('Instance chooser'), 'admin.admin_instance_chooser', SETTINGS, ('admin_instance_chooser',)),
        Page(_l('Connected accounts'), 'admin.admin_connections', SETTINGS, ('admin_connections',)),
        Page(_l('Dev tools'), 'dev.tools', lambda user_id: current_app.debug, ('dev_tools',), ('/dev/',)),
    )),
    Section('federation', _l('Federation'), (
        Page(_l('Federation'), 'admin.admin_federation', SETTINGS, ('admin_federation',)),
        Page(_l('Discovery'), 'admin.admin_federation_discovery', SETTINGS, ('admin_discovery',)),
        Page(_l('Relays'), 'admin.admin_federation_relays', SETTINGS, ('admin_relays',)),
        Page(_l('Instances'), 'admin.admin_instances', SETTINGS, ('admin_instances',), ('/admin/instance/',)),
        Page(_l('Activities'), 'admin.admin_activities', SETTINGS, ('admin_activities',), ('/admin/activity_json/',)),
    )),
    Section('payments', _l('Payments'), (
        Page(_l('Payments'), 'admin.admin_payments', _may('manage monetization'), ('admin_payments',)),
    )),
)


LINK_IDS = {
    'admin.admin_reports': 'moderation-tab', 'admin.admin_content': 'content-tab', 'main.modlog': 'modlog-tab',
    'admin.admin_blocked_images': 'blocked-images-tab', 'admin.admin_sign_up_blocks': 'sign-up-blocks-tab', 'admin.admin_hidden_posts': 'hidden-posts-tab', 'admin.admin_watched_words': 'watched-words-tab', 'admin.admin_votes': 'votes-tab', 'admin.admin_users': 'users-tab',
    'admin.admin_approve_registrations': 'registrations-tab', 'admin.admin_referrals': 'referrals-tab',
    'admin.admin_roles': 'permissions-tab', 'admin.messaging': 'messaging-tab', 'admin.admin_communities': 'communities-tab',
    'admin.admin_topics': 'topics-tab', 'admin.admin_cms_pages': 'cms-pages-tab', 'admin.admin_media': 'media-tab',
    'admin.admin_emoji': 'emoji-tab', 'admin.admin_site': 'site-profile-tab', 'admin.admin_themes': 'themes-tab',
    'admin.admin_domains': 'domains-tab', 'admin.admin_misc': 'misc-tab',
    'admin.admin_instance_chooser': 'instance-chooser-tab', 'admin.admin_connections': 'connections-tab',
    'dev.tools': 'dev-tools-tab', 'admin.admin_federation': 'federation-tab',
    'admin.admin_federation_discovery': 'discovery-tab', 'admin.admin_federation_relays': 'relays-tab',
    'admin.admin_instances': 'instances-tab', 'admin.admin_activities': 'activities-tab',
    'admin.admin_payments': 'payments-tab',
}


class Link(NamedTuple):
    """A page as the template draws it, with the id that scripts and tests find it by."""

    label: object
    url: str
    current: bool
    id: str


class Shown(NamedTuple):
    """A section as the template draws it. Its `url` is the first page the user may open."""

    key: str
    label: object
    url: str
    current: bool
    pages: list


def _owned(page: Page, url: str) -> tuple[str, ...]:
    """The path prefixes that make `page` the current one."""
    return (url.split('?')[0],) + page.paths


def _under(path: str, prefix: str) -> bool:
    """`path` is `prefix`, or below it: '/admin/user' owns '/admin/user/5/edit' but not '/admin/users'."""
    return path == prefix.rstrip('/') or path.startswith(prefix.rstrip('/') + '/')


def admin_sections(active_child: str | None = None, path: str | None = None) -> list[Shown]:
    """The sections `current_user` may open, each with the pages in it they may open, and which is current."""
    user_id = current_user.get_id()
    path = request.path if path is None else path
    sections = []
    for section in SECTIONS:
        pages = [(page, url_for(page.endpoint, **page.args)) for page in section.pages if page.visible(user_id)]
        if pages:
            sections.append((section, pages))
    current = None
    named = [page for _section, pages in sections for page, _url in pages if active_child in page.children]
    if active_child and named:
        current = named[0]
    else:
        longest = 0
        for _section, pages in sections:
            for page, url in pages:
                for prefix in _owned(page, url):
                    if _under(path, prefix) and len(prefix) > longest:
                        current, longest = page, len(prefix)
    shown = []
    for section, pages in sections:
        links = [Link(page.label, url, page is current, LINK_IDS[page.endpoint]) for page, url in pages]
        shown.append(Shown(section.key, section.label, links[0].url, any(link.current for link in links), links))
    return shown


@bp.app_template_global('admin_navigation')
def admin_navigation(active_child=None) -> list[Shown]:
    """The sections for the templates, for the current user and request."""
    return admin_sections(active_child)


@bp.app_template_global('admin_menu_first')
def admin_menu_first() -> bool:
    """True the first time a page asks: a page that included both old menus shows the one menu once."""
    if request.environ.get('piefed.admin_menu_shown'):
        return False
    request.environ['piefed.admin_menu_shown'] = True
    return True
