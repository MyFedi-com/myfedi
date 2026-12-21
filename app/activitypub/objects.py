"""Reading what another server sends, and the rows it names, without asking that server anything.

Nothing here fetches, signs or creates an actor, so every layer may import it (tests/test_import_cycles.py)."""
from sqlalchemy import func
from typing import Tuple
from urllib.parse import urlparse

from app.extensions import db
from app.federation_urls import object_base
from app.local_only import federating_clause
from app.models import Post, PostBoost, Tag, User


def count_collection(collection_id: str, total: int) -> dict:
    """A count-only collection as embedded in an object (interop C5, owner ruling): its id and `totalItems`, no
    items. Mastodon reads the inline `totalItems` of `likes` and `shares` without fetching; the route at `id` serves
    the same dict plus @context."""
    return {'id': collection_id, 'type': 'Collection', 'totalItems': total}


def post_shares_count(post_id: int) -> int:
    """How many boosts (Announces) `post_id` has received, from PostBoost. A local-only account's boost never left
    this server, so it is not counted."""
    return (db.session.query(func.count(PostBoost.id)).join(User, User.id == PostBoost.user_id)
            .filter(PostBoost.post_id == post_id, federating_clause(User)).scalar())


def post_count_collections(post: Post) -> dict:
    """`likes`, `dislikes` and `shares` of local `post`, as post_to_page embeds them and post_count_collection_ap
    serves them. A NULL cached count is 0."""
    base = f"{object_base(post)}/post/{post.id}"
    return {'likes': count_collection(f'{base}/likes', post.up_votes or 0),
            'dislikes': count_collection(f'{base}/dislikes', post.down_votes or 0),
            'shares': count_collection(f'{base}/shares', post_shares_count(post.id))}


def find_hashtag_or_create(hashtag: str) -> Tag:
    if hashtag is None or hashtag == '':
        return None

    hashtag = hashtag.strip()
    if hashtag[0] == '#':
        hashtag = hashtag[1:]

    existing_tag = db.session.query(Tag).filter(Tag.name == hashtag.lower()).first()
    if existing_tag:
        return existing_tag
    else:
        new_tag = Tag(name=hashtag.lower(), display_as=hashtag, post_count=1)
        db.session.add(new_tag)
        return new_tag


def host_of(url_string: str) -> str:
    """The lowercased host of a URL, or '' when it has none.

    RFC 3986 section 3.2: the authority may carry userinfo and a port, neither
    of which identifies the host. urlparse's `hostname` strips both and
    lowercases what is left; `netloc` does not, which is the defect this
    closes at every call site.

    Every string reaching this function is chosen by a remote peer, and
    urlparse raises ValueError on a netloc it refuses -- an unbalanced IPv6
    bracket, two '::' runs, a host failing its NFKC confusability check. We
    degrade to '' rather than propagate, matching extract_domain_and_actor.

    '' rather than None is deliberate, but it does not by itself stop two
    failed parses comparing equal -- '' == '' just as None == None. The
    return value only makes the obligation checkable; discharging it is the
    caller's job, and each caller does so differently:

    - ensure_domains_match refuses an empty side explicitly, because both of
      its operands are peer-supplied and either can fail to parse.
    - verify_object_from_source returns early when the object URI has no
      host, which leaves that operand provably non-empty at both later
      comparisons, so an empty other side can only compare unequal.
    - actor_json_to_model's server gate discharges it directly, since
      2026-08-29: it refuses an id with no host rather than comparing it.
      It used to rely instead on `server` being derived locally and
      non-empty at every call site, and that reliance was misplaced --
      create_actor_from_remote takes `server` from extract_domain_and_actor,
      which returns ('', '') on exactly the ValueError this function
      swallows, so an unparseable id compared equal to an unparseable server
      and the gate accepted. Registered as D32 and fixed there; the caller
      obligation is no longer load-bearing for that gate.
    - find_cross_host_actors, in app/cli.py, discharges it by DIRECTION
      rather than by a check: only one of its two operands comes from here,
      and the other is the row's own ap_domain, lowercased. An ap_profile_id
      this function refuses becomes '' and so compares UNEQUAL to any
      non-empty ap_domain -- the row is reported, which is the wanted
      outcome. The pair goes unreported only when ap_domain is empty too,
      and then the audit under-reports rather than over-reports. For a
      read-only report that is the safe direction: the failure mode is a
      missed row, never a truthful peer named as a suspect.
    """
    try:
        return urlparse(url_string).hostname or ''
    except ValueError:
        return ''


def extract_domain_and_actor(url_string: str):
    # Parse the URL
    if url_string.endswith('/'):  # WordPress
        url_string = url_string[:-1]
    try:
        parsed_url = urlparse(url_string)
    except ValueError:
        # The actor id is chosen by the REMOTE peer (validate_remote_actor on
        # the inbound federation path), so a broken or hostile one can send a
        # netloc urlparse refuses: an unbalanced IPv6 bracket, an address with
        # two '::' runs, or a host that fails its NFKC confusability check.
        # ('', '') is what urlparse already yields for a string with no
        # authority and no path, so nothing new is invented; every caller
        # degrades to "actor not found" from there.
        return '', ''

    # Extract the server domain name
    server_domain = parsed_url.netloc

    # Extract the part of the string after the last '/' character
    actor = parsed_url.path.split('/')[-1]

    return server_domain, actor


def record_boost(post: Post, user: User) -> None:
    """Record that `user` boosted `post`, idempotently, and refresh the cache.

    Idempotent by query-then-insert: the same Announce can be redelivered after
    the 90 second Redis duplicate window in routes.py has expired.
    """
    existing = db.session.query(PostBoost).filter_by(user_id=user.id, post_id=post.id).first()
    if existing:
        return
    db.session.add(PostBoost(user_id=user.id, post_id=post.id))
    db.session.commit()
    post.update_boost_cache()
    db.session.commit()


def remove_boost(post: Post, user: User) -> None:
    """Remove `user`'s boost of `post` and refresh the cache.

    A missing row is a successful no-op, not a failure — remote instances re-send.
    """
    existing = db.session.query(PostBoost).filter_by(user_id=user.id, post_id=post.id).first()
    if existing is None:
        return
    db.session.delete(existing)
    db.session.commit()
    post.update_boost_cache()
    db.session.commit()


def normalise_actor_string(actor: str) -> Tuple[str, str]:
    # Turns something like whatever@server.tld into tuple(whatever, server.tld).
    # Anything that is not exactly that shape is ('', ''), which every caller
    # already tests for: `actor[0]` on an empty string was IndexError, and
    # `parts[1]` on `a@b@c` answered ('a', 'b') -- a lookup against a server
    # nobody named.
    if not actor:
        return '', ''
    actor = actor.strip()
    if actor and (actor[0] == '@' or actor[0] == '!' or actor[0] == '~'):
        actor = actor[1:]

    parts = actor.split('@')
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return '', ''
    return parts[0].lower(), parts[1].lower()
