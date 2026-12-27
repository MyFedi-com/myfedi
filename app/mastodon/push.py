"""Mastodon's Web Push subscription (app/webpush.py sends to it).

An app with the `push` scope subscribes its token: POST /api/v1/push/subscription with the push service's endpoint and
keys, which notifications it wants (`data[alerts][...]`) and from whom (`data[policy]`); GET, PUT and DELETE read,
change and end it. One subscription per token. Never on an onion storefront, as a notification would leave through a
third party's service. The endpoint must be https on a public address and not ours (webpush.acceptable_endpoint)."""
from flask import g, jsonify, request

from app import webpush
from app.extensions import db
from app.mastodon import bp
from app.models import PushSubscription
from app.oauth_server.protect import require_oauth
from app.storefront import current_storefront

ALERTS = ('mention', 'status', 'reblog', 'follow', 'follow_request', 'favourite', 'poll', 'update', 'admin.sign_up',
          'admin.report', 'quote', 'quoted_update')
POLICIES = ('all', 'followed', 'follower', 'none')


class _Refused(Exception):
    """A subscription refused; its text is the reason shown to the app."""


def _body() -> dict:
    """The request as Mastodon's nested names: JSON as sent, or a form's `subscription[keys][auth]` and the like."""
    if request.is_json:
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else {}
    nested = {}
    for name, value in request.form.items():
        parts = name.replace(']', '').split('[')
        place = nested
        for part in parts[:-1]:
            if not isinstance(place.get(part), dict):
                place[part] = {}
            place = place[part]
        place[parts[-1]] = value
    return nested


def _truthy(value) -> bool:
    """Whether a field's value means yes."""
    return value is True or str(value).lower() in ('1', 'true')


def _data(body: dict, current: PushSubscription | None) -> tuple[dict, str]:
    """The alerts and policy a request asks for, over the `current` subscription's when changing one. `piefed`, every
    kind the website lists, is kept only once asked for, so Mastodon's apps see their own alerts alone."""
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    asked = data.get('alerts') if isinstance(data.get('alerts'), dict) else {}
    alerts = dict(current.alerts) if current is not None else {name: False for name in ALERTS}
    alerts.update({name: _truthy(asked[name]) for name in ALERTS if name in asked})
    if 'piefed' in asked:
        alerts['piefed'] = _truthy(asked['piefed'])
    policy = data.get('policy', current.policy if current is not None else 'all')
    if policy not in POLICIES:
        raise _Refused(f'Validation failed: {policy!r} is not a policy')
    return alerts, policy


def _keys(subscription: dict) -> tuple[str, str, str]:
    """The endpoint and keys to encrypt for, refused when they could not be used."""
    endpoint = subscription.get('endpoint')
    keys = subscription.get('keys') if isinstance(subscription.get('keys'), dict) else {}
    p256dh, auth = keys.get('p256dh'), keys.get('auth')
    if not webpush.acceptable_endpoint(endpoint):
        raise _Refused('Validation failed: the endpoint must be an https address of a push service')
    try:
        webpush.encrypt(b'', p256dh, auth)  # a key that is no P-256 point, or no auth secret, cannot be encrypted for
        if len(webpush.unb64(auth)) != 16:
            raise ValueError('auth')
    except (TypeError, ValueError, AttributeError):
        raise _Refused('Validation failed: the subscription keys are not a P-256 key and a 16-byte secret')
    return endpoint, p256dh, auth


def _entity(subscription: PushSubscription) -> dict:
    """Mastodon's WebPushSubscription."""
    return {'id': str(subscription.id), 'endpoint': subscription.endpoint, 'standard': False,
            'alerts': subscription.alerts, 'policy': subscription.policy, 'server_key': webpush.server_key()}


def _mine() -> PushSubscription | None:
    """The token's subscription, or None."""
    return PushSubscription.query.filter_by(token_id=g.oauth_token.id).first()


def _clearnet_only():
    """The refusal on an onion storefront, or None."""
    if current_storefront().is_onion:
        return jsonify({'error': 'Push notifications are not available on this address'}), 422
    return None


@bp.route('/api/v1/push/subscription', methods=['POST'])
@require_oauth('push')
def subscribe():
    """Subscribes the token, in place of any subscription it had."""
    if (refusal := _clearnet_only()) is not None:
        return refusal
    body = _body()
    try:
        endpoint, p256dh, auth = _keys(body.get('subscription') if isinstance(body.get('subscription'), dict) else {})
        alerts, policy = _data(body, None)
    except _Refused as refused:
        return jsonify({'error': str(refused)}), 422
    PushSubscription.query.filter_by(token_id=g.oauth_token.id).delete()
    subscription = PushSubscription(token_id=g.oauth_token.id, user_id=g.oauth_user.id, endpoint=endpoint,
                                    p256dh=p256dh, auth=auth, alerts=alerts, policy=policy)
    db.session.add(subscription)
    db.session.commit()
    return jsonify(_entity(subscription))


@bp.route('/api/v1/push/subscription')
@require_oauth('push')
def get_subscription():
    """The token's subscription."""
    subscription = _mine()
    if subscription is None:
        return jsonify({'error': 'Record not found'}), 404
    return jsonify(_entity(subscription))


@bp.route('/api/v1/push/subscription', methods=['PUT'])
@require_oauth('push')
def update_subscription():
    """Changes the alerts and policy of the token's subscription."""
    if (refusal := _clearnet_only()) is not None:
        return refusal
    subscription = _mine()
    if subscription is None:
        return jsonify({'error': 'Record not found'}), 404
    try:
        subscription.alerts, subscription.policy = _data(_body(), subscription)
    except _Refused as refused:
        return jsonify({'error': str(refused)}), 422
    db.session.commit()
    return jsonify(_entity(subscription))


@bp.route('/api/v1/push/subscription', methods=['DELETE'])
@require_oauth('push')
def unsubscribe():
    """Ends the token's subscription."""
    PushSubscription.query.filter_by(token_id=g.oauth_token.id).delete()
    db.session.commit()
    return jsonify({})
