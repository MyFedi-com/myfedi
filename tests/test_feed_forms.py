"""app/feed/forms.py: AddCopyFeedForm and EditFeedForm.

The forms are given their data inside a request context instead of through a route, because only the validation is under
test. Someone is signed in, because apply_feed_url_rules reads current_user for a private feed's url.
"""
import pytest
from werkzeug.datastructures import MultiDict

from app import db
from app.feed.forms import AddCopyFeedForm, EditFeedForm, SearchRemoteFeed
from app.models import Community, User
from tests.factories import make_community, make_instance, make_local_feed, make_user, web_ctx

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    """The local instance with its first user, and a member to own the feed."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    owner = make_user(instance, 'feedowner', local=True)
    return instance, owner


def _form_data(**overrides):
    """The fields of a valid public feed, with `overrides`; None leaves a field out."""
    data = {'title': 'A feed', 'url': 'afeed', 'description': '',
            'communities': 'somecommunity@remote.example', 'public': 'y'}
    data.update(overrides)
    return MultiDict({k: v for k, v in data.items() if v is not None})


def test_the_create_form_rejects_an_absent_url_field(app, db_session):
    """A form without the field has None for a url, not ''. The message is checked too, because a refusal without one
    tells the user nothing.
    """
    instance, owner = _seed()

    with web_ctx(app, owner):
        form = AddCopyFeedForm(formdata=_form_data(url=None))
        # The routes assign these choices, and wtforms raises without them.
        form.parent_feed_id.choices = [(0, 'None')]
        assert form.validate() is False
        assert 'Url is required.' in [str(e) for e in form.url.errors]


def _validate(app, user, **overrides):
    """Build AddCopyFeedForm from the data and validate it; returns the answer and the form."""
    with web_ctx(app, user):
        form = AddCopyFeedForm(formdata=_form_data(**overrides))
        form.parent_feed_id.choices = [(0, 'None')]
        valid = form.validate()
        return valid, form


def test_an_empty_url_is_refused(app, db_session):
    instance, owner = _seed()
    valid, form = _validate(app, owner, url='   ')
    assert valid is False
    assert 'Url is required.' in [str(e) for e in form.url.errors]


def test_a_url_the_rules_reject_is_refused(app, db_session):
    """The character rules are apply_feed_url_rules's; this shows that the form follows its answer."""
    instance, owner = _seed()
    valid, form = _validate(app, owner, url='has-a-hyphen')
    assert valid is False
    assert form.url.errors


def test_a_url_that_collides_with_a_local_community_is_refused(app, db_session):
    """A remote community of the same name is no collision."""
    instance, owner = _seed()
    make_community(name='taken', host='test.piefed.local')
    remote = make_community(name='remotetaken', host='remote.example')
    remote.ap_id = 'remotetaken@remote.example'
    db.session.commit()

    valid, form = _validate(app, owner, url='taken')
    assert valid is False
    assert 'A community with this url already exists.' in [str(e) for e in form.url.errors]

    valid, form = _validate(app, owner, url='remotetaken')
    assert valid is True


@pytest.mark.parametrize('deleted, expected', [
    (False, 'This name is in use already.'),
    (True, 'This name was used in the past and cannot be reused.'),
])
def test_a_url_that_collides_with_a_user_is_refused(app, db_session, deleted, expected):
    """The url differs in case from the user's name, because the comparison ignores case."""
    instance, owner = _seed()
    clash = make_user(instance, 'TakenName', local=True)
    clash.deleted = deleted
    db.session.commit()

    valid, form = _validate(app, owner, url='takenname')
    assert valid is False
    assert expected in [str(e) for e in form.url.errors]


def test_a_url_that_names_an_existing_feed_once_normalised_is_refused(app, db_session):
    """A feed is stored under its slugified name, so 'afeed_' would meet 'afeed' at the unique index. The form has to
    check the name that would be stored.
    """
    instance, owner = _seed()
    make_local_feed('afeed', public=True)

    valid, form = _validate(app, owner, url='afeed_')
    assert valid is False
    assert 'A Feed with this url already exists.' in [str(e) for e in form.url.errors]


def test_communities_must_carry_a_host(app, db_session):
    """Blank lines are skipped."""
    instance, owner = _seed()

    valid, form = _validate(app, owner, communities='justaname')
    assert valid is False
    assert form.communities.errors

    valid, form = _validate(app, owner,
                            communities='one@remote.example\n\n  \ntwo@remote.example\n')
    assert valid is True


def test_a_private_feed_url_gets_the_owner_appended_by_the_rules(app, db_session):
    """The rules rewrite the form's own url, so a route that adds the owner must not add it twice."""
    instance, owner = _seed()

    valid, form = _validate(app, owner, url='privateone', public=None)
    assert valid is True
    assert form.url.data == f'privateone/{owner.user_name.lower()}'


def test_the_create_form_refuses_a_missing_title(app, db_session):
    instance, owner = _seed()
    valid, form = _validate(app, owner, title=None)
    assert valid is False
    assert form.title.errors
    assert not form.url.errors


def _validate_edit(app, user, **overrides):
    """The same for EditFeedForm. Its `public` field has no default, so the data always carries it."""
    with web_ctx(app, user):
        form = EditFeedForm(formdata=_form_data(**overrides))
        form.parent_feed_id.choices = [(0, 'None')]
        valid = form.validate()
        return valid, form


def test_the_edit_form_accepts_an_absent_url(app, db_session):
    """The route disables the url input once a feed has subscribers, so the browser does not send it."""
    instance, owner = _seed()
    valid, form = _validate_edit(app, owner, url=None)
    assert valid is True
    assert not form.url.errors


def test_the_edit_form_refuses_a_blank_url(app, db_session):
    """Present and blank is a different case from absent."""
    instance, owner = _seed()
    valid, form = _validate_edit(app, owner, url='  ')
    assert valid is False
    assert [str(e) for e in form.url.errors] == ['Url is required.']


def test_the_edit_form_applies_the_url_rules(app, db_session):
    instance, owner = _seed()
    valid, form = _validate_edit(app, owner, url='has-a-hyphen')
    assert valid is False
    assert form.url.errors


def test_the_edit_form_refuses_a_missing_title(app, db_session):
    instance, owner = _seed()
    valid, form = _validate_edit(app, owner, title=None)
    assert valid is False
    assert form.title.errors


def test_the_edit_form_checks_every_community_line(app, db_session):
    instance, owner = _seed()

    valid, form = _validate_edit(app, owner, communities='justaname')
    assert valid is False
    assert form.communities.errors

    valid, form = _validate_edit(app, owner,
                                 communities='one@remote.example\n\n  \ntwo@remote.example\n')
    assert valid is True
