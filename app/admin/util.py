import json
import os
from typing import List, Tuple

import boto3
import httpx
from flask import current_app, render_template
from flask_babel import _
from sqlalchemy import text

from app.extensions import db, celery
from app.payments.core import end_subscriptions_of
from app.activitypub.signature import default_context, send_post_request
from app.community.subscribe import do_subscribe
from app.community.util import search_for_community
from app.constants import POST_TYPE_IMAGE
from app.federation_urls import activity_id
from app.storefront import acting_as_primary, federating_base, home_storefront, hosted_instance_ids, storefront_host, \
    storefront_url
from app.email import from_header, mail_name, send_email
from app.models import User, Community, Instance, CommunityMember, Post, Topic
from app.utils import gibberish, topic_tree, get_request, store_files_in_s3, ensure_directory_exists, guess_mime_type, \
    get_task_session, patch_db_session, sanitize_svg_bytes, remote_instance_software, sql_file
from app.url_checks import canonical_host
from app.capped_fetch import MEDIA_MAX_BYTES, MEDIA_MAX_SECONDS, PAGE_MAX_BYTES
import shutil


def unsubscribe_from_everything_then_delete(user_id):
    if current_app.debug:
        unsubscribe_from_everything_then_delete_task(user_id)
    else:
        unsubscribe_from_everything_then_delete_task.delay(user_id)


