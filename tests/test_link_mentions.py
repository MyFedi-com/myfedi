"""A federated body links the users it Mentions (app/activitypub/serializers/microblog.py link_mentions).

PieFed links an `@name@host` handle only when showing it on its own pages (the person_links template filter), so the
HTML it federated carried every Mention as plain text: Mastodon showed `@bob@mastodon.test` unlinked, though the
Mention tag delivered it. Each outgoing body now links the handles of the users it carries Mention tags for, to the
same href, in Mastodon's h-card markup."""
from types import SimpleNamespace

import pytest

from app import db
from app.activitypub.serializers import microblog_note
from app.activitypub.serializers.microblog import link_mentions
from app.activitypub.util import comment_model_to_json, post_to_page
from app.models import Instance
from tests import test_shared_tasks_send_post as send_post_suite
from tests import test_shared_tasks_send_reply as send_reply_suite
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user
from tests.test_serializers_microblog import _local

BOB_URL = 'https://mastodon.example/users/bob'
BOB = SimpleNamespace(mention_tag=lambda: '@bob@mastodon.example', public_url=lambda: BOB_URL)
CAROL = SimpleNamespace(mention_tag=lambda: '@carol@peer.example', public_url=lambda: 'https://peer.example/u/carol')


def card(url, handle):
    return f'<span class="h-card"><a class="u-url mention" href="{url}">{handle}</a></span>'


def test_a_mentioned_handle_is_linked_to_its_mention_tags_href():
    assert link_mentions('<p>hello @bob@mastodon.example</p>', [BOB]) == \
        f'<p>hello {card(BOB_URL, "@bob@mastodon.example")}</p>'


def test_the_handle_keeps_the_spelling_typed():
    assert link_mentions('<p>hi @Bob@Mastodon.Example!</p>', [BOB]) == \
        f'<p>hi {card(BOB_URL, "@Bob@Mastodon.Example")}!</p>'


def test_every_mention_and_every_use_is_linked():
    html = '<p>@bob@mastodon.example and @carol@peer.example</p><p>again @bob@mastodon.example</p>'
    assert link_mentions(html, [BOB, CAROL]) == (
        f'<p>{card(BOB_URL, "@bob@mastodon.example")} and {card("https://peer.example/u/carol", "@carol@peer.example")}'
        f'</p><p>again {card(BOB_URL, "@bob@mastodon.example")}</p>')


def test_a_handle_nobody_is_mentioned_as_stays_text():
    """A local-only account federated_mentions dropped, or a handle that resolved to nobody: no tag, so no link."""
    assert link_mentions('<p>hello @ozzy@abc.onion and @bob@mastodon.example</p>', [BOB]) == \
        f'<p>hello @ozzy@abc.onion and {card(BOB_URL, "@bob@mastodon.example")}</p>'


@pytest.mark.parametrize('html', [
    '<p><a href="https://mastodon.example/@bob">@bob@mastodon.example</a></p>',
    '<p><code>@bob@mastodon.example</code></p>',
    '<pre>@bob@mastodon.example</pre>',
    '<p><img alt="@bob@mastodon.example" src="x.png"></p>',
    '<p>@bob@mastodon.example.evil</p>',
    '<p>mail bob@mastodon.example</p>',
    '<p>hi</p><!-- @bob@mastodon.example -->',
], ids=['already-a-link', 'code', 'pre', 'attribute', 'longer-host', 'no-leading-at', 'html-comment'])
def test_links_code_attributes_and_other_handles_are_left_alone(html):
    assert link_mentions(html, [BOB]) == html


@pytest.mark.parametrize('html, mentions', [
    ('', [BOB]),
    (None, [BOB]),
    ('<p>hello @bob@mastodon.example</p>', []),
    ('<p>hello   there</p>', [BOB]),
], ids=['empty', 'none', 'no-mentions', 'no-handle'])
def test_markup_with_nothing_to_link_comes_back_as_it_was(html, mentions):
    assert link_mentions(html, mentions) is html


