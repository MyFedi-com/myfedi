"""Which names a new account may take."""
from __future__ import annotations

import re

from flask_babel import lazy_gettext as _l
from wtforms.validators import ValidationError

from app.constants import MICROBLOGS_COMMUNITY_NAME
from app.local_names import local_named
from app.models import User, Community, Feed
from app.storefront import domain_by_id


# The one username charset rule, for self-registration and admin-created users alike. The names go into actor urls,
# webfinger and feed namespaces.
USER_NAME_CHARSET_RE = re.compile(r'^[a-zA-Z0-9_]+$')


def validate_user_name_charset(user_name):
    """WTForms inline-validator body: raise ValidationError for a user name outside USER_NAME_CHARSET_RE. Called by both
    forms' validate_user_name hooks."""
    # fullmatch, as `$` also matches before a trailing newline, and the admin path does not strip the name (D1402).
    if not USER_NAME_CHARSET_RE.fullmatch(user_name.data):
        raise ValidationError(_l('User names can only contain letters, numbers, and underscores.'))


# Names nobody may register, by the form or by OAuth sign-up (D1139).
RESERVED_USER_NAMES = ('admin',)


def is_reserved_local_name(name: str) -> bool:
    """Whether `name` is one the site keeps for itself on every domain: `microblogs`, each domain's microblogs
    community's (spec 2026-12-09-per-domain-microblogs-design.md PM7)."""
    return (name or '').strip().lower() == MICROBLOGS_COMMUNITY_NAME


def user_name_is_taken(user_name: str, site_domain_id: int | None) -> bool:
    """Whether `user_name` is reserved (is_reserved_local_name), or a local user, community or feed already answers to
    it on the domain `site_domain_id` (None is the primary domain), whatever the case (D1140). Names are unique per
    domain."""
    name = user_name.strip()
    if is_reserved_local_name(name):
        return True
    domain = domain_by_id(site_domain_id)
    if User.query.filter(local_named(User, name, domain)).first() is not None:
        return True
    if Community.query.filter(local_named(Community, name, domain)).first() is not None:
        return True
    return Feed.query.filter(local_named(Feed, name, domain)).first() is not None
