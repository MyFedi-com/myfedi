"""What the Mastodon and PeerTube tests of our sending code need to know of our side: who signed each delivery, what a
peer that fetches one of our URLs gets, and whose a post, comment or message is.
"""
from app import db
from app.models import ChatMessage, Post, PostReply
from tests.test_ap_contract_lemmy_sent import SERVER

AP = 'application/activity+json'


def signed(sent, host: str) -> list[tuple[str, dict, str]]:
    """(inbox, body, the signing actor) of each delivery to `host`, in order."""
    deliveries = [(uri, body, key.split('#')[0]) for (uri, body), key in zip(sent, sent.signers)
                  if uri.startswith(f'https://{host}/')]
    assert deliveries, f'nothing was delivered to {host}: {[uri for uri, _ in sent]}'
    return deliveries


def fetcher(app):
    """A fetch of one of our URLs as a peer makes it: the JSON served, or None when nothing readable is."""
    cache = {}

    def fetch(url: str) -> dict | None:
        if not isinstance(url, str) or not url.startswith(f'{SERVER}/'):
            return None
        if url not in cache:
            with app.test_client() as client:
                response = client.get(url.removeprefix(SERVER), headers={'Accept': AP})
            served = response.status_code == 200 and response.content_type.split(';')[0] in (
                AP, 'application/ld+json')
            cache[url] = response.get_json() if served else None
        return cache[url]
    return fetch


def author_of(url: str) -> str | None:
    """The account a post, comment or private message is by, ours or a peer's, as a peer holding it knows it."""
    if not isinstance(url, str):
        return None
    content = Post.query.filter_by(ap_id=url).first() or PostReply.query.filter_by(ap_id=url).first()
    if content is not None:
        return content.author.public_url()
    if url.startswith(f'{SERVER}/private_message/') and url.rsplit('/', 1)[-1].isdigit():
        message = db.session.get(ChatMessage, int(url.rsplit('/', 1)[-1]))
        return message.sender.public_url() if message else None
    return None
