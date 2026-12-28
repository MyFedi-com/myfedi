"""The modern UI's template helpers that read the app's higher layers: profiles, pins and featured items, captions and
Tube, token sets and the customizer, community looks and merged views.

They live here, not in app.ui, because app.ui is imported by app.utils, early in the app's import, and so may import
none of the modules these need; this module is imported by app.ui_routes, after the app's modules are loaded, and so
imports them at its top. `register` adds them to the templates' names, as app.ui.register_template_globals does its own.
"""
from __future__ import annotations

import re

from flask import has_request_context
from flask_login import current_user

import app.utils as utils
import app.tokens as tokens
from app.profiles import field_html
from app.reads.timeline import reply_ancestors
import app.reads.tube as tube
from app.media_paths import media_of, rendition_name, renditions_of
from app.models import MediaCaption
from app.media_captions import CaptionError, transcript
from app.models import ProfilePin
from app.profiles import pinnable
from app.models import Community, Feed, Post
from app.profiles import features_of, pins_of, visible_target
from app.tokens.validate import ratio
from app.community_look import DEFAULT_LOOK, SIDEBAR_BOXES, default_mode, look_of, shown_boxes
from app.merged_theme import theme_owner
from app.merged_theme import current_choice, may_choose
from app.emoji_favourites import POPULAR_REACTIONS
from app.merged_theme import postable
from app.tokens import community_styled, context_banner
from app.tokens.preview import bridge
from app.tokens.customizer import customize_link
from app.tokens.sets import may_edit
from app.profiles import features_for, layout_for, pinned_posts_for, style_of
from app.media_captions import chapters_of
from app.shared.tasks.boosts import boostable as can_reach
from app.reads import discovery


_FLAIR_HEX = re.compile(r'#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})')
PALETTE_SLOTS = 8


def _field_html(value):
    """The `field_html` filter: a profile field's value as safe HTML (app.profiles.field_html)."""
    return field_html(value)


def viewer_reply_ancestors(reply) -> list:
    """The replies above `reply` the viewer may see, top-down (app.reads.timeline.reply_ancestors)."""
    return reply_ancestors(reply, current_user.get_id() if has_request_context() else None)


def _tube():
    """app.reads.tube, looked up when called."""
    return tube


def is_tube_post(post) -> bool:
    """Whether the post belongs in Tube, the video and audio lens (app.reads.tube)."""
    return _tube().is_tube_post(post)


def is_audio_post(post) -> bool:
    """Whether the post plays sound alone, so its card and player show no picture frame."""
    return _tube().is_audio(post)


def watch_page(post) -> bool:
    """Whether a post's page is a watch page: it is in the lens and Tube is its home mode."""
    return _tube().is_tube_post(post) and _tube().home_mode_tube(post)


def video_sources(post) -> list[tuple[str, str]]:
    """The files a player may choose between, as (url, mime): an upload's own file then its smaller renditions, or a
    remote file's URL. Embeds have none."""
    media = media_of(post) or {}
    url = post.url or ''
    if media.get('status') == 'ready':
        mime = media.get('mime') if str(media.get('mime') or '').startswith('video/') else 'video/mp4'
        return [(url, mime)] + [(rendition_name(url, copy['side']), 'video/mp4') for copy in renditions_of(post)]
    source = _remote_video(url)
    return [source] if source else []


def _remote_video(url: str) -> tuple[str, str] | None:
    """(url, mime) when `url` names a video file by its extension, after its scheme is checked."""
    lowered = url.lower().split('?')[0]
    if utils.has_unsafe_url_scheme(url):   # a javascript: or data: "video" is no source, whatever it ends in
        return None
    if lowered.endswith(('.mp4', '.webm', '.mov', '.m4v')):
        return url, 'video/webm' if lowered.endswith('.webm') else 'video/mp4'
    return None


def tube_frame(post) -> tuple[str, str] | None:
    """The video file a Tube card shows the first frame of, as (url, mime), when the post has no picture to show: the
    server could not make one (a host that refuses servers), so the reader's browser reads the start of the file itself,
    as the post's own player would. A picture that is itself a video file (a Loops post whose frame failed) counts as
    none. None when there is a picture, or no video file.
    """
    if post.image_id:
        return _remote_video(post.image.thumbnail_url() or '')
    sources = video_sources(post)
    return sources[0] if sources else None


def post_captions(post) -> list:
    """The post's caption files, by label, for the player's track list."""
    return MediaCaption.query.filter_by(post_id=post.id).order_by(MediaCaption.label, MediaCaption.id).all()


def transcript_of(caption) -> list:
    """A caption file as a transcript, (start in seconds, text). Empty for one that cannot be read: they are stored
    cleaned, so only a row edited by hand.
    """
    try:
        return transcript(caption.vtt)
    except CaptionError:   # stored cleaned, so only a row edited by hand reaches here
        return []


def pinned_by_me(post) -> bool:
    """Whether the signed-in person has pinned this post to their profile. Ask only when somebody is signed in."""
    return ProfilePin.query.filter_by(user_id=current_user.id, post_id=post.id).first() is not None


def post_pinnable(post) -> bool:
    """Whether the viewer may pin this post to their profile."""
    return pinnable(post, current_user)


def my_profile_items() -> dict:
    """The signed-in person's pins (with their posts) and featured items, for their edit page."""
    pins = [(pin, utils.db.session.get(Post, pin.post_id)) for pin in pins_of(current_user)]
    features = []
    for item in features_of(current_user):
        model = {'post': Post, 'community': Community, 'feed': Feed}.get(item.kind)
        target = utils.db.session.get(model, item.target_id) if model and item.target_id else None
        # A target the owner may no longer see (a community gone private) is named no more, even to them
        features.append((item, target if visible_target(item.kind, target, current_user) else None))
    return {'pins': pins, 'features': features}


