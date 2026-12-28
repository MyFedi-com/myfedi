"""The part of update_post_from_activity and update_post_reply_from_activity that does the same job on a Post and on a
PostReply: content, language, tags, mentions and flags.

Both take a loaded row and a dict and fetch nothing here, so no HTTP mock is needed. Both open with
`redis_client.lock(...)`, which the shared `redis_double` cannot serve (fakeredis without lupa has no Lua, and releasing
a lock needs it), so the tests take a double that only grants locks. Both commit on `db.session`, which expires the
rows, so no test refreshes them.
"""
import contextlib

import pytest
from sqlalchemy import event

from app import db
from app.activitypub.util import (update_post_from_activity,
                                  update_post_reply_from_activity)
from app.constants import NOTIF_MENTION
from app.models import Language, Notification, Post, PostReply, User
from app.utils import utcnow
from tests.factories import (make_community, make_instance, make_post,
                             make_post_flair, make_post_reply, make_site,
                             make_user, make_user_block)
from tests.two_domains import register_local_only_onion

PEER = 'peer.example'


class _RedisLockOnlyDouble:
    """`app.redis_client` stand-in whose `.lock(...)` is a context manager that does nothing."""

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):  # mark_site_active calls it: new content stamps the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())


def _seed_post(software='lemmy'):
    """A local community owned by user 1, a remote author on PEER, and one Post. `software` is the post's instance
    software, which the flair branch reads.

    `make_community` hardcodes `instance_id=1` and `user_id=1`, so an instance and a user are seeded first to occupy
    those ids.
    """
    make_site()
    instance = make_instance(PEER, software=software)
    make_user(instance, 'community_owner')
    community = make_community(host=PEER)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    post = make_post(community, author, ap_id=f'https://{PEER}/objects/1')
    db.session.commit()
    return post


def _seed_reply(software='lemmy'):
    """The same scenario plus one PostReply on the Post.

    `software` gates the Mention de-duplication block. `make_instance` defaults to 'mastodon', a microblog app, which
    takes it, so the default here is 'lemmy' and a test that wants de-duplication asks for it.
    """
    post = _seed_post(software=software)
    author = db.session.get(User, post.user_id)
    reply = make_post_reply(post, author, body='before')
    db.session.commit()
    return reply


def _update(**fields):
    """An Update activity with only the object fields a test names. Both functions read `request_json['object']` and
    nothing else, so the envelope has no `type`, `actor` or `id`.
    """
    return {'object': fields}


def test_a_reply_html_content_is_wrapped_and_converted(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(content='hello there'))

    assert reply.body_html == '<p>hello there</p>'
    assert reply.body == 'hello there'


def test_a_reply_wrap_leaves_the_callers_document_unchanged(app, db_session, redis_lock_only_double):
    """The wrapped content goes in a local variable, not back into the caller's document."""
    reply = _seed_reply()
    request_json = _update(content='hello there')

    update_post_reply_from_activity(reply, request_json)

    assert request_json['object']['content'] == 'hello there'


def test_a_reply_already_wrapped_content_is_not_double_wrapped(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(content='<p>hello</p>'))

    assert reply.body_html == '<p>hello</p>'


def test_a_reply_blockquote_content_is_not_wrapped(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(content='<blockquote>q</blockquote>'))

    assert reply.body_html.startswith('<blockquote>')


def test_a_reply_with_null_content_keeps_its_body(app, db_session, redis_lock_only_double):
    """An explicit null is no content. `distinguished` is sent too, to show that only the content is skipped and not
    the whole Update.
    """
    reply = _seed_reply()
    reply.body = 'seeded body'
    reply.body_html = '<p>seeded body html</p>'
    reply.distinguished = False
    db.session.commit()

    update_post_reply_from_activity(reply, _update(content=None, distinguished=True))

    assert reply.body == 'seeded body'
    assert reply.body_html == '<p>seeded body html</p>'
    assert reply.distinguished is True


def test_a_reply_missing_content_key_leaves_the_body_untouched(app, db_session, redis_lock_only_double):
    """The key is absent, not null as in the test above. `distinguished` shows that the rest of the Update still
    applies.
    """
    reply = _seed_reply()
    reply.body = 'seeded body'
    reply.body_html = '<p>seeded body html</p>'
    reply.distinguished = False
    db.session.commit()

    update_post_reply_from_activity(reply, _update(distinguished=True))

    assert reply.body == 'seeded body'
    assert reply.body_html == '<p>seeded body html</p>'
    assert reply.distinguished is True


def test_a_reply_markdown_source_overwrites_the_html_derived_body(app, db_session, redis_lock_only_double):
    """The html and the markdown are different strings, so the assertions show which one won."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='<p>from html</p>',
        source={'mediaType': 'text/markdown', 'content': 'from markdown'},
    ))

    assert reply.body == 'from markdown'
    assert 'from markdown' in reply.body_html
    assert 'from html' not in reply.body_html


def test_a_reply_source_that_is_not_markdown_leaves_the_html_body(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='<p>from html</p>',
        source={'mediaType': 'text/plain', 'content': 'from markdown'},
    ))

    assert reply.body == 'from html'


def test_a_reply_source_that_is_not_a_dict_leaves_the_html_body(app, db_session, redis_lock_only_double):
    """See test_a_reply_none_source_does_not_leak_past_the_dict_check for the input that proves the dict check itself:
    `'mediaType' in 'not a dict'` is only a substring test, so a string is refused with or without it.
    """
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='<p>from html</p>',
        source='not a dict',
    ))

    assert reply.body == 'from html'


def test_a_reply_none_source_does_not_leak_past_the_dict_check(app, db_session, redis_lock_only_double):
    """Without the dict check `'mediaType' in None` would raise a TypeError."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='<p>from html</p>',
        source=None,
    ))

    assert reply.body == 'from html'


def test_a_reply_source_missing_media_type_leaves_the_html_body(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='<p>from html</p>',
        source={'content': 'from markdown'},
    ))

    assert reply.body == 'from html'


