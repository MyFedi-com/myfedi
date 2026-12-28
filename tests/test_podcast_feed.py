"""A local podcast community's RSS feed is a Podcasting 2.0 feed of its episodes. feedgen, which writes it, raises on
values it does not accept, so many tests check that a bad value is left out instead of failing the whole feed.
"""
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime

import pytest
from feedgen.util import xml_elem

from app import cache, db
from app.constants import COMMUNITY_KIND_PODCAST, POST_STATUS_PROCESSING, POST_TYPE_LINK, POST_TYPE_ARTICLE, VISIBILITY_FOLLOWERS
from app.models import Community, Language, Site, Tag, User
from app.rss_extras import PodcastChannel, PodcastIndexExtension, RSSFeed, podcast_guid
from app.shared.media import with_episode, with_media
from app.shared.tasks import media as media_tasks
from app.shared.tasks.media import publish_ready_post
from tests.factories import make_community, make_community_flair, make_file, make_post, make_site

NS = {'itunes': 'http://www.itunes.com/dtds/podcast-1.0.dtd', 'podcast': 'https://podcastindex.org/namespace/1.0'}
SERVER = 'https://test.piefed.local'


@pytest.fixture
def pod(episode_post, app):
    """A public site's podcast community `pod`, owned by Alice, with one ready episode, "Episode one"."""
    make_site().private_instance = False
    community = db.session.get(Community, episode_post.community_id)
    alice = db.session.get(User, episode_post.user_id)
    alice.title = 'Alice'
    community.user_id = alice.id
    db.session.commit()
    return community


def channel_of(client, path='/community/pod/feed'):
    cache.clear()
    response = client.get(path)
    assert response.status_code == 200
    return ET.fromstring(response.data).find('channel')


def items_of(channel):
    return {item.findtext('title'): item for item in channel.findall('item')}


def another_episode(community, author, title, **media):
    post = make_post(community, author, f'https://test.piefed.local/post/{uuid.uuid4()}', title=title)
    post.type = POST_TYPE_LINK
    post.url = f'{SERVER}/static/media/posts/ab/cd/{uuid.uuid4().hex[:15]}.mp3'
    fields = {'status': 'ready', 'uuid': str(uuid.uuid4()), 'mime': 'audio/mpeg', 'bytes': 100, 'duration_s': 3,
              'codec': 'mp3', **media}
    with_media(post, **fields)
    db.session.commit()
    return post


def test_channel_has_podcast_tags(app, pod):
    pod.podcast_category = 'Technology'
    pod.icon_id = make_file(source_url='https://cdn.example/icon.png').id
    db.session.commit()

    channel = channel_of(app.test_client())

    assert channel.find('itunes:category', NS).get('text') == 'Technology'
    assert channel.findtext('itunes:author', namespaces=NS) == 'Alice'
    assert channel.findtext('itunes:explicit', namespaces=NS) == 'no'
    assert channel.findtext('podcast:locked', namespaces=NS) == 'no'
    assert channel.find('itunes:image', NS).get('href') == 'https://cdn.example/icon.png'


@pytest.mark.usefixtures('nsfw_shown')
def test_channel_falls_back(app, pod):
    client = app.test_client()
    pod.user_id = None
    pod.nsfw = True
    db.session.commit()

    channel = channel_of(client)

    assert channel.find('itunes:category', NS) is None
    assert channel.find('itunes:image', NS).get('href').endswith('/static/images/apple-touch-icon.png')
    assert channel.findtext('itunes:author', namespaces=NS) == 'pod'
    assert channel.findtext('itunes:explicit', namespaces=NS) == 'yes'


def test_a_local_icon_is_served_from_this_server(app, pod):
    pod.icon_id = make_file(file_path='app/static/media/communities/ab/cd/icon.jpg').id
    db.session.commit()

    assert channel_of(app.test_client()).find('itunes:image', NS).get('href') == \
        f'{SERVER}/static/media/communities/ab/cd/icon.jpg'


@pytest.mark.parametrize('icon, banner, expected', [
    ('https://cdn.example/icon.webp', 'https://cdn.example/banner.png', 'https://cdn.example/banner.png'),
    ('https://cdn.example/icon.webp', 'https://cdn.example/banner.gif', '/static/images/apple-touch-icon.png'),
    ('https://cdn.example/icon.JPG', None, '/static/images/apple-touch-icon.png'),
    ('javascript:alert(1)//icon.png', None, '/static/images/apple-touch-icon.png'),
    ('https://cdn.example/icon.png?v=2', None, '/static/images/apple-touch-icon.png'),
    ('https://cdn.example/icon.jpg', 'https://cdn.example/banner.png', 'https://cdn.example/icon.jpg'),
    (None, 'https://cdn.example/banner.jpg', 'https://cdn.example/banner.jpg'),
])
def test_channel_image_is_the_first_that_feedgen_accepts(app, pod, icon, banner, expected):
    if icon:
        pod.icon_id = make_file(source_url=icon).id
    if banner:
        pod.image_id = make_file(source_url=banner).id
    db.session.commit()

    href = channel_of(app.test_client()).find('itunes:image', NS).get('href')

    assert href.endswith(expected)


