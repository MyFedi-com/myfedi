"""`create_post_reply`, which stores a remote reply, and `notify_about_post_reply`, which tells subscribers
about one. Both are called directly.

A refusal returns None and stores no reply, so most tests of one turn on the ActivityPub log (`ap_log`) and
compare its message, which says which check refused. Telling subscribers takes a Redis lock, which the shared
fakeredis fixture cannot serve, so `redis_lock_only_double` stands in for it.
"""
import contextlib

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app import db
from app.activitypub.util import create_post_reply
from app.shared.post_notices import notify_about_post_reply
from app.constants import MICROBLOG_APPS, NOTIF_MENTION, NOTIF_POST, NOTIF_REPLY
from app.models import ActivityPubLog, Language, Notification, PostReply, User, UserFlair
from app.utils import utcnow
from app.shared.new_content import new_reply
from tests.factories import (make_community, make_instance, make_instance_block,
                             make_notification_subscription, make_post, make_post_reply,
                             make_site, make_user, make_user_block)
from tests.two_domains import register_local_only_onion

PEER = 'peer.example'


class _RedisLockOnlyDouble:
    """Stands in for `app.redis_client`, with a lock that does nothing: fakeredis has no Lua, which redis-py
    needs to release one.
    """

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):  # new content stamps the site's ETag clock through it
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())


@pytest.fixture
def ap_log(app):
    """Turns on the ActivityPubLog row, which is off by default, so a refusal can be told by its message. The
    `app` fixture lasts the whole session, so the setting is put back.
    """
    app.config['LOG_ACTIVITYPUB_TO_DB'] = True
    yield
    app.config['LOG_ACTIVITYPUB_TO_DB'] = False


def _seed_scenario(local_only=False):
    """A community owned by user 1, a remote author, a remote replier and a Post to reply to.

    `make_community` hardcodes instance 1 and user 1, so those are made first. The post's `ap_id` contains
    'post' because `find_reply_parent` looks for that.
    """
    make_site()
    instance = make_instance(PEER)
    make_user(instance, 'community_owner')
    community = make_community(host=PEER)
    community.ap_fetched_at = utcnow()
    community.local_only = local_only
    author = make_user(instance, 'author')
    replier = make_user(instance, 'replier')
    post = make_post(community, author, ap_id=f'https://{PEER}/post/1')
    db.session.commit()
    return community, post, replier


def _reply_doc(**fields):
    """A Create with its `object`. It is addressed to Public by default: without an address it would count as a
    direct message and be refused before any later check.
    """
    obj = {'id': f'https://{PEER}/comment/1', 'type': 'Note',
           'to': ['https://www.w3.org/ns/activitystreams#Public'], 'cc': []}
    obj.update(fields)
    return {'id': f'https://{PEER}/activities/create/1',
            'type': 'Create',
            'object': obj}


def _create(community, post, replier, document=None, in_reply_to=None, store_ap_json=True):
    """Calls `create_post_reply` as its callers do."""
    return create_post_reply(
        store_ap_json=store_ap_json,
        community=community,
        in_reply_to=in_reply_to if in_reply_to is not None else post.ap_id,
        request_json=document if document is not None else _reply_doc(content='hello'),
        user=replier,
    )


def test_a_local_only_community_discards_the_reply(app, db_session, redis_lock_only_double, ap_log):
    """A local-only community takes no federated replies."""
    community, post, replier = _seed_scenario(local_only=True)

    result = _create(community, post, replier)

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert 'local only' in log.exception_message


@pytest.mark.parametrize('store_ap_json, expect_document', [(True, True), (False, False)])
def test_store_ap_json_decides_whether_the_log_row_carries_the_document(
        app, db_session, redis_lock_only_double, ap_log, store_ap_json, expect_document):
    """The local-only refusal is the first to write a log row, so nothing else can be why the document is
    missing from it.
    """
    community, post, replier = _seed_scenario(local_only=True)

    result = _create(community, post, replier, store_ap_json=store_ap_json)

    assert result is None
    log = ActivityPubLog.query.one()
    if expect_document:
        assert log.activity_json is not None
        assert f'https://{PEER}/activities/create/1' in log.activity_json
    else:
        assert log.activity_json is None


@pytest.mark.parametrize('visibility_field,expected', [
    ({'to': [], 'cc': []}, 'direct'),
])
def test_a_direct_reply_is_refused(app, db_session, redis_lock_only_double, ap_log,
                                       visibility_field, expected):
    """A reply with no address at all is a direct message. A followers-only one is stored
    (tests/test_visibility_ingest.py).
    """
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello', **visibility_field)

    result = _create(community, post, replier, document=document)

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert expected in log.exception_message


def test_an_unresolvable_parent_is_refused(app, db_session, redis_lock_only_double, ap_log):
    """The message is compared whole: the unreachable check inside, 'Could not find parent post', reads much the
    same.
    """
    community, post, replier = _seed_scenario()

    result = _create(community, post, replier, in_reply_to=f'https://{PEER}/nothing/1')

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Unable to find parent post/comment'


def test_a_reply_to_an_archived_post_is_refused(app, db_session, redis_lock_only_double, ap_log):
    """`Post.archived` holds the location of the archived copy, not a flag."""
    community, post, replier = _seed_scenario()
    post.archived = 'https://s3.example/archived/1.json.gz'
    db.session.commit()

    result = _create(community, post, replier)

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert 'archived' in log.exception_message


def test_a_reply_from_a_blocked_user_is_refused(app, db_session, redis_lock_only_double, ap_log):
    """The message is compared whole: `new_reply` checks the same block again and refuses with 'Replier
    blocked', so a looser check would not show whether this one works.
    """
    community, post, replier = _seed_scenario()
    make_user_block(post.author, replier)

    result = _create(community, post, replier)

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Post author blocked replier'


def test_bare_content_is_wrapped_and_allowlisted(app, db_session, redis_lock_only_double):
    """There is no `source`, so `body` is derived from the html."""
    community, post, replier = _seed_scenario()

    reply = _create(community, post, replier, document=_reply_doc(content='hello there'))

    assert reply.body_html == '<p>hello there</p>'
    assert reply.body == 'hello there'


