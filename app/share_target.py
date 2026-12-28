"""Share to join: what a link shared to the installed app names, when it is a community, feed or person this site
already knows, or looks like a community on another server. An actor unknown here is never fetched; a known remote one
gone stale is queued for its usual refresh."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.extensions import db
from app.activitypub.util import find_actor_or_create
from app.local_only import switched_off, without_local_only_actors, without_switched_off
from app.models import Community, Feed, User
from app.storefront import is_hosted_uri

# A Lemmy or PieFed community's address (/c/<name>), or a kbin or Mbin magazine's (/m/<name>)
COMMUNITY_PATH = re.compile(r'/[cm]/[^/@\s]+/?')


def shared_actor(url: str | None) -> tuple[str, object] | None:
    """('community', Community), ('feed', Feed) or ('person', User) for an actor the reader may see here;
    ('remote_community', url) for a community address on another server this site does not know yet; else None."""
    if not url or not url.startswith(('https://', 'http://')):
        return None
    actor = find_actor_or_create(url, create_if_not_found=False)
    if isinstance(actor, Community):
        shown = without_switched_off(without_local_only_actors(
            db.session.query(Community).filter_by(id=actor.id, banned=False), Community), Community).first()
        return ('community', shown) if shown else None
    if isinstance(actor, User):
        shown = without_local_only_actors(db.session.query(User).filter_by(id=actor.id, banned=False, deleted=False),
                                          User).first()
        return ('person', shown) if shown else None
    if isinstance(actor, Feed):
        return ('feed', actor) if actor.public and not switched_off(actor) else None
    if actor is None and not is_hosted_uri(url) and COMMUNITY_PATH.fullmatch(urlsplit(url).path):
        return 'remote_community', url
    return None
