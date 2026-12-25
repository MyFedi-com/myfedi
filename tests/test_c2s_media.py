"""The C2S media step, stage 17 (spec docs/superpowers/specs/2026-12-21-c2s-media-design.md §5): an owner's reads name
pictures only as this server's copies, authors inline, our own videos and episodes with their files, and how many
notifications and conversations are unread."""
from datetime import timedelta
from itertools import count

import pytest

from app import db
from app.activitypub import reader_media
from app.constants import COMMUNITY_KIND_MICROBLOGS, NOTIF_FOLLOW, NOTIF_MENTION, NOTIF_REPLY, NOTIF_USER, POST_TYPE_GALLERY, POST_TYPE_IMAGE, \
    POST_TYPE_LINK, POST_TYPE_VIDEO
from app.models import ChatMessage, File, Notification, PostBoost, utcnow
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_conversation, make_follow, make_instance, \
    make_post, make_post_reply, make_user

_SERIAL = count(1)
AS = 'application/activity+json'
HERE = 'https://test.piefed.local'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'mdme', local=True, with_keys=True)
    other = make_user(None, 'mdother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'{HERE}/u/{person.user_name}'
        person.created = person.created.replace(year=2020)   # a new account may not message yet
    remote = make_instance('mdremote.example', software='mastodon')
    friend = make_user(remote, 'mdfriend')
    make_follow(me, friend)
    group = make_community('mdgroup')
    microblogs = make_community('mdmicroblogs', kind=COMMUNITY_KIND_MICROBLOGS)
    make_community_member(me, group)
    db.session.commit()
    token, _refresh = tokens.issue_token(registered, me, 'read:statuses read:notifications read:follows')
    return {'me': me, 'other': other, 'friend': friend, 'group': group, 'microblogs': microblogs, 'token': token, 'client': app.test_client()}


def _get(world, path) -> dict:
    response = world['client'].get(path, headers={'Accept': AS, 'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _file(**columns) -> File:
    file = File(**columns)
    db.session.add(file)
    db.session.commit()
    return file


def _ours(name='f.webp', **columns) -> File:
    return _file(file_path=f'app/static/media/posts/{name}', source_url=f'https://mdremote.example/{name}', **columns)


def _theirs(name='p.jpg', **columns) -> File:
    return _file(source_url=f'https://mdremote.example/{name}', **columns)


def _post(world, author=None, minutes_ago=1, community=None, **columns):
    author = author or world['friend']
    community = community or world['group']
    post = make_post(community, author, f"https://{author.ap_domain or 'test.piefed.local'}/p/md{next(_SERIAL)}",
                     title=f'item {next(_SERIAL)}', microblog=community.kind == COMMUNITY_KIND_MICROBLOGS)
    post.instance_id = author.instance_id
    post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def _listed(world, name='communities') -> list[dict]:
    return _get(world, f"/u/{world['me'].user_name}/timelines/{name}?page=true")['orderedItems']


def _only_object(world) -> dict:
    item, = _listed(world)
    return item['object']


def _url(path) -> str:
    return f'{HERE}/static/media/posts/{path}'


# ---------------------------------------------------------------------------------------------------------------- M2


def test_a_picture_only_another_server_holds_is_left_out(world):
    post = _post(world, type=POST_TYPE_IMAGE)
    post.image_id = _theirs(alt_text='a cat').id
    db.session.commit()
    document = _only_object(world)
    assert 'image' not in document and 'attachment' not in document


def test_a_picture_we_copied_is_named_as_our_copy_with_its_words_and_shape(world):
    post = _post(world, type=POST_TYPE_IMAGE)
    post.image_id = _ours(alt_text='a cat', width=800, height=600).id
    db.session.commit()
    document = _only_object(world)
    assert document['image'] == {'type': 'Image', 'url': _url('f.webp')}
    attachment, = document['attachment']
    assert attachment['url'] == _url('f.webp') and attachment['name'] == 'a cat'
    assert attachment['type'] == 'Image' and attachment['mediaType'] == 'image/webp'


def test_a_gallery_keeps_its_copied_pictures_in_order_and_its_link(world, monkeypatch):
    post = _post(world, type=POST_TYPE_GALLERY)
    pictures = [_ours('one.png', width=10, height=20), _theirs('two.jpg'), _ours('three.jpg')]
    monkeypatch.setattr(type(post), 'album_images', lambda self: pictures)
    attachments = _only_object(world)['attachment']
    assert [entry.get('url') or entry.get('href') for entry in attachments] == [
        _url('one.png'), _url('three.jpg'), post.public_url()]
    assert attachments[0]['width'] == 10 and attachments[0]['height'] == 20


def test_pictures_that_do_not_pair_with_the_files_are_all_dropped():
    attachments = [{'type': 'Document', 'mediaType': 'image/jpeg', 'url': 'https://elsewhere.example/a.jpg'},
                   {'type': 'Link', 'href': 'https://elsewhere.example/page'}]
    assert reader_media.reader_attachments(attachments, [], HERE) == [attachments[1]]


def test_a_picture_whose_address_has_no_extension_is_still_left_out(world, monkeypatch):
    post = _post(world, type=POST_TYPE_GALLERY)
    pictures = [_theirs('photo')]   # guessed application/octet-stream: still another server's picture
    monkeypatch.setattr(type(post), 'album_images', lambda self: pictures)
    assert _only_object(world)['attachment'] == [{'href': post.public_url(), 'type': 'Link'}]


def test_unpaired_our_own_file_is_named_on_the_owners_domain(world, monkeypatch):
    monkeypatch.setattr(reader_media, 'is_hosted_url', lambda url: url.startswith('https://sister.example/'))
    ours = {'type': 'Document', 'mediaType': 'audio/mpeg', 'url': 'https://sister.example/static/media/audio/e.mp3'}
    theirs = {'type': 'Document', 'mediaType': 'audio/mpeg', 'url': 'https://elsewhere.example/static/media/e.mp3'}
    assert reader_media.reader_attachments([ours, theirs], [], HERE) == [
        {**ours, 'url': f'{HERE}/static/media/audio/e.mp3'}]


def test_an_attachment_that_is_a_bare_address_is_left_out():
    link = {'type': 'Link', 'href': 'https://news.example/'}
    assert reader_media.reader_attachments(['https://elsewhere.example/spy.gif', link], [], HERE) == [link]


def test_an_attachments_own_pictures_are_ours_or_gone(world):
    cover = {'type': 'Image', 'url': 'https://elsewhere.example/cover.jpg'}
    entry = {'type': 'Document', 'mediaType': 'audio/mpeg', 'url': f'{HERE}/static/media/audio/e.mp3', 'icon': cover,
             'image': cover}
    link = {'type': 'Link', 'href': 'https://news.example/', 'preview': cover}
    ours = {'type': 'Image', 'url': _url('c.webp')}
    assert reader_media.reader_attachments([entry, link], [], HERE) == [
        {'type': 'Document', 'mediaType': 'audio/mpeg', 'url': f'{HERE}/static/media/audio/e.mp3'},
        {'type': 'Link', 'href': 'https://news.example/'}]
    kept = reader_media.reader_attachments([entry], [], HERE, ours)
    assert kept[0]['icon'] == ours and kept[0]['image'] == ours


def test_an_objects_icon_is_our_copy_of_its_picture_or_gone(world):
    post = _post(world, type=POST_TYPE_LINK, url='https://news.example/story')
    activity = {'object': {'icon': {'type': 'Image', 'url': 'https://elsewhere.example/i.png'},
                           'preview': {'type': 'Image', 'url': _url('t.webp')}}}
    reader_media.for_reader(activity, post, world['me'])
    assert 'icon' not in activity['object'] and activity['object']['preview'] == {'type': 'Image', 'url': _url('t.webp')}
    post.image_id = _ours('cover.png').id
    db.session.commit()
    activity = {'object': {'icon': {'type': 'Image', 'url': 'https://elsewhere.example/i.png'}}}
    reader_media.for_reader(activity, post, world['me'])
    assert activity['object']['icon'] == {'type': 'Image', 'url': _url('cover.png')}


def test_a_copy_without_a_picture_type_names_none(world):
    copy = _ours('clip.bin')
    attachment, = reader_media.reader_attachments([{'type': 'Image', 'mediaType': 'image/png', 'url': 'x'}], [copy],
                                                 HERE)
    assert attachment == {'type': 'Image', 'url': _url('clip.bin')}


def test_a_copy_in_our_media_storage_keeps_its_address(world):
    copy = _file(thumbnail_path='https://files.example/t.webp', thumbnail_written_by_us=True)
    assert reader_media.copy_url(copy, HERE) == 'https://files.example/t.webp'


def test_ours_on_a_sister_domain_is_named_on_the_owners(world, monkeypatch):
    monkeypatch.setattr(reader_media, 'is_hosted_url', lambda url: True)
    copy = _file(source_url='https://sister.example/static/media/posts/s.png')
    monkeypatch.setattr(File, 'stored_here', lambda self: True)
    assert reader_media.copy_url(copy, HERE) == f'{HERE}/static/media/posts/s.png'


def test_no_file_and_a_video_file_are_no_picture(world):
    assert reader_media.copy_url(None, HERE) is None and reader_media.reader_image(None, HERE) is None
    assert reader_media.copy_url(_ours('clip.mp4'), HERE) is None


def test_a_link_posts_link_is_unchanged(world):
    _post(world, type=POST_TYPE_LINK, url='https://news.example/story')
    assert _only_object(world)['attachment'] == [{'href': 'https://news.example/story', 'type': 'Link'}]


def test_a_message_names_only_our_copies(world):
    conversation = make_conversation(world['other'], world['me'])
    message = ChatMessage(sender_id=world['other'].id, recipient_id=world['me'].id, conversation_id=conversation.id,
                          body='look', body_html='<p>look</p>', read=False)
    db.session.add(message)
    db.session.flush()
    message.ap_id = f'{HERE}/private_message/{message.id}'
    message.files = [_ours('m1.png', alt_text='mine'), _theirs('m2.png')]
    db.session.commit()
    address = f"/u/{world['me'].user_name}/conversations/{conversation.id}?page=true"
    note = _get(world, address)['orderedItems'][0]['object']
    attachment, = note['attachment']
    assert attachment['url'] == _url('m1.png') and attachment['name'] == 'mine'


# ---------------------------------------------------------------------------------------------------------------- M3


def test_the_author_is_inline_with_only_our_copy_of_their_avatar(world):
    world['friend'].title = 'Friend Name'
    world['friend'].avatar = _ours('avatar.png')
    db.session.commit()
    _post(world)
    author = _only_object(world)['attributedTo']
    assert author == {'type': 'Person', 'id': world['friend'].public_url(), 'preferredUsername': 'mdfriend',
                      'name': 'Friend Name', 'icon': {'type': 'Image', 'url': _url('avatar.png')}}


def test_an_author_whose_avatar_only_their_server_holds_has_no_icon_and_a_bot_is_a_service(world):
    world['friend'].avatar = _theirs('avatar.png')
    world['friend'].bot = True
    db.session.commit()
    _post(world)
    author = _only_object(world)['attributedTo']
    assert author['type'] == 'Service' and 'icon' not in author and 'name' not in author


def test_a_deleted_author_stays_an_address(world):
    gone = make_user(None, 'mdgone', local=True)
    gone.deleted = True
    db.session.commit()
    assert reader_media.person_inline(gone, HERE) == gone.public_url()
    assert reader_media.person_inline(None, HERE) is None


def test_a_post_by_a_deleted_author_names_them_by_address(world):
    post = _post(world)
    world['friend'].deleted = True
    db.session.commit()
    activity = {'object': {'attributedTo': world['friend'].public_url()}}
    reader_media.for_reader(activity, post, world['me'])
    assert activity['object']['attributedTo'] == world['friend'].public_url()


def test_a_boosters_announce_names_them_inline(world):
    post = _post(world, author=world['other'], community=world['microblogs'])
    db.session.add(PostBoost(user_id=world['friend'].id, post_id=post.id, created_at=utcnow()))
    db.session.commit()
    boost, = [item for item in _listed(world, 'following') if item['type'] == 'Announce']
    assert boost['actor']['id'] == world['friend'].public_url() and boost['actor']['type'] == 'Person'


# ---------------------------------------------------------------------------------------------------------------- M4


def test_a_communitys_icon_is_only_our_copy(world):
    world['group'].icon = _theirs('icon.png')
    other = make_community('mdcopied')
    other.icon = _ours('icon.png')
    make_community_member(world['me'], other)
    db.session.commit()
    items = {item['preferredUsername']: item
             for item in _get(world, f"/u/{world['me'].user_name}/communities?page=true")['orderedItems']}
    assert 'icon' not in items['mdgroup'] and items['mdcopied']['icon'] == {'type': 'Image', 'url': _url('icon.png')}


def test_a_participants_avatar_is_only_our_copy(world):
    world['other'].avatar = _theirs('face.png')
    db.session.commit()
    conversation = make_conversation(world['other'], world['me'])
    db.session.add(ChatMessage(sender_id=world['other'].id, recipient_id=world['me'].id,
                               conversation_id=conversation.id, body='hi', body_html='<p>hi</p>', read=False))
    db.session.commit()
    item, = _get(world, f"/u/{world['me'].user_name}/conversations?page=true")['orderedItems']
    participant, = item['participants']
    assert 'icon' not in participant


# ---------------------------------------------------------------------------------------------------------------- M5


def _upload(world, mime, url, **media):
    return _post(world, author=world['other'], type=POST_TYPE_VIDEO if mime.startswith('video/') else POST_TYPE_LINK,
                 url=url, extensions={'media': {'status': 'ready', 'mime': mime, **media}})


def _documents(world) -> list[dict]:
    return [entry for entry in _only_object(world).get('attachment', []) if entry.get('type') == 'Document']


def test_our_own_video_names_its_file_ready_to_play(world):
    _upload(world, 'video/quicktime', f'{HERE}/static/media/video/v.mov', width=854, height=480, duration_s=61)
    assert _documents(world) == [{'type': 'Document', 'mediaType': 'video/mp4', 'url': f'{HERE}/static/media/video/v.mov',
                                  'width': 854, 'height': 480, 'duration': 'PT61S'}]


def test_our_own_episode_names_its_audio(world):
    _upload(world, 'audio/mpeg', f'{HERE}/static/media/audio/e.mp3', duration_s=True)
    assert _documents(world) == [{'type': 'Document', 'mediaType': 'audio/mpeg',
                                  'url': f'{HERE}/static/media/audio/e.mp3'}]


@pytest.mark.parametrize('mime, url, status', [
    ('video/mp4', 'https://videos.example/v.mp4', 'ready'),            # another server's file
    ('video/mp4', f'{HERE}/static/media/v.mp4?x=1', 'ready'),          # not plainly ours
    ('video/mp4', f'{HERE}/static/media/v.mp4', 'processing'),          # not ready yet
    ('text/html', f'{HERE}/static/media/v.html', 'ready')])             # no video or audio
def test_no_file_for_anything_else(world, mime, url, status):
    _post(world, author=world['other'], type=POST_TYPE_VIDEO, url=url,
          extensions={'media': {'status': status, 'mime': mime}})
    assert _documents(world) == []


def test_a_file_already_attached_is_not_named_twice(world):
    episode = _upload(world, 'audio/mpeg', f'{HERE}/static/media/audio/e.mp3')
    activity = {'object': {'attachment': [{'type': 'Document', 'mediaType': 'audio/mpeg',
                                           'url': f'{HERE}/static/media/audio/e.mp3'}]}}
    reader_media.for_reader(activity, episode, world['me'])
    assert [entry['url'] for entry in activity['object']['attachment']] == [f'{HERE}/static/media/audio/e.mp3']


def test_a_post_without_a_media_record_has_no_file(world):
    assert reader_media.media_document(type('Plain', (), {'extensions': None, 'url': None})(), HERE) is None


# ---------------------------------------------------------------------------------------------------------------- M6


def _notify(world, kind, read=False):
    post = _post(world, author=world['me'])
    targets = {} if kind == NOTIF_FOLLOW else {'post_id': post.id, 'comment_id': make_post_reply(post, world['other']).id}
    db.session.add(Notification(title='t', url='/x', user_id=world['me'].id, author_id=world['other'].id,
                                notif_type=kind, subtype='comment_mention' if kind == NOTIF_MENTION else '',
                                targets=targets, read=read))
    db.session.commit()


def test_notifications_say_how_many_unread_ones_their_pages_list(world):
    first = _get(world, f"/u/{world['me'].user_name}/notifications")
    assert first['unreadItems'] == 0 and first['@context'][-1]['unreadItems']['@id'] == 'c2s:unreadItems'
    for kind, read in ((NOTIF_REPLY, False), (NOTIF_MENTION, False), (NOTIF_FOLLOW, False), (NOTIF_REPLY, True),
                       (NOTIF_USER, False)):   # a bell's new post is listed too, and so counted (C2S stage 24, W3)
        _notify(world, kind, read)
    assert _get(world, f"/u/{world['me'].user_name}/notifications")['unreadItems'] == 4


def test_conversations_say_how_many_have_an_unread_message(world):
    def talk(sender, recipient, read):
        conversation = make_conversation(sender, recipient)
        db.session.add(ChatMessage(sender_id=sender.id, recipient_id=recipient.id, conversation_id=conversation.id,
                                   body='hi', body_html='<p>hi</p>', read=read))
        db.session.commit()
    address = f"/u/{world['me'].user_name}/conversations"
    assert _get(world, address)['unreadItems'] == 0
    third = make_user(None, 'mdthird', local=True)
    fourth = make_user(None, 'mdfourth', local=True)
    talk(world['other'], world['me'], False)   # unread, to the owner
    talk(third, world['me'], True)             # read
    talk(world['me'], fourth, False)           # unread, but by the other person
    assert _get(world, address)['unreadItems'] == 1