def test_item_has_enclosure_and_tags(app, pod, episode_post):
    with_episode(episode_post, 4, 2, False)
    db.session.commit()

    item = items_of(channel_of(app.test_client()))['Episode one']

    enclosure = item.find('enclosure')
    assert (enclosure.get('url'), enclosure.get('length'), enclosure.get('type')) == \
        (episode_post.url, '4406', 'audio/mpeg')
    assert item.findtext('itunes:duration', namespaces=NS) == '2'
    assert item.findtext('itunes:episode', namespaces=NS) == '4'
    assert item.findtext('itunes:season', namespaces=NS) == '2'
    assert item.findtext('itunes:explicit', namespaces=NS) == 'no'
    # <podcast:guid> identifies the show, on the channel only. An episode is identified by its RSS <guid>, which must
    # not change, or readers would see every episode again
    assert item.find('podcast:guid', NS) is None
    assert item.find('guid').get('isPermaLink') == 'false' and item.findtext('guid') == episode_post.profile_id()


def test_item_without_episode_numbers_has_none(app, pod, episode_post):
    item = items_of(channel_of(app.test_client()))['Episode one']

    assert item.find('itunes:episode', NS) is None
    assert item.find('itunes:season', NS) is None


@pytest.mark.usefixtures('nsfw_shown')
def test_explicit_episode_or_nsfw_post_is_explicit(app, pod, episode_post):
    alice = db.session.get(User, episode_post.user_id)
    other = another_episode(pod, alice, 'Rude one')
    other.nsfw = True
    with_episode(episode_post, None, None, True)
    db.session.commit()

    items = items_of(channel_of(app.test_client()))

    assert items['Episode one'].findtext('itunes:explicit', namespaces=NS) == 'yes'
    assert items['Rude one'].findtext('itunes:explicit', namespaces=NS) == 'yes'


def test_item_without_cover_has_no_itunes_image(app, pod, episode_post):
    item = items_of(channel_of(app.test_client()))['Episode one']

    assert item.find('itunes:image', NS) is None


def test_item_with_cover_has_its_image(app, pod, episode_post):
    episode_post.image_id = make_file(source_url=f'{SERVER}/static/media/posts/ab/cd/cover.jpg').id
    db.session.commit()

    item = items_of(channel_of(app.test_client()))['Episode one']

    assert item.find('itunes:image', NS).get('href') == episode_post.image.source_url


@pytest.mark.parametrize('cover', ['https://cdn.example/cover.webp', 'https://cdn.example/cover.JPG', 'javascript:alert(1)//cover.png',
                                   'https://cdn.example/co\x13ver.jpg'])
def test_item_cover_feedgen_would_refuse_is_left_out(app, pod, episode_post, cover):
    episode_post.image_id = make_file(source_url=cover).id
    db.session.commit()

    item = items_of(channel_of(app.test_client()))['Episode one']

    assert item.find('itunes:image', NS) is None


def test_feed_leaves_out_non_episodes(app, pod, episode_post):
    alice = db.session.get(User, episode_post.user_id)
    text = make_post(pod, alice, 'https://test.piefed.local/post/t', title='Text post')
    text.type = POST_TYPE_ARTICLE
    another_episode(pod, alice, 'Processing', status='processing')
    remote = make_post(pod, alice, 'https://test.piefed.local/post/r', title='Remote audio')
    remote.type = POST_TYPE_LINK
    remote.url = 'https://elsewhere.example/a.mp3'
    followers = another_episode(pod, alice, 'Followers only')
    followers.visibility = VISIBILITY_FOLLOWERS
    another_episode(pod, alice, 'Zero bytes', bytes=0)
    db.session.commit()

    assert list(items_of(channel_of(app.test_client()))) == ['Episode one']


def test_limit_counts_episodes_only(app, pod, episode_post):
    alice = db.session.get(User, episode_post.user_id)
    for number in range(25):
        make_post(pod, alice, f'https://test.piefed.local/post/n{number}', title=f'Note {number}').type = \
            POST_TYPE_ARTICLE
    db.session.commit()

    assert list(items_of(channel_of(app.test_client(), '/community/pod/feed?limit=20'))) == ['Episode one']


