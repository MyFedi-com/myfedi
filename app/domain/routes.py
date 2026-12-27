from datetime import timezone
from random import randint

from flask import redirect, url_for, flash, request, make_response, current_app, abort, g
from flask_babel import _
from flask_login import current_user, login_required
from sqlalchemy import desc, or_, text

from app import constants
from app.extensions import db, cache, limiter
from app.branding import current_branding
from app.constants import POST_STATUS_REVIEWING, SRC_WEB
from app.domain import bp
from app.domain.forms import PostWarningForm
from app.inoculation import inoculation
from app.models import Post, Domain, Community, DomainBlock, read_posts
from app.shared.domain import block_domain, unblock_domain
from app.federation_urls import domain_site_name
from app.storefront import current_storefront, host_hidden_here, host_not_hidden_clause, is_local_host, storefront_link, storefront_url
from app.local_only import local_only_visible_rss, without_local_only
from app.visibility import listable_clause
from app.utils import quoted_etag, render_template, safe_redirect_target, permission_required, user_filters_posts, blocked_domains, \
    blocked_or_banned_instances, \
    recently_upvoted_posts, recently_downvoted_posts, request_etag_matches, feed_entry_body, \
    return_304, joined_or_modding_communities, login_required_if_private_instance, reported_posts, \
    moderating_communities_ids, block_honey_pot, user_pronouns, community_membership_private, check_anoobis, \
    calculate_rss_cache_timeout, refuse_if_private_instance, as_rss_reader
from app.rss_extras import RSSFeed


from app.permissions import user_access
@bp.route('/d/<domain_id>', methods=['GET', 'POST'])
@login_required_if_private_instance
@check_anoobis
def show_domain(domain_id):
    block_honey_pot()
    with limiter.limit('60/minute'):
        page = request.args.get('page', 1, type=int)

        if '.' in domain_id:
            domain = Domain.query.filter_by(name=domain_id, banned=False).first()
        else:
            # neither a name nor an id, so nothing to find. The id goes as a number, which PostgreSQL compares with
            # any integer column; as text beyond its range (or in digits not ASCII) it was refused, a 500
            if not (domain_id.isascii() and domain_id.isdigit()):
                abort(404)
            domain = db.session.get(Domain, int(domain_id)) or abort(404)
            if domain.banned:
                domain = None
        if domain and host_hidden_here(domain.name):   # a sister local-only domain: not shown off its own
            domain = None
        if domain:
            if user_access('manage blocklists', current_user.get_id()):
                form = PostWarningForm()
                if form.validate_on_submit():
                    domain.post_warning = form.post_warning.data
                    domain.warning_type = form.warning_type.data
                    db.session.commit()
                    flash(_('Saved'))
                form.post_warning.data = domain.post_warning
                form.warning_type.data = str(domain.warning_type)
            else:
                form = None
            if current_user.is_anonymous or current_user.ignore_bots == 1:
                posts = Post.query.join(Community, Community.id == Post.community_id). \
                    filter(Post.from_bot == False, Post.domain_id == domain.id, Community.banned == False,
                           Post.deleted == False, Post.status > POST_STATUS_REVIEWING, Post.microblog.is_not(True),
                           listable_clause(Post)). \
                    order_by(desc(Post.posted_at))
            else:
                posts = Post.query.join(Community).filter(Post.domain_id == domain.id, Community.banned == False,
                                                          Post.deleted == False,
                                                          Post.status > POST_STATUS_REVIEWING,
                                                          listable_clause(Post)).order_by(
                    desc(Post.posted_at))
            posts = without_local_only(posts, Post)   # every reader: off the onion its posts are no one's (F6)

            if current_user.is_authenticated:
                if current_user.ignore_reposters == 1:
                    posts = posts.filter(Post.from_reposter == False)
                instance_ids = blocked_or_banned_instances(current_user.id)
                if instance_ids:
                    posts = posts.filter(or_(Post.instance_id.not_in(instance_ids), Post.instance_id == None))
                content_filters = user_filters_posts(current_user.id)
                posts = posts.filter(or_(Community.private == False, Community.id.in_(community_membership_private(current_user.id))))
            else:
                posts = posts.filter(Community.private == False)
                content_filters = {}

            # don't show posts a user has already interacted with
            if current_user.is_authenticated and current_user.hide_read_posts:
                posts = posts.outerjoin(read_posts, (Post.id == read_posts.c.read_post_id) & (read_posts.c.user_id == current_user.id))
                posts = posts.filter(read_posts.c.read_post_id.is_(None))  # Filter where there is no corresponding read post for the current user

            # pagination
            posts = posts.paginate(page=page, per_page=100, error_out=False)
            next_url = url_for('domain.show_domain', domain_id=domain_id,
                               page=posts.next_num) if posts.has_next else None
            prev_url = url_for('domain.show_domain', domain_id=domain_id,
                               page=posts.prev_num) if posts.has_prev and page != 1 else None

            # Voting history
            if current_user.is_authenticated:
                recently_upvoted = recently_upvoted_posts(current_user.id)
                recently_downvoted = recently_downvoted_posts(current_user.id)
            else:
                recently_upvoted = []
                recently_downvoted = []

            return render_template('domain/domain.html', domain=domain, title=domain.name, posts=posts,
                                   POST_TYPE_IMAGE=constants.POST_TYPE_IMAGE, POST_TYPE_LINK=constants.POST_TYPE_LINK,
                                   POST_TYPE_VIDEO=constants.POST_TYPE_VIDEO,
                                   next_url=next_url, prev_url=prev_url, form=form,
                                   content_filters=content_filters, recently_upvoted=recently_upvoted,
                                   recently_downvoted=recently_downvoted,
                                   user_pronouns=user_pronouns(),
                                   reported_posts=reported_posts(current_user.get_id()),
                                   joined_communities=joined_or_modding_communities(current_user.get_id()),
                                   moderated_community_ids=moderating_communities_ids(current_user.get_id()),
                                   rss_feed=f"{storefront_url()}/d/{domain.id}/feed" if domain.post_count > 0 else None,
                                   rss_feed_name=f"{domain.name} on {current_branding().name}" if domain.post_count > 0 else None,
                                   inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                                   )
        else:
            abort(404)