def test_a_reply_language_is_applied(app, db_session, redis_lock_only_double):
    """Both languages exist before the call, so this covers the "already exists" branch of `find_language_or_create`.
    The reply starts in English, so "applied" can be told from "was already set".
    """
    reply = _seed_reply()
    english = Language(code='en', name='English')
    german = Language(code='de', name='German')
    db.session.add(english)
    db.session.add(german)
    db.session.commit()
    reply.language_id = english.id
    db.session.commit()
    seeded = reply.language_id

    update_post_reply_from_activity(reply, _update(
        language={'identifier': 'de', 'name': 'German'},
    ))

    assert reply.language_id == german.id
    assert reply.language_id != seeded


def test_a_reply_language_new_to_this_instance_is_created_and_applied(app, db_session, redis_lock_only_double):
    """The new Language row is pending and its `id` is None (autoflush is off), so the function assigns the
    relationship and lets the flush resolve the id. The reply starts in English, so writing NULL would be visible.
    """
    reply = _seed_reply()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    reply.language_id = english.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        language={'identifier': 'ja', 'name': 'Japanese'},
    ))

    created = db.session.query(Language).filter_by(code='ja').one()
    assert created.id is not None
    assert reply.language_id == created.id


def test_a_reply_language_that_is_not_a_dict_is_ignored(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    reply.language_id = english.id
    db.session.commit()
    seeded = reply.language_id

    update_post_reply_from_activity(reply, _update(language='de'))

    assert reply.language_id == seeded


def test_a_reply_content_map_supplies_the_language(app, db_session, redis_lock_only_double):
    """A Mastodon `contentMap` with no `language` sets the language, as on a post."""
    reply = _seed_reply()
    english = Language(code='en', name='English')
    german = Language(code='de', name='German')
    db.session.add_all([english, german])
    db.session.commit()
    reply.language_id = english.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(content='x', contentMap={'de': '<p>hallo</p>'}))

    assert reply.language_id == german.id


def test_a_reply_content_map_naming_an_unknown_language_leaves_it_alone(
        app, db_session, redis_lock_only_double):
    """`find_language` looks up and does not create."""
    reply = _seed_reply()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    reply.language_id = english.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(content='x', contentMap={'xx': '<p>?</p>'}))

    assert reply.language_id == english.id


def test_a_reply_markdown_media_type_renders_the_content(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(content='**bold**', mediaType='text/markdown'))

    assert reply.body == '**bold**'
    assert '<strong>' in reply.body_html or '<b>' in reply.body_html


def test_a_reply_html_media_type_skips_the_wrap(app, db_session, redis_lock_only_double):
    """Declared `text/html` is allowlisted as sent, with no `<p>` wrap."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(content='plain html', mediaType='text/html'))

    assert reply.body_html == 'plain html'


def test_a_reply_update_takes_the_same_lock_timeouts_as_a_post(app, db_session, monkeypatch):
    """A shorter lock on the reply would make a slow edit give up where the same work on a post waits."""
    taken = []

    class _Recording:
        def lock(self, name, **kwargs):
            taken.append((name, kwargs))
            return contextlib.nullcontext()

    monkeypatch.setattr('app.redis_client', _Recording())
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(content='x'))
    update_post_from_activity(reply.post, _update(name='t', content='x', type='Note'))

    assert taken == [(f'lock:post_reply:{reply.id}', {'timeout': 120, 'blocking_timeout': 60}),
                     (f'lock:post:{reply.post.id}', {'timeout': 120, 'blocking_timeout': 60})]


def test_a_reply_distinguished_flag_is_applied(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    reply.distinguished = False
    db.session.commit()

    update_post_reply_from_activity(reply, _update(distinguished=True))

    assert reply.distinguished is True


def test_a_reply_distinguished_flag_is_applied_when_false(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    reply.distinguished = True
    db.session.commit()

    update_post_reply_from_activity(reply, _update(distinguished=False))

    assert reply.distinguished is False


def test_a_reply_replies_enabled_flag_is_applied(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    reply.replies_enabled = True
    db.session.commit()

    update_post_reply_from_activity(reply, _update(repliesEnabled=False))

    assert reply.replies_enabled is False


def test_a_reply_updated_timestamp_is_parsed(app, db_session, redis_lock_only_double):
    """The parsed value is asserted: "is set" would also hold for the `utcnow()` fallback."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='x', updated='2020-01-02T03:04:05+00:00',
    ))

    assert reply.ap_updated.year == 2020
    assert reply.ap_updated.month == 1


def test_a_reply_unparseable_updated_falls_back_to_now(app, db_session, redis_lock_only_double):
    """The current year, not 2020, shows the fallback was used."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='x', updated='not a timestamp',
    ))

    assert reply.ap_updated.year == utcnow().year


def test_a_reply_non_string_updated_falls_back_to_now(app, db_session, redis_lock_only_double):
    """A non-string makes `datetime.fromisoformat` raise a TypeError, not a ValueError."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='x', updated=123,
    ))

    assert reply.ap_updated.year == utcnow().year


def test_a_reply_single_attachment_dict_is_appended(app, db_session, redis_lock_only_double):
    """A lone object is treated as a list of one, not iterated as a dict's keys. Its `name` becomes the alt text."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='body text',
        attachment={'url': 'https://cdn.example/a.png', 'name': 'alt words'},
    ))

    assert '![alt words](https://cdn.example/a.png)' in reply.body


def test_a_reply_attachment_list_is_appended_in_order(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='body text',
        attachment=[{'url': 'https://cdn.example/1.png'},
                    {'url': 'https://cdn.example/2.png'}],
    ))

    assert reply.body.index('1.png') < reply.body.index('2.png')


def test_a_reply_attachment_url_wins_over_href(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='body text',
        attachment=[{'href': 'https://cdn.example/href.png',
                     'url': 'https://cdn.example/url.png'}],
    ))

    assert 'url.png' in reply.body
    assert 'href.png' not in reply.body


def test_a_reply_attachment_href_is_used_when_there_is_no_url(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='body text',
        attachment=[{'href': 'https://cdn.example/href.png'}],
    ))

    assert 'href.png' in reply.body


def test_a_reply_attachment_with_no_url_appends_nothing(app, db_session, redis_lock_only_double):
    """Nothing is appended, not even an empty `![alt]()`."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='body text',
        attachment=[{'name': 'alt only'}],
    ))

    assert reply.body == 'body text'


