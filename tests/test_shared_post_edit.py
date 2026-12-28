"""`edit_post` in app/shared/post.py: how it reads an API dict and a web form, and what it does when a post's link
points to a banned or suspicious domain. The builders `_api_input`, `_web_form` and `_seed` are also used by other
test files.

Most tests pass `user=`, so they need no token, login or request context. HTTP is mocked, and `http_mock` fails a
test that registers a route nobody calls, so each test registers just the requests its path makes: a HEAD to find
out whether a link is an image, and a GET for the image or the page. The GET for an image answers 404, which stops the
resizing, because celery runs tasks inline here.
"""

import pytest
from datetime import datetime

from app import db
from app.constants import (
    NOTIF_REPORT, POST_TYPE_ARTICLE, POST_TYPE_EVENT, POST_TYPE_IMAGE,
    POST_TYPE_LINK, POST_TYPE_POLL, POST_TYPE_VIDEO, SRC_API, SRC_WEB,
)
from app.models import Event, File, Notification, Poll, PollChoice, Role
from app.shared.post import EVENT_LINK_MAX, edit_post
from tests.factories import (
    make_community, make_community_flair, make_community_member, make_domain,
    make_instance, make_post, make_post_flair, make_user,
)

from types import SimpleNamespace


_OMIT = object()
"""Sentinel: a key mapped to this is left OUT of the built input entirely.

Needed because absence and falsity are different branches here. :265
`if 'tags' in input:` and :340 `hasattr(input, 'image_alt_text')` test
presence; :263 `if image_alt_text is None:` and :333 `if input.flair:` test
value. A builder that could only set values could not reach half the arms.
"""


class _Field:
    """Stands in for one WTForms field: edit_post's web branch reads only `.data`."""

    def __init__(self, data):
        self.data = data


_WEB_FORM_BARE_NONE_FIELDS = {'flair', 'finish_in', 'image_alt_text'}
"""Fields the SRC_WEB branch tests at the FIELD level rather than through
`.data`: `if input.flair:` (:333), `if input.finish_in:` (:354), and
`hasattr(input, 'image_alt_text')` (:340). For these three, and only these
three, a `None` value must land on the form as a bare attribute -- `_Field`
has no `__bool__`, so a `_Field(None)` would be truthy and never take the
false arm the caller asked for. Every other field is read through `.data`
unconditionally (e.g. :331 `input.language_id.data`, :337-338
`input.scheduled_for.data` / `input.repeat.data`), so a `None` there must be
`_Field(None)` -- `.data` on a bare `None` attribute raises AttributeError.
"""


def _web_form(**over):
    """A complete link submission as edit_post's web branch reads it. Each keyword replaces one field's data; `_OMIT`
    leaves the field off the form. None becomes the field's data, except for the fields in
    `_WEB_FORM_BARE_NONE_FIELDS`, where the field itself is None.

    `flair` defaults to a list because the branch passes it to an SQL IN, which refuses a string. A field object is
    always true, so the default still takes the "has flair" path.
    """
    fields = {
        'title': 'a title', 'body': 'a body',
        'link_url': 'https://example.com/page', 'video_url': 'https://example.com/v.mp4',
        'nsfw': False, 'ai_generated': False, 'notify_author': True,
        'language_id': None, 'og_image_url': None, 'tags': '', 'flair': [],
        'scheduled_for': None, 'repeat': None, 'timezone': 'UTC',
        'image_alt_text': '', 'sticky': False, 'nsfl': False,
        'mode': 'single', 'local_only': False, 'finish_in': '3d',
        'event_timezone': 'UTC',
        'start_datetime': datetime(2030, 1, 1, 9, 0), 'end_datetime': datetime(2030, 1, 1, 10, 0),
        'max_attendees': 10, 'online': False, 'online_link': '', 'more_info_url': '',
        'join_mode': 'free', 'irl_address': '1 Road', 'irl_city': 'Town', 'irl_country': 'Nowhere',
    }
    for i in range(1, 16):
        fields[f'choice_{i}'] = ''
    fields.update(over)

    form = SimpleNamespace()
    for name, value in fields.items():
        if value is _OMIT:
            continue
        if value is None and name in _WEB_FORM_BARE_NONE_FIELDS:
            setattr(form, name, None)
        else:
            setattr(form, name, _Field(value))
    return form


def _api_input(**over):
    """The API's input dict. `_OMIT` removes a key."""
    data = {
        'title': 'a title', 'body': 'a body', 'url': None,
        'nsfw': False, 'ai_generated': False, 'notify_author': True,
        'language_id': None,
    }
    data.update(over)
    return {k: v for k, v in data.items() if v is not _OMIT}


