"""Counts of errors and of deliveries to other servers, and the alerts failing deliveries raised."""
from __future__ import annotations

from app.clock import utcnow
from app.extensions import db


class ErrorCount(db.Model):
    """How many times an error of one kind was logged on one day by one unit (app/error_counts.py). The kind is a
    class and a source line, never a message; the rows are pruned after 21 days."""
    __tablename__ = 'error_count'
    day = db.Column(db.Date, primary_key=True)
    unit = db.Column(db.String(32), primary_key=True)
    kind = db.Column(db.String(256), primary_key=True)
    level = db.Column(db.String(8), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)


class DeliveryCount(db.Model):
    """How many outbound deliveries to one host got one status in one hour (app/delivery_health.py). The status is the
    peer's HTTP status code, or 'timeout' or 'error'; last_error is the last non-success answer, cut short. Pruned
    after 21 days."""
    __tablename__ = 'delivery_count'
    hour = db.Column(db.DateTime, primary_key=True)
    host = db.Column(db.String(256), primary_key=True)
    status = db.Column(db.String(16), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.String(256))


class DeliveryAlert(db.Model):
    """One episode of peers refusing our deliveries (app/delivery_health.py): its scope ('software:lemmy' or
    'host:example.social'), when it was raised and when it ended (NULL while open), and what was seen."""
    __tablename__ = 'delivery_alert'
    id = db.Column(db.Integer, primary_key=True)
    scope = db.Column(db.String(300), nullable=False, index=True)
    opened_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    closed_at = db.Column(db.DateTime)
    detail = db.Column(db.Text)