def test_a_reply_attachment_actually_regenerates_body_html(app, db_session, redis_lock_only_double):
    """The attachment tests above read only `body`, which would look the same if `body_html` were never rebuilt."""
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='body text',
        attachment=[{'url': 'https://cdn.example/a.png', 'name': 'alt words'}],
    ))

    assert '<img' in reply.body_html
    assert 'https://cdn.example/a.png' in reply.body_html


def test_an_empty_attachment_list_does_not_regenerate_the_html(app, db_session, redis_lock_only_double):
    reply = _seed_reply()

    update_post_reply_from_activity(reply, _update(
        content='<p>body text</p>', attachment=[],
    ))

    assert reply.body_html == '<p>body text</p>'


def _seed_local_recipient(name='localuser'):
    """A local user the Mention block can resolve: it looks up `ap_profile_id` equal to the lowercased href and
    `ap_id` None. `make_user` leaves both columns None, so `ap_profile_id` is set here.
    """
    recipient = make_user(None, name, local=True)
    recipient.ap_profile_id = f'https://test.piefed.local/u/{name}'
    db.session.commit()
    return recipient


def _mention(name='localuser'):
    return {'type': 'Mention', 'href': f'https://test.piefed.local/u/{name}'}


def test_a_reply_mention_of_a_local_user_notifies_them(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    notification = db.session.query(Notification).filter_by(
        user_id=recipient.id, notif_type=NOTIF_MENTION).one()
    assert notification.url.endswith(f'/comment/{reply.id}')
    assert notification.subtype == 'comment_mention'


def test_a_reply_mention_increments_the_recipients_unread_count(app, db_session, redis_lock_only_double):
    """Seeded to 3, so "incremented" can be told from "set to 1"."""
    reply = _seed_reply()
    recipient = _seed_local_recipient()
    recipient.unread_notifications = 3
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert recipient.unread_notifications == 4


def test_a_lone_reply_mention_notifies(app, db_session, redis_lock_only_double):
    """A single Mention is the ordinary shape of a Mastodon reply naming one person."""
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(content='hello', tag=[_mention()]))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1


def test_an_edit_does_not_renotify_a_user_mentioned_at_creation(app, db_session, redis_lock_only_double):
    """`create_post_reply` notifies with the same `/comment/<id>` url that the edit looks for."""
    reply = _seed_reply()
    recipient = _seed_local_recipient()
    db.session.add(Notification(user_id=recipient.id, title='mentioned', notif_type=NOTIF_MENTION,
                                subtype='comment_mention', author_id=reply.user_id,
                                url=f'https://test.piefed.local/comment/{reply.id}'))
    db.session.commit()

    update_post_reply_from_activity(reply, _update(content='hello', tag=[_mention()]))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1


def test_a_reply_mention_of_a_remote_user_notifies_nobody(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'},
             {'type': 'Mention', 'href': f'https://{PEER}/u/someone'}],
    ))

    assert db.session.query(Notification).count() == 0


def test_a_reply_mention_with_no_href_notifies_nobody(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, {'type': 'Mention'}],
    ))

    assert db.session.query(Notification).count() == 0


def test_a_reply_mention_of_a_blocked_sender_is_suppressed(app, db_session, redis_lock_only_double):
    """The recipient is the blocker and the reply's author is the blocked."""
    reply = _seed_reply()
    recipient = _seed_local_recipient()
    author = db.session.get(User, reply.user_id)
    make_user_block(recipient, author)

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_second_reply_mention_does_not_duplicate_the_notification(app, db_session, redis_lock_only_double):
    """Two Updates, so that the second can see the first one's committed notification in the query. The next test
    covers a repeat inside one Update.
    """
    reply = _seed_reply()
    recipient = _seed_local_recipient()
    document = _update(content='hello',
                       tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()])

    update_post_reply_from_activity(reply, document)
    update_post_reply_from_activity(reply, document)

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1


def test_the_same_reply_mention_twice_in_one_update_notifies_once(app, db_session, redis_lock_only_double):
    """With autoflush off the query cannot see the first tag's pending notification, so the function remembers who it
    has notified.
    """
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(content='hello', tag=[_mention(), _mention()]))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1
    assert recipient.unread_notifications == 1


def test_a_reply_mention_tag_that_is_not_a_list_notifies_nobody(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(content='hello', tag=42))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_reply_mention_tag_entry_with_no_type_key_notifies_nobody(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'},
             {'href': f'https://test.piefed.local/u/{recipient.user_name}'}],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_reply_tag_of_another_type_is_not_treated_as_a_mention(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'},
             {'type': 'Emoji', 'href': f'https://test.piefed.local/u/{recipient.user_name}'}],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_reply_mention_of_a_local_only_domains_account_notifies_nobody(app, db_session, redis_lock_only_double):
    """An onion account is local and its ap_profile_id equals the href, so only the `is_federating_url` guard keeps
    this Mention from resolving.
    """
    reply = _seed_reply()
    recipient = _seed_local_recipient()
    recipient.ap_profile_id = f'{register_local_only_onion()}/u/localuser'
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'},
             {'type': 'Mention', 'href': recipient.ap_profile_id}],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_reply_mention_with_a_non_string_href_notifies_nobody(app, db_session, redis_lock_only_double):
    reply = _seed_reply()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, {'type': 'Mention', 'href': 1}],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0

def _seed_microblog_chain(length=2):
    """A comment chain on a microblog instance, `length` long, returned oldest first. The last one is the reply to
    update and the others are the ancestors its `path` names.

    `path` is a leading 0 followed by every ancestor's id and the row's own id, as `new_reply` writes it.
    `make_post_reply` sets neither `path` nor `parent_id`, and the de-duplication block iterates over `path`, so both
    are set here. Every comment is by the post's remote author; each suppression test moves only the row its own rule
    reads.
    """
    top = _seed_reply(software='mastodon')
    top.path = [0, top.id]
    db.session.commit()
    chain = [top]
    author = db.session.get(User, top.user_id)
    for _ in range(length - 1):
        parent = chain[-1]
        child = make_post_reply(parent.post, author, body='child')
        child.parent_id = parent.id
        child.path = parent.path + [child.id]
        db.session.commit()
        chain.append(child)
    return chain