def test_wrapping_content_leaves_the_callers_document_unchanged(app, db_session, redis_lock_only_double):
    """The document belongs to the caller, which still uses it."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello there')

    _create(community, post, replier, document=document)

    assert document['object']['content'] == 'hello there'


def test_already_wrapped_content_is_not_double_wrapped(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()

    reply = _create(community, post, replier, document=_reply_doc(content='<p>hello</p>'))

    assert reply.body_html == '<p>hello</p>'


def test_blockquote_content_is_not_wrapped(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()

    reply = _create(community, post, replier,
                    document=_reply_doc(content='<blockquote>q</blockquote>'))

    assert reply.body_html.startswith('<blockquote>')


def test_a_markdown_source_overwrites_the_html_derived_body(app, db_session, redis_lock_only_double):
    """`source` wins over the html when it is markdown."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='<p>from html</p>',
                          source={'mediaType': 'text/markdown', 'content': 'from markdown'})

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'from markdown'
    assert 'from markdown' in reply.body_html
    assert 'from html' not in reply.body_html


def test_a_source_with_no_media_type_leaves_the_html_body(app, db_session, redis_lock_only_double):
    """A `source` that does not say it is markdown is not trusted to be."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='<p>from html</p>', source={'content': 'from markdown'})

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'from html'


def test_a_source_that_is_not_a_dict_leaves_the_html_body(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='<p>from html</p>', source=None)

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'from html'


def test_a_source_with_a_non_markdown_media_type_leaves_the_html_body(app, db_session, redis_lock_only_double):
    """The html wins again when `mediaType` says it is something else."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='<p>from html</p>',
                          source={'mediaType': 'text/html', 'content': 'from markdown'})

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'from html'


def test_a_reply_with_null_content_is_created_with_an_empty_body(app, db_session, redis_lock_only_double):
    """A null `content` is an empty body; an exception would lose the reply. `distinguished` is sent along to
    show that the rest of the document is still read.
    """
    community, post, replier = _seed_scenario()
    document = _reply_doc(content=None, distinguished=True)

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    persisted = PostReply.query.filter_by(ap_id=f'https://{PEER}/comment/1').one()
    assert persisted.body == ''
    assert persisted.body_html == ''
    assert persisted.distinguished is True


def test_a_reply_missing_the_content_key_is_created_with_an_empty_body(app, db_session, redis_lock_only_double):
    """As for a null `content`, when the key is missing altogether."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(distinguished=True)
    assert 'content' not in document['object']

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    persisted = PostReply.query.filter_by(ap_id=f'https://{PEER}/comment/1').one()
    assert persisted.body == ''
    assert persisted.body_html == ''
    assert persisted.distinguished is True


def _make_language(code, name):
    """A committed `Language` row with a known id."""
    language = Language(code=code, name=name)
    db.session.add(language)
    db.session.commit()
    return language


def test_a_language_dict_is_applied(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    spanish = _make_language('es', 'Spanish')
    document = _reply_doc(content='hello',
                          language={'identifier': 'es', 'name': 'Spanish'})

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == spanish.id


def test_an_unseeded_language_is_created_and_applied(app, db_session, redis_lock_only_double):
    """The new Language row must be flushed before its id is read: with autoflush off it would be None, and the
    reply would have no language.
    """
    community, post, replier = _seed_scenario()
    assert Language.query.filter_by(code='xh').first() is None
    document = _reply_doc(content='hello',
                          language={'identifier': 'xh', 'name': 'Xhosa'})

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    created = Language.query.filter_by(code='xh').one()
    persisted = PostReply.query.filter_by(ap_id=f'https://{PEER}/comment/1').one()
    assert persisted.language_id == created.id


def test_a_non_dict_language_is_ignored_in_favour_of_content_map(app, db_session, redis_lock_only_double):
    """`language` is a plain string here, so `contentMap` decides."""
    community, post, replier = _seed_scenario()
    _make_language('es', 'Spanish')
    german = _make_language('de', 'German')
    document = _reply_doc(content='hello', language='not-a-dict',
                          contentMap={'de': 'hallo'})

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == german.id


def test_a_non_dict_content_map_is_ignored_in_favour_of_site_language_id(app, db_session, redis_lock_only_double):
    """Neither names a language, so the site's is used. Spanish is there to show that it is not just any row."""
    community, post, replier = _seed_scenario()
    _make_language('es', 'Spanish')
    english = _make_language('en', 'English')
    document = _reply_doc(content='hello', contentMap='not-a-dict')

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == english.id


def test_content_map_supplies_the_language_when_language_is_absent(app, db_session, redis_lock_only_double):
    """A language named by `contentMap` is only looked up, never created, so its row must exist."""
    community, post, replier = _seed_scenario()
    italian = _make_language('it', 'Italian')
    document = _reply_doc(content='hello', contentMap={'it': 'ciao'})

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == italian.id


def test_an_empty_content_map_falls_to_site_language_id(app, db_session, redis_lock_only_double):
    """An empty map names no language, and must not lose the reply to an exception."""
    community, post, replier = _seed_scenario()
    _make_language('es', 'Spanish')
    english = _make_language('en', 'English')
    document = _reply_doc(content='hello', contentMap={})

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == english.id


def test_a_content_map_naming_an_unknown_language_leaves_the_reply_unlanguaged(app, db_session,
                                                                              redis_lock_only_double):
    """A `contentMap` language is only looked up, so one we do not know gives None. It is not replaced by the
    site's language: we do know the text is in another one.
    """
    community, post, replier = _seed_scenario()
    _make_language('en', 'English')
    _make_language('it', 'Italian')
    document = _reply_doc(content='hello', contentMap={'zz': 'unknown'})

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    persisted = PostReply.query.filter_by(ap_id=f'https://{PEER}/comment/1').one()
    assert persisted.language_id is None


