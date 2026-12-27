"""Storing a post or a comment: what `Post.new` and `PostReply.new` in app/models.py were, and upstream's still are.

They take about seventy helpers from app.utils and app.activitypub.util, which import the models; here nothing goes round.
When merging upstream, its changes to either method belong here.
"""
import html
from time import time

from flask import current_app, json
from flask_babel import _, force_locale, gettext
from furl import furl
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import app.domain_config as domain_config
import app.extensions as app_pkg
import app.local_only as local_only
import app.storefront as storefront
from app import constants
from app.activitypub.util import can_view, fetch_castopod_episode_audio, find_flair_or_create, find_licence_or_create, \
    object_language, remote_emoji
from app.activitypub.castopod_episodes import castopod_episode_url, podcast_episode_title
from app.activitypub.galleries import gallery_attachments, gallery_image_is_blocked, set_post_gallery
from app.activitypub.content_fields import content_warning_from, language_variants_from, MEDIA_OBJECT_TYPES, \
    media_url_from, MEDIA_URL_KIND, quote_id_from
from app.activitypub.addressing import activitypub_visibility
from app.activitypub.objects import find_hashtag_or_create, host_of
from app.shared.post_images import make_image_sizes
from app.shared.post_notices import notify_about_post, notify_about_post_reply
from app.clock import utcnow
from app.constants import AUTOMATED_REPORTER, NOTIF_MENTION, NOTIF_REPLY, NOTIF_REPORT, POST_STATUS_PUBLISHED, \
    VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC
from app.extensions import cache, db
from app.models import ai_verdict, Community, Event, File, mark_audio_attachment, markdown_source, Notification, \
    NotificationSubscription, Poll, PollChoice, Post, post_stored_hooks, PostReply, PostReplyValidationError, \
    PostReplyVote, PostVote, recent_ai_detections, storable_alt_text, User
from app.ap_values import _as_dict, _as_float, _as_int, _as_text, _as_url, image_url_from, is_more_info_link, \
    more_info_url_from, parse_ap_published, parse_ap_timestamp, video_preview
from app.onion import is_onion_request
from app.permissions import recipient_ids
from app.relays import current_relay_id
from app.utils import allowlist_html, blocked_or_banned_instances, blocked_phrases, blocked_users, \
    communities_banned_from, domain_from_url, domain_refused, fixup_url, get_recipient_language, get_request, \
    get_setting, hash_matches_blocked_image, html_to_text, is_image_url, is_video_hosting_site, is_video_url, \
    mark_site_active, markdown_to_html, microblog_content_to_link, microblog_content_to_title, notify_admin, \
    opengraph_parse, recently_upvoted_post_replies, recently_upvoted_posts, reply_already_exists, \
    reply_is_just_link_to_gif_reaction, reply_is_low_effort, retrieve_image_hash, shorten_string, site_language_id, \
    strip_quote_fallback, tagged_hrefs, wilson_confidence_lower_bound
from app.url_checks import url_is_storable


def event_link_from(event_json: dict):
    """The link an Event is stored with: the `href` of its first Link attachment that is not its 'More info' link, or
    None where there is none, or none that may be stored (D1404)."""
    attachments = event_json.get('attachment')
    for attachment in attachments if isinstance(attachments, list) else []:
        attachment = _as_dict(attachment)   # D1397: a peer's entry may be anything
        if attachment.get('type') == 'Link' and not is_more_info_link(attachment) and 'href' in attachment:
            return attachment['href'] if url_is_storable(attachment['href']) else None
    return None


def may_arrive_pinned(user: User, community: Community) -> bool:
    """Whether a post by `user` may arrive marked `stickied`: a moderator may pin, and the community's own server knows
    what is pinned in it. Any other server's word is its author's. An Announce is no better: a community relays every
    post it accepts, as the author's server wrote it, and tells of its pins by its featured collection and by Add."""
    return community.is_moderator(user) or (not community.is_local() and user.instance_id == community.instance_id)


