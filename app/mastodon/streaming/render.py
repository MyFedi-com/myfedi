"""Who may be told of an event, and what: the REST reads' own code, run per viewer in a request
context for the viewer's domain. Synchronous: the streaming server runs each call in its thread pool, and each call
pushes its own app context, so it holds its own database session.

- A new or edited status goes to a stream when that stream's REST timeline lists it: the timeline's own query
  (app.mastodon.timelines' *_sources) narrowed to the one row, then `readable`, then the same `Page` serialiser.
- A notification when `app.mastodon.notifications.shown` tells its person of it.
- A chat message, to each member who may read it (`readable_chat`) and whose conversations list lists it.
- Each time the token is checked again (`usable_token`); one no longer usable closes the connection.
"""
from contextlib import contextmanager
from dataclasses import dataclass

from flask import current_app, g

from app.extensions import db
from app.mastodon.chats import conversation_entity, find_chat, listed_conversations, readable_chat
from app.mastodon.ids import status_id
from app.mastodon.notifications import entity, shown, told_page
from app.mastodon.readable import readable
from app.mastodon.statuses import Page
from app.mastodon.streaming.channels import Subscription
from app.mastodon.timelines import home_sources, joined, list_sources, public_sources, tag_sources
from app.models import ChatMessage, Conversation, Notification, OAuthToken, Post, PostReply, User
from app.oauth_scopes import covers
from app.oauth_server import tokens
from app.request_hooks import load_site_globals
from app.storefront import domain_base_url, domain_for_host, domain_storefront

CLOSE = None  # a target's outcome when its token no longer acts for anyone


@dataclass(frozen=True)
class Viewer:
    """Who a connection is, as its token said when it opened: the token, its person (every stream needs one), its
    scopes and the domain it came in on."""
    token_id: int
    user_id: int
    scope: str
    domain: str


@dataclass(frozen=True)
class Message:
    """One message for a stream, ready to send: `payload` is JSON text. `status_id` is an update's status, which a later
    delete may name."""
    stream: list
    event: str
    payload: str
    status_id: str | None = None


class Denied(Exception):
    """A connection or stream refused: Mastodon's message and HTTP status."""
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message, self.status = message, status


def _token(viewer: Viewer) -> OAuthToken | None:
    """The viewer's token, or None once it is revoked or unusable."""
    token = db.session.get(OAuthToken, viewer.token_id)
    return token if token is not None and token.revoked_at is None and tokens.usable_token(token) else None


