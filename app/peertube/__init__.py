"""PeerTube's REST API for its own app, NewPipe and other clients: a post with a playable video is a video, a community
a channel and a person an account. Design: docs/superpowers/specs/2026-11-09-peertube-read-api-design.md and its
peertube siblings."""
from flask import Blueprint

bp = Blueprint('peertube', __name__)
