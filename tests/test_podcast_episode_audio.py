"""C1: a Castopod episode announcement Note gets its audio from the PodcastEpisode object it links to."""
import httpx

from app.constants import AP_FETCH_ACCEPT
from tests.factories import (make_community, make_instance, make_site, make_user, peer_actor_json, peer_instance,
                             seed_signing_site)

PEER = 'peer.example'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
EPISODE = f'https://{PEER}/@mypodcast/episodes/ep-1'
AUDIO = f'https://{PEER}/media/ep1.mp3'
COVER = f'https://{PEER}/media/ep1.jpg'


def _episode(**changes):
    document = {'id': EPISODE, 'type': 'PodcastEpisode', 'attributedTo': f'https://{PEER}/@mypodcast',
                'image': {'type': 'Image', 'mediaType': 'image/jpeg', 'url': COVER},
                'audio': {'id': AUDIO, 'type': 'Audio', 'name': 'Episode 1', 'size': 1, 'duration': 3,
                          'url': {'href': AUDIO, 'type': 'Link', 'mediaType': 'audio/mpeg'}}}
    document.update(changes)
    return document


def _ingest(content, note_id=f'https://{PEER}/@mypodcast/posts/1', signing=False):
    """signing: the Site row carries a real keypair, so a 401 on the episode fetch can be retried signed."""
    from app.activitypub.util import actor_json_to_model, create_post
    peer_instance(PEER)
    author = actor_json_to_model(peer_actor_json('Person', name='mypodcast', server=PEER,
                                                 fields={'type': 'Podcast'}), 'mypodcast', PEER)
    community = make_community()
    seed_signing_site() if signing else make_site()
    activity = {'id': f'{note_id}/activity', 'type': 'Create',
                'object': {'id': note_id, 'type': 'Note', 'content': content,
                           'attributedTo': author.ap_profile_id, 'to': [PUBLIC], 'cc': []}}
    return create_post(False, community, activity, author)


ANNOUNCEMENT = f'<a href="{EPISODE}">Episode 1: Hello</a><br/><p>New episode is out!</p>'


def test_an_episode_announcement_gets_its_audio_and_image(db_session, http_mock):
    from app.constants import POST_TYPE_LINK
    route = http_mock.get(EPISODE).respond(200, json=_episode())
    http_mock.get(COVER).respond(404)

    post = _ingest(ANNOUNCEMENT)

    assert route.calls.last.request.headers['Accept'] == AP_FETCH_ACCEPT
    assert post.type == POST_TYPE_LINK
    assert post.url == AUDIO
    assert post.image.source_url == COVER
    assert 'New episode is out!' in post.body


def _post_page_html(app, post, monkeypatch):
    """The post page's NewReplyForm renders form.csrf_token, which the test config's WTF_CSRF_ENABLED=False removes"""
    from tests.test_visibility_single_object import client_as
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    viewer = make_user(make_instance('viewer.example'), 'viewer', local=True)
    return client_as(app, viewer).get(f'/post/{post.id}').get_data(as_text=True)


def test_the_post_page_renders_a_native_audio_player(app, db_session, http_mock, monkeypatch):
    route = http_mock.get(EPISODE).respond(200, json=_episode())
    http_mock.get(COVER).respond(404)
    post = _ingest(ANNOUNCEMENT)

    html = _post_page_html(app, post, monkeypatch)

    assert '<audio controls' in html
    assert f'src="{AUDIO}"' in html
    assert route.called


def test_a_non_mp3_audio_url_still_gets_the_player(app, db_session, http_mock, monkeypatch):
    audio = f'https://{PEER}/media/ep1.m4a'
    episode = _episode()
    episode['audio']['url'] = {'href': audio, 'type': 'Link', 'mediaType': 'audio/mp4'}
    http_mock.get(EPISODE).respond(200, json=episode)
    http_mock.get(COVER).respond(404)
    post = _ingest(ANNOUNCEMENT)

    assert f'src="{audio}"' in _post_page_html(app, post, monkeypatch)


def test_a_failed_fetch_leaves_the_post_as_it_is(db_session, http_mock):
    http_mock.get(EPISODE).respond(404)

    post = _ingest(ANNOUNCEMENT)

    assert post is not None
    assert post.url != AUDIO
    assert post.image is None