def _seed_notification(recipient, subtype, targets, url):
    """A Notification already sent to `recipient`, for the de-duplication queries to find. Give it the `url` of
    another object: a row with the url of the reply under test would be caught by the `existing_notification` check
    instead of the rule being tested.
    """
    notification = Notification(user_id=recipient.id, title='seeded', url=url,
                                notif_type=NOTIF_MENTION, subtype=subtype,
                                targets=targets)
    db.session.add(notification)
    db.session.commit()
    return notification


def test_a_reply_whose_parent_row_is_missing_notifies_nobody(app, db_session, redis_lock_only_double):
    """`parent_id` names a row that is not there, so there is no parent author to compare with."""
    reply = _seed_reply()
    reply.parent_id = 999999
    db.session.commit()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_reply_mention_of_the_parent_authors_own_profile_notifies_nobody(app, db_session, redis_lock_only_double):
    """A top-level reply's parent is the post, so its author is the person replied to, who does not need telling. The
    instance stays 'lemmy' because the first de-duplication rule reads the same row and would hide this check.
    """
    reply = _seed_reply()
    recipient = _seed_local_recipient()
    reply.post.user_id = recipient.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_reply_mention_of_an_unregistered_local_name_notifies_nobody(app, db_session, redis_lock_only_double):
    """Another local user exists, so the lookup is not against an empty table."""
    reply = _seed_reply()
    existing = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention(name='nobody')],
    ))

    assert db.session.query(Notification).count() == 0
    assert existing.unread_notifications == 0


def test_a_microblog_reply_mention_still_notifies_when_no_rule_applies(app, db_session, redis_lock_only_double):
    """The de-duplication block runs and none of its rules matches. This shows that the "no notification" tests below,
    which use the same fixture, really reach the notification.
    """
    _, reply = _seed_microblog_chain()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, notif_type=NOTIF_MENTION).count() == 1


def test_a_microblog_reply_mention_of_the_post_author_is_suppressed(app, db_session, redis_lock_only_double):
    """Only the post's author is the recipient; the parent comment's is not, or the earlier parent-author check would
    suppress the Mention first.
    """
    _, reply = _seed_microblog_chain()
    recipient = _seed_local_recipient()
    reply.post.user_id = recipient.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention').count() == 0


def test_a_microblog_reply_mention_already_sent_as_a_post_mention_is_suppressed(app, db_session, redis_lock_only_double):
    """The seeded row has the post's url, so the `existing_notification` url check is not what suppresses the Mention.
    The assertion filters on subtype because the seeded row is itself a mention notification.
    """
    _, reply = _seed_microblog_chain()
    recipient = _seed_local_recipient()
    _seed_notification(recipient, 'post_mention', {'post_id': reply.post_id},
                       f'https://test.piefed.local/post/{reply.post_id}')

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention').count() == 0


def test_a_microblog_reply_mention_mirroring_a_comment_mention_in_the_chain_is_suppressed(app, db_session, redis_lock_only_double):
    """The ancestor comment already mentioned this recipient. Its author is remote and the seeded row has its url, so
    no other rule fires.
    """
    top, reply = _seed_microblog_chain()
    recipient = _seed_local_recipient()
    _seed_notification(recipient, 'comment_mention', {'comment_id': top.id},
                       f'https://test.piefed.local/comment/{top.id}')

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, url=f'https://test.piefed.local/comment/{reply.id}').count() == 0
    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention').count() == 1


def test_a_microblog_reply_mention_of_an_ancestor_comments_author_is_suppressed(app, db_session, redis_lock_only_double):
    """Three comments, with the oldest by the recipient. In a chain of two the only ancestor is the parent, and the
    earlier parent-author check would suppress the Mention first.
    """
    top, _, reply = _seed_microblog_chain(3)
    recipient = _seed_local_recipient()
    top.user_id = recipient.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention').count() == 0


def test_a_top_level_microblog_reply_mention_skips_the_ancestor_lookup(app, db_session, redis_lock_only_double):
    """A top-level comment's `path` holds only 0 and its own id, so it has no ancestors, and `WHERE id IN ()` is an
    error in Postgres. The notification itself is asserted, so skipping the whole block would fail too.
    """
    reply = _seed_reply(software='mastodon')
    reply.path = [0, reply.id]
    db.session.commit()
    recipient = _seed_local_recipient()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention',
        url=f'https://test.piefed.local/comment/{reply.id}').count() == 1


def test_an_mbin_reply_mention_of_the_post_author_is_suppressed(app, db_session, redis_lock_only_double):
    """'mbin' is not in MICROBLOG_APPS, so the gate on the de-duplication block names it separately."""
    _, reply = _seed_microblog_chain()
    reply.instance.software = 'mbin'
    recipient = _seed_local_recipient()
    reply.post.user_id = recipient.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention').count() == 0


def test_a_microblog_reply_mention_of_its_own_author_is_still_notified(app, db_session, redis_lock_only_double):
    """The reply's own id is kept out of the ancestors, or the "authored a comment further up" rule would suppress
    this. It pins current behaviour, without claiming it is wanted.
    """
    _, reply = _seed_microblog_chain()
    recipient = _seed_local_recipient()
    reply.user_id = recipient.id
    db.session.commit()

    update_post_reply_from_activity(reply, _update(
        content='hello',
        tag=[{'type': 'Hashtag', 'name': '#x'}, _mention()],
    ))

    assert db.session.query(Notification).filter_by(
        user_id=recipient.id, subtype='comment_mention').count() == 1