def test_invalid_xml_title_skips_only_that_item(app, pod, episode_post):
    another_episode(pod, db.session.get(User, episode_post.user_id), 'bad \x01 title')

    assert list(items_of(channel_of(app.test_client()))) == ['Episode one']


def test_language_is_the_communitys(app, pod):
    client = app.test_client()
    und, fr = Language(code='und', name='Undetermined'), Language(code='fr', name='French')
    db.session.add_all([und, fr])
    db.session.commit()
    pod.languages.append(und)
    db.session.commit()
    assert channel_of(client).findtext('language') == 'en'

    pod.languages.append(fr)
    db.session.commit()
    assert channel_of(client).findtext('language') == 'fr'


def test_other_kinds_unchanged(app, pod, episode_post):
    pod.kind = 'discussion'
    db.session.commit()

    channel = channel_of(app.test_client())

    assert not [element for element in channel.iter() if element.tag.startswith(('{%s}' % NS['itunes'], '{%s}' % NS['podcast']))]
    assert channel.find('item/enclosure') is None
    assert channel.findtext('language') is None  # a feed's items carry their own languages


@pytest.mark.parametrize('kind', ['discussion', COMMUNITY_KIND_PODCAST])
def test_self_link_is_a_url_that_resolves(app, pod, episode_post, kind):
    pod.kind = kind
    db.session.commit()
    client = app.test_client()

    href = channel_of(client).find('{http://www.w3.org/2005/Atom}link[@rel="self"]').get('href')

    assert href == f'{SERVER}/community/pod/feed'
    cache.clear()
    assert client.get(href.removeprefix(SERVER)).status_code == 200


PODCAST_GUID_NAMESPACE = uuid.UUID('ead4c236-bf58-58c6-a2c6-a6b28d128cb6')   # the Podcast Namespace's own


# RSS 2.0: dates are RFC 822 date-times, and the RSS Board's profile asks for a four-digit year
RFC_822_DATE = re.compile(r'(Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) '
                          r'[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} [+-][0-9]{4}')


@pytest.mark.parametrize('kind', ['discussion', COMMUNITY_KIND_PODCAST])
def test_dates_are_rfc_822_and_the_guid_is_no_permalink(app, pod, episode_post, kind):
    pod.kind = kind
    episode_post.created_at = datetime(2026, 1, 2, 3, 4, 5)   # stored naive, in UTC
    db.session.commit()

    channel = channel_of(app.test_client())
    item = items_of(channel)['Episode one']

    assert RFC_822_DATE.fullmatch(item.findtext('pubDate')), item.findtext('pubDate')
    assert item.findtext('pubDate') == 'Fri, 02 Jan 2026 03:04:05 +0000'
    assert RFC_822_DATE.fullmatch(channel.findtext('lastBuildDate')), channel.findtext('lastBuildDate')
    guid = item.find('guid')
    assert guid.get('isPermaLink') == 'false' and guid.text == episode_post.profile_id()


def test_the_channel_has_one_podcast_guid_made_from_its_feed_url(app, pod, episode_post):
    channel = channel_of(app.test_client())

    assert channel.findtext('podcast:guid', namespaces=NS) == \
        str(uuid.uuid5(PODCAST_GUID_NAMESPACE, 'test.piefed.local/community/pod/feed'))
    assert len(channel.findall('.//podcast:guid', NS)) == 1


@pytest.mark.parametrize('url', ['https://feeds.example/show/rss', 'http://feeds.example/show/rss',
                                 'https://feeds.example/show/rss/', 'https://feeds.example/show/rss//'])
def test_podcast_guid_strips_the_scheme_and_trailing_slashes(url):
    """The Podcast Namespace: a UUIDv5 of the feed URL without its scheme and trailing slashes."""
    assert podcast_guid(url) == '187fcfe9-07fb-5ed3-bf87-f84b4e6e4a96' == \
        str(uuid.uuid5(PODCAST_GUID_NAMESPACE, 'feeds.example/show/rss'))


def test_a_feed_without_a_self_link_writes_no_podcast_guid():
    feed = RSSFeed(title='Show', link='https://piefed.example/c/show', description='A show',
                   podcast=PodcastChannel(category=None, image='https://piefed.example/i.png', author='Al',
                                          explicit=False))

    channel = ET.fromstring(feed.create_feed([], 'https://piefed.example')).find('channel')

    assert channel.find('podcast:guid', NS) is None
    assert channel.findtext('podcast:locked', namespaces=NS) == 'no'


def test_channel_extension_without_a_guid_writes_no_podcast_guid():
    channel = xml_elem('channel', xml_elem('rss'))

    PodcastIndexExtension().extend_rss([channel])

    assert list(channel) == []


