"""The size limit of an uploaded picture: the one number, the check of an upload against it, and the limit the client APIs tell apps."""
from __future__ import annotations

from flask import current_app

MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB
# The largest picture taken to be shrunk to the cap, where a shrinker is configured (app/image_shrinker.py)
MAX_IMAGE_INTAKE_BYTES = 100 * 1024 * 1024


def shrinks_images() -> bool:
    """Whether this site has an image shrinker, which makes a picture over the cap fit it."""
    return bool(current_app.config['IMAGE_SHRINKER_URL'])


def image_intake_limit() -> int:
    """The largest picture an upload may send: the cap, or more where the site shrinks pictures to it."""
    return MAX_IMAGE_INTAKE_BYTES if shrinks_images() else MAX_IMAGE_UPLOAD_BYTES


def over_image_cap(upload, cap: int = MAX_IMAGE_UPLOAD_BYTES) -> bool:
    """Whether `upload`, a form's file or any seekable stream, holds more than `cap` bytes. A path that stores the
    upload asks app.image_shrinker.too_large_to_store instead. Measured from the stream, as a declared length can lie; the stream is left rewound."""
    upload.seek(0, 2)
    size = upload.tell()
    upload.seek(0)
    return size > cap


def advertised_image_cap() -> int:
    """The largest picture an app may send, for the client APIs' configuration documents: the intake limit, or the limit
    of a whole request where a site sets that lower."""
    return min(image_intake_limit(), current_app.config['MAX_CONTENT_LENGTH'])
