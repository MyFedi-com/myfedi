"""Which names a new account may take."""
from __future__ import annotations

import re

from flask_babel import lazy_gettext as _l
from wtforms.validators import ValidationError

from app.constants import MICROBLOGS_COMMUNITY_NAME
from app.local_names import local_named
from app.models import User, Community, Feed
from app.storefront import domain_by_id


# The one username charset rule, shared by both user-creation paths:
# RegistrationForm.validate_user_name (app/auth/forms.py, self-registration) and
# AddUserForm.validate_user_name (app/admin/forms.py, admin-created users).
# They used to differ -- the admin path checked only for '@' -- and
# apply_feed_url_rules below interpolates current_user.user_name into a regex,
# so an admin-created name carrying a metacharacter changed what that pattern
# matched. Both paths produce local User rows that are indistinguishable
# downstream (actor url, webfinger, feed namespace), so there is no consumer
# that could safely accept a wider charset from one of them.
USER_NAME_CHARSET_RE = re.compile(r'^[a-zA-Z0-9_]+$')


def validate_user_name_charset(user_name):
    """WTForms inline-validator body: reject a user name outside
    USER_NAME_CHARSET_RE. Called by both forms' validate_user_name hooks rather
    than copied into each, so the two cannot drift apart again.
    """
    # D1402, the same one character. `$` matches before a trailing newline, so
    # `'alice\n'` satisfied a guard whose message says letters, numbers and
    # underscores -- and `app/admin/routes.py:2125` stores `form.user_name.data`
    # unstripped, so that newline reached the `user_name` column and every actor url
    # built from it. Self-registration strips before calling this; the admin path did
    # not, which is why the boundary itself has to be exact.
    if not USER_NAME_CHARSET_RE.fullmatch(user_name.data):
        raise ValidationError(_l('User names can only contain letters, numbers, and underscores.'))


# Names nobody may register. `process_registration_form` held this as a local
# list and the OAuth signup path held nothing at all, which is how D1139
# happened: an account called `admin` was one Google sign-in away.
RESERVED_USER_NAMES = ('admin',)


def is_reserved_local_name(name: str) -> bool:
    """A name the site keeps on every domain for itself, for no user, community or feed: `microblogs`, each domain's
    microblogs community's (spec 2026-12-09-per-domain-microblogs-design.md PM7)."""
    return (name or '').strip().lower() == MICROBLOGS_COMMUNITY_NAME


def user_name_is_taken(user_name: str, site_domain_id: int | None) -> bool:
    """True when a LOCAL user, community or feed already answers to this name on the domain `site_domain_id` (None is
    the primary domain): all three names are unique per domain, and a name another domain holds takes nothing here.

    `RegistrationForm.validate_user_name` asks this question one query at a
    time. The OAuth signup path asked a narrower, CASE-SENSITIVE version of
    it (`User.user_name == local_part`), so `Person` and `person` ended up
    side by side while `find_user` lowers both sides and takes `.first()`
    (D1140). One function, so the two ends cannot drift apart again.
    """
    name = user_name.strip()
    if is_reserved_local_name(name):
        return True
    domain = domain_by_id(site_domain_id)
    if User.query.filter(local_named(User, name, domain)).first() is not None:
        return True
    if Community.query.filter(local_named(Community, name, domain)).first() is not None:
        return True
    return Feed.query.filter(local_named(Feed, name, domain)).first() is not None