@pytest.mark.parametrize('media', [{'mime': 'audio/\u0013'}, {'uuid': 'a\u0013b'}])
def test_a_control_character_in_the_media_record_does_not_fail_the_feed(app, pod, episode_post, media):
    episode_post.extensions = {**episode_post.extensions, 'media': {**episode_post.extensions['media'], **media}}
    db.session.commit()

    channel = channel_of(app.test_client())

    assert 'Episode one' not in items_of(channel)


def test_publishing_an_upload_changes_the_feed_etag(app, pod, episode_post, monkeypatch):
    monkeypatch.setattr(media_tasks, 'task_selector', lambda key, **kw: None)
    monkeypatch.setattr(media_tasks, 'notify_about_post', lambda post: None)
    alice = db.session.get(User, episode_post.user_id)
    upload = another_episode(pod, alice, 'Uploaded', status='processing')
    upload.status = POST_STATUS_PROCESSING
    db.session.commit()
    client = app.test_client()
    cache.clear()
    first = client.get('/community/pod/feed')
    etag = first.headers['ETag']
    assert 'Uploaded' not in items_of(ET.fromstring(first.data).find('channel'))

    upload.extensions = {**upload.extensions, 'media': {**upload.extensions['media'], 'status': 'ready'}}
    db.session.commit()
    publish_ready_post(upload)
    cache.clear()
    after = client.get('/community/pod/feed', headers={'If-None-Match': etag})

    assert after.status_code == 200
    assert 'Uploaded' in items_of(ET.fromstring(after.data).find('channel'))


def test_an_owner_name_that_is_not_xml_text_falls_back_to_the_community_title(app, pod):
    db.session.get(User, pod.user_id).title = 'Al\x13ice'
    db.session.commit()

    channel = channel_of(app.test_client())

    assert channel.findtext('itunes:author', namespaces=NS) == pod.title


def test_an_owner_name_and_community_title_that_are_not_xml_text_fall_back_to_the_community_name(app, pod):
    db.session.get(User, pod.user_id).title = 'Al\x13ice'
    pod.title = 'po\x13d'
    db.session.commit()

    channel = channel_of(app.test_client())

    assert channel.findtext('itunes:author', namespaces=NS) == pod.name


def test_a_flair_or_tag_that_is_not_xml_text_is_left_out_of_the_items(app, pod, episode_post):
    # Both made before either is appended: make_community_flair commits, which would invalidate a collection being
    # appended to (SAWarning)
    flairs = [make_community_flair(pod, 'bad\x13flair'), make_community_flair(pod, 'good flair')]
    episode_post.flair.extend(flairs)
    episode_post.tags.append(Tag(name='bad', display_as='bad\x13tag'))
    db.session.commit()

    item = items_of(channel_of(app.test_client()))['Episode one']

    assert sorted(c.text for c in item.findall('category')) == ['!pod@test.piefed.local', 'good flair', 'pod']


def test_a_community_title_or_description_that_is_not_xml_text_does_not_fail_the_feed(app, pod, episode_post):
    pod.title = 'po\x13d'
    pod.description = 'about\x13 it'
    db.session.commit()

    channel = channel_of(app.test_client())

    assert 'Episode one' in items_of(channel)
    assert '\x13' not in channel.findtext('title') and channel.findtext('title').strip()


def test_a_community_name_that_is_not_xml_text_adds_no_category_term(app, pod, episode_post):
    pod.name = 'po\x13d'   # the feed route finds a community by name, so a bad one is reached only by a direct call
    feed = RSSFeed(title='t', link=SERVER, description='d')

    items = ET.fromstring(feed.create_feed([episode_post], SERVER)).find('channel').findall('item')

    assert [item.findall('category') for item in items] == [[]]


def test_a_podcast_category_that_is_not_xml_text_is_left_out(app, pod, episode_post):
    pod.podcast_category = 'Tech\x13nology'
    db.session.commit()

    channel = channel_of(app.test_client())

    assert channel.find('itunes:category', NS) is None


def test_a_private_instances_enclosure_is_served_to_a_podcast_app_without_cookies(app, pod, episode_post, tmp_path,
                                                                                 monkeypatch):
    """Nothing gates /static, so an enclosure URL does not need the feed's token. Adding it would only leak the token
    into media logs.
    """
    media_dir = tmp_path / 'media' / 'posts' / 'ab' / 'cd'
    media_dir.mkdir(parents=True)
    (media_dir / 'abcdefghijklmno.mp3').write_bytes(b'ID3audio')
    monkeypatch.setattr(app, 'static_folder', str(tmp_path))
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    cache.clear()
    client = app.test_client()
    assert client.get('/community/pod/feed').status_code == 404   # anonymous: the feed itself is refused

    response = client.get(episode_post.url.removeprefix(SERVER))

    assert response.status_code == 200 and response.data == b'ID3audio'
