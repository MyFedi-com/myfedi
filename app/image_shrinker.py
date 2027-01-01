"""The client of the optional image shrinker (docs/image-shrinker.md): a picture upload over the size cap
(app/image_cap.py) is replaced by a smaller copy of itself before anything stores it."""
from __future__ import annotations

import io
import os

import httpx
from flask import current_app

from app.image_cap import MAX_IMAGE_UPLOAD_BYTES, image_intake_limit, over_image_cap, shrinks_images
from app.utils import inspect_image_c2pa

# The longer read covers a wait for a free worker and the work itself; connecting to a service that is down is quick
TIMEOUT = httpx.Timeout(45, connect=2)
CHUNK = 1024 * 1024
ANSWERS = {'image/jpeg': '.jpg', 'image/webp': '.webp'}
# A GIF would lose its animation, and an SVG has no pixels to shrink
NOT_SHRUNK = ('.gif', '.svg')


def too_large_to_store(upload, cap: int = MAX_IMAGE_UPLOAD_BYTES) -> bool:
    """Whether `upload`, a form's file, must be refused for its size. Every path that stores a picture asks this first.
    With a shrinker configured, a picture over `cap` is shrunk in place: afterwards `upload` holds the smaller copy,
    with that copy's type and extension, and the answer is False. It is True when there is no shrinker, for a picture
    over the intake limit, for a GIF or an SVG, and when the shrinker refuses the picture or does not answer."""
    if not over_image_cap(upload, cap):
        return False
    if not shrinks_images() or over_image_cap(upload, image_intake_limit()) or \
            os.path.splitext(upload.filename or '')[1].lower() in NOT_SHRUNK:
        return True
    answer = _ask(upload, cap)
    if answer is None:
        return True
    _replace(upload, *answer)
    return False


def was_ai_generated(upload) -> bool:
    """Whether the original of a shrunk `upload` said that AI made it (C2PA), which its copy no longer can."""
    return getattr(upload, 'original_ai_generated', False) is True


def _chunks(upload):
    """The upload's bytes in pieces, so that a large one is never held in memory to be sent."""
    upload.seek(0)
    while chunk := upload.read(CHUNK):
        yield chunk


def _ask(upload, cap: int) -> tuple[bytes, str] | None:
    """The smaller copy of `upload` and its media type, or None, logged, when there is none to be had."""
    upload.seek(0, 2)
    size = upload.tell()
    config = current_app.config
    try:
        response = httpx.post(f"{config['IMAGE_SHRINKER_URL'].rstrip('/')}/v1/shrink",
                              params={'max_bytes': cap, 'max_side': config['MEDIA_IMAGE_MAX_DIMENSION']},
                              content=_chunks(upload), timeout=TIMEOUT, follow_redirects=False,
                              headers={'Authorization': f"Bearer {config['IMAGE_SHRINKER_TOKEN']}",
                                       'Content-Length': str(size), 'Content-Type': 'application/octet-stream'})
    except httpx.HTTPError as error:
        problem = type(error).__name__
    else:
        media_type = response.headers.get('Content-Type', '')
        if response.status_code == 200 and media_type in ANSWERS and 0 < len(response.content) <= cap:
            return response.content, media_type
        problem = f'status {response.status_code}'
    upload.seek(0)
    current_app.logger.warning('image shrinker: %s', problem)
    return None


def _replace(upload, data: bytes, media_type: str) -> None:
    """Make `upload` the smaller copy `data`, first noting on it what the original said about being made by AI."""
    upload.seek(0)
    original = inspect_image_c2pa(upload.read(), upload.mimetype or 'application/octet-stream')
    upload.original_ai_generated = original['c2pa']['ai_generated']
    upload.stream.close()
    upload.stream = io.BytesIO(data)
    upload.filename = os.path.splitext(upload.filename)[0] + ANSWERS[media_type]
    upload.headers['Content-Type'] = media_type
    upload.__dict__.pop('_parsed_content_type', None)   # werkzeug keeps the type it parsed from the old header
