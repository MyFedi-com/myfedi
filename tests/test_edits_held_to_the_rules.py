"""An edit from another server is held to what a new post or reply is: the blocked phrases and the refused domains.

An edit holding a blocked phrase is ignored whole and passed on to nobody; one whose link is refused is applied without
the link.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.util import update_post_from_activity, update_post_reply_from_activity
from app.constants import POST_TYPE_EVENT, POST_TYPE_LINK, POST_TYPE_VIDEO
from app.models import ActivityPubLog, Domain
from app.utils import holds_blocked_phrase, link_refused, set_setting
from tests.factories import make_domain, make_post
from tests.test_ap_update_pair import _seed_post, _seed_reply, _update, redis_lock_only_double  # noqa: F401 a fixture
from tests.test_inbox_dispatch_new_content import (_double_the_gate, _seed_reply as seed_dispatch_reply, content_object,
                                                   direct_activity, dispatch, record_moderation, seed_content_pair)

KEPT = 'https://kept.example/page'
REFUSED = 'https://refused.example/x'
# a post with no name takes the link of the heading its text opens with
BODY_LINK = f'<h1>Look at <a href="{REFUSED}">this page over here</a></h1>'

pytestmark = pytest.mark.usefixtures('app', 'db_session')


@pytest.fixture
def phrases(monkeypatch):
    """Blocks the phrase 'buy now'."""
    monkeypatch.setattr('app.utils.blocked_phrases', lambda: ['buy now'])


@pytest.fixture
def refused():
    """Bans the domain of the REFUSED link."""
    domain = make_domain('refused.example')
    domain.banned = True
    db.session.commit()


@pytest.fixture
def post(redis_lock_only_double, monkeypatch):  # noqa: F811
    """A link post at KEPT, with every fetch an edit's link could cause replaced."""
    monkeypatch.setattr('app.activitypub.util.opengraph_parse', lambda url: None)
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: 'text/html')
    post = _seed_post()
    post.title, post.body, post.body_html, post.url, post.type = 'before', 'before', '<p>before</p>', KEPT, POST_TYPE_LINK
    db.session.commit()
    return post


def stored(row):
    """The row as the database holds it."""
    db.session.rollback()
    db.session.refresh(row)
    return row


class TestAPostEditHoldingABlockedPhrase:
    """An edit with the phrase anywhere a new post would be checked for it changes nothing."""
    @pytest.mark.parametrize('fields', [
        {'name': 'buy now'},
        {'name': 'after', 'content': '<p>buy now</p>'},
        {'content': '<p>buy now, and so on, at some length</p>'},
        {'name': 'after', 'content': '<p>fine</p>', 'contentMap': {'en': '<p>fine</p>', 'de': '<p>buy now</p>'}},
        {'name': 'after', 'attachment': [{'type': 'Audio', 'url': 'https://a.example/1.mp3', 'name': 'buy now'}]},
    ], ids=['title', 'body', 'title taken from the body', 'language variant', 'audio title'])
    def test_it_is_ignored_whole(self, post, phrases, fields):
        assert update_post_from_activity(post, _update(type='Note', sensitive=True, **fields)) is False
        row = stored(post)
        assert (row.title, row.body, row.url, row.nsfw) == ('before', 'before', KEPT, False)

    def test_any_other_is_applied(self, post, phrases):
        assert update_post_from_activity(post, _update(type='Note', name='after', content='<p>fine</p>')) is not False
        assert (stored(post).title, post.body) == ('after', 'fine')

    def test_a_phrase_blocked_after_the_post_was_made_does_not_stop_an_edit_without_it(self, post, phrases):
        post.body = 'buy now'
        db.session.commit()
        update_post_from_activity(post, _update(type='Note', name='after'))
        assert stored(post).title == 'after'


class TestAReplyEditHoldingABlockedPhrase:
    """The same for a reply."""
    @pytest.mark.parametrize('fields', [
        {'content': '<p>buy now</p>'},
        {'content': '<p>fine</p>', 'contentMap': {'en': '<p>fine</p>', 'de': '<p>buy now</p>'}},
        {'content': '<p>fine</p>', 'attachment': [{'type': 'Image', 'url': 'https://a.example/1.png', 'name': 'buy now'}]},
    ], ids=['body', 'language variant', 'text of an image'])
    def test_it_is_ignored_whole(self, redis_lock_only_double, phrases, fields):  # noqa: F811
        reply = _seed_reply()
        assert update_post_reply_from_activity(reply, _update(distinguished=True, **fields)) is False
        row = stored(reply)
        assert (row.body, bool(row.distinguished), row.edited_at) == ('before', False, None)

    def test_a_phrase_blocked_after_the_reply_was_made_does_not_stop_an_edit_without_it(
            self, redis_lock_only_double, phrases):  # noqa: F811
        reply = _seed_reply()
        reply.body = 'buy now'
        db.session.commit()
        assert update_post_reply_from_activity(reply, _update(distinguished=True)) is not False
        assert stored(reply).distinguished is True