@bp.route('/d/<domain_id>/feed', methods=['GET'])
@refuse_if_private_instance
@as_rss_reader
def show_domain_rss(domain_id):
    with limiter.limit('60/minute'):
        if '.' in domain_id:
            domain = Domain.query.filter_by(name=domain_id, banned=False).first()
        else:
            # neither a name nor an id, so nothing to find. The id goes as a number, which PostgreSQL compares with
            # any integer column; as text beyond its range (or in digits not ASCII) it was refused, a 500
            if not (domain_id.isascii() and domain_id.isdigit()):
                abort(404)
            domain = db.session.get(Domain, int(domain_id)) or abort(404)
            if domain.banned:
                domain = None
        if domain and host_hidden_here(domain.name):   # as show_domain
            domain = None
        if domain:
            # If nothing has changed since their last visit, return HTTP 304
            current_etag = f"{domain.id}_{hash(domain.post_count)}"
            if request_etag_matches(current_etag):
                return return_304(current_etag, 'application/rss+xml')

            posts = Post.query.join(Community, Community.id == Post.community_id). \
                filter(Post.from_bot == False, Post.domain_id == domain.id, Community.banned == False,
                       Post.deleted == False, Post.status > POST_STATUS_REVIEWING, Community.private == False,
                       Post.microblog.is_not(True), listable_clause(Post))
            posts = without_local_only(posts, Post, visible=local_only_visible_rss()).order_by(
                desc(Post.posted_at)).limit(20).all()
            # One entry per url: a domain's feed is its links, and cross-posts of one link would repeat it (D756's
            # twin). The newest post of each url is kept.
            seen_urls = set()
            posts = [post for post in posts if not post.url or not (post.url in seen_urls or seen_urls.add(post.url))]

            server_url = storefront_url()   # the visitor's storefront
            feed = RSSFeed(title = f'{domain.name} on {domain_site_name(current_storefront(), g.site)}',
                           link = f"{server_url}/d/{domain_id}",
                           description = ' ',
                           logo = f"{server_url}/static/images/apple-touch-icon.png",
                           self_link = f"{server_url}/d/{domain_id}/feed"
                         )

            response = make_response(feed.create_feed(posts, server_url))
            response.headers.set('Content-Type', 'application/rss+xml')
            response.headers.add_header('ETag', quoted_etag(f"{domain.id}_{hash(domain.post_count)}"))
            response.headers.add_header('Cache-Control', f'public, max-age={calculate_rss_cache_timeout(posts)}')
            return response
        else:
            abort(404)