def _seed(url=None, domain_name=None, notify_mods=False, notify_admins=False):
    """An instance, an editor and their post, and a Domain with notify flags if `domain_name` is given.

    The post has no url by default, because a post that has one costs another HEAD request. The editor gets user id
    1, which `make_community` needs and which counts as an admin.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'editor', local=True)
    community = make_community('c1')
    post = make_post(community, user, ap_id='https://test.piefed.local/post/1')
    post.url = url
    db.session.commit()

    domain = None
    if domain_name:
        domain = make_domain(domain_name)
        domain.notify_mods = notify_mods
        domain.notify_admins = notify_admins
        db.session.commit()

    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post, domain=domain)


def _make_admin(user):
    """Make `user` an admin through the built-in Admin role, making the role if it is not there yet."""
    role = Role.admin()
    if role is None:
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
    user.roles.append(role)
    db.session.commit()



def test_api_branch_reads_every_scalar_and_strips_the_title(db_session):
    s = _seed()
    edit_post(_api_input(title='  spaced  ', body='new body', nsfw=True,
                         ai_generated=True, notify_author=False),
              s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    assert s.post.title == 'spaced'
    assert s.post.body == 'new body'
    assert s.post.nsfw is True
    assert s.post.ai_generated is True
    assert s.post.notify_author is False


def test_api_branch_authorises_from_the_bearer_token_when_no_user_is_passed(db_session):
    """The one API test that passes no `user`. The timezone is left out of the input, so the value stored can only come
    from the user the token names.
    """
    s = _seed()
    s.user.timezone = 'Pacific/Auckland'
    s.user.password_updated_at = datetime(2000, 1, 1)
    db.session.commit()

    edit_post(_api_input(title='from the token'), s.post, POST_TYPE_ARTICLE,
              SRC_API, auth=f'Bearer {s.user.encode_jwt_token()}')

    db.session.expire(s.post)
    assert s.post.title == 'from the token'
    assert s.post.timezone == 'Pacific/Auckland'


def test_api_branch_falls_back_to_the_users_timezone_when_the_key_is_absent(db_session):
    s = _seed()
    s.user.timezone = 'Pacific/Auckland'
    db.session.commit()

    edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    assert s.post.timezone == 'Pacific/Auckland'


def test_api_branch_takes_the_supplied_timezone_when_the_key_is_present(db_session):
    s = _seed()
    s.user.timezone = 'Pacific/Auckland'
    db.session.commit()

    edit_post(_api_input(timezone='Europe/Berlin'), s.post, POST_TYPE_ARTICLE,
              SRC_API, user=s.user)

    assert s.post.timezone == 'Europe/Berlin'


@pytest.mark.parametrize('supplied,expected', [
    (_OMIT, ''),
    (None, ''),
    ('alt', 'alt'),
])
def test_api_branch_normalises_absent_and_null_alt_text_to_empty(
        db_session, http_mock, supplied, expected):
    """Without this, a null would be stored in the column. The value can only be seen on a File, so the post links to
    an image.
    """
    s = _seed()
    http_mock.head('https://example.com/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://example.com/pic.png').respond(404)

    edit_post(_api_input(image_alt_text=supplied, url='https://example.com/pic.png'),
              s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    db.session.expire(s.post)
    file = db.session.get(File, s.post.image_id)
    assert file is not None
    assert file.alt_text == expected



def test_api_branch_parses_a_tag_string_when_the_key_is_present(db_session):
    s = _seed()
    edit_post(_api_input(tags='alpha,beta'), s.post, POST_TYPE_ARTICLE, SRC_API,
              user=s.user)

    db.session.expire(s.post)
    assert sorted(t.name for t in s.post.tags) == ['alpha', 'beta']


def test_api_branch_leaves_tags_empty_when_the_key_is_absent(db_session):
    """The post has a tag first, so an empty result means it was cleared."""
    s = _seed()
    edit_post(_api_input(tags='pre'), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)
    db.session.expire(s.post)
    assert [t.name for t in s.post.tags] == ['pre']

    edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)
    db.session.expire(s.post)
    assert list(s.post.tags) == []


def test_api_branch_parses_a_flair_string_when_the_flair_key_is_present(db_session):
    """Names are looked up within the post's own community."""
    s = _seed()
    flair = make_community_flair(s.community, name='news')

    edit_post(_api_input(flair='news'), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    db.session.expire(s.post)
    assert [f.id for f in s.post.flair] == [flair.id]


def test_api_branch_accepts_a_bare_integer_flair_id(db_session):
    """RSS feeds send a single id."""
    s = _seed()
    flair = make_community_flair(s.community, name='rss')

    edit_post(_api_input(flair_id=flair.id), s.post, POST_TYPE_ARTICLE, SRC_API,
              user=s.user)

    db.session.expire(s.post)
    assert [f.id for f in s.post.flair] == [flair.id]


def test_api_branch_accepts_a_list_of_flair_ids(db_session):
    s = _seed()
    one = make_community_flair(s.community, name='one')
    two = make_community_flair(s.community, name='two')
    assert len({one.id, two.id}) == 2

    edit_post(_api_input(flair_id=[one.id, two.id]), s.post, POST_TYPE_ARTICLE,
              SRC_API, user=s.user)

    db.session.expire(s.post)
    assert sorted(f.id for f in s.post.flair) == sorted([one.id, two.id])


def test_api_branch_drops_flair_ids_that_match_no_row(db_session):
    s = _seed()
    real = make_community_flair(s.community, name='real')
    missing = real.id + 1000

    edit_post(_api_input(flair_id=[real.id, missing]), s.post, POST_TYPE_ARTICLE,
              SRC_API, user=s.user)

    db.session.expire(s.post)
    assert [f.id for f in s.post.flair] == [real.id]


def test_api_branch_leaves_flair_empty_when_flair_id_is_falsy(db_session):
    """The post has a flair before the edit, so the empty list has to clear it."""
    s = _seed()
    make_post_flair(s.post)
    edit_post(_api_input(flair_id=[]), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    db.session.expire(s.post)
    assert list(s.post.flair) == []


def test_api_branch_leaves_flair_empty_when_neither_key_is_present(db_session):
    """An edit replaces the flair, so leaving both keys out clears what the post had."""
    s = _seed()
    make_post_flair(s.post)
    edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    db.session.expire(s.post)
    assert list(s.post.flair) == []



def test_api_event_start_string_is_parsed_and_stripped_of_its_offset(db_session):
    """An event's time is wall-clock time in the event's own timezone, so an offset is dropped, not converted."""
    s = _seed()
    edit_post(_api_input(event={'start': '2030-06-01T09:00:00+05:00',
                                'end': '2030-06-01T10:00:00+05:00'}),
              s.post, POST_TYPE_EVENT, SRC_API, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event is not None
    assert event.start == datetime(2030, 6, 1, 9, 0)
    assert event.start.tzinfo is None


def test_api_event_start_that_is_already_a_datetime_passes_through(db_session):
    s = _seed()
    naive = datetime(2030, 6, 1, 9, 0)
    edit_post(_api_input(event={'start': naive, 'end': datetime(2030, 6, 1, 10, 0)}),
              s.post, POST_TYPE_EVENT, SRC_API, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event.start == naive


def test_api_event_end_is_parsed_when_there_is_no_start(db_session):
    """The start and the end are read independently."""
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_api_input(event={'end': '2030-06-01T10:00:00+05:00'}),
              s.post, POST_TYPE_EVENT, SRC_API, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event is not None
    assert event.start is None
    assert event.end == datetime(2030, 6, 1, 10, 0)


def test_api_event_end_is_skipped_when_the_key_is_absent(db_session):
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_api_input(event={'start': '2030-06-01T09:00:00Z'}),
              s.post, POST_TYPE_EVENT, SRC_API, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event.start == datetime(2030, 6, 1, 9, 0)


def test_api_event_end_is_skipped_when_the_value_is_falsy(db_session):
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_api_input(event={'start': '2030-06-01T09:00:00Z', 'end': None}),
              s.post, POST_TYPE_EVENT, SRC_API, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event.start == datetime(2030, 6, 1, 9, 0)


def test_api_event_end_that_is_already_a_datetime_passes_through(db_session):
    s = _seed()
    naive = datetime(2030, 6, 1, 10, 0)
    edit_post(_api_input(event={'start': '2030-06-01T09:00:00Z', 'end': naive}),
              s.post, POST_TYPE_EVENT, SRC_API, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event.end == naive


def test_api_event_block_is_skipped_when_there_is_no_event_key(db_session):
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    assert Event.query.filter_by(post_id=s.post.id).first() is None


def test_api_poll_defaults_every_field_when_only_choices_are_given(db_session):
    """The choices are given because they are what shows that the poll was stored."""
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_api_input(poll={'choices': [{'choice_text': 'yes', 'sort_order': 1},
                                           {'choice_text': 'no', 'sort_order': 2}]}),
              s.post, POST_TYPE_POLL, SRC_API, user=s.user)

    poll = Poll.query.filter_by(post_id=s.post.id).first()
    assert poll is not None
    assert poll.mode == 'single'
    assert poll.local_only is False
    assert sorted(c.choice_text for c in
                  PollChoice.query.filter_by(post_id=s.post.id).all()) == ['no', 'yes']


def test_api_poll_takes_supplied_mode_and_local_only(db_session):
    s = _seed()
    edit_post(_api_input(poll={'mode': 'multiple', 'local_only': True,
                               'choices': [{'choice_text': 'a', 'sort_order': 1}]}),
              s.post, POST_TYPE_POLL, SRC_API, user=s.user)

    poll = Poll.query.filter_by(post_id=s.post.id).first()
    assert poll.mode == 'multiple'
    assert poll.local_only is True


def test_api_poll_end_is_skipped_when_the_key_is_absent(db_session):
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_api_input(poll={'choices': [{'choice_text': 'a', 'sort_order': 1}]}),
              s.post, POST_TYPE_POLL, SRC_API, user=s.user)

    assert Poll.query.filter_by(post_id=s.post.id).first().end_poll is None


def test_api_poll_end_is_skipped_when_the_value_is_falsy(db_session):
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_api_input(poll={'end_poll': None,
                               'choices': [{'choice_text': 'a', 'sort_order': 1}]}),
              s.post, POST_TYPE_POLL, SRC_API, user=s.user)

    assert Poll.query.filter_by(post_id=s.post.id).first().end_poll is None


def test_api_poll_end_that_is_already_a_datetime_passes_through(db_session):
    s = _seed()
    naive = datetime(2030, 6, 1, 12, 0)
    edit_post(_api_input(poll={'end_poll': naive,
                               'choices': [{'choice_text': 'a', 'sort_order': 1}]}),
              s.post, POST_TYPE_POLL, SRC_API, user=s.user)

    assert Poll.query.filter_by(post_id=s.post.id).first().end_poll == naive


def test_api_poll_end_string_is_converted_to_utc_preserving_the_instant(db_session):
    """Unlike an event's time, a poll's end is an instant, so 12:00+05:00 is stored as 07:00 UTC."""
    s = _seed()
    edit_post(_api_input(poll={'end_poll': '2030-06-01T12:00:00+05:00',
                               'choices': [{'choice_text': 'a', 'sort_order': 1}]}),
              s.post, POST_TYPE_POLL, SRC_API, user=s.user)

    stored = Poll.query.filter_by(post_id=s.post.id).first().end_poll
    assert stored.tzinfo is None, 'psycopg2 strips tzinfo on the way into a naive column'
    assert stored == datetime(2030, 6, 1, 7, 0), (
        'the driver converted 12:00+05:00 to its 07:00 UTC equivalent before '
        'stripping tzinfo, rather than keeping the wall-clock digits 12:00')


def test_api_poll_block_is_skipped_when_there_is_no_poll_key(db_session):
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user)

    assert Poll.query.filter_by(post_id=s.post.id).first() is None



def test_web_branch_falls_back_to_the_logged_in_user_when_none_is_passed(app, db_session):
    """The one web test that passes no `user`. The user is not indexable, and a post is by default, so False on the
    post can only come from the logged-in user.
    """
    from flask_login import login_user

    s = _seed()
    s.user.indexable = False
    db.session.commit()

    with app.test_request_context('/'):
        login_user(s.user)
        edit_post(_web_form(title='from current_user'), s.post,
                  POST_TYPE_ARTICLE, SRC_WEB)

    db.session.expire(s.post)
    assert s.post.title == 'from current_user'
    assert s.post.indexable is False


def test_web_branch_takes_the_link_url_for_a_link_post(db_session, http_mock):
    s = _seed()
    http_mock.head('https://example.com/doc').respond(200, headers={'Content-Type': 'text/html'})
    http_mock.get('https://example.com/doc').respond(200, html='<html></html>')

    edit_post(_web_form(link_url='  https://example.com/doc  '), s.post,
              POST_TYPE_LINK, SRC_WEB, user=s.user)

    assert s.post.url == 'https://example.com/doc'


def test_web_branch_takes_the_video_url_for_a_video_post(db_session, http_mock):
    s = _seed()
    http_mock.head('https://example.com/clip.mp4').respond(200, headers={'Content-Type': 'video/mp4'})
    http_mock.get('https://example.com/clip.mp4').respond(200, html='')

    edit_post(_web_form(video_url='  https://example.com/clip.mp4  '), s.post,
              POST_TYPE_VIDEO, SRC_WEB, user=s.user)

    assert s.post.url == 'https://example.com/clip.mp4'
    assert s.post.type == POST_TYPE_VIDEO


def test_web_branch_keeps_the_existing_url_for_an_image_edit(db_session, http_mock):
    """An image edit takes the url from the post, not from the form. The url alone would not show it, so the old
    domain's post count is checked too: it drops when the url is seen to change.
    """
    s = _seed(url='https://example.com/pic.png')
    s.community.local_only = True
    old_domain = make_domain('example.com')
    old_domain.post_count = 5
    db.session.commit()
    http_mock.head('https://example.com/pic.png').respond(200, headers={'Content-Type': 'image/png'})

    edit_post(_web_form(), s.post, POST_TYPE_IMAGE, SRC_WEB, user=s.user,
              from_scratch=False)

    assert s.post.url == 'https://example.com/pic.png'
    assert old_domain.post_count == 5


def test_web_branch_clears_the_url_for_an_image_created_from_scratch(db_session):
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_web_form(), s.post, POST_TYPE_IMAGE, SRC_WEB, user=s.user,
              from_scratch=True)

    assert s.post.url is None


