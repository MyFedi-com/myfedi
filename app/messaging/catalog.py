"""The emails the software sends, as code: when each is sent, to whom, and, for the ones an admin may reword, the
placeholders their text may use. The operator's own mail to ERRORS_TO (errors, delivery alerts) is not listed."""
from typing import NamedTuple

from flask_babel import lazy_gettext as _l


class Placeholder(NamedTuple):
    """A word in braces that an email's text may use, and the sample a preview shows for it.

    `kind` decides how its value is put in: 'text'; 'url' (becomes a link where it stands alone); 'secret' (a url
    carrying a sign-in token, allowed only as a link of its own); 'list' (rendered by code, never in a subject).
    """
    name: str
    description: str
    sample: str
    kind: str = 'text'
    required: bool = False


class BuiltIn(NamedTuple):
    """One email the software sends, as the admin's list of emails shows it.

    `templates` are its bundled templates under app/templates/email/, without extension. `unsubscribe` is the footer its
    default text carries: 'newsletter', 'notifications' or None.
    """
    key: str
    name: str
    when: str
    recipients: str
    templates: tuple
    placeholders: tuple = ()
    unsubscribe: str | None = None

    @property
    def editable(self) -> bool:
        """Whether an admin may reword it: only an email that declares placeholders."""
        return bool(self.placeholders)

    @property
    def admin_only(self) -> bool:
        """Its text carries a sign-in token, so only the built-in Admin may change it."""
        return any(p.kind == 'secret' for p in self.placeholders)

    def placeholder(self, name: str) -> Placeholder | None:
        """The placeholder called `name`, or None when this email has none by that name."""
        return next((p for p in self.placeholders if p.name == name), None)


_NAME = Placeholder('name', _l("The member's display name"), 'Alex')
_SITE_NAME = Placeholder('site_name', _l("The name of the member's domain"), 'Example')
_SITE_URL = Placeholder('site_url', _l("The address of the member's domain"), 'https://piefed.example', 'url')

_ORGANIZER_PLACEHOLDERS = (
    _NAME, _SITE_NAME,
    Placeholder('plan', _l('The name of the plan'), 'Supporter'),
    Placeholder('free_until', _l('The day the free period ends (UTC)'), '2026-12-01'),
    Placeholder('threshold', _l('How many of the members they referred must be paying'), '10'),
    Placeholder('renew_url', _l('The page where it is renewed'), 'https://piefed.example/subscribe', 'url'))

