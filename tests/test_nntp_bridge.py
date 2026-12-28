"""The PieFed side of the NNTP bridge (app/nntp/server.py): communities as newsgroups, posts and replies as articles,
the per-reader group list, NEWNEWS, and posting articles and follow-ups through the API.

The protocol layer (app/nntp/nntpserver.py) is tested in test_nntpserver.py; these tests call the PieFed server's
methods, and a few drive a real connection handler over a socket pair, the way a newsreader's session reaches it.
The `article` helper shapes a posted article as a newsreader writes it (RFC 5536 headers, blank line, body).
"""
import datetime
import socket
from types import SimpleNamespace

import pytest

from app import db
from app.models import CommunityBan, File, InstanceBlock, Post, PostReply
from app.nntp import server as nntp
from app.nntp.nntpserver import NNTPArticleNotFound, NNTPAuthenticationError, NNTPPostError
from app.nntp.server import (CommunityArticleIndex, IndexArticleDict, PieFedNNTPConnectionHandler, PieFedNNTPGroup,
                             PieFedNNTPServer, _community_group_name, _ensure_utc, _make_message_id,
                             _parse_message_id, _post_body_text, _reply_to_info, _sanitize_group_name,
                             _user_addr)
from tests.factories import make_community, make_community_member, make_instance, make_post, make_post_reply, make_user

SERVER = 'test.piefed.local'
PASSWORD = 'a-good-password'
GROUP = 'local.piefed.test.tech'   # tech.test.piefed.local, reversed as newsgroup names are

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture(autouse=True)
def _signed_out():
    """Each NNTP connection keeps its reader and group in thread-locals; a test starts and ends without either."""
    for name in ('user_id', 'community_id', 'peer'):
        nntp._tl.__dict__.pop(name, None)
    yield
    for name in ('user_id', 'community_id', 'peer'):
        nntp._tl.__dict__.pop(name, None)


@pytest.fixture
def bridge(app, db_session):
    """A server over one group with three articles: a post, a reply by the reader, and a reply to that. The reader has a
    password.
    """
    instance = make_instance(SERVER, software='piefed')
    make_user(instance, 'founder', local=True)
    reader = make_user(instance, 'reader', local=True, with_keys=True)   # a local poster needs its keys
    reader.set_password(PASSWORD)
    author = make_user(instance, 'author', local=True)
    tech = make_community('tech')
    tech.created_at = datetime.datetime(2026, 1, 1)
    db.session.commit()
    make_community_member(reader, tech)
    first = make_post(tech, author, None, title='First post')
    first.body = 'Hello newsgroup'
    first.posted_at = datetime.datetime(2026, 12, 1, 10, 0)
    reply = make_post_reply(first, reader, body='A reply')
    reply.posted_at = datetime.datetime(2026, 12, 1, 11, 0)
    nested = make_post_reply(first, author, body='A nested reply')
    nested.parent_id = reply.id
    nested.posted_at = datetime.datetime(2026, 12, 1, 12, 0)
    db.session.commit()
    server = PieFedNNTPServer(app, ('127.0.0.1', 0), PieFedNNTPConnectionHandler)
    yield SimpleNamespace(app=app, server=server, reader=reader, author=author, tech=tech, first=first, reply=reply,
                          nested=nested, instance=instance)
    server.server_close()


def sign_in(bridge):
    """The bearer token of the reader."""
    return bridge.server.auth_user('reader', PASSWORD)


def article(newsgroups, subject, body, references=None):
    """The lines of an article as a newsreader sends it."""
    headers = [f'From: reader <reader@{SERVER}>', f'Newsgroups: {newsgroups}', f'Subject: {subject}',
               'Message-ID: <draft.1@newsreader.example>', 'User-Agent: ExampleReader/1.0']
    if references:
        headers.append(f'References: {references}')
    return '\n'.join(headers) + '\n\n' + body


def test_group_names_are_reversed_and_sanitised():
    assert _sanitize_group_name('Tech News.Lemmy.World') == 'world.lemmy.tech_news'
    assert _community_group_name(None) == 'PieFed.unknown'
    assert _community_group_name(SimpleNamespace(name='tech', ap_domain=None)) == 'local.tech'


@pytest.mark.parametrize('message_id, parsed', [('<post-12@a.example>', ('post', 12)), ('reply-3@a.example', ('reply', 3))])
def test_message_ids_parse(message_id, parsed):
    assert _parse_message_id(message_id) == parsed
    assert _make_message_id(*parsed, 'a.example') == f'<{parsed[0]}-{parsed[1]}@a.example>'


