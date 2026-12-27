"""What tag, server and people discovery has found, and who is left out of it."""
from __future__ import annotations

from app.clock import utcnow
from app.extensions import db


class DiscoveryEntry(db.Model):
    """An actor an opt-in directory lists (interop D24): a PeerTube channel, a Castopod podcast, or a
    Mastodon/Pixelfed person. Third-party data, stored as plain text and escaped on render; nothing is
    fetched from `actor_url` or `avatar_url` until someone follows or joins. Built daily by
    `flask refresh_discovery` (app/discovery/refresh.py), which upserts on `actor_url`.
    """
    __tablename__ = 'discovery_entry'
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False, index=True)         # 'community' or 'person'
    platform = db.Column(db.String(20), nullable=False)                 # 'peertube', 'castopod', 'mastodon', 'pixelfed'
    actor_url = db.Column(db.String(1024), nullable=False, unique=True, index=True)
    name = db.Column(db.String(256), nullable=False)
    host = db.Column(db.String(255), nullable=False, index=True)
    avatar_url = db.Column(db.String(1024))
    followers = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    nsfw = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    source = db.Column(db.String(50), nullable=False)
    first_seen = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_seen = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    unresolved_at = db.Column(db.DateTime, nullable=True)   # sync_discovery found no community here: retried after UNRESOLVED_RETRY


class DiscoverySync(db.Model):
    """A community this instance keeps synced on its own (interop D24 proactive sync): followed by the instance
    actor (/actor) and polled daily. Built by app/discovery/sync.py's reconcile; the community and its posts
    outlive the row."""
    __tablename__ = 'discovery_sync'
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'), primary_key=True)
    entry_id = db.Column(db.Integer, db.ForeignKey('discovery_entry.id', ondelete='SET NULL'), nullable=True)
    follow_target = db.Column(db.String(1024), nullable=False)   # the actor the Follow goes to, case kept
    follow_uuid = db.Column(db.String(36), nullable=True, index=True)
    follow_state = db.Column(db.String(10), nullable=False, default='none', server_default='none')
    followed_at = db.Column(db.DateTime, nullable=True)
    last_polled_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class DiscoveryPersonSync(db.Model):
    """A Pixelfed account this instance keeps seeded into microblogs (spec 2026-10-29): followed by the instance actor
    (/actor) and its Atom feed polled daily. discovery_sync's twin for a person, whose key is a community. Built by
    app/discovery/people.py's reconcile; the account and its posts outlive the row."""
    __tablename__ = 'discovery_person_sync'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    entry_id = db.Column(db.Integer, db.ForeignKey('discovery_entry.id', ondelete='SET NULL'), nullable=True)
    follow_target = db.Column(db.String(1024), nullable=False)   # the actor the Follow goes to, case kept
    follow_uuid = db.Column(db.String(36), nullable=True, index=True)
    follow_state = db.Column(db.String(10), nullable=False, default='none', server_default='none')
    followed_at = db.Column(db.DateTime, nullable=True)
    last_polled_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class DiscoveryExclusion(db.Model):
    """An actor URL (lower-cased) the proactive sync must never follow again, because an admin deleted the community
    it resolved to (interop D24). Written by app/discovery/sync.py's forget_synced_community."""
    __tablename__ = 'discovery_exclusion'
    actor_url = db.Column(db.String(1024), primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
