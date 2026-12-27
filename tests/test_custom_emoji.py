"""Custom emoji from Mastodon and other microblog servers (spec 2026-12-10-mastodon-custom-emoji): Emoji tags are
learned under the author's instance, remote content is drawn with its own instance's emoji only, and the markup is
escaped and accessible."""
import contextlib

import pytest
from markupsafe import Markup

from app import cache, db
from app.activitypub import custom_emoji
from app.activitypub.custom_emoji import EMOJI_TAGS_MAX, emoji_tags, learn_emoji, remote_emoji
from app.activitypub.util import create_post_reply, update_post_from_activity, update_post_reply_from_activity
from app.activitypub.content_fields import language_variants_from
from app.models import Emoji, Post, BannedInstances, AllowedInstances
from app.utils import allowlist_html, emoji_url_filtered, forget_emoji, get_emoji_replacements, instance_emoji, \
    markdown_to_html, name_emoji, set_setting
from app.emoji_html import emoji_as_text, emoji_img, replace_emoji
from app.shared.new_content import new_post
from tests.factories import make_community, make_community_member, make_instance, make_post, make_site, make_user

PEER = 'toot.example'
OTHER = 'other.example'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
BLOB = 'https://toot.example/emoji/blobcat.png'


def tag(name=':blobcat:', url=BLOB, **extra):
    return {'type': 'Emoji', 'name': name, 'icon': {'type': 'Image', 'url': url}, **extra}


@pytest.fixture
def clean_cache(app):
    forget_emoji()
    cache.delete_memoized(custom_emoji.instance_banned)
    yield
    forget_emoji()


class _RedisLockOnlyDouble:
    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def world(app, db_session, clean_cache, monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())
    make_site()
    ours = make_instance('piefed.example')    # row 1: this site's
    assert ours.id == 1
    peer, other = make_instance(PEER), make_instance(OTHER)
    make_user(peer, 'community_owner')
    community = make_community(host=PEER)
    author = make_user(peer, 'mastodonian')
    make_community_member(author, community)
    parent = make_post(community, author, ap_id=f'https://{PEER}/post/1')
    db.session.commit()
    return community, author, parent, peer, other


# --- emoji_tags ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('obj', [None, 'x', {}, {'tag': 'x'}, {'tag': 3}])
def test_an_object_without_a_tag_list_has_no_emoji(obj):
    assert emoji_tags(obj) == {}


def test_a_single_tag_object_counts_as_a_list():
    assert emoji_tags({'tag': tag()}) == {':blobcat:': (':blobcat:', BLOB)}


@pytest.mark.parametrize('entry', [
    'a string', {'name': ':x:'}, {'type': 'Hashtag', 'name': '#x'}, {'type': 'Emoji', 'name': 5, 'icon': BLOB},
    tag(name=':no spaces:'), tag(name='::'), tag(name=':' + 'a' * 49 + ':'), tag(name=':bad!:'),
    tag(url='http://toot.example/plain.png'), tag(url='javascript:alert(1)'), tag(url='https://x.example/' + 'a' * 1024),
    tag(url='https://x.example/a"onerror="x'), tag(url="https://x.example/a'b"), tag(url='https://x.example/<b>'),
    tag(url='https://x.example/a b'), tag(url=None), {'type': 'Emoji', 'name': ':x:', 'icon': []},
    {'type': 'Emoji', 'name': ':x:', 'icon': {'url': {'href': 5}}}, {'type': 'Emoji', 'name': ':x:'},
])
def test_an_unusable_tag_is_skipped(entry):
    assert emoji_tags({'tag': [entry]}) == {}


@pytest.mark.parametrize('entry, expected', [
    (tag(name='blobcat'), (':blobcat:', BLOB)),                                       # Misskey sends no colons
    (tag(name=' :Blob_Cat+1: '), (':Blob_Cat+1:', BLOB)),
    ({'type': 'Emoji', 'name': ':blobcat:', 'icon': BLOB}, (':blobcat:', BLOB)),       # a bare URL
    ({'type': 'Emoji', 'name': ':blobcat:', 'icon': [{'url': BLOB}, {'url': 'https://x.example/2.png'}]},
     (':blobcat:', BLOB)),
    ({'type': 'Emoji', 'name': ':blobcat:', 'icon': {'url': {'type': 'Link', 'href': BLOB}}}, (':blobcat:', BLOB)),
    (tag(url='HTTPS://toot.example/x.png'), (':blobcat:', 'HTTPS://toot.example/x.png')),
    (tag(name=':' + 'a' * 48 + ':'), (':' + 'a' * 48 + ':', BLOB)),
])
def test_a_usable_tag_is_read(entry, expected):
    assert list(emoji_tags({'tag': [entry]}).values()) == [expected]