def new_post(user: User, community: Community, request_json: dict, announce_id=None, backfill=False):
    object_type = request_json['object'].get('type')
    microblog = False
    private = False
    name = request_json['object'].get('name')
    # Microblog posts; a null name is no name (D258), and a blank one is none on a media object (C4)
    if name is None or (object_type in MEDIA_URL_KIND and isinstance(name, str) and not name.strip()):
        private = True
        if 'content' in request_json['object'] and request_json['object']['content'] is not None:
            title = ""
            microblog = True
        elif object_type in MEDIA_URL_KIND:  # C4: a bare media object is titled by its type
            title = object_type
        else:
            return None
        if 'to' in request_json and len(request_json['to']) >= 1:
            if 'https://www.w3.org/ns/activitystreams#Public' in request_json['to']:
                private = False
        if 'cc' in request_json and len(request_json['cc']) >= 1:
            if 'https://www.w3.org/ns/activitystreams#Public' in request_json['cc']:
                private = False
    else:
        title = request_json['object']['name'].strip()
        if object_type in MEDIA_OBJECT_TYPES:  # C4: Post.title holds 255 characters
            title = shorten_string(title, 255)
    visibility = activitypub_visibility(request_json['object'])
    nsfl_in_title = '[NSFL]' in title.upper() or '(NSFL)' in title.upper() or '[COMBAT]' in title.upper()
    post = Post(user_id=user.id, community_id=community.id,
                title=html.unescape(title),
                comments_enabled=request_json['object']['commentsEnabled'] if 'commentsEnabled' in request_json['object'] else True,
                sticky=request_json['object'].get('stickied') is True and may_arrive_pinned(user, community),
                nsfw=request_json['object']['sensitive'] if 'sensitive' in request_json['object'] else False,
                nsfl=request_json['object']['nsfl'] if 'nsfl' in request_json['object'] else nsfl_in_title,
                content_warning=content_warning_from(request_json['object']),
                ai_generated=request_json['object']['genAI'] if 'genAI' in request_json['object'] else False,
                private=private,
                visibility=visibility,
                ap_id=request_json['object']['id'],
                quote_ap_id=quote_id_from(request_json['object']),
                ap_create_id=request_json['id'],
                ap_announce_id=announce_id,
                up_votes=1,
                from_bot=user.bot or user.bot_override,
                from_reposter=user.reposter or user.reposter_override,
                relay_id=current_relay_id.get(),
                score=1.0,
                instance_id=user.instance_id,
                indexable=user.indexable,
                microblog=microblog,
                local_only=local_only.content_local_only(user, community),
                posted_at=parse_ap_published(request_json['object'].get('published')) or utcnow()   # unreadable or future: now
                )
    if 'type' in request_json and request_json['type'] == 'Update':
        post.edited_at = utcnow()
    if community.nsfw or user.sensitized:   # an admin marks all the account sends sensitive (account_state)
        post.nsfw = True  # old Lemmy instances ( < 0.19.8 ) allow nsfw content in nsfw communities to be flagged as sfw which makes no sense
    if community.nsfl:
        post.nsfl = True
    if community.ai_generated:
        post.ai_generated = True
    if community.private:
        post.indexable = False
    if 'content' in request_json['object'] and request_json['object']['content'] is not None:
        emoji = remote_emoji(request_json['object'], user.instance_id)   # spec 2026-12-10-mastodon-custom-emoji
        # prefer Markdown in 'source' if provided (D1346)
        source_markdown = markdown_source(request_json['object'])
        if source_markdown is not None:
            post.body = source_markdown
            post.body_html = markdown_to_html(post.body, emoji=emoji)
        elif 'mediaType' in request_json['object'] and request_json['object']['mediaType'] == 'text/html':
            post.body_html = strip_quote_fallback(allowlist_html(request_json['object']['content'], emoji=emoji),
                                                  post.quote_ap_id)
            post.body = html_to_text(post.body_html)
        elif 'mediaType' in request_json['object'] and request_json['object']['mediaType'] == 'text/markdown':
            post.body = request_json['object']['content']
            post.body_html = markdown_to_html(post.body, emoji=emoji)
        else:
            # A local, not request_json['object']['content']: that dict is the caller's (D139), and the
            # language reader below compares contentMap values with the original content
            content = request_json['object']['content']
            if not (content.startswith('<p>') or content.startswith('<blockquote>')):
                content = '<p>' + content + '</p>'
            post.body_html = strip_quote_fallback(allowlist_html(content, emoji=emoji), post.quote_ap_id)
            post.body = html_to_text(post.body_html)
        if microblog:
            autogenerated_title, link = microblog_content_to_title(post.body_html)
            # D24: a podcast's own episode is titled with its episode link's text, not the text up to a period
            title = podcast_episode_title(request_json['object'], user, community) or autogenerated_title.strip()
            if '[NSFL]' in title.upper() or '(NSFL)' in title.upper() or '[COMBAT]' in title.upper():
                post.nsfl = True
            if '[NSFW]' in title.upper() or '(NSFW)' in title.upper():
                post.nsfw = True
            post.title = shorten_string(post.content_warning, 255) if post.content_warning else title  # a warning hides the body, so the body must not become the title
            if object_type in MEDIA_URL_KIND and post.title in ('', '(content in post body)'):  # the microblog rule's empty and placeholder titles
                post.title = object_type  # C4: a media object whose body gives no title
            if link != '' and link != post.quote_ap_id:  # C2: the quoted post is shown as a card, not as the url
                post.url = link
            else:
                if link_from_body := microblog_content_to_link(post.body_html, exclude=furl(request_json['object']['id']).host,
                                                               skip=post.quote_ap_id,
                                                               tagged=tagged_hrefs(request_json['object'])):
                    post.url = link_from_body
    # Discard post if it contains certain phrases. Good for stopping spam floods.
    blocked_phrases_list = blocked_phrases()
    for blocked_phrase in blocked_phrases_list:
        if blocked_phrase in post.title:
            return None
    if post.body:
        for blocked_phrase in blocked_phrases_list:
            if blocked_phrase in post.body:
                return None
    # S1: a phrase placed only in a language variant is rendered to viewers of that language
    for variant in (language_variants_from(request_json['object'], post.quote_ap_id)[1] or {}).values():
        variant_text = ' '.join(t for t in (variant['title'], html_to_text(variant['body_html'])) if t)
        if any(blocked_phrase in variant_text for blocked_phrase in blocked_phrases_list):
            return None

    alt_text = None
    gallery_images = None  # set when the album is hashed below
    # D1397 on the last operand. The loop below already refuses an element
    # that is not a dict; this pre-check, which decides whether the loop runs
    # at all, was a membership test over whatever element 0 happens to be --
    # `TypeError: argument of type 'int' is not iterable` for a number, and
    # true for any string containing 'type'. It now scans every element, so a
    # junk first entry cannot hide the attachments behind it (R202).
    if ('attachment' in request_json['object'] and
            isinstance(request_json['object']['attachment'], list) and
            len(request_json['object']['attachment']) > 0 and
            any('type' in _as_dict(attachment) for attachment in request_json['object']['attachment'])):
        for attachment in request_json['object']['attachment']:
            alt_text = None
            # Every entry is read here, whatever its shape, so one that is not
            # a typed object is skipped -- it was a KeyError, and the post
            # never arrived.
            if not isinstance(attachment, dict) or 'type' not in attachment:
                continue
            if is_more_info_link(attachment):  # R223: an event's 'More info' link is not the post's url
                continue
            if attachment['type'] == 'Link':
                if 'href' in attachment:
                    post.url = attachment['href']  # Lemmy < 0.19.4
                elif 'url' in attachment:
                    post.url = attachment['url']  # NodeBB
                if post.url:
                    break
            elif attachment['type'] == 'Document':
                if 'url' not in attachment:     # as the Link branch above
                    continue                    # already tests for
                post.url = attachment['url']  # Mastodon
                mark_audio_attachment(post, attachment)
                if 'name' in attachment:
                    alt_text = attachment['name']
                if post.url:
                    break
            elif attachment['type'] == 'Audio':  # WordPress podcast
                if 'url' not in attachment:
                    continue
                post.url = attachment['url']
                mark_audio_attachment(post, attachment)
                name = _as_text(attachment.get('name'), 255)
                if name and name.strip():   # it becomes the title, after the title given was held to the phrases above
                    if any(blocked_phrase in name for blocked_phrase in blocked_phrases_list):
                        return None
                    post.title = name
                if post.url:
                    break
        # Lastly, check for image posts. Mbin sends link posts with both image and link and we want to ignore the image in that case.
        if not post.url:
            for attachment in request_json['object']['attachment']:
                if not isinstance(attachment, dict) or 'type' not in attachment:
                    continue
                if attachment['type'] == 'Image' and 'url' in attachment:
                    post.url = attachment['url']  # PixelFed, PieFed, Lemmy >= 0.19.4
                    alt_text = attachment.get("name")
                    # never its `file_path`: a peer naming a path on our disk had it unlinked with the File
                    break  # the first image is the post's own; set_post_gallery keeps the rest in order
        # An album -- several Image or Document attachments -- is a gallery post (spec 2026-11-01 G-1):
        # the first picture is its url and stays its image, the thumbnail, and set_post_gallery makes every
        # picture its gallery, in order (Pixelfed interop R5). One picture is an image post.

    if 'attachment' in request_json['object'] and isinstance(request_json['object']['attachment'], dict):  # a.gup.pe (Mastodon)
        alt_text = None
        if 'url' in request_json['object']['attachment']:
            post.url = request_json['object']['attachment']['url']

    # Every write above this line takes a url straight from a REMOTE peer.
    # One site for all of them, the Create twin of the guard in
    # update_post_from_activity (app/activitypub/util.py): refuse to store a
    # url urlparse cannot read OR one naming a scheme an href may not carry
    # (D1404 -- six attachment shapes all stored javascript:), rather than
    # rejecting the peer's whole post,
    # which would hand peers a way to make us drop content. None, not '',
    # because None is what Post.url holds for every post with no url and
    # what post_to_page tests for before federating an attachment out again.
    if object_type in MEDIA_URL_KIND:  # C4: an Image/Audio/Document object carries its media in `url`
        media_url = media_url_from(request_json['object'], MEDIA_URL_KIND[object_type])
        if media_url is None:
            return None
        post.url = media_url  # wins over a link the microblog branch took from the content
        if object_type == 'Image' and isinstance(request_json['object'].get('name'), str):
            alt_text = request_json['object']['name']
        if object_type == 'Audio':
            post.extensions = {**(post.extensions or {}), 'media_type': 'audio'}

    if post.url and not url_is_storable(post.url):
        post.url = None

    # An Event keeps its Link, whatever else is attached before it (a banner, say, which becomes its image)
    event_link = event_link_from(request_json['object']) if object_type == 'Event' else None
    if event_link and not post.url:
        post.url = event_link

    if post.url:
        thumbnail_url, embed_url = fixup_url(post.url)
        post.url = embed_url
        # C4: the object type decides a media object; is_image_url would HEAD an extensionless media URL
        if object_type == 'Image' or (object_type not in ('Audio', 'Document') and is_image_url(post.url)):
            post.type = constants.POST_TYPE_IMAGE

            # PDQ hash of image
            image_hash = None
            if current_app.config['IMAGE_HASHING_ENDPOINT']:
                image_hash = retrieve_image_hash(post.url)
                if image_hash and hash_matches_blocked_image(image_hash):
                    return None
                # The album's other images are held to the same rule as its first
                gallery_images = gallery_attachments(request_json, [post.url])
                if any(gallery_image_is_blocked(extra) for extra in gallery_images):
                    return None

            image = File(source_url=post.url, hash=image_hash)
            image.alt_text = storable_alt_text(alt_text)
            db.session.add(image)
            post.image = image
        elif object_type in ('Audio', 'Document'):
            post.type = constants.POST_TYPE_LINK  # C4: a media file is a link post, whatever its URL looks like
        elif is_video_url(post.url) or is_video_hosting_site(post.url):
            post.type = constants.POST_TYPE_VIDEO
        elif host_of(post.url) in {'pixelfed.social', 'pixelfed.uno'}:  # as edit_post's two (D478)
            post.type = constants.POST_TYPE_IMAGE
            opengraph = opengraph_parse(thumbnail_url)
            if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                # D1405. `og:image` is a string from a page this instance
                # fetched, and it becomes `File.source_url`, which twelve
                # templates render as a bare `href` through `view_url()`. The
                # old guard, `not filename.startswith('/')`, skipped a relative
                # path and admitted every scheme; `_as_url` covers the relative
                # path too, since it has no http scheme, and applies the
                # column's 1024 width.
                filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                if filename:
                    file = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                    post.image = file
                    db.session.add(file)
        elif post.url.startswith('https://loops.video'):
            post.type = constants.POST_TYPE_VIDEO
            opengraph = opengraph_parse(thumbnail_url)
            if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                # D1405. `og:image` is a string from a page this instance
                # fetched, and it becomes `File.source_url`, which twelve
                # templates render as a bare `href` through `view_url()`. The
                # old guard, `not filename.startswith('/')`, skipped a relative
                # path and admitted every scheme; `_as_url` covers the relative
                # path too, since it has no http scheme, and applies the
                # column's 1024 width.
                filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                if filename:
                    filename = filename.replace('.jpg', '.720p.mp4')
                    file = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                    post.image = file
                    db.session.add(file)
        else:
            post.type = constants.POST_TYPE_LINK
            # remove unnecessary "cross-posted from..." message that Lemmy inserts (only on link posts where we have a UI showing cross-posts)
            if post.body and ('cross-posted from: https://' in post.body or 'cross-posted from:  https://' in post.body):
                lines = []
                for line in post.body.split('\n'):
                    if not 'cross-posted from:  https://' in line.strip() and not 'cross-posted from: https://' in line.strip():
                        lines.append(line)
                post.body = '\n'.join(lines)
                post.body_html = markdown_to_html(post.body)
        domain = domain_from_url(post.url)
        if event_link:
            # The link is stored, so the post is its domain's; a refused domain is refused in the attachment too
            if domain and domain_refused(domain):
                raise Exception(domain.name + ' is blocked by admin')
            domain = domain_from_url(event_link)
        # `if domain:` because domain_from_url returns None for a url whose host
        # it cannot determine -- unparseable, or parseable but hostless
        # ('https:///x' parses, .hostname is None). post.url is peer-supplied, so
        # without this the first dereference below is AttributeError: 'NoneType'
        # object has no attribute 'notify_mods', and create_post's
        # `except Exception` silently drops the peer's whole post. Same shape the
        # three sites in app/shared/post.py (:192, :443, :566) already use.
        if domain:
            # notify about links to banned websites.
            already_notified = set()  # often admins and mods are the same people - avoid notifying them twice
            # D1391. Three things this dict has to get right, because
            # app/templates/user/notifs/20.html's
            # `post_from_suspicious_domain` block reads `orig_post_title`
            # (:92), `orig_post_body` (:106) and `suspect_user_user_name`
            # (:110), and a key no producer writes renders as empty rather
            # than raising.
            #
            # `domain.name`, not `post.domain`: `post.domain` is assigned
            # BELOW (:2737), so it was None here for every new post -- and in
            # `update_post_from_activity`, which builds the same dict, it is
            # the OLD Domain object, which a db.JSON column cannot take.
            # Measured there: `StatementError (builtins.TypeError) Object of
            # type Domain is not JSON serializable`.
            #
            # `suspect_user_user_name` was written by none of the three
            # producers, so the Author line rendered `/u/` with no text on
            # every path. The name is the one the report templates use.
            targets_data = {'gen': '0',
                            'post_id': post.id,
                            'orig_post_title': post.title,
                            'orig_post_body': post.body,
                            'orig_post_domain': domain.name,
                            'suspect_user_id': user.id,
                            'suspect_user_user_name': user.stored_link(),
                            }
            if domain.notify_mods:
                # D1423. `post.community`, not `community`. The Post is built a few
                # lines above and has not been added to the session yet, so the
                # RELATIONSHIP is None however good `community_id` is -- and
                # `None.moderators()` is an AttributeError that `create_post` catches,
                # logs as a failure and turns into a dropped post. So flagging a domain
                # `notify_mods` did not notify the moderators of anything: it silently
                # discarded every incoming post linking to that domain. The community
                # is already an argument to this function; it is the same object.
                for community_member in community.moderators():
                    # local moderators only, as edit_post and update_post_from_activity do (D288)
                    if community_member.user.is_local():
                        notify = Notification(title='Suspicious content', url=post.ap_id,
                                              user_id=community_member.user_id,
                                              author_id=user.id, notif_type=NOTIF_REPORT,
                                              subtype='post_from_suspicious_domain',
                                              targets=targets_data)
                        db.session.add(notify)
                        already_notified.add(community_member.user_id)
            if domain.notify_admins:
                # D1391. This reassigned `targets_data` to two keys, so an
                # admin's notification lost the title, the body and the
                # author that a moderator's for the SAME post carried -- and
                # this is the federated path, where the post came from a peer
                # and the context matters most. The other two producers
                # (app/shared/post.py, app/activitypub/util.py) both give
                # admins the same dict as moderators.
                told = recipient_ids('moderate all communities', on=post)   # admins, and holders on its domain
                for admin in User.query.filter(User.id.in_(told)).order_by(User.id):
                    if admin.id not in already_notified:
                        notify = Notification(title='Suspicious content',
                                              url=post.ap_id, user_id=admin.id,
                                              author_id=user.id, notif_type=NOTIF_REPORT,
                                              subtype='post_from_suspicious_domain',
                                              targets=targets_data)
                        db.session.add(notify)
            if domain_refused(domain):
                raise Exception(domain.name + ' is blocked by admin')
            else:
                domain.post_count += 1
                post.domain = domain

        # D1352. `request_json['object']['image']['url']` with no guard at all.
        # A bare-string `image` -- valid ActivityPub, and the commonest
        # spelling outside Lemmy -- was `TypeError: string indices must be
        # integers`, `image: {}` was a KeyError, and a list or a number was a
        # TypeError apiece. `create_post`'s `except Exception` then dropped the
        # peer's whole post. `image_url_from` is the one reading of this key.
        image_url = image_url_from(request_json['object'].get('image'))
        if image_url and post.image is None:
            image = File(source_url=image_url)
            db.session.add(image)
            post.image = image
        elif post.image is None and post.type == constants.POST_TYPE_VIDEO and \
                (preview := video_preview(request_json['object'])):
            # Loops' thumbnail, with the alt text of the video attachment (I1, I2)
            preview_url, preview_name, width, height = preview
            image = File(source_url=preview_url, alt_text=storable_alt_text(alt_text or preview_name),
                         width=width, height=height)
            db.session.add(image)
            post.image = image
        if post.image is None and object_type not in ('Audio', 'Document'):  # This is a link post but the source instance has not provided a thumbnail image (C4 ruling R2: never fetch a media file on the inbox path)
            # Let's see if we can do better than the source instance did!
            opengraph = opengraph_parse(thumbnail_url)
            if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                # D1405. `og:image` is a string from a page this instance
                # fetched, and it becomes `File.source_url`, which twelve
                # templates render as a bare `href` through `view_url()`. The
                # old guard, `not filename.startswith('/')`, skipped a relative
                # path and admitted every scheme; `_as_url` covers the relative
                # path too, since it has no http scheme, and applies the
                # column's 1024 width.
                filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                if filename:
                    file = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                    post.image = file
                    db.session.add(file)

    if post is not None:  # pragma: no branch -- the Post is made above, and every refusal has returned or raised
        if request_json['object']['type'] == 'Video':
            post.type = constants.POST_TYPE_VIDEO
            post.url = request_json['object']['id']
            # D1341. `['icon'][-1]['url']` behind a bare `isinstance(...,
            # list)`: `icon: []` was an IndexError and `icon: [5]` a TypeError,
            # and a peer's Video post was lost to either.
            icon_url = image_url_from(request_json['object'].get('icon'),
                                      prefer_last=True)
            if icon_url:
                icon = File(source_url=icon_url)
                db.session.add(icon)
                post.image = icon

        # Language. Lemmy uses 'language' while Mastodon has 'contentMap'
        # D1355. The membership tests below were right about the keys and said
        # nothing about their TYPES: `identifier: 5` reached a String(5) column
        # as `ProgrammingError: operator does not exist: character varying =
        # integer`, and a 50-character one was a DataError.
        map_code, post.language_variants = language_variants_from(request_json['object'], post.quote_ap_id)  # C3
        language = object_language(request_json['object'], map_code)
        if language is not None:
            post.language = language
        elif map_code is None:
            post.language_id = site_language_id()
        if 'licence' in request_json['object'] and isinstance(request_json['object']['licence'], dict) \
                and 'name' in request_json['object']['licence']:
            licence = find_licence_or_create(request_json['object']['licence']['name'])
            post.licence = licence
        if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
            # A Celery task's session autoflushes (app.utils.get_task_session), and `post` is not in the session
            # until it is added below: each tag lookup flushed an existing Tag whose `posts` backref already held
            # the unsaved post (SAWarning "not in session, add operation along 'Tag.posts'").
            # Without a flush, a lookup cannot see a Tag an earlier one just made, so a second spelling of a new
            # tag (`#Sport`, `#sport`) is skipped by name here rather than made a second time.
            tag_names = set()
            with db.session.no_autoflush:
                for json_tag in request_json['object']['tag']:
                    # A tag that is not an object was `TypeError: string
                    # indices must be integers`, and one with no `type` a
                    # KeyError -- either killed the whole post.
                    if not isinstance(json_tag, dict) or 'type' not in json_tag:
                        continue
                    if json_tag['type'] == 'Hashtag' and 'name' in json_tag:
                        if json_tag['name'][1:].lower() != community.name.lower():  # Lemmy adds the community slug as a hashtag on every post in the community, which we want to ignore
                            tag_name = json_tag['name'].strip().removeprefix('#').lower()
                            if tag_name in tag_names:
                                continue
                            tag_names.add(tag_name)
                            hashtag = find_hashtag_or_create(json_tag['name'])
                            if hashtag:
                                post.tags.append(hashtag)
                    if json_tag['type'] == 'lemmy:CommunityTag':
                        flair = find_flair_or_create(json_tag, post.community_id)
                        if flair:
                            post.flair.append(flair)
        if 'searchableBy' in request_json['object'] and request_json['object']['searchableBy'] != 'https://www.w3.org/ns/activitystreams#Public':
            post.indexable = False

        db.session.add(post)
        post.ranking = post.post_ranking(post.score, post.posted_at)
        post.ranking_scaled = int(post.ranking + community.scale_by())
        community.post_count += 1
        community.last_active = utcnow()
        db.session.execute(text('UPDATE "user" SET post_count = post_count + 1, '
                                'last_seen = CASE WHEN :stamp THEN now() ELSE last_seen END WHERE id = :user_id'),
                           {'user_id': user.id, 'stamp': not is_onion_request()})
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return Post.query.filter_by(ap_id=request_json['object']['id']).one()
        mark_site_active()

        # Mentions also need a post_id
        if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
            for json_tag in request_json['object']['tag']:
                # D1397. A string element makes `'type' in json_tag` a
                # substring test and `json_tag['type']` a TypeError, and this
                # one runs while the Post is already in the session.
                json_tag = _as_dict(json_tag)
                if 'type' in json_tag and json_tag['type'] == 'Mention':
                    profile_id = json_tag['href'] if 'href' in json_tag else None
                    # an account of any federating domain of ours (plan C3)
                    if storefront.is_federating_url(profile_id):
                        profile_id = profile_id.lower()
                        recipient = User.query.filter_by(ap_profile_id=profile_id, ap_id=None).first()
                        # A mention must not hand a followers-only body to a recipient who may not view it
                        if recipient and can_view(post, recipient.id):
                            blocked_senders = blocked_users(recipient.id)
                            if post.user_id not in blocked_senders and \
                                    post.instance_id not in blocked_or_banned_instances(recipient.id):
                                # D1329. `db.session.get` answers a model
                                # or None and has no `.first()`, so this was
                                # `AttributeError: 'User' object has no
                                # attribute 'first'` for EVERY federated post
                                # that mentions a local user who has not
                                # blocked the sender -- the ordinary case.
                                author = db.session.get(User, post.user_id)
                                if author is None:
                                    continue

                                targets_data = {'gen': '0',
                                                'post_id': post.id,
                                                'post_body': post.body,
                                                'post_title': post.title,
                                                'author_id': author.id,
                                                'author_user_name': author.stored_link(),
                                                }
                                with force_locale(get_recipient_language(recipient.id)):
                                    notification = Notification(user_id=recipient.id, title=gettext(f"You have been mentioned in post {post.id}"),
                                                                url=f"{current_app.config['SERVER_URL']}/post/{post.id}",
                                                                author_id=post.user_id, notif_type=NOTIF_MENTION,
                                                                subtype='post_mention',
                                                                targets=targets_data)
                                    recipient.unread_notifications += 1
                                    db.session.add(notification)
                                    db.session.commit()

        # Polls need to be processed quite late because they need a post_id to refer to
        if request_json['object']['type'] == 'Question':
            # D1330. Four reads out of the peer's document, none of them
            # asked first: `endTime` was a KeyError when absent and a
            # DataError when not a date, `oneOf` a KeyError for a Question
            # carrying neither collection, and `choice_ap['name']` a KeyError
            # for a choice without one and a TypeError for a choice that is a
            # string. Any of them lost the whole post, not just the poll.
            #
            # A poll is built only when the peer gave both an end time and at
            # least one usable choice; otherwise the post stays an ordinary
            # post rather than becoming a poll with nothing in it. An end time
            # is required because `ap_datetime(poll.end_poll)` serialises this
            # poll back out again and a None there would break that.
            mode = 'multiple' if 'anyOf' in request_json['object'] else 'single'
            choices = request_json['object'].get('anyOf' if mode == 'multiple' else 'oneOf')
            end_poll = parse_ap_timestamp(request_json['object'].get('endTime'))
            names = []
            if end_poll and isinstance(choices, list):
                for choice_ap in choices:
                    if isinstance(choice_ap, dict):
                        name = choice_ap.get('name')
                    else:
                        name = choice_ap if isinstance(choice_ap, str) else None
                    if isinstance(name, str) and name.strip():
                        names.append(name)
            if names:
                post.type = constants.POST_TYPE_POLL
                db.session.add(Poll(post_id=post.id, end_poll=end_poll, mode=mode,
                                    local_only=False))
                for sort_order, name in enumerate(names, start=1):
                    db.session.add(PollChoice(post_id=post.id, choice_text=name,
                                              sort_order=sort_order))
                db.session.commit()

        if request_json['object']['type'] == 'Event':
            # D1339. Fourteen keys read out of the peer's document with `[...]`,
            # so an Event missing ANY of them was a KeyError that lost the whole
            # post -- and `maximumAttendeeCapacity`, `onlineLink`, `joinMode`,
            # `externalParticipationUrl`, `anonymousParticipation`,
            # `buyTicketsLink`, `feeCurrency`, `feeAmount` and `location` are
            # all optional in the vocabulary, so this was not an edge case: it
            # was most federated events.
            #
            # Only `startTime` is required to call it an event at all; without
            # one the post stays an ordinary post, exactly as a Question with
            # no usable choices does (D1330). The two timestamps go through
            # `parse_ap_timestamp` because a string straight into a DateTime
            # column is a DataError for anything that is not a date, which
            # poisons the transaction and takes the post with it.
            event_json = request_json['object']
            start = parse_ap_timestamp(event_json.get('startTime'))
            if start is not None:
                post.type = constants.POST_TYPE_EVENT
                event = Event(post_id=post.id,
                              start=start,
                              end=parse_ap_timestamp(event_json.get('endTime')),
                              timezone=_as_text(event_json.get('timezone'), 30),
                              max_attendees=_as_int(event_json.get('maximumAttendeeCapacity'), 0),
                              participant_count=_as_int(event_json.get('participantCount'), 0),
                              online_link=_as_url(event_json.get('onlineLink'), 1024),
                              join_mode=_as_text(event_json.get('joinMode'), 10) or 'free',
                              external_participation_url=_as_url(event_json.get('externalParticipationUrl'), 1024),
                              anonymous_participation=bool(event_json.get('anonymousParticipation')),
                              online=bool(event_json.get('isOnline')),
                              buy_tickets_link=_as_url(event_json.get('buyTicketsLink'), 1024),
                              event_fee_currency=_as_text(event_json.get('feeCurrency'), 4),
                              event_fee_amount=_as_float(event_json.get('feeAmount'), 0),
                              location=event_json.get('location') if isinstance(
                                  event_json.get('location'), (dict, list)) else None,
                              more_info_url=more_info_url_from(event_json.get('attachment')))
                db.session.add(event)
            # Mobilizon puts the AP ID in request_json['object']['url'] and any attached website links in a request_json['object']['attachment'] list.
            # None, not '': Post.url is nullable with no default, so None is
            # what the column holds for a post that has no url, and it is
            # what app/shared/post.py:613 already stores for a locally
            # created event with a banner image. It matters beyond tidiness
            # because post_to_page (app/activitypub/util.py:170) gates the
            # outbound attachment on `post.url is not None` -- with '' every
            # ingested Mobilizon event federated `{"href": ""}` to its
            # peers, an attachment claiming a link that is not there.
            # Rows written before this change still hold '';
            # update_post_from_activity's Links section compares an event's
            # url with itself rather than with a literal, so it tolerates
            # both and no migration is needed.
            post.url = event_link   # chosen and checked above, where a banned domain still refuses the post
            image_url = image_url_from(request_json['object'].get('image'))  # D1352
            if image_url and post.image is None:
                image = File(source_url=image_url)
                db.session.add(image)
                post.image = image

            db.session.commit()

        if post.image_id and not post.type == constants.POST_TYPE_VIDEO and get_setting('cache_remote_images_locally', True):
            if post.type == constants.POST_TYPE_IMAGE:
                make_image_sizes(post.image_id, 512, 1200, 'posts',
                                 community.low_quality)  # the 512 sized image is for masonry view
            else:
                make_image_sizes(post.image_id, 170, 512, 'posts',
                                 community.low_quality)  # the 512 sized image is for masonry view and API responses

        # The rest of an album: Pixelfed and Mastodon send one attachment per image, Friendica beside a link
        if post.type in (constants.POST_TYPE_IMAGE, constants.POST_TYPE_LINK):
            set_post_gallery(post, request_json, community.low_quality, gallery_images)

        # C1. A Castopod episode announcement is a bare Note; its audio is on the episode object it links to
        if request_json.get('type') != 'Update' and not user.is_local() and \
                (episode_url := castopod_episode_url(request_json['object'], user.ap_profile_id)):
            fetch_castopod_episode_audio(post, episode_url, background=backfill)

        # Update list of cross posts
        if post.url:
            post.calculate_cross_posts()

        # A backfilled post is old: nobody is told about it as new (D24 proactive sync)
        if not backfill and post.community_id not in communities_banned_from(user.id) and \
                post.status == POST_STATUS_PUBLISHED:
            notify_about_post(post)

        # attach initial upvote to author
        vote = PostVote(user_id=user.id, post_id=post.id, author_id=user.id, effect=1)
        db.session.add(vote)
        if user.is_local():
            cache.delete_memoized(recently_upvoted_posts, user.id)

        post.generate_slug(community)
        db.session.commit()

        # check new accounts to see if their comments are AI generated
        # D1332. `len(post.body)` was `TypeError: object of type 'NoneType'
        # has no len()` for a post with no body at all -- a link post, an
        # image post with no text -- so on an instance with AI detection
        # configured, a new account's first link post was lost. Only such an
        # instance reaches this line, which is why it survived.
        if current_app.config['DETECT_AI_ENDPOINT'] and user.created_very_recently() \
                and len(post.body or '') > 250:
            try:
                is_ai = get_request(f"{current_app.config['DETECT_AI_ENDPOINT']}?url={post.ap_id}")
            except Exception:
                is_ai = None
            # D1331. Both keys were read outright, here and in
            # `new_reply`; `ai_verdict` answers None for anything the
            # endpoint says that cannot be read, and neither is worth a post.
            verdict = ai_verdict(is_ai) if is_ai and is_ai.status_code == 200 else None
            if verdict:
                detection_result, confidence = verdict
                if confidence > 0.8:
                    if detection_result == 'ai':
                        post.ai_generated = True
                        db.session.commit()
                    # use redis to keep track of the posts this person has done in the last day and whether each is AI-generated

                    now = time()

                    # Store each detection as a JSON entry with timestamp
                    detection_data = {
                        'detection': detection_result,
                        'confidence': confidence,
                        'timestamp': utcnow().isoformat()
                    }

                    detections = recent_ai_detections(user.id, detection_data, now)
                    if len(detections) >= 3:
                        ai_count = sum(1 for d in detections if json.loads(d)['detection'] != 'human')
                        ai_percentage = ai_count / len(detections)

                        # if there are 3 or more posts and > 66% of them are ai generated
                        if ai_percentage > 0.66:
                            user.banned = True  # ban
                            db.session.commit()

                            # notify admin
                            targets_data = {'gen': '0',
                                            'suspect_user_id': user.id,
                                            'suspect_user_user_name': user.stored_link(),
                                            'source_instance_id': 1,
                                            'source_instance_domain': '',
                                            'reporter_id': 1,
                                            'reporter_user_name': AUTOMATED_REPORTER
                                            }
                            notify_admin('User auto-banned for AI-generated content', f'/user/{user.id}', 1,
                                         NOTIF_REPORT, 'user_reported', targets_data)

        # Last, so the post is final (AI verdict and any ban applied) before anything is told of it.
        for hook in post_stored_hooks:      # e.g. the Live view wake-up, app/community/live.py
            try:
                hook(post, community, backfill)
            except Exception:               # the post is stored: a hook must not fail the ingest
                current_app.logger.exception(f'post-stored hook {getattr(hook, "__name__", hook)} failed')

    return post


