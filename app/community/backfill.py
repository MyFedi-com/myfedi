"""Filling a newly found community with its moderators and its latest posts."""
from flask import current_app
from sqlalchemy import desc, text
# D1432. This was `from psycopg2 import IntegrityError`, which is NOT the class
# SQLAlchemy raises: a duplicate key arrives as `sqlalchemy.exc.IntegrityError`,
# whose MRO is DatabaseError -> DBAPIError -> StatementError -> SQLAlchemyError,
# with no psycopg2 ancestor at all. So neither `except IntegrityError` below ever
# fired, and a second backfill of the same community -- a search and an Announce
# arriving together -- aborted at the outer `except Exception: rollback; raise`,
# which is the community-half-filled failure those handlers were written to
# prevent.
from sqlalchemy.exc import IntegrityError
from time import sleep

from app.activitypub.fetch import remote_object_to_json
from app.activitypub.objects import host_of
from app.activitypub.util import create_post, find_actor_or_create, find_language_or_create
from app.activitypub.addressing import activitypub_visibility
from app.domain_config import any_domain
from app.extensions import celery
from app.models import Community, CommunityMember, markdown_source, Post, PostReply, User
from app.ap_values import _as_dict, _as_url, language_from_ap, parse_ap_published
from app.shared.new_content import new_reply
from app.utils import allowlist_html, can_create_post, can_create_post_reply, get_task_session, gibberish, \
    html_to_text, markdown_to_html, patch_db_session


BACKFILL_ITEMS = 50
BACKFILL_MAX_PAGES = 10
BACKFILL_UNREADABLE = 'outbox unreadable'
BACKFILL_NO_OUTBOX = 'no outbox'


def _stored_object_id(announce, by_reference: bool):
    """The id of the post an outbox entry carries, without fetching it: the Announce's object url (PeerTube,
    a.gup.pe), the Announce's inner object's id (Lemmy), or a Create's object id (Castopod, WordPress)."""
    if not isinstance(announce, dict):
        return None
    obj = announce.get('object')
    if by_reference:
        return obj if isinstance(obj, str) else None
    if not isinstance(obj, dict):
        return None
    inner = obj.get('object')
    if isinstance(inner, str):
        return inner    # a Create whose object is a url
    if isinstance(inner, dict):
        return inner.get('id') if isinstance(inner.get('id'), str) else None
    return obj.get('id') if isinstance(obj.get('id'), str) else None


def _as_its_origin_serves_it(obj, served_by):
    """`obj` as the server named in its own id serves it, or None. An object read from a collection on the server
    of its id is that server's word already; one listed by any other server is fetched again from its id, so a
    community's server cannot put words in another server's objects. A copy that answers with another id is none."""
    if not isinstance(obj, dict) or not isinstance(obj.get('id'), str) or not host_of(obj['id']):
        return None
    if host_of(obj['id']) == host_of(served_by if isinstance(served_by, str) else ''):
        return obj
    fetched = remote_object_to_json(obj['id'])
    if isinstance(fetched, dict) and fetched.get('id') == obj['id']:
        return fetched
    return None


def _a_moderator_from_its_host(found, community):
    """`found`, the actor a moderator entry resolved to, when it may moderate `community`: a remote user on the
    community's own server. The entry's own host is checked before it is resolved, but the lookup can still answer
    with a local user (it finds a local address anywhere in the string) or with a community or feed."""
    if isinstance(found, User) and not found.is_local() and host_of(found.ap_profile_id) == host_of(community.ap_profile_id):
        return found
    return None


def _attributed_to_its_host(obj) -> bool:
    """Whether an object's author is on the server of its id, the only server that may speak for that author."""
    author = obj.get('attributedTo')
    return isinstance(author, str) and bool(host_of(author)) and host_of(author) == host_of(obj['id'])


