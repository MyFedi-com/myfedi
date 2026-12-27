"""The instance's documents beyond v1 and v2 (app.mastodon.instance): its extended description, privacy policy and
terms, the servers it knows, its weekly activity, and its translator's language pairs.

- extended_description: the CMS page at /about where there is one, else the domain's own about text.
- privacy_policy: the CMS page at /privacy where there is one, else the page PieFed ships. These two and the terms are
  open on a private instance, as their web pages are; a CMS page for members only is answered to a signed-in person
  alone.
- terms_of_service: the site's terms URL, 404 where none is set. PieFed keeps no dated versions, so the one there is
  is the only one a date finds.
- peers: the domains of the servers this one has met, but for those lost, banned, hidden here or hosted here.
- activity: twelve weeks of local statuses, sign-ups and logins. PieFed keeps only when an account was last seen, so
  an earlier week leaves out whoever came back since.
- translation_languages: the translator's (TRANSLATE_ENDPOINT) pairs; none when none is set up.

A time PieFed does not keep (when a text was last changed) is the epoch.
"""
import re
from datetime import datetime, timedelta

from flask import current_app, g, jsonify
from markupsafe import escape

from app.extensions import cache, db
from app.branding import own_value
from app.mastodon import bp
from app.mastodon.entities import timestamp
from app.models import BannedInstances, CmsPage, Instance, Post, PostReply, User, utcnow
from app.oauth_server.protect import require_oauth
from app.storefront import current_instance_id, current_storefront, hidden_instance_ids, hosted_instance_ids, on_domain
from app.translation import LibreTranslateAPI
from app.utils import allowlist_html

UNKNOWN = '1970-01-01T00:00:00.000Z'
_LAYOUT = re.compile(r'</?(?:div|main)\b[^>]*>')
WEEKS = 12


def _page(url: str):
    """The CMS page at `url`, as the web's page finds it, and whether the viewer may read it: (page or None, refused)."""
    page = CmsPage.query.filter(CmsPage.url == url).first()
    return page, page is not None and page.members_only and g.oauth_user is None


def _members_only():
    """The refusal of a CMS page for members only, to someone not signed in."""
    return jsonify({'error': 'This page is for members'}), 401


@bp.route('/api/v1/instance/extended_description')
@require_oauth('read', optional=True, public=True)
def extended_description():
    """Mastodon's extended description of the instance."""
    page, refused = _page('/about')
    if refused:
        return _members_only()
    if page is not None:
        return jsonify({'content': page.body_html or '', 'updated_at': timestamp(page.edited_at or page.created_at)})
    return jsonify({'content': own_value(current_storefront(), 'about_html'), 'updated_at': UNKNOWN})


def _shipped_privacy() -> str:
    """The privacy page PieFed ships, its text without the page around it (its layout's div and main)."""
    template = current_app.jinja_env.get_template('privacy.html')
    context = {}
    current_app.update_template_context(context)
    page = ''.join(template.blocks['app_content'](template.new_context(context)))
    return _LAYOUT.sub('', page).strip()


@bp.route('/api/v1/instance/privacy_policy')
@require_oauth('read', optional=True, public=True)
def privacy_policy():
    """The instance's privacy policy."""
    page, refused = _page('/privacy')
    if refused:
        return _members_only()
    if page is not None:
        return jsonify({'content': page.body_html or '', 'updated_at': timestamp(page.edited_at or page.created_at)})
    return jsonify({'content': _shipped_privacy(), 'updated_at': UNKNOWN})


def _terms():
    """Mastodon's TermsOfService holding a link to the site's terms, or None when no URL is set."""
    url = (g.site.tos_url or '').strip()
    if not url:
        return None
    link = allowlist_html(f'<p><a href="{escape(url)}">{escape(url)}</a></p>')
    return {'content': link, 'effective': True, 'effective_date': UNKNOWN[:10], 'succeeded_by': None}


@bp.route('/api/v1/instance/terms_of_service')
@require_oauth('read', optional=True, public=True)
def terms_of_service():
    """The terms in effect now."""
    terms = _terms()
    return jsonify(terms) if terms is not None else (jsonify({'error': 'Record not found'}), 404)


@bp.route('/api/v1/instance/terms_of_service/<date>')
@require_oauth('read', optional=True, public=True)
def terms_of_service_on(date):
    """The version in effect on `date` (YYYY-MM-DD): the one there is, from its date on."""
    terms = _terms()
    try:
        asked = datetime.strptime(date, '%Y-%m-%d').date() if len(date) == 10 else None
    except ValueError:
        asked = None
    if terms is None or asked is None or asked.isoformat() < terms['effective_date']:
        return jsonify({'error': 'Record not found'}), 404
    return jsonify(terms)


@bp.route('/api/v1/instance/peers')
@require_oauth('read', optional=True)
def peers():
    """The servers this one knows, but for those banned, gone, hidden on this domain or hosted here."""
    banned = db.session.query(BannedInstances.domain)
    hidden = hidden_instance_ids() | set(hosted_instance_ids())
    servers = Instance.query.filter(Instance.gone_forever.is_(False), Instance.domain.is_not(None),
                                    Instance.domain.not_in(banned)).order_by(Instance.domain)
    return jsonify([server.domain for server in servers if server.id not in hidden])


def _week_start(moment: datetime) -> datetime:
    """Midnight of the Monday of `moment`'s week."""
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())  # Mastodon's weeks begin on Monday


def _count(query, column, start: datetime, end: datetime) -> int:
    """The rows of `query` whose `column` is in [start, end)."""
    return query.filter(column >= start, column < end).count()


@bp.route('/api/v1/instance/activity')
@require_oauth('read', optional=True)
def activity():
    """The last WEEKS weeks' figures, newest first."""
    here, domain = current_instance_id(), current_storefront()
    people = User.query.filter(User.ap_id.is_(None), User.deleted.is_(False), on_domain(domain))
    posts = Post.query.filter(Post.instance_id == here, Post.deleted.is_(False))
    replies = PostReply.query.filter(PostReply.instance_id == here, PostReply.deleted.is_(False))
    weeks, start = [], _week_start(utcnow())
    for _ in range(WEEKS):
        end = start + timedelta(days=7)
        weeks.append({'week': str(int((start - datetime(1970, 1, 1)).total_seconds())),
                      'statuses': str(_count(posts, Post.created_at, start, end) +
                                      _count(replies, PostReply.created_at, start, end)),
                      'logins': str(_count(people, User.last_seen, start, end)),
                      'registrations': str(_count(people, User.created, start, end))})
        start -= timedelta(days=7)
    return jsonify(weeks)


@cache.memoize(timeout=86400)
def _asked_pairs(endpoint: str) -> dict:
    """{source: [targets]} as the translator lists its languages, kept a day. Raises when it cannot be asked, which
    is not kept."""
    languages = LibreTranslateAPI(endpoint, api_key=current_app.config['TRANSLATE_KEY']).languages()
    return {language['code']: [target for target in language.get('targets', []) if target != language['code']]
            for language in languages if isinstance(language, dict) and language.get('code')}


def _language_pairs(endpoint: str) -> dict:
    """The translator's pairs, or none while it is down; the failure is not cached, so it is asked again next time."""
    try:
        return _asked_pairs(endpoint)
    except Exception:
        current_app.logger.warning('the translator could not list its languages')
        return {}


@bp.route('/api/v1/instance/translation_languages')
@require_oauth('read', optional=True)
def translation_languages():
    """The language pairs a status can be translated between."""
    endpoint = current_app.config['TRANSLATE_ENDPOINT']
    return jsonify(_language_pairs(endpoint) if endpoint else {})