# -- Every outgoing body: the pushed Page and comment, the microblog Note (pushed and fetched), the fetched Page and
# comment -----------------------------------------------------------------------------------------------------------

def _remote(instance, name='remoteuser'):
    return make_user(instance, name, local=False)


def _peer():
    return db.session.query(Instance).filter_by(domain='peer.example').one()


def test_a_pushed_page_links_its_mentions(db_session, http_mock):
    s = send_post_suite._seed(local_community=False, with_keys=True)
    route = send_post_suite._remote_inbox(s, http_mock)
    remote = _remote(_peer())
    s.post.body = 'hello @remoteuser@peer.example'
    s.post.body_html = '<p>hello @remoteuser@peer.example</p>'
    db.session.commit()

    send_post_suite._send(s.post)

    page = send_post_suite._sent_activity(route)['object']
    assert page['content'] == f'<p>hello {card(remote.public_url(), "@remoteuser@peer.example")}</p>'
    assert {'href': remote.public_url(), 'name': remote.mention_tag(), 'type': 'Mention'} in page['tag']


def test_a_pushed_comment_links_its_mentions_in_content_and_content_map(db_session, http_mock):
    s = send_reply_suite._seed(local_community=False, with_keys=True)
    route = send_reply_suite._remote_inbox(s, http_mock)
    remote = _remote(_peer())
    s.reply.body = 'hello @remoteuser@peer.example'
    s.reply.body_html = '<p>hello @remoteuser@peer.example</p>'
    db.session.commit()

    send_reply_suite._send(s)

    note = send_reply_suite._sent_activity(route)['object']
    expected = f'<p>hello {card(remote.public_url(), "@remoteuser@peer.example")}</p>'
    assert note['content'] == expected
    assert list(note['contentMap'].values()) == [expected]


def test_a_microblog_note_links_its_mentions(db_session):
    post = _local(body='hi @bob@mastodon.example', body_html='<p>hi @bob@mastodon.example</p>')
    bob = _remote(make_instance('mastodon.example'), 'bob')
    db.session.commit()

    note = microblog_note(post, [bob])

    assert note['content'] == f'<p>Hello there</p><p>hi {card(bob.public_url(), "@bob@mastodon.example")}</p>'   # after its title


def test_a_fetched_page_and_comment_link_their_stored_mentions(db_session):
    local = make_instance('test.piefed.local', software='piefed')
    alice = make_user(local, 'alice', local=True)
    post = make_post(make_community('c1'), alice, ap_id='https://test.piefed.local/post/1')
    remote = _remote(make_instance('peer.example', software='lemmy'))
    post.body, post.body_html = 'hi @remoteuser@peer.example', '<p>hi @remoteuser@peer.example</p>'
    reply = make_post_reply(post, alice, body='hi @remoteuser@peer.example')
    reply.body_html = '<p>hi @remoteuser@peer.example</p>'
    db.session.commit()
    expected = f'<p>hi {card(remote.public_url(), "@remoteuser@peer.example")}</p>'

    assert post_to_page(post)['content'] == expected
    assert comment_model_to_json(reply)['content'] == expected


def test_a_fetched_body_whose_handle_names_nobody_stored_stays_text(db_session):
    """Answering a fetch never fetches (stored_mentioned_users), so an unknown handle is not linked."""
    local = make_instance('test.piefed.local', software='piefed')
    alice = make_user(local, 'alice', local=True)   # before the community, whose user_id is 1
    post = make_post(make_community('c1'), alice, ap_id='https://test.piefed.local/post/1')
    post.body, post.body_html = 'hi @nobody@peer.example', '<p>hi @nobody@peer.example</p>'
    db.session.commit()

    assert post_to_page(post)['content'] == '<p>hi @nobody@peer.example</p>'
