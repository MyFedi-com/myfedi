"""Posts members write on Bluesky, outside PieFed.

Such a post becomes the member's own microblog post here when the connection brings them in (`import_own`). It is made
by app.shared.post.make_post, so it federates by ActivityPub, but it is not copied to the member's connected accounts. A
`social_crosspost` row (progress `imported`) ties it to its record, so that a delete on either side deletes the other.
Replies written there are not brought in.

They come from the stream (app.atproto.ingest) or, when it may not replay them, from `catch_up`, which reads the
account's own server and takes only what was written since the member switched this on (`import_since`).

A record PieFed wrote itself is never brought back: its copy row names it (`remote_id`, or `progress.rkey` while the
copy is being made), and an identity's other records have rows of their own. Its key is kept after the post and that row
are purged (AtprotoOwnPost), as is that of a post brought in, so neither comes back.
"""
import contextlib
from datetime import datetime, timezone

import redis
from flask import current_app, g

import app.extensions as app_pkg
from app.clock import utcnow
from app.extensions import celery, db
from app.activitypub.util import find_microblogging_community
from app.atproto import actors, names
from app.atproto.records import web_url
from app.atproto.resolve import did_document, pds_of
from app.connections import ServiceError
from app.connections.http import call
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_LINK, SRC_API
from app.models import Language, Post, Site
from app.tables.connections import AtprotoOwnPost, AtprotoRecord, SocialConnection, SocialCrosspost
from app.shared.post import delete_post, make_post
from app.utils import Authorised, get_task_session, patch_db_session

POST = 'app.bsky.feed.post'
NSFW = {'porn', 'sexual', 'nudity', 'graphic-media'}
MAX_ALBUM = 4
PAGE = 100
LOCK = 'atproto:import:'
LOCK_SECONDS = 120


def importing(did: str) -> SocialConnection | None:
    """The member's connection that brings in what this account writes elsewhere: the identity first."""
    return SocialConnection.query.filter_by(service='bluesky', remote_id=did, import_own=True).order_by(
        SocialConnection.is_identity.desc(), SocialConnection.id).first()


def made_here(did: str, rkey: str) -> bool:
    """A record PieFed wrote or brought in already: a copy (made, or being made under this key), an identity's record, or
    one whose post here is gone."""
    uri = f'at://{did}/{POST}/{rkey}'
    if SocialCrosspost.query.filter_by(remote_id=uri).first() is not None or \
            AtprotoRecord.query.filter_by(uri=uri, direction='out').first() is not None:
        return True
    connections = db.session.query(SocialConnection.id).filter_by(service='bluesky', remote_id=did)
    if AtprotoOwnPost.query.filter(AtprotoOwnPost.connection_id.in_(connections),
                                   AtprotoOwnPost.rkey == rkey).first() is not None:
        return True
    return SocialCrosspost.query.filter(SocialCrosspost.connection_id.in_(connections),
                                        SocialCrosspost.progress['rkey'].as_string() == rkey).first() is not None


def shape(did: str, record: dict) -> tuple[int, dict, list | None]:
    """What make_post takes for the record: its type, its input, and its pictures as an album (two or more)."""
    text = str(record.get('text') or '')
    embed = record.get('embed') if isinstance(record.get('embed'), dict) else {}
    if embed.get('$type') == 'app.bsky.embed.recordWithMedia':
        embed = embed.get('media') if isinstance(embed.get('media'), dict) else {}
    langs = record.get('langs')
    language = Language.query.filter_by(code=langs[0]).first() if isinstance(langs, list) and langs and \
        isinstance(langs[0], str) else None
    fields = {'title': '', 'body': text, 'url': None, 'nsfw': bool(actors.self_labels(record) & NSFW),
              'ai_generated': False, 'notify_author': True, 'language_id': language.id if language else None,
              'local_only': False, 'crosspost_to': []}   # a copy would go straight back to Bluesky
    pictures = []
    if embed.get('$type') == 'app.bsky.embed.images':
        pds = pds_of(did_document(did))
        for image in (embed.get('images') or [])[:MAX_ALBUM]:
            url = actors.blob_url(pds, did, image.get('image')) if isinstance(image, dict) else None
            if url:
                pictures.append({'url': url, 'alt_text': str(image.get('alt') or '')[:1500]})
    if len(pictures) > 1:
        return POST_TYPE_GALLERY, fields, pictures
    if pictures:
        fields.update(url=pictures[0]['url'], image_alt_text=pictures[0]['alt_text'])
        return POST_TYPE_IMAGE, fields, None
    external = embed.get('external') if embed.get('$type') == 'app.bsky.embed.external' else None
    if isinstance(external, dict) and str(external.get('uri', '')).startswith(('https://', 'http://')):
        fields['url'] = external['uri']
        return POST_TYPE_LINK, fields, None
    return POST_TYPE_ARTICLE, fields, None


