"""app/errors/handlers.py, plus app/admin/constants.py and the NNTP blueprint.

The 401, 429 and 500 handlers run only when a request fails, and no route here fails by itself. A test cannot add one,
because the app is session-scoped and takes no routes after its first request, and calling the handler directly skips
the hook that sets `g.site`, which the templates need. So an existing route is made to fail (see `failing_request`).
"""
import pytest
from unittest.mock import patch
from sqlalchemy import text
from werkzeug.exceptions import Unauthorized, TooManyRequests

from app import db
from app.models import CmsPage, Site, Tag
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    """An open instance with the Site row the error templates read through g.site."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return instance, burn


def _cms_page(url='/about-us', title='About us'):
    page = CmsPage(url=url, title=title, body='hello', body_html='<p>hello</p>')
    db.session.add(page)
    db.session.commit()
    return page


@pytest.fixture
def failing_request(app):
    """Make /tags fail with the exception handed in, through the whole request, and return the response.

    PROPAGATE_EXCEPTIONS is restored even if the test fails, because leaving it off would make every later test swallow
    its own errors.
    """
    def run(exception, side_effect=None):
        app.config['PROPAGATE_EXCEPTIONS'] = False
        try:
            with patch('app.tag.routes.render_template',
                       side_effect=side_effect or exception):
                return app.test_client().get('/tags')
        finally:
            app.config['PROPAGATE_EXCEPTIONS'] = None
    return run


def test_a_mistyped_url_gets_the_404_page(app, db_session):
    _seed()
    client = app.test_client()

    response = client.get('/no/such/path')

    assert response.status_code == 404
    assert b'Oops, something is broken!' in response.data


@pytest.mark.parametrize('path', [
    '/static/nosuch.txt',
    '/api/nosuch',
    '/.well-known/nosuch',
    '/admin/nosuch',
    '/auth/nosuch',
    '/nosuch.png',
    '/nosuch.woff2',
])
def test_a_path_that_cannot_be_a_page_skips_the_lookup(app, db_session, path):
    """One path per prefix and two for the extensions. That these skip the CmsPage lookup is proved by the next test."""
    _seed()
    client = app.test_client()

    response = client.get(path)

    assert response.status_code == 404
    assert b'Oops, something is broken!' in response.data


@pytest.mark.parametrize('path', [
    '/static/trap',
    '/api/trap',
    '/.well-known/trap',
    '/admin/trap',
    '/auth/trap',
    '/trap.png',
    '/trap.woff2',
    '/trap.txt',
])
def test_the_fast_path_does_not_look_for_a_page(app, db_session, path):
    """Both ways answer 404 with the same page, so only a CmsPage at such a url can tell them apart: it is not served,
    because the lookup never happens. One path per prefix or extension, so none can be dropped unnoticed.
    """
    _seed()
    _cms_page(url=path, title='Trap')
    client = app.test_client()

    response = client.get(path)

    assert response.status_code == 404
    assert b'Trap' not in response.data


def test_a_cms_page_is_served_at_its_own_url(app, db_session):
    """No route matches, so Flask raises 404 and the handler answers with the page, at 200."""
    _seed()
    _cms_page()
    client = app.test_client()

    response = client.get('/about-us')

    assert response.status_code == 200
    assert b'About us' in response.data


def test_a_url_with_no_page_behind_it_is_still_a_404(app, db_session):
    """There is a page at another url, so the query runs and finds nothing."""
    _seed()
    _cms_page(url='/elsewhere')
    client = app.test_client()

    response = client.get('/no/such/path')

    assert response.status_code == 404
    assert b'elsewhere' not in response.data


def test_an_unauthorised_request_gets_the_401_page(app, db_session, failing_request):
    _seed()

    response = failing_request(Unauthorized())

    assert response.status_code == 401
    assert b'<!doctype html>' in response.data


def test_a_rate_limited_request_gets_the_429_page(app, db_session, failing_request):
    _seed()

    response = failing_request(TooManyRequests())

    assert response.status_code == 429
    assert b'Too many requests' in response.data


def test_an_unhandled_exception_gets_the_500_page(app, db_session, failing_request):
    _seed()

    response = failing_request(RuntimeError('boom'))

    assert response.status_code == 500
    assert b'<!doctype html>' in response.data


def _poison_then(exception):
    """A side effect that breaks the session's transaction, then raises.

    After a failed statement every later query on the session raises until something rolls back. Only in that state can
    a test see the handlers' rollback.
    """
    def side_effect(*args, **kwargs):
        try:
            db.session.execute(text('SELECT nonexistent_column_zz FROM "user"'))
        except Exception:
            pass
        raise exception
    return side_effect


def test_a_poisoned_session_is_unusable_without_a_rollback(app, db_session):
    """The control for the two tests below: the poison works."""
    _seed()
    try:
        db.session.execute(text('SELECT nonexistent_column_zz FROM "user"'))
    except Exception:
        pass

    with pytest.raises(Exception):
        Tag.query.count()

    db.session.rollback()


@pytest.mark.parametrize('exception, expected', [
    (RuntimeError('boom'), 500),
    (Unauthorized(), 401),
])
def test_the_handler_leaves_the_session_usable(app, db_session, failing_request,
                                               exception, expected):
    _seed()

    response = failing_request(exception, side_effect=_poison_then(exception))

    assert response.status_code == expected
    assert Tag.query.count() == 0


def test_the_429_handler_does_not_roll_back(app, db_session, failing_request):
    """A rate limiter refuses before any work is done, so there is nothing to roll back."""
    _seed()

    response = failing_request(TooManyRequests(),
                               side_effect=_poison_then(TooManyRequests()))

    assert response.status_code == 429
    with pytest.raises(Exception):
        Tag.query.count()
    db.session.rollback()


def test_the_report_type_choices_cover_every_type():
    """A type with no choice is a filter the admin cannot select. The class is read rather than copied, so a new
    constant fails this test.
    """
    from app.admin.constants import ReportTypes

    choices = ReportTypes.get_choices()
    declared = {value for name, value in vars(ReportTypes).items()
                if not name.startswith('_') and isinstance(value, int)}

    assert [value for value, label in choices] == [-1, 0, 1, 2, 4]
    assert {value for value, label in choices} == declared
    assert [str(label) for value, label in choices] == ['All', 'User', 'Post',
                                                        'Comment', 'Direct Message']


def test_the_report_type_values_are_distinct():
    """3 is skipped, so the values are not a range and a duplicate would be easy to miss."""
    from app.admin.constants import ReportTypes

    values = [value for value, label in ReportTypes.get_choices()]

    assert len(set(values)) == len(values)
    assert 3 not in values


def test_the_nntp_blueprint_exists_and_is_named():
    """The name is what every url_for('nntp...') resolves through."""
    from flask import Blueprint
    from app.nntp import bp

    assert isinstance(bp, Blueprint)
    assert bp.name == 'nntp'
