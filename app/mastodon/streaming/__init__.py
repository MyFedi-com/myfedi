"""Mastodon's streaming API (design: docs/superpowers/specs/2026-11-07-mastodon-client-api-design.md, section 9).

- `publish`: what happened, told to Redis by id once it is committed (the web app and Celery).
- `channels`: the streams, their names and parameters, and the WebSocket's messages (no app needed).
- `render`: who may be told of an event, and what they are told: the REST reads' own code, per viewer.
- `server`: the ASGI app holding the connections (the `streaming` process); `asgi` builds it."""