def test_an_episode_without_audio_changes_nothing(db_session, http_mock):
    http_mock.get(EPISODE).respond(200, json=_episode(audio=None))

    post = _ingest(ANNOUNCEMENT)

    assert post.url != AUDIO
    assert post.image is None


def test_a_non_audio_media_type_is_refused(db_session, http_mock):
    episode = _episode()
    episode['audio']['url']['mediaType'] = 'text/html'
    http_mock.get(EPISODE).respond(200, json=episode)

    assert _ingest(ANNOUNCEMENT).url != AUDIO


CDN_AUDIO = 'https://cdn.op3.example/e/peer.example/media/ep1.mp3'


def test_audio_on_another_https_host_is_accepted(db_session, http_mock):
    """R-b: we store a url for the browser and never fetch the audio, so a CDN, S3 or OP3 prefix is fine."""
    episode = _episode()
    episode['audio']['url']['href'] = CDN_AUDIO
    http_mock.get(EPISODE).respond(200, json=episode)
    http_mock.get(COVER).respond(404)

    post = _ingest(ANNOUNCEMENT)

    assert post.url == CDN_AUDIO
    assert post.domain.name == 'cdn.op3.example'


def test_audio_over_plain_http_is_refused(db_session, http_mock):
    episode = _episode()
    episode['audio']['url']['href'] = 'http://cdn.op3.example/ep1.mp3'
    http_mock.get(EPISODE).respond(200, json=episode)

    assert _ingest(ANNOUNCEMENT).url != 'http://cdn.op3.example/ep1.mp3'


def test_audio_on_a_banned_domain_leaves_the_post_as_it_is(db_session, http_mock):
    from app import db
    from app.models import Domain
    db.session.add(Domain(name='cdn.op3.example', banned=True))
    db.session.commit()
    episode = _episode()
    episode['audio']['url']['href'] = CDN_AUDIO
    http_mock.get(EPISODE).respond(200, json=episode)

    post = _ingest(ANNOUNCEMENT)

    assert post.url != CDN_AUDIO
    assert post.image is None


def test_the_audio_url_joins_the_cross_posts_of_that_url(db_session, http_mock):
    """The fetch runs as a task after ingest has computed cross posts for the Note's own link."""
    from app import db
    from app.activitypub.util import fetch_castopod_episode_audio_task
    from tests.factories import make_post
    http_mock.get(EPISODE).respond(404)
    post = _ingest(ANNOUNCEMENT)
    other = make_post(post.community, post.author, f'https://{PEER}/@mypodcast/posts/2')
    other.url = AUDIO
    db.session.commit()
    http_mock.get(EPISODE).respond(200, json=_episode())
    http_mock.get(COVER).respond(404)

    fetch_castopod_episode_audio_task(post.id, EPISODE)

    db.session.expire_all()
    assert post.url == AUDIO
    assert other.id in (post.cross_posts or [])


def test_a_transport_error_leaves_the_post_as_it_is(db_session, http_mock, monkeypatch):
    monkeypatch.setattr('app.activitypub.util.time.sleep', lambda seconds: None)
    http_mock.get(EPISODE).mock(side_effect=httpx.ConnectError('down'))

    post = _ingest(ANNOUNCEMENT)

    assert post is not None
    assert post.url != AUDIO


def test_a_link_to_another_host_is_not_an_episode():
    from app.activitypub.castopod_episodes import castopod_episode_url
    note = {'type': 'Note', 'content': '<a href="https://evil.example/@mypodcast/episodes/ep-1">Episode</a>'}

    assert castopod_episode_url(note, f'https://{PEER}/@mypodcast') is None
    assert castopod_episode_url({**note, 'content': ANNOUNCEMENT}, f'https://{PEER}/@mypodcast') == EPISODE
    assert castopod_episode_url({**note, 'content': ANNOUNCEMENT, 'inReplyTo': 'x'}, f'https://{PEER}/@mypodcast') is None


def test_a_link_urlparse_refuses_is_not_an_episode():
    """An unbalanced IPv6 bracket in the link made urlparse raise ValueError out of castopod_episode_url, and
    the Note was lost with it. A link that does not parse names no episode. Found by the ap_media_urls fuzz
    target."""
    from app.activitypub.castopod_episodes import castopod_episode_url
    note = {'type': 'Note', 'content': f'<a href="https://[{PEER}/@mypodcast/episodes/ep-1">Episode</a>'}

    assert castopod_episode_url(note, f'https://{PEER}/@mypodcast') is None