def test_web_branch_clears_the_url_for_an_article(db_session):
    s = _seed()
    edit_post(_web_form(), s.post, POST_TYPE_ARTICLE, SRC_WEB, user=s.user)

    assert s.post.url is None


def test_web_branch_reads_every_remaining_scalar_from_form_data(db_session):
    """The form's `sticky` counts only for someone who may moderate the post."""
    s = _seed()
    make_community_member(s.user, s.community, is_moderator=True)

    edit_post(_web_form(title='  web title  ', body='web body', nsfw=True,
                        ai_generated=True, notify_author=False, timezone='Europe/Berlin',
                        sticky=True, nsfl=True),
              s.post, POST_TYPE_ARTICLE, SRC_WEB, user=s.user)

    assert s.post.title == 'web title'
    assert s.post.body == 'web body'
    assert s.post.nsfw is True
    assert s.post.ai_generated is True
    assert s.post.notify_author is False
    assert s.post.timezone == 'Europe/Berlin'
    assert s.post.sticky is True
    assert s.post.nsfl is True


def test_web_branch_parses_tags_from_the_form_string(db_session):
    s = _seed()
    edit_post(_web_form(tags='alpha,beta'), s.post, POST_TYPE_ARTICLE, SRC_WEB,
              user=s.user)

    db.session.expire(s.post)
    assert sorted(t.name for t in s.post.tags) == ['alpha', 'beta']