def test_the_first_of_two_spellings_wins_and_hashtags_are_ignored():
    tags = emoji_tags({'tag': [{'type': 'Hashtag', 'name': '#cats'}, tag(':BlobCat:'),
                               tag(':blobcat:', 'https://x.example/2.png')]})
    assert tags == {':blobcat:': (':BlobCat:', BLOB)}


def test_no_more_than_the_cap_is_read():
    tags = emoji_tags({'tag': [tag(f':e{n}:') for n in range(EMOJI_TAGS_MAX + 5)]})
    assert len(tags) == EMOJI_TAGS_MAX


# --- learning -----------------------------------------------------------------------------------------------------

def _rows(instance):
    return {(e.token, e.url) for e in Emoji.query.filter_by(instance_id=instance.id)}


def test_a_tag_is_stored_under_its_instance_and_returned(world):
    *_, peer, other = world
    assert learn_emoji({'tag': [tag()]}, peer.id) == {':blobcat:': BLOB}
    db.session.commit()
    assert _rows(peer) == {(':blobcat:', BLOB)}
    assert _rows(other) == set()


def test_a_changed_image_updates_the_row_and_forgets_the_cache(world):
    *_, peer, _ = world
    db.session.add(Emoji(instance_id=peer.id, token=':BlobCat:', url='https://toot.example/old.png'))
    db.session.commit()
    assert instance_emoji(peer.id) == {':blobcat:': 'https://toot.example/old.png'}
    learn_emoji({'tag': [tag(':blobcat:')]}, peer.id)         # matched in any case
    db.session.commit()
    assert _rows(peer) == {(':BlobCat:', BLOB)}
    assert instance_emoji(peer.id) == {':blobcat:': BLOB}


def test_an_unchanged_row_is_left_and_the_cache_kept(world, monkeypatch):
    *_, peer, _ = world
    db.session.add(Emoji(instance_id=peer.id, token=':blobcat:', url=BLOB))
    db.session.commit()
    forgotten = []
    monkeypatch.setattr(custom_emoji, 'forget_emoji', lambda: forgotten.append(1))
    assert learn_emoji({'tag': [tag()]}, peer.id) == {':blobcat:': BLOB}
    assert forgotten == []


def test_a_filtered_url_is_not_learned(world):
    *_, peer, _ = world
    set_setting('emoji_filter', 'toot.example/emoji')
    assert learn_emoji({'tag': [tag(), tag(':ok:', 'https://cdn.example/ok.png')]}, peer.id) == \
        {':ok:': 'https://cdn.example/ok.png'}
    db.session.commit()
    assert _rows(peer) == {(':ok:', 'https://cdn.example/ok.png')}


def test_a_full_instance_learns_nothing_new_but_still_updates(world, monkeypatch):
    *_, peer, _ = world
    monkeypatch.setattr(custom_emoji, 'EMOJI_PER_INSTANCE_MAX', 2)
    db.session.add(Emoji(instance_id=peer.id, token=':old:', url='https://toot.example/old.png'))
    db.session.commit()
    learned = learn_emoji({'tag': [tag(':old:', 'https://toot.example/old2.png'), tag(':a:'), tag(':b:')]}, peer.id)
    db.session.commit()
    assert learned == {':old:': 'https://toot.example/old2.png', ':a:': BLOB}
    assert _rows(peer) == {(':old:', 'https://toot.example/old2.png'), (':a:', BLOB)}


def test_nothing_is_learned_without_tags(world):
    *_, peer, _ = world
    assert learn_emoji({'tag': []}, peer.id) == {}