def test_a_language_dict_wins_over_a_present_content_map(app, db_session, redis_lock_only_double):
    """No text in `contentMap` is the `content`, so the map does not say what language that is in."""
    community, post, replier = _seed_scenario()
    french = _make_language('fr', 'French')
    _make_language('de', 'German')
    document = _reply_doc(content='hello',
                          language={'identifier': 'fr', 'name': 'French'},
                          contentMap={'de': 'hallo'})

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == french.id


def test_neither_language_nor_content_map_falls_to_site_language_id(app, db_session, redis_lock_only_double):
    """There is no request here, so the site's language is the 'en' row. Spanish is a decoy."""
    community, post, replier = _seed_scenario()
    _make_language('es', 'Spanish')
    english = _make_language('en', 'English')
    document = _reply_doc(content='hello')

    reply = _create(community, post, replier, document=document)

    assert reply.language_id == english.id


def test_a_reply_from_a_blocked_instance_is_refused(app, db_session, redis_lock_only_double, ap_log):
    """The check for a blocked replier covers their instance too. `new_reply` does not check instance blocks,
    so nothing else would refuse this one.
    """
    community, post, replier = _seed_scenario()
    make_instance_block(post.author, replier.instance)

    result = _create(community, post, replier)

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Post author blocked replier'


def test_a_reply_to_a_comment_whose_author_has_blocked_the_replier_is_refused(app, db_session, redis_lock_only_double,
                                                                              ap_log):
    """The parent comment's author is neither the post's author nor the replier, so no other check would refuse
    the reply.
    """
    community, post, replier = _seed_scenario()
    parent_author = make_user(replier.instance, 'parent_author')
    parent = _seed_chain_comment(post, parent_author, 'parent')
    make_user_block(parent.author, replier)

    result = _create(community, post, replier, in_reply_to=parent.ap_id)

    assert result is None
    assert PostReply.query.filter(PostReply.id != parent.id).count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Parent comment author blocked replier'


def test_a_reply_to_a_comment_whose_author_has_blocked_the_repliers_instance_is_refused(app, db_session,
                                                                                        redis_lock_only_double, ap_log):
    """As above, for a block of the replier's instance."""
    community, post, replier = _seed_scenario()
    parent_author = make_user(replier.instance, 'parent_author')
    parent = _seed_chain_comment(post, parent_author, 'parent')
    make_instance_block(parent.author, replier.instance)

    result = _create(community, post, replier, in_reply_to=parent.ap_id)

    assert result is None
    assert PostReply.query.filter(PostReply.id != parent.id).count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Parent comment author blocked replier'


def test_a_reply_to_a_locked_comment_is_refused(app, db_session, redis_lock_only_double, ap_log):
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    parent.replies_enabled = False
    db.session.commit()

    result = _create(community, post, replier, in_reply_to=parent.ap_id)

    assert result is None
    assert PostReply.query.filter(PostReply.id != parent.id).count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Parent comment is locked'


def test_a_create_carrying_replies_enabled_false_stores_it(app, db_session, redis_lock_only_double):
    """A peer must be able to lock a comment when it is created, as it can in an Update."""
    community, post, replier = _seed_scenario()

    reply = _create(community, post, replier, document=_reply_doc(content='hello', repliesEnabled=False))

    assert reply.replies_enabled is False


def test_a_create_without_replies_enabled_keeps_the_default(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()

    reply = _create(community, post, replier)

    assert reply.replies_enabled is True


def test_the_tail_exception_handler_pins_a_postreply_new_validation_error(app, db_session, redis_lock_only_double,
                                                                          ap_log):
    """A `PostReplyValidationError` is how `new_reply` refuses a reply: it is logged with its message, and None
    is returned.
    """
    community, post, replier = _seed_scenario()
    post.comments_enabled = False
    db.session.commit()

    result = _create(community, post, replier)

    assert result is None
    assert PostReply.query.count() == 0
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Comments are disabled on this post'


def test_a_database_error_in_the_tail_is_rolled_back_logged_and_raised(app, db_session, redis_lock_only_double,
                                                                       ap_log, monkeypatch):
    """A real failure is not a refusal: the session is rolled back, or the log row would go into the aborted
    transaction, and the error is raised again.
    """
    community, post, replier = _seed_scenario()

    def broken_new(*args, **kwargs):
        db.session.execute(text('SELECT * FROM no_such_table'))

    monkeypatch.setattr('app.shared.new_content.new_reply', broken_new)

    with pytest.raises(ProgrammingError):
        _create(community, post, replier)

    log = ActivityPubLog.query.one()
    assert 'no_such_table' in log.exception_message


def test_a_single_attachment_dict_is_appended(app, db_session, redis_lock_only_double):
    """A lone attachment is an object, not a list, and must not be iterated as one."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment={'url': 'https://cdn.example/a.png'})

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'hello\n\n![](https://cdn.example/a.png)'


def test_an_attachment_list_is_appended_in_order(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment=[{'url': 'https://cdn.example/1.png'},
                                      {'url': 'https://cdn.example/2.png'}])

    reply = _create(community, post, replier, document=document)

    assert reply.body == ('hello\n\n![](https://cdn.example/1.png)'
                          '\n\n![](https://cdn.example/2.png)')


def test_attachment_url_wins_over_href(app, db_session, redis_lock_only_double):
    """The two urls differ, so the test can tell which one was used."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment=[{'href': 'https://cdn.example/href.png',
                                      'url': 'https://cdn.example/url.png'}])

    reply = _create(community, post, replier, document=document)

    assert 'url.png' in reply.body
    assert 'href.png' not in reply.body


def test_attachment_href_is_used_when_there_is_no_url(app, db_session, redis_lock_only_double):
    """The test above has both keys, so it cannot show that `href` is read."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment=[{'href': 'https://cdn.example/href.png'}])

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'hello\n\n![](https://cdn.example/href.png)'


def test_an_attachment_with_neither_href_nor_url_contributes_nothing(app, db_session, redis_lock_only_double):
    """No url must not leave an empty `![]()` behind."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment=[{'mediaType': 'image/png'}])

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'hello'