@pytest.mark.parametrize('message_id', ['<user-1@a.example>', '<post-x@a.example>', 'garbage'])
def test_other_message_ids_are_refused(message_id):
    with pytest.raises(ValueError):
        _parse_message_id(message_id)


def test_dates_are_utc():
    aware = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
    assert _ensure_utc(aware) is aware
    assert _ensure_utc(datetime.datetime(2026, 1, 1)).tzinfo == datetime.timezone.utc
    assert _ensure_utc(None).tzinfo == datetime.timezone.utc


def test_from_addresses():
    assert _user_addr(None, 'a.example') == 'anonymous@a.example'
    assert _user_addr(SimpleNamespace(user_name='bob', ap_domain=None), 'a.example') == 'bob@a.example'
    assert _user_addr(SimpleNamespace(user_name='bob', ap_domain='peer.example'), 'a.example') == 'bob@peer.example'


@pytest.mark.parametrize('url, image, body, text', [
    ('https://news.example/a', None, 'words', 'https://news.example/a\n\nwords'),
    ('https://img.example/a.png', 'https://img.example/a.png', None, 'https://img.example/a.png'),
    ('https://news.example/a', 'https://img.example/b.png', '', 'https://news.example/a\n\nImage - https://img.example/b.png'),
    (None, None, None, ''),
])
def test_a_posts_body_text(url, image, body, text):
    post = SimpleNamespace(url=url, type=3 if image else 1, image=SimpleNamespace(source_url=image) if image else None,
                           body=body)
    assert _post_body_text(post) == text


def test_a_reply_whose_post_is_not_loaded_has_no_subject():
    """An orphaned reply row (its post gone) is still an article, subject-less, threaded under the post's id."""
    reply = SimpleNamespace(id=9, body=None, community=None, posted_at=None, created_at=None, parent_id=None,
                            post_id=5, post=None, author=None)

    info = _reply_to_info(reply, 'a.example', 1)

    assert (info.subject, info.references, info.from_, info.bytes) == \
        ('(no subject)', '<post-5@a.example>', 'anonymous@a.example', 0)
    assert info.headers['Newsgroups'] == 'PieFed.unknown'


def test_a_group_reports_its_numbers():
    empty = PieFedNNTPGroup(1, 'tech.a.example', '', datetime.datetime(2026, 1, 1), 0)
    assert (empty.name, empty.short_description, empty.number, empty.low, empty.high) == \
        ('example.a.tech', 'tech.a.example', 0, 0, 0)
    assert empty.created.tzinfo == datetime.timezone.utc
    assert empty.articles == {} and empty.posting_permitted is True
    full = PieFedNNTPGroup(1, 'tech.a.example', 'Tech', datetime.datetime(2026, 1, 1), 3)
    assert (full.short_description, full.low, full.high) == ('Tech', 1, 3)


def test_the_group_list_counts_undeleted_posts_and_replies_of_public_unbanned_communities(bridge):
    gone = make_post(bridge.tech, bridge.author, None, title='deleted')
    gone.deleted = True
    banned, private = make_community('banned'), make_community('hidden')
    banned.banned = True
    private.private = True
    bridge.tech.created_at = None   # a group still needs a creation date
    db.session.commit()

    groups = bridge.server.groups

    assert list(groups) == [GROUP]
    assert groups[GROUP].number == 3 and groups[GROUP]._community_id == bridge.tech.id
    assert groups[GROUP].created.tzinfo == datetime.timezone.utc
    assert bridge.server.groups is groups   # cached for an anonymous reader


@pytest.mark.usefixtures('nsfw_shown')
def test_a_readers_group_list_leaves_out_what_they_chose_not_to_see(bridge):
    nsfw, nsfl, low, banned_from, filtered = (make_community(name) for name in
                                              ('nsfwstuff', 'nsflstuff', 'lowstuff', 'banfrom', 'keywordy'))
    nsfw.nsfw, nsfl.nsfl, low.low_quality = True, True, True
    remote_instance = make_instance('peer.example')
    remote = make_community('remotestuff', host='peer.example')
    remote.instance_id = remote_instance.id
    reader = bridge.reader
    reader.hide_nsfw = reader.hide_nsfl = 1
    reader.hide_low_quality = True
    reader.community_keyword_filter = 'keyword'
    db.session.add(CommunityBan(user_id=reader.id, community_id=banned_from.id))
    db.session.add(InstanceBlock(user_id=reader.id, instance_id=remote_instance.id))
    db.session.commit()
    everything = set(bridge.server.groups)
    sign_in(bridge)

    mine = bridge.server.groups

    assert len(everything) == 7
    assert set(mine) == {GROUP}
    assert bridge.server.groups is mine   # cached per reader


