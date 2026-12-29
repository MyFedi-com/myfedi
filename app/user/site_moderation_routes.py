"""The pages by which somebody who runs one domain silences an account of it and reports one to the site's admins
(app.shared.site_moderation). They are reached from the account's profile and from the menus of its posts and comments,
and show nothing of the account but its name, unlike the admin's user pages.

`register` adds them to the user blueprint, which app.user passes in: a module that imported the blueprint from there
would join that package's import cycle.
"""
from flask import abort, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user

from app.community_access import may_read_community
from app.constants import POST_STATUS_PUBLISHED
from app.extensions import db
from app.local_only import hidden_here, switched_off
from app.models import Post, PostReply, User
from app.shared import site_moderation
from app.user.forms import ReportToAdminsForm, SilenceUserForm
from app.user.utils import user_for_actor
from app.utils import login_required, render_template, user_access
from app.visibility import can_view


def _person(actor: str, allowed) -> User:
    """The account a page is about: 404 for none, 403 where `allowed` (a check of app.shared.site_moderation) refuses
    the current user, who may themselves be banned."""
    person = user_for_actor(actor) or abort(404)
    if current_user.banned or not allowed(current_user, person):
        abort(403)
    return person


def _profile(person: User):
    """Back to the account's profile."""
    return redirect(url_for('activitypub.user_profile', actor=person.link()))


@login_required
def silence_profile(actor):
    """Silence an account, after a page that says what it does and takes a message for the member."""
    person = _person(actor, site_moderation.may_silence)
    form = SilenceUserForm()
    if form.validate_on_submit():
        if site_moderation.silence(current_user, person, form.text.data):
            flash(_('%(name)s has been silenced.', name=person.display_name()))
        else:
            flash(_('%(name)s is silenced already.', name=person.display_name()), 'warning')
        return _profile(person)
    return render_template('user/user_silence.html', title=_('Silence %(name)s', name=person.display_name()), form=form,
                           user=person)


@login_required
def unsilence_profile(actor):
    """Lift an account's silence."""
    person = _person(actor, site_moderation.may_silence)
    if site_moderation.lift_silence(current_user, person):
        flash(_('%(name)s is no longer silenced.', name=person.display_name()))
    else:
        flash(_('%(name)s is not silenced.', name=person.display_name()), 'warning')
    return _profile(person)


def _content_of(person: User) -> Post | PostReply | None:
    """The post (`post`) or comment (`comment`) the address names as what prompted the report, or None when it names
    neither. A 404 unless it is `person`'s and the current user may open it, so that the form confirms nothing they
    cannot see; whoever moderates the community may name a post still waiting for approval."""
    if 'post' in request.args:
        content = db.session.get(Post, request.args.get('post', 0, type=int))
    elif 'comment' in request.args:
        content = db.session.get(PostReply, request.args.get('comment', 0, type=int))
    else:
        return None
    if content is None or content.user_id != person.id or content.deleted or hidden_here(content) or \
            not can_view(content, current_user.id) or switched_off(content, current_user.id) or \
            not may_read_community(content.community, current_user.id):
        abort(404)
    post = content if isinstance(content, Post) else content.post
    if post.status < POST_STATUS_PUBLISHED and not post.community.is_moderator() and \
            not user_access('moderate all communities', current_user.id, on=post):
        abort(404)
    return content


@login_required
def report_profile_to_admins(actor):
    """Report an account, or a post or comment of theirs, to the site's admins."""
    person = _person(actor, site_moderation.may_report_to_admins)
    about = _content_of(person)
    if person.reports == -1:
        flash(_('The admins have already assessed reports about this person and ignore further ones.'), 'warning')
        return _profile(person)
    form = ReportToAdminsForm()
    if form.validate_on_submit():
        site_moderation.report_to_admins(current_user, person, form.reasons_to_string(form.reasons.data),
                                         form.description.data, about)
        flash(_('The admins have been told. You will be notified when they have dealt with it.'))
        return _profile(person)
    return render_template('user/user_report.html', title=_('Report to the admins'), form=form, user=person,
                           to_admins=True)


def register(blueprint) -> None:
    """Add the pages to `blueprint`, the user pages' own."""
    blueprint.add_url_rule('/u/<actor>/silence', view_func=silence_profile, methods=['GET', 'POST'])
    blueprint.add_url_rule('/u/<actor>/unsilence', view_func=unsilence_profile, methods=['POST'])
    blueprint.add_url_rule('/u/<actor>/report_to_admins', view_func=report_profile_to_admins, methods=['GET', 'POST'])