def test_attachment_name_supplies_alt_text(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment=[{'url': 'https://cdn.example/a.png',
                                      'name': 'alt words'}])

    reply = _create(community, post, replier, document=document)

    assert reply.body == 'hello\n\n![alt words](https://cdn.example/a.png)'


def test_an_empty_attachment_list_does_not_regenerate_the_html(app, db_session, redis_lock_only_double):
    """The html must stay what the content gave, not be made again from the text."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='<p>hello</p>', attachment=[])

    reply = _create(community, post, replier, document=document)

    assert reply.body_html == '<p>hello</p>'


def test_a_non_empty_attachment_list_regenerates_body_html(app, db_session, redis_lock_only_double):
    """The other attachment tests read only `body`; the image must be in the html too."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          attachment=[{'url': 'https://cdn.example/a.png',
                                      'name': 'alt words'}])

    reply = _create(community, post, replier, document=document)

    assert '<img' in reply.body_html
    assert 'https://cdn.example/a.png' in reply.body_html


def _seed_local_recipient(name='localuser'):
    """A local user a Mention can name. The lookup needs a null `ap_id` and a profile
    id, which `make_user(local=True)` leaves null.
    """
    recipient = make_user(None, name, local=True)
    recipient.ap_profile_id = f'https://test.piefed.local/u/{name}'
    db.session.commit()
    return recipient


def _mention(name='localuser'):
    return {'type': 'Mention', 'href': f'https://test.piefed.local/u/{name}'}


def _use_a_non_microblog_instance(replier):
    """Makes the replier's server a Lemmy. The factory's default is 'mastodon', for which four rules drop some
    Mentions (see the suppression tests below); without them, only the check under test can decide.
    """
    replier.instance.software = 'lemmy'
    db.session.commit()


def test_a_mention_of_a_local_user_produces_a_notification(app, db_session, redis_lock_only_double):
    """The second tag has no `type`, which must not raise: an exception here would lose the reply."""
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    notification = Notification.query.filter_by(user_id=recipient.id).one()
    assert notification.notif_type == NOTIF_MENTION
    assert notification.subtype == 'comment_mention'
    assert notification.author_id == replier.id
    refreshed = db.session.get(User, recipient.id)
    assert refreshed.unread_notifications == 1


def test_a_lone_mention_notifies(app, db_session, redis_lock_only_double):
    """A single Mention is the ordinary "@user, thanks" reply."""
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    _seed_local_recipient('localuser')
    document = _reply_doc(content='hello', tag=[_mention('localuser')])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 1


