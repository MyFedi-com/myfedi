"""A local person's profile change, federated, and the check of the links on any profile.

An `Update` of the Person (app.activitypub.person), which carries the fields and the `featured` collection of pinned
posts, goes to the instances of their accepted followers, as Mastodon sends one. A profile field's link is verified when
the page it names links back with rel="me": checked after a change and again every RECHECK_AFTER.
"""
import app.extensions as app_pkg
from flask import current_app

from app.extensions import celery, db
from app.activitypub.person import person_document
from app.activitypub.signature import default_context, send_post_request
from app.federation_urls import activity_id
from app.local_only import refused_outbound
from app.models import User
from app.utils import ap_datetime, get_task_session, patch_db_session, utcnow
from app.visibility import follower_instances
from app.profiles import FIELDS_MAX, field_link, shows_its_address
import app.shared.tasks as tasks_pkg

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


def person_update(user: User) -> dict:
    """The Update activity for `user`'s Person document, to Public and their followers."""
    document = person_document(user)
    document.pop('@context', None)
    document['updated'] = ap_datetime(utcnow())
    return {'@context': default_context(), 'id': activity_id('update', user), 'type': 'Update',
            'actor': user.public_url(), 'object': document, 'to': [PUBLIC], 'cc': [user.followers_url()]}


@celery.task
def update_person(send_async, user_id):
    """Celery task: send `person_update` to every follower's instance that is online. Queue it with
    `queue_person_update`, which spaces the sends out. Nothing for a remote, deleted, banned or keyless account."""
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user = session.get(User, user_id)
                if user is None or not user.is_local() or user.deleted or user.banned or not user.private_key:
                    return
                update = person_update(user)
                for instance in follower_instances(user):
                    if instance.inbox and instance.online() and not refused_outbound(update, instance.inbox, session):
                        send_post_request(instance.inbox, update, user.private_key, f'{user.public_url()}#main-key')
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


from datetime import timedelta   # noqa: E402
from urllib.parse import urlsplit   # noqa: E402

from bs4 import BeautifulSoup   # noqa: E402
from datetime import datetime   # noqa: E402

from sqlalchemy import func, or_   # noqa: E402

from app.models import Instance, UserExtraField   # noqa: E402
from app.storefront import hosted_instance_ids   # noqa: E402
from app.utils import get_request  # noqa: E402
from app.capped_fetch import PAGE_MAX_BYTES  # noqa: E402

RECHECK_AFTER = timedelta(days=7)
RECHECK_DAILY = 500   # local people a day, and as many remote people
QUEUE_GAP_SECONDS = 60
REMOTE_GAP_SECONDS = 24 * 60 * 60   # a remote person's links, checked at most once a day whatever their server sends
REMOTE_PER_INSTANCE_DAILY = 200   # people of one remote server checked a day on arrival: a server can make many
REMOTE_PORTS = (None, 80, 443)    # a remote person's links are fetched on the web's own ports only