@bp.route('/domains', methods=['GET'])
@login_required_if_private_instance
def domains():
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    domains = Domain.query.filter_by(banned=False)
    # A sister local-only domain's host, or a name under it, is not listed off its own storefront.
    if (shown := host_not_hidden_clause(Domain.name)) is not None:
        domains = domains.filter(shown)
    if search != '':
        domains = domains.filter(Domain.name.ilike(f'%{search}%'))
    domains = domains.order_by(Domain.name)
    domains = domains.paginate(page=page, per_page=100, error_out=False)

    ban_visibility_permission = False

    if user_access('manage blocklists', current_user.get_id()):
        ban_visibility_permission = True

    next_url = url_for('domain.domains', page=domains.next_num) if domains.has_next else None
    prev_url = url_for('domain.domains', page=domains.prev_num) if domains.has_prev and page != 1 else None

    return render_template('domain/domains.html', title='All known domains', domains=domains,
                           next_url=next_url, prev_url=prev_url, search=search,
                           ban_visibility_permission=ban_visibility_permission)


@bp.route('/domains/banned', methods=['GET'])
@login_required
def domains_blocked_list():

    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    domains = Domain.query.filter_by(banned=True)
    if (shown := host_not_hidden_clause(Domain.name)) is not None:   # as domains()
        domains = domains.filter(shown)
    if search != '':
        domains = domains.filter(Domain.name.ilike(f'%{search}%'))
    domains = domains.order_by(Domain.name)
    domains = domains.paginate(page=page, per_page=5000, error_out=False)

    next_url = url_for('domain.domains_blocked_list', page=domains.next_num) if domains.has_next else None
    prev_url = url_for('domain.domains_blocked_list', page=domains.prev_num) if domains.has_prev and page != 1 else None

    return render_template('domain/domains_blocked.html', title='Domains blocked on this instance', domains=domains,
                           next_url=next_url, prev_url=prev_url, search=search)


@bp.route('/domains/unban_all', methods=['POST'])
@login_required
@permission_required('manage blocklists')
def unban_all():
    db.session.execute(text('UPDATE "domain" SET banned = false'))
    db.session.commit()
    flash(_('All domains have been unbanned.'))
    return redirect(url_for('domain.domains_blocked_list'))


@bp.route('/d/<int:domain_id>/block', methods=['POST'])
@login_required
def domain_block(domain_id):
    domain = db.session.get(Domain, domain_id) or abort(404)

    block_domain(domain.name, SRC_WEB)

    if not is_local_host(domain.name):  # D581: our own domain was refused, with its own flash
        flash(_('%(name)s blocked.', name=domain.name))

    if request.headers.get("HX-Request"):
        resp = make_response()
        resp.headers["HX-Redirect"] = url_for("domain.show_domain", domain_id=domain.id)

        return resp

    return redirect(url_for('domain.show_domain', domain_id=domain.id))


@bp.route('/d/<int:domain_id>/unblock', methods=['POST'])
@login_required
def domain_unblock(domain_id):
    domain = db.session.get(Domain, domain_id) or abort(404)

    unblock_domain(domain.name, SRC_WEB)

    flash(_('%(name)s un-blocked.', name=domain.name))

    if request.headers.get("HX-Request"):
        resp = make_response()
        curr_url = request.headers.get("HX-Current-Url")

        # HX-Current-Url is optional; a caller who did not say where they are
        # cannot be sent back there (D756)
        if curr_url is None or "/d/" in curr_url:
            resp.headers["HX-Redirect"] = url_for("domain.show_domain", domain_id=domain.id)
        else:
            resp.headers["HX-Redirect"] = curr_url

        return resp

    # the Undo after a block (app.post.routes.flash_with_undo) comes back to where the block was made
    return redirect(safe_redirect_target(request.args.get('redirect'), url_for('domain.show_domain', domain_id=domain.id)))


@bp.route('/d/<int:domain_id>/ban', methods=['POST'])
@login_required
@permission_required('manage blocklists')
def domain_ban(domain_id):
    domain = db.session.get(Domain, domain_id) or abort(404)
    domain.banned = True
    db.session.commit()
    domain.purge_content()
    flash(_('%(name)s banned for all users and all content deleted.', name=domain.name))
    return redirect(url_for('domain.domains'))


@bp.route('/d/<int:domain_id>/unban', methods=['POST'])
@login_required
@permission_required('manage blocklists')
def domain_unban(domain_id):
    domain = db.session.get(Domain, domain_id) or abort(404)
    domain.banned = False
    db.session.commit()
    flash(_('%(name)s un-banned for all users.', name=domain.name))
    return redirect(url_for('domain.show_domain', domain_id=domain.id))