def test_a_reader_without_filters_sees_every_group(bridge):
    make_community('other')
    sign_in(bridge)

    assert set(bridge.server.groups) == {GROUP, 'local.piefed.test.other'}


def test_a_reader_whose_account_is_gone_gets_the_full_list(bridge):
    nntp._tl.user_id = 999999

    assert set(bridge.server.groups) == {GROUP}


def test_refresh_drops_caches_older_than_their_lifetime(bridge, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(nntp.time, 'monotonic', lambda: clock[0])
    sign_in(bridge)
    bridge.server.groups
    nntp._tl.__dict__.pop('user_id')
    bridge.server.groups

    clock[0] += nntp.GROUPS_CACHE_TTL
    bridge.server.refresh()
    assert bridge.server._groups_cache is not None and bridge.reader.id in bridge.server._user_groups_cache

    clock[0] += 1
    bridge.server.refresh()
    assert bridge.server._groups_cache is None and bridge.server._user_groups_cache == {}


def test_the_index_numbers_a_communitys_articles_by_date(bridge):
    index = CommunityArticleIndex(bridge.tech.id, bridge.app, SERVER)

    assert (index.low, index.high, index.count) == (1, 3, 3)
    post, reply, nested = (index.get_info(n) for n in (1, 2, 3))
    assert post.subject == 'First post' and post.message_id == f'<post-{bridge.first.id}@{SERVER}>'
    assert post.headers['Newsgroups'] == GROUP and post.headers['X-Url'] == f'https://{SERVER}/post/{bridge.first.id}'
    assert reply.subject == 'Re: First post' and reply.references == post.message_id
    assert nested.references == reply.message_id
    assert index.get_info(1) is post   # cached
    assert index.get_info_by_message_id(reply.message_id) is reply


def test_the_index_refuses_what_it_does_not_hold(bridge):
    index = CommunityArticleIndex(bridge.tech.id, bridge.app, SERVER)

    for missing in (lambda: index.get_info(4), lambda: index.get_info_by_message_id('nonsense'),
                    lambda: index.get_info_by_message_id(f'<post-999999@{SERVER}>')):
        with pytest.raises(NNTPArticleNotFound):
            missing()


@pytest.mark.parametrize('which', ['first', 'reply'])
def test_an_article_deleted_after_indexing_is_not_found(bridge, which):
    index = CommunityArticleIndex(bridge.tech.id, bridge.app, SERVER)
    number = 1 if which == 'first' else 2
    assert index.high == 3
    getattr(bridge, which).deleted = True
    db.session.commit()

    with pytest.raises(NNTPArticleNotFound):
        index.get_info(number)


def test_an_empty_community_has_no_articles(bridge):
    index = CommunityArticleIndex(make_community('empty').id, bridge.app, SERVER)

    assert (index.low, index.high) == (0, 0)


def test_the_index_is_rebuilt_only_after_its_lifetime(bridge, monkeypatch):
    clock = [5000.0]
    monkeypatch.setattr(nntp.time, 'monotonic', lambda: clock[0])
    index = CommunityArticleIndex(bridge.tech.id, bridge.app, SERVER)
    assert index.count == 3
    make_post(bridge.tech, bridge.author, None, title='later')

    clock[0] += nntp.COMMUNITY_INDEX_TTL - 1
    assert index.count == 3
    clock[0] += 1
    assert index.count == 4


def test_article_lookups_without_a_selected_group(bridge):
    articles = bridge.server.articles

    with pytest.raises(NNTPArticleNotFound):
        articles[1]
    assert articles[f'<post-{bridge.first.id}@{SERVER}>'].number == bridge.first.id   # numbered by id outside a group
    assert articles[f'<reply-{bridge.reply.id}@{SERVER}>'].subject == 'Re: First post'
    for missing in ('nonsense', f'<post-999999@{SERVER}>', f'<reply-999999@{SERVER}>'):
        with pytest.raises(NNTPArticleNotFound):
            articles[missing]
    with pytest.raises(NotImplementedError):
        articles.values()


def test_article_lookups_in_a_selected_group_fall_back_to_the_whole_site(bridge):
    elsewhere = make_post(make_community('other'), bridge.author, None, title='Elsewhere')
    nntp._tl.community_id = bridge.tech.id

    articles = bridge.server.articles

    assert articles[2].subject == 'Re: First post'
    assert articles[f'<post-{elsewhere.id}@{SERVER}>'].subject == 'Elsewhere'
    assert isinstance(articles, IndexArticleDict)


def test_article_returns_the_body_of_a_post_and_of_a_reply(bridge):
    nntp._tl.community_id = bridge.tech.id

    post = bridge.server.article(1)
    reply = bridge.server.article(f'<reply-{bridge.reply.id}@{SERVER}>')

    assert post.body == 'Hello newsgroup' and post.info.subject == 'First post'
    assert reply.body == 'A reply'


def test_an_image_post_is_a_multipart_article(bridge, monkeypatch):
    image = File(source_url='https://img.example/cat.png')
    db.session.add(image)
    db.session.commit()
    bridge.first.type, bridge.first.image_id = 3, image.id
    db.session.commit()
    monkeypatch.setattr(nntp, 'get_request', lambda url, **kwargs: (_ for _ in ()).throw(ConnectionError('down')))

    result = bridge.server.article(f'<post-{bridge.first.id}@{SERVER}>')

    assert result.info.headers['MIME-Version'] == '1.0'
    assert result.info.headers['Content-Type'].startswith('multipart/mixed; boundary=')
    assert 'Hello newsgroup' in result.body and result.body.endswith('--')


@pytest.mark.parametrize('message_id', ['nonsense', '<post-999999@test.piefed.local>',
                                        '<reply-999999@test.piefed.local>'])
def test_a_body_for_a_missing_article_is_not_found(bridge, message_id):
    with pytest.raises(NNTPArticleNotFound):
        bridge.server._fetch_body_and_headers(message_id)


def test_newnews_lists_the_articles_since_a_date(bridge):
    make_community('other')
    since = datetime.datetime(2026, 12, 1, 10, 30, tzinfo=datetime.timezone.utc)

    found = [info.message_id for info in bridge.server.newnews('*', since)]
    named = [info.message_id for info in bridge.server.newnews(GROUP, since)]
    none = list(bridge.server.newnews('no.such.group', since))

    assert found == named == [f'<reply-{bridge.reply.id}@{SERVER}>', f'<reply-{bridge.nested.id}@{SERVER}>']
    assert none == []


def test_newnews_skips_an_article_the_reader_may_not_have(bridge):
    bridge.reply.local_only = True
    db.session.commit()
    since = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)

    found = [info.message_id for info in bridge.server.newnews('*', since)]

    assert f'<reply-{bridge.reply.id}@{SERVER}>' not in found and len(found) == 2