@celery.task
def unsubscribe_from_everything_then_delete_task(user_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user = db.session.get(User, user_id)
                # Everything below is inside this guard. The delete and the
                # UPDATE used to sit outside it, so a user already gone when
                # the task ran -- two admins pressing Delete, or a retry --
                # raised AttributeError: 'NoneType' object has no attribute
                # 'delete_dependencies'.
                if user:
                    # unsubscribe
                    communities = CommunityMember.query.filter_by(user_id=user_id).all()
                    for membership in communities:
                        community = db.session.get(Community, membership.community_id)
                        unsubscribe_from_community(community, user)

                    # federate deletion of account
                    if user.is_local():
                        instances = Instance.query.filter(Instance.dormant == False, Instance.gone_forever == False).all()
                        payload = {
                            "@context": default_context(),
                            "actor": user.public_url(),
                            "id": activity_id('delete', user),
                            "object": user.public_url(),
                            "to": [
                                "https://www.w3.org/ns/activitystreams#Public"
                            ],
                            "type": "Delete"
                        }
                        hosted = hosted_instance_ids()
                        for instance in instances:
                            if instance.inbox and instance.online() and instance.id not in hosted:  # nothing goes to a domain of our own
                                send_post_request(instance.inbox, payload, user.private_key, f"{user.public_url()}#main-key")

                    end_subscriptions_of(user)
                    user.delete_dependencies()
                    db.session.execute(text('UPDATE "user" SET deleted = true, banned = true WHERE id = :user_id'), {'user_id': user.id})
                    session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def unsubscribe_from_community(community, user):
    if community.instance.gone_forever:
        return
    if community.is_local():
        return   # one of our own domains: its membership row goes, no Leave is sent to ourselves
    if not user.is_local():
        return   # a remote account follows from its own server: no Follow of ours to undo

    undo_id = activity_id('undo', user)
    follow = {
        "actor": user.public_url(),
        "to": [community.public_url()],
        "object": community.public_url(),
        "type": "Follow",
        "id": activity_id('follow', user)
    }
    undo = {
        'actor': user.public_url(),
        'to': [community.public_url()],
        'type': 'Undo',
        'id': undo_id,
        'object': follow
    }
    send_post_request(community.ap_inbox_url, undo, user.private_key, user.public_url() + '#main-key')


def topics_for_form(current_topic: int) -> List[Tuple[int, str]]:
    """The parents `current_topic` may be given, which is every topic but its own
    subtree.

    D1307. This skipped `current_topic` itself and then walked into its children
    anyway, so the edit form OFFERED a topic its own child as a parent. Choosing
    it wrote a cycle -- each of the two the other's parent -- and `Topic.path()`
    walks parents until it reaches None, so it never returned. `topic_tree` roots
    on `parent_id is None`, so both topics also vanished from the topics screen
    and from the menu, leaving nothing to undo it with. A `SelectField` validates
    its choices, so withdrawing the offer is also what refuses the POST.
    """
    result = [(-1, _('None'))]
    topics = topic_tree()
    for topic in topics:
        if topic['topic'].id == current_topic:
            continue
        result.append((topic['topic'].id, topic['topic'].name))
        if topic['children']:
            result.extend(topics_for_form_children(topic['children'], current_topic, 1))
    return result


def topics_for_form_children(topics, current_topic: int, depth: int) -> List[Tuple[int, str]]:
    result = []
    for topic in topics:
        if topic['topic'].id == current_topic:
            continue
        result.append((topic['topic'].id, '--' * depth + ' ' + topic['topic'].name))
        if topic['children']:
            result.extend(topics_for_form_children(topic['children'], current_topic, depth + 1))
    return result


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def move_community_images_to_here(community_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                db.session.execute(text(
                    'UPDATE "post" SET instance_id = 1, ap_create_id = null, ap_announce_id = null WHERE community_id = :community_id'),
                                   {'community_id': community_id})
                db.session.execute(text(
                    'UPDATE "post_reply" SET instance_id = 1, ap_create_id = null, ap_announce_id = null WHERE community_id = :community_id'),
                                   {'community_id': community_id})
                db.session.commit()
                server_name = current_app.config['SERVER_NAME']
                db.session.execute(text(f"""
                    UPDATE "post"
                    SET ap_id = 'https://{server_name}/post/' || id
                    WHERE community_id = :community_id
                """), {'community_id': community_id})

                db.session.execute(text(f"""
                    UPDATE "post_reply"
                    SET ap_id = 'https://{server_name}/comment/' || id
                    WHERE community_id = :community_id
                """), {'community_id': community_id})
                db.session.commit()

                post_ids = list(db.session.execute(text(
                    'SELECT id FROM "post" WHERE type = :post_type AND community_id = :community_id AND deleted is false AND image_id is not null'),
                                                   {'post_type': POST_TYPE_IMAGE, 'community_id': community_id}).scalars())

                if store_files_in_s3():
                    extra_args = {}
                    if current_app.config.get('S3_STORAGE_CLASS'):
                        extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                    if current_app.config.get('S3_PUBLIC_ACL'):
                        extra_args['ACL'] = 'public-read'
                    boto3_session = boto3.session.Session()
                    s3 = boto3_session.client(
                        service_name='s3',
                        region_name=current_app.config['S3_REGION'],
                        endpoint_url=current_app.config['S3_ENDPOINT'],
                        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                    )
                    for post_id in post_ids:
                        post = db.session.get(Post, post_id)
                        if post.image.source_url and not post.image.source_url.startswith(
                                f"https://{current_app.config['S3_PUBLIC_URL']}"):
                            if post.image.source_url.startswith('app/static/media'):
                                if os.path.isfile(post.image.source_url):
                                    content_type = guess_mime_type(post.image.source_url)
                                    extra_args['ContentType'] = content_type
                                    new_path = post.image.source_url.replace('app/static/media/', "")
                                    s3.upload_file(post.image.source_url, current_app.config['S3_BUCKET'], new_path,
                                                   ExtraArgs=extra_args)
                                    os.unlink(post.image.source_url)
                                    post.image.source_url = f"https://{current_app.config['S3_PUBLIC_URL']}/{new_path}"
                                    db.session.commit()
                            else:
                                # download the image to app/static/tmp
                                response = None
                                try:
                                    # Download the image
                                    response = get_request(post.image.source_url, max_bytes=MEDIA_MAX_BYTES,
                                                           max_seconds=MEDIA_MAX_SECONDS, retry=True)   # Celery task
                                    if response.status_code == 200:
                                        content_type = response.headers.get('content-type')
                                        if content_type and content_type.startswith('image'):
                                            # Generate file extension from mime type
                                            if ';' in content_type:
                                                content_type_parts = content_type.split(';')
                                                content_type = content_type_parts[0]
                                            # `str.split('/')` always returns a
                                            # non-empty list, so the `else` that
                                            # stood here -- deriving the
                                            # extension from the url instead --
                                            # could never run. Removed rather
                                            # than left to look like a fallback.
                                            content_type_parts = content_type.split('/')
                                            file_extension = '.' + content_type_parts[-1]
                                            if file_extension == '.jpeg':
                                                file_extension = '.jpg'

                                            # A remote SVG must be sanitized before it is
                                            # re-hosted under our own name. content_type is
                                            # 'image/svg+xml' here, so file_extension is
                                            # '.svg+xml' and guess_mime_type gives it back as
                                            # 'image/svg+xml' when it is uploaded -- it really
                                            # is served as an SVG from our bucket. An SVG we
                                            # cannot sanitize is skipped: the ValueError is
                                            # caught by the handler below, which logs and moves
                                            # on to the next post, the same as a failed
                                            # download. The post keeps pointing at the remote
                                            # URL, which is where it pointed already.
                                            image_bytes = response.content
                                            if 'svg' in content_type:
                                                image_bytes = sanitize_svg_bytes(image_bytes)

                                            # Save to a temporary file first
                                            new_filename = gibberish(15)
                                            tmp_directory = 'app/static/tmp'
                                            ensure_directory_exists(tmp_directory)
                                            tmp_file = os.path.join(tmp_directory, new_filename + file_extension)
                                            with open(tmp_file, 'wb') as f:
                                                f.write(image_bytes)
                                            response.close()

                                            # Upload to S3
                                            content_type = guess_mime_type(tmp_file)
                                            extra_args = {'ContentType': content_type}
                                            if current_app.config.get('S3_STORAGE_CLASS'):
                                                extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                                            if current_app.config.get('S3_PUBLIC_ACL'):
                                                extra_args['ACL'] = 'public-read'
                                            new_path = f"posts/{new_filename[0:2]}/{new_filename[2:4]}/{new_filename}{file_extension}"
                                            s3.upload_file(tmp_file, current_app.config['S3_BUCKET'], new_path,
                                                           ExtraArgs=extra_args)

                                            # Delete temporary file
                                            os.unlink(tmp_file)

                                            # Update post.image.source_url with the S3 url
                                            post.image.source_url = f"https://{current_app.config['S3_PUBLIC_URL']}/{new_path}"
                                            db.session.commit()
                                except Exception as e:
                                    # Close the response before moving on. Every way out of
                                    # the try above that is not the success path lands here --
                                    # a failed download, a failed upload, and the SVG we
                                    # refused to sanitize -- and none of them had reached the
                                    # response.close() on the success path, so each one leaked
                                    # a pooled connection. get_request may itself have raised,
                                    # hence the None guard.
                                    current_app.logger.error(f"Error downloading image for post {post_id}: {str(e)}")
                                    if response is not None:
                                        response.close()
                                    continue
                else:
                    # the files are named on the community's domain, which the move made the primary domain (C3)
                    base = federating_base(db.session.get(Community, community_id).home_domain())
                    for post_id in post_ids:
                        post = db.session.get(Post, post_id)
                        if post.image.source_url and not post.image.source_url.startswith(f"{current_app.config['SERVER_URL']}"):
                            if post.image.source_url.startswith('app/static/media'):
                                # If it's already on this server but doesn't have SERVER_NAME in the URL, just update the URL
                                if os.path.isfile(post.image.source_url):
                                    new_path = f"static/media/{post.image.source_url.replace('app/static/media/', '')}"
                                    post.image.source_url = f"{base}/{new_path}"
                                    db.session.commit()
                            else:
                                # Download the image to app/static/tmp, then move to app/static/media
                                response = None
                                try:
                                    # Download the image
                                    response = get_request(post.image.source_url, max_bytes=MEDIA_MAX_BYTES,
                                                           max_seconds=MEDIA_MAX_SECONDS, retry=True)   # Celery task
                                    if response.status_code == 200:
                                        content_type = response.headers.get('content-type')
                                        if content_type and content_type.startswith('image'):
                                            # Generate file extension from mime type
                                            if ';' in content_type:
                                                content_type_parts = content_type.split(';')
                                                content_type = content_type_parts[0]
                                            # `str.split('/')` always returns a
                                            # non-empty list, so the `else` that
                                            # stood here -- deriving the
                                            # extension from the url instead --
                                            # could never run. Removed rather
                                            # than left to look like a fallback.
                                            content_type_parts = content_type.split('/')
                                            file_extension = '.' + content_type_parts[-1]
                                            if file_extension == '.jpeg':
                                                file_extension = '.jpg'

                                            # As above: a remote SVG is sanitized before it is
                                            # re-hosted, and one we cannot sanitize is skipped
                                            # rather than stored. This branch's handler only
                                            # catches httpx.HTTPError, so the ValueError is
                                            # caught here instead -- letting it out would abort
                                            # the whole task and roll back the posts already
                                            # moved.
                                            image_bytes = response.content
                                            if 'svg' in content_type:
                                                try:
                                                    image_bytes = sanitize_svg_bytes(image_bytes)
                                                except ValueError as e:
                                                    current_app.logger.error(
                                                        f"Could not sanitize SVG for post {post_id}: {e}")
                                                    response.close()
                                                    continue

                                            # Save to a temporary file first
                                            new_filename = gibberish(15)
                                            tmp_directory = 'app/static/tmp'
                                            ensure_directory_exists(tmp_directory)
                                            tmp_file = os.path.join(tmp_directory, new_filename + file_extension)
                                            with open(tmp_file, 'wb') as f:
                                                f.write(image_bytes)
                                            response.close()

                                            # Now move to the proper directory
                                            directory = 'app/static/media/posts/' + new_filename[0:2] + '/' + new_filename[2:4]
                                            ensure_directory_exists(directory)
                                            final_place = os.path.join(directory, new_filename + file_extension)

                                            # Move file from tmp to final location
                                            shutil.move(tmp_file, final_place)

                                            # Update the post image source_url
                                            new_path = f"static/media/posts/{new_filename[0:2]}/{new_filename[2:4]}/{new_filename}{file_extension}"
                                            post.image.source_url = f"{base}/{new_path}"
                                            db.session.commit()
                                except httpx.HTTPError as e:
                                    # As above: close before moving on. This handler is
                                    # narrower than the S3 branch's, so it only sees a failed
                                    # download, but it leaked the same way.
                                    current_app.logger.error(f"Error downloading image for post {post_id}: {str(e)}")
                                    if response is not None:
                                        response.close()
                                    continue
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def switch_to_silenced(instance_id):
    db.session.execute(text('UPDATE "community" SET show_all = false, show_popular = false, topic_id = null WHERE instance_id = :instance_id'),
                       {'instance_id': instance_id})


def switch_to_unsilenced(instance_id, trusted: bool):
    db.session.execute(
        text('UPDATE "community" SET show_all = true, show_popular = :show_popular WHERE instance_id = :instance_id'),
        {'show_popular': trusted, 'instance_id': instance_id})


def serialize_topic_tree(topic_tree_data):
    """Convert topic tree data to JSON-serializable format."""
    result = []
    for item in topic_tree_data:
        result.append(serialize_topic_node(item))
    return result


def serialize_topic_node(node):
    """Convert a topic node to JSON-serializable format."""
    topic = node['topic']
    return {
        'id': topic.id,
        'machine_name': topic.machine_name,
        'name': topic.name,
        'num_communities': topic.num_communities,
        'parent_id': topic.parent_id,
        'show_posts_in_children': topic.show_posts_in_children,
        'countries': list(topic.countries) if topic.countries else [],
        'communities': [community.lemmy_link() for community in topic.communities.all() if not (community.local_only or community.private)],
        'children': serialize_topic_tree(node['children'])
    }


def create_topic_and_children(topic_data, parent_new_topic):
    """Recursively create a topic and its children, including adding communities."""

    new_topic = Topic(
        machine_name=topic_data['machine_name'],
        name=topic_data['name'],
        num_communities=0,  # Will be updated later
        parent_id=None,     # Will be updated later
        show_posts_in_children=topic_data.get('show_posts_in_children', False),
        countries=topic_data.get('countries', []) or []
    )

    db.session.add(new_topic)
    db.session.flush()  # Get the topic ID assigned

    new_topic.parent_id = parent_new_topic.id if parent_new_topic else None

    if current_app.debug:
        process_topic_communities(topic_data, new_topic.id)
    else:
        process_topic_communities.delay(topic_data, new_topic.id)

    # Recursively create child topics and communities
    for child_data in topic_data.get('children', []):
        create_topic_and_children(child_data, new_topic)

    db.session.commit()


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def process_topic_communities(topic_data, topic_id):
    """Process communities for a topic, subscribing to unknown ones."""

    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                communities_links = topic_data.get('communities', [])
                if not communities_links:
                    return

                for community_link in communities_links:
                    try:
                        community = search_for_community(community_link, retry=True)   # a Celery task (D738)
                    except Exception:
                        community = None

                    if community is not None:
                        existing_membership = session.query(CommunityMember).filter_by(community_id=community.id, user_id=1).first()

                        if existing_membership is None:
                            if current_app.debug:
                                do_subscribe(community.ap_id, 1, admin_preload=True)
                            else:
                                do_subscribe.delay(community.ap_id, 1, admin_preload=True)

                        # Assign community to topic
                        community.topic_id = topic_id
                        session.execute(text('UPDATE "topic" SET num_communities = num_communities + 1 WHERE id = :topic_id'), {
                            'topic_id': topic_id
                        })
                        session.commit()
                    else:
                        current_app.logger.warning(f"Community {community_link} not found, skipping")
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def directory_candidates(accounts, domain: str, minimum_statuses: int, minimum_followers: int,
                         exclude_bots: bool, limit: int) -> Tuple[List[str], dict]:
    """Filter Mastodon /api/v1/directory entries into handles worth following.

    Returns (handles, stats). `handles` is capped at `limit`; `stats` counts
    everything seen so a dry run can report why accounts were skipped.

    Mastodon returns `acct` as a BARE username for accounts local to the queried
    instance, so the domain has to be appended -- an unqualified handle is one
    search_for_user cannot resolve, which fails silently as "nothing happened".
    """
    stats = {'seen': 0, 'below_minimum_statuses': 0, 'below_minimum_followers': 0,
             'bots': 0, 'malformed': 0, 'candidates': 0}
    handles = []

    for entry in accounts:
        stats['seen'] += 1

        acct = entry.get('acct') if isinstance(entry, dict) else None
        if not acct or not isinstance(acct, str):
            stats['malformed'] += 1
            continue
        if exclude_bots and entry.get('bot'):
            stats['bots'] += 1
            continue
        if (entry.get('statuses_count') or 0) < minimum_statuses:
            stats['below_minimum_statuses'] += 1
            continue
        if (entry.get('followers_count') or 0) < minimum_followers:
            stats['below_minimum_followers'] += 1
            continue

        stats['candidates'] += 1
        handles.append(acct if '@' in acct else f'{acct}@{domain}')

    return handles[:limit], stats


DIRECTORY_PAGE_SIZE = 80


def fetch_mastodon_directory(remote_url: str, max_pages: int = 20) -> List[dict]:
    """Page Mastodon's public profile directory, returning the raw entries.

    /api/v1/directory is opt-in twice over -- the instance enables it and each
    account chooses to appear -- so it lists only accounts that consented to be
    discoverable. `order=active` puts recently-active accounts first.

    max_pages is a hard stop. A large instance, or one that keeps returning full
    pages, must not be able to hold this loop open indefinitely.
    """
    accounts: List[dict] = []

    for page in range(max_pages):
        params = {'local': 'true', 'order': 'active',
                  'limit': str(DIRECTORY_PAGE_SIZE), 'offset': str(page * DIRECTORY_PAGE_SIZE)}
        response = get_request(f'{remote_url}/api/v1/directory', params=params, max_bytes=PAGE_MAX_BYTES)
        try:
            entries = response.json()
        finally:
            response.close()

        if not isinstance(entries, list) or not entries:
            break

        accounts.extend(entries)

        if len(entries) < DIRECTORY_PAGE_SIZE:
            break

    return accounts


# The sections of a ban list whose entries are names, as the ban lists export writes them; banned_tags is the other.
BAN_LIST_NAME_SECTIONS = ('allowed_instances', 'banned_instances', 'banned_domains', 'banned_users')
# The sections whose names are hosts, compared by instance_banned/instance_allowed and the Domain lookups in
# canonical_host's spelling.
BAN_LIST_HOST_SECTIONS = ('allowed_instances', 'banned_instances', 'banned_domains')
# Every name lands in a 255- or 256-character column, which Postgres refuses to overflow rather than truncating.
BAN_LIST_NAME_MAX_LENGTH = 255


def _is_ban_list_name(entry) -> bool:
    return isinstance(entry, str) and 0 < len(entry) <= BAN_LIST_NAME_MAX_LENGTH


def _is_ban_list_tag(entry) -> bool:
    if not isinstance(entry, dict) or not _is_ban_list_name(entry.get('name')):
        return False
    display_as = entry.get('display_as')
    return display_as is None or _is_ban_list_name(display_as)


def ban_list_entries(contents: str | bytes) -> dict | None:
    """An uploaded ban list's entries, or None when the file is not a ban list: not UTF-8, not JSON, nested past the
    decoder's stack, or not a JSON object at the top.

    Otherwise a dict holding every section, each a list in file order of the entries shaped as the ban lists export
    writes them: names that are non-empty strings that fit their column, and for banned_tags objects with such a
    name and a display_as that is one too or null (absent reads as null). Anything else -- a section that is not a
    list, an entry of another shape -- is skipped, so one bad entry no longer fails the import of the rest. A host
    (an instance or domain entry) is in canonical_host's spelling, the one every ban lookup compares: [0:0::1] and
    ::1 are one address.
    """
    if isinstance(contents, bytes):
        try:
            contents = contents.decode('utf-8')
        except UnicodeDecodeError:
            return None
    try:
        contents_json = json.loads(contents)
    except (ValueError, RecursionError):
        return None
    if not isinstance(contents_json, dict):
        return None

    def section(key, well_formed):
        value = contents_json.get(key)
        return [entry for entry in value if well_formed(entry)] if isinstance(value, list) else []

    entries = {key: section(key, _is_ban_list_name) for key in BAN_LIST_NAME_SECTIONS}
    for key in BAN_LIST_HOST_SECTIONS:
        entries[key] = [canonical_host(entry) for entry in entries[key]]
    entries['banned_tags'] = [{'name': tag['name'], 'display_as': tag.get('display_as')}
                              for tag in section('banned_tags', _is_ban_list_tag)]
    return entries
def get_mass_ban_ids(to_ban):
    if not to_ban:
        return []   # a list, as below: get_auto_ban_instance_ids hands it to IN (), which refused '' (a 500)
    to_ban = to_ban.strip()

    results = []
    results.append(to_ban.split('\n'))
    results.append(to_ban.split(','))
    results.append(to_ban.split(' '))

    results = [[item.strip() for item in lst if item and item.strip()] for lst in results]  # remove empty elements from all lists

    return max(results, key=len)    # return longest list


def get_auto_ban_instance_ids(domains):
    domains = get_mass_ban_ids(domains)     # written for account lists, but it splits a list of domains just as well
    return [instance.id for instance in Instance.query.filter(Instance.domain.in_(domains))]


@celery.task
def email_old_silent_voters_report(user_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            user = session.get(User, user_id)
            if user is None or not user.email:
                return
            rows = session.execute(text(sql_file('old_voters_by_community'))).all()
            # mail to one account names its home domain, where its links land (spec §3.2), as send_email's own do
            with home_storefront(user):
                context = dict(user=user, rows=rows, domain=storefront_host(), server_url=storefront_url())
                # named as the admin's home domain names itself (mail_name), not the shared Site row
                send_email(_('[%(name)s] Old silent voters report', name=mail_name(user)),
                           sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
                           recipients=[user.email],
                           text_body=render_template('email/old_silent_voters.txt', **context),
                           html_body=render_template('email/old_silent_voters.html', **context))
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