def _walk_outbox_pages(first):
    """Fetch outbox pages from `first` along `next` until BACKFILL_ITEMS items or
    BACKFILL_MAX_PAGES pages, and return the first page with every page's items,
    or None when the first page answers nothing."""
    items, seen, url, first_page = [], set(), first, None
    while isinstance(url, str) and url not in seen and len(seen) < BACKFILL_MAX_PAGES \
            and len(items) < BACKFILL_ITEMS:
        seen.add(url)
        page = remote_object_to_json(url)
        if not isinstance(page, dict):
            break
        if first_page is None:
            first_page = page
        page_items = page.get('orderedItems')
        if not isinstance(page_items, list):
            break
        items.extend(page_items)
        url = page.get('next')
    if first_page is None or not isinstance(first_page.get('orderedItems'), list):
        return first_page
    return dict(first_page, orderedItems=items)


# The name it always had: a task queued before an update is run after it.
@celery.task(name='app.community.util.retrieve_mods_and_backfill')
def retrieve_mods_and_backfill(community_id: int, server, name, community_json=None, stop_at_known=False):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                community = session.get(Community, community_id)
                # A local community's moderators, outbox and featured posts are rows here already: never fetched
                # from ourselves (plan C4)
                if not community or community.is_local():
                    return

                is_peertube = is_guppe = is_wordpress = False
                mod = None
                if community.ap_profile_id == f"https://{server}/video-channels/{name}":
                    is_peertube = True
                elif community.ap_profile_id.startswith('https://ovo.st/club'):
                    is_guppe = True

                # get mods
                if community.ap_moderators_url:
                    # PERM-5: moderator is a power on this instance, so only the
                    # community's own host may say who holds it.
                    if host_of(community.ap_moderators_url) != host_of(community.ap_profile_id):
                        current_app.logger.warning(f'Not reading moderators of {community.ap_profile_id} '
                                                   f'from another host: {community.ap_moderators_url}')
                        mods_data = None
                    else:
                        mods_data = remote_object_to_json(community.ap_moderators_url)
                    # This is whatever the remote instance sent. A collection
                    # without a `type` was a KeyError that killed the backfill task
                    # -- the community was created and then never filled in -- and
                    # an earlier round added a membership test for it.
                    #
                    # D1397 took both keys further, because a membership test is
                    # not a type check: `mods_data` itself may be a string or a
                    # list, and `orderedItems` being a string iterated its
                    # CHARACTERS into find_actor_or_create one at a time.
                    if (mods_data and isinstance(mods_data, dict) and mods_data.get('type') == 'OrderedCollection'
                            and isinstance(mods_data.get('orderedItems'), list)):
                        for actor in mods_data['orderedItems']:
                            # PERM-5 for each entry too: the collection is the community's, but it can name anyone
                            if not isinstance(actor, str) or host_of(actor) != host_of(community.ap_profile_id):
                                current_app.logger.warning(f'Not making {actor} a moderator of '
                                                           f'{community.ap_profile_id}: another host')
                                continue
                            sleep(0.5)
                            found = _a_moderator_from_its_host(find_actor_or_create(actor, retry=True), community)
                            if found:
                                mod = found
                                existing_membership = session.query(CommunityMember).filter_by(community_id=community.id, user_id=mod.id).first()
                                if existing_membership:
                                    existing_membership.is_moderator = True
                                else:
                                    new_membership = CommunityMember(community_id=community.id, user_id=mod.id, is_moderator=True)
                                    session.add(new_membership)
                                try:
                                    session.commit()
                                except IntegrityError:
                                    session.rollback()

                elif community_json and 'attributedTo' in community_json:
                    mods = community_json['attributedTo']
                    if isinstance(mods, list):
                        for m in mods:
                            # D1397. `'type' in m` with no isinstance first, so a
                            # string element -- which is what `attributedTo` holds
                            # when a peer lists its moderators by url -- made this a
                            # substring test, and any url containing 'type'
                            # ('prototype', 'stereotype', '/type/1') then raised
                            # `TypeError: string indices must be integers` and ended
                            # the backfill. A url WITHOUT 'type' in it was silently
                            # skipped instead, though the two sibling readers of a
                            # list `attributedTo` (app/activitypub/util.py:4472,
                            # :4556) both accept one. Same shape as those two now.
                            if isinstance(m, str):
                                actor = m
                            elif isinstance(m, dict) and m.get('type') == 'Person':
                                actor = m.get('id')
                            else:
                                continue
                            if not isinstance(actor, str) or not actor:
                                continue
                            if host_of(actor) != host_of(community.ap_profile_id):  # PERM-5, as above
                                current_app.logger.warning(f'Not making {actor} a moderator of '
                                                           f'{community.ap_profile_id}: another host')
                                continue
                            found = _a_moderator_from_its_host(find_actor_or_create(actor, retry=True), community)
                            if found:
                                mod = found
                                existing_membership = session.query(CommunityMember).filter_by(community_id=community.id, user_id=mod.id).first()
                                if existing_membership:
                                    existing_membership.is_moderator = True
                                else:
                                    new_membership = CommunityMember(community_id=community.id, user_id=mod.id, is_moderator=True)
                                    session.add(new_membership)
                                try:
                                    session.commit()
                                except IntegrityError:
                                    session.rollback()
                if is_peertube:
                    community.restricted_to_mods = True
                session.commit()

                # only backfill nsfw if a domain shows nsfw communities (the storage rule)
                if (community.nsfw and not any_domain('enable_nsfw')) or \
                        (community.nsfl and not any_domain('enable_nsfl')):
                    return

                # download 50 old posts (with Celery, or just 2 without). A paginated outbox is
                # walked from `first` along `next` until 50 items or BACKFILL_MAX_PAGES pages (D173 follow-up)
                outcome = None
                if community.ap_outbox_url:
                    outbox_data = remote_object_to_json(community.ap_outbox_url)
                    if not outbox_data:
                        return BACKFILL_UNREADABLE
                    if 'totalItems' in outbox_data and outbox_data['totalItems'] == 0:
                        return
                    if 'first' in outbox_data:
                        outbox_data = _walk_outbox_pages(outbox_data['first'])
                        if not outbox_data:
                            return BACKFILL_UNREADABLE
                    max = 50
                    if current_app.debug:
                        max = 2
                    if 'type' in outbox_data and (outbox_data['type'] == 'OrderedCollection' or outbox_data['type'] == 'OrderedCollectionPage') and 'orderedItems' in outbox_data:
                        activities_processed = 0
                        for announce in outbox_data['orderedItems']:
                            # D1397. Every read below treats this entry as an
                            # object. A string element made `'object' in announce` a
                            # substring test and the subscript a TypeError, which
                            # ended the backfill for the whole community.
                            announce = _as_dict(announce)
                            if stop_at_known:
                                known_id = _stored_object_id(announce, is_peertube or is_guppe)
                                if known_id and Post.get_by_ap_id(known_id) is not None:
                                    break   # outboxes are newest first: everything after this is here already
                            activity = None
                            if is_peertube or is_guppe:
                                # `.get`, as the branch below tests for: an
                                # Announce without an `object` was a KeyError
                                # here, and one malformed entry in a remote
                                # outbox stopped the whole backfill.
                                if 'object' not in announce:
                                    continue
                                activity = remote_object_to_json(announce['object'])
                            elif 'object' in announce and 'object' in _as_dict(announce['object']):
                                activity = announce['object']['object']
                            elif 'type' in announce and announce['type'] == 'Create':
                                activity = announce['object']
                                is_wordpress = True
                            if not activity:
                                continue    # `return` here threw away every
                                            # entry after a malformed one
                            served_by = announce['object'] if is_peertube or is_guppe else community.ap_outbox_url
                            activity = _as_its_origin_serves_it(activity, served_by)
                            # A PeerTube video names its channel and account in a list; its channel's moderator,
                            # found above on the channel's own server, is the author of the videos on that server
                            credit_mod = is_peertube and mod is not None and activity is not None and \
                                host_of(activity.get('id')) == host_of(mod.ap_profile_id)
                            if activity is None or (not credit_mod and not _attributed_to_its_host(activity)):
                                current_app.logger.warning(f'Backfill of {community.ap_profile_id} skipped an entry '
                                                           f'its author\'s server does not vouch for')
                                continue
                            if credit_mod:
                                user = mod
                            elif 'attributedTo' in activity and isinstance(activity['attributedTo'], str):
                                user = find_actor_or_create(activity['attributedTo'], retry=True)
                                if not user:
                                    continue
                            else:
                                continue
                            if user.is_local():
                                continue
                            if not can_create_post(user, community):  # PERM-3: the inbound Create gate
                                current_app.logger.warning(f'Backfill of {community.ap_profile_id} skipped '
                                                           f'{activity.get("id")}: author may not post')
                                continue
                            if is_peertube or is_guppe:
                                request_json = {'id': f"https://{server}/activities/create/{gibberish(15)}", 'object': activity}
                            elif is_wordpress:
                                request_json = dict(announce, object=activity)
                            else:
                                request_json = dict(announce['object'], object=activity)
                            try:
                                post = create_post(True, community, request_json, user, announce['id'], backfill=True)
                            except Exception as e:
                                session.rollback()
                                # Log the error but continue processing other posts
                                print(f"Error creating post: {e}")
                                continue
                            if not session.is_active:
                                # create_post can swallow a failed flush (a PeerTube announce id longer than its
                                # column, say) and return None. Without this rollback the next entry's first query
                                # raised PendingRollbackError and ended the whole backfill with nothing stored.
                                session.rollback()
                                current_app.logger.warning(f'Backfill of {community.ap_profile_id} skipped '
                                                           f'{activity.get("id")}: it could not be stored')
                                continue
                            if post:
                                if 'published' in activity:
                                    # new_post dated and ranked the post by its arrival; date and rank it by when it
                                    # was published, or a backfilled channel sorts by ingestion order (hot = ranking).
                                    # An unreadable date keeps the arrival date rather than reaching the column raw.
                                    published = parse_ap_published(activity['published'])
                                    if published is not None:
                                        post.posted_at = published
                                        post.last_active = published
                                        post.ranking = post.post_ranking(post.score, published)
                                        post.ranking_scaled = int(post.ranking + community.scale_by())
                                    session.commit()

                                    # create post_replies based on activity['replies'], if it exists
                                    if 'replies' in activity and isinstance(activity['replies'], str):
                                        replies = remote_object_to_json(activity['replies'])
                                        if replies and 'type' in replies and replies['type'] == 'OrderedCollection' and 'orderedItems' in replies:
                                            for reply_data in replies['orderedItems']:
                                                # Everything below comes off the
                                                # wire: an entry with no id, and
                                                # one with no author, were each a
                                                # KeyError that killed the task.
                                                if not isinstance(reply_data, dict) or 'id' not in reply_data:
                                                    continue
                                                # Skip if reply already exists
                                                if session.query(PostReply).filter_by(ap_id=reply_data['id']).first():
                                                    continue
                                                reply_data = _as_its_origin_serves_it(reply_data, activity['replies'])
                                                if reply_data is None or not _attributed_to_its_host(reply_data):
                                                    continue

                                                # Refuse non-public replies, same policy as create_post_reply.
                                                # reply_data IS the object here (see the synthesised
                                                # reply_data['object'] below), so classify it directly rather
                                                # than a nested 'object' key that does not exist yet.
                                                if activitypub_visibility(reply_data) != 'public':
                                                    continue

                                                # Find the author of the reply
                                                if 'attributedTo' not in reply_data:
                                                    continue
                                                reply_author = find_actor_or_create(reply_data['attributedTo'], retry=True)
                                                if not reply_author or reply_author.is_local():
                                                    continue    # a reply of ours is a row here already, as a post is
                                                if not can_create_post_reply(reply_author, community):  # PERM-3
                                                    current_app.logger.warning(f'Backfill of {community.ap_profile_id} skipped '
                                                                               f'{reply_data["id"]}: author may not reply')
                                                    continue
                                                
                                                # Extract reply content
                                                body = body_html = ''
                                                if 'content' in reply_data:
                                                    if not (reply_data['content'].startswith('<p>') or reply_data['content'].startswith('<blockquote>')):
                                                        reply_data['content'] = '<p>' + reply_data['content'] + '</p>'
                                                    body_html = allowlist_html(reply_data['content'])
                                                    source_markdown = markdown_source(reply_data)  # D1346
                                                    if source_markdown is not None:
                                                        body = source_markdown
                                                        body_html = markdown_to_html(body)
                                                    else:
                                                        body = html_to_text(body_html)
                                                
                                                # Find parent (post or comment this is replying to)
                                                in_reply_to = None
                                                if 'inReplyTo' in reply_data:
                                                    # Check if replying to the post itself
                                                    if reply_data['inReplyTo'] == post.ap_id:
                                                        in_reply_to = None  # Direct reply to post
                                                    else:
                                                        # Check if replying to another comment
                                                        parent_comment = session.query(PostReply).filter_by(ap_id=reply_data['inReplyTo']).first()
                                                        if parent_comment:
                                                            in_reply_to = parent_comment
                                                
                                                # Get language
                                                language_id = None
                                                ap_language = language_from_ap(reply_data.get('language'))  # D1355
                                                if ap_language is not None:
                                                    language = find_language_or_create(*ap_language,
                                                                                       session=session)
                                                    # A language this instance
                                                    # has not seen before is
                                                    # added and not flushed, so
                                                    # `language.id` was None and
                                                    # the reply kept no language
                                                    # at all.
                                                    session.flush()
                                                    language_id = language.id
                                                
                                                # Check if distinguished
                                                distinguished = reply_data.get('distinguished', False)
                                                answer = reply_data.get('answer', False)

                                                # Create the reply
                                                # D1406, as create_post_reply: this id
                                                # becomes PostReply.ap_id, which a
                                                # template renders as an href. This
                                                # tree came from a fetch, not an
                                                # inbox, so the check is repeated
                                                # here rather than inherited.
                                                if _as_url(reply_data.get('id')) is None:
                                                    continue
                                                try:
                                                    reply_data['object'] = {'id': reply_data['id']}
                                                    post_reply = new_reply(reply_author, post, in_reply_to, body, body_html,
                                                                               False, language_id, distinguished, answer, reply_data, session=session)
                                                    session.add(post_reply)
                                                    community.post_reply_count += 1
                                                    session.commit()
                                                except Exception as e:
                                                    session.rollback()
                                                    # Log the error but continue processing other replies
                                                    print(f"Error creating post reply: {e}")
                                                    continue
                            activities_processed += 1
                            if activities_processed >= max:
                                break
                        if community.post_count > 0:
                            newest = session.query(Post).filter(Post.community_id == community.id).order_by(desc(Post.posted_at)).first()
                            if newest:      # post_count is a counter, not a count
                                community.last_active = newest.posted_at
                                session.commit()
                else:
                    outcome = BACKFILL_NO_OUTBOX
                if community.ap_featured_url:
                    featured_data = remote_object_to_json(community.ap_featured_url)
                    if featured_data and 'type' in featured_data and featured_data['type'] == 'OrderedCollection' and 'orderedItems' in featured_data:
                        for item in featured_data['orderedItems']:
                            if not isinstance(item, dict) or 'id' not in item:
                                continue
                            # only this community's own posts: its server cannot pin another community's
                            post = session.query(Post).filter_by(ap_id=item['id'], community_id=community.id).first()
                            if post:
                                post.sticky = True
                                session.commit()
            session.execute(text("""UPDATE "post"
                                  SET reply_count = (
                                      SELECT COUNT(*)
                                      FROM post_reply
                                      WHERE post_reply.post_id = post.id
                                      AND post_reply.deleted = false
                                  )
                                  WHERE post.community_id = :community_id;
                                 """), {'community_id': community.id})
            session.commit()
            return outcome
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
