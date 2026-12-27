"""Accounts on other networks, and what was posted to them."""
from __future__ import annotations

from app.clock import utcnow
from app.extensions import db


class SocialConnection(db.Model):
    """A member's account on another service that their posts are published to (connected accounts, spec
    2026-11-13). The tokens are sealed under CONNECTIONS_SECRETS_KEY (app.connections.tokens), never stored plain."""
    __tablename__ = 'social_connection'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    service = db.Column(db.String(20), nullable=False)          # app.connections.SERVICES key
    variant = db.Column(db.String(20))                          # Instagram: facebook_login | instagram_login (C6)
    remote_id = db.Column(db.String(255), nullable=False)       # DID, Page id, IG user id, channel id
    remote_name = db.Column(db.String(255), nullable=False, default='')   # handle, Page or channel name, for display
    sealed_tokens = db.Column(db.Text, nullable=False)
    default_on = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    state = db.Column(db.String(10), nullable=False, default='ok', server_default='ok')   # ok | reauth
    reauth_at = db.Column(db.DateTime)   # since when it is `reauth`: a service may allow its data only so long after
    last_error = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # which app issued its tokens (spec 18, C10, C11): the domain whose own app it was (NULL: the instance's), and
    # that app's client id, so a different app later means the member connects again
    app_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='SET NULL'))
    app_client_id = db.Column(db.String(255))
    # Bluesky (ATProto spec 2026-11-23 §5): variant is hosted | oauth; the member's one identity on the network (the
    # account their likes, replies and follows go out as); whether posts written outside PieFed come in as theirs;
    # and a hosted account's place: active | waiting | deactivated | moved (NULL for every other connection)
    is_identity = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    import_own = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    slot_state = db.Column(db.String(12))
    slot_pinned = db.Column(db.Boolean, nullable=False, default=False, server_default='false')   # an admin's grant: kept whatever the policy

    user = db.relationship('User', backref=db.backref('social_connections', passive_deletes=True))

    __table_args__ = (db.UniqueConstraint('user_id', 'service', 'remote_id', name='uq_social_connection_account'),
                      db.Index('uq_social_connection_identity', 'user_id', unique=True,
                               postgresql_where=db.text('is_identity')),)


class SocialCrosspost(db.Model):
    """One post's copy on one connected account, from the member's choice on the post form to its deletion there."""
    __tablename__ = 'social_crosspost'
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey('social_connection.id', ondelete='SET NULL'), index=True)
    service = db.Column(db.String(20), nullable=False)
    variant = db.Column(db.String(20))       # the connection's, when sent: which API can delete it (C6)
    # waiting (chosen, post not published) | queued | sent | failed | deleted | skipped | manual (delete by hand)
    # | unconfirmed (its publishing call got no answer: it may be there, spec 19.2)
    state = db.Column(db.String(20), nullable=False, default='waiting', index=True)
    remote_id = db.Column(db.String(512))
    remote_url = db.Column(db.String(1024))
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    next_attempt_at = db.Column(db.DateTime, index=True)
    last_error = db.Column(db.String(255))
    sent_at = db.Column(db.DateTime)
    edited_at = db.Column(db.DateTime)
    progress = db.Column(db.JSON)            # what attempts at sending it have done so far (Progress, spec 19.2)

    post = db.relationship('Post', backref=db.backref('social_crossposts', passive_deletes=True))
    connection = db.relationship('SocialConnection', backref=db.backref('crossposts', passive_deletes=True))

    __table_args__ = (db.UniqueConstraint('post_id', 'connection_id', name='uq_social_crosspost_post_connection'),)


class AtprotoRecord(db.Model):
    """An ATProto record that is not a post's copy (ATProto spec §5), either way: a reply, like, repost, follow or
    block a member's identity made (out), or a post or reply that came in. A write whose row exists is not sent
    again, and a record that comes in under a URI of ours is our own echo."""
    __tablename__ = 'atproto_record'
    id = db.Column(db.Integer, primary_key=True)
    uri = db.Column(db.String(512), nullable=False, unique=True)    # at://<did>/<collection>/<rkey>
    cid = db.Column(db.String(128))
    did = db.Column(db.String(255), nullable=False, index=True)
    collection = db.Column(db.String(64), nullable=False)
    rkey = db.Column(db.String(64), nullable=False)
    direction = db.Column(db.String(3), nullable=False)             # out | in
    connection_id = db.Column(db.Integer, db.ForeignKey('social_connection.id', ondelete='CASCADE'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True)
    post_reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id', ondelete='CASCADE'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), index=True)   # followed, blocked
    vote_kind = db.Column(db.String(10))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class AtprotoCursor(db.Model):
    """Where the Jetstream consumer is in the stream (ATProto spec §5, §7): one row, its `seq`."""
    __tablename__ = 'atproto_cursor'
    id = db.Column(db.Integer, primary_key=True)
    seq = db.Column(db.BigInteger, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class ConnectionApp(db.Model):
    """A domain's own developer app for connected accounts (spec 18, C8): a Meta app, an Instagram app, a Google
    client or a Bluesky key, used by the domain's members instead of the instance's. The client id is public; the
    secret (or the Bluesky key) is sealed under CONNECTIONS_SECRETS_KEY."""
    __tablename__ = 'connection_app'
    id = db.Column(db.Integer, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='CASCADE'), nullable=False,
                               index=True)
    kind = db.Column(db.String(20), nullable=False)   # app.connections.apps.KINDS
    client_id = db.Column(db.String(255), nullable=False)
    sealed_secret = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (db.UniqueConstraint('site_domain_id', 'kind', name='uq_connection_app_domain_kind'),)