def test_a_post_markdown_source_sets_body_and_html(app, db_session, redis_lock_only_double):
    """`content` and `source['content']` differ, so the assertions show which one was used."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='<p>from html</p>',
        source={'mediaType': 'text/markdown', 'content': 'from markdown'},
        type='Note',
    ))

    assert post.body == 'from markdown'
    assert 'from markdown' in post.body_html
    assert 'from html' not in post.body_html


def test_a_post_source_that_is_not_markdown_falls_through_to_the_next_arm(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='<p>from html</p>',
        source={'mediaType': 'text/plain', 'content': 'from markdown'},
        type='Note',
    ))

    assert post.body == 'from html'


def test_a_post_source_that_is_not_a_dict_falls_through_to_the_wrap(app, db_session, redis_lock_only_double):
    """As on the reply side, the None test below is the one that proves the dict check."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='<p>from html</p>', source='not a dict', type='Note',
    ))

    assert post.body == 'from html'


def test_a_post_source_with_no_media_type_is_skipped(app, db_session, redis_lock_only_double):
    """The new title shows that the rest of the Update still applies."""
    post = _seed_post()
    post.body = 'seeded body'
    db.session.commit()

    update_post_from_activity(post, _update(
        name='a new title',
        content='<p>from html</p>',
        source={'content': 'from markdown'},
        type='Note',
    ))

    assert post.body == 'from html'
    assert post.title == 'a new title'


def test_a_post_none_source_does_not_leak_past_the_dict_check(app, db_session, redis_lock_only_double):
    """Without the dict check `'mediaType' in None` would raise a TypeError."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='<p>from html</p>', source=None, type='Note',
    ))

    assert post.body == 'from html'


def test_a_post_html_media_type_allowlists_the_content(app, db_session, redis_lock_only_double):
    """The next test tells this branch apart from the default one, which gives the same result for content that is
    already wrapped.
    """
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='<p>plain html</p>', mediaType='text/html', type='Note',
    ))

    assert post.body_html == '<p>plain html</p>'
    assert post.body == 'plain html'


def test_a_post_html_media_type_skips_the_wrap_that_else_would_apply(app, db_session, redis_lock_only_double):
    """Declared `text/html` is allowlisted as sent, with no `<p>` wrap."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='plain html', mediaType='text/html', type='Note',
    ))

    assert post.body_html == 'plain html'


def test_a_post_markdown_media_type_renders_the_content(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='**bold**', mediaType='text/markdown', type='Note',
    ))

    assert post.body == '**bold**'
    assert '<strong>' in post.body_html or '<b>' in post.body_html


def test_a_post_unrecognized_media_type_falls_through_to_the_wrap(app, db_session, redis_lock_only_double):
    """The exact `==` matters: `markdown_to_html` would give the same text with a trailing newline."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='bare words', mediaType='text/plain', type='Note',
    ))

    assert post.body_html == '<p>bare words</p>'
    assert post.body == 'bare words'


def test_a_post_already_wrapped_content_is_not_double_wrapped(app, db_session, redis_lock_only_double):
    """Asserted on `body_html`: `body` reads the same however many `<p>` surround the text."""
    post = _seed_post()

    update_post_from_activity(post, _update(content='<p>hello</p>', type='Note'))

    assert post.body_html == '<p>hello</p>'


def test_a_post_bare_content_is_wrapped_and_allowlisted(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(content='bare words', type='Note'))

    assert post.body_html == '<p>bare words</p>'


def test_a_post_wrap_leaves_the_callers_document_unchanged(app, db_session, redis_lock_only_double):
    """The wrapped content goes in a local variable, not back into the caller's document."""
    post = _seed_post()
    request_json = _update(content='bare words', type='Note')

    update_post_from_activity(post, request_json)

    assert request_json['object']['content'] == 'bare words'


def test_a_post_blockquote_content_is_not_wrapped(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(content='<blockquote>q</blockquote>', type='Note'))

    assert post.body_html.startswith('<blockquote>')


def test_a_post_with_null_content_keeps_its_body(app, db_session, redis_lock_only_double):
    """An explicit null is no content."""
    post = _seed_post()
    post.body = 'seeded body'
    db.session.commit()

    update_post_from_activity(post, _update(content=None, name='a title', type='Note'))

    assert post.body == 'seeded body'


def test_a_post_missing_content_key_leaves_the_body_untouched(app, db_session, redis_lock_only_double):
    """The key is absent, not null as in the test above."""
    post = _seed_post()
    post.body = 'seeded body'
    post.body_html = '<p>seeded body html</p>'
    db.session.commit()

    update_post_from_activity(post, _update(name='a title', type='Note'))

    assert post.body == 'seeded body'
    assert post.body_html == '<p>seeded body html</p>'