class Renderer:
    """The streaming server's way into PieFed. Every public method is synchronous and opens its own app context, so it
    is called in a thread, never on the event loop."""
    def __init__(self, flask_app):
        self.app = flask_app

    @contextmanager
    def _on(self, host: str):
        """An app context and a request to `host`'s domain, pinned as its storefront, with g.site loaded."""
        with self.app.app_context():
            domain = domain_for_host(host)
            if domain is None:
                raise Denied('Misdirected Request', 421)
            if domain.is_onion:
                raise Denied('Not found', 404)  # streaming is clearnet only, as Web Push is
            with self.app.test_request_context('/api/v1/streaming', base_url=domain_base_url(domain)), \
                    domain_storefront(domain):
                load_site_globals()
                g.oauth_token, g.oauth_user = None, None
                yield domain

    @contextmanager
    def _as(self, viewer: Viewer):
        """`viewer`'s context, their token and person on g as require_oauth sets them; False when the token is no
        longer usable."""
        with self._on(viewer.domain):
            token = _token(viewer)
            if token is None:
                yield False
                return
            g.oauth_token, g.oauth_user = token, db.session.get(User, token.user_id)
            yield True

    def authenticate(self, host: str, raw_token: str | None) -> Viewer:
        """Who a connection to `host` with `raw_token` is; Denied as Mastodon refuses."""
        with self._on(host) as domain:
            if not raw_token:
                raise Denied('Missing access token', 401)  # every stream is a person's, as Mastodon's
            token = tokens.token_for(raw_token)
            if token is None or not tokens.usable_token(token):
                raise Denied('Invalid access token', 401)
            if token.user_id is None:
                raise Denied('This method requires an authenticated user', 401)
            return Viewer(token.id, token.user_id, token.scope, domain.domain)

    def admit(self, viewer: Viewer, subscription: Subscription) -> None:
        """Whether `viewer` may have the stream: its token, scope and, for a list, membership. Raises Denied when it may
        not."""
        kind = subscription.kind
        with self._as(viewer) as usable:
            if not usable:
                raise Denied('Invalid access token', 401)
            if not covers(viewer.scope, kind.scope):
                raise Denied('Access token does not have the required scopes', 401)
            if kind.param == 'list' and joined(viewer.user_id, int(subscription.param)) is None:
                raise Denied('Not authorized to stream this list', 401)

    def still_usable(self, viewers: list[Viewer]) -> list[bool]:
        """For the sweep of idle connections: whether each viewer's token still acts for them."""
        results = []
        for viewer in viewers:
            with self._as(viewer) as usable:
                results.append(usable)
        return results

    def render(self, event: dict, targets: list[tuple[Viewer, tuple]]) -> list:
        """For each (viewer, their subscriptions), the messages they are sent for `event`, or CLOSE. One viewer with
        several connections is asked once."""
        answers = {}
        for viewer, subscriptions in targets:
            key = (viewer, frozenset(subscriptions))
            if key not in answers:
                answers[key] = self._for(event, viewer, subscriptions)
        return [answers[(viewer, frozenset(subscriptions))] for viewer, subscriptions in targets]

    def _for(self, event: dict, viewer: Viewer, subscriptions) -> list | None:
        """The messages one viewer is sent for `event`, or CLOSE."""
        with self._as(viewer) as usable:
            if not usable:
                return CLOSE
            kind = event.get('event')
            if kind in ('status', 'edit'):
                return self._status(event, viewer, subscriptions)
            if kind == 'notification':
                return self._notification(event, viewer, subscriptions)
            if kind == 'chat':
                return self._chat(event, viewer, subscriptions)
            return []

    @staticmethod
    def _row(event: dict):
        """The post or comment an event names, or None."""
        model = PostReply if event.get('kind') == 'reply' else Post
        number = event.get('id')
        return db.session.get(model, number) if isinstance(number, int) and 0 < number < 2 ** 31 else None

    @staticmethod
    def _sources(subscription: Subscription):
        """The stream's REST timeline, for the viewer on g."""
        kind = subscription.kind
        if subscription.name == 'user':
            return home_sources()
        if kind.param == 'list':
            return list_sources(int(subscription.param)) or []
        if kind.param == 'tag':
            return tag_sources(subscription.param, kind.local, False, False)
        return public_sources(kind.local, kind.remote, kind.media)

    def _lists(self, subscription: Subscription, row) -> bool:
        """Whether the stream's REST timeline lists `row` for the viewer on g."""
        return any(source.model is type(row) and source.query.filter(source.model.id == row.id).first() is not None
                   for source in self._sources(subscription))

    def _status(self, event: dict, viewer: Viewer, subscriptions) -> list:
        """The messages of a new or edited status."""
        row = self._row(event)
        timelines = [item for item in subscriptions if item.name not in ('user:notification', 'direct')]
        if row is None or not timelines or not readable(row, viewer.user_id):
            return []
        streams = [item for item in timelines if self._lists(item, row)]
        if not streams:
            return []
        payload = current_app.json.dumps(Page(g.oauth_user, [row]).statuses([row])[0])
        name = 'update' if event['event'] == 'status' else 'status.update'
        return [Message(item.label, name, payload, status_id(row)) for item in streams]

    def _notification(self, event: dict, viewer: Viewer, subscriptions) -> list:
        """The messages of a notification, for its own person alone."""
        streams = [item for item in subscriptions if item.name in ('user', 'user:notification')]
        if not streams or event.get('user_id') != viewer.user_id or \
                not covers(viewer.scope, 'read:notifications'):
            return []
        notification = db.session.get(Notification, event.get('id') or 0)
        told = shown([notification], viewer.user_id) if notification is not None else []
        if not told or notification.user_id != viewer.user_id:
            return []
        payload = current_app.json.dumps(entity(*told[0], told_page(told)))
        return [Message(item.label, 'notification', payload) for item in streams]

    def _chat(self, event: dict, viewer: Viewer, subscriptions) -> list:
        """The messages of a chat message: its conversation, as the conversations list shows it."""
        streams = [item for item in subscriptions if item.name == 'direct']
        message = find_chat(event.get('id')) if streams else None
        if not isinstance(message, ChatMessage) or not readable_chat(message, viewer.user_id):
            return []
        conversation = listed_conversations(viewer.user_id).filter(Conversation.id == message.conversation_id).first()
        if conversation is None:
            return []
        payload = current_app.json.dumps(conversation_entity(conversation))
        return [Message(item.label, 'conversation', payload) for item in streams]
