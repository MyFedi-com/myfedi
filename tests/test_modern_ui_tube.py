"""Tube mode: which posts it shows (app/reads/tube.py), its grid and kiosks, the watch page, captions and chapters, and
channels.
"""
from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from flask import g

from app import db, ui
from app.constants import COMMUNITY_KIND_PODCAST, COMMUNITY_KIND_VIDEO_CHANNEL, POST_TYPE_LINK, POST_TYPE_VIDEO
from app.models import utcnow
from app.reads import tube
from tests.conftest import forget_login
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui import configure
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'


@pytest.fixture
def world(app, db_session):
    """`build_world` with a video channel the member joined, a podcast and a remote channel they did not, and
    `item(community, **columns)` to post a video or episode.
    """
    world = build_world()
    channel = make_community('carpentry', kind=COMMUNITY_KIND_VIDEO_CHANNEL)
    channel.ap_id, channel.title = None, 'Carpentry'
    show = make_community('joineryhour', kind=COMMUNITY_KIND_PODCAST)
    show.ap_id, show.title = None, 'The Joinery Hour'
    peertube = make_instance('videos.example', software='peertube')
    remote_channel = make_community('remote_channel', host='videos.example')
    remote_channel.instance_id = peertube.id
    db.session.commit()
    make_community_member(world['member'], channel)
    counter = iter(range(100, 1000))

    def item(community, type=POST_TYPE_VIDEO, url=None, minutes_ago=1, ranking=0, media=None, audio=False, **columns):
        post = make_post(community, world['member'], f'https://{HOST}/p/{next(counter)}', title=f'item {next(counter)}')
        post.type, post.url, post.ranking = type, url, ranking
        post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
        extensions = {}
        if media is not None:
            extensions['media'] = media
        if audio:
            extensions['media_type'] = 'audio'
        post.extensions = extensions
        for name, value in columns.items():
            setattr(post, name, value)
        db.session.commit()
        return post

    world.update(channel=channel, show=show, remote_channel=remote_channel, item=item)
    return world