def test_a_post_name_sets_the_title_and_clears_microblog(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.microblog = True
    db.session.commit()

    update_post_from_activity(post, _update(name='A New Title', content='x', type='Note'))

    assert post.title == 'A New Title'
    assert post.microblog is False


def test_a_post_with_no_name_autogenerates_a_microblog_title(app, db_session, redis_lock_only_double):
    """The full stop matters: `microblog_content_to_title` replaces very short text without punctuation by a fixed
    string that is too long to get the prefix.
    """
    post = _seed_post()
    post.microblog = False
    db.session.commit()

    update_post_from_activity(post, _update(content='Hi there.', type='Note'))

    assert post.title == '[Microblog] Hi there'
    assert post.microblog is True


def test_a_null_post_name_is_treated_like_a_missing_one(app, db_session, redis_lock_only_double):
    """A Mastodon status has no title, so a null `name` means the same as none."""
    post = _seed_post()
    post.microblog = False
    db.session.commit()

    update_post_from_activity(post, _update(name=None, content='Hi there.', type='Note'))

    assert post.title == '[Microblog] Hi there'
    assert post.microblog is True


def test_a_long_autogenerated_title_is_not_prefixed(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(
        content='a considerably longer sentence than the other one', type='Note',
    ))

    assert not post.title.startswith('[Microblog] ')
    assert post.title == 'a considerably longer sentence than the other one'


def test_an_autogenerated_title_of_exactly_twenty_chars_is_not_prefixed(app, db_session, redis_lock_only_double):
    """The exact boundary of the `< 20` check."""
    post = _seed_post()

    update_post_from_activity(post, _update(content='this is twenty chars', type='Note'))

    assert not post.title.startswith('[Microblog] ')
    assert post.title == 'this is twenty chars'


def test_a_post_with_no_anchor_in_its_content_leaves_the_url_untouched(app, db_session, redis_lock_only_double):
    """`type='Video'` because a Note goes on to the links section, which sets `post.url` again from the attachments
    and would hide the result. A Video returns before that.
    """
    post = _seed_post()
    post.url = 'https://original.example/keep'
    db.session.commit()

    update_post_from_activity(post, _update(content='Hi there.', type='Video'))

    assert post.url == 'https://original.example/keep'


def test_an_nsfl_keyword_in_a_new_title_sets_the_flag(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.nsfl = False
    db.session.commit()

    update_post_from_activity(post, _update(name='[NSFL] a title', content='x', type='Note'))

    assert post.nsfl is True


def test_an_nsfl_keyword_parenthesized_in_a_new_title_sets_the_flag(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.nsfl = False
    db.session.commit()

    update_post_from_activity(post, _update(name='(NSFL) a title', content='x', type='Note'))

    assert post.nsfl is True


def test_an_nsfl_combat_keyword_in_a_new_title_sets_the_flag(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.nsfl = False
    db.session.commit()

    update_post_from_activity(post, _update(name='[COMBAT] a title', content='x', type='Note'))

    assert post.nsfl is True


def test_an_nsfw_keyword_in_a_new_title_sets_the_flag(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.nsfw = False
    db.session.commit()

    update_post_from_activity(post, _update(name='(NSFW) a title', content='x', type='Note'))

    assert post.nsfw is True


def test_an_nsfw_bracketed_keyword_in_a_new_title_sets_the_flag(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.nsfw = False
    db.session.commit()

    update_post_from_activity(post, _update(name='[NSFW] a title', content='x', type='Note'))

    assert post.nsfw is True


def test_an_unchanged_title_does_not_rescan_for_keywords(app, db_session, redis_lock_only_double):
    """The seeded title holds a keyword and the flag is False, so a rescan would be visible."""
    post = _seed_post()
    post.title = '[NSFL] already'
    post.nsfl = False
    db.session.commit()

    update_post_from_activity(post, _update(name='[NSFL] already', content='x', type='Note'))

    assert post.nsfl is False


def test_a_sensitive_flag_overrides_the_title_scan(app, db_session, redis_lock_only_double):
    """`sensitive` is applied after the keyword scan."""
    post = _seed_post()
    post.nsfw = False
    db.session.commit()

    update_post_from_activity(post, _update(
        name='[NSFW] a title', content='x', sensitive=False, type='Note',
    ))

    assert post.nsfw is False


def test_an_nsfl_key_is_applied(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.nsfl = True
    db.session.commit()

    update_post_from_activity(post, _update(name='a title', content='x', nsfl=False, type='Note'))

    assert post.nsfl is False


def test_a_post_language_dict_is_applied(app, db_session, redis_lock_only_double):
    """Both languages exist before the call, so this covers the "already exists" branch of `find_language_or_create`.
    The post starts in English, so "applied" can be told from "was already set".
    """
    post = _seed_post()
    english = Language(code='en', name='English')
    german = Language(code='de', name='German')
    db.session.add(english)
    db.session.add(german)
    db.session.commit()
    post.language_id = english.id
    db.session.commit()
    seeded = post.language_id

    update_post_from_activity(post, _update(
        name='t', content='x', language={'identifier': 'de', 'name': 'German'}, type='Note',
    ))

    assert post.language_id == german.id
    assert post.language_id != seeded


def test_a_post_language_new_to_this_instance_is_created_and_applied(app, db_session, redis_lock_only_double):
    """The new row's id is None until the flush, and so is the post's language id, so comparing ids alone would see no
    change and drop the language.
    """
    post = _seed_post()
    assert post.language_id is None

    update_post_from_activity(post, _update(
        name='t', content='x', language={'identifier': 'ja', 'name': 'Japanese'}, type='Note',
    ))

    created = db.session.query(Language).filter_by(code='ja').one()
    assert created.id is not None
    assert post.language_id == created.id


def test_a_post_content_map_supplies_the_language(app, db_session, redis_lock_only_double):
    """`find_language` looks up and does not create, so the language is seeded here."""
    post = _seed_post()
    english = Language(code='en', name='English')
    german = Language(code='de', name='German')
    db.session.add(english)
    db.session.add(german)
    db.session.commit()
    post.language_id = english.id
    db.session.commit()
    seeded = post.language_id

    update_post_from_activity(post, _update(
        name='t', content='x', contentMap={'de': '<p>hallo</p>'}, type='Note',
    ))

    assert post.language_id == german.id
    assert post.language_id != seeded


def test_a_post_content_map_that_is_not_a_dict_is_ignored(app, db_session, redis_lock_only_double):
    """German is seeded because iterating the list also yields 'de': without the dict check it would be assigned."""
    post = _seed_post()
    english = Language(code='en', name='English')
    german = Language(code='de', name='German')
    db.session.add(english)
    db.session.add(german)
    db.session.commit()
    post.language_id = english.id
    db.session.commit()
    seeded = post.language_id

    update_post_from_activity(post, _update(
        name='t', content='x', contentMap=['de', 'fr'], type='Note',
    ))

    assert post.language_id == seeded


def test_an_empty_post_content_map_leaves_the_language_alone(app, db_session, redis_lock_only_double):
    post = _seed_post()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    post.language_id = english.id
    db.session.commit()

    update_post_from_activity(post, _update(name='t', content='x', contentMap={}, type='Note'))

    assert post.language_id == english.id


def test_a_post_language_dict_wins_over_content_map(app, db_session, redis_lock_only_double):
    """The two name different languages, so the winner is visible."""
    post = _seed_post()
    english = Language(code='en', name='English')
    german = Language(code='de', name='German')
    db.session.add(english)
    db.session.add(german)
    db.session.commit()
    post.language_id = english.id
    db.session.commit()

    update_post_from_activity(post, _update(
        name='t', content='x',
        language={'identifier': 'de', 'name': 'German'},
        contentMap={'fr': '<p>bonjour</p>'},
        type='Note',
    ))

    assert post.language_id == german.id


def test_a_post_language_that_is_not_a_dict_is_ignored(app, db_session, redis_lock_only_double):
    post = _seed_post()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    post.language_id = english.id
    db.session.commit()
    seeded = post.language_id

    update_post_from_activity(post, _update(name='t', content='x', language='de', type='Note'))

    assert post.language_id == seeded


def test_an_unchanged_post_language_is_not_reassigned(app, db_session, redis_lock_only_double):
    """Assigning the same row again would be invisible in `language_id`, so the assignments themselves are recorded.
    Another language shows that they are."""
    post = _seed_post()
    german = Language(code='de', name='German')
    db.session.add(german)
    db.session.commit()
    post.language_id = german.id
    db.session.commit()
    assigned = []

    def record(_post, language, _old, _initiator):
        assigned.append(language.code)

    event.listen(Post.language, 'set', record)
    try:
        for code, name in (('de', 'German'), ('fr', 'French')):
            update_post_from_activity(post, _update(
                name='t2', content='x', language={'identifier': code, 'name': name}, type='Note',
            ))
    finally:
        event.remove(Post.language, 'set', record)

    assert assigned == ['fr']
    assert db.session.query(Language).filter_by(code='de').count() == 1


def test_a_post_hashtag_is_attached(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x', tag=[{'type': 'Hashtag', 'name': '#topic'}], type='Note',
    ))

    assert any('topic' in t.name.lower() for t in post.tags)


def test_a_hashtag_matching_the_community_name_is_ignored(app, db_session, redis_lock_only_double):
    """Lemmy adds the community's name as a hashtag to every post."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x',
        tag=[{'type': 'Hashtag', 'name': '#' + post.community.name}],
        type='Note',
    ))

    assert len(list(post.tags)) == 0


def test_a_mention_tag_is_not_treated_as_a_hashtag(app, db_session, redis_lock_only_double):
    """A Mention has no `name`, so reading it as a Hashtag would raise a KeyError."""
    post = _seed_post()

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention()], type='Note'))

    assert len(list(post.tags)) == 0


def test_a_post_tag_entry_with_no_type_key_is_skipped(app, db_session, redis_lock_only_double):
    """The entry with no type comes first, so the hashtag after it shows that the loop carried on. Its href names a
    local user and the post has a flair, so the Mention and flair comparisons are covered too.
    """
    post = _seed_post(software='lemmy')
    make_post_flair(post)
    recipient = _seed_local_recipient()

    update_post_from_activity(post, _update(
        name='a new title', content='x',
        tag=[{'href': f'https://test.piefed.local/u/{recipient.user_name}'},
             {'type': 'Hashtag', 'name': '#topic'}],
        type='Note',
    ))

    assert len(list(post.tags)) == 1
    assert 'topic' in list(post.tags)[0].name.lower()
    assert len(list(post.flair)) == 1
    assert post.title == 'a new title'
    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_nameless_hashtag_is_skipped_and_the_rest_processed(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='a new title', content='x',
        tag=[{'type': 'Hashtag'}, {'type': 'Hashtag', 'name': None},
             {'type': 'Hashtag', 'name': '#topic'}],
        type='Note',
    ))

    assert [t.name.lower() for t in post.tags] == ['topic']
    assert post.title == 'a new title'


def test_a_post_with_no_tag_key_leaves_existing_tags_untouched(app, db_session, redis_lock_only_double):
    post = _seed_post()
    update_post_from_activity(post, _update(
        name='t', content='x', tag=[{'type': 'Hashtag', 'name': '#topic'}], type='Note',
    ))
    seeded_names = {t.name for t in post.tags}
    assert seeded_names

    update_post_from_activity(post, _update(name='t2', content='x', type='Note'))

    assert {t.name for t in post.tags} == seeded_names


def test_a_post_tag_that_is_not_a_list_leaves_existing_tags_untouched(app, db_session, redis_lock_only_double):
    post = _seed_post()
    update_post_from_activity(post, _update(
        name='t', content='x', tag=[{'type': 'Hashtag', 'name': '#topic'}], type='Note',
    ))
    seeded_names = {t.name for t in post.tags}
    assert seeded_names

    update_post_from_activity(post, _update(name='t2', content='x', tag=42, type='Note'))

    assert {t.name for t in post.tags} == seeded_names


def test_a_post_mention_of_a_local_user_notifies_them(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention()], type='Note'))

    notification = db.session.query(Notification).filter_by(
        user_id=recipient.id, notif_type=NOTIF_MENTION).one()
    assert notification.subtype == 'post_mention'
    assert notification.url.endswith(f'/post/{post.id}')


def test_a_post_mention_increments_the_recipients_unread_count(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()
    recipient.unread_notifications = 3
    db.session.commit()

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention()], type='Note'))

    assert recipient.unread_notifications == 4


def test_a_second_post_mention_does_not_duplicate_the_notification(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()
    document = _update(name='t', content='x', tag=[_mention()], type='Note')

    update_post_from_activity(post, document)
    update_post_from_activity(post, document)

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1


def test_a_post_mention_is_titled_in_the_recipients_language(app, db_session, redis_lock_only_double, monkeypatch):
    """Without this the title would be in the locale of the request, which on an inbox request is the delivering
    peer's.
    """
    post = _seed_post()
    recipient = _seed_local_recipient()
    language_calls = []
    entered_locales = []

    def fake_get_recipient_language(user_id):
        language_calls.append(user_id)
        return 'ca'

    @contextlib.contextmanager
    def fake_force_locale(locale):
        entered_locales.append(locale)
        yield

    monkeypatch.setattr('app.activitypub.util.get_recipient_language', fake_get_recipient_language)
    monkeypatch.setattr('app.activitypub.util.force_locale', fake_force_locale)

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention()], type='Note'))

    assert language_calls == [recipient.id]
    assert entered_locales == ['ca']
    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1


def test_the_same_post_mention_twice_in_one_update_notifies_once(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention(), _mention()], type='Note'))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 1
    assert recipient.unread_notifications == 1


def test_a_post_tag_of_another_type_is_not_treated_as_a_mention(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()

    update_post_from_activity(post, _update(
        name='t', content='x',
        tag=[{'type': 'Emoji', 'href': f'https://test.piefed.local/u/{recipient.user_name}'}],
        type='Note',
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_post_mention_with_no_href_notifies_nobody(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()

    update_post_from_activity(post, _update(name='t', content='x', tag=[{'type': 'Mention'}], type='Note'))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_post_mention_with_a_non_string_href_notifies_nobody(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()

    update_post_from_activity(post, _update(
        name='t', content='x', tag=[{'type': 'Mention', 'href': 1}], type='Note',
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_post_mention_of_a_local_only_domains_account_notifies_nobody(app, db_session, redis_lock_only_double):
    """An onion account is local and its ap_profile_id equals the href, so only the `is_federating_url` guard keeps
    this Mention from resolving.
    """
    post = _seed_post()
    recipient = _seed_local_recipient()
    recipient.ap_profile_id = f'{register_local_only_onion()}/u/localuser'
    db.session.commit()

    update_post_from_activity(post, _update(
        name='t', content='x',
        tag=[{'type': 'Mention', 'href': recipient.ap_profile_id}],
        type='Note',
    ))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_post_mention_of_an_unregistered_local_name_notifies_nobody(app, db_session, redis_lock_only_double):
    """Another local user exists, so the lookup is not against an empty table."""
    post = _seed_post()
    existing = _seed_local_recipient()

    update_post_from_activity(post, _update(
        name='t', content='x', tag=[_mention(name='nobody')], type='Note',
    ))

    assert db.session.query(Notification).count() == 0
    assert existing.unread_notifications == 0


def test_a_post_mention_of_a_blocked_sender_is_suppressed(app, db_session, redis_lock_only_double):
    """The recipient is the blocker and the post's author is the blocked."""
    post = _seed_post()
    recipient = _seed_local_recipient()
    author = db.session.get(User, post.user_id)
    make_user_block(recipient, author)

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention()], type='Note'))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_post_mention_of_its_own_author_is_suppressed(app, db_session, redis_lock_only_double):
    post = _seed_post()
    recipient = _seed_local_recipient()
    post.user_id = recipient.id
    db.session.commit()

    update_post_from_activity(post, _update(name='t', content='x', tag=[_mention()], type='Note'))

    assert db.session.query(Notification).filter_by(user_id=recipient.id).count() == 0


def test_a_non_community_tag_is_not_treated_as_flair(app, db_session, redis_lock_only_double):
    """The entry has the fields `find_flair_or_create` reads, so only its type keeps it out."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x',
        tag=[{'type': 'Something', 'display_name': 'Ignored',
              'id': f'https://{PEER}/flair/ignored'}],
        type='Note',
    ))

    assert len(list(post.flair)) == 0


def test_a_community_tag_becomes_flair(app, db_session, redis_lock_only_double):
    """`find_flair_or_create` reads `display_name` or `preferredUsername`, not `name`."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x',
        tag=[{'type': 'lemmy:CommunityTag', 'display_name': 'News',
              'id': f'https://{PEER}/flair/news'}],
        type='Note',
    ))

    assert len(list(post.flair)) == 1


def test_a_piefed_instance_clears_flair_with_no_flair_tags(app, db_session, redis_lock_only_double):
    """A flair is seeded, so "cleared" can be told from "there never was one"."""
    post = _seed_post(software='piefed')
    make_post_flair(post)

    update_post_from_activity(post, _update(name='t', content='x', tag=[], type='Note'))

    assert len(list(post.flair)) == 0


def test_a_pylova_instance_clears_flair_with_no_flair_tags(app, db_session, redis_lock_only_double):
    post = _seed_post(software='pylova')
    make_post_flair(post)

    update_post_from_activity(post, _update(name='t', content='x', tag=[], type='Note'))

    assert len(list(post.flair)) == 0


def test_a_lemmy_instance_keeps_flair_when_no_flair_tags_arrive(app, db_session, redis_lock_only_double):
    """Lemmy does not send flair, so an Update without any says nothing about it."""
    post = _seed_post(software='lemmy')
    make_post_flair(post)

    update_post_from_activity(post, _update(name='t', content='x', tag=[], type='Note'))

    assert len(list(post.flair)) == 1


def test_comments_enabled_defaults_to_true_when_absent(app, db_session, redis_lock_only_double):
    """Seeded False, as the column's own default would make this vacuous."""
    post = _seed_post()
    post.comments_enabled = False
    db.session.commit()

    update_post_from_activity(post, _update(name='t', content='x', type='Note'))

    assert post.comments_enabled is True


def test_comments_enabled_is_applied_when_present(app, db_session, redis_lock_only_double):
    post = _seed_post()
    post.comments_enabled = True
    db.session.commit()

    update_post_from_activity(post, _update(name='t', content='x', commentsEnabled=False, type='Note'))

    assert post.comments_enabled is False


def test_a_post_updated_timestamp_is_parsed(app, db_session, redis_lock_only_double):
    """The parsed value is asserted: "is set" would also hold for the `utcnow()` fallback."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x', updated='2020-01-02T03:04:05+00:00', type='Note',
    ))

    assert post.ap_updated.year == 2020
    assert post.ap_updated.month == 1


def test_a_post_unparseable_updated_falls_back_to_now(app, db_session, redis_lock_only_double):
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x', updated='not a timestamp', type='Note',
    ))

    assert post.ap_updated.year == utcnow().year


def test_a_post_non_string_updated_falls_back_to_now(app, db_session, redis_lock_only_double):
    """A non-string makes `datetime.fromisoformat` raise a TypeError, not a ValueError."""
    post = _seed_post()

    update_post_from_activity(post, _update(
        name='t', content='x', updated=123, type='Note',
    ))

    assert post.ap_updated.year == utcnow().year