CATALOGUE = (
    BuiltIn('welcome', _l('Welcome'),
            _l('On sites that take registration applications: when an application is approved, and when an '
               'applicant verifies their email address.'),
            _l('The new member'), ('welcome',),
            (_NAME, _SITE_NAME, _SITE_URL), unsubscribe='newsletter'),
    BuiltIn('verify_email', _l('Verify email address'),
            _l('When someone registers, changes their email address or asks for the link again, and the site '
               'checks email addresses.'),
            _l('The address being checked'), ('verification',),
            (_NAME, _SITE_NAME,
             Placeholder('verify_url', _l('The link that verifies the address'),
                         'https://piefed.example/auth/verify_email/abc123', 'secret', True))),
    BuiltIn('password_reset', _l('Reset password'),
            _l('When someone asks to reset their password.'),
            _l('The account'), ('reset_password',),
            (_NAME, _SITE_NAME,
             Placeholder('reset_url', _l('The link that sets a new password'),
                         'https://piefed.example/auth/reset_password/abc123', 'secret', True))),
    BuiltIn('subscription_expiring', _l('Subscription expiring soon'),
            _l('Once a day, from 10 days before a subscription paid for in advance runs out, until it runs out or '
               'is renewed. Not for subscriptions that renew by themselves, or ones that were cancelled.'),
            _l('The subscriber'), ('prepaid_reminder',),
            (_NAME, _SITE_NAME,
             Placeholder('plan', _l('The name of the plan'), 'Supporter'),
             Placeholder('expiry_date', _l('The day it runs out (UTC)'), '2026-12-01'),
             Placeholder('days_left', _l('Whole days left'), '10'),
             Placeholder('renew_url', _l('The page where it is renewed'), 'https://piefed.example/subscribe', 'url'))),
    BuiltIn('organizer_reward_granted', _l('Organizer reward: membership free'),
            _l('When the daily task gives a member of a tier the organizer reward covers a free period, because '
               'enough of the members they referred are paying. Decided 10 days before what they hold runs out.'),
            _l('The member'), ('organizer_reward_granted',), _ORGANIZER_PLACEHOLDERS),
    BuiltIn('organizer_reward_ended', _l('Organizer reward: no longer free'),
            _l('Once, when the daily task finds that a member\'s free period will not be followed by another, because '
               'fewer of the members they referred are paying. Decided 10 days before it runs out.'),
            _l('The member'), ('organizer_reward_ended',), _ORGANIZER_PLACEHOLDERS),
    BuiltIn('member_site', _l("A member's site: frozen, or about to be kept"),
            _l('When the subscription of a member who runs a domain has ended: when the site freezes, 7 days before '
               'the last day to take it back, and when that has passed.'),
            _l('The member'), ('member_site',),
            (_NAME, _SITE_NAME,
             Placeholder('domain', _l('The domain they run'), 'club.example'),
             Placeholder('news', _l('What has happened, and what happens next'),
                         'Your subscription has ended, so you no longer administer club.example.', 'text', True),
             Placeholder('last_day', _l('The last day to subscribe again and take it back (UTC)'), '2026-12-01'),
             Placeholder('renew_url', _l('The page where it is renewed'), 'https://piefed.example/subscribe', 'url'))),
    BuiltIn('site_works', _l("A member's site: it works"),
            _l('Once, when the domain that a member is to run first works: its DNS points here, it has a certificate and '
               'it answers. Only on sites that check their domains.'),
            _l('The member'), ('site_works',),
            (_NAME, _SITE_NAME,
             Placeholder('domain', _l('The domain they run'), 'club.example'),
             Placeholder('domain_url', _l('The address of that domain'), 'https://club.example', 'url'))),
    BuiltIn('unread_notifications', _l('Unread notifications'),
            _l('By the email notifications job, to members who have unread notifications since their last visit '
               'and have not turned these emails off. At most once between visits.'),
            _l('The member'), ('unread_notifications',),
            (_NAME, _SITE_NAME,
             Placeholder('notifications', _l('The list of unread notifications'),
                         '- Somebody replied to your post', 'list', True),
             Placeholder('recent_posts', _l('A few recent posts in their communities (may be empty)'),
                         '- A recent post', 'list'),
             Placeholder('notifications_url', _l('The notifications page'),
                         'https://piefed.example/notifications', 'url')),
            unsubscribe='notifications'),
    BuiltIn('community_invite', _l('Community invitation'),
            _l('When a member invites someone to a community by email address.'),
            _l('The email address they entered'), ('invite_to_community',),
            (Placeholder('inviter', _l('The display name of the member who invited them'), 'Alex'),
             Placeholder('community', _l("The community's name"), 'Gardening'),
             Placeholder('register_url', _l('Where to create an account'), 'https://piefed.example/auth/register',
                         'url'),
             Placeholder('join_url', _l('Where to join the community'),
                         'https://piefed.example/c/gardening/subscribe', 'url', True),
             _SITE_NAME)),
    BuiltIn('topic_suggestion', _l('Topic suggestion'),
            _l('When a member suggests communities for a topic.'),
            _l("The site's contact address"), ('suggested_topic',)),
    BuiltIn('community_move_request', _l('Request to move a community'),
            _l('When a member asks for a community to be moved here from another instance.'),
            _l("The instance's contact address"), ('move_community',)),
    BuiltIn('close_account', _l('Account closed'),
            _l('Not sent at present: kept with the bundled templates.'),
            _l('The member'), ('close_account',)),
    BuiltIn('signup_code', _l('Sign-up code'),
            _l("When someone signing up in Pixelfed's app asks for a code to their address (not editable: it carries "
               'the code).'),
            _l('The address signing up'), ('signup_code',)),
    BuiltIn('address_taken', _l('Address already has an account'),
            _l('When someone signs up with the address of an existing account, or changes their address to it, and the '
               'site checks email addresses. The page does not say so.'),
            _l('The account that has the address'), ('address_taken',)),
    BuiltIn('test_email', _l('Test email'),
            _l('When an admin opens the test email page, in debug mode only.'),
            _l('The admin, or the address given'), ()),
    BuiltIn('old_silent_voters', _l('Old silent voters report'),
            _l('When an admin asks for the weekly report of old accounts that vote without posting.'),
            _l('The admin who asked'), ('old_silent_voters',)),
    BuiltIn('admin_message', _l('Messages from the admins'),
            _l('When an admin sends one, at once or at the time they chose (below).'),
            _l('All members who take the newsletter, or those chosen; a service notice reaches those who do not '
               'take it too.'), ('newsletter',), unsubscribe='newsletter'),
)

BY_KEY = {entry.key: entry for entry in CATALOGUE}

MESSAGE_PLACEHOLDERS = (_NAME, _SITE_NAME, _SITE_URL)