def test_nothing_is_learned_for_a_hosted_or_missing_instance(world):
    *_, peer, _ = world
    assert learn_emoji({'tag': [tag()]}, None) == {}
    assert learn_emoji({'tag': [tag()]}, 1) == {}
    assert learn_emoji({'tag': [tag()]}, peer.id + 1000) == {}
    assert Emoji.query.count() == 0


def test_nothing_is_learned_for_an_instance_without_a_domain(world):
    *_, peer, _ = world
    peer.domain = None
    db.session.commit()
    assert learn_emoji({'tag': [tag()]}, peer.id) == {}


def test_nothing_is_learned_for_a_banned_instance(world):
    *_, peer, _ = world
    db.session.add(BannedInstances(domain=PEER))
    db.session.commit()
    cache.delete_memoized(custom_emoji.instance_banned)
    assert remote_emoji({'tag': [tag()]}, peer.id) == {}
    assert Emoji.query.count() == 0


def test_under_an_allowlist_only_an_allowed_instance_is_learned(world):
    *_, peer, other = world
    set_setting('use_allowlist', True)
    db.session.add(AllowedInstances(domain=PEER))
    db.session.commit()
    assert learn_emoji({'tag': [tag()]}, peer.id) == {':blobcat:': BLOB}
    assert learn_emoji({'tag': [tag()]}, other.id) == {}


def test_remote_emoji_is_the_instances_overridden_by_the_objects_own(world):
    *_, peer, other = world
    db.session.add_all([Emoji(instance_id=peer.id, token=':known:', url='https://toot.example/known.png'),
                        Emoji(instance_id=peer.id, token=':blobcat:', url='https://toot.example/old.png'),
                        Emoji(instance_id=other.id, token=':elsewhere:', url='https://other.example/e.png'),
                        Emoji(instance_id=1, token=':ours:', url='https://cdn.example/ours.png')])
    db.session.commit()
    assert remote_emoji({'tag': [tag()]}, peer.id) == {':known:': 'https://toot.example/known.png',
                                                       ':blobcat:': BLOB}


def test_remote_emoji_for_our_own_content_is_nothing(world):
    assert remote_emoji({'tag': [tag()]}, 1) == {}


# --- rendering ----------------------------------------------------------------------------------------------------

def test_emoji_img_escapes_its_values():
    assert emoji_img(':a:', 'https://x.example/?a=1&b="2"') == (
        '<img class="custom-emoji" alt=":a:" title=":a:" src="https://x.example/?a=1&amp;b=&quot;2&quot;" '
        'referrerpolicy="no-referrer">')


def test_replace_emoji_skips_tags_and_keeps_the_written_case():
    html = '<p title=":blob:">:Blob: and :blob:</p>'
    out = replace_emoji(html, {':blob:': BLOB})
    assert out.startswith('<p title=":blob:">')
    assert 'alt=":Blob:"' in out and 'alt=":blob:"' in out


@pytest.mark.parametrize('text, emoji', [('', {':a:': BLOB}), (None, {':a:': BLOB}), ('<p>:a:</p>', {}),
                                         ('<p>:a:</p>', None)])
def test_replace_emoji_with_nothing_to_do_returns_the_text(text, emoji):
    assert replace_emoji(text, emoji) == text


def test_emoji_as_text_puts_back_the_shortcode():
    html = '<p>hi ' + emoji_img(':Blob:', BLOB) + ' <img class="custom-emoji" src="x"> <img src="y"></p>'
    assert emoji_as_text(html) == '<p>hi :Blob: <img class="custom-emoji" src="x"> <img src="y"></p>'
    assert emoji_as_text('') == ''
    assert emoji_as_text(None) is None


def test_allowlist_html_with_a_map_draws_only_that_map(world):
    *_, peer, _ = world
    db.session.add(Emoji(instance_id=1, token=':ours:', url='https://cdn.example/ours.png'))
    db.session.commit()
    html = allowlist_html('<p>:blobcat: :ours:</p>', emoji={':blobcat:': BLOB})
    assert 'src="https://toot.example/emoji/blobcat.png"' in html
    assert 'class="custom-emoji"' in html and 'alt=":blobcat:"' in html and 'title=":blobcat:"' in html
    assert 'referrerpolicy="no-referrer"' in html and 'loading="lazy"' in html
    assert ':ours:' in html and 'ours.png' not in html
    assert allowlist_html('<p>:ours:</p>', emoji={}) == '<p>:ours:</p>'


