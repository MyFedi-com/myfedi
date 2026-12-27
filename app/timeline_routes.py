"""Microblog mode's pages, on the `ui` blueprint: the Following, Local and Federated timelines, and the composer. Live
on each timeline: app.timeline_live.

These are modern pages only. A classic viewer, or a script that is not a modern page's (`ui.modern_page`), is sent to
the classic page closest to each: Following to the home page's Subscribed tab, Local and Federated to the microblogs
community, the composer to the classic one; a post sent from one is a 400. A visitor asking for Following is sent to
Local.
"""
from __future__ import annotations

from flask import abort, current_app, flash, g, redirect, request, url_for
from flask_babel import _
from flask_login import current_user
from werkzeug.datastructures import MultiDict

from app import plugins, timeline_live, ui
from app.extensions import db
from app.activitypub.util import find_microblogging_community
from app.community.forms import CreateDiscussionForm
from app.connections.dispatch import offered_connections
from app.constants import POST_STATUS_REVIEWING, POST_TYPE_ARTICLE, SRC_WEB
from app.main.forms import NoteForm
from app.models import Instance, utcnow
from app.reading import caught_up_index
from app.reads import discovery, timeline
from app.shared import post as shared_post
from app.ui_routes import bp
from app.usage_stats import mark_error_page
from app.utils import (approval_required, can_create_post, joined_server_views, login_required, recently_upvoted_post_replies,
                       recently_upvoted_posts, render_template, user_filters_home, validation_required)
from wtforms import StringField

TABS = ('following', 'local', 'federated')
CLASSIC = {'following': '/home/subscribed', 'local': '/c/microblogs', 'federated': '/c/microblogs'}
COMPOSER_BOX = 'm_composer_box'   # the member's last show or hide of the post box, 'open' or 'closed' (composer_box.js)


class _NoteDiscussion(CreateDiscussionForm):
    """The shared post form, carrying the composer's content warning to shared.post (which reads it by name)."""
    content_warning = StringField()


def _with_connections(form: NoteForm) -> NoteForm:
    """`form` with the connected accounts it offers (`form.connections`, (connection, service) pairs), as the full
    compose form offers them for a post in the microblogs community."""
    form.connections = offered_connections(current_user, POST_TYPE_ARTICLE)
    return form


def _note_form() -> NoteForm:
    """A fresh composer: "this server only" starts as the member's own setting (User.microblogs_private), and the
    connected accounts ticked as the full compose form ticks them (a microblog post always to Bluesky), as the quick
    post box sends it.
    """
    form = _with_connections(NoteForm(formdata=None,
                                      private_microblog='private' if current_user.microblogs_private else 'public'))
    microblogs = find_microblogging_community(current_user.home_domain())
    form.crosspost_to.data = [connection.id for connection, service in form.connections
                              if service.ticked(connection, microblogs)]
    return form


def _modern() -> bool:
    """These routes have modern templates only: a classic viewer, or a script that is not a modern page's, gets none."""
    return ui.modern_page()


def _microblogs():
    """The viewer's home domain's microblogs community when the viewer may post in it, else None."""
    if not current_user.is_authenticated:
        return None
    microblogs = find_microblogging_community(current_user.home_domain())
    return microblogs if can_create_post(current_user, microblogs) else None


def _composer_open(live: bool) -> bool:
    """Whether the post box starts open. The tabs are whole pages, so the member's last show or hide holds across them;
    with none (or a value not ours) it is open on a plain timeline and folded on a live one, so arriving notes show."""
    choice = request.cookies.get(COMPOSER_BOX)
    return choice == 'open' if choice in ('open', 'closed') else not live


def _page(tab: str, form: NoteForm | None = None, status: int = 200):
    """One timeline page, or for htmx its entries alone. Opening the top of Following records the visit "You're caught
    up" counts from.
    """
    before = timeline.parse_cursor(request.args.get('before'))
    viewer = current_user if current_user.is_authenticated else None
    if tab == 'following':
        result = timeline.following(viewer, before)
    else:
        result = (timeline.local if tab == 'local' else timeline.federated)(viewer, before)
    caught_up = seen = None
    if tab == 'following' and before is None:
        # "You're caught up": the entries older than the last time the viewer saw this page's top
        seen = current_user.timeline_seen_at
        caught_up = caught_up_index(result.entries, seen, lambda entry: entry.at)
        current_user.timeline_seen_at = utcnow()
        db.session.commit()
    posts = [entry.post for entry in result.entries]
    context = dict(tab=tab, entries=result.entries, older=result.older, caught_up=caught_up,
                   seen_at=seen if caught_up is not None else None,   # the last visit, not this one
                   thread_lengths=timeline.thread_lengths(posts, viewer.id if viewer else None),
                   recently_upvoted=sorted(recently_upvoted_posts(viewer.id)) if viewer else [],
                   recently_upvoted_replies=sorted(recently_upvoted_post_replies(viewer.id)) if viewer else [],
                   content_filters=user_filters_home(viewer.id) if viewer else {},
                   title={'following': _('Following'), 'local': _('This server'), 'federated': _('Federated')}[tab])
    if request.headers.get('HX-Request'):
        return render_template('timeline/_entries.html', **context)
    microblogs = _microblogs()
    joined = sorted(joined_server_views(viewer.id)) if viewer else []
    live = timeline_live.page_context(tab, before is None, result.entries)
    context.update(form=form or (_note_form() if microblogs else None),
                   quiet_friends=timeline.quiet_friends(viewer) if viewer else [],
                   server_views=Instance.query.filter(Instance.id.in_(joined)).order_by(Instance.domain).all()
                   if joined else [],
                   composer_open=_composer_open(live['live']),
                   followed_tags=discovery.followed_tags(viewer, discovery.SIDE_SHOWN) if viewer else [],
                   trending_tags=discovery.side_trending_tags(viewer),
                   explore_servers=discovery.side_servers(viewer), **live)
    return render_template('timeline/timeline.html', **context), status