def test_an_ordinary_note_is_never_fetched(db_session, http_mock):
    post = _ingest(f'<p>see <a href="https://{PEER}/about">about</a></p>')

    assert post is not None


def test_an_unauthorised_episode_fetch_is_signed(db_session, http_mock):
    """The origin refuses the unsigned GET with 401; the second GET carries an HTTP signature and its episode is
    used. Driven through the real signer and http_mock: nothing in the fetch path is patched."""
    route = http_mock.get(EPISODE).mock(side_effect=[httpx.Response(401), httpx.Response(200, json=_episode())])
    http_mock.get(COVER).respond(404)

    post = _ingest(ANNOUNCEMENT, signing=True)

    assert route.call_count == 2
    unsigned, signed = (call.request.headers for call in route.calls)
    assert 'signature' not in unsigned and 'signature-input' not in unsigned
    assert 'signature' in signed or 'signature-input' in signed
    assert post.url == AUDIO


def _update(post, content):
    from app.activitypub.util import update_post_from_activity
    update_post_from_activity(post, {
        'id': f'{post.ap_id}/update', 'type': 'Update',
        'object': {'id': post.ap_id, 'type': 'Note', 'content': content,
                   'attributedTo': post.author.ap_profile_id, 'to': [PUBLIC], 'cc': []}})


def test_an_update_of_an_episode_note_keeps_its_audio_and_cover(db_session, http_mock):
    from app.constants import POST_TYPE_LINK
    http_mock.get(EPISODE).respond(200, json=_episode())
    http_mock.get(COVER).respond(404)
    post = _ingest(ANNOUNCEMENT)
    assert post.url == AUDIO

    _update(post, ANNOUNCEMENT.replace('New episode is out!', 'New episode is out! (edited)'))

    assert 'edited' in post.body
    assert post.type == POST_TYPE_LINK
    assert post.url == AUDIO
    assert post.image is not None and post.image.source_url == COVER


def test_an_update_that_no_longer_links_the_episode_drops_the_audio(db_session, http_mock):
    http_mock.get(EPISODE).respond(200, json=_episode())
    http_mock.get(COVER).respond(404)
    post = _ingest(ANNOUNCEMENT)

    _update(post, '<p>this is no longer an episode announcement</p>')

    assert post.url != AUDIO


class TestABackfilledEpisodeIsEnrichedOnTheBackgroundQueue:
    """A backfilled episode still needs its audio and credits, or it has no player, but its two remote fetches go to
    the `background` queue so a backfill never queues ahead of the instance's inbox (the primary domain: 36% of a ~17,000-task
    backlog on the default queue)."""

    def _record(self, monkeypatch):
        from app.activitypub import util as ap_util
        from app.discovery import credits
        calls = []
        monkeypatch.setattr(ap_util.fetch_castopod_episode_audio_task, 'apply_async',
                            lambda args, **kwargs: calls.append(('audio', args, kwargs.get('queue'))))
        monkeypatch.setattr(ap_util.fetch_castopod_episode_audio_task, 'delay',
                            lambda *args: calls.append(('audio', args, None)))
        monkeypatch.setattr(credits.fetch_episode_credits_task, 'apply_async',
                            lambda args, **kwargs: calls.append(('credits', args, kwargs.get('queue'))))
        monkeypatch.setattr(credits.fetch_episode_credits_task, 'delay',
                            lambda *args: calls.append(('credits', args, None)))
        return calls

    def test_a_backfilled_episode_goes_to_the_background_queue(self, app, monkeypatch):
        from types import SimpleNamespace
        from app.activitypub.util import fetch_castopod_episode_audio
        monkeypatch.setattr(app, 'debug', False)
        calls = self._record(monkeypatch)

        fetch_castopod_episode_audio(SimpleNamespace(id=7), EPISODE, background=True)

        assert calls == [('audio', (7, EPISODE), 'background'), ('credits', (7, EPISODE), 'background')]

    def test_a_live_episode_keeps_the_default_queue(self, app, monkeypatch):
        from types import SimpleNamespace
        from app.activitypub.util import fetch_castopod_episode_audio
        monkeypatch.setattr(app, 'debug', False)
        calls = self._record(monkeypatch)

        fetch_castopod_episode_audio(SimpleNamespace(id=7), EPISODE)

        assert calls == [('audio', (7, EPISODE), None), ('credits', (7, EPISODE), None)]
