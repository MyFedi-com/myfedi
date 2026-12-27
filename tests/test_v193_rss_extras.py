"""app/rss_extras.py: the slash:comments extension, a post's gallery and image as media:content, and the entries for a
post with no author or no cross-posted reply count.
"""
from datetime import datetime, timezone
from xml.etree import ElementTree

import pytest
from feedgen.feed import FeedGenerator

from app import db
from app.models import File, Post, post_file
from app.rss_extras import SLASH_NS, RSSFeed, SlashEntryExtension, SlashExtension, _set_value
from tests.factories import make_community, make_instance, make_post, make_site, make_user

MEDIA_NS = 'http://search.yahoo.com/mrss/'
SERVER = 'https://test.piefed.local'


@pytest.fixture
def world(app, db_session):
    make_site()
    instance = make_instance('test.piefed.local', software='piefed')
    author = make_user(instance, 'writer', local=True)
    community = make_community('news')
    return author, community


def render(app, *posts):
    """The parsed RSS document of a feed holding `posts`."""
    with app.test_request_context():
        feed = RSSFeed(title='t', link=f'{SERVER}/c/news', description='d')
        return ElementTree.fromstring(feed.create_feed(list(posts), SERVER))


def items(root):
    return root.findall('./channel/item')


def a_post(community, author, **columns):
    post = make_post(community, author, None, title=columns.pop('title', 'a post'))
    post.body_html = '<p>body</p>'
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def a_file(tmp_path, name, source_url, size=0):
    """A File row, with a file of `size` bytes on disk when `size` is given."""
    path = None
    if size:
        path = tmp_path / name
        path.write_bytes(b'x' * size)
        path = str(path)
    file = File(source_url=source_url, file_path=path)
    db.session.add(file)
    db.session.commit()
    return file


@pytest.mark.parametrize('bad', [-1, 1.5, '3', None, True])
def test_a_comment_count_that_is_no_count_is_refused(bad):
    with pytest.raises(ValueError, match='Invalid comment count'):
        SlashEntryExtension().comments(bad)


def _entry_with(count):
    """A feed with one entry whose slash:comments is `count`, or absent when None."""
    fg = FeedGenerator()
    fg.register_extension('slash', SlashExtension, SlashEntryExtension)
    fg.id('https://example.com/')
    fg.title('t')
    fg.link(href='https://example.com/')
    fg.description('d')
    fe = fg.add_entry()
    fe.id('https://example.com/1')
    fe.title('e')
    fe.link(href='https://example.com/1')
    fe.updated(datetime(2026, 1, 1, tzinfo=timezone.utc))
    if count is not None:
        fe.slash.comments(count)
    return fg


@pytest.mark.parametrize('count, expected', [(5, '5'), (0, '0'), (None, None)])
def test_slash_comments_is_written_in_rss_and_atom(count, expected):
    fg = _entry_with(count)
    rss = ElementTree.fromstring(fg.rss_str())
    found = rss.find(f'./channel/item/{{{SLASH_NS}}}comments')
    assert (found.text if found is not None else None) == expected
    atom = ElementTree.fromstring(fg.atom_str())
    found = atom.find(f'.//{{http://www.w3.org/2005/Atom}}entry/{{{SLASH_NS}}}comments')
    assert (found.text if found is not None else None) == expected


def test_a_post_without_an_author_has_no_author_element(app, world):
    author, community = world
    post = a_post(community, author)
    post.user_id = None
    db.session.commit()
    item, = items(render(app, db.session.get(Post, post.id)))
    assert item.find('author') is None


def test_the_comment_count_falls_back_to_the_reply_count_and_never_goes_negative(app, world):
    author, community = world
    unknown = a_post(community, author, title='unknown', reply_count_cross_posted=None, reply_count=4)
    negative = a_post(community, author, title='negative', reply_count_cross_posted=-3, reply_count=2)
    neither = a_post(community, author, title='neither', reply_count_cross_posted=None, reply_count=None)
    counts = {item.find('title').text: item.find(f'{{{SLASH_NS}}}comments') for item in
              items(render(app, unknown, negative, neither))}
    assert counts['unknown'].text == '4'
    assert counts['negative'].text == '0' and counts['neither'].text == '0'


def test_an_empty_value_writes_no_element():
    entry = ElementTree.Element('item')
    _set_value(entry, 'comments', '')
    _set_value(entry, 'comments', None)
    assert list(entry) == []


def media(item):
    return [element.attrib for element in item.iter(f'{{{MEDIA_NS}}}content')]


def test_each_gallery_picture_is_its_own_media_content(app, world, tmp_path):
    author, community = world
    post = a_post(community, author, gallery_count=2)
    sized = a_file(tmp_path, 'one.png', 'https://cdn.example/one.png', size=42)
    unknown = a_file(tmp_path, 'two', 'https://cdn.example/two')
    db.session.execute(post_file.insert(), [{'post_id': post.id, 'file_id': sized.id, 'weight': 0},
                                            {'post_id': post.id, 'file_id': unknown.id, 'weight': 1}])
    db.session.commit()

    item, = items(render(app, db.session.get(Post, post.id)))

    assert media(item) == [{'url': 'https://cdn.example/one.png', 'type': 'image/png', 'fileSize': '42'},
                           {'url': 'https://cdn.example/two'}]


def test_the_posts_own_image_says_it_is_an_image_and_gives_its_size(app, world, tmp_path):
    author, community = world
    image = a_file(tmp_path, 'proxied', 'https://lemmy.example/api/v3/image_proxy?url=x', size=7)
    post = a_post(community, author, url=image.source_url, image_id=image.id)

    item, = items(render(app, db.session.get(Post, post.id)))

    assert media(item) == [{'url': image.source_url, 'medium': 'image', 'fileSize': '7'}]


def test_an_image_with_a_known_type_and_no_file_on_disk(app, world, tmp_path):
    author, community = world
    image = a_file(tmp_path, 'pic', 'https://cdn.example/pic.jpg')
    post = a_post(community, author, url=image.source_url, image_id=image.id)

    item, = items(render(app, db.session.get(Post, post.id)))

    assert media(item) == [{'url': 'https://cdn.example/pic.jpg', 'type': 'image/jpeg'}]


def test_a_link_that_is_not_the_image_is_given_without_the_images_details(app, world, tmp_path):
    author, community = world
    image = a_file(tmp_path, 'thumb', 'https://cdn.example/thumb.jpg', size=9)
    post = a_post(community, author, url='https://news.example/story', image_id=image.id)

    item, = items(render(app, db.session.get(Post, post.id)))

    assert media(item) == [{'url': 'https://news.example/story'}]