def new_reply(user: User, post: Post, in_reply_to, body, body_html, notify_author, language_id, distinguished, answer,
              request_json: dict = None, announce_id=None, session=None):
    if session is None:
        session = db.session

    if not post.comments_enabled:
        raise PostReplyValidationError(_('Comments are disabled on this post'))

    if user.ban_comments:
        raise PostReplyValidationError(_('Banned from commenting'))

    if in_reply_to is not None:
        parent_id = in_reply_to.id
        depth = in_reply_to.depth + 1
    else:
        parent_id = None
        depth = 0

    if request_json and isinstance(request_json.get('object'), dict):
        visibility = activitypub_visibility(request_json['object'])
    elif (in_reply_to is not None and in_reply_to.visibility == VISIBILITY_FOLLOWERS) or \
            post.visibility == VISIBILITY_FOLLOWERS:
        visibility = VISIBILITY_FOLLOWERS   # Amendment B (S7.3): a reply under a followers-only parent inherits it
    else:
        visibility = VISIBILITY_PUBLIC

    reply = PostReply(user_id=user.id, post_id=post.id, parent_id=parent_id,
                      depth=depth,
                      community_id=post.community.id, body=body,
                      body_html=body_html, body_html_safe=True,
                      from_bot=user.bot or user.bot_override, nsfw=post.nsfw,
                      notify_author=notify_author, instance_id=user.instance_id,
                      language_id=language_id, collapsible=user.id != post.user_id,
                      distinguished=distinguished, answer=answer, visibility=visibility,
                      indexable=user.indexable,
                      content_warning=content_warning_from(request_json['object']) if request_json else None,
                      ap_id=request_json['object']['id'] if request_json else None,
                      quote_ap_id=quote_id_from(request_json['object']) if request_json else None,
                      language_variants=language_variants_from(request_json['object'],
                                                               quote_id_from(request_json['object']),
                                                               titles=False)[1]
                      if request_json else None,
                      ap_create_id=request_json['id'] if request_json else None,
                      ap_announce_id=announce_id,
                      posted_at=(parse_ap_published(request_json['object'].get('published')) if request_json else None) or utcnow(),
                      local_only=local_only.content_local_only(user, post.community, in_reply_to, post))
    # 'type' in request_json, not just request_json -- new_post's equivalent
    # read one class up has always been guarded this way, and this one was
    # not. The resolvers in app/activitypub/util.py synthesise their
    # activity as {'id': ..., 'object': post_data} with no 'type' key, so
    # this raised KeyError('type') for every remote reply; create_post_reply
    # swallowed it in its `except Exception` and the caller saw None. Three
    # call paths silently created no reply at all: an Announce naming a
    # reply URI, the microblog boost path, and the alpha API's resolve.
    # Registered as D35.
    if request_json and 'type' in request_json and request_json['type'] == 'Update':
        reply.edited_at = utcnow()
    reply_texts = [reply.body] if reply.body else []
    reply_texts += [html_to_text(v['body_html']) for v in (reply.language_variants or {}).values()]  # S1
    for blocked_phrase in blocked_phrases():
        if any(blocked_phrase in text for text in reply_texts):
            raise PostReplyValidationError(_('Blocked phrase in comment'))
    if request_json and 'searchableBy' in request_json['object'] and request_json['object']['searchableBy'] != 'https://www.w3.org/ns/activitystreams#Public':
        reply.indexable = False
    if post.community.private:
        reply.indexable = False
    if in_reply_to is None or in_reply_to.parent_id is None:
        notification_target = post
    else:
        notification_target = db.session.get(PostReply, in_reply_to.parent_id)

    if notification_target.author.has_blocked_user(reply.user_id):
        raise PostReplyValidationError(_('Replier blocked'))

    if reply_already_exists(user_id=user.id, post_id=post.id, parent_id=reply.parent_id, body=reply.body):
        raise PostReplyValidationError(_('Duplicate reply'))

    # A local reply is held to the filters of the domain it is written on; an incoming one is dropped only when
    # every domain drops it (spec 2026-11-20-multitenant-domain-config, the storage rule)
    filtered = domain_config.here if request_json is None else domain_config.every_domain

    if reply_is_just_link_to_gif_reaction(reply.body) and filtered('enable_gif_reply_rep_decrease'):
        raise PostReplyValidationError(_('Gif comment ignored'))

    if reply_is_low_effort(reply.body) and filtered('enable_this_comment_filter'):
        raise PostReplyValidationError(_('Low quality reply'))

    try:
        session.add(reply)
        session.commit()
    except IntegrityError:
        session.rollback()
        return PostReply.query.filter_by(ap_id=request_json['object']['id']).one()

    if in_reply_to and in_reply_to.path:
        reply.path = in_reply_to.path[:]
        reply.path.append(reply.id)
        session.execute(text('update post_reply set child_count = child_count + 1 where id in :parents'),
                           {'parents': tuple(in_reply_to.path)})
    else:
        reply.path = [0, reply.id]
    reply.root_id = reply.path[1]

    # Notify subscribers
    notify_about_post_reply(in_reply_to, reply)

    # Subscribe to own comment
    if notify_author:
        new_notification = NotificationSubscription(name=shorten_string(_('Replies to my comment on %(post_title)s',
                                                                          post_title=post.title), 50),
                                                    user_id=user.id, entity_id=reply.id,
                                                    type=NOTIF_REPLY)
        session.add(new_notification)

    # upvote own reply
    reply.score = 1
    reply.up_votes = 1
    reply.ranking = wilson_confidence_lower_bound(1, 0)
    vote = PostReplyVote(user_id=user.id, post_reply_id=reply.id, author_id=user.id, effect=1)
    session.add(vote)
    if user.is_local():
        cache.delete_memoized(recently_upvoted_post_replies, user.id)

    reply.ap_id = reply.profile_id()

    with app_pkg.redis_client.lock(f"lock:post:{post.id}", timeout=10, blocking_timeout=6):
        if not user.bot:
            post.reply_count += 1
            post.community.post_reply_count += 1
            post.community.last_active = post.last_active = utcnow()
        session.execute(text('UPDATE "user" SET post_reply_count = post_reply_count + 1, '
                                'last_seen = CASE WHEN :stamp THEN now() ELSE last_seen END WHERE id = :user_id'),
                           {'user_id': user.id, 'stamp': not is_onion_request()})
        session.commit()
        mark_site_active()

        # update reply_count_cross_posted
        if post.cross_posts and len(post.cross_posts) > 0:
            ids = [post.id, *post.cross_posts]

            total = (session.query(db.func.sum(Post.reply_count)).filter(Post.id.in_(ids)).scalar()) or 0
            session.query(Post).filter(Post.id.in_(ids)).update({"reply_count_cross_posted": total}, synchronize_session=False)

            session.commit()
        else:
            post.reply_count_cross_posted = post.reply_count
            session.commit()

    # LLM Detection
    if reply.body and '—' in reply.body and user.created_very_recently() and get_setting('enable_report_em_dash_replies', True):
        # Check if this user has already been reported
        if get_setting('limit_one_em_report_per_user', False):
            cache_report = True
            previous_report = cache.get(f'em-dash_used_by_{repr(reply.author)}')
        else:
            cache_report = False
            previous_report = None

        if not previous_report:
            # usage of em-dash is highly suspect.
            # notify admin
            targets_data = {'gen': '0',
                            'suspect_user_id': user.id,
                            'suspect_user_user_name': user.stored_link(),
                            'source_instance_id': 1,
                            'source_instance_domain': '',
                            'reporter_id': 1,
                            'reporter_user_name': AUTOMATED_REPORTER
                            }
            notify_admin('Used em-dash in comment - likely AI', f'/user/{user.id}', 1,
                        NOTIF_REPORT, 'user_reported', targets_data)

            # Store this in redis for a day so that duplicate reports aren't created if that setting is enabled
            if cache_report:
                cache.set(f'em-dash_used_by_{repr(reply.author)}', True, timeout=86400)
    elif current_app.config['DETECT_AI_ENDPOINT'] and user.created_very_recently() \
            and len(reply.body or '') >= 250:
        # Use API to check new accounts to see if their comments are AI generated
        try:
            is_ai = get_request(f"{current_app.config['DETECT_AI_ENDPOINT']}?url={reply.ap_id}")
        except Exception:
            is_ai = None
        # D1331's other half, which had no guard of any kind.
        verdict = ai_verdict(is_ai) if is_ai and is_ai.status_code == 200 else None
        if verdict:
            detection_result, confidence = verdict
            if confidence > 0.8:
                # use redis to keep track of the posts this person has done in the last day and whether each is AI-generated

                now = time()

                # Store each detection as a JSON entry with timestamp
                detection_data = {
                    'reply_id': reply.id,
                    'detection': detection_result,
                    'confidence': confidence,
                    'timestamp': utcnow().isoformat()
                }

                detections = recent_ai_detections(user.id, detection_data, now)
                if len(detections) >= 3:
                    ai_count = sum(1 for d in detections if json.loads(d)['detection'] != 'human')
                    ai_percentage = ai_count / len(detections)

                    # if there are 3 or more posts and > 66% of them are ai generated
                    if ai_percentage > 0.66:
                        user.banned = True  # ban
                        session.commit()

                        # notify admin
                        targets_data = {'gen': '0',
                                        'suspect_user_id': user.id,
                                        'suspect_user_user_name': user.stored_link(),
                                        'source_instance_id': 1,
                                        'source_instance_domain': '',
                                        'reporter_id': 1,
                                        'reporter_user_name': AUTOMATED_REPORTER
                                        }
                        notify_admin('User auto-banned for AI-generated content', f'/user/{user.id}', 1,
                                     NOTIF_REPORT, 'user_reported', targets_data)

    return reply