def test_allowlist_html_without_a_map_draws_every_known_one(world):
    db.session.add(Emoji(instance_id=1, token=':ours:', url='https://cdn.example/ours.png'))
    db.session.commit()
    assert 'ours.png' in allowlist_html('<p>:ours:</p>', test_env=False)


def test_a_referrerpolicy_other_than_no_referrer_is_dropped(world):
    html = allowlist_html('<p><img src="https://x.example/a.png" referrerpolicy="unsafe-url"></p>', emoji={})
    assert 'referrerpolicy' not in html


def test_markdown_to_html_passes_the_map_on(world):
    assert 'blobcat.png' in markdown_to_html('hello :blobcat:', emoji={':blobcat:': BLOB})
    assert 'blobcat.png' not in markdown_to_html('hello :blobcat:', emoji={})


def test_our_emoji_win_a_shared_token_and_rows_without_url_are_skipped(world):
    *_, peer, _ = world
    db.session.add_all([Emoji(instance_id=peer.id, token=':blob:', url='https://toot.example/b.png'),
                        Emoji(instance_id=1, token=':blob:', url='https://cdn.example/b.png'),
                        Emoji(instance_id=1, token=':nourl:', url=None)])
    db.session.commit()
    forget_emoji()
    assert get_emoji_replacements() == {':blob:': 'https://cdn.example/b.png'}


def test_instance_emoji_is_one_instances_and_honours_the_filter(world):
    *_, peer, other = world
    db.session.add_all([Emoji(instance_id=peer.id, token=':A:', url='https://toot.example/a.png'),
                        Emoji(instance_id=peer.id, token=':bad:', url='https://bad.example/b.png'),
                        Emoji(instance_id=peer.id, token=None, url='https://toot.example/n.png'),
                        Emoji(instance_id=other.id, token=':o:', url='https://other.example/o.png')])
    db.session.commit()
    set_setting('emoji_filter', 'bad.example')
    forget_emoji()
    assert instance_emoji(peer.id) == {':a:': 'https://toot.example/a.png'}


@pytest.mark.parametrize('filter_, url, expected', [
    ('', 'https://x.example/a.png', False),
    ('x.example', 'https://x.example/a.png', True),
    ('y.example', 'https://x.example/a.png', False),
    ('x%png', 'https://x.example/a.png', True),           # LIKE's %
    ('x_example', 'https://xyexample/a.png', True),       # LIKE's _
    ('a.b', 'https://aXb/', False),                       # a dot is a dot
])
def test_emoji_url_filtered_has_the_queries_like_semantics(app, db_session, filter_, url, expected):
    set_setting('emoji_filter', filter_)
    assert emoji_url_filtered(url) is expected


def test_name_emoji_draws_a_remote_persons_own_instances_emoji_only(world):
    _, author, _, peer, other = world
    author.title = '<b>Cat</b> :blobcat: :elsewhere:'
    db.session.add_all([Emoji(instance_id=peer.id, token=':blobcat:', url=BLOB),
                        Emoji(instance_id=other.id, token=':elsewhere:', url='https://other.example/e.png')])
    db.session.commit()
    out = name_emoji(author)
    assert isinstance(out, Markup)
    assert out.startswith('&lt;b&gt;Cat&lt;/b&gt; <img class="custom-emoji" alt=":blobcat:"')
    assert out.endswith(' :elsewhere:')


def test_name_emoji_only_escapes_a_local_or_instanceless_name(world):
    _, author, *_ = world
    local = make_user(None, 'localperson', local=True)
    local.title = '<i>me</i> :blobcat:'
    db.session.add(Emoji(instance_id=1, token=':blobcat:', url=BLOB))
    db.session.commit()
    assert name_emoji(local) == Markup('&lt;i&gt;me&lt;/i&gt; :blobcat:')
    author.instance_id, author.title = None, ':blobcat:'
    assert name_emoji(author) == Markup(':blobcat:')


# --- ingestion ----------------------------------------------------------------------------------------------------