def test_the_same_mention_twice_notifies_once(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    document = _reply_doc(content='hello', tag=[_mention('localuser'), _mention('localuser')])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.filter_by(user_id=recipient.id).count() == 1
    assert db.session.get(User, recipient.id).unread_notifications == 1


def test_a_mention_of_a_remote_user_produces_no_notification(app, db_session, redis_lock_only_double):
    """No local user can have a profile id on another host, so nobody would be notified even without the host
    check; the next test is the one that shows the check works.
    """
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          tag=[{'type': 'Mention', 'href': f'https://{PEER}/u/someone'},
                              {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_local_only_domains_href_produces_no_notification(app, db_session, redis_lock_only_double):
    """The href is on a local-only domain (an onion one), which does not federate. A local user has exactly that
    profile id, so only the domain check stops the notification.
    """
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    recipient.ap_profile_id = f'{register_local_only_onion()}/u/localuser'
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[{'type': 'Mention',
                               'href': recipient.ap_profile_id},
                              {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_mention_with_no_href_produces_no_notification(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          tag=[{'type': 'Mention'}, {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_non_string_href_produces_no_notification(app, db_session, redis_lock_only_double):
    """A peer can send any JSON type as `href`; a number must not raise."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          tag=[{'type': 'Mention', 'href': 12345}, {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_non_mention_tag_type_is_not_treated_as_a_mention(app, db_session, redis_lock_only_double):
    """The href names a local user, so only the tag's type stops the notification."""
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    _seed_local_recipient('localuser')
    document = _reply_doc(content='hello',
                          tag=[{'type': 'Hashtag',
                               'href': 'https://test.piefed.local/u/localuser'},
                              {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_non_list_tag_is_not_scanned_for_mentions(app, db_session, redis_lock_only_double):
    """A lone tag object is not a list. Iterating it would give its keys, raise, and lose the reply."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          tag={'type': 'Mention',
                              'href': 'https://test.piefed.local/u/localuser'})

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_the_self_mention_exclusion_produces_no_notification(app, db_session, redis_lock_only_double):
    """The author of what is replied to already gets a notification of the reply. Here that is the post's
    author, made local, since the check is only reached for a local Mention. The replier's server must not be
    a microblog one: there another rule drops this Mention too.
    """
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    parent_author = _seed_local_recipient('postauthor')
    post.author = parent_author
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('postauthor'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_delivered_mention_notification_carries_the_expected_fields(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    notification = Notification.query.one()
    assert notification.user_id == recipient.id
    assert notification.notif_type == NOTIF_MENTION
    assert notification.subtype == 'comment_mention'
    assert notification.url == f"{app.config['SERVER_URL']}/comment/{reply.id}"


def test_a_mention_notification_names_an_ap_id_less_author_by_user_name(app, db_session,
                                                                       redis_lock_only_double):
    """A local account has no `ap_id`, so its user name is used."""
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    replier.ap_id = None
    db.session.commit()
    recipient = _seed_local_recipient('localuser')
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    notification = Notification.query.filter_by(user_id=recipient.id,
                                                subtype='comment_mention').one()
    assert notification.targets['author_user_name'] == replier.user_name
    assert replier.user_name == 'replier'


def test_the_unread_counter_increments_rather_than_resets(app, db_session, redis_lock_only_double):
    """Starts at 3, as 0 could not tell an increment from setting it to 1."""
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    recipient.unread_notifications = 3
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    refreshed = db.session.get(User, recipient.id)
    assert refreshed.unread_notifications == 4


def test_a_recipient_that_does_not_resolve_produces_no_notification(app, db_session, redis_lock_only_double):
    """The href is on our domain, but no user has it."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello',
                          tag=[_mention('nobody'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0


def test_a_recipient_blocked_by_the_sender_gets_no_notification(app, db_session, redis_lock_only_double):
    """The mentioned user has blocked the replier. The other way round would not count."""
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    make_user_block(recipient, replier)
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert Notification.query.count() == 0
    refreshed = db.session.get(User, recipient.id)
    assert refreshed.unread_notifications == 0


def test_the_recipient_language_wrapper_is_reached(app, db_session, redis_lock_only_double, monkeypatch):
    """Both functions are doubled: what matters is that the title is written in the recipient's language, not
    the replier's.
    """
    community, post, replier = _seed_scenario()
    _use_a_non_microblog_instance(replier)
    recipient = _seed_local_recipient('localuser')
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    language_calls = []

    def fake_get_recipient_language(user_id):
        language_calls.append(user_id)
        return 'ca'

    entered_locales = []

    @contextlib.contextmanager
    def fake_force_locale(locale):
        entered_locales.append(locale)
        yield

    monkeypatch.setattr('app.activitypub.util.get_recipient_language', fake_get_recipient_language)
    monkeypatch.setattr('app.activitypub.util.force_locale', fake_force_locale)

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    assert language_calls == [recipient.id]
    assert entered_locales == ['ca']
    notification = Notification.query.one()
    assert notification.subtype == 'comment_mention'


def test_a_flair_on_a_user_with_none_creates_a_user_flair_row(app, db_session, redis_lock_only_double):
    """The flair is stored without its surrounding spaces."""
    community, post, replier = _seed_scenario()
    document = _reply_doc(content='hello', flair='  gold  ')

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    flair = UserFlair.query.filter_by(user_id=replier.id, community_id=community.id).one()
    assert flair.flair == 'gold'


def test_a_flair_on_a_user_with_an_existing_flair_updates_it(app, db_session, redis_lock_only_double):
    """Stripped here as well, and no second row is added."""
    community, post, replier = _seed_scenario()
    existing = UserFlair(user_id=replier.id, community_id=community.id, flair='bronze')
    db.session.add(existing)
    db.session.commit()
    document = _reply_doc(content='hello', flair='  gold  ')

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    rows = UserFlair.query.filter_by(user_id=replier.id, community_id=community.id).all()
    assert len(rows) == 1
    assert rows[0].flair == 'gold'


@pytest.mark.parametrize('seeded', [False, True])
def test_a_refused_reply_does_not_change_the_repliers_flair(app, db_session, redis_lock_only_double, seeded):
    """A peer must not be able to change a user's flair with a reply that was never accepted, so it is applied
    only once the reply exists.
    """
    from unittest.mock import patch
    from app.models import PostReplyValidationError
    community, post, replier = _seed_scenario()
    if seeded:
        db.session.add(UserFlair(user_id=replier.id, community_id=community.id, flair='bronze'))
        db.session.commit()
    document = _reply_doc(content='hello', flair='gold')

    with patch('app.shared.new_content.new_reply', side_effect=PostReplyValidationError('refused')):
        reply = _create(community, post, replier, document=document)

    assert reply is None
    rows = UserFlair.query.filter_by(user_id=replier.id, community_id=community.id).all()
    assert [row.flair for row in rows] == (['bronze'] if seeded else [])


@pytest.mark.parametrize('flair', [123, True, ['gold'], {'name': 'gold'}])
@pytest.mark.parametrize('seeded', [False, True])
def test_a_non_string_flair_is_skipped(app, db_session, redis_lock_only_double, flair, seeded):
    """A flair that is not text is skipped, and the reply is still created."""
    community, post, replier = _seed_scenario()
    if seeded:
        db.session.add(UserFlair(user_id=replier.id, community_id=community.id, flair='bronze'))
        db.session.commit()
    document = _reply_doc(content='hello', flair=flair)

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    rows = UserFlair.query.filter_by(user_id=replier.id, community_id=community.id).all()
    assert [row.flair for row in rows] == (['bronze'] if seeded else [])


def test_an_absent_flair_key_leaves_an_existing_flair_unchanged(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    existing = UserFlair(user_id=replier.id, community_id=community.id, flair='bronze')
    db.session.add(existing)
    db.session.commit()
    document = _reply_doc(content='hello')

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    rows = UserFlair.query.filter_by(user_id=replier.id, community_id=community.id).all()
    assert len(rows) == 1
    assert rows[0].flair == 'bronze'


def test_a_falsy_flair_value_leaves_an_existing_flair_unchanged(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    existing = UserFlair(user_id=replier.id, community_id=community.id, flair='bronze')
    db.session.add(existing)
    db.session.commit()
    document = _reply_doc(content='hello', flair='')

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    rows = UserFlair.query.filter_by(user_id=replier.id, community_id=community.id).all()
    assert len(rows) == 1
    assert rows[0].flair == 'bronze'


# The replies below come from microblog servers, whose replies repeat every Mention of the thread. A Mention is
# dropped there when the recipient (1) wrote the post, (2) was mentioned in the post already, (3) was mentioned
# in a comment further up, or (4) wrote a comment further up.
#
# Rules 3 and 4 read the reply's ancestors from its `path`. A reply to the post itself has none, so most tests
# reply to a comment made by `_seed_chain_comment`.


def _seed_chain_comment(post, author, slug, parent=None):
    """A comment in the post's thread, with the columns `new_reply` sets: `make_post_reply` leaves `path` null,
    and a reply to it would then have no ancestors. The `ap_id` contains 'comment' because
    `find_reply_parent` looks for that.
    """
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://{PEER}/comment/{slug}'
    reply.parent_id = parent.id if parent is not None else None
    reply.path = [0, reply.id] if parent is None else list(parent.path) + [reply.id]
    reply.depth = len(reply.path) - 2
    reply.root_id = reply.path[1]
    db.session.commit()
    return reply


def test_a_microblog_mention_no_rule_suppresses_is_delivered(app, db_session, redis_lock_only_double):
    """The four tests below assert that nothing is delivered, so this one shows that the same setup does deliver
    when no rule applies.
    """
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    assert replier.instance.software == 'mastodon'
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    assert reply.path == [0, parent.id, reply.id]
    notification = Notification.query.filter_by(user_id=recipient.id).one()
    assert notification.notif_type == NOTIF_MENTION
    assert notification.subtype == 'comment_mention'
    assert notification.targets['comment_id'] == reply.id


def test_a_microblog_mention_of_the_post_author_is_suppressed(app, db_session, redis_lock_only_double):
    """Rule 1. The reply is to a comment by somebody else: the author of what is replied to is left out earlier,
    by another check.
    """
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    post.user_id = recipient.id
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    assert reply.path == [0, parent.id, reply.id]
    assert Notification.query.filter_by(user_id=recipient.id).count() == 0


def test_a_microblog_mention_mirroring_a_post_mention_is_suppressed(app, db_session, redis_lock_only_double):
    """Rule 2: the recipient already has a notification of a Mention in this post."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    existing = Notification(user_id=recipient.id, author_id=replier.id,
                            title='You have been mentioned in a post',
                            url=f'/post/{post.id}',
                            notif_type=NOTIF_MENTION, subtype='post_mention',
                            targets={'gen': '0', 'post_id': post.id})
    db.session.add(existing)
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    rows = Notification.query.filter_by(user_id=recipient.id).all()
    assert len(rows) == 1
    assert rows[0].subtype == 'post_mention'
    assert rows[0].targets['post_id'] == post.id


def test_a_microblog_mention_mirroring_a_comment_mention_is_suppressed(app, db_session, redis_lock_only_double):
    """Rule 3: the recipient already has a notification of a Mention in a comment this one descends from."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    existing = Notification(user_id=recipient.id, author_id=replier.id,
                            title=f'You have been mentioned in comment {parent.id}',
                            url=f'/comment/{parent.id}',
                            notif_type=NOTIF_MENTION, subtype='comment_mention',
                            targets={'gen': '0', 'post_id': post.id,
                                     'comment_id': parent.id})
    db.session.add(existing)
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    assert reply.path == [0, parent.id, reply.id]
    rows = Notification.query.filter_by(user_id=recipient.id).all()
    assert len(rows) == 1
    assert rows[0].targets['comment_id'] == parent.id


def test_a_microblog_mention_of_an_earlier_commenter_in_the_chain_is_suppressed(app, db_session, redis_lock_only_double):
    """Rule 4. The recipient wrote the first comment and not the one replied to, whose author is left out
    earlier by another check.
    """
    community, post, replier = _seed_scenario()
    recipient = _seed_local_recipient('localuser')
    root = _seed_chain_comment(post, recipient, 'root')
    parent = _seed_chain_comment(post, post.author, 'parent', parent=root)
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    assert reply.path == [0, root.id, parent.id, reply.id]
    assert root.user_id == recipient.id
    assert Notification.query.filter_by(user_id=recipient.id).count() == 0


def test_the_mbin_arm_of_the_gate_reaches_the_rules(app, db_session, redis_lock_only_double):
    """Mbin is not in `MICROBLOG_APPS` but follows the same rules. Rule 1 stands for all four."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    post.user_id = recipient.id
    replier.instance.software = 'mbin'
    db.session.commit()
    assert 'mbin' not in MICROBLOG_APPS
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    assert reply.path == [0, parent.id, reply.id]
    assert Notification.query.filter_by(user_id=recipient.id).count() == 0


def test_a_non_microblog_mention_of_the_post_author_is_delivered(app, db_session, redis_lock_only_double):
    """The test of rule 1 with only the server's software changed."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    post.user_id = recipient.id
    _use_a_non_microblog_instance(replier)
    assert replier.instance.software != 'mbin'
    assert replier.instance.software not in MICROBLOG_APPS
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    notification = Notification.query.filter_by(user_id=recipient.id).one()
    assert notification.subtype == 'comment_mention'
    assert notification.targets['comment_id'] == reply.id


def test_a_post_mention_naming_another_post_does_not_suppress(app, db_session, redis_lock_only_double):
    """Rule 2 counts neither a Mention in another post nor one of another user in this post."""
    community, post, replier = _seed_scenario()
    other_post = make_post(community, post.author, ap_id=f'https://{PEER}/post/2')
    parent = _seed_chain_comment(post, post.author, 'parent')
    recipient = _seed_local_recipient('localuser')
    bystander = _seed_local_recipient('bystander')
    unrelated = Notification(user_id=recipient.id, author_id=replier.id,
                             title='You have been mentioned in a post',
                             url=f'/post/{other_post.id}',
                             notif_type=NOTIF_MENTION, subtype='post_mention',
                             targets={'gen': '0', 'post_id': other_post.id})
    someone_elses = Notification(user_id=bystander.id, author_id=replier.id,
                                 title='You have been mentioned in a post',
                                 url=f'/post/{post.id}',
                                 notif_type=NOTIF_MENTION, subtype='post_mention',
                                 targets={'gen': '0', 'post_id': post.id})
    db.session.add(unrelated)
    db.session.add(someone_elses)
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    delivered = Notification.query.filter_by(user_id=recipient.id,
                                             subtype='comment_mention').one()
    assert delivered.targets['comment_id'] == reply.id


def test_a_comment_mention_outside_the_chain_does_not_suppress(app, db_session, redis_lock_only_double):
    """Rule 3 counts neither a Mention in a comment outside this branch of the thread nor one of another user
    inside it.
    """
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    sibling = _seed_chain_comment(post, post.author, 'sibling')
    recipient = _seed_local_recipient('localuser')
    bystander = _seed_local_recipient('bystander')
    unrelated = Notification(user_id=recipient.id, author_id=replier.id,
                             title=f'You have been mentioned in comment {sibling.id}',
                             url=f'/comment/{sibling.id}',
                             notif_type=NOTIF_MENTION, subtype='comment_mention',
                             targets={'gen': '0', 'post_id': post.id,
                                      'comment_id': sibling.id})
    someone_elses = Notification(user_id=bystander.id, author_id=replier.id,
                                 title=f'You have been mentioned in comment {parent.id}',
                                 url=f'/comment/{parent.id}',
                                 notif_type=NOTIF_MENTION, subtype='comment_mention',
                                 targets={'gen': '0', 'post_id': post.id,
                                          'comment_id': parent.id})
    db.session.add(unrelated)
    db.session.add(someone_elses)
    db.session.commit()
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document,
                    in_reply_to=parent.ap_id)

    assert reply is not None
    assert reply.path == [0, parent.id, reply.id]
    assert sibling.path == [0, sibling.id]
    delivered = Notification.query.filter_by(user_id=recipient.id,
                                             subtype='comment_mention').all()
    assert sorted(n.targets['comment_id'] for n in delivered) == sorted([sibling.id, reply.id])


def test_a_top_level_microblog_mention_skips_the_ancestor_lookup(app, db_session, redis_lock_only_double):
    """A reply to the post itself has no ancestors. Rule 4 must then skip its query, as `IN ()` is an SQL error,
    and the notification would be lost.
    """
    community, post, replier = _seed_scenario()
    recipient = _seed_local_recipient('localuser')
    assert replier.instance.software == 'mastodon'
    document = _reply_doc(content='hello',
                          tag=[_mention('localuser'), {'name': 'decoy'}])

    reply = _create(community, post, replier, document=document)

    assert reply is not None
    persisted = PostReply.query.filter_by(ap_id=f'https://{PEER}/comment/1').one()
    assert persisted.path == [0, persisted.id]
    notification = Notification.query.filter_by(user_id=recipient.id,
                                                subtype='comment_mention').one()
    assert notification.targets['comment_id'] == persisted.id


# `notify_about_post_reply` is called directly from here on. First, a reply to the post itself, which notifies
# the post's subscribers.


def _seed_post_subscriber(post, name='subscriber'):
    """A local user subscribed to `post`."""
    subscriber = make_user(None, name, local=True)
    make_notification_subscription(subscriber, post.id, NOTIF_POST)
    return subscriber


def test_a_post_subscriber_is_notified_of_a_top_level_reply(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    subscriber = _seed_post_subscriber(post)
    reply_now = make_post_reply(post, replier, body='a top level reply')

    notify_about_post_reply(None, reply_now)

    notification = Notification.query.filter_by(user_id=subscriber.id).one()
    assert notification.notif_type == NOTIF_POST
    assert notification.subtype == 'top_level_comment_on_followed_post'
    assert notification.url == f'/post/{post.id}/comment/{reply_now.id}#comment_{reply_now.id}'
    assert notification.targets == {
        'gen': '0',
        'post_id': post.id,
        'post_title': post.title,
        'community_id': community.id,
        'community_name': community.name,
        'author_id': replier.id,
        'author_user_name': replier.ap_id,
        'comment_id': reply_now.id,
        'comment_body': reply_now.body,
    }


def test_a_community_with_an_ap_id_is_named_by_it_in_a_top_level_notification(app, db_session,
                                                                             redis_lock_only_double):
    """`make_community` leaves `ap_id` null, so the other tests only see the name."""
    community, post, replier = _seed_scenario()
    community.ap_id = f'microblogs@{PEER}'
    db.session.commit()
    subscriber = _seed_post_subscriber(post)
    reply_now = make_post_reply(post, replier, body='a top level reply')

    notify_about_post_reply(None, reply_now)

    notification = Notification.query.filter_by(user_id=subscriber.id).one()
    assert notification.targets['community_name'] == f'microblogs@{PEER}'
    assert community.name != f'microblogs@{PEER}'


def test_a_top_level_notification_names_an_ap_id_less_author_by_user_name(app, db_session,
                                                                         redis_lock_only_double):
    """A local account has no `ap_id`, so its user name is used."""
    community, post, replier = _seed_scenario()
    replier.ap_id = None
    db.session.commit()
    subscriber = _seed_post_subscriber(post)
    reply_now = make_post_reply(post, replier, body='a top level reply')

    notify_about_post_reply(None, reply_now)

    notification = Notification.query.filter_by(user_id=subscriber.id).one()
    assert notification.targets['author_user_name'] == replier.user_name
    assert replier.user_name == 'replier'


def test_the_replier_is_not_notified_of_their_own_top_level_reply(app, db_session, redis_lock_only_double):
    """Somebody may subscribe to a post and then comment on it."""
    community, post, replier = _seed_scenario()
    make_notification_subscription(replier, post.id, NOTIF_POST)
    reply_now = make_post_reply(post, replier, body='a top level reply')

    notify_about_post_reply(None, reply_now)

    assert Notification.query.filter_by(user_id=replier.id).count() == 0


def test_the_subscriber_unread_count_is_incremented_not_reassigned(app, db_session, redis_lock_only_double):
    """Starts at 5, so only an increment gives 6; a recount would give 1."""
    community, post, replier = _seed_scenario()
    subscriber = _seed_post_subscriber(post)
    subscriber.unread_notifications = 5
    db.session.commit()
    reply_now = make_post_reply(post, replier, body='a top level reply')

    notify_about_post_reply(None, reply_now)

    assert subscriber.unread_notifications == 6


def test_no_subscribers_creates_no_notification_for_the_reply(app, db_session, redis_lock_only_double):
    """An unrelated notification exists first, so the table is not just empty."""
    community, post, replier = _seed_scenario()
    bystander = make_user(None, 'bystander', local=True)
    baseline = Notification(user_id=bystander.id, author_id=replier.id,
                            title='an unrelated notification', url='/unrelated',
                            notif_type=NOTIF_POST, subtype='top_level_comment_on_followed_post',
                            targets={'gen': '0'})
    db.session.add(baseline)
    db.session.commit()
    before = Notification.query.count()
    assert before == 1
    reply_now = make_post_reply(post, replier, body='a top level reply')

    notify_about_post_reply(None, reply_now)

    assert Notification.query.count() == before


# A reply to a comment, which notifies the comment's subscribers. It also marks the replier's own notifications
# of that comment as read, and recounts the replier's unread total.


def test_the_parents_notification_is_marked_read_for_the_new_replys_author(app, db_session, redis_lock_only_double):
    """Somebody who answers a comment has read it."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    author = make_user(None, 'author', local=True)
    reply_now = _seed_chain_comment(post, author, 'child', parent=parent)
    notif = Notification(user_id=author.id, author_id=replier.id,
                         title='a notification about the parent comment',
                         url=f'/comment/{parent.id}',
                         notif_type=NOTIF_REPLY, subtype='new_reply_on_followed_comment',
                         targets={'gen': '0', 'comment_id': parent.id})
    db.session.add(notif)
    db.session.commit()

    notify_about_post_reply(parent, reply_now)

    assert db.session.get(Notification, notif.id).read is True


def test_a_notification_about_a_different_comment_is_left_unread(app, db_session, redis_lock_only_double):
    """Only notifications of the comment answered are marked."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    other = _seed_chain_comment(post, post.author, 'other')
    author = make_user(None, 'author', local=True)
    reply_now = _seed_chain_comment(post, author, 'child', parent=parent)
    notif = Notification(user_id=author.id, author_id=replier.id,
                         title='a notification about a different comment',
                         url=f'/comment/{other.id}',
                         notif_type=NOTIF_REPLY, subtype='new_reply_on_followed_comment',
                         targets={'gen': '0', 'comment_id': other.id})
    db.session.add(notif)
    db.session.commit()

    notify_about_post_reply(parent, reply_now)

    assert db.session.get(Notification, notif.id).read is False


def test_a_matching_notification_for_a_different_user_is_left_unread(app, db_session, redis_lock_only_double):
    """Only the replier's own notifications are marked."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    author = make_user(None, 'author', local=True)
    bystander = make_user(None, 'bystander', local=True)
    reply_now = _seed_chain_comment(post, author, 'child', parent=parent)
    notif = Notification(user_id=bystander.id, author_id=replier.id,
                         title='a notification about the parent for someone else',
                         url=f'/comment/{parent.id}',
                         notif_type=NOTIF_REPLY, subtype='new_reply_on_followed_comment',
                         targets={'gen': '0', 'comment_id': parent.id})
    db.session.add(notif)
    db.session.commit()

    notify_about_post_reply(parent, reply_now)

    assert db.session.get(Notification, notif.id).read is False


def test_the_authors_unread_total_is_recounted_not_incremented(app, db_session, redis_lock_only_double):
    """The counter starts at a wrong 9, with one unread notification: an increment would give 10. That one is
    about another comment, so it is not marked as read here.
    """
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    other = _seed_chain_comment(post, post.author, 'other')
    author = make_user(None, 'author', local=True)
    reply_now = _seed_chain_comment(post, author, 'child', parent=parent)
    unrelated = Notification(user_id=author.id, author_id=replier.id,
                             title='an unrelated unread notification',
                             url=f'/comment/{other.id}',
                             notif_type=NOTIF_REPLY, subtype='new_reply_on_followed_comment',
                             targets={'gen': '0', 'comment_id': other.id})
    db.session.add(unrelated)
    db.session.commit()
    author.unread_notifications = 9
    db.session.commit()

    notify_about_post_reply(parent, reply_now)

    assert author.unread_notifications == Notification.query.filter_by(
        user_id=author.id, read=False).count()
    assert author.unread_notifications != 10
    assert author.unread_notifications == 1


def test_a_parent_subscriber_is_notified_of_a_reply(app, db_session, redis_lock_only_double):
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    subscriber = make_user(None, 'subscriber', local=True)
    make_notification_subscription(subscriber, parent.id, NOTIF_REPLY)
    reply_now = _seed_chain_comment(post, replier, 'child', parent=parent)

    notify_about_post_reply(parent, reply_now)

    notification = Notification.query.filter_by(user_id=subscriber.id).one()
    assert notification.notif_type == NOTIF_REPLY
    assert notification.subtype == 'new_reply_on_followed_comment'
    assert notification.url == f'/post/{post.id}/comment/{reply_now.parent_id}#comment_{reply_now.id}'
    assert notification.targets == {
        'gen': '0',
        'post_id': parent.post.id,
        'parent_comment_id': reply_now.parent_id,
        'parent_reply_body': parent.body,
        'comment_id': reply_now.id,
        'comment_body': reply_now.body,
        'author_id': reply_now.user_id,
        'author_user_name': replier.ap_id,
    }


def test_a_reply_notification_names_an_ap_id_less_author_by_user_name(app, db_session,
                                                                     redis_lock_only_double):
    """As for a reply to the post itself; this is a separate piece of code."""
    community, post, replier = _seed_scenario()
    replier.ap_id = None
    db.session.commit()
    parent = _seed_chain_comment(post, post.author, 'parent')
    subscriber = make_user(None, 'subscriber', local=True)
    make_notification_subscription(subscriber, parent.id, NOTIF_REPLY)
    reply_now = _seed_chain_comment(post, replier, 'child', parent=parent)

    notify_about_post_reply(parent, reply_now)

    notification = Notification.query.filter_by(user_id=subscriber.id).one()
    assert notification.targets['author_user_name'] == replier.user_name
    assert replier.user_name == 'replier'


def test_the_replier_is_not_notified_of_their_own_reply_to_a_comment(app, db_session, redis_lock_only_double):
    """Somebody may subscribe to a comment and then answer it."""
    community, post, replier = _seed_scenario()
    parent = _seed_chain_comment(post, post.author, 'parent')
    make_notification_subscription(replier, parent.id, NOTIF_REPLY)
    reply_now = _seed_chain_comment(post, replier, 'child', parent=parent)

    notify_about_post_reply(parent, reply_now)

    assert Notification.query.filter_by(user_id=replier.id).count() == 0
