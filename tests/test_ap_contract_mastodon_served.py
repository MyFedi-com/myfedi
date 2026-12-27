"""What a Mastodon 5.0.1 or a PeerTube 9.0.0 server fetches from us, it can read (rules in tests/mastodon_inbox.py and
tests/peertube_inbox.py).

Both sign their fetches, so these are fetched signed, with secure mode off and on (one content-type test is unsigned):
- the signer of a delivery, and its WebFinger answer, which for Mastodon must loop back to the same id;
- a community: Mastodon stores a Group as an account, PeerTube only a video channel whose owner it can
  create;
- a post or comment that an Announce or a reply names.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.constants import COMMUNITY_KIND_VIDEO_CHANNEL
from app.models import Site
from tests.factories import make_community, make_community_member, make_instance, make_post, make_post_reply, \
    make_user
from tests.mastodon_inbox import fetched, mastodon_reads, webfinger_loops_back
from tests.peertube_inbox import ACCEPT, PeerTube, activitypub_content_type, peertube_reads
from tests.test_actor_profiles import seed_actors
from tests.test_ap_contract_lemmy_served import SERVER, _get

FORMS = ['open', 'secure']
HOST = SERVER.removeprefix('https://')


@pytest.fixture
def world(app, db_session):
    """Local actors and content (a community, a video channel, a post, a reply), and `signer`, a Mastodon user."""
    seed_actors()
    alice = make_user(None, 'alice', local=True, with_keys=True)
    bob = make_user(None, 'bob', local=True, with_keys=True)
    for user in (alice, bob):
        user.ap_profile_id = user.ap_public_url = f'{SERVER}/u/{user.user_name}'
    community = make_community(name='books')
    channel = make_community(name='alices_videos', kind=COMMUNITY_KIND_VIDEO_CHANNEL)
    for group in (community, channel):
        group.public_key, group.private_key = alice.public_key, alice.private_key
        make_community_member(alice, group, is_moderator=True)
    channel.user_id = alice.id
    post = make_post(community, alice, None, title='a post')
    post.ap_id = f'{SERVER}/post/{post.id}'
    reply = make_post_reply(post, bob)
    reply.ap_id = f'{SERVER}/comment/{reply.id}'
    peer = make_instance('mastodon.example')
    peer.software = 'mastodon'
    signer = make_user(peer, 'dave', with_keys=True)
    db.session.commit()
    return SimpleNamespace(post=post, reply=reply, signer=signer)


def _fetch(app, path: str, form: str, signer) -> dict:
    """GET `path` signed, with secure mode on when `form` is 'secure'; must succeed."""
    db.session.get(Site, 1).require_signed_fetch = form == 'secure'
    db.session.commit()
    response = _get(app, path, signer)
    assert response.status_code == 200, (path, form, response.get_data(as_text=True)[:300])
    return response.get_json()


ACTORS = ['/u/alice', '/actor', '/c/books', '/c/alices_videos']


@pytest.mark.parametrize('form', FORMS)
@pytest.mark.parametrize('path', ACTORS)
def test_mastodon_stores_our_actors_and_finds_them_by_webfinger(app, world, path, form):
    actor = _fetch(app, path, form, world.signer)
    assert mastodon_reads(actor, 'Actor', SERVER + path) == []
    answer = _fetch(app, f'/.well-known/webfinger?resource=acct:{actor["preferredUsername"]}@{HOST}', form,
                    world.signer)
    assert mastodon_reads(answer, 'Webfinger') == []
    assert webfinger_loops_back(answer, actor) == []


@pytest.mark.parametrize('form', FORMS)
@pytest.mark.parametrize('path', ['/u/alice', '/actor', '/c/alices_videos'])
def test_peertube_creates_our_accounts_and_channels(app, world, path, form):
    """A video channel names its owner as a Person, which PeerTube fetches and creates first. It cannot create
    our ordinary community; see tests/test_ap_contract_peertube_sent.py.
    """
    fetch = lambda url: _fetch(app, url.removeprefix(SERVER), form, world.signer)   # noqa: E731
    actor = fetch(SERVER + path)
    assert peertube_reads(actor, 'Actor', PeerTube('peertube.example', fetch=fetch), SERVER + path) == []
    answer = _fetch(app, f'/.well-known/webfinger?resource=acct:{actor["preferredUsername"]}@{HOST}', form,
                    world.signer)
    assert peertube_reads(answer, 'Webfinger') == []


@pytest.mark.parametrize('form', FORMS)
def test_both_read_our_collection_counts(app, world, form):
    """Both read the count as a whole number."""
    for path in ('/u/alice', '/c/books'):
        actor = _fetch(app, path, form, world.signer)
        followers = _fetch(app, actor['followers'].removeprefix(SERVER), form, world.signer)
        assert mastodon_reads(followers, 'Collection') == []
        assert peertube_reads(followers, 'Collection') == []


@pytest.mark.parametrize('form', FORMS)
@pytest.mark.parametrize('which', ['post', 'reply'])
def test_mastodon_reads_a_post_or_comment_it_fetches(app, world, which, form):
    content = getattr(world, which)
    document = _fetch(app, content.ap_id.removeprefix(SERVER), form, world.signer)
    assert fetched(document, content.ap_id, '$') == []


@pytest.mark.parametrize('path', ACTORS + ['post', 'reply'])
def test_peertube_takes_what_we_serve_as_an_activitypub_type(app, world, path):
    """PeerTube 9.0.0 throws on another content type, and a failed actor fetch fails the signature of everything
    we send. It asks with its own Accept header.
    """
    path = {'post': f'/post/{world.post.id}', 'reply': f'/comment/{world.reply.id}'}.get(path, path)
    with app.test_client() as client:
        response = client.get(path, headers={'Accept': ACCEPT})
    assert response.status_code == 200 and activitypub_content_type(response.headers.get('Content-Type')), (
        path, response.status_code, response.headers.get('Content-Type'))
