"""Tube mode's pages, on the `ui` blueprint: the grid's kiosks, and the captions and chapters of a video or an episode.

The grid is a modern page only: a classic viewer, or a script that is not a modern page's (`ui.modern_page`), is sent to
the home page's Videos & Podcasts filter, the closest classic page.
"""
from __future__ import annotations

from flask import abort, redirect, request, url_for
from flask_babel import lazy_gettext as _l
from flask_login import current_user

from app import ui
from app.reads import tube
from app.ui_routes import bp
from app.utils import recently_upvoted_posts, render_template, user_filters_home

TITLES = {'trending': _l('Trending'), 'recent': _l('Recent'), 'subscriptions': _l('Subscriptions'), 'local': _l('This server')}


@bp.route('/tube', methods=['GET'])
@bp.route('/tube/<kiosk>', methods=['GET'])
def tube_grid(kiosk: str = 'trending'):
    """One kiosk of the grid. Subscriptions sends a visitor to Recent."""
    if kiosk not in tube.KIOSKS:
        abort(404)
    if not ui.modern_page():
        return redirect('/home/new/media')
    viewer = current_user if current_user.is_authenticated else None
    if kiosk == 'subscriptions' and viewer is None:
        return redirect(url_for('ui.tube_grid', kiosk='recent'))
    page = request.args.get('page', 1, type=int)
    page = page if 0 < page <= 1000 else 1   # the browser's number: bounded
    posts = tube.kiosk(viewer, kiosk, page)
    return render_template('tube/grid.html', kiosk=kiosk, posts=posts, title=str(TITLES[kiosk]),
                           content_filters=user_filters_home(viewer.id) if viewer else {},
                           recently_upvoted=sorted(recently_upvoted_posts(viewer.id)) if viewer else [],
                           prev_url=url_for('ui.tube_grid', kiosk=kiosk, page=posts.prev_num) if posts.has_prev else None,
                           next_url=url_for('ui.tube_grid', kiosk=kiosk, page=posts.next_num) if posts.has_next else None)


from flask import Response, flash   # noqa: E402

from app.extensions import db, limiter   # noqa: E402
from app.main.forms import CaptionForm, ChaptersForm   # noqa: E402
from app.media_captions import (MAX_CAPTIONS, CaptionError, chapters_of, chapters_text, clean_vtt,   # noqa: E402
                                parse_chapters, with_chapters)
from app.models import MediaCaption, Post   # noqa: E402
from app.post.routes import refuse_invisible, refuse_unpublished_post   # noqa: E402
from app.post.util import NEEDS_LOGIN, post_refusal   # noqa: E402
from app.utils import login_required, user_access, user_banned_from_community, user_ip_banned   # noqa: E402


def _watchable(post_id: int) -> Post:
    """A video or an episode the viewer may see: 404 for anything else, as its page would answer. It applies the post
    page's own gates too: a private community's members only, NSFW and NSFL for those signed in, the restricted
    countries.
    """
    post = db.session.get(Post, post_id) if 0 < post_id <= 2 ** 31 - 1 else None
    if post is None or not tube.is_tube_post(post):
        abort(404)
    refuse_invisible(post)
    refuse_unpublished_post(post)
    if not ui.sees_deleted(post):   # a deleted one is staff's to see, as on its page
        abort(404)
    # A visitor asked to log in is told no more than 404
    refusal = post_refusal(post)
    if refusal is not None:
        abort(404 if refusal == NEEDS_LOGIN else refusal)
    return post


def may_edit_media(post: Post) -> bool:
    """Who may add captions and chapters: the author, the community's moderators, and site moderators; never someone
    banned, from the site, from posting, from the community, or by address, as for editing the post.
    """
    if not current_user.is_authenticated or not media_editor_in_good_standing(current_user, post):
        return False
    return (post.user_id == current_user.id or post.community.is_moderator(current_user) or
            user_access('moderate all communities', current_user.get_id(), on=post))


def media_editor_in_good_standing(user, post: Post) -> bool:
    """Whether `user` is under none of the bans that stop them editing the post."""
    return not (user.banned or user.ban_posts or user_banned_from_community(user.id, post.community_id) or
                user_ip_banned())