class TestAnIgnoredEditIsPassedOnToNobody:
    """An ignored edit must not reach the community's followers either."""
    @pytest.mark.parametrize('kind', ['post', 'reply'])
    def test_it_is_logged_and_not_relayed(self, app, monkeypatch, phrases, redis_lock_only_double, kind):  # noqa: F811
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        _, community, author = seed_content_pair()
        if kind == 'post':
            row = make_post(community, author, 'https://peer.example/post/1')
            db.session.commit()
            obj = content_object(row.ap_id, name='buy now')
        else:
            parent, row = seed_dispatch_reply(community, author)
            obj = content_object(row.ap_id, in_reply_to=parent.ap_id, content='<p>buy now</p>')
        _double_the_gate(monkeypatch, community)
        monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)
        monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)
        calls = record_moderation(monkeypatch, 'announce_activity_to_followers')

        dispatch(direct_activity(author, obj, activity_type='Update'))

        assert calls['announce_activity_to_followers'] == []
        log = ActivityPubLog.query.one()
        assert (log.result, log.exception_message) == ('failure', 'Edit holds a blocked phrase')


class TestAnEditWhoseLinkIsRefused:
    """The edit's text is applied and the post keeps the link it had."""
    def test_the_link_in_the_text_is_not_kept_when_the_attached_one_is_refused(self, post, refused):
        """The two links are judged apart: refusing the attached one must not leave the text's link stored in its place.
        """
        content = '<h1>Look at <a href="https://fine.example/x">this page over here</a></h1>'
        update_post_from_activity(post, _update(type='Note', content=content,
                                                attachment=[{'type': 'Link', 'href': REFUSED}]))
        row = stored(post)
        assert row.url == KEPT
        assert 'this page over here' in row.body

    def test_nor_is_a_refused_link_in_the_text(self, post, refused):
        update_post_from_activity(post, _update(type='Note', content=BODY_LINK,
                                                attachment=[{'type': 'Link', 'href': REFUSED}]))
        assert stored(post).url == KEPT

    @pytest.mark.parametrize('object_type, post_type', [('Video', POST_TYPE_VIDEO), ('Event', POST_TYPE_EVENT)])
    def test_a_video_or_an_event_keeps_its_own(self, post, refused, object_type, post_type):
        post.type = post_type
        db.session.commit()
        update_post_from_activity(post, _update(type=object_type, content=BODY_LINK))
        assert stored(post).url == KEPT

    def test_a_link_that_is_allowed_is_taken_from_the_text(self, post):
        post.type = POST_TYPE_VIDEO
        db.session.commit()
        update_post_from_activity(post, _update(type='Video', content=BODY_LINK))
        assert stored(post).url == REFUSED

    def test_an_events_quoted_post_does_not_come_back_as_its_link(self, post, refused):
        """The quote's fallback link is cleared from an old row, whatever becomes of the edit's own link."""
        quoted = 'https://quoted.example/notes/1'
        post.type, post.url = POST_TYPE_EVENT, quoted
        db.session.commit()
        update_post_from_activity(post, _update(type='Event', content='<p>a meeting</p>', quoteUrl=quoted,
                                                attachment=[{'type': 'Link', 'href': REFUSED}]))
        assert stored(post).url is None


class TestATitleFromAnAudioFile:
    """An attached audio file's name becomes the title only when it is usable, and is cut to a title's length."""
    @pytest.mark.parametrize('name, title', [('Episode 2', 'Episode 2'), ('e' * 300, 'e' * 255), ('  ', 'after'),
                                             (None, 'after'), (5, 'after')])
    def test_it_is_held_to_what_a_title_holds(self, post, name, title):
        update_post_from_activity(post, _update(type='Note', name='after', attachment=[
            {'type': 'Audio', 'url': 'https://a.example/1.mp3', 'name': name}]))
        assert stored(post).title == title


def test_which_links_are_refused(refused):
    set_setting('block_pages_dev', True)
    assert [link_refused(url) for url in (REFUSED, 'https://new.pages.dev/', 'https://new.example/', 'mailto:a@b.c')] == \
        [True, True, False, False]
    assert Domain.query.filter(Domain.name != 'refused.example').count() == 0     # asking stores nothing


def test_which_texts_hold_a_blocked_phrase(phrases):
    assert holds_blocked_phrase([None, '', 'please buy now'])
    assert not holds_blocked_phrase([None, '', 'fine'])