def soup_of(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestLens:
    """app/reads/tube.py: what counts as a video or episode, and each kiosk's order."""
    def test_videos_and_audio_ready_ones_only(self, world):
        item = world['item']
        upload = item(world['channel'], media={'status': 'ready', 'duration_s': 125}, url=f'https://{HOST}/v.mp4')
        processing = item(world['channel'], media={'status': 'processing'})
        youtube = item(world['community'], url='https://www.youtube.com/watch?v=abc')
        marked = item(world['show'], type=POST_TYPE_LINK, url=f'https://{HOST}/e', audio=True)
        by_url = item(world['show'], type=POST_TYPE_LINK, url='https://cast.example/ep.MP3')
        text = item(world['community'], type=POST_TYPE_LINK, url='https://example.com/article')
        assert [tube.is_tube_post(p) for p in (upload, processing, youtube, marked, by_url, text)] == \
            [True, False, True, True, True, False]
        ids = {post.id for post in tube.kiosk(None, 'recent').items}
        assert ids == {upload.id, youtube.id, marked.id, by_url.id}
        assert tube.is_audio(marked) and tube.is_audio(by_url) and not tube.is_audio(youtube)

    def test_home_mode(self, world):
        item = world['item']
        assert tube.home_mode_tube(item(world['channel']))
        assert tube.home_mode_tube(item(world['show'], type=POST_TYPE_LINK, url='https://c.example/a.mp3'))
        assert tube.home_mode_tube(item(world['remote_channel'], url='https://videos.example/w/1'))
        assert not tube.home_mode_tube(item(world['remote_channel'], type=POST_TYPE_LINK, url='https://videos.example/x'))
        assert not tube.home_mode_tube(item(world['community'], url='https://www.youtube.com/watch?v=abc'))
        assert tube.is_tube_community(world['remote_channel']) and not tube.is_tube_community(world['community'])

    def test_kiosks(self, world):
        item = world['item']
        hot = item(world['community'], url='https://www.youtube.com/watch?v=1', minutes_ago=50, ranking=99)
        new = item(world['channel'], url=f'https://{HOST}/n.mp4', minutes_ago=1)
        remote = make_user(make_instance('remote.example'), 'remote')
        elsewhere = item(world['community'], url='https://www.youtube.com/watch?v=2', minutes_ago=5, user_id=remote.id,
                         instance_id=remote.instance_id)
        assert [p.id for p in tube.kiosk(world['member'], 'trending').items][:2] == [hot.id, new.id]
        assert [p.id for p in tube.kiosk(world['member'], 'recent').items] == [new.id, elsewhere.id, hot.id]
        assert [p.id for p in tube.kiosk(world['member'], 'local').items] == [new.id, hot.id]
        subscriptions = [p.id for p in tube.kiosk(world['member'], 'subscriptions').items]
        assert new.id in subscriptions and hot.id in subscriptions   # the member joined both communities

    def test_up_next(self, world):
        item = world['item']
        watching = item(world['channel'], url=f'https://{HOST}/1.mp4', minutes_ago=9)
        other = item(world['channel'], url=f'https://{HOST}/2.mp4', minutes_ago=2)
        assert [p.id for p in tube.up_next(world['member'], watching)] == [other.id]
        assert [p.id for p in tube.up_next(None, watching)] == [other.id]   # a visitor: the post's channel
        assert tube.up_next(None, other, shown=1) == [watching]


@pytest.mark.parametrize('seconds, label', [(None, ''), ('x', ''), (-1, ''), (10 ** 7, ''), (0, '0:00'), (65, '1:05'),
                                            (3723, '1:02:03'), ('125', '2:05')])
def test_duration_label(seconds, label):
    assert ui.duration_label(seconds) == label


class TestGrid:
    """The page of cards."""
    def test_a_visitor_sees_trending_as_a_grid(self, app, world):
        post = world['item'](world['channel'], url=f'https://{HOST}/v.mp4', media={'status': 'ready', 'duration_s': 125})
        response, soup = fetch(app, '/tube')
        assert response.status_code == 200 and is_ported(soup)
        tabs = [a.get_text() for a in soup.find('nav', class_='m-tabs').find_all('a')]
        assert tabs == ['Trending', 'Recent', 'This server']
        card = soup.find('article', id=f'tube-{post.id}')
        assert card.find(class_='m-tube-length').get_text() == '2:05'
        assert card.find('h2').find('a')['href'] == f'/post/{post.id}'
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Tube'
        assert soup.find('nav', class_='m-rail').find('a', class_='m-nav')['href'] == '/tube'

    def test_a_podcast_episode_is_marked(self, app, world):
        post = world['item'](world['show'], type=POST_TYPE_LINK, url='https://cast.example/ep.mp3')
        _response, soup = fetch(app, '/tube/recent')
        assert soup.find('article', id=f'tube-{post.id}').find('span', class_='m-mark').get_text() == 'Podcast'

    def test_subscriptions_are_members_only(self, app, world):
        forget_login()
        response = app.test_client().get('/tube/subscriptions')
        assert response.status_code == 302 and response.headers['Location'].endswith('/tube/recent')
        _response, soup = fetch(app, '/tube/subscriptions', world['member'])
        assert soup.find('nav', class_='m-tabs').find(attrs={'aria-current': 'page'}).get_text() == 'Subscriptions'
        assert soup.find('p', class_='m-empty')

    def test_an_unknown_kiosk_is_404_and_classic_goes_to_media(self, app, world):
        assert fetch(app, '/tube/nonsense')[0].status_code == 404
        configure(default_ui='classic')
        response, _soup = fetch(app, '/tube')
        assert response.status_code == 302 and response.headers['Location'].endswith('/home/new/media')

    @pytest.mark.parametrize('headers', [{'HX-Request': 'true'}, {'Sec-Fetch-Dest': 'empty'},
                                         {'HX-Request': 'true', 'X-PF-UI': 'classic'}])
    def test_a_script_not_on_a_modern_page_goes_to_media(self, app, world, headers):
        # the grid has no classic template, so a script that is not a modern page's cannot be given it
        response, _soup = fetch(app, '/tube/recent', headers=headers)
        assert response.status_code == 302 and response.headers['Location'].endswith('/home/new/media')

    def test_a_modern_pages_script_gets_the_grid(self, app, world):
        response, soup = fetch(app, '/tube/recent', headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        assert response.status_code == 200 and soup.find('nav', class_='m-tabs')

    def test_paging_and_a_wild_page(self, app, world):
        for number in range(26):
            world['item'](world['channel'], url=f'https://{HOST}/{number}.mp4', minutes_ago=number + 1)
        _response, soup = fetch(app, '/tube/recent')
        assert len(soup.find_all('article', class_='m-tube-card')) == 24
        assert soup.find('a', rel=lambda r: r and 'next' in r)['href'] == '/tube/recent?page=2'
        _response, soup = fetch(app, '/tube/recent?page=2')
        assert len(soup.find_all('article', class_='m-tube-card')) == 2
        for wild in ('0', '-4', '99999', 'x'):
            assert fetch(app, f'/tube/recent?page={wild}')[0].status_code == 200

    @pytest.mark.usefixtures('nsfw_shown')
    def test_filters_hide_fold_and_blur(self, app, world):
        from app.models import Filter
        other = make_user(world['member'].instance, 'uploader', local=True)   # one's own posts are never filtered
        hidden = world['item'](world['channel'], url=f'https://{HOST}/a.mp4', title='the finale', user_id=other.id)
        blurred = world['item'](world['channel'], url=f'https://{HOST}/b.mp4', nsfw=True, user_id=other.id)
        db.session.add(Filter(title='spoilers', user_id=world['member'].id, filter_home=True, hide_type=1, keywords='finale'))
        world['member'].hide_nsfw = 2
        db.session.commit()
        _response, soup = fetch(app, '/tube/recent', world['member'])
        assert not soup.find('article', id=f'tube-{hidden.id}')
        assert 'm-blurred' in soup.find('article', id=f'tube-{blurred.id}').find('a', class_='m-tube-thumb')['class']
        world['member'].hide_nsfw = 3
        db.session.commit()
        _response, soup = fetch(app, '/tube/recent', world['member'])
        assert soup.find('article', id=f'tube-{blurred.id}').find('details', class_='m-filtered')

    def test_a_video_file_without_a_picture_shows_its_first_frame(self, app, world):
        """The server may have no picture (a host that refuses servers): the reader's browser reads the start of the
        file, muted, and the card's link still takes the click.
        """
        post = world['item'](world['channel'], url='https://media.example/clip.mp4?x=1')
        webm = world['item'](world['channel'], url='https://media.example/clip.webm')
        _response, soup = fetch(app, '/tube/recent')
        card = soup.find('article', id=f'tube-{post.id}')
        video = card.find('a', class_='m-tube-thumb').find('video', class_='m-tube-frame')
        assert video['preload'] == 'metadata' and video.has_attr('muted') and video.has_attr('playsinline')
        assert video['tabindex'] == '-1' and not video.has_attr('controls') and not video.has_attr('autoplay')
        source = video.find('source')
        assert source['src'] == 'https://media.example/clip.mp4?x=1#t=0.1' and source['type'] == 'video/mp4'
        assert not card.find(class_='m-tube-placeholder') and not card.find('img')
        assert soup.find('article', id=f'tube-{webm.id}').find('source')['type'] == 'video/webm'

    def test_a_picture_wins_and_one_that_is_a_video_file_is_none(self, app, world):
        from app.models import File
        pictured = world['item'](world['channel'], url='https://media.example/a.mp4')
        loops = world['item'](world['channel'], url='https://loops.example/v/abc')
        pictured.image = File(source_url='https://media.example/a.jpg', thumbnail_path='https://media.example/a_t.jpg')
        loops.image = File(source_url='https://loops.example/abc.mp4')   # its frame could not be made
        db.session.commit()
        _response, soup = fetch(app, '/tube/recent')
        card = soup.find('article', id=f'tube-{pictured.id}')
        assert card.find('img')['src'] == 'https://media.example/a_t.jpg' and not card.find('video')
        card = soup.find('article', id=f'tube-{loops.id}')
        assert card.find('source')['src'] == 'https://loops.example/abc.mp4#t=0.1' and not card.find('img')

    @pytest.mark.parametrize('url', ['https://www.youtube.com/playlist?list=PL1', 'javascript:alert(1)//x.mp4', None])
    def test_no_video_file_keeps_the_placeholder(self, app, world, url):
        post = world['item'](world['channel'], url=url)
        _response, soup = fetch(app, '/tube/recent')
        card = soup.find('article', id=f'tube-{post.id}')
        assert card.find(class_='m-tube-placeholder') and not card.find('video')

    def test_low_bandwidth_and_audio_fetch_no_frame(self, app, world):
        video = world['item'](world['channel'], url='https://media.example/clip.mp4')
        episode = world['item'](world['show'], type=POST_TYPE_LINK, url='https://cast.example/ep.mp4', audio=True)
        _response, soup = fetch(app, '/tube/recent')
        assert soup.find('article', id=f'tube-{episode.id}').find(class_='m-tube-placeholder').get_text() == '♪'
        client = app.test_client()
        forget_login()
        client.set_cookie('low_bandwidth', '1', domain=HOST)
        soup = soup_of(client.get('/tube/recent'))
        card = soup.find('article', id=f'tube-{video.id}')
        assert card.find(class_='m-tube-placeholder') and not card.find('video')

    def test_the_mode_is_tube(self, app):
        with app.test_request_context('/tube/recent'):
            assert ui.current_mode() == 'tube'


def signed_in(app, user):
    """A client for `user` and its CSRF token."""
    forget_login()
    client = app.test_client()
    login(client, user)
    g.pop('csrf_token', None)
    return client, csrf(app, client)


VTT = b'WEBVTT\n\n00:01.000 --> 00:02.000\n<b>Hello</b>\n'


class TestCaptions:
    """The author's page for caption tracks and chapters."""
    def video(self, world, **columns):
        """A video on the channel, ready to play."""
        return world['item'](world['channel'], url=f'https://{HOST}/v.mp4', media={'status': 'ready'}, **columns)

    def test_the_author_adds_lists_serves_and_deletes_captions(self, app, world):
        from io import BytesIO
        from app.models import MediaCaption
        post = self.video(world)
        client, token = signed_in(app, world['member'])
        page = soup_of(client.get(f'/post/{post.id}/captions'))
        assert page.find('h1').get_text() == 'Captions and chapters' and page.find('input', type='file')
        response = client.post(f'/post/{post.id}/captions', data={'csrf_token': token, 'language': 'en', 'label': 'English',
                                                                   'caption_file': (BytesIO(VTT), 'c.vtt')},
                               content_type='multipart/form-data')
        assert response.status_code == 302
        caption = MediaCaption.query.one()
        assert caption.vtt == 'WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n' and caption.user_id == world['member'].id
        track = client.get(f'/post/{post.id}/captions/{caption.id}.vtt')
        assert track.mimetype == 'text/vtt' and track.headers['X-Content-Type-Options'] == 'nosniff'
        assert track.get_data(as_text=True) == caption.vtt
        forget_login()
        assert app.test_client().get(f'/post/{post.id}/captions/{caption.id}.vtt').status_code == 200   # anyone who sees it
        client, token = signed_in(app, world['member'])
        assert client.post(f'/post/{post.id}/captions/{caption.id}/delete', data={'csrf_token': token}).status_code == 302
        assert MediaCaption.query.count() == 0

    def test_a_bad_file_or_field_comes_back_with_the_reason(self, app, world):
        from io import BytesIO
        post = self.video(world)
        client, token = signed_in(app, world['member'])
        response = client.post(f'/post/{post.id}/captions', data={'csrf_token': token, 'language': 'en', 'label': 'x',
                                                                   'caption_file': (BytesIO(b'not vtt'), 'c.vtt')},
                               content_type='multipart/form-data')
        assert response.status_code == 400 and 'must start with WEBVTT' in response.get_data(as_text=True)
        response = client.post(f'/post/{post.id}/captions', data={'csrf_token': token, 'language': '<script>', 'label': 'x',
                                                                   'caption_file': (BytesIO(VTT), 'c.vtt')},
                               content_type='multipart/form-data')
        assert response.status_code == 400 and 'A language code like' in response.get_data(as_text=True)

    def test_no_more_than_the_cap(self, app, world, monkeypatch):
        from io import BytesIO
        import app.tube_routes as routes
        from app.models import MediaCaption
        monkeypatch.setattr(routes, 'MAX_CAPTIONS', 1)
        post = self.video(world)
        db.session.add(MediaCaption(post_id=post.id, language='en', label='English', vtt='WEBVTT\n'))
        db.session.commit()
        client, token = signed_in(app, world['member'])
        response = client.post(f'/post/{post.id}/captions', data={'csrf_token': token, 'language': 'fr', 'label': 'F',
                                                                   'caption_file': (BytesIO(VTT), 'c.vtt')},
                               content_type='multipart/form-data')
        assert response.status_code == 400 and MediaCaption.query.count() == 1
        assert not soup_of(client.get(f'/post/{post.id}/captions')).find('input', type='file')

    def test_chapters_are_saved_or_refused(self, app, world):
        post = self.video(world)
        client, token = signed_in(app, world['member'])
        assert client.post(f'/post/{post.id}/chapters', data={'csrf_token': token, 'chapters': '0:00 Tools\n2:14 Marking'}).status_code == 302
        db.session.refresh(post)
        assert post.extensions['chapters'] == [{'start_s': 0, 'title': 'Tools'}, {'start_s': 134, 'title': 'Marking'}]
        assert soup_of(client.get(f'/post/{post.id}/captions')).find('textarea').get_text().strip() == '0:00 Tools\n2:14 Marking'
        response = client.post(f'/post/{post.id}/chapters', data={'csrf_token': token, 'chapters': 'soon Tools'})
        assert response.status_code == 400 and 'time and a title' in response.get_data(as_text=True)
        response = client.post(f'/post/{post.id}/chapters', data={'csrf_token': token, 'chapters': 'x' * 20001})
        assert response.status_code == 400

    def test_others_are_refused_and_unseen_or_unknown_is_404(self, app, world):
        from app.models import MediaCaption
        post = self.video(world)
        other = make_user(world['member'].instance, 'other', local=True)
        client, token = signed_in(app, other)
        assert client.get(f'/post/{post.id}/captions').status_code == 403
        assert client.post(f'/post/{post.id}/chapters', data={'csrf_token': token, 'chapters': ''}).status_code == 403
        caption = MediaCaption(post_id=post.id, language='en', label='E', vtt='WEBVTT\n')
        db.session.add(caption)
        db.session.commit()
        assert client.post(f'/post/{post.id}/captions/{caption.id}/delete', data={'csrf_token': token}).status_code == 403
        assert client.post(f'/post/{post.id}/captions', data={'csrf_token': token}).status_code == 403
        text = world['item'](world['community'], type=POST_TYPE_LINK, url='https://example.com/a')
        assert client.get(f'/post/{text.id}/captions').status_code == 404   # not a video or an episode
        assert client.get('/post/99999999999/captions').status_code == 404
        assert client.get(f'/post/{post.id}/captions/99999999999.vtt').status_code == 404
        hidden = self.video(world, status=0)
        assert client.get(f'/post/{hidden.id}/captions/{caption.id}.vtt').status_code == 404
        second = self.video(world)
        assert client.get(f'/post/{second.id}/captions/{caption.id}.vtt').status_code == 404   # another post's track
        client, token = signed_in(app, world['member'])
        assert client.post(f'/post/{second.id}/captions/{caption.id}/delete', data={'csrf_token': token}).status_code == 404

    def test_the_transcript_of_an_unreadable_caption_is_empty(self):
        """Captions are stored cleaned, so only a row edited by hand is unreadable. It must not break the page."""
        from app.modern_globals import transcript_of
        from app.models import MediaCaption

        assert transcript_of(MediaCaption(vtt='WEBVTT\n\n00:01.000 --> 00:02.000\nhello\n')) == [(1, 'hello')]
        assert transcript_of(MediaCaption(vtt='not a caption file')) == []

    def test_the_classic_page(self, app, world):
        configure(default_ui='classic')
        post = self.video(world)
        client, _token = signed_in(app, world['member'])
        html = client.get(f'/post/{post.id}/captions').get_data(as_text=True)
        assert 'Captions and chapters' in html and 'main_pane' in html


class TestWatchPage:
    """The page a video or episode opens on."""
    def video(self, world, **columns):
        """A ready video whose text holds a time and a link with a time in it."""
        media = {'status': 'ready', 'duration_s': 760, 'mime': 'video/mp4',
                 'renditions': [{'side': 480, 'width': 854, 'height': 480, 'bytes': 100}]}
        return world['item'](world['channel'], url=f'https://{HOST}/static/media/posts/ab/cd/v.mp4', media=media,
                             body_html='<p>The pencil trick at 2:14, and <a href="https://x.example/">a 9:15 link</a>.</p>',
                             **columns)

    def test_a_video_opens_on_its_watch_page(self, app, world):
        from app.media_captions import with_chapters
        from app.models import MediaCaption
        post = self.video(world)
        with_chapters(post, [{'start_s': 0, 'title': 'Tools'}, {'start_s': 134, 'title': 'Marking out'}])
        db.session.add(MediaCaption(post_id=post.id, language='en', label='English',
                                    vtt='WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n'))
        db.session.commit()
        response, soup = fetch(app, f'/post/{post.id}')
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Tube'
        player = soup.find('video', id='m-player')
        assert not player.has_attr('autoplay') and player.has_attr('controls')
        assert [s['src'] for s in player.find_all('source')] == [post.url, post.url.replace('v.mp4', 'v_480p.mp4')]
        track = player.find('track')
        assert track['kind'] == 'captions' and track['srclang'] == 'en' and track.has_attr('default')
        assert soup.find('h1', id='post_heading').get_text() == post.title
        body = soup.find(id=f'm-post-body-{post.id}')
        stamp = body.find('a', class_='m-time')
        assert stamp['href'] == '?t=134' and stamp['data-t'] == '134' and stamp.get_text() == '2:14'
        assert len(body.find_all('a', class_='m-time')) == 1   # not inside the existing link
        chapters = soup.find('ol', class_='m-chapter-list').find_all('a')
        assert [(a['data-t'], a.get_text()) for a in chapters] == [('0', '0:00'), ('134', '2:14')]
        transcript = soup.find('details', class_='m-transcript')
        assert transcript.find('a')['data-t'] == '1' and 'Hello' in transcript.get_text()
        assert 'Length 12:40' in soup.find(class_='m-watch-about').get_text()
        assert soup.find('script', src=lambda v: v and 'player.js' in v)

    def test_a_start_time_rides_on_the_source(self, app, world):
        post = self.video(world)
        _response, soup = fetch(app, f'/post/{post.id}?t=134')
        assert soup.find('source')['src'].endswith('#t=134')
        for wild in ('x', '-1', '9999999', '1e3'):
            _response, soup = fetch(app, f'/post/{post.id}?t={wild}')
            assert '#t=' not in soup.find('source')['src']

    def test_an_episode_gets_the_audio_player(self, app, world):
        post = world['item'](world['show'], type=POST_TYPE_LINK, url='https://cast.example/ep.mp3',
                             extensions={'podcast': {'season': 2, 'episode_number': 18}})
        _response, soup = fetch(app, f'/post/{post.id}')
        assert soup.find('audio', id='m-player')['src'] == 'https://cast.example/ep.mp3'
        assert 'Season 2' in soup.get_text() and 'Episode 18' in soup.get_text()

    def test_an_embed_uses_the_titled_iframe(self, app, world):
        post = world['item'](world['remote_channel'], url='https://videos.example/videos/watch/abc')
        _response, soup = fetch(app, f'/post/{post.id}')
        assert soup.find('article', class_='m-watch') and soup.find('iframe', title=True)

    def test_a_video_in_a_group_stays_a_community_post(self, app, world):
        post = world['item'](world['community'], url='https://www.youtube.com/watch?v=abc')
        _response, soup = fetch(app, f'/post/{post.id}')
        assert not soup.find('article', class_='m-watch')
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Community'

    def test_up_next_and_the_owners_captions_link(self, app, world):
        post = self.video(world)
        later = self.video(world)
        _response, soup = fetch(app, f'/post/{post.id}', world['member'])
        up_next = soup.find('section', id='up_next')
        assert up_next.find('a')['href'] == f'/post/{later.id}' and up_next.find('h2').get_text() == 'From channels and shows you follow'
        assert soup.find('a', string='Captions and chapters')['href'] == f'/post/{post.id}/captions'
        _response, soup = fetch(app, f'/post/{post.id}')
        assert soup.find('section', id='up_next').find('h2').get_text() == 'More from this channel'
        assert not soup.find('a', string='Captions and chapters')

    def test_a_deleted_video_names_nobody(self, app, world):
        post = self.video(world, deleted=True, deleted_by=world['member'].id)
        other = make_user(world['member'].instance, 'viewer', local=True)
        response, soup = fetch(app, f'/post/{post.id}', other)
        assert response.status_code == 200 and not soup.find('video') and soup.find('h1').get_text() == 'Deleted by the author'

    def test_comment_times_are_links_too(self, app, world):
        from tests.factories import make_post_reply
        post = self.video(world)
        reply = make_post_reply(post, world['member'], 'at 9:15')
        reply.body_html = '<p>at 9:15</p>'
        post.reply_count = 1
        db.session.commit()
        _response, soup = fetch(app, f'/post/{post.id}')
        assert soup.find('li', id=f'comment_{reply.id}').find('a', class_='m-time')['data-t'] == '555'


@pytest.mark.parametrize('html, links', [
    ('<p>1:02:03 and 4:05</p>', ['3723', '245']), ('<p>at12:30 or 12:301 or 3:5 or 1:2:3</p>', []),
    ('<p>http://x/1:23</p>', []), ('<p><a href="/">0:30</a> 0:31</p>', ['31']), ('', []), (None, []),
    ('<p data-x="1:23">no</p>', []),
])
def test_link_timestamps(html, links):
    soup = BeautifulSoup(str(ui.link_timestamps(html)), 'html.parser')
    assert [a['data-t'] for a in soup.find_all('a', class_='m-time')] == links


class TestCaptionSecurity:
    """Who may read a deleted post's captions, and who may no longer change a post's media."""

    def test_a_deleted_posts_captions_are_staffs(self, app, world):
        from app.models import MediaCaption
        post = world['item'](world['channel'], url=f'https://{HOST}/v.mp4', media={'status': 'ready'}, deleted=True,
                             deleted_by=world['member'].id)
        caption = MediaCaption(post_id=post.id, language='en', label='E', vtt='WEBVTT\n')
        db.session.add(caption)
        db.session.commit()
        forget_login()
        assert app.test_client().get(f'/post/{post.id}/captions/{caption.id}.vtt').status_code == 404

    @pytest.mark.parametrize('ban', ['banned', 'ban_posts', 'community'])
    def test_a_banned_author_may_not_edit_media(self, app, world, ban):
        from app.models import CommunityBan
        post = world['item'](world['channel'], url=f'https://{HOST}/v.mp4', media={'status': 'ready'})
        if ban == 'community':
            db.session.add(CommunityBan(community_id=world['channel'].id, user_id=world['member'].id))
        else:
            setattr(world['member'], ban, True)
        db.session.commit()
        client, token = signed_in(app, world['member'])
        assert client.post(f'/post/{post.id}/chapters', data={'csrf_token': token, 'chapters': '0:00 a'}).status_code in (302, 403)
        db.session.refresh(post)
        assert 'chapters' not in (post.extensions or {})


class TestChannels:
    """A community that is a channel or a show, and one that is neither."""
    def test_a_video_channel_is_a_grid_in_tube_mode(self, app, world):
        post = world['item'](world['channel'], url=f'https://{HOST}/v.mp4', media={'status': 'ready', 'duration_s': 61})
        _response, soup = fetch(app, '/c/carpentry')
        assert soup.find('ol', class_='m-tube-grid').find('article', id=f'tube-{post.id}')
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Tube'

    def test_a_show_lists_episodes_with_players(self, app, world):
        post = world['item'](world['show'], type=POST_TYPE_LINK, url='https://cast.example/ep.mp3',
                             extensions={'podcast': {'season': 1, 'episode_number': 3}, 'media': {'duration_s': 2470}})
        _response, soup = fetch(app, '/c/joineryhour')
        episode = soup.find('ol', class_='m-episodes').find('li')
        assert episode.find('a')['href'] == f'/post/{post.id}' and 'Episode 3' in episode.get_text()
        assert '41:10' in episode.get_text()
        audio = episode.find('audio')
        assert audio['src'] == 'https://cast.example/ep.mp3' and audio['preload'] == 'none' and audio['aria-label'].startswith('Play: ')

    def test_a_group_keeps_its_cards(self, app, world):
        _response, soup = fetch(app, f"/c/{world['community'].link()}")
        assert soup.find('div', class_='m-feed') and not soup.find('ol', class_='m-tube-grid')


class TestCaptionTrackGates:
    """A caption track passes the same gates as the post's page, and is never cached for others."""

    def track(self, world, community, **columns):
        """The address of a caption track on a new video in this community."""
        from app.models import MediaCaption
        post = world['item'](community, url=f'https://{HOST}/v.mp4', media={'status': 'ready'}, **columns)
        caption = MediaCaption(post_id=post.id, language='en', label='E', vtt='WEBVTT\n')
        db.session.add(caption)
        db.session.commit()
        return f'/post/{post.id}/captions/{caption.id}.vtt'

    def test_a_private_communitys_track_is_its_members(self, app, world):
        world['channel'].private = True
        db.session.commit()
        path = self.track(world, world['channel'])
        forget_login()
        assert app.test_client().get(path).status_code == 403
        outsider = make_user(world['member'].instance, 'outsider', local=True)
        client, _token = signed_in(app, outsider)
        assert client.get(path).status_code == 403
        client, _token = signed_in(app, world['member'])
        assert client.get(path).status_code == 200

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_track_needs_a_login_and_is_never_cached_by_others(self, app, world):
        path = self.track(world, world['channel'], nsfw=True)
        forget_login()
        assert app.test_client().get(path).status_code == 404
        client, _token = signed_in(app, world['member'])
        response = client.get(path)
        assert response.status_code == 200 and response.headers['Cache-Control'] == 'private, no-store'


def test_a_video_url_with_an_unsafe_scheme_is_no_source():
    """A link is classified by its extension only after its scheme is checked."""
    from types import SimpleNamespace
    from unittest.mock import patch
    from app.modern_globals import video_sources
    with patch('app.modern_globals.media_of', return_value=None):
        assert video_sources(SimpleNamespace(url='javascript:alert(1)//x.mp4')) == []
        assert video_sources(SimpleNamespace(url='https://cdn.example/x.webm')) == [('https://cdn.example/x.webm', 'video/webm')]