def imported(did: str, rkey: str, record: dict) -> Post | None:
    """A post the member's account wrote outside PieFed, as the member's own microblog post: the post, or None when
    it is not brought in (a reply, a connection that does not bring posts in, one of PieFed's own). Each record has a
    lock of its own, since the stream and a catch-up may bring the same one at once: the second leaves it to the
    first."""
    connection = importing(did)
    if connection is None or record.get('reply') or not names.RKEY.fullmatch(rkey):
        return None
    lock = app_pkg.redis_client.lock(f'{LOCK}at://{did}/{POST}/{rkey}', timeout=LOCK_SECONDS)
    if not lock.acquire(blocking=False):
        return None
    try:
        return None if made_here(did, rkey) else _bring_in(connection, did, rkey, record)
    finally:
        with contextlib.suppress(redis.exceptions.LockError):   # it outlived LOCK_SECONDS: another may hold it now
            lock.release()


def _bring_in(connection: SocialConnection, did: str, rkey: str, record: dict) -> Post | None:
    """Make the post and its copy row, for `imported`, which holds the record's lock."""
    member = connection.user
    if member is None or member.banned or member.deleted:
        return None
    community = find_microblogging_community(member.home_domain())
    if g.get('site') is None:   # a worker has no request, and make_post reads the site as a request does
        g.site = db.session.get(Site, 1)
    kind, fields, album = shape(did, record)
    try:
        _user_id, post = make_post(fields, community, kind, SRC_API, Authorised(member), album=album)
    except Exception as refused:   # what make_post refuses for the member (a banned domain, a rate limit)
        current_app.logger.info(f'atproto: post {did}/{rkey} not brought in: {refused}')
        return None
    uri = f'at://{did}/{POST}/{rkey}'
    db.session.add(SocialCrosspost(post_id=post.id, connection_id=connection.id, service='bluesky',
                                   variant=connection.variant, state='sent', remote_id=uri, remote_url=web_url(uri),
                                   progress={'imported': True}))
    db.session.merge(AtprotoOwnPost(connection_id=connection.id, rkey=rkey))
    db.session.commit()
    return post


def written_at(record: dict) -> datetime | None:
    """When the record says it was written, in UTC as the database keeps times; None when it does not say, or names a
    time still to come."""
    try:
        moment = datetime.fromisoformat(str(record.get('createdAt')).replace('Z', '+00:00'))
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else None
    except (ValueError, OverflowError):
        return None
    return moment if moment is not None and moment <= utcnow() else None


def catch_up(did: str, limit: int) -> int:
    """Bring in what the account wrote that the stream may not replay: its latest `limit` posts written since the member
    switched the import on, oldest first, so that they keep their order here. They are looked for among the account's
    latest PAGE records, the most a server lists at once. How many were brought in."""
    connection = importing(did)
    if connection is None or connection.import_since is None:
        return 0
    since, missed = connection.import_since, []
    answer = call('GET', f'{pds_of(did_document(did))}/xrpc/com.atproto.repo.listRecords',
                  params={'repo': did, 'collection': POST, 'limit': PAGE}).json()
    for item in answer.get('records') or []:
        record = item.get('value') if isinstance(item, dict) else None
        uri = item.get('uri') if isinstance(item, dict) else None
        if not isinstance(record, dict) or not isinstance(uri, str) or record.get('reply'):
            continue
        written, rkey = written_at(record), uri.rsplit('/', 1)[-1]
        if written is not None and written >= since and not made_here(did, rkey):
            missed.append((rkey, record))
    return sum(imported(did, rkey, record) is not None for rkey, record in reversed(missed[:limit]))


@celery.task
def catch_up_task(did: str, limit: int) -> None:
    """`catch_up` in a worker; a failure is logged and not retried."""
    session = get_task_session()
    try:
        with patch_db_session(session):
            try:
                catch_up(did, limit)
            except ServiceError as failure:
                current_app.logger.info(f'atproto: catch-up of {did} failed: {failure.message}')
    finally:
        session.close()


def catch_up_later(did: str, limit: int) -> None:
    """Hand a catch-up to a worker (the consumer never waits on another server)."""
    if current_app.debug:
        catch_up_task(did, limit)
    else:
        catch_up_task.delay(did, limit)


def deleted(did: str, rkey: str) -> bool:
    """The member deleted on Bluesky a post brought in from there: it goes here too. Whether it was one."""
    row = SocialCrosspost.query.filter_by(remote_id=f'at://{did}/{POST}/{rkey}', service='bluesky').first()
    if row is None or not (row.progress or {}).get('imported') or row.post is None:
        return False
    row.state = 'deleted'   # gone there already: the delete here must send nothing back
    db.session.commit()
    if not row.post.deleted:
        delete_post(row.post_id, True, SRC_API, Authorised(row.post.author))
    return True