def captions_of(post: Post) -> list[MediaCaption]:
    """The post's caption files, by label."""
    return MediaCaption.query.filter_by(post_id=post.id).order_by(MediaCaption.label, MediaCaption.id).all()


@bp.route('/post/<int:post_id>/captions/<int:caption_id>.vtt', methods=['GET'])
def caption_track(post_id: int, caption_id: int):
    """A caption track, to whoever may see its post (the player asks for it as a <track>)."""
    post = _watchable(post_id)
    caption = db.session.get(MediaCaption, caption_id) if 0 < caption_id <= 2 ** 31 - 1 else None
    if caption is None or caption.post_id != post.id:
        abort(404)
    response = Response(caption.vtt, mimetype='text/vtt')
    response.headers['Content-Disposition'] = f'inline; filename="captions-{caption.id}.vtt"'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'private, no-store'   # its post may be followers-only or a private community's
    return response


def _captions_page(post, caption_form=None, chapters_form=None, status=200):
    """The captions and chapters page, with whichever form was refused shown again with its errors."""
    chapters_form = chapters_form or ChaptersForm(formdata=None, chapters=chapters_text(chapters_of(post)))
    return render_template('post/captions.html', post=post, captions=captions_of(post), title=_l('Captions and chapters'),
                           caption_form=caption_form or CaptionForm(formdata=None), chapters_form=chapters_form,
                           room=len(captions_of(post)) < MAX_CAPTIONS), status


@bp.route('/post/<int:post_id>/captions', methods=['GET'])
@login_required
def captions_page(post_id: int):
    """The page to add captions and chapters on, for those who may."""
    post = _watchable(post_id)
    if not may_edit_media(post):
        abort(403)
    return _captions_page(post)


@bp.route('/post/<int:post_id>/captions', methods=['POST'])
@limiter.limit('10 per minute')   # each upload is parsed: a burst of them is refused
@login_required
def caption_add(post_id: int):
    """Add a caption file, up to MAX_CAPTIONS. What is stored is `clean_vtt` of the upload, never the upload itself."""
    post = _watchable(post_id)
    if not may_edit_media(post):
        abort(403)
    form = CaptionForm()
    if len(captions_of(post)) >= MAX_CAPTIONS:
        form.caption_file.errors = [str(_l('This has as many caption files as it can have.'))]
        return _captions_page(post, caption_form=form, status=400)
    if not form.validate_on_submit():
        return _captions_page(post, caption_form=form, status=400)
    try:
        vtt = clean_vtt(form.caption_file.data.read(512 * 1024 + 1))
    except CaptionError as refused:
        form.caption_file.errors = [str(refused)]
        return _captions_page(post, caption_form=form, status=400)
    db.session.add(MediaCaption(post_id=post.id, language=form.language.data, label=form.label.data.strip(), vtt=vtt,
                                user_id=current_user.id))
    db.session.commit()
    flash(_l('Captions added.'))
    return redirect(url_for('ui.captions_page', post_id=post.id))


@bp.route('/post/<int:post_id>/captions/<int:caption_id>/delete', methods=['POST'])
@login_required
def caption_delete(post_id: int, caption_id: int):
    """Delete one of the post's caption files."""
    post = _watchable(post_id)
    if not may_edit_media(post):
        abort(403)
    caption = db.session.get(MediaCaption, caption_id) if 0 < caption_id <= 2 ** 31 - 1 else None
    if caption is None or caption.post_id != post.id:
        abort(404)
    db.session.delete(caption)
    db.session.commit()
    flash(_l('Captions deleted.'))
    return redirect(url_for('ui.captions_page', post_id=post.id))


@bp.route('/post/<int:post_id>/chapters', methods=['POST'])
@login_required
def chapters_save(post_id: int):
    """Replace the post's chapters with the form's; an empty form removes them."""
    post = _watchable(post_id)
    if not may_edit_media(post):
        abort(403)
    form = ChaptersForm()
    if not form.validate_on_submit():
        return _captions_page(post, chapters_form=form, status=400)
    try:
        chapters = parse_chapters(form.chapters.data)
    except CaptionError as refused:
        form.chapters.errors = [str(refused)]
        return _captions_page(post, chapters_form=form, status=400)
    with_chapters(post, chapters)
    db.session.commit()
    flash(_l('Chapters saved.'))
    return redirect(url_for('ui.captions_page', post_id=post.id))