def test_web_branch_reads_flair_when_the_field_object_is_truthy(db_session):
    s = _seed()
    flair = make_community_flair(s.community, name='news')

    edit_post(_web_form(flair=[flair.id]), s.post, POST_TYPE_ARTICLE,
              SRC_WEB, user=s.user)

    db.session.expire(s.post)
    assert [f.id for f in s.post.flair] == [flair.id]


def test_web_branch_leaves_flair_empty_when_the_field_object_is_falsy(db_session):
    """The check is on the field itself, so a form without a flair field takes this path."""
    s = _seed()
    edit_post(_web_form(flair=None), s.post, POST_TYPE_ARTICLE, SRC_WEB, user=s.user)

    db.session.expire(s.post)
    assert list(s.post.flair) == []


@pytest.mark.parametrize('image_alt_text,expected', [
    ('alt words', 'alt words'),
    (None, ''),
    (_OMIT, ''),
])
def test_web_branch_alt_text_needs_both_hasattr_and_a_truthy_field(
        db_session, http_mock, image_alt_text, expected):
    """The value can only be seen on a File, so the post links to an image."""
    s = _seed()
    http_mock.head('https://example.com/pic.png').respond(200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://example.com/pic.png').respond(404)

    edit_post(_web_form(link_url='https://example.com/pic.png',
                        image_alt_text=image_alt_text),
              s.post, POST_TYPE_LINK, SRC_WEB, user=s.user)

    db.session.expire(s.post)
    file = db.session.get(File, s.post.image_id)
    assert file is not None
    assert file.alt_text == expected


def test_web_branch_collects_non_empty_poll_choices_in_form_order(db_session):
    """Slots 1, 3 and 15 show that every slot is read and that empty ones are dropped."""
    s = _seed()
    edit_post(_web_form(choice_1='first', choice_3='third', choice_15='last'),
              s.post, POST_TYPE_POLL, SRC_WEB, user=s.user)

    rows = PollChoice.query.filter_by(post_id=s.post.id).order_by(PollChoice.sort_order).all()
    assert [(r.choice_text, r.sort_order) for r in rows] == [
        ('first', 1), ('third', 3), ('last', 15)]


def test_web_branch_strips_poll_choice_text(db_session):
    s = _seed()
    edit_post(_web_form(choice_1='  padded  '), s.post, POST_TYPE_POLL, SRC_WEB,
              user=s.user)

    rows = PollChoice.query.filter_by(post_id=s.post.id).all()
    assert [r.choice_text for r in rows] == ['padded']


def test_web_branch_sets_the_poll_end_when_finish_in_is_present(db_session):
    s = _seed()
    edit_post(_web_form(choice_1='a', finish_in='3d'), s.post, POST_TYPE_POLL,
              SRC_WEB, user=s.user)

    assert Poll.query.filter_by(post_id=s.post.id).first().end_poll is not None


def test_web_branch_leaves_the_poll_end_unset_when_finish_in_is_absent(db_session):
    s = _seed()
    s.community.local_only = True
    db.session.commit()
    edit_post(_web_form(choice_1='a', finish_in=None), s.post, POST_TYPE_POLL,
              SRC_WEB, user=s.user)

    assert Poll.query.filter_by(post_id=s.post.id).first().end_poll is None


def test_web_branch_leaves_poll_data_none_for_a_non_poll_type(db_session):
    """The form carries filled-in choices all the same, as it does when the author changes the type after typing them."""
    s = _seed()
    edit_post(_web_form(title='an article now', choice_1='first', choice_2='second'), s.post, POST_TYPE_ARTICLE,
              SRC_WEB, user=s.user)

    assert s.post.title == 'an article now'
    assert s.post.type != POST_TYPE_POLL
    assert Poll.query.filter_by(post_id=s.post.id).first() is None
    assert PollChoice.query.count() == 0


def test_web_branch_converts_event_times_from_the_forms_timezone_to_utc(db_session):
    """The web form names a timezone, so the times are converted to UTC. The API branch keeps the wall-clock time."""
    s = _seed()
    edit_post(_web_form(event_timezone='Europe/Berlin',
                        start_datetime=datetime(2030, 6, 1, 9, 0),
                        end_datetime=datetime(2030, 6, 1, 10, 0)),
              s.post, POST_TYPE_EVENT, SRC_WEB, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event.start == datetime(2030, 6, 1, 7, 0)
    assert event.end == datetime(2030, 6, 1, 8, 0)
    assert event.start.tzinfo is None


def test_web_branch_carries_every_remaining_event_field(db_session):
    s = _seed()
    edit_post(_web_form(max_attendees=42, online=True,
                        online_link='https://meet.example/x', join_mode='request',
                        irl_address='9 Lane', irl_city='Ville', irl_country='Elsewhere'),
              s.post, POST_TYPE_EVENT, SRC_WEB, user=s.user)

    event = Event.query.filter_by(post_id=s.post.id).first()
    assert event.max_attendees == 42
    assert event.online is True
    assert event.online_link == 'https://meet.example/x'
    assert event.join_mode == 'request'


@pytest.mark.parametrize('submitted, stored', [
    ('https://info.example/event', 'https://info.example/event'),
    ('javascript:alert(1)', None),
    ('', None),
])
def test_web_branch_stores_the_more_info_url(db_session, submitted, stored):
    """Kept only if it is an http(s) link, like the event's other links."""
    s = _seed()
    edit_post(_web_form(more_info_url=submitted), s.post, POST_TYPE_EVENT, SRC_WEB, user=s.user)

    assert Event.query.filter_by(post_id=s.post.id).first().more_info_url == stored


def test_web_branch_leaves_event_data_none_for_a_non_event_type(db_session):
    """The form's event fields are filled in, and one holds a link too long for an event, which would refuse the edit:
    none of them is read.
    """
    s = _seed()
    edit_post(_web_form(title='an article now', online=True, online_link='https://meet.example/' + 'x' * EVENT_LINK_MAX),
              s.post, POST_TYPE_ARTICLE, SRC_WEB, user=s.user)

    assert s.post.title == 'an article now'
    assert s.post.type != POST_TYPE_EVENT
    assert Event.query.filter_by(post_id=s.post.id).first() is None



def test_the_notify_dict_is_json_serialisable_and_the_edit_is_not_half_applied(
        db_session, http_mock):
    """The notification's data is a JSON column, so the domain must go in by name; an ORM object fails at commit. By
    then the edit's first commit has already stored the title, which would leave the edit half done.
    """
    s = _seed(domain_name='suspicious.example', notify_admins=True)
    admin = make_user(s.instance, 'admin', local=True)
    _make_admin(admin)

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(title='the new title',
                         url='https://suspicious.example/pic.png'),
              s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    db.session.expire(s.post)
    assert s.post.title == 'the new title'

    notification = Notification.query.filter_by(user_id=admin.id).one()
    assert notification.targets['orig_post_domain'] == 'suspicious.example'
    assert isinstance(notification.targets['orig_post_domain'], str)


def test_the_notify_dict_carries_every_key_the_four_writers_share(db_session, http_mock):
    """The notification template reads these keys. The editor here has an ap_id; the next test covers one without."""
    s = _seed(domain_name='suspicious.example', notify_admins=True)
    s.user.ap_id = 'editor@peer.example'
    db.session.commit()
    admin = make_user(s.instance, 'admin', local=True)
    _make_admin(admin)

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(title='shaped', url='https://suspicious.example/pic.png'),
              s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    targets = Notification.query.filter_by(user_id=admin.id).one().targets
    assert set(targets) == {'gen', 'post_id', 'orig_post_title', 'orig_post_body',
                            'orig_post_domain', 'suspect_user_id', 'suspect_user_user_name'}
    assert targets['gen'] == '0'
    assert targets['post_id'] == s.post.id
    assert targets['orig_post_title'] == 'shaped'
    assert targets['orig_post_domain'] == 'suspicious.example'
    assert targets['suspect_user_user_name'] == 'editor@peer.example'


def test_the_notify_dict_falls_back_to_user_name_when_there_is_no_ap_id(
        db_session, http_mock):
    s = _seed(domain_name='suspicious.example', notify_admins=True)
    assert s.user.ap_id is None
    admin = make_user(s.instance, 'admin', local=True)
    _make_admin(admin)

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    targets = Notification.query.filter_by(user_id=admin.id).one().targets
    assert targets['suspect_user_user_name'] == 'editor'



def test_a_moderator_of_a_notify_mods_domain_is_notified(db_session, http_mock):
    s = _seed(domain_name='suspicious.example', notify_mods=True)
    moderator = make_user(s.instance, 'mod', local=True)
    make_community_member(moderator, s.community, is_moderator=True)
    assert len({s.user.id, moderator.id}) == 2

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    notifications = Notification.query.filter_by(user_id=moderator.id).all()
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_REPORT
    assert notifications[0].subtype == 'post_from_suspicious_domain'
    assert notifications[0].targets['orig_post_domain'] == 'suspicious.example'


def test_a_remote_moderator_of_a_notify_mods_domain_is_not_notified(db_session, http_mock):
    """`_seed()` comes first so that the community belongs to the local instance: `make_community` hardcodes
    instance_id=1.
    """
    s = _seed(domain_name='suspicious.example', notify_mods=True)
    peer = make_instance('peer.example', software='lemmy')
    remote_mod = make_user(peer, 'remotemod', local=False)
    make_community_member(remote_mod, s.community, is_moderator=True)
    assert remote_mod.ap_id is not None

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    assert Notification.query.filter_by(user_id=remote_mod.id).count() == 0


def test_a_moderator_is_not_notified_when_the_domain_does_not_ask(db_session, http_mock):
    s = _seed(domain_name='quiet.example', notify_mods=False)
    moderator = make_user(s.instance, 'mod', local=True)
    make_community_member(moderator, s.community, is_moderator=True)

    http_mock.head('https://quiet.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://quiet.example/pic.png').respond(404)

    edit_post(_api_input(url='https://quiet.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    assert Notification.query.filter_by(user_id=moderator.id).count() == 0



def test_the_domain_block_is_reached_from_scratch_without_a_url_change(db_session, http_mock):
    """A new post has no old url to differ from."""
    s = _seed(domain_name='suspicious.example', notify_mods=True)
    moderator = make_user(s.instance, 'mod', local=True)
    make_community_member(moderator, s.community, is_moderator=True)

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert Notification.query.filter_by(user_id=moderator.id).count() == 1


def test_the_domain_block_is_skipped_when_the_url_is_unchanged(db_session, http_mock):
    """Only the check of the url the post already had makes a request."""
    s = _seed(url='https://suspicious.example/pic.png',
              domain_name='suspicious.example', notify_mods=True)
    s.community.local_only = True
    moderator = make_user(s.instance, 'mod', local=True)
    make_community_member(moderator, s.community, is_moderator=True)
    db.session.commit()

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)

    assert Notification.query.filter_by(user_id=moderator.id).count() == 0


def test_the_domain_block_is_skipped_for_a_hostless_url(db_session):
    """'https:///etc/passwd' passes the http(s) check but has no host, so no domain can be found for it. The later
    image check then sends a request that respx refuses, and matching that message shows the failure did not come
    from the missing domain. A Domain called 'etc' exists, so a lookup by the path would have found it.
    """
    s = _seed(domain_name='etc')

    with pytest.raises(Exception,
                       match=r"RESPX: <Request\('HEAD', '/etc/passwd'\)> not mocked!"):
        edit_post(_api_input(url='https:///etc/passwd'), s.post, POST_TYPE_LINK,
                  SRC_API, user=s.user, from_scratch=True)

    assert s.post.domain_id is None
    assert Notification.query.count() == 0


def test_a_banned_domain_raises_before_anything_is_notified(db_session):
    """The refusal comes before any request, so there is no `http_mock`."""
    s = _seed(domain_name='banned.example')
    s.domain.banned = True
    db.session.commit()

    with pytest.raises(Exception) as excinfo:
        edit_post(_api_input(url='https://banned.example/pic.png'), s.post,
                  POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert 'banned.example is blocked by admin' in str(excinfo.value)


def test_a_pages_dev_domain_raises_even_when_it_is_not_banned(db_session):
    """`block_pages_dev` is on until an admin turns it off. The refusal comes before any request, so there is no
    `http_mock`.
    """
    s = _seed(domain_name='thing.pages.dev')
    assert s.domain.banned is False

    with pytest.raises(Exception) as excinfo:
        edit_post(_api_input(url='https://thing.pages.dev/pic.png'), s.post,
                  POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert 'thing.pages.dev is blocked by admin' in str(excinfo.value)


def test_the_new_domain_gains_a_post_and_the_old_one_loses_one(db_session, http_mock):
    """Three requests: a HEAD for the old image, and a HEAD and a GET for the new one."""
    s = _seed(url='https://old.example/a.png')
    old = make_domain('old.example')
    old.post_count = 5
    new = make_domain('new.example')
    new.post_count = 2
    db.session.commit()
    assert len({old.id, new.id}) == 2

    http_mock.head('https://old.example/a.png').respond(200, headers={'Content-Type': 'image/png'})
    http_mock.head('https://new.example/b.png').respond(200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://new.example/b.png').respond(404)

    edit_post(_api_input(url='https://new.example/b.png'), s.post, POST_TYPE_LINK,
              SRC_API, user=s.user, from_scratch=False)

    db.session.expire(old)
    db.session.expire(new)
    assert old.post_count == 4
    assert new.post_count == 3
    assert s.post.domain_id == new.id


def test_an_admin_of_a_notify_admins_domain_is_notified(db_session, http_mock):
    s = _seed(domain_name='suspicious.example', notify_admins=True)
    admin = make_user(s.instance, 'admin', local=True)
    _make_admin(admin)

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert Notification.query.filter_by(user_id=admin.id).count() == 1


def test_no_admin_is_notified_when_the_domain_does_not_ask(db_session, http_mock):
    """There is an admin to notify, so the empty result means something."""
    s = _seed(domain_name='quiet.example', notify_admins=False)
    admin = make_user(s.instance, 'admin', local=True)
    _make_admin(admin)

    http_mock.head('https://quiet.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://quiet.example/pic.png').respond(404)

    edit_post(_api_input(url='https://quiet.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert Notification.query.filter_by(user_id=admin.id).count() == 0
    assert Notification.query.count() == 0


def test_a_user_who_is_both_moderator_and_admin_is_notified_once(db_session, http_mock):
    s = _seed(domain_name='suspicious.example', notify_mods=True, notify_admins=True)
    both = make_user(s.instance, 'both', local=True)
    make_community_member(both, s.community, is_moderator=True)
    _make_admin(both)

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert Notification.query.filter_by(user_id=both.id).count() == 1


def test_a_moderator_and_a_separate_admin_are_both_notified(db_session, http_mock):
    s = _seed(domain_name='suspicious.example', notify_mods=True, notify_admins=True)
    moderator = make_user(s.instance, 'mod', local=True)
    make_community_member(moderator, s.community, is_moderator=True)
    admin = make_user(s.instance, 'admin', local=True)
    _make_admin(admin)
    assert len({s.user.id, moderator.id, admin.id}) == 3

    http_mock.head('https://suspicious.example/pic.png').respond(
        200, headers={'Content-Type': 'image/png'})
    http_mock.get('https://suspicious.example/pic.png').respond(404)

    edit_post(_api_input(url='https://suspicious.example/pic.png'), s.post,
              POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert Notification.query.filter_by(user_id=moderator.id).count() == 1
    assert Notification.query.filter_by(user_id=admin.id).count() == 1


_EVENT_LINKS = ('online_link', 'more_info_url', 'external_participation_url', 'buy_tickets_link')
_EVENT_TIMES = {'start': datetime(2030, 6, 1, 9, 0), 'end': datetime(2030, 6, 1, 10, 0)}


@pytest.mark.parametrize('field', _EVENT_LINKS)
def test_an_event_link_to_a_refused_domain_is_refused_before_anything_changes(db_session, field):
    """Every path that makes or edits an event (the website, the C2S outbox, the alpha API) passes edit_post, so its
    links' only domain check is here, as a link post's is in make_post."""
    s = _seed()
    make_domain('banned.example').banned = True
    db.session.commit()
    title = s.post.title
    for link, refusal in (('https://banned.example/x', 'Links to banned.example are not allowed.'),
                          ('https://soup.pages.dev/x', 'Links to soup.pages.dev are not allowed.')):
        with pytest.raises(Exception, match=f'^{refusal}$'):
            edit_post(_api_input(title='Changed', event={**_EVENT_TIMES, field: link}),
                      s.post, POST_TYPE_EVENT, SRC_API, user=s.user)
        assert (s.post.title, Event.query.filter_by(post_id=s.post.id).first()) == (title, None)


@pytest.mark.parametrize('field', _EVENT_LINKS)
@pytest.mark.parametrize('link', ['https://banned%2Eexample/x', 'https://\\banned.example/x',
                                  'https://banned\u3002example/x', 'https:///x', 'https://[broken/x',
                                  'https://soup.example/' + 'a' * 1004])
def test_an_event_link_that_cannot_be_understood_or_stored_whole_is_refused(db_session, field, link):
    """A host a browser reads otherwise, or a link longer than its 1024-character column, whose cut end might name
    another host than the one checked."""
    s = _seed()
    with pytest.raises(Exception, match=f'^The event link {field} could not be understood$'):
        edit_post(_api_input(event={**_EVENT_TIMES, field: link}), s.post, POST_TYPE_EVENT, SRC_API, user=s.user)


@pytest.mark.parametrize('field', _EVENT_LINKS)
def test_good_event_links_are_stored_and_others_still_dropped(db_session, field):
    """A link of at most 1024 characters to an allowed domain is kept; a non-http(s) value is dropped as before (no
    domain check applies to it, and the column holds None for no link)."""
    s = _seed()
    good = 'https://soup.example/' + 'a' * 1003
    edit_post(_api_input(event={**_EVENT_TIMES, field: good}), s.post, POST_TYPE_EVENT, SRC_API, user=s.user)
    assert getattr(Event.query.filter_by(post_id=s.post.id).one(), field) == good
    edit_post(_api_input(event={**_EVENT_TIMES, field: 'mailto:soup@banned.example'}), s.post, POST_TYPE_EVENT,
              SRC_API, user=s.user)
    assert getattr(Event.query.filter_by(post_id=s.post.id).one(), field) is None
