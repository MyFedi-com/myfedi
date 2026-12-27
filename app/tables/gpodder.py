"""What the gpodder.net API stores: devices, subscriptions and episode actions."""
from __future__ import annotations

from app.clock import utcnow
from app.extensions import db


class GpodderDevice(db.Model):
    """A device of a person's in gpodder sync (plan W4b; spec 2026-11-12-gpodder-sync-design §4): named by the app,
    made by its first call. A person's subscriptions are theirs, not a device's (GpodderSubscription)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    device_id = db.Column(db.String(64), nullable=False)
    caption = db.Column(db.String(100), nullable=False, default='')
    type = db.Column(db.String(16), nullable=False, default='other')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'device_id', name='uq_gpodder_device_user_device'),)


class GpodderSubscription(db.Model):
    """A feed URL in a person's gpodder subscriptions (ruling G2): kept, with subscribed false, once removed, so that a
    device asking what changed since is told of the removal."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    url = db.Column(db.String(2000), nullable=False)
    subscribed = db.Column(db.Boolean, nullable=False, default=True)
    changed_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'url', name='uq_gpodder_subscription_user_url'),
                      db.Index('ix_gpodder_subscription_user_changed', 'user_id', 'changed_at'))


class GpodderEpisodeAction(db.Model):
    """The newest of an action (download, delete, play, new) a person's podcast app took on an episode, for gpodder
    sync (plan W4c; spec 2026-11-12-gpodder-sync-design §5, ruling G3). One row per person, episode and action, so the
    table stays bounded; the episode's URL is matched by its digest, as a URL is too long to index whole."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    podcast = db.Column(db.String(2000), nullable=False)
    episode = db.Column(db.String(2000), nullable=False)
    episode_digest = db.Column(db.String(64), nullable=False)
    guid = db.Column(db.String(2000))
    action = db.Column(db.String(8), nullable=False)
    device = db.Column(db.String(64))
    timestamp = db.Column(db.DateTime, nullable=False)   # when the app says it was taken
    started = db.Column(db.Integer)
    position = db.Column(db.Integer)
    total = db.Column(db.Integer)
    received_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'episode_digest', 'action', name='uq_gpodder_episode_action'),
                      db.Index('ix_gpodder_episode_action_user_received', 'user_id', 'received_at'))
