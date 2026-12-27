"""Finding people and things from a Mastodon app: the profile directory, follow suggestions, hashtags followed and
featured, and oEmbed for a post's link.

- directory: the web's people page's list (app.reads.users.directory_people), `order=new` newest first, else the most
  active first; with `local`, this server's people only.
- suggestions: PieFed suggests nobody, so dismissing one changes nothing.
- hashtags (app.shared.featured): followed (their posts join the home timeline) and featured on the profile, each
  answered as the Tag. Only a hashtag PieFed knows.
- oembed: app.post.routes.oembed_document, for a URL naming a post on this domain, with the web's checks and rate.
"""
from urllib.parse import urlsplit

from flask import current_app, g, jsonify, request
from sqlalchemy import desc
from werkzeug.exceptions import HTTPException

from app.extensions import db, limiter
from app.mastodon import bp
from app.mastodon.extras import find_tag, tag_entity
from app.mastodon.statuses import Page
from app.models import FeaturedTag, Post, Tag, User
from app.oauth_server.protect import require_oauth
from app.post.routes import oembed_document
from app.reads.users import directory_people
from app.shared import featured
from app.storefront import current_instance_id, current_storefront, domain_base_url, normalise_host

DIRECTORY_LIMIT, DIRECTORY_MOST = 40, 80
OEMBED_CACHE_AGE = 86400


def _number(name: str, default: int) -> int:
    """A number of the query, or `default` for one missing or no number."""
    value = request.args.get(name, '')
    return int(value) if value.isdigit() and len(value) < 10 else default


@bp.route('/api/v1/directory')
@require_oauth('read:accounts', optional=True)
def directory():
    """The profile directory, a page by `offset` and `limit`."""
    local = request.args.get('local', '').lower() in ('1', 'true')
    people = directory_people(g.oauth_user.id if g.oauth_user else None, current_instance_id() if local else None)
    if request.args.get('order') == 'new':
        people = people.order_by(desc(User.created), desc(User.id))
    else:
        people = people.order_by(desc(User.post_count + User.post_reply_count + User.reputation), desc(User.id))
    found = people.offset(_number('offset', 0)).limit(min(max(_number('limit', DIRECTORY_LIMIT), 1), DIRECTORY_MOST)).all()
    listing = Page(g.oauth_user, [])
    listing.authors.update({person.id: person for person in found})
    return jsonify([listing.account(person) for person in found])


@bp.route('/api/v1/suggestions')
@require_oauth('read', optional=True)
def suggestions():
    """Always empty: PieFed suggests nobody."""
    return jsonify([])


@bp.route('/api/v1/suggestions/<int:account_id>', methods=['DELETE'])
@require_oauth('read')
def dismiss_suggestion(account_id):
    """Nothing to dismiss, so it always succeeds."""
    return jsonify({})


def _tag_or_404(name: str):
    """(the hashtag, None), or (None, the 404 answer)."""
    tag = find_tag(name)
    return (tag, None) if tag is not None else (None, (jsonify({'error': 'Record not found'}), 404))


def _act_on_tag(name: str, action):
    """Runs one of app.shared.featured's functions on the hashtag for the person: the Tag after it, or the refusal."""
    tag, missing = _tag_or_404(name)
    if missing:
        return missing
    try:
        action(g.oauth_user.id, tag)
    except Exception as refused:
        return jsonify({'error': f'Validation failed: {TAG_REFUSALS.get(str(refused), str(refused))}'}), 422
    return jsonify(tag_entity(tag))


TAG_REFUSALS = {'too_many': 'you follow or feature as many hashtags as can be'}


@bp.route('/api/v1/tags/<name>/follow', methods=['POST'])
@require_oauth('write:follows')
def follow_tag(name):
    """Follows a hashtag, whose posts then join the home timeline."""
    return _act_on_tag(name, featured.follow_tag)


