"""Replay what a real peer sent PieFed in the interop harness.

interop/capture_peer_activities.py drives a Mastodon or PeerTube against PieFed and records what the peer sent in each
step, as PieFed's inbox logged it, with the actors involved
(tests/fixtures/ap_documents/<peer>-<version>.recorded.json). A replay puts it through our inbox in that order, in a
world holding what the recording refers to. The harness's PieFed is `piefed.test`; the replay renames it to this test
server, so every reference to alice, a community or a post finds ours.
"""
import json
import re
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path

import httpx

from app import db
from app.activitypub.routes import process_delete_request, process_inbox_request
from app.models import ActivityPubLog
from app.utils import utcnow
from tests.factories import make_instance, make_user

FIXTURES = Path(__file__).parent / 'fixtures' / 'ap_documents'
SERVER = 'https://test.piefed.local'
HARNESS = 'piefed.test'
SERVER_HOST = 'test.piefed.local'
OBJECT_TYPES = ('Person', 'Group', 'Application', 'Service', 'Video', 'Note', 'Question', 'Page', 'Article')


def recorded(name: str) -> dict:
    """The recording, with the harness's PieFed named as this test server."""
    text = (FIXTURES / name).read_text()
    text = text.replace(f'https://{HARNESS}', SERVER).replace(f'@{HARNESS}', f'@{SERVER_HOST}')
    return json.loads(text)


def steps(recording: dict) -> list[tuple[str, list[dict]]]:
    """(step, its documents in the order PieFed's inbox logged them)."""
    return list(recording['steps'].items())


def local_posts(recording: dict) -> dict[str, str]:
    """Every PieFed post the recording names (alice's, which the peer acted on): its URL -> its community's name."""
    found = re.findall(rf'{re.escape(SERVER)}/c/(\w+)@{re.escape(SERVER_HOST)}/p/\d+/[\w-]+', json.dumps(recording))
    urls = re.findall(rf'{re.escape(SERVER)}/c/\w+@{re.escape(SERVER_HOST)}/p/\d+/[\w-]+', json.dumps(recording))
    return dict(zip(urls, found))


def embedded_objects(recording: dict) -> dict[str, dict]:
    """Every object with an id the recording carries whole, the last version of each (an Update's)."""
    found = {}

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get('id'), str) and value.get('type') in OBJECT_TYPES:
                found[value['id']] = value
            for inner in value.values():
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)
    for _step, entries in steps(recording):
        for entry in entries:
            walk(entry['document'])
    for actor in recording['actors']:   # what the peer serves now: after the recording's Updates
        found[actor['id']] = actor
    return found


class PeerServer:
    """The peer, answering what we fetch with what the recording holds and taking what we deliver."""

    def __init__(self, objects: dict[str, dict]):
        self.objects, self.delivered = dict(objects), []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.method == 'POST':
            self.delivered.append((str(request.url), json.loads(request.content)))
            return httpx.Response(202)
        document = self.objects.get(str(request.url))
        if document is None:
            return httpx.Response(404)
        return httpx.Response(200, json=document, headers={'Content-Type': 'application/activity+json'})


def remote_actor(instance, document: dict):
    """A peer's actor as PieFed holds it after fetching `document`: known for a month, fetched just now."""
    user = make_user(instance, document['preferredUsername'])
    user.ap_profile_id = document['id'].lower()
    user.ap_public_url = document['id']
    user.ap_inbox_url = user.ap_own_inbox_url = document['inbox']
    user.created, user.ap_fetched_at = utcnow() - timedelta(days=30), utcnow()
    return user


def peer_instance(domain: str, software: str):
    return make_instance(domain, software)


def stub_lock(monkeypatch, redis_double):
    """fakeredis cannot release a lock the inbox takes (tests/README.md)."""
    monkeypatch.setattr(redis_double, 'lock', lambda *args, **kwargs: nullcontext())


def outcome(activity_id: str) -> list[tuple[str, str | None]]:
    """What the inbox logged for an activity: (result, exception message) of each row, oldest first."""
    rows = db.session.query(ActivityPubLog).filter_by(direction='in', activity_id=activity_id).order_by(
        ActivityPubLog.id)
    return [(row.result, row.exception_message) for row in rows]


def deliver(document: dict) -> list[tuple[str, str | None]]:
    """Put one recorded document through the inbox, as the harness's PieFed got it; what it logged."""
    document = json.loads(json.dumps(document))   # the inbox may change what it is given
    if document.get('type') == 'Delete' and document.get('actor') == document.get('object'):
        process_delete_request(document, store_ap_json=False)
    else:
        process_inbox_request(document, store_ap_json=False)
    db.session.expire_all()
    return outcome(document['id'])


def holds(effect, *args) -> bool:
    """Whether a step's effect holds; one that cannot be checked (what it reads is missing) does not."""
    try:
        return bool(effect(*args))
    except (AttributeError, TypeError, KeyError, IndexError):
        return False
