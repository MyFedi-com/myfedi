"""Fixtures of the interop harness tests: clients of PieFed (its API and its web forms), Mastodon, PeerTube, Pixelfed
and Loops, each signed in as that server's seeded member, and a follow several tests need. They need the running stack
and the tokens `interop/run.sh up` wrote."""
import pytest

from interop.clients import Loops, Mastodon, PeerTube, PieFed, PieFedWeb, Pixelfed, tokens, wait_for


@pytest.fixture(scope='session')
def mastodon():
    """bob's Mastodon client."""
    return Mastodon(tokens()['mastodon_bob'])


@pytest.fixture(scope='session')
def peertube():
    """carol's PeerTube client."""
    return PeerTube(tokens()['peertube_carol'])


@pytest.fixture(scope='session')
def pixelfed():
    """erin's Pixelfed client."""
    return Pixelfed(tokens()['pixelfed_erin'])


@pytest.fixture(scope='session')
def loops():
    """lucy's Loops client."""
    return Loops(tokens()['loops_lucy'])


@pytest.fixture(scope='session')
def piefed():
    """alice's client of PieFed's alpha API."""
    return PieFed('alice', 'interop-alice-pw')


@pytest.fixture(scope='session')
def bob_follows_alice(mastodon):
    """alice's account as Mastodon knows it, once bob's follow of alice is accepted: without a follow Mastodon is sent
    nothing of alice's."""
    account = wait_for(lambda: mastodon.resolve_account('alice@piefed.test'))
    mastodon.follow(account['id'])
    wait_for(lambda: mastodon.relationship(account['id'])['following'])
    return account


@pytest.fixture(scope='module')
def alice_web():
    """alice's web session, one per test module (the media pipeline, podcast and video channel tests)."""
    return PieFedWeb('alice', 'interop-alice-pw')