def _tab(tab: str):
    """The tab's page, or the classic page closest to it."""
    if not _modern():
        return redirect(CLASSIC[tab])
    return _page(tab)


@bp.route('/timeline', methods=['GET'])
def timeline_following():
    """The posts of the people the member follows; a visitor is sent to Local."""
    if not current_user.is_authenticated:
        return redirect(url_for('ui.timeline_local'))
    return _tab('following')


@bp.route('/timeline/local', methods=['GET'])
def timeline_local():
    """This server's microblog posts."""
    return _tab('local')


@bp.route('/timeline/federated', methods=['GET'])
def timeline_federated():
    """Every server's microblog posts."""
    return _tab('federated')


@bp.route('/timeline/servers', methods=['GET'])
def timeline_servers():
    """Servers to explore, the whole list: the side column's See more, SERVERS_PAGE a page. The modern UI's only;
    classic has no server views to join from a list.
    """
    if not _modern():
        return redirect(url_for('ui.timeline_following'))
    page = max(request.args.get('page', 1, type=int), 1)
    viewer = current_user if current_user.is_authenticated else None
    servers, more = discovery.servers(viewer, (page - 1) * discovery.SERVERS_PAGE, discovery.SERVERS_PAGE)
    return render_template('timeline/servers.html', title=_('Servers to explore'), servers=servers,
                           prev_url=url_for('ui.timeline_servers', page=page - 1) if page > 1 else None,
                           next_url=url_for('ui.timeline_servers', page=page + 1) if more else None)


@bp.route('/timeline/write', methods=['GET'])
@login_required
def timeline_write():
    """The composer as a page of its own: the Write a post link, for a page without the box or without scripts."""
    if not _modern():
        return redirect(url_for('main.add_post'))
    if _microblogs() is None:
        abort(403)
    return render_template('timeline/write.html', form=_note_form(), title=_('Write a post'))


@bp.route('/timeline/post', methods=['POST'])
@login_required
@validation_required
@approval_required
def timeline_post():
    """A note from the composer, made through the shared post path as the quick post box's is (shared.post.make_post:
    plugins, filters, visibility, this-server-only and federation all as there). htmx gets the new note for the top
    of the timeline; a plain form goes back to it. Only a modern page posts here: anything else is refused before
    a note is made, since every answer but the redirect is a modern template."""
    if not _modern():
        abort(400)
    microblogs = _microblogs()
    if microblogs is None:
        abort(403)
    form = _with_connections(NoteForm())
    if not form.validate_on_submit():
        if request.headers.get('HX-Request'):   # 200: htmx swaps no 4xx, and the errors are the answer
            return render_template('timeline/_composer.html', form=form)
        mark_error_page()   # a 422: not a visit, so no usage beacon
        return render_template('timeline/write.html', form=form, title=_('Write a post')), 422
    fields = MultiDict({'communities': str(microblogs.id), 'title': '', 'body': form.body.data.strip(),
                        'notify_author': 'y', 'timezone': current_user.timezone or 'UTC',
                        'visibility': form.visibility.data, 'content_warning': (form.content_warning.data or '').strip()})
    if language_id := current_user.language_id or g.site.language_id:   # none known: none sent, as the quick box
        fields['language_id'] = str(language_id)
    if form.private_microblog.data in ('public', 'private'):
        fields['private_microblog'] = form.private_microblog.data
    # none ticked is none (dispatch.form_choice), and only the author's own count
    fields.setlist('crosspost_to', [str(connection_id) for connection_id in form.crosspost_to.data or []])
    shared = _NoteDiscussion(formdata=fields, meta={'csrf': False})
    del shared.flair
    try:
        data = plugins.fire_hook('before_post_create', {
            'title': '', 'content': shared.body.data, 'community': microblogs.name, 'community_id': microblogs.id,
            'post_type': POST_TYPE_ARTICLE, 'user_id': current_user.id})
        shared.body.data = data.get('content', shared.body.data)
        post = shared_post.make_post(shared, microblogs, POST_TYPE_ARTICLE, SRC_WEB)
    except Exception:
        db.session.rollback()   # a failed flush leaves the session unusable, the logging below included
        current_app.logger.exception('note failed for user %s', current_user.get_id())
        flash(_('Your post was not accepted. Please check the server log for details.'), 'error')
        return redirect(url_for('ui.timeline_following'))
    if post.status == POST_STATUS_REVIEWING:
        flash(_('Because your account has not posted before we will review your post before allowing it to be published. Please wait.'), 'warning')
    if request.headers.get('HX-Request'):
        return render_template('timeline/_posted.html', post=post, form=_note_form(),
                               recently_upvoted=[], recently_upvoted_replies=[], thread_lengths={})
    return redirect(url_for('ui.timeline_following'))