def _normal(url: str) -> str | None:
    """A URL as compared: scheme and host lower case, no trailing slash, no fragment; None if it is no http(s) URL."""
    try:
        parts = urlsplit((url or '').strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
        return None
    path = parts.path.rstrip('/').lower()   # profile paths name people in any case; actor ids are stored lower case
    return f'{parts.scheme.lower()}://{parts.hostname.lower()}{f":{parts.port}" if parts.port else ""}{path}'


def profile_urls(user) -> set[str]:
    """Every address of the person's profile a page may link back to: their actor id, and /u/<name> and /@<name> on each
    of this site's domains; for a remote person, their actor id and the profile page their server names."""
    if not user.is_local():
        # /@name on their server is what Mastodon's rel="me" links name (their server's own paths: nothing names another
        # person's)
        host = urlsplit(user.ap_profile_id or '').netloc
        urls = (user.ap_profile_id, user.ap_public_url, f'https://{host}/@{user.user_name}' if host else None)
        return {normal for normal in (_normal(url) for url in urls) if normal}
    hosts = {row[0] for row in Instance.query.with_entities(Instance.domain).filter(
        Instance.id.in_(sorted(hosted_instance_ids())))}
    urls = {user.public_url()} | {f'https://{host}/{prefix}{user.user_name}' for host in hosts for prefix in ('u/', '@')}
    return {normal for normal in (_normal(url) for url in urls) if normal}


def links_back(html: str, targets: set[str]) -> bool:
    """Whether the page links to one of `targets` with rel="me" (an <a> or a <link>), as Mastodon checks."""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.find_all(['a', 'link']):
        rel = tag.get('rel') or []
        rel = rel.split() if isinstance(rel, str) else rel
        if 'me' in [value.lower() for value in rel] and _normal(tag.get('href') or '') in targets:
            return True
    return False


def check_link(url: str, targets: set[str]) -> bool:
    """Fetch the page at `url` through the outbound safeguards (no private addresses, a time limit, a size cap) and
    say whether it links back. Anything that goes wrong is no verification."""
    try:
        answer = get_request(url, headers={'Accept': 'text/html'}, max_bytes=PAGE_MAX_BYTES)
    except Exception:
        return False
    try:
        if answer.status_code != 200 or 'html' not in answer.headers.get('content-type', ''):
            return False
        return links_back(answer.text, targets)
    finally:
        answer.close()


@celery.task
def verify_links(send_async, user_id):
    """Check each of a person's field links, setting or clearing when it was verified: a local person's, or a remote
    person's, against the addresses `profile_urls` gives."""
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user = session.get(User, user_id)
                if user is None or user.deleted or user.banned:
                    return
                targets = profile_urls(user)
                if not targets:
                    return
                results = []
                checking = [(field.id, field.text) for field in user.extra_fields]
                for number, (field_id, text) in enumerate(checking):   # each alone: one's trouble never stops others
                    try:
                        link = field_link(text)
                        # the first FIELDS_MAX only: a server sending a hundred fields asks for no more fetches
                        verified = number < FIELDS_MAX and link is not None and shows_its_address(link) and \
                            (user.is_local() or urlsplit(link[0]).port in REMOTE_PORTS) and \
                            check_link(link[0], targets)
                    except Exception:
                        verified = False
                    results.append((field_id, text, verified))
                now = utcnow()
                for field_id, text, verified in results:
                    # compare-and-set on the text that was checked: an edit made while the page was fetched keeps no
                    # mark it did not earn
                    session.query(UserExtraField).filter(UserExtraField.id == field_id, UserExtraField.text == text) \
                        .update({'verified_at': now if verified else None, 'checked_at': now}, synchronize_session=False)
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


UPDATE_GAP_SECONDS = 30


def queue_person_update(user) -> bool:
    """Queue the Person Update, at most once every UPDATE_GAP_SECONDS for each person (a Redis key), sent after the gap
    so it carries the latest state (a profile change fans out to every follower's instance). Answers whether one was
    queued."""
    redis_client = app_pkg.redis_client   # read when called: create_app rebinds it
    if not user.is_local():
        return False
    if redis_client is not None and not redis_client.set(f'profile-update:{user.id}', 1, nx=True, ex=UPDATE_GAP_SECONDS):
        return False
    if current_app.debug or redis_client is None:
        tasks_pkg.task_selector('update_person', user_id=user.id)
    else:
        update_person.apply_async(kwargs={'send_async': True, 'user_id': user.id}, countdown=UPDATE_GAP_SECONDS)
    return True


def _remote_budget(redis_client, user) -> bool:
    """Whether one more of this remote server's people may be checked on arrival today."""
    key = f'profile-links-instance:{user.instance_id}:{utcnow().date().isoformat()}'
    count = redis_client.incr(key)
    if count == 1:
        redis_client.expire(key, 2 * 24 * 60 * 60)
    return count <= REMOTE_PER_INSTANCE_DAILY


def queue_link_check(user) -> bool:
    """Queue a check of the person's links, at most once a minute for a local person and once a day for a remote one
    (a Redis key): editing fields ten times, or a remote server sending the actor ten times, starts one check.
    Answers whether one was queued."""
    redis_client = app_pkg.redis_client   # read when called: create_app rebinds it
    gap = QUEUE_GAP_SECONDS if user.is_local() else REMOTE_GAP_SECONDS
    if not user.is_local() and redis_client is None:
        return False   # without Redis to count, a remote person's links wait for the daily recheck
    if redis_client is not None and not redis_client.set(f'profile-links:{user.id}', 1, nx=True, ex=gap):
        return False
    if not user.is_local() and not _remote_budget(redis_client, user):
        return False   # their server's day's budget is spent: the daily recheck comes to them
    tasks_pkg.task_selector('verify_links', user_id=user.id)
    return True


@celery.task
def recheck_profile_links():
    """Daily: the people whose field links were last checked a week ago or never, at most RECHECK_DAILY local people and
    as many remote ones, so neither can crowd out the other."""
    with current_app.app_context():
        due = utcnow() - RECHECK_AFTER
        for where in (User.ap_id.is_(None), User.ap_id.isnot(None)):
            rows = (db.session.query(UserExtraField.user_id)
                    .join(User, User.id == UserExtraField.user_id)
                    .filter(where, User.deleted.is_(False), User.banned.is_(False),
                            UserExtraField.text.ilike('%http%'),
                            or_(UserExtraField.checked_at.is_(None), UserExtraField.checked_at < due))
                    .group_by(UserExtraField.user_id)
                    # the longest unchecked first, so the same few people cannot take every day's places
                    .order_by(func.min(func.coalesce(UserExtraField.checked_at, datetime(1970, 1, 1))))
                    .limit(RECHECK_DAILY).all())
            for (user_id,) in rows:
                tasks_pkg.task_selector('verify_links', user_id=user_id)


def federate_profile(user) -> None:
    """Send the person's profile out again (an `Update` of the Person) and check its links, after an edit of what the
    actor document carries. Call it once the edit is committed. A remote or not-yet-federating account sends no Update.
    """
    if user.is_local():
        queue_person_update(user)
        queue_link_check(user)