def _rgb(value) -> tuple | None:
    """A stored flair colour as (red, green, blue), or None unless it is a plain hex colour."""
    if not isinstance(value, str) or not _FLAIR_HEX.fullmatch(value.strip()):
        return None
    digits = value.strip()[1:]
    if len(digits) == 3:
        digits = ''.join(digit * 2 for digit in digits)
    return tuple(int(digits[index:index + 2], 16) for index in (0, 2, 4))


def flair_look(flair) -> dict:
    """How a flair chip is coloured: its own text and background colours when both are colours and meet 4.5:1; otherwise
    a slot of the community's flair palette (`m-flair-<n>`, by the flair's id), whose contrast with text every published
    token set has passed. A stored colour is never written into the page unless it is a plain hex colour, so nothing
    else reaches the style attribute.
    """
    text, background = _rgb(flair.text_color), _rgb(flair.background_color)
    if text is not None and background is not None and ratio(text, background) >= 4.5:
        return {'class': '', 'style': f'color: {flair.text_color.strip()}; background-color: '
                                      f'{flair.background_color.strip()}'}
    return {'class': f' m-flair-{(flair.id or 0) % PALETTE_SLOTS + 1}', 'style': ''}


def community_look(community) -> dict:
    """What the modern community page takes from its moderators' appearance choices: the header style, the banner's
    description and focal point, the sidebar's shown boxes in order, and the default mode. A remote community has none.
    """
    if not community.is_local():
        return dict(DEFAULT_LOOK, boxes=list(SIDEBAR_BOXES), mode=None)
    return dict(look_of(community), boxes=shown_boxes(community, current_user), mode=default_mode(community))


def _merged_theme_owner(community, members):
    """The community whose token set a community page takes (app.merged_theme.theme_owner)."""
    return theme_owner(community, members)


def _merged_theme_form(members) -> dict | None:
    """For the merged page's members disclosure: the choice and the options, for those who may set it."""
    if len(members or []) < 2 or not may_choose(current_user):
        return None
    return {'choice': current_choice(members)}


def _postable_members(members):
    """The members of a merged page the viewer may post in (app.merged_theme.postable)."""
    return postable(members or [], current_user)


def _context_banner(context):
    """A context's banner from its token set (app.tokens.context_banner)."""
    return context_banner(context)


def _token_preview_bridge() -> dict | None:
    """What a customizer's framed preview needs to take live changes; None on an ordinary page
    (app.tokens.preview.bridge).
    """
    return bridge()


def _customize_link(kind: str, owner_id) -> str | None:
    """The link to the customizer for owner (`kind`, `owner_id`), or None when the viewer gets none
    (app.tokens.customizer).
    """
    return customize_link(kind, owner_id)


def may_edit_theme(kind: str, owner_id) -> bool:
    """Whether the viewer may edit owner (`kind`, `owner_id`)'s token set: links to the editor show only then (the
    editor asks again)."""
    return has_request_context() and may_edit(kind, owner_id, current_user)


def profile_view(owner) -> dict:
    """What the profile page shows of its owner's customization, for the viewer: style, layout, pins, featured."""
    viewer = current_user if has_request_context() and current_user.is_authenticated else None
    return {'style': style_of(owner), 'layout': layout_for(owner, viewer),
            'pins': pinned_posts_for(owner, viewer), 'features': features_for(owner, viewer)}


def tube_up_next(post) -> list:
    """The posts a watch page offers next, for the viewer."""
    return _tube().up_next(current_user if has_request_context() and current_user.is_authenticated else None, post)


def media_chapters(post) -> list:
    """The post's chapters, for the player and the list beside it."""
    return chapters_of(post)


def boostable(post) -> bool:
    """Whether the post's boost can reach other servers (app.shared.tasks.boosts.boostable), for the boost control."""
    return can_reach(post)


def is_tube_community(community) -> bool:
    """Whether the community belongs in Tube."""
    return _tube().is_tube_community(community)


RAIL_TAGS = 5   # the rail lists the most recent, then a link to all


def rail_followed_tags() -> list:
    """The hashtags the signed-in person follows that the rail lists; none for a visitor."""
    if not current_user.is_authenticated:
        return []
    return discovery.followed_tags(current_user, RAIL_TAGS)


def register(app) -> None:
    """Give the modern templates the names above. Called once, when the app is built."""
    app.jinja_env.globals.update(
        token_stylesheets=tokens.token_stylesheets, boostable=boostable, reply_ancestors=viewer_reply_ancestors,
        is_tube_post=is_tube_post, is_audio_post=is_audio_post, watch_page=watch_page, video_sources=video_sources, tube_frame=tube_frame,
        post_captions=post_captions, transcript_of=transcript_of, tube_up_next=tube_up_next,
        media_chapters=media_chapters, is_tube_community=is_tube_community, pinned_by_me=pinned_by_me, post_pinnable=post_pinnable,
        my_profile_items=my_profile_items, profile_view=profile_view, may_edit_theme=may_edit_theme,
        community_look=community_look, flair_look=flair_look, customize_link=_customize_link,
        token_preview_bridge=_token_preview_bridge, merged_theme_owner=_merged_theme_owner,
        merged_theme_form=_merged_theme_form, postable_members=_postable_members, context_banner=_context_banner, community_styled=community_styled,
        theme_swatch=tokens.theme_swatch, own_set_shown=tokens.own_set_shown, rail_followed_tags=rail_followed_tags,
        popular_reactions=POPULAR_REACTIONS)
    app.jinja_env.filters['field_html'] = _field_html