def _create(obj):
    return {'id': obj['id'] + '/create', 'type': 'Create', 'to': [PUBLIC], 'object': obj}


def _note(n, **fields):
    obj = {'id': f'https://{PEER}/notes/{n}', 'type': 'Note', 'attributedTo': f'https://{PEER}/users/mastodonian',
           'to': [PUBLIC], 'cc': [], 'content': '<p>hello :blobcat: and :elsewhere:</p>',
           'published': '2026-01-01T00:00:00Z', 'tag': [tag()]}
    obj.update(fields)
    return obj


def _other_instances_elsewhere(other):
    db.session.add(Emoji(instance_id=other.id, token=':elsewhere:', url='https://other.example/e.png'))
    db.session.commit()


@pytest.mark.parametrize('fields', [{}, {'mediaType': 'text/html'}, {'content': 'hello :blobcat: and :elsewhere:'},
                                    {'mediaType': 'text/markdown', 'content': 'hello :blobcat: and :elsewhere:'},
                                    {'source': {'content': 'hello :blobcat: and :elsewhere:',
                                                'mediaType': 'text/markdown'}}])
def test_a_new_post_draws_and_learns_its_own_emoji(world, fields):
    community, author, _, peer, other = world
    _other_instances_elsewhere(other)
    post = new_post(author, community, _create(_note(2, **fields)))
    assert 'src="https://toot.example/emoji/blobcat.png"' in post.body_html
    assert ':elsewhere:' in post.body_html and 'other.example' not in post.body_html
    assert _rows(peer) == {(':blobcat:', BLOB)}


@pytest.mark.parametrize('fields', [{}, {'mediaType': 'text/markdown', 'content': 'hello :blobcat: and :elsewhere:'},
                                    {'source': {'content': 'hello :blobcat: and :elsewhere:',
                                                'mediaType': 'text/markdown'}}])
def test_a_new_comment_draws_its_own_emoji(world, fields):
    community, author, parent, peer, other = world
    _other_instances_elsewhere(other)
    reply = create_post_reply(store_ap_json=False, community=community, in_reply_to=parent.ap_id,
                              request_json=_create(_note(3, inReplyTo=parent.ap_id, **fields)), user=author)
    assert 'blobcat.png' in reply.body_html and 'other.example' not in reply.body_html


@pytest.mark.parametrize('fields', [{}, {'mediaType': 'text/html'}, {'mediaType': 'text/markdown', 'content': ':blobcat:'},
                                    {'source': {'content': ':blobcat:', 'mediaType': 'text/markdown'}}])
def test_edits_draw_their_own_emoji(world, fields):
    community, author, parent, peer, other = world
    reply = create_post_reply(store_ap_json=False, community=community, in_reply_to=parent.ap_id,
                              request_json=_create(_note(4, inReplyTo=parent.ap_id, tag=[])), user=author)
    assert 'blobcat.png' not in reply.body_html
    update = {'type': 'Update', 'id': f'https://{PEER}/u/4', 'object': _note(4, inReplyTo=parent.ap_id, **fields)}
    update_post_reply_from_activity(reply, update)
    assert 'blobcat.png' in reply.body_html
    update_post_from_activity(parent, {'type': 'Update', 'id': f'https://{PEER}/u/1',
                                       'object': _note(1, type='Page', name='a post', **fields)})
    assert 'blobcat.png' in parent.body_html


def test_a_language_variant_draws_only_the_objects_own_tags(world):
    *_, other = world
    _other_instances_elsewhere(other)
    obj = _note(5, contentMap={'en': '<p>hello :blobcat: and :elsewhere:</p>', 'fr': '<p>salut :blobcat: :elsewhere:</p>'})
    _, variants = language_variants_from(obj)
    assert 'blobcat.png' in variants['fr']['body_html'] and 'other.example' not in variants['fr']['body_html']


def test_a_language_variant_honours_the_emoji_filter(world):
    set_setting('emoji_filter', 'toot.example/emoji')
    obj = _note(6, contentMap={'en': '<p>hello :blobcat:</p>', 'fr': '<p>salut :blobcat:</p>'})
    _, variants = language_variants_from(obj)
    assert 'blobcat.png' not in variants['fr']['body_html'] and ':blobcat:' in variants['fr']['body_html']