@bp.route('/api/v1/tags/<name>/unfollow', methods=['POST'])
@require_oauth('write:follows')
def unfollow_tag(name):
    """Stops following a hashtag."""
    return _act_on_tag(name, featured.unfollow_tag)


@bp.route('/api/v1/tags/<name>/feature', methods=['POST'])
@require_oauth('write:accounts')
def feature_tag_by_name(name):
    """Features a hashtag on the person's profile, by its name (Mastodon 4.4's way)."""
    return _act_on_tag(name, featured.feature_tag)


@bp.route('/api/v1/tags/<name>/unfeature', methods=['POST'])
@require_oauth('write:accounts')
def unfeature_tag_by_name(name):
    """Takes a hashtag off the person's profile, by its name."""
    return _act_on_tag(name, featured.unfeature_tag)


@bp.route('/api/v1/featured_tags', methods=['POST'])
@require_oauth('write:accounts')
def feature_tag():
    """Features the hashtag `name` on the person's profile: a FeaturedTag. Only a hashtag PieFed knows and has not
    banned (422 otherwise)."""
    body = request.get_json(silent=True)
    fields = body if isinstance(body, dict) else request.form
    name = fields.get('name')
    tag = find_tag(name.strip().lstrip('#')) if isinstance(name, str) and name.strip() else None
    if tag is None:
        return jsonify({'error': 'Validation failed: Tag is not a hashtag in use here'}), 422
    try:
        row = featured.feature_tag(g.oauth_user.id, tag)
    except Exception as refused:
        return jsonify({'error': f'Validation failed: {TAG_REFUSALS.get(str(refused), str(refused))}'}), 422
    return jsonify(featured_tag_entity(row, g.oauth_user))


@bp.route('/api/v1/featured_tags/<featured_id>', methods=['DELETE'])
@require_oauth('write:accounts')
def unfeature_tag(featured_id):
    """Takes a hashtag off the person's profile, by the FeaturedTag's id."""
    row = FeaturedTag.query.filter_by(id=int(featured_id), user_id=g.oauth_user.id).first() \
        if featured_id.isdigit() and len(featured_id) < 10 else None
    if row is None:
        return jsonify({'error': 'Record not found'}), 404
    featured.unfeature_tag(g.oauth_user.id, db.session.get(Tag, row.tag_id))
    return jsonify({})


def featured_tag_entity(row: FeaturedTag, owner: User) -> dict:
    """Mastodon's FeaturedTag: its count and newest date are what anyone may list of the owner's (app.shared.featured)."""
    tag = db.session.get(Tag, row.tag_id)
    count, newest = featured.tag_use(owner, tag.id)
    return {'id': str(row.id), 'name': tag.display_as or tag.name,
            'url': f'{domain_base_url(current_storefront())}/tag/{tag.name}', 'statuses_count': count,
            'last_status_at': newest.date().isoformat() if newest else None}


def _post_of(url: str) -> Post | None:
    """The post a URL on this domain names (its page, by any of the routes that take its id), or None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or normalise_host(parts.netloc or '') != normalise_host(request.host):
        return None
    try:
        _endpoint, args = current_app.url_map.bind(request.host).match(parts.path or '/', method='GET')
    except HTTPException:
        return None
    post_id = args.get('post_id')
    return db.session.get(Post, post_id) if isinstance(post_id, int) and 0 < post_id < 2 ** 31 else None


@bp.route('/api/oembed')
@require_oauth('read', optional=True)
def oembed():
    """oEmbed's description of a post, by its URL. A post the web would not show the reader answers as one that is not
    there."""
    with limiter.limit('10/minute'):
        post = _post_of(request.args.get('url', ''))
        if post is None:
            return jsonify({'error': 'Record not found'}), 404
        try:
            document = oembed_document(post)
        except HTTPException:
            return jsonify({'error': 'Record not found'}), 404
        return jsonify({**document, 'author_url': post.author.public_url(), 'cache_age': OEMBED_CACHE_AGE})