def test_a_new_article_becomes_a_post_in_the_named_community(bridge):
    token = sign_in(bridge)
    index = bridge.server._get_index(bridge.tech.id)

    bridge.server.post(token, article(f'{GROUP},other.group', 'From the newsreader', 'Posted over NNTP.\n'))

    post = Post.query.filter_by(title='From the newsreader').one()
    assert post.community_id == bridge.tech.id and post.user_id == bridge.reader.id
    assert post.body == 'Posted over NNTP.'
    assert bridge.server._community_indices.get(bridge.tech.id) is not index


def test_an_article_without_a_subject_is_posted_as_no_subject(bridge):
    token = sign_in(bridge)

    bridge.server.post(token, f'Newsgroups: {GROUP}\n\nbody only')

    assert Post.query.filter_by(title='(no subject)').count() == 1


def test_a_follow_up_to_a_post_becomes_a_top_level_reply(bridge):
    token = sign_in(bridge)

    bridge.server.post(token, article('stale.cached.name', 'Re: First post', 'Agreed.',
                                      references=f'<post-{bridge.first.id}@{SERVER}>'))

    reply = PostReply.query.filter_by(body='Agreed.').one()
    assert reply.post_id == bridge.first.id and reply.parent_id is None


def test_a_follow_up_to_a_reply_is_threaded_under_the_last_reference(bridge):
    token = sign_in(bridge)
    references = f'<post-{bridge.first.id}@{SERVER}> <reply-{bridge.reply.id}@{SERVER}>'

    bridge.server.post(token, article(GROUP, 'Re: First post', 'Me too.', references=references))

    reply = PostReply.query.filter_by(body='Me too.').one()
    assert reply.post_id == bridge.first.id and reply.parent_id == bridge.reply.id


@pytest.mark.parametrize('lines, error', [
    (article('no.such.group', 'Hi', 'x'), 'Unknown newsgroup: no.such.group'),
    (article(GROUP, 'Re: x', 'x', references='<foo@newsreader.example>'), 'Cannot parse References'),
    (article(GROUP, 'Re: x', 'x', references=f'<post-999999@{SERVER}>'), 'Parent post 999999 not found'),
    (article(GROUP, 'Re: x', 'x', references=f'<reply-999999@{SERVER}>'), 'Parent reply 999999 not found'),
])
def test_an_article_that_cannot_be_placed_is_refused(bridge, lines, error):
    token = sign_in(bridge)

    with pytest.raises(NNTPPostError, match=error):
        bridge.server.post(token, lines)

    assert Post.query.count() == 1 and PostReply.query.count() == 2


@pytest.mark.parametrize('kind', ['post', 'reply'])
def test_an_article_the_api_refuses_is_refused_with_its_reason(bridge, kind):
    """The group is listed but the API refuses: a community only its moderators post in, or a reader banned from
    the community replying. The API's reason comes back as the 441 text."""
    token = sign_in(bridge)
    if kind == 'post':
        bridge.tech.restricted_to_mods = True
        lines, reason = article(GROUP, 'Hi', 'x'), 'not permitted to make posts'
    else:
        db.session.add(CommunityBan(user_id=bridge.reader.id, community_id=bridge.tech.id))
        lines, reason = article(GROUP, 'Re: x', 'x', references=f'<post-{bridge.first.id}@{SERVER}>'), \
            'not permitted to comment'
    db.session.commit()

    with pytest.raises(NNTPPostError, match=reason):
        bridge.server.post(token, lines)

    assert Post.query.count() == 1 and PostReply.query.count() == 2


def test_an_article_of_headers_alone_is_posted_with_an_empty_body(bridge):
    """No blank line: everything is headers, and a line without a colon (a stray continuation) is skipped."""
    token = sign_in(bridge)

    bridge.server.post(token, f'Newsgroups: {GROUP}\nSubject: Title only\n  folded remainder')

    post = Post.query.filter_by(title='Title only').one()
    assert not post.body


@pytest.mark.parametrize('state, reason', [('banned', 'Account is banned'), ('unverified', 'Account is not verified')])
def test_a_banned_or_unverified_account_gets_no_token(bridge, state, reason):
    if state == 'banned':
        bridge.reader.banned = True
    else:
        bridge.reader.verified = False
    db.session.commit()

    with pytest.raises(NNTPAuthenticationError, match=reason):
        sign_in(bridge)
    assert getattr(nntp._tl, 'user_id', None) is None


def test_an_image_post_whose_image_has_no_url_is_sent_without_an_attachment(bridge, monkeypatch):
    image = File()
    db.session.add(image)
    db.session.commit()
    bridge.first.type, bridge.first.image_id = 3, image.id
    db.session.commit()
    monkeypatch.setattr(nntp, 'get_request', lambda url, **kwargs: pytest.fail('nothing to fetch'))

    result = bridge.server.article(f'<post-{bridge.first.id}@{SERVER}>')

    assert result.body.count('Content-Type:') == 1   # the text part alone
    assert 'Content-Transfer-Encoding: base64' not in result.body and 'Hello newsgroup' in result.body


def session(bridge, *commands):
    """Run a whole newsreader session through PieFedNNTPConnectionHandler over a socket pair, in this thread."""
    client, served = socket.socketpair()
    try:
        client.sendall(''.join(f'{command}\r\n' for command in commands).encode())
        client.shutdown(socket.SHUT_WR)
        PieFedNNTPConnectionHandler(served, ('192.0.2.7', 50000), bridge.server)
        served.close()
        chunks = []
        while chunk := client.recv(65536):
            chunks.append(chunk)
        return b''.join(chunks).decode().split('\r\n')
    finally:
        client.close()


def test_a_session_selects_a_group_and_reads_its_first_article(bridge):
    replies = session(bridge, 'AUTHINFO USER reader', f'AUTHINFO PASS {PASSWORD}', f'GROUP {GROUP}', 'ARTICLE 1',
                      'GROUP no.such.group', 'QUIT')

    assert nntp._tl.peer == '192.0.2.7'
    assert f'211 3 1 3 {GROUP}' in replies
    assert 'Hello newsgroup' in replies
    assert '411 No such newsgroup' in replies
    assert nntp._tl.community_id is None   # the failed GROUP cleared the selection


def test_selecting_a_group_records_its_community_for_the_connection(bridge):
    session(bridge, 'AUTHINFO USER reader', f'AUTHINFO PASS {PASSWORD}', f'GROUP {GROUP}', 'QUIT')

    assert nntp._tl.community_id == bridge.tech.id
